# Phase A Indicators MVP — Implementation Plan

**Date:** 2026-12-08
**Status:** Ready for implementation (Antigravity / executor agent)
**Scope:** Management indicators computed **only from data that already exists** in the
current CARE backend (SPNS Táchira fork). No new clinical-capture entities, no census
denominators, no SIRTA connector. Those are Phase B+.

---

## 1. Objective

Give ASIC managers and facility directors a decision-grade view built on the existing
GeoSalud module:

- Nightly **metric snapshots** per facility (historical trend, reproducible "as of" dates).
- **ASIC + institution rollups** using the existing `geo_organization` hierarchy.
- A small set of **read API endpoints** under one prefix.
- A **traffic-light dashboard** (map drill-down: ASIC → institution) in the frontend.

Everything must degrade gracefully: facilities with no clinical activity show gray/"sin
datos", never fake zeros that look real.

## 2. Ground rules (verified in code — do not re-litigate)

1. **Backend lives as a plugin ("plug")**: `care/plug_config.py` mechanism. A plug gets
   its own Django app, migrations, and URLs auto-mounted at `/api/<plug-name>/`
   (see `config/urls.py:111-112`, `config/settings/base.py:140-147`). Use plug name
   **`indicators`** → all endpoints under `/api/indicators/...`.
2. **Legacy operational models were deleted** (migration `0481`, 2025-12-10). Do NOT
   reference `Bed`, `FacilityCapacity`, `FacilityInventoryItem`, `DailyRound`,
   `Notification`, `ShiftingRequest`, old `ResourceRequest` (facility app). Use the
   `emr` app models listed in §4.
3. **Soft-delete discipline**: every aggregate query MUST exclude
   `facility__deleted=True`. Known debt: ~712 orphan `FacilityWorkingHours` rows under
   soft-deleted facilities.
4. **ASIC joins**: encounters are NOT directly ASIC-filterable
   (`EncounterFilters.organization` targets `FacilityOrganization`). Always aggregate per
   `facility`, then roll up to ASIC via `Facility.geo_organization_cache` /
   `geo_organization` FK (same OR-union semantics as `FacilityFilters.asics`,
   `care/emr/api/viewsets/facility.py:97-133`).
5. **No Celery beat schedule exists** in `config/`. Scheduling for v1 = a custom
   management command + OS/container cron (docker entrypoint or dedicated scheduler
   container). Do not introduce Celery beat in this phase.
6. **i18n fork exception**: every new user-facing string goes to BOTH
   `care_fe/public/locale/en.json` AND `care_fe/public/locale/es.json`
   (fallbackLng=es). This overrides the upstream "en only" rule.
7. **Frontend conventions**: typed route objects in `care_fe/src/types/**`, TanStack
   Query via `query()/query.paginated()` wrappers, shadcn/ui components (don't restyle
   `components/ui`), routes in `care_fe/src/Routers/routes/`.
8. The GeoSalud facility query caps at 10 pages — never reuse it for bulk metric fetch;
   the metrics API must return aggregates, not raw facility lists.

## 3. Metric catalog (Phase A)

