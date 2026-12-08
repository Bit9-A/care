from collections import Counter, defaultdict
from datetime import date

from django.db.models import Count, F, Q

from care.emr.models.inventory_item import InventoryItem
from care.emr.models.organization import FacilityOrganizationUser
from care.emr.models.resource_request import ResourceRequest
from care.emr.services.inventory_analytics import (
    DEFAULT_ROTATION_WINDOW,
    build_rotation_context,
    compute_item_analytics,
)
from care.facility.models.facility import Facility
from care.security.roles.role import (
    ADMIN_ROLE,
    ADMINISTRATOR,
    DOCTOR_ROLE,
    FACILITY_ADMIN_ROLE,
    NURSE_ROLE,
    PHARMACIST_ROLE,
    STAFF_ROLE,
    VOLUNTEER_ROLE,
)
from indicators.computers.base import ComputerResult, register_metric
from indicators.models import MetricQuality

MAX_INVENTORY_ITEMS = 500
STOCKOUT_HORIZON_DAYS = 14
ROTATION_LEVELS = ("high", "medium", "low", "no_data")

ROLE_BUCKET_MAP: dict[str, str] = {
    DOCTOR_ROLE.name: "doctor",
    NURSE_ROLE.name: "nurse",
    PHARMACIST_ROLE.name: "pharmacist",
    FACILITY_ADMIN_ROLE.name: "admin",
    ADMIN_ROLE.name: "admin",
    ADMINISTRATOR.name: "admin",
    STAFF_ROLE.name: "staff",
    VOLUNTEER_ROLE.name: "volunteer",
}

BUCKET_PRIORITY: tuple[str, ...] = (
    "doctor",
    "nurse",
    "pharmacist",
    "admin",
    "staff",
    "volunteer",
    "other",
)
BUCKET_RANK: dict[str, int] = {
    bucket: idx for idx, bucket in enumerate(BUCKET_PRIORITY)
}


def _collect_inventory_analytics(
    facility: Facility,
    *,
    order_by: tuple = ("net_content", "product__expiration_date", "id"),
) -> tuple[list[tuple[InventoryItem, dict]], bool]:
    """Fetch up to MAX_INVENTORY_ITEMS active inventory lots and enrich them via inventory_analytics."""
    items = list(
        InventoryItem.objects.filter(
            location__facility=facility,
            location__deleted=False,
            product__deleted=False,
            product__product_knowledge__deleted=False,
            status="active",
            net_content__gt=0,
        )
        .select_related("product", "product__product_knowledge", "location")
        .order_by(*order_by)[: MAX_INVENTORY_ITEMS + 1]
    )
    truncated = len(items) > MAX_INVENTORY_ITEMS
    if truncated:
        items = items[:MAX_INVENTORY_ITEMS]

    by_location: dict[int, list[InventoryItem]] = defaultdict(list)
    for item in items:
        by_location[item.location_id].append(item)

    enriched: list[tuple[InventoryItem, dict]] = []
    for loc_items in by_location.values():
        location = loc_items[0].location
        pk_ids = sorted({item.product.product_knowledge_id for item in loc_items})
        pk_metrics = build_rotation_context(
            location=location,
            product_knowledge_ids=pk_ids,
            window_days=DEFAULT_ROTATION_WINDOW,
            include_children=False,
        )
        for item in loc_items:
            analytics = compute_item_analytics(
                item,
                pk_metrics.get(item.product.product_knowledge_id),
            )
            enriched.append((item, analytics))

    return enriched, truncated


@register_metric("stockout_risk")
def compute_stockout_risk(
    facility: Facility,
    target_date: date,
) -> ComputerResult:
    """Count active inventory lots projected to stock out within 14 days."""
    empty_rotation = dict.fromkeys(ROTATION_LEVELS, 0)
    empty_value = {
        "horizon_days": STOCKOUT_HORIZON_DAYS,
        "at_risk_count": 0,
        "at_risk_products": 0,
        "total_items": 0,
        "numerator": 0,
        "denominator": 0,
        "rate": None,
        "by_rotation_level": dict(empty_rotation),
        "at_risk_by_rotation_level": dict(empty_rotation),
        "truncated": False,
    }
    if facility.deleted or not facility.is_active:
        return ComputerResult(value=empty_value, quality=MetricQuality.NO_DATA)

    results, truncated = _collect_inventory_analytics(facility)
    if not results:
        return ComputerResult(value=empty_value, quality=MetricQuality.NO_DATA)

    by_rotation_level = dict(empty_rotation)
    at_risk_by_rotation_level = dict(empty_rotation)
    at_risk_count = 0
    at_risk_products: set[int] = set()

    for item, analytics in results:
        rotation = analytics.get("rotation_level", "no_data")
        by_rotation_level[rotation] = by_rotation_level.get(rotation, 0) + 1

        days_of_stock = analytics.get("days_of_stock")
        if days_of_stock is not None and days_of_stock <= STOCKOUT_HORIZON_DAYS:
            at_risk_count += 1
            at_risk_products.add(item.product.product_knowledge_id)
            at_risk_by_rotation_level[rotation] = (
                at_risk_by_rotation_level.get(rotation, 0) + 1
            )

    total_items = len(results)
    quality = MetricQuality.PARTIAL if truncated else MetricQuality.OK
    return ComputerResult(
        value={
            "horizon_days": STOCKOUT_HORIZON_DAYS,
            "at_risk_count": at_risk_count,
            "at_risk_products": len(at_risk_products),
            "total_items": total_items,
            "numerator": at_risk_count,
            "denominator": total_items,
            "rate": round(at_risk_count / total_items, 4),
            "by_rotation_level": by_rotation_level,
            "at_risk_by_rotation_level": at_risk_by_rotation_level,
            "truncated": truncated,
        },
        quality=quality,
    )


