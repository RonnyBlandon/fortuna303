from django.contrib import admin
from .models import VpsPayment, TraderPayment, ForexPlanPayment, StockPlanPayment
from .notifications import invoice_mail

class PaymentAdmin(admin.ModelAdmin):
    list_display = ('id', 'created_date', 'expiration', 'total', 'status', 'id_user')
    list_filter = ('status', 'payment_method', 'created_date', 'expiration')
    search_fields = ('created_date', 'expiration',)

    def resend_invoice_email(self, request, queryset):
        for invoice in queryset:
            _, mail = invoice_mail(invoice)
            mail.send(fail_silently=False)
        
        self.message_user(request, "Los correos de las facturas se han reenviado.")
    
    actions = [resend_invoice_email]


class ForexPlanPaymentAdmin(PaymentAdmin):
    list_display = ('id', 'created_date', 'expiration', 'total', 'status', 'plan_type', 'id_user')
    list_filter = ('status', 'payment_method', 'plan_type', 'created_date')
    search_fields = ('created_date', 'expiration',)


class StockPlanPaymentAdmin(PaymentAdmin):
    list_display = ('id', 'created_date', 'expiration', 'total', 'status', 'id_user')
    list_filter = ('status', 'payment_method', 'created_date')
    search_fields = ('created_date', 'expiration',)


admin.site.register(VpsPayment, PaymentAdmin)
admin.site.register(TraderPayment, PaymentAdmin)
admin.site.register(ForexPlanPayment, ForexPlanPaymentAdmin)
admin.site.register(StockPlanPayment, StockPlanPaymentAdmin)
