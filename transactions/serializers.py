from decimal import Decimal

from rest_framework import serializers

from .categories import CATEGORY_MAP, CATEGORY_SLUGS
from .models import Transaction, compute_tributo_total
from .nfce_service import (
    extract_chave_acesso,
    normalize_cnpj,
    parse_br_decimal,
    parse_nfce_datetime,
)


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
    has_receipt = serializers.SerializerMethodField()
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
            "has_receipt",
            "tax_amount",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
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

    def validate(self, attrs):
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


class VoiceParseSerializer(serializers.Serializer):
    audio_base64 = serializers.CharField(required=False, allow_blank=True)
    mime_type = serializers.CharField(max_length=80, required=False, default="audio/webm")
    text = serializers.CharField(max_length=1000, required=False, allow_blank=True)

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
