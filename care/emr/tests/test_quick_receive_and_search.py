from decimal import Decimal

from django.core.cache import cache
from model_bakery import baker

from care.emr.models.inventory_item import InventoryItem
from care.emr.models.location import FacilityLocation
from care.emr.models.product_knowledge import ProductKnowledge
from care.emr.models.resource_category import ResourceCategory
from care.emr.models.supply_delivery import DeliveryOrder, SupplyDelivery
from care.emr.resources.inventory.product_knowledge.spec import ProductTypeOptions
from care.emr.resources.inventory.supply_delivery.delivery_order import (
    SupplyDeliveryOrderStatusOptions,
)
from care.emr.resources.inventory.supply_delivery.spec import (
    SupplyDeliveryStatusOptions,
)
from care.utils.tests.base import CareAPITestBase


class QuickReceiveAndSearchTests(CareAPITestBase):
    def setUp(self):
        cache.clear()
        super().setUp()
        self.user = self.create_super_user(username="qr_superuser")
        self.facility = self.create_facility(user=self.user, name="Hospital Central")
        self.location = baker.make(
            FacilityLocation,
            facility=self.facility,
            name="Almacén Principal",
            status="active",
            operational_status="C",
            form="area",
            mode="instance",
        )

        self.facility_category = baker.make(
            ResourceCategory,
            facility=self.facility,
            title="Antiinfecciosos",
            slug=f"f-{self.facility.external_id}-antiinfecciosos",
            resource_type="product_knowledge",
            resource_sub_type="medication",
        )
        self.medication_pk = baker.make(
            ProductKnowledge,
            facility=None,
            slug="i-mpps-001",
            alternate_identifier="A02-1",
            status="active",
            product_type=ProductTypeOptions.medication.value,
            name="OMEPRAZOL",
            concentration="20 mg",
            presentation="Tableta",
            code={"code": "A02BC01", "system": "http://www.whocc.no/atc", "display": "Omeprazol"},
            category=self.facility_category,
            base_unit={"code": "tablet", "system": "http://unitsofmeasure.org", "display": "Tableta"},
            names=[],
        )
        self.consumable_pk = baker.make(
            ProductKnowledge,
            facility=None,
            slug="i-cima-010",
            alternate_identifier="CIMA-010",
            status="active",
            product_type=ProductTypeOptions.consumable.value,
            name="ALGODÓN HIDRÓFILO",
            spec_value="Rollo 500 g",
            presentation="Rollo",
            base_unit={"code": "roll", "system": "http://unitsofmeasure.org", "display": "Rollo"},
            names=[],
        )
        self.client.force_authenticate(user=self.user)

    def test_search_by_code_concentration_presentation_and_global_category(self):
        base_url = (
            f"/api/v1/product_knowledge/?facility={self.facility.external_id}"
            "&include_instance=true&status=active"
        )
        for term in ["A02-1", "20 mg", "Tableta", "A02BC01", "OMEPRAZOL"]:
            res = self.client.get(f"{base_url}&name={term}")
            self.assertEqual(res.status_code, 200, term)
            slugs = [item["slug"] for item in res.json()["results"]]
            self.assertIn(self.medication_pk.slug, slugs, term)

        cat_res = self.client.get(
            f"{base_url}&category={self.facility_category.slug}"
        )
        self.assertEqual(cat_res.status_code, 200)
        cat_slugs = [item["slug"] for item in cat_res.json()["results"]]
        self.assertIn(self.medication_pk.slug, cat_slugs)

    def test_quick_receive_medication_requires_lot_and_expiry(self):
        url = f"/api/v1/facility/{self.facility.external_id}/inventory/quick_receive/"
        res = self.client.post(
            url,
            data={
                "location": str(self.location.external_id),
                "supplier_name": "SEFAR",
                "items": [
                    {
                        "product_knowledge": str(self.medication_pk.external_id),
                        "pack_quantity": 2,
                        "pack_size": 10,
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(DeliveryOrder.objects.count(), 0)

    def test_quick_receive_creates_completed_order_and_updates_stock(self):
        url = f"/api/v1/facility/{self.facility.external_id}/inventory/quick_receive/"
        res = self.client.post(
            url,
            data={
                "location": str(self.location.external_id),
                "supplier_name": "SEFAR",
                "note": "Guía #1024",
                "items": [
                    {
                        "product_knowledge": str(self.medication_pk.external_id),
                        "pack_quantity": 3,
                        "pack_size": 10,
                        "lot_number": "LOT-OME-01",
                        "expiration_date": "2028-06-30",
                    },
                    {
                        "product_knowledge": str(self.consumable_pk.external_id),
                        "quantity": 50,
                    },
                ],
            },
            format="json",
        )
        self.assertEqual(res.status_code, 200, res.content)
        payload = res.json()
        self.assertEqual(payload["items_count"], 2)

        order = DeliveryOrder.objects.get(external_id=payload["delivery_order_id"])
        self.assertEqual(order.status, SupplyDeliveryOrderStatusOptions.completed.value)
        self.assertIn("SEFAR", order.name)
        self.assertEqual(
            SupplyDelivery.objects.filter(
                order=order, status=SupplyDeliveryStatusOptions.completed.value
            ).count(),
            2,
        )

        med_item = InventoryItem.objects.get(
            location=self.location, product__product_knowledge=self.medication_pk
        )
        cons_item = InventoryItem.objects.get(
            location=self.location, product__product_knowledge=self.consumable_pk
        )
        self.assertEqual(med_item.net_content, Decimal(30))
        self.assertEqual(cons_item.net_content, Decimal(50))

        # Receiving same medication lot again increments the same InventoryItem
        res2 = self.client.post(
            url,
            data={
                "location": str(self.location.external_id),
                "supplier_name": "MPPS",
                "items": [
                    {
                        "product_knowledge": str(self.medication_pk.external_id),
                        "quantity": 15,
                        "lot_number": "LOT-OME-01",
                        "expiration_date": "2028-06-30",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(res2.status_code, 200, res2.content)
        med_item.refresh_from_db()
        self.assertEqual(med_item.net_content, Decimal(45))
