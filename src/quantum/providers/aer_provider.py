# src/quantum/providers/aer_provider.py
# Aer Simulator Provider — REAL execution via qiskit-aer when installed.
# Lazy-loads qiskit and qiskit_aer on first execution to prevent slow startup
# and Windows faulthandler DLL initialization collisions during test collection.

import importlib.util
import threading
import time
from typing import Any, List, Optional, Tuple

from src.quantum.providers.base import (
    QuantumExecutionProvider, QuantumExecutionBackend,
    BackendCapabilities, BackendHealth, BackendStatus,
    CircuitSpec, ExecutionResult, ProviderUnavailableError,
)

_AER_LOCK = threading.Lock()
_AER_LOADED = False
_AER_AVAILABLE: Optional[bool] = None
_AER_IMPORT_ERROR: Optional[str] = None
_QuantumCircuit: Any = None
_transpile: Any = None
_AerSimulator: Any = None
_CACHED_SIM: Any = None


def _ensure_aer() -> Tuple[bool, Optional[str]]:
    global _AER_LOADED, _AER_AVAILABLE, _AER_IMPORT_ERROR
    global _QuantumCircuit, _transpile, _AerSimulator, _CACHED_SIM
    if _AER_LOADED:
        return bool(_AER_AVAILABLE), _AER_IMPORT_ERROR
    with _AER_LOCK:
        if _AER_LOADED:
            return bool(_AER_AVAILABLE), _AER_IMPORT_ERROR
        try:
            from qiskit import QuantumCircuit, transpile
            from qiskit_aer import AerSimulator
            _QuantumCircuit = QuantumCircuit
            _transpile = transpile
            _AerSimulator = AerSimulator
            _CACHED_SIM = AerSimulator()
            _AER_AVAILABLE = True
            _AER_IMPORT_ERROR = None
        except Exception as exc:
            _AER_AVAILABLE = False
            _AER_IMPORT_ERROR = str(exc)
        _AER_LOADED = True
    return bool(_AER_AVAILABLE), _AER_IMPORT_ERROR


def _probe_aer_spec() -> bool:
    """Fast non-blocking check before Aer is imported."""
    if _AER_LOADED:
        return bool(_AER_AVAILABLE)
    return (
        importlib.util.find_spec("qiskit") is not None
        and importlib.util.find_spec("qiskit_aer") is not None
    )


_GATE_DISPATCH = {
    "h":    lambda qc, q: qc.h(q[0]),
    "x":    lambda qc, q: qc.x(q[0]),
    "y":    lambda qc, q: qc.y(q[0]),
    "z":    lambda qc, q: qc.z(q[0]),
    "cx":   lambda qc, q: qc.cx(q[0], q[1]),
    "cz":   lambda qc, q: qc.cz(q[0], q[1]),
    "swap": lambda qc, q: qc.swap(q[0], q[1]),
    "rx":   lambda qc, q, p: qc.rx(p, q[0]),
    "ry":   lambda qc, q, p: qc.ry(p, q[0]),
    "rz":   lambda qc, q, p: qc.rz(p, q[0]),
}


def _build_qiskit_circuit(circuit: CircuitSpec):
    qc = _QuantumCircuit(circuit.num_qubits, circuit.num_qubits)
    for gate_spec in circuit.gate_sequence:
        gate = gate_spec["gate"]
        qubits = gate_spec["qubits"]
        if gate in ("rx", "ry", "rz"):
            param = gate_spec.get("param", 0.0)
            _GATE_DISPATCH[gate](qc, qubits, param)
        else:
            _GATE_DISPATCH[gate](qc, qubits)
    qc.measure(range(circuit.num_qubits), range(circuit.num_qubits))
    return qc


class AerSimulatorBackend(QuantumExecutionBackend):
    def __init__(self) -> None:
        self.name = "aer_simulator"
        self.capabilities = BackendCapabilities(
            max_qubits=29, max_shots=1_000_000, supports_noise=True,
            native_gates=list(_GATE_DISPATCH.keys()),
            is_simulator=True, is_real_hardware=False,
        )

    def execute(self, circuit: CircuitSpec) -> ExecutionResult:
        ok, err = _ensure_aer()
        if not ok:
            raise ProviderUnavailableError(
                f"qiskit-aer not available: {err}. Run: pip install qiskit qiskit-aer"
            )
        t0 = time.perf_counter()
        qc = _build_qiskit_circuit(circuit)
        sim = _CACHED_SIM
        transpiled = _transpile(qc, sim, seed_transpiler=circuit.seed)
        job = sim.run(transpiled, shots=circuit.shots, seed_simulator=circuit.seed)
        result = job.result()
        counts = {str(k): int(v) for k, v in result.get_counts().items()}
        elapsed_ms = (time.perf_counter() - t0) * 1000
        return ExecutionResult(
            provider_name="aer", backend_name=self.name,
            measurement_counts=counts, shots_used=circuit.shots,
            is_simulator=True, seed=circuit.seed, execution_time_ms=elapsed_ms,
        )

    def health(self, seq: int) -> BackendHealth:
        if _probe_aer_spec():
            return BackendHealth(
                provider_name="aer", backend_name=self.name,
                status=BackendStatus.AVAILABLE,
                reason="qiskit-aer installed and ready (lazy-loaded)",
                last_checked_seq=seq,
            )
        return BackendHealth(
            provider_name="aer", backend_name=self.name,
            status=BackendStatus.UNAVAILABLE,
            reason=f"qiskit-aer not installed: {_AER_IMPORT_ERROR}",
            last_checked_seq=seq,
        )


class AerProvider(QuantumExecutionProvider):
    provider_name = "aer"

    def __init__(self) -> None:
        self._backends = [AerSimulatorBackend()]

    def list_backends(self) -> List[QuantumExecutionBackend]:
        return list(self._backends)

    def get_backend(self, name: str) -> Optional[QuantumExecutionBackend]:
        for b in self._backends:
            if b.name == name:
                return b
        return None

    def negotiate(self, requirements) -> Optional[QuantumExecutionBackend]:
        for b in self._backends:
            if b.capabilities.satisfies(requirements):
                return b
        return None
