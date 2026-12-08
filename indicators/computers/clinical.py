from collections import Counter
from datetime import date, datetime, timedelta

from django.db.models import Count, Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from care.emr.models.condition import Condition
from care.emr.models.encounter import Encounter
from care.emr.models.scheduling.booking import TokenBooking
from care.facility.models.facility import Facility
from indicators.computers.base import ComputerResult, local_day_bounds, register_metric
from indicators.models import MetricQuality

EXCLUDED_ENCOUNTER_STATUSES = ("cancelled", "entered_in_error")
TRACKED_ENCOUNTER_CLASSES = ("imp", "amb", "emer")
TRAILING_WINDOW_DAYS = 30
TOP_DIAGNOSES_LIMIT = 10


def _resolve_encounter_local_date(
    period: dict | None,
    created_date: datetime | None,
    tz,
) -> date | None:
    raw_start = period.get("start") if isinstance(period, dict) else None
    if isinstance(raw_start, str) and raw_start.strip():
        parsed_dt = parse_datetime(raw_start.strip())
        if parsed_dt is not None:
            if timezone.is_naive(parsed_dt):
                parsed_dt = timezone.make_aware(parsed_dt, tz)
            return parsed_dt.astimezone(tz).date()
        parsed_date = parse_date(raw_start.strip())
        if parsed_date is not None:
            return parsed_date

    if created_date is not None:
        if timezone.is_naive(created_date):
            return created_date.date()
        return created_date.astimezone(tz).date()
    return None


@register_metric("encounters_day")
def compute_encounters_day(
    facility: Facility,
    target_date: date,
) -> ComputerResult:
    """Count non-cancelled facility encounters on target_date grouped by encounter class."""
    zero_value = {"imp": 0, "amb": 0, "emer": 0, "other": 0, "total": 0}
    if facility.deleted or not facility.is_active:
        return ComputerResult(value=zero_value, quality=MetricQuality.NO_DATA)

    day_start, day_end = local_day_bounds(target_date)
    tz = timezone.get_current_timezone()

    date_prefixes = [
        (target_date + timedelta(days=offset)).isoformat() for offset in (-1, 0, 1)
    ]
    candidate_filter = Q(created_date__range=(day_start, day_end))
    for prefix in date_prefixes:
        candidate_filter |= Q(period__start__startswith=prefix)

    candidates = (
        Encounter.objects.filter(facility=facility)
        .exclude(status__in=EXCLUDED_ENCOUNTER_STATUSES)
        .filter(candidate_filter)
        .values_list("encounter_class", "period", "created_date")
    )

    counts = {"imp": 0, "amb": 0, "emer": 0, "other": 0}
    for encounter_class, period, created_date in candidates:
        resolved_date = _resolve_encounter_local_date(period, created_date, tz)
        if resolved_date != target_date:
            continue
        if encounter_class in TRACKED_ENCOUNTER_CLASSES:
            counts[encounter_class] += 1
        else:
            counts["other"] += 1

    total = sum(counts.values())
    value = {**counts, "total": total}

    if total == 0:
        has_any_encounter = (
            Encounter.objects.filter(facility=facility)
            .exclude(status__in=EXCLUDED_ENCOUNTER_STATUSES)
            .filter(
                Q(created_date__lte=day_end)
                | (
                    Q(period__start__isnull=False)
                    & ~Q(period__start="")
                    & Q(period__start__lte=day_end.isoformat())
                )
            )
            .exists()
        )
        if not has_any_encounter:
            return ComputerResult(value=value, quality=MetricQuality.NO_DATA)

    return ComputerResult(value=value, quality=MetricQuality.OK)


