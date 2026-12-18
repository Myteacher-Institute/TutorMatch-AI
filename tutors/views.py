from django.urls import reverse
from django.http import JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.db.models import Avg, Count, Q, Sum
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.utils import timezone
from django.http import Http404
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import ensure_csrf_cookie
from accounts.decorators import tutor_required
from config.imagekit_utils import upload_file_in_memory, validate_file
from .models import Tutor, TutorDocument, Subject, CourseOffer, IntroCallRequest
from bookings.models import Booking
from payments.models import PayoutInstallment
from reviews.models import Review
from .forms import TutorPersonalProfileForm, TutorPayoutForm, TutorDocumentForm, CourseOfferForm
from .geo_data import NIGERIAN_LGAS, DEFAULT_COUNTRY, WORLD_SUBDIVISIONS
import json
import logging

logger = logging.getLogger(__name__)



@tutor_required
def tutor_dashboard(request):
    profile, created = Tutor.objects.get_or_create(user=request.user.profile)
    bookings_count = Booking.objects.filter(tutor=profile, payments__payment_status="paid").distinct().count()
    teaching_services = CourseOffer.objects.filter(tutor=profile)
    upcoming_bookings = (
        Booking.objects.filter(
            tutor=profile,
            status="accepted",
            booking_date__gte=timezone.localdate(),
            payments__payment_status="paid",
        )
        .select_related("student__user")
        .distinct()
        .order_by("booking_date", "lesson_time")
    )
    return render(request, 'tutors/dashboard.html', {
        'profile': profile,
        'bookings_count': bookings_count,
        'teaching_services': teaching_services,
        'current_balance': profile.current_balance,
        'pending_earnings': profile.pending_earnings,
        'total_paid_out': profile.total_paid_out,
        'next_payout_date': profile.next_payout_date,
        'upcoming_installments': profile.upcoming_payout_installments,
        'upcoming_bookings': upcoming_bookings,
        'active_tab': 'dashboard',
    })


@tutor_required
def tutor_profile(request):
    profile, created = Tutor.objects.get_or_create(user=request.user.profile)
    
    if request.method == 'POST':
        form = TutorPersonalProfileForm(request.POST, request.FILES, instance=profile)
    else:
        form = TutorPersonalProfileForm(instance=profile)

    if form.is_valid():
        profile = form.save(commit=False)
        photo = form.cleaned_data.get('profile_photo_upload')
        if photo:
            is_valid_file, error = validate_file(photo)
            if not is_valid_file:
                form.add_error('profile_photo_upload', error)
                return render(request, 'tutors/profile_form.html', {'form': form, 'profile': profile, 'active_tab': 'profile'})
            uploaded_photo = upload_file_in_memory(photo, folder="/tutor_photos")
            if uploaded_photo:
                profile.profile_photo = uploaded_photo
            else:
                messages.warning(request, 'Failed to upload new profile photo to cloud storage. Please try again.')

        profile.save()
        
        subjects_input = form.cleaned_data.get('subjects_input')
        if subjects_input:
            from .models import Subject
            subject_names = [s.strip() for s in subjects_input.split(',') if s.strip()]
            profile.subjects.clear()
            for name in subject_names:
                subj, _ = Subject.objects.get_or_create(subject_name=name)
                profile.subjects.add(subj)

        messages.success(request, 'Personal profile updated successfully.')
        return redirect('tutor_profile')
    else:
        # If the form is not valid and method is POST, show the errors
        if request.method == 'POST':
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f"{form.fields[field].label if field in form.fields and form.fields[field].label else field}: {error}")


    return render(request, 'tutors/profile_form.html', {
        'form': form,
        'profile': profile,
        'active_tab': 'profile',
        'world_subdivisions_json': json.dumps(WORLD_SUBDIVISIONS),
        'lgas_json': json.dumps(NIGERIAN_LGAS),
        'default_country': DEFAULT_COUNTRY,
    })


