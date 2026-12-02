from datetime import datetime
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.utils import timezone

from goals.models import Goal
from transactions.models import Transaction


class GetPeriodSummaryTool:
    """Consulta receitas, despesas, saldo, categorias e impostos NFC-e de um mês."""

    @staticmethod
    def execute(user, data=None):
        data = data or {}
        month_param = str(data.get("month") or "").strip()
        target_date = timezone.localdate()
        if month_param:
            try:
                parsed = datetime.strptime(month_param, "%Y-%m")
                target_year, target_month = parsed.year, parsed.month
            except ValueError:
                target_year, target_month = target_date.year, target_date.month
        else:
            target_year, target_month = target_date.year, target_date.month

        qs = Transaction.objects.filter(
            user=user,
            date__year=target_year,
            date__month=target_month,
        )

        agg = qs.aggregate(
            income=Sum(
                "amount",
                filter=Q(type__in=[Transaction.TYPE_INCOME, Transaction.TYPE_ADJUSTMENT_CREDIT]),
            ),
            expense=Sum(
                "amount",
                filter=Q(type__in=[Transaction.TYPE_EXPENSE, Transaction.TYPE_ADJUSTMENT_DEBIT]),
            ),
            agg_tributo_total=Sum("tributo_total"),
            nfce_count=Count(
                "id",
                filter=Q(tributo_total__gt=Decimal("0.00"))
                | (Q(chave_acesso__isnull=False) & ~Q(chave_acesso="")),
            ),
            total_count=Count("id"),
        )

        income = agg["income"] or Decimal("0.00")
        expense = agg["expense"] or Decimal("0.00")
        balance = income - expense
        tributo_total = agg["agg_tributo_total"] or Decimal("0.00")

        by_cat_qs = (
            qs.filter(type=Transaction.TYPE_EXPENSE)
            .values("category")
            .annotate(total=Sum("amount"))
            .order_by("-total")
        )
        by_category = [
            {"category": row["category"] or "outros", "total": f"{(row['total'] or Decimal('0.00')):.2f}"}
            for row in by_cat_qs
        ]

        active_goals = Goal.objects.filter(user=user, status="active").count()

        return {
            "period": f"{target_year:04d}-{target_month:02d}",
            "income": f"{income:.2f}",
            "expense": f"{expense:.2f}",
            "balance": f"{balance:.2f}",
            "nfce_taxes": f"{tributo_total:.2f}",
            "nfce_count": agg["nfce_count"] or 0,
            "transactions_count": agg["total_count"] or 0,
            "by_category": by_category,
            "active_goals_count": active_goals,
        }
