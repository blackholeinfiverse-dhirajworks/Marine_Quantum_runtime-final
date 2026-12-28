"""Tests for ENG-009 Phases 5-8 & 10: Process Isolation, Sampling, Expectation, Batching, Noise."""

import math
import pytest

from src.quantum.primitives import (
    BatchExpectationRequest,
    ExpectationRequest,
    GateInstruction,
    NoiseModelConfig,
    PauliTerm,
    SamplingRequest,
    estimate_expectation,
    run_batch_expectation,
    run_sampling,
)
from src.quantum.process_executor import (
    InvalidJobTransitionError,
    JobRecord,
    JobState,
    ProcessIsolatedExecutor,
)
from src.quantum.resource_admission import ResourceAdmissionManager


def test_job_lifecycle_legal_and_illegal_transitions():
    rec = JobRecord(job_id="J-1", num_qubits=2, shots=100)
    rec.transition(JobState.VALIDATING)
    rec.transition(JobState.ADMITTED)
    rec.transition(JobState.RUNNING)
    rec.transition(JobState.CANCEL_REQUESTED)
    rec.transition(JobState.CANCELLED)
    with pytest.raises(InvalidJobTransitionError):
        rec.transition(JobState.COMPLETED)


def test_process_isolated_execution_and_timeout_termination():
    mgr = ResourceAdmissionManager()
    executor = ProcessIsolatedExecutor(admission_manager=mgr)

    # 1. Normal Bell-state execution in isolated subprocess
    rec = executor.execute_sync(
        num_qubits=2,
        gates=[{"gate": "h", "qubits": [0]}, {"gate": "cx", "qubits": [0, 1]}],
        shots=200,
        seed=42,
        timeout_seconds=15.0,
    )
    assert rec.state == JobState.COMPLETED
    assert rec.result is not None
    assert set(rec.result["counts"].keys()).issubset({"00", "11"})
    assert mgr.snapshot()["active_reservations"] == 0

    # 2. Timeout terminates subprocess and releases reservation only after exit
    timed = executor.execute_sync(
        num_qubits=1,
        gates=[{"gate": "h", "qubits": [0]}],
        shots=100,
        timeout_seconds=0.2,
        debug_sleep_seconds=5.0,
    )
    assert timed.state == JobState.TIMED_OUT
    assert timed.result is None
    assert mgr.snapshot()["active_reservations"] == 0


def test_sampling_primitive_reproducibility_and_standard_error():
    req = SamplingRequest(
        num_qubits=2,
        gates=[GateInstruction(gate="h", qubits=[0]), GateInstruction(gate="cx", qubits=[0, 1])],
        shots=1000,
        seed=123,
    )
    r1 = run_sampling(req)
    r2 = run_sampling(req)
    assert r1.counts == r2.counts
    assert r1.result_digest == r2.result_digest
    assert r1.effective_shots == 1000
    for k, se in r1.bernoulli_standard_errors.items():
        p = r1.empirical_probabilities[k]
        assert abs(se - math.sqrt(p * (1.0 - p) / 1000)) < 1e-4


@pytest.mark.parametrize("theta", [0.0, math.pi / 4, math.pi / 2, math.pi, 3 * math.pi / 2])
def test_expectation_exact_analytical_ry(theta):
    req = ExpectationRequest(
        num_qubits=1,
        gates=[GateInstruction(gate="ry", qubits=[0], params=["theta"])],
        observable=[PauliTerm(pauli="Z", coeff=1.0)],
        mode="exact",
        parameter_values={"theta": theta},
    )
    res = estimate_expectation(req)
    assert abs(res.expectation_value - math.cos(theta)) < 1e-8
    assert res.standard_error == 0.0

    req_x = ExpectationRequest(
        num_qubits=1,
        gates=[GateInstruction(gate="ry", qubits=[0], params=["theta"])],
        observable=[PauliTerm(pauli="X", coeff=1.0)],
        mode="exact",
        parameter_values={"theta": theta},
    )
    res_x = estimate_expectation(req_x)
    assert abs(res_x.expectation_value - math.sin(theta)) < 1e-8


def test_bell_state_expectations_exact_and_sampled():
    bell = [GateInstruction(gate="h", qubits=[0]), GateInstruction(gate="cx", qubits=[0, 1])]
    exact = estimate_expectation(ExpectationRequest(
        num_qubits=2,
        gates=bell,
        observable=[
            PauliTerm(pauli="ZZ", coeff=1.0),
            PauliTerm(pauli="XX", coeff=1.0),
            PauliTerm(pauli="YY", coeff=-1.0),
        ],
        mode="exact",
    ))
    assert abs(exact.expectation_value - 3.0) < 1e-8

    sampled = estimate_expectation(ExpectationRequest(
        num_qubits=2,
        gates=bell,
        observable=[PauliTerm(pauli="ZZ", coeff=1.0), PauliTerm(pauli="IZ", coeff=1.0)],
        mode="sampled",
        shots=4000,
        seed=7,
    ))
    assert abs(sampled.term_results[0].expectation - 1.0) < 0.05
    assert abs(sampled.term_results[1].expectation - 0.0) < 0.08


def test_batch_expectation_and_noise_model():
    thetas = [0.0, math.pi / 2, math.pi]
    batch = run_batch_expectation(BatchExpectationRequest(
        num_qubits=1,
        gates=[GateInstruction(gate="ry", qubits=[0], params=["theta"])],
        observable=[PauliTerm(pauli="Z", coeff=1.0)],
        parameter_sets=[{"theta": t} for t in thetas],
        mode="exact",
    ))
    assert batch.batch_size == 3
    for idx, t in enumerate(thetas):
        assert abs(batch.results[idx].expectation_value - math.cos(t)) < 1e-8

    noisy = run_sampling(SamplingRequest(
        num_qubits=1,
        gates=[GateInstruction(gate="x", qubits=[0])],
        shots=1000,
        seed=9,
        noise_model=NoiseModelConfig(bit_flip_p=0.1),
    ))
    assert noisy.scientific_classification == "NOISY_SIMULATOR"
    assert noisy.counts.get("0", 0) > 0
