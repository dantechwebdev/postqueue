import json
from django.core.management.base import BaseCommand
from core.services import ops_stats


class Command(BaseCommand):
    help = ("Print operational health as JSON: queue depth, stale publishing, "
            "needs-reconciliation count, 24h attempt/failure/unknown counts, "
            "reauthorization + expiring tokens, storage, unprocessed billing "
            "events, worker heartbeats. Exit code 2 when attention is needed "
            "(stale/needs-reconciliation/unprocessed billing events).")

    def handle(self, *args, **opts):
        stats = ops_stats()
        self.stdout.write(json.dumps(stats, indent=2, sort_keys=True))
        attention = (stats["stale_publishing"] + stats["needs_reconciliation"]
                     + stats["billing_events_unprocessed"])
        if attention:
            raise SystemExit(2)
