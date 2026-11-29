"""Seed the plan catalog so pricing resolves in every environment.

Two tiers that between them show both pricing models: Starter is metered
(a base plus a per-seat charge over an allotment), Pro is flat. The default
subscription plan code is "pro", so a self-serve signup lands on the flat tier.
"""
from django.db import migrations

PLANS = [
    {
        "code": "starter",
        "name": "Starter",
        "base_price_cents": 2900,
        "per_seat_cents": 300,
        "included_seats": 3,
    },
    {
        "code": "pro",
        "name": "Pro",
        "base_price_cents": 4900,
        "per_seat_cents": 0,
        "included_seats": 0,
    },
]


def seed(apps, schema_editor):
    Plan = apps.get_model("shifts", "Plan")
    for plan in PLANS:
        Plan.objects.update_or_create(code=plan["code"], defaults=plan)


def unseed(apps, schema_editor):
    Plan = apps.get_model("shifts", "Plan")
    Plan.objects.filter(code__in=[p["code"] for p in PLANS]).delete()


class Migration(migrations.Migration):
    dependencies = [("shifts", "0012_plan_subscription_card_brand_subscription_card_last4_and_more")]
    operations = [migrations.RunPython(seed, unseed)]
