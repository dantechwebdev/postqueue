"""Official-API platform adapters.

Each adapter is independent: it can be configured, approved, enabled or
disabled without affecting the others. Credentials come only from env vars
(e.g. TIKTOK_CLIENT_ID / TIKTOK_CLIENT_SECRET). Approval state per platform:
<PLATFORM>_APPROVAL = approved|awaiting|restricted (default: awaiting when
credentials exist but approval is unconfirmed, not_configured without creds).

No adapter ever fakes success: publish() either calls the official API or
raises a normalized PublishError. The Mock adapter is gated to dev/test.
"""
import base64, hashlib, json, os, secrets, urllib.parse, urllib.request, urllib.error, uuid
from datetime import datetime, timezone as dt_timezone
from email.utils import parsedate_to_datetime
from dataclasses import dataclass, field
from django.conf import settings
from .crypto import decrypt_token

# Keep every Meta OAuth and Graph API request on one reviewed, supported version.
META_GRAPH_API_VERSION = os.environ.get("META_GRAPH_API_VERSION", "v26.0").strip()

# Normalized publishing outcomes. The worker's retry policy is driven by
# `outcome`, never by guessing from exception text:
#   published   platform confirmed the post is live
#   processing  platform accepted it and is still processing (poll status)
#   rejected    platform definitely refused it (safe to mark failed)
#   retryable   definitely not accepted; safe to retry later
#   permanent   will never succeed as-is (validation/auth/config)
#   unknown     request may have been accepted (timeout/disconnect after
#               send, crash after acceptance) — NEVER blindly republish;
#               reconcile via platform status or manual review.
class PublishError(Exception):
    def __init__(self, message, code="publish_failed", retryable=False, retry_after=None,
                 outcome=None):
        super().__init__(message); self.code=code; self.retry_after=retry_after
        if outcome is None:
            outcome = "retryable" if retryable else "permanent"
        self.outcome = outcome
        self.retryable = outcome == "retryable"

class TokenExpiredError(PublishError):
    """Credentials expired/revoked: permanent until the user reauthorizes."""
    def __init__(self, message="Access token expired; reauthorization required"):
        super().__init__(message, code="token_expired", outcome="permanent")

class RateLimitError(PublishError):
    def __init__(self, message="Platform rate limit", retry_after=900):
        super().__init__(message, code="rate_limited", outcome="retryable",
                         retry_after=retry_after)

class UnknownOutcomeError(PublishError):
    """The platform may already have accepted the post."""
    def __init__(self, message="Publishing outcome unknown; reconciliation required",
                 code="outcome_unknown"):
        super().__init__(message, code=code, outcome="unknown")

@dataclass
class PublishResult:
    platform_post_id: str = ""; platform_post_url: str = ""; metadata: dict = field(default_factory=dict)
    outcome: str = "published"          # published | processing
    platform_publish_id: str = ""       # async id to poll (TikTok/IG container)
    platform_status: str = ""

@dataclass
class StatusResult:
    outcome: str                        # published | processing | rejected | unknown
    platform_post_id: str = ""; platform_post_url: str = ""
    platform_status: str = ""; message: str = ""; metadata: dict = field(default_factory=dict)

def pkce_verifier():
    """RFC 7636 verifier: 43-128 chars, cryptographically random."""
    return secrets.token_urlsafe(64)[:96]

def pkce_challenge(verifier):
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

def _retry_after_seconds(headers, default=900):
    raw = headers.get("Retry-After") if headers else None
    if not raw:
        return default
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        pass
    try:  # HTTP-date form
        when = parsedate_to_datetime(raw)
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt_timezone.utc)
        return max(1, int((when - datetime.now(dt_timezone.utc)).total_seconds()))
    except Exception:
        return default

@dataclass
class TokenSet:
    access_token: str; refresh_token: str = ""; expires_in: int = None; scopes: str = ""
    external_id: str = ""; handle: str = ""; display_name: str = ""; metadata: dict = field(default_factory=dict)

def _http(method, url, headers=None, data=None, json_body=None, timeout=60,
          ambiguous_on_network=False):
    """HTTP helper. With ambiguous_on_network=True (publishing POSTs), a
    timeout/disconnect raises UnknownOutcomeError because the platform may
    already have accepted the post; retrying could duplicate it."""
    body=None; hdrs=dict(headers or {})
    if json_body is not None:
        body=json.dumps(json_body).encode(); hdrs.setdefault("Content-Type","application/json")
    elif data is not None:
        body=data if isinstance(data,(bytes,bytearray)) else urllib.parse.urlencode(data).encode()
        if not isinstance(data,(bytes,bytearray)):
            hdrs.setdefault("Content-Type","application/x-www-form-urlencoded")
    req=urllib.request.Request(url,data=body,headers=hdrs,method=method)
    try:
        with urllib.request.urlopen(req,timeout=timeout) as resp:
            raw=resp.read().decode("utf-8","replace")
            return resp.status, (json.loads(raw) if raw.strip().startswith(("{","[")) else {"raw":raw})
    except urllib.error.HTTPError as e:
        raw=e.read().decode("utf-8","replace") if e.fp else ""
        try: payload=json.loads(raw)
        except Exception: payload={"raw":raw[:500]}
        if e.code==429:
            raise RateLimitError(retry_after=_retry_after_seconds(e.headers))
        if e.code in (401,403) and any(s in raw.lower() for s in ("expired","invalid_token","oauth","unauthorized","invalid_grant","revoked")):
            raise TokenExpiredError(f"Platform rejected credentials ({e.code})")
        # 4xx = platform definitely rejected the request; 5xx after a
        # publishing POST is ambiguous (may have been accepted first).
        if e.code>=500 and ambiguous_on_network:
            raise UnknownOutcomeError(
                f"Platform returned {e.code} after the publish request was sent; "
                "it may have been accepted.", code=f"http_{e.code}")
        raise PublishError(f"Platform API error {e.code}: {str(payload)[:300]}",
                           code=f"http_{e.code}",
                           outcome="retryable" if e.code>=500 else "rejected")
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
        reason = getattr(e, "reason", e)
        if ambiguous_on_network:
            raise UnknownOutcomeError(
                f"Connection lost after sending publish request ({reason}); "
                "the platform may have accepted it.", code="network_unknown")
        raise PublishError(f"Network error contacting platform: {reason}",
                           code="network", outcome="retryable")

