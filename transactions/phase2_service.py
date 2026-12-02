"""Serviços da Fase 2: detecção de banco/conta, ciclos de fatura e parcelamento (1/N)."""

from __future__ import annotations

import calendar
from datetime import date, timedelta
from decimal import Decimal, ROUND_DOWN
import re
import unicodedata
import uuid
from typing import Any

from django.db import IntegrityError

from .models import Account, Transaction


def _fold_text(value: str | None) -> str:
    raw = unicodedata.normalize("NFKD", (value or "").strip())
    ascii_folded = "".join(ch for ch in raw if not unicodedata.combining(ch))
    return " ".join(ascii_folded.lower().split())


BANK_HINT_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("nubank", ("nubank", "nu pagamentos", "roxinho", "nuconta")),
    ("itau", ("itau", "personnalite", "uniclass", "credicard", "banco iti")),
    ("inter", ("banco inter", "pix inter", "cartao inter", "inter & co", "intermedium")),
    ("bradesco", ("bradesco", "banco next")),
    ("santander", ("santander", "way santander")),
    ("bb", ("banco do brasil", "ourocard")),
    ("caixa", ("caixa economica", "caixa tem")),
    ("c6", ("c6 bank", "c6bank", "banco c6")),
    ("mercado_pago", ("mercado pago", "mercadopago")),
    ("picpay", ("picpay",)),
    ("btg", ("btg pactual", "btg banking")),
    ("xp", ("xp investimentos", "cartao xp")),
    ("sicredi", ("sicredi",)),
    ("sicoob", ("sicoob",)),
    ("pagbank", ("pagbank", "pagseguro")),
    ("neon", ("banco neon", "cartao neon")),
    ("banrisul", ("banrisul",)),
    ("stone", ("stone pagamentos",)),
    ("original", ("banco original",)),
    ("safra", ("banco safra",)),
)

BANK_DISPLAY_LABELS: dict[str, str] = {
    "nubank": "Nubank",
    "itau": "Itaú",
    "inter": "Inter",
    "bradesco": "Bradesco",
    "santander": "Santander",
    "bb": "Banco do Brasil",
    "caixa": "Caixa",
    "c6": "C6 Bank",
    "mercado_pago": "Mercado Pago",
    "picpay": "PicPay",
    "btg": "BTG Pactual",
    "xp": "XP",
    "sicredi": "Sicredi",
    "sicoob": "Sicoob",
    "pagbank": "PagBank",
    "neon": "Neon",
    "banrisul": "Banrisul",
    "stone": "Stone",
    "original": "Banco Original",
    "safra": "Safra",
}


def detect_bank_hint(*texts: str | None) -> str:
    """Identifica o identificador normalizado do banco/carteira em textos ou nome da conta."""
    combined = " ".join(_fold_text(t) for t in texts if t)
    if not combined:
        return ""
    for slug, tokens in BANK_HINT_KEYWORDS:
        for token in tokens:
            if re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", combined):
                return slug
    # Fallback direto pelo slug em nomes de conta curtos (ex.: "Itau" ou "Inter")
    for slug in BANK_DISPLAY_LABELS:
        if slug in {"bb", "xp", "c6"}:
            if re.search(rf"(?<![a-z0-9]){re.escape(slug)}(?![a-z0-9])", combined):
                return slug
        elif re.search(rf"(?<![a-z0-9]){re.escape(slug.replace('_', ' '))}(?![a-z0-9])", combined):
            return slug
    return ""


def _parse_simple_br_decimal(raw: str | None) -> Decimal | None:
    if not raw:
        return None
    cleaned = re.sub(r"[^\d.,]", "", str(raw).strip())
    if not cleaned:
        return None
    if "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif cleaned.count(".") > 1:
        cleaned = cleaned.replace(".", "")
    try:
        val = Decimal(cleaned).quantize(Decimal("0.01"))
        return val if val > Decimal("0.00") else None
    except Exception:
        return None