@tutor_required
def tutor_payout_settings(request):
    profile, created = Tutor.objects.get_or_create(user=request.user.profile)
    if request.method == 'POST':
        form = TutorPayoutForm(request.POST, instance=profile)
        if form.is_valid():
            form.save()
            messages.success(request, 'Payout settings updated successfully.')
            return redirect('tutor_payout_settings')
    else:
        form = TutorPayoutForm(instance=profile)

    return render(request, 'tutors/payout_settings.html', {
        'form': form,
        'profile': profile,
        'active_tab': 'payout',
    })


@tutor_required
def tutor_verification(request):
    profile, created = Tutor.objects.get_or_create(user=request.user.profile)
    form = TutorDocumentForm(request.POST or None, request.FILES or None)

    if form.is_valid():
        existing_approved = profile.documents.filter(verification_status="approved").exists()
        if existing_approved:
            messages.error(request, 'Your document has already been verified. Cannot re-upload.')
            return redirect('tutor_verification')

        document_file = form.cleaned_data.get('document_file')
        is_valid_file, error = validate_file(document_file)
        if not is_valid_file:
            form.add_error('document_file', error)
            return render(request, 'tutors/verification.html', {
                'form': form,
                'documents': profile.documents.all(),
                'profile': profile,
                'active_tab': 'verification',
            })

        uploaded_url = upload_file_in_memory(document_file, folder="/tutor_documents")
        if not uploaded_url:
            messages.error(request, 'Failed to upload document to cloud storage. Please verify your file format and network, then try again.')
            return render(request, 'tutors/verification.html', {
                'form': form,
                'documents': profile.documents.all(),
                'profile': profile,
                'active_tab': 'verification',
            })

        profile.documents.all().delete()
        profile.verification_status = "pending"

        doc = form.save(commit=False)
        doc.tutor = profile
        doc.document_url = uploaded_url
        doc.save()
        profile.save(update_fields=["verification_status"])
        try:
            from accounts.account_emails import send_admin_tutor_documents_submitted_notification
            send_admin_tutor_documents_submitted_notification(request, profile)
        except Exception:
            pass
        messages.success(request, 'Document uploaded successfully.')
        return redirect('tutor_verification')

    documents = profile.documents.all()
    return render(request, 'tutors/verification.html', {
        'form': form,
        'documents': documents,
        'profile': profile,
        'active_tab': 'verification',
    })


@ensure_csrf_cookie
def tutor_list(request):
    tutors_qs = Tutor.objects.filter(is_publicly_visible=True, verification_status="approved")

    query = request.GET.get('q', '').strip()
    subject_filter = request.GET.get('subject')
    location_filter = request.GET.get('location')
    max_rate = request.GET.get('max_rate')
    sort = request.GET.get('sort', 'recommended')

    # Every word must match something, so "ada okafor" finds Ada Okafor.
    for word in query.split():
        tutors_qs = tutors_qs.filter(
            Q(user__user__first_name__icontains=word)
            | Q(user__user__last_name__icontains=word)
            | Q(user__user__username__icontains=word)
            | Q(subjects__subject_name__icontains=word)
            | Q(location__icontains=word)
            | Q(bio__icontains=word)
        )

    if subject_filter:
        tutors_qs = tutors_qs.filter(subjects__subject_name__icontains=subject_filter)
    if location_filter:
        tutors_qs = tutors_qs.filter(location__icontains=location_filter)
    if max_rate:
        tutors_qs = tutors_qs.filter(rate_amount__lte=max_rate)

    tutors_qs = tutors_qs.annotate(
        avg_rating=Avg("tutor_reviews__rating"),
        review_count=Count("tutor_reviews", distinct=True),
    ).distinct()

    if sort == "rate_low":
        tutors_qs = tutors_qs.order_by("rate_amount", "-avg_rating", "user__user__first_name")
    elif sort == "rate_high":
        tutors_qs = tutors_qs.order_by("-rate_amount", "-avg_rating", "user__user__first_name")
    elif sort == "rating":
        tutors_qs = tutors_qs.order_by("-avg_rating", "-review_count", "user__user__first_name")
    elif sort == "experience":
        tutors_qs = tutors_qs.order_by("-years_experience", "-avg_rating", "user__user__first_name")
    else:
        tutors_qs = tutors_qs.order_by("-is_publicly_visible", "-avg_rating", "user__user__first_name")

    paginator = Paginator(tutors_qs, 9)
    page_number = request.GET.get("page")
    tutors = paginator.get_page(page_number)

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        response = render(request, 'tutors/_tutor_results.html', {'tutors': tutors, 'page_obj': tutors})
        # Same URL as the full page, so the browser must not mix the two up.
        response["Vary"] = "X-Requested-With"
        response["Cache-Control"] = "no-store"
        return response

    subjects = Subject.objects.filter(tutors__is_publicly_visible=True, tutors__verification_status="approved").distinct().order_by("subject_name")
    locations = (
        Tutor.objects.filter(is_publicly_visible=True, verification_status="approved")
        .exclude(location="")
        .values_list("location", flat=True)
        .distinct()
        .order_by("location")
    )

    return render(request, 'tutors/tutor_list.html', {
        'tutors': tutors,
        'page_obj': tutors,
        'subjects': subjects,
        'locations': locations,
    })


