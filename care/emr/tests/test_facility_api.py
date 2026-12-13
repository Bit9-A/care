import json
from datetime import datetime, time
from unittest import mock

from django.urls import reverse
from django.utils import timezone
from rest_framework import status

from care.facility.models import FacilityWorkingHours, Specialty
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
            pincode=3101,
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
            "pincode": 3101,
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

    def test_filter_by_classification_and_features(self):
        self.facility.classification = 1
        self.facility.features = [3]
        self.facility.save()
        facility = self.create_facility(
            user=self.superuser,
            name="Filtered Facility",
            facility_type=900,
            classification=4,
            features=[3, 5],
        )
        response = self.client.get(
            self.base_url, {"classification": "4", "features": "3,5"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], str(facility.external_id))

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

    def _hide_fixture_facility(self):
        """Keep the setUp facility out of filter assertions (it has random data)."""
        self.facility.is_public = False
        self.facility.save(update_fields=["is_public"])

    def _public_facility(self, name, **kwargs):
        return self.create_facility(
            user=self.superuser, name=name, is_public=True, **kwargs
        )

    def _result_ids(self, response):
        return [r["id"] for r in response.data["results"]]

    def test_filter_by_classification(self):
        self._hide_fixture_facility()
        type_one = self._public_facility("Type One", classification=1)
        type_three = self._public_facility("Type Three", classification=3)

        response = self.client.get(self.base_url, {"classification": "3"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._result_ids(response), [str(type_three.external_id)])
        self.assertEqual(response.data["count"], 1)

        response = self.client.get(self.base_url, {"classification": "1,3"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._result_ids(response)
        self.assertIn(str(type_one.external_id), ids)
        self.assertIn(str(type_three.external_id), ids)
        self.assertEqual(response.data["count"], 2)

    def test_filter_by_features_requires_all(self):
        self._hide_fixture_facility()
        both = self._public_facility("CT and Maternity", features=[1, 2])
        only_ct = self._public_facility("CT only", features=[1])

        response = self.client.get(self.base_url, {"features": "1,2"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._result_ids(response), [str(both.external_id)])
        self.assertEqual(response.data["count"], 1)

        response = self.client.get(self.base_url, {"features": "1"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._result_ids(response)
        self.assertIn(str(both.external_id), ids)
        self.assertIn(str(only_ct.external_id), ids)

    def test_filter_by_specialties_is_or(self):
        cardiology = Specialty.objects.create(name="Cardiology")
        dermatology = Specialty.objects.create(name="Dermatology")
        self.facility.specialties.set([cardiology, dermatology])
        cardio_facility = self._public_facility("Cardio Facility")
        cardio_facility.specialties.add(cardiology)
        derma_facility = self._public_facility("Derma Facility")
        derma_facility.specialties.add(dermatology)
        other_facility = self._public_facility("Other Facility")

        response = self.client.get(
            self.base_url,
            {"specialties": f"{cardiology.external_id},{dermatology.external_id}"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # self.facility matches both specialties but must be counted once.
        self.assertEqual(response.data["count"], 3)
        ids = self._result_ids(response)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn(str(self.facility.external_id), ids)
        self.assertIn(str(cardio_facility.external_id), ids)
        self.assertIn(str(derma_facility.external_id), ids)
        self.assertNotIn(str(other_facility.external_id), ids)

        response = self.client.get(
            self.base_url, {"specialties": str(dermatology.external_id)}
        )
        self.assertEqual(
            sorted(self._result_ids(response)),
            sorted([str(self.facility.external_id), str(derma_facility.external_id)]),
        )

    def test_filter_has_specialties(self):
        self._hide_fixture_facility()
        cardiology = Specialty.objects.create(name="Cardiology")
        with_specialty = self._public_facility("Has Specialty")
        with_specialty.specialties.add(cardiology)
        without_specialty = self._public_facility("No Specialty")

        response = self.client.get(self.base_url, {"has_specialties": "true"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._result_ids(response), [str(with_specialty.external_id)])
        self.assertEqual(response.data["count"], 1)
        self.assertNotIn(str(without_specialty.external_id), self._result_ids(response))

    def test_filter_has_specialties_ignores_inactive(self):
        self._hide_fixture_facility()
        inactive = Specialty.objects.create(name="Retired Dept", is_active=False)
        facility = self._public_facility("Only Inactive Specialty")
        facility.specialties.add(inactive)

        response = self.client.get(self.base_url, {"has_specialties": "true"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(str(facility.external_id), self._result_ids(response))
        self.assertEqual(response.data["count"], 0)

    def test_filter_has_specialties_ignores_soft_deleted(self):
        self._hide_fixture_facility()
        specialty = Specialty.objects.create(name="Deleted Dept")
        facility = self._public_facility("Only Deleted Specialty")
        facility.specialties.add(specialty)
        specialty.delete()

        response = self.client.get(self.base_url, {"has_specialties": "true"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(str(facility.external_id), self._result_ids(response))
        self.assertEqual(response.data["count"], 0)

    def test_filter_has_specialties_active_mixed_still_matches(self):
        # A facility carrying an active specialty alongside inactive and
        # soft-deleted rows must still match on the active one.
        self._hide_fixture_facility()
        active = Specialty.objects.create(name="Active Dept")
        inactive = Specialty.objects.create(name="Inactive Dept", is_active=False)
        retired = Specialty.objects.create(name="Retired Dept")
        facility = self._public_facility("Mixed Specialties")
        facility.specialties.add(active, inactive, retired)
        retired.delete()

        response = self.client.get(self.base_url, {"has_specialties": "true"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._result_ids(response), [str(facility.external_id)])

    def test_filter_has_specialties_false_is_noop(self):
        response = self.client.get(self.base_url, {"has_specialties": "false"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(str(self.facility.external_id), self._result_ids(response))

    def test_filter_has_specialties_absent_is_noop(self):
        cardiology = Specialty.objects.create(name="Cardiology Absent")
        with_specialty = self._public_facility("Has Specialty Absent")
        with_specialty.specialties.add(cardiology)

        response = self.client.get(self.base_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._result_ids(response)
        self.assertIn(str(self.facility.external_id), ids)
        self.assertIn(str(with_specialty.external_id), ids)

    def test_filter_has_specialties_invalid_is_noop(self):
        # A garbage boolean fails the BooleanFilter form and is cleaned to
        # ``None``, so the filter is treated as absent (no 400, no filtering):
        # verified empirically, and identical to ``open_now`` below.
        response = self.client.get(self.base_url, {"has_specialties": "abc"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(str(self.facility.external_id), self._result_ids(response))

    def test_filter_open_now_invalid_is_noop(self):
        # Sibling contract this mirrors: ``open_now`` with a garbage value is a
        # 200 no-op, not a 400.
        response = self.client.get(self.base_url, {"open_now": "abc"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(str(self.facility.external_id), self._result_ids(response))

    def test_filter_open_now(self):
        today = timezone.localtime().weekday()
        open_facility = self._public_facility("Open 24h")
        FacilityWorkingHours.objects.create(
            facility=open_facility, day_of_week=today, is_24_hours=True
        )
        closed_facility = self._public_facility("Closed Today")
        FacilityWorkingHours.objects.create(
            facility=closed_facility, day_of_week=today, is_closed=True
        )

        response = self.client.get(self.base_url, {"open_now": "true"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._result_ids(response)
        self.assertIn(str(open_facility.external_id), ids)
        self.assertNotIn(str(closed_facility.external_id), ids)
        # No working-hours rows at all -> excluded.
        self.assertNotIn(str(self.facility.external_id), ids)

    @mock.patch("care.emr.api.viewsets.facility.timezone.localtime")
    def test_filter_open_now_compares_current_time(self, mock_localtime):
        # 2026-12-01 is a Tuesday (ISO weekday 1).
        mock_localtime.return_value = datetime(2026, 12, 1, 10, 0)
        self._hide_fixture_facility()
        within = self._public_facility("Within Hours")
        FacilityWorkingHours.objects.create(
            facility=within,
            day_of_week=1,
            open_time=time(9, 0),
            close_time=time(11, 0),
        )
        later = self._public_facility("Opens Later")
        FacilityWorkingHours.objects.create(
            facility=later,
            day_of_week=1,
            open_time=time(11, 0),
            close_time=time(13, 0),
        )
        other_day = self._public_facility("Other Day")
        FacilityWorkingHours.objects.create(
            facility=other_day,
            day_of_week=2,
            open_time=time(9, 0),
            close_time=time(11, 0),
        )

        response = self.client.get(self.base_url, {"open_now": "true"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._result_ids(response), [str(within.external_id)])

    def test_filter_open_now_false_is_noop(self):
        response = self.client.get(self.base_url, {"open_now": "false"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._result_ids(response)
        self.assertIn(str(self.facility.external_id), ids)

    def test_filter_open_days(self):
        self._hide_fixture_facility()
        monday = self._public_facility("Monday Facility")
        FacilityWorkingHours.objects.create(
            facility=monday, day_of_week=0, open_time=time(9, 0), close_time=time(13, 0)
        )
        tuesday = self._public_facility("Tuesday Facility")
        FacilityWorkingHours.objects.create(
            facility=tuesday,
            day_of_week=1,
            open_time=time(9, 0),
            close_time=time(13, 0),
        )
        closed_monday = self._public_facility("Closed Monday")
        FacilityWorkingHours.objects.create(
            facility=closed_monday, day_of_week=0, is_closed=True
        )

        response = self.client.get(self.base_url, {"open_days": "0"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(self._result_ids(response), [str(monday.external_id)])

        response = self.client.get(self.base_url, {"open_days": "0,1"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 2)
        ids = self._result_ids(response)
        self.assertIn(str(monday.external_id), ids)
        self.assertIn(str(tuesday.external_id), ids)
        self.assertNotIn(str(closed_monday.external_id), ids)

    def test_filter_combined_keeps_count_correct(self):
        self._hide_fixture_facility()
        matching = self._public_facility("Matching", facility_type=900, features=[1, 2])
        FacilityWorkingHours.objects.create(
            facility=matching,
            day_of_week=2,
            open_time=time(8, 0),
            close_time=time(12, 0),
        )
        wrong_type = self._public_facility(
            "Wrong Type", facility_type=3, features=[1, 2]
        )
        FacilityWorkingHours.objects.create(
            facility=wrong_type,
            day_of_week=2,
            open_time=time(8, 0),
            close_time=time(12, 0),
        )
        missing_feature = self._public_facility(
            "Missing Feature", facility_type=900, features=[1]
        )
        FacilityWorkingHours.objects.create(
            facility=missing_feature,
            day_of_week=2,
            open_time=time(8, 0),
            close_time=time(12, 0),
        )
        wrong_day = self._public_facility(
            "Wrong Day", facility_type=900, features=[1, 2]
        )
        FacilityWorkingHours.objects.create(
            facility=wrong_day,
            day_of_week=4,
            open_time=time(8, 0),
            close_time=time(12, 0),
        )

        response = self.client.get(
            self.base_url,
            {"facility_type": "900", "features": "1,2", "open_days": "2"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(self._result_ids(response), [str(matching.external_id)])

    def test_malformed_filters_are_ignored(self):
        response = self.client.get(
            self.base_url,
            {
                "classification": "abc",
                "features": "1,x",
                "specialties": "not-a-uuid",
                "open_days": "monday",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._result_ids(response)
        self.assertIn(str(self.facility.external_id), ids)
        self.assertNotIn(str(self.private_facility.external_id), ids)

    def test_filter_by_asics_unions_public_subtrees(self):
        # Same ``FacilityFilters`` reaches the unauthenticated endpoint, so the
        # union has to hold there too. ``getallfacilities`` narrows to
        # ``is_public=True`` in ``get_queryset`` before the filterset runs, so
        # a private facility inside a selected ASIC stays invisible: ``asics``
        # can only shrink the public set, never widen it.
        self._hide_fixture_facility()
        asic_a = self.create_organization(org_type="govt")
        asic_b = self.create_organization(org_type="govt")
        child_of_a = self.create_organization(org_type="govt", parent=asic_a)
        outside = self.create_organization(org_type="govt")

        a_one = self._public_facility("ASIC A One", geo_organization=asic_a)
        a_subtree = self._public_facility("ASIC A Subtree", geo_organization=child_of_a)
        b_one = self._public_facility("ASIC B One", geo_organization=asic_b)
        elsewhere = self._public_facility("Elsewhere", geo_organization=outside)
        private_in_a = self.create_facility(
            user=self.superuser,
            name="Private In A",
            is_public=False,
            geo_organization=asic_a,
        )

        response = self.client.get(
            self.base_url,
            {"asics": f"{asic_a.external_id},{asic_b.external_id}"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._result_ids(response)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(
            sorted(ids),
            sorted(
                [
                    str(a_one.external_id),
                    str(a_subtree.external_id),
                    str(b_one.external_id),
                ]
            ),
        )
        self.assertEqual(response.data["count"], 3)
        self.assertNotIn(str(private_in_a.external_id), ids)
        self.assertNotIn(str(elsewhere.external_id), ids)

    def test_malformed_asic_is_404_unauthenticated(self):
        # ``asics`` follows the scope-filter contract even anonymously: a
        # malformed token is a 404, never a 500 and never a silent ignore.
        response = self.client.get(self.base_url, {"asics": "not-a-uuid"})
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_too_many_asics_is_400_unauthenticated(self):
        token = str(self.create_organization(org_type="govt").external_id)
        response = self.client.get(self.base_url, {"asics": ",".join([token] * 101)})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class TestFacilityAsicFilter(CareAPITestBase):
    """``?asics=`` multi-select scope over the ``facility`` list endpoint.

    Hierarchy built with the inherited helpers only: ``Organization.save()``
    populates ``parent_cache`` and ``Facility.sync_cache()`` runs on every
    save, so no manual cache calls are needed. Assertions are on ids, never
    on organization names.
    """

    def setUp(self):
        super().setUp()
        self.superuser = self.create_super_user()
        self.client.force_authenticate(user=self.superuser)
        self.base_url = reverse("facility-list")
        self.options_url = reverse("facility-filter-options")

        self.country = self.create_organization(org_type="govt")
        self.state = self.create_organization(org_type="govt", parent=self.country)
        self.asic_a = self.create_organization(org_type="govt", parent=self.state)
        self.asic_b = self.create_organization(org_type="govt", parent=self.state)
        self.asic_a_child = self.create_organization(
            org_type="govt", parent=self.asic_a
        )
        self.outside = self.create_organization(org_type="govt")

        # Two facilities under ASIC A, three under ASIC B, one under a
        # grandchild organization of A, and one outside the state subtree.
        # Filter values are explicit everywhere: baker would otherwise random
        # facility_type/classification/features and break the options test.
        self.facility_a1 = self._facility(
            "A One", self.asic_a, facility_type=900, classification=2, features=[1]
        )
        self.facility_a2 = self._facility(
            "A Two", self.asic_a, facility_type=900, classification=2, features=[3]
        )
        self.facility_b1 = self._facility(
            "B One", self.asic_b, facility_type=920, classification=1, features=[2]
        )
        self.facility_b2 = self._facility(
            "B Two", self.asic_b, facility_type=920, classification=1, features=[2]
        )
        self.facility_b3 = self._facility(
            "B Three", self.asic_b, facility_type=920, classification=1, features=[2]
        )
        self.facility_child = self._facility(
            "A Subtree",
            self.asic_a_child,
            facility_type=910,
            classification=4,
            features=[4],
        )
        self.facility_outside = self._facility(
            "Outside", self.outside, facility_type=3, classification=3, features=[5]
        )

    def _facility(self, name, organization, **kwargs):
        return self.create_facility(
            user=self.superuser,
            name=name,
            geo_organization=organization,
            is_public=True,
            **kwargs,
        )

    def _result_ids(self, response):
        return [r["id"] for r in response.data["results"]]

    def test_filter_by_single_asic(self):
        response = self.client.get(
            self.base_url, {"asics": str(self.asic_b.external_id)}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            sorted(self._result_ids(response)),
            sorted(
                [
                    str(self.facility_b1.external_id),
                    str(self.facility_b2.external_id),
                    str(self.facility_b3.external_id),
                ]
            ),
        )
        self.assertEqual(response.data["count"], 3)

    def test_filter_by_multiple_asics_is_union(self):
        response = self.client.get(
            self.base_url,
            {"asics": f"{self.asic_a.external_id},{self.asic_b.external_id}"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = self._result_ids(response)
        # Union arithmetic: 3 (A + its subtree) + 3 (B), no duplicated rows.
        self.assertEqual(response.data["count"], 6)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(
            sorted(ids),
            sorted(
                [
                    str(self.facility_a1.external_id),
                    str(self.facility_a2.external_id),
                    str(self.facility_child.external_id),
                    str(self.facility_b1.external_id),
                    str(self.facility_b2.external_id),
                    str(self.facility_b3.external_id),
                ]
            ),
        )
        self.assertNotIn(str(self.facility_outside.external_id), ids)

    def test_asic_filter_includes_subtree(self):
        response = self.client.get(
            self.base_url, {"asics": str(self.asic_a.external_id)}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # The grandchild organization's facility matches its ancestor ASIC.
        self.assertIn(str(self.facility_child.external_id), self._result_ids(response))
        self.assertEqual(response.data["count"], 3)

    def test_asic_and_organization_combine(self):
        # Asserted as the NARROWING case on purpose: the state is an ancestor
        # of both ASICs, so the union the widened scope allows is exactly the
        # 6 facilities ``organization=state`` already returns. Asserting the
        # union would pass with ``asics`` reduced to a no-op; asserting that a
        # single ASIC drops the sibling's facilities does not.
        response = self.client.get(
            self.base_url,
            {
                "organization": str(self.state.external_id),
                "asics": str(self.asic_a.external_id),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 3)
        self.assertEqual(
            sorted(self._result_ids(response)),
            sorted(
                [
                    str(self.facility_a1.external_id),
                    str(self.facility_a2.external_id),
                    str(self.facility_child.external_id),
                ]
            ),
        )

        # The union case is still worth pinning: the scope may widen to the
        # state, but ``asics`` must not leak the outside subtree into it.
        response = self.client.get(
            self.base_url,
            {
                "organization": str(self.state.external_id),
                "asics": f"{self.asic_a.external_id},{self.asic_b.external_id}",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 6)
        self.assertEqual(
            sorted(self._result_ids(response)),
            sorted(
                [
                    str(self.facility_a1.external_id),
                    str(self.facility_a2.external_id),
                    str(self.facility_child.external_id),
                    str(self.facility_b1.external_id),
                    str(self.facility_b2.external_id),
                    str(self.facility_b3.external_id),
                ]
            ),
        )

    def test_asic_siblings_under_wrong_organization_is_empty(self):
        # The design trap: a facility of B carries B (and the state) in its
        # cache, never sibling A, so scoping to A and selecting B is an empty
        # AND. This pins the frontend rule of deriving the organization to
        # the ASIC parent instead of the route org.
        response = self.client.get(
            self.base_url,
            {
                "organization": str(self.asic_a.external_id),
                "asics": str(self.asic_b.external_id),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(self._result_ids(response), [])

    def test_empty_asics_is_noop(self):
        response = self.client.get(self.base_url, {"asics": ""})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 7)
        self.assertEqual(
            sorted(self._result_ids(response)),
            sorted(
                str(facility.external_id)
                for facility in [
                    self.facility_a1,
                    self.facility_a2,
                    self.facility_b1,
                    self.facility_b2,
                    self.facility_b3,
                    self.facility_child,
                    self.facility_outside,
                ]
            ),
        )

    def test_unknown_asic_returns_404(self):
        response = self.client.get(
            self.base_url, {"asics": "3f8b7c1e-0000-4000-8000-000000000000"}
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_malformed_asic_returns_404(self):
        response = self.client.get(self.base_url, {"asics": "not-a-uuid"})
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        # A good token next to a malformed one must not silently drop the
        # bad one and widen the scope.
        response = self.client.get(
            self.base_url,
            {"asics": f"{self.asic_a.external_id},not-a-uuid"},
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_too_many_asics_returns_400(self):
        # The cap counts supplied tokens BEFORE dedup, so repeating one valid
        # id cannot smuggle an oversized request past it.
        oversized = ",".join([str(self.asic_a.external_id)] * 101)
        response = self.client.get(self.base_url, {"asics": oversized})
        # The documented limit is 100 tokens; over it is a handled 400 client
        # error, never a 500 and not a 404. The body is CARE's rendered error
        # payload, which mentions the cap it just enforced.
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("at most 100", str(response.data))

    def test_asics_token_limit_boundary_is_inclusive(self):
        exact = ",".join([str(self.asic_a.external_id)] * 100)
        response = self.client.get(self.base_url, {"asics": exact})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Dedup happens after the cap check, so this is still one subtree.
        self.assertEqual(response.data["count"], 3)

    def test_filter_options_honours_asics(self):
        scoped = self.client.get(
            self.options_url,
            {
                "organization": str(self.state.external_id),
                "asics": str(self.asic_b.external_id),
            },
        )
        self.assertEqual(scoped.status_code, status.HTTP_200_OK)
        self.assertEqual(scoped.data["facility_types"], [920])
        self.assertEqual(scoped.data["classifications"], [1])
        self.assertEqual(scoped.data["features"], [2])

        unscoped = self.client.get(
            self.options_url, {"organization": str(self.state.external_id)}
        )
        self.assertEqual(unscoped.status_code, status.HTTP_200_OK)
        self.assertEqual(unscoped.data["facility_types"], [900, 910, 920])
        self.assertEqual(unscoped.data["classifications"], [1, 2, 4])
        self.assertEqual(unscoped.data["features"], [1, 2, 3, 4])


class TestFacilityFilterOptions(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.superuser = self.create_super_user()
        self.client.force_authenticate(user=self.superuser)
        self.organization = self.create_organization(org_type="govt")
        self.other_organization = self.create_organization(org_type="govt")
        self.url = reverse("facility-filter-options")

    def _facility(self, name, organization=None, **kwargs):
        return self.create_facility(
            user=self.superuser,
            name=name,
            geo_organization=organization or self.organization,
            **kwargs,
        )

    def test_returns_only_values_present_in_the_organization(self):
        # Seed data already owns "Cardiología"/"Dermatología" (see migration
        # 0492_seed_specialties), so the test rows need distinct names.
        cardiology = Specialty.objects.create(name="Filtro Cardiología")
        dermatology = Specialty.objects.create(name="Filtro Dermatología")
        hospital = self._facility(
            "Hospital", facility_type=900, classification=2, features=[1, 3]
        )
        hospital.specialties.add(cardiology)
        clinic = self._facility(
            "Clinic", facility_type=920, classification=1, features=[2]
        )
        clinic.specialties.add(cardiology)
        outsider = self._facility(
            "Outsider",
            organization=self.other_organization,
            facility_type=3,
            features=[4],
        )
        outsider.specialties.add(dermatology)

        response = self.client.get(
            self.url, {"organization": str(self.organization.external_id)}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["facility_types"], [900, 920])
        self.assertEqual(response.data["classifications"], [1, 2])
        self.assertEqual(response.data["features"], [1, 2, 3])
        self.assertEqual(
            response.data["specialties"],
            [{"id": str(cardiology.external_id), "name": "Filtro Cardiología"}],
        )

    def test_without_organization_describes_the_whole_scope(self):
        self._facility("In Org", facility_type=900, classification=1, features=[1])
        self._facility(
            "Other Org",
            organization=self.other_organization,
            facility_type=920,
            classification=2,
            features=[6],
        )

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["facility_types"], [900, 920])
        self.assertEqual(response.data["classifications"], [1, 2])
        self.assertEqual(response.data["features"], [1, 6])

    def test_other_query_params_are_ignored(self):
        self._facility("Hospital", facility_type=900, classification=2, features=[1, 3])
        self._facility("Otro", facility_type=3, features=[4])

        response = self.client.get(
            self.url,
            {
                "organization": str(self.organization.external_id),
                "facility_type": "3",
                "classification": "4",
                "features": "4",
                "specialties": "00000000-0000-0000-0000-000000000000",
                "name": "Hospital",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["facility_types"], [3, 900])
        self.assertEqual(response.data["classifications"], [2])
        self.assertEqual(response.data["features"], [1, 3, 4])

    def test_empty_scope_returns_empty_lists(self):
        empty_organization = self.create_organization(org_type="govt")

        response = self.client.get(
            self.url, {"organization": str(empty_organization.external_id)}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["facility_types"], [])
        self.assertEqual(response.data["classifications"], [])
        self.assertEqual(response.data["features"], [])
        self.assertEqual(response.data["specialties"], [])

    def test_unknown_organization_returns_404(self):
        response = self.client.get(
            self.url, {"organization": "3f8b7c1e-0000-4000-8000-000000000000"}
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_malformed_organization_returns_404(self):
        response = self.client.get(self.url, {"organization": "not-a-uuid"})

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_facilities_without_features_or_classification_do_not_pollute(self):
        self._facility("Bare", facility_type=3, features=None, classification=None)
        self._facility("Hospital", facility_type=900, classification=2, features=[1])

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["facility_types"], [3, 900])
        self.assertEqual(response.data["classifications"], [2])
        self.assertEqual(response.data["features"], [1])
        self.assertEqual(response.data["specialties"], [])


class TestAllFacilityFilterOptions(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.superuser = self.create_super_user()
        self.organization = self.create_organization(org_type="govt")
        self.other_organization = self.create_organization(org_type="govt")
        self.url = reverse("getallfacilities-filter-options")

    def _facility(self, name, organization=None, is_public=True, **kwargs):
        return self.create_facility(
            user=self.superuser,
            name=name,
            is_public=is_public,
            geo_organization=organization or self.organization,
            **kwargs,
        )

    def test_only_public_facilities_contribute(self):
        # Migration 0492_seed_specialties already owns the plain names.
        cardiology = Specialty.objects.create(name="Público Cardiología")
        dermatology = Specialty.objects.create(name="Privado Dermatología")
        public = self._facility(
            "Public Hospital", facility_type=900, classification=2, features=[1]
        )
        public.specialties.add(cardiology)
        private = self._facility(
            "Private Hospital",
            is_public=False,
            facility_type=920,
            classification=4,
            features=[6],
        )
        private.specialties.add(dermatology)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["facility_types"], [900])
        self.assertEqual(response.data["classifications"], [2])
        self.assertEqual(response.data["features"], [1])
        self.assertEqual(
            response.data["specialties"],
            [{"id": str(cardiology.external_id), "name": "Público Cardiología"}],
        )

    def test_organization_param_scopes_public_options(self):
        self._facility("Here", facility_type=900, classification=1, features=[1])
        self._facility(
            "Elsewhere",
            organization=self.other_organization,
            facility_type=920,
            classification=2,
            features=[6],
        )

        response = self.client.get(
            self.url, {"organization": str(self.other_organization.external_id)}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["facility_types"], [920])
        self.assertEqual(response.data["classifications"], [2])
        self.assertEqual(response.data["features"], [6])

    def test_asics_param_scopes_public_options(self):
        self._facility("Here", facility_type=900, classification=1, features=[1])
        self._facility(
            "Elsewhere",
            organization=self.other_organization,
            facility_type=920,
            classification=2,
            features=[6],
        )

        response = self.client.get(
            self.url, {"asics": str(self.other_organization.external_id)}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["facility_types"], [920])
        self.assertEqual(response.data["classifications"], [2])
        self.assertEqual(response.data["features"], [6])

    def test_too_many_asics_is_400_not_500(self):
        # ``filter_options`` calls the helper directly instead of going
        # through the filterset, so the cap has to be a handled 400 here too.
        token = str(self.organization.external_id)
        response = self.client.get(self.url, {"asics": ",".join([token] * 101)})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_empty_scope_returns_empty_lists(self):
        empty_organization = self.create_organization(org_type="govt")

        response = self.client.get(
            self.url, {"organization": str(empty_organization.external_id)}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["facility_types"], [])
        self.assertEqual(response.data["classifications"], [])
        self.assertEqual(response.data["features"], [])
        self.assertEqual(response.data["specialties"], [])

    def test_unknown_organization_returns_404(self):
        response = self.client.get(
            self.url, {"organization": "3f8b7c1e-0000-4000-8000-000000000000"}
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
