import time
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from care.emr.models.healthcare_service import HealthcareService
from care.emr.models.patient import Patient, PatientIdentifier, PatientIdentifierConfig
from care.emr.models.scheduling.booking import TokenBooking, TokenSlot
from care.emr.models.scheduling.schedule import SchedulableResource
from care.emr.models.scheduling.token import Token, TokenCategory, TokenQueue
from care.emr.resources.scheduling.slot.spec import BookingStatusChoices
from care.emr.resources.scheduling.token.spec import TokenStatusOptions
from tv_signage.models import DisplaySpecialty, TvCallEvent, TvScreen
from tv_signage.services.queue_flow import CARACAS_TZ, call_next_for_resource

DEMO_TAG = "[DEMO-TV]"

DEMO_SPECIALTIES = [
    ("Medicina Integral", "MED", "Consultorio 1", 12, 8, 16),
    ("Pediatría", "PED", "Consultorio 2", 15, 10, 20),
    ("Ginecología", "GIN", "Consultorio 3", 18, 12, 24),
    ("Cardiología", "CAR", "Consultorio 4", 20, 15, 25),
    ("Odontología", "ODO", "Consultorio 5", 15, 10, 20),
    ("Traumatología", "TRA", "Consultorio 6", 15, 12, 22),
    ("Oftalmología", "OFT", "Consultorio 7", 14, 10, 18),
    ("Dermatología", "DER", "Consultorio 8", 12, 8, 15),
    ("Neumonología", "NEU", "Consultorio 9", 18, 12, 24),
    ("Laboratorio", "LAB", "Taquilla 1", 8, 5, 12),
]


