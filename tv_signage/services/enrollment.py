import hashlib
import secrets
import uuid
from datetime import timedelta

from django.contrib.auth.hashers import check_password, make_password
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from tv_signage.models import TvAuditLog, TvEnrollmentCode, TvPairingSession, TvScreen

ENROLL_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
ENROLL_CODE_LENGTH = 6
ENROLL_TTL_MINUTES = 15
ENROLL_MAX_ATTEMPTS = 5


def normalize_enrollment_code(raw_code: str) -> str:
    return (raw_code or "").strip().upper().replace("-", "").replace(" ", "")


def format_enrollment_code(raw_code: str) -> str:
    clean = normalize_enrollment_code(raw_code)
    if len(clean) == ENROLL_CODE_LENGTH:
        return f"{clean[:3]}-{clean[3:]}"
    return clean


def hash_enrollment_code(raw_code: str) -> str:
    normalized = normalize_enrollment_code(raw_code)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def create_enrollment_code(screen: TvScreen, created_by=None) -> tuple[str, TvEnrollmentCode]:
    """Genera un código de vinculación de 6 caracteres de un solo uso (15 min)."""
    raw_code = "".join(secrets.choice(ENROLL_ALPHABET) for _ in range(ENROLL_CODE_LENGTH))
    now = timezone.now()

    with transaction.atomic():
        # Invalida códigos previos sin usar para la misma pantalla
        TvEnrollmentCode.objects.filter(
            screen=screen, used_at__isnull=True
        ).update(expires_at=now)

        record = TvEnrollmentCode.objects.create(
            screen=screen,
            code_hash=hash_enrollment_code(raw_code),
            expires_at=now + timedelta(minutes=ENROLL_TTL_MINUTES),
            max_attempts=ENROLL_MAX_ATTEMPTS,
            created_by=created_by,
        )
        TvAuditLog.objects.create(
            facility=screen.facility,
            screen=screen,
            action="LINK_CODE_CREATED",
            actor=created_by,
            detail={"expires_at": record.expires_at.isoformat()},
        )

    return format_enrollment_code(raw_code), record


class EnrollmentError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _check_enroll_rate_limit(client_ip: str | None) -> None:
    if not client_ip:
        return
    key = f"tv_enroll_fail:{client_ip}"
    attempts = cache.get(key, 0)
    if attempts >= ENROLL_MAX_ATTEMPTS:
        raise EnrollmentError(
            "Demasiados intentos fallidos desde esta dirección. Espera 15 minutos.",
            status_code=429,
        )


def _record_enroll_failure(client_ip: str | None) -> None:
    if not client_ip:
        return
    key = f"tv_enroll_fail:{client_ip}"
    attempts = cache.get(key, 0) + 1
    cache.set(key, attempts, timeout=ENROLL_TTL_MINUTES * 60)


def _clear_enroll_failures(client_ip: str | None) -> None:
    if client_ip:
        cache.delete(f"tv_enroll_fail:{client_ip}")


def redeem_enrollment_code(raw_code: str, client_ip: str | None = None) -> dict:
    """Reclama un código de 6 caracteres y emite credencial de dispositivo (>=128 bits)."""
    _check_enroll_rate_limit(client_ip)

    normalized = normalize_enrollment_code(raw_code)
    if len(normalized) != ENROLL_CODE_LENGTH or any(
        ch not in ENROLL_ALPHABET for ch in normalized
    ):
        _record_enroll_failure(client_ip)
        raise EnrollmentError("Código de vinculación inválido.", status_code=400)

    code_hash = hash_enrollment_code(normalized)
    now = timezone.now()

    with transaction.atomic():
        record = (
            TvEnrollmentCode.objects.select_for_update()
            .select_related("screen", "screen__facility")
            .filter(code_hash=code_hash)
            .order_by("-created_at")
            .first()
        )
        if record is None:
            _record_enroll_failure(client_ip)
            raise EnrollmentError("Código de vinculación no encontrado.", status_code=404)

        if record.used_at is not None:
            _record_enroll_failure(client_ip)
            raise EnrollmentError("El código ha expirado.", status_code=400)

        if record.expires_at <= now:
            _record_enroll_failure(client_ip)
            raise EnrollmentError("El código ha expirado.", status_code=400)

        if record.attempts >= record.max_attempts:
            _record_enroll_failure(client_ip)
            raise EnrollmentError("Se superó el límite de intentos.", status_code=429)

        screen = record.screen
        if not screen.is_active:
            raise EnrollmentError("La pantalla está deshabilitada.", status_code=403)

        device_id = uuid.uuid4()
        raw_secret = secrets.token_urlsafe(32)  # 256 bits

        screen.device_id = device_id
        screen.secret_hash = make_password(raw_secret)
        screen.revoked_at = None
        screen.last_heartbeat_at = now
        screen.save(
            update_fields=[
                "device_id",
                "secret_hash",
                "revoked_at",
                "last_heartbeat_at",
                "updated_at",
            ]
        )

        record.used_at = now
        record.attempts += 1
        record.save(update_fields=["used_at", "attempts"])

        TvAuditLog.objects.create(
            facility=screen.facility,
            screen=screen,
            action="SCREEN_ENROLLED",
            detail={"device_id": str(device_id)},
        )

    _clear_enroll_failures(client_ip)
    return {
        "device_id": str(device_id),
        "secret": raw_secret,
        "screen": {
            "code": screen.code,
            "name": screen.name,
            "facility_id": str(screen.facility_id),
            "facility_name": screen.facility.name,
            "has_pin": bool(screen.pin_hash),
        },
    }


