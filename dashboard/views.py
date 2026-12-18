import logging
import json
import urllib.parse
from accounts.models import UserProfile
from django.conf import settings
from django.http import JsonResponse
from django.contrib import messages
from django.core.paginator import Paginator
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.apps import apps
from accounts.decorators import admin_required
from tutors.models import Tutor
from bookings.models import Booking
from django.utils import timezone
from datetime import timedelta
from django.db.models import Avg, Sum, Count, Q
from payments import paystack
from payments.models import PaystackSetting, PayoutInstallment, SupportTicket
from payments.payouts import retry_payout
from payments.services import sync_due_installments

logger = logging.getLogger(__name__)



def home(request):
    base_featured_tutors = (
        Tutor.objects.select_related("user__user")
        .prefetch_related("subjects")
        .filter(is_publicly_visible=True, verification_status="approved")
        .annotate(avg_rating=Avg("tutor_reviews__rating"))
    )
    selected_featured_tutors = list(
        base_featured_tutors
        .filter(is_home_featured=True)
        .order_by("home_featured_order", "user__created_at", "id")[:3]
    )
    featured_tutors = selected_featured_tutors or list(
        base_featured_tutors
        .order_by("user__created_at", "id")[:3]
    )
    try:
        from accounts.models import HomepageStatsSetting
        config = HomepageStatsSetting.load()
        vt_offset = config.verified_tutors_offset
        lc_offset = config.lessons_completed_offset
        cc_offset = config.cities_covered_offset
        pj_offset = getattr(config, "parents_joined_offset", 1500)
    except Exception:
        vt_offset = 678
        lc_offset = 5000
        cc_offset = 793
        pj_offset = 1500

    verified_tutors_count = base_featured_tutors.count() + vt_offset
    completed_lessons_count = Booking.objects.filter(status="completed").count() + lc_offset
    cities_covered_count = (
        Tutor.objects.filter(is_publicly_visible=True, verification_status="approved")
        .exclude(location="")
        .values("location")
        .distinct()
        .count()
    ) + cc_offset
    parents_count = UserProfile.objects.filter(role=UserProfile.ROLE_STUDENT).count() + pj_offset

    from accounts.models import SuccessStory
    success_stories = list(
        SuccessStory.objects.filter(is_hidden=False)
        .select_related("user__profile__tutor_profile")
        .order_by("-created_at")[:6]
    )

    all_verified_tutors = list(
        Tutor.objects.select_related("user__user")
        .prefetch_related("subjects")
        .filter(is_publicly_visible=True, verification_status="approved")
        .order_by("user__user__first_name", "id")[:30]
    )

    return render(
        request,
        "home.html",
        {
            "featured_tutors": featured_tutors,
            "all_verified_tutors": all_verified_tutors,
            "verified_tutors_count": verified_tutors_count,
            "completed_lessons_count": completed_lessons_count,
            "cities_covered_count": cities_covered_count,
            "parents_count": parents_count,
            "success_stories": success_stories,
            "config": config,
        },
    )


