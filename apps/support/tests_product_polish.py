from unittest.mock import patch

import pytest
from django.core import mail
from django.test import RequestFactory, override_settings

from apps.events.services import TrackedEmailDeliveryError
from apps.support.models import SupportCase
from apps.support.views import contact_support
from apps.teams.models import Team
from apps.users.models import CustomUser


@pytest.mark.django_db
@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_support_case_is_saved_and_both_emails_include_its_id():
    user = CustomUser.objects.create_user(username="support-polish", email="support-polish@example.com", password="pwd")
    team = Team.objects.create(name="Support fixture", slug="support-fixture")
    request = RequestFactory().post(
        "/support/contact/",
        {"category": "Account Administration", "subject": "Unable to invite user", "message": "Please inspect"},
    )
    request.user, request.team = user, team
    response = contact_support(request)
    case = SupportCase.objects.get()

    assert response.status_code == 200
    assert case.requester == user
    assert case.team == team
    assert case.case_number == str(10_000_000 + case.pk)
    assert case.category == SupportCase.Category.ACCOUNT
    assert case.case_number.encode() in response.content
    assert len(mail.outbox) == 2
    assert all(f"#support case ID {case.case_number}" in email.subject for email in mail.outbox)
    assert any(email.to == [user.email] for email in mail.outbox)


@pytest.mark.django_db
def test_support_case_remains_trackable_when_email_fails():
    user = CustomUser.objects.create_user(username="support-failure", email="failure@example.com", password="pwd")
    request = RequestFactory().post(
        "/support/contact/", {"category": "Others", "subject": "Question", "message": "Please inspect"}
    )
    request.user, request.team = user, None
    with patch("apps.support.views.send_tracked_email", side_effect=TrackedEmailDeliveryError([])) as send_email:
        response = contact_support(request)

    assert response.status_code == 200
    assert SupportCase.objects.count() == 1
    assert SupportCase.objects.get().case_number.encode() in response.content
    assert b"could not email Novena support" in response.content
    assert send_email.call_count == 2
