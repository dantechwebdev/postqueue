"""Meta App Review + TikTok Direct Post audit readiness tests.
All platform HTTP is mocked — no network calls."""
import os
from datetime import timedelta
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from .crypto import encrypt_token, decrypt_token
from .integrations import get_adapter, PublishError, TokenSet
from .models import Draft, SocialAccount, ScheduledPost, PendingMetaConnection
from .services import ensure_plans, ensure_workspace
from .tests import make_user

User = get_user_model()

PAGES = [
    {"page_id": "111", "page_name": "My Page", "page_access_token": "page-token-1",
     "ig_id": "999", "ig_username": "myig"},
    {"page_id": "222", "page_name": "No IG Page", "page_access_token": "page-token-2",
     "ig_id": "", "ig_username": ""},
]


class LegalPageTests(TestCase):
    def test_legal_pages_public(self):
        for name in ("privacy", "terms", "data_deletion"):
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 200, name)
    def test_privacy_mentions_permissions_and_no_passwords(self):
        resp = self.client.get(reverse("privacy"))
        for text in ("pages_manage_posts", "instagram_content_publish",
                     "video.publish", "never ask for", "Stripe"):
            self.assertContains(resp, text)
    def test_landing_links_legal_pages(self):
        resp = self.client.get(reverse("landing"))
        for name in ("privacy", "terms", "data_deletion"):
            self.assertContains(resp, reverse(name))
    @override_settings(SUPPORT_EMAIL="help@postqueue.example",
                       LEGAL_ENTITY_NAME="PostQueue Ltd")
    def test_support_email_and_entity_from_settings(self):
        resp = self.client.get(reverse("data_deletion"))
        self.assertContains(resp, "help@postqueue.example")
        self.assertContains(resp, "PostQueue Ltd")


class MetaScopeTests(TestCase):
    def test_instagram_scopes_include_dependencies(self):
        scopes = get_adapter("instagram").scopes
        for s in ("instagram_basic", "instagram_content_publish", "pages_show_list",
                  "pages_read_engagement", "pages_read_user_content"):
            self.assertIn(s, scopes)


