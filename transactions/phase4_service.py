"""Serviços da Fase 4: alertas de orçamento em tempo real e resumo semanal."""

from __future__ import annotations

import calendar
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from django.db.models import Sum
from django.utils import timezone

from .categories import CATEGORY_MAP
from .models import Budget, Transaction


def _fmt_brl(val: Decimal) -> str:
    sign = "-" if val < Decimal("0.00") else ""
    abs_val = abs(val).quantize(Decimal("0.01"))
    whole, frac = f"{abs_val:.2f}".split(".")
    grouped = f"{int(whole):,}".replace(",", ".")
    return f"{sign}R$ {grouped},{frac}"


def evaluate_budget_alert_for_transaction(user, tx: Transaction | None) -> dict[str, Any] | None:
    """Avalia se uma despesa atingiu >= 80% ou >= 100% do orçamento ativo no mês."""
    if tx is None or tx.type != Transaction.TYPE_EXPENSE or tx.date is None:
        return None

    budget = Budget.objects.filter(
        user=user,
        category=tx.category,
        is_active=True,
    ).first()
    if budget is None:
        return None

    limit = Decimal(str(budget.monthly_limit or "0.00")).quantize(Decimal("0.01"))
    if limit <= Decimal("0.00"):
        return None

    spent = (
        Transaction.objects.filter(
            user=user,
            type=Transaction.TYPE_EXPENSE,
            category=tx.category,
            date__year=tx.date.year,
            date__month=tx.date.month,
        ).aggregate(total=Sum("amount"))["total"]
        or Decimal("0.00")
    ).quantize(Decimal("0.01"))

    percentage = round(float((spent / limit) * Decimal("100")), 1)
    if percentage < 80.0:
        return None

    level = "exceeded_100" if percentage >= 100.0 else "warning_80"
    cat_label = CATEGORY_MAP.get(tx.category, ("Outros",))[0]
    remaining = (limit - spent).quantize(Decimal("0.01"))
    pct_display = int(round(percentage))

    if level == "exceeded_100":
        message = (
            f"Limite de {cat_label} atingido/ultrapassado ({pct_display}%): "
            f"{_fmt_brl(spent)} de {_fmt_brl(limit)} no mês."
        )
    else:
        message = (
            f"Atenção: você já consumiu {pct_display}% do orçamento de {cat_label} "
            f"({_fmt_brl(spent)} de {_fmt_brl(limit)})."
        )

    return {
        "category": tx.category,
        "category_label": cat_label,
        "month": f"{tx.date.year:04d}-{tx.date.month:02d}",
        "spent": f"{spent:.2f}",
        "limit": f"{limit:.2f}",
        "remaining": f"{remaining:.2f}",
        "percentage": percentage,
        "level": level,
        "message": message,
    }


def resolve_reference_date(
    *,
    date_param: str = "",
    month_param: str = "",
    today: date | None = None,
) -> date:
    """Resolve a data de referência para janelas semanais (suportando mês histórico)."""
    now = today or timezone.localdate()
    if date_param:
        try:
            parts = [int(p) for p in date_param.split("-")]
            if len(parts) == 3:
                return date(parts[0], parts[1], parts[2])
        except ValueError:
            pass
    if month_param:
        try:
            y_str, m_str = month_param.split("-", 1)
            year, month = int(y_str), int(m_str)
            if year == now.year and month == now.month:
                return now
            last_day = calendar.monthrange(year, month)[1]
            return date(year, month, last_day)
        except ValueError:
            pass
    return now


