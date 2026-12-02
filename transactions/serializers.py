from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone
from rest_framework import serializers

from .categories import CATEGORY_MAP, CATEGORY_SLUGS
from .models import Account, Budget, CategoryRule, RecurringTransaction, Transaction, compute_tributo_total
from .nfce_service import (
    extract_chave_acesso,
    normalize_cnpj,
    parse_br_decimal,
    parse_nfce_datetime,
)
from .phase2_service import detect_bank_hint, get_credit_card_invoice_range
from .phase3_service import compute_recurring_occurrences_in_month


class AccountSerializer(serializers.ModelSerializer):
    current_balance = serializers.SerializerMethodField()
    current_invoice_amount = serializers.SerializerMethodField()
    available_limit = serializers.SerializerMethodField()
    transaction_count = serializers.SerializerMethodField()

    class Meta:
        model = Account
        fields = (
            "id",
            "name",
            "type",
            "institution",
            "initial_balance",
            "current_balance",
            "credit_limit",
            "closing_day",
            "due_day",
            "current_invoice_amount",
            "available_limit",
            "color",
            "icon",
            "is_default",
            "transaction_count",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "current_balance",
            "current_invoice_amount",
            "available_limit",
            "transaction_count",
            "created_at",
            "updated_at",
        )

    def validate_name(self, value):
        cleaned = str(value or "").strip()
        if not cleaned:
            raise serializers.ValidationError("Informe o nome da conta ou cartão.")
        return cleaned[:100]

    def validate_closing_day(self, value):
        if value is not None and (value < 1 or value > 31):
            raise serializers.ValidationError("Dia de fechamento deve estar entre 1 e 31.")
        return value

    def validate_due_day(self, value):
        if value is not None and (value < 1 or value > 31):
            raise serializers.ValidationError("Dia de vencimento deve estar entre 1 e 31.")
        return value

    def validate_credit_limit(self, value):
        if value is not None and value < Decimal("0.00"):
            raise serializers.ValidationError("O limite do cartão não pode ser negativo.")
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)
        raw_inst = attrs.get("institution")
        if raw_inst:
            attrs["institution"] = detect_bank_hint(raw_inst) or str(raw_inst).strip().lower()[:80]
        elif self.instance is None or not self.instance.institution:
            detected = detect_bank_hint(attrs.get("name") or (self.instance.name if self.instance else ""))
            if detected:
                attrs["institution"] = detected
        return attrs

    def _compute_sums(self, obj: Account) -> tuple[Decimal, Decimal, int]:
        inc = getattr(obj, "_income_sum", None)
        exp = getattr(obj, "_expense_sum", None)
        cnt = getattr(obj, "_tx_count", None)
        if inc is not None and exp is not None and cnt is not None:
            return Decimal(inc or 0), Decimal(exp or 0), int(cnt or 0)
        from django.db.models import Count, Q

        agg = obj.transactions.aggregate(
            inc=Sum(
                "amount",
                filter=Q(type__in=[Transaction.TYPE_INCOME, Transaction.TYPE_ADJUSTMENT_CREDIT]),
            ),
            exp=Sum(
                "amount",
                filter=Q(type__in=[Transaction.TYPE_EXPENSE, Transaction.TYPE_ADJUSTMENT_DEBIT]),
            ),
            cnt=Count("id"),
        )
        return (
            Decimal(agg["inc"] or 0),
            Decimal(agg["exp"] or 0),
            int(agg["cnt"] or 0),
        )

    def get_current_balance(self, obj: Account) -> str:
        inc, exp, _ = self._compute_sums(obj)
        bal = (Decimal(obj.initial_balance or 0) + inc - exp).quantize(Decimal("0.01"))
        return f"{bal:.2f}"

    def get_current_invoice_amount(self, obj: Account) -> str:
        if obj.type != Account.TYPE_CREDIT_CARD:
            return "0.00"
        annotated_inv = getattr(obj, "_invoice_sum", None)
        if annotated_inv is not None:
            return f"{Decimal(annotated_inv or 0).quantize(Decimal('0.01')):.2f}"
        now = timezone.localdate()
        year = int(self.context.get("invoice_year") or now.year)
        month = int(self.context.get("invoice_month") or now.month)
        start_d, end_d = get_credit_card_invoice_range(year, month, obj.closing_day)
        from django.db.models import Q

        agg = obj.transactions.filter(
            date__gte=start_d,
            date__lte=end_d,
            type__in=[Transaction.TYPE_EXPENSE, Transaction.TYPE_ADJUSTMENT_DEBIT],
        ).aggregate(total=Sum("amount"))
        val = Decimal(agg["total"] or 0).quantize(Decimal("0.01"))
        return f"{val:.2f}"

    def get_available_limit(self, obj: Account) -> str | None:
        if obj.type != Account.TYPE_CREDIT_CARD or obj.credit_limit is None:
            return None
        invoice_val = Decimal(self.get_current_invoice_amount(obj))
        avail = (Decimal(obj.credit_limit) - invoice_val).quantize(Decimal("0.01"))
        return f"{avail:.2f}"

    def get_transaction_count(self, obj: Account) -> int:
        _, _, cnt = self._compute_sums(obj)
        return cnt


