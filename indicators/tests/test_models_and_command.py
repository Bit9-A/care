from datetime import date
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import TestCase

from care.utils.tests.base import CareAPITestBase
from indicators.computers import (
    METRIC_COMPUTERS,
    ComputerResult,
    compute_for_facility,
    compute_metric_safe,
)
from indicators.models import MetricQuality, MetricSnapshot
from plugs.manager import PlugManager
from plugs.plug import Plug


class IndicatorModelAndCommandTests(CareAPITestBase, TestCase):
    def setUp(self):
        super().setUp()
        self.user = self.create_user()
        self.facility = self.create_facility(self.user)
        self.target_date = date(2026, 12, 8)

    def test_all_eleven_computers_registered(self):
        expected_keys = {
            "occupancy_current",
            "occupancy_daily",
            "los_median",
            "hours_coverage",
            "encounters_day",
            "encounters_top_dx",
            "token_noshow_rate",
            "stockout_risk",
            "expiry_risk",
            "resource_requests_open",
            "staff_active",
        }
        self.assertEqual(set(METRIC_COMPUTERS.keys()), expected_keys)

    def test_plug_manager_install_skips_empty_package_name(self):
        plug_manager = PlugManager(
            [
                Plug(name="indicators", package_name="", version=""),
                Plug(name="blank", package_name="   ", version=""),
            ]
        )
        with patch("plugs.manager.subprocess.check_call") as mock_call:
            plug_manager.install()
            mock_call.assert_not_called()

    def test_unique_constraint_prevents_duplicate_snapshot(self):
        MetricSnapshot.objects.create(
            facility=self.facility,
            date=self.target_date,
            key="occupancy_current",
            value={"rate": 0.5, "occupied": 1, "total": 2},
            quality=MetricQuality.OK,
        )
        with (
            self.assertRaises(IntegrityError),
            transaction.atomic(),
        ):
            MetricSnapshot.objects.create(
                facility=self.facility,
                date=self.target_date,
                key="occupancy_current",
                value={"rate": 0.75, "occupied": 3, "total": 4},
                quality=MetricQuality.OK,
            )

    def test_compute_for_facility_upserts_idempotently(self):
        first = compute_for_facility(
            self.facility,
            self.target_date,
            keys=["occupancy_current"],
        )
        second = compute_for_facility(
            self.facility,
            self.target_date,
            keys=["occupancy_current"],
        )
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].pk, second[0].pk)
        self.assertEqual(
            MetricSnapshot.objects.filter(
                facility=self.facility,
                date=self.target_date,
                key="occupancy_current",
            ).count(),
            1,
        )

    def test_compute_metric_safe_isolates_exceptions(self):
        def failing_computer(_facility, _date):
            raise RuntimeError("boom")

        with patch.dict(
            METRIC_COMPUTERS,
            {"occupancy_current": failing_computer},
        ):
            result = compute_metric_safe(
                "occupancy_current",
                self.facility,
                self.target_date,
            )

        self.assertEqual(result.quality, MetricQuality.PARTIAL)
        self.assertEqual(result.value, {"error": "computation_failed"})

    def test_compute_for_facility_preserves_existing_ok_snapshot_on_error(self):
        existing = MetricSnapshot.objects.create(
            facility=self.facility,
            date=self.target_date,
            key="occupancy_current",
            value={"rate": 0.5, "occupied": 1, "total": 2},
            quality=MetricQuality.OK,
        )

        def failing_computer(_facility, _date):
            raise RuntimeError("transient db error")

        with patch.dict(METRIC_COMPUTERS, {"occupancy_current": failing_computer}):
            result_snaps = compute_for_facility(
                self.facility,
                self.target_date,
                keys=["occupancy_current"],
            )

        existing.refresh_from_db()
        self.assertEqual(len(result_snaps), 1)
        self.assertEqual(result_snaps[0].pk, existing.pk)
        self.assertEqual(existing.quality, MetricQuality.OK)
        self.assertEqual(existing.value, {"rate": 0.5, "occupied": 1, "total": 2})

    def test_command_filters_facilities_keys_and_date(self):
        inactive_facility = self.create_facility(self.user, is_active=False)
        deleted_facility = self.create_facility(self.user)
        deleted_facility.delete()

        out = StringIO()
        call_command(
            "compute_indicators",
            date="2026-12-08",
            keys="occupancy_current,hours_coverage",
            stdout=out,
        )

        self.assertIn("2 indicator snapshot(s)", out.getvalue())
        self.assertEqual(
            MetricSnapshot.objects.filter(facility=self.facility).count(),
            2,
        )
        self.assertEqual(
            MetricSnapshot.objects.filter(facility=inactive_facility).count(),
            0,
        )
        self.assertEqual(
            MetricSnapshot.objects.filter(facility=deleted_facility).count(),
            0,
        )

    def test_command_accepts_facility_pk_and_external_id(self):
        other_facility = self.create_facility(self.user)

        call_command(
            "compute_indicators",
            date="2026-12-08",
            facility=str(self.facility.pk),
            keys="occupancy_current",
            stdout=StringIO(),
        )
        self.assertEqual(
            MetricSnapshot.objects.filter(facility=self.facility).count(), 1
        )
        self.assertEqual(
            MetricSnapshot.objects.filter(facility=other_facility).count(), 0
        )

        call_command(
            "compute_indicators",
            date="2026-12-08",
            facility=str(other_facility.external_id),
            keys="occupancy_current",
            stdout=StringIO(),
        )
        self.assertEqual(
            MetricSnapshot.objects.filter(facility=other_facility).count(), 1
        )

    def test_command_error_isolation_does_not_abort_batch(self):
        def failing(_facility, _date):
            raise ValueError("broken metric")

        def healthy(_facility, _date):
            return ComputerResult(
                value={"rate": 0.5, "occupied": 1, "total": 2},
                quality=MetricQuality.OK,
            )

        with patch.dict(
            METRIC_COMPUTERS,
            {"occupancy_current": failing, "hours_coverage": healthy},
        ):
            out = StringIO()
            call_command(
                "compute_indicators",
                date="2026-12-08",
                facility=str(self.facility.pk),
                keys="occupancy_current,hours_coverage",
                stdout=out,
            )

        bad_snap = MetricSnapshot.objects.get(
            facility=self.facility,
            date=self.target_date,
            key="occupancy_current",
        )
        good_snap = MetricSnapshot.objects.get(
            facility=self.facility,
            date=self.target_date,
            key="hours_coverage",
        )
        self.assertEqual(bad_snap.quality, MetricQuality.PARTIAL)
        self.assertEqual(bad_snap.value, {"error": "computation_failed"})
        self.assertEqual(good_snap.quality, MetricQuality.OK)
        self.assertIn("ok=1, partial=1", out.getvalue())

    def test_command_rejects_invalid_arguments(self):
        with self.assertRaises(CommandError):
            call_command("compute_indicators", date="not-a-date")
        with self.assertRaises(CommandError):
            call_command("compute_indicators", keys="nonexistent_metric")
        with self.assertRaises(CommandError):
            call_command("compute_indicators", facility="not-an-id")
        with self.assertRaises(CommandError):
            call_command("compute_indicators", facility="999999999")
        with self.assertRaises(CommandError):
            call_command("compute_indicators", facility="²")
        with self.assertRaises(CommandError):
            call_command("compute_indicators", date="2099-01-01")

    def test_command_deduplicates_keys_and_allows_forced_future_date(self):
        out = StringIO()
        call_command(
            "compute_indicators",
            date="2026-12-08",
            facility=str(self.facility.pk),
            keys="occupancy_current,occupancy_current",
            stdout=out,
        )
        self.assertIn("1 indicator snapshot(s)", out.getvalue())

        out_future = StringIO()
        call_command(
            "compute_indicators",
            "--date",
            "2099-01-01",
            "--facility",
            str(self.facility.pk),
            "--keys",
            "occupancy_current",
            "--force",
            stdout=out_future,
        )
        self.assertIn("1 indicator snapshot(s)", out_future.getvalue())
