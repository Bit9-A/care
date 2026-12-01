"""Seed: un día completo de citas y colas en Fundahosta (Táchira) para HOY.

Deja la jornada en marcha para demostrar Citas y Colas:

* 5 especialistas con agenda (Medicina General, Pediatría, Cardiología,
  Obstetricia y Ginecología, Traumatología) y citas para el resto del día.
* 4 servicios de salud con cola por orden de llegada, sin cita
  (Laboratorio, Vacunación, Curaciones, Farmacia).
* Cada cola con sala de espera y su punto de atención, su categoría de turno
  (MED, PED, CAR…) y turnos en tres estados: atendidos (FULFILLED), en
  atención ahora (IN_PROGRESS) y esperando (CREATED).

Las citas se reservan solo en cupos futuros (la API rechaza cupos pasados) y
los turnos ya atendidos se cargan como pacientes sin cita, que es como
realmente llegan a la sala de espera. El resultado es un tablero creíble a
cualquier hora del día.

Es idempotente: si la cola existe, el cupo está tomado o el turno ya fue
generado, lo salta.

Ejecutar con:

    python manage.py load_fixtures --path care/fixtures/scripts/tachira_hoy.py
"""

from datetime import timedelta

from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from care.emr.models.healthcare_service import HealthcareService
from care.emr.models.patient import Patient
from care.emr.models.scheduling.booking import TokenBooking, TokenSlot
from care.emr.models.scheduling.schedule import Schedule
from care.emr.models.scheduling.token import (
    Token,
    TokenCategory,
    TokenQueue,
    TokenSubQueue,
)
from care.facility.models import Facility
from care.fixtures.base import AttributeDict
from care.fixtures.context import care_fixture_context
from care.users.models import User

# (usuario, servicio, prefijo del turno, consultorio)
CONSULTAS = [
    ("dra_rondon", "Medicina General", "MED", "Consultorio 1"),
    ("dr_perez_ped", "Pediatría", "PED", "Consultorio 2"),
    ("dra_mendoza_card", "Cardiología", "CAR", "Consultorio 3"),
    ("dra_salazar_gin", "Obstetricia y Ginecología", "GIN", "Consultorio 4"),
    ("dr_morales_trau", "Traumatología", "TRA", "Consultorio 5"),
]

# (servicio, prefijo del turno, puntos de atención)
SERVICIOS = [
    ("Laboratorio Clínico", "LAB", ["Toma de muestra 1", "Toma de muestra 2"]),
    ("Vacunación", "VAC", ["Vacunatorio"]),
    ("Curaciones y Enfermería", "CUR", ["Sala de curaciones"]),
    ("Farmacia", "FAR", ["Ventanilla 1"]),
]

MOTIVOS_CITA = [
    "Control de hipertensión arterial",
    "Consulta nueva",
    "Revisión de receta",
    "Control programado",
    "Resultado de laboratorio",
    "Control prenatal",
    "Dolor articular",
    "Control de niño sano",
]

MOTIVOS_MOSTRADOR = [
    "Llegó sin cita: dolor abdominal",
    "Llegó sin cita: cefalea persistente",
    "Llegó sin cita: control de tensión",
    "Llegó sin cita: fiebre",
    "Llegó sin cita: curación",
    "Llegó sin cita: dolor lumbar",
    "Llegó sin cita: control de glicemia",
    "Llegó sin cita: molestia respiratoria",
]

CITAS_POR_MEDICO = 5
TURNOS_ATENDIDOS = 3
TURNOS_EN_ESPERA = 2

ATENDIDO = "FULFILLED"
EN_ATENCION = "IN_PROGRESS"
EN_ESPERA = "CREATED"


def log(message):
    print(message)  # noqa: T201


def _reverse(viewname, **kwargs):
    return reverse(viewname, kwargs=kwargs)


def ensure_queue(base, facility, resource_type, resource_id, name, day, owner_q):
    existing = (
        TokenQueue.objects.filter(
            facility=facility,
            date=day,
            name=name,
            resource__resource_type=resource_type,
        )
        .filter(owner_q)
        .first()
    )
    if existing:
        return existing

    created = base.create_token_queue(
        facility.external_id,
        resource_type=resource_type,
        resource_id=resource_id,
        name=name,
        date=day,
    )
    return TokenQueue.objects.get(external_id=created.id)


