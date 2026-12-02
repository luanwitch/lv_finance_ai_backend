from django.utils import timezone

from categories.models import Category
from transactions.categories import CATEGORY_MAP, CATEGORY_SLUGS
from transactions.models import Transaction
from transactions.nfce_service import parse_nfce_datetime


class CreateTransactionTool:

    @staticmethod
    def execute(user, data):

        category = None
        category_id = data.get("category_id")
        category_name = str(data.get("category", "") or "").strip()

        if category_id:
            category = Category.objects.filter(
                id=category_id, user=user
            ).first()
        elif category_name:
            slug = category_name.lower()
            mapped_name = CATEGORY_MAP[slug][0] if slug in CATEGORY_MAP else category_name
            category = Category.objects.filter(
                name__iexact=mapped_name, user=user
            ).first()

        raw_slug = category_name.lower()
        cat_slug = raw_slug if raw_slug in CATEGORY_SLUGS else "outros"
        _, parsed_date = parse_nfce_datetime(data.get("date"))
        tx_date = parsed_date or timezone.localdate().isoformat()
        title = (data.get("title") or data.get("description") or "").strip()[:150]

        transaction = Transaction.objects.create(
            user=user,
            title=title,
            amount=data.get("amount", 0),
            category=cat_slug,
            category_fk=category,
            type=data.get("type", "expense"),
            date=tx_date,
            description=(data.get("description") or title).strip(),
            forma_pagamento=str(data.get("payment_method") or data.get("forma_pagamento") or "").strip()[:80],
        )

        return {
            "message": "Transação criada com sucesso",
            "transaction_id": transaction.id,
        }
