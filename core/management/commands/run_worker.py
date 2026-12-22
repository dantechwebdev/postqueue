import time
from django.core.management.base import BaseCommand
from core.models import WorkerHeartbeat
from core.services import process_due, queue_stats

class Command(BaseCommand):
    help="Background publishing worker. Polls due scheduled posts and publishes via platform adapters. No browser/login required."
    def add_arguments(self,parser):
        parser.add_argument("--once",action="store_true",help="Process due posts once and exit (cron/tests).")
        parser.add_argument("--limit",type=int,default=50)
        parser.add_argument("--poll-seconds",type=int,default=30)
    def handle(self,*args,**opts):
        while True:
            results=process_due(limit=opts["limit"])
            WorkerHeartbeat.beat("publisher",queue=queue_stats())
            published=sum(1 for p in results if p.state=="published")
            failed=sum(1 for p in results if p.state=="failed")
            retrying=sum(1 for p in results if p.state=="scheduled")
            processing=sum(1 for p in results if p.state=="processing")
            recon=sum(1 for p in results if p.state=="needs_reconciliation")
            self.stdout.write(f"processed={len(results)} published={published} failed={failed} retrying={retrying} processing={processing} needs_reconciliation={recon} queue={queue_stats()}")
            if opts["once"]:
                break
            time.sleep(max(opts["poll_seconds"],1))
