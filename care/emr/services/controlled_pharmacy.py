import csv
import io

from django.db.models import Sum
from rest_framework.exceptions import ValidationError

from care.emr.models.inventory_item import InventoryItem
from care.emr.models.medication_dispense import ControlledDispenseRecord
from care.users.models import User


def validate_and_create_controlled_record(
    *,
    user,
    dispense_obj,
    retained_prescription_number: str | None,
    recipient_name: str | None,
    recipient_cedula: str | None,
    prescriber_external_id: str | None = None,
) -> ControlledDispenseRecord:
    """Validate and persist an immutable MPPS controlled-substance dispense record."""
    prescription_no = (retained_prescription_number or "").strip()
    rec_name = (recipient_name or "").strip()
    rec_cedula = (recipient_cedula or "").strip()

    if not prescription_no:
        raise ValidationError(
            "Los medicamentos psicotrópicos/estupefacientes requieren el número de récipe retenido."
        )
    if not rec_name or not rec_cedula:
        raise ValidationError(
            "Debe indicar el nombre completo y la cédula de quien retira el medicamento controlado."
        )

    facility = dispense_obj.location.facility
    if ControlledDispenseRecord.objects.filter(
        facility=facility,
        retained_prescription_number=prescription_no,
        deleted=False,
    ).exists():
        msg = f"El récipe retenido '{prescription_no}' ya fue registrado en esta institución."
        raise ValidationError(
            msg
        )

    prescriber = None
    if prescriber_external_id:
        prescriber = User.objects.filter(external_id=prescriber_external_id).first()
        if not prescriber:
            raise ValidationError("El médico prescriptor indicado no existe.")
    elif dispense_obj.authorizing_request_id:
        prescriber = dispense_obj.authorizing_request.requester

    if not prescriber:
        raise ValidationError(
            "Debe seleccionar el médico prescriptor (con registro MPPS) para dispensar psicotrópicos."
        )

    prescriber_name = (
        f"{prescriber.first_name} {prescriber.last_name}".strip()
        or prescriber.username
    )
    prescriber_mpps = getattr(prescriber, "mpps_code", None) or ""
    prescriber_cedula = getattr(prescriber, "cedula", None) or ""
    prescriber_council = (
        getattr(prescriber, "doctor_medical_council_registration", None) or ""
    )
    pk = dispense_obj.item.product.product_knowledge

    return ControlledDispenseRecord.objects.create(
        medication_dispense=dispense_obj,
        facility=facility,
        control_type=pk.control_type or "psychotropic",
        retained_prescription_number=prescription_no,
        recipient_name=rec_name,
        recipient_cedula=rec_cedula,
        prescriber=prescriber,
        prescriber_name=prescriber_name,
        prescriber_mpps_code=prescriber_mpps,
        prescriber_cedula=prescriber_cedula,
        prescriber_medical_council=prescriber_council,
        created_by=user,
        updated_by=user,
    )


def get_controlled_ledger_queryset(
    *,
    facility,
    location_external_id=None,
    product_knowledge_external_id=None,
    date_from=None,
    date_to=None,
):
    qs = (
        ControlledDispenseRecord.objects.filter(facility=facility, deleted=False)
        .select_related(
            "medication_dispense__item__product__product_knowledge",
            "medication_dispense__patient",
            "medication_dispense__location",
            "prescriber",
            "created_by",
        )
        .order_by("-created_date")
    )
    if location_external_id:
        qs = qs.filter(
            medication_dispense__location__external_id=location_external_id
        )
    if product_knowledge_external_id:
        qs = qs.filter(
            medication_dispense__item__product__product_knowledge__external_id=product_knowledge_external_id
        )
    if date_from:
        qs = qs.filter(created_date__date__gte=date_from)
    if date_to:
        qs = qs.filter(created_date__date__lte=date_to)
    return qs


def serialize_controlled_ledger_row(record: ControlledDispenseRecord) -> dict:
    dispense = record.medication_dispense
    item = dispense.item
    product = item.product
    pk = product.product_knowledge
    patient = dispense.patient
    dispenser = record.created_by
    dispenser_name = (
        f"{dispenser.first_name} {dispenser.last_name}".strip() or dispenser.username
        if dispenser
        else ""
    )
    return {
        "id": str(record.external_id),
        "created_date": record.created_date.isoformat(),
        "retained_prescription_number": record.retained_prescription_number,
        "medication_name": pk.name,
        "medication_id": str(pk.external_id),
        "control_type": pk.control_type,
        "lot_number": (product.batch or {}).get("lot_number") or "",
        "quantity": str(dispense.quantity),
        "location_name": dispense.location.name,
        "patient_name": patient.name,
        "patient_id": str(patient.external_id),
        "recipient_name": record.recipient_name,
        "recipient_cedula": record.recipient_cedula,
        "prescriber_name": record.prescriber_name,
        "prescriber_mpps": record.prescriber_mpps_code,
        "prescriber_cedula": record.prescriber_cedula,
        "dispensed_by": dispenser_name,
    }


def get_controlled_stock_summary(*, facility, location_external_id=None) -> list[dict]:
    qs = InventoryItem.objects.filter(
        location__facility=facility,
        status="active",
        product__product_knowledge__control_type__isnull=False,
    ).exclude(product__product_knowledge__control_type="")
    if location_external_id:
        qs = qs.filter(location__external_id=location_external_id)
    rows = (
        qs.values(
            "product__product_knowledge__external_id",
            "product__product_knowledge__name",
            "product__product_knowledge__control_type",
        )
        .annotate(total_stock=Sum("net_content"))
        .order_by("product__product_knowledge__name")
    )
    return [
        {
            "product_knowledge_id": str(r["product__product_knowledge__external_id"]),
            "medication_name": r["product__product_knowledge__name"],
            "control_type": r["product__product_knowledge__control_type"],
            "total_stock": str(r["total_stock"] or 0),
        }
        for r in rows
    ]


def export_controlled_ledger_csv(records) -> str:
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Fecha",
            "Nro Recipe Retenido",
            "Medicamento",
            "Tipo Control",
            "Lote",
            "Cantidad",
            "Ubicacion",
            "Paciente",
            "Retira (Nombre)",
            "Retira (Cedula)",
            "Medico Prescriptor",
            "Registro MPPS",
            "Cedula Medico",
            "Despachado Por",
        ]
    )
    for rec in records:
        row = serialize_controlled_ledger_row(rec)
        writer.writerow(
            [
                row["created_date"],
                row["retained_prescription_number"],
                row["medication_name"],
                row["control_type"],
                row["lot_number"],
                row["quantity"],
                row["location_name"],
                row["patient_name"],
                row["recipient_name"],
                row["recipient_cedula"],
                row["prescriber_name"],
                row["prescriber_mpps"],
                row["prescriber_cedula"],
                row["dispensed_by"],
            ]
        )
    return output.getvalue()
