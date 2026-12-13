import json
import logging
import re
import secrets
import string
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import Throttled, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from care.facility.models import Facility
from care.emr.models.scheduling import (
    Schedule,
    Token,
    TokenBooking,
    TokenCategory,
    TokenQueue,
)
from care.emr.resources.scheduling.slot.spec import (
    BookingStatusChoices,
    CANCELLED_STATUS_CHOICES,
    COMPLETED_STATUS_CHOICES,
)
from care.emr.resources.scheduling.token.spec import TokenStatusOptions
from patient_auth.email_backend import send_patient_email
from care.utils.lock import Lock
from care.utils.models.validators import mobile_validator
from config.patient_otp_authentication import (
    JWTTokenPatientAuthentication,
    OTPAuthenticatedPermission,
)
from config.patient_otp_token import PatientToken

from .models import EmailOTP, PatientAccount

logger = logging.getLogger(__name__)

OTP_LENGTH = 6
OTP_EXPIRY_MINUTES = 10
OTP_MAX_SENDS = 5
OTP_MAX_FAILURES = 5
MIN_PASSWORD_LENGTH = 8
PIN_LENGTH = 4
PIN_MAX_FAILURES = 5
PIN_LOCKOUT_MINUTES = 15
CEDULA_RE = re.compile(r"^([VE])-?(\d{6,9})$")


def _normalize_email(raw: str) -> str:
    email = (raw or "").strip().lower()
    try:
        validate_email(email)
    except Exception as e:
        raise ValidationError({"email": "Correo electrónico inválido."}) from e
    return email


def _normalize_phone(raw: str) -> str:
    phone = (raw or "").strip()
    try:
        mobile_validator(phone)
    except Exception as e:
        raise ValidationError(
            {"phone_number": "Número de teléfono inválido (use formato +584141234567)."}
        ) from e
    return phone


def _normalize_cedula(raw: str) -> str:
    cleaned = re.sub(r"[\s.]", "", (raw or "").strip().upper())
    match = CEDULA_RE.match(cleaned)
    if not match:
        raise ValidationError(
            {"cedula": "Cédula inválida (use formato V-12345678 o E-12345678)."}
        )
    return f"{match.group(1)}-{match.group(2)}"


def _extract_appointment_uuid(raw_qr: str) -> str:
    text = (raw_qr or "").strip()
    if not text:
        raise ValidationError({"qr_data": "Código QR vacío."})

    candidate = text
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
            candidate = str(parsed.get("cita") or parsed.get("id") or "")
        except json.JSONDecodeError:
            candidate = text

    try:
        return str(uuid.UUID(candidate))
    except ValueError:
        match = re.search(
            r"[0-9a-f]{8}[-'/_ ][0-9a-f]{4}[-'/_ ][0-9a-f]{4}[-'/_ ][0-9a-f]{4}[-'/_ ][0-9a-f]{12}",
            text,
            re.IGNORECASE,
        )
        if match:
            normalized = re.sub(r"['/_ ]", "-", match.group(0)).lower()
            try:
                return str(uuid.UUID(normalized))
            except ValueError:
                pass
        raise ValidationError({"qr_data": "El QR no contiene una cita válida."})


def _failure_count(email: str) -> int:
    since = timezone.now() - timedelta(minutes=15)
    total = EmailOTP.objects.filter(
        email=email,
        modified_date__gte=since,
        failed_attempts__gt=0,
    ).aggregate(total=Sum("failed_attempts"))["total"]
    return total or 0


def _issue_token(phone_number: str) -> str:
    token = PatientToken()
    token["phone_number"] = phone_number
    return str(token)


class SendEmailOTPView(APIView):
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        email = _normalize_email(request.data.get("email", ""))
        account = PatientAccount.objects.filter(email=email).first()

        if not account:
            phone_raw = request.data.get("phone_number", "")
            if phone_raw:
                _normalize_phone(phone_raw)

        if _failure_count(email) >= OTP_MAX_FAILURES:
            raise Throttled(
                detail="Demasiados intentos fallidos. Intente de nuevo en 15 minutos."
            )

        recent_sends = EmailOTP.objects.filter(
            email=email,
            created_date__gte=timezone.now() - timedelta(minutes=10),
        ).count()
        if recent_sends >= OTP_MAX_SENDS:
            raise ValidationError(
                {"email": "Se superó el límite de envíos. Espere unos minutos."}
            )

        code = "".join(secrets.choice(string.digits) for _ in range(OTP_LENGTH))
        EmailOTP.objects.filter(email=email, is_used=False).update(is_used=True)
        EmailOTP.objects.create(email=email, code=code)

        send_patient_email(
            subject="Código de acceso - SIGMED Citas",
            message=(
                f"Su código de verificación para SIGMED Citas es: {code}\n\n"
                f"Válido por {OTP_EXPIRY_MINUTES} minutos. No comparta este código."
            ),
            recipient_list=[email],
            fail_silently=False,
        )

        if not settings.IS_PRODUCTION:
            logger.info("Email OTP for %s: %s", email, code)

        return Response(
            {
                "status": "sent",
                "has_password": bool(account and account.password_hash),
            }
        )


