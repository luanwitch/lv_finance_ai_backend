from datetime import datetime
import base64
from decimal import Decimal
import re
import unicodedata

from django.db import IntegrityError, transaction
from django.db.models import BooleanField, Case, Count, Q, Sum, Value, When
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from gamification.services import (
    EVENT_TRANSACTION_CREATED,
    handle_event,
)

from .models import Account, Budget, CategoryRule, RecurringTransaction, Transaction
from .nfce_service import (
    NfceExtractionError,
    NfceRateLimitError,
    build_receipt_thumbnail,
    compute_receipt_hash,
    extract_nfce_from_url,
    extract_nfce_with_ai,
    extract_pix_e2e_id,
)
from .phase2_service import (
    create_installment_series,
    get_credit_card_invoice_range,
    match_user_account_for_receipt,
)
from .phase3_service import (
    StatementParseError,
    commit_statement_reconciliation,
    get_recurring_summary_for_user,
    materialize_recurring_for_user,
    parse_statement_file,
    reconcile_statement_entries,
)
from .phase4_service import (
    evaluate_budget_alert_for_transaction,
    get_weekly_summary_for_user,
    resolve_reference_date,
)
from .phase5_service import (
    apply_category_rule_to_fields,
    get_cashflow_projection_for_user,
    learn_category_rule_from_transaction,
    serialize_rule_summary,
)
from .serializers import (
    AccountSerializer,
    BudgetSerializer,
    CategoryRuleSerializer,
    ImportReceiptSerializer,
    MaterializeRecurringSerializer,
    NfceExtractSerializer,
    ReconcileCommitSerializer,
    ReconcileStatementSerializer,
    RecurringTransactionSerializer,
    TransactionSerializer,
    VoiceParseSerializer,
)
from .voice_service import (
    VoiceExtractionError,
    extract_transaction_from_voice,
)


def _normalize_merchant_name(name: str | None) -> str:
    raw = unicodedata.normalize("NFKD", (name or "").strip())
    ascii_folded = "".join(ch for ch in raw if not unicodedata.combining(ch))
    return " ".join(ascii_folded.lower().split())


