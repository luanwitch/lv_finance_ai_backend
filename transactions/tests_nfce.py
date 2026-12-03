from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from transactions.models import Transaction, compute_tributo_total
from transactions.nfce_service import (
    NfceExtractionError,
    extract_chave_acesso,
    extract_nfce_from_url,
    extract_nfce_with_ai,
    parse_nfce_html,
    parse_nfce_xml,
)

User = get_user_model()

SAMPLE_CHAVE = "43261212345678000195650010000123451000123456"
SAMPLE_SEFAZ_URL = (
    f"https://www.sefaz.rs.gov.br/NFCE/NFCE-COM.aspx?p={SAMPLE_CHAVE}|2|1|1|ABCDEF"
)

SAMPLE_SVRS_HTML = f"""
<html>
  <body>
    <div id="conteudo">
      <div class="txtCenter">
        <div id="u20" class="txtTopo">SUPERMERCADO BOM PRECO LTDA</div>
        <div class="text">CNPJ: 12.345.678/0001-95</div>
      </div>
      <table id="tabResult">
        <tr id="Item + 1">
          <td>
            <span class="txtTit">ARROZ TIPO 1 5KG</span>
            <span class="RCod">(Código: 1001)</span>
            <span class="Rqtd"><strong>Qtde.:</strong>2</span>
            <span class="RUN"><strong>UN: </strong>PC</span>
            <span class="RvlUnit"><strong>Vl. Unit.:</strong> 24,50</span>
          </td>
          <td class="txtRight"><span class="valor">49,00</span></td>
        </tr>
        <tr id="Item + 2">
          <td>
            <span class="txtTit">CAFE TORRADO 500G</span>
            <span class="RCod">(Código: 2002)</span>
            <span class="Rqtd"><strong>Qtde.:</strong>1</span>
            <span class="RUN"><strong>UN: </strong>UN</span>
            <span class="RvlUnit"><strong>Vl. Unit.:</strong> 18,90</span>
          </td>
          <td class="txtRight"><span class="valor">18,90</span></td>
        </tr>
      </table>
      <div id="totalNota">
        <div id="linhaTotal"><label>Valor total R$:</label><span class="totalNumb txtMax">67,90</span></div>
        <div id="linhaForma"><label>Forma de pagamento:</label><label class="tx">Cartão de Crédito</label></div>
        <div id="linhaTrib">
          <label>Informação dos Tributos Totais Incidentes (Lei Federal 12.741/2012):</label>
          <span class="totalNumb txtObs">14,25</span>
        </div>
      </div>
      <div id="infos">
        <div>Emissão: 01/12/2026 15:20:30</div>
        <div>Trib aprox R$: 5,10 Federal, 8,15 Estadual e 1,00 Municipal - Fonte: IBPT</div>
        <span class="chave">{SAMPLE_CHAVE}</span>
      </div>
    </div>
  </body>
</html>
"""

SAMPLE_HTML_TOTAL_ONLY = f"""
<html>
  <body>
    <div class="txtTopo">PADARIA CENTRAL ME</div>
    <div>CNPJ: 98.765.432/0001-10</div>
    <div>Emissão: 01/12/2026 08:10:00</div>
    <div id="totalNota">
      <span class="totalNumb txtMax">32,50</span>
      <label class="tx">Pix</label>
      <span class="totalNumb txtObs">5,40</span>
    </div>
    <div class="chave">{SAMPLE_CHAVE}</div>
  </body>
</html>
"""

SAMPLE_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<nfeProc xmlns="http://www.portalfiscal.inf.br/nfe" versao="4.00">
  <NFe>
    <infNFe Id="NFe{SAMPLE_CHAVE}" versao="4.00">
      <ide><dhEmi>2026-12-01T10:15:00-03:00</dhEmi></ide>
      <emit><CNPJ>12345678000195</CNPJ><xNome>FARMACIA SAUDE LTDA</xNome></emit>
      <det nItem="1">
        <prod>
          <cProd>7891</cProd>
          <xProd>VITAMINA C 1G</xProd>
          <qCom>1.0000</qCom>
          <uCom>CX</uCom>
          <vUnCom>29.90</vUnCom>
          <vProd>29.90</vProd>
        </prod>
      </det>
      <total>
        <ICMSTot>
          <vNF>29.90</vNF>
          <vTotTrib>6.30</vTotTrib>
        </ICMSTot>
      </total>
      <pag><detPag><tPag>17</tPag><vPag>29.90</vPag></detPag></pag>
      <infAdic><infCpl>Trib aprox R$: 2,10 Federal, 4,20 Estadual e 0,00 Municipal</infCpl></infAdic>
    </infNFe>
  </NFe>
