"""Core financial services for transactions, balances, and reconciliation."""

from decimal import Decimal
from typing import Any, Iterable, NamedTuple, Optional

# Tipos de transações canônicos
CREDIT_TYPES = {
    "income",
    "adjustment_credit",
    "INCOME",
    "ADJUSTMENT_CREDIT",
}

DEBIT_TYPES = {
    "expense",
    "adjustment_debit",
    "EXPENSE",
    "ADJUSTMENT_DEBIT",
}


class ReconciliationResult(NamedTuple):
    """Resultado imutável de uma auditoria ou cálculo de conciliação bancária."""

    initial_balance: Decimal
    total_credits: Decimal
    total_debits: Decimal
    book_balance: Decimal
    overdraft_limit: Decimal
    total_liquidity_with_limit: Decimal
    expected_real_balance: Optional[Decimal] = None
    discrepancy: Decimal = Decimal("0.00")

    @property
    def balance(self) -> Decimal:
        """Alias para book_balance (saldo real líquido próprio)."""
        return self.book_balance

    @property
    def available_credit(self) -> Decimal:
        """Exposição informativa do limite de cheque especial (não compõe patrimônio)."""
        return self.overdraft_limit


def calculate_reconciled_balance(
    initial_balance: Decimal = Decimal("0.00"),
    transactions: Optional[Iterable[Any]] = None,
    overdraft_limit: Decimal = Decimal("0.00"),
    expected_real_balance: Optional[Decimal] = None,
) -> ReconciliationResult:
    """Calcula o saldo operacional estrito e executa a conciliação financeira.

    Regras de Negócio e Governança:
    1. Tipos de crédito operacional: 'income' e 'adjustment_credit'.
    2. Tipos de débito operacional: 'expense' e 'adjustment_debit'.
    3. O cheque especial (overdraft_limit) NUNCA compõe o 'book_balance' (saldo real líquido).
       Ele é mantido estritamente isolado como metadado informativo de liquidez contingencial.
    4. Precisão decimal estrita (DECIMAL(12, 2)), sem contaminação por tipos float.
    """
    safe_initial = Decimal(str(initial_balance or "0.00")).quantize(Decimal("0.01"))
    safe_limit = Decimal(str(overdraft_limit or "0.00")).quantize(Decimal("0.01"))

    total_credits = Decimal("0.00")
    total_debits = Decimal("0.00")

    if transactions:
        for tx in transactions:
            if isinstance(tx, dict):
                tx_type = str(tx.get("type", "")).strip()
                raw_amount = tx.get("amount", "0.00")
                is_settled = tx.get("is_settled", True)
            else:
                tx_type = str(getattr(tx, "type", "")).strip()
                raw_amount = getattr(tx, "amount", "0.00")
                is_settled = getattr(tx, "is_settled", True)

            if not is_settled:
                continue

            amount = abs(Decimal(str(raw_amount))).quantize(Decimal("0.01"))

            if tx_type in CREDIT_TYPES:
                total_credits += amount
            elif tx_type in DEBIT_TYPES:
                total_debits += amount

    # Equação de liquidez própria estrita: Saldo Inicial + Créditos - Débitos
    book_balance = (safe_initial + total_credits - total_debits).quantize(Decimal("0.01"))

    # Liquidez combinada com limite (apenas metadado)
    total_liquidity_with_limit = (book_balance + safe_limit).quantize(Decimal("0.01"))

    discrepancy = Decimal("0.00")
    if expected_real_balance is not None:
        expected = Decimal(str(expected_real_balance)).quantize(Decimal("0.01"))
        discrepancy = (expected - book_balance).quantize(Decimal("0.01"))

    return ReconciliationResult(
        initial_balance=safe_initial,
        total_credits=total_credits,
        total_debits=total_debits,
        book_balance=book_balance,
        overdraft_limit=safe_limit,
        total_liquidity_with_limit=total_liquidity_with_limit,
        expected_real_balance=expected_real_balance,
        discrepancy=discrepancy,
    )
