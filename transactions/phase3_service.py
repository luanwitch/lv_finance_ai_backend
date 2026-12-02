"""Serviços da Fase 3: recorrências (contas fixas) e conciliação de extratos OFX/CSV."""

from __future__ import annotations

import calendar
import csv
from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
import io
import re
import unicodedata
from typing import Any

from django.db import IntegrityError, transaction as db_transaction

from gamification.services import EVENT_TRANSACTION_CREATED, handle_event

from .categories import CATEGORY_MAP, CATEGORY_SLUGS
from .models import Account, RecurringTransaction, Transaction
from .nfce_service import infer_category_from_nfce
from .phase2_service import detect_bank_hint


class StatementParseError(ValueError):
    """Erro controlado ao interpretar um arquivo de extrato bancário OFX ou CSV."""


def _fold(value: str | None) -> str:
    raw = unicodedata.normalize("NFKD", (value or "").strip())
    ascii_folded = "".join(ch for ch in raw if not unicodedata.combining(ch))
    return " ".join(ascii_folded.lower().split())


def _token_set(value: str | None) -> set[str]:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", _fold(value))
    stopwords = {
        "pix",
        "ted",
        "doc",
        "nfc",
        "nfce",
        "comprovante",
        "enviado",
        "recebido",
        "pagamento",
        "compra",
        "cartao",
        "debito",
        "credito",
        "ltda",
        "sa",
        "de",
        "da",
        "do",
        "em",
        "para",
        "na",
        "no",
    }
    return {tok for tok in cleaned.split() if len(tok) >= 3 and tok not in stopwords}


def _resolve_category_fk(user, slug: str):
    if not slug or slug not in CATEGORY_MAP:
        slug = "outros"
    name, icon, cat_type = CATEGORY_MAP[slug]
    from categories.models import Category

    cat, _ = Category.objects.get_or_create(
        user=user,
        name=name,
        defaults={"icon": icon, "type": cat_type},
    )
    return cat


# ---------------------------------------------------------------------------
# Recorrências / Contas fixas
# ---------------------------------------------------------------------------


def compute_recurring_occurrences_in_month(
    rule: RecurringTransaction,
    year: int,
    month: int,
) -> list[date]:
    """Retorna as datas de vencimento esperadas da regra dentro de `year-month`."""
    if not rule.is_active:
        return []

    last_day = calendar.monthrange(year, month)[1]
    month_start = date(year, month, 1)
    month_end = date(year, month, last_day)

    candidates: list[date] = []
    if rule.frequency == RecurringTransaction.FREQ_MONTHLY:
        target_day = min(int(rule.due_day or rule.start_date.day or 1), last_day)
        candidates.append(date(year, month, max(1, target_day)))
    elif rule.frequency == RecurringTransaction.FREQ_YEARLY:
        if month == rule.start_date.month:
            target_day = min(int(rule.due_day or rule.start_date.day or 1), last_day)
            candidates.append(date(year, month, max(1, target_day)))
    elif rule.frequency == RecurringTransaction.FREQ_WEEKLY:
        target_wd = rule.start_date.weekday()
        offset = (target_wd - month_start.weekday()) % 7
        cursor = month_start + timedelta(days=offset)
        while cursor <= month_end:
            candidates.append(cursor)
            cursor += timedelta(days=7)

    out: list[date] = []
    for occ in candidates:
        if occ < rule.start_date:
            continue
        if rule.end_date is not None and occ > rule.end_date:
            continue
        out.append(occ)
    return out


