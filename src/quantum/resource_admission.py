# src/quantum/resource_admission.py
"""Resource-aware quantum workload admission and atomic reservation."""
from __future__ import annotations

import math
import os
import threading
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


SUPPORTED_GATES = frozenset({"h", "x", "y", "z", "cx", "cz", "swap", "rx", "ry", "rz"})
SUPPORTED_SIMULATION_METHODS = frozenset({"statevector", "automatic"})
OVERHEAD_FACTOR = 2.0  # Accounts for transpiler, Qiskit circuit objects, and Aer scratch buffers
DEFAULT_CONSERVATIVE_MEMORY_MIB = 1024
DEFAULT_MAX_CONCURRENT = 4
DEFAULT_MAX_GATES = 10_000


def _detect_container_memory_bytes() -> Tuple[int, str]:
    """Detect cgroup v2/v1 memory limit; fall back to conservative configured budget."""
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read().strip()
            if raw and raw != "max":
                val = int(raw)
                # Ignore kernel sentinel values (>= 1 TiB)
                if 64 * 1024 * 1024 <= val < (1 << 40):
                    return val, f"cgroup:{path}"
        except (OSError, ValueError):
            continue

    env_mib = os.environ.get("MQR_MAX_MEMORY_MIB", "").strip()
    if env_mib:
        try:
            mib = int(env_mib)
            if mib >= 64:
                return mib * 1024 * 1024, "env:MQR_MAX_MEMORY_MIB"
        except ValueError:
            pass
    return DEFAULT_CONSERVATIVE_MEMORY_MIB * 1024 * 1024, "conservative_default_1024MiB"


def _worker_count() -> int:
    for key in ("WEB_CONCURRENCY", "WORKERS", "MQR_WORKERS"):
        raw = os.environ.get(key, "").strip()
        if raw:
            try:
                val = int(raw)
                if val >= 1:
                    return val
            except ValueError:
                pass
    return 1


def estimate_circuit_memory_bytes(num_qubits: int, simulation_method: str = "statevector") -> int:
    """Estimate memory bytes for statevector (16*2^n) or density_matrix (16*4^n) with overhead."""
    method = (simulation_method or "statevector").lower()
    if method == "density_matrix":
        raw = 16 * (4 ** num_qubits)
    else:
        raw = 16 * (2 ** num_qubits)
    return int(raw * OVERHEAD_FACTOR)


def derive_max_qubits(budget_bytes: int, simulation_method: str = "statevector") -> int:
    """Compute highest qubit count whose estimated memory fits inside budget_bytes."""
    for q in range(1, 30):
        if estimate_circuit_memory_bytes(q, simulation_method) > budget_bytes:
            return max(1, q - 1)
    return 29


def validate_gate_sequence_strict(num_qubits: int, gate_sequence: List[Dict[str, Any]]) -> List[str]:
    """Validate gate whitelist, finite parameters, qubit bounds, and gate-count cap."""
    errors: List[str] = []
    max_gates = int(os.environ.get("MQR_MAX_GATES", str(DEFAULT_MAX_GATES)))
    if len(gate_sequence) > max_gates:
        errors.append(f"gate_sequence length {len(gate_sequence)} exceeds max_gates={max_gates}")
        return errors

    for idx, spec in enumerate(gate_sequence):
        if not isinstance(spec, dict):
            errors.append(f"gate[{idx}] must be an object")
            continue
        gate = str(spec.get("gate", "")).lower().strip()
        if not gate:
            errors.append(f"gate[{idx}] missing gate name")
        elif gate not in SUPPORTED_GATES:
            errors.append(f"gate[{idx}] unsupported gate '{gate}'")
        qubits = spec.get("qubits")
        if not isinstance(qubits, list) or not qubits:
            errors.append(f"gate[{idx}] missing qubits list")
        else:
            if any((not isinstance(q, int) or isinstance(q, bool) or q < 0 or q >= num_qubits) for q in qubits):
                errors.append(f"gate[{idx}] qubit out of range [0, {num_qubits - 1}]")
            if len(set(qubits)) != len(qubits):
                errors.append(f"gate[{idx}] duplicate qubit index")
        if gate in ("rx", "ry", "rz"):
            param = spec.get("param", 0.0)
            if isinstance(param, bool) or not isinstance(param, (int, float)) or not math.isfinite(float(param)):
                errors.append(f"gate[{idx}] non-finite or invalid rotation param")
        if len(errors) >= 20:
            break
    return errors


