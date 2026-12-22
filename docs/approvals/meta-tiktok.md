# PostQueue — Meta App Review + TikTok Direct Post Audit Kit

Everything in code is done. This kit is the click-by-click console work only
you (the account/business owner) can do: create the developer apps, complete
business verification, record screencasts with your real Page / Instagram /
TikTok, and submit. Copy-paste blocks are marked with `>`.

**Already done in code (don't rebuild these):**
- Public pages: `/privacy/`, `/terms/`, `/data-deletion/` (no login, linked in footer)
- Meta Page / Instagram asset-selection screen after Facebook Login
  (Page tokens encrypted server-side, never shown in the browser)
- Instagram scopes include the Advanced Access dependencies
  (`pages_read_engagement`, `pages_read_user_content`)
- TikTok per-post settings screen: creator name, content preview, privacy
  dropdown with **nothing preselected**, comment/duet/stitch unchecked by
  default, commercial-content disclosure toggles, and the exact
  "By posting, you agree to TikTok's Music Usage Confirmation" express-consent
  checkbox. Publishing refuses posts without confirmed settings, and forces
  `SELF_ONLY` until the audit passes.
- App icon: `docs/approvals/postqueue-icon-1024.png` (1024×1024)

---

## 0. Order of operations — read first

1. **Stable domain first (strongly recommended).** OAuth redirect URIs, Meta
   app domains, TikTok website/domain verification, and the media domain
   (`PUBLIC_MEDIA_BASE_URL`) are all registered against a domain. The current
   demo tunnel URL **rotates**, so anything registered against it breaks on
   reconnect and reviewers may hit a dead link. Deploy PostQueue on your
   permanent domain (e.g. `https://app.yourdomain.com`) before submitting.
   You can create the apps and test with your own accounts in the meantime,
   but register/submit with the permanent domain.
2. Set `SUPPORT_EMAIL` (a real inbox you read) and `LEGAL_ENTITY_NAME`
   (your legal/business name) in env, and have the privacy/terms text reviewed.
   The pages update automatically from those env vars.
3. Meta: create app → add Facebook Login → settings → test with your own
   Page/IG (Standard Access works for people with a role on the app) → make
   ≥1 successful API call per permission → Business Verification → submit for
   Advanced Access with screencasts.
4. TikTok: create app → Login Kit + Content Posting API (Direct Post) →
   sandbox/unaudited testing with your own private account → verify media
   domain ownership → record demo video → submit for audit.
5. After each console step, set the env vars listed in §4 and restart.
   **Never paste client secrets into chat/docs** — env vars on the host only.

---

## 1. Meta (Facebook Pages + Instagram)

### 1.1 Create the app
1. Go to <https://developers.facebook.com/apps/> → **Create app**.
2. Use case: **Other** → App type: **Business**. Name it e.g. `PostQueue`.
   Add your business portfolio if prompted (needed for Business Verification).
3. In the app dashboard, **Add product → Facebook Login → Set up** (Web).

### 1.2 App settings (Settings → Basic)
- **App icon:** upload `docs/approvals/postqueue-icon-1024.png`
- **Privacy Policy URL:** `https://YOUR-DOMAIN/privacy/`
- **Terms of Service URL:** `https://YOUR-DOMAIN/terms/`
- **User data deletion:** choose *Data deletion instructions URL* →
  `https://YOUR-DOMAIN/data-deletion/`
- **App domains:** `YOUR-DOMAIN` (no scheme, no path)
- **Category:** Business / Productivity
- **Contact email:** your real support email (same as `SUPPORT_EMAIL`)

### 1.3 Facebook Login settings (Facebook Login → Settings)
- **Valid OAuth Redirect URIs** (both, exactly):
  - `https://YOUR-DOMAIN/accounts/oauth/facebook/callback/`
  - `https://YOUR-DOMAIN/accounts/oauth/instagram/callback/`
- Keep *Client OAuth login* and *Web OAuth login* on; *Enforce HTTPS* on.

### 1.4 Get credentials into PostQueue
App Settings → Basic shows **App ID** and **App secret**. One Meta app serves
both Facebook and Instagram in PostQueue, so set the same pair twice:

```bash
FACEBOOK_CLIENT_ID=<App ID>
FACEBOOK_CLIENT_SECRET=<App secret>
FACEBOOK_APPROVAL=awaiting
INSTAGRAM_CLIENT_ID=<App ID>
INSTAGRAM_CLIENT_SECRET=<App secret>
INSTAGRAM_APPROVAL=awaiting
```
Restart the app. The Social accounts page should now show Facebook/Instagram
as `awaiting_approval` with a **Connect via OAuth** button.

### 1.5 Test with your own accounts (Standard Access)
Before review, permissions work for people with a role on the app
(admin/developer/tester) and assets they own. You need:
- A Facebook **Page** you manage.
- An Instagram **Business/Creator** account **linked to that Page**
  (Page Settings → Linked accounts → Instagram).

In PostQueue: **Social accounts → Facebook → Connect via OAuth** → approve →
you land on the **Choose your Facebook Page** screen → select → connected.
Repeat for Instagram → **Choose your Instagram account** → select the
`@username` → connected. Upload a draft, schedule it a minute out, watch the
worker publish, and confirm the post appears on the Page / Instagram.

### 1.6 Business Verification (required for Advanced Access)
Meta Business Settings → Business info / Security Centre → **Business
Verification**. You'll need legal business name, address, phone, website
(your permanent domain), and documents (e.g. business registration / utility
bill / bank statement matching the name+address). Only you can do this.
Start it early — it can take days.

### 1.7 Permissions to request (App Review → Permissions and features)
Request **Advanced Access** for each. Justifications (copy-paste, adjust the
domain):

**pages_show_list**
> PostQueue is a social media scheduling SaaS. After a user logs in with
> Facebook, we call GET /me/accounts to list the Facebook Pages they manage so
> they can choose which Page to connect for scheduled publishing. We only
> connect the Page the user explicitly selects on our selection screen.

**pages_read_engagement**
> We read basic Page information (Page name/ID and engagement metadata) to
> display the connected Page correctly in the user's dashboard, confirm the
> connection is healthy, and verify scheduled posts were published. This is
> also a dependency for instagram_basic Advanced Access.

**pages_read_user_content**
> We read Page content metadata to confirm that posts scheduled through
> PostQueue were successfully published to the user's Page and to show
> publishing status/history in their dashboard. This is also a dependency for
> instagram_basic Advanced Access.

**pages_manage_posts**
> Core feature: users schedule posts in PostQueue and we publish them to the
> Facebook Page they selected, at the time they chose, via the Pages API
> (/{page}/feed, /photos, /videos). We never post anything the user did not
> schedule, and never to personal profiles.

**instagram_basic**
> After Facebook Login we identify the Instagram Business/Creator account
> linked to the user's Page (instagram_business_account) so the user can
> select which Instagram account to connect, and we display its username in
> their dashboard.

**instagram_content_publish**
> Core feature: users schedule photos and Reels in PostQueue and we publish
> them to the Instagram Business/Creator account they selected, at the time
> they chose, using the Instagram content publishing API (media container +
> media_publish). We only publish content the user uploaded and scheduled.

App description (copy-paste):
> PostQueue is a multi-user social media scheduling SaaS. Creators and
> businesses connect their own Facebook Pages and Instagram Business/Creator
> accounts, upload draft videos/images/text, organise them into a publishing
> queue, and PostQueue publishes automatically at configurable intervals via
> official APIs. Each user has a private workspace; tokens are encrypted;
> users can disconnect and delete their data at any time
> (https://YOUR-DOMAIN/data-deletion/).

### 1.8 Before you can submit
- **One successful API call per permission within the last 30 days** — the
  §1.5 self-test covers this if you connect Facebook *and* Instagram and
  publish to both. Check App Review → the permission shows recent calls.
- Business Verification approved (§1.6).
- App switched to **Live** mode (top toggle) once settings are complete.

### 1.9 Reviewer instructions (copy-paste into the submission)
> Test account: sign up at https://YOUR-DOMAIN/register/ (or use the demo
> login we provide in the submission notes). Go to Social accounts → Facebook
> → Connect via OAuth, approve, then choose the Facebook Page on the
> selection screen. Repeat for Instagram and choose the linked Instagram
> account. Then go to Media library, upload an image/video draft, select it,
> schedule it to the connected Page/Instagram, and it will publish at the
> chosen time (schedule ~1 minute ahead to see it quickly). Published posts
> appear in History with links. To disconnect: Social accounts → Disconnect
> (tokens are deleted). Data deletion: https://YOUR-DOMAIN/data-deletion/
>
> Note: publishing requires the reviewer's test Page and a linked Instagram
> Business/Creator account, as Meta requires. Our screencasts show the full
> flow with a real Page and Instagram account.

Provide reviewer test credentials for a PostQueue account in the submission
(create a dedicated user; do not share your personal password). Meta reviewers
use their own Facebook test users for the OAuth side.

### 1.10 Screencast scripts (one per permission, or one video covering all)
Rules that get submissions rejected when broken: start **logged out**, show
the full Facebook Login consent screen including the permission, show the
result on the actual Page/Instagram, use **English on-screen captions** for
each step (don't rely on audio), no jump cuts that hide steps, real assets
(not mock data).

1. **pages_show_list / pages_read_engagement / pages_read_user_content:**
   Logged out → log in to PostQueue → Social accounts → Facebook → Connect →
   Facebook Login consent (pause so permissions are readable) → Page selection
   screen listing your Pages → select one → connected Page shown in dashboard.
2. **pages_manage_posts:** Continue: Media library → upload image → select →
   schedule to the Page ~1 minute ahead → queue shows it → wait → History
   shows published → open facebook.com Page → post is visible.
3. **instagram_basic:** Social accounts → Instagram → Connect → consent →
   selection screen showing Page + linked `@username` → select → connected
   Instagram shown with username.
4. **instagram_content_publish:** Upload a vertical video/image → schedule to
   Instagram → publish → open instagram.com/your profile → Reel/post visible.

### 1.11 After approval
Set `FACEBOOK_APPROVAL=approved` and `INSTAGRAM_APPROVAL=approved`, restart.
Accounts then show `publishing_enabled` and any user (not just app-role
holders) can connect.

---

## 2. TikTok (Login Kit + Content Posting API, Direct Post)

### 2.1 Create the app
1. <https://developers.tiktok.com/> → log in → **Manage apps → Connect an app**
   (create a developer app). App name: `PostQueue`.
2. **App icon:** `docs/approvals/postqueue-icon-1024.png`
3. **Website URL:** `https://YOUR-DOMAIN/`
   **Privacy Policy URL:** `https://YOUR-DOMAIN/privacy/`
   **Terms of Service URL:** `https://YOUR-DOMAIN/terms/`
4. Add products: **Login Kit** and **Content Posting API**.
   In Content Posting API configuration choose **Direct Post** (PostQueue
   publishes directly; it is not an upload-to-inbox-only integration).
5. **Redirect URI** (Login Kit): `https://YOUR-DOMAIN/accounts/oauth/tiktok/callback/`
6. Scopes: `user.info.basic`, `video.publish`, `video.upload`.

Scope justifications (copy-paste):
> user.info.basic — display which TikTok account is connected (open_id,
> username, display name) in the user's PostQueue dashboard.
>
> video.publish — core feature: publish videos the user scheduled in
> PostQueue directly to their TikTok account, with the privacy level,
> comment/duet/stitch settings, and commercial-content disclosure the creator
> explicitly chooses per post on our TikTok settings screen, after express
> Music Usage Confirmation.
>
> video.upload — upload the user's scheduled video file to TikTok as part of
> the same direct-post publishing flow.

App description / intended use (copy-paste — note the genuine-product point):
> PostQueue is a genuine multi-user SaaS product for creators and businesses,
> not an internal tool. Any user can register, connect their own TikTok
> account via Login Kit, upload draft videos, and schedule them in a queue;
> PostQueue publishes each video at the chosen time via the Content Posting
> API. Before publishing, the creator must complete a per-post settings
> screen (privacy choice with nothing preselected, interaction toggles off by
> default, commercial-content disclosure, Music Usage Confirmation), per the
> Content Sharing Guidelines.

### 2.2 Credentials into PostQueue
From the app's Basic information (Client key / Client secret):
```bash
TIKTOK_CLIENT_ID=<Client key>
TIKTOK_CLIENT_SECRET=<Client secret>
TIKTOK_APPROVAL=awaiting
PUBLIC_MEDIA_BASE_URL=https://media.YOUR-DOMAIN
```
`PUBLIC_MEDIA_BASE_URL` is where TikTok pulls the video file from
(`PULL_FROM_URL`). It must be a public HTTPS domain you control.

### 2.3 URL ownership verification (media domain)
TikTok requires verifying ownership of the domain (or URL prefix) that hosts
the videos before `PULL_FROM_URL` works: in the developer console, Content
Posting API / URL properties → add `media.YOUR-DOMAIN` (or your domain) →
complete the DNS TXT or file-upload verification they specify. Do this for
the exact host in `PUBLIC_MEDIA_BASE_URL`.

### 2.4 Test unaudited (before audit)
Unaudited clients: posts are forced **SELF_ONLY**, the TikTok account must be
**private**, and limits are tight (about 5 users per 24h). PostQueue already
forces `SELF_ONLY` while `TIKTOK_APPROVAL` is not `approved`, and refuses
branded content in that state. Test: set your TikTok account to private →
connect it in PostQueue → upload a vertical video → schedule → open the
post's **TikTok settings** in the queue → choose privacy, toggles, disclosure,
tick Music Usage Confirmation → publish → check the private video in TikTok.
If you have never had an approved app, use the **sandbox** environment first
as TikTok directs, then repeat in production unaudited mode.

### 2.5 Demo video script (audit submission)
Show, in one continuous recording with English captions:
1. Logged out → log in to PostQueue → Social accounts → TikTok → Connect →
   TikTok authorization screen (scopes readable) → connected account shown.
2. Media library → upload a vertical video → schedule it to TikTok.
3. Queue → the post shows **"TikTok settings needed"** → open TikTok settings:
   creator name visible, content preview, **privacy dropdown with nothing
   preselected** → choose a privacy level; comment/duet/stitch **unchecked by
   default** → toggle one on; commercial-content disclosure toggles with
   explanation → tick one; the line *"By posting, you agree to TikTok's Music
   Usage Confirmation"* with its checkbox → confirm.
4. Post publishes → History shows it → open TikTok → the video is there with
   the chosen privacy/interaction settings.

### 2.6 Audit form — usage estimates (adjust honestly)
- Expected users in first 6 months: give a realistic number (e.g. 100–1,000).
- Posts per user per day: e.g. 1–3 (queue-based scheduling).
- Explain moderation: users publish only their own uploaded content to their
  own accounts; terms prohibit spam/inauthentic behaviour; accounts can be
  suspended; disclosure + privacy controls are enforced in UI before publish.

### 2.7 After audit approval
Set `TIKTOK_APPROVAL=approved`, restart. Posts then publish with the creator's
chosen privacy level instead of forced `SELF_ONLY`, to public accounts too.

---

## 3. What only you can do (checklist)

- [ ] Permanent domain + deployment; set `SITE_URL`, `PUBLIC_MEDIA_BASE_URL`,
      `SUPPORT_EMAIL`, `LEGAL_ENTITY_NAME`
- [ ] Meta developer account + Business app creation (§1.1–1.3)
- [ ] Meta Business Verification documents (§1.6)
- [ ] Real Facebook Page + linked Instagram Business/Creator account for testing
- [ ] Record Meta screencasts (§1.10) and submit App Review
- [ ] TikTok developer account + app creation (§2.1)
- [ ] TikTok media-domain URL ownership verification (§2.3)
- [ ] Record TikTok demo video (§2.5) and submit Direct Post audit
- [ ] Have privacy/terms reviewed for your jurisdiction/business

Done in code already: legal pages, Page/IG selection, scopes, TikTok
settings UI + publish enforcement, unaudited `SELF_ONLY` forcing, icon,
honest not-configured/awaiting states.

## 4. Env vars summary

```bash
SITE_URL=https://YOUR-DOMAIN
PUBLIC_MEDIA_BASE_URL=https://media.YOUR-DOMAIN
SUPPORT_EMAIL=support@YOUR-DOMAIN
LEGAL_ENTITY_NAME=Your Legal Business Name
FACEBOOK_CLIENT_ID=...        FACEBOOK_CLIENT_SECRET=...        FACEBOOK_APPROVAL=awaiting|approved
INSTAGRAM_CLIENT_ID=...       INSTAGRAM_CLIENT_SECRET=...       INSTAGRAM_APPROVAL=awaiting|approved
TIKTOK_CLIENT_ID=...          TIKTOK_CLIENT_SECRET=...          TIKTOK_APPROVAL=awaiting|approved
```
