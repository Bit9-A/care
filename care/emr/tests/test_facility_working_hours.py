from datetime import datetime, time
from unittest import mock

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from pydantic import ValidationError as PydanticValidationError
from rest_framework import status

from care.emr.resources.facility.spec import FacilityCreateSpec
from care.facility.models import Facility, FacilityWorkingHours
from care.facility.models.facility import REVERSE_FACILITY_TYPES
from care.utils.tests.base import CareAPITestBase

NON_CLASSIFIED_TYPE_LABEL = REVERSE_FACILITY_TYPES[3]  # "Otro"


def open_day(day_of_week):
    return {
        "day_of_week": day_of_week,
        "is_closed": False,
        "is_24_hours": False,
        "open_time": "08:00",
        "close_time": "17:00",
    }


def split_day(day_of_week):
    # Split shift ("jornada partida"): 08:00-12:00 and 13:00-16:00.
    return {
        "day_of_week": day_of_week,
        "is_closed": False,
        "is_24_hours": False,
        "open_time": "08:00",
        "close_time": "12:00",
        "open_time_2": "13:00",
        "close_time_2": "16:00",
    }


def seven_open_days():
    return [open_day(day) for day in range(7)]


def seven_split_days():
    return [split_day(day) for day in range(7)]


# Claves que enviaba el cliente antes de existir la jornada partida.
LEGACY_HOURS_FIELDS = (
    "day_of_week",
    "is_closed",
    "is_24_hours",
    "open_time",
    "close_time",
)


def legacy_five_field_week():
    return [
        {key: day[key] for key in LEGACY_HOURS_FIELDS} for day in seven_split_days()
    ]


def mixed_week():
    # Monday-Thursday 08:00-17:00, Friday 24 hours, weekend closed.
    days = [open_day(day) for day in range(4)]
    days.append({"day_of_week": 4, "is_24_hours": True})
    days.append({"day_of_week": 5, "is_closed": True})
    days.append({"day_of_week": 6, "is_closed": True})
    return days