@register_metric("encounters_top_dx")
def compute_encounters_top_dx(
    facility: Facility,
    target_date: date,
) -> ComputerResult:
    """Aggregate top 10 ICD-10 diagnoses and chapter counts over the trailing 30 days."""
    empty_value = {
        "window_days": TRAILING_WINDOW_DAYS,
        "total": 0,
        "top_codes": [],
        "by_chapter": {},
    }
    if facility.deleted or not facility.is_active:
        return ComputerResult(value=empty_value, quality=MetricQuality.NO_DATA)

    day_start, day_end = local_day_bounds(target_date)
    window_start = day_start - timedelta(days=TRAILING_WINDOW_DAYS - 1)

    codes = (
        Condition.objects.filter(
            encounter__facility=facility,
            encounter__deleted=False,
        )
        .exclude(verification_status="entered_in_error")
        .exclude(encounter__status__in=EXCLUDED_ENCOUNTER_STATUSES)
        .annotate(effective_date=Coalesce("recorded_date", "created_date"))
        .filter(effective_date__range=(window_start, day_end))
        .values_list("code", flat=True)
    )

    code_counts: Counter[str] = Counter()
    code_displays: dict[str, str] = {}
    chapter_counts: Counter[str] = Counter()

    for code_payload in codes:
        if not isinstance(code_payload, dict):
            continue
        code_value = str(code_payload.get("code") or "").strip().upper()
        if not code_value:
            continue
        display_value = str(code_payload.get("display") or "").strip()
        code_counts[code_value] += 1
        if display_value and code_value not in code_displays:
            code_displays[code_value] = display_value
        first_char = code_value[0]
        if first_char.isalpha():
            chapter_counts[first_char] += 1

    total_count = sum(code_counts.values())
    if total_count == 0:
        return ComputerResult(value=empty_value, quality=MetricQuality.NO_DATA)

    sorted_codes = sorted(
        code_counts.items(),
        key=lambda item: (-item[1], item[0]),
    )[:TOP_DIAGNOSES_LIMIT]

    return ComputerResult(
        value={
            "window_days": TRAILING_WINDOW_DAYS,
            "total": total_count,
            "top_codes": [
                {
                    "code": code_val,
                    "display": code_displays.get(code_val, ""),
                    "count": count,
                }
                for code_val, count in sorted_codes
            ],
            "by_chapter": dict(sorted(chapter_counts.items())),
        },
        quality=MetricQuality.OK,
    )


@register_metric("token_noshow_rate")
def compute_token_noshow_rate(
    facility: Facility,
    target_date: date,
) -> ComputerResult:
    """Compute trailing 30-day no-show + cancellation rate across scheduled token bookings."""
    empty_value = {
        "rate": None,
        "numerator": 0,
        "denominator": 0,
        "noshow": 0,
        "cancelled": 0,
        "window_days": TRAILING_WINDOW_DAYS,
    }
    if facility.deleted or not facility.is_active:
        return ComputerResult(value=empty_value, quality=MetricQuality.NO_DATA)

    day_start, day_end = local_day_bounds(target_date)
    window_start = day_start - timedelta(days=TRAILING_WINDOW_DAYS - 1)

    bookings = TokenBooking.objects.filter(
        token_slot__resource__facility=facility,
        token_slot__deleted=False,
        token_slot__resource__deleted=False,
        token_slot__start_datetime__gte=window_start,
        token_slot__start_datetime__lte=day_end,
    ).exclude(status="entered_in_error")

    stats = bookings.aggregate(
        denominator=Count("id"),
        noshow=Count("id", filter=Q(status="noshow")),
        cancelled=Count(
            "id",
            filter=Q(status="cancelled")
            | (
                ~Q(status="noshow")
                & Q(
                    associated_encounter__status="cancelled",
                    associated_encounter__deleted=False,
                )
            ),
        ),
    )

    denominator = stats["denominator"] or 0
    if denominator == 0:
        return ComputerResult(value=empty_value, quality=MetricQuality.NO_DATA)

    noshow_count = stats["noshow"] or 0
    cancelled_count = stats["cancelled"] or 0
    numerator = noshow_count + cancelled_count

    return ComputerResult(
        value={
            "rate": round(numerator / denominator, 4),
            "numerator": numerator,
            "denominator": denominator,
            "noshow": noshow_count,
            "cancelled": cancelled_count,
            "window_days": TRAILING_WINDOW_DAYS,
        },
        quality=MetricQuality.OK,
    )