def detect_installment_info(
    raw_count: Any = None,
    raw_number: Any = None,
    *texts: str | None,
) -> tuple[int | None, int | None, Decimal | None]:
    """Detecta (installment_count, installment_number, installment_amount) a partir de IA ou texto."""
    count: int | None = None
    number: int | None = None
    per_amount: Decimal | None = None

    try:
        if raw_count not in (None, "", 0, "0"):
            parsed_c = int(raw_count)
            if 2 <= parsed_c <= 48:
                count = parsed_c
    except (TypeError, ValueError):
        pass

    try:
        if raw_number not in (None, "", 0, "0"):
            parsed_n = int(raw_number)
            if 1 <= parsed_n <= 48:
                number = parsed_n
    except (TypeError, ValueError):
        pass

    combined = " ".join(str(t) for t in texts if t).strip()
    if combined:
        # 1. "Parcela 2/5" ou "Parcela 2 de 5"
        m_parc = re.search(
            r"\bparcelas?\s*(\d{1,2})\s*(?:de|/)\s*(\d{1,2})\b",
            combined,
            re.IGNORECASE,
        )
        if m_parc:
            n_val, c_val = int(m_parc.group(1)), int(m_parc.group(2))
            if 2 <= c_val <= 48 and 1 <= n_val <= c_val:
                count = count or c_val
                number = number or n_val

        # 2. "3x de R$ 139,90" ou "10x sem juros" ou "3x"
        if count is None:
            m_nx = re.search(
                r"\b(\d{1,2})\s*x\b(?:\s*(?:de)?\s*R?\$?\s*([\d.,]+))?",
                combined,
                re.IGNORECASE,
            )
            if m_nx:
                c_val = int(m_nx.group(1))
                if 2 <= c_val <= 48:
                    count = c_val
                    per_amount = _parse_simple_br_decimal(m_nx.group(2))

        # 3. "parcelado em 6 parcelas" / "em 4 vezes"
        if count is None:
            m_vezes = re.search(
                r"\b(?:parcelad[oa]\s+em|em)\s+(\d{1,2})\s*(?:parcelas?|vezes)\b",
                combined,
                re.IGNORECASE,
            )
            if m_vezes:
                c_val = int(m_vezes.group(1))
                if 2 <= c_val <= 48:
                    count = c_val

        # 4. Captura valor por parcela caso count já tenha vindo da IA
        if per_amount is None and count:
            m_val = re.search(
                rf"\b{count}\s*x\s*(?:de\s*)?R?\$?\s*([\d.,]+)",
                combined,
                re.IGNORECASE,
            )
            if m_val:
                per_amount = _parse_simple_br_decimal(m_val.group(1))

    if count is not None:
        if number is None or number < 1 or number > count:
            number = 1
    else:
        number = None

    return count, number, per_amount


def match_user_account_for_receipt(
    user,
    extracted: dict[str, Any],
) -> tuple[Account | None, str]:
    """Encontra automaticamente a conta/cartão mais compatível com o comprovante extraído."""
    if user is None or not getattr(user, "is_authenticated", False):
        return None, ""

    accounts = list(Account.objects.filter(user=user))
    if not accounts:
        return None, ""

    bank_hint = _fold_text(extracted.get("bank_hint") or "") or detect_bank_hint(
        extracted.get("emitente_nome"),
        extracted.get("forma_pagamento"),
        extracted.get("confidence_reason"),
    )
    forma = _fold_text(extracted.get("forma_pagamento") or "")
    has_installments = (extracted.get("installment_count") or 0) > 1
    is_credit = any(tok in forma for tok in ("credito", "parcel", "cartao")) or has_installments
    is_cash = any(tok in forma for tok in ("dinheiro", "especie"))
    is_bank_transfer = any(tok in forma for tok in ("pix", "debito", "transfer", "ted", "doc"))

    best_acc: Account | None = None
    best_score = 0
    best_reason = ""

    for acc in accounts:
        score = 0
        reasons: list[str] = []
        acc_inst = _fold_text(acc.institution) or detect_bank_hint(acc.name)
        acc_name = _fold_text(acc.name)

        if bank_hint and (acc_inst == bank_hint or bank_hint in acc_name):
            score += 100
            label = BANK_DISPLAY_LABELS.get(bank_hint, bank_hint.title())
            reasons.append(f"Banco detectado: {label}")

        if is_credit and acc.type == Account.TYPE_CREDIT_CARD:
            score += 25
            if not reasons:
                reasons.append("Compra no crédito")
        elif is_cash and acc.type == Account.TYPE_WALLET:
            score += 30
            if not reasons:
                reasons.append("Pagamento em dinheiro")
        elif is_bank_transfer and acc.type in {Account.TYPE_CHECKING, Account.TYPE_SAVINGS}:
            score += 15
            if acc.type == Account.TYPE_CHECKING:
                score += 5

        if acc.is_default:
            score += 2

        if score > best_score:
            best_score = score
            best_acc = acc
            best_reason = " · ".join(reasons)

    # Sem detecção explícita de banco, só vincula se for único cartão de crédito (em compra no crédito)
    # ou carteira única (em pagamento em dinheiro).
    if best_acc is not None and best_score >= 100:
        return best_acc, best_reason
    if is_cash:
        wallets = [a for a in accounts if a.type == Account.TYPE_WALLET]
        if len(wallets) == 1:
            return wallets[0], "Pagamento em dinheiro"
    if is_credit:
        cards = [a for a in accounts if a.type == Account.TYPE_CREDIT_CARD]
        if len(cards) == 1:
            return cards[0], "Cartão de crédito único"
    return None, ""


