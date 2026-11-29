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
        self.user = self.create_user()
        self.geo_organization = self.create_organization(org_type="govt")
        self.facility_url = reverse("facility-list")
        self.client.force_authenticate(user=self.superuser)

    def facility_detail_url(self, facility_id):
        return reverse("facility-detail", kwargs={"external_id": facility_id})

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

    def test_create_facility_with_too_long_email(self):
        # 262 characters: beyond the 254-char column, so it must be rejected at
        # the spec instead of blowing up on insert.
        email = f"{'a' * 250}@example.com"
        self.assertGreater(len(email), 254)
        response = self.client.post(
            self.facility_url,
            self.facility_data(email=email),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("254", str(response.data))
        self.assertFalse(Facility.objects.filter(name="Email Facility").exists())

    def test_users_without_access_cannot_read_or_update_email(self):
        created = self.client.post(
            self.facility_url,
            self.facility_data(email="privada@salud.gob.ve"),
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_200_OK)
        url = self.facility_detail_url(created.data["id"])

        self.client.force_authenticate(user=self.user)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_404_NOT_FOUND)
        response = self.client.patch(url, {"email": "otro@salud.gob.ve"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        facility = Facility.objects.get(external_id=created.data["id"])
        self.assertEqual(facility.email, "privada@salud.gob.ve")

    def test_update_facility_email(self):
        created = self.client.post(
            self.facility_url,
            self.facility_data(email="old@salud.gob.ve"),
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        response = self.client.patch(
            self.facility_detail_url(created.data["id"]),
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
            self.facility_data(
                name="Public Email Facility", email="publica@salud.gob.ve"
            ),
            format="json",
        )
        self.client.force_authenticate(user=None)

        response = self.client.get(reverse("getallfacilities-list"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        facility_item = next(
            item
            for item in response.data["results"]
            if item["name"] == "Public Email Facility"
        )
        self.assertEqual(facility_item["email"], "publica@salud.gob.ve")
