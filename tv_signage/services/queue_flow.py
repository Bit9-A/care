import hashlib
import json
import math
import unicodedata
from dataclasses import dataclass
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from care.emr.models.healthcare_service import HealthcareService
from care.emr.models.organization import FacilityOrganizationUser
from care.emr.models.scheduling.booking import TokenBooking
from care.emr.models.scheduling.schedule import SchedulableResource, Schedule
from care.emr.models.scheduling.token import Token, TokenCategory, TokenQueue, TokenSubQueue
from care.emr.resources.scheduling.slot.spec import BookingStatusChoices
from care.emr.resources.scheduling.token.spec import TokenStatusOptions
from tv_signage.models import (
    DisplaySpecialty,
    TvAuditLog,
    TvCallEvent,
    TvPlaylistVideo,
    TvScreen,
    TvVideoPlaylist,
    TvVideoPlaylistItem,
)
from tv_signage.services.masking import (
    format_patient_short_name,
    get_patient_cedula,
    get_patient_masked_cedula,
    get_patients_cedulas_map,
)

CARACAS_TZ = ZoneInfo("America/Caracas")
PRIORITY_WINDOW_SECONDS = 30
SNAPSHOT_CACHE_SECONDS = 2
MVP_MAX_PANELS = 4
MAX_NEXT_TOKENS = 5
GRID_SINGLE_COUNT = 1
GRID_DOUBLE_COUNT = 2


_GENERIC_SCHEDULE_NAMES = (
    "consulta",
    "consultorio",
    "horario",
    "agenda",
    "turno",
    "disponibilidad",
    "system generated",
)


def _is_generic_label(label: str) -> bool:
    low = (label or "").strip().lower()
    if not low:
        return True
    return any(low == g or low.startswith(f"{g} ") for g in _GENERIC_SCHEDULE_NAMES)


def _specialty_shorthand(specialty_name: str) -> str:
    """Genera un prefijo de 3 letras sin acentos a partir de la especialidad."""
    normalized = unicodedata.normalize("NFKD", specialty_name or "")
    ascii_text = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    letters = "".join(ch for ch in ascii_text.upper() if ch.isalpha())
    return (letters[:3] or "TUR")


def _resource_specialty_name(resource: SchedulableResource | None) -> str:
    if resource is None:
        return ""
    if resource.healthcare_service_id and resource.healthcare_service:
        return (resource.healthcare_service.name or "").strip()
    if resource.user_id and resource.user:
        qual = (getattr(resource.user, "qualification", "") or "").strip()
        if qual and not _is_generic_label(qual):
            return qual
    for sched_name in (
        Schedule.objects.filter(resource_id=resource.id, deleted=False)
        .order_by("-id")
        .values_list("name", flat=True)
    ):
        clean = (sched_name or "").strip()
        if clean and not _is_generic_label(clean):
            return clean
    if resource.user_id and resource.facility_id:
        facility_name = (resource.facility.name or "").strip().lower() if resource.facility else ""
        org_users = (
            FacilityOrganizationUser.objects.filter(
                user_id=resource.user_id,
                organization__facility_id=resource.facility_id,
                deleted=False,
            )
            .select_related("organization")
            .order_by("-organization__level_cache", "-id")
        )
        for ou in org_users:
            org_name = (ou.organization.name or "").strip()
            if org_name and org_name.lower() != facility_name and not _is_generic_label(org_name):
                return org_name
    return ""


def render_token_display(token: Token | None, fallback_booking: TokenBooking | None = None) -> str:
    if token is not None and token.category_id:
        shorthand = (token.category.shorthand or "").strip() or "TUR"
        return f"{shorthand}-{token.number:03d}"
    if fallback_booking is not None:
        local_dt = fallback_booking.token_slot.start_datetime.astimezone(CARACAS_TZ)
        return f"CITA-{local_dt.strftime('%H:%M')}"
    return "---"


def _resolve_specialty_info(facility_id, resource: SchedulableResource, token: Token | None) -> tuple[str, str]:
    qs = DisplaySpecialty.objects.filter(facility_id=facility_id, is_active=True)
    match = None
    if resource.healthcare_service_id:
        match = qs.filter(healthcare_service_id=resource.healthcare_service_id).first()
    if match is None and token and token.category_id:
        match = qs.filter(token_category_id=token.category_id).first()

    if match is not None:
        return match.public_name(), match.room_label or "Consultorio"

    if resource.healthcare_service_id and resource.healthcare_service:
        return resource.healthcare_service.name, "Consultorio"
    if token and token.category_id:
        return token.category.name, "Consultorio"
    return "Consulta General", "Consultorio"