class FlexibleDateTimeField(serializers.DateTimeField):
    """Aceita ISO-8601 completo, YYYY-MM-DD ou formatos brasileiros DD/MM/YYYY."""

    def to_internal_value(self, value):
        if value in (None, ""):
            return None
        try:
            return super().to_internal_value(value)
        except serializers.ValidationError:
            dt, _ = parse_nfce_datetime(str(value))
            if dt is not None:
                return dt
            raise


class TransactionSerializer(serializers.ModelSerializer):
    category_detail = serializers.SerializerMethodField()
    account_detail = serializers.SerializerMethodField()
    has_receipt = serializers.SerializerMethodField()
    account = serializers.PrimaryKeyRelatedField(
        queryset=Account.objects.all(),
        required=False,
        allow_null=True,
    )
    installment_count = serializers.IntegerField(
        min_value=1,
        max_value=48,
        required=False,
        allow_null=True,
    )
    installment_number = serializers.IntegerField(
        min_value=1,
        max_value=48,
        required=False,
        allow_null=True,
    )
    installment_group_id = serializers.UUIDField(
        read_only=True,
        allow_null=True,
    )
    installment_amount_mode = serializers.ChoiceField(
        choices=("per_installment", "split_total"),
        required=False,
        default="per_installment",
        write_only=True,
    )
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    title = serializers.CharField(max_length=150, required=False, allow_blank=True)
    tax_amount = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        required=False,
        allow_null=True,
        write_only=True,
    )
    data_emissao = FlexibleDateTimeField(required=False, allow_null=True)
    emitente_cnpj = serializers.CharField(
        max_length=20,
        required=False,
        allow_null=True,
        allow_blank=True,
        default="",
    )
    forma_pagamento = serializers.CharField(
        max_length=80,
        required=False,
        allow_null=True,
        allow_blank=True,
        default="",
    )
    nfce_url = serializers.URLField(
        max_length=500,
        required=False,
        allow_null=True,
        allow_blank=True,
        default="",
    )
    chave_acesso = serializers.CharField(
        max_length=60,
        required=False,
        allow_null=True,
        allow_blank=True,
    )
    receipt_hash = serializers.CharField(
        max_length=64,
        required=False,
        allow_null=True,
        allow_blank=True,
    )
    pix_e2e_id = serializers.CharField(
        max_length=64,
        required=False,
        allow_null=True,
        allow_blank=True,
    )

    class Meta:
        model = Transaction
        fields = (
            "id",
            "title",
            "amount",
            "category",
            "category_fk",
            "category_detail",
            "type",
            "date",
            "description",
            "valor_total",
            "tributo_federal",
            "tributo_estadual",
            "tributo_municipal",
            "tributo_total",
            "emitente_nome",
            "emitente_cnpj",
            "data_emissao",
            "chave_acesso",
            "forma_pagamento",
            "itens",
            "nfce_url",
            "receipt_hash",
            "pix_e2e_id",
            "account",
            "account_detail",
            "installment_count",
            "installment_number",
            "installment_group_id",
            "installment_amount_mode",
            "recurring_rule",
            "statement_fitid",
            "has_receipt",
            "tax_amount",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "installment_group_id",
            "recurring_rule",
            "statement_fitid",
            "has_receipt",
            "created_at",
            "updated_at",
        )

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError(
                "O valor deve ser maior que zero."
            )
        return value

    def validate_valor_total(self, value):
        if value is not None and value <= 0:
            raise serializers.ValidationError(
                "O valor total deve ser maior que zero."
            )
        return value

    def _validate_non_negative_tax(self, value, label: str):
        if value is not None and value < 0:
            raise serializers.ValidationError(
                f"O {label} não pode ser negativo."
            )
        return value

    def validate_tributo_federal(self, value):
        return self._validate_non_negative_tax(value, "tributo federal")

    def validate_tributo_estadual(self, value):
        return self._validate_non_negative_tax(value, "tributo estadual")

    def validate_tributo_municipal(self, value):
        return self._validate_non_negative_tax(value, "tributo municipal")

    def validate_tributo_total(self, value):
        return self._validate_non_negative_tax(value, "total de tributos")

    def validate_emitente_cnpj(self, value):
        return normalize_cnpj(value)

    def validate_forma_pagamento(self, value):
        return str(value or "").strip()[:80]

    def validate_nfce_url(self, value):
        return str(value or "").strip()[:500]

    def validate_chave_acesso(self, value):
        if value is None:
            return None
        cleaned = str(value).strip()
        if not cleaned:
            return None
        extracted = extract_chave_acesso(cleaned)
        normalized = extracted or cleaned
        request = self.context.get("request")
        if request is not None and request.user and request.user.is_authenticated:
            qs = Transaction.objects.filter(
                user=request.user,
                chave_acesso=normalized,
            )
            if self.instance is not None:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    "Esta NFC-e já foi importada anteriormente."
                )
        return normalized

    def validate_receipt_hash(self, value):
        if value is None:
            return None
        cleaned = str(value).strip().lower()
        return cleaned or None

    def validate_pix_e2e_id(self, value):
        if value is None:
            return None
        cleaned = str(value).strip().upper()
        return cleaned or None

    def validate_itens(self, value):
        if value is None:
            return []
        if not isinstance(value, list):
            raise serializers.ValidationError("Os itens devem ser uma lista.")
        normalized = []
        for item in value:
            if not isinstance(item, dict):
                raise serializers.ValidationError("Cada item deve ser um objeto.")
            desc = str(item.get("descricao") or item.get("description") or "").strip()
            if not desc:
                continue
            normalized.append(
                {
                    "descricao": desc[:200],
                    "codigo": str(item.get("codigo") or "")[:40],
                    "quantidade": float(parse_br_decimal(item.get("quantidade") or 1)),
                    "unidade": str(item.get("unidade") or "UN")[:10],
                    "valor_unitario": float(parse_br_decimal(item.get("valor_unitario") or 0)),
                    "valor_total": float(parse_br_decimal(item.get("valor_total") or 0)),
                }
            )
        return normalized

    def validate_category(self, value):
        slug = (value or "").strip().lower()

        if not slug:
            return ""

        if slug not in CATEGORY_SLUGS:
            raise serializers.ValidationError("Categoria desconhecida.")

        return slug

    def validate_category_fk(self, value):
        if value is None:
            return value

        request = self.context.get("request")

        if request is not None and value.user_id != request.user.id:
            raise serializers.ValidationError("Categoria invalida.")

        return value

    def validate_account(self, value):
        if value is None:
            return None

        request = self.context.get("request")
        if request is not None and value.user_id != request.user.id:
            raise serializers.ValidationError("Conta ou cartão inválido.")
        return value

    def validate(self, attrs):
        attrs.pop("installment_amount_mode", None)
        tax_alias = attrs.pop("tax_amount", None)
        if tax_alias is not None and attrs.get("tributo_total") is None:
            attrs["tributo_total"] = tax_alias
        attrs = super().validate(attrs)

        amount = attrs.get("amount")
        valor_total = attrs.get("valor_total")

        if self.instance is None:
            if amount is None and valor_total is not None:
                attrs["amount"] = valor_total
            elif amount is not None and valor_total is None and (
                attrs.get("chave_acesso")
                or attrs.get("emitente_nome")
                or attrs.get("tributo_total")
                or attrs.get("tributo_federal")
                or attrs.get("tributo_estadual")
                or attrs.get("tributo_municipal")
            ):
                attrs["valor_total"] = amount
            elif amount is None and valor_total is None:
                raise serializers.ValidationError(
                    {"amount": ["Este campo é obrigatório."]}
                )

            if not (attrs.get("title") or "").strip():
                fallback_title = (attrs.get("emitente_nome") or "").strip()
                if fallback_title:
                    attrs["title"] = fallback_title[:150]
                else:
                    raise serializers.ValidationError(
                        {"title": ["Este campo é obrigatório."]}
                    )
        else:
            if valor_total is not None and amount is None:
                attrs["amount"] = valor_total
            elif amount is not None and valor_total is None and self.instance.valor_total is not None:
                attrs["valor_total"] = amount

        # Recalcula tributo_total de forma consistente sempre que campos fiscais forem enviados
        tax_keys = {
            "tributo_federal",
            "tributo_estadual",
            "tributo_municipal",
            "tributo_total",
        }
        if any(k in attrs for k in tax_keys):
            fed = attrs.get(
                "tributo_federal",
                self.instance.tributo_federal if self.instance else Decimal("0.00"),
            )
            est = attrs.get(
                "tributo_estadual",
                self.instance.tributo_estadual if self.instance else Decimal("0.00"),
            )
            mun = attrs.get(
                "tributo_municipal",
                self.instance.tributo_municipal if self.instance else Decimal("0.00"),
            )
            tot = attrs.get(
                "tributo_total",
                self.instance.tributo_total if self.instance else Decimal("0.00"),
            )
            effective_max = (
                attrs.get("valor_total")
                or attrs.get("amount")
                or (self.instance.valor_total if self.instance else None)
                or (self.instance.amount if self.instance else None)
            )
            attrs["tributo_total"] = compute_tributo_total(
                fed,
                est,
                mun,
                tot,
                max_amount=effective_max,
            )

        return attrs

    def create(self, validated_data):
        user = validated_data.get("user")
        self._sync_category_fk(validated_data, user)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        user = validated_data.get("user", instance.user)
        self._sync_category_fk(validated_data, user)
        return super().update(instance, validated_data)

    def _sync_category_fk(self, validated_data, user):
        """Mantem category_fk coerente com o slug de `category`.

        - Se `category` for informado, resolve para a categoria canonica do
          usuario (criando se necessario) e sobrescreve `category_fk`,
          garantindo consistencia interna do registro.
        - Se apenas `category_fk` for informado, mantém o valor validado.
        """
        slug = validated_data.get("category")

        if not slug:
            return

        name, icon, cat_type = CATEGORY_MAP[slug]

        from categories.models import Category

        category, _ = Category.objects.get_or_create(
            user=user,
            name=name,
            defaults={"icon": icon, "type": cat_type},
        )

        validated_data["category_fk"] = category

    def get_category_detail(self, obj):
        category = obj.category_fk

        if category is None:
            return None

        return {
            "id": category.id,
            "name": category.name,
            "icon": category.icon,
            "color": category.color,
            "type": category.type,
        }

    def get_account_detail(self, obj):
        account = getattr(obj, "account", None)
        if account is None:
            return None
        return {
            "id": account.id,
            "name": account.name,
            "type": account.type,
            "institution": account.institution,
            "color": account.color,
            "icon": account.icon,
            "closing_day": account.closing_day,
            "due_day": account.due_day,
        }

    def get_has_receipt(self, obj):
        annotated = getattr(obj, "_has_receipt", None)
        if annotated is not None:
            return bool(annotated)
        if "receipt_thumbnail" in obj.get_deferred_fields():
            return False
        return bool(obj.receipt_thumbnail)


