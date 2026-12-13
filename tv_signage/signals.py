from django.core.cache import cache
from django.db import transaction
from django.db.models.signals import m2m_changed, post_save, pre_save
from django.dispatch import receiver

from care.emr.models.encounter import Encounter
from care.emr.models.scheduling.booking import TokenBooking
from care.emr.models.scheduling.schedule import SchedulableResource
from care.emr.models.scheduling.token import Token, TokenQueue, TokenSubQueue
from tv_signage.models import DisplaySpecialty, TvScreen
from tv_signage.services.queue_flow import (
    _invalidate_facility_snapshot_cache,
    ensure_default_subqueue_for_resource,
    handle_booking_status_change,
    handle_encounter_completed,
    handle_walkin_token_change,
    resolve_category_for_resource,
)


@receiver(pre_save, sender=TokenBooking)
def _capture_previous_booking_status(sender, instance: TokenBooking, **kwargs):
    if instance.pk:
        previous = (
            TokenBooking.objects.filter(pk=instance.pk)
            .values_list("status", flat=True)
            .first()
        )
        instance._tv_previous_status = previous  # noqa: SLF001
    else:
        instance._tv_previous_status = None  # noqa: SLF001


@receiver(post_save, sender=TokenBooking)
def _on_booking_saved(sender, instance: TokenBooking, created: bool, **kwargs):
    prev_status = getattr(instance, "_tv_previous_status", None)
    if created or prev_status != instance.status:
        booking_id = instance.pk
        new_status = instance.status
        transaction.on_commit(
            lambda: handle_booking_status_change(booking_id, new_status)
        )


@receiver(pre_save, sender=Token)
def _capture_previous_token_status(sender, instance: Token, **kwargs):
    if instance.pk:
        previous = (
            Token.objects.filter(pk=instance.pk)
            .values_list("status", flat=True)
            .first()
        )
        instance._tv_previous_status = previous  # noqa: SLF001
    else:
        instance._tv_previous_status = None  # noqa: SLF001


@receiver(post_save, sender=Token)
def _on_token_saved(sender, instance: Token, created: bool, **kwargs):
    prev_status = getattr(instance, "_tv_previous_status", None)
    if created or prev_status != instance.status:
        token_id = instance.pk
        new_status = instance.status
        transaction.on_commit(
            lambda: handle_walkin_token_change(token_id, new_status)
        )


@receiver(pre_save, sender=Encounter)
def _capture_previous_encounter_status(sender, instance: Encounter, **kwargs):
    if instance.pk:
        previous = (
            Encounter.objects.filter(pk=instance.pk)
            .values_list("status", flat=True)
            .first()
        )
        instance._tv_previous_status = previous  # noqa: SLF001
    else:
        instance._tv_previous_status = None  # noqa: SLF001


@receiver(post_save, sender=Encounter)
def _on_encounter_saved(sender, instance: Encounter, created: bool, **kwargs):
    prev_status = getattr(instance, "_tv_previous_status", None)
    if instance.status == "completed" and prev_status != "completed":
        encounter_id = instance.pk
        transaction.on_commit(lambda: handle_encounter_completed(encounter_id))


@receiver(pre_save, sender=TokenSubQueue)
def _capture_previous_subqueue_token(sender, instance: TokenSubQueue, **kwargs):
    if instance.pk:
        previous = (
            TokenSubQueue.objects.filter(pk=instance.pk)
            .values_list("current_token_id", flat=True)
            .first()
        )
        instance._tv_previous_token_id = previous  # noqa: SLF001
    else:
        instance._tv_previous_token_id = None  # noqa: SLF001


@receiver(post_save, sender=TokenSubQueue)
def _on_subqueue_saved(sender, instance: TokenSubQueue, **kwargs):
    facility_id = instance.facility_id
    prev_token_id = getattr(instance, "_tv_previous_token_id", None)
    new_token_id = instance.current_token_id
    if new_token_id and new_token_id != prev_token_id:
        transaction.on_commit(
            lambda: handle_walkin_token_change(new_token_id, "IN_PROGRESS")
        )
    else:
        transaction.on_commit(lambda: _invalidate_facility_snapshot_cache(facility_id))


@receiver(m2m_changed, sender=TvScreen.specialties.through)
def _on_screen_specialties_changed(sender, instance: TvScreen, action: str, **kwargs):
    if action in {"post_add", "post_remove", "post_clear"}:
        cache.delete(f"tv_snapshot:{instance.id}")


@receiver(m2m_changed, sender=TvScreen.locations.through)
def _on_screen_locations_changed(sender, instance: TvScreen, action: str, **kwargs):
    if action in {"post_add", "post_remove", "post_clear"}:
        cache.delete(f"tv_snapshot:{instance.id}")


@receiver(m2m_changed, sender=TvScreen.resources.through)
def _on_screen_resources_changed(sender, instance: TvScreen, action: str, **kwargs):
    if action in {"post_add", "post_remove", "post_clear"}:
        cache.delete(f"tv_snapshot:{instance.id}")


@receiver(post_save, sender=SchedulableResource)
def _on_resource_saved(sender, instance: SchedulableResource, created: bool, **kwargs):
    if created and not instance.deleted:
        def _provision():
            ensure_default_subqueue_for_resource(instance)
            if instance.facility_id:
                resolve_category_for_resource(instance.facility, instance)

        transaction.on_commit(_provision)


@receiver(post_save, sender=TokenQueue)
def _on_token_queue_saved(sender, instance: TokenQueue, created: bool, **kwargs):
    if created and not instance.deleted and instance.resource_id:
        transaction.on_commit(
            lambda: ensure_default_subqueue_for_resource(instance.resource)
        )


@receiver(post_save, sender=TvScreen)
def _on_tv_screen_saved(sender, instance: TvScreen, **kwargs):
    cache.delete(f"tv_snapshot:{instance.id}")


@receiver(post_save, sender=DisplaySpecialty)
def _on_display_specialty_saved(sender, instance: DisplaySpecialty, **kwargs):
    _invalidate_facility_snapshot_cache(instance.facility_id)
