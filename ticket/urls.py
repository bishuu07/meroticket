from django.contrib.auth import views as auth_views
from django.urls import path, reverse_lazy

from . import views
from .forms import PasswordResetForm
from .views import google_auth
from .views import organizer as org

urlpatterns = [
    # Public
    path("", views.home, name="home"),
    path("events/", views.event_list, name="event_list"),
    path("events/category/<slug:category_slug>/", views.event_list, name="category"),
    path("events/<int:pk>/", views.event_redirect, name="event_redirect"),
    path("events/<int:pk>/<slug:slug>/", views.event_detail, name="event_detail"),
    path("testimonials/", views.testimonials, name="testimonials"),
    path("page/<slug:slug>/", views.page, name="page"),
    path("terms/", views.page, {"slug": "terms"}, name="terms"),
    path("newsletter/", views.newsletter_subscribe, name="newsletter_subscribe"),

    # Auth
    path("login/", views.LoginView.as_view(), name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("session/keepalive/", views.session_keepalive, name="session_keepalive"),
    path("register/", views.register, name="register"),
    path("auth/google/", google_auth.google_login, name="google_login"),
    path("auth/google/callback/", google_auth.google_callback, name="google_callback"),
    path("welcome/", views.post_login, name="post_login"),
    path("verify-email/<uidb64>/<token>/", views.verify_email, name="verify_email"),
    path("verify-email/resend/", views.resend_verification, name="resend_verification"),
    path("password-reset/", auth_views.PasswordResetView.as_view(
        form_class=PasswordResetForm,
        template_name="auth/password_reset.html",
        email_template_name="auth/password_reset_email.txt",
        subject_template_name="auth/password_reset_subject.txt",
        success_url=reverse_lazy("password_reset_done")), name="password_reset"),
    path("password-reset/sent/", auth_views.PasswordResetDoneView.as_view(
        template_name="auth/password_reset_done.html"), name="password_reset_done"),
    path("password-reset/<uidb64>/<token>/", views.PasswordResetConfirmView.as_view(),
         name="password_reset_confirm"),
    path("password-reset/complete/", auth_views.PasswordResetCompleteView.as_view(
        template_name="auth/password_reset_complete.html"), name="password_reset_complete"),

    # Customer account
    path("account/", views.profile, name="profile"),
    path("account/bookings/", views.bookings, name="bookings"),
    path("account/my-tickets/", views.my_tickets, name="my_tickets"),
    path("ticket/<uuid:ticket_id>/transfer/", views.ticket_transfer, name="ticket_transfer"),
    path("account/wishlist/", views.wishlist, name="wishlist"),
    path("account/settings/", views.account_settings, name="account_settings"),
    path("account/notifications/", views.notifications, name="notifications"),
    path("dashboard/", views.post_login, name="user_dashboard"),  # legacy URL
    path("wishlist/<int:event_id>/toggle/", views.wishlist_toggle, name="wishlist_toggle"),
    path("wishlist/<int:event_id>/to-cart/", views.wishlist_move_to_cart, name="wishlist_move_to_cart"),

    # Cart & checkout
    path("cart/", views.cart_view, name="cart"),
    path("cart/add/", views.cart_add, name="cart_add"),
    path("cart/item/<int:item_id>/update/", views.cart_update, name="cart_update"),
    path("cart/item/<int:item_id>/remove/", views.cart_remove, name="cart_remove"),
    path("coupon/", views.coupon_apply, name="coupon_apply"),
    path("checkout/", views.checkout, name="checkout"),
    path("buy/<int:tickettype_id>/", views.buy_ticket, name="buy_ticket"),  # legacy "Buy" link

    # Orders & payments
    path("orders/<uuid:public_id>/", views.order_detail, name="order_detail"),
    path("orders/<uuid:public_id>/pay/", views.order_pay, name="order_pay"),
    path("orders/<uuid:public_id>/pay/fonepay/", views.order_pay_fonepay, name="order_pay_fonepay"),
    path("orders/<uuid:public_id>/pay/fonepay/status/", views.order_fonepay_status, name="order_fonepay_status"),
    path("orders/<uuid:public_id>/tickets.pdf", views.order_pdf, name="order_pdf"),
    path("orders/<uuid:public_id>/refund/", views.refund_request, name="refund_request"),
    path("orders/<uuid:public_id>/status/", views.order_status, name="order_status"),
    path("orders/<uuid:public_id>/resend/", views.resend_tickets, name="resend_tickets"),
    path("find-booking/", views.find_booking, name="find_booking"),
    path("find-booking/open/<str:token>/", views.find_booking_results, name="find_booking_results"),
    path("khalti/callback/", views.khalti_callback, name="khalti_callback"),
    path("check-fonepay-status/", views.check_fonepay_qr_status, name="check_fonepay_qr_status"),

    # Tickets
    path("success/<uuid:ticket_id>/", views.ticket_success, name="ticket_success"),
    path("ticket/<uuid:ticket_id>/download/", views.download_ticket_png, name="download_ticket_png"),
    path("ticket/<uuid:ticket_id>/ticket.pdf", views.ticket_pdf, name="ticket_pdf"),

    # QR scanner (staff and approved organizers)
    path("scanner/", views.scanner_page, name="scanner_page"),
    path("api/verify-ticket/", views.verify_ticket, name="verify_ticket"),
    path("scanner/my-scans/", views.scanner_log, name="scanner_log"),

    # Organizer panel
    path("organizer/apply/", org.organizer_apply, name="organizer_apply"),
    path("organizer/", org.dashboard, name="organizer_dashboard"),
    path("organizer/events/", org.event_list, name="organizer_events"),
    path("organizer/events/new/", org.event_create, name="organizer_event_create"),
    path("organizer/events/<int:pk>/edit/", org.event_edit, name="organizer_event_edit"),
    path("organizer/events/<int:pk>/images/<int:image_id>/delete/", org.event_image_delete,
         name="organizer_event_image_delete"),
    path("organizer/events/<int:pk>/cancel/", org.event_cancel, name="organizer_event_cancel"),
    path("organizer/events/<int:pk>/delete/", org.event_delete, name="organizer_event_delete"),
    path("organizer/events/<int:pk>/visibility/", org.event_visibility, name="organizer_event_visibility"),
    path("organizer/events/<int:pk>/attendees/", org.attendees, name="organizer_attendees"),
    path("organizer/events/<int:pk>/settlement/", org.settlement, name="organizer_settlement"),
    path("organizer/events/<int:pk>/report/", org.event_report_view, name="organizer_event_report"),
    path("organizer/events/<int:pk>/notify/", org.event_notify, name="organizer_event_notify"),
    path("organizer/reports/", org.reports, name="organizer_reports"),
    path("organizer/offline-tickets/", org.offline_tickets, name="organizer_offline"),
    path("organizer/coupons/", org.coupons, name="organizer_coupons"),
    path("organizer/coupons/<int:pk>/toggle/", org.coupon_toggle, name="organizer_coupon_toggle"),
    path("organizer/gate-staff/", org.gate_staff_list, name="organizer_gate_staff"),
    path("organizer/gate-staff/<int:pk>/", org.gate_staff_detail, name="organizer_gate_staff_detail"),

    # Admin dashboard (statistics + approval queues; full management lives in /admin/)
    path("panel/", views.panel_dashboard, name="panel_dashboard"),
    path("panel/sales/", views.sales_report, name="sales_report"),
    path("panel/refunds/", views.refunds, name="panel_refunds"),
    path("panel/organizers/", views.panel_organizers, name="panel_organizers"),
    path("panel/sales/event/<int:pk>/commission/", views.event_commission, name="event_commission"),
    path("panel/sales/event/<int:pk>/settlement/", views.settlement, name="event_settlement"),
    path("panel/sales/event/<int:pk>/report/", views.event_report_view, name="event_report"),
    path("panel/offline-qr/", views.offline_batches, name="offline_batches"),
    path("panel/offline-qr/<int:pk>/sheet.pdf", views.offline_sheet, name="offline_sheet"),
    path("panel/offline-qr/<int:pk>/tickets.pdf", views.offline_tickets, name="offline_tickets"),
    path("panel/offline-qr/<int:pk>/void/", views.offline_void, name="offline_void"),
    path("panel/offline-qr/designs/<int:pk>/delete/", views.offline_design_delete, name="offline_design_delete"),
    path("panel/offline-qr/designs/template.<str:fmt>", views.offline_design_template, name="offline_design_template"),
    path("panel/<str:kind>/<int:pk>/<str:action>/", views.panel_action, name="panel_action"),
]
