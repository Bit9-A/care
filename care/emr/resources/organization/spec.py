import re
from datetime import datetime
from enum import Enum

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from pydantic import UUID4, BaseModel, field_validator, model_validator

from care.emr.models.organization import Organization
from care.emr.resources.base import EMRResource
from care.emr.services.cedula_ve import normalize_ve_cedula
from care.security.authorization import AuthorizationController

RESPONSIBLE_NAME_MAX_LENGTH = 100
RESPONSIBLE_PHONE_MAX_LENGTH = 20
RESPONSIBLE_PHONE_MIN_DIGITS = 7
RESPONSIBLE_EMAIL_MAX_LENGTH = 254
_RESPONSIBLE_PHONE_RE = re.compile(r"^\+?[0-9\-\s()]+$")
_RESPONSIBLE_CEDULA_RE = re.compile(r"^(?:[VEve])?[0-9.\-\s]+$")


class OrganizationTypeChoices(str, Enum):
    team = "team"
    govt = "govt"
    role = "role"
    product_supplier = "product_supplier"


class ResponsibleWriteSpec(BaseModel):
    cedula: str
    first_name: str
    second_name: str = ""
    first_surname: str
    second_surname: str = ""
    phone_number: str
    email: str

    @field_validator("cedula")
    @classmethod
    def validate_cedula(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or not _RESPONSIBLE_CEDULA_RE.fullmatch(cleaned):
            msg = "Invalid Venezuelan cédula format"
            raise ValueError(msg)
        canonical, _, _ = normalize_ve_cedula(cleaned)
        return canonical

    @field_validator("first_name", "first_surname")
    @classmethod
    def validate_required_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            msg = "This field cannot be blank"
            raise ValueError(msg)
        if len(cleaned) > RESPONSIBLE_NAME_MAX_LENGTH:
            msg = f"Ensure this value has at most {RESPONSIBLE_NAME_MAX_LENGTH} characters"
            raise ValueError(msg)
        return cleaned

    @field_validator("second_name", "second_surname", mode="before")
    @classmethod
    def coerce_optional_name(cls, value: str | None) -> str:
        if value is None:
            return ""
        return value

    @field_validator("second_name", "second_surname")
    @classmethod
    def validate_optional_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) > RESPONSIBLE_NAME_MAX_LENGTH:
            msg = f"Ensure this value has at most {RESPONSIBLE_NAME_MAX_LENGTH} characters"
            raise ValueError(msg)
        return cleaned

    @field_validator("phone_number")
    @classmethod
    def validate_phone_number(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            msg = "Phone number cannot be blank"
            raise ValueError(msg)
        if len(cleaned) > RESPONSIBLE_PHONE_MAX_LENGTH:
            msg = (
                f"Phone number cannot exceed {RESPONSIBLE_PHONE_MAX_LENGTH} characters"
            )
            raise ValueError(msg)
        if not _RESPONSIBLE_PHONE_RE.fullmatch(cleaned):
            msg = "Invalid phone number format"
            raise ValueError(msg)
        digits = re.sub(r"\D", "", cleaned)
        if len(digits) < RESPONSIBLE_PHONE_MIN_DIGITS:
            msg = f"Phone number must contain at least {RESPONSIBLE_PHONE_MIN_DIGITS} digits"
            raise ValueError(msg)
        return cleaned

    @field_validator("email")
    @classmethod
    def validate_responsible_email(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not cleaned or len(cleaned) > RESPONSIBLE_EMAIL_MAX_LENGTH:
            msg = "Invalid email address"
            raise ValueError(msg)
        try:
            validate_email(cleaned)
        except DjangoValidationError as exc:
            msg = "Invalid email address"
            raise ValueError(msg) from exc
        return cleaned


class ResponsibleReadSpec(BaseModel):
    id: str
    cedula: str
    first_name: str
    second_name: str
    first_surname: str
    second_surname: str
    full_name: str
    phone_number: str
    email: str
    started_at: datetime | None = None

    @classmethod
    def from_assignment(cls, assignment) -> "ResponsibleReadSpec":
        person = assignment.person
        return cls(
            id=str(person.external_id),
            cedula=person.cedula,
            first_name=person.first_name,
            second_name=person.second_name,
            first_surname=person.first_surname,
            second_surname=person.second_surname,
            full_name=person.full_name,
            phone_number=person.phone_number,
            email=person.email,
            started_at=assignment.started_at,
        )


class ResponsibleAssignmentHistorySpec(BaseModel):
    id: str
    person: ResponsibleReadSpec
    is_active: bool
    started_at: datetime
    ended_at: datetime | None = None

    @classmethod
    def from_assignment(cls, assignment) -> "ResponsibleAssignmentHistorySpec":
        return cls(
            id=str(assignment.external_id),
            person=ResponsibleReadSpec.from_assignment(assignment),
            is_active=assignment.is_active,
            started_at=assignment.started_at,
            ended_at=assignment.ended_at,
        )


class OrganizationBaseSpec(EMRResource):
    __model__ = Organization
    __exclude__ = ["parent", "responsible"]
    id: str = None
    active: bool = True
    org_type: OrganizationTypeChoices
    name: str
    description: str = ""
    metadata: dict = {}


class OrganizationUpdateSpec(OrganizationBaseSpec):
    responsible: ResponsibleWriteSpec | None = None

    @model_validator(mode="after")
    def validate_responsible_org_type(self):
        if (
            self.responsible is not None
            and self.org_type != OrganizationTypeChoices.govt
        ):
            msg = "Responsible person can only be assigned to government (ASIC) organizations"
            raise ValueError(msg)
        return self


class OrganizationWriteSpec(OrganizationBaseSpec):
    parent: UUID4 | None = None
    responsible: ResponsibleWriteSpec | None = None

    @model_validator(mode="after")
    def validate_responsible_org_type(self):
        if (
            self.responsible is not None
            and self.org_type != OrganizationTypeChoices.govt
        ):
            msg = "Responsible person can only be assigned to government (ASIC) organizations"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_parent_organization(self):
        if (
            self.parent
            and not Organization.objects.filter(external_id=self.parent).exists()
        ):
            err = "Parent not found"
            raise ValueError(err)
        return self

    def perform_extra_deserialization(self, is_update, obj):
        if not is_update:
            if self.parent:
                obj.parent = Organization.objects.get(external_id=self.parent)
            else:
                obj.parent = None


class OrganizationReadSpec(OrganizationBaseSpec):
    level_cache: int = 0
    system_generated: bool
    has_children: bool
    parent: dict

    @classmethod
    def perform_extra_serialization(cls, mapping, obj):
        mapping["id"] = obj.external_id
        mapping["parent"] = obj.get_parent_json()


class OrganizationResponsibleReadSpec(OrganizationReadSpec):
    responsible: ResponsibleReadSpec | None = None

    @classmethod
    def perform_extra_serialization(cls, mapping, obj):
        super().perform_extra_serialization(mapping, obj)
        if obj.org_type != OrganizationTypeChoices.govt.value:
            mapping["responsible"] = None
            return
        active_assignments = getattr(obj, "_active_responsible_assignments", None)
        if active_assignments is not None:
            assignment = active_assignments[0] if active_assignments else None
        elif obj.pk:
            assignment = (
                obj.responsible_assignments.filter(is_active=True)
                .select_related("person")
                .first()
            )
        else:
            assignment = None
        mapping["responsible"] = (
            ResponsibleReadSpec.from_assignment(assignment)
            if assignment is not None
            else None
        )


class OrganizationRetrieveSpec(OrganizationResponsibleReadSpec):
    permissions: list[str] = []
    managing_organizations: list[dict] = []

    @classmethod
    def perform_extra_user_serialization(cls, mapping, obj, user):
        mapping["permissions"] = AuthorizationController.call(
            "get_permission_on_organization", obj, user
        )
        mapping["managing_organizations"] = [
            OrganizationReadSpec.serialize(org).to_json()
            for org in Organization.objects.filter(id__in=obj.managing_organizations)
        ]
        cls.serialize_audit_users(mapping, obj)
