from enum import Enum

from pydantic import UUID4, model_validator

from care.emr.models.organization import Organization
from care.emr.resources.base import EMRResource
from care.emr.resources.responsible.spec import (
    ResponsibleAssignmentHistorySpec,  # noqa: F401
    ResponsibleReadSpec,
    ResponsibleWriteSpec,
)
from care.security.authorization import AuthorizationController


class OrganizationTypeChoices(str, Enum):
    team = "team"
    govt = "govt"
    role = "role"
    product_supplier = "product_supplier"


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
