# ASIC multi-select filter — implementation plan

Date: 2026-12-02
Spec: `docs/superpowers/specs/2026-12-02-asic-multi-filter-design.md`
Repos: `care` (branch `feat/asic-backend`) → `care_fe` (branch `feat/asic-frontend`)

Both branches currently have **zero commits ahead of `base-espanol`** (verified
`git log base-espanol..HEAD` empty in both). Clean start, no work to preserve.

## Naming decision (locked)

The query param is **`asics`** (plural), matching `specialties`/`features`/`open_days`.
The context-mapping pass proposed `asic`; rejected — the value is a list, and every other
multi-value param here is plural. This name appears in the spec and must be used consistently
in backend, badges, and both pages.

## Corrections from live verification (override the spec where they differ)

1. **`org_type=govt` is mandatory, not optional.** `OrganizationPublicViewSet.get_queryset`
   (`organization.py:65-69`) does **not** filter by org type — it only special-cases an empty
   `parent`. Proven against the live API:
   `GET /api/v1/govt/organization/?limit=500` → 37 results: **27 `govt`, 3 `product_supplier`,
   7 `role`**. So the name is misleading; without `org_type=govt` the ASIC options list can
   pick up non-govt children. With it, `parent=<táchira>&org_type=govt` returns exactly 25.
   No existing frontend caller passes `org_type` today (`useOrganizationLevel.ts` relies on
   `level_cache`), so this is a new requirement for this feature, not a refactor of theirs.
2. **No extra "children" fetch is needed for visibility.** The route org object already
   carries `has_children`, verified accurate: **0 stale rows** across all govt orgs
   (compared against a real `COUNT(children)` subquery). Táchira `has_children=True` /
   real=25; ASIC `has_children=False` / real=0. So one org fetch yields both the visibility
   answer and `parent.id`.
3. **The org object is not in scope on either page.** Both `OrganizationGeoSalud.tsx:68` and
   `OrganizationFacilities.tsx:34-37` receive only `id: string`; `OrganizationLayout` fetches
   the org under query key `["organization", id]` but its render-prop exposes only
   `{ orgPermissions }` (`OrganizationLayout.tsx:52`). Fix by adding a per-page
   `useQuery(["organization", id], organizationApi.get)` — it shares the layout's cache key,
   so it is a cache hit, not a second request.

## Confirmed API/data facts

| Fact | Value |
| --- | --- |
| `Organization.id` in FE responses | external_id UUID (Táchira `d1e307e0-28c2-4b28-9183-5202811a2316`) |
| Backend `parent` filter | `filters.UUIDFilter(field_name="parent__external_id")` (`organization.py:50`) |
| `parent` payload | `{ id, name, parent, metadata, org_type, level_cache, description, cache_expiry }` |
| `parent.id` semantics | **external_id**, set by `Organization.get_parent_json` (`organization.py:51`, `str(self.parent.external_id)`) — every id this feature touches is an external_id, no PK anywhere |
| `has_children` / `parent` availability | `OrganizationReadSpec` re-declares both (`spec.py:56-57`) and sets `mapping["id"] = obj.external_id` (`:61`), overriding the base `__exclude__ = ["parent"]` (`:19`). Shared by the authed viewset and the public one, so the `["organization", id]` cache hit is valid. |
| ASIC level | `level_cache=2`; Táchira `1`; Venezuela `0` |
| Test infra | `Facility.sync_cache()` runs on **every** save (`facility.py:304`, outside `if is_create`); `Organization.save()` populates `parent_cache`/`level_cache` — no manual cache calls in tests |

## Phase 1 — Backend (`care`)

Strict TDD: write the failing tests first, then the implementation.

### 1.1 Failing tests

`care/care/emr/tests/test_facility_api.py`. Add a `TestFacilityAsicFilter(CareAPITestBase)`
beside the existing filter classes (precedents: `test_filter_combined_keeps_count_correct`
L474, `test_malformed_organization_returns_404` L644).

