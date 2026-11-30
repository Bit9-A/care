import re
from enum import Enum

from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from pydantic import UUID4, BaseModel, Field, field_validator, model_validator

from care.emr.models import Organization
from care.emr.models.organization import FacilityOrganizationUser, OrganizationUser
from care.emr.resources.base import EMRResource, cacheable, model_from_cache
from care.emr.resources.patient.spec import GenderChoices
from care.facility.models.facility import Facility
from care.security.models import RolePermission
from care.users.models import User
from care.utils.shortcuts import get_object_or_404


def is_valid_username(username):
    pattern = r"^[a-zA-Z0-9_-]{3,}$"
    return bool(re.fullmatch(pattern, username))


class UserTypeChoices(str, Enum):
    doctor = "doctor"
    nurse = "nurse"
    pharmacist = "pharmacist"
    staff = "staff"
    volunteer = "volunteer"
    administrator = "administrator"


class UserBaseSpec(EMRResource):
    __model__ = User
    __exclude__ = ["geo_organization"]

    id: UUID4 | None = None

    first_name: str
    last_name: str
    phone_number: str = Field(max_length=14)

    prefix: str | None = Field(None, max_length=10)
    suffix: str | None = Field(None, max_length=50)


class UserUpdateSpec(UserBaseSpec):
    gender: GenderChoices
    phone_number: str = Field(max_length=14)
    geo_organization: UUID4 | None = None
    user_type: UserTypeChoices | None = None
    cedula: str | None = Field(default=None, max_length=16)
    mpps_code: str | None = Field(default=None, max_length=50)
    doctor_medical_council_registration: str | None = Field(default=None, max_length=255)
    qualification: str | None = None

    @field_validator("cedula")
    @classmethod
    def validate_cedula_format(cls, cedula):
        if not cedula:
            return None
        from care.emr.services.cedula_ve import (
            normalize_ve_cedula,
            validate_ve_cedula_realism,
        )

        canonical, _, digits = normalize_ve_cedula(cedula)
        validate_ve_cedula_realism(digits)
        return canonical

    @field_validator("mpps_code")
    @classmethod
    def normalize_mpps_code(cls, mpps_code):
        if not mpps_code:
            return None
        cleaned = " ".join(mpps_code.strip().upper().split())
        if not re.fullmatch(r"^[A-Z0-9-]{3,30}$", cleaned):
            raise ValueError("Código MPPS inválido (use entre 3 y 30 caracteres alfanuméricos o guiones)")
        return cleaned

    def perform_extra_deserialization(self, is_update, obj):
        if self.geo_organization is not None:
            obj.geo_organization = get_object_or_404(
                Organization, external_id=self.geo_organization, org_type="govt"
            )
        if self.user_type is not None:
            obj.user_type = self.user_type.value


class UserRoleOrgCreateSpec(BaseModel):
    organization: UUID4
    role: UUID4


class UserCreateSpec(UserUpdateSpec):
    password: str | None = None
    username: str
    email: str
    is_service_account: bool = False
    role_orgs: list[UserRoleOrgCreateSpec]

    @field_validator("username")
    @classmethod
    def validate_username(cls, username):
        if not is_valid_username(username):
            raise ValueError(
                "Username can only contain alpha numeric values, dashes ( - ) and underscores ( _ )"
            )
        if User.check_username_exists(username):
            raise ValueError("Username already exists")
        return username

    @field_validator("phone_number")
    @classmethod
    def validate_phone_number(cls, phone_number):
        if User.objects.filter(phone_number=phone_number).exists():
            raise ValueError("Phone Number already exists")
        return phone_number

    @field_validator("email")
    @classmethod
    def validate_user_email(cls, email):
        if User.objects.filter(email=email).exists():
            raise ValueError("Email already exists")
        try:
            validate_email(email)
        except ValidationError as e:
            raise ValueError("Invalid Email") from e
        return email

    @field_validator("password")
    @classmethod
    def validate_password(cls, password):
        if password is None:
            return None
        try:
            validate_password(password)
        except Exception as e:
            raise ValueError("Password is too weak") from e
        return password

    def _validate_doctor_credentials(self):
        if self.user_type != UserTypeChoices.doctor:
            return
        if not self.cedula:
            raise ValueError("La cédula de identidad es obligatoria para médicos")
        if not self.mpps_code:
            raise ValueError("El registro MPPS es obligatorio para médicos")
        if not (self.doctor_medical_council_registration or "").strip():
            raise ValueError("El N° de Colegio de Médicos es obligatorio para médicos")

    @model_validator(mode="after")
    def validate_venezuela_identity_and_credentials(self):
        if self.is_service_account:
            self.cedula = None
            self.mpps_code = None
            return self

        if settings.USER_CEDULA_REQUIRED and not self.cedula:
            raise ValueError("La cédula de identidad es obligatoria para crear usuarios")

        if self.cedula:
            if User.objects.get_entire_queryset().filter(cedula__iexact=self.cedula).exists():
                raise ValueError("Ya existe un usuario registrado con esta cédula")

            if settings.CEDULA_API_ENABLED:
                from care.emr.services.cedula_ve import UserCedulaLookupService

                lookup = UserCedulaLookupService().lookup(self.cedula)
                if lookup["lookup_status"] == "not_found" or (
                    lookup["lookup_status"] == "external_unavailable"
                    and settings.USER_CEDULA_REQUIRE_PADRON_ONLINE
                ):
                    raise ValueError(lookup["message"])
                if lookup["lookup_status"] == "found_external" and lookup.get("prefill"):
                    self._padron_verified = True
                    self.first_name = lookup["prefill"]["first_name"] or self.first_name
                    self.last_name = lookup["prefill"]["last_name"] or self.last_name

        if self.mpps_code and User.objects.filter(mpps_code__iexact=self.mpps_code).exists():
            raise ValueError("Ya existe un usuario registrado con este código MPPS")

        self._validate_doctor_credentials()
        return self

    def perform_extra_deserialization(self, is_update, obj):
        super().perform_extra_deserialization(is_update, obj)
        obj._role_orgs = self.role_orgs  # noqa SLF001
        if getattr(self, "_padron_verified", False):
            obj.cedula_verified = True
            obj.cedula_verification_source = "padron_api"
        elif self.is_service_account:
            obj.cedula_verification_source = "exempt"
        elif self.cedula:
            obj.cedula_verification_source = "manual_admin"
        obj.set_password(self.password)


