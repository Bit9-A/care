from django.urls import reverse
from rest_framework import status

from care.facility.models import Facility
from care.facility.models.facility import REVERSE_FACILITY_TYPES
from care.utils.tests.base import CareAPITestBase

NON_CLASSIFIED_TYPE_LABEL = REVERSE_FACILITY_TYPES[3]  # "Otro"


class TestFacilityEmailAPI(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.superuser = self.create_super_user()
        self.geo_organization = self.create_organization(org_type="govt")
        self.facility_url = reverse("facility-list")
        self.client.force_authenticate(user=self.superuser)

    def facility_data(self, **overrides):
        data = {
            "name": "Email Facility",
            "description": "Test desc",
            "facility_type": NON_CLASSIFIED_TYPE_LABEL,
            "address": "Test Address",
            "pincode": 3101,
            "phone_number": "+911234567890",
            "is_public": True,
            "geo_organization": str(self.geo_organization.external_id),
            "features": [],
        }
        data.update(overrides)
        return data

    def test_create_facility_with_email(self):
        response = self.client.post(
            self.facility_url,
            self.facility_data(email="hospital.central@salud.gob.ve"),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["email"], "hospital.central@salud.gob.ve")

        facility = Facility.objects.get(external_id=response.data["id"])
        self.assertEqual(facility.email, "hospital.central@salud.gob.ve")

    def test_create_facility_without_email_stores_blank(self):
        response = self.client.post(
            self.facility_url, self.facility_data(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["email"], "")

        facility = Facility.objects.get(external_id=response.data["id"])
        self.assertEqual(facility.email, "")

    def test_create_facility_with_blank_email(self):
        response = self.client.post(
            self.facility_url, self.facility_data(email=""), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["email"], "")

    def test_create_facility_with_invalid_email(self):
        response = self.client.post(
            self.facility_url,
            self.facility_data(email="not-an-email"),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Invalid email address", str(response.data))
        self.assertFalse(Facility.objects.filter(name="Email Facility").exists())

    def test_update_facility_email(self):
        created = self.client.post(
            self.facility_url,
            self.facility_data(email="old@salud.gob.ve"),
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        response = self.client.patch(
            reverse("facility-detail", kwargs={"external_id": created.data["id"]}),
            self.facility_data(email="new@salud.gob.ve"),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["email"], "new@salud.gob.ve")

        facility = Facility.objects.get(external_id=created.data["id"])
        self.assertEqual(facility.email, "new@salud.gob.ve")

    def test_public_list_exposes_email(self):
        self.client.post(
            self.facility_url,
            self.facility_data(email="publica@salud.gob.ve"),
            format="json",
        )
        self.client.force_authenticate(user=None)

        response = self.client.get(reverse("getallfacilities-list"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["results"][0]["email"], "publica@salud.gob.ve")