def get_credit_card_invoice_range(
    year: int,
    month: int,
    closing_day: int | None,
) -> tuple[date, date]:
    """Retorna (start_date, end_date) inclusivo do ciclo da fatura de `year-month`."""
    last_day = calendar.monthrange(year, month)[1]
    if not closing_day or closing_day < 1 or closing_day > 31:
        return date(year, month, 1), date(year, month, last_day)

    if month == 1:
        prev_year, prev_month = year - 1, 12
    else:
        prev_year, prev_month = year, month - 1
    prev_last = calendar.monthrange(prev_year, prev_month)[1]
    prev_close = date(prev_year, prev_month, min(closing_day, prev_last))
    curr_close = date(year, month, min(closing_day, last_day))
    start_date = prev_close + timedelta(days=1)
    if start_date > curr_close:
        return date(year, month, 1), date(year, month, last_day)
    return start_date, curr_close


def add_months_clamped(base_date: date, months_ahead: int) -> date:
    """Soma `months_ahead` meses mantendo o dia (limitado ao último dia do mês destino)."""
    zero_month = (base_date.month - 1) + months_ahead
    target_year = base_date.year + (zero_month // 12)
    target_month = (zero_month % 12) + 1
    max_day = calendar.monthrange(target_year, target_month)[1]
    return date(target_year, target_month, min(base_date.day, max_day))


def split_total_across_installments(total: Decimal, count: int) -> list[Decimal]:
    """Divide `total` exatamente em `count` parcelas de 2 casas decimais sem perda de centavos."""
    total_q = Decimal(str(total)).quantize(Decimal("0.01"))
    if count <= 1:
        return [total_q]
    total_cents = int((total_q * 100).to_integral_value(rounding=ROUND_DOWN))
    base_cents, remainder = divmod(total_cents, count)
    out: list[Decimal] = []
    for idx in range(count):
        cents = base_cents + (1 if idx < remainder else 0)
        out.append((Decimal(cents) / Decimal(100)).quantize(Decimal("0.01")))
    return out


def create_installment_series(
    *,
    first_instance: Transaction,
    installment_count: int,
    installment_number: int = 1,
    amount_mode: str = "per_installment",
) -> list[Transaction]:
    """Ajusta a parcela inicial e gera as parcelas futuras subsequentes sem duplicar."""
    if installment_count <= 1:
        return [first_instance]

    start_num = max(1, min(installment_number, installment_count))
    total_remaining = installment_count - start_num + 1

    if amount_mode == "split_total" and start_num == 1:
        per_amounts = split_total_across_installments(first_instance.amount, installment_count)
    else:
        fixed_amount = Decimal(str(first_instance.amount)).quantize(Decimal("0.01"))
        per_amounts = [fixed_amount] * installment_count

    group_id = first_instance.installment_group_id or uuid.uuid4()
    first_amount = per_amounts[start_num - 1]
    base_title = (first_instance.title or "Compra parcelada").strip()[:150]
    base_desc = (first_instance.description or base_title).strip()

    update_fields = [
        "amount",
        "installment_count",
        "installment_number",
        "installment_group_id",
        "description",
    ]
    first_instance.amount = first_amount
    first_instance.installment_count = installment_count
    first_instance.installment_number = start_num
    first_instance.installment_group_id = group_id
    if f"{start_num}/{installment_count}" not in base_desc:
        first_instance.description = (
            f"{base_desc} · Parcela {start_num}/{installment_count}"
            if base_desc
            else f"Parcela {start_num}/{installment_count}"
        )
    if first_instance.valor_total is not None and amount_mode == "split_total":
        # Preserva valor_total original da nota na 1ª parcela apenas se coerente ou ajusta se parcelado
        pass
    first_instance.save(update_fields=update_fields)

    created = [first_instance]
    base_date = first_instance.date

    for offset in range(1, total_remaining):
        num = start_num + offset
        if Transaction.objects.filter(
            user=first_instance.user,
            installment_group_id=group_id,
            installment_number=num,
        ).exists():
            continue

        inst_amount = per_amounts[num - 1]
        inst_date = add_months_clamped(base_date, offset)
        inst_desc = (
            f"{base_desc} · Parcela {num}/{installment_count}"
            if base_desc
            else f"{base_title} · Parcela {num}/{installment_count}"
        )
        try:
            future_tx = Transaction.objects.create(
                user=first_instance.user,
                title=base_title,
                amount=inst_amount,
                category=first_instance.category,
                category_fk=first_instance.category_fk,
                type=first_instance.type,
                date=inst_date,
                description=inst_desc,
                emitente_nome=first_instance.emitente_nome,
                emitente_cnpj=first_instance.emitente_cnpj,
                forma_pagamento=first_instance.forma_pagamento,
                account=first_instance.account,
                installment_count=installment_count,
                installment_number=num,
                installment_group_id=group_id,
            )
            created.append(future_tx)
        except IntegrityError:
            continue

    return created
