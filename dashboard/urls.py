from django.urls import path

from . import contacts, views

urlpatterns = [
    path("", views.home, name="home"),
    path("book-tutor-request/", views.home_tutor_booking, name="home_tutor_booking"),
    path("about/", views.about, name="about"),
    path("contact/", views.contact, name="contact"),
    path("admin-dashboard/", views.admin_dashboard, name="admin_dashboard"),
    path("admin-dashboard/homepage-tutors/", views.homepage_tutors, name="admin_homepage_tutors"),
    path("admin-dashboard/export-weekly-report/", views.export_weekly_report, name="admin_export_weekly_report"),
    path("admin-dashboard/verifications/", views.verifications, name="admin_verifications"),
    path("admin-dashboard/users/", views.users, name="admin_users"),
    path("admin-dashboard/bookings/", views.bookings, name="admin_bookings"),
    path("admin-dashboard/contacts/", contacts.contacts, name="admin_contacts"),
    path("admin-dashboard/contacts/export/", contacts.export_contacts, name="admin_export_contacts"),
    path("admin-dashboard/contacts/email/<int:campaign_id>/", contacts.email_campaign, name="admin_email_campaign"),
    path("admin-dashboard/contacts/email/<int:campaign_id>/send/", contacts.send_campaign_batch, name="admin_send_campaign"),
    path("admin-dashboard/support/", views.support, name="admin_support"),
    path("admin-dashboard/revenue/", views.revenue, name="admin_revenue"),
    path("admin-dashboard/homepage-stats/", views.homepage_stats, name="admin_homepage_stats"),
    path("admin-dashboard/success-stories/", views.admin_success_stories, name="admin_success_stories"),
    path("admin-dashboard/success-stories/<int:story_id>/toggle-hide/", views.toggle_hide_success_story, name="admin_toggle_hide_success_story"),
    path("admin-dashboard/success-stories/<int:story_id>/delete/", views.delete_success_story, name="admin_delete_success_story"),
    path("terms-of-service/", views.Termsofservice, name="terms_of_service"),
    path("privacy-policy/", views.privacy_policy, name="privacy_policy"),
    path("tutor-terms/", views.tutor_terms, name="tutor_terms"),
]

