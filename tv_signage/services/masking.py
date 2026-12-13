import re

from django.db.models import Q

from care.emr.models.patient import PatientIdentifier

_CEDULA_RE = re.compile(r"^([VEve])[- ]?(\d+)$")


def mask_cedula(raw_value: str | None, tail_digits: int = 4) -> str:
    """Enmascara una cédula en formato Opción 1 (ej. V-***.***-891).

    Nunca devuelve la cédula completa. Si no coincide con V/E, conserva solo
    los últimos `tail_digits` dígitos alfanuméricos.
    """
    if not raw_value:
        return "---"

    cleaned = raw_value.strip().replace(".", "").replace(" ", "")
    tail_count = max(3, min(tail_digits, 4))

    match = _CEDULA_RE.match(cleaned)
    if match:
        prefix = match.group(1).upper()
        digits = match.group(2)
        tail = digits[-tail_count:] if len(digits) >= tail_count else digits
        return f"{prefix}-***.***-{tail}"

    alnum = re.sub(r"[^A-Za-z0-9]", "", cleaned)
    if not alnum:
        return "---"
    tail = alnum[-tail_count:] if len(alnum) >= tail_count else alnum
    return f"***-{tail}"


def format_patient_short_name(raw_name: str | None) -> str:
    """Devuelve inicial del primer nombre + primer apellido (ej. 'C. Mendoza')."""
    if not raw_name:
        return ""
    parts = [p for p in raw_name.strip().split() if p]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0][:14]
    first_initial = parts[0][0].upper()
    last_name = parts[-1] if len(parts) == 2 else parts[-2]
    return f"{first_initial}. {last_name}"


def format_cedula_full(raw_value: str | None) -> str:
    """Normaliza una cédula completa para tablero de sala (ej. V-18000137)."""
    if not raw_value:
        return "---"
    cleaned = raw_value.strip().replace(".", "").replace(" ", "")
    match = _CEDULA_RE.match(cleaned)
    if match:
        return f"{match.group(1).upper()}-{match.group(2)}"
    return raw_value.strip()


def get_patient_cedula(
    patient, facility_id=None, *, masked: bool = True, tail_digits: int = 4
) -> str:
    """Obtiene la cédula del paciente (enmascarada o completa) aislada por sede."""
    if patient is None:
        return "---"

    qs = PatientIdentifier.objects.filter(patient=patient, deleted=False)
    if facility_id is not None:
        qs = qs.filter(Q(facility_id=facility_id) | Q(facility__isnull=True))
    else:
        qs = qs.filter(facility__isnull=True)

    raw_selected = None
    for ident in qs.select_related("config").order_by("id"):
        val = (ident.value or "").strip()
        if val and (_CEDULA_RE.match(val.replace(".", "")) or val.isdigit()):
            raw_selected = val
            break

    if raw_selected is None:
        first_ident = qs.first()
        if first_ident and first_ident.value:
            raw_selected = first_ident.value

    if not raw_selected:
        return "---"

    return (
        mask_cedula(raw_selected, tail_digits=tail_digits)
        if masked
        else format_cedula_full(raw_selected)
    )


def get_patient_masked_cedula(
    patient, facility_id=None, tail_digits: int = 4
) -> str:
    """Obtiene y enmascara la cédula del paciente sin exponer el valor real."""
    return get_patient_cedula(
        patient, facility_id=facility_id, masked=True, tail_digits=tail_digits
    )


def get_patients_cedulas_map(
    patient_ids: list[int], facility_id=None, *, masked: bool = True, tail_digits: int = 4
) -> dict[int, str]:
    """Resuelve cédulas en una sola consulta para evitar N+1 en listas de próximos."""
    if not patient_ids:
        return {}

    qs = PatientIdentifier.objects.filter(patient_id__in=patient_ids, deleted=False)
    if facility_id is not None:
        qs = qs.filter(Q(facility_id=facility_id) | Q(facility__isnull=True))
    else:
        qs = qs.filter(facility__isnull=True)

    raw_by_patient: dict[int, str] = {}
    for ident in qs.order_by("patient_id", "id").values("patient_id", "value"):
        pid = ident["patient_id"]
        val = (ident["value"] or "").strip()
        if not val:
            continue
        is_cedula = bool(_CEDULA_RE.match(val.replace(".", "")) or val.isdigit())
        if pid not in raw_by_patient or is_cedula:
            raw_by_patient[pid] = val

    result: dict[int, str] = {}
    for pid in patient_ids:
        raw = raw_by_patient.get(pid)
        if not raw:
            result[pid] = "---"
        elif masked:
            result[pid] = mask_cedula(raw, tail_digits=tail_digits)
        else:
            result[pid] = format_cedula_full(raw)
    return result
