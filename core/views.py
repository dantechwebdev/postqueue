import calendar as cal_module, hashlib, hmac, json, os
from datetime import date, timedelta
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login, logout
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core import signing
from django.core.cache import cache
from django.core.mail import send_mail
from django.db.models import Q, Sum
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from .crypto import encrypt_token, decrypt_token
from .forms import RegisterForm, ProfileForm, DraftForm, BulkScheduleForm, VIDEO_EXT, IMAGE_EXT
from .integrations import (ADAPTERS, REAL_PLATFORMS, TIKTOK_PRIVACY_LEVELS, get_adapter,
    validate_for_platform, PublishError, pkce_verifier, verify_facebook_page,
    verify_instagram_account, exchange_meta_long_lived)
from .models import (Plan, Draft, SocialAccount, ScheduledPost, Notification, AuditLog,
    OAuthState, PendingMetaConnection)
from . import billing as billing_svc
from .media_validation import probe_video
from .services import (ensure_workspace, ensure_plans, audit, notify, storage_used, ops_stats,
    scheduled_this_month, check_account_quota, check_storage_quota, check_schedule_quota, effective_plan,
    bulk_schedule, localize_schedule, queue_stats, QuotaError, get_billing_provider, user_timezone)

User=get_user_model()
VERIFY_SALT="email-verify"

def ws(request): return ensure_workspace(request.user)

def rate_limited(request,key,limit=10,window=300):
    ip=request.META.get("REMOTE_ADDR","unknown")
    cache_key=f"rl:{key}:{ip}:{request.POST.get('username','')}"
    count=cache.get(cache_key,0)
    if count>=limit: return True
    cache.set(cache_key,count+1,window); return False

def landing(request):
    if request.user.is_authenticated: return redirect("dashboard")
    ensure_plans()
    return render(request,"core/landing.html",{"plans":Plan.objects.filter(is_active=True)})

LEGAL_UPDATED="21 December 2026"
def _legal_ctx():
    return {"entity":settings.LEGAL_ENTITY_NAME,"support_email":settings.SUPPORT_EMAIL,
            "updated":LEGAL_UPDATED,"site_url":settings.SITE_URL}
def privacy(request):
    return render(request,"core/privacy.html",_legal_ctx())
def terms(request):
    return render(request,"core/terms.html",_legal_ctx())
def data_deletion(request):
    return render(request,"core/data_deletion.html",_legal_ctx())

def register(request):
    if request.method=="POST":
        if rate_limited(request,"register",5,600):
            messages.error(request,"Too many attempts. Try again later."); return redirect("register")
        form=RegisterForm(request.POST)
        if form.is_valid():
            user=form.save(commit=False); user.email=form.cleaned_data["email"]; user.is_active=False; user.save()
            workspace=ensure_workspace(user)
            user.profile.timezone=form.cleaned_data["timezone"]; user.profile.save()
            send_verification(request,user); audit(user,"user.registered",user,request)
            messages.success(request,"Account created. Check your email to verify your account.")
            return redirect("login")
    else:
        form=RegisterForm()
    return render(request,"registration/register.html",{"form":form})

def send_verification(request,user):
    token=signing.dumps({"uid":user.pk},salt=VERIFY_SALT)
    link=f"{settings.SITE_URL}/verify-email/{token}/"
    send_mail("Verify your email",f"Welcome! Verify your account:\n{link}\nThis link expires in 3 days.",
              settings.DEFAULT_FROM_EMAIL,[user.email],fail_silently=True)
    if settings.DEBUG:
        messages.info(request,f"[dev] Verification link: {link}")
    return link

def verify_email(request,token):
    try:
        data=signing.loads(token,salt=VERIFY_SALT,max_age=60*60*24*3)
        user=User.objects.get(pk=data["uid"])
    except Exception:
        messages.error(request,"That verification link is invalid or expired."); return redirect("login")
    user.is_active=True; user.save(update_fields=["is_active"])
    ensure_workspace(user); user.profile.email_verified=True; user.profile.save()
    audit(user,"user.email_verified",user,request)
    messages.success(request,"Email verified. You can now log in."); return redirect("login")

def resend_verification(request):
    if request.method=="POST" and not rate_limited(request,"resend",5,600):
        email=request.POST.get("email","")
        user=User.objects.filter(email__iexact=email).first()
        if user and not user.is_active: send_verification(request,user)
        messages.success(request,"If that account needs verification, a link has been sent.")
    return render(request,"registration/resend.html")