@require_POST
def home_tutor_booking(request):
    parent_name = request.POST.get("parent_name", "").strip()
    phone_number = request.POST.get("phone_number", "").strip()
    email = request.POST.get("email", "").strip()
    student_level = request.POST.get("student_level", "").strip()
    subject = request.POST.get("subject", "").strip()
    learning_mode = request.POST.get("learning_mode", "home").strip()
    location = request.POST.get("location", "").strip()
    preferred_schedule = request.POST.get("preferred_schedule", "").strip()
    notes = request.POST.get("notes", "").strip()
    tutor_id = request.POST.get("tutor_id", "").strip()

    is_ajax = (
        request.headers.get("x-requested-with") == "XMLHttpRequest"
        or "application/json" in request.headers.get("Accept", "")
    )

    if not parent_name or not phone_number or not subject:
        error_msg = "Please provide your name, phone/WhatsApp number, and the subject needed."
        if is_ajax:
            return JsonResponse({"success": False, "error": error_msg}, status=400)
        messages.error(request, error_msg)
        return redirect(f"{reverse('home')}#tutor-booking-section")

    mode_labels = {
        "home": "Home Tutoring (In-Person)",
        "online": "1-on-1 Online Tutoring",
        "hybrid": "Hybrid (In-Person & Online)",
    }
    learning_mode_display = mode_labels.get(learning_mode, learning_mode.title())

    # Build WhatsApp formatted text for instant messaging
    formatted_wa_text = (
        f"Hello MyteacherConnect! I want to book a tutor:\n\n"
        f"• Parent / Guardian: {parent_name}\n"
        f"• Phone / WhatsApp: {phone_number}\n"
        f"• Student Level / Class: {student_level or 'Not specified'}\n"
        f"• Subject / Skill: {subject}\n"
        f"• Tutoring Mode: {learning_mode_display}\n"
        f"• Location / Area: {location or 'Not specified'}\n"
        f"• Preferred Schedule: {preferred_schedule or 'Flexible'}\n"
        f"• Learning Goals / Notes: {notes or 'None'}"
    )
    encoded_wa_msg = urllib.parse.quote(formatted_wa_text)
    whatsapp_url = f"https://wa.me/2349030057489?text={encoded_wa_msg}"

    # Try saving lead into IntroCallRequest if tutor or default tutor can be linked
    try:
        from tutors.models import Tutor as TutorModel, IntroCallRequest
        tutor = None
        if tutor_id:
            tutor = TutorModel.objects.filter(id=tutor_id).first()
        if not tutor:
            tutor = TutorModel.objects.filter(verification_status="approved", is_publicly_visible=True).first()

        user_profile = None
        if request.user.is_authenticated and hasattr(request.user, "profile"):
            user_profile = request.user.profile

        if tutor:
            full_notes = (
                f"[Landing Page Booking Form]\n"
                f"Subject: {subject}\n"
                f"Student Level: {student_level}\n"
                f"Mode: {learning_mode_display}\n"
                f"Location: {location}\n"
                f"Schedule: {preferred_schedule}\n"
                f"Notes: {notes}"
            )
            IntroCallRequest.objects.create(
                tutor=tutor,
                user=user_profile,
                student_name=parent_name,
                student_email=email,
                phone_number=phone_number,
                preferred_call_time=preferred_schedule or "ASAP",
                notes=full_notes,
                meeting_method="whatsapp",
            )
    except Exception as exc:
        logger.warning("Could not persist landing booking into IntroCallRequest: %s", exc)

    # Disptach Admin Email Notification
    try:
        from accounts.account_emails import get_admin_notification_emails
        from accounts.email_services import send_transactional_email
        admin_recipients = get_admin_notification_emails()
        if not admin_recipients:
            default_email = getattr(settings, "DEFAULT_FROM_EMAIL", "support@myteacherconnect.org")
            admin_recipients = [(default_email, "Support Team")]

        admin_subject = f"🎯 [New Tutor Booking Lead] {parent_name} needs {subject} ({location or 'Nigeria'})"
        clean_client_phone = phone_number.replace("+", "").replace(" ", "").replace("-", "")
        admin_body_html = f"""
        <div style="font-family: Arial, sans-serif; line-height: 1.6; color: #0f172a; max-width: 600px; margin: 0 auto; padding: 24px; border: 1px solid #e2e8f0; border-radius: 16px;">
          <div style="text-align: center; margin-bottom: 20px;">
            <span style="background: #25D366; color: #ffffff; font-weight: bold; font-size: 13px; padding: 6px 16px; border-radius: 99px; text-transform: uppercase;">
              New Landing Page Tutor Booking
            </span>
          </div>
          <h2 style="color: #2563eb; margin-top: 0;">New Tutor Booking Request from Homepage</h2>
          <p>A prospective client just filled out the tutor booking form on the homepage landing page:</p>
          
          <table style="width: 100%; border-collapse: collapse; margin: 20px 0; background: #f8fafc; border-radius: 12px; overflow: hidden;">
            <tr><td style="padding: 10px 14px; font-weight: bold; border-bottom: 1px solid #e2e8f0; width: 35%;">Parent / Client:</td><td style="padding: 10px 14px; border-bottom: 1px solid #e2e8f0;">{parent_name}</td></tr>
            <tr><td style="padding: 10px 14px; font-weight: bold; border-bottom: 1px solid #e2e8f0;">Phone / WhatsApp:</td><td style="padding: 10px 14px; border-bottom: 1px solid #e2e8f0;"><a href="https://wa.me/{clean_client_phone}" style="color: #25D366; font-weight: bold;">{phone_number}</a></td></tr>
            <tr><td style="padding: 10px 14px; font-weight: bold; border-bottom: 1px solid #e2e8f0;">Email:</td><td style="padding: 10px 14px; border-bottom: 1px solid #e2e8f0;">{email or 'Not provided'}</td></tr>
            <tr><td style="padding: 10px 14px; font-weight: bold; border-bottom: 1px solid #e2e8f0;">Student Level:</td><td style="padding: 10px 14px; border-bottom: 1px solid #e2e8f0;">{student_level or 'Not specified'}</td></tr>
            <tr><td style="padding: 10px 14px; font-weight: bold; border-bottom: 1px solid #e2e8f0;">Subject(s):</td><td style="padding: 10px 14px; border-bottom: 1px solid #e2e8f0; color: #2563eb; font-weight: bold;">{subject}</td></tr>
            <tr><td style="padding: 10px 14px; font-weight: bold; border-bottom: 1px solid #e2e8f0;">Tutoring Mode:</td><td style="padding: 10px 14px; border-bottom: 1px solid #e2e8f0;">{learning_mode_display}</td></tr>
            <tr><td style="padding: 10px 14px; font-weight: bold; border-bottom: 1px solid #e2e8f0;">Location:</td><td style="padding: 10px 14px; border-bottom: 1px solid #e2e8f0;">{location or 'Not specified'}</td></tr>
            <tr><td style="padding: 10px 14px; font-weight: bold; border-bottom: 1px solid #e2e8f0;">Preferred Schedule:</td><td style="padding: 10px 14px; border-bottom: 1px solid #e2e8f0;">{preferred_schedule or 'Flexible'}</td></tr>
            <tr><td style="padding: 10px 14px; font-weight: bold;">Notes / Goals:</td><td style="padding: 10px 14px;">{notes or 'None'}</td></tr>
          </table>

          <div style="text-align: center; margin: 24px 0;">
            <a href="https://wa.me/{clean_client_phone}?text=Hello%20{urllib.parse.quote(parent_name)}%2C%20thank%20you%20for%20contacting%20MyteacherConnect%20regarding%20a%20tutor%20for%20{urllib.parse.quote(subject)}." style="background: #25D366; color: #ffffff; padding: 12px 24px; text-decoration: none; border-radius: 99px; font-weight: bold; display: inline-block;">
              💬 Chat with Client on WhatsApp
            </a>
          </div>
          <p style="font-size: 12px; color: #64748b; text-align: center;">MyteacherConnect Automated Lead Dispatch</p>
        </div>
        """
        admin_body_text = (
            f"New Tutor Booking Lead from Homepage!\n\n"
            f"Parent: {parent_name}\n"
            f"Phone / WhatsApp: {phone_number}\n"
            f"Email: {email or 'None'}\n"
            f"Level: {student_level}\n"
            f"Subject: {subject}\n"
            f"Mode: {learning_mode_display}\n"
            f"Location: {location}\n"
            f"Schedule: {preferred_schedule}\n"
            f"Notes: {notes}\n"
        )
        for admin_email, admin_name in admin_recipients:
            if admin_email and "@" in admin_email:
                send_transactional_email(
                    to_email=admin_email,
                    to_name=admin_name,
                    subject=admin_subject,
                    html_body=admin_body_html,
                    text_body=admin_body_text,
                )
    except Exception as exc:
        logger.warning("Could not dispatch admin lead email: %s", exc)

    # If client entered email, send confirmation to client
    if email and "@" in email:
        try:
            client_subject = "We received your Tutor Booking Request - MyteacherConnect"
            client_body_html = f"""
            <div style="font-family: Arial, sans-serif; line-height: 1.6; color: #0f172a; max-width: 600px; margin: 0 auto; padding: 24px; border: 1px solid #e2e8f0; border-radius: 16px;">
              <h2 style="color: #2563eb;">Hello {parent_name},</h2>
              <p>Thank you for requesting a tutor on <strong>MyteacherConnect</strong>! We have received your request for <strong>{subject}</strong> ({learning_mode_display}).</p>
              <p>Our tutor coordination team is actively reviewing your requirements to match you with the best-fit, verified tutor near {location or 'you'}.</p>
              
              <div style="background: #f0fdf4; border: 1px solid #bbf7d0; border-radius: 12px; padding: 18px; margin: 20px 0;">
                <p style="margin: 0 0 10px; font-weight: bold; color: #166534;">Want instant assistance or have urgent questions?</p>
                <p style="margin: 0 0 14px; font-size: 14px; color: #166534;">Chat directly with our official tutor coordinator on WhatsApp: <strong>+234 903 005 7489</strong>.</p>
                <a href="{whatsapp_url}" style="background: #25D366; color: #ffffff; padding: 10px 20px; text-decoration: none; border-radius: 99px; font-weight: bold; display: inline-block;">
                  💬 Open WhatsApp Chat Now
                </a>
              </div>

              <p>Best regards,<br><strong>MyteacherConnect Support Team</strong><br>WhatsApp: +234 903 005 7489<br>Email: support@myteacherconnect.org</p>
            </div>
            """
            client_body_text = (
                f"Hello {parent_name},\n\n"
                f"We received your tutor request for {subject} on MyteacherConnect.\n"
                f"Our team will match you with a verified tutor shortly.\n\n"
                f"Need fast assistance? WhatsApp our support line at +234 903 005 7489: {whatsapp_url}\n\n"
                f"Thank you,\nMyteacherConnect Team"
            )
            from accounts.email_services import send_transactional_email
            send_transactional_email(
                to_email=email,
                to_name=parent_name,
                subject=client_subject,
                html_body=client_body_html,
                text_body=client_body_text,
            )
        except Exception as exc:
            logger.warning("Could not send client booking confirmation email: %s", exc)

    if is_ajax:
        return JsonResponse({
            "success": True,
            "message": f"Thank you {parent_name}! Your booking request for {subject} has been received. Our team will contact you shortly.",
            "whatsapp_url": whatsapp_url,
            "formatted_message": formatted_wa_text,
            "parent_name": parent_name,
            "subject": subject,
        })

    messages.success(request, f"Thank you {parent_name}! Your booking request for {subject} has been received. Click below to chat directly with us on WhatsApp for instant confirmation.")
    return redirect(f"{reverse('home')}?booking_success=1&subject={urllib.parse.quote(subject)}#tutor-booking-section")


def _available_home_tutors():
    return (
        Tutor.objects.select_related("user__user")
        .prefetch_related("subjects")
        .filter(is_publicly_visible=True, verification_status="approved")
        .annotate(avg_rating=Avg("tutor_reviews__rating"))
        .order_by("-is_home_featured", "home_featured_order", "user__created_at", "id")
    )


def about(request):
    return render(request, "about.html")


def contact(request):
    if request.method == "POST":
        name = request.POST.get("name")
        email = request.POST.get("email")
        message = request.POST.get("message")
        return render(request, "contact.html", {"success": True, "name": name})
    return render(request, "contact.html")


