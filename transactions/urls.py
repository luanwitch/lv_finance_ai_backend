from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    AccountViewSet,
    ImportReceiptAPIView,
    NfceExtractAPIView,
    NfceImportAPIView,
    ParseVoiceTransactionAPIView,
    TransactionViewSet,
)

router = DefaultRouter()
router.register(
    "accounts",
    AccountViewSet,
    basename="account",
)
router.register(
    "transactions",
    TransactionViewSet,
    basename="transaction",
)

urlpatterns = [
    path("import-receipt/", ImportReceiptAPIView.as_view(), name="import-receipt"),
    path("parse-voice/", ParseVoiceTransactionAPIView.as_view(), name="parse-voice"),
    path("nfce/extract/", NfceExtractAPIView.as_view(), name="nfce-extract"),
    path("nfce/import/", NfceImportAPIView.as_view(), name="nfce-import"),
    path("", include(router.urls)),
]