@dataclass
class ResourceReservation:
    reservation_id: str
    estimated_bytes: int
    num_qubits: int


class ResourceAdmissionManager:
    """Thread-safe atomic memory and concurrency admission manager."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_bytes = 0
        self._active_count = 0
        self._reservations: Dict[str, ResourceReservation] = {}

    def budget_info(self) -> Dict[str, Any]:
        total_bytes, source = _detect_container_memory_bytes()
        workers = _worker_count()
        # Reserve 25% for Python/FastAPI/Qiskit runtime overhead, partition across workers
        usable_bytes = max(64 * 1024 * 1024, int((total_bytes * 0.75) / workers))
        max_concurrent = max(1, int(os.environ.get("MQR_MAX_CONCURRENT_CIRCUITS", str(DEFAULT_MAX_CONCURRENT))))
        return {
            "total_budget_bytes": total_bytes,
            "worker_usable_bytes": usable_bytes,
            "workers_partitioned": workers,
            "budget_source": source,
            "max_concurrent": max_concurrent,
            "resource_derived_max_qubits": derive_max_qubits(usable_bytes, "statevector"),
        }

    def admit_and_reserve(
        self, num_qubits: int, simulation_method: str = "statevector"
    ) -> Tuple[Optional[ResourceReservation], Optional[Dict[str, Any]]]:
        method = (simulation_method or "statevector").lower()
        if method not in SUPPORTED_SIMULATION_METHODS:
            return None, {
                "status": "UNSUPPORTED_SIMULATION_METHOD",
                "error": f"Simulation method '{simulation_method}' is not supported. Allowed: {sorted(SUPPORTED_SIMULATION_METHODS)}",
            }

        est_bytes = estimate_circuit_memory_bytes(num_qubits, method)
        info = self.budget_info()
        usable = info["worker_usable_bytes"]
        max_concurrent = info["max_concurrent"]

        if est_bytes > usable:
            return None, {
                "status": "RESOURCE_LIMIT_EXCEEDED",
                "error": (
                    f"Estimated workload memory {est_bytes} bytes ({num_qubits} qubits) "
                    f"exceeds worker usable budget {usable} bytes (derived max_qubits={info['resource_derived_max_qubits']})."
                ),
            }

        with self._lock:
            if self._active_count >= max_concurrent or (self._active_bytes + est_bytes) > usable:
                return None, {
                    "status": "EXECUTION_CAPACITY_EXHAUSTED",
                    "error": (
                        f"Concurrent capacity exhausted (active={self._active_count}/{max_concurrent}, "
                        f"reserved_bytes={self._active_bytes}/{usable})."
                    ),
                }
            res = ResourceReservation(
                reservation_id=uuid.uuid4().hex[:12],
                estimated_bytes=est_bytes,
                num_qubits=num_qubits,
            )
            self._active_bytes += est_bytes
            self._active_count += 1
            self._reservations[res.reservation_id] = res
            return res, None

    def release(self, reservation: Optional[ResourceReservation]) -> None:
        if reservation is None:
            return
        with self._lock:
            if reservation.reservation_id in self._reservations:
                self._reservations.pop(reservation.reservation_id, None)
                self._active_bytes = max(0, self._active_bytes - reservation.estimated_bytes)
                self._active_count = max(0, self._active_count - 1)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            info = self.budget_info()
            info["active_reservations"] = self._active_count
            info["active_reserved_bytes"] = self._active_bytes
            return info


DEFAULT_ADMISSION_MANAGER = ResourceAdmissionManager()
