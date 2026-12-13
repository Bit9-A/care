from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.http import Http404, HttpResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django_filters import CharFilter, Filter, FilterSet, NumberFilter
from django_filters import rest_framework as filters
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import OpenApiParameter, extend_schema
from pydantic import UUID4, BaseModel, Field
from rest_framework import filters as drf_filters
from rest_framework import serializers
from rest_framework.decorators import action, parser_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from care.emr.api.viewsets.base import EMRModelReadOnlyViewSet, EMRModelViewSet
from care.emr.models import Organization, SchedulableResource
from care.emr.models.facility_config import FacilityMonetoryConfig
from care.emr.models.inventory_item import InventoryItem
from care.emr.models.location import FacilityLocation
from care.emr.models.organization import FacilityOrganizationUser, OrganizationUser
from care.emr.models.responsible import ResponsibleAssignment
from care.emr.resources.facility.spec import (
    FacilityCreateSpec,
    FacilityInvoiceExpressionSpec,
    FacilityMinimalReadSpec,
    FacilityMonetaryCodeSpec,
    FacilityPublicRetrieveSpec,
    FacilityReadSpec,
    FacilityResponsibleReadSpec,
    FacilityRetrieveSpec,
)
from care.emr.resources.inventory.inventory_item.spec import InventoryItemRetrieveSpec
from care.emr.resources.responsible.spec import ResponsibleAssignmentHistorySpec
from care.emr.resources.user.spec import PublicUserReadSpec, UserRetrieveSpec, UserSpec
from care.emr.services.controlled_pharmacy import (
    export_controlled_ledger_csv,
    get_controlled_ledger_queryset,
    get_controlled_stock_summary,
    serialize_controlled_ledger_row,
)
from care.emr.services.inventory_quick_receive import quick_receive_inventory
from care.emr.services.inventory_write_off import write_off_inventory_item
from care.emr.services.responsible import (
    deactivate_facility_responsible,
    sync_facility_responsible,
)
from care.facility.models import (
    Facility,
    FacilityFeature,
    FacilityWorkingHours,
    Specialty,
)
from care.security.authorization import AuthorizationController
from care.users.models import User
from care.utils.file_uploads.cover_image import delete_cover_image, upload_cover_image
from care.utils.filters.array import ArrayContainsFilter
from care.utils.filters.multiselect import MultiSelectFilter
from care.utils.models.validators import (
    cover_image_validator,
    custom_image_extension_validator,
)
from care.utils.shortcuts import get_object_or_404


class FacilityImageUploadSerializer(serializers.ModelSerializer):
    cover_image = serializers.ImageField(
        required=True,
        write_only=True,
        validators=[custom_image_extension_validator, cover_image_validator],
    )
    read_cover_image_url = serializers.URLField(read_only=True)

    class Meta:
        model = Facility
        # Check DRYpermissions before updating
        fields = ("cover_image", "read_cover_image_url")

    def save(self, **kwargs):
        facility: Facility = self.instance
        image = self.validated_data["cover_image"]
        facility.cover_image_url = upload_cover_image(
            image,
            str(facility.external_id),
            "cover_images",
            facility.cover_image_url,
        )
        facility.save(update_fields=["cover_image_url"])
        return facility


# Upper bound on the number of ``asics`` tokens a single request may carry.
# ``AllFacilityViewSet`` is unauthenticated and the ``geo_organization_cache``
# array-containment scan has no GIN index, so the query cost grows with the
# number of tokens; the cap keeps one anonymous request bounded. It counts
# supplied tokens before dedup, so repeated ids cannot smuggle past it.
MAX_ASIC_TOKENS = 100


