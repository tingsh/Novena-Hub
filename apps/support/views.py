import logging

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.http import HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST

from apps.events.models import EmailDelivery
from apps.events.services import TrackedEmailDeliveryError, send_tracked_email

from .forms import HijackUserForm
from .models import SupportCase

logger = logging.getLogger("novena_hub")


@user_passes_test(lambda u: u.is_superuser, login_url="/404")
@staff_member_required
def hijack_user(request):
    form = HijackUserForm()
    return render(
        request,
        "support/hijack_user.html",
        {
            "active_tab": "support",
            "form": form,
            "redirect_url": settings.LOGIN_REDIRECT_URL,
        },
    )


@login_required
@require_POST
def contact_support(request):
    category = request.POST.get("category", "").strip()
    subject = request.POST.get("subject", "").strip()
    message = request.POST.get("message", "").strip()

    if category not in SupportCase.Category.values or not subject or not message:
        return HttpResponse(
            '<div class="alert alert-error font-bold rounded-2xl py-2 px-4 text-xs text-error-content mb-4">'
            "Please complete the category, subject, and message.</div>",
            status=400,
        )

    user = request.user
    try:
        validate_email(user.email)
    except ValidationError:
        return HttpResponse(
            '<div class="alert alert-error font-bold rounded-2xl py-2 px-4 text-xs text-error-content mb-4">'
            "Add a valid email address to your account before contacting support.</div>",
            status=400,
        )

    team = getattr(request, "team", None)
    case = SupportCase.objects.create(
        team=team,
        requester=user,
        requester_name=user.get_display_name(),
        requester_email=user.email,
        category=category,
        subject=subject,
        message=message,
    )
    case_suffix = f"#support case ID {case.case_number}"
    email_subject = f"[Novena Support] {subject} {case_suffix}"
    email_body = (
        f"Support Request Details ({case_suffix}):\n"
        f"------------------------\n"
        f"User: {user.get_display_name()} ({user.email})\n"
        f"Team: {team.name if team else 'No Team'}\n"
        f"Category: {category}\n"
        f"Subject: {subject}\n\n"
        f"Message:\n"
        f"------------------------\n"
        f"{message}\n"
    )

    support_email = settings.PROJECT_METADATA.get("CONTACT_EMAIL", settings.DEFAULT_FROM_EMAIL)
    support_email_sent = False
    acknowledgement_sent = False

    try:
        send_tracked_email(
            team=team,
            notification_type=EmailDelivery.NotificationType.SUPPORT_REQUEST,
            subject=email_subject,
            text_body=email_body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipients=[support_email],
            metadata={
                "category": category,
                "request_user_id": user.id,
                "support_case_id": case.pk,
                "idempotency_key": f"support-case:{case.pk}:internal",
            },
        )
        support_email_sent = True
    except TrackedEmailDeliveryError as e:
        logger.error("Failed to notify support for case %s: %s", case.case_number, e)

    try:
        send_tracked_email(
            team=team,
            notification_type=EmailDelivery.NotificationType.SUPPORT_REQUEST,
            subject=f"We received your request: {subject} {case_suffix}",
            text_body=(
                f"Hi {user.get_display_name()},\n\n"
                f"We received your support request and assigned it {case_suffix}. "
                "Please keep this number for follow-up.\n\n"
                f"Category: {category}\nSubject: {subject}\n\n"
                "Our team will review your request and reply to this email address.\n\n"
                "Novena Support\n"
            ),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipients=[user.email],
            user_by_email={user.email.lower(): user},
            metadata={
                "category": category,
                "request_user_id": user.id,
                "support_case_id": case.pk,
                "idempotency_key": f"support-case:{case.pk}:ack",
            },
        )
        acknowledgement_sent = True
    except TrackedEmailDeliveryError as e:
        logger.error("Failed to acknowledge support case %s: %s", case.case_number, e)

    return render(
        request,
        "support/contact_success.html",
        {
            "case_number": case.case_number,
            "support_email_sent": support_email_sent,
            "acknowledgement_sent": acknowledgement_sent,
            "support_email": support_email,
        },
    )


@require_POST
def sales_inquiry(request):
    if request.POST.get("company_website"):
        return render(request, "support/sales_success.html", {"quiet": True})

    name = request.POST.get("name", "").strip()
    email = request.POST.get("email", "").strip()
    company = request.POST.get("company", "").strip()
    interest = request.POST.get("interest", "General demo request").strip()
    message = request.POST.get("message", "").strip()

    if not all([name, email, company, message]):
        return HttpResponse(
            '<div class="rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm font-semibold '
            'text-red-700">Please complete all required fields.</div>',
            status=400,
        )

    try:
        validate_email(email)
    except ValidationError:
        return HttpResponse(
            '<div class="rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm font-semibold '
            'text-red-700">Please enter a valid work email.</div>',
            status=400,
        )

    support_email = settings.PROJECT_METADATA.get("CONTACT_EMAIL", settings.DEFAULT_FROM_EMAIL)
    email_subject = f"[Novena Sales] {interest}: {company}"
    email_body = (
        "Public demo request\n"
        "-------------------\n"
        f"Name: {name}\n"
        f"Email: {email}\n"
        f"Company: {company}\n"
        f"Interest: {interest}\n\n"
        "Message\n"
        "-------\n"
        f"{message}\n"
    )

    try:
        send_tracked_email(
            team=None,
            notification_type=EmailDelivery.NotificationType.SALES_INQUIRY,
            subject=email_subject,
            text_body=email_body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipients=[support_email],
            metadata={"sender_email": email, "company": company, "interest": interest},
        )
        logger.info("Sales inquiry sent to %s from %s", support_email, email)
        return render(request, "support/sales_success.html")
    except TrackedEmailDeliveryError as e:
        logger.error("Failed to send sales inquiry email: %s", e)
        return HttpResponse(
            '<div class="rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm font-semibold '
            'text-red-700">We could not send the request. Please email us directly and try again later.</div>',
            status=500,
        )
