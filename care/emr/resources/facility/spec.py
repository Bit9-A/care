from datetime import time
from typing import Literal

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db.models.functions import Lower, Trim
from pydantic import (
    UUID4,
    BaseModel,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)
from pydantic_core.core_schema import ValidationInfo
from pydantic_extra_types.coordinate import Latitude, Longitude

from care.emr.extensions.base import ExtensionResource
from care.emr.extensions.validator import (
    ExtensionListRenderer,
    ExtensionRetrieveRenderer,
    ExtensionValidator,
)
from care.emr.models import Organization
from care.emr.models.facility_config import FacilityMonetoryConfig
from care.emr.models.patient import PatientIdentifierConfigCache
from care.emr.resources.base import EMRResource, cacheable, model_from_cache
from care.emr.resources.common.coding import Coding
from care.emr.resources.common.monetary_component import (
    DiscountConfiguration,
    MonetaryComponentDefinition,
)
from care.emr.resources.invoice.default_expression_evaluator import (
    evaluate_invoice_dummy_expression,
)
from care.emr.resources.organization.spec import OrganizationReadSpec
from care.emr.resources.permissions import FacilityPermissionsMixin
from care.emr.resources.responsible.spec import (
    ResponsibleReadSpec,
    ResponsibleWriteSpec,
)
from care.facility.models import (
    CLASSIFIED_FACILITY_TYPES,
    FACILITY_CLASSIFICATION_ID_BY_LABEL,
    REVERSE_FACILITY_CLASSIFICATIONS,
    REVERSE_FACILITY_TYPES,
    REVERSE_REVERSE_FACILITY_TYPES,
    Facility,
    Specialty,
)


@cacheable(use_base_manager=True)
class FacilityBareMinimumSpec(EMRResource):
    __model__ = Facility
    __exclude__ = ["geo_organization"]
    ___extension_resource_type__ = ExtensionResource.facility
    id: UUID4 | None = None
    name: str


class PageMargin(BaseModel):
    top: float = Field(ge=0)
    bottom: float = Field(ge=0)
    left: float = Field(ge=0)
    right: float = Field(ge=0)


class PageConfig(BaseModel):
    size: Literal["A4", "A5", "Letter", "Legal"] | None = None
    orientation: Literal["portrait", "landscape"] | None = None
    margin: PageMargin | None = None


class PrintSetupConfig(BaseModel):
    auto_print: bool | None = None


class LogoConfig(BaseModel):
    url: str
    width: float | None = None
    height: float | None = None
    alignment: Literal["left", "center", "right"]


class HeaderImageConfig(BaseModel):
    url: str
    height: float | None = None


class FooterImageConfig(BaseModel):
    url: str | None = None
    height: float | None = None


class BrandingConfig(BaseModel):
    logo: LogoConfig | None = None
    header_image: HeaderImageConfig | None = None
    footer_image: FooterImageConfig | None = None


class WatermarkConfig(BaseModel):
    enabled: bool | None = None
    text: str | None = None
    opacity: float | None = Field(None, ge=0, le=1)
    rotation: float | None = None


class PrintTemplate(BaseModel):
    slug: str
    page: PageConfig | None = None
    print_setup: PrintSetupConfig | None = None
    branding: BrandingConfig | None = None
    watermark: WatermarkConfig | None = None


WORKING_DAYS_COUNT = 7


def _format_time(value: time | None) -> str | None:
    # Minute precision ("08:00") is what the frontend time inputs round-trip,
    # and what the API contract documents.
    return value.strftime("%H:%M") if value is not None else None


def _serialize_working_hours(facility) -> list[dict]:
    # Built as plain dicts: the read path must not run the write-side validator,
    # so a single inconsistent row (writable through the admin, since the DB
    # check allows closed days with times) cannot 400 the facility or a whole
    # page of facilities. Order comes from FacilityWorkingHours.Meta.ordering.
    return [
        {
            "day_of_week": row.day_of_week,
            "is_closed": row.is_closed,
            "is_24_hours": row.is_24_hours,
            "open_time": _format_time(row.open_time),
            "close_time": _format_time(row.close_time),
            "open_time_2": _format_time(row.open_time_2),
            "close_time_2": _format_time(row.close_time_2),
        }
        for row in facility.working_hours.all()
    ]