def filter_facilities_by_organizations(queryset, organization_external_ids):
    """Narrow ``queryset`` to facilities in any of the given organization subtrees.

    ``geo_organization_cache`` holds the full ancestor chain of each
    facility's organization, so a single ``overlap`` lookup against every
    resolved id is the union (OR) of the subtrees, with no duplicated rows.
    One read resolves all ids. Per-id contract matches
    ``filter_facilities_by_organization``: empty tokens are ignored, an
    unknown or malformed ``external_id`` is a 404 (never a silently wider
    scope), and more than ``MAX_ASIC_TOKENS`` tokens is a 400.
    """
    tokens = [value for value in organization_external_ids if value]
    if len(tokens) > MAX_ASIC_TOKENS:
        message = (
            f"Too many organization ids: {len(tokens)} supplied, at most "
            f"{MAX_ASIC_TOKENS} are allowed."
        )
        raise ValidationError(message)
    external_ids: set[UUID] = set()
    for value in tokens:
        if isinstance(value, UUID):
            external_ids.add(value)
            continue
        try:
            external_ids.add(UUID(str(value)))
        except ValueError:
            raise Http404("No Organization matches the given query.") from None
    if not external_ids:
        return queryset
    organization_ids = list(
        Organization.objects.filter(external_id__in=external_ids).values_list(
            "id", flat=True
        )
    )
    if len(organization_ids) != len(external_ids):
        raise Http404("No Organization matches the given query.")
    return queryset.filter(geo_organization_cache__overlap=organization_ids)


def filter_facilities_by_organization(queryset, organization_external_id):
    """Narrow ``queryset`` to facilities belonging to an organization subtree.

    Shared by ``GeoOrganizationFilter`` and the ``filter_options`` actions so
    both answer the same way: an empty value is a no-op, an unknown or
    malformed ``external_id`` is a 404 (never a silently wider scope), and a
    known one filters on ``geo_organization_cache`` overlap. Delegates to
    ``filter_facilities_by_organizations`` so the single- and multi-value
    paths cannot drift apart.
    """
    if not organization_external_id:
        return queryset
    return filter_facilities_by_organizations(queryset, [organization_external_id])


class GeoOrganizationFilter(filters.UUIDFilter):
    def filter(self, qs, value):
        return filter_facilities_by_organization(qs, value)


class GeoOrganizationsFilter(Filter):
    """Facilities in any of a comma-separated set of organization subtrees.

    A plain ``Filter`` and not ``UUIDFilter``: the incoming value is one
    comma-separated string, which a UUID form field would reject before
    ``filter`` runs. The ``asics`` scope follows the ``organization``
    contract, not the forgiving multi-select ones: unknown or malformed
    tokens are a 404 (never a silently wider scope), an empty value is a
    no-op, and more than ``MAX_ASIC_TOKENS`` tokens is a 400.

    Tokens are bare ``external_id`` UUIDs with no surrounding whitespace:
    ``" a"`` is a malformed token and therefore a 404. ``.strip()`` is
    deliberately absent — ``joinList`` on the frontend emits ``a,b`` and
    ``care.utils.filters.multiselect.MultiSelectFilter`` splits on ``,``
    without stripping either, so accepting padding here would be divergence
    for free.
    """

    def filter(self, qs, value):
        if not value:
            return qs
        return filter_facilities_by_organizations(qs, value.split(","))


class IntegerMultiSelectFilter(MultiSelectFilter):
    """``MultiSelectFilter`` for integer columns.

    ``__in`` casts tokens with ``int()`` while the query is built, so a stray
    token like ``?classification=abc`` would surface as a 500 on the public
    endpoint. Malformed input is ignored instead, mirroring the forgiving
    behaviour of ``ArrayContainsFilter``.
    """

    def filter(self, qs, value):
        if not value:
            return qs
        try:
            [int(token) for token in value.split(",")]
        except ValueError:
            return qs
        return super().filter(qs, value)


class SpecialtyFilter(Filter):
    """OR filter over facility specialties, keyed by ``Specialty.external_id``.

    Uses a correlated ``EXISTS`` instead of a join so a facility matched by
    several specialties is not duplicated and pagination ``count`` stays exact
    without ``.distinct()``.
    """

    def filter(self, qs, value):
        if not value:
            return qs
        try:
            external_ids = [UUID(token) for token in value.split(",")]
        except ValueError:
            return qs
        return qs.filter(
            Exists(
                Specialty.objects.filter(
                    external_id__in=external_ids,
                    facilities=OuterRef("pk"),
                )
            )
        )