@login_required
def dashboard(request):
    workspace=ws(request); stats=queue_stats(workspace)
    upcoming=(workspace.scheduled_posts.filter(state="scheduled").select_related("draft","account")
              .order_by("scheduled_at")[:8])
    return render(request,"core/dashboard.html",{
        "workspace":workspace,"stats":stats,"upcoming":upcoming,
        "connected":workspace.social_accounts.exclude(status="disconnected").count(),
        "plan":workspace.subscription.plan,"storage_used":storage_used(workspace),
        "scheduled_month":scheduled_this_month(workspace),
        "unread":workspace.notifications.filter(is_read=False).count(),
        "tz":user_timezone(request.user)})

@login_required
def accounts(request):
    workspace=ws(request)
    rows=[]
    for platform in REAL_PLATFORMS+["mock"]:
        adapter=get_adapter(platform)
        rows.append({"platform":platform,"adapter":adapter,"status":adapter.integration_status(),
                     "accounts":workspace.social_accounts.filter(platform=platform)})
    return render(request,"core/accounts.html",{"rows":rows,"workspace":workspace,
        "mock_enabled":settings.MOCK_PUBLISHING})

@login_required
def oauth_start(request,platform):
    adapter=get_adapter(platform)
    if adapter is None or platform=="mock": raise Http404
    if adapter.integration_status()=="not_configured":
        messages.error(request,f"{adapter.name} is not configured on this server yet "
                               f"(missing {platform.upper()}_CLIENT_ID/SECRET). See README integration setup.")
        return redirect("accounts")
    try: check_account_quota(ws(request))
    except QuotaError as e: messages.error(request,str(e)); return redirect("accounts")
    OAuthState.cleanup_expired()
    state=OAuthState.issue(request.user,platform)
    verifier=""
    if adapter.uses_pkce:
        verifier=pkce_verifier()
        state.encrypted_code_verifier=encrypt_token(verifier)
        state.save(update_fields=["encrypted_code_verifier"])
    audit(request.user,"oauth.start",request=request,platform=platform)
    return redirect(adapter.build_authorize_url(state.state,code_verifier=verifier))

@login_required
def oauth_callback(request,platform):
    adapter=get_adapter(platform)
    if adapter is None: raise Http404
    state_value=request.GET.get("state",""); code=request.GET.get("code","")
    state=OAuthState.objects.filter(state=state_value,platform=platform,user=request.user).first()
    if state is None or not state.is_valid():
        messages.error(request,"OAuth state validation failed (expired or mismatched). Please reconnect.")
        audit(request.user,"oauth.state_invalid",request=request,platform=platform)
        return redirect("accounts")
    # Consume atomically: a replayed callback finds used_at already set.
    consumed=OAuthState.objects.filter(pk=state.pk,used_at__isnull=True,
                                       expires_at__gt=timezone.now()
                                       ).update(used_at=timezone.now())
    if not consumed:
        messages.error(request,"That authorization link was already used. Please reconnect.")
        audit(request.user,"oauth.state_replayed",request=request,platform=platform)
        return redirect("accounts")
    verifier=decrypt_token(state.encrypted_code_verifier)
    if adapter.uses_pkce and not verifier:
        messages.error(request,"Authorization session is missing its PKCE verifier. Please reconnect.")
        return redirect("accounts")
    if request.GET.get("error"):
        messages.error(request,f"{adapter.name} authorization was denied: {request.GET['error']}")
        return redirect("accounts")
    try:
        tokens=adapter.exchange_code(code,code_verifier=verifier)
    except PublishError as e:
        messages.error(request,f"Could not connect {adapter.name}: {e}"); return redirect("accounts")
    if platform in ("facebook","instagram"):
        return _meta_oauth_callback(request,adapter,platform,tokens)
    if not tokens.external_id:
        messages.error(request,f"{adapter.name} did not return an account ID; connection not saved.")
        return redirect("accounts")
    workspace=ws(request)
    expires=timezone.now()+timedelta(seconds=int(tokens.expires_in)) if tokens.expires_in else None
    account,created=SocialAccount.objects.update_or_create(
        workspace=workspace,platform=platform,external_id=tokens.external_id,
        defaults={"handle":tokens.handle,"display_name":tokens.display_name,
                  "status":"publishing_enabled" if adapter.integration_status()=="publishing_enabled" else adapter.integration_status(),
                  "encrypted_access_token":encrypt_token(tokens.access_token),
                  "encrypted_refresh_token":encrypt_token(tokens.refresh_token),
                  "token_expires_at":expires,"scopes":tokens.scopes or " ".join(adapter.scopes),
                  "metadata":tokens.metadata})
    audit(request.user,"account.connected",account,request,platform=platform)
    messages.success(request,f"{adapter.name} account connected.")
    return redirect("accounts")