@admin_required
def admin_dashboard(request):
    try:
        from bookings.models import Booking
        Booking.cleanup_expired_pending()
    except Exception:
        pass
    total_tutors = UserProfile.objects.filter(role=UserProfile.ROLE_TUTOR).count()
    total_students = UserProfile.objects.filter(role=UserProfile.ROLE_STUDENT).count()

    total_bookings = 0
    total_revenue = "0.00"
    total_commission = "0.00"
    total_tutor_payout = "0.00"

    Booking = None
    Payment = None
    try:
        Booking = apps.get_model("bookings", "Booking")
        total_bookings = Booking.objects.count()
    except (LookupError, AttributeError):
        pass

    try:
        Payment = apps.get_model("payments", "Payment")
        from django.db.models import Sum
        received_amount = Payment.objects.filter(
            payment_status__in=["paid", "released"]
        ).aggregate(Sum("amount"))["amount__sum"] or 0
        total_revenue = f"{float(received_amount):,.2f}"
        total_commission = f"{float(received_amount) * 0.20:,.2f}"
        total_tutor_payout = f"{float(received_amount) * 0.80:,.2f}"
    except (LookupError, AttributeError, ValueError):
        pass

    today = timezone.now().date()
    last_7_days = [today - timedelta(days=i) for i in range(6, -1, -1)]
    day_labels = [d.strftime("%a") for d in last_7_days]

    user_growth = []
    booking_growth = []
    revenue_growth = []

    for d in last_7_days:
        day_start = timezone.make_aware(timezone.datetime.combine(d, timezone.datetime.min.time()))
        day_end = day_start + timedelta(days=1)
        user_growth.append(UserProfile.objects.filter(created_at__gte=day_start, created_at__lt=day_end).count())
        if Booking:
            booking_growth.append(Booking.objects.filter(created_at__gte=day_start, created_at__lt=day_end).count())
        else:
            booking_growth.append(0)
        if Payment:
            day_revenue = Payment.objects.filter(created_at__gte=day_start, created_at__lt=day_end, payment_status__in=["paid", "released"]).aggregate(Sum("amount"))["amount__sum"] or 0
            revenue_growth.append(float(day_revenue))
        else:
            revenue_growth.append(0.0)

    booking_status_counts = {
        "completed": 0,
        "accepted": 0,
        "pending": 0,
        "cancelled": 0,
    }
    if Booking:
        qs = Booking.objects.values("status").annotate(c=Count("id"))
        for row in qs:
            booking_status_counts[row["status"]] = row["c"]

    top_tutors = []
    if Payment:
        try:
            payout_rows = (
                Payment.objects
                .filter(payment_status__in=["paid", "released"])
                .values("booking__tutor")
                .annotate(total_payout=Sum("tutor_payout"), sessions=Count("id"))
                .order_by("-total_payout")[:2]
            )
            tutor_ids = [r["booking__tutor"] for r in payout_rows if r["booking__tutor"]]
            tutor_map = {
                t.id: t
                for t in Tutor.objects.filter(id__in=tutor_ids).select_related("user__user")
            }
            for r in payout_rows:
                t = tutor_map.get(r["booking__tutor"])
                if not t:
                    continue
                top_tutors.append({
                    "name": t.get_full_name or t.username,
                    "photo": t.profile_photo,
                    "payout": float(r["total_payout"]),
                    "sessions": r["sessions"],
                })
        except (LookupError, AttributeError, TypeError):
            pass

    recent_activities = []

    for profile in UserProfile.objects.select_related("user").order_by("-created_at")[:10]:
        recent_activities.append({
            "timestamp": profile.created_at,
            "text": f"New account registered: {profile.user.get_full_name() or profile.user.username} ({profile.get_role_display()})",
            "icon": "fa-user-plus",
            "color": "#2563eb",
            "bg": "#eff6ff",
        })

    if Booking:
        for b in Booking.objects.select_related("student__user", "tutor__user").order_by("-created_at")[:10]:
            recent_activities.append({
                "timestamp": b.created_at,
                "text": f"Booking {b.status} — {b.student.user.get_full_name() or b.student.user.username} with {b.tutor.user.user.get_full_name() or b.tutor.user.user.username}",
                "icon": "fa-calendar-check",
                "color": "#16a34a" if b.status == "completed" else "#f59e0b" if b.status == "accepted" else "#ef4444" if b.status == "cancelled" else "#64748b",
                "bg": "#dcfce7" if b.status == "completed" else "#fef3c7" if b.status == "accepted" else "#fef2f2" if b.status == "cancelled" else "#f1f5f9",
            })

    if Payment:
        for p in Payment.objects.select_related("booking__student__user").order_by("-created_at")[:10]:
            recent_activities.append({
                "timestamp": p.created_at,
                "text": f"Payment {p.payment_status} — ₦{float(p.amount):,.2f} from {p.booking.student.user.get_full_name() or p.booking.student.user.username}",
                "icon": "fa-money-bill-wave",
                "color": "#16a34a" if p.payment_status == "paid" else "#ef4444" if p.payment_status == "failed" else "#f59e0b",
                "bg": "#dcfce7" if p.payment_status == "paid" else "#fef2f2" if p.payment_status == "failed" else "#fef3c7",
            })

    ChatSession = None
    try:
        ChatSession = apps.get_model("Chat", "ChatSession")
    except (LookupError, AttributeError):
        pass
    if ChatSession:
        for c in ChatSession.objects.select_related("student", "tutor").order_by("-created_at")[:10]:
            recent_activities.append({
                "timestamp": c.created_at,
                "text": f"Chat started between {c.student.username} and {c.tutor.username}",
                "icon": "fa-comments",
                "color": "#8b5cf6",
                "bg": "#f3e8ff",
            })

    try:
        IntroCallRequest = apps.get_model("tutors", "IntroCallRequest")
        for req in IntroCallRequest.objects.select_related("tutor__user__user").order_by("-created_at")[:10]:
            recent_activities.append({
                "timestamp": req.created_at,
                "text": f"Tutor Request — {req.student_name} requested {req.tutor.get_full_name}",
                "icon": "fa-paper-plane",
                "color": "#0284c7",
                "bg": "#e0f2fe",
            })
    except (LookupError, AttributeError):
        pass

    recent_activities.sort(key=lambda x: x["timestamp"], reverse=True)
    recent_activities = recent_activities[:20]

    metrics = {
        "total_tutors": total_tutors,
        "total_students": total_students,
        "total_bookings": total_bookings,
        "total_revenue": total_revenue,
        "total_commission": total_commission,
        "total_tutor_payout": total_tutor_payout,
    }
    context = {
        "metrics": metrics,
        "today": today,
        "chart_labels": json.dumps(day_labels),
        "user_growth": json.dumps(user_growth),
        "booking_growth": json.dumps(booking_growth),
        "revenue_growth": json.dumps(revenue_growth),
        "booking_status_counts": booking_status_counts,
        "recent_activities": recent_activities,
        "top_tutors": top_tutors,
    }
    return render(request, "dashboard/admin_dashboard.html", context)