class VerifyEmailOTPView(APIView):
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        email = _normalize_email(request.data.get("email", ""))
        otp_code = str(request.data.get("otp", "")).strip()
        if len(otp_code) != OTP_LENGTH:
            raise ValidationError({"otp": "El código debe tener 6 dígitos."})

        if _failure_count(email) >= OTP_MAX_FAILURES:
            raise Throttled(
                detail="Demasiados intentos fallidos. Intente de nuevo en 15 minutos."
            )

        otp_obj = (
            EmailOTP.objects.filter(email=email, is_used=False)
            .order_by("-created_date")
            .first()
        )
        if not otp_obj:
            raise ValidationError({"otp": "No hay un código activo para este correo."})

        if timezone.now() - otp_obj.created_date > timedelta(minutes=OTP_EXPIRY_MINUTES):
            otp_obj.is_used = True
            otp_obj.save(update_fields=["is_used", "modified_date"])
            raise ValidationError({"otp": "El código ha expirado. Solicite uno nuevo."})

        if otp_obj.code != otp_code:
            otp_obj.failed_attempts += 1
            otp_obj.save(update_fields=["failed_attempts", "modified_date"])
            raise ValidationError({"otp": "Código incorrecto."})

        account = PatientAccount.objects.filter(email=email).first()
        if not account:
            phone_number = _normalize_phone(request.data.get("phone_number", ""))
            account = PatientAccount.objects.create(
                email=email,
                phone_number=phone_number,
                is_email_verified=True,
            )
        elif not account.is_email_verified:
            account.is_email_verified = True
            account.save(update_fields=["is_email_verified", "modified_date"])

        otp_obj.is_used = True
        otp_obj.save(update_fields=["is_used", "modified_date"])

        return Response(
            {
                "access": _issue_token(account.phone_number),
                "email": account.email,
                "phone_number": account.phone_number,
                "has_password": bool(account.password_hash),
            }
        )


class SetPasswordView(APIView):
    authentication_classes = [JWTTokenPatientAuthentication]
    permission_classes = [OTPAuthenticatedPermission]

    def post(self, request):
        password = str(request.data.get("password", ""))
        if len(password) < MIN_PASSWORD_LENGTH:
            raise ValidationError(
                {
                    "password": f"La contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres."
                }
            )

        account = PatientAccount.objects.filter(
            phone_number=request.user.phone_number,
            is_email_verified=True,
        ).first()
        if not account:
            raise ValidationError(
                {"detail": "Debe verificar su correo electrónico antes de crear una contraseña."}
            )

        account.password_hash = make_password(password)
        account.save(update_fields=["password_hash", "modified_date"])
        return Response({"status": "password_set"})


class AgendaFacilitiesView(APIView):
    """Public list of facilities that currently have an open appointment agenda."""

    authentication_classes = []
    permission_classes = []

    def get(self, request):
        today = timezone.localdate()
        facility_ids = (
            Schedule.objects.filter(
                is_public=True,
                valid_to__date__gte=today,
                availability__slot_type="appointment",
            )
            .values_list("resource__facility__external_id", flat=True)
            .distinct()
        )
        return Response({"results": [str(fid) for fid in facility_ids if fid]})