</nfeProc>
"""


class NfceParserUnitTests(TestCase):
    def test_compute_tributo_total_ibpt_sum_and_total_only(self):
        self.assertEqual(
            compute_tributo_total("5.10", "8.15", "1.00", "0.00"),
            Decimal("14.25"),
        )
        self.assertEqual(
            compute_tributo_total("0.00", "0.00", "0.00", "5.40"),
            Decimal("5.40"),
        )
        # Se breakdown soma mais que total explícito parcial, prevalece soma dos componentes
        self.assertEqual(
            compute_tributo_total("4.00", "6.00", "1.00", "10.00"),
            Decimal("11.00"),
        )

    def test_extract_chave_acesso_from_sefaz_url(self):
        self.assertEqual(extract_chave_acesso(SAMPLE_SEFAZ_URL), SAMPLE_CHAVE)

    def test_parse_nfce_html_with_ibpt_breakdown(self):
        data = parse_nfce_html(SAMPLE_SVRS_HTML, url=SAMPLE_SEFAZ_URL)
        self.assertEqual(data["valor_total"], "67.90")
        self.assertEqual(data["tributo_federal"], "5.10")
        self.assertEqual(data["tributo_estadual"], "8.15")
        self.assertEqual(data["tributo_municipal"], "1.00")
        self.assertEqual(data["tributo_total"], "14.25")
        self.assertEqual(data["emitente_nome"], "SUPERMERCADO BOM PRECO LTDA")
        self.assertEqual(data["emitente_cnpj"], "12345678000195")
        self.assertEqual(data["chave_acesso"], SAMPLE_CHAVE)
        self.assertEqual(data["forma_pagamento"], "Cartão de Crédito")
        self.assertEqual(data["date"], "2026-12-01")
        self.assertEqual(data["category"], "alimentacao")
        self.assertEqual(len(data["itens"]), 2)
        self.assertEqual(data["itens"][0]["descricao"], "ARROZ TIPO 1 5KG")

    def test_parse_nfce_html_total_only_without_breakdown(self):
        data = parse_nfce_html(SAMPLE_HTML_TOTAL_ONLY, url=SAMPLE_SEFAZ_URL)
        self.assertEqual(data["valor_total"], "32.50")
        self.assertEqual(data["tributo_federal"], "0.00")
        self.assertEqual(data["tributo_estadual"], "0.00")
        self.assertEqual(data["tributo_municipal"], "0.00")
        self.assertEqual(data["tributo_total"], "5.40")
        self.assertEqual(data["forma_pagamento"], "Pix")
        self.assertEqual(data["category"], "alimentacao")

    def test_parse_nfce_xml(self):
        data = parse_nfce_xml(SAMPLE_XML)
        self.assertEqual(data["valor_total"], "29.90")
        self.assertEqual(data["tributo_federal"], "2.10")
        self.assertEqual(data["tributo_estadual"], "4.20")
        self.assertEqual(data["tributo_total"], "6.30")
        self.assertEqual(data["emitente_nome"], "FARMACIA SAUDE LTDA")
        self.assertEqual(data["forma_pagamento"], "Pix")
        self.assertEqual(data["category"], "saude")
        self.assertEqual(len(data["itens"]), 1)

    def test_extract_nfce_rejects_private_or_non_sefaz_url(self):
        with self.assertRaises(NfceExtractionError):
            extract_nfce_from_url("http://127.0.0.1:8000/secret")
        with self.assertRaises(NfceExtractionError):
            extract_nfce_from_url("https://example.com/nfce")

    def test_compute_tributo_total_discards_inflated_total_above_valor_total(self):
        self.assertEqual(
            compute_tributo_total("12.74", "0.00", "0.00", "387114.00", max_amount="16.47"),
            Decimal("12.74"),
        )
        self.assertEqual(
            compute_tributo_total("0.00", "0.00", "0.00", "387114.00", max_amount="16.47"),
            Decimal("0.00"),
        )

    def test_parse_nfce_html_ignores_spurious_invoice_number_in_tax_regex(self):
        sefaz_rs_html = f"""
        <html>
          <body>
            <div id="conteudo">
              <div id="u20" class="txtTopo">CIA APOLO DE SUPERMERCADOS CAXIAS DO SUL</div>
              <div>CNPJ: 87.558.037/0020-80</div>
              <div id="totalNota">
                <span class="totalNumb txtMax">16,47</span>
                <label class="tx">Pix</label>
              </div>
              <div id="infos">
                <div>Informação dos Tributos Totais Incidentes (Lei Federal 12.741/2012)</div>
                <div>Número NFC-e 387114 Série 101 Emissão: 01/12/2026 18:10:00</div>
                <div>Trib aprox R$: 12,74 Fed e 0,00 Est e 0,00 Mun Fonte: IBPT</div>
                <span class="chave">{SAMPLE_CHAVE}</span>
              </div>
            </div>
          </body>
        </html>
        """
        data = parse_nfce_html(sefaz_rs_html, url=SAMPLE_SEFAZ_URL)
        self.assertEqual(data["emitente_nome"], "CIA APOLO DE SUPERMERCADOS CAXIAS DO SUL")
        self.assertEqual(data["emitente_cnpj"], "87558037002080")
        self.assertEqual(data["valor_total"], "16.47")
        self.assertEqual(data["tributo_federal"], "12.74")
        self.assertEqual(data["tributo_total"], "12.74")


class NfceApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="nfce@lvfinance.ia",
            password="strongpassword123",
        )
        self.client.force_authenticate(user=self.user)
        self.extract_url = "/api/transactions/nfce/extract/"
        self.import_url = "/api/transactions/nfce/import/"
        self.import_receipt_url = "/api/transactions/import-receipt/"
        self.tx_url = "/api/transactions/transactions/"
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_extract_nfce_requires_auth(self):
        self.client.force_authenticate(user=None)
        res = self.client.post(self.extract_url, {"url": SAMPLE_SEFAZ_URL}, format="json")
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

    @patch("transactions.nfce_service.socket.getaddrinfo")
    @patch("transactions.nfce_service.requests.get")
    def test_extract_nfce_from_sefaz_url_endpoint(self, mock_get, mock_dns):
        mock_dns.return_value = [(2, 1, 6, "", ("200.198.128.10", 0))]
        mock_resp = MagicMock()
        mock_resp.text = SAMPLE_SVRS_HTML
        mock_resp.raise_for_status.return_value = None
        mock_get.return_value = mock_resp

        res = self.client.post(
            self.extract_url,
            {"url": SAMPLE_SEFAZ_URL},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["valor_total"], "67.90")
        self.assertEqual(res.data["tributo_total"], "14.25")
        self.assertEqual(res.data["emitente_nome"], "SUPERMERCADO BOM PRECO LTDA")
        self.assertFalse(res.data["already_imported"])

    @override_settings(GEMINI_API_KEY="fake-gemini-key", AI_PROVIDER="gemini")
    @patch("transactions.nfce_service.requests.post")
    def test_extract_nfce_from_image_with_ai(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": (
                                    '{"valor_total": 120.50, "tributo_federal": 10.00, '
                                    '"tributo_estadual": 15.20, "tributo_municipal": 0, '
                                    '"tributo_total": 0, "emitente_nome": "POSTO MODELO", '
                                    '"emitente_cnpj": "11.222.333/0001-44", '
                                    '"data_emissao": "2026-12-01T14:00:00", '
                                    f'"chave_acesso": "{SAMPLE_CHAVE}", '
                                    '"forma_pagamento": "Pix", "categoria": "transporte", '
                                    '"itens": [{"descricao": "Gasolina Comum", "quantidade": 20, "valor_unitario": 6.025, "valor_total": 120.50}]}'
                                )
                            }
                        ]
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        res = self.client.post(
            self.extract_url,
            {"image_base64": "data:image/jpeg;base64,aGVsbG8="},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["valor_total"], "120.50")
        self.assertEqual(res.data["tributo_total"], "25.20")
        self.assertEqual(res.data["category"], "transporte")
        self.assertEqual(res.data["emitente_cnpj"], "11222333000144")

    def test_import_nfce_persists_fields_and_prevents_duplicate_chave_per_user(self):
        payload = {
            "valor_total": "67.90",
            "tributo_federal": "5.10",
            "tributo_estadual": "8.15",
            "tributo_municipal": "1.00",
            "emitente_nome": "SUPERMERCADO BOM PRECO LTDA",
            "emitente_cnpj": "12.345.678/0001-95",
            "data_emissao": "2026-12-01T15:20:30",
            "date": "2026-12-01",
            "chave_acesso": SAMPLE_CHAVE,
            "forma_pagamento": "Cartão de Crédito",
            "category": "alimentacao",
            "itens": [
                {
                    "descricao": "ARROZ TIPO 1 5KG",
                    "quantidade": 2,
                    "valor_unitario": 24.5,
                    "valor_total": 49.0,
                }
            ],
            "nfce_url": SAMPLE_SEFAZ_URL,
        }

        res1 = self.client.post(self.import_url, payload, format="json")
        self.assertEqual(res1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res1.data["amount"], "67.90")
        self.assertEqual(res1.data["valor_total"], "67.90")
        self.assertEqual(res1.data["tributo_total"], "14.25")
        self.assertEqual(res1.data["chave_acesso"], SAMPLE_CHAVE)
        self.assertEqual(len(res1.data["itens"]), 1)

        # Duplicata para o mesmo usuário deve falhar com 400
        res_dup = self.client.post(self.import_url, payload, format="json")
        self.assertEqual(res_dup.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("chave_acesso", res_dup.data)

        # Outro usuário pode importar a mesma chave de acesso normalmente
        other = User.objects.create_user(
            email="other-nfce@lvfinance.ia",
            password="strongpassword123",
        )
        other_client = APIClient()
        other_client.force_authenticate(user=other)
        res_other = other_client.post(self.import_url, payload, format="json")
        self.assertEqual(res_other.status_code, status.HTTP_201_CREATED)

    def test_summary_aggregates_accumulated_taxes_and_expenses(self):
        today = date.today().isoformat()
        self.client.post(
            self.import_url,
            {
                "valor_total": "100.00",
                "tributo_federal": "10.00",
                "tributo_estadual": "12.00",
                "tributo_municipal": "3.00",
                "emitente_nome": "Mercado A",
                "date": today,
                "chave_acesso": "1" * 44,
                "category": "alimentacao",
            },
            format="json",
        )
        # Nota sem detalhamento por esfera (apenas tributo_total aproximado)
        self.client.post(
            self.import_url,
            {
                "valor_total": "50.00",
                "tributo_total": "7.50",
                "emitente_nome": "Padaria B",
                "date": today,
                "chave_acesso": "2" * 44,
                "category": "alimentacao",
            },
            format="json",
        )
        # Transação manual sem NFC-e continua funcionando sem erros
        self.client.post(
            self.tx_url,
            {
                "title": "Lanche manual",
                "amount": "20.00",
                "type": "expense",
                "category": "alimentacao",
                "date": today,
            },
            format="json",
        )

        res = self.client.get(f"{self.tx_url}summary/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(Decimal(str(res.data["expense"])), Decimal("170.00"))
        self.assertEqual(Decimal(str(res.data["tributo_federal"])), Decimal("10.00"))
        self.assertEqual(Decimal(str(res.data["tributo_estadual"])), Decimal("12.00"))
        self.assertEqual(Decimal(str(res.data["tributo_municipal"])), Decimal("3.00"))
        self.assertEqual(Decimal(str(res.data["tributo_total"])), Decimal("32.50"))
        self.assertEqual(res.data["nfce_count"], 2)

        # Filtro de summary por mês (?month=YYYY-MM)
        month_str = today[:7]
        res_month = self.client.get(f"{self.tx_url}summary/?month={month_str}")
        self.assertEqual(res_month.status_code, status.HTTP_200_OK)
        self.assertEqual(Decimal(str(res_month.data["tributo_total"])), Decimal("32.50"))

    def test_transaction_list_avoids_n_plus_one_on_category_fk(self):
        from categories.models import Category

        for i in range(6):
            cat = Category.objects.create(
                user=self.user,
                name=f"Categoria {i}",
                icon="📦",
                type="expense",
            )
            Transaction.objects.create(
                user=self.user,
                title=f"Tx {i}",
                amount=Decimal("10.00"),
                category="",
                category_fk=cat,
                type=Transaction.TYPE_EXPENSE,
                date=date.today(),
            )

        with self.assertNumQueries(1):
            res = self.client.get(self.tx_url)
            self.assertEqual(res.status_code, status.HTTP_200_OK)
            self.assertEqual(len(res.data), 6)

    @override_settings(GEMINI_API_KEY="fake-gemini-key", AI_PROVIDER="gemini")
    @patch("transactions.nfce_service.requests.post")
    def test_import_receipt_multipart_high_confidence_auto_saves(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": (
                                    '{"valor_total": 89.90, "tributo_federal": 6.10, '
                                    '"tributo_estadual": 10.40, "tributo_municipal": 0, '
                                    '"tributo_total": 16.50, "emitente_nome": "MERCADO DO BAIRRO", '
                                    '"emitente_cnpj": "12345678000195", '
                                    '"data_emissao": "2026-12-01T18:00:00", '
                                    f'"chave_acesso": "{SAMPLE_CHAVE}", '
                                    '"forma_pagamento": "Pix", "categoria": "alimentacao", '
                                    '"confidence": "high", "itens": []}'
                                )
                            }
                        ]
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        img = SimpleUploadedFile("cupom.jpg", b"fake-jpeg-bytes", content_type="image/jpeg")
        res = self.client.post(
            self.import_receipt_url,
            {"image": img, "auto_save": "true"},
            format="multipart",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data["saved"])
        self.assertEqual(res.data["confidence"], "high")
        self.assertEqual(res.data["transaction"]["title"], "MERCADO DO BAIRRO")
        self.assertEqual(res.data["transaction"]["amount"], "89.90")
        self.assertEqual(res.data["transaction"]["tributo_total"], "16.50")
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 1)

    @override_settings(GEMINI_API_KEY="fake-gemini-key", AI_PROVIDER="gemini")
    @patch("transactions.nfce_service.requests.post")
    def test_import_receipt_low_confidence_returns_preview_without_saving(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": (
                                    '{"valor_total": 45.00, "tributo_federal": 0, '
                                    '"tributo_estadual": 0, "tributo_municipal": 0, '
                                    '"tributo_total": 0, "emitente_nome": "", '
                                    '"emitente_cnpj": "", "data_emissao": null, '
                                    '"chave_acesso": null, "forma_pagamento": "", '
                                    '"categoria": "outros", "confidence": "low", '
                                    '"confidence_reason": "Foto cortada na parte superior", "itens": []}'
                                )
                            }
                        ]
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        img = SimpleUploadedFile("borrado.jpg", b"fake-jpeg-bytes", content_type="image/jpeg")
        res = self.client.post(
            self.import_receipt_url,
            {"image": img, "auto_save": "true"},
            format="multipart",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(res.data["saved"])
        self.assertEqual(res.data["confidence"], "low")
        self.assertIsNone(res.data["transaction"])
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 0)

    @override_settings(GEMINI_API_KEY="fake-gemini-key", AI_PROVIDER="gemini")
    @patch("transactions.nfce_service.requests.post")
    def test_import_receipt_auto_save_false_returns_preview(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": (
                                    '{"valor_total": 55.00, "tributo_federal": 2.00, '
                                    '"tributo_estadual": 4.00, "tributo_municipal": 0, '
                                    '"tributo_total": 6.00, "emitente_nome": "FARMACIA VIDA", '
                                    '"emitente_cnpj": "", "data_emissao": "2026-12-01", '
                                    '"chave_acesso": null, "forma_pagamento": "Dinheiro", '
                                    '"categoria": "saude", "confidence": "high", "itens": []}'
                                )
                            }
                        ]
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        res = self.client.post(
            self.import_receipt_url,
            {"image_base64": "data:image/jpeg;base64,aGVsbG8=", "auto_save": False},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(res.data["saved"])
        self.assertEqual(res.data["confidence"], "high")
        self.assertEqual(res.data["extracted"]["emitente_nome"], "FARMACIA VIDA")
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 0)

    def test_import_nfce_sanitizes_inflated_tributo_total_and_keeps_full_title(self):
        res = self.client.post(
            self.import_url,
            {
                "valor_total": "16.47",
                "tributo_federal": "12.74",
                "tributo_estadual": "0.00",
                "tributo_municipal": "0.00",
                "tributo_total": "387114.00",
                "emitente_nome": "CIA APOLO DE SUPERMERCADOS CAXIAS DO SUL",
                "emitente_cnpj": "87558037002080",
                "date": "2026-12-01",
                "chave_acesso": SAMPLE_CHAVE,
                "forma_pagamento": "Pix",
                "category": "alimentacao",
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data["title"], "CIA APOLO DE SUPERMERCADOS CAXIAS DO SUL")
        self.assertEqual(res.data["emitente_nome"], "CIA APOLO DE SUPERMERCADOS CAXIAS DO SUL")
        self.assertEqual(res.data["tributo_federal"], "12.74")
        self.assertEqual(res.data["tributo_total"], "12.74")

    @override_settings(GEMINI_API_KEY="fake-gemini-key", AI_PROVIDER="gemini")
    @patch("transactions.nfce_service.requests.post")
    def test_import_receipt_detects_heuristic_duplicate_same_amount_date_emitente(self, mock_post):
        Transaction.objects.create(
            user=self.user,
            title="CIA APOLO DE SUPERMERCADOS",
            emitente_nome="CIA APOLO DE SUPERMERCADOS",
            amount=Decimal("16.47"),
            valor_total=Decimal("16.47"),
            type=Transaction.TYPE_EXPENSE,
            category="alimentacao",
            date=date(2026, 12, 1),
        )

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": (
                                    '{"valor_total": 16.47, "tributo_federal": 2.10, '
                                    '"tributo_estadual": 0, "tributo_municipal": 0, '
                                    '"tributo_total": 2.10, "emitente_nome": "Cia Apolo de Supermercados", '
                                    '"emitente_cnpj": "87558037002080", '
                                    '"data_emissao": "2026-12-01", '
                                    '"chave_acesso": null, "forma_pagamento": "Pix", '
                                    '"categoria": "alimentacao", "confidence": "high", "itens": []}'
                                )
                            }
                        ]
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        res = self.client.post(
            self.import_receipt_url,
            {"image_base64": "data:image/jpeg;base64,aGVsbG8=", "auto_save": True},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res.data["code"], "duplicate_receipt")
        self.assertFalse(res.data["saved"])
        self.assertTrue(res.data["already_imported"])
        self.assertTrue(bool(res.data["duplicate_reason"]))
        self.assertIsNotNone(res.data["existing_transaction"])
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 1)

    @override_settings(GEMINI_API_KEY="fake-gemini-key", AI_PROVIDER="gemini")
    @patch("transactions.views.TransactionSerializer.save")
    @patch("transactions.nfce_service.requests.post")
    def test_import_receipt_handles_concurrent_integrity_error_cleanly(self, mock_post, mock_save):
        from django.db import IntegrityError

        mock_save.side_effect = IntegrityError("UNIQUE constraint failed")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": (
                                    '{"valor_total": 40.00, "tributo_federal": 3.00, '
                                    '"tributo_estadual": 4.00, "tributo_municipal": 0, '
                                    '"tributo_total": 7.00, "emitente_nome": "MERCADO CONCORRENTE", '
                                    f'"emitente_cnpj": "", "data_emissao": "2026-12-01", '
                                    f'"chave_acesso": "{SAMPLE_CHAVE}", "forma_pagamento": "Pix", '
                                    '"categoria": "alimentacao", "confidence": "high", "itens": []}'
                                )
                            }
                        ]
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        res = self.client.post(
            self.import_receipt_url,
            {"image_base64": "data:image/jpeg;base64,aGVsbG8=", "auto_save": True},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res.data["code"], "duplicate_receipt")
        self.assertFalse(res.data["saved"])
        self.assertTrue(res.data["already_imported"])
        self.assertIsNone(res.data["transaction"])

    @override_settings(
        AI_PROVIDER="ollama",
        AI_MODEL="llama3.2",
        NFCE_AI_PROVIDER="",
        NFCE_VISION_MODEL="",
        GEMINI_API_KEY="AIzaTestPrimaryKey",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_extract_receipt_uses_gemini_when_ai_provider_is_ollama_and_model_incompatible(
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
                                "text": '{"emitente_nome":"PADARIA CENTRAL","valor_total":25.50,"data_emissao":"2026-12-01"}'
                            }
                        ]
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        result = extract_nfce_with_ai(image_bytes=b"fake-jpeg-bytes", mime_type="image/jpeg")

        self.assertEqual(result["emitente_nome"], "PADARIA CENTRAL")
        self.assertEqual(result["valor_total"], "25.50")
        called_url = mock_post.call_args.args[0]
        self.assertIn("gemini-2.5-flash:generateContent", called_url)
        self.assertIn("key=AIzaTestPrimaryKey", called_url)

    @override_settings(
        AI_PROVIDER="ollama",
        NFCE_AI_PROVIDER="",
        NFCE_VISION_MODEL="",
        GEMINI_API_KEY="bad-gemini",
        OPENAI_API_KEY="sk-openai-valid",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_extract_receipt_falls_back_from_gemini_error_to_openai(self, mock_post):
        gemini_err = MagicMock()
        gemini_err.status_code = 400
        gemini_err.json.return_value = {"error": {"message": "API key not valid"}}
        gemini_err.text = '{"error": {"message": "API key not valid"}}'

        openai_ok = MagicMock()
        openai_ok.status_code = 200
        openai_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": '{"emitente_nome":"MERCADO FALLBACK","valor_total":42.10,"data_emissao":"2026-12-01"}'
                    }
                }
            ]
        }
        mock_post.side_effect = [gemini_err, openai_ok]

        result = extract_nfce_with_ai(image_bytes=b"fake-jpeg-bytes", mime_type="image/jpeg")

        self.assertEqual(result["emitente_nome"], "MERCADO FALLBACK")
        self.assertEqual(mock_post.call_count, 2)

    @override_settings(
        AI_PROVIDER="gemini",
        NFCE_AI_PROVIDER="",
        NFCE_VISION_MODEL="",
        GEMINI_API_KEY="bad-gemini",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_import_receipt_endpoint_returns_detailed_provider_error(self, mock_post):
        gemini_err = MagicMock()
        gemini_err.status_code = 400
        gemini_err.json.return_value = {"error": {"message": "API key not valid"}}
        gemini_err.text = '{"error": {"message": "API key not valid"}}'
        mock_post.return_value = gemini_err

        res = self.client.post(
            self.import_receipt_url,
            {"image_base64": "data:image/jpeg;base64,aGVsbG8=", "auto_save": True},
            format="json",
        )

        self.assertEqual(res.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertIn("Gemini retornou erro (400): API key not valid", res.data["detail"])

    @override_settings(
        AI_PROVIDER="ollama",
        AI_MODEL="gemini-1.5-flash",
        NFCE_VISION_MODEL="",
        GEMINI_API_KEY="AIzaTestKey",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_extract_receipt_ignores_retired_gemini_model_and_accepts_octet_stream_png(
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
                                "text": '{"emitente_nome":"NUBANK PIX","valor_total":37.50,"tributo_total":0,"forma_pagamento":"Pix","data_emissao":"2026-12-01","confidence":"high"}'
                            }
                        ]
                    }
                }
            ]
        }
        mock_post.return_value = mock_resp

        png_magic = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        uploaded = SimpleUploadedFile(
            "print-pix.bin",
            png_magic,
            content_type="application/octet-stream",
        )
        res = self.client.post(
            self.import_receipt_url,
            {"image": uploaded, "auto_save": "true"},
            format="multipart",
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data["saved"])
        self.assertEqual(res.data["transaction"]["title"], "NUBANK PIX")
        called_url = mock_post.call_args.args[0]
        self.assertIn("gemini-2.5-flash:generateContent", called_url)
        parts = mock_post.call_args.kwargs["json"]["contents"][0]["parts"]
        self.assertEqual(parts[1]["inline_data"]["mime_type"], "image/png")

    @override_settings(
        AI_PROVIDER="gemini",
        GEMINI_API_KEY="AIzaTestKey",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_extract_receipt_handles_empty_gemini_candidates_as_422(self, mock_post):
        empty_resp = MagicMock()
        empty_resp.status_code = 200
        empty_resp.json.return_value = {"candidates": [{"finishReason": "SAFETY"}]}
        mock_post.return_value = empty_resp

        png_magic = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        res = self.client.post(
            self.import_receipt_url,
            {"image": SimpleUploadedFile("p.png", png_magic, content_type="image/png")},
            format="multipart",
        )

        self.assertEqual(res.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertIn("não retornou conteúdo legível", res.data["detail"])

    @override_settings(GEMINI_API_KEY="", OPENAI_API_KEY="", LOVABLE_API_KEY="")
    def test_health_and_runtime_env_gemini_key_diagnostics(self):
        with patch.dict("os.environ", {"GEMINI_API_KEY": "  AIzaRuntimeEnvKey  "}, clear=False):
            res = self.client.get("/health/")
            self.assertEqual(res.status_code, status.HTTP_200_OK)
            data = res.json()
            self.assertTrue(data["gemini_configured"])
            self.assertTrue(data["multimodal_provider_configured"])
            self.assertEqual(data["active_ai_provider"], "gemini")
            self.assertEqual(data["vision_model"], "gemini-2.5-flash")
            self.assertNotIn("AIzaRuntimeEnvKey", str(data))

        with patch.dict(
            "os.environ",
            {
                "GEMINI_API_KEY": "",
                "GOOGLE_API_KEY": "",
                "GOOGLE_GEMINI_API_KEY": "",
                "GEMINI_KEY": "",
                "GROQ_API_KEY": "",
                "OPENROUTER_API_KEY": "",
                "OPENAI_API_KEY": "",
                "LOVABLE_API_KEY": "",
            },
            clear=False,
        ):
            res_empty = self.client.get("/health/")
            self.assertEqual(res_empty.status_code, status.HTTP_200_OK)
            data_empty = res_empty.json()
            self.assertFalse(data_empty["gemini_configured"])
            self.assertFalse(data_empty["groq_configured"])
            self.assertFalse(data_empty["openrouter_configured"])
            self.assertFalse(data_empty["multimodal_provider_configured"])
            self.assertIsNone(data_empty["active_ai_provider"])

    @override_settings(
        AI_PROVIDER="gemini",
        GEMINI_API_KEY="AIzaRestrictedProjectKey",
        GROQ_API_KEY="",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_gemini_403_free_tier_error_returns_actionable_diagnostic(self, mock_post):
        err_resp = MagicMock()
        err_resp.status_code = 403
        err_resp.json.return_value = {
            "error": {
                "message": "The Gemini API free tier is not available for this project. To use the Gemini API, please set up billing to upgrade to the paid tier at https://aistudio.google.com."
            }
        }
        mock_post.return_value = err_resp

        png_magic = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        res = self.client.post(
            self.import_receipt_url,
            {"image": SimpleUploadedFile("p.png", png_magic, content_type="image/png")},
            format="multipart",
        )

        self.assertEqual(res.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertIn("aistudio.google.com/apikey", res.data["detail"])
        self.assertIn("GROQ_API_KEY", res.data["detail"])

    @override_settings(
        AI_PROVIDER="ollama",
        GEMINI_API_KEY="AIzaRestrictedProjectKey",
        GROQ_API_KEY="gsk_test_groq_key",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_extract_receipt_falls_back_from_gemini_403_to_groq_vision(self, mock_post):
        gemini_403 = MagicMock()
        gemini_403.status_code = 403
        gemini_403.json.return_value = {
            "error": {"message": "The Gemini API free tier is not available for this project."}
        }

        groq_ok = MagicMock()
        groq_ok.status_code = 200
        groq_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": '{"emitente_nome":"MERCADO GROQ","valor_total":54.90,"data_emissao":"2026-12-01","confidence":"high"}'
                    }
                }
            ]
        }
        mock_post.side_effect = [gemini_403, groq_ok]

        png_magic = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        res = self.client.post(
            self.import_receipt_url,
            {"image": SimpleUploadedFile("p.png", png_magic, content_type="image/png"), "auto_save": "true"},
            format="multipart",
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data["saved"])
        self.assertEqual(res.data["transaction"]["title"], "MERCADO GROQ")
        self.assertIn("api.groq.com/openai/v1/chat/completions", mock_post.call_args_list[1].args[0])

    @override_settings(
        AI_PROVIDER="groq",
        AI_MODEL="",
        NFCE_VISION_MODEL="",
        GROQ_VISION_MODEL="",
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_test_groq_key",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_groq_404_model_unavailable_falls_back_to_next_candidate_model(self, mock_post):
        groq_404 = MagicMock()
        groq_404.status_code = 404
        groq_404.json.return_value = {
            "error": {
                "message": "The model meta-llama/llama-4-maverick-17b-128e-instruct does not exist or you do not have access to it."
            }
        }

        groq_ok = MagicMock()
        groq_ok.status_code = 200
        groq_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": '{"emitente_nome":"MERCADO QWEN GROQ","valor_total":82.40,"data_emissao":"2026-12-01","confidence":"high"}'
                    }
                }
            ]
        }
        mock_post.side_effect = [groq_404, groq_ok]

        png_magic = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        res = self.client.post(
            self.import_receipt_url,
            {"image": SimpleUploadedFile("p.png", png_magic, content_type="image/png"), "auto_save": "true"},
            format="multipart",
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data["saved"])
        self.assertEqual(res.data["transaction"]["title"], "MERCADO QWEN GROQ")
        self.assertEqual(mock_post.call_count, 2)
        first_model = mock_post.call_args_list[0].kwargs["json"]["model"]
        second_model = mock_post.call_args_list[1].kwargs["json"]["model"]
        self.assertEqual(first_model, "meta-llama/llama-4-maverick-17b-128e-instruct")
        self.assertEqual(second_model, "qwen/qwen3.8-27b")

    @override_settings(
        AI_PROVIDER="groq",
        AI_MODEL="",
        NFCE_VISION_MODEL="",
        GROQ_VISION_MODEL="",
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_test_groq_key",
        OPENROUTER_API_KEY="sk-or-v1-test",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.get")
    @patch("transactions.nfce_service.requests.post")
    def test_groq_all_models_404_falls_back_to_openrouter(self, mock_post, mock_get):
        groq_404 = MagicMock()
        groq_404.status_code = 404
        groq_404.json.return_value = {"error": {"message": "The model does not exist."}}

        models_resp = MagicMock()
        models_resp.status_code = 200
        models_resp.json.return_value = {"data": [{"id": "llama-3.3-70b-versatile"}]}
        mock_get.return_value = models_resp

        openrouter_ok = MagicMock()
        openrouter_ok.status_code = 200
        openrouter_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": '{"emitente_nome":"MERCADO OPENROUTER","valor_total":31.50,"data_emissao":"2026-12-01","confidence":"high"}'
                    }
                }
            ]
        }

        # 5 modelos estáticos da Groq falham com 404 -> descoberta não encontra visão extra -> cai para OpenRouter
        mock_post.side_effect = [groq_404, groq_404, groq_404, groq_404, groq_404, openrouter_ok]

        png_magic = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        res = self.client.post(
            self.import_receipt_url,
            {"image": SimpleUploadedFile("p.png", png_magic, content_type="image/png"), "auto_save": "true"},
            format="multipart",
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data["transaction"]["title"], "MERCADO OPENROUTER")
        self.assertIn("openrouter.ai/api/v1/chat/completions", mock_post.call_args_list[-1].args[0])
        self.assertEqual(mock_post.call_args_list[-1].kwargs["json"]["model"], "openrouter/free")

    @override_settings(
        AI_PROVIDER="groq",
        AI_MODEL="",
        NFCE_VISION_MODEL="",
        GROQ_VISION_MODEL="",
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_test_groq_key",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.get")
    @patch("transactions.nfce_service.requests.post")
    def test_groq_static_candidates_404_discovers_live_groq_vision_model(self, mock_post, mock_get):
        groq_404 = MagicMock()
        groq_404.status_code = 404
        groq_404.json.return_value = {"error": {"message": "The model does not exist."}}

        models_resp = MagicMock()
        models_resp.status_code = 200
        models_resp.json.return_value = {
            "data": [
                {"id": "whisper-large-v3"},
                {"id": "qwen/qwen2.5-vl-32b-instruct"},
            ]
        }
        mock_get.return_value = models_resp

        discovered_ok = MagicMock()
        discovered_ok.status_code = 200
        discovered_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": '{"emitente_nome":"PADARIA LIVE DISCOVERY","valor_total":19.90,"data_emissao":"2026-12-01","confidence":"high"}'
                    }
                }
            ]
        }
        mock_post.side_effect = [groq_404, groq_404, groq_404, groq_404, groq_404, discovered_ok]

        png_magic = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        res = self.client.post(
            self.import_receipt_url,
            {"image": SimpleUploadedFile("p.png", png_magic, content_type="image/png"), "auto_save": "true"},
            format="multipart",
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data["transaction"]["title"], "PADARIA LIVE DISCOVERY")
        self.assertEqual(mock_post.call_args_list[-1].kwargs["json"]["model"], "qwen/qwen2.5-vl-32b-instruct")

    @override_settings(
        AI_PROVIDER="groq",
        GROQ_VISION_MODEL="qwen/qwen3.8-27b",
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_test_groq_key",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    def test_health_exposes_groq_vision_model_override(self):
        res = self.client.get("/health/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        payload = res.json()
        self.assertEqual(payload["active_ai_provider"], "groq")
        self.assertEqual(payload["vision_model"], "qwen/qwen3.8-27b")

    @override_settings(
        AI_PROVIDER="groq",
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_test_groq_key",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_same_receipt_file_uploaded_twice_blocks_before_ai_with_409(self, mock_post):
        groq_ok = MagicMock()
        groq_ok.status_code = 200
        groq_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": '{"emitente_nome":"MERCADO HASH","valor_total":42.50,"data_emissao":"2026-12-01","confidence":"high"}'
                    }
                }
            ]
        }
        mock_post.return_value = groq_ok

        png_magic = b"\x89PNG\r\n\x1a\n" + b"unique-receipt-bytes-001"
        res1 = self.client.post(
            self.import_receipt_url,
            {"image": SimpleUploadedFile("print.png", png_magic, content_type="image/png"), "auto_save": "true"},
            format="multipart",
        )
        self.assertEqual(res1.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res1.data["saved"])
        saved_tx = Transaction.objects.get(id=res1.data["transaction"]["id"])
        self.assertEqual(len(saved_tx.receipt_hash or ""), 64)
        self.assertEqual(mock_post.call_count, 1)

        # Reenvio do exato mesmo arquivo deve bloquear em 409 sem chamar a IA novamente
        res2 = self.client.post(
            self.import_receipt_url,
            {"image": SimpleUploadedFile("print-copy.png", png_magic, content_type="image/png"), "auto_save": "true"},
            format="multipart",
        )
        self.assertEqual(res2.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res2.data["code"], "duplicate_receipt")
        self.assertEqual(res2.data["duplicate_layer"], "image_hash")
        self.assertTrue(res2.data["already_imported"])
        self.assertEqual(res2.data["existing_transaction"]["id"], saved_tx.id)
        self.assertEqual(res2.data["detail"], "Este comprovante/print já foi importado anteriormente.")
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 1)

    @override_settings(
        AI_PROVIDER="groq",
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_test_groq_key",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_different_prints_same_nfce_key_or_pix_e2e_block_with_409_after_ai(self, mock_post):
        sample_e2e = "E12345678202612011530ABC12345678"

        def _groq_json(payload_str: str):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"choices": [{"message": {"content": payload_str}}]}
            return resp

        mock_post.side_effect = [
            _groq_json(
                f'{{"emitente_nome":"LOJA PIX A","valor_total":99.90,"data_emissao":"2026-12-01","e2e_id":"{sample_e2e}","confidence":"high"}}'
            ),
            _groq_json(
                f'{{"emitente_nome":"LOJA PIX A","valor_total":99.90,"data_emissao":"2026-12-01","e2e_id":"{sample_e2e.lower()}","confidence":"high"}}'
            ),
        ]

        png_crop_1 = b"\x89PNG\r\n\x1a\n" + b"pix-print-inteiro"
        png_crop_2 = b"\x89PNG\r\n\x1a\n" + b"pix-print-cortado-diferente"

        res1 = self.client.post(
            self.import_receipt_url,
            {"image": SimpleUploadedFile("pix1.png", png_crop_1, content_type="image/png"), "auto_save": "true"},
            format="multipart",
        )
        self.assertEqual(res1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res1.data["transaction"]["pix_e2e_id"], sample_e2e)

        res2 = self.client.post(
            self.import_receipt_url,
            {"image": SimpleUploadedFile("pix2.png", png_crop_2, content_type="image/png"), "auto_save": "true"},
            format="multipart",
        )
        self.assertEqual(res2.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res2.data["code"], "duplicate_receipt")
        self.assertEqual(res2.data["duplicate_layer"], "semantic_e2e")
        self.assertTrue(res2.data["already_imported"])
        self.assertEqual(res2.data["existing_transaction"]["id"], res1.data["transaction"]["id"])
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 1)

    @override_settings(
        AI_PROVIDER="groq",
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_test_groq_key",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_different_prints_semantic_duplicate_allows_force_save(self, mock_post):
        def _groq_json():
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {
                "choices": [
                    {
                        "message": {
                            "content": '{"emitente_nome":"CAFÉ DO CENTRO","valor_total":24.00,"data_emissao":"2026-12-01","confidence":"high"}'
                        }
                    }
                ]
            }
            return resp

        mock_post.side_effect = [_groq_json(), _groq_json(), _groq_json()]

        res1 = self.client.post(
            self.import_receipt_url,
            {"image": SimpleUploadedFile("cafe1.png", b"\x89PNG\r\n\x1a\n" + b"cafe-1", content_type="image/png"), "auto_save": "true"},
            format="multipart",
        )
        self.assertEqual(res1.status_code, status.HTTP_201_CREATED)

        res2 = self.client.post(
            self.import_receipt_url,
            {"image": SimpleUploadedFile("cafe2.png", b"\x89PNG\r\n\x1a\n" + b"cafe-2", content_type="image/png"), "auto_save": "true"},
            format="multipart",
        )
        self.assertEqual(res2.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(res2.data["duplicate_layer"], "semantic_fields")

        res_forced = self.client.post(
            self.import_receipt_url,
            {
                "image": SimpleUploadedFile("cafe2.png", b"\x89PNG\r\n\x1a\n" + b"cafe-2", content_type="image/png"),
                "auto_save": "true",
                "force_save": "true",
            },
            format="multipart",
        )
        self.assertEqual(res_forced.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res_forced.data["saved"])
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 2)

    @override_settings(
        AI_PROVIDER="groq",
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_test_groq_key",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_pix_print_with_null_emitente_cnpj_and_negative_amount_debits_balance_as_expense(
        self, mock_post
    ):
        Transaction.objects.create(
            user=self.user,
            title="Salário",
            amount=Decimal("500.00"),
            type=Transaction.TYPE_INCOME,
            category="salario",
            date=date(2026, 12, 1),
        )

        groq_ok = MagicMock()
        groq_ok.status_code = 200
        groq_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"emitente_nome":"MARIA PIX","emitente_cnpj":null,'
                            '"valor_total":-125.50,"tributo_federal":null,"tributo_total":0,'
                            '"data_emissao":"2026-12-01","forma_pagamento":"Pix","confidence":"high"}'
                        )
                    }
                }
            ]
        }
        mock_post.return_value = groq_ok

        res = self.client.post(
            self.import_receipt_url,
            {
                "image": SimpleUploadedFile("pix.png", b"\x89PNG\r\n\x1a\n" + b"pix-null-cnpj", content_type="image/png"),
                "auto_save": "true",
            },
            format="multipart",
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data["saved"])
        self.assertEqual(res.data["transaction"]["type"], Transaction.TYPE_EXPENSE)
        self.assertEqual(res.data["transaction"]["amount"], "125.50")
        self.assertEqual(res.data["transaction"]["emitente_cnpj"], "")

        summary_res = self.client.get("/api/transactions/transactions/summary/")
        self.assertEqual(summary_res.status_code, status.HTTP_200_OK)
        self.assertEqual(summary_res.data["income"], Decimal("500.00"))
        self.assertEqual(summary_res.data["expense"], Decimal("125.50"))
        self.assertEqual(summary_res.data["balance"], Decimal("374.50"))

    def test_nfce_import_accepts_null_emitente_cnpj_and_debits_summary(self):
        Transaction.objects.create(
            user=self.user,
            title="Saldo inicial",
            amount=Decimal("200.00"),
            type=Transaction.TYPE_INCOME,
            category="outros",
            date=date(2026, 12, 1),
        )

        res = self.client.post(
            self.import_url,
            {
                "valor_total": "40.00",
                "tributo_federal": "0.00",
                "tributo_estadual": "0.00",
                "tributo_municipal": "0.00",
                "tributo_total": "0.00",
                "emitente_nome": "PIX SEM CNPJ",
                "emitente_cnpj": None,
                "date": "2026-12-01",
                "forma_pagamento": None,
                "nfce_url": None,
                "category": "outros",
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data["type"], Transaction.TYPE_EXPENSE)
        self.assertEqual(res.data["emitente_cnpj"], "")
        self.assertEqual(res.data["amount"], "40.00")

        summary_res = self.client.get("/api/transactions/transactions/summary/")
        self.assertEqual(summary_res.status_code, status.HTTP_200_OK)
        self.assertEqual(summary_res.data["balance"], Decimal("160.00"))

    @override_settings(
        AI_PROVIDER="groq",
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_test_groq_key",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_pix_recebido_receipt_saves_as_income_and_credits_summary(self, mock_post):
        groq_ok = MagicMock()
        groq_ok.status_code = 200
        groq_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"type":"income","emitente_nome":"CLIENTE ABC","emitente_cnpj":null,'
                            '"valor_total":350.00,"tributo_federal":0,"tributo_total":0,'
                            '"data_emissao":"2026-12-01","forma_pagamento":"Pix recebido","confidence":"high"}'
                        )
                    }
                }
            ]
        }
        mock_post.return_value = groq_ok

        res = self.client.post(
            self.import_receipt_url,
            {
                "image": SimpleUploadedFile("pix-in.png", b"\x89PNG\r\n\x1a\n" + b"pix-in-income", content_type="image/png"),
                "auto_save": "true",
            },
            format="multipart",
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data["saved"])
        self.assertEqual(res.data["transaction"]["type"], Transaction.TYPE_INCOME)
        self.assertEqual(res.data["transaction"]["amount"], "350.00")
        self.assertTrue(res.data["transaction"]["description"].startswith("Comprovante · CLIENTE ABC"))

        summary_res = self.client.get("/api/transactions/transactions/summary/")
        self.assertEqual(summary_res.status_code, status.HTTP_200_OK)
        self.assertEqual(summary_res.data["income"], Decimal("350.00"))
        self.assertEqual(summary_res.data["expense"], Decimal("0.00"))
        self.assertEqual(summary_res.data["balance"], Decimal("350.00"))

    @override_settings(
        AI_PROVIDER="groq",
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_test_groq_key",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_pix_recebido_inferred_from_text_without_explicit_type(self, mock_post):
        groq_ok = MagicMock()
        groq_ok.status_code = 200
        groq_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"emitente_nome":"FULANO TRANSFERÊNCIA RECEBIDA","emitente_cnpj":null,'
                            '"valor_total":180.00,"data_emissao":"2026-12-01","forma_pagamento":"Pix recebido","confidence":"high"}'
                        )
                    }
                }
            ]
        }
        mock_post.return_value = groq_ok

        res = self.client.post(
            self.import_receipt_url,
            {
                "image": SimpleUploadedFile("pix-in-2.png", b"\x89PNG\r\n\x1a\n" + b"pix-in-inferred", content_type="image/png"),
                "auto_save": "true",
            },
            format="multipart",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data["transaction"]["type"], Transaction.TYPE_INCOME)

    @override_settings(
        AI_PROVIDER="groq",
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_test_groq_key",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_end_to_end_formdata_import_receipt_persists_and_lists_at_top(self, mock_post):
        import hashlib
        from django.utils import timezone

        Transaction.objects.create(
            user=self.user,
            title="Lançamento Antigo",
            amount=Decimal("10.00"),
            type=Transaction.TYPE_EXPENSE,
            category="outros",
            date=date(2026, 11, 15),
        )
        initial_count = Transaction.objects.filter(user=self.user).count()

        today_str = timezone.localdate().isoformat()
        groq_ok = MagicMock()
        groq_ok.status_code = 200
        groq_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"type":"expense","emitente_nome":"MERCADO E2E FORM","emitente_cnpj":null,'
                            '"valor_total":64.20,"tributo_federal":3.10,"tributo_estadual":4.00,'
                            '"tributo_municipal":0,"tributo_total":7.10,'
                            '"data_emissao":null,"forma_pagamento":"Pix","categoria":"alimentacao","confidence":"high"}'
                        )
                    }
                }
            ]
        }
        mock_post.return_value = groq_ok

        img_bytes = b"\xff\xd8\xff\xe0" + b"e2e-jpeg-formdata-payload"
        receipt_hash = hashlib.sha256(img_bytes).hexdigest()

        res = self.client.post(
            self.import_receipt_url,
            {
                "image": SimpleUploadedFile("receipt.jpg", img_bytes, content_type="image/jpeg"),
                "receipt_hash": receipt_hash,
                "auto_save": "true",
            },
            format="multipart",
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data["saved"])
        created_tx = res.data["transaction"]
        self.assertEqual(created_tx["date"], today_str)
        self.assertEqual(created_tx["receipt_hash"], receipt_hash)
        self.assertEqual(Transaction.objects.filter(user=self.user).count(), initial_count + 1)

        list_res = self.client.get("/api/transactions/transactions/")
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        self.assertIsInstance(list_res.data, list)
        self.assertEqual(list_res.data[0]["id"], created_tx["id"])
        self.assertEqual(list_res.data[0]["title"], "MERCADO E2E FORM")

        summary_res = self.client.get("/api/transactions/transactions/summary/")
        self.assertEqual(summary_res.status_code, status.HTTP_200_OK)
        self.assertEqual(summary_res.data["expense"], Decimal("74.20"))
        self.assertEqual(summary_res.data["tributo_total"], Decimal("7.10"))

    def test_parse_nfce_datetime_handles_pt_months_and_missing_year(self):
        from django.utils import timezone
        from .nfce_service import parse_nfce_datetime

        year = timezone.localdate().year
        _, iso1 = parse_nfce_datetime("02 dez 2026")
        self.assertEqual(iso1, "2026-12-02")
        _, iso2 = parse_nfce_datetime("02/12")
        self.assertEqual(iso2, f"{year}-12-02")

    @override_settings(
        AI_PROVIDER="groq",
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_test_groq_key",
        OPENROUTER_API_KEY="sk-or-v1-test-key",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_groq_429_rate_limit_falls_back_immediately_to_openrouter(self, mock_post):
        groq_429 = MagicMock()
        groq_429.status_code = 429
        groq_429.headers = {"Retry-After": "6"}
        groq_429.json.return_value = {
            "error": {"message": "Rate limit reached for model meta-llama/llama-4-maverick-17b-128e-instruct. Please try again in 5.8s."}
        }

        openrouter_ok = MagicMock()
        openrouter_ok.status_code = 200
        openrouter_ok.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": '{"type":"expense","emitente_nome":"MERCADO OPENROUTER 429 FALLBACK","valor_total":48.00,"data_emissao":"2026-12-02","confidence":"high"}'
                    }
                }
            ]
        }
        mock_post.side_effect = [groq_429, openrouter_ok]

        res = self.client.post(
            self.import_receipt_url,
            {
                "image": SimpleUploadedFile("p.png", b"\x89PNG\r\n\x1a\n" + b"groq-429-fallback", content_type="image/png"),
                "auto_save": "true",
            },
            format="multipart",
        )

        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data["saved"])
        self.assertEqual(res.data["transaction"]["title"], "MERCADO OPENROUTER 429 FALLBACK")
        self.assertEqual(mock_post.call_count, 2)
        self.assertIn("api.groq.com/openai/v1/chat/completions", mock_post.call_args_list[0].args[0])
        self.assertIn("openrouter.ai/api/v1/chat/completions", mock_post.call_args_list[1].args[0])

    @override_settings(
        AI_PROVIDER="groq",
        GEMINI_API_KEY="",
        GROQ_API_KEY="gsk_test_groq_key",
        OPENROUTER_API_KEY="",
        OPENAI_API_KEY="",
        LOVABLE_API_KEY="",
    )
    @patch("transactions.nfce_service.requests.post")
    def test_all_providers_429_returns_http_429_with_retry_after(self, mock_post):
        groq_429 = MagicMock()
        groq_429.status_code = 429
        groq_429.headers = {"Retry-After": "4"}
        groq_429.json.return_value = {
            "error": {"message": "Rate limit reached for model. Please try again in 4.0s."}
        }
        mock_post.return_value = groq_429

        res = self.client.post(
            self.import_receipt_url,
            {
                "image": SimpleUploadedFile("p.png", b"\x89PNG\r\n\x1a\n" + b"all-429", content_type="image/png"),
                "auto_save": "true",
            },
            format="multipart",
        )

        self.assertEqual(res.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(res["Retry-After"], "4")
        self.assertEqual(res.data["code"], "rate_limit_exceeded")
        self.assertEqual(res.data["retry_after"], 4)

    @patch("transactions.views._extract_receipt_payload_from_prepared")
    def test_import_receipt_stores_compressed_thumbnail_and_serves_receipt_endpoint(
        self, mock_extract
    ):
        import io
        from PIL import Image, ImageDraw

        img = Image.new("RGB", (1200, 1600), (245, 245, 250))
        draw = ImageDraw.Draw(img)
        for y in range(40, 1560, 40):
            draw.rectangle([80, y, 1120, y + 18], fill=(30, 40, 80))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        large_png_bytes = buf.getvalue()

        mock_extract.return_value = {
            "type": "expense",
            "valor_total": Decimal("129.90"),
            "tributo_federal": Decimal("4.50"),
            "tributo_estadual": Decimal("8.00"),
            "tributo_municipal": Decimal("0.00"),
            "tributo_total": Decimal("12.50"),
            "emitente_nome": "SUPERMERCADO MINIATURA TESTE",
            "emitente_cnpj": "",
            "data_emissao": None,
            "date": "2026-12-02",
            "chave_acesso": None,
            "pix_e2e_id": None,
            "forma_pagamento": "Pix",
            "itens": [],
            "nfce_url": "",
            "category": "alimentacao",
            "source": "ai_vision",
            "confidence": "high",
        }

        res = self.client.post(
            self.import_receipt_url,
            {
                "image": SimpleUploadedFile("receipt.png", large_png_bytes, content_type="image/png"),
                "auto_save": "true",
            },
            format="multipart",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data["saved"])
        tx_data = res.data["transaction"]
        self.assertTrue(tx_data["has_receipt"])
        self.assertNotIn("receipt_thumbnail", tx_data)

        tx_id = tx_data["id"]
        saved_tx = Transaction.objects.get(pk=tx_id)
        self.assertIsNotNone(saved_tx.receipt_thumbnail)
        thumb_raw = bytes(saved_tx.receipt_thumbnail)
        self.assertGreater(len(thumb_raw), 0)
        self.assertLessEqual(len(thumb_raw), 80 * 1024)
        with Image.open(io.BytesIO(thumb_raw)) as thumb_img:
            self.assertLessEqual(thumb_img.width, 600)

        # Listagem expõe has_receipt sem vazar bytes da miniatura
        list_res = self.client.get("/api/transactions/transactions/")
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        row = next(item for item in list_res.data if item["id"] == tx_id)
        self.assertTrue(row["has_receipt"])
        self.assertNotIn("receipt_thumbnail", row)

        # Endpoint /receipt/ retorna JSON com data_url leve
        receipt_res = self.client.get(f"/api/transactions/transactions/{tx_id}/receipt/")
        self.assertEqual(receipt_res.status_code, status.HTTP_200_OK)
        self.assertEqual(receipt_res.data["id"], tx_id)
        self.assertTrue(receipt_res.data["data_url"].startswith("data:image/"))
        self.assertEqual(receipt_res.data["size_bytes"], len(thumb_raw))

        # ?raw=1 retorna imagem binária direta
        raw_res = self.client.get(f"/api/transactions/transactions/{tx_id}/receipt/?raw=1")
        self.assertEqual(raw_res.status_code, status.HTTP_200_OK)
        self.assertTrue(raw_res["Content-Type"].startswith("image/"))
        self.assertEqual(raw_res.content, thumb_raw)

        # Outro usuário recebe 404
        other_user = User.objects.create_user(
            email="other_receipt@example.com",
            password="StrongPassword123!",
        )
        other_client = APIClient()
        other_client.force_authenticate(user=other_user)
        forbidden_res = other_client.get(f"/api/transactions/transactions/{tx_id}/receipt/")
        self.assertEqual(forbidden_res.status_code, status.HTTP_404_NOT_FOUND)

    def test_nfce_import_stores_thumbnail_and_missing_receipt_returns_404(self):
        import base64
        import io
        from PIL import Image

        img = Image.new("RGB", (900, 1200), (20, 120, 80))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        data_url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

        with_img_res = self.client.post(
            self.import_url,
            {
                "type": "expense",
                "valor_total": "55.00",
                "tributo_federal": "2.00",
                "tributo_estadual": "3.00",
                "tributo_municipal": "0.00",
                "tributo_total": "5.00",
                "emitente_nome": "FARMACIA THUMB IMPORT",
                "emitente_cnpj": "",
                "date": "2026-12-02",
                "category": "saude",
                "image_base64": data_url,
            },
            format="json",
        )
        self.assertEqual(with_img_res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(with_img_res.data["has_receipt"])
        tx_with_id = with_img_res.data["id"]

        rec_ok = self.client.get(f"/api/transactions/transactions/{tx_with_id}/receipt/")
        self.assertEqual(rec_ok.status_code, status.HTTP_200_OK)
        with Image.open(io.BytesIO(base64.b64decode(rec_ok.data["image_base64"]))) as saved_thumb:
            self.assertLessEqual(saved_thumb.width, 600)

        without_img_res = self.client.post(
            self.import_url,
            {
                "type": "expense",
                "valor_total": "19.90",
                "tributo_federal": "0.00",
                "tributo_estadual": "0.00",
                "tributo_municipal": "0.00",
                "tributo_total": "0.00",
                "emitente_nome": "PADARIA SEM FOTO",
                "emitente_cnpj": "",
                "date": "2026-12-02",
                "category": "alimentacao",
            },
            format="json",
        )
        self.assertEqual(without_img_res.status_code, status.HTTP_201_CREATED)
        self.assertFalse(without_img_res.data["has_receipt"])
        rec_404 = self.client.get(
            f"/api/transactions/transactions/{without_img_res.data['id']}/receipt/"
        )
        self.assertEqual(rec_404.status_code, status.HTTP_404_NOT_FOUND)

    def test_accounts_crud_balance_and_credit_card_invoice_cycle(self):
        acc_res = self.client.post(
            "/api/transactions/accounts/",
            {
                "name": "Conta Nubank",
                "type": "checking",
                "initial_balance": "1000.00",
            },
            format="json",
        )
        self.assertEqual(acc_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(acc_res.data["institution"], "nubank")
        checking_id = acc_res.data["id"]

        card_res = self.client.post(
            "/api/transactions/accounts/",
            {
                "name": "Cartão Itaú",
                "type": "credit_card",
                "credit_limit": "5000.00",
                "closing_day": 10,
                "due_day": 17,
            },
            format="json",
        )
        self.assertEqual(card_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(card_res.data["institution"], "itau")
        card_id = card_res.data["id"]

        # Movimentações na conta corrente (+200, -50) -> saldo esperado = 1150.00
        self.client.post(
            self.tx_url,
            {
                "title": "Freela",
                "amount": "200.00",
                "category": "salario",
                "type": "income",
                "date": "2026-12-01",
                "description": "Freela",
                "account": checking_id,
            },
            format="json",
        )
        self.client.post(
            self.tx_url,
            {
                "title": "Cafe",
                "amount": "50.00",
                "category": "alimentacao",
                "type": "expense",
                "date": "2026-12-02",
                "description": "Cafe",
                "account": checking_id,
            },
            format="json",
        )
        # Compra antes do fechamento dia 10 (fatura 2026-12) e outra após dia 10 (fatura 2027-01)
        self.client.post(
            self.tx_url,
            {
                "title": "Compra Fatura Dez",
                "amount": "300.00",
                "category": "alimentacao",
                "type": "expense",
                "date": "2026-12-05",
                "description": "Compra Fatura Dez",
                "account": card_id,
            },
            format="json",
        )
        self.client.post(
            self.tx_url,
            {
                "title": "Compra Fatura Jan",
                "amount": "120.00",
                "category": "alimentacao",
                "type": "expense",
                "date": "2026-12-15",
                "description": "Compra Fatura Jan",
                "account": card_id,
            },
            format="json",
        )

        list_acc = self.client.get("/api/transactions/accounts/?month=2026-12")
        self.assertEqual(list_acc.status_code, status.HTTP_200_OK)
        checking_data = next(a for a in list_acc.data if a["id"] == checking_id)
        card_data = next(a for a in list_acc.data if a["id"] == card_id)
        self.assertEqual(checking_data["current_balance"], "1150.00")
        self.assertEqual(card_data["current_invoice_amount"], "300.00")
        self.assertEqual(card_data["available_limit"], "4700.00")

        inv_txs = self.client.get(f"{self.tx_url}?account={card_id}&invoice_month=2026-12")
        self.assertEqual(inv_txs.status_code, status.HTTP_200_OK)
        self.assertEqual(len(inv_txs.data), 1)
        self.assertEqual(inv_txs.data[0]["title"], "Compra Fatura Dez")

    @patch("transactions.views._extract_receipt_payload_from_prepared")
    def test_receipt_extraction_detects_bank_links_account_and_generates_installments(
        self, mock_extract
    ):
        from .models import Account

        checking_nu = Account.objects.create(
            user=self.user,
            name="Conta Nubank",
            type=Account.TYPE_CHECKING,
            institution="nubank",
        )
        card_nu = Account.objects.create(
            user=self.user,
            name="Cartão Nubank",
            type=Account.TYPE_CREDIT_CARD,
            institution="nubank",
            closing_day=10,
            due_day=17,
        )

        mock_extract.return_value = {
            "type": "expense",
            "valor_total": Decimal("419.70"),
            "tributo_federal": Decimal("0.00"),
            "tributo_estadual": Decimal("0.00"),
            "tributo_municipal": Decimal("0.00"),
            "tributo_total": Decimal("0.00"),
            "emitente_nome": "LOJA ELETRONICOS ONLINE",
            "emitente_cnpj": "",
            "data_emissao": None,
            "date": "2026-12-05",
            "chave_acesso": None,
            "pix_e2e_id": None,
            "forma_pagamento": "Cartão de Crédito 3x de R$ 139,90",
            "bank_hint": "nubank",
            "installment_count": 3,
            "installment_number": 1,
            "itens": [],
            "nfce_url": "",
            "category": "outros",
            "source": "ai_vision",
            "confidence": "high",
        }

        res = self.client.post(
            self.import_receipt_url,
            {
                "image": SimpleUploadedFile(
                    "nubank-3x.png",
                    b"\x89PNG\r\n\x1a\n" + b"nubank-installments-receipt",
                    content_type="image/png",
                ),
                "auto_save": "true",
            },
            format="multipart",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data["saved"])
        self.assertEqual(res.data["suggested_account_id"], card_nu.id)
        self.assertNotEqual(res.data["suggested_account_id"], checking_nu.id)
        self.assertEqual(res.data["created_installments_count"], 3)
        self.assertEqual(res.data["transaction"]["account"], card_nu.id)
        self.assertEqual(res.data["transaction"]["amount"], "139.90")
        self.assertEqual(res.data["transaction"]["installment_number"], 1)
        self.assertEqual(res.data["transaction"]["installment_count"], 3)

        group_id = res.data["transaction"]["installment_group_id"]
        series = list(
            Transaction.objects.filter(user=self.user, installment_group_id=group_id).order_by(
                "installment_number"
            )
        )
        self.assertEqual(len(series), 3)
        self.assertEqual([t.date.isoformat() for t in series], ["2026-12-05", "2027-01-05", "2027-02-05"])
        self.assertEqual([str(t.amount) for t in series], ["139.90", "139.90", "139.90"])

    def test_manual_installments_clamp_month_end_and_delete_group(self):
        from .models import Account

        card = Account.objects.create(
            user=self.user,
            name="Cartão Inter",
            type=Account.TYPE_CREDIT_CARD,
            institution="inter",
        )
        res = self.client.post(
            self.tx_url,
            {
                "title": "Notebook Loja",
                "amount": "100.00",
                "category": "outros",
                "type": "expense",
                "date": "2026-01-31",
                "description": "Compra notebook",
                "account": card.id,
                "installment_count": 3,
                "installment_number": 1,
                "installment_amount_mode": "per_installment",
            },
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        group_id = res.data["installment_group_id"]
        series = list(
            Transaction.objects.filter(user=self.user, installment_group_id=group_id).order_by(
                "installment_number"
            )
        )
        self.assertEqual(len(series), 3)
        self.assertEqual([t.date.isoformat() for t in series], ["2026-01-31", "2026-02-28", "2026-03-31"])
        self.assertEqual([t.account_id for t in series], [card.id, card.id, card.id])

        del_res = self.client.delete(f"{self.tx_url}{series[0].id}/?scope=group")
        self.assertEqual(del_res.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(
            Transaction.objects.filter(user=self.user, installment_group_id=group_id).count(),
            0,
        )

    def test_recurring_transactions_crud_summary_and_idempotent_materialize(self):
        from .models import Account, RecurringTransaction

        acc = Account.objects.create(
            user=self.user,
            name="Conta Nubank",
            type=Account.TYPE_CHECKING,
            institution="nubank",
        )
        r_monthly = self.client.post(
            "/api/transactions/recurring/",
            {
                "title": "Internet Fibra",
                "amount": "120.00",
                "type": "expense",
                "category": "moradia",
                "account": acc.id,
                "frequency": "monthly",
                "due_day": 5,
                "start_date": "2026-11-01",
                "is_active": True,
                "auto_generate": True,
            },
            format="json",
        )
        self.assertEqual(r_monthly.status_code, status.HTTP_201_CREATED)
        monthly_id = r_monthly.data["id"]

        # Semanal começando terça 2026-12-01 -> 5 terças-feiras em Dezembro 2026 (1, 8, 15, 22, 29)
        r_weekly = self.client.post(
            "/api/transactions/recurring/",
            {
                "title": "Feira Semanal",
                "amount": "50.00",
                "type": "expense",
                "category": "alimentacao",
                "frequency": "weekly",
                "due_day": 1,
                "start_date": "2026-12-01",
            },
            format="json",
        )
        self.assertEqual(r_weekly.status_code, status.HTTP_201_CREATED)

        summary_res = self.client.get("/api/transactions/recurring/summary/?month=2026-12")
        self.assertEqual(summary_res.status_code, status.HTTP_200_OK)
        self.assertEqual(summary_res.data["committed_expense"], "370.00")
        self.assertEqual(summary_res.data["pending_occurrences_count"], 6)

        mat_1 = self.client.post(
            "/api/transactions/recurring/materialize/",
            {"month": "2026-12"},
            format="json",
        )
        self.assertEqual(mat_1.status_code, status.HTTP_200_OK)
        self.assertEqual(mat_1.data["created_count"], 6)
        self.assertEqual(mat_1.data["skipped_count"], 0)
        self.assertEqual(
            Transaction.objects.filter(user=self.user, recurring_rule_id=monthly_id).count(),
            1,
        )

        # Segunda materialização no mesmo mês NÃO cria duplicatas
        mat_2 = self.client.post(
            "/api/transactions/recurring/materialize/",
            {"month": "2026-12"},
            format="json",
        )
        self.assertEqual(mat_2.status_code, status.HTTP_200_OK)
        self.assertEqual(mat_2.data["created_count"], 0)
        self.assertEqual(mat_2.data["skipped_count"], 6)

        # Pausar a regra mensal reduz comprometimento previsto
        pause_res = self.client.patch(
            f"/api/transactions/recurring/{monthly_id}/",
            {"is_active": False},
            format="json",
        )
        self.assertEqual(pause_res.status_code, status.HTTP_200_OK)
        self.assertFalse(RecurringTransaction.objects.get(pk=monthly_id).is_active)
        summary_after = self.client.get("/api/transactions/recurring/summary/?month=2026-12")
        self.assertEqual(summary_after.data["committed_expense"], "250.00")

    def test_reconcile_ofx_and_csv_classifies_and_commits_without_duplicates(self):
        from .models import Account

        checking = Account.objects.create(
            user=self.user,
            name="Conta Inter",
            type=Account.TYPE_CHECKING,
            institution="inter",
        )
        # 1) Já existente exatamente na data 2026-12-02 (-89.90)
        Transaction.objects.create(
            user=self.user,
            title="SUPERMERCADO CENTRAL",
            amount=Decimal("89.90"),
            category="alimentacao",
            type=Transaction.TYPE_EXPENSE,
            date="2026-12-02",
            description="NFC-e · SUPERMERCADO CENTRAL",
            account=checking,
        )
        # 2) Existente com diferença de 2 dias (-25.00 em 2026-12-01 vs 2026-12-03 no extrato -> suggested_match)
        tx_suggested = Transaction.objects.create(
            user=self.user,
            title="UBER VIAGEM",
            amount=Decimal("25.00"),
            category="transporte",
            type=Transaction.TYPE_EXPENSE,
            date="2026-12-01",
            description="UBER *TRIP",
        )

        ofx_content = """OFXHEADER:100
