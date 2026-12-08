import math
from collections import defaultdict
from datetime import date

from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from care.facility.models.facility import Facility
from indicators.api.rollup import (
    RADAR_METRIC_CONFIG,
    extract_radar_score,
    radar_breaches_threshold,
    rollup_snapshots,
)
from indicators.api.scoping import (
    get_visible_facilities,
    parse_date_range,
    parse_iso_date,
    parse_metric_key,
    parse_metric_keys,
    resolve_facility,
    resolve_organization,
    scope_facilities,
)
from indicators.api.serializers import (
    IndicatorRadarResponseSerializer,
    IndicatorRollupResponseSerializer,
    IndicatorSummaryResponseSerializer,
    IndicatorTimeseriesResponseSerializer,
)
from indicators.computers.base import ERROR_SENTINEL
from indicators.models import MetricQuality, MetricSnapshot

DEFAULT_RADAR_HORIZON = 14
MIN_RADAR_HORIZON = 1
MAX_RADAR_HORIZON = 365
DEFAULT_RADAR_LIMIT = 50
MIN_RADAR_LIMIT = 1
MAX_RADAR_LIMIT = 200
ROLLUP_CHUNK_SIZE = 1000


def _serialize_facility_ref(facility: Facility) -> dict:
    geo_org = facility.geo_organization
    return {
        "facility": str(facility.external_id),
        "facility_name": facility.name,
        "geo_organization": str(geo_org.external_id) if geo_org else None,
        "geo_organization_name": geo_org.name if geo_org else None,
    }


def _sanitize_snapshot_value(value):
    if isinstance(value, dict) and "error" in value:
        return {"error": ERROR_SENTINEL}
    return value


def _parse_bounded_int(
    raw_value: str | None,
    *,
    param_name: str,
    default: int,
    min_value: int,
    max_value: int,
    clamp: bool = False,
) -> int:
    if raw_value is None or not str(raw_value).strip():
        return default
    try:
        parsed = int(str(raw_value).strip())
    except ValueError as exc:
        msg = f"Invalid integer value '{raw_value}' for '{param_name}'."
        raise ValidationError({param_name: msg}) from exc
    if clamp:
        return max(min_value, min(parsed, max_value))
    if parsed < min_value or parsed > max_value:
        msg = f"'{param_name}' must be between {min_value} and {max_value}."
        raise ValidationError({param_name: msg})
    return parsed


def _parse_optional_float(raw_value: str | None, param_name: str) -> float | None:
    if raw_value is None or not str(raw_value).strip():
        return None
    try:
        parsed = float(str(raw_value).strip())
    except ValueError as exc:
        msg = f"Invalid numeric value '{raw_value}' for '{param_name}'."
        raise ValidationError({param_name: msg}) from exc
    if not math.isfinite(parsed):
        msg = f"'{param_name}' must be a finite number."
        raise ValidationError({param_name: msg})
    return parsed


class IndicatorSummaryView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Latest indicator snapshots per visible facility",
        parameters=[
            OpenApiParameter("date", OpenApiTypes.DATE, OpenApiParameter.QUERY),
            OpenApiParameter("org", OpenApiTypes.UUID, OpenApiParameter.QUERY),
            OpenApiParameter("asics", OpenApiTypes.STR, OpenApiParameter.QUERY),
            OpenApiParameter("facility", OpenApiTypes.STR, OpenApiParameter.QUERY),
            OpenApiParameter("keys", OpenApiTypes.STR, OpenApiParameter.QUERY),
        ],
        responses={200: IndicatorSummaryResponseSerializer},
    )
    def get(self, request):
        target_date = parse_iso_date(request.query_params.get("date"), "date")
        effective_date = target_date or timezone.localdate()
        selected_keys = parse_metric_keys(request.query_params.get("keys"))
        facilities_qs = scope_facilities(
            request.user,
            org=request.query_params.get("org"),
            asics=request.query_params.get("asics"),
            facility=request.query_params.get("facility"),
        ).order_by("name", "id")

        facilities = list(facilities_qs)

        snapshots_qs = MetricSnapshot.objects.filter(
            facility_id__in=facilities_qs.values("pk"),
            facility__deleted=False,
            facility__is_active=True,
            date__lte=effective_date,
        ).select_related("facility", "facility__geo_organization")

        if selected_keys is not None:
            snapshots_qs = snapshots_qs.filter(key__in=selected_keys)

        latest_snapshots = list(
            snapshots_qs.order_by("facility_id", "key", "-date").distinct(
                "facility_id", "key"
            )
        )

        results = [
            {
                **_serialize_facility_ref(snapshot.facility),
                "date": snapshot.date.isoformat(),
                "key": snapshot.key,
                "value": _sanitize_snapshot_value(snapshot.value),
                "quality": snapshot.quality,
            }
            for snapshot in latest_snapshots
        ]

        as_of_date = target_date or (
            max((s.date for s in latest_snapshots), default=effective_date)
        )

        return Response(
            {
                "as_of": as_of_date.isoformat(),
                "count": len(results),
                "facilities_count": len(facilities),
                "facilities": [_serialize_facility_ref(fac) for fac in facilities],
                "results": results,
            }
        )


