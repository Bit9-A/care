import json
from unittest import mock

from django.urls import reverse
from rest_framework import status

from care.facility.models.facility import (
    REVERSE_FACILITY_CLASSIFICATIONS,
    REVERSE_FACILITY_TYPES,
    Facility,
)
from care.utils.tests.base import CareAPITestBase

test_facility_extensions = json.dumps(
    {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "Facility Alternate ID",
        "type": "object",
        "properties": {"alternate_id": {"type": "string"}},
        "additionalProperties": False,
    }
)

# Facility type labels used by classification tests (code -> label comes from
# FACILITY_TYPES in care/facility/models/facility.py).
HOSPITAL_TYPE_LABEL = REVERSE_FACILITY_TYPES[2]  # "Hospital Privado" (classified)
GENERAL_HOSPITAL_LABEL = REVERSE_FACILITY_TYPES[900]  # "Hospital General" (classified)
NON_CLASSIFIED_TYPE_LABEL = REVERSE_FACILITY_TYPES[3]  # "Otro" (not classified)


class TestFacilityViewSet(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.superuser = self.create_super_user()
        self.user = self.create_user()
        self.geo_organization = self.create_organization(org_type="govt")
        self.facility = self.create_facility(
            user=self.superuser,
            name="Test Facility",
            facility_type=2,
            pincode=123456,
        )
        self.client.force_authenticate(user=self.superuser)
        self.base_url = reverse("facility-list")

    def _get_detail_url(self, facility_id):
        return reverse(
            "facility-detail",
            kwargs={"external_id": facility_id},
        )

    def _get_facility_data(self, **overrides):
        data = {
            "name": "New Facility",
            "description": "Test desc",
            "facility_type": HOSPITAL_TYPE_LABEL,
            "classification": REVERSE_FACILITY_CLASSIFICATIONS[1],
            "address": "Test Address",
            "pincode": 123456,
            "phone_number": "+911234567890",
            "is_public": True,
            "geo_organization": str(self.geo_organization.external_id),
            "features": [],
        }
        data.update(overrides)
        return data

    def test_create_facility(self):
        data = self._get_facility_data()
        response = self.client.post(self.base_url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["name"], "New Facility")
        self.assertEqual(
            response.data["classification"], REVERSE_FACILITY_CLASSIFICATIONS[1]
        )

    def test_create_classified_facility_without_classification(self):
        data = self._get_facility_data(classification=None)
        response = self.client.post(self.base_url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_non_classified_facility_with_classification(self):
        data = self._get_facility_data(
            name="Non Classified Facility",
            facility_type=NON_CLASSIFIED_TYPE_LABEL,
            classification=REVERSE_FACILITY_CLASSIFICATIONS[2],
        )
        response = self.client.post(self.base_url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["classification"])
        self.assertIsNone(
            Facility.objects.get(external_id=response.data["id"]).classification
        )

    def test_create_classified_facility_with_empty_classification(self):
        data = self._get_facility_data(classification="")
        response = self.client.post(self.base_url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("required", str(response.data))

    def test_create_non_classified_facility_with_empty_classification(self):
        data = self._get_facility_data(
            name="Empty Classification Facility",
            facility_type=NON_CLASSIFIED_TYPE_LABEL,
            classification="",
        )
        response = self.client.post(self.base_url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["classification"])
        self.assertIsNone(
            Facility.objects.get(external_id=response.data["id"]).classification
        )

    def test_create_facility_invalid_classification_label(self):
        data = self._get_facility_data(classification="Tipo V")
        response = self.client.post(self.base_url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Invalid facility classification", str(response.data))

    def test_update_classified_facility_to_non_classified_clears_classification(self):
        response = self.client.post(
            self.base_url, self._get_facility_data(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        facility_id = response.data["id"]
        url = self._get_detail_url(facility_id)
        self.assertEqual(
            Facility.objects.get(external_id=facility_id).classification, 1
        )
        data = self._get_facility_data(facility_type=NON_CLASSIFIED_TYPE_LABEL)
        del data["classification"]
        response = self.client.put(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["classification"])
        self.assertIsNone(Facility.objects.get(external_id=facility_id).classification)

    def test_update_non_classified_facility_to_classified_requires_classification(self):
        response = self.client.post(
            self.base_url,
            self._get_facility_data(
                name="Non Classified Facility",
                facility_type=NON_CLASSIFIED_TYPE_LABEL,
                classification=None,
            ),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        facility_id = response.data["id"]
        url = self._get_detail_url(facility_id)

        data = self._get_facility_data(
            facility_type=GENERAL_HOSPITAL_LABEL, classification=None
        )
        response = self.client.put(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("required", str(response.data))

        data = self._get_facility_data(
            facility_type=GENERAL_HOSPITAL_LABEL,
            classification=REVERSE_FACILITY_CLASSIFICATIONS[3],
        )
        response = self.client.put(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["classification"], REVERSE_FACILITY_CLASSIFICATIONS[3]
        )
        self.assertEqual(
            Facility.objects.get(external_id=facility_id).classification, 3
        )

    def test_retrieve_facility_returns_classification_label(self):
        self.facility.facility_type = 2  # "Hospital Privado" (classified)
        self.facility.classification = 3  # "Tipo III"
        self.facility.save()
        url = self._get_detail_url(self.facility.external_id)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["classification"], REVERSE_FACILITY_CLASSIFICATIONS[3]
        )

    def test_create_facility_duplicate_name(self):
        data = self._get_facility_data(name="Test Facility")
        response = self.client.post(self.base_url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_list_facilities(self):
        response = self.client.get(self.base_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(len(response.data["results"]), 1)

    def test_retrieve_facility(self):
        self.facility.facility_type = 3  # "Otro" (non-classified)
        self.facility.classification = None
        self.facility.save()
        url = self._get_detail_url(self.facility.external_id)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], str(self.facility.external_id))
        self.assertIsNone(response.data["classification"])

    def test_update_facility(self):
        url = self._get_detail_url(self.facility.external_id)
        data = self._get_facility_data(name="Updated Facility")
        response = self.client.put(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["name"], "Updated Facility")

    def test_delete_facility_as_superuser(self):
        facility = self.create_facility(
            user=self.superuser, name="To Delete", facility_type=2
        )
        url = self._get_detail_url(facility.external_id)
        response = self.client.delete(url)
        self.assertIn(response.status_code, [204, 200])

    def test_delete_facility_as_non_superuser(self):
        self.client.force_authenticate(user=self.user)
        url = self._get_detail_url(self.facility.external_id)
        response = self.client.delete(url)
        self.assertIn(response.status_code, [403, 404])

    def test_create_facility_without_permission(self):
        self.client.force_authenticate(user=self.user)
        data = self._get_facility_data(name="Unauth Facility")
        response = self.client.post(self.base_url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_filter_by_name(self):
        response = self.client.get(self.base_url, {"name": "Test"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        for r in response.data["results"]:
            self.assertIn("Test", r["name"])

    def test_filter_by_phone_number(self):
        facility = self.create_facility(
            user=self.superuser, phone_number="+919876543210"
        )
        response = self.client.get(self.base_url, {"phone_number": "+919876543210"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(
            any(r["id"] == str(facility.external_id) for r in response.data["results"])
        )

    def test_delete_cover_image_when_none(self):
        url = reverse("facility-cover-image", args=[self.facility.external_id])
        response = self.client.delete(url)
        self.assertEqual(response.status_code, 404)
        self.assertIn("No cover image to delete", str(response.data))

    @mock.patch.dict(
        "os.environ", {"CORE_EXTENSIONS_FACILITY_WRITE": test_facility_extensions}
    )
    def test_facility_extensions(self):
        data = self._get_facility_data()
        data["extensions"] = {"core": {"alternate_id": "ALT123"}}
        response = self.client.post(self.base_url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["name"], "New Facility")
        self.assertEqual(response.data["extensions"]["core"]["alternate_id"], "ALT123")


class TestAllFacilityViewSet(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.superuser = self.create_super_user()
        self.facility = self.create_facility(
            user=self.superuser, name="Public Facility", is_public=True
        )
        self.private_facility = self.create_facility(
            user=self.superuser, name="Private Facility", is_public=False
        )
        self.base_url = reverse("getallfacilities-list")

    def test_list_public_facilities_unauthenticated(self):
        response = self.client.get(self.base_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [r["id"] for r in response.data["results"]]
        self.assertIn(str(self.facility.external_id), ids)
        self.assertNotIn(str(self.private_facility.external_id), ids)

    def test_search_public_facilities(self):
        response = self.client.get(self.base_url, {"search": "Public"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        for r in response.data["results"]:
            self.assertIn("Public", r["name"])