@admin_required
def homepage_tutors(request):
    if request.method == "POST":
        selected_ids = request.POST.getlist("featured_tutor_ids")[:3]
        valid_tutors = Tutor.objects.filter(
            id__in=selected_ids,
            is_publicly_visible=True,
            verification_status="approved",
        )
        tutor_map = {str(tutor.id): tutor for tutor in valid_tutors}

        Tutor.objects.update(is_home_featured=False, home_featured_order=0)
        saved_count = 0
        for position, tutor_id in enumerate(selected_ids, start=1):
            tutor = tutor_map.get(tutor_id)
            if tutor:
                tutor.is_home_featured = True
                tutor.home_featured_order = position
                tutor.save(update_fields=["is_home_featured", "home_featured_order"])
                saved_count += 1

        if saved_count:
            suffix = "s" if saved_count != 1 else ""
            messages.success(request, f"Homepage tutors updated. {saved_count} tutor{suffix} selected.")
        else:
            messages.warning(request, "No approved tutors were selected for the homepage.")
        return redirect("admin_homepage_tutors")

    return render(
        request,
        "dashboard/homepage_tutors.html",
        {"available_home_tutors": _available_home_tutors()},
    )


@admin_required
def export_weekly_report(request):
    import csv
    import io
    from django.db.models import Sum, Count, Q
    from django.http import HttpResponse

    today = timezone.now().date()
    week_start = today - timedelta(days=6)
    last_7_days = [today - timedelta(days=i) for i in range(6, -1, -1)]

    Booking = Payment = None
    try:
        Booking = apps.get_model("bookings", "Booking")
    except (LookupError, AttributeError):
        pass
    try:
        Payment = apps.get_model("payments", "Payment")
    except (LookupError, AttributeError):
        pass

    total_tutors = UserProfile.objects.filter(role=UserProfile.ROLE_TUTOR).count()
    total_students = UserProfile.objects.filter(role=UserProfile.ROLE_STUDENT).count()
    total_bookings = Booking.objects.count() if Booking else 0

    total_collected = 0.0
    total_commission = 0.0
    total_payout = 0.0
    received_amount = 0.0
    if Payment:
        received = Payment.objects.filter(payment_status__in=["paid", "released"])
        received_amount = float(received.aggregate(Sum("amount"))["amount__sum"] or 0)
        total_collected = received_amount
        total_commission = total_collected * 0.20
        total_payout = float(received.filter(payment_status="released").aggregate(Sum("tutor_payout"))["tutor_payout__sum"] or 0)

    day_revenue = []
    for d in last_7_days:
        day_start = timezone.make_aware(timezone.datetime.combine(d, timezone.datetime.min.time()))
        day_end = day_start + timedelta(days=1)
        if Payment:
            rev = float(Payment.objects.filter(created_at__gte=day_start, created_at__lt=day_end, payment_status__in=["paid", "released"]).aggregate(Sum("amount"))["amount__sum"] or 0)
        else:
            rev = 0.0
        day_revenue.append((d.strftime("%a, %b %d"), rev))

    booking_status_counts = {"completed": 0, "accepted": 0, "pending": 0, "cancelled": 0}
    if Booking:
        for row in Booking.objects.values("status").annotate(c=Count("id")):
            booking_status_counts[row["status"]] = row["c"]

    top_tutors = []
    if Payment:
        try:
            payout_rows = (
                Payment.objects
                .filter(payment_status__in=["paid", "released"])
                .values("booking__tutor")
                .annotate(total_payout=Sum("tutor_payout"), sessions=Count("id"))
                .order_by("-total_payout")[:5]
            )
            tutor_ids = [r["booking__tutor"] for r in payout_rows if r["booking__tutor"]]
            tutor_map = {
                t.id: t
                for t in Tutor.objects.filter(id__in=tutor_ids).select_related("user__user")
            }
            for r in payout_rows:
                t = tutor_map.get(r["booking__tutor"])
                if not t:
                    continue
                name = ""
                if callable(getattr(t, "get_full_name", None)):
                    name = t.get_full_name()
                if not name and callable(getattr(t, "username", None)):
                    name = t.username()
                if not name and hasattr(t, "user") and t.user:
                    if hasattr(t.user, "user") and t.user.user:
                        name = t.user.user.get_full_name() or t.user.user.username
                if not name:
                    name = f"Tutor #{t.id}"
                top_tutors.append((name, int(r.get("sessions") or 0), float(r.get("total_payout") or 0)))
        except (LookupError, AttributeError, TypeError, Exception) as exc:
            logger.warning("Error getting top tutors for weekly report: %s", exc)

    def generate_csv():
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="weekly_report_{today.strftime("%Y-%m-%d")}.csv"'
        writer = csv.writer(response)
        writer.writerow(["MYTEACHERCONNECT WEEKLY PLATFORM REPORT"])
        writer.writerow([f"Period: {week_start.strftime('%b %d, %Y')} to {today.strftime('%b %d, %Y')}"])
        writer.writerow([f"Generated On: {timezone.now().strftime('%Y-%m-%d %H:%M')}"])
        writer.writerow([])
        writer.writerow(["KEY METRICS", "VALUE"])
        writer.writerow(["Total Tutors", total_tutors])
        writer.writerow(["Total Students", total_students])
        writer.writerow(["Total Bookings", total_bookings])
        writer.writerow(["Revenue Collected", f"NGN {total_collected:,.2f}"])
        writer.writerow(["Platform Commission", f"NGN {total_commission:,.2f}"])
        writer.writerow(["Tutor Payouts", f"NGN {total_payout:,.2f}"])
        writer.writerow([])
        writer.writerow(["REVENUE - LAST 7 DAYS"])
        writer.writerow(["Day", "Revenue (NGN)"])
        for day, rev in day_revenue:
            writer.writerow([day, f"{rev:,.2f}"])
        writer.writerow(["Total", f"{sum(r for _, r in day_revenue):,.2f}"])
        writer.writerow([])
        writer.writerow(["BOOKING STATUS"])
        writer.writerow(["Status", "Count"])
        for status in ["completed", "accepted", "pending", "cancelled"]:
            writer.writerow([status.title(), booking_status_counts.get(status, 0)])
        writer.writerow([])
        writer.writerow(["TOP TUTORS BY PAYOUT"])
        writer.writerow(["Tutor", "Sessions", "Payout (NGN)"])
        if top_tutors:
            for name, sessions, payout in top_tutors:
                writer.writerow([name, sessions, f"{payout:,.2f}"])
        else:
            writer.writerow(["No payouts recorded yet", "0", "0.00"])
        return response

    if request.GET.get("format", "").strip().lower() == "csv":
        return generate_csv()

    # Try generating PDF via ReportLab; gracefully fall back to CSV if missing or error occurs
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib import colors
        from reportlab.lib.units import mm
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.enums import TA_CENTER, TA_LEFT
        from reportlab.platypus import (
            SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable,
        )

        naira = lambda v: "₦{:,.2f}".format(v)

        styles = getSampleStyleSheet()
        brand = colors.HexColor("#2563eb")
        dark = colors.HexColor("#0f172a")
        muted = colors.HexColor("#64748b")
        line = colors.HexColor("#e2e8f0")

        title_style = ParagraphStyle("TitleX", parent=styles["Title"], textColor=dark, fontSize=22, spaceAfter=2)
        sub_style = ParagraphStyle("Sub", parent=styles["Normal"], textColor=muted, fontSize=10, alignment=TA_CENTER)
        h_style = ParagraphStyle("H", parent=styles["Heading2"], textColor=brand, fontSize=13, spaceBefore=14, spaceAfter=6)
        cell_style = ParagraphStyle("Cell", parent=styles["Normal"], fontSize=9.5, textColor=dark)
        cell_muted = ParagraphStyle("CellM", parent=styles["Normal"], fontSize=9.5, textColor=muted)
        cell_header = ParagraphStyle("CellH", parent=styles["Normal"], fontSize=9.5, textColor=colors.white, fontName="Helvetica-Bold")
        label_style = ParagraphStyle("Label", parent=styles["Normal"], fontSize=9, textColor=muted, alignment=TA_CENTER)
        value_style = ParagraphStyle("Value", parent=styles["Normal"], fontSize=15, textColor=dark, alignment=TA_CENTER, leading=18)

        buffer = io.BytesIO()
        doc = SimpleDocTemplate(
            buffer, pagesize=A4,
            leftMargin=18 * mm, rightMargin=18 * mm, topMargin=18 * mm, bottomMargin=18 * mm,
            title="Myteacherconnect Weekly Report",
        )
        elems = []

        elems.append(Paragraph("Myteacherconnect", title_style))
        elems.append(Paragraph("Weekly Platform Report &nbsp;|&nbsp; {} – {}".format(
            week_start.strftime("%b %d, %Y"), today.strftime("%b %d, %Y")), sub_style))
        elems.append(Spacer(1, 6))
        elems.append(HRFlowable(width="100%", thickness=1.2, color=brand))
        elems.append(Spacer(1, 12))

        metrics = [
            ("Total Tutors", str(total_tutors)),
            ("Total Students", str(total_students)),
            ("Total Bookings", str(total_bookings)),
            ("Revenue Collected", naira(total_collected)),
            ("Platform Commission", naira(total_commission)),
            ("Tutor Payouts", naira(total_payout)),
        ]
        metric_cells = []
        for label, value in metrics:
            inner = [Paragraph(label, label_style), Paragraph(value, value_style)]
            metric_cells.append(inner)
        metric_rows = [metric_cells[i:i + 3] for i in range(0, len(metric_cells), 3)]
        metric_table = Table(metric_rows, colWidths=[58 * mm] * 3)
        metric_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f8fafc")),
            ("BOX", (0, 0), (-1, -1), 0.5, line),
            ("INNERGRID", (0, 0), (-1, -1), 0.5, line),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 10),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
        ]))
        elems.append(metric_table)

        elems.append(Paragraph("Revenue — Last 7 Days", h_style))
        rev_data = [[Paragraph("Day", cell_header), Paragraph("Revenue", cell_header)]]
        for day, rev in day_revenue:
            rev_data.append([Paragraph(day, cell_style), Paragraph(naira(rev), cell_style)])
        rev_data.append([Paragraph("Total", cell_style), Paragraph(naira(sum(r for _, r in day_revenue)), cell_style)])
        rev_table = Table(rev_data, colWidths=[120 * mm, 54 * mm])
        rev_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), brand),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.5, line),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#eff6ff")),
        ]))
        elems.append(rev_table)

        elems.append(Paragraph("Booking Status", h_style))
        status_data = [[Paragraph("Status", cell_header), Paragraph("Count", cell_header)]]
        for status in ["completed", "accepted", "pending", "cancelled"]:
            status_data.append([Paragraph(status.title(), cell_style), Paragraph(str(booking_status_counts.get(status, 0)), cell_style)])
        status_table = Table(status_data, colWidths=[120 * mm, 54 * mm])
        status_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), brand),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.5, line),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]))
        elems.append(status_table)

        elems.append(Paragraph("Top Tutors by Payout", h_style))
        if top_tutors:
            tutor_data = [[Paragraph("Tutor", cell_header), Paragraph("Sessions", cell_header), Paragraph("Payout", cell_header)]]
            for name, sessions, payout in top_tutors:
                tutor_data.append([Paragraph(name, cell_style), Paragraph(str(sessions), cell_style), Paragraph(naira(payout), cell_style)])
            tutor_table = Table(tutor_data, colWidths=[108 * mm, 33 * mm, 33 * mm])
            tutor_table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), brand),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("GRID", (0, 0), (-1, -1), 0.5, line),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]))
            elems.append(tutor_table)
        else:
            elems.append(Paragraph("No payouts recorded yet.", cell_muted))

        elems.append(Spacer(1, 16))
        elems.append(HRFlowable(width="100%", thickness=0.6, color=line))
        elems.append(Paragraph(
            "Generated on {} by Myteacherconnect Admin Console.".format(timezone.now().strftime("%Y-%m-%d %H:%M")),
            cell_muted))

        doc.build(elems)
        pdf_content = buffer.getvalue()
        buffer.close()

        response = HttpResponse(pdf_content, content_type="application/pdf")
        response["Content-Disposition"] = 'attachment; filename="weekly_report_{}.pdf"'.format(today.strftime("%Y-%m-%d"))
        return response

    except (ImportError, ModuleNotFoundError) as exc:
        logger.warning("ReportLab package not found (%s). Returning CSV report fallback.", exc)
        return generate_csv()
    except Exception as exc:
        logger.exception("Unexpected error building PDF report: %s. Returning CSV report fallback.", exc)
        return generate_csv()


