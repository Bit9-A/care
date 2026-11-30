from decimal import Decimal

from django.core.cache import cache
from django.db import IntegrityError, transaction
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