class FacilityWorkingHoursSpec(BaseModel):
    day_of_week: int = Field(ge=0, le=6)
    is_closed: bool = False
    is_24_hours: bool = False
    open_time: time | None = None
    close_time: time | None = None
    # Optional second range of a split shift ("jornada partida").
    open_time_2: time | None = None
    close_time_2: time | None = None

    @model_validator(mode="after")
    def validate_schedule(self):
        if self.is_closed and self.is_24_hours:
            raise ValueError("A day cannot be both closed and open 24 hours")
        if self.is_closed or self.is_24_hours:
            if (
                self.open_time is not None
                or self.close_time is not None
                or self.open_time_2 is not None
                or self.close_time_2 is not None
            ):
                raise ValueError(
                    "Closed or 24 hour days cannot have opening and closing times"
                )
            return self
        if self.open_time is None or self.close_time is None:
            raise ValueError("Opening and closing times are required for open days")
        if self.open_time >= self.close_time:
            raise ValueError("Closing time must be after opening time")
        if (self.open_time_2 is None) != (self.close_time_2 is None):
            raise ValueError("Both times of the second range are required")
        if self.open_time_2 is not None:
            if self.open_time_2 >= self.close_time_2:
                raise ValueError(
                    "Second range closing time must be after its opening time"
                )
            if self.open_time_2 < self.close_time:
                raise ValueError(
                    "The second range cannot start before the first one ends"
                )
        return self

    @field_serializer("open_time", "close_time", "open_time_2", "close_time_2")
    def serialize_time(self, value: time | None) -> str | None:
        return _format_time(value)

    def to_row(self) -> dict:
        return {
            "day_of_week": self.day_of_week,
            "is_closed": self.is_closed,
            "is_24_hours": self.is_24_hours,
            "open_time": self.open_time,
            "close_time": self.close_time,
            "open_time_2": self.open_time_2,
            "close_time_2": self.close_time_2,
        }


class FacilityBaseSpec(FacilityBareMinimumSpec):
    description: str
    longitude: Longitude | None = None
    latitude: Latitude | None = None
    pincode: int
    address: str
    phone_number: str
    # Bounded to the DB column size so an oversized address is a 400 and never
    # a DataError on insert.
    email: str | None = Field(default=None, max_length=254)
    middleware_address: str | None = None
    facility_type: str
    classification: str | None = None
    is_public: bool

    @field_validator("email")
    @classmethod
    def validate_email_format(cls, v):
        # `email-validator` is not a dependency, so validate with Django's
        # helper instead of adding it. Blank means "not reported yet".
        if not v:
            return v
        try:
            validate_email(v)
        except DjangoValidationError as e:
            raise ValueError("Invalid email address") from e
        return v


DISCOUNT_CODE_COUNT_LIMIT = 100
DISCOUNT_MONETARY_COMPONENT_COUNT_LIMIT = 100


class FacilityInvoiceExpressionSpec(BaseModel):
    invoice_number_expression: str

    @field_validator("invoice_number_expression")
    @classmethod
    def validate_invoice_number_expression(cls, v):
        if v:
            try:
                evaluate_invoice_dummy_expression(v)
            except Exception as e:
                err = "Invalid Expression"
                raise ValueError(err) from e
        return v