def resolve_category_for_resource(
    facility, resource: SchedulableResource, default_shorthand: str = "GEN"
) -> TokenCategory:
    """Busca o crea la TokenCategory correspondiente a la especialidad del recurso."""
    spec_name = _resource_specialty_name(resource)
    category = None
    if spec_name:
        shorthand = _specialty_shorthand(spec_name)
        category = TokenCategory.objects.filter(
            facility=facility,
            resource_type=resource.resource_type,
            name__iexact=spec_name,
            deleted=False,
        ).first()
        if category is None:
            # Avoid reusing another specialty's shorthand if it already belongs to a different name
            shorthand_conflict = TokenCategory.objects.filter(
                facility=facility,
                resource_type=resource.resource_type,
                shorthand__iexact=shorthand,
                deleted=False,
            ).exists()
            if shorthand_conflict:
                normalized = unicodedata.normalize("NFKD", spec_name)
                ascii_letters = "".join(
                    ch
                    for ch in "".join(c for c in normalized if not unicodedata.combining(c)).upper()
                    if ch.isalpha()
                )
                for ch in ascii_letters[3:]:
                    candidate = f"{shorthand[:2]}{ch}"
                    if not TokenCategory.objects.filter(
                        facility=facility,
                        resource_type=resource.resource_type,
                        shorthand__iexact=candidate,
                        deleted=False,
                    ).exists():
                        shorthand = candidate
                        break
            category = TokenCategory.objects.create(
                facility=facility,
                resource_type=resource.resource_type,
                name=spec_name,
                shorthand=shorthand,
                default=False,
            )
    if category is None:
        category = (
            TokenCategory.objects.filter(
                facility=facility,
                resource_type=resource.resource_type,
                deleted=False,
            )
            .filter(
                Q(shorthand__iexact=default_shorthand)
                | Q(shorthand__in=["GEN", "CON", "TUR"])
                | Q(name__iregex=r"^(general|consulta|consulta general)$")
            )
            .order_by("id")
            .first()
        )
    if category is None:
        category = TokenCategory.objects.create(
            facility=facility,
            resource_type=resource.resource_type,
            name="Consulta General",
            shorthand=default_shorthand,
            default=False,
        )
    return category


def ensure_default_subqueue_for_resource(
    resource: SchedulableResource | None,
) -> TokenSubQueue | None:
    """Crea automáticamente un punto de servicio ('Consultorio 1' o ubicación) si no existe ninguno."""
    if resource is None or resource.deleted:
        return None
    existing = TokenSubQueue.objects.filter(
        facility_id=resource.facility_id,
        resource_id=resource.id,
        deleted=False,
    ).first()
    if existing is not None:
        return existing
    name = (
        resource.location.name
        if resource.location_id and resource.location and resource.location.name
        else "Consultorio 1"
    )
    return TokenSubQueue.objects.create(
        facility_id=resource.facility_id,
        resource=resource,
        name=name,
        status="active",
    )


def ensure_token_for_checked_in_booking(booking: TokenBooking) -> Token | None:
    """D-52: si el check-in no tiene token asociado, lo genera y asocia en transacción."""
    if booking.token_id is not None:
        return booking.token

    resource = booking.token_slot.resource
    facility = resource.facility
    local_today = timezone.now().astimezone(CARACAS_TZ).date()

    with transaction.atomic():
        locked_booking = (
            TokenBooking.objects.select_for_update()
            .select_related("token_slot__resource__facility", "patient")
            .get(pk=booking.pk)
        )
        if locked_booking.token_id is not None:
            return locked_booking.token

        category = resolve_category_for_resource(facility, resource, default_shorthand="GEN")
        ensure_default_subqueue_for_resource(resource)

        queue, _ = TokenQueue.objects.get_or_create(
            facility=facility,
            resource=resource,
            date=local_today,
            is_primary=True,
            deleted=False,
            defaults={
                "name": f"Cola {local_today.isoformat()}",
                "system_generated": True,
            },
        )

        token = Token.objects.create(
            facility=facility,
            patient=locked_booking.patient,
            queue=queue,
            category=category,
            number=Token.get_next_number(queue, category),
            status=TokenStatusOptions.CREATED.value,
            booking=locked_booking,
        )
        locked_booking.token = token
        locked_booking.save(update_fields=["token", "modified_date"])
        booking.token = token
        return token


def _invalidate_facility_snapshot_cache(facility_id) -> None:
    for screen_id in TvScreen.objects.filter(facility_id=facility_id).values_list("id", flat=True):
        cache.delete(f"tv_snapshot:{screen_id}")


def call_next_for_resource(
    facility_id,
    resource: SchedulableResource,
    *,
    auto_call_only: bool = False,
    actor=None,
) -> TvCallEvent | None:
    """Toma el siguiente paciente CHECKED_IN de la cola y emite TvCallEvent (LLAMADO)."""
    now = timezone.now()
    local_today = now.astimezone(CARACAS_TZ).date()
    start_of_day = timezone.datetime.combine(
        local_today, timezone.datetime.min.time(), tzinfo=CARACAS_TZ
    )
    end_of_day = start_of_day + timedelta(days=1)

    with transaction.atomic():
        # Lock por recurso para evitar doble llamado concurrente
        SchedulableResource.objects.select_for_update().get(pk=resource.pk)

        active_events = TvCallEvent.objects.filter(
            facility_id=facility_id,
            resource=resource,
            status__in=[TvCallEvent.STATUS_LLAMADO, TvCallEvent.STATUS_EN_CONSULTA],
        )
        if auto_call_only and active_events.exists():
            return None

        active_events.update(
            status=TvCallEvent.STATUS_FINALIZADO,
            completed_at=now,
        )

        next_booking = (
            TokenBooking.objects.select_for_update(of=("self",))
            .select_related("token__category", "patient", "token_slot__resource__healthcare_service")
            .filter(
                token_slot__resource=resource,
                token_slot__resource__facility_id=facility_id,
                token_slot__start_datetime__gte=start_of_day,
                token_slot__start_datetime__lt=end_of_day,
                status=BookingStatusChoices.checked_in.value,
                deleted=False,
            )
            .exclude(
                tv_call_events__status__in=[
                    TvCallEvent.STATUS_LLAMADO,
                    TvCallEvent.STATUS_EN_CONSULTA,
                ]
            )
            .order_by("token__number", "booked_on", "id")
            .first()
        )
        if next_booking is None:
            _invalidate_facility_snapshot_cache(facility_id)
            return None

        if next_booking.token_id is None:
            ensure_token_for_checked_in_booking(next_booking)
            next_booking.refresh_from_db()

        specialty_name, room_label = _resolve_specialty_info(
            facility_id, resource, next_booking.token
        )
        token_display = render_token_display(next_booking.token, next_booking)
        id_masked = get_patient_masked_cedula(next_booking.patient, facility_id=facility_id)

        if next_booking.token_id is not None:
            Token.objects.filter(pk=next_booking.token_id).update(
                status=TokenStatusOptions.IN_PROGRESS.value
            )

        event = TvCallEvent.objects.create(
            facility_id=facility_id,
            booking=next_booking,
            token=next_booking.token,
            resource=resource,
            specialty_name=specialty_name,
            room_label=room_label,
            token_display=token_display,
            id_masked=id_masked,
            status=TvCallEvent.STATUS_LLAMADO,
        )
        TvAuditLog.objects.create(
            facility_id=facility_id,
            action="AUTO_CALL_NEXT" if actor is None else "MANUAL_CALL_NEXT",
            actor=actor,
            detail={
                "event_id": str(event.id),
                "token": token_display,
                "booking_id": str(next_booking.id),
            },
        )

    _invalidate_facility_snapshot_cache(facility_id)
    return event


