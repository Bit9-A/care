import unicodedata

from django.db import models

from care.emr.models.base import SlugBaseModel


class ProductKnowledge(SlugBaseModel):
    facility = models.ForeignKey(
        "facility.Facility", on_delete=models.PROTECT, null=True, blank=True
    )
    slug = models.CharField(max_length=255)
    alternate_identifier = models.CharField(max_length=255, null=True, blank=True)
    status = models.CharField(max_length=255)
    product_type = models.CharField(max_length=255)
    code = models.JSONField(default=dict, null=True, blank=True)
    name = models.CharField(max_length=255)
    names = models.JSONField(default=list, null=True, blank=True)
    names_cache = models.CharField(max_length=2048, null=True, blank=True)
    storage_guidelines = models.JSONField(default=list, null=True, blank=True)
    definitional = models.JSONField(default=dict, null=True, blank=True)
    base_unit = models.JSONField(default=dict, null=True, blank=True)
    min_stock = models.PositiveIntegerField(null=True, blank=True)
    concentration = models.CharField(max_length=255, null=True, blank=True)
    presentation = models.CharField(max_length=255, null=True, blank=True)
    spec_value = models.CharField(max_length=255, null=True, blank=True)
    control_type = models.CharField(
        max_length=64, null=True, blank=True, db_index=True
    )

    @property
    def is_controlled(self) -> bool:
        return bool(self.control_type)
    category = models.ForeignKey(
        "emr.ResourceCategory",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
    )

    def save(self, *args, **kwargs):
        parts = [
            self.name,
            self.concentration,
            self.presentation,
            self.spec_value,
            self.alternate_identifier,
            (self.code or {}).get("code") if isinstance(self.code, dict) else None,
        ]
        for item in self.names or []:
            if isinstance(item, dict):
                parts.append(item.get("name"))
            else:
                parts.append(getattr(item, "name", None))
        base = " ".join(str(p).strip() for p in parts if p)
        ascii_folded = (
            unicodedata.normalize("NFKD", base)
            .encode("ascii", "ignore")
            .decode("ascii")
            .lower()
        )
        if ascii_folded and ascii_folded != base.lower():
            combined = f"{base} {ascii_folded}"
        else:
            combined = base
        self.names_cache = combined[:2048]
        super().save(*args, **kwargs)
