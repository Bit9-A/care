from collections import Counter
from datetime import date
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from care.facility.models.facility import Facility
from indicators.api.scoping import MAX_BIGINT
from indicators.computers import METRIC_COMPUTERS, compute_for_facility
from indicators.models import MetricQuality


class Command(BaseCommand):
    help = "Compute and persist daily management indicator snapshots for active facilities."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--date",
            dest="target_date",
            type=str,
            default=None,
            help="Snapshot date in YYYY-MM-DD format (defaults to local today).",
        )
        parser.add_argument(
            "--facility",
            dest="facility_id",
            type=str,
            default=None,
            help="Limit computation to a single facility (integer PK or UUID external_id).",
        )
        parser.add_argument(
            "--keys",
            dest="keys",
            type=str,
            default=None,
            help="Comma-separated list of metric keys to compute (defaults to all registered keys).",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            default=False,
            help="Allow computing snapshots for future dates (> local today).",
        )

    def _parse_date(self, raw_date: str | None, *, force: bool) -> date:
        today = timezone.localdate()
        if not raw_date:
            return today
        try:
            parsed = date.fromisoformat(raw_date.strip())
        except ValueError as exc:
            msg = f"Invalid --date '{raw_date}'. Expected YYYY-MM-DD."
            raise CommandError(msg) from exc
        if parsed > today and not force:
            msg = (
                f"--date '{parsed.isoformat()}' is in the future (today is "
                f"{today.isoformat()}). Pass --force to override."
            )
            raise CommandError(msg)
        return parsed

    def _parse_keys(self, raw_keys: str | None) -> list[str]:
        if not raw_keys:
            return list(METRIC_COMPUTERS.keys())
        requested = list(
            dict.fromkeys(part.strip() for part in raw_keys.split(",") if part.strip())
        )
        if not requested:
            msg = "No metric keys provided in --keys."
            raise CommandError(msg)
        unknown = [key for key in requested if key not in METRIC_COMPUTERS]
        if unknown:
            valid = ", ".join(sorted(METRIC_COMPUTERS.keys()))
            msg = f"Unknown metric key(s): {', '.join(unknown)}. Valid keys: {valid}"
            raise CommandError(msg)
        return requested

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
        target_date = self._parse_date(options["target_date"], force=options["force"])
        selected_keys = self._parse_keys(options["keys"])
        facilities = self._resolve_facilities(options["facility_id"])

        quality_counts: Counter[str] = Counter()
        total_snapshots = 0

        for facility in facilities:
            snapshots = compute_for_facility(facility, target_date, keys=selected_keys)
            total_snapshots += len(snapshots)
            for snapshot in snapshots:
                quality_counts[snapshot.quality] += 1

        self.stdout.write(
            f"Computed {total_snapshots} indicator snapshot(s) for "
            f"{len(facilities)} facility/facilities on {target_date.isoformat()} "
            f"(ok={quality_counts[MetricQuality.OK]}, "
            f"partial={quality_counts[MetricQuality.PARTIAL]}, "
            f"no_data={quality_counts[MetricQuality.NO_DATA]})."
        )
