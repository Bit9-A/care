from collections import Counter
from dataclasses import dataclass
from typing import Any

from indicators.computers.clinical import TOP_DIAGNOSES_LIMIT, TRAILING_WINDOW_DAYS
from indicators.computers.operations import (
    BUCKET_PRIORITY,
    ROTATION_LEVELS,
    STOCKOUT_HORIZON_DAYS,
)
from indicators.models import MetricQuality, MetricSnapshot


@dataclass(frozen=True, slots=True)
class RadarMetricConfig:
    """Scoring and threshold semantics for radar breach detection."""

    score_field: str
    default_threshold: float
    higher_is_worse: bool = True


RADAR_METRIC_CONFIG: dict[str, RadarMetricConfig] = {
    "occupancy_current": RadarMetricConfig("rate", 0.85, higher_is_worse=True),
    "occupancy_daily": RadarMetricConfig("rate", 0.85, higher_is_worse=True),
    "los_median": RadarMetricConfig("median_days_30d", 7.0, higher_is_worse=True),
    "hours_coverage": RadarMetricConfig("hours_per_week", 40.0, higher_is_worse=False),
    "encounters_day": RadarMetricConfig("total", 1.0, higher_is_worse=True),
    "encounters_top_dx": RadarMetricConfig("total", 1.0, higher_is_worse=True),
    "token_noshow_rate": RadarMetricConfig("rate", 0.2, higher_is_worse=True),
    "stockout_risk": RadarMetricConfig("at_risk_count", 1.0, higher_is_worse=True),
    "expiry_risk": RadarMetricConfig("expiry_risk_units", 1.0, higher_is_worse=True),
    "resource_requests_open": RadarMetricConfig("total", 1.0, higher_is_worse=True),
    "staff_active": RadarMetricConfig("total", 5.0, higher_is_worse=False),
}


def extract_radar_score(key: str, value: dict[str, Any]) -> float | None:
    """Extract the numeric radar score for a snapshot payload, or None if unavailable."""
    if not isinstance(value, dict) or "error" in value:
        return None
    config = RADAR_METRIC_CONFIG[key]
    raw = value.get(config.score_field)
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def radar_breaches_threshold(key: str, score: float, threshold: float) -> bool:
    """Return True when a facility score breaches the metric threshold."""
    config = RADAR_METRIC_CONFIG[key]
    if config.higher_is_worse:
        return score >= threshold
    return score < threshold


def _rollup_occupancy_current(values: list[dict[str, Any]]) -> dict[str, Any]:
    occupied = sum(int(v.get("occupied") or 0) for v in values)
    total = sum(int(v.get("total") or 0) for v in values)
    rate = round(occupied / total, 4) if total > 0 else None
    return {
        "rate": rate,
        "occupied": occupied,
        "total": total,
        "numerator": occupied,
        "denominator": total,
    }


def _rollup_occupancy_daily(values: list[dict[str, Any]]) -> dict[str, Any]:
    numerator = round(
        sum(float(v.get("numerator", v.get("mean_occupied", 0)) or 0) for v in values),
        2,
    )
    denominator = sum(
        int(v.get("denominator", v.get("total_beds", 0)) or 0) for v in values
    )
    rate = round(numerator / denominator, 4) if denominator > 0 else None
    return {
        "rate": rate,
        "mean_occupied": numerator,
        "total_beds": denominator,
        "numerator": numerator,
        "denominator": denominator,
    }


def _rollup_token_noshow_rate(values: list[dict[str, Any]]) -> dict[str, Any]:
    noshow = sum(int(v.get("noshow") or 0) for v in values)
    cancelled = sum(int(v.get("cancelled") or 0) for v in values)
    numerator = sum(int(v.get("numerator") or 0) for v in values)
    denominator = sum(int(v.get("denominator") or 0) for v in values)
    rate = round(numerator / denominator, 4) if denominator > 0 else None
    return {
        "rate": rate,
        "numerator": numerator,
        "denominator": denominator,
        "noshow": noshow,
        "cancelled": cancelled,
        "window_days": TRAILING_WINDOW_DAYS,
    }