@admin_required
def verifications(request):
    action = request.POST.get("action")
    profile_id = request.POST.get("profile_id")
    if request.method == "POST" and action and profile_id:
        try:
            profile = UserProfile.objects.get(pk=profile_id)
            tutor_obj = Tutor.objects.filter(user=profile).first()

            if action == "approve":
                profile.is_verified = True
                profile.save(update_fields=["is_verified"])
                if tutor_obj:
                    tutor_obj.verification_status = "approved"
                    tutor_obj.save(update_fields=["verification_status"])
                    tutor_obj.documents.update(verification_status="approved")
                messages.success(request, f"Tutor {profile.user.get_full_name() or profile.user.username} has been approved.")

            elif action == "reject":
                if tutor_obj:
                    tutor_obj.verification_status = "rejected"
                    tutor_obj.save(update_fields=["verification_status"])
                    tutor_obj.documents.update(verification_status="rejected")
                messages.warning(request, f"Tutor {profile.user.get_full_name() or profile.user.username} set to rejected/incomplete.")

            elif action == "send_missing_email":
                if tutor_obj:
                    missing_items = tutor_obj.missing_profile_fields
                    if missing_items:
                        missing_text = "\n- ".join([""] + missing_items)
                        tutor_email = profile.user.email
                        tutor_name = profile.user.get_full_name() or profile.user.username
                        subject = "Action Required: Complete Your Tutor Profile on MyteacherConnect"
                        try:
                            profile_url = request.build_absolute_uri(reverse("tutor_profile"))
                        except Exception:
                            site_url = getattr(settings, "SITE_URL", "https://myteacherconnect.org").rstrip("/")
                            profile_url = f"{site_url}/tutor/profile/"
                        html_body = f"""
                            <div style="font-family: Arial, sans-serif; line-height: 1.6; color: #1e293b; max-width: 600px; margin: 0 auto; padding: 20px;">
                              <h2 style="color: #2563eb;">Complete Your Tutor Profile</h2>
                              <p>Hello <strong>{tutor_name}</strong>,</p>
                              <p>We reviewed your tutor application on <strong>MyteacherConnect</strong>. To complete your verification, please log in and update the following missing items:</p>
                              <ul style="background: #f8fafc; padding: 16px 24px; border-radius: 8px; border: 1px solid #e2e8f0;">
                                {''.join(f'<li style="margin-bottom: 6px; font-weight: bold;">{item}</li>' for item in missing_items)}
                              </ul>
                              <p><a href="{profile_url}" style="background: #2563eb; color: #ffffff; padding: 10px 20px; text-decoration: none; border-radius: 6px; display: inline-block; font-weight: bold;">Update Profile Now</a></p>
                              <p>Thank you,<br><strong>MyteacherConnect Admin Team</strong></p>
                            </div>
                        """
                        text_body = f"Hello {tutor_name},\n\nPlease complete the following missing items on your MyteacherConnect tutor profile:{missing_text}\n\nLink: {profile_url}\n\nThank you,\nMyteacherConnect Admin Team"
                        try:
                            from accounts.email_services import send_transactional_email
                            send_transactional_email(
                                to_email=tutor_email,
                                to_name=tutor_name,
                                subject=subject,
                                html_body=html_body,
                                text_body=text_body,
                            )
                            messages.success(request, f"Verification reminder email successfully sent to {tutor_email}.")
                        except Exception as exc:
                            logger.exception("Failed to send verification reminder email to %s", tutor_email)
                            messages.error(request, f"Could not send email to {tutor_email}: {exc}")
                    else:
                        messages.info(request, f"Tutor {profile.user.get_full_name() or profile.user.username} has no missing items.")
        except UserProfile.DoesNotExist:
            pass

    status_filter = request.GET.get("status", "pending").strip()
    base_qs = (
        Tutor.objects
        .select_related("user__user")
        .prefetch_related("documents", "subjects", "course_offers")
        .order_by("-user__created_at")
    )

    if status_filter == "pending":
        tutors_qs = base_qs.filter(verification_status="pending")
    elif status_filter == "approved":
        tutors_qs = base_qs.filter(verification_status="approved")
    elif status_filter == "rejected":
        tutors_qs = base_qs.filter(verification_status="rejected")
    else:
        tutors_qs = base_qs

    status_counts = {
        "pending": base_qs.filter(verification_status="pending").count(),
        "approved": base_qs.filter(verification_status="approved").count(),
        "rejected": base_qs.filter(verification_status="rejected").count(),
        "all": base_qs.count(),
    }

    return render(
        request,
        "dashboard/verifications.html",
        {
            "pending_tutors": tutors_qs,
            "status_filter": status_filter,
            "status_counts": status_counts,
        },
    )


