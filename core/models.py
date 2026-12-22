import os, secrets, uuid
from django.conf import settings
from django.db import models
from django.utils import timezone

PLATFORMS = [
    ("tiktok","TikTok"),("facebook","Facebook Page"),("instagram","Instagram Professional"),
    ("youtube","YouTube"),("x","X"),("linkedin","LinkedIn"),("mock","Mock (dev only)"),
]
ACCOUNT_STATUSES = [
    ("not_configured","Not configured"),("awaiting_approval","Awaiting approval"),
    ("connected","Connected"),("publishing_enabled","Publishing enabled"),
    ("publishing_restricted","Publishing restricted"),("requires_reauthorization","Requires reauthorization"),
    ("disconnected","Disconnected"),
]
POST_STATES = [("draft","Draft"),("scheduled","Scheduled"),("publishing","Publishing"),
    ("processing","Processing on platform"),("needs_reconciliation","Needs reconciliation"),
    ("published","Published"),("failed","Failed"),("cancelled","Cancelled")]
# Normalized publishing outcomes (see core.integrations.PublishError/PublishResult).
OUTCOMES = [("accepted","Accepted"),("processing","Processing"),("published","Published"),
    ("rejected","Definitely rejected"),("retryable","Retryable failure"),
    ("permanent","Permanent failure"),("unknown","Outcome unknown")]

class Plan(models.Model):
    name=models.CharField(max_length=80); slug=models.SlugField(unique=True)
    price_cents=models.PositiveIntegerField(default=0)
    max_connected_accounts=models.PositiveIntegerField(default=1)
    max_scheduled_per_month=models.PositiveIntegerField(default=10)
    max_storage_bytes=models.BigIntegerField(default=100*1024*1024)
    bulk_scheduling=models.BooleanField(default=False)
    recurring_queues=models.BooleanField(default=False)
    analytics=models.BooleanField(default=False)
    max_workspaces=models.PositiveIntegerField(default=1)
    sort_order=models.PositiveIntegerField(default=0); is_active=models.BooleanField(default=True)
    stripe_price_id=models.CharField(max_length=200,blank=True)
    def __str__(self): return self.name

class Workspace(models.Model):
    owner=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.CASCADE,related_name="workspaces")
    name=models.CharField(max_length=120,default="My workspace")
    queue_paused=models.BooleanField(default=False)
    created_at=models.DateTimeField(auto_now_add=True)
    def __str__(self): return self.name

class Profile(models.Model):
    user=models.OneToOneField(settings.AUTH_USER_MODEL,on_delete=models.CASCADE,related_name="profile")
    display_name=models.CharField(max_length=120,blank=True)
    timezone=models.CharField(max_length=64,default="UTC")
    email_verified=models.BooleanField(default=False)
    created_at=models.DateTimeField(auto_now_add=True)

class Subscription(models.Model):
    workspace=models.OneToOneField(Workspace,on_delete=models.CASCADE,related_name="subscription")
    plan=models.ForeignKey(Plan,on_delete=models.PROTECT,related_name="subscriptions")
    status=models.CharField(max_length=32,default="active")
    provider=models.CharField(max_length=32,default="manual")
    provider_customer_id=models.CharField(max_length=200,blank=True)
    provider_subscription_id=models.CharField(max_length=200,blank=True)
    current_period_start=models.DateTimeField(default=timezone.now)
    current_period_end=models.DateTimeField(null=True,blank=True)
    cancel_at_period_end=models.BooleanField(default=False)
    # Stripe event `created` of the last applied billing event; guards
    # against out-of-order webhook delivery regressing entitlements.
    last_billing_event_at=models.DateTimeField(null=True,blank=True)
    created_at=models.DateTimeField(auto_now_add=True); updated_at=models.DateTimeField(auto_now=True)

class SocialAccount(models.Model):
    workspace=models.ForeignKey(Workspace,on_delete=models.CASCADE,related_name="social_accounts")
    platform=models.CharField(max_length=32,choices=PLATFORMS)
    external_id=models.CharField(max_length=200)
    handle=models.CharField(max_length=200,blank=True); display_name=models.CharField(max_length=200,blank=True)
    status=models.CharField(max_length=40,choices=ACCOUNT_STATUSES,default="connected")
    encrypted_access_token=models.TextField(blank=True); encrypted_refresh_token=models.TextField(blank=True)
    token_expires_at=models.DateTimeField(null=True,blank=True)
    scopes=models.TextField(blank=True); metadata=models.JSONField(default=dict,blank=True)
    created_at=models.DateTimeField(auto_now_add=True); updated_at=models.DateTimeField(auto_now=True)
    class Meta:
        unique_together=[("workspace","platform","external_id")]
        ordering=["platform","handle"]
    def __str__(self): return f"{self.get_platform_display()}: {self.handle or self.external_id}"
    @property
    def token_expired(self):
        return bool(self.token_expires_at and self.token_expires_at <= timezone.now())

