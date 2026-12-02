from datetime import datetime
import base64
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from gamification.services import (
    EVENT_TRANSACTION_CREATED,
    handle_event,
)

from .models import Transaction
from .nfce_service import (
    NfceExtractionError,
    extract_nfce_from_url,
    extract_nfce_with_ai,
)
from .serializers import (
    ImportReceiptSerializer,
    NfceExtractSerializer,
    TransactionSerializer,
    VoiceParseSerializer,
)
from .voice_service import (
    VoiceExtractionError,
    extract_transaction_from_voice,
)


def _normalize_merchant_name(name: str | None) -> str:
    return " ".join((name or "").strip().lower().split())


def _find_existing_receipt_duplicate(user, extracted: dict) -> tuple[bool, str]:
    """Detecta duplicidade por chave de acesso ou por mesmo valor + data + emitente."""
    chave = (extracted.get("chave_acesso") or "").strip()
    if chave and Transaction.objects.filter(user=user, chave_acesso=chave).exists():
        return True, "Esta NFC-e já foi importada anteriormente."

    emitente = _normalize_merchant_name(extracted.get("emitente_nome"))
    tx_date = (extracted.get("date") or "").strip()
    try:
        valor_dec = Decimal(str(extracted.get("valor_total") or "0.00")).quantize(
            Decimal("0.01")
        )
    except Exception:
        valor_dec = Decimal("0.00")

    if emitente and tx_date and valor_dec > Decimal("0.00"):
        candidates = Transaction.objects.filter(
            user=user,
            type=Transaction.TYPE_EXPENSE,
            date=tx_date,
            amount=valor_dec,
        ).only("id", "title", "emitente_nome", "description")
        for existing in candidates:
            existing_emitente = _normalize_merchant_name(existing.emitente_nome)
            existing_title = _normalize_merchant_name(existing.title)
            existing_desc = _normalize_merchant_name(existing.description)
            if (
                emitente == existing_emitente
                or emitente == existing_title
                or (len(emitente) >= 5 and emitente in existing_desc)
            ):
                return (
                    True,
                    "Lançamento semelhante já registrado (mesmo valor, data e emitente).",
                )

    return False, ""


def _extract_receipt_payload(request, data) -> dict:
    url = (data.get("url") or "").strip()
    text = (data.get("text") or "").strip()
    image_b64 = (data.get("image_base64") or "").strip()
    mime_type = (data.get("mime_type") or "image/jpeg").strip()
    uploaded = request.FILES.get("image") or request.FILES.get("file")

    if url:
        return extract_nfce_from_url(url)
    if uploaded is not None:
        image_bytes = uploaded.read()
        detected_mime = getattr(uploaded, "content_type", "") or mime_type
        return extract_nfce_with_ai(
            image_bytes=image_bytes,
            mime_type=detected_mime,
        )
    if image_b64:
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
        return extract_nfce_with_ai(
            image_bytes=image_bytes,
            mime_type=mime_type,
        )
    return extract_nfce_with_ai(text=text)


class TransactionViewSet(viewsets.ModelViewSet):

    serializer_class = TransactionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = (
            Transaction.objects
            .filter(user=self.request.user)
            .select_related("category_fk")
        )
        params = getattr(self.request, "query_params", {})
        tx_type = (params.get("type") or "").strip()
        category = (params.get("category") or "").strip()
        start_date = (params.get("start_date") or "").strip()
        end_date = (params.get("end_date") or "").strip()

        if tx_type:
            qs = qs.filter(type=tx_type)
        if category:
            qs = qs.filter(category=category)
        if start_date:
            qs = qs.filter(date__gte=start_date)
        if end_date:
            qs = qs.filter(date__lte=end_date)
        return qs

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

        handle_event(
            EVENT_TRANSACTION_CREATED,
            self.request.user,
            serializer.instance,
        )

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


