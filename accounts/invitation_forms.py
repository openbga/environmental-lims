from django import forms
from django.contrib.auth.forms import SetPasswordForm


class PortalInviteForm(forms.Form):
    first_name = forms.CharField(max_length=150)
    last_name = forms.CharField(max_length=150, required=False)
    email = forms.EmailField(
        max_length=254,
        help_text="The invitation will be sent to this address.",
    )


class PortalActivationForm(SetPasswordForm):
    # Bind the rendered form to this invitation if another tab replaces the session proof.
    invitation_id = forms.IntegerField(widget=forms.HiddenInput)
