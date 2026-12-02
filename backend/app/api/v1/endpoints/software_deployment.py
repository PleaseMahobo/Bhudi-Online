from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.dependencies import current_tenant_user
from app.core.access_tiers import require_mfa_for_actions
from app.database.session import get_db
from app.models.software_deployment import DeploymentJob, DeploymentTarget
from app.schemas.software_deployment import (
    DeploymentEventResponse,
    DeploymentJobCreate,
    DeploymentJobResponse,
    DeploymentJobSummary,
    DeploymentJobUpdate,
    DeploymentTargetResponse,
    RollbackRequest,
    SoftwarePackageCreate,
    SoftwarePackageResponse,
    SoftwarePackageUpdate,
    TargetReportRequest,
)
from app.services.agent_auth_service import authenticate_agent, bearer_token
from app.services.device_access_service import DeviceAccessService
from app.services.software_deployment_service import SoftwareDeploymentService

router = APIRouter(prefix="/software-deployment", tags=["Software Deployment"])


def _require_package(db: Session, package_id: UUID, tenant_id: UUID, *, mutable: bool = False):
    package = SoftwareDeploymentService(db).get_package(package_id)
    if package is None or package.tenant_id not in (None, tenant_id):
        raise HTTPException(404, "Package not found")
    if mutable and package.tenant_id != tenant_id:
        raise HTTPException(404, "Package not found")
    return package


def _require_job(db: Session, job_id: UUID, tenant_id: UUID) -> DeploymentJob:
    job = SoftwareDeploymentService(db).get_job(job_id)
    if job is None or job.tenant_id != tenant_id:
        raise HTTPException(404, "Job not found")
    return job


def _require_agent_target(
    db: Session,
    *,
    job_id: UUID,
    target_id: UUID,
    agent_id: UUID,
    device_id: UUID,
    tenant_id: UUID,
) -> DeploymentTarget:
    target = (
        db.query(DeploymentTarget)
        .join(DeploymentJob, DeploymentJob.id == DeploymentTarget.job_id)
        .filter(
            DeploymentTarget.id == target_id,
            DeploymentTarget.job_id == job_id,
            DeploymentTarget.device_id == device_id,
            DeploymentTarget.agent_id == agent_id,
            DeploymentJob.tenant_id == tenant_id,
        )
        .one_or_none()
    )
    if target is None:
        raise HTTPException(404, "Deployment target not found")
    return target


@router.post("/packages", response_model=SoftwarePackageResponse, status_code=status.HTTP_201_CREATED)
def create_package(
    payload: SoftwarePackageCreate,
    db: Session = Depends(get_db),
    user=Depends(current_tenant_user),
    _mfa_user=Depends(require_mfa_for_actions),
):
    payload = payload.model_copy(update={"tenant_id": user.tenant_id})
    return SoftwareDeploymentService(db).create_package(payload)


@router.get("/packages", response_model=list[SoftwarePackageResponse])
def list_packages(
    package_type: str | None = None,
    active_only: bool = False,
    db: Session = Depends(get_db),
    user=Depends(current_tenant_user),
):
    return SoftwareDeploymentService(db).list_packages(
        tenant_id=user.tenant_id,
        package_type=package_type,
        active_only=active_only,
    )


@router.get("/packages/{package_id}", response_model=SoftwarePackageResponse)
def get_package(
    package_id: UUID,
    db: Session = Depends(get_db),
    user=Depends(current_tenant_user),
):
    return _require_package(db, package_id, user.tenant_id)


@router.patch("/packages/{package_id}", response_model=SoftwarePackageResponse)
def update_package(
    package_id: UUID,
    payload: SoftwarePackageUpdate,
    db: Session = Depends(get_db),
    user=Depends(current_tenant_user),
):
    _require_package(db, package_id, user.tenant_id, mutable=True)
    package = SoftwareDeploymentService(db).update_package(package_id, payload)
    if package is None:
        raise HTTPException(404, "Package not found")
    return package


@router.delete("/packages/{package_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_package(
    package_id: UUID,
    db: Session = Depends(get_db),
    user=Depends(current_tenant_user),
):
    _require_package(db, package_id, user.tenant_id, mutable=True)
    if not SoftwareDeploymentService(db).delete_package(package_id):
        raise HTTPException(404, "Package not found")


