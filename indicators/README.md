# Indicators Plug (`indicators`)

Management indicators Django plugin for CARE (Phase A MVP). It computes nightly per-facility indicator snapshots strictly from existing EMR and facility tables, stores them in `MetricSnapshot`, and serves read-only summary, timeseries, ASIC rollup, and threshold radar endpoints under `/api/indicators/`.

## Registration & Mounting

- Registered as an in-tree plug in `plug_config.py`: `Plug(name="indicators", package_name="", version="")`.
- `config/urls.py` automatically mounts `indicators.urls` under `/api/indicators/`.
- All metric computers are registered in `indicators.computers.METRIC_COMPUTERS` when Django initializes `IndicatorsConfig`.

## Data Model & Quality Semantics

`MetricSnapshot` stores one row per `(facility, date, key)` (enforced by unique constraint `uniq_metric_snapshot_facility_date_key`). Repeated runs for the same `(facility, date, key)` upsert cleanly via `update_or_create`.

| `quality` | Meaning |
| --- | --- |
| `ok` | Complete data was available and the metric computed normally. |
| `partial` | Metric succeeded with incomplete coverage (e.g. `< 7` configured working days, 90d LOS data without 30d data, active inventory truncated at `MAX_INVENTORY_ITEMS = 500`, historical overnight occupancy with 0 active beds, or an isolated exception caught by `compute_metric_safe` with `value={"error": "..."}`). |
| `no_data` | No underlying records exist for this facility/window. Displayed as "no data" rather than a misleading zero. |

## Canonical `value` JSON Schemas

### Capacity (`indicators/computers/capacity.py`)

1. **`occupancy_current`** — Active non-closed beds (`FacilityLocation`, `form="bd"`, `status="active"`, `operational_status != "C"`) with a `current_encounter`.
   ```json
   {"rate": 0.75, "occupied": 15, "total": 20}
   ```
   Empty: `{"rate": null, "occupied": 0, "total": 0}` (`quality="no_data"`).

2. **`occupancy_daily`** — Mean overnight occupied bed count across 4 local checkpoints (`00:00`, `02:00`, `04:00`, `06:00` in `America/Caracas`) from `FacilityLocationEncounter` (`status in ["active", "completed"]`). Rate is not capped so numerator/denominator rollups stay exact.
   ```json
   {"rate": 0.625, "mean_occupied": 12.5, "total_beds": 20, "numerator": 12.5, "denominator": 20}
   ```

3. **`los_median`** — Median closed bed stay duration in days (`FacilityLocationEncounter` with `end_datetime >= start_datetime`) over trailing 30-day and 90-day windows ending on `date`.
   ```json
   {
     "median_days_30d": 3.5,
     "median_days_90d": 4.0,
     "sample_size_30d": 12,
     "sample_size_90d": 40,
     "total_days_30d": 45.2,
     "total_days_90d": 168.75
   }
   ```

4. **`hours_coverage`** — Operating hours from `FacilityWorkingHours` (`days_configured < 7` sets `quality="partial"`).
   ```json
   {
     "hours_per_week": 168.0,
     "is_24_hours": true,
     "has_24h_days": true,
     "days_open": 7,
     "days_closed": 0,
     "days_configured": 7,
     "hours_on_date": 24.0
   }
   ```

### Clinical (`indicators/computers/clinical.py`)

5. **`encounters_day`** — Non-cancelled, non-`entered_in_error` encounters on `date` (local timezone; uses `period.start` with fallback to `created_date`), grouped by `encounter_class`.
   ```json
   {"imp": 4, "amb": 22, "emer": 9, "other": 1, "total": 36}
   ```

6. **`encounters_top_dx`** — Top 10 ICD-10 `(code, display)` pairs and ICD-10 chapter counts (first letter of `code`) over trailing 30 days using `Coalesce(recorded_date, created_date)`.
   ```json
   {
     "window_days": 30,
     "total": 42,
     "top_codes": [{"code": "I10", "display": "Essential hypertension", "count": 14}],
     "by_chapter": {"I": 20, "J": 12}
   }
   ```

7. **`token_noshow_rate`** — Trailing 30-day no-show or cancelled appointment rate across `TokenBooking` (excluding `entered_in_error`). Counts bookings with `status="noshow"`, `status="cancelled"`, or a non-noshow booking whose `associated_encounter.status="cancelled"`.
   ```json
   {
     "rate": 0.25,
     "numerator": 5,
     "denominator": 20,
     "noshow": 3,
     "cancelled": 2,
     "window_days": 30
   }
   ```

