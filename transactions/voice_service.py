"""Serviço de interpretação multimodal de voz/áudio para lançamentos financeiros."""

from __future__ import annotations

import base64
from decimal import Decimal
import json
from typing import Any

from django.utils import timezone
import requests

from .categories import CATEGORY_MAP, CATEGORY_SLUGS
from .nfce_service import (
    _discover_groq_text_models,
    _extract_provider_error_detail,
    _format_provider_http_error,
    _get_ai_keys,
    _get_candidate_text_models,
    _is_model_unavailable_error,
    _resolve_provider_order,
    _resolve_vision_model,
    _strip_json_fences,
    format_gemini_http_error,
    parse_br_decimal,
    parse_nfce_datetime,
)


MAX_AUDIO_BYTES = 8 * 1024 * 1024  # 8 MB

ALLOWED_PAYMENT_METHODS = (
    "Pix",
    "Cartão de Crédito",
    "Cartão de Débito",
    "Dinheiro",
    "Boleto",
    "Transferência",
)


class VoiceExtractionError(Exception):
    """Erro recuperável ao transcrever/interpretar áudio de lançamento."""


def _build_voice_prompt(today_iso: str, extra_text: str = "") -> str:
    categories_desc = ", ".join(
        f"{slug} ({meta[2]})" for slug, meta in CATEGORY_MAP.items()
    )
    prompt = f"""Analise o áudio (ou texto) em português brasileiro contendo um ou mais lançamentos financeiros pessoais e responda EXCLUSIVAMENTE com um JSON válido (sem markdown):
{{
  "transcript": string,
  "transactions": [
    {{
      "type": "expense" | "income",
      "amount": number,
      "description": string,
      "category": "salario|alimentacao|transporte|moradia|saude|educacao|lazer|investimentos|outros",
      "date": "YYYY-MM-DD",
      "payment_method": string,
      "confidence": "high" | "low"
    }}
  ]
}}

Regras obrigatórias:
- Se o usuário mencionar mais de um gasto ou receita na mesma frase (ex.: "Gastei 35 no almoço no PIX e recebi 150 de manutenção"), separe CADA item em um objeto próprio dentro de "transactions". Se houver apenas um lançamento, retorne um array com 1 item.
- Data atual de referência: {today_iso}. Se o usuário disser "hoje", use {today_iso}; se disser "ontem", subtraia 1 dia; se não citar data, use {today_iso}.
- Categorias válidas: {categories_desc}. Nunca use "salario" para despesas.
- "payment_method" deve ser uma forma de pagamento clara (ex.: "Pix", "Cartão de Crédito", "Cartão de Débito", "Dinheiro", "Boleto", "Transferência") ou "" se não mencionada.
- "description" deve ser curta, clara e capitalizada (ex.: "Almoço restaurante", "Uber aeroporto", "Freela design").
- "transcript" deve trazer a transcrição fiel completa do que foi falado/informado.
- Se não houver valor numérico claro ou o áudio estiver inaudível/vazio, retorne 1 item com "amount": 0 e "confidence": "low"."""
    if extra_text:
        prompt += f"\n\nTexto informado:\n{extra_text}"
    return prompt


def _normalize_category(raw_cat: str, tx_type: str, description: str) -> str:
    slug = (raw_cat or "").strip().lower()
    if tx_type == "income":
        if slug in CATEGORY_SLUGS:
            return slug
        lowered = description.lower()
        if any(w in lowered for w in ("salário", "salario", "holerite", "pagamento")):
            return "salario"
        return "outros"

    if slug in CATEGORY_SLUGS and slug != "salario":
        return slug

    lowered = description.lower()
    if any(w in lowered for w in ("almoç", "jantar", "café", "cafe", "mercado", "padaria", "lanche", "pizza", "ifood", "restaurante")):
        return "alimentacao"
    if any(w in lowered for w in ("uber", "99", "gasolina", "combustível", "ônibus", "metrô", "estacionamento", "pedágio")):
        return "transporte"
    if any(w in lowered for w in ("aluguel", "condomínio", "luz", "energia", "água", "internet", "gás")):
        return "moradia"
    if any(w in lowered for w in ("farmácia", "médico", "consulta", "exame", "remédio", "dentista")):
        return "saude"
    if any(w in lowered for w in ("curso", "livro", "faculdade", "mensalidade", "escola")):
        return "educacao"
    if any(w in lowered for w in ("cinema", "show", "streaming", "netflix", "spotify", "viagem", "bar")):
        return "lazer"
    if any(w in lowered for w in ("cdb", "tesouro", "ação", "fii", "investimento", "aporte")):
        return "investimentos"
    return "outros"