class BaseAdapter:
    platform=""; name=""; scopes=[]; authorize_url=""; token_url=""; profile_url=""
    capabilities={}; restrictions=""; docs_url=""
    def client_id(self): return os.environ.get(f"{self.platform.upper()}_CLIENT_ID","")
    def client_secret(self): return os.environ.get(f"{self.platform.upper()}_CLIENT_SECRET","")
    def approval(self): return os.environ.get(f"{self.platform.upper()}_APPROVAL","awaiting").lower()
    def configured(self): return bool(self.client_id() and self.client_secret())
    def integration_status(self):
        if not self.configured(): return "not_configured"
        if self.approval()=="restricted": return "publishing_restricted"
        if self.approval()!="approved": return "awaiting_approval"
        return "publishing_enabled"
    def can_publish_without_approval(self, post):
        """Explicit opt-in for narrowly permitted unaudited platform workflows."""
        return False
    def redirect_uri(self):
        return f"{settings.SITE_URL}/accounts/oauth/{self.platform}/callback/"
    uses_pkce=False
    def build_authorize_url(self, state, code_verifier=""):
        if not self.configured():
            raise PublishError(f"{self.name} is not configured (missing API credentials).", code="not_configured")
        params={"client_id":self.client_id(),"redirect_uri":self.redirect_uri(),
                "response_type":"code","scope":self.scope_separator().join(self.scopes),"state":state}
        params.update(self.extra_authorize_params())
        if self.uses_pkce:
            if not code_verifier:
                raise PublishError("PKCE verifier missing for authorization request.",
                                   code="pkce_missing")
            params["code_challenge"]=pkce_challenge(code_verifier)
            params["code_challenge_method"]="S256"
        return self.authorize_url+"?"+urllib.parse.urlencode(params)
    def scope_separator(self): return " "
    def extra_authorize_params(self): return {}
    def exchange_code(self, code, code_verifier=""):
        if not self.configured():
            raise PublishError(f"{self.name} is not configured.", code="not_configured")
        status,payload=_http("POST",self.token_url,data={
            "client_id":self.client_id(),"client_secret":self.client_secret(),
            "code":code,"grant_type":"authorization_code","redirect_uri":self.redirect_uri()})
        return self._tokens_from_payload(payload)
    def refresh(self, account):
        """Refresh access token. Normalized errors: revoked/invalid refresh
        token -> TokenExpiredError (reauthorize, never retry-loop); network /
        5xx -> retryable; 429 -> RateLimitError with Retry-After."""
        refresh=decrypt_token(account.encrypted_refresh_token)
        if not refresh or not self.token_url:
            raise TokenExpiredError("No refresh token available; reauthorize the account.")
        try:
            status,payload=_http("POST",self.token_url,
                                 headers=self._refresh_headers(),
                                 data=self._refresh_data(refresh))
        except PublishError as e:
            if e.code in ("http_400","http_401","http_403"):
                raise TokenExpiredError(
                    "Refresh token was rejected (expired or revoked); "
                    "reauthorize the account.")
            raise
        return self._tokens_from_payload(payload)
    def _refresh_headers(self): return {}
    def _refresh_data(self, refresh):
        return {"client_id":self.client_id(),"client_secret":self.client_secret(),
                "refresh_token":refresh,"grant_type":"refresh_token"}
    def check_status(self, post):
        """Poll async publishing status. Adapters without async publishing
        report unknown so the post goes to reconciliation, never republish."""
        return StatusResult(outcome="unknown", platform_status="unsupported",
                            message=f"{self.name} has no status endpoint in this adapter.")
    def _tokens_from_payload(self,payload):
        data=payload.get("data",payload) if isinstance(payload,dict) else {}
        access=data.get("access_token","")
        if not access:
            raise PublishError(f"{self.name} token exchange returned no access token.", code="oauth_failed")
        ts=TokenSet(access_token=access,refresh_token=data.get("refresh_token",""),
                    expires_in=data.get("expires_in"),scopes=data.get("scope",""))
        self.fetch_profile(ts)
        return ts
    def fetch_profile(self, ts):
        if not self.profile_url: return
        status,payload=_http("GET",self.profile_url,headers={"Authorization":f"Bearer {ts.access_token}"})
        self.parse_profile(ts,payload)
    def parse_profile(self,ts,payload):
        data=payload.get("data",payload)
        ts.external_id=str(data.get("id","")); ts.handle=data.get("username") or data.get("name","")
        ts.display_name=data.get("name","")
    def access_token(self, account):
        if account.token_expired:
            raise TokenExpiredError()
        token=decrypt_token(account.encrypted_access_token)
        if not token:
            raise TokenExpiredError("No stored access token; reauthorize the account.")
        return token
    def public_media_url(self, draft):
        if settings.PUBLIC_MEDIA_BASE_URL and draft.file:
            return f"{settings.PUBLIC_MEDIA_BASE_URL}/{draft.file.name}"
        return ""
    def publish(self, post):
        raise NotImplementedError

