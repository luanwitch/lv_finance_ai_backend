"""Serviço de extração, normalização e parser de NFC-e (URL QR Code SEFAZ, HTML/XML e OCR/IA)."""

from __future__ import annotations

import base64
import hashlib
import io
import ipaddress
import json
import os
import re
import socket
import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs, urlparse

from PIL import Image, ImageOps
import requests
from bs4 import BeautifulSoup
from django.conf import settings
from django.utils import timezone

from .categories import CATEGORY_SLUGS
from .models import compute_tributo_total

NFCE_TIMEOUT_SECONDS = 15
MAX_RECEIPT_IMAGE_BYTES = 10 * 1024 * 1024
ALLOWED_RECEIPT_MIME_TYPES = frozenset({
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
    "image/heic",
    "image/heif",
})

CATEGORY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    (
        "alimentacao",
        (
            "supermercado",
            "mercado",
            "atacad",
            "hortifruti",
            "padaria",
            "panificadora",
            "restaurante",
            "lanchonete",
            "pizzaria",
            "hamburgueria",
            "cafeteria",
            "acougue",
            "açougue",
            "bebidas",
            "aliment",
            "carrefour",
            "zaffari",
            "assaí",
            "assai",
            "big",
            "pao de acucar",
        ),
    ),
    (
        "transporte",
        (
            "posto",
            "combustivel",
            "combustível",
            "gasolina",
            "etanol",
            "diesel",
            "estacionamento",
            "pedagio",
            "pedágio",
            "auto pecas",
            "autopeças",
            "oficina",
            "ipiranga",
            "shell",
            "petrobras",
            "br mania",
        ),
    ),
    (
        "saude",
        (
            "farmacia",
            "farmácia",
            "drogaria",
            "droga",
            "panvel",
            "raia",
            "pacheco",
            "sao joao",
            "são joão",
            "clinica",
            "clínica",
            "hospital",
            "laboratorio",
            "laboratório",
            "otica",
            "ótica",
        ),
    ),
    (
        "educacao",
        (
            "livraria",
            "papelaria",
            "escola",
            "faculdade",
            "universidade",
            "curso",
            "livro",
        ),
    ),
    (
        "moradia",
        (
            "ferragem",
            "ferragens",
            "construcao",
            "construção",
            "leroy",
            "cassol",
            "energia",
            "eletrica",
            "agua",
            "saneamento",
            "condominio",
            "gas ",
            "gás",
            "utilidades",
        ),
    ),
    (
        "lazer",
        (
            "cinema",
            "teatro",
            "ingresso",
            "entretenimento",
            "parque",
            "bar ",
            "pub ",
            "cervejaria",
        ),
    ),
]

PAYMENT_METHOD_MAP = {
    "01": "Dinheiro",
    "02": "Cheque",
    "03": "Cartão de Crédito",
    "04": "Cartão de Débito",
    "05": "Crédito Loja",
    "10": "Vale Alimentação",
    "11": "Vale Refeição",
    "12": "Vale Presente",
    "13": "Vale Combustível",
    "15": "Boleto Bancário",
    "16": "Depósito Bancário",
    "17": "Pix",
    "18": "Transferência Bancária",
    "19": "Programa de Fidelidade",
    "90": "Sem Pagamento",
    "99": "Outros",
}


class NfceExtractionError(Exception):
    """Erro controlado ao consultar ou extrair dados de uma NFC-e."""


class NfceRateLimitError(NfceExtractionError):
    """Indica HTTP 429 / Rate limit atingido no provedor de IA."""

    def __init__(self, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def parse_br_decimal(raw: Any) -> Decimal:
    """Converte número em formato brasileiro ('1.234,56') ou internacional ('1234.56') para Decimal."""
    if raw is None:
        return Decimal("0.00")
    if isinstance(raw, Decimal):
        return raw.quantize(Decimal("0.01"))
    if isinstance(raw, (int, float)):
        try:
            return Decimal(str(raw)).quantize(Decimal("0.01"))
        except InvalidOperation:
            return Decimal("0.00")

    text = str(raw).strip()
    if not text:
        return Decimal("0.00")

    cleaned = re.sub(r"[^\d.,-]", "", text)
    if not cleaned or cleaned in {"-", ".", ","}:
        return Decimal("0.00")

    # Se possui vírgula, assume separador decimal brasileiro (ex: 1.234,56 ou 45,90)
    if "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif cleaned.count(".") > 1:
        cleaned = cleaned.replace(".", "")

    try:
        return Decimal(cleaned).quantize(Decimal("0.01"))
    except InvalidOperation:
        return Decimal("0.00")


def normalize_cnpj(raw: str | None) -> str:
    if not raw:
        return ""
    digits = re.sub(r"\D", "", str(raw))
    if len(digits) == 14:
        return digits
    return str(raw).strip()[:20]


def format_cnpj(digits: str) -> str:
    clean = re.sub(r"\D", "", digits or "")
    if len(clean) != 14:
        return digits or ""
    return f"{clean[:2]}.{clean[2:5]}.{clean[5:8]}/{clean[8:12]}-{clean[12:]}"


def extract_chave_acesso(text_or_url: str | None) -> str | None:
    """Extrai os 44 dígitos da chave de acesso de uma URL ou texto de NFC-e."""
    if not text_or_url:
        return None

    # 1. Parâmetros comuns em QR Code da SEFAZ (?p=<44d>|... ou ?chNFe=<44d>)
    if text_or_url.startswith(("http://", "https://")):
        parsed = urlparse(text_or_url)
        qs = parse_qs(parsed.query)
        for key in ("p", "chNFe", "chave", "chaveNFe"):
            vals = qs.get(key)
            if vals:
                first = vals[0].split("|")[0]
                digits = re.sub(r"\D", "", first)
                if len(digits) == 44:
                    return digits

    # 2. 44 dígitos contínuos
    m = re.search(r"(?<!\d)(\d{44})(?!\d)", text_or_url)
    if m:
        return m.group(1)

    # 3. 11 blocos de 4 dígitos separados por espaço, ponto ou hífen
    m_spaced = re.search(r"(?:\d{4}[\s.-]?){10}\d{4}", text_or_url)
    if m_spaced:
        digits = re.sub(r"\D", "", m_spaced.group(0))
        if len(digits) == 44:
            return digits

    return None


def compute_receipt_hash(raw_bytes: bytes | None) -> str | None:
    """Calcula SHA-256 hexadecimal (64 chars) dos bytes de uma imagem/comprovante."""
    if not raw_bytes:
        return None
    return hashlib.sha256(raw_bytes).hexdigest()


def build_receipt_thumbnail(
    raw_bytes: bytes | None,
    *,
    max_width: int = 600,
    max_bytes: int = 80 * 1024,
) -> tuple[bytes | None, str]:
    """Redimensiona e comprime um comprovante para miniatura leve (<=600px, <=80KB)."""
    if not raw_bytes:
        return None, ""
    try:
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            img = ImageOps.exif_transpose(opened)
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                rgb = bg
            elif img.mode != "RGB":
                rgb = img.convert("RGB")
            else:
                rgb = img.copy()
    except Exception:
        return None, ""

    best_bytes: bytes | None = None
    best_mime = ""
    width_candidates = [max_width, 480, 360]

    for target_width in width_candidates:
        working = rgb
        if working.width > target_width:
            ratio = target_width / float(working.width)
            new_height = max(1, round(working.height * ratio))
            working = working.resize((target_width, new_height), Image.Resampling.LANCZOS)

        for fmt, mime, qualities in (
            ("WEBP", "image/webp", (78, 65, 52, 40)),
            ("JPEG", "image/jpeg", (76, 62, 48, 36)),
        ):
            for quality in qualities:
                buf = io.BytesIO()
                save_kwargs: dict[str, Any] = {"format": fmt, "quality": quality}
                if fmt == "WEBP":
                    save_kwargs["method"] = 4
                else:
                    save_kwargs["optimize"] = True
                try:
                    working.save(buf, **save_kwargs)
                except Exception:
                    break
                encoded = buf.getvalue()
                if best_bytes is None or len(encoded) < len(best_bytes):
                    best_bytes = encoded
                    best_mime = mime
                if len(encoded) <= max_bytes:
                    return encoded, mime

    return best_bytes, best_mime


def extract_pix_e2e_id(text_or_id: str | None) -> str | None:
    """Extrai o identificador EndToEnd (E2E) de comprovantes PIX brasileiros."""
    if not text_or_id:
        return None
    cleaned = str(text_or_id).strip()
    m = re.search(r"\b(E\d{8}\d{12}[A-Za-z0-9]{8,15})\b", cleaned, re.IGNORECASE)
    if m:
        return m.group(1).upper()
    return None


_PT_MONTHS: dict[str, int] = {
    "jan": 1,
    "janeiro": 1,
    "fev": 2,
    "fevereiro": 2,
    "mar": 3,
    "março": 3,
    "marco": 3,
    "abr": 4,
    "abril": 4,
    "mai": 5,
    "maio": 5,
    "jun": 6,
    "junho": 6,
    "jul": 7,
    "julho": 7,
    "ago": 8,
    "agosto": 8,
    "set": 9,
    "setembro": 9,
    "out": 10,
    "outubro": 10,
    "nov": 11,
    "novembro": 11,
    "dez": 12,
    "dezembro": 12,
}


def parse_nfce_datetime(raw: str | None) -> tuple[datetime | None, str]:
    """Retorna (datetime aware, YYYY-MM-DD)."""
    today = timezone.localdate()
    if not raw:
        return None, today.isoformat()

    text = str(raw).strip()

    # Tenta ISO 8601 completo
    try:
        iso_candidate = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_candidate)
        if timezone.is_naive(dt):
            dt = timezone.make_aware(dt, timezone.get_current_timezone())
        return dt, dt.date().isoformat()
    except ValueError:
        pass

    for fmt in (
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d",
    ):
        try:
            dt = datetime.strptime(text[:19], fmt)
            dt = timezone.make_aware(dt, timezone.get_current_timezone())
            return dt, dt.date().isoformat()
        except ValueError:
            continue

    m_date = re.search(r"(\d{2})/(\d{2})/(\d{4})(?:\s+(\d{2}):(\d{2})(?::(\d{2}))?)?", text)
    if m_date:
        day, month, year = int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3))
        hour = int(m_date.group(4) or 12)
        minute = int(m_date.group(5) or 0)
        second = int(m_date.group(6) or 0)
        try:
            dt = datetime(year, month, day, hour, minute, second)
            dt = timezone.make_aware(dt, timezone.get_current_timezone())
            return dt, dt.date().isoformat()
        except ValueError:
            pass

    # Formatos em português: "02 dez 2026", "2 de dezembro de 2026", "02 dez"
    m_pt = re.search(
        r"\b(\d{1,2})\s*(?:de\s+)?([A-Za-zçÇ]+)(?:\s*(?:de\s+|/)?(\d{4}))?\b",
        text,
        re.IGNORECASE,
    )
    if m_pt:
        day = int(m_pt.group(1))
        month_num = _PT_MONTHS.get(m_pt.group(2).lower())
        year = int(m_pt.group(3)) if m_pt.group(3) else today.year
        if month_num:
            try:
                dt = datetime(year, month_num, day, 12, 0, 0)
                dt = timezone.make_aware(dt, timezone.get_current_timezone())
                return dt, dt.date().isoformat()
            except ValueError:
                pass

    # DD/MM sem ano explícito -> assume ano corrente
    m_dm = re.search(r"\b(\d{1,2})/(\d{1,2})\b", text)
    if m_dm:
        day, month_num = int(m_dm.group(1)), int(m_dm.group(2))
        try:
            dt = datetime(today.year, month_num, day, 12, 0, 0)
            dt = timezone.make_aware(dt, timezone.get_current_timezone())
            return dt, dt.date().isoformat()
        except ValueError:
            pass

    return None, today.isoformat()


