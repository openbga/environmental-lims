from django.urls import path

from . import (
    collection_photo_views,
    custody_views,
    dispatch_photo_views,
    field_device_views,
    field_label_views,
    invoice_views,
    pickup_views,
    views,
)

app_name = "commercial"
urlpatterns = [
    path("invoice-drafts/", invoice_views.invoice_list, name="invoice-list"),
    path(
        "invoice-drafts/orders/<uuid:order_pk>/new/",
        invoice_views.invoice_create,
        name="invoice-create",
    ),
    path("invoice-drafts/<int:pk>/", invoice_views.invoice_detail, name="invoice-detail"),
    path("invoice-drafts/<int:pk>/edit/", invoice_views.invoice_edit, name="invoice-edit"),
    path(
        "invoice-drafts/<int:pk>/add-line/", invoice_views.invoice_add_line, name="invoice-add-line"
    ),
    path("invoice-drafts/<int:pk>/cancel/", invoice_views.invoice_cancel, name="invoice-cancel"),
    path("invoice-drafts/<int:pk>/issue/", invoice_views.invoice_issue, name="invoice-issue"),
    path("invoice-drafts/<int:pk>/void/", invoice_views.invoice_void, name="invoice-void"),
    path("invoice-drafts/<int:pk>/pdf/", invoice_views.invoice_pdf, name="invoice-pdf"),
    path(
        "invoice-drafts/<int:pk>/accounting.csv",
        invoice_views.invoice_accounting_csv,
        name="invoice-accounting-csv",
    ),
    path("price-lists/", views.price_list_list, name="price-list-list"),
    path("price-lists/new/", views.price_list_edit, name="price-list-create"),
    path("price-lists/<int:pk>/", views.price_list_edit, name="price-list-edit"),
    path("quotes/", views.quote_list, name="quote-list"),
    path("quotes/new/", views.quote_create, name="quote-create"),
    path("quotes/<int:pk>/", views.quote_detail, name="quote-detail"),
    path("quotes/<int:pk>/edit/", views.quote_edit, name="quote-edit"),
    path("quotes/<int:pk>/issue/", views.quote_issue, name="quote-issue"),
    path("quotes/<int:pk>/revise/", views.quote_revise, name="quote-revise"),
    path("quotes/<int:pk>/withdraw/", views.quote_withdraw, name="quote-withdraw"),
    path("field-labels/", field_label_views.sheet_list, name="field-label-list"),
    path("field-labels/issue/", field_label_views.sheet_create, name="field-label-create"),
    path("field-labels/<int:pk>/", field_label_views.sheet_detail, name="field-label-detail"),
    path("field-labels/<int:pk>/unused.pdf", field_label_views.sheet_pdf, name="field-label-pdf"),
    path("field-devices/", field_device_views.field_device_list, name="field-device-list"),
    path(
        "field-devices/<int:pk>/",
        field_device_views.field_device_detail,
        name="field-device-detail",
    ),
    path(
        "field-devices/<int:pk>/revoke/",
        field_device_views.field_device_revoke,
        name="field-device-revoke",
    ),
    path("submissions/", views.submission_list, name="submission-list"),
    path("submissions/<int:pk>/", views.submission_detail, name="submission-detail"),
    path("submissions/<int:pk>/pickup/", pickup_views.intake, name="submission-pickup"),
    path(
        "submissions/<int:pk>/versions/<int:number>/field-custody.pdf",
        custody_views.staff_field_record,
        name="field-custody-record",
    ),
    path(
        "submissions/<int:pk>/versions/<int:number>/field-custody/<uuid:copy_id>.pdf",
        custody_views.staff_field_record,
        name="field-custody-copy",
    ),
    path(
        "submissions/<int:pk>/versions/<int:number>/custody-sheet.pdf",
        custody_views.staff_download,
        name="submission-custody-sheet",
    ),
    path(
        "submissions/<int:pk>/collections/<uuid:collection_id>/photos/<int:photo_id>/download/",
        collection_photo_views.staff_download,
        name="collection-photo-download",
    ),
    path(
        "submissions/<int:pk>/dispatch/<uuid:dispatch_id>/photos/<int:photo_id>/download/",
        dispatch_photo_views.staff_download,
        name="dispatch-photo-download",
    ),
    path("submissions/<int:pk>/labels/", views.submission_labels, name="submission-labels"),
    path("submissions/<int:pk>/return/", views.submission_return, name="submission-return"),
    path("submissions/<int:pk>/cancel/", views.submission_cancel, name="submission-cancel"),
    path(
        "submissions/<int:pk>/reinstate/", views.submission_reinstate, name="submission-reinstate"
    ),
    path("submissions/<int:pk>/accept/", views.submission_accept, name="submission-accept"),
    path(
        "submissions/<int:pk>/samples/<int:sample_pk>/receive/",
        views.submission_receive,
        name="submission-receive",
    ),
]