class HasSpecialtiesFilter(filters.BooleanFilter):
    """Facilities that have at least one active, non-deleted specialty.

    ``false`` (and an absent value) are no-ops, mirroring ``OpenNowFilter``.
    Uses a correlated ``EXISTS`` rather than a join so a facility with several
    specialties is not duplicated and pagination ``count`` stays exact without
    ``.distinct()``. The default ``Specialty`` manager already drops soft-deleted
    rows, so ``is_active`` is the only extra condition needed. An invalid value
    (not ``true``/``false``) fails the form, is cleaned to ``None``, and is
    ignored as if absent — a 200 no-op, matching ``OpenNowFilter``.
    """

    def filter(self, qs, value):
        if not value:
            return qs
        return qs.filter(
            Exists(
                Specialty.objects.filter(
                    facilities=OuterRef("pk"),
                    is_active=True,
                )
            )
        )


class OpenNowFilter(filters.BooleanFilter):
    """Facilities open at the server's local time.

    ``false`` (and an absent value) are no-ops. Facilities without any
    working-hours row are excluded, which is intended.
    """

    def filter(self, qs, value):
        if not value:
            return qs
        now = timezone.localtime()
        return qs.filter(
            Exists(
                FacilityWorkingHours.objects.filter(
                    facility=OuterRef("pk"),
                    day_of_week=now.weekday(),
                    is_closed=False,
                ).filter(
                    # The DB constraints forbid overnight ranges, so the naive
                    # ``open_time <= now < close_time`` comparison is enough.
                    Q(is_24_hours=True)
                    | Q(open_time__lte=now.time(), close_time__gt=now.time())
                    # Split shifts: the facility is also open inside its second
                    # range. NULL times make this lookup False, so rows without
                    # a second range are unaffected.
                    | Q(
                        open_time_2__lte=now.time(),
                        close_time_2__gt=now.time(),
                    )
                )
            )
        )


class OpenDaysFilter(Filter):
    """Facilities open at some point on any of the given ISO weekdays."""

    def filter(self, qs, value):
        if not value:
            return qs
        try:
            days = [int(token) for token in value.split(",")]
        except ValueError:
            return qs
        return qs.filter(
            Exists(
                FacilityWorkingHours.objects.filter(
                    facility=OuterRef("pk"),
                    day_of_week__in=days,
                    is_closed=False,
                )
            )
        )


class FacilityFilters(filters.FilterSet):
    name = CharFilter(field_name="name", lookup_expr="icontains")
    facility_type = NumberFilter(field_name="facility_type")
    classification = IntegerMultiSelectFilter(field_name="classification")
    features = ArrayContainsFilter(field_name="features")
    specialties = SpecialtyFilter()
    has_specialties = HasSpecialtiesFilter()
    organization = GeoOrganizationFilter()
    asics = GeoOrganizationsFilter()
    phone_number = CharFilter(field_name="phone_number", lookup_expr="iexact")
    open_now = OpenNowFilter()
    open_days = OpenDaysFilter()


class FacilityFilterOptionsSpecialtySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class FacilityFilterOptionsSerializer(serializers.Serializer):
    """Filter values that exist inside one facility scope."""

    facility_types = serializers.ListField(child=serializers.IntegerField())
    classifications = serializers.ListField(child=serializers.IntegerField())
    features = serializers.ListField(child=serializers.IntegerField())
    specialties = FacilityFilterOptionsSpecialtySerializer(many=True)


def build_facility_filter_options(queryset):
    """Collect the filter values that actually exist in ``queryset``.

    Shared by both facility viewsets so the payload shape stays identical.
    Only aggregations and existence checks are issued: no facility row is
    fetched and no query runs per facility.
    """
    # Default ordering (``-id``) would be dragged into the DISTINCT selects,
    # breaking the de-duplication, so it is dropped explicitly.
    base = queryset.order_by()

    facility_types = sorted(base.values_list("facility_type", flat=True).distinct())
    classifications = sorted(
        classification
        for classification in base.values_list("classification", flat=True).distinct()
        if classification is not None
    )
    # One existence check per known feature (6 today) instead of a join, which
    # keeps the result to the ids that actually occur in the scope.
    features = [
        feature.value
        for feature in FacilityFeature
        if base.filter(features__contains=[feature.value]).exists()
    ]
    specialties = [
        {"id": str(row["external_id"]), "name": row["name"]}
        for row in Specialty.objects.filter(facilities__in=base)
        .order_by("name")
        .values("external_id", "name")
        .distinct()
    ]
    return {
        "facility_types": facility_types,
        "classifications": classifications,
        "features": features,
        "specialties": specialties,
    }