def _meta_oauth_callback(request,adapter,platform,tokens):
    """Meta: the user token only identifies the person. Publishing targets a
    Page (Facebook) or Page-linked IG account, so fetch /me/accounts and let
    the user choose. Page tokens are stashed encrypted, never sent to browser."""
    user_token,_expires=exchange_meta_long_lived(adapter,tokens.access_token)
    try:
        pages=adapter.fetch_pages(user_token)
    except PublishError as e:
        messages.error(request,f"Could not list your Facebook Pages: {e}")
        return redirect("accounts")
    workspace=ws(request)
    candidates=[{"page_id":pg["page_id"],"page_name":pg["page_name"],
                 "tasks":pg.get("tasks") or [],
                 "ig_id":pg["ig_id"],"ig_username":pg["ig_username"],
                 "encrypted_page_token":encrypt_token(pg["page_access_token"])}
                for pg in pages if pg["page_id"]]
    pending=PendingMetaConnection.objects.create(
        user=request.user,workspace=workspace,platform=platform,
        candidates=candidates,scopes=tokens.scopes or " ".join(adapter.scopes),
        expires_at=timezone.now()+timedelta(minutes=15))
    audit(request.user,"account.meta_pages_fetched",pending,request,
          platform=platform,pages=len(candidates))
    return redirect("meta_select",pending_id=pending.id)

@login_required
def meta_select(request,pending_id):
    workspace=ws(request)
    pending=get_object_or_404(PendingMetaConnection,pk=pending_id,
                              user=request.user,workspace=workspace)
    if not pending.is_valid():
        pending.delete()
        messages.error(request,"That connection session expired. Please reconnect.")
        return redirect("accounts")
    adapter=get_adapter(pending.platform)
    if request.method=="POST":
        page_id=request.POST.get("page_id","")
        cand=next((c for c in pending.candidates if c["page_id"]==page_id),None)
        if cand is None:
            messages.error(request,"Please choose a Page from the list.")
            return redirect("meta_select",pending_id=pending.id)
        page_token=decrypt_token(cand.get("encrypted_page_token",""))
        if pending.platform=="instagram":
            if not cand.get("ig_id"):
                messages.error(request,
                    f"“{cand['page_name']}” has no Instagram Business/Creator account linked. "
                    "In Instagram, switch to a Business/Creator account and link it to this "
                    "Facebook Page (Page Settings → Linked accounts), then reconnect.")
                return redirect("meta_select",pending_id=pending.id)
            external_id=cand["ig_id"]; handle=cand.get("ig_username","")
            display=f"@{handle}" if handle else cand["page_name"]
            metadata={"page_id":cand["page_id"],"page_name":cand["page_name"]}
        else:
            external_id=cand["page_id"]; handle=cand["page_name"]; display=cand["page_name"]
            metadata={"page_id":cand["page_id"]}
        if not page_token:
            messages.error(request,"Meta did not return a Page access token for that Page. "
                                   "Make sure you manage the Page, then reconnect.")
            return redirect("accounts")
        tasks=cand.get("tasks") or []
        if tasks and not ({"CREATE_CONTENT","MANAGE","MODERATE"} & set(tasks)):
            messages.error(request,
                f"Your role on “{cand['page_name']}” does not include content "
                "creation. Ask a Page admin for a role that can publish, then reconnect.")
            return redirect("meta_select",pending_id=pending.id)
        try:
            verify_facebook_page(cand["page_id"],page_token)
            if pending.platform=="instagram":
                ig_info=verify_instagram_account(cand["ig_id"],page_token)
                metadata["account_type"]=ig_info.get("account_type","")
                if ig_info.get("ig_username"):
                    handle=ig_info["ig_username"]; display=f"@{handle}"
        except PublishError as e:
            messages.error(request,f"Could not verify that account with Meta: {e}")
            return redirect("meta_select",pending_id=pending.id)
        exists=workspace.social_accounts.filter(platform=pending.platform,
                                                external_id=external_id).exists()
        if not exists:
            try: check_account_quota(workspace)
            except QuotaError as e:
                messages.error(request,str(e)); return redirect("accounts")
        account,_=SocialAccount.objects.update_or_create(
            workspace=workspace,platform=pending.platform,external_id=external_id,
            defaults={"handle":handle,"display_name":display,
                      "status":"publishing_enabled" if adapter.approval()=="approved" else "connected",
                      "encrypted_access_token":encrypt_token(page_token),
                      "encrypted_refresh_token":"","token_expires_at":None,
                      "scopes":pending.scopes,"metadata":metadata})
        audit(request.user,"account.connected",account,request,platform=pending.platform)
        pending.delete()
        messages.success(request,f"{adapter.name} account {display} connected.")
        return redirect("accounts")
    # GET: sanitized candidates only — no tokens leave the server.
    rows=[{"page_id":c["page_id"],"page_name":c["page_name"],
           "ig_id":c.get("ig_id",""),"ig_username":c.get("ig_username","")}
          for c in pending.candidates]
    return render(request,"core/meta_select.html",
                  {"pending":pending,"platform":pending.platform,
                   "adapter":adapter,"pages":rows})