def _normalize_payment_method(raw_pm: str) -> str:
    cleaned = (raw_pm or "").strip()
    if not cleaned:
        return ""
    lowered = cleaned.lower()
    if "pix" in lowered:
        return "Pix"
    if "crédito" in lowered or "credito" in lowered:
        return "Cartão de Crédito"
    if "débito" in lowered or "debito" in lowered:
        return "Cartão de Débito"
    if "dinheiro" in lowered or "espécie" in lowered:
        return "Dinheiro"
    if "boleto" in lowered:
        return "Boleto"
    if "transfer" in lowered or "ted" in lowered or "doc" in lowered:
        return "Transferência"
    return cleaned[:80]


def _normalize_single_voice_entry(
    raw: dict[str, Any],
    *,
    root_transcript: str = "",
) -> dict[str, Any]:
    raw_type = str(raw.get("type") or "expense").strip().lower()
    tx_type = "income" if raw_type in ("income", "receita", "entrada") else "expense"

    amount_dec = parse_br_decimal(raw.get("amount"))
    if amount_dec < Decimal("0.00"):
        amount_dec = Decimal("0.00")

    description = str(raw.get("description") or raw.get("title") or "").strip()[:150]
    transcript = str(raw.get("transcript") or root_transcript or description).strip()[:500]
    if not description and transcript:
        description = transcript[:150]

    _, parsed_date = parse_nfce_datetime(raw.get("date"))
    today_iso = timezone.localdate().isoformat()
    date_str = parsed_date or today_iso

    category = _normalize_category(str(raw.get("category") or ""), tx_type, description)
    payment_method = _normalize_payment_method(
        str(raw.get("payment_method") or raw.get("forma_pagamento") or "")
    )

    raw_conf = str(raw.get("confidence") or "").strip().lower()
    if raw_conf == "low" or amount_dec <= Decimal("0.00") or not description:
        confidence = "low"
    else:
        confidence = "high"

    return {
        "type": tx_type,
        "amount": f"{amount_dec:.2f}",
        "description": description or "Lançamento por voz",
        "category": category,
        "date": date_str,
        "payment_method": payment_method,
        "transcript": transcript,
        "confidence": confidence,
    }


def normalize_voice_payload(raw: dict[str, Any] | list[Any]) -> dict[str, Any]:
    if isinstance(raw, list):
        raw = {"transactions": raw}

    root_transcript = str(raw.get("transcript") or "").strip()[:500]
    raw_list = raw.get("transactions")
    if isinstance(raw_list, list) and len(raw_list) > 0:
        dict_items = [item for item in raw_list if isinstance(item, dict)]
    else:
        dict_items = [raw]

    if not dict_items:
        dict_items = [{}]

    normalized_items = [
        _normalize_single_voice_entry(item, root_transcript=root_transcript)
        for item in dict_items
    ]
    positive_items = [
        item for item in normalized_items if parse_br_decimal(item["amount"]) > Decimal("0.00")
    ]
    if positive_items:
        normalized_items = positive_items

    primary = normalized_items[0]
    effective_transcript = root_transcript or primary["transcript"]
    overall_confidence = (
        "high" if any(item["confidence"] == "high" for item in normalized_items) else "low"
    )

    return {
        "type": primary["type"],
        "amount": primary["amount"],
        "description": primary["description"],
        "category": primary["category"],
        "date": primary["date"],
        "payment_method": primary["payment_method"],
        "transcript": effective_transcript,
        "confidence": overall_confidence,
        "count": len(normalized_items),
        "transactions": normalized_items,
    }