@admin_required
def users(request):
    action = request.POST.get("action")
    user_id = request.POST.get("user_id")
    if request.method == "POST" and action and user_id:
        try:
            profile = UserProfile.objects.get(pk=user_id)
            if action == "toggle_verify":
                profile.is_verified = not profile.is_verified
                profile.save()
                Tutor = apps.get_model("tutors", "Tutor")
                tutor_obj = Tutor.objects.filter(user=profile).first()
                if tutor_obj:
                    if profile.is_verified:
                        tutor_obj.verification_status = "approved"
                        tutor_obj.documents.update(verification_status="approved")
                    else:
                        tutor_obj.verification_status = "rejected"
                        tutor_obj.documents.update(verification_status="rejected")
                    tutor_obj.save(update_fields=["verification_status"])
            elif action == "delete":
                profile.user.delete()
        except UserProfile.DoesNotExist:
            pass

    query = request.GET.get("q", "").strip()
    role_filter = request.GET.get("role", "all").strip().lower()

    all_users_qs = UserProfile.objects.select_related("user").all()
    role_counts = {
        "all": all_users_qs.count(),
        "tutor": all_users_qs.filter(role=UserProfile.ROLE_TUTOR).count(),
        "student": all_users_qs.filter(role=UserProfile.ROLE_STUDENT).count(),
        "admin": all_users_qs.filter(role=UserProfile.ROLE_ADMIN).count(),
    }

    user_qs = all_users_qs.order_by("-created_at")
    if role_filter in ["tutor", "student", "admin"]:
        user_qs = user_qs.filter(role=role_filter)
    else:
        role_filter = "all"

    if query:
        user_qs = user_qs.filter(
            Q(user__username__icontains=query)
            | Q(user__email__icontains=query)
            | Q(user__first_name__icontains=query)
            | Q(user__last_name__icontains=query)
            | Q(phone_number__icontains=query)
        )

    paginator = Paginator(user_qs, 15)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    return render(
        request,
        "dashboard/users.html",
        {
            "user_list": page_obj.object_list,
            "page_obj": page_obj,
            "paginator": paginator,
            "query": query,
            "role_filter": role_filter,
            "role_counts": role_counts,
        },
    )


@admin_required
def bookings(request):
    Booking = None
    try:
        Booking = apps.get_model("bookings", "Booking")
    except (LookupError, AttributeError):
        pass

    booking_list = []
    status_counts = {
        "pending": 0,
        "accepted": 0,
        "completed": 0,
        "cancelled": 0,
    }
    total_value = 0.0

    if Booking:
        try:
            base_qs = Booking.objects.select_related(
                "student__user", "tutor__user__user"
            ).order_by("-created_at")

            # Summary metrics are computed over ALL bookings, not just the current page
            status_rows = Booking.objects.values("status").annotate(c=Count("id"))
            for row in status_rows:
                status_counts[row["status"]] = row["c"]
            total_value = float(
                base_qs.exclude(status="cancelled").aggregate(Sum("amount"))["amount__sum"] or 0
            )

            status_filter = request.GET.get("status", "").strip()
            qs = base_qs
            if status_filter in status_counts:
                qs = qs.filter(status=status_filter)

            paginator = Paginator(qs, 10)
            page_number = request.GET.get("page")
            page_obj = paginator.get_page(page_number)

            for b in page_obj.object_list:
                booking_list.append({
                    "id": b.id,
                    "student": b.student.user.get_full_name if b.student and b.student.user else (b.student.user.username if b.student and b.student.user else "-"),
                    "student_email": b.student.user.email if b.student and b.student.user else "",
                    "tutor": b.tutor.get_full_name if b.tutor else (b.tutor.username if b.tutor else "-"),
                    "tutor_photo": b.tutor.profile_photo if b.tutor else "",
                    "booking_date": b.booking_date,
                    "lesson_time": b.lesson_time,
                    "amount": float(b.amount),
                    "status": b.status,
                    "note": b.lesson_note,
                    "created_at": b.created_at,
                })
        except (LookupError, AttributeError, TypeError):
            pass

    context = {
        "booking_list": booking_list,
        "status_counts": status_counts,
        "total_value": total_value,
        "active_filter": request.GET.get("status", ""),
        "paginator": paginator,
        "page_obj": page_obj,
    }
    return render(request, "dashboard/bookings.html", context)