class Command(BaseCommand):
    help = "Carga datos demo para visualizar APP TV (reversible con --clear)."

    def add_arguments(self, parser):
        parser.add_argument("--screen", default="5101", help="Código de pantalla")
        parser.add_argument(
            "--clear",
            action="store_true",
            help="Elimina los datos demo creados por este comando",
        )
        parser.add_argument(
            "--simulate",
            action="store_true",
            help="Avanza pacientes automáticamente (FULFILLED -> siguiente) cada N segundos",
        )
        parser.add_argument(
            "--interval",
            type=int,
            default=4,
            help="Segundos entre cada avance en modo --simulate (default: 4)",
        )
        parser.add_argument(
            "--steps",
            type=int,
            default=0,
            help="Número máximo de avances en --simulate (0 = infinito hasta Ctrl+C)",
        )

    def handle(self, *args, **options):
        screen = TvScreen.objects.select_related("facility").filter(code=options["screen"]).first()
        if screen is None:
            self.stderr.write(f"No se encontró TvScreen con código {options['screen']}")
            return

        facility = screen.facility
        if options["clear"]:
            self._clear_demo(facility, screen)
            return

        if options["simulate"]:
            self._simulate(facility, options["interval"], options["steps"])
            return

        self._seed_demo(facility, screen)

    def _clear_demo(self, facility, screen):
        booking_ids = list(
            TokenBooking.objects.filter(
                token_slot__resource__facility=facility, note=DEMO_TAG
            ).values_list("patient_id", flat=True)
        )
        TvCallEvent.objects.filter(facility=facility, booking__note=DEMO_TAG).delete()
        DisplaySpecialty.objects.filter(facility=facility, token_category__metadata__demo=True).delete()
        TokenBooking.objects.filter(token_slot__resource__facility=facility, note=DEMO_TAG).update(token=None)
        TokenBooking.objects.filter(token_slot__resource__facility=facility, note=DEMO_TAG).delete()
        Token.objects.filter(facility=facility, note=DEMO_TAG).delete()
        TokenSlot.objects.filter(
            resource__facility=facility,
            resource__healthcare_service__extra_details=DEMO_TAG,
        ).delete()
        TokenQueue.objects.filter(facility=facility, name__startswith=DEMO_TAG).delete()
        SchedulableResource.objects.filter(
            facility=facility, healthcare_service__extra_details=DEMO_TAG
        ).delete()
        TokenCategory.objects.filter(
            facility=facility, metadata__demo=True
        ).delete()
        HealthcareService.objects.filter(facility=facility, extra_details=DEMO_TAG).delete()
        if booking_ids:
            Patient.objects.filter(id__in=booking_ids, name__startswith=DEMO_TAG).delete()
        screen.rotation_s = 10
        screen.save(update_fields=["rotation_s", "updated_at"])
        self.stdout.write(self.style.SUCCESS(f"Datos demo limpiados para {facility.name}."))

    def _seed_demo(self, facility, screen):
        self._clear_demo(facility, screen)

        screen.rotation_s = 4
        screen.idle_video_s = 60
        screen.save(update_fields=["rotation_s", "idle_video_s", "updated_at"])

        now = timezone.now()
        local_today = now.astimezone(CARACAS_TZ).date()
        id_cfg = PatientIdentifierConfig.objects.filter(facility=facility, deleted=False).first()
        if id_cfg is None:
            id_cfg = PatientIdentifierConfig.objects.create(
                status="active",
                facility=facility,
                config={"display": "Cédula"},
            )

        patient_seq = 1
        for idx, (name, shorthand, room, avg_m, min_m, max_m) in enumerate(DEMO_SPECIALTIES, start=1):
            hs = HealthcareService.objects.create(
                facility=facility,
                name=name,
                internal_type="clinical",
                extra_details=DEMO_TAG,
            )
            cat = TokenCategory.objects.create(
                facility=facility,
                resource_type="healthcare_service",
                name=name,
                shorthand=shorthand,
                metadata={"demo": True},
                default=(idx == 1),
            )
            resource = SchedulableResource.objects.create(
                facility=facility,
                resource_type="healthcare_service",
                healthcare_service=hs,
            )
            DisplaySpecialty.objects.create(
                facility=facility,
                name=name,
                shorthand=shorthand,
                healthcare_service=hs,
                token_category=cat,
                room_label=room,
                avg_consult_min=avg_m,
                min_consult_min=min_m,
                max_consult_min=max_m,
                display_order=idx,
                is_active=True,
            )
            queue = TokenQueue.objects.create(
                facility=facility,
                resource=resource,
                date=local_today,
                is_primary=True,
                name=f"{DEMO_TAG} {name}",
            )
            slot = TokenSlot.objects.create(
                resource=resource,
                start_datetime=now,
                end_datetime=now + timedelta(hours=4),
            )

            # 6 pacientes por especialidad: 1ro en atención, 2-6 en espera (5 próximos)
            for j in range(1, 7):
                cedula = f"V-{18000000 + (patient_seq * 137)}"
                patient = Patient.objects.create(
                    name=f"{DEMO_TAG} Paciente {patient_seq}",
                    gender="male" if patient_seq % 2 else "female",
                )
                PatientIdentifier.objects.create(
                    facility=facility,
                    patient=patient,
                    config=id_cfg,
                    value=cedula,
                )
                patient_seq += 1

                booking = TokenBooking.objects.create(
                    token_slot=slot,
                    patient=patient,
                    status=BookingStatusChoices.booked.value,
                    note=DEMO_TAG,
                )
                token = Token.objects.create(
                    facility=facility,
                    patient=patient,
                    queue=queue,
                    category=cat,
                    number=j,
                    status=TokenStatusOptions.CREATED.value,
                    note=DEMO_TAG,
                    booking=booking,
                )
                booking.token = token
                booking.status = BookingStatusChoices.checked_in.value
                booking.save(update_fields=["token", "status"])

            call_next_for_resource(facility.id, resource, auto_call_only=True)

        self.stdout.write(
            self.style.SUCCESS(
                f"Seed demo listo en {facility.name} (pantalla {screen.code}): "
                f"10 especialidades, 40 pacientes, rotación cada 4 s."
            )
        )

    def _simulate(self, facility, interval_s: int, max_steps: int):
        resources = list(
            SchedulableResource.objects.filter(
                facility=facility,
                healthcare_service__extra_details=DEMO_TAG,
                deleted=False,
            ).order_by("id")
        )
        if not resources:
            self.stderr.write("No hay datos demo activos. Ejecuta primero sin --simulate.")
            return

        step = 0
        idx = 0
        self.stdout.write(f"Simulando avance de pacientes cada {interval_s} s (Ctrl+C para detener)...")
        try:
            while max_steps == 0 or step < max_steps:
                res = resources[idx % len(resources)]
                active_ev = TvCallEvent.objects.filter(
                    facility=facility,
                    resource=res,
                    status__in=[TvCallEvent.STATUS_LLAMADO, TvCallEvent.STATUS_EN_CONSULTA],
                ).first()
                if active_ev and active_ev.booking_id:
                    b = active_ev.booking
                    b.status = BookingStatusChoices.fulfilled.value
                    b.save()
                    self.stdout.write(
                        f"[{step + 1}] {active_ev.specialty_name}: salió {active_ev.token_display} -> llamado siguiente"
                    )
                else:
                    ev = call_next_for_resource(facility.id, res, auto_call_only=False)
                    if ev:
                        self.stdout.write(
                            f"[{step + 1}] {ev.specialty_name}: llamado {ev.token_display}"
                        )
                idx += 1
                step += 1
                time.sleep(max(1, interval_s))
        except KeyboardInterrupt:
            self.stdout.write("Simulación detenida.")