Build the hierarchy with the inherited helpers — `create_organization(org_type="govt",
parent=<state>)` yields a correct `parent_cache`, and `create_facility(geo_organization=…)`
re-derives `geo_organization_cache` on save. No fixture data from the Táchira seeds is
needed, and none should be assumed present in the test DB.

Cases, in this order:

| Test | Expectation |
| --- | --- |
| `test_filter_by_single_asic` | only that ASIC's facilities |
| `test_filter_by_multiple_asics_is_union` | 11+13-style arithmetic: union count, **no duplicate ids** |
| `test_asic_filter_includes_subtree` | grandchild org's facility matches its ancestor ASIC |
| `test_asic_and_organization_combine` | `organization=<state>&asics=<a,b>` == the union (state is ancestor of both) |
| `test_asic_siblings_under_wrong_organization_is_empty` | `organization=<asic_a>&asics=<asic_b>` → 0 rows. Documents the trap; pins the frontend derivation rule |
| `test_empty_asics_is_noop` | `asics=""` returns everything the scope allows |
| `test_unknown_asic_returns_404` | valid UUID, no row → 404 |
| `test_malformed_asic_returns_404` | `asics=not-a-uuid` → 404, **not** 500 |
| `test_filter_options_honours_asics` | option arrays shrink to the selected ASICs |

**Deliberate contract choice.** This file already contains both conventions:
`test_malformed_filters_are_ignored` (L519) expects silent-ignore for `classification`/
`specialties`, while the organization tests expect 404. `asics` is a **scope** filter like
`organization`, so it follows the 404 family: silently dropping an unknown ASIC would make a
typo indistinguishable from "this ASIC has no facilities".

Run: `docker exec care-backend-1 python manage.py test care.emr.tests.test_facility_api --keepdb`
(then the wider `care.emr`). Expect these to fail before 1.2 exists.

### 1.2 Implementation

`care/care/emr/api/viewsets/facility.py`:

1. Add `filter_facilities_by_organizations(queryset, external_ids)` — resolve all ids in one
   `Organization.objects.filter(external_id__in=…)` read, 404 if the count does not match or
   any token is unparsable, then `geo_organization_cache__overlap=[…ids]`.
2. Refactor `filter_facilities_by_organization` (L89-100) to delegate to it with a
   single-element list. Keep it as the single source of truth: the list endpoint and
   `filter_options` must keep answering identically, which is why the current code shares one
   helper. Preserve the existing docstring intent ("never a silently wider scope").
3. Add `class GeoOrganizationsFilter(Filter)` (subclass plain `Filter`, not `UUIDFilter` —
   the value is a comma string, and `UUIDFilter` would reject it before our `filter()` runs)
   and register `asics = GeoOrganizationsFilter()` on `FacilityFilters` (L200-209).
   Empty-string value must be a no-op, not a 404.
4. `FacilityFilterOptionsMixin.filter_options` (L281-294): apply the `asics` union after the
   organization scope, still computed from `get_queryset()`. Add the matching
   `OpenApiParameter(name="asics", …)` so the docs don't drift.

No models, no migrations. The filter lands on both viewsets automatically because
`FacilityFilters` is shared.

### 1.3 Gate

`ruff check --fix . && ruff format .`, focused tests green, then sanity-check over HTTP after
`docker restart care-backend-1` if testing against the running dev server — this checkout's
reloader is known to serve stale code (workspace `AGENTS.md`).

Commit: `feat(establecimientos): filtro múltiple por ASIC`.

## Phase 2 — Frontend (`care_fe`)

### 2.1 Filter bar

`src/pages/Facility/components/FacilityFiltersBar.tsx`

- Props (L105-132) + destructuring (L134-145): add `showAsic?: boolean` (default `false`,
  mirroring `showFacilityType`) and `asics?: string`.
- Parse with the existing `parseList` (L52-56); emit through the existing `joinList` so the
  request layer never emits repeated keys.