def _call_gemini_voice(
    api_key: str,
    prompt: str,
    audio_bytes: bytes | None,
    mime_type: str,
) -> str:
    model = _resolve_vision_model("gemini")
    parts: list[dict[str, Any]] = [{"text": prompt}]
    if audio_bytes:
        clean_mime = (mime_type or "audio/webm").split(";", 1)[0].strip() or "audio/webm"
        parts.append(
            {
                "inline_data": {
                    "mime_type": clean_mime,
                    "data": base64.b64encode(audio_bytes).decode("ascii"),
                }
            }
        )

    resp = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}",
        json={
            "contents": [{"parts": parts}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
        },
        timeout=35,
    )
    if resp.status_code >= 400:
        detail = _extract_provider_error_detail(resp)
        raise VoiceExtractionError(format_gemini_http_error(resp.status_code, detail))

    data = resp.json()
    try:
        return data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        raise VoiceExtractionError("Gemini retornou resposta vazia ao interpretar áudio.") from exc


def _transcribe_audio_with_whisper(
    *,
    api_key: str,
    audio_bytes: bytes,
    mime_type: str,
    whisper_url: str,
    whisper_model: str,
    provider_label: str,
) -> str:
    ext = "webm"
    if "mp4" in mime_type or "m4a" in mime_type:
        ext = "m4a"
    elif "ogg" in mime_type:
        ext = "ogg"
    elif "wav" in mime_type:
        ext = "wav"
    whisper_resp = requests.post(
        whisper_url,
        headers={"Authorization": f"Bearer {api_key}"},
        files={"file": (f"voice.{ext}", audio_bytes, mime_type or "audio/webm")},
        data={"model": whisper_model, "language": "pt"},
        timeout=35,
    )
    if whisper_resp.status_code >= 400:
        detail = _extract_provider_error_detail(whisper_resp)
        raise VoiceExtractionError(
            _format_provider_http_error(f"{provider_label} Whisper", whisper_resp.status_code, detail)
        )
    transcript_text = (whisper_resp.json() or {}).get("text", "").strip()
    if not transcript_text:
        raise VoiceExtractionError("Não foi possível transcrever fala compreensível no áudio.")
    return transcript_text


class _VoiceModelUnavailableError(VoiceExtractionError):
    """Indica que o modelo solicitado no provedor não existe ou está indisponível."""