### Operations (`indicators/computers/operations.py`)

8. **`stockout_risk`** — Reuses `care.emr.services.inventory_analytics` (`build_rotation_context` + `compute_item_analytics`, bounded at 500 active inventory lots per facility). Counts lots with `estimated_stockout_date <= date + 14 days`.
   ```json
   {
     "horizon_days": 14,
     "at_risk_count": 3,
     "at_risk_products": 2,
     "total_items": 45,
     "numerator": 3,
     "denominator": 45,
     "rate": 0.0667,
     "by_rotation_level": {"high": 5, "medium": 10, "low": 20, "no_data": 10},
     "at_risk_by_rotation_level": {"high": 2, "medium": 1, "low": 0, "no_data": 0},
     "truncated": false
   }
   ```

9. **`expiry_risk`** — Reuses `care.emr.services.inventory_analytics` (bounded at 500 active lots). Sums `expiry_risk_units` across active lots.
   ```json
   {
     "expiry_risk_units": 120.5,
     "items_at_risk": 4,
     "total_items": 45,
     "total_units": 1500.0,
     "numerator": 120.5,
     "denominator": 1500.0,
     "rate": 0.0803,
     "truncated": false
   }
   ```

10. **`resource_requests_open`** — Open (`status="pending"` or `status="approved"` with `assigned_facility is None`) `ResourceRequest` rows by `origin_facility`.
    ```json
    {
      "total": 4,
      "pending": 3,
      "approved_unassigned": 1,
      "emergency": 2,
      "by_category": {"bed": 3, "ambulance": 1}
    }
    ```

11. **`staff_active`** — Distinct active, non-deleted, non-service-account users in `FacilityOrganizationUser` for the facility, deduplicated per `user_id` using deterministic bucket priority (`doctor > nurse > pharmacist > admin > staff > volunteer > other`).
    ```json
    {
      "total": 18,
      "by_bucket": {
        "doctor": 5,
        "nurse": 8,
        "pharmacist": 1,
        "admin": 2,
        "staff": 2,
        "volunteer": 0,
        "other": 0
      },
      "by_role": {"Enfermero": 8, "Médico": 5}
    }
    ```

## Read API (`/api/indicators/`)

All endpoints require authentication (`IsAuthenticated`) and enforce `FacilityViewSet`-equivalent object visibility:
- Superusers see all active, non-deleted facilities.
- Non-superusers see facilities where they hold a `FacilityOrganizationUser` assignment or whose `geo_organization_cache` overlaps one of their `OrganizationUser` organizations.
- All `facility` and `org` identifiers in responses are UUID strings (`external_id`).

### `GET /api/indicators/summary/`

Returns the latest snapshot per `(facility, key)` (optionally bounded by `date <= YYYY-MM-DD`) plus the full list of matching visible facilities (including those with zero snapshots so UIs render gray `no_data` states).

Query parameters: `date`, `org`, `asics` (comma-separated org UUIDs), `facility` (UUID or integer PK), `keys` (comma-separated metric keys).

```json
{
  "as_of": "2026-12-08",
  "count": 1,
  "facilities_count": 2,
  "facilities": [
    {
      "facility": "11111111-1111-1111-1111-111111111111",
      "facility_name": "Hospital Central",
      "geo_organization": "22222222-2222-2222-2222-222222222222",
      "geo_organization_name": "ASIC San Cristóbal"
    }
  ],
  "results": [
    {
      "facility": "11111111-1111-1111-1111-111111111111",
      "facility_name": "Hospital Central",
      "geo_organization": "22222222-2222-2222-2222-222222222222",
      "geo_organization_name": "ASIC San Cristóbal",
      "date": "2026-12-08",
      "key": "occupancy_current",
      "value": {"rate": 0.91, "occupied": 23, "total": 25},
      "quality": "ok"
    }
  ]
}
```

### `GET /api/indicators/timeseries/`

Returns an ascending daily series for one visible facility and metric key.

Query parameters: `facility` (required UUID or integer PK), `key` (required), `from` (default `to - 29d`), `to` (default local today).

### `GET /api/indicators/rollup/`

Returns an ASIC/organization-level daily rollup computed at read time across visible facilities in `org` (`geo_organization_cache` overlap).

Query parameters: `org` (required UUID), `key` (required), `from` (default `to - 29d`), `to` (default local today).

