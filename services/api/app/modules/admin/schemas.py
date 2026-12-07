from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints, field_validator

from app.modules.admin.models import EmployeeRole


class EmployeeLoginRequest(BaseModel):
    email: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=3,
            max_length=255,
        ),
    ]
    password: Annotated[str, Field(min_length=8, max_length=128)]

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.lower()


class EmployeeRead(BaseModel):
    id: UUID
    email: str
    role: str
    status: str

    model_config = {"from_attributes": True}


class EmployeeCreateRequest(BaseModel):
    email: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=3,
            max_length=255,
        ),
    ]
    password: Annotated[str, Field(min_length=8, max_length=128)]
    role: EmployeeRole

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.lower()


class EmployeeRoleUpdate(BaseModel):
    role: EmployeeRole
