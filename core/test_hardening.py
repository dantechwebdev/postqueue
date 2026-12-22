"""Production-hardening regression tests.

All platform HTTP is mocked — these verify our state machines, outcome
normalization and safety rules, NOT real platform integrations (no real
credentials/approvals exist yet).
"""
import base64, hashlib, io, os, urllib.error
from datetime import timedelta
from unittest.mock import patch, MagicMock
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from .crypto import encrypt_token, decrypt_token
from .integrations import (get_adapter, PublishError, TokenExpiredError,
    RateLimitError, UnknownOutcomeError, PublishResult, StatusResult,
    TokenSet, pkce_verifier, pkce_challenge, _http, _retry_after_seconds)
from .media_validation import validate_upload, MediaValidationError, sniff_format
from .models import (Plan, Draft, SocialAccount, ScheduledPost, OAuthState,
                     Notification, PublishAttempt)
from .services import (ensure_plans, process_due, process_post, claim_post,
                       claim_status_check, poll_post_status, recover_stale_posts,
                       effective_plan, ops_stats)
from .tests import make_user, mock_account, text_draft
from .test_approvals import tiktok_post

User = get_user_model()
PNG_1x1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=")
MP4_HEAD = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64


def due_post(ws, account, draft, key, **kw):
    return ScheduledPost.objects.create(
        workspace=ws, draft=draft, account=account,
        scheduled_at=timezone.now() - timedelta(minutes=1),
        idempotency_key=key, **kw)


def confirmed_tiktok(ws):
    return tiktok_post(ws, tiktok_privacy_level="SELF_ONLY",
                       tiktok_music_confirmed_at=timezone.now(),
                       tiktok_settings_confirmed_at=timezone.now())



def fake_creds(testcase, *platforms):
    env = {}
    for platform in platforms:
        env[f"{platform.upper()}_CLIENT_ID"] = "test-id"
        env[f"{platform.upper()}_CLIENT_SECRET"] = "test-secret"
        # Adapter behavior tests model an app whose publishing approval has
        # been granted. Approval-gate tests set their own explicit status.
        env[f"{platform.upper()}_APPROVAL"] = "approved"
    patcher = patch.dict(os.environ, env)
    patcher.start(); testcase.addCleanup(patcher.stop)

@override_settings(MOCK_PUBLISHING=True, PUBLIC_MEDIA_BASE_URL="https://media.example.com")
class TikTokAsyncTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("ttasync")
        fake_creds(self, "tiktok")
        self.adapter = get_adapter("tiktok")

    def _init_post(self):
        post = confirmed_tiktok(self.ws)
        post.scheduled_at = timezone.now() - timedelta(minutes=1); post.save()
        with patch("core.integrations._http",
                   return_value=(200, {"data": {"publish_id": "pub-1"}})):
            process_due()
        post.refresh_from_db()
        return post

    def test_init_is_processing_not_published(self):
        post = self._init_post()
        self.assertEqual(post.state, "processing")
        self.assertEqual(post.platform_publish_id, "pub-1")
        self.assertIsNone(post.published_at)
        self.assertFalse(Notification.objects.filter(
            workspace=self.ws, title="Post published").exists())

    def test_poll_processing_then_published_no_duplicate_init(self):
        post = self._init_post()
        post.next_status_check_at = timezone.now() - timedelta(seconds=1); post.save()
        responses = [
            (200, {"data": {"status": "PROCESSING_UPLOAD"}}),
            (200, {"data": {"status": "PUBLISH_COMPLETE",
                            "publicaly_available_post_id": ["777"]}}),
        ]
        with patch("core.integrations._http", side_effect=responses) as http:
            process_due()
            post.refresh_from_db()
            self.assertEqual(post.state, "processing")
            post.next_status_check_at = timezone.now() - timedelta(seconds=1); post.save()
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state, "published")
        self.assertEqual(post.platform_post_id, "777")
        self.assertIn("777", post.platform_post_url)
        # Only status/fetch calls — publish init was never repeated.
        for call in http.call_args_list:
            self.assertIn("status/fetch", call.args[1])
        self.assertTrue(Notification.objects.filter(
            workspace=self.ws, title="Post published").exists())

    def test_poll_failed_is_terminal_with_reason(self):
        post = self._init_post()
        post.next_status_check_at = timezone.now() - timedelta(seconds=1); post.save()
        with patch("core.integrations._http", return_value=(
                200, {"data": {"status": "FAILED", "fail_reason": "copyright"}})):
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state, "failed")
        self.assertIn("copyright", post.last_error)

    def test_poll_unknown_status_bounded_then_reconciliation(self):
        post = self._init_post()
        post.status_checks = 59
        post.next_status_check_at = timezone.now() - timedelta(seconds=1); post.save()
        with patch("core.integrations._http",
                   return_value=(200, {"data": {"status": "WAT"}})):
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state, "needs_reconciliation")

    def test_processing_survives_restart_via_persisted_id(self):
        # Simulate crash after init: state stuck publishing, lease expired,
        # publish_id persisted -> recovery resumes polling, no re-init.
        post = self._init_post()
        post.state = "publishing"
        post.lease_expires_at = timezone.now() - timedelta(minutes=1); post.save()
        recovered = recover_stale_posts()
        self.assertEqual([p.id for p in recovered], [post.id])
        post.refresh_from_db()
        self.assertEqual(post.state, "processing")


