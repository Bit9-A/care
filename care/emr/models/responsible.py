from django.db import models
from django.db.models import Q
from django.utils import timezone

from care.emr.models.base import EMRBaseModel


class ResponsiblePerson(EMRBaseModel):
    """Canonical record for a person assigned as responsible for an ASIC or facility."""

    cedula = models.CharField(max_length=20, db_index=True)
    first_name = models.CharField(max_length=100)
    second_name = models.CharField(max_length=100, blank=True, default="")
    first_surname = models.CharField(max_length=100)
    second_surname = models.CharField(max_length=100, blank=True, default="")
    phone_number = models.CharField(max_length=20)
    email = models.EmailField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["cedula"],
                condition=Q(deleted=False),
                name="uniq_active_responsible_person_cedula",
            ),
        ]

    @property
    def full_name(self) -> str:
        parts = (
            self.first_name,
            self.second_name,
            self.first_surname,
            self.second_surname,
        )
        return " ".join(part.strip() for part in parts if part and part.strip())

    def __str__(self) -> str:
        return f"{self.full_name} ({self.cedula})"


class ResponsibleAssignment(EMRBaseModel):
    """Active and historical responsibility assignment for an ASIC or facility."""

    person = models.ForeignKey(
        ResponsiblePerson,
        on_delete=models.PROTECT,
        related_name="assignments",
    )
    organization = models.ForeignKey(
        "emr.Organization",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="responsible_assignments",
    )
    facility = models.ForeignKey(
        "facility.Facility",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="responsible_assignments",
    )
    is_active = models.BooleanField(default=True, db_index=True)
    started_at = models.DateTimeField(default=timezone.now)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(organization__isnull=False, facility__isnull=True)
                    | Q(organization__isnull=True, facility__isnull=False)
                ),
                name="chk_responsible_assignment_single_target",
            ),
            models.CheckConstraint(
                condition=(
                    Q(is_active=True, ended_at__isnull=True)
                    | Q(is_active=False, ended_at__isnull=False)
                ),
                name="chk_responsible_assignment_active_ended_consistency",
            ),
            models.UniqueConstraint(
                fields=["organization"],
                condition=Q(is_active=True, deleted=False, organization__isnull=False),
                name="uniq_active_responsible_per_organization",
            ),
            models.UniqueConstraint(
                fields=["facility"],
                condition=Q(is_active=True, deleted=False, facility__isnull=False),
                name="uniq_active_responsible_per_facility",
            ),
            models.UniqueConstraint(
                fields=["person"],
                condition=Q(is_active=True, deleted=False, organization__isnull=False),
                name="uniq_active_organization_per_responsible_person",
            ),
            models.UniqueConstraint(
                fields=["person"],
                condition=Q(is_active=True, deleted=False, facility__isnull=False),
                name="uniq_active_facility_per_responsible_person",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "is_active"]),
            models.Index(fields=["facility", "is_active"]),
        ]

    def __str__(self) -> str:
        target = self.organization or self.facility
        status = "active" if self.is_active else "ended"
        return f"{self.person} -> {target} ({status})"
