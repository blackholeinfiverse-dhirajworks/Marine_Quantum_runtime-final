"""Process-isolated quantum execution and explicit job lifecycle management.

Addresses ENG-009 Phase 5:
- Explicit job states and legal state transitions.
- Resource admission prior to subprocess spawn.
- Real subprocess termination (`spawn` context) on timeout or cancellation.
- Resource reservations are released only after the worker process exits.
- Results cannot transition to COMPLETED after CANCELLED or TIMED_OUT.
"""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

from src.quantum.resource_admission import (
    DEFAULT_ADMISSION_MANAGER,
    ResourceAdmissionManager,
)


class JobState(str, Enum):
    CREATED = "CREATED"
    VALIDATING = "VALIDATING"
    QUEUED = "QUEUED"
    ADMITTED = "ADMITTED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    TIMED_OUT = "TIMED_OUT"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"


TERMINAL_STATES = frozenset({
    JobState.COMPLETED,
    JobState.FAILED,
    JobState.TIMED_OUT,
    JobState.CANCELLED,
})

LEGAL_TRANSITIONS: Dict[JobState, frozenset] = {
    JobState.CREATED: frozenset({JobState.VALIDATING, JobState.FAILED, JobState.CANCELLED}),
    JobState.VALIDATING: frozenset({JobState.QUEUED, JobState.ADMITTED, JobState.FAILED, JobState.CANCELLED}),
    JobState.QUEUED: frozenset({JobState.ADMITTED, JobState.CANCEL_REQUESTED, JobState.CANCELLED, JobState.FAILED}),
    JobState.ADMITTED: frozenset({JobState.RUNNING, JobState.CANCEL_REQUESTED, JobState.CANCELLED, JobState.FAILED}),
    JobState.RUNNING: frozenset({
        JobState.COMPLETED,
        JobState.FAILED,
        JobState.TIMED_OUT,
        JobState.CANCEL_REQUESTED,
        JobState.CANCELLED,
    }),
    JobState.CANCEL_REQUESTED: frozenset({JobState.CANCELLED, JobState.TIMED_OUT, JobState.FAILED}),
    JobState.COMPLETED: frozenset(),
    JobState.FAILED: frozenset(),
    JobState.TIMED_OUT: frozenset(),
    JobState.CANCELLED: frozenset(),
}


class InvalidJobTransitionError(RuntimeError):
    """Raised when an illegal job state transition is attempted."""


@dataclass
class JobRecord:
    job_id: str
    num_qubits: int
    shots: int
    simulation_method: str = "statevector"
    state: JobState = JobState.CREATED
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    exit_code: Optional[int] = None
    duration_ms: Optional[float] = None

    def transition(self, new_state: JobState) -> None:
        if new_state not in LEGAL_TRANSITIONS[self.state]:
            raise InvalidJobTransitionError(
                f"Illegal job state transition: {self.state.value} -> {new_state.value}"
            )
        self.state = new_state
        self.updated_at = time.time()