def draft_upload_path(instance, filename):
    ext=os.path.splitext(filename)[1].lower()[:10]
    return f"workspaces/{instance.workspace_id}/{uuid.uuid4().hex}{ext}"

class Draft(models.Model):
    KINDS=[("video","Video"),("image","Image"),("text","Text")]
    workspace=models.ForeignKey(Workspace,on_delete=models.CASCADE,related_name="drafts")
    kind=models.CharField(max_length=10,choices=KINDS)
    title=models.CharField(max_length=200)
    caption=models.TextField(blank=True); hashtags=models.CharField(max_length=500,blank=True)
    file=models.FileField(upload_to=draft_upload_path,null=True,blank=True)
    original_name=models.CharField(max_length=255,blank=True); mime_type=models.CharField(max_length=120,blank=True)
    size_bytes=models.BigIntegerField(default=0)
    width=models.PositiveIntegerField(null=True,blank=True); height=models.PositiveIntegerField(null=True,blank=True)
    duration_seconds=models.PositiveIntegerField(null=True,blank=True)
    created_at=models.DateTimeField(auto_now_add=True); updated_at=models.DateTimeField(auto_now=True)
    class Meta: ordering=["-created_at"]
    def __str__(self): return self.title
    @property
    def full_caption(self):
        return (self.caption.strip()+"\n"+self.hashtags.strip()).strip()

class ScheduledPost(models.Model):
    workspace=models.ForeignKey(Workspace,on_delete=models.CASCADE,related_name="scheduled_posts")
    draft=models.ForeignKey(Draft,on_delete=models.CASCADE,related_name="scheduled_posts")
    account=models.ForeignKey(SocialAccount,on_delete=models.CASCADE,related_name="scheduled_posts")
    caption_override=models.TextField(blank=True)
    scheduled_at=models.DateTimeField(); state=models.CharField(max_length=20,choices=POST_STATES,default="scheduled")
    position=models.IntegerField(default=0); paused=models.BooleanField(default=False)
    series_id=models.UUIDField(null=True,blank=True,db_index=True)
    recurrence_rule=models.CharField(max_length=200,blank=True)
    idempotency_key=models.CharField(max_length=80,unique=True,default=uuid.uuid4)
    attempts=models.PositiveIntegerField(default=0); max_attempts=models.PositiveIntegerField(default=3)
    next_attempt_at=models.DateTimeField(null=True,blank=True)
    locked_at=models.DateTimeField(null=True,blank=True); lock_token=models.CharField(max_length=80,blank=True)
    # Publishing lease: a worker owns the post until lease_expires_at.
    # Expired lease + no platform id = ambiguous outcome (never auto-republish).
    lease_expires_at=models.DateTimeField(null=True,blank=True)
    heartbeat_at=models.DateTimeField(null=True,blank=True)
    outcome=models.CharField(max_length=20,choices=OUTCOMES,blank=True,default="")
    # Async platforms (TikTok publish_id, Instagram container id): persisted
    # before polling so restarts resume polling instead of re-initializing.
    platform_publish_id=models.CharField(max_length=300,blank=True)
    platform_status=models.CharField(max_length=80,blank=True)
    status_checks=models.PositiveIntegerField(default=0)
    next_status_check_at=models.DateTimeField(null=True,blank=True)
    # YouTube resumable upload session (internal only, never rendered).
    upload_session_url=models.URLField(max_length=1000,blank=True)
    upload_offset=models.BigIntegerField(default=0)
    last_error=models.TextField(blank=True); last_error_code=models.CharField(max_length=80,blank=True)
    platform_post_id=models.CharField(max_length=300,blank=True); platform_post_url=models.URLField(blank=True)
    # TikTok Content Sharing Guidelines: per-post settings the creator must
    # choose/confirm explicitly. Blank/False = not chosen yet (never preselected).
    tiktok_privacy_level=models.CharField(max_length=40,blank=True,default="")
    tiktok_allow_comment=models.BooleanField(default=False)
    tiktok_allow_duet=models.BooleanField(default=False)
    tiktok_allow_stitch=models.BooleanField(default=False)
    tiktok_brand_organic=models.BooleanField(default=False)
    tiktok_brand_content=models.BooleanField(default=False)
    tiktok_music_confirmed_at=models.DateTimeField(null=True,blank=True)
    tiktok_settings_confirmed_at=models.DateTimeField(null=True,blank=True)
    published_at=models.DateTimeField(null=True,blank=True)
    created_at=models.DateTimeField(auto_now_add=True); updated_at=models.DateTimeField(auto_now=True)
    class Meta: ordering=["scheduled_at","position","id"]
    @property
    def tiktok_settings_complete(self):
        return bool(self.tiktok_privacy_level and self.tiktok_music_confirmed_at
                    and self.tiktok_settings_confirmed_at)
    @property
    def effective_caption(self):
        return self.caption_override.strip() or self.draft.full_caption

