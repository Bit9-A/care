from django.db.models import Q, Value
from django.db.models.functions import Coalesce
from django_filters import rest_framework as filters
from pydantic import BaseModel, Field
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.filters import OrderingFilter
from rest_framework.response import Response

from care.emr.api.viewsets.base import EMRBaseViewSet, EMRListMixin, EMRRetrieveMixin
from care.emr.models.inventory_item import InventoryItem
from care.emr.models.location import FacilityLocation
from care.emr.resources.inventory.inventory_item.spec import (
    InventoryItemReadSpec,
    InventoryItemRetrieveSpec,
    InventoryItemStatusOptions,
    InventoryItemWriteSpec,
)
from care.emr.services.inventory_analytics import (
    build_rotation_context,
    compute_item_analytics,
    parse_rotation_window,
)
from care.security.authorization.base import AuthorizationController
from care.utils.filters.dummy_filter import DummyBooleanFilter, DummyCharFilter
from care.utils.shortcuts import get_object_or_404


class InventoryItemFilters(filters.FilterSet):
    product_knowledge = filters.UUIDFilter(
        field_name="product__product_knowledge__external_id"
    )
    product_expiration_date = filters.DateTimeFromToRangeFilter(
        field_name="product__expiration_date"
    )
    status = filters.CharFilter(lookup_expr="iexact")
    product_type = filters.CharFilter(
        field_name="product__product_knowledge__product_type",
        lookup_expr="iexact",
    )
    net_content_gt = filters.NumberFilter(field_name="net_content", lookup_expr="gt")
    low_stock = filters.BooleanFilter(method="filter_low_stock")
    include_children = DummyBooleanFilter()
    rotation = DummyCharFilter()
    rotation_window_days = DummyCharFilter()

    def filter_low_stock(self, queryset, name, value):
        if value is None:
            return queryset
        threshold = Coalesce("product__product_knowledge__min_stock", Value(10))
        if value:
            return queryset.filter(net_content__lt=threshold)
        return queryset.filter(net_content__gte=threshold)


class InventoryItemViewSet(EMRRetrieveMixin, EMRListMixin, EMRBaseViewSet):
    database_model = InventoryItem
    pydantic_model = InventoryItemWriteSpec
    pydantic_read_model = InventoryItemReadSpec
    pydantic_retrieve_model = InventoryItemRetrieveSpec
    filterset_class = InventoryItemFilters
    filter_backends = [filters.DjangoFilterBackend, OrderingFilter]
    ordering_fields = [
        "created_date",
        "modified_date",
        "net_content",
        "product__expiration_date",
    ]

    def get_location_obj(self):
        return get_object_or_404(
            FacilityLocation, external_id=self.kwargs["location_external_id"]
        )

    def authorize_location_read(self, location):
        if not AuthorizationController.call(
            "can_list_location_inventory_item", self.request.user, location
        ):
            raise PermissionDenied("You do not have permission to read inventory items")

    def authorize_location_write(self, location):
        if not AuthorizationController.call(
            "can_write_facility_supply_delivery", self.request.user, location
        ):
            raise PermissionDenied(
                "You do not have permission to update inventory items"
            )

    def authorize_retrieve(self, model_instance):
        location = self.get_location_obj()
        item_location = model_instance.location
        self.authorize_location_read(location)
        if location.id != item_location.id:
            raise ValidationError(
                "Inventory item does not belong to the specified location"
            )

    def get_queryset(self):
        queryset = super().get_queryset().select_related(
            "product__product_knowledge__category",
            "location",
        )
        location = self.get_location_obj()
        if self.action == "list":
            self.authorize_location_read(location)
            include_children = (
                self.request.GET.get("include_children", "false").lower() == "true"
            )
            if include_children:
                queryset = queryset.filter(
                    Q(location__parent_cache__overlap=[location.id])
                    | Q(location=location)
                )
            else:
                queryset = queryset.filter(location=location)
        return queryset

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        location = self.get_location_obj()
        include_children = (
            request.GET.get("include_children", "false").lower() == "true"
        )
        window_days = parse_rotation_window(request.GET.get("rotation_window_days"))
        rotation_filter = (request.GET.get("rotation") or "").strip().lower()

        if rotation_filter in {"high", "medium", "low", "no_data"}:
            all_items = list(queryset)
            pk_ids = list({it.product.product_knowledge_id for it in all_items})
            rot_ctx = build_rotation_context(
                location=location,
                product_knowledge_ids=pk_ids,
                window_days=window_days,
                include_children=include_children,
            )
            filtered = []
            for it in all_items:
                analytics = compute_item_analytics(
                    it, rot_ctx.get(it.product.product_knowledge_id)
                )
                if analytics["rotation_level"] == rotation_filter:
                    it._analytics = analytics  # noqa: SLF001
                    filtered.append(it)
            paginator = self.pagination_class()
            page = paginator.paginate_queryset(filtered, request)
            data = [
                self.get_read_pydantic_model().serialize(obj).to_json() for obj in page
            ]
            return paginator.get_paginated_response(data)

        paginator = self.pagination_class()
        page = paginator.paginate_queryset(queryset, request)
        if page is not None:
            pk_ids = list({it.product.product_knowledge_id for it in page})
            rot_ctx = build_rotation_context(
                location=location,
                product_knowledge_ids=pk_ids,
                window_days=window_days,
                include_children=include_children,
            )
            for it in page:
                it._analytics = compute_item_analytics(  # noqa: SLF001
                    it, rot_ctx.get(it.product.product_knowledge_id)
                )
            data = [
                self.get_read_pydantic_model().serialize(obj).to_json() for obj in page
            ]
            return paginator.get_paginated_response(data)
        data = [
            self.get_read_pydantic_model().serialize(obj).to_json() for obj in queryset
        ]
        return Response(data)

    @action(detail=True, methods=["POST"])
    def quarantine(self, request, *args, **kwargs):
        class QuarantineSpec(BaseModel):
            reason: str = Field(..., min_length=1, max_length=64)
            note: str | None = None

        location = self.get_location_obj()
        self.authorize_location_write(location)
        instance = self.get_object()
        if instance.location_id != location.id:
            raise ValidationError(
                "Inventory item does not belong to the specified location"
            )
        payload = QuarantineSpec(**request.data)
        instance.status = InventoryItemStatusOptions.quarantined.value
        instance.status_reason = payload.reason
        instance.status_note = payload.note
        instance.updated_by = request.user
        instance.save(
            update_fields=[
                "status",
                "status_reason",
                "status_note",
                "updated_by",
                "modified_date",
            ]
        )
        return Response(InventoryItemRetrieveSpec.serialize(instance).to_json())

    @action(detail=True, methods=["POST"])
    def release_quarantine(self, request, *args, **kwargs):
        location = self.get_location_obj()
        self.authorize_location_write(location)
        instance = self.get_object()
        if instance.location_id != location.id:
            raise ValidationError(
                "Inventory item does not belong to the specified location"
            )
        if instance.status != InventoryItemStatusOptions.quarantined.value:
            raise ValidationError("El lote no está en cuarentena.")
        instance.status = InventoryItemStatusOptions.active.value
        instance.status_reason = None
        if request.data.get("note") is not None:
            instance.status_note = request.data.get("note")
        instance.updated_by = request.user
        instance.save(
            update_fields=[
                "status",
                "status_reason",
                "status_note",
                "updated_by",
                "modified_date",
            ]
        )
        return Response(InventoryItemRetrieveSpec.serialize(instance).to_json())
