from datetime import timedelta
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from django.utils import timezone
from core.crypto import encrypt_token
from core.models import Plan, Draft, SocialAccount, ScheduledPost
from core.services import ensure_plans, ensure_workspace

# 1x1 transparent PNG
PNG=bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000a49444154789c6360000000020001e221bc330000000049454e44ae426082")

class Command(BaseCommand):
    help="Seed a demo user (demo@example.com / DemoPass123!), mock accounts and sample drafts. Dev only."
    def handle(self,*args,**opts):
        ensure_plans()
        User=get_user_model()
        user,created=User.objects.get_or_create(username="demo",defaults={"email":"demo@example.com"})
        user.email="demo@example.com"; user.is_active=True; user.set_password("DemoPass123!"); user.save()
        ws=ensure_workspace(user)
        user.profile.email_verified=True; user.profile.timezone="Africa/Lagos"; user.profile.save()
        ws.subscription.plan=Plan.objects.get(slug="professional"); ws.subscription.save()
        accounts=[]
        for handle in ["demo","demo-clips"]:
            acc,_=SocialAccount.objects.update_or_create(workspace=ws,platform="mock",
                external_id=f"mock-{handle}",defaults={"handle":handle,"display_name":f"Mock @{handle}",
                "status":"publishing_enabled","encrypted_access_token":encrypt_token("mock-token")})
            accounts.append(acc)
        if not ws.drafts.exists():
            for i in range(1,6):
                Draft.objects.create(workspace=ws,kind="text",title=f"Sample post {i}",
                    caption=f"Sample scheduled post #{i} from the demo queue.",hashtags="#demo #socialmedia")
            img=Draft(workspace=ws,kind="image",title="Sample image",caption="A sample image draft.",
                      hashtags="#demo",original_name="sample.png",mime_type="image/png",size_bytes=len(PNG),
                      width=1080,height=1920)
            img.file.save("sample.png",ContentFile(PNG),save=True)
            due=Draft.objects.create(workspace=ws,kind="text",title="Due now (worker smoke test)",
                caption="This post is due immediately; run the worker to publish it via Mock.",hashtags="#demo")
            ScheduledPost.objects.create(workspace=ws,draft=due,account=accounts[0],
                scheduled_at=timezone.now()-timedelta(minutes=1),state="scheduled",position=1,
                idempotency_key="demo-due-now")
        self.stdout.write(self.style.SUCCESS(
            "Demo seeded. Login: demo@example.com / DemoPass123! (username: demo). "
            f"Mock publishing enabled: {settings.MOCK_PUBLISHING}. "
            "Run: python manage.py run_worker --once"))