def _aer_subprocess_worker(payload: Dict[str, Any], result_queue: Any) -> None:
    """Top-level picklable worker for spawn-based process isolation."""
    t0 = time.perf_counter()
    try:
        import qiskit_aer  # noqa: F401
        from qiskit import QuantumCircuit, transpile
        from qiskit_aer import AerSimulator

        num_qubits = int(payload["num_qubits"])
        shots = int(payload["shots"])
        seed = payload.get("seed")
        gates = payload.get("gates", [])
        delay_s = float(payload.get("debug_sleep_seconds", 0.0) or 0.0)
        if delay_s > 0.0:
            time.sleep(delay_s)

        qc = QuantumCircuit(num_qubits, num_qubits)
        for g in gates:
            name = str(g["gate"]).lower()
            qubits = [int(q) for q in g["qubits"]]
            params = [float(p) for p in (g.get("params") or [])]
            if name in {"h", "x", "y", "z", "s", "t"}:
                getattr(qc, name)(qubits[0])
            elif name in {"rx", "ry", "rz"}:
                getattr(qc, name)(params[0], qubits[0])
            elif name in {"cx", "cz", "swap"}:
                getattr(qc, name)(qubits[0], qubits[1])
            else:
                raise ValueError(f"Unsupported gate in isolated worker: {name}")
        qc.measure(range(num_qubits), range(num_qubits))

        sim = AerSimulator()
        transpiled = transpile(qc, sim)
        job = sim.run(transpiled, shots=shots, seed_simulator=seed)
        counts = {str(k): int(v) for k, v in job.result().get_counts().items()}
        total = sum(counts.values())
        probs = {k: round(v / total, 6) for k, v in counts.items()} if total > 0 else {}
        res_digest = hashlib.sha256(
            json.dumps(counts, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        result_queue.put({
            "ok": True,
            "counts": counts,
            "probabilities": probs,
            "result_digest": res_digest,
            "backend_name": "aer_simulator",
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        })
    except Exception as exc:
        result_queue.put({
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        })


class ProcessIsolatedExecutor:
    """Manages process-isolated quantum jobs with enforceable deadlines and cancellation."""

    def __init__(self, admission_manager: ResourceAdmissionManager = DEFAULT_ADMISSION_MANAGER) -> None:
        self._admission = admission_manager
        self._ctx = multiprocessing.get_context("spawn")
        self._lock = threading.Lock()
        self._jobs: Dict[str, JobRecord] = {}
        self._procs: Dict[str, Any] = {}

    def get_job(self, job_id: str) -> Optional[JobRecord]:
        with self._lock:
            return self._jobs.get(job_id)

    def execute_sync(
        self,
        num_qubits: int,
        gates: List[Dict[str, Any]],
        shots: int,
        seed: Optional[int] = None,
        timeout_seconds: float = 15.0,
        simulation_method: str = "statevector",
        debug_sleep_seconds: float = 0.0,
    ) -> JobRecord:
        """Run a circuit in an isolated subprocess with admission, timeout, and cleanup."""
        job_id = f"MQR-JOB-{uuid.uuid4().hex[:12].upper()}"
        record = JobRecord(
            job_id=job_id,
            num_qubits=num_qubits,
            shots=shots,
            simulation_method=simulation_method,
        )
        with self._lock:
            self._jobs[job_id] = record

        record.transition(JobState.VALIDATING)
        if num_qubits < 1 or shots < 1 or timeout_seconds <= 0:
            record.error = "Invalid num_qubits, shots, or timeout_seconds"
            record.transition(JobState.FAILED)
            return record

        reservation, rejection = self._admission.admit_and_reserve(
            num_qubits=num_qubits,
            simulation_method=simulation_method,
        )
        if rejection is not None:
            record.error = f"{rejection.get('status', 'ADMISSION_REJECTED')}: {rejection.get('error', 'Resource limit exceeded')}"
            record.transition(JobState.FAILED)
            return record

        record.transition(JobState.ADMITTED)
        q = self._ctx.Queue(maxsize=1)
        payload = {
            "num_qubits": num_qubits,
            "gates": gates,
            "shots": shots,
            "seed": seed,
            "debug_sleep_seconds": debug_sleep_seconds,
        }
        proc = self._ctx.Process(target=_aer_subprocess_worker, args=(payload, q), daemon=True)

        t0 = time.perf_counter()
        try:
            with self._lock:
                self._procs[job_id] = proc
            record.transition(JobState.RUNNING)
            proc.start()
            proc.join(timeout=timeout_seconds)

            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=3.0)
                if proc.is_alive():
                    proc.kill()
                    proc.join(timeout=2.0)
                with self._lock:
                    if record.state == JobState.CANCEL_REQUESTED:
                        record.transition(JobState.CANCELLED)
                        record.error = "Job cancelled and subprocess terminated."
                    elif record.state not in TERMINAL_STATES:
                        record.transition(JobState.TIMED_OUT)
                        record.error = f"Execution exceeded deadline ({timeout_seconds}s); subprocess terminated."
                record.exit_code = proc.exitcode
                record.duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                return record

            record.exit_code = proc.exitcode
            record.duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)

            with self._lock:
                if record.state == JobState.CANCEL_REQUESTED:
                    record.transition(JobState.CANCELLED)
                    record.error = "Job cancelled before completion; result discarded."
                    return record

            if not q.empty():
                msg = q.get_nowait()
                if msg.get("ok"):
                    with self._lock:
                        if record.state == JobState.RUNNING:
                            record.result = msg
                            record.transition(JobState.COMPLETED)
                    return record
                else:
                    record.error = msg.get("error", "Subprocess execution failed")
                    record.transition(JobState.FAILED)
                    return record
            else:
                record.error = f"Worker subprocess exited unexpectedly (exit_code={proc.exitcode})"
                record.transition(JobState.FAILED)
                return record
        finally:
            with self._lock:
                self._procs.pop(job_id, None)
            try:
                q.close()
                q.join_thread()
            except Exception:
                pass
            # Resource reservation is released ONLY after the subprocess has exited.
            self._admission.release(reservation)

    def cancel_job(self, job_id: str) -> Optional[JobRecord]:
        """Request cancellation and terminate any active subprocess."""
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return None
            if record.state in TERMINAL_STATES:
                return record
            if record.state in {JobState.CREATED, JobState.VALIDATING, JobState.QUEUED, JobState.ADMITTED}:
                record.transition(JobState.CANCELLED)
                record.error = "Job cancelled prior to execution."
                return record
            if record.state == JobState.RUNNING:
                record.transition(JobState.CANCEL_REQUESTED)
            proc = self._procs.get(job_id)

        if proc is not None and proc.is_alive():
            proc.terminate()
            proc.join(timeout=3.0)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=2.0)
        with self._lock:
            if record.state == JobState.CANCEL_REQUESTED:
                record.transition(JobState.CANCELLED)
                record.error = "Job cancelled and subprocess terminated."
        return record


DEFAULT_PROCESS_EXECUTOR = ProcessIsolatedExecutor()