def handle_booking_status_change(booking_id, new_status: str) -> None:
    """Orquesta D-47, D-52 y D-53 según la transición de TokenBooking."""
    booking = (
        TokenBooking.objects.select_related(
            "token_slot__resource__facility",
            "token_slot__resource__healthcare_service",
            "token__category",
            "patient",
        )
        .filter(pk=booking_id, deleted=False)
        .first()
    )
    if booking is None:
        return

    resource = booking.token_slot.resource
    facility_id = resource.facility_id
    now = timezone.now()

    if new_status == BookingStatusChoices.checked_in.value:
        ensure_token_for_checked_in_booking(booking)
        # D-53: si la pantalla de la sede tiene auto_call_first y no hay consulta activa, llama primero
        auto_call = TvScreen.objects.filter(
            facility_id=facility_id, is_active=True, auto_call_first=True
        ).exists()
        if auto_call:
            call_next_for_resource(facility_id, resource, auto_call_only=True)
        else:
            _invalidate_facility_snapshot_cache(facility_id)
        return

    if new_status == BookingStatusChoices.in_consultation.value:
        active_exists = TvCallEvent.objects.filter(
            facility_id=facility_id,
            booking=booking,
            status__in=[TvCallEvent.STATUS_LLAMADO, TvCallEvent.STATUS_EN_CONSULTA],
        )
        updated = active_exists.filter(status=TvCallEvent.STATUS_LLAMADO).update(
            status=TvCallEvent.STATUS_EN_CONSULTA
        )
        if not updated and not active_exists.exists():
            specialty_name, room_label = _resolve_specialty_info(
                facility_id, resource, booking.token
            )
            TvCallEvent.objects.create(
                facility_id=facility_id,
                booking=booking,
                token=booking.token,
                resource=resource,
                specialty_name=specialty_name,
                room_label=room_label,
                token_display=render_token_display(booking.token, booking),
                id_masked=get_patient_masked_cedula(booking.patient, facility_id=facility_id),
                status=TvCallEvent.STATUS_EN_CONSULTA,
            )
        _invalidate_facility_snapshot_cache(facility_id)
        return

    if new_status == BookingStatusChoices.fulfilled.value:
        TvCallEvent.objects.filter(
            facility_id=facility_id,
            booking=booking,
            status__in=[TvCallEvent.STATUS_LLAMADO, TvCallEvent.STATUS_EN_CONSULTA],
        ).update(status=TvCallEvent.STATUS_FINALIZADO, completed_at=now)
        if booking.token_id is not None:
            Token.objects.filter(pk=booking.token_id).update(
                status=TokenStatusOptions.FULFILLED.value
            )
        call_next_for_resource(facility_id, resource, auto_call_only=False)
        return

    if new_status in {
        BookingStatusChoices.noshow.value,
        BookingStatusChoices.cancelled.value,
        BookingStatusChoices.entered_in_error.value,
        BookingStatusChoices.rescheduled.value,
    }:
        was_active = TvCallEvent.objects.filter(
            facility_id=facility_id,
            booking=booking,
            status__in=[TvCallEvent.STATUS_LLAMADO, TvCallEvent.STATUS_EN_CONSULTA],
        ).update(status=TvCallEvent.STATUS_FINALIZADO, completed_at=now)
        if booking.token_id is not None:
            Token.objects.filter(pk=booking.token_id).update(
                status=TokenStatusOptions.CANCELLED.value
            )
        if was_active:
            call_next_for_resource(facility_id, resource, auto_call_only=False)
        else:
            _invalidate_facility_snapshot_cache(facility_id)