@override_settings(MOCK_PUBLISHING=True)
class WorkerReliabilityTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("worker")
        self.account = mock_account(self.ws)
        self.draft = text_draft(self.ws)

    def test_two_workers_same_job_only_one_claims(self):
        post = due_post(self.ws, self.account, self.draft, "claim-1")
        first = claim_post(post.id)
        second = claim_post(post.id)
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertIsNotNone(first.lease_expires_at)

    def test_stale_without_platform_id_needs_reconciliation_not_republish(self):
        post = due_post(self.ws, self.account, self.draft, "stale-1")
        claimed = claim_post(post.id)
        ScheduledPost.objects.filter(id=post.id).update(
            lease_expires_at=timezone.now() - timedelta(minutes=1))
        with patch.object(type(get_adapter("mock")), "publish") as publish:
            recovered = recover_stale_posts()
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state, "needs_reconciliation")
        publish.assert_not_called()

    def test_accept_then_disconnect_unknown_no_retry(self):
        post = due_post(self.ws, self.account, self.draft, "unknown-1")
        with patch.object(type(get_adapter("mock")), "publish",
                          side_effect=UnknownOutcomeError("dropped")):
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state, "needs_reconciliation")
        self.assertEqual(post.outcome, "unknown")
        with patch.object(type(get_adapter("mock")), "publish") as publish:
            process_due()
        publish.assert_not_called()

    def test_unexpected_error_is_ambiguous(self):
        post = due_post(self.ws, self.account, self.draft, "boom-1")
        with patch.object(type(get_adapter("mock")), "publish",
                          side_effect=RuntimeError("segfault-ish")):
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state, "needs_reconciliation")

    def test_permanent_failure_not_retried(self):
        post = due_post(self.ws, self.account, self.draft, "perm-1")
        with patch.object(type(get_adapter("mock")), "publish",
                          side_effect=PublishError("bad caption", code="validation_failed",
                                                   outcome="permanent")):
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state, "failed")
        self.assertEqual(post.attempts, 1)

    def test_retryable_bounded_with_backoff(self):
        post = due_post(self.ws, self.account, self.draft, "retry-1", max_attempts=2)
        err = PublishError("try later", code="network", outcome="retryable")
        with patch.object(type(get_adapter("mock")), "publish", side_effect=err):
            process_due()
            post.refresh_from_db()
            self.assertEqual(post.state, "scheduled")
            self.assertGreater(post.scheduled_at, timezone.now())
            post.scheduled_at = timezone.now() - timedelta(seconds=1); post.save()
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state, "failed")
        self.assertEqual(post.attempts, 2)

    def test_rate_limit_retry_after_honored(self):
        post = due_post(self.ws, self.account, self.draft, "rl-1")
        with patch.object(type(get_adapter("mock")), "publish",
                          side_effect=RateLimitError(retry_after=1234)):
            process_due()
        post.refresh_from_db()
        delay = (post.scheduled_at - timezone.now()).total_seconds()
        self.assertTrue(1200 < delay <= 1234)

    def test_reconcile_actions(self):
        self.client.force_login(self.user)
        post = due_post(self.ws, self.account, self.draft, "recon-1",
                        state="needs_reconciliation")
        resp = self.client.post(reverse("post_action", args=[post.id, "reconcile_published"]))
        post.refresh_from_db()
        self.assertEqual(post.state, "published")


