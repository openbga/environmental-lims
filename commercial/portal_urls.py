from django.urls import path

from . import collection_photo_views, custody_views, dispatch_photo_views
from . import portal_views as views

app_name = "client_commercial"
urlpatterns = [
    path("quotes/", views.quote_list, name="quote-list"),
    path("quotes/<int:pk>/", views.quote_detail, name="quote-detail"),
    path("quotes/<int:pk>/accept/", views.quote_accept, name="quote-accept"),
    path("quotes/<int:pk>/decline/", views.quote_decline, name="quote-decline"),
    path("invoices/", views.invoice_list, name="invoice-list"),
    path("invoices/<int:pk>/pdf/", views.invoice_pdf, name="invoice-pdf"),
    path("submissions/", views.submission_list, name="submission-list"),
    path("submissions/new/", views.submission_create, name="submission-create"),
    path("submissions/from-kit/", views.submission_from_kit, name="submission-from-kit"),
    path("submissions/<int:pk>/", views.submission_detail, name="submission-detail"),
    path(
        "submissions/<int:pk>/draft/<int:revision>/field-worksheet.pdf",
        custody_views.draft_worksheet,
        name="submission-draft-worksheet",
    ),
    path(
        "submissions/<int:pk>/draft/<int:revision>/planned-labels.pdf",
        custody_views.draft_labels,
        name="submission-draft-labels",
    ),
    path(
        "submissions/<int:pk>/versions/<int:number>/field-custody.pdf",
        custody_views.client_field_record,
        name="field-custody-record",
    ),
    path(
        "submissions/<int:pk>/versions/<int:number>/field-custody/<uuid:copy_id>.pdf",
        custody_views.client_field_record,
        name="field-custody-copy",
    ),
    path(
        "submissions/<int:pk>/versions/<int:number>/custody-sheet.pdf",
        custody_views.client_download,
        name="submission-custody-sheet",
    ),
    path(
        "submissions/<int:pk>/dispatch/<uuid:dispatch_id>/photos/<int:photo_id>/download/",
        dispatch_photo_views.client_download,
        name="dispatch-photo-download",
    ),
    path(
        "submissions/<int:pk>/collections/<uuid:collection_id>/photos/<int:photo_id>/download/",
        collection_photo_views.client_download,
        name="collection-photo-download",
    ),
    path(
        "submissions/<int:pk>/receipt-copy/",
        views.submission_receipt_copy,
        name="submission-receipt-copy",
    ),
    path("submissions/<int:pk>/edit/", views.submission_edit, name="submission-edit"),
    path("submissions/<int:pk>/submit/", views.submission_submit, name="submission-submit"),
    path("submissions/<int:pk>/discard/", views.submission_discard, name="submission-discard"),
    path("submissions/<int:pk>/samples/new/", views.sample_edit, name="sample-create"),
    path("submissions/<int:pk>/samples/<int:sample_pk>/", views.sample_edit, name="sample-edit"),
    path(
        "submissions/<int:pk>/samples/<int:sample_pk>/delete/",
        views.sample_delete,
        name="sample-delete",
    ),
]