@router.post("/jobs", response_model=DeploymentJobResponse, status_code=status.HTTP_201_CREATED)
def create_job(
    payload: DeploymentJobCreate,
    db: Session = Depends(get_db),
    user=Depends(current_tenant_user),
    _mfa_user=Depends(require_mfa_for_actions),
):
    _require_package(db, payload.package_id, user.tenant_id)
    if not payload.device_ids or payload.hostnames:
        raise HTTPException(400, "Software deployment targets must be canonical Device IDs")
    access = DeviceAccessService(db)
    for device_id in payload.device_ids:
        access.get_agent_for_device(device_id=device_id, tenant_id=user.tenant_id)
    try:
        scoped_payload = payload.model_copy(
            update={
                "tenant_id": user.tenant_id,
                "created_by": str(user.id),
                "hostnames": [],
            }
        )
        return SoftwareDeploymentService(db).create_job(scoped_payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/jobs", response_model=list[DeploymentJobResponse])
def list_jobs(
    status: str | None = None,
    package_id: UUID | None = None,
    db: Session = Depends(get_db),
    user=Depends(current_tenant_user),
):
    return SoftwareDeploymentService(db).list_jobs(
        tenant_id=user.tenant_id,
        status=status,
        package_id=package_id,
    )


@router.get("/jobs/{job_id}", response_model=DeploymentJobResponse)
def get_job(job_id: UUID, db: Session = Depends(get_db), user=Depends(current_tenant_user)):
    _require_job(db, job_id, user.tenant_id)
    return SoftwareDeploymentService(db).get_job(job_id)


@router.patch("/jobs/{job_id}", response_model=DeploymentJobResponse)
def update_job(
    job_id: UUID,
    payload: DeploymentJobUpdate,
    db: Session = Depends(get_db),
    user=Depends(current_tenant_user),
):
    _require_job(db, job_id, user.tenant_id)
    job = SoftwareDeploymentService(db).update_job(job_id, payload)
    if job is None:
        raise HTTPException(404, "Job not found")
    return job


@router.post("/jobs/{job_id}/start", response_model=DeploymentJobResponse)
def start_job(job_id: UUID, db: Session = Depends(get_db), user=Depends(current_tenant_user), _mfa_user=Depends(require_mfa_for_actions)):
    _require_job(db, job_id, user.tenant_id)
    try:
        job = SoftwareDeploymentService(db).start_job(job_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if job is None:
        raise HTTPException(404, "Job not found")
    return job


@router.post("/jobs/{job_id}/cancel", response_model=DeploymentJobResponse)
def cancel_job(job_id: UUID, db: Session = Depends(get_db), user=Depends(current_tenant_user), _mfa_user=Depends(require_mfa_for_actions)):
    _require_job(db, job_id, user.tenant_id)
    job = SoftwareDeploymentService(db).cancel_job(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    return job


@router.get("/jobs/{job_id}/summary", response_model=DeploymentJobSummary)
def job_summary(job_id: UUID, db: Session = Depends(get_db), user=Depends(current_tenant_user)):
    _require_job(db, job_id, user.tenant_id)
    summary = SoftwareDeploymentService(db).job_summary(job_id)
    if summary is None:
        raise HTTPException(404, "Job not found")
    return summary


@router.get("/jobs/{job_id}/events", response_model=list[DeploymentEventResponse])
def list_events(job_id: UUID, db: Session = Depends(get_db), user=Depends(current_tenant_user)):
    _require_job(db, job_id, user.tenant_id)
    return SoftwareDeploymentService(db).list_events(job_id)


@router.post("/jobs/{job_id}/rollback", response_model=DeploymentJobResponse, status_code=status.HTTP_201_CREATED)
def rollback_job(
    job_id: UUID,
    payload: RollbackRequest,
    db: Session = Depends(get_db),
    user=Depends(current_tenant_user),
    _mfa_user=Depends(require_mfa_for_actions),
):
    _require_job(db, job_id, user.tenant_id)
    try:
        scoped_payload = payload.model_copy(update={"created_by": str(user.id)})
        return SoftwareDeploymentService(db).create_rollback(job_id, scoped_payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/agent/pending")
def agent_pending(
    agent_id: UUID = Query(...),
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    agent, device = authenticate_agent(db, agent_id=agent_id, token=bearer_token(authorization))
    items = SoftwareDeploymentService(db).pending_for_agent(
        tenant_id=device.tenant_id,
        device_id=device.id,
        agent_id=agent.id,
    )
    return {"deployments": items}


@router.post("/jobs/{job_id}/targets/{target_id}/report", response_model=DeploymentTargetResponse)
def report_target(
    job_id: UUID,
    target_id: UUID,
    payload: TargetReportRequest,
    agent_id: UUID = Query(...),
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    agent, device = authenticate_agent(db, agent_id=agent_id, token=bearer_token(authorization))
    _require_agent_target(
        db,
        job_id=job_id,
        target_id=target_id,
        agent_id=agent.id,
        device_id=device.id,
        tenant_id=device.tenant_id,
    )
    try:
        return SoftwareDeploymentService(db).report_target(job_id, target_id, payload)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/jobs/{job_id}/targets/{target_id}/payload")
def agent_payload(
    job_id: UUID,
    target_id: UUID,
    agent_id: UUID = Query(...),
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    agent, device = authenticate_agent(db, agent_id=agent_id, token=bearer_token(authorization))
    _require_agent_target(
        db,
        job_id=job_id,
        target_id=target_id,
        agent_id=agent.id,
        device_id=device.id,
        tenant_id=device.tenant_id,
    )
    try:
        return SoftwareDeploymentService(db).agent_payload(job_id, target_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