@override_settings(MOCK_PUBLISHING=True)
class TokenHandlingTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("tokens")
        fake_creds(self, "x")
        self.account = SocialAccount.objects.create(
            workspace=self.ws, platform="x", external_id="x1", handle="h",
            status="connected", encrypted_access_token=encrypt_token("old"),
            encrypted_refresh_token=encrypt_token("refresh-1"),
            token_expires_at=timezone.now() - timedelta(hours=1))
        self.draft = text_draft(self.ws)

    def test_refresh_rotation_and_expiry_update(self):
        post = due_post(self.ws, self.account, self.draft, "tok-1")
        tokens = TokenSet(access_token="new", refresh_token="refresh-2", expires_in=7200)
        adapter = get_adapter("x")
        with patch.object(type(adapter), "refresh", return_value=tokens), \
             patch.object(type(adapter), "publish",
                          return_value=PublishResult("1", "https://x.com/h/status/1")):
            process_due()
        self.account.refresh_from_db()
        self.assertEqual(decrypt_token(self.account.encrypted_access_token), "new")
        self.assertEqual(decrypt_token(self.account.encrypted_refresh_token), "refresh-2")
        self.assertGreater(self.account.token_expires_at, timezone.now())
        post.refresh_from_db(); self.assertEqual(post.state, "published")

    def test_revoked_refresh_marks_reauthorization_no_retry(self):
        post = due_post(self.ws, self.account, self.draft, "tok-2")
        adapter = get_adapter("x")
        with patch.object(type(adapter), "refresh",
                          side_effect=TokenExpiredError("revoked")):
            process_due()
        post.refresh_from_db(); self.account.refresh_from_db()
        self.assertEqual(post.state, "failed")
        self.assertEqual(self.account.status, "requires_reauthorization")

    def test_refresh_http_400_normalized_to_token_expired(self):
        adapter = get_adapter("x")
        with patch("core.integrations._http",
                   side_effect=PublishError("bad", code="http_400", outcome="rejected")):
            with self.assertRaises(TokenExpiredError):
                adapter.refresh(self.account)

    def test_retry_after_http_date_parsed(self):
        headers = {"Retry-After": "Wed, 01 Jan 2098 00:00:00 GMT"}
        self.assertGreater(_retry_after_seconds(headers), 3600)
        self.assertEqual(_retry_after_seconds({"Retry-After": "42"}), 42)


class HttpOutcomeTests(TestCase):
    def _urlerror(self):
        return urllib.error.URLError("connection reset")

    def test_network_on_publish_is_unknown(self):
        with patch("core.integrations.urllib.request.urlopen", side_effect=self._urlerror()):
            with self.assertRaises(UnknownOutcomeError):
                _http("POST", "https://example.com/publish", json_body={},
                      ambiguous_on_network=True)

    def test_network_on_read_is_retryable(self):
        with patch("core.integrations.urllib.request.urlopen", side_effect=self._urlerror()):
            with self.assertRaises(PublishError) as cm:
                _http("GET", "https://example.com/me")
        self.assertEqual(cm.exception.outcome, "retryable")


