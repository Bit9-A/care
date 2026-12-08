import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

from django.utils import timezone

from care.facility.models.facility import Facility
from indicators.models import MetricQuality, MetricSnapshot

logger = logging.getLogger(__name__)

ERROR_SENTINEL = "computation_failed"


@dataclass(slots=True)
class ComputerResult:
    """Normalized return payload from a metric computer."""

    value: dict[str, Any]
    quality: str = MetricQuality.OK


MetricComputer = Callable[[Facility, date], ComputerResult]

METRIC_COMPUTERS: dict[str, MetricComputer] = {}


def register_metric(key: str) -> Callable[[MetricComputer], MetricComputer]:
    """Register a metric computer function under a canonical metric key."""

    def decorator(func: MetricComputer) -> MetricComputer:
        METRIC_COMPUTERS[key] = func
        return func

    return decorator


def local_day_bounds(target_date: date) -> tuple[datetime, datetime]:
    """Return timezone-aware [start, end] datetimes for target_date in the active timezone."""
    tz = timezone.get_current_timezone()
    return (
        datetime.combine(target_date, time.min, tzinfo=tz),
        datetime.combine(target_date, time.max, tzinfo=tz),
    )


def compute_metric_safe(
    key: str,
    facility: Facility,
    target_date: date,
) -> ComputerResult:
    """Execute a registered metric computer, converting unexpected errors into opaque partial results."""
    computer = METRIC_COMPUTERS[key]
    try:
        return computer(facility, target_date)
    except Exception:
        logger.exception(
            "Error computing metric %s for facility %s on %s",
            key,
            facility.id,
            target_date.isoformat(),
        )
        return ComputerResult(
            value={"error": ERROR_SENTINEL},
            quality=MetricQuality.PARTIAL,
        )


def compute_for_facility(
    facility: Facility,
    target_date: date,
    keys: Iterable[str] | None = None,
) -> list[MetricSnapshot]:
    """Compute and upsert snapshots for one active facility and date across the requested keys."""
    if facility.deleted or not facility.is_active:
        return []

    selected_keys = list(METRIC_COMPUTERS.keys()) if keys is None else list(keys)
    snapshots: list[MetricSnapshot] = []
    for key in selected_keys:
        result = compute_metric_safe(key, facility, target_date)
        if isinstance(result.value, dict) and "error" in result.value:
            existing_ok = MetricSnapshot.objects.filter(
                facility=facility,
                date=target_date,
                key=key,
                quality=MetricQuality.OK,
            ).first()
            if existing_ok is not None:
                logger.warning(
                    "Preserving existing OK snapshot for metric %s on facility %s (%s) after computation error",
                    key,
                    facility.id,
                    target_date.isoformat(),
                )
                snapshots.append(existing_ok)
                continue

        snapshot, _ = MetricSnapshot.objects.update_or_create(
            facility=facility,
            date=target_date,
            key=key,
            defaults={
                "value": result.value,
                "quality": result.quality,
            },
        )
        snapshots.append(snapshot)
    return snapshots