class FacilityPayloadMixin:
    def setUp(self):
        super().setUp()
        self.geo_organization = self.create_organization(org_type="govt")

    def facility_data(self, **overrides):
        data = {
            "name": "Working Hours Facility",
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

    def facility_detail_url(self, facility_id):
        return reverse("facility-detail", kwargs={"external_id": facility_id})


class TestFacilityWorkingHoursSpecValidation(FacilityPayloadMixin, CareAPITestBase):
    def validate(self, **overrides):
        return FacilityCreateSpec.model_validate(self.facility_data(**overrides))

    def test_accepts_seven_unique_days(self):
        spec = self.validate(working_hours=seven_open_days())
        self.assertEqual(len(spec.working_hours), 7)
        self.assertEqual(
            [day.day_of_week for day in spec.working_hours], list(range(7))
        )

    def test_accepts_mixed_states(self):
        spec = self.validate(working_hours=mixed_week())
        self.assertTrue(spec.working_hours[4].is_24_hours)
        self.assertTrue(spec.working_hours[5].is_closed)
        self.assertIsNone(spec.working_hours[5].open_time)

    def test_absent_working_hours_is_none(self):
        spec = self.validate()
        self.assertIsNone(spec.working_hours)

    def test_accepts_empty_list(self):
        spec = self.validate(working_hours=[])
        self.assertEqual(spec.working_hours, [])

    def test_rejects_six_days(self):
        with self.assertRaises(PydanticValidationError) as ctx:
            self.validate(working_hours=seven_open_days()[:6])
        self.assertIn("exactly 7 days", str(ctx.exception))

    def test_rejects_duplicate_day(self):
        days = seven_open_days()
        days[6] = open_day(0)
        with self.assertRaises(PydanticValidationError) as ctx:
            self.validate(working_hours=days)
        self.assertIn("repeat a day of the week", str(ctx.exception))

    def test_rejects_day_out_of_range(self):
        days = seven_open_days()
        days[0] = open_day(7)
        with self.assertRaises(PydanticValidationError):
            self.validate(working_hours=days)

    def test_rejects_closed_with_times(self):
        days = seven_open_days()
        days[0] = {**open_day(0), "is_closed": True}
        with self.assertRaises(PydanticValidationError) as ctx:
            self.validate(working_hours=days)
        self.assertIn("cannot have opening and closing times", str(ctx.exception))

    def test_rejects_closed_and_24_hours(self):
        days = seven_open_days()
        days[0] = {"day_of_week": 0, "is_closed": True, "is_24_hours": True}
        with self.assertRaises(PydanticValidationError) as ctx:
            self.validate(working_hours=days)
        self.assertIn("both closed and open 24 hours", str(ctx.exception))

    def test_rejects_24_hours_with_times(self):
        days = seven_open_days()
        days[0] = {**open_day(0), "is_24_hours": True}
        with self.assertRaises(PydanticValidationError):
            self.validate(working_hours=days)

    def test_rejects_open_day_without_times(self):
        days = seven_open_days()
        days[0] = {"day_of_week": 0}
        with self.assertRaises(PydanticValidationError) as ctx:
            self.validate(working_hours=days)
        self.assertIn("times are required", str(ctx.exception))

    def test_rejects_open_day_with_only_one_time(self):
        days = seven_open_days()
        days[0] = {"day_of_week": 0, "open_time": "08:00"}
        with self.assertRaises(PydanticValidationError):
            self.validate(working_hours=days)

    def test_rejects_open_after_close(self):
        days = seven_open_days()
        days[0] = {**open_day(0), "open_time": "18:00", "close_time": "08:00"}
        with self.assertRaises(PydanticValidationError) as ctx:
            self.validate(working_hours=days)
        self.assertIn("must be after opening time", str(ctx.exception))

    def test_rejects_equal_open_and_close(self):
        days = seven_open_days()
        days[0] = {**open_day(0), "open_time": "08:00", "close_time": "08:00"}
        with self.assertRaises(PydanticValidationError):
            self.validate(working_hours=days)

    def test_accepts_split_shift(self):
        days = seven_open_days()
        days[0] = split_day(0)
        spec = self.validate(working_hours=days)
        monday = spec.working_hours[0]
        self.assertEqual(monday.open_time, time(8, 0))
        self.assertEqual(monday.close_time, time(12, 0))
        self.assertEqual(monday.open_time_2, time(13, 0))
        self.assertEqual(monday.close_time_2, time(16, 0))

    def test_accepts_second_range_touching_first(self):
        days = seven_open_days()
        days[0] = {**open_day(0), "open_time_2": "17:00", "close_time_2": "19:00"}
        self.validate(working_hours=days)

    def test_rejects_second_range_without_close(self):
        days = seven_open_days()
        days[0] = {**open_day(0), "open_time_2": "13:00"}
        with self.assertRaises(PydanticValidationError) as ctx:
            self.validate(working_hours=days)
        self.assertIn("Both times of the second range are required", str(ctx.exception))

    def test_rejects_second_range_without_open(self):
        days = seven_open_days()
        days[0] = {**open_day(0), "close_time_2": "16:00"}
        with self.assertRaises(PydanticValidationError) as ctx:
            self.validate(working_hours=days)
        self.assertIn("Both times of the second range are required", str(ctx.exception))

    def test_rejects_second_range_overlapping_first(self):
        # First range ends at 17:00, the second one starts inside it.
        days = seven_open_days()
        days[0] = {**open_day(0), "open_time_2": "16:00", "close_time_2": "19:00"}
        with self.assertRaises(PydanticValidationError) as ctx:
            self.validate(working_hours=days)
        self.assertIn("cannot start before the first one ends", str(ctx.exception))

    def test_rejects_second_range_before_first(self):
        days = seven_open_days()
        days[0] = {**open_day(0), "open_time_2": "06:00", "close_time_2": "07:00"}
        with self.assertRaises(PydanticValidationError) as ctx:
            self.validate(working_hours=days)
        self.assertIn("cannot start before the first one ends", str(ctx.exception))

    def test_rejects_second_range_closing_before_opening(self):
        days = seven_open_days()
        days[0] = {**split_day(0), "open_time_2": "14:00", "close_time_2": "13:00"}
        with self.assertRaises(PydanticValidationError) as ctx:
            self.validate(working_hours=days)
        self.assertIn(
            "Second range closing time must be after its opening time",
            str(ctx.exception),
        )

    def test_rejects_closed_day_with_second_range(self):
        days = seven_open_days()
        days[0] = {"day_of_week": 0, "is_closed": True, "open_time_2": "13:00"}
        with self.assertRaises(PydanticValidationError) as ctx:
            self.validate(working_hours=days)
        self.assertIn("cannot have opening and closing times", str(ctx.exception))


class TestFacilityWorkingHoursAPI(FacilityPayloadMixin, CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.superuser = self.create_super_user()
        self.facility_url = reverse("facility-list")
        self.client.force_authenticate(user=self.superuser)

    def create_facility(self, **overrides):
        return self.client.post(
            self.facility_url, self.facility_data(**overrides), format="json"
        )

    def test_create_facility_persists_seven_rows(self):
        response = self.create_facility(working_hours=seven_open_days())
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        facility = Facility.objects.get(external_id=response.data["id"])
        rows = facility.working_hours.order_by("day_of_week")
        self.assertEqual(rows.count(), 7)
        self.assertEqual(
            list(rows.values_list("day_of_week", flat=True)), list(range(7))
        )
        self.assertEqual(rows.first().open_time.strftime("%H:%M"), "08:00")
        self.assertEqual(rows.first().close_time.strftime("%H:%M"), "17:00")

    def test_create_response_includes_hours_sorted(self):
        shuffled = list(reversed(seven_open_days()))
        response = self.create_facility(working_hours=shuffled)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [day["day_of_week"] for day in response.data["working_hours"]],
            list(range(7)),
        )
        self.assertEqual(
            response.data["working_hours"][0],
            {
                "day_of_week": 0,
                "is_closed": False,
                "is_24_hours": False,
                "open_time": "08:00",
                "close_time": "17:00",
                "open_time_2": None,
                "close_time_2": None,
            },
        )

    def test_create_without_hours_returns_empty_list(self):
        response = self.create_facility()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["working_hours"], [])
        facility = Facility.objects.get(external_id=response.data["id"])
        self.assertEqual(facility.working_hours.count(), 0)

    def test_read_returns_mixed_states(self):
        created = self.create_facility(working_hours=mixed_week())
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        detail = self.client.get(self.facility_detail_url(created.data["id"]))
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [day["day_of_week"] for day in detail.data["working_hours"]],
            list(range(7)),
        )
        friday = detail.data["working_hours"][4]
        self.assertTrue(friday["is_24_hours"])
        self.assertIsNone(friday["open_time"])
        sunday = detail.data["working_hours"][6]
        self.assertTrue(sunday["is_closed"])
        self.assertIsNone(sunday["close_time"])

    def test_create_rejects_invalid_hours(self):
        days = seven_open_days()[:6]
        response = self.create_facility(working_hours=days)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("exactly 7 days", str(response.data))

    def test_create_persists_split_shift(self):
        response = self.create_facility(working_hours=seven_split_days())
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        facility = Facility.objects.get(external_id=response.data["id"])
        monday = facility.working_hours.get(day_of_week=0)
        self.assertEqual(monday.open_time.strftime("%H:%M"), "08:00")
        self.assertEqual(monday.close_time.strftime("%H:%M"), "12:00")
        self.assertEqual(monday.open_time_2.strftime("%H:%M"), "13:00")
        self.assertEqual(monday.close_time_2.strftime("%H:%M"), "16:00")

        detail = self.client.get(self.facility_detail_url(response.data["id"]))
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        self.assertEqual(detail.data["working_hours"][0]["open_time_2"], "13:00")
        self.assertEqual(detail.data["working_hours"][0]["close_time_2"], "16:00")

    def test_read_returns_null_second_range_when_absent(self):
        created = self.create_facility(working_hours=seven_open_days())
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        monday = created.data["working_hours"][0]
        self.assertIsNone(monday["open_time_2"])
        self.assertIsNone(monday["close_time_2"])

    def test_patch_replaces_hours_with_split_shift(self):
        created = self.create_facility(working_hours=seven_open_days())
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        response = self.client.patch(
            self.facility_detail_url(created.data["id"]),
            self.facility_data(working_hours=seven_split_days()),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        facility = Facility.objects.get(external_id=created.data["id"])
        self.assertEqual(facility.working_hours.count(), 7)
        self.assertFalse(
            facility.working_hours.exclude(open_time_2=time(13, 0)).exists()
        )
        self.assertFalse(
            facility.working_hours.exclude(close_time_2=time(16, 0)).exists()
        )
        self.assertEqual(response.data["working_hours"][0]["open_time_2"], "13:00")

    def test_patch_with_legacy_five_field_payload_clears_second_range(self):
        # El payload anterior a las jornadas partidas sólo trae cinco claves.
        # Como el PATCH reemplaza todas las filas, la segunda jornada se pierde:
        # es el contrato del reemplazo total y la razón por la que el frontend
        # tuvo que empezar a enviar los dos campos nuevos.
        created = self.create_facility(working_hours=seven_split_days())
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        response = self.client.patch(
            self.facility_detail_url(created.data["id"]),
            self.facility_data(working_hours=legacy_five_field_week()),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [day["open_time_2"] for day in response.data["working_hours"]],
            [None] * 7,
        )

        facility = Facility.objects.get(external_id=created.data["id"])
        self.assertEqual(facility.working_hours.count(), 7)
        self.assertFalse(
            facility.working_hours.filter(open_time_2__isnull=False).exists()
        )
        monday = facility.working_hours.get(day_of_week=0)
        self.assertEqual(monday.open_time.strftime("%H:%M"), "08:00")
        self.assertEqual(monday.close_time.strftime("%H:%M"), "12:00")

    def test_create_rejects_half_second_range(self):
        days = seven_open_days()
        days[0] = {**open_day(0), "open_time_2": "13:00"}
        response = self.create_facility(working_hours=days)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Both times of the second range are required", str(response.data))

    def test_create_rejects_overlapping_second_range(self):
        days = seven_open_days()
        days[0] = {**open_day(0), "open_time_2": "16:00", "close_time_2": "19:00"}
        response = self.create_facility(working_hours=days)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("cannot start before the first one ends", str(response.data))

    def test_update_replaces_all_rows(self):
        created = self.create_facility(working_hours=seven_open_days())
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        replacement = mixed_week()
        response = self.client.put(
            self.facility_detail_url(created.data["id"]),
            self.facility_data(working_hours=replacement),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        facility = Facility.objects.get(external_id=created.data["id"])
        self.assertEqual(facility.working_hours.count(), 7)
        self.assertEqual(facility.working_hours.filter(is_closed=True).count(), 2)
        self.assertEqual(facility.working_hours.filter(is_24_hours=True).count(), 1)
        self.assertEqual(
            [day["is_closed"] for day in response.data["working_hours"]],
            [False, False, False, False, False, True, True],
        )

    def test_update_with_null_keeps_rows(self):
        created = self.create_facility(working_hours=seven_open_days())
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        # Explicit JSON null means "not provided", not "clear".
        response = self.client.put(
            self.facility_detail_url(created.data["id"]),
            self.facility_data(working_hours=None),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["working_hours"]), 7)

        facility = Facility.objects.get(external_id=created.data["id"])
        self.assertEqual(facility.working_hours.count(), 7)

    def test_update_without_field_keeps_rows(self):
        created = self.create_facility(working_hours=mixed_week())
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        response = self.client.patch(
            self.facility_detail_url(created.data["id"]),
            self.facility_data(description="Updated desc"),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["working_hours"]), 7)

        facility = Facility.objects.get(external_id=created.data["id"])
        self.assertEqual(facility.working_hours.count(), 7)
        self.assertEqual(facility.working_hours.filter(is_closed=True).count(), 2)

    def test_update_with_empty_list_clears_rows(self):
        created = self.create_facility(working_hours=seven_open_days())
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        response = self.client.put(
            self.facility_detail_url(created.data["id"]),
            self.facility_data(working_hours=[]),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["working_hours"], [])

        facility = Facility.objects.get(external_id=created.data["id"])
        self.assertEqual(facility.working_hours.count(), 0)

    def test_read_tolerates_inconsistent_rows(self):
        created = self.create_facility(working_hours=seven_open_days())
        self.assertEqual(created.status_code, status.HTTP_200_OK)

        # The DB check allows a closed day with times, so such a row can exist
        # (admin, shell). Reading must not 400 on it.
        FacilityWorkingHours.objects.filter(
            facility__external_id=created.data["id"], day_of_week=0
        ).update(is_closed=True)

        detail = self.client.get(self.facility_detail_url(created.data["id"]))
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        monday = detail.data["working_hours"][0]
        self.assertTrue(monday["is_closed"])
        self.assertEqual(monday["open_time"], "08:00")
        self.assertEqual(monday["close_time"], "17:00")

        listing = self.client.get(self.facility_url)
        self.assertEqual(listing.status_code, status.HTTP_200_OK)


