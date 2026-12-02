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
        resp.raise_for_status()
        data = resp.json()
        return data["candidates"][0]["content"]["parts"][0]["text"]