def handle_walkin_token_change(token_id, new_status: str) -> None:
    """Sincroniza cambios de estado de Token (con o sin cita) con la pantalla TV."""
    token = (
        Token.objects.select_related(
            "queue__resource__facility",
            "queue__resource__healthcare_service",
            "queue__resource__location",
            "category",
            "patient",
            "sub_queue",
        )
        .filter(pk=token_id)
        .first()
    )
    if token is None:
        return

    facility_id = token.facility_id
    resource = token.queue.resource if token.queue_id else None
    now = timezone.now()

    if token.deleted or new_status in {
        TokenStatusOptions.CREATED.value,
        TokenStatusOptions.UNFULFILLED.value,
        TokenStatusOptions.FULFILLED.value,
        TokenStatusOptions.CANCELLED.value,
        TokenStatusOptions.ENTERED_IN_ERROR.value,
    }:
        end_filter = Q(token=token)
        if token.booking_id:
            end_filter |= Q(booking_id=token.booking_id)
        TvCallEvent.objects.filter(
            facility_id=facility_id,
            status__in=[TvCallEvent.STATUS_LLAMADO, TvCallEvent.STATUS_EN_CONSULTA],
        ).filter(end_filter).update(status=TvCallEvent.STATUS_FINALIZADO, completed_at=now)
        _invalidate_facility_snapshot_cache(facility_id)
        return

    if new_status == TokenStatusOptions.IN_PROGRESS.value:
        active_filter = Q(token=token)
        if token.booking_id:
            active_filter |= Q(booking_id=token.booking_id)
        existing = (
            TvCallEvent.objects.filter(
                facility_id=facility_id,
                status__in=[TvCallEvent.STATUS_LLAMADO, TvCallEvent.STATUS_EN_CONSULTA],
            )
            .filter(active_filter)
            .exists()
        )
        if not existing:
            if resource:
                TvCallEvent.objects.filter(
                    facility_id=facility_id,
                    resource=resource,
                    status__in=[TvCallEvent.STATUS_LLAMADO, TvCallEvent.STATUS_EN_CONSULTA],
                ).update(status=TvCallEvent.STATUS_FINALIZADO, completed_at=now)
            specialty_name, room_label = (
                _resolve_specialty_info(facility_id, resource, token)
                if resource
                else (token.category.name if token.category_id else "Consulta General", "Consultorio")
            )
            if token.sub_queue_id and token.sub_queue:
                room_label = token.sub_queue.name
            TvCallEvent.objects.create(
                facility_id=facility_id,
                booking_id=token.booking_id,
                token=token,
                resource=resource,
                specialty_name=specialty_name,
                room_label=room_label,
                token_display=render_token_display(token),
                id_masked=get_patient_masked_cedula(token.patient, facility_id=facility_id),
                status=TvCallEvent.STATUS_LLAMADO,
            )
        _invalidate_facility_snapshot_cache(facility_id)
        return

    _invalidate_facility_snapshot_cache(facility_id)


def handle_encounter_completed(encounter_id) -> None:
    """Al finalizar una consulta (Encounter=completed), cierra el turno y llama al siguiente."""
    from care.emr.models.encounter import Encounter

    encounter = (
        Encounter.objects.select_related(
            "appointment__token_slot__resource",
            "appointment__token",
            "facility",
        )
        .filter(pk=encounter_id, deleted=False)
        .first()
    )
    if encounter is None or encounter.status != "completed":
        return

    facility_id = encounter.facility_id
    now = timezone.now()
    resource = None

    if encounter.appointment_id and encounter.appointment:
        booking = encounter.appointment
        if booking.token_slot_id and booking.token_slot:
            resource = booking.token_slot.resource
        TvCallEvent.objects.filter(
            facility_id=facility_id,
            booking=booking,
            status__in=[TvCallEvent.STATUS_LLAMADO, TvCallEvent.STATUS_EN_CONSULTA],
        ).update(status=TvCallEvent.STATUS_FINALIZADO, completed_at=now)
        if booking.status != BookingStatusChoices.fulfilled.value:
            TokenBooking.objects.filter(pk=booking.pk).update(
                status=BookingStatusChoices.fulfilled.value
            )
        if booking.token_id:
            Token.objects.filter(
                pk=booking.token_id,
                status__in=[
                    TokenStatusOptions.CREATED.value,
                    TokenStatusOptions.IN_PROGRESS.value,
                ],
            ).update(status=TokenStatusOptions.FULFILLED.value)
    else:
        local_today = now.astimezone(CARACAS_TZ).date()
        active_token = (
            Token.objects.select_related("queue__resource")
            .filter(
                facility_id=facility_id,
                patient_id=encounter.patient_id,
                queue__date=local_today,
                status=TokenStatusOptions.IN_PROGRESS.value,
                deleted=False,
            )
            .order_by("-id")
            .first()
        )
        if active_token is not None:
            if active_token.queue_id and active_token.queue:
                resource = active_token.queue.resource
            TvCallEvent.objects.filter(
                facility_id=facility_id,
                token=active_token,
                status__in=[TvCallEvent.STATUS_LLAMADO, TvCallEvent.STATUS_EN_CONSULTA],
            ).update(status=TvCallEvent.STATUS_FINALIZADO, completed_at=now)
            Token.objects.filter(pk=active_token.pk).update(
                status=TokenStatusOptions.FULFILLED.value
            )

    if resource is not None:
        call_next_for_resource(facility_id, resource, auto_call_only=False)
    else:
        _invalidate_facility_snapshot_cache(facility_id)


@dataclass
class _SpecialtyDescriptor:
    spec_id: str
    pub_name: str
    room_label: str
    healthcare_service_id: int | None
    token_category_id: int | None
    resource_ids: list[int]
    avg_consult_min: int
    min_consult_min: int
    max_consult_min: int
    basis: str
    is_sensitive: bool = False


