from decimal import Decimal

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.urls import reverse
from model_bakery import baker
from rest_framework.exceptions import ValidationError

from care.emr.models.inventory_item import InventoryItem
from care.emr.resources.inventory.inventory_item.sync_inventory_item import (
    sync_inventory_item,
)
from care.emr.resources.medication.dispense.spec import MedicationDispenseStatus
from care.utils.tests.base import CareAPITestBase


class InventoryIntegrityTests(CareAPITestBase):
    def setUp(self):
        cache.clear()
        super().setUp()
        self.superuser = self.create_super_user(username="inv_superuser")
        self.facility = self.create_facility(
            user=self.superuser, name="Integrity Facility"
        )
        self.facility_organization = self.create_facility_organization(
            facility=self.facility, name="Integrity Org"
        )
        self.location = baker.make(
            "emr.FacilityLocation",
            facility=self.facility,
            name="Integrity Pharmacy",
        )
        self.product_knowledge = baker.make(
            "emr.ProductKnowledge",
            facility=self.facility,
            slug=f"f-{self.facility.external_id}-integrity-pk",
            name="Integrity Med",
            status="active",
            product_type="medication",
        )
        self.product = baker.make(
            "emr.Product",
            facility=self.facility,
            product_type="medication",
            product_knowledge=self.product_knowledge,
            status="active",
        )

    def tearDown(self):
        cache.clear()
        super().tearDown()

    def test_inventory_item_check_constraint_rejects_negative_net_content(self):
        """PostgreSQL impide guardar net_content menor a cero y permite cero exacto."""
        zero_item = InventoryItem.objects.create(
            location=self.location,
            product=self.product,
            status="active",
            net_content=Decimal("0"),
        )
        self.assertEqual(zero_item.net_content, Decimal("0"))

        with self.assertRaises(IntegrityError), transaction.atomic():
            InventoryItem.objects.filter(pk=zero_item.pk).update(
                net_content=Decimal("-1")
            )

    def test_sync_inventory_item_raises_validation_error_on_negative_total(self):
        """sync_inventory_item lanza ValidationError (400) si el cálculo da negativo."""
        inventory_item = baker.make(
            InventoryItem,
            location=self.location,
            product=self.product,
            status="active",
            net_content=Decimal("10"),
        )
        patient = self.create_patient()
        encounter = self.create_encounter(
            patient=patient,
            facility=self.facility,
            organization=self.facility_organization,
            status_history={"history": []},
        )
        baker.make(
            "emr.MedicationDispense",
            status=MedicationDispenseStatus.in_progress.value,
            encounter=encounter,
            patient=patient,
            location=self.location,
            quantity=Decimal("5"),
            item=inventory_item,
        )

        with self.assertRaises(ValidationError):
            sync_inventory_item(inventory_item=inventory_item)

        inventory_item.refresh_from_db()
        self.assertEqual(inventory_item.net_content, Decimal("10"))

    def test_low_stock_filter_uses_custom_min_stock_and_zero_and_fallback(self):
        """El filtro low_stock usa min_stock personalizado, respeta 0 y cae a 10 por defecto."""
        self.client.force_authenticate(user=self.superuser)

        # Producto 1: min_stock=None (fallback 10), net_content=8 -> low_stock
        baker.make(
            InventoryItem,
            location=self.location,
            product=self.product,
            status="active",
            net_content=Decimal("8"),
        )

        # Producto 2: min_stock=25, net_content=20 -> low_stock aunque >= 10
        pk_high_min = baker.make(
            "emr.ProductKnowledge",
            facility=self.facility,
            slug=f"f-{self.facility.external_id}-high-min-pk",
            name="High Min Med",
            status="active",
            product_type="medication",
            min_stock=25,
        )
        prod_high_min = baker.make(
            "emr.Product",
            facility=self.facility,
            product_type="medication",
            product_knowledge=pk_high_min,
            status="active",
        )
        baker.make(
            InventoryItem,
            location=self.location,
            product=prod_high_min,
            status="active",
            net_content=Decimal("20"),
        )

        # Producto 3: min_stock=0, net_content=0 -> NO es low_stock
        pk_zero_min = baker.make(
            "emr.ProductKnowledge",
            facility=self.facility,
            slug=f"f-{self.facility.external_id}-zero-min-pk",
            name="Zero Min Med",
            status="active",
            product_type="medication",
            min_stock=0,
        )
        prod_zero_min = baker.make(
            "emr.Product",
            facility=self.facility,
            product_type="medication",
            product_knowledge=pk_zero_min,
            status="active",
        )
        baker.make(
            InventoryItem,
            location=self.location,
            product=prod_zero_min,
            status="active",
            net_content=Decimal("0"),
        )

        url = reverse(
            "inventory-item-list",
            kwargs={
                "facility_external_id": self.facility.external_id,
                "location_external_id": self.location.external_id,
            },
        )
        res = self.client.get(url, {"low_stock": "true"})
        self.assertEqual(res.status_code, 200)
        names = {
            row["product"]["product_knowledge"]["name"]
            for row in res.data["results"]
        }
        self.assertEqual(names, {"Integrity Med", "High Min Med"})

        # Límite exacto net_content == min_stock (10 con fallback 10) NO es low_stock
        pk_exact = baker.make(
            "emr.ProductKnowledge",
            facility=self.facility,
            slug=f"f-{self.facility.external_id}-exact-pk",
            name="Exact Min Med",
            status="active",
            product_type="medication",
        )
        prod_exact = baker.make(
            "emr.Product",
            facility=self.facility,
            product_type="medication",
            product_knowledge=pk_exact,
            status="active",
        )
        baker.make(
            InventoryItem,
            location=self.location,
            product=prod_exact,
            status="active",
            net_content=Decimal("10"),
        )
        res_ok = self.client.get(url, {"low_stock": "false"})
        self.assertEqual(res_ok.status_code, 200)
        names_ok = {
            row["product"]["product_knowledge"]["name"]
            for row in res_ok.data["results"]
        }
        self.assertEqual(names_ok, {"Zero Min Med", "Exact Min Med"})

    def test_product_knowledge_min_stock_crud_and_clear_to_null(self):
        """Permite guardar min_stock=25, rechaza negativos y limpia a None en PUT."""
        self.client.force_authenticate(user=self.superuser)
        pk_url = reverse(
            "product_knowledge-detail", kwargs={"slug": self.product_knowledge.slug}
        )
        payload = {
            "slug_value": "integrity-pk",
            "name": self.product_knowledge.name,
            "status": "active",
            "product_type": "medication",
            "base_unit": {"code": "{tbl}", "display": "Tablets", "system": "http://unitsofmeasure.org"},
            "min_stock": 25,
        }
        res_set = self.client.put(pk_url, payload, format="json")
        self.assertEqual(res_set.status_code, 200)
        self.assertEqual(res_set.data["min_stock"], 25)

        payload["min_stock"] = None
        res_clear = self.client.put(pk_url, payload, format="json")
        self.assertEqual(res_clear.status_code, 200)
        self.assertIsNone(res_clear.data["min_stock"])
        self.product_knowledge.refresh_from_db()
        self.assertIsNone(self.product_knowledge.min_stock)

        payload["min_stock"] = -1
        res_neg = self.client.put(pk_url, payload, format="json")
        self.assertEqual(res_neg.status_code, 400)
