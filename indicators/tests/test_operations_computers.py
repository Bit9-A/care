from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from model_bakery import baker

from care.emr.models.inventory_item import InventoryItem
from care.emr.models.location import FacilityLocation
from care.emr.models.medication_dispense import MedicationDispense
from care.emr.models.organization import FacilityOrganizationUser
from care.emr.models.product import Product
from care.emr.models.product_knowledge import ProductKnowledge
from care.emr.models.resource_request import ResourceRequest
from care.security.roles.role import (
    DOCTOR_ROLE,
    FACILITY_ADMIN_ROLE,
    NURSE_ROLE,
    PHARMACIST_ROLE,
)
from care.utils.tests.base import CareAPITestBase
from indicators.computers import operations
from indicators.computers.operations import (
    compute_expiry_risk,
    compute_resource_requests_open,
    compute_staff_active,
    compute_stockout_risk,
)
from indicators.models import MetricQuality


class OperationsComputersTests(CareAPITestBase, TestCase):
    def setUp(self):
        super().setUp()
        self.user = self.create_user()
        self.facility = self.create_facility(self.user)
        self.org = self.facility.default_internal_organization
        self.patient = self.create_patient()
        self.today = timezone.localdate()

    def _create_pharmacy_location(self):
        return baker.make(
            FacilityLocation,
            facility=self.facility,
            form="ro",
            status="active",
            operational_status="U",
            system_availability_status="available",
            mode="instance",
        )

    def test_stockout_and_expiry_risk_reuse_inventory_analytics(self):
        empty_stockout = compute_stockout_risk(self.facility, self.today)
        empty_expiry = compute_expiry_risk(self.facility, self.today)
        self.assertEqual(empty_stockout.quality, MetricQuality.NO_DATA)
        self.assertEqual(empty_expiry.quality, MetricQuality.NO_DATA)
        self.assertIsNone(empty_stockout.value["rate"])
        self.assertIsNone(empty_expiry.value["rate"])

        location = self._create_pharmacy_location()
        enc = self.create_encounter(self.patient, self.facility, self.org)

        # Product A: high consumption (300 units in 30d = 10/day), 50 units in stock -> 5 days of stock (<=14d stockout risk!)
        pk_fast = baker.make(
            ProductKnowledge,
            facility=self.facility,
            slug="amoxicillin-500",
            status="active",
            product_type="medication",
            name="Amoxicillin 500mg",
        )
        prod_fast = baker.make(
            Product,
            facility=self.facility,
            product_knowledge=pk_fast,
            status="active",
            product_type="medication",
            expiration_date=timezone.now() + timedelta(days=180),
        )
        item_fast = InventoryItem.objects.create(
            location=location,
            product=prod_fast,
            status="active",
            net_content=Decimal(50),
        )
        MedicationDispense.objects.create(
            status="completed",
            encounter=enc,
            patient=self.patient,
            location=location,
            item=item_fast,
            quantity=Decimal(300),
        )

        # Product B: already expired lot with 20 units -> expiry_risk_units = 20.0
        pk_exp = baker.make(
            ProductKnowledge,
            facility=self.facility,
            slug="ibuprofen-400",
            status="active",
            product_type="medication",
            name="Ibuprofen 400mg",
        )
        prod_exp = baker.make(
            Product,
            facility=self.facility,
            product_knowledge=pk_exp,
            status="active",
            product_type="medication",
            expiration_date=timezone.now() - timedelta(days=2),
        )
        InventoryItem.objects.create(
            location=location,
            product=prod_exp,
            status="active",
            net_content=Decimal(20),
        )

        stockout = compute_stockout_risk(self.facility, self.today)
        self.assertEqual(stockout.quality, MetricQuality.OK)
        self.assertEqual(stockout.value["at_risk_count"], 1)
        self.assertEqual(stockout.value["at_risk_products"], 1)
        self.assertEqual(stockout.value["total_items"], 2)
        self.assertEqual(stockout.value["rate"], 0.5)
        self.assertEqual(stockout.value["at_risk_by_rotation_level"]["high"], 1)
        self.assertFalse(stockout.value["truncated"])

        expiry = compute_expiry_risk(self.facility, self.today)
        self.assertEqual(expiry.quality, MetricQuality.OK)
        self.assertEqual(expiry.value["expiry_risk_units"], 20.0)
        self.assertEqual(expiry.value["items_at_risk"], 1)
        self.assertEqual(expiry.value["total_items"], 2)
        self.assertEqual(expiry.value["total_units"], 70.0)
        self.assertAlmostEqual(expiry.value["rate"], round(20.0 / 70.0, 4))
        self.assertFalse(expiry.value["truncated"])

        # Verify stockout uses days_of_stock (works accurately even for past target_date)
        past_stockout = compute_stockout_risk(
            self.facility,
            self.today - timedelta(days=30),
        )
        self.assertEqual(past_stockout.value["at_risk_count"], 1)

        # Verify bounded truncation sets quality="partial" and expiry_risk prioritizes soonest-expiring lot
        with patch.object(operations, "MAX_INVENTORY_ITEMS", 1):
            truncated_stockout = compute_stockout_risk(self.facility, self.today)
            truncated_expiry = compute_expiry_risk(self.facility, self.today)
        self.assertEqual(truncated_stockout.quality, MetricQuality.PARTIAL)
        self.assertTrue(truncated_stockout.value["truncated"])
        self.assertEqual(truncated_stockout.value["total_items"], 1)
        self.assertEqual(truncated_expiry.quality, MetricQuality.PARTIAL)
        self.assertTrue(truncated_expiry.value["truncated"])
        self.assertEqual(truncated_expiry.value["expiry_risk_units"], 20.0)

        # Soft-deleted Product must be excluded from both computers
        prod_exp.delete()
        after_delete = compute_expiry_risk(self.facility, self.today)
        self.assertEqual(after_delete.value["total_items"], 1)
        self.assertEqual(after_delete.value["expiry_risk_units"], 0.0)

    def test_resource_requests_open_statuses_and_no_data(self):
        empty = compute_resource_requests_open(self.facility, self.today)
        self.assertEqual(empty.quality, MetricQuality.NO_DATA)
        self.assertEqual(empty.value["total"], 0)

        other_facility = self.create_facility(self.user)

        # Completed request only -> total=0 but quality=OK
        ResourceRequest.objects.create(
            origin_facility=self.facility,
            assigned_facility=other_facility,
            title="Past transfer",
            status="completed",
            category="ambulance",
        )
        zero_ok = compute_resource_requests_open(self.facility, self.today)
        self.assertEqual(zero_ok.quality, MetricQuality.OK)
        self.assertEqual(zero_ok.value["total"], 0)

        # Pending emergency request
        ResourceRequest.objects.create(
            origin_facility=self.facility,
            title="Urgent ICU bed",
            status="pending",
            category="bed",
            emergency=True,
        )
        # Approved but unassigned -> counts as open
        ResourceRequest.objects.create(
            origin_facility=self.facility,
            assigned_facility=None,
            title="Oxygen request",
            status="approved",
            category="supply",
            emergency=False,
        )
        # Approved AND assigned -> NOT open
        ResourceRequest.objects.create(
            origin_facility=self.facility,
            assigned_facility=other_facility,
            title="Assigned ambulance",
            status="approved",
            category="ambulance",
            emergency=True,
        )

        result = compute_resource_requests_open(self.facility, self.today)
        self.assertEqual(result.quality, MetricQuality.OK)
        self.assertEqual(
            result.value,
            {
                "total": 2,
                "pending": 1,
                "approved_unassigned": 1,
                "emergency": 1,
                "by_category": {"bed": 1, "supply": 1},
            },
        )

    def test_staff_active_deduplicates_multi_org_and_excludes_inactive_or_service(self):
        # Facility.save() attaches self.user with FACILITY_ADMIN_ROLE to default_internal_organization
        sub_org = self.create_facility_organization(self.facility, name="Urgencias")
        doctor_role = self.create_role(name=DOCTOR_ROLE.name)
        nurse_role = self.create_role(name=NURSE_ROLE.name)
        pharmacist_role = self.create_role(name=PHARMACIST_ROLE.name)
        admin_role = self.create_role(name=FACILITY_ADMIN_ROLE.name)

        # self.user is admin in root org AND doctor in sub_org -> deduplicated once under "doctor"
        self.attach_role_facility_organization_user(sub_org, self.user, doctor_role)

        nurse_user = self.create_user()
        self.attach_role_facility_organization_user(sub_org, nurse_user, nurse_role)

        pharm_user = self.create_user()
        self.attach_role_facility_organization_user(
            self.org, pharm_user, pharmacist_role
        )

        # Excluded users: inactive, service account, soft-deleted
        inactive_user = self.create_user(is_active=False)
        self.attach_role_facility_organization_user(self.org, inactive_user, admin_role)

        service_user = self.create_user(is_service_account=True)
        self.attach_role_facility_organization_user(self.org, service_user, admin_role)

        deleted_user = self.create_user(deleted=True)
        self.attach_role_facility_organization_user(self.org, deleted_user, admin_role)

        result = compute_staff_active(self.facility, self.today)
        self.assertEqual(result.quality, MetricQuality.OK)
        self.assertEqual(result.value["total"], 3)
        self.assertEqual(
            result.value["by_bucket"],
            {
                "doctor": 1,
                "nurse": 1,
                "pharmacist": 1,
                "admin": 0,
                "staff": 0,
                "volunteer": 0,
                "other": 0,
            },
        )
        self.assertEqual(
            result.value["by_role"],
            {
                NURSE_ROLE.name: 1,
                PHARMACIST_ROLE.name: 1,
                DOCTOR_ROLE.name: 1,
            },
        )

        # Removing all memberships -> no_data
        FacilityOrganizationUser.objects.filter(
            organization__facility=self.facility
        ).delete()
        empty = compute_staff_active(self.facility, self.today)
        self.assertEqual(empty.quality, MetricQuality.NO_DATA)
        self.assertEqual(empty.value["total"], 0)