class MockAdapter(BaseAdapter):
    platform="mock"; name="Mock (dev only)"; scopes=["mock.publish"]
    capabilities={"video":True,"image":True,"text":True}
    restrictions="Development/testing only. Never enabled in production."
    def configured(self): return bool(settings.MOCK_PUBLISHING)
    def integration_status(self): return "publishing_enabled" if self.configured() else "not_configured"
    def publish(self, post):
        if not settings.MOCK_PUBLISHING:
            raise PublishError("Mock publishing is disabled.", code="not_configured")
        if post.draft.caption and "[fail]" in post.draft.caption:
            raise PublishError("Mock platform rejected the post ([fail] marker).", code="mock_rejected", outcome="retryable")
        pid=f"mock-{uuid.uuid4().hex[:16]}"
        return PublishResult(pid, f"https://example.invalid/mock/{pid}", {"mock":True})

TIKTOK_PRIVACY_LEVELS=["PUBLIC_TO_EVERYONE","MUTUAL_FOLLOW_FRIENDS",
                       "FOLLOWER_OF_CREATOR","SELF_ONLY"]

class TikTokAdapter(BaseAdapter):
    platform="tiktok"; name="TikTok"
    authorize_url="https://www.tiktok.com/v2/auth/authorize/"
    token_url="https://open.tiktokapis.com/v2/oauth/token/"
    profile_url="https://open.tiktokapis.com/v2/user/info/?fields=open_id,display_name,username"
    scopes=["user.info.basic","video.publish","video.upload"]
    capabilities={"video":True,"image":False,"text":False}
    restrictions=("Requires TikTok Content Posting API approval + Direct Post audit; "
                  "unaudited clients can only post SELF_ONLY to private accounts. Video only. "
                  "Each post needs creator-chosen privacy/interaction/disclosure settings "
                  "and Music Usage Confirmation before it can publish.")
    docs_url="https://developers.tiktok.com/doc/content-posting-api-get-started/"
    def scope_separator(self): return ","
    def extra_authorize_params(self): return {"client_key":self.client_id()}
    def parse_profile(self,ts,payload):
        user=(payload.get("data") or {}).get("user") or {}
        ts.external_id=user.get("open_id",""); ts.handle=user.get("username",""); ts.display_name=user.get("display_name","")
    def creator_info(self, account):
        """POST /v2/post/publish/creator_info/query/ — who is posting and
        which privacy/interaction options TikTok allows for them right now.
        The settings UI must present these; privacy is never preselected."""
        status,payload=_http("POST","https://open.tiktokapis.com/v2/post/publish/creator_info/query/",
            headers={"Authorization":f"Bearer {self.access_token(account)}"},json_body={})
        data=payload.get("data") or {}
        if not data:
            raise PublishError(f"TikTok creator info query failed: {str(payload)[:300]}",
                               code="creator_info_failed",retryable=True)
        return {"creator_username":data.get("creator_username",""),
                "creator_nickname":data.get("creator_nickname",""),
                "creator_avatar_url":data.get("creator_avatar_url",""),
                "privacy_level_options":data.get("privacy_level_options") or list(TIKTOK_PRIVACY_LEVELS),
                "comment_disabled":bool(data.get("comment_disabled")),
                "duet_disabled":bool(data.get("duet_disabled")),
                "stitch_disabled":bool(data.get("stitch_disabled")),
                "max_video_post_duration_sec":data.get("max_video_post_duration_sec")}
    def can_publish_without_approval(self, post):
        # TikTok's unaudited Direct Post clients are limited to creator-private
        # SELF_ONLY posts. This exception never applies to restricted apps.
        return (self.approval() == "awaiting"
                and post.tiktok_privacy_level == "SELF_ONLY"
                and not post.tiktok_brand_content
                and not post.tiktok_brand_organic
                and not self.validate_post_settings(post))

    def validate_post_settings(self, post):
        """Content Sharing Guidelines checks. Returns error string or ''."""
        if not post.tiktok_privacy_level:
            return ("TikTok privacy level not chosen. Open this post's TikTok settings "
                    "and choose who can view it before publishing.")
        if post.tiktok_privacy_level not in TIKTOK_PRIVACY_LEVELS:
            return f"Invalid TikTok privacy level: {post.tiktok_privacy_level}"
        if not post.tiktok_music_confirmed_at:
            return ("TikTok Music Usage Confirmation not given. Open this post's TikTok "
                    "settings and confirm before publishing.")
        if post.tiktok_brand_content and post.tiktok_privacy_level=="SELF_ONLY":
            return ("Branded content cannot be posted as private (SELF_ONLY) on TikTok. "
                    "Choose a public/followers privacy level or turn off branded content.")
        if post.tiktok_brand_content and self.approval()!="approved":
            return ("Branded content cannot be posted privately, and unaudited TikTok "
                    "clients may only post SELF_ONLY. Complete the Direct Post audit "
                    "before publishing branded content.")
        return ""
    def publish(self, post):
        if post.draft.kind!="video":
            raise PublishError("TikTok publishing supports video drafts only.", code="unsupported_media")
        err=self.validate_post_settings(post)
        if err:
            raise PublishError(err, code="tiktok_settings_incomplete", retryable=False)
        url=self.public_media_url(post.draft)
        if not url:
            raise PublishError("TikTok pull-from-URL publishing needs PUBLIC_MEDIA_BASE_URL set to a verified public media domain.", code="restricted")
        privacy=post.tiktok_privacy_level; forced=False
        if self.approval()!="approved" and privacy!="SELF_ONLY":
            # Unaudited clients: TikTok only accepts SELF_ONLY (private accounts).
            privacy="SELF_ONLY"; forced=True
        post_info={"title":post.effective_caption[:2200],
                   "privacy_level":privacy,
                   "disable_comment":not post.tiktok_allow_comment,
                   "disable_duet":not post.tiktok_allow_duet,
                   "disable_stitch":not post.tiktok_allow_stitch,
                   "brand_content_toggle":bool(post.tiktok_brand_content),
                   "brand_organic_toggle":bool(post.tiktok_brand_organic)}
        status,payload=_http("POST","https://open.tiktokapis.com/v2/post/publish/video/init/",
            headers={"Authorization":f"Bearer {self.access_token(post.account)}"},
            json_body={"post_info":post_info,
                       "source_info":{"source":"PULL_FROM_URL","video_url":url}},
            ambiguous_on_network=True)
        publish_id=(payload.get("data") or {}).get("publish_id","")
        if not publish_id:
            raise PublishError(f"TikTok did not accept the post: {str(payload)[:300]}",
                               code="publish_failed", outcome="rejected")
        meta={"privacy_level":privacy}
        if forced:
            meta["privacy_forced_self_only"]=True
        # Initialization accepted != published. The worker persists
        # publish_id and polls the status endpoint until TikTok confirms.
        return PublishResult("", "", meta, outcome="processing",
                             platform_publish_id=publish_id,
                             platform_status="PROCESSING_UPLOAD")
    def _refresh_data(self, refresh):
        return {"client_key":self.client_id(),"client_secret":self.client_secret(),
                "refresh_token":refresh,"grant_type":"refresh_token"}
    def check_status(self, post):
        """POST /v2/post/publish/status/fetch/ for a persisted publish_id."""
        publish_id=post.platform_publish_id
        if not publish_id:
            return StatusResult(outcome="unknown", platform_status="no_publish_id",
                                message="No TikTok publish_id was persisted.")
        status,payload=_http("POST","https://open.tiktokapis.com/v2/post/publish/status/fetch/",
            headers={"Authorization":f"Bearer {self.access_token(post.account)}"},
            json_body={"publish_id":publish_id})
        data=payload.get("data") or {}
        raw=(data.get("status") or "").upper()
        post_ids=data.get("publicaly_available_post_id") or data.get("publicly_available_post_id") or []
        if raw=="PUBLISH_COMPLETE":
            pid=str(post_ids[0]) if post_ids else publish_id
            handle=post.account.handle
            url=f"https://www.tiktok.com/@{handle}/video/{pid}" if handle and post_ids else ""
            return StatusResult(outcome="published", platform_post_id=pid,
                                platform_post_url=url, platform_status=raw,
                                metadata={"publish_id":publish_id})
        if raw in ("PROCESSING_UPLOAD","PROCESSING_DOWNLOAD","PROCESSING","IN_PROGRESS"):
            return StatusResult(outcome="processing", platform_status=raw)
        if raw in ("FAILED","FAIL","REJECTED"):
            reason=data.get("fail_reason") or "TikTok rejected the post during processing."
            return StatusResult(outcome="rejected", platform_status=raw, message=str(reason))
        if raw in ("CANCELLED","CANCELED","SEND_TO_USER_INBOX"):
            return StatusResult(outcome="rejected", platform_status=raw,
                                message=f"TikTok ended publishing with status {raw}.")
        return StatusResult(outcome="unknown", platform_status=raw or "empty",
                            message=f"Unrecognized TikTok status: {raw or payload!r:.200}")