class IndicatorTimeseriesView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Daily trend for one facility and metric key",
        parameters=[
            OpenApiParameter(
                "facility", OpenApiTypes.STR, OpenApiParameter.QUERY, required=True
            ),
            OpenApiParameter(
                "key", OpenApiTypes.STR, OpenApiParameter.QUERY, required=True
            ),
            OpenApiParameter("from", OpenApiTypes.DATE, OpenApiParameter.QUERY),
            OpenApiParameter("to", OpenApiTypes.DATE, OpenApiParameter.QUERY),
        ],
        responses={200: IndicatorTimeseriesResponseSerializer},
    )
    def get(self, request):
        visible = get_visible_facilities(request.user)
        facility = resolve_facility(visible, request.query_params.get("facility"))
        key = parse_metric_key(request.query_params.get("key"))
        from_date, to_date = parse_date_range(
            request.query_params.get("from"),
            request.query_params.get("to"),
        )

        snapshots = (
            MetricSnapshot.objects.filter(
                facility=facility,
                facility__deleted=False,
                facility__is_active=True,
                key=key,
                date__range=(from_date, to_date),
            )
            .order_by("date")
            .values("date", "value", "quality")
        )

        points = [
            {
                "date": row["date"].isoformat(),
                "value": _sanitize_snapshot_value(row["value"]),
                "quality": row["quality"],
            }
            for row in snapshots
        ]

        return Response(
            {
                "facility": str(facility.external_id),
                "facility_name": facility.name,
                "key": key,
                "from": from_date.isoformat(),
                "to": to_date.isoformat(),
                "points": points,
            }
        )


class IndicatorRollupView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Organization/ASIC rollup summing numerators and denominators",
        parameters=[
            OpenApiParameter(
                "org", OpenApiTypes.UUID, OpenApiParameter.QUERY, required=True
            ),
            OpenApiParameter(
                "key", OpenApiTypes.STR, OpenApiParameter.QUERY, required=True
            ),
            OpenApiParameter("from", OpenApiTypes.DATE, OpenApiParameter.QUERY),
            OpenApiParameter("to", OpenApiTypes.DATE, OpenApiParameter.QUERY),
        ],
        responses={200: IndicatorRollupResponseSerializer},
    )
    def get(self, request):
        org = resolve_organization(request.user, request.query_params.get("org"))
        key = parse_metric_key(request.query_params.get("key"))
        from_date, to_date = parse_date_range(
            request.query_params.get("from"),
            request.query_params.get("to"),
        )

        scoped_facilities = get_visible_facilities(request.user).filter(
            geo_organization_cache__overlap=[org.id]
        )
        total_facilities = scoped_facilities.count()

        snapshots_by_date: dict[date, list[MetricSnapshot]] = defaultdict(list)
        if total_facilities > 0:
            snapshots = (
                MetricSnapshot.objects.filter(
                    facility_id__in=scoped_facilities.values("pk"),
                    facility__deleted=False,
                    facility__is_active=True,
                    key=key,
                    date__range=(from_date, to_date),
                )
                .only("date", "value", "quality")
                .order_by("date", "facility_id")
                .iterator(chunk_size=ROLLUP_CHUNK_SIZE)
            )
            for snapshot in snapshots:
                snapshots_by_date[snapshot.date].append(snapshot)

        points = []
        for snap_date in sorted(snapshots_by_date.keys()):
            rolled = rollup_snapshots(
                key,
                snapshots_by_date[snap_date],
                total_facilities,
            )
            points.append(
                {
                    "date": snap_date.isoformat(),
                    **rolled,
                }
            )

        return Response(
            {
                "org": str(org.external_id),
                "org_name": org.name,
                "key": key,
                "from": from_date.isoformat(),
                "to": to_date.isoformat(),
                "total_facilities": total_facilities,
                "points": points,
            }
        )


