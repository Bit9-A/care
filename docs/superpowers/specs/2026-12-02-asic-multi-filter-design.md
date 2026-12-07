# ASIC multi-select filter (GeoSalud + org facility list) — design

Date: 2026-12-02
Status: approved (option A)
Scope: `care` (backend) + `care_fe` (frontend)
Depends on: `docs/superpowers/specs/2026-12-01-facility-filters-design.md`

## Problem

An ASIC (Área de Salud Integral Comunitaria) is a `govt` Organization seeded as a direct
child of Táchira — 25 of them, `care/care/fixtures/scripts/tachira_asics.py:17-48`. Every
Facility carries a `geo_organization` FK pointing at its ASIC
(`care/care/facility/models/facility.py:215-283`, plus the `geo_organization_cache`
ancestor array).

Today neither the GeoSalud map (`/organization/:id/geosalud`) nor the org-scoped facility
list (`/organization/:id/facilities`) lets a user narrow results to a set of ASICS. Both
expose a single hard-wired `organization` scope, which is page context, not a user filter.
The public `/nearby_facilities` page is intentionally out of scope (user decision).

## Current state (verified)

Backend, `care/care/emr/api/viewsets/facility.py`:

- `filter_facilities_by_organization()` (L89-100) takes **one** `external_id` and applies
  `geo_organization_cache__overlap=[organization.id]`. Because `overlap` is "contains any
  of", passing N ids already yields the union of N subtrees — the multi-value semantics we
  need come for free at the ORM layer.
- `GeoOrganizationFilter(filters.UUIDFilter)` (L103-105) wraps it for the `organization`
  param. Contract, per its own docstring: empty = no-op, unknown or malformed = 404,
  "never a silently wider scope".
- `FacilityFilters` (L200-209) is shared by `FacilityViewSet` (authenticated
  `/api/v1/facility/`) and `AllFacilityViewSet` (public `/api/v1/getallfacilities/`), so a
  filter added there reaches both.
- `FacilityFilterOptionsMixin.filter_options` (L281-294) reads only
  `request.query_params.get("organization")` and computes options from
  `get_queryset()` (visibility rules included), never `filter_queryset()`.
- Multi-value precedents in the same file: `SpecialtyFilter` (L127-149) and
  `IntegerMultiSelectFilter` (L108-124) split on `,` and **ignore** malformed tokens. The
  org filter deliberately does **not** follow that forgiving behaviour.
- Organization hierarchy is filterable already: `OrganizationFilter`
  (`care/care/emr/api/viewsets/organization.py:49-54`) supports `parent` (external_id),
  `org_type`, `level_cache`, and `OrganizationPublicViewSet` (L57-69,
  `/api/v1/govt/organization/`) needs no auth. ASIC children of Táchira are fetchable
  today; **no new endpoint is required**.

Frontend, `care_fe`:

- `FacilityFiltersBar` (`src/pages/Facility/components/FacilityFiltersBar.tsx`) is the
  shared filter row. Rendered by `FacilitiesPage.tsx` (public),
  `OrganizationFacilities.tsx` (authenticated) **and** `OrganizationGeoSalud.tsx:464-467`
  (`showFacilityType`, `organizationId={id}`). One component covers all three modules.
- `FACILITY_FILTER_PARAMS` (`facilityFilterBadges.ts:16-24`) lists clearable params and
  omits `organization` on purpose (page context must survive "clear filters").
- `OrganizationGeoSalud.tsx:72-134` sends all filters as server query params (except the
  located/unlocated segmented control) and a **single fetch feeds both the map markers and
  the side list**, so one param narrows both views at once.
- Reusable ASIC options source: `organizationApi.getPublicOrganizations` as used by
  `src/hooks/useOrganizationLevel.ts:34`, or the internals of
  `src/components/Organization/GovtOrganizationPicker.tsx:63-74`.

## Decision: option A (additive `asics` param), with scope normalized to the ASIC parent

