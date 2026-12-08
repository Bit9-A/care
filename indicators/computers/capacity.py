import statistics
from datetime import date, datetime, time, timedelta

from django.db.models import F, Q
from django.utils import timezone

from care.emr.models.location import FacilityLocation, FacilityLocationEncounter
from care.facility.models.facility import Facility
from care.facility.models.working_hours import FacilityWorkingHours
from indicators.computers.base import ComputerResult, local_day_bounds, register_metric
from indicators.models import MetricQuality

OVERNIGHT_CHECKPOINT_HOURS = (0, 2, 4, 6)
LOS_WINDOW_30D = 30
LOS_WINDOW_90D = 90
SECONDS_PER_DAY = 86400.0
SECONDS_PER_HOUR = 3600.0
DAYS_IN_WEEK = 7
EXCLUDED_ENCOUNTER_STATUSES = ("cancelled", "entered_in_error")


def _active_beds_queryset(facility: Facility):
    return FacilityLocation.objects.filter(
        facility=facility,
        form="bd",
        status="active",
    ).exclude(operational_status="C")


def _time_diff_hours(start_time: time | None, end_time: time | None) -> float:
    if start_time is None or end_time is None or end_time <= start_time:
        return 0.0
    start_seconds = start_time.hour * 3600 + start_time.minute * 60 + start_time.second
    end_seconds = end_time.hour * 3600 + end_time.minute * 60 + end_time.second
    return (end_seconds - start_seconds) / SECONDS_PER_HOUR


@register_metric("occupancy_current")
def compute_occupancy_current(
    facility: Facility,
    target_date: date,
) -> ComputerResult:
    """Compute point-in-time active bed occupancy for a facility."""
    if facility.deleted or not facility.is_active:
        return ComputerResult(
            value={"rate": None, "occupied": 0, "total": 0},
            quality=MetricQuality.NO_DATA,
        )

    beds_qs = _active_beds_queryset(facility)
    total = beds_qs.count()
    if total == 0:
        return ComputerResult(
            value={"rate": None, "occupied": 0, "total": 0},
            quality=MetricQuality.NO_DATA,
        )

    occupied = beds_qs.filter(
        current_encounter__isnull=False,
        current_encounter__deleted=False,
    ).count()
    return ComputerResult(
        value={
            "rate": round(occupied / total, 4),
            "occupied": occupied,
            "total": total,
        },
        quality=MetricQuality.OK,
    )


@register_metric("occupancy_daily")
def compute_occupancy_daily(
    facility: Facility,
    target_date: date,
) -> ComputerResult:
    """Compute mean overnight bed occupancy across 00:00, 02:00, 04:00, and 06:00 local time."""
    if facility.deleted or not facility.is_active:
        return ComputerResult(
            value={
                "rate": None,
                "mean_occupied": 0.0,
                "total_beds": 0,
                "numerator": 0.0,
                "denominator": 0,
            },
            quality=MetricQuality.NO_DATA,
        )

    tz = timezone.get_current_timezone()
    checkpoints = [
        datetime.combine(target_date, time(hour=hour), tzinfo=tz)
        for hour in OVERNIGHT_CHECKPOINT_HOURS
    ]
    window_start = checkpoints[0]
    window_end = checkpoints[-1]

    intervals = list(
        FacilityLocationEncounter.objects.filter(
            location__facility=facility,
            location__form="bd",
            location__deleted=False,
            encounter__deleted=False,
            status__in=["active", "completed"],
            start_datetime__lte=window_end,
        )
        .exclude(encounter__status__in=EXCLUDED_ENCOUNTER_STATUSES)
        .filter(Q(end_datetime__isnull=True) | Q(end_datetime__gte=window_start))
        .values_list("location_id", "start_datetime", "end_datetime")
    )

    counts = [
        len(
            {
                location_id
                for location_id, start_dt, end_dt in intervals
                if start_dt <= cp and (end_dt is None or end_dt > cp)
            }
        )
        for cp in checkpoints
    ]
    mean_occupied = round(sum(counts) / len(checkpoints), 2)
    total_beds = _active_beds_queryset(facility).count()

    if total_beds == 0 and mean_occupied == 0:
        return ComputerResult(
            value={
                "rate": None,
                "mean_occupied": 0.0,
                "total_beds": 0,
                "numerator": 0.0,
                "denominator": 0,
            },
            quality=MetricQuality.NO_DATA,
        )

    if total_beds == 0:
        return ComputerResult(
            value={
                "rate": None,
                "mean_occupied": mean_occupied,
                "total_beds": 0,
                "numerator": mean_occupied,
                "denominator": 0,
            },
            quality=MetricQuality.PARTIAL,
        )

    return ComputerResult(
        value={
            "rate": round(mean_occupied / total_beds, 4),
            "mean_occupied": mean_occupied,
            "total_beds": total_beds,
            "numerator": mean_occupied,
            "denominator": total_beds,
        },
        quality=MetricQuality.OK,
    )


