import logging, random, uuid
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from .crypto import encrypt_token
from .integrations import (get_adapter, validate_for_platform, PublishError,
    TokenExpiredError, RateLimitError, UnknownOutcomeError)
from .models import (Plan, Workspace, Profile, Subscription, ScheduledPost, PublishAttempt,
                     Notification, AuditLog, WorkerHeartbeat)

log=logging.getLogger("core")

DEFAULT_PLANS=[
 dict(name="Free",slug="free",price_cents=0,max_connected_accounts=1,max_scheduled_per_month=10,
      max_storage_bytes=100*1024*1024,bulk_scheduling=False,recurring_queues=False,analytics=False,max_workspaces=1,sort_order=1),
 dict(name="Starter",slug="starter",price_cents=1200,max_connected_accounts=5,max_scheduled_per_month=200,
      max_storage_bytes=5*1024**3,bulk_scheduling=True,recurring_queues=True,analytics=False,max_workspaces=1,sort_order=2),
 dict(name="Professional",slug="professional",price_cents=2900,max_connected_accounts=25,max_scheduled_per_month=2000,
      max_storage_bytes=50*1024**3,bulk_scheduling=True,recurring_queues=True,analytics=True,max_workspaces=5,sort_order=3),
]

def ensure_plans():
    for data in DEFAULT_PLANS:
        Plan.objects.update_or_create(slug=data["slug"],defaults=data)

def ensure_workspace(user):
    Profile.objects.get_or_create(user=user)
    ws=user.workspaces.order_by("id").first()
    if ws is None:
        ws=Workspace.objects.create(owner=user,name=f"{user.get_username()}'s workspace")
    if not hasattr(ws,"subscription") or ws.subscription is None:
        ensure_plans()
        Subscription.objects.get_or_create(workspace=ws,defaults={"plan":Plan.objects.get(slug="free")})
    return ws

def user_timezone(user):
    try:
        return ZoneInfo(user.profile.timezone or "UTC")
    except (ZoneInfoNotFoundError, AttributeError):
        return ZoneInfo("UTC")

def audit(user,action,obj=None,request=None,**metadata):
    AuditLog.objects.create(user=user if getattr(user,"is_authenticated",False) else None,action=action,
        object_type=obj.__class__.__name__ if obj else "",object_id=str(getattr(obj,"pk","") or ""),
        metadata=metadata,ip_address=(request.META.get("REMOTE_ADDR") if request else None))

def notify(workspace,title,body="",level="info",link=""):
    return Notification.objects.create(workspace=workspace,title=title,body=body,level=level,link=link)

class QuotaError(Exception): pass

def storage_used(workspace):
    return workspace.drafts.aggregate(total=Sum("size_bytes"))["total"] or 0

def scheduled_this_month(workspace):
    now=timezone.now(); start=now.replace(day=1,hour=0,minute=0,second=0,microsecond=0)
    return workspace.scheduled_posts.filter(created_at__gte=start).exclude(state="cancelled").count()

ENTITLED_STATUSES={"active","trialing"}
def effective_plan(workspace):
    """Plan whose limits actually apply, from authoritative subscription
    status (set only by verified Stripe webhooks / admin). A canceled,
    unpaid or incomplete subscription falls back to Free limits even if
    the stored plan row still names a paid plan. past_due keeps paid
    limits during Stripe's dunning grace until the period ends."""
    sub=workspace.subscription
    if sub.status in ENTITLED_STATUSES:
        return sub.plan
    if sub.status=="past_due" and (sub.current_period_end is None
                                   or sub.current_period_end>timezone.now()):
        return sub.plan
    return Plan.objects.filter(slug="free").first() or sub.plan

def check_account_quota(workspace):
    plan=effective_plan(workspace)
    count=workspace.social_accounts.exclude(status="disconnected").count()
    if count>=plan.max_connected_accounts:
        raise QuotaError(f"Your {plan.name} plan allows {plan.max_connected_accounts} connected account(s). Upgrade to connect more.")