**Pages in scope (user decision):** GeoSalud and the org-scoped facility list only. The
public `/nearby_facilities` page is **excluded**, so the ASIC group is opt-in via a prop on
the shared bar (precedent: the existing `showFacilityType`).

Chosen over reusing `organization`: keeping the ASIC filter on its own param preserves the
"page context is never cleared" invariant, and on the two in-scope routes the context value
stays a single stable org id.

### The trap this avoids

`Facility.sync_cache` (`care/care/facility/models/facility.py:264-270`) stores
`[*geo_organization.parent_cache, geo_organization.id]`, and the seed attaches institutions
**directly** to the ASIC (`tachira_instituciones.py:748`) with nothing below it. Two
consequences:

- On `/organization/<asic_x>/...` a naive `organization=asic_x AND asics=asic_y` returns
  **nothing** — a facility of Y has Y in its cache, not X.
- On the same page, "govt children of the current org" is an **empty** options list, because
  ASICs have no child organizations.

So a plain additive filter would be inert exactly where these routes are used most.

### Rule: derive an `asicParent` and keep both params consistent

`asicParent` = the organization one level above the ASIC layer, resolved **by `level_cache`**
(state-level route org → itself; ASIC-level route org → its `parent`; anything else, including
country level → no filter). The page then sends `organization=<asicParent>` plus `asics=<subset
of asicParent's govt children>` whenever a selection exists, and leaves `organization=<route
org>` untouched when it does not. This keeps every selected ASIC a child of the scope, so the
AND is never contradictory, while `organization` remains page context rather than a user
filter.

`level_cache` is used rather than a `has_children` test: Venezuela also has children, so a
children-based rule would resolve `asicParent` to the country and offer the **state** as if it
were an ASIC. See the plan §2.2 for the live-verified level table.

Why this is still option A: the context value is stable and derived from the route, never
written by the filter UI; clearing `asics` simply returns to the default selection.

Permission behavior is safe by construction: `get_queryset()` narrows by the user's
organization memberships (`facility.py:305-314`) **before** the filterset runs, so widening
the scope to the state level can only return fewer rows, never expose another org's
facilities.

## API contract (addition)

| Param | Format | Semantics |
| --- | --- | --- |
| `asics` | comma-separated org `external_id`s | OR — facility belongs to **any** listed ASIC subtree |

Rules:

- Absent/empty value is a no-op (matches `organization`).
- Unknown `external_id` or a non-UUID token → **404**, mirroring `GeoOrganizationFilter`.
  Silently dropping an unknown ASIC would make a typo look like "this ASIC has no
  facilities", which is the failure mode the existing org filter was written to avoid.
  Malformed input must not surface as a 500.
- Value is joined with `,` client-side, exactly like `specialties`/`classification`, so the
  request layer does not emit repeated keys.
- No model changes, no migrations.

## Backend design

`care/care/emr/api/viewsets/facility.py`:

1. Add a list-shaped helper (`filter_facilities_by_organizations`) that resolves the ids in
   **one** query, 404s when any id is missing or unparsable, and returns
   `queryset.filter(geo_organization_cache__overlap=[...ids])`. Refactor the existing
   single-id helper to delegate to it, so list and `filter_options` keep answering
   identically — that shared-helper property is why the current code is structured this way
   and must not be duplicated.
2. Add `class GeoOrganizationsFilter(Filter)` using that helper, and register
   `asics = GeoOrganizationsFilter()` on `FacilityFilters`. Reachable on both viewsets for
   free.
3. Make `filter_options` honour `asics` too (apply scope, then the ASIC union, still from
   `get_queryset()`), so category/classification/specialty counts reflect what the map or
   list actually shows. Document the new parameter in the existing `OpenApiParameter` list.

## Frontend design

1. New **ASIC** group inside `FacilityFiltersBar`, behind an opt-in prop (mirroring the
   existing `showFacilityType`), following the established `MultiSelect` group pattern.
   Chips render the organization name. Passed by `OrganizationGeoSalud.tsx` and
   `OrganizationFacilities.tsx`; **not** by `FacilitiesPage.tsx`.
