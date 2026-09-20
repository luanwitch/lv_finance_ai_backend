from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from categories.models import Category
from transactions.models import Transaction

User = get_user_model()


class TransactionTests(TestCase):

    def setUp(self):
        self.client = APIClient()
        self.url = "/api/transactions/transactions/"
        self.user = User.objects.create_user(
            email="test@example.com",
            password="strongpassword123",
        )
        self.client.force_authenticate(user=self.user)

        self.category = Category.objects.create(
            user=self.user,
            name="Alimentação",
            icon="🍽️",
            type="expense",
        )

    def _create_transaction(self, **overrides):
        data = {
            "title": "Almoço",
            "amount": "45.90",
            "category": "alimentacao",
            "category_fk": self.category.id,
            "type": "expense",
            "date": str(timezone.now().date()),
            "description": "Almoço no restaurante",
        }
        data.update(overrides)
        return self.client.post(self.url, data, format="json")

    def test_create_transaction(self):
        response = self._create_transaction()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Transaction.objects.count(), 1)
        self.assertEqual(Transaction.objects.first().title, "Almoço")

    def test_list_transactions(self):
        self._create_transaction()
        self._create_transaction(title="Jantar", amount="60.00")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

    def test_list_only_own_transactions(self):
        other_user = User.objects.create_user(
            email="other@example.com", password="password123"
        )
        Transaction.objects.create(
            user=other_user,
            title="Other",
            amount=Decimal("10.00"),
            category="outros",
            type="expense",
            date=timezone.now().date(),
        )
        self._create_transaction()
        response = self.client.get(self.url)
        self.assertEqual(len(response.data), 1)

    def test_delete_transaction(self):
        self._create_transaction()
        tx_id = Transaction.objects.first().id
        response = self.client.delete(f"{self.url}{tx_id}/")
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(Transaction.objects.count(), 0)

    def test_create_transaction_invalid_amount(self):
        response = self._create_transaction(amount="-10")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_summary(self):
        Transaction.objects.create(
            user=self.user,
            title="Salary",
            amount=Decimal("5000.00"),
            category="salario",
            type="income",
            date=timezone.now().date(),
        )
        self._create_transaction()
        response = self.client.get(f"{self.url}summary/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("balance", response.data)
        self.assertIn("income", response.data)
        self.assertIn("expense", response.data)

    def test_unauthenticated(self):
        self.client.force_authenticate(user=None)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class TransactionIsolationTests(TestCase):

    def setUp(self):
        self.client = APIClient()
        self.url = "/api/transactions/transactions/"
        self.user_a = User.objects.create_user(
            email="user_a@example.com", password="password123"
        )
        self.user_b = User.objects.create_user(
            email="user_b@example.com", password="password123"
        )
        self.tx_a = Transaction.objects.create(
            user=self.user_a,
            title="Transaction A",
            amount=Decimal("100.00"),
            category="salary",
            type="income",
            date=timezone.now().date(),
        )
        self.tx_b = Transaction.objects.create(
            user=self.user_b,
            title="Transaction B",
            amount=Decimal("200.00"),
            category="expense",
            type="expense",
            date=timezone.now().date(),
        )

    def test_user_a_cannot_see_user_b_transactions(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.get(self.url)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["id"], self.tx_a.id)

    def test_user_b_cannot_see_user_a_transactions(self):
        self.client.force_authenticate(user=self.user_b)
        response = self.client.get(self.url)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["id"], self.tx_b.id)

    def test_user_a_cannot_get_user_b_transaction_by_id(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.get(f"{self.url}{self.tx_b.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_user_b_cannot_get_user_a_transaction_by_id(self):
        self.client.force_authenticate(user=self.user_b)
        response = self.client.get(f"{self.url}{self.tx_a.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_user_a_cannot_delete_user_b_transaction(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.delete(f"{self.url}{self.tx_b.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertTrue(Transaction.objects.filter(id=self.tx_b.id).exists())

    def test_user_b_cannot_delete_user_a_transaction(self):
        self.client.force_authenticate(user=self.user_b)
        response = self.client.delete(f"{self.url}{self.tx_a.id}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertTrue(Transaction.objects.filter(id=self.tx_a.id).exists())

    def test_user_a_cannot_update_user_b_transaction(self):
        self.client.force_authenticate(user=self.user_a)
        response = self.client.patch(
            f"{self.url}{self.tx_b.id}/",
            {"title": "Hacked"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.tx_b.refresh_from_db()
        self.assertEqual(self.tx_b.title, "Transaction B")

    def test_user_b_cannot_update_user_a_transaction(self):
        self.client.force_authenticate(user=self.user_b)
        response = self.client.patch(
            f"{self.url}{self.tx_a.id}/",
            {"title": "Hacked"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.tx_a.refresh_from_db()
        self.assertEqual(self.tx_a.title, "Transaction A")

    def test_create_transaction_associates_to_authenticated_user(self):
        self.client.force_authenticate(user=self.user_a)
        data = {
            "title": "New Transaction",
            "amount": "50.00",
            "type": "expense",
            "date": str(timezone.now().date()),
        }
        response = self.client.post(self.url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        tx = Transaction.objects.get(id=response.data["id"])
        self.assertEqual(tx.user, self.user_a)
        self.assertNotEqual(tx.user, self.user_b)


class TransactionCategoryFKTests(TestCase):

    def setUp(self):
        self.client = APIClient()
        self.url = "/api/transactions/transactions/"
        self.user = User.objects.create_user(
            email="test@example.com", password="strongpassword123"
        )
        self.client.force_authenticate(user=self.user)

        self.category = Category.objects.create(
            user=self.user,
            name="Transporte",
            icon="🚗",
            type="expense",
        )

    def test_create_with_category_fk(self):
        data = {
            "title": "Uber",
            "amount": "25.00",
            "category_fk": self.category.id,
            "type": "expense",
            "date": str(timezone.now().date()),
        }
        response = self.client.post(self.url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["category_fk"], self.category.id)
        self.assertIn("category_detail", response.data)
        self.assertEqual(
            response.data["category_detail"]["name"], "Transporte"
        )

    def test_category_detail_in_list(self):
        Transaction.objects.create(
            user=self.user,
            title="Test",
            amount=Decimal("10.00"),
            category="teste",
            type="expense",
            date=timezone.now().date(),
            category_fk=self.category,
        )
        response = self.client.get(self.url)
        tx = response.data[0]
        self.assertIn("category_detail", tx)
        self.assertEqual(tx["category_detail"]["name"], "Transporte")

    def test_unknown_category_returns_400(self):
        data = {
            "title": "Item",
            "amount": "10.00",
            "category": "categoria-inexistente",
            "type": "expense",
            "date": str(timezone.now().date()),
        }
        response = self.client.post(self.url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("category", response.data)

    def test_category_slug_resolves_category_fk(self):
        data = {
            "title": "Mercado",
            "amount": "80.00",
            "category": "alimentacao",
            "type": "expense",
            "date": str(timezone.now().date()),
        }
        response = self.client.post(self.url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        tx = Transaction.objects.get(id=response.data["id"])
        self.assertIsNotNone(tx.category_fk)
        self.assertEqual(tx.category_fk.name, "Alimentação")

    def test_category_fk_of_another_user_is_rejected(self):
        other = User.objects.create_user(
            email="othercat@example.com",
            password="strongpassword123",
        )
        other_category = Category.objects.create(
            user=other,
            name="Outra",
            icon="x",
            type="expense",
        )

        data = {
            "title": "Item",
            "amount": "10.00",
            "category_fk": other_category.id,
            "type": "expense",
            "date": str(timezone.now().date()),
        }
        response = self.client.post(self.url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class ReconciliationAuditTests(TestCase):
    """Testes unitários reproduzindo o cenário de auditoria e conciliação financeira do Lv Finance IA."""

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="auditor@lvfinance.ia",
            password="auditpassword123",
        )
        self.client.force_authenticate(user=self.user)

    def test_reconciliation_audit_scenario_service(self):
        from transactions.services import calculate_reconciled_balance

        # 1. Base inicial considerada
        initial_balance = Decimal("1160.00")

        # 2. 18 saídas confirmadas e liquidadas (soma exata = R$ 1.044,19)
        debited_expenses = [
            Decimal("220.00"), Decimal("5.21"), Decimal("28.32"), Decimal("5.20"),
            Decimal("350.00"), Decimal("30.00"), Decimal("6.00"), Decimal("21.12"),
            Decimal("20.00"), Decimal("30.00"), Decimal("15.00"), Decimal("9.95"),
            Decimal("15.00"), Decimal("9.95"), Decimal("50.00"), Decimal("137.79"),
            Decimal("73.16"), Decimal("17.49"),
        ]
        self.assertEqual(sum(debited_expenses), Decimal("1044.19"))

        transactions = [
            {"type": "expense", "amount": amt, "is_settled": True}
            for amt in debited_expenses
        ]

        # 3. Lançamento de ajuste de conciliação (+R$ 141,26)
        adjustment_credit = Decimal("141.26")
        transactions.append({
            "type": "adjustment_credit",
            "amount": adjustment_credit,
            "is_settled": True,
        })

        # 4. Limite bancário (cheque especial) configurado: R$ 83,00 (NÃO é patrimônio)
        overdraft_limit = Decimal("83.00")

        # 5. Execução do motor de conciliação
        result = calculate_reconciled_balance(
            initial_balance=initial_balance,
            transactions=transactions,
            overdraft_limit=overdraft_limit,
            expected_real_balance=Decimal("257.07"),
        )

        # 6. Asserções obrigatórias
        balance = result.balance
        total_liquidity_with_limit = result.total_liquidity_with_limit

        self.assertEqual(balance, Decimal("257.07"))
        self.assertEqual(total_liquidity_with_limit, Decimal("340.07"))
        self.assertEqual(result.available_credit, Decimal("83.00"))
        self.assertEqual(result.discrepancy, Decimal("0.00"))

        # Asserts literais solicitados
        assert balance == Decimal("257.07")
        assert total_liquidity_with_limit == Decimal("340.07")

    def test_reconciliation_audit_scenario_integration_api(self):
        # Criação da base inicial como receita
        Transaction.objects.create(
            user=self.user,
            title="Base Inicial de Abertura",
            amount=Decimal("1160.00"),
            type=Transaction.TYPE_INCOME,
            date=timezone.now().date(),
        )

        # Criação das 18 despesas liquidadas
        debited_expenses = [
            Decimal("220.00"), Decimal("5.21"), Decimal("28.32"), Decimal("5.20"),
            Decimal("350.00"), Decimal("30.00"), Decimal("6.00"), Decimal("21.12"),
            Decimal("20.00"), Decimal("30.00"), Decimal("15.00"), Decimal("9.95"),
            Decimal("15.00"), Decimal("9.95"), Decimal("50.00"), Decimal("137.79"),
            Decimal("73.16"), Decimal("17.49"),
        ]
        for i, val in enumerate(debited_expenses):
            Transaction.objects.create(
                user=self.user,
                title=f"Despesa liquidada #{i+1}",
                amount=val,
                type=Transaction.TYPE_EXPENSE,
                date=timezone.now().date(),
            )

        # Criação do lançamento de ajuste de conciliação
        Transaction.objects.create(
            user=self.user,
            title="Ajuste de Conciliação Bancária",
            amount=Decimal("141.26"),
            type=Transaction.TYPE_ADJUSTMENT_CREDIT,
            date=timezone.now().date(),
        )

        # Consulta ao endpoint de resumo com limite de cheque especial R$ 83,00
        url = "/api/transactions/transactions/summary/?overdraft_limit=83.00"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.data
        self.assertEqual(Decimal(str(data["balance"])), Decimal("257.07"))
        self.assertEqual(Decimal(str(data["book_balance"])), Decimal("257.07"))
        self.assertEqual(Decimal(str(data["total_liquidity_with_limit"])), Decimal("340.07"))
        self.assertEqual(Decimal(str(data["available_credit"])), Decimal("83.00"))

    def test_reconciliation_audit_scenario_with_debit_adjustment_id_70(self):
        """Cenário auditado: Meta R$ 263,27, Receitas R$ 1.543,46, Despesas R$ 1.102,46 e Ajuste Débito R$ 177,73."""
        from transactions.services import calculate_reconciled_balance

        # 1. Base acumulada
        total_income = Decimal("1543.46")
        pure_expenses = Decimal("1102.46")
        adjustment_debit = Decimal("177.73")
        overdraft_limit = Decimal("83.00")

        transactions = [
            {"type": "income", "amount": total_income, "is_settled": True},
            {"type": "expense", "amount": pure_expenses, "is_settled": True},
            {"type": "adjustment_debit", "amount": adjustment_debit, "is_settled": True},
        ]

        result = calculate_reconciled_balance(
            initial_balance=Decimal("0.00"),
            transactions=transactions,
            overdraft_limit=overdraft_limit,
            expected_real_balance=Decimal("263.27"),
        )

        # Asserções de governança contábil
        self.assertEqual(result.balance, Decimal("263.27"))
        self.assertEqual(result.total_liquidity_with_limit, Decimal("346.27"))
        self.assertEqual(result.available_credit, Decimal("83.00"))
        self.assertEqual(result.discrepancy, Decimal("0.00"))

        assert result.balance == Decimal("263.27")
        assert result.total_liquidity_with_limit == Decimal("346.27")
