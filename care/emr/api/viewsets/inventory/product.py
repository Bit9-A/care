from django_filters import rest_framework as filters
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.filters import OrderingFilter

from care.emr.api.viewsets.base import (
    EMRBaseViewSet,
    EMRCreateMixin,
    EMRListMixin,
    EMRRetrieveMixin,
    EMRUpdateMixin,
    EMRUpsertMixin,
)
from care.emr.models.product import Product
from care.emr.resources.inventory.product.spec import (
    ProductReadSpec,
    ProductUpdateSpec,
    ProductWriteSpec,
)
from care.emr.resources.inventory.product_knowledge.spec import ProductTypeOptions
from care.facility.models.facility import Facility
from care.security.authorization.base import AuthorizationController
from care.utils.shortcuts import get_object_or_404


class ProductFilters(filters.FilterSet):
    status = filters.CharFilter(lookup_expr="iexact")
    facility = filters.UUIDFilter(field_name="facility__external_id")
    product_knowledge = filters.CharFilter(
        lookup_expr="iexact", field_name="product_knowledge__slug"
    )
    batch_number = filters.CharFilter(
        lookup_expr="iexact", field_name="batch__lot_number"
    )


class ProductViewSet(
    EMRCreateMixin,
    EMRRetrieveMixin,
    EMRUpdateMixin,
    EMRListMixin,
    EMRUpsertMixin,
    EMRBaseViewSet,
):
    database_model = Product
    pydantic_model = ProductWriteSpec
    pydantic_update_model = ProductUpdateSpec
    pydantic_read_model = ProductReadSpec
    filterset_class = ProductFilters
    filter_backends = [filters.DjangoFilterBackend, OrderingFilter]
    ordering_fields = ["created_date", "modified_date"]

    def get_facility_obj(self):
        return get_object_or_404(
            Facility, external_id=self.kwargs["facility_external_id"]
        )

    def validate_charge_item_definition(self, instance):
        if (
            instance.charge_item_definition
            and instance.charge_item_definition.facility != instance.facility
        ):
            raise ValidationError("Invalid Charge Item")

    def validate_medication_lot_and_expiry(self, instance):
        """Exige número de lote y fecha de vencimiento para medicamentos."""
        if (
            instance.product_knowledge
            and instance.product_knowledge.product_type
            == ProductTypeOptions.medication.value
        ):
            lot_number = (
                (instance.batch or {}).get("lot_number")
                if isinstance(instance.batch, dict)
                else None
            )
            if not lot_number or not str(lot_number).strip():
                raise ValidationError(
                    "El número de lote es obligatorio para medicamentos."
                )
            if instance.expiration_date is None:
                raise ValidationError(
                    "La fecha de vencimiento es obligatoria para medicamentos."
                )

    def perform_create(self, instance):
        instance.facility = self.get_facility_obj()
        self.validate_charge_item_definition(instance)
        self.validate_medication_lot_and_expiry(instance)
        if (
            instance.product_knowledge
            and instance.product_knowledge.facility
            and instance.product_knowledge.facility != instance.facility
        ):
            raise ValidationError("Invalid Product Knowledge")
        super().perform_create(instance)

    def perform_update(self, instance):
        self.validate_charge_item_definition(instance)
        self.validate_medication_lot_and_expiry(instance)
        return super().perform_update(instance)

    def authorize_create(self, instance):
        facility = self.get_facility_obj()
        if not AuthorizationController.call(
            "can_write_facility_product", self.request.user, facility
        ):
            raise PermissionDenied("Cannot write product")

    def authorize_update(self, request_obj, model_instance):
        return self.authorize_create(model_instance)

    def get_queryset(self):
        facility = self.get_facility_obj()
        queryset = super().get_queryset().filter(facility=facility)
        if self.action in ["list", "retrieve"] and not AuthorizationController.call(
            "can_list_facility_product", self.request.user, facility
        ):
            raise PermissionDenied("Cannot list products")
        return queryset

    def get_serializer_create_context(self):
        return {"facility": self.get_facility_obj()}
