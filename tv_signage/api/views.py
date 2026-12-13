import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from django.conf import settings
from django.core.cache import cache
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from care.emr.models.location import FacilityLocation
from care.emr.models.organization import FacilityOrganizationUser
from care.emr.models.scheduling.schedule import SchedulableResource
from care.emr.models.scheduling.token import TokenQueue, TokenSubQueue
from care.facility.models.facility import Facility
from tv_signage.auth import DeviceAuthentication, DevicePrincipal
from tv_signage.models import (
    DisplaySpecialty,
    TvAuditLog,
    TvPlaylistVideo,
    TvScreen,
    TvVideoPlaylist,
    TvVideoPlaylistItem,
)
from tv_signage.services.enrollment import (
    EnrollmentError,
    claim_qr_pairing_session,
    create_enrollment_code,
    create_qr_pairing_session,
    logout_screen_device,
    poll_qr_pairing_session,
    redeem_enrollment_code,
    revoke_screen_device,
    verify_screen_pin,
)
from tv_signage.services.queue_flow import (
    _invalidate_facility_snapshot_cache,
    build_screen_snapshot,
    call_next_for_resource,
)
from tv_signage.services.video_converter import enqueue_webm_conversion

MVP_MAX_PANELS = 4


class IsDeviceAuthenticated(BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.user, DevicePrincipal)


def _user_can_manage_facility(user, facility) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return FacilityOrganizationUser.objects.filter(
        user=user, organization__facility=facility, deleted=False
    ).exists()


def _get_authorized_screen(request, code: str) -> TvScreen | None:
    """Garantiza aislamiento estricto: un dispositivo solo accede a su propia pantalla."""
    screen = request.user.screen
    if screen.code != code or not screen.is_active or screen.revoked_at is not None:
        return None
    return screen


def _get_client_ip(request) -> str | None:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


class QrPairingCreateView(APIView):
    """POST /api/tv_signage/v1/pairing-session/"""

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        return Response(create_qr_pairing_session(), status=status.HTTP_201_CREATED)


class QrPairingStatusView(APIView):
    """GET /api/tv_signage/v1/pairing-session/{session_id}/status/"""

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, session_id):
        poll_secret = request.META.get("HTTP_X_POLL_SECRET", "")
        if not poll_secret:
            auth_header = request.META.get("HTTP_AUTHORIZATION", "").strip()
            if auth_header.lower().startswith("poll "):
                poll_secret = auth_header[5:].strip()
        try:
            data = poll_qr_pairing_session(str(session_id), poll_secret)
        except EnrollmentError as exc:
            return Response({"detail": exc.message}, status=exc.status_code)
        return Response(data, status=status.HTTP_200_OK)


class EnrollView(APIView):
    """POST /api/tv_signage/v1/enroll/"""

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        raw_code = request.data.get("code", "")
        try:
            result = redeem_enrollment_code(raw_code, client_ip=_get_client_ip(request))
        except EnrollmentError as exc:
            return Response({"detail": exc.message}, status=exc.status_code)
        return Response(result, status=status.HTTP_200_OK)


class ScreenBootstrapView(APIView):
    """GET /api/tv-signage/v1/screens/{code}/bootstrap/"""

    authentication_classes = [DeviceAuthentication]
    permission_classes = [IsDeviceAuthenticated]

    def get(self, request, code: str):
        screen = _get_authorized_screen(request, code)
        if screen is None:
            return Response(status=status.HTTP_404_NOT_FOUND)

        return Response(
            {
                "screen": {
                    "id": str(screen.id),
                    "code": screen.code,
                    "name": screen.name,
                    "facility_id": str(screen.facility_id),
                    "facility_name": screen.facility.name,
                    "has_pin": bool(screen.pin_hash),
                },
                "layout": {
                    "mode": "specialty_grid",
                    "grid": "2x2" if screen.panels <= MVP_MAX_PANELS else "3x2",
                    "panels": screen.panels,
                    "rotation_s": screen.rotation_s,
                    "idle_video_s": screen.idle_video_s,
                },
                "polling_interval_ms": 2000,
                "heartbeat_interval_ms": 30000,
                "video": {
                    "playlist_id": screen.video_playlist_id,
                    "fallback": screen.video_fallback,
                },
            }
        )


