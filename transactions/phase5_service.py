"""Serviços da Fase 5: regras inteligentes de categorização (`CategoryRule`) e projeção de fluxo de caixa."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import re
import unicodedata
from typing import Any

from django.db.models import F, Sum
from django.utils import timezone

from .categories import CATEGORY_SLUGS
from .models import Account, CategoryRule, RecurringTransaction, Transaction
from .phase3_service import compute_recurring_occurrences_in_month


_MATCH_SPECIFICITY = {
    CategoryRule.MATCH_EXACT: 3,
    CategoryRule.MATCH_STARTS_WITH: 2,
    CategoryRule.MATCH_CONTAINS: 1,
}

_GENERIC_PATTERN_WORDS = {
    "pix",
    "ted",
    "doc",
    "nfc",
    "nfce",
    "comprovante",
    "enviado",
    "recebido",
    "transferencia",
    "pagamento",
    "compra",
    "lancamento",
    "extrato",
    "recorrencia",
    "outros",
    "cartao",
    "credito",
    "debito",
    "dinheiro",
    "boleto",
}


def normalize_rule_text(value: str | None) -> str:
    """Normaliza texto removendo acentos, espaços extras e pontuação isolada."""
    raw = unicodedata.normalize("NFKD", (value or "").strip())
    ascii_folded = "".join(ch for ch in raw if not unicodedata.combining(ch))
    cleaned = re.sub(r"\s+", " ", ascii_folded.lower()).strip()
    return cleaned[:120]


def extract_merchant_pattern(tx: Transaction | None = None, *, fallback_text: str = "") -> str:
    """Extrai um padrão identificável (estabelecimento/título) para aprendizado de regra."""
    candidates: list[str] = []
    if tx is not None:
        if (tx.emitente_nome or "").strip():
            candidates.append(tx.emitente_nome.strip())
        if (tx.title or "").strip():
            candidates.append(tx.title.strip())
        if (tx.description or "").strip():
            candidates.append(tx.description.strip())
    if fallback_text.strip():
        candidates.append(fallback_text.strip())

    for candidate in candidates:
        cleaned = re.sub(
            r"^(?:NFC-e|Comprovante|Extrato banc[aá]rio|Recorr[eê]ncia)\s*[·:-]?\s*",
            "",
            candidate,
            flags=re.IGNORECASE,
        ).strip()
        # Remove sufixos como "(Pix)", "(Cartão de Crédito)", "(1/3)"
        cleaned = re.sub(r"\s*\([^)]{1,40}\)\s*$", "", cleaned).strip()
        cleaned = re.sub(r"\s+\d{1,2}/\d{1,2}\s*$", "", cleaned).strip()
        norm = normalize_rule_text(cleaned)
        if len(norm) < 3:
            continue
        if norm.isdigit():
            continue
        tokens = [t for t in re.split(r"[^a-z0-9]+", norm) if t]
        meaningful = [t for t in tokens if len(t) >= 2 and t not in _GENERIC_PATTERN_WORDS and not t.isdigit()]
        if not meaningful:
            continue
        return " ".join(cleaned.split())[:80]

    return ""


def match_category_rule(
    user,
    *texts: str | None,
    tx_type: str | None = None,
    increment_hit: bool = False,
) -> CategoryRule | None:
    """Retorna a regra ativa de maior prioridade/especificidade que casa com os textos."""
    if not user or not getattr(user, "is_authenticated", False):
        return None

    normalized_candidates = [normalize_rule_text(t) for t in texts if (t or "").strip()]
    normalized_candidates = [c for c in normalized_candidates if c]
    if not normalized_candidates:
        return None

    rules = list(
        CategoryRule.objects.filter(user=user, is_active=True).select_related("account")
    )
    if not rules:
        return None

    rules.sort(
        key=lambda r: (
            -int(r.priority or 0),
            -_MATCH_SPECIFICITY.get(r.match_type, 1),
            -len(r.normalized_pattern or ""),
            -int(r.hit_count or 0),
            r.id,
        )
    )

    for rule in rules:
        pat = (rule.normalized_pattern or "").strip()
        if len(pat) < 2:
            continue
        if tx_type == Transaction.TYPE_EXPENSE and rule.category == "salario":
            continue

        matched = False
        for cand in normalized_candidates:
            if rule.match_type == CategoryRule.MATCH_EXACT:
                if cand == pat:
                    matched = True
                    break
            elif rule.match_type == CategoryRule.MATCH_STARTS_WITH:
                if cand.startswith(pat):
                    matched = True
                    break
            else:
                if pat in cand:
                    matched = True
                    break

        if matched:
            if increment_hit:
                CategoryRule.objects.filter(pk=rule.pk).update(hit_count=F("hit_count") + 1)
                rule.hit_count = (rule.hit_count or 0) + 1
            return rule

    return None


def serialize_rule_summary(rule: CategoryRule | None) -> dict[str, Any] | None:
    if rule is None:
        return None
    return {
        "id": rule.id,
        "pattern": rule.pattern,
        "match_type": rule.match_type,
        "category": rule.category,
        "account": rule.account_id,
        "account_name": rule.account.name if rule.account else None,
        "hit_count": rule.hit_count,
    }


def apply_category_rule_to_fields(
    user,
    *,
    texts: list[str | None],
    tx_type: str | None = None,
    current_category: str = "outros",
    current_account_id: int | None = None,
    increment_hit: bool = False,
) -> tuple[str, int | None, CategoryRule | None]:
    """Aplica regra ativa do usuário antes do palpite da IA."""
    rule = match_category_rule(user, *texts, tx_type=tx_type, increment_hit=increment_hit)
    if rule is None:
        return current_category, current_account_id, None

    resolved_cat = rule.category if rule.category in CATEGORY_SLUGS else current_category
    resolved_acc_id = current_account_id if current_account_id is not None else rule.account_id
    return resolved_cat, resolved_acc_id, rule


def learn_category_rule_from_transaction(
    user,
    tx: Transaction,
    *,
    category_changed: bool,
    account_changed: bool,
) -> dict[str, Any] | None:
    """Aprende ou atualiza uma CategoryRule quando o usuário recategoriza ou altera a conta."""
    if not category_changed and not account_changed:
        return None
    if tx.category not in CATEGORY_SLUGS:
        return None
    if tx.type == Transaction.TYPE_EXPENSE and tx.category == "salario":
        return None

    pattern = extract_merchant_pattern(tx)
    norm_pat = normalize_rule_text(pattern)
    if len(norm_pat) < 3:
        return None

    existing = CategoryRule.objects.filter(
        user=user,
        normalized_pattern=norm_pat,
        match_type=CategoryRule.MATCH_CONTAINS,
    ).first()

    if existing is not None:
        update_fields: list[str] = []
        if category_changed and existing.category != tx.category:
            existing.category = tx.category
            update_fields.append("category")
        if account_changed and tx.account_id != existing.account_id:
            existing.account = tx.account
            update_fields.append("account")
        if not existing.is_active:
            existing.is_active = True
            update_fields.append("is_active")
        if update_fields:
            existing.save(update_fields=[*update_fields, "updated_at"])
        return {
            "id": existing.id,
            "pattern": existing.pattern,
            "match_type": existing.match_type,
            "category": existing.category,
            "account": existing.account_id,
            "account_name": existing.account.name if existing.account else None,
            "created": False,
        }

    rule = CategoryRule.objects.create(
        user=user,
        pattern=pattern[:120],
        normalized_pattern=norm_pat[:120],
        match_type=CategoryRule.MATCH_CONTAINS,
        category=tx.category,
        account=tx.account,
        priority=15,
        hit_count=1,
        is_active=True,
    )
    return {
        "id": rule.id,
        "pattern": rule.pattern,
        "match_type": rule.match_type,
        "category": rule.category,
        "account": rule.account_id,
        "account_name": rule.account.name if rule.account else None,
        "created": True,
    }


def _iter_months_between(start_d: date, end_d: date) -> list[tuple[int, int]]:
    months: list[tuple[int, int]] = []
    y, m = start_d.year, start_d.month
    while (y, m) <= (end_d.year, end_d.month):
        months.append((y, m))
        if m == 12:
            y += 1
            m = 1
        else:
            m += 1
    return months


def get_cashflow_projection_for_user(
    user,
    *,
    days: int = 30,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Projeta saldo diário consolidado nos próximos `days` (30/60/90) dias."""
    horizon = days if days in (30, 60, 90) else 30
    ref_date = reference_date or timezone.localdate()
    end_date = ref_date + timedelta(days=horizon)

    initial_sum = (
        Account.objects.filter(user=user).aggregate(total=Sum("initial_balance"))["total"]
        or Decimal("0.00")
    )

    past_income = (
        Transaction.objects.filter(
            user=user,
            date__lte=ref_date,
            type__in=[Transaction.TYPE_INCOME, Transaction.TYPE_ADJUSTMENT_CREDIT],
        ).aggregate(total=Sum("amount"))["total"]
        or Decimal("0.00")
    )
    past_expense = (
        Transaction.objects.filter(
            user=user,
            date__lte=ref_date,
            type__in=[Transaction.TYPE_EXPENSE, Transaction.TYPE_ADJUSTMENT_DEBIT],
        ).aggregate(total=Sum("amount"))["total"]
        or Decimal("0.00")
    )
    starting_balance = (
        Decimal(str(initial_sum)) + Decimal(str(past_income)) - Decimal(str(past_expense))
    ).quantize(Decimal("0.01"))

    future_txs = list(
        Transaction.objects.filter(
            user=user,
            date__gt=ref_date,
            date__lte=end_date,
        )
        .defer("receipt_thumbnail")
        .only(
            "id",
            "title",
            "amount",
            "type",
            "category",
            "date",
            "installment_count",
            "installment_number",
            "recurring_rule_id",
        )
    )

    day_inflows: dict[date, Decimal] = {}
    day_outflows: dict[date, Decimal] = {}
    day_events: dict[date, list[dict[str, Any]]] = {}

    materialized_by_rule_date: set[tuple[int, date]] = set()
    semantic_future_keys: set[tuple[date, Decimal, str, str]] = set()

    for tx in future_txs:
        amt = Decimal(str(tx.amount or "0.00")).quantize(Decimal("0.01"))
        is_in = tx.type in {Transaction.TYPE_INCOME, Transaction.TYPE_ADJUSTMENT_CREDIT}
        if is_in:
            day_inflows[tx.date] = day_inflows.get(tx.date, Decimal("0.00")) + amt
        else:
            day_outflows[tx.date] = day_outflows.get(tx.date, Decimal("0.00")) + amt

        source = (
            "recurring"
            if tx.recurring_rule_id
            else ("installment" if (tx.installment_count or 0) > 1 else "scheduled")
        )
        day_events.setdefault(tx.date, []).append(
            {
                "title": tx.title,
                "amount": f"{amt:.2f}",
                "type": "income" if is_in else "expense",
                "category": tx.category,
                "source": source,
                "installment_number": tx.installment_number,
                "installment_count": tx.installment_count,
            }
        )
        if tx.recurring_rule_id:
            materialized_by_rule_date.add((tx.recurring_rule_id, tx.date))
        semantic_future_keys.add((tx.date, amt, tx.type, (tx.title or "").strip().lower()))

    active_rules = list(RecurringTransaction.objects.filter(user=user, is_active=True))
    months_span = _iter_months_between(ref_date + timedelta(days=1), end_date)
    for rule in active_rules:
        rule_amt = Decimal(str(rule.amount or "0.00")).quantize(Decimal("0.01"))
        for y, m in months_span:
            for occ_date in compute_recurring_occurrences_in_month(rule, y, m):
                if occ_date <= ref_date or occ_date > end_date:
                    continue
                if (rule.id, occ_date) in materialized_by_rule_date:
                    continue
                if (occ_date, rule_amt, rule.type, (rule.title or "").strip().lower()) in semantic_future_keys:
                    continue

                if rule.type == RecurringTransaction.TYPE_INCOME:
                    day_inflows[occ_date] = day_inflows.get(occ_date, Decimal("0.00")) + rule_amt
                else:
                    day_outflows[occ_date] = day_outflows.get(occ_date, Decimal("0.00")) + rule_amt

                day_events.setdefault(occ_date, []).append(
                    {
                        "title": rule.title,
                        "amount": f"{rule_amt:.2f}",
                        "type": rule.type,
                        "category": rule.category,
                        "source": "recurring",
                        "installment_number": None,
                        "installment_count": None,
                    }
                )
                semantic_future_keys.add((occ_date, rule_amt, rule.type, (rule.title or "").strip().lower()))

    running = starting_balance
    lowest_balance = running
    lowest_balance_date = ref_date
    first_negative_date: date | None = ref_date if running < Decimal("0.00") else None
    total_inflows = Decimal("0.00")
    total_outflows = Decimal("0.00")

    series: list[dict[str, Any]] = [
        {
            "date": ref_date.isoformat(),
            "projected_balance": f"{running:.2f}",
            "inflows": "0.00",
            "outflows": "0.00",
            "events": [],
        }
    ]

    for offset in range(1, horizon + 1):
        d = ref_date + timedelta(days=offset)
        inflow = day_inflows.get(d, Decimal("0.00")).quantize(Decimal("0.01"))
        outflow = day_outflows.get(d, Decimal("0.00")).quantize(Decimal("0.01"))
        total_inflows += inflow
        total_outflows += outflow
        running = (running + inflow - outflow).quantize(Decimal("0.01"))

        if running < lowest_balance:
            lowest_balance = running
            lowest_balance_date = d
        if first_negative_date is None and running < Decimal("0.00"):
            first_negative_date = d

        series.append(
            {
                "date": d.isoformat(),
                "projected_balance": f"{running:.2f}",
                "inflows": f"{inflow:.2f}",
                "outflows": f"{outflow:.2f}",
                "events": day_events.get(d, []),
            }
        )

    return {
        "days": horizon,
        "reference_date": ref_date.isoformat(),
        "end_date": end_date.isoformat(),
        "starting_balance": f"{starting_balance:.2f}",
        "ending_balance": f"{running:.2f}",
        "lowest_balance": f"{lowest_balance:.2f}",
        "lowest_balance_date": lowest_balance_date.isoformat(),
        "negative_risk": lowest_balance < Decimal("0.00"),
        "first_negative_date": first_negative_date.isoformat() if first_negative_date else None,
        "total_projected_inflows": f"{total_inflows.quantize(Decimal('0.01')):.2f}",
        "total_projected_outflows": f"{total_outflows.quantize(Decimal('0.01')):.2f}",
        "series": series,
    }