class PublishAttempt(models.Model):
    post=models.ForeignKey(ScheduledPost,on_delete=models.CASCADE,related_name="publish_attempts")
    attempt_number=models.PositiveIntegerField(); status=models.CharField(max_length=20)
    outcome=models.CharField(max_length=20,choices=OUTCOMES,blank=True,default="")
    error_code=models.CharField(max_length=80,blank=True); error_message=models.TextField(blank=True)
    response_metadata=models.JSONField(default=dict,blank=True)
    started_at=models.DateTimeField(auto_now_add=True); finished_at=models.DateTimeField(null=True,blank=True)

class Notification(models.Model):
    workspace=models.ForeignKey(Workspace,on_delete=models.CASCADE,related_name="notifications")
    title=models.CharField(max_length=200); body=models.TextField(blank=True)
    level=models.CharField(max_length=20,default="info"); link=models.CharField(max_length=300,blank=True)
    is_read=models.BooleanField(default=False); created_at=models.DateTimeField(auto_now_add=True)
    class Meta: ordering=["-created_at"]

class AuditLog(models.Model):
    user=models.ForeignKey(settings.AUTH_USER_MODEL,null=True,blank=True,on_delete=models.SET_NULL,related_name="audit_logs")
    action=models.CharField(max_length=100); object_type=models.CharField(max_length=100,blank=True)
    object_id=models.CharField(max_length=100,blank=True); metadata=models.JSONField(default=dict,blank=True)
    ip_address=models.GenericIPAddressField(null=True,blank=True); created_at=models.DateTimeField(auto_now_add=True)
    class Meta: ordering=["-created_at"]

class OAuthState(models.Model):
    user=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.CASCADE,related_name="oauth_states")
    platform=models.CharField(max_length=32); state=models.CharField(max_length=100,unique=True)
    # PKCE verifier (Fernet-encrypted), bound to this state+user, one-time use.
    encrypted_code_verifier=models.TextField(blank=True)
    expires_at=models.DateTimeField(); used_at=models.DateTimeField(null=True,blank=True)
    created_at=models.DateTimeField(auto_now_add=True)
    @classmethod
    def issue(cls,user,platform):
        from datetime import timedelta
        return cls.objects.create(user=user,platform=platform,state=secrets.token_urlsafe(32),
                                  expires_at=timezone.now()+timedelta(minutes=10))
    def is_valid(self):
        return self.used_at is None and self.expires_at>timezone.now()
    @classmethod
    def cleanup_expired(cls):
        deleted,_=cls.objects.filter(expires_at__lte=timezone.now()).delete()
        return deleted

class BillingEvent(models.Model):
    """Processed payment-provider webhook events, for idempotency.
    Stores only ids/type/minimal metadata — never secrets or card data."""
    provider=models.CharField(max_length=32,default="stripe")
    event_id=models.CharField(max_length=200,unique=True)
    event_type=models.CharField(max_length=120)
    metadata=models.JSONField(default=dict,blank=True)
    processed_at=models.DateTimeField(null=True,blank=True)
    created_at=models.DateTimeField(auto_now_add=True)
    class Meta: ordering=["-created_at"]


class PendingMetaConnection(models.Model):
    """Short-lived stash between Meta OAuth callback and Page/IG selection.
    Page access tokens are Fernet-encrypted inside `candidates` and are
    never rendered to the browser. Expires quickly; deleted on selection."""
    user=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.CASCADE,related_name="pending_meta_connections")
    workspace=models.ForeignKey(Workspace,on_delete=models.CASCADE,related_name="pending_meta_connections")
    platform=models.CharField(max_length=32)  # facebook | instagram
    candidates=models.JSONField(default=list,blank=True)
    scopes=models.TextField(blank=True)
    expires_at=models.DateTimeField()
    created_at=models.DateTimeField(auto_now_add=True)
    def is_valid(self):
        return self.expires_at>timezone.now()


class WorkerHeartbeat(models.Model):
    """Last-seen record per worker process, for ops health monitoring."""
    name=models.CharField(max_length=100,unique=True)
    last_seen_at=models.DateTimeField(auto_now=True)
    metadata=models.JSONField(default=dict,blank=True)
    @classmethod
    def beat(cls,name,**metadata):
        obj,_=cls.objects.update_or_create(name=name,defaults={"metadata":metadata})
        return obj
