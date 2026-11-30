from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from rest_framework import status

from care.emr.models.patient import PatientIdentifier, PatientIdentifierConfig
from care.emr.resources.patient_identifier.spec import PatientIdentifierStatus
from care.emr.services.cedula_ve import (
    CedulaLookupService,
    CedulaProviderResult,
    UserCedulaLookupService,
    normalize_ve_cedula,
    validate_ve_cedula_realism,
)
from care.security.permissions.patient import PatientPermissions
from care.security.permissions.user import UserPermissions
from care.utils.tests.base import CareAPITestBase


class _FakeProvider:
    def __init__(self, result: CedulaProviderResult):
        self.result = result
        self.calls = 0

    def lookup(self, nacionalidad: str, digits: str) -> CedulaProviderResult:
        self.calls += 1
        return self.result


class TestNormalizeVeCedula(CareAPITestBase):
    def test_normalizes_various_formats(self):
        self.assertEqual(
            normalize_ve_cedula("31.060.856", "V"),
            ("V-31060856", "V", "31060856"),
        )
        self.assertEqual(
            normalize_ve_cedula("v-031060856"),
            ("V-31060856", "V", "31060856"),
        )
        self.assertEqual(
            normalize_ve_cedula("e81234567"),
            ("E-81234567", "E", "81234567"),
        )

    def test_rejects_invalid_inputs(self):
        for bad in ["123", "1234567890", "00000", "ABC", "X-12345678"]:
            with self.assertRaises(ValueError):
                normalize_ve_cedula(bad)


