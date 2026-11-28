from django.db import IntegrityError, transaction
from django.db.models.functions import Lower, Trim
from django_filters import rest_framework as filters
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from care.emr.api.viewsets.base import (
    EMRBaseViewSet,
    EMRCreateMixin,
    EMRListMixin,
    EMRRetrieveMixin,
    EMRUpdateMixin,
)
from care.emr.resources.specialty.spec import (
    SpecialtyReadSpec,
    SpecialtyUpdateSpec,
    SpecialtyWriteSpec,
)
from care.facility.models import Specialty
from care.security.authorization.base import AuthorizationController
from care.utils.filters.multiselect import MultiSelectFilter


class SpecialtyFilters(filters.FilterSet):
    name = filters.CharFilter(field_name="name", lookup_expr="icontains")
    is_active = filters.BooleanFilter(field_name="is_active")
    ids = MultiSelectFilter(field_name="external_id")


def find_specialty_by_normalized_name(name):
    """
    Look up a specialty using the same key as the database constraint, so that
    differing casing and surrounding whitespace resolve to the stored row.
    """
    return (
        Specialty.objects.annotate(normalized_name=Lower(Trim("name")))
        .filter(normalized_name=name.strip().lower())
        .first()
    )


class SpecialtyViewSet(
    EMRCreateMixin, EMRListMixin, EMRRetrieveMixin, EMRUpdateMixin, EMRBaseViewSet
):
    database_model = Specialty
    pydantic_model = SpecialtyWriteSpec
    pydantic_update_model = SpecialtyUpdateSpec
    pydantic_read_model = SpecialtyReadSpec
    filterset_class = SpecialtyFilters
    filter_backends = [DjangoFilterBackend]

    def get_queryset(self):
        qs = super().get_queryset().order_by("sort_order", "name")
        if self.action == "list" and "is_active" not in self.request.query_params:
            qs = qs.filter(is_active=True)
        return qs

    def authorize_create(self, instance):
        if not (
            self.request.user.is_superuser
            or AuthorizationController.call("can_create_facility", self.request.user)
        ):
            raise PermissionDenied("You do not have permission to create Specialties")

    def authorize_update(self, request_obj, model_instance):
        # Renaming or retiring global reference data affects every tenant, so a
        # facility scoped permission is not enough here.
        if not self.request.user.is_superuser:
            raise PermissionDenied("You do not have permission to update Specialties")

    def get_active_or_reactivated(self, existing):
        if not existing.is_active:
            existing.is_active = True
            existing.save(update_fields=["is_active", "modified_date"])
        return existing

    def create(self, request, *args, **kwargs):
        clean_data = self.clean_create_data(request.data)
        context = {"is_create": True, **self.get_serializer_create_context()}
        request_obj = self.pydantic_model.model_validate(clean_data, context=context)
        request_obj._context = context  # noqa: SLF001
        self.validate_data(request_obj, None)
        self.authorize_create(request_obj)

        # Creation is idempotent on the name: posting an existing specialty
        # (case and whitespace insensitive) returns the stored row instead of
        # failing on the uniqueness constraint. A retired match is reactivated
        # so callers never receive an id that facility validation rejects.
        existing = find_specialty_by_normalized_name(request_obj.name)
        if existing:
            existing = self.get_active_or_reactivated(existing)
            return Response(
                self.get_retrieve_pydantic_model().serialize(existing).to_json(),
                status=status.HTTP_200_OK,
            )

        try:
            with transaction.atomic():
                model_instance = request_obj.de_serialize()
                self.perform_create(model_instance)
        except IntegrityError:
            # A concurrent request created the same specialty first.
            existing = find_specialty_by_normalized_name(request_obj.name)
            if not existing:
                raise
            existing = self.get_active_or_reactivated(existing)
            return Response(
                self.get_retrieve_pydantic_model().serialize(existing).to_json(),
                status=status.HTTP_200_OK,
            )

        return Response(
            self.get_retrieve_pydantic_model().serialize(model_instance).to_json(),
            status=status.HTTP_201_CREATED,
        )
