from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from care.emr.models.organization import Organization
from care.emr.models.responsible import ResponsibleAssignment, ResponsiblePerson
from care.emr.resources.facility.spec import FacilityReadSpec
from care.emr.services.responsible import sync_entity_responsible
from care.security.permissions.organization import OrganizationPermissions
from care.utils.tests.base import CareAPITestBase


class OrganizationResponsibleAPITestCase(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.super_user = self.create_super_user()
        self.user = self.create_user()
        self.list_url = reverse("organization-list")
        self.public_list_url = reverse("govt-organization-list")

    def get_detail_url(self, org_external_id):
        return reverse(
            "organization-detail",
            kwargs={"external_id": org_external_id},
        )

    def get_public_detail_url(self, org_external_id):
        return reverse(
            "govt-organization-detail",
            kwargs={"external_id": org_external_id},
        )

    def get_history_url(self, org_external_id):
        return reverse(
            "organization-responsible-history",
            kwargs={"external_id": org_external_id},
        )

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

    def test_create_asic_without_responsible(self):
        self.client.force_authenticate(user=self.super_user)
        response = self.client.post(
            self.list_url,
            {
                "name": "ASIC Libertad",
                "description": "ASIC sin responsable inicial",
                "org_type": "govt",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("responsible", response.data)
        self.assertIsNone(response.data["responsible"])

        detail_res = self.client.get(self.get_detail_url(response.data["id"]))
        self.assertEqual(detail_res.status_code, 200)
        self.assertIsNone(detail_res.data["responsible"])

        history_res = self.client.get(self.get_history_url(response.data["id"]))
        self.assertEqual(history_res.status_code, 200)
        self.assertEqual(history_res.data["results"], [])
        self.assertEqual(history_res.data["count"], 0)

    def test_create_asic_with_valid_responsible_normalizes_fields(self):
        self.client.force_authenticate(user=self.super_user)
        response = self.client.post(
            self.list_url,
            {
                "name": "ASIC Sucre",
                "description": "ASIC con responsable",
                "org_type": "govt",
                "responsible": self._responsible_payload(),
            },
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

        # List endpoint also returns the active responsible
        list_res = self.client.get(self.list_url)
        self.assertEqual(list_res.status_code, 200)
        created_item = next(
            item
            for item in list_res.data["results"]
            if item["id"] == response.data["id"]
        )
        self.assertEqual(created_item["responsible"]["cedula"], "V-31060856")
        self.assertEqual(
            created_item["responsible"]["full_name"], "Maria Elena Perez Gomez"
        )

    def test_create_asic_with_optional_names_omitted_and_foreign_cedula(self):
        self.client.force_authenticate(user=self.super_user)
        response = self.client.post(
            self.list_url,
            {
                "name": "ASIC Bolivar",
                "org_type": "govt",
                "responsible": {
                    "cedula": "e-81.234.567",
                    "first_name": "Carlos",
                    "first_surname": "Mendoza",
                    "phone_number": "04141234567",
                    "email": "carlos@salud.gob.ve",
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        responsible = response.data["responsible"]
        self.assertEqual(responsible["cedula"], "E-81234567")
        self.assertEqual(responsible["second_name"], "")
        self.assertEqual(responsible["second_surname"], "")
        self.assertEqual(responsible["full_name"], "Carlos Mendoza")

    def test_create_validation_failures_do_not_create_organization(self):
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
                org_name = f"ASIC Invalid {label}"
                response = self.client.post(
                    self.list_url,
                    {
                        "name": org_name,
                        "org_type": "govt",
                        "responsible": bad_responsible,
                    },
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertFalse(Organization.objects.filter(name=org_name).exists())

    def test_non_govt_org_rejects_responsible_and_does_not_create_org(self):
        self.client.force_authenticate(user=self.super_user)
        response = self.client.post(
            self.list_url,
            {
                "name": "Team With Responsible",
                "org_type": "team",
                "responsible": self._responsible_payload(),
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(
            Organization.objects.filter(name="Team With Responsible").exists()
        )

    def test_update_without_responsible_key_preserves_current_responsible(self):
        self.client.force_authenticate(user=self.super_user)
        create_res = self.client.post(
            self.list_url,
            {
                "name": "ASIC Miranda",
                "description": "Initial",
                "org_type": "govt",
                "responsible": self._responsible_payload(),
            },
            format="json",
        )
        self.assertEqual(create_res.status_code, 200)
        org_id = create_res.data["id"]
        original_started_at = create_res.data["responsible"]["started_at"]

        update_res = self.client.put(
            self.get_detail_url(org_id),
            {
                "name": "ASIC Miranda Actualizado",
                "description": "Updated description",
                "org_type": "govt",
                "active": True,
            },
            format="json",
        )
        self.assertEqual(update_res.status_code, 200)
        self.assertEqual(update_res.data["name"], "ASIC Miranda Actualizado")
        self.assertIsNotNone(update_res.data["responsible"])
        self.assertEqual(update_res.data["responsible"]["cedula"], "V-31060856")
        self.assertEqual(
            update_res.data["responsible"]["started_at"], original_started_at
        )

        history_res = self.client.get(self.get_history_url(org_id))
        self.assertEqual(history_res.status_code, 200)
        self.assertEqual(len(history_res.data["results"]), 1)
        self.assertTrue(history_res.data["results"][0]["is_active"])

    def test_update_same_cedula_updates_person_in_place_without_duplicating_history(
        self,
    ):
        self.client.force_authenticate(user=self.super_user)
        create_res = self.client.post(
            self.list_url,
            {
                "name": "ASIC Caracas",
                "org_type": "govt",
                "responsible": self._responsible_payload(),
            },
            format="json",
        )
        self.assertEqual(create_res.status_code, 200)
        org_id = create_res.data["id"]
        person_id = create_res.data["responsible"]["id"]

        update_res = self.client.put(
            self.get_detail_url(org_id),
            {
                "name": "ASIC Caracas",
                "org_type": "govt",
                "active": True,
                "responsible": self._responsible_payload(
                    cedula="v-031060856",
                    first_name="Maria",
                    second_name="Victoria",
                    phone_number="+58 414-999-8888",
                    email="maria.nueva@salud.gob.ve",
                ),
            },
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

        history_res = self.client.get(self.get_history_url(org_id))
        self.assertEqual(history_res.status_code, 200)
        self.assertEqual(len(history_res.data["results"]), 1)
        self.assertTrue(history_res.data["results"][0]["is_active"])
        self.assertIsNone(history_res.data["results"][0]["ended_at"])

    def test_update_different_cedula_rotates_responsible_and_records_history(self):
        self.client.force_authenticate(user=self.super_user)
        create_res = self.client.post(
            self.list_url,
            {
                "name": "ASIC Zulia",
                "org_type": "govt",
                "responsible": self._responsible_payload(cedula="V-12345678"),
            },
            format="json",
        )
        self.assertEqual(create_res.status_code, 200)
        org_id = create_res.data["id"]

        update_res = self.client.put(
            self.get_detail_url(org_id),
            {
                "name": "ASIC Zulia",
                "org_type": "govt",
                "active": True,
                "responsible": self._responsible_payload(
                    cedula="V-23456789",
                    first_name="Jose",
                    second_name="",
                    first_surname="Rojas",
                    second_surname="",
                    phone_number="04161234567",
                    email="jose.rojas@salud.gob.ve",
                ),
            },
            format="json",
        )
        self.assertEqual(update_res.status_code, 200)
        self.assertEqual(update_res.data["responsible"]["cedula"], "V-23456789")
        self.assertEqual(update_res.data["responsible"]["full_name"], "Jose Rojas")

        history_res = self.client.get(self.get_history_url(org_id))
        self.assertEqual(history_res.status_code, 200)
        results = history_res.data["results"]
        self.assertEqual(len(results), 2)
        self.assertTrue(results[0]["is_active"])
        self.assertEqual(results[0]["person"]["cedula"], "V-23456789")
        self.assertIsNone(results[0]["ended_at"])
        self.assertFalse(results[1]["is_active"])
        self.assertEqual(results[1]["person"]["cedula"], "V-12345678")
        self.assertIsNotNone(results[1]["ended_at"])

    def test_update_responsible_null_clears_active_and_preserves_history(self):
        self.client.force_authenticate(user=self.super_user)
        create_res = self.client.post(
            self.list_url,
            {
                "name": "ASIC Aragua",
                "org_type": "govt",
                "responsible": self._responsible_payload(cedula="V-18765432"),
            },
            format="json",
        )
        self.assertEqual(create_res.status_code, 200)
        org_id = create_res.data["id"]

        clear_res = self.client.put(
            self.get_detail_url(org_id),
            {
                "name": "ASIC Aragua",
                "org_type": "govt",
                "active": True,
                "responsible": None,
            },
            format="json",
        )
        self.assertEqual(clear_res.status_code, 200)
        self.assertIsNone(clear_res.data["responsible"])

        detail_res = self.client.get(self.get_detail_url(org_id))
        self.assertEqual(detail_res.status_code, 200)
        self.assertIsNone(detail_res.data["responsible"])

        history_res = self.client.get(self.get_history_url(org_id))
        self.assertEqual(history_res.status_code, 200)
        results = history_res.data["results"]
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["is_active"])
        self.assertIsNotNone(results[0]["ended_at"])
        self.assertEqual(results[0]["person"]["cedula"], "V-18765432")

    def test_exclusivity_across_asics_and_reassignment_flow(self):
        self.client.force_authenticate(user=self.super_user)
        person_a = self._responsible_payload(cedula="V-19111222")
        person_b = self._responsible_payload(
            cedula="V-19333444",
            first_name="Luis",
            first_surname="Diaz",
            email="luis.diaz@salud.gob.ve",
        )

        # Create ASIC A with Person A
        res_a = self.client.post(
            self.list_url,
            {
                "name": "ASIC A",
                "org_type": "govt",
                "responsible": person_a,
            },
            format="json",
        )
        self.assertEqual(res_a.status_code, 200)
        org_a_id = res_a.data["id"]

        # Creating ASIC B with Person A must fail (400) and NOT create ASIC B
        res_b_fail = self.client.post(
            self.list_url,
            {
                "name": "ASIC B Rollback",
                "org_type": "govt",
                "responsible": person_a,
            },
            format="json",
        )
        self.assertEqual(res_b_fail.status_code, 400)
        self.assertFalse(Organization.objects.filter(name="ASIC B Rollback").exists())

        # Create ASIC B without responsible, then try assigning Person A via PUT -> 400 & rollback name
        res_b = self.client.post(
            self.list_url,
            {"name": "ASIC B", "org_type": "govt"},
            format="json",
        )
        self.assertEqual(res_b.status_code, 200)
        org_b_id = res_b.data["id"]

        res_b_update_fail = self.client.put(
            self.get_detail_url(org_b_id),
            {
                "name": "ASIC B Should Rollback",
                "org_type": "govt",
                "active": True,
                "responsible": person_a,
            },
            format="json",
        )
        self.assertEqual(res_b_update_fail.status_code, 400)
        org_b_obj = Organization.objects.get(external_id=org_b_id)
        self.assertEqual(org_b_obj.name, "ASIC B")

        # Replace Person A on ASIC A with Person B -> Person A is now free
        res_a_replace = self.client.put(
            self.get_detail_url(org_a_id),
            {
                "name": "ASIC A",
                "org_type": "govt",
                "active": True,
                "responsible": person_b,
            },
            format="json",
        )
        self.assertEqual(res_a_replace.status_code, 200)

        # Assign Person A to ASIC B -> succeeds
        res_b_assign = self.client.put(
            self.get_detail_url(org_b_id),
            {
                "name": "ASIC B",
                "org_type": "govt",
                "active": True,
                "responsible": person_a,
            },
            format="json",
        )
        self.assertEqual(res_b_assign.status_code, 200)
        self.assertEqual(res_b_assign.data["responsible"]["cedula"], "V-19111222")

        # Clear Person A from ASIC B, then re-assign Person A back to ASIC A -> new active row alongside old closed row
        res_b_clear = self.client.put(
            self.get_detail_url(org_b_id),
            {
                "name": "ASIC B",
                "org_type": "govt",
                "active": True,
                "responsible": None,
            },
            format="json",
        )
        self.assertEqual(res_b_clear.status_code, 200)

        res_a_reassign = self.client.put(
            self.get_detail_url(org_a_id),
            {
                "name": "ASIC A",
                "org_type": "govt",
                "active": True,
                "responsible": person_a,
            },
            format="json",
        )
        self.assertEqual(res_a_reassign.status_code, 200)
        self.assertEqual(res_a_reassign.data["responsible"]["cedula"], "V-19111222")

        history_a = self.client.get(self.get_history_url(org_a_id)).data["results"]
        self.assertEqual(len(history_a), 3)
        self.assertTrue(history_a[0]["is_active"])
        self.assertEqual(history_a[0]["person"]["cedula"], "V-19111222")
        self.assertFalse(history_a[1]["is_active"])
        self.assertEqual(history_a[1]["person"]["cedula"], "V-19333444")
        self.assertFalse(history_a[2]["is_active"])
        self.assertEqual(history_a[2]["person"]["cedula"], "V-19111222")

    def test_soft_deleting_asic_releases_active_responsible(self):
        self.client.force_authenticate(user=self.super_user)
        person_payload = self._responsible_payload(cedula="V-20555666")

        res_a = self.client.post(
            self.list_url,
            {
                "name": "ASIC To Delete",
                "org_type": "govt",
                "responsible": person_payload,
            },
            format="json",
        )
        self.assertEqual(res_a.status_code, 200)
        org_a_id = res_a.data["id"]

        del_res = self.client.delete(self.get_detail_url(org_a_id))
        self.assertEqual(del_res.status_code, 204)

        # Assignment on deleted ASIC is closed, preserving history
        assignment_a = ResponsibleAssignment.objects.get(
            organization__external_id=org_a_id
        )
        self.assertFalse(assignment_a.is_active)
        self.assertIsNotNone(assignment_a.ended_at)

        # Person can now be assigned to ASIC B
        res_b = self.client.post(
            self.list_url,
            {
                "name": "ASIC Replacement",
                "org_type": "govt",
                "responsible": person_payload,
            },
            format="json",
        )
        self.assertEqual(res_b.status_code, 200)
        self.assertEqual(res_b.data["responsible"]["cedula"], "V-20555666")

    def test_public_govt_organization_endpoint_never_exposes_responsible_pii(self):
        self.client.force_authenticate(user=self.super_user)
        create_res = self.client.post(
            self.list_url,
            {
                "name": "ASIC Public Check",
                "org_type": "govt",
                "responsible": self._responsible_payload(cedula="V-21777888"),
            },
            format="json",
        )
        self.assertEqual(create_res.status_code, 200)
        org_id = create_res.data["id"]

        # Unauthenticated public list and detail must NOT include 'responsible'
        self.client.force_authenticate(user=None)
        public_list_res = self.client.get(self.public_list_url)
        self.assertEqual(public_list_res.status_code, 200)
        matching = [
            item for item in public_list_res.data["results"] if item["id"] == org_id
        ]
        self.assertEqual(len(matching), 1)
        self.assertNotIn("responsible", matching[0])

        public_detail_res = self.client.get(self.get_public_detail_url(org_id))
        self.assertEqual(public_detail_res.status_code, 200)
        self.assertNotIn("responsible", public_detail_res.data)

        # Unauthenticated request to responsible_history is rejected
        history_unauth = self.client.get(self.get_history_url(org_id))
        self.assertIn(history_unauth.status_code, (401, 403))

        # OTP patient user cannot see responsible on list and cannot access history
        otp_user = self.create_user()
        otp_user.is_alternative_login = True
        otp_user.save()
        self.client.force_authenticate(user=otp_user)
        otp_list_res = self.client.get(self.list_url)
        self.assertEqual(otp_list_res.status_code, 200)
        otp_matching = [
            item for item in otp_list_res.data["results"] if item["id"] == org_id
        ]
        self.assertEqual(len(otp_matching), 1)
        self.assertNotIn("responsible", otp_matching[0])

        otp_history_res = self.client.get(self.get_history_url(org_id))
        self.assertEqual(otp_history_res.status_code, 403)

    def test_responsible_history_requires_manage_permission_and_supports_pagination(
        self,
    ):
        self.client.force_authenticate(user=self.super_user)
        create_res = self.client.post(
            self.list_url,
            {
                "name": "ASIC Auth History",
                "org_type": "govt",
                "responsible": self._responsible_payload(cedula="V-22111000"),
            },
            format="json",
        )
        self.assertEqual(create_res.status_code, 200)
        org_id = create_res.data["id"]

        # Rotate once so there are 2 history entries
        rotate_res = self.client.put(
            self.get_detail_url(org_id),
            {
                "name": "ASIC Auth History",
                "org_type": "govt",
                "active": True,
                "responsible": self._responsible_payload(
                    cedula="V-22222000",
                    first_name="Sofia",
                    first_surname="Vargas",
                    email="sofia.vargas@salud.gob.ve",
                ),
            },
            format="json",
        )
        self.assertEqual(rotate_res.status_code, 200)

        # Authenticated non-superuser without manage permission is denied (403)
        self.client.force_authenticate(user=self.user)
        unauth_history = self.client.get(self.get_history_url(org_id))
        self.assertEqual(unauth_history.status_code, 403)

        # User with can_manage_organization permission on this org is allowed
        manage_role = self.create_role_with_permissions(
            permissions=[OrganizationPermissions.can_manage_organization.name]
        )
        org_obj = Organization.objects.get(external_id=org_id)
        self.attach_role_organization_user(org_obj, self.user, manage_role)
        allowed_history = self.client.get(f"{self.get_history_url(org_id)}?limit=1")
        self.assertEqual(allowed_history.status_code, 200)
        self.assertEqual(allowed_history.data["count"], 2)
        self.assertEqual(len(allowed_history.data["results"]), 1)
        self.assertTrue(allowed_history.data["results"][0]["is_active"])

    def test_org_type_cannot_be_escalated_or_mutated_on_update(self):
        # Non-superuser with manage permission on a team org cannot escalate team -> govt
        team_org = self.create_organization(name="Team Escalation", org_type="team")
        manage_role = self.create_role_with_permissions(
            permissions=[
                OrganizationPermissions.can_view_organization.name,
                OrganizationPermissions.can_manage_organization.name,
            ]
        )
        self.attach_role_organization_user(team_org, self.user, manage_role)

        self.client.force_authenticate(user=self.user)
        escalate_res = self.client.put(
            self.get_detail_url(team_org.external_id),
            {
                "name": "Team Escalation",
                "org_type": "govt",
                "active": True,
                "responsible": self._responsible_payload(cedula="V-26111222"),
            },
            format="json",
        )
        self.assertEqual(escalate_res.status_code, 403)
        self.assertContains(
            escalate_res, "Organization Type cannot be changed", status_code=403
        )
        team_org.refresh_from_db()
        self.assertEqual(team_org.org_type, "team")
        self.assertFalse(
            ResponsibleAssignment.objects.filter(organization=team_org).exists()
        )

        # Superuser cannot mutate govt -> team leaving an orphaned active responsible
        self.client.force_authenticate(user=self.super_user)
        govt_res = self.client.post(
            self.list_url,
            {
                "name": "ASIC Immutable Type",
                "org_type": "govt",
                "responsible": self._responsible_payload(cedula="V-26333444"),
            },
            format="json",
        )
        self.assertEqual(govt_res.status_code, 200)
        govt_id = govt_res.data["id"]

        mutate_res = self.client.put(
            self.get_detail_url(govt_id),
            {
                "name": "ASIC Immutable Type",
                "org_type": "team",
                "active": True,
            },
            format="json",
        )
        self.assertEqual(mutate_res.status_code, 403)
        govt_org = Organization.objects.get(external_id=govt_id)
        self.assertEqual(govt_org.org_type, "govt")

    def test_authenticated_facility_read_spec_does_not_include_responsible_pii(self):
        self.client.force_authenticate(user=self.super_user)
        create_res = self.client.post(
            self.list_url,
            {
                "name": "ASIC Embedded Facility Check",
                "org_type": "govt",
                "responsible": self._responsible_payload(cedula="V-27555666"),
            },
            format="json",
        )
        self.assertEqual(create_res.status_code, 200)
        asic = Organization.objects.get(external_id=create_res.data["id"])
        facility = self.create_facility(
            user=self.super_user,
            name="Hospital Central",
            geo_organization=asic,
        )

        serialized = FacilityReadSpec.serialize(facility).to_json()
        self.assertEqual(serialized["geo_organization"]["id"], str(asic.external_id))
        self.assertNotIn("responsible", serialized["geo_organization"])


class ResponsibleModelConstraintsTestCase(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.super_user = self.create_super_user()
        self.org = self.create_organization(name="ASIC Constraint Org", org_type="govt")
        self.facility_a = self.create_facility(user=self.super_user, name="Facility A")
        self.facility_b = self.create_facility(user=self.super_user, name="Facility B")
        self.person_1 = ResponsiblePerson.objects.create(
            cedula="V-24111222",
            first_name="Ana",
            first_surname="Silva",
            phone_number="+58 412-111-2222",
            email="ana.silva@salud.gob.ve",
            created_by=self.super_user,
            updated_by=self.super_user,
        )
        self.person_2 = ResponsiblePerson.objects.create(
            cedula="V-24333444",
            first_name="Pedro",
            first_surname="Gomez",
            phone_number="+58 412-333-4444",
            email="pedro.gomez@salud.gob.ve",
            created_by=self.super_user,
            updated_by=self.super_user,
        )

    def test_xor_target_constraint(self):
        # Neither organization nor facility -> IntegrityError
        with self.assertRaises(IntegrityError), transaction.atomic():
            ResponsibleAssignment.objects.create(
                person=self.person_1,
                organization=None,
                facility=None,
                is_active=True,
            )

        # Both organization and facility -> IntegrityError
        with self.assertRaises(IntegrityError), transaction.atomic():
            ResponsibleAssignment.objects.create(
                person=self.person_1,
                organization=self.org,
                facility=self.facility_a,
                is_active=True,
            )

    def test_active_ended_consistency_constraint(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            ResponsibleAssignment.objects.create(
                person=self.person_1,
                facility=self.facility_a,
                is_active=True,
                ended_at=timezone.now(),
            )

        with self.assertRaises(IntegrityError), transaction.atomic():
            ResponsibleAssignment.objects.create(
                person=self.person_1,
                facility=self.facility_a,
                is_active=False,
                ended_at=None,
            )

    def test_facility_uniqueness_constraints_and_cross_entity_coexistence(self):
        # Same person CAN be active on 1 ASIC (organization) AND 1 facility simultaneously
        org_assignment = ResponsibleAssignment.objects.create(
            person=self.person_1,
            organization=self.org,
            is_active=True,
        )
        facility_assignment = ResponsibleAssignment.objects.create(
            person=self.person_1,
            facility=self.facility_a,
            is_active=True,
        )
        self.assertTrue(org_assignment.is_active)
        self.assertTrue(facility_assignment.is_active)

        # Cannot have two active responsibles on the same facility
        with self.assertRaises(IntegrityError), transaction.atomic():
            ResponsibleAssignment.objects.create(
                person=self.person_2,
                facility=self.facility_a,
                is_active=True,
            )

        # Same person cannot be active on two facilities simultaneously
        with self.assertRaises(IntegrityError), transaction.atomic():
            ResponsibleAssignment.objects.create(
                person=self.person_1,
                facility=self.facility_b,
                is_active=True,
            )

    def test_sync_entity_responsible_supports_facility_target(self):
        assignment = sync_entity_responsible(
            target=self.facility_a,
            target_field="facility",
            responsible_data={
                "cedula": "25.999.888",
                "first_name": "Elena",
                "first_surname": "Torres",
                "phone_number": "04145556677",
                "email": "elena.torres@salud.gob.ve",
            },
            user=self.super_user,
        )
        self.assertIsNotNone(assignment)
        self.assertEqual(assignment.facility_id, self.facility_a.id)
        self.assertIsNone(assignment.organization_id)
        self.assertEqual(assignment.person.cedula, "V-25999888")
        self.assertTrue(assignment.is_active)
