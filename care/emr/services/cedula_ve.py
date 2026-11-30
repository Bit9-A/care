import datetime
import logging
import re
from dataclasses import dataclass
from http import HTTPStatus
from typing import Protocol

import requests
from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from care.emr.models.patient import PatientIdentifier, PatientIdentifierConfig
from care.security.authorization import AuthorizationController

logger = logging.getLogger(__name__)

_DIGITS_RE = re.compile(r"^[1-9][0-9]{4,8}$")
_SENTINEL_VALUES = {"", "NULL", "NONE", "N/A", "NA", "-"}
_CACHE_PREFIX = "ve:cedula:v1"
_CB_KEY = "ve:cedula:cb:failures"
_CB_OPEN_KEY = "ve:cedula:cb:open"
_CB_THRESHOLD = 5
_CB_WINDOW_SECONDS = 60
_NOT_FOUND_TTL_SECONDS = 600
_MIN_MASK_LENGTH = 6
_TRIVIAL_SEQUENCES = {
    "12345",
    "123456",
    "1234567",
    "12345678",
    "123456789",
    "98765",
    "987654",
    "9876543",
    "98765432",
    "987654321",
    "87654321",
}


def normalize_ve_cedula(
    raw_value: str, nacionalidad: str | None = None
) -> tuple[str, str, str]:
    """
    Normalizes a Venezuelan cédula into (canonical, nacionalidad, digits).

    Examples:
        "31.060.856", "V" -> ("V-31060856", "V", "31060856")
        "v-031060856"     -> ("V-31060856", "V", "31060856")
        "E-81234567"      -> ("E-81234567", "E", "81234567")
    """
    text = (raw_value or "").strip().upper()
    nat = (nacionalidad or "").strip().upper()

    if text and text[0].isalpha():
        if text[0] not in ("V", "E"):
            raise ValueError("Prefijo de nacionalidad inválido; use V o E")
        inferred_nat = text[0]
        if nat and nat != inferred_nat:
            raise ValueError("La nacionalidad no coincide con el prefijo de la cédula")
        nat = inferred_nat
        text = text[1:]
    elif not nat:
        nat = "V"

    if nat not in ("V", "E"):
        raise ValueError("Nacionalidad inválida; debe ser V o E")

    digits = re.sub(r"\D", "", text).lstrip("0")
    if not _DIGITS_RE.match(digits):
        raise ValueError(
            "Número de cédula inválido (debe contener entre 5 y 9 dígitos)"
        )

    return f"{nat}-{digits}", nat, digits


def validate_ve_cedula_realism(digits: str) -> None:
    """Rejects obvious fake sequences and repeated-digit cédulas for staff accounts."""
    if len(set(digits)) == 1 or digits in _TRIVIAL_SEQUENCES:
        raise ValueError("Número de cédula inválido o no realista")


def mask_cedula(canonical: str | None) -> str | None:
    if not canonical:
        return None
    if len(canonical) <= _MIN_MASK_LENGTH:
        return canonical[:2] + "***"
    return f"{canonical[:4]}***{canonical[-3:]}"


def _mask_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    if len(phone) <= _MIN_MASK_LENGTH:
        return "***"
    return f"{phone[:6]}***{phone[-4:]}"


def _clean_name_part(value: str | None) -> str:
    cleaned = " ".join((value or "").strip().upper().split())
    if cleaned in _SENTINEL_VALUES:
        return ""
    return cleaned


def _parse_dob(raw_dob: str | None) -> tuple[str | None, bool]:
    if not raw_dob:
        return None, True
    raw = str(raw_dob).strip()
    if raw in ("0000-00-00", ""):
        return None, True
    try:
        parsed = datetime.date.fromisoformat(raw)
    except ValueError:
        return None, True
    today = timezone.localdate()
    if parsed < datetime.date(1900, 1, 1) or parsed > today:
        return None, True
    return parsed.isoformat(), False


def _format_legacy_dotted(nat: str, digits: str) -> str:
    """Formats '31060856' -> 'V-31.060.856' for legacy local lookup."""
    rev = digits[::-1]
    grouped = ".".join(rev[i : i + 3] for i in range(0, len(rev), 3))[::-1]
    return f"{nat}-{grouped}"


@dataclass
class CedulaProviderResult:
    status: str  # "found" | "not_found" | "unavailable"
    nacionalidad: str = "V"
    cedula: str = ""
    primer_nombre: str = ""
    segundo_nombre: str = ""
    primer_apellido: str = ""
    segundo_apellido: str = ""
    rif: str | None = None
    fecha_nac: str | None = None
    warning: str | None = None


