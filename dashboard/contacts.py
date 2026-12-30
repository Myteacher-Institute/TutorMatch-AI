"""Admin tools: export user contacts and email a whole group."""

import csv
import logging
import re

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db.models import Count
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.html import escape, linebreaks, urlize
from django.views.decorators.http import require_POST

from accounts.decorators import admin_required
from accounts.email_services import send_transactional_email
from accounts.models import EmailCampaign, EmailDelivery, UserProfile

logger = logging.getLogger(__name__)

AUDIENCES = dict(EmailCampaign.AUDIENCE_CHOICES)
# The campaign page sends GROUP_SIZE emails, waits, then sends the next group. Each
# group goes in small requests so that no single one runs long enough to time out.
BATCH_SIZE = 5
GROUP_SIZE = 20
PAUSE_SECONDS = 30
FIRST_NAME_TAG = re.compile(r"\{name\}|\[first ?name\]", re.IGNORECASE)


def _audience(value):
    return value if value in AUDIENCES else "all"


def _profiles(audience):
    if audience == "extra":
        return UserProfile.objects.none()
    roles = [UserProfile.ROLE_STUDENT, UserProfile.ROLE_TUTOR] if audience == "all" else [audience]
    return UserProfile.objects.filter(role__in=roles).select_related("user").order_by("role", "user__first_name", "id")


def _name(user):
    return user.get_full_name() or user.username


def _recipients(audience):
    """Unique, valid email addresses of active accounts, with a name for each."""
    found = {}
    for profile in _profiles(audience).filter(user__is_active=True):
        email = profile.user.email.strip().lower()
        try:
            validate_email(email)
        except ValidationError:
            continue
        found.setdefault(email, _name(profile.user))
    return found


def _extra_addresses(text):
    """Split the typed addresses into (valid, invalid)."""
    valid, invalid = [], []
    for part in re.split(r"[,;\s]+", text):
        if not part:
            continue
        try:
            validate_email(part)
        except ValidationError:
            invalid.append(part)
        else:
            valid.append(part.lower())
    return list(dict.fromkeys(valid)), invalid


def _render_email(subject, message, name):
    first = (name.split() or ["there"])[0]
    text = FIRST_NAME_TAG.sub(lambda _: first, message)
    html = (
        '<div style="font-family:Arial,sans-serif;line-height:1.6;color:#1e293b;max-width:600px;margin:0 auto;padding:20px;">'
        f'<h2 style="color:#2563eb;">{escape(subject)}</h2>{linebreaks(urlize(text, autoescape=True))}</div>'
    )
    return html, text


def _send_one(subject, message, email, name):
    html, text = _render_email(subject, message, name)
    # Without this a total failure would only be logged, and look like success.
    send_transactional_email(
        to_email=email, to_name=name, subject=subject, html_body=html, text_body=text,
        allow_console_fallback=False,
    )


@admin_required
def contacts(request):
    audience = _audience(request.GET.get("role"))
    form = {"subject": "", "message": "", "audience": audience, "extra": ""}

    if request.method == "POST":
        form = {
            "subject": " ".join(request.POST.get("subject", "").split())[:200],
            "message": request.POST.get("message", "").strip(),
            "audience": _audience(request.POST.get("audience")),
            "extra": request.POST.get("extra", "").strip(),
        }
        extra, invalid = _extra_addresses(form["extra"])
        if not form["subject"] or not form["message"]:
            messages.error(request, "Write both a subject and a message.")
        elif request.POST.get("action") == "test":
            if not request.user.email:
                messages.error(request, "Your admin account has no email address for the test.")
            else:
                try:
                    _send_one(form["subject"], form["message"], request.user.email, _name(request.user))
                    messages.success(request, f"Test email sent to {request.user.email}.")
                except Exception as exc:
                    logger.exception("Test email failed")
                    messages.error(request, f"Test email failed: {exc}")
        elif invalid:
            messages.error(request, f"These are not email addresses: {', '.join(invalid[:5])}")
        else:
            recipients = _recipients(form["audience"])
            for email in extra:
                recipients.setdefault(email, "")
            if not recipients:
                messages.error(request, "There is nobody to send to. Pick a group or add an address.")
            else:
                campaign = EmailCampaign.objects.create(
                    subject=form["subject"],
                    message=form["message"],
                    audience=form["audience"],
                    created_by=request.user.get_username(),
                )
                EmailDelivery.objects.bulk_create(
                    EmailDelivery(campaign=campaign, email=email, name=name) for email, name in recipients.items()
                )
                return redirect("admin_email_campaign", campaign_id=campaign.pk)

    people = list(_profiles(audience))
    counts = dict(UserProfile.objects.values_list("role").annotate(total=Count("id")))
    counts["all"] = counts.get("student", 0) + counts.get("tutor", 0)
    return render(request, "dashboard/contacts.html", {
        "audience": audience,
        "tabs": [(key, label, counts.get(key, 0)) for key, label in AUDIENCES.items() if key != "extra"],
        "page_obj": Paginator(people, 25).get_page(request.GET.get("page")),
        "emails": list(_recipients(audience)),
        "phones": list(dict.fromkeys(p.phone_number.strip() for p in people if p.phone_number.strip())),
        "rows": [[_cell(_name(p.user)), _cell(p.user.email), p.phone_number.strip()] for p in people],
        "recipient_counts": [(key, label, len(_recipients(key))) for key, label in AUDIENCES.items()],
        "form": form,
        "campaigns": EmailCampaign.objects.all()[:5],
    })


