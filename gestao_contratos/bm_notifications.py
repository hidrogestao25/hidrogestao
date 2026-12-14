"""Avisos das reprovações reais, enviados somente após confirmar a transação."""
from django.conf import settings
from django.db import transaction
from django.urls import reverse

from . import models as m, bm_cycles as cycles


def notify_director_rejection(bm, user, reason, cycle=None):
    state = cycles.financial_state(cycles.raw_connection(), bm.pk)
    responsible = cycles.responsible(cycles.raw_connection(), state)
    recipients = list(m.User.objects.filter(is_active=True, grupo__in=['financeiro', 'suprimento'])
                      .exclude(email__isnull=True).exclude(email='').values_list('email', flat=True))
    if responsible and responsible['grupo'] in cycles.RESPONSIBLE_ROLES:
        recipients += list(m.User.objects.filter(pk=responsible['id'], is_active=True)
                           .exclude(email__isnull=True).exclude(email='').values_list('email', flat=True))
    unique = {}
    for address in recipients:
        address = address.strip()
        if address:
            unique.setdefault(address.lower(), address)
    if not unique:
        return
    contract = bm.contrato_financeiro
    origin = f'OS #{bm.os_id}' if bm.os_id else f'Evento #{bm.evento_id}'
    project = bm.os.cod_projeto if bm.os_id else contract.cod_projeto
    from .middleware import get_current_request
    request = get_current_request()
    path = reverse('detalhe_bm_financeiro', args=[bm.pk])
    url = request.build_absolute_uri(path) if request else 'https://hidrogestao.pythonanywhere.com' + path
    subject = f'Pagamento de BM reprovado pela Diretoria — BM {bm.numero_bm} — Contrato {contract.num_contrato}'
    body = (
        f'O pagamento do BM foi reprovado pela Diretoria.\n\n'
        f'BM: {bm.numero_bm} (participação #{bm.pk})\nFornecedor: {contract.empresa_terceira.nome}\n'
        f'Contrato: {contract.num_contrato}\nProjeto: {project or "Não informado"}\n{origin}\n'
        f'Valor medido: R$ {bm.valor_pago:.2f}\n'
        + (f'Ciclo financeiro: {cycle.numero}\n' if cycle else '')
        + f'Decisão de: {user.get_full_name() or user.username}\nJustificativa: {reason}\n\n'
        f'Consulte os detalhes e avalie os ajustes ou a reprogramação do saldo pendente.\n{url}'
    )
    addresses = list(unique.values())

    def send():
        from .views import send_mail
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, addresses, fail_silently=False)

    transaction.on_commit(send, robust=True)
