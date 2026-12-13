from django.urls import path

from .views import (
    AgendaFacilitiesView,
    ConfirmAttendanceView,
    FacilitySpecialtiesView,
    KioskConfirmView,
    KioskLoginView,
    KioskQRLoginView,
    PasswordLoginView,
    RegisterAccountView,
    SendEmailOTPView,
    SetPasswordView,
    SetPinView,
    VerifyEmailOTPView,
)

urlpatterns = [
    path("agenda-facilities/", AgendaFacilitiesView.as_view(), name="agenda-facilities"),
    path(
        "facility/<str:facility_external_id>/specialties/",
        FacilitySpecialtiesView.as_view(),
        name="facility-specialties",
    ),
    path("send-email-otp/", SendEmailOTPView.as_view(), name="send-email-otp"),
    path("verify-email-otp/", VerifyEmailOTPView.as_view(), name="verify-email-otp"),
    path("set-password/", SetPasswordView.as_view(), name="set-password"),
    path("register-account/", RegisterAccountView.as_view(), name="register-account"),
    path("login/", PasswordLoginView.as_view(), name="password-login"),
    path("set-pin/", SetPinView.as_view(), name="set-pin"),
    path("kiosk-login/", KioskLoginView.as_view(), name="kiosk-login"),
    path("kiosk-qr/", KioskQRLoginView.as_view(), name="kiosk-qr"),
    path("kiosk-confirm/", KioskConfirmView.as_view(), name="kiosk-confirm"),
    path("confirm-attendance/", ConfirmAttendanceView.as_view(), name="confirm-attendance"),
]