def _normalize_receipt_hash(value: str | None) -> str | None:
    cleaned = (value or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", cleaned):
        return cleaned
    return None


def _strip_receipt_description_merchant(description: str | None) -> str:
    normalized = _normalize_merchant_name(description)
    if normalized.startswith("nfc-e · "):
        normalized = normalized[len("nfc-e · "):].strip()
    elif normalized.startswith("nfc-e "):
        normalized = normalized[len("nfc-e "):].strip()
    elif normalized.startswith("comprovante · "):
        normalized = normalized[len("comprovante · "):].strip()
    if normalized.endswith(")") and " (" in normalized:
        normalized = normalized.rsplit(" (", 1)[0].strip()
    return normalized


def _find_existing_by_receipt_hash(user, hashes: set[str]):
    if not hashes:
        return None
    return (
        Transaction.objects.filter(user=user, receipt_hash__in=hashes)
        .select_related("category_fk")
        .first()
    )


def _find_existing_receipt_duplicate(
    user, extracted: dict
) -> tuple[Transaction | None, str, str]:
    """Camada 3: detecta duplicidade por chave NFC-e, ID E2E PIX ou valor + data + emitente."""
    chave = (extracted.get("chave_acesso") or "").strip()
    if chave:
        existing_key = (
            Transaction.objects.filter(user=user, chave_acesso=chave)
            .select_related("category_fk")
            .first()
        )
        if existing_key is not None:
            return existing_key, "Esta NFC-e já foi importada anteriormente.", "semantic_key"

    pix_e2e_id = extract_pix_e2e_id(
        str(extracted.get("pix_e2e_id") or extracted.get("e2e_id") or "")
    )
    if pix_e2e_id:
        existing_e2e = (
            Transaction.objects.filter(user=user, pix_e2e_id=pix_e2e_id)
            .select_related("category_fk")
            .first()
        )
        if existing_e2e is not None:
            return (
                existing_e2e,
                "Este comprovante PIX (ID E2E) já foi importado anteriormente.",
                "semantic_e2e",
            )

    emitente = _normalize_merchant_name(extracted.get("emitente_nome"))
    tx_date = (extracted.get("date") or "").strip()
    try:
        valor_dec = Decimal(str(extracted.get("valor_total") or "0.00")).quantize(
            Decimal("0.01")
        )
    except Exception:
        valor_dec = Decimal("0.00")

    if emitente and tx_date and valor_dec > Decimal("0.00"):
        tx_type = (
            extracted.get("type")
            if extracted.get("type") in {Transaction.TYPE_EXPENSE, Transaction.TYPE_INCOME}
            else Transaction.TYPE_EXPENSE
        )
        receipt_origin_q = (
            Q(receipt_hash__isnull=False)
            | ~Q(emitente_nome="")
            | Q(chave_acesso__isnull=False)
            | Q(pix_e2e_id__isnull=False)
            | ~Q(nfce_url="")
            | Q(description__istartswith="NFC-e")
            | Q(description__istartswith="Comprovante")
        )
        candidates = (
            Transaction.objects.filter(
                user=user,
                type=tx_type,
                date=tx_date,
                amount=valor_dec,
            )
            .filter(receipt_origin_q)
            .select_related("category_fk")
        )
        for existing in candidates:
            existing_emitente = _normalize_merchant_name(existing.emitente_nome)
            existing_title = _normalize_merchant_name(existing.title)
            existing_desc_raw = _normalize_merchant_name(existing.description)
            existing_desc_clean = _strip_receipt_description_merchant(existing.description)
            if (
                emitente == existing_emitente
                or emitente == existing_title
                or emitente == existing_desc_clean
                or (len(emitente) >= 4 and (
                    emitente in existing_desc_raw
                    or emitente in existing_emitente
                    or emitente in existing_title
                ))
            ):
                return (
                    existing,
                    "Lançamento semelhante já registrado (mesmo valor, data e estabelecimento).",
                    "semantic_fields",
                )

    return None, "", ""


def _decode_receipt_image_from_request(request, data: dict) -> tuple[bytes | None, str]:
    image_b64 = (
        data.get("image_base64")
        or data.get("receipt_image_base64")
        or data.get("receipt_thumbnail_base64")
        or ""
    ).strip()
    mime_type = (data.get("mime_type") or "image/jpeg").strip()
    uploaded = request.FILES.get("image") or request.FILES.get("file")

    image_bytes: bytes | None = None
    if uploaded is not None:
        image_bytes = uploaded.read()
        mime_type = getattr(uploaded, "content_type", "") or mime_type
    elif image_b64:
        if image_b64.startswith("data:") and "," in image_b64:
            header, raw_b64 = image_b64.split(",", 1)
            if ";" in header:
                mime_type = header[5:].split(";", 1)[0] or mime_type
        else:
            raw_b64 = image_b64
        try:
            image_bytes = base64.b64decode(raw_b64, validate=True)
        except Exception as exc:
            raise NfceExtractionError("Imagem em base64 inválida.") from exc
    return image_bytes, mime_type


def _prepare_receipt_input(request, data) -> dict:
    url = (data.get("url") or "").strip()
    text = (data.get("text") or "").strip()
    image_bytes, mime_type = _decode_receipt_image_from_request(request, data)

    upload_hash = compute_receipt_hash(image_bytes)
    client_hash = _normalize_receipt_hash(data.get("receipt_hash"))
    hashes_to_check = {h for h in (upload_hash, client_hash) if h}
    stored_hash = client_hash or upload_hash

    return {
        "url": url,
        "text": text,
        "image_bytes": image_bytes,
        "mime_type": mime_type,
        "upload_hash": upload_hash,
        "client_hash": client_hash,
        "hashes_to_check": hashes_to_check,
        "stored_hash": stored_hash,
    }


def _extract_receipt_payload_from_prepared(prepared: dict) -> dict:
    if prepared["url"]:
        return extract_nfce_from_url(prepared["url"])
    if prepared["image_bytes"] is not None:
        return extract_nfce_with_ai(
            image_bytes=prepared["image_bytes"],
            mime_type=prepared["mime_type"],
        )
    return extract_nfce_with_ai(text=prepared["text"])


def _extract_receipt_payload(request, data) -> dict:
    prepared = _prepare_receipt_input(request, data)
    return _extract_receipt_payload_from_prepared(prepared)


class AccountViewSet(viewsets.ModelViewSet):
    """CRUD de contas, carteiras e cartões de crédito do usuário autenticado."""

    serializer_class = AccountSerializer
    permission_classes = [IsAuthenticated]

    def _resolve_target_month(self) -> tuple[int, int]:
        now = timezone.localdate()
        month_param = (self.request.query_params.get("month") or "").strip()
        if month_param:
            try:
                parsed = datetime.strptime(month_param, "%Y-%m")
                return parsed.year, parsed.month
            except ValueError:
                pass
        return now.year, now.month

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        year, month = self._resolve_target_month()
        ctx["invoice_year"] = year
        ctx["invoice_month"] = month
        return ctx

    def get_queryset(self):
        return (
            Account.objects.filter(user=self.request.user)
            .annotate(
                _income_sum=Sum(
                    "transactions__amount",
                    filter=Q(
                        transactions__type__in=[
                            Transaction.TYPE_INCOME,
                            Transaction.TYPE_ADJUSTMENT_CREDIT,
                        ]
                    ),
                ),
                _expense_sum=Sum(
                    "transactions__amount",
                    filter=Q(
                        transactions__type__in=[
                            Transaction.TYPE_EXPENSE,
                            Transaction.TYPE_ADJUSTMENT_DEBIT,
                        ]
                    ),
                ),
                _tx_count=Count("transactions__id"),
            )
        )

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class TransactionViewSet(viewsets.ModelViewSet):

    serializer_class = TransactionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = (
            Transaction.objects
            .filter(user=self.request.user)
            .select_related("category_fk", "account")
            .defer("receipt_thumbnail")
            .annotate(
                _has_receipt=Case(
                    When(
                        Q(receipt_thumbnail__isnull=False) & ~Q(receipt_thumbnail=b""),
                        then=Value(True),
                    ),
                    default=Value(False),
                    output_field=BooleanField(),
                )
            )
        )
        params = getattr(self.request, "query_params", {})
        tx_type = (params.get("type") or "").strip()
        category = (params.get("category") or "").strip()
        start_date = (params.get("start_date") or "").strip()
        end_date = (params.get("end_date") or "").strip()
        account_param = (params.get("account") or "").strip()
        invoice_month_param = (params.get("invoice_month") or "").strip()
        installment_group_param = (params.get("installment_group_id") or "").strip()

        if tx_type:
            qs = qs.filter(type=tx_type)
        if category:
            qs = qs.filter(category=category)
        if start_date:
            qs = qs.filter(date__gte=start_date)
        if end_date:
            qs = qs.filter(date__lte=end_date)

        selected_account = None
        if account_param == "none":
            qs = qs.filter(account__isnull=True)
        elif account_param.isdigit():
            selected_account = Account.objects.filter(
                user=self.request.user, pk=int(account_param)
            ).first()
            qs = qs.filter(account_id=int(account_param))

        if installment_group_param:
            qs = qs.filter(installment_group_id=installment_group_param)

        if invoice_month_param:
            try:
                parsed_inv = datetime.strptime(invoice_month_param, "%Y-%m")
                if (
                    selected_account is not None
                    and selected_account.type == Account.TYPE_CREDIT_CARD
                    and selected_account.closing_day
                ):
                    inv_start, inv_end = get_credit_card_invoice_range(
                        parsed_inv.year,
                        parsed_inv.month,
                        selected_account.closing_day,
                    )
                    qs = qs.filter(date__gte=inv_start, date__lte=inv_end)
                else:
                    qs = qs.filter(date__year=parsed_inv.year, date__month=parsed_inv.month)
            except ValueError:
                pass
        return qs

    def perform_create(self, serializer):
        amount_mode = str(
            self.request.data.get("installment_amount_mode") or "per_installment"
        ).strip()
        with transaction.atomic():
            instance = serializer.save(user=self.request.user)
            inst_count = instance.installment_count or 1
            if inst_count > 1:
                create_installment_series(
                    first_instance=instance,
                    installment_count=inst_count,
                    installment_number=instance.installment_number or 1,
                    amount_mode=amount_mode,
                )

        handle_event(
            EVENT_TRANSACTION_CREATED,
            self.request.user,
            instance,
        )
        return instance

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        instance = self.perform_create(serializer)
        data = dict(self.get_serializer(instance).data)
        budget_alert = evaluate_budget_alert_for_transaction(request.user, instance)
        if budget_alert is not None:
            data["budget_alert"] = budget_alert
        headers = self.get_success_headers(data)
        return Response(data, status=status.HTTP_201_CREATED, headers=headers)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        prev_category = instance.category
        prev_account_id = instance.account_id

        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        updated = serializer.instance

        data = dict(serializer.data)
        learned_rule = learn_category_rule_from_transaction(
            request.user,
            updated,
            category_changed=(updated.category != prev_category),
            account_changed=(
                updated.account_id != prev_account_id and updated.account_id is not None
            ),
        )
        if learned_rule is not None:
            data["learned_rule"] = learned_rule
        return Response(data)

    def perform_destroy(self, instance):
        scope = (self.request.query_params.get("scope") or "").strip().lower()
        if scope == "group" and instance.installment_group_id:
            Transaction.objects.filter(
                user=self.request.user,
                installment_group_id=instance.installment_group_id,
            ).delete()
            return
        instance.delete()

    @action(
        detail=False,
        methods=["get"],
        url_path="summary"
    )
    def summary(self, request):

        transactions = self.get_queryset()

        month_param = (request.query_params.get("month") or "").strip()
        if month_param:
            try:
                parsed_month = datetime.strptime(month_param, "%Y-%m")
                transactions = transactions.filter(
                    date__year=parsed_month.year,
                    date__month=parsed_month.month,
                )
            except ValueError:
                pass

        now = timezone.localdate()
        agg = transactions.aggregate(
            total_income=Sum(
                "amount",
                filter=Q(type__in=[Transaction.TYPE_INCOME, Transaction.TYPE_ADJUSTMENT_CREDIT]),
            ),
            total_expense=Sum(
                "amount",
                filter=Q(type__in=[Transaction.TYPE_EXPENSE, Transaction.TYPE_ADJUSTMENT_DEBIT]),
            ),
            agg_tributo_federal=Sum("tributo_federal"),
            agg_tributo_estadual=Sum("tributo_estadual"),
            agg_tributo_municipal=Sum("tributo_municipal"),
            agg_tributo_total=Sum("tributo_total"),
            month_tributo_total=Sum(
                "tributo_total",
                filter=Q(date__year=now.year, date__month=now.month),
            ),
            nfce_count=Count(
                "id",
                filter=Q(tributo_total__gt=Decimal("0.00"))
                | (Q(chave_acesso__isnull=False) & ~Q(chave_acesso="")),
            ),
            total_count=Count("id"),
        )

        total_income = agg["total_income"] or Decimal("0.00")
        total_expense = agg["total_expense"] or Decimal("0.00")
        balance = total_income - total_expense

        # Cheque especial isolado 100% como metadado informativo
        overdraft_param = request.query_params.get("overdraft_limit", "0.00")
        try:
            overdraft_limit = Decimal(str(overdraft_param)).quantize(Decimal("0.01"))
        except Exception:
            overdraft_limit = Decimal("0.00")

        total_liquidity_with_limit = balance + overdraft_limit

        return Response({
            "balance": balance,
            "book_balance": balance,
            "income": total_income,
            "expense": total_expense,
            "tributo_federal": agg["agg_tributo_federal"] or Decimal("0.00"),
            "tributo_estadual": agg["agg_tributo_estadual"] or Decimal("0.00"),
            "tributo_municipal": agg["agg_tributo_municipal"] or Decimal("0.00"),
            "tributo_total": agg["agg_tributo_total"] or Decimal("0.00"),
            "month_tributo_total": agg["month_tributo_total"] or Decimal("0.00"),
            "nfce_count": agg["nfce_count"] or 0,
            "available_credit": overdraft_limit,
            "total_liquidity_with_limit": total_liquidity_with_limit,
            "transactions": agg["total_count"] or 0,
        })

    @action(detail=False, methods=["get"], url_path="weekly-summary")
    def weekly_summary(self, request):
        """GET /api/transactions/transactions/weekly-summary/?date=YYYY-MM-DD|month=YYYY-MM"""
        date_param = (request.query_params.get("date") or "").strip()
        month_param = (request.query_params.get("month") or "").strip()
        ref_date = resolve_reference_date(date_param=date_param, month_param=month_param)
        return Response(get_weekly_summary_for_user(request.user, reference_date=ref_date))

    @action(detail=False, methods=["get"], url_path="cashflow-projection")
    def cashflow_projection(self, request):
        """GET /api/transactions/transactions/cashflow-projection/?days=30|60|90"""
        raw_days = (request.query_params.get("days") or "30").strip()
        try:
            days = int(raw_days)
        except ValueError:
            days = 30
        if days not in (30, 60, 90):
            return Response(
                {"detail": "Parâmetro 'days' deve ser 30, 60 ou 90."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        date_param = (request.query_params.get("date") or "").strip()
        ref_date = resolve_reference_date(date_param=date_param)
        return Response(
            get_cashflow_projection_for_user(
                request.user,
                days=days,
                reference_date=ref_date,
            )
        )

    @action(detail=True, methods=["get"], url_path="receipt")
    def receipt(self, request, pk=None):
        """Retorna a miniatura comprimida do comprovante vinculada ao lançamento."""
        obj = (
            Transaction.objects.filter(user=request.user, pk=pk)
            .only("id", "title", "receipt_thumbnail", "receipt_mime_type")
            .first()
        )
        if obj is None or not obj.receipt_thumbnail:
            return Response(
                {"detail": "Nenhum comprovante anexado a este lançamento."},
                status=status.HTTP_404_NOT_FOUND,
            )

        raw_bytes = bytes(obj.receipt_thumbnail)
        mime_type = obj.receipt_mime_type or "image/webp"

        if request.query_params.get("raw") in {"1", "true", "yes"} or request.query_params.get(
            "download"
        ) in {"1", "true", "yes"}:
            resp = HttpResponse(raw_bytes, content_type=mime_type)
            resp["Cache-Control"] = "private, max-age=3600"
            if request.query_params.get("download") in {"1", "true", "yes"}:
                ext = "webp" if "webp" in mime_type else "jpg"
                resp["Content-Disposition"] = f'attachment; filename="comprovante-{obj.id}.{ext}"'
            return resp

        encoded = base64.b64encode(raw_bytes).decode("ascii")
        return Response(
            {
                "id": obj.id,
                "mime_type": mime_type,
                "image_base64": encoded,
                "data_url": f"data:{mime_type};base64,{encoded}",
                "size_bytes": len(raw_bytes),
            },
            headers={"Cache-Control": "private, max-age=3600"},
        )


class ReceiptImportBurstThrottle(UserRateThrottle):
    """Permite lotes de 30-60+ comprovantes sem bloqueio, evitando rajadas abusivas."""

    scope = "receipt_import_burst"


class ReceiptImportHourlyThrottle(UserRateThrottle):
    """Teto horário amplo para múltiplos lotes autenticados de comprovantes."""

    scope = "receipt_import"


class NfceExtractAPIView(APIView):
    """Extrai dados fiscais (total, tributos IBPT, emitente e itens) de URL SEFAZ, texto ou imagem."""

    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    throttle_classes = [ReceiptImportBurstThrottle, ReceiptImportHourlyThrottle]

    def post(self, request):
        serializer = NfceExtractSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)

        try:
            extracted = _extract_receipt_payload(request, serializer.validated_data)
        except NfceRateLimitError as exc:
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
            payload = {"detail": str(exc), "code": "rate_limit_exceeded"}
            if exc.retry_after:
                payload["retry_after"] = exc.retry_after
            return Response(
                payload,
                status=status.HTTP_429_TOO_MANY_REQUESTS,
                headers=headers,
            )
        except NfceExtractionError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        existing_tx, duplicate_reason, _ = _find_existing_receipt_duplicate(
            request.user,
            extracted,
        )
        extracted["already_imported"] = existing_tx is not None
        if duplicate_reason:
            extracted["duplicate_reason"] = duplicate_reason
        if existing_tx is not None:
            extracted["existing_transaction"] = TransactionSerializer(
                existing_tx, context={"request": request}
            ).data

        matched_acc, match_reason = match_user_account_for_receipt(request.user, extracted)
        if matched_acc is not None:
            extracted["suggested_account_id"] = matched_acc.id
            extracted["suggested_account_name"] = matched_acc.name
            extracted["suggested_account_reason"] = match_reason

        # Regras inteligentes de auto-categorização (antes de confiar no palpite da IA)
        item_descs = " ".join(
            str(it.get("descricao") or "")
            for it in (extracted.get("itens") or [])
            if isinstance(it, dict)
        )
        rule_cat, rule_acc_id, matched_rule = apply_category_rule_to_fields(
            request.user,
            texts=[
                extracted.get("emitente_nome"),
                extracted.get("nfce_url"),
                item_descs,
            ],
            tx_type=extracted.get("type"),
            current_category=extracted.get("category") or "outros",
            current_account_id=matched_acc.id if matched_acc else None,
            increment_hit=False,
        )
        if matched_rule is not None:
            extracted["category"] = rule_cat
            extracted["applied_rule"] = serialize_rule_summary(matched_rule)
            if matched_acc is None and rule_acc_id is not None:
                rule_acc = Account.objects.filter(user=request.user, pk=rule_acc_id).first()
                if rule_acc is not None:
                    matched_acc = rule_acc
                    match_reason = f"Regra '{matched_rule.pattern}'"
                    extracted["suggested_account_id"] = rule_acc.id
                    extracted["suggested_account_name"] = rule_acc.name
                    extracted["suggested_account_reason"] = match_reason
        return Response(extracted, status=status.HTTP_200_OK)


class NfceImportAPIView(APIView):
    """Persiste uma NFC-e extraída como despesa vinculada ao usuário autenticado."""

    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    throttle_classes = [ReceiptImportBurstThrottle, ReceiptImportHourlyThrottle]

    def post(self, request):
        payload = (
            request.data.dict()
            if hasattr(request.data, "dict")
            else dict(request.data)
        )
        try:
            image_bytes, _ = _decode_receipt_image_from_request(request, payload)
        except NfceExtractionError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        amount_mode = str(payload.pop("installment_amount_mode", "split_total") or "split_total")
        force_save = str(payload.pop("force_save", "") or "").strip().lower() in {"1", "true", "yes"}
        apply_rules = str(payload.pop("apply_category_rules", "") or "").strip().lower() in {"1", "true", "yes"}
        check_duplicates = str(payload.pop("check_duplicates", "") or "").strip().lower() in {"1", "true", "yes"}

        for helper_key in (
            "image",
            "file",
            "image_base64",
            "receipt_image_base64",
            "receipt_thumbnail_base64",
            "mime_type",
        ):
            payload.pop(helper_key, None)

        raw_type = str(payload.get("type") or "").strip().lower()
        if raw_type not in {Transaction.TYPE_EXPENSE, Transaction.TYPE_INCOME}:
            payload["type"] = Transaction.TYPE_EXPENSE
        if not payload.get("title") and payload.get("emitente_nome"):
            payload["title"] = str(payload["emitente_nome"])[:150]
        if not payload.get("description") and payload.get("emitente_nome"):
            pag = payload.get("forma_pagamento")
            prefix = "Comprovante" if payload["type"] == Transaction.TYPE_INCOME else "NFC-e"
            payload["description"] = (
                f"{prefix} · {payload['emitente_nome']}"
                + (f" ({pag})" if pag else "")
            )

        # Camada 2 & 3: Proteção contra duplicidade em importação direta (incluindo OCR local-first)
        req_hash = (str(payload.get("receipt_hash") or "").strip().lower()[:64])
        if not force_save and req_hash:
            existing_hash = _find_existing_by_receipt_hash(request.user, {req_hash})
            if existing_hash is not None:
                dup_msg = "Este comprovante/print já foi importado anteriormente."
                return Response(
                    {
                        "code": "duplicate_receipt",
                        "detail": dup_msg,
                        "already_imported": True,
                        "duplicate_reason": dup_msg,
                        "duplicate_layer": "image_hash",
                        "existing_transaction": TransactionSerializer(
                            existing_hash, context={"request": request}
                        ).data,
                    },
                    status=status.HTTP_409_CONFLICT,
                )

        if check_duplicates and not force_save:
            dup_stub = {
                "type": payload["type"],
                "chave_acesso": payload.get("chave_acesso"),
                "pix_e2e_id": payload.get("pix_e2e_id"),
                "emitente_nome": payload.get("emitente_nome") or payload.get("title"),
                "valor_total": payload.get("valor_total") or payload.get("amount"),
                "date": payload.get("date"),
            }
            existing_dup, dup_reason, dup_layer = _find_existing_receipt_duplicate(
                request.user, dup_stub
            )
            if existing_dup is not None:
                return Response(
                    {
                        "code": "duplicate_receipt",
                        "detail": dup_reason,
                        "already_imported": True,
                        "duplicate_reason": dup_reason,
                        "duplicate_layer": dup_layer,
                        "existing_transaction": TransactionSerializer(
                            existing_dup, context={"request": request}
                        ).data,
                    },
                    status=status.HTTP_409_CONFLICT,
                )

        matched_rule = None
        if apply_rules or not payload.get("category") or payload.get("category") == "outros":
            cur_acc = payload.get("account")
            try:
                cur_acc_id = int(cur_acc) if cur_acc not in (None, "") else None
            except (TypeError, ValueError):
                cur_acc_id = None
            rule_cat, rule_acc_id, matched_rule = apply_category_rule_to_fields(
                request.user,
                texts=[
                    payload.get("emitente_nome"),
                    payload.get("title"),
                    payload.get("nfce_url"),
                ],
                tx_type=payload["type"],
                current_category=str(payload.get("category") or "outros"),
                current_account_id=cur_acc_id,
                increment_hit=True,
            )
            if matched_rule is not None:
                payload["category"] = rule_cat
                if cur_acc_id is None and rule_acc_id is not None:
                    payload["account"] = rule_acc_id

        thumb_bytes, thumb_mime = build_receipt_thumbnail(image_bytes)

        serializer = TransactionSerializer(
            data=payload,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        save_kwargs = {"user": request.user}
        if thumb_bytes:
            save_kwargs["receipt_thumbnail"] = thumb_bytes
            save_kwargs["receipt_mime_type"] = thumb_mime

        try:
            with transaction.atomic():
                instance = serializer.save(**save_kwargs)
                inst_count = instance.installment_count or 1
                if inst_count > 1:
                    create_installment_series(
                        first_instance=instance,
                        installment_count=inst_count,
                        installment_number=instance.installment_number or 1,
                        amount_mode=amount_mode,
                    )
        except IntegrityError:
            dup_msg = "Esta NFC-e já foi importada anteriormente."
            return Response(
                {
                    "code": "duplicate_receipt",
                    "detail": dup_msg,
                    "already_imported": True,
                    "duplicate_reason": dup_msg,
                    "duplicate_layer": "semantic_key",
                },
                status=status.HTTP_409_CONFLICT,
            )

        handle_event(EVENT_TRANSACTION_CREATED, request.user, instance)
        data = dict(TransactionSerializer(instance, context={"request": request}).data)
        budget_alert = evaluate_budget_alert_for_transaction(request.user, instance)
        if budget_alert is not None:
            data["budget_alert"] = budget_alert
        if matched_rule is not None:
            data["applied_rule"] = serialize_rule_summary(matched_rule)
        return Response(data, status=status.HTTP_201_CREATED)


class ImportReceiptAPIView(APIView):
    """POST /api/transactions/import-receipt/

    Recebe foto/print (multipart/form-data ou base64), URL SEFAZ ou texto,
    extrai valor total e tributos via IA multimodal/SEFAZ e salva direto quando
    `auto_save=True` e `confidence=='high'`, ou devolve prévia editável caso contrário.
    """

    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    throttle_classes = [ReceiptImportBurstThrottle, ReceiptImportHourlyThrottle]

    def post(self, request):
        serializer = ImportReceiptSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        auto_save = bool(serializer.validated_data.get("auto_save", True))
        force_save = bool(serializer.validated_data.get("force_save", False))

        try:
            prepared = _prepare_receipt_input(request, serializer.validated_data)
        except NfceExtractionError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        # Camada 2: Bloqueia antes da IA se o SHA-256 exato da imagem já foi importado
        if not force_save and prepared["hashes_to_check"]:
            existing_hash_tx = _find_existing_by_receipt_hash(
                request.user,
                prepared["hashes_to_check"],
            )
            if existing_hash_tx is not None:
                dup_msg = "Este comprovante/print já foi importado anteriormente."
                return Response(
                    {
                        "code": "duplicate_receipt",
                        "detail": dup_msg,
                        "saved": False,
                        "already_imported": True,
                        "duplicate_reason": dup_msg,
                        "duplicate_layer": "image_hash",
                        "receipt_hash": prepared["stored_hash"],
                        "existing_transaction": TransactionSerializer(
                            existing_hash_tx,
                            context={"request": request},
                        ).data,
                        "extracted": None,
                        "transaction": None,
                    },
                    status=status.HTTP_409_CONFLICT,
                )

        try:
            extracted = _extract_receipt_payload_from_prepared(prepared)
        except NfceRateLimitError as exc:
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
            payload = {"detail": str(exc), "code": "rate_limit_exceeded"}
            if exc.retry_after:
                payload["retry_after"] = exc.retry_after
            return Response(
                payload,
                status=status.HTTP_429_TOO_MANY_REQUESTS,
                headers=headers,
            )
        except NfceExtractionError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        if prepared["stored_hash"]:
            extracted["receipt_hash"] = prepared["stored_hash"]

        matched_acc, match_reason = match_user_account_for_receipt(request.user, extracted)
        explicit_account_id = serializer.validated_data.get("account")
        resolved_account = None
        if explicit_account_id is not None:
            resolved_account = Account.objects.filter(
                user=request.user, pk=explicit_account_id
            ).first()
        elif matched_acc is not None:
            resolved_account = matched_acc

        if matched_acc is not None:
            extracted["suggested_account_id"] = matched_acc.id
            extracted["suggested_account_name"] = matched_acc.name
            extracted["suggested_account_reason"] = match_reason

        # Regras inteligentes de auto-categorização (antes de confiar no palpite da IA)
        item_descs = " ".join(
            str(it.get("descricao") or "")
            for it in (extracted.get("itens") or [])
            if isinstance(it, dict)
        )
        rule_cat, rule_acc_id, matched_rule = apply_category_rule_to_fields(
            request.user,
            texts=[
                extracted.get("emitente_nome"),
                extracted.get("nfce_url"),
                item_descs,
            ],
            tx_type=extracted.get("type"),
            current_category=extracted.get("category") or "outros",
            current_account_id=resolved_account.id if resolved_account else None,
            increment_hit=False,
        )
        if matched_rule is not None:
            extracted["category"] = rule_cat
            if resolved_account is None and rule_acc_id is not None:
                rule_acc = Account.objects.filter(user=request.user, pk=rule_acc_id).first()
                if rule_acc is not None:
                    resolved_account = rule_acc
                    matched_acc = rule_acc
                    match_reason = f"Regra '{matched_rule.pattern}'"
                    extracted["suggested_account_id"] = rule_acc.id
                    extracted["suggested_account_name"] = rule_acc.name
                    extracted["suggested_account_reason"] = match_reason

        chave = extracted.get("chave_acesso")
        pix_e2e_id = extracted.get("pix_e2e_id")
        existing_tx, duplicate_reason, duplicate_layer = _find_existing_receipt_duplicate(
            request.user,
            extracted,
        )
        already_imported = existing_tx is not None
        extracted["already_imported"] = already_imported
        if duplicate_reason:
            extracted["duplicate_reason"] = duplicate_reason

        confidence = extracted.get("confidence", "low")

        # Camada 3: Duplicidade semântica pós-extração (chave NFC-e, E2E PIX ou valor+data+emitente)
        if already_imported and not force_save:
            return Response(
                {
                    "code": "duplicate_receipt",
                    "detail": duplicate_reason,
                    "saved": False,
                    "confidence": confidence,
                    "already_imported": True,
                    "duplicate_reason": duplicate_reason,
                    "duplicate_layer": duplicate_layer,
                    "receipt_hash": prepared["stored_hash"],
                    "existing_transaction": TransactionSerializer(
                        existing_tx,
                        context={"request": request},
                    ).data,
                    "extracted": extracted,
                    "transaction": None,
                },
                status=status.HTTP_409_CONFLICT,
            )

        can_auto_save = (
            auto_save
            and confidence == "high"
            and (not already_imported or force_save)
            and Decimal(str(extracted.get("valor_total") or "0.00")) > Decimal("0.00")
        )

        if not can_auto_save:
            return Response(
                {
                    "saved": False,
                    "confidence": confidence,
                    "already_imported": already_imported,
                    "duplicate_reason": duplicate_reason,
                    "receipt_hash": prepared["stored_hash"],
                    "suggested_account_id": matched_acc.id if matched_acc else None,
                    "suggested_account_name": matched_acc.name if matched_acc else None,
                    "suggested_account_reason": match_reason or None,
                    "existing_transaction": (
                        TransactionSerializer(existing_tx, context={"request": request}).data
                        if existing_tx is not None
                        else None
                    ),
                    "extracted": extracted,
                    "transaction": None,
                },
                status=status.HTTP_200_OK,
            )

        emitente = extracted.get("emitente_nome") or "Compra NFC-e"
        pag = extracted.get("forma_pagamento")
        tx_type = (
            extracted.get("type")
            if extracted.get("type") in {Transaction.TYPE_EXPENSE, Transaction.TYPE_INCOME}
            else Transaction.TYPE_EXPENSE
        )
        desc_prefix = "Comprovante" if tx_type == Transaction.TYPE_INCOME else "NFC-e"
        explicit_inst = serializer.validated_data.get("installment_count")
        inst_count = explicit_inst or extracted.get("installment_count")
        inst_num = extracted.get("installment_number") or (1 if inst_count and inst_count > 1 else None)
        tx_payload = {
            "title": emitente[:150],
            "amount": extracted["valor_total"],
            "valor_total": extracted["valor_total"],
            "tributo_federal": extracted.get("tributo_federal", "0.00"),
            "tributo_estadual": extracted.get("tributo_estadual", "0.00"),
            "tributo_municipal": extracted.get("tributo_municipal", "0.00"),
            "tributo_total": extracted.get("tributo_total", "0.00"),
            "emitente_nome": emitente[:200],
            "emitente_cnpj": extracted.get("emitente_cnpj", ""),
            "data_emissao": extracted.get("data_emissao"),
            "date": extracted.get("date"),
            "chave_acesso": chave,
            "pix_e2e_id": pix_e2e_id,
            "receipt_hash": prepared["stored_hash"],
            "forma_pagamento": pag or "",
            "itens": extracted.get("itens") or [],
            "nfce_url": extracted.get("nfce_url", ""),
            "category": extracted.get("category") or "outros",
            "type": tx_type,
            "description": f"{desc_prefix} · {emitente}" + (f" ({pag})" if pag else ""),
            "account": resolved_account.id if resolved_account is not None else None,
            "installment_count": inst_count if inst_count and inst_count > 1 else None,
            "installment_number": inst_num if inst_count and inst_count > 1 else None,
        }

        thumb_bytes, thumb_mime = build_receipt_thumbnail(prepared["image_bytes"])

        tx_serializer = TransactionSerializer(
            data=tx_payload,
            context={"request": request},
        )
        tx_serializer.is_valid(raise_exception=True)
        save_kwargs = {"user": request.user}
        if thumb_bytes:
            save_kwargs["receipt_thumbnail"] = thumb_bytes
            save_kwargs["receipt_mime_type"] = thumb_mime
        created_series: list[Transaction] = []
        try:
            with transaction.atomic():
                instance = tx_serializer.save(**save_kwargs)
                if inst_count and inst_count > 1:
                    created_series = create_installment_series(
                        first_instance=instance,
                        installment_count=inst_count,
                        installment_number=inst_num or 1,
                        amount_mode="split_total",
                    )
                else:
                    created_series = [instance]
        except IntegrityError:
            dup_msg = "Esta NFC-e já foi importada anteriormente."
            extracted["already_imported"] = True
            extracted["duplicate_reason"] = dup_msg
            concurrent_existing = (
                Transaction.objects.filter(user=request.user, chave_acesso=chave)
                .select_related("category_fk")
                .first()
                if chave
                else None
            )
            return Response(
                {
                    "code": "duplicate_receipt",
                    "detail": dup_msg,
                    "saved": False,
                    "confidence": confidence,
                    "already_imported": True,
                    "duplicate_reason": dup_msg,
                    "duplicate_layer": "semantic_key",
                    "receipt_hash": prepared["stored_hash"],
                    "existing_transaction": (
                        TransactionSerializer(
                            concurrent_existing, context={"request": request}
                        ).data
                        if concurrent_existing is not None
                        else None
                    ),
                    "extracted": extracted,
                    "transaction": None,
                },
                status=status.HTTP_409_CONFLICT,
            )

        handle_event(EVENT_TRANSACTION_CREATED, request.user, instance)
        budget_alert = evaluate_budget_alert_for_transaction(request.user, instance)
        if matched_rule is not None:
            from django.db.models import F

            CategoryRule.objects.filter(pk=matched_rule.pk).update(hit_count=F("hit_count") + 1)
            matched_rule.hit_count = (matched_rule.hit_count or 0) + 1

        return Response(
            {
                "saved": True,
                "confidence": confidence,
                "already_imported": False,
                "duplicate_reason": "",
                "suggested_account_id": matched_acc.id if matched_acc else None,
                "suggested_account_name": matched_acc.name if matched_acc else None,
                "suggested_account_reason": match_reason or None,
                "created_installments_count": len(created_series),
                "budget_alert": budget_alert,
                "applied_rule": serialize_rule_summary(matched_rule),
                "extracted": extracted,
                "transaction": TransactionSerializer(
                    instance,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_201_CREATED,
        )


class ParseVoiceTransactionAPIView(APIView):
    """POST /api/transactions/parse-voice/

    Recebe áudio gravado (multipart `audio` ou `audio_base64`) ou texto de comando
    de voz e extrai JSON estruturado (`type`, `amount`, `description`, `category`,
    `date`, `payment_method`) usando Gemini multimodal.
    """

    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    throttle_classes = [ReceiptImportBurstThrottle, ReceiptImportHourlyThrottle]

    def post(self, request):
        serializer = VoiceParseSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)

        uploaded = request.FILES.get("audio")
        audio_b64 = (serializer.validated_data.get("audio_base64") or "").strip()
        mime_type = (serializer.validated_data.get("mime_type") or "audio/webm").strip()
        text = (serializer.validated_data.get("text") or "").strip()

        audio_bytes = None
        if uploaded is not None:
            audio_bytes = uploaded.read()
            mime_type = getattr(uploaded, "content_type", "") or mime_type
        elif audio_b64:
            if audio_b64.startswith("data:") and "," in audio_b64:
                header, raw_b64 = audio_b64.split(",", 1)
                if ";" in header:
                    mime_type = header[5:].split(";", 1)[0] or mime_type
            else:
                raw_b64 = audio_b64
            try:
                audio_bytes = base64.b64decode(raw_b64, validate=True)
            except Exception as exc:
                return Response(
                    {"detail": "Áudio em base64 inválido."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        try:
            parsed = extract_transaction_from_voice(
                audio_bytes=audio_bytes,
                mime_type=mime_type,
                text=text,
                user=request.user,
            )
        except VoiceExtractionError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        return Response(parsed, status=status.HTTP_200_OK)


class RecurringTransactionViewSet(viewsets.ModelViewSet):
    """CRUD, resumo mensal e materialização de recorrências e contas fixas."""

    serializer_class = RecurringTransactionSerializer
    permission_classes = [IsAuthenticated]

    def _resolve_target_month(self) -> tuple[int, int]:
        now = timezone.localdate()
        month_param = (self.request.query_params.get("month") or "").strip()
        if month_param:
            try:
                parsed = datetime.strptime(month_param, "%Y-%m")
                return parsed.year, parsed.month
            except ValueError:
                pass
        return now.year, now.month

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        year, month = self._resolve_target_month()
        ctx["target_year"] = year
        ctx["target_month"] = month
        return ctx

    def get_queryset(self):
        return RecurringTransaction.objects.filter(user=self.request.user).select_related("account")

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=False, methods=["get"], url_path="summary")
    def summary(self, request):
        year, month = self._resolve_target_month()
        return Response(get_recurring_summary_for_user(request.user, year=year, month=month))

    @action(detail=False, methods=["post"], url_path="materialize")
    def materialize(self, request):
        serializer = MaterializeRecurringSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        now = timezone.localdate()
        year, month = now.year, now.month
        month_str = serializer.validated_data.get("month")
        if month_str:
            parsed = datetime.strptime(month_str, "%Y-%m")
            year, month = parsed.year, parsed.month

        rule_ids = list(serializer.validated_data.get("rule_ids") or [])
        single_id = serializer.validated_data.get("rule_id")
        if single_id:
            rule_ids.append(single_id)

        result = materialize_recurring_for_user(
            request.user,
            year=year,
            month=month,
            rule_ids=rule_ids or None,
            include_manual=bool(serializer.validated_data.get("include_manual", True)),
        )
        return Response(
            {
                "month": result["month"],
                "created_count": result["created_count"],
                "skipped_count": result["skipped_count"],
                "transactions": TransactionSerializer(
                    result["transactions"],
                    many=True,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )


class ReconcileStatementAPIView(APIView):
    """POST /api/transactions/reconcile-statement/ — analisa .ofx/.csv e cruza com lançamentos."""

    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def post(self, request):
        serializer = ReconcileStatementSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)

        uploaded = request.FILES.get("file") or request.FILES.get("statement")
        if uploaded is not None:
            raw_bytes = uploaded.read()
            filename = serializer.validated_data.get("filename") or getattr(uploaded, "name", "") or ""
        else:
            content = serializer.validated_data.get("content") or ""
            raw_bytes = content.encode("utf-8")
            filename = serializer.validated_data.get("filename") or ""

        acc_id = serializer.validated_data.get("account")
        account = None
        if acc_id is not None:
            account = Account.objects.filter(user=request.user, pk=acc_id).first()
            if account is None:
                return Response(
                    {"detail": "Conta ou cartão inválido."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        try:
            stmt_format, entries = parse_statement_file(raw_bytes, filename=filename)
        except StatementParseError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        reconciled = reconcile_statement_entries(request.user, entries, account=account)
        payload: dict = {
            "format": stmt_format,
            "account_id": account.id if account else None,
            **reconciled,
        }

        if serializer.validated_data.get("auto_import"):
            missing_items = [item for item in reconciled["items"] if item["status"] == "missing"]
            committed = commit_statement_reconciliation(
                request.user,
                import_items=missing_items,
                confirm_links=[],
                account=account,
            )
            payload["commit_result"] = {
                "created_count": committed["created_count"],
                "linked_count": committed["linked_count"],
                "skipped_count": committed["skipped_count"],
                "transactions": TransactionSerializer(
                    committed["transactions"],
                    many=True,
                    context={"request": request},
                ).data,
            }

        return Response(payload, status=status.HTTP_200_OK)


class ReconcileStatementCommitAPIView(APIView):
    """POST /api/transactions/reconcile-statement/commit/ — importa itens ausentes e confirma vínculos."""

    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def post(self, request):
        serializer = ReconcileCommitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        acc_id = serializer.validated_data.get("account")
        account = None
        if acc_id is not None:
            account = Account.objects.filter(user=request.user, pk=acc_id).first()
            if account is None:
                return Response(
                    {"detail": "Conta ou cartão inválido."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        committed = commit_statement_reconciliation(
            request.user,
            import_items=serializer.validated_data.get("import_items") or [],
            confirm_links=serializer.validated_data.get("confirm_links") or [],
            account=account,
        )
        return Response(
            {
                "created_count": committed["created_count"],
                "linked_count": committed["linked_count"],
                "skipped_count": committed["skipped_count"],
                "transactions": TransactionSerializer(
                    committed["transactions"],
                    many=True,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )


class BudgetViewSet(viewsets.ModelViewSet):
    """CRUD de limites mensais de orçamento por categoria."""

    serializer_class = BudgetSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Budget.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class CategoryRuleViewSet(viewsets.ModelViewSet):
    """CRUD de regras inteligentes de auto-categorização de lançamentos."""

    serializer_class = CategoryRuleSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return CategoryRule.objects.filter(user=self.request.user).select_related("account")

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


