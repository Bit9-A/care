from datetime import date
from uuid import uuid4

from drf_spectacular.generators import SchemaGenerator
from rest_framework import status

from care.emr.models.organization import OrganizationUser
from care.security.roles.role import ADMIN_ROLE
from care.utils.tests.base import CareAPITestBase
from indicators.models import MetricQuality, MetricSnapshot


class IndicatorsReadAPITests(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.superuser = self.create_super_user()
        self.owner_a = self.create_user()
        self.owner_b = self.create_user()
        self.asic_user = self.create_user()
        self.admin_role = self.create_role(name=ADMIN_ROLE.name)

        self.state_org = self.create_organization(
            name="Estado Tachira", org_type="govt"
        )
        self.asic_a = self.create_organization(
            name="ASIC San Cristobal",
            org_type="govt",
            parent=self.state_org,
        )
        self.asic_b = self.create_organization(
            name="ASIC Rubio",
            org_type="govt",
            parent=self.state_org,
        )

        # Grant asic_user access strictly to ASIC A
        OrganizationUser.objects.create(
            organization=self.asic_a,
            user=self.asic_user,
            role=self.admin_role,
        )

        self.fac_a1 = self.create_facility(
            self.owner_a,
            name="Hospital Alpha",
            geo_organization=self.asic_a,
        )
        self.fac_a2 = self.create_facility(
            self.owner_a,
            name="Ambulatorio Beta",
            geo_organization=self.asic_a,
        )
        self.fac_b1 = self.create_facility(
            self.owner_b,
            name="Clinica Gamma",
            geo_organization=self.asic_b,
        )
        self.fac_deleted = self.create_facility(
            self.owner_a,
            name="Deleted Hospital",
            geo_organization=self.asic_a,
        )
        self.fac_deleted.delete()

        self.fac_inactive = self.create_facility(
            self.owner_a,
            name="Inactive Hospital",
            geo_organization=self.asic_a,
            is_active=False,
        )

        self.d1 = date(2026, 12, 7)
        self.d2 = date(2026, 12, 8)

    def test_authentication_required_for_all_endpoints(self):
        endpoints = [
            "/api/indicators/summary/",
            f"/api/indicators/timeseries/?facility={self.fac_a1.external_id}&key=occupancy_current",
            f"/api/indicators/rollup/?org={self.asic_a.external_id}&key=occupancy_current",
            "/api/indicators/radar/?key=stockout_risk",
        ]
        for url in endpoints:
            response = self.client.get(url)
            # CARE's CustomJWTAuthentication.authenticate_header returns "" so DRF returns 403
            self.assertEqual(
                response.status_code,
                status.HTTP_403_FORBIDDEN,
                f"Expected 403 for anonymous request to {url}",
            )

    def test_summary_visibility_as_of_and_zero_snapshot_facilities(self):
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d1,
            key="occupancy_current",
            value={"rate": 0.5, "occupied": 1, "total": 2},
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="occupancy_current",
            value={"rate": 0.75, "occupied": 3, "total": 4},
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_b1,
            date=self.d2,
            key="occupancy_current",
            value={"rate": 0.9, "occupied": 9, "total": 10},
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_deleted,
            date=self.d2,
            key="occupancy_current",
            value={"rate": 1.0, "occupied": 5, "total": 5},
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_inactive,
            date=self.d2,
            key="occupancy_current",
            value={"rate": 1.0, "occupied": 5, "total": 5},
            quality=MetricQuality.OK,
        )

        # ASIC A user sees fac_a1 and fac_a2 (even though fac_a2 has zero snapshots), never fac_b1/deleted/inactive
        self.client.force_authenticate(user=self.asic_user)
        resp = self.client.get("/api/indicators/summary/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["facilities_count"], 2)
        returned_fac_ids = {item["facility"] for item in resp.data["facilities"]}
        self.assertEqual(
            returned_fac_ids,
            {str(self.fac_a1.external_id), str(self.fac_a2.external_id)},
        )
        self.assertEqual(resp.data["count"], 1)
        self.assertEqual(resp.data["results"][0]["date"], "2026-12-08")
        self.assertEqual(resp.data["results"][0]["value"]["occupied"], 3)

        # "as of" d1 returns the d1 snapshot, not d2
        resp_d1 = self.client.get("/api/indicators/summary/?date=2026-12-07")
        self.assertEqual(resp_d1.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_d1.data["as_of"], "2026-12-07")
        self.assertEqual(resp_d1.data["results"][0]["date"], "2026-12-07")
        self.assertEqual(resp_d1.data["results"][0]["value"]["occupied"], 1)

        # Superuser with asics filter covering both ASICs sees all 3 active facilities
        self.client.force_authenticate(user=self.superuser)
        resp_asics = self.client.get(
            f"/api/indicators/summary/?asics={self.asic_a.external_id},{self.asic_b.external_id}&keys=occupancy_current"
        )
        self.assertEqual(resp_asics.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_asics.data["facilities_count"], 3)
        self.assertEqual(resp_asics.data["count"], 2)

        # Invalid keys / date -> 400; unknown org -> 404
        self.assertEqual(
            self.client.get("/api/indicators/summary/?keys=bad_key").status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.get("/api/indicators/summary/?date=bad-date").status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.get(f"/api/indicators/summary/?org={uuid4()}").status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_timeseries_scoping_ordering_and_validation(self):
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="encounters_day",
            value={"imp": 2, "amb": 5, "emer": 1, "other": 0, "total": 8},
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d1,
            key="encounters_day",
            value={"imp": 1, "amb": 3, "emer": 0, "other": 0, "total": 4},
            quality=MetricQuality.OK,
        )

        # owner_b cannot read fac_a1 timeseries -> 404
        self.client.force_authenticate(user=self.owner_b)
        forbidden = self.client.get(
            f"/api/indicators/timeseries/?facility={self.fac_a1.external_id}&key=encounters_day"
        )
        self.assertEqual(forbidden.status_code, status.HTTP_404_NOT_FOUND)

        # owner_a reads fac_a1 by integer PK or UUID, points sorted ascending
        self.client.force_authenticate(user=self.owner_a)
        resp = self.client.get(
            f"/api/indicators/timeseries/?facility={self.fac_a1.pk}&key=encounters_day&from=2026-12-01&to=2026-12-08"
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["facility"], str(self.fac_a1.external_id))
        self.assertEqual(
            [p["date"] for p in resp.data["points"]],
            ["2026-12-07", "2026-12-08"],
        )

        # Validation errors: unknown key, invalid date, from > to
        self.assertEqual(
            self.client.get(
                f"/api/indicators/timeseries/?facility={self.fac_a1.external_id}&key=nope"
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.get(
                f"/api/indicators/timeseries/?facility={self.fac_a1.external_id}&key=encounters_day&from=2026-12-10&to=2026-12-08"
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_rollup_sums_numerators_and_denominators_never_averages_rates(self):
        self.client.force_authenticate(user=self.asic_user)

        # 1. occupancy_current: 1/2 (0.50) + 9/10 (0.90) => 10/12 = 0.8333 (NOT 0.70)
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="occupancy_current",
            value={"rate": 0.5, "occupied": 1, "total": 2},
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_a2,
            date=self.d2,
            key="occupancy_current",
            value={"rate": 0.9, "occupied": 9, "total": 10},
            quality=MetricQuality.OK,
        )
        resp = self.client.get(
            f"/api/indicators/rollup/?org={self.asic_a.external_id}&key=occupancy_current&from=2026-12-08&to=2026-12-08"
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["total_facilities"], 2)
        point = resp.data["points"][0]
        self.assertEqual(point["quality"], MetricQuality.OK)
        self.assertEqual(point["reporting_facilities"], 2)
        self.assertEqual(point["no_data_facilities"], 0)
        self.assertEqual(point["value"]["occupied"], 10)
        self.assertEqual(point["value"]["total"], 12)
        self.assertEqual(point["value"]["rate"], 0.8333)

        # 2. occupancy_daily: 1.0/2 + 9.0/10 => 10.0/12 = 0.8333
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="occupancy_daily",
            value={
                "rate": 0.5,
                "mean_occupied": 1.0,
                "total_beds": 2,
                "numerator": 1.0,
                "denominator": 2,
            },
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_a2,
            date=self.d2,
            key="occupancy_daily",
            value={
                "rate": 0.9,
                "mean_occupied": 9.0,
                "total_beds": 10,
                "numerator": 9.0,
                "denominator": 10,
            },
            quality=MetricQuality.OK,
        )
        resp_daily = self.client.get(
            f"/api/indicators/rollup/?org={self.asic_a.external_id}&key=occupancy_daily&from=2026-12-08&to=2026-12-08"
        )
        self.assertEqual(resp_daily.data["points"][0]["value"]["rate"], 0.8333)
        self.assertEqual(resp_daily.data["points"][0]["value"]["numerator"], 10.0)
        self.assertEqual(resp_daily.data["points"][0]["value"]["denominator"], 12)

        # 3. token_noshow_rate: 1/2 (0.50) + 1/10 (0.10) => 2/12 = 0.1667 (NOT 0.30)
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="token_noshow_rate",
            value={
                "rate": 0.5,
                "numerator": 1,
                "denominator": 2,
                "noshow": 1,
                "cancelled": 0,
                "window_days": 30,
            },
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_a2,
            date=self.d2,
            key="token_noshow_rate",
            value={
                "rate": 0.1,
                "numerator": 1,
                "denominator": 10,
                "noshow": 0,
                "cancelled": 1,
                "window_days": 30,
            },
            quality=MetricQuality.OK,
        )
        resp_noshow = self.client.get(
            f"/api/indicators/rollup/?org={self.asic_a.external_id}&key=token_noshow_rate&from=2026-12-08&to=2026-12-08"
        )
        self.assertEqual(resp_noshow.data["points"][0]["value"]["rate"], 0.1667)
        self.assertEqual(resp_noshow.data["points"][0]["value"]["noshow"], 1)
        self.assertEqual(resp_noshow.data["points"][0]["value"]["cancelled"], 1)

        # 4. stockout_risk: 1/2 + 9/10 => 10/12 = 0.8333
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="stockout_risk",
            value={
                "horizon_days": 14,
                "at_risk_count": 1,
                "at_risk_products": 1,
                "total_items": 2,
                "numerator": 1,
                "denominator": 2,
                "rate": 0.5,
                "by_rotation_level": {"high": 1, "medium": 1, "low": 0, "no_data": 0},
                "at_risk_by_rotation_level": {
                    "high": 1,
                    "medium": 0,
                    "low": 0,
                    "no_data": 0,
                },
                "truncated": False,
            },
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_a2,
            date=self.d2,
            key="stockout_risk",
            value={
                "horizon_days": 14,
                "at_risk_count": 9,
                "at_risk_products": 4,
                "total_items": 10,
                "numerator": 9,
                "denominator": 10,
                "rate": 0.9,
                "by_rotation_level": {"high": 9, "medium": 0, "low": 1, "no_data": 0},
                "at_risk_by_rotation_level": {
                    "high": 9,
                    "medium": 0,
                    "low": 0,
                    "no_data": 0,
                },
                "truncated": False,
            },
            quality=MetricQuality.OK,
        )
        resp_stockout = self.client.get(
            f"/api/indicators/rollup/?org={self.asic_a.external_id}&key=stockout_risk&from=2026-12-08&to=2026-12-08"
        )
        self.assertEqual(resp_stockout.data["points"][0]["value"]["rate"], 0.8333)
        self.assertEqual(
            resp_stockout.data["points"][0]["value"]["by_rotation_level"]["high"], 10
        )

        # 5. expiry_risk: 10/20 (0.50) + 10/100 (0.10) => 20/120 = 0.1667
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="expiry_risk",
            value={
                "expiry_risk_units": 10.0,
                "items_at_risk": 1,
                "total_items": 2,
                "total_units": 20.0,
                "numerator": 10.0,
                "denominator": 20.0,
                "rate": 0.5,
                "truncated": False,
            },
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_a2,
            date=self.d2,
            key="expiry_risk",
            value={
                "expiry_risk_units": 10.0,
                "items_at_risk": 2,
                "total_items": 5,
                "total_units": 100.0,
                "numerator": 10.0,
                "denominator": 100.0,
                "rate": 0.1,
                "truncated": False,
            },
            quality=MetricQuality.OK,
        )
        resp_expiry = self.client.get(
            f"/api/indicators/rollup/?org={self.asic_a.external_id}&key=expiry_risk&from=2026-12-08&to=2026-12-08"
        )
        self.assertEqual(resp_expiry.data["points"][0]["value"]["rate"], 0.1667)
        self.assertEqual(
            resp_expiry.data["points"][0]["value"]["expiry_risk_units"], 20.0
        )

        # 6. los_median: 10d/2 stays + 40d/10 stays => weighted_mean_days_30d = 50/12 = 4.17 (NOT 4.5)
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="los_median",
            value={
                "median_days_30d": 5.0,
                "median_days_90d": 5.0,
                "sample_size_30d": 2,
                "sample_size_90d": 2,
                "total_days_30d": 10.0,
                "total_days_90d": 10.0,
            },
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_a2,
            date=self.d2,
            key="los_median",
            value={
                "median_days_30d": 4.0,
                "median_days_90d": 4.0,
                "sample_size_30d": 10,
                "sample_size_90d": 10,
                "total_days_30d": 40.0,
                "total_days_90d": 40.0,
            },
            quality=MetricQuality.OK,
        )
        resp_los = self.client.get(
            f"/api/indicators/rollup/?org={self.asic_a.external_id}&key=los_median&from=2026-12-08&to=2026-12-08"
        )
        self.assertEqual(
            resp_los.data["points"][0]["value"]["weighted_mean_days_30d"], 4.17
        )
        self.assertEqual(resp_los.data["points"][0]["value"]["sample_size_30d"], 12)

    def test_rollup_counts_merges_and_partial_quality(self):
        self.client.force_authenticate(user=self.asic_user)

        # encounters_day: only fac_a1 reports, fac_a2 has no_data -> rollup quality = partial
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="encounters_day",
            value={"imp": 2, "amb": 10, "emer": 3, "other": 1, "total": 16},
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_a2,
            date=self.d2,
            key="encounters_day",
            value={"imp": 0, "amb": 0, "emer": 0, "other": 0, "total": 0},
            quality=MetricQuality.NO_DATA,
        )
        resp_enc = self.client.get(
            f"/api/indicators/rollup/?org={self.asic_a.external_id}&key=encounters_day&from=2026-12-08&to=2026-12-08"
        )
        pt = resp_enc.data["points"][0]
        self.assertEqual(pt["quality"], MetricQuality.PARTIAL)
        self.assertEqual(pt["reporting_facilities"], 1)
        self.assertEqual(pt["no_data_facilities"], 1)
        self.assertEqual(pt["value"]["total"], 16)

        # encounters_top_dx merge across 2 facilities
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="encounters_top_dx",
            value={
                "window_days": 30,
                "total": 5,
                "top_codes": [
                    {"code": "I10", "display": "Hypertension", "count": 3},
                    {"code": "J06", "display": "URI", "count": 2},
                ],
                "by_chapter": {"I": 3, "J": 2},
            },
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_a2,
            date=self.d2,
            key="encounters_top_dx",
            value={
                "window_days": 30,
                "total": 4,
                "top_codes": [{"code": "I10", "display": "Hypertension", "count": 4}],
                "by_chapter": {"I": 4},
            },
            quality=MetricQuality.OK,
        )
        resp_dx = self.client.get(
            f"/api/indicators/rollup/?org={self.asic_a.external_id}&key=encounters_top_dx&from=2026-12-08&to=2026-12-08"
        )
        dx_val = resp_dx.data["points"][0]["value"]
        self.assertEqual(dx_val["total"], 9)
        self.assertEqual(
            dx_val["top_codes"][0],
            {"code": "I10", "display": "Hypertension", "count": 7},
        )
        self.assertEqual(dx_val["by_chapter"], {"I": 7, "J": 2})

        # staff_active merge across 2 facilities
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="staff_active",
            value={
                "total": 3,
                "by_bucket": {"doctor": 2, "nurse": 1},
                "by_role": {"Médico": 2, "Enfermero": 1},
            },
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_a2,
            date=self.d2,
            key="staff_active",
            value={
                "total": 2,
                "by_bucket": {"doctor": 1, "nurse": 1},
                "by_role": {"Médico": 1, "Enfermero": 1},
            },
            quality=MetricQuality.OK,
        )
        resp_staff = self.client.get(
            f"/api/indicators/rollup/?org={self.asic_a.external_id}&key=staff_active&from=2026-12-08&to=2026-12-08"
        )
        staff_val = resp_staff.data["points"][0]["value"]
        self.assertEqual(staff_val["total"], 5)
        self.assertEqual(staff_val["by_bucket"]["doctor"], 3)
        self.assertEqual(staff_val["by_bucket"]["nurse"], 2)

    def test_radar_threshold_sorting_direction_and_no_data_exclusion(self):
        self.client.force_authenticate(user=self.superuser)

        # High-is-worse: stockout_risk (default threshold = 1.0)
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="stockout_risk",
            value={"at_risk_count": 2, "total_items": 10, "rate": 0.2},
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_a2,
            date=self.d2,
            key="stockout_risk",
            value={"at_risk_count": 6, "total_items": 10, "rate": 0.6},
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_b1,
            date=self.d2,
            key="stockout_risk",
            value={"at_risk_count": 0, "total_items": 10, "rate": 0.0},
            quality=MetricQuality.OK,
        )

        resp = self.client.get("/api/indicators/radar/?key=stockout_risk&horizon=14")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["horizon"], 14)
        self.assertEqual(resp.data["threshold"], 1.0)
        self.assertEqual(resp.data["count"], 2)
        self.assertEqual(
            [item["facility"] for item in resp.data["results"]],
            [str(self.fac_a2.external_id), str(self.fac_a1.external_id)],
        )
        self.assertEqual([item["score"] for item in resp.data["results"]], [6.0, 2.0])

        # Custom threshold + limit
        resp_limited = self.client.get(
            "/api/indicators/radar/?key=stockout_risk&threshold=2&limit=1"
        )
        self.assertEqual(resp_limited.data["count"], 1)
        self.assertEqual(resp_limited.data["results"][0]["score"], 6.0)

        # Low-is-worse: hours_coverage (default threshold = 40.0; lower hours sorted first, no_data excluded)
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="hours_coverage",
            value={"hours_per_week": 24.0, "is_24_hours": False},
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_a2,
            date=self.d2,
            key="hours_coverage",
            value={"hours_per_week": 12.0, "is_24_hours": False},
            quality=MetricQuality.PARTIAL,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_b1,
            date=self.d2,
            key="hours_coverage",
            value={"hours_per_week": 0.0, "is_24_hours": False},
            quality=MetricQuality.NO_DATA,
        )
        resp_hours = self.client.get("/api/indicators/radar/?key=hours_coverage")
        self.assertEqual(resp_hours.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_hours.data["count"], 2)
        self.assertEqual(
            [item["facility"] for item in resp_hours.data["results"]],
            [str(self.fac_a2.external_id), str(self.fac_a1.external_id)],
        )
        self.assertEqual(
            [item["score"] for item in resp_hours.data["results"]],
            [12.0, 24.0],
        )

    def test_drf_spectacular_schema_includes_all_indicator_routes(self):
        generator = SchemaGenerator()
        schema = generator.get_schema(request=None, public=True)
        paths = schema.get("paths", {})
        for expected in (
            "/api/indicators/summary/",
            "/api/indicators/timeseries/",
            "/api/indicators/rollup/",
            "/api/indicators/radar/",
        ):
            self.assertIn(expected, paths)

    def test_org_idor_returns_404_for_out_of_scope_organization(self):
        self.client.force_authenticate(user=self.asic_user)
        # asic_user only has access to asic_a; querying asic_b must 404 everywhere (no existence oracle)
        self.assertEqual(
            self.client.get(
                f"/api/indicators/rollup/?org={self.asic_b.external_id}&key=occupancy_current"
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.get(
                f"/api/indicators/summary/?org={self.asic_b.external_id}"
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertEqual(
            self.client.get(
                f"/api/indicators/summary/?asics={self.asic_b.external_id}"
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_error_payload_sanitization_and_future_snapshot_exclusion(self):
        # Raw internal error in DB must be sanitized to opaque sentinel on summary & timeseries
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="occupancy_current",
            value={"error": "DETAIL: sensitive postgres column info"},
            quality=MetricQuality.PARTIAL,
        )
        # Future snapshot must not hijack default latest view
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=date(2099, 1, 1),
            key="occupancy_current",
            value={"rate": 0.99, "occupied": 99, "total": 100},
            quality=MetricQuality.OK,
        )

        self.client.force_authenticate(user=self.asic_user)
        summary_resp = self.client.get(
            "/api/indicators/summary/?keys=occupancy_current"
        )
        self.assertEqual(summary_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(summary_resp.data["count"], 1)
        self.assertEqual(summary_resp.data["results"][0]["date"], "2026-12-08")
        self.assertEqual(
            summary_resp.data["results"][0]["value"],
            {"error": "computation_failed"},
        )

        ts_resp = self.client.get(
            f"/api/indicators/timeseries/?facility={self.fac_a1.external_id}&key=occupancy_current&from=2026-12-07&to=2026-12-08"
        )
        self.assertEqual(ts_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(
            ts_resp.data["points"][0]["value"],
            {"error": "computation_failed"},
        )

    def test_radar_does_not_resurrect_stale_breach_when_latest_is_no_data(self):
        self.client.force_authenticate(user=self.superuser)
        # Older breach on d1, followed by NO_DATA on d2 -> must NOT appear in radar!
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d1,
            key="stockout_risk",
            value={"at_risk_count": 8, "total_items": 10, "rate": 0.8},
            quality=MetricQuality.OK,
        )
        MetricSnapshot.objects.create(
            facility=self.fac_a1,
            date=self.d2,
            key="stockout_risk",
            value={"at_risk_count": 0, "total_items": 0, "rate": None},
            quality=MetricQuality.NO_DATA,
        )

        resp = self.client.get("/api/indicators/radar/?key=stockout_risk")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["count"], 0)

    def test_input_validation_bounds_and_non_finite_or_unicode_inputs(self):
        self.client.force_authenticate(user=self.superuser)

        # > 366 days range rejected with 400
        self.assertEqual(
            self.client.get(
                f"/api/indicators/timeseries/?facility={self.fac_a1.external_id}&key=occupancy_current&from=2024-01-01&to=2026-12-08"
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.get(
                f"/api/indicators/rollup/?org={self.asic_a.external_id}&key=occupancy_current&from=2024-01-01&to=2026-12-08"
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

        # Non-finite threshold & out-of-range horizon rejected with 400
        for bad_threshold in ("nan", "inf", "-inf"):
            self.assertEqual(
                self.client.get(
                    f"/api/indicators/radar/?key=stockout_risk&threshold={bad_threshold}"
                ).status_code,
                status.HTTP_400_BAD_REQUEST,
            )
        for bad_horizon in ("0", "-5", "999"):
            self.assertEqual(
                self.client.get(
                    f"/api/indicators/radar/?key=stockout_risk&horizon={bad_horizon}"
                ).status_code,
                status.HTTP_400_BAD_REQUEST,
            )

        # Unicode superscript digit & bigint overflow never 500
        self.assertEqual(
            self.client.get(
                "/api/indicators/timeseries/?facility=%C2%B2&key=occupancy_current"
            ).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.get(
                "/api/indicators/timeseries/?facility=99999999999999999999999&key=occupancy_current"
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )
