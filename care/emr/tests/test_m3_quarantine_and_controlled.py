from decimal import Decimal

from django.core.cache import cache
from model_bakery import baker
from rest_framework_simplejwt.tokens import AccessToken

from care.emr.models.inventory_item import InventoryItem
from care.emr.models.location import FacilityLocation, FacilityLocationOrganization
from care.emr.models.medication_dispense import ControlledDispenseRecord, DispenseOrder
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


class M3QuarantineWriteOffAndControlledTests(CareAPITestBase):
    def setUp(self):
        cache.clear()
        PatientIdentifierConfigCache.clear_cache()
        super().setUp()
        self.superuser = self.create_super_user(username="m3_superuser")
        self.prescriber = self.create_user(
            username="dr_m3",
            first_name="Ana",
            last_name="Pérez",
            cedula="V-12345678",
            mpps_code="MPPS-9988",
        )
        self.patient = baker.make("emr.Patient", name="Carlos Gómez")
        self.facility = self.create_facility(user=self.superuser, name="Hospital M3")
        self.facility_org = self.create_facility_organization(
            facility=self.facility, name="Farmacia Org"
        )
        self.encounter = self.create_encounter(
            patient=self.patient,
            facility=self.facility,
            organization=self.facility_org,
            status_history={"history": []},
        )
        self.pharmacy = self._create_location("Farmacia Central")
        self.ward = self._create_location("Emergencia")
        self.supplier = self.create_organization(name="SEFAR")

        self.regular_pk = baker.make(
            "emr.ProductKnowledge",
            facility=self.facility,
            slug=f"f-{self.facility.external_id}-ibu",
            name="Ibuprofeno 400mg",
            status="active",
            product_type="medication",
            code={"code": "ibu-400", "display": "Ibuprofeno 400mg", "system": "http://mpps"},
        )
        self.regular_product = baker.make(
            "emr.Product",
            facility=self.facility,
            product_type="medication",
            product_knowledge=self.regular_pk,
            status="active",
            batch={"lot_number": "LOTE-IBU-1"},
        )
        self.regular_item = self._create_stocked_item(self.regular_product, 30)

        self.psych_pk = baker.make(
            "emr.ProductKnowledge",
            facility=self.facility,
            slug=f"f-{self.facility.external_id}-diazepam",
            name="Diazepam 10mg Ampolla",
            status="active",
            product_type="medication",
            control_type="psychotropic",
            code={"code": "diaz-10", "display": "Diazepam 10mg", "system": "http://mpps"},
        )
        self.psych_product = baker.make(
            "emr.Product",
            facility=self.facility,
            product_type="medication",
            product_knowledge=self.psych_pk,
            status="active",
            batch={"lot_number": "LOTE-PSI-1"},
        )
        self.psych_item = self._create_stocked_item(self.psych_product, 20)

        self.dispense_order = baker.make(
            DispenseOrder,
            patient=self.patient,
            location=self.pharmacy,
            facility=self.facility,
            status=MedicationDispenseOrderStatusOptions.in_progress.value,
        )
        token = str(AccessToken.for_user(self.superuser))
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def tearDown(self):
        PatientIdentifier.objects.all().delete()
        super().tearDown()

    def _create_location(self, name):
        loc = baker.make(FacilityLocation, facility=self.facility, name=name)
        baker.make(
            FacilityLocationOrganization,
            location=loc,
            organization=self.facility_org,
        )
        return loc

    def _create_stocked_item(self, product, qty):
        item = baker.make(
            InventoryItem,
            location=self.pharmacy,
            product=product,
            status="active",
            net_content=Decimal(qty),
        )
        order = baker.make(DeliveryOrder, destination=self.pharmacy, supplier=self.supplier)
        baker.make(
            SupplyDelivery,
            order=order,
            supplied_item_quantity=Decimal(qty),
            supplied_item=product,
            status=SupplyDeliveryStatusOptions.completed.value,
            supplied_inventory_item=item,
        )
        return item

    def test_quarantine_blocks_dispense_and_transfer_until_released(self):
        quarantine_url = (
            f"/api/v1/facility/{self.facility.external_id}"
            f"/location/{self.pharmacy.external_id}"
            f"/product/{self.regular_item.external_id}/quarantine/"
        )
        q_res = self.client.post(
            quarantine_url,
            {"reason": "recalled", "note": "Alerta sanitaria"},
            format="json",
        )
        self.assertEqual(q_res.status_code, 200, q_res.data)
        self.assertEqual(q_res.data["status"], "quarantined")
        self.assertEqual(q_res.data["status_reason"], "recalled")

        # Dispensing quarantined lot must fail
        dispense_url = "/api/v1/medication/dispense/"
        d_res = self.client.post(
            dispense_url,
            {
                "status": MedicationDispenseStatus.completed.value,
                "encounter": str(self.encounter.external_id),
                "location": str(self.pharmacy.external_id),
                "item": str(self.regular_item.external_id),
                "quantity": "2",
                "order": str(self.dispense_order.external_id),
            },
            format="json",
        )
        self.assertEqual(d_res.status_code, 400)

        # Transferring quarantined lot must fail
        transfer_order = baker.make(
            DeliveryOrder,
            origin=self.pharmacy,
            destination=self.ward,
            status="draft",
            order_type="transfer",
        )
        t_res = self.client.post(
            "/api/v1/supply_delivery/",
            {
                "status": "in_progress",
                "supplied_item_quantity": "2",
                "supplied_inventory_item": str(self.regular_item.external_id),
                "order": str(transfer_order.external_id),
            },
            format="json",
        )
        self.assertEqual(t_res.status_code, 400)

        # Release quarantine -> dispensing now succeeds
        release_url = (
            f"/api/v1/facility/{self.facility.external_id}"
            f"/location/{self.pharmacy.external_id}"
            f"/product/{self.regular_item.external_id}/release_quarantine/"
        )
        r_res = self.client.post(release_url, {"note": "Lote verificado"}, format="json")
        self.assertEqual(r_res.status_code, 200, r_res.data)
        self.assertEqual(r_res.data["status"], "active")

        d_ok = self.client.post(
            dispense_url,
            {
                "status": MedicationDispenseStatus.completed.value,
                "encounter": str(self.encounter.external_id),
                "location": str(self.pharmacy.external_id),
                "item": str(self.regular_item.external_id),
                "quantity": "2",
                "order": str(self.dispense_order.external_id),
            },
            format="json",
        )
        self.assertEqual(d_ok.status_code, 200, d_ok.data)

    def test_inventory_write_off_merma_deducts_stock(self):
        url = f"/api/v1/facility/{self.facility.external_id}/inventory/write_off/"
        bad_res = self.client.post(
            url,
            {
                "inventory_item": str(self.regular_item.external_id),
                "quantity": "999",
                "condition": "expired",
            },
            format="json",
        )
        self.assertEqual(bad_res.status_code, 400)

        ok_res = self.client.post(
            url,
            {
                "inventory_item": str(self.regular_item.external_id),
                "quantity": "5",
                "condition": "broken",
                "note": "Frascos rotos en traslado",
            },
            format="json",
        )
        self.assertEqual(ok_res.status_code, 200, ok_res.data)
        self.regular_item.refresh_from_db()
        self.assertEqual(self.regular_item.net_content, Decimal(25))

    def test_psychotropic_dispense_validation_snapshot_uniqueness_and_ledger(self):
        dispense_url = "/api/v1/medication/dispense/"
        base_payload = {
            "status": MedicationDispenseStatus.completed.value,
            "encounter": str(self.encounter.external_id),
            "location": str(self.pharmacy.external_id),
            "item": str(self.psych_item.external_id),
            "quantity": "3",
            "order": str(self.dispense_order.external_id),
        }

        # Missing controlled fields must be rejected and stock untouched
        fail_res = self.client.post(dispense_url, base_payload, format="json")
        self.assertEqual(fail_res.status_code, 400)
        self.psych_item.refresh_from_db()
        self.assertEqual(self.psych_item.net_content, Decimal(20))

        # Valid controlled dispense succeeds
        valid_payload = {
            **base_payload,
            "retained_prescription_number": "REC-MPPS-001",
            "recipient_name": "María Rodríguez",
            "recipient_cedula": "V-20111222",
            "prescriber": str(self.prescriber.external_id),
        }
        ok_res = self.client.post(dispense_url, valid_payload, format="json")
        self.assertEqual(ok_res.status_code, 200, ok_res.data)
        self.psych_item.refresh_from_db()
        self.assertEqual(self.psych_item.net_content, Decimal(17))

        # Mutate prescriber MPPS code after dispense -> snapshot remains immutable
        self.prescriber.mpps_code = "MPPS-NEW"
        self.prescriber.save(update_fields=["mpps_code"])
        rec = ControlledDispenseRecord.objects.get(
            retained_prescription_number="REC-MPPS-001"
        )
        self.assertEqual(rec.prescriber_mpps_code, "MPPS-9988")

        # Duplicate prescription number in same facility must fail
        dup_res = self.client.post(dispense_url, valid_payload, format="json")
        self.assertEqual(dup_res.status_code, 400)

        # Ledger JSON & CSV
        ledger_url = f"/api/v1/facility/{self.facility.external_id}/controlled_ledger/"
        ledger_res = self.client.get(ledger_url)
        self.assertEqual(ledger_res.status_code, 200, ledger_res.data)
        self.assertEqual(len(ledger_res.data["entries"]), 1)
        self.assertEqual(
            ledger_res.data["entries"][0]["retained_prescription_number"],
            "REC-MPPS-001",
        )
        self.assertEqual(
            Decimal(ledger_res.data["stock_summary"][0]["total_stock"]), Decimal(17)
        )

        csv_res = self.client.get(f"{ledger_url}?export=csv")
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn("REC-MPPS-001", csv_res.content.decode("utf-8"))
