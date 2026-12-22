from django.core.management.base import BaseCommand
from core.services import recover_stale_posts


class Command(BaseCommand):
    help = ("Reconcile posts stuck in 'publishing' past their lease. Posts with a "
            "persisted platform publish id resume status polling; others move to "
            "needs_reconciliation (never auto-republished).")

    def handle(self, *args, **opts):
        recovered = recover_stale_posts()
        for post in recovered:
            self.stdout.write(f"post {post.id}: -> {post.state} ({post.account})")
        self.stdout.write(f"recovered={len(recovered)}")