@admin_required
def support(request):
    sync_due_installments()

    if request.method == "POST":
        ticket_id = request.POST.get("ticket_id")
        action = request.POST.get("action")
        admin_note = request.POST.get("admin_note", "").strip()
        ticket = SupportTicket.objects.select_related("installment__payment").filter(pk=ticket_id).first()

        if not ticket:
            messages.error(request, "Support ticket not found.")
            return redirect("admin_support")

        installment = ticket.installment
        if admin_note:
            ticket.admin_note = admin_note

        if (
            installment
            and action in ("refund", "block_tutor_and_credit_student")
            and (
                installment.money_is_committed
                or installment.status in (PayoutInstallment.STATUS_REFUNDED, PayoutInstallment.STATUS_HELD_FOR_STUDENT)
            )
        ):
            messages.error(request, "This payout was already paid or returned to the student.")
            return redirect("admin_support")

        if action == "review":
            ticket.status = SupportTicket.STATUS_IN_REVIEW
            if installment and installment.status != PayoutInstallment.STATUS_RELEASED:
                installment.status = PayoutInstallment.STATUS_DISPUTED
                installment.save(update_fields=["status"])
            ticket.save(update_fields=["status", "admin_note"])
            messages.success(request, "Ticket moved to review and payout is held.")

        elif action == "release":
            if installment and installment.status != PayoutInstallment.STATUS_RELEASED:
                if not installment.mark_released():
                    messages.error(request, "This payout can no longer be released.")
                    return redirect("admin_support")
            ticket.status = SupportTicket.STATUS_RESOLVED
            ticket.resolved_at = timezone.now()
            ticket.save(update_fields=["status", "resolved_at", "admin_note"])
            messages.success(request, "Ticket resolved and weekly tutor payout released.")

        elif action == "refund":
            if not installment:
                messages.error(request, "This ticket is not linked to a weekly payout.")
                return redirect("admin_support")
            from payments.views import refund_payment

            ok, message = refund_payment(installment.payment, installment.amount)
            if not ok:
                messages.error(request, message)
                return redirect("admin_support")

            installment.status = PayoutInstallment.STATUS_REFUNDED
            installment.save(update_fields=["status"])
            ticket.status = SupportTicket.STATUS_RESOLVED
            ticket.resolved_at = timezone.now()
            ticket.save(update_fields=["status", "resolved_at", "admin_note"])
            messages.success(request, "Ticket resolved and weekly payment refund was initiated.")

        elif action == "block_tutor_and_credit_student":
            if not installment:
                messages.error(request, "This ticket is not linked to a payout installment.")
                return redirect("admin_support")

            installment.status = PayoutInstallment.STATUS_HELD_FOR_STUDENT
            installment.save(update_fields=["status"])

            tutor = installment.booking.tutor
            if tutor:
                tutor.verification_status = "rejected"
                tutor.is_publicly_visible = False
                tutor.save(update_fields=["verification_status", "is_publicly_visible"])
                if tutor.user and tutor.user.user:
                    tutor.user.user.is_active = False
                    tutor.user.user.save(update_fields=["is_active"])

            student = installment.booking.student
            if student:
                student.wallet_balance += installment.amount
                student.save(update_fields=["wallet_balance"])

            ticket.status = SupportTicket.STATUS_RESOLVED
            ticket.resolved_at = timezone.now()
            ticket.save(update_fields=["status", "resolved_at", "admin_note"])
            messages.success(request, f"Tutor {tutor.get_full_name if tutor else ''} has been blocked and ₦{installment.amount} credited to student's wallet balance.")

        elif action == "close":
            ticket.status = SupportTicket.STATUS_CLOSED
            ticket.resolved_at = timezone.now()
            ticket.save(update_fields=["status", "resolved_at", "admin_note"])
            messages.success(request, "Ticket closed.")

        return redirect("admin_support")

    status_filter = request.GET.get("status", "").strip()
    valid_statuses = dict(SupportTicket.STATUS_CHOICES)
    qs = SupportTicket.objects.select_related(
        "booking__student__user",
        "booking__tutor__user__user",
        "installment",
    )
    if status_filter in valid_statuses:
        if status_filter == "resolved":
            qs = qs.filter(status__in=[SupportTicket.STATUS_RESOLVED, SupportTicket.STATUS_CLOSED])
        else:
            qs = qs.filter(status=status_filter)
    else:
        qs = qs.exclude(status=SupportTicket.STATUS_CLOSED)

    paginator = Paginator(qs.order_by("-created_at"), 10)
    page_obj = paginator.get_page(request.GET.get("page"))
    status_counts = {
        "open": SupportTicket.objects.filter(status=SupportTicket.STATUS_OPEN).count(),
        "in_review": SupportTicket.objects.filter(status=SupportTicket.STATUS_IN_REVIEW).count(),
        "resolved": SupportTicket.objects.filter(status=SupportTicket.STATUS_RESOLVED).count(),
        "closed": SupportTicket.objects.filter(status=SupportTicket.STATUS_CLOSED).count(),
    }

    return render(
        request,
        "dashboard/support.html",
        {
            "tickets": page_obj.object_list,
            "page_obj": page_obj,
            "paginator": paginator,
            "status_counts": status_counts,
            "active_filter": status_filter,
        },
    )


@admin_required
def revenue(request):
    sync_due_installments()
    Payment = None
    Installment = None
    try:
        Payment = apps.get_model("payments", "Payment")
        Installment = apps.get_model("payments", "PayoutInstallment")
    except (LookupError, AttributeError):
        pass

    if request.method == "POST":
        action = request.POST.get("action")
        payment_id = request.POST.get("payment_id")
        installment_id = request.POST.get("installment_id")
        if action == "set_paystack_mode":
            mode = request.POST.get("mode")
            if mode in ("test", "live"):
                error = paystack.configuration_error(mode == "live")
                if error:
                    messages.error(request, error)
                else:
                    PaystackSetting.objects.update_or_create(
                        pk=1, defaults={"mode": mode, "updated_by": request.user.get_username()}
                    )
                    logger.warning("%s switched Paystack to %s mode.", request.user.get_username(), mode)
                    messages.success(request, f"Paystack is now in {mode} mode.")
        elif Installment and installment_id:
            try:
                installment = Installment.objects.get(pk=installment_id)
                if action == "release_installment" and installment.status in [
                    PayoutInstallment.STATUS_APPROVED,
                    PayoutInstallment.STATUS_AWAITING_STUDENT,
                ]:
                    if installment.status == PayoutInstallment.STATUS_AWAITING_STUDENT and not installment.is_auto_approved:
                        messages.error(request, "This student still has time to complain before auto-approval.")
                    else:
                        installment.mark_released()
                        messages.success(request, f"Week {installment.week_number} payout released.")
                elif action == "approve_installment" and installment.status == PayoutInstallment.STATUS_DISPUTED:
                    installment.status = PayoutInstallment.STATUS_APPROVED
                    installment.save(update_fields=["status"])
                    messages.success(request, f"Week {installment.week_number} dispute approved for payout.")
                elif action == "retry_transfer":
                    ok, message = retry_payout(installment.pk)
                    (messages.success if ok else messages.error)(request, message)
                elif action == "hold_installment" and not installment.money_is_committed:
                    installment.status = PayoutInstallment.STATUS_DISPUTED
                    installment.save(update_fields=["status"])
                    messages.success(request, f"Week {installment.week_number} payout held for support review.")
            except Installment.DoesNotExist:
                pass
        elif Payment and payment_id:
            try:
                payment = Payment.objects.get(pk=payment_id)
                if action == "mark_paid":
                    payment.payment_status = "paid"
                elif action == "release":
                    payment.payment_status = "released"
                payment.save(update_fields=["payment_status"])
            except Payment.DoesNotExist:
                pass
        return redirect("admin_revenue")

    summary = {
        "total_collected": 0.0,
        "total_commission": 0.0,
        "total_payout": 0.0,
        "pending_amount": 0.0,
        "failed_amount": 0.0,
        "paid_sessions": 0,
        "pending_sessions": 0,
        "failed_sessions": 0,
    }
    tutor_payouts = []
    recent_payments = []

    if Payment:
        try:
            received = Payment.objects.filter(payment_status__in=["paid", "released"])
            installments = Installment.objects.select_related(
                "payment",
                "booking__tutor__user__user",
                "booking__student__user",
            )
            released = installments.filter(status=Installment.STATUS_RELEASED)
            pending = installments.filter(status__in=[
                Installment.STATUS_AWAITING_STUDENT,
                Installment.STATUS_APPROVED,
                Installment.STATUS_DISPUTED,
            ])
            failed = Payment.objects.filter(payment_status="failed")

            summary["total_collected"] = float(received.aggregate(Sum("amount"))["amount__sum"] or 0)
            summary["total_commission"] = float(received.aggregate(Sum("commission"))["commission__sum"] or 0)
            summary["total_payout"] = float(released.aggregate(Sum("tutor_payout"))["tutor_payout__sum"] or 0)
            summary["pending_amount"] = float(pending.aggregate(Sum("tutor_payout"))["tutor_payout__sum"] or 0)
            summary["failed_amount"] = float(failed.aggregate(Sum("amount"))["amount__sum"] or 0)
            summary["paid_sessions"] = received.count()
            summary["pending_sessions"] = pending.count()
            summary["failed_sessions"] = failed.count()

            payout_rows = (
                installments
                .values("booking__tutor")
                .annotate(
                    total_collected=Sum("amount"),
                    total_commission=Sum("commission"),
                    total_payout=Sum("tutor_payout", filter=Q(status=Installment.STATUS_RELEASED)),
                    paid_sessions=Count("id", filter=Q(status=Installment.STATUS_RELEASED)),
                    pending_sessions=Count("id", filter=Q(status__in=[
                        Installment.STATUS_AWAITING_STUDENT,
                        Installment.STATUS_APPROVED,
                        Installment.STATUS_DISPUTED,
                    ])),
                    sessions=Count("id"),
                )
                .order_by("-total_collected")
            )
            tutor_ids = [r["booking__tutor"] for r in payout_rows if r["booking__tutor"]]
            tutor_map = {
                t.id: t
                for t in Tutor.objects.filter(id__in=tutor_ids).select_related("user__user")
            }
            for r in payout_rows:
                t = tutor_map.get(r["booking__tutor"])
                if not t:
                    continue
                has_pending = (r["pending_sessions"] or 0) > 0
                tutor_payouts.append({
                    "name": t.get_full_name or t.username,
                    "photo": t.profile_photo,
                    "email": t.user.user.email if t.user and t.user.user else "",
                    "total_collected": float(r["total_collected"] or 0),
                    "total_commission": float(r["total_commission"] or 0),
                    "total_payout": float(r["total_payout"] or 0),
                    "paid_sessions": r["paid_sessions"] or 0,
                    "pending_sessions": r["pending_sessions"] or 0,
                    "sessions": r["sessions"] or 0,
                    "status": "Pending Payout" if has_pending else "Paid",
                })

            for p in installments.order_by("-period_start", "-created_at"):
                tutor = p.booking.tutor if p.booking else None
                student = p.booking.student if p.booking else None
                booking_status = p.booking.status if p.booking else "pending"
                booking_status_label = p.booking.get_status_display() if p.booking else "Pending"
                if booking_status == "cancelled":
                    booking_status_label = "Rejected"
                recent_payments.append({
                    "id": p.id,
                    "reference": p.payment.gateway_reference or p.payment.gateway_transaction_id or "-",
                    "week_number": p.week_number,
                    "period_start": p.period_start,
                    "period_end": p.period_end,
                    "auto_release_at": p.auto_release_at,
                    "is_auto_approved": p.is_auto_approved,
                    "tutor": tutor.get_full_name if tutor else "-",
                    "student": student.user.get_full_name if student and student.user else (student.user.username if student and student.user else "-"),
                    "amount": float(p.amount),
                    "commission": float(p.commission),
                    "payout": float(p.tutor_payout),
                    "status": p.status,
                    "status_label": p.get_status_display(),
                    "transfer_status": p.transfer_status,
                    "transfer_label": p.get_transfer_status_display(),
                    "transfer_error": p.transfer_error,
                    "booking_status": booking_status,
                    "booking_status_label": booking_status_label,
                    "created_at": p.created_at,
                    "account_name": tutor.account_name if tutor else "",
                    "bank_name": tutor.bank_name if tutor else "",
                    "account_number": tutor.account_number if tutor else "",
                })

            ledger_paginator = Paginator(recent_payments, 10)
            ledger_page = ledger_paginator.get_page(request.GET.get("page"))

            today = timezone.now().date()
            last_7_days = [today - timedelta(days=i) for i in range(6, -1, -1)]
            chart_labels = [d.strftime("%a") for d in last_7_days]
            revenue_growth = []
            payout_growth = []
            for d in last_7_days:
                day_start = timezone.make_aware(timezone.datetime.combine(d, timezone.datetime.min.time()))
                day_end = day_start + timedelta(days=1)
                day_rev = received.filter(created_at__gte=day_start, created_at__lt=day_end).aggregate(Sum("amount"))["amount__sum"] or 0
                day_payout = released.filter(released_at__gte=day_start, released_at__lt=day_end).aggregate(Sum("tutor_payout"))["tutor_payout__sum"] or 0
                revenue_growth.append(float(day_rev))
                payout_growth.append(float(day_payout))
        except (LookupError, AttributeError, TypeError):
            pass

    context = {
        "summary": summary,
        "paystack_live": paystack.current_live(),
        "tutor_payouts": tutor_payouts,
        "recent_payments": recent_payments,
        "ledger_paginator": ledger_paginator,
        "ledger_page": ledger_page,
        "chart_labels": json.dumps(chart_labels),
        "revenue_growth": json.dumps(revenue_growth),
        "payout_growth": json.dumps(payout_growth),
    }
    return render(request, "dashboard/revenue.html", context)