def ensure_sub_queue(base, facility, resource_type, resource_id, name, owner_q):
    existing = (
        TokenSubQueue.objects.filter(
            facility=facility,
            name=name,
            resource__resource_type=resource_type,
        )
        .filter(owner_q)
        .first()
    )
    if existing:
        return existing

    created = base.create_token_sub_queue(
        facility.external_id,
        resource_type=resource_type,
        resource_id=resource_id,
        name=name,
    )
    return TokenSubQueue.objects.get(external_id=created.id)


def ensure_category(base, facility, resource_type, name, shorthand):
    existing = TokenCategory.objects.filter(facility=facility, name=name).first()
    if existing:
        return existing

    created = base.create_token_category(
        facility.external_id,
        resource_type=resource_type,
        name=name,
        shorthand=shorthand,
    )
    return TokenCategory.objects.get(external_id=created.id)


def normalizar_en_atencion(queue, token_id):
    """Deja un solo turno en atención: los viejos pasan a atendidos."""
    if not token_id:
        return
    Token.objects.filter(queue=queue, status=EN_ATENCION).exclude(
        external_id=token_id
    ).update(status=ATENDIDO)


def ensure_schedule_covers_today(user, day):
    """`get_slots_for_day` compara `valid_from` contra la medianoche del día,
    así que una programación creada hoy no genera cupos para hoy. Se retrocede
    un día para que la agenda del día exista."""
    moved = 0
    for schedule in Schedule.objects.filter(
        resource__user=user, valid_from__date__gte=day
    ):
        schedule.valid_from = schedule.valid_from - timedelta(days=1)
        schedule.save(update_fields=["valid_from", "modified_date"])
        moved += 1
    return moved


def set_status(base, facility_id, queue, token_id, status, sub_queue, note):
    base.patch(
        _reverse(
            "queue-detail",
            facility_external_id=facility_id,
            token_queue_external_id=queue.external_id,
            external_id=token_id,
        ),
        {
            "status": status,
            "sub_queue": sub_queue.external_id if sub_queue else None,
            "note": note,
        },
    )


def set_booking_status(base, facility_id, booking, status):
    """Mueve la cita en el tablero (Reservado → Registrado → En consulta)."""
    if getattr(booking, "status", None) == status:
        return
    try:
        base.patch(
            _reverse(
                "appointments-detail",
                facility_external_id=facility_id,
                external_id=booking.external_id,
            ),
            {"status": status, "note": booking.note or ""},
        )
    except Exception as exc:
        log(f"    aviso: la cita no pasó a {status}: {exc}")


def mark_next(base, facility_id, queue, token_id, sub_queue_id):
    base.post(
        _reverse(
            "queue-set-next",
            facility_external_id=facility_id,
            token_queue_external_id=queue.external_id,
            external_id=token_id,
        ),
        {"sub_queue": sub_queue_id},
    )


def walk_in_token(base, facility_id, queue, categoria, sub_queue, patient, note):
    """Turno de paciente que llega sin cita (idempotente por nota)."""
    existing = Token.objects.filter(queue=queue, note=note).first()
    if existing:
        return AttributeDict(id=existing.external_id, number=existing.number)
    return base.post(
        _reverse(
            "queue-list",
            facility_external_id=facility_id,
            token_queue_external_id=queue.external_id,
        ),
        {
            "patient": patient.external_id,
            "category": categoria.external_id,
            "sub_queue": sub_queue.external_id,
            "note": note,
        },
    )


def build_queue(
    base, facility, resource_type, resource_id, queue_name, day, owner_q, points
):
    queue = ensure_queue(
        base, facility, resource_type, resource_id, queue_name, day, owner_q
    )
    sub_queues = [
        ensure_sub_queue(base, facility, resource_type, resource_id, point, owner_q)
        for point in ["Sala de espera", *points]
    ]
    return queue, sub_queues[0], sub_queues[1:]