class FacilitySpecialtiesView(APIView):
    """Public specialties (grouped practitioners) with open agenda at a facility."""

    authentication_classes = []
    permission_classes = []

    @staticmethod
    def _label(name: str) -> str:
        cleaned = (name or "").strip()
        for prefix in ("Consulta de ", "Consulta ", "Consultas de "):
            if cleaned.lower().startswith(prefix.lower()):
                cleaned = cleaned[len(prefix):].strip()
                break
        lowered = cleaned.lower()
        if lowered in {"medica", "médica", "medicina", "medicina general"}:
            return "Medicina General"
        if not cleaned:
            return "Consulta médica"
        return cleaned[:1].upper() + cleaned[1:]

    def get(self, request, facility_external_id):
        facility = get_object_or_404(Facility, external_id=facility_external_id)
        today = timezone.localdate()
        schedules = (
            Schedule.objects.filter(
                resource__facility=facility,
                is_public=True,
                valid_to__date__gte=today,
                availability__slot_type="appointment",
            )
            .select_related("resource__user")
            .distinct()
        )

        grouped: dict[str, list[dict]] = {}
        seen: set[tuple[str, str]] = set()
        for schedule in schedules:
            user = schedule.resource.user if schedule.resource else None
            if not user:
                continue
            label = self._label(schedule.name)
            user_key = str(user.external_id)
            if (label, user_key) in seen:
                continue
            seen.add((label, user_key))
            full_name = " ".join(
                part
                for part in [user.prefix, user.first_name, user.last_name]
                if part
            ).strip()
            grouped.setdefault(label, []).append(
                {"id": user_key, "name": full_name or user.username}
            )

        return Response(
            {
                "results": [
                    {"name": label, "practitioners": docs}
                    for label, docs in sorted(grouped.items())
                ]
            }
        )


class RegisterAccountView(APIView):
    """Registro directo estilo banco: correo + teléfono + cédula + contraseña + PIN (4 dígitos)."""

    authentication_classes = []
    permission_classes = []

    def post(self, request):
        email = _normalize_email(request.data.get("email", ""))
        phone_number = _normalize_phone(request.data.get("phone_number", ""))
        cedula = _normalize_cedula(request.data.get("cedula", ""))
        password = str(request.data.get("password", ""))
        pin = str(request.data.get("pin", "")).strip()

        if len(password) < MIN_PASSWORD_LENGTH:
            raise ValidationError(
                {
                    "password": f"La contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres."
                }
            )
        if not re.fullmatch(rf"\d{{{PIN_LENGTH}}}", pin):
            raise ValidationError(
                {"pin": f"El PIN del tótem debe ser de exactamente {PIN_LENGTH} dígitos."}
            )

        if PatientAccount.objects.filter(email=email).exists():
            raise ValidationError(
                {"email": "Este correo ya está registrado. Inicie sesión con su contraseña."}
            )
        if PatientAccount.objects.filter(cedula=cedula).exists():
            raise ValidationError(
                {"cedula": "Esta cédula ya tiene una cuenta registrada. Inicie sesión."}
            )

        account = PatientAccount.objects.create(
            email=email,
            phone_number=phone_number,
            cedula=cedula,
            password_hash=make_password(password),
            pin_hash=make_password(pin),
            is_email_verified=False,
        )

        return Response(
            {
                "access": _issue_token(account.phone_number),
                "email": account.email,
                "phone_number": account.phone_number,
                "cedula": account.cedula,
                "has_password": True,
                "has_pin": True,
            },
            status=201,
        )


class PasswordLoginView(APIView):
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        raw_identifier = str(
            request.data.get("identifier")
            or request.data.get("email")
            or request.data.get("cedula")
            or ""
        ).strip()
        password = str(request.data.get("password", ""))
        if not raw_identifier:
            raise ValidationError({"identifier": "Ingrese su correo o cédula."})
        if not password:
            raise ValidationError({"password": "Ingrese su contraseña."})

        if "@" in raw_identifier:
            email = _normalize_email(raw_identifier)
            account = PatientAccount.objects.filter(email=email).first()
        else:
            cedula = _normalize_cedula(raw_identifier)
            account = PatientAccount.objects.filter(cedula=cedula).first()

        if not account or not account.password_hash:
            raise ValidationError(
                {"detail": "Usuario o contraseña incorrectos, o aún no configuró una contraseña."}
            )

        if not check_password(password, account.password_hash):
            raise ValidationError({"detail": "Usuario o contraseña incorrectos."})

        return Response(
            {
                "access": _issue_token(account.phone_number),
                "email": account.email,
                "phone_number": account.phone_number,
                "cedula": account.cedula,
                "has_password": True,
                "has_pin": bool(account.pin_hash),
            }
        )