class NfceExtractSerializer(serializers.Serializer):
    url = serializers.URLField(max_length=600, required=False, allow_blank=True)
    text = serializers.CharField(required=False, allow_blank=True)
    image_base64 = serializers.CharField(required=False, allow_blank=True)
    mime_type = serializers.CharField(max_length=60, required=False, default="image/jpeg")

    def validate(self, attrs):
        url = (attrs.get("url") or "").strip()
        text = (attrs.get("text") or "").strip()
        image_b64 = (attrs.get("image_base64") or "").strip()
        request = self.context.get("request")
        has_file = bool(
            request and (request.FILES.get("image") or request.FILES.get("file"))
        )
        if not any([url, text, image_b64, has_file]):
            raise serializers.ValidationError(
                "Informe a URL do QR Code, uma imagem do cupom ou o texto da NFC-e."
            )
        return attrs


class ImportReceiptSerializer(NfceExtractSerializer):
    auto_save = serializers.BooleanField(required=False, default=True)
    force_save = serializers.BooleanField(required=False, default=False)
    receipt_hash = serializers.CharField(max_length=64, required=False, allow_blank=True, default="")
    account = serializers.IntegerField(required=False, allow_null=True)
    installment_count = serializers.IntegerField(min_value=1, max_value=48, required=False, allow_null=True)


