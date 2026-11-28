"""
Specs for the global Medical Specialty catalog.
"""

from pydantic import UUID4, Field, field_validator

from care.emr.resources.base import EMRResource
from care.facility.models import Specialty

NAME_MAX_LENGTH = 255


def _trim_name(v):
    if not isinstance(v, str):
        return v
    trimmed = v.strip()
    if not trimmed:
        raise ValueError("Specialty name cannot be empty")
    return trimmed


class SpecialtyWriteSpec(EMRResource):
    __model__ = Specialty

    name: str = Field(min_length=1, max_length=NAME_MAX_LENGTH)
    description: str = ""
    sort_order: int = 0
    is_active: bool = True

    @field_validator("name")
    @classmethod
    def validate_name(cls, v):
        return _trim_name(v)


class SpecialtyUpdateSpec(EMRResource):
    __model__ = Specialty

    name: str | None = Field(default=None, min_length=1, max_length=NAME_MAX_LENGTH)
    description: str | None = None
    sort_order: int | None = None
    is_active: bool | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, v):
        if v is None:
            return v
        return _trim_name(v)


class SpecialtyReadSpec(EMRResource):
    __model__ = Specialty

    id: UUID4 | None = None
    name: str
    description: str
    is_active: bool
    sort_order: int
