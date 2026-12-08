from datetime import date, timedelta
from uuid import UUID

from django.db.models import Q, QuerySet
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from care.emr.api.viewsets.facility import MAX_ASIC_TOKENS
from care.emr.models.organization import (
    FacilityOrganizationUser,
    Organization,
    OrganizationUser,
)
from care.facility.models.facility import Facility
from indicators.computers import METRIC_COMPUTERS

DEFAULT_RANGE_DAYS = 30
MAX_RANGE_DAYS = 366
MAX_BIGINT = 9223372036854775807


def get_visible_facilities(user) -> QuerySet[Facility]:
    """Return active, non-deleted facilities visible to ``user``, mirroring FacilityViewSet."""
    qs = Facility.objects.filter(deleted=False, is_active=True).select_related(
        "geo_organization"
    )
    if user.is_superuser:
        return qs
    organization_ids = list(
        OrganizationUser.objects.filter(
            user=user,
            organization__deleted=False,
        ).values_list("organization_id", flat=True)
    )
    facility_ids = FacilityOrganizationUser.objects.filter(
        user=user,
        organization__deleted=False,
    ).values_list("organization__facility_id", flat=True)
    return qs.filter(
        Q(id__in=facility_ids) | Q(geo_organization_cache__overlap=organization_ids)
    )


def get_accessible_organizations(user) -> QuerySet[Organization]:
    """Return non-deleted organizations visible to ``user`` (direct, subtree, or via visible facilities)."""
    base_qs = Organization.objects.filter(deleted=False)
    if user.is_superuser:
        return base_qs

    user_org_ids = list(
        OrganizationUser.objects.filter(
            user=user,
            organization__deleted=False,
        ).values_list("organization_id", flat=True)
    )
    visible_geo_org_ids: set[int] = set()
    for cache_list in get_visible_facilities(user).values_list(
        "geo_organization_cache", flat=True
    ):
        if cache_list:
            visible_geo_org_ids.update(cache_list)

    accessible_ids = set(user_org_ids) | visible_geo_org_ids
    query = Q(id__in=accessible_ids)
    if user_org_ids:
        query |= Q(parent_cache__overlap=user_org_ids)
    return base_qs.filter(query)


def resolve_organization(user, raw_org: str | None) -> Organization:
    """Resolve an accessible Organization by UUID external_id (400 malformed, 404 unknown/out-of-scope)."""
    token = (raw_org or "").strip()
    if not token:
        msg = "Organization identifier is required."
        raise ValidationError({"org": msg})
    try:
        parsed_uuid = UUID(token)
    except ValueError as exc:
        msg = f"Invalid organization UUID '{raw_org}'."
        raise ValidationError({"org": msg}) from exc
    org = get_accessible_organizations(user).filter(external_id=parsed_uuid).first()
    if org is None:
        raise Http404("No Organization matches the given query.")
    return org


def resolve_facility(
    visible_facilities: QuerySet[Facility],
    raw_facility: str | None,
) -> Facility:
    """Resolve a facility by UUID external_id or ASCII integer PK strictly within visible_facilities."""
    token = (raw_facility or "").strip()
    if not token:
        msg = "Facility identifier is required."
        raise ValidationError({"facility": msg})
    if token.isascii() and token.isdigit():
        int_id = int(token)
        if int_id <= 0 or int_id > MAX_BIGINT:
            raise Http404("No Facility matches the given query.")
        facility = visible_facilities.filter(pk=int_id).first()
    else:
        try:
            parsed_uuid = UUID(token)
        except ValueError as exc:
            msg = (
                f"Invalid facility identifier '{raw_facility}'. "
                "Expected UUID or integer ID."
            )
            raise ValidationError({"facility": msg}) from exc
        facility = visible_facilities.filter(external_id=parsed_uuid).first()
    if facility is None:
        raise Http404("No Facility matches the given query.")
    return facility