def fetch_meta_pages(user_access_token):
    """GET /me/accounts: Pages the user manages, each with its Page access
    token and linked Instagram Business/Creator account (if any).
    Used by the Page/IG selection step after Meta OAuth."""
    fields="id,name,access_token,tasks,instagram_business_account{id,username}"
    url=(f"https://graph.facebook.com/{META_GRAPH_API_VERSION}/me/accounts?limit=100&fields="
         +urllib.parse.quote(fields,safe=",{}")
         +"&access_token="+urllib.parse.quote(user_access_token))
    status,payload=_http("GET",url)
    pages=[]
    for row in payload.get("data") or []:
        ig=row.get("instagram_business_account") or {}
        pages.append({"page_id":str(row.get("id","")),"page_name":row.get("name",""),
                      "page_access_token":row.get("access_token",""),
                      "tasks":row.get("tasks") or [],
                      "ig_id":str(ig.get("id","") or ""),"ig_username":ig.get("username","") or ""})
    return pages

def verify_facebook_page(page_id, page_access_token):
    """Confirm the token really belongs to this Page (never trust a user id
    as a Page id). Returns page dict or raises PublishError."""
    url=(f"https://graph.facebook.com/{META_GRAPH_API_VERSION}/"+urllib.parse.quote(str(page_id))
         +"?fields=id,name&access_token="+urllib.parse.quote(page_access_token))
    status,payload=_http("GET",url)
    if str(payload.get("id","")) != str(page_id):
        raise PublishError("Page token does not match the selected Page.",
                           code="page_mismatch")
    return {"page_id":str(page_id),"page_name":payload.get("name","")}