def _rollup_stockout_risk(values: list[dict[str, Any]]) -> dict[str, Any]:
    numerator = sum(
        int(v.get("numerator", v.get("at_risk_count", 0)) or 0) for v in values
    )
    denominator = sum(
        int(v.get("denominator", v.get("total_items", 0)) or 0) for v in values
    )
    at_risk_products = sum(int(v.get("at_risk_products") or 0) for v in values)
    by_rotation = dict.fromkeys(ROTATION_LEVELS, 0)
    at_risk_by_rotation = dict.fromkeys(ROTATION_LEVELS, 0)

    for v in values:
        for level, count in (v.get("by_rotation_level") or {}).items():
            by_rotation[level] = by_rotation.get(level, 0) + int(count or 0)
        for level, count in (v.get("at_risk_by_rotation_level") or {}).items():
            at_risk_by_rotation[level] = at_risk_by_rotation.get(level, 0) + int(
                count or 0
            )

    rate = round(numerator / denominator, 4) if denominator > 0 else None
    return {
        "horizon_days": STOCKOUT_HORIZON_DAYS,
        "at_risk_count": numerator,
        "at_risk_products": at_risk_products,
        "total_items": denominator,
        "numerator": numerator,
        "denominator": denominator,
        "rate": rate,
        "by_rotation_level": by_rotation,
        "at_risk_by_rotation_level": at_risk_by_rotation,
        "truncated": any(bool(v.get("truncated")) for v in values),
    }


def _rollup_expiry_risk(values: list[dict[str, Any]]) -> dict[str, Any]:
    numerator = round(
        sum(
            float(v.get("numerator", v.get("expiry_risk_units", 0)) or 0)
            for v in values
        ),
        2,
    )
    denominator = round(
        sum(float(v.get("denominator", v.get("total_units", 0)) or 0) for v in values),
        2,
    )
    items_at_risk = sum(int(v.get("items_at_risk") or 0) for v in values)
    total_items = sum(int(v.get("total_items") or 0) for v in values)
    rate = round(numerator / denominator, 4) if denominator > 0 else None
    return {
        "expiry_risk_units": numerator,
        "items_at_risk": items_at_risk,
        "total_items": total_items,
        "total_units": denominator,
        "numerator": numerator,
        "denominator": denominator,
        "rate": rate,
        "truncated": any(bool(v.get("truncated")) for v in values),
    }


def _rollup_los_median(values: list[dict[str, Any]]) -> dict[str, Any]:
    total_days_30d = round(sum(float(v.get("total_days_30d") or 0) for v in values), 2)
    sample_size_30d = sum(int(v.get("sample_size_30d") or 0) for v in values)
    total_days_90d = round(sum(float(v.get("total_days_90d") or 0) for v in values), 2)
    sample_size_90d = sum(int(v.get("sample_size_90d") or 0) for v in values)
    weighted_30d = (
        round(total_days_30d / sample_size_30d, 2) if sample_size_30d > 0 else None
    )
    weighted_90d = (
        round(total_days_90d / sample_size_90d, 2) if sample_size_90d > 0 else None
    )
    return {
        "weighted_mean_days_30d": weighted_30d,
        "weighted_mean_days_90d": weighted_90d,
        "sample_size_30d": sample_size_30d,
        "sample_size_90d": sample_size_90d,
        "total_days_30d": total_days_30d,
        "total_days_90d": total_days_90d,
    }


def _rollup_encounters_day(values: list[dict[str, Any]]) -> dict[str, Any]:
    imp = sum(int(v.get("imp") or 0) for v in values)
    amb = sum(int(v.get("amb") or 0) for v in values)
    emer = sum(int(v.get("emer") or 0) for v in values)
    other = sum(int(v.get("other") or 0) for v in values)
    total = sum(int(v.get("total") or 0) for v in values)
    return {
        "imp": imp,
        "amb": amb,
        "emer": emer,
        "other": other,
        "total": total,
    }


def _rollup_encounters_top_dx(values: list[dict[str, Any]]) -> dict[str, Any]:
    total = sum(int(v.get("total") or 0) for v in values)
    code_counts: Counter[str] = Counter()
    code_displays: dict[str, str] = {}
    chapter_counts: Counter[str] = Counter()

    for v in values:
        for entry in v.get("top_codes") or []:
            code = str(entry.get("code") or "").strip()
            if not code:
                continue
            code_counts[code] += int(entry.get("count") or 0)
            display = str(entry.get("display") or "").strip()
            if display and code not in code_displays:
                code_displays[code] = display
        for chapter, count in (v.get("by_chapter") or {}).items():
            chapter_counts[str(chapter)] += int(count or 0)

    sorted_codes = sorted(code_counts.items(), key=lambda item: (-item[1], item[0]))[
        :TOP_DIAGNOSES_LIMIT
    ]
    return {
        "window_days": TRAILING_WINDOW_DAYS,
        "total": total,
        "top_codes": [
            {
                "code": code,
                "display": code_displays.get(code, ""),
                "count": count,
            }
            for code, count in sorted_codes
        ],
        "by_chapter": dict(sorted(chapter_counts.items())),
    }