def _descriptors_from_configured(
    facility_id: int, configured: list[DisplaySpecialty]
) -> list[_SpecialtyDescriptor]:
    descriptors: list[_SpecialtyDescriptor] = []
    for spec in configured:
        r_ids: list[int] = []
        if spec.healthcare_service_id:
            r_ids = list(
                SchedulableResource.objects.filter(
                    facility_id=facility_id,
                    healthcare_service_id=spec.healthcare_service_id,
                    deleted=False,
                ).values_list("id", flat=True)
            )
        descriptors.append(
            _SpecialtyDescriptor(
                spec_id=str(spec.id),
                pub_name=spec.public_name(),
                room_label=spec.room_label or "Consultorio",
                healthcare_service_id=spec.healthcare_service_id,
                token_category_id=spec.token_category_id,
                resource_ids=r_ids,
                avg_consult_min=spec.avg_consult_min,
                min_consult_min=spec.min_consult_min,
                max_consult_min=spec.max_consult_min,
                basis="config_especialidad",
                is_sensitive=spec.is_sensitive,
            )
        )
    return descriptors


def _resource_display_label(
    res: SchedulableResource, local_today=None
) -> tuple[str, str, str, int | None]:
    room = res.location.name if res.location_id and res.location else "Consultorio"
    if res.healthcare_service_id and res.healthcare_service:
        return (
            f"hs:{res.healthcare_service_id}",
            res.healthcare_service.name,
            room,
            res.healthcare_service_id,
        )
    if res.user_id and res.user:
        full = f"{res.user.first_name} {res.user.last_name}".strip()
        name = full or res.user.username
        specialty_label = _resource_specialty_name(res)
        if not specialty_label and local_today is not None:
            cat_name = (
                Token.objects.filter(
                    queue__resource_id=res.id,
                    queue__date=local_today,
                    deleted=False,
                )
                .select_related("category")
                .values_list("category__name", flat=True)
                .first()
                or ""
            ).strip()
            if not _is_generic_label(cat_name):
                specialty_label = cat_name
        if specialty_label and specialty_label.lower() not in room.lower():
            room = f"{specialty_label} · {room}"
    elif res.location_id and res.location:
        name = res.location.name
    else:
        name = "Consulta General"
    return f"res:{res.id}", name, room, None


def _build_specialty_descriptors(screen: TvScreen, local_today) -> list[_SpecialtyDescriptor]:
    facility_id = screen.facility_id
    assigned = list(
        screen.specialties.filter(facility_id=facility_id, is_active=True).order_by(
            "display_order", "name"
        )
    )
    selected_location_ids = list(screen.locations.values_list("id", flat=True))
    selected_resource_ids = list(screen.resources.values_list("id", flat=True))

    if assigned and not selected_location_ids and not selected_resource_ids:
        return _descriptors_from_configured(facility_id, assigned)

    if selected_location_ids or selected_resource_ids:
        filter_q = Q()
        if selected_location_ids:
            filter_q |= Q(location_id__in=selected_location_ids)
        if selected_resource_ids:
            filter_q |= Q(id__in=selected_resource_ids)

        resources_qs = (
            SchedulableResource.objects.select_related(
                "healthcare_service", "location", "user"
            )
            .filter(facility_id=facility_id, deleted=False)
            .filter(filter_q)
        )

        grouped_custom: dict[str, _SpecialtyDescriptor] = {}
        for res in resources_qs.order_by("id"):
            key, name, room, hs_id = _resource_display_label(res, local_today=local_today)
            if key in grouped_custom:
                grouped_custom[key].resource_ids.append(res.id)
            else:
                grouped_custom[key] = _SpecialtyDescriptor(
                    spec_id=key,
                    pub_name=name,
                    room_label=room,
                    healthcare_service_id=hs_id,
                    token_category_id=None,
                    resource_ids=[res.id],
                    avg_consult_min=15,
                    min_consult_min=10,
                    max_consult_min=20,
                    basis="sala_personalizada",
                )
        if grouped_custom:
            return list(grouped_custom.values())

    if assigned:
        return _descriptors_from_configured(facility_id, assigned)

    configured = list(
        DisplaySpecialty.objects.filter(
            facility_id=facility_id, is_active=True
        ).order_by("display_order", "name")
    )
    if configured:
        return _descriptors_from_configured(facility_id, configured)

    start_of_day = timezone.datetime.combine(
        local_today, timezone.datetime.min.time(), tzinfo=CARACAS_TZ
    )
    end_of_day = start_of_day + timedelta(days=1)

    today_queue_resource_ids = list(
        TokenQueue.objects.filter(
            facility_id=facility_id, date=local_today, deleted=False
        ).values_list("resource_id", flat=True)
    )
    active_event_resource_ids = list(
        TvCallEvent.objects.filter(
            facility_id=facility_id,
            status__in=[TvCallEvent.STATUS_LLAMADO, TvCallEvent.STATUS_EN_CONSULTA],
            called_at__gte=start_of_day,
            called_at__lt=end_of_day,
            resource_id__isnull=False,
        ).values_list("resource_id", flat=True)
    )
    active_resource_ids = list(dict.fromkeys([*today_queue_resource_ids, *active_event_resource_ids]))

    resources_qs = SchedulableResource.objects.select_related(
        "healthcare_service", "location", "user"
    ).filter(facility_id=facility_id, deleted=False)
    if active_resource_ids:
        resources_qs = resources_qs.filter(id__in=active_resource_ids)

    grouped: dict[str, _SpecialtyDescriptor] = {}
    for res in resources_qs.order_by("id"):
        key, name, room, hs_id = _resource_display_label(res, local_today=local_today)
        if key in grouped:
            grouped[key].resource_ids.append(res.id)
        else:
            grouped[key] = _SpecialtyDescriptor(
                spec_id=key,
                pub_name=name,
                room_label=room,
                healthcare_service_id=hs_id,
                token_category_id=None,
                resource_ids=[res.id],
                avg_consult_min=15,
                min_consult_min=10,
                max_consult_min=20,
                basis="cola_care",
            )

    if grouped:
        return list(grouped.values())

    services = HealthcareService.objects.filter(
        facility_id=facility_id, deleted=False
    ).order_by("name")
    return [
        _SpecialtyDescriptor(
            spec_id=f"hs:{hs.id}",
            pub_name=hs.name,
            room_label="Consultorio",
            healthcare_service_id=hs.id,
            token_category_id=None,
            resource_ids=[],
            avg_consult_min=15,
            min_consult_min=10,
            max_consult_min=20,
            basis="servicio_care",
        )
        for hs in services
    ]


