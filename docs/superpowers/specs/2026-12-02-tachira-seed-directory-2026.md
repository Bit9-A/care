# Táchira seed — February 2026 directory

**Date:** 2026-12-02
**Scope:** `care/fixtures/scripts/tachira_instituciones.py`, `care/fixtures/scripts/tachira_directorio_2026.py`

## What changed

The Táchira seed used to create every facility from the presentation *"Distribución
ASIC Estado Táchira con parroquias"* (MPPS, data ~2017-2018). That source did not match
the official *"DIRECTORIO ACTUALIZADO FEBRERO 2026"*: of 274 directory rows, 199 existed
in the database, 46 were missing entirely, and 261 consultorios existed in the database
without appearing in the directory. Neither source carried contact data.

The 273 consultorios of the directory (one row is a duplicate in the spreadsheet) are now
loaded from `tachira_directorio_2026.py`, a generated data module that carries name,
classification, address, institutional email, phone, active status, working hours and the
responsible person. The non-CPT sections of the seed (hospitals, CDI, SRI, COP, optical
stores, clinics, CAT) still come from the old presentation, because the directory only
covers consultorios.

`FacilityWorkingHours` gained a second daily range (`open_time_2` / `close_time_2`,
migration `0495`) because 22 establishments work a split shift
(08:00-12:00 and 13:00-16:00) that a single range cannot represent.

## Decisions recorded

- **Identity for the upsert is `(normalized name, geo_organization, facility_type)`.**
  Matching on the raw name duplicated every legacy row, because the directory writes
  `NARANJALES` and the legacy seed wrote `Naranjales`. The facility type is part of the
  key on purpose: the state has a CDI "Queniquea", an SRI "Michelena" and COPs
  "San Félix", "Las Flores" and "Los Chinatos" whose names collide with consultorios.
- **Legacy rows are never deleted or deactivated.** Consultorios that the directory does
  not list stay as they are. Only the directory's own ACTIVO/INACTIVO column drives
  `is_active`.
- **Legacy spelling is kept.** The 375 rows inherited from the previous seed keep
  `El Oso`; the 86 new rows keep the directory's `EL OSO`. Normalizing case is a separate
  cosmetic pass that has not been done.
- **Working hours cover the full week.** Monday to Friday carry the directory range;
  Saturday and Sunday are written as `is_closed=True`. The API requires seven days and
  the form always sends seven, so this keeps the seed and the UI on the same
  representation. The directory says nothing about weekends, so "closed" is a
  convention, not source data.
- **Non-structured hours are not invented.** Rows whose schedule is only a duration
  ("6 HORAS", "8 HORAS") or "diurno y nocturno" get no `FacilityWorkingHours` rows; the
  original string is preserved in `extensions`. The same applies to inactive entries.
- **`24:00` closes the day** and is not representable as `datetime.time`; three records
  (Gonzalo Castellanos, Bolivariano, Cementerio) store `23:59`.
- **`PABELLÓN` has typology `CPT5`**, outside the `FacilityClassification` range
  (Tipo I-IV): it is stored with `classification=None` and the raw typology in
  `extensions`.

## Known debt

### 712 orphan `FacilityWorkingHours` rows

`Facility.deleted` is a soft delete and does not cascade. The 156 duplicate consultorios
created by the first (buggy) run of this seed were soft-deleted, but their working-hour
rows were left in place: **712 rows out of 2,378**, all belonging to facilities that no
longer appear in the API or the UI. 28 of the 156 duplicates have no rows at all, so the
leftover state is also internally inconsistent.

Impact: none on the application. Every read path goes through `facility.working_hours`
on a queryset that already filters `deleted=False`; the API, the serializers and the
`open_now` / `open_days` filters are unaffected. The risk is limited to direct queries
(shell, ad-hoc SQL, analytics) that join `facility_facilityworkinghours` without
filtering the parent facility — and to manual debugging, where a row can point at a
facility that returns 404.

It was reviewed and deliberately left in place on 2026-12-02, to be purged only as part
of an explicit cleanup:

```python
from care.facility.models import FacilityWorkingHours

FacilityWorkingHours.objects.filter(facility__deleted=True).delete()
```

No foreign key points at `FacilityWorkingHours`, so the delete is safe. The same
asymmetry applies to `FacilityFlag`, `FacilityOrganization` and the facility-user
allocations of those 156 rows; those were not inspected and would need a case-by-case
review before deleting anything.

### 5 pre-existing duplicate groups

`Abejales`, `El Palmar` (three rows), `Palmar de La Copé`, `Lobatera` and `Barrio Sucre`
already had two or more rows with the same name inside the same ASIC before this work.
The seed adopts the oldest as canonical, updates it, and reports the rest as warnings
without touching them. Merging those groups is a separate data-quality task.

## Verification

- Seed run twice on the working database: `0 created / 0 updated / 433 unchanged` on the
  second run.
- Fresh disposable database, migrations from zero plus one seed run: 25 ASICs,
  433 facilities (273 CPT + 160 non-CPT), zero discrepancies in email, phone, address,
  active status and hours against the directory; a second run created nothing.
- 55 tests covering working hours (spec, API and model-level constraints) pass.
