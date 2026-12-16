from django.urls import path

from . import (
    collection_photo_views,
    direct_handover_views,
    dispatch_photo_views,
    field_device_views,
    field_new_collection_views,
    field_offline_views,
    pickup_views,
    sampler_transfer_views,
)

app_name = "field"
urlpatterns = [
    path("", field_device_views.client_device, name="device"),
    path("shipments/<int:pk>/pickup/", pickup_views.sampler, name="pickup"),
    path("manifest.webmanifest", field_device_views.field_manifest, name="manifest"),
    path("offline/", field_offline_views.field_offline_shell, name="offline-shell"),
    path("service-worker.js", field_offline_views.field_service_worker, name="service-worker"),
    path("planned-samples/", field_device_views.planned_samples, name="planned-samples"),
    path(
        "new-collections/",
        field_new_collection_views.new_collections,
        name="new-collections",
    ),
    path(
        "new-collections/send/",
        field_new_collection_views.send_new_collection,
        name="send-new-collection",
    ),
    path(
        "new-collections/<int:project_id>/",
        field_new_collection_views.new_collection,
        name="new-collection",
    ),
    path(
        "shipments/<int:submission_id>/prepare/",
        field_device_views.prepare_shipment,
        name="prepare-shipment",
    ),
    path(
        "shipments/<int:submission_id>/review/",
        field_device_views.review_shipment,
        name="review-shipment",
    ),
    path(
        "shipments/<int:submission_id>/versions/<int:snapshot_number>/transfers/",
        sampler_transfer_views.record,
        name="sampler-transfer",
    ),
    path(
        "shipments/<int:submission_id>/versions/<int:snapshot_number>/transfers/prepare/",
        sampler_transfer_views.prepare,
        name="prepare-transfer",
    ),
    path(
        "shipments/<int:submission_id>/versions/<int:snapshot_number>/transfers/deliver/",
        sampler_transfer_views.deliver,
        name="deliver-transfer",
    ),
    path(
        "shipments/<int:submission_id>/versions/<int:snapshot_number>/transfers/<uuid:transfer_id>/confirm/",
        sampler_transfer_views.record,
        {"operation": "confirm"},
        name="confirm-transfer",
    ),
    path(
        "shipments/<int:submission_id>/versions/<int:snapshot_number>/transfers/<uuid:transfer_id>/withdraw/",
        sampler_transfer_views.record,
        {"operation": "withdraw"},
        name="withdraw-transfer",
    ),
    path(
        "shipments/<int:submission_id>/versions/<int:snapshot_number>/dispatch/",
        field_device_views.carrier_dispatch,
        name="carrier-dispatch",
    ),
    path(
        "shipments/<int:submission_id>/versions/<int:snapshot_number>/samples/<int:sample_id>/handover/",
        direct_handover_views.hand_over,
        name="direct-handover",
    ),
    path(
        "shipments/<int:submission_id>/versions/<int:snapshot_number>/samples/<int:sample_id>/handover/deliver/",
        direct_handover_views.deliver,
        name="deliver-direct-handover",
    ),
    path(
        "shipments/<int:submission_id>/versions/<int:snapshot_number>/dispatch/deliver/",
        field_device_views.deliver_carrier_dispatch,
        name="deliver-carrier-dispatch",
    ),
    path(
        "shipments/<int:submission_id>/dispatch/<uuid:dispatch_id>/photos/add/",
        dispatch_photo_views.add_photo,
        name="add-dispatch-photo",
    ),
    path(
        "shipments/<int:submission_id>/collections/<uuid:collection_id>/photos/add/",
        collection_photo_views.add_photo,
        name="add-collection-photo",
    ),
    path("collection-status/", field_device_views.collection_status, name="collection-status"),
    path(
        "planned-samples/<int:submission_id>/<int:sample_id>/collect/",
        field_device_views.collect_sample,
        name="collect-sample",
    ),
]