@dataclass
class PadronLookupResult:
    status: str  # "found" | "not_found" | "unavailable"
    source: str  # "cache" | "external_api" | "none"
    cached: bool
    canonical: str
    nacionalidad: str
    digits: str
    data: dict | None = None
    warning: str | None = None


class CedulaProviderPort(Protocol):
    def lookup(self, nacionalidad: str, digits: str) -> CedulaProviderResult: ...


class ApiCedulaComVeAdapter:
    """HTTP adapter for https://api.cedula.com.ve/api/v1."""

    def __init__(
        self,
        base_url: str | None = None,
        app_id: str | None = None,
        token: str | None = None,
        timeout_seconds: float | None = None,
    ):
        self.base_url = (base_url or settings.CEDULA_API_BASE_URL).strip()
        self.app_id = (
            app_id if app_id is not None else settings.CEDULA_API_APP_ID
        ).strip()
        self.token = (
            token if token is not None else settings.CEDULA_API_TOKEN
        ).strip()
        total_timeout = min(
            float(
                timeout_seconds
                if timeout_seconds is not None
                else settings.CEDULA_API_TIMEOUT_SECONDS
            ),
            2.5,
        )
        self.timeout = (1.0, max(0.5, total_timeout - 1.0))

    def lookup(self, nacionalidad: str, digits: str) -> CedulaProviderResult:
        masked = mask_cedula(f"{nacionalidad}-{digits}")
        result: CedulaProviderResult | None = None
        response = None
        try:
            response = requests.get(
                self.base_url,
                params={
                    "app_id": self.app_id,
                    "token": self.token,
                    "nacionalidad": nacionalidad,
                    "cedula": digits,
                },
                headers={"Accept": "application/json"},
                timeout=self.timeout,
                verify=True,
                allow_redirects=False,
            )
        except requests.Timeout:
            logger.warning("Cedula API timeout for %s", masked)
            result = CedulaProviderResult(
                status="unavailable", warning="external_timeout"
            )
        except requests.RequestException as exc:
            logger.warning(
                "Cedula API network error (%s) for %s",
                type(exc).__name__,
                masked,
            )
            result = CedulaProviderResult(status="unavailable", warning="external_error")

        if result is None and response is not None:
            result = self._parse_response(response, nacionalidad, digits, masked or "")
        return result or CedulaProviderResult(
            status="unavailable", warning="external_error"
        )

    @staticmethod
    def _parse_response(
        response, nacionalidad: str, digits: str, masked: str
    ) -> CedulaProviderResult:
        if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            logger.warning("Cedula API quota/rate limit (429) for %s", masked)
            return CedulaProviderResult(
                status="unavailable", warning="external_quota_exceeded"
            )
        if response.status_code != HTTPStatus.OK:
            logger.warning("Cedula API HTTP %s for %s", response.status_code, masked)
            return CedulaProviderResult(status="unavailable", warning="external_error")
        try:
            payload = response.json()
        except ValueError:
            logger.warning("Cedula API invalid JSON for %s", masked)
            return CedulaProviderResult(status="unavailable", warning="external_error")

        if payload.get("error") or not payload.get("data"):
            return CedulaProviderResult(status="not_found")

        data = payload["data"]
        if str(data.get("cedula", "")).lstrip("0") != digits:
            logger.warning("Cedula API mismatched cedula for %s", masked)
            return CedulaProviderResult(status="unavailable", warning="external_error")

        return CedulaProviderResult(
            status="found",
            nacionalidad=str(data.get("nacionalidad") or nacionalidad).upper(),
            cedula=digits,
            primer_nombre=_clean_name_part(data.get("primer_nombre")),
            segundo_nombre=_clean_name_part(data.get("segundo_nombre")),
            primer_apellido=_clean_name_part(data.get("primer_apellido")),
            segundo_apellido=_clean_name_part(data.get("segundo_apellido")),
            rif=str(data.get("rif")).strip().upper() if data.get("rif") else None,
            fecha_nac=data.get("fecha_nac"),
        )


