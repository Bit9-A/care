from datetime import date, datetime, time
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from care.emr.models.organization import Organization
from care.emr.models.product import Product
from care.emr.models.product_knowledge import ProductKnowledge
from care.emr.models.supply_delivery import DeliveryOrder, SupplyDelivery
from care.emr.resources.inventory.inventory_item.create_inventory_item import (
    create_inventory_item,
)
from care.emr.resources.inventory.inventory_item.spec import InventoryItemStatusOptions
from care.emr.resources.inventory.inventory_item.sync_inventory_item import (
    sync_inventory_item,
)
from care.emr.resources.inventory.product.spec import ProductStatusOptions
from care.emr.resources.inventory.product_knowledge.spec import ProductTypeOptions
from care.emr.resources.inventory.supply_delivery.delivery_order import (
    SupplyDeliveryOrderStatusOptions,
    SupplyDeliveryOrderTypeOptions,
)
from care.emr.resources.inventory.supply_delivery.spec import (
    SupplyDeliveryConditionOptions,
    SupplyDeliveryStatusOptions,
    SupplyDeliveryTypeOptions,
)
from care.utils.lock import ObjectLocked


def _normalize_expiration_datetime(
    expiration_date: date | datetime | None,
) -> datetime | None:
    if expiration_date is None:
        return None
    if isinstance(expiration_date, datetime):
        if timezone.is_naive(expiration_date):
            return timezone.make_aware(expiration_date, timezone.get_current_timezone())
        return expiration_date
    dt = datetime.combine(expiration_date, time.min)
    return timezone.make_aware(dt, timezone.get_current_timezone())


def _get_or_create_product(
    *,
    user,
    facility,
    product_knowledge: ProductKnowledge,
    lot_number: str | None,
    expiration_dt: datetime | None,
    standard_pack_size: int | None,
    purchase_price: Decimal | None,
) -> Product:
    clean_lot = (lot_number or "").strip()
    qs = Product.objects.filter(
        facility=facility,
        product_knowledge=product_knowledge,
        status=ProductStatusOptions.active.value,
        expiration_date=expiration_dt,
    )
    if clean_lot:
        qs = qs.filter(batch__lot_number=clean_lot)
    else:
        qs = qs.filter(
            Q(batch={})
            | Q(batch__isnull=True)
            | Q(batch__lot_number="")
            | Q(batch__lot_number__isnull=True)
        )

    existing = qs.first()
    if existing:
        return existing

    return Product.objects.create(
        facility=facility,
        product_knowledge=product_knowledge,
        status=ProductStatusOptions.active.value,
        product_type=product_knowledge.product_type,
        batch={"lot_number": clean_lot} if clean_lot else {},
        expiration_date=expiration_dt,
        standard_pack_size=standard_pack_size,
        purchase_price=purchase_price,
        created_by=user,
        updated_by=user,
    )


