import os
from datetime import date, time, timedelta
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from .crypto import encrypt_token, decrypt_token
from .integrations import get_adapter, validate_for_platform, PublishError
from .models import Plan, Draft, SocialAccount, ScheduledPost, OAuthState, Notification
from .services import (ensure_plans, ensure_workspace, bulk_schedule, process_due,
                       claim_post, localize_schedule, QuotaError)

User=get_user_model()

def make_user(username="alice",plan="professional",tz="Africa/Lagos"):
    ensure_plans()
    user=User.objects.create_user(username=username,email=f"{username}@example.com",
                                  password="Str0ngPass!234")
    ws=ensure_workspace(user)
    user.profile.email_verified=True; user.profile.timezone=tz; user.profile.save()
    ws.subscription.plan=Plan.objects.get(slug=plan); ws.subscription.save()
    return user,ws

def mock_account(ws,handle="alice"):
    return SocialAccount.objects.create(workspace=ws,platform="mock",external_id=f"mock-{handle}",
        handle=handle,status="publishing_enabled",encrypted_access_token=encrypt_token("mock-token"))

def text_draft(ws,title="Post",caption="Hello world"):
    return Draft.objects.create(workspace=ws,kind="text",title=title,caption=caption)

@override_settings(MOCK_PUBLISHING=True)
class AuthTests(TestCase):
    def test_registration_creates_inactive_user_and_workspace(self):
        resp=self.client.post(reverse("register"),{
            "username":"newbie","email":"newbie@example.com","timezone":"UTC",
            "password1":"Str0ngPass!234","password2":"Str0ngPass!234"})
        self.assertEqual(resp.status_code,302)
        user=User.objects.get(username="newbie")
        self.assertFalse(user.is_active)
        self.assertTrue(user.workspaces.exists())
    def test_email_verification_activates(self):
        user=User.objects.create_user(username="v",email="v@example.com",password="Str0ngPass!234")
        user.is_active=False; user.save(); ensure_workspace(user)
        token=signing.dumps({"uid":user.pk},salt="email-verify")
        self.client.get(reverse("verify_email",args=[token]))
        user.refresh_from_db(); self.assertTrue(user.is_active); self.assertTrue(user.profile.email_verified)
    def test_bad_verification_token_rejected(self):
        resp=self.client.get(reverse("verify_email",args=["bogus"]))
        self.assertEqual(resp.status_code,302)
    def test_login_and_dashboard(self):
        user,ws=make_user()
        self.assertTrue(self.client.login(username="alice",password="Str0ngPass!234"))
        self.assertEqual(self.client.get(reverse("dashboard")).status_code,200)
    def test_dashboard_requires_login(self):
        self.assertEqual(self.client.get(reverse("dashboard")).status_code,302)
    def test_account_deletion_requires_password(self):
        user,ws=make_user(); self.client.force_login(user)
        self.client.post(reverse("delete_account"),{"password":"wrong"})
        self.assertTrue(User.objects.filter(pk=user.pk).exists())
        self.client.post(reverse("delete_account"),{"password":"Str0ngPass!234"})
        self.assertFalse(User.objects.filter(pk=user.pk).exists())

@override_settings(MOCK_PUBLISHING=True)
class IsolationTests(TestCase):
    def setUp(self):
        self.alice,self.aws=make_user("alice"); self.bob,self.bws=make_user("bob")
        self.draft=text_draft(self.aws,"Alice secret")
        self.account=mock_account(self.aws)
        self.post=ScheduledPost.objects.create(workspace=self.aws,draft=self.draft,account=self.account,
            scheduled_at=timezone.now()+timedelta(days=1),idempotency_key="iso-1")
    def test_other_user_cannot_edit_draft(self):
        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(reverse("draft_edit",args=[self.draft.id])).status_code,404)
    def test_other_user_cannot_delete_draft(self):
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(reverse("draft_delete",args=[self.draft.id])).status_code,404)
        self.assertTrue(Draft.objects.filter(id=self.draft.id).exists())
    def test_other_user_cannot_act_on_post(self):
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(reverse("post_action",args=[self.post.id,"cancel"])).status_code,404)
        self.post.refresh_from_db(); self.assertEqual(self.post.state,"scheduled")
    def test_other_user_cannot_disconnect_account(self):
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(reverse("account_disconnect",args=[self.account.id])).status_code,404)
    def test_media_library_scoped(self):
        self.client.force_login(self.bob)
        resp=self.client.get(reverse("media"))
        self.assertNotContains(resp,"Alice secret")