def materialize_recurring_for_user(
    user,
    *,
    year: int,
    month: int,
    rule_ids: list[int] | None = None,
    include_manual: bool = True,
) -> dict[str, Any]:
    """Materializa lançamentos recorrentes pendentes do mês sem duplicar existentes."""
    qs = RecurringTransaction.objects.filter(user=user, is_active=True).select_related("account")
    if rule_ids:
        qs = qs.filter(id__in=rule_ids)
    if not include_manual:
        qs = qs.filter(auto_generate=True)

    created: list[Transaction] = []
    skipped_count = 0

    for rule in qs:
        occurrences = compute_recurring_occurrences_in_month(rule, year, month)
        for occ_date in occurrences:
            already_by_rule = Transaction.objects.filter(
                user=user,
                recurring_rule=rule,
                date=occ_date,
            ).exists()
            already_semantic = Transaction.objects.filter(
                user=user,
                date=occ_date,
                amount=rule.amount,
                type=rule.type,
                title__iexact=rule.title,
            ).exists()
            if already_by_rule or already_semantic:
                skipped_count += 1
                continue

            cat_slug = rule.category if rule.category in CATEGORY_SLUGS else "outros"
            cat_fk = _resolve_category_fk(user, cat_slug)
            desc = (rule.description or "").strip() or f"Recorrência · {rule.title}"

            try:
                with db_transaction.atomic():
                    tx = Transaction.objects.create(
                        user=user,
                        title=rule.title[:150],
                        amount=rule.amount,
                        category=cat_slug,
                        category_fk=cat_fk,
                        type=rule.type,
                        date=occ_date,
                        description=desc,
                        account=rule.account,
                        recurring_rule=rule,
                    )
                    if rule.last_generated_date is None or occ_date > rule.last_generated_date:
                        rule.last_generated_date = occ_date
                        rule.save(update_fields=["last_generated_date"])
                handle_event(EVENT_TRANSACTION_CREATED, user, tx)
                created.append(tx)
            except IntegrityError:
                skipped_count += 1

    return {
        "month": f"{year:04d}-{month:02d}",
        "created_count": len(created),
        "skipped_count": skipped_count,
        "transactions": created,
    }


def get_recurring_summary_for_user(user, *, year: int, month: int) -> dict[str, Any]:
    """Calcula comprometimento mensal previsto das regras recorrentes ativas."""
    rules = list(
        RecurringTransaction.objects.filter(user=user, is_active=True)
    )
    committed_expense = Decimal("0.00")
    expected_income = Decimal("0.00")
    pending_count = 0
    materialized_count = 0

    for rule in rules:
        occs = compute_recurring_occurrences_in_month(rule, year, month)
        for occ_date in occs:
            amt = Decimal(str(rule.amount)).quantize(Decimal("0.01"))
            if rule.type == RecurringTransaction.TYPE_INCOME:
                expected_income += amt
            else:
                committed_expense += amt

            exists = (
                Transaction.objects.filter(user=user, recurring_rule=rule, date=occ_date).exists()
                or Transaction.objects.filter(
                    user=user,
                    date=occ_date,
                    amount=rule.amount,
                    type=rule.type,
                    title__iexact=rule.title,
                ).exists()
            )
            if exists:
                materialized_count += 1
            else:
                pending_count += 1

    return {
        "month": f"{year:04d}-{month:02d}",
        "active_rules_count": len(rules),
        "committed_expense": f"{committed_expense:.2f}",
        "expected_income": f"{expected_income:.2f}",
        "net_committed": f"{(expected_income - committed_expense):.2f}",
        "pending_occurrences_count": pending_count,
        "materialized_occurrences_count": materialized_count,
    }


# ---------------------------------------------------------------------------
# Parser OFX / CSV e Conciliação
# ---------------------------------------------------------------------------


def decode_statement_bytes(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _parse_statement_amount(raw: str | None) -> tuple[Decimal | None, bool]:
    """Retorna (magnitude positiva Decimal, is_negative)."""
    if raw is None:
        return None, False
    txt = str(raw).strip()
    if not txt:
        return None, False

    is_negative = False
    if txt.startswith("(") and txt.endswith(")"):
        is_negative = True
        txt = txt[1:-1].strip()
    if "-" in txt:
        is_negative = True

    cleaned = re.sub(r"[^\d.,]", "", txt)
    if not cleaned:
        return None, is_negative

    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts[-1]) in {1, 2}:
            cleaned = "".join(parts[:-1]) + "." + parts[-1]
        else:
            cleaned = "".join(parts)
    elif cleaned.count(".") > 1:
        cleaned = cleaned.replace(".", "")

    try:
        val = abs(Decimal(cleaned)).quantize(Decimal("0.01"))
        if val <= Decimal("0.00"):
            return None, is_negative
        return val, is_negative
    except Exception:
        return None, is_negative


def _parse_statement_date(raw: str | None) -> date | None:
    if not raw:
        return None
    txt = str(raw).strip()
    # OFX YYYYMMDD...
    m_ofx = re.match(r"^(\d{4})(\d{2})(\d{2})", txt)
    if m_ofx:
        try:
            return date(int(m_ofx.group(1)), int(m_ofx.group(2)), int(m_ofx.group(3)))
        except ValueError:
            return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(txt[:10], fmt).date()
        except ValueError:
            continue
    return None


