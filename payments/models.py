from decimal import Decimal
from django.conf import settings
from django.db import models, transaction
from django.utils import timezone
from accounts.models import UserProfile
from tutors.models import Tutor
from bookings.models import Booking


# Create your models here.


Payment_CHOICES = [
    ("pending", "Pending"),
    ("paid", "Paid"),
    ("failed", "Failed"),
    ("released", "Released"),
    ("refunded", "Refunded"),
]


    
# Payment Model
class Payment(models.Model):
    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="payments")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    commission = models.DecimalField(max_digits=10, decimal_places=2)
    tutor_payout = models.DecimalField(max_digits=10, decimal_places=2)
    payment_status = models.CharField(max_length=20, choices= Payment_CHOICES, default="pending")
    gateway = models.CharField(max_length=20, default="paystack")
    gateway_reference = models.CharField(max_length=200, blank=True)
    gateway_transaction_id = models.CharField(max_length=200, blank=True)
    wallet_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    livemode = models.BooleanField(default=True)  # False: made with Paystack test keys
    created_at = models.DateTimeField(auto_now_add=True)
    
    def save(self, *args, **kwargs):
        self.commission = self.amount * Decimal('0.20')
        self.tutor_payout = self.amount * Decimal('0.80')
        super().save(*args, **kwargs)


class PaystackSetting(models.Model):
    """One row holding the admin's choice of Paystack keys."""

    mode = models.CharField(max_length=4, choices=[("test", "Test"), ("live", "Live")])
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.CharField(max_length=150, blank=True)

    def __str__(self):
        return f"Paystack {self.mode} mode"


class PayoutInstallment(models.Model):
    STATUS_SCHEDULED = "scheduled"
    STATUS_AWAITING_STUDENT = "awaiting_student"
    STATUS_APPROVED = "approved"
    STATUS_DISPUTED = "disputed"
    STATUS_RELEASED = "released"
    STATUS_REFUNDED = "refunded"
    STATUS_HELD_FOR_STUDENT = "held_for_student"
    STATUS_CANCELLED = "cancelled"

    STATUS_CHOICES = [
        (STATUS_SCHEDULED, "Scheduled"),
        (STATUS_AWAITING_STUDENT, "Awaiting student"),
        (STATUS_APPROVED, "Approved"),
        (STATUS_DISPUTED, "Disputed"),
        (STATUS_RELEASED, "Released"),
        (STATUS_REFUNDED, "Refunded"),
        (STATUS_HELD_FOR_STUDENT, "Held for student"),
        (STATUS_CANCELLED, "Cancelled"),
    ]

    TRANSFER_CHOICES = [
        ("queued", "Queued"),
        ("sending", "Sending"),
        ("pending", "Processing"),
        ("otp", "Waiting for OTP"),
        ("success", "Paid"),
        ("failed", "Failed"),
        ("manual", "Pay manually"),
    ]
    TRANSFER_IN_PROGRESS = ("sending", "pending", "otp", "success")

    payment = models.ForeignKey(Payment, on_delete=models.CASCADE, related_name="installments")
    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="payout_installments")
    week_number = models.PositiveIntegerField()
    period_start = models.DateField()
    period_end = models.DateField()
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    commission = models.DecimalField(max_digits=10, decimal_places=2)
    tutor_payout = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default=STATUS_SCHEDULED)
    student_satisfied_at = models.DateTimeField(blank=True, null=True)
    auto_release_at = models.DateTimeField()
    released_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    transfer_status = models.CharField(max_length=16, choices=TRANSFER_CHOICES, blank=True)
    transfer_reference = models.CharField(max_length=50, blank=True, db_index=True)
    transfer_code = models.CharField(max_length=60, blank=True)
    transfer_attempts = models.PositiveIntegerField(default=0)
    transfer_error = models.CharField(max_length=255, blank=True)
    transfer_updated_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        unique_together = ("booking", "week_number")
        ordering = ["period_start", "week_number"]

    @property
    def is_auto_approved(self):
        return self.status == self.STATUS_AWAITING_STUDENT and timezone.now() >= self.auto_release_at

    def mark_approved(self):
        self.status = self.STATUS_APPROVED
        self.student_satisfied_at = timezone.now()
        self.save(update_fields=["status", "student_satisfied_at"])

    @property
    def money_is_committed(self):
        """True once the tutor has been, or may have been, paid."""
        if self.transfer_status in self.TRANSFER_IN_PROGRESS:
            return True
        return self.status == self.STATUS_RELEASED and self.transfer_status not in ("queued", "failed")

    def mark_released(self):
        """Release this installment and pay the tutor. Returns False if not allowed."""
        closed = (self.STATUS_RELEASED, self.STATUS_REFUNDED, self.STATUS_HELD_FOR_STUDENT, self.STATUS_CANCELLED)
        if self.status in closed:
            return False
        self.status = self.STATUS_RELEASED
        self.released_at = timezone.now()
        if not self.transfer_status:
            # Old Flutterwave money is not in the Paystack balance, so it is never auto-sent.
            automatic = settings.PAYSTACK_AUTO_TRANSFERS and self.payment.gateway != "flutterwave"
            self.transfer_status = "queued" if automatic else "manual"
        self.save(update_fields=["status", "released_at", "transfer_status"])
        if self.transfer_status == "queued":
            from .payouts import send_payout

            transaction.on_commit(lambda: send_payout(self.pk))
        return True

    def save(self, *args, **kwargs):
        if self.amount is not None:
            self.commission = self.amount * Decimal("0.20")
            self.tutor_payout = self.amount * Decimal("0.80")
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Booking #{self.booking_id} week {self.week_number} - {self.status}"


class SupportTicket(models.Model):
    ROLE_STUDENT = "student"
    ROLE_TUTOR = "tutor"
    ROLE_ADMIN = "admin"

    REASON_QUALITY = "quality"
    REASON_ATTENDANCE = "attendance"
    REASON_PAYMENT = "payment"
    REASON_SAFETY = "safety"
    REASON_OTHER = "other"

    STATUS_OPEN = "open"
    STATUS_IN_REVIEW = "in_review"
    STATUS_RESOLVED = "resolved"
    STATUS_CLOSED = "closed"

    RAISED_BY_CHOICES = [
        (ROLE_STUDENT, "Student"),
        (ROLE_TUTOR, "Tutor"),
        (ROLE_ADMIN, "Admin"),
    ]
    REASON_CHOICES = [
        (REASON_QUALITY, "Teaching quality"),
        (REASON_ATTENDANCE, "Attendance or lateness"),
        (REASON_PAYMENT, "Payment or payout"),
        (REASON_SAFETY, "Safety concern"),
        (REASON_OTHER, "Other"),
    ]
    STATUS_CHOICES = [
        (STATUS_OPEN, "Open"),
        (STATUS_IN_REVIEW, "In review"),
        (STATUS_RESOLVED, "Resolved"),
        (STATUS_CLOSED, "Closed"),
    ]

    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="support_tickets")
    installment = models.ForeignKey(
        PayoutInstallment,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="support_tickets",
    )
    raised_by = models.CharField(max_length=16, choices=RAISED_BY_CHOICES)
    reason = models.CharField(max_length=24, choices=REASON_CHOICES, default=REASON_OTHER)
    message = models.TextField()
    evidence_url = models.URLField(blank=True)
    evidence_image = models.ImageField(upload_to='support_evidence/', blank=True, null=True)
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default=STATUS_OPEN)
    admin_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.get_raised_by_display()} ticket for booking #{self.booking_id}"