| Key | Name (es) | Source model(s) | Definition |
| --- | --- | --- | --- |
| `occupancy_current` | Ocupación actual | `FacilityLocation` (`form='bd'`, `status`, `operational_status`) + `current_encounter` | active_beds_with_encounter / active_beds |
| `occupancy_daily` | Ocupación diaria | `FacilityLocationEncounter` (`start_datetime`/`end_datetime`) | mean overnight census of occupied beds on snapshot date |
| `los_median` | Estancia media | `FacilityLocationEncounter` closed intervals | median stay days (trailing 30/90d) |
| `encounters_day` | Producción asistencial | `Encounter` (`encounter_class` ∈ imp/amb/emer, `status`, `period`) | count per class, excluding cancelled/entered_in_error |
| `encounters_top_dx` | Top diagnósticos | `Condition` (ICD-10 `code`) joined `encounter__facility` | top N ICD-10 chapter/code counts, trailing 30d |
| `stockout_risk` | Riesgo de desabastecimiento | `emr/services/inventory_analytics.compute_item_analytics` | per facility: items with `estimated_stockout_date` ≤ +14d; counts by rotation_level |
| `expiry_risk` | Riesgo de vencimiento | same service (`expiry_risk_units`) | units at expiry risk per facility |
| `token_noshow_rate` | Inasistencia | `TokenBooking`/`Token` + `Encounter.status` (cancelled) | no-show or cancelled appointments / booked, trailing 30d |
| `resource_requests_open` | Solicitudes activas | `ResourceRequest` (`category`, `emergency`, `status`) | open+approved-but-unassigned counts by origin facility |
| `staff_active` | Dotación | `FacilityOrganizationUser` (active, role) | users per facility by role bucket |
| `hours_coverage` | Cobertura horaria | `FacilityWorkingHours` | hours/week open; is_24_hours flag; days closed |

Definitions are computed **once** in Python (the plug) and stored as snapshots; no
downstream consumer recomputes them.

## 4. Data model (new, inside the plug)

```python
class MetricSnapshot(models.Model):        # one row per facility per metric per day
    facility = FK("facility.Facility", on_delete=CASCADE, related_name="metric_snapshots")
    date = DateField()                      # snapshot day (UTC-local facility day)
    key = CharField(max_length=64)          # catalog key from §3
    value = JSONField()                     # {"rate": 0.91, "numerator": 23, "denominator": 25, ...}
    quality = CharField(choices=[("ok"), ("partial"), ("no_data")])
    created_at / updated_at
    # unique_together: (facility, date, key); index: (key, date), (facility, date)
```

Notes:
- `value` is JSON so ratios, top-N lists, and counts share one table. Keep a canonical
  inner shape per key documented in code (`docs` inside the plug README).
- Rollups (ASIC / state) are **computed at read time** from snapshots +
  `geo_organization_cache`, summing numerators/denominators — never averaging rates.
- Idempotent recompute: the nightly command upserts `(facility, date, key)`; manual reruns
  for past dates are allowed and audited via `updated_at`.

## 5. Computation layer

Each metric = a small pure function `compute_<key>(facility, date) -> dict | None`,
registered in a `METRIC_COMPUTERS` dict. The management command loops
`Facility.objects.filter(deleted=False, is_active=True)` × computers.

- Reuse `compute_item_analytics` from `care/emr/services/inventory_analytics.py` for
  stock metrics — do not duplicate its window logic.
- Each computer catches its own exceptions → `quality="partial"` + log, never aborts the
  batch.
- Commands:
  - `python manage.py compute_indicators [--date YYYY-MM-DD] [--facility ID] [--keys a,b]`
  - `python manage.py backfill_indicators --from YYYY-MM-DD --to YYYY-MM-DD`

## 6. Read API (all under `/api/indicators/`)

| Route | Purpose |
| --- | --- |
| `GET summary/?date=&org=` | Per-facility latest snapshot + traffic-light state; filterable by `asic` ids (same param style as `FacilityFilters.asics`) |
| `GET timeseries/?facility=&key=&from=&to=` | Trend for one facility+metric |
| `GET rollup/?org=<asic_id>&key=&from=&to=` | ASIC-level aggregate (numerator/denominator sum) |
| `GET radar/?key=stockout_risk&horizon=14` | Facilities breaching threshold, worst first |

Permissions: authenticated; object-level scoping follows the same visibility rules as
`FacilityViewSet` (users restricted to their org see only their subtree — mirror existing
`filterset_class` behavior rather than inventing a new permission model).

Response shape (stable contract):
```json
{ "facility": 45, "date": "2026-12-07", "key": "occupancy_current",
  "value": { "rate": 0.91, "occupied": 23, "total": 25 }, "quality": "ok" }
```