@override_settings(MOCK_PUBLISHING=True)
class XPkceTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("xuser")
        self.client.force_login(self.user)
        self.env = patch.dict(os.environ, {"X_CLIENT_ID": "cid", "X_CLIENT_SECRET": "sec"})
        self.env.start(); self.addCleanup(self.env.stop)

    def test_authorize_url_uses_s256_of_stored_verifier(self):
        resp = self.client.get(reverse("oauth_start", args=["x"]))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("code_challenge_method=S256", resp.url)
        self.assertNotIn("code_challenge=challenge", resp.url)
        state = OAuthState.objects.get(user=self.user, platform="x")
        verifier = decrypt_token(state.encrypted_code_verifier)
        self.assertGreaterEqual(len(verifier), 43)
        self.assertIn(f"code_challenge={pkce_challenge(verifier)}", resp.url)
        # Verifier itself never leaves the server.
        self.assertNotIn(verifier, resp.url)

    def test_each_request_gets_fresh_verifier(self):
        self.client.get(reverse("oauth_start", args=["x"]))
        self.client.get(reverse("oauth_start", args=["x"]))
        verifiers = [decrypt_token(s.encrypted_code_verifier)
                     for s in OAuthState.objects.filter(user=self.user, platform="x")]
        self.assertEqual(len(set(verifiers)), 2)

    def test_callback_replay_rejected(self):
        state = OAuthState.issue(self.user, "x")
        state.encrypted_code_verifier = encrypt_token(pkce_verifier()); state.save()
        tokens = TokenSet(access_token="at", external_id="42", handle="h")
        with patch.object(type(get_adapter("x")), "exchange_code",
                          return_value=tokens) as exchange:
            url = reverse("oauth_callback", args=["x"])
            r1 = self.client.get(url, {"state": state.state, "code": "c1"})
            r2 = self.client.get(url, {"state": state.state, "code": "c1"})
        self.assertEqual(exchange.call_count, 1)
        self.assertTrue(SocialAccount.objects.filter(platform="x", external_id="42").exists())

    def test_expired_state_rejected_and_cleanup(self):
        state = OAuthState.issue(self.user, "x")
        state.expires_at = timezone.now() - timedelta(minutes=1); state.save()
        with patch.object(type(get_adapter("x")), "exchange_code") as exchange:
            self.client.get(reverse("oauth_callback", args=["x"]),
                            {"state": state.state, "code": "c"})
        exchange.assert_not_called()
        self.assertEqual(OAuthState.cleanup_expired(), 1)

    def test_other_users_state_rejected(self):
        other, _ = make_user("xother")
        state = OAuthState.issue(other, "x")
        with patch.object(type(get_adapter("x")), "exchange_code") as exchange:
            self.client.get(reverse("oauth_callback", args=["x"]),
                            {"state": state.state, "code": "c"})
        exchange.assert_not_called()

    def test_exchange_sends_verifier_and_basic_auth(self):
        adapter = get_adapter("x")
        payload = {"access_token": "at", "refresh_token": "rt", "expires_in": 7200}
        profile = {"data": {"id": "42", "username": "h", "name": "H"}}
        with patch("core.integrations._http", side_effect=[(200, payload), (200, profile)]) as http:
            tokens = adapter.exchange_code("code", code_verifier="verifier-123")
        data = http.call_args_list[0].kwargs["data"]
        self.assertEqual(data["code_verifier"], "verifier-123")
        self.assertTrue(http.call_args_list[0].kwargs["headers"]["Authorization"].startswith("Basic "))
        self.assertEqual(tokens.external_id, "42")

    def test_exchange_without_verifier_refused(self):
        with self.assertRaises(PublishError):
            get_adapter("x").exchange_code("code")


