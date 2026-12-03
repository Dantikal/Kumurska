import pytest
from sqlalchemy import select

from app.core.errors import ApiError
from app.core.passwords import hash_password
from app.modules.admin.dependencies import Staff, require_role
from app.modules.admin.models import AuditLog, Employee, EmployeeRole, EmployeeStatus


async def _create_test_employee(
    session_factory,
    email: str,
    role: EmployeeRole = EmployeeRole.LOYALTY_ADMIN,
):
    async with session_factory() as session:
        employee = Employee(
            email=email,
            password_hash=hash_password("TestPass123"),
            role=role,
        )
        session.add(employee)
        await session.commit()
        return employee.id


async def _login_employee(api, email: str, device_id: str) -> dict:
    response = await api.post(
        "/api/v1/admin/auth/login",
        json={
            "email": email,
            "password": "TestPass123",
        },
        headers={"X-Device-Id": device_id},
    )
    assert response.status_code == 200
    return response.json()


@pytest.mark.anyio
async def test_employee_login_returns_tokens(api, session_factory):
    async with session_factory() as session:
        employee = Employee(
            email="loyalty.admin@example.com",
            password_hash=hash_password("TestPass123"),
            role=EmployeeRole.LOYALTY_ADMIN,
        )
        session.add(employee)
        await session.commit()

    response = await api.post(
        "/api/v1/admin/auth/login",
        json={
            "email": "loyalty.admin@example.com",
            "password": "TestPass123",
        },
        headers={
            "X-Device-Id": "00000000-0000-4000-8000-000000000001",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["access_token"]
    assert data["refresh_token"]
    assert data["token_type"] == "bearer"
    assert data["expires_in"] > 0


@pytest.mark.anyio
async def test_employee_login_blocks_after_failed_attempts(api, session_factory):
    email = "blocked.employee@example.com"
    password = "TestPass123"
    device_id = "00000000-0000-4000-8000-000000000002"

    async with session_factory() as session:
        employee = Employee(
            email=email,
            password_hash=hash_password(password),
            role=EmployeeRole.LOYALTY_ADMIN,
        )
        session.add(employee)
        await session.commit()
        employee_id = employee.id

    for _ in range(5):
        response = await api.post(
            "/api/v1/admin/auth/login",
            json={
                "email": email,
                "password": "WrongPass123",
            },
            headers={"X-Device-Id": device_id},
        )
        assert response.status_code == 401

    response = await api.post(
        "/api/v1/admin/auth/login",
        json={
            "email": email,
            "password": password,
        },
        headers={"X-Device-Id": device_id},
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "EMPLOYEE_BLOCKED"

    async with session_factory() as session:
        blocked_employee = await session.get(Employee, employee_id)

        assert blocked_employee is not None
        assert blocked_employee.status == EmployeeStatus.BLOCKED
        assert blocked_employee.failed_attempts == 5
        assert blocked_employee.blocked_until is not None


@pytest.mark.anyio
async def test_employee_refresh_and_logout(api, session_factory):
    email = "refresh.employee@example.com"
    device_id = "00000000-0000-4000-8000-000000000003"

    await _create_test_employee(session_factory, email)
    initial_tokens = await _login_employee(api, email, device_id)

    refresh_response = await api.post(
        "/api/v1/admin/auth/refresh",
        json={"refresh_token": initial_tokens["refresh_token"]},
        headers={"X-Device-Id": device_id},
    )

    assert refresh_response.status_code == 200
    refreshed_tokens = refresh_response.json()
    assert refreshed_tokens["access_token"]
    assert refreshed_tokens["refresh_token"]
    assert refreshed_tokens["refresh_token"] != initial_tokens["refresh_token"]

    logout_response = await api.post(
        "/api/v1/admin/auth/logout",
        headers={
            "Authorization": f"Bearer {refreshed_tokens['access_token']}",
        },
    )

    assert logout_response.status_code == 204

    after_logout_response = await api.post(
        "/api/v1/admin/auth/refresh",
        json={"refresh_token": refreshed_tokens["refresh_token"]},
        headers={"X-Device-Id": device_id},
    )

    assert after_logout_response.status_code == 401


@pytest.mark.anyio
async def test_employee_refresh_reuse_revokes_session(api, session_factory):
    email = "reuse.employee@example.com"
    device_id = "00000000-0000-4000-8000-000000000004"

    await _create_test_employee(session_factory, email)
    initial_tokens = await _login_employee(api, email, device_id)

    refresh_response = await api.post(
        "/api/v1/admin/auth/refresh",
        json={"refresh_token": initial_tokens["refresh_token"]},
        headers={"X-Device-Id": device_id},
    )

    assert refresh_response.status_code == 200
    refreshed_tokens = refresh_response.json()

    replay_response = await api.post(
        "/api/v1/admin/auth/refresh",
        json={"refresh_token": initial_tokens["refresh_token"]},
        headers={"X-Device-Id": device_id},
    )

    assert replay_response.status_code == 401

    revoked_session_response = await api.post(
        "/api/v1/admin/auth/refresh",
        json={"refresh_token": refreshed_tokens["refresh_token"]},
        headers={"X-Device-Id": device_id},
    )

    assert revoked_session_response.status_code == 401


@pytest.mark.anyio
async def test_loyalty_admin_role_is_allowed():
    employee = Employee(
        email="role.loyalty@example.com",
        password_hash=hash_password("TestPass123"),
        role=EmployeeRole.LOYALTY_ADMIN,
    )

    dependency = require_role("loyalty_admin")
    result = await dependency(
        Staff(
            id=employee.id,
            roles=frozenset({employee.role.value}),
        )
    )

    assert result.id == employee.id
    assert result.roles == frozenset({"loyalty_admin"})


@pytest.mark.anyio
async def test_super_admin_can_access_loyalty_role():
    employee = Employee(
        email="role.super@example.com",
        password_hash=hash_password("TestPass123"),
        role=EmployeeRole.SUPER_ADMIN,
    )

    dependency = require_role("loyalty_admin")
    result = await dependency(
        Staff(
            id=employee.id,
            roles=frozenset({employee.role.value}),
        )
    )

    assert result.id == employee.id
    assert result.roles == frozenset({"super_admin"})


@pytest.mark.anyio
async def test_content_manager_is_forbidden_from_loyalty_role():
    employee = Employee(
        email="role.content@example.com",
        password_hash=hash_password("TestPass123"),
        role=EmployeeRole.CONTENT_MANAGER,
    )

    dependency = require_role("loyalty_admin")

    with pytest.raises(ApiError):
        await dependency(
            Staff(
                id=employee.id,
                roles=frozenset({employee.role.value}),
            )
        )


@pytest.mark.anyio
async def test_super_admin_can_manage_employees(api, session_factory):
    super_admin_id = await _create_test_employee(
        session_factory,
        "super.admin@example.com",
        EmployeeRole.SUPER_ADMIN,
    )
    super_tokens = await _login_employee(
        api,
        "super.admin@example.com",
        "00000000-0000-4000-8000-000000000005",
    )
    super_headers = {"Authorization": f"Bearer {super_tokens['access_token']}"}

    create_response = await api.post(
        "/api/v1/admin/employees",
        json={
            "email": "new.content@example.com",
            "password": "TestPass123",
            "role": "content_manager",
        },
        headers=super_headers,
    )

    assert create_response.status_code == 201
    created_employee = create_response.json()
    employee_id = created_employee["id"]
    assert created_employee["role"] == "content_manager"

    list_response = await api.get(
        "/api/v1/admin/employees",
        headers=super_headers,
    )

    assert list_response.status_code == 200
    assert any(item["id"] == employee_id for item in list_response.json())

    update_response = await api.patch(
        f"/api/v1/admin/employees/{employee_id}/role",
        json={"role": "loyalty_admin"},
        headers=super_headers,
    )

    assert update_response.status_code == 200
    assert update_response.json()["role"] == "loyalty_admin"

    async with session_factory() as session:
        audit_logs = (
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.actor_employee_id == super_admin_id,
                    )
                )
            )
            .scalars()
            .all()
        )

    actions = {log.action for log in audit_logs}
    assert "employee.create" in actions
    assert "employee.role.update" in actions


@pytest.mark.anyio
async def test_content_manager_cannot_manage_employees(api, session_factory):
    await _create_test_employee(
        session_factory,
        "content.manager@example.com",
        EmployeeRole.CONTENT_MANAGER,
    )
    tokens = await _login_employee(
        api,
        "content.manager@example.com",
        "00000000-0000-4000-0000-000000000006",
    )

    response = await api.get(
        "/api/v1/admin/employees",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
