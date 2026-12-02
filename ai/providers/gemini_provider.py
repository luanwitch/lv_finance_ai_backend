import os

from django.conf import settings
import requests

from .base_provider import BaseProvider


class GeminiProvider(BaseProvider):
    """Provedor textual oficial Google Gemini para análises e chat."""

    def generate(self, prompt: str) -> str:
        api_key = (
            getattr(settings, "GEMINI_API_KEY", "")
            or os.getenv("GEMINI_API_KEY")
            or os.getenv("GOOGLE_API_KEY")
            or ""
        ).strip()
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY não configurada no ambiente.")

        configured = (getattr(settings, "AI_MODEL", "") or os.getenv("AI_MODEL", "") or "").strip()
        lowered = configured.lower()
        model = (
            configured
            if ("gemini" in lowered and not any(r in lowered for r in ("1.0", "1.5", "gemini-pro")))
            else "gemini-2.5-flash"
        )

        resp = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}",
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.3},
            },
            timeout=30,
        )
        if resp.status_code >= 400:
            from transactions.nfce_service import _extract_provider_error_detail, format_gemini_http_error

            detail = _extract_provider_error_detail(resp)
            raise RuntimeError(format_gemini_http_error(resp.status_code, detail))
        data = resp.json()
        return data["candidates"][0]["content"]["parts"][0]["text"]