def _build_statement_fitid(
    prefix: str,
    raw_id: str | None,
    tx_date: date,
    tx_type: str,
    amount: Decimal,
    description: str,
) -> str:
    clean_id = (raw_id or "").strip()
    if clean_id:
        return f"{prefix}:{clean_id}"[:128]
    raw_sig = f"{tx_date.isoformat()}|{tx_type}|{amount:.2f}|{_fold(description)}"
    digest = hashlib.sha256(raw_sig.encode("utf-8")).hexdigest()[:32]
    return f"{prefix}:{digest}"


def parse_ofx_statement(text: str) -> list[dict[str, Any]]:
    """Extrai transações de um extrato OFX (SGML 1.x ou XML 2.x)."""
    if not text or "<STMTTRN" not in text.upper():
        raise StatementParseError("Nenhuma transação <STMTTRN> encontrada no arquivo OFX.")

    org_match = re.search(r"<ORG>([^<\r\n]+)", text, re.IGNORECASE)
    bank_id_match = re.search(r"<BANKID>([^<\r\n]+)", text, re.IGNORECASE)
    global_bank_hint = detect_bank_hint(
        org_match.group(1).strip() if org_match else "",
        bank_id_match.group(1).strip() if bank_id_match else "",
    )

    blocks = re.findall(
        r"<STMTTRN>([\s\S]*?)(?:</STMTTRN>|(?=<STMTTRN>)|$)",
        text,
        re.IGNORECASE,
    )
    entries: list[dict[str, Any]] = []
    for block in blocks:
        def _tag(name: str) -> str:
            m = re.search(rf"<{name}>([^<\r\n]+)", block, re.IGNORECASE)
            return m.group(1).strip() if m else ""

        dt = _parse_statement_date(_tag("DTPOSTED"))
        raw_amt = _tag("TRNAMT")
        amt, is_neg = _parse_statement_amount(raw_amt)
        if dt is None or amt is None:
            continue

        trntype = _tag("TRNTYPE").upper()
        if is_neg or trntype in {"DEBIT", "PAYMENT", "FEE", "SRVCHG", "ATM", "POS"} and not raw_amt.startswith("+"):
            tx_type = Transaction.TYPE_EXPENSE
        else:
            tx_type = Transaction.TYPE_INCOME

        name_txt = _tag("NAME")
        memo_txt = _tag("MEMO")
        if memo_txt and name_txt and memo_txt.lower() != name_txt.lower():
            desc = f"{name_txt} · {memo_txt}"
        else:
            desc = memo_txt or name_txt or "Lançamento bancário"
        desc = " ".join(desc.split())[:200]

        fitid = _build_statement_fitid(
            "ofx",
            _tag("FITID") or _tag("CHECKNUM"),
            dt,
            tx_type,
            amt,
            desc,
        )
        bank_hint = detect_bank_hint(desc) or global_bank_hint
        cat = "outros" if tx_type == Transaction.TYPE_INCOME else infer_category_from_nfce(desc, [])
        entries.append(
            {
                "fitid": fitid,
                "date": dt.isoformat(),
                "type": tx_type,
                "amount": f"{amt:.2f}",
                "description": desc,
                "category": cat,
                "bank_hint": bank_hint or None,
            }
        )

    if not entries:
        raise StatementParseError("O arquivo OFX não contém transações válidas.")
    return entries


def _detect_csv_delimiter(sample: str) -> str:
    counts = {sep: sample.count(sep) for sep in (";", ",", "\t")}
    best = max(counts, key=lambda k: counts[k])
    return best if counts[best] > 0 else ","