class FacilityCreateSpec(ExtensionValidator, FacilityBaseSpec):
    __exclude__ = ["geo_organization", "responsible"]
    geo_organization: UUID4
    features: list[int]
    print_templates: list[PrintTemplate] = []
    specialties: list[UUID4] = []
    # None means "not provided" (leave rows untouched on update), [] means an
    # explicit clear.
    working_hours: list[FacilityWorkingHoursSpec] | None = None
    responsible: ResponsibleWriteSpec | None = None

    @field_validator("working_hours")
    @classmethod
    def validate_working_hours(cls, v):
        if not v:
            return v
        days = [entry.day_of_week for entry in v]
        if len(days) != WORKING_DAYS_COUNT:
            err = f"Working hours must include exactly {WORKING_DAYS_COUNT} days"
            raise ValueError(err)
        if len(set(days)) != len(days):
            raise ValueError("Working hours cannot repeat a day of the week")
        return v

    @field_validator("facility_type")
    @classmethod
    def validate_facility_type(cls, v):
        if v not in REVERSE_REVERSE_FACILITY_TYPES:
            valid = ", ".join(sorted(REVERSE_REVERSE_FACILITY_TYPES.keys()))
            err = f"Invalid facility type '{v}'. Valid options are: {valid}"
            raise ValueError(err)
        return v

    @field_validator("classification")
    @classmethod
    def validate_classification(cls, v):
        # Treat empty/blank strings as missing so the cross-field validator
        # decides between "required" (classified types) and silent clear.
        if not v or not v.strip():
            return None
        if v not in FACILITY_CLASSIFICATION_ID_BY_LABEL:
            valid = ", ".join(sorted(FACILITY_CLASSIFICATION_ID_BY_LABEL.keys()))
            err = f"Invalid facility classification '{v}'. Valid options are: {valid}"
            raise ValueError(err)
        return v

    @model_validator(mode="after")
    def enforce_classification_requirements(self):
        # NOTE: also mutates classification (silent clear) for non-classified
        # facility types, per product decision.
        facility_type_id = REVERSE_REVERSE_FACILITY_TYPES[self.facility_type]
        if facility_type_id in CLASSIFIED_FACILITY_TYPES:
            if not self.classification:
                raise ValueError(
                    "Facility classification is required for this facility type"
                )
        elif self.classification:
            # Classification does not apply to this facility type; drop it
            # instead of erroring so stale payloads from clients are tolerated.
            self.classification = None
        return self

    @field_validator("specialties")
    @classmethod
    def validate_specialties(cls, v, info: ValidationInfo):
        if not v:
            return v

        active_ids = set(
            Specialty.objects.filter(external_id__in=v, is_active=True).values_list(
                "external_id", flat=True
            )
        )
        if all(specialty_id in active_ids for specialty_id in v):
            return v

        # A facility may keep referencing a specialty that was retired after it
        # was linked, so that a GET -> PUT round-trip does not break.
        obj = (info.context or {}).get("object")
        linked_ids = set()
        if obj is not None and obj.pk:
            linked_ids = set(
                Specialty.objects.filter(
                    external_id__in=v, facilities__id=obj.pk
                ).values_list("external_id", flat=True)
            )

        if any(
            specialty_id not in active_ids and specialty_id not in linked_ids
            for specialty_id in v
        ):
            # Deliberately generic: do not reveal which ids exist before
            # authorization runs.
            raise ValueError("Some specialties are unknown or inactive")

        return v

    @field_validator("name")
    @classmethod
    def validate_name_uniqueness(cls, v, info: ValidationInfo):
        if not v:
            return v

        normalized_name = v.strip().lower()
        context = info.context or {}
        is_update = context.get("is_update", False)
        obj = context.get("object")

        qs = Facility.objects.annotate(normalized_name=Lower(Trim("name"))).filter(
            normalized_name=normalized_name
        )

        if is_update and obj:
            qs = qs.exclude(id=obj.id)

        if qs.exists():
            err = "A facility with this name already exists"
            raise ValueError(err)

        return v

    def perform_extra_deserialization(self, is_update, obj):
        obj.geo_organization = Organization.objects.filter(
            external_id=self.geo_organization, org_type="govt"
        ).first()
        obj.facility_type = REVERSE_REVERSE_FACILITY_TYPES[self.facility_type]
        obj.classification = (
            FACILITY_CLASSIFICATION_ID_BY_LABEL[self.classification]
            if self.classification
            else None
        )
        # Guarded on the field being present in the payload so a partial update
        # that does not mention specialties leaves the M2M untouched.
        if "specialties" in self.model_fields_set:
            obj._specialty_ids = list(  # noqa: SLF001
                Specialty.objects.filter(external_id__in=self.specialties).values_list(
                    "id", flat=True
                )
            )
        if "working_hours" in self.model_fields_set and self.working_hours is not None:
            obj._working_hours = [  # noqa: SLF001
                entry.to_row() for entry in self.working_hours
            ]
        if "responsible" in self.model_fields_set:
            obj._responsible_set = True  # noqa: SLF001
            obj._responsible_data = self.responsible  # noqa: SLF001