def _rollup_resource_requests_open(values: list[dict[str, Any]]) -> dict[str, Any]:
    total = sum(int(v.get("total") or 0) for v in values)
    pending = sum(int(v.get("pending") or 0) for v in values)
    approved_unassigned = sum(int(v.get("approved_unassigned") or 0) for v in values)
    emergency = sum(int(v.get("emergency") or 0) for v in values)
    by_category: Counter[str] = Counter()
    for v in values:
        for cat, count in (v.get("by_category") or {}).items():
            by_category[str(cat)] += int(count or 0)
    return {
        "total": total,
        "pending": pending,
        "approved_unassigned": approved_unassigned,
        "emergency": emergency,
        "by_category": dict(sorted(by_category.items())),
    }


def _rollup_staff_active(values: list[dict[str, Any]]) -> dict[str, Any]:
    total = sum(int(v.get("total") or 0) for v in values)
    by_bucket = dict.fromkeys(BUCKET_PRIORITY, 0)
    by_role: Counter[str] = Counter()
    for v in values:
        for bucket, count in (v.get("by_bucket") or {}).items():
            by_bucket[bucket] = by_bucket.get(bucket, 0) + int(count or 0)
        for role, count in (v.get("by_role") or {}).items():
            by_role[str(role)] += int(count or 0)
    return {
        "total": total,
        "by_bucket": by_bucket,
        "by_role": dict(sorted(by_role.items())),
    }


def _rollup_hours_coverage(values: list[dict[str, Any]]) -> dict[str, Any]:
    reporting_count = len(values)
    hours_per_week = round(sum(float(v.get("hours_per_week") or 0) for v in values), 2)
    days_open = sum(int(v.get("days_open") or 0) for v in values)
    days_closed = sum(int(v.get("days_closed") or 0) for v in values)
    days_configured = sum(int(v.get("days_configured") or 0) for v in values)
    hours_on_date = round(sum(float(v.get("hours_on_date") or 0) for v in values), 2)
    facilities_24_hours = sum(1 for v in values if v.get("is_24_hours"))
    mean_hours_per_week = (
        round(hours_per_week / reporting_count, 2) if reporting_count > 0 else None
    )
    return {
        "hours_per_week": hours_per_week,
        "mean_hours_per_week": mean_hours_per_week,
        "facilities_24_hours": facilities_24_hours,
        "days_open": days_open,
        "days_closed": days_closed,
        "days_configured": days_configured,
        "hours_on_date": hours_on_date,
    }


ROLLUP_AGGREGATORS = {
    "occupancy_current": _rollup_occupancy_current,
    "occupancy_daily": _rollup_occupancy_daily,
    "token_noshow_rate": _rollup_token_noshow_rate,
    "stockout_risk": _rollup_stockout_risk,
    "expiry_risk": _rollup_expiry_risk,
    "los_median": _rollup_los_median,
    "encounters_day": _rollup_encounters_day,
    "encounters_top_dx": _rollup_encounters_top_dx,
    "resource_requests_open": _rollup_resource_requests_open,
    "staff_active": _rollup_staff_active,
    "hours_coverage": _rollup_hours_coverage,
}


def rollup_snapshots(
    key: str,
    snapshots: list[MetricSnapshot],
    total_facilities: int,
) -> dict[str, Any]:
    """Aggregate one date's snapshots across facilities by summing numerators and denominators."""
    reporting = [s for s in snapshots if s.quality != MetricQuality.NO_DATA]
    valid_values = [
        s.value
        for s in reporting
        if isinstance(s.value, dict) and "error" not in s.value
    ]

    reporting_facilities = len(valid_values)
    no_data_facilities = max(total_facilities - reporting_facilities, 0)
    has_partial = any(s.quality == MetricQuality.PARTIAL for s in reporting)

    if reporting_facilities == 0:
        quality = MetricQuality.PARTIAL if has_partial else MetricQuality.NO_DATA
    elif has_partial or reporting_facilities < total_facilities:
        quality = MetricQuality.PARTIAL
    else:
        quality = MetricQuality.OK

    aggregator = ROLLUP_AGGREGATORS[key]
    value = aggregator(valid_values)

    return {
        "value": value,
        "quality": quality,
        "reporting_facilities": reporting_facilities,
        "no_data_facilities": no_data_facilities,
    }