def verify_instagram_account(ig_id, page_access_token):
    """Confirm the IG account exists, is reachable with the Page token, and
    (when Graph reports it) is a Business/Creator account."""
    url=(f"https://graph.facebook.com/{META_GRAPH_API_VERSION}/"+urllib.parse.quote(str(ig_id))
         +"?fields=id,username,name,account_type&access_token="
         +urllib.parse.quote(page_access_token))
    status,payload=_http("GET",url)
    if str(payload.get("id","")) != str(ig_id):
        raise PublishError("Instagram account does not match the linked account.",
                           code="ig_mismatch")
    account_type=(payload.get("account_type") or "").upper()
    if account_type and account_type not in ("BUSINESS","CREATOR","MEDIA_CREATOR"):
        raise PublishError(
            f"Instagram account type {account_type} cannot publish via the API. "
            "Switch to a Business or Creator account and link it to your Page.",
            code="ig_unsupported_type")
    return {"ig_id":str(ig_id),"ig_username":payload.get("username",""),
            "account_type":account_type}

def exchange_meta_long_lived(adapter, short_token):
    """Best-effort fb_exchange_token so Page tokens derived from it are
    long-lived. Returns (token, expires_in) or the original on failure."""
    try:
        url=(f"https://graph.facebook.com/{META_GRAPH_API_VERSION}/oauth/access_token"
             "?grant_type=fb_exchange_token"
             f"&client_id={urllib.parse.quote(adapter.client_id())}"
             f"&client_secret={urllib.parse.quote(adapter.client_secret())}"
             f"&fb_exchange_token={urllib.parse.quote(short_token)}")
        status,payload=_http("GET",url)
        if payload.get("access_token"):
            return payload["access_token"], payload.get("expires_in")
    except PublishError:
        pass
    return short_token, None

class FacebookAdapter(BaseAdapter):
    platform="facebook"; name="Facebook Page"
    authorize_url=f"https://www.facebook.com/{META_GRAPH_API_VERSION}/dialog/oauth"
    token_url=f"https://graph.facebook.com/{META_GRAPH_API_VERSION}/oauth/access_token"
    profile_url=f"https://graph.facebook.com/{META_GRAPH_API_VERSION}/me?fields=id,name"
    scopes=["pages_manage_posts","pages_read_engagement","pages_show_list"]
    capabilities={"video":True,"image":True,"text":True}
    restrictions="Requires Meta app review for pages_manage_posts. Publishing targets a Page (external_id = Page ID, token = Page access token)."
    docs_url="https://developers.facebook.com/docs/pages-api/"
    def fetch_pages(self, user_access_token): return fetch_meta_pages(user_access_token)
    def publish(self, post):
        token=self.access_token(post.account); page=post.account.external_id
        base=f"https://graph.facebook.com/{META_GRAPH_API_VERSION}/{page}"
        if post.draft.kind=="text":
            status,payload=_http("POST",base+"/feed",data={"message":post.effective_caption,"access_token":token},ambiguous_on_network=True)
        else:
            url=self.public_media_url(post.draft)
            if not url:
                raise PublishError("Facebook media publishing needs PUBLIC_MEDIA_BASE_URL (Graph API fetches media by URL in this adapter).", code="restricted")
            endpoint="/videos" if post.draft.kind=="video" else "/photos"
            key="file_url" if post.draft.kind=="video" else "url"
            status,payload=_http("POST",base+endpoint,data={key:url,"description" if post.draft.kind=="video" else "caption":post.effective_caption,"access_token":token},ambiguous_on_network=True)
        pid=payload.get("id","")
        if not pid: raise PublishError(f"Facebook did not return a post id: {str(payload)[:300]}",code="publish_failed",outcome="unknown")
        return PublishResult(pid,f"https://www.facebook.com/{pid}",{})

class InstagramAdapter(BaseAdapter):
    platform="instagram"; name="Instagram Professional"
    authorize_url=f"https://www.facebook.com/{META_GRAPH_API_VERSION}/dialog/oauth"
    token_url=f"https://graph.facebook.com/{META_GRAPH_API_VERSION}/oauth/access_token"
    profile_url=f"https://graph.facebook.com/{META_GRAPH_API_VERSION}/me?fields=id,name"
    scopes=["instagram_basic","instagram_content_publish","pages_show_list",
            "pages_read_engagement","pages_read_user_content"]
    capabilities={"video":True,"image":True,"text":False}
    restrictions="Business/Creator accounts only (linked to a Facebook Page you manage); requires Meta app review. Media must be at a public URL; Reels via media_type=REELS."
    docs_url="https://developers.facebook.com/docs/instagram-platform/content-publishing/"
    def fetch_pages(self, user_access_token): return fetch_meta_pages(user_access_token)
    def publish(self, post):
        if post.draft.kind=="text":
            raise PublishError("Instagram does not support text-only posts.", code="unsupported_media")
        url=self.public_media_url(post.draft)
        if not url:
            raise PublishError("Instagram publishing needs PUBLIC_MEDIA_BASE_URL (media is fetched by URL).", code="restricted")
        token=self.access_token(post.account); ig=post.account.external_id
        body={"caption":post.effective_caption,"access_token":token}
        if post.draft.kind=="video": body.update({"media_type":"REELS","video_url":url})
        else: body.update({"image_url":url})
        status,container=_http("POST",f"https://graph.facebook.com/{META_GRAPH_API_VERSION}/{ig}/media",
                               data=body,ambiguous_on_network=True)
        cid=container.get("id","")
        if not cid: raise PublishError(f"Instagram container creation failed: {str(container)[:300]}",code="publish_failed",outcome="rejected")
        # Container must reach FINISHED before media_publish; persist the
        # container id and let the worker poll instead of guessing.
        return PublishResult("","",{"container_id":cid},outcome="processing",
                             platform_publish_id=cid,platform_status="IN_PROGRESS")
    def check_status(self, post):
        """Poll container status_code; publish exactly once when FINISHED.
        media_publish itself is ambiguous-on-network: if it disconnects we
        report unknown rather than publishing the container twice."""
        cid=post.platform_publish_id
        if not cid:
            return StatusResult(outcome="unknown",platform_status="no_container",
                                message="No Instagram container id was persisted.")
        token=self.access_token(post.account); ig=post.account.external_id
        url=(f"https://graph.facebook.com/{META_GRAPH_API_VERSION}/{cid}?fields=status_code,status"
             f"&access_token={urllib.parse.quote(token)}")
        status,payload=_http("GET",url)
        code=(payload.get("status_code") or "").upper()
        if code=="FINISHED":
            if post.platform_status=="MEDIA_PUBLISH_SENT":
                return StatusResult(outcome="unknown",platform_status=code,
                    message="media_publish was already sent; outcome unconfirmed.")
            # Persist the intent before sending so a crash cannot re-send.
            post.platform_status="MEDIA_PUBLISH_SENT"
            post.save(update_fields=["platform_status","updated_at"])
            try:
                status,payload=_http("POST",f"https://graph.facebook.com/{META_GRAPH_API_VERSION}/{ig}/media_publish",
                                     data={"creation_id":cid,"access_token":token},
                                     ambiguous_on_network=True)
            except UnknownOutcomeError as e:
                return StatusResult(outcome="unknown",platform_status=code,message=str(e))
            pid=payload.get("id","")
            if not pid:
                return StatusResult(outcome="unknown",platform_status=code,
                                    message="media_publish returned no media id.")
            return StatusResult(outcome="published",platform_post_id=pid,
                                platform_status="PUBLISHED",metadata={"container_id":cid})
        if code in ("IN_PROGRESS","PROCESSING",""):
            return StatusResult(outcome="processing",platform_status=code or "IN_PROGRESS")
        if code in ("ERROR","EXPIRED"):
            return StatusResult(outcome="rejected",platform_status=code,
                message=f"Instagram container {code.lower()}: {payload.get('status','')}")
        return StatusResult(outcome="unknown",platform_status=code,
                            message=f"Unrecognized Instagram container status {code}.")