def parse_csv_statement(text: str) -> list[dict[str, Any]]:
    """Extrai transações de CSV bancário brasileiro (;, , ou tabulação; DD/MM/YYYY ou YYYY-MM-DD)."""
    cleaned_lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if len(cleaned_lines) < 2:
        raise StatementParseError("O arquivo CSV deve conter cabeçalho e pelo menos uma linha de dados.")

    sample = "\n".join(cleaned_lines[:5])
    delimiter = _detect_csv_delimiter(sample)
    reader = csv.reader(io.StringIO("\n".join(cleaned_lines)), delimiter=delimiter)
    rows = list(reader)
    if len(rows) < 2:
        raise StatementParseError("Não foi possível ler linhas do extrato CSV.")

    # Procura linha de cabeçalho nas primeiras 4 linhas (alguns bancos têm 1-2 linhas de metadados)
    header_idx = 0
    date_aliases = {
        "data",
        "date",
        "dt",
        "data lancamento",
        "dt lancamento",
        "data da operacao",
        "data operacao",
        "data movimento",
        "data transacao",
    }
    for idx, row in enumerate(rows[:4]):
        folded_cells = {_fold(c) for c in row}
        if folded_cells & date_aliases:
            header_idx = idx
            break

    headers = [_fold(h) for h in rows[header_idx]]
    data_rows = rows[header_idx + 1 :]

    def _find_col(aliases: tuple[str, ...]) -> int | None:
        for i, h in enumerate(headers):
            if h in aliases or any(h.startswith(a) for a in aliases):
                return i
        return None

    col_date = _find_col(("data", "date", "dt", "data lancamento", "data operacao", "data movimento"))
    col_desc = _find_col(
        ("descricao", "historico", "titulo", "estabelecimento", "memo", "description", "title", "detalhes", "lancamento", "nome")
    )
    col_amount = _find_col(("valor", "amount", "quantia", "vlr"))
    col_credit = _find_col(("credito", "entrada"))
    col_debit = _find_col(("debito", "saida"))
    col_type = _find_col(("tipo", "natureza", "dc", "d/c"))
    col_id = _find_col(("identificador", "id", "fitid", "codigo", "documento", "nsu", "referencia"))

    if col_date is None:
        raise StatementParseError("Coluna de data não encontrada no CSV.")
    if col_amount is None and col_credit is None and col_debit is None:
        raise StatementParseError("Coluna de valor não encontrada no CSV.")

    entries: list[dict[str, Any]] = []
    for row in data_rows:
        if not row or len(row) <= col_date:
            continue
        dt = _parse_statement_date(row[col_date])
        if dt is None:
            continue

        amt: Decimal | None = None
        tx_type = Transaction.TYPE_EXPENSE

        if col_credit is not None or col_debit is not None:
            c_val, _ = (
                _parse_statement_amount(row[col_credit])
                if col_credit is not None and col_credit < len(row)
                else (None, False)
            )
            d_val, _ = (
                _parse_statement_amount(row[col_debit])
                if col_debit is not None and col_debit < len(row)
                else (None, False)
            )
            if c_val is not None:
                amt = c_val
                tx_type = Transaction.TYPE_INCOME
            elif d_val is not None:
                amt = d_val
                tx_type = Transaction.TYPE_EXPENSE

        if amt is None and col_amount is not None and col_amount < len(row):
            parsed_amt, is_neg = _parse_statement_amount(row[col_amount])
            if parsed_amt is not None:
                amt = parsed_amt
                if col_type is not None and col_type < len(row):
                    raw_t = _fold(row[col_type])
                    if raw_t in {"d", "debito", "saida", "despesa", "debit", "expense"}:
                        tx_type = Transaction.TYPE_EXPENSE
                    elif raw_t in {"c", "credito", "entrada", "receita", "credit", "income"}:
                        tx_type = Transaction.TYPE_INCOME
                    else:
                        tx_type = Transaction.TYPE_EXPENSE if is_neg else Transaction.TYPE_INCOME
                else:
                    tx_type = Transaction.TYPE_EXPENSE if is_neg else Transaction.TYPE_INCOME

        if amt is None:
            continue

        raw_desc = row[col_desc] if col_desc is not None and col_desc < len(row) else ""
        desc = " ".join(str(raw_desc).split())[:200] or "Lançamento extrato"
        raw_id = row[col_id] if col_id is not None and col_id < len(row) else ""
        fitid = _build_statement_fitid("csv", raw_id, dt, tx_type, amt, desc)
        bank_hint = detect_bank_hint(desc)
        cat = "outros" if tx_type == Transaction.TYPE_INCOME else infer_category_from_nfce(desc, [])

        entries.append(
            {
                "fitid": fitid,
                "date": dt.isoformat(),
                "type": tx_type,
                "amount": f"{amt:.2f}",
                "description": desc,
                "category": cat,
                "bank_hint": bank_hint or None,
            }
        )

    if not entries:
        raise StatementParseError("Nenhuma transação válida encontrada no arquivo CSV.")
    return entries


def parse_statement_file(raw_bytes: bytes, filename: str = "") -> tuple[str, list[dict[str, Any]]]:
    text = decode_statement_bytes(raw_bytes)
    lower_name = (filename or "").strip().lower()
    if lower_name.endswith(".ofx") or "<OFX" in text.upper() or "<STMTTRN>" in text.upper():
        return "ofx", parse_ofx_statement(text)
    return "csv", parse_csv_statement(text)


