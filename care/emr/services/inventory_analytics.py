from datetime import timedelta
from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone

from care.emr.models.inventory_item import InventoryItem
from care.emr.models.medication_dispense import MedicationDispense
from care.emr.resources.medication.dispense.spec import (
    MEDICATION_DISPENSE_CANCELLED_STATUSES,
)

ALLOWED_ROTATION_WINDOWS = (30, 60, 90)
DEFAULT_ROTATION_WINDOW = 30
LOW_ROTATION_IDLE_STOCK_THRESHOLD = Decimal(10)
MEDIUM_REMNANT_MIN = Decimal(3)
MEDIUM_REMNANT_MAX = Decimal(10)


def parse_rotation_window(raw_value) -> int:
    try:
        days = int(raw_value)
    except (TypeError, ValueError):
        return DEFAULT_ROTATION_WINDOW
    return days if days in ALLOWED_ROTATION_WINDOWS else DEFAULT_ROTATION_WINDOW


def build_rotation_context(
    *,
    location,
    product_knowledge_ids: list[int],
    window_days: int = DEFAULT_ROTATION_WINDOW,
    include_children: bool = False,
) -> dict[int, dict]:
    """Compute per-ProductKnowledge consumption & useful stock in O(2) queries."""
    if not product_knowledge_ids:
        return {}

    today = timezone.localdate()
    since = timezone.now() - timedelta(days=window_days)

    if include_children:
        loc_filter_disp = Q(location__parent_cache__overlap=[location.id]) | Q(
            location=location
        )
        loc_filter_inv = Q(location__parent_cache__overlap=[location.id]) | Q(
            location=location
        )
    else:
        loc_filter_disp = Q(location=location)
        loc_filter_inv = Q(location=location)

    dispensed_rows = (
        MedicationDispense.objects.filter(
            loc_filter_disp,
            deleted=False,
            created_date__gte=since,
            item__product__product_knowledge_id__in=product_knowledge_ids,
        )
        .exclude(status__in=MEDICATION_DISPENSE_CANCELLED_STATUSES)
        .values("item__product__product_knowledge_id")
        .annotate(total_dispensed=Sum("quantity"))
    )
    dispensed_map = {
        r["item__product__product_knowledge_id"]: Decimal(r["total_dispensed"] or 0)
        for r in dispensed_rows
    }

    useful_rows = (
        InventoryItem.objects.filter(
            loc_filter_inv,
            deleted=False,
            status="active",
            product__product_knowledge_id__in=product_knowledge_ids,
        )
        .filter(
            Q(product__expiration_date__isnull=True)
            | Q(product__expiration_date__date__gte=today)
        )
        .values("product__product_knowledge_id")
        .annotate(useful_stock=Sum("net_content"))
    )
    useful_map = {
        r["product__product_knowledge_id"]: Decimal(r["useful_stock"] or 0)
        for r in useful_rows
    }

    context: dict[int, dict] = {}
    for pk_id in product_knowledge_ids:
        total_dispensed = dispensed_map.get(pk_id, Decimal(0))
        useful_stock = useful_map.get(pk_id, Decimal(0))
        cpd = (
            (total_dispensed / Decimal(window_days)).quantize(Decimal("0.01"))
            if total_dispensed > 0
            else Decimal("0.00")
        )
        days_of_stock: int | None = None
        stockout_date: str | None = None
        if cpd > 0:
            days_of_stock = int(useful_stock / cpd)
            stockout_date = (today + timedelta(days=days_of_stock)).isoformat()

        high_cutoff_days = max(7, int(window_days * 0.25))
        if cpd > 0:
            consumed_ratio = (
                total_dispensed / (total_dispensed + useful_stock)
                if (total_dispensed + useful_stock) > 0
                else Decimal(0)
            )
            if days_of_stock <= high_cutoff_days or consumed_ratio >= Decimal("0.70"):
                rotation_level = "high"
            elif days_of_stock <= window_days or (
                MEDIUM_REMNANT_MIN <= useful_stock <= MEDIUM_REMNANT_MAX
            ):
                rotation_level = "medium"
            else:
                rotation_level = "low"
        elif useful_stock > LOW_ROTATION_IDLE_STOCK_THRESHOLD:
            rotation_level = "low"
        else:
            rotation_level = "no_data"

        context[pk_id] = {
            "window_days": window_days,
            "total_dispensed": float(total_dispensed),
            "useful_stock": float(useful_stock),
            "avg_daily_consumption": float(cpd),
            "days_of_stock": days_of_stock,
            "estimated_stockout_date": stockout_date,
            "rotation_level": rotation_level,
        }
    return context


def compute_item_analytics(inventory_item: InventoryItem, pk_metrics: dict | None) -> dict:
    """Enrich per-ProductKnowledge metrics with lot-specific expiry risk projection."""
    base = dict(
        pk_metrics
        or {
            "window_days": DEFAULT_ROTATION_WINDOW,
            "total_dispensed": 0.0,
            "useful_stock": float(inventory_item.net_content),
            "avg_daily_consumption": 0.0,
            "days_of_stock": None,
            "estimated_stockout_date": None,
            "rotation_level": "no_data",
        }
    )
    expiry_risk_units = 0.0
    exp = inventory_item.product.expiration_date
    net_qty = float(inventory_item.net_content or 0)
    if exp is not None and net_qty > 0:
        today = timezone.localdate()
        exp_date = (
            timezone.localtime(exp).date() if timezone.is_aware(exp) else exp.date()
        )
        days_left = (exp_date - today).days
        if days_left <= 0:
            expiry_risk_units = net_qty
        elif base["avg_daily_consumption"] > 0:
            projected_consumed = base["avg_daily_consumption"] * days_left
            if net_qty > projected_consumed:
                expiry_risk_units = round(net_qty - projected_consumed, 1)
    base["expiry_risk_units"] = expiry_risk_units
    return base