2. Options = the `govt` children of `asicParent`, fetched with
   `organizationApi.getPublicOrganizations({ org_type: "govt", parent: <asicParent>, limit: 200 })`
   (the fetch pattern already in `useOrganizationLevel.ts:34`). At Táchira level this yields
   exactly the 25 ASICs; nothing is hard-coded and no state UUID is baked into the frontend.
3. **Param derivation, stated precisely.** With `routeOrg` = the `:id` of the route:
   - `asics` empty → send `organization=routeOrg` and no `asics`. This is byte-for-byte
     today's request, so the default page state is unchanged and "clear filters" cannot
     silently broaden an ASIC page to the whole state.
   - `asics` non-empty → send `organization=asicParent` plus `asics=<ids>` (comma-joined).
   The user never edits `organization`; the page derives it so the two params stay
   consistent. That is why no pre-selection of the current ASIC is used — it would make the
   cleared state differ from the current page's meaning.
4. The group renders only when `asicParent` resolves **and** the options response is non-empty,
   so neither a country-level page nor a scope with no ASIC layer shows a dead control.
5. Add `"asics"` to `FACILITY_FILTER_PARAMS` (it is a user filter, so it must be clearable)
   and a badge in `facilityFilterBadges.ts` using the selected-count style already used for
   `specialties`.
6. Forward `asics` on the `filter_options` request the bar already makes, so counts stay in
   sync. `organization` there must use the same derived value as the list query.
7. GeoSalud needs no map-specific work: its markers and list share the fetched queryset
   (`OrganizationGeoSalud.tsx:120-134`), so one param narrows both views together.
8. `OrganizationFacilities.tsx:68` hard-codes `organization: id`; it becomes the derived
   value from rule 3. Same for `OrganizationGeoSalud.tsx:91`.

Semantics for the user: the selection set is exactly the set of ASICs shown. Picking siblings
from an ASIC page replaces that ASIC; picking several unions them.

## i18n — fork exception (documented, with proof)

`care_fe/src/i18n.ts:152,159` sets `fallbackLng: "es"` with `load: "currentOnly"`, and the
comment states this deployment defaults to Spanish even on an English browser. Strings added
only to `en.json` therefore render as raw keys. New UI strings go to **both**
`public/locale/en.json` and `public/locale/es.json` (neutral Spanish), matching the
precedent set by `2026-12-01-facility-filters-design.md:97-100`.

This overrides the "edit `en.json` only, non-English is Crowdin-managed" rule in the
workspace `AGENTS.md` for strings belonging to this fork's own features. Called out here so
the contradiction is explicit rather than silently resolved.

## Data verification (2026-12-02, run against the live local DB)

Queried via `docker exec care-backend-1 python manage.py shell` (read-only):

| Check | Result |
| --- | --- |
| Direct `govt` children of Táchira | **25, all ASICs**, every `metadata={}` — no intermediate org |
| Organizations below an ASIC | **0** |
| Facilities total / `geo_organization` NULL / outside any ASIC | 538 / **0** / **2** (attached to "Venezuela") |
| `overlap=[c1,c2]` union | **24**, and `F(c1)=11`, `F(c2)=13` → **11+13=24 exactly**: OR is additive with no duplicate rows, so paginated `count` stays correct without `.distinct()` |
| `organization=Táchira` AND union | **24** — coherent at state level |
| `organization=ASIC1` AND `ASIC2` (siblings) | **0** — the trap, empirically confirmed |
| Ancestor chain of a picked ASIC | `[1, 2, 38]` (Venezuela, Táchira, ASIC) — contains both parent and self, which is what makes `organization=<asicParent> AND asics=…` work |

Consequences for the design:

- The `asicParent` rule is mandatory, not defensive. Without it the filter returns an empty
  list on every ASIC-level route, which is the common case for these two pages.
- Options may be derived purely structurally: `parent=Táchira` is exactly the 25 ASICs today,
  so no `govt_org_type` metadata is needed for v1.