@login_required
def tiktok_settings(request,pk):
    """Per-post TikTok settings (Content Sharing Guidelines): creator-chosen
    privacy (never preselected), interaction toggles (unchecked by default),
    commercial-content disclosure, and express Music Usage Confirmation."""
    workspace=ws(request)
    post=get_object_or_404(ScheduledPost,pk=pk,workspace=workspace,
                           account__platform="tiktok")
    adapter=get_adapter("tiktok")
    creator=None; creator_error=""
    if adapter.configured():
        try: creator=adapter.creator_info(post.account)
        except PublishError as e: creator_error=str(e)
    privacy_options=(creator or {}).get("privacy_level_options") or list(TIKTOK_PRIVACY_LEVELS)
    if request.method=="POST":
        privacy=request.POST.get("privacy_level","").strip()
        caption=request.POST.get("caption","").strip()
        errors=[]
        if privacy not in TIKTOK_PRIVACY_LEVELS:
            errors.append("Choose who can view this video (privacy level).")
        if privacy and privacy not in privacy_options:
            errors.append("That privacy level is not available for this TikTok account.")
        brand_content=bool(request.POST.get("brand_content"))
        brand_organic=bool(request.POST.get("brand_organic"))
        if brand_content and privacy=="SELF_ONLY":
            errors.append("Branded content cannot be posted as private (Only me). "
                          "Choose a public/followers option or turn off branded content.")
        if not request.POST.get("music_confirmation"):
            errors.append("Please confirm TikTok's Music Usage Confirmation to continue.")
        if errors:
            for e in errors: messages.error(request,e)
        else:
            now=timezone.now()
            post.tiktok_privacy_level=privacy
            post.tiktok_allow_comment=bool(request.POST.get("allow_comment"))
            post.tiktok_allow_duet=bool(request.POST.get("allow_duet"))
            post.tiktok_allow_stitch=bool(request.POST.get("allow_stitch"))
            post.tiktok_brand_organic=brand_organic
            post.tiktok_brand_content=brand_content
            post.tiktok_music_confirmed_at=now
            post.tiktok_settings_confirmed_at=now
            if caption and caption!=post.effective_caption:
                post.caption_override=caption
            post.save()
            audit(request.user,"post.tiktok_settings_confirmed",post,request,
                  privacy_level=privacy,brand_content=brand_content,
                  brand_organic=brand_organic)
            messages.success(request,"TikTok settings saved for this post.")
            return redirect("queue")
    return render(request,"core/tiktok_settings.html",{
        "post":post,"creator":creator,"creator_error":creator_error,
        "privacy_options":privacy_options,
        "creator_name":(creator or {}).get("creator_nickname")
            or post.account.display_name or post.account.handle,
        "unaudited":adapter.approval()!="approved"})

@login_required
@require_POST
def mock_connect(request):
    if not settings.MOCK_PUBLISHING:
        messages.error(request,"Mock publishing is disabled outside development."); return redirect("accounts")
    workspace=ws(request)
    try: check_account_quota(workspace)
    except QuotaError as e: messages.error(request,str(e)); return redirect("accounts")
    handle=request.POST.get("handle","demo").strip() or "demo"
    account,_=SocialAccount.objects.update_or_create(
        workspace=workspace,platform="mock",external_id=f"mock-{handle}",
        defaults={"handle":handle,"display_name":f"Mock @{handle}","status":"publishing_enabled",
                  "encrypted_access_token":encrypt_token("mock-token"),"scopes":"mock.publish"})
    audit(request.user,"account.mock_connected",account,request)
    messages.success(request,f"Mock account @{handle} connected (dev only).")
    return redirect("accounts")

@login_required
@require_POST
def account_disconnect(request,pk):
    account=get_object_or_404(SocialAccount,pk=pk,workspace=ws(request))
    account.status="disconnected"; account.encrypted_access_token=""; account.encrypted_refresh_token=""
    account.save(); audit(request.user,"account.disconnected",account,request)
    messages.success(request,f"{account} disconnected; stored tokens deleted.")
    return redirect("accounts")