class VoiceParseSerializer(serializers.Serializer):
    audio_base64 = serializers.CharField(required=False, allow_blank=True)
    mime_type = serializers.CharField(max_length=80, required=False, default="audio/webm")
    text = serializers.CharField(max_length=2000, required=False, allow_blank=True)

    def validate(self, attrs):
        audio_b64 = (attrs.get("audio_base64") or "").strip()
        text = (attrs.get("text") or "").strip()
        request = self.context.get("request")
        has_file = bool(request and request.FILES.get("audio"))
        if not any([has_file, audio_b64, text]):
            raise serializers.ValidationError(
                "Envie um arquivo de áudio, audio_base64 ou texto para interpretação."
            )
        return attrs


class RecurringTransactionSerializer(serializers.ModelSerializer):
    account_detail = serializers.SerializerMethodField()
    materialized_in_month = serializers.SerializerMethodField()
    expected_dates = serializers.SerializerMethodField()
    account = serializers.PrimaryKeyRelatedField(
        queryset=Account.objects.all(),
        required=False,
        allow_null=True,
    )

    class Meta:
        model = RecurringTransaction
        fields = (
            "id",
            "title",
            "description",
            "amount",
            "type",
            "category",
            "account",
            "account_detail",
            "frequency",
            "due_day",
            "start_date",
            "end_date",
            "is_active",
            "auto_generate",
            "last_generated_date",
            "materialized_in_month",
            "expected_dates",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "last_generated_date",
            "materialized_in_month",
            "expected_dates",
            "created_at",
            "updated_at",
        )

    def validate_title(self, value):
        cleaned = str(value or "").strip()
        if not cleaned:
            raise serializers.ValidationError("Informe o título da recorrência.")
        return cleaned[:150]

    def validate_amount(self, value):
        if value <= Decimal("0.00"):
            raise serializers.ValidationError("O valor deve ser maior que zero.")
        return value

    def validate_due_day(self, value):
        if value < 1 or value > 31:
            raise serializers.ValidationError("O dia de vencimento deve estar entre 1 e 31.")
        return value

    def validate_category(self, value):
        slug = (value or "").strip().lower()
        if not slug:
            return "outros"
        if slug not in CATEGORY_SLUGS:
            raise serializers.ValidationError("Categoria desconhecida.")
        return slug

    def validate_account(self, value):
        if value is None:
            return None
        request = self.context.get("request")
        if request is not None and value.user_id != request.user.id:
            raise serializers.ValidationError("Conta ou cartão inválido.")
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)
        start = attrs.get("start_date") or (self.instance.start_date if self.instance else None)
        end = attrs.get("end_date") if "end_date" in attrs else (self.instance.end_date if self.instance else None)
        if start and end and end < start:
            raise serializers.ValidationError(
                {"end_date": ["A data de término não pode ser anterior à data de início."]}
            )
        return attrs

    def get_account_detail(self, obj: RecurringTransaction):
        acc = getattr(obj, "account", None)
        if acc is None:
            return None
        return {
            "id": acc.id,
            "name": acc.name,
            "type": acc.type,
            "institution": acc.institution,
            "color": acc.color,
        }

    def _target_ym(self) -> tuple[int, int]:
        now = timezone.localdate()
        return (
            int(self.context.get("target_year") or now.year),
            int(self.context.get("target_month") or now.month),
        )

    def get_expected_dates(self, obj: RecurringTransaction) -> list[str]:
        year, month = self._target_ym()
        return [d.isoformat() for d in compute_recurring_occurrences_in_month(obj, year, month)]

    def get_materialized_in_month(self, obj: RecurringTransaction) -> bool:
        year, month = self._target_ym()
        occs = compute_recurring_occurrences_in_month(obj, year, month)
        if not occs:
            return False
        existing_dates = set(
            Transaction.objects.filter(
                user=obj.user,
                recurring_rule=obj,
                date__in=occs,
            ).values_list("date", flat=True)
        )
        return all(d in existing_dates for d in occs)


