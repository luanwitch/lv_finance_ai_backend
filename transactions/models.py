from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import models
from django.db.models import Q


def compute_tributo_total(
    federal=None,
    estadual=None,
    municipal=None,
    total=None,
    max_amount=None,
) -> Decimal:
    """Calcula o total de tributos garantindo soma correta dos componentes IBPT
    ou preservando o total aproximado quando não há discriminação por esfera,
    descartando totais inválidos maiores que o valor da nota (`max_amount`).
    """
    def _dec(val) -> Decimal:
        if val is None or val == "":
            return Decimal("0.00")
        try:
            return max(Decimal("0.00"), Decimal(str(val)).quantize(Decimal("0.01")))
        except (InvalidOperation, ValueError):
            return Decimal("0.00")

    fed = _dec(federal)
    est = _dec(estadual)
    mun = _dec(municipal)
    explicit_total = _dec(total)
    max_allowed = _dec(max_amount)

    parts_sum = (fed + est + mun).quantize(Decimal("0.01"))

    if max_allowed > Decimal("0.00") and explicit_total > max_allowed:
        explicit_total = Decimal("0.00")

    if parts_sum > Decimal("0.00"):
        if max_allowed > Decimal("0.00") and parts_sum > max_allowed:
            return min(explicit_total, max_allowed) if explicit_total > Decimal("0.00") else Decimal("0.00")
        return max(explicit_total, parts_sum).quantize(Decimal("0.01"))

    return explicit_total


class Account(models.Model):
    TYPE_CHECKING = "checking"
    TYPE_SAVINGS = "savings"
    TYPE_WALLET = "wallet"
    TYPE_CREDIT_CARD = "credit_card"

    TYPE_CHOICES = (
        (TYPE_CHECKING, "Conta Corrente"),
        (TYPE_SAVINGS, "Poupança"),
        (TYPE_WALLET, "Carteira / Dinheiro"),
        (TYPE_CREDIT_CARD, "Cartão de Crédito"),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="financial_accounts",
    )
    name = models.CharField(max_length=100)
    type = models.CharField(
        max_length=20,
        choices=TYPE_CHOICES,
        default=TYPE_CHECKING,
    )
    institution = models.CharField(
        max_length=80,
        blank=True,
        default="",
    )
    initial_balance = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    credit_limit = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        default=None,
    )
    closing_day = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        default=None,
    )
    due_day = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        default=None,
    )
    color = models.CharField(
        max_length=24,
        blank=True,
        default="#10b981",
    )
    icon = models.CharField(
        max_length=32,
        blank=True,
        default="wallet",
    )
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-is_default", "name", "id"]
        indexes = [
            models.Index(fields=["user"]),
            models.Index(fields=["user", "type"]),
        ]

    def __str__(self):
        return f"{self.name} ({self.get_type_display()})"


class RecurringTransaction(models.Model):
    FREQ_MONTHLY = "monthly"
    FREQ_WEEKLY = "weekly"
    FREQ_YEARLY = "yearly"

    FREQUENCY_CHOICES = (
        (FREQ_MONTHLY, "Mensal"),
        (FREQ_WEEKLY, "Semanal"),
        (FREQ_YEARLY, "Anual"),
    )

    TYPE_INCOME = "income"
    TYPE_EXPENSE = "expense"
    TYPE_CHOICES = (
        (TYPE_EXPENSE, "Despesa"),
        (TYPE_INCOME, "Receita"),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="recurring_transactions",
    )
    title = models.CharField(max_length=150)
    description = models.TextField(blank=True, default="")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    type = models.CharField(
        max_length=20,
        choices=TYPE_CHOICES,
        default=TYPE_EXPENSE,
    )
    category = models.CharField(max_length=60, blank=True, default="outros")
    account = models.ForeignKey(
        "transactions.Account",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recurring_transactions",
    )
    frequency = models.CharField(
        max_length=16,
        choices=FREQUENCY_CHOICES,
        default=FREQ_MONTHLY,
    )
    due_day = models.PositiveSmallIntegerField(default=1)
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True, default=None)
    is_active = models.BooleanField(default=True)
    auto_generate = models.BooleanField(default=True)
    last_generated_date = models.DateField(null=True, blank=True, default=None)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["due_day", "title", "id"]
        indexes = [
            models.Index(fields=["user", "is_active"]),
            models.Index(fields=["user", "frequency"]),
        ]

    def __str__(self):
        return f"{self.title} ({self.get_frequency_display()})"