@register_metric("expiry_risk")
def compute_expiry_risk(
    facility: Facility,
    target_date: date,
) -> ComputerResult:
    """Aggregate projected units at risk of expiring before consumption."""
    empty_value = {
        "expiry_risk_units": 0.0,
        "items_at_risk": 0,
        "total_items": 0,
        "total_units": 0.0,
        "numerator": 0.0,
        "denominator": 0.0,
        "rate": None,
        "truncated": False,
    }
    if facility.deleted or not facility.is_active:
        return ComputerResult(value=empty_value, quality=MetricQuality.NO_DATA)

    results, truncated = _collect_inventory_analytics(
        facility,
        order_by=(
            F("product__expiration_date").asc(nulls_last=True),
            "-net_content",
            "id",
        ),
    )
    if not results:
        return ComputerResult(value=empty_value, quality=MetricQuality.NO_DATA)

    total_risk_units = 0.0
    items_at_risk = 0
    total_units = 0.0

    for item, analytics in results:
        risk_units = float(analytics.get("expiry_risk_units") or 0.0)
        total_risk_units += risk_units
        if risk_units > 0:
            items_at_risk += 1
        total_units += float(item.net_content or 0.0)

    total_risk_units = round(total_risk_units, 2)
    total_units = round(total_units, 2)
    rate = round(total_risk_units / total_units, 4) if total_units > 0 else None
    quality = MetricQuality.PARTIAL if truncated else MetricQuality.OK

    return ComputerResult(
        value={
            "expiry_risk_units": total_risk_units,
            "items_at_risk": items_at_risk,
            "total_items": len(results),
            "total_units": total_units,
            "numerator": total_risk_units,
            "denominator": total_units,
            "rate": rate,
            "truncated": truncated,
        },
        quality=quality,
    )


@register_metric("resource_requests_open")
def compute_resource_requests_open(
    facility: Facility,
    target_date: date,
) -> ComputerResult:
    """Count open (pending or approved-unassigned) resource requests originating from the facility."""
    empty_value = {
        "total": 0,
        "pending": 0,
        "approved_unassigned": 0,
        "emergency": 0,
        "by_category": {},
    }
    if facility.deleted or not facility.is_active:
        return ComputerResult(value=empty_value, quality=MetricQuality.NO_DATA)

    open_qs = ResourceRequest.objects.filter(origin_facility=facility).filter(
        Q(status="pending") | Q(status="approved", assigned_facility__isnull=True)
    )
    agg = open_qs.aggregate(
        total=Count("id"),
        pending=Count("id", filter=Q(status="pending")),
        approved_unassigned=Count(
            "id",
            filter=Q(status="approved", assigned_facility__isnull=True),
        ),
        emergency=Count("id", filter=Q(emergency=True)),
    )

    by_category: Counter[str] = Counter()
    for row in open_qs.values("category").annotate(count=Count("id")):
        by_category[row["category"] or "unknown"] += row["count"]

    total = agg["total"] or 0
    value = {
        "total": total,
        "pending": agg["pending"] or 0,
        "approved_unassigned": agg["approved_unassigned"] or 0,
        "emergency": agg["emergency"] or 0,
        "by_category": dict(sorted(by_category.items())),
    }

    if (
        total == 0
        and not ResourceRequest.objects.filter(origin_facility=facility).exists()
    ):
        return ComputerResult(value=value, quality=MetricQuality.NO_DATA)

    return ComputerResult(value=value, quality=MetricQuality.OK)


@register_metric("staff_active")
def compute_staff_active(
    facility: Facility,
    target_date: date,
) -> ComputerResult:
    """Count active non-service staff users assigned to facility organizations, deduplicated per user."""
    empty_buckets = dict.fromkeys(BUCKET_PRIORITY, 0)
    empty_value = {
        "total": 0,
        "by_bucket": dict(empty_buckets),
        "by_role": {},
    }
    if facility.deleted or not facility.is_active:
        return ComputerResult(value=empty_value, quality=MetricQuality.NO_DATA)

    memberships = (
        FacilityOrganizationUser.objects.filter(
            organization__facility=facility,
            organization__deleted=False,
            user__is_active=True,
            user__deleted=False,
            user__is_service_account=False,
        )
        .select_related("role")
        .values_list("user_id", "role__name")
    )

    user_roles: dict[int, list[tuple[str, str]]] = defaultdict(list)
    for user_id, role_name in memberships:
        normalized_role = role_name or "Unknown"
        bucket = ROLE_BUCKET_MAP.get(normalized_role, "other")
        user_roles[user_id].append((bucket, normalized_role))

    if not user_roles:
        return ComputerResult(value=empty_value, quality=MetricQuality.NO_DATA)

    by_bucket = dict(empty_buckets)
    by_role: Counter[str] = Counter()

    for roles in user_roles.values():
        best_bucket, best_role = min(
            roles,
            key=lambda item: (BUCKET_RANK[item[0]], item[1]),
        )
        by_bucket[best_bucket] += 1
        by_role[best_role] += 1

    return ComputerResult(
        value={
            "total": len(user_roles),
            "by_bucket": by_bucket,
            "by_role": dict(sorted(by_role.items())),
        },
        quality=MetricQuality.OK,
    )