@override_settings(MOCK_PUBLISHING=True)
class MetaSelectionTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("metauser")
        self.client.force_login(self.user)
        # Page/IG verification calls Graph; mock them (unit-level only).
        for target, rv in (("core.views.verify_facebook_page",
                            {"page_id": "111", "page_name": "My Page"}),
                           ("core.views.verify_instagram_account",
                            {"ig_id": "999", "ig_username": "myig",
                             "account_type": "BUSINESS"})):
            patcher = patch(target, return_value=rv)
            patcher.start(); self.addCleanup(patcher.stop)
    def _pending(self, platform="facebook", pages=None, user=None, ws=None):
        pages = PAGES if pages is None else pages
        return PendingMetaConnection.objects.create(
            user=user or self.user, workspace=ws or self.ws, platform=platform,
            candidates=[{**{k: v for k, v in pg.items() if k != "page_access_token"},
                         "encrypted_page_token": encrypt_token(pg["page_access_token"])}
                        for pg in pages],
            scopes="pages_show_list", expires_at=timezone.now() + timedelta(minutes=15))
    def test_selection_page_hides_page_tokens(self):
        pending = self._pending()
        resp = self.client.get(reverse("meta_select", args=[pending.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "My Page")
        self.assertNotContains(resp, "page-token-1")
    def test_facebook_page_selection_creates_account_with_page_token(self):
        pending = self._pending("facebook")
        with patch.dict(os.environ, {"FACEBOOK_APPROVAL": "approved"}):
            resp = self.client.post(reverse("meta_select", args=[pending.id]),
                                    {"page_id": "111"})
        self.assertEqual(resp.status_code, 302)
        acct = SocialAccount.objects.get(workspace=self.ws, platform="facebook")
        self.assertEqual(acct.external_id, "111")
        self.assertEqual(acct.display_name, "My Page")
        self.assertEqual(decrypt_token(acct.encrypted_access_token), "page-token-1")
        self.assertEqual(acct.status, "publishing_enabled")
        self.assertFalse(PendingMetaConnection.objects.filter(id=pending.id).exists())
    def test_instagram_selection_uses_ig_id_and_username(self):
        pending = self._pending("instagram")
        resp = self.client.post(reverse("meta_select", args=[pending.id]),
                                {"page_id": "111"})
        self.assertEqual(resp.status_code, 302)
        acct = SocialAccount.objects.get(workspace=self.ws, platform="instagram")
        self.assertEqual(acct.external_id, "999")
        self.assertEqual(acct.handle, "myig")
        self.assertEqual(decrypt_token(acct.encrypted_access_token), "page-token-1")
        self.assertEqual(acct.metadata["page_id"], "111")
        self.assertEqual(acct.status, "connected")  # approval not yet granted
    def test_instagram_page_without_ig_rejected_with_guidance(self):
        pending = self._pending("instagram")
        resp = self.client.post(reverse("meta_select", args=[pending.id]),
                                {"page_id": "222"}, follow=True)
        self.assertContains(resp, "no Instagram Business/Creator account linked")
        self.assertFalse(SocialAccount.objects.filter(platform="instagram").exists())
    def test_no_pages_shows_guidance(self):
        pending = self._pending("facebook", pages=[])
        resp = self.client.get(reverse("meta_select", args=[pending.id]))
        self.assertContains(resp, "No Facebook Pages found")
    def test_other_user_cannot_use_pending_connection(self):
        pending = self._pending()
        other, _ = make_user("otheruser")
        self.client.force_login(other)
        self.assertEqual(self.client.get(
            reverse("meta_select", args=[pending.id])).status_code, 404)
    def test_expired_pending_connection_rejected(self):
        pending = self._pending()
        pending.expires_at = timezone.now() - timedelta(minutes=1); pending.save()
        resp = self.client.get(reverse("meta_select", args=[pending.id]))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(PendingMetaConnection.objects.filter(id=pending.id).exists())
    def test_oauth_callback_fetches_pages_and_redirects_to_selection(self):
        from .models import OAuthState
        state = OAuthState.issue(self.user, "facebook")
        tokens = TokenSet(access_token="user-token", external_id="person1",
                          handle="Person", display_name="Person")
        with patch.object(type(get_adapter("facebook")), "exchange_code",
                          return_value=tokens), \
             patch("core.views.exchange_meta_long_lived",
                   return_value=("user-token", 3600)), \
             patch("core.integrations.fetch_meta_pages", return_value=PAGES) as fetch:
            resp = self.client.get(reverse("oauth_callback", args=["facebook"]),
                                   {"state": state.state, "code": "abc"})
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/accounts/meta/select/", resp.url)
        fetch.assert_called_once_with("user-token")
        pending = PendingMetaConnection.objects.get(user=self.user)
        # Page tokens stashed encrypted, not plaintext
        self.assertNotIn("page-token-1", str(pending.candidates))
        self.assertEqual(decrypt_token(pending.candidates[0]["encrypted_page_token"]),
                         "page-token-1")
        # No account created until the user selects a Page
        self.assertFalse(SocialAccount.objects.filter(platform="facebook").exists())
    def test_fetch_meta_pages_parses_graph_response(self):
        payload = {"data": [{"id": "111", "name": "My Page", "access_token": "pt",
                             "instagram_business_account": {"id": "999", "username": "myig"}}]}
        with patch("core.integrations._http", return_value=(200, payload)) as http:
            pages = get_adapter("instagram").fetch_pages("user-token")
        self.assertEqual(pages[0]["ig_username"], "myig")
        url = http.call_args[0][1]
        self.assertIn("/me/accounts", url)
        self.assertIn("instagram_business_account", url)


def tiktok_post(ws, **kw):
    acct = SocialAccount.objects.create(
        workspace=ws, platform="tiktok", external_id="tt1", handle="creator",
        display_name="Creator Name", status="connected",
        encrypted_access_token=encrypt_token("tt-token"))
    draft = Draft.objects.create(workspace=ws, kind="video", title="Vid",
                                 caption="hello tiktok", file="workspaces/x/v.mp4")
    defaults = dict(workspace=ws, draft=draft, account=acct,
                    scheduled_at=timezone.now() + timedelta(days=1),
                    idempotency_key=f"tt-{timezone.now().timestamp()}-{kw.get('privacy','x')}")
    post = ScheduledPost.objects.create(**defaults)
    for k, v in kw.items():
        setattr(post, k, v)
    if kw:
        post.save()
    return post


@override_settings(MOCK_PUBLISHING=True, PUBLIC_MEDIA_BASE_URL="https://media.example.com")
class TikTokPublishTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("ttuser")
        self.adapter = get_adapter("tiktok")
    def _confirmed(self, **kw):
        kw.setdefault("tiktok_privacy_level", "PUBLIC_TO_EVERYONE")
        kw.setdefault("tiktok_music_confirmed_at", timezone.now())
        kw.setdefault("tiktok_settings_confirmed_at", timezone.now())
        return tiktok_post(self.ws, **kw)
    def test_publish_refuses_without_privacy_choice(self):
        post = tiktok_post(self.ws, tiktok_music_confirmed_at=timezone.now())
        with self.assertRaises(PublishError) as cm:
            self.adapter.publish(post)
        self.assertEqual(cm.exception.code, "tiktok_settings_incomplete")
        self.assertFalse(cm.exception.retryable)
    def test_publish_refuses_without_music_confirmation(self):
        post = tiktok_post(self.ws, tiktok_privacy_level="SELF_ONLY")
        with self.assertRaises(PublishError):
            self.adapter.publish(post)
    def test_branded_content_private_rejected(self):
        post = self._confirmed(tiktok_privacy_level="SELF_ONLY",
                               tiktok_brand_content=True)
        with patch.dict(os.environ, {"TIKTOK_APPROVAL": "approved"}):
            with self.assertRaises(PublishError) as cm:
                self.adapter.publish(post)
        self.assertIn("Branded content cannot be posted as private", str(cm.exception))
    def test_publish_sends_creator_settings(self):
        post = self._confirmed(tiktok_allow_comment=True, tiktok_brand_organic=True)
        payload = {"data": {"publish_id": "pub1"}}
        with patch.dict(os.environ, {"TIKTOK_APPROVAL": "approved"}), \
             patch("core.integrations._http", return_value=(200, payload)) as http:
            result = self.adapter.publish(post)
        # Init accepted != published: processing outcome with publish_id.
        self.assertEqual(result.outcome, "processing")
        self.assertEqual(result.platform_publish_id, "pub1")
        self.assertEqual(result.platform_post_id, "")
        body = http.call_args.kwargs["json_body"]["post_info"]
        self.assertEqual(body["privacy_level"], "PUBLIC_TO_EVERYONE")
        self.assertFalse(body["disable_comment"])   # allowed -> not disabled
        self.assertTrue(body["disable_duet"])       # unchecked -> disabled
        self.assertTrue(body["disable_stitch"])
        self.assertTrue(body["brand_organic_toggle"])
        self.assertFalse(body["brand_content_toggle"])
    def test_unaudited_forces_self_only(self):
        post = self._confirmed()
        payload = {"data": {"publish_id": "pub2"}}
        with patch.dict(os.environ, {"TIKTOK_APPROVAL": "awaiting"}), \
             patch("core.integrations._http", return_value=(200, payload)) as http:
            result = self.adapter.publish(post)
        body = http.call_args.kwargs["json_body"]["post_info"]
        self.assertEqual(body["privacy_level"], "SELF_ONLY")
        self.assertTrue(result.metadata["privacy_forced_self_only"])
    def test_creator_info_query(self):
        post = self._confirmed()
        payload = {"data": {"creator_username": "creator",
                            "creator_nickname": "Creator Name",
                            "privacy_level_options": ["SELF_ONLY", "PUBLIC_TO_EVERYONE"],
                            "comment_disabled": False, "duet_disabled": True,
                            "stitch_disabled": False}}
        with patch("core.integrations._http", return_value=(200, payload)) as http:
            info = self.adapter.creator_info(post.account)
        self.assertEqual(info["creator_nickname"], "Creator Name")
        self.assertTrue(info["duet_disabled"])
        self.assertIn("creator_info/query", http.call_args[0][1])


@override_settings(MOCK_PUBLISHING=True)
class TikTokSettingsUITests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("ttui")
        self.client.force_login(self.user)
        self.post = tiktok_post(self.ws)
    def test_settings_page_no_preselected_privacy_unchecked_toggles(self):
        resp = self.client.get(reverse("tiktok_settings", args=[self.post.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Creator Name")
        self.assertContains(resp, "Choose privacy level")
        self.assertContains(resp, "By posting, you agree to TikTok's Music Usage Confirmation")
        # No privacy option preselected, toggles unchecked for a fresh post
        self.assertNotContains(resp, 'value="PUBLIC_TO_EVERYONE" selected')
        self.assertNotContains(resp, 'name="allow_comment" checked')
        self.assertNotContains(resp, 'name="brand_content" checked')
    def test_save_settings_requires_music_confirmation(self):
        resp = self.client.post(reverse("tiktok_settings", args=[self.post.id]),
                                {"privacy_level": "SELF_ONLY", "caption": "hi"},
                                follow=True)
        self.assertContains(resp, "Music Usage Confirmation")
        self.post.refresh_from_db()
        self.assertFalse(self.post.tiktok_settings_complete)
    def test_save_settings_happy_path(self):
        resp = self.client.post(reverse("tiktok_settings", args=[self.post.id]), {
            "privacy_level": "FOLLOWER_OF_CREATOR", "caption": "new caption",
            "allow_comment": "on", "brand_organic": "on",
            "music_confirmation": "on"})
        self.assertEqual(resp.status_code, 302)
        self.post.refresh_from_db()
        self.assertTrue(self.post.tiktok_settings_complete)
        self.assertEqual(self.post.tiktok_privacy_level, "FOLLOWER_OF_CREATOR")
        self.assertTrue(self.post.tiktok_allow_comment)
        self.assertFalse(self.post.tiktok_allow_duet)
        self.assertEqual(self.post.caption_override, "new caption")
    def test_branded_private_rejected_in_ui(self):
        resp = self.client.post(reverse("tiktok_settings", args=[self.post.id]), {
            "privacy_level": "SELF_ONLY", "caption": "hi",
            "brand_content": "on", "music_confirmation": "on"}, follow=True)
        self.assertContains(resp, "Branded content cannot be posted as private")
        self.post.refresh_from_db()
        self.assertFalse(self.post.tiktok_settings_complete)
    def test_queue_warns_on_incomplete_tiktok_post(self):
        resp = self.client.get(reverse("queue"))
        self.assertContains(resp, "TikTok settings needed")
    def test_other_user_cannot_open_tiktok_settings(self):
        other, _ = make_user("ttother")
        self.client.force_login(other)
        self.assertEqual(self.client.get(
            reverse("tiktok_settings", args=[self.post.id])).status_code, 404)
