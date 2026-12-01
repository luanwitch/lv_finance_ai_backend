import logging

import requests

logger = logging.getLogger(__name__)


class OllamaService:

    BASE_URL = "http://localhost:11434/api/generate"
    MODEL = "qwen2.5:7b"

    def generate(self, prompt):

        response = requests.post(
            self.BASE_URL,
            json={
                "model": self.MODEL,
                "prompt": prompt,
                "stream": False,
            },
            timeout=120,
        )

        logger.debug("Ollama status=%s", response.status_code)

        response.raise_for_status()

        data = response.json()

        return data.get("response", "")