class ScreenSnapshotView(APIView):
    """GET /api/tv-signage/v1/screens/{code}/snapshot/ (ETag + 304)."""

    authentication_classes = [DeviceAuthentication]
    permission_classes = [IsDeviceAuthenticated]

    def get(self, request, code: str):
        screen = _get_authorized_screen(request, code)
        if screen is None:
            return Response(status=status.HTTP_404_NOT_FOUND)

        payload, etag = build_screen_snapshot(screen)
        if_none_match = request.META.get("HTTP_IF_NONE_MATCH", "").strip()
        if if_none_match and if_none_match == etag:
            resp = Response(status=status.HTTP_304_NOT_MODIFIED)
            resp["ETag"] = etag
            return resp

        resp = Response(payload, status=status.HTTP_200_OK)
        resp["ETag"] = etag
        resp["Cache-Control"] = "private, max-age=2"
        return resp


class ScreenHeartbeatView(APIView):
    """POST /api/tv-signage/v1/screens/{code}/heartbeat/"""

    authentication_classes = [DeviceAuthentication]
    permission_classes = [IsDeviceAuthenticated]

    def post(self, request, code: str):
        screen = _get_authorized_screen(request, code)
        if screen is None:
            return Response(status=status.HTTP_404_NOT_FOUND)

        now = timezone.now()
        TvScreen.objects.filter(pk=screen.pk).update(last_heartbeat_at=now)
        return Response(
            {"status": "ok", "last_heartbeat_at": now.isoformat()},
            status=status.HTTP_200_OK,
        )


class ScreenLogoutView(APIView):
    """POST /api/tv_signage/v1/screens/{code}/logout/"""

    authentication_classes = [DeviceAuthentication]
    permission_classes = [IsDeviceAuthenticated]

    def post(self, request, code: str):
        screen = _get_authorized_screen(request, code)
        if screen is None:
            return Response(status=status.HTTP_404_NOT_FOUND)

        raw_pin = request.data.get("pin", "")
        if not verify_screen_pin(screen, raw_pin):
            return Response(
                {"detail": "PIN incorrecto."},
                status=status.HTTP_403_FORBIDDEN,
            )

        logout_screen_device(screen)
        return Response({"status": "logged_out"}, status=status.HTTP_200_OK)


class AdminScreenLinkCodeView(APIView):
    """POST /api/tv-signage/v1/admin/tv-citas/screens/{screen_id}/link-code/"""

    permission_classes = [IsAuthenticated]

    def post(self, request, screen_id):
        screen = get_object_or_404(TvScreen, pk=screen_id)
        if not _user_can_manage_facility(request.user, screen.facility):
            return Response(status=status.HTTP_404_NOT_FOUND)

        raw_code, record = create_enrollment_code(screen, created_by=request.user)
        return Response(
            {
                "code": raw_code,
                "expires_at": record.expires_at.isoformat(),
                "max_attempts": record.max_attempts,
            },
            status=status.HTTP_201_CREATED,
        )


class AdminScreenRevokeView(APIView):
    """POST /api/tv-signage/v1/admin/tv-citas/screens/{screen_id}/revoke/"""

    permission_classes = [IsAuthenticated]

    def post(self, request, screen_id):
        screen = get_object_or_404(TvScreen, pk=screen_id)
        if not _user_can_manage_facility(request.user, screen.facility):
            return Response(status=status.HTTP_404_NOT_FOUND)

        revoke_screen_device(screen, actor=request.user)
        return Response({"status": "revoked"}, status=status.HTTP_200_OK)