def infer_receipt_transaction_type(raw_type: Any = None, *texts: str) -> str:
    """Identifica se o comprovante representa entrada (income) ou despesa (expense)."""
    normalized = str(raw_type or "").strip().lower()
    if normalized in {"income", "receita", "entrada", "credit", "credito", "crédito"}:
        return "income"
    if normalized in {"expense", "despesa", "saida", "saída", "debit", "debito", "débito"}:
        return "expense"

    haystack = " ".join(str(t or "") for t in texts).lower()
    income_markers = (
        "pix recebido",
        "você recebeu",
        "voce recebeu",
        "transferência recebida",
        "transferencia recebida",
        "pagamento recebido",
        "ted recebida",
        "doc recebido",
        "crédito em conta",
        "credito em conta",
        "estorno recebido",
    )
    expense_markers = (
        "pix enviado",
        "transferência enviada",
        "transferencia enviada",
        "pagamento efetuado",
        "compra aprovada",
        "nfc-e",
        "cupom fiscal",
    )
    if any(m in haystack for m in income_markers) and not any(m in haystack for m in expense_markers):
        return "income"
    return "expense"


def infer_category_from_nfce(emitente_nome: str = "", itens: list[dict[str, Any]] | None = None) -> str:
    parts = [emitente_nome or ""]
    for item in itens or []:
        if isinstance(item, dict):
            parts.append(str(item.get("descricao", "")))
    haystack = " ".join(parts).lower()

    for slug, keywords in CATEGORY_KEYWORDS:
        if any(kw in haystack for kw in keywords):
            return slug
    return "outros"


def _validate_sefaz_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        raise NfceExtractionError("URL do QR Code da NFC-e não informada.")

    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise NfceExtractionError("URL da NFC-e inválida. Informe uma URL http(s) da SEFAZ.")

    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise NfceExtractionError("Host da URL da NFC-e inválido.")

    # Bloqueia IPs privados/loopback (proteção SSRF)
    try:
        ip_obj = ipaddress.ip_address(hostname)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
            raise NfceExtractionError("Endereço privado não permitido para consulta de NFC-e.")
    except ValueError:
        pass

    if hostname in {"localhost"} or not (
        hostname.endswith(".gov.br")
        or "sefaz" in hostname
        or "nfce" in hostname
        or "fazenda" in hostname
    ):
        raise NfceExtractionError(
            "A URL deve apontar para um portal oficial da SEFAZ (.gov.br)."
        )

    try:
        addr_info = socket.getaddrinfo(hostname, None)
        for info in addr_info:
            resolved_ip = info[4][0]
            ip_obj = ipaddress.ip_address(resolved_ip)
            if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
                raise NfceExtractionError("Destino de rede privado não permitido.")
    except socket.gaierror:
        # Se DNS falhar aqui, requests também tratará ou testes mockados passarão
        pass

    return url


_CURRENCY_TOKEN = r"(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2}|\d+\.\d{2})"