def _resolve_now_calling(
    facility_id: int,
    local_today,
    desc: _SpecialtyDescriptor,
    latest_priority: TvCallEvent | None,
) -> tuple[dict | None, str, TvCallEvent | None]:
    start_of_day = timezone.datetime.combine(
        local_today, timezone.datetime.min.time(), tzinfo=CARACAS_TZ
    )
    end_of_day = start_of_day + timedelta(days=1)
    event_filter = Q(
        facility_id=facility_id,
        status__in=[TvCallEvent.STATUS_LLAMADO, TvCallEvent.STATUS_EN_CONSULTA],
        called_at__gte=start_of_day,
        called_at__lt=end_of_day,
    )
    if desc.resource_ids:
        event_filter &= Q(resource_id__in=desc.resource_ids)
    else:
        event_filter &= Q(specialty_name=desc.pub_name)

    current_event = (
        TvCallEvent.objects.select_related("booking__patient", "token__patient")
        .filter(event_filter)
        .filter(
            Q(token__isnull=True)
            | Q(
                token__deleted=False,
                token__status=TokenStatusOptions.IN_PROGRESS.value,
            )
        )
        .order_by("-called_at")
        .first()
    )
    if current_event is not None:
        room = current_event.room_label or desc.room_label
        patient = (
            current_event.booking.patient
            if current_event.booking_id and current_event.booking
            else (current_event.token.patient if current_event.token_id and current_event.token else None)
        )
        base_cedula = (
            current_event.id_masked
            if current_event.id_masked and current_event.id_masked != "---"
            else get_patient_masked_cedula(patient, facility_id=facility_id)
        )
        short_name = format_patient_short_name(getattr(patient, "name", None)) if patient else ""
        if short_name and base_cedula and base_cedula != "---":
            id_display = f"{short_name} · {base_cedula}"
        else:
            id_display = short_name or base_cedula

        now_calling = {
            "token": current_event.token_display,
            "id_masked": base_cedula,
            "id_display": id_display,
            "status": current_event.status,
        }
        matched_prio = (
            current_event
            if current_event.status == TvCallEvent.STATUS_LLAMADO
            and (latest_priority is None or current_event.called_at >= latest_priority.called_at)
            else None
        )
        return now_calling, room, matched_prio

    in_prog_q = Q(
        facility_id=facility_id,
        queue__date=local_today,
        status=TokenStatusOptions.IN_PROGRESS.value,
        deleted=False,
    )
    if desc.resource_ids:
        in_prog_q &= Q(queue__resource_id__in=desc.resource_ids)
    elif desc.healthcare_service_id:
        in_prog_q &= Q(queue__resource__healthcare_service_id=desc.healthcare_service_id)
    elif desc.token_category_id:
        in_prog_q &= Q(category_id=desc.token_category_id)
    else:
        return None, desc.room_label, None

    in_prog_token = (
        Token.objects.select_related("category", "patient", "sub_queue")
        .filter(in_prog_q)
        .order_by("-modified_date")
        .first()
    )
    if in_prog_token is None:
        return None, desc.room_label, None

    room = (
        in_prog_token.sub_queue.name
        if in_prog_token.sub_queue_id and in_prog_token.sub_queue
        else desc.room_label
    )
    id_masked = get_patient_masked_cedula(in_prog_token.patient, facility_id=facility_id)
    short_name = format_patient_short_name(
        getattr(in_prog_token.patient, "name", None) if in_prog_token.patient else None
    )
    id_display = (
        f"{short_name} · {id_masked}"
        if short_name and id_masked and id_masked != "---"
        else (short_name or id_masked)
    )
    now_calling = {
        "token": render_token_display(in_prog_token),
        "id_masked": id_masked,
        "id_display": id_display,
        "status": TvCallEvent.STATUS_EN_CONSULTA,
    }
    return now_calling, room, None