class FacilityFilterOptionsMixin:
    # No class docstring on purpose: drf-spectacular uses it as the description
    # of *every* operation of the viewset, not just ``filter_options``.

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="organization",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Organization external_id to scope the options to.",
            ),
            OpenApiParameter(
                name="asics",
                type=str,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Comma-separated organization external_id UUIDs, with no "
                    "surrounding whitespace; keeps only facilities under any "
                    f"of those subtrees. At most {MAX_ASIC_TOKENS} tokens, "
                    "over which the request is a 400. An unknown or malformed "
                    "token is a 404; an empty value is a no-op."
                ),
            ),
        ],
        responses={200: FacilityFilterOptionsSerializer},
    )
    @action(methods=["GET"], detail=False)
    def filter_options(self, request, *args, **kwargs):
        """Filter values that exist in the current scope.

        The payload describes the whole scope, so only ``organization`` and
        ``asics`` are honoured: every other query param is ignored on purpose
        and the options are computed from ``get_queryset()`` (visibility rules
        included), never from ``filter_queryset()``. An unknown or malformed
        organization in either param is a 404, matching
        ``GeoOrganizationFilter`` and ``GeoOrganizationsFilter``, and more than
        ``MAX_ASIC_TOKENS`` ``asics`` tokens is a 400.
        """
        queryset = filter_facilities_by_organization(
            self.get_queryset(), request.query_params.get("organization")
        )
        queryset = filter_facilities_by_organizations(
            queryset, (request.query_params.get("asics") or "").split(",")
        )
        return Response(build_facility_filter_options(queryset))