- Options query, copying the `specialties` catalog shape (L246-252):

  ```ts
  queryKey: ["asic-organizations", asicParentId]
  organizationApi.getPublicOrganizations, {
    queryParams: { parent: asicParentId, org_type: "govt", limit: 200 }
  }
  ```

  `org_type: "govt"` is required (Correction 1). Options map to `{ label: org.name,
  value: org.id }` (`org.id` is the external_id).
- Render the group only when `showAsic && asicParentId && options.length > 0`. The empty-list
  check is what makes the flag-vs-reality mismatch harmless if `has_children` is ever wrong:
  the control disappears instead of showing a broken filter.
- Group block between the specialties block (L414-432) and working-hours (L434-475), using the
  same `<div className="space-y-2">` + `MultiSelect` structure, `translationBaseKey` per the
  sibling groups.
- Wire it into **all four** places the existing groups are registered, or it will half-work:
  `currentValues` (L295-302, else `emit` mis-detects no-ops), the `emit` keys, `activeCount`
  (L313-319, else the "Filtros" badge under-counts), and `clearFilters` (L328-340).
- `filter_options` request (L188-201): forward `asics` and use the **derived** organization
  (see 2.2) in `queryParams.organization`, so counts match the visible rows.

### 2.2 The derivation, centralized

Put the ASIC-layer logic in `geoSaludUtils.ts` or a small sibling module — **not** duplicated
in both pages.

**Derived by `level_cache`, not by `has_children`.** Live-verified org data in this
deployment:

| org | level_cache | has_children | govt children |
| --- | --- | --- | --- |
| Venezuela | 0 | True | 1 (Táchira) |
| Táchira | 1 | True | 25 (all ASICs) |
| any ASIC | 2 | False | 0 |

```
asicParentId =
  routeOrg.level_cache === 1 ? routeOrg.id            // state page: ASICs are its children
  : routeOrg.level_cache === 2 ? routeOrg.parent?.id  // ASIC page: siblings via parent
  : undefined                                         // country level or deeper: no control

organization = qParams.asics ? asicParentId : routeOrg.id
```

`undefined` means: no control, no options query, no `asics` param.

> **Corrected 2026-12-02.** An earlier revision of this plan used
> `routeOrg.has_children ? routeOrg.id : routeOrg.parent?.id`. That is wrong at country level:
> Venezuela has `has_children=True`, so `asicParent` resolved to Venezuela and the control
> rendered a **state** as if it were an ASIC. The "no parent ⇒ no control" guard did not catch
> it, because Venezuela does have children. `level_cache` is the signal that actually
> discriminates, and it is already present on both the org object and the nested `parent`
> (`OrganizationReadSpec`), so this costs no extra fetch.
>
> The `level_cache === 2` test encodes this fork's seeded shape (Venezuela 0 → state 1 → ASIC
> 2). If a deeper administrative layer is ever introduced, the structural test stops being
> sufficient and the `govt_org_type="asic"` marker listed in Out of scope becomes necessary.

With no selection the outgoing request stays byte-for-byte what these pages send today, which
is what keeps "clear filters" from silently widening an ASIC page to the whole state.

`OrganizationFacilities` is also reachable as
`/organization/:navOrganizationId/children/:id/facilities` — the derivation must use the
**leaf** `id`, since it depends on that specific org's `level_cache`.

### 2.3 Pages

- `src/pages/Organization/OrganizationGeoSalud.tsx` — add the `["organization", id]` query
  (Correction 3); replace the hard-coded `organization: id` at L91 with the derived value;
  add `...(qParams.asics && { asics: qParams.asics })` plus `qParams.asics` in the deps array
  (L102-111); pass `showAsic`, `organizationId=<derived>`, `asics={qParams.asics}` at
  L464-475. No map-specific work: markers and list share one fetch (L120-134).
- `src/pages/Organization/OrganizationFacilities.tsx` — same treatment at L68 (query params)
  and L127-138 (call site).
- `FacilitiesPage.tsx` — **untouched.** It must not pass `showAsic`.

### 2.4 Badges