@login_required
def media_library(request):
    workspace=ws(request); drafts=workspace.drafts.all()
    q=request.GET.get("q","").strip(); kind=request.GET.get("kind","")
    if q: drafts=drafts.filter(Q(title__icontains=q)|Q(caption__icontains=q)|Q(hashtags__icontains=q))
    if kind in ("video","image","text"): drafts=drafts.filter(kind=kind)
    return render(request,"core/media.html",{"drafts":drafts,"q":q,"kind":kind,
        "accounts":workspace.social_accounts.exclude(status="disconnected"),
        "storage_used":storage_used(workspace),"plan":workspace.subscription.plan})

@login_required
def draft_create(request):
    workspace=ws(request)
    if request.method=="POST":
        form=DraftForm(request.POST,request.FILES)
        if form.is_valid():
            draft=form.save(commit=False); draft.workspace=workspace
            f=request.FILES.get("file")
            if f:
                draft.original_name=f.name; draft.size_bytes=f.size
                ext=os.path.splitext(f.name)[1].lower()
                draft.mime_type={**VIDEO_EXT,**IMAGE_EXT}.get(ext,getattr(f,"content_type",""))
                try: check_storage_quota(workspace,f.size)
                except QuotaError as e:
                    messages.error(request,str(e)); return render(request,"core/draft_form.html",{"form":form})
            draft.save()
            if draft.kind=="video" and draft.file:
                meta=probe_video(draft.file.path)
                changed=[k for k in ("width","height","duration_seconds")
                         if meta.get(k) and not getattr(draft,k)]
                for k in changed: setattr(draft,k,meta[k])
                if changed: draft.save(update_fields=changed)
            audit(request.user,"draft.created",draft,request)
            messages.success(request,"Draft saved."); return redirect("media")
    else: form=DraftForm()
    return render(request,"core/draft_form.html",{"form":form})

@login_required
def draft_edit(request,pk):
    workspace=ws(request); draft=get_object_or_404(Draft,pk=pk,workspace=workspace)
    if request.method=="POST":
        old_size=draft.size_bytes
        form=DraftForm(request.POST,request.FILES,instance=draft)
        if form.is_valid():
            draft=form.save(commit=False); f=request.FILES.get("file")
            if f:
                try: check_storage_quota(workspace,f.size-old_size)
                except QuotaError as e:
                    messages.error(request,str(e)); return render(request,"core/draft_form.html",{"form":form,"draft":draft})
                draft.original_name=f.name; draft.size_bytes=f.size
                ext=os.path.splitext(f.name)[1].lower()
                draft.mime_type={**VIDEO_EXT,**IMAGE_EXT}.get(ext,getattr(f,"content_type",""))
            draft.save(); audit(request.user,"draft.updated",draft,request)
            messages.success(request,"Draft updated."); return redirect("media")
    else: form=DraftForm(instance=draft)
    return render(request,"core/draft_form.html",{"form":form,"draft":draft})

@login_required
@require_POST
def draft_delete(request,pk):
    draft=get_object_or_404(Draft,pk=pk,workspace=ws(request))
    if draft.file: draft.file.delete(save=False)
    audit(request.user,"draft.deleted",draft,request); draft.delete()
    messages.success(request,"Draft deleted."); return redirect("media")

@login_required
def draft_file(request,pk):
    """Private media: only the owning user can fetch the file."""
    draft=get_object_or_404(Draft,pk=pk,workspace=ws(request))
    if not draft.file: raise Http404
    safe_types={"video/mp4","video/quicktime","video/webm","video/x-m4v",
                "image/jpeg","image/png","image/webp","image/gif"}
    ctype=draft.mime_type if draft.mime_type in safe_types else "application/octet-stream"
    response=FileResponse(draft.file.open("rb"),content_type=ctype)
    response["X-Content-Type-Options"]="nosniff"
    response["Content-Security-Policy"]="default-src 'none'; sandbox"
    return response

