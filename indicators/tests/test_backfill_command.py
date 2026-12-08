from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from care.utils.tests.base import CareAPITestBase
from indicators.computers import METRIC_COMPUTERS
from indicators.management.commands.backfill_indicators import HISTORICAL_METRIC_KEYS
from indicators.models import MetricSnapshot


class BackfillIndicatorsCommandTests(CareAPITestBase, TestCase):
    def setUp(self):
        super().setUp()
        self.user = self.create_user()
        self.facility = self.create_facility(self.user)

    def test_backfill_defaults_to_historical_keys_and_is_idempotent(self):
        out = StringIO()
        call_command(
            "backfill_indicators",
            "--from",
            "2026-12-06",
            "--to",
            "2026-12-08",
            "--facility",
            str(self.facility.pk),
            stdout=out,
        )

        output = out.getvalue()
        self.assertIn("Skipping point-in-time metric(s)", output)
        self.assertIn("across 3 day(s)", output)

        created_keys = set(
            MetricSnapshot.objects.filter(facility=self.facility).values_list(
                "key", flat=True
            )
        )
        self.assertEqual(created_keys, set(HISTORICAL_METRIC_KEYS))
        expected_total = 3 * len(HISTORICAL_METRIC_KEYS)
        self.assertEqual(
            MetricSnapshot.objects.filter(facility=self.facility).count(),
            expected_total,
        )

        # Idempotent rerun does not create duplicates
        call_command(
            "backfill_indicators",
            "--from",
            "2026-12-06",
            "--to",
            "2026-12-08",
            "--facility",
            str(self.facility.external_id),
            stdout=StringIO(),
        )
        self.assertEqual(
            MetricSnapshot.objects.filter(facility=self.facility).count(),
            expected_total,
        )

    def test_backfill_include_point_in_time_runs_all_keys(self):
        call_command(
            "backfill_indicators",
            "--from",
            "2026-12-07",
            "--to",
            "2026-12-08",
            "--facility",
            str(self.facility.pk),
            "--include-point-in-time",
            stdout=StringIO(),
        )
        created_keys = set(
            MetricSnapshot.objects.filter(facility=self.facility).values_list(
                "key", flat=True
            )
        )
        self.assertEqual(created_keys, set(METRIC_COMPUTERS.keys()))
        self.assertEqual(
            MetricSnapshot.objects.filter(facility=self.facility).count(),
            2 * len(METRIC_COMPUTERS),
        )

    def test_backfill_validation_errors(self):
        # from > to
        with self.assertRaises(CommandError):
            call_command(
                "backfill_indicators",
                "--from",
                "2026-12-08",
                "--to",
                "2026-12-01",
            )

        # invalid date format
        with self.assertRaises(CommandError):
            call_command(
                "backfill_indicators",
                "--from",
                "bad-date",
                "--to",
                "2026-12-08",
            )

        # > 366 days without --force
        with self.assertRaises(CommandError):
            call_command(
                "backfill_indicators",
                "--from",
                "2025-01-01",
                "--to",
                "2026-12-08",
            )

        # unknown key
        with self.assertRaises(CommandError):
            call_command(
                "backfill_indicators",
                "--from",
                "2026-12-08",
                "--to",
                "2026-12-08",
                "--keys",
                "unknown_metric",
            )

        # future --to without --force
        with self.assertRaises(CommandError):
            call_command(
                "backfill_indicators",
                "--from",
                "2099-01-01",
                "--to",
                "2099-01-02",
            )

        # nonexistent facility
        with self.assertRaises(CommandError):
            call_command(
                "backfill_indicators",
                "--from",
                "2026-12-08",
                "--to",
                "2026-12-08",
                "--facility",
                "999999999",
            )