def tutor_suggest(request):
    """Search-as-you-type suggestions drawn from publicly listed tutors."""
    text = request.GET.get("q", "").strip()[:60]
    if len(text) < 2:
        return JsonResponse({"suggestions": []})

    visible = Tutor.objects.filter(is_publicly_visible=True, verification_status="approved")
    by_name = visible.select_related("user__user")
    for word in text.split():
        by_name = by_name.filter(
            Q(user__user__first_name__icontains=word) | Q(user__user__last_name__icontains=word)
        )
    suggestions = [
        {"type": "tutor", "label": t.get_full_name, "url": reverse("tutor_detail", args=[t.pk])}
        for t in by_name.order_by("user__user__first_name")[:4]
    ]

    subjects = (
        Subject.objects.filter(subject_name__icontains=text, tutors__in=visible)
        .values_list("subject_name", flat=True).distinct().order_by("subject_name")[:4]
    )
    suggestions += [{"type": "subject", "label": name} for name in subjects]

    locations = (
        visible.filter(location__icontains=text)
        .values_list("location", flat=True).distinct().order_by("location")[:4]
    )
    suggestions += [{"type": "location", "label": name} for name in locations]

    return JsonResponse({"suggestions": suggestions})


@ensure_csrf_cookie
def tutor_detail(request, tutor_id):
    tutor = get_object_or_404(
        Tutor.objects.select_related("user__user").prefetch_related("subjects"),
        id=tutor_id,
    )

    if tutor.verification_status != "approved" or not tutor.is_publicly_visible:
        is_owner = (
            request.user.is_authenticated
            and tutor.user
            and tutor.user.user
            and request.user == tutor.user.user
        )
        if not is_owner:
            raise Http404("No Tutor matches the given query.")

    from tutors.models import CourseOffer
    course_offers = CourseOffer.objects.filter(tutor=tutor, is_active=True).select_related("subject")

    reviews_list = Review.objects.filter(tutor=tutor).select_related("student__user").order_by("-created_at")
    paginator = Paginator(reviews_list, 5)
    page_number = request.GET.get("page")
    reviews = paginator.get_page(page_number)
    return render(request, 'tutors/tutor_detail.html', {
        'tutor': tutor,
        'reviews': reviews,
        'course_offers': course_offers,
    })


# ==========================================
# TUTOR COURSE OFFER MANAGEMENT VIEWS
# ==========================================

@tutor_required
def course_offer_list(request):
    profile, _ = Tutor.objects.get_or_create(user=request.user.profile)
    offers = CourseOffer.objects.filter(tutor=profile).select_related("subject")
    return render(request, 'tutors/course_offer_manage.html', {
        'profile': profile,
        'offers': offers,
        'active_tab': 'offers',
    })