@register_metric("los_median")
def compute_los_median(
    facility: Facility,
    target_date: date,
) -> ComputerResult:
    """Compute median closed bed stay length (in days) over trailing 30d and 90d windows."""
    if facility.deleted or not facility.is_active:
        return ComputerResult(
            value={
                "median_days_30d": None,
                "median_days_90d": None,
                "sample_size_30d": 0,
                "sample_size_90d": 0,
                "total_days_30d": 0.0,
                "total_days_90d": 0.0,
            },
            quality=MetricQuality.NO_DATA,
        )

    day_start, day_end = local_day_bounds(target_date)
    start_90d = day_start - timedelta(days=LOS_WINDOW_90D - 1)
    start_30d = day_start - timedelta(days=LOS_WINDOW_30D - 1)

    rows = (
        FacilityLocationEncounter.objects.filter(
            location__facility=facility,
            location__form="bd",
            location__deleted=False,
            encounter__deleted=False,
            status__in=["active", "completed"],
            end_datetime__isnull=False,
            end_datetime__gte=F("start_datetime"),
            end_datetime__range=(start_90d, day_end),
        )
        .exclude(encounter__status__in=EXCLUDED_ENCOUNTER_STATUSES)
        .values_list("start_datetime", "end_datetime")
    )

    durations_90d: list[float] = []
    durations_30d: list[float] = []
    for start_dt, end_dt in rows:
        duration_days = (end_dt - start_dt).total_seconds() / SECONDS_PER_DAY
        durations_90d.append(duration_days)
        if end_dt >= start_30d:
            durations_30d.append(duration_days)

    n30 = len(durations_30d)
    n90 = len(durations_90d)

    value = {
        "median_days_30d": round(statistics.median(durations_30d), 2) if n30 else None,
        "median_days_90d": round(statistics.median(durations_90d), 2) if n90 else None,
        "sample_size_30d": n30,
        "sample_size_90d": n90,
        "total_days_30d": round(sum(durations_30d), 2),
        "total_days_90d": round(sum(durations_90d), 2),
    }

    if n30 == 0 and n90 == 0:
        quality = MetricQuality.NO_DATA
    elif n30 == 0:
        quality = MetricQuality.PARTIAL
    else:
        quality = MetricQuality.OK

    return ComputerResult(value=value, quality=quality)


@register_metric("hours_coverage")
def compute_hours_coverage(
    facility: Facility,
    target_date: date,
) -> ComputerResult:
    """Compute weekly and target-date operating hours from FacilityWorkingHours."""
    empty_value = {
        "hours_per_week": 0.0,
        "is_24_hours": False,
        "has_24h_days": False,
        "days_open": 0,
        "days_closed": 0,
        "days_configured": 0,
        "hours_on_date": 0.0,
    }
    if facility.deleted or not facility.is_active:
        return ComputerResult(value=empty_value, quality=MetricQuality.NO_DATA)

    rows = list(
        FacilityWorkingHours.objects.filter(
            facility=facility,
            facility__deleted=False,
            facility__is_active=True,
        )
    )
    if not rows:
        return ComputerResult(value=empty_value, quality=MetricQuality.NO_DATA)

    hours_per_week = 0.0
    days_open = 0
    days_closed = 0
    full_24h_days = 0
    hours_on_date = 0.0
    target_weekday = target_date.weekday()

    for row in rows:
        if row.is_closed:
            day_hours = 0.0
            days_closed += 1
        elif row.is_24_hours:
            day_hours = 24.0
            days_open += 1
            full_24h_days += 1
        else:
            day_hours = _time_diff_hours(
                row.open_time, row.close_time
            ) + _time_diff_hours(row.open_time_2, row.close_time_2)
            if day_hours > 0:
                days_open += 1
            else:
                days_closed += 1

        hours_per_week += day_hours
        if row.day_of_week == target_weekday:
            hours_on_date = day_hours

    days_configured = len(rows)
    value = {
        "hours_per_week": round(hours_per_week, 2),
        "is_24_hours": days_configured == DAYS_IN_WEEK
        and full_24h_days == DAYS_IN_WEEK,
        "has_24h_days": full_24h_days > 0,
        "days_open": days_open,
        "days_closed": days_closed,
        "days_configured": days_configured,
        "hours_on_date": round(hours_on_date, 2),
    }
    quality = (
        MetricQuality.PARTIAL if days_configured < DAYS_IN_WEEK else MetricQuality.OK
    )
    return ComputerResult(value=value, quality=quality)