def Termsofservice(request):
    return render(request, "tutor_terms.html")



def privacy_policy(request):
    return render(request, "privacy_policy.html")


def tutor_terms(request):
    return render(request, "tutor_terms.html")



@admin_required
def homepage_stats(request):
    from accounts.models import HomepageStatsSetting
    config = HomepageStatsSetting.load()
    if request.method == "POST":
        config.verified_tutors_offset = int(request.POST.get("verified_tutors_offset", 678))
        config.lessons_completed_offset = int(request.POST.get("lessons_completed_offset", 5000))
        config.cities_covered_offset = int(request.POST.get("cities_covered_offset", 793))
        config.parents_joined_offset = int(request.POST.get("parents_joined_offset", 1500))
        config.video_section_title = request.POST.get("video_section_title", "Discover How MyteacherConnect Works")
        config.video_section_subtitle = request.POST.get("video_section_subtitle", "")
        config.youtube_video_url = request.POST.get("youtube_video_url", "")
        config.video_section_active = request.POST.get("video_section_active") == "on"
        config.save()
        messages.success(request, "Homepage stats & platform video settings updated successfully.")
        return redirect("admin_homepage_stats")

    return render(
        request,
        "dashboard/homepage_stats.html",
        {"config": config}
    )


@admin_required
def admin_success_stories(request):
    from accounts.models import SuccessStory
    stories_qs = SuccessStory.objects.select_related("user__profile__tutor_profile").order_by("-created_at")

    total_count = stories_qs.count()
    visible_count = stories_qs.filter(is_hidden=False).count()
    hidden_count = stories_qs.filter(is_hidden=True).count()

    status_filter = request.GET.get("status", "all")
    if status_filter == "visible":
        stories_qs = stories_qs.filter(is_hidden=False)
    elif status_filter == "hidden":
        stories_qs = stories_qs.filter(is_hidden=True)

    search_query = request.GET.get("q", "").strip()
    if search_query:
        stories_qs = stories_qs.filter(
            Q(title__icontains=search_query)
            | Q(story__icontains=search_query)
            | Q(user__username__icontains=search_query)
            | Q(user__first_name__icontains=search_query)
            | Q(user__last_name__icontains=search_query)
        )

    paginator = Paginator(stories_qs, 15)
    page_obj = paginator.get_page(request.GET.get("page", 1))

    context = {
        "stories": page_obj,
        "total_count": total_count,
        "visible_count": visible_count,
        "hidden_count": hidden_count,
        "status_filter": status_filter,
        "search_query": search_query,
    }
    return render(request, "dashboard/success_stories.html", context)


@admin_required
@require_POST
def toggle_hide_success_story(request, story_id):
    from accounts.models import SuccessStory
    story = get_object_or_404(SuccessStory, id=story_id)
    story.is_hidden = not story.is_hidden
    story.save(update_fields=["is_hidden"])
    if story.is_hidden:
        messages.success(request, f'Success story "{story.title}" is now hidden from public view.')
    else:
        messages.success(request, f'Success story "{story.title}" is now visible on the homepage and stories page.')
    return redirect("admin_success_stories")


@admin_required
@require_POST
def delete_success_story(request, story_id):
    from accounts.models import SuccessStory
    story = get_object_or_404(SuccessStory, id=story_id)
    title = story.title
    story.delete()
    messages.success(request, f'Success story "{title}" was permanently deleted.')
    return redirect("admin_success_stories")