@tutor_required
def course_offer_create(request):
    profile, _ = Tutor.objects.get_or_create(user=request.user.profile)
    if request.method == 'POST':
        form = CourseOfferForm(request.POST, request.FILES)
        if form.is_valid():
            offer = form.save(commit=False)
            offer.tutor = profile
            offer.save()
            messages.success(request, f'Course "{offer.title}" created successfully!')
            return redirect('course_offer_list')
    else:
        form = CourseOfferForm()

    return render(request, 'tutors/course_offer_form.html', {
        'form': form,
        'profile': profile,
        'is_edit': False,
        'active_tab': 'offers',
    })


@tutor_required
def course_offer_edit(request, offer_id):
    profile, _ = Tutor.objects.get_or_create(user=request.user.profile)
    offer = get_object_or_404(CourseOffer, id=offer_id, tutor=profile)
    
    if request.method == 'POST':
        form = CourseOfferForm(request.POST, request.FILES, instance=offer)
        if form.is_valid():
            form.save()
            messages.success(request, f'Course "{offer.title}" updated successfully!')
            return redirect('course_offer_list')
    else:
        form = CourseOfferForm(instance=offer)

    return render(request, 'tutors/course_offer_form.html', {
        'form': form,
        'offer': offer,
        'profile': profile,
        'is_edit': True,
        'active_tab': 'offers',
    })


@tutor_required
def course_offer_delete(request, offer_id):
    profile, _ = Tutor.objects.get_or_create(user=request.user.profile)
    offer = get_object_or_404(CourseOffer, id=offer_id, tutor=profile)
    if request.method == 'POST':
        offer.delete()
        messages.success(request, f'Course "{offer.title}" deleted.')
    return redirect('course_offer_list')


# ==========================================
# PUBLIC COURSE MARKETPLACE VIEWS
# ==========================================

def course_list(request):
    raw_subject = request.GET.get('subject')
    raw_category = request.GET.get('category')
    raw_mode = request.GET.get('mode')
    search_query = request.GET.get('q', '').strip()
    raw_currency = request.GET.get('currency')
    sort_by = request.GET.get('sort', 'newest')

    # Sanitize filter parameters to prevent string "None" / "null" / invalid values
    subject_id = None
    if raw_subject and str(raw_subject).strip() not in ['None', 'null', '']:
        try:
            subject_id = int(raw_subject)
        except (ValueError, TypeError):
            subject_id = None

    category_filter = raw_category.strip() if raw_category and str(raw_category).strip() not in ['None', 'null', ''] else None
    mode_filter = raw_mode.strip() if raw_mode and str(raw_mode).strip() not in ['None', 'null', ''] else None
    currency_filter = raw_currency.strip() if raw_currency and str(raw_currency).strip() not in ['None', 'null', ''] else None

    offers_qs = CourseOffer.objects.filter(is_active=True, tutor__verification_status="approved", tutor__is_publicly_visible=True).select_related('tutor__user__user', 'subject')

    if category_filter:
        offers_qs = offers_qs.filter(category__icontains=category_filter)
    if subject_id:
        offers_qs = offers_qs.filter(subject_id=subject_id)
    if mode_filter:
        offers_qs = offers_qs.filter(delivery_mode=mode_filter)
    if currency_filter:
        offers_qs = offers_qs.filter(currency=currency_filter)
    if search_query:
        offers_qs = offers_qs.filter(
            Q(title__icontains=search_query) |
            Q(description__icontains=search_query) |
            Q(category__icontains=search_query) |
            Q(subject__subject_name__icontains=search_query) |
            Q(tutor__user__user__first_name__icontains=search_query) |
            Q(tutor__user__user__last_name__icontains=search_query)
        )

    if sort_by == 'price_low':
        offers_qs = offers_qs.order_by('monthly_fee')
    elif sort_by == 'price_high':
        offers_qs = offers_qs.order_by('-monthly_fee')
    else:
        offers_qs = offers_qs.order_by('-created_at')

    paginator = Paginator(offers_qs, 9)
    page_number = request.GET.get('page')
    offers = paginator.get_page(page_number)

    subjects = Subject.objects.filter(course_offers__is_active=True).distinct()

    return render(request, 'courses/course_list.html', {
        'offers': offers,
        'page_obj': offers,
        'subjects': subjects,
        'selected_subject': subject_id or '',
        'selected_category': category_filter or '',
        'selected_mode': mode_filter or '',
        'selected_currency': currency_filter or '',
        'search_query': search_query,
        'sort_by': sort_by,
    })


