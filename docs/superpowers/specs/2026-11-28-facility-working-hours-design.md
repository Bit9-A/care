# Facility working hours + email at registration — design

Date: 2026-11-28
Status: approved by user (design), pending spec review
Repos: `care` (backend, branch `feat/asic-backend`), `care_fe` (frontend, branch `feat/asic-frontend`)

## Problem

Institutions ("instituciones de salud" = CARE `Facility`) are registered through
`FacilityForm` in the admin/organization flow. The form captures type, classification,
name, features, specialties, phone, pincode, address and coordinates, but:

1. There is no way to record **opening hours per weekday** (reference product:
   GeoSalud Táchira, which stores per-day `closed` / `24 hours` / `open–close`).
2. There is no **email** field on `Facility` at all.

Goal of this slice: capture, persist and display both. No real-time "open now"
indicator, no filtering by hours, no holiday exceptions.

## Decisions (user-approved)

| Question | Decision |
| --- | --- |
| Hours shape | One range per weekday + explicit `closed` and `24 hours` states |
| Storage | Relational table `FacilityWorkingHours` (one row per facility × weekday), not a JSONField |
| Email | Real DB column on `Facility`, required in the form, tolerant in the API |
| Scope | Save + display only (form and facility detail) |

Rejected: reusing `Availability` from `care/emr/models/scheduling/schedule.py` —
it is scoped to `SchedulableResource` (practitioner / location / healthcare service)
and models token slots, not institution opening hours. Also rejected: `Facility.extensions`
JSONField for email, because a contact email must be validated and queryable.

Note on `care/AGENTS.md` ("features go in a plugin, never in the core"): this project
already extends the core `Facility` model and specs (classification, specialties catalog
in commits `15e7e999b`, `9b997bdfa`). This change follows that established fork pattern.

## Backend (`care`)

### Model

New file `care/facility/models/working_hours.py`, imported from `care/facility/models/__init__.py`:

```python
class FacilityWorkingHours(models.Model):
    facility = models.ForeignKey(
        "facility.Facility", on_delete=models.CASCADE, related_name="working_hours"
    )
    day_of_week = models.PositiveSmallIntegerField()  # 0 = Monday .. 6 = Sunday (ISO)
    is_closed = models.BooleanField(default=False)
    is_24_hours = models.BooleanField(default=False)
    open_time = models.TimeField(null=True, blank=True)
    close_time = models.TimeField(null=True, blank=True)
```

Constraints:

- `unique_together = ("facility", "day_of_week")`
- `CheckConstraint`: `NOT (is_closed AND is_24_hours)`
- `CheckConstraint`: `is_closed OR is_24_hours OR (open_time IS NOT NULL AND close_time IS NOT NULL AND open_time < close_time)`
- `clean()` mirrors the same rules with readable error messages (used by tests/backoffice).

Times are local wall-clock values (no timezone conversion, no overnight ranges).
A 24-hour institution uses `is_24_hours=True`, never `00:00–23:59`.

`Facility` model (`care/facility/models/facility.py`):

```python
email = models.EmailField(blank=True, default="")
```

Blank default keeps fixtures, factories and existing creation paths working. The form
enforces required; the API does not.

### Migration

One migration generated with `makemigrations` (never hand-written), expected number
`0494_...`, adding `Facility.email` and the new model.

### API specs (`care/emr/resources/facility/spec.py`)

Write side:

```python
class FacilityWorkingHoursSpec(BaseModel):
    day_of_week: int = Field(ge=0, le=6)
    is_closed: bool = False
    is_24_hours: bool = False
    open_time: time | None = None
    close_time: time | None = None
```

`email: EmailStr | None = None` goes on `FacilityBaseSpec` (a plain column, cheap on list
reads). `working_hours` must **not** go on `FacilityBaseSpec`: that base also feeds
`FacilityMinimalReadSpec` and the list endpoint, which would then pay a 7-row query per
facility. It goes on `FacilityCreateSpec` (also used as the update spec:
`pydantic_model = FacilityCreateSpec` in the viewset) and on `FacilityReadSpec`
(`FacilityRetrieveSpec` inherits it):

