from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from care.emr.models.healthcare_service import HealthcareService
from care.emr.models.organization import FacilityOrganization, FacilityOrganizationUser
from care.emr.models.patient import (
    Patient,
    PatientIdentifier,
    PatientIdentifierConfig,
    PatientIdentifierConfigCache,
)
from care.emr.models.scheduling.booking import TokenBooking, TokenSlot
from care.emr.models.scheduling.schedule import SchedulableResource
from care.emr.models.scheduling.token import Token, TokenCategory, TokenQueue
from care.emr.resources.scheduling.slot.spec import BookingStatusChoices
from care.emr.resources.scheduling.token.spec import TokenStatusOptions
from care.facility.models.facility import Facility
from care.security.models import RoleModel
from care.users.models import User
from tv_signage.models import DisplaySpecialty, TvCallEvent, TvScreen
from tv_signage.services.enrollment import create_enrollment_code
from tv_signage.services.masking import mask_cedula
from tv_signage.services.queue_flow import CARACAS_TZ, build_screen_snapshot


class MaskingUnitTests(TestCase):
    def test_mask_cedula_option_1(self):
        self.assertEqual(mask_cedula("V-12345891"), "V-***.***-5891")
        self.assertEqual(mask_cedula("E9876543"), "E-***.***-6543")
        self.assertEqual(mask_cedula("V-12.345.891", tail_digits=3), "V-***.***-891")
        self.assertEqual(mask_cedula(""), "---")
        self.assertNotIn("1234", mask_cedula("V-12345891"))