class SetPinView(APIView):
    authentication_classes = [JWTTokenPatientAuthentication]
    permission_classes = [OTPAuthenticatedPermission]

    def post(self, request):
        cedula = _normalize_cedula(request.data.get("cedula", ""))
        pin = str(request.data.get("pin", "")).strip()
        if not re.fullmatch(rf"\d{{{PIN_LENGTH}}}", pin):
            raise ValidationError(
                {"pin": f"El PIN debe ser de exactamente {PIN_LENGTH} dígitos numéricos."}
            )

        if PatientAccount.objects.filter(cedula=cedula).exclude(
            phone_number=request.user.phone_number
        ).exists():
            raise ValidationError(
                {"cedula": "Esa cédula ya está vinculada a otra cuenta."}
            )

        account = PatientAccount.objects.filter(
            phone_number=request.user.phone_number
        ).first()
        if not account:
            raise ValidationError(
                {"detail": "Cuenta no encontrada para configurar PIN."}
            )

        account.cedula = cedula
        account.pin_hash = make_password(pin)
        account.pin_failed_attempts = 0
        account.pin_locked_until = None
        account.save(
            update_fields=[
                "cedula",
                "pin_hash",
                "pin_failed_attempts",
                "pin_locked_until",
                "modified_date",
            ]
        )
        return Response({"status": "pin_set", "cedula": cedula})


class KioskLoginView(APIView):
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        cedula = _normalize_cedula(request.data.get("cedula", ""))
        pin = str(request.data.get("pin", "")).strip()
        if not re.fullmatch(rf"\d{{{PIN_LENGTH}}}", pin):
            raise ValidationError({"pin": "Ingrese un PIN de 4 dígitos."})

        account = PatientAccount.objects.filter(cedula=cedula).first()
        if not account or not account.pin_hash:
            raise ValidationError(
                {"detail": "Cédula o PIN incorrectos, o aún no configuró su PIN."}
            )

        now = timezone.now()
        if account.pin_locked_until and account.pin_locked_until > now:
            raise Throttled(
                detail="Demasiados intentos fallidos. Intente de nuevo en 15 minutos."
            )

        if not check_password(pin, account.pin_hash):
            account.pin_failed_attempts += 1
            if account.pin_failed_attempts >= PIN_MAX_FAILURES:
                account.pin_locked_until = now + timedelta(minutes=PIN_LOCKOUT_MINUTES)
            account.save(
                update_fields=["pin_failed_attempts", "pin_locked_until", "modified_date"]
            )
            raise ValidationError({"detail": "Cédula o PIN incorrectos."})

        if account.pin_failed_attempts > 0 or account.pin_locked_until is not None:
            account.pin_failed_attempts = 0
            account.pin_locked_until = None
            account.save(
                update_fields=["pin_failed_attempts", "pin_locked_until", "modified_date"]
            )

        return Response(
            {
                "access": _issue_token(account.phone_number),
                "cedula": account.cedula,
                "phone_number": account.phone_number,
            }
        )


class KioskQRLoginView(APIView):
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        appointment_id = _extract_appointment_uuid(
            request.data.get("qr_data") or request.data.get("appointment_id") or ""
        )
        booking = (
            TokenBooking.objects.select_related("patient")
            .filter(external_id=appointment_id)
            .first()
        )
        if not booking or not booking.patient.phone_number:
            raise ValidationError(
                {"detail": "No encontramos una cita activa con ese código QR."}
            )

        return Response(
            {
                "access": _issue_token(booking.patient.phone_number),
                "appointment_id": str(booking.external_id),
                "patient_id": str(booking.patient.external_id),
            }
        )


