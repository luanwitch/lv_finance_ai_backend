import logging

import httpx
from django.conf import settings
from django.core.mail import send_mail

logger = logging.getLogger(__name__)

EMAIL_API_URL = "https://api.resend.com/emails"
EMAIL_API_TIMEOUT_SECONDS = 30

# Remetente usado APENAS durante o modo de TESTE do Resend (conta sem dominio
# verificado). O Resend so permite 'from' igual ao endereco da conta em modo
# de teste. Remover junto com o mecanismo de teste, quando um dominio real
# for verificado.
RESEND_TEST_SENDER = "onboarding@resend.dev"


class EmailSendError(Exception):
    """Falha ao transmitir o e-mail pelo provedor de API HTTP."""


def _resend_test_recipients(recipient_list):
    """Aplica o redirecionamento TEMPORARIO de destinatario do modo de teste.

    Modo normal (RESEND_TEST_MODE=False, default): retorna o destinatario
    real do usuario sem nenhuma mudanca (to=user.email).

    Modo de teste (RESEND_TEST_MODE=True): redireciona o destinatario para
    RESEND_TEST_EMAIL (endereco autorizado pelo Resend) apenas para permitir
    testar o fluxo enquanto a conta nao possui dominio verificado. O token e o
    link continuam pertencendo ao usuario real que iniciou o cadastro.

    Se o modo estiver ativo mas RESEND_TEST_EMAIL estiver vazio, falha com um
    erro de configuracao claro (nunca silencioso).
    """
    recipients = (
        list(recipient_list)
        if not isinstance(recipient_list, str)
        else [recipient_list]
    )

    if not settings.RESEND_TEST_MODE:
        return recipients

    test_email = (settings.RESEND_TEST_EMAIL or "").strip()
    if not test_email:
        raise EmailSendError(
            "RESEND_TEST_MODE esta ativo, mas RESEND_TEST_EMAIL esta vazio. "
            "Preencha RESEND_TEST_EMAIL ou desative o modo de teste."
        )

    logger.warning(
        "Modo de teste do Resend ativo: destinatario redirecionado para o "
        "e-mail autorizado pelo provedor (mecanismo temporario)."
    )
    return [test_email]


def send_email(subject, message, html_message, recipient_list, from_email=None):
    api_key = (getattr(settings, "RESEND_API_KEY", "") or "").strip()

    if not api_key:
        # Ambiente local/testes: usa o backend Django configurado
        # (console, SMTP ou locmem durante a suite de testes).
        send_mail(
            subject,
            message,
            from_email or settings.DEFAULT_FROM_EMAIL,
            recipient_list,
            html_message=html_message,
            fail_silently=False,
        )
        return

    _send_via_http(
        api_key=api_key,
        subject=subject,
        text=message,
        html=html_message,
        to=recipient_list,
        from_email=from_email or settings.DEFAULT_FROM_EMAIL,
    )


def _send_via_http(api_key, subject, text, html, to, from_email):
    recipients = _resend_test_recipients(to)
    if settings.RESEND_TEST_MODE:
        # Em modo de teste o Resend so aceita o remetente da propria conta.
        from_email = RESEND_TEST_SENDER

    payload = {
        "from": from_email,
        "to": recipients,
        "subject": subject,
        "text": text,
        "html": html,
    }

    try:
        response = httpx.post(
            EMAIL_API_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=EMAIL_API_TIMEOUT_SECONDS,
        )
    except (httpx.HTTPError, OSError) as exc:
        logger.exception("Falha na chamada HTTP ao provedor de e-mail")
        raise EmailSendError("Provedor de e-mail indisponivel") from exc

    if response.status_code >= 400:
        logger.warning(
            "Provedor de e-mail rejeitou o envio (status %s)",
            response.status_code,
        )
        raise EmailSendError("Provedor de e-mail rejeitou o envio")