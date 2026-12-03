from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from care.emr.resources.facility.spec import FacilityWorkingHoursSpec
from care.facility.models import FacilityWorkingHours
from care.utils.tests.base import CareAPITestBase


class TestFacilityWorkingHoursModel(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.facility = self.create_facility(user=self.create_user())

    def test_allows_one_row_per_day(self):
        FacilityWorkingHours.objects.create(
            facility=self.facility,
            day_of_week=0,
            open_time="08:00",
            close_time="17:00",
        )
        self.assertEqual(self.facility.working_hours.count(), 1)

    def test_rejects_duplicate_day(self):
        FacilityWorkingHours.objects.create(
            facility=self.facility, day_of_week=0, is_closed=True
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            FacilityWorkingHours.objects.create(
                facility=self.facility, day_of_week=0, is_closed=True
            )

    def test_rejects_closed_and_24_hours(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            FacilityWorkingHours.objects.create(
                facility=self.facility,
                day_of_week=0,
                is_closed=True,
                is_24_hours=True,
            )

    def test_rejects_open_day_without_times(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            FacilityWorkingHours.objects.create(facility=self.facility, day_of_week=0)

    def test_rejects_close_time_before_open_time(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            FacilityWorkingHours.objects.create(
                facility=self.facility,
                day_of_week=0,
                open_time="18:00",
                close_time="08:00",
            )

    def test_rejects_overlapping_second_range(self):
        # La segunda jornada no puede empezar antes de que termine la primera:
        # lo impone el CHECK ``open_time_2 >= close_time``.
        with self.assertRaises(IntegrityError), transaction.atomic():
            FacilityWorkingHours.objects.create(
                facility=self.facility,
                day_of_week=0,
                open_time="08:00",
                close_time="12:00",
                open_time_2="11:00",
                close_time_2="16:00",
            )

    def test_allows_second_range_touching_first(self):
        # El límite exacto (12:00 == close_time) lo aceptan la base y el spec.
        FacilityWorkingHours.objects.create(
            facility=self.facility,
            day_of_week=0,
            open_time="08:00",
            close_time="12:00",
            open_time_2="12:00",
            close_time_2="16:00",
        )
        self.assertEqual(
            self.facility.working_hours.filter(open_time_2="12:00").count(), 1
        )

        spec = FacilityWorkingHoursSpec.model_validate(
            {
                "day_of_week": 0,
                "open_time": "08:00",
                "close_time": "12:00",
                "open_time_2": "12:00",
                "close_time_2": "16:00",
            }
        )
        self.assertEqual(spec.open_time_2.strftime("%H:%M"), "12:00")
        self.assertEqual(spec.close_time_2.strftime("%H:%M"), "16:00")

    def test_clean_mirrors_constraints(self):
        invalid_rows = [
            {"day_of_week": 0, "is_closed": True, "is_24_hours": True},
            {"day_of_week": 0},
            {"day_of_week": 0, "is_closed": True, "open_time": "08:00"},
            {"day_of_week": 0, "open_time": "18:00", "close_time": "08:00"},
        ]
        for row in invalid_rows:
            with self.assertRaises(ValidationError, msg=row):
                FacilityWorkingHours(facility=self.facility, **row).clean()

    def test_clean_accepts_valid_rows(self):
        FacilityWorkingHours(
            facility=self.facility,
            day_of_week=0,
            open_time="08:00",
            close_time="17:00",
        ).clean()
        FacilityWorkingHours(
            facility=self.facility, day_of_week=1, is_24_hours=True
        ).clean()
        FacilityWorkingHours(
            facility=self.facility, day_of_week=2, is_closed=True
        ).clean()