def verify_device_credentials(device_id: str, raw_secret: str) -> TvScreen | None:
    try:
        parsed_id = uuid.UUID(device_id)
    except (ValueError, TypeError):
        return None

    screen = (
        TvScreen.objects.select_related("facility")
        .filter(
            device_id=parsed_id,
            is_active=True,
            revoked_at__isnull=True,
        )
        .first()
    )
    if screen is None or not screen.secret_hash:
        return None

    if not check_password(raw_secret, screen.secret_hash):
        return None

    return screen


def verify_screen_pin(screen: TvScreen, raw_pin: str | None) -> bool:
    if not screen.pin_hash:
        return True
    if not raw_pin:
        return False
    return check_password(raw_pin.strip(), screen.pin_hash)


def logout_screen_device(screen: TvScreen) -> None:
    now = timezone.now()
    screen.revoked_at = now
    screen.secret_hash = ""
    screen.device_id = None
    screen.save(update_fields=["revoked_at", "secret_hash", "device_id", "updated_at"])

    TvAuditLog.objects.create(
        facility=screen.facility,
        screen=screen,
        action="SCREEN_LOGOUT",
        detail={"logged_out_at": now.isoformat()},
    )


def revoke_screen_device(screen: TvScreen, actor=None) -> None:
    now = timezone.now()
    screen.revoked_at = now
    screen.secret_hash = ""
    screen.device_id = None
    screen.save(update_fields=["revoked_at", "secret_hash", "device_id", "updated_at"])

    TvAuditLog.objects.create(
        facility=screen.facility,
        screen=screen,
        action="SCREEN_REVOKED",
        actor=actor,
        detail={"revoked_at": now.isoformat()},
    )


def create_qr_pairing_session() -> dict:
    """Crea una sesión QR temporal (10 min) para que una TV muestre su QR."""
    poll_secret = secrets.token_urlsafe(24)
    now = timezone.now()
    session = TvPairingSession.objects.create(
        poll_secret_hash=hash_enrollment_code(poll_secret),
        expires_at=now + timedelta(minutes=10),
    )
    return {
        "session_id": str(session.id),
        "qr_payload": f"sigmed-tv:{session.id}",
        "poll_secret": poll_secret,
        "expires_at": session.expires_at.isoformat(),
    }


def claim_qr_pairing_session(screen: TvScreen, session_id: str, actor=None) -> None:
    """Vincula una TvScreen a la sesión QR escaneada por el administrador."""
    now = timezone.now()
    with transaction.atomic():
        session = (
            TvPairingSession.objects.select_for_update()
            .filter(pk=session_id)
            .first()
        )
        if session is None:
            raise EnrollmentError("Sesión QR no encontrada.", status_code=404)
        if session.expires_at <= now:
            raise EnrollmentError("El código QR ha expirado.", status_code=400)
        if session.claimed_at is not None:
            raise EnrollmentError("Este QR ya fue vinculado.", status_code=400)
        if not screen.is_active:
            raise EnrollmentError("La pantalla está deshabilitada.", status_code=403)

        device_id = uuid.uuid4()
        raw_secret = secrets.token_urlsafe(32)

        screen.device_id = device_id
        screen.secret_hash = make_password(raw_secret)
        screen.revoked_at = None
        screen.last_heartbeat_at = now
        screen.save(
            update_fields=[
                "device_id",
                "secret_hash",
                "revoked_at",
                "last_heartbeat_at",
                "updated_at",
            ]
        )

        session.screen = screen
        session.claimed_at = now
        session.issued_credentials = {
            "device_id": str(device_id),
            "secret": raw_secret,
            "screen": {
                "code": screen.code,
                "name": screen.name,
                "facility_id": str(screen.facility.external_id),
                "facility_name": screen.facility.name,
                "has_pin": bool(screen.pin_hash),
            },
        }
        session.save(update_fields=["screen", "claimed_at", "issued_credentials"])

        TvAuditLog.objects.create(
            facility=screen.facility,
            screen=screen,
            action="SCREEN_ENROLLED_QR",
            actor=actor,
            detail={"device_id": str(device_id), "session_id": str(session.id)},
        )


def poll_qr_pairing_session(session_id: str, poll_secret: str) -> dict:
    """Consulta el estado de una sesión QR; entrega credenciales una sola vez."""
    if not poll_secret:
        raise EnrollmentError("Credencial de consulta requerida.", status_code=401)

    now = timezone.now()
    with transaction.atomic():
        session = (
            TvPairingSession.objects.select_for_update()
            .filter(pk=session_id)
            .first()
        )
        if session is None:
            raise EnrollmentError("Sesión QR no encontrada.", status_code=404)
        if session.poll_secret_hash != hash_enrollment_code(poll_secret):
            raise EnrollmentError("No autorizado.", status_code=401)
        if session.expires_at <= now and session.claimed_at is None:
            return {"status": "EXPIRED"}
        if session.claimed_at is not None and session.issued_credentials:
            creds = session.issued_credentials
            session.issued_credentials = None
            session.save(update_fields=["issued_credentials"])
            return {"status": "CLAIMED", "credentials": creds}
        return {"status": "PENDING"}
