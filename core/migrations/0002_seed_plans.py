from django.db import migrations

PLANS=[
 dict(name="Free",slug="free",price_cents=0,max_connected_accounts=1,max_scheduled_per_month=10,
      max_storage_bytes=100*1024*1024,bulk_scheduling=False,recurring_queues=False,analytics=False,max_workspaces=1,sort_order=1),
 dict(name="Starter",slug="starter",price_cents=1200,max_connected_accounts=5,max_scheduled_per_month=200,
      max_storage_bytes=5*1024**3,bulk_scheduling=True,recurring_queues=True,analytics=False,max_workspaces=1,sort_order=2),
 dict(name="Professional",slug="professional",price_cents=2900,max_connected_accounts=25,max_scheduled_per_month=2000,
      max_storage_bytes=50*1024**3,bulk_scheduling=True,recurring_queues=True,analytics=True,max_workspaces=5,sort_order=3),
]

def seed(apps,schema_editor):
    Plan=apps.get_model("core","Plan")
    for data in PLANS:
        Plan.objects.update_or_create(slug=data["slug"],defaults=data)

def unseed(apps,schema_editor):
    Plan=apps.get_model("core","Plan")
    Plan.objects.filter(slug__in=[p["slug"] for p in PLANS]).delete()

class Migration(migrations.Migration):
    dependencies=[("core","0001_initial")]
    operations=[migrations.RunPython(seed,unseed)]