```python
class FacilityCreateSpec(ExtensionValidator, FacilityBaseSpec):
    ...
    working_hours: list[FacilityWorkingHoursSpec] | None = None

class FacilityReadSpec(ExtensionListRenderer, FacilityBaseSpec):
    ...
    working_hours: list[FacilityWorkingHoursSpec] = []
```

Validators:

- `working_hours is None` → untouched (absent/partial payload).
- `[]` → explicit clear (accepted on update, no-op on create).
- A non-empty list must contain exactly 7 entries, one per `day_of_week`, no duplicates.
- `is_closed` and `is_24_hours` are mutually exclusive.
- `is_closed` or `is_24_hours` → `open_time` and `close_time` must be `None`.
- Otherwise both times are required and `open_time < close_time`.

Read side — `FacilityReadSpec.perform_extra_serialization` adds
`mapping["working_hours"] = [...]` sorted by `day_of_week`, following the existing
`specialties` pattern (`.to_json()` of the nested spec). Facilities with no rows
serialize `working_hours: []`.

Update semantics: list means **replace all rows**; `None`/absent means leave untouched.
This mirrors how `specialties` guards on `model_fields_set`.

### Viewset (`care/emr/api/viewsets/facility.py`)

- `get_queryset`: add `prefetch_related("working_hours")` next to the existing
  `prefetch_related("specialties")` so read specs do not N+1.
- `perform_create(self, instance)`: after `super().perform_create(instance)`, bulk-create
  the rows when `working_hours` was provided, inside the existing `transaction.atomic()`.
- `perform_update(self, instance)`: replace rows (delete + bulk-create) only when
  `working_hours` is in `model_fields_set`; `[]` deletes all rows.
- No new endpoint, no new permission: `can_create_facility` / update authorization unchanged.
- `AllFacilityViewSet` (public list) uses `FacilityMinimalReadSpec`, so it neither gains nor
  pays for `working_hours`; it does expose `email`, which is intended.

### API contract

Create/update payload additions:

```json
{
  "email": "hospital.central@salud.gob.ve",
  "working_hours": [
    { "day_of_week": 0, "is_closed": false, "is_24_hours": false, "open_time": "08:00", "close_time": "17:00" },
    { "day_of_week": 1, "is_closed": false, "is_24_hours": false, "open_time": "08:00", "close_time": "17:00" },
    { "day_of_week": 2, "is_closed": false, "is_24_hours": false, "open_time": "08:00", "close_time": "17:00" },
    { "day_of_week": 3, "is_closed": false, "is_24_hours": false, "open_time": "08:00", "close_time": "17:00" },
    { "day_of_week": 4, "is_closed": false, "is_24_hours": false, "open_time": "08:00", "close_time": "17:00" },
    { "day_of_week": 5, "is_closed": false, "is_24_hours": true },
    { "day_of_week": 6, "is_closed": true }
  ]
}
```

Read payload returns the same `working_hours` array plus `email` (empty string for
legacy facilities).

## Frontend (`care_fe`)

### Types

`src/types/facility/facility.ts`:

```ts
export type FacilityWorkingHours = {
  day_of_week: number;
  is_closed: boolean;
  is_24_hours: boolean;
  open_time: string | null;
  close_time: string | null;
};
```

Add `email?: string` and `working_hours?: FacilityWorkingHours[]` to `FacilityBase`,
`FacilityCreate`; `working_hours: FacilityWorkingHours[]` on `FacilityRead`.

### Form

`src/components/Facility/FacilityForm.tsx` (single `Sheet`, four sections today):

1. **Contact Information**: add `email` input (`type="email"`) next to `phone_number`;
   zod `.string().min(1).email()`.