class KioskConfirmView(APIView):
    authentication_classes = [JWTTokenPatientAuthentication]
    permission_classes = [OTPAuthenticatedPermission]

    def post(self, request):
        appointment_id = str(request.data.get("appointment_id") or "").strip()
        delivery = str(request.data.get("delivery") or "print").strip().lower()
        if delivery not in {"print", "digital"}:
            delivery = "print"

        try:
            parsed_id = str(uuid.UUID(appointment_id))
        except ValueError as e:
            raise ValidationError({"appointment_id": "Cita inválida."}) from e

        booking = (
            TokenBooking.objects.select_related(
                "patient",
                "token",
                "token__queue",
                "token__category",
                "token_slot",
                "token_slot__resource",
                "token_slot__resource__facility",
            )
            .filter(
                external_id=parsed_id,
                patient__phone_number=request.user.phone_number,
            )
            .first()
        )
        if not booking:
            raise ValidationError({"detail": "No encontramos esa cita."})

        if (
            booking.status in CANCELLED_STATUS_CHOICES
            or booking.status in COMPLETED_STATUS_CHOICES
        ):
            raise ValidationError(
                {"detail": "Esta cita fue cancelada o ya finalizó."}
            )

        appt_date = timezone.localdate(booking.token_slot.start_datetime)
        today_date = timezone.localdate()
        if appt_date > today_date:
            raise ValidationError(
                {
                    "detail": (
                        f"Esta cita es para el {appt_date.strftime('%d/%m/%Y')}. "
                        "Solo puede generar su turno el mismo día de la cita."
                    )
                }
            )
        if appt_date < today_date:
            raise ValidationError(
                {
                    "detail": (
                        f"Esta cita era para el {appt_date.strftime('%d/%m/%Y')} y ya venció."
                    )
                }
            )

        if booking.token:
            token = booking.token
        else:
            resource = booking.token_slot.resource
            facility = resource.facility
            token_date = timezone.make_naive(
                booking.token_slot.start_datetime + timedelta(seconds=1)
            ).date()
            filters = {
                "facility": facility,
                "resource": resource,
                "date": token_date,
            }
            queue_exists = TokenQueue.objects.filter(**filters).exists()
            queue = TokenQueue.objects.filter(system_generated=True, **filters).first()
            if not queue:
                queue = TokenQueue.objects.create(
                    system_generated=True,
                    name="System Generated",
                    is_primary=not queue_exists,
                    **filters,
                )

            from tv_signage.services.queue_flow import resolve_category_for_resource

            category = resolve_category_for_resource(
                facility, resource, default_shorthand="TUR"
            )

            with Lock(f"booking:token:{queue.id}"), transaction.atomic():
                number = Token.get_next_number(queue, category)
                token = Token.objects.create(
                    facility=facility,
                    queue=queue,
                    category=category,
                    number=number,
                    status=TokenStatusOptions.CREATED.value,
                    note="Confirmado en tótem",
                    booking=booking,
                    patient=booking.patient,
                )
                booking.token = token
                update_fields = ["token", "modified_date"]
                if booking.status == BookingStatusChoices.booked.value:
                    booking.status = BookingStatusChoices.checked_in.value
                    update_fields.append("status")
                booking.save(update_fields=update_fields)

        if booking.status == BookingStatusChoices.booked.value:
            booking.status = BookingStatusChoices.checked_in.value
            booking.save(update_fields=["status", "modified_date"])

        shorthand = token.category.shorthand if token.category else "TUR"
        token_code = f"{shorthand}-{token.number:03d}"

        email_sent = False
        if delivery == "digital":
            account = PatientAccount.objects.filter(
                phone_number=request.user.phone_number
            ).first()
            if account and account.email:
                facility_name = booking.token_slot.resource.facility.name
                email_sent = send_patient_email(
                    subject=f"Su turno {token_code} - {facility_name}",
                    message=(
                        f"Hola {booking.patient.name},\n\n"
                        f"Su asistencia ha sido confirmada.\n"
                        f"Establecimiento: {facility_name}\n"
                        f"Turno asignado: {token_code}\n\n"
                        f"Por favor esté atento al llamado en sala."
                    ),
                    recipient_list=[account.email],
                    fail_silently=True,
                )

        return Response(
            {
                "appointment_id": str(booking.external_id),
                "token_id": str(token.external_id),
                "queue_id": str(token.queue.external_id),
                "token_number": token.number,
                "token_code": token_code,
                "delivery": delivery,
                "email_sent": email_sent,
            }
        )


class ConfirmAttendanceView(APIView):
    authentication_classes = [JWTTokenPatientAuthentication]
    permission_classes = [OTPAuthenticatedPermission]

    def post(self, request):
        appointment_id = str(request.data.get("appointment_id") or "").strip()
        try:
            parsed_id = str(uuid.UUID(appointment_id))
        except ValueError as e:
            raise ValidationError({"appointment_id": "Cita inválida."}) from e

        booking = (
            TokenBooking.objects.filter(
                external_id=parsed_id,
                patient__phone_number=request.user.phone_number,
            )
            .first()
        )
        if not booking:
            raise ValidationError({"detail": "No encontramos esa cita."})

        if (
            booking.status in CANCELLED_STATUS_CHOICES
            or booking.status in COMPLETED_STATUS_CHOICES
        ):
            raise ValidationError(
                {"detail": "No se puede confirmar una cita cancelada o finalizada."}
            )

        if booking.status == BookingStatusChoices.booked.value:
            booking.status = BookingStatusChoices.checked_in.value
            booking.save(update_fields=["status", "modified_date"])

        return Response(
            {
                "appointment_id": str(booking.external_id),
                "status": booking.status,
                "confirmed_at": booking.modified_date.isoformat(),
            }
        )