class Transaction(models.Model):
    TYPE_INCOME = "income"
    TYPE_EXPENSE = "expense"
    TYPE_ADJUSTMENT_CREDIT = "adjustment_credit"
    TYPE_ADJUSTMENT_DEBIT = "adjustment_debit"

    TYPE_CHOICES = (
        (TYPE_INCOME, "Receita"),
        (TYPE_EXPENSE, "Despesa"),
        (TYPE_ADJUSTMENT_CREDIT, "Ajuste de Crédito"),
        (TYPE_ADJUSTMENT_DEBIT, "Ajuste de Débito"),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="transactions",
    )

    title = models.CharField(
        max_length=150,
    )

    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
    )

    category = models.CharField(
        max_length=60,
        blank=True,
        default="",
    )

    category_fk = models.ForeignKey(
        "categories.Category",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="transactions",
    )

    type = models.CharField(
        max_length=20,
        choices=TYPE_CHOICES,
    )

    date = models.DateField()

    description = models.TextField(
        blank=True,
    )

    # Dados fiscais / NFC-e (opcionais para lançamentos manuais)
    valor_total = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )
    tributo_federal = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    tributo_estadual = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    tributo_municipal = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    tributo_total = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    emitente_nome = models.CharField(
        max_length=200,
        blank=True,
        default="",
    )
    emitente_cnpj = models.CharField(
        max_length=20,
        blank=True,
        default="",
    )
    data_emissao = models.DateTimeField(
        null=True,
        blank=True,
    )
    chave_acesso = models.CharField(
        max_length=60,
        null=True,
        blank=True,
        default=None,
    )
    forma_pagamento = models.CharField(
        max_length=80,
        blank=True,
        default="",
    )
    itens = models.JSONField(
        default=list,
        blank=True,
    )
    nfce_url = models.URLField(
        max_length=500,
        blank=True,
        default="",
    )
    receipt_hash = models.CharField(
        max_length=64,
        db_index=True,
        null=True,
        blank=True,
        default=None,
    )
    pix_e2e_id = models.CharField(
        max_length=64,
        db_index=True,
        null=True,
        blank=True,
        default=None,
    )
    receipt_thumbnail = models.BinaryField(
        null=True,
        blank=True,
        default=None,
    )
    receipt_mime_type = models.CharField(
        max_length=50,
        blank=True,
        default="",
    )
    account = models.ForeignKey(
        "transactions.Account",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="transactions",
    )
    installment_count = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        default=None,
    )
    installment_number = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        default=None,
    )
    installment_group_id = models.UUIDField(
        null=True,
        blank=True,
        default=None,
        db_index=True,
    )
    recurring_rule = models.ForeignKey(
        "transactions.RecurringTransaction",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="generated_transactions",
    )
    statement_fitid = models.CharField(
        max_length=128,
        null=True,
        blank=True,
        default=None,
        db_index=True,
    )

    created_at = models.DateTimeField(
        auto_now_add=True,
    )

    updated_at = models.DateTimeField(
        auto_now=True,
    )

    class Meta:
        ordering = ["-date", "-created_at"]

        indexes = [
            models.Index(fields=["user"]),
            models.Index(fields=["date"]),
            models.Index(fields=["type"]),
            models.Index(fields=["user", "date"]),
            models.Index(fields=["user", "type", "date"]),
            models.Index(fields=["user", "chave_acesso"]),
            models.Index(fields=["user", "receipt_hash"]),
            models.Index(fields=["user", "pix_e2e_id"]),
            models.Index(fields=["user", "account"]),
            models.Index(fields=["user", "installment_group_id"]),
            models.Index(fields=["user", "recurring_rule"]),
            models.Index(fields=["user", "statement_fitid"]),
        ]

        constraints = [
            models.UniqueConstraint(
                fields=["user", "chave_acesso"],
                condition=Q(chave_acesso__isnull=False) & ~Q(chave_acesso=""),
                name="unique_user_nfce_chave_acesso",
            ),
            models.UniqueConstraint(
                fields=["user", "installment_group_id", "installment_number"],
                condition=Q(installment_group_id__isnull=False) & Q(installment_number__isnull=False),
                name="unique_user_installment_slot",
            ),
            models.UniqueConstraint(
                fields=["user", "recurring_rule", "date"],
                condition=Q(recurring_rule__isnull=False),
                name="unique_user_recurring_occurrence",
            ),
            models.UniqueConstraint(
                fields=["user", "statement_fitid"],
                condition=Q(statement_fitid__isnull=False) & ~Q(statement_fitid=""),
                name="unique_user_statement_fitid",
            ),
        ]

    def __str__(self):
        return f"{self.title} - {self.amount}"

    @property
    def is_income(self):
        return self.type == self.TYPE_INCOME

    @property
    def is_expense(self):
        return self.type == self.TYPE_EXPENSE


class Budget(models.Model):
    """Limite mensal de gastos definido pelo usuário por categoria."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="budgets",
    )
    category = models.CharField(max_length=60)
    monthly_limit = models.DecimalField(max_digits=12, decimal_places=2)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["category", "id"]
        indexes = [
            models.Index(fields=["user"]),
            models.Index(fields=["user", "category"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "category"],
                name="unique_user_budget_category",
            ),
        ]

    def __str__(self):
        return f"{self.category}: {self.monthly_limit} ({'ativo' if self.is_active else 'pausado'})"


class CategoryRule(models.Model):
    """Regra inteligente de auto-categorização e sugestão de conta aprendida ou manual."""

    MATCH_CONTAINS = "contains"
    MATCH_STARTS_WITH = "starts_with"
    MATCH_EXACT = "exact"

    MATCH_TYPE_CHOICES = (
        (MATCH_CONTAINS, "Contém"),
        (MATCH_STARTS_WITH, "Começa com"),
        (MATCH_EXACT, "Exato"),
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="category_rules",
    )
    pattern = models.CharField(max_length=120)
    normalized_pattern = models.CharField(max_length=120, db_index=True)
    match_type = models.CharField(
        max_length=20,
        choices=MATCH_TYPE_CHOICES,
        default=MATCH_CONTAINS,
    )
    category = models.CharField(max_length=60)
    account = models.ForeignKey(
        "transactions.Account",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="category_rules",
    )
    priority = models.IntegerField(default=10)
    hit_count = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-priority", "-hit_count", "id"]
        indexes = [
            models.Index(fields=["user", "is_active"]),
            models.Index(fields=["user", "normalized_pattern"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "normalized_pattern", "match_type"],
                name="unique_user_category_rule_pattern",
            ),
        ]

    def __str__(self):
        return f"{self.pattern} ({self.match_type}) -> {self.category}"