class FacilityReadSpec(ExtensionListRenderer, FacilityBaseSpec):
    features: list[int]
    cover_image_url: str
    read_cover_image_url: str
    geo_organization: dict = {}
    created_by: dict | None = None
    specialties: list[dict] = []
    working_hours: list[FacilityWorkingHoursSpec] = []

    @classmethod
    def perform_extra_serialization(cls, mapping, obj):
        from care.emr.resources.specialty.spec import SpecialtyReadSpec
        from care.emr.resources.user.spec import UserSpec

        super().perform_extra_serialization(mapping, obj)
        mapping["id"] = obj.external_id
        mapping["read_cover_image_url"] = obj.read_cover_image_url()
        mapping["facility_type"] = REVERSE_FACILITY_TYPES[obj.facility_type]
        mapping["classification"] = REVERSE_FACILITY_CLASSIFICATIONS.get(
            obj.classification
        )
        mapping["specialties"] = [
            SpecialtyReadSpec.serialize(specialty).to_json()
            for specialty in obj.specialties.all()
        ]
        mapping["working_hours"] = _serialize_working_hours(obj)
        if obj.geo_organization:
            mapping["geo_organization"] = OrganizationReadSpec.serialize(
                obj.geo_organization
            ).to_json()
        if obj.created_by_id:
            mapping["created_by"] = model_from_cache(UserSpec, id=obj.created_by_id)


class FacilityResponsibleReadSpec(FacilityReadSpec):
    responsible: ResponsibleReadSpec | None = None

    @classmethod
    def perform_extra_serialization(cls, mapping, obj):
        super().perform_extra_serialization(mapping, obj)
        active_assignments = getattr(obj, "_active_responsible_assignments", None)
        if active_assignments is not None:
            assignment = active_assignments[0] if active_assignments else None
        elif obj.pk:
            assignment = (
                obj.responsible_assignments.filter(is_active=True)
                .select_related("person")
                .first()
            )
        else:
            assignment = None
        mapping["responsible"] = (
            ResponsibleReadSpec.from_assignment(assignment)
            if assignment is not None
            else None
        )


class FacilityRetrieveSpec(
    ExtensionRetrieveRenderer, FacilityResponsibleReadSpec, FacilityPermissionsMixin
):
    flags: list[str] = []
    discount_codes: list[dict] = []
    discount_monetary_components: list[dict] = []
    discount_configuration: dict | None = None

    instance_discount_codes: list[dict] = []
    instance_discount_monetary_components: list[dict] = []
    instance_tax_codes: list[dict] = []
    instance_tax_monetary_components: list[dict] = []
    instance_informational_codes: list[dict] = []
    # Identifiers
    patient_instance_identifier_configs: list[dict] = []
    patient_facility_identifier_configs: list[dict] = []
    invoice_number_expression: str | None = None

    print_templates: list[dict] = []

    @classmethod
    def perform_extra_serialization(cls, mapping, obj):
        from care.emr.models.facility_config import FacilityMonetoryConfig

        super().perform_extra_serialization(mapping, obj)
        facility_monetory_config = FacilityMonetoryConfig.get_monetory_config(obj.id)

        mapping["invoice_number_expression"] = (
            facility_monetory_config.invoice_number_expression
        )
        mapping["discount_codes"] = facility_monetory_config.discount_codes
        mapping["discount_monetary_components"] = (
            facility_monetory_config.discount_monetary_components
        )
        mapping["discount_configuration"] = (
            facility_monetory_config.discount_configuration
        )

        mapping["flags"] = obj.get_facility_flags()
        mapping["instance_discount_codes"] = settings.DISCOUNT_CODES
        mapping["instance_discount_monetary_components"] = (
            settings.DISCOUNT_MONETARY_COMPONENT_DEFINITIONS
        )
        mapping["instance_tax_codes"] = settings.TAX_CODES
        mapping["instance_tax_monetary_components"] = (
            settings.TAX_MONETARY_COMPONENT_DEFINITIONS
        )
        mapping["patient_instance_identifier_configs"] = (
            PatientIdentifierConfigCache.get_instance_config()
        )
        mapping["patient_facility_identifier_configs"] = (
            PatientIdentifierConfigCache.get_facility_config(obj.id)
        )
        mapping["instance_informational_codes"] = settings.INFORMATIONAL_MONETARY_CODES


