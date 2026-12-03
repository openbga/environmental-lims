from django.urls import path

from . import field_device_views

app_name = "field"
urlpatterns = [
    path("", field_device_views.client_device, name="device"),
    path("manifest.webmanifest", field_device_views.field_manifest, name="manifest"),
    path("planned-samples/", field_device_views.planned_samples, name="planned-samples"),
    path("collection-status/", field_device_views.collection_status, name="collection-status"),
    path(
        "planned-samples/<int:submission_id>/<int:sample_id>/collect/",
        field_device_views.collect_sample,
        name="collect-sample",
    ),
]
