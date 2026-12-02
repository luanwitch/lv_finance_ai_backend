import os

from django.conf import settings
import requests

from .base_provider import BaseProvider


class OpenAIProvider(BaseProvider):
    """Provedor textual OpenAI para análises e chat."""

    def generate(self, prompt: str) -> str:
        api_key = (
            getattr(settings, "OPENAI_API_KEY", "") or os.getenv("OPENAI_API_KEY") or ""
        ).strip()
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY não configurada no ambiente.")

        configured = (getattr(settings, "AI_MODEL", "") or os.getenv("AI_MODEL", "") or "").strip()
        lowered = configured.lower()
        model = (
            configured.split("/", 1)[-1]
            if configured and not any(x in lowered for x in ("gemini", "llama", "qwen", "mistral", "ollama"))
            else "gpt-4o-mini"
        )

        resp = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.3,
            },
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"]