def fill_appointments(base, facility, user, queue, categoria, sala, patients, day):
    """Completa la agenda del día con cupos futuros (la API rechaza cupos pasados)."""
    facility_id = facility.external_id
    resource_id = user.external_id
    username = user.username

    ensure_schedule_covers_today(user, day)
    ya_agendadas = TokenBooking.objects.filter(
        token_slot__resource__user=user,
        token_slot__start_datetime__date=day,
        deleted=False,
    ).count()
    if ya_agendadas >= CITAS_POR_MEDICO:
        return 0

    slots = base.get_slots_for_day(
        facility_id, resource_type="practitioner", resource_id=resource_id, day=day
    ).get("results", [])
    ocupados = {
        str(sid)
        for sid in TokenSlot.objects.filter(
            resource__user=user, start_datetime__date=day, allocated__gt=0
        ).values_list("external_id", flat=True)
    }
    now = timezone.now()
    futuros = [
        slot
        for slot in slots
        if slot["id"] not in ocupados and parse_datetime(slot["end_datetime"]) > now
    ]
    futuros.sort(key=lambda slot: parse_datetime(slot["start_datetime"]))
    step = max(1, len(futuros) // CITAS_POR_MEDICO) if futuros else 1
    faltan = CITAS_POR_MEDICO - ya_agendadas

    creadas = 0
    for idx, slot in enumerate(futuros[::step][:faltan]):
        patient = patients[(idx * 5 + len(username)) % len(patients)]
        note = MOTIVOS_CITA[(idx + len(user.last_name)) % len(MOTIVOS_CITA)]
        try:
            booking = base.create_appointment(
                facility_id,
                slot_id=slot["id"],
                patient_id=patient.external_id,
                note=note,
            )
        except Exception as exc:
            log(f"    cupo {slot['start_datetime']} no disponible: {exc}")
            continue

        token = base.post(
            _reverse(
                "appointments-generate-token",
                facility_external_id=facility_id,
                external_id=booking.id,
            ),
            {
                "category": categoria.external_id,
                "note": note,
                "queue": queue.external_id,
            },
        )
        set_status(base, facility_id, queue, token.id, EN_ESPERA, None, note)
        creadas += 1
    return creadas


def fill_practitioner(base, facility, username, service, prefix, room, patients, day):
    user = User.objects.filter(username=username).first()
    if not user:
        log(f"  AVISO: no existe el usuario {username}, se omite")
        return 0, 0

    facility_id = facility.external_id
    resource_id = user.external_id
    owner_q = Q(resource__user__external_id=resource_id)

    queue, sala, puntos = build_queue(
        base,
        facility,
        "practitioner",
        resource_id,
        f"Consulta de {service}",
        day,
        owner_q,
        [room],
    )
    consultorio = puntos[0]
    categoria = ensure_category(base, facility, "practitioner", service, prefix)

    creadas = fill_appointments(
        base, facility, user, queue, categoria, sala, patients, day
    )

    # 2. Tablero de la agenda: lo pasado queda atendido, el primero que viene
    #    está en consulta, el siguiente registrado y el resto reservado.
    now = timezone.now()
    agenda = list(
        TokenBooking.objects.filter(
            token_slot__resource__user=user,
            token_slot__start_datetime__date=day,
            deleted=False,
        )
        .select_related("token_slot")
        .order_by("token_slot__start_datetime")
    )
    en_atencion = None
    proximos = 0
    for booking in agenda:
        token = Token.objects.filter(queue=queue, booking=booking).first()
        note = booking.note or MOTIVOS_CITA[proximos % len(MOTIVOS_CITA)]
        if booking.token_slot.start_datetime < now - timedelta(minutes=20):
            set_booking_status(base, facility_id, booking, "fulfilled")
            if token:
                set_status(
                    base,
                    facility_id,
                    queue,
                    token.external_id,
                    ATENDIDO,
                    consultorio,
                    note,
                )
        elif proximos == 0:
            set_booking_status(base, facility_id, booking, "in_consultation")
            if token:
                set_status(
                    base,
                    facility_id,
                    queue,
                    token.external_id,
                    EN_ATENCION,
                    consultorio,
                    note,
                )
                en_atencion = token
            proximos += 1
        elif proximos == 1:
            set_booking_status(base, facility_id, booking, "checked_in")
            if token:
                set_status(
                    base, facility_id, queue, token.external_id, EN_ESPERA, None, note
                )
            proximos += 1
        elif token:
            set_status(
                base, facility_id, queue, token.external_id, EN_ESPERA, None, note
            )

    # 3. Turnos de mostrador: los ya atendidos esta mañana y los que esperan.
    atendidos = 0
    for idx in range(TURNOS_ATENDIDOS):
        patient = patients[(idx * 3 + len(service)) % len(patients)]
        note = MOTIVOS_MOSTRADOR[idx % len(MOTIVOS_MOSTRADOR)]
        token = walk_in_token(
            base, facility_id, queue, categoria, consultorio, patient, note
        )
        set_status(base, facility_id, queue, token.id, ATENDIDO, consultorio, note)
        atendidos += 1

    for idx in range(TURNOS_EN_ESPERA):
        patient = patients[(idx * 7 + len(username)) % len(patients)]
        note = MOTIVOS_MOSTRADOR[(idx + TURNOS_ATENDIDOS) % len(MOTIVOS_MOSTRADOR)]
        token = walk_in_token(base, facility_id, queue, categoria, None, patient, note)
        set_status(base, facility_id, queue, token.id, EN_ESPERA, None, note)

    if en_atencion:
        mark_next(
            base, facility_id, queue, en_atencion.external_id, consultorio.external_id
        )
    normalizar_en_atencion(queue, en_atencion.external_id)

    log(
        f"  {service:<28} {user.get_full_name():<26} "
        f"{creadas} citas nuevas · {atendidos} atendidos · 1 en consulta · "
        f"{TURNOS_EN_ESPERA} en espera"
    )
    return creadas, atendidos


def ensure_service(base, facility, name):
    service = HealthcareService.objects.filter(facility=facility, name=name).first()
    if service:
        return service
    created = base.create_healthcare_service(facility.external_id, name=name)
    return HealthcareService.objects.get(external_id=created.id)


def fill_service(base, facility, name, prefix, points, patients, day):
    facility_id = facility.external_id
    service = ensure_service(base, facility, name)
    resource_id = service.external_id
    owner_q = Q(resource__healthcare_service__external_id=resource_id)

    queue, _sala, puntos = build_queue(
        base, facility, "healthcare_service", resource_id, name, day, owner_q, points
    )
    categoria = ensure_category(base, facility, "healthcare_service", name, prefix)

    total = 0
    en_atencion = None
    for idx in range(TURNOS_ATENDIDOS + 1 + TURNOS_EN_ESPERA):
        patient = patients[(idx * 3 + len(name)) % len(patients)]
        note = MOTIVOS_MOSTRADOR[idx % len(MOTIVOS_MOSTRADOR)]
        point = puntos[idx % len(puntos)]

        if idx < TURNOS_ATENDIDOS:
            status = ATENDIDO
        elif idx == TURNOS_ATENDIDOS:
            status = EN_ATENCION
        else:
            status = EN_ESPERA

        token = walk_in_token(base, facility_id, queue, categoria, point, patient, note)
        set_status(base, facility_id, queue, token.id, status, point, note)
        total += 1
        if status == EN_ATENCION:
            en_atencion = token
            en_atencion_point = point

    if en_atencion:
        mark_next(
            base, facility_id, queue, en_atencion.id, en_atencion_point.external_id
        )
    normalizar_en_atencion(queue, en_atencion.id)

    log(
        f"  {name:<28} {'(servicio)':<26} {total} turnos · {prefix}-001..{prefix}-{total:03d}"
    )
    return total


def load_tachira_hoy(base):
    facility = Facility.objects.get(name="Fundahosta")
    day = timezone.localdate()
    now = timezone.localtime()

    log(f"Fundahosta · {day} · hora actual {now:%H:%M}")

    patients = list(Patient.objects.order_by("created_date")[:40])
    if not patients:
        log("  AVISO: no hay pacientes; corré primero los seeds de pacientes")
        return

    log("\nConsultas con cita:")
    citas = 0
    for username, service, prefix, room in CONSULTAS:
        citas += fill_practitioner(
            base, facility, username, service, prefix, room, patients, day
        )[0]

    log("\nServicios de salud (sin cita):")
    turnos = 0
    for name, prefix, points in SERVICIOS:
        turnos += fill_service(base, facility, name, prefix, points, patients, day)

    log(
        f"\nListo: {citas} citas con turno en {len(CONSULTAS)} consultas, "
        f"{turnos} turnos en {len(SERVICIOS)} servicios, todo para {day}."
    )


if __name__ == "__main__":
    with care_fixture_context() as base:
        load_tachira_hoy(base)
