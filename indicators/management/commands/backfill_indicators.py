from collections import Counter
from datetime import date, timedelta
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from care.facility.models.facility import Facility
from indicators.api.scoping import MAX_BIGINT
from indicators.computers import METRIC_COMPUTERS, compute_for_facility
from indicators.models import MetricQuality

HISTORICAL_METRIC_KEYS: tuple[str, ...] = (
    "occupancy_daily",
    "los_median",
    "encounters_day",
    "encounters_top_dx",
    "token_noshow_rate",
)
MAX_BACKFILL_DAYS = 366


class Command(BaseCommand):
    help = "Backfill indicator snapshots across an inclusive date range."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--from",
            dest="from_date",
            type=str,
            required=True,
            help="Start date (inclusive) in YYYY-MM-DD format.",
        )
        parser.add_argument(
            "--to",
            dest="to_date",
            type=str,
            required=True,
            help="End date (inclusive) in YYYY-MM-DD format.",
        )
        parser.add_argument(
            "--facility",
            dest="facility_id",
            type=str,
            default=None,
            help="Limit backfill to a single facility (integer PK or UUID external_id).",
        )
        parser.add_argument(
            "--keys",
            dest="keys",
            type=str,
            default=None,
            help="Comma-separated metric keys to compute (overrides default historical key set).",
        )
        parser.add_argument(
            "--include-point-in-time",
            action="store_true",
            default=False,
            help=(
                "Include point-in-time metrics (occupancy_current, hours_coverage, "
                "stockout_risk, expiry_risk, resource_requests_open, staff_active)."
            ),
        )
        parser.add_argument(
            "--force",
            action="store_true",
            default=False,
            help=f"Allow ranges exceeding {MAX_BACKFILL_DAYS} days or future dates.",
        )

    def _parse_date(self, raw_value: str, flag_name: str) -> date:
        try:
            return date.fromisoformat(raw_value.strip())
        except ValueError as exc:
            msg = f"Invalid {flag_name} '{raw_value}'. Expected YYYY-MM-DD."
            raise CommandError(msg) from exc

    def _resolve_keys(
        self,
        raw_keys: str | None,
        *,
        include_point_in_time: bool,
    ) -> list[str]:
        if raw_keys:
            requested = list(
                dict.fromkeys(
                    part.strip() for part in raw_keys.split(",") if part.strip()
                )
            )
            if not requested:
                msg = "No metric keys provided in --keys."
                raise CommandError(msg)
            unknown = [key for key in requested if key not in METRIC_COMPUTERS]
            if unknown:
                valid = ", ".join(sorted(METRIC_COMPUTERS.keys()))
                msg = (
                    f"Unknown metric key(s): {', '.join(unknown)}. Valid keys: {valid}"
                )
                raise CommandError(msg)
            return requested

        if include_point_in_time:
            return list(METRIC_COMPUTERS.keys())

        skipped = sorted(set(METRIC_COMPUTERS.keys()) - set(HISTORICAL_METRIC_KEYS))
        self.stdout.write(
            "Skipping point-in-time metric(s) during historical backfill "
            f"({', '.join(skipped)}) because they reflect live state; "
            "pass --include-point-in-time or --keys to include them."
        )
        return list(HISTORICAL_METRIC_KEYS)

    def _resolve_facilities(self, raw_facility: str | None) -> list[Facility]:
        qs = Facility.objects.filter(deleted=False, is_active=True).order_by("id")
        if not raw_facility:
            return list(qs)

        token = raw_facility.strip()
        if token.isascii() and token.isdigit():
            int_id = int(token)
            if int_id <= 0 or int_id > MAX_BIGINT:
                msg = f"Invalid --facility '{raw_facility}'. Integer ID out of range."
                raise CommandError(msg)
            facilities = list(qs.filter(pk=int_id))
        else:
            try:
                parsed_uuid = UUID(token)
            except ValueError as exc:
                msg = (
                    f"Invalid --facility '{raw_facility}'. "
                    "Expected an integer PK or UUID external_id."
                )
                raise CommandError(msg) from exc
            facilities = list(qs.filter(external_id=parsed_uuid))

        if not facilities:
            msg = f"No active facility found matching '--facility {raw_facility}'."
            raise CommandError(msg)
        return facilities

    def handle(self, *args, **options) -> None:
        from_date = self._parse_date(options["from_date"], "--from")
        to_date = self._parse_date(options["to_date"], "--to")
        if from_date > to_date:
            msg = "'--from' date must be on or before '--to' date."
            raise CommandError(msg)

        today = timezone.localdate()
        if to_date > today and not options["force"]:
            msg = (
                f"'--to' date '{to_date.isoformat()}' is in the future (today is "
                f"{today.isoformat()}). Pass --force to override."
            )
            raise CommandError(msg)

        total_days = (to_date - from_date).days + 1
        if total_days > MAX_BACKFILL_DAYS and not options["force"]:
            msg = (
                f"Requested range spans {total_days} days, exceeding the "
                f"{MAX_BACKFILL_DAYS}-day safety limit. Pass --force to override."
            )
            raise CommandError(msg)

        selected_keys = self._resolve_keys(
            options["keys"],
            include_point_in_time=options["include_point_in_time"],
        )
        facilities = self._resolve_facilities(options["facility_id"])

        quality_counts: Counter[str] = Counter()
        total_snapshots = 0

        for day_offset in range(total_days):
            current_date = from_date + timedelta(days=day_offset)
            for facility in facilities:
                snapshots = compute_for_facility(
                    facility,
                    current_date,
                    keys=selected_keys,
                )
                total_snapshots += len(snapshots)
                for snapshot in snapshots:
                    quality_counts[snapshot.quality] += 1

        self.stdout.write(
            f"Backfilled {total_snapshots} indicator snapshot(s) across "
            f"{total_days} day(s) ({from_date.isoformat()}..{to_date.isoformat()}) "
            f"for {len(facilities)} facility/facilities "
            f"(ok={quality_counts[MetricQuality.OK]}, "
            f"partial={quality_counts[MetricQuality.PARTIAL]}, "
            f"no_data={quality_counts[MetricQuality.NO_DATA]})."
        )