def check_storage_quota(workspace, additional_bytes):
    plan=effective_plan(workspace)
    if storage_used(workspace)+additional_bytes>plan.max_storage_bytes:
        raise QuotaError(f"Storage quota exceeded for {plan.name} plan ({plan.max_storage_bytes//(1024*1024)} MB).")

def check_schedule_quota(workspace, additional=1):
    plan=effective_plan(workspace)
    if scheduled_this_month(workspace)+additional>plan.max_scheduled_per_month:
        raise QuotaError(f"Monthly scheduled-post limit reached for {plan.name} plan ({plan.max_scheduled_per_month}).")

def localize_schedule(user, date_value, time_value):
    """Combine a date + time in the user's timezone -> aware UTC datetime."""
    tz=user_timezone(user)
    local=datetime.combine(date_value,time_value,tzinfo=tz)
    return local.astimezone(ZoneInfo("UTC"))

@transaction.atomic
def bulk_schedule(user, workspace, drafts, accounts, start_date, at_time, interval_days=1,
                  per_day=1, caption_overrides=None):
    """Distribute drafts across dates/accounts: per_day drafts per interval,
    each draft to every selected account. Returns created ScheduledPosts."""
    plan=effective_plan(workspace)
    if len(drafts)>1 and not plan.bulk_scheduling:
        raise QuotaError(f"Bulk scheduling requires a plan with bulk scheduling (current: {plan.name}).")
    if interval_days>0 and len(drafts)>per_day and not plan.recurring_queues and len(drafts)>1:
        # Recurring distribution across days is a recurring-queue feature.
        raise QuotaError(f"Recurring queues require Starter or Professional (current: {plan.name}).")
    total=len(drafts)*len(accounts)
    check_schedule_quota(workspace,total)
    caption_overrides=caption_overrides or {}
    series=uuid.uuid4(); created=[]; errors=[]
    max_pos=workspace.scheduled_posts.order_by("-position").values_list("position",flat=True).first() or 0
    for idx,draft in enumerate(drafts):
        day_offset=(idx//max(per_day,1))*max(interval_days,1)
        when=localize_schedule(user,start_date+timedelta(days=day_offset),at_time)
        for account in accounts:
            override=caption_overrides.get(account.platform,"")
            errs=validate_for_platform(draft,account.platform,override or None)
            if errs:
                errors.append(f"{draft.title} -> {account}: {'; '.join(errs)}"); continue
            max_pos+=1
            created.append(ScheduledPost.objects.create(
                workspace=workspace,draft=draft,account=account,caption_override=override,
                scheduled_at=when,state="scheduled",position=max_pos,series_id=series,
                recurrence_rule=f"every {interval_days}d x{per_day}/day" if len(drafts)>1 else "",
                idempotency_key=f"{series}:{draft.id}:{account.id}"))
    return created,errors

LEASE_SECONDS=int(getattr(settings,"PUBLISH_LEASE_SECONDS",900))
MAX_STATUS_CHECKS=int(getattr(settings,"MAX_STATUS_CHECKS",60))
STATUS_POLL_BASE_SECONDS=30
STATUS_POLL_MAX_SECONDS=900

def _backoff_seconds(attempts, retry_after=None):
    """Exponential backoff with full jitter; Retry-After wins when given."""
    if retry_after:
        return max(1,int(retry_after))
    cap=min(60*(2**max(attempts,1)),3600)
    return max(5,int(random.uniform(cap/2,cap)))

def claim_post(post_id):
    """Atomically claim a due post under a lease. Returns post or None if
    another worker claimed it first (single conditional UPDATE)."""
    now=timezone.now(); token=uuid.uuid4().hex
    updated=(ScheduledPost.objects.filter(id=post_id,state="scheduled",paused=False)
             .filter(scheduled_at__lte=now)
             .update(state="publishing",locked_at=now,lock_token=token,
                     heartbeat_at=now,lease_expires_at=now+timedelta(seconds=LEASE_SECONDS)))
    if not updated: return None
    return ScheduledPost.objects.select_related("draft","account","workspace").get(id=post_id)

def heartbeat(post):
    now=timezone.now()
    ScheduledPost.objects.filter(id=post.id,lock_token=post.lock_token).update(
        heartbeat_at=now,lease_expires_at=now+timedelta(seconds=LEASE_SECONDS))

def _release_lease(post):
    post.locked_at=None; post.lock_token=""; post.lease_expires_at=None

def _record_attempt(post,status,outcome="",error=None,metadata=None):
    attempt=PublishAttempt.objects.create(
        post=post,attempt_number=post.attempts,status=status,outcome=outcome,
        error_code=getattr(error,"code","") or "",
        error_message=str(error) if error else "",
        response_metadata=metadata or {},finished_at=timezone.now())
    return attempt

def _mark_published(post,platform_post_id,platform_post_url,metadata=None):
    post.state="published"; post.published_at=timezone.now(); post.outcome="published"
    post.platform_post_id=platform_post_id or post.platform_post_id
    post.platform_post_url=platform_post_url or post.platform_post_url
    post.last_error=""; post.last_error_code=""; post.next_status_check_at=None
    _release_lease(post); post.save()
    notify(post.workspace,"Post published",
           f"“{post.draft.title}” published to {post.account}.",level="success",link="/history/")
    audit(post.workspace.owner,"post.published",post,platform=post.account.platform,
          platform_post_id=post.platform_post_id)
    log.info("post_published post_id=%s platform=%s",post.id,post.account.platform)
    return post

def _mark_processing(post,result):
    """Platform accepted and is processing: persist async id, poll later.
    No success notification until the platform confirms publication."""
    post.state="processing"; post.outcome="processing"
    if result.platform_publish_id:
        post.platform_publish_id=result.platform_publish_id
    if result.platform_status:
        post.platform_status=result.platform_status
    post.status_checks=0
    post.next_status_check_at=timezone.now()+timedelta(seconds=STATUS_POLL_BASE_SECONDS)
    post.last_error=""; post.last_error_code=""
    _release_lease(post); post.save()
    audit(post.workspace.owner,"post.processing",post,platform=post.account.platform,
          platform_publish_id=post.platform_publish_id)
    log.info("post_processing post_id=%s platform=%s publish_id=%s",
             post.id,post.account.platform,post.platform_publish_id)
    return post

def _mark_needs_reconciliation(post,error):
    """Ambiguous outcome: platform may have accepted. Never auto-republish;
    a human (or a status check, when an async id exists) must reconcile."""
    post.state="needs_reconciliation"; post.outcome="unknown"
    post.last_error=str(error); post.last_error_code=getattr(error,"code","outcome_unknown")
    post.next_status_check_at=None
    _release_lease(post); post.save()
    notify(post.workspace,"Publishing needs review",
           f"“{post.draft.title}” to {post.account}: the platform may already "
           f"have accepted this post ({error}). It will not be retried "
           "automatically to avoid a duplicate. Check the platform, then "
           "resolve it in the queue.",level="warning",link="/queue/")
    audit(post.workspace.owner,"post.needs_reconciliation",post,
          platform=post.account.platform,code=post.last_error_code)
    log.warning("post_needs_reconciliation post_id=%s platform=%s code=%s",
                post.id,post.account.platform,post.last_error_code)
    return post

def _fail(post,error,retry_after=None):
    """Route a normalized failure outcome. Only `retryable` is retried
    (bounded, jittered backoff, Retry-After honored); rejected/permanent
    fail terminally; unknown goes to reconciliation."""
    post.last_error=str(error); post.last_error_code=error.code
    post.outcome=error.outcome
    _release_lease(post)
    if error.outcome=="unknown":
        return _mark_needs_reconciliation(post,error)
    if error.outcome=="retryable" and post.attempts<post.max_attempts:
        delay=_backoff_seconds(post.attempts,retry_after or error.retry_after)
        post.state="scheduled"
        post.next_attempt_at=timezone.now()+timedelta(seconds=delay)
        post.scheduled_at=post.next_attempt_at; post.save()
        log.warning("post_retry_scheduled post_id=%s code=%s attempt=%s delay_s=%s",
                    post.id,error.code,post.attempts,delay)
        return post
    post.state="failed"; post.next_attempt_at=None; post.next_status_check_at=None
    post.save()
    notify(post.workspace,"Publishing failed",
           f"“{post.draft.title}” to {post.account} failed: {error}",level="error",link="/failed/")
    audit(post.workspace.owner,"post.failed",post,code=error.code,outcome=error.outcome)
    log.warning("post_failed post_id=%s code=%s outcome=%s",post.id,error.code,error.outcome)
    return post

def _refresh_account_token(post,adapter):
    tokens=adapter.refresh(post.account)  # normalized errors propagate
    post.account.encrypted_access_token=encrypt_token(tokens.access_token)
    if tokens.refresh_token:  # rotation: always store the newest refresh token
        post.account.encrypted_refresh_token=encrypt_token(tokens.refresh_token)
    if tokens.expires_in:
        post.account.token_expires_at=timezone.now()+timedelta(seconds=int(tokens.expires_in))
    post.account.save()
    audit(post.workspace.owner,"account.token_refreshed",post.account,
          platform=post.account.platform)

def process_post(post):
    """Publish one claimed post. If an async platform id is already
    persisted, poll its status instead of initializing a second publish."""
    adapter=get_adapter(post.account.platform)
    if post.platform_publish_id and post.state in ("processing","publishing"):
        return poll_post_status(post,adapter)
    post.attempts+=1
    post.save(update_fields=["attempts","updated_at"])
    try:
        if post.workspace.queue_paused:
            raise PublishError("Queue is paused.",code="queue_paused",
                               outcome="retryable",retry_after=300)
        if post.account.status in ("disconnected","requires_reauthorization"):
            raise TokenExpiredError(f"Account {post.account} needs reauthorization.")
        if adapter is None or adapter.integration_status()=="not_configured":
            raise PublishError(f"{post.account.get_platform_display()} integration is not configured on this server.",
                               code="not_configured",outcome="permanent")
        integration_status=adapter.integration_status()
        if integration_status=="publishing_restricted":
            raise PublishError(f"{adapter.name} publishing is restricted by the platform approval configuration.",
                               code="publishing_restricted",outcome="permanent")
        if (integration_status=="awaiting_approval"
                and not adapter.can_publish_without_approval(post)):
            raise PublishError(
                f"{adapter.name} publishing is awaiting platform approval. "
                "This post is not eligible for an unaudited publishing exception.",
                code="awaiting_approval",outcome="permanent")
        errs=validate_for_platform(post.draft,post.account.platform,post.effective_caption)
        if errs:
            raise PublishError("; ".join(errs),code="validation_failed",outcome="permanent")
        if post.account.token_expired:
            if not post.account.encrypted_refresh_token:
                raise TokenExpiredError()
            _refresh_account_token(post,adapter)
        heartbeat(post)
        result=adapter.publish(post)
    except TokenExpiredError as e:
        post.account.status="requires_reauthorization"
        post.account.save(update_fields=["status","updated_at"])
        _record_attempt(post,"failed",outcome=e.outcome,error=e)
        return _fail(post,e)
    except RateLimitError as e:
        _record_attempt(post,"failed",outcome=e.outcome,error=e)
        return _fail(post,e,retry_after=e.retry_after)
    except PublishError as e:
        _record_attempt(post,"failed",outcome=e.outcome,error=e)
        return _fail(post,e)
    except Exception as e:  # never crash the worker loop on one post
        log.exception("Unexpected publish error for post %s",post.id)
        # An unexpected error mid-publish is ambiguous: the request may
        # have reached the platform. Reconcile, don't republish.
        err=UnknownOutcomeError(f"Unexpected error during publishing: {e}",
                                code="unexpected")
        _record_attempt(post,"failed",outcome="unknown",error=err)
        return _fail(post,err)
    _record_attempt(post,result.outcome,outcome=result.outcome,metadata=result.metadata)
    if result.outcome=="processing":
        return _mark_processing(post,result)
    return _mark_published(post,result.platform_post_id,result.platform_post_url,
                           result.metadata)

def poll_post_status(post,adapter=None):
    """One bounded status poll for an async (processing) post."""
    adapter=adapter or get_adapter(post.account.platform)
    post.status_checks+=1
    try:
        if post.account.token_expired and post.account.encrypted_refresh_token:
            _refresh_account_token(post,adapter)
        result=adapter.check_status(post)
    except TokenExpiredError as e:
        post.account.status="requires_reauthorization"
        post.account.save(update_fields=["status","updated_at"])
        _record_attempt(post,"failed",outcome=e.outcome,error=e)
        return _fail(post,e)
    except PublishError as e:
        # Status-check failures are safe to retry (no publish is sent),
        # bounded by MAX_STATUS_CHECKS below.
        result=None
        log.warning("status_check_error post_id=%s code=%s",post.id,e.code)
        if post.status_checks>=MAX_STATUS_CHECKS:
            _record_attempt(post,"failed",outcome="unknown",error=e)
            return _mark_needs_reconciliation(post,UnknownOutcomeError(
                f"Status checks exhausted ({MAX_STATUS_CHECKS}); last error: {e}"))
        delay=_backoff_seconds(min(post.status_checks,6),e.retry_after)
        post.state="processing"; post.next_status_check_at=timezone.now()+timedelta(seconds=delay)
        _release_lease(post); post.save()
        return post
    _record_attempt(post,result.outcome,outcome=result.outcome,
                    error=PublishError(result.message,code="platform_status")
                    if result.outcome in ("rejected","unknown") and result.message else None,
                    metadata=result.metadata)
    if result.platform_status:
        post.platform_status=result.platform_status
    if result.outcome=="published":
        return _mark_published(post,result.platform_post_id,result.platform_post_url,
                               result.metadata)
    if result.outcome=="rejected":
        err=PublishError(result.message or "Platform rejected the post.",
                         code="platform_rejected",outcome="rejected")
        return _fail(post,err)
    if result.outcome=="processing":
        if post.status_checks>=MAX_STATUS_CHECKS:
            return _mark_needs_reconciliation(post,UnknownOutcomeError(
                f"Platform still processing after {MAX_STATUS_CHECKS} status "
                "checks; manual review required."))
        delay=min(STATUS_POLL_BASE_SECONDS*(2**min(post.status_checks,5)),
                  STATUS_POLL_MAX_SECONDS)
        post.state="processing"; post.outcome="processing"
        post.next_status_check_at=timezone.now()+timedelta(seconds=delay)
        _release_lease(post); post.save()
        return post
    # unknown status mapping: bounded retries, then reconciliation
    if post.status_checks>=MAX_STATUS_CHECKS:
        return _mark_needs_reconciliation(post,UnknownOutcomeError(
            result.message or "Platform returned an unrecognized status."))
    delay=min(STATUS_POLL_BASE_SECONDS*(2**min(post.status_checks,5)),
              STATUS_POLL_MAX_SECONDS)
    post.state="processing"
    post.next_status_check_at=timezone.now()+timedelta(seconds=delay)
    _release_lease(post); post.save()
    return post

def recover_stale_posts(now=None):
    """Reconcile posts stuck in `publishing` past their lease (worker crash
    / restart). With a persisted async id -> resume polling. Without one,
    the platform may have accepted it -> needs_reconciliation. A stale
    post is NEVER automatically republished."""
    now=now or timezone.now()
    stale=list(ScheduledPost.objects.filter(state="publishing")
               .filter(lease_expires_at__isnull=False,lease_expires_at__lte=now)
               .select_related("draft","account","workspace"))
    # Legacy rows with no lease: treat locked_at older than the lease window.
    legacy=list(ScheduledPost.objects.filter(state="publishing",lease_expires_at__isnull=True,
                locked_at__lte=now-timedelta(seconds=LEASE_SECONDS))
                .select_related("draft","account","workspace"))
    recovered=[]
    for post in stale+legacy:
        audit(post.workspace.owner,"post.stale_recovered",post,
              platform=post.account.platform,
              had_platform_id=bool(post.platform_publish_id))
        log.warning("stale_post_recovered post_id=%s platform=%s had_platform_id=%s",
                    post.id,post.account.platform,bool(post.platform_publish_id))
        if post.platform_publish_id:
            post.state="processing"; post.outcome="processing"
            post.next_status_check_at=now
            _release_lease(post); post.save()
            recovered.append(post)
        else:
            recovered.append(_mark_needs_reconciliation(post,UnknownOutcomeError(
                "Worker stopped mid-publish (lease expired) before the outcome "
                "was recorded; the platform may have accepted this post.",
                code="stale_publishing")))
    return recovered

def claim_status_check(post_id):
    """Atomically claim one due status poll (prevents double media_publish)."""
    now=timezone.now(); token=uuid.uuid4().hex
    updated=(ScheduledPost.objects.filter(id=post_id,state="processing",
             next_status_check_at__isnull=False,next_status_check_at__lte=now)
             .update(state="publishing",locked_at=now,lock_token=token,
                     heartbeat_at=now,lease_expires_at=now+timedelta(seconds=LEASE_SECONDS),
                     next_status_check_at=None))
    if not updated: return None
    return ScheduledPost.objects.select_related("draft","account","workspace").get(id=post_id)

def process_due(limit=50):
    WorkerHeartbeat.beat("publisher")
    recover_stale_posts()
    now=timezone.now()
    results=[]
    # Async status polls first (they finish already-accepted posts).
    poll_ids=list(ScheduledPost.objects.filter(state="processing",
                  next_status_check_at__isnull=False,next_status_check_at__lte=now)
                  .order_by("next_status_check_at").values_list("id",flat=True)[:limit])
    for pid in poll_ids:
        post=claim_status_check(pid)
        if post is not None:
            results.append(poll_post_status(post))
    due_ids=list(ScheduledPost.objects.filter(state="scheduled",paused=False,scheduled_at__lte=now,
                 workspace__queue_paused=False).order_by("scheduled_at","position")
                 .values_list("id",flat=True)[:limit])
    for pid in due_ids:
        post=claim_post(pid)
        if post is not None:
            results.append(process_post(post))
    return results

def queue_stats(workspace=None):
    qs=ScheduledPost.objects.all()
    if workspace is not None: qs=qs.filter(workspace=workspace)
    return {state:qs.filter(state=state).count() for state in
            ["draft","scheduled","publishing","processing","needs_reconciliation",
             "published","failed","cancelled"]}

def ops_stats():
    """Operational snapshot for admin dashboard / ops_report command."""
    from .models import BillingEvent, SocialAccount, Draft
    now=timezone.now()
    day_ago=now-timedelta(hours=24)
    heartbeats={h.name:h.last_seen_at for h in WorkerHeartbeat.objects.all()}
    return {
        "queue":queue_stats(),
        "stale_publishing":ScheduledPost.objects.filter(
            state="publishing",lease_expires_at__lte=now).count(),
        "needs_reconciliation":ScheduledPost.objects.filter(
            state="needs_reconciliation").count(),
        "attempts_24h":PublishAttempt.objects.filter(started_at__gte=day_ago).count(),
        "failures_24h":PublishAttempt.objects.filter(
            started_at__gte=day_ago,status="failed").count(),
        "unknown_outcomes_24h":PublishAttempt.objects.filter(
            started_at__gte=day_ago,outcome="unknown").count(),
        "accounts_requiring_reauthorization":SocialAccount.objects.filter(
            status="requires_reauthorization").count(),
        "tokens_expiring_7d":SocialAccount.objects.filter(
            token_expires_at__isnull=False,token_expires_at__lte=now+timedelta(days=7),
            token_expires_at__gt=now).exclude(status="disconnected").count(),
        "storage_bytes_total":Draft.objects.aggregate(t=Sum("size_bytes"))["t"] or 0,
        "billing_events_unprocessed":BillingEvent.objects.filter(
            processed_at__isnull=True).count(),
        "worker_heartbeats":{k:v.isoformat() for k,v in heartbeats.items()},
    }

# ---- Billing (implemented in core/billing.py; re-exported for compatibility)
from .billing import (BillingError, ManualBillingProvider, StripeBillingProvider,
                      billing_provider_name, get_billing_provider, stripe_configured)
