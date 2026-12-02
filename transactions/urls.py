from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    AccountViewSet,
    CategoryRuleViewSet,
    ImportReceiptAPIView,
    NfceExtractAPIView,
    NfceImportAPIView,
    ParseVoiceTransactionAPIView,
    ReconcileStatementAPIView,
    ReconcileStatementCommitAPIView,
    RecurringTransactionViewSet,
    TransactionViewSet,
)

router = DefaultRouter()
router.register(
    "accounts",
    AccountViewSet,
    basename="account",
)
router.register(
    "category-rules",
    CategoryRuleViewSet,
    basename="category-rule",
)
router.register(
    "recurring",
    RecurringTransactionViewSet,
    basename="recurring-transaction",
)
router.register(
    "transactions",
    TransactionViewSet,
    basename="transaction",
)

urlpatterns = [
    path("import-receipt/", ImportReceiptAPIView.as_view(), name="import-receipt"),
    path("parse-voice/", ParseVoiceTransactionAPIView.as_view(), name="parse-voice"),
    path(
        "reconcile-statement/",
        ReconcileStatementAPIView.as_view(),
        name="reconcile-statement",
    ),
    path(
        "reconcile-statement/commit/",
        ReconcileStatementCommitAPIView.as_view(),
        name="reconcile-statement-commit",
    ),
    path("nfce/extract/", NfceExtractAPIView.as_view(), name="nfce-extract"),
    path("nfce/import/", NfceImportAPIView.as_view(), name="nfce-import"),
    path("", include(router.urls)),
]