def _process_quick_receive_item(
    *,
    idx: int,
    item: dict,
    user,
    facility,
    location,
    order: DeliveryOrder,
):
    pk = ProductKnowledge.objects.filter(
        Q(facility__isnull=True) | Q(facility=facility),
        external_id=item["product_knowledge"],
        status="active",
    ).first()
    if not pk:
        msg = f"Ítem #{idx}: el producto de catálogo seleccionado no existe."
        raise ValidationError(msg)

    lot_number = (item.get("lot_number") or "").strip()
    exp_dt = _normalize_expiration_datetime(item.get("expiration_date"))

    if pk.product_type == ProductTypeOptions.medication.value:
        if not lot_number:
            msg = f"Ítem #{idx} ({pk.name}): el número de lote es obligatorio para medicamentos."
            raise ValidationError(msg)
        if exp_dt is None:
            msg = f"Ítem #{idx} ({pk.name}): la fecha de vencimiento es obligatoria para medicamentos."
            raise ValidationError(msg)

    pack_quantity = item.get("pack_quantity")
    pack_size = item.get("pack_size")
    raw_quantity = item.get("quantity")

    if raw_quantity is not None:
        total_qty = Decimal(raw_quantity)
        resolved_pack_qty = int(pack_quantity) if pack_quantity else None
        resolved_pack_size = int(pack_size) if pack_size else None
    elif pack_quantity is not None and pack_size is not None:
        resolved_pack_qty = int(pack_quantity)
        resolved_pack_size = int(pack_size)
        total_qty = Decimal(resolved_pack_qty * resolved_pack_size)
    else:
        msg = f"Ítem #{idx} ({pk.name}): debe indicar la cantidad o las cajas y unidades por caja."
        raise ValidationError(msg)

    if total_qty <= 0:
        msg = f"Ítem #{idx} ({pk.name}): la cantidad a ingresar debe ser mayor a 0."
        raise ValidationError(msg)

    product = _get_or_create_product(
        user=user,
        facility=facility,
        product_knowledge=pk,
        lot_number=lot_number,
        expiration_dt=exp_dt,
        standard_pack_size=resolved_pack_size,
        purchase_price=item.get("purchase_price"),
    )

    try:
        inventory_item = create_inventory_item(product=product, location=location)
        if inventory_item.status != InventoryItemStatusOptions.active.value:
            msg = (
                f"Ítem #{idx} ({pk.name}): el lote en esta ubicación está en estado "
                f"'{inventory_item.status}' y no admite ingresos directos."
            )
            raise ValidationError(msg)
        SupplyDelivery.objects.create(
            order=order,
            status=SupplyDeliveryStatusOptions.completed.value,
            supplied_item_condition=SupplyDeliveryConditionOptions.normal.value,
            delivery_type=SupplyDeliveryTypeOptions.product.value,
            supplied_item=product,
            supplied_inventory_item=inventory_item,
            supplied_item_pack_quantity=resolved_pack_qty,
            supplied_item_pack_size=resolved_pack_size,
            supplied_item_quantity=total_qty,
            created_by=user,
            updated_by=user,
        )
        sync_inventory_item(inventory_item=inventory_item)
    except ObjectLocked as exc:
        raise ValidationError(
            "El inventario está siendo actualizado por otra operación. Intente de nuevo."
        ) from exc

    inventory_item.refresh_from_db()
    return inventory_item


def quick_receive_inventory(
    *,
    user,
    facility,
    location,
    items: list[dict],
    order_name: str | None = None,
    supplier_name: str | None = None,
    supplier_id=None,
    note: str | None = None,
):
    """Create a completed DeliveryOrder + SupplyDelivery items and sync stock in one atomic step."""
    if not items:
        raise ValidationError("Debe incluir al menos un ítem para registrar el ingreso.")

    supplier_org = None
    if supplier_id:
        supplier_org = Organization.objects.filter(external_id=supplier_id).first()
        if not supplier_org:
            raise ValidationError("El proveedor seleccionado no existe.")

    clean_supplier_name = (supplier_name or "").strip()
    resolved_order_name = (order_name or "").strip()
    if not resolved_order_name:
        resolved_order_name = (
            f"Ingreso rápido - {clean_supplier_name}"
            if clean_supplier_name
            else (
                f"Ingreso rápido - {supplier_org.name}"
                if supplier_org
                else "Ingreso rápido de inventario"
            )
        )

    note_parts = []
    if clean_supplier_name and not supplier_org:
        note_parts.append(f"Origen: {clean_supplier_name}")
    if note and note.strip():
        note_parts.append(note.strip())

    with transaction.atomic():
        order = DeliveryOrder.objects.create(
            name=resolved_order_name[:255],
            status=SupplyDeliveryOrderStatusOptions.completed.value,
            order_type=SupplyDeliveryOrderTypeOptions.transfer.value,
            supplier=supplier_org,
            origin=None,
            destination=location,
            note=" | ".join(note_parts) if note_parts else None,
            extensions={
                "quick_receive": True,
                **(
                    {"supplier_label": clean_supplier_name}
                    if clean_supplier_name
                    else {}
                ),
            },
            created_by=user,
            updated_by=user,
        )

        updated_items = [
            _process_quick_receive_item(
                idx=idx,
                item=item,
                user=user,
                facility=facility,
                location=location,
                order=order,
            )
            for idx, item in enumerate(items, start=1)
        ]

    return order, updated_items
