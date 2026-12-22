from django.contrib import admin
from .models import (Plan,Workspace,Profile,Subscription,SocialAccount,Draft,
                     ScheduledPost,PublishAttempt,Notification,AuditLog,BillingEvent)

@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display=["name","price_cents","stripe_price_id","max_connected_accounts","max_scheduled_per_month","is_active"]

@admin.register(SocialAccount)
class SocialAccountAdmin(admin.ModelAdmin):
    # Tokens are never displayed, even to admins.
    list_display=["platform","handle","status","workspace","token_expires_at"]
    exclude=["encrypted_access_token","encrypted_refresh_token"]
    readonly_fields=["metadata","created_at","updated_at"]

@admin.register(ScheduledPost)
class ScheduledPostAdmin(admin.ModelAdmin):
    list_display=["draft","account","scheduled_at","state","attempts","last_error_code"]
    list_filter=["state","account__platform"]
    readonly_fields=["idempotency_key","lock_token","locked_at"]

@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display=["created_at","user","action","object_type","object_id"]
    readonly_fields=[f.name for f in AuditLog._meta.fields]

for model in [Workspace,Profile,Subscription,Draft,PublishAttempt,Notification]:
    admin.site.register(model)

@admin.register(BillingEvent)
class BillingEventAdmin(admin.ModelAdmin):
    list_display=["created_at","event_type","event_id","processed_at"]
    list_filter=["event_type"]
    readonly_fields=[f.name for f in BillingEvent._meta.fields]