class YouTubeAdapter(BaseAdapter):
    platform="youtube"; name="YouTube"
    authorize_url="https://accounts.google.com/o/oauth2/v2/auth"
    token_url="https://oauth2.googleapis.com/token"
    profile_url="https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true"
    scopes=["https://www.googleapis.com/auth/youtube.upload","https://www.googleapis.com/auth/youtube.readonly"]
    capabilities={"video":True,"image":False,"text":False}
    restrictions="Requires Google OAuth verification + YouTube API quota; unverified apps upload as private. Video only."
    docs_url="https://developers.google.com/youtube/v3/guides/uploading_a_video"
    def extra_authorize_params(self): return {"access_type":"offline","prompt":"consent"}
    def parse_profile(self,ts,payload):
        items=payload.get("items") or [{}]
        ts.external_id=items[0].get("id","")
        ts.display_name=(items[0].get("snippet") or {}).get("title",""); ts.handle=ts.display_name
    CHUNK_BYTES=8*1024*1024  # multiple of 256 KiB, per Google resumable spec
    def publish(self, post):
        """Resumable upload in bounded chunks (never whole file in memory).
        The session URL + offset are persisted on the post, so a worker
        restart resumes from the server-reported offset instead of
        re-uploading. A disconnect mid-chunk is retryable (the session
        query tells us exactly what Google received — no duplicate video
        is created by resuming the same session)."""
        if post.draft.kind!="video" or not post.draft.file:
            raise PublishError("YouTube publishing supports video drafts only.", code="unsupported_media")
        token=self.access_token(post.account)
        total=post.draft.size_bytes or post.draft.file.size
        mime=post.draft.mime_type or "video/mp4"
        upload_url=post.upload_session_url
        offset=int(post.upload_offset or 0)
        if upload_url:
            offset=self._resume_offset(upload_url,total,token)
            if offset is None:  # session expired/gone: start a new one
                upload_url=""; offset=0
        if not upload_url:
            upload_url=self._start_session(post,token,total,mime)
            offset=0
            post.upload_session_url=upload_url; post.upload_offset=0
            post.save(update_fields=["upload_session_url","upload_offset","updated_at"])
        with post.draft.file.open("rb") as fh:
            fh.seek(offset)
            while offset<total:
                chunk=fh.read(min(self.CHUNK_BYTES,total-offset))
                if not chunk:
                    raise PublishError("Media file ended before its recorded size.",
                                       code="media_truncated",outcome="permanent")
                end=offset+len(chunk)-1
                status,payload,headers=self._put_chunk(
                    upload_url,chunk,mime,offset,end,total,token)
                if status in (200,201):
                    vid=payload.get("id","")
                    if not vid:
                        raise UnknownOutcomeError(
                            "YouTube finished the upload but returned no video id.")
                    post.upload_session_url=""; post.upload_offset=total
                    post.save(update_fields=["upload_session_url","upload_offset","updated_at"])
                    return PublishResult(vid,f"https://youtu.be/{vid}",
                                         {"resumed_from":offset if offset else 0})
                if status==308:
                    offset=self._offset_from_range(headers,default=end+1)
                    fh.seek(offset)
                    post.upload_offset=offset
                    post.save(update_fields=["upload_offset","updated_at"])
                    continue
                raise PublishError(f"YouTube upload chunk failed ({status}): {str(payload)[:200]}",
                                   code=f"http_{status}",
                                   outcome="retryable" if status>=500 else "rejected")
        # offset==total but no completion response seen: query the session.
        offset=self._resume_offset(upload_url,total,token)
        raise PublishError("YouTube upload incomplete; will resume.",
                           code="upload_incomplete",outcome="retryable")
    def _start_session(self,post,token,total,mime):
        title=(post.draft.title or (post.effective_caption.splitlines()[0]
               if post.effective_caption else "Untitled"))[:100]
        metadata={"snippet":{"title":title,"description":post.effective_caption[:5000]},
                  "status":{"privacyStatus":os.environ.get("YOUTUBE_PRIVACY","public")}}
        req=urllib.request.Request(
            "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
            data=json.dumps(metadata).encode(),method="POST",
            headers={"Authorization":f"Bearer {token}","Content-Type":"application/json",
                     "X-Upload-Content-Type":mime,"X-Upload-Content-Length":str(total)})
        try:
            with urllib.request.urlopen(req,timeout=60) as resp:
                upload_url=resp.headers.get("Location")
        except urllib.error.HTTPError as e:
            if e.code==429: raise RateLimitError(retry_after=_retry_after_seconds(e.headers))
            if e.code in (401,403): raise TokenExpiredError("YouTube rejected credentials")
            raise PublishError(f"YouTube upload initiation failed ({e.code})",
                               code=f"http_{e.code}",
                               outcome="retryable" if e.code>=500 else "rejected")
        except (urllib.error.URLError,OSError) as e:
            raise PublishError(f"Network error starting YouTube upload: {e}",
                               code="network",outcome="retryable")
        if not upload_url:
            raise PublishError("YouTube did not return an upload URL",
                               code="publish_failed",outcome="retryable")
        return upload_url
    def _put_chunk(self,url,chunk,mime,start,end,total,token):
        req=urllib.request.Request(url,data=chunk,method="PUT",headers={
            "Authorization":f"Bearer {token}","Content-Type":mime,
            "Content-Length":str(len(chunk)),
            "Content-Range":f"bytes {start}-{end}/{total}"})
        try:
            with urllib.request.urlopen(req,timeout=300) as resp:
                raw=resp.read().decode("utf-8","replace")
                payload=json.loads(raw) if raw.strip().startswith("{") else {}
                return resp.status,payload,resp.headers
        except urllib.error.HTTPError as e:
            if e.code==308:  # Resume Incomplete (urllib treats as error)
                return 308,{},e.headers
            if e.code==429: raise RateLimitError(retry_after=_retry_after_seconds(e.headers))
            if e.code in (401,403): raise TokenExpiredError("YouTube rejected credentials")
            raw=e.read().decode("utf-8","replace") if e.fp else ""
            return e.code,{"raw":raw[:300]},e.headers
        except (urllib.error.URLError,OSError) as e:
            # Session persists server-side; offset query on retry is exact.
            raise PublishError(f"Network error during YouTube upload: {e}",
                               code="network",outcome="retryable")
    @staticmethod
    def _offset_from_range(headers,default=0):
        rng=(headers.get("Range") or "") if headers else ""
        # "bytes=0-12345" -> next offset 12346
        try:
            return int(rng.rsplit("-",1)[1])+1
        except (IndexError,ValueError):
            return default
    def _resume_offset(self,url,total,token):
        """Query session status. Returns next offset, or None if the session
        is gone (404/410) and a fresh session is needed."""
        req=urllib.request.Request(url,data=b"",method="PUT",headers={
            "Authorization":f"Bearer {token}","Content-Length":"0",
            "Content-Range":f"bytes */{total}"})
        try:
            with urllib.request.urlopen(req,timeout=60) as resp:
                return total  # already complete
        except urllib.error.HTTPError as e:
            if e.code==308:
                return self._offset_from_range(e.headers,default=0)
            if e.code in (404,410):
                return None
            if e.code in (401,403):
                raise TokenExpiredError("YouTube rejected credentials")
            raise PublishError(f"YouTube session query failed ({e.code})",
                               code=f"http_{e.code}",outcome="retryable")
        except (urllib.error.URLError,OSError) as e:
            raise PublishError(f"Network error querying YouTube session: {e}",
                               code="network",outcome="retryable")
    def abandon_session(self,post):
        """Cancel an abandoned resumable session (best effort)."""
        if not post.upload_session_url:
            return False
        try:
            token=self.access_token(post.account)
            req=urllib.request.Request(post.upload_session_url,method="DELETE",
                                       headers={"Authorization":f"Bearer {token}"})
            urllib.request.urlopen(req,timeout=30).read()
        except Exception:
            pass
        post.upload_session_url=""; post.upload_offset=0
        post.save(update_fields=["upload_session_url","upload_offset","updated_at"])
        return True

