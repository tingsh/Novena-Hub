from django.conf import settings
from django.db import models


class SupportCase(models.Model):
    class Category(models.TextChoices):
        TECHNICAL = "Technical Issue", "Technical Help / Troubleshooting"
        BILLING = "Billing & Subscription", "Billing & Subscription"
        GATEWAY = "Gateway Claiming", "Gateway & Hardware Claiming"
        ACCOUNT = "Account Administration", "Account Administration"
        FEEDBACK = "General Inquiry", "General Feedback / Suggestion"
        OTHER = "Others", "Others"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        CLOSED = "closed", "Closed"

    team = models.ForeignKey("teams.Team", on_delete=models.SET_NULL, null=True, blank=True)
    requester = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    requester_name = models.CharField(max_length=255)
    requester_email = models.EmailField()
    category = models.CharField(max_length=40, choices=Category.choices)
    subject = models.CharField(max_length=255)
    message = models.TextField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def case_number(self):
        return str(10_000_000 + self.pk) if self.pk is not None else ""

    def __str__(self):
        return f"Support case {self.case_number}: {self.subject}"