def course_detail(request, offer_id):
    offer = get_object_or_404(
        CourseOffer.objects.select_related('tutor__user__user', 'subject'),
        id=offer_id,
    )
    tutor = offer.tutor
    reviews = Review.objects.filter(tutor=tutor).select_related('student__user').order_by('-created_at')[:5]

    return render(request, 'courses/course_detail.html', {
        'offer': offer,
        'tutor': tutor,
        'reviews': reviews,
    })


@require_POST
def request_intro_call(request, tutor_id):
    tutor = get_object_or_404(Tutor, id=tutor_id)
    course_offer_id = request.POST.get("course_offer_id")
    student_name = request.POST.get("student_name", "").strip()
    student_email = request.POST.get("student_email", "").strip()
    phone_number = request.POST.get("phone_number", "").strip()
    preferred_call_time = request.POST.get("preferred_call_time", "").strip()
    notes = request.POST.get("notes", "").strip()

    if not student_name or not phone_number:
        messages.error(request, "Please provide your name and phone/WhatsApp number for the 15-minute call.")
        if course_offer_id:
            return redirect("course_detail", offer_id=course_offer_id)
        return redirect("tutor_detail", tutor_id=tutor.id)

    course_offer = None
    if course_offer_id:
        course_offer = CourseOffer.objects.filter(id=course_offer_id).first()

    user_profile = None
    if request.user.is_authenticated and hasattr(request.user, "profile"):
        user_profile = request.user.profile

    intro_call = IntroCallRequest.objects.create(
        tutor=tutor,
        course_offer=course_offer,
        user=user_profile,
        student_name=student_name,
        student_email=student_email,
        phone_number=phone_number,
        preferred_call_time=preferred_call_time,
        notes=notes,
    )

    try:
        from accounts.email_services import send_transactional_email
        from accounts.account_emails import get_admin_notification_emails
        from django.conf import settings
        from django.urls import reverse

        tutor_email = tutor.user.user.email if tutor.user and tutor.user.user else None
        tutor_name = tutor.get_full_name or "Tutor"

        # Send Email Notification EXCLUSIVELY to All Admin Email Recipients (not to tutor)
        admin_recipients = get_admin_notification_emails()
        if not admin_recipients:
            default_email = getattr(settings, "DEFAULT_FROM_EMAIL", None)
            if default_email:
                admin_recipients = [(default_email, "Support Team")]

        admin_subject = f"🔔 [Callback Request] New Inquiry from {student_name}"
        admin_body_text = f"""Hello Team,

A new Callback & Support Request has been submitted on MyteacherConnect!

Student / Parent Details:
- Name: {student_name}
- Phone / WhatsApp: {phone_number}
- Email: {student_email or 'Not provided'}
- Preferred Call Time: {preferred_call_time or 'Anytime'}
- Notes / Request Details: {notes or 'None'}

Course & Tutor Context:
- Requested Tutor: {tutor_name} ({tutor_email or 'No email'})
- Service / Course: {course_offer.title if course_offer else 'General Tutoring Service'}

Please review this request in the Admin Dashboard: {request.build_absolute_uri(reverse('admin_dashboard'))}

Best regards,
MyteacherConnect System
"""
        for admin_email, admin_name in admin_recipients:
            if admin_email and "@" in admin_email:
                send_transactional_email(
                    to_email=admin_email,
                    to_name=admin_name,
                    subject=admin_subject,
                    html_body=admin_body_text.replace("\n", "<br>"),
                    text_body=admin_body_text,
                )
    except Exception as e:
        logger.warning(f"Could not send intro call email notifications: {e}")

    messages.success(
        request,
        "🎉 Your callback request has been submitted! Our support team will get back to you shortly."
    )
    if course_offer_id:
        return redirect("course_detail", offer_id=course_offer_id)
    return redirect("tutor_detail", tutor_id=tutor.id)


