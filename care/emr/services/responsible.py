from typing import Any, Literal

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from care.emr.models.responsible import ResponsibleAssignment, ResponsiblePerson
from care.emr.services.cedula_ve import normalize_ve_cedula

TargetField = Literal["organization", "facility"]
VALID_TARGET_FIELDS = ("organization", "facility")


def _get_field(data: Any, name: str, default: str = "") -> str:
    if isinstance(data, dict):
        value = data.get(name, default)
    else:
        value = getattr(data, name, default)
    if value is None:
        return default
    return str(value).strip()


def _extract_responsible_fields(responsible_data: Any) -> dict[str, str]:
    raw_cedula = _get_field(responsible_data, "cedula")
    try:
        canonical_cedula, _, _ = normalize_ve_cedula(raw_cedula)
    except ValueError as exc:
        msg = str(exc)
        raise ValidationError(msg) from exc

    return {
        "cedula": canonical_cedula,
        "first_name": _get_field(responsible_data, "first_name"),
        "second_name": _get_field(responsible_data, "second_name"),
        "first_surname": _get_field(responsible_data, "first_surname"),
        "second_surname": _get_field(responsible_data, "second_surname"),
        "phone_number": _get_field(responsible_data, "phone_number"),
        "email": _get_field(responsible_data, "email").lower(),
    }


def _close_assignments(assignment_ids: list[int], *, now, user) -> None:
    if not assignment_ids:
        return
    ResponsibleAssignment.objects.filter(pk__in=assignment_ids).update(
        is_active=False,
        ended_at=now,
        updated_by=user,
        modified_date=now,
    )


def _ensure_person_available(
    *, person: ResponsiblePerson, target: Any, target_field: TargetField
) -> None:
    other_active_exists = (
        ResponsibleAssignment.objects.filter(
            person=person,
            is_active=True,
            **{f"{target_field}__isnull": False},
        )
        .exclude(**{target_field: target})
        .exists()
    )
    if other_active_exists:
        entity_label = "ASIC" if target_field == "organization" else "facility"
        msg = (
            f"Person with cédula {person.cedula} is already the active "
            f"responsible for another {entity_label}."
        )
        raise ValidationError(msg)


def _upsert_responsible_person(
    *,
    fields: dict[str, str],
    target: Any,
    target_field: TargetField,
    user: Any,
) -> ResponsiblePerson:
    canonical_cedula = fields["cedula"]
    person = (
        ResponsiblePerson.objects.select_for_update()
        .filter(cedula=canonical_cedula)
        .first()
    )
    if person is None:
        try:
            with transaction.atomic():
                return ResponsiblePerson.objects.create(
                    cedula=canonical_cedula,
                    first_name=fields["first_name"],
                    second_name=fields["second_name"],
                    first_surname=fields["first_surname"],
                    second_surname=fields["second_surname"],
                    phone_number=fields["phone_number"],
                    email=fields["email"],
                    created_by=user,
                    updated_by=user,
                )
        except IntegrityError:
            person = (
                ResponsiblePerson.objects.select_for_update()
                .filter(cedula=canonical_cedula)
                .first()
            )
            if person is None:
                raise

    _ensure_person_available(person=person, target=target, target_field=target_field)

    personal_fields = (
        "first_name",
        "second_name",
        "first_surname",
        "second_surname",
        "phone_number",
        "email",
    )
    has_personal_changes = any(
        getattr(person, field_name) != fields[field_name]
        for field_name in personal_fields
    )
    if not has_personal_changes:
        return person

    if (
        not getattr(user, "is_superuser", False)
        and person.assignments.exclude(**{target_field: target}).exists()
    ):
        msg = (
            "You do not have permission to modify personal details of a "
            "responsible person associated with another organization or facility."
        )
        raise ValidationError(msg)

    person.first_name = fields["first_name"]
    person.second_name = fields["second_name"]
    person.first_surname = fields["first_surname"]
    person.second_surname = fields["second_surname"]
    person.phone_number = fields["phone_number"]
    person.email = fields["email"]
    person.updated_by = user
    person.save(
        update_fields=[
            "first_name",
            "second_name",
            "first_surname",
            "second_surname",
            "phone_number",
            "email",
            "updated_by",
            "modified_date",
        ]
    )
    return person


def sync_entity_responsible(
    *,
    target: Any,
    target_field: TargetField,
    responsible_data: Any | None,
    user: Any,
) -> ResponsibleAssignment | None:
    """Create, update, replace, or deactivate the active responsible for an entity.

    Supports both ``organization`` (ASIC) and ``facility`` targets while preserving
    assignment history and enforcing exclusivity per target type.
    """
    if target_field not in VALID_TARGET_FIELDS:
        msg = f"Unsupported target_field: {target_field}"
        raise ValueError(msg)

    now = timezone.now()

    try:
        with transaction.atomic():
            # Lock the target entity row first so concurrent updates to the same
            # target serialize cleanly and avoid assignment-level deadlocks.
            # Use _base_manager so a concurrent soft-delete does not raise DoesNotExist.
            target.__class__._base_manager.select_for_update().get(pk=target.pk)  # noqa: SLF001

            # Lock only ResponsibleAssignment rows (no JOIN to ResponsiblePerson)
            # so outgoing person rows are never locked before incoming ones.
            active_list = list(
                ResponsibleAssignment.objects.select_for_update(of=("self",)).filter(
                    **{target_field: target, "is_active": True}
                )
            )
            active_ids = [assignment.pk for assignment in active_list]

            if responsible_data is None:
                _close_assignments(active_ids, now=now, user=user)
                target._active_responsible_assignments = []  # noqa: SLF001
                return None

            fields = _extract_responsible_fields(responsible_data)
            person = _upsert_responsible_person(
                fields=fields,
                target=target,
                target_field=target_field,
                user=user,
            )

            current_active = active_list[0] if active_list else None
            if current_active is not None and current_active.person_id == person.id:
                current_active.person = person
                target._active_responsible_assignments = [current_active]  # noqa: SLF001
                return current_active

            _close_assignments(active_ids, now=now, user=user)

            assignment = ResponsibleAssignment.objects.create(
                person=person,
                **{target_field: target},
                is_active=True,
                started_at=now,
                ended_at=None,
                created_by=user,
                updated_by=user,
            )
            assignment.person = person
            target._active_responsible_assignments = [assignment]  # noqa: SLF001
            return assignment
    except IntegrityError as exc:
        msg = "Could not assign responsible person due to a conflicting active assignment."
        raise ValidationError(msg) from exc


def sync_organization_responsible(
    *,
    organization: Any,
    responsible_data: Any | None,
    user: Any,
) -> ResponsibleAssignment | None:
    return sync_entity_responsible(
        target=organization,
        target_field="organization",
        responsible_data=responsible_data,
        user=user,
    )


def deactivate_organization_responsible(
    *,
    organization: Any,
    user: Any,
) -> None:
    sync_organization_responsible(
        organization=organization,
        responsible_data=None,
        user=user,
    )


def sync_facility_responsible(
    *,
    facility: Any,
    responsible_data: Any | None,
    user: Any,
) -> ResponsibleAssignment | None:
    return sync_entity_responsible(
        target=facility,
        target_field="facility",
        responsible_data=responsible_data,
        user=user,
    )


def deactivate_facility_responsible(
    *,
    facility: Any,
    user: Any,
) -> None:
    sync_facility_responsible(
        facility=facility,
        responsible_data=None,
        user=user,
    )