def get_weekly_summary_for_user(
    user,
    *,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Compara o gasto dos últimos 7 dias com a média das semanas anteriores do período."""
    ref_date = reference_date or timezone.localdate()
    window_start = ref_date - timedelta(days=27)

    txs = list(
        Transaction.objects.filter(
            user=user,
            date__gte=window_start,
            date__lte=ref_date,
        )
        .defer("receipt_thumbnail")
        .only("id", "amount", "type", "category", "date")
    )

    cur_start = ref_date - timedelta(days=6)
    cur_expense = Decimal("0.00")
    cur_income = Decimal("0.00")
    cur_count = 0
    cur_by_cat: dict[str, Decimal] = {}

    # 3 semanas anteriores dentro da janela de 28 dias (w_idx = 1, 2, 3)
    prev_week_totals = [Decimal("0.00"), Decimal("0.00"), Decimal("0.00")]
    prev_by_cat_totals: dict[str, list[Decimal]] = {}
    prev_week_has_activity = [False, False, False]

    for tx in txs:
        amt = Decimal(str(tx.amount or "0.00")).quantize(Decimal("0.01"))
        days_ago = (ref_date - tx.date).days
        if 0 <= days_ago <= 6:
            cur_count += 1
            if tx.type == Transaction.TYPE_INCOME:
                cur_income += amt
            elif tx.type == Transaction.TYPE_EXPENSE:
                cur_expense += amt
                cur_by_cat[tx.category] = cur_by_cat.get(tx.category, Decimal("0.00")) + amt
        elif 7 <= days_ago <= 27:
            w_idx = (days_ago - 7) // 7  # 0, 1, 2
            prev_week_has_activity[w_idx] = True
            if tx.type == Transaction.TYPE_EXPENSE:
                prev_week_totals[w_idx] += amt
                buckets = prev_by_cat_totals.setdefault(
                    tx.category,
                    [Decimal("0.00"), Decimal("0.00"), Decimal("0.00")],
                )
                buckets[w_idx] += amt

    active_prev_indices = [i for i, active in enumerate(prev_week_has_activity) if active]
    max_active_idx = max(active_prev_indices) if active_prev_indices else -1
    # Considera todas as semanas desde a primeira semana com dados até a semana anterior (para não omitir semanas zeradas intermediárias)
    prev_weeks_count = max_active_idx + 1 if max_active_idx >= 0 else 0

    if prev_weeks_count > 0:
        total_prev_expense = sum(prev_week_totals[:prev_weeks_count], Decimal("0.00"))
        prev_avg_expense = (total_prev_expense / Decimal(prev_weeks_count)).quantize(Decimal("0.01"))
    else:
        prev_avg_expense = Decimal("0.00")

    delta_expense = (cur_expense - prev_avg_expense).quantize(Decimal("0.01"))
    delta_percent: float | None = None
    if prev_avg_expense > Decimal("0.00"):
        delta_percent = round(float((delta_expense / prev_avg_expense) * Decimal("100")), 1)
    elif cur_expense > Decimal("0.00") and prev_weeks_count > 0:
        delta_percent = 100.0

    if prev_weeks_count == 0:
        direction = "flat"
    elif delta_expense > Decimal("0.01"):
        direction = "up"
    elif delta_expense < Decimal("-0.01"):
        direction = "down"
    else:
        direction = "flat"

    # Categoria com maior variação absoluta de despesa em relação à média anterior
    all_cats = set(cur_by_cat.keys()) | set(prev_by_cat_totals.keys())
    top_cat: dict[str, Any] | None = None
    best_abs_delta = Decimal("-1.00")

    for cat_slug in sorted(all_cats):
        cat_cur = cur_by_cat.get(cat_slug, Decimal("0.00")).quantize(Decimal("0.01"))
        if prev_weeks_count > 0:
            cat_prev_list = prev_by_cat_totals.get(cat_slug, [Decimal("0.00")] * 3)
            cat_prev_avg = (
                sum(cat_prev_list[:prev_weeks_count], Decimal("0.00")) / Decimal(prev_weeks_count)
            ).quantize(Decimal("0.01"))
        else:
            cat_prev_avg = Decimal("0.00")

        cat_delta = (cat_cur - cat_prev_avg).quantize(Decimal("0.01"))
        abs_delta = abs(cat_delta)
        if abs_delta <= Decimal("0.00"):
            continue
        if abs_delta > best_abs_delta:
            best_abs_delta = abs_delta
            cat_pct: float | None = None
            if cat_prev_avg > Decimal("0.00"):
                cat_pct = round(float((cat_delta / cat_prev_avg) * Decimal("100")), 1)
            elif cat_cur > Decimal("0.00") and prev_weeks_count > 0:
                cat_pct = 100.0
            top_cat = {
                "category": cat_slug,
                "category_label": CATEGORY_MAP.get(cat_slug, ("Outros",))[0],
                "current_expense": f"{cat_cur:.2f}",
                "previous_avg_expense": f"{cat_prev_avg:.2f}",
                "delta_expense": f"{cat_delta:.2f}",
                "delta_percent": cat_pct,
            }

    return {
        "reference_date": ref_date.isoformat(),
        "current_week": {
            "start": cur_start.isoformat(),
            "end": ref_date.isoformat(),
            "expense": f"{cur_expense:.2f}",
            "income": f"{cur_income:.2f}",
            "transaction_count": cur_count,
        },
        "previous_weeks_avg_expense": f"{prev_avg_expense:.2f}",
        "previous_weeks_count": prev_weeks_count,
        "delta_expense": f"{delta_expense:.2f}",
        "delta_percent": delta_percent,
        "direction": direction,
        "top_variation_category": top_cat,
    }
