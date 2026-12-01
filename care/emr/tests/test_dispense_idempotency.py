from decimal import Decimal

from django.core.cache import cache
from model_bakery import baker
from rest_framework_simplejwt.tokens import AccessToken

from care.emr.models.inventory_item import InventoryItem
from care.emr.models.location import FacilityLocation, FacilityLocationOrganization
from care.emr.models.medication_dispense import (
    DispenseOrder,
    IdempotencyRecord,
    MedicationDispense,
)
from care.emr.models.patient import PatientIdentifier, PatientIdentifierConfigCache
from care.emr.models.supply_delivery import DeliveryOrder, SupplyDelivery
from care.emr.resources.inventory.supply_delivery.spec import (
    SupplyDeliveryStatusOptions,
)
from care.emr.resources.medication.dispense.dispense_order import (
    MedicationDispenseOrderStatusOptions,
)
from care.emr.resources.medication.dispense.spec import MedicationDispenseStatus
from care.utils.tests.base import CareAPITestBase


class MedicationDispenseIdempotencyTests(CareAPITestBase):
    def setUp(self):
        cache.clear()
        PatientIdentifierConfigCache.clear_cache()
        super().setUp()
        self.superuser = self.create_super_user(username="idem_superuser")
        self.patient = baker.make("emr.Patient", name="Paciente Prueba")
        self.facility = self.create_facility(user=self.superuser, name="Idem Facility")
        self.facility_organization = self.create_facility_organization(
            facility=self.facility, name="Idem Org"
        )
        self.encounter = self.create_encounter(
            patient=self.patient,
            facility=self.facility,
            organization=self.facility_organization,
            status_history={"history": []},
        )
        self.location = self._create_facility_location(
            self.facility,
            name="Farmacia Principal",
            facility_organization=self.facility_organization,
        )
        self.product_knowledge = baker.make(
            "emr.ProductKnowledge",
            facility=self.facility,
            slug=f"f-{self.facility.external_id}-amox",
            name="Amoxicilina 500mg",
            status="active",
            product_type="medication",
            code={"code": "amox-500", "display": "Amoxicilina 500mg", "system": "http://mpps"},
        )
        self.product = baker.make(
            "emr.Product",
            facility=self.facility,
            product_type="medication",
            product_knowledge=self.product_knowledge,
            status="active",
        )
        self.inventory_item = baker.make(
            InventoryItem,
            location=self.location,
            product=self.product,
            status="active",
            net_content=50,
        )
        self.delivery_order = baker.make(
            DeliveryOrder,
            destination=self.location,
            supplier=self.create_organization(name="SEFAR"),
        )
        baker.make(
            SupplyDelivery,
            order=self.delivery_order,
            supplied_item_quantity=Decimal(50),
            supplied_item=self.product,
            status=SupplyDeliveryStatusOptions.completed.value,
            supplied_inventory_item=self.inventory_item,
        )
        self.dispense_order = baker.make(
            DispenseOrder,
            patient=self.patient,
            location=self.location,
            facility=self.facility,
            status=MedicationDispenseOrderStatusOptions.in_progress.value,
        )
        token = str(AccessToken.for_user(self.superuser))
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def tearDown(self):
        PatientIdentifier.objects.all().delete()
        super().tearDown()

    def _create_facility_location(self, facility, facility_organization, **kwargs):
        location = baker.make(FacilityLocation, facility=facility, **kwargs)
        baker.make(
            FacilityLocationOrganization,
            location=location,
            organization=facility_organization,
        )
        return location

    def _dispense_payload(self, quantity="5"):
        return {
            "status": MedicationDispenseStatus.completed.value,
            "encounter": str(self.encounter.external_id),
            "location": str(self.location.external_id),
            "item": str(self.inventory_item.external_id),
            "quantity": quantity,
            "order": str(self.dispense_order.external_id),
        }

    def test_direct_dispense_idempotency_replay_and_conflict(self):
        url = "/api/v1/medication/dispense/"
        payload = self._dispense_payload(quantity="4")
        key = "dispense-direct-001"

        res1 = self.client.post(url, payload, format="json", HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(res1.status_code, 200, res1.data)

        # Exact replay returns same dispense ID and deducts stock only once
        res2 = self.client.post(url, payload, format="json", HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(res2.status_code, 200, res2.data)
        self.assertEqual(res1.data["id"], res2.data["id"])

        self.inventory_item.refresh_from_db()
        self.assertEqual(self.inventory_item.net_content, Decimal(46))
        self.assertEqual(MedicationDispense.objects.filter(location=self.location).count(), 1)

        # Reusing key with different payload returns 409 Conflict
        modified_payload = self._dispense_payload(quantity="8")
        res3 = self.client.post(
            url, modified_payload, format="json", HTTP_IDEMPOTENCY_KEY=key
        )
        self.assertEqual(res3.status_code, 409, res3.data)
        self.inventory_item.refresh_from_db()
        self.assertEqual(self.inventory_item.net_content, Decimal(46))

    def test_batch_dispense_idempotency_replay_conflict_and_failed_retry(self):
        batch_url = "/api/v1/batch_requests/"
        dispense_url = "/api/v1/medication/dispense/"

        # 1. Failed batch (quantity > net_content) must NOT poison the Idempotency-Key
        bad_batch = {
            "requests": [
                {
                    "url": dispense_url,
                    "method": "POST",
                    "body": self._dispense_payload(quantity="999"),
                    "reference_id": "item-1",
                }
            ]
        }
        fail_res = self.client.post(
            batch_url, bad_batch, format="json", HTTP_IDEMPOTENCY_KEY="batch-retry-key"
        )
        self.assertEqual(fail_res.status_code, 400)
        self.assertEqual(IdempotencyRecord.objects.count(), 0)

        # Retry with valid quantity using a fresh key or same key after correction works
        good_batch = {
            "requests": [
                {
                    "url": dispense_url,
                    "method": "POST",
                    "body": self._dispense_payload(quantity="5"),
                    "reference_id": "item-1",
                }
            ]
        }
        ok_res1 = self.client.post(
            batch_url, good_batch, format="json", HTTP_IDEMPOTENCY_KEY="batch-retry-key"
        )
        self.assertEqual(ok_res1.status_code, 200, ok_res1.data)

        ok_res2 = self.client.post(
            batch_url, good_batch, format="json", HTTP_IDEMPOTENCY_KEY="batch-retry-key"
        )
        self.assertEqual(ok_res2.status_code, 200, ok_res2.data)
        self.assertEqual(ok_res1.data, ok_res2.data)

        self.inventory_item.refresh_from_db()
        self.assertEqual(self.inventory_item.net_content, Decimal(45))

        # Different payload with same batch key returns 409
        conflict_batch = {
            "requests": [
                {
                    "url": dispense_url,
                    "method": "POST",
                    "body": self._dispense_payload(quantity="6"),
                    "reference_id": "item-1",
                }
            ]
        }
        conflict_res = self.client.post(
            batch_url,
            conflict_batch,
            format="json",
            HTTP_IDEMPOTENCY_KEY="batch-retry-key",
        )
        self.assertEqual(conflict_res.status_code, 409)
        self.inventory_item.refresh_from_db()
        self.assertEqual(self.inventory_item.net_content, Decimal(45))