@login_required
def bulk_schedule_view(request):
    workspace=ws(request)
    draft_ids=request.POST.getlist("draft_ids") or request.GET.getlist("draft_ids")
    drafts=list(workspace.drafts.filter(id__in=draft_ids))
    accounts=workspace.social_accounts.exclude(status="disconnected")
    choices=[(str(a.id),str(a)) for a in accounts]
    if request.method=="POST" and request.POST.get("confirm"):
        form=BulkScheduleForm(request.POST,account_choices=choices)
        if form.is_valid() and drafts:
            selected=list(accounts.filter(id__in=form.cleaned_data["accounts"]))
            overrides={a.platform:request.POST.get(f"caption_{a.platform}","") for a in selected}
            try:
                created,errors=bulk_schedule(request.user,workspace,drafts,selected,
                    form.cleaned_data["start_date"],form.cleaned_data["time"],
                    interval_days=form.cleaned_data["interval_days"],per_day=form.cleaned_data["per_day"],
                    caption_overrides=overrides)
            except QuotaError as e:
                messages.error(request,str(e)); return redirect("media")
            for err in errors: messages.warning(request,err)
            audit(request.user,"posts.bulk_scheduled",request=request,count=len(created))
            messages.success(request,f"Scheduled {len(created)} post(s) across {len(selected)} account(s).")
            if any(a.platform=="tiktok" for a in selected):
                messages.warning(request,
                    "TikTok posts need per-post settings before they can publish: open each "
                    "TikTok post in the queue and complete its TikTok settings (privacy, "
                    "interactions, disclosure, Music Usage Confirmation).")
            return redirect("queue")
    else:
        form=BulkScheduleForm(account_choices=choices,
            initial={"start_date":timezone.localdate(),"time":"18:00"})
    # Per-platform validation preview
    previews=[]
    for a in accounts:
        errs=[]
        for d in drafts: errs+=validate_for_platform(d,a.platform)
        previews.append({"account":a,"errors":sorted(set(errs))})
    return render(request,"core/bulk_schedule.html",{"form":form,"drafts":drafts,
        "draft_ids":[str(d.id) for d in drafts],"previews":previews,
        "tz":user_timezone(request.user),"plan":workspace.subscription.plan})

@login_required
def queue(request):
    workspace=ws(request)
    posts=(workspace.scheduled_posts.filter(state__in=["scheduled","publishing","processing","needs_reconciliation","draft"])
           .select_related("draft","account").order_by("scheduled_at","position"))
    return render(request,"core/queue.html",{"posts":posts,"workspace":workspace,
        "tz":user_timezone(request.user)})

@login_required
@require_POST
def queue_toggle_pause(request):
    workspace=ws(request); workspace.queue_paused=not workspace.queue_paused; workspace.save()
    audit(request.user,"queue.paused" if workspace.queue_paused else "queue.resumed",workspace,request)
    messages.success(request,"Queue paused." if workspace.queue_paused else "Queue resumed.")
    return redirect("queue")

@login_required
@require_POST
def post_action(request,pk,action):
    workspace=ws(request); post=get_object_or_404(ScheduledPost,pk=pk,workspace=workspace)
    if action=="cancel" and post.state in ("scheduled","draft","failed","needs_reconciliation"):
        post.state="cancelled"; post.save(update_fields=["state","updated_at"])
    elif action=="pause": post.paused=True; post.save(update_fields=["paused","updated_at"])
    elif action=="resume": post.paused=False; post.save(update_fields=["paused","updated_at"])
    elif action=="retry" and post.state=="failed":
        post.state="scheduled"; post.attempts=0; post.scheduled_at=timezone.now()
        post.platform_publish_id=""; post.platform_status=""; post.status_checks=0
        post.last_error=""; post.save()
    elif action=="reconcile_retry" and post.state=="needs_reconciliation":
        # Human confirmed on the platform that it did NOT publish.
        post.state="scheduled"; post.attempts=0; post.scheduled_at=timezone.now()
        post.platform_publish_id=""; post.platform_status=""; post.status_checks=0
        post.outcome=""; post.last_error=""; post.save()
    elif action=="reconcile_published" and post.state=="needs_reconciliation":
        # Human confirmed on the platform that it DID publish.
        post.state="published"; post.published_at=timezone.now(); post.outcome="published"
        post.last_error=""; post.save()
    elif action=="reconcile_failed" and post.state=="needs_reconciliation":
        post.state="failed"; post.outcome="rejected"; post.save()
    elif action in ("up","down"):
        siblings=list(workspace.scheduled_posts.filter(state="scheduled").order_by("position","id"))
        idx=[p.id for p in siblings].index(post.id) if post.id in [p.id for p in siblings] else -1
        swap=idx-1 if action=="up" else idx+1
        if 0<=swap<len(siblings):
            other=siblings[swap]
            post.position,other.position=other.position,post.position
            if post.position==other.position: post.position+= -1 if action=="up" else 1
            post.save(update_fields=["position"]); other.save(update_fields=["position"])
            # Reorder also swaps scheduled times so order == publish order.
            post.scheduled_at,other.scheduled_at=other.scheduled_at,post.scheduled_at
            post.save(update_fields=["scheduled_at"]); other.save(update_fields=["scheduled_at"])
    else:
        messages.error(request,"That action is not available for this post."); return redirect("queue")
    audit(request.user,f"post.{action}",post,request)
    messages.success(request,f"Post {action} applied.")
    return redirect(request.POST.get("next") or "queue")

