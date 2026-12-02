from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from transactions.models import Account, CategoryRule, RecurringTransaction, Transaction

User = get_user_model()


class Phase5CategoryRulesAndCashflowTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        cache.clear()
        self.user = User.objects.create_user(
            email="phase5@example.com",
            password="strongpassword123",
        )
        self.client.force_authenticate(user=self.user)

    def tearDown(self):
        cache.clear()

    def test_category_rule_crud_uniqueness_and_auto_learning_on_patch(self):
        acc = Account.objects.create(
            user=self.user,
            name="Nubank",
            type=Account.TYPE_CHECKING,
            initial_balance=Decimal("1000.00"),
        )

        # Cria regra manual via CRUD
        create_res = self.client.post(
            "/api/transactions/category-rules/",
            {
                "pattern": "Café do Porto",
                "match_type": "contains",
                "category": "alimentacao",
                "account": acc.id,
                "priority": 20,
            },
            format="json",
        )
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(create_res.data["normalized_pattern"], "cafe do porto")

        # Bloqueia regra duplicada mesmo variando acentos/caixa
        dup_res = self.client.post(
            "/api/transactions/category-rules/",
            {
                "pattern": "CAFE DO PORTO",
                "match_type": "contains",
                "category": "lazer",
            },
            format="json",
        )
        self.assertEqual(dup_res.status_code, status.HTTP_400_BAD_REQUEST)

        # Aprendizado automático via PATCH de transação existente
        tx = Transaction.objects.create(
            user=self.user,
            title="Posto Ipiranga Express",
            emitente_nome="POSTO IPIRANGA EXPRESS",
            amount=Decimal("180.00"),
            category="outros",
            type=Transaction.TYPE_EXPENSE,
            date=date(2026, 12, 2),
        )
        patch_res = self.client.patch(
            f"/api/transactions/transactions/{tx.id}/",
            {"category": "transporte", "account": acc.id},
            format="json",
        )
        self.assertEqual(patch_res.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(patch_res.data.get("learned_rule"))
        self.assertEqual(patch_res.data["learned_rule"]["category"], "transporte")
        self.assertEqual(patch_res.data["learned_rule"]["account"], acc.id)
        self.assertTrue(patch_res.data["learned_rule"]["created"])

        learned = CategoryRule.objects.get(id=patch_res.data["learned_rule"]["id"])
        self.assertEqual(learned.normalized_pattern, "posto ipiranga express")

        # Atualiza categoria na mesma transação -> atualiza a regra existente sem duplicar
        patch_again = self.client.patch(
            f"/api/transactions/transactions/{tx.id}/",
            {"category": "outros"},
            format="json",
        )
        self.assertEqual(patch_again.status_code, status.HTTP_200_OK)
        self.assertFalse(patch_again.data["learned_rule"]["created"])
        learned.refresh_from_db()
        self.assertEqual(learned.category, "outros")

    @override_settings(GEMINI_API_KEY="AIzaPhase5Test", OPENAI_API_KEY="")
    @patch("transactions.nfce_service.requests.post")
    def test_category_rule_applies_to_import_receipt_nfce_statement_and_voice(self, mock_post):
        acc = Account.objects.create(
            user=self.user,
            name="Carteira Digital",
            type=Account.TYPE_WALLET,
            initial_balance=Decimal("500.00"),
        )
        rule = CategoryRule.objects.create(
            user=self.user,
            pattern="Padaria Sao Jose",
            normalized_pattern="padaria sao jose",
            match_type=CategoryRule.MATCH_CONTAINS,
            category="lazer",
            account=acc,
            priority=50,
            is_active=True,
        )

        # 1) import-receipt com IA palpitando 'outros' deve ser sobrescrito pela regra para 'lazer' + conta
        mock_ai = MagicMock()
        mock_ai.status_code = 200
        mock_ai.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": (
                                    '{"valor_total":32.50,"tributo_total":2.10,'
                                    '"emitente_nome":"PADARIA SÃO JOSÉ LTDA",'
                                    '"emitente_cnpj":"12.345.678/0001-90",'
                                    '"data_emissao":"02/12/2026","forma_pagamento":"Pix",'
                                    '"category":"outros","confidence":"high"}'
                                )
                            }
                        ]
                    }
                }
            ]
        }
        mock_post.return_value = mock_ai

        r_imp = self.client.post(
            "/api/transactions/import-receipt/",
            {"text": "PADARIA SÃO JOSÉ LTDA Total R$ 32,50", "auto_save": True},
            format="json",
        )
        self.assertEqual(r_imp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r_imp.data["transaction"]["category"], "lazer")
        self.assertEqual(r_imp.data["transaction"]["account"], acc.id)
        self.assertEqual(r_imp.data["applied_rule"]["id"], rule.id)

        # 2) nfce/import (fluxo OCR local-first) aplicando regra e preservando bloqueio de duplicidade (409)
        chave = "43261212345678000190650010000999881000999881"
        r_nfce = self.client.post(
            "/api/transactions/nfce/import/",
            {
                "title": "Padaria São José Filial",
                "emitente_nome": "PADARIA SAO JOSE FILIAL",
                "valor_total": "45.00",
                "tributo_federal": "1.00",
                "tributo_estadual": "2.00",
                "tributo_municipal": "0.00",
                "tributo_total": "3.00",
                "chave_acesso": chave,
                "date": "2026-12-02",
                "category": "outros",
                "apply_category_rules": True,
            },
            format="json",
        )
        self.assertEqual(r_nfce.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r_nfce.data["category"], "lazer")
        self.assertEqual(r_nfce.data["account"], acc.id)
        self.assertIsNotNone(r_nfce.data.get("applied_rule"))

        # Reenvio da mesma chave NFC-e deve retornar 409 duplicate_receipt
        r_dup = self.client.post(
            "/api/transactions/nfce/import/",
            {
                "title": "Padaria São José Filial",
                "emitente_nome": "PADARIA SAO JOSE FILIAL",
                "valor_total": "45.00",
                "tributo_federal": "1.00",
                "tributo_estadual": "2.00",
                "tributo_municipal": "0.00",
                "tributo_total": "3.00",
                "chave_acesso": chave,
                "date": "2026-12-02",
                "category": "outros",
                "check_duplicates": True,
            },
            format="json",
        )
        self.assertEqual(r_dup.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(r_dup.data["code"], "duplicate_receipt")

        # 3) conciliação CSV usa a regra
        csv_text = "Data;Descrição;Valor\n02/12/2026;Compra PADARIA SAO JOSE;-20,00\n"
        r_stmt = self.client.post(
            "/api/transactions/reconcile-statement/",
            {"content": csv_text, "filename": "extrato.csv"},
            format="json",
        )
        self.assertEqual(r_stmt.status_code, status.HTTP_200_OK)
        self.assertEqual(r_stmt.data["items"][0]["category"], "lazer")

        # 4) parse-voice usa a regra
        with patch("transactions.voice_service.requests.post") as mock_voice_post:
            mock_voice_resp = MagicMock()
            mock_voice_resp.status_code = 200
            mock_voice_resp.json.return_value = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": (
                                        '{"transcript":"Gastei 18 na Padaria São José",'
                                        '"transactions":[{"type":"expense","amount":18,'
                                        '"description":"Padaria São José","category":"outros",'
                                        '"date":"2026-12-02","payment_method":"Pix","confidence":"high"}]}'
                                    )
                                }
                            ]
                        }
                    }
                ]
            }
            mock_voice_post.return_value = mock_voice_resp
            r_voice = self.client.post(
                "/api/transactions/parse-voice/",
                {"text": "Gastei 18 na Padaria São José"},
                format="json",
            )
            self.assertEqual(r_voice.status_code, status.HTTP_200_OK)
            self.assertEqual(r_voice.data["category"], "lazer")
            self.assertEqual(r_voice.data["transactions"][0]["category"], "lazer")

    def test_cashflow_projection_30_60_90_days_with_installments_recurrences_and_negative_risk(self):
        acc = Account.objects.create(
            user=self.user,
            name="Conta Corrente",
            type=Account.TYPE_CHECKING,
            initial_balance=Decimal("1000.00"),
        )
        # Gasto já ocorrido até ref_date (2026-12-02) -> saldo inicial real = 800.00
        Transaction.objects.create(
            user=self.user,
            account=acc,
            title="Compra atual",
            amount=Decimal("200.00"),
            category="outros",
            type=Transaction.TYPE_EXPENSE,
            date=date(2026, 12, 2),
        )
        # Parcela futura já registrada em 2026-12-10 (-400.00)
        Transaction.objects.create(
            user=self.user,
            account=acc,
            title="Notebook (2/3)",
            amount=Decimal("400.00"),
            category="outros",
            type=Transaction.TYPE_EXPENSE,
            date=date(2026, 12, 10),
            installment_count=3,
            installment_number=2,
        )
        # Recorrência mensal despesa em todo dia 15 (-600.00 -> derruba saldo para -200.00 em 15/12!)
        rec_rent = RecurringTransaction.objects.create(
            user=self.user,
            title="Aluguel",
            amount=Decimal("600.00"),
            type=RecurringTransaction.TYPE_EXPENSE,
            category="moradia",
            account=acc,
            frequency=RecurringTransaction.FREQ_MONTHLY,
            due_day=15,
            start_date=date(2026, 1, 15),
            is_active=True,
        )
        # Recorrência mensal receita em todo dia 20 (+1500.00)
        RecurringTransaction.objects.create(
            user=self.user,
            title="Freela Fixo",
            amount=Decimal("1500.00"),
            type=RecurringTransaction.TYPE_INCOME,
            category="salario",
            account=acc,
            frequency=RecurringTransaction.FREQ_MONTHLY,
            due_day=20,
            start_date=date(2026, 1, 20),
            is_active=True,
        )
        # Ocorrência do aluguel já materializada em 2027-01-15 -> não deve duplicar na projeção de 60d!
        Transaction.objects.create(
            user=self.user,
            account=acc,
            title="Aluguel",
            amount=Decimal("600.00"),
            category="moradia",
            type=Transaction.TYPE_EXPENSE,
            date=date(2027, 1, 15),
            recurring_rule=rec_rent,
        )

        # Validação de parâmetro inválido
        bad = self.client.get("/api/transactions/transactions/cashflow-projection/?days=45")
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)

        # Projeção 30 dias a partir de 2026-12-02 (até 2027-01-01)
        res30 = self.client.get(
            "/api/transactions/transactions/cashflow-projection/?days=30&date=2026-12-02"
        )
        self.assertEqual(res30.status_code, status.HTTP_200_OK)
        self.assertEqual(res30.data["days"], 30)
        self.assertEqual(res30.data["starting_balance"], "800.00")
        self.assertTrue(res30.data["negative_risk"])
        self.assertEqual(res30.data["first_negative_date"], "2026-12-15")
        self.assertEqual(res30.data["lowest_balance"], "-200.00")
        self.assertEqual(res30.data["lowest_balance_date"], "2026-12-15")
        # Final: 800 - 400 (10/12) - 600 (15/12) + 1500 (20/12) = 1300.00
        self.assertEqual(res30.data["ending_balance"], "1300.00")
        self.assertEqual(len(res30.data["series"]), 31)

        # Projeção 60 dias (até 2027-01-31): inclui Jan/2027 sem duplicar aluguel de 15/01
        res60 = self.client.get(
            "/api/transactions/transactions/cashflow-projection/?days=60&date=2026-12-02"
        )
        self.assertEqual(res60.status_code, status.HTTP_200_OK)
        self.assertEqual(res60.data["days"], 60)
        # Final: 1300 - 600 (15/01 único) + 1500 (20/01) = 2200.00
        self.assertEqual(res60.data["ending_balance"], "2200.00")
        self.assertEqual(len(res60.data["series"]), 61)
