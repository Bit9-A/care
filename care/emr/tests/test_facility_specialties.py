import uuid

from django.urls import reverse
from rest_framework import status

from care.facility.models import Facility, Specialty
from care.facility.models.facility import REVERSE_FACILITY_TYPES
from care.utils.tests.base import CareAPITestBase

NON_CLASSIFIED_TYPE_LABEL = REVERSE_FACILITY_TYPES[3]  # "Otro"


class TestSpecialtyViewSet(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.superuser = self.create_super_user()
        self.user = self.create_user()
        self.geo_organization = self.create_organization(org_type="govt")
        self.specialty_url = reverse("specialty-list")
        self.facility_url = reverse("facility-list")
        self.client.force_authenticate(user=self.superuser)

    def create_specialty(self, name, **kwargs):
        return Specialty.objects.create(name=name, **kwargs)

    def specialty_detail_url(self, specialty_id):
        return reverse("specialty-detail", kwargs={"external_id": specialty_id})

    def facility_detail_url(self, facility_id):
        return reverse("facility-detail", kwargs={"external_id": facility_id})

    def facility_data(self, **overrides):
        data = {
            "name": "Specialty Facility",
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

    def create_facility_with_specialties(self, specialties, **overrides):
        return self.client.post(
            self.facility_url,
            self.facility_data(
                specialties=[str(specialty.external_id) for specialty in specialties],
                **overrides,
            ),
            format="json",
        )

    # Specialty catalog API

    def test_create_specialty(self):
        response = self.client.post(
            self.specialty_url, {"name": "Cardiología Pediátrica Test"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["name"], "Cardiología Pediátrica Test")
        self.assertTrue(response.data["is_active"])
        self.assertTrue(
            Specialty.objects.filter(name="Cardiología Pediátrica Test").exists()
        )

    def test_create_specialty_is_idempotent_on_name(self):
        first = self.client.post(
            self.specialty_url, {"name": "Cardiología Pediátrica Test"}, format="json"
        )
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)

        # Surrounding whitespace and different casing must resolve to the row.
        second = self.client.post(
            self.specialty_url,
            {"name": "  cardiología pediátrica test  "},
            format="json",
        )
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(second.data["id"], first.data["id"])
        self.assertEqual(
            Specialty.objects.filter(
                name__iexact="Cardiología Pediátrica Test"
            ).count(),
            1,
        )

    def test_create_specialty_reactivates_retired_row(self):
        existing = self.create_specialty(
            "Cardiología Pediátrica Test", is_active=False, description="Retired"
        )

        response = self.client.post(
            self.specialty_url, {"name": "cardiología pediátrica test"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], str(existing.external_id))
        self.assertTrue(response.data["is_active"])
        existing.refresh_from_db()
        self.assertTrue(existing.is_active)
        self.assertEqual(
            Specialty.objects.filter(
                name__iexact="Cardiología Pediátrica Test"
            ).count(),
            1,
        )

    def test_create_specialty_after_soft_delete_creates_new_row(self):
        existing = self.create_specialty("Cardiología Pediátrica Test")
        existing.delete()
        self.assertFalse(Specialty.objects.filter(id=existing.id).exists())

        response = self.client.post(
            self.specialty_url, {"name": "Cardiología Pediátrica Test"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertNotEqual(response.data["id"], str(existing.external_id))
        self.assertEqual(
            Specialty.objects.filter(
                name__iexact="Cardiología Pediátrica Test"
            ).count(),
            1,
        )

    def test_create_specialty_name_too_long(self):
        response = self.client.post(
            self.specialty_url, {"name": "a" * 300}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_specialty_without_permission(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            self.specialty_url, {"name": "Sin Permiso Test"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Specialty.objects.filter(name="Sin Permiso Test").exists())

    def test_update_specialty_requires_superuser(self):
        specialty = self.create_specialty("Cardiología Pediátrica Test")
        url = self.specialty_detail_url(specialty.external_id)
        self.client.force_authenticate(user=self.user)

        patch_response = self.client.patch(url, {"is_active": False}, format="json")
        self.assertEqual(patch_response.status_code, status.HTTP_403_FORBIDDEN)

        put_response = self.client.put(url, {"name": "Renamed"}, format="json")
        self.assertEqual(put_response.status_code, status.HTTP_403_FORBIDDEN)

        specialty.refresh_from_db()
        self.assertEqual(specialty.name, "Cardiología Pediátrica Test")
        self.assertTrue(specialty.is_active)

    def test_patch_specialty_updates_only_supplied_fields(self):
        specialty = self.create_specialty(
            "Cardiología Pediátrica Test", description="Original", sort_order=7
        )
        url = self.specialty_detail_url(specialty.external_id)

        response = self.client.patch(url, {"is_active": False}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["is_active"])
        self.assertEqual(response.data["name"], "Cardiología Pediátrica Test")
        self.assertEqual(response.data["description"], "Original")
        self.assertEqual(response.data["sort_order"], 7)

        response = self.client.patch(url, {"description": "Updated"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["description"], "Updated")
        self.assertEqual(response.data["name"], "Cardiología Pediátrica Test")
        self.assertEqual(response.data["sort_order"], 7)
        self.assertFalse(response.data["is_active"])

    # Facility <-> Specialty link

    def test_create_facility_with_specialties(self):
        specialty = self.create_specialty("Cardiología Pediátrica Test")
        response = self.create_facility_with_specialties([specialty])
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        facility = Facility.objects.get(external_id=response.data["id"])
        self.assertEqual(
            list(facility.specialties.values_list("id", flat=True)), [specialty.id]
        )

        detail = self.client.get(self.facility_detail_url(response.data["id"]))
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        self.assertEqual(
            detail.data["specialties"],
            [
                {
                    "id": str(specialty.external_id),
                    "name": specialty.name,
                    "description": "",
                    "is_active": True,
                    "sort_order": 0,
                }
            ],
        )

    def test_create_facility_without_specialties(self):
        response = self.client.post(
            self.facility_url, self.facility_data(), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["specialties"], [])

    def test_list_facilities_includes_specialties(self):
        specialty = self.create_specialty("Cardiología Pediátrica Test")
        created = self.create_facility_with_specialties([specialty])
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        response = self.client.get(self.facility_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        facility_item = next(
            item
            for item in response.data["results"]
            if item["id"] == created.data["id"]
        )
        self.assertEqual(
            [specialty_item["id"] for specialty_item in facility_item["specialties"]],
            [str(specialty.external_id)],
        )

    def test_create_facility_with_unknown_specialty(self):
        response = self.client.post(
            self.facility_url,
            self.facility_data(specialties=[str(uuid.uuid4())]),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("unknown or inactive", str(response.data))

    def test_update_facility_replaces_specialties(self):
        first = self.create_specialty("Cardiología Pediátrica Test")
        second = self.create_specialty("Neumología Test")

        created = self.create_facility_with_specialties([first])
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        response = self.client.put(
            self.facility_detail_url(created.data["id"]),
            self.facility_data(specialties=[str(second.external_id)]),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["id"] for item in response.data["specialties"]],
            [str(second.external_id)],
        )

        facility = Facility.objects.get(external_id=created.data["id"])
        self.assertEqual(
            list(facility.specialties.values_list("id", flat=True)), [second.id]
        )

    def test_update_facility_without_specialties_keeps_existing(self):
        specialty = self.create_specialty("Cardiología Pediátrica Test")

        created = self.create_facility_with_specialties([specialty])
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        # The payload omits `specialties`, so the existing set must survive.
        response = self.client.patch(
            self.facility_detail_url(created.data["id"]),
            self.facility_data(description="Updated desc"),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["id"] for item in response.data["specialties"]],
            [str(specialty.external_id)],
        )

        facility = Facility.objects.get(external_id=created.data["id"])
        self.assertEqual(
            list(facility.specialties.values_list("id", flat=True)), [specialty.id]
        )

    def test_update_facility_with_empty_specialties_clears_set(self):
        specialty = self.create_specialty("Cardiología Pediátrica Test")

        created = self.create_facility_with_specialties([specialty])
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        response = self.client.put(
            self.facility_detail_url(created.data["id"]),
            self.facility_data(specialties=[]),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["specialties"], [])

        facility = Facility.objects.get(external_id=created.data["id"])
        self.assertEqual(facility.specialties.count(), 0)

    def test_update_facility_keeps_linked_retired_specialty(self):
        specialty = self.create_specialty("Cardiología Pediátrica Test")

        created = self.create_facility_with_specialties([specialty])
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        specialty.is_active = False
        specialty.save(update_fields=["is_active", "modified_date"])

        # The facility still links it, so a round-trip must not fail.
        response = self.client.put(
            self.facility_detail_url(created.data["id"]),
            self.facility_data(
                description="Updated desc",
                specialties=[str(specialty.external_id)],
            ),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [item["id"] for item in response.data["specialties"]],
            [str(specialty.external_id)],
        )

    def test_create_facility_rejects_retired_specialty(self):
        specialty = self.create_specialty(
            "Cardiología Pediátrica Test", is_active=False
        )

        response = self.create_facility_with_specialties(
            [specialty], name="Retired Specialty Facility"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("unknown or inactive", str(response.data))