def _get_waiting_for_descriptor(
    facility_id: int,
    local_today,
    start_of_day,
    end_of_day,
    desc: _SpecialtyDescriptor,
    next_limit: int = MAX_NEXT_TOKENS,
) -> tuple[int, list[dict]]:
    token_wait_q = Q(
        facility_id=facility_id,
        queue__date=local_today,
        status=TokenStatusOptions.CREATED.value,
        deleted=False,
    )
    booking_wait_q = Q(
        token_slot__resource__facility_id=facility_id,
        token_slot__start_datetime__gte=start_of_day,
        token_slot__start_datetime__lt=end_of_day,
        status=BookingStatusChoices.checked_in.value,
        token__isnull=True,
        deleted=False,
    )

    if desc.healthcare_service_id:
        token_wait_q &= Q(queue__resource__healthcare_service_id=desc.healthcare_service_id)
        booking_wait_q &= Q(token_slot__resource__healthcare_service_id=desc.healthcare_service_id)
    elif desc.resource_ids:
        token_wait_q &= Q(queue__resource_id__in=desc.resource_ids)
        booking_wait_q &= Q(token_slot__resource_id__in=desc.resource_ids)
    elif desc.token_category_id:
        token_wait_q &= Q(category_id=desc.token_category_id)
        booking_wait_q &= Q(token__category_id=desc.token_category_id)
    else:
        return 0, []

    active_statuses = [TvCallEvent.STATUS_LLAMADO, TvCallEvent.STATUS_EN_CONSULTA]
    waiting_tokens = list(
        Token.objects.select_related("category")
        .filter(token_wait_q)
        .filter(
            Q(booking__isnull=True)
            | Q(
                booking__status__in=[
                    BookingStatusChoices.checked_in.value,
                    BookingStatusChoices.booked.value,
                ]
            )
        )
        .exclude(tv_call_events__status__in=active_statuses)
        .order_by("number", "created_date")
    )
    seen_booking_ids = {t.booking_id for t in waiting_tokens if t.booking_id is not None}
    waiting_bookings = list(
        TokenBooking.objects.select_related("token__category", "token_slot")
        .filter(booking_wait_q)
        .exclude(id__in=seen_booking_ids)
        .exclude(tv_call_events__status__in=active_statuses)
        .order_by("booked_on")
    )

    ahead_count = len(waiting_tokens) + len(waiting_bookings)
    limit = max(1, min(next_limit, 10))
    sliced_tokens = waiting_tokens[:limit]
    remaining = limit - len(sliced_tokens)
    sliced_bookings = waiting_bookings[:remaining] if remaining > 0 else []

    patient_ids = list(
        {
            *(t.patient_id for t in sliced_tokens if t.patient_id is not None),
            *(b.patient_id for b in sliced_bookings if b.patient_id is not None),
        }
    )
    masked_map = get_patients_cedulas_map(patient_ids, facility_id=facility_id, masked=True)
    full_map = masked_map

    next_items = [
        {
            "token": render_token_display(t),
            "id_masked": masked_map.get(t.patient_id, "---") if t.patient_id else "---",
            "id_display": full_map.get(t.patient_id, "---") if t.patient_id else "---",
            "status": "PRÓXIMO",
        }
        for t in sliced_tokens
    ]
    for b in sliced_bookings:
        next_items.append(
            {
                "token": render_token_display(b.token, b),
                "id_masked": masked_map.get(b.patient_id, "---") if b.patient_id else "---",
                "id_display": full_map.get(b.patient_id, "---") if b.patient_id else "---",
                "status": "PRÓXIMO",
            }
        )
    return ahead_count, next_items


def _build_specialty_panel_item(
    facility_id: int,
    local_today,
    start_of_day,
    end_of_day,
    desc: _SpecialtyDescriptor,
    cutoff_priority,
    next_limit: int = MAX_NEXT_TOKENS,
) -> tuple[dict, TvCallEvent | None, str | None, str | None]:
    now_calling_data, room_display, matched_ev = _resolve_now_calling(
        facility_id, local_today, desc, None
    )
    if matched_ev and matched_ev.called_at < cutoff_priority:
        matched_ev = None
    prio_display = now_calling_data["id_display"] if (matched_ev and now_calling_data) else None
    prio_spec_id = desc.spec_id if matched_ev else None
    ahead_count, next_items = _get_waiting_for_descriptor(
        facility_id,
        local_today,
        start_of_day,
        end_of_day,
        desc,
        next_limit=next_limit,
    )

    has_today_queue = False
    if desc.resource_ids:
        has_today_queue = TokenQueue.objects.filter(
            facility_id=facility_id,
            resource_id__in=desc.resource_ids,
            date=local_today,
            deleted=False,
        ).exists()
    elif desc.healthcare_service_id:
        has_today_queue = TokenQueue.objects.filter(
            facility_id=facility_id,
            resource__healthcare_service_id=desc.healthcare_service_id,
            date=local_today,
            deleted=False,
        ).exists()

    is_active_queue = bool(now_calling_data is not None or ahead_count > 0 or has_today_queue)
    active_rooms = max(1, len(desc.resource_ids)) if is_active_queue else 0

    est_min = math.ceil((ahead_count * desc.avg_consult_min) / max(1, active_rooms)) if ahead_count else 0
    min_range = math.ceil((ahead_count * desc.min_consult_min) / max(1, active_rooms)) if ahead_count else 0
    max_range = math.ceil((ahead_count * desc.max_consult_min) / max(1, active_rooms)) if ahead_count else 0

    item = {
        "id": desc.spec_id,
        "name": desc.pub_name,
        "room": room_display,
        "queue_state": "ACTIVE" if is_active_queue else "NO_QUEUE",
        "active_rooms": active_rooms,
        "now_calling": now_calling_data,
        "next": next_items,
        "wait": {
            "ahead": ahead_count,
            "rooms": active_rooms,
            "estimated_min": est_min,
            "range_min": [min_range, max_range],
            "confidence": "baja",
            "basis": desc.basis,
        },
    }
    return item, matched_ev, prio_spec_id, prio_display