@tutor_required
def tutor_intro_calls(request):
    """Tutor view to see all incoming discovery call requests."""
    tutor, _ = Tutor.objects.get_or_create(user=request.user.profile)

    status_filter = request.GET.get("status", "").strip()
    calls = IntroCallRequest.objects.filter(tutor=tutor).select_related("course_offer", "user")

    if status_filter:
        calls = calls.filter(status=status_filter)

    return render(request, "tutors/tutor_intro_calls.html", {
        "profile": tutor,
        "tutor": tutor,
        "calls": calls,
        "status_filter": status_filter,
        "pending_count": IntroCallRequest.objects.filter(tutor=tutor, status="pending").count(),
        "accepted_count": IntroCallRequest.objects.filter(tutor=tutor, status="accepted").count(),
        "completed_count": IntroCallRequest.objects.filter(tutor=tutor, status="completed").count(),
        "active_tab": "intro_calls",
    })


@tutor_required
@require_POST
def update_intro_call_status(request, call_id):
    """Tutor view to accept call, attach meeting link, and notify student."""
    tutor, _ = Tutor.objects.get_or_create(user=request.user.profile)
    if not tutor:
        messages.error(request, "Unauthorized")
        return redirect("home")

    call = get_object_or_404(IntroCallRequest, id=call_id, tutor=tutor)
    new_status = request.POST.get("status", call.status).strip()
    meeting_method = request.POST.get("meeting_method", call.meeting_method).strip()
    meeting_link = request.POST.get("meeting_link", "").strip()
    tutor_reply_notes = request.POST.get("tutor_reply_notes", "").strip()

    call.status = new_status
    if meeting_method:
        call.meeting_method = meeting_method
    if meeting_link:
        call.meeting_link = meeting_link
    if tutor_reply_notes:
        call.tutor_reply_notes = tutor_reply_notes
    call.save()

    # If accepted / link attached, email student!
    if new_status in ["accepted", "completed"] and call.student_email:
        try:
            from accounts.email_services import send_transactional_email
            subject = f"✅ Discovery Call Update from Tutor {tutor.get_full_name}"
            content = f"""
Hello {call.student_name},

Great news! Tutor {tutor.get_full_name} has accepted your 15-Minute Discovery Call request on MyteacherConnect.

Meeting Connection Details:
- Tutor Name: {tutor.get_full_name}
- Course: {call.course_offer.title if call.course_offer else 'General Tutoring'}
- Connection Method: {call.get_meeting_method_display()}
- Meeting Link / Contact Info: {call.meeting_link or call.tutor.whatsapp_number or call.tutor.phone_number or 'Tutor will contact you at call time'}
- Note from Tutor: {call.tutor_reply_notes or 'Looking forward to meeting you!'}

You can also view this meeting link directly inside your MyteacherConnect Student Dashboard.

REMINDER: All course bookings and payments MUST take place on MyteacherConnect to qualify for our 30-Day Escrow Money-Back Guarantee.

Best regards,
MyteacherConnect Team
"""
            send_transactional_email(call.student_email, subject, content)
        except Exception as e:
            logger.warning(f"Failed sending intro call update email to student: {e}")

    messages.success(request, f"Updated Discovery Call request from {call.student_name}.")
    return redirect("tutor_intro_calls")