def _resolve_accessible_asics_ids(user, raw_asics: str) -> list[int]:
    """Validate comma-separated ASIC org UUIDs against user's accessible organizations."""
    tokens = [value for value in raw_asics.split(",") if value]
    if len(tokens) > MAX_ASIC_TOKENS:
        msg = (
            f"Too many organization ids: {len(tokens)} supplied, at most "
            f"{MAX_ASIC_TOKENS} are allowed."
        )
        raise ValidationError({"asics": msg})
    external_ids: set[UUID] = set()
    for value in tokens:
        try:
            external_ids.add(UUID(str(value)))
        except ValueError:
            raise Http404("No Organization matches the given query.") from None
    if not external_ids:
        return []
    accessible_ids = list(
        get_accessible_organizations(user)
        .filter(external_id__in=external_ids)
        .values_list("id", flat=True)
    )
    if len(accessible_ids) != len(external_ids):
        raise Http404("No Organization matches the given query.")
    return accessible_ids


def scope_facilities(
    user,
    *,
    org: str | None = None,
    asics: str | None = None,
    facility: str | None = None,
) -> QuerySet[Facility]:
    """Apply user visibility and optional org/asics/facility filters without leaking out-of-scope orgs."""
    qs = get_visible_facilities(user)
    if org:
        resolved_org = resolve_organization(user, org)
        qs = qs.filter(geo_organization_cache__overlap=[resolved_org.id])
    if asics:
        accessible_org_ids = _resolve_accessible_asics_ids(user, asics)
        if accessible_org_ids:
            qs = qs.filter(geo_organization_cache__overlap=accessible_org_ids)
    if facility:
        resolved_facility = resolve_facility(qs, facility)
        qs = qs.filter(pk=resolved_facility.pk)
    return qs


def parse_iso_date(raw_value: str | None, param_name: str) -> date | None:
    """Parse an optional YYYY-MM-DD query parameter."""
    if not raw_value:
        return None
    token = raw_value.strip()
    if not token:
        return None
    try:
        return date.fromisoformat(token)
    except ValueError as exc:
        msg = f"Invalid date '{raw_value}'. Expected YYYY-MM-DD."
        raise ValidationError({param_name: msg}) from exc


def parse_date_range(
    raw_from: str | None,
    raw_to: str | None,
    *,
    default_days: int = DEFAULT_RANGE_DAYS,
) -> tuple[date, date]:
    """Parse and validate an inclusive [from, to] date range bounded to MAX_RANGE_DAYS."""
    to_date = parse_iso_date(raw_to, "to") or timezone.localdate()
    parsed_from = parse_iso_date(raw_from, "from")
    if parsed_from is None:
        try:
            from_date = to_date - timedelta(days=default_days - 1)
        except OverflowError as exc:
            msg = "'to' date is out of supported range."
            raise ValidationError({"to": msg}) from exc
    else:
        from_date = parsed_from

    if from_date > to_date:
        msg = "'from' date must be on or before 'to' date."
        raise ValidationError({"from": msg})
    if (to_date - from_date).days > MAX_RANGE_DAYS:
        msg = f"Date range cannot exceed {MAX_RANGE_DAYS} days."
        raise ValidationError({"from": msg})
    return from_date, to_date


def parse_metric_key(raw_key: str | None) -> str:
    """Validate a single required metric key against METRIC_COMPUTERS."""
    token = (raw_key or "").strip()
    if not token:
        msg = "Metric 'key' query parameter is required."
        raise ValidationError({"key": msg})
    if token not in METRIC_COMPUTERS:
        valid = ", ".join(sorted(METRIC_COMPUTERS.keys()))
        msg = f"Unknown metric key '{token}'. Valid keys: {valid}"
        raise ValidationError({"key": msg})
    return token


def parse_metric_keys(raw_keys: str | None) -> list[str] | None:
    """Parse and validate an optional comma-separated list of metric keys."""
    if not raw_keys:
        return None
    requested = list(
        dict.fromkeys(part.strip() for part in raw_keys.split(",") if part.strip())
    )
    if not requested:
        return None
    unknown = [key for key in requested if key not in METRIC_COMPUTERS]
    if unknown:
        valid = ", ".join(sorted(METRIC_COMPUTERS.keys()))
        msg = f"Unknown metric key(s): {', '.join(unknown)}. Valid keys: {valid}"
        raise ValidationError({"keys": msg})
    return requested
