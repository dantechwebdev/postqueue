from django.core.management.base import BaseCommand
from django.utils import timezone
from core.models import OAuthState, PendingMetaConnection


class Command(BaseCommand):
    help = "Delete expired OAuth states and pending Meta connections."

    def handle(self, *args, **opts):
        states = OAuthState.cleanup_expired()
        pending, _ = PendingMetaConnection.objects.filter(
            expires_at__lte=timezone.now()).delete()
        self.stdout.write(f"deleted oauth_states={states} pending_meta={pending}")
