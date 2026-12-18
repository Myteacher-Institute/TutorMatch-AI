from django.urls import path, reverse_lazy
from django.contrib.auth import views as auth_views
from .forms import ZeptoPasswordResetForm
from . import google_auth, views

urlpatterns = [
    path("success-stories/", views.success_stories, name="success_stories"),
    path("register/", views.register, name="register"),
    path("login/", views.login_view, name="login"),
    path("auth/google/", google_auth.google_start, name="google_start"),
    path("auth/google/callback/", google_auth.google_callback, name="google_callback"),
    path("auth/google/complete/", google_auth.google_complete, name="google_complete"),
    path("logout/", views.logout_view, name="logout"),
    path("verify/", views.verify_account, name="verify_account"),
    path("verify-email/<str:token>/", views.verify_email_token, name="verify_email_token"),
    path("verify/resend/", views.resend_verification_email, name="resend_verification_email"),
    path("dashboard/", views.student_dashboard, name="student_dashboard"),
    path("saved-tutors/", views.saved_tutors, name="saved_tutors"),
    path("update-account-details/", views.update_account_details, name="update_account_details"),
    path("delete-account/", views.delete_account, name="delete_account"),
    path(
        "toggle-save-tutor/<int:tutor_id>/",
        views.toggle_save_tutor,
        name="toggle_save_tutor",
    ),
    path(
        "password-reset/",
        auth_views.PasswordResetView.as_view(
            form_class=ZeptoPasswordResetForm,
            template_name="registration/password_reset_form.html",
            email_template_name="emails/password_reset_email.html",
            subject_template_name="registration/password_reset_subject.txt",
            from_email="reset@myteacherconnect.org",
        ),
        name="password_reset",
    ),
    path(
        "password-reset/done/",
        auth_views.PasswordResetDoneView.as_view(
            template_name="registration/password_reset_done.html",
        ),
        name="password_reset_done",
    ),
    path(
        "reset/<uidb64>/<token>/",
        auth_views.PasswordResetConfirmView.as_view(
            template_name="registration/password_reset_confirm.html",
            success_url=reverse_lazy("login"),
        ),
        name="password_reset_confirm",
    ),
    path(
        "password-reset/reset/done/",
        auth_views.PasswordResetCompleteView.as_view(
            template_name="registration/password_reset_complete.html",
        ),
        name="password_reset_complete",
    ),
]