class XAdapter(BaseAdapter):
    platform="x"; name="X"
    authorize_url="https://twitter.com/i/oauth2/authorize"
    token_url="https://api.twitter.com/2/oauth2/token"
    profile_url="https://api.twitter.com/2/users/me"
    scopes=["tweet.read","tweet.write","users.read","offline.access"]
    capabilities={"video":False,"image":False,"text":True}
    restrictions="Requires X developer app with write access (paid tiers apply). This adapter posts text via API v2; media upload requires the chunked media endpoint + elevated access."
    docs_url="https://developer.x.com/en/docs/x-api"
    uses_pkce=True  # S256 challenge derived from the per-request verifier
    def _basic_auth(self):
        raw=f"{self.client_id()}:{self.client_secret()}".encode()
        return {"Authorization":"Basic "+base64.b64encode(raw).decode()}
    def exchange_code(self, code, code_verifier=""):
        if not self.configured():
            raise PublishError(f"{self.name} is not configured.", code="not_configured")
        if not code_verifier:
            raise PublishError("PKCE verifier missing; restart the connection.",
                               code="pkce_missing")
        status,payload=_http("POST",self.token_url,headers=self._basic_auth(),data={
            "code":code,"grant_type":"authorization_code",
            "redirect_uri":self.redirect_uri(),"code_verifier":code_verifier})
        return self._tokens_from_payload(payload)
    def _refresh_headers(self): return self._basic_auth()
    def _refresh_data(self, refresh):
        return {"refresh_token":refresh,"grant_type":"refresh_token",
                "client_id":self.client_id()}
    def parse_profile(self,ts,payload):
        data=payload.get("data") or {}
        ts.external_id=str(data.get("id","")); ts.handle=data.get("username",""); ts.display_name=data.get("name","")
    def publish(self, post):
        if post.draft.kind!="text":
            raise PublishError("X media publishing is restricted in this adapter (text only until media-upload access is configured).", code="restricted")
        status,payload=_http("POST","https://api.twitter.com/2/tweets",
            headers={"Authorization":f"Bearer {self.access_token(post.account)}"},
            json_body={"text":post.effective_caption[:280]},ambiguous_on_network=True)
        pid=(payload.get("data") or {}).get("id","")
        if not pid: raise PublishError(f"X did not return a post id: {str(payload)[:300]}",code="publish_failed",outcome="unknown")
        handle=post.account.handle or "i"
        return PublishResult(pid,f"https://x.com/{handle}/status/{pid}",{})