def reconcile_statement_entries(
    user,
    entries: list[dict[str, Any]],
    account: Account | None = None,
) -> dict[str, Any]:
    """Cruza lançamentos do extrato com as transações do usuário sem alterar o banco."""
    dates = [datetime.strptime(e["date"], "%Y-%m-%d").date() for e in entries]
    min_d = min(dates) - timedelta(days=3)
    max_d = max(dates) + timedelta(days=3)

    fitids = {e["fitid"] for e in entries if e.get("fitid")}
    fitid_map: dict[str, Transaction] = {}
    if fitids:
        for tx in (
            Transaction.objects.filter(user=user, statement_fitid__in=fitids)
            .select_related("account")
            .defer("receipt_thumbnail")
        ):
            if tx.statement_fitid:
                fitid_map[tx.statement_fitid] = tx

    window_txs = list(
        Transaction.objects.filter(user=user, date__gte=min_d, date__lte=max_d)
        .select_related("account")
        .defer("receipt_thumbnail")
    )

    items_out: list[dict[str, Any]] = []
    counts = {"already_recorded": 0, "suggested_match": 0, "missing": 0}
    used_tx_ids: set[int] = set()

    for entry in entries:
        from .phase5_service import apply_category_rule_to_fields, serialize_rule_summary

        rule_cat, _, matched_rule = apply_category_rule_to_fields(
            user,
            texts=[entry.get("description")],
            tx_type=entry.get("type"),
            current_category=entry.get("category") or "outros",
            increment_hit=False,
        )
        entry["category"] = rule_cat
        if matched_rule is not None:
            entry["applied_rule"] = serialize_rule_summary(matched_rule)

        fitid = entry["fitid"]
        entry_date = datetime.strptime(entry["date"], "%Y-%m-%d").date()
        entry_amt = Decimal(entry["amount"]).quantize(Decimal("0.01"))
        entry_type = entry["type"]
        entry_tokens = _token_set(entry["description"])

        if fitid in fitid_map:
            matched = fitid_map[fitid]
            used_tx_ids.add(matched.id)
            counts["already_recorded"] += 1
            items_out.append(
                {
                    **entry,
                    "status": "already_recorded",
                    "match_reason": "Identificador de extrato (FITID/Hash) já importado.",
                    "delta_days": abs((matched.date - entry_date).days),
                    "matched_transaction": _serialize_matched_tx(matched),
                }
            )
            continue

        best_candidate: Transaction | None = None
        best_status = "missing"
        best_reason = ""
        best_delta = 99

        for tx in window_txs:
            if tx.id in used_tx_ids:
                continue
            if tx.amount != entry_amt or tx.type != entry_type:
                continue
            delta = abs((tx.date - entry_date).days)
            if delta > 3:
                continue

            tx_tokens = _token_set(f"{tx.title} {tx.emitente_nome} {tx.description}")
            overlap = entry_tokens & tx_tokens
            same_account = account is None or tx.account_id in {None, account.id}

            if delta == 0 and same_account:
                best_candidate = tx
                best_status = "already_recorded"
                best_reason = (
                    "Mesmo valor, tipo e data exata já lançados."
                    if not overlap
                    else "Mesmo valor, data e descrição compatível."
                )
                best_delta = delta
                break
            elif delta <= 1 and overlap:
                best_candidate = tx
                best_status = "already_recorded"
                best_reason = "Mesmo valor, descrição compatível e data próxima (±1 dia)."
                best_delta = delta
                break
            elif delta < best_delta:
                best_candidate = tx
                best_status = "suggested_match"
                best_reason = (
                    "Mesmo valor na data exata (outra conta)."
                    if delta == 0
                    else f"Mesmo valor com diferença de {delta} dia(s)."
                )
                best_delta = delta

        if best_candidate is not None:
            used_tx_ids.add(best_candidate.id)
            counts[best_status] += 1
            items_out.append(
                {
                    **entry,
                    "status": best_status,
                    "match_reason": best_reason,
                    "delta_days": best_delta,
                    "matched_transaction": _serialize_matched_tx(best_candidate),
                }
            )
        else:
            counts["missing"] += 1
            items_out.append(
                {
                    **entry,
                    "status": "missing",
                    "match_reason": "Ainda não lançado no sistema.",
                    "delta_days": None,
                    "matched_transaction": None,
                }
            )

    return {
        "summary": {
            "total": len(entries),
            **counts,
        },
        "items": items_out,
    }