class MaterializeRecurringSerializer(serializers.Serializer):
    month = serializers.RegexField(regex=r"^\d{4}-\d{2}$", required=False)
    rule_id = serializers.IntegerField(required=False, allow_null=True)
    rule_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
    )
    include_manual = serializers.BooleanField(required=False, default=True)


class ReconcileStatementSerializer(serializers.Serializer):
    content = serializers.CharField(required=False, allow_blank=True)
    filename = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    account = serializers.IntegerField(required=False, allow_null=True)
    auto_import = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        request = self.context.get("request")
        has_file = bool(request and (request.FILES.get("file") or request.FILES.get("statement")))
        content = (attrs.get("content") or "").strip()
        if not has_file and not content:
            raise serializers.ValidationError(
                "Envie um arquivo .ofx/.csv ou o conteúdo de texto do extrato."
            )
        return attrs


class ReconcileCommitSerializer(serializers.Serializer):
    account = serializers.IntegerField(required=False, allow_null=True)
    import_items = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        default=list,
    )
    confirm_links = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        default=list,
    )


class BudgetSerializer(serializers.ModelSerializer):
    class Meta:
        model = Budget
        fields = (
            "id",
            "user",
            "category",
            "monthly_limit",
            "is_active",
            "created_at",
            "updated_at",
        )
        read_only_fields = ("id", "user", "created_at", "updated_at")

    def validate_category(self, value: str) -> str:
        clean = (value or "").strip().lower()
        if clean not in CATEGORY_SLUGS or clean == "salario":
            raise serializers.ValidationError("Categoria inválida para orçamento de despesas.")
        return clean

    def validate_monthly_limit(self, value):
        if value is None or Decimal(str(value)) <= Decimal("0.00"):
            raise serializers.ValidationError("O limite mensal deve ser maior que zero.")
        return value

    def validate(self, attrs):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        category = attrs.get("category") or (self.instance.category if self.instance else None)
        if user and user.is_authenticated and category:
            qs = Budget.objects.filter(user=user, category=category)
            if self.instance is not None:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    {"category": ["Já existe um orçamento cadastrado para essa categoria."]}
                )
        return attrs


