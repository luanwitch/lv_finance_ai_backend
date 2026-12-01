from decimal import Decimal

from django.db import migrations
from django.db.models import F

from transactions.models import compute_tributo_total


def fix_inflated_tributo_totals(apps, schema_editor):
    Transaction = apps.get_model("transactions", "Transaction")
    inflated = Transaction.objects.filter(
        amount__gt=Decimal("0.00"),
        tributo_total__gt=F("amount"),
    )
    for tx in inflated.iterator():
        cap = tx.valor_total if tx.valor_total and tx.valor_total > Decimal("0.00") else tx.amount
        repaired = compute_tributo_total(
            tx.tributo_federal,
            tx.tributo_estadual,
            tx.tributo_municipal,
            tx.tributo_total,
            max_amount=cap,
        )
        if repaired != tx.tributo_total:
            tx.tributo_total = repaired
            tx.save(update_fields=["tributo_total"])


class Migration(migrations.Migration):

    dependencies = [
        ("transactions", "0007_transaction_composite_indexes"),
    ]

    operations = [
        migrations.RunPython(
            fix_inflated_tributo_totals,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