class AdminScreenPairQrView(APIView):
    """POST /api/tv_signage/v1/admin/tv-citas/screens/{screen_id}/pair-qr/"""

    permission_classes = [IsAuthenticated]

    def post(self, request, screen_id):
        screen = get_object_or_404(TvScreen, pk=screen_id)
        if not _user_can_manage_facility(request.user, screen.facility):
            return Response(status=status.HTTP_404_NOT_FOUND)

        raw_qr = (
            request.data.get("qr_payload") or request.data.get("session_id") or ""
        ).strip()
        session_id = raw_qr.removeprefix("sigmed-tv:").strip()
        if "://" in session_id:
            parsed = urlparse(session_id)
            qs = parse_qs(parsed.query)
            candidate = (qs.get("session") or qs.get("qr") or [""])[0].strip()
            session_id = candidate.removeprefix("sigmed-tv:").strip()
        try:
            uuid.UUID(session_id)
        except (ValueError, TypeError):
            return Response(
                {"detail": "Código QR inválido."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            claim_qr_pairing_session(screen, session_id, actor=request.user)
        except EnrollmentError as exc:
            return Response({"detail": exc.message}, status=exc.status_code)
        return Response(_serialize_admin_screen(screen), status=status.HTTP_200_OK)


class AdminCallNextView(APIView):
    """POST /api/tv-signage/v1/admin/tv-citas/queues/call-next/ (excepción D-54)."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        resource_id = request.data.get("resource_id")
        if not resource_id:
            return Response(
                {"detail": "resource_id es requerido."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        resource = get_object_or_404(
            SchedulableResource.objects.select_related("facility"),
            external_id=resource_id,
            deleted=False,
        )
        if not _user_can_manage_facility(request.user, resource.facility):
            return Response(status=status.HTTP_404_NOT_FOUND)

        event = call_next_for_resource(
            resource.facility_id,
            resource,
            auto_call_only=False,
            actor=request.user,
        )
        if event is None:
            return Response(
                {"detail": "No hay pacientes en espera en esta cola."},
                status=status.HTTP_200_OK,
            )

        TvAuditLog.objects.create(
            facility=resource.facility,
            action="OVERRIDE_CALL_NEXT",
            actor=request.user,
            detail={"event_id": str(event.id), "token": event.token_display},
        )
        return Response(
            {
                "call_id": str(event.id),
                "token": event.token_display,
                "id_masked": event.id_masked,
                "status": event.status,
            },
            status=status.HTTP_200_OK,
        )


def _serialize_admin_screen(screen: TvScreen) -> dict:
    return {
        "id": str(screen.id),
        "code": screen.code,
        "name": screen.name,
        "facility_id": str(screen.facility.external_id),
        "facility_name": screen.facility.name,
        "is_active": screen.is_active,
        "is_linked": bool(screen.device_id and screen.revoked_at is None),
        "panels": screen.panels,
        "rotation_s": screen.rotation_s,
        "next_count": screen.next_count,
        "idle_video_s": screen.idle_video_s,
        "auto_call_first": screen.auto_call_first,
        "video_playlist_obj_id": (
            str(screen.assigned_playlist_id) if screen.assigned_playlist_id else None
        ),
        "video_playlist_name": (
            screen.assigned_playlist.name if screen.assigned_playlist_id and screen.assigned_playlist else None
        ),
        "last_heartbeat_at": (
            screen.last_heartbeat_at.isoformat() if screen.last_heartbeat_at else None
        ),
        "specialty_ids": [str(s_id) for s_id in screen.specialties.values_list("id", flat=True)],
        "location_ids": [
            str(ext_id) for ext_id in screen.locations.values_list("external_id", flat=True)
        ],
        "resource_ids": [
            str(ext_id) for ext_id in screen.resources.values_list("external_id", flat=True)
        ],
    }


def _apply_screen_filters(screen: TvScreen, data: dict) -> str | None:
    if "specialty_ids" in data:
        spec_ids = data.get("specialty_ids") or []
        specs = list(
            DisplaySpecialty.objects.filter(
                id__in=spec_ids, facility=screen.facility, is_active=True
            )
        )
        if len(specs) != len(set(spec_ids)):
            return "Una o más especialidades no pertenecen a esta sede."
        screen.specialties.set(specs)

    if "location_ids" in data:
        loc_ids = data.get("location_ids") or []
        locs = list(
            FacilityLocation.objects.filter(
                external_id__in=loc_ids, facility=screen.facility, deleted=False
            )
        )
        if len(locs) != len(set(loc_ids)):
            return "Una o más ubicaciones no pertenecen a esta sede."
        screen.locations.set(locs)

    if "resource_ids" in data:
        res_ids = data.get("resource_ids") or []
        resources = list(
            SchedulableResource.objects.filter(
                external_id__in=res_ids, facility=screen.facility, deleted=False
            )
        )
        if len(resources) != len(set(res_ids)):
            return "Una o más agendas no pertenecen a esta sede."
        screen.resources.set(resources)

    return None


class AdminScreensListView(APIView):
    """GET / POST /api/tv_signage/v1/admin/tv-citas/screens/"""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        qs = TvScreen.objects.select_related("facility").prefetch_related(
            "specialties", "locations", "resources"
        )
        facility_ext = request.query_params.get("facility_id")
        if facility_ext:
            qs = qs.filter(facility__external_id=facility_ext)

        if not request.user.is_superuser:
            fac_ids = FacilityOrganizationUser.objects.filter(
                user=request.user, deleted=False
            ).values_list("organization__facility_id", flat=True)
            qs = qs.filter(facility_id__in=fac_ids)

        return Response([_serialize_admin_screen(s) for s in qs])

    def post(self, request):
        data = request.data
        facility_ext = data.get("facility_id")
        code = (data.get("code") or "").strip()
        name = (data.get("name") or "").strip()
        if not facility_ext or not code or not name:
            return Response(
                {"detail": "facility_id, code y name son requeridos."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        facility = get_object_or_404(Facility, external_id=facility_ext)
        if not _user_can_manage_facility(request.user, facility):
            return Response(status=status.HTTP_404_NOT_FOUND)

        if TvScreen.objects.filter(facility=facility, code=code).exists():
            return Response(
                {"detail": f"Ya existe una pantalla con código {code} en esta sede."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        screen = TvScreen.objects.create(
            facility=facility,
            code=code,
            name=name,
            panels=int(data.get("panels") or 4),
            rotation_s=int(data.get("rotation_s") or 10),
            next_count=int(data.get("next_count") or 5),
            idle_video_s=int(data.get("idle_video_s") or 25),
            auto_call_first=bool(data.get("auto_call_first", True)),
        )
        err = _apply_screen_filters(screen, data)
        if err:
            screen.delete()
            return Response({"detail": err}, status=status.HTTP_400_BAD_REQUEST)

        TvAuditLog.objects.create(
            facility=facility,
            screen=screen,
            action="SCREEN_CREATED",
            actor=request.user,
            detail={"code": screen.code, "name": screen.name},
        )
        return Response(_serialize_admin_screen(screen), status=status.HTTP_201_CREATED)


class AdminScreenDetailView(APIView):
    """GET / PATCH /api/tv_signage/v1/admin/tv-citas/screens/{screen_id}/"""

    permission_classes = [IsAuthenticated]

    def get(self, request, screen_id):
        screen = get_object_or_404(
            TvScreen.objects.select_related("facility").prefetch_related(
                "specialties", "locations", "resources"
            ),
            pk=screen_id,
        )
        if not _user_can_manage_facility(request.user, screen.facility):
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(_serialize_admin_screen(screen))

    def patch(self, request, screen_id):
        screen = get_object_or_404(
            TvScreen.objects.select_related("facility").prefetch_related(
                "specialties", "locations", "resources"
            ),
            pk=screen_id,
        )
        if not _user_can_manage_facility(request.user, screen.facility):
            return Response(status=status.HTTP_404_NOT_FOUND)

        data = request.data
        for field in (
            "name",
            "code",
            "is_active",
            "panels",
            "rotation_s",
            "next_count",
            "idle_video_s",
            "auto_call_first",
        ):
            if field in data:
                setattr(screen, field, data[field])

        err = _apply_screen_filters(screen, data)
        if err:
            return Response({"detail": err}, status=status.HTTP_400_BAD_REQUEST)

        if "video_playlist_obj_id" in data:
            pl_id = data.get("video_playlist_obj_id")
            if pl_id:
                pl = get_object_or_404(TvVideoPlaylist, pk=pl_id, facility=screen.facility)
                screen.assigned_playlist = pl
            else:
                screen.assigned_playlist = None

        screen.save()
        cache.delete(f"tv_snapshot:{screen.id}")
        TvAuditLog.objects.create(
            facility=screen.facility,
            screen=screen,
            action="SCREEN_UPDATED",
            actor=request.user,
            detail={"specialty_ids": [str(x) for x in data.get("specialty_ids", [])]}
            if "specialty_ids" in data
            else {},
        )
        return Response(_serialize_admin_screen(screen))


def _serialize_specialty(s: DisplaySpecialty) -> dict:
    return {
        "id": str(s.id),
        "name": s.name,
        "shorthand": s.shorthand,
        "room_label": s.room_label,
        "display_order": s.display_order,
        "avg_consult_min": s.avg_consult_min,
        "is_sensitive": s.is_sensitive,
    }


def _resource_option_name(res: SchedulableResource) -> str:
    if res.healthcare_service_id and res.healthcare_service:
        return res.healthcare_service.name
    if res.user_id and res.user:
        full = f"{res.user.first_name} {res.user.last_name}".strip()
        if full:
            return full
        return res.user.username
    if res.location_id and res.location:
        return res.location.name
    return f"Agenda #{res.id}"


class AdminFacilitySpecialtiesView(APIView):
    """GET / POST /api/tv_signage/v1/admin/tv-citas/facilities/{facility_id}/specialties/"""

    permission_classes = [IsAuthenticated]

    def get(self, request, facility_id):
        facility = get_object_or_404(Facility, external_id=facility_id)
        if not _user_can_manage_facility(request.user, facility):
            return Response(status=status.HTTP_404_NOT_FOUND)

        specs = DisplaySpecialty.objects.filter(
            facility=facility, is_active=True
        ).order_by("display_order", "name")
        return Response([_serialize_specialty(s) for s in specs])

    def post(self, request, facility_id):
        facility = get_object_or_404(Facility, external_id=facility_id)
        if not _user_can_manage_facility(request.user, facility):
            return Response(status=status.HTTP_404_NOT_FOUND)

        name = (request.data.get("name") or "").strip()
        shorthand = (request.data.get("shorthand") or "").strip().upper()
        room_label = (request.data.get("room_label") or "").strip() or "Consultorio"
        if not name or not shorthand:
            return Response(
                {"detail": "Nombre y sigla son requeridos."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        spec = DisplaySpecialty.objects.create(
            facility=facility,
            name=name[:120],
            shorthand=shorthand[:16],
            room_label=room_label[:80],
        )
        return Response(_serialize_specialty(spec), status=status.HTTP_201_CREATED)


class AdminFacilitySpecialtyDetailView(APIView):
    """DELETE /api/tv_signage/v1/admin/tv-citas/facilities/{facility_id}/specialties/{spec_id}/"""

    permission_classes = [IsAuthenticated]

    def delete(self, request, facility_id, spec_id):
        facility = get_object_or_404(Facility, external_id=facility_id)
        if not _user_can_manage_facility(request.user, facility):
            return Response(status=status.HTTP_404_NOT_FOUND)

        spec = get_object_or_404(DisplaySpecialty, id=spec_id, facility=facility)
        spec.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminFacilityOptionsView(APIView):
    """GET /api/tv_signage/v1/admin/tv-citas/facilities/{facility_id}/options/"""

    permission_classes = [IsAuthenticated]

    def get(self, request, facility_id):
        facility = get_object_or_404(Facility, external_id=facility_id)
        if not _user_can_manage_facility(request.user, facility):
            return Response(status=status.HTTP_404_NOT_FOUND)

        specs = DisplaySpecialty.objects.filter(
            facility=facility, is_active=True
        ).order_by("display_order", "name")
        locs = FacilityLocation.objects.filter(
            facility=facility, deleted=False
        ).order_by("name")
        resources = list(
            SchedulableResource.objects.select_related(
                "healthcare_service", "location", "user"
            )
            .filter(facility=facility, deleted=False)
            .order_by("id")
        )
        local_today = timezone.localdate()
        today_queues = TokenQueue.objects.filter(
            facility=facility, date=local_today, deleted=False
        ).values("resource_id", "name")
        queue_names_by_res: dict[int, list[str]] = {}
        for tq in today_queues:
            queue_names_by_res.setdefault(tq["resource_id"], []).append(tq["name"])

        sub_queues = TokenSubQueue.objects.filter(
            facility=facility, deleted=False
        ).values("resource_id", "name")
        for sq in sub_queues:
            names = queue_names_by_res.setdefault(sq["resource_id"], [])
            if sq["name"] not in names:
                names.append(sq["name"])

        return Response(
            {
                "specialties": [_serialize_specialty(s) for s in specs],
                "locations": [
                    {
                        "id": str(loc.external_id),
                        "name": loc.name,
                        "form": loc.form,
                    }
                    for loc in locs
                ],
                "resources": [
                    {
                        "id": str(res.external_id),
                        "name": _resource_option_name(res),
                        "resource_type": res.resource_type,
                        "location_name": res.location.name if res.location_id and res.location else None,
                        "service_name": (
                            res.healthcare_service.name
                            if res.healthcare_service_id and res.healthcare_service
                            else None
                        ),
                        "queue_names": queue_names_by_res.get(res.id, []),
                    }
                    for res in resources
                ],
            }
        )


def _serialize_playlist_video(v: TvPlaylistVideo) -> dict:
    return {
        "id": str(v.id),
        "title": v.title,
        "original_filename": v.original_filename,
        "url": f"/api/tv_signage/v1/videos/{v.id}/stream/" if v.video_file else "",
        "duration_seconds": v.duration_seconds,
        "display_order": v.display_order,
        "is_active": v.is_active,
        "status": v.status,
        "error_message": v.error_message,
        "created_at": v.created_at.isoformat(),
    }


class TvVideoStreamView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, video_id):
        video = get_object_or_404(TvPlaylistVideo, pk=video_id, status=TvPlaylistVideo.STATUS_READY)
        if not video.video_file or not video.video_file.name:
            raise Http404("Video no disponible")
        media_root = Path(getattr(settings, "MEDIA_ROOT", "/tmp"))
        file_path = media_root / video.video_file.name
        if not file_path.exists():
            raise Http404("Archivo no encontrado")
        ext = file_path.suffix.lower()
        content_type = "video/webm" if ext == ".webm" else "video/mp4"
        return FileResponse(open(file_path, "rb"), content_type=content_type)


class AdminFacilityVideosView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request, facility_id):
        facility = get_object_or_404(Facility, external_id=facility_id)
        if not _user_can_manage_facility(request.user, facility):
            return Response({"detail": "Sin permisos"}, status=status.HTTP_403_FORBIDDEN)
        videos = TvPlaylistVideo.objects.filter(facility=facility).order_by(
            "display_order", "created_at"
        )
        return Response({"results": [_serialize_playlist_video(v) for v in videos]})

    def post(self, request, facility_id):
        facility = get_object_or_404(Facility, external_id=facility_id)
        if not _user_can_manage_facility(request.user, facility):
            return Response({"detail": "Sin permisos"}, status=status.HTTP_403_FORBIDDEN)

        upload = request.FILES.get("file")
        if not upload:
            return Response(
                {"detail": "Debe adjuntar un archivo de video."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        orig_name = Path(upload.name or "video.mp4").name
        title = (request.data.get("title") or "").strip() or Path(orig_name).stem[:120]
        ext = Path(orig_name).suffix.lower() or ".mp4"
        next_order = TvPlaylistVideo.objects.filter(facility=facility).count()

        video = TvPlaylistVideo.objects.create(
            facility=facility,
            title=title[:160],
            original_filename=orig_name[:255],
            display_order=next_order,
            is_active=True,
            status=TvPlaylistVideo.STATUS_CONVERTING,
        )

        media_root = Path(getattr(settings, "MEDIA_ROOT", "/tmp"))
        raw_dir = media_root / "tv_videos" / str(facility.id)
        raw_dir.mkdir(parents=True, exist_ok=True)
        raw_path = raw_dir / f"raw_{video.id}{ext}"
        with open(raw_path, "wb") as dest:
            for chunk in upload.chunks():
                dest.write(chunk)

        enqueue_webm_conversion(video, str(raw_path))
        return Response(_serialize_playlist_video(video), status=status.HTTP_201_CREATED)


class AdminFacilityVideoDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, facility_id, video_id):
        facility = get_object_or_404(Facility, external_id=facility_id)
        if not _user_can_manage_facility(request.user, facility):
            return Response({"detail": "Sin permisos"}, status=status.HTTP_403_FORBIDDEN)
        video = get_object_or_404(TvPlaylistVideo, pk=video_id, facility=facility)

        update_fields: list[str] = []
        if "title" in request.data:
            video.title = str(request.data.get("title") or "").strip()[:160] or video.title
            update_fields.append("title")
        if "is_active" in request.data:
            video.is_active = bool(request.data.get("is_active"))
            update_fields.append("is_active")
        if "display_order" in request.data:
            video.display_order = max(0, int(request.data.get("display_order") or 0))
            update_fields.append("display_order")
        if update_fields:
            video.save(update_fields=update_fields)
            _invalidate_facility_snapshot_cache(facility.id)
        return Response(_serialize_playlist_video(video))

    def delete(self, request, facility_id, video_id):
        facility = get_object_or_404(Facility, external_id=facility_id)
        if not _user_can_manage_facility(request.user, facility):
            return Response({"detail": "Sin permisos"}, status=status.HTTP_403_FORBIDDEN)
        video = get_object_or_404(TvPlaylistVideo, pk=video_id, facility=facility)
        if video.video_file:
            video.video_file.delete(save=False)
        video.delete()
        _invalidate_facility_snapshot_cache(facility.id)
        return Response(status=status.HTTP_204_NO_CONTENT)


def _serialize_playlist(pl: TvVideoPlaylist) -> dict:
    items = (
        TvVideoPlaylistItem.objects.select_related("video")
        .filter(playlist=pl)
        .order_by("display_order", "id")
    )
    return {
        "id": str(pl.id),
        "name": pl.name,
        "description": pl.description,
        "is_default": pl.is_default,
        "screens_count": pl.screens.count(),
        "items": [
            {
                "id": str(item.id),
                "video_id": str(item.video_id),
                "title": item.video.title,
                "url": f"/api/tv_signage/v1/videos/{item.video_id}/stream/" if item.video.video_file else "",
                "duration_seconds": item.video.duration_seconds,
                "status": item.video.status,
                "is_active": item.video.is_active,
                "display_order": item.display_order,
            }
            for item in items
        ],
    }


def _sync_playlist_items(playlist: TvVideoPlaylist, video_ids: list[str]) -> None:
    TvVideoPlaylistItem.objects.filter(playlist=playlist).delete()
    seen: set[str] = set()
    order = 0
    for vid in video_ids:
        vid_str = str(vid).strip()
        if not vid_str or vid_str in seen:
            continue
        video = TvPlaylistVideo.objects.filter(
            pk=vid_str, facility=playlist.facility
        ).first()
        if video is None:
            continue
        seen.add(vid_str)
        TvVideoPlaylistItem.objects.create(
            playlist=playlist, video=video, display_order=order
        )
        order += 1


class AdminFacilityPlaylistsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, facility_id):
        facility = get_object_or_404(Facility, external_id=facility_id)
        if not _user_can_manage_facility(request.user, facility):
            return Response({"detail": "Sin permisos"}, status=status.HTTP_403_FORBIDDEN)
        playlists = TvVideoPlaylist.objects.filter(facility=facility).prefetch_related(
            "screens"
        )
        return Response({"results": [_serialize_playlist(pl) for pl in playlists]})

    def post(self, request, facility_id):
        facility = get_object_or_404(Facility, external_id=facility_id)
        if not _user_can_manage_facility(request.user, facility):
            return Response({"detail": "Sin permisos"}, status=status.HTTP_403_FORBIDDEN)
        name = str(request.data.get("name") or "").strip()[:120]
        if not name:
            return Response(
                {"detail": "El nombre de la lista es obligatorio."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        is_default = bool(request.data.get("is_default"))
        if is_default:
            TvVideoPlaylist.objects.filter(facility=facility, is_default=True).update(
                is_default=False
            )
        pl = TvVideoPlaylist.objects.create(
            facility=facility,
            name=name,
            description=str(request.data.get("description") or "").strip()[:255],
            is_default=is_default,
        )
        video_ids = request.data.get("video_ids") or []
        if isinstance(video_ids, list):
            _sync_playlist_items(pl, video_ids)
        _invalidate_facility_snapshot_cache(facility.id)
        return Response(_serialize_playlist(pl), status=status.HTTP_201_CREATED)


class AdminFacilityPlaylistDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request, facility_id, playlist_id):
        facility = get_object_or_404(Facility, external_id=facility_id)
        if not _user_can_manage_facility(request.user, facility):
            return Response({"detail": "Sin permisos"}, status=status.HTTP_403_FORBIDDEN)
        pl = get_object_or_404(TvVideoPlaylist, pk=playlist_id, facility=facility)

        if "name" in request.data:
            new_name = str(request.data.get("name") or "").strip()[:120]
            if new_name:
                pl.name = new_name
        if "description" in request.data:
            pl.description = str(request.data.get("description") or "").strip()[:255]
        if "is_default" in request.data:
            is_default = bool(request.data.get("is_default"))
            if is_default:
                TvVideoPlaylist.objects.filter(facility=facility, is_default=True).exclude(
                    pk=pl.pk
                ).update(is_default=False)
            pl.is_default = is_default
        pl.save()

        if "video_ids" in request.data and isinstance(request.data.get("video_ids"), list):
            _sync_playlist_items(pl, request.data["video_ids"])

        _invalidate_facility_snapshot_cache(facility.id)
        return Response(_serialize_playlist(pl))

    def delete(self, request, facility_id, playlist_id):
        facility = get_object_or_404(Facility, external_id=facility_id)
        if not _user_can_manage_facility(request.user, facility):
            return Response({"detail": "Sin permisos"}, status=status.HTTP_403_FORBIDDEN)
        pl = get_object_or_404(TvVideoPlaylist, pk=playlist_id, facility=facility)
        pl.delete()
        _invalidate_facility_snapshot_cache(facility.id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminFacilityPlaylistDuplicateView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, facility_id, playlist_id):
        facility = get_object_or_404(Facility, external_id=facility_id)
        if not _user_can_manage_facility(request.user, facility):
            return Response({"detail": "Sin permisos"}, status=status.HTTP_403_FORBIDDEN)
        src = get_object_or_404(TvVideoPlaylist, pk=playlist_id, facility=facility)
        copy_pl = TvVideoPlaylist.objects.create(
            facility=facility,
            name=f"{src.name[:110]} (copia)",
            description=src.description,
            is_default=False,
        )
        for item in TvVideoPlaylistItem.objects.filter(playlist=src).order_by("display_order", "id"):
            TvVideoPlaylistItem.objects.create(
                playlist=copy_pl,
                video=item.video,
                display_order=item.display_order,
            )
        return Response(_serialize_playlist(copy_pl), status=status.HTTP_201_CREATED)