class TestPublicFacilityWorkingHours(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.user = self.create_super_user()
        self.public_list_url = reverse("getallfacilities-list")
        self.client.force_authenticate(user=None)

    def create_facility(self, name, is_public=True, week=None):
        facility = super().create_facility(
            user=self.user,
            name=name,
            is_public=is_public,
            facility_type=3,
            pincode=3101,
        )
        for day in week or []:
            FacilityWorkingHours.objects.create(facility=facility, **day)
        return facility

    def detail_url(self, facility):
        return reverse(
            "getallfacilities-detail",
            kwargs={"external_id": str(facility.external_id)},
        )

    def test_public_retrieve_includes_working_hours(self):
        facility = self.create_facility("Public Hours Facility", week=mixed_week())

        response = self.client.get(self.detail_url(facility))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [day["day_of_week"] for day in response.data["working_hours"]],
            list(range(7)),
        )
        self.assertEqual(
            response.data["working_hours"][0],
            {
                "day_of_week": 0,
                "is_closed": False,
                "is_24_hours": False,
                "open_time": "08:00",
                "close_time": "17:00",
                "open_time_2": None,
                "close_time_2": None,
            },
        )
        friday = response.data["working_hours"][4]
        self.assertTrue(friday["is_24_hours"])
        self.assertIsNone(friday["open_time"])
        sunday = response.data["working_hours"][6]
        self.assertTrue(sunday["is_closed"])
        self.assertIsNone(sunday["close_time"])

    def test_public_retrieve_without_hours_returns_empty_list(self):
        facility = self.create_facility("Public No Hours Facility")

        response = self.client.get(self.detail_url(facility))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["working_hours"], [])

    def test_public_list_stays_minimal(self):
        facility = self.create_facility("Public List Facility", week=mixed_week())

        response = self.client.get(self.public_list_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        item = next(
            entry
            for entry in response.data["results"]
            if entry["id"] == str(facility.external_id)
        )
        self.assertNotIn("working_hours", item)

    def test_public_list_query_count_does_not_grow(self):
        # The list must stay minimal: adding facilities with hours must not add
        # queries (no per-facility working-hours prefetch).
        self.create_facility("Public Single", week=mixed_week())
        self.assertEqual(self.client.get(self.public_list_url).status_code, 200)

        with CaptureQueriesContext(connection) as single:
            self.assertEqual(self.client.get(self.public_list_url).status_code, 200)

        self.create_facility("Public Extra 1", week=mixed_week())
        self.create_facility("Public Extra 2", week=mixed_week())

        with CaptureQueriesContext(connection) as multiple:
            self.assertEqual(self.client.get(self.public_list_url).status_code, 200)

        self.assertEqual(
            len(single.captured_queries),
            len(multiple.captured_queries),
            msg=f"{len(single.captured_queries)} vs {len(multiple.captured_queries)}",
        )

    def test_private_facility_detail_is_not_found(self):
        facility = self.create_facility(
            "Private Hours Facility", is_public=False, week=mixed_week()
        )

        response = self.client.get(self.detail_url(facility))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class TestOpenNowWithSplitShift(CareAPITestBase):
    """``?open_now`` must honour the second range of a split shift."""

    def setUp(self):
        super().setUp()
        self.user = self.create_super_user()
        self.client.force_authenticate(user=self.user)
        self.base_url = reverse("facility-list")

    def create_hours_facility(self, name):
        return super().create_facility(
            user=self.user,
            name=name,
            is_public=True,
            facility_type=3,
            pincode=3101,
        )

    def result_ids(self, response):
        return [entry["id"] for entry in response.data["results"]]

    @mock.patch("care.emr.api.viewsets.facility.timezone.localtime")
    def test_open_now_matches_second_range(self, mock_localtime):
        # 2026-12-01 is a Tuesday (ISO weekday 1); 14:00 falls only inside the
        # second range 13:00-16:00.
        mock_localtime.return_value = datetime(2026, 12, 1, 14, 0)
        split = self.create_hours_facility("Split Shift Facility")
        FacilityWorkingHours.objects.create(
            facility=split,
            day_of_week=1,
            open_time=time(8, 0),
            close_time=time(12, 0),
            open_time_2=time(13, 0),
            close_time_2=time(16, 0),
        )
        morning_only = self.create_hours_facility("Morning Only Facility")
        FacilityWorkingHours.objects.create(
            facility=morning_only,
            day_of_week=1,
            open_time=time(8, 0),
            close_time=time(12, 0),
        )

        response = self.client.get(self.base_url, {"open_now": "true"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.result_ids(response), [str(split.external_id)])

    @mock.patch("care.emr.api.viewsets.facility.timezone.localtime")
    def test_open_now_excludes_split_shift_during_midday_gap(self, mock_localtime):
        # 12:30 cae entre las dos jornadas: el establecimiento está cerrado.
        # Sin este caso, un único rango 08:00-16:00 pasaría por "jornada partida".
        mock_localtime.return_value = datetime(2026, 12, 1, 12, 30)
        split = self.create_hours_facility("Split Shift Gap Facility")
        FacilityWorkingHours.objects.create(
            facility=split,
            day_of_week=1,
            open_time=time(8, 0),
            close_time=time(12, 0),
            open_time_2=time(13, 0),
            close_time_2=time(16, 0),
        )
        continuous = self.create_hours_facility("Continuous Facility")
        FacilityWorkingHours.objects.create(
            facility=continuous,
            day_of_week=1,
            open_time=time(8, 0),
            close_time=time(13, 0),
        )

        response = self.client.get(self.base_url, {"open_now": "true"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.result_ids(response), [str(continuous.external_id)])
        self.assertNotIn(str(split.external_id), self.result_ids(response))

    @mock.patch("care.emr.api.viewsets.facility.timezone.localtime")
    def test_open_now_excludes_facilities_without_rows_for_today(self, mock_localtime):
        mock_localtime.return_value = datetime(2026, 12, 1, 14, 0)
        no_rows = self.create_hours_facility("No Hours Facility")
        other_day = self.create_hours_facility("Other Day Facility")
        FacilityWorkingHours.objects.create(
            facility=other_day,
            day_of_week=0,
            open_time=time(8, 0),
            close_time=time(12, 0),
        )

        response = self.client.get(self.base_url, {"open_now": "true"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 0)
        ids = self.result_ids(response)
        self.assertNotIn(str(no_rows.external_id), ids)
        self.assertNotIn(str(other_day.external_id), ids)