class LinkedInAdapter(BaseAdapter):
    platform="linkedin"; name="LinkedIn"
    authorize_url="https://www.linkedin.com/oauth/v2/authorization"
    token_url="https://www.linkedin.com/oauth/v2/accessToken"
    profile_url="https://api.linkedin.com/v2/userinfo"
    scopes=["openid","profile","w_member_social"]
    capabilities={"video":False,"image":False,"text":True}
    restrictions="Member posting needs w_member_social; organization posting needs Marketing Developer Platform approval. Text posts in this adapter."
    docs_url="https://learn.microsoft.com/en-us/linkedin/marketing/"
    def parse_profile(self,ts,payload):
        ts.external_id=str(payload.get("sub","")); ts.display_name=payload.get("name",""); ts.handle=ts.display_name
    def publish(self, post):
        if post.draft.kind!="text":
            raise PublishError("LinkedIn media publishing is restricted in this adapter (text only).", code="restricted")
        author=post.account.external_id
        if not author.startswith("urn:li:"): author=f"urn:li:person:{author}"
        status,payload=_http("POST","https://api.linkedin.com/v2/ugcPosts",
            headers={"Authorization":f"Bearer {self.access_token(post.account)}","X-Restli-Protocol-Version":"2.0.0"},
            json_body={"author":author,"lifecycleState":"PUBLISHED",
                "specificContent":{"com.linkedin.ugc.ShareContent":{
                    "shareCommentary":{"text":post.effective_caption[:3000]},"shareMediaCategory":"NONE"}},
                "visibility":{"com.linkedin.ugc.MemberNetworkVisibility":"PUBLIC"}},
            ambiguous_on_network=True)
        pid=payload.get("id","")
        if not pid: raise PublishError(f"LinkedIn did not return a post id: {str(payload)[:300]}",code="publish_failed",outcome="unknown")
        return PublishResult(pid,f"https://www.linkedin.com/feed/update/{pid}",{})

ADAPTERS={a.platform:a for a in [TikTokAdapter(),FacebookAdapter(),InstagramAdapter(),
                                  YouTubeAdapter(),XAdapter(),LinkedInAdapter(),MockAdapter()]}
REAL_PLATFORMS=["tiktok","facebook","instagram","youtube","x","linkedin"]

def get_adapter(platform):
    return ADAPTERS.get(platform)

# ---- Platform content validation -------------------------------------------
LIMITS={
 "tiktok":{"kinds":{"video"},"caption":2200,"max_duration":3600,"max_bytes":4*1024**3},
 "facebook":{"kinds":{"video","image","text"},"caption":63206,"max_bytes":10*1024**3},
 "instagram":{"kinds":{"video","image"},"caption":2200,"max_duration":900,"max_bytes":1024**3},
 "youtube":{"kinds":{"video"},"caption":5000,"title":100,"max_bytes":256*1024**3},
 "x":{"kinds":{"text"},"caption":280},
 "linkedin":{"kinds":{"text"},"caption":3000},
 "mock":{"kinds":{"video","image","text"},"caption":10000},
}
def validate_for_platform(draft, platform, caption=None):
    """Return list of human-readable errors (empty = publishable)."""
    rules=LIMITS.get(platform,{}); errors=[]; text=caption if caption is not None else draft.full_caption
    if draft.kind not in rules.get("kinds",set()):
        errors.append(f"{platform} does not accept {draft.kind} drafts in this integration.")
    if len(text)>rules.get("caption",10**9):
        errors.append(f"Caption is {len(text)} chars; {platform} limit is {rules['caption']}.")
    if rules.get("max_bytes") and draft.size_bytes and draft.size_bytes>rules["max_bytes"]:
        errors.append(f"File is {draft.size_bytes//(1024*1024)} MB; {platform} limit is {rules['max_bytes']//(1024*1024)} MB.")
    if rules.get("max_duration") and draft.duration_seconds and draft.duration_seconds>rules["max_duration"]:
        errors.append(f"Video is {draft.duration_seconds}s; {platform} limit is {rules['max_duration']}s.")
    if draft.width and draft.height and platform in ("tiktok","instagram","youtube"):
        ratio=draft.width/draft.height
        if ratio>1.0:
            errors.append(f"{platform} short-form video should be vertical (9:16); this draft is landscape.")
    return errors
