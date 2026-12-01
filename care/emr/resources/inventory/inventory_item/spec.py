from decimal import Decimal
from enum import Enum

from pydantic import UUID4, Field

from care.emr.models.inventory_item import InventoryItem
from care.emr.resources.base import EMRResource
from care.emr.resources.inventory.product.spec import ProductReadSpec
from care.emr.resources.location.spec import FacilityLocationListSpec


class InventoryItemStatusOptions(str, Enum):
    active = "active"
    inactive = "inactive"
    entered_in_error = "entered_in_error"
    quarantined = "quarantined"


class BaseInventoryItemSpec(EMRResource):
    """Base model for inventory item"""

    __model__ = InventoryItem
    __exclude__ = []

    id: UUID4 | None = None

    status: InventoryItemStatusOptions
    status_reason: str | None = None
    status_note: str | None = None


class InventoryItemWriteSpec(BaseInventoryItemSpec):
    """Inventory item write specification"""


class InventoryItemReadSpec(BaseInventoryItemSpec):
    """Supply delivery read specification"""

    net_content: Decimal = Field(max_digits=20, decimal_places=0)
    product: dict
    location: dict
    analytics: dict | None = None

    @classmethod
    def perform_extra_serialization(cls, mapping, obj):
        mapping["id"] = obj.external_id
        mapping["product"] = ProductReadSpec.serialize(obj.product).to_json()
        mapping["location"] = FacilityLocationListSpec.serialize(obj.location).to_json()
        mapping["analytics"] = getattr(obj, "_analytics", None)


class InventoryItemRetrieveSpec(InventoryItemReadSpec):
    pass