**Rollup arithmetic guarantees (`indicators/api/rollup.py`):**
- Ratios are **never** averaged across facilities. Numerators and denominators are summed first across reporting (`quality != "no_data"`) facilities, then divided once (`occupancy_current`, `occupancy_daily`, `token_noshow_rate`, `stockout_risk`, `expiry_risk`).
- `los_median` sums `total_days_30d` / `sample_size_30d` (and 90d) to compute `weighted_mean_days_30d` / `weighted_mean_days_90d` rather than averaging medians.
- Counts and categorical maps (`encounters_day`, `encounters_top_dx`, `resource_requests_open`, `staff_active`, `hours_coverage`) are summed and merged deterministically.
- Rollup `quality` is `"no_data"` when 0 facilities report, `"partial"` when any reporting snapshot is `"partial"` or `reporting_facilities < total_facilities`, and `"ok"` otherwise.

### `GET /api/indicators/radar/`

Returns visible facilities breaching a metric threshold on their latest snapshot (`no_data` excluded), ordered worst first (descending for high-is-worse metrics; ascending for low-is-worse metrics such as `hours_coverage` and `staff_active`).

Query parameters: `key` (required), `date`, `org`, `asics`, `horizon` (default `14`), `threshold` (optional float override), `limit` (default `50`, clamped to `1..200`).

## Management Commands

### Daily Snapshot Computation

```bash
python manage.py compute_indicators
python manage.py compute_indicators --date 2026-12-08
python manage.py compute_indicators --facility 45 --keys occupancy_current,staff_active
```

### Historical Backfill

```bash
# Default: runs historically reconstructible metrics only
# (occupancy_daily, los_median, encounters_day, encounters_top_dx, token_noshow_rate)
python manage.py backfill_indicators --from 2026-11-01 --to 2026-11-30

# Include point-in-time metrics (reflect current live state)
python manage.py backfill_indicators --from 2026-12-01 --to 2026-12-08 --include-point-in-time

# Specific facility / keys or ranges > 366 days
python manage.py backfill_indicators --from 2025-01-01 --to 2026-12-08 --facility 45 --keys encounters_day --force
```

## Scheduling & Operations Runbook

Per Phase A architecture rules, scheduling uses OS/container cron without Celery beat.

### Option 1: Docker Compose Scheduler (Local / Containerized — enabled by default)

`indicators-scheduler` (`scripts/indicators-cron.sh`) starts automatically with the local stack:

```bash
docker compose -f docker-compose.yaml -f docker-compose.local.yaml up -d
```

Each nightly run at `INDICATORS_CRON_HOUR` performs two idempotent passes:
1. Closes yesterday's full daily/historical metrics (`occupancy_daily,los_median,encounters_day,encounters_top_dx,token_noshow_rate`).
2. Computes all 11 metrics for today so point-in-time metrics (`occupancy_current`, `stockout_risk`, `expiry_risk`, `resource_requests_open`, `staff_active`, `hours_coverage`) stay fresh.

Configurable environment variables:
- `INDICATORS_CRON_HOUR` (default `2` — runs at 02:00 local time)
- `INDICATORS_TIMEZONE` (default `America/Caracas`)
- `INDICATORS_CRON_SLEEP_SECONDS` (default `300` — poll interval)
- `INDICATORS_RUN_ON_STARTUP` (default `false` — set `true` to compute immediately on container start)

### Option 2: Host OS Cron (Production / VM)

```cron
# Run nightly at 02:00 America/Caracas: close yesterday's daily metrics, then compute today
CRON_TZ=America/Caracas
0 2 * * * docker compose -f /srv/care/docker-compose.yaml exec -T backend bash -c 'YESTERDAY=$(TZ=America/Caracas date -d yesterday +\%Y-\%m-\%d) && python manage.py compute_indicators --date "$YESTERDAY" --keys occupancy_daily,los_median,encounters_day,encounters_top_dx,token_noshow_rate && python manage.py compute_indicators' >> /var/log/care-indicators.log 2>&1
```

### Idempotency & Windows Development Notes

- **Idempotent reruns**: Both `compute_indicators` and `backfill_indicators` upsert via `update_or_create(facility, date, key)`. Rerunning a date is safe and updates `updated_at` without creating duplicates.
- **Error isolation**: Any unexpected exception in a single metric computer is logged and persisted as `quality="partial"` with `value={"error": "..."}` so the rest of the facility batch continues.
- **Windows Docker reload caveat**: After changing Python routes or views in `indicators/`, the local `runserver_plus` reloader may not detect bind-mounted `.py` edits. Restart the container (`docker restart care-backend-1`) and wait ~2 minutes for `collectstatic` + `compilemessages` before verifying over HTTP.
