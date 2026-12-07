from django.urls import reverse

from care.emr.models.organization import FacilityOrganization
from care.emr.models.responsible import ResponsibleAssignment
from care.emr.resources.facility.spec import FacilityReadSpec
from care.facility.models.facility import (
    REVERSE_FACILITY_CLASSIFICATIONS,
    REVERSE_FACILITY_TYPES,
    Facility,
)
from care.security.permissions.facility import FacilityPermissions
from care.utils.tests.base import CareAPITestBase

HOSPITAL_TYPE_LABEL = REVERSE_FACILITY_TYPES[2]


class FacilityResponsibleAPITestCase(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.super_user = self.create_super_user()
        self.user = self.create_user()
        self.geo_organization = self.create_organization(
            name="ASIC Salud Central", org_type="govt"
        )
        self.list_url = reverse("facility-list")
        self.public_list_url = reverse("getallfacilities-list")
        self.org_list_url = reverse("organization-list")

    def get_detail_url(self, facility_external_id):
        return reverse(
            "facility-detail",
            kwargs={"external_id": facility_external_id},
        )

    def get_public_detail_url(self, facility_external_id):
        return reverse(
            "getallfacilities-detail",
            kwargs={"external_id": facility_external_id},
        )

    def get_history_url(self, facility_external_id):
        return reverse(
            "facility-responsible-history",
            kwargs={"external_id": facility_external_id},
        )

    def _facility_payload(self, **overrides):
        payload = {
            "name": "Hospital Universitario Central",
            "description": "Centro de salud de referencia",
            "facility_type": HOSPITAL_TYPE_LABEL,
            "classification": REVERSE_FACILITY_CLASSIFICATIONS[1],
            "address": "Av. Principal 100",
            "pincode": 3101,
            "phone_number": "+582125551234",
            "is_public": True,
            "geo_organization": str(self.geo_organization.external_id),
            "features": [],
        }
        payload.update(overrides)
        return payload

    def _responsible_payload(self, **overrides):
        payload = {
            "cedula": "31.060.856",
            "first_name": "Maria",
            "second_name": "Elena",
            "first_surname": "Perez",
            "second_surname": "Gomez",
            "phone_number": "+58 412-555-1234",
            "email": "Maria.Perez@Salud.Gob.VE",
        }
        payload.update(overrides)
        return payload

    def test_create_facility_without_responsible(self):
        self.client.force_authenticate(user=self.super_user)
        response = self.client.post(
            self.list_url,
            self._facility_payload(name="Hospital Sin Responsable"),
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("responsible", response.data)
        self.assertIsNone(response.data["responsible"])

        facility_id = response.data["id"]
        detail_res = self.client.get(self.get_detail_url(facility_id))
        self.assertEqual(detail_res.status_code, 200)
        self.assertIsNone(detail_res.data["responsible"])

        history_res = self.client.get(self.get_history_url(facility_id))
        self.assertEqual(history_res.status_code, 200)
        self.assertEqual(history_res.data["results"], [])
        self.assertEqual(history_res.data["count"], 0)

    def test_create_facility_with_valid_responsible_normalizes_fields(self):
        self.client.force_authenticate(user=self.super_user)
        response = self.client.post(
            self.list_url,
            self._facility_payload(
                name="Hospital Con Responsable",
                responsible=self._responsible_payload(),
            ),
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        responsible = response.data["responsible"]
        self.assertIsNotNone(responsible)
        self.assertEqual(responsible["cedula"], "V-31060856")
        self.assertEqual(responsible["first_name"], "Maria")
        self.assertEqual(responsible["second_name"], "Elena")
        self.assertEqual(responsible["first_surname"], "Perez")
        self.assertEqual(responsible["second_surname"], "Gomez")
        self.assertEqual(responsible["full_name"], "Maria Elena Perez Gomez")
        self.assertEqual(responsible["phone_number"], "+58 412-555-1234")
        self.assertEqual(responsible["email"], "maria.perez@salud.gob.ve")
        self.assertIsNotNone(responsible["id"])
        self.assertIsNotNone(responsible["started_at"])

        facility_id = response.data["id"]

        # Retrieve endpoint returns active responsible
        detail_res = self.client.get(self.get_detail_url(facility_id))
        self.assertEqual(detail_res.status_code, 200)
        self.assertEqual(detail_res.data["responsible"]["cedula"], "V-31060856")
        self.assertEqual(
            detail_res.data["responsible"]["full_name"], "Maria Elena Perez Gomez"
        )

        # List endpoint also returns active responsible
        list_res = self.client.get(self.list_url)
        self.assertEqual(list_res.status_code, 200)
        created_item = next(
            item for item in list_res.data["results"] if item["id"] == facility_id
        )
        self.assertEqual(created_item["responsible"]["cedula"], "V-31060856")
        self.assertEqual(
            created_item["responsible"]["full_name"], "Maria Elena Perez Gomez"
        )

    def test_create_facility_with_optional_names_omitted_and_foreign_cedula(self):
        self.client.force_authenticate(user=self.super_user)
        response = self.client.post(
            self.list_url,
            self._facility_payload(
                name="Clinica Bolivar",
                responsible={
                    "cedula": "e-81.234.567",
                    "first_name": "Carlos",
                    "first_surname": "Mendoza",
                    "phone_number": "04141234567",
                    "email": "carlos@salud.gob.ve",
                },
            ),
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        responsible = response.data["responsible"]
        self.assertEqual(responsible["cedula"], "E-81234567")
        self.assertEqual(responsible["second_name"], "")
        self.assertEqual(responsible["second_surname"], "")
        self.assertEqual(responsible["full_name"], "Carlos Mendoza")

    def test_create_validation_failures_do_not_create_facility(self):
        self.client.force_authenticate(user=self.super_user)
        invalid_cases = [
            (
                "missing_cedula",
                {k: v for k, v in self._responsible_payload().items() if k != "cedula"},
            ),
            (
                "missing_first_name",
                self._responsible_payload(first_name="   "),
            ),
            (
                "missing_first_surname",
                self._responsible_payload(first_surname=""),
            ),
            (
                "missing_phone_number",
                self._responsible_payload(phone_number=""),
            ),
            (
                "missing_email",
                self._responsible_payload(email=""),
            ),
            (
                "invalid_cedula_prefix",
                self._responsible_payload(cedula="X-12345678"),
            ),
            (
                "invalid_cedula_short",
                self._responsible_payload(cedula="1234"),
            ),
            (
                "invalid_cedula_garbage_letters",
                self._responsible_payload(cedula="V-3106abc8"),
            ),
            (
                "invalid_email",
                self._responsible_payload(email="not-an-email"),
            ),
            (
                "invalid_phone_letters",
                self._responsible_payload(phone_number="abc-1234567"),
            ),
            (
                "invalid_phone_short",
                self._responsible_payload(phone_number="123456"),
            ),
        ]

        for label, bad_responsible in invalid_cases:
            with self.subTest(case=label):
                facility_name = f"Facility Invalid {label}"
                response = self.client.post(
                    self.list_url,
                    self._facility_payload(
                        name=facility_name,
                        responsible=bad_responsible,
                    ),
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertFalse(Facility.objects.filter(name=facility_name).exists())

    def test_update_without_responsible_key_preserves_current_responsible(self):
        self.client.force_authenticate(user=self.super_user)
        create_res = self.client.post(
            self.list_url,
            self._facility_payload(
                name="Hospital Miranda",
                responsible=self._responsible_payload(),
            ),
            format="json",
        )
        self.assertEqual(create_res.status_code, 200)
        facility_id = create_res.data["id"]
        original_started_at = create_res.data["responsible"]["started_at"]

        update_res = self.client.put(
            self.get_detail_url(facility_id),
            self._facility_payload(
                name="Hospital Miranda Actualizado",
                description="Updated description",
            ),
            format="json",
        )
        self.assertEqual(update_res.status_code, 200)
        self.assertEqual(update_res.data["name"], "Hospital Miranda Actualizado")
        self.assertIsNotNone(update_res.data["responsible"])
        self.assertEqual(update_res.data["responsible"]["cedula"], "V-31060856")
        self.assertEqual(
            update_res.data["responsible"]["started_at"], original_started_at
        )

        history_res = self.client.get(self.get_history_url(facility_id))
        self.assertEqual(history_res.status_code, 200)
        self.assertEqual(len(history_res.data["results"]), 1)
        self.assertTrue(history_res.data["results"][0]["is_active"])

    def test_update_same_cedula_updates_person_in_place_without_duplicating_history(
        self,
    ):
        self.client.force_authenticate(user=self.super_user)
        create_res = self.client.post(
            self.list_url,
            self._facility_payload(
                name="Hospital Caracas",
                responsible=self._responsible_payload(),
            ),
            format="json",
        )
        self.assertEqual(create_res.status_code, 200)
        facility_id = create_res.data["id"]
        person_id = create_res.data["responsible"]["id"]

        update_res = self.client.put(
            self.get_detail_url(facility_id),
            self._facility_payload(
                name="Hospital Caracas",
                responsible=self._responsible_payload(
                    cedula="v-031060856",
                    first_name="Maria",
                    second_name="Victoria",
                    phone_number="+58 414-999-8888",
                    email="maria.nueva@salud.gob.ve",
                ),
            ),
            format="json",
        )
        self.assertEqual(update_res.status_code, 200)
        self.assertEqual(update_res.data["responsible"]["id"], person_id)
        self.assertEqual(update_res.data["responsible"]["second_name"], "Victoria")
        self.assertEqual(
            update_res.data["responsible"]["phone_number"], "+58 414-999-8888"
        )
        self.assertEqual(
            update_res.data["responsible"]["email"], "maria.nueva@salud.gob.ve"
        )

        history_res = self.client.get(self.get_history_url(facility_id))
        self.assertEqual(history_res.status_code, 200)
        self.assertEqual(len(history_res.data["results"]), 1)
        self.assertTrue(history_res.data["results"][0]["is_active"])
        self.assertIsNone(history_res.data["results"][0]["ended_at"])

    def test_update_different_cedula_rotates_responsible_and_records_history(self):
        self.client.force_authenticate(user=self.super_user)
        create_res = self.client.post(
            self.list_url,
            self._facility_payload(
                name="Hospital Zulia",
                responsible=self._responsible_payload(cedula="V-12345678"),
            ),
            format="json",
        )
        self.assertEqual(create_res.status_code, 200)
        facility_id = create_res.data["id"]

        update_res = self.client.put(
            self.get_detail_url(facility_id),
            self._facility_payload(
                name="Hospital Zulia",
                responsible=self._responsible_payload(
                    cedula="V-23456789",
                    first_name="Jose",
                    second_name="",
                    first_surname="Rojas",
                    second_surname="",
                    phone_number="04161234567",
                    email="jose.rojas@salud.gob.ve",
                ),
            ),
            format="json",
        )
        self.assertEqual(update_res.status_code, 200)
        self.assertEqual(update_res.data["responsible"]["cedula"], "V-23456789")
        self.assertEqual(update_res.data["responsible"]["full_name"], "Jose Rojas")

        history_res = self.client.get(self.get_history_url(facility_id))
        self.assertEqual(history_res.status_code, 200)
        self.assertEqual(history_res.data["count"], 2)
        results = history_res.data["results"]
        self.assertEqual(len(results), 2)
        self.assertTrue(results[0]["is_active"])
        self.assertEqual(results[0]["person"]["cedula"], "V-23456789")
        self.assertIsNone(results[0]["ended_at"])
        self.assertFalse(results[1]["is_active"])
        self.assertEqual(results[1]["person"]["cedula"], "V-12345678")
        self.assertIsNotNone(results[1]["ended_at"])

        # Pagination works as expected
        paged_res = self.client.get(f"{self.get_history_url(facility_id)}?limit=1")
        self.assertEqual(paged_res.status_code, 200)
        self.assertEqual(paged_res.data["count"], 2)
        self.assertEqual(len(paged_res.data["results"]), 1)
        self.assertTrue(paged_res.data["results"][0]["is_active"])

    def test_update_responsible_null_clears_active_and_preserves_history(self):
        self.client.force_authenticate(user=self.super_user)
        create_res = self.client.post(
            self.list_url,
            self._facility_payload(
                name="Hospital Aragua",
                responsible=self._responsible_payload(cedula="V-18765432"),
            ),
            format="json",
        )
        self.assertEqual(create_res.status_code, 200)
        facility_id = create_res.data["id"]

        clear_res = self.client.put(
            self.get_detail_url(facility_id),
            self._facility_payload(
                name="Hospital Aragua",
                responsible=None,
            ),
            format="json",
        )
        self.assertEqual(clear_res.status_code, 200)
        self.assertIsNone(clear_res.data["responsible"])

        detail_res = self.client.get(self.get_detail_url(facility_id))
        self.assertEqual(detail_res.status_code, 200)
        self.assertIsNone(detail_res.data["responsible"])

        history_res = self.client.get(self.get_history_url(facility_id))
        self.assertEqual(history_res.status_code, 200)
        results = history_res.data["results"]
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["is_active"])
        self.assertIsNotNone(results[0]["ended_at"])
        self.assertEqual(results[0]["person"]["cedula"], "V-18765432")

    def test_exclusivity_across_facilities_and_reassignment_flow(self):
        self.client.force_authenticate(user=self.super_user)
        person_a = self._responsible_payload(cedula="V-19111222")
        person_b = self._responsible_payload(
            cedula="V-19333444",
            first_name="Luis",
            first_surname="Diaz",
            email="luis.diaz@salud.gob.ve",
        )

        # Create Facility A with Person A
        res_a = self.client.post(
            self.list_url,
            self._facility_payload(name="Facility A", responsible=person_a),
            format="json",
        )
        self.assertEqual(res_a.status_code, 200)
        facility_a_id = res_a.data["id"]

        # Creating Facility B with Person A must fail (400), NOT create Facility B,
        # and NOT leak Facility A's name in the error response.
        res_b_fail = self.client.post(
            self.list_url,
            self._facility_payload(name="Facility B Rollback", responsible=person_a),
            format="json",
        )
        self.assertEqual(res_b_fail.status_code, 400)
        self.assertNotIn("Facility A", str(res_b_fail.data))
        self.assertIn(
            "already the active responsible for another facility", str(res_b_fail.data)
        )
        self.assertFalse(Facility.objects.filter(name="Facility B Rollback").exists())

        # Create Facility B without responsible, then try assigning Person A via PUT -> 400 & rollback name
        res_b = self.client.post(
            self.list_url,
            self._facility_payload(name="Facility B"),
            format="json",
        )
        self.assertEqual(res_b.status_code, 200)
        facility_b_id = res_b.data["id"]

        res_b_update_fail = self.client.put(
            self.get_detail_url(facility_b_id),
            self._facility_payload(
                name="Facility B Should Rollback",
                responsible=person_a,
            ),
            format="json",
        )
        self.assertEqual(res_b_update_fail.status_code, 400)
        facility_b_obj = Facility.objects.get(external_id=facility_b_id)
        self.assertEqual(facility_b_obj.name, "Facility B")

        # Replace Person A on Facility A with Person B -> Person A is now free
        res_a_replace = self.client.put(
            self.get_detail_url(facility_a_id),
            self._facility_payload(name="Facility A", responsible=person_b),
            format="json",
        )
        self.assertEqual(res_a_replace.status_code, 200)

        # Assign Person A to Facility B -> succeeds
        res_b_assign = self.client.put(
            self.get_detail_url(facility_b_id),
            self._facility_payload(name="Facility B", responsible=person_a),
            format="json",
        )
        self.assertEqual(res_b_assign.status_code, 200)
        self.assertEqual(res_b_assign.data["responsible"]["cedula"], "V-19111222")

        # Clear Person A from Facility B, then re-assign Person A back to Facility A -> appends history
        res_b_clear = self.client.put(
            self.get_detail_url(facility_b_id),
            self._facility_payload(name="Facility B", responsible=None),
            format="json",
        )
        self.assertEqual(res_b_clear.status_code, 200)

        res_a_reassign = self.client.put(
            self.get_detail_url(facility_a_id),
            self._facility_payload(name="Facility A", responsible=person_a),
            format="json",
        )
        self.assertEqual(res_a_reassign.status_code, 200)
        self.assertEqual(res_a_reassign.data["responsible"]["cedula"], "V-19111222")

        history_a = self.client.get(self.get_history_url(facility_a_id)).data["results"]
        self.assertEqual(len(history_a), 3)
        self.assertTrue(history_a[0]["is_active"])
        self.assertEqual(history_a[0]["person"]["cedula"], "V-19111222")
        self.assertFalse(history_a[1]["is_active"])
        self.assertEqual(history_a[1]["person"]["cedula"], "V-19333444")
        self.assertFalse(history_a[2]["is_active"])
        self.assertEqual(history_a[2]["person"]["cedula"], "V-19111222")

    def test_cross_entity_coexistence_between_asic_and_facility(self):
        self.client.force_authenticate(user=self.super_user)
        shared_person = self._responsible_payload(cedula="V-25111222")

        # Assign person as active responsible of ASIC 1
        asic_1_res = self.client.post(
            self.org_list_url,
            {
                "name": "ASIC Coexistence 1",
                "org_type": "govt",
                "responsible": shared_person,
            },
            format="json",
        )
        self.assertEqual(asic_1_res.status_code, 200)
        self.assertEqual(asic_1_res.data["responsible"]["cedula"], "V-25111222")

        # Same person CAN simultaneously be active responsible of Facility 1
        facility_1_res = self.client.post(
            self.list_url,
            self._facility_payload(
                name="Facility Coexistence 1",
                responsible=shared_person,
            ),
            format="json",
        )
        self.assertEqual(facility_1_res.status_code, 200)
        self.assertEqual(facility_1_res.data["responsible"]["cedula"], "V-25111222")

        # Still blocked from being assigned to a 2nd ASIC
        asic_2_res = self.client.post(
            self.org_list_url,
            {
                "name": "ASIC Coexistence 2",
                "org_type": "govt",
                "responsible": shared_person,
            },
            format="json",
        )
        self.assertEqual(asic_2_res.status_code, 400)

        # Still blocked from being assigned to a 2nd Facility
        facility_2_res = self.client.post(
            self.list_url,
            self._facility_payload(
                name="Facility Coexistence 2",
                responsible=shared_person,
            ),
            format="json",
        )
        self.assertEqual(facility_2_res.status_code, 400)
        self.assertFalse(
            Facility.objects.filter(name="Facility Coexistence 2").exists()
        )

    def test_soft_deleting_facility_releases_active_responsible(self):
        self.client.force_authenticate(user=self.super_user)
        person_payload = self._responsible_payload(cedula="V-20555666")

        res_a = self.client.post(
            self.list_url,
            self._facility_payload(
                name="Facility To Delete",
                responsible=person_payload,
            ),
            format="json",
        )
        self.assertEqual(res_a.status_code, 200)
        facility_a_id = res_a.data["id"]

        del_res = self.client.delete(self.get_detail_url(facility_a_id))
        self.assertEqual(del_res.status_code, 204)

        # Assignment on deleted Facility is closed, preserving history
        assignment_a = ResponsibleAssignment.objects.get(
            facility__external_id=facility_a_id
        )
        self.assertFalse(assignment_a.is_active)
        self.assertIsNotNone(assignment_a.ended_at)

        # Person can now be assigned to Facility B
        res_b = self.client.post(
            self.list_url,
            self._facility_payload(
                name="Facility Replacement",
                responsible=person_payload,
            ),
            format="json",
        )
        self.assertEqual(res_b.status_code, 200)
        self.assertEqual(res_b.data["responsible"]["cedula"], "V-20555666")

    def test_responsible_history_authorization_and_pagination(self):
        self.client.force_authenticate(user=self.super_user)
        create_res = self.client.post(
            self.list_url,
            self._facility_payload(
                name="Facility Auth History",
                responsible=self._responsible_payload(cedula="V-22111000"),
            ),
            format="json",
        )
        self.assertEqual(create_res.status_code, 200)
        facility_id = create_res.data["id"]

        # Rotate once so there are 2 history entries
        rotate_res = self.client.put(
            self.get_detail_url(facility_id),
            self._facility_payload(
                name="Facility Auth History",
                responsible=self._responsible_payload(
                    cedula="V-22222000",
                    first_name="Sofia",
                    first_surname="Vargas",
                    email="sofia.vargas@salud.gob.ve",
                ),
            ),
            format="json",
        )
        self.assertEqual(rotate_res.status_code, 200)

        # Superuser can view responsible history
        super_history = self.client.get(self.get_history_url(facility_id))
        self.assertEqual(super_history.status_code, 200)
        self.assertEqual(super_history.data["count"], 2)

        facility_obj = Facility.objects.get(external_id=facility_id)
        root_org = FacilityOrganization.objects.get(
            facility=facility_obj, org_type="root"
        )

        # Regular facility user without can_update_facility permission -> 403
        read_only_user = self.create_user()
        read_role = self.create_role_with_permissions(
            permissions=[FacilityPermissions.can_read_facility.name]
        )
        self.attach_role_facility_organization_user(root_org, read_only_user, read_role)
        self.client.force_authenticate(user=read_only_user)
        forbidden_history = self.client.get(self.get_history_url(facility_id))
        self.assertEqual(forbidden_history.status_code, 403)

        # User with can_update_facility permission on the facility -> 200
        update_user = self.create_user()
        update_role = self.create_role_with_permissions(
            permissions=[
                FacilityPermissions.can_read_facility.name,
                FacilityPermissions.can_update_facility.name,
            ]
        )
        self.attach_role_facility_organization_user(root_org, update_user, update_role)
        self.client.force_authenticate(user=update_user)
        allowed_history = self.client.get(
            f"{self.get_history_url(facility_id)}?limit=1"
        )
        self.assertEqual(allowed_history.status_code, 200)
        self.assertEqual(allowed_history.data["count"], 2)
        self.assertEqual(len(allowed_history.data["results"]), 1)
        self.assertTrue(allowed_history.data["results"][0]["is_active"])

        # Unauthenticated request is rejected
        self.client.force_authenticate(user=None)
        unauth_history = self.client.get(self.get_history_url(facility_id))
        self.assertIn(unauth_history.status_code, (401, 403))

    def test_public_endpoints_and_facility_read_spec_never_expose_responsible_pii(self):
        self.client.force_authenticate(user=self.super_user)
        create_res = self.client.post(
            self.list_url,
            self._facility_payload(
                name="Facility Public Check",
                is_public=True,
                responsible=self._responsible_payload(cedula="V-21777888"),
            ),
            format="json",
        )
        self.assertEqual(create_res.status_code, 200)
        facility_id = create_res.data["id"]

        # Unauthenticated public list (/api/v1/getallfacilities/) must NOT expose 'responsible'
        self.client.force_authenticate(user=None)
        public_list_res = self.client.get(self.public_list_url)
        self.assertEqual(public_list_res.status_code, 200)
        matching = [
            item
            for item in public_list_res.data["results"]
            if item["id"] == facility_id
        ]
        self.assertEqual(len(matching), 1)
        self.assertNotIn("responsible", matching[0])

        # Unauthenticated public detail must NOT expose 'responsible'
        public_detail_res = self.client.get(self.get_public_detail_url(facility_id))
        self.assertEqual(public_detail_res.status_code, 200)
        self.assertNotIn("responsible", public_detail_res.data)

        # FacilityReadSpec (used by ResourceRequestViewSet) must NOT include 'responsible'
        facility_obj = Facility.objects.get(external_id=facility_id)
        serialized = FacilityReadSpec.serialize(facility_obj).to_json()
        self.assertNotIn("responsible", serialized)
        self.assertNotIn("responsible", serialized["geo_organization"])

        # Alternative login (OTP) user falls back to FacilityReadSpec (no 'responsible')
        otp_user = self.create_user()
        otp_user.is_alternative_login = True
        otp_user.save()
        root_org = FacilityOrganization.objects.get(
            facility=facility_obj, org_type="root"
        )
        read_role = self.create_role_with_permissions(
            permissions=[FacilityPermissions.can_read_facility.name]
        )
        self.attach_role_facility_organization_user(root_org, otp_user, read_role)
        self.client.force_authenticate(user=otp_user)

        otp_list_res = self.client.get(self.list_url)
        self.assertEqual(otp_list_res.status_code, 200)
        otp_matching = [
            item for item in otp_list_res.data["results"] if item["id"] == facility_id
        ]
        self.assertEqual(len(otp_matching), 1)
        self.assertNotIn("responsible", otp_matching[0])

        otp_detail_res = self.client.get(self.get_detail_url(facility_id))
        self.assertEqual(otp_detail_res.status_code, 200)
        self.assertNotIn("responsible", otp_detail_res.data)

        # Alternative login (OTP) user is denied responsible_history even with update role
        update_role = self.create_role_with_permissions(
            permissions=[FacilityPermissions.can_update_facility.name]
        )
        self.attach_role_facility_organization_user(root_org, otp_user, update_role)
        otp_history_res = self.client.get(self.get_history_url(facility_id))
        self.assertEqual(otp_history_res.status_code, 403)

    def test_non_superuser_cannot_overwrite_shared_responsible_person_pii(self):
        self.client.force_authenticate(user=self.super_user)
        shared_person = self._responsible_payload(
            cedula="V-26555111",
            first_name="Carmen",
            second_name="Lucia",
            first_surname="Salazar",
            second_surname="Rivas",
            phone_number="+58 412-111-2233",
            email="carmen.salazar@salud.gob.ve",
        )

        # Create ASIC with shared_person as active responsible
        asic_res = self.client.post(
            self.org_list_url,
            {
                "name": "ASIC Shared Person Check",
                "org_type": "govt",
                "responsible": shared_person,
            },
            format="json",
        )
        self.assertEqual(asic_res.status_code, 200)
        asic_id = asic_res.data["id"]

        # Create a facility without responsible and grant a non-superuser can_update_facility
        facility_res = self.client.post(
            self.list_url,
            self._facility_payload(name="Hospital Shared Person Check"),
            format="json",
        )
        self.assertEqual(facility_res.status_code, 200)
        facility_id = facility_res.data["id"]
        facility_obj = Facility.objects.get(external_id=facility_id)
        root_org = FacilityOrganization.objects.get(
            facility=facility_obj, org_type="root"
        )

        facility_admin = self.create_user()
        update_role = self.create_role_with_permissions(
            permissions=[
                FacilityPermissions.can_read_facility.name,
                FacilityPermissions.can_update_facility.name,
            ]
        )
        self.attach_role_facility_organization_user(
            root_org, facility_admin, update_role
        )

        # Non-superuser attempting to assign shared_person's cédula with tampered PII -> 400
        self.client.force_authenticate(user=facility_admin)
        tamper_res = self.client.put(
            self.get_detail_url(facility_id),
            self._facility_payload(
                name="Hospital Shared Person Check",
                responsible={
                    **shared_person,
                    "phone_number": "+58 424-999-0000",
                    "email": "tampered@evil.example",
                },
            ),
            format="json",
        )
        self.assertEqual(tamper_res.status_code, 400)
        self.assertIn(
            "do not have permission to modify personal details", str(tamper_res.data)
        )

        # Verify ASIC responsible's PII was NOT modified
        self.client.force_authenticate(user=self.super_user)
        asic_detail = self.client.get(
            reverse("organization-detail", kwargs={"external_id": asic_id})
        )
        self.assertEqual(asic_detail.status_code, 200)
        self.assertEqual(
            asic_detail.data["responsible"]["phone_number"], "+58 412-111-2233"
        )
        self.assertEqual(
            asic_detail.data["responsible"]["email"], "carmen.salazar@salud.gob.ve"
        )

        # Non-superuser assigning shared_person with matching PII -> succeeds cleanly
        self.client.force_authenticate(user=facility_admin)
        link_res = self.client.put(
            self.get_detail_url(facility_id),
            self._facility_payload(
                name="Hospital Shared Person Check",
                responsible=shared_person,
            ),
            format="json",
        )
        self.assertEqual(link_res.status_code, 200)
        self.assertEqual(link_res.data["responsible"]["cedula"], "V-26555111")
        self.assertEqual(
            link_res.data["responsible"]["email"], "carmen.salazar@salud.gob.ve"
        )

        # Superuser CAN update the shared ResponsiblePerson's contact details
        self.client.force_authenticate(user=self.super_user)
        super_update_res = self.client.put(
            self.get_detail_url(facility_id),
            self._facility_payload(
                name="Hospital Shared Person Check",
                responsible={
                    **shared_person,
                    "phone_number": "+58 414-777-8899",
                    "email": "carmen.updated@salud.gob.ve",
                },
            ),
            format="json",
        )
        self.assertEqual(super_update_res.status_code, 200)
        self.assertEqual(
            super_update_res.data["responsible"]["phone_number"], "+58 414-777-8899"
        )
        self.assertEqual(
            super_update_res.data["responsible"]["email"], "carmen.updated@salud.gob.ve"
        )
