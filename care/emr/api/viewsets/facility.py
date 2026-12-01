from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.utils.decorators import method_decorator
from django_filters import CharFilter, FilterSet, NumberFilter
from django_filters import rest_framework as filters
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema
from pydantic import UUID4, BaseModel, Field
from rest_framework import filters as drf_filters
from rest_framework import serializers
from rest_framework.decorators import action, parser_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from care.emr.api.viewsets.base import EMRModelReadOnlyViewSet, EMRModelViewSet
from care.emr.models import Organization, SchedulableResource
from care.emr.models.facility_config import FacilityMonetoryConfig
from care.emr.models.inventory_item import InventoryItem
from care.emr.models.location import FacilityLocation
from care.emr.models.organization import FacilityOrganizationUser, OrganizationUser
from care.emr.resources.facility.spec import (
    FacilityCreateSpec,
    FacilityInvoiceExpressionSpec,
    FacilityMinimalReadSpec,
    FacilityMonetaryCodeSpec,
    FacilityPublicRetrieveSpec,
    FacilityReadSpec,
    FacilityRetrieveSpec,
)
from care.emr.resources.inventory.inventory_item.spec import InventoryItemRetrieveSpec
from care.emr.resources.user.spec import PublicUserReadSpec, UserRetrieveSpec, UserSpec
from care.emr.services.controlled_pharmacy import (
    export_controlled_ledger_csv,
    get_controlled_ledger_queryset,
    get_controlled_stock_summary,
    serialize_controlled_ledger_row,
)
from care.emr.services.inventory_write_off import write_off_inventory_item
from care.facility.models import Facility, FacilityWorkingHours
from care.security.authorization import AuthorizationController
from care.users.models import User
from care.utils.file_uploads.cover_image import delete_cover_image, upload_cover_image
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


class GeoOrganizationFilter(filters.UUIDFilter):
    def filter(self, qs, value):
        if value:
            organization = get_object_or_404(Organization, external_id=value)
            return qs.filter(geo_organization_cache__overlap=[organization.id])
        return qs


class FacilityFilters(filters.FilterSet):
    name = CharFilter(field_name="name", lookup_expr="icontains")
    facility_type = NumberFilter(field_name="facility_type")
    organization = GeoOrganizationFilter()
    phone_number = CharFilter(field_name="phone_number", lookup_expr="iexact")


class FacilityViewSet(EMRModelViewSet):
    database_model = Facility
    pydantic_model = FacilityCreateSpec
    pydantic_read_model = FacilityReadSpec
    pydantic_retrieve_model = FacilityRetrieveSpec
    filterset_class = FacilityFilters
    filter_backends = [DjangoFilterBackend]

    def get_queryset(self):
        qs = super().get_queryset().prefetch_related("specialties", "working_hours")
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

    def perform_update(self, instance):
        specialty_ids = getattr(instance, "_specialty_ids", None)
        with transaction.atomic():
            super().perform_update(instance)
            if specialty_ids is not None:
                instance.specialties.set(specialty_ids)
            self._sync_working_hours(instance, replace=True)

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


class AllFacilityViewSet(EMRModelReadOnlyViewSet):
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
