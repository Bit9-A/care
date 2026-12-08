from datetime import date, datetime, time, timedelta

from django.test import TestCase
from django.utils import timezone
from model_bakery import baker

from care.emr.models.location import FacilityLocation, FacilityLocationEncounter
from care.facility.models.working_hours import FacilityWorkingHours
from care.utils.tests.base import CareAPITestBase
from indicators.computers.capacity import (
    compute_hours_coverage,
    compute_los_median,
    compute_occupancy_current,
    compute_occupancy_daily,
)
from indicators.models import MetricQuality


class CapacityComputersTests(CareAPITestBase, TestCase):
    def setUp(self):
        super().setUp()
        self.user = self.create_user()
        self.facility = self.create_facility(self.user)
        self.org = self.facility.default_internal_organization
        self.patient = self.create_patient()
        self.tz = timezone.get_current_timezone()
        self.target_date = date(2026, 12, 8)  # Tuesday (weekday=1)

    def _create_bed(self, **kwargs):
        defaults = {
            "facility": self.facility,
            "form": "bd",
            "status": "active",
            "operational_status": "U",
            "system_availability_status": "available",
            "mode": "instance",
        }
        defaults.update(kwargs)
        return baker.make(FacilityLocation, **defaults)

    def test_occupancy_current_no_data_and_active_beds(self):
        empty = compute_occupancy_current(self.facility, self.target_date)
        self.assertEqual(empty.quality, MetricQuality.NO_DATA)
        self.assertEqual(empty.value, {"rate": None, "occupied": 0, "total": 0})

        enc = self.create_encounter(self.patient, self.facility, self.org)
        self._create_bed(current_encounter=enc)
        self._create_bed(current_encounter=None)
        # Closed operational status, inactive status, and non-bed forms are excluded
        self._create_bed(operational_status="C", current_encounter=enc)
        self._create_bed(status="inactive", current_encounter=enc)
        self._create_bed(form="wa", current_encounter=enc)

        result = compute_occupancy_current(self.facility, self.target_date)
        self.assertEqual(result.quality, MetricQuality.OK)
        self.assertEqual(result.value, {"rate": 0.5, "occupied": 1, "total": 2})

    def test_occupancy_daily_overnight_checkpoints(self):
        empty = compute_occupancy_daily(self.facility, self.target_date)
        self.assertEqual(empty.quality, MetricQuality.NO_DATA)
        self.assertIsNone(empty.value["rate"])

        bed1 = self._create_bed()
        bed2 = self._create_bed()
        enc1 = self.create_encounter(self.patient, self.facility, self.org)
        enc2 = self.create_encounter(self.patient, self.facility, self.org)

        # bed1 occupied across all 4 checkpoints (00:00, 02:00, 04:00, 06:00)
        FacilityLocationEncounter.objects.create(
            location=bed1,
            encounter=enc1,
            status="active",
            start_datetime=datetime.combine(
                self.target_date - timedelta(days=1), time(20, 0), tzinfo=self.tz
            ),
            end_datetime=None,
        )
        # bed2 occupied at 02:00 and 04:00 only (ends exactly at 06:00 -> excluded at 06:00)
        FacilityLocationEncounter.objects.create(
            location=bed2,
            encounter=enc2,
            status="completed",
            start_datetime=datetime.combine(
                self.target_date, time(1, 30), tzinfo=self.tz
            ),
            end_datetime=datetime.combine(self.target_date, time(6, 0), tzinfo=self.tz),
        )
        # Planned (non-active/completed) encounter is ignored
        FacilityLocationEncounter.objects.create(
            location=bed2,
            encounter=enc2,
            status="planned",
            start_datetime=datetime.combine(
                self.target_date, time(0, 0), tzinfo=self.tz
            ),
            end_datetime=datetime.combine(self.target_date, time(7, 0), tzinfo=self.tz),
        )

        # Checkpoints: 00:00 -> 1, 02:00 -> 2, 04:00 -> 2, 06:00 -> 1 => mean = 1.5
        result = compute_occupancy_daily(self.facility, self.target_date)
        self.assertEqual(result.quality, MetricQuality.OK)
        self.assertEqual(
            result.value,
            {
                "rate": 0.75,
                "mean_occupied": 1.5,
                "total_beds": 2,
                "numerator": 1.5,
                "denominator": 2,
            },
        )

    def test_occupancy_daily_partial_when_historical_encounters_but_zero_active_beds(
        self,
    ):
        bed = self._create_bed(status="inactive")
        enc = self.create_encounter(self.patient, self.facility, self.org)
        FacilityLocationEncounter.objects.create(
            location=bed,
            encounter=enc,
            status="completed",
            start_datetime=datetime.combine(
                self.target_date - timedelta(days=1), time(22, 0), tzinfo=self.tz
            ),
            end_datetime=datetime.combine(self.target_date, time(8, 0), tzinfo=self.tz),
        )

        result = compute_occupancy_daily(self.facility, self.target_date)
        self.assertEqual(result.quality, MetricQuality.PARTIAL)
        self.assertIsNone(result.value["rate"])
        self.assertEqual(result.value["mean_occupied"], 1.0)
        self.assertEqual(result.value["total_beds"], 0)

    def test_los_median_30d_and_90d_windows_and_partial(self):
        empty = compute_los_median(self.facility, self.target_date)
        self.assertEqual(empty.quality, MetricQuality.NO_DATA)
        self.assertIsNone(empty.value["median_days_30d"])
        self.assertIsNone(empty.value["median_days_90d"])

        bed = self._create_bed()
        enc = self.create_encounter(self.patient, self.facility, self.org)

        # 60 days ago -> in 90d window only (4-day stay)
        end_60d = datetime.combine(
            self.target_date - timedelta(days=60), time(12, 0), tzinfo=self.tz
        )
        FacilityLocationEncounter.objects.create(
            location=bed,
            encounter=enc,
            status="completed",
            start_datetime=end_60d - timedelta(days=4),
            end_datetime=end_60d,
        )
        # Outside 90d window -> ignored
        end_120d = datetime.combine(
            self.target_date - timedelta(days=120), time(12, 0), tzinfo=self.tz
        )
        FacilityLocationEncounter.objects.create(
            location=bed,
            encounter=enc,
            status="completed",
            start_datetime=end_120d - timedelta(days=10),
            end_datetime=end_120d,
        )

        partial = compute_los_median(self.facility, self.target_date)
        self.assertEqual(partial.quality, MetricQuality.PARTIAL)
        self.assertIsNone(partial.value["median_days_30d"])
        self.assertEqual(partial.value["median_days_90d"], 4.0)
        self.assertEqual(partial.value["sample_size_30d"], 0)
        self.assertEqual(partial.value["sample_size_90d"], 1)

        # Add two closed stays inside 30d window: 2 days and 6 days
        end_5d = datetime.combine(
            self.target_date - timedelta(days=5), time(12, 0), tzinfo=self.tz
        )
        FacilityLocationEncounter.objects.create(
            location=bed,
            encounter=enc,
            status="completed",
            start_datetime=end_5d - timedelta(days=2),
            end_datetime=end_5d,
        )
        FacilityLocationEncounter.objects.create(
            location=bed,
            encounter=enc,
            status="completed",
            start_datetime=end_5d - timedelta(days=6),
            end_datetime=end_5d,
        )
        # Open stay (end_datetime is None) -> ignored
        FacilityLocationEncounter.objects.create(
            location=bed,
            encounter=enc,
            status="active",
            start_datetime=end_5d - timedelta(days=20),
            end_datetime=None,
        )

        result = compute_los_median(self.facility, self.target_date)
        self.assertEqual(result.quality, MetricQuality.OK)
        self.assertEqual(result.value["median_days_30d"], 4.0)
        self.assertEqual(result.value["median_days_90d"], 4.0)
        self.assertEqual(result.value["sample_size_30d"], 2)
        self.assertEqual(result.value["sample_size_90d"], 3)
        self.assertEqual(result.value["total_days_30d"], 8.0)
        self.assertEqual(result.value["total_days_90d"], 12.0)

    def test_hours_coverage_empty_partial_full_and_soft_deleted_facility(self):
        empty = compute_hours_coverage(self.facility, self.target_date)
        self.assertEqual(empty.quality, MetricQuality.NO_DATA)
        self.assertEqual(empty.value["hours_per_week"], 0.0)

        # Configure Monday (split shift = 7h) and Tuesday (24h)
        FacilityWorkingHours.objects.create(
            facility=self.facility,
            day_of_week=0,
            open_time=time(8, 0),
            close_time=time(12, 0),
            open_time_2=time(13, 0),
            close_time_2=time(16, 0),
        )
        FacilityWorkingHours.objects.create(
            facility=self.facility,
            day_of_week=1,
            is_24_hours=True,
        )

        partial = compute_hours_coverage(self.facility, self.target_date)
        self.assertEqual(partial.quality, MetricQuality.PARTIAL)
        self.assertEqual(partial.value["hours_per_week"], 31.0)
        self.assertEqual(partial.value["hours_on_date"], 24.0)
        self.assertFalse(partial.value["is_24_hours"])
        self.assertTrue(partial.value["has_24h_days"])
        self.assertEqual(partial.value["days_configured"], 2)

        # Configure remaining 5 days (Wednesday-Saturday 8h, Sunday closed)
        for day in (2, 3, 4, 5):
            FacilityWorkingHours.objects.create(
                facility=self.facility,
                day_of_week=day,
                open_time=time(8, 0),
                close_time=time(16, 0),
            )
        FacilityWorkingHours.objects.create(
            facility=self.facility,
            day_of_week=6,
            is_closed=True,
        )

        full = compute_hours_coverage(self.facility, self.target_date)
        self.assertEqual(full.quality, MetricQuality.OK)
        self.assertEqual(full.value["hours_per_week"], 63.0)
        self.assertEqual(full.value["days_open"], 6)
        self.assertEqual(full.value["days_closed"], 1)
        self.assertEqual(full.value["days_configured"], 7)

        # Soft-deleted facility must return no_data even though FacilityWorkingHours rows exist
        self.facility.delete()
        deleted_res = compute_hours_coverage(self.facility, self.target_date)
        self.assertEqual(deleted_res.quality, MetricQuality.NO_DATA)
        self.assertEqual(deleted_res.value["hours_per_week"], 0.0)

    def test_capacity_computers_exclude_soft_deleted_and_cancelled_encounters(self):
        bed = self._create_bed()
        deleted_enc = self.create_encounter(self.patient, self.facility, self.org)
        bed.current_encounter = deleted_enc
        bed.save(update_fields=["current_encounter"])
        deleted_enc.delete()

        # occupancy_current must not count a soft-deleted current_encounter
        occ = compute_occupancy_current(self.facility, self.target_date)
        self.assertEqual(occ.quality, MetricQuality.OK)
        self.assertEqual(occ.value, {"rate": 0.0, "occupied": 0, "total": 1})

        # occupancy_daily and los_median must exclude cancelled & soft-deleted encounters
        cancelled_enc = self.create_encounter(
            self.patient, self.facility, self.org, status="cancelled"
        )
        FacilityLocationEncounter.objects.create(
            location=bed,
            encounter=cancelled_enc,
            status="completed",
            start_datetime=datetime.combine(
                self.target_date - timedelta(days=2), time(20, 0), tzinfo=self.tz
            ),
            end_datetime=datetime.combine(
                self.target_date, time(10, 0), tzinfo=self.tz
            ),
        )
        FacilityLocationEncounter.objects.create(
            location=bed,
            encounter=deleted_enc,
            status="completed",
            start_datetime=datetime.combine(
                self.target_date - timedelta(days=3), time(20, 0), tzinfo=self.tz
            ),
            end_datetime=datetime.combine(
                self.target_date, time(10, 0), tzinfo=self.tz
            ),
        )

        daily = compute_occupancy_daily(self.facility, self.target_date)
        self.assertEqual(daily.value["mean_occupied"], 0.0)

        los = compute_los_median(self.facility, self.target_date)
        self.assertEqual(los.quality, MetricQuality.NO_DATA)
        self.assertEqual(los.value["sample_size_90d"], 0)