@override_settings(MOCK_PUBLISHING=True)
class MediaTests(TestCase):
    def setUp(self):
        self.user,self.ws=make_user(); self.client.force_login(self.user)
    def test_upload_image_draft(self):
        f=SimpleUploadedFile("pic.png",b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x04\x00\x00\x00\xb5\x1c\x0c\x02\x00\x00\x00\x0bIDATx\xdac\xfc_\x0f\x00\x03\x03\x02\x00\xef\xa2\xa7[\x00\x00\x00\x00IEND\xaeB`\x82',"image/png")
        resp=self.client.post(reverse("draft_create"),{"kind":"image","title":"Pic","caption":"hi","file":f})
        self.assertEqual(resp.status_code,302)
        draft=Draft.objects.get(title="Pic")
        self.assertEqual(draft.mime_type,"image/png"); self.assertGreater(draft.size_bytes,0)
        self.assertNotIn("pic.png",draft.file.name)  # random storage name
    def test_reject_executable_upload(self):
        f=SimpleUploadedFile("evil.exe",b"MZ","application/octet-stream")
        resp=self.client.post(reverse("draft_create"),{"kind":"image","title":"Evil","file":f})
        self.assertEqual(resp.status_code,200)
        self.assertFalse(Draft.objects.filter(title="Evil").exists())
    def test_text_draft_requires_caption(self):
        resp=self.client.post(reverse("draft_create"),{"kind":"text","title":"Empty","caption":""})
        self.assertEqual(resp.status_code,200)
        self.assertFalse(Draft.objects.filter(title="Empty").exists())
    def test_platform_validation(self):
        video=Draft.objects.create(workspace=self.ws,kind="video",title="V",caption="x"*3000,
                                   width=1920,height=1080,duration_seconds=60)
        errs=validate_for_platform(video,"instagram")
        self.assertTrue(any("2200" in e for e in errs))
        self.assertTrue(any("vertical" in e for e in errs))
        self.assertTrue(validate_for_platform(video,"x"))
        self.assertEqual(validate_for_platform(text_draft(self.ws),"mock"),[])

@override_settings(MOCK_PUBLISHING=True)
class SchedulingTests(TestCase):
    def setUp(self):
        self.user,self.ws=make_user(); self.account=mock_account(self.ws)
    def test_timezone_localize_lagos(self):
        # Africa/Lagos is UTC+1 year-round: 18:00 local == 17:00 UTC.
        when=localize_schedule(self.user,date(2026,12,22),time(18,0))
        self.assertEqual((when.hour,when.minute),(17,0))
    def test_bulk_interval_distribution(self):
        drafts=[text_draft(self.ws,f"Day {i}") for i in range(30)]
        created,errors=bulk_schedule(self.user,self.ws,drafts,[self.account],
                                      date(2026,12,22),time(18,0),interval_days=1,per_day=1)
        self.assertEqual(len(created),30); self.assertEqual(errors,[])
        days=sorted({p.scheduled_at.date() for p in created})
        self.assertEqual(len(days),30)
        self.assertTrue(all(p.scheduled_at.hour==17 for p in created))
    def test_bulk_multiple_accounts_and_caption_override(self):
        other=mock_account(self.ws,"second")
        drafts=[text_draft(self.ws,"One")]
        created,_=bulk_schedule(self.user,self.ws,drafts,[self.account,other],
                                 date(2026,12,22),time(9,0),caption_overrides={"mock":"custom!"})
        self.assertEqual(len(created),2)
        self.assertTrue(all(p.effective_caption=="custom!" for p in created))
    def test_free_plan_blocks_bulk(self):
        user,ws=make_user("freebie",plan="free"); acc=mock_account(ws,"freebie")
        drafts=[text_draft(ws,f"D{i}") for i in range(3)]
        with self.assertRaises(QuotaError):
            bulk_schedule(user,ws,drafts,[acc],date(2026,12,22),time(18,0))

@override_settings(MOCK_PUBLISHING=True)
class WorkerTests(TestCase):
    def setUp(self):
        self.user,self.ws=make_user(); self.account=mock_account(self.ws)
        self.draft=text_draft(self.ws)
    def due_post(self,key="due-1",caption=None):
        draft=self.draft
        if caption: draft=text_draft(self.ws,"Failing",caption)
        return ScheduledPost.objects.create(workspace=self.ws,draft=draft,account=self.account,
            scheduled_at=timezone.now()-timedelta(minutes=1),idempotency_key=key)
    def test_worker_publishes_due_mock_post(self):
        post=self.due_post(); results=process_due()
        post.refresh_from_db()
        self.assertEqual(post.state,"published"); self.assertTrue(post.platform_post_id.startswith("mock-"))
        self.assertTrue(Notification.objects.filter(workspace=self.ws,title="Post published").exists())
    def test_duplicate_prevention_claim(self):
        post=self.due_post()
        first=claim_post(post.id); second=claim_post(post.id)
        self.assertIsNotNone(first); self.assertIsNone(second)
    def test_published_post_not_reprocessed(self):
        post=self.due_post(); process_due(); process_due()
        post.refresh_from_db(); self.assertEqual(post.attempts,1)
        self.assertEqual(post.publish_attempts.count(),1)
    def test_retry_then_fail(self):
        post=self.due_post(key="fail-1",caption="boom [fail]")
        post.max_attempts=2; post.save()
        process_due(); post.refresh_from_db()
        self.assertEqual(post.state,"scheduled"); self.assertEqual(post.attempts,1)
        ScheduledPost.objects.filter(id=post.id).update(scheduled_at=timezone.now()-timedelta(minutes=1))
        process_due(); post.refresh_from_db()
        self.assertEqual(post.state,"failed"); self.assertEqual(post.attempts,2)
        self.assertTrue(Notification.objects.filter(workspace=self.ws,title="Publishing failed").exists())
    def test_paused_queue_not_processed(self):
        post=self.due_post(); self.ws.queue_paused=True; self.ws.save()
        self.assertEqual(process_due(),[])
        post.refresh_from_db(); self.assertEqual(post.state,"scheduled")
    def test_token_expiry_requires_reauthorization(self):
        self.account.token_expires_at=timezone.now()-timedelta(hours=1)
        self.account.encrypted_refresh_token=""; self.account.save()
        post=self.due_post(key="exp-1"); process_due()
        post.refresh_from_db(); self.account.refresh_from_db()
        self.assertEqual(post.state,"failed")
        self.assertEqual(self.account.status,"requires_reauthorization")
    def test_unconfigured_platform_fails_honestly(self):
        acc=SocialAccount.objects.create(workspace=self.ws,platform="tiktok",external_id="tt1",
            handle="tt",status="connected",encrypted_access_token=encrypt_token("x"))
        draft=Draft.objects.create(workspace=self.ws,kind="video",title="V",caption="hi")
        post=ScheduledPost.objects.create(workspace=self.ws,draft=draft,account=acc,
            scheduled_at=timezone.now()-timedelta(minutes=1),idempotency_key="tt-1")
        with patch.dict(os.environ,{},clear=False):
            os.environ.pop("TIKTOK_CLIENT_ID",None); os.environ.pop("TIKTOK_CLIENT_SECRET",None)
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state,"failed"); self.assertEqual(post.last_error_code,"not_configured")

class AdapterTests(TestCase):
    def test_not_configured_status(self):
        with patch.dict(os.environ,{},clear=False):
            for k in list(os.environ):
                if k.startswith("TIKTOK_"): del os.environ[k]
            self.assertEqual(get_adapter("tiktok").integration_status(),"not_configured")
            with self.assertRaises(PublishError):
                get_adapter("tiktok").build_authorize_url("state")
    def test_authorize_url_contains_state_and_scopes(self):
        with patch.dict(os.environ,{"TIKTOK_CLIENT_ID":"cid","TIKTOK_CLIENT_SECRET":"sec",
                                    "TIKTOK_APPROVAL":"approved"}):
            url=get_adapter("tiktok").build_authorize_url("state123")
            self.assertIn("state=state123",url); self.assertIn("video.publish",url)
            self.assertEqual(get_adapter("tiktok").integration_status(),"publishing_enabled")
    def test_awaiting_approval_status(self):
        with patch.dict(os.environ,{"YOUTUBE_CLIENT_ID":"cid","YOUTUBE_CLIENT_SECRET":"sec",
                                    "YOUTUBE_APPROVAL":"awaiting"}):
            self.assertEqual(get_adapter("youtube").integration_status(),"awaiting_approval")
    @override_settings(MOCK_PUBLISHING=False)
    def test_mock_disabled_in_production_mode(self):
        self.assertEqual(get_adapter("mock").integration_status(),"not_configured")
        user,ws=make_user("prod"); acc=mock_account(ws,"prod"); draft=text_draft(ws)
        post=ScheduledPost(workspace=ws,draft=draft,account=acc,scheduled_at=timezone.now())
        with self.assertRaises(PublishError):
            get_adapter("mock").publish(post)
    def test_token_encryption_roundtrip(self):
        cipher=encrypt_token("super-secret-token")
        self.assertNotIn("super-secret",cipher)
        self.assertEqual(decrypt_token(cipher),"super-secret-token")
        self.assertEqual(decrypt_token("garbage"),"")

@override_settings(MOCK_PUBLISHING=True)
class OAuthAndQuotaTests(TestCase):
    def setUp(self):
        self.user,self.ws=make_user(); self.client.force_login(self.user)
    def test_oauth_callback_rejects_bad_state(self):
        resp=self.client.get(reverse("oauth_callback",args=["tiktok"]),
                             {"state":"bogus","code":"abc"})
        self.assertEqual(resp.status_code,302)
        self.assertFalse(SocialAccount.objects.filter(workspace=self.ws,platform="tiktok").exists())
    def test_oauth_state_single_use_and_expiry(self):
        state=OAuthState.issue(self.user,"x")
        self.assertTrue(state.is_valid())
        state.used_at=timezone.now(); self.assertFalse(state.is_valid())
        expired=OAuthState.issue(self.user,"x")
        expired.expires_at=timezone.now()-timedelta(minutes=1)
        self.assertFalse(expired.is_valid())
    def test_account_quota_enforced(self):
        user,ws=make_user("limited",plan="free")
        self.client.force_login(user)
        self.client.post(reverse("mock_connect"),{"handle":"one"})
        resp=self.client.post(reverse("mock_connect"),{"handle":"two"},follow=True)
        self.assertContains(resp,"allows 1 connected")
        self.assertEqual(ws.social_accounts.exclude(status="disconnected").count(),1)
    def test_schedule_quota_enforced(self):
        user,ws=make_user("quota",plan="starter")
        ws.subscription.plan.max_scheduled_per_month=2; ws.subscription.plan.save()
        acc=mock_account(ws,"quota")
        drafts=[text_draft(ws,f"Q{i}") for i in range(3)]
        with self.assertRaises(QuotaError):
            bulk_schedule(user,ws,drafts,[acc],date(2026,12,22),time(18,0))

@override_settings(MOCK_PUBLISHING=True)
class UiAndAdminTests(TestCase):
    def setUp(self):
        self.user,self.ws=make_user(); self.client.force_login(self.user)
    def test_key_pages_200(self):
        for name in ["dashboard","accounts","media","queue","calendar","history",
                     "failed","notifications","settings","billing","draft_create"]:
            self.assertEqual(self.client.get(reverse(name)).status_code,200,name)
    def test_landing_for_anonymous(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("landing")).status_code,200)
        self.assertEqual(self.client.get(reverse("health")).status_code,200)
    def test_admin_dashboard_staff_only(self):
        self.assertIn(self.client.get(reverse("admin_dashboard")).status_code,(302,403))
        staff=User.objects.create_superuser(username="root",email="r@example.com",password="Str0ngPass!234")
        self.client.force_login(staff)
        resp=self.client.get(reverse("admin_dashboard"))
        self.assertEqual(resp.status_code,200)
        self.assertNotContains(resp,"mock-token")
    def test_billing_webhook_not_configured(self):
        resp=self.client.post(reverse("billing_webhook"),data="{}",content_type="application/json")
        self.assertEqual(resp.status_code,501)
    def test_queue_reorder_and_pause(self):
        acc=mock_account(self.ws)
        p1=ScheduledPost.objects.create(workspace=self.ws,draft=text_draft(self.ws,"First"),account=acc,
            scheduled_at=timezone.now()+timedelta(days=1),position=1,idempotency_key="r1")
        p2=ScheduledPost.objects.create(workspace=self.ws,draft=text_draft(self.ws,"Second"),account=acc,
            scheduled_at=timezone.now()+timedelta(days=2),position=2,idempotency_key="r2")
        self.client.post(reverse("post_action",args=[p2.id,"up"]))
        p1.refresh_from_db(); p2.refresh_from_db()
        self.assertLess(p2.scheduled_at,p1.scheduled_at)
        self.client.post(reverse("queue_toggle_pause"))
        self.ws.refresh_from_db(); self.assertTrue(self.ws.queue_paused)