class FacilityViewSet(FacilityFilterOptionsMixin, EMRModelViewSet):
    database_model = Facility
    pydantic_model = FacilityCreateSpec
    pydantic_read_model = FacilityResponsibleReadSpec
    pydantic_retrieve_model = FacilityRetrieveSpec
    filterset_class = FacilityFilters
    filter_backends = [DjangoFilterBackend]

    def get_read_pydantic_model(self):
        request = getattr(self, "request", None)
        if request is not None and getattr(request.user, "is_alternative_login", False):
            return FacilityReadSpec
        return super().get_read_pydantic_model()

    def get_retrieve_pydantic_model(self):
        request = getattr(self, "request", None)
        if request is not None and getattr(request.user, "is_alternative_login", False):
            return FacilityReadSpec
        return super().get_retrieve_pydantic_model()

    def get_queryset(self):
        qs = (
            super()
            .get_queryset()
            .prefetch_related(
                "specialties",
                "working_hours",
                Prefetch(
                    "responsible_assignments",
                    queryset=ResponsibleAssignment.objects.filter(
                        is_active=True
                    ).select_related("person"),
                    to_attr="_active_responsible_assignments",
                ),
            )
        )
        if self.request.user.is_superuser:
            return qs
        organization_ids = list(
            OrganizationUser.objects.filter(user=self.request.user).values_list(
                "organization_id", flat=True
            )
        )
        return qs.filter(
            Q(
                id__in=FacilityOrganizationUser.objects.filter(
                    user=self.request.user
                ).values_list("organization__facility_id")
            )
            | Q(geo_organization_cache__overlap=organization_ids)
        )

    def _sync_working_hours(self, instance, replace=False):
        """Write the validated working hours of the payload, if provided.

        ``_working_hours`` is stashed by ``FacilityCreateSpec`` only when the
        payload mentions the field, so ``None`` means "leave rows untouched".
        A provided list replaces every row; ``[]`` clears them.
        """
        working_hours = getattr(instance, "_working_hours", None)
        if working_hours is None:
            return
        if replace:
            instance.working_hours.all().delete()
        if working_hours:
            FacilityWorkingHours.objects.bulk_create(
                [
                    FacilityWorkingHours(facility=instance, **row)
                    for row in working_hours
                ]
            )
        # The response is serialized from this same instance, so drop the rows
        # that were prefetched before the sync.
        prefetched = getattr(instance, "_prefetched_objects_cache", None)
        if prefetched:
            prefetched.pop("working_hours", None)

    def perform_create(self, instance):
        specialty_ids = getattr(instance, "_specialty_ids", None)
        with transaction.atomic():
            super().perform_create(instance)
            if specialty_ids is not None:
                instance.specialties.set(specialty_ids)
            self._sync_working_hours(instance)
            if (
                getattr(instance, "_responsible_set", False)
                and instance._responsible_data is not None  # noqa: SLF001
            ):
                sync_facility_responsible(
                    facility=instance,
                    responsible_data=instance._responsible_data,  # noqa: SLF001
                    user=self.request.user,
                )
            else:
                instance._active_responsible_assignments = []  # noqa: SLF001

    def perform_update(self, instance):
        specialty_ids = getattr(instance, "_specialty_ids", None)
        with transaction.atomic():
            super().perform_update(instance)
            if specialty_ids is not None:
                instance.specialties.set(specialty_ids)
            self._sync_working_hours(instance, replace=True)
            if getattr(instance, "_responsible_set", False):
                sync_facility_responsible(
                    facility=instance,
                    responsible_data=instance._responsible_data,  # noqa: SLF001
                    user=self.request.user,
                )

    def perform_destroy(self, instance):
        with transaction.atomic():
            deactivate_facility_responsible(
                facility=instance,
                user=self.request.user,
            )
            super().perform_destroy(instance)

    def authorize_create(self, instance):
        if not AuthorizationController.call("can_create_facility", self.request.user):
            raise PermissionDenied("You do not have permission to create Facilities")

    def authorize_update(self, request_obj, model_instance):
        if not AuthorizationController.call(
            "can_update_facility_obj", self.request.user, model_instance
        ):
            raise PermissionDenied("You do not have permission to create Facilities")

    def authorize_destroy(self, instance):
        if not self.request.user.is_superuser:
            raise PermissionDenied("Only Super Admins can delete Facilities")

    @action(detail=True, methods=["GET"])
    def responsible_history(self, request, *args, **kwargs):
        if getattr(request.user, "is_alternative_login", False):
            raise PermissionDenied(
                "You do not have permission to view facility responsible history"
            )
        facility = self.get_object()
        if not request.user.is_superuser and not AuthorizationController.call(
            "can_update_facility_obj", request.user, facility
        ):
            raise PermissionDenied(
                "You do not have permission to view facility responsible history"
            )
        queryset = (
            ResponsibleAssignment.objects.filter(facility=facility)
            .select_related("person")
            .order_by("-is_active", "-started_at", "-id")
        )
        page = self.paginate_queryset(queryset)
        if page is not None:
            results = [
                ResponsibleAssignmentHistorySpec.from_assignment(assignment).model_dump(
                    mode="json"
                )
                for assignment in page
            ]
            return self.get_paginated_response(results)
        results = [
            ResponsibleAssignmentHistorySpec.from_assignment(assignment).model_dump(
                mode="json"
            )
            for assignment in queryset
        ]
        return Response({"results": results})

    @method_decorator(parser_classes([MultiPartParser]))
    @action(methods=["POST", "DELETE"], detail=True)
    def cover_image(self, request, external_id):
        facility = self.get_object()
        self.authorize_update({}, facility)

        if request.method == "POST":
            serializer = FacilityImageUploadSerializer(facility, data=request.data)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            return Response(serializer.data)
        if request.method == "DELETE":
            if not facility.cover_image_url:
                return Response({"detail": "No cover image to delete"}, status=404)
            delete_cover_image(facility.cover_image_url, "cover_images")
            facility.cover_image_url = None
            facility.save()
            return Response(status=204)
        return Response({"detail": "Method not allowed"}, status=405)

    @extend_schema(
        request=FacilityMonetaryCodeSpec,
    )
    @action(methods=["POST"], detail=True)
    def set_monetary_config(self, request, *args, **kwargs):
        instance = self.get_object()
        self.authorize_update({}, instance)
        facility_monetory_config = FacilityMonetoryConfig.get_monetory_config(
            instance.id
        )
        serializer_obj = FacilityMonetaryCodeSpec.model_validate(
            request.data,
            context={
                "is_update": True,
                "object": facility_monetory_config,
                **self.get_serializer_update_context(),
            },
        )
        model_instance = serializer_obj.de_serialize(obj=facility_monetory_config)
        model_instance.updated_by = request.user
        model_instance.save()
        instance = self.get_object()
        return Response(
            self.get_retrieve_pydantic_model().serialize(instance).to_json()
        )

    @extend_schema(
        request=FacilityInvoiceExpressionSpec,
    )
    @action(methods=["POST"], detail=True)
    def set_invoice_expression(self, request, *args, **kwargs):
        instance = self.get_object()
        self.authorize_update({}, instance)
        facility_monetory_config = FacilityMonetoryConfig.get_monetory_config(
            instance.id
        )
        request_params = FacilityInvoiceExpressionSpec(**request.data)
        facility_monetory_config.invoice_number_expression = (
            request_params.invoice_number_expression
        )
        facility_monetory_config.updated_by = request.user
        facility_monetory_config.save()
        instance = self.get_object()
        return Response(
            self.get_retrieve_pydantic_model().serialize(instance).to_json()
        )

    @action(methods=["POST"], detail=True, url_path="inventory/write_off")
    def inventory_write_off(self, request, *args, **kwargs):
        class WriteOffSpec(BaseModel):
            inventory_item: UUID4
            quantity: Decimal = Field(..., ge=1)
            condition: str
            note: str | None = None

        facility = self.get_object()
        payload = WriteOffSpec(**request.data)
        item = get_object_or_404(
            InventoryItem.objects.select_related("location", "product"),
            external_id=payload.inventory_item,
            location__facility=facility,
        )
        if not AuthorizationController.call(
            "can_write_facility_supply_delivery", request.user, item.location
        ):
            raise PermissionDenied(
                "No tiene permiso para registrar bajas de inventario en esta ubicación."
            )
        order, delivery, updated_item = write_off_inventory_item(
            user=request.user,
            inventory_item=item,
            quantity=payload.quantity,
            condition=payload.condition,
            note=payload.note,
        )
        return Response(
            {
                "delivery_order_id": str(order.external_id),
                "supply_delivery_id": str(delivery.external_id),
                "inventory_item": InventoryItemRetrieveSpec.serialize(
                    updated_item
                ).to_json(),
            }
        )

    @action(methods=["POST"], detail=True, url_path="inventory/quick_receive")
    def inventory_quick_receive(self, request, *args, **kwargs):
        class QuickReceiveItemSpec(BaseModel):
            product_knowledge: UUID4
            quantity: int | None = Field(None, ge=1, le=2147483647)
            pack_quantity: int | None = Field(None, ge=1, le=2147483647)
            pack_size: int | None = Field(None, ge=1, le=2147483647)
            lot_number: str | None = None
            expiration_date: date | datetime | None = None
            purchase_price: Decimal | None = Field(
                None, ge=0, max_digits=20, decimal_places=6
            )

        class QuickReceiveSpec(BaseModel):
            location: UUID4
            order_name: str | None = None
            supplier_name: str | None = None
            supplier: UUID4 | None = None
            note: str | None = None
            items: list[QuickReceiveItemSpec] = Field(..., min_length=1)

        facility = self.get_object()
        payload = QuickReceiveSpec(**request.data)

        location = get_object_or_404(
            FacilityLocation,
            external_id=payload.location,
            facility=facility,
        )
        if not AuthorizationController.call(
            "can_write_facility_external_supply_delivery", request.user, location
        ) or not AuthorizationController.call(
            "can_write_facility_product", request.user, facility
        ):
            raise PermissionDenied(
                "No tiene permiso para registrar ingresos de inventario en esta ubicación."
            )

        order, updated_items = quick_receive_inventory(
            user=request.user,
            facility=facility,
            location=location,
            items=[item.model_dump() for item in payload.items],
            order_name=payload.order_name,
            supplier_name=payload.supplier_name,
            supplier_id=payload.supplier,
            note=payload.note,
        )
        return Response(
            {
                "delivery_order_id": str(order.external_id),
                "items_count": len(updated_items),
                "inventory_items": [
                    InventoryItemRetrieveSpec.serialize(item).to_json()
                    for item in updated_items
                ],
            }
        )

    @action(methods=["GET"], detail=True, url_path="controlled_ledger")
    def controlled_ledger(self, request, *args, **kwargs):
        facility = self.get_object()
        location_id = request.GET.get("location")
        if location_id:
            loc = get_object_or_404(
                FacilityLocation, external_id=location_id, facility=facility
            )
            if not AuthorizationController.call(
                "can_list_location_medication_dispense", request.user, loc
            ):
                raise PermissionDenied(
                    "No tiene permiso para consultar el libro de psicotrópicos en esta ubicación."
                )
        elif not request.user.is_superuser:
            allowed = any(
                AuthorizationController.call(
                    "can_list_location_medication_dispense", request.user, loc
                )
                for loc in FacilityLocation.objects.filter(facility=facility)
            )
            if not allowed:
                raise PermissionDenied(
                    "No tiene permiso para consultar el libro de psicotrópicos."
                )

        records = get_controlled_ledger_queryset(
            facility=facility,
            location_external_id=location_id,
            product_knowledge_external_id=request.GET.get("product_knowledge"),
            date_from=request.GET.get("date_from"),
            date_to=request.GET.get("date_to"),
        )
        if request.GET.get("export") == "csv":
            csv_content = export_controlled_ledger_csv(records)
            response = HttpResponse(csv_content, content_type="text/csv; charset=utf-8")
            response["Content-Disposition"] = (
                'attachment; filename="libro_psicotropicos_mpps.csv"'
            )
            return response

        return Response(
            {
                "entries": [serialize_controlled_ledger_row(r) for r in records],
                "stock_summary": get_controlled_stock_summary(
                    facility=facility,
                    location_external_id=location_id,
                ),
            }
        )


