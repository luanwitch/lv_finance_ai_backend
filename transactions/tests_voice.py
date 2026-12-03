from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from ai.tools.tool_executor import ToolExecutor
from goals.models import Goal
from transactions.models import Transaction

User = get_user_model()


class VoiceAndAgentToolsTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        cache.clear()
        self.user = User.objects.create_user(
            email="voice@example.com",
            password="strongpassword123",
        )
        self.client.force_authenticate(user=self.user)
        self.voice_url = "/api/transactions/parse-voice/"

    def tearDown(self):
        cache.clear()

    def test_parse_voice_requires_auth(self):
        anon = APIClient()
        res = anon.post(self.voice_url, {"text": "Gastei 50 reais no mercado"}, format="json")
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_parse_voice_empty_payload_returns_400(self):
        res = self.client.post(self.voice_url, {}, format="json")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    @override_settings(GEMINI_API_KEY="AIzaVoiceTestKey", OPENAI_API_KEY="")
    @patch("transactions.voice_service.requests.post")
    def test_parse_voice_multipart_audio_uses_gemini_multimodal(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": (
                                    '{"type":"expense","amount":48.90,"description":"Almoço executivo",'
                                    '"category":"alimentacao","date":"2026-12-01","payment_method":"Pix",'
                                    '"transcript":"Gastei 48 e 90 no almoço no Pix","confidence":"high"}'
                                )
                            }
                        ]
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        audio_file = SimpleUploadedFile(
            "voice.webm",
            b"fake-webm-audio-bytes",
            content_type="audio/webm;codecs=opus",
        )
        res = self.client.post(
            self.voice_url,
            {"audio": audio_file},
            format="multipart",
        )

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["type"], "expense")
        self.assertEqual(res.data["amount"], "48.90")
        self.assertEqual(res.data["description"], "Almoço executivo")
        self.assertEqual(res.data["category"], "alimentacao")
        self.assertEqual(res.data["date"], "2026-12-01")
        self.assertEqual(res.data["payment_method"], "Pix")
        self.assertEqual(res.data["confidence"], "high")

        called_url = mock_post.call_args.args[0]
        self.assertIn("generativelanguage.googleapis.com", called_url)
        parts = mock_post.call_args.kwargs["json"]["contents"][0]["parts"]
        self.assertEqual(parts[1]["inline_data"]["mime_type"], "audio/webm")

    @override_settings(GEMINI_API_KEY="bad-voice-key", OPENAI_API_KEY="")
    @patch("transactions.voice_service.requests.post")
    def test_parse_voice_propagates_gemini_error_422(self, mock_post):
        err_resp = MagicMock()
        err_resp.status_code = 400
        err_resp.json.return_value = {"error": {"message": "API key expired"}}
        mock_post.return_value = err_resp

        res = self.client.post(
            self.voice_url,
            {"text": "Paguei 30 reais no Uber"},
            format="json",
        )

        self.assertEqual(res.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertIn("Gemini retornou erro (400): API key expired", res.data["detail"])

    def test_agent_tools_get_period_summary_and_create_goal(self):
        Transaction.objects.create(
            user=self.user,
            title="Salário",
            amount=Decimal("5000.00"),
            category="salario",
            type=Transaction.TYPE_INCOME,
            date=date(2026, 12, 1),
        )
        Transaction.objects.create(
            user=self.user,
            title="Supermercado Apolo",
            amount=Decimal("200.00"),
            tributo_total=Decimal("28.40"),
            chave_acesso="43261212345678000195650010000123451000123456",
            category="alimentacao",
            type=Transaction.TYPE_EXPENSE,
            date=date(2026, 12, 1),
        )

        summary_res = ToolExecutor.execute(
            self.user,
            "get_period_summary",
            {"month": "2026-12"},
        )
        self.assertTrue(summary_res["success"], summary_res.get("error"))
        result = summary_res["result"]
        self.assertEqual(result["period"], "2026-12")
        self.assertEqual(result["income"], "5000.00")
        self.assertEqual(result["expense"], "200.00")
        self.assertEqual(result["balance"], "4800.00")
        self.assertEqual(result["nfce_taxes"], "28.40")
        self.assertEqual(result["nfce_count"], 1)

        goal_res = ToolExecutor.execute(
            self.user,
            "create_goal",
            {"title": "Reserva Emergência", "target_amount": 10000, "deadline": "2027-12-31"},
        )
        self.assertTrue(goal_res["success"], goal_res.get("error"))
        created_goal = Goal.objects.get(id=goal_res["result"]["goal_id"])
        self.assertEqual(created_goal.title, "Reserva Emergência")
        self.assertEqual(created_goal.deadline, date(2027, 12, 31))

    @override_settings(
        GEMINI_API_KEY="AIzaRestrictedProjectKey",
        GROQ_API_KEY="gsk_voice_key",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
    )
    @patch("transactions.voice_service.requests.post")
    def test_parse_voice_falls_back_from_gemini_403_to_groq_whisper(self, mock_post):
        gemini_403 = MagicMock()
        gemini_403.status_code = 403
        gemini_403.json.return_value = {
            "error": {"message": "The Gemini API free tier is not available for this project."}
        }

        groq_whisper_ok = MagicMock()
        groq_whisper_ok.status_code = 200
        groq_whisper_ok.json.return_value = {"text": "Gastei 35 reais no cafe no Pix"}

        groq_chat_ok = MagicMock()
        groq_chat_ok.status_code = 200
        groq_chat_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"type":"expense","amount":35.00,"description":"Café da tarde",'
                            '"category":"alimentacao","date":"2026-12-01","payment_method":"Pix",'
                            '"transcript":"Gastei 35 reais no cafe no Pix","confidence":"high"}'
                        )
                    }
                }
            ]
        }

        mock_post.side_effect = [gemini_403, groq_whisper_ok, groq_chat_ok]

        audio_file = SimpleUploadedFile("v.webm", b"webm-audio-bytes", content_type="audio/webm")
        res = self.client.post(self.voice_url, {"audio": audio_file}, format="multipart")

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["amount"], "35.00")
        self.assertEqual(res.data["payment_method"], "Pix")
        self.assertIn("api.groq.com/openai/v1/audio/transcriptions", mock_post.call_args_list[1].args[0])

    @override_settings(GEMINI_API_KEY="AIzaVoiceTestKey", OPENAI_API_KEY="")
    @patch("transactions.voice_service.requests.post")
    def test_parse_voice_multi_entry_command_returns_transactions_array_and_compat_fields(
        self, mock_post
    ):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": (
                                    '{"transcript":"Gastei 35 no almoço no PIX e recebi 150 de manutenção",'
                                    '"transactions":['
                                    '{"type":"expense","amount":35,"description":"Almoço",'
                                    '"category":"alimentacao","date":"2026-12-02","payment_method":"Pix","confidence":"high"},'
                                    '{"type":"income","amount":150,"description":"Manutenção",'
                                    '"category":"outros","date":"2026-12-02","payment_method":"Pix","confidence":"high"}'
                                    ']}'
                                )
                            }
                        ]
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        res = self.client.post(
            self.voice_url,
            {"text": "Gastei 35 no almoço no PIX e recebi 150 de manutenção"},
            format="json",
        )

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["count"], 2)
        self.assertEqual(len(res.data["transactions"]), 2)
        self.assertEqual(res.data["transactions"][0]["type"], "expense")
        self.assertEqual(res.data["transactions"][0]["amount"], "35.00")
        self.assertEqual(res.data["transactions"][0]["category"], "alimentacao")
        self.assertEqual(res.data["transactions"][1]["type"], "income")
        self.assertEqual(res.data["transactions"][1]["amount"], "150.00")
        # Campos legados preservados com base no primeiro item
        self.assertEqual(res.data["type"], "expense")
        self.assertEqual(res.data["amount"], "35.00")
        self.assertEqual(res.data["confidence"], "high")

    def test_budget_crud_and_80_100_percent_alerts_on_expense_creation(self):
        b_res = self.client.post(
            "/api/budgets/",
            {"category": "alimentacao", "monthly_limit": "500.00", "is_active": True},
            format="json",
        )
        self.assertEqual(b_res.status_code, status.HTTP_201_CREATED)

        # 50% -> sem alerta
        r_ok = self.client.post(
            "/api/transactions/transactions/",
            {
                "title": "Mercado 1",
                "amount": "250.00",
                "category": "alimentacao",
                "type": "expense",
                "date": "2026-12-02",
                "description": "Compra",
            },
            format="json",
        )
        self.assertEqual(r_ok.status_code, status.HTTP_201_CREATED)
        self.assertNotIn("budget_alert", r_ok.data)

        # +170 = 420 / 500 (84%) -> warning_80
        r_80 = self.client.post(
            "/api/transactions/transactions/",
            {
                "title": "Mercado 2",
                "amount": "170.00",
                "category": "alimentacao",
                "type": "expense",
                "date": "2026-12-02",
                "description": "Compra",
            },
            format="json",
        )
        self.assertEqual(r_80.status_code, status.HTTP_201_CREATED)
        self.assertIsNotNone(r_80.data.get("budget_alert"))
        self.assertEqual(r_80.data["budget_alert"]["level"], "warning_80")
        self.assertGreaterEqual(r_80.data["budget_alert"]["percentage"], 80.0)

        # +100 via import NFC-e = 520 / 500 (104%) -> exceeded_100
        r_100 = self.client.post(
            "/api/transactions/nfce/import/",
            {
                "title": "Restaurante",
                "emitente_nome": "Restaurante Sabor",
                "valor_total": "100.00",
                "tributo_federal": "5.00",
                "tributo_estadual": "10.00",
                "tributo_municipal": "0.00",
                "tributo_total": "15.00",
                "category": "alimentacao",
                "type": "expense",
                "date": "2026-12-02",
            },
            format="json",
        )
        self.assertEqual(r_100.status_code, status.HTTP_201_CREATED)
        self.assertIsNotNone(r_100.data.get("budget_alert"))
        self.assertEqual(r_100.data["budget_alert"]["level"], "exceeded_100")
        self.assertEqual(r_100.data["budget_alert"]["spent"], "520.00")

        # Receita não dispara alerta nem soma no orçamento
        r_inc = self.client.post(
            "/api/transactions/transactions/",
            {
                "title": "Reembolso almoço",
                "amount": "200.00",
                "category": "alimentacao",
                "type": "income",
                "date": "2026-12-02",
                "description": "Reembolso",
            },
            format="json",
        )
        self.assertEqual(r_inc.status_code, status.HTTP_201_CREATED)
        self.assertNotIn("budget_alert", r_inc.data)

    def test_weekly_summary_compares_current_week_and_top_variation_category(self):
        # Semana atual (ref=2026-12-02 -> 2026-11-26..2026-12-02)
        Transaction.objects.create(
            user=self.user,
            title="Almoços semana",
            amount=Decimal("260.00"),
            category="alimentacao",
            type=Transaction.TYPE_EXPENSE,
            date=date(2026, 12, 1),
        )
        Transaction.objects.create(
            user=self.user,
            title="Uber semana",
            amount=Decimal("40.00"),
            category="transporte",
            type=Transaction.TYPE_EXPENSE,
            date=date(2026, 12, 2),
        )
        # Semana anterior 1 (2026-11-19..2026-11-25)
        Transaction.objects.create(
            user=self.user,
            title="Almoço w1",
            amount=Decimal("100.00"),
            category="alimentacao",
            type=Transaction.TYPE_EXPENSE,
            date=date(2026, 11, 22),
        )
        # Semana anterior 2 (2026-11-12..2026-11-18)
        Transaction.objects.create(
            user=self.user,
            title="Almoço w2",
            amount=Decimal("140.00"),
            category="alimentacao",
            type=Transaction.TYPE_EXPENSE,
            date=date(2026, 11, 15),
        )

        res = self.client.get("/api/transactions/transactions/weekly-summary/?date=2026-12-02")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["current_week"]["expense"], "300.00")
        self.assertEqual(res.data["previous_weeks_count"], 2)
        self.assertEqual(res.data["previous_weeks_avg_expense"], "120.00")
        self.assertEqual(res.data["delta_expense"], "180.00")
        self.assertEqual(res.data["direction"], "up")
        top_cat = res.data["top_variation_category"]
        self.assertIsNotNone(top_cat)
        self.assertEqual(top_cat["category"], "alimentacao")
        self.assertEqual(top_cat["delta_expense"], "140.00")

    @override_settings(
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_voice_key",
        GROQ_TEXT_MODEL="",
        AI_MODEL="llama-3.3-70b-versatile",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
    )
    @patch("transactions.voice_service.requests.post")
    def test_parse_voice_groq_ignores_retired_model_and_falls_back_on_404_to_next_candidate(
        self, mock_post
    ):
        groq_404 = MagicMock()
        groq_404.status_code = 404
        groq_404.json.return_value = {
            "error": {
                "message": "The model openai/gpt-oss-120b does not exist or you do not have access to it."
            }
        }

        groq_ok = MagicMock()
        groq_ok.status_code = 200
        groq_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"transcript":"Paguei 42 reais no Uber no Pix","transactions":['
                            '{"type":"expense","amount":42,"description":"Uber",'
                            '"category":"transporte","date":"2026-12-02","payment_method":"Pix","confidence":"high"}'
                            "]}"
                        )
                    }
                }
            ]
        }
        mock_post.side_effect = [groq_404, groq_ok]

        res = self.client.post(
            self.voice_url,
            {"text": "Paguei 42 reais no Uber no Pix"},
            format="json",
        )

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["amount"], "42.00")
        self.assertEqual(res.data["description"], "Uber")
        self.assertEqual(mock_post.call_count, 2)
        first_model = mock_post.call_args_list[0].kwargs["json"]["model"]
        second_model = mock_post.call_args_list[1].kwargs["json"]["model"]
        self.assertNotEqual(first_model, "llama-3.3-70b-versatile")
        self.assertEqual(first_model, "openai/gpt-oss-120b")
        self.assertEqual(second_model, "openai/gpt-oss-20b")

    @override_settings(
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_voice_key",
        GROQ_TEXT_MODEL="",
        AI_MODEL="",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
    )
    @patch("transactions.voice_service.requests.get")
    @patch("transactions.voice_service.requests.post")
    def test_parse_voice_groq_audio_404_discovers_live_model_without_retranscribing_whisper(
        self, mock_post, mock_get
    ):
        whisper_ok = MagicMock()
        whisper_ok.status_code = 200
        whisper_ok.json.return_value = {"text": "Almoço de 65 reais no débito"}

        groq_404 = MagicMock()
        groq_404.status_code = 404
        groq_404.json.return_value = {"error": {"message": "The model does not exist."}}

        models_resp = MagicMock()
        models_resp.status_code = 200
        models_resp.json.return_value = {
            "data": [
                {"id": "whisper-large-v3"},
                {"id": "llama-3.3-70b-versatile"},
                {"id": "qwen/qwen3-32b"},
            ]
        }
        mock_get.return_value = models_resp

        discovered_ok = MagicMock()
        discovered_ok.status_code = 200
        discovered_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"transcript":"Almoço de 65 reais no débito","transactions":['
                            '{"type":"expense","amount":65,"description":"Almoço",'
                            '"category":"alimentacao","date":"2026-12-02","payment_method":"Cartão de Débito","confidence":"high"}'
                            "]}"
                        )
                    }
                }
            ]
        }

        # 1 chamada Whisper + 5 candidatos estáticos Groq em 404 + 1 modelo ativo descoberto via /models
        mock_post.side_effect = [
            whisper_ok,
            groq_404,
            groq_404,
            groq_404,
            groq_404,
            groq_404,
            discovered_ok,
        ]

        audio_file = SimpleUploadedFile("lunch.webm", b"webm-audio-bytes", content_type="audio/webm")
        res = self.client.post(self.voice_url, {"audio": audio_file}, format="multipart")

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["amount"], "65.00")
        self.assertEqual(res.data["payment_method"], "Cartão de Débito")
        whisper_calls = [
            c for c in mock_post.call_args_list if "audio/transcriptions" in c.args[0]
        ]
        self.assertEqual(len(whisper_calls), 1)
        self.assertEqual(mock_post.call_args_list[-1].kwargs["json"]["model"], "qwen/qwen3-32b")

    @override_settings(
        AI_PROVIDER="groq",
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_voice_key",
        GROQ_TEXT_MODEL="",
        AI_MODEL="",
        OPENROUTER_API_KEY="sk-or-test-key",
        OPENAI_API_KEY="",
    )
    @patch("transactions.voice_service.requests.get")
    @patch("transactions.voice_service.requests.post")
    def test_parse_voice_groq_all_404_falls_back_to_openrouter(self, mock_post, mock_get):
        groq_404 = MagicMock()
        groq_404.status_code = 404
        groq_404.json.return_value = {"error": {"message": "The model does not exist."}}

        models_resp = MagicMock()
        models_resp.status_code = 200
        models_resp.json.return_value = {"data": []}
        mock_get.return_value = models_resp

        openrouter_ok = MagicMock()
        openrouter_ok.status_code = 200
        openrouter_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"transcript":"Gastei 29 no café","transactions":['
                            '{"type":"expense","amount":29,"description":"Café",'
                            '"category":"alimentacao","date":"2026-12-02","payment_method":"Pix","confidence":"high"}'
                            "]}"
                        )
                    }
                }
            ]
        }

        mock_post.side_effect = [groq_404, groq_404, groq_404, groq_404, groq_404, openrouter_ok]

        res = self.client.post(self.voice_url, {"text": "Gastei 29 no café"}, format="json")

        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["amount"], "29.00")
        self.assertIn("openrouter.ai/api/v1/chat/completions", mock_post.call_args_list[-1].args[0])

    @override_settings(
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_voice_key",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
    )
    @patch("transactions.voice_service.requests.get")
    @patch("transactions.voice_service.requests.post")
    def test_parse_voice_error_detail_avoids_double_period_when_all_models_fail(
        self, mock_post, mock_get
    ):
        groq_404 = MagicMock()
        groq_404.status_code = 404
        groq_404.json.return_value = {
            "error": {
                "message": "The model example-model does not exist or you do not have access to it."
            }
        }
        mock_post.return_value = groq_404

        models_resp = MagicMock()
        models_resp.status_code = 200
        models_resp.json.return_value = {"data": []}
        mock_get.return_value = models_resp

        res = self.client.post(self.voice_url, {"text": "Gastei 10 no pão"}, format="json")

        self.assertEqual(res.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertIn("Groq retornou erro (404):", res.data["detail"])
        self.assertFalse(res.data["detail"].endswith(".."))