@cacheable(use_base_manager=True)
class UserSpec(UserBaseSpec):
    last_login: str
    profile_picture_url: str
    gender: str
    username: str
    mfa_enabled: bool = False
    phone_number: str = Field(max_length=14)
    deleted: bool = False
    role_orgs: dict
    user_type: str | None = None
    cedula_masked: str | None = None
    mpps_code: str | None = None
    doctor_medical_council_registration: str | None = None
    qualification: str | None = None

    @classmethod
    def perform_extra_serialization(cls, mapping, obj: User):
        from care.emr.services.cedula_ve import mask_cedula

        mapping["id"] = str(obj.external_id)
        mapping["profile_picture_url"] = obj.read_profile_picture_url()
        mapping["mfa_enabled"] = obj.is_mfa_enabled()
        mapping["role_orgs"] = obj.get_cached_role_orgs()
        mapping["cedula_masked"] = mask_cedula(obj.cedula)


class UserRetrieveSpec(UserSpec):
    geo_organization: dict
    created_by: dict | None = None
    email: str
    flags: list[str] = []
    is_service_account: bool
    cedula: str | None = None
    cedula_verified: bool = False

    @classmethod
    def perform_extra_serialization(cls, mapping, obj: User):
        from care.emr.resources.organization.spec import OrganizationReadSpec

        super().perform_extra_serialization(mapping, obj)
        if obj.created_by_id:
            mapping["created_by"] = model_from_cache(UserSpec, id=obj.created_by_id)
        if obj.geo_organization:
            mapping["geo_organization"] = OrganizationReadSpec.serialize(
                obj.geo_organization
            ).to_json()
        mapping["flags"] = obj.get_all_flags()


class CurrentUserRetrieveSpec(UserRetrieveSpec):
    is_superuser: bool
    qualification: str | None
    doctor_experience_commenced_on: str | None
    doctor_medical_council_registration: str | None
    weekly_working_hours: str | None
    alt_phone_number: str | None
    date_of_birth: str | None
    verified: bool
    pf_endpoint: str | None
    pf_p256dh: str | None
    pf_auth: str | None
    organizations: list[dict]
    facilities: list[dict]
    permissions: list[str]
    preferences: dict

    @classmethod
    def perform_extra_serialization(cls, mapping, obj: User) -> None:
        from care.emr.resources.facility.spec import FacilityBareMinimumSpec
        from care.emr.resources.organization.spec import OrganizationReadSpec

        super().perform_extra_serialization(mapping, obj)

        if obj.is_superuser:
            organizations = Organization.objects.filter(parent__isnull=True)
        else:
            organizations = Organization.objects.filter(
                id__in=OrganizationUser.objects.filter(user=obj).values_list(
                    "organization_id", flat=True
                )
            )
        mapping["organizations"] = [
            OrganizationReadSpec.serialize(obj).to_json() for obj in organizations
        ]

        user_facilities = Facility.objects.filter(
            id__in=FacilityOrganizationUser.objects.filter(
                user=obj, organization__facility__deleted=False
            ).values_list("organization__facility_id", flat=True)
        )
        mapping["facilities"] = [
            FacilityBareMinimumSpec.serialize(obj).to_json() for obj in user_facilities
        ]

        mapping["permissions"] = list(
            RolePermission.objects.filter(
                role_id__in=OrganizationUser.objects.filter(user=obj).values_list(
                    "role_id", flat=True
                )
            )
            .select_related("permission")
            .values_list("permission__slug", flat=True)
        )


class PublicUserReadSpec(UserBaseSpec):
    last_login: str
    profile_picture_url: str
    gender: str
    username: str
    role_orgs: list[dict]

    @classmethod
    def perform_extra_serialization(cls, mapping, obj: User):
        mapping["id"] = str(obj.external_id)
        mapping["profile_picture_url"] = obj.read_profile_picture_url()
        mapping["role_orgs"] = obj.get_cached_role_orgs()


class ResetPasswordCheckRequest(BaseModel):
    token: str


class ResetPasswordConfirmRequest(BaseModel):
    token: str
    password: str


class ResetPasswordResponse(BaseModel):
    detail: str


class ResetPasswordRequestTokenRequest(BaseModel):
    username: str