class TvSignageAPITests(TestCase):
    def setUp(self):
        cache.clear()
        PatientIdentifierConfigCache.configs = {}
        PatientIdentifierConfigCache.instance_configs = None
        PatientIdentifierConfigCache.facility_configs = {}
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="tv_admin_test",
            password="test-password-123",
            email="tvadmin@example.com",
            first_name="Admin",
            last_name="TV",
            user_type="staff",
            gender="male",
            phone_number="+584141234567",
        )
        self.facility_a = Facility.objects.create(
            name="Hospital Central",
            facility_type=2,
            address="San Cristobal",
            pincode=5001,
            phone_number="+582761234567",
            created_by=self.user,
        )
        self.facility_b = Facility.objects.create(
            name="Hospital Rubio",
            facility_type=2,
            address="Rubio",
            pincode=5030,
            phone_number="+582767654321",
            created_by=self.user,
        )
        self.screen_a = TvScreen.objects.create(
            facility=self.facility_a,
            code="5101",
            name="Sala General A",
            auto_call_first=True,
        )
        self.screen_b = TvScreen.objects.create(
            facility=self.facility_b,
            code="5201",
            name="Sala General B",
        )

        self.org_a = FacilityOrganization.objects.create(
            facility=self.facility_a, name="Admin A", org_type="team"
        )
        self.role = RoleModel.objects.create(name="tv_admin_role")
        FacilityOrganizationUser.objects.create(
            organization=self.org_a, user=self.user, role=self.role
        )

    def _enroll_screen_a(self):
        raw_code, _ = create_enrollment_code(self.screen_a, created_by=self.user)
        resp = self.client.post("/api/tv_signage/v1/enroll/", {"code": raw_code}, format="json")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        return data["device_id"], data["secret"]

    def test_enroll_and_single_use(self):
        raw_code, _ = create_enrollment_code(self.screen_a, created_by=self.user)
        resp = self.client.post("/api/tv_signage/v1/enroll/", {"code": raw_code}, format="json")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("device_id", resp.json())
        self.assertIn("secret", resp.json())

        # Reutilizar el mismo código debe fallar
        resp2 = self.client.post("/api/tv_signage/v1/enroll/", {"code": raw_code}, format="json")
        self.assertEqual(resp2.status_code, 400)

    def test_snapshot_isolation_etag_and_revocation(self):
        device_id, secret = self._enroll_screen_a()
        auth_header = f"Device {device_id}:{secret}"

        # Acceso a su propia pantalla -> 200 + ETag
        snap = self.client.get(
            "/api/tv_signage/v1/screens/5101/snapshot/",
            HTTP_AUTHORIZATION=auth_header,
        )
        self.assertEqual(snap.status_code, 200)
        etag = snap.headers["ETag"]
        self.assertEqual(snap.json()["screen"]["code"], "5101")

        # Polling con If-None-Match -> 304
        snap_304 = self.client.get(
            "/api/tv_signage/v1/screens/5101/snapshot/",
            HTTP_AUTHORIZATION=auth_header,
            HTTP_IF_NONE_MATCH=etag,
        )
        self.assertEqual(snap_304.status_code, 304)

        # Intento cruzado hacia pantalla de otra sede -> 404
        cross = self.client.get(
            "/api/tv_signage/v1/screens/5201/snapshot/",
            HTTP_AUTHORIZATION=auth_header,
        )
        self.assertEqual(cross.status_code, 404)

        # Revocación remota -> 401
        self.client.force_authenticate(user=self.user)
        rev = self.client.post(
            f"/api/tv_signage/v1/admin/tv-citas/screens/{self.screen_a.id}/revoke/"
        )
        self.assertEqual(rev.status_code, 200)

        self.client.force_authenticate(user=None)
        after_revoke = self.client.get(
            "/api/tv_signage/v1/screens/5101/snapshot/",
            HTTP_AUTHORIZATION=auth_header,
        )
        self.assertEqual(after_revoke.status_code, 401)

    def test_auto_token_on_checkin_and_advance_on_fulfilled(self):
        category = TokenCategory.objects.create(
            facility=self.facility_a,
            resource_type="practitioner",
            name="Medicina Integral",
            shorthand="MED",
            default=True,
        )
        DisplaySpecialty.objects.create(
            facility=self.facility_a,
            name="Medicina Integral",
            shorthand="MED",
            token_category=category,
            room_label="Consultorio 3",
            avg_consult_min=15,
            min_consult_min=10,
            max_consult_min=20,
        )
        resource = SchedulableResource.objects.create(
            facility=self.facility_a,
            resource_type="practitioner",
            user=self.user,
        )
        now = timezone.now()
        slot = TokenSlot.objects.create(
            resource=resource,
            start_datetime=now,
            end_datetime=now + timedelta(minutes=30),
        )
        id_cfg = PatientIdentifierConfig.objects.create(
            status="active",
            facility=self.facility_a,
            config={"display": "Cédula"},
        )

        p1 = Patient.objects.create(name="Paciente Uno", gender="male")
        PatientIdentifier.objects.create(
            patient=p1, facility=self.facility_a, config=id_cfg, value="V-12345891"
        )
        p2 = Patient.objects.create(name="Paciente Dos", gender="female")
        PatientIdentifier.objects.create(
            patient=p2, facility=self.facility_a, config=id_cfg, value="V-20987204"
        )

        b1 = TokenBooking.objects.create(
            token_slot=slot,
            patient=p1,
            status=BookingStatusChoices.booked.value,
        )
        b2 = TokenBooking.objects.create(
            token_slot=slot,
            patient=p2,
            status=BookingStatusChoices.booked.value,
        )

        # Check-in paciente 1: genera token (D-52) y auto-llama al primero (D-53)
        with self.captureOnCommitCallbacks(execute=True):
            b1.status = BookingStatusChoices.checked_in.value
            b1.save()

        b1.refresh_from_db()
        self.assertIsNotNone(b1.token)
        ev1 = TvCallEvent.objects.filter(booking=b1, status="LLAMADO").first()
        self.assertIsNotNone(ev1)
        self.assertEqual(ev1.id_masked, "V-***.***-5891")
        self.assertTrue(ev1.token_display.startswith("MED-"))

        snap, _ = build_screen_snapshot(self.screen_a)
        self.assertEqual(snap["layout"]["grid"], "1x1")
        self.assertEqual(snap["specialties"][0]["now_calling"]["id_display"], "V-12345891")
        self.assertEqual(snap["priority"]["id_display"], "V-12345891")

        # Check-in paciente 2: entra en espera (no interrumpe al paciente 1)
        with self.captureOnCommitCallbacks(execute=True):
            b2.status = BookingStatusChoices.checked_in.value
            b2.save()

        b2.refresh_from_db()
        self.assertIsNotNone(b2.token)
        self.assertFalse(TvCallEvent.objects.filter(booking=b2).exists())

        # Médico marca paciente 1 FULFILLED -> paciente 2 pasa a LLAMADO automáticamente (D-47)
        with self.captureOnCommitCallbacks(execute=True):
            b1.status = BookingStatusChoices.fulfilled.value
            b1.save()

        ev1.refresh_from_db()
        self.assertEqual(ev1.status, "FINALIZADO")
        ev2 = TvCallEvent.objects.filter(booking=b2, status="LLAMADO").first()
        self.assertIsNotNone(ev2)
        self.assertEqual(ev2.id_masked, "V-***.***-7204")

    def test_snapshot_fallback_without_display_specialty_and_walkin_kiosk(self):
        hs = HealthcareService.objects.create(
            facility=self.facility_a,
            name="Pediatría",
            internal_type="clinical",
        )
        cat = TokenCategory.objects.create(
            facility=self.facility_a,
            resource_type="healthcare_service",
            name="Pediatría",
            shorthand="PED",
            default=True,
        )
        res = SchedulableResource.objects.create(
            facility=self.facility_a,
            resource_type="healthcare_service",
            healthcare_service=hs,
        )
        today = timezone.now().astimezone(CARACAS_TZ).date()
        queue = TokenQueue.objects.create(
            facility=self.facility_a,
            resource=res,
            date=today,
            name="Cola Pediatría",
            is_primary=True,
        )
        p_walkin = Patient.objects.create(name="Walkin Uno", gender="male")
        p_kiosk = Patient.objects.create(name="Kiosk Dos", gender="female")

        with self.captureOnCommitCallbacks(execute=True):
            t_walkin = Token.objects.create(
                facility=self.facility_a,
                patient=p_walkin,
                queue=queue,
                category=cat,
                number=1,
                status=TokenStatusOptions.IN_PROGRESS.value,
            )

        slot = TokenSlot.objects.create(
            resource=res,
            start_datetime=timezone.now(),
            end_datetime=timezone.now() + timedelta(minutes=20),
        )
        b_kiosk = TokenBooking.objects.create(
            token_slot=slot,
            patient=p_kiosk,
            status=BookingStatusChoices.booked.value,
        )
        t_kiosk = Token.objects.create(
            facility=self.facility_a,
            patient=p_kiosk,
            queue=queue,
            category=cat,
            number=2,
            status=TokenStatusOptions.CREATED.value,
            booking=b_kiosk,
        )
        b_kiosk.token = t_kiosk
        b_kiosk.save(update_fields=["token"])

        payload, _ = build_screen_snapshot(self.screen_a)
        self.assertEqual(len(payload["specialties"]), 1)
        spec_item = payload["specialties"][0]
        self.assertEqual(spec_item["name"], "Pediatría")
        self.assertEqual(spec_item["queue_state"], "ACTIVE")
        self.assertEqual(spec_item["now_calling"]["token"], "PED-001")
        self.assertEqual(spec_item["wait"]["ahead"], 1)
        self.assertEqual(spec_item["next"][0]["token"], "PED-002")

        # Finalizar walk-in -> cierra evento
        with self.captureOnCommitCallbacks(execute=True):
            t_walkin.status = TokenStatusOptions.FULFILLED.value
            t_walkin.save()
        self.assertFalse(
            TvCallEvent.objects.filter(
                token=t_walkin, status__in=["LLAMADO", "EN_CONSULTA"]
            ).exists()
        )

    def test_per_screen_specialty_selection_and_priority_isolation(self):
        s1 = DisplaySpecialty.objects.create(
            facility=self.facility_a,
            name="Medicina Integral",
            shorthand="MED",
            room_label="Consultorio 1",
            display_order=1,
        )
        s2 = DisplaySpecialty.objects.create(
            facility=self.facility_a,
            name="Oncología",
            shorthand="ONC",
            room_label="Consultorio 2",
            is_sensitive=True,
            display_order=2,
        )
        TvCallEvent.objects.create(
            facility=self.facility_a,
            specialty_name="Medicina Integral",
            room_label="Consultorio 1",
            token_display="MED-001",
            id_masked="V-***.***-1111",
            status=TvCallEvent.STATUS_LLAMADO,
        )

        # Asignar solo Oncología a screen_a vía endpoint admin
        self.client.force_authenticate(user=self.user)
        patch_resp = self.client.patch(
            f"/api/tv_signage/v1/admin/tv-citas/screens/{self.screen_a.id}/",
            {"specialty_ids": [str(s2.id)]},
            format="json",
        )
        self.assertEqual(patch_resp.status_code, 200)
        self.assertEqual(patch_resp.json()["specialty_ids"], [str(s2.id)])

        snap, _ = build_screen_snapshot(self.screen_a)
        self.assertEqual(snap["layout"]["grid"], "1x1")
        self.assertEqual(len(snap["specialties"]), 1)
        self.assertEqual(snap["specialties"][0]["name"], "Consulta")
        # El llamado de Medicina Integral NO debe disparar PRIORITY en esta TV
        self.assertEqual(snap["state"], "NORMAL")
        self.assertIsNone(snap["priority"])

        # Asignar ambas especialidades -> grid 2x1
        patch_both = self.client.patch(
            f"/api/tv_signage/v1/admin/tv-citas/screens/{self.screen_a.id}/",
            {"specialty_ids": [str(s1.id), str(s2.id)]},
            format="json",
        )
        self.assertEqual(patch_both.status_code, 200)
        snap2, _ = build_screen_snapshot(self.screen_a)
        self.assertEqual(snap2["layout"]["grid"], "2x1")
        self.assertEqual(snap2["state"], "PRIORITY")