class CedulaIdentityLookupService:
    """Shared domain-agnostic padrón lookup with Redis cache and circuit breaker."""

    def __init__(self, provider: CedulaProviderPort | None = None):
        self.provider = provider or ApiCedulaComVeAdapter()

    def lookup_padron(
        self, raw_cedula: str, nacionalidad: str | None = None
    ) -> PadronLookupResult:
        canonical, nat, digits = normalize_ve_cedula(raw_cedula, nacionalidad)
        cache_key = f"{_CACHE_PREFIX}:{nat}:{digits}"

        cached = self._read_padron_cache(cache_key, canonical, nat, digits)
        if cached is not None:
            return cached

        return self._fetch_padron_remote(cache_key, canonical, nat, digits)

    @staticmethod
    def _read_padron_cache(
        cache_key: str, canonical: str, nat: str, digits: str
    ) -> PadronLookupResult | None:
        cached_entry = cache.get(cache_key)
        if not isinstance(cached_entry, dict):
            return None
        status = cached_entry.get("status")
        if status in ("not_found", "found"):
            return PadronLookupResult(
                status=status,
                source="cache",
                cached=True,
                canonical=canonical,
                nacionalidad=nat,
                digits=digits,
                data=cached_entry.get("data") if status == "found" else None,
            )
        return None

    def _fetch_padron_remote(
        self, cache_key: str, canonical: str, nat: str, digits: str
    ) -> PadronLookupResult:

        if not settings.CEDULA_API_ENABLED or (
            not settings.CEDULA_API_APP_ID
            and isinstance(self.provider, ApiCedulaComVeAdapter)
        ):
            return PadronLookupResult(
                status="unavailable",
                source="none",
                cached=False,
                canonical=canonical,
                nacionalidad=nat,
                digits=digits,
                warning="external_disabled",
            )

        if cache.get(_CB_OPEN_KEY):
            return PadronLookupResult(
                status="unavailable",
                source="none",
                cached=False,
                canonical=canonical,
                nacionalidad=nat,
                digits=digits,
                warning="external_circuit_open",
            )

        result = self.provider.lookup(nat, digits)
        if result.status == "unavailable":
            failures = (cache.get(_CB_KEY) or 0) + 1
            cache.set(_CB_KEY, failures, timeout=_CB_WINDOW_SECONDS)
            if failures >= _CB_THRESHOLD:
                cache.set(_CB_OPEN_KEY, 1, timeout=_CB_WINDOW_SECONDS)
            return PadronLookupResult(
                status="unavailable",
                source="external_api",
                cached=False,
                canonical=canonical,
                nacionalidad=nat,
                digits=digits,
                warning=result.warning or "external_error",
            )

        cache.delete(_CB_KEY)
        cache.delete(_CB_OPEN_KEY)

        if result.status == "not_found":
            cache.set(
                cache_key, {"status": "not_found"}, timeout=_NOT_FOUND_TTL_SECONDS
            )
            return PadronLookupResult(
                status="not_found",
                source="external_api",
                cached=False,
                canonical=canonical,
                nacionalidad=nat,
                digits=digits,
            )

        data_dict = {
            "primer_nombre": result.primer_nombre,
            "segundo_nombre": result.segundo_nombre,
            "primer_apellido": result.primer_apellido,
            "segundo_apellido": result.segundo_apellido,
            "rif": result.rif,
            "fecha_nac": result.fecha_nac,
        }
        cache.set(
            cache_key,
            {"status": "found", "data": data_dict},
            timeout=settings.CEDULA_API_CACHE_TTL_SECONDS,
        )
        return PadronLookupResult(
            status="found",
            source="external_api",
            cached=False,
            canonical=canonical,
            nacionalidad=nat,
            digits=digits,
            data=data_dict,
        )

    @staticmethod
    def build_user_prefill(
        nat: str, digits: str, data: dict
    ) -> tuple[dict, list[str]]:
        p_nom = _clean_name_part(data.get("primer_nombre"))
        s_nom = _clean_name_part(data.get("segundo_nombre"))
        p_ape = _clean_name_part(data.get("primer_apellido"))
        s_ape = _clean_name_part(data.get("segundo_apellido"))

        first_name = " ".join(p for p in (p_nom, s_nom) if p).title()[:150]
        last_name = " ".join(p for p in (p_ape, s_ape) if p).title()[:150]
        dob_iso, dob_missing = _parse_dob(data.get("fecha_nac"))
        warnings = ["dob_unavailable"] if dob_missing else []

        return {
            "first_name": first_name,
            "last_name": last_name,
            "primer_nombre": p_nom,
            "segundo_nombre": s_nom,
            "primer_apellido": p_ape,
            "segundo_apellido": s_ape,
            "date_of_birth": dob_iso,
            "rif": data.get("rif") or f"{nat}{digits}0",
        }, warnings


