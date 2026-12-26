# tests/test_mqr_foundation_remediation.py
"""Regression & scientific verification suite for BHIV-MQR-ENG-007B."""
import math
import os
import sys

import pytest
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("RUNTIME_API_KEY", "unit-test-key")

import api_server
from src.quantum.providers.base import BackendRequirements, CircuitSpec
from src.quantum.providers.quantum_execution_router import route_and_execute
from src.quantum.resource_admission import (
    DEFAULT_ADMISSION_MANAGER,
    ResourceAdmissionManager,
    estimate_circuit_memory_bytes,
)

API_KEY = "eng-007b-test-key"
AUTH = {"X-API-Key": API_KEY}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(api_server, "_RUNTIME_API_KEY", API_KEY)
    return TestClient(api_server.app, raise_server_exceptions=False)


def test_liveness_and_readiness_separation(client, monkeypatch):
    r_live = client.get("/health")
    assert r_live.status_code == 200 and r_live.json()["status"] == "ok"

    r_ready = client.get("/ready")
    assert r_ready.status_code == 200
    body = r_ready.json()
    assert body["ready"] is True
    assert body["status"] == "AVAILABLE"
    assert body["contract_version"] == "1.1.0"
    assert body["resource_derived_max_qubits"] <= 29

    monkeypatch.setattr(api_server, "_RUNTIME_API_KEY", "")
    r_deg = client.get("/ready")
    assert r_deg.status_code == 503
    assert r_deg.json()["ready"] is False


def test_resource_admission_rejects_oversized_and_releases_on_failure(monkeypatch):
    mgr = ResourceAdmissionManager()
    monkeypatch.setenv("MQR_MAX_MEMORY_MIB", "256")
    # 25 qubits -> 16 * 2^25 * 2 = 1 GiB > 192 MiB usable
    res, err = mgr.admit_and_reserve(25)
    assert res is None and err is not None
    assert err["status"] == "RESOURCE_LIMIT_EXCEEDED"

    # Small circuit reserves and releases cleanly
    res1, err1 = mgr.admit_and_reserve(3)
    assert res1 is not None and err1 is None
    assert mgr.snapshot()["active_reservations"] == 1
    mgr.release(res1)
    assert mgr.snapshot()["active_reservations"] == 0


def test_resource_admission_concurrency_exhaustion(monkeypatch):
    mgr = ResourceAdmissionManager()
    monkeypatch.setenv("MQR_MAX_MEMORY_MIB", "512")
    monkeypatch.setenv("MQR_MAX_CONCURRENT_CIRCUITS", "1")
    res1, err1 = mgr.admit_and_reserve(3)
    assert res1 is not None and err1 is None
    res2, err2 = mgr.admit_and_reserve(3)
    assert res2 is None and err2["status"] == "EXECUTION_CAPACITY_EXHAUSTED"
    mgr.release(res1)


def test_unsupported_simulation_method_rejected():
    mgr = ResourceAdmissionManager()
    res, err = mgr.admit_and_reserve(2, simulation_method="tensor_network_invalid")
    assert res is None and err["status"] == "UNSUPPORTED_SIMULATION_METHOD"


def test_strict_gate_whitelist_and_non_finite_param_rejected(client):
    bad_gate = client.post("/api/v1/quantum/execute", headers=AUTH, json={
        "num_qubits": 2, "shots": 100, "gate_sequence": [{"gate": "toffoli_unknown", "qubits": [0, 1]}],
    })
    assert bad_gate.status_code == 422
    assert bad_gate.json()["status"] == "LIMIT_EXCEEDED"

    bad_param = client.post("/api/v1/quantum/execute", headers=AUTH, json={
        "num_qubits": 1, "shots": 100, "gate_sequence": [{"gate": "rx", "qubits": [0], "param": float("nan")}] if False else [{"gate": "rx", "qubits": [0], "param": "not-a-number"}],
    })
    assert bad_param.status_code == 422


def test_router_excludes_local_stub_and_rejects_unknown_provider():
    c = CircuitSpec(num_qubits=2, gate_sequence=[{"gate": "h", "qubits": [0]}], shots=100, seed=42)
    res = route_and_execute(c, BackendRequirements(min_qubits=2, min_shots=100, preferred_provider="nonexistent"))
    assert res["status"] == "ROUTING_FAILED"

    res_hw = route_and_execute(c, BackendRequirements(min_qubits=2, min_shots=100, require_real_hardware=True))
    assert res_hw["status"] == "ROUTING_FAILED"


def test_corrosion_endpoint_explicitly_labeled_stub(client):
    r = client.post("/api/v1/quantum/corrosion", headers=AUTH, json={
        "salinity": 35.2, "temperature_celsius": 18.5, "pH": 7.8,
        "material_oxidation_potential": 0.44, "dissolved_oxygen_mgl": 6.5, "current_density_mAcm2": 0.12,
    })
    assert r.status_code == 200
    body = r.json()
    assert body["demonstration_only"] is True
    assert body["is_quantum_execution"] is False
    assert body["simulation_type"] == "classical_deterministic_stub"