def _call_openai_compatible_voice_fallback(
    *,
    api_key: str,
    prompt: str,
    audio_bytes: bytes | None,
    mime_type: str,
    base_url: str,
    whisper_url: str | None,
    whisper_model: str,
    chat_model: str = "",
    chat_models: list[str] | None = None,
    provider_label: str,
    provider_id: str = "",
    transcript_hint: str = "",
    extra_headers: dict[str, str] | None = None,
) -> str:
    transcript_text = (transcript_hint or "").strip()
    if audio_bytes and not transcript_text:
        if not whisper_url:
            raise VoiceExtractionError(
                f"{provider_label} não suporta transcrição direta de áudio nesta rota."
            )
        transcript_text = _transcribe_audio_with_whisper(
            api_key=api_key,
            audio_bytes=audio_bytes,
            mime_type=mime_type,
            whisper_url=whisper_url,
            whisper_model=whisper_model,
            provider_label=provider_label,
        )

    final_prompt = f"{prompt}\n\nTranscrição:\n{transcript_text}" if transcript_text else prompt
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        **(extra_headers or {}),
    }

    candidates: list[str] = []
    for candidate in [*(chat_models or []), chat_model]:
        cleaned = (candidate or "").strip()
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)

    def _invoke_chat(model_name: str) -> str:
        chat_resp = requests.post(
            base_url,
            headers=headers,
            json={
                "model": model_name,
                "messages": [{"role": "user", "content": final_prompt}],
                "temperature": 0,
                "response_format": {"type": "json_object"},
            },
            timeout=30,
        )
        if chat_resp.status_code >= 400:
            detail = _extract_provider_error_detail(chat_resp)
            err_msg = _format_provider_http_error(provider_label, chat_resp.status_code, detail)
            if _is_model_unavailable_error(chat_resp.status_code, detail):
                raise _VoiceModelUnavailableError(err_msg)
            raise VoiceExtractionError(err_msg)
        data = chat_resp.json()
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise VoiceExtractionError(
                f"{provider_label} retornou resposta vazia ao interpretar comando."
            ) from exc
        if not content:
            raise VoiceExtractionError(
                f"{provider_label} retornou resposta vazia ao interpretar comando."
            )
        return content

    tried: set[str] = set()
    last_model_error: _VoiceModelUnavailableError | None = None
    for model_name in candidates:
        tried.add(model_name)
        try:
            return _invoke_chat(model_name)
        except _VoiceModelUnavailableError as exc:
            last_model_error = exc

    if provider_id == "groq" and (last_model_error is not None or not candidates):
        for discovered_model in _discover_groq_text_models(
            api_key,
            tried,
            http_get=requests.get,
        ):
            tried.add(discovered_model)
            try:
                return _invoke_chat(discovered_model)
            except _VoiceModelUnavailableError as exc:
                last_model_error = exc

    if last_model_error is not None:
        raise VoiceExtractionError(str(last_model_error)) from last_model_error
    raise VoiceExtractionError(f"Nenhum modelo compatível disponível em {provider_label}.")