2. New section **"Horario de atención"** between Contact and Location, containing the new
   `src/components/Facility/FacilityWorkingHoursField.tsx`:
   - Rows Monday→Sunday using existing i18n keys `DAYS_OF_WEEK__0..6` (already present in
     both `en.json` and `es.json`).
   - Per row: three-state control (`Cerrado` / `24 horas` / `Horario`) plus two
     `<input type="time">` fields enabled only in `Horario` mode.
   - Presentational + controlled (`value`, `onChange`), wired through `Controller`; no new
     form library, no new state store.
3. Zod `superRefine`: for each day in `Horario` mode require both times and `open < close`;
   closed/24h days must not submit times.

Defaults: create → 7 rows, all `is_closed: true`. Edit → map API rows by `day_of_week`;
missing days fall back to closed.

### Display

- `src/pages/Facility/FacilityDetailsPage.tsx` and
  `src/pages/Facility/components/FacilityCard.tsx` (confirm exact contact block during
  implementation): add email next to phone and a "Horario de atención" block listing
  Lun–Dom as `Cerrado`, `24 horas` or `08:00–17:00`.
- Facility with `working_hours: []` → single line "No informado".

### i18n

New keys in **both** `public/locale/en.json` and `public/locale/es.json` (this fork keeps
both in sync; `src/i18n.ts` falls back to `es`):

`working_hours`, `working_hours_description`, `working_hours_not_reported`,
`closed`, `open_24_hours`, `opening_time`, `closing_time`, `email`, `invalid_email`.

Reuse `DAYS_OF_WEEK__0..6` for day labels.

## Edge cases

| Case | Behavior |
| --- | --- |
| Legacy facility (no rows) | API returns `[]`; detail shows "No informado"; edit form starts all days closed |
| Legacy facility (no email) | DB `""`; detail hides the email row; edit form requires it before saving |
| Same facility updated without `working_hours` | Rows untouched |
| `working_hours: []` on update | All rows deleted (explicit clear) |
| Duplicate or missing weekday in payload | 400 with a field-level message |
| `is_closed` with times | 400 |
| `open_time >= close_time` | 400 |
| Unauthenticated public list | Exposes email and hours only for `is_public` facilities, unchanged |

## Testing

Backend (`make test path="care.facility care.emr"`):

1. Spec: 7 valid days accepted; duplicate day rejected; 6 days rejected; closed+times
   rejected; closed+24h rejected; `open >= close` rejected.
2. Model: unique constraint, check constraints, `clean()`.
3. API: create with hours → 7 rows; read returns them sorted; update replaces; update
   without field leaves rows; `[]` clears; unauthorized user gets 403 (unchanged).
4. Email: invalid format rejected by spec; blank accepted; returned on read.

Frontend:

1. `npx tsc --noEmit` and `npm run lint-fix`.
2. Manual/Playwright: register an institution with mixed days (open / 24h / closed) and
   email, then verify the detail page renders all three states.
3. Existing facility edit round-trip: load → save without touching hours → rows unchanged.

## Out of scope

- "Open now" indicator, filtering or sorting by hours.
- Holidays / `AvailabilityException`.
- Email uniqueness or verification, notifications to that address.
- Any change to `Availability`, `Schedule` or token-slot scheduling.
- Migration/backfill of hours for existing facilities.

## Risks

- `FacilityBaseSpec` is shared by list/minimal/read/create/update: only `email` is added
  there (optional, blank default, `max_length=254`). `working_hours` is scoped to
  create/update and read specs, so `FacilityMinimalReadSpec` and the public
  `getallfacilities` listing stay unchanged. The authenticated facility list uses
  `FacilityReadSpec`, so it does include `working_hours` — covered by the
  `prefetch_related` in `FacilityViewSet.get_queryset`.
- `docs/superpowers` lives inside the Sphinx docs tree; it is not part of the built docs
  (no `.rst` reference), so `make docs` is unaffected.

## Implementation order

1. Backend model + migration + constraints.
2. Backend specs + validators + viewset sync.
3. Backend tests.
4. Frontend types + `FacilityWorkingHoursField` + form integration + i18n.
5. Facility detail display.
6. Verification: backend tests, `ruff`, `tsc`, targeted Playwright.
