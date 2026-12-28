"""FastAPI router for ENG-009 quantum primitives and process-isolated execution."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from src.quantum.primitives import (
    AdmissionRejectedError,
    BatchExpectationRequest,
    ExpectationRequest,
    SamplingRequest,
    estimate_expectation,
    run_batch_expectation,
    run_sampling,
)
from src.quantum.process_executor import DEFAULT_PROCESS_EXECUTOR

router = APIRouter(prefix="/api/v1/quantum", tags=["Quantum Primitives"])


class IsolatedJobRequest(BaseModel):
    num_qubits: int = Field(..., ge=1, le=29)
    gates: List[Dict[str, Any]]
    shots: int = Field(1024, ge=100, le=100000)
    seed: Optional[int] = None
    timeout_seconds: float = Field(15.0, gt=0.0, le=120.0)


@router.post("/sample", summary="Execute typed quantum sampling primitive")
def sample_endpoint(req: SamplingRequest):
    try:
        return run_sampling(req).model_dump()
    except AdmissionRejectedError as exc:
        raise HTTPException(status_code=exc.http_status, detail={"code": exc.status, "detail": exc.detail})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/expectation", summary="Estimate observable expectation value (exact or sampled)")
def expectation_endpoint(req: ExpectationRequest):
    try:
        return estimate_expectation(req).model_dump()
    except AdmissionRejectedError as exc:
        raise HTTPException(status_code=exc.http_status, detail={"code": exc.status, "detail": exc.detail})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/batch/expectation", summary="Execute bounded batch of parameterized expectation estimations")
def batch_expectation_endpoint(req: BatchExpectationRequest):
    try:
        return run_batch_expectation(req).model_dump()
    except AdmissionRejectedError as exc:
        raise HTTPException(status_code=exc.http_status, detail={"code": exc.status, "detail": exc.detail})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/jobs", summary="Execute a circuit in a process-isolated worker with enforceable deadline")
def isolated_job_endpoint(req: IsolatedJobRequest):
    rec = DEFAULT_PROCESS_EXECUTOR.execute_sync(
        num_qubits=req.num_qubits,
        gates=req.gates,
        shots=req.shots,
        seed=req.seed,
        timeout_seconds=req.timeout_seconds,
    )
    return {
        "job_id": rec.job_id,
        "state": rec.state.value,
        "exit_code": rec.exit_code,
        "duration_ms": rec.duration_ms,
        "result": rec.result,
        "error": rec.error,
    }


@router.get("/jobs/{job_id}", summary="Inspect process-isolated job state")
def get_job_endpoint(job_id: str):
    rec = DEFAULT_PROCESS_EXECUTOR.get_job(job_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
    return {
        "job_id": rec.job_id,
        "state": rec.state.value,
        "exit_code": rec.exit_code,
        "duration_ms": rec.duration_ms,
        "result": rec.result,
        "error": rec.error,
    }


@router.post("/jobs/{job_id}/cancel", summary="Cancel a process-isolated job")
def cancel_job_endpoint(job_id: str):
    rec = DEFAULT_PROCESS_EXECUTOR.cancel_job(job_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
    return {
        "job_id": rec.job_id,
        "state": rec.state.value,
        "exit_code": rec.exit_code,
        "error": rec.error,
    }