## 7. Frontend

1. **Typed route object**: `care_fe/src/types/indicators/indicatorsApi.ts` mirroring §6.
2. **Manager dashboard** page `/organization/:id/indicadores` (reuse organization layout
   where ASIC = org): traffic-light cards per institution, sortable by severity; each card
   shows the 3-4 headline metrics with sparkline from `timeseries`.
3. **GeoSalud integration**: extend `GeoSaludFacilityDetail.tsx` panel with a compact
   metrics strip (occupancy, stockout count, hours today) — data fetched per facility from
   `summary/`. Markers tinted by worst traffic light (green/yellow/red/gray) using the
   existing category-color infrastructure in `geoSaludUtils.ts` (add a `metrics` mode, don't
   fork the file).
4. **Semáforo thresholds** stored client-side first (constants per metric key), documented
   in the plan file; moving them server-side is Phase B.
5. Drill-down flow: map → ASIC red markers → institution detail card → full metrics page.

## 8. Phasing & work units (one reviewable PR each; keep ≤400 diff lines)

| # | Work unit | Depends on |
| --- | --- | --- |
| W1 | Plug scaffold: `indicators` app registered in `plug_config.py`, `MetricSnapshot` model + migration, `compute_indicators` command skeleton, README with value-shape contract | — |
| W2 | Computers: occupancy_current, occupancy_daily, los_median, hours_coverage + unit tests | W1 |
| W3 | Computers: encounters_day, encounters_top_dx, token_noshow_rate + tests | W1 |
| W4 | Computers: stockout_risk, expiry_risk (reuse inventory_analytics), resource_requests_open, staff_active + tests | W1 |
| W5 | Read API: summary/timeseries/rollup/radar + permission tests + drf-spectacular annotations | W1 |
| W6 | Scheduling: cron wiring in docker-compose.local / entrypoint doc, backfill command, runbook | W2-W5 |
| W7 | FE: `indicatorsApi.ts` route objects + hooks + semáforo constants + tests | W5 |
| W8 | FE: manager dashboard page + route + i18n (en+es) | W7 |
| W9 | FE: GeoSalud detail strip + marker tinting mode + i18n | W7 |

## 9. Verification gates (per work unit)

Backend (`care/`):
```powershell
docker compose exec backend python manage.py test indicators --keepdb
docker compose exec backend ruff check --fix . ; docker compose exec backend ruff format .
```
Frontend (`care_fe/`):
```powershell
npm run lint-fix ; npm run format ; npx tsc --noEmit
npx playwright test tests/organization/   # extend with metrics assertions in W8/W9
```
Windows reminder: after backend HTTP-visible changes, the dev server may not reload —
`docker restart care-backend-1` and wait ~2 min before manual verification
(see root AGENTS.md).

## 10. Explicit non-goals (Phase B+)

- Population/census denominators and true coverage rates → needs `poblacion_asignada` table.
- PAI/vaccination module, ENO notification, referral workflow models.
- SIRTA export connector and canonical `sirta_code` adoption.
- Brote/proximity alerting, redistribution suggestions, pressure index.
- Real-time (non-nightly) streaming metrics.

## 11. Risks

- **Empty dashboards at first**: seeded directory facilities have zero encounters;
  communicate "no_data" visually from day one (quality field) to preserve trust.
- **Data quality of ICD-10 coding**: top-dx metrics only meaningful where clinicians code
  diagnoses; expect low coverage initially → `encounters_top_dx` may be mostly no_data.
- **Inventory analytics cost**: `compute_item_analytics` is per-item; keep the stock
  computer bounded (top N products per facility or all items only for facilities with
  <500 items) to keep the nightly job under minutes.
- **Rollup correctness**: any averaged rate is a bug. Reviewer lens on W5: check
  numerator/denominator arithmetic in rollup endpoint.