def _cell(value):
    """Stop a spreadsheet from treating text typed by a user as a formula."""
    value = str(value)
    return f"'{value}" if value.startswith(("=", "+", "-", "@", "\t", "\r")) else value


@admin_required
def export_contacts(request):
    audience = _audience(request.GET.get("role"))
    if request.GET.get("format") == "pdf":
        return _pdf_export(audience)
    if request.GET.get("format") == "vcf":
        return _vcard_export(audience)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{audience}-contacts-{timezone.localdate()}.csv"'
    response.write("\ufeff")  # so Excel reads names correctly
    writer = csv.writer(response)
    writer.writerow(["Name", "Email", "Phone", "Role", "Joined"])
    for profile in _profiles(audience):
        phone = profile.phone_number.strip()
        writer.writerow([
            _cell(_name(profile.user)),
            _cell(profile.user.email),
            f"\t{phone}" if phone else "",  # the tab keeps Excel from dropping the leading 0
            profile.get_role_display(),
            profile.user.date_joined.date().isoformat(),
        ])
    return response


def _download(content_type, filename):
    response = HttpResponse(content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def _pdf_export(audience):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

    styles = getSampleStyleSheet()
    cell = styles["BodyText"]
    rows = [["Name", "Email", "Phone", "Role"]]
    for profile in _profiles(audience):
        rows.append([
            Paragraph(escape(_name(profile.user)), cell),
            Paragraph(escape(profile.user.email), cell),
            profile.phone_number.strip(),
            profile.get_role_display(),
        ])

    response = _download("application/pdf", f"{audience}-contacts-{timezone.localdate()}.pdf")
    table = Table(rows, colWidths=[220, 280, 110, 100], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2563eb")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e2e8f0")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    title = f"MyteacherConnect contacts: {AUDIENCES[audience]} ({len(rows) - 1})"
    SimpleDocTemplate(response, pagesize=landscape(A4), title=title).build(
        [Paragraph(title, styles["Heading2"]), table]
    )
    return response


def _vcard_export(audience):
    """A file a phone can import straight into its contacts."""
    def clean(value):
        return " ".join(str(value).split()).replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;")

    cards = []
    for profile in _profiles(audience):
        phone = profile.phone_number.strip()
        if not phone:
            continue
        name = clean(_name(profile.user))
        cards += ["BEGIN:VCARD", "VERSION:3.0", f"N:;{name};;;", f"FN:{name}", f"TEL;TYPE=CELL:{clean(phone)}"]
        if profile.user.email:
            cards.append(f"EMAIL:{clean(profile.user.email)}")
        cards.append("END:VCARD")

    response = _download("text/vcard; charset=utf-8", f"{audience}-contacts-{timezone.localdate()}.vcf")
    response.write("\r\n".join(cards))
    return response


def _progress(campaign):
    totals = dict(campaign.deliveries.values_list("status").annotate(total=Count("id")))
    return {key: totals.get(key, 0) for key, _ in EmailDelivery.STATUS_CHOICES}


def _rows(campaign):
    return list(campaign.deliveries.order_by("id").values("name", "email", "status", "error"))


@admin_required
def email_campaign(request, campaign_id):
    campaign = get_object_or_404(EmailCampaign, pk=campaign_id)
    progress = _progress(campaign)
    return render(request, "dashboard/email_campaign.html", {
        "campaign": campaign,
        "progress": progress,
        "total": sum(progress.values()),
        "rows": _rows(campaign),
        "group_size": GROUP_SIZE,
        "batch_size": BATCH_SIZE,
        "pause_seconds": PAUSE_SECONDS,
    })


@admin_required
@require_POST
def send_campaign_batch(request, campaign_id):
    """Send the next few emails. The campaign page calls this until none are left."""
    campaign = get_object_or_404(EmailCampaign, pk=campaign_id)
    if request.POST.get("retry_failed"):
        campaign.deliveries.filter(status="failed").update(status="pending", error="")
        return redirect("admin_email_campaign", campaign_id=campaign.pk)

    for delivery in campaign.deliveries.filter(status="pending").order_by("id")[:BATCH_SIZE]:
        # Claim it first, so two open tabs cannot email the same person twice.
        if not EmailDelivery.objects.filter(pk=delivery.pk, status="pending").update(status="sending"):
            continue
        try:
            _send_one(campaign.subject, campaign.message, delivery.email, delivery.name)
        except Exception as exc:
            logger.warning("Campaign %s: could not email %s: %s", campaign.pk, delivery.email, exc)
            EmailDelivery.objects.filter(pk=delivery.pk).update(status="failed", error=str(exc)[:255])
        else:
            EmailDelivery.objects.filter(pk=delivery.pk).update(status="sent", sent_at=timezone.now())
    return JsonResponse({**_progress(campaign), "rows": _rows(campaign)})
