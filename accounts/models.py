from django.contrib.auth.models import AbstractUser
from django.db import models

from core.workspaces import current_lab_id


class User(AbstractUser):
    labs = models.ManyToManyField(
        "core.Lab",
        blank=True,
        related_name="members",
        verbose_name="Laboratories",
        help_text="Staff roles apply only in the selected laboratories. Leave empty for clients.",
    )
    email = models.EmailField(unique=True)
    client = models.ForeignKey(
        "receipt.Client", null=True, blank=True, on_delete=models.PROTECT, related_name="users"
    )
    # Set only by `seed_demo --announce-accounts`, for accounts whose password it publishes.
    # db_default keeps the previous release's inserts valid while both releases run.
    credentials_locked = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Shared demonstration account: whoever signs in cannot change its password, "
        "email addresses or two-factor settings.",
    )

    class Meta(AbstractUser.Meta):
        permissions = [("authorize_release", "Can authorize report release")]


class PortalInvitation(models.Model):
    # The account belongs to the shared client. Only the anonymous activation
    # needs this origin to attribute its event before a portal session exists.
    origin_lab_id = models.PositiveSmallIntegerField(
        default=current_lab_id, db_default=1, editable=False
    )
    account = models.ForeignKey(User, on_delete=models.PROTECT, related_name="portal_invitations")
    client = models.ForeignKey("receipt.Client", on_delete=models.PROTECT)
    email = models.EmailField()
    invited_by = models.ForeignKey(User, on_delete=models.PROTECT)
    token_digest = models.CharField(max_length=64, unique=True, editable=False)
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["account"],
                condition=models.Q(used_at__isnull=True, cancelled_at__isnull=True),
                name="one_open_portal_invitation",
            ),
        ]