class CedulaLookupService:
    """Local-first Venezuelan cédula lookup for Patients."""

    def __init__(self, provider: CedulaProviderPort | None = None):
        self.identity_service = CedulaIdentityLookupService(provider=provider)

    def _get_cedula_config(self) -> PatientIdentifierConfig | None:
        return (
            PatientIdentifierConfig.objects.filter(
                config__system=settings.CEDULA_IDENTIFIER_SYSTEM,
                facility__isnull=True,
                status="active",
            )
            .order_by("id")
            .first()
        )

    def _find_local_identifier(
        self, canonical: str, legacy_dotted: str
    ) -> PatientIdentifier | None:
        return (
            PatientIdentifier.objects.select_related("patient", "config")
            .filter(
                config__config__system=settings.CEDULA_IDENTIFIER_SYSTEM,
            )
            .filter(
                Q(value__iexact=canonical)
                | Q(value__iexact=legacy_dotted)
                | Q(value__exact=canonical.split("-", 1)[1])
            )
            .first()
        )

    def _build_prefill(self, nat: str, digits: str, data: dict) -> tuple[dict, list[str]]:
        p_nom = _clean_name_part(data.get("primer_nombre"))
        s_nom = _clean_name_part(data.get("segundo_nombre"))
        p_ape = _clean_name_part(data.get("primer_apellido"))
        s_ape = _clean_name_part(data.get("segundo_apellido"))

        full_name_upper = " ".join(
            part for part in (p_nom, s_nom, p_ape, s_ape) if part
        )
        full_name = full_name_upper.title()[: settings.PATIENT_NAME_MAX_LENGTH].strip()

        dob_iso, dob_missing = _parse_dob(data.get("fecha_nac"))
        warnings = ["dob_unavailable"] if dob_missing else []

        prefill = {
            "name": full_name,
            "primer_nombre": p_nom,
            "segundo_nombre": s_nom,
            "primer_apellido": p_ape,
            "segundo_apellido": s_ape,
            "date_of_birth": dob_iso,
            "rif": data.get("rif") or f"{nat}{digits}0",
            "gender": None,
            "phone_number": None,
            "address": None,
        }
        return prefill, warnings

    def lookup(self, user, raw_cedula: str, nacionalidad: str | None = None) -> dict:
        canonical, nat, digits = normalize_ve_cedula(raw_cedula, nacionalidad)
        legacy_dotted = _format_legacy_dotted(nat, digits)
        cedula_config = self._get_cedula_config()
        config_id = str(cedula_config.external_id) if cedula_config else None

        identifier_obj = self._find_local_identifier(canonical, legacy_dotted)
        if identifier_obj:
            patient = identifier_obj.patient
            can_open = bool(
                settings.PATIENT_GLOBAL_EDIT_ACCESS_ENABLED
                or AuthorizationController.call("can_view_patient_obj", user, patient)
            )
            return {
                "lookup_status": "found_local",
                "source": "local_db",
                "cached": False,
                "exists_locally": True,
                "fallback_required": False,
                "normalized_cedula": canonical,
                "nacionalidad": nat,
                "cedula_number": digits,
                "identifier": {
                    "config_id": str(identifier_obj.config.external_id),
                    "system": settings.CEDULA_IDENTIFIER_SYSTEM,
                    "value": canonical,
                },
                "existing_patient": {
                    "id": str(patient.external_id) if can_open else None,
                    "partial_id": str(patient.external_id)[:5],
                    "name": patient.name,
                    "gender": patient.gender,
                    "year_of_birth": patient.year_of_birth,
                    "is_deceased": bool(patient.deceased_datetime),
                    "phone_number_masked": _mask_phone(patient.phone_number),
                    "can_open_directly": can_open,
                },
                "prefill": None,
                "missing_required_fields": [],
                "warnings": [],
                "message": "El paciente ya se encuentra registrado en el sistema.",
            }

        padron = self.identity_service.lookup_padron(canonical, nat)
        missing_fields = [
            "date_of_birth",
            "gender",
            "phone_number",
            "address",
            "geo_organization",
        ]
        base_response = {
            "exists_locally": False,
            "normalized_cedula": canonical,
            "nacionalidad": nat,
            "cedula_number": digits,
            "identifier": {
                "config_id": config_id,
                "system": settings.CEDULA_IDENTIFIER_SYSTEM,
                "value": canonical,
            },
            "existing_patient": None,
            "missing_required_fields": missing_fields,
        }

        if padron.status == "found" and padron.data:
            prefill, warnings = self._build_prefill(nat, digits, padron.data)
            return {
                **base_response,
                "lookup_status": "found_external",
                "source": padron.source,
                "cached": padron.cached,
                "fallback_required": False,
                "prefill": prefill,
                "warnings": warnings,
                "message": "Datos encontrados. Complete los campos faltantes.",
            }

        if padron.status == "not_found":
            return {
                **base_response,
                "lookup_status": "not_found",
                "source": padron.source,
                "cached": padron.cached,
                "fallback_required": True,
                "prefill": None,
                "warnings": [],
                "message": "Cédula no encontrada en el padrón. Puede registrarla manualmente.",
            }

        return {
            **base_response,
            "lookup_status": "external_unavailable",
            "source": padron.source,
            "cached": padron.cached,
            "fallback_required": True,
            "prefill": None,
            "warnings": [padron.warning or "external_error"],
            "message": "No se pudo consultar el padrón externo. Puede registrar manualmente.",
        }


