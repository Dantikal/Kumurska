from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.schemas import ErrorResponse
from app.modules.admin import service
from app.modules.admin.dependencies import (
    get_employee_claims,
    require_super_admin,
)
from app.modules.admin.models import Employee
from app.modules.admin.schemas import (
    EmployeeCreateRequest,
    EmployeeLoginRequest,
    EmployeeRead,
    EmployeeRoleUpdate,
)
from app.modules.admin.tokens import EmployeeAccessClaims
from app.modules.auth.dependencies import get_device_id
from app.modules.auth.schemas import RefreshRequest, TokenResponse

router = APIRouter(prefix="/admin", tags=["admin"])


@router.post(
    "/auth/login",
    response_model=TokenResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
async def login(
    payload: EmployeeLoginRequest,
    db: AsyncSession = Depends(get_db),
    client_id: str = Depends(get_device_id),
) -> TokenResponse:
    return await service.login(
        db,
        payload.email,
        payload.password,
        client_id,
    )


@router.post(
    "/auth/refresh",
    response_model=TokenResponse,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
async def refresh(
    payload: RefreshRequest,
    db: AsyncSession = Depends(get_db),
    client_id: str = Depends(get_device_id),
) -> TokenResponse:
    return await service.refresh(
        db,
        payload.refresh_token,
        client_id,
    )


@router.post(
    "/auth/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses={401: {"model": ErrorResponse}},
)
async def logout(
    claims: EmployeeAccessClaims = Depends(get_employee_claims),
    db: AsyncSession = Depends(get_db),
) -> Response:
    await service.logout(
        db,
        claims.employee_id,
        claims.session_id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/employees",
    response_model=list[EmployeeRead],
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
    },
)
async def list_employees(
    db: AsyncSession = Depends(get_db),
    _actor: Employee = Depends(require_super_admin),
) -> list[EmployeeRead]:
    return await service.list_employees(db)


@router.post(
    "/employees",
    response_model=EmployeeRead,
    status_code=status.HTTP_201_CREATED,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
async def create_employee(
    payload: EmployeeCreateRequest,
    db: AsyncSession = Depends(get_db),
    actor: Employee = Depends(require_super_admin),
) -> EmployeeRead:
    return await service.create_employee(db, actor.id, payload)


@router.patch(
    "/employees/{employee_id}/role",
    response_model=EmployeeRead,
    responses={
        401: {"model": ErrorResponse},
        403: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
    },
)
async def update_employee_role(
    employee_id: UUID,
    payload: EmployeeRoleUpdate,
    db: AsyncSession = Depends(get_db),
    actor: Employee = Depends(require_super_admin),
) -> EmployeeRead:
    return await service.update_employee_role(
        db,
        actor.id,
        employee_id,
        payload,
    )