def _serialize_matched_tx(tx: Transaction) -> dict[str, Any]:
    return {
        "id": tx.id,
        "title": tx.title,
        "amount": f"{tx.amount:.2f}",
        "type": tx.type,
        "date": tx.date.isoformat(),
        "category": tx.category,
        "account": tx.account_id,
        "account_name": tx.account.name if tx.account else None,
        "has_receipt": bool(tx.receipt_thumbnail) if "receipt_thumbnail" not in tx.get_deferred_fields() else False,
    }


def commit_statement_reconciliation(
    user,
    *,
    import_items: list[dict[str, Any]],
    confirm_links: list[dict[str, Any]],
    account: Account | None = None,
) -> dict[str, Any]:
    """Importa itens ausentes em lote e confirma vínculos sugeridos sem duplicar."""
    created: list[Transaction] = []
    linked_count = 0
    skipped_count = 0

    for link in confirm_links:
        tx_id = link.get("transaction_id")
        fitid = str(link.get("fitid") or "").strip()[:128]
        if not tx_id or not fitid:
            continue
        tx = Transaction.objects.filter(user=user, pk=tx_id).first()
        if tx is None:
            continue
        if Transaction.objects.filter(user=user, statement_fitid=fitid).exclude(pk=tx.pk).exists():
            skipped_count += 1
            continue
        update_fields: list[str] = []
        if not tx.statement_fitid:
            tx.statement_fitid = fitid
            update_fields.append("statement_fitid")
        if account is not None and tx.account_id is None:
            tx.account = account
            update_fields.append("account")
        if update_fields:
            tx.save(update_fields=update_fields)
            linked_count += 1

    for raw in import_items:
        fitid = str(raw.get("fitid") or "").strip()[:128]
        raw_date = str(raw.get("date") or "").strip()
        tx_date = _parse_statement_date(raw_date)
        amt, _ = _parse_statement_amount(str(raw.get("amount") or ""))
        tx_type = (
            raw.get("type")
            if raw.get("type") in {Transaction.TYPE_INCOME, Transaction.TYPE_EXPENSE}
            else Transaction.TYPE_EXPENSE
        )
        desc = " ".join(str(raw.get("description") or "Lançamento extrato").split())[:200]
        if tx_date is None or amt is None:
            skipped_count += 1
            continue

        if not fitid:
            fitid = _build_statement_fitid("stmt", None, tx_date, tx_type, amt, desc)

        if Transaction.objects.filter(user=user, statement_fitid=fitid).exists():
            skipped_count += 1
            continue
        if Transaction.objects.filter(
            user=user,
            date=tx_date,
            amount=amt,
            type=tx_type,
            account=account,
        ).exists():
            skipped_count += 1
            continue

        cat_slug = str(raw.get("category") or "outros").strip().lower()
        if cat_slug not in CATEGORY_SLUGS:
            cat_slug = "outros"
        from .phase5_service import apply_category_rule_to_fields

        rule_cat, rule_acc_id, _ = apply_category_rule_to_fields(
            user,
            texts=[desc],
            tx_type=tx_type,
            current_category=cat_slug,
            current_account_id=account.id if account else None,
            increment_hit=True,
        )
        if cat_slug == "outros" or raw.get("applied_rule"):
            cat_slug = rule_cat
        resolved_acc = account
        if resolved_acc is None and rule_acc_id is not None:
            resolved_acc = Account.objects.filter(user=user, pk=rule_acc_id).first()
        cat_fk = _resolve_category_fk(user, cat_slug)

        try:
            with db_transaction.atomic():
                tx = Transaction.objects.create(
                    user=user,
                    title=desc[:150],
                    amount=amt,
                    category=cat_slug,
                    category_fk=cat_fk,
                    type=tx_type,
                    date=tx_date,
                    description=f"Extrato bancário · {desc}",
                    account=resolved_acc,
                    statement_fitid=fitid,
                )
            handle_event(EVENT_TRANSACTION_CREATED, user, tx)
            created.append(tx)
        except IntegrityError:
            skipped_count += 1

    return {
        "created_count": len(created),
        "linked_count": linked_count,
        "skipped_count": skipped_count,
        "transactions": created,
    }