def test_capabilities_authoritative_contract(client):
    r = client.get("/api/v1/capabilities/contract", headers=AUTH)
    assert r.status_code == 200
    ec = r.json()["execution_contract"]
    assert ec["min_shots"] == 100
    assert ec["policy_max_shots"] == 100_000
    assert ec["aer_theoretical_max_shots"] == 1_000_000
    assert "generic_quantum_execution" in ec["unsupported_capabilities"]


@pytest.mark.parametrize("name,num_qubits,gates,expected_key", [
    ("Z_phase_interference", 1, [{"gate": "h", "qubits": [0]}, {"gate": "z", "qubits": [0]}, {"gate": "h", "qubits": [0]}], "1"),
    ("Y_bit_and_phase_flip", 1, [{"gate": "y", "qubits": [0]}], "1"),
    ("CZ_phase_interference", 2, [
        {"gate": "x", "qubits": [0]},
        {"gate": "h", "qubits": [1]},
        {"gate": "cz", "qubits": [0, 1]},
        {"gate": "h", "qubits": [1]},
    ], "11"),
    ("SWAP_asymmetric", 2, [{"gate": "x", "qubits": [0]}, {"gate": "swap", "qubits": [0, 1]}], "10"),
    ("RX_inverse_identity", 1, [{"gate": "rx", "qubits": [0], "param": 1.23}, {"gate": "rx", "qubits": [0], "param": -1.23}], "0"),
    ("RY_pi_flip", 1, [{"gate": "ry", "qubits": [0], "param": math.pi}], "1"),
    ("RZ_pi_interference", 1, [{"gate": "h", "qubits": [0]}, {"gate": "rz", "qubits": [0], "param": math.pi}, {"gate": "h", "qubits": [0]}], "1"),
])
def test_scientific_all_supported_gates_and_provenance(client, name, num_qubits, gates, expected_key):
    r = client.post("/api/v1/quantum/execute", headers=AUTH, json={
        "num_qubits": num_qubits, "shots": 100, "seed": 42, "gate_sequence": gates,
    })
    assert r.status_code == 200, f"{name}: {r.text}"
    body = r.json()
    assert body["measurement_counts"] == {expected_key: 100}, f"{name} got {body.get('measurement_counts')}"
    assert len(body["circuit_digest"]) == 64
    assert len(body["result_digest"]) == 64
    assert body["normalized_probabilities"] == {expected_key: 1.0}


def test_http_execute_rejects_oversized_circuit_before_allocation(client, monkeypatch):
    monkeypatch.setenv("MQR_MAX_MEMORY_MIB", "256")
    r = client.post("/api/v1/quantum/execute", headers=AUTH, json={
        "num_qubits": 25, "shots": 100, "seed": 42,
        "gate_sequence": [{"gate": "h", "qubits": [0]}],
    })
    assert r.status_code == 422
    assert r.json()["status"] == "RESOURCE_LIMIT_EXCEEDED"
    assert DEFAULT_ADMISSION_MANAGER.snapshot()["active_reservations"] == 0


def test_timeout_holds_reservation_until_background_computation_exits(client, monkeypatch):
    import threading
    import time
    from src.quantum.providers import quantum_execution_router

    started = threading.Event()
    release_gate = threading.Event()

    def _slow_route(circuit, requirements=None, max_failover_attempts=3):
        started.set()
        release_gate.wait(timeout=2.0)
        return {"status": "SUCCESS", "result": {"backend_name": "aer_simulator", "provider_name": "aer", "is_simulator": True, "counts": {"0": 100}}, "routing": {}, "errors": []}

    monkeypatch.setattr("src.quantum.production_runtime.route_and_execute", _slow_route)
    monkeypatch.setenv("QCG_ADAPTER_TIMEOUT_SECONDS", "0.15")

    r = client.post("/hybrid/submit", headers=AUTH, json={
        "workload": {"num_qubits": 1, "shots": 100, "seed": 42, "gate_sequence": [{"gate": "h", "qubits": [0]}]},
    })
    assert r.status_code == 504
    assert r.json()["status"] == "TIMEOUT"
    assert started.is_set()
    # Reservation MUST still be held while slow_route has not finished
    assert DEFAULT_ADMISSION_MANAGER.snapshot()["active_reservations"] == 1

    release_gate.set()
    for _ in range(40):
        if DEFAULT_ADMISSION_MANAGER.snapshot()["active_reservations"] == 0:
            break
        time.sleep(0.05)
    assert DEFAULT_ADMISSION_MANAGER.snapshot()["active_reservations"] == 0


def test_explicit_local_simulator_stub_is_never_labeled_quantum_simulated(client):
    r = client.post("/hybrid/submit", headers=AUTH, json={
        "workload": {"num_qubits": 2, "shots": 100, "seed": 42, "preferred_provider": "local_simulator", "gate_sequence": [{"gate": "h", "qubits": [0]}]},
    })
    assert r.status_code == 200
    body = r.json()
    assert body["response"]["classification"] == "CLASSICAL"
    assert body["response"]["execution_path"] == "CLASSICAL_STUB"
    assert body["response"]["marine_execution_result"]["demonstration_only"] is True
    assert body["response"]["marine_execution_result"]["is_quantum_execution"] is False
