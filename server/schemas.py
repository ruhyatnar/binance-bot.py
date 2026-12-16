"""Pydantic schemas for the FastAPI control plane."""

from typing import Any

from pydantic import BaseModel, Field, field_validator


class RiskLockCreateRequest(BaseModel):
    """Validated input for creating a temporary risk lock."""

    symbol: str
    minutes: float = Field(default=60.0, gt=0, le=10080, allow_inf_nan=False)
    reason: str | None = "manual_ui"

    @field_validator("minutes", mode="before")
    @classmethod
    def reject_boolean_duration(cls, value: Any) -> Any:
        # bool is an int subclass in Python, but is not a valid duration.
        if isinstance(value, bool):
            raise ValueError("minutes must be a number")
        return value


class RiskLockListResponse(BaseModel):
    locks: list[dict[str, Any]]


class RiskLockCreateResponse(BaseModel):
    status: str
    lock: dict[str, Any]


class RiskLockDeleteResponse(BaseModel):
    status: str
    symbol: str
    removed: bool


class CusumResetResponse(BaseModel):
    status: str
    cusum: dict[str, Any]
