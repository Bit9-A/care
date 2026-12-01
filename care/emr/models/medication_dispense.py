from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import UniqueConstraint

from care.emr.models.base import EMRBaseModel
from care.emr.models.medication_request import MedicationRequest


class MedicationDispense(EMRBaseModel):
    status = models.CharField(max_length=100)
    not_performed_reason = models.CharField(max_length=100, null=True, blank=True)
    category = models.CharField(max_length=100, null=True, blank=True)
    when_prepared = models.DateTimeField(null=True, blank=True)
    when_handed_over = models.DateTimeField(null=True, blank=True)
    note = models.TextField(null=True, blank=True)
    dosage_instruction = models.JSONField(default=list, null=True, blank=True)
    substitution = models.JSONField(default=dict, null=True, blank=True)
    encounter = models.ForeignKey("emr.Encounter", on_delete=models.CASCADE)
    patient = models.ForeignKey("emr.Patient", on_delete=models.CASCADE)
    location = models.ForeignKey("emr.FacilityLocation", on_delete=models.CASCADE)
    authorizing_request = models.ForeignKey(
        MedicationRequest, on_delete=models.SET_NULL, null=True, blank=True
    )
    item = models.ForeignKey("emr.InventoryItem", on_delete=models.CASCADE)
    charge_item = models.ForeignKey(
        "emr.ChargeItem", on_delete=models.CASCADE, null=True, blank=True
    )
    quantity = models.DecimalField(max_digits=20, decimal_places=6)
    days_supply = models.DecimalField(
        null=True, blank=True, max_digits=20, decimal_places=6
    )
    order = models.ForeignKey(
        "emr.DispenseOrder",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )
    idempotency_key = models.CharField(max_length=128, null=True, blank=True)
    idempotency_request_hash = models.CharField(max_length=64, null=True, blank=True)

    class Meta:
        constraints = [
            UniqueConstraint(
                fields=["location", "idempotency_key"],
                condition=models.Q(deleted=False, idempotency_key__isnull=False)
                & ~models.Q(idempotency_key=""),
                name="unique_medication_dispense_idempotency_key",
            )
        ]


class ControlledDispenseRecord(EMRBaseModel):
    medication_dispense = models.OneToOneField(
        "emr.MedicationDispense",
        on_delete=models.CASCADE,
        related_name="controlled_record",
    )
    facility = models.ForeignKey(
        "facility.Facility",
        on_delete=models.PROTECT,
    )
    control_type = models.CharField(max_length=64)
    retained_prescription_number = models.CharField(max_length=64, db_index=True)
    prescriber = models.ForeignKey(
        "users.User",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
    )
    prescriber_name = models.CharField(max_length=255)
    prescriber_cedula = models.CharField(max_length=16)
    prescriber_mpps_code = models.CharField(max_length=50)
    prescriber_medical_council = models.CharField(max_length=255)
    patient_cedula = models.CharField(max_length=16, null=True, blank=True)
    recipient_name = models.CharField(max_length=255)
    recipient_cedula = models.CharField(max_length=16)
    recipient_relationship = models.CharField(max_length=32, default="patient")


class IdempotencyRecord(models.Model):
    scope = models.CharField(max_length=128)
    key = models.CharField(max_length=128)
    request_hash = models.CharField(max_length=64)
    response_status = models.IntegerField()
    response_body = models.JSONField(default=dict)
    created_date = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            UniqueConstraint(
                fields=["scope", "key"],
                name="unique_idempotency_scope_key",
            )
        ]


class DispenseOrder(EMRBaseModel):
    name = models.CharField(max_length=255, null=True, blank=True)
    status = models.CharField(max_length=255)
    note = models.TextField(null=True, blank=True)
    location = models.ForeignKey("emr.FacilityLocation", on_delete=models.CASCADE)
    tags = ArrayField(models.IntegerField(), default=list)
    patient = models.ForeignKey("emr.Patient", on_delete=models.CASCADE)
    facility = models.ForeignKey("facility.Facility", on_delete=models.CASCADE)
    alternate_identifier = models.CharField(max_length=100, null=True, blank=True)

    class Meta:
        constraints = [
            UniqueConstraint(
                fields=["alternate_identifier", "patient", "location"],
                name="unique_alternate_identifier_encounter_location",
            )
        ]