class IndicatorRadarView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Facilities breaching an indicator threshold, ordered worst first",
        parameters=[
            OpenApiParameter(
                "key", OpenApiTypes.STR, OpenApiParameter.QUERY, required=True
            ),
            OpenApiParameter("date", OpenApiTypes.DATE, OpenApiParameter.QUERY),
            OpenApiParameter("org", OpenApiTypes.UUID, OpenApiParameter.QUERY),
            OpenApiParameter("asics", OpenApiTypes.STR, OpenApiParameter.QUERY),
            OpenApiParameter("horizon", OpenApiTypes.INT, OpenApiParameter.QUERY),
            OpenApiParameter("threshold", OpenApiTypes.FLOAT, OpenApiParameter.QUERY),
            OpenApiParameter("limit", OpenApiTypes.INT, OpenApiParameter.QUERY),
        ],
        responses={200: IndicatorRadarResponseSerializer},
    )
    def get(self, request):
        key = parse_metric_key(request.query_params.get("key"))
        target_date = parse_iso_date(request.query_params.get("date"), "date")
        effective_date = target_date or timezone.localdate()
        horizon = _parse_bounded_int(
            request.query_params.get("horizon"),
            param_name="horizon",
            default=DEFAULT_RADAR_HORIZON,
            min_value=MIN_RADAR_HORIZON,
            max_value=MAX_RADAR_HORIZON,
            clamp=False,
        )
        limit = _parse_bounded_int(
            request.query_params.get("limit"),
            param_name="limit",
            default=DEFAULT_RADAR_LIMIT,
            min_value=MIN_RADAR_LIMIT,
            max_value=MAX_RADAR_LIMIT,
            clamp=True,
        )
        config = RADAR_METRIC_CONFIG[key]
        threshold_override = _parse_optional_float(
            request.query_params.get("threshold"),
            "threshold",
        )
        threshold = (
            config.default_threshold
            if threshold_override is None
            else threshold_override
        )

        facilities_qs = scope_facilities(
            request.user,
            org=request.query_params.get("org"),
            asics=request.query_params.get("asics"),
        )

        # Select the true latest snapshot per facility (including NO_DATA) so an older
        # breach is never resurrected when the latest snapshot is NO_DATA.
        latest_snapshots = list(
            MetricSnapshot.objects.filter(
                facility_id__in=facilities_qs.values("pk"),
                facility__deleted=False,
                facility__is_active=True,
                key=key,
                date__lte=effective_date,
            )
            .select_related("facility", "facility__geo_organization")
            .order_by("facility_id", "-date")
            .distinct("facility_id")
        )

        breaching: list[tuple[float, str, dict]] = []
        for snapshot in latest_snapshots:
            if snapshot.quality == MetricQuality.NO_DATA:
                continue
            score = extract_radar_score(key, snapshot.value)
            if score is None:
                continue
            if not radar_breaches_threshold(key, score, threshold):
                continue
            breaching.append(
                (
                    score,
                    snapshot.facility.name.lower(),
                    {
                        **_serialize_facility_ref(snapshot.facility),
                        "date": snapshot.date.isoformat(),
                        "key": snapshot.key,
                        "score": score,
                        "value": snapshot.value,
                        "quality": snapshot.quality,
                    },
                )
            )

        if config.higher_is_worse:
            breaching.sort(key=lambda item: (-item[0], item[1]))
        else:
            breaching.sort(key=lambda item: (item[0], item[1]))

        results = [item[2] for item in breaching[:limit]]
        response_date = target_date or (
            max((s.date for s in latest_snapshots), default=effective_date)
        )

        return Response(
            {
                "key": key,
                "date": response_date.isoformat(),
                "horizon": horizon,
                "threshold": threshold,
                "count": len(results),
                "results": results,
            }
        )