@override_settings(
    CEDULA_API_ENABLED=True,
    CEDULA_API_APP_ID="test-app",
    CEDULA_API_TOKEN="test-token",
    CEDULA_IDENTIFIER_SYSTEM="system.care.ohc.network/ve-cedula",
)
class TestCedulaLookupAPI(CareAPITestBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.user = self.create_user()
        self.org = self.create_organization(org_type="govt")
        self.facility = self.create_facility(user=self.user)
        self.role = self.create_role_with_permissions(
            permissions=[PatientPermissions.can_create_patient.name]
        )
        self.attach_role_organization_user(self.org, self.user, self.role)
        self.cedula_config = PatientIdentifierConfig.objects.create(
            status=PatientIdentifierStatus.active.value,
            facility=None,
            config={
                "use": "official",
                "display": "Cédula de Identidad",
                "system": "system.care.ohc.network/ve-cedula",
                "required": False,
                "unique": True,
                "regex": r"^(V|E)-[1-9][0-9]{4,8}$",
                "retrieve_config": {"retrieve_with_year_of_birth": True},
            },
        )
        self.client.force_authenticate(user=self.user)

    def test_service_external_lookup_and_cache(self):
        fake = _FakeProvider(
            CedulaProviderResult(
                status="found",
                nacionalidad="V",
                cedula="31060856",
                primer_nombre="LUIS",
                segundo_nombre="ANGEL",
                primer_apellido="LANDKOER",
                segundo_apellido="DEVIA",
                rif="V310608560",
                fecha_nac="0000-00-00",
            )
        )
        service = CedulaLookupService(provider=fake)
        res1 = service.lookup(self.user, "31.060.856", "V")
        self.assertEqual(res1["lookup_status"], "found_external")
        self.assertEqual(res1["normalized_cedula"], "V-31060856")
        self.assertEqual(res1["prefill"]["name"], "Luis Angel Landkoer Devia")
        self.assertIsNone(res1["prefill"]["date_of_birth"])
        self.assertIn("dob_unavailable", res1["warnings"])
        self.assertEqual(fake.calls, 1)

        # Second call hits cache
        res2 = service.lookup(self.user, "V-31060856")
        self.assertTrue(res2["cached"])
        self.assertEqual(fake.calls, 1)

    def test_service_local_first_blocks_external_call(self):
        patient = self.create_patient(geo_organization=self.org)
        PatientIdentifier.objects.create(
            patient=patient,
            config=self.cedula_config,
            value="V-31060856",
            is_unique=True,
        )
        fake = _FakeProvider(CedulaProviderResult(status="not_found"))
        res = CedulaLookupService(provider=fake).lookup(self.user, "31060856", "V")
        self.assertEqual(res["lookup_status"], "found_local")
        self.assertTrue(res["exists_locally"])
        self.assertEqual(fake.calls, 0)

    def test_service_unavailable_degrades_gracefully_without_caching(self):
        fake = _FakeProvider(
            CedulaProviderResult(status="unavailable", warning="external_timeout")
        )
        service = CedulaLookupService(provider=fake)
        res = service.lookup(self.user, "12345678", "V")
        self.assertEqual(res["lookup_status"], "external_unavailable")
        self.assertTrue(res["fallback_required"])
        self.assertIn("external_timeout", res["warnings"])
        self.assertIsNone(cache.get("ve:cedula:v1:V:12345678"))

    def test_endpoint_requires_permission_and_validates_format(self):
        no_perm_user = self.create_user(username="noperm")
        self.client.force_authenticate(user=no_perm_user)
        resp = self.client.post(
            "/api/v1/patient/cedula_lookup/",
            {"nacionalidad": "V", "cedula": "31060856"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=self.user)
        bad = self.client.post(
            "/api/v1/patient/cedula_lookup/",
            {"nacionalidad": "V", "cedula": "12"},
            format="json",
        )
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("care.emr.services.cedula_ve.ApiCedulaComVeAdapter.lookup")
    def test_endpoint_masks_secrets_and_returns_prefill(self, mock_lookup):
        mock_lookup.return_value = CedulaProviderResult(
            status="found",
            nacionalidad="V",
            cedula="31060856",
            primer_nombre="LUIS",
            segundo_nombre="ANGEL",
            primer_apellido="LANDKOER",
            segundo_apellido="DEVIA",
            rif="V310608560",
            fecha_nac="0000-00-00",
        )
        resp = self.client.post(
            "/api/v1/patient/cedula_lookup/",
            {"nacionalidad": "V", "cedula": "31060856"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        body = resp.json()
        self.assertEqual(body["lookup_status"], "found_external")
        self.assertNotIn("test-token", str(body))
        self.assertNotIn("test-app", str(body))

    def test_realism_rejects_fake_sequences(self):
        for fake in ["11111111", "12345678", "87654321"]:
            with self.assertRaises(ValueError):
                validate_ve_cedula_realism(fake)

    def test_user_and_patient_share_padron_cache(self):
        fake = _FakeProvider(
            CedulaProviderResult(
                status="found",
                nacionalidad="V",
                cedula="31060856",
                primer_nombre="LUIS",
                segundo_nombre="ANGEL",
                primer_apellido="LANDKOER",
                segundo_apellido="DEVIA",
                rif="V310608560",
                fecha_nac="0000-00-00",
            )
        )
        u_res = UserCedulaLookupService(provider=fake).lookup("31060856", "V")
        self.assertEqual(u_res["lookup_status"], "found_external")
        self.assertEqual(u_res["prefill"]["first_name"], "Luis Angel")
        self.assertEqual(u_res["prefill"]["last_name"], "Landkoer Devia")
        self.assertEqual(fake.calls, 1)

        p_res = CedulaLookupService(provider=fake).lookup(self.user, "31060856", "V")
        self.assertTrue(p_res["cached"])
        self.assertEqual(fake.calls, 1)

    @patch("care.emr.services.cedula_ve.ApiCedulaComVeAdapter.lookup")
    def test_user_cedula_lookup_endpoint(self, mock_lookup):
        mock_lookup.return_value = CedulaProviderResult(
            status="found",
            nacionalidad="V",
            cedula="31060856",
            primer_nombre="LUIS",
            segundo_nombre="ANGEL",
            primer_apellido="LANDKOER",
            segundo_apellido="DEVIA",
        )
        admin_user = self.create_user(username="usercreator")
        role = self.create_role_with_permissions(
            permissions=[UserPermissions.can_create_user.name]
        )
        self.attach_role_organization_user(self.org, admin_user, role)
        self.client.force_authenticate(user=admin_user)
        resp = self.client.post(
            "/api/v1/users/cedula_lookup/",
            {"nacionalidad": "V", "cedula": "31060856"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        body = resp.json()
        self.assertEqual(body["lookup_status"], "found_external")
        self.assertEqual(body["prefill"]["first_name"], "Luis Angel")
        self.assertEqual(body["prefill"]["last_name"], "Landkoer Devia")
