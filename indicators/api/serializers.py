from rest_framework import serializers

from indicators.models import MetricQuality


class FacilityRefSerializer(serializers.Serializer):
    facility = serializers.UUIDField()
    facility_name = serializers.CharField()
    geo_organization = serializers.UUIDField(allow_null=True)
    geo_organization_name = serializers.CharField(allow_null=True)


class MetricSnapshotItemSerializer(FacilityRefSerializer):
    date = serializers.DateField()
    key = serializers.CharField()
    value = serializers.JSONField()
    quality = serializers.ChoiceField(choices=MetricQuality.choices)


class IndicatorSummaryResponseSerializer(serializers.Serializer):
    as_of = serializers.DateField()
    count = serializers.IntegerField()
    facilities_count = serializers.IntegerField()
    facilities = FacilityRefSerializer(many=True)
    results = MetricSnapshotItemSerializer(many=True)


class TimeseriesPointSerializer(serializers.Serializer):
    date = serializers.DateField()
    value = serializers.JSONField()
    quality = serializers.ChoiceField(choices=MetricQuality.choices)


class IndicatorTimeseriesResponseSerializer(serializers.Serializer):
    facility = serializers.UUIDField()
    facility_name = serializers.CharField()
    key = serializers.CharField()
    to = serializers.DateField()
    points = TimeseriesPointSerializer(many=True)

    def get_fields(self):
        fields = super().get_fields()
        fields["from"] = serializers.DateField()
        return fields


class RollupPointSerializer(serializers.Serializer):
    date = serializers.DateField()
    value = serializers.JSONField()
    quality = serializers.ChoiceField(choices=MetricQuality.choices)
    reporting_facilities = serializers.IntegerField()
    no_data_facilities = serializers.IntegerField()


class IndicatorRollupResponseSerializer(serializers.Serializer):
    org = serializers.UUIDField()
    org_name = serializers.CharField()
    key = serializers.CharField()
    to = serializers.DateField()
    total_facilities = serializers.IntegerField()
    points = RollupPointSerializer(many=True)

    def get_fields(self):
        fields = super().get_fields()
        fields["from"] = serializers.DateField()
        return fields


class RadarItemSerializer(FacilityRefSerializer):
    date = serializers.DateField()
    key = serializers.CharField()
    score = serializers.FloatField()
    value = serializers.JSONField()
    quality = serializers.ChoiceField(choices=MetricQuality.choices)


class IndicatorRadarResponseSerializer(serializers.Serializer):
    key = serializers.CharField()
    date = serializers.DateField()
    horizon = serializers.IntegerField()
    threshold = serializers.FloatField()
    count = serializers.IntegerField()
    results = RadarItemSerializer(many=True)
