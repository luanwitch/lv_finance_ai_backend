from decimal import Decimal
from django.db.models import Sum
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from gamification.services import (
    EVENT_TRANSACTION_CREATED,
    handle_event,
)

from .models import Transaction
from .serializers import TransactionSerializer


class TransactionViewSet(viewsets.ModelViewSet):

    serializer_class = TransactionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return Transaction.objects.filter(
            user=self.request.user
        )

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

        handle_event(
            EVENT_TRANSACTION_CREATED,
            self.request.user,
            serializer.instance,
        )

    @action(
        detail=False,
        methods=["get"],
        url_path="summary"
    )
    def summary(self, request):

        transactions = self.get_queryset()

        total_income = (
            transactions
            .filter(type__in=[Transaction.TYPE_INCOME, Transaction.TYPE_ADJUSTMENT_CREDIT])
            .aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )

        total_expense = (
            transactions
            .filter(type__in=[Transaction.TYPE_EXPENSE, Transaction.TYPE_ADJUSTMENT_DEBIT])
            .aggregate(total=Sum("amount"))["total"]
            or Decimal("0.00")
        )

        balance = total_income - total_expense

        # Cheque especial isolado 100% como metadado informativo
        overdraft_param = request.query_params.get("overdraft_limit", "0.00")
        try:
            overdraft_limit = Decimal(str(overdraft_param)).quantize(Decimal("0.01"))
        except Exception:
            overdraft_limit = Decimal("0.00")

        total_liquidity_with_limit = balance + overdraft_limit

        return Response({
            "balance": balance,
            "book_balance": balance,
            "income": total_income,
            "expense": total_expense,
            "available_credit": overdraft_limit,
            "total_liquidity_with_limit": total_liquidity_with_limit,
            "transactions": transactions.count(),
        })