def _compute_adaptive_layout(screen: TvScreen, total_specialties: int) -> tuple[str, int, int]:
    if total_specialties == GRID_SINGLE_COUNT:
        return "1x1", 1, 1
    if total_specialties == GRID_DOUBLE_COUNT:
        return "2x1", 2, 1
    panels = min(MVP_MAX_PANELS, max(1, screen.panels or MVP_MAX_PANELS))
    pages = max(1, math.ceil(total_specialties / panels)) if total_specialties else 1
    return "2x2", panels, pages


def build_screen_snapshot(screen: TvScreen) -> tuple[dict, str]:
    """Construye el snapshot JSON aislado por sede con caché de 2 s y ETag."""
    cache_key = f"tv_snapshot:{screen.id}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached["payload"], cached["etag"]

    now = timezone.now()
    local_now = now.astimezone(CARACAS_TZ)
    local_today = local_now.date()
    start_of_day = timezone.datetime.combine(
        local_today, timezone.datetime.min.time(), tzinfo=CARACAS_TZ
    )
    end_of_day = start_of_day + timedelta(days=1)

    facility_id = screen.facility_id

    cutoff_priority = now - timedelta(seconds=PRIORITY_WINDOW_SECONDS)
    TvCallEvent.objects.filter(
        facility_id=facility_id,
        status__in=[TvCallEvent.STATUS_LLAMADO, TvCallEvent.STATUS_EN_CONSULTA],
        called_at__lt=start_of_day,
    ).update(status=TvCallEvent.STATUS_FINALIZADO, completed_at=now)
    TvCallEvent.objects.filter(
        facility_id=facility_id,
        status=TvCallEvent.STATUS_LLAMADO,
        called_at__lt=cutoff_priority,
    ).update(status=TvCallEvent.STATUS_EN_CONSULTA)

    descriptors = _build_specialty_descriptors(screen, local_today)

    specialties_payload = []
    latest_priority: TvCallEvent | None = None
    priority_specialty_id: str | None = None
    priority_id_display: str | None = None
    next_limit = max(1, min(screen.next_count or MAX_NEXT_TOKENS, 10))
    for desc in descriptors:
        item, ev, prio_spec_id, prio_disp = _build_specialty_panel_item(
            facility_id,
            local_today,
            start_of_day,
            end_of_day,
            desc,
            cutoff_priority,
            next_limit=next_limit,
        )
        if ev is not None and (
            latest_priority is None or ev.called_at > latest_priority.called_at
        ):
            latest_priority = ev
            priority_specialty_id = prio_spec_id
            priority_id_display = prio_disp
        if item["queue_state"] == "ACTIVE":
            specialties_payload.append(item)

    grid, panels, pages = _compute_adaptive_layout(screen, len(specialties_payload))

    selected_playlist = screen.assigned_playlist
    if selected_playlist is None:
        selected_playlist = TvVideoPlaylist.objects.filter(
            facility_id=facility_id, is_default=True
        ).first()

    if selected_playlist is not None:
        playlist_videos = [
            item.video
            for item in TvVideoPlaylistItem.objects.select_related("video")
            .filter(
                playlist=selected_playlist,
                video__is_active=True,
                video__status=TvPlaylistVideo.STATUS_READY,
            )
            .order_by("display_order", "id")
        ]
    else:
        playlist_videos = list(
            TvPlaylistVideo.objects.filter(
                facility_id=facility_id,
                is_active=True,
                status=TvPlaylistVideo.STATUS_READY,
            ).order_by("display_order", "created_at")
        )

    core_data = {
        "screen": {"code": screen.code, "name": screen.name},
        "layout": {
            "mode": "specialty_grid",
            "grid": grid,
            "panels": panels,
            "pages": pages,
            "rotation_s": screen.rotation_s,
            "next_count": next_limit,
            "idle_video_s": screen.idle_video_s,
        },
        "state": "PRIORITY" if latest_priority else "NORMAL",
        "priority": (
            {
                "call_id": str(latest_priority.id),
                "specialty_id": priority_specialty_id,
                "token": latest_priority.token_display,
                "id_masked": latest_priority.id_masked,
                "id_display": latest_priority.id_masked,
                "status": latest_priority.status,
                "specialty": latest_priority.specialty_name,
                "room": latest_priority.room_label,
                "called_at": latest_priority.called_at.astimezone(CARACAS_TZ).isoformat(),
            }
            if latest_priority
            else None
        ),
        "specialties": specialties_payload,
        "media": {
            "music_playlist_id": None,
            "music_volume": 0,
            "ducking": False,
        },
        "video": {
            "mode": "background",
            "playlist_id": screen.video_playlist_id,
            "muted": True,
            "fallback": screen.video_fallback,
            "playlist": [
                {
                    "id": str(v.id),
                    "title": v.title,
                    "url": f"/api/tv_signage/v1/videos/{v.id}/stream/",
                    "duration_s": v.duration_seconds,
                }
                for v in playlist_videos
                if v.video_file
            ],
        },
    }

    etag_raw = json.dumps(core_data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    etag = f'"{hashlib.sha256(etag_raw).hexdigest()[:24]}"'

    payload = {
        **core_data,
        "server_time": local_now.isoformat(),
    }
    cache.set(cache_key, {"payload": payload, "etag": etag}, timeout=SNAPSHOT_CACHE_SECONDS)
    return payload, etag