- The 2 facilities attached to "Venezuela" are already invisible under
  `organization=Táchira` today, so the ASIC filter neither creates nor hides them. No
  migration/backfill needed.

## Testing

- Backend (focused, `make test path="care.emr"` / `manage.py test care.emr --keepdb`), added
  to `care/care/emr/tests/test_facility_api.py` next to the existing filter tests: union of
  two ASICs, ASIC subtree inclusion, AND with `organization`, exact result `count` with no
  duplicated rows, empty value no-op, unknown id → 404, malformed token → 404 (not 500),
  and `filter_options` scoping by `asics`.
- Frontend: `npx tsc --noEmit`, `npm run lint-fix && npm run format`, plus a manual pass on
  `/organization/:id/geosalud` (map markers and list must agree) and
  `/organization/:id/facilities`. Two regression checks matter most: with no ASIC selected the
  outgoing query is identical to today's, and on an ASIC-level route selecting a sibling
  returns that sibling's facilities rather than an empty list.
  Consistent with the sibling spec's choice of no new Playwright suite.

## Costs and notes

- Open risk now closed: the concern that Táchira might carry non-ASIC children (e.g. an
  intermediate "Red de Salud") was checked against the live DB and is **not** the case —
  exactly 25 children, all ASICs. If a future seed introduces a level between state and ASIC,
  the structural `parent=` derivation would need the `govt_org_type="asic"` marker listed in
  Out of scope.
- ~~no extra children fetch needed~~ **Superseded.** Visibility needs neither a children fetch
  nor `has_children`: `level_cache` (present on the org object *and* on the nested `parent`,
  `OrganizationReadSpec`) is the signal that identifies the ASIC layer. `has_children` was
  checked anyway and is currently accurate (0 stale rows vs a real `COUNT(children)`), but it
  cannot distinguish Venezuela (1 child = a state) from Táchira (25 children = ASICs), which is
  why it is not used for the derivation.
- The route org object is not in scope on either page (both receive only `id: string`;
  `OrganizationLayout` fetches under `queryKey: ["organization", id]` but its render-prop
  exposes just `{ orgPermissions }`). Each page issues its own `["organization", id]` query —
  the same key the layout already uses, so it is a react-query cache hit, not a second request.
- `org_type=govt` is **required** on the options request. `OrganizationPublicViewSet
  .get_queryset` (`organization.py:65-69`) does not filter by org type; the live endpoint
  returned 37 orgs of which 27 `govt`, 3 `product_supplier`, 7 `role`. See
  `docs/superpowers/plans/2026-12-02-asic-multi-filter-plan.md`.
- The public endpoint still accepts `asics` because `FacilityFilters` is shared by both
  viewsets (same property the sibling filter spec relied on). The public UI simply does not
  render the control; no per-viewset divergence is introduced, which keeps the two endpoints
  answering identically.

## Delivery

Two PRs, backend first (the frontend filter is inert without it), one per repo, branch
naming `issues/{issue#}/{short-name}`. Both changes are additive and leave existing
`organization` behaviour untouched, so neither PR blocks the other beyond ordering.

## Out of scope

- The public `/nearby_facilities` UI (`FacilitiesPage.tsx`) — user decision: filter appears in
  GeoSalud and the org-scoped list only. The shared `FacilityFilters` still accepts `asics`
  there; only the control is not rendered.
- Marking ASIC-level organizations with `metadata.govt_org_type = "asic"`. The seed
  (`tachira_asics.py:82-102`) sets only `name`/`description`, which is why options are
  derived structurally from `parent` instead of by type. Adding the metadata would also
  require `SYSTEM__govt_org_type__asic` labels and a re-seed; worth a follow-up, not needed
  for the filter to work.
- Multi-ASIC selection in the GeoSalud detail panel or "focus on map" flow.
- Saving/persisting ASIC presets across sessions.
- Sorting, or widening `FacilityMinimalReadSpec` to show ASIC on the card.