@login_required
@require_POST
def post_reschedule(request,pk):
    workspace=ws(request); post=get_object_or_404(ScheduledPost,pk=pk,workspace=workspace)
    try:
        d=date.fromisoformat(request.POST["date"])
        from datetime import time as dtime
        t=dtime.fromisoformat(request.POST["time"])
    except Exception:
        messages.error(request,"Invalid date/time."); return redirect("calendar")
    post.scheduled_at=localize_schedule(request.user,d,t)
    if post.state in ("failed","cancelled"): post.state="scheduled"; post.attempts=0
    post.save(); audit(request.user,"post.rescheduled",post,request)
    messages.success(request,"Post rescheduled."); return redirect("calendar")

@login_required
def calendar_view(request):
    workspace=ws(request); tz=user_timezone(request.user)
    today=timezone.now().astimezone(tz).date()
    year=int(request.GET.get("year",today.year)); month=int(request.GET.get("month",today.month))
    month=max(1,min(12,month))
    posts=workspace.scheduled_posts.select_related("draft","account").exclude(state="cancelled")
    by_day={}
    for p in posts:
        local=p.scheduled_at.astimezone(tz)
        if local.year==year and local.month==month:
            by_day.setdefault(local.day,[]).append((local,p))
    weeks=[]
    for week in cal_module.monthcalendar(year,month):
        weeks.append([{"day":d,"posts":by_day.get(d,[])} if d else None for d in week])
    prev_m=month-1 or 12; prev_y=year-1 if month==1 else year
    next_m=month+1 if month<12 else 1; next_y=year+1 if month==12 else year
    return render(request,"core/calendar.html",{"weeks":weeks,"year":year,"month":month,
        "month_name":cal_module.month_name[month],"tz":tz,
        "prev":(prev_y,prev_m),"next":(next_y,next_m)})

@login_required
def history(request):
    workspace=ws(request)
    posts=(workspace.scheduled_posts.filter(state="published").select_related("draft","account")
           .order_by("-published_at"))
    return render(request,"core/history.html",{"posts":posts,"title":"Publishing history","tz":user_timezone(request.user)})

@login_required
def failed(request):
    workspace=ws(request)
    posts=(workspace.scheduled_posts.filter(state="failed").select_related("draft","account")
           .order_by("-updated_at"))
    return render(request,"core/history.html",{"posts":posts,"title":"Failed posts","tz":user_timezone(request.user),"failed":True})

@login_required
def notifications(request):
    workspace=ws(request)
    if request.method=="POST":
        workspace.notifications.filter(is_read=False).update(is_read=True)
        return redirect("notifications")
    return render(request,"core/notifications.html",{"notifications":workspace.notifications.all()[:100]})

@login_required
def settings_view(request):
    workspace=ws(request)
    if request.method=="POST":
        form=ProfileForm(request.POST,instance=request.user.profile)
        if form.is_valid():
            form.save(); workspace.name=request.POST.get("workspace_name",workspace.name)[:120]
            workspace.save(); messages.success(request,"Settings saved."); return redirect("settings")
    else: form=ProfileForm(instance=request.user.profile)
    return render(request,"core/settings.html",{"form":form,"workspace":workspace})

@login_required
@require_POST
def delete_account(request):
    if not request.user.check_password(request.POST.get("password","")):
        messages.error(request,"Password incorrect; account not deleted."); return redirect("settings")
    user=request.user; audit(user,"user.deleted",user,request)
    logout(request); user.delete()
    messages.success(request,"Your account and workspace have been deleted.")
    return redirect("landing")

@login_required
def billing(request):
    workspace=ws(request); ensure_plans()
    sub=workspace.subscription
    return render(request,"core/billing.html",{"plans":Plan.objects.filter(is_active=True),
        "current":sub,"effective_plan":effective_plan(workspace),"workspace":workspace,
        "storage_used":storage_used(workspace),"scheduled_month":scheduled_this_month(workspace),
        "dev_mode":settings.BILLING_DEV_MODE or request.user.is_staff,
        "stripe_configured":billing_svc.stripe_configured(),
        "billing_provider":billing_svc.billing_provider_name(),
        "has_stripe_customer":bool(sub.provider_customer_id),
        "has_live_subscription":billing_svc.has_live_stripe_subscription(sub)})

@login_required
@require_POST
def billing_checkout(request,slug):
    """Start hosted Stripe Checkout for a paid plan (own workspace only;
    price is resolved server-side, never from the request)."""
    plan=get_object_or_404(Plan,slug=slug,is_active=True); workspace=ws(request)
    if plan.price_cents<=0:
        messages.error(request,"The Free plan does not need checkout.")
        return redirect("billing")
    if billing_svc.has_live_stripe_subscription(workspace.subscription):
        messages.info(request,"You already have an active subscription — change or "
                              "cancel your plan in the billing portal.")
        return _portal_redirect(request,workspace)
    try:
        session=billing_svc.StripeBillingProvider().create_checkout(
            workspace,plan,user=request.user)
    except billing_svc.BillingError as e:
        messages.error(request,str(e)); return redirect("billing")
    url=billing_svc._get(session,"url")
    if not url:
        messages.error(request,"Stripe did not return a checkout URL. Please try again.")
        return redirect("billing")
    return redirect(url)