@override_settings(MOCK_PUBLISHING=True, PUBLIC_MEDIA_BASE_URL="https://media.example.com")
class InstagramContainerTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("iguser")
        fake_creds(self, "instagram")
        self.account = SocialAccount.objects.create(
            workspace=self.ws, platform="instagram", external_id="999", handle="myig",
            status="connected", encrypted_access_token=encrypt_token("page-token"),
            metadata={"page_id": "111"})
        self.draft = Draft.objects.create(workspace=self.ws, kind="video", title="Reel",
                                          caption="hi", file="workspaces/x/v.mp4")
        self.adapter = get_adapter("instagram")

    def test_container_processing_then_publish_once(self):
        post = due_post(self.ws, self.account, self.draft, "ig-1")
        with patch("core.integrations._http", return_value=(200, {"id": "cont1"})):
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state, "processing")
        self.assertEqual(post.platform_publish_id, "cont1")
        # Still processing
        post.next_status_check_at = timezone.now() - timedelta(seconds=1); post.save()
        with patch("core.integrations._http",
                   return_value=(200, {"status_code": "IN_PROGRESS"})):
            process_due()
        post.refresh_from_db(); self.assertEqual(post.state, "processing")
        # Finished -> media_publish exactly once
        post.next_status_check_at = timezone.now() - timedelta(seconds=1); post.save()
        with patch("core.integrations._http",
                   side_effect=[(200, {"status_code": "FINISHED"}),
                                (200, {"id": "media1"})]) as http:
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state, "published")
        self.assertEqual(post.platform_post_id, "media1")
        publish_calls = [c for c in http.call_args_list if "media_publish" in c.args[1]]
        self.assertEqual(len(publish_calls), 1)

    def test_container_error_terminal(self):
        post = due_post(self.ws, self.account, self.draft, "ig-2",
                        state="processing", platform_publish_id="cont9",
                        next_status_check_at=timezone.now() - timedelta(seconds=1))
        with patch("core.integrations._http",
                   return_value=(200, {"status_code": "ERROR", "status": "bad codec"})):
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state, "failed")


class YouTubeUploadTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("ytuser")
        self.account = SocialAccount.objects.create(
            workspace=self.ws, platform="youtube", external_id="chan1", handle="Chan",
            status="connected", encrypted_access_token=encrypt_token("yt-token"))
        content = MP4_HEAD + b"\x01" * 5000
        self.draft = Draft.objects.create(
            workspace=self.ws, kind="video", title="Vid", caption="desc",
            file=SimpleUploadedFile("v.mp4", content, "video/mp4"),
            mime_type="video/mp4", size_bytes=len(content))
        self.adapter = get_adapter("youtube")
        self.adapter.CHUNK_BYTES = 1024

    def test_chunked_upload_with_308_resume(self):
        post = due_post(self.ws, self.account, self.draft, "yt-1")
        ranges = []
        def fake_put(url, chunk, mime, start, end, total, token):
            ranges.append((start, end, len(chunk)))
            if start == 0:
                return 308, {}, {"Range": "bytes=0-1023"}
            if end + 1 < total:
                return 308, {}, {"Range": f"bytes=0-{end}"}
            return 201, {"id": "vid1"}, {}
        with patch.object(type(self.adapter), "_start_session",
                          return_value="https://upload.example/session"), \
             patch.object(type(self.adapter), "_put_chunk", side_effect=fake_put):
            result = self.adapter.publish(post)
        self.assertEqual(result.platform_post_id, "vid1")
        self.assertTrue(all(length <= 1024 for _, _, length in ranges))
        post.refresh_from_db()
        self.assertEqual(post.upload_session_url, "")  # cleared on success

    def test_resume_from_persisted_session(self):
        post = due_post(self.ws, self.account, self.draft, "yt-2",
                        upload_session_url="https://upload.example/session",
                        upload_offset=1024)
        with patch.object(type(self.adapter), "_resume_offset", return_value=2048), \
             patch.object(type(self.adapter), "_start_session") as start, \
             patch.object(type(self.adapter), "_put_chunk",
                          return_value=(201, {"id": "vid2"}, {})) as put:
            result = self.adapter.publish(post)
        start.assert_not_called()
        self.assertEqual(put.call_args.args[3], 2048)  # resumed at server offset
        self.assertEqual(result.platform_post_id, "vid2")

    def test_expired_session_starts_fresh(self):
        post = due_post(self.ws, self.account, self.draft, "yt-3",
                        upload_session_url="https://upload.example/old",
                        upload_offset=1024)
        with patch.object(type(self.adapter), "_resume_offset", return_value=None), \
             patch.object(type(self.adapter), "_start_session",
                          return_value="https://upload.example/new") as start, \
             patch.object(type(self.adapter), "_put_chunk",
                          return_value=(201, {"id": "vid3"}, {})):
            self.adapter.publish(post)
        start.assert_called_once()


