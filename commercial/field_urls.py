from django.urls import path

from . import field_device_views

app_name = "field"
urlpatterns = [
    path("", field_device_views.client_device, name="device"),
]