def extract_transaction_from_voice(
    *,
    audio_bytes: bytes | None = None,
    mime_type: str = "audio/webm",
    text: str = "",
    user=None,
) -> dict[str, Any]:
    """Interpreta áudio curto ou frase falada em campos estruturados de lançamento."""
    if audio_bytes is not None:
        if len(audio_bytes) == 0:
            raise VoiceExtractionError("O áudio enviado está vazio.")
        if len(audio_bytes) > MAX_AUDIO_BYTES:
            raise VoiceExtractionError("O áudio excede o limite de 8 MB.")
    elif not (text or "").strip():
        raise VoiceExtractionError("Envie um áudio gravado ou um texto para interpretação.")

    keys = _get_ai_keys()
    providers = [
        p for p in _resolve_provider_order() if p in ("gemini", "groq", "openrouter", "openai")
    ]
    if not providers:
        raise VoiceExtractionError(
            "Provedor de IA para voz não configurado (defina GEMINI_API_KEY, GROQ_API_KEY, OPENROUTER_API_KEY ou OPENAI_API_KEY)."
        )

    today_iso = timezone.localdate().isoformat()
    prompt = _build_voice_prompt(today_iso, extra_text=(text or "").strip())

    raw_response = ""
    transcribed_text = ""
    last_error: Exception | None = None

    for provider in providers:
        if raw_response:
            break
        try:
            if provider == "gemini":
                raw_response = _call_gemini_voice(keys["gemini"], prompt, audio_bytes, mime_type)
            elif provider == "groq":
                if audio_bytes and not transcribed_text:
                    transcribed_text = _transcribe_audio_with_whisper(
                        api_key=keys["groq"],
                        audio_bytes=audio_bytes,
                        mime_type=mime_type,
                        whisper_url="https://api.groq.com/openai/v1/audio/transcriptions",
                        whisper_model="whisper-large-v3-turbo",
                        provider_label="Groq",
                    )
                raw_response = _call_openai_compatible_voice_fallback(
                    api_key=keys["groq"],
                    prompt=prompt,
                    audio_bytes=None if transcribed_text else audio_bytes,
                    mime_type=mime_type,
                    base_url="https://api.groq.com/openai/v1/chat/completions",
                    whisper_url="https://api.groq.com/openai/v1/audio/transcriptions",
                    whisper_model="whisper-large-v3-turbo",
                    chat_models=_get_candidate_text_models("groq"),
                    provider_label="Groq",
                    provider_id="groq",
                    transcript_hint=transcribed_text,
                )
            elif provider == "openrouter":
                if audio_bytes and not transcribed_text:
                    continue
                raw_response = _call_openai_compatible_voice_fallback(
                    api_key=keys["openrouter"],
                    prompt=prompt,
                    audio_bytes=None,
                    mime_type=mime_type,
                    base_url="https://openrouter.ai/api/v1/chat/completions",
                    whisper_url=None,
                    whisper_model="",
                    chat_models=_get_candidate_text_models("openrouter"),
                    provider_label="OpenRouter",
                    provider_id="openrouter",
                    transcript_hint=transcribed_text,
                    extra_headers={
                        "HTTP-Referer": "https://lv-finance-ia.vercel.app",
                        "X-Title": "LV Finance IA",
                    },
                )
            elif provider == "openai":
                if audio_bytes and not transcribed_text:
                    transcribed_text = _transcribe_audio_with_whisper(
                        api_key=keys["openai"],
                        audio_bytes=audio_bytes,
                        mime_type=mime_type,
                        whisper_url="https://api.openai.com/v1/audio/transcriptions",
                        whisper_model="whisper-1",
                        provider_label="OpenAI",
                    )
                raw_response = _call_openai_compatible_voice_fallback(
                    api_key=keys["openai"],
                    prompt=prompt,
                    audio_bytes=None if transcribed_text else audio_bytes,
                    mime_type=mime_type,
                    base_url="https://api.openai.com/v1/chat/completions",
                    whisper_url="https://api.openai.com/v1/audio/transcriptions",
                    whisper_model="whisper-1",
                    chat_models=_get_candidate_text_models("openai"),
                    provider_label="OpenAI",
                    provider_id="openai",
                    transcript_hint=transcribed_text,
                )
        except VoiceExtractionError as exc:
            last_error = exc
        except requests.RequestException:
            label = {
                "gemini": "o Gemini",
                "groq": "Groq",
                "openrouter": "OpenRouter",
                "openai": "OpenAI",
            }.get(provider, provider)
            last_error = VoiceExtractionError(f"Falha de rede ao consultar {label}.")

    if not raw_response:
        if last_error:
            raise last_error
        raise VoiceExtractionError("Não foi possível interpretar o áudio enviado.")

    try:
        parsed = json.loads(_strip_json_fences(raw_response))
    except json.JSONDecodeError as exc:
        raise VoiceExtractionError("A IA retornou um formato inválido ao interpretar o áudio.") from exc

    if not isinstance(parsed, (dict, list)):
        raise VoiceExtractionError("A IA retornou estrutura inesperada para o lançamento.")

    normalized = normalize_voice_payload(parsed)
    if user is not None and getattr(user, "is_authenticated", False):
        from .phase5_service import apply_category_rule_to_fields, serialize_rule_summary

        applied_rules: list[dict[str, Any]] = []
        for entry in normalized.get("transactions") or []:
            cat, _, matched = apply_category_rule_to_fields(
                user,
                texts=[entry.get("description"), entry.get("transcript")],
                tx_type=entry.get("type"),
                current_category=entry.get("category") or "outros",
                increment_hit=False,
            )
            entry["category"] = cat
            if matched is not None:
                applied_rules.append(serialize_rule_summary(matched))
        if normalized.get("transactions"):
            normalized["category"] = normalized["transactions"][0]["category"]
        if applied_rules:
            normalized["applied_rule"] = applied_rules[0]
    return normalized