class UserCedulaLookupService:
    """Local-first Venezuelan cédula lookup for Doctors and Staff (User)."""

    def __init__(self, provider: CedulaProviderPort | None = None):
        self.identity_service = CedulaIdentityLookupService(provider=provider)

    def lookup(self, raw_cedula: str, nacionalidad: str | None = None) -> dict:
        from care.users.models import User

        canonical, nat, digits = normalize_ve_cedula(raw_cedula, nacionalidad)
        validate_ve_cedula_realism(digits)

        existing_user = (
            User.objects.get_entire_queryset()
            .filter(cedula__iexact=canonical)
            .first()
        )
        if existing_user:
            if existing_user.deleted:
                return {
                    "lookup_status": "found_deleted_local",
                    "source": "local_db",
                    "cached": False,
                    "exists_locally": True,
                    "can_create": False,
                    "normalized_cedula": canonical,
                    "nacionalidad": nat,
                    "cedula_number": digits,
                    "existing_user": None,
                    "prefill": None,
                    "warnings": [],
                    "message": "Ya existe una cuenta histórica dada de baja con esta cédula; contacte a un superadministrador para reactivarla.",
                }
            return {
                "lookup_status": "found_local",
                "source": "local_db",
                "cached": False,
                "exists_locally": True,
                "can_create": False,
                "normalized_cedula": canonical,
                "nacionalidad": nat,
                "cedula_number": digits,
                "existing_user": {
                    "id": str(existing_user.external_id),
                    "username": existing_user.username,
                    "first_name": existing_user.first_name,
                    "last_name": existing_user.last_name,
                    "user_type": existing_user.user_type,
                    "mpps_code": existing_user.mpps_code,
                    "doctor_medical_council_registration": existing_user.doctor_medical_council_registration,
                    "is_active": existing_user.is_active,
                },
                "prefill": None,
                "warnings": [],
                "message": "Ya existe un usuario registrado con esta cédula.",
            }

        padron = self.identity_service.lookup_padron(canonical, nat)
        base_response = {
            "exists_locally": False,
            "normalized_cedula": canonical,
            "nacionalidad": nat,
            "cedula_number": digits,
            "existing_user": None,
        }

        if padron.status == "found" and padron.data:
            prefill, warnings = self.identity_service.build_user_prefill(
                nat, digits, padron.data
            )
            return {
                **base_response,
                "lookup_status": "found_external",
                "source": padron.source,
                "cached": padron.cached,
                "can_create": True,
                "prefill": prefill,
                "warnings": warnings,
                "message": "Identidad verificada en el padrón nacional.",
            }

        if padron.status == "not_found":
            return {
                **base_response,
                "lookup_status": "not_found",
                "source": padron.source,
                "cached": padron.cached,
                "can_create": False,
                "prefill": None,
                "warnings": [],
                "message": "Cédula no registrada en el padrón nacional. No se permite registrar personal con cédula inexistente.",
            }

        allow_offline = not settings.USER_CEDULA_REQUIRE_PADRON_ONLINE
        return {
            **base_response,
            "lookup_status": "external_unavailable",
            "source": padron.source,
            "cached": padron.cached,
            "can_create": allow_offline,
            "prefill": None,
            "warnings": [padron.warning or "external_error"],
            "message": (
                "Servicio externo no disponible; registro manual habilitado."
                if allow_offline
                else "No se pudo verificar la cédula en el padrón nacional en este momento; intente nuevamente."
            ),
        }