class FacilityMonetaryCodeSpec(EMRResource):
    __model__ = FacilityMonetoryConfig
    __exclude__ = []

    discount_codes: list[Coding]
    discount_monetary_components: list[MonetaryComponentDefinition]
    discount_configuration: DiscountConfiguration | None

    @model_validator(mode="after")
    def validate_count(self):
        if len(self.discount_codes) >= DISCOUNT_CODE_COUNT_LIMIT:
            raise ValueError("Discount codes cannot be more than 100.")
        if (
            len(self.discount_monetary_components)
            >= DISCOUNT_MONETARY_COMPONENT_COUNT_LIMIT
        ):
            raise ValueError("Discount monetary components cannot be more than 100.")
        return self

    @model_validator(mode="after")
    def validate_codes(self):
        # Duplicate codes are not allowed
        codes = [code.code for code in self.discount_codes]
        if len(codes) != len(set(codes)):
            raise ValueError("Duplicate codes are not allowed.")
        # Redefining system codes are not allowed
        system_codes = [[code.code, code.system] for code in settings.DISCOUNT_CODES]
        for code in self.discount_codes:
            if [code.code, code.system] in system_codes:
                raise ValueError("Redefining system codes are not allowed.")
        # All monetary components code must be defined
        facility_codes = [[code.code, code.system] for code in self.discount_codes]
        all_allowed_codes = system_codes + facility_codes
        for definition in self.discount_monetary_components:
            if (
                definition.code
                and [
                    definition.code.code,
                    definition.code.system,
                ]
                not in all_allowed_codes
            ):
                raise ValueError("All monetary components code must be defined.")
        return self


class FacilityMinimalReadSpec(FacilityBaseSpec):
    features: list[int]
    cover_image_url: str
    read_cover_image_url: str
    geo_organization: dict = {}

    @classmethod
    def perform_extra_serialization(cls, mapping, obj):
        mapping["id"] = obj.external_id
        mapping["read_cover_image_url"] = obj.read_cover_image_url()
        mapping["facility_type"] = REVERSE_FACILITY_TYPES[obj.facility_type]
        mapping["classification"] = REVERSE_FACILITY_CLASSIFICATIONS.get(
            obj.classification
        )
        if obj.geo_organization:
            mapping["geo_organization"] = OrganizationReadSpec.serialize(
                obj.geo_organization
            ).to_json()


class FacilityPublicRetrieveSpec(FacilityMinimalReadSpec):
    """Public detail payload.

    Kept out of ``FacilityMinimalReadSpec`` on purpose: the public list feeds
    from that spec and must not pay a working-hours query per facility.
    """

    working_hours: list[FacilityWorkingHoursSpec] = []

    @classmethod
    def perform_extra_serialization(cls, mapping, obj):
        super().perform_extra_serialization(mapping, obj)
        mapping["working_hours"] = _serialize_working_hours(obj)
