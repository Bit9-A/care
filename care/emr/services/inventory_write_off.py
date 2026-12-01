from decimal import Decimal

from django.db import transaction
from rest_framework.exceptions import ValidationError

from care.emr.locks.billing import InventoryItemLock
from care.emr.models.location import FacilityLocation
from care.emr.models.supply_delivery import DeliveryOrder, SupplyDelivery
from care.emr.resources.inventory.inventory_item.sync_inventory_item import (
    sync_inventory_item,
)
from care.emr.resources.inventory.supply_delivery.delivery_order import (
    SupplyDeliveryOrderStatusOptions,
    SupplyDeliveryOrderTypeOptions,
)
from care.emr.resources.inventory.supply_delivery.spec import (
    SupplyDeliveryConditionOptions,
    SupplyDeliveryStatusOptions,
)

WRITE_OFF_CONDITIONS = {
    SupplyDeliveryConditionOptions.damaged.value,
    SupplyDeliveryConditionOptions.expired.value,
    SupplyDeliveryConditionOptions.broken.value,
    SupplyDeliveryConditionOptions.lost.value,
    SupplyDeliveryConditionOptions.recalled.value,
}

ADJUSTMENT_LOCATION_NAME = "Bajas / Ajustes de Inventario"


def get_or_create_adjustment_location(facility) -> FacilityLocation:
    """Return the root virtual location for inventory write-offs in a facility."""
    existing = FacilityLocation.objects.filter(
        facility=facility,
        name=ADJUSTMENT_LOCATION_NAME,
        parent__isnull=True,
    ).first()
    if existing:
        return existing
    return FacilityLocation.objects.create(
        facility=facility,
        name=ADJUSTMENT_LOCATION_NAME,
        description="Ubicación virtual para registro de mermas, vencimientos y bajas de inventario.",
        status="active",
        operational_status="C",
        form="area",
        mode="instance",
        parent=None,
    )


def write_off_inventory_item(
    *,
    user,
    inventory_item,
    quantity: Decimal,
    condition: str,
    note: str | None = None,
):
    """Record a formal inventory write-off (merma/baja) via an adjustment DeliveryOrder."""
    if condition not in WRITE_OFF_CONDITIONS:
        msg = f"Condición inválida para baja de inventario: {condition}."
        raise ValidationError(
            msg
        )
    qty = Decimal(quantity)
    if qty <= 0:
        raise ValidationError("La cantidad a dar de baja debe ser mayor a 0.")

    with transaction.atomic(), InventoryItemLock(inventory_item):
        inventory_item.refresh_from_db()
        sync_inventory_item(inventory_item=inventory_item)
        inventory_item.refresh_from_db()
        if inventory_item.net_content < qty:
            raise ValidationError(
                "El lote no tiene suficiente existencia para dar de baja esa cantidad."
            )

        adjustment_location = get_or_create_adjustment_location(
            inventory_item.location.facility
        )
        order = DeliveryOrder.objects.create(
            origin=inventory_item.location,
            destination=adjustment_location,
            status=SupplyDeliveryOrderStatusOptions.completed.value,
            order_type=SupplyDeliveryOrderTypeOptions.adjustment.value,
            name=f"Baja de inventario ({condition})",
            note=note or "",
            created_by=user,
            updated_by=user,
        )
        delivery = SupplyDelivery.objects.create(
            order=order,
            status=SupplyDeliveryStatusOptions.completed.value,
            supplied_item_condition=condition,
            supplied_item_quantity=qty,
            supplied_inventory_item=inventory_item,
            supplied_item=inventory_item.product,
            created_by=user,
            updated_by=user,
        )
        sync_inventory_item(inventory_item=inventory_item)
        inventory_item.refresh_from_db()
        return order, delivery, inventory_item