def _extract_taxes_from_text(
    text: str,
    *,
    max_amount: Decimal | None = None,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Extrai tributos federais, estaduais, municipais e total de um texto de cupom/SEFAZ."""
    fed = Decimal("0.00")
    est = Decimal("0.00")
    mun = Decimal("0.00")
    tot = Decimal("0.00")

    def _within_cap(val: Decimal) -> bool:
        if val <= Decimal("0.00"):
            return True
        if max_amount is not None and max_amount > Decimal("0.00") and val > max_amount:
            return False
        return True

    normalized = " ".join((text or "").split())

    # Padrão IBPT discriminado em linha única:
    # Ex: "Trib aprox R$: 4,12 Federal, 7,30 Estadual e 0,00 Municipal"
    # ou "Trib aprox R$: 12,74 Fed e 0,00 Est e 0,00 Mun"
    m_ibpt = re.search(
        rf"{_CURRENCY_TOKEN}\s*(?:Federal|Fed\.?)\b[,;\se]+(?:R\$\s*)?{_CURRENCY_TOKEN}\s*(?:Estadual|Est\.?)\b(?:\s*(?:e|,)\s*(?:R\$\s*)?{_CURRENCY_TOKEN}\s*(?:Municipal|Mun\.?)\b)?",
        normalized,
        re.IGNORECASE,
    )
    if m_ibpt:
        c_fed = parse_br_decimal(m_ibpt.group(1))
        c_est = parse_br_decimal(m_ibpt.group(2))
        c_mun = parse_br_decimal(m_ibpt.group(3)) if m_ibpt.group(3) else Decimal("0.00")
        if _within_cap(c_fed):
            fed = c_fed
        if _within_cap(c_est):
            est = c_est
        if _within_cap(c_mun):
            mun = c_mun

    # Padrão com rótulo antes do valor: "Federal: R$ 4,12" / "Fed: R$ 12,74"
    if fed == Decimal("0.00"):
        m_fed = re.search(
            rf"\b(?:Tributo\s+)?(?:Federal|Fed\.?)\b\s*[:=-]?\s*R?\$?\s*{_CURRENCY_TOKEN}",
            normalized,
            re.IGNORECASE,
        )
        if m_fed:
            c_fed = parse_br_decimal(m_fed.group(1))
            if _within_cap(c_fed):
                fed = c_fed
    if est == Decimal("0.00"):
        m_est = re.search(
            rf"\b(?:Tributo\s+)?(?:Estadual|Est\.?)\b\s*[:=-]?\s*R?\$?\s*{_CURRENCY_TOKEN}",
            normalized,
            re.IGNORECASE,
        )
        if m_est:
            c_est = parse_br_decimal(m_est.group(1))
            if _within_cap(c_est):
                est = c_est
    if mun == Decimal("0.00"):
        m_mun = re.search(
            rf"\b(?:Tributo\s+)?(?:Municipal|Mun\.?)\b\s*[:=-]?\s*R?\$?\s*{_CURRENCY_TOKEN}",
            normalized,
            re.IGNORECASE,
        )
        if m_mun:
            c_mun = parse_br_decimal(m_mun.group(1))
            if _within_cap(c_mun):
                mun = c_mun

    # Padrão total aproximado (Lei 12.741/2012 / SVRS / SP / MG)
    # Limita a distância após o rótulo e exige valor decimal (evita capturar nº da nota/protocolo/CEP).
    for pat in (
        rf"Tributos?\s+Totais?\s+Incidentes(?:\s*\([^)]{{0,50}}\))?\s*[:=-]?\s*(?:R\$\s*)?{_CURRENCY_TOKEN}",
        rf"Valor\s+aproximado\s+dos\s+tributos(?:\s*\([^)]{{0,50}}\))?\s*[:=-]?\s*(?:R\$\s*)?{_CURRENCY_TOKEN}",
        rf"Informa[cç][aã]o\s+dos\s+Tributos\s+Totais(?:\s*\([^)]{{0,50}}\))?\s*[:=-]?\s*(?:R\$\s*)?{_CURRENCY_TOKEN}",
        rf"Total\s+(?:aproximado\s+)?(?:de\s+)?tributos(?:\s*\([^)]{{0,50}}\))?\s*[:=-]?\s*(?:R\$\s*)?{_CURRENCY_TOKEN}",
        rf"Trib\.?\s*aprox\.?\s*(?:R\$\s*)?[:=-]?\s*(?:R\$\s*)?{_CURRENCY_TOKEN}",
    ):
        m_tot = re.search(pat, normalized, re.IGNORECASE)
        if m_tot:
            candidate = parse_br_decimal(m_tot.group(1))
            if _within_cap(candidate) and candidate > tot:
                tot = candidate

    computed_tot = compute_tributo_total(fed, est, mun, tot, max_amount=max_amount)
    return fed, est, mun, computed_tot


def parse_nfce_xml(xml_content: str, url: str = "") -> dict[str, Any]:
    """Faz parse de XML oficial da NFC-e (<nfeProc> ou <NFe>)."""
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError as exc:
        raise NfceExtractionError(f"XML da NFC-e inválido: {exc}") from exc

    def _strip_ns(tag: str) -> str:
        return tag.split("}", 1)[-1] if "}" in tag else tag

    def _find_first(node: ET.Element, name: str) -> ET.Element | None:
        for el in node.iter():
            if _strip_ns(el.tag) == name:
                return el
        return None

    def _find_text(node: ET.Element | None, name: str) -> str:
        if node is None:
            return ""
        el = _find_first(node, name)
        return (el.text or "").strip() if el is not None else ""

    inf_nfe = _find_first(root, "infNFe")
    if inf_nfe is None:
        raise NfceExtractionError("Estrutura <infNFe> não encontrada no XML.")

    chave = None
    inf_id = inf_nfe.attrib.get("Id", "")
    if inf_id:
        chave = extract_chave_acesso(inf_id)
    if not chave and url:
        chave = extract_chave_acesso(url)

    emit = _find_first(inf_nfe, "emit")
    emitente_nome = _find_text(emit, "xNome") or _find_text(emit, "xFant")
    emitente_cnpj = normalize_cnpj(_find_text(emit, "CNPJ"))

    dh_emi = _find_text(_find_first(inf_nfe, "ide"), "dhEmi") or _find_text(
        _find_first(inf_nfe, "ide"), "dEmi"
    )
    dt_emissao, date_str = parse_nfce_datetime(dh_emi)

    icms_tot = _find_first(inf_nfe, "ICMSTot")
    valor_total = parse_br_decimal(_find_text(icms_tot, "vNF"))
    v_tot_trib = parse_br_decimal(_find_text(icms_tot, "vTotTrib"))

    inf_cpl = _find_text(_find_first(inf_nfe, "infAdic"), "infCpl")
    tax_cap = valor_total if valor_total > Decimal("0.00") else None
    fed, est, mun, computed_tot = _extract_taxes_from_text(inf_cpl, max_amount=tax_cap)
    tributo_total = compute_tributo_total(
        fed,
        est,
        mun,
        max(v_tot_trib, computed_tot),
        max_amount=tax_cap,
    )

    forma_pagamento = ""
    det_pag = _find_first(inf_nfe, "detPag")
    if det_pag is not None:
        t_pag = _find_text(det_pag, "tPag")
        forma_pagamento = PAYMENT_METHOD_MAP.get(t_pag, t_pag)

    itens: list[dict[str, Any]] = []
    for el in inf_nfe:
        if _strip_ns(el.tag) == "det":
            prod = _find_first(el, "prod")
            if prod is None:
                continue
            itens.append(
                {
                    "descricao": _find_text(prod, "xProd"),
                    "codigo": _find_text(prod, "cProd"),
                    "quantidade": float(parse_br_decimal(_find_text(prod, "qCom") or "1")),
                    "unidade": _find_text(prod, "uCom") or "UN",
                    "valor_unitario": float(parse_br_decimal(_find_text(prod, "vUnCom"))),
                    "valor_total": float(parse_br_decimal(_find_text(prod, "vProd"))),
                }
            )

    from .phase2_service import detect_bank_hint, detect_installment_info

    bank_hint = detect_bank_hint(emitente_nome, forma_pagamento, inf_cpl)
    inst_count, inst_num, _ = detect_installment_info(None, None, forma_pagamento, inf_cpl)

    category = infer_category_from_nfce(emitente_nome, itens)
    return _finalize_nfce_payload(
        {
            "valor_total": valor_total,
            "tributo_federal": fed,
            "tributo_estadual": est,
            "tributo_municipal": mun,
            "tributo_total": tributo_total,
            "emitente_nome": emitente_nome,
            "emitente_cnpj": emitente_cnpj,
            "data_emissao": dt_emissao.isoformat() if dt_emissao else date_str,
            "date": date_str,
            "chave_acesso": chave,
            "pix_e2e_id": None,
            "forma_pagamento": forma_pagamento,
            "bank_hint": bank_hint,
            "installment_count": inst_count,
            "installment_number": inst_num,
            "itens": itens,
            "nfce_url": url,
            "category": category,
            "source": "sefaz_xml",
        }
    )


def parse_nfce_html(html_content: str, url: str = "") -> dict[str, Any]:
    """Faz parse de páginas HTML dos portais SEFAZ NFC-e (SVRS/RS, SP, MG, RJ, PR, etc.)."""
    soup = BeautifulSoup(html_content or "", "html.parser")
    full_text = " ".join(soup.get_text(" ", strip=True).split())

    # Emitente Nome
    emitente_nome = ""
    for selector in ("#u20", ".txtTopo", ".emitente", "div#conteudo .txtCenter b", "h4"):
        el = soup.select_one(selector)
        if el and el.get_text(strip=True):
            candidate = " ".join(el.get_text(" ", strip=True).split())
            if "CNPJ" not in candidate.upper() and len(candidate) > 2:
                emitente_nome = candidate[:200]
                break

    # Emitente CNPJ
    emitente_cnpj = ""
    m_cnpj = re.search(r"CNPJ\s*:?\s*(\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2})", full_text, re.I)
    if m_cnpj:
        emitente_cnpj = normalize_cnpj(m_cnpj.group(1))

    # Chave de acesso
    chave = None
    chave_el = soup.select_one(".chave")
    if chave_el:
        chave = extract_chave_acesso(chave_el.get_text(" ", strip=True))
    if not chave:
        chave = extract_chave_acesso(full_text) or extract_chave_acesso(url)

    # Data de emissão
    m_emi = re.search(
        r"Emiss[ãa]o\s*:?\s*(\d{2}/\d{2}/\d{4}(?:\s+\d{2}:\d{2}(?::\d{2})?)?)",
        full_text,
        re.IGNORECASE,
    )
    dt_emissao, date_str = parse_nfce_datetime(m_emi.group(1) if m_emi else None)

    # Valor total
    valor_total = Decimal("0.00")
    for sel in (".totalNumb.txtMax", "#totalNota .totalNumb", ".valorTotal"):
        el = soup.select_one(sel)
        if el:
            val = parse_br_decimal(el.get_text(strip=True))
            if val > Decimal("0.00"):
                valor_total = val
                break
    if valor_total == Decimal("0.00"):
        for pat in (
            r"Valor\s+a\s+pagar\s*R?\$?\s*:?\s*([\d.,]+)",
            r"Valor\s+total\s*R?\$?\s*:?\s*([\d.,]+)",
        ):
            m_val = re.search(pat, full_text, re.IGNORECASE)
            if m_val:
                valor_total = parse_br_decimal(m_val.group(1))
                if valor_total > Decimal("0.00"):
                    break

    # Forma de pagamento
    forma_pagamento = ""
    tx_els = soup.select("label.tx, .tx")
    for el in tx_els:
        txt = " ".join(el.get_text(" ", strip=True).split())
        if txt and "forma de pagamento" not in txt.lower():
            forma_pagamento = txt[:80]
            break
    if not forma_pagamento:
        m_pag = re.search(
            r"Forma\s+de\s+pagamento\s*:?\s*([A-Za-zÀ-ú\s]+?)(?:\s+Valor\s+pago|\s+R\$|\s+\d|$)",
            full_text,
            re.IGNORECASE,
        )
        if m_pag:
            forma_pagamento = m_pag.group(1).strip()[:80]

    # Tributos (SVRS .txtObs / #infos primeiro para evitar números de protocolo/NF)
    tax_cap = valor_total if valor_total > Decimal("0.00") else None
    obs_text = " ".join(
        el.get_text(" ", strip=True) for el in soup.select("#linhaTrib, .txtObs, #infos")
    )
    fed, est, mun, tributo_total = _extract_taxes_from_text(obs_text, max_amount=tax_cap)
    if tributo_total == Decimal("0.00"):
        fed, est, mun, tributo_total = _extract_taxes_from_text(full_text, max_amount=tax_cap)
    if tributo_total == Decimal("0.00"):
        obs_span = soup.select_one(".totalNumb.txtObs")
        if obs_span:
            tributo_total = compute_tributo_total(
                fed,
                est,
                mun,
                parse_br_decimal(obs_span.get_text(strip=True)),
                max_amount=tax_cap,
            )

    # Itens (#tabResult tr)
    itens: list[dict[str, Any]] = []
    for row in soup.select("#tabResult tr"):
        desc_el = row.select_one(".txtTit")
        if not desc_el:
            continue
        desc = " ".join(desc_el.get_text(" ", strip=True).split())
        cod_el = row.select_one(".RCod")
        qtd_el = row.select_one(".Rqtd")
        un_el = row.select_one(".RUN")
        vun_el = row.select_one(".RvlUnit")
        vtot_el = row.select_one(".valor")

        qtd = parse_br_decimal(qtd_el.get_text(strip=True) if qtd_el else "1")
        if qtd <= Decimal("0.00"):
            qtd = Decimal("1.00")
        v_unit = parse_br_decimal(vun_el.get_text(strip=True) if vun_el else "0")
        v_tot = parse_br_decimal(vtot_el.get_text(strip=True) if vtot_el else "0")
        codigo = ""
        if cod_el:
            m_cod = re.search(r"(\d+)", cod_el.get_text(strip=True))
            codigo = m_cod.group(1) if m_cod else ""
        unidade = "UN"
        if un_el:
            un_txt = un_el.get_text(strip=True).replace("UN:", "").strip()
            if un_txt:
                unidade = un_txt[:10]

        itens.append(
            {
                "descricao": desc,
                "codigo": codigo,
                "quantidade": float(qtd),
                "unidade": unidade,
                "valor_unitario": float(v_unit),
                "valor_total": float(v_tot),
            }
        )

    from .phase2_service import detect_bank_hint, detect_installment_info

    bank_hint = detect_bank_hint(emitente_nome, forma_pagamento, obs_text)
    inst_count, inst_num, _ = detect_installment_info(None, None, forma_pagamento, obs_text)

    category = infer_category_from_nfce(emitente_nome, itens)
    return _finalize_nfce_payload(
        {
            "valor_total": valor_total,
            "tributo_federal": fed,
            "tributo_estadual": est,
            "tributo_municipal": mun,
            "tributo_total": tributo_total,
            "emitente_nome": emitente_nome,
            "emitente_cnpj": emitente_cnpj,
            "data_emissao": dt_emissao.isoformat() if dt_emissao else date_str,
            "date": date_str,
            "chave_acesso": chave,
            "pix_e2e_id": extract_pix_e2e_id(full_text),
            "forma_pagamento": forma_pagamento,
            "bank_hint": bank_hint,
            "installment_count": inst_count,
            "installment_number": inst_num,
            "itens": itens,
            "nfce_url": url,
            "category": category,
            "source": "sefaz_html",
        }
    )


def parse_nfce_text(raw_text: str) -> dict[str, Any]:
    """Parser determinístico para texto colado ou OCR bruto de cupom fiscal."""
    text = (raw_text or "").strip()
    if not text:
        raise NfceExtractionError("Texto do cupom vazio.")

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    emitente_nome = ""
    for ln in lines[:5]:
        if "CNPJ" not in ln.upper() and "CUPOM" not in ln.upper() and "DANFE" not in ln.upper():
            emitente_nome = ln[:200]
            break

    m_cnpj = re.search(r"CNPJ\s*:?\s*(\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2})", text, re.I)
    emitente_cnpj = normalize_cnpj(m_cnpj.group(1)) if m_cnpj else ""

    chave = extract_chave_acesso(text)
    pix_e2e_id = extract_pix_e2e_id(text)
    m_date = re.search(r"(\d{2}/\d{2}/\d{4}(?:\s+\d{2}:\d{2}(?::\d{2})?)?)", text)
    dt_emissao, date_str = parse_nfce_datetime(m_date.group(1) if m_date else None)

    valor_total = Decimal("0.00")
    for pat in (
        r"Valor\s+a\s+pagar\s*R?\$?\s*:?\s*([\d.,]+)",
        r"Valor\s+total\s*R?\$?\s*:?\s*([\d.,]+)",
        r"TOTAL\s*R?\$?\s*:?\s*([\d.,]+)",
    ):
        m_tot = re.search(pat, text, re.IGNORECASE)
        if m_tot:
            val = parse_br_decimal(m_tot.group(1))
            if val > valor_total:
                valor_total = val

    fed, est, mun, tributo_total = _extract_taxes_from_text(
        text,
        max_amount=valor_total if valor_total > Decimal("0.00") else None,
    )

    forma_pagamento = ""
    for kw in ("Cartão de Crédito", "Cartão de Débito", "Pix", "Dinheiro", "Vale Alimentação"):
        if kw.lower() in text.lower():
            forma_pagamento = kw
            break

    from .phase2_service import detect_bank_hint, detect_installment_info

    bank_hint = detect_bank_hint(text, emitente_nome, forma_pagamento)
    inst_count, inst_num, per_amount = detect_installment_info(None, None, text, forma_pagamento)
    if valor_total == Decimal("0.00") and inst_count and per_amount:
        valor_total = (per_amount * inst_count).quantize(Decimal("0.01"))

    category = infer_category_from_nfce(emitente_nome, [])
    tx_type = infer_receipt_transaction_type(None, text)
    return _finalize_nfce_payload(
        {
            "type": tx_type,
            "valor_total": valor_total,
            "tributo_federal": fed,
            "tributo_estadual": est,
            "tributo_municipal": mun,
            "tributo_total": tributo_total,
            "emitente_nome": emitente_nome,
            "emitente_cnpj": emitente_cnpj,
            "data_emissao": dt_emissao.isoformat() if dt_emissao else date_str,
            "date": date_str,
            "chave_acesso": chave,
            "pix_e2e_id": pix_e2e_id,
            "forma_pagamento": forma_pagamento,
            "bank_hint": bank_hint,
            "installment_count": inst_count,
            "installment_number": inst_num,
            "itens": [],
            "nfce_url": "",
            "category": category,
            "source": "text_parser",
        }
    )


def extract_nfce_from_url(url: str) -> dict[str, Any]:
    """Consulta URL de QR Code da SEFAZ e extrai dados estruturados da NFC-e."""
    safe_url = _validate_sefaz_url(url)

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 14; SM-A346M) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "pt-BR,pt;q=0.9",
    }

    try:
        response = requests.get(
            safe_url,
            headers=headers,
            timeout=NFCE_TIMEOUT_SECONDS,
            allow_redirects=True,
        )
        response.raise_for_status()
    except requests.exceptions.SSLError:
        # Alguns portais estaduais da SEFAZ possuem cadeia ICP-Brasil incompleta no container
        try:
            response = requests.get(
                safe_url,
                headers=headers,
                timeout=NFCE_TIMEOUT_SECONDS,
                allow_redirects=True,
                verify=False,  # noqa: S501
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            raise NfceExtractionError(f"Não foi possível consultar a SEFAZ: {exc}") from exc
    except requests.RequestException as exc:
        raise NfceExtractionError(f"Não foi possível consultar a SEFAZ: {exc}") from exc

    body = response.text or ""
    if "<nfeProc" in body or "<infNFe" in body:
        return parse_nfce_xml(body, url=safe_url)

    parsed = parse_nfce_html(body, url=safe_url)
    if parsed["valor_total"] == "0.00" and _has_ai_credentials():
        # Tenta enriquecer via IA caso o HTML estadual tenha layout não padrão
        soup = BeautifulSoup(body, "html.parser")
        plain = " ".join(soup.get_text(" ", strip=True).split())[:8000]
        if plain:
            try:
                ai_parsed = extract_nfce_with_ai(text=plain, nfce_url=safe_url)
                if not ai_parsed.get("chave_acesso") and parsed.get("chave_acesso"):
                    ai_parsed["chave_acesso"] = parsed["chave_acesso"]
                return ai_parsed
            except NfceExtractionError:
                pass
    return parsed


def _get_ai_keys() -> dict[str, str]:
    gemini = (
        getattr(settings, "GEMINI_API_KEY", "")
        or getattr(settings, "GOOGLE_API_KEY", "")
        or os.getenv("GEMINI_API_KEY", "")
        or os.getenv("GOOGLE_API_KEY", "")
        or os.getenv("GOOGLE_GEMINI_API_KEY", "")
        or os.getenv("GEMINI_KEY", "")
    ).strip()
    openai = (
        getattr(settings, "OPENAI_API_KEY", "") or os.getenv("OPENAI_API_KEY", "")
    ).strip()
    groq = (
        getattr(settings, "GROQ_API_KEY", "") or os.getenv("GROQ_API_KEY", "")
    ).strip()
    openrouter = (
        getattr(settings, "OPENROUTER_API_KEY", "") or os.getenv("OPENROUTER_API_KEY", "")
    ).strip()
    lovable = (
        getattr(settings, "LOVABLE_API_KEY", "") or os.getenv("LOVABLE_API_KEY", "")
    ).strip()
    return {
        "gemini": gemini,
        "groq": groq,
        "openrouter": openrouter,
        "openai": openai,
        "lovable": lovable,
    }


def _has_ai_credentials() -> bool:
    keys = _get_ai_keys()
    return any(keys.values())


def _resolve_provider_order() -> list[str]:
    keys = _get_ai_keys()
    preferred = (
        getattr(settings, "NFCE_AI_PROVIDER", "")
        or getattr(settings, "AI_PROVIDER", "")
        or os.getenv("NFCE_AI_PROVIDER", "")
        or os.getenv("AI_PROVIDER", "")
        or ""
    ).strip().lower()

    default_order = ["gemini", "groq", "openrouter", "openai", "lovable"]
    if preferred in default_order:
        ordered = [preferred] + [p for p in default_order if p != preferred]
    else:
        ordered = default_order
    return [p for p in ordered if keys.get(p)]


def get_ai_diagnostics() -> dict[str, Any]:
    """Retorna apenas flags booleanas e nomes de provedor/modelo (sem segredos)."""
    keys = _get_ai_keys()
    providers = _resolve_provider_order()
    primary = providers[0] if providers else None
    return {
        "gemini_configured": bool(keys["gemini"]),
        "groq_configured": bool(keys["groq"]),
        "openrouter_configured": bool(keys["openrouter"]),
        "openai_configured": bool(keys["openai"]),
        "lovable_configured": bool(keys["lovable"]),
        "multimodal_provider_configured": bool(providers),
        "active_ai_provider": primary,
        "vision_model": _resolve_vision_model(primary) if primary else None,
    }


RETIRED_GEMINI_MODEL_TOKENS = ("gemini-1.0", "gemini-1.5", "gemini-pro", "gemini-2.0-flash-exp")
RETIRED_GROQ_MODELS: frozenset[str] = frozenset(
    {
        "llama-3.3-70b-versatile",
        "llama-3.1-8b-instant",
        "llama3-70b-8192",
        "llama3-8b-8192",
    }
)


def _is_valid_gemini_model(model_name: str) -> bool:
    lowered = (model_name or "").strip().lower()
    if not lowered or "gemini" not in lowered:
        return False
    return not any(token in lowered for token in RETIRED_GEMINI_MODEL_TOKENS)


GROQ_VISION_FALLBACK_MODELS: tuple[str, ...] = (
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "qwen/qwen3.8-27b",
    "qwen/qwen3.6-27b",
    "llama-3.2-90b-vision-preview",
    "llama-3.2-11b-vision-preview",
)
GROQ_TEXT_FALLBACK_MODELS: tuple[str, ...] = (
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
)
OPENROUTER_VISION_FALLBACK_MODELS: tuple[str, ...] = (
    "openrouter/free",
    "google/gemma-4-31b-it:free",
    "google/gemma-3-27b-it:free",
    "qwen/qwen3.8-27b:free",
)
_GROQ_LIVE_DISCOVERY_PRIORITY: tuple[str, ...] = (
    "llama-4-maverick",
    "qwen3.8",
    "qwen3.6",
    "qwen2.5-vl",
    "vision",
    "llama-4-scout",
    "llama-4",
)
_GROQ_TEXT_LIVE_DISCOVERY_PRIORITY: tuple[str, ...] = (
    "gpt-oss-120b",
    "gpt-oss-20b",
    "qwen3.8",
    "qwen3.6",
    "qwen3",
    "llama-4-maverick",
    "llama-4-scout",
    "llama-4",
    "llama",
)


class _ModelUnavailableError(NfceExtractionError):
    """Indica que o modelo solicitado não existe, foi descontinuado ou está indisponível para a conta."""


def _is_model_unavailable_error(status_code: int, detail: str = "") -> bool:
    lowered = (detail or "").lower()
    if status_code == 404:
        return True
    return any(
        token in lowered
        for token in (
            "does not exist",
            "do not have access",
            "model_not_found",
            "model not found",
            "model_decommissioned",
            "decommissioned",
            "no endpoints found",
            "not a valid model",
        )
    )


def _get_candidate_vision_models(provider: str) -> list[str]:
    explicit_nfce_model = (getattr(settings, "NFCE_VISION_MODEL", "") or os.getenv("NFCE_VISION_MODEL", "") or "").strip()
    explicit_groq_model = (getattr(settings, "GROQ_VISION_MODEL", "") or os.getenv("GROQ_VISION_MODEL", "") or "").strip()
    explicit_openrouter_model = (
        getattr(settings, "OPENROUTER_VISION_MODEL", "") or os.getenv("OPENROUTER_VISION_MODEL", "") or ""
    ).strip()
    configured = (getattr(settings, "AI_MODEL", "") or os.getenv("AI_MODEL", "") or "").strip()
    lowered = configured.lower()

    candidates: list[str] = []

    def _add(model_name: str) -> None:
        cleaned = (model_name or "").strip()
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)

    if provider == "gemini":
        if explicit_nfce_model and _is_valid_gemini_model(explicit_nfce_model):
            _add(explicit_nfce_model)
        if configured and _is_valid_gemini_model(configured):
            _add(configured)
        _add("gemini-2.5-flash")
        return candidates

    if provider == "groq":
        _add(explicit_groq_model)
        _add(explicit_nfce_model)
        if configured and any(x in lowered for x in ("llama-4", "scout", "maverick", "vision", "qwen3.8", "qwen3.6", "qwen2.5-vl")):
            _add(configured)
        for fallback in GROQ_VISION_FALLBACK_MODELS:
            _add(fallback)
        return candidates

    if provider == "openrouter":
        _add(explicit_openrouter_model)
        _add(explicit_nfce_model)
        if configured and "/" in configured and not configured.startswith("openai/gpt-"):
            _add(configured)
        for fallback in OPENROUTER_VISION_FALLBACK_MODELS:
            _add(fallback)
        return candidates

    if provider == "openai":
        _add(explicit_nfce_model)
        if configured and not any(x in lowered for x in ("gemini", "llama", "qwen", "mistral", "ollama")):
            _add(configured.split("/", 1)[-1] if configured.startswith("openai/") else configured)
        _add("gpt-4o-mini")
        _add("gpt-4.1-mini")
        return candidates

    if provider == "lovable":
        _add(explicit_nfce_model)
        if configured and not any(x in lowered for x in ("llama", "qwen", "mistral", "ollama")):
            _add(configured)
        _add("openai/gpt-5.5")
        return candidates

    _add(explicit_nfce_model)
    _add(configured)
    return candidates


def _resolve_vision_model(provider: str) -> str:
    candidates = _get_candidate_vision_models(provider)
    return candidates[0] if candidates else ""


def _get_candidate_text_models(provider: str) -> list[str]:
    if provider == "groq":
        explicit_groq_text = (
            getattr(settings, "GROQ_TEXT_MODEL", "")
            or os.getenv("GROQ_TEXT_MODEL", "")
            or os.getenv("GROQ_MODEL", "")
            or ""
        ).strip()
        configured = (getattr(settings, "AI_MODEL", "") or os.getenv("AI_MODEL", "") or "").strip()
        lowered = configured.lower()

        candidates: list[str] = []

        def _add(model_name: str) -> None:
            cleaned = (model_name or "").strip()
            if (
                cleaned
                and cleaned.lower() not in RETIRED_GROQ_MODELS
                and cleaned not in candidates
            ):
                candidates.append(cleaned)

        _add(explicit_groq_text)
        if configured and any(
            x in lowered
            for x in ("gpt-oss", "qwen", "llama", "deepseek", "gemma", "mixtral", "kimi")
        ):
            _add(configured)
        for fallback in GROQ_TEXT_FALLBACK_MODELS:
            _add(fallback)
        return candidates

    return _get_candidate_vision_models(provider)


def _format_provider_http_error(provider_label: str, status_code: int, detail: str) -> str:
    clean_detail = (detail or "").strip()
    if clean_detail:
        ending = "" if clean_detail.endswith((".", "!", "?")) else "."
        return f"{provider_label} retornou erro ({status_code}): {clean_detail}{ending}"
    return f"{provider_label} retornou erro ({status_code})."


def format_gemini_http_error(status_code: int, detail: str) -> str:
    lowered = (detail or "").lower()
    if status_code == 403 and any(
        token in lowered for token in ("free tier is not available", "billing", "paid tier")
    ):
        return (
            "Gemini bloqueou este projeto (403 — free tier indisponível no projeto GCP vinculado). "
            "Gere uma nova GEMINI_API_KEY em um projeto limpo no Google AI Studio "
            "(aistudio.google.com/apikey) sem faturamento restrito/organização bloqueada, "
            "ou configure GROQ_API_KEY / OPENROUTER_API_KEY como alternativa gratuita."
        )
    return _format_provider_http_error("Gemini", status_code, detail)


def _sniff_image_mime(image_bytes: bytes, declared_mime: str = "") -> str:
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    if image_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    clean = (declared_mime or "").split(";")[0].strip().lower()
    return "image/jpeg" if clean == "image/jpg" else clean


def _prepare_receipt_image(image_bytes: bytes, mime_type: str) -> tuple[bytes, str]:
    detected = _sniff_image_mime(image_bytes, mime_type)
    if detected in {"image/jpeg", "image/png", "image/webp"}:
        return image_bytes, detected

    # Se vier HEIC/GIF/BMP/application/octet-stream (ex.: print mobile sem MIME), normaliza via Pillow
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            elif img.mode == "L":
                img = img.convert("RGB")
            img.thumbnail((1600, 1600))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=85, optimize=True)
            return buf.getvalue(), "image/jpeg"
    except Exception as exc:
        if detected and detected not in ALLOWED_RECEIPT_MIME_TYPES:
            raise NfceExtractionError(
                "Formato de imagem não suportado. Envie JPG, PNG ou WebP."
            ) from exc
        return image_bytes, detected or "image/jpeg"


def _extract_provider_error_detail(resp: requests.Response) -> str:
    def _clean(raw_msg: str) -> str:
        collapsed = re.sub(r"\s+", " ", (raw_msg or "").strip())
        if len(collapsed) <= 240:
            return collapsed
        return collapsed[:237].rstrip(" .") + "..."

    try:
        payload = resp.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict) and err.get("message"):
                return _clean(str(err["message"]))
            if isinstance(err, str) and err.strip():
                return _clean(err)
            if isinstance(payload.get("message"), str):
                return _clean(payload["message"])
    except Exception:
        pass
    return ""


def _strip_json_fences(raw: str) -> str:
    txt = (raw or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt)
        txt = re.sub(r"\s*```$", "", txt)
    return txt.strip()


def extract_nfce_with_ai(
    *,
    image_bytes: bytes | None = None,
    mime_type: str = "image/jpeg",
    text: str = "",
    nfce_url: str = "",
) -> dict[str, Any]:
    """Extrai campos de NFC-e/print via LLM/Visão multimodal usando o provedor configurado."""
    if image_bytes is not None:
        if len(image_bytes) == 0:
            raise NfceExtractionError("A imagem enviada está vazia.")
        if len(image_bytes) > MAX_RECEIPT_IMAGE_BYTES:
            raise NfceExtractionError("A imagem excede o limite de 10 MB.")
        image_bytes, mime_type = _prepare_receipt_image(image_bytes, mime_type)

    today_local = timezone.localdate()
    prompt = (
        "Extraia os dados financeiros/fiscais deste cupom fiscal, NFC-e ou print de comprovante (PIX, cartão, transferência ou loja) brasileiro e responda "
        "EXCLUSIVAMENTE com um JSON válido (sem markdown), com as chaves:\n"
        "{\n"
        '  "type": "expense" | "income",\n'
        '  "valor_total": number,\n'
        '  "tributo_federal": number,\n'
        '  "tributo_estadual": number,\n'
        '  "tributo_municipal": number,\n'
        '  "tributo_total": number,\n'
        '  "emitente_nome": string,\n'
        '  "emitente_cnpj": string,\n'
        '  "data_emissao": "YYYY-MM-DDTHH:MM:SS" ou "YYYY-MM-DD" ou null,\n'
        '  "chave_acesso": string (44 dígitos ou null),\n'
        '  "e2e_id": string (ID/Código E2E da transação PIX iniciando com E..., ou null),\n'
        '  "forma_pagamento": string,\n'
        '  "banco_detectado": string (nome do banco/carteira/cartão visível, ex.: "Nubank", "Itaú", "Inter", ou null),\n'
        '  "parcelas": number (total de parcelas se parcelado, ex.: 3 para "3x de R$ 139,90", ou null),\n'
        '  "parcela_atual": number (parcela atual se indicada, ex.: 1 em "1/3", ou null),\n'
        '  "categoria": "alimentacao|transporte|moradia|saude|educacao|lazer|investimentos|outros",\n'
        '  "confidence": "high" | "low",\n'
        '  "confidence_reason": string,\n'
        '  "itens": [{"descricao": string, "quantidade": number, "valor_unitario": number, "valor_total": number}]\n'
        "}\n"
        "Regras:\n"
        f"- Data de referência de hoje: {today_local.isoformat()} (ano corrente {today_local.year}). Se o comprovante exibir apenas dia/mês sem ano explícito (ex.: 02/12 ou 02 dez), use o ano {today_local.year}; se não houver data visível, use null.\n"
        "- Para prints de PIX, transferência ou comprovante bancário sem tributos, use tributo_federal/estadual/municipal/total = 0 e informe em emitente_nome o recebedor/estabelecimento (ou remetente se for PIX recebido).\n"
        "- Se houver indicação de parcelamento (ex.: 3x de R$ 139,90 ou Parcelado em 6x), informe parcelas=N (ex.: 3) e valor_total como o valor TOTAL da compra (ex.: 419.70).\n"
        "- Identifique em banco_detectado o banco/instituição ou carteira visível no cabeçalho/rodapé (ex.: Nubank, Itaú, Inter, Bradesco, Santander, Banco do Brasil, Caixa, C6 Bank, PicPay, Mercado Pago).\n"
        "- Use type=\"income\" apenas quando o comprovante mostrar claramente entrada/recebimento para o titular (ex.: \"Pix recebido\", \"Você recebeu\", \"Transferência recebida\", \"Crédito em conta\"). Para compras, cupons NFC-e ou pagamentos/PIX enviado, use type=\"expense\".\n"
        "- Se o cupom trouxer apenas o total aproximado de tributos (Lei 12.741/IBPT) sem detalhar Federal/Estadual/Municipal, preencha os três com 0 e coloque o valor em tributo_total.\n"
        "- Se trouxer Federal, Estadual e Municipal, informe cada um e some em tributo_total.\n"
        "- tributo_total NUNCA pode ser maior que valor_total nem confundido com nº da nota, protocolo, CEP ou código IBPT.\n"
        "- Não abrevie nem corte emitente_nome.\n"
        "- Defina confidence=\"low\" apenas se a imagem estiver cortada, borrada, ilegível ou sem valor total/estabelecimento/recebedor claros; caso contrário, confidence=\"high\".\n"
        "- Use 0 para valores numéricos não encontrados."
    )
    if text:
        prompt += f"\n\nConteúdo do cupom:\n{text[:10000]}"

    raw_json_str: str | None = None

    keys = _get_ai_keys()
    providers = _resolve_provider_order()

    if not providers:
        if text:
            return parse_nfce_text(text)
        raise NfceExtractionError(
            "Nenhum provedor multimodal de IA configurado no backend (GEMINI_API_KEY, GROQ_API_KEY, OPENROUTER_API_KEY, OPENAI_API_KEY ou LOVABLE_API_KEY)."
        )

    provider_errors: list[str] = []
    rate_limit_error: NfceRateLimitError | None = None
    for provider in providers:
        try:
            if provider == "gemini":
                raw_json_str = _call_gemini_vision(keys["gemini"], prompt, image_bytes, mime_type)
            elif provider == "groq":
                raw_json_str = _call_openai_compatible_with_fallback(
                    provider="groq",
                    base_url="https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {keys['groq']}"},
                    prompt=prompt,
                    image_bytes=image_bytes,
                    mime_type=mime_type,
                    api_key=keys["groq"],
                )
            elif provider == "openrouter":
                raw_json_str = _call_openai_compatible_with_fallback(
                    provider="openrouter",
                    base_url="https://openrouter.ai/api/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {keys['openrouter']}",
                        "HTTP-Referer": "https://lv-finance-ia.vercel.app",
                        "X-Title": "LV Finance IA",
                    },
                    prompt=prompt,
                    image_bytes=image_bytes,
                    mime_type=mime_type,
                )
            elif provider == "lovable":
                raw_json_str = _call_openai_compatible_with_fallback(
                    provider="lovable",
                    base_url="https://ai.gateway.lovable.dev/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {keys['lovable']}",
                        "Lovable-API-Key": keys["lovable"],
                    },
                    prompt=prompt,
                    image_bytes=image_bytes,
                    mime_type=mime_type,
                )
            elif provider == "openai":
                raw_json_str = _call_openai_compatible_with_fallback(
                    provider="openai",
                    base_url="https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {keys['openai']}"},
                    prompt=prompt,
                    image_bytes=image_bytes,
                    mime_type=mime_type,
                )
            if raw_json_str:
                break
        except NfceRateLimitError as exc:
            if rate_limit_error is None:
                rate_limit_error = exc
            provider_errors.append(str(exc))
            raw_json_str = None
        except NfceExtractionError as exc:
            provider_errors.append(str(exc))
            raw_json_str = None
        except requests.RequestException as exc:
            provider_errors.append(f"{provider}: falha de comunicação ({exc}).")
            raw_json_str = None

    if not raw_json_str:
        if text:
            return parse_nfce_text(text)
        if rate_limit_error is not None:
            raise rate_limit_error
        raise NfceExtractionError(provider_errors[0] if provider_errors else "Falha ao chamar provedor de IA.")

    try:
        parsed = json.loads(_strip_json_fences(raw_json_str or ""))
        if isinstance(parsed, list) and len(parsed) > 0:
            parsed = parsed[0]
        if not isinstance(parsed, dict):
            raise ValueError("Estrutura JSON inesperada.")
    except (json.JSONDecodeError, ValueError) as exc:
        if text:
            return parse_nfce_text(text)
        raise NfceExtractionError(f"Resposta da IA não retornou JSON válido: {exc}") from exc

    return normalize_ai_nfce_dict(
        parsed,
        nfce_url=nfce_url,
        source="ai_vision" if image_bytes else "ai_text",
        source_text=text,
    )


def _discover_groq_vision_models(api_key: str, already_tried: set[str]) -> list[str]:
    if not api_key:
        return []
    try:
        resp = requests.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=10,
        )
        if resp.status_code >= 400:
            return []
        payload = resp.json()
    except (requests.RequestException, ValueError):
        return []

    raw_items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(raw_items, list):
        return []

    filtered: list[str] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if not model_id or model_id in already_tried:
            continue
        lowered = model_id.lower()
        if any(skip in lowered for skip in ("whisper", "tts", "guard", "embed", "safeguard", "orpheus")):
            continue
        if any(token in lowered for token in _GROQ_LIVE_DISCOVERY_PRIORITY):
            filtered.append(model_id)

    def _priority_rank(name: str) -> tuple[int, str]:
        lowered = name.lower()
        for idx, token in enumerate(_GROQ_LIVE_DISCOVERY_PRIORITY):
            if token in lowered:
                return (idx, name)
        return (len(_GROQ_LIVE_DISCOVERY_PRIORITY), name)

    filtered.sort(key=_priority_rank)
    return filtered


def _discover_groq_text_models(
    api_key: str,
    already_tried: set[str],
    http_get: Any = None,
) -> list[str]:
    if not api_key:
        return []
    getter = http_get or requests.get
    try:
        resp = getter(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=10,
        )
        if resp.status_code >= 400:
            return []
        payload = resp.json()
    except (requests.RequestException, ValueError):
        return []

    raw_items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(raw_items, list):
        return []

    filtered: list[str] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        lowered = model_id.lower()
        if (
            not model_id
            or model_id in already_tried
            or lowered in RETIRED_GROQ_MODELS
        ):
            continue
        if any(
            skip in lowered
            for skip in ("whisper", "tts", "guard", "embed", "safeguard", "orpheus", "prompt-guard")
        ):
            continue
        filtered.append(model_id)

    def _priority_rank(name: str) -> tuple[int, str]:
        lowered = name.lower()
        for idx, token in enumerate(_GROQ_TEXT_LIVE_DISCOVERY_PRIORITY):
            if token in lowered:
                return (idx, name)
        return (len(_GROQ_TEXT_LIVE_DISCOVERY_PRIORITY), name)

    filtered.sort(key=_priority_rank)
    return filtered


def _call_openai_compatible_with_fallback(
    *,
    provider: str,
    base_url: str,
    headers: dict[str, str],
    prompt: str,
    image_bytes: bytes | None,
    mime_type: str,
    api_key: str = "",
) -> str:
    candidates = _get_candidate_vision_models(provider)
    tried: set[str] = set()
    last_model_error: NfceExtractionError | None = None

    for model in candidates:
        tried.add(model)
        try:
            return _call_openai_compatible(
                base_url=base_url,
                headers=headers,
                model=model,
                prompt=prompt,
                image_bytes=image_bytes,
                mime_type=mime_type,
            )
        except _ModelUnavailableError as exc:
            last_model_error = exc

    if provider == "groq" and api_key:
        for model in _discover_groq_vision_models(api_key, tried):
            tried.add(model)
            try:
                return _call_openai_compatible(
                    base_url=base_url,
                    headers=headers,
                    model=model,
                    prompt=prompt,
                    image_bytes=image_bytes,
                    mime_type=mime_type,
                )
            except _ModelUnavailableError as exc:
                last_model_error = exc

    if last_model_error is not None:
        raise NfceExtractionError(str(last_model_error)) from last_model_error
    raise NfceExtractionError("Nenhum modelo compatível disponível para o provedor de IA.")


def _parse_retry_after_seconds(resp: requests.Response, detail: str = "") -> int | None:
    headers = getattr(resp, "headers", None) or {}
    raw_header = headers.get("Retry-After") or headers.get("retry-after")
    if raw_header is not None:
        try:
            sec = int(float(str(raw_header).strip()))
            if sec > 0:
                return min(sec, 60)
        except (TypeError, ValueError):
            pass
    m = re.search(r"try again in\s+([\d.]+)\s*s", detail or "", re.IGNORECASE)
    if m:
        try:
            sec = max(1, int(float(m.group(1)) + 0.99))
            return min(sec, 60)
        except ValueError:
            pass
    return None


def _call_openai_compatible(
    *,
    base_url: str,
    headers: dict[str, str],
    model: str,
    prompt: str,
    image_bytes: bytes | None,
    mime_type: str,
) -> str:
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    if image_bytes:
        b64 = base64.b64encode(image_bytes).decode("ascii")
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime_type};base64,{b64}"},
            }
        )

    resp = requests.post(
        base_url,
        headers={**headers, "Content-Type": "application/json"},
        json={
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0,
        },
        timeout=30,
    )
    if resp.status_code >= 400:
        detail = _extract_provider_error_detail(resp)
        msg = _format_provider_http_error("Provedor de IA", resp.status_code, detail)
        if resp.status_code == 429 or "rate limit" in (detail or "").lower():
            retry_after = _parse_retry_after_seconds(resp, detail)
            raise NfceRateLimitError(msg, retry_after=retry_after)
        if _is_model_unavailable_error(resp.status_code, detail):
            raise _ModelUnavailableError(msg)
        raise NfceExtractionError(msg)
    data = resp.json()
    try:
        return data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise NfceExtractionError("Provedor de IA retornou resposta vazia ou inválida.") from exc


def _call_gemini_vision(
    api_key: str,
    prompt: str,
    image_bytes: bytes | None,
    mime_type: str,
) -> str:
    model = _resolve_vision_model("gemini")
    parts: list[dict[str, Any]] = [{"text": prompt}]
    if image_bytes:
        parts.append(
            {
                "inline_data": {
                    "mime_type": mime_type,
                    "data": base64.b64encode(image_bytes).decode("ascii"),
                }
            }
        )
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }
    resp = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}",
        json=payload,
        timeout=35,
    )
    if resp.status_code == 404 and model != "gemini-2.5-flash":
        resp = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}",
            json=payload,
            timeout=35,
        )
    if resp.status_code >= 400:
        detail = _extract_provider_error_detail(resp)
        if resp.status_code == 429:
            retry_after = _parse_retry_after_seconds(resp, detail)
            raise NfceRateLimitError(format_gemini_http_error(resp.status_code, detail), retry_after=retry_after)
        raise NfceExtractionError(format_gemini_http_error(resp.status_code, detail))
    data = resp.json()
    try:
        return data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, TypeError) as exc:
        raise NfceExtractionError(
            "Gemini não retornou conteúdo legível para esta imagem."
        ) from exc


def normalize_ai_nfce_dict(
    raw: dict[str, Any],
    *,
    nfce_url: str = "",
    source: str = "ai",
    source_text: str = "",
) -> dict[str, Any]:
    """Normaliza o dicionário retornado pela IA/OCR para o contrato canônico do backend."""
    valor_total = abs(parse_br_decimal(raw.get("valor_total")))
    tx_type = infer_receipt_transaction_type(
        raw.get("type"),
        source_text,
        str(raw.get("emitente_nome") or ""),
        str(raw.get("forma_pagamento") or ""),
        str(raw.get("confidence_reason") or ""),
    )
    fed = parse_br_decimal(raw.get("tributo_federal"))
    est = parse_br_decimal(raw.get("tributo_estadual"))
    mun = parse_br_decimal(raw.get("tributo_municipal"))
    tax_cap = valor_total if valor_total > Decimal("0.00") else None
    tot = compute_tributo_total(
        fed,
        est,
        mun,
        parse_br_decimal(raw.get("tributo_total")),
        max_amount=tax_cap,
    )

    emitente_nome = str(raw.get("emitente_nome") or "").strip()[:200]
    emitente_cnpj = normalize_cnpj(str(raw.get("emitente_cnpj") or ""))
    dt_emissao, date_str = parse_nfce_datetime(raw.get("data_emissao"))
    chave = extract_chave_acesso(str(raw.get("chave_acesso") or "")) or extract_chave_acesso(nfce_url)
    pix_e2e_id = extract_pix_e2e_id(str(raw.get("e2e_id") or raw.get("pix_e2e_id") or ""))
    forma_pagamento = str(raw.get("forma_pagamento") or "").strip()[:80]
    from .phase2_service import detect_bank_hint, detect_installment_info

    bank_hint = detect_bank_hint(
        str(raw.get("banco_detectado") or ""),
        str(raw.get("bank_hint") or ""),
        source_text,
        emitente_nome,
        forma_pagamento,
        str(raw.get("confidence_reason") or ""),
    )
    inst_count, inst_num, per_amount = detect_installment_info(
        raw.get("parcelas") or raw.get("installment_count"),
        raw.get("parcela_atual") or raw.get("installment_number"),
        forma_pagamento,
        source_text,
        str(raw.get("confidence_reason") or ""),
    )
    if inst_count and per_amount:
        if valor_total == Decimal("0.00") or abs(valor_total - per_amount) <= Decimal("0.02"):
            valor_total = (per_amount * inst_count).quantize(Decimal("0.01"))
            tax_cap = valor_total if valor_total > Decimal("0.00") else None
            tot = compute_tributo_total(
                fed,
                est,
                mun,
                parse_br_decimal(raw.get("tributo_total")),
                max_amount=tax_cap,
            )

    raw_itens = raw.get("itens") if isinstance(raw.get("itens"), list) else []
    itens: list[dict[str, Any]] = []
    for item in raw_itens:
        if not isinstance(item, dict):
            continue
        desc = str(item.get("descricao") or "").strip()
        if not desc:
            continue
        itens.append(
            {
                "descricao": desc[:200],
                "codigo": str(item.get("codigo") or "")[:40],
                "quantidade": float(parse_br_decimal(item.get("quantidade") or 1)),
                "unidade": str(item.get("unidade") or "UN")[:10],
                "valor_unitario": float(parse_br_decimal(item.get("valor_unitario"))),
                "valor_total": float(parse_br_decimal(item.get("valor_total"))),
            }
        )

    cat = str(raw.get("categoria") or raw.get("category") or "").strip().lower()
    if cat not in CATEGORY_SLUGS or (tx_type == "expense" and cat == "salario"):
        cat = "outros" if tx_type == "income" else infer_category_from_nfce(emitente_nome, itens)

    raw_conf = str(raw.get("confidence") or "").strip().lower()
    confidence_reason = str(raw.get("confidence_reason") or "").strip()[:200]
    if raw_conf == "low" or valor_total <= Decimal("0.00") or not emitente_nome:
        confidence = "low"
        if not confidence_reason:
            confidence_reason = "Campos essenciais incompletos ou leitura incerta."
    else:
        confidence = "high"

    return _finalize_nfce_payload(
        {
            "type": tx_type,
            "valor_total": valor_total,
            "tributo_federal": fed,
            "tributo_estadual": est,
            "tributo_municipal": mun,
            "tributo_total": tot,
            "emitente_nome": emitente_nome,
            "emitente_cnpj": emitente_cnpj,
            "data_emissao": dt_emissao.isoformat() if dt_emissao else date_str,
            "date": date_str,
            "chave_acesso": chave,
            "pix_e2e_id": pix_e2e_id,
            "forma_pagamento": forma_pagamento,
            "bank_hint": bank_hint,
            "installment_count": inst_count,
            "installment_number": inst_num,
            "itens": itens,
            "nfce_url": nfce_url,
            "category": cat,
            "source": source,
            "confidence": confidence,
            "confidence_reason": confidence_reason,
        }
    )


def _finalize_nfce_payload(payload: dict[str, Any]) -> dict[str, Any]:
    valor_total = parse_br_decimal(payload.get("valor_total"))
    fed = parse_br_decimal(payload.get("tributo_federal"))
    est = parse_br_decimal(payload.get("tributo_estadual"))
    mun = parse_br_decimal(payload.get("tributo_municipal"))
    tot = compute_tributo_total(
        fed,
        est,
        mun,
        parse_br_decimal(payload.get("tributo_total")),
        max_amount=valor_total if valor_total > Decimal("0.00") else None,
    )
    emitente_nome = payload.get("emitente_nome") or ""
    explicit_conf = str(payload.get("confidence") or "").lower()
    if explicit_conf in {"high", "low"}:
        confidence = explicit_conf
    elif valor_total > Decimal("0.00") and emitente_nome.strip():
        confidence = "high"
    else:
        confidence = "low"

    return {
        "type": payload.get("type") if payload.get("type") in {"expense", "income"} else "expense",
        "valor_total": f"{valor_total:.2f}",
        "tributo_federal": f"{fed:.2f}",
        "tributo_estadual": f"{est:.2f}",
        "tributo_municipal": f"{mun:.2f}",
        "tributo_total": f"{tot:.2f}",
        "emitente_nome": emitente_nome,
        "emitente_cnpj": payload.get("emitente_cnpj") or "",
        "data_emissao": payload.get("data_emissao"),
        "date": payload.get("date") or timezone.localdate().isoformat(),
        "chave_acesso": payload.get("chave_acesso") or None,
        "pix_e2e_id": payload.get("pix_e2e_id") or None,
        "e2e_id": payload.get("pix_e2e_id") or None,
        "forma_pagamento": payload.get("forma_pagamento") or "",
        "bank_hint": payload.get("bank_hint") or "",
        "installment_count": payload.get("installment_count"),
        "installment_number": payload.get("installment_number"),
        "itens": payload.get("itens") or [],
        "nfce_url": payload.get("nfce_url") or "",
        "category": payload.get("category") or "outros",
        "source": payload.get("source") or "manual",
        "confidence": confidence,
        "confidence_reason": payload.get("confidence_reason") or "",
    }
