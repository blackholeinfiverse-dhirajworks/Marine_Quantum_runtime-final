"""Typed Quantum Primitives for Marine Quantum Runtime (ENG-009 Phases 6-8 & 10).

Provides:
- Typed Sampling primitive (`run_sampling`) with Bernoulli standard errors and digests.
- Observable Expectation Estimation primitive (`estimate_expectation`) supporting
  both `exact` (statevector) and `sampled` (shot-based Pauli basis rotation) modes.
- Parameterized circuit binding & bounded batch execution (`run_batch_expectation`).
- Versioned, non-executable physical noise model builder (`NoiseModelConfig`).
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from typing import Any, Dict, List, Literal, Optional, Sequence

from pydantic import BaseModel, Field, field_validator

from src.quantum.resource_admission import (
    DEFAULT_ADMISSION_MANAGER,
    ResourceAdmissionManager,
)

MAX_BATCH_SIZE = 64
VALID_PAULIS = frozenset({"I", "X", "Y", "Z"})


class NoiseModelConfig(BaseModel):
    """Versioned physical noise model configuration (no arbitrary code execution)."""

    schema_version: str = "1.0.0"
    depolarizing_1q_p: float = Field(0.0, ge=0.0, le=1.0)
    depolarizing_2q_p: float = Field(0.0, ge=0.0, le=1.0)
    bit_flip_p: float = Field(0.0, ge=0.0, le=1.0)
    phase_flip_p: float = Field(0.0, ge=0.0, le=1.0)
    readout_error_p: float = Field(0.0, ge=0.0, le=0.5)


class GateInstruction(BaseModel):
    gate: str
    qubits: List[int]
    params: Optional[List[Any]] = None


class SamplingRequest(BaseModel):
    num_qubits: int = Field(..., ge=1, le=29)
    gates: List[GateInstruction]
    shots: int = Field(1024, ge=100, le=100000)
    seed: Optional[int] = None
    parameter_values: Optional[Dict[str, float]] = None
    noise_model: Optional[NoiseModelConfig] = None

    @field_validator("parameter_values")
    @classmethod
    def _validate_params(cls, v: Optional[Dict[str, float]]) -> Optional[Dict[str, float]]:
        if v is None:
            return v
        for k, val in v.items():
            if not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError(f"Non-finite parameter value for '{k}': {val}")
        return {str(k): float(val) for k, val in v.items()}


class SamplingResult(BaseModel):
    status: str = "COMPLETED"
    num_qubits: int
    effective_shots: int
    seed: Optional[int]
    counts: Dict[str, int]
    empirical_probabilities: Dict[str, float]
    bernoulli_standard_errors: Dict[str, float]
    circuit_digest: str
    result_digest: str
    backend_identity: str
    scientific_classification: str
    execution_duration_ms: float


class PauliTerm(BaseModel):
    pauli: str = Field(..., description="Qubit-ordered Pauli string (little-endian q_{n-1}...q_0), e.g. 'ZZ', 'XI'")
    coeff: float = 1.0

    @field_validator("pauli")
    @classmethod
    def _validate_pauli(cls, v: str) -> str:
        s = v.strip().upper()
        if not s or any(ch not in VALID_PAULIS for ch in s):
            raise ValueError(f"Invalid Pauli string '{v}': allowed characters are I, X, Y, Z")
        return s

    @field_validator("coeff")
    @classmethod
    def _validate_coeff(cls, v: float) -> float:
        if not math.isfinite(float(v)):
            raise ValueError("Observable coefficient must be finite and real (Hermitian).")
        return float(v)


class ExpectationRequest(BaseModel):
    num_qubits: int = Field(..., ge=1, le=29)
    gates: List[GateInstruction]
    observable: List[PauliTerm] = Field(..., min_length=1)
    mode: Literal["exact", "sampled"] = "exact"
    shots: int = Field(4096, ge=100, le=100000)
    seed: Optional[int] = None
    parameter_values: Optional[Dict[str, float]] = None
    noise_model: Optional[NoiseModelConfig] = None

    @field_validator("parameter_values")
    @classmethod
    def _validate_params(cls, v: Optional[Dict[str, float]]) -> Optional[Dict[str, float]]:
        if v is None:
            return v
        for k, val in v.items():
            if not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError(f"Non-finite parameter value for '{k}': {val}")
        return {str(k): float(val) for k, val in v.items()}


class PauliTermResult(BaseModel):
    pauli: str
    coeff: float
    expectation: float
    standard_error: float


class ExpectationResult(BaseModel):
    status: str = "COMPLETED"
    mode: Literal["exact", "sampled"]
    expectation_value: float
    standard_error: float
    effective_shots: Optional[int]
    term_results: List[PauliTermResult]
    circuit_digest: str
    result_digest: str
    backend_identity: str
    scientific_classification: str
    execution_duration_ms: float


class BatchExpectationRequest(BaseModel):
    num_qubits: int = Field(..., ge=1, le=29)
    gates: List[GateInstruction]
    observable: List[PauliTerm] = Field(..., min_length=1)
    parameter_sets: List[Dict[str, float]] = Field(..., min_length=1, max_length=MAX_BATCH_SIZE)
    mode: Literal["exact", "sampled"] = "exact"
    shots: int = Field(4096, ge=100, le=100000)
    seed: Optional[int] = None
    noise_model: Optional[NoiseModelConfig] = None

    @field_validator("parameter_sets")
    @classmethod
    def _validate_param_sets(cls, sets: List[Dict[str, float]]) -> List[Dict[str, float]]:
        if not sets:
            raise ValueError("parameter_sets cannot be empty")
        expected_keys = set(sets[0].keys())
        cleaned: List[Dict[str, float]] = []
        for idx, pset in enumerate(sets):
            if set(pset.keys()) != expected_keys:
                raise ValueError(f"Inconsistent parameter keys at batch index {idx}")
            row: Dict[str, float] = {}
            for k, val in pset.items():
                if not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                    raise ValueError(f"Non-finite parameter '{k}' at batch index {idx}: {val}")
                row[str(k)] = float(val)
            cleaned.append(row)
        return cleaned


class BatchExpectationResult(BaseModel):
    status: str = "COMPLETED"
    batch_size: int
    results: List[ExpectationResult]
    total_duration_ms: float


def _resolve_gate_params(
    raw_params: Optional[Sequence[Any]],
    parameter_values: Optional[Dict[str, float]],
) -> List[float]:
    if not raw_params:
        return []
    resolved: List[float] = []
    for p in raw_params:
        if isinstance(p, str):
            if parameter_values is None or p not in parameter_values:
                raise ValueError(f"Missing parameter binding for symbolic parameter '{p}'")
            val = float(parameter_values[p])
        else:
            val = float(p)
        if not math.isfinite(val):
            raise ValueError(f"Non-finite resolved gate parameter: {val}")
        resolved.append(val)
    return resolved


def _build_circuit(
    num_qubits: int,
    gates: Sequence[GateInstruction],
    parameter_values: Optional[Dict[str, float]] = None,
    add_measurements: bool = False,
):
    from qiskit import QuantumCircuit

    qc = QuantumCircuit(num_qubits, num_qubits if add_measurements else 0)
    for g in gates:
        name = g.gate.strip().lower()
        qubits = [int(q) for q in g.qubits]
        if any(q < 0 or q >= num_qubits for q in qubits):
            raise ValueError(f"Qubit index out of range [0, {num_qubits - 1}]: {qubits}")
        params = _resolve_gate_params(g.params, parameter_values)
        if name in {"h", "x", "y", "z", "s", "t"}:
            if len(qubits) != 1 or params:
                raise ValueError(f"Gate '{name}' requires 1 qubit and 0 params")
            getattr(qc, name)(qubits[0])
        elif name in {"rx", "ry", "rz"}:
            if len(qubits) != 1 or len(params) != 1:
                raise ValueError(f"Gate '{name}' requires 1 qubit and 1 param")
            getattr(qc, name)(params[0], qubits[0])
        elif name in {"cx", "cz", "swap"}:
            if len(qubits) != 2 or qubits[0] == qubits[1] or params:
                raise ValueError(f"Gate '{name}' requires 2 distinct qubits and 0 params")
            getattr(qc, name)(qubits[0], qubits[1])
        else:
            raise ValueError(f"Unsupported gate '{name}'")
    if add_measurements:
        qc.measure(range(num_qubits), range(num_qubits))
    return qc


def build_aer_noise_model(cfg: Optional[NoiseModelConfig]):
    """Build a Qiskit Aer NoiseModel from validated physical parameters."""
    if cfg is None:
        return None
    from qiskit_aer.noise import NoiseModel, ReadoutError, depolarizing_error, pauli_error

    noise_model = NoiseModel()
    if cfg.depolarizing_1q_p > 0.0:
        noise_model.add_all_qubit_quantum_error(
            depolarizing_error(cfg.depolarizing_1q_p, 1), ["h", "x", "y", "z", "s", "t", "rx", "ry", "rz"]
        )
    if cfg.depolarizing_2q_p > 0.0:
        noise_model.add_all_qubit_quantum_error(
            depolarizing_error(cfg.depolarizing_2q_p, 2), ["cx", "cz", "swap"]
        )
    if cfg.bit_flip_p > 0.0:
        err = pauli_error([("X", cfg.bit_flip_p), ("I", 1.0 - cfg.bit_flip_p)])
        noise_model.add_all_qubit_quantum_error(err, ["h", "x", "y", "z", "s", "t", "rx", "ry", "rz"])
    if cfg.phase_flip_p > 0.0:
        err = pauli_error([("Z", cfg.phase_flip_p), ("I", 1.0 - cfg.phase_flip_p)])
        noise_model.add_all_qubit_quantum_error(err, ["h", "x", "y", "z", "s", "t", "rx", "ry", "rz"])
    if cfg.readout_error_p > 0.0:
        p = cfg.readout_error_p
        noise_model.add_all_qubit_readout_error(ReadoutError([[1.0 - p, p], [p, 1.0 - p]]))
    return noise_model


def _digest_obj(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


class AdmissionRejectedError(ValueError):
    """Raised when ResourceAdmissionManager rejects a circuit workload."""

    def __init__(self, status: str, detail: str, http_status: int = 429) -> None:
        super().__init__(f"{status}: {detail}")
        self.status = status
        self.detail = detail
        self.http_status = http_status


def run_sampling(
    req: SamplingRequest,
    admission: ResourceAdmissionManager = DEFAULT_ADMISSION_MANAGER,
) -> SamplingResult:
    """Execute a typed quantum sampling workload on AerSimulator."""
    t0 = time.perf_counter()
    resv, rejection = admission.admit_and_reserve(req.num_qubits, simulation_method="statevector")
    if rejection is not None:
        raise AdmissionRejectedError(
            status=str(rejection.get("status", "ADMISSION_REJECTED")),
            detail=str(rejection.get("error", "Resource admission rejected")),
            http_status=429 if "CONCURRENCY" in str(rejection.get("status", "")) else 422,
        )
    try:
        from qiskit import transpile
        from qiskit_aer import AerSimulator

        qc = _build_circuit(req.num_qubits, req.gates, req.parameter_values, add_measurements=True)
        noise = build_aer_noise_model(req.noise_model)
        sim = AerSimulator(noise_model=noise) if noise is not None else AerSimulator()
        transpiled = transpile(qc, sim)
        job = sim.run(transpiled, shots=req.shots, seed_simulator=req.seed)
        counts = {str(k): int(v) for k, v in job.result().get_counts().items()}
        total = sum(counts.values())
        probs = {k: round(v / total, 6) for k, v in counts.items()} if total > 0 else {}
        stderrs = {
            k: round(math.sqrt((v / total) * (1.0 - (v / total)) / total), 6) for k, v in counts.items()
        } if total > 0 else {}

        c_digest = _digest_obj({
            "num_qubits": req.num_qubits,
            "gates": [g.model_dump() for g in req.gates],
            "parameter_values": req.parameter_values,
        })
        r_digest = _digest_obj(counts)
        return SamplingResult(
            num_qubits=req.num_qubits,
            effective_shots=total,
            seed=req.seed,
            counts=counts,
            empirical_probabilities=probs,
            bernoulli_standard_errors=stderrs,
            circuit_digest=c_digest,
            result_digest=r_digest,
            backend_identity="aer_simulator_noisy" if noise is not None else "aer_simulator",
            scientific_classification="NOISY_SIMULATOR" if noise is not None else "CLASSICAL_SIMULATOR",
            execution_duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )
    finally:
        admission.release(resv)


def estimate_expectation(
    req: ExpectationRequest,
    admission: ResourceAdmissionManager = DEFAULT_ADMISSION_MANAGER,
) -> ExpectationResult:
    """Estimate observable expectation values in exact (statevector) or sampled mode."""
    t0 = time.perf_counter()
    for term in req.observable:
        if len(term.pauli) != req.num_qubits:
            raise ValueError(
                f"Pauli string '{term.pauli}' length {len(term.pauli)} != num_qubits {req.num_qubits}"
            )
    if req.mode == "exact" and req.noise_model is not None:
        raise ValueError("Noise models require mode='sampled' (or density_matrix); exact statevector mode is noiseless.")

    resv, rejection = admission.admit_and_reserve(req.num_qubits, simulation_method="statevector")
    if rejection is not None:
        raise AdmissionRejectedError(
            status=str(rejection.get("status", "ADMISSION_REJECTED")),
            detail=str(rejection.get("error", "Resource admission rejected")),
            http_status=429 if "CONCURRENCY" in str(rejection.get("status", "")) else 422,
        )
    try:
        from qiskit import transpile
        from qiskit.quantum_info import Pauli, SparsePauliOp, Statevector
        from qiskit_aer import AerSimulator

        base_qc = _build_circuit(req.num_qubits, req.gates, req.parameter_values, add_measurements=False)
        term_results: List[PauliTermResult] = []
        total_exp = 0.0
        total_var = 0.0

        if req.mode == "exact":
            sv = Statevector.from_instruction(base_qc)
            for term in req.observable:
                op = SparsePauliOp(Pauli(term.pauli), coeffs=[1.0])
                val = float(sv.expectation_value(op).real)
                total_exp += term.coeff * val
                term_results.append(PauliTermResult(
                    pauli=term.pauli,
                    coeff=term.coeff,
                    expectation=round(val, 10),
                    standard_error=0.0,
                ))
            eff_shots = None
            backend_id = "qiskit_statevector_exact"
            sci_class = "EXACT_STATEVECTOR_SIMULATION"
        else:
            noise = build_aer_noise_model(req.noise_model)
            sim = AerSimulator(noise_model=noise) if noise is not None else AerSimulator()
            for term_idx, term in enumerate(req.observable):
                # Qiskit Pauli string convention: index 0 of string is highest qubit (q_{n-1}),
                # index -1 is qubit 0 (q_0).
                if all(ch == "I" for ch in term.pauli):
                    term_results.append(PauliTermResult(
                        pauli=term.pauli, coeff=term.coeff, expectation=1.0, standard_error=0.0
                    ))
                    total_exp += term.coeff * 1.0
                    continue

                rot_qc = base_qc.copy()
                active_bits: List[int] = []
                for q in range(req.num_qubits):
                    p_char = term.pauli[req.num_qubits - 1 - q]
                    if p_char == "X":
                        rot_qc.h(q)
                        active_bits.append(q)
                    elif p_char == "Y":
                        rot_qc.sdg(q)
                        rot_qc.h(q)
                        active_bits.append(q)
                    elif p_char == "Z":
                        active_bits.append(q)

                rot_qc.measure_all()
                transpiled = transpile(rot_qc, sim)
                term_seed = (req.seed + term_idx) if req.seed is not None else None
                counts = sim.run(transpiled, shots=req.shots, seed_simulator=term_seed).result().get_counts()
                n_shots = sum(counts.values())

                exp_val = 0.0
                for bitstring, count in counts.items():
                    parity = 0
                    for q in active_bits:
                        bit_char = bitstring[req.num_qubits - 1 - q]
                        if bit_char == "1":
                            parity ^= 1
                    sign = -1.0 if parity else 1.0
                    exp_val += sign * (count / n_shots)

                var_p = max(0.0, 1.0 - exp_val * exp_val)
                stderr = math.sqrt(var_p / n_shots) if n_shots > 0 else 0.0
                total_exp += term.coeff * exp_val
                total_var += (term.coeff ** 2) * (stderr ** 2)
                term_results.append(PauliTermResult(
                    pauli=term.pauli,
                    coeff=term.coeff,
                    expectation=round(exp_val, 8),
                    standard_error=round(stderr, 8),
                ))
            eff_shots = req.shots
            backend_id = "aer_simulator_noisy" if noise is not None else "aer_simulator"
            sci_class = "NOISY_SAMPLED_EXPECTATION" if noise is not None else "SAMPLED_EXPECTATION"

        total_stderr = math.sqrt(total_var)
        c_digest = _digest_obj({
            "num_qubits": req.num_qubits,
            "gates": [g.model_dump() for g in req.gates],
            "observable": [t.model_dump() for t in req.observable],
            "parameter_values": req.parameter_values,
            "mode": req.mode,
        })
        r_digest = _digest_obj({
            "expectation_value": round(total_exp, 10),
            "terms": [t.model_dump() for t in term_results],
        })
        return ExpectationResult(
            mode=req.mode,
            expectation_value=round(total_exp, 10),
            standard_error=round(total_stderr, 10),
            effective_shots=eff_shots,
            term_results=term_results,
            circuit_digest=c_digest,
            result_digest=r_digest,
            backend_identity=backend_id,
            scientific_classification=sci_class,
            execution_duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )
    finally:
        admission.release(resv)


def run_batch_expectation(
    req: BatchExpectationRequest,
    admission: ResourceAdmissionManager = DEFAULT_ADMISSION_MANAGER,
) -> BatchExpectationResult:
    """Execute a bounded batch of parameterized expectation estimations in deterministic order."""
    t0 = time.perf_counter()
    results: List[ExpectationResult] = []
    for idx, pset in enumerate(req.parameter_sets):
        item_seed = (req.seed + idx * 1000) if req.seed is not None else None
        item_req = ExpectationRequest(
            num_qubits=req.num_qubits,
            gates=req.gates,
            observable=req.observable,
            mode=req.mode,
            shots=req.shots,
            seed=item_seed,
            parameter_values=pset,
            noise_model=req.noise_model,
        )
        results.append(estimate_expectation(item_req, admission=admission))
    return BatchExpectationResult(
        batch_size=len(results),
        results=results,
        total_duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
    )