`src/pages/Facility/components/facilityFilterBadges.ts` — append `"asics"` to
`FACILITY_FILTER_PARAMS` (L16-24; `removeFilters` in both pages then clears it for free) and
add a `value("asics", "asics", …)` entry (L84-100) using the `specialties` count-label style.
`organization` stays out of that list.

### 2.5 i18n

`asic`, `select_asic`, `asic_selected_one`/`asic_selected_other`, `no_asic_available` in
**both** `public/locale/en.json` and `public/locale/es.json` (neutral Spanish), per the
`fallbackLng: "es"` + `load: "currentOnly"` exception documented in the spec and already
applied to the sibling filter keys (`specialties` en:6178/es:295, `filters` en:2797/es:136).

### 2.6 Gate

`npx tsc --noEmit` → `npm run lint-fix && npm run format` → manual pass on
`/organization/:id/geosalud` (map + list must agree) and `/organization/:id/facilities`, with
the two checks that matter: no selection ⇒ request identical to today; on an ASIC route,
selecting a sibling ⇒ that sibling's facilities, **not** an empty list.

## Encoding note (do not chase this)

Live API output through PowerShell renders `Táchira` as `Tǭchira`. The DB and HTTP payloads
are correct UTF-8: `?name=ASIC%20Hugo%20Murzi` matched and `?name=T%C3%A1chira` returned the
right org. It is a Windows console codepage artifact, not a data bug, and not something the
feature needs to fix. Practical consequence for tests: never assert on accented organization
names, and never string-compare names in the frontend — keys are `id`s.

Related trap worth encoding in code, not just here: `organization.py:67-68` turns an **empty**
`parent` into `parent__isnull=True`, i.e. a query for root orgs. So an unset `asicParentId`
must never reach the options query — the `if (!asicParentId) disable query` guard in 2.1 is
load-bearing, not cosmetic.

## Delivery status (2026-12-02, verified against git objects rather than agent reports)

| Item | State |
| --- | --- |
| Backend `feat/asic-backend` | 2 commits: `8405ec72f` (filter) + `b55644c83` (review fixes). `test_facility_api` green; committed blob verified free of the concurrent `open_time_2` hunk |
| Frontend `feat/asic-frontend` | 2 commits: `b2e7f1f55` (filter) + `33173b6e9` (level_cache correction). `FacilitiesPage.tsx` verified untouched |
| Concurrent-process files | Still unstaged and intact in both repos; no amend/stash/restore was used |
| Review lenses run | `review-reliability` + `review-risk` on the backend commit |

### Deviation found after implementation — unit test was not wired

`asicScope.test.ts` (the guard for the ASIC-layer rule) was committed under `src/`, but this
repo's only Node unit runner is `test:unit -> node --import tsx --test "plugins/**/*.test.ts"`,
whose glob excludes `src/**`. The test therefore ran in no script and no CI job. It was also
unreproducible locally because `tsx` is a declared devDependency missing from this checkout's
`node_modules`. Tracked fix: extend the `test:unit` glob to include `src/**/*.test.ts`.

Lesson recorded in engram: in this repo, a `src/**.test.ts` file is **inert by default**.

## Still pending

- **Manual browser pass** (plan §2.6): GeoSalud map markers vs list agreement, and the two
  regression checks. Requires `docker restart care-backend-1` (~2 min for collectstatic +
  compilemessages) because the reloader serves stale code.
- **GIN index** on `geo_organization_cache`: deferred, needs a free migration slot (the
  concurrent process owns `0495_...`). Cap of 100 tokens bounds the blast radius meanwhile.
- PR creation in both repos (branches are local, unpushed).

## Out of this plan

- No Playwright suite, matching the sibling spec's decision.
- No `govt_org_type="asic"` metadata seeding; structural `parent=` is sufficient and verified.
- **Pre-existing, worth its own issue:** `/api/v1/govt/organization/` is unauthenticated
  (`authentication_classes = []`, `permission_classes = []`) and returns `role` and
  `product_supplier` organizations. This plan only stops *our* UI from being affected by it.
