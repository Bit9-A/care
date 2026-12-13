from django.contrib import admin, messages

from tv_signage.models import (
    DisplaySpecialty,
    TvAuditLog,
    TvCallEvent,
    TvEnrollmentCode,
    TvScreen,
)
from tv_signage.services.enrollment import create_enrollment_code, revoke_screen_device


@admin.register(TvScreen)
class TvScreenAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "name",
        "facility",
        "is_active",
        "panels",
        "last_heartbeat_at",
        "revoked_at",
    )
    list_filter = ("facility", "is_active")
    search_fields = ("code", "name")
    filter_horizontal = ("specialties",)
    actions = ("generate_link_code", "revoke_screens")

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "specialties":
            object_id = request.resolver_match.kwargs.get("object_id") if request.resolver_match else None
            if object_id:
                screen = TvScreen.objects.filter(pk=object_id).first()
                if screen is not None:
                    kwargs["queryset"] = DisplaySpecialty.objects.filter(
                        facility=screen.facility, is_active=True
                    ).order_by("display_order", "name")
        return super().formfield_for_manytomany(db_field, request, **kwargs)

    @admin.action(description="Generar código de vinculación (6 caracteres)")
    def generate_link_code(self, request, queryset):
        for screen in queryset:
            raw_code, record = create_enrollment_code(screen, created_by=request.user)
            self.message_user(
                request,
                f"[{screen.code}] Código de vinculación: {raw_code} (expira {record.expires_at:%H:%M})",
                level=messages.SUCCESS,
            )

    @admin.action(description="Revocar credencial de pantallas seleccionadas")
    def revoke_screens(self, request, queryset):
        for screen in queryset:
            revoke_screen_device(screen, actor=request.user)
        self.message_user(
            request,
            f"Revocadas {queryset.count()} pantalla(s).",
            level=messages.WARNING,
        )


@admin.register(DisplaySpecialty)
class DisplaySpecialtyAdmin(admin.ModelAdmin):
    list_display = (
        "shorthand",
        "name",
        "facility",
        "room_label",
        "avg_consult_min",
        "is_sensitive",
        "display_order",
        "is_active",
    )
    list_filter = ("facility", "is_sensitive", "is_active")
    search_fields = ("name", "shorthand", "room_label")


@admin.register(TvEnrollmentCode)
class TvEnrollmentCodeAdmin(admin.ModelAdmin):
    list_display = ("screen", "expires_at", "attempts", "used_at", "created_at")
    list_filter = ("screen__facility",)


@admin.register(TvCallEvent)
class TvCallEventAdmin(admin.ModelAdmin):
    list_display = (
        "token_display",
        "id_masked",
        "specialty_name",
        "room_label",
        "status",
        "facility",
        "called_at",
    )
    list_filter = ("facility", "status")


@admin.register(TvAuditLog)
class TvAuditLogAdmin(admin.ModelAdmin):
    list_display = ("action", "facility", "screen", "actor", "created_at")
    list_filter = ("facility", "action")
