from django.urls import path
from django.views.decorators.csrf import csrf_exempt
from . import views

app_name = 'payments_app'

urlpatterns = [
    path('payments/', views.PaymentsView.as_view(), name='payments'),
    path('payment/<str:payment_type>/', views.PaymentFormView.as_view(), name='payment_form'),
    path('payment/<str:payment_type>/<int:pk>/', views.PaymentFormView.as_view(), name='payment_renewal'),
    path('checkout-session/', views.CheckoutSessionView.as_view(), name='checkout_session'),
    path('payments/paypal/confirm/', views.PayPalConfirmationView.as_view(), name='paypal_confirmation'),
    path('payments/paypal/simulated/<uuid:pk>/', views.SimulatedPayPalView.as_view(), name='simulated_paypal'),
    path('payments/status/<uuid:pk>/', views.PaymentStatusView.as_view(), name='payment_status'),
    path('payments/status/<uuid:pk>/cancel/', views.PaymentCancellationView.as_view(), name='payment_cancel'),
    path('payments/status/<uuid:pk>/resume/', views.ResumePaymentView.as_view(), name='payment_resume'),
    path('payments/status/<uuid:pk>/paypal-finalize/', views.FinalizePayPalView.as_view(), name='paypal_finalize'),
    path('webhook-paypal/', csrf_exempt(views.WebhookPayPalView.as_view()), name='webhook_paypal'),
]