class NfceExtractAPIView(APIView):
    """Extrai dados fiscais (total, tributos IBPT, emitente e itens) de URL SEFAZ, texto ou imagem."""

    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "receipt_import"

    def post(self, request):
        serializer = NfceExtractSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)

        try:
            extracted = _extract_receipt_payload(request, serializer.validated_data)
        except NfceExtractionError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        already_exists, duplicate_reason = _find_existing_receipt_duplicate(
            request.user,
            extracted,
        )
        extracted["already_imported"] = already_exists
        if duplicate_reason:
            extracted["duplicate_reason"] = duplicate_reason
        return Response(extracted, status=status.HTTP_200_OK)


class NfceImportAPIView(APIView):
    """Persiste uma NFC-e extraída como despesa vinculada ao usuário autenticado."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        payload = dict(request.data)
        payload.setdefault("type", Transaction.TYPE_EXPENSE)
        if not payload.get("title") and payload.get("emitente_nome"):
            payload["title"] = str(payload["emitente_nome"])[:150]
        if not payload.get("description") and payload.get("emitente_nome"):
            pag = payload.get("forma_pagamento")
            payload["description"] = (
                f"NFC-e · {payload['emitente_nome']}"
                + (f" ({pag})" if pag else "")
            )

        serializer = TransactionSerializer(
            data=payload,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        instance = serializer.save(user=request.user)
        handle_event(EVENT_TRANSACTION_CREATED, request.user, instance)
        return Response(
            TransactionSerializer(instance, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


class ImportReceiptAPIView(APIView):
    """POST /api/transactions/import-receipt/

    Recebe foto/print (multipart/form-data ou base64), URL SEFAZ ou texto,
    extrai valor total e tributos via IA multimodal/SEFAZ e salva direto quando
    `auto_save=True` e `confidence=='high'`, ou devolve prévia editável caso contrário.
    """

    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "receipt_import"

    def post(self, request):
        serializer = ImportReceiptSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        auto_save = bool(serializer.validated_data.get("auto_save", True))

        try:
            extracted = _extract_receipt_payload(request, serializer.validated_data)
        except NfceExtractionError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        chave = extracted.get("chave_acesso")
        already_imported, duplicate_reason = _find_existing_receipt_duplicate(
            request.user,
            extracted,
        )
        extracted["already_imported"] = already_imported
        if duplicate_reason:
            extracted["duplicate_reason"] = duplicate_reason

        confidence = extracted.get("confidence", "low")
        can_auto_save = (
            auto_save
            and confidence == "high"
            and not already_imported
            and Decimal(str(extracted.get("valor_total") or "0.00")) > Decimal("0.00")
        )

        if not can_auto_save:
            return Response(
                {
                    "saved": False,
                    "confidence": confidence,
                    "already_imported": already_imported,
                    "duplicate_reason": duplicate_reason,
                    "extracted": extracted,
                    "transaction": None,
                },
                status=status.HTTP_200_OK,
            )

        emitente = extracted.get("emitente_nome") or "Compra NFC-e"
        pag = extracted.get("forma_pagamento")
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
            "forma_pagamento": pag or "",
            "itens": extracted.get("itens") or [],
            "nfce_url": extracted.get("nfce_url", ""),
            "category": extracted.get("category") or "outros",
            "type": Transaction.TYPE_EXPENSE,
            "description": f"NFC-e · {emitente}" + (f" ({pag})" if pag else ""),
        }

        tx_serializer = TransactionSerializer(
            data=tx_payload,
            context={"request": request},
        )
        tx_serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                instance = tx_serializer.save(user=request.user)
        except IntegrityError:
            dup_msg = "Esta NFC-e já foi importada anteriormente."
            extracted["already_imported"] = True
            extracted["duplicate_reason"] = dup_msg
            return Response(
                {
                    "saved": False,
                    "confidence": confidence,
                    "already_imported": True,
                    "duplicate_reason": dup_msg,
                    "extracted": extracted,
                    "transaction": None,
                },
                status=status.HTTP_200_OK,
            )

        handle_event(EVENT_TRANSACTION_CREATED, request.user, instance)

        return Response(
            {
                "saved": True,
                "confidence": confidence,
                "already_imported": False,
                "duplicate_reason": "",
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
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "receipt_import"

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
            )
        except VoiceExtractionError as exc:
            return Response(
                {"detail": str(exc)},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        return Response(parsed, status=status.HTTP_200_OK)
