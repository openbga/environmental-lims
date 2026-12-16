from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from . import invitations
from .invitation_forms import PortalActivationForm

PROOF_SESSION_KEY = "portal_invitation_digest"


@sensitive_post_parameters()
@never_cache
@require_http_methods(["GET", "POST"])
def accept(request):
    if request.method == "POST" and "invitation_token" in request.POST:
        digest = invitations.digest_from_token(request.POST["invitation_token"])
        if invitations.valid_invitation(digest) is not None:
            request.session[PROOF_SESSION_KEY] = digest
        else:
            request.session.pop(PROOF_SESSION_KEY, None)
        return HttpResponse(status=204)

    invitation = invitations.valid_invitation(request.session.get(PROOF_SESSION_KEY))
    form = None
    if invitation is not None and (
        request.method == "GET" or request.POST.get("invitation_id") == str(invitation.pk)
    ):
        form = PortalActivationForm(
            invitation.account,
            data=request.POST if request.method == "POST" else None,
            initial={"invitation_id": invitation.pk},
        )
        if request.method == "POST" and form.is_valid():
            try:
                invitations.activate(invitation, form)
            except ValidationError:
                request.session.pop(PROOF_SESSION_KEY, None)
                form = None
            else:
                if request.user.is_authenticated:
                    request.session.pop(PROOF_SESSION_KEY, None)
                else:
                    # Drop unfinished sign-in code or reset flows from before activation.
                    request.session.flush()
                messages.success(request, "Your portal account is active. Sign in with your email.")
                return redirect("account_login")
    response = render(
        request,
        "account/portal_invitation.html",
        {"form": form, "refusal": invitations.REFUSAL},
    )
    # Keep the origin on same-origin form POSTs for Django’s CSRF check.
    response.headers["Referrer-Policy"] = "same-origin"
    return response
