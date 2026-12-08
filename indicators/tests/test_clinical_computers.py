from datetime import UTC, date, datetime, time, timedelta

from django.test import TestCase
from django.utils import timezone
from model_bakery import baker

from care.emr.models.condition import Condition
from care.emr.models.encounter import Encounter
from care.emr.models.scheduling.booking import TokenBooking, TokenSlot
from care.emr.models.scheduling.schedule import SchedulableResource
from care.utils.tests.base import CareAPITestBase
from indicators.computers.clinical import (
    compute_encounters_day,
    compute_encounters_top_dx,
    compute_token_noshow_rate,
)
from indicators.models import MetricQuality


class ClinicalComputersTests(CareAPITestBase, TestCase):
    def setUp(self):
        super().setUp()
        self.user = self.create_user()
        self.facility = self.create_facility(self.user)
        self.org = self.facility.default_internal_organization
        self.patient = self.create_patient()
        self.tz = timezone.get_current_timezone()
        self.target_date = date(2026, 12, 8)

    def test_encounters_day_no_data_zero_ok_and_timezone_filtering(self):
        empty = compute_encounters_day(self.facility, self.target_date)
        self.assertEqual(empty.quality, MetricQuality.NO_DATA)
        self.assertEqual(
            empty.value,
            {"imp": 0, "amb": 0, "emer": 0, "other": 0, "total": 0},
        )

        # Encounter on prior day -> target_date should now be OK with total=0
        prior_dt = datetime.combine(
            self.target_date - timedelta(days=3), time(10, 0), tzinfo=self.tz
        )
        self.create_encounter(
            self.patient,
            self.facility,
            self.org,
            encounter_class="amb",
            status="completed",
            period={"start": prior_dt.isoformat()},
        )
        zero_ok = compute_encounters_day(self.facility, self.target_date)
        self.assertEqual(zero_ok.quality, MetricQuality.OK)
        self.assertEqual(zero_ok.value["total"], 0)

        # Add encounters on target_date (including UTC boundary crossing into America/Caracas)
        # 2026-12-09T02:00:00Z == 2026-12-08T22:00:00-04:00 (still Dec 8 in Caracas!)
        utc_late = datetime(2026, 12, 9, 2, 0, tzinfo=UTC)
        self.create_encounter(
            self.patient,
            self.facility,
            self.org,
            encounter_class="emer",
            status="in_progress",
            period={"start": utc_late.isoformat()},
        )
        self.create_encounter(
            self.patient,
            self.facility,
            self.org,
            encounter_class="imp",
            status="in_progress",
            period={
                "start": datetime.combine(
                    self.target_date, time(9, 0), tzinfo=self.tz
                ).isoformat()
            },
        )
        self.create_encounter(
            self.patient,
            self.facility,
            self.org,
            encounter_class="hh",
            status="in_progress",
            period={
                "start": datetime.combine(
                    self.target_date, time(11, 0), tzinfo=self.tz
                ).isoformat()
            },
        )
        # Fallback to created_date when period is empty
        fallback_enc = self.create_encounter(
            self.patient,
            self.facility,
            self.org,
            encounter_class="amb",
            status="completed",
            period={},
        )
        Encounter.objects.filter(pk=fallback_enc.pk).update(
            created_date=datetime.combine(self.target_date, time(14, 0), tzinfo=self.tz)
        )
        # Cancelled and entered_in_error must be excluded
        self.create_encounter(
            self.patient,
            self.facility,
            self.org,
            encounter_class="amb",
            status="cancelled",
            period={
                "start": datetime.combine(
                    self.target_date, time(15, 0), tzinfo=self.tz
                ).isoformat()
            },
        )
        self.create_encounter(
            self.patient,
            self.facility,
            self.org,
            encounter_class="imp",
            status="entered_in_error",
            period={
                "start": datetime.combine(
                    self.target_date, time(16, 0), tzinfo=self.tz
                ).isoformat()
            },
        )

        result = compute_encounters_day(self.facility, self.target_date)
        self.assertEqual(result.quality, MetricQuality.OK)
        self.assertEqual(
            result.value,
            {"imp": 1, "amb": 1, "emer": 1, "other": 1, "total": 4},
        )

    def test_encounters_top_dx_aggregates_codes_and_chapters(self):
        empty = compute_encounters_top_dx(self.facility, self.target_date)
        self.assertEqual(empty.quality, MetricQuality.NO_DATA)
        self.assertEqual(empty.value["total"], 0)

        enc = self.create_encounter(
            self.patient, self.facility, self.org, status="completed"
        )
        cancelled_enc = self.create_encounter(
            self.patient, self.facility, self.org, status="cancelled"
        )
        recent_dt = datetime.combine(
            self.target_date - timedelta(days=5), time(10, 0), tzinfo=self.tz
        )
        old_dt = datetime.combine(
            self.target_date - timedelta(days=45), time(10, 0), tzinfo=self.tz
        )

        for _ in range(3):
            Condition.objects.create(
                patient=self.patient,
                encounter=enc,
                verification_status="confirmed",
                code={"code": "I10", "display": "Essential hypertension"},
                recorded_date=recent_dt,
            )
        Condition.objects.create(
            patient=self.patient,
            encounter=enc,
            verification_status="confirmed",
            code={"code": "i10", "display": "Essential hypertension (lowercase)"},
            recorded_date=recent_dt,
        )
        Condition.objects.create(
            patient=self.patient,
            encounter=enc,
            verification_status="confirmed",
            code={"code": "J06.9", "display": "Acute upper respiratory infection"},
            recorded_date=recent_dt,
        )
        # Excluded cases: entered_in_error, cancelled encounter, outside 30d window, empty code
        Condition.objects.create(
            patient=self.patient,
            encounter=enc,
            verification_status="entered_in_error",
            code={"code": "A09", "display": "Diarrhoea"},
            recorded_date=recent_dt,
        )
        Condition.objects.create(
            patient=self.patient,
            encounter=cancelled_enc,
            verification_status="confirmed",
            code={"code": "E11", "display": "Type 2 diabetes"},
            recorded_date=recent_dt,
        )
        Condition.objects.create(
            patient=self.patient,
            encounter=enc,
            verification_status="confirmed",
            code={"code": "K29", "display": "Gastritis"},
            recorded_date=old_dt,
        )
        Condition.objects.create(
            patient=self.patient,
            encounter=enc,
            verification_status="confirmed",
            code={},
            recorded_date=recent_dt,
        )

        result = compute_encounters_top_dx(self.facility, self.target_date)
        self.assertEqual(result.quality, MetricQuality.OK)
        self.assertEqual(result.value["window_days"], 30)
        self.assertEqual(result.value["total"], 5)
        self.assertEqual(
            result.value["top_codes"],
            [
                {"code": "I10", "display": "Essential hypertension", "count": 4},
                {
                    "code": "J06.9",
                    "display": "Acute upper respiratory infection",
                    "count": 1,
                },
            ],
        )
        self.assertEqual(result.value["by_chapter"], {"I": 4, "J": 1})

    def test_token_noshow_rate_counts_noshow_and_cancelled(self):
        empty = compute_token_noshow_rate(self.facility, self.target_date)
        self.assertEqual(empty.quality, MetricQuality.NO_DATA)
        self.assertIsNone(empty.value["rate"])

        resource = SchedulableResource.objects.create(
            facility=self.facility,
            resource_type="practitioner",
            user=self.user,
        )
        slot_dt = datetime.combine(
            self.target_date - timedelta(days=2), time(9, 0), tzinfo=self.tz
        )
        slot = TokenSlot.objects.create(
            resource=resource,
            start_datetime=slot_dt,
            end_datetime=slot_dt + timedelta(minutes=30),
        )
        old_slot = TokenSlot.objects.create(
            resource=resource,
            start_datetime=slot_dt - timedelta(days=40),
            end_datetime=slot_dt - timedelta(days=40) + timedelta(minutes=30),
        )

        cancelled_enc = self.create_encounter(
            self.patient, self.facility, self.org, status="cancelled"
        )
        completed_enc = self.create_encounter(
            self.patient, self.facility, self.org, status="completed"
        )

        # 1) noshow
        baker.make(
            TokenBooking,
            token_slot=slot,
            patient=self.patient,
            status="noshow",
        )
        # 2) cancelled booking
        baker.make(
            TokenBooking,
            token_slot=slot,
            patient=self.patient,
            status="cancelled",
        )
        # 3) booked but associated encounter cancelled -> counted as cancelled
        baker.make(
            TokenBooking,
            token_slot=slot,
            patient=self.patient,
            status="booked",
            associated_encounter=cancelled_enc,
        )
        # 4) fulfilled booking -> attended
        baker.make(
            TokenBooking,
            token_slot=slot,
            patient=self.patient,
            status="fulfilled",
            associated_encounter=completed_enc,
        )
        # Excluded: entered_in_error & outside 30d window
        baker.make(
            TokenBooking,
            token_slot=slot,
            patient=self.patient,
            status="entered_in_error",
        )
        baker.make(
            TokenBooking,
            token_slot=old_slot,
            patient=self.patient,
            status="noshow",
        )

        result = compute_token_noshow_rate(self.facility, self.target_date)
        self.assertEqual(result.quality, MetricQuality.OK)
        self.assertEqual(
            result.value,
            {
                "rate": 0.75,
                "numerator": 3,
                "denominator": 4,
                "noshow": 1,
                "cancelled": 2,
                "window_days": 30,
            },
        )
