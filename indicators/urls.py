from django.urls import path

from indicators.api.views import (
    IndicatorRadarView,
    IndicatorRollupView,
    IndicatorSummaryView,
    IndicatorTimeseriesView,
)

urlpatterns = [
    path("summary/", IndicatorSummaryView.as_view(), name="indicators-summary"),
    path(
        "timeseries/",
        IndicatorTimeseriesView.as_view(),
        name="indicators-timeseries",
    ),
    path("rollup/", IndicatorRollupView.as_view(), name="indicators-rollup"),
    path("radar/", IndicatorRadarView.as_view(), name="indicators-radar"),
]