def _portal_redirect(request,workspace):
    try:
        session=billing_svc.StripeBillingProvider().create_portal(workspace)
    except billing_svc.BillingError as e:
        messages.error(request,str(e)); return redirect("billing")
    url=billing_svc._get(session,"url")
    if not url:
        messages.error(request,"Stripe did not return a portal URL. Please try again.")
        return redirect("billing")
    return redirect(url)

@login_required
@require_POST
def billing_portal(request):
    return _portal_redirect(request,ws(request))

@login_required
def billing_success(request):
    # Never grant a plan from this redirect: activation happens only when the
    # signature-verified Stripe webhook confirms payment.
    messages.success(request,"Thanks! Your payment is being confirmed by Stripe — "
                             "your plan will update here once confirmation arrives "
                             "(usually within a few seconds).")
    return redirect("billing")

@login_required
def billing_cancel(request):
    messages.info(request,"Checkout cancelled. No payment was taken and your plan is unchanged.")
    return redirect("billing")

@login_required
@require_POST
def billing_switch(request,slug):
    if not (settings.BILLING_DEV_MODE or request.user.is_staff):
        messages.error(request,"Plan changes require checkout; dev/admin switching is disabled.")
        return redirect("billing")
    plan=get_object_or_404(Plan,slug=slug,is_active=True); workspace=ws(request)
    workspace.subscription.plan=plan; workspace.subscription.provider="manual-dev"
    workspace.subscription.provider_subscription_id=""
    workspace.subscription.status="active"; workspace.subscription.cancel_at_period_end=False
    workspace.subscription.save()
    audit(request.user,"subscription.changed",workspace.subscription,request,plan=slug)
    messages.success(request,f"[dev/admin] Plan switched to {plan.name}. No payment was taken.")
    return redirect("billing")

@csrf_exempt
@require_POST
def billing_webhook(request):
    """Stripe webhook: signature-verified, idempotent. Returns 501 when no
    webhook secret is configured so it can never mutate subscriptions
    without a real, verified Stripe event."""
    if not billing_svc.stripe_webhook_secret():
        return JsonResponse({"error":"billing webhook not configured"},status=501)
    try:
        event=billing_svc.construct_event(
            request.body,request.headers.get("Stripe-Signature",""))
    except billing_svc.BillingError:
        return JsonResponse({"error":"billing webhook not configured"},status=501)
    except Exception:
        return JsonResponse({"error":"invalid signature"},status=400)
    try:
        result=billing_svc.handle_stripe_event(event)
    except Exception:
        # 500 tells Stripe to retry; the idempotency record was rolled back.
        return JsonResponse({"error":"processing failed"},status=500)
    return JsonResponse({"received":True,"result":result})

def health(request):
    return JsonResponse({"status":"ok","mock_publishing":settings.MOCK_PUBLISHING})

staff_required=user_passes_test(lambda u:u.is_staff)

@staff_required
def admin_dashboard(request):
    ensure_plans()
    integrations=[{"platform":p,"adapter":get_adapter(p),"status":get_adapter(p).integration_status()}
                  for p in REAL_PLATFORMS+["mock"]]
    return render(request,"core/admin_dashboard.html",{
        "users":User.objects.order_by("-date_joined")[:50],"user_count":User.objects.count(),
        "stats":queue_stats(),"failed_jobs":ScheduledPost.objects.filter(state="failed")
            .select_related("draft","account","workspace__owner").order_by("-updated_at")[:25],
        "integrations":integrations,
        "storage_total":Draft.objects.aggregate(t=Sum("size_bytes"))["t"] or 0,
        "audit_logs":AuditLog.objects.select_related("user")[:50],
        "ops":ops_stats(),
        "plans":Plan.objects.all()})

@staff_required
@require_POST
def admin_suspend(request,user_id):
    user=get_object_or_404(User,pk=user_id)
    if user.is_superuser:
        messages.error(request,"Superusers cannot be suspended here."); return redirect("admin_dashboard")
    user.is_active=not user.is_active; user.save(update_fields=["is_active"])
    audit(request.user,"admin.user_suspend_toggle",user,request,active=user.is_active)
    messages.success(request,f"User {user.username} {'reactivated' if user.is_active else 'suspended'}.")
    return redirect("admin_dashboard")