class MediaValidationTests(TestCase):
    def test_sniff_formats(self):
        self.assertEqual(sniff_format(MP4_HEAD), "mp4")
        self.assertEqual(sniff_format(PNG_1x1), "png")
        self.assertEqual(sniff_format(b"MZ\x90\x00"), "")

    def test_renamed_executable_rejected(self):
        f = SimpleUploadedFile("video.mp4", b"MZ" + b"\x00" * 100, "video/mp4")
        with self.assertRaises(MediaValidationError):
            validate_upload(f, "video")

    def test_extension_content_mismatch_rejected(self):
        f = SimpleUploadedFile("pic.jpg", PNG_1x1, "image/jpeg")
        with self.assertRaises(MediaValidationError):
            validate_upload(f, "image")

    def test_malformed_image_rejected(self):
        f = SimpleUploadedFile("pic.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 4, "image/png")
        with self.assertRaises(MediaValidationError):
            validate_upload(f, "image")

    def test_valid_png_dimensions(self):
        info = validate_upload(SimpleUploadedFile("p.png", PNG_1x1, "image/png"), "image")
        self.assertEqual((info["width"], info["height"]), (1, 1))

    def test_upload_view_rejects_fake_video(self):
        user, ws = make_user("upuser")
        self.client.force_login(user)
        resp = self.client.post(reverse("draft_create"), {
            "kind": "video", "title": "Fake", "caption": "x",
            "file": SimpleUploadedFile("v.mp4", b"not a video at all........", "video/mp4")})
        self.assertEqual(resp.status_code, 200)  # form error, not saved
        self.assertFalse(Draft.objects.filter(workspace=ws).exists())


@override_settings(MOCK_PUBLISHING=True)
class IsolationHardeningTests(TestCase):
    def setUp(self):
        self.alice, self.aws = make_user("alice2")
        self.bob, self.bws = make_user("bob2")
        self.draft = Draft.objects.create(
            workspace=self.aws, kind="image", title="Secret pic",
            file=SimpleUploadedFile("p.png", PNG_1x1, "image/png"),
            mime_type="image/png", size_bytes=len(PNG_1x1))
        self.account = mock_account(self.aws)
        self.post = ScheduledPost.objects.create(
            workspace=self.aws, draft=self.draft, account=self.account,
            scheduled_at=timezone.now() + timedelta(days=1), idempotency_key="iso2-1")
        Notification.objects.create(workspace=self.aws, title="Alice only")

    def test_other_user_cannot_download_media(self):
        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(
            reverse("draft_file", args=[self.draft.id])).status_code, 404)
        self.client.force_login(self.alice)
        resp = self.client.get(reverse("draft_file", args=[self.draft.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Content-Type-Options"], "nosniff")

    def test_other_user_cannot_reschedule_or_reorder(self):
        self.client.force_login(self.bob)
        self.assertEqual(self.client.post(
            reverse("post_reschedule", args=[self.post.id]),
            {"date": "2027-01-01", "time": "10:00"}).status_code, 404)
        self.assertEqual(self.client.post(
            reverse("post_action", args=[self.post.id, "up"])).status_code, 404)
        self.assertEqual(self.client.post(
            reverse("post_action", args=[self.post.id, "reconcile_retry"])).status_code, 404)

    def test_notifications_scoped(self):
        self.client.force_login(self.bob)
        resp = self.client.get(reverse("notifications"))
        self.assertNotContains(resp, "Alice only")

    def test_billing_scoped_to_own_workspace(self):
        self.aws.subscription.plan = Plan.objects.get(slug="professional")
        self.aws.subscription.save()
        self.bws.subscription.plan = Plan.objects.get(slug="free")
        self.bws.subscription.save()
        self.client.force_login(self.bob)
        resp = self.client.get(reverse("billing"))
        self.assertEqual(resp.context["current"].workspace_id, self.bws.id)

    def test_admin_endpoints_require_staff(self):
        self.client.force_login(self.bob)
        resp = self.client.get(reverse("admin_dashboard"))
        self.assertIn(resp.status_code, (302, 403))
        resp = self.client.post(reverse("admin_suspend", args=[self.alice.id]))
        self.assertIn(resp.status_code, (302, 403))
        self.alice.refresh_from_db()
        self.assertTrue(self.alice.is_active)

    def test_tiktok_settings_scoped(self):
        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(
            reverse("tiktok_settings", args=[self.post.id])).status_code, 404)


class EntitlementTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("entuser", plan="professional")

    def test_canceled_subscription_falls_back_to_free_limits(self):
        self.ws.subscription.status = "canceled"; self.ws.subscription.save()
        self.assertEqual(effective_plan(self.ws).slug, "free")

    def test_active_keeps_paid_plan(self):
        self.ws.subscription.status = "active"; self.ws.subscription.save()
        self.assertEqual(effective_plan(self.ws).slug, "professional")

    def test_past_due_grace_until_period_end(self):
        sub = self.ws.subscription
        sub.status = "past_due"
        sub.current_period_end = timezone.now() + timedelta(days=3); sub.save()
        self.assertEqual(effective_plan(self.ws).slug, "professional")
        sub.current_period_end = timezone.now() - timedelta(days=1); sub.save()
        self.assertEqual(effective_plan(self.ws).slug, "free")


class OpsTests(TestCase):
    def test_ops_stats_shape(self):
        stats = ops_stats()
        for key in ("queue", "stale_publishing", "needs_reconciliation",
                    "failures_24h", "unknown_outcomes_24h",
                    "accounts_requiring_reauthorization", "tokens_expiring_7d",
                    "storage_bytes_total", "billing_events_unprocessed",
                    "worker_heartbeats"):
            self.assertIn(key, stats)
        self.assertIn("processing", stats["queue"])


@override_settings(STRIPE_SECRET_KEY="sk_test_fake",
                   STRIPE_WEBHOOK_SECRET="whsec_fake", BILLING_PROVIDER="stripe")
class BillingHardeningTests(TestCase):
    def setUp(self):
        from .billing import handle_stripe_event
        self.handle = handle_stripe_event
        self.user, self.ws = make_user("billuser", plan="starter")
        sub = self.ws.subscription
        sub.provider = "stripe"; sub.provider_customer_id = "cus_9"
        sub.provider_subscription_id = "sub_9"; sub.status = "active"; sub.save()
        Plan.objects.filter(slug="starter").update(stripe_price_id="price_starter_1")

    def test_full_refund_downgrades_partial_keeps(self):
        partial = {"id": "evt_r1", "type": "charge.refunded", "created": 2000,
                   "data": {"object": {"customer": "cus_9", "amount": 1200,
                                       "amount_refunded": 100}}}
        self.assertEqual(self.handle(partial), "processed")
        self.ws.subscription.refresh_from_db()
        self.assertEqual(self.ws.subscription.plan.slug, "starter")
        full = {"id": "evt_r2", "type": "charge.refunded", "created": 2001,
                "data": {"object": {"customer": "cus_9", "amount": 1200,
                                    "amount_refunded": 1200}}}
        self.handle(full)
        self.ws.subscription.refresh_from_db()
        self.assertEqual(self.ws.subscription.plan.slug, "free")

    def test_out_of_order_subscription_event_ignored(self):
        newer = {"id": "evt_o1", "type": "customer.subscription.deleted",
                 "created": 3000,
                 "data": {"object": {"id": "sub_9", "customer": "cus_9",
                                     "status": "canceled",
                                     "metadata": {"workspace_id": str(self.ws.id)}}}}
        self.handle(newer)
        self.ws.subscription.refresh_from_db()
        self.assertEqual(self.ws.subscription.plan.slug, "free")
        older = {"id": "evt_o2", "type": "customer.subscription.updated",
                 "created": 2500,
                 "data": {"object": {"id": "sub_9", "customer": "cus_9",
                                     "status": "active",
                                     "metadata": {"workspace_id": str(self.ws.id)},
                                     "items": {"data": [{"price": {"id": "price_starter_1"}}]}}}}
        self.assertEqual(self.handle(older), "ignored")
        self.ws.subscription.refresh_from_db()
        self.assertEqual(self.ws.subscription.plan.slug, "free")
        self.assertEqual(self.ws.subscription.status, "canceled")

    def test_unpaid_checkout_does_not_activate(self):
        self.ws.subscription.plan = Plan.objects.get(slug="free")
        self.ws.subscription.status = "active"; self.ws.subscription.save()
        event = {"id": "evt_u1", "type": "checkout.session.completed", "created": 4000,
                 "data": {"object": {"customer": "cus_9", "subscription": "sub_9",
                                     "payment_status": "unpaid",
                                     "metadata": {"workspace_id": str(self.ws.id),
                                                  "plan_slug": "starter"}}}}
        self.handle(event)
        self.ws.subscription.refresh_from_db()
        self.assertEqual(self.ws.subscription.status, "incomplete")
        self.assertEqual(effective_plan(self.ws).slug, "free")

    def test_missing_workspace_metadata_ignored(self):
        event = {"id": "evt_m1", "type": "checkout.session.completed", "created": 4001,
                 "data": {"object": {"customer": "cus_unknown", "subscription": "sub_x",
                                     "payment_status": "paid", "metadata": {}}}}
        self.assertEqual(self.handle(event), "processed")
        self.ws.subscription.refresh_from_db()
        self.assertEqual(self.ws.subscription.plan.slug, "starter")  # unchanged



class PlatformApprovalGateTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("approvalgate")
        self.env = patch.dict(os.environ, {
            "FACEBOOK_CLIENT_ID": "test-id",
            "FACEBOOK_CLIENT_SECRET": "test-secret",
            "FACEBOOK_APPROVAL": "awaiting",
            "TIKTOK_CLIENT_ID": "test-tt-id",
            "TIKTOK_CLIENT_SECRET": "test-tt-secret",
            "TIKTOK_APPROVAL": "awaiting",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_facebook_waiting_for_approval_is_blocked_before_api_call(self):
        account = SocialAccount.objects.create(
            workspace=self.ws, platform="facebook", external_id="page-1",
            handle="Page", status="connected",
            encrypted_access_token=encrypt_token("page-token"))
        draft = text_draft(self.ws)
        post = due_post(self.ws, account, draft, "approval-facebook")
        adapter = get_adapter("facebook")
        with patch.object(type(adapter), "publish") as publish:
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state, "failed")
        self.assertEqual(post.last_error_code, "awaiting_approval")
        publish.assert_not_called()

    def test_tiktok_unaudited_self_only_is_narrowly_allowed(self):
        post = confirmed_tiktok(self.ws)
        post.scheduled_at = timezone.now() - timedelta(minutes=1)
        post.save()
        adapter = get_adapter("tiktok")
        with patch.object(type(adapter), "publish", return_value=PublishResult(
                outcome="processing", platform_publish_id="unaudited-pub")) as publish:
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state, "processing")
        publish.assert_called_once()

    def test_restricted_tiktok_cannot_use_unaudited_exception(self):
        os.environ["TIKTOK_APPROVAL"] = "restricted"
        post = confirmed_tiktok(self.ws)
        post.scheduled_at = timezone.now() - timedelta(minutes=1)
        post.save()
        adapter = get_adapter("tiktok")
        with patch.object(type(adapter), "publish") as publish:
            process_due()
        post.refresh_from_db()
        self.assertEqual(post.state, "failed")
        self.assertEqual(post.last_error_code, "publishing_restricted")
        publish.assert_not_called()

    def test_meta_graph_version_is_centralized_and_supported_default(self):
        from .integrations import META_GRAPH_API_VERSION, FacebookAdapter
        self.assertEqual(META_GRAPH_API_VERSION, "v26.0")
        self.assertIn("/v26.0/", FacebookAdapter.authorize_url)