class CategoryRuleSerializer(serializers.ModelSerializer):
    account_name = serializers.SerializerMethodField()

    class Meta:
        model = CategoryRule
        fields = (
            "id",
            "pattern",
            "normalized_pattern",
            "match_type",
            "category",
            "account",
            "account_name",
            "priority",
            "hit_count",
            "is_active",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "normalized_pattern",
            "account_name",
            "hit_count",
            "created_at",
            "updated_at",
        )

    def get_account_name(self, obj: CategoryRule) -> str | None:
        return obj.account.name if obj.account else None

    def validate_pattern(self, value: str) -> str:
        from .phase5_service import normalize_rule_text

        cleaned = " ".join(str(value or "").split()).strip()
        if len(normalize_rule_text(cleaned)) < 2:
            raise serializers.ValidationError(
                "Informe um texto/estabelecimento com pelo menos 2 caracteres."
            )
        return cleaned[:120]

    def validate_category(self, value: str) -> str:
        clean = (value or "").strip().lower()
        if clean not in CATEGORY_SLUGS:
            raise serializers.ValidationError("Categoria inválida.")
        return clean

    def validate_account(self, value):
        request = self.context.get("request")
        if value is not None and request and request.user.is_authenticated:
            if value.user_id != request.user.id:
                raise serializers.ValidationError("Conta não pertence ao usuário autenticado.")
        return value

    def validate(self, attrs):
        from .phase5_service import normalize_rule_text

        request = self.context.get("request")
        user = getattr(request, "user", None)
        pattern = attrs.get("pattern") or (self.instance.pattern if self.instance else "")
        match_type = attrs.get("match_type") or (
            self.instance.match_type if self.instance else CategoryRule.MATCH_CONTAINS
        )
        norm_pat = normalize_rule_text(pattern)
        attrs["normalized_pattern"] = norm_pat

        if user and user.is_authenticated and norm_pat:
            qs = CategoryRule.objects.filter(
                user=user,
                normalized_pattern=norm_pat,
                match_type=match_type,
            )
            if self.instance is not None:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    {"pattern": ["Já existe uma regra com esse texto e tipo de correspondência."]}
                )
        return attrs