<OFX>
<BANKMSGSRSV1>
<STMTTRNRS>
<STMTRS>
<BANKACCTFROM>
<BANKID>077
<ACCTID>123456
</BANKACCTFROM>
<BANKTRANLIST>
<STMTTRN>
<TRNTYPE>DEBIT
<DTPOSTED>20261202120000[-3:BRT]
<TRNAMT>-89.90
<FITID>FITID-EXACT-1
<MEMO>SUPERMERCADO CENTRAL
</STMTTRN>
<STMTTRN>
<TRNTYPE>DEBIT
<DTPOSTED>20261203120000[-3:BRT]
<TRNAMT>-25.00
<FITID>FITID-SUGGEST-2
<MEMO>UBER VIAGEM CARTAO
</STMTTRN>
<STMTTRN>
<TRNTYPE>CREDIT
<DTPOSTED>20261204120000[-3:BRT]
<TRNAMT>500.00
<FITID>FITID-MISSING-3
<MEMO>PIX RECEBIDO CLIENTE VIP
</STMTTRN>
</BANKTRANLIST>
</STMTRS>
</STMTTRNRS>
</BANKMSGSRSV1>
</OFX>"""

        res_ofx = self.client.post(
            "/api/transactions/reconcile-statement/",
            {
                "file": SimpleUploadedFile(
                    "extrato_inter.ofx",
                    ofx_content.encode("utf-8"),
                    content_type="application/x-ofx",
                ),
                "account": checking.id,
            },
            format="multipart",
        )
        self.assertEqual(res_ofx.status_code, status.HTTP_200_OK)
        self.assertEqual(res_ofx.data["format"], "ofx")
        self.assertEqual(
            res_ofx.data["summary"],
            {"total": 3, "already_recorded": 1, "suggested_match": 1, "missing": 1},
        )
        statuses = {item["fitid"]: item["status"] for item in res_ofx.data["items"]}
        self.assertEqual(statuses["ofx:FITID-EXACT-1"], "already_recorded")
        self.assertEqual(statuses["ofx:FITID-SUGGEST-2"], "suggested_match")
        self.assertEqual(statuses["ofx:FITID-MISSING-3"], "missing")

        missing_item = next(i for i in res_ofx.data["items"] if i["status"] == "missing")
        commit_res = self.client.post(
            "/api/transactions/reconcile-statement/commit/",
            {
                "account": checking.id,
                "import_items": [missing_item],
                "confirm_links": [
                    {
                        "transaction_id": tx_suggested.id,
                        "fitid": "ofx:FITID-SUGGEST-2",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(commit_res.status_code, status.HTTP_200_OK)
        self.assertEqual(commit_res.data["created_count"], 1)
        self.assertEqual(commit_res.data["linked_count"], 1)

        tx_suggested.refresh_from_db()
        self.assertEqual(tx_suggested.statement_fitid, "ofx:FITID-SUGGEST-2")
        self.assertEqual(tx_suggested.account_id, checking.id)

        # Reenviar o mesmo OFX agora encontra todos já conciliados (ou 0 missing)
        res_ofx_2 = self.client.post(
            "/api/transactions/reconcile-statement/",
            {"content": ofx_content, "filename": "extrato_inter.ofx", "account": checking.id},
            format="json",
        )
        self.assertEqual(res_ofx_2.status_code, status.HTTP_200_OK)
        self.assertEqual(res_ofx_2.data["summary"]["missing"], 0)
        self.assertEqual(res_ofx_2.data["summary"]["already_recorded"], 3)

        # CSV brasileiro com separador `;`, data DD/MM/YYYY e valor "R$ -1.234,56"
        csv_content = "Data;Histórico;Valor;Identificador\n05/12/2026;ALUGUEL APTO;R$ -1.234,56;CSV-ALU-1\n06/12/2026;REEMBOLSO PIX;250,50;CSV-REE-2\n"
        res_csv = self.client.post(
            "/api/transactions/reconcile-statement/",
            {
                "file": SimpleUploadedFile(
                    "extrato.csv",
                    csv_content.encode("latin-1"),
                    content_type="text/csv",
                ),
                "account": checking.id,
            },
            format="multipart",
        )
        self.assertEqual(res_csv.status_code, status.HTTP_200_OK)
        self.assertEqual(res_csv.data["format"], "csv")
        self.assertEqual(res_csv.data["summary"]["missing"], 2)
        self.assertEqual(res_csv.data["items"][0]["amount"], "1234.56")
        self.assertEqual(res_csv.data["items"][0]["type"], "expense")
        self.assertEqual(res_csv.data["items"][1]["amount"], "250.50")
        self.assertEqual(res_csv.data["items"][1]["type"], "income")

    @patch("transactions.views._extract_receipt_payload_from_prepared")
    def test_authenticated_batch_import_of_65_receipts_succeeds_without_throttling(
        self, mock_extract
    ):
        """Garante que lote de 65 comprovantes autenticados não estoura o antigo limite 60/hour."""
        cache.clear()
        mock_extract.side_effect = [
            {
                "type": "expense",
                "valor_total": Decimal("10.00") + Decimal(idx),
                "tributo_federal": Decimal("0.00"),
                "tributo_estadual": Decimal("0.00"),
                "tributo_municipal": Decimal("0.00"),
                "tributo_total": Decimal("0.00"),
                "emitente_nome": f"LOJA LOTE {idx}",
                "emitente_cnpj": "",
                "data_emissao": None,
                "date": "2026-12-02",
                "chave_acesso": None,
                "pix_e2e_id": None,
                "forma_pagamento": "Pix",
                "itens": [],
                "nfce_url": "",
                "category": "outros",
                "source": "ai_text",
                "confidence": "high",
            }
            for idx in range(65)
        ]

        for idx in range(65):
            res = self.client.post(
                self.import_receipt_url,
                {
                    "text": f"CUPOM LOTE NUMERO {idx}",
                    "auto_save": "true",
                    "receipt_hash": f"batchhash{idx:056d}"[:64],
                },
                format="json",
            )
            self.assertEqual(
                res.status_code,
                status.HTTP_201_CREATED,
                msg=f"Item {idx} falhou com {res.status_code}: {getattr(res, 'data', '')}",
            )

        self.assertEqual(Transaction.objects.filter(user=self.user).count(), 65)