class FacilitySchedulableUsersViewSet(EMRModelReadOnlyViewSet):
    database_model = User
    pydantic_read_model = PublicUserReadSpec
    authentication_classes = []
    permission_classes = []

    def get_queryset(self):
        return User.objects.filter(
            id__in=SchedulableResource.objects.filter(
                facility__external_id=self.kwargs["facility_external_id"]
            ).values("user_id")
        )


class FacilityUserFilter(FilterSet):
    username = CharFilter(field_name="username", lookup_expr="icontains")


class FacilityUsersViewSet(EMRModelReadOnlyViewSet):
    database_model = User
    pydantic_read_model = UserSpec
    pydantic_retrieve_model = UserRetrieveSpec
    filterset_class = FacilityUserFilter
    filter_backends = [DjangoFilterBackend, drf_filters.SearchFilter]
    search_fields = ["first_name", "last_name", "username"]

    def get_queryset(self):
        return User.objects.filter(
            id__in=FacilityOrganizationUser.objects.filter(
                organization__facility__external_id=self.kwargs["facility_external_id"]
            ).values("user_id")
        )


class AllFacilityViewSet(FacilityFilterOptionsMixin, EMRModelReadOnlyViewSet):
    permission_classes = ()
    authentication_classes = ()

    database_model = Facility
    pydantic_read_model = FacilityMinimalReadSpec
    pydantic_retrieve_model = FacilityPublicRetrieveSpec
    filterset_class = FacilityFilters
    filter_backends = (filters.DjangoFilterBackend, drf_filters.SearchFilter)
    lookup_field = "external_id"
    search_fields = ["name"]

    def get_queryset(self):
        queryset = Facility.objects.filter(is_public=True).select_related()
        if self.action == "retrieve":
            # Only the public detail embeds working hours; the list stays
            # minimal and must not pay 7 extra rows per facility.
            queryset = queryset.prefetch_related("working_hours")
        return queryset
