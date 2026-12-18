from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib import messages
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.core.exceptions import ValidationError
from django.views.decorators.http import require_POST
from django.views.decorators.http import require_safe
from . import financial_queries as fq
from . import financial_reconciliation as fr
from .permissions import (object_access, can_view_object, can_access_document, accessible_document_bms,
                          INTERNAL_ROLES, can_change_nf, financeiro_read_only,
                          bm_has_valid_operational_approval, PAID_NF_READ_ONLY_MESSAGE,
                          can_read_os, can_write_os_scope, is_internal)
from .workflows import (locked_action, locked_nf_creation, save_created_nf, sync_paid_total,
                        lock_payment_origin, claim_once, claim_nf_submission, audit_nf_deletion)
from .forms import parse_decimal_from_form_value, DadosBancariosFornecedorForm, FiltroFinanceiroForm
from .forms import RenegociacaoValorForm, RenegociacaoPrazoForm, RevisaoProspeccaoForm
from . import prospeccao_services as prospect_services
from . import bm_approvals, bm_cycles
from django.forms.models import model_to_dict
from django.forms import inlineformset_factory
from .forms import PropostaFornecedorForm
from . import payment_queries as pq
from .solicitacao_services import preparar_controles, proteger_fluxo_solicitacao, eventos_operacionais, pode_consultar
import logging
from smtplib import SMTPException
from django.core.mail import EmailMultiAlternatives, send_mail as django_send_mail
from django.core.paginator import Paginator
from django.db.models import Sum, Q, F, DecimalField, Avg, Prefetch, Count, Max, Min, DateField, OuterRef, Subquery
from django.db.models import prefetch_related_objects
from decimal import Decimal
from django.db.models.functions import Coalesce, Greatest
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.html import escape, strip_tags
from django.views.generic.edit import CreateView
from .models import Contrato, Cliente, EmpresaTerceira, ContratoTerceiros, SolicitacaoProspeccao, Indicadores, PropostaFornecedor, DocumentoContratoTerceiro, DocumentoBM, Evento, CalendarioPagamento, BM, NF, AvaliacaoFornecedor, NFCliente, SolicitacaoOrdemServico, OS, SolicitacaoContrato, AditivoContratoTerceiro, RegistroAuditoria, ConfiguracaoSLA, Feriado
from .models import CentroDeTrabalho
from .forms import ContratoForm, ClienteForm, FornecedorForm, ContratoFornecedorForm, SolicitacaoProspeccaoForm, DocumentoContratoTerceiroForm, DocumentoBMForm, EventoPrevisaoForm, EventoEntregaForm, FiltroPrevisaoForm, BMForm, NFForm, NFClienteForm, SolicitacaoOrdemServicoForm, SolicitacaoOrdemServicoSemContratoForm, UploadContratoOSForm, RegistroEntregaOSForm, OrdemServicoForm, SolicitacaoContratoForm, ContratoModalForm, SolicitacaoGuardaChuvaForm, SolicitacaoAditivoContratoTerceiroForm, DocumentoAditivoContratoTerceiroForm, DocumentoAditivoAssinadoContratoTerceiroForm

import plotly.graph_objs as go
import plotly.express as px
import pandas as pd
from plotly.offline import plot, get_plotlyjs_version
import plotly.colors as pc

import os
import secrets
import json
from datetime import date
import hashlib
import zipfile
import re
import openpyxl
from django.http import HttpResponse, JsonResponse, Http404
from openpyxl import Workbook
from openpyxl.utils import get_column_letter
from openpyxl.chart import BarChart, Reference, LineChart
from openpyxl.styles import Font
from io import BytesIO
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from contextvars import ContextVar
from functools import wraps

User = get_user_model()


def approval_return_url(request, fallback):
    candidates = [request.POST.get("next"), request.GET.get("next")]
    if request.method == "GET":
        candidates.append(request.META.get("HTTP_REFERER"))
    for candidate in candidates:
        if candidate and url_has_allowed_host_and_scheme(
            candidate, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            return candidate
    return fallback


FROM_EMAIL = settings.DEFAULT_FROM_EMAIL
CONTRACT_TEMPLATE_DOCM_PATH = Path(settings.MEDIA_ROOT) / "modelos_word" / "Modelo Contrato.docm"
ADDENDUM_TEMPLATE_DOCM_PATH = Path(settings.MEDIA_ROOT) / "modelos_word" / "Modelo Aditivo.docm"
OS_TEMPLATE_DOCM_PATH = Path(settings.MEDIA_ROOT) / "modelos_word" / "Modelo Ordem de Serviço.docm"
SIGNED_FILES_PENDING_STATUS = "Aguardando Arquivos Assinados"
PROSPECCAO_STATUS_ORDER = [
    "Solicitação de prospecção",
    "Aprovada pelo suprimento",
    "Triagem realizada",
    "Fornecedor selecionado",
    "Fornecedor aprovado",
    "Planejamento do Contrato",
    "Aprovação Final",
    SIGNED_FILES_PENDING_STATUS,
    "Onboarding",
]
CONTRATACAO_STATUS_ORDER = [
    "Solicitação de contratação",
    "Fornecedor aprovado",
    "Planejamento do Contrato",
    "Aprovação Final",
    SIGNED_FILES_PENDING_STATUS,
    "Onboarding",
]
OS_REQUEST_STATUS_ORDER = [
    "solicitacao_os",
    "pendente_gerente",
    "pendente_diretoria",
    "pendente_suprimento",
    "pendente_minuta_gerente",
]
OS_REQUEST_STATUS_LABELS = {
    "solicitacao_os": "Solicitação de OS",
    "pendente_gerente": "Aprovação da Gerência",
    "pendente_diretoria": "Aprovação da Diretoria",
    "pendente_suprimento": "Minuta da OS",
    "pendente_minuta_gerente": "Avaliação da Minuta",
}
DISABLE_DIRETORIA_EMAIL_NOTIFICATIONS = True
DUPLICATE_SUBMISSION_MESSAGE = "Esta solicitacao ja foi enviada. Evitei criar uma duplicidade."


def _submission_token_key(name):
    return f"submission_token:{name}"


def _get_submission_token(request, name):
    key = _submission_token_key(name)
    token = request.session.get(key)
    if not token:
        token = secrets.token_urlsafe(24)
        request.session[key] = token
    return token


def _consume_submission_token(request, name):
    key = _submission_token_key(name)
    token = request.session.get(key)
    submitted_token = request.POST.get("submission_token")
    if not token and not submitted_token:
        # Compatibilidade com POSTs antigos sem token, com janela curta e
        # chave por sessão/conteúdo para bloquear retries simultâneos.
        if not request.session.session_key:
            request.session.create()
        payload = json.dumps(sorted((key, values) for key, values in request.POST.lists()), ensure_ascii=True)
        files = json.dumps(sorted((key, upload.name, upload.size) for key, upload in request.FILES.items()), ensure_ascii=True)
        return claim_once(f"legacy:{request.session.session_key}:{name}:{payload}:{files}", 10)
    if not token or not submitted_token or submitted_token != token:
        return False
    if not claim_once(f"token:{name}:{token}", 24 * 60 * 60):
        return False
    request.session.pop(key, None)
    request.session.modified = True
    return True


def _consume_recent_action(request, name, cooldown_seconds=10):
    if not request.session.session_key:
        request.session.create()
    key = f"recent_action:{request.session.session_key}:{name}"
    return claim_once(key, cooldown_seconds)


def _filter_directoria_email_recipients(recipient_list):
    if not DISABLE_DIRETORIA_EMAIL_NOTIFICATIONS or not recipient_list:
        return recipient_list

    diretoria_emails = {
        email.strip().lower()
        for email in User.objects.filter(grupo="diretoria")
        .exclude(email__isnull=True)
        .exclude(email__exact="")
        .values_list("email", flat=True)
    }
    non_diretoria_emails = {
        email.strip().lower()
        for email in User.objects.exclude(grupo="diretoria")
        .exclude(email__isnull=True)
        .exclude(email__exact="")
        .values_list("email", flat=True)
    }
    diretoria_only_emails = diretoria_emails - non_diretoria_emails

    return [
        email
        for email in recipient_list
        if email and email.strip().lower() not in diretoria_only_emails
    ]


def normalize_email_text(value):
    if not isinstance(value, str) or not any(marker in value for marker in ("Ã", "Â")):
        return value
    try:
        return value.encode("latin1").decode("utf-8")
    except UnicodeError:
        return value


def send_mail(subject, message, from_email, recipient_list, *args, **kwargs):
    recipient_list = _filter_directoria_email_recipients(recipient_list)
    if not recipient_list:
        return 0
    subject = normalize_email_text(subject)
    message = normalize_email_text(message)
    if kwargs.get("html_message"):
        kwargs["html_message"] = normalize_email_text(kwargs["html_message"])
    try:
        return django_send_mail(subject, message, from_email, recipient_list, *args, **kwargs)
    except (SMTPException, OSError):
        logging.getLogger(__name__).warning("Falha no envio de notificação SMTP.")
        from .middleware import get_current_request
        current_request = get_current_request()
        if current_request is not None:
            messages.warning(current_request, "Registro salvo, mas a notificação por e-mail não foi enviada.")
        return 0

SLA_STAGE_DEFINITIONS = {
    "prospeccao": [
        {"slug": "solicitacao", "label": "Solicitação de prospecção", "statuses": ["Solicitação de prospecção", "Em análise"]},
        {"slug": "aprovacao_suprimento", "label": "Aprovação do suprimento", "statuses": ["Aprovada pelo suprimento"]},
        {"slug": "triagem", "label": "Triagem", "statuses": ["Triagem realizada"]},
        {"slug": "aprovacao_fornecedor", "label": "Aprovação do fornecedor", "statuses": ["Fornecedor selecionado"]},
        {"slug": "planejamento_contrato", "label": "Planejamento do contrato", "statuses": ["Fornecedor aprovado", "Planejamento do Contrato"]},
        {"slug": "aprovacao_final", "label": "Aprovação final", "statuses": ["Aprovação Final"]},
        {"slug": "documento_assinado", "label": "Contrato assinado", "statuses": [SIGNED_FILES_PENDING_STATUS]},
    ],
    "contratacao": [
        {"slug": "solicitacao", "label": "Solicitação de contratação", "statuses": ["Solicitação de contratação", "Em análise"]},
        {"slug": "planejamento_contrato", "label": "Planejamento do contrato", "statuses": ["Fornecedor aprovado", "Planejamento do Contrato"]},
        {"slug": "aprovacao_final", "label": "Aprovação final", "statuses": ["Aprovação Final"]},
        {"slug": "documento_assinado", "label": "Contrato assinado", "statuses": [SIGNED_FILES_PENDING_STATUS]},
    ],
    "os": [
        {"slug": "aprovacao_gerencia", "label": "Aprovação da gerência", "statuses": ["solicitacao_os", "pendente_gerente"]},
        {"slug": "aprovacao_diretoria", "label": "Aprovação da diretoria", "statuses": ["pendente_diretoria"]},
        {"slug": "minuta_os", "label": "Minuta da OS", "statuses": ["pendente_suprimento"]},
        {"slug": "aprovacao_minuta", "label": "Aprovação da minuta", "statuses": ["pendente_minuta_gerente"]},
    ],
    "bm": [
        {"slug": "aprovacao_operacional", "label": "Aprovação operacional do BM", "statuses": ["Pendente de liderança/gerência"]},
        {"slug": "aprovacao_pagamento", "label": "Aprovação de pagamento do BM", "statuses": ["Pendente de diretoria"]},
    ],
    "aditivo": [
        {"slug": "aprovacao_solicitacao", "label": "Aprovação da solicitação", "statuses": ["Aguardando Aprovacao da Solicitacao"]},
        {"slug": "minuta_aditivo", "label": "Minuta do aditivo", "statuses": ["Aguardando Minuta do Aditivo"]},
        {"slug": "aprovacao_minuta", "label": "Aprovação da minuta", "statuses": ["Aguardando Aprovacao da Minuta"]},
        {"slug": "documento_assinado", "label": "Documento assinado", "statuses": ["Aguardando Documento Assinado"]},
    ],
}

SLA_DEFAULT_CONFIG = {
    "prospeccao": [
        ("solicitacao", "Solicitação de prospecção", 2),
        ("aprovacao_suprimento", "Aprovação do suprimento", 2),
        ("triagem", "Triagem", 3),
        ("aprovacao_fornecedor", "Aprovação do fornecedor", 3),
        ("planejamento_contrato", "Planejamento do contrato", 2),
        ("aprovacao_final", "Aprovação final", 2),
        ("documento_assinado", "Contrato assinado", 5),
    ],
    "contratacao": [
        ("solicitacao", "Solicitação de contratação", 3),
        ("planejamento_contrato", "Planejamento do contrato", 2),
        ("aprovacao_final", "Aprovação final", 2),
        ("documento_assinado", "Contrato assinado", 5),
    ],
    "os": [
        ("aprovacao_gerencia", "Aprovação da gerência", 2),
        ("aprovacao_diretoria", "Aprovação da diretoria", 2),
        ("minuta_os", "Minuta da OS", 2),
        ("aprovacao_minuta", "Aprovação da minuta", 2),
    ],
    "bm": [
        ("aprovacao_operacional", "Aprovação operacional do BM", 2),
        ("aprovacao_pagamento", "Aprovação de pagamento do BM", 2),
    ],
    "aditivo": [
        ("aprovacao_solicitacao", "Aprovação da solicitação", 2),
        ("minuta_aditivo", "Minuta do aditivo", 2),
        ("aprovacao_minuta", "Aprovação da minuta", 2),
        ("documento_assinado", "Documento assinado", 3),
    ],
}


def format_date_br(value):
    if not value:
        return "-"
    return value.strftime("%d/%m/%Y")


def format_datetime_br(value):
    if not value:
        return "-"
    if timezone.is_aware(value):
        value = timezone.localtime(value)
    return value.strftime("%d/%m/%Y %H:%M")


def format_date_long_br(value):
    if not value:
        return "-"
    meses = [
        "janeiro", "fevereiro", "marco", "abril", "maio", "junho",
        "julho", "agosto", "setembro", "outubro", "novembro", "dezembro",
    ]
    return f"{value.day} de {meses[value.month - 1]} de {value.year}"


def format_currency_br(value, with_symbol=False):
    if value in [None, ""]:
        value = Decimal("0.00")
    if not isinstance(value, Decimal):
        value = Decimal(value)
    formatted = f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {formatted}" if with_symbol else formatted


def has_absent_gerente_contrato():
    return User.objects.filter(
        grupo="gerente_contrato",
        is_active=True,
        gerente_contrato_ausente=True,
    ).exists()


def user_can_cover_gerente_contrato(user):
    grupo = getattr(user, "grupo", None)
    is_authenticated = getattr(user, "is_authenticated", False)
    return bool(user and is_authenticated and grupo == "diretoria" and has_absent_gerente_contrato())


def user_has_gerente_contrato_role(user):
    grupo = getattr(user, "grupo", None)
    is_authenticated = getattr(user, "is_authenticated", False)
    return bool(user and is_authenticated and (grupo == "gerente_contrato" or user_can_cover_gerente_contrato(user)))


def get_gerente_contrato_action_groups():
    groups = {"gerente_contrato"}
    if has_absent_gerente_contrato():
        groups.add("diretoria")
    return groups


def get_signed_files_pending_status():
    return SIGNED_FILES_PENDING_STATUS


def _unique_emails(*groups):
    emails = []
    for group in groups:
        if not group:
            continue
        for email in group:
            if email:
                emails.append(email)
    return sorted(set(emails))


def _group_emails(*grupos):
    if not grupos:
        return []
    expanded_grupos = []
    for grupo in grupos:
        if grupo == "gerente_contrato":
            expanded_grupos.extend(sorted(get_gerente_contrato_action_groups()))
        else:
            expanded_grupos.append(grupo)
    return list(
        User.objects.filter(grupo__in=expanded_grupos, is_active=True)
        .exclude(email__isnull=True)
        .exclude(email__exact="")
        .values_list("email", flat=True)
        .distinct()
    )


def _safe_user_email(user):
    if user and hasattr(user, "email") and user.email:
        return user.email
    return None


def _send_stage_return_notification(assunto, mensagem, destinatarios):
    lista_emails = _unique_emails(destinatarios)
    if not lista_emails:
        return
    send_mail(assunto, mensagem, FROM_EMAIL, lista_emails, fail_silently=False)


def notify_supply_about_signed_files_request(solicitacao):
    suprimentos = User.objects.filter(grupo="suprimento").exclude(email__isnull=True).exclude(email__exact="")
    lista_emails = [u.email for u in suprimentos]
    if not lista_emails:
        return

    contrato_referencia = getattr(solicitacao, "contrato", None)
    fornecedor = getattr(solicitacao, "fornecedor_escolhido", None)
    assunto = f"Solicitacao #{solicitacao.id} - Inserir arquivos assinados"
    etapa_aprovada = (
        "A minuta do contrato já foi aprovada pela gerência de contrato.\n"
        if getattr(solicitacao, "guarda_chuva", False)
        else "As minutas do contrato e do BM já foram aprovadas.\n"
    )
    mensagem = (
        "Olá, equipe de Suprimento!\n\n"
        f"{etapa_aprovada}"
        "Agora é necessário inserir o contrato assinado para concluir a geração do contrato.\n\n"
        f"Solicitação: {solicitacao.id}\n"
        f"Projeto: {contrato_referencia or '-'}\n"
        f"Fornecedor: {fornecedor or '-'}\n\n"
        "Acesse o sistema HIDROGestão para anexar o contrato assinado.\n"
        "https://hidrogestao.pythonanywhere.com/"
    )
    try:
        send_mail(assunto, mensagem, FROM_EMAIL, lista_emails, fail_silently=False)
    except Exception:
        pass


def get_contract_completion_notification_emails(solicitacao):
    emails = set()

    def add_email(value):
        if value:
            emails.add(value)

    for grupo in ["suprimento", "gerente_contrato", "diretoria"]:
        for email in User.objects.filter(grupo=grupo).exclude(email__isnull=True).exclude(email__exact="").values_list("email", flat=True):
            add_email(email)

    coordenador = getattr(solicitacao, "coordenador", None)
    lider_contrato = getattr(solicitacao, "lider_contrato", None)

    if coordenador and coordenador.email:
        add_email(coordenador.email)
        centros_ids = list(coordenador.centros.values_list("id", flat=True))
        if centros_ids:
            gerente_tecnico_qs = User.objects.filter(
                grupo__in=["gerente", "gerente_lider"],
                centros__in=centros_ids,
            ).exclude(email__isnull=True).exclude(email__exact="").distinct()
            for email in gerente_tecnico_qs.values_list("email", flat=True):
                add_email(email)

    if lider_contrato and lider_contrato.email:
        add_email(lider_contrato.email)

    return sorted(emails)


def get_addendum_completion_notification_emails(aditivo):
    emails = set()

    def add_email(value):
        if value:
            emails.add(value)

    for grupo in ["suprimento", "gerente_contrato", "diretoria"]:
        for email in User.objects.filter(grupo=grupo).exclude(email__isnull=True).exclude(email__exact="").values_list("email", flat=True):
            add_email(email)

    contrato = aditivo.contrato
    contrato_lider = contrato.referencia_lider_contrato
    if contrato_lider:
        add_email(contrato_lider.email)
    if aditivo.solicitado_por:
        add_email(aditivo.solicitado_por.email)

    gerente_lider_qs = User.objects.filter(grupo="gerente_lider", is_active=True)
    contrato_coordenador = contrato.referencia_coordenador
    contrato_coordenadores = getattr(contrato, "referencia_todos_coordenadores", []) or []
    if contrato_coordenador:
        gerente_lider_qs = gerente_lider_qs.filter(
            Q(centros__in=contrato_coordenador.centros.all())
            | Q(centros__in=[centro.id for coordenador in contrato_coordenadores for centro in coordenador.centros.all()])
        ).distinct()
    for email in gerente_lider_qs.exclude(email__isnull=True).exclude(email__exact="").values_list("email", flat=True):
        add_email(email)

    return sorted(emails)


def notify_contract_process_completed(solicitacao, contrato):
    lista_emails = get_contract_completion_notification_emails(solicitacao)
    if not lista_emails:
        return

    contrato_path = reverse_lazy("contrato_fornecedor_detalhe", kwargs={"pk": contrato.pk})
    contrato_url = f"https://hidrogestao.pythonanywhere.com{contrato_path}"
    projeto_label = "-"
    if getattr(contrato, "cod_projeto", None):
        projeto_label = getattr(contrato.cod_projeto, "cod_projeto", None) or str(contrato.cod_projeto)
    elif getattr(solicitacao, "contrato", None):
        projeto_label = getattr(solicitacao.contrato, "cod_projeto", None) or str(solicitacao.contrato)
    elif contrato.num_contrato:
        projeto_label = contrato.num_contrato
    elif getattr(contrato, "guarda_chuva", False):
        projeto_label = "Guarda-chuva"

    assunto = f"Processo concluido - Contrato gerado para {projeto_label}"
    mensagem = (
        "Prezados,\n\n"
        "Informamos que o processo de solicitacao foi concluido com sucesso, "
        "e o contrato foi gerado apos a insercao dos arquivos assinados.\n\n"
        f"Solicitação: {solicitacao.id}\n"
        f"Código do Projeto: {projeto_label}\n"
        f"Fornecedor: {contrato.empresa_terceira}\n"
        f"Número do Contrato: {contrato.num_contrato or '-'}\n"
        f"Valor Total: R$ {contrato.valor_total:,.2f}\n"
        f"Vigência: {contrato.data_inicio.strftime('%d/%m/%Y') if contrato.data_inicio else 'Não definida'} "
        f"a {contrato.data_fim.strftime('%d/%m/%Y') if contrato.data_fim else 'Não definida'}\n\n"
        "O processo esta finalizado no sistema e o contrato encontra-se disponivel para consulta e prosseguimento dos encaminhamentos.\n\n"
        f"Link direto para o contrato gerado:\n{contrato_url}\n\n"
        "Atenciosamente,\n"
        "Sistema de Gestão de Terceiros - HIDROGestão"
    )
    try:
        send_mail(assunto, mensagem, FROM_EMAIL, lista_emails, fail_silently=False)
    except Exception:
        pass


def update_signed_files_pending_status(solicitacao, bm=None, documento=None):
    if bm is None:
        bm = getattr(solicitacao, "minuta_boletins_medicao", None)
        if bm is None:
            bm = getattr(solicitacao, "minuta_boletins_medicao_contrato", None)
    if documento is None:
        documento = getattr(solicitacao, "contrato_relacionado", None)
        if documento is None:
            documento = getattr(solicitacao, "minuta_contrato", None)

    if not documento:
        return False

    if getattr(solicitacao, "guarda_chuva", False):
        fluxo_aprovado = solicitacao.aprovacao_gerencia is True
    else:
        fluxo_aprovado = bool(bm and bm.aprovado and solicitacao.aprovacao_gerencia is True)

    if fluxo_aprovado:
        if documento.arquivo_contrato_assinado:
            return False
        if solicitacao.status != SIGNED_FILES_PENDING_STATUS:
            solicitacao.status = SIGNED_FILES_PENDING_STATUS
            solicitacao.save(update_fields=["status"])
            notify_supply_about_signed_files_request(solicitacao)
        return True
    return False


def number_to_words_pt_br(number):
    units = ["zero", "um", "dois", "tres", "quatro", "cinco", "seis", "sete", "oito", "nove"]
    teens = ["dez", "onze", "doze", "treze", "quatorze", "quinze", "dezesseis", "dezessete", "dezoito", "dezenove"]
    tens = ["", "", "vinte", "trinta", "quarenta", "cinquenta", "sessenta", "setenta", "oitenta", "noventa"]
    hundreds = ["", "cento", "duzentos", "trezentos", "quatrocentos", "quinhentos", "seiscentos", "setecentos", "oitocentos", "novecentos"]

    def under_thousand(n):
        if n == 0:
            return ""
        if n == 100:
            return "cem"
        parts = []
        c = n // 100
        rem = n % 100
        if c:
            parts.append(hundreds[c])
        if rem:
            if rem < 10:
                parts.append(units[rem])
            elif rem < 20:
                parts.append(teens[rem - 10])
            else:
                d = rem // 10
                u = rem % 10
                parts.append(tens[d] if u == 0 else f"{tens[d]} e {units[u]}")
        return " e ".join([part for part in parts if part])

    def as_words(n):
        if n == 0:
            return "zero"
        if n < 1000:
            return under_thousand(n)
        scales = [
            (1_000_000_000, "bilhao", "bilhoes"),
            (1_000_000, "milhao", "milhoes"),
            (1000, "mil", "mil"),
        ]
        parts = []
        remainder = n
        for value, singular, plural in scales:
            amount = remainder // value
            remainder %= value
            if not amount:
                continue
            if value == 1000:
                parts.append("mil" if amount == 1 else f"{under_thousand(amount)} mil")
            else:
                label = singular if amount == 1 else plural
                parts.append(f"{under_thousand(amount) if amount < 1000 else as_words(amount)} {label}")
        if remainder:
            parts.append(under_thousand(remainder))
        if len(parts) == 1:
            return parts[0]
        return ", ".join(parts[:-1]) + " e " + parts[-1]

    return as_words(int(number))


def decimal_to_money_words_pt_br(value):
    if value in [None, ""]:
        value = Decimal("0.00")
    if not isinstance(value, Decimal):
        value = Decimal(value)
    quantized = value.quantize(Decimal("0.01"))
    inteiro = int(quantized)
    centavos = int((quantized - Decimal(inteiro)) * 100)

    partes = []
    if inteiro:
        partes.append(f"{number_to_words_pt_br(inteiro)} {'real' if inteiro == 1 else 'reais'}")
    else:
        partes.append("zero real")
    if centavos:
        partes.append(f"{number_to_words_pt_br(centavos)} {'centavo' if centavos == 1 else 'centavos'}")
    return " e ".join(partes)


def calculate_inclusive_days(start_date, end_date):
    if not start_date or not end_date:
        return "-"
    return f"{(end_date - start_date).days + 1} dias"


def calculate_contract_days_after_start(start_date, end_date):
    if not start_date or not end_date:
        return "-"
    return f"{max((end_date - start_date).days, 0)} dias"


def get_selected_supplier_proposal(solicitacao=None, solicitacao_contrato=None, fornecedor=None):
    filtros = {"fornecedor": fornecedor}
    if solicitacao is not None:
        filtros["solicitacao"] = solicitacao
    if solicitacao_contrato is not None:
        filtros["solicitacao_contrato"] = solicitacao_contrato
    return PropostaFornecedor.objects.filter(**filtros).first()


def build_contract_document_preview(request_post, existing_document=None):
    documento = existing_document or DocumentoContratoTerceiro()
    documento.numero_contrato = (
        request_post.get("numero_contrato")
        or getattr(existing_document, "numero_contrato", "")
        or ""
    )
    documento.objeto = (
        request_post.get("objeto")
        or getattr(existing_document, "objeto", "")
        or ""
    )
    documento.observacao = request_post.get("observacao", getattr(existing_document, "observacao", "") or "")

    valor_total_raw = request_post.get("valor_total")
    if valor_total_raw not in [None, ""]:
        try:
            documento.valor_total = Decimal(
                str(valor_total_raw).replace(".", "").replace(",", ".")
            )
        except Exception:
            documento.valor_total = getattr(existing_document, "valor_total", Decimal("0.00")) or Decimal("0.00")
    else:
        documento.valor_total = getattr(existing_document, "valor_total", Decimal("0.00")) or Decimal("0.00")

    return documento


def replace_placeholders_in_docm(template_path, replacements):
    namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    # Sem ocorrência inicial, nenhuma substituição sequencial pode começar.
    markers = None
    if type(replacements) is dict and replacements and all(
        type(key) is str and type(value) is str for key, value in replacements.items()
    ):
        markers = re.compile("|".join(re.escape(key) for key in replacements))
    output_buffer = BytesIO()
    with zipfile.ZipFile(template_path, "r") as source_docm, zipfile.ZipFile(output_buffer, "w") as target_docm:
        for file_info in source_docm.infolist():
            content = source_docm.read(file_info.filename)
            if file_info.filename.startswith("word/") and file_info.filename.endswith(".xml"):
                root = ET.fromstring(content)
                changed = False
                for paragraph in root.iterfind(".//w:p", namespace):
                    text_nodes = paragraph.findall(".//w:t", namespace)
                    if not text_nodes:
                        continue
                    original_text = "".join(node.text or "" for node in text_nodes)
                    if markers is not None and not markers.search(original_text):
                        continue
                    updated_text = original_text
                    for placeholder, replacement in replacements.items():
                        updated_text = updated_text.replace(placeholder, replacement)
                    if updated_text != original_text:
                        text_nodes[0].text = updated_text
                        for node in text_nodes[1:]:
                            node.text = ""
                        changed = True
                if changed:
                    content = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            target_docm.writestr(file_info, content)
    output_buffer.seek(0)
    return output_buffer.getvalue()

GROUP_GUIDE = {
    "coordenador": {
        "label": "Coordenador de Contrato",
        "summary": "Acompanha a execução técnica dos contratos sob sua responsabilidade e consulta os registros ligados ao seu centro/contrato.",
        "must_do": [
            "Acompanhar informações técnicas do contrato e dos fornecedores vinculados.",
            "Apoiar o fluxo de entregas, eventos e ordens de serviço quando for o responsável direto.",
            "Consultar o andamento das solicitações e dos contratos ligados à sua operação.",
        ],
        "can_do": [
            "Visualizar contratos, fornecedores, solicitações, eventos e ordens de serviço dentro do seu escopo.",
            "Cadastrar e editar eventos em fluxos permitidos pelo sistema.",
            "Consultar status, documentos e históricos das solicitações relacionadas aos seus contratos.",
        ],
        "permissions": [
            "Acesso restrito ao que estiver ligado ao contrato/registro em que atua.",
            "Não aprova fornecedor, BM ou minuta como papel gerencial.",
        ],
    },
    "lider_contrato": {
        "label": "Líder de Contrato",
        "summary": "Conduz o fluxo operacional das contratações e da execução dos contratos sob sua liderança.",
        "must_do": [
            "Abrir solicitações de prospecção, contratação e ordem de serviço quando necessário.",
            "Escolher o fornecedor indicado para a solicitação.",
            "Registrar entrega de evento/OS, avaliar fornecedor e aprovar ou reprovar BM no papel de líder.",
        ],
        "can_do": [
            "Acompanhar solicitações, contratos, eventos, BMs e OS vinculados aos contratos em que é líder.",
            "Atuar em renegociação de prazo/valor e no acompanhamento das minutas.",
            "Visualizar indicadores e documentos do fornecedor/contrato sob sua gestão.",
        ],
        "permissions": [
            "Atua apenas nos registros do próprio contrato/liderança.",
            "Pode aprovar fornecedor e BM como papel de liderança, mas não substitui a diretoria.",
        ],
    },
    "gerente": {
        "label": "Gerente Técnico",
        "summary": "Acompanha a operação gerencial e a carteira sob sua responsabilidade.",
        "must_do": [
            "Monitorar solicitações, contratos, eventos e ordens de serviço do seu escopo.",
            "Acompanhar atrasos, entregas e indicadores operacionais.",
        ],
        "can_do": [
            "Visualizar registros vinculados à sua estrutura gerencial.",
            "Acompanhar dashboards, pagamentos e informações consolidadas disponíveis ao grupo.",
        ],
        "permissions": [
            "Escopo limitado ao que a regra de negócio libera para o grupo gerente.",
            "Não assume automaticamente o papel de líder de contrato ou gerente de contrato.",
        ],
    },
    "gerente_lider": {
        "label": "Gerente e Líder de Contratos",
        "summary": "Atua como liderança contratual e gerencial, mas somente sobre registros de coordenadores que compartilham centro com ele.",
        "must_do": [
            "Abrir solicitações de prospecção, contratação e ordem de serviço do seu escopo.",
            "Escolher fornecedor, registrar entregas e avaliar fornecedor quando o líder técnico estiver em centro compartilhado.",
            "Aprovar ou reprovar BM e atuar como líder no fluxo de aprovação do fornecedor dentro do seu escopo por centro.",
        ],
        "can_do": [
            "Consultar e atuar em contratos, solicitações, eventos, OS e BMs ligados a líderes técnicos com centro em comum.",
            "Substituir o líder de contrato na operação dentro desse mesmo recorte de centros.",
            "Acompanhar documentos, minutas, indicadores e andamento das entregas do seu escopo.",
        ],
        "permissions": [
            "Pode ter mais de um centro.",
            "Só atua quando há interseção entre os centros dele e o centro do líder técnico responsável pelo registro.",
        ],
    },
    "gerente_contrato": {
        "label": "Gerente de Contratos",
        "summary": "Atua como camada gerencial do fluxo contratual e pode substituir o líder de contrato nas etapas previstas.",
        "must_do": [
            "Avaliar e aprovar fornecedor como papel gerencial do contrato.",
            "Atuar na aprovação/reprovação de BM e nas minutas quando o fluxo exigir o papel de gerente de contrato.",
            "Dar suporte ao líder de contratos em entregas, avaliações e decisões contratuais.",
        ],
        "can_do": [
            "Abrir solicitações de prospecção, contratação e ordem de serviço.",
            "Escolher fornecedor e registrar entrega/avaliação quando estiver atuando em substituição ao líder.",
            "Receber notificações e acompanhar o fluxo geral das contratações.",
        ],
        "permissions": [
            "Substitui o líder de contrato nas etapas em que o sistema prevê essa atuação.",
            "Compartilha aprovações com diretoria nas etapas finais do fluxo de fornecedor e contrato.",
        ],
    },
    "diretoria": {
        "label": "Diretoria",
        "summary": "Executa aprovações estratégicas e acompanha a carteira consolidada do sistema.",
        "must_do": [
            "Aprovar ou reprovar fornecedor nas etapas finais que exigem diretoria.",
            "Acompanhar solicitações, contratos e indicadores estratégicos.",
        ],
        "can_do": [
            "Visualizar registros amplos do sistema liberados ao grupo.",
            "Receber notificações das novas solicitações e das aprovações finais.",
        ],
        "permissions": [
            "Atua principalmente como aprovador final e patrocinador da operação.",
            "Não substitui automaticamente os papéis operacionais do dia a dia.",
        ],
    },
    "financeiro": {
        "label": "Financeiro",
        "summary": "Controla documentos financeiros, pagamentos e acompanhamento de notas fiscais.",
        "must_do": [
            "Acompanhar BMs aprovados, notas fiscais e pagamentos.",
            "Executar os registros financeiros ligados às entregas e contratos.",
        ],
        "can_do": [
            "Visualizar previsões de pagamento, contratos e registros financeiros permitidos ao grupo.",
            "Cadastrar e editar dados financeiros conforme o fluxo do sistema.",
        ],
        "permissions": [
            "Foco no fluxo financeiro; não conduz as aprovações técnicas/contratuais do líder.",
        ],
    },
    "suprimento": {
        "label": "Suprimento",
        "summary": "Conduz o processo de prospecção, triagem, cadastro e documentação contratual.",
        "must_do": [
            "Receber as solicitações abertas pelos grupos responsáveis e realizar a triagem/cadastro necessário.",
            "Cadastrar propostas, contratos, minutas, BMs e fornecedores conforme o fluxo.",
            "Enviar e acompanhar o report operacional semanal.",
        ],
        "can_do": [
            "Acessar fornecedores, clientes, contratos, solicitações e documentos de suporte.",
            "Avançar o fluxo operacional após as aprovações de liderança/gerência/diretoria.",
            "Receber notificações automáticas das novas solicitações.",
        ],
        "permissions": [
            "É o grupo operacional central do processo de contratação e documentação.",
            "Não substitui as aprovações formais de líder, gerente de contrato ou diretoria.",
        ],
    },
    "fornecedor": {
        "label": "Fornecedor",
        "summary": "Participa do processo apenas no escopo externo liberado pela aplicação.",
        "must_do": [
            "Consultar e responder ao que for disponibilizado no fluxo do fornecedor.",
        ],
        "can_do": [
            "Acessar somente o que o sistema expuser para o perfil fornecedor.",
        ],
        "permissions": [
            "Escopo restrito e sem poderes internos de aprovação.",
        ],
    },
}


def user_shares_center_with_coordinator(user, coordinator):
    if not user or not coordinator:
        return False

    user_centros = getattr(user, "centros", None)
    coordinator_centros = getattr(coordinator, "centros", None)
    if user_centros is None or coordinator_centros is None:
        return False

    return coordinator_centros.filter(
        id__in=user_centros.values_list("id", flat=True)
    ).exists()


def user_is_contract_coordinator(user, contract):
    if not user or not contract:
        return False
    referencia_coordenador = getattr(contract, "referencia_coordenador", None)
    if referencia_coordenador and referencia_coordenador.id == user.id:
        return True
    if getattr(contract, "coordenador_id", None) == user.id:
        return True
    referencia_todos = getattr(contract, "referencia_todos_coordenadores", None)
    if referencia_todos is not None:
        return any(item and item.pk == user.pk for item in referencia_todos)
    coordenadores = getattr(contract, "coordenadores", None)
    if coordenadores is None:
        return False
    return coordenadores.filter(pk=user.pk).exists()


def user_shares_center_with_contract_coordinators(user, contract):
    if not user or not contract:
        return False
    referencia_coordenador = getattr(contract, "referencia_coordenador", None)
    if referencia_coordenador and user_shares_center_with_coordinator(user, referencia_coordenador):
        return True
    if getattr(contract, "coordenador", None) and user_shares_center_with_coordinator(user, contract.coordenador):
        return True
    referencia_todos = getattr(contract, "referencia_todos_coordenadores", None)
    if referencia_todos is not None:
        return any(user_shares_center_with_coordinator(user, item) for item in referencia_todos if item)
    coordenadores = getattr(contract, "coordenadores", None)
    if coordenadores is None:
        return False
    user_centros = getattr(user, "centros", None)
    if user_centros is None:
        return False
    return coordenadores.filter(
        centros__in=user_centros.all()
    ).exists()


def can_gerente_lider_access_supplier_contract(user, contract):
    if not user or not contract or getattr(user, "grupo", None) != "gerente_lider":
        return False
    if getattr(contract, "guarda_chuva", False):
        return True
    if getattr(contract, "lider_contrato_id", None) == getattr(user, "pk", None):
        return True
    return user_shares_center_with_contract_coordinators(user, contract)


def send_request_notification_to_management(subject, message):
    recipients = list(
        User.objects.filter(grupo__in=["diretoria", "gerente_contrato"])
        .exclude(email__isnull=True)
        .exclude(email__exact="")
        .values_list("email", flat=True)
        .distinct()
    )

    if recipients:
        send_mail(subject, message, FROM_EMAIL, recipients, fail_silently=False)


def build_latest_audit_map(model_class, object_ids):
    if not object_ids:
        return {}

    content_type = ContentType.objects.get_for_model(model_class)
    audits = RegistroAuditoria.objects.filter(
        content_type=content_type,
        object_id__in=object_ids,
    ).exclude(detalhes__startswith="solicitacao:").order_by("object_id", "-data_hora")

    latest_audits = {}
    for audit in audits.iterator():
        latest_audits.setdefault(audit.object_id, audit)
    return latest_audits


def get_sla_flow_label(tipo_fluxo):
    labels = {
        "bm": "Boletim de Medicao",
    }
    return labels.get(
        tipo_fluxo,
        dict(ConfiguracaoSLA.TIPO_FLUXO_CHOICES).get(tipo_fluxo, tipo_fluxo.title()),
    )


def build_bm_approval_audit_map(bms):
    if not bms:
        return {}

    content_type = ContentType.objects.get_for_model(BM)
    bm_ids = [bm.id for bm in bms]
    audits = (
        RegistroAuditoria.objects.filter(
            content_type=content_type,
            object_id__in=bm_ids,
            usuario__isnull=False,
        )
        .select_related("usuario")
        .order_by("object_id", "data_hora")
    )

    audits_by_bm = {}
    for audit in audits:
        audits_by_bm.setdefault(audit.object_id, []).append(audit)

    approval_map = {}

    def resolve_nearest_audit(audit_list, approval_datetime):
        if not audit_list or not approval_datetime:
            return None

        nearest = None
        best_distance = 300
        for audit in audit_list:
            distance = abs((audit.data_hora - approval_datetime).total_seconds())
            if distance < best_distance or (distance == best_distance and nearest is None):
                nearest = audit
                best_distance = distance
        return nearest

    for bm in bms:
        audit_list = audits_by_bm.get(bm.id, [])
        approval_map[bm.id] = {
            "coordenador": resolve_nearest_audit(audit_list, bm.data_aprovacao_coordenador),
            "gerente": resolve_nearest_audit(audit_list, bm.data_aprovacao_gerente),
            "diretor": resolve_nearest_audit(audit_list, bm.data_aprovacao_diretor),
        }

    return approval_map


def average_days_from_pairs(pairs):
    valid_deltas = []
    for start, end in pairs:
        if not start or not end:
            continue
        delta = end - start
        valid_deltas.append(delta.total_seconds() / 86400)
    if not valid_deltas:
        return None
    return round(sum(valid_deltas) / len(valid_deltas), 1)


def normalize_to_date(value):
    if not value:
        return None
    if isinstance(value, datetime):
        if timezone.is_aware(value):
            return timezone.localtime(value).date()
        return value.date()
    return value


_sla_request_config = ContextVar('sla_request_config', default=None)


def reuse_sla_configuration(view):
    """Reutiliza apenas configurações administrativas no painel da requisição."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        token = _sla_request_config.set({})
        try:
            return view(*args, **kwargs)
        finally:
            _sla_request_config.reset(token)
    return wrapped


def build_holiday_date_set():
    request_config = _sla_request_config.get()
    if request_config is not None and 'holidays' in request_config:
        return request_config['holidays']
    holiday_dates = set(
        Feriado.objects.filter(ativo=True).values_list("data", flat=True)
    )
    if request_config is not None:
        request_config['holidays'] = holiday_dates
    return holiday_dates


def business_days_between(start_value, end_value, holiday_dates=None):
    start_date = normalize_to_date(start_value)
    end_date = normalize_to_date(end_value)
    if not start_date or not end_date or end_date <= start_date:
        return 0

    if not holiday_dates and type(start_date) is date and type(end_date) is date:
        weeks, remainder = divmod((end_date - start_date).days, 7)
        weekday = start_date.weekday()
        return weeks * 5 + sum((weekday + step) % 7 < 5 for step in range(1, remainder + 1))

    holiday_dates = holiday_dates or set()
    current_date = start_date
    total = 0
    while current_date < end_date:
        current_date += timedelta(days=1)
        if current_date.weekday() >= 5:
            continue
        if current_date in holiday_dates:
            continue
        total += 1
    return total


def add_business_days(start_value, business_days, holiday_dates=None):
    start_date = normalize_to_date(start_value)
    if not start_date:
        return None

    holiday_dates = holiday_dates or set()
    current_date = start_date
    remaining = max(int(business_days or 0), 0)
    while remaining > 0:
        current_date += timedelta(days=1)
        if current_date.weekday() >= 5:
            continue
        if current_date in holiday_dates:
            continue
        remaining -= 1
    return current_date


def get_sla_config_map():
    request_config = _sla_request_config.get()
    if request_config is not None and 'sla' in request_config:
        return request_config['sla']
    config_rows = list(
        ConfiguracaoSLA.objects.filter(ativo=True).order_by("tipo_fluxo", "ordem", "nome_etapa")
    )
    config_map = {}
    for item in config_rows:
        config_map[(item.tipo_fluxo, item.etapa)] = item

    for tipo_fluxo, stage_rows in SLA_DEFAULT_CONFIG.items():
        for ordem, (slug, nome_etapa, prazo) in enumerate(stage_rows, start=1):
            config_map.setdefault(
                (tipo_fluxo, slug),
                {
                    "tipo_fluxo": tipo_fluxo,
                    "etapa": slug,
                    "nome_etapa": nome_etapa,
                    "ordem": ordem,
                    "prazo_dias_uteis": prazo,
                    "ativo": True,
                },
            )
    if request_config is not None:
        request_config['sla'] = config_map
    return config_map


def get_sla_stage_label(tipo_fluxo, stage_slug):
    for stage in SLA_STAGE_DEFINITIONS.get(tipo_fluxo, []):
        if stage["slug"] == stage_slug:
            return stage["label"]
    return stage_slug.replace("_", " ").title()


def calculate_timeline_progress_percent(current_index, total_steps, timeline_complete=False):
    if total_steps <= 1:
        return "0.00"
    current_index = max(0, min(current_index, total_steps - 1))
    if timeline_complete and current_index == total_steps - 1:
        return "100.00"
    return "{:.2f}".format(((current_index + 0.5) / total_steps) * 100)


def get_next_timeline_index(completed_index, total_steps):
    if total_steps <= 1:
        return 0
    return max(0, min(completed_index + 1, total_steps - 1))


def get_request_timeline_current_index(solicitacao, status_order):
    completed_index = status_order.index(solicitacao.status) if solicitacao.status in status_order else 0
    if (
        solicitacao.status == "Aprovação Final"
        and not solicitacao.aprovacao_gerencia
        and not solicitacao.reprovacao_gerencia
    ):
        return completed_index
    return get_next_timeline_index(completed_index, len(status_order))


def get_sla_stage_mapping_rows(config_map):
    rows = []
    for tipo_fluxo, stages in SLA_STAGE_DEFINITIONS.items():
        for ordem, stage in enumerate(stages, start=1):
            config = config_map.get((tipo_fluxo, stage["slug"]))
            prazo = getattr(config, "prazo_dias_uteis", None)
            if prazo is None and isinstance(config, dict):
                prazo = config.get("prazo_dias_uteis")
            rows.append(
                {
                    "tipo_fluxo": tipo_fluxo,
                    "fluxo_label": get_sla_flow_label(tipo_fluxo),
                    "ordem": ordem,
                    "etapa": stage["label"],
                    "statuses": ", ".join(stage["statuses"]),
                    "prazo_dias_uteis": prazo,
                }
            )
    return rows


def get_latest_audit_datetime(audit_map, object_id):
    audit = audit_map.get(object_id)
    if not audit:
        return None
    return audit.data_hora


def get_open_sla_stage_for_prospeccao(solicitacao, audit_map):
    if not solicitacao or solicitacao.status in ["Onboarding", "Reprovada pelo suprimento"]:
        return None

    latest_audit = get_latest_audit_datetime(audit_map, solicitacao.pk)
    approval_complete_at = None
    if solicitacao.aprocacao_fornecedor_gerente_em and solicitacao.aprocacao_fornecedor_diretor_em:
        approval_complete_at = max(
            solicitacao.aprocacao_fornecedor_gerente_em,
            solicitacao.aprocacao_fornecedor_diretor_em,
        )

    stage_map = {
        "Solicitação de prospecção": ("solicitacao", solicitacao.data_solicitacao),
        "Em análise": ("solicitacao", solicitacao.data_solicitacao),
        "Aprovada pelo suprimento": ("aprovacao_suprimento", solicitacao.data_aprovacao or latest_audit or solicitacao.data_solicitacao),
        "Triagem realizada": ("triagem", latest_audit or solicitacao.data_solicitacao),
        "Fornecedor selecionado": ("aprovacao_fornecedor", latest_audit or solicitacao.data_solicitacao),
        "Fornecedor aprovado": ("planejamento_contrato", approval_complete_at or latest_audit or solicitacao.data_solicitacao),
        "Planejamento do Contrato": ("planejamento_contrato", latest_audit or approval_complete_at or solicitacao.data_solicitacao),
        "Aprovação Final": ("aprovacao_final", latest_audit or solicitacao.data_solicitacao),
        SIGNED_FILES_PENDING_STATUS: ("documento_assinado", latest_audit or solicitacao.data_solicitacao),
    }
    result = stage_map.get(solicitacao.status)
    if not result:
        return None
    return {
        "tipo_fluxo": "prospeccao",
        "stage_slug": result[0],
        "stage_label": get_sla_stage_label("prospeccao", result[0]),
        "started_at": result[1],
        "status_atual": solicitacao.status,
        "objeto": solicitacao,
    }


def get_open_sla_stage_for_contratacao(solicitacao, audit_map):
    if not solicitacao or solicitacao.status in ["Onboarding", "Reprovada pelo suprimento"]:
        return None

    latest_audit = get_latest_audit_datetime(audit_map, solicitacao.pk)
    approval_complete_at = None
    if solicitacao.aprocacao_fornecedor_gerente_em and solicitacao.aprocacao_fornecedor_diretor_em:
        approval_complete_at = max(
            solicitacao.aprocacao_fornecedor_gerente_em,
            solicitacao.aprocacao_fornecedor_diretor_em,
        )

    stage_map = {
        "Solicitação de contratação": ("solicitacao", solicitacao.data_solicitacao),
        "Em análise": ("solicitacao", solicitacao.data_solicitacao),
        "Fornecedor aprovado": ("planejamento_contrato", approval_complete_at or latest_audit or solicitacao.data_solicitacao),
        "Planejamento do Contrato": ("planejamento_contrato", latest_audit or approval_complete_at or solicitacao.data_solicitacao),
        "Aprovação Final": ("aprovacao_final", latest_audit or solicitacao.data_solicitacao),
        SIGNED_FILES_PENDING_STATUS: ("documento_assinado", latest_audit or solicitacao.data_solicitacao),
    }
    result = stage_map.get(solicitacao.status)
    if not result:
        return None
    return {
        "tipo_fluxo": "contratacao",
        "stage_slug": result[0],
        "stage_label": get_sla_stage_label("contratacao", result[0]),
        "started_at": result[1],
        "status_atual": solicitacao.status,
        "objeto": solicitacao,
    }


def get_open_sla_stage_for_os(solicitacao_os, audit_map):
    if not solicitacao_os or solicitacao_os.status in ["aprovada", "reprovada", "finalizada"]:
        return None

    latest_audit = get_latest_audit_datetime(audit_map, solicitacao_os.pk)
    stage_map = {
        "solicitacao_os": ("aprovacao_gerencia", solicitacao_os.criado_em),
        "pendente_gerente": ("aprovacao_gerencia", solicitacao_os.criado_em),
        "pendente_diretoria": ("aprovacao_diretoria", solicitacao_os.aprovado_gerente_em or latest_audit or solicitacao_os.criado_em),
        "pendente_suprimento": ("minuta_os", solicitacao_os.aprovado_diretor_em or latest_audit or solicitacao_os.criado_em),
        "pendente_minuta_gerente": ("aprovacao_minuta", latest_audit or solicitacao_os.aprovado_diretor_em or solicitacao_os.criado_em),
    }
    result = stage_map.get(solicitacao_os.status)
    if not result:
        return None
    return {
        "tipo_fluxo": "os",
        "stage_slug": result[0],
        "stage_label": get_sla_stage_label("os", result[0]),
        "started_at": result[1],
        "status_atual": solicitacao_os.status,
        "objeto": solicitacao_os,
    }


def get_open_sla_stage_for_bm(bm, audit_map):
    if not bm:
        return None

    latest_audit = get_latest_audit_datetime(audit_map, bm.pk)
    started_operational_at = latest_audit
    if not started_operational_at:
        if bm.evento:
            started_operational_at = bm.evento.data_entrega or bm.evento.data_prevista
        elif bm.os:
            started_operational_at = bm.os.data_entrega or bm.os.prazo_execucao

    if bm_is_operationally_pending(bm):
        return {
            "tipo_fluxo": "bm",
            "stage_slug": "aprovacao_operacional",
            "stage_label": get_sla_stage_label("bm", "aprovacao_operacional"),
            "started_at": started_operational_at,
            "status_atual": "Pendente de liderança/gerência",
            "objeto": bm,
        }

    if bm.aprovacao_pagamento == "pendente" and bm_has_operational_approval(bm):
        approval_datetimes = [
            dt
            for dt in [bm.data_aprovacao_coordenador, bm.data_aprovacao_gerente]
            if dt
        ]
        started_payment_at = min(approval_datetimes) if approval_datetimes else latest_audit
        return {
            "tipo_fluxo": "bm",
            "stage_slug": "aprovacao_pagamento",
            "stage_label": get_sla_stage_label("bm", "aprovacao_pagamento"),
            "started_at": started_payment_at,
            "status_atual": "Pendente de diretoria",
            "objeto": bm,
        }

    return None


def get_open_sla_stage_for_aditivo(aditivo):
    if not aditivo or aditivo.aprovado_totalmente or aditivo.reprovado_por_alguem:
        return None

    stage_map = {
        "Aguardando Aprovacao da Solicitacao": ("aprovacao_solicitacao", aditivo.criado_em),
        "Aguardando Minuta do Aditivo": (
            "minuta_aditivo",
            max([dt for dt in [aditivo.data_aprovacao_gerente, aditivo.data_aprovacao_diretoria] if dt], default=aditivo.criado_em),
        ),
        "Aguardando Aprovacao da Minuta": ("aprovacao_minuta", aditivo.documento_enviado_em or aditivo.atualizado_em or aditivo.criado_em),
        "Aguardando Documento Assinado": ("documento_assinado", aditivo.data_aprovacao_lider or aditivo.atualizado_em or aditivo.criado_em),
    }
    current_stage = stage_map.get(aditivo.etapa_atual)
    if not current_stage:
        return None
    return {
        "tipo_fluxo": "aditivo",
        "stage_slug": current_stage[0],
        "stage_label": get_sla_stage_label("aditivo", current_stage[0]),
        "started_at": current_stage[1],
        "status_atual": aditivo.etapa_atual,
        "objeto": aditivo,
    }


def classify_sla_status(days_elapsed, prazo_dias_uteis):
    if prazo_dias_uteis is None:
        return "sem_configuracao"
    if days_elapsed > prazo_dias_uteis:
        return "vencido"
    if prazo_dias_uteis - days_elapsed <= 1:
        return "alerta"
    return "dentro"


def build_sla_dashboard(
    solicitacoes_prospeccao,
    solicitacoes_contratacao,
    os_queryset,
    aditivos,
    bms,
    prospeccao_audit_map,
    contratacao_audit_map,
    os_audit_map,
    bm_audit_map,
):
    holiday_dates = build_holiday_date_set()
    config_map = get_sla_config_map()
    today = timezone.localdate()

    active_items = []
    for solicitacao in solicitacoes_prospeccao:
        stage = get_open_sla_stage_for_prospeccao(solicitacao, prospeccao_audit_map)
        if stage:
            active_items.append(stage)
    for solicitacao in solicitacoes_contratacao:
        stage = get_open_sla_stage_for_contratacao(solicitacao, contratacao_audit_map)
        if stage:
            active_items.append(stage)
    for solicitacao_os in os_queryset:
        stage = get_open_sla_stage_for_os(solicitacao_os, os_audit_map)
        if stage:
            active_items.append(stage)
    for aditivo in aditivos:
        stage = get_open_sla_stage_for_aditivo(aditivo)
        if stage:
            active_items.append(stage)
    for bm in bms:
        stage = get_open_sla_stage_for_bm(bm, bm_audit_map)
        if stage:
            active_items.append(stage)

    stage_groups = defaultdict(list)
    summary = {
        "ativos_total": 0,
        "dentro_sla": 0,
        "em_alerta": 0,
        "vencidos": 0,
        "sem_configuracao": 0,
        "taxa_dentro_sla": 0.0,
    }

    for item in active_items:
        config = config_map.get((item["tipo_fluxo"], item["stage_slug"]))
        prazo_dias_uteis = getattr(config, "prazo_dias_uteis", None)
        if prazo_dias_uteis is None and isinstance(config, dict):
            prazo_dias_uteis = config.get("prazo_dias_uteis")

        started_at = item["started_at"]
        days_elapsed = business_days_between(started_at, today, holiday_dates) if started_at else 0
        due_date = add_business_days(started_at, prazo_dias_uteis, holiday_dates) if started_at and prazo_dias_uteis is not None else None
        sla_status = classify_sla_status(days_elapsed, prazo_dias_uteis)

        item.update(
            {
                "owner_label": get_sla_stage_owner_label(item),
                "owner_since": started_at,
                "prazo_dias_uteis": prazo_dias_uteis,
                "dias_uteis_decorridos": days_elapsed,
                "data_limite": due_date,
                "sla_status": sla_status,
            }
        )
        summary["ativos_total"] += 1
        if sla_status == "dentro":
            summary["dentro_sla"] += 1
        elif sla_status == "alerta":
            summary["em_alerta"] += 1
        elif sla_status == "vencido":
            summary["vencidos"] += 1
        else:
            summary["sem_configuracao"] += 1

        stage_groups[(item["tipo_fluxo"], item["stage_slug"], item["stage_label"], prazo_dias_uteis)].append(item)

    considered_items = summary["ativos_total"] - summary["sem_configuracao"]
    if considered_items > 0:
        summary["taxa_dentro_sla"] = round((summary["dentro_sla"] / considered_items) * 100, 1)

    stage_rows = []
    for (tipo_fluxo, stage_slug, stage_label, prazo_dias_uteis), items in stage_groups.items():
        stage_rows.append(
                {
                    "tipo_fluxo": tipo_fluxo,
                    "fluxo_label": get_sla_flow_label(tipo_fluxo),
                    "etapa": stage_label,
                "etapa_slug": stage_slug,
                "owner_label": ", ".join(sorted({item.get("owner_label") for item in items if item.get("owner_label")})) or "-",
                "prazo_dias_uteis": prazo_dias_uteis,
                "itens_ativos": len(items),
                "dentro_sla": sum(1 for item in items if item["sla_status"] == "dentro"),
                "em_alerta": sum(1 for item in items if item["sla_status"] == "alerta"),
                "vencidos": sum(1 for item in items if item["sla_status"] == "vencido"),
                "media_dias_decorridos": round(
                    sum(item["dias_uteis_decorridos"] for item in items) / len(items), 1
                ) if items else None,
            }
        )

    stage_rows.sort(key=lambda item: (item["fluxo_label"].lower(), item["etapa"].lower()))

    return {
        "summary": summary,
        "stage_rows": stage_rows,
        "stage_mapping_rows": get_sla_stage_mapping_rows(config_map),
    }


def get_sla_badge_meta(sla_status):
    if sla_status == "dentro":
        return {"label": "Dentro do SLA", "badge_class": "bg-success"}
    if sla_status == "alerta":
        return {"label": "Em alerta", "badge_class": "bg-warning text-dark"}
    if sla_status == "vencido":
        return {"label": "SLA vencido", "badge_class": "bg-danger"}
    return {"label": "Sem configuracao", "badge_class": "bg-secondary"}


def get_sla_stage_owner_label(stage):
    if not stage:
        return None

    objeto = stage.get("objeto")
    stage_slug = stage.get("stage_slug")

    if isinstance(objeto, SolicitacaoProspeccao):
        if stage_slug in {"solicitacao", "aprovacao_suprimento", "triagem", "planejamento_contrato", "documento_assinado"}:
            return "Suprimento"
        if stage_slug == "aprovacao_fornecedor":
            gerente_pendente = objeto.aprovacao_fornecedor_gerente != "aprovado"
            diretoria_pendente = objeto.aprovacao_gerencia is not True
            if gerente_pendente and diretoria_pendente:
                return "Gerência de Contrato e Diretoria"
            if gerente_pendente:
                return "Gerência de Contrato"
            if diretoria_pendente:
                return "Diretoria"
            return "Gerência de Contrato e Diretoria"
        if stage_slug == "aprovacao_final":
            return "Gerência de Contrato"

    if isinstance(objeto, SolicitacaoContrato):
        if stage_slug == "solicitacao":
            if contract_request_supplier_rejected(objeto):
                return "Líder de Contrato"
            gerente_pendente = objeto.aprovacao_fornecedor_gerente != "aprovado"
            diretoria_pendente = objeto.aprovacao_fornecedor_diretor != "aprovado"
            if gerente_pendente and diretoria_pendente:
                return "Gerência de Contrato e Diretoria"
            if gerente_pendente:
                return "Gerência de Contrato"
            if diretoria_pendente:
                return "Diretoria"
            return "Gerência de Contrato e Diretoria"
        if stage_slug in {"planejamento_contrato", "documento_assinado"}:
            return "Suprimento"
        if stage_slug == "aprovacao_final":
            return "Gerência de Contrato"

    if isinstance(objeto, SolicitacaoOrdemServico):
        if stage_slug == "aprovacao_gerencia":
            if has_absent_gerente_contrato():
                return "Diretoria"
            return "Gerência de Contrato"
        if stage_slug == "aprovacao_diretoria":
            return "Diretoria"
        if stage_slug == "minuta_os":
            return "Suprimento"
        if stage_slug == "aprovacao_minuta":
            return "Gerência de Contrato"

    if isinstance(objeto, BM):
        if stage_slug == "aprovacao_operacional":
            return "Liderança / Gerência de Contrato"
        if stage_slug == "aprovacao_pagamento":
            return "Diretoria"

    if isinstance(objeto, AditivoContratoTerceiro):
        if stage_slug == "aprovacao_solicitacao":
            gerente_pendente = objeto.status_gerente != "aprovado"
            diretoria_pendente = objeto.status_diretoria != "aprovado"
            if gerente_pendente and diretoria_pendente:
                return "Gerência de Contrato e Diretoria"
            if gerente_pendente:
                return "Gerência de Contrato"
            if diretoria_pendente:
                return "Diretoria"
            return "Gerência de Contrato e Diretoria"
        if stage_slug in {"minuta_aditivo", "documento_assinado"}:
            return "Suprimento"
        if stage_slug == "aprovacao_minuta":
            return "Gerência de Contrato"

    return None


def build_sla_display_from_stage(stage, config_map=None, holiday_dates=None):
    if not stage:
        return None

    config_map = config_map or get_sla_config_map()
    holiday_dates = holiday_dates or build_holiday_date_set()
    config = config_map.get((stage["tipo_fluxo"], stage["stage_slug"]))
    prazo_dias_uteis = getattr(config, "prazo_dias_uteis", None)
    if prazo_dias_uteis is None and isinstance(config, dict):
        prazo_dias_uteis = config.get("prazo_dias_uteis")

    today = timezone.localdate()
    started_at = stage.get("started_at")
    dias_uteis_decorridos = business_days_between(started_at, today, holiday_dates) if started_at else 0
    data_limite = add_business_days(started_at, prazo_dias_uteis, holiday_dates) if started_at and prazo_dias_uteis is not None else None
    sla_status = classify_sla_status(dias_uteis_decorridos, prazo_dias_uteis)
    badge_meta = get_sla_badge_meta(sla_status)
    owner_label = get_sla_stage_owner_label(stage)

    return {
        "tipo_fluxo": stage["tipo_fluxo"],
        "etapa": stage["stage_label"],
        "status_atual": stage["status_atual"],
        "owner_label": owner_label,
        "owner_since": started_at,
        "prazo_dias_uteis": prazo_dias_uteis,
        "dias_uteis_decorridos": dias_uteis_decorridos,
        "data_limite": data_limite,
        "sla_status": sla_status,
        "badge_label": badge_meta["label"],
        "badge_class": badge_meta["badge_class"],
    }


def build_request_sla_display(
    objeto,
    prospeccao_audit_map=None,
    contratacao_audit_map=None,
    os_audit_map=None,
    bm_audit_map=None,
    config_map=None,
    holiday_dates=None,
):
    if getattr(objeto, "arquivada", False) or getattr(objeto, "cancelada", False):
        return None
    stage = None
    if isinstance(objeto, SolicitacaoProspeccao):
        stage = get_open_sla_stage_for_prospeccao(objeto, prospeccao_audit_map or {})
    elif isinstance(objeto, SolicitacaoContrato):
        stage = get_open_sla_stage_for_contratacao(objeto, contratacao_audit_map or {})
    elif isinstance(objeto, SolicitacaoOrdemServico):
        stage = get_open_sla_stage_for_os(objeto, os_audit_map or {})
    elif isinstance(objeto, BM):
        stage = get_open_sla_stage_for_bm(objeto, bm_audit_map or {})
    elif isinstance(objeto, AditivoContratoTerceiro):
        stage = get_open_sla_stage_for_aditivo(objeto)

    return build_sla_display_from_stage(stage, config_map=config_map, holiday_dates=holiday_dates)


def attach_home_sla_displays(solicitacoes_prospeccao=None, solicitacoes_contrato=None, solicitacoes_os=None, aditivos_pendentes=None):
    solicitacoes_prospeccao = list(solicitacoes_prospeccao or [])
    solicitacoes_contrato = list(solicitacoes_contrato or [])
    solicitacoes_os = list(solicitacoes_os or [])
    aditivos_pendentes = list(aditivos_pendentes or [])

    sla_config_map = get_sla_config_map()
    holiday_dates = build_holiday_date_set()
    prospeccao_audit_map = build_latest_audit_map(
        SolicitacaoProspeccao,
        [item.pk for item in solicitacoes_prospeccao],
    )
    contratacao_audit_map = build_latest_audit_map(
        SolicitacaoContrato,
        [item.pk for item in solicitacoes_contrato],
    )
    os_audit_map = build_latest_audit_map(
        SolicitacaoOrdemServico,
        [item.pk for item in solicitacoes_os],
    )

    for item in solicitacoes_prospeccao:
        item.sla_display = build_request_sla_display(
            item,
            prospeccao_audit_map=prospeccao_audit_map,
            config_map=sla_config_map,
            holiday_dates=holiday_dates,
        )
    for item in solicitacoes_contrato:
        item.sla_display = build_request_sla_display(
            item,
            contratacao_audit_map=contratacao_audit_map,
            config_map=sla_config_map,
            holiday_dates=holiday_dates,
        )
    for item in solicitacoes_os:
        item.sla_display = build_request_sla_display(
            item,
            os_audit_map=os_audit_map,
            config_map=sla_config_map,
            holiday_dates=holiday_dates,
        )
    for item in aditivos_pendentes:
        item.sla_display = build_request_sla_display(
            item,
            config_map=sla_config_map,
            holiday_dates=holiday_dates,
        )


def attach_bm_home_sla_displays(bms_pendentes=None):
    bms_pendentes = list(bms_pendentes or [])
    if not bms_pendentes:
        return bms_pendentes

    sla_config_map = get_sla_config_map()
    holiday_dates = build_holiday_date_set()
    bm_audit_map = build_latest_audit_map(BM, [item.pk for item in bms_pendentes])

    for bm in bms_pendentes:
        bm.sla_display = build_request_sla_display(
            bm,
            bm_audit_map=bm_audit_map,
            config_map=sla_config_map,
            holiday_dates=holiday_dates,
        )

    return sort_home_items_by_sla_priority(bms_pendentes)


def sort_home_items_by_sla_priority(items):
    priority_map = {
        "vencido": 0,
        "alerta": 1,
        "dentro": 2,
        "sem_configuracao": 3,
    }

    return sorted(
        list(items or []),
        key=lambda item: priority_map.get(
            getattr(getattr(item, "sla_display", None), "get", lambda *_: None)("sla_status")
            if isinstance(getattr(item, "sla_display", None), dict)
            else None,
            4,
        ),
    )


def build_home_contracts_vencendo_queryset(queryset, limite_contrato):
    hoje = timezone.localdate()
    ultima_data_fim_aditivo = AditivoContratoTerceiro.objects.filter(
        contrato=OuterRef("pk"),
        nova_data_fim__isnull=False,
        arquivo_aditivo_assinado__isnull=False,
    ).exclude(
        arquivo_aditivo_assinado=""
    ).order_by("-documento_assinado_enviado_em", "-atualizado_em", "-pk").values("nova_data_fim")[:1]

    contratos = list(
        queryset.filter(
            status="ativo",
        )
        .annotate(
            data_vencimento_home=Coalesce(
                Subquery(ultima_data_fim_aditivo, output_field=DateField()),
                "data_fim",
                output_field=DateField(),
            )
        )
        .filter(data_vencimento_home__lte=limite_contrato)
        .filter(
            Q(data_vencimento_home__gte=hoje)
            | Q(ocultar_home_contrato_vencido=False)
        )
        .select_related("empresa_terceira")
        .order_by("data_vencimento_home")
        .distinct()
    )

    for contrato in contratos:
        data_vencimento = contrato.data_vencimento_home
        contrato.dias_para_vencer_home = (data_vencimento - hoje).days if data_vencimento else None
        contrato.dias_vencido_home = abs(contrato.dias_para_vencer_home) if contrato.dias_para_vencer_home is not None and contrato.dias_para_vencer_home < 0 else 0

    return contratos


get_valor_total_aditivado = fr.get_valor_total_aditivado


def get_valor_contrato_sem_aditivos(contrato, aditivos_queryset):
    primeiro_aditivo_assinado = (
        aditivos_queryset.filter(arquivo_aditivo_assinado__isnull=False)
        .exclude(arquivo_aditivo_assinado="")
        .order_by("documento_assinado_enviado_em", "criado_em", "pk")
        .first()
    )
    if primeiro_aditivo_assinado and primeiro_aditivo_assinado.valor_total_anterior is not None:
        return primeiro_aditivo_assinado.valor_total_anterior
    return contrato.valor_total or Decimal("0.00")


@login_required
def ocultar_contrato_vencido_home(request, pk):
    if request.user.grupo != "suprimento":
        return JsonResponse({"success": False, "error": "Somente Suprimento pode ocultar este alerta compartilhado."}, status=403)
    if request.method != "POST":
        return redirect("home")

    contrato = get_object_or_404(
        ContratoTerceiros,
        pk=pk,
        status="ativo",
        data_fim__lt=timezone.localdate(),
    )
    contrato.ocultar_home_contrato_vencido = True
    contrato.save(update_fields=["ocultar_home_contrato_vencido"])

    messages.success(request, "Contrato ocultado do card de vencidos.")
    next_url = request.POST.get("next")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(next_url)
    return redirect("home")


def build_supply_retrabalho_queryset():
    retrabalho_prospeccao = SolicitacaoProspeccao.objects.operacionais().filter(
        Q(solicitacao_origem__isnull=False)
        | Q(nenhum_fornecedor_ideal=True)
        | Q(aprovacao_fornecedor_gerente="reprovado")
        | Q(aprovacao_fornecedor_diretor="reprovado")
        | Q(reprovacao_gerencia=True)
    )
    retrabalho_contratacao = SolicitacaoContrato.objects.operacionais().filter(
        Q(aprovacao_fornecedor_gerente="reprovado")
        | Q(aprovacao_fornecedor_diretor="reprovado")
        | Q(reprovacao_gerencia=True)
    )
    return retrabalho_prospeccao, retrabalho_contratacao


def is_supply_retrabalho_request(solicitacao):
    if isinstance(solicitacao, SolicitacaoProspeccao):
        return any(
            [
                bool(solicitacao.solicitacao_origem_id),
                bool(solicitacao.nenhum_fornecedor_ideal),
                solicitacao.aprovacao_fornecedor_gerente == "reprovado",
                solicitacao.aprovacao_fornecedor_diretor == "reprovado",
                bool(solicitacao.reprovacao_gerencia),
            ]
        )

    if isinstance(solicitacao, SolicitacaoContrato):
        return any(
            [
                solicitacao.aprovacao_fornecedor_gerente == "reprovado",
                solicitacao.aprovacao_fornecedor_diretor == "reprovado",
                bool(solicitacao.reprovacao_gerencia),
            ]
        )

    return False


def build_supply_user_indicator_rows(
    solicitacoes_prospeccao,
    solicitacoes_contratacao,
    prospeccao_onboarding_map,
    contratacao_onboarding_map,
):
    rows = {}

    def ensure_row(user):
        row = rows.get(user.pk)
        if row is None:
            row = {
                "usuario_id": user.pk,
                "usuario_nome": user.get_full_name() or user.username,
                "grupo": user.get_grupo_display() if user.grupo else "-",
                "papeis": set(),
                "solicitacoes_vinculadas": 0,
                "em_aberto": 0,
                "concluidas": 0,
                "retrabalho": 0,
                "lead_times": [],
            }
            rows[user.pk] = row
        return row

    def register_request(solicitacao, onboarding_map):
        if not solicitacao.data_solicitacao:
            return

        if solicitacao.pk not in onboarding_map:
            return

        participants = {}

        if solicitacao.coordenador_id:
            participants.setdefault(
                solicitacao.coordenador_id,
                {"user": solicitacao.coordenador, "roles": set()},
            )["roles"].add("Coordenador")

        if solicitacao.lider_contrato_id:
            participants.setdefault(
                solicitacao.lider_contrato_id,
                {"user": solicitacao.lider_contrato, "roles": set()},
            )["roles"].add("Lider do fluxo")

        if not participants:
            return

        onboarding_audit = onboarding_map.get(solicitacao.pk) if solicitacao.status == "Onboarding" else None
        lead_time_days = None
        if onboarding_audit:
            lead_time_days = round((onboarding_audit.data_hora - solicitacao.data_solicitacao).total_seconds() / 86400, 1)

        retrabalho = is_supply_retrabalho_request(solicitacao)
        concluida = solicitacao.status == "Onboarding"

        for participant in participants.values():
            row = ensure_row(participant["user"])
            row["papeis"].update(participant["roles"])
            row["solicitacoes_vinculadas"] += 1
            if concluida:
                row["concluidas"] += 1
                if lead_time_days is not None:
                    row["lead_times"].append(lead_time_days)
            elif not solicitacao.arquivada and not solicitacao.cancelada:
                row["em_aberto"] += 1

            if retrabalho:
                row["retrabalho"] += 1

    for solicitacao in solicitacoes_prospeccao:
        register_request(solicitacao, prospeccao_onboarding_map)

    for solicitacao in solicitacoes_contratacao:
        register_request(solicitacao, contratacao_onboarding_map)

    finalized_rows = []
    for row in rows.values():
        finalized_rows.append(
            {
                "usuario_id": row["usuario_id"],
                "usuario_nome": row["usuario_nome"],
                "grupo": row["grupo"],
                "papeis": ", ".join(sorted(row["papeis"])),
                "solicitacoes_vinculadas": row["solicitacoes_vinculadas"],
                "em_aberto": row["em_aberto"],
                "concluidas": row["concluidas"],
                "retrabalho": row["retrabalho"],
                "media_prazo": round(sum(row["lead_times"]) / len(row["lead_times"]), 1) if row["lead_times"] else None,
            }
        )

    return sorted(
        finalized_rows,
        key=lambda item: (
            -item["solicitacoes_vinculadas"],
            -item["em_aberto"],
            item["usuario_nome"].lower(),
        ),
    )


def get_request_participants(solicitacao):
    participants = []
    seen_ids = set()

    for attr in ["solicitante", "coordenador", "lider_contrato"]:
        user = getattr(solicitacao, attr, None)
        if not user or not hasattr(user, "pk") or user.pk is None:
            continue
        if user.pk not in seen_ids:
            participants.append(user)
            seen_ids.add(user.pk)

    return participants


def user_participates_in_request(user, solicitacao):
    if not user or not solicitacao:
        return False
    return any(participant.pk == user.pk for participant in get_request_participants(solicitacao))


def get_related_active_contracts_for_user(user, contracts):
    if not user:
        return []

    if user.grupo == "gerente_contrato":
        related_contracts = []
        for contract in contracts:
            contract_lider = getattr(contract, "referencia_lider_contrato", None)
            if (
                contract_lider
                and getattr(contract_lider, "grupo", None) in ["lider_contrato", "gerente_lider", "gerente_contrato"]
            ):
                related_contracts.append(contract)
        return related_contracts

    related_contracts = []
    for contract in contracts:
        if user.grupo in ["suprimento", "diretoria"]:
            related_contracts.append(contract)
            continue

        if user.grupo == "gerente_lider" and user_shares_center_with_contract_coordinators(user, contract):
            related_contracts.append(contract)
            continue

        contract_lider = getattr(contract, "referencia_lider_contrato", None)
        if contract_lider and contract_lider.pk == user.pk:
            related_contracts.append(contract)
            continue

        if user_is_contract_coordinator(user, contract):
            related_contracts.append(contract)
            continue

        if contract.prospeccao and user_participates_in_request(user, contract.prospeccao):
            related_contracts.append(contract)
            continue

        if contract.solicitacao and user_participates_in_request(user, contract.solicitacao):
            related_contracts.append(contract)
            continue

    unique_contracts = []
    seen_ids = set()
    for contract in related_contracts:
        if contract.pk not in seen_ids:
            unique_contracts.append(contract)
            seen_ids.add(contract.pk)
    return unique_contracts


def build_supply_user_options(
    solicitacoes_prospeccao,
    solicitacoes_contratacao,
    os_queryset,
    contratos_ativos,
):
    return sorted(
        [
            {
                "id": user.pk,
                "nome": user.get_full_name() or user.username,
                "grupo": user.get_grupo_display() if user.grupo else "-",
            }
            for user in User.objects.filter(is_superuser=False).exclude(grupo="suprimento").order_by("first_name", "last_name", "username")
        ],
        key=lambda item: item["nome"].lower(),
    )


def calculate_contract_payment_totals(contracts):
    contract_ids = [contract.pk for contract in contracts]
    if not contract_ids:
        return {
            "valor_total": Decimal("0.00"),
            "valor_pago": Decimal("0.00"),
            "valor_previsto": Decimal("0.00"),
        }

    eventos = Evento.objects.filter(contrato_terceiro_id__in=contract_ids)
    ordens = OS.objects.filter(contrato_id__in=contract_ids)

    valor_planejado_eventos_por_contrato = {
        item["contrato_terceiro_id"]: item["total"] or Decimal("0.00")
        for item in eventos.values("contrato_terceiro_id").annotate(
            total=Coalesce(Sum("valor_previsto"), Decimal("0.00"))
        )
    }
    valor_planejado_os_por_contrato = {
        item["contrato_id"]: item["total"] or Decimal("0.00")
        for item in ordens.values("contrato_id").annotate(
            total=Coalesce(Sum("valor"), Decimal("0.00"))
        )
    }

    valor_total = Decimal("0.00")
    for contract in contracts:
        valor_planejado = (
            valor_planejado_eventos_por_contrato.get(contract.pk, Decimal("0.00"))
            + valor_planejado_os_por_contrato.get(contract.pk, Decimal("0.00"))
        )
        valor_total += valor_planejado if valor_planejado > Decimal("0.00") else (contract.valor_total or Decimal("0.00"))

    valor_pago = pq.cash_total(NF.objects.filter(contrato_id__in=contract_ids))
    valor_previsto = valor_total - valor_pago
    if valor_previsto < Decimal("0.00"):
        valor_previsto = Decimal("0.00")

    return {
        "valor_total": valor_total,
        "valor_pago": valor_pago,
        "valor_previsto": valor_previsto,
    }


def calculate_annual_contract_execution_totals(contracts, year):
    contract_ids = [contract.pk for contract in contracts]
    if not contract_ids:
        return {
            "ano": year,
            "valor_planejado": Decimal("0.00"),
            "valor_executado": Decimal("0.00"),
            "percentual_executado": 0.0,
        }

    eventos = Evento.objects.filter(
        contrato_terceiro_id__in=contract_ids,
        data_prevista_pagamento__year=year,
    )
    ordens = OS.objects.filter(
        contrato_id__in=contract_ids,
        data_prevista_pagamento__year=year,
    )
    valor_planejado_eventos = eventos.aggregate(total=Coalesce(Sum("valor_previsto"), Decimal("0.00")))["total"]
    valor_planejado_os = ordens.aggregate(total=Coalesce(Sum("valor"), Decimal("0.00")))["total"]
    valor_planejado = (valor_planejado_eventos or Decimal("0.00")) + (valor_planejado_os or Decimal("0.00"))
    valor_executado = pq.cash_total(NF.objects.filter(contrato_id__in=contract_ids),date(year,1,1),date(year,12,31))
    percentual_executado = round((valor_executado / valor_planejado) * Decimal("100"), 1) if valor_planejado else 0.0

    return {
        "ano": year,
        "valor_planejado": valor_planejado,
        "valor_executado": valor_executado,
        "percentual_executado": float(percentual_executado),
    }


def build_selected_user_supply_metrics(
    user,
    solicitacoes_prospeccao,
    solicitacoes_contratacao,
    os_queryset,
    prospeccao_onboarding_map,
    contratacao_onboarding_map,
    os_audit_map,
    contratos_ativos,
):
    if not user:
        return None

    prospeccao_pairs = []
    contratacao_pairs = []
    guarda_chuva_pairs = []
    os_pairs = []
    total_solicitacoes = 0

    for solicitacao in solicitacoes_prospeccao:
        if not user_participates_in_request(user, solicitacao):
            continue
        total_solicitacoes += 1
        onboarding_audit = prospeccao_onboarding_map.get(solicitacao.pk)
        if solicitacao.data_solicitacao and onboarding_audit:
            pair = (solicitacao.data_solicitacao, onboarding_audit.data_hora)
            prospeccao_pairs.append(pair)
            if solicitacao.guarda_chuva:
                guarda_chuva_pairs.append(pair)

    for solicitacao in solicitacoes_contratacao:
        if not user_participates_in_request(user, solicitacao):
            continue
        total_solicitacoes += 1
        onboarding_audit = contratacao_onboarding_map.get(solicitacao.pk)
        if solicitacao.data_solicitacao and onboarding_audit:
            pair = (solicitacao.data_solicitacao, onboarding_audit.data_hora)
            contratacao_pairs.append(pair)
            if solicitacao.guarda_chuva:
                guarda_chuva_pairs.append(pair)

    for solicitacao_os in os_queryset:
        if not user_participates_in_request(user, solicitacao_os):
            continue
        total_solicitacoes += 1
        audit = os_audit_map.get(solicitacao_os.pk)
        if solicitacao_os.criado_em and audit and is_request_concluded(solicitacao_os):
            os_pairs.append((solicitacao_os.criado_em, audit.data_hora))

    related_contracts = get_related_active_contracts_for_user(user, contratos_ativos)
    contract_totals = calculate_contract_payment_totals(related_contracts)

    bm_ids = list(
        BM.objects.filter(contrato__in=related_contracts).values_list("pk", flat=True)
    )
    content_type = ContentType.objects.get_for_model(BM)
    bm_audits = (
        RegistroAuditoria.objects.filter(
            content_type=content_type,
            object_id__in=bm_ids,
            usuario__isnull=False,
        )
        .select_related("usuario")
        .order_by("object_id", "data_hora")
    )
    audits_by_bm = {}
    for audit in bm_audits:
        audits_by_bm.setdefault(audit.object_id, []).append(audit)

    bm_approval_deltas = []
    related_bms = BM.objects.filter(pk__in=bm_ids)
    for bm in related_bms:
        audit_list = audits_by_bm.get(bm.pk, [])
        if not audit_list:
            continue
        start_audit = audit_list[0]

        for approval_dt in [bm.data_aprovacao_coordenador, bm.data_aprovacao_gerente, bm.data_aprovacao_diretor]:
            if not approval_dt:
                continue
            matching_audits = [
                audit
                for audit in audit_list
                if audit.usuario_id == user.pk
                and abs((audit.data_hora - approval_dt).total_seconds()) <= 300
            ]
            if not matching_audits:
                continue
            nearest_audit = min(
                matching_audits,
                key=lambda audit: abs((audit.data_hora - approval_dt).total_seconds()),
            )
            bm_approval_deltas.append((nearest_audit.data_hora - start_audit.data_hora).total_seconds() / 86400)
            break

    etapa_rows = [
        ("Prazo medio geral", average_days_from_pairs(prospeccao_pairs + contratacao_pairs + os_pairs)),
        ("Prazo medio prospeccao", average_days_from_pairs(prospeccao_pairs)),
        ("Prazo medio contratacao", average_days_from_pairs(contratacao_pairs)),
        ("Prazo medio OS", average_days_from_pairs(os_pairs)),
        ("Prazo medio guarda-chuva", average_days_from_pairs(guarda_chuva_pairs)),
    ]

    return {
        "usuario": user,
        "etapa_rows": etapa_rows,
        "tempo_medio_aprovacao_bm": round(sum(bm_approval_deltas) / len(bm_approval_deltas), 1) if bm_approval_deltas else None,
        "numero_solicitacoes": total_solicitacoes,
        "contratos_ativos_total": len(related_contracts),
        "valor_total_contratos_ativos": contract_totals["valor_total"],
        "valor_pago_contratos_ativos": contract_totals["valor_pago"],
        "valor_previsto_contratos_ativos": contract_totals["valor_previsto"],
    }


def get_responsible_groups_for_sla_item(objeto):
    if isinstance(objeto, SolicitacaoProspeccao):
        if objeto.status in ["Solicitação de prospecção", "Em análise", "Aprovada pelo suprimento", "Triagem realizada", "Fornecedor aprovado", "Planejamento do Contrato", SIGNED_FILES_PENDING_STATUS]:
            return {"suprimento"}
        if objeto.status == "Fornecedor selecionado":
            groups = set()
            if objeto.aprovacao_fornecedor_gerente == "pendente":
                groups.update(get_gerente_contrato_action_groups())
            if objeto.aprovacao_fornecedor_diretor == "pendente":
                groups.add("diretoria")
            return groups
        if objeto.status == "Aprovação Final":
            return get_gerente_contrato_action_groups()
        return set()

    if isinstance(objeto, SolicitacaoContrato):
        if objeto.status in ["Solicitação de contratação", "Em análise"]:
            if contract_request_supplier_rejected(objeto):
                lider = getattr(objeto, "lider_contrato", None)
                if lider and getattr(lider, "grupo", None):
                    return {lider.grupo}
                return {"lider_contrato", "gerente_lider"}
            groups = set()
            if objeto.aprovacao_fornecedor_gerente == "pendente":
                groups.update(get_gerente_contrato_action_groups())
            if objeto.aprovacao_fornecedor_diretor == "pendente":
                groups.add("diretoria")
            return groups
        if objeto.status in ["Fornecedor aprovado", "Planejamento do Contrato", SIGNED_FILES_PENDING_STATUS]:
            return {"suprimento"}
        if objeto.status == "Aprovação Final":
            return get_gerente_contrato_action_groups()
        return set()

    if isinstance(objeto, SolicitacaoOrdemServico):
        status_group_map = {
            "solicitacao_os": get_gerente_contrato_action_groups(),
            "pendente_gerente": get_gerente_contrato_action_groups(),
            "pendente_diretoria": {"diretoria"},
            "pendente_suprimento": {"suprimento"},
            "pendente_minuta_gerente": get_gerente_contrato_action_groups(),
        }
        return status_group_map.get(objeto.status, set())

    if isinstance(objeto, AditivoContratoTerceiro):
        if objeto.etapa_atual == "Aguardando Aprovacao da Solicitacao":
            groups = set()
            if objeto.status_gerente == "pendente":
                groups.update(get_gerente_contrato_action_groups())
            if objeto.status_diretoria == "pendente":
                groups.add("diretoria")
            return groups
        if objeto.etapa_atual == "Aguardando Minuta do Aditivo":
            return {"suprimento"}
        if objeto.etapa_atual == "Aguardando Aprovacao da Minuta":
            return get_gerente_contrato_action_groups()
        if objeto.etapa_atual == "Aguardando Documento Assinado":
            return {"suprimento"}
    if isinstance(objeto, BM):
        if bm_is_operationally_pending(objeto):
            return {"lider_contrato", "gerente_lider"} | get_gerente_contrato_action_groups()
        if objeto.aprovacao_pagamento == "pendente" and bm_has_operational_approval(objeto):
            return {"diretoria"}
    return set()


def get_responsible_users_for_sla_item(objeto):
    if not isinstance(objeto, BM):
        return None

    if bm_is_operationally_pending(objeto):
        users = []
        contrato = objeto.contrato
        lider = getattr(contrato, "referencia_lider_contrato", None) or contrato.lider_contrato
        if lider and lider.is_active:
            users.append(lider)

        gerente_contrato_qs = User.objects.filter(
            grupo__in=get_gerente_contrato_action_groups(),
            is_active=True,
        )
        users.extend(list(gerente_contrato_qs))

        gerente_lider_qs = User.objects.filter(grupo="gerente_lider", is_active=True)
        contrato_coordenador = getattr(contrato, "referencia_coordenador", None)
        contrato_coordenadores = getattr(contrato, "referencia_todos_coordenadores", []) or []
        if contrato_coordenador:
            gerente_lider_qs = gerente_lider_qs.filter(
                Q(centros__in=contrato_coordenador.centros.all())
                | Q(
                    centros__in=[
                        centro.id
                        for coordenador in contrato_coordenadores
                        for centro in coordenador.centros.all()
                    ]
                )
            ).distinct()
            users.extend(list(gerente_lider_qs))

        unique_users = []
        seen_ids = set()
        for user in users:
            if user and user.pk not in seen_ids:
                unique_users.append(user)
                seen_ids.add(user.pk)
        return unique_users

    if objeto.aprovacao_pagamento == "pendente" and bm_has_operational_approval(objeto):
        return list(User.objects.filter(grupo="diretoria", is_active=True))

    return []


def build_user_sla_responsibility_map(
    users,
    solicitacoes_prospeccao,
    solicitacoes_contratacao,
    os_queryset,
    aditivos_queryset,
    bms_queryset,
    prospeccao_audit_map,
    contratacao_audit_map,
    os_audit_map,
    bm_audit_map,
):
    users = list(users or [])
    users_by_group = defaultdict(list)
    user_map = {}
    for user in users:
        users_by_group[getattr(user, "grupo", None)].append(user)
        user_map[user.pk] = {
            "usuario": user,
            "summary": {
                "ativos_total": 0,
                "dentro_sla": 0,
                "em_alerta": 0,
                "vencidos": 0,
                "sem_configuracao": 0,
                "taxa_dentro_sla": 0.0,
            },
            "stage_groups": defaultdict(list),
        }

    def register_item(objeto, sla_display):
        if not sla_display:
            return
        direct_users = get_responsible_users_for_sla_item(objeto)
        if direct_users is not None:
            target_users = [user for user in direct_users if user and user.pk in user_map]
        else:
            responsible_groups = get_responsible_groups_for_sla_item(objeto)
            if not responsible_groups:
                return
            target_users = []
            for group in responsible_groups:
                target_users.extend(users_by_group.get(group, []))

        seen_target_ids = set()
        for user in target_users:
            if user.pk in seen_target_ids:
                continue
            seen_target_ids.add(user.pk)
            row = user_map[user.pk]
            summary = row["summary"]
            summary["ativos_total"] += 1
            sla_status = sla_display["sla_status"]
            if sla_status == "dentro":
                summary["dentro_sla"] += 1
            elif sla_status == "alerta":
                summary["em_alerta"] += 1
            elif sla_status == "vencido":
                summary["vencidos"] += 1
            else:
                summary["sem_configuracao"] += 1

            row["stage_groups"][
                (
                    sla_display["tipo_fluxo"],
                    sla_display["etapa"],
                    sla_display["prazo_dias_uteis"],
                )
            ].append(sla_display)

    for solicitacao in solicitacoes_prospeccao:
        register_item(
            solicitacao,
            build_request_sla_display(
                solicitacao,
                prospeccao_audit_map=prospeccao_audit_map,
            ),
        )
    for solicitacao in solicitacoes_contratacao:
        register_item(
            solicitacao,
            build_request_sla_display(
                solicitacao,
                contratacao_audit_map=contratacao_audit_map,
            ),
        )
    for solicitacao_os in os_queryset:
        register_item(
            solicitacao_os,
            build_request_sla_display(
                solicitacao_os,
                os_audit_map=os_audit_map,
            ),
        )
    for aditivo in aditivos_queryset:
        register_item(aditivo, build_request_sla_display(aditivo))
    for bm in bms_queryset:
        register_item(
            bm,
            build_request_sla_display(
                bm,
                bm_audit_map=bm_audit_map,
            ),
        )

    for row in user_map.values():
        considered = row["summary"]["ativos_total"] - row["summary"]["sem_configuracao"]
        if considered > 0:
            row["summary"]["taxa_dentro_sla"] = round((row["summary"]["dentro_sla"] / considered) * 100, 1)

        stage_rows = []
        for (tipo_fluxo, etapa, prazo), entries in row["stage_groups"].items():
            stage_rows.append(
                {
                    "tipo_fluxo": tipo_fluxo,
                    "fluxo_label": get_sla_flow_label(tipo_fluxo),
                    "etapa": etapa,
                    "owner_label": ", ".join(sorted({entry.get("owner_label") for entry in entries if entry.get("owner_label")})) or "-",
                    "prazo_dias_uteis": prazo,
                    "itens_ativos": len(entries),
                    "dentro_sla": sum(1 for entry in entries if entry["sla_status"] == "dentro"),
                    "em_alerta": sum(1 for entry in entries if entry["sla_status"] == "alerta"),
                    "vencidos": sum(1 for entry in entries if entry["sla_status"] == "vencido"),
                    "media_dias_decorridos": round(
                        sum(entry["dias_uteis_decorridos"] for entry in entries) / len(entries), 1
                    ) if entries else None,
                }
            )
        row["stage_rows"] = sorted(stage_rows, key=lambda item: (item["fluxo_label"].lower(), item["etapa"].lower()))

    return user_map


def filter_records_with_date_and_audit(records, audit_map, date_attr):
    filtered_records = []
    for record in records:
        if not getattr(record, date_attr, None):
            continue
        if record.pk not in audit_map:
            continue
        filtered_records.append(record)
    return filtered_records


def build_os_average_pairs(os_records, os_audit_map):
    pairs = []
    for solicitacao_os in os_records:
        if not solicitacao_os.criado_em:
            continue
        if solicitacao_os.pk not in os_audit_map:
            continue
        if not is_request_concluded(solicitacao_os):
            continue
        pairs.append((solicitacao_os.criado_em, os_audit_map[solicitacao_os.pk].data_hora))
    return pairs


@login_required
def guia_permissoes(request):
    current_group = getattr(request.user, "grupo", None)
    current_group_guide = GROUP_GUIDE.get(current_group)
    can_view_all_groups = current_group == "suprimento"
    current_group_item = None
    all_group_items = []

    for key, label in User.GRUPOS_CHOICES:
        guide = GROUP_GUIDE.get(key)
        if not guide:
            continue

        item = {
            "key": key,
            "label": label,
            "guide": guide,
            "is_current": key == current_group,
        }

        if key == current_group:
            current_group_item = item

        if can_view_all_groups:
            all_group_items.append(item)

    return render(
        request,
        "gestao_contratos/guia_permissoes.html",
        {
            "current_group": current_group,
            "current_group_guide": current_group_guide,
            "current_group_item": current_group_item,
            "can_view_all_groups": can_view_all_groups,
            "group_guides": all_group_items,
        },
    )


@login_required
@reuse_sla_configuration
def indicadores_suprimento(request):
    if getattr(request.user, "grupo", None) != "suprimento":
        messages.error(request, "Voce nao tem permissao para acessar os indicadores de suprimento.")
        return redirect("home")

    solicitacoes_prospeccao = SolicitacaoProspeccao.objects.select_related(
        "contrato",
        "fornecedor_escolhido",
    )
    solicitacoes_contratacao = SolicitacaoContrato.objects.select_related(
        "contrato",
        "fornecedor_escolhido",
    )
    contratos_fornecedor = list(
        ContratoTerceiros.objects.select_related(
            "cod_projeto",
            "empresa_terceira",
            "prospeccao",
            "solicitacao",
        )
    )

    prospeccoes_onboarding = list(solicitacoes_prospeccao.filter(status="Onboarding"))
    contratacoes_onboarding = list(solicitacoes_contratacao.filter(status="Onboarding"))
    prospeccao_audit_map = build_latest_audit_map(
        SolicitacaoProspeccao,
        list(solicitacoes_prospeccao.values_list("pk", flat=True)),
    )
    contratacao_audit_map = build_latest_audit_map(
        SolicitacaoContrato,
        list(solicitacoes_contratacao.values_list("pk", flat=True)),
    )
    os_queryset = SolicitacaoOrdemServico.objects.all()
    aditivos_queryset = AditivoContratoTerceiro.objects.select_related("contrato", "solicitado_por")
    os_audit_map = build_latest_audit_map(
        SolicitacaoOrdemServico,
        list(os_queryset.values_list("pk", flat=True)),
    )
    prospeccao_onboarding_map = build_latest_audit_map(
        SolicitacaoProspeccao,
        [solicitacao.pk for solicitacao in prospeccoes_onboarding],
    )
    contratacao_onboarding_map = build_latest_audit_map(
        SolicitacaoContrato,
        [solicitacao.pk for solicitacao in contratacoes_onboarding],
    )

    prospeccao_pairs = []
    contratacao_pairs = []
    latest_completed = []

    for contrato in contratos_fornecedor:
        if contrato.prospeccao and contrato.prospeccao.data_solicitacao:
            onboarding_audit = prospeccao_onboarding_map.get(contrato.prospeccao.pk)
            if onboarding_audit:
                prospeccao_pairs.append((contrato.prospeccao.data_solicitacao, onboarding_audit.data_hora))
                latest_completed.append(
                    {
                        "tipo": "Prospeccao",
                        "solicitacao_id": contrato.prospeccao.pk,
                        "projeto": str(contrato.cod_projeto) if contrato.cod_projeto else "-",
                        "fornecedor": str(contrato.empresa_terceira),
                        "dias": round((onboarding_audit.data_hora - contrato.prospeccao.data_solicitacao).total_seconds() / 86400, 1),
                        "concluido_em": onboarding_audit.data_hora,
                    }
                )

        if contrato.solicitacao and contrato.solicitacao.data_solicitacao:
            onboarding_audit = contratacao_onboarding_map.get(contrato.solicitacao.pk)
            if onboarding_audit:
                contratacao_pairs.append((contrato.solicitacao.data_solicitacao, onboarding_audit.data_hora))
                latest_completed.append(
                    {
                        "tipo": "Contratacao",
                        "solicitacao_id": contrato.solicitacao.pk,
                        "projeto": str(contrato.cod_projeto) if contrato.cod_projeto else "-",
                        "fornecedor": str(contrato.empresa_terceira),
                        "dias": round((onboarding_audit.data_hora - contrato.solicitacao.data_solicitacao).total_seconds() / 86400, 1),
                        "concluido_em": onboarding_audit.data_hora,
                    }
                )

    media_prazo_prospeccao = average_days_from_pairs(prospeccao_pairs)
    media_prazo_contratacao = average_days_from_pairs(contratacao_pairs)
    media_prazo_geral = average_days_from_pairs(prospeccao_pairs + contratacao_pairs)

    backlog_status_excluded = ["Onboarding", "Reprovada pelo suprimento"]
    backlog_prospeccao = solicitacoes_prospeccao.operacionais().exclude(status__in=backlog_status_excluded)
    backlog_contratacao = solicitacoes_contratacao.operacionais().exclude(status__in=backlog_status_excluded)
    backlog_os = SolicitacaoOrdemServico.objects.operacionais().exclude(status__in=["aprovada", "reprovada", "finalizada"])
    backlog_guarda_chuva = backlog_prospeccao.filter(guarda_chuva=True).count() + backlog_contratacao.filter(guarda_chuva=True).count()
    backlog_total = backlog_prospeccao.count() + backlog_contratacao.count() + backlog_os.count()

    guarda_chuva_pairs = []
    for solicitacao in prospeccoes_onboarding:
        if solicitacao.guarda_chuva:
            onboarding_audit = prospeccao_onboarding_map.get(solicitacao.pk)
            if onboarding_audit and solicitacao.data_solicitacao:
                guarda_chuva_pairs.append((solicitacao.data_solicitacao, onboarding_audit.data_hora))
    for solicitacao in contratacoes_onboarding:
        if solicitacao.guarda_chuva:
            onboarding_audit = contratacao_onboarding_map.get(solicitacao.pk)
            if onboarding_audit and solicitacao.data_solicitacao:
                guarda_chuva_pairs.append((solicitacao.data_solicitacao, onboarding_audit.data_hora))

    media_prazo_guarda_chuva = average_days_from_pairs(guarda_chuva_pairs)
    media_prazo_os = average_days_from_pairs(
        build_os_average_pairs(list(backlog_os), os_audit_map)
    )

    retrabalho_prospeccao, retrabalho_contratacao = build_supply_retrabalho_queryset()
    total_solicitacoes = solicitacoes_prospeccao.count() + solicitacoes_contratacao.count()
    total_retrabalho = retrabalho_prospeccao.count() + retrabalho_contratacao.count()
    percentual_retrabalho = round((total_retrabalho / total_solicitacoes) * 100, 1) if total_solicitacoes else 0.0

    contratos_ativos_qs = ContratoTerceiros.objects.filter(status="ativo")
    contratos_ativos_list = list(contratos_ativos_qs)
    contract_totals = calculate_contract_payment_totals(contratos_ativos_list)
    valor_total_contratos_ativos = contract_totals["valor_total"]
    valor_pago_contratos_ativos = contract_totals["valor_pago"]
    valor_previsto_contratos_ativos = contract_totals["valor_previsto"]
    hoje = timezone.localdate()
    execucao_anual_contratos = calculate_annual_contract_execution_totals(
        contratos_ativos_list,
        hoje.year,
    )

    eventos_sem_nf_count = Evento.objects.filter(
        boletins_medicao__in=BM.objects.filter(
            bm_operational_approval_query(),
            aprovacao_pagamento="aprovado",
        ),
        nota_fiscal__isnull=True,
    ).distinct().count()

    eventos_atrasados_count = Evento.objects.filter(contrato_terceiro__in=contratos_ativos_qs).filter(
        Q(com_atraso=True)
        | Q(realizado=False, data_prevista__lt=hoje)
    ).distinct().count()

    bms = list(BM.objects.all())
    bm_audit_map = build_latest_audit_map(BM, [bm.pk for bm in bms])
    bms_pendentes_operacionais = sum(1 for bm in bms if bm_is_operationally_pending(bm))
    bms_pendentes_diretoria = sum(
        1
        for bm in bms
        if bm.aprovacao_pagamento == "pendente" and bm_has_operational_approval(bm)
    )
    bms_pendentes_total = bms_pendentes_operacionais + bms_pendentes_diretoria

    prospeccao_status_records = filter_records_with_date_and_audit(
        list(solicitacoes_prospeccao),
        prospeccao_audit_map,
        "data_solicitacao",
    )
    contratacao_status_records = filter_records_with_date_and_audit(
        list(solicitacoes_contratacao),
        contratacao_audit_map,
        "data_solicitacao",
    )
    os_status_records = filter_records_with_date_and_audit(
        list(backlog_os),
        os_audit_map,
        "criado_em",
    )

    prospeccao_status_rows = sorted(Counter(record.status for record in prospeccao_status_records).items(), key=lambda item: (-item[1], item[0]))
    contratacao_status_rows = sorted(Counter(record.status for record in contratacao_status_records).items(), key=lambda item: (-item[1], item[0]))
    guarda_chuva_status_counter = Counter()
    for record in prospeccao_status_records:
        if record.guarda_chuva:
            guarda_chuva_status_counter[record.status] += 1
    for record in contratacao_status_records:
        if record.guarda_chuva:
            guarda_chuva_status_counter[record.status] += 1
    guarda_chuva_status_rows = sorted(guarda_chuva_status_counter.items(), key=lambda item: (-item[1], item[0]))
    os_status_rows = sorted(Counter(record.status for record in os_status_records).items(), key=lambda item: (-item[1], item[0]))
    user_indicator_rows = build_supply_user_indicator_rows(
        solicitacoes_prospeccao,
        solicitacoes_contratacao,
        prospeccao_onboarding_map,
        contratacao_onboarding_map,
    )
    user_options = build_supply_user_options(
        list(solicitacoes_prospeccao),
        list(solicitacoes_contratacao),
        list(os_queryset),
        contratos_ativos_list,
    )
    indicator_users = list(
        User.objects.filter(pk__in=[item["id"] for item in user_options])
    )
    user_sla_map = build_user_sla_responsibility_map(
        indicator_users,
        list(solicitacoes_prospeccao),
        list(solicitacoes_contratacao),
        list(os_queryset),
        list(aditivos_queryset),
        bms,
        prospeccao_audit_map,
        contratacao_audit_map,
        os_audit_map,
        bm_audit_map,
    )
    selected_user_id = request.GET.get("usuario")
    selected_user = None
    if selected_user_id:
        try:
            selected_user_id = int(selected_user_id)
        except (TypeError, ValueError):
            selected_user_id = None
        if selected_user_id:
            selected_user = User.objects.filter(pk=selected_user_id).first()
    sla_dashboard = build_sla_dashboard(
        list(solicitacoes_prospeccao),
        list(solicitacoes_contratacao),
        list(os_queryset),
        list(aditivos_queryset),
        bms,
        prospeccao_audit_map,
        contratacao_audit_map,
        os_audit_map,
        bm_audit_map,
    )

    user_indicator_rows_map = {row["usuario_id"]: row for row in user_indicator_rows}
    merged_user_indicator_rows = []
    for item in user_options:
        row = user_indicator_rows_map.get(
            item["id"],
            {
                "usuario_id": item["id"],
                "usuario_nome": item["nome"],
                "grupo": item["grupo"],
                "papeis": "",
                "solicitacoes_vinculadas": 0,
                "em_aberto": 0,
                "concluidas": 0,
                "retrabalho": 0,
                "media_prazo": None,
            },
        )
        sla_summary = user_sla_map.get(item["id"], {}).get(
            "summary",
            {
                "ativos_total": 0,
                "dentro_sla": 0,
                "em_alerta": 0,
                "vencidos": 0,
                "sem_configuracao": 0,
                "taxa_dentro_sla": 0.0,
            },
        )
        merged_row = dict(row)
        merged_row.update(
            {
                "sla_ativos": sla_summary["ativos_total"],
                "sla_alerta": sla_summary["em_alerta"],
                "sla_vencidos": sla_summary["vencidos"],
                "sla_taxa_dentro": sla_summary["taxa_dentro_sla"],
            }
        )
        merged_user_indicator_rows.append(merged_row)

    merged_user_indicator_rows.sort(
        key=lambda item: (
            -item["sla_vencidos"],
            -item["sla_ativos"],
            -item["em_aberto"],
            item["usuario_nome"].lower(),
        )
    )

    if selected_user is None and merged_user_indicator_rows:
        selected_user = User.objects.filter(pk=merged_user_indicator_rows[0]["usuario_id"]).first()

    selected_user_metrics = build_selected_user_supply_metrics(
        selected_user,
        list(solicitacoes_prospeccao),
        list(solicitacoes_contratacao),
        list(os_queryset),
        prospeccao_onboarding_map,
        contratacao_onboarding_map,
        os_audit_map,
        contratos_ativos_list,
    )
    if selected_user_metrics:
        selected_user_metrics["sla_summary"] = user_sla_map.get(selected_user.pk, {}).get(
            "summary",
            {
                "ativos_total": 0,
                "dentro_sla": 0,
                "em_alerta": 0,
                "vencidos": 0,
                "sem_configuracao": 0,
                "taxa_dentro_sla": 0.0,
            },
        )
        selected_user_metrics["sla_stage_rows"] = user_sla_map.get(selected_user.pk, {}).get("stage_rows", [])

    total_contratos_gerados = len(latest_completed)
    latest_completed = sorted(latest_completed, key=lambda item: item["concluido_em"], reverse=True)[:10]

    context = {
        "media_prazo_geral": media_prazo_geral,
        "media_prazo_prospeccao": media_prazo_prospeccao,
        "media_prazo_contratacao": media_prazo_contratacao,
        "total_solicitacoes_prospeccao": len(prospeccao_status_records),
        "total_solicitacoes_contratacao": len(contratacao_status_records),
        "total_solicitacoes_os": len(os_status_records),
        "backlog_total": backlog_total,
        "backlog_os_total": backlog_os.count(),
        "backlog_guarda_chuva_total": backlog_guarda_chuva,
        "media_prazo_os": media_prazo_os,
        "media_prazo_guarda_chuva": media_prazo_guarda_chuva,
        "total_retrabalho": total_retrabalho,
        "percentual_retrabalho": percentual_retrabalho,
        "valor_total_contratos_ativos": valor_total_contratos_ativos,
        "valor_pago_contratos_ativos": valor_pago_contratos_ativos,
        "valor_previsto_contratos_ativos": valor_previsto_contratos_ativos,
        "ano_execucao_contratos": execucao_anual_contratos["ano"],
        "valor_planejado_contratos_ano": execucao_anual_contratos["valor_planejado"],
        "valor_executado_contratos_ano": execucao_anual_contratos["valor_executado"],
        "percentual_executado_contratos_ano": execucao_anual_contratos["percentual_executado"],
        "contratos_ativos_total": contratos_ativos_qs.count(),
        "contratos_gerados_total": total_contratos_gerados,
        "eventos_atrasados_count": eventos_atrasados_count,
        "eventos_sem_nf_count": eventos_sem_nf_count,
        "bms_pendentes_operacionais": bms_pendentes_operacionais,
        "bms_pendentes_diretoria": bms_pendentes_diretoria,
        "bms_pendentes_total": bms_pendentes_total,
        "prospeccao_status_rows": prospeccao_status_rows,
        "contratacao_status_rows": contratacao_status_rows,
        "guarda_chuva_status_rows": guarda_chuva_status_rows,
        "os_status_rows": os_status_rows,
        "user_indicator_rows": merged_user_indicator_rows,
        "user_options": user_options,
        "selected_user": selected_user,
        "selected_user_metrics": selected_user_metrics,
        "sla_summary": sla_dashboard["summary"],
        "sla_stage_rows": sla_dashboard["stage_rows"],
        "sla_stage_mapping_rows": sla_dashboard["stage_mapping_rows"],
        "latest_completed": latest_completed,
        "total_solicitacoes_guarda_chuva": guarda_chuva_status_counter.total() if hasattr(guarda_chuva_status_counter, "total") else sum(guarda_chuva_status_counter.values()),
    }
    return render(request, "gestao_contratos/indicadores_suprimento.html", context)


def get_week_ranges(reference_date):
    current_week_start = reference_date - timedelta(days=reference_date.weekday())
    current_week_end = current_week_start + timedelta(days=6)
    previous_week_start = current_week_start - timedelta(days=7)
    previous_week_end = current_week_start - timedelta(days=1)
    next_week_start = current_week_start + timedelta(days=7)
    next_week_end = current_week_start + timedelta(days=13)
    return {
        "previous_week_start": previous_week_start,
        "previous_week_end": previous_week_end,
        "current_week_start": current_week_start,
        "current_week_end": current_week_end,
        "next_week_start": next_week_start,
        "next_week_end": next_week_end,
    }


def is_request_concluded(solicitacao):
    if isinstance(solicitacao, SolicitacaoProspeccao):
        return hasattr(solicitacao, "contratoterceiros") or solicitacao.status == "Onboarding"
    if isinstance(solicitacao, SolicitacaoContrato):
        return hasattr(solicitacao, "contratoterceiros") or solicitacao.status == "Onboarding"
    if isinstance(solicitacao, SolicitacaoOrdemServico):
        return solicitacao.status in ["aprovada", "reprovada", "finalizada"] or hasattr(solicitacao, "os")
    return False


def format_request_line(tipo, solicitacao):
    titulo = getattr(solicitacao, "titulo", None) or getattr(solicitacao, "contrato", None) or getattr(solicitacao, "descricao", None) or "-"
    return f"- {tipo} #{solicitacao.id}: {titulo} | status: {solicitacao.status}"


def br_date(value):
    return value.strftime("%d/%m/%Y") if value else "-"


def render_empty(message):
    return f"""
        <tr>
            <td colspan="4" style="padding:12px;color:#777;text-align:center;">
                {escape(message)}
            </td>
        </tr>
    """


def render_section(title, rows):
    return f"""
        <h2 style="font-size:18px;margin:28px 0 12px;color:#0f172a;">
            {escape(title)}
        </h2>

        <table width="100%" cellpadding="0" cellspacing="0"
            style="border-collapse:collapse;border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;margin-bottom:18px;">
            <thead>
                <tr style="background:#f1f5f9;">
                    <th align="left" style="padding:10px;border-bottom:1px solid #e2e8f0;">Tipo / ID</th>
                    <th align="left" style="padding:10px;border-bottom:1px solid #e2e8f0;">Descrição</th>
                    <th align="left" style="padding:10px;border-bottom:1px solid #e2e8f0;">Fornecedor / Info</th>
                    <th align="left" style="padding:10px;border-bottom:1px solid #e2e8f0;">Data / Status</th>
                </tr>
            </thead>
            <tbody>
                {rows}
            </tbody>
        </table>
    """

def build_weekly_supply_report(user):
    today = timezone.localdate()
    weeks = get_week_ranges(today)
    excluded_supply_rejected_statuses = ["Reprovada pelo suprimento"]

    previous_week_requests = []

    for tipo, queryset in [
        (
            "Prospecção",
            SolicitacaoProspeccao.objects.filter(
                data_solicitacao__date__range=(
                    weeks["previous_week_start"],
                    weeks["previous_week_end"],
                )
            ).exclude(status__in=excluded_supply_rejected_statuses).order_by("data_solicitacao"),
        ),
        (
            "Contratação",
            SolicitacaoContrato.objects.filter(
                data_solicitacao__date__range=(
                    weeks["previous_week_start"],
                    weeks["previous_week_end"],
                )
            ).exclude(status__in=excluded_supply_rejected_statuses).order_by("data_solicitacao"),
        ),
        (
            "Ordem de Serviço",
            SolicitacaoOrdemServico.objects.filter(
                criado_em__date__range=(
                    weeks["previous_week_start"],
                    weeks["previous_week_end"],
                )
            ).order_by("criado_em"),
        ),
    ]:
        for solicitacao in queryset:
            previous_week_requests.append((tipo, solicitacao))

    concluded_requests = [
        (tipo, s) for tipo, s in previous_week_requests if is_request_concluded(s)
    ]

    pending_requests = [
        (tipo, s) for tipo, s in previous_week_requests
        if not is_request_concluded(s) and not s.arquivada and not s.cancelada
    ]

    all_pending_requests = []

    for tipo, queryset in [
        (
            "Prospecção",
            SolicitacaoProspeccao.objects.operacionais().exclude(
                status__in=excluded_supply_rejected_statuses
            ).order_by("data_solicitacao"),
        ),
        (
            "Contratação",
            SolicitacaoContrato.objects.operacionais().exclude(
                status__in=excluded_supply_rejected_statuses
            ).order_by("data_solicitacao"),
        ),
        (
            "Ordem de Serviço",
            SolicitacaoOrdemServico.objects.operacionais().order_by("criado_em"),
        ),
    ]:
        for solicitacao in queryset:
            if not is_request_concluded(solicitacao):
                all_pending_requests.append((tipo, solicitacao))

    contratos_finalizados = ContratoTerceiros.objects.filter(
        status="encerrado",
        data_fim__range=(
            weeks["previous_week_start"],
            weeks["previous_week_end"],
        ),
    ).order_by("data_fim")

    eventos_previstos_semana_anterior = Evento.objects.filter(
        data_prevista__range=(
            weeks["previous_week_start"],
            weeks["previous_week_end"],
        )
    ).order_by("data_prevista")

    eventos_entregues_semana_anterior = Evento.objects.filter(
        data_entrega__range=(
            weeks["previous_week_start"],
            weeks["previous_week_end"],
        )
    ).order_by("data_entrega")

    eventos_previstos_semana_atual = eventos_operacionais().filter(
        data_prevista__range=(
            weeks["current_week_start"],
            weeks["current_week_end"],
        )
    ).order_by("data_prevista")

    contratos_previstos_semana_atual = ContratoTerceiros.objects.filter(
        data_fim__range=(
            weeks["current_week_start"],
            weeks["current_week_end"],
        ),
    ).exclude(status="encerrado").order_by("data_fim")

    eventos_previstos_proxima_semana = eventos_operacionais().filter(
        data_prevista__range=(
            weeks["next_week_start"],
            weeks["next_week_end"],
        )
    ).order_by("data_prevista")

    contratos_previstos_proxima_semana = ContratoTerceiros.objects.filter(
        data_fim__range=(
            weeks["next_week_start"],
            weeks["next_week_end"],
        ),
    ).exclude(status="encerrado").order_by("data_fim")

    eventos_previstos_nao_entregues = eventos_operacionais().filter(
        data_prevista__lt=today,
    ).filter(
        Q(realizado=False) | Q(data_entrega__isnull=True)
    ).order_by("data_prevista")

    contratos_atrasados_nao_encerrados = ContratoTerceiros.objects.filter(
        data_fim__lt=today,
    ).exclude(status="encerrado").order_by("data_fim")

    def br_date(value):
        return value.strftime("%d/%m/%Y") if value else "-"

    def render_empty(message, colspan=4):
        return f"""
            <tr>
                <td colspan="{colspan}" style="padding:14px;color:#64748b;text-align:center;border-bottom:1px solid #e2e8f0;">
                    {escape(message)}
                </td>
            </tr>
        """

    def render_table(headers, rows):
        header_html = "".join(
            f"""
            <th align="left" style="padding:10px;background:#f1f5f9;border-bottom:1px solid #e2e8f0;color:#334155;font-size:13px;">
                {escape(header)}
            </th>
            """
            for header in headers
        )

        return f"""
            <table width="100%" cellpadding="0" cellspacing="0"
                style="border-collapse:collapse;border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;margin-top:10px;margin-bottom:18px;">
                <thead>
                    <tr>{header_html}</tr>
                </thead>
                <tbody>
                    {rows}
                </tbody>
            </table>
        """

    def render_period_block(title, period, content, bg_color="#ffffff", border_color="#0f766e"):
        return f"""
            <div style="background:{bg_color};border:1px solid #e2e8f0;border-left:6px solid {border_color};border-radius:14px;padding:22px;margin-bottom:28px;">
                <h2 style="margin:0;color:#0f172a;font-size:22px;">
                    {escape(title)}
                </h2>

                <p style="margin:6px 0 20px;color:#64748b;font-size:14px;">
                    Período: {period}
                </p>

                {content}
            </div>
        """

    def render_summary_cards(items):
        cards = ""

        for label, value, color in items:
            cards += f"""
                <td style="padding:8px;">
                    <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;padding:14px;text-align:center;">
                        <div style="font-size:26px;font-weight:bold;color:{color};">
                            {value}
                        </div>
                        <div style="font-size:13px;color:#475569;">
                            {escape(label)}
                        </div>
                    </div>
                </td>
            """

        return f"""
            <table width="100%" cellpadding="0" cellspacing="0" style="margin-bottom:20px;">
                <tr>{cards}</tr>
            </table>
        """

    def request_rows(requests, include_current_status=False):
        if not requests:
            colspan = 5 if include_current_status else 4
            return render_empty("Nenhum registro encontrado.", colspan=colspan)

        rows = ""

        for tipo, solicitacao in requests:
            status = "Concluída" if is_request_concluded(solicitacao) else "Pendente"
            current_status = getattr(solicitacao, "status", "-")
            current_status_cell = ""

            if include_current_status:
                current_status_cell = (
                    '<td style="padding:10px;border-bottom:1px solid #e2e8f0;">'
                    f"{escape(str(current_status))}"
                    "</td>"
                )

            rows += f"""
                <tr>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">{escape(tipo)}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">#{solicitacao.id}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">{escape(str(solicitacao))}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">{escape(status)}</td>
                    {current_status_cell}
                </tr>
            """

        return rows

    def contract_rows(contratos):
        if not contratos.exists():
            return render_empty("Nenhum contrato finalizado no período.")

        rows = ""

        for contrato in contratos:
            rows += f"""
                <tr>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">#{contrato.id}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">{escape(str(contrato))}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">{br_date(contrato.data_fim)}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">Encerrado</td>
                </tr>
            """

        return rows

    def event_rows(eventos, field_name):
        if not eventos.exists():
            return render_empty("Nenhum evento encontrado.")

        rows = ""

        for evento in eventos:
            data_valor = getattr(evento, field_name)
            fornecedor = (
                evento.empresa_terceira
                or getattr(evento.contrato_terceiro, "empresa_terceira", None)
                or "-"
            )

            rows += f"""
                <tr>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">#{evento.id}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">{escape(evento.descricao or "-")}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">{escape(str(fornecedor))}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">{br_date(data_valor)}</td>
                </tr>
            """

        return rows

    def overdue_event_rows(eventos):
        if not eventos.exists():
            return render_empty("Nenhum evento pendente de entrega encontrado.", colspan=5)

        rows = ""

        for evento in eventos:
            fornecedor = (
                evento.empresa_terceira
                or getattr(evento.contrato_terceiro, "empresa_terceira", None)
                or "-"
            )

            rows += f"""
                <tr>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">#{evento.id}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">{escape(evento.descricao or "-")}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">{escape(str(fornecedor))}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">{br_date(evento.data_prevista)}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">Não entregue</td>
                </tr>
            """

        return rows

    def overdue_contract_rows(contratos):
        if not contratos.exists():
            return render_empty("Nenhum contrato em atraso encontrado.")

        rows = ""

        for contrato in contratos:
            rows += f"""
                <tr>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">#{contrato.id}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">{escape(str(contrato))}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">{br_date(contrato.data_fim)}</td>
                    <td style="padding:10px;border-bottom:1px solid #e2e8f0;">{escape(contrato.get_status_display())}</td>
                </tr>
            """

        return rows

    def render_section(title, table_html):
        return f"""
            <h3 style="font-size:16px;margin:22px 0 8px;color:#0f172a;">
                {escape(title)}
            </h3>
            {table_html}
        """

    user_name = user.get_full_name() or user.username

    previous_week_period = (
        f'{br_date(weeks["previous_week_start"])} a '
        f'{br_date(weeks["previous_week_end"])}'
    )

    current_week_period = (
        f'{br_date(weeks["current_week_start"])} a '
        f'{br_date(weeks["current_week_end"])}'
    )

    next_week_period = (
        f'{br_date(weeks["next_week_start"])} a '
        f'{br_date(weeks["next_week_end"])}'
    )

    general_pending_period = f"Posição consolidada até {br_date(today)}"

    previous_week_content = f"""
        {render_summary_cards([
            ("Solicitações criadas", len(previous_week_requests), "#0f766e"),
            ("Concluídas", len(concluded_requests), "#15803d"),
            ("Pendentes", len(pending_requests), "#b45309"),
            ("Contratos finalizados", contratos_finalizados.count(), "#334155"),
            ("Eventos previstos", eventos_previstos_semana_anterior.count(), "#2563eb"),
            ("Eventos entregues", eventos_entregues_semana_anterior.count(), "#7c3aed"),
        ])}

        {render_section(
            "Solicitações criadas",
            render_table(
                ["Tipo", "ID", "Descrição", "Status"],
                request_rows(previous_week_requests),
            ),
        )}

        {render_section(
            "Solicitações concluídas",
            render_table(
                ["Tipo", "ID", "Descrição", "Status"],
                request_rows(concluded_requests),
            ),
        )}

        {render_section(
            "Solicitações não concluídas",
            render_table(
                ["Tipo", "ID", "Descrição", "Status"],
                request_rows(pending_requests),
            ),
        )}

        {render_section(
            "Contratos finalizados",
            render_table(
                ["ID", "Contrato", "Data de encerramento", "Status"],
                contract_rows(contratos_finalizados),
            ),
        )}

        {render_section(
            "Eventos previstos para entrega",
            render_table(
                ["ID", "Descrição", "Fornecedor", "Data prevista"],
                event_rows(eventos_previstos_semana_anterior, "data_prevista"),
            ),
        )}

        {render_section(
            "Eventos efetivamente entregues",
            render_table(
                ["ID", "Descrição", "Fornecedor", "Data de entrega"],
                event_rows(eventos_entregues_semana_anterior, "data_entrega"),
            ),
        )}
    """

    current_week_content = f"""
        {render_summary_cards([
            ("Eventos previstos para entrega", eventos_previstos_semana_atual.count(), "#2563eb"),
            ("Contratos previstos para finalizar", contratos_previstos_semana_atual.count(), "#b45309"),
        ])}

        {render_section(
            "Eventos previstos para entrega na semana atual",
            render_table(
                ["ID", "Descrição", "Fornecedor", "Data prevista"],
                event_rows(eventos_previstos_semana_atual, "data_prevista"),
            ),
        )}

        {render_section(
            "Contratos previstos para finalizar na semana atual",
            render_table(
                ["ID", "Contrato", "Data prevista de finalização", "Status"],
                contract_rows(contratos_previstos_semana_atual),
            ),
        )}
    """

    next_week_content = f"""
        {render_summary_cards([
            ("Eventos previstos para entrega", eventos_previstos_proxima_semana.count(), "#2563eb"),
            ("Contratos previstos para finalizar", contratos_previstos_proxima_semana.count(), "#b45309"),
        ])}

        {render_section(
            "Eventos previstos para entrega na próxima semana",
            render_table(
                ["ID", "Descrição", "Fornecedor", "Data prevista"],
                event_rows(eventos_previstos_proxima_semana, "data_prevista"),
            ),
        )}

        {render_section(
            "Contratos previstos para finalizar na próxima semana",
            render_table(
                ["ID", "Contrato", "Data prevista de finalização", "Status"],
                contract_rows(contratos_previstos_proxima_semana),
            ),
        )}
    """

    general_pending_content = f"""
        {render_summary_cards([
            ("Solicitações pendentes", len(all_pending_requests), "#b45309"),
            ("Eventos previstos não entregues", eventos_previstos_nao_entregues.count(), "#dc2626"),
            ("Contratos em atraso", contratos_atrasados_nao_encerrados.count(), "#7c2d12"),
        ])}

        {render_section(
            "Todas as solicitações pendentes",
            render_table(
                ["Tipo", "ID", "Descrição", "Situação", "Status atual"],
                request_rows(all_pending_requests, include_current_status=True),
            ),
        )}

        {render_section(
            "Eventos previstos que não foram entregues",
            render_table(
                ["ID", "Descrição", "Fornecedor", "Data prevista", "Situação"],
                overdue_event_rows(eventos_previstos_nao_entregues),
            ),
        )}

        {render_section(
            "Contratos com data fim vencida e ainda não encerrados",
            render_table(
                ["ID", "Contrato", "Data fim", "Status atual"],
                overdue_contract_rows(contratos_atrasados_nao_encerrados),
            ),
        )}
    """

    html = f"""
    <div style="margin:0;padding:0;background:#f4f6f8;font-family:Arial,Helvetica,sans-serif;color:#263238;">
        <div style="max-width:960px;margin:0 auto;padding:24px;">

            <div style="background:#0f766e;color:#fff;padding:28px;border-radius:14px 14px 0 0;">
                <h1 style="margin:0;font-size:26px;">Report Semanal de Suprimentos</h1>
                <p style="margin:8px 0 0;font-size:15px;">
                    Olá, {escape(user_name)}. Segue o resumo semanal organizado por período.
                </p>
            </div>

            <div style="background:#ffffff;padding:24px;border-radius:0 0 14px 14px;box-shadow:0 4px 18px rgba(0,0,0,.08);">

                {render_period_block(
                    "Semana anterior",
                    previous_week_period,
                    previous_week_content,
                    "#ffffff",
                    "#0f766e",
                )}

                {render_period_block(
                    "Semana atual",
                    current_week_period,
                    current_week_content,
                    "#ffffff",
                    "#2563eb",
                )}

                {render_period_block(
                    "Próxima semana",
                    next_week_period,
                    next_week_content,
                    "#ffffff",
                    "#7c3aed",
                )}

                {render_period_block(
                    "Pendências gerais",
                    general_pending_period,
                    general_pending_content,
                    "#ffffff",
                    "#b45309",
                )}

                <p style="font-size:12px;color:#94a3b8;margin-top:32px;text-align:center;">
                    Este é um e-mail automático. Por favor, não responda diretamente.
                </p>

            </div>
        </div>
    </div>
    """

    return html


def can_user_manage_supplier_choice(user, solicitacao):
    if user.grupo == "lider_contrato":
        return user == solicitacao.lider_contrato
    if user_has_gerente_contrato_role(user):
        return True
    if user.grupo == "gerente_lider":
        return user_shares_center_with_coordinator(user, solicitacao.coordenador)
    return False


def can_user_manage_event_delivery(user, contrato):
    if not user or not contrato:
        return False
    contrato_lider = getattr(contrato, "referencia_lider_contrato", None) or contrato.lider_contrato
    if user.grupo == "lider_contrato":
        return user == contrato_lider
    if user_has_gerente_contrato_role(user):
        return True
    if user.grupo == "suprimento":
        return True
    if user.grupo == "gerente_lider":
        return (
            getattr(contrato, "lider_contrato_id", None) == getattr(user, "pk", None)
            or getattr(contrato_lider, "pk", None) == getattr(user, "pk", None)
        )
    return False


def can_user_view_event_delivery_details(user, contrato):
    if not user or not contrato:
        return False
    if user.grupo in ["suprimento", "financeiro", "diretoria"]:
        return True
    if can_user_manage_event_delivery(user, contrato):
        return True
    if user.grupo == "gerente_lider":
        return can_gerente_lider_access_supplier_contract(user, contrato)
    return False


def can_user_manage_os_delivery(user, os):
    if not can_write_os_scope(user, os):
        return False
    if user.grupo == "lider_contrato":
        return user == os.lider_contrato
    if user_has_gerente_contrato_role(user):
        return True
    if user.grupo == "suprimento":
        return True
    if user.grupo == "gerente_lider":
        return user_shares_center_with_coordinator(user, os.coordenador)
    return False


def can_user_manage_bm_operational_approval(user, bm):
    if not user or not bm:
        return False
    if bm_approvals.shared(bm):
        return bool(bm_approvals.pending_sides(user,bm))
    if bm.os_id:
        return can_user_manage_os_delivery(user, bm.os)
    if bm.evento_id:
        return can_user_manage_event_delivery(user, bm.contrato)
    return False


def can_user_request_contract_addendum(user, contrato):
    if not user or not contrato or contrato.status == "encerrado":
        return False
    if getattr(contrato, "guarda_chuva", False):
        return user.grupo in ["lider_contrato", "gerente_lider"] or user_has_gerente_contrato_role(user)
    contrato_lider = getattr(contrato, "referencia_lider_contrato", None) or contrato.lider_contrato
    if user.grupo == "lider_contrato":
        return user == contrato_lider
    if user.grupo == "gerente_lider":
        return can_gerente_lider_access_supplier_contract(user, contrato)
    if user_has_gerente_contrato_role(user):
        return True
    return False


def contract_request_supplier_rejected(solicitacao):
    return bool(
        solicitacao
        and (
            solicitacao.aprovacao_fornecedor_gerente == "reprovado"
            or solicitacao.aprovacao_fornecedor_diretor == "reprovado"
        )
    )


def can_user_adjust_rejected_contract_request(user, solicitacao):
    return bool(
        user
        and solicitacao
        and not solicitacao.cancelada
        and not solicitacao.arquivada
        and contract_request_supplier_rejected(solicitacao)
        and solicitacao.lider_contrato_id == user.pk
    )


def _user_matches_requester(user, solicitacao):
    requester = (getattr(solicitacao, "solicitante", None) or "").strip()
    if not user or not requester:
        return False
    candidates = {user.username, user.email, user.get_full_name()}
    return requester.lower() in {candidate.strip().lower() for candidate in candidates if candidate}


def can_requester_edit_active_request(user, solicitacao):
    status_order = get_request_status_order(solicitacao)
    return bool(
        _user_matches_requester(user, solicitacao)
        and can_view_object(user, solicitacao)
        and solicitacao.status in status_order
        and solicitacao.status != "Onboarding"
    )


def can_user_edit_contract_request(user, solicitacao):
    return bool(
        user
        and solicitacao
        and not solicitacao.cancelada
        and not solicitacao.arquivada
        and solicitacao.status != "Onboarding"
        and not ContratoTerceiros.objects.filter(solicitacao=solicitacao).exists()
        and (
            user.grupo == "suprimento"
            or can_user_adjust_rejected_contract_request(user, solicitacao)
            or can_requester_edit_active_request(user, solicitacao)
        )
    )


def can_supply_regress_request(user, solicitacao):
    return bool(
        user
        and solicitacao
        and user.grupo == "suprimento"
        and not solicitacao.cancelada
        and not solicitacao.arquivada
    )


def get_request_status_order(solicitacao):
    if isinstance(solicitacao, SolicitacaoProspeccao):
        return PROSPECCAO_STATUS_ORDER
    if isinstance(solicitacao, SolicitacaoContrato):
        return CONTRATACAO_STATUS_ORDER
    return []


def get_regression_options_for_request(user, solicitacao):
    if not can_supply_regress_request(user, solicitacao):
        return []
    status_order = get_request_status_order(solicitacao)
    if solicitacao.status not in status_order:
        return []
    relation = {"prospeccao": solicitacao} if isinstance(solicitacao, SolicitacaoProspeccao) else {"solicitacao": solicitacao}
    if ContratoTerceiros.objects.filter(**relation).exists():
        return []
    current_index = status_order.index(solicitacao.status)
    return [
        {"status": status, "label": status}
        for status in status_order[:current_index]
    ]


def can_supply_regress_request_to_status(user, solicitacao, target_status):
    status_order = get_request_status_order(solicitacao)
    if (
        not can_supply_regress_request(user, solicitacao)
        or ContratoTerceiros.objects.filter(**({"prospeccao": solicitacao} if isinstance(solicitacao, SolicitacaoProspeccao) else {"solicitacao": solicitacao})).exists()
        or solicitacao.status not in status_order
        or target_status not in status_order
    ):
        return False
    return status_order.index(target_status) < status_order.index(solicitacao.status)


def can_supply_regress_supplier_approval(user, solicitacao):
    target_status = (
        "Fornecedor selecionado"
        if isinstance(solicitacao, SolicitacaoProspeccao)
        else "Solicitação de contratação"
    )
    return can_supply_regress_request_to_status(user, solicitacao, target_status)


def can_supply_regress_os_request(user, os_request):
    return bool(
        user
        and os_request
        and not os_request.cancelada
        and not os_request.arquivada
        and user.grupo == "suprimento"
        and os_request.status in OS_REQUEST_STATUS_ORDER
    )


def get_os_regression_options_for_request(user, os_request):
    if not can_supply_regress_os_request(user, os_request):
        return []
    current_index = OS_REQUEST_STATUS_ORDER.index(os_request.status)
    return [
        {"status": status, "label": OS_REQUEST_STATUS_LABELS.get(status, status)}
        for status in OS_REQUEST_STATUS_ORDER[:current_index]
    ]


def can_supply_regress_os_request_to_status(user, os_request, target_status):
    if (
        not can_supply_regress_os_request(user, os_request)
        or target_status not in OS_REQUEST_STATUS_ORDER
    ):
        return False
    return OS_REQUEST_STATUS_ORDER.index(target_status) < OS_REQUEST_STATUS_ORDER.index(os_request.status)


def _os_stage_owner_label(target_status):
    if target_status == "solicitacao_os":
        return "Solicitante"
    if target_status == "pendente_gerente":
        return "Gerência de Contrato"
    if target_status == "pendente_diretoria":
        return "Diretoria"
    if target_status == "pendente_suprimento":
        return "Suprimento"
    if target_status == "pendente_minuta_gerente":
        return "Gerência de Contrato"
    return "responsável"


def _os_stage_recipients(os_request, target_status):
    if target_status == "solicitacao_os":
        return [_safe_user_email(os_request.solicitante)]
    if target_status in ["pendente_gerente", "pendente_minuta_gerente"]:
        return list(_group_emails(*get_gerente_contrato_action_groups()))
    if target_status == "pendente_diretoria":
        return list(_group_emails("diretoria"))
    if target_status == "pendente_suprimento":
        return list(_group_emails("suprimento"))
    return []


def apply_os_request_regression(os_request, target_status):
    os_request.status = target_status

    if target_status in ["solicitacao_os", "pendente_gerente"]:
        os_request.aprovacao_gerente = "pendente"
        os_request.aprovado_gerente_em = None
        os_request.justificativa_reprovacao_gerente = None
        os_request.aprovacao_diretor = "pendente"
        os_request.aprovado_diretor_em = None
        os_request.justificativa_reprovacao_diretor = None
        os_request.arquivo_os = None
    elif target_status == "pendente_diretoria":
        os_request.aprovacao_gerente = "aprovado"
        os_request.justificativa_reprovacao_gerente = None
        if not os_request.aprovado_gerente_em:
            os_request.aprovado_gerente_em = timezone.now()
        os_request.aprovacao_diretor = "pendente"
        os_request.aprovado_diretor_em = None
        os_request.justificativa_reprovacao_diretor = None
        os_request.arquivo_os = None
    elif target_status == "pendente_suprimento":
        os_request.aprovacao_gerente = "aprovado"
        os_request.justificativa_reprovacao_gerente = None
        if not os_request.aprovado_gerente_em:
            os_request.aprovado_gerente_em = timezone.now()
        os_request.aprovacao_diretor = "aprovado"
        os_request.justificativa_reprovacao_diretor = None
        if not os_request.aprovado_diretor_em:
            os_request.aprovado_diretor_em = timezone.now()

    os_request.save(
        update_fields=[
            "status",
            "aprovacao_gerente",
            "aprovado_gerente_em",
            "justificativa_reprovacao_gerente",
            "aprovacao_diretor",
            "aprovado_diretor_em",
            "justificativa_reprovacao_diretor",
            "arquivo_os",
        ]
    )


def _notify_os_request_regression(os_request, usuario, target_status):
    nome_usuario = usuario.get_full_name() or usuario.username
    target_label = OS_REQUEST_STATUS_LABELS.get(target_status, target_status)
    owner_label = _os_stage_owner_label(target_status)
    assunto = f"Solicitação de OS #{os_request.id} voltou para {target_label}"
    mensagem = (
        f"Olá,\n\n"
        f"A solicitação de OS #{os_request.id} foi regredida por {nome_usuario} "
        f"para a etapa {target_label}.\n\n"
        f"Título: {os_request.titulo or '-'}\n"
        f"Fornecedor: {os_request.contrato.empresa_terceira if os_request.contrato_id else '-'}\n"
        f"Descrição: {os_request.descricao or '-'}\n\n"
        f"A próxima ação está com: {owner_label}.\n"
        "https://hidrogestao.pythonanywhere.com/"
    )
    _send_stage_return_notification(assunto, mensagem, _os_stage_recipients(os_request, target_status))


def can_user_view_addendum(user, aditivo):
    if not user or not aditivo:
        return False
    if user == aditivo.solicitado_por:
        return True
    if user.grupo in ["suprimento", "diretoria", "financeiro"] or user_has_gerente_contrato_role(user):
        return True
    if user.grupo == "lider_contrato":
        return user == aditivo.contrato.referencia_lider_contrato or user == aditivo.solicitado_por
    if user.grupo == "gerente_lider":
        return user_shares_center_with_contract_coordinators(user, aditivo.contrato)
    return False


def can_user_approve_addendum_request_as_gerente(user, aditivo):
    if not aditivo or aditivo.cancelada or aditivo.arquivada:
        return False
    return bool(user and aditivo and user.grupo == "gerente_contrato" and aditivo.status_gerente == "pendente")


def can_user_approve_addendum_request_as_diretoria(user, aditivo):
    if not aditivo or aditivo.cancelada or aditivo.arquivada:
        return False
    return bool(user and aditivo and user.grupo == "diretoria" and aditivo.status_diretoria == "pendente")


def can_user_upload_addendum_draft(user, aditivo):
    if not aditivo or aditivo.cancelada or aditivo.arquivada:
        return False
    return bool(
        user
        and aditivo
        and user.grupo == "suprimento"
        and aditivo.solicitacao_aprovada_totalmente
        and not aditivo.aprovado_totalmente
        and not aditivo.minuta_aprovada
    )


def can_user_approve_addendum_draft(user, aditivo):
    if not aditivo or aditivo.cancelada or aditivo.arquivada:
        return False
    return bool(
        user
        and aditivo
        and user_has_gerente_contrato_role(user)
        and aditivo.tem_documento
        and aditivo.status_lider == "pendente"
        and not aditivo.aprovado_totalmente
    )


def can_user_upload_signed_addendum(user, aditivo):
    if not aditivo or aditivo.cancelada or aditivo.arquivada:
        return False
    return bool(
        user
        and aditivo
        and user.grupo == "suprimento"
        and aditivo.minuta_aprovada
        and not aditivo.tem_documento_assinado
    )


def can_user_manage_addendum_events(user, aditivo):
    if not aditivo or aditivo.cancelada or aditivo.arquivada:
        return False
    if not user or not aditivo or aditivo.aprovado_totalmente:
        return False
    if user.grupo == "suprimento":
        return True
    return can_user_request_contract_addendum(user, aditivo.contrato)


def build_addendum_timeline(aditivo):
    labels = [
        "Solicitacao do Aditivo",
        "Aprovacao da Solicitacao",
        "Minuta do Aditivo",
        "Aprovacao da Minuta",
        "Documento Assinado",
        "Concluido",
    ]
    if aditivo.aprovado_totalmente:
        completed_index = 5
    elif aditivo.minuta_aprovada:
        completed_index = 3
    elif aditivo.tem_documento:
        completed_index = 2
    elif aditivo.solicitacao_aprovada_totalmente:
        completed_index = 1
    else:
        completed_index = 0
    current_index = get_next_timeline_index(completed_index, len(labels))

    return {
        "labels": labels,
        "current_index": current_index,
        "progress_percent": float(
            calculate_timeline_progress_percent(
                current_index,
                len(labels),
                timeline_complete=completed_index == len(labels) - 1,
            )
        ),
    }


def get_visible_addendums_for_user(user):
    queryset = AditivoContratoTerceiro.objects.select_related(
        "contrato",
        "contrato__empresa_terceira",
        "contrato__cod_projeto",
        "contrato__lider_contrato",
        "contrato__coordenador",
        "solicitado_por",
        "documento_enviado_por",
        "documento_assinado_enviado_por",
    )
    if not user:
        return queryset.none()
    if user.grupo in ["suprimento", "diretoria", "financeiro"] or user_has_gerente_contrato_role(user):
        return queryset
    proprio = Q(solicitado_por=user)
    referencia_projeto = Q(contrato__guarda_chuva=True, contrato__cod_projeto__isnull=False)
    if user.grupo == "lider_contrato":
        return queryset.filter(proprio | (referencia_projeto & Q(contrato__cod_projeto__lider_contrato=user)) |
                               (~referencia_projeto & Q(contrato__lider_contrato=user))).distinct()
    if user.grupo == "gerente_lider":
        centros = user.centros.all()
        return queryset.filter(proprio | Q(contrato__coordenador__centros__in=centros) |
            (referencia_projeto & (Q(contrato__cod_projeto__coordenador__centros__in=centros) |
                                  Q(contrato__cod_projeto__coordenadores__centros__in=centros))) |
            (~referencia_projeto & Q(contrato__coordenadores__centros__in=centros))).distinct()
    return queryset.filter(proprio)


def bm_operational_approval_query():
    return fq.operational_query()


def bm_has_operational_approval(bm):
    return bm_has_valid_operational_approval(bm)


def document_bm_has_draft(documento_bm):
    return bool(documento_bm and documento_bm.minuta_boletim)


def notify_bm_approvers_about_draft(solicitacao):
    recipients = _group_emails(*get_gerente_contrato_action_groups())
    lider_email = _safe_user_email(solicitacao.lider_contrato)
    if lider_email:
        recipients.append(lider_email)
    _send_stage_return_notification(
        f"Solicitação #{solicitacao.pk} - Minuta de BM para avaliação",
        (
            f"Olá,\n\nA equipe de Suprimentos enviou a minuta do BM da solicitação "
            f"#{solicitacao.pk} para avaliação da Gerência ou do Líder de Contrato.\n\n"
            "Acesse o sistema HIDROGestão para avaliar a minuta.\n"
            "https://hidrogestao.pythonanywhere.com/"
        ),
        recipients,
    )


def can_user_evaluate_documento_bm(user, solicitacao):
    return user_has_gerente_contrato_role(user) or (
        user.grupo in ("lider_contrato", "gerente_lider")
        and solicitacao.lider_contrato_id == user.pk
    )


def evaluate_documento_bm(request, bm, solicitacao, detail_name, acao=None):
    if not can_user_evaluate_documento_bm(request.user, solicitacao):
        messages.error(request, "Você não tem permissão para avaliar esta minuta do BM.")
        return redirect(detail_name, pk=bm.pk)
    if not bm.minuta_boletim:
        messages.error(request, "Envie a minuta do BM antes da avaliação.")
        return redirect(detail_name, pk=bm.pk)

    acao = acao or request.POST.get("acao")
    if acao not in ("aprovar", "reprovar"):
        messages.error(request, "Ação inválida.")
        return redirect(detail_name, pk=bm.pk)

    justificativa = request.POST.get("justificativa", "").strip()
    if acao == "reprovar" and not justificativa:
        messages.error(request, "A justificativa é obrigatória para reprovar a minuta do BM.")
        return redirect(detail_name, pk=bm.pk)

    already_evaluated = bm.status_avaliacao != "pendente"
    if already_evaluated and bm.status_avaliacao != ("aprovado" if acao == "aprovar" else "reprovado"):
        messages.warning(request, "Esta minuta do BM já foi avaliada com outra decisão.")
        return redirect(detail_name, pk=bm.pk)

    if not already_evaluated:
        if user_has_gerente_contrato_role(request.user):
            bm.status_gerente = "aprovado" if acao == "aprovar" else "reprovado"
            bm.data_aprovacao_gerente = timezone.now()
            update_fields = ["status_gerente", "data_aprovacao_gerente", "atualizado_em"]
        else:
            bm.status_coordenador = "aprovado" if acao == "aprovar" else "reprovado"
            bm.data_aprovacao_coordenador = timezone.now()
            update_fields = ["status_coordenador", "data_aprovacao_coordenador", "atualizado_em"]
        bm.save(update_fields=update_fields)

    if acao == "reprovar":
        if not already_evaluated:
            solicitacao.status = "Planejamento do Contrato"
            solicitacao.save(update_fields=["status"])
        try:
            _send_stage_return_notification(
                f"Solicitação #{solicitacao.pk} - Minuta de BM reprovada",
                (
                    f"Olá, equipe de Suprimentos!\n\n"
                    f"A minuta do BM da solicitação #{solicitacao.pk} foi reprovada.\n\n"
                    f"Justificativa: {justificativa}\n\n"
                    "Revise a minuta e reenvie-a para avaliação.\n"
                    "https://hidrogestao.pythonanywhere.com/"
                ),
                _group_emails("suprimento"),
            )
        except Exception as exc:
            messages.warning(request, f"Erro ao enviar e-mail para Suprimentos: {exc}")
        messages.warning(request, "Minuta do BM reprovada. Suprimentos foi informado.")
    else:
        if already_evaluated:
            if solicitacao.status == SIGNED_FILES_PENDING_STATUS:
                notify_supply_about_signed_files_request(solicitacao)
        else:
            if bm.solicitacao_id:
                criar_contrato_se_aprovado(solicitacao)
            else:
                criar_contrato_se_aprovado_minuta(solicitacao)
        messages.success(request, "Minuta do BM aprovada pelo responsável.")
    return redirect("lista_solicitacoes")


def request_can_plan_contract(solicitacao):
    return solicitacao.status in {
        "Fornecedor aprovado", "Planejamento do Contrato", "Planejamento do contrato",
        "Aprovação Final", SIGNED_FILES_PENDING_STATUS,
    } and not contract_request_supplier_rejected(solicitacao)


def document_contract_has_draft(documento_contrato):
    return bool(documento_contrato and documento_contrato.arquivo_contrato)


def user_can_approve_bm_payment(user, bm):
    from .payment_policy import operational_requirement_met
    if bm and bm_cycles.enabled():
        current=bm_cycles.head(bm_cycles.raw_connection(),bm.pk)
        if current and current['tipo']!='inicial':
            return bm_cycles.director_change_allowed(bm_cycles.cycle_state(bm_cycles.raw_connection(), bm.pk), user)
    return bool(
        user
        and bm
        and user.grupo == "diretoria"
        and user.is_active
        and (
            operational_requirement_met(bm)
            or (not bm_approvals.shared(bm) and user_can_cover_gerente_contrato(user) and bm.status_gerente == "pendente" and bm.status_coordenador != "reprovado")
        )
    )


def bm_is_operationally_pending(bm):
    if bm_approvals.shared(bm):
        return not bm_approvals.complete(bm) and not bm_approvals.rejected(bm) and bm.status_gerente!='reprovado'
    return bm.status_coordenador == "pendente" and bm.status_gerente == "pendente"


def bm_event_has_evaluation(bm):
    """A avaliação é única por Evento, compartilhada pelos BMs dessa entrega.

    A autorização do aprovador é verificada separadamente em avaliar_bm.
    Exigir a autoria do usuário atual bloquearia outro responsável autorizado,
    pois avaliar_evento_fornecedor impede avaliar novamente o mesmo Evento.
    """
    if not bm or not bm.evento_id:
        return False
    return AvaliacaoFornecedor.objects.filter(
        evento_id=bm.evento_id,
    ).exists()


def filter_payment_events_for_user(user, filtros_base):
    if user.grupo in ["suprimento", "diretoria", "financeiro", "gerente_contrato"]:
        return Evento.objects.filter(filtros_base, contrato_terceiro__isnull=False)
    if user.grupo in ["gerente", "gerente_lider"]:
        return Evento.objects.filter(
            filtros_base,
            contrato_terceiro__isnull=False,
        ).filter(
            Q(contrato_terceiro__coordenador__centros__in=user.centros.all())
            | Q(contrato_terceiro__coordenadores__centros__in=user.centros.all())
            | Q(
                contrato_terceiro__guarda_chuva=True,
                contrato_terceiro__cod_projeto__coordenador__centros__in=user.centros.all(),
            )
            | Q(
                contrato_terceiro__guarda_chuva=True,
                contrato_terceiro__cod_projeto__coordenadores__centros__in=user.centros.all(),
            )
        ).distinct()
    if user_can_cover_gerente_contrato(user):
        return Evento.objects.filter(
            filtros_base,
            contrato_terceiro__isnull=False,
        ).filter(
            Q(contrato_terceiro__lider_contrato__grupo__in=["lider_contrato", "gerente_lider", "gerente_contrato"])
            | Q(
                contrato_terceiro__guarda_chuva=True,
                contrato_terceiro__cod_projeto__lider_contrato__grupo__in=["lider_contrato", "gerente_lider", "gerente_contrato"],
            )
        ).distinct()
    return Evento.objects.none()


def filter_payment_os_for_user(user, filtros_os):
    if user.grupo in ["suprimento", "diretoria", "financeiro", "gerente_contrato"]:
        return OS.objects.filter(filtros_os)
    if user.grupo in ["gerente", "gerente_lider"]:
        return OS.objects.filter(
            filtros_os,
            coordenador__centros__in=user.centros.all(),
        ).distinct()
    if user_can_cover_gerente_contrato(user):
        return OS.objects.filter(
            filtros_os,
        ).filter(
            Q(lider_contrato__grupo__in=["lider_contrato", "gerente_lider", "gerente_contrato"])
            | Q(
                contrato__guarda_chuva=True,
                contrato__cod_projeto__lider_contrato__grupo__in=["lider_contrato", "gerente_lider", "gerente_contrato"],
            )
        ).distinct()
    return OS.objects.none()


def filter_payment_bms_for_user(user, queryset):
    return accessible_document_bms(user, queryset)


def bm_financial_coordinator_query(coordinator):
    """O filtro financeiro segue Evento/OS, inclusive no BM compartilhado."""
    return (
        Q(evento__contrato_terceiro__coordenador=coordinator)
        | Q(evento__contrato_terceiro__coordenadores=coordinator)
        | Q(evento__contrato_terceiro__cod_projeto__coordenador=coordinator)
        | Q(evento__contrato_terceiro__cod_projeto__coordenadores=coordinator)
        | Q(os__coordenador=coordinator)
        | Q(os__cod_projeto__coordenador=coordinator)
        | Q(os__cod_projeto__coordenadores=coordinator)
        | (Q(evento__isnull=True, os__isnull=True) & (
            Q(contrato__coordenador=coordinator) | Q(contrato__coordenadores=coordinator)))
    )


class ContratoCreateView(LoginRequiredMixin, UserPassesTestMixin, CreateView):
    model = Contrato
    form_class = ContratoForm
    template_name = 'forms/contrato_form.html'
    success_url = reverse_lazy('lista_contratos')

    def test_func(self):
        # só permite se for grupo suprimento
        return self.request.user.grupo == "suprimento"

    def handle_no_permission(self):
        # Redireciona para a home
        return redirect('home')


class ClienteCreateView(LoginRequiredMixin, UserPassesTestMixin,CreateView):
    model = Cliente
    form_class = ClienteForm
    template_name = 'forms/cliente_form.html'
    success_url = reverse_lazy('lista_clientes')

    def test_func(self):
        # só permite se for grupo suprimento
        return self.request.user.grupo == "suprimento"

    def handle_no_permission(self):
        # Redireciona para a home
        return redirect('home')


class FornecedorCreateView(LoginRequiredMixin, UserPassesTestMixin, CreateView):
    model = EmpresaTerceira
    form_class = FornecedorForm
    template_name = 'forms/fornecedor_form.html'
    success_url = reverse_lazy('lista_fornecedores')

    def test_func(self):
        # só permite se for grupo suprimento
        return self.request.user.grupo in ["suprimento"]

    def handle_no_permission(self):
        # Redireciona para a home
        return redirect('home')


class ContratoFornecedorCreateView(LoginRequiredMixin, UserPassesTestMixin, CreateView):
    model = ContratoTerceiros
    form_class = ContratoFornecedorForm
    template_name = 'forms/contrato_fornecedor_form.html'
    success_url = reverse_lazy('lista_contratos_fornecedores')

    def test_func(self):
        # só permite se for grupo suprimento
        return self.request.user.grupo == "suprimento"

    def handle_no_permission(self):
        # Redireciona para a home
        return redirect('home')

    def form_valid(self, form):

        response = super().form_valid(form)


        return response


class OSCreateView(LoginRequiredMixin, UserPassesTestMixin, CreateView):
    model = OS
    form_class = OrdemServicoForm
    template_name = 'forms/os_form.html'
    success_url = reverse_lazy('lista_ordens_servico')

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "user": self.request.user}

    def get_context_data(self, **kwargs):
        return {**super().get_context_data(**kwargs),
                "cancel_url": approval_return_url(self.request, str(self.success_url))}

    def get_success_url(self):
        return approval_return_url(self.request, str(self.success_url))

    def test_func(self):
        # só permite se for grupo suprimento
        return self.request.user.grupo == "suprimento"

    def handle_no_permission(self):
        # Redireciona para a home
        return redirect('home')


@login_required
@locked_action(OS, sqlite_immediate=True)
def editar_os_cadastrada(request, pk):
    if request.user.grupo != "suprimento":
        messages.error(request, "Você não tem permissão para isso.")
        return redirect("home")

    os = get_object_or_404(OS, pk=pk)

    if request.method == "POST":
        form = OrdemServicoForm(request.POST, request.FILES, instance=os, user=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, "OS atualizada com sucesso.")
            return redirect(approval_return_url(request, reverse("detalhes_os", kwargs={"pk": os.pk})))
    else:
        form = OrdemServicoForm(instance=os, user=request.user)

    return render(
        request,
        "forms/os_form.html",
        {
            "form": form,
            "is_editing_os": True,
            "cancel_url": approval_return_url(request, reverse("detalhes_os", kwargs={"pk": os.pk})),
        },
    )


@login_required
@locked_action(OS, sqlite_immediate=True)
def duplicar_os_cadastrada(request, pk):
    if request.user.grupo != "suprimento":
        messages.error(request, "Você não tem permissão para isso.")
        return redirect("home")

    if request.method != "POST":
        return redirect("detalhes_os", pk=pk)

    os_original = get_object_or_404(OS, pk=pk)
    if not _consume_submission_token(request, f"duplicar_os:{os_original.pk}"):
        messages.warning(request, DUPLICATE_SUBMISSION_MESSAGE)
        return redirect("detalhes_os", pk=pk)
    nova_os = OS.objects.create(
        contrato=os_original.contrato,
        solicitacao=None,
        cod_projeto=os_original.cod_projeto,
        coordenador=os_original.coordenador,
        lider_contrato=os_original.lider_contrato,
        titulo=f"{os_original.titulo} - Copia",
        descricao=os_original.descricao,
        valor=os_original.valor,
        data_prevista_pagamento=os_original.data_prevista_pagamento,
        prazo_execucao=os_original.prazo_execucao,
        status="em_execucao",
    )

    messages.success(request, "OS duplicada com sucesso.")
    return redirect("editar_os_cadastrada", pk=nova_os.pk)


#def is_financeiro(user):
#    return user.is_authenticated and getattr(user, "grupo", None) == "financeiro"

@login_required
@reuse_sla_configuration
def home(request):
    user = request.user
    hoje = timezone.now().date()
    limite = hoje + timedelta(days=10)
    limite_contrato = hoje + timedelta(days=30)
    excluded_pending_request_statuses = ["Onboarding", "Reprovada pelo suprimento"]

    grupo = getattr(user, "grupo", None)
    is_suprimento = grupo == "suprimento"
    is_coordenador = grupo == "coordenador"
    is_gerente = grupo == "gerente"
    is_gerente_lider = grupo =="gerente_lider"
    is_diretoria = grupo == "diretoria"
    is_financeiro = grupo == "financeiro"
    is_lider = grupo == "lider_contrato"
    can_cover_gerente_contrato = user_can_cover_gerente_contrato(user)
    is_gerente_contrato = grupo == "gerente_contrato"

    context = {
        "is_suprimento": is_suprimento,
        "is_coordenador": is_coordenador,
        "is_lider":is_lider,
        "is_gerente": is_gerente,
        "is_gerente_lider": is_gerente_lider,
        "is_gerente_contrato":is_gerente_contrato,
        "is_diretoria": is_diretoria,
        "is_financeiro": is_financeiro,
        "can_cover_gerente_contrato": can_cover_gerente_contrato,
    }

    # ==================== SUPRIMENTO ====================
    if is_suprimento:
        solicitacoes_prospeccao = SolicitacaoProspeccao.objects.operacionais().exclude(status="Onboarding").filter(
            Q(aprovado__isnull=True)
            | (Q(aprovado=True) & Q(triagem_realizada=False))
            | (Q(aprovado=True) & Q(triagem_realizada=True) & Q(fornecedor_escolhido__isnull=True))
            | (Q(aprovacao_fornecedor_gerente="aprovado") & Q(aprovacao_gerencia=False))
            | Q(status__in=["Fornecedor aprovado", "Planejamento do Contrato", SIGNED_FILES_PENDING_STATUS])
        ).exclude(status__in=excluded_pending_request_statuses).distinct()

        solicitacoes_contratos = SolicitacaoContrato.objects.operacionais().exclude(status="Onboarding").filter(
            Q(aprovacao_fornecedor_gerente="aprovado")
            | Q(aprovacao_fornecedor_diretor="aprovado")
            | Q(status__in=["Planejamento do Contrato", SIGNED_FILES_PENDING_STATUS])
        ).exclude(status__in=excluded_pending_request_statuses).distinct()

        solicitacoes_os = SolicitacaoOrdemServico.objects.operacionais().filter(
            status="pendente_suprimento"
        ).distinct()

        aditivos_pendentes = AditivoContratoTerceiro.objects.operacionais().filter(
            Q(status_gerente="aprovado", status_diretoria="aprovado", arquivo_aditivo__isnull=True)
            | Q(status_gerente="aprovado", status_diretoria="aprovado", arquivo_aditivo="")
            | Q(status_lider="reprovado")
            | Q(status_lider="aprovado", arquivo_aditivo_assinado__isnull=True)
            | Q(status_lider="aprovado", arquivo_aditivo_assinado="")
        ).select_related(
            "contrato",
            "contrato__empresa_terceira",
            "solicitado_por",
        ).distinct()

        bms_pendentes = BM.objects.filter(
            Q(status_coordenador="pendente", status_gerente="pendente")
            | Q(aprovacao_pagamento="pendente", status_coordenador="aprovado")
            | Q(aprovacao_pagamento="pendente", status_gerente="aprovado")
        ).exclude(
            Q(status_coordenador="reprovado") | Q(status_gerente="reprovado")
        ).select_related(
            "contrato",
            "contrato__empresa_terceira"
        ).order_by("-data_pagamento").distinct()

        proxima_data_pagamento_bm = Evento.objects.filter(
            data_prevista_pagamento__isnull=False,
            data_prevista_pagamento__gte=hoje,
            contrato_terceiro__isnull=False,
        ).exclude(
            boletins_medicao__isnull=False
        ).aggregate(
            proxima_data=Min("data_prevista_pagamento")
        )["proxima_data"]

        eventos_bm_para_entrega = Evento.objects.none()
        if proxima_data_pagamento_bm:
            eventos_bm_para_entrega = Evento.objects.filter(
                data_prevista_pagamento__isnull=False,
                data_prevista_pagamento__gte=hoje,
                data_prevista_pagamento__lte=proxima_data_pagamento_bm,
                contrato_terceiro__isnull=False,
            ).exclude(
                boletins_medicao__isnull=False
            ).select_related(
                "contrato_terceiro",
                "empresa_terceira"
            ).order_by(
                "data_prevista_pagamento",
                "data_prevista",
            ).distinct()

        eventos_sem_pagamento = Evento.objects.filter(
            realizado=True,
            valor_pago__isnull=True,
            data_pagamento__isnull=True,
            contrato_terceiro__isnull=False,
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira",
        ).order_by(
            "data_entrega",
            "data_prevista",
        )

        os_sem_pagamento = OS.objects.filter(
            realizado=True,
            valor_pago__isnull=True,
            data_pagamento__isnull=True,
        ).select_related(
            "contrato",
            "contrato__empresa_terceira",
        ).order_by(
            "data_entrega",
            "prazo_execucao",
        )

        eventos_proximos = eventos_operacionais().filter(
            data_prevista__gte=hoje,
            data_prevista__lte=limite,
            data_entrega__isnull=True,
            contrato_terceiro__isnull=False
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_prevista")

        # Entregas atrasadas (todas)
        entregas_atrasadas = eventos_operacionais().filter(
            data_prevista__lt=hoje,
            data_entrega__isnull=True,
            contrato_terceiro__isnull=False
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_prevista")

        eventos_para_avaliar = eventos_operacionais().filter(
            data_entrega__isnull=False,
            contrato_terceiro__isnull=False
        ).annotate(
            total_avaliacoes=Count("avaliacoes")
        ).filter(
            total_avaliacoes=0
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_entrega")

        contratos_vencendo = build_home_contracts_vencendo_queryset(
            ContratoTerceiros.objects.all(),
            limite_contrato,
        )

        os_em_aberto = OS.objects.filter(
            status__in=["em_execucao", "paralizada"]
        ).select_related(
            "contrato",
            "contrato__empresa_terceira"
        ).order_by("prazo_execucao")

        attach_home_sla_displays(solicitacoes_prospeccao, solicitacoes_contratos, solicitacoes_os, aditivos_pendentes)
        solicitacoes_prospeccao = sort_home_items_by_sla_priority(solicitacoes_prospeccao)
        solicitacoes_contratos = sort_home_items_by_sla_priority(solicitacoes_contratos)
        solicitacoes_os = sort_home_items_by_sla_priority(solicitacoes_os)
        aditivos_pendentes = sort_home_items_by_sla_priority(aditivos_pendentes)
        bms_pendentes = attach_bm_home_sla_displays(bms_pendentes)

        context.update({
            "painel_titulo": "Painel de Suprimentos",
            "solicitacoes_prospeccao": solicitacoes_prospeccao,
            "solicitacoes_contrato": solicitacoes_contratos,
            "solicitacoes_os": solicitacoes_os,
            "aditivos_pendentes": aditivos_pendentes,
            "eventos_proximos": eventos_proximos,
            "eventos_para_avaliar": eventos_para_avaliar,
            "entregas_atrasadas": entregas_atrasadas,
            "is_suprimento": user.grupo == 'suprimento',
            "bms_pendentes": bms_pendentes,
            "eventos_bm_para_entrega": eventos_bm_para_entrega,
            "eventos_sem_pagamento": eventos_sem_pagamento,
            "os_sem_pagamento": os_sem_pagamento,
            "proxima_data_pagamento_bm": proxima_data_pagamento_bm,
            "contratos_vencendo":contratos_vencendo,
            "os_em_aberto": os_em_aberto,
            "today": hoje
        })

    # ==================== COORDENADOR ====================
    elif is_coordenador:
        solicitacoes_prospeccao = SolicitacaoProspeccao.objects.operacionais().exclude(status="Onboarding").filter(
            coordenador=user
        ).exclude(status__in=excluded_pending_request_statuses).distinct()

        solicitacoes_contrato = SolicitacaoContrato.objects.operacionais().exclude(status="Onboarding").filter(
            coordenador=user
        ).exclude(status__in=excluded_pending_request_statuses).distinct()

        solicitacoes_os = SolicitacaoOrdemServico.objects.operacionais().filter(
            coordenador=user
        ).exclude(status__in=["finalizada","reprovada"]).distinct()

        eventos_atrasados = eventos_operacionais().filter(
            contrato_terceiro__coordenador=user,
            data_prevista__lt=hoje,
            realizado=False,
            contrato_terceiro__isnull=False,
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_prevista")

        bms_pendentes = BM.objects.none()

        eventos_proximos = eventos_operacionais().filter(
            data_prevista__range=[hoje, limite],
            realizado=False,
            contrato_terceiro__coordenador=user
        ).order_by("data_prevista")

        eventos_para_avaliar = eventos_operacionais().filter(
            contrato_terceiro__coordenador=user,
            realizado=True,
            avaliacoes__isnull=True
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_entrega")

        contratos_vencendo = build_home_contracts_vencendo_queryset(
            ContratoTerceiros.objects.filter(coordenador=user),
            limite_contrato,
        )

        os_em_aberto = OS.objects.filter(
            status__in=["em_execucao", "paralizada"],
            coordenador=user
        ).select_related(
            "contrato",
            "contrato__empresa_terceira"
        ).order_by("prazo_execucao")

        attach_home_sla_displays(solicitacoes_prospeccao, solicitacoes_contrato, solicitacoes_os)
        solicitacoes_prospeccao = sort_home_items_by_sla_priority(solicitacoes_prospeccao)
        solicitacoes_contrato = sort_home_items_by_sla_priority(solicitacoes_contrato)
        solicitacoes_os = sort_home_items_by_sla_priority(solicitacoes_os)
        bms_pendentes = attach_bm_home_sla_displays(bms_pendentes)

        context.update({
            "painel_titulo": "Painel do Coordenador",
            "solicitacoes_prospeccao": solicitacoes_prospeccao,
            "solicitacoes_contrato": solicitacoes_contrato,
            "solicitacoes_os": solicitacoes_os,
            "bms_pendentes": bms_pendentes,
            "eventos_proximos": eventos_proximos,
            "eventos_atrasados": eventos_atrasados,
            "eventos_para_avaliar":eventos_para_avaliar,
            "contratos_vencendo": contratos_vencendo,
            "os_em_aberto": os_em_aberto,
            "today": hoje,
        })


    # ==================== LIDER DE CONTRATO ==========

    elif is_lider:
        solicitacoes_prospeccao = SolicitacaoProspeccao.objects.operacionais().exclude(status="Onboarding").filter(
            lider_contrato=user
        ).filter(
            Q(status="Solicitação de prospecção") |
            Q(triagem_realizada=True, status="Triagem realizada")
        ).distinct()
        solicitacoes_contrato = SolicitacaoContrato.objects.operacionais().exclude(status="Onboarding").filter(
            lider_contrato=user,
            status="Solicitação de contratação"
        ).distinct()
        solicitacoes_os = SolicitacaoOrdemServico.objects.operacionais().filter(
            solicitante=user
        ).exclude(status__in=["aprovada", "reprovada", "finalizada"]).distinct()

        bms_pendentes = BM.objects.filter(
            Q(contrato__lider_contrato=user)
            | Q(os__lider_contrato=user)
        ).filter(
            Q(status_coordenador="pendente", status_gerente="pendente")
            | (Q(aprovacao_pagamento="pendente") & bm_operational_approval_query())
        ).exclude(
            Q(status_coordenador="reprovado") | Q(status_gerente="reprovado")
        ).select_related(
            "contrato",
            "contrato__empresa_terceira",
            "evento",
            "os",
        ).order_by("-data_pagamento").distinct()

        eventos_proximos = eventos_operacionais().filter(
            data_prevista__gte=hoje,
            data_prevista__lte=limite,
            data_entrega__isnull=True,
            contrato_terceiro__isnull=False,
            contrato_terceiro__lider_contrato=user
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_prevista")

        # Entregas atrasadas
        entregas_atrasadas = eventos_operacionais().filter(
            data_prevista__lt=hoje,
            data_entrega__isnull=True,
            contrato_terceiro__isnull=False,
            contrato_terceiro__lider_contrato=user
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_prevista")

        eventos_para_avaliar = eventos_operacionais().filter(
            realizado=True,
            avaliacoes__isnull=True,
            contrato_terceiro__isnull=False,
            contrato_terceiro__lider_contrato=user
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_entrega")

        contratos_vencendo = build_home_contracts_vencendo_queryset(
            ContratoTerceiros.objects.filter(lider_contrato=user),
            limite_contrato,
        )

        os_em_aberto = OS.objects.filter(
            status__in=["em_execucao", "paralizada"],
            lider_contrato=user
        ).select_related(
            "contrato",
            "contrato__empresa_terceira"
        ).order_by("prazo_execucao")

        attach_home_sla_displays(solicitacoes_prospeccao, solicitacoes_contrato, solicitacoes_os)
        solicitacoes_prospeccao = sort_home_items_by_sla_priority(solicitacoes_prospeccao)
        solicitacoes_contrato = sort_home_items_by_sla_priority(solicitacoes_contrato)
        solicitacoes_os = sort_home_items_by_sla_priority(solicitacoes_os)
        bms_pendentes = attach_bm_home_sla_displays(bms_pendentes)

        context.update({
            "painel_titulo": "Painel do Lider de Contratos",
            "solicitacoes_prospeccao": solicitacoes_prospeccao,
            "solicitacoes_contrato": solicitacoes_contrato,
            "solicitacoes_os": solicitacoes_os,
            "bms_pendentes": bms_pendentes,
            "eventos_proximos": eventos_proximos,
            "entregas_atrasadas": entregas_atrasadas,
            "eventos_para_avaliar": eventos_para_avaliar,
            "contratos_vencendo": contratos_vencendo,
            "os_em_aberto": os_em_aberto,
            "is_lider": is_lider,
            "today": hoje,
        })

    # ==================== GERENTE ====================
    elif is_gerente:
        centros_gerente = getattr(user, "centros", None)
        centros_ids = centros_gerente.values_list("id", flat=True) if centros_gerente else []

        solicitacoes_prospeccao = SolicitacaoProspeccao.objects.operacionais().exclude(status="Onboarding").filter(
            coordenador__centros__in=centros_ids
        ).exclude(status__in=excluded_pending_request_statuses).distinct()

        solicitacoes_contratos = SolicitacaoContrato.objects.operacionais().exclude(status="Onboarding").filter(
            coordenador__centros__in=centros_ids
        ).exclude(status__in=excluded_pending_request_statuses).distinct()

        solicitacoes_os = SolicitacaoOrdemServico.objects.operacionais().filter(
            coordenador__centros__in=centros_ids
        ).exclude(status__in=["finalizada","reprovada"]).distinct()

        bms_pendentes = BM.objects.filter(
            contrato__coordenador__centros__in=centros_ids,
            status_coordenador="pendente",
            status_gerente="pendente"
        ).select_related("contrato", "contrato__empresa_terceira").order_by("-data_pagamento")

        eventos_proximos = eventos_operacionais().filter(
            data_prevista__range=[hoje, limite],
            realizado=False,
            contrato_terceiro__coordenador__centros__in=centros_ids
        ).order_by("data_prevista").distinct()

        eventos_para_avaliar = eventos_operacionais().filter(
            contrato_terceiro__coordenador__centros__in=centros_ids,
            realizado=True,
            avaliacoes__isnull=True
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_entrega")

        os_em_aberto = OS.objects.filter(
            status__in=["em_execucao", "paralizada"],
            coordenador__centros__in=centros_ids
        ).select_related(
            "contrato",
            "contrato__empresa_terceira"
        ).order_by("prazo_execucao")

        attach_home_sla_displays(solicitacoes_prospeccao, solicitacoes_contratos, solicitacoes_os)
        solicitacoes_prospeccao = sort_home_items_by_sla_priority(solicitacoes_prospeccao)
        solicitacoes_contratos = sort_home_items_by_sla_priority(solicitacoes_contratos)
        solicitacoes_os = sort_home_items_by_sla_priority(solicitacoes_os)
        bms_pendentes = attach_bm_home_sla_displays(bms_pendentes)

        contratos_vencendo = build_home_contracts_vencendo_queryset(
            ContratoTerceiros.objects.filter(coordenador__centros__in=centros_ids),
            limite_contrato,
        )

        # Entregas atrasadas dos centros do gerente
        eventos_atrasados = eventos_operacionais().filter(
            contrato_terceiro__coordenador__centros__in=centros_ids,
            data_prevista__lt=hoje,
            realizado=False,
            contrato_terceiro__isnull=False,
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_prevista").distinct()

        context.update({
            "painel_titulo": "Painel da Gerência",
            "solicitacoes_prospeccao": solicitacoes_prospeccao,
            "solicitacoes_contrato": solicitacoes_contratos,
            "solicitacoes_os": solicitacoes_os,
            "bms_pendentes": bms_pendentes,
            "eventos_proximos": eventos_proximos,
            "eventos_atrasados": eventos_atrasados,
            "eventos_proximos": eventos_proximos,
            "eventos_para_avaliar": eventos_para_avaliar,
            "contratos_vencendo":contratos_vencendo,
            "os_em_aberto": os_em_aberto,
            "today": hoje,
        })

    # ==================== GERENTE TÉCNICO E LIDER DE CONTRATO ====================
    elif is_gerente_lider:
        centros_gerente = getattr(user, "centros", None)
        centros_ids = centros_gerente.values_list("id", flat=True) if centros_gerente else []
        gerente_lider_contract_scope = (
            Q(coordenador__centros__in=centros_ids)
            | Q(coordenadores__centros__in=centros_ids)
            | Q(lider_contrato=user)
        )

        solicitacoes_prospeccao = SolicitacaoProspeccao.objects.operacionais().exclude(status="Onboarding").filter(
            Q(coordenador__centros__in=centros_ids) | Q(lider_contrato=user)
        ).exclude(status__in=excluded_pending_request_statuses).distinct()

        solicitacoes_contratos = SolicitacaoContrato.objects.operacionais().exclude(status="Onboarding").filter(
            Q(coordenador__centros__in=centros_ids) | Q(lider_contrato=user)
        ).exclude(status__in=excluded_pending_request_statuses).distinct()

        solicitacoes_os = SolicitacaoOrdemServico.objects.operacionais().filter(
            Q(coordenador__centros__in=centros_ids) | Q(lider_contrato=user)
        ).exclude(status__in=["finalizada","reprovada"]).distinct()

        bms_pendentes = BM.objects.filter(
            Q(contrato__lider_contrato=user)
            | Q(os__lider_contrato=user)
        ).filter(
            Q(status_coordenador="pendente", status_gerente="pendente")
            | (Q(aprovacao_pagamento="pendente") & bm_operational_approval_query())
        ).exclude(
            Q(status_coordenador="reprovado") | Q(status_gerente="reprovado")
        ).select_related(
            "contrato",
            "contrato__empresa_terceira"
        ).order_by("-data_pagamento").distinct()

        eventos_proximos = eventos_operacionais().filter(
            data_prevista__range=[hoje, limite],
            realizado=False,
            contrato_terceiro__isnull=False,
        ).filter(
            Q(contrato_terceiro__coordenador__centros__in=centros_ids)
            | Q(contrato_terceiro__coordenadores__centros__in=centros_ids)
            | Q(contrato_terceiro__lider_contrato=user)
        ).order_by("data_prevista").distinct()

        eventos_para_avaliar = eventos_operacionais().filter(
            realizado=True,
            avaliacoes__isnull=True,
            contrato_terceiro__isnull=False,
        ).filter(
            Q(contrato_terceiro__coordenador__centros__in=centros_ids)
            | Q(contrato_terceiro__coordenadores__centros__in=centros_ids)
            | Q(contrato_terceiro__lider_contrato=user)
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_entrega")

        os_em_aberto = OS.objects.filter(
            Q(coordenador__centros__in=centros_ids) | Q(lider_contrato=user),
            status__in=["em_execucao", "paralizada"]
        ).select_related(
            "contrato",
            "contrato__empresa_terceira"
        ).order_by("prazo_execucao")

        attach_home_sla_displays(solicitacoes_prospeccao, solicitacoes_contratos, solicitacoes_os)
        solicitacoes_prospeccao = sort_home_items_by_sla_priority(solicitacoes_prospeccao)
        solicitacoes_contratos = sort_home_items_by_sla_priority(solicitacoes_contratos)
        solicitacoes_os = sort_home_items_by_sla_priority(solicitacoes_os)
        bms_pendentes = attach_bm_home_sla_displays(bms_pendentes)

        contratos_vencendo = build_home_contracts_vencendo_queryset(
            ContratoTerceiros.objects.filter(gerente_lider_contract_scope),
            limite_contrato,
        )

        # Entregas atrasadas dos centros do gerente
        entregas_atrasadas = eventos_operacionais().filter(
            data_prevista__lt=hoje,
            data_entrega__isnull=True,
            contrato_terceiro__isnull=False,
        ).filter(
            Q(contrato_terceiro__coordenador__centros__in=centros_ids)
            | Q(contrato_terceiro__coordenadores__centros__in=centros_ids)
            | Q(contrato_terceiro__lider_contrato=user)
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_prevista").distinct()

        context.update({
            "painel_titulo": "Painel da Gerência",
            "solicitacoes_prospeccao": solicitacoes_prospeccao,
            "solicitacoes_contrato": solicitacoes_contratos,
            "solicitacoes_os": solicitacoes_os,
            "bms_pendentes": bms_pendentes,
            "eventos_proximos": eventos_proximos,
            "entregas_atrasadas":entregas_atrasadas,
            "eventos_para_avaliar":eventos_para_avaliar,
            "contratos_vencendo": contratos_vencendo,
            "os_em_aberto": os_em_aberto,
            "today": hoje,
        })

    #===================== GERENTE DE CONTRATO ==========
    elif is_gerente_contrato:
        """centros_gerente = getattr(user, "centros", None)
        centros_ids = centros_gerente.values_list("id", flat=True) if centros_gerente else []"""

        solicitacoes_prospeccao = SolicitacaoProspeccao.objects.operacionais().exclude(status="Onboarding").filter(
            lider_contrato__grupo__in=["lider_contrato", "gerente_contrato", "gerente_lider"]
        ).filter(
            Q(status="Solicitação de prospecção") |
            Q(triagem_realizada=True, status="Triagem realizada") |
            Q(status__in=["Aprovação Final", "Fornecedor selecionado"])
        ).exclude(status__in=excluded_pending_request_statuses).distinct()
        solicitacoes_contrato = SolicitacaoContrato.objects.operacionais().exclude(status="Onboarding").filter(
            lider_contrato__grupo__in=["lider_contrato", "gerente_contrato", "gerente_lider"]
        ).filter(
            Q(status="Solicitação de contratação")
            | Q(status="Aprovação Final")
            | (
                Q(status="Planejamento do Contrato")
                & Q(minuta_contrato__arquivo_contrato__isnull=False)
            )
        ).exclude(status__in=excluded_pending_request_statuses).distinct()
        solicitacoes_os = SolicitacaoOrdemServico.objects.operacionais().filter(
            lider_contrato__grupo__in=["lider_contrato", "gerente_contrato", "gerente_lider"],
            status__in=["pendente_gerente", "pendente_diretoria", "pendente_minuta_gerente"]
        ).distinct()

        aditivos_pendentes = AditivoContratoTerceiro.objects.operacionais().filter(
            Q(status_gerente="pendente")
            | (
                Q(status_gerente="aprovado")
                & Q(status_diretoria="aprovado")
                & Q(status_lider="pendente")
                & Q(arquivo_aditivo__isnull=False)
                & ~Q(arquivo_aditivo="")
            )
        ).select_related(
            "contrato",
            "contrato__empresa_terceira",
            "solicitado_por",
        ).distinct()

        eventos_proximos = eventos_operacionais().filter(
            data_prevista__gte=hoje,
            data_prevista__lte=limite,
            data_entrega__isnull=True,
            contrato_terceiro__isnull=False,
            contrato_terceiro__lider_contrato__grupo__in=["lider_contrato", "gerente_contrato", "gerente_lider"]
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_prevista")

        # Entregas atrasadas
        entregas_atrasadas = eventos_operacionais().filter(
            data_prevista__lt=hoje,
            data_entrega__isnull=True,
            contrato_terceiro__isnull=False,
            contrato_terceiro__lider_contrato__grupo__in=["lider_contrato", "gerente_contrato", "gerente_lider"]
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_prevista").distinct()

        contratos_vencendo = build_home_contracts_vencendo_queryset(
            ContratoTerceiros.objects.filter(
                lider_contrato__grupo__in=["lider_contrato", "gerente_contrato", "gerente_lider"]
            ),
            limite_contrato,
        )

        bms_pendentes = BM.objects.filter(
            Q(status_coordenador="pendente", status_gerente="pendente")
            | (Q(aprovacao_pagamento="pendente") & bm_operational_approval_query())
        ).filter(
            Q(contrato__lider_contrato__grupo__in=["lider_contrato", "gerente_contrato", "gerente_lider"])
            | Q(
                contrato__guarda_chuva=True,
                contrato__cod_projeto__lider_contrato__grupo__in=["lider_contrato", "gerente_contrato", "gerente_lider"],
            )
        ).exclude(
            Q(status_coordenador="reprovado") | Q(status_gerente="reprovado")
        ).select_related(
            "contrato",
            "contrato__empresa_terceira",
        ).order_by("-data_pagamento").distinct()

        os_em_aberto = OS.objects.filter(
            status__in=["em_execucao", "paralizada"],
            lider_contrato__grupo__in=["lider_contrato", "gerente_contrato", "gerente_lider"]
        ).select_related(
            "contrato",
            "contrato__empresa_terceira"
        ).order_by("prazo_execucao")

        attach_home_sla_displays(solicitacoes_prospeccao, solicitacoes_contrato, solicitacoes_os, aditivos_pendentes)
        solicitacoes_prospeccao = sort_home_items_by_sla_priority(solicitacoes_prospeccao)
        solicitacoes_contrato = sort_home_items_by_sla_priority(solicitacoes_contrato)
        solicitacoes_os = sort_home_items_by_sla_priority(solicitacoes_os)
        aditivos_pendentes = sort_home_items_by_sla_priority(aditivos_pendentes)
        bms_pendentes = attach_bm_home_sla_displays(bms_pendentes)

        context.update({
            "painel_titulo": "Painel da Gerência de Contratos",
            "solicitacoes_prospeccao": solicitacoes_prospeccao,
            "solicitacoes_contrato": solicitacoes_contrato,
            "solicitacoes_os": solicitacoes_os,
            "aditivos_pendentes": aditivos_pendentes,
            "bms_pendentes": bms_pendentes,
            "eventos_proximos": eventos_proximos,
            "entregas_atrasadas": entregas_atrasadas,
            "is_gerente_contrato": is_gerente_contrato,
            "contratos_vencendo": contratos_vencendo,
            "os_em_aberto": os_em_aberto,
            "today": hoje,
        })

    # ==================== DIRETORIA ====================
    elif is_diretoria:

        solicitacoes_prospeccao = SolicitacaoProspeccao.objects.operacionais().exclude(status="Onboarding").filter(
            Q(aprovacao_fornecedor_diretor="pendente")
        ).exclude(status__in=excluded_pending_request_statuses)

        solicitacoes_contratos = SolicitacaoContrato.objects.operacionais().exclude(status="Onboarding").filter(
            Q(aprovacao_fornecedor_diretor="pendente")
        ).exclude(status__in=excluded_pending_request_statuses)

        solicitacoes_os = SolicitacaoOrdemServico.objects.operacionais().filter(
            status__in=["pendente_gerente", "pendente_diretoria"],
            aprovacao_diretor="pendente",
        )

        aditivos_pendentes = AditivoContratoTerceiro.objects.operacionais().filter(
            status_diretoria="pendente"
        ).select_related(
            "contrato",
            "contrato__empresa_terceira",
            "solicitado_por",
        )

        # BM aprovados por Coordenador e Gerente mas pendentes na Diretoria
        bm_diretoria_pending_query = bm_operational_approval_query()
        if user_can_cover_gerente_contrato(user):
            bm_diretoria_pending_query |= Q(status_gerente="pendente") & ~bm_approvals.shared_query()

        bms_pendentes = BM.objects.filter(
            Q(aprovacao_pagamento="pendente")
        ).filter(
            bm_diretoria_pending_query
        ).exclude(
            Q(status_coordenador="reprovado") | Q(status_gerente="reprovado")
        ).select_related(
            "contrato",
            "contrato__empresa_terceira"
        ).order_by("-data_pagamento").distinct()

        # Entregas atrasadas (todas)
        entregas_atrasadas = eventos_operacionais().filter(
            data_prevista__lt=hoje,
            data_entrega__isnull=True,
            contrato_terceiro__isnull=False
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_prevista")

        contratos_vencendo = build_home_contracts_vencendo_queryset(
            ContratoTerceiros.objects.all(),
            limite_contrato,
        )

        # PrÃ³ximas entregas (10 dias)
        eventos_proximos = eventos_operacionais().filter(
            data_prevista__gte=hoje,
            data_prevista__lte=limite,
            data_entrega__isnull=True,
            contrato_terceiro__isnull=False
        ).select_related(
            "contrato_terceiro",
            "empresa_terceira"
        ).order_by("data_prevista")

        os_em_aberto = OS.objects.filter(
            status__in=["em_execucao", "paralizada"]
        ).select_related(
            "contrato",
            "contrato__empresa_terceira"
        ).order_by("prazo_execucao")

        if user_can_cover_gerente_contrato(user):
            solicitacoes_prospeccao = (
                solicitacoes_prospeccao
                | SolicitacaoProspeccao.objects.operacionais().exclude(status="Onboarding").filter(
                    Q(aprovacao_fornecedor_gerente="pendente")
                    | Q(status="Aprovação Final")
                ).exclude(status__in=excluded_pending_request_statuses)
            ).distinct()
            solicitacoes_contratos = (
                solicitacoes_contratos
                | SolicitacaoContrato.objects.operacionais().exclude(status="Onboarding").filter(
                    Q(aprovacao_fornecedor_gerente="pendente")
                    | Q(status="Aprovação Final")
                ).exclude(status__in=excluded_pending_request_statuses)
            ).distinct()
            solicitacoes_os = (
                solicitacoes_os
                | SolicitacaoOrdemServico.objects.operacionais().filter(
                    status__in=["pendente_gerente", "pendente_minuta_gerente"]
                )
            ).distinct()
            aditivos_pendentes = (
                aditivos_pendentes
                | AditivoContratoTerceiro.objects.operacionais().filter(
                    Q(status_gerente="pendente") | Q(status_lider="pendente")
                ).select_related(
                    "contrato",
                    "contrato__empresa_terceira",
                    "solicitado_por",
                )
            ).distinct()

        solicitacoes_prospeccao = solicitacoes_prospeccao.distinct()
        solicitacoes_contratos = solicitacoes_contratos.distinct()
        solicitacoes_os = solicitacoes_os.distinct()
        aditivos_pendentes = aditivos_pendentes.distinct()

        attach_home_sla_displays(solicitacoes_prospeccao, solicitacoes_contratos, solicitacoes_os, aditivos_pendentes)
        solicitacoes_prospeccao = sort_home_items_by_sla_priority(solicitacoes_prospeccao)
        solicitacoes_contratos = sort_home_items_by_sla_priority(solicitacoes_contratos)
        solicitacoes_os = sort_home_items_by_sla_priority(solicitacoes_os)
        aditivos_pendentes = sort_home_items_by_sla_priority(aditivos_pendentes)
        bms_pendentes = attach_bm_home_sla_displays(bms_pendentes)

        context.update({
            "painel_titulo": "Painel da Diretoria",
            "solicitacoes_prospeccao": solicitacoes_prospeccao,
            "solicitacoes_contrato": solicitacoes_contratos,
            "solicitacoes_os": solicitacoes_os,
            "aditivos_pendentes": aditivos_pendentes,
            "bms_pendentes": bms_pendentes,
            "entregas_atrasadas": entregas_atrasadas,
            "eventos_proximos": eventos_proximos,
            "is_diretoria": is_diretoria,
            "contratos_vencendo": contratos_vencendo,
            "os_em_aberto": os_em_aberto,
            "today": hoje,
        })

    # ==================== FINANCEIRO ====================
    elif is_financeiro:
        context.update(build_financial_home_context(request))


    if user.is_authenticated and user.grupo in {'lider_contrato','gerente_lider','gerente_contrato'}:
        current=list(context.get('bms_pendentes',[]))
        known={bm.pk for bm in current}
        extra=list(BM.objects.filter(bm_approvals.pending_query(user)).exclude(pk__in=known).select_related(
            'contrato','contrato__empresa_terceira','evento__contrato_terceiro','contrato__cod_projeto'))
        context['bms_pendentes']=current+attach_bm_home_sla_displays(extra)
    if bm_cycles.enabled() and user.grupo in bm_cycles.RESPONSIBLE_ROLES|{'diretoria'}:
        from .financial_queries import cycle_stage_query
        current=list(context.get('bms_pendentes',[]))
        extra=BM.objects.filter(cycle_stage_query(['gerencia'] if user.grupo in bm_cycles.RESPONSIBLE_ROLES else ['diretoria']))
        if user.grupo in bm_cycles.RESPONSIBLE_ROLES:
            extra=bm_cycles.apply_filter(extra,manager=user)
        context['bms_pendentes']=current+list(extra.exclude(pk__in=[bm.pk for bm in current]))
    if bm_cycles.enabled():
        from .bm_cycle_views import info as cycle_info
        for bm in context.get('bms_pendentes',[]):
            bm.ciclo_contexto=cycle_info(bm,user)
    return render(request, "home.html", context)


@login_required
def enviar_report_suprimento(request):
    if request.user.grupo != "suprimento":
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    if request.method != "POST":
        return redirect("home")

    if not request.user.email:
        messages.error(request, "Seu usuário não possui e-mail cadastrado.")
        return redirect("home")

    assunto = "Report semanal de suprimentos"
    html_content = normalize_email_text(build_weekly_supply_report(request.user))
    mensagem = normalize_email_text(strip_tags(html_content))

    try:
        email = EmailMultiAlternatives(
            subject=normalize_email_text("Report Semanal de Suprimentos"),
            body=mensagem,
            from_email=FROM_EMAIL,
            to=[request.user.email],
        )
        email.attach_alternative(html_content, "text/html")
        email.send()
        messages.success(request, f"Report enviado para {request.user.email}.")
    except Exception as exc:
        messages.error(request, f"Não foi possível enviar o report: {exc}")

    return redirect("home")



def logout(request):
    return render(request, 'logged_out.html')


@login_required
def lista_contratos(request):
    show_encerrados = request.GET.get("show_encerrados") in {"1", "true", "on"}
    if request.user.grupo in ['suprimento', 'financeiro', 'diretoria']:
        contratos = Contrato.objects.all()
    elif request.user.grupo == 'coordenador':
        contratos = Contrato.objects.filter(
            Q(coordenador=request.user) | Q(coordenadores=request.user)
        ).distinct()
    elif request.user.grupo == 'lider_contrato':
        contratos = Contrato.objects.filter(lider_contrato=request.user)
    elif request.user.grupo == 'gerente':
        contratos = Contrato.objects.filter(
            Q(coordenador__centros__in=request.user.centros.all()) |
            Q(coordenadores__centros__in=request.user.centros.all())
        ).distinct()
    elif request.user.grupo == 'gerente_lider':
        contratos = Contrato.objects.filter(
            Q(coordenador__centros__in=request.user.centros.all()) |
            Q(coordenadores__centros__in=request.user.centros.all())
        ).distinct()
    elif request.user.grupo == 'gerente_contrato':
        contratos = Contrato.objects.filter(lider_contrato__grupo='lider_contrato')
    else:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    search_query = request.GET.get('search', '').strip()
    if search_query:
        contratos = contratos.filter(
            Q(cod_projeto__icontains=search_query) |
            Q(coordenador__username__icontains=search_query) |
            Q(coordenadores__username__icontains=search_query) |
            Q(cliente__nome__icontains=search_query) |
            Q(status__icontains=search_query)
        ).distinct()

    if not show_encerrados:
        contratos = contratos.exclude(status='encerrado')

    contratos = contratos.order_by('-data_inicio').prefetch_related("cliente", "coordenador", "lider_contrato")

    paginator = Paginator(contratos, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'page_obj': page_obj,
        'search_query': search_query,
        'show_encerrados': show_encerrados,
    }
    return render(request, 'gestao_contratos/lista_contratos.html', context)



@login_required
def lista_clientes(request):
    # Filtro inicial por grupo
    if request.user.grupo in ['suprimento', 'financeiro', 'diretoria']:
        clientes = Cliente.objects.all()
        """elif request.user.grupo == 'coordenador':
            clientes = Cliente.objects.filter(contratos__coordenador=request.user).distinct()
        elif request.user.grupo == 'lider_contrato':
            clientes = Cliente.objects.filter(contratos__lider_contrato=request.user).distinct()
        elif request.user.grupo == 'gerente':
            clientes = Cliente.objects.filter(
                contratos__coordenador__centros__in=request.user.centros.all()
            ).distinct()
        elif request.user.grupo == 'gerente_contrato':
            clientes = Cliente.objects.filter(
                contratos__lider_contrato__grupo='lider_contrato'
            ).distinct()"""
    else:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    # Campo de busca
    search_query = request.GET.get('search', '').strip()
    if search_query:
        clientes = clientes.filter(
            Q(nome__icontains=search_query) |
            Q(cpf_cnpj__icontains=search_query) |
            Q(endereco__icontains=search_query)
        )

    # Ordenação e paginação
    clientes = clientes.order_by('nome')
    paginator = Paginator(clientes, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'page_obj': page_obj,
        'search_query': search_query,
    }
    return render(request, 'gestao_contratos/lista_clientes.html', context)


@login_required
def lista_contratos_fornecedor(request):
    show_encerrados = request.GET.get("show_encerrados") in {"1", "true", "on"}
    # Filtragem base por grupo de usuário
    if request.user.grupo in ['suprimento', 'financeiro', 'diretoria']:
        contratos = ContratoTerceiros.objects.all()
    elif request.user.grupo == 'coordenador':
        contratos = ContratoTerceiros.objects.filter(
            Q(coordenador=request.user) | Q(coordenadores=request.user)
        ).distinct()
    elif request.user.grupo == 'lider_contrato':
        contratos = ContratoTerceiros.objects.filter(lider_contrato=request.user)
    elif request.user.grupo == 'gerente':
        contratos = ContratoTerceiros.objects.filter(
            Q(coordenador__centros__in=request.user.centros.all()) |
            Q(coordenadores__centros__in=request.user.centros.all()) |
            Q(lider_contrato=request.user)
        ).distinct()
    elif request.user.grupo == 'gerente_lider':
        contratos = ContratoTerceiros.objects.filter(
            Q(coordenador__centros__in=request.user.centros.all()) |
            Q(coordenadores__centros__in=request.user.centros.all()) |
            Q(lider_contrato=request.user)
        ).distinct()
    elif request.user.grupo == 'gerente_contrato':
        contratos = ContratoTerceiros.objects.filter(
            lider_contrato__grupo__in=['lider_contrato','gerente_contrato', 'gerente_lider']
        )
    else:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    # Campo de busca
    search_query = request.GET.get('search', '').strip()
    if search_query:
        contratos = contratos.filter(
            Q(cod_projeto__cod_projeto__icontains=search_query) |
            Q(num_contrato__icontains=search_query) |
            Q(cod_projeto__cliente__nome__icontains=search_query) |
            Q(empresa_terceira__nome__icontains=search_query) |
            Q(coordenador__username__icontains=search_query) |
            Q(coordenadores__username__icontains=search_query) |
            Q(lider_contrato__username__icontains=search_query) |
            Q(status__icontains=search_query) |
            Q(valor_total__icontains=search_query)
        ).distinct()

    if not show_encerrados:
        contratos = contratos.exclude(status='encerrado')

    # Ordenar e paginar
    contratos = contratos.order_by('-data_inicio').prefetch_related(
        "cod_projeto__cliente", "empresa_terceira", "coordenador", "lider_contrato",
    )
    paginator = Paginator(contratos, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'page_obj': page_obj,
        'search_query': search_query,
        'show_encerrados': show_encerrados,
    }

    return render(request, 'gestao_contratos/lista_contratos_fornecedores.html', context)


@login_required
def lista_contratos_guarda_chuva(request):
    # Filtragem base por grupo de usuário
    if request.user.grupo in ['suprimento', 'financeiro', 'diretoria', 'coordenador', 'lider_contrato', 'gerente', 'gerente_lider', 'gerente_contrato']:
        contratos = ContratoTerceiros.objects.filter(guarda_chuva=True)
    else:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    # Campo de busca
    search_query = request.GET.get('search', '').strip()
    if search_query:
        contratos = contratos.filter(
            Q(cod_projeto__cod_projeto__icontains=search_query) |
            Q(num_contrato__icontains=search_query) |
            Q(cod_projeto__cliente__nome__icontains=search_query) |
            Q(empresa_terceira__nome__icontains=search_query) |
            Q(coordenador__username__icontains=search_query) |
            Q(status__icontains=search_query) |
            Q(valor_total__icontains=search_query)
        )

    # Ordenar e paginar
    contratos = contratos.order_by('-data_inicio')
    paginator = Paginator(contratos, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'page_obj': page_obj,
        'search_query': search_query,
    }

    return render(request, 'gestao_contratos/lista_contratos_guarda_chuva.html', context)


@login_required
def lista_fornecedores(request):
    # Filtro base por grupo de usuário
    if request.user.grupo in ['suprimento', 'financeiro', 'diretoria']:
        fornecedores = EmpresaTerceira.objects.all()
    elif request.user.grupo == 'coordenador':
        fornecedores = EmpresaTerceira.objects.filter(
            Q(contratos__coordenador=request.user) |
            Q(contratos__coordenadores=request.user) |
            Q(contratos__os_cadastrada__status__in=['em_execucao', 'finalizada', 'paralizada']) &
            Q(contratos__os_cadastrada__coordenador=request.user)
        ).distinct()
    elif request.user.grupo == 'lider_contrato':
        fornecedores = EmpresaTerceira.objects.filter(
            Q(contratos__lider_contrato=request.user) |
            Q(contratos__os_cadastrada__status__in=['em_execucao', 'finalizada', 'paralizada']) &
            Q(contratos__os_cadastrada__lider_contrato=request.user)
        ).distinct()
    elif request.user.grupo == 'gerente':
        fornecedores = EmpresaTerceira.objects.filter(
            Q(contratos__coordenador__centros__in=request.user.centros.all()) |
            Q(contratos__coordenadores__centros__in=request.user.centros.all()) |
            Q(contratos__os_cadastrada__status__in=['em_execucao', 'finalizada', 'paralizada']) &
            Q(contratos__os_cadastrada__coordenador__centros__in=request.user.centros.all())
        ).distinct()
    elif request.user.grupo == 'gerente_lider':
        fornecedores = EmpresaTerceira.objects.filter(
            Q(contratos__coordenador__centros__in=request.user.centros.all()) |
            Q(contratos__coordenadores__centros__in=request.user.centros.all()) |
            Q(contratos__os_cadastrada__status__in=['em_execucao', 'finalizada', 'paralizada']) &
            Q(contratos__os_cadastrada__coordenador__centros__in=request.user.centros.all())
        ).distinct()
    elif request.user.grupo == 'gerente_contrato':
        fornecedores = EmpresaTerceira.objects.filter(
            Q(contratos__lider_contrato__grupo='lider_contrato') |
            Q(contratos__os_cadastrada__status__in=['em_execucao', 'finalizada', 'paralizada']) &
            Q(contratos__os_cadastrada__lider_contrato__grupo='lider_contrato')
        ).distinct()
    else:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    # Campo de busca
    search_query = request.GET.get('search', '').strip()
    if search_query:
        fornecedores = fornecedores.filter(
            Q(nome__icontains=search_query) |
            Q(cpf_cnpj__icontains=search_query) |
            Q(email__icontains=search_query) |
            Q(municipio__icontains=search_query) |
            Q(estado__icontains=search_query)
        )

    guarda_chuva = request.GET.get('guarda_chuva')
    if guarda_chuva == '1':
        fornecedores = fornecedores.filter(contratos__guarda_chuva=True)

    fornecedores = fornecedores.order_by('nome')

    # Criar indicadores para cada fornecedor
    indicadores_dict = {
        ind.empresa_terceira_id: ind
        for ind in Indicadores.objects.filter(
            empresa_terceira__in=fornecedores
        )
    }

    # Ordenação e paginação
    paginator = Paginator(fornecedores, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'page_obj': page_obj,
        'search_query': search_query,
        'guarda_chuva': guarda_chuva,
        'indicadores': indicadores_dict,
    }

    return render(request, 'gestao_contratos/lista_fornecedores.html', context)

@login_required
def cadastrar_fornecedor(request):
    if request.user.grupo not in ["lider_contrato", "suprimento", "gerente_lider", "gerente_contrato"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")
    if request.method == "POST":
        form = FornecedorForm(request.POST)
        if form.is_valid():
            fornecedor = form.save()

            suprimentos = User.objects.filter(grupo="suprimento", is_active=True).values_list("email", flat=True)

            if suprimentos:
                assunto = "Novo fornecedor cadastrado"
                mensagem = (
                    f"Um novo fornecedor foi cadastrado no sistema.\n\n"
                    f"Fornecedor: {fornecedor.nome}\n"
                    f"CNPJ/CPF: {fornecedor.cpf_cnpj}\n"
                    f"Cadastrado por: {request.user.get_full_name() or request.user.username}\n"
                    "Acesse o sistema HIDROGestão e complete o cadastro.\n"
                    "https://hidrogestao.pythonanywhere.com/"
                )
                try:
                    send_mail(
                        assunto, mensagem,
                        FROM_EMAIL,
                        list(suprimentos),
                        fail_silently=False,
                    )
                except Exception as e:
                    messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")

            return JsonResponse({
                "id": fornecedor.id,
                "nome": fornecedor.nome
            })
        return JsonResponse({"errors": form.errors}, status=400)

    return JsonResponse({"errors": {"__all__": ["Método inválido."]}}, status=405)


@login_required
def cadastrar_cliente_ajax(request):
    if request.user.grupo not in ["lider_contrato", "suprimento", "gerente_lider", "gerente_contrato"]:
        return JsonResponse({"errors": {"__all__": ["Você não tem permissão para isso."]}}, status=403)

    if request.method == "POST":
        form = ClienteForm(request.POST)
        if form.is_valid():
            cliente = form.save()
            return JsonResponse({
                "id": cliente.id,
                "nome": cliente.nome,
            })
        return JsonResponse({"errors": form.errors}, status=400)

    return JsonResponse({"errors": {"__all__": ["Método inválido."]}}, status=405)


@login_required
def cadastrar_nf_cliente(request, pk):
    if request.user.grupo not in ["financeiro", "suprimento"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    contrato = get_object_or_404(Contrato, pk=pk)

    if request.method == "POST":
        form = NFClienteForm(request.POST, request.FILES)
        if form.is_valid():
            nf = form.save(commit=False)
            nf.contrato = contrato
            nf.inserido_por = request.user
            nf.save()

            messages.success(request, "Nota Fiscal cadastrada com sucesso!")
        else:
            messages.error(request, "Erro ao salvar Nota Fiscal. Verifique os campos.")

    return redirect("contrato_cliente_detalhe", pk=pk)


@login_required
@object_access(Contrato)
def contrato_cliente_detalhe(request, pk):
    contrato = get_object_or_404(Contrato, pk=pk)

    # ---- Buscar eventos ligados a esse contrato ----
    eventos = Evento.objects.filter(contrato_terceiro__cod_projeto=contrato)

    total_contrato = contrato.valor_total or 0

    # Planejamento por origem; caixa por movimentos e contrato financeiro da NF.
    suppliers={}
    for name,amount in eventos.values_list('empresa_terceira__nome','valor_previsto'):
        suppliers.setdefault(name or 'Sem fornecedor',[Decimal('0'),Decimal('0')])[0]+=amount or Decimal('0')
    for name,amount in OS.objects.filter(cod_projeto=contrato).values_list('contrato__empresa_terceira__nome','valor'):
        suppliers.setdefault(name or 'Sem fornecedor',[Decimal('0'),Decimal('0')])[0]+=amount or Decimal('0')
    from .models import PagamentoNF
    project_nfs = fq.financial_nfs().filter(finance_project_id=contrato.pk)
    for row in PagamentoNF.objects.filter(nf_id__in=project_nfs.values('pk')).values('nf__contrato__empresa_terceira__nome').annotate(total=Sum(pq.signed_cents())):
        suppliers.setdefault(row['nf__contrato__empresa_terceira__nome'] or 'Sem fornecedor',[Decimal('0'),Decimal('0')])[1]+=pq.money(row['total'])
    resumo=pd.DataFrame([(name,*amounts) for name,amounts in suppliers.items()],columns=['empresa_terceira__nome','valor_previsto','valor_pago'])
    total_previsto=sum((v[0] for v in suppliers.values()),Decimal('0'))
    total_pago=sum((v[1] for v in suppliers.values()),Decimal('0'))

    # ---- Calcular percentuais ----
    if total_contrato > 0:
        perc_previsto = (total_previsto / total_contrato) * 100
        perc_pago = (total_pago / total_contrato) * 100
        perc_restante = 100 - max(perc_previsto, perc_pago)
    else:
        perc_previsto = perc_pago = perc_restante = 0

    # ---- Cores diferentes para cada fornecedor ----
    fornecedores = resumo['empresa_terceira__nome'].tolist()
    cores = px.colors.qualitative.Plotly * (len(fornecedores) // 10 + 1)

    # ---- Gráfico de barras ----
    fig = go.Figure()

    # Barra 1: Valor total do contrato
    fig.add_trace(go.Bar(
        x=['Valor Total do Contrato'],
        y=[total_contrato],
        name='Total do Contrato',
        text=[f"R$ {total_contrato:,.2f}"],
        textposition='inside',
        marker_color='#007bff'
    ))

    # Barras empilhadas: Valor Previsto por fornecedor
    for i, row in enumerate(resumo.itertuples()):
        fig.add_trace(go.Bar(
            x=['Valor Previsto para Fornecedores'],
            y=[row.valor_previsto],
            name=f"{row.empresa_terceira__nome}",
            text=[f"R$ {row.valor_previsto:,.2f}"],
            textposition='inside',
            hovertemplate=f"<b>{row.empresa_terceira__nome}</b><br>Previsto: R$ %{{y:,.2f}}<extra></extra>",
            marker_color=cores[i]
        ))

    # Barras empilhadas: Valor Pago por fornecedor
    for i, row in enumerate(resumo.itertuples()):
        fig.add_trace(go.Bar(
            x=['Valor Pago a Fornecedores'],
            y=[row.valor_pago],
            name=f"PAGO - {row.empresa_terceira__nome}",
            text=[f"R$ {row.valor_pago:,.2f}"],
            textposition='inside',
            hovertemplate=f"<b>{row.empresa_terceira__nome}</b><br>Pago: R$ %{{y:,.2f}}<extra></extra>",
            marker_color=cores[i]
        ))

    # ---- Adicionar valor total no topo das barras empilhadas ----
    if not resumo.empty:
        fig.add_annotation(
            x='Valor Previsto para Fornecedores',
            y=total_previsto,
            text=f"R$ {total_previsto:,.2f}",
            showarrow=False,
            yshift=10,
            font=dict(size=12, color='black')
        )
        fig.add_annotation(
            x='Valor Pago a Fornecedores',
            y=total_pago,
            text=f"R$ {total_pago:,.2f}",
            showarrow=False,
            yshift=10,
            font=dict(size=12, color='black')
        )

    fig.update_layout(
        title=f'Resumo Financeiro do Contrato ({contrato.cod_projeto})',
        yaxis_title='Valor (R$)',
        xaxis_title='Categoria',
        template='plotly_white',
        barmode='stack',
        height=500,
        legend=dict(orientation="h", y=-0.3, x=0)
    )

    grafico_contrato = fig.to_html(full_html=False)

    # ---- Texto com resumo percentual ----
    resumo_percentual = {
        'pago': round(perc_pago, 1),
        'previsto': round(perc_previsto, 1),
        'restante': round(perc_restante, 1)
    }

    # ---- Listagem das NFs já cadastradas para esse contrato ----
    open_modal_nf = False
    form_nf = NFClienteForm()
    nf_list = contrato.nota_fiscal.all().order_by("-data_emissao")


    # ---- Controle de edição ----
    if request.user.grupo == "suprimento":
        forms_edit = {}
        for nf in nf_list:
            forms_edit[nf.id] = NFClienteForm(instance=nf, prefix=f"edit_{nf.id}")
        # POST vindo do modal de NF
        if request.method == "POST" and request.user.is_authenticated and "submit_nf" in request.POST:
            form_nf = NFClienteForm(request.POST, request.FILES)
            if form_nf.is_valid():
                nf = form_nf.save(commit=False)
                nf.contrato = contrato
                nf.inserido_por = request.user
                nf.save()
                messages.success(request, "Nota Fiscal cadastrada com sucesso!")
                return redirect("contrato_cliente_detalhe", pk=pk)
            else:
                open_modal_nf = True
                messages.error(request, "Erro ao cadastrar Nota Fiscal. Verifique os campos abaixo.")

        # POST do formulário do contrato
        if request.method == "POST" and request.user.is_authenticated and "submit_contrato" in request.POST:
            form = ContratoForm(request.POST, instance=contrato)
            if form.is_valid():
                form.save()
                messages.success(request, "Contrato atualizado com sucesso!")
                return redirect("lista_contratos")
            else:
                messages.error(request, "Erro ao atualizar contrato.")
        else:
            form = ContratoForm(instance=contrato)

        return render(request, 'contratos/contrato_detail_edit.html', {
            'form': form,
            'contrato': contrato,
            'grafico_contrato': grafico_contrato,
            'resumo_percentual': resumo_percentual,
            'form_nf': form_nf,
            'nf_list': nf_list,
            'open_modal_nf': open_modal_nf,
            'forms_edit': forms_edit,
        })

    if request.user.grupo in ["financeiro"]:
        forms_edit = {}
        for nf in nf_list:
            forms_edit[nf.id] = NFClienteForm(instance=nf, prefix=f"edit_{nf.id}")
        if request.method == "POST" and request.user.is_authenticated:
            # executa validação do form vindo do modal
            form_nf = NFClienteForm(request.POST, request.FILES)
            if form_nf.is_valid():
                nf = form_nf.save(commit=False)
                nf.contrato = contrato
                nf.inserido_por = request.user
                nf.save()
                messages.success(request, "Nota Fiscal cadastrada com sucesso!")
                return redirect("contrato_cliente_detalhe", pk=pk)
            else:
                # manter o modal aberto e mostrar erros
                open_modal_nf = True
                messages.error(request, "Erro ao cadastrar Nota Fiscal. Verifique os campos e corrija os erros abaixo.")

        return render(request, "contratos/contrato_detail.html", {
            'contrato': contrato,
            'grafico_contrato': grafico_contrato,
            'resumo_percentual': resumo_percentual,
            'form_nf': form_nf,
            'nf_list': nf_list,
            'open_modal_nf': open_modal_nf,
            'forms_edit': forms_edit,
        })

    return render(request, "contratos/contrato_detail.html", {
        'contrato': contrato,
        'grafico_contrato': grafico_contrato,
        'resumo_percentual': resumo_percentual,
        'nf_list': nf_list,
    })


@login_required
def editar_nf_cliente(request, pk):
    nf = get_object_or_404(NFCliente, pk=pk)

    if request.user.grupo not in ["suprimento","financeiro"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    if request.method == "POST":
        prefix = f"edit_{nf.id}"
        form = NFClienteForm(request.POST, request.FILES, instance=nf, prefix=prefix)

        if form.is_valid():
            form.save()
            messages.success(request, "NF atualizada com sucesso!")
        else:
            print("ERROS AO EDITAR NF:", form.errors)
            messages.error(request, "Erro ao atualizar a Nota Fiscal.")

    return redirect("contrato_cliente_detalhe", pk=nf.contrato.pk)




@login_required
@require_POST
def excluir_nf_cliente(request, pk):
    nf = get_object_or_404(NFCliente, pk=pk)

    if request.user.grupo not in ["financeiro", "suprimento"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    contrato_pk = nf.contrato.pk
    nf.delete()
    messages.success(request, "Nota Fiscal excluÃ­da com sucesso!")

    return redirect("contrato_cliente_detalhe", pk=contrato_pk)


@login_required
@object_access(ContratoTerceiros)
def contrato_fornecedor_detalhe(request, pk):
    contrato = get_object_or_404(ContratoTerceiros, pk=pk)
    fornecedor = contrato.empresa_terceira

    if request.user.grupo == "gerente_lider" and not can_gerente_lider_access_supplier_contract(request.user, contrato):
        messages.error(request, "Você não tem permissão para isso.")
        return redirect("home")

    indicadores_geral = Indicadores(empresa_terceira=fornecedor)
    indicadores_contrato = contrato
    contratos_fornecedor = ContratoTerceiros.objects.filter(
        empresa_terceira=contrato.empresa_terceira,
        status='ativo'
    )

    ordens_servico = OS.objects.filter(
        contrato=contrato
    ).order_by('-criado_em')


    proposta_fornecedor = None
    if contrato.prospeccao and contrato.prospeccao.fornecedor_escolhido:
        proposta_fornecedor = contrato.prospeccao.propostas.filter(
            fornecedor=contrato.prospeccao.fornecedor_escolhido
        ).first()

    eventos = Evento.objects.filter(contrato_terceiro=contrato).order_by("data_prevista")
    aditivos = contrato.aditivos.select_related(
        "solicitado_por",
        "documento_enviado_por",
        "documento_assinado_enviado_por",
    ).all()
    for aditivo in aditivos:
        aditivo.novo_valor_total_exibicao = get_valor_total_aditivado(aditivo)
    aditivo_ativo = next(
        (
            item
            for item in aditivos
            if not item.cancelada and not item.aprovado_totalmente and not item.solicitacao_reprovada_por_alguem
        ),
        None,
    )
    ultimo_aditivo_aprovado = (
        aditivos.filter(arquivo_aditivo_assinado__isnull=False)
        .exclude(arquivo_aditivo_assinado="")
        .order_by("-documento_assinado_enviado_em", "-criado_em")
        .first()
    )
    data_fim_contrato_vigente = (
        ultimo_aditivo_aprovado.nova_data_fim
        if ultimo_aditivo_aprovado and ultimo_aditivo_aprovado.nova_data_fim
        else contrato.data_fim
    )
    valor_total_contrato_vigente = (
        get_valor_total_aditivado(ultimo_aditivo_aprovado, contrato.valor_total)
        if ultimo_aditivo_aprovado and ultimo_aditivo_aprovado.novo_valor_total is not None
        else (contrato.valor_total or Decimal("0.00"))
    )
    valor_contrato_sem_aditivos = get_valor_contrato_sem_aditivos(contrato, aditivos)
    total_eventos_previstos = eventos.aggregate(total=Sum("valor_previsto"))["total"] or Decimal("0.00")
    exibir_warning_valor_eventos = total_eventos_previstos != valor_total_contrato_vigente

    planned_days=defaultdict(Decimal)
    paid_days=defaultdict(Decimal)
    for day,amount in eventos.values_list('data_prevista_pagamento','valor_previsto'):
        if day:planned_days[day]+=amount or Decimal('0')
    for day,amount in OS.objects.filter(contrato=contrato).values_list('data_prevista_pagamento','valor'):
        if day:planned_days[day]+=amount or Decimal('0')
    from .models import PagamentoNF
    for row in PagamentoNF.objects.filter(nf__contrato=contrato,data_pagamento__isnull=False).values('data_pagamento').annotate(total=Sum(pq.signed_cents())):
        paid_days[row['data_pagamento']]+=pq.money(row['total'])
    plot_div=None
    if planned_days or paid_days:
        fig=go.Figure()
        for values,label,color in ((planned_days,'Previsto (Acumulado)','orange'),(paid_days,'Pago líquido por movimentos (Acumulado)','green')):
            dates=sorted(values);running=Decimal('0');amounts=[]
            for day in dates:
                running+=values[day];amounts.append(running)
            fig.add_trace(go.Scatter(x=dates,y=amounts,mode='lines+markers',name=label,line=dict(color=color)))
        fig.update_layout(title='Evolução acumulada de planejamento e caixa',xaxis=dict(title='Data',tickformat='%d/%m/%Y'),yaxis_title='Valor (R$)',template='plotly_white')
        plot_div=plot(fig,auto_open=False,output_type='div')

    # --- GRÁFICO DE COMPARAÃ‡ÃƒO ---
    if contrato.guarda_chuva:
        valor_total_contrato = contrato.valor_total or 0

        total_os = pq.cash_total(NF.objects.filter(contrato=contrato))

        saldo_contrato = valor_total_contrato - total_os

        fig_comp = go.Figure()

        fig_comp.add_trace(go.Bar(
            x=["Valor Total Contrato", "Total Pago em OS", "Saldo Disponí­vel"],
            y=[valor_total_contrato, total_os, saldo_contrato],
            text=[
                f"R$ {valor_total_contrato:,.2f}",
                f"R$ {total_os:,.2f}",
                f"R$ {saldo_contrato:,.2f}",
            ],
            textposition="auto",
            marker_color=["#007bff", "#ffc107", "#28a745"]
        ))

        fig_comp.update_layout(
            title="Controle Financeiro do Contrato Guarda-Chuva",
            yaxis_title="Valor (R$)",
            xaxis_title="Categoria",
            template="plotly_white",
            height=450
        )

    else:
        # GRÁFICO ANTIGO
        if contrato.cod_projeto:
            contrato_cliente = contrato.cod_projeto
            valor_cliente = contrato_cliente.valor_total or 0
        else:
            valor_cliente = 0

        total_previsto = eventos.aggregate(Sum("valor_previsto"))["valor_previsto__sum"] or 0
        total_pago = pq.cash_total(NF.objects.filter(contrato=contrato))

        perc_previsto = (total_previsto / valor_cliente * 100) if valor_cliente else 0
        perc_pago = (total_pago / valor_cliente * 100) if valor_cliente else 0

        fig_comp = go.Figure()

        fig_comp.add_trace(go.Bar(
            x=["Valor Contrato Cliente", "Valor Previsto Fornecedor", "Valor Pago Fornecedor"],
            y=[valor_cliente, total_previsto, total_pago],
            text=[
                f"R$ {valor_cliente:,.2f}<br>100%",
                f"R$ {total_previsto:,.2f}<br>{perc_previsto:.1f}%",
                f"R$ {total_pago:,.2f}<br>{perc_pago:.1f}%"
            ],
            textposition="auto",
            marker_color=["#007bff", "#ffc107", "#28a745"]
        ))

        fig_comp.update_layout(
            title="Comparativo Financeiro: Cliente & Fornecedor",
            yaxis_title="Valor (R$)",
            xaxis_title="Categoria",
            template="plotly_white",
            height=450
        )

    # O grafico acumulado, quando exibido, ja inclui a biblioteca desta versao.
    comparativo_div = plot(fig_comp, auto_open=False, output_type="div", include_plotlyjs=not plot_div)


    return render(
        request,
        "contratos/contrato_fornecedor_detail.html",
        {
            "contrato": contrato,
            "proposta_fornecedor": proposta_fornecedor,
            "eventos": eventos,
            "plot_div": plot_div,
            "comparativo_div": comparativo_div,
            "indicadores_geral": indicadores_geral,
            "indicadores_contrato": indicadores_contrato,
            "contratos_ativos": contratos_fornecedor.count(),
            "ordens_servico": ordens_servico,
            "aditivos": aditivos,
            "aditivo_ativo": aditivo_ativo,
            "can_request_addendum": can_user_request_contract_addendum(request.user, contrato),
            "can_manage_event_delivery": can_user_manage_event_delivery(request.user, contrato),
            "can_view_event_delivery_details": can_user_view_event_delivery_details(request.user, contrato),
            "data_fim_contrato_vigente": data_fim_contrato_vigente,
            "valor_total_contrato_vigente": valor_total_contrato_vigente,
            "valor_contrato_sem_aditivos": valor_contrato_sem_aditivos,
            "total_eventos_previstos": total_eventos_previstos,
            "exibir_warning_valor_eventos": exibir_warning_valor_eventos,
        },
    )


@login_required
@locked_action(ContratoTerceiros)
def solicitar_aditivo_contrato(request, pk):
    contrato = get_object_or_404(ContratoTerceiros, pk=pk)
    token_name = f"solicitar_aditivo_contrato:{contrato.pk}"

    if not can_user_request_contract_addendum(request.user, contrato):
        messages.error(request, "Você não tem permissão para solicitar aditivo neste contrato.")
        return redirect("contrato_fornecedor_detalhe", pk=pk)

    aditivo_em_aberto = next(
        (
            item
            for item in contrato.aditivos.all()
            if not item.cancelada and not item.aprovado_totalmente and not item.solicitacao_reprovada_por_alguem
        ),
        None,
    )
    if aditivo_em_aberto:
        messages.warning(request, "Já existe um aditivo em andamento para este contrato.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo_em_aberto.pk)

    if request.method == "POST":
        form = SolicitacaoAditivoContratoTerceiroForm(request.POST)
        if form.is_valid():
            if not _consume_submission_token(request, token_name):
                messages.warning(request, DUPLICATE_SUBMISSION_MESSAGE)
                return redirect("contrato_fornecedor_detalhe", pk=contrato.pk)
            aditivo = form.save(commit=False)
            aditivo.contrato = contrato
            aditivo.solicitado_por = request.user
            aditivo.valor_total_anterior = contrato.valor_total
            aditivo.data_fim_anterior = contrato.data_fim
            aditivo.save()

            destinatarios = list(
                User.objects.filter(grupo__in=["gerente_contrato", "diretoria"], is_active=True)
                .exclude(email__isnull=True)
                .exclude(email__exact="")
                .values_list("email", flat=True)
                .distinct()
            )
            if destinatarios:
                send_mail(
                    f"Nova solicitação de aditivo - Contrato {contrato.num_contrato}",
                    (
                        f"Olá,\n\n"
                        f"Foi solicitada uma nova análise de aditivo para o contrato abaixo:\n\n"
                        f"Projeto: {contrato.cod_projeto}\n"
                        f"Contrato: {contrato.num_contrato} - {contrato.empresa_terceira}\n"
                        f"Solicitante: {request.user.get_full_name() or request.user.username}\n"
                        f"Novo valor total: R$ {aditivo.novo_valor_total or 0}\n"
                        f"Nova data fim: {aditivo.nova_data_fim.strftime('%d/%m/%Y') if aditivo.nova_data_fim else 'Não informada'}\n"
                        f"Motivo: {aditivo.motivo}\n\n"
                        f"A solicitação aguarda aprovação do gerente de contrato e da diretoria.\n\n"
                        f"Atenciosamente,\n"
                        f"Sistema HIDROGestão"
                    ),
                    FROM_EMAIL,
                    destinatarios,
                    fail_silently=False,
                )

            messages.success(request, "Solicitação de aditivo registrada e enviada para aprovação.")
            return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)
    else:
        form = SolicitacaoAditivoContratoTerceiroForm(
            initial={
                "novo_valor_total": None,
                "nova_data_fim": contrato.data_fim,
            }
        )

    return render(
        request,
        "contratos/solicitar_aditivo_contrato.html",
        {"contrato": contrato, "form": form, "timeline_steps": None, "submission_token": _get_submission_token(request, token_name)},
    )


@login_required
@financeiro_read_only
@proteger_fluxo_solicitacao(AditivoContratoTerceiro)
def detalhes_aditivo_contrato(request, pk):
    aditivo = get_object_or_404(AditivoContratoTerceiro, pk=pk)

    if not can_user_view_addendum(request.user, aditivo):
        messages.error(request, "Você não tem permissão para visualizar este aditivo.")
        return redirect("home")

    preparar_controles(aditivo, request.user)

    return render(
        request,
        "contratos/detalhes_aditivo_contrato.html",
        {
            "aditivo": aditivo,
            "contrato": aditivo.contrato,
            "eventos_aditivo": aditivo.eventos.order_by("data_prevista", "id"),
            "timeline_steps": build_addendum_timeline(aditivo),
            "sla_display": build_request_sla_display(aditivo),
            "can_approve_request_as_gerente": can_user_approve_addendum_request_as_gerente(request.user, aditivo),
            "can_approve_request_as_diretoria": can_user_approve_addendum_request_as_diretoria(request.user, aditivo),
            "can_upload_draft": can_user_upload_addendum_draft(request.user, aditivo),
            "can_approve_draft": can_user_approve_addendum_draft(request.user, aditivo),
            "can_upload_signed": can_user_upload_signed_addendum(request.user, aditivo),
            "can_manage_events": can_user_manage_addendum_events(request.user, aditivo),
        },
    )


@login_required
@financeiro_read_only
@proteger_fluxo_solicitacao(AditivoContratoTerceiro)
@locked_action(AditivoContratoTerceiro)
def avaliar_solicitacao_aditivo_contrato(request, pk):
    aditivo = get_object_or_404(AditivoContratoTerceiro, pk=pk)
    contrato = aditivo.contrato

    if not can_user_view_addendum(request.user, aditivo):
        messages.error(request, "Você não tem permissão para avaliar esta solicitação de aditivo.")
        return redirect("home")

    if request.method == "POST":
        acao = request.POST.get("acao")
        justificativa = request.POST.get("justificativa", "").strip()

        if acao in ["reprovar_gerente", "reprovar_diretoria"] and not justificativa:
            messages.error(request, "A justificativa é obrigatória para reprovar a solicitação de aditivo.")
            return redirect("avaliar_solicitacao_aditivo_contrato", pk=aditivo.pk)

        if acao in ["aprovar_gerente", "reprovar_gerente"]:
            if not user_has_gerente_contrato_role(request.user):
                messages.error(request, "Você não tem permissão para avaliar como gerência de contrato.")
                return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)
            if aditivo.status_gerente != "pendente":
                messages.warning(request, "A gerência de contrato já avaliou esta solicitação.")
                return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)
            aditivo.status_gerente = "aprovado" if acao == "aprovar_gerente" else "reprovado"
            aditivo.data_aprovacao_gerente = timezone.now()
            aditivo.justificativa_reprovacao_gerente = justificativa if acao == "reprovar_gerente" else None
        elif acao in ["aprovar_diretoria", "reprovar_diretoria"]:
            if request.user.grupo != "diretoria":
                messages.error(request, "Você não tem permissão para avaliar como diretoria.")
                return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)
            if aditivo.status_diretoria != "pendente":
                messages.warning(request, "A diretoria já avaliou esta solicitação.")
                return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)
            status_avaliacao = "aprovado" if acao == "aprovar_diretoria" else "reprovado"
            data_avaliacao = timezone.now()
            aditivo.status_diretoria = status_avaliacao
            aditivo.data_aprovacao_diretoria = data_avaliacao
            aditivo.justificativa_reprovacao_diretoria = justificativa if acao == "reprovar_diretoria" else None
            if user_can_cover_gerente_contrato(request.user) and aditivo.status_gerente == "pendente":
                aditivo.status_gerente = status_avaliacao
                aditivo.data_aprovacao_gerente = data_avaliacao
                aditivo.justificativa_reprovacao_gerente = justificativa if acao == "reprovar_diretoria" else None
        else:
            messages.error(request, "Ação inválida para esta solicitação de aditivo.")
            return redirect("avaliar_solicitacao_aditivo_contrato", pk=aditivo.pk)

        aditivo.save()

        if aditivo.solicitacao_reprovada_por_alguem:
            destinatarios = []
            if aditivo.solicitado_por and aditivo.solicitado_por.email:
                destinatarios.append(aditivo.solicitado_por.email)
            if destinatarios:
                send_mail(
                    f"Solicitação de aditivo reprovada - Contrato {contrato.num_contrato}",
                    (
                        f"Olá,\n\n"
                        f"A solicitação de aditivo do contrato {contrato.num_contrato} foi reprovada.\n\n"
                        f"Justificativa: {justificativa}\n\n"
                        f"Atenciosamente,\n"
                        f"Sistema HIDROGestão"
                    ),
                    FROM_EMAIL,
                    list(dict.fromkeys(destinatarios)),
                    fail_silently=False,
                )
        elif aditivo.solicitacao_aprovada_totalmente:
            destinatarios = list(
                User.objects.filter(grupo="suprimento", is_active=True)
                .exclude(email__isnull=True)
                .exclude(email__exact="")
                .values_list("email", flat=True)
                .distinct()
            )
            if destinatarios:
                send_mail(
                    f"Solicitação de aditivo aprovada - Contrato {contrato.num_contrato}",
                    (
                        f"Olá, equipe de Suprimento!\n\n"
                        f"A solicitação de aditivo do contrato {contrato.num_contrato} foi aprovada "
                        f"pela gerência de contrato e pela diretoria.\n\n"
                        f"Favor inserir a minuta do aditivo no sistema.\n\n"
                        f"Atenciosamente,\n"
                        f"Sistema HIDROGestão"
                    ),
                    FROM_EMAIL,
                    destinatarios,
                    fail_silently=False,
                )

        messages.success(request, "Ação registrada com sucesso.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)

    return render(
        request,
        "contratos/avaliar_solicitacao_aditivo_contrato.html",
        {
            "aditivo": aditivo,
            "contrato": contrato,
            "timeline_steps": build_addendum_timeline(aditivo),
            "sla_display": build_request_sla_display(aditivo),
            "can_approve_request_as_gerente": can_user_approve_addendum_request_as_gerente(request.user, aditivo),
            "can_approve_request_as_diretoria": can_user_approve_addendum_request_as_diretoria(request.user, aditivo),
        },
    )


@login_required
@proteger_fluxo_solicitacao(AditivoContratoTerceiro)
def enviar_documento_aditivo_contrato(request, pk):
    aditivo = get_object_or_404(AditivoContratoTerceiro, pk=pk)

    if request.user.grupo != "suprimento":
        messages.error(request, "Somente o Suprimento pode inserir a minuta do aditivo.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)

    if not aditivo.solicitacao_aprovada_totalmente:
        messages.error(request, "A solicitação do aditivo ainda não foi aprovada por completo.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)

    if aditivo.aprovado_totalmente:
        messages.warning(request, "Este aditivo já foi concluído e não pode mais ser alterado.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)

    if aditivo.minuta_aprovada:
        messages.error(request, "A minuta aprovada não pode ser substituída após a avaliação.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)

    if request.method == "POST":
        form = DocumentoAditivoContratoTerceiroForm(request.POST, request.FILES, instance=aditivo)
        if form.is_valid():
            aditivo = form.save(commit=False)
            aditivo.documento_enviado_por = request.user
            aditivo.documento_enviado_em = timezone.now()
            aditivo.status_lider = "pendente"
            aditivo.data_aprovacao_lider = None
            aditivo.justificativa_reprovacao_lider = None
            aditivo.save()

            destinatarios = _group_emails("gerente_contrato")
            if destinatarios:
                send_mail(
                    f"Minuta de aditivo disponível - Contrato {aditivo.contrato.num_contrato}",
                    (
                        f"Olá,\n\n"
                        f"O Suprimento anexou a minuta do aditivo do contrato abaixo:\n\n"
                        f"Projeto: {aditivo.contrato.cod_projeto}\n"
                        f"Contrato: {aditivo.contrato.num_contrato} - {aditivo.contrato.empresa_terceira}\n"
                        f"Novo valor total: R$ {aditivo.novo_valor_total or 0}\n"
                        f"Nova data fim: {aditivo.nova_data_fim.strftime('%d/%m/%Y') if aditivo.nova_data_fim else 'Não informada'}\n\n"
                        f"Favor avaliar a minuta do aditivo.\n\n"
                        f"Atenciosamente,\n"
                        f"Sistema HIDROGestão"
                    ),
                    FROM_EMAIL,
                    destinatarios,
                    fail_silently=False,
                )

            messages.success(request, "Minuta do aditivo enviada para aprovação.")
            return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)
    else:
        form = DocumentoAditivoContratoTerceiroForm(instance=aditivo)

    return render(
        request,
        "contratos/enviar_documento_aditivo.html",
        {
            "aditivo": aditivo,
            "contrato": aditivo.contrato,
            "form": form,
            "timeline_steps": build_addendum_timeline(aditivo),
            "sla_display": build_request_sla_display(aditivo),
        },
    )


@login_required
@proteger_fluxo_solicitacao(AditivoContratoTerceiro)
def cadastrar_evento_aditivo(request, pk):
    aditivo = get_object_or_404(AditivoContratoTerceiro, pk=pk)

    if not can_user_manage_addendum_events(request.user, aditivo):
        messages.error(request, "Você não tem permissão para cadastrar eventos neste aditivo.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)

    if request.method == "POST":
        form = EventoPrevisaoForm(request.POST)
        if form.is_valid():
            evento = form.save(commit=False)
            evento.aditivo = aditivo
            evento.empresa_terceira = None
            evento.contrato_terceiro = None
            evento.save()
            messages.success(request, "Evento do aditivo cadastrado com sucesso.")
            return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)
    else:
        form = EventoPrevisaoForm()

    return render(
        request,
        "gestao_contratos/cadastrar_evento_contrato.html",
        {
            "form": form,
            "contrato": aditivo.contrato,
            "titulo_pagina": f"Cadastrar Evento - Aditivo #{aditivo.id}",
            "cancel_url": reverse("detalhes_aditivo_contrato", kwargs={"pk": aditivo.pk}),
        },
    )


@login_required
@proteger_fluxo_solicitacao(Evento, key="pk")
def editar_evento_aditivo(request, pk):
    evento = get_object_or_404(Evento, pk=pk, aditivo__isnull=False)
    aditivo = evento.aditivo

    if not can_user_manage_addendum_events(request.user, aditivo):
        messages.error(request, "Você não tem permissão para editar eventos deste aditivo.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)

    if request.method == "POST":
        form = EventoPrevisaoForm(request.POST, request.FILES, instance=evento)
        if form.is_valid():
            form.save()
            messages.success(request, "Evento do aditivo atualizado com sucesso.")
            return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)
    else:
        form = EventoPrevisaoForm(instance=evento)

    return render(
        request,
        "gestao_contratos/editar_evento_contrato.html",
        {
            "form": form,
            "evento": evento,
            "titulo_pagina": f"Editar Evento - Aditivo #{aditivo.id}",
            "cancel_url": reverse("detalhes_aditivo_contrato", kwargs={"pk": aditivo.pk}),
        },
    )


@login_required
@proteger_fluxo_solicitacao(AditivoContratoTerceiro)
def avaliar_aditivo_contrato(request, pk):
    aditivo = get_object_or_404(AditivoContratoTerceiro, pk=pk)
    return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)


@login_required
@proteger_fluxo_solicitacao(AditivoContratoTerceiro)
@locked_action(AditivoContratoTerceiro)
def avaliar_minuta_aditivo_contrato(request, pk):
    aditivo = get_object_or_404(AditivoContratoTerceiro, pk=pk)
    contrato = aditivo.contrato

    if not user_has_gerente_contrato_role(request.user):
        messages.error(request, "Somente a gerência de contrato pode avaliar a minuta do aditivo.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)

    if not aditivo.tem_documento:
        messages.error(request, "A minuta do aditivo ainda não foi anexada pelo Suprimento.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)

    if request.method == "POST":
        acao = request.POST.get("acao")
        justificativa = request.POST.get("justificativa", "").strip()

        if acao not in ["aprovar_minuta", "reprovar_minuta"]:
            messages.error(request, "Ação inválida para a minuta do aditivo.")
            return redirect("avaliar_minuta_aditivo_contrato", pk=aditivo.pk)

        if acao == "reprovar_minuta" and not justificativa:
            messages.error(request, "A justificativa é obrigatória para reprovar a minuta do aditivo.")
            return redirect("avaliar_minuta_aditivo_contrato", pk=aditivo.pk)

        if aditivo.status_lider != "pendente":
            messages.warning(request, "A minuta do aditivo já foi avaliada.")
            return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)

        aditivo.status_lider = "aprovado" if acao == "aprovar_minuta" else "reprovado"
        aditivo.data_aprovacao_lider = timezone.now()
        aditivo.justificativa_reprovacao_lider = justificativa if acao == "reprovar_minuta" else None
        aditivo.save()

        destinatarios = list(
            User.objects.filter(grupo="suprimento", is_active=True)
            .exclude(email__isnull=True)
            .exclude(email__exact="")
            .values_list("email", flat=True)
            .distinct()
        )
        if destinatarios:
            if acao == "aprovar_minuta":
                assunto = f"Minuta de aditivo aprovada - Contrato {contrato.num_contrato}"
                mensagem = (
                    f"Olá, equipe de Suprimento!\n\n"
                    f"A minuta do aditivo do contrato {contrato.num_contrato} foi aprovada pela gerência de contrato.\n\n"
                    f"Favor anexar o documento do aditivo assinado.\n\n"
                    f"Atenciosamente,\n"
                    f"Sistema HIDROGestão"
                )
            else:
                assunto = f"Minuta de aditivo reprovada - Contrato {contrato.num_contrato}"
                mensagem = (
                    f"Olá, equipe de Suprimento!\n\n"
                    f"A minuta do aditivo do contrato {contrato.num_contrato} foi reprovada pela gerência de contrato.\n\n"
                    f"Justificativa: {justificativa}\n\n"
                    f"Favor anexar uma nova versão da minuta.\n\n"
                    f"Atenciosamente,\n"
                    f"Sistema HIDROGestão"
                )
            send_mail(assunto, mensagem, FROM_EMAIL, destinatarios, fail_silently=False)

        messages.success(request, "Ação registrada com sucesso.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)

    return render(
        request,
        "contratos/avaliar_minuta_aditivo_contrato.html",
        {
            "aditivo": aditivo,
            "contrato": contrato,
            "timeline_steps": build_addendum_timeline(aditivo),
            "sla_display": build_request_sla_display(aditivo),
        },
    )


@login_required
@proteger_fluxo_solicitacao(AditivoContratoTerceiro)
@locked_action(AditivoContratoTerceiro)
def enviar_aditivo_assinado_contrato(request, pk):
    aditivo = get_object_or_404(AditivoContratoTerceiro, pk=pk)

    if request.user.grupo != "suprimento":
        messages.error(request, "Somente o Suprimento pode inserir o aditivo assinado.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)

    if not aditivo.minuta_aprovada:
        messages.error(request, "A minuta do aditivo ainda não foi aprovada pela gerência de contrato.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)

    if aditivo.aprovado_totalmente:
        messages.warning(request, "Este aditivo já foi concluído.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)
    if not aditivo.solicitacao_aprovada_totalmente:
        messages.error(request, "A solicitação do aditivo precisa estar aprovada.")
        return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)
    if request.method == "POST":
        current_contract = ContratoTerceiros.objects.select_for_update().get(pk=aditivo.contrato_id)
        if (aditivo.valor_total_anterior != current_contract.valor_total
                or aditivo.data_fim_anterior != current_contract.data_fim):
            messages.error(request, "O contrato mudou após a solicitação. Revise o aditivo antes de assinar.")
            return redirect("detalhes_aditivo_contrato", pk=aditivo.pk)
        aditivo.contrato = current_contract

    if request.method == "POST":
        form = DocumentoAditivoAssinadoContratoTerceiroForm(request.POST, request.FILES, instance=aditivo)
        if form.is_valid():
            aditivo = form.save(commit=False)
            aditivo.documento_assinado_enviado_por = request.user
            aditivo.documento_assinado_enviado_em = timezone.now()
            aditivo.save()

            if aditivo.nova_data_fim:
                aditivo.contrato.data_fim = aditivo.nova_data_fim
            if aditivo.novo_valor_total is not None:
                aditivo.contrato.valor_total = get_valor_total_aditivado(
                    aditivo,
                    aditivo.contrato.valor_total,
                )
            aditivo.contrato.save(update_fields=["data_fim", "valor_total"])

            aditivo.eventos.filter(contrato_terceiro__isnull=True).update(
                contrato_terceiro=aditivo.contrato,
                empresa_terceira=aditivo.contrato.empresa_terceira,
            )

            destinatarios = get_addendum_completion_notification_emails(aditivo)
            if destinatarios:
                assunto = f"Aditivo concluido - Contrato {aditivo.contrato.num_contrato}"
                mensagem = (
                    "Prezados,\n\n"
                    f"O processo de aditivo do contrato {aditivo.contrato.num_contrato} foi concluido com sucesso.\n\n"
                    f"Projeto: {aditivo.contrato.cod_projeto}\n"
                    f"Fornecedor: {aditivo.contrato.empresa_terceira}\n"
                    f"Novo valor total: R$ {aditivo.contrato.valor_total or 0}\n"
                    f"Nova data fim: {format_date_br(aditivo.contrato.data_fim)}\n\n"
                    "O documento assinado ja foi anexado no sistema e as informacoes do contrato foram atualizadas.\n\n"
                    "Atenciosamente,\n"
                    "Sistema HIDROGestão"
                )
                send_mail(assunto, mensagem, FROM_EMAIL, destinatarios, fail_silently=False)

            messages.success(request, "Documento do aditivo assinado inserido com sucesso.")
            return redirect("contrato_fornecedor_detalhe", pk=aditivo.contrato_id)
    else:
        form = DocumentoAditivoAssinadoContratoTerceiroForm(instance=aditivo)

    return render(
        request,
        "contratos/enviar_aditivo_assinado_contrato.html",
        {
            "aditivo": aditivo,
            "contrato": aditivo.contrato,
            "form": form,
            "timeline_steps": build_addendum_timeline(aditivo),
            "sla_display": build_request_sla_display(aditivo),
        },
    )


@login_required
def contrato_fornecedor_editar(request, pk):
    contrato = get_object_or_404(ContratoTerceiros, pk=pk)

    # PermissÃµes
    if request.user.grupo not in ["suprimento"]:
        messages.error(request, " Você não tem permissão para editar contratos.")
        return redirect("contrato_fornecedor_detalhe", pk=pk)

    if request.method == "POST":
        # IncluÃ­mos request.FILES para que o arquivo seja capturado
        form = ContratoFornecedorForm(request.POST, request.FILES, instance=contrato)
        if form.is_valid():
            # Salva o formulário e o arquivo enviado
            form.save()
            messages.success(request, "Contrato atualizado com sucesso!")
            return redirect("contrato_fornecedor_detalhe", pk=pk)
        else:
            messages.error(
                request, " Ocorreu um erro ao atualizar o contrato. Verifique os campos."
            )
    else:
        form = ContratoFornecedorForm(instance=contrato)

    return render(
        request,
        "contratos/contrato_fornecedor_detail_edit.html",
        {"form": form, "contrato": contrato},
    )


@login_required
@object_access(Cliente)
def cliente_detalhe(request, pk):
    cliente = get_object_or_404(Cliente, pk=pk)
    contratos = cliente.contratos.all()  # pega todos os contratos do cliente

    if request.user.grupo == "financeiro" and request.method == "POST":
        return JsonResponse({"success": False, "error": "O cadastro de Cliente é somente leitura para o Financeiro."}, status=403)

    if request.user.grupo == "suprimento":
        if request.method == "POST":
            form = ClienteForm(request.POST, instance=cliente)
            if form.is_valid():
                form.save()
                messages.success(request, "Dados do Cliente atualizado com sucesso!")
                return redirect("lista_clientes")
            else:
                messages.error(request, " Ocorreu um erro ao atualizar o contrato. Verifique os campos e tente novamente.")
        else:
            form = ClienteForm(instance=cliente)
        return render(
            request,
            'clientes/cliente_detail_edit.html',
            {'form': form, 'cliente': cliente, 'contratos': contratos}
        )

    return render(
        request,
        'clientes/cliente_detail.html',
        {'cliente': cliente, 'contratos': contratos}
    )



@login_required
@object_access(EmpresaTerceira)
def fornecedor_detalhe(request, pk):
    fornecedor = get_object_or_404(EmpresaTerceira, pk=pk)
    indicadores_geral = Indicadores(empresa_terceira=fornecedor)
    if request.user.grupo in ["suprimento", "financeiro", "diretoria"]:
        contratos = fornecedor.contratos.all()
        os = OS.objects.filter(contrato__empresa_terceira=fornecedor)
    elif request.user.grupo == "coordenador":
        contratos = fornecedor.contratos.filter(coordenador=request.user)
        os = OS.objects.filter(contrato__empresa_terceira=fornecedor, coordenador=request.user)
    elif request.user.grupo == "lider_contrato":
        contratos = fornecedor.contratos.filter(lider_contrato=request.user)
        os = OS.objects.filter(contrato__empresa_terceira=fornecedor, lider_contrato=request.user)
    elif request.user.grupo == "gerente_contrato":
        contratos = fornecedor.contratos.filter(lider_contrato__grupo__in=['lider_contrato', 'gerente_contrato'])
        os = OS.objects.filter(contrato__empresa_terceira=fornecedor, lider_contrato__grupo__in=['lider_contrato', 'gerente_contrato'])
    elif request.user.grupo == "gerente":
        contratos = fornecedor.contratos.filter(coordenador__centros__in=request.user.centros.all())
        os = OS.objects.filter(contrato__empresa_terceira=fornecedor, coordenador__centros__in=request.user.centros.all())
    elif request.user.grupo == "gerente_lider":
        contratos = fornecedor.contratos.filter(
            coordenador__centros__in=request.user.centros.all()
        ).distinct()
        os = OS.objects.filter(
            contrato__empresa_terceira=fornecedor,
            coordenador__centros__in=request.user.centros.all()
        ).distinct()
    else:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    if request.user.grupo == "financeiro":
        bank_form = DadosBancariosFornecedorForm(request.POST or None, instance=fornecedor)
        if request.method == "POST" and bank_form.is_valid():
            bank_form.save(commit=False).save(update_fields=["informacoes_bancarias"])
            messages.success(request, "Dados bancários do fornecedor atualizados com sucesso.")
            return redirect("fornecedor_detalhe", pk=fornecedor.pk)
        return render(request, "fornecedores/fornecedor_detail.html", {
            "fornecedor": fornecedor, "contratos": contratos, "os": os.distinct(),
            "indicadores_geral": indicadores_geral, "bank_form": bank_form,
        })

    if request.user.grupo == "suprimento":
        if request.method == "POST":
            form = FornecedorForm(request.POST, instance=fornecedor)
            if form.is_valid():
                form.save()
                messages.success(request, "Dados do Fornecedor atualizado com sucesso!")
                return redirect("lista_fornecedores")
            else:
                messages.error(request, " Ocorreu um erro ao atualizar os dados do Fornecedor. Verifique os campos e tente novamente.")
        else:
            form = FornecedorForm(instance=fornecedor)
        return render(
            request,
            'fornecedores/fornecedor_detail_edit.html',
            {
                'form': form,
                'fornecedor': fornecedor,
                'contratos': contratos,
                'indicadores_geral': indicadores_geral,
                'os': os.distinct(),
                }
        )

    return render(
        request,
        'fornecedores/fornecedor_detail.html',
        {
            'fornecedor': fornecedor,
            'contratos': contratos,
            'indicadores_geral': indicadores_geral,
            'os': os.distinct(),
            }
    )


@login_required
@transaction.atomic
def nova_solicitacao_contrato(request):
    if request.user.grupo in ['lider_contrato', 'gerente_contrato', 'gerente_lider']:
        token_name = "nova_solicitacao_contrato"
        clientes = Cliente.objects.all().order_by('nome')
        if request.method == 'POST':
            form = SolicitacaoContratoForm(request.POST, request.FILES, user=request.user)
            if form.is_valid():
                if not _consume_submission_token(request, token_name):
                    messages.warning(request, DUPLICATE_SUBMISSION_MESSAGE)
                    return redirect('lista_solicitacoes')
                solicitacao = form.save(commit=False)
                solicitacao.lider_contrato = request.user
                solicitacao.status = "Solicitação de contratação"
                nome = request.user.get_full_name()
                if not nome:
                    nome = request.user.username

                solicitacao.solicitante = nome
                solicitacao.save()

                suprimentos = User.objects.filter(grupo="suprimento").values_list("email", flat=True)

                if suprimentos:
                    assunto = "Nova solicitação de Contratação"
                    mensagem = (
                        f"O usuário {request.user.get_full_name() or request.user.username} "
                        f"deu início a uma solicitação de contratação.\n\n"
                        f"Detalhes da solicitação:\n"
                        f"- ID: {solicitacao.id}\n"
                        f"- Valor Disponível: {solicitacao.valor_disponivel}\n"
                        f"- Descrição: {solicitacao.descricao}\n\n"
                        "Acesse o sistema HIDROGestão para mais informações.\n"
                        "https://hidrogestao.pythonanywhere.com/"
                    )
                    try:
                        send_mail(
                            assunto, mensagem,
                            FROM_EMAIL,
                            list(suprimentos),
                            fail_silently=False,
                        )
                    except Exception as e:
                        messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")
                    try:
                        send_mail(
                            assunto, mensagem,
                            FROM_EMAIL,
                            [solicitacao.lider_contrato.email],
                            fail_silently=False,
                        )
                    except Exception as e:
                        messages.warning(request, f"Erro ao enviar e-mail para o líder de contrato: {e}")
                    try:
                        send_request_notification_to_management(assunto, mensagem)
                    except Exception as e:
                        messages.warning(request, f"Erro ao enviar e-mail para diretoria e gerente de contrato: {e}")

                messages.success(request, "Solicitação de contratação criada com sucesso! Por favor, cadastre os eventos que serão feitos pelo fornecedor.")
                return redirect('detalhes_solicitacao_contrato', pk=solicitacao.pk )
            else:
                messages.error(request, "Por favor, corrija os erros abaixo e tente novamente.")
        else:
            form = SolicitacaoContratoForm(user=request.user)
        return render(request, 'fornecedores/nova_solicitacao_contrato.html', {'form':form, 'clientes': clientes, 'submission_token': _get_submission_token(request, token_name)})
    else:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")


@login_required
@proteger_fluxo_solicitacao(SolicitacaoContrato, key="pk")
@locked_action(SolicitacaoContrato)
def editar_solicitacao_contrato(request, pk):
    solicitacao = get_object_or_404(SolicitacaoContrato, pk=pk)

    if not can_user_edit_contract_request(request.user, solicitacao):
        messages.error(request, "Você não tem permissão para editar esta solicitação.")
        return redirect("detalhes_solicitacao_contrato", pk=solicitacao.pk)

    clientes = Cliente.objects.all().order_by("nome")
    if request.method == "POST":
        form = SolicitacaoContratoForm(
            request.POST,
            request.FILES,
            instance=solicitacao,
            user=request.user,
        )
        if form.is_valid():
            if form.has_changed() and not contract_request_supplier_rejected(solicitacao):
                solicitacao.aprovacao_fornecedor_gerente = "pendente"
                solicitacao.aprovacao_fornecedor_diretor = "pendente"
                solicitacao.aprocacao_fornecedor_gerente_em = None
                solicitacao.aprocacao_fornecedor_diretor_em = None
                solicitacao.aprovacao_gerencia = False
                solicitacao.reprovacao_gerencia = False
                solicitacao.aprovacao_diretoria = False
                solicitacao.reprovacao_diretoria = False
                solicitacao.status = "Solicitação de contratação"
                DocumentoBM.objects.filter(solicitacao_contrato=solicitacao).update(
                    status_coordenador="pendente", status_gerente="pendente",
                    data_aprovacao_coordenador=None, data_aprovacao_gerente=None,
                )
            form.save()
            messages.success(request, "Solicitação atualizada com sucesso.")
            return redirect("detalhes_solicitacao_contrato", pk=solicitacao.pk)
        messages.error(request, "Por favor, corrija os erros abaixo e tente novamente.")
    else:
        form = SolicitacaoContratoForm(instance=solicitacao, user=request.user)

    return render(
        request,
        "fornecedores/nova_solicitacao_contrato.html",
        {
            "form": form,
            "clientes": clientes,
            "solicitacao": solicitacao,
            "page_title": "Editar Solicitação de Contratação",
            "submit_label": "Salvar Alterações",
            "cancel_url": reverse("detalhes_solicitacao_contrato", kwargs={"pk": solicitacao.pk}),
        },
    )


@login_required
@proteger_fluxo_solicitacao(SolicitacaoContrato, key="pk")
def reenviar_solicitacao_contrato_aprovacao(request, pk):
    solicitacao = get_object_or_404(SolicitacaoContrato, pk=pk)

    if request.method != "POST":
        return redirect("detalhes_solicitacao_contrato", pk=solicitacao.pk)

    if not can_user_adjust_rejected_contract_request(request.user, solicitacao):
        messages.error(request, "Você não tem permissão para reenviar esta solicitação.")
        return redirect("detalhes_solicitacao_contrato", pk=solicitacao.pk)

    solicitacao.aprovacao_fornecedor_gerente = "pendente"
    solicitacao.aprovacao_fornecedor_diretor = "pendente"
    solicitacao.aprocacao_fornecedor_gerente_em = None
    solicitacao.aprocacao_fornecedor_diretor_em = None
    solicitacao.justificativa_gerencia = None
    solicitacao.justificativa_diretoria = None
    solicitacao.status = "Solicitação de contratação"
    solicitacao.save(
        update_fields=[
            "aprovacao_fornecedor_gerente",
            "aprovacao_fornecedor_diretor",
            "aprocacao_fornecedor_gerente_em",
            "aprocacao_fornecedor_diretor_em",
            "justificativa_gerencia",
            "justificativa_diretoria",
            "status",
        ]
    )

    nome_solicitante = request.user.get_full_name() or request.user.username
    assunto = f"Solicitação de contratação #{solicitacao.id} reenviada para aprovação"
    mensagem = (
        f"Olá,\n\n"
        f"A solicitação de contratação #{solicitacao.id} foi revisada por {nome_solicitante} "
        "e reenviada para aprovação do fornecedor.\n\n"
        f"Fornecedor: {solicitacao.fornecedor_escolhido or '-'}\n"
        f"Descrição: {solicitacao.descricao or '-'}\n\n"
        "Acesse o sistema HIDROGestão para avaliar a solicitação.\n"
        "https://hidrogestao.pythonanywhere.com/"
    )
    try:
        send_request_notification_to_management(assunto, mensagem)
    except Exception as e:
        messages.warning(request, f"Erro ao enviar e-mail para diretoria e gerente de contrato: {e}")

    messages.success(request, "Solicitação reenviada para aprovação da gerência e diretoria.")
    return redirect("detalhes_solicitacao_contrato", pk=solicitacao.pk)


def _request_stage_owner_label(solicitacao, target_status):
    if isinstance(solicitacao, SolicitacaoProspeccao):
        if target_status in ["Solicitação de prospecção", "Aprovada pelo suprimento", "Fornecedor aprovado", "Planejamento do Contrato", SIGNED_FILES_PENDING_STATUS]:
            return "Suprimento"
        if target_status == "Triagem realizada":
            return "Líder de Contrato"
        if target_status == "Fornecedor selecionado":
            return "Gerência de Contrato e Diretoria"
        if target_status == "Aprovação Final":
            return "Gerência de Contrato"
    if isinstance(solicitacao, SolicitacaoContrato):
        if target_status == "Solicitação de contratação":
            return "Gerência de Contrato e Diretoria"
        if target_status in ["Fornecedor aprovado", "Planejamento do Contrato", SIGNED_FILES_PENDING_STATUS]:
            return "Suprimento"
        if target_status == "Aprovação Final":
            return "Gerência de Contrato"
    return "responsável"


def _request_stage_recipients(solicitacao, target_status):
    if isinstance(solicitacao, SolicitacaoProspeccao):
        if target_status in ["Solicitação de prospecção", "Aprovada pelo suprimento", "Fornecedor aprovado", "Planejamento do Contrato", SIGNED_FILES_PENDING_STATUS]:
            return list(_group_emails("suprimento"))
        if target_status == "Triagem realizada":
            return [_safe_user_email(solicitacao.lider_contrato or solicitacao.coordenador)]
        if target_status == "Fornecedor selecionado":
            return list(_group_emails(*(get_gerente_contrato_action_groups() | {"diretoria"})))
        if target_status == "Aprovação Final":
            return list(_group_emails(*get_gerente_contrato_action_groups()))
    if isinstance(solicitacao, SolicitacaoContrato):
        if target_status == "Solicitação de contratação":
            return list(_group_emails(*(get_gerente_contrato_action_groups() | {"diretoria"})))
        if target_status in ["Fornecedor aprovado", "Planejamento do Contrato", SIGNED_FILES_PENDING_STATUS]:
            return list(_group_emails("suprimento"))
        if target_status == "Aprovação Final":
            return list(_group_emails(*get_gerente_contrato_action_groups()))
    return []


def _set_common_final_approvals_for_regression(solicitacao, target_status):
    before_final_approval = target_status in [
        "Solicitação de prospecção",
        "Aprovada pelo suprimento",
        "Triagem realizada",
        "Fornecedor selecionado",
        "Fornecedor aprovado",
        "Planejamento do Contrato",
        "Aprovação Final",
        "Solicitação de contratação",
    ]
    if before_final_approval:
        solicitacao.aprovacao_gerencia = False
        solicitacao.reprovacao_gerencia = False
        solicitacao.justificativa_gerencia = None
        solicitacao.justificativa_diretoria = None
        if hasattr(solicitacao, "aprovacao_diretoria"):
            solicitacao.aprovacao_diretoria = False
        if hasattr(solicitacao, "reprovacao_diretoria"):
            solicitacao.reprovacao_diretoria = False


def apply_request_regression(solicitacao, target_status):
    solicitacao.status = target_status
    _set_common_final_approvals_for_regression(solicitacao, target_status)

    if isinstance(solicitacao, SolicitacaoProspeccao):
        if target_status in ["Solicitação de prospecção"]:
            solicitacao.aprovado = None
            solicitacao.aprovado_por = None
            solicitacao.data_aprovacao = None
            solicitacao.triagem_realizada = False
            solicitacao.fornecedor_escolhido = None
            solicitacao.aprovacao_fornecedor_gerente = "pendente"
            solicitacao.aprovacao_fornecedor_diretor = "pendente"
            solicitacao.aprocacao_fornecedor_gerente_em = None
            solicitacao.aprocacao_fornecedor_diretor_em = None
        elif target_status == "Aprovada pelo suprimento":
            solicitacao.aprovado = True
            solicitacao.triagem_realizada = False
            solicitacao.fornecedor_escolhido = None
            solicitacao.aprovacao_fornecedor_gerente = "pendente"
            solicitacao.aprovacao_fornecedor_diretor = "pendente"
            solicitacao.aprocacao_fornecedor_gerente_em = None
            solicitacao.aprocacao_fornecedor_diretor_em = None
        elif target_status == "Triagem realizada":
            solicitacao.aprovado = True
            solicitacao.triagem_realizada = True
            solicitacao.fornecedor_escolhido = None
            solicitacao.aprovacao_fornecedor_gerente = "pendente"
            solicitacao.aprovacao_fornecedor_diretor = "pendente"
            solicitacao.aprocacao_fornecedor_gerente_em = None
            solicitacao.aprocacao_fornecedor_diretor_em = None
        elif target_status == "Fornecedor selecionado":
            solicitacao.aprovado = True
            solicitacao.triagem_realizada = True
            solicitacao.aprovacao_fornecedor_gerente = "pendente"
            solicitacao.aprovacao_fornecedor_diretor = "pendente"
            solicitacao.aprocacao_fornecedor_gerente_em = None
            solicitacao.aprocacao_fornecedor_diretor_em = None
        elif target_status in ["Fornecedor aprovado", "Planejamento do Contrato", "Aprovação Final", SIGNED_FILES_PENDING_STATUS]:
            solicitacao.aprovado = True
            solicitacao.triagem_realizada = True
            solicitacao.aprovacao_fornecedor_gerente = "aprovado"
            solicitacao.aprovacao_fornecedor_diretor = "aprovado"

    if isinstance(solicitacao, SolicitacaoContrato):
        if target_status == "Solicitação de contratação":
            solicitacao.aprovacao_fornecedor_gerente = "pendente"
            solicitacao.aprovacao_fornecedor_diretor = "pendente"
            solicitacao.aprocacao_fornecedor_gerente_em = None
            solicitacao.aprocacao_fornecedor_diretor_em = None
        elif target_status in ["Fornecedor aprovado", "Planejamento do Contrato", "Aprovação Final", SIGNED_FILES_PENDING_STATUS]:
            solicitacao.aprovacao_fornecedor_gerente = "aprovado"
            solicitacao.aprovacao_fornecedor_diretor = "aprovado"

    solicitacao.save()


def _notify_request_regression(solicitacao, tipo_label, usuario, target_status):
    nome_usuario = usuario.get_full_name() or usuario.username
    fornecedor = getattr(solicitacao, "fornecedor_escolhido", None)
    owner_label = _request_stage_owner_label(solicitacao, target_status)
    assunto = f"{tipo_label} #{solicitacao.id} voltou para {target_status}"
    mensagem = (
        f"Olá,\n\n"
        f"A {tipo_label.lower()} #{solicitacao.id} foi regredida por {nome_usuario} "
        f"para a etapa {target_status}.\n\n"
        f"Fornecedor: {fornecedor or '-'}\n"
        f"Descrição: {solicitacao.descricao or '-'}\n\n"
        f"A próxima ação está com: {owner_label}.\n"
        "https://hidrogestao.pythonanywhere.com/"
    )
    _send_stage_return_notification(assunto, mensagem, _request_stage_recipients(solicitacao, target_status))


@login_required
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
@locked_action(SolicitacaoProspeccao)
def regredir_solicitacao_aprovacao_fornecedor(request, pk):
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk)

    if request.method != "POST":
        return redirect("detalhes_solicitacao", pk=solicitacao.pk)

    target_status = request.POST.get("target_status") or "Fornecedor selecionado"
    if not can_supply_regress_request_to_status(request.user, solicitacao, target_status):
        messages.error(request, "Você não tem permissão para regredir esta solicitação.")
        return redirect("detalhes_solicitacao", pk=solicitacao.pk)

    apply_request_regression(solicitacao, target_status)

    try:
        _notify_request_regression(solicitacao, "Solicitação de prospecção", request.user, target_status)
    except Exception as e:
        messages.warning(request, f"Erro ao enviar e-mail para os responsáveis da etapa: {e}")

    messages.success(request, f"Solicitação regredida para {target_status}.")
    return redirect("detalhes_solicitacao", pk=solicitacao.pk)


@login_required
@proteger_fluxo_solicitacao(SolicitacaoContrato, key="pk")
@locked_action(SolicitacaoContrato)
def regredir_solicitacao_contrato_aprovacao_fornecedor(request, pk):
    solicitacao = get_object_or_404(SolicitacaoContrato, pk=pk)

    if request.method != "POST":
        return redirect("detalhes_solicitacao_contrato", pk=solicitacao.pk)

    target_status = request.POST.get("target_status") or "Solicitação de contratação"
    if not can_supply_regress_request_to_status(request.user, solicitacao, target_status):
        messages.error(request, "Você não tem permissão para regredir esta solicitação.")
        return redirect("detalhes_solicitacao_contrato", pk=solicitacao.pk)

    apply_request_regression(solicitacao, target_status)

    try:
        _notify_request_regression(solicitacao, "Solicitação de contratação", request.user, target_status)
    except Exception as e:
        messages.warning(request, f"Erro ao enviar e-mail para os responsáveis da etapa: {e}")

    messages.success(request, f"Solicitação regredida para {target_status}.")
    return redirect("detalhes_solicitacao_contrato", pk=solicitacao.pk)


@login_required
@proteger_fluxo_solicitacao(SolicitacaoContrato, key="pk")
def aprovar_solicitacao_contrato(request, pk):
    solicitacao = get_object_or_404(SolicitacaoContrato, pk=pk)

    # Somente gerente pode aprovar
    if not user_has_gerente_contrato_role(request.user) and request.user.grupo != "diretoria":
        messages.error(request, "Você não tem permissão para aprovar.")
        return redirect('home')

    if request.method == "POST" and user_has_gerente_contrato_role(request.user):
        acao = request.POST.get("acao")

        if usuario.grupo == "lider_contrato" or (
            usuario.grupo == "gerente_lider" and user_shares_center_with_coordinator(usuario, solicitacao.coordenador)
        ):
            if usuario.grupo == "lider_contrato" and usuario != solicitacao.lider_contrato:
                messages.error(request, "Você não tem permissão para isso.")
                return redirect("home")
            if acao == "aprovar":
                bm.status_coordenador = "aprovado"
                bm.data_aprovacao_coordenador = timezone.now()
                messages.success(request, "Minuta BM aprovada pelo líder.")
            elif acao == "reprovar":
                bm.status_coordenador = "reprovado"
                bm.data_aprovacao_coordenador = timezone.now()
                messages.warning(request, "Minuta BM reprovada pelo líder.")

        # Busca todos os usuários do grupo 'suprimento'
        emails_suprimentos = list(
            User.objects.filter(grupo="suprimento")
            .exclude(email__isnull=True)
            .exclude(email__exact="")
            .values_list("email", flat=True)
        )

        # Adiciona o e-mail do coordenador do projeto (se existir)
        if solicitacao.coordenador and solicitacao.coordenador.email:
            emails_suprimentos.append(solicitacao.coordenador.email)
        if solicitacao.lider_contrato and solicitacao.lider_contrato.email:
            emails_suprimentos.append(solicitacao.lider_contrato.email)

        assunto = ""
        mensagem = ""

        # --- Caso APROVADO ---
        if acao == "aprovar":
            solicitacao.aprovacao_fornecedor_gerente = "aprovado"
            solicitacao.aprocacao_fornecedor_gerente_em = timezone.now()
            solicitacao.save()

            messages.success(
                request,
                f"Fornecedor {solicitacao.fornecedor_escolhido.nome} foi aprovado pelo gerente de contrato."
            )

            assunto = f"Fornecedor {solicitacao.fornecedor_escolhido.nome} aprovado pela gerência de contrato"
            mensagem = (
                f"Prezados,\n\n"
                f"O gerente {request.user.username} "
                f"aprovou o fornecedor {solicitacao.fornecedor_escolhido.nome} "
                f"na solicitação #{solicitacao.id}.\n\n"
                f"Contrato: {solicitacao.contrato.cod_projeto}\n"
                f"Cliente: {solicitacao.contrato.cliente.nome}\n"
                f"Status atual: {solicitacao.status}\n\n"
                f"Acesse o sistema para mais detalhes."
            )

        # --- Caso REPROVADO ---
        elif acao == "reprovar":
            if not justificativa.strip():
                messages.warning(request, "A justificativa é obrigatória para reprovar o fornecedor.")
                return redirect('detalhes_triagem_fornecedores', pk=pk)
            solicitacao.status = "Fornecedor reprovado pela gerência"
            solicitacao.aprovacao_fornecedor_gerente = "reprovado"
            solicitacao.aprocacao_fornecedor_gerente_em = timezone.now()
            solicitacao.save()

            messages.warning(request, "Fornecedor reprovado.")

            assunto = f"Fornecedor reprovado pela gerência de contrato"
            mensagem = (
                f"Prezados,\n\n"
                f"O gerente {request.user.get_full_name() or request.user.username} "
                f"reprovou o fornecedor selecionado na solicitação #{solicitacao.id}.\n\n"
                f"Contrato: {solicitacao.contrato.cod_projeto}\n"
                f"Cliente: {solicitacao.contrato.cliente.nome}\n\n"
                f"Acesse o sistema para mais detalhes."
            )

        else:
            messages.error(request, "Ação inválida.")
            return redirect('home')

        # Envia o e-mail para todos os destinatários (se houver)
        if emails_suprimentos:
            try:
                send_mail(
                    assunto,
                    mensagem,
                    FROM_EMAIL,
                    list(set(emails_suprimentos)),  # remove duplicados
                    fail_silently=False,
                )
            except Exception as e:
                messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")

        return redirect('lista_solicitacoes')

    elif request.method == "POST" and request.user.grupo == "diretoria":
        acao = request.POST.get("acao")

        # Busca todos os usuários do grupo 'suprimento'
        emails_suprimentos = list(
            User.objects.filter(grupo="suprimento")
            .exclude(email__isnull=True)
            .exclude(email__exact="")
            .values_list("email", flat=True)
        )

        # Adiciona o e-mail do coordenador do projeto (se existir)
        if solicitacao.coordenador and solicitacao.coordenador.email:
            emails_suprimentos.append(solicitacao.coordenador.email)
        if solicitacao.lider_contrato and solicitacao.lider_contrato.email:
            emails_suprimentos.append(solicitacao.lider_contrato.email)

        assunto = ""
        mensagem = ""

        # --- Caso APROVADO ---
        if acao == "aprovar":
            data_avaliacao = timezone.now()
            if user_can_cover_gerente_contrato(request.user) and solicitacao.aprovacao_fornecedor_gerente == "pendente":
                solicitacao.aprovacao_fornecedor_gerente = "aprovado"
                solicitacao.aprocacao_fornecedor_gerente_em = data_avaliacao
            solicitacao.aprovacao_fornecedor_diretor = "aprovado"
            solicitacao.aprocacao_fornecedor_diretor_em = data_avaliacao
            solicitacao.save()

            messages.success(
                request,
                f"Fornecedor {solicitacao.fornecedor_escolhido.nome} foi aprovado pela direção."
            )

            assunto = f"Fornecedor {solicitacao.fornecedor_escolhido.nome} aprovado pela direção"
            mensagem = (
                f"Prezados,\n\n"
                f"O diretor {request.user.username} "
                f"aprovou o fornecedor {solicitacao.fornecedor_escolhido.nome} "
                f"na solicitação #{solicitacao.id}.\n\n"
                f"Contrato: {solicitacao.contrato.cod_projeto}\n"
                f"Cliente: {solicitacao.contrato.cliente.nome}\n"
                f"Status atual: {solicitacao.status}\n\n"
                f"Acesse o sistema para mais detalhes."
            )

        # --- Caso REPROVADO ---
        elif acao == "reprovar":
            data_avaliacao = timezone.now()
            if user_can_cover_gerente_contrato(request.user) and solicitacao.aprovacao_fornecedor_gerente == "pendente":
                solicitacao.aprovacao_fornecedor_gerente = "reprovado"
                solicitacao.aprocacao_fornecedor_gerente_em = data_avaliacao
            solicitacao.status = "Fornecedor reprovado pela diretoria"
            solicitacao.aprovacao_fornecedor_diretor = "reprovado"
            solicitacao.aprocacao_fornecedor_diretor_em = data_avaliacao
            solicitacao.save()

            messages.warning(request, "Fornecedor reprovado.")

            assunto = f"Fornecedor reprovado pela direção"
            mensagem = (
                f"Prezados,\n\n"
                f"O diretor {request.user.get_full_name() or request.user.username} "
                f"reprovou o fornecedor selecionado na solicitação #{solicitacao.id}.\n\n"
                f"Contrato: {solicitacao.contrato.cod_projeto}\n"
                f"Cliente: {solicitacao.contrato.cliente.nome}\n\n"
                f"Acesse o sistema para mais detalhes."
            )

        else:
            messages.error(request, "Ação inválida.")
            return redirect('home')

        # Envia o e-mail para todos os destinatários (se houver)
        if emails_suprimentos:
            try:
                send_mail(
                    assunto,
                    mensagem,
                    FROM_EMAIL,
                    list(set(emails_suprimentos)),
                    fail_silently=False,
                )
            except Exception as e:
                messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")

        return redirect('lista_solicitacoes')

    return redirect('home')


@login_required
@transaction.atomic
def nova_solicitacao_prospeccao(request):
    if request.user.grupo in ['lider_contrato', 'gerente_contrato', 'gerente_lider']:
        token_name = "nova_solicitacao_prospeccao"
        clientes = Cliente.objects.all().order_by('nome')
        if request.method == 'POST':
            form = SolicitacaoProspeccaoForm(request.POST, user=request.user)
            if form.is_valid():
                if not _consume_submission_token(request, token_name):
                    messages.warning(request, DUPLICATE_SUBMISSION_MESSAGE)
                    return redirect('lista_solicitacoes')
                solicitacao = form.save(commit=False)
                solicitacao.lider_contrato = request.user
                solicitacao.status = "Solicitação de prospecção"
                nome = request.user.get_full_name()
                if not nome:
                    nome = request.user.username

                solicitacao.solicitante = nome
                solicitacao.save()

                suprimentos = User.objects.filter(grupo="suprimento").values_list("email", flat=True)

                if suprimentos:
                    assunto = "Nova Solicitação de Prospecção"
                    mensagem = (
                        f"O usuário {request.user.get_full_name() or request.user.username} "
                        f"solicitou uma prospecção.\n\n"
                        f"Detalhes da solicitação:\n"
                        f"- ID: {solicitacao.id}\n"
                        f"- Valor Disponível: {solicitacao.valor_disponivel}\n"
                        f"- Descrição: {solicitacao.descricao}\n\n"
                        "Acesse o sistema HIDROGestão para mais informações.\n"
                        "https://hidrogestao.pythonanywhere.com/"
                    )
                    try:
                        send_mail(
                            assunto, mensagem,
                            FROM_EMAIL,
                            list(suprimentos),
                            fail_silently=False,
                        )
                    except Exception as e:
                        messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")
                    try:
                        send_mail(
                            assunto, mensagem,
                            FROM_EMAIL,
                            [solicitacao.lider_contrato.email],
                            fail_silently=False,
                        )
                    except Exception as e:
                        messages.warning(request, f"Erro ao enviar e-mail para o líder de contrato: {e}")
                    try:
                        send_request_notification_to_management(assunto, mensagem)
                    except Exception as e:
                        messages.warning(request, f"Erro ao enviar e-mail para diretoria e gerente de contrato: {e}")
                messages.success(request, "Solicitação de prospecção criada com sucesso! Por favor, cadastre os eventos que serão feitos pelo fornecedor.")
                return redirect('lista_solicitacoes')
            else:
                messages.error(request, "Por favor, corrija os erros abaixo e tente novamente.")
        else:
            form = SolicitacaoProspeccaoForm(user=request.user)
        return render(request, 'fornecedores/nova_solicitacao.html', {'form':form, 'clientes':clientes, 'submission_token': _get_submission_token(request, token_name)})

    else:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")


@login_required
@transaction.atomic
def nova_solicitacao_guarda_chuva(request):
    if request.user.grupo in ['lider_contrato', 'gerente_contrato', 'gerente_lider']:
        token_name = "nova_solicitacao_guarda_chuva"
        clientes = Cliente.objects.all().order_by('nome')
        if request.method == 'POST':
            form = SolicitacaoGuardaChuvaForm(request.POST, request.FILES, user=request.user)
            if form.is_valid():
                if not _consume_submission_token(request, token_name):
                    messages.warning(request, DUPLICATE_SUBMISSION_MESSAGE)
                    return redirect('lista_solicitacoes')
                solicitacao = form.save(commit=False)
                solicitacao.lider_contrato = request.user
                solicitacao.status = "Solicitação de contratação"
                solicitacao.guarda_chuva = True
                nome = request.user.get_full_name()
                if not nome:
                    nome = request.user.username

                solicitacao.solicitante = nome
                solicitacao.save()

                suprimentos = User.objects.filter(grupo="suprimento").values_list("email", flat=True)
                assunto = "Nova Solicitação de contratação guarda-chuva"
                mensagem = (
                    f"O usuário {request.user.get_full_name() or request.user.username} "
                    f"solicitou uma contratação do tipo guarda-chuva.\n\n"
                    f"Detalhes da solicitação:\n"
                    f"- ID: {solicitacao.id}\n"
                    f"- Valor Disponível: {solicitacao.valor_disponivel}\n"
                    f"- Descrição: {solicitacao.descricao}\n\n"
                    "Acesse o sistema HIDROGestão para mais informações.\n"
                    "https://hidrogestao.pythonanywhere.com/"
                )

                if suprimentos:
                    try:
                        send_mail(
                            assunto, mensagem,
                            FROM_EMAIL,
                            list(suprimentos),
                            fail_silently=False,
                        )
                    except Exception as e:
                        messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")
                if solicitacao.lider_contrato and solicitacao.lider_contrato.email:
                    try:
                        send_mail(
                            assunto, mensagem,
                            FROM_EMAIL,
                            [solicitacao.lider_contrato.email],
                            fail_silently=False,
                        )
                    except Exception as e:
                        messages.warning(request, f"Erro ao enviar e-mail para o líder de contrato: {e}")
                try:
                    send_request_notification_to_management(assunto, mensagem)
                except Exception as e:
                    messages.warning(request, f"Erro ao enviar e-mail para diretoria e gerente de contrato: {e}")
                messages.success(request, "Solicitação de contratação criada com sucesso!")
                return redirect('lista_solicitacoes')
            else:
                messages.error(request, "Por favor, corrija os erros abaixo e tente novamente.")
        else:
            form = SolicitacaoGuardaChuvaForm(user=request.user)
        return render(request, 'fornecedores/nova_solicitacao_guarda_chuva.html', {'form':form, 'clientes':clientes, 'submission_token': _get_submission_token(request, token_name)})

    else:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")


@login_required
def add_contrato(request):
    if request.user.grupo != "suprimento":
        return JsonResponse({"success": False, "error": "Somente Suprimento pode cadastrar projetos."}, status=403)
    if request.method == "POST":
        form = ContratoModalForm(request.POST)
        if form.is_valid():
            contrato = form.save(commit=False)
            contrato.status = 'ativo'
            contrato.lider_contrato = request.user
            contrato.save()

            suprimentos = User.objects.filter(grupo="suprimento", is_active=True).values_list("email", flat=True)

            if suprimentos:
                assunto = "Novo contrato cadastrado"
                mensagem = (
                    f"Um novo contrato foi cadastrado no sistema.\n\n"
                    f"Contrato: {contrato.cod_projeto}\n"
                    f"Cliente: {contrato.cliente}\n"
                    f"Objeto: {contrato.objeto}\n"
                    f"Cadastrado por: {request.user.get_full_name() or request.user.username}\n"
                    "Acesse o sistema HIDROGestão e complete o cadastro.\n"
                    "https://hidrogestao.pythonanywhere.com/"
                )
                try:
                    send_mail(
                        assunto, mensagem,
                        FROM_EMAIL,
                        list(suprimentos),
                        fail_silently=False,
                    )
                except Exception as e:
                    messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")

            return JsonResponse({
                "id": contrato.id,
                "nome": contrato.cod_projeto
            })
        else:
            return JsonResponse({"errors": form.errors}, status=400)

    return JsonResponse({"errors": {"__all__": ["Método inválido."]}}, status=405)


@login_required
def solicitar_os(request, contrato_id):
    if request.user.grupo not in ['gerente_lider', 'lider_contrato', 'gerente_contrato']:
        messages.error(request, "Você não tem permissão para isso.")
        return redirect("home")

    contrato = get_object_or_404(ContratoTerceiros, pk=contrato_id)
    token_name = f"solicitar_os:{contrato.pk}"

    if not contrato.guarda_chuva:
        messages.error(request, "A solicitação de OS está disponível apenas para contratos guarda-chuva.")
        return redirect("contrato_fornecedor_detalhe", pk=contrato.pk)

    if request.method == 'POST':
        form = SolicitacaoOrdemServicoForm(request.POST, user=request.user, contrato_fixo=contrato)
        form.fields['cod_projeto'].queryset = Contrato.objects.filter(
            lider_contrato=request.user
        ).distinct()
        if form.is_valid():
            if not _consume_submission_token(request, token_name):
                messages.warning(request, DUPLICATE_SUBMISSION_MESSAGE)
                return redirect("contrato_fornecedor_detalhe", pk=contrato.pk)
            os = form.save(commit=False)
            os.solicitante = request.user
            os.lider_contrato = os.cod_projeto.lider_contrato if os.cod_projeto else request.user
            os.status = 'pendente_gerente'
            os.aprovacao_gerente = 'pendente'
            os.aprovacao_diretor = 'pendente'
            os.contrato = contrato
            os.save()

            assunto = "Nova Solicitação de O.S."
            mensagem = (
                f"O usuário {request.user.get_full_name() or request.user.username} "
                f"solicitou uma Ordem de Serviço.\n\n"
                f"Detalhes da solicitação:\n"
                f"- ID: {os.id}\n"
                f"- Contrato: {os.cod_projeto}\n"
                f"- Valor Provisionado: {os.valor_previsto or 'Não Informado'}\n"
                f"- Descrição: {os.descricao}\n\n"
                "Acesse o sistema HIDROGestão para mais informações.\n"
                "https://hidrogestao.pythonanywhere.com/"
            )
            emails_aprovadores = list(
                User.objects.filter(grupo__in=["gerente_contrato", "diretoria"])
                .exclude(email__isnull=True)
                .exclude(email__exact="")
                .values_list("email", flat=True)
            )
            try:
                send_mail(
                    assunto, mensagem,
                    FROM_EMAIL,
                    list(set(emails_aprovadores)),
                    fail_silently=False,
                )
            except Exception as e:
                messages.warning(request, f"Erro ao enviar e-mail para aprovadores: {e}")

            messages.success(request, "Ordem de Serviço enviada para aprovação.")
            return redirect("home")
    else:
        form = SolicitacaoOrdemServicoForm(user=request.user, contrato_fixo=contrato)
        form.fields['cod_projeto'].queryset = Contrato.objects.filter(
            lider_contrato=request.user
        ).distinct()

    return render(request, 'fornecedores/solicitar_os.html', {'form': form, "contrato": contrato, "seleciona_contrato": False, "submission_token": _get_submission_token(request, token_name)})


def _prepare_direct_os_form(form, contrato):
    form.initial["contrato"] = contrato
    form.initial["cod_projeto"] = contrato.cod_projeto
    form.initial["coordenador"] = contrato.cod_projeto.coordenador if contrato.cod_projeto else None
    form.initial["lider_contrato"] = contrato.cod_projeto.lider_contrato if contrato.cod_projeto else None
    form.initial["status"] = "em_execucao"

    for field_name in ["contrato", "solicitacao", "status"]:
        form.fields.pop(field_name, None)

    if "cod_projeto" in form.fields:
        form.fields["cod_projeto"].required = True

    return form


@login_required
def cadastrar_os_contrato_guarda_chuva(request, contrato_id):
    if request.user.grupo != "suprimento":
        messages.error(request, "Você não tem permissão para isso.")
        return redirect("home")

    contrato = get_object_or_404(ContratoTerceiros, pk=contrato_id, guarda_chuva=True)

    if request.method == "POST":
        data = request.POST.copy()
        if "cod_projeto" not in data and contrato.cod_projeto_id:
            data["cod_projeto"] = contrato.cod_projeto_id
        form = OrdemServicoForm(data, request.FILES, user=request.user)
        form = _prepare_direct_os_form(form, contrato)
        if form.is_valid():
            ordem_servico = form.save(commit=False)
            ordem_servico.contrato = contrato
            ordem_servico.solicitacao = None
            if not ordem_servico.cod_projeto:
                form.add_error("cod_projeto", "Informe o projeto desta OS.")
                return render(
                    request,
                    "forms/os_form.html",
                    {
                        "form": form,
                        "direct_guarda_chuva": True,
                        "contrato_referencia": contrato,
                    },
                )
            if not ordem_servico.lider_contrato:
                ordem_servico.lider_contrato = ordem_servico.cod_projeto.lider_contrato
            if not ordem_servico.coordenador:
                ordem_servico.coordenador = ordem_servico.cod_projeto.coordenador
            ordem_servico.status = "em_execucao"
            ordem_servico.save()

            messages.success(request, "Ordem de Serviço cadastrada com sucesso!")
            return redirect(approval_return_url(request, reverse("detalhes_os", kwargs={"pk": ordem_servico.pk})))
    else:
        form = OrdemServicoForm(user=request.user)
        form = _prepare_direct_os_form(form, contrato)

    return render(
        request,
        "forms/os_form.html",
        {
            "form": form,
            "direct_guarda_chuva": True,
            "contrato_referencia": contrato,
            "cancel_url": approval_return_url(request, reverse("contrato_fornecedor_detalhe", args=[contrato.pk])),
        },
    )


@login_required
def solicitar_os_com_contrato(request):
    if request.user.grupo not in ['gerente_lider', 'lider_contrato', 'gerente_contrato']:
        messages.error(request, "Você não tem permissão para isso.")
        return redirect("home")

    token_name = "solicitar_os_com_contrato"
    if request.method == 'POST':
        form = SolicitacaoOrdemServicoSemContratoForm(request.POST, user=request.user)
        if form.is_valid():
            if not _consume_submission_token(request, token_name):
                messages.warning(request, DUPLICATE_SUBMISSION_MESSAGE)
                return redirect("home")
            os = form.save(commit=False)
            os.solicitante = request.user
            os.lider_contrato = os.cod_projeto.lider_contrato if os.cod_projeto else request.user
            os.status = 'pendente_gerente'
            os.aprovacao_gerente = 'pendente'
            os.aprovacao_diretor = 'pendente'
            os.save()

            assunto = "Nova Solicitação de O.S."
            mensagem = (
                f"O usuário {request.user.get_full_name() or request.user.username} "
                f"solicitou uma Ordem de Serviço.\n\n"
                f"Detalhes da solicitação:\n"
                f"- ID: {os.id}\n"
                f"- Contrato: {os.contrato}\n"
                f"- Valor Provisionado: {os.valor_previsto or 'Não Informado'}\n"
                f"- Descrição: {os.descricao}\n\n"
                "Acesse o sistema HIDROGestão para mais informações.\n"
                "https://hidrogestao.pythonanywhere.com/"
            )

            emails_aprovadores = list(
                User.objects.filter(grupo__in=["gerente_contrato", "diretoria"])
                .exclude(email__isnull=True)
                .exclude(email__exact="")
                .values_list("email", flat=True)
            )
            try:
                send_mail(
                    assunto,
                    mensagem,
                    FROM_EMAIL,
                    list(set(emails_aprovadores)),
                    fail_silently=False,
                )
            except Exception as e:
                messages.warning(request, f"Erro ao enviar e-mail para aprovadores: {e}")

            messages.success(request, "Ordem de Serviço solicitada com sucesso!")
            return redirect("detalhe_ordem_servico", pk=os.pk)
    else:
        form = SolicitacaoOrdemServicoSemContratoForm(user=request.user)

    return render(
        request,
        'fornecedores/solicitar_os.html',
        {"form": form, "contrato": None, "seleciona_contrato": True, "submission_token": _get_submission_token(request, token_name)},
    )


def _notify_os_supply_minute_request(os_request):
    emails_suprimentos = list(
        User.objects.filter(grupo="suprimento")
        .exclude(email__isnull=True)
        .exclude(email__exact="")
        .values_list("email", flat=True)
    )
    if not emails_suprimentos:
        return

    assunto = f"Solicitacao de OS #{os_request.pk} - Inserir minuta"
    mensagem = (
        f"A solicitacao de Ordem de Servico #{os_request.pk} foi aprovada por "
        f"Gerência de Contratos e Diretoria.\n\n"
        f"Titulo: {os_request.titulo}\n"
        f"Contrato: {os_request.contrato}\n"
        f"Projeto: {os_request.cod_projeto}\n\n"
        "A proxima etapa e inserir a minuta da OS no sistema.\n"
        "https://hidrogestao.pythonanywhere.com/"
    )
    send_mail(
        assunto,
        mensagem,
        FROM_EMAIL,
        list(set(emails_suprimentos)),
        fail_silently=False,
    )


def _notify_os_minute_ready_for_manager(os_request):
    emails_gerencia = _group_emails("gerente_contrato")
    if not emails_gerencia:
        return

    assunto = f"Solicitacao de OS #{os_request.pk} - Minuta para avaliacao"
    mensagem = (
        f"A minuta da Ordem de Servico #{os_request.pk} foi inserida pelo suprimento.\n\n"
        f"Titulo: {os_request.titulo}\n"
        f"Contrato: {os_request.contrato}\n"
        f"Projeto: {os_request.cod_projeto}\n\n"
        "A proxima etapa e a avaliacao da minuta pela Gerência de Contratos.\n"
        "https://hidrogestao.pythonanywhere.com/"
    )
    send_mail(
        assunto,
        mensagem,
        FROM_EMAIL,
        list(set(emails_gerencia)),
        fail_silently=False,
    )


def _notify_os_minute_rejected(os_request):
    emails_suprimentos = list(
        User.objects.filter(grupo="suprimento")
        .exclude(email__isnull=True)
        .exclude(email__exact="")
        .values_list("email", flat=True)
    )
    if not emails_suprimentos:
        return

    assunto = f"Solicitacao de OS #{os_request.pk} - Minuta reprovada"
    mensagem = (
        f"A minuta da Ordem de Servico #{os_request.pk} foi reprovada pela Gerência de Contratos.\n\n"
        f"Titulo: {os_request.titulo}\n"
        f"Contrato: {os_request.contrato}\n"
        f"Projeto: {os_request.cod_projeto}\n"
        f"Justificativa: {os_request.justificativa_reprovacao_gerente or '-'}\n\n"
        "A proxima etapa e o suprimento revisar e reenviar a minuta da OS.\n"
        "https://hidrogestao.pythonanywhere.com/"
    )
    send_mail(
        assunto,
        mensagem,
        FROM_EMAIL,
        list(set(emails_suprimentos)),
        fail_silently=False,
    )


def _notify_os_completed(os_request):
    destinatarios = set()

    for grupo in ["suprimento", "gerente_contrato", "diretoria"]:
        for email in (
            User.objects.filter(grupo=grupo)
            .exclude(email__isnull=True)
            .exclude(email__exact="")
            .values_list("email", flat=True)
        ):
            destinatarios.add(email)

    for usuario in [os_request.solicitante, os_request.lider_contrato, os_request.coordenador]:
        if usuario and getattr(usuario, "email", None):
            destinatarios.add(usuario.email)

    if not destinatarios:
        return

    assunto = f"Solicitacao de OS #{os_request.pk} - OS cadastrada"
    mensagem = (
        f"A Ordem de Servico #{os_request.pk} concluiu o fluxo de aprovacoes e foi cadastrada no sistema.\n\n"
        f"Titulo: {os_request.titulo}\n"
        f"Contrato: {os_request.contrato}\n"
        f"Projeto: {os_request.cod_projeto}\n"
        f"Valor previsto: {os_request.valor_previsto or '-'}\n"
        f"Prazo de execucao: {format_date_br(os_request.prazo_execucao)}\n"
        f"Data prevista de pagamento: {format_date_br(os_request.data_prevista_pagamento)}\n\n"
        "Acesse o sistema HIDROGestão para acompanhar a execução.\n"
        "https://hidrogestao.pythonanywhere.com/"
    )
    send_mail(
        assunto,
        mensagem,
        FROM_EMAIL,
        sorted(destinatarios),
        fail_silently=False,
    )


@login_required
@proteger_fluxo_solicitacao(SolicitacaoOrdemServico)
def editar_ordem_servico(request, pk):
    if request.user.grupo not in ['gerente', 'gerente_lider', 'gerente_contrato', 'suprimento']:
        messages.error(request, "Você não tem permissão para isso.")
        return redirect('home')

    os = get_object_or_404(SolicitacaoOrdemServico, pk=pk)

    if request.user.grupo == 'lider_contrato' and os.lider_contrato != request.user:
        messages.error(request, "Você não tem permissão para editar esta OS.")
        return redirect('detalhe_ordem_servico', pk=os.pk)

    if request.user.grupo == 'gerente_lider':
        if not user_shares_center_with_coordinator(request.user, os.coordenador):
            messages.error(request, "Você não tem permissão para editar esta OS.")
            return redirect('detalhe_ordem_servico', pk=os.pk)

    if os.status == 'finalizada':
        messages.warning(request, "Esta OS está finalizada e não pode ser editada.")
        return redirect('detalhe_ordem_servico', pk=os.pk)

    if os.status in ['aprovada', 'finalizada']:
        messages.warning(request, "Esta OS não pode mais ser editada.")
        return redirect('detalhe_ordem_servico', pk=os.pk)

    if request.method == 'POST':
        form = SolicitacaoOrdemServicoForm(request.POST, instance=os)
        if form.is_valid():
            form.save()
            messages.success(request, "Ordem de Serviço atualizada com sucesso!")
            return redirect('detalhe_ordem_servico', pk=os.pk)
    else:
        form = SolicitacaoOrdemServicoForm(instance=os)

    context = {
        'form': form,
        'os': os
    }

    return render(request, 'gestao_contratos/editar_ordem_servico.html', context)


@login_required
@proteger_fluxo_solicitacao(SolicitacaoOrdemServico)
def aprovar_os_lider(request, pk, acao):
    os = get_object_or_404(SolicitacaoOrdemServico, pk=pk)
    messages.warning(
        request,
        "Esta etapa nao faz mais parte do fluxo de solicitacao de OS."
    )
    return redirect('detalhe_ordem_servico', pk=os.pk)


@login_required
@proteger_fluxo_solicitacao(SolicitacaoOrdemServico)
@locked_action(SolicitacaoOrdemServico)
def upload_contrato_os(request, pk):
    os = get_object_or_404(SolicitacaoOrdemServico, pk=pk)

    if request.user.grupo != 'suprimento':
        messages.error(request, "Você não tem permissão para isso!")
        return redirect('detalhe_ordem_servico', pk=os.pk)

    if os.status != 'pendente_suprimento':
        messages.warning(
            request,
            "A minuta so pode ser inserida quando a OS estiver pendente do suprimento."
        )
        return redirect('detalhe_ordem_servico', pk=os.pk)

    if request.method == 'POST':
        form = UploadContratoOSForm(request.POST, request.FILES, instance=os)
        if form.is_valid():
            form.save()
            os.status = 'pendente_minuta_gerente'
            os.save(update_fields=['status', 'arquivo_os'])

            try:
                _notify_os_minute_ready_for_manager(os)
            except Exception as e:
                messages.warning(request, f"Erro ao enviar e-mail para a gerência de contratos: {e}")

            messages.success(request, "Minuta da OS inserida com sucesso!")
            return redirect('detalhe_ordem_servico', pk=os.pk)
    else:
        form = UploadContratoOSForm(instance=os)

    return render(
        request,
        'gestao_contratos/upload_contrato_os.html',
        {
            'form': form,
            'os': os,
            'generation_url': reverse_lazy("gerar_os_docm", kwargs={"pk": os.pk}),
        }
    )


@login_required
@proteger_fluxo_solicitacao(SolicitacaoOrdemServico)
def regredir_solicitacao_os(request, pk):
    os_request = get_object_or_404(SolicitacaoOrdemServico, pk=pk)

    if request.method != "POST":
        return redirect("detalhe_ordem_servico", pk=os_request.pk)

    target_status = request.POST.get("target_status") or "pendente_suprimento"
    if not can_supply_regress_os_request_to_status(request.user, os_request, target_status):
        messages.error(request, "Você não tem permissão para regredir esta solicitação de OS.")
        return redirect("detalhe_ordem_servico", pk=os_request.pk)

    apply_os_request_regression(os_request, target_status)

    try:
        _notify_os_request_regression(os_request, request.user, target_status)
    except Exception as e:
        messages.warning(request, f"Erro ao enviar e-mail para os responsáveis da etapa: {e}")

    messages.success(
        request,
        f"Solicitação de OS regredida para {OS_REQUEST_STATUS_LABELS.get(target_status, target_status)}.",
    )
    return redirect("detalhe_ordem_servico", pk=os_request.pk)


@login_required
@require_POST
@proteger_fluxo_solicitacao(SolicitacaoOrdemServico)
@locked_action(SolicitacaoOrdemServico)
def aprovar_os_gerente_contrato(request, pk, acao):
    os = get_object_or_404(SolicitacaoOrdemServico, pk=pk)
    justificativa = request.POST.get("justificativa", "").strip()

    if not user_has_gerente_contrato_role(request.user):
        messages.error(request, "Você não tem permissão para esta ação.")
        return redirect('detalhe_ordem_servico', pk=os.pk)

    if os.status not in ['pendente_gerente', 'pendente_minuta_gerente']:
        messages.warning(request, "Esta OS nao esta pendente da Gerência de Contrato.")
        return redirect('detalhe_ordem_servico', pk=os.pk)

    if acao not in ['aprovar', 'reprovar']:
        messages.error(request, "Ação inválida.")
        return redirect('detalhe_ordem_servico', pk=os.pk)

    if os.status == 'pendente_gerente':
        if acao == 'reprovar':
            if request.method != "POST" or not justificativa:
                messages.error(request, "A justificativa é obrigatória para reprovar a solicitação de OS.")
                return redirect('detalhe_ordem_servico', pk=os.pk)
            os.status = 'solicitacao_os'
            os.aprovacao_gerente = 'reprovado'
            os.aprovado_gerente_em = timezone.now()
            os.justificativa_reprovacao_gerente = justificativa
            os.save(update_fields=['status', 'aprovacao_gerente', 'aprovado_gerente_em', 'justificativa_reprovacao_gerente'])
            try:
                _send_stage_return_notification(
                    f"Solicitação de OS #{os.pk} - Ajustes solicitados",
                    (
                        f"Olá!\n\n"
                        f"A solicitação de OS #{os.pk} retornou para a etapa anterior após reprovação da Gerência de Contrato.\n\n"
                        f"Justificativa: {justificativa}\n\n"
                        "A próxima ação é revisar a solicitação e providenciar os ajustes necessários no sistema.\n"
                        "https://hidrogestao.pythonanywhere.com/"
                    ),
                    [_safe_user_email(os.solicitante)],
                )
            except Exception as e:
                messages.warning(request, f"Erro ao enviar e-mail de reprovação: {e}")
            messages.error(request, "Solicitacao de OS reprovada pela Gerência de Contrato.")
            return redirect('detalhe_ordem_servico', pk=os.pk)

        os.aprovacao_gerente = 'aprovado'
        os.aprovado_gerente_em = timezone.now()
        os.justificativa_reprovacao_gerente = None
        os.status = 'pendente_suprimento' if os.aprovacao_diretor == 'aprovado' else 'pendente_diretoria'
        os.save(update_fields=['status', 'aprovacao_gerente', 'aprovado_gerente_em', 'justificativa_reprovacao_gerente'])

        if os.status == 'pendente_suprimento':
            try:
                _notify_os_supply_minute_request(os)
            except Exception as e:
                messages.warning(request, f"Erro ao enviar e-mail para o suprimento: {e}")
            messages.success(request, "Solicitacao de OS aprovada e enviada ao suprimento para inserir a minuta.")
        else:
            messages.success(request, "Solicitacao de OS aprovada pela Gerência de Contrato e enviada para a Diretoria.")
        return redirect('detalhe_ordem_servico', pk=os.pk)

    if acao == 'reprovar':
        if not justificativa:
            messages.error(request, "A justificativa é obrigatória para reprovar a minuta da OS.")
            return redirect('detalhe_ordem_servico', pk=os.pk)
        os.status = 'pendente_suprimento'
        os.aprovacao_gerente = 'reprovado'
        os.aprovado_gerente_em = timezone.now()
        os.justificativa_reprovacao_gerente = justificativa
        os.save(update_fields=['status', 'aprovacao_gerente', 'aprovado_gerente_em', 'justificativa_reprovacao_gerente'])
        try:
            _notify_os_minute_rejected(os)
        except Exception as e:
            messages.warning(request, f"Erro ao enviar e-mail para o suprimento: {e}")
        messages.error(request, "Minuta da OS reprovada pela Gerência de Contrato.")
        return redirect('detalhe_ordem_servico', pk=os.pk)

    if not os.arquivo_os or os.aprovacao_diretor != "aprovado":
        messages.error(request, "A OS precisa de minuta e aprovação da diretoria.")
        return redirect("detalhe_ordem_servico", pk=os.pk)

    os.status = 'aprovada'
    os.aprovacao_gerente = 'aprovado'
    os.aprovado_gerente_em = timezone.now()
    os.justificativa_reprovacao_gerente = None
    os.save(update_fields=['status', 'aprovacao_gerente', 'aprovado_gerente_em', 'justificativa_reprovacao_gerente'])

    OS.objects.create(
        contrato=os.contrato,
        solicitacao=os,
        cod_projeto=os.cod_projeto,
        coordenador=os.coordenador,
        lider_contrato=os.lider_contrato,
        titulo=os.titulo,
        descricao=os.descricao,
        valor=os.valor_previsto if os.valor_previsto else None,
        data_prevista_pagamento=os.data_prevista_pagamento,
        prazo_execucao=os.prazo_execucao if os.prazo_execucao else None,
        arquivo_os=os.arquivo_os if os.arquivo_os else None,
    )
    try:
        _notify_os_completed(os)
    except Exception as e:
        messages.warning(request, f"Erro ao enviar e-mail de conclusão da OS: {e}")
    messages.success(request, "Minuta aprovada e OS cadastrada com sucesso.")

    return redirect('detalhe_ordem_servico', pk=os.pk)


@login_required
@require_POST
@proteger_fluxo_solicitacao(SolicitacaoOrdemServico)
@locked_action(SolicitacaoOrdemServico)
def aprovar_os_diretoria(request, pk, acao):
    os = get_object_or_404(SolicitacaoOrdemServico, pk=pk)
    return_url = approval_return_url(request, reverse("detalhe_ordem_servico", args=[pk]))
    justificativa = request.POST.get("justificativa", "").strip()

    if request.user.grupo != 'diretoria':
        messages.error(request, "Você não tem permissão para esta ação.")
        return redirect('detalhe_ordem_servico', pk=os.pk)

    if os.status not in ['pendente_gerente', 'pendente_diretoria']:
        messages.warning(request, "Esta OS nao esta pendente da Diretoria.")
        return redirect('detalhe_ordem_servico', pk=os.pk)
    if os.status == 'pendente_gerente' and not user_can_cover_gerente_contrato(request.user):
        messages.error(request, "Esta OS ainda aguarda a Gerência de Contrato.")
        return redirect('detalhe_ordem_servico', pk=os.pk)

    if acao not in ['aprovar', 'reprovar']:
        messages.error(request, "Ação inválida.")
        return redirect('detalhe_ordem_servico', pk=os.pk)

    if acao == 'reprovar':
        if request.method != "POST" or not justificativa:
            messages.error(request, "A justificativa é obrigatória para reprovar a solicitação de OS.")
            return redirect('detalhe_ordem_servico', pk=os.pk)
        cobre_gerente = user_can_cover_gerente_contrato(request.user) and os.aprovacao_gerente in [None, '', 'pendente']
        data_avaliacao = timezone.now()
        os.status = 'solicitacao_os' if cobre_gerente else 'pendente_gerente'
        os.aprovacao_diretor = 'reprovado'
        os.aprovado_diretor_em = data_avaliacao
        os.justificativa_reprovacao_diretor = justificativa
        update_fields = ['status', 'aprovacao_diretor', 'aprovado_diretor_em', 'justificativa_reprovacao_diretor']
        if cobre_gerente:
            os.aprovacao_gerente = 'reprovado'
            os.aprovado_gerente_em = data_avaliacao
            os.justificativa_reprovacao_gerente = justificativa
            update_fields.extend(['aprovacao_gerente', 'aprovado_gerente_em', 'justificativa_reprovacao_gerente'])
        os.save(update_fields=update_fields)
        try:
            _send_stage_return_notification(
                f"Solicitação de OS #{os.pk} - Retornada para nova avaliação",
                (
                    f"Olá!\n\n"
                    f"A solicitação de OS #{os.pk} foi reprovada pela Diretoria e retornou para a etapa anterior.\n\n"
                    f"Justificativa: {justificativa}\n\n"
                    "A próxima ação é reavaliar a solicitação na Gerência de Contrato.\n"
                    "https://hidrogestao.pythonanywhere.com/"
                ),
                _group_emails("gerente_contrato"),
            )
        except Exception as e:
            messages.warning(request, f"Erro ao enviar e-mail de reprovação: {e}")
        messages.error(request, "Solicitacao de OS reprovada pela Diretoria.")
        return redirect(return_url)

    cobre_gerente = user_can_cover_gerente_contrato(request.user) and os.aprovacao_gerente in [None, '', 'pendente']
    data_avaliacao = timezone.now()
    os.aprovacao_diretor = 'aprovado'
    os.aprovado_diretor_em = data_avaliacao
    os.justificativa_reprovacao_diretor = None
    update_fields = ['status', 'aprovacao_diretor', 'aprovado_diretor_em', 'justificativa_reprovacao_diretor']
    if cobre_gerente:
        os.aprovacao_gerente = 'aprovado'
        os.aprovado_gerente_em = data_avaliacao
        os.justificativa_reprovacao_gerente = None
        update_fields.extend(['aprovacao_gerente', 'aprovado_gerente_em', 'justificativa_reprovacao_gerente'])
    os.status = 'pendente_suprimento' if os.aprovacao_gerente == 'aprovado' else 'pendente_gerente'
    os.save(update_fields=update_fields)

    if os.status == 'pendente_suprimento':
        try:
            _notify_os_supply_minute_request(os)
        except Exception as e:
            messages.warning(request, f"Erro ao enviar e-mail para o suprimento: {e}")
        messages.success(request, "Solicitacao de OS aprovada e enviada ao suprimento para inserir a minuta.")
    else:
        messages.success(request, "Solicitacao de OS aprovada pela Diretoria e aguardando a Gerência de Contrato.")

    return redirect(return_url)


@login_required
@financeiro_read_only
def lista_solicitacoes(request):
    from .permissions import is_internal
    from .solicitacao_services import MODELOS
    from .solicitacao_queries import escopo_solicitacoes, filtrar_solicitacoes
    from .forms import PeriodoSolicitacoesForm
    if not is_internal(request.user):
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")
    visualizacao = request.GET.get("visualizacao", "ativas")
    if visualizacao not in {"ativas", "arquivadas", "todas"}:
        visualizacao = "ativas"
    busca = request.GET.get("q", "").strip()
    status_filtro = request.GET.get("status", "").strip()
    if status_filtro == "cancelada":
        status_filtro = "Cancelada"
    responsavel_filtro = request.GET.get("responsavel", "").strip()
    tipo_filtro = request.GET.get("tipo", "")
    if tipo_filtro not in MODELOS:
        tipo_filtro = ""
    ordem = request.GET.get("ordem", "-data_solicitacao")
    if ordem not in {"data_solicitacao", "-data_solicitacao", "id", "-id", "status"}:
        ordem = "-data_solicitacao"
    periodo = PeriodoSolicitacoesForm(request.GET)
    inicio = fim = None
    if periodo.is_valid():
        inicio, fim = periodo.cleaned_data.get("inicio"), periodo.cleaned_data.get("fim")
    else:
        messages.error(request, "Informe um período válido, com a data inicial anterior ou igual à final.")
    conjuntos = {tipo: escopo_solicitacoes(request.user, model) for tipo, model in MODELOS.items()}
    status_labels = {}
    for tipo, queryset in conjuntos.items():
        if tipo_filtro and tipo_filtro != tipo:
            conjuntos[tipo] = queryset.none()
            continue
        status_field = "etapa_listagem" if tipo == "aditivo" else "status"
        labels = dict(SolicitacaoOrdemServico.STATUS_CHOICES) if tipo == "os" else {}
        for value in queryset.em_visualizacao(visualizacao).values_list(status_field, flat=True).distinct():
            status_labels["Cancelada" if tipo == "os" and value == "cancelada" else value] = labels.get(value, value)
    status_opcoes = sorted(status_labels.items(), key=lambda item: item[1])
    conjuntos = {tipo: filtrar_solicitacoes(queryset, visualizacao=visualizacao, busca=busca,
        status=status_filtro, ordem=ordem, responsavel=responsavel_filtro, inicio=inicio, fim=fim)
        for tipo, queryset in conjuntos.items()}
    solicitacoes, solicitacoes_c = conjuntos["prospeccao"], conjuntos["contratacao"]
    os, aditivos_queryset = conjuntos["os"], conjuntos["aditivo"]

    prospeccao_audit_map = build_latest_audit_map(
        SolicitacaoProspeccao,
        list(solicitacoes.values_list("pk", flat=True)),
    )
    contratacao_audit_map = build_latest_audit_map(
        SolicitacaoContrato,
        list(solicitacoes_c.values_list("pk", flat=True)),
    )
    os_audit_map = build_latest_audit_map(
        SolicitacaoOrdemServico,
        list(os.values_list("pk", flat=True)),
    )
    sla_config_map = get_sla_config_map()
    sla_holiday_dates = build_holiday_date_set()

    lista_solicitacoes = []
    for s in solicitacoes:
        proposta_escolhida = PropostaFornecedor.objects.filter(
            solicitacao=s,
            fornecedor=s.fornecedor_escolhido
        ).first()

        contrato = DocumentoContratoTerceiro.objects.filter(solicitacao=s).first()
        s.sla_display = build_request_sla_display(
            s,
            prospeccao_audit_map=prospeccao_audit_map,
            config_map=sla_config_map,
            holiday_dates=sla_holiday_dates,
        )
        lista_solicitacoes.append({
            "solicitacao": s,
            "fornecedor": s.fornecedor_escolhido,
            "proposta": proposta_escolhida,
            "contrato": contrato
        })

    for s in solicitacoes_c:
        proposta_escolhida = None

        contrato = None
        s.sla_display = build_request_sla_display(
            s,
            contratacao_audit_map=contratacao_audit_map,
            config_map=sla_config_map,
            holiday_dates=sla_holiday_dates,
        )
        lista_solicitacoes.append({
            "solicitacao": s,
            "fornecedor": s.fornecedor_escolhido,
            "proposta": proposta_escolhida,
            "contrato": contrato
        })

    paginator = Paginator(solicitacoes, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    paginator_c = Paginator(solicitacoes_c, 10)
    page_number_c = request.GET.get('page_c')
    page_obj_c = paginator_c.get_page(page_number_c)

    paginator_os = Paginator(os, 10)
    page_number_os = request.GET.get('page_os')
    page_obj_os = paginator_os.get_page(page_number_os)

    paginator_aditivos = Paginator(aditivos_queryset, 10)
    page_number_aditivos = request.GET.get('page_ad')
    page_obj_aditivos = paginator_aditivos.get_page(page_number_aditivos)

    for solicitacao in page_obj:
        preparar_controles(solicitacao, request.user)
        solicitacao.sla_display = build_request_sla_display(
            solicitacao,
            prospeccao_audit_map=prospeccao_audit_map,
            config_map=sla_config_map,
            holiday_dates=sla_holiday_dates,
        )
        solicitacao.can_regress_supplier_approval = can_supply_regress_supplier_approval(request.user, solicitacao)
        solicitacao.regression_options = get_regression_options_for_request(request.user, solicitacao)
    for solicitacao in page_obj_c:
        preparar_controles(solicitacao, request.user)
        solicitacao.sla_display = build_request_sla_display(
            solicitacao,
            contratacao_audit_map=contratacao_audit_map,
            config_map=sla_config_map,
            holiday_dates=sla_holiday_dates,
        )
        solicitacao.can_edit_contract_request = can_user_edit_contract_request(request.user, solicitacao)
        solicitacao.can_adjust_rejected_supplier = can_user_adjust_rejected_contract_request(request.user, solicitacao)
        solicitacao.can_regress_supplier_approval = can_supply_regress_supplier_approval(request.user, solicitacao)
        solicitacao.regression_options = get_regression_options_for_request(request.user, solicitacao)
    for solicitacao_os in page_obj_os:
        preparar_controles(solicitacao_os, request.user)
        solicitacao_os.sla_display = build_request_sla_display(
            solicitacao_os,
            os_audit_map=os_audit_map,
            config_map=sla_config_map,
            holiday_dates=sla_holiday_dates,
        )
        solicitacao_os.regression_options = get_os_regression_options_for_request(request.user, solicitacao_os)
    for aditivo in page_obj_aditivos:
        preparar_controles(aditivo, request.user)
        aditivo.sla_display = build_request_sla_display(
            aditivo,
            config_map=sla_config_map,
            holiday_dates=sla_holiday_dates,
        )

    context = {
            'visualizacao': visualizacao, 'busca': busca, 'status_filtro': status_filtro,
            'status_opcoes': status_opcoes, 'ordem': ordem,
            'tipo_filtro': tipo_filtro, 'responsavel_filtro': responsavel_filtro,
            'inicio_filtro': request.GET.get('inicio', ''), 'fim_filtro': request.GET.get('fim', ''),
            'page_obj': page_obj,
            'page_obj_contrato': page_obj_c,
            "lista_solicitacoes": lista_solicitacoes,
            'ordens_servico_page': page_obj_os,
            'aditivos_page': page_obj_aditivos,
            'can_act_as_gerente_contrato': user_has_gerente_contrato_role(request.user),
        }

    return render(request, 'gestao_contratos/lista_solicitacoes.html', context)


@login_required
@require_POST
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
@locked_action(SolicitacaoProspeccao)
def aprovar_solicitacao(request, pk, acao):
    if request.user.grupo not in ["suprimento"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk)
    if solicitacao.status not in {"Solicitação de prospecção", "Em análise"}:
        messages.error(request, "Esta solicitação já avançou de etapa.")
        return redirect("detalhes_solicitacao", pk=solicitacao.pk)
    if acao not in {"aprovar", "reprovar"}:
        return JsonResponse({"error": "Ação inválida."}, status=400)
    justificativa = request.POST.get("justificativa", "").strip()
    if acao == "aprovar":
        if not solicitacao.guarda_chuva and not solicitacao.evento_set.exists():
            messages.error(request, "Cadastre ao menos um evento antes de aprovar esta solicitação.")
            return redirect("detalhes_solicitacao", pk=solicitacao.pk)
        solicitacao.status = "Aprovada pelo suprimento"
        solicitacao.aprovado = True
    elif acao == "reprovar":
        if request.method != "POST" or not justificativa:
            messages.error(request, "A justificativa é obrigatória para reprovar.")
            return redirect("detalhes_solicitacao", pk=solicitacao.pk)
        solicitacao.status = "Solicitação de prospecção"
        solicitacao.aprovado = None
        solicitacao.justificativa_gerencia = justificativa

        responsavel = solicitacao.lider_contrato or solicitacao.coordenador
        nome_responsavel = (
            responsavel.get_full_name() or responsavel.username
            if responsavel and hasattr(responsavel, "username")
            else "responsável"
        )
        assunto = f"Solicitação de prospecção #{solicitacao.id} - Ajustes solicitados"
        mensagem = (
            f"Olá, {nome_responsavel}!\n\n"
            f"A solicitação de prospecção #{solicitacao.id} retornou para a etapa anterior após reprovação do Suprimento.\n\n"
            f"Justificativa: {justificativa}\n\n"
            "A próxima ação é revisar a solicitação e providenciar os ajustes necessários no sistema.\n"
            "https://hidrogestao.pythonanywhere.com/"
        )
        try:
            _send_stage_return_notification(assunto, mensagem, [_safe_user_email(responsavel)])
        except Exception as e:
            messages.warning(request, f"Erro ao enviar e-mail de reprovação: {e}")

    solicitacao.data_aprovacao = timezone.now()
    solicitacao.aprovado_por = request.user
    solicitacao.save()

    return redirect('lista_solicitacoes')


@login_required
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
@locked_action(SolicitacaoProspeccao)
def triagem_fornecedores(request, pk):
    if request.user.grupo not in ["suprimento"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    condicoes_choices = PropostaFornecedor.CONDICOES_CHOICES
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk, aprovado=True)
    fornecedores = EmpresaTerceira.objects.all().order_by('nome')

    # Mapeia fornecedores -> indicadores
    fornecedores_indicadores = {
        f.id: Indicadores.objects.filter(empresa_terceira=f) or None
        for f in fornecedores
    }

    # Mapeia propostas -> todos os fornecedores
    propostas_dict = {}
    for f in fornecedores:
        try:
            propostas_dict[f.id] = PropostaFornecedor.objects.get(solicitacao=solicitacao, fornecedor=f)
        except PropostaFornecedor.DoesNotExist:
            propostas_dict[f.id] = None

    if request.method == "POST":
        if solicitacao.status not in {"Aprovada pelo suprimento", "Triagem realizada", "Sem fornecedor adequado", "Em análise"}:
            messages.error(request, "Retorne à etapa de triagem antes de alterar propostas.")
            return redirect("detalhes_solicitacao", pk=solicitacao.pk)
        fornecedores_ids = request.POST.getlist("fornecedores")
        parsed_proposals = {}
        try:
            selected = list(EmpresaTerceira.objects.filter(pk__in=fornecedores_ids))
            if len(selected) != len(set(fornecedores_ids)):
                raise ValidationError("Selecione fornecedores válidos.")
            for supplier in selected:
                raw_value = request.POST.get(f"valor_{supplier.pk}")
                amount = parse_decimal_from_form_value(raw_value)
                if amount is not None and amount < 0:
                    raise ValidationError("A proposta não pode ter valor negativo.")
                if amount is not None:
                    PropostaFornecedor._meta.get_field("valor_proposta").clean(amount, None)
                condition = request.POST.get(f"condicao_{supplier.pk}")
                valid_conditions = set(dict(PropostaFornecedor.CONDICOES_CHOICES)) | {"30", "60", "90"}
                if condition and condition not in valid_conditions:
                    raise ValidationError("Selecione uma condição de pagamento válida.")
                validity = request.POST.get(f"prazo_{supplier.pk}")
                if validity:
                    date.fromisoformat(validity)
                parsed_proposals[str(supplier.pk)] = amount
        except (ValidationError, ValueError, TypeError):
            messages.error(request, "Revise os fornecedores, valores e datas das propostas antes de salvar.")
            return redirect("triagem_fornecedores", pk=solicitacao.pk)

        if "nenhum_fornecedor" in request.POST:
            solicitacao.fornecedores_selecionados.clear()
            solicitacao.triagem_realizada = False
            solicitacao.status = "Sem fornecedor adequado"
            solicitacao.save()
            messages.info(request, "Nenhum fornecedor foi considerado ideal.")
            return redirect("lista_solicitacoes")

        if fornecedores_ids:
            # Atualiza os fornecedores selecionados
            solicitacao.fornecedores_selecionados.set(fornecedores_ids)
            solicitacao.triagem_realizada = True
            solicitacao.status = "Triagem realizada"
            solicitacao.nenhum_fornecedor_ideal = False
            solicitacao.save()

            # Para cada fornecedor selecionado, salva/atualiza proposta
            for f_id in fornecedores_ids:
                fornecedor = get_object_or_404(EmpresaTerceira, pk=f_id)
                valor = request.POST.get(f"valor_{f_id}")
                prazo_validade = request.POST.get(f"prazo_{f_id}")
                condicao = request.POST.get(f"condicao_{f_id}")
                arquivo = request.FILES.get(f"arquivo_{f_id}")

                if valor or arquivo or condicao or prazo_validade:
                    proposta_obj, _ = PropostaFornecedor.objects.get_or_create(
                        solicitacao=solicitacao,
                        fornecedor=fornecedor,
                    )
                    if valor:
                        proposta_obj.valor_proposta = parsed_proposals[str(f_id)]
                    if prazo_validade:
                        proposta_obj.prazo_validade = prazo_validade
                    if arquivo:
                        proposta_obj.arquivo_proposta = arquivo
                    if condicao:
                        proposta_obj.condicao_pagamento = condicao
                    proposta_obj.save()

            # Notifica liderança responsável pelo fluxo
            destinatario = solicitacao.lider_contrato
            assunto = "Triagem de fornecedores realizada"
            mensagem = (
                f"Olá, {destinatario.username if destinatario else 'responsável'}\n\n"
                f"A equipe de suprimentos realizou uma triagem de fornecedores para você. \n\n"
                "Por favor, entre no sistema HIDROGestão para selecionar sua escolha.\n"
                "https://hidrogestao.pythonanywhere.com/"
            )
            if destinatario and destinatario.email:
                try:
                    send_mail(
                        assunto, mensagem,
                        FROM_EMAIL,
                        [destinatario.email],
                        fail_silently=False,
                    )
                except Exception as e:
                    messages.warning(request, f"Erro ao enviar e-mail para {destinatario.username}: {e}")
            messages.success(request, "Triagem e propostas salvas com sucesso!")
            return redirect("lista_solicitacoes")

        else:
            solicitacao.fornecedores_selecionados.clear()
            solicitacao.triagem_realizada = False
            messages.warning(request, "Nenhum fornecedor foi selecionado.")
            return redirect("lista_solicitacoes")

    context = {
        'solicitacao': solicitacao,
        'fornecedores': fornecedores,
        'fornecedores_selecionados': solicitacao.fornecedores_selecionados.all(),
        'fornecedores_indicadores': fornecedores_indicadores,
        'propostas_dict': propostas_dict,
        'condicoes_choices': condicoes_choices,
    }
    return render(request, 'fornecedores/triagem_fornecedores.html', context)


@login_required
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
def nenhum_fornecedor_ideal(request, pk):
    if request.user.grupo == "financeiro":
        return JsonResponse({"success": False, "error": "Financeiro não pode alterar a seleção de fornecedores."}, status=403)
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk)
    if request.user != solicitacao.lider_contrato:
        messages.error(request, "Você não tem permissão para essa ação.")
        return redirect("lista_solicitacoes")

    if request.method == "POST":
        solicitacao.nenhum_fornecedor_ideal = True
        solicitacao.fornecedores_selecionados.clear()
        solicitacao.triagem_realizada = False
        solicitacao.save()

        suprimentos = User.objects.filter(grupo="suprimento").values_list("email", flat=True)

        if suprimentos:
            assunto = "Triagem declarada ineficaz pelo líder de contrato"
            mensagem = (
                f"Olá,\n\n"
                f"O líder de contrato {solicitacao.lider_contrato.username} declarou que nenhum dos fornecedores é ideal."
                "Acesse o sistema HIDROGestão para mais informações.\n"
                "https://hidrogestao.pythonanywhere.com/"
            )
            try:
                send_mail(
                    assunto, mensagem,
                    FROM_EMAIL,
                    list(suprimentos),
                    fail_silently=False,
                )
            except Exception as e:
                messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")
        messages.success(request, "Solicitação atualizada: nenhum fornecedor é ideal.")
    return redirect("lista_solicitacoes")


@login_required
@financeiro_read_only
@object_access(SolicitacaoProspeccao)
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
@locked_action(SolicitacaoProspeccao)
def detalhes_triagem_fornecedores(request, pk):
    solicitacao = get_object_or_404(
        SolicitacaoProspeccao, pk=pk, aprovado=True, triagem_realizada=True
    )
    fornecedores_selecionados = solicitacao.fornecedores_selecionados.all()

    # Mapeia propostas por fornecedor
    propostas_dict = {}
    propostas = PropostaFornecedor.objects.filter(solicitacao=solicitacao)
    for p in propostas:
        propostas_dict[p.fornecedor.id] = p

    if can_user_manage_supplier_choice(request.user, solicitacao) and request.method == "POST":
        if solicitacao.status not in {"Triagem realizada", "Fornecedor selecionado", "Em análise"}:
            messages.error(request, "Retorne à etapa de seleção antes de alterar o fornecedor.")
            return redirect("detalhes_solicitacao", pk=solicitacao.pk)
        escolhido_id = request.POST.get("fornecedor_escolhido")
        justificativa = request.POST.get("justificativa_fornecedor_escolhido", "").strip()

        if escolhido_id:
            if not justificativa:
                messages.warning(request, "Por favor, insira uma justificativa para a escolha do fornecedor.")
                return redirect('detalhes_triagem_fornecedores', pk=pk)

            fornecedor = get_object_or_404(fornecedores_selecionados, pk=escolhido_id)
            proposta_escolhida = PropostaFornecedor.objects.filter(
                solicitacao=solicitacao,
                fornecedor=fornecedor,
            ).first()
            total_previsto = solicitacao.evento_set.aggregate(total=Sum("valor_previsto"))["total"] or Decimal("0.00")
            valor_proposta = (
                proposta_escolhida.valor_proposta
                if proposta_escolhida and proposta_escolhida.valor_proposta is not None
                else Decimal("0.00")
            )

            solicitacao.fornecedor_escolhido = fornecedor
            solicitacao.justificativa_fornecedor_escolhido = justificativa
            solicitacao.nenhum_fornecedor_ideal = False
            solicitacao.status = 'Fornecedor selecionado'
            solicitacao.aprovacao_fornecedor_gerente = "pendente"
            solicitacao.aprovacao_fornecedor_diretor = "pendente"
            solicitacao.aprocacao_fornecedor_gerente_em = None
            solicitacao.aprocacao_fornecedor_diretor_em = None
            solicitacao.aprovacao_gerencia = False
            solicitacao.aprovacao_diretoria = False
            solicitacao.save()

            assunto = f"Aprovação necessária - Fornecedor escolhido para {solicitacao.contrato}"
            mensagem = (
                f"O usuário {request.user.get_full_name() or request.user.username} selecionou o fornecedor {fornecedor.nome}.\n"
                f"Justificativa: {justificativa}\n\n"
                f"É necessário que gerente de contrato e diretoria avaliem essa escolha.\n"
                f"Acesse o sistema HIDROGestão para mais informações:\n"
                f"https://hidrogestao.pythonanywhere.com/"
            )
            try:
                send_request_notification_to_management(assunto, mensagem)
            except Exception as e:
                messages.warning(request, f"Erro ao enviar e-mail para gerente de contrato e diretoria: {e}")

            messages.success(request, f"Fornecedor {fornecedor.nome} selecionado. Aguardando avaliação do gerente de contrato e da diretoria.")
            if total_previsto != valor_proposta:
                total_previsto_formatado = f"{total_previsto:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
                valor_proposta_formatado = f"{valor_proposta:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
                messages.warning(
                    request,
                    "Atenção: a soma dos valores previstos "
                    f"(R$ {total_previsto_formatado}) difere do valor total da proposta "
                    f"(R$ {valor_proposta_formatado})."
                )
        return redirect('lista_solicitacoes')

    context = {
        "solicitacao": solicitacao,
        "fornecedores_selecionados": fornecedores_selecionados,
        "propostas_dict": propostas_dict,
        "can_act_as_gerente_contrato": user_has_gerente_contrato_role(request.user),
        "approval_next": approval_return_url(
            request, reverse("detalhes_triagem_fornecedores", args=[pk])
        ),
    }
    return render(request, "fornecedores/detalhes_triagem_fornecedores.html", context)


@login_required
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
@locked_action(SolicitacaoProspeccao)
def aprovar_fornecedor_gerente(request, pk):
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk)

    # Somente gerente de contrato pode aprovar nesta etapa
    if not user_has_gerente_contrato_role(request.user):
        messages.error(request, "Você não tem permissão para aprovar.")
        return redirect('home')

    # Verifica se o coordenador já escolheu um fornecedor
    if not solicitacao.fornecedor_escolhido:
        messages.warning(request, "Coordenador ainda não escolheu um fornecedor.")
        return redirect('detalhes_triagem_fornecedores', pk=pk)

    if request.method == "POST" and solicitacao.status not in {"Fornecedor selecionado", "Em análise"}:
        messages.error(request, "Esta solicitação não está na etapa de aprovação do fornecedor.")
        return redirect("detalhes_solicitacao", pk=solicitacao.pk)

    if request.method == "POST":
        acao = request.POST.get("acao")
        justificativa = request.POST.get("justificativa", "").strip()

        # Busca todos os usuários do grupo 'suprimento'
        emails_suprimentos = list(
            User.objects.filter(grupo="suprimento")
            .exclude(email__isnull=True)
            .exclude(email__exact="")
            .values_list("email", flat=True)
        )

        # Adiciona o e-mail do coordenador do projeto (se existir)
        if solicitacao.coordenador and solicitacao.coordenador.email:
            emails_suprimentos.append(solicitacao.coordenador.email)
        if solicitacao.lider_contrato and solicitacao.lider_contrato.email:
            emails_suprimentos.append(solicitacao.lider_contrato.email)

        assunto = ""
        mensagem = ""

        # --- Caso APROVADO ---
        if acao == "aprovar":

            solicitacao.aprovacao_fornecedor_gerente = "aprovado"
            solicitacao.aprocacao_fornecedor_gerente_em = timezone.now()
            solicitacao.save()

            messages.success(
                request,
                f"Fornecedor {solicitacao.fornecedor_escolhido.nome} aprovado pelo gerente de contrato."
            )

            if solicitacao.aprovacao_fornecedor_diretor == "aprovado":
                solicitacao.status = "Fornecedor aprovado"
                solicitacao.save()

                assunto = f"Fornecedor {solicitacao.fornecedor_escolhido.nome} aprovado pela gerência de contrato"
                mensagem = (
                    f"Prezados,\n\n"
                    f"O gerente {request.user.username} "
                    f"aprovou o fornecedor {solicitacao.fornecedor_escolhido.nome} "
                    f"na solicitação #{solicitacao.id}.\n\n"
                    f"Contrato: {solicitacao.contrato.cod_projeto}\n"
                    f"Cliente: {solicitacao.contrato.cliente.nome}\n"
                    f"Status atual: {solicitacao.status}\n\n"
                    f"Acesse o sistema para mais detalhes."
                )

                # Envia o e-mail para todos os destinatários (se houver)
                if emails_suprimentos:
                    try:
                        send_mail(
                            assunto,
                            mensagem,
                            FROM_EMAIL,
                            list(set(emails_suprimentos)),  # remove duplicados
                            fail_silently=False,
                        )
                    except Exception as e:
                        messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")

        # --- Caso REPROVADO ---
        elif acao == "reprovar":
            if not justificativa:
                messages.warning(request, "A justificativa e obrigatoria para reprovar o fornecedor.")
                return redirect('detalhes_triagem_fornecedores', pk=pk)
            solicitacao.status = "Aprovada pelo suprimento"
            solicitacao.aprovacao_fornecedor_gerente = "pendente"
            solicitacao.aprovacao_fornecedor_diretor = "pendente"
            solicitacao.aprocacao_fornecedor_gerente_em = timezone.now()
            solicitacao.fornecedor_escolhido = None
            solicitacao.triagem_realizada = False
            solicitacao.fornecedores_selecionados.clear()
            solicitacao.justificativa_gerencia = justificativa
            solicitacao.save()

            messages.warning(request, "Fornecedor reprovado. Nova triagem necessaria pelo suprimento.")

            try:
                _send_stage_return_notification(
                    f"Solicitação #{solicitacao.id} - Triagem reenviada ao suprimento",
                    (
                        f"Olá, equipe de Suprimentos!\n\n"
                        f"O fornecedor selecionado na solicitação #{solicitacao.id} foi reprovado pela Gerência de Contratos.\n\n"
                        f"Justificativa: {justificativa}\n\n"
                        "A proxima etapa e realizar uma nova triagem e selecionar outro fornecedor no sistema.\n"
                        "https://hidrogestao.pythonanywhere.com/"
                    ),
                    emails_suprimentos,
                )
            except Exception as e:
                messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")

        else:
            messages.error(request, "Ação inválida.")
            return redirect('detalhes_triagem_fornecedores', pk=pk)

        return redirect('lista_solicitacoes')

    return redirect('detalhes_triagem_fornecedores', pk=pk)


@login_required
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
@locked_action(SolicitacaoProspeccao)
def aprovar_fornecedor_diretor(request, pk):
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk)
    fallback_url = (
        reverse("lista_solicitacoes")
        if request.method == "POST"
        else reverse("detalhes_triagem_fornecedores", args=[pk])
    )
    return_url = approval_return_url(request, fallback_url)

    # Somente gerente pode aprovar
    if request.user.grupo != "diretoria":
        messages.error(request, "Você não tem permissão para aprovar.")
        return redirect('home')

    # Verifica se o coordenador já escolheu um fornecedor
    if not solicitacao.fornecedor_escolhido:
        messages.warning(request, "Coordenador ainda não escolheu um fornecedor.")
        return redirect('detalhes_triagem_fornecedores', pk=pk)

    if request.method == "POST" and solicitacao.status not in {"Fornecedor selecionado", "Em análise"}:
        messages.error(request, "Esta solicitação não está na etapa de aprovação do fornecedor.")
        return redirect("detalhes_solicitacao", pk=solicitacao.pk)

    if request.method == "POST":
        acao = request.POST.get("acao")
        justificativa = request.POST.get("justificativa", "").strip()

        # Busca todos os usuários do grupo 'suprimento'
        emails_suprimentos = list(
            User.objects.filter(grupo="suprimento")
            .exclude(email__isnull=True)
            .exclude(email__exact="")
            .values_list("email", flat=True)
        )

        # Adiciona o e-mail do coordenador do projeto (se existir)
        if solicitacao.coordenador and solicitacao.coordenador.email:
            emails_suprimentos.append(solicitacao.coordenador.email)
        if solicitacao.lider_contrato and solicitacao.lider_contrato.email:
            emails_suprimentos.append(solicitacao.lider_contrato.email)

        assunto = ""
        mensagem = ""

        # --- Caso APROVADO ---
        if acao == "aprovar":
            solicitacao.aprovacao_fornecedor_diretor = "aprovado"
            solicitacao.aprocacao_fornecedor_diretor_em = timezone.now()
            solicitacao.save()

            messages.success(
                request,
                f"Fornecedor {solicitacao.fornecedor_escolhido.nome} aprovado pela diretoria de contrato."
            )

            if solicitacao.aprovacao_fornecedor_gerente == "aprovado":
                solicitacao.status = "Fornecedor aprovado"
                solicitacao.save()
                assunto = f"Fornecedor {solicitacao.fornecedor_escolhido.nome} aprovado pela diretoria de contrato"
                mensagem = (
                    f"Prezados,\n\n"
                    f"O diretor {request.user.username} "
                    f"aprovou o fornecedor {solicitacao.fornecedor_escolhido.nome} "
                    f"na solicitação #{solicitacao.id}.\n\n"
                    f"Contrato: {solicitacao.contrato.cod_projeto}\n"
                    f"Cliente: {solicitacao.contrato.cliente.nome}\n"
                    f"Status atual: {solicitacao.status}\n\n"
                    f"Acesse o sistema para mais detalhes."
                )

                # Envia o e-mail para todos os destinatários (se houver)
                if emails_suprimentos:
                    try:
                        send_mail(
                            assunto,
                            mensagem,
                            FROM_EMAIL,
                            list(set(emails_suprimentos)),  # remove duplicados
                            fail_silently=False,
                        )
                    except Exception as e:
                        messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")

        # --- Caso REPROVADO ---
        elif acao == "reprovar":
            if not justificativa:
                messages.warning(request, "A justificativa e obrigatoria para reprovar o fornecedor.")
                return redirect('detalhes_triagem_fornecedores', pk=pk)
            solicitacao.status = "Aprovada pelo suprimento"
            solicitacao.aprovacao_fornecedor_gerente = "pendente"
            solicitacao.aprovacao_fornecedor_diretor = "pendente"
            solicitacao.aprocacao_fornecedor_diretor_em = timezone.now()
            solicitacao.fornecedor_escolhido = None
            solicitacao.triagem_realizada = False
            solicitacao.fornecedores_selecionados.clear()
            solicitacao.justificativa_diretoria = justificativa
            solicitacao.save()

            messages.warning(request, "Fornecedor reprovado. Nova triagem necessaria pelo suprimento.")

            try:
                _send_stage_return_notification(
                    f"Solicitação #{solicitacao.id} - Triagem reenviada ao suprimento",
                    (
                        f"Olá, equipe de Suprimentos!\n\n"
                        f"O fornecedor selecionado na solicitação #{solicitacao.id} foi reprovado pela Diretoria.\n\n"
                        f"Justificativa: {justificativa}\n\n"
                        "A proxima etapa e realizar uma nova triagem e selecionar outro fornecedor no sistema.\n"
                        "https://hidrogestao.pythonanywhere.com/"
                    ),
                    emails_suprimentos,
                )
            except Exception as e:
                messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")

        else:
            messages.error(request, "Ação inválida.")
            return redirect('detalhes_triagem_fornecedores', pk=pk)

        return redirect(return_url)

    triage_url = reverse("detalhes_triagem_fornecedores", args=[pk])
    return redirect(f"{triage_url}?{urlencode({'next': return_url})}")


@login_required
@financeiro_read_only
@object_access(SolicitacaoContrato)
@proteger_fluxo_solicitacao(SolicitacaoContrato, key="pk")
@locked_action(SolicitacaoContrato)
def detalhes_solicitacao_contrato(request, pk):
    # Busca a solicitação
    solicitacao = get_object_or_404(SolicitacaoContrato, pk=pk)
    return_url = approval_return_url(request, reverse("detalhes_solicitacao_contrato", args=[pk]))

    if request.user.grupo == "gerente_lider" and solicitacao.lider_contrato_id != request.user.pk and not user_shares_center_with_coordinator(request.user, solicitacao.coordenador):
        messages.error(request, "Você não tem permissão para isso.")
        return redirect("home")

    preparar_controles(solicitacao, request.user)

    status_order = CONTRATACAO_STATUS_ORDER

    if request.method == "POST":
        if solicitacao.status not in {"Solicitação de contratação", "Em análise"}:
            messages.error(request, "Retorne à etapa de aprovação antes de avaliar o fornecedor.")
            return redirect("detalhes_solicitacao_contrato", pk=solicitacao.pk)
        if request.POST.get("acao") not in {"aprovar", "reprovar"} or not solicitacao.fornecedor_escolhido_id:
            return JsonResponse({"success": False, "error": "Ação ou fornecedor inválido."}, status=400)
        acao = request.POST.get("acao")
        justificativa = request.POST.get("justificativa", "").strip()
        papel_avaliacao = request.POST.get("papel_avaliacao")

        if acao == "aprovar" and not solicitacao.guarda_chuva and not solicitacao.evento_set.exists():
            messages.error(request, "Cadastre ao menos um evento antes de avançar esta solicitação.")
            return redirect("detalhes_solicitacao_contrato", pk=solicitacao.pk)

        atua_como_gerente = request.user.grupo == "gerente_contrato" or (
            papel_avaliacao == "gerente" and user_can_cover_gerente_contrato(request.user)
        )
        atua_como_diretoria = request.user.grupo == "diretoria" and not atua_como_gerente

        # GERÊNCIA DE CONTRATO
        if atua_como_gerente:
            if acao == "aprovar":
                solicitacao.aprovacao_fornecedor_gerente = "aprovado"
                solicitacao.aprocacao_fornecedor_gerente_em = timezone.now()
            elif acao == "reprovar":
                if not justificativa:
                    messages.error(request, "A justificativa e obrigatoria para reprovar.")
                    return redirect("detalhes_solicitacao_contrato", pk=solicitacao.pk)
                solicitacao.aprovacao_fornecedor_gerente = "reprovado"
                solicitacao.aprocacao_fornecedor_gerente_em = timezone.now()
                solicitacao.justificativa_gerencia = justificativa

        # DIRETORIA
        elif atua_como_diretoria:
            cobre_gerente = user_can_cover_gerente_contrato(request.user) and solicitacao.aprovacao_fornecedor_gerente == "pendente"
            data_avaliacao = timezone.now()
            if acao == "aprovar":
                solicitacao.aprovacao_fornecedor_diretor = "aprovado"
                solicitacao.aprocacao_fornecedor_diretor_em = data_avaliacao
                if cobre_gerente:
                    solicitacao.aprovacao_fornecedor_gerente = "aprovado"
                    solicitacao.aprocacao_fornecedor_gerente_em = data_avaliacao
            elif acao == "reprovar":
                if not justificativa:
                    messages.error(request, "A justificativa e obrigatoria para reprovar.")
                    return redirect("detalhes_solicitacao_contrato", pk=solicitacao.pk)
                solicitacao.aprovacao_fornecedor_diretor = "reprovado"
                solicitacao.aprocacao_fornecedor_diretor_em = data_avaliacao
                solicitacao.justificativa_diretoria = justificativa
                if cobre_gerente:
                    solicitacao.aprovacao_fornecedor_gerente = "reprovado"
                    solicitacao.aprocacao_fornecedor_gerente_em = data_avaliacao
                    solicitacao.justificativa_gerencia = justificativa
        else:
            messages.error(request, "Você não tem permissão para avaliar esta solicitação.")
            return redirect("home")

        if solicitacao.aprovacao_fornecedor_gerente == "aprovado"  and solicitacao.aprovacao_fornecedor_diretor == "aprovado":
            solicitacao.status = "Fornecedor aprovado"
            solicitacao.save()
            suprimentos = User.objects.filter(grupo="suprimento").values_list("email", flat=True)

            if suprimentos:
                assunto = f"Aprovação de Solicitação de Contratação #{solicitacao.id}"
                mensagem = (
                    f"O HIDROGestão informa que a Solicitação de Contrato #{solicitacao.id} e o Fornecedor {solicitacao.fornecedor_escolhido}\n"
                    f"foram aprovados pelo Gerente de Contrato e pela Diretoria.\n\n"

                    f"Dessa forma, o processo encontra-se liberado para a etapa de Suprimentos, \n"
                    f"cabendo a este setor a elaboração e inserção no sistema da \n"
                    f"Minuta do BM (Boletim de Medição) e da Minuta do Contrato. \n\n"

                    f"Acesse o sistema HIDROGestão para mais informações.\n"
                    f"https://hidrogestao.pythonanywhere.com/"
                )
                try:
                    send_mail(
                        assunto, mensagem,
                        FROM_EMAIL,
                        list(suprimentos),
                        fail_silently=False,
                    )
                except Exception as e:
                    messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")
        elif solicitacao.aprovacao_fornecedor_gerente == "reprovado" or solicitacao.aprovacao_fornecedor_diretor == "reprovado":
            solicitacao.status = "Solicitação de contratação"
            responsavel = solicitacao.lider_contrato or solicitacao.coordenador
            nome_responsavel = (
                responsavel.get_full_name() or responsavel.username
                if responsavel and hasattr(responsavel, "username")
                else "responsável"
            )
            try:
                _send_stage_return_notification(
                    f"Solicitação de contratação #{solicitacao.id} - Ajustes solicitados",
                    (
                        f"Olá, {nome_responsavel}!\n\n"
                        f"A solicitação de contratação #{solicitacao.id} retornou para a etapa anterior após reprovação.\n\n"
                        f"Justificativa: {justificativa or '-'}\n\n"
                        "A próxima ação é revisar a solicitação e providenciar os ajustes necessários no sistema.\n"
                        "https://hidrogestao.pythonanywhere.com/"
                    ),
                    [_safe_user_email(responsavel)],
                )
            except Exception as e:
                messages.warning(request, f"Erro ao enviar e-mail de reprovação: {e}")
        solicitacao.save()
        if request.user.grupo == "diretoria":
            return redirect(return_url)
        return redirect("detalhes_solicitacao_contrato", pk=solicitacao.pk)

    fornecedor_escolhido = solicitacao.fornecedor_escolhido

    proposta_escolhida = None
    indicadores = None

    if fornecedor_escolhido:
        # Busca a proposta do fornecedor escolhido nesta solicitação
        proposta_escolhida = None

        # Busca indicadores do fornecedor escolhido
        indicadores = Indicadores.objects.filter(
            empresa_terceira=fornecedor_escolhido
        )

    eventos = solicitacao.evento_set.all()

    completed_index = status_order.index(solicitacao.status) if solicitacao.status in status_order else 0
    current_index = get_request_timeline_current_index(solicitacao, status_order)
    progress_percent = calculate_timeline_progress_percent(
        current_index,
        len(status_order),
        timeline_complete=completed_index == len(status_order) - 1,
    )

    context = {
        "solicitacao": solicitacao,
        "approval_next": return_url,
        "fornecedor_escolhido": fornecedor_escolhido,
        "proposta_escolhida": proposta_escolhida,
        "indicadores": indicadores,
        "status_order": status_order,
        "current_index": current_index,
        "progress_percent": progress_percent,
        "eventos": eventos,
        "sla_display": build_request_sla_display(
            solicitacao,
            contratacao_audit_map=build_latest_audit_map(SolicitacaoContrato, [solicitacao.pk]),
        ),
        "can_act_as_gerente_contrato": user_has_gerente_contrato_role(request.user),
        "can_edit_contract_request": can_user_edit_contract_request(request.user, solicitacao),
        "can_adjust_rejected_supplier": can_user_adjust_rejected_contract_request(request.user, solicitacao),
        "can_regress_supplier_approval": can_supply_regress_supplier_approval(request.user, solicitacao),
        "regression_options": get_regression_options_for_request(request.user, solicitacao),
    }

    return render(request, "gestao_contratos/detalhes_solicitacao_contratacao.html", context)


@login_required
@financeiro_read_only
@object_access(SolicitacaoProspeccao)
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
def detalhes_solicitacao(request, pk):
    # Busca a solicitação
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk)

    if request.user.grupo == "gerente_lider" and solicitacao.lider_contrato_id != request.user.pk and not user_shares_center_with_coordinator(request.user, solicitacao.coordenador):
        messages.error(request, "Você não tem permissão para isso.")
        return redirect("home")

    preparar_controles(solicitacao, request.user)

    status_order = PROSPECCAO_STATUS_ORDER

    fornecedor_escolhido = solicitacao.fornecedor_escolhido
    fornecedores_selecionados = solicitacao.fornecedores_selecionados.all()

    proposta_escolhida = None
    indicadores = None

    if fornecedor_escolhido:
        # Busca a proposta do fornecedor escolhido nesta solicitação
        proposta_escolhida = PropostaFornecedor.objects.filter(
            solicitacao=solicitacao,
            fornecedor=fornecedor_escolhido
        ).first()

        # Busca indicadores do fornecedor escolhido
        indicadores = Indicadores.objects.filter(
            empresa_terceira=fornecedor_escolhido
        )

    eventos = solicitacao.evento_set.all()

    completed_index = status_order.index(solicitacao.status) if solicitacao.status in status_order else 0
    current_index = get_request_timeline_current_index(solicitacao, status_order)
    progress_percent = calculate_timeline_progress_percent(
        current_index,
        len(status_order),
        timeline_complete=completed_index == len(status_order) - 1,
    )

    # Propostas dos fornecedores selecionados
    propostas_dict = {}
    for f in fornecedores_selecionados:
        proposta = PropostaFornecedor.objects.filter(
            solicitacao=solicitacao,
            fornecedor=f
        ).first()
        propostas_dict[f.id] = proposta


    # Indicadores dos fornecedores selecionados
    fornecedores_indicadores = {
        f.id: Indicadores.objects.filter(empresa_terceira=f)
        for f in fornecedores_selecionados
    }

    context = {
        "solicitacao": solicitacao,
        "approval_next": approval_return_url(request, reverse("detalhes_solicitacao", args=[pk])),
        "fornecedor_escolhido": fornecedor_escolhido,
        "proposta_escolhida": proposta_escolhida,
        "fornecedores_selecionados": fornecedores_selecionados,
        "propostas_dict": propostas_dict,
        "fornecedores_indicadores": fornecedores_indicadores,
        "indicadores": indicadores,
        "status_order": status_order,
        "current_index": current_index,
        "progress_percent": progress_percent,
        "eventos": eventos,
        "sla_display": build_request_sla_display(
            solicitacao,
            prospeccao_audit_map=build_latest_audit_map(SolicitacaoProspeccao, [solicitacao.pk]),
        ),
        "can_act_as_gerente_contrato": user_has_gerente_contrato_role(request.user),
        "can_regress_supplier_approval": can_supply_regress_supplier_approval(request.user, solicitacao),
        "regression_options": get_regression_options_for_request(request.user, solicitacao),
    }

    return render(request, "gestao_contratos/detalhes_solicitacao.html", context)


@login_required
@financeiro_read_only
@proteger_fluxo_solicitacao(SolicitacaoOrdemServico)
def detalhe_os(request, pk):
    if request.user.grupo not in ['suprimento', 'lider_contrato', 'coordenador', 'gerente', 'gerente_lider', 'gerente_contrato', 'diretoria', 'financeiro']:
        messages.error(request, "Você não tem permissão para isso.")
        return redirect('home')

    os = get_object_or_404(SolicitacaoOrdemServico, pk=pk)
    if not pode_consultar(request.user, os):
        messages.error(request, "Você não tem permissão para visualizar esta OS.")
        return redirect("home" if request.user.grupo == "gerente" else "lista_solicitacoes")

    preparar_controles(os, request.user)

    status_order = [
        'Solicitação de OS',
        'Aprovação da Gerência',
        'Aprovação da Diretoria',
        'Minuta da OS',
        'Avaliação da Minuta',
        'OS Cadastrada',
    ]

    completed_status_map = {
        'solicitacao_os': 0,
        'pendente_gerente': 0,
        'pendente_diretoria': 1,
        'pendente_suprimento': 2,
        'pendente_minuta_gerente': 3,
        'aprovada': 5,
    }

    completed_index = completed_status_map.get(os.status, 0)
    current_index = get_next_timeline_index(completed_index, len(status_order))

    total_steps = len(status_order)

    progress_percent = calculate_timeline_progress_percent(
        current_index,
        total_steps,
        timeline_complete=completed_index == total_steps - 1,
    )

    context = {
        'os': os,
        'approval_next': approval_return_url(request, reverse('detalhe_ordem_servico', args=[pk])),
        'status_order': status_order,
        'current_index': current_index,
        'total_steps': len(status_order),
        'progress_percent': progress_percent,
        'can_act_as_gerente_contrato': user_has_gerente_contrato_role(request.user),
        'regression_options': get_os_regression_options_for_request(request.user, os),
        'sla_display': build_request_sla_display(
            os,
            os_audit_map=build_latest_audit_map(SolicitacaoOrdemServico, [os.pk]),
        ),
    }

    return render(request, 'gestao_contratos/detalhe_os.html', context)


@login_required
def lista_ordens_servico(request):
    if request.user.grupo in ['suprimento', 'financeiro', 'diretoria']:
        os = OS.objects.all()
    elif request.user.grupo == 'coordenador':
        os = OS.objects.filter(coordenador=request.user)
    elif request.user.grupo == 'lider_contrato':
        os = OS.objects.filter(lider_contrato=request.user)
    elif request.user.grupo == 'gerente':
        os = OS.objects.filter(coordenador__centros__in=request.user.centros.all())
    elif request.user.grupo == 'gerente_lider':
        os = OS.objects.filter(
            coordenador__centros__in=request.user.centros.all()
        ).distinct()
    elif request.user.grupo == 'gerente_contrato':
        os = OS.objects.filter(lider_contrato__grupo='lider_contrato')
    else:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    data_limite = timezone.now().date() - timedelta(days=60)
    os = os.exclude(status='finalizada', data_pagamento__lte=data_limite)
    os = os.exclude(status='cancelada', prazo_execucao__lte=data_limite)

    search_query = request.GET.get('search', '').strip()

    if search_query:
        os = os.filter(
            Q(cod_projeto__cod_projeto__icontains=search_query) |
            Q(coordenador__username__icontains=search_query) |
            Q(lider_contrato__username__icontains=search_query) |
            Q(cod_projeto__cliente__nome__icontains=search_query) |
            Q(titulo__icontains=search_query) |
            Q(contrato__num_contrato__icontains=search_query)
        ).order_by('-criado_em')

    os = os.order_by('-criado_em').prefetch_related("cod_projeto__cliente", "lider_contrato")
    paginator = Paginator(os, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'page_obj': page_obj,
        'today': timezone.localdate(),
    }

    return render(request, 'gestao_contratos/lista_ordens_servico.html', context)

@login_required
@financeiro_read_only
@object_access(SolicitacaoProspeccao)
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
@locked_action(SolicitacaoProspeccao, sqlite_immediate=True)
def propostas_fornecedores(request, pk):
    if request.user.grupo == "financeiro":
        return redirect("detalhes_solicitacao", pk=pk)
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk)

    queryset = PropostaFornecedor.objects.filter(solicitacao=solicitacao).order_by('pk')
    fornecedores_novos = list(solicitacao.fornecedores_selecionados.exclude(
        pk__in=queryset.values_list('fornecedor_id', flat=True)).order_by('pk'))
    PropostaFormSet = inlineformset_factory(
        SolicitacaoProspeccao, PropostaFornecedor, fk_name='solicitacao',
        form=PropostaFornecedorForm, extra=len(fornecedores_novos), can_delete=False,
        max_num=queryset.count() + len(fornecedores_novos), validate_max=True)
    if request.method == "POST":
        formset = PropostaFormSet(request.POST, request.FILES, instance=solicitacao, queryset=queryset, prefix='form')
        if formset.management_form.is_valid() and formset.initial_form_count() != queryset.count():
            return JsonResponse({'error': 'As propostas mudaram. Recarregue a página antes de salvar.'}, status=409)
    elif request.method in {"GET", "HEAD"}:
        formset = PropostaFormSet(instance=solicitacao, queryset=queryset, prefix='form')
    else:
        return JsonResponse({'error': 'Método inválido.'}, status=405)
    # Instâncias ainda não persistidas: abrir a tela não cria propostas vazias.
    for form, fornecedor in zip(formset.extra_forms, fornecedores_novos):
        form.instance.fornecedor = fornecedor
        form.empty_permitted = False
    if request.method == "POST":
        if formset.management_form.is_valid() and any(
            request.POST.get(f'{form.prefix}-fornecedor_identidade') != str(form.instance.fornecedor_id)
            for form in formset.forms
        ):
            return JsonResponse({'error': 'Os fornecedores das propostas mudaram. Recarregue a página antes de salvar.'}, status=409)
        if formset.is_valid():
            formset.save()
            messages.success(request, "Propostas salvas com sucesso!")
            return redirect("lista_solicitacoes")

    context = {"solicitacao": solicitacao, "formset": formset}

    return render(request, "fornecedores/propostas_fornecedores.html", context)


@login_required
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
def cadastrar_propostas(request, pk):
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk, aprovado=True)

    # Apenas comercial pode cadastrar propostas
    if request.user.grupo != "suprimento":
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    fornecedores = solicitacao.fornecedores_selecionados.all()

    if request.method == "POST":
        for fornecedor in fornecedores:
            valor = request.POST.get(f"valor_{fornecedor.id}")
            prazo = request.POST.get(f"prazo_{fornecedor.id}")
            arquivo = request.FILES.get(f"arquivo_{fornecedor.id}")

            proposta, created = PropostaFornecedor.objects.get_or_create(
                solicitacao=solicitacao,
                fornecedor=fornecedor,
            )

            if valor:
                proposta.valor_proposta = valor
            if prazo:
                proposta.prazo_validade = prazo
            if arquivo:
                proposta.arquivo_proposta = arquivo

            proposta.save()

        messages.success(request, "Propostas salvas com sucesso!")
        return redirect("lista_solicitacoes")

    context = {
        "solicitacao": solicitacao,
        "fornecedores": fornecedores,
    }
    return render(request, "fornecedores/cadastrar_propostas.html", context)


@login_required
#@user_passes_test(is_financeiro)
@financeiro_read_only
def elaboracao_contrato(request):
    administrative = request.user.is_active and request.user.is_superuser
    if not administrative and not is_internal(request.user):
        return HttpResponse('Acesso restrito.', status=403)
    solicitacoes = SolicitacaoProspeccao.objects.operacionais().filter(
        fornecedor_escolhido__isnull=False, aprovacao_fornecedor_gerente="aprovado"
    ).select_related("fornecedor_escolhido").exclude(status="Onboarding")

    lista_solicitacoes = []
    for s in solicitacoes:
        if not administrative and not can_view_object(request.user, s):
            continue
        proposta_escolhida = PropostaFornecedor.objects.filter(
            solicitacao=s,
            fornecedor=s.fornecedor_escolhido
        ).first()

        contrato = DocumentoContratoTerceiro.objects.filter(solicitacao=s).first()
        lista_solicitacoes.append({
            "solicitacao": s,
            "fornecedor": s.fornecedor_escolhido,
            "proposta": proposta_escolhida,
            "contrato": contrato
        })

    context = {"lista_solicitacoes": lista_solicitacoes}
    return render(request, "contratos/elaboracao_contrato.html", context)


@login_required
#@user_passes_test(is_financeiro)
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="solicitacao_id")
@locked_action(SolicitacaoProspeccao, key="solicitacao_id")
def cadastrar_contrato(request, solicitacao_id):
    if request.user.grupo not in ["suprimento"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")
    solicitacao = get_object_or_404(
        SolicitacaoProspeccao,
        id=solicitacao_id,
        fornecedor_escolhido__isnull=False
    )

    contrato_existente = DocumentoContratoTerceiro.objects.filter(solicitacao=solicitacao).first()
    documento_bm = DocumentoBM.objects.filter(solicitacao=solicitacao).first()
    proposta_escolhida = PropostaFornecedor.objects.filter(
        solicitacao=solicitacao,
        fornecedor=solicitacao.fornecedor_escolhido,
    ).first()
    allow_signed_upload = bool(
        contrato_existente
        and documento_bm
        and documento_bm.aprovado
        and solicitacao.aprovacao_gerencia is True
    )
    if request.method == "POST":
        if not request_can_plan_contract(solicitacao):
            messages.error(request, "Conclua a aprovação do fornecedor antes de planejar o contrato.")
            return redirect("lista_solicitacoes")
        relation = {"prospeccao": solicitacao} if isinstance(solicitacao, SolicitacaoProspeccao) else {"solicitacao": solicitacao}
        effective_contract = ContratoTerceiros.objects.filter(**relation).first()
        signature_only = bool(request.FILES.get("arquivo_contrato_assinado")) and not request.FILES.get("arquivo_contrato")
        if effective_contract and (solicitacao.status == "Onboarding" or not signature_only):
            messages.error(request, "O contrato já foi criado. Use o fluxo de aditivo para alterações.")
            return redirect("lista_solicitacoes")
        if request.FILES.get("arquivo_contrato_assinado") and not allow_signed_upload:
            messages.error(request, "Aprove as minutas antes de anexar o contrato assinado.")
            return redirect("lista_solicitacoes")
        form = DocumentoContratoTerceiroForm(request.POST, request.FILES, instance=contrato_existente)

        if form.is_valid():
            should_notify_minuta = bool(request.FILES.get("arquivo_contrato"))
            is_signed_file_upload_only = bool(request.FILES.get("arquivo_contrato_assinado")) and not should_notify_minuta
            contrato = form.save(commit=False)
            if effective_contract:
                original = DocumentoContratoTerceiro.objects.get(pk=contrato.pk)
                for field in ("numero_contrato", "objeto", "prazo_inicio", "prazo_fim", "valor_total", "observacao"):
                    setattr(contrato, field, getattr(original, field))
            contrato.solicitacao = solicitacao
            if not is_signed_file_upload_only:
                if getattr(solicitacao, "guarda_chuva", False) or document_bm_has_draft(documento_bm):
                    solicitacao.status = "Aprovação Final"
                else:
                    solicitacao.status = "Planejamento do Contrato"
                solicitacao.save()
            contrato.prazo_inicio = solicitacao.data_inicio
            contrato.prazo_fim = solicitacao.data_fim

            # mantém arquivo antigo se não foi enviado novo
            if not request.FILES.get("arquivo_contrato") and contrato_existente:
                contrato.arquivo_contrato = contrato_existente.arquivo_contrato
            if not request.FILES.get("arquivo_contrato_assinado") and contrato_existente:
                contrato.arquivo_contrato_assinado = contrato_existente.arquivo_contrato_assinado

            contrato.save()
            if effective_contract:
                effective_contract.num_contrato_arquivo = contrato.arquivo_contrato_assinado
                effective_contract.save(update_fields=["num_contrato_arquivo"])
            contrato_criado = criar_contrato_se_aprovado(solicitacao)
            if (
                is_signed_file_upload_only
                and (contrato_criado or ContratoTerceiros.objects.filter(prospeccao=solicitacao).exists())
            ):
                solicitacao.refresh_from_db()
                if solicitacao.status != "Onboarding":
                    solicitacao.status = "Onboarding"
                    solicitacao.save(update_fields=["status"])

            gerente = _group_emails("gerente_contrato")

            if should_notify_minuta and gerente:
                assunto = "Foi anexado uma nova minuta de contrato"
                mensagem = (
                    f"Olá,\n\n"
                    f"A equipe de Suprimento anexou uma nova minuta de contrato para análise.\n\n"
                    "por favor, acesse o sistema HIDROGestão para avaliar a referente minuta.\n"
                    "https://hidrogestao.pythonanywhere.com/"
                )
                try:
                    send_mail(
                        assunto, mensagem,
                        FROM_EMAIL,
                        list(gerente),
                        fail_silently=False,
                    )
                except Exception as e:
                    messages.warning(request, f"Erro ao enviar e-mail para gerente: {e}")
            messages.success(request, "Contrato salvo com sucesso!")
            return redirect("detalhes_solicitacao", pk=solicitacao.pk)
        else:
            messages.error(request, f"Erro ao salvar contrato: {form.errors}")
    else:
        form = DocumentoContratoTerceiroForm(instance=contrato_existente)

    context = {
        "form": form,
        "solicitacao": solicitacao,
        "fornecedor": solicitacao.fornecedor_escolhido,
        "contrato": contrato_existente,
        "documento_bm": documento_bm,
        "proposta_escolhida": proposta_escolhida,
        "allow_signed_upload": allow_signed_upload,
        "generation_url": reverse_lazy("gerar_minuta_contrato_docm", kwargs={"solicitacao_id": solicitacao.id}),
    }
    return render(request, "fornecedores/cadastrar_contrato.html", context)


@login_required
@proteger_fluxo_solicitacao(SolicitacaoContrato, key="solicitacao_id")
@locked_action(SolicitacaoContrato, key="solicitacao_id")
def cadastrar_minuta_contrato(request, solicitacao_id):
    if request.user.grupo not in ["suprimento"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")
    solicitacao = get_object_or_404(
        SolicitacaoContrato,
        id=solicitacao_id,
        fornecedor_escolhido__isnull=False
    )

    contrato_existente = DocumentoContratoTerceiro.objects.filter(solicitacao_contrato=solicitacao).first()
    documento_bm = DocumentoBM.objects.filter(solicitacao_contrato=solicitacao).first()
    proposta_escolhida = PropostaFornecedor.objects.filter(
        solicitacao_contrato=solicitacao,
        fornecedor=solicitacao.fornecedor_escolhido,
    ).first()
    allow_signed_upload = bool(
        contrato_existente
        and (
            solicitacao.guarda_chuva
            or (documento_bm and documento_bm.aprovado)
        )
        and solicitacao.aprovacao_gerencia is True
    )
    if request.method == "POST":
        if not request_can_plan_contract(solicitacao):
            messages.error(request, "Conclua a aprovação do fornecedor antes de planejar o contrato.")
            return redirect("lista_solicitacoes")
        relation = {"prospeccao": solicitacao} if isinstance(solicitacao, SolicitacaoProspeccao) else {"solicitacao": solicitacao}
        effective_contract = ContratoTerceiros.objects.filter(**relation).first()
        signature_only = bool(request.FILES.get("arquivo_contrato_assinado")) and not request.FILES.get("arquivo_contrato")
        if effective_contract and (solicitacao.status == "Onboarding" or not signature_only):
            messages.error(request, "O contrato já foi criado. Use o fluxo de aditivo para alterações.")
            return redirect("lista_solicitacoes")
        if request.FILES.get("arquivo_contrato_assinado") and not allow_signed_upload:
            messages.error(request, "Aprove as minutas antes de anexar o contrato assinado.")
            return redirect("lista_solicitacoes")
        form = DocumentoContratoTerceiroForm(request.POST, request.FILES, instance=contrato_existente)

        if form.is_valid():
            should_notify_minuta = bool(request.FILES.get("arquivo_contrato"))
            is_signed_file_upload_only = bool(request.FILES.get("arquivo_contrato_assinado")) and not should_notify_minuta
            contrato = form.save(commit=False)
            if effective_contract:
                original = DocumentoContratoTerceiro.objects.get(pk=contrato.pk)
                for field in ("numero_contrato", "objeto", "prazo_inicio", "prazo_fim", "valor_total", "observacao"):
                    setattr(contrato, field, getattr(original, field))
            contrato.solicitacao_contrato = solicitacao
            contrato.prazo_inicio = solicitacao.data_inicio
            contrato.prazo_fim = solicitacao.data_fim
            if solicitacao.valor_provisionado:
                contrato.valor_total = solicitacao.valor_provisionado
            if not is_signed_file_upload_only:
                solicitacao.aprovacao_gerencia = False
                if solicitacao.guarda_chuva or document_bm_has_draft(documento_bm):
                    solicitacao.status = "Aprovação Final"
                else:
                    solicitacao.status = "Planejamento do Contrato"
                solicitacao.save()
            # mantém arquivo antigo se não foi enviado novo
            if not request.FILES.get("arquivo_contrato") and contrato_existente:
                contrato.arquivo_contrato = contrato_existente.arquivo_contrato
            if not request.FILES.get("arquivo_contrato_assinado") and contrato_existente:
                contrato.arquivo_contrato_assinado = contrato_existente.arquivo_contrato_assinado

            contrato.save()
            if effective_contract:
                effective_contract.num_contrato_arquivo = contrato.arquivo_contrato_assinado
                effective_contract.save(update_fields=["num_contrato_arquivo"])
            contrato_criado = criar_contrato_se_aprovado_minuta(solicitacao)
            if (
                is_signed_file_upload_only
                and (contrato_criado or ContratoTerceiros.objects.filter(solicitacao=solicitacao).exists())
            ):
                solicitacao.refresh_from_db()
                if solicitacao.status != "Onboarding":
                    solicitacao.status = "Onboarding"
                    solicitacao.save(update_fields=["status"])

            gerente = _group_emails("gerente_contrato")

            if should_notify_minuta and gerente:
                assunto = "Foi anexado uma nova minuta de contrato"
                mensagem = (
                    f"Olá,\n\n"
                    f"A equipe de Suprimento anexou uma nova minuta de contrato para análise.\n\n"
                    "por favor, acesse o sistema HIDROGestão para avaliar a referente minuta.\n"
                    "https://hidrogestao.pythonanywhere.com/"
                )
                try:
                    send_mail(
                        assunto, mensagem,
                        FROM_EMAIL,
                        list(gerente),
                        fail_silently=False,
                    )
                except Exception as e:
                    messages.warning(request, f"Erro ao enviar e-mail para gerente: {e}")
            messages.success(request, "Contrato salvo com sucesso!")
            return redirect("lista_solicitacoes")
        else:
            messages.error(request, f"Erro ao salvar contrato: {form.errors}")
    else:
        form = DocumentoContratoTerceiroForm(instance=contrato_existente)

    context = {
        "form": form,
        "solicitacao": solicitacao,
        "fornecedor": solicitacao.fornecedor_escolhido,
        "contrato": contrato_existente,
        "documento_bm": documento_bm,
        "proposta_escolhida": proposta_escolhida,
        "allow_signed_upload": allow_signed_upload,
        "generation_url": reverse_lazy("gerar_minuta_contrato_contratacao_docm", kwargs={"solicitacao_id": solicitacao.id}),
    }
    return render(request, "fornecedores/cadastrar_contrato.html", context)


def build_contract_docm_replacements(documento_contrato, fornecedor, contrato_projeto, proposta=None, guarda_chuva=False):
    contrato_codigo = contrato_projeto.cod_projeto if contrato_projeto else "-"
    data_inicio = documento_contrato.prazo_inicio
    data_fim = documento_contrato.prazo_fim
    valor_total = documento_contrato.valor_total or (proposta.valor_proposta if proposta else Decimal("0.00"))
    proposal_document = "-"
    if proposta and proposta.arquivo_proposta:
        proposal_document = os.path.basename(proposta.arquivo_proposta.name)
    contract_type_line = "☐ ESPECÍFICO    ☒ GUARDA-CHUVA" if guarda_chuva else "☒ ESPECÍFICO    ☐ GUARDA-CHUVA"

    return {
        "__nome_empresa_terceira__": fornecedor.nome or "-",
        "__nome_empresa__": fornecedor.nome or "-",
        "__cpf_cnpj__": fornecedor.cpf_cnpj or "-",
        "__endereco__": fornecedor.endereco or "-",
        "__complemento__": (fornecedor.complemento or "-").upper(),
        "__numero__": fornecedor.numero or "-",
        "__bairro__": fornecedor.bairro or "-",
        "__municipio__": fornecedor.municipio or "-",
        "__estado__": fornecedor.estado or "-",
        "__cep__": fornecedor.cep or "-",
        "__telefone__": fornecedor.telefone or "-",
        "__email__": fornecedor.email or "-",
        "__ponto_focal__": fornecedor.ponto_focal or "-",
        "__telefone_focal__": fornecedor.telefone_focal or "-",
        "__email_focal__": fornecedor.email_focal or "-",
        "__informacoes_bancarias__": fornecedor.informacoes_bancarias or "-",
        "__descricao__": documento_contrato.objeto or "-",
        "__ valor_proposta__": format_currency_br(valor_total, with_symbol=True),
        "__valor_proposta_extenso__": decimal_to_money_words_pt_br(valor_total),
        "__contrato__": contrato_codigo or "-",
        "__dias_totais__": calculate_contract_days_after_start(data_inicio, data_fim),
        "__data_inicio__": format_date_br(data_inicio),
        "__data_fim__": format_date_br(data_fim),
        "__documento_proposta__": proposal_document,
        "__numero_revisao__": "00",
        "__data_hoje__": format_date_br(timezone.localdate()),
        "__cod_contrato__": documento_contrato.numero_contrato or "-",
        "☒ ESPECÍFICO    ☐ GUARDA-CHUVA": contract_type_line,
    }


def build_addendum_docm_replacements(aditivo):
    contrato = aditivo.contrato
    fornecedor = contrato.empresa_terceira
    contrato_codigo = contrato.cod_projeto.cod_projeto if contrato.cod_projeto else "-"
    ordem_aditivo = contrato.aditivos.filter(pk__lte=aditivo.pk).count() or 1
    ordem_label = f"{ordem_aditivo}º"
    descricao = contrato.objeto or aditivo.motivo or "-"
    contract_type_line = "☐ ESPECÍFICO    ☒ GUARDA-CHUVA" if contrato.guarda_chuva else "☒ ESPECÍFICO    ☐ GUARDA-CHUVA"
    valor_aditivo_documento = aditivo.novo_valor_total or contrato.valor_total or Decimal("0.00")
    data_fim_anterior = aditivo.data_fim_anterior or contrato.data_fim
    data_inicio_aditivo = data_fim_anterior + timedelta(days=1) if data_fim_anterior else None
    data_fim_aditivo = aditivo.nova_data_fim or contrato.data_fim

    return {
        "__ordem_aditivo__": ordem_label,
        "__ordem_adtivo__": ordem_label,
        "__cpf_cnpj__": fornecedor.cpf_cnpj or "-",
        "__numero_contrato__": contrato.num_contrato or "-",
        "__data_fim__": format_date_br(data_fim_anterior),
        "__data_fim_aditivo__": format_date_br(data_fim_aditivo),
        "__descricao__": descricao,
        "__novo_valor _total__": format_currency_br(valor_aditivo_documento, with_symbol=True),
        "__novo_valor _total_extenso__": decimal_to_money_words_pt_br(valor_aditivo_documento),
        "__contrato__": contrato_codigo or "-",
        "__informacoes_bancarias__": fornecedor.informacoes_bancarias or "-",
        "__endereco__": fornecedor.endereco or "-",
        "__numero__": fornecedor.numero or "-",
        "__complemento__": (fornecedor.complemento or "-").upper(),
        "__bairro__": fornecedor.bairro or "-",
        "__municipio__": fornecedor.municipio or "-",
        "__estado__": fornecedor.estado or "-",
        "__cep__": fornecedor.cep or "-",
        "__telefone__": fornecedor.telefone or "-",
        "__email__": fornecedor.email or "-",
        "__ponto_focal__": fornecedor.ponto_focal or "-",
        "__telefone_focal__": fornecedor.telefone_focal or "-",
        "__email_focal__": fornecedor.email_focal or "-",
        "__dias_totais_novo__": calculate_contract_days_after_start(data_inicio_aditivo, data_fim_aditivo),
        "__data_inicio__": format_date_br(contrato.data_inicio),
        "__data_inicio_aditivo__": format_date_br(data_inicio_aditivo),
        "__nova_data_fim__": format_date_br(data_fim_aditivo),
        "__data_hoje_completo__": format_date_long_br(timezone.localdate()),
        "__nome_empresa__": fornecedor.nome or "-",
        "__numero_revisao__": "00",
        "__data_hoje__": format_date_br(timezone.localdate()),
        "☒ ESPECÍFICO    ☐ GUARDA-CHUVA": contract_type_line,
    }


def find_nearest_audit_user(model_class, object_id, target_datetime, allowed_groups=None):
    if not object_id or not target_datetime:
        return None

    content_type = ContentType.objects.get_for_model(model_class)
    audits = (
        RegistroAuditoria.objects.filter(
            content_type=content_type,
            object_id=object_id,
            usuario__isnull=False,
        )
        .select_related("usuario")
        .order_by("data_hora")
    )

    nearest_user = None
    nearest_delta = None
    for audit in audits:
        if allowed_groups and getattr(audit.usuario, "grupo", None) not in allowed_groups:
            continue
        delta = abs((audit.data_hora - target_datetime).total_seconds())
        if nearest_delta is None or delta < nearest_delta:
            nearest_delta = delta
            nearest_user = audit.usuario
    return nearest_user


def build_os_docm_replacements(solicitacao_os):
    contrato = solicitacao_os.contrato
    projeto = solicitacao_os.cod_projeto
    fornecedor = contrato.empresa_terceira if contrato else None
    coordenador = contrato.referencia_coordenador if contrato else solicitacao_os.coordenador
    lider_contrato = solicitacao_os.lider_contrato
    centro_tecnico = "-"
    if coordenador:
        primeiro_centro = coordenador.centros.order_by("codigo").first()
        if primeiro_centro:
            centro_tecnico = primeiro_centro.codigo
    diretor_aprovador = find_nearest_audit_user(
        SolicitacaoOrdemServico,
        solicitacao_os.pk,
        solicitacao_os.aprovado_diretor_em,
        allowed_groups={"diretoria"},
    )
    prazo_execucao = format_date_br(solicitacao_os.prazo_execucao)
    if solicitacao_os.prazo_execucao:
        dias_execucao = max((solicitacao_os.prazo_execucao - timezone.localdate()).days, 0)
        if dias_execucao > 0:
            prazo_execucao = f"{prazo_execucao} ({number_to_words_pt_br(dias_execucao)} dias)"
    valor_os = solicitacao_os.valor_previsto or Decimal("0.00")

    return {
        "__empresa_terceira__": fornecedor.nome if fornecedor else "-",
        "__num_contrato__": contrato.num_contrato if contrato and contrato.num_contrato else "-",
        "__num_os__": str(solicitacao_os.id),
        "__coordenador__": (coordenador.get_full_name() or coordenador.username) if coordenador else "-",
        "__lider_contrato__": (lider_contrato.get_full_name() or lider_contrato.username) if lider_contrato else "-",
        "__objeto_contrato__": contrato.objeto if contrato and contrato.objeto else "-",
        "__descricao_os__": solicitacao_os.descricao or "-",
        "__prazo_execucao__": prazo_execucao,
        "__valor_os__": f"{format_currency_br(valor_os, with_symbol=True)} ({decimal_to_money_words_pt_br(valor_os)})",
        "__centro_tecnico__": centro_tecnico,
        "__cod_projeto__": projeto.cod_projeto if projeto else "-",
        "__autorizado_diretoria__": (
            diretor_aprovador.get_full_name() or diretor_aprovador.username
        ) if diretor_aprovador and solicitacao_os.aprovacao_diretor == "aprovado" else "-",
        "__data_autorizacao__": format_datetime_br(solicitacao_os.aprovado_diretor_em)
        if solicitacao_os.aprovacao_diretor == "aprovado" else "-",
        "__data_hoje__": format_date_br(timezone.localdate()),
    }


@login_required
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="solicitacao_id")
def gerar_minuta_contrato_docm(request, solicitacao_id):
    if request.user.grupo != "suprimento":
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    solicitacao = get_object_or_404(
        SolicitacaoProspeccao,
        id=solicitacao_id,
        fornecedor_escolhido__isnull=False,
    )
    contrato_existente = DocumentoContratoTerceiro.objects.filter(solicitacao=solicitacao).first()
    proposta_escolhida = PropostaFornecedor.objects.filter(
        solicitacao=solicitacao,
        fornecedor=solicitacao.fornecedor_escolhido,
    ).first()

    if request.method != "POST":
        return redirect("cadastrar_contrato", solicitacao_id=solicitacao_id)
    if not CONTRACT_TEMPLATE_DOCM_PATH.exists():
        messages.error(request, f"Modelo de contrato não encontrado em {CONTRACT_TEMPLATE_DOCM_PATH}.")
        return redirect("cadastrar_contrato", solicitacao_id=solicitacao_id)

    form = DocumentoContratoTerceiroForm(request.POST, instance=contrato_existente)
    documento_contrato = build_contract_document_preview(request.POST, contrato_existente)
    documento_contrato.solicitacao = solicitacao
    documento_contrato.prazo_inicio = solicitacao.data_inicio
    documento_contrato.prazo_fim = solicitacao.data_fim
    proposta = get_selected_supplier_proposal(
        solicitacao=solicitacao,
        fornecedor=solicitacao.fornecedor_escolhido,
    )
    generated_file = replace_placeholders_in_docm(
        CONTRACT_TEMPLATE_DOCM_PATH,
        build_contract_docm_replacements(
            documento_contrato,
            solicitacao.fornecedor_escolhido,
            solicitacao.contrato,
            proposta=proposta,
            guarda_chuva=solicitacao.guarda_chuva,
        ),
    )
    response = HttpResponse(generated_file, content_type="application/vnd.ms-word.document.macroEnabled.12")
    response["Content-Disposition"] = f'attachment; filename="Contrato_{documento_contrato.numero_contrato or solicitacao.id}.docm"'
    return response


@login_required
@proteger_fluxo_solicitacao(SolicitacaoContrato, key="solicitacao_id")
def gerar_minuta_contrato_contratacao_docm(request, solicitacao_id):
    if request.user.grupo != "suprimento":
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    solicitacao = get_object_or_404(
        SolicitacaoContrato,
        id=solicitacao_id,
        fornecedor_escolhido__isnull=False,
    )
    contrato_existente = DocumentoContratoTerceiro.objects.filter(solicitacao_contrato=solicitacao).first()
    proposta_escolhida = PropostaFornecedor.objects.filter(
        solicitacao_contrato=solicitacao,
        fornecedor=solicitacao.fornecedor_escolhido,
    ).first()

    if request.method != "POST":
        return redirect("cadastrar_minuta_contrato", solicitacao_id=solicitacao_id)
    if not CONTRACT_TEMPLATE_DOCM_PATH.exists():
        messages.error(request, f"Modelo de contrato não encontrado em {CONTRACT_TEMPLATE_DOCM_PATH}.")
        return redirect("cadastrar_minuta_contrato", solicitacao_id=solicitacao_id)

    form = DocumentoContratoTerceiroForm(request.POST, instance=contrato_existente)
    documento_contrato = build_contract_document_preview(request.POST, contrato_existente)
    documento_contrato.solicitacao_contrato = solicitacao
    documento_contrato.prazo_inicio = solicitacao.data_inicio
    documento_contrato.prazo_fim = solicitacao.data_fim
    if solicitacao.valor_provisionado:
        documento_contrato.valor_total = solicitacao.valor_provisionado
    proposta = get_selected_supplier_proposal(
        solicitacao_contrato=solicitacao,
        fornecedor=solicitacao.fornecedor_escolhido,
    )
    generated_file = replace_placeholders_in_docm(
        CONTRACT_TEMPLATE_DOCM_PATH,
        build_contract_docm_replacements(
            documento_contrato,
            solicitacao.fornecedor_escolhido,
            solicitacao.contrato,
            proposta=proposta,
            guarda_chuva=solicitacao.guarda_chuva,
        ),
    )
    response = HttpResponse(generated_file, content_type="application/vnd.ms-word.document.macroEnabled.12")
    response["Content-Disposition"] = f'attachment; filename="Contrato_{documento_contrato.numero_contrato or solicitacao.id}.docm"'
    return response


@login_required
@proteger_fluxo_solicitacao(AditivoContratoTerceiro)
def gerar_aditivo_contrato_docm(request, pk):
    aditivo = get_object_or_404(AditivoContratoTerceiro, pk=pk)

    if request.user.grupo != "suprimento":
        messages.error(request, "Somente o Suprimento pode gerar o documento do aditivo.")
        return redirect("contrato_fornecedor_detalhe", pk=aditivo.contrato_id)
    if not ADDENDUM_TEMPLATE_DOCM_PATH.exists():
        messages.error(request, f"Modelo de aditivo não encontrado em {ADDENDUM_TEMPLATE_DOCM_PATH}.")
        return redirect("enviar_documento_aditivo_contrato", pk=aditivo.pk)

    generated_file = replace_placeholders_in_docm(
        ADDENDUM_TEMPLATE_DOCM_PATH,
        build_addendum_docm_replacements(aditivo),
    )
    response = HttpResponse(generated_file, content_type="application/vnd.ms-word.document.macroEnabled.12")
    response["Content-Disposition"] = f'attachment; filename="Aditivo_{aditivo.contrato.num_contrato or aditivo.pk}.docm"'
    return response


@login_required
@proteger_fluxo_solicitacao(SolicitacaoOrdemServico)
def gerar_os_docm(request, pk):
    solicitacao_os = get_object_or_404(SolicitacaoOrdemServico, pk=pk)

    if request.user.grupo != "suprimento":
        messages.error(request, "Somente o Suprimento pode gerar a minuta da OS.")
        return redirect("detalhe_ordem_servico", pk=solicitacao_os.pk)
    if not OS_TEMPLATE_DOCM_PATH.exists():
        messages.error(request, f"Modelo de OS não encontrado em {OS_TEMPLATE_DOCM_PATH}.")
        return redirect("upload_contrato_os", pk=solicitacao_os.pk)

    generated_file = replace_placeholders_in_docm(
        OS_TEMPLATE_DOCM_PATH,
        build_os_docm_replacements(solicitacao_os),
    )
    response = HttpResponse(generated_file, content_type="application/vnd.ms-word.document.macroEnabled.12")
    response["Content-Disposition"] = f'attachment; filename="OS_{solicitacao_os.id}.docm"'
    return response


@transaction.atomic
def criar_contrato_se_aprovado(solicitacao):
    solicitacao = type(solicitacao).objects.select_for_update().get(pk=solicitacao.pk)
    if solicitacao.cancelada or solicitacao.arquivada:
        return None
    try:
        bm = solicitacao.minuta_boletins_medicao
    except DocumentoBM.DoesNotExist:
        return None

    bm_aprovado = bm.aprovado
    contrato_aprovado = solicitacao.aprovacao_gerencia is True

    contrato_existente = ContratoTerceiros.objects.filter(prospeccao=solicitacao).first()
    if bm_aprovado and contrato_aprovado and not contrato_existente:
        documento = DocumentoContratoTerceiro.objects.filter(solicitacao=solicitacao).first()
        if not documento:
            return None
        if not documento.arquivo_contrato_assinado:
            update_signed_files_pending_status(solicitacao, bm=bm, documento=documento)
            return None
        proposta = PropostaFornecedor.objects.filter(
            solicitacao=solicitacao,
            fornecedor=solicitacao.fornecedor_escolhido
        ).first()

        contrato = ContratoTerceiros.objects.create(
            cod_projeto=solicitacao.contrato,
            prospeccao=solicitacao,
            lider_contrato=None if solicitacao.guarda_chuva else solicitacao.lider_contrato,
            num_contrato=documento.numero_contrato if documento else None,
            empresa_terceira=solicitacao.fornecedor_escolhido,
            coordenador=None if solicitacao.guarda_chuva else solicitacao.coordenador,
            data_inicio=documento.prazo_inicio if documento else None,
            data_fim=documento.prazo_fim if documento else None,
            valor_total=documento.valor_total if documento else 0,
            objeto=documento.objeto if documento else "",
            condicao_pagamento=proposta.condicao_pagamento if proposta else None,
            status="ativo",
            num_contrato_arquivo = documento.arquivo_contrato_assinado,
            observacao=documento.observacao if documento else None,
        )
        Evento.objects.filter(
            prospeccao=solicitacao,
            contrato_terceiro__isnull=True
        ).update(contrato_terceiro=contrato)

        solicitacao.status = "Onboarding"
        solicitacao.save()

        notify_contract_process_completed(solicitacao, contrato)

        return contrato

    return None


@transaction.atomic
def criar_contrato_se_aprovado_minuta(solicitacao):
    solicitacao = type(solicitacao).objects.select_for_update().get(pk=solicitacao.pk)
    if solicitacao.cancelada or solicitacao.arquivada:
        return None
    bm = None
    if not solicitacao.guarda_chuva:
        try:
            bm = solicitacao.minuta_boletins_medicao_contrato
        except DocumentoBM.DoesNotExist:
            return None

    bm_aprovado = True if solicitacao.guarda_chuva else bm.aprovado
    contrato_aprovado = solicitacao.aprovacao_gerencia is True

    contrato_existente = ContratoTerceiros.objects.filter(solicitacao=solicitacao).first()
    if bm_aprovado and contrato_aprovado and not contrato_existente:
        documento = DocumentoContratoTerceiro.objects.filter(solicitacao_contrato=solicitacao).first()
        if not documento:
            return None
        if not documento.arquivo_contrato_assinado:
            update_signed_files_pending_status(solicitacao, bm=bm, documento=documento)
            return None
        proposta = PropostaFornecedor.objects.filter(
            solicitacao_contrato=solicitacao,
            fornecedor=solicitacao.fornecedor_escolhido
        ).first()


        contrato = ContratoTerceiros.objects.create(
            cod_projeto=solicitacao.contrato if solicitacao.contrato else None,
            solicitacao=solicitacao,
            lider_contrato=None if solicitacao.guarda_chuva else solicitacao.lider_contrato,
            guarda_chuva=solicitacao.guarda_chuva,
            num_contrato=documento.numero_contrato if documento else None,
            empresa_terceira=solicitacao.fornecedor_escolhido,
            coordenador=None if solicitacao.guarda_chuva else solicitacao.coordenador,
            data_inicio=documento.prazo_inicio if documento else None,
            data_fim=documento.prazo_fim if documento else None,
            valor_total=documento.valor_total if documento else 0,
            objeto=documento.objeto if documento else "",
            condicao_pagamento=proposta.condicao_pagamento if proposta else None,
            status="ativo",
            num_contrato_arquivo = documento.arquivo_contrato_assinado,
            observacao=documento.observacao if documento else None,
        )
        Evento.objects.filter(
            solicitacao_contrato=solicitacao,
            contrato_terceiro__isnull=True
        ).update(contrato_terceiro=contrato)

        solicitacao.status = "Onboarding"
        solicitacao.save()

        notify_contract_process_completed(solicitacao, contrato)

        return contrato

    return None




@login_required
@financeiro_read_only
@object_access(SolicitacaoProspeccao)
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
@locked_action(SolicitacaoProspeccao)
def detalhes_contrato(request, pk):
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk)

    contrato_doc = getattr(solicitacao, "contrato_relacionado", None)
    fornecedor_escolhido = solicitacao.fornecedor_escolhido
    proposta_escolhida = None
    if fornecedor_escolhido:
        proposta_escolhida = PropostaFornecedor.objects.filter(
            solicitacao=solicitacao, fornecedor=fornecedor_escolhido
        ).first()
    documento_bm = getattr(solicitacao, "minuta_boletins_medicao", None)
    fornecedores_selecionados = solicitacao.fornecedores_selecionados.all()
    revisoes = solicitacao.revisoes.all()
    origem = solicitacao.solicitacao_origem

    if request.method == "POST" and solicitacao.status == "Onboarding":
        messages.error(request, "Esta solicitação já foi concluída.")
        return redirect("lista_solicitacoes")

    if request.method == "POST" and (not request_can_plan_contract(solicitacao) or not document_contract_has_draft(contrato_doc)):
        messages.error(request, "A aprovação exige fornecedor aprovado e minuta de contrato anexada.")
        return redirect("lista_solicitacoes")

    if request.method == "POST" and user_has_gerente_contrato_role(request.user) and contrato_doc:
        acao = request.POST.get("acao")
        justificativa = request.POST.get("justificativa", "").strip()

        if acao == "aprovar":
            solicitacao.aprovacao_gerencia = True
            solicitacao.reprovacao_gerencia = False
            solicitacao.justificativa_gerencia = ""
            messages.success(request, "Documento do contrato aprovado pela gerência.")
        elif acao == "reprovar":
            if not justificativa:
                messages.warning(request, "Por favor, insira uma justificativa para a reprovação.")
                return redirect('detalhes_contrato', pk=pk)
            solicitacao.aprovacao_gerencia = False
            solicitacao.reprovacao_gerencia = True
            solicitacao.justificativa_gerencia = justificativa
            solicitacao.status = "Planejamento do Contrato"
            messages.warning(request, "Documento do contrato reprovado pela gerência.")
            lista_emails = _group_emails("suprimento")
            if lista_emails:
                try:
                    send_mail(
                        f"Solicitação #{solicitacao.id} - Minuta de Contrato Reprovada",
                        (
                            f"Olá, equipe de Suprimentos!\n\n"
                            f"A Gerência de Contratos reprovou a minuta do contrato da solicitação #{solicitacao.id}.\n\n"
                            f"Fornecedor: {solicitacao.fornecedor_escolhido}\n"
                            f"Justificativa da reprovação: {justificativa}\n\n"
                            "A próxima etapa é revisar a minuta e reenviá-la no sistema.\n"
                            "https://hidrogestao.pythonanywhere.com/"
                        ),
                        FROM_EMAIL,
                        lista_emails,
                        fail_silently=False,
                    )
                except Exception as e:
                    messages.warning(request, f"Erro ao enviar e-mail para suprimento: {e}")
        else:
            messages.error(request, "Ação inválida.")

        solicitacao.save()

        # Tenta criar o contrato caso BM e documento do contrato estejam aprovados
        criar_contrato_se_aprovado(solicitacao)

        return redirect("lista_solicitacoes")

    return render(request, "gestao_contratos/detalhes_contrato.html", {
        "solicitacao": solicitacao,
        "contrato_doc": contrato_doc,
        "documento_bm": documento_bm,
        "fornecedor_escolhido": fornecedor_escolhido,
        "proposta_escolhida": proposta_escolhida,
        "fornecedores_selecionados": fornecedores_selecionados,
        "revisoes": revisoes,
        "origem": origem,
        "signed_files_pending_status": SIGNED_FILES_PENDING_STATUS,
        "can_act_as_gerente_contrato": user_has_gerente_contrato_role(request.user),
    })


@login_required
@financeiro_read_only
@object_access(SolicitacaoContrato)
@proteger_fluxo_solicitacao(SolicitacaoContrato, key="pk")
@locked_action(SolicitacaoContrato)
def detalhes_minuta_contrato(request, pk):
    solicitacao = get_object_or_404(SolicitacaoContrato, pk=pk)

    contrato_doc = getattr(solicitacao, "minuta_contrato", None)
    fornecedor_escolhido = solicitacao.fornecedor_escolhido
    proposta_escolhida = None
    if fornecedor_escolhido:
        proposta_escolhida = PropostaFornecedor.objects.filter(
            solicitacao_contrato=solicitacao,
            fornecedor=fornecedor_escolhido,
        ).first()
    documento_bm = getattr(solicitacao, "minuta_boletins_medicao_contrato", None)

    if request.method == "POST" and solicitacao.status == "Onboarding":
        messages.error(request, "Esta solicitação já foi concluída.")
        return redirect("lista_solicitacoes")

    if request.method == "POST" and (not request_can_plan_contract(solicitacao) or not document_contract_has_draft(contrato_doc)):
        messages.error(request, "A aprovação exige fornecedor aprovado e minuta de contrato anexada.")
        return redirect("lista_solicitacoes")

    if request.method == "POST" and user_has_gerente_contrato_role(request.user) and contrato_doc:
        acao = request.POST.get("acao")
        justificativa = request.POST.get("justificativa", "").strip()

        if acao == "aprovar":
            solicitacao.aprovacao_gerencia = True
            solicitacao.reprovacao_gerencia = False
            solicitacao.justificativa_gerencia = ""
            messages.success(request, "Documento do contrato aprovado pela gerência.")
        elif acao == "reprovar":
            if not justificativa:
                messages.warning(request, "Por favor, insira uma justificativa para a reprovação.")
                return redirect('detalhes_minuta_contrato', pk=pk)
            solicitacao.aprovacao_gerencia = False
            solicitacao.reprovacao_gerencia = True
            solicitacao.justificativa_gerencia = justificativa
            solicitacao.status = "Planejamento do Contrato"
            messages.warning(request, "Documento do contrato reprovado pela gerência.")

            suprimentos = User.objects.filter(grupo="suprimento").exclude(email__isnull=True).exclude(email__exact="")
            lista_emails = [u.email for u in suprimentos]
            if lista_emails:
                assunto = f"Solicitação #{solicitacao.id} - Minuta de Contrato Reprovada"
                mensagem = (
                    f"Olá, equipe de Suprimentos!\n\n"
                    f"A Gerência de Contratos reprovou a minuta do contrato:\n\n"
                    f"Solicitação: {solicitacao.id}\n"
                    f"Fornecedor: {solicitacao.fornecedor_escolhido}\n"
                    f"Justificativa da reprovação: {solicitacao.justificativa_gerencia}\n"
                    "Acesse o sistema HIDROGestão para mais informações.\n"
                    "https://hidrogestao.pythonanywhere.com/"
                )
                try:
                    send_mail(
                        assunto, mensagem,
                        FROM_EMAIL,
                        lista_emails,
                        fail_silently=False
                    )
                except Exception as e:
                    messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")

            diretoria = User.objects.filter(grupo="diretoria").exclude(email__isnull=True).exclude(email__exact="")
            lista_emails = [u.email for u in diretoria]

            if solicitacao.lider_contrato and solicitacao.lider_contrato.email:
                lista_emails.append(solicitacao.lider_contrato.email)
            lista_emails = list(set(lista_emails))

            if lista_emails:
                assunto = f"Solicitação #{solicitacao.id} - Minuta de Contrato Reprovada"
                mensagem = (
                    f"Olá, \n\n"
                    f"A Gerência de Contratos reprovou a minuta do contrato:\n\n"
                    f"Solicitação: {solicitacao.id}\n"
                    f"Fornecedor: {solicitacao.fornecedor_escolhido}\n"
                    f"Justificativa da reprovação: {solicitacao.justificativa_gerencia}\n"
                    "A minuta do contrato será revisada e passará por uma nova avaliação."
                    "Acesse o sistema HIDROGestão para mais informações.\n"
                    "https://hidrogestao.pythonanywhere.com/"
                )
                try:
                    send_mail(
                        assunto, mensagem,
                        FROM_EMAIL,
                        lista_emails,
                        fail_silently=False
                    )
                except Exception as e:
                    messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")

        else:
            messages.error(request, "Ação inválida.")

        solicitacao.save()

        # Tenta criar o contrato caso BM e documento do contrato estejam aprovados
        criar_contrato_se_aprovado_minuta(solicitacao)

        return redirect("lista_solicitacoes")

    return render(request, "gestao_contratos/detalhes_minuta_contrato.html", {
        "solicitacao": solicitacao,
        "contrato_doc": contrato_doc,
        "documento_bm": documento_bm,
        "fornecedor_escolhido": fornecedor_escolhido,
        "proposta_escolhida": proposta_escolhida,
        "signed_files_pending_status": SIGNED_FILES_PENDING_STATUS,
        "can_act_as_gerente_contrato": user_has_gerente_contrato_role(request.user),
    })


def _preliminary_contract_response(request, source):
    error = prospect_services.preliminary_error(source)
    if error:
        messages.error(request, error)
        return render(request, "gestao_contratos/revisao_contratual_bloqueada.html",
            {"solicitacao": source, "reason": error,
             "contratos_efetivos": ContratoTerceiros.objects.filter(prospeccao=source)}, status=409)
    return None


@login_required
@object_access(SolicitacaoProspeccao)
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
def renegociar_valor(request, pk):
    if not prospect_services.can_revise(request.user, get_object_or_404(SolicitacaoProspeccao, pk=pk)):
        return JsonResponse({"success": False, "error": "Financeiro não pode renegociar propostas."}, status=403)
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk)
    blocked = _preliminary_contract_response(request, solicitacao)
    if blocked:
        return blocked
    proposta = None
    proposal_error = None
    try:
        proposta = prospect_services.chosen_proposal(solicitacao, request.POST.get("proposta_id"))
    except ValidationError as exc:
        proposal_error = "; ".join(exc.messages)
    form = RenegociacaoValorForm(request.POST if request.method == "POST" else None,
        initial={"valor_proposta": proposta.valor_proposta if proposta else None})
    if request.method == "POST" and form.is_valid() and not proposal_error:
        try:
            prospect_services.renegotiate_value(source_id=solicitacao.pk, user=request.user,
                value=form.cleaned_data["valor_proposta"], proposal_id=proposta.pk)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(request, "Proposta escolhida atualizada. Mudanças materiais exigem nova aprovação do fornecedor e das minutas.")
            return redirect("detalhes_solicitacao", pk=solicitacao.pk)
    return render(request, "gestao_contratos/renegociar_valor.html",
        {"solicitacao": solicitacao, "proposta": proposta, "form": form, "proposal_error": proposal_error})


@login_required
@object_access(SolicitacaoProspeccao)
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
def renegociar_prazo(request, pk):
    if not prospect_services.can_revise(request.user, get_object_or_404(SolicitacaoProspeccao, pk=pk)):
        return JsonResponse({"success": False, "error": "Financeiro não pode alterar prazos contratuais."}, status=403)
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk)
    blocked = _preliminary_contract_response(request, solicitacao)
    if blocked:
        return blocked
    contrato = DocumentoContratoTerceiro.objects.filter(solicitacao=solicitacao).first()
    if not contrato:
        messages.error(request, "Nenhuma minuta encontrada. Regularize o planejamento do contrato.")
        return redirect("detalhes_solicitacao", pk=solicitacao.pk)
    form = RenegociacaoPrazoForm(request.POST if request.method == "POST" else None, instance=contrato)
    if request.method == "POST" and form.is_valid():
        try:
            prospect_services.renegotiate_term(source_id=solicitacao.pk, user=request.user,
                start=form.cleaned_data["prazo_inicio"], end=form.cleaned_data["prazo_fim"])
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(request, "Prazo preliminar atualizado. Reavalie as condições pelo fluxo de aprovação existente.")
            return redirect("detalhes_solicitacao", pk=solicitacao.pk)
    return render(request, "gestao_contratos/renegociar_prazo.html", {"solicitacao": solicitacao, "contrato": contrato, "form": form})


@login_required
@object_access(SolicitacaoProspeccao)
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
def nova_prospeccao(request, pk):
    if not prospect_services.can_revise(request.user, get_object_or_404(SolicitacaoProspeccao, pk=pk)):
        return JsonResponse({"success": False, "error": "Financeiro não pode revisar solicitações de prospecção."}, status=403)
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk)
    blocked = _preliminary_contract_response(request, solicitacao)
    if blocked:
        return blocked
    token_name = f"revisao_prospeccao:{solicitacao.pk}"
    form = RevisaoProspeccaoForm(request.POST if request.method == "POST" else None,
        initial=model_to_dict(solicitacao, fields=prospect_services.REVISION_FIELDS))
    if request.method == "POST" and form.is_valid():
        if not _consume_submission_token(request, token_name):
            messages.info(request, DUPLICATE_SUBMISSION_MESSAGE)
            return redirect("detalhes_solicitacao", pk=solicitacao.pk)
        try:
            revision = prospect_services.create_revision(source_id=solicitacao.pk, user=request.user, values=form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(request, "Revisão registrada. A solicitação original e seu histórico foram preservados.")
            return redirect("detalhes_solicitacao", pk=revision.pk)
    return render(request, "gestao_contratos/nova_prospeccao.html", {"solicitacao": solicitacao, "form": form,
        "submission_token": _get_submission_token(request, token_name)})


@login_required
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
def inserir_minuta_bm(request, pk):
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk)

    if request.user.grupo != 'suprimento':
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    # Cria ou recupera a minuta ligada Ã  solicitação
    documento_bm = DocumentoBM.objects.filter(solicitacao=solicitacao).first() or DocumentoBM(solicitacao=solicitacao)
    contrato_doc = getattr(solicitacao, "contrato_relacionado", None)
    allow_signed_upload = bool(
        contrato_doc
        and documento_bm.aprovado
        and solicitacao.aprovacao_gerencia is True
    )

    if request.method == "POST":
        if not request_can_plan_contract(solicitacao):
            messages.error(request, "Conclua a aprovação do fornecedor antes de planejar o contrato.")
            return redirect("lista_solicitacoes")
        if solicitacao.status == "Onboarding":
            messages.error(request, "A solicitação já foi concluída.")
            return redirect("lista_solicitacoes")
        if request.FILES.get("minuta_boletim_assinado") and not allow_signed_upload:
            messages.error(request, "Aprove as minutas antes de enviar documentos assinados.")
            return redirect("lista_solicitacoes")
        form = DocumentoBMForm(request.POST, request.FILES, instance=documento_bm)
        if form.is_valid():
            new_draft = bool(request.FILES.get("minuta_boletim"))
            documento_salvo = form.save(commit=False)
            if not request.FILES.get("minuta_boletim") and documento_bm.minuta_boletim:
                documento_salvo.minuta_boletim = documento_bm.minuta_boletim
            if not request.FILES.get("minuta_boletim_assinado") and documento_bm.minuta_boletim_assinado:
                documento_salvo.minuta_boletim_assinado = documento_bm.minuta_boletim_assinado
            if new_draft:
                documento_salvo.status_coordenador = "pendente"
                documento_salvo.data_aprovacao_coordenador = None
                documento_salvo.status_gerente = "pendente"
                documento_salvo.data_aprovacao_gerente = None
            documento_salvo.save()
            if document_contract_has_draft(contrato_doc):
                solicitacao.status = "Aprovação Final"
            else:
                solicitacao.status = "Planejamento do Contrato"
            solicitacao.save()
            criar_contrato_se_aprovado(solicitacao)
            if new_draft:
                try:
                    notify_bm_approvers_about_draft(solicitacao)
                except Exception as exc:
                    messages.warning(request, f"Erro ao enviar e-mail aos responsáveis pela minuta: {exc}")
            messages.success(request, "Minuta do Boletim de Medição enviada com sucesso!")
            return redirect('lista_solicitacoes')
    else:
        form = DocumentoBMForm(instance=documento_bm)

    return render(request, 'fornecedores/inserir_minuta_bm.html', {
        'solicitacao': solicitacao,
        'form': form,
        'documento_bm': documento_bm,
        'allow_signed_upload': allow_signed_upload,
    })


@login_required
@proteger_fluxo_solicitacao(SolicitacaoContrato, key="pk")
def inserir_minuta_bm_contrato(request, pk):
    solicitacao = get_object_or_404(SolicitacaoContrato, pk=pk)

    if request.user.grupo != 'suprimento':
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")
    if solicitacao.guarda_chuva:
        messages.warning(request, "Solicitações guarda-chuva não exigem minuta de BM.")
        return redirect("detalhes_solicitacao_contrato", pk=solicitacao.pk)

    # Cria ou recupera a minuta ligada Ã  solicitação
    documento_bm = DocumentoBM.objects.filter(solicitacao_contrato=solicitacao).first() or DocumentoBM(solicitacao_contrato=solicitacao)
    contrato_doc = getattr(solicitacao, "minuta_contrato", None)
    allow_signed_upload = bool(
        contrato_doc
        and documento_bm.aprovado
        and solicitacao.aprovacao_gerencia is True
    )

    if request.method == "POST":
        if not request_can_plan_contract(solicitacao):
            messages.error(request, "Conclua a aprovação do fornecedor antes de planejar o contrato.")
            return redirect("lista_solicitacoes")
        if solicitacao.status == "Onboarding":
            messages.error(request, "A solicitação já foi concluída.")
            return redirect("lista_solicitacoes")
        if request.FILES.get("minuta_boletim_assinado") and not allow_signed_upload:
            messages.error(request, "Aprove as minutas antes de enviar documentos assinados.")
            return redirect("lista_solicitacoes")
        form = DocumentoBMForm(request.POST, request.FILES, instance=documento_bm)
        if form.is_valid():
            new_draft = bool(request.FILES.get("minuta_boletim"))
            documento_salvo = form.save(commit=False)
            if not request.FILES.get("minuta_boletim") and documento_bm.minuta_boletim:
                documento_salvo.minuta_boletim = documento_bm.minuta_boletim
            if not request.FILES.get("minuta_boletim_assinado") and documento_bm.minuta_boletim_assinado:
                documento_salvo.minuta_boletim_assinado = documento_bm.minuta_boletim_assinado
            if new_draft:
                documento_salvo.status_coordenador = "pendente"
                documento_salvo.data_aprovacao_coordenador = None
                documento_salvo.status_gerente = "pendente"
                documento_salvo.data_aprovacao_gerente = None
            documento_salvo.save()
            if document_contract_has_draft(contrato_doc):
                solicitacao.status = "Aprovação Final"
            else:
                solicitacao.status = "Planejamento do Contrato"
            solicitacao.save()
            criar_contrato_se_aprovado_minuta(solicitacao)
            if new_draft:
                try:
                    notify_bm_approvers_about_draft(solicitacao)
                except Exception as exc:
                    messages.warning(request, f"Erro ao enviar e-mail aos responsáveis pela minuta: {exc}")
            messages.success(request, "Minuta do Boletim de Medição enviada com sucesso!")
            return redirect('lista_solicitacoes')
    else:
        form = DocumentoBMForm(instance=documento_bm)

    return render(request, 'fornecedores/inserir_minuta_bm.html', {
        'solicitacao': solicitacao,
        'form': form,
        'documento_bm': documento_bm,
        'allow_signed_upload': allow_signed_upload,
    })


@login_required
@financeiro_read_only
@object_access(DocumentoBM)
@proteger_fluxo_solicitacao(DocumentoBM, key="pk")
@locked_action(DocumentoBM)
def detalhe_bm(request, pk):
    bm = get_object_or_404(DocumentoBM, pk=pk)
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=bm.solicitacao_id)
    can_evaluate = can_user_evaluate_documento_bm(request.user, solicitacao)
    if not can_evaluate and request.user.grupo != "financeiro":
        messages.error(request, "Você não tem permissão para isso.")
        return redirect("home")

    if request.method == "POST":
        return evaluate_documento_bm(request, bm, solicitacao, "detalhe_bm")

    return render(request, "gestao_contratos/detalhe_bm.html", {
        "bm": bm,
        "solicitacao": solicitacao,
        "can_evaluate_bm": can_evaluate,
        "can_resend_signed_files_notice": solicitacao.status == SIGNED_FILES_PENDING_STATUS,
    })


@login_required
@financeiro_read_only
@object_access(DocumentoBM)
@proteger_fluxo_solicitacao(DocumentoBM, key="pk")
@locked_action(DocumentoBM)
def detalhe_bm_contrato(request, pk):
    bm = get_object_or_404(DocumentoBM, pk=pk)
    solicitacao = get_object_or_404(SolicitacaoContrato, pk=bm.solicitacao_contrato_id)
    can_evaluate = can_user_evaluate_documento_bm(request.user, solicitacao)
    if not can_evaluate and request.user.grupo != "financeiro":
        messages.error(request, "Você não tem permissão para isso.")
        return redirect("home")

    if request.method == "POST":
        return evaluate_documento_bm(request, bm, solicitacao, "detalhe_bm_contrato")

    return render(request, "gestao_contratos/detalhe_bm.html", {
        "bm": bm,
        "solicitacao": solicitacao,
        "can_evaluate_bm": can_evaluate,
        "can_resend_signed_files_notice": solicitacao.status == SIGNED_FILES_PENDING_STATUS,
    })


@login_required
@proteger_fluxo_solicitacao(DocumentoBM, key="pk")
@locked_action(DocumentoBM)
def aprovar_bm(request, pk, papel):
    bm = get_object_or_404(DocumentoBM, pk=pk)
    solicitacao = bm.solicitacao or bm.solicitacao_contrato
    is_leader = (
        papel == "coordenador"
        and request.user.grupo in ("lider_contrato", "gerente_lider")
        and solicitacao.lider_contrato_id == request.user.pk
    )
    if not is_leader and not (papel == "gerente" and user_has_gerente_contrato_role(request.user)):
        messages.error(request, "Você não tem permissão para aprovar este documento.")
        return redirect("lista_solicitacoes")
    if request.method != "POST":
        messages.error(request, "A aprovação exige confirmação pelo formulário.")
        return redirect("lista_solicitacoes")
    detail_name = "detalhe_bm" if bm.solicitacao_id else "detalhe_bm_contrato"
    return evaluate_documento_bm(request, bm, solicitacao, detail_name, acao="aprovar")


@login_required
@proteger_fluxo_solicitacao(DocumentoBM, key="pk")
@locked_action(DocumentoBM)
def reprovar_bm(request, pk, papel):
    bm = get_object_or_404(DocumentoBM, pk=pk)
    solicitacao = bm.solicitacao or bm.solicitacao_contrato
    is_leader = (
        papel == "coordenador"
        and request.user.grupo in ("lider_contrato", "gerente_lider")
        and solicitacao.lider_contrato_id == request.user.pk
    )
    if not is_leader and not (papel == "gerente" and user_has_gerente_contrato_role(request.user)):
        messages.error(request, "Você não tem permissão para reprovar este documento.")
        return redirect("lista_solicitacoes")
    if request.method != "POST":
        messages.error(request, "A reprovação exige confirmação pelo formulário.")
        return redirect("lista_solicitacoes")
    detail_name = "detalhe_bm" if bm.solicitacao_id else "detalhe_bm_contrato"
    return evaluate_documento_bm(request, bm, solicitacao, detail_name, acao="reprovar")


@login_required
@object_access(SolicitacaoProspeccao)
@proteger_fluxo_solicitacao(SolicitacaoProspeccao, key="pk")
def cadastrar_evento(request, pk):
    if request.user.grupo not in ["suprimento", "coordenador", "gerente", "gerente_lider", "gerente_contrato", "lider_contrato"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")
    solicitacao = get_object_or_404(SolicitacaoProspeccao, pk=pk)

    if request.method == "POST":
        form = EventoPrevisaoForm(request.POST)
        if form.is_valid():
            evento = form.save(commit=False)
            evento.prospeccao = solicitacao
            evento.empresa_terceira = solicitacao.fornecedor_escolhido  # ajuste se o campo for diferente
            evento.save()
            return redirect("detalhes_solicitacao", pk=pk)
    else:
        form = EventoPrevisaoForm()

    return render(request, "gestao_contratos/cadastrar_evento.html", {
        "form": form,
        "solicitacao": solicitacao,
    })


@login_required
def buscar_proxima_data_pagamento(request):
    data_prevista = request.GET.get("data_prevista")

    try:
        data_prevista = date.fromisoformat(data_prevista)
    except (TypeError, ValueError):
        return JsonResponse({"data": None})

    proxima_data = CalendarioPagamento.objects.filter(
        data_pagamento__gte=data_prevista
    ).order_by("data_pagamento").first()

    if proxima_data:
        return JsonResponse({
            "data": proxima_data.data_pagamento.strftime("%Y-%m-%d")
        })

    return JsonResponse({"data": None})


@login_required
def duplicar_evento(request, pk):
    return duplicate_event_from_request(request, pk, "prospeccao")



@login_required
@object_access(SolicitacaoContrato)
@proteger_fluxo_solicitacao(SolicitacaoContrato, key="pk")
def cadastrar_evento_solicitacao(request, pk):
    if request.user.grupo not in ["suprimento", "coordenador", "gerente", "gerente_lider", "gerente_contrato", "lider_contrato"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")
    solicitacao = get_object_or_404(SolicitacaoContrato, pk=pk)

    if request.method == "POST":
        form = EventoPrevisaoForm(request.POST)
        if form.is_valid():
            evento = form.save(commit=False)
            evento.solicitacao_contrato = solicitacao
            evento.empresa_terceira = solicitacao.fornecedor_escolhido
            evento.save()
            return redirect("detalhes_solicitacao_contrato", pk=pk)
    else:
        form = EventoPrevisaoForm()

    return render(request, "gestao_contratos/cadastrar_evento_contrato.html", {
        "form": form,
        "solicitacao": solicitacao,
    })

@login_required
def duplicar_evento_solicitacao(request, pk):
    return duplicate_event_from_request(request, pk, "solicitacao")


@login_required
@object_access(ContratoTerceiros)
def cadastrar_evento_contrato(request, pk):
    if request.user.grupo not in ["suprimento", "coordenador", "gerente", "gerente_contrato", "lider_contrato"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    contrato = get_object_or_404(ContratoTerceiros, pk=pk)
    #solicitacao = contrato.prospeccao

    if request.method == "POST":
        form = EventoPrevisaoForm(request.POST)
        if form.is_valid():
            evento = form.save(commit=False)
            #evento.prospeccao = solicitacao
            evento.contrato_terceiro = contrato
            evento.empresa_terceira = contrato.empresa_terceira
            evento.save()
            return redirect("contrato_fornecedor_detalhe", pk=contrato.pk)
    else:
        form = EventoPrevisaoForm()

    return render(request, "gestao_contratos/cadastrar_evento_contrato.html", {
        "form": form,
        "solicitacao": contrato, #fiz isso para utilizar o mesmo html
        #"solicitacao": solicitacao,
    })


@login_required
def duplicar_evento_contrato(request, pk):
    return duplicate_event_from_request(request, pk, "contrato")


@proteger_fluxo_solicitacao(Evento, key="pk")
def duplicate_event_from_request(request, pk, origin_name):
    evento = get_object_or_404(Evento, pk=pk)
    if request.user.grupo not in {"suprimento", "coordenador", "gerente", "gerente_lider", "gerente_contrato", "lider_contrato"} or not can_view_object(request.user, evento):
        messages.error(request, "Você não tem permissão para duplicar este evento.")
        return redirect("home")


    if request.method != "POST":
        messages.warning(request, "Use o botao da tela para duplicar o evento.")
        return redirect_to_event_origin(evento)

    if not _consume_recent_action(request, f"duplicar_evento:{origin_name}:{pk}"):
        messages.warning(request, "Este evento ja esta sendo duplicado. Evitei criar uma duplicidade.")
        return redirect_to_event_origin(evento)

    evento.pk = None
    evento.data_entrega = None
    evento.avaliacao = None
    evento.caminho_evidencia = None
    evento.arquivo = None
    evento.com_atraso = False
    evento.realizado = False
    evento.valor_pago = None
    evento.data_pagamento = None

    if evento.data_prevista:
        evento.data_prevista = evento.data_prevista + timedelta(days=30)

    if evento.data_prevista_pagamento:
        evento.data_prevista_pagamento = evento.data_prevista_pagamento + timedelta(days=30)

    preencher_empresa_terceira_do_evento(evento)
    evento.save()

    messages.success(request, "Evento duplicado com sucesso!")

    return redirect_to_event_origin(evento)


def preencher_empresa_terceira_do_evento(evento):
    if evento.empresa_terceira_id:
        return
    if evento.contrato_terceiro_id:
        evento.empresa_terceira = evento.contrato_terceiro.empresa_terceira
    elif evento.prospeccao_id:
        evento.empresa_terceira = evento.prospeccao.fornecedor_escolhido
    elif evento.solicitacao_contrato_id:
        evento.empresa_terceira = evento.solicitacao_contrato.fornecedor_escolhido


def redirect_to_event_origin(evento):
    if evento.prospeccao_id:
        return redirect("detalhes_solicitacao", pk=evento.prospeccao_id)
    if evento.solicitacao_contrato_id:
        return redirect("detalhes_solicitacao_contrato", pk=evento.solicitacao_contrato_id)
    if evento.contrato_terceiro_id:
        return redirect("contrato_fornecedor_detalhe", pk=evento.contrato_terceiro_id)
    return redirect("home")


@login_required
@object_access(Evento)
@proteger_fluxo_solicitacao(Evento, key="pk")
def editar_evento(request, pk):
    if request.user.grupo not in ["suprimento", "coordenador", "gerente", "gerente_lider", "gerente_contrato", "lider_contrato"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    evento = get_object_or_404(Evento, pk=pk)
    if request.method == "POST":
        form = EventoPrevisaoForm(request.POST, request.FILES, instance=evento)
        if form.is_valid():
            form.save()
            return redirect_to_event_origin(evento)
    else:
        form = EventoPrevisaoForm(instance=evento)
    return render(request, "gestao_contratos/editar_evento.html", {"form": form, "evento": evento})


@login_required
@object_access(Evento)
@proteger_fluxo_solicitacao(Evento, key="pk")
def editar_evento_contrato(request, pk):
    if request.user.grupo not in ["suprimento", "coordenador", "gerente", "gerente_lider", "gerente_contrato", "lider_contrato"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    evento = get_object_or_404(Evento, pk=pk)
    if request.method == "POST":
        form = EventoPrevisaoForm(request.POST, request.FILES, instance=evento)
        if form.is_valid():
            form.save()
            return redirect_to_event_origin(evento)
    else:
        form = EventoPrevisaoForm(instance=evento)
    return render(request, "gestao_contratos/editar_evento_contrato.html", {"form": form, "evento": evento})


@login_required
@object_access(Evento)
def excluir_evento(request, pk):
    if request.user.grupo not in ["suprimento", "gerente_lider", "lider_contrato", "gerente_contrato"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    next_url = request.GET.get("next") or request.POST.get("next")
    if next_url and not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = None

    evento = Evento.objects.filter(pk=pk).first()
    if not evento:
        messages.info(request, "Este evento já foi removido.")
        return redirect(next_url or "home")

    if evento.prospeccao_id:
        pk_origem = evento.prospeccao_id
    elif evento.solicitacao_contrato_id:
        pk_origem = evento.solicitacao_contrato_id
    else:
        pk_origem = None

    if request.method == "POST":
        try:
            evento.delete()
        except ProtectedError:
            messages.error(request, "Este registro possui documentos financeiros e não pode ser excluído.")
            return redirect("home")

        if next_url:
            return redirect(next_url)
        if evento.prospeccao_id:
            return redirect("detalhes_solicitacao", pk=pk_origem)
        elif evento.solicitacao_contrato_id:
            return redirect("detalhes_solicitacao_contrato", pk=pk_origem)

        else:
            return redirect("home")

    return render(request, "gestao_contratos/excluir_evento.html", {
        "evento": evento,
        "pk_origem": pk_origem,
        "next_url": next_url,
    })


@login_required
@object_access(Evento)
def excluir_evento_contrato(request, pk):
    if request.user.grupo not in ["suprimento", "lider_contrato", "gerente_contrato", "gerente_lider"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    next_url = request.GET.get("next") or request.POST.get("next")
    if next_url and not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = None

    evento = Evento.objects.filter(pk=pk).first()
    if not evento:
        messages.info(request, "Este evento já foi removido.")
        return redirect(next_url or "home")

    if request.method == "POST":
        contrato_id = evento.contrato_terceiro_id
        try:
            evento.delete()
        except ProtectedError:
            messages.error(request, "Este registro possui documentos financeiros e não pode ser excluído.")
            return redirect("home")
        if next_url:
            return redirect(next_url)
        return redirect("contrato_fornecedor_detalhe", pk=contrato_id)
    return render(
        request,
        "gestao_contratos/excluir_evento_contrato.html",
        {"evento": evento, "next_url": next_url},
    )


@login_required
@proteger_fluxo_solicitacao(Evento, key="pk")
def registrar_entrega(request, pk):
    evento = get_object_or_404(Evento, pk=pk)
    if not evento.contrato_terceiro_id:
        messages.warning(request, "Este evento ainda não está vinculado a um contrato com fornecedor.")
        return redirect_to_event_origin(evento)
    contrato = evento.contrato_terceiro
    can_manage_delivery = can_user_manage_event_delivery(request.user, contrato)
    boletins = evento.boletins_medicao.all()
    notas_fiscais = evento.nota_fiscal.all()

    if request.user.grupo not in ["suprimento", "financeiro"] and not can_manage_delivery:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    boletins_detalhados = []
    has_reprovacao_coordenador = False
    has_reprovacao_gerente = False
    tem_reprovacao_diretor = False

    for bm in boletins:
        operational_pending = bm_is_operationally_pending(bm)
        bm.shared_can_decide=bool(bm_approvals.pending_sides(request.user,bm))
        from .bm_cycle_views import info as cycle_info
        bm.ciclo_contexto=cycle_info(bm,request.user)
        can_approve_pagamento = user_can_approve_bm_payment(request.user, bm)

        if bm_has_operational_approval(bm):
            row_class = "table-success"
        elif bm.status_coordenador == "reprovado" or bm.status_gerente == "reprovado":
            row_class = "table-danger"
        else:
            row_class = "table-warning"

        if bm.status_coordenador == "reprovado":
            has_reprovacao_coordenador = True
        if bm.status_gerente == "reprovado":
            has_reprovacao_gerente = True
        if bm.aprovacao_pagamento == "reprovado":
            tem_reprovacao_diretor = True

        boletins_detalhados.append({
            "bm": bm,
            "row_class": row_class,
            "operational_pending": operational_pending,
            "can_approve_pagamento": can_approve_pagamento,
        })

    if request.method == "POST":
        if request.user.grupo != "suprimento" and not can_manage_delivery:
            messages.error(request, "Você não tem permissão para registrar a entrega deste evento.")
            return redirect("contrato_fornecedor_detalhe", pk=contrato.pk)

        form = EventoEntregaForm(request.POST, request.FILES, instance=evento, user=request.user)

        if form.is_valid():
            form.save()
            messages.success(request, "Entrega Registrada com sucesso")
            return redirect('contrato_fornecedor_detalhe', pk=contrato.pk)
        else:
            messages.error(request, "Erro ao registrar a entrega!")
    else:
        form = EventoEntregaForm(instance=evento, user=request.user)

    return render(request, "eventos/registrar_entrega.html", {
        "form": form,
        "evento": evento,
        "contrato": contrato,
        "can_manage_delivery": can_manage_delivery,
        "can_approve_bm_as_lider": request.user.grupo in ["lider_contrato", "gerente_lider"] and can_manage_delivery,
        "can_approve_bm_as_gerente": request.user.grupo == "gerente_contrato",
        "boletins_detalhados": boletins_detalhados,
        "has_reprovacao_coordenador": has_reprovacao_coordenador,
        "has_reprovacao_gerente": has_reprovacao_gerente,
        "tem_reprovacao_diretor": tem_reprovacao_diretor,
        "notas_fiscais": notas_fiscais,
    })


@login_required
@require_POST
@locked_action(BM, key="bm_id",sqlite_immediate=True)
def avaliar_bm(request, bm_id):
    bm = get_object_or_404(BM, id=bm_id)
    try:
        bm.clean()
    except ValidationError:
        return JsonResponse({"success": False, "error": "O BM possui vínculos ou valores inconsistentes. Solicite revisão ao responsável."}, status=409)
    usuario = request.user
    contrato = bm.contrato_financeiro or bm.contrato
    operational_pending = bm_is_operationally_pending(bm)
    redirect_url = reverse("contrato_fornecedor_detalhe", kwargs={"pk": contrato.pk})
    referencia_bm = (
        f"Evento: {bm.evento.descricao}"
        if bm.evento
        else f"OS: {bm.os.titulo}" if bm.os else "Sem referência"
    )

    if usuario.grupo not in ["lider_contrato", "gerente_lider", "gerente_contrato", "diretoria"]:
        messages.error(request, "⚠ Você não tem permissão para isso.")
        return redirect("home")

    before={field:getattr(bm,field) for field in ('status_coordenador','status_gerente','aprovacao_pagamento','justificativa_reprovacao_gerente','justificativa_reprovacao_diretor','justificativa_aprovacao_diretor')}
    if bm_approvals.shared(bm):before.update(bm_approvals.snapshot(bm))
    notifications=[]
    def defer_notification(func,*args,**kwargs):
        notifications.append(lambda:func(*args,**kwargs))
    def notify(*args,**kwargs):defer_notification(send_mail,*args,**kwargs)
    acao = request.POST.get("acao")
    justificativa = request.POST.get("justificativa", "").strip()

    if len(justificativa)>4000:
        return JsonResponse({"success":False,"error":"A justificativa deve ter no máximo 4.000 caracteres."},status=400)

    if acao not in ["aprovar", "reprovar", "aprovar_pagamento", "reprovar_pagamento"]:
        return JsonResponse({
            "success": False,
            "error": "Ação inválida.",
        }, status=400)

    if acao in {'aprovar_pagamento','reprovar_pagamento'} and bm_cycles.enabled():
        current_cycle=bm_cycles.head(bm_cycles.raw_connection(),bm.pk)
        if current_cycle and current_cycle['tipo']!='inicial' and not bm_cycles.uses_original_director_approval(bm_cycles.raw_connection(), current_cycle):
            return JsonResponse({'success':False,'error':'Este BM foi reapresentado. Registre a decisão da Diretoria no ciclo atual.'},status=409)

    if bm_approvals.shared(bm) and acao in ('aprovar','reprovar'):
        if request.POST.get('versao_bm') and request.POST['versao_bm']!=bm_approvals.version(bm):
            return JsonResponse({'success':False,'error':'O BM foi alterado. Atualize a página e confira a medição antes de decidir.'},status=409)
        sides=bm_approvals.pending_sides(usuario,bm)
        if not sides:
            return JsonResponse({'success':False,'error':'Decisão indisponível: somente o líder de cada contrato pode registrar sua aprovação pendente; uma reprovação exige revisão do BM.'},status=403)
        if not bm_event_has_evaluation(bm):
            return JsonResponse({'success':False,'error':'Avalie o evento antes de aprovar ou reprovar o BM.','redirect_url':redirect_url},status=400)
        if acao=='reprovar' and not justificativa:
            return JsonResponse({'success':False,'error':'A justificativa é obrigatória para reprovar o BM.'},status=400)
        instant=timezone.now()
        for side in sides:
            setattr(bm,f'status_lider_{side}','aprovado' if acao=='aprovar' else 'reprovado')
            setattr(bm,f'aprovador_lider_{side}',usuario)
            setattr(bm,f'data_lider_{side}',instant)
            setattr(bm,f'justificativa_lider_{side}',justificativa or None)
        bm.status_coordenador='reprovado' if bm_approvals.rejected(bm) else 'aprovado' if bm_approvals.complete(bm) else 'pendente'
        bm.data_aprovacao_coordenador=instant if bm.status_coordenador!='pendente' else None
        bm.justificativa_reprovacao_coordenador=justificativa if acao=='reprovar' else None
        # A decisão antiga não é atribuída retroativamente a nenhum dos líderes.
        bm.status_gerente='pendente';bm.data_aprovacao_gerente=None;bm.justificativa_reprovacao_gerente=None
        bm.aprovacao_pagamento='pendente';bm.data_aprovacao_diretor=None
        bm.justificativa_aprovacao_diretor=None;bm.justificativa_reprovacao_diretor=None
        leaders=[c.referencia_lider_contrato for c in bm_approvals.contracts(bm).values()]
        recipients=list(dict.fromkeys(u.email for u in leaders if u and u.email and u.pk!=usuario.pk))
        if recipients:
            notify(f'BM {bm.numero_bm} compartilhado — aprovação das lideranças',
                f'Foi registrada uma decisão de {usuario.get_full_name() or usuario.username}. '
                f'Os contratos {bm.contrato.num_contrato} e {contrato.num_contrato} exigem aprovação de ambos os líderes. '
                f'Situação operacional: {bm.status_coordenador}.',FROM_EMAIL,recipients,fail_silently=False)
    elif usuario.grupo in ["lider_contrato", "gerente_lider"]:
        if not can_user_manage_bm_operational_approval(usuario, bm):
            return JsonResponse({
                "success": False,
                "error": "Você não tem permissão para avaliar este BM."
            }, status=403)

        if acao not in ["aprovar", "reprovar"]:
            return JsonResponse({
                "success": False,
                "error": "Ação inválida para o perfil de liderança."
            }, status=400)

        if not operational_pending:
            return JsonResponse({
                "success": False,
                "error": "Este BM já recebeu uma avaliação operacional."
            }, status=400)

        if bm.evento_id and not bm_event_has_evaluation(bm):
            return JsonResponse({
                "success": False,
                "error": "Avalie o evento antes de aprovar ou reprovar o BM.",
                "redirect_url": redirect_url,
            }, status=400)

        bm.status_coordenador = "aprovado" if acao == "aprovar" else "reprovado"
        bm.data_aprovacao_coordenador = timezone.now()

        if acao == "reprovar":
            if not justificativa:
                return JsonResponse({
                    "success": False,
                    "error": "A justificativa é obrigatória para reprovar o BM."
                }, status=400)
            bm.justificativa_reprovacao_coordenador = justificativa
        else:
            bm.justificativa_reprovacao_coordenador = None

            usuarios_gerencia = User.objects.filter(grupo__in=get_gerente_contrato_action_groups())
            lista_emails_gerencia = [u.email for u in usuarios_gerencia if u.email]
            if lista_emails_gerencia:
                assunto = f"BM aprovado pela liderança - Contrato {contrato.num_contrato}"
                mensagem = (
                        f"Olá,\n\n"
                        f"O BM {bm.numero_bm} do contrato {contrato.num_contrato} "
                        f"foi aprovado por {usuario.get_full_name() or usuario.username}.\n\n"
                        f"Projeto: {contrato.cod_projeto}\n"
                        f"{referencia_bm}\n"
                        f"Valor BM: R$ {bm.valor_pago}\n\n"
                        f"Seu registro adicional não é obrigatório, mas esta aprovação foi comunicada para acompanhamento.\n\n"
                        f"Atenciosamente,\n"
                        f"Sistema HIDROGestão"
                )
                notify(
                    assunto,
                    mensagem,
                    FROM_EMAIL,
                    lista_emails_gerencia,
                    fail_silently=False,
                )

    elif user_has_gerente_contrato_role(usuario) and acao in ["aprovar", "reprovar"]:
        if acao not in ["aprovar", "reprovar"]:
            return JsonResponse({
                "success": False,
                "error": "Ação inválida para a gerência de contrato."
            }, status=400)

        if not operational_pending:
            return JsonResponse({
                "success": False,
                "error": "Este BM já recebeu uma avaliação operacional."
            }, status=400)

        if usuario.grupo == "gerente_contrato" and bm.evento_id and not bm_event_has_evaluation(bm):
            return JsonResponse({
                "success": False,
                "error": "Avalie o evento antes de aprovar ou reprovar o BM.",
                "redirect_url": redirect_url,
            }, status=400)

        bm.status_gerente = "aprovado" if acao == "aprovar" else "reprovado"
        bm.data_aprovacao_gerente = timezone.now()

        if acao == "reprovar":
            if not justificativa:
                return JsonResponse({
                    "success": False,
                    "error": "A justificativa é obrigatória para reprovar o BM."
                }, status=400)
            bm.justificativa_reprovacao_gerente = justificativa
        else:
            bm.justificativa_reprovacao_gerente = None

    elif usuario.grupo == "diretoria":
        if acao not in ["aprovar_pagamento", "reprovar_pagamento"]:
            return JsonResponse({
                "success": False,
                "error": "Ação inválida para a diretoria."
            }, status=400)

        if bm.aprovacao_pagamento != 'pendente':
            from .bm_payment_views import payment_info
            if request.POST.get('token') != payment_info(bm, usuario)['token']:
                return JsonResponse({'success':False,'error':'Atualize a página para alterar a decisão atual do pagamento.'},status=409)

        from .payment_policy import operational_requirement_met, requires_operational_approval
        cobre_gerente = requires_operational_approval() and not bm_approvals.shared(bm) and user_can_cover_gerente_contrato(usuario) and bm_is_operationally_pending(bm)

        if not operational_requirement_met(bm) and not cobre_gerente:
            return JsonResponse({
                "success": False,
                "error": "O BM ainda não recebeu aprovação operacional de líder ou gerente de contrato."
            }, status=400)

        if acao == "aprovar_pagamento":
            data_avaliacao = timezone.now()
            if cobre_gerente:
                bm.status_gerente = "aprovado"
                bm.data_aprovacao_gerente = data_avaliacao
                bm.justificativa_reprovacao_gerente = None
            bm.aprovacao_pagamento = "aprovado"
            bm.data_aprovacao_diretor = data_avaliacao
            bm.justificativa_reprovacao_diretor = None
            bm.justificativa_aprovacao_diretor = justificativa or None

            usuarios_destino = User.objects.filter(grupo__in=["suprimento", "financeiro"])
            lista_emails = list(dict.fromkeys(u.email for u in usuarios_destino if u.email))

            if lista_emails:
                assunto = f"Pagamento Aprovado pela Diretoria – BM {bm.id}"
                mensagem = (
                    f"Olá, equipe!\n\n"
                    f"A diretoria APROVOU o pagamento do BM abaixo:\n\n"
                    f"Projeto: {contrato.cod_projeto}\n"
                    f"Contrato: {contrato.num_contrato} - {contrato.empresa_terceira}\n"
                    f"{referencia_bm}\n"
                    f"Valor BM: R$ {bm.valor_pago}\n\n"
                    f"Justificativa da Diretoria: {bm.justificativa_aprovacao_diretor or 'Não informada (opcional)'}\n\n"
                    f"Atenciosamente,\n"
                    f"Sistema HIDROGestão"
                )

                notify(
                    assunto,
                    mensagem,
                    FROM_EMAIL,
                    lista_emails,
                    fail_silently=False,
                )

        elif acao == "reprovar_pagamento":
            if not justificativa:
                return JsonResponse({
                    "success": False,
                    "error": "A justificativa é obrigatória para reprovar o pagamento do BM."
                }, status=400)
            data_avaliacao = timezone.now()
            if cobre_gerente:
                bm.status_gerente = "reprovado"
                bm.data_aprovacao_gerente = data_avaliacao
                bm.justificativa_reprovacao_gerente = justificativa
            bm.aprovacao_pagamento = "reprovado"
            bm.data_aprovacao_diretor = data_avaliacao
            bm.justificativa_reprovacao_diretor = justificativa
            bm.justificativa_aprovacao_diretor = None

    else:
        return JsonResponse({'success':False,'error':'Ação inválida para este perfil.'},status=400)

    after={field:(getattr(bm,field).isoformat() if field.startswith('data_lider_') and getattr(bm,field) else getattr(bm,field)) for field in before}
    bm._audit_bm_decision={'before':dict(bm_id=bm.pk,contrato_id=contrato.pk,evento_id=bm.evento_id,os_id=bm.os_id,**before),
        'after':dict(bm_id=bm.pk,contrato_id=contrato.pk,evento_id=bm.evento_id,os_id=bm.os_id,**after),'reason':justificativa}
    if bm_approvals.shared(bm):
        for state in ('before','after'):
            bm._audit_bm_decision[state].update(contrato_documental_id=bm.contrato_id,contrato_financeiro_id=contrato.pk,
                valor_medido=str(bm.valor_pago),numero_bm=bm.numero_bm,versao_bm=bm_approvals.version(bm))
    bm._audit_operation=f'Avaliação de BM: {acao}; pagamento {before["aprovacao_pagamento"]} → {bm.aprovacao_pagamento}; justificativa: {justificativa or "Não informada"}'
    bm.save()

    if user_has_gerente_contrato_role(usuario) and usuario.grupo != "diretoria":
        try:
            status_coord = bm.status_coordenador
            status_ger = bm.status_gerente

            if status_ger != "pendente":
                usuarios_suprimento = User.objects.filter(grupo="suprimento")
                lista_emails = [u.email for u in usuarios_suprimento if u.email]

                if lista_emails:
                    if status_ger == "aprovado":
                        assunto = f"BM aprovado - Contrato {contrato.num_contrato}"
                        mensagem = (
                            f"Olá, equipe de Suprimentos!\n\n"
                            f"O Boletim de Medição foi APROVADO pelo gerente de contrato.\n\n"
                            f"Projeto: {contrato.cod_projeto}\n"
                            f"Contrato: {contrato.num_contrato} - {contrato.empresa_terceira}\n"
                            f"{referencia_bm}\n"
                            f"Valor BM: R$ {bm.valor_pago}\n\n"
                            f"Atenciosamente,\n"
                            f"Sistema HIDROGestão"
                        )
                    else:
                        assunto = f"BM reprovado - Contrato {contrato.num_contrato}"
                        mensagem = (
                            f"Olá, equipe de Suprimentos!\n\n"
                            f"O Boletim de Medição foi REPROVADO.\n\n"
                            f"Projeto: {contrato.cod_projeto}\n"
                            f"Contrato: {contrato.num_contrato} - {contrato.empresa_terceira}\n"
                            f"{referencia_bm}\n\n"
                            f"Justificativas:\n"
                            f"- Líder: {bm.justificativa_reprovacao_coordenador or 'Aprovou'}\n"
                            f"- Gerente: {bm.justificativa_reprovacao_gerente or 'Aprovou'}\n\n"
                            f"Atenciosamente,\n"
                            f"Sistema HIDROGestão"
                        )

                    notify(
                        assunto,
                        mensagem,
                        FROM_EMAIL,
                        lista_emails,
                        fail_silently=False,
                    )
        except Exception as e:
            print("Erro ao enviar e-mail de avaliação:", e)
    if usuario.grupo == 'diretoria' and acao == 'reprovar_pagamento':
        from .bm_notifications import notify_director_rejection
        notify_director_rejection(bm, usuario, justificativa)

    for callback in notifications:transaction.on_commit(callback,robust=True)

    return JsonResponse({
        "success": True,
        "status_coordenador": bm.status_coordenador,
        "status_gerente": bm.status_gerente,
        "justificativa_reprovacao_coordenador": bm.justificativa_reprovacao_coordenador,
        "justificativa_reprovacao_gerente": bm.justificativa_reprovacao_gerente,
        "aprovacao_pagamento": bm.aprovacao_pagamento,
        "justificativa_reprovacao_diretor": bm.justificativa_reprovacao_diretor,
        "justificativa_aprovacao_diretor":bm.justificativa_aprovacao_diretor,
    })



def forecast_period_start(data_inicial,data_limite):
    if data_inicial:return data_inicial,''
    previous=CalendarioPagamento.objects.filter(data_pagamento__lt=data_limite).order_by('-data_pagamento').values_list('data_pagamento',flat=True).first()
    if previous:return previous+timedelta(days=1),''
    return data_limite.replace(day=1),(
        'O calendário não possui data de pagamento anterior à Data Limite. '
        'Foi usado o primeiro dia do mês da Data Limite; você pode informar a Data Inicial.')


def forecast_bms(user,data_inicial,data_limite,filtro_bm='pagamento',coordenador=None,*,approved_only=False,cycle_filter='',cycle_manager=None):
    """O intervalo automático começa no dia seguinte ao pagamento anterior ao limite."""
    data_inicial,_=forecast_period_start(data_inicial,data_limite)
    qs=BM.objects.all()
    if filtro_bm=='medicao':
        qs=qs.filter(data_final_medicao__date__lte=data_limite)
        if data_inicial:qs=qs.filter(data_inicial_medicao__date__gte=data_inicial)
    else:
        qs=qs.annotate(_forecast_payment_date=bm_cycles.scheduled_date_expression()).filter(
            _forecast_payment_date__range=(data_inicial,data_limite))
    if approved_only:
        from .financial_queries import cycle_stage_query
        qs=qs.filter(bm_operational_approval_query()).exclude(cycle_stage_query(['gerencia','sem_gerente','reprovado','revisao','conferencia']))
    qs=filter_payment_bms_for_user(user,qs)
    if coordenador:qs=qs.filter(bm_financial_coordinator_query(coordenador)).distinct()
    qs=bm_cycles.apply_filter(qs,cycle_filter,cycle_manager)
    ordering=('-data_pagamento','-pk') if filtro_bm=='medicao' else ('-_forecast_payment_date','-pk')
    return qs.select_related('contrato__cod_projeto__lider_contrato','contrato__empresa_terceira','contrato__lider_contrato',
        'evento__contrato_terceiro__cod_projeto__lider_contrato','evento__contrato_terceiro__empresa_terceira',
        'evento__contrato_terceiro__lider_contrato','os__contrato__empresa_terceira','os__contrato__cod_projeto__lider_contrato',
        'os__contrato__lider_contrato','os__cod_projeto__lider_contrato','os__lider_contrato',
        'medicao_recebimento__criado_por','medicao_recebimento__atualizado_por').order_by(*ordering)


def prepare_forecast_bms(user,queryset):
    from .bm_cycle_views import info as cycle_info
    bms=list(queryset)
    # Determina status de aprovação (para exibir na tabela)
    for bm in bms:
        # Define o status geral
        if bm_has_operational_approval(bm):
            bm.status_geral = 'Aprovado'
            bm.falta_aprovar = '-'
        elif bm.status_coordenador == 'reprovado' or bm.status_gerente == 'reprovado':
            bm.status_geral = 'Reprovado'
            bm.falta_aprovar = '-'
        else:
            bm.status_geral = 'Aguardando aprovação'
            faltando = []
            if bm.status_coordenador != 'aprovado':
                faltando.append('Líder / Gerente-Líder')
            if bm.status_gerente != 'aprovado':
                faltando.append('Gerente de Contrato')
            bm.falta_aprovar = ', '.join('Líder do contrato '+d['contract'].num_contrato for d in bm_approvals.rows(bm) if d['status']!='aprovado') if bm_approvals.shared(bm) else ', '.join(faltando)

    bm_approval_audit_map = build_bm_approval_audit_map(bms)

    for bm in bms:
        approval_info = bm_approval_audit_map.get(bm.id, {})
        bm.ciclo_contexto=cycle_info(bm,user)
        bm.aprovacao_coordenador_audit = approval_info.get("coordenador")
        bm.aprovacao_gerente_audit = approval_info.get("gerente")
        bm.can_approve_pagamento = user_can_approve_bm_payment(user, bm)
        projeto_referencia = (
            bm.os.cod_projeto
            if bm.os_id and bm.os and bm.os.cod_projeto
            else bm.contrato_financeiro.cod_projeto if bm.contrato_financeiro else None
        )
        lider_referencia = None
        if projeto_referencia and projeto_referencia.lider_contrato:
            lider_referencia = projeto_referencia.lider_contrato
        if not lider_referencia and bm.os_id and bm.os and bm.os.lider_contrato:
            lider_referencia = bm.os.lider_contrato
        if not lider_referencia:
            lider_referencia = bm.contrato_financeiro.lider_contrato if bm.contrato_financeiro else None
        bm.projeto_referencia = projeto_referencia.cod_projeto if projeto_referencia else ""
        bm.lider_contrato_referencia = (
            lider_referencia.get_full_name() or lider_referencia.username
            if lider_referencia
            else ""
        )

    from .bm_payment_views import prepare_payment_rows
    return prepare_payment_rows(bms,user)


def prefetch_forecast_origins(queryset, *relations):
    """Carrega relações diretas sem exceder a profundidade do SQLite.

    Django 5.2 pode expandir o prefetch de uma FK em uma expressão OR por
    identificador. A consulta principal continua com seus filtros e ordenação.
    Relações concentradas mantêm o prefetch único e as dispersas usam lotes.
    """
    origins = list(queryset)
    batch_size = 500
    fields = {relation.split('__', 1)[0] for relation in relations}
    if len(origins) <= batch_size or all(
        len({getattr(origin, field + '_id') for origin in origins}) <= batch_size
        for field in fields
    ):
        prefetch_related_objects(origins, *relations)
    else:
        for start in range(0, len(origins), batch_size):
            prefetch_related_objects(origins[start:start+batch_size], *relations)


@login_required
def previsao_pagamentos(request):
    if request.user.grupo not in ["suprimento", "gerente", "gerente_lider", "diretoria", "financeiro", "gerente_contrato"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")
    show_forecast_charts = request.user.grupo != 'diretoria'
    form = FiltroPrevisaoForm(request.GET or None, user=request.user)
    from .forms import FiltroBMsPrevisaoForm
    bm_filter_form = FiltroBMsPrevisaoForm()
    pagamentos = []
    total_previsto = 0
    total_pago = 0
    grafico_html = None
    grafico_barra = None
    grafico_barras = None
    grafico_barras_lider_contrato = None
    grafico_barras_projeto = None
    grafico_barras_centros = None
    nf_paid_series = []
    nf_paid_chart = ""
    nf_paid_total = Decimal("0")
    export_query = ""
    bm_export_query = ""
    forecast_period_notice = ""
    forecast_start = None
    bms = []
    total_bm_pago = None
    total_bm_previsto = None

    if form.is_valid():
        data_limite = form.cleaned_data["data_limite"]
        data_inicial = form.cleaned_data.get("data_inicial")
        coordenador = form.cleaned_data.get("coordenador")

        usuario = request.user
        data_inicio_filtro,forecast_period_notice=forecast_period_start(data_inicial,data_limite)
        forecast_start=data_inicio_filtro

        filtros_periodo = Q(
            Q(data_prevista_pagamento__range=[data_inicio_filtro, data_limite]) |
            Q(nota_fiscal__movimentos__data_pagamento__range=[data_inicio_filtro, data_limite])
        )
        eventos = filter_payment_events_for_user(usuario, filtros_periodo)
        os_queryset = filter_payment_os_for_user(usuario, filtros_periodo)

        if usuario.grupo not in ["suprimento", "diretoria", "financeiro", "gerente", "gerente_lider", "gerente_contrato"]:
            return redirect('home')

        # Aplica o filtro do coordenador se foi selecionado
        if coordenador:
            eventos = eventos.filter(contrato_terceiro__coordenador=coordenador)
            os_queryset = os_queryset.filter(coordenador=coordenador)

        eventos = eventos.distinct().order_by('data_prevista_pagamento', 'data_pagamento')
        os_queryset = os_queryset.distinct().order_by('data_prevista_pagamento', 'data_pagamento')
        cash_events=pq.origin_cash(eventos,'evento',data_inicio_filtro,data_limite)
        cash_orders=pq.origin_cash(os_queryset,'os',data_inicio_filtro,data_limite)

        # As consultas principais definem o conjunto e a ordem da previsão.
        # Busque os relacionamentos em lote sem acrescentar joins a essas consultas.
        event_relations = (
            "contrato_terceiro__cod_projeto",
            "contrato_terceiro__coordenador",
            "contrato_terceiro__lider_contrato",
            "empresa_terceira",
        )
        order_relations = (
            "cod_projeto", "coordenador", "lider_contrato", "contrato__empresa_terceira",
        )
        if show_forecast_charts:
            event_relations += (
                "contrato_terceiro__cod_projeto__coordenador",
                "contrato_terceiro__cod_projeto__lider_contrato",
            )
            order_relations += ("cod_projeto__coordenador", "cod_projeto__lider_contrato")

        def data_no_periodo(data):
            return data and data_inicio_filtro <= data <= data_limite

        def mes_referencia(data):
            return date(data.year, data.month, 1) if data else None

        def meses_do_periodo():
            meses = []
            mes_atual = date(data_inicio_filtro.year, data_inicio_filtro.month, 1)
            mes_final = date(data_limite.year, data_limite.month, 1)
            while mes_atual <= mes_final:
                meses.append(mes_atual)
                if mes_atual.month == 12:
                    mes_atual = date(mes_atual.year + 1, 1, 1)
                else:
                    mes_atual = date(mes_atual.year, mes_atual.month + 1, 1)
            return meses

        def nome_usuario(usuario_ref):
            if not usuario_ref:
                return ""
            return usuario_ref.get_full_name() or usuario_ref.username

        def coordenador_evento(evento):
            contrato = evento.contrato_terceiro
            return contrato.referencia_coordenador if contrato else None

        def coordenador_os(ordem_servico):
            projeto = ordem_servico.cod_projeto
            return ordem_servico.coordenador or (projeto.coordenador if projeto else None)

        def centros_lider_tecnico(coordenador_ref):
            if not coordenador_ref or not coordenador_ref._centros_previsao:
                return ["Sem Centro"]
            return [
                f"{centro.nome} ({centro.codigo})" if centro.codigo else centro.nome
                for centro in coordenador_ref._centros_previsao
            ]

        def referencias_evento(evento):
            contrato = evento.contrato_terceiro
            projeto = contrato.cod_projeto if contrato else None
            coordenador_ref = coordenador_evento(evento)
            lider_ref = contrato.referencia_lider_contrato if contrato else None
            return (
                projeto.cod_projeto if projeto else "",
                nome_usuario(coordenador_ref),
                nome_usuario(lider_ref),
            )

        def referencias_os(ordem_servico):
            projeto = ordem_servico.cod_projeto
            coordenador_ref = coordenador_os(ordem_servico)
            lider_ref = (projeto.lider_contrato if projeto and projeto.lider_contrato else None) or ordem_servico.lider_contrato
            return (
                projeto.cod_projeto if projeto else "",
                nome_usuario(coordenador_ref),
                nome_usuario(lider_ref),
            )

        def distribuir_por_centros(totais, data_ref, valor, coordenador_ref, tipo):
            mes = mes_referencia(data_ref)
            centros = centros_lider_tecnico(coordenador_ref)
            valor_por_centro = Decimal(valor or 0) / Decimal(len(centros))
            for centro in centros:
                totais[centro][mes][tipo] += valor_por_centro

        def totais_mensais_por_categoria():
            categorias = (
                ("projeto", "Sem Projeto"),
                ("coordenador", "Sem Líder Técnico"),
                ("lider", "Sem Líder de Contrato"),
            )
            totais = {
                categoria: defaultdict(lambda: defaultdict(lambda: defaultdict(Decimal)))
                for categoria, _ in categorias
            }

            def acumular(referencias, data_prevista, valor_previsto, movimentos):
                mes_previsto = mes_referencia(data_prevista) if data_no_periodo(data_prevista) else None
                for (categoria, rotulo_padrao), referencia in zip(categorias, referencias):
                    chave = referencia or rotulo_padrao
                    if mes_previsto:
                        totais[categoria][chave][mes_previsto]["Previsto"] += valor_previsto or 0
                    for dia, valor in movimentos:
                        if dia:
                            totais[categoria][chave][mes_referencia(dia)]["Pago"] += valor

            for evento in eventos:
                acumular(referencias_evento(evento), evento.data_prevista_pagamento,
                         evento.valor_previsto, cash_events.get(evento.pk, ()))
            for ordem_servico in os_queryset:
                acumular(referencias_os(ordem_servico), ordem_servico.data_prevista_pagamento,
                         ordem_servico.valor, cash_orders.get(ordem_servico.pk, ()))
            return totais

        prefetch_forecast_origins(eventos, *event_relations)
        pagamentos_eventos = [
            {
                "tipo": "Evento",
                "projeto": evento.contrato_terceiro.cod_projeto.cod_projeto if evento.contrato_terceiro and evento.contrato_terceiro.cod_projeto else "",
                "coordenador": evento.contrato_terceiro.coordenador.get_full_name() if evento.contrato_terceiro and evento.contrato_terceiro.coordenador else "",
                "lider_contrato": evento.contrato_terceiro.lider_contrato.get_full_name() if evento.contrato_terceiro and evento.contrato_terceiro.lider_contrato else "",
                "fornecedor": evento.empresa_terceira.nome if evento.empresa_terceira else "",
                "data_prevista": evento.data_prevista_pagamento,
                "valor_previsto": Decimal(evento.valor_previsto or 0) if data_no_periodo(evento.data_prevista_pagamento) else Decimal("0"),
                "data_pagamento": pq.cash_date(cash_events.get(evento.pk,[])),
                "valor_pago": pq.cash_amount(cash_events.get(evento.pk,[])),
            }
            for evento in eventos
        ]

        prefetch_forecast_origins(os_queryset, *order_relations)
        pagamentos_os = [
            {
                "tipo": "OS",
                "projeto": ordem_servico.cod_projeto.cod_projeto if ordem_servico.cod_projeto else "",
                "coordenador": ordem_servico.coordenador.get_full_name() if ordem_servico.coordenador else "",
                "lider_contrato":ordem_servico.lider_contrato.get_full_name() if ordem_servico.lider_contrato else "",
                "fornecedor": ordem_servico.contrato.empresa_terceira.nome if ordem_servico.contrato and ordem_servico.contrato.empresa_terceira else "",
                "data_prevista": ordem_servico.data_prevista_pagamento,
                "valor_previsto": Decimal(ordem_servico.valor or 0) if data_no_periodo(ordem_servico.data_prevista_pagamento) else Decimal("0"),
                "data_pagamento": pq.cash_date(cash_orders.get(ordem_servico.pk,[])),
                "valor_pago": pq.cash_amount(cash_orders.get(ordem_servico.pk,[])),
            }
            for ordem_servico in os_queryset
        ]

        pagamentos = pagamentos_eventos + pagamentos_os
        pagamentos.sort(
            key=lambda item: (
                item["data_prevista"] or date.min,
                item["data_pagamento"] or date.min,
                item["tipo"],
                item["projeto"],
            )
        )

        total_previsto_eventos = sum(item['valor_previsto'] for item in pagamentos_eventos)
        total_previsto_os = os_queryset.filter(data_prevista_pagamento__range=[data_inicio_filtro, data_limite]).aggregate(
            total=Coalesce(Sum("valor"), Decimal("0.00"))
        )["total"]

        total_previsto = total_previsto_eventos + total_previsto_os

        total_pago_eventos = sum(item['valor_pago'] for item in pagamentos_eventos)
        total_pago_os = sum((item['valor_pago'] for item in pagamentos_os),Decimal('0.00'))

        total_pago = total_pago_eventos + total_pago_os


        # ==== GRÁFICO 1: LINHA ACUMULADA (EVENTOS + OS) ====

        if show_forecast_charts:
            meses = meses_do_periodo()
            meses_labels = [mes.strftime("%m/%Y") for mes in meses]
            x_meses_previsto_pago = []
            x_tipos_previsto_pago = []
            for mes_label in meses_labels:
                x_meses_previsto_pago.extend([mes_label, mes_label])
                x_tipos_previsto_pago.extend(["Previsto", "Pago"])

            acumulado_previsto_por_data = defaultdict(Decimal)
            acumulado_pago_por_data = defaultdict(Decimal)

            # EVENTOS
            for e in eventos:
                if data_no_periodo(e.data_prevista_pagamento):
                    acumulado_previsto_por_data[e.data_prevista_pagamento] += e.valor_previsto or 0
                for day,amount in cash_events.get(e.pk,[]):
                    if day:acumulado_pago_por_data[day] += amount

            # OS
            for os in os_queryset:
                if data_no_periodo(os.data_prevista_pagamento):
                    acumulado_previsto_por_data[os.data_prevista_pagamento] += os.valor or 0
                for day,amount in cash_orders.get(os.pk,[]):
                    if day:acumulado_pago_por_data[day] += amount

            datas = sorted(set(acumulado_previsto_por_data.keys()) | set(acumulado_pago_por_data.keys()))

            datas_prevista = []
            acumulado_previsto = []
            datas_pago = []
            acumulado_pago = []

            total_prev = Decimal("0.00")
            total_pg = Decimal("0.00")

            for d in datas:
                total_prev += acumulado_previsto_por_data.get(d, 0)
                total_pg += acumulado_pago_por_data.get(d, 0)

                datas_prevista.append(d)
                acumulado_previsto.append(total_prev)

                datas_pago.append(d)
                acumulado_pago.append(total_pg)

            if datas:
                fig = go.Figure()
                fig.add_trace(go.Scatter(
                    x=datas_prevista,
                    y=acumulado_previsto,
                    mode='lines+markers',
                    name='Previsto',
                    line=dict(color='blue', width=3),
                    marker=dict(size=6),
                    hovertemplate="Data: %{x|%d/%m/%Y}<br>Valor acumulado: R$ %{y:,.2f}<extra></extra>",
                ))
                fig.add_trace(go.Scatter(
                    x=datas_pago,
                    y=acumulado_pago,
                    mode='lines+markers',
                    name='Pago',
                    line=dict(color='green', width=3),
                    marker=dict(size=6),
                    hovertemplate="Data: %{x|%d/%m/%Y}<br>Valor acumulado: R$ %{y:,.2f}<extra></extra>",
                ))
                fig.update_layout(
                    title='Previsão x Pagamentos Acumulados (Eventos + OS)',
                    xaxis=dict(
                        title='Data',
                        tickformat='%d/%m/%Y',
                        hoverformat='%d/%m/%Y',
                    ),
                    yaxis_title='Valor Acumulado (R$)',
                    hovermode='x unified'
                )

                grafico_html = plot(fig, auto_open=False, output_type='div', include_plotlyjs=False, config={'responsive':True,'displaylogo':False})


            # ==== GRÁFICO 2: POR COORDENADOR ====
            pagamentos_por_categoria = totais_mensais_por_categoria()
            pagamentos_por_coordenador = pagamentos_por_categoria["coordenador"]
            fig_barra = go.Figure()
            for coord in sorted(pagamentos_por_coordenador):
                valores = []
                for mes in meses:
                    valores.append(pagamentos_por_coordenador[coord][mes].get("Previsto", Decimal("0.00")))
                    valores.append(pagamentos_por_coordenador[coord][mes].get("Pago", Decimal("0.00")))
                fig_barra.add_trace(go.Bar(
                    name=coord,
                    x=[x_meses_previsto_pago, x_tipos_previsto_pago],
                    y=valores
                ))

            fig_barra.update_layout(
                barmode='stack',
                title="Pagamentos Previstos x Pagos (Eventos + OS por Líder Técnico, por mês)",
                xaxis_title="Mês / Tipo",
                yaxis_title="Valor (R$)",
                template="plotly_white",
                height=550,
                legend_title="Coordenador"
            )

            grafico_barras = plot(fig_barra, output_type='div', include_plotlyjs=False, config={'responsive':True,'displaylogo':False})

            # ==== GRÁFICO 2.1: POR LÍDER DE CONTRATO ====
            pagamentos_por_lider = pagamentos_por_categoria["lider"]
            fig_barra_lider = go.Figure()
            for lider in sorted(pagamentos_por_lider):
                valores = []
                for mes in meses:
                    valores.append(pagamentos_por_lider[lider][mes].get("Previsto", Decimal("0.00")))
                    valores.append(pagamentos_por_lider[lider][mes].get("Pago", Decimal("0.00")))
                fig_barra_lider.add_trace(go.Bar(
                    name=lider,
                    x=[x_meses_previsto_pago, x_tipos_previsto_pago],
                    y=valores
                ))

            fig_barra_lider.update_layout(
                barmode='stack',
                title="Pagamentos Previstos x Pagos (Eventos + OS por Líder de Contrato, por mês)",
                xaxis_title="Mês / Tipo",
                yaxis_title="Valor (R$)",
                template="plotly_white",
                height=550,
                legend_title="Líder de Contrato"
            )

            grafico_barras_lider_contrato = plot(fig_barra_lider, output_type='div', include_plotlyjs=False, config={'responsive':True,'displaylogo':False})

            # ==== GRÁFICO 2.2: POR PROJETO ====
            pagamentos_por_projeto = pagamentos_por_categoria["projeto"]
            fig_barra_proj = go.Figure()
            for proj in sorted(pagamentos_por_projeto):
                valores = []
                for mes in meses:
                    valores.append(pagamentos_por_projeto[proj][mes].get("Previsto", Decimal("0.00")))
                    valores.append(pagamentos_por_projeto[proj][mes].get("Pago", Decimal("0.00")))
                fig_barra_proj.add_trace(go.Bar(
                    name=proj,
                    x=[x_meses_previsto_pago, x_tipos_previsto_pago],
                    y=valores
                ))

            fig_barra_proj.update_layout(
                barmode='stack',
                title="Pagamentos Previstos x Pagos (Eventos + OS por Projeto, por mês)",
                xaxis_title="Mês / Tipo",
                yaxis_title="Valor (R$)",
                template="plotly_white",
                height=550,
                legend_title="Projeto"
            )

            grafico_barras_projeto = plot(fig_barra_proj, output_type='div', include_plotlyjs=False, config={'responsive':True,'displaylogo':False})

            # ==== GRÁFICO 3: PREVISTO x PAGO (EVENTOS + OS) ====

            previsto_por_mes = defaultdict(Decimal)
            pago_por_mes = defaultdict(Decimal)
            for evento in eventos:
                if data_no_periodo(evento.data_prevista_pagamento):
                    previsto_por_mes[mes_referencia(evento.data_prevista_pagamento)] += evento.valor_previsto or 0
                for day,amount in cash_events.get(evento.pk,[]):
                    if day:pago_por_mes[mes_referencia(day)] += amount
            for ordem_servico in os_queryset:
                if data_no_periodo(ordem_servico.data_prevista_pagamento):
                    previsto_por_mes[mes_referencia(ordem_servico.data_prevista_pagamento)] += ordem_servico.valor or 0
                for day,amount in cash_orders.get(ordem_servico.pk,[]):
                    if day:pago_por_mes[mes_referencia(day)] += amount

            y_previstos = [previsto_por_mes.get(mes, Decimal("0.00")) for mes in meses]
            y_pagos = [pago_por_mes.get(mes, Decimal("0.00")) for mes in meses]

            fig_barra_final = go.Figure(data=[
                go.Bar(name="Previsto", x=meses_labels, y=y_previstos, marker_color="orange"),
                go.Bar(name="Pago", x=meses_labels, y=y_pagos, marker_color="green"),
            ])

            fig_barra_final.update_layout(
                barmode="group",
                title="Pagamentos Previsto x Pago (Eventos + OS por mês)",
                xaxis_title="Mês",
                yaxis_title="Valor (R$)",
                template="plotly_white",
                height=500,
            )

            grafico_barra = plot(fig_barra_final, output_type="div", include_plotlyjs=False, config={"responsive":True,"displaylogo":False})

            # ==== GRÁFICO 4: PREVISTO x PAGO POR CENTRO ====
            coordenadores = [coordenador_evento(evento) for evento in eventos]
            coordenadores.extend(coordenador_os(ordem_servico) for ordem_servico in os_queryset)
            prefetch_related_objects(
                [coordenador for coordenador in coordenadores if coordenador is not None],
                Prefetch(
                    "centros", queryset=CentroDeTrabalho.objects.order_by("codigo", "nome"),
                    to_attr="_centros_previsao",
                ),
            )
            pagamentos_por_centro = defaultdict(lambda: defaultdict(lambda: defaultdict(Decimal)))
            for evento in eventos:
                coordenador_ref = coordenador_evento(evento)
                if data_no_periodo(evento.data_prevista_pagamento):
                    distribuir_por_centros(
                        pagamentos_por_centro,
                        evento.data_prevista_pagamento,
                        evento.valor_previsto,
                        coordenador_ref,
                        "Previsto",
                    )
                for day,amount in cash_events.get(evento.pk,[]):
                    if day:distribuir_por_centros(pagamentos_por_centro,day,amount,coordenador_ref,"Pago")

            for ordem_servico in os_queryset:
                coordenador_ref = coordenador_os(ordem_servico)
                if data_no_periodo(ordem_servico.data_prevista_pagamento):
                    distribuir_por_centros(
                        pagamentos_por_centro,
                        ordem_servico.data_prevista_pagamento,
                        ordem_servico.valor,
                        coordenador_ref,
                        "Previsto",
                    )
                for day,amount in cash_orders.get(ordem_servico.pk,[]):
                    if day:distribuir_por_centros(pagamentos_por_centro,day,amount,coordenador_ref,"Pago")

            fig_barra_centros = go.Figure()
            for centro in sorted(pagamentos_por_centro):
                valores = []
                for mes in meses:
                    valores.append(pagamentos_por_centro[centro][mes].get("Previsto", Decimal("0.00")))
                    valores.append(pagamentos_por_centro[centro][mes].get("Pago", Decimal("0.00")))
                fig_barra_centros.add_trace(go.Bar(
                    name=centro,
                    x=[x_meses_previsto_pago, x_tipos_previsto_pago],
                    y=valores,
                ))

            fig_barra_centros.update_layout(
                barmode="stack",
                title="Pagamentos Previstos x Pagos por Centro (centros dos Líderes Técnicos)",
                xaxis_title="Mês / Tipo",
                yaxis_title="Valor (R$)",
                template="plotly_white",
                height=550,
                legend_title="Centro",
            )

            grafico_barras_centros = plot(fig_barra_centros, output_type="div", include_plotlyjs=False, config={"responsive":True,"displaylogo":False})


        # Total por lançamento preservado também na visualização sem gráficos.
        event_ids = filter_payment_events_for_user(usuario, Q())
        order_ids = filter_payment_os_for_user(usuario, Q())
        if coordenador:
            event_ids = event_ids.filter(contrato_terceiro__coordenador=coordenador)
            order_ids = order_ids.filter(coordenador=coordenador)
        nf_scope = NF.objects.filter(
            Q(evento_id__in=event_ids.values('pk'), contrato_id=F('evento__contrato_terceiro_id'))
            | Q(os_id__in=order_ids.values('pk'), contrato_id=F('os__contrato_id')))
        # Global inclui também legado sem origem, para não ocultar pagamento registrado.
        if usuario.grupo in {'financeiro','suprimento','diretoria','gerente_contrato'} and not coordenador:
            nf_scope = NF.objects.all()
        if show_forecast_charts:
            nf_paid_series = fq.monthly_paid_series(nf_scope,data_inicio_filtro,data_limite)
            nf_paid_total = sum((item['total'] for item in nf_paid_series), Decimal('0'))
            nf_paid_chart = nf_monthly_chart(nf_paid_series, include_plotlyjs=False)
        else:
            from .models import PagamentoNF
            nf_paid_total = pq.money(PagamentoNF.objects.filter(
                nf_id__in=nf_scope.values('pk'), data_pagamento__range=[data_inicio_filtro,data_limite]
            ).aggregate(total=Sum(pq.signed_cents(),default=0))['total'])
        export_params = {'data_inicial':data_inicio_filtro.isoformat(), 'data_limite':data_limite.isoformat(),
            'filtro_bm':request.GET.get('filtro_bm','pagamento')}
        if coordenador: export_params['coordenador'] = coordenador.pk
        export_query = urlencode(export_params)

        filtro_bm=request.GET.get('filtro_bm','pagamento')
        bms=prepare_forecast_bms(usuario,forecast_bms(usuario,data_inicio_filtro,data_limite,filtro_bm,coordenador,
            cycle_filter=form.cleaned_data.get('ciclo',''),cycle_manager=form.cleaned_data.get('gerente_ciclo')))
        bm_filter_form=FiltroBMsPrevisaoForm(request.GET,bms=bms)
        bms=bm_filter_form.filter_rows()
        bm_params={'data_inicial':data_inicio_filtro.isoformat(),'data_limite':data_limite.isoformat(),'filtro_bm':filtro_bm}
        if form.cleaned_data.get('ciclo'):bm_params['ciclo']=form.cleaned_data['ciclo']
        if form.cleaned_data.get('gerente_ciclo'):bm_params['gerente_ciclo']=form.cleaned_data['gerente_ciclo'].pk
        if coordenador:bm_params['coordenador']=coordenador.pk
        for name in ('fornecedor_bm','situacao_pagamento_bm'):
            if request.GET.get(name):bm_params[name]=request.GET[name]
        bm_export_query=urlencode(bm_params)

        total_bm_pago = sum(bm.valor_pago or 0 for bm in bms)
        # Vários BMs/parcela podem referir a mesma origem. O planejamento da
        # origem entra uma vez; as participações de cada BM são somadas acima.
        origens_previstas = {}
        for bm in bms:
            if bm.evento_id:
                origens_previstas[("evento", bm.evento_id)] = bm.evento.valor_previsto or 0
            elif bm.os_id:
                origens_previstas[("os", bm.os_id)] = bm.os.valor or 0
        total_bm_previsto = sum(origens_previstas.values(), Decimal("0.00"))

    return render(request, "gestao_contratos/previsao_pagamentos.html", {
        "form": form, "plotly_version":get_plotlyjs_version() if show_forecast_charts else '',
        "bm_filter_form":bm_filter_form,
        "show_forecast_charts":show_forecast_charts,
        "forecast_period_notice":forecast_period_notice,"forecast_start":forecast_start,
        "nf_paid_series": nf_paid_series, "nf_paid_chart": nf_paid_chart, "nf_paid_total":nf_paid_total,
        "export_query":export_query, "bm_export_query":bm_export_query, "financial_panel_allowed":fq.can_view_financial_panel(request.user),
        "pagamentos": pagamentos,
        "total_previsto": total_previsto,
        "total_pago": total_pago,
        "grafico_html": grafico_html,
        "grafico_barras": grafico_barras,
        "grafico_barras_lider_contrato": grafico_barras_lider_contrato,
        "grafico_barras_projeto": grafico_barras_projeto,
        "grafico_barras_centros": grafico_barras_centros,
        "grafico_barra": grafico_barra,
        "bms": bms,
        "bm_cycles_enabled":bm_cycles.enabled(),
        "cycle_operator_allowed":request.user.grupo in {'suprimento','financeiro'},
        "total_bm_pago": total_bm_pago,
        "total_bm_previsto": total_bm_previsto,
    })


@login_required
def download_bms_aprovados(request):
    if not request.user.is_active or not (
        request.user.grupo in INTERNAL_ROLES or request.user.is_superuser
        or (request.user.is_staff and request.user.has_perm("gestao_contratos.view_bm"))
    ):
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    data_inicial_str = request.GET.get("data_inicial")
    data_limite_str = request.GET.get("data_limite")
    filtro_bm = request.GET.get("filtro_bm", "pagamento")  # pagto ou medicao
    coordenador = request.GET.get("coordenador")

    if not data_limite_str:
        messages.error(request, "Data limite é obrigatÃ³ria para o download.")
        return redirect("previsao_pagamentos")


    try:
        data_inicial = datetime.strptime(data_inicial_str, "%Y-%m-%d").date() if data_inicial_str else None
        data_limite = datetime.strptime(data_limite_str, "%Y-%m-%d").date()
    except ValueError:
        messages.error(request, "Datas inválidas no formato. Use YYYY-MM-DD.")
        return redirect("previsao_pagamentos")

    data_inicial,_=forecast_period_start(data_inicial,data_limite)
    if data_inicial>data_limite:
        messages.error(request,'A data inicial deve ser anterior ou igual à data limite.')
        return redirect('previsao_pagamentos')
    bms_aprovados=forecast_bms(request.user,data_inicial,data_limite,filtro_bm,coordenador,approved_only=True,
        cycle_filter=request.GET.get('ciclo',''),cycle_manager=request.GET.get('gerente_ciclo'))

    from .forms import FiltroBMsPrevisaoForm
    # As opções de fornecedor são as da tabela, antes da restrição adicional do ZIP.
    all_bms=prepare_forecast_bms(request.user,forecast_bms(request.user,data_inicial,data_limite,filtro_bm,coordenador,
        cycle_filter=request.GET.get('ciclo',''),cycle_manager=request.GET.get('gerente_ciclo')))
    bm_filter_form=FiltroBMsPrevisaoForm(request.GET,bms=all_bms)
    if not bm_filter_form.is_valid():return HttpResponse('Preencha os filtros de BMs corretamente.',status=400)
    approved_ids=set(bms_aprovados.values_list('pk',flat=True))
    bms_aprovados=[bm for bm in bm_filter_form.filter_rows() if bm.pk in approved_ids and bm.arquivo_bm]

    if not bms_aprovados:
        messages.error(request, "Nenhum BM aprovado encontrado para download nesse perÃ­odo.")
        return redirect("previsao_pagamentos")

    # === CRIAÃ‡ÃƒO DO ZIP ===
    buffer_zip = BytesIO()
    with zipfile.ZipFile(buffer_zip, "w", zipfile.ZIP_DEFLATED) as zipf:
        arquivos_ja_incluidos = set()
        hashes_ja_incluidos = set()
        for bm in bms_aprovados:
            if not bm.arquivo_bm or not can_access_document(request.user, bm):
                continue

            try:
                with bm.arquivo_bm.open('rb') as f:
                    conteudo = f.read()

                identificador_arquivo = (bm.arquivo_bm.name or "").strip().lower()
                hash_conteudo = hashlib.sha256(conteudo).hexdigest()

                if identificador_arquivo and identificador_arquivo in arquivos_ja_incluidos:
                    continue
                if hash_conteudo in hashes_ja_incluidos:
                    continue

                if bm.os and bm.os.cod_projeto:
                    nome_projeto = bm.os.cod_projeto.cod_projeto
                elif bm.contrato_financeiro and bm.contrato_financeiro.cod_projeto:
                    nome_projeto = bm.contrato_financeiro.cod_projeto.cod_projeto
                else:
                    nome_projeto = "SemProjeto"
                nome_original = bm.arquivo_bm.name.split('/')[-1]
                nome_arquivo_zip = f"{nome_projeto}_BM{bm.numero_bm}_{nome_original}"

                zipf.writestr(nome_arquivo_zip, conteudo)
                if identificador_arquivo:
                    arquivos_ja_incluidos.add(identificador_arquivo)
                hashes_ja_incluidos.add(hash_conteudo)

            except Exception as e:
                print(f"⚠ Erro ao adicionar BM {bm.id} ao ZIP: {e}")

    buffer_zip.seek(0)

    nome_arquivo_zip = f"BMs_Aprovados_{data_inicial.isoformat() if data_inicial else 'inicio'}_a_{data_limite.isoformat()}.zip"

    response = HttpResponse(buffer_zip.getvalue(), content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename=\"{nome_arquivo_zip}\"'
    return response



@login_required
@require_safe
def exportar_bms_previsao_excel(request):
    if request.user.grupo not in {'suprimento','gerente','gerente_lider','diretoria','financeiro','gerente_contrato'}:
        return HttpResponse('Acesso restrito.',status=403)
    form=FiltroPrevisaoForm(request.GET,user=request.user)
    if not form.is_valid():return HttpResponse('Preencha os filtros corretamente antes de exportar.',status=400)
    data=form.cleaned_data
    first,last=data.get('data_inicial'),data['data_limite']
    first,notice=forecast_period_start(first,last)
    if first and first>last:return HttpResponse('A data inicial deve ser anterior ou igual à data limite.',status=400)
    mode=request.GET.get('filtro_bm','pagamento')
    queryset=forecast_bms(request.user,first,last,mode,data.get('coordenador'),cycle_filter=data.get('ciclo',''),cycle_manager=data.get('gerente_ciclo'))
    if queryset.count()>10000:return HttpResponse('Refine os filtros para exportar até 10.000 BMs.',status=400)
    bms=prepare_forecast_bms(request.user,queryset)
    from .forms import FiltroBMsPrevisaoForm
    bm_filter_form=FiltroBMsPrevisaoForm(request.GET,bms=bms)
    if not bm_filter_form.is_valid():return HttpResponse('Preencha os filtros de BMs corretamente.',status=400)
    bms=bm_filter_form.filter_rows()
    from .bm_forecast_exports import export_bms
    try:
        content=export_bms(request.user,bms,build_bm_approval_audit_map(bms),first=first,last=last,mode=mode,notice=notice,
            filter_criteria=bm_filter_form.export_criteria())
    except ValidationError as error:
        return HttpResponse(' '.join(error.messages),status=400)
    response=HttpResponse(content,content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition']=f'attachment; filename="BMs_Previsao_ate_{last.isoformat()}.xlsx"'
    response['Cache-Control']='private, no-store'
    response['X-Content-Type-Options']='nosniff'
    return response


@login_required
def exportar_previsao_pagamentos_excel(request):
    if request.user.grupo not in ["suprimento", "diretoria", "gerente", "gerente_lider", "financeiro", "gerente_contrato"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    form = FiltroPrevisaoForm(request.GET or None, user=request.user)

    if not form.is_valid():
        messages.error(request, "Preencha os filtros corretamente antes de exportar.")
        return redirect('previsao_pagamentos')

    data_limite = form.cleaned_data["data_limite"]
    data_inicial = form.cleaned_data.get("data_inicial")
    coordenador = form.cleaned_data.get("coordenador")

    usuario = request.user
    data_inicio_filtro,_=forecast_period_start(data_inicial,data_limite)

    filtros_base = Q(
        Q(data_prevista_pagamento__range=[data_inicio_filtro, data_limite]) |
        Q(nota_fiscal__movimentos__data_pagamento__range=[data_inicio_filtro, data_limite])
    )

    eventos = filter_payment_events_for_user(usuario, filtros_base)
    os_queryset = filter_payment_os_for_user(
        usuario,
        Q(data_prevista_pagamento__range=[data_inicio_filtro, data_limite]) |
        Q(nota_fiscal__movimentos__data_pagamento__range=[data_inicio_filtro, data_limite])
    )

    if usuario.grupo not in ["suprimento", "diretoria", "financeiro", "gerente", "gerente_lider", "gerente_contrato"]:
        return redirect('home')

    if coordenador:
        eventos = eventos.filter(contrato_terceiro__coordenador=coordenador, contrato_terceiro__isnull=False)
        os_queryset = os_queryset.filter(coordenador=coordenador)

    eventos = eventos.distinct().order_by('data_prevista_pagamento', 'data_pagamento')
    os_queryset = os_queryset.distinct().order_by('data_prevista_pagamento', 'data_pagamento')
    cash_events=pq.origin_cash(eventos,'evento',data_inicio_filtro,data_limite)
    cash_orders=pq.origin_cash(os_queryset,'os',data_inicio_filtro,data_limite)

    def data_no_periodo(data):
        return data and data_inicio_filtro <= data <= data_limite

    pagamentos_exportacao = []
    for evento in eventos:
        pagamentos_exportacao.append({
            "tipo": "Evento",
            "data_prevista": evento.data_prevista_pagamento,
            "projeto": evento.contrato_terceiro.cod_projeto.cod_projeto if evento.contrato_terceiro and evento.contrato_terceiro.cod_projeto else "",
            "fornecedor": evento.empresa_terceira.nome if evento.empresa_terceira else "",
            "coordenador": evento.contrato_terceiro.coordenador.username if evento.contrato_terceiro and evento.contrato_terceiro.coordenador else "",
            "valor_previsto": Decimal(evento.valor_previsto or 0) if data_no_periodo(evento.data_prevista_pagamento) else Decimal("0"),
            "data_pagamento": pq.cash_date(cash_events.get(evento.pk,[])),
            "valor_pago": pq.cash_amount(cash_events.get(evento.pk,[])),
        })

    for ordem_servico in os_queryset:
        pagamentos_exportacao.append({
            "tipo": "OS",
            "data_prevista": ordem_servico.data_prevista_pagamento,
            "projeto": ordem_servico.cod_projeto.cod_projeto if ordem_servico.cod_projeto else "",
            "fornecedor": ordem_servico.contrato.empresa_terceira.nome if ordem_servico.contrato and ordem_servico.contrato.empresa_terceira else "",
            "coordenador": ordem_servico.coordenador.username if ordem_servico.coordenador else "",
            "valor_previsto": Decimal(ordem_servico.valor or 0) if data_no_periodo(ordem_servico.data_prevista_pagamento) else Decimal("0"),
            "data_pagamento": pq.cash_date(cash_orders.get(ordem_servico.pk,[])),
            "valor_pago": pq.cash_amount(cash_orders.get(ordem_servico.pk,[])),
        })

    pagamentos_exportacao.sort(
        key=lambda item: (
            item["data_prevista"] or date.min,
            item["data_pagamento"] or date.min,
            item["tipo"],
            item["projeto"],
        )
    )

    # === Criar workbook ===
    wb = Workbook()
    ws = wb.active
    ws.title = "Previsão de Pagamentos"

    # Planilha 1 - Dados completos
    headers = [
        "Tipo", "Data Prevista", "Projeto", "Fornecedor", "Coordenador",
        "Valor Previsto", "Última data de movimento no período", "Pago líquido por movimentos no período"
    ]
    ws.append(headers)

    for item in pagamentos_exportacao:
        ws.append([
            item["tipo"],
            item["data_prevista"].strftime("%d/%m/%Y") if item["data_prevista"] else '',
            item["projeto"],
            item["fornecedor"],
            item["coordenador"],
            item["valor_previsto"],
            item["data_pagamento"].strftime("%d/%m/%Y") if item["data_pagamento"] else '',
            item["valor_pago"]
        ])

    # === Planilha 2 - Por Coordenador (com datas) ===
    ws2 = wb.create_sheet("Por Coordenador")
    coordenadores = sorted({item["coordenador"] for item in pagamentos_exportacao if item["coordenador"]})
    ws2.append(["Data Prevista"] + coordenadores)

    datas = sorted({item["data_prevista"] for item in pagamentos_exportacao if item["data_prevista"]})

    for data in datas:
        linha = [data.strftime("%d/%m/%Y") if data else ""]
        for coord in coordenadores:
            total = sum(
                item["valor_previsto"]
                for item in pagamentos_exportacao
                if item["data_prevista"] == data and item["coordenador"] == coord
            )
            linha.append(total or Decimal("0"))
        ws2.append(linha)

    # Gráfico
    chart1 = BarChart()
    chart1.title = "Valores Previsto por Coordenador (por Data)"
    data = Reference(ws2, min_col=2, max_col=len(coordenadores) + 1, min_row=1, max_row=len(datas) + 1)
    cats = Reference(ws2, min_col=1, min_row=2, max_row=len(datas) + 1)
    chart1.add_data(data, titles_from_data=True)
    chart1.set_categories(cats)
    chart1.x_axis.title = "Data Prevista"
    chart1.y_axis.title = "Valor (R$)"
    chart1.height = 10
    chart1.width = 20
    ws2.add_chart(chart1, "H2")

    # === Planilha 3 - Por Projeto (com datas) ===
    ws3 = wb.create_sheet("Por Projeto")
    projetos = sorted({item["projeto"] for item in pagamentos_exportacao if item["projeto"]})
    ws3.append(["Data Prevista"] + projetos)

    for data in datas:
        linha = [data.strftime("%d/%m/%Y") if data else ""]
        for proj in projetos:
            total = sum(
                item["valor_previsto"]
                for item in pagamentos_exportacao
                if item["data_prevista"] == data and item["projeto"] == proj
            )
            linha.append(total or Decimal("0"))
        ws3.append(linha)

    chart2 = BarChart()
    chart2.title = "Valores Previsto por Projeto (por Data)"
    data2 = Reference(ws3, min_col=2, max_col=len(projetos) + 1, min_row=1, max_row=len(datas) + 1)
    cats2 = Reference(ws3, min_col=1, min_row=2, max_row=len(datas) + 1)
    chart2.add_data(data2, titles_from_data=True)
    chart2.set_categories(cats2)
    chart2.x_axis.title = "Data Prevista"
    chart2.y_axis.title = "Valor (R$)"
    chart2.height = 10
    chart2.width = 20
    ws3.add_chart(chart2, "H2")

    # === Planilha 4 - Acumulado (com datas) ===
    ws4 = wb.create_sheet("Acumulado")
    ws4.append(["Data Prevista", "Acumulado (R$)"])

    acumulado = 0
    for data in datas:
        total = sum(
            item["valor_previsto"]
            for item in pagamentos_exportacao
            if item["data_prevista"] == data
        ) or Decimal("0")
        acumulado += total
        ws4.append([data.strftime("%d/%m/%Y"), acumulado])

    chart3 = LineChart()
    chart3.title = "Acumulado por Data Prevista"
    data3 = Reference(ws4, min_col=2, min_row=1, max_row=len(datas) + 1)
    cats3 = Reference(ws4, min_col=1, min_row=2, max_row=len(datas) + 1)
    chart3.add_data(data3, titles_from_data=True)
    chart3.set_categories(cats3)
    chart3.x_axis.title = "Data Prevista"
    chart3.y_axis.title = "Valor Acumulado (R$)"
    chart3.height = 10
    chart3.width = 20
    for serie in chart3.series:
        serie.marker.symbol = "circle"
        serie.marker.size = 6
        serie.graphicalProperties.line.width = 20000

    ws4.add_chart(chart3, "E2")

    # === Exportar Excel ===
    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = (
        f'attachment; filename="previsao_pagamentos_{datetime.now().strftime("%Y%m%d_%H%M")}.xlsx"'
    )
    for sheet in wb.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
    wb.save(response)
    return response

@login_required
def ranking_fornecedores(request):
    if request.user.grupo not in ["suprimento", "diretoria", "gerente", "gerente_lider", "financeiro", "gerente_contrato"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    user = request.user
    contratos_ativos = ContratoTerceiros.objects.filter(status='ativo')

    if user.grupo in ['gerente', 'gerente_lider']:
        # Pega os centros de trabalho do gerente
        centros_gerente = user.centros.all()

        # Filtra contratos cujos coordenadores tenham centros em comum
        coordenadores_mesmos_centros = User.objects.filter(
            grupo='coordenador',
            centros__in=centros_gerente
        ).distinct()

        contratos_ativos = contratos_ativos.filter(
            Q(coordenador__in=coordenadores_mesmos_centros) |
            Q(coordenadores__in=coordenadores_mesmos_centros)
        ).distinct()

    elif user.grupo in ['suprimento', 'diretoria', 'financeiro']:
        # vê todos os contratos ativos
        pass

    elif user.grupo == 'gerente_contrato':
        contratos_ativos = contratos_ativos.filter(lider_contrato=user)

    else:
        # Outros grupos não visualizam nada
        contratos_ativos = ContratoTerceiros.objects.none()

    dados = []
    fornecedores = EmpresaTerceira.objects.filter(contratos__in=contratos_ativos).distinct()

    for fornecedor in fornecedores:
        contratos = contratos_ativos.filter(empresa_terceira=fornecedor)
        eventos = Evento.objects.filter(
            empresa_terceira=fornecedor,
            contrato_terceiro__in=contratos,
        )
        projetos_ativos = sorted(
            {
                contrato.cod_projeto.cod_projeto
                for contrato in contratos.select_related('cod_projeto')
                if contrato.cod_projeto
            } | set(OS.objects.filter(contrato__in=contratos).values_list("cod_projeto__cod_projeto", flat=True))
        )

        valor_total_contratos = contratos.aggregate(total=Sum('valor_total'))['total'] or 0
        valor_previsto = eventos.aggregate(total=Sum('valor_previsto'))['total'] or 0
        valor_pago = pq.cash_total(NF.objects.filter(contrato__in=contratos))
        valor_previsto += OS.objects.filter(contrato__in=contratos).aggregate(total=Sum('valor'))['total'] or Decimal('0')

        percentual_execucao = (valor_pago / valor_previsto * 100) if valor_previsto > 0 else 0

        dados.append({
            'id': fornecedor.id,  # ðŸ‘ˆ Adiciona o ID
            'fornecedor': fornecedor.nome,
            'projetos_ativos': projetos_ativos,
            'valor_total_contratos': valor_total_contratos,
            'valor_previsto': valor_previsto,
            'valor_pago': valor_pago,
            'percentual_execucao': percentual_execucao,
        })

    # Ordenação hierárquica
    dados = sorted(
        dados,
        key=lambda x: (
            x['valor_total_contratos'],
            x['valor_previsto'],
            x['valor_pago']
        ),
        reverse=True
    )

    context = {'dados': dados}
    return render(request, 'gestao_contratos/ranking_fornecedores.html', context)



@login_required
@proteger_fluxo_solicitacao(Evento, key="evento_id")
@locked_action(Evento, key="evento_id")
def cadastrar_bm(request, contrato_id, evento_id):
    if request.user.grupo not in ["suprimento", "financeiro"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    contrato = get_object_or_404(ContratoTerceiros, id=contrato_id)
    evento = get_object_or_404(Evento, id=evento_id)
    token_name = f"cadastrar_bm:{contrato.pk}:{evento.pk}"

    if request.method == "POST":
        form = BMForm(request.POST, request.FILES)
        if form.is_valid():
            if not _consume_submission_token(request, token_name):
                return JsonResponse({"success": False, "error": DUPLICATE_SUBMISSION_MESSAGE}, status=409)
            bm = form.save(commit=False)
            bm.contrato = contrato
            bm.evento = evento

            if not bm.valor_pago:
                bm.valor_pago = evento.valor_previsto

            bm.save()

            try:
                emails = set()

                lider_contrato = contrato.referencia_lider_contrato
                if lider_contrato and lider_contrato.email:
                    emails.add(lider_contrato.email)

                # GERENTES
                coordenador = contrato.referencia_coordenador
                if coordenador:
                    coordenador_centros = coordenador.centros.all()

                    gerentes = User.objects.filter(
                        grupo="gerente",
                        centros__in=coordenador_centros
                    ).distinct()

                    for gerente in gerentes:
                        if gerente.email:
                            emails.add(gerente.email)

                # Se existir alguém para enviar
                if emails:
                    assunto = f"BM cadastrado para avaliação - Projeto {contrato.cod_projeto}"
                    mensagem = (
                        f"Olá,\n\n"
                        f"Um novo Boletim de Medição foi cadastrado e está aguardando avaliação.\n\n"
                        f"Projeto: {contrato.cod_projeto}\n"
                        f"Contrato: {contrato.num_contrato} - {contrato.empresa_terceira}\n"
                        f"Evento: {evento.descricao}\n"
                        f"Valor previsto: R$ {evento.valor_previsto}\n"
                        f"Valor informado no BM: R$ {bm.valor_pago}\n\n"
                        f"Acesse o sistema para aprovar ou reprovar o BM.\n\n"
                        f"Atenciosamente,\n"
                        f"Sistema HIDROGestão"
                    )

                    send_mail(
                        assunto,
                        mensagem,
                        FROM_EMAIL,
                        list(emails),
                        fail_silently=False,
                    )

            except Exception as e:
                print("Erro ao enviar e-mail:", e)
                messages.error(request, "⚠ Não foi possível enviar o e-mail aos gestores.")
            return JsonResponse({"success": True})

        else:
            return JsonResponse({
                "success": False,
                "errors": form.errors
            })

    else:
        form = BMForm(initial={
            "valor_pago": evento.valor_previsto,
            "data_pagamento": evento.data_pagamento.strftime('%Y-%m-%d') if evento.data_pagamento else None,
        })

    form = BMForm(initial={
        "valor_pago": evento.valor_previsto,
        "data_pagamento": (
            evento.data_pagamento.strftime('%Y-%m-%d')
            if evento.data_pagamento else None
        ),
    })

    return render(request, "bm/cadastrar_bm_popup.html", {
        "form": form,
        "contrato": contrato,
        "evento": evento,
        "submission_token": _get_submission_token(request, token_name),
    })


@login_required
@locked_action(OS, key="os_id")
def cadastrar_bm_os(request, os_id):
    if request.user.grupo not in ["suprimento", "financeiro"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    os_obj = get_object_or_404(OS, id=os_id)
    contrato = os_obj.contrato
    token_name = f"cadastrar_bm_os:{os_obj.pk}"

    if request.method == "POST":
        form = BMForm(request.POST, request.FILES)
        if form.is_valid():
            if not _consume_submission_token(request, token_name):
                return JsonResponse({"success": False, "error": DUPLICATE_SUBMISSION_MESSAGE}, status=409)
            bm = form.save(commit=False)
            bm.contrato = contrato
            bm.os = os_obj

            if not bm.valor_pago:
                bm.valor_pago = os_obj.valor or 0

            bm.save()
            return JsonResponse({"success": True})

        return JsonResponse({"success": False, "errors": form.errors})

    form = BMForm(initial={
        "valor_pago": os_obj.valor,
        "data_pagamento": (
            os_obj.data_pagamento.strftime('%Y-%m-%d')
            if os_obj.data_pagamento else None
        ),
    })

    return render(request, "bm/cadastrar_bm_popup.html", {
        "form": form,
        "contrato": contrato,
        "os": os_obj,
        "submission_token": _get_submission_token(request, token_name),
    })


@login_required
@proteger_fluxo_solicitacao(Evento, key="evento_id")
@locked_nf_creation(Evento, key="evento_id")
def cadastrar_nf(request, evento_id):
    if request.user.grupo not in ["suprimento", "financeiro"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    evento = get_object_or_404(Evento, id=evento_id)
    if not evento.contrato_terceiro_id:
        messages.warning(request, "Este evento ainda não está vinculado a um contrato com fornecedor.")
        return redirect_to_event_origin(evento)
    contrato = get_object_or_404(ContratoTerceiros, id=evento.contrato_terceiro_id)
    token_name = f"cadastrar_nf:{evento.pk}"

    if request.method == "POST":
        form = NFForm(request.POST, request.FILES, evento=evento, user=request.user)
        if form.is_valid():
            if not _consume_submission_token(request, token_name):
                return JsonResponse({"success": False, "error": DUPLICATE_SUBMISSION_MESSAGE}, status=409)
            nf = form.save(commit=False)
            nf.contrato = contrato
            nf.evento = evento
            if not claim_nf_submission(nf):
                return JsonResponse({"success": False, "error": "A identificação fiscal desta participação está sendo enviada novamente. Confira o cadastro e reabra o formulário."}, status=409)
            lock_payment_origin(evento)
            save_created_nf(request, nf)
            sync_paid_total(evento)
            if not nf.financeiro_autorizou and nf.bm.aprovacao_pagamento != "aprovado":
                messages.success(request, "NF cadastrada. Pagamento ainda não autorizado pela Diretoria.")

            # ==============================
            # ENVIO DE E-MAIL AUTOMÁTICO
            # ==============================
            if request.user.grupo == "financeiro":

                # E-mails do grupo suprimento
                emails_suprimento = list(User.objects.filter(grupo='suprimento', is_active=True).values_list("email", flat=True))

                # Coordenador do contrato
                coordenador = contrato.referencia_coordenador
                email_coordenador = [coordenador.email] if coordenador and coordenador.email else []

                assunto = f"NF cadastrada para o evento #{evento.id}"
                mensagem = (
                    f"A nota fiscal do evento '{evento.descricao or 'Sem descrição'}'\n"
                    f"do contrato: {contrato}\n\n"
                    f"Foi cadastrada por: {request.user.get_full_name() or request.user.username} (Financeiro).\n\n"
                    f"Data de pagamento: {nf.data_pagamento}\n"
                    f"Valor pago bruto: R$ {nf.valor_pago}"
                )

                def notify():
                    try:
                        send_mail(assunto, mensagem, FROM_EMAIL, emails_suprimento, fail_silently=False)
                    except Exception as e:
                        messages.warning(request, f"Erro ao enviar e-mail para suprimentos: {e}")
                    try:
                        send_mail(assunto, mensagem, FROM_EMAIL, email_coordenador, fail_silently=False)
                    except Exception as e:
                        messages.warning(request, f"Erro ao enviar e-mail para o coordenador: {e}")

                transaction.on_commit(notify)

            return JsonResponse({"success": True})
        else:
            return JsonResponse({"success": False, "errors": form.errors})

    else:
        form = NFForm(
            evento=evento,
            user=request.user,
            initial={
                "valor_pago": evento.valor_previsto,
                "bm": request.GET.get("bm"),
                "data_pagamento": evento.data_pagamento or None
            }
        )

    return render(request, "nf/cadastrar_nf_popup.html", {
        "form": form,
        "contrato": contrato,
        "evento": evento,
        "submission_token": _get_submission_token(request, token_name),
    })


@login_required
@locked_nf_creation(OS, key="os_id")
def cadastrar_nf_os(request, os_id):
    if request.user.grupo not in ["suprimento", "financeiro"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    os_obj = get_object_or_404(OS, id=os_id)
    contrato = get_object_or_404(ContratoTerceiros, id=os_obj.contrato.id)
    token_name = f"cadastrar_nf_os:{os_obj.pk}"

    if request.method == "POST":
        form = NFForm(request.POST, request.FILES, os=os_obj, user=request.user)
        if form.is_valid():
            if not _consume_submission_token(request, token_name):
                return JsonResponse({"success": False, "error": DUPLICATE_SUBMISSION_MESSAGE}, status=409)
            nf = form.save(commit=False)
            nf.contrato = contrato
            nf.os = os_obj
            nf.evento = None
            if not claim_nf_submission(nf):
                return JsonResponse({"success": False, "error": "A identificação fiscal desta participação está sendo enviada novamente. Confira o cadastro e reabra o formulário."}, status=409)
            lock_payment_origin(os_obj)
            save_created_nf(request, nf)
            sync_paid_total(os_obj)
            if not nf.financeiro_autorizou and nf.bm.aprovacao_pagamento != "aprovado":
                messages.success(request, "NF cadastrada. Pagamento ainda não autorizado pela Diretoria.")
            return JsonResponse({"success": True})
        return JsonResponse({"success": False, "errors": form.errors})

    form = NFForm(
        os=os_obj,
        user=request.user,
        initial={"bm": request.GET.get("bm"),
            "valor_pago": os_obj.valor or None,
            "data_pagamento": os_obj.data_pagamento or None,
        }
    )

    return render(request, "nf/cadastrar_nf_popup.html", {
        "form": form,
        "contrato": contrato,
        "os": os_obj,
        "submission_token": _get_submission_token(request, token_name),
    })


@login_required
@locked_action(BM, key="bm_id")
def editar_bm(request, bm_id):
    bm = get_object_or_404(BM, id=bm_id)

    if request.user.grupo not in ["suprimento", "financeiro"]:
        return JsonResponse({"success": False, "error": "Sem permissão."}, status=403)

    if request.method == "POST":
        form = BMForm(request.POST, request.FILES, instance=bm)
        if form.is_valid():
            form.save()
            return JsonResponse({"success": True})
        else:
            return JsonResponse({
                "success": False,
                "errors": form.errors
            })

    else:
        form = BMForm(instance=bm)

    return render(request, "bm/editar_bm.html", {"form": form, "bm": bm})


@login_required
@locked_action(NF, key="nf_id")
def editar_nf(request, nf_id):
    if request.user.grupo not in ["suprimento", "financeiro"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    nf = get_object_or_404(NF, id=nf_id)
    if request.method == "POST" and not can_change_nf(request.user, nf):
        return JsonResponse({"success": False, "error": PAID_NF_READ_ONLY_MESSAGE}, status=403)
    was_paid = nf.financeiro_autorizou
    evento = nf.evento
    os_obj = nf.os

    if request.method == "POST":
        form = NFForm(request.POST, request.FILES, evento=evento, os=os_obj, instance=nf, user=request.user)
        if form.is_valid():
            lock_payment_origin(evento or os_obj)
            nf = form.save(commit=False)
            nf._audit_operation = (
                f"Edição da NF #{nf.pk}; paga anteriormente: {'sim' if was_paid else 'não'}; "
                f"pagamento realizado após edição: {'sim' if nf.financeiro_autorizou else 'não'}."
            )
            nf.save()
            sync_paid_total(evento or os_obj)
            return JsonResponse({"success": True})
        return JsonResponse({"success": False, "errors": form.errors})

    else:
        form = NFForm(
            evento=evento,
            os=os_obj,
            instance=nf,
            user=request.user,
            initial={
                "valor_pago": nf.valor_pago,
                "data_pagamento": nf.data_pagamento,
            }
        )

    return render(request, "nf/editar_nf_popup.html", {
        "form": form,
        "nf": nf,
        "evento": evento,
        "os": os_obj,
        "contrato": nf.contrato,
    })




@login_required
@require_POST
@locked_action(BM)
def deletar_bm(request, pk):
    bm = get_object_or_404(BM, pk=pk)

    if request.user.grupo not in ["suprimento", "financeiro"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    evento_id = bm.evento.id if bm.evento else None
    os_id = bm.os.id if bm.os else None
    try:
        bm.delete()
    except ProtectedError:
        messages.error(request, "Este registro possui documentos financeiros e não pode ser excluído.")
        return redirect("home")

    messages.success(request, "BM apagado com sucesso!")
    safe_next = approval_return_url(request, '')
    if safe_next:
        return redirect(safe_next)
    if os_id:
        return redirect("registrar_entrega_os", pk=os_id)
    if request.user.grupo == "financeiro":
        return redirect("detalhes_entrega", evento_id=evento_id)
    return redirect("registrar_entrega", pk=evento_id)


@login_required
@require_POST
@locked_action(NF, key="nf_id")
def deletar_nf(request, nf_id):
    if request.user.grupo not in ["suprimento", "financeiro"]:
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    nf = get_object_or_404(NF, id=nf_id)
    if not can_change_nf(request.user, nf) or (request.user.grupo=='financeiro' and nf.possui_historico_financeiro):
        return JsonResponse({"success": False, "error": PAID_NF_READ_ONLY_MESSAGE}, status=403)
    reason=request.POST.get('justificativa_correcao','').strip()
    if (nf.possui_pagamentos or nf.programacoes.exists() or nf.reprogramacoes.exists()) and not reason:
        return JsonResponse({'success':False,'error':'Informe a justificativa para excluir a NF paga.'},status=400)
    nf._audit_reason=reason[:4000]
    evento_id = nf.evento.id if nf.evento else None
    os_id = nf.os.id if nf.os else None


    origin = nf.evento or nf.os
    lock_payment_origin(origin)
    audit_nf_deletion(request.user, nf)
    nf.delete()
    sync_paid_total(origin)
    messages.success(request, "NF cancelada com histórico preservado." if nf.cancelada_em else "NF apagada com sucesso!")
    safe_next = approval_return_url(request, '')
    if safe_next:
        return redirect(safe_next)
    if os_id:
        return redirect("registrar_entrega_os", pk=os_id)
    if request.user.grupo == 'financeiro':
        return redirect("detalhes_entrega", evento_id=evento_id)
    return redirect("registrar_entrega", pk=evento_id)


@login_required
@proteger_fluxo_solicitacao(Evento, key="evento_id")
def detalhes_entrega(request, evento_id):
    from .bm_cycle_views import info as cycle_info
    evento = get_object_or_404(Evento, id=evento_id)
    if not evento.contrato_terceiro_id:
        messages.warning(request, "Este evento ainda não está vinculado a um contrato com fornecedor.")
        return redirect_to_event_origin(evento)
    contrato = evento.contrato_terceiro

    if not can_user_view_event_delivery_details(request.user, contrato):
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    bms = list(BM.objects.filter(evento=evento).select_related(
        'medicao_recebimento__criado_por', 'medicao_recebimento__atualizado_por').order_by('-data_pagamento'))
    notas_fiscais = evento.nota_fiscal.all()
    bm_approval_audit_map = build_bm_approval_audit_map(bms)

    for bm in bms:
        bm.ciclo_contexto=cycle_info(bm,request.user)
        bm.operational_pending = bm_is_operationally_pending(bm)
        bm.shared_can_decide=bool(bm_approvals.pending_sides(request.user,bm))
        from .bm_cycle_views import info as cycle_info
        bm.ciclo_contexto=cycle_info(bm,request.user)
        bm.can_approve_pagamento = user_can_approve_bm_payment(request.user, bm)
        approval_info = bm_approval_audit_map.get(bm.id, {})
        bm.aprovacao_coordenador_audit = approval_info.get("coordenador")
        bm.aprovacao_gerente_audit = approval_info.get("gerente")
        bm.aprovacao_diretor_audit = approval_info.get("diretor")

    from .bm_payment_views import prepare_payment_rows
    bms = prepare_payment_rows(bms,request.user)
    fornecedor = contrato.empresa_terceira if contrato and contrato.empresa_terceira else None

    tem_reprovacao_coordenador = any(bm.status_coordenador == "reprovado" for bm in bms)
    tem_reprovacao_gerente = any(bm.status_gerente == "reprovado" for bm in bms)
    tem_reprovacao_diretor = any(bm.aprovacao_pagamento == "reprovado" for bm in bms)

    return render(request, 'contratos/detalhes_entrega.html', {
        'evento': evento,
        'fornecedor': fornecedor,
        'can_approve_bm_as_lider': request.user.grupo in ["lider_contrato", "gerente_lider"] and can_user_manage_event_delivery(request.user, contrato),
        'can_approve_bm_as_gerente': request.user.grupo == "gerente_contrato",
        'bms': bms,
        'tem_reprovacao_coordenador': tem_reprovacao_coordenador,
        'tem_reprovacao_gerente': tem_reprovacao_gerente,
        'tem_reprovacao_diretor': tem_reprovacao_diretor,
        'notas_fiscais': notas_fiscais,
    })

@login_required
@proteger_fluxo_solicitacao(Evento, key="evento_id")
def avaliar_evento_fornecedor(request, evento_id):
    evento = get_object_or_404(Evento, id=evento_id)
    if not evento.contrato_terceiro_id:
        messages.warning(request, "Este evento ainda não está vinculado a um contrato com fornecedor.")
        return redirect_to_event_origin(evento)
    contrato = evento.contrato_terceiro
    fornecedor = contrato.empresa_terceira

    if not can_user_manage_event_delivery(request.user, contrato):
        messages.error(request, "Você não tem permissão para isso!")
        return redirect("home")

    avaliacao_existente = AvaliacaoFornecedor.objects.filter(evento=evento).first()

    if request.method == "POST":
        if avaliacao_existente:
            return JsonResponse({"success": False, "error": "Evento já avaliado."})

        nota_gestao = request.POST.get("nota_gestao")
        nota_tecnica = request.POST.get("nota_tecnica")
        nota_entrega = request.POST.get("nota_entrega")
        comentario = request.POST.get("comentario")

        AvaliacaoFornecedor.objects.create(
            empresa_terceira=fornecedor,
            contrato_terceiro=contrato,
            evento=evento,
            area_avaliadora=request.user.grupo,
            avaliador=request.user,
            nota_gestao=nota_gestao,
            nota_tecnica=nota_tecnica,
            nota_entrega=nota_entrega,
            comentario=comentario,
        )

        return redirect('contrato_fornecedor_detalhe', pk=contrato.pk)

    return render(request, "eventos/avaliar_evento.html", {
        "evento": evento,
        "contrato": contrato,
        "fornecedor": fornecedor,
        "avaliacao": avaliacao_existente,
    })


@login_required
def avaliar_os_fornecedor(request, os_id):
    os = get_object_or_404(OS, id=os_id)

    if request.user.grupo not in ["lider_contrato", "gerente_contrato"]:
        messages.error(request, "Você não tem permissão para avaliar esta OS.")
        return redirect("detalhes_os", pk=os.id)

    if request.user.grupo == "lider_contrato" and request.user != os.lider_contrato:
        messages.error(request, "Você não tem permissão para avaliar esta OS.")
        return redirect("detalhes_os", pk=os.id)

    if not os.realizado:
        messages.error(request, "A OS precisa estar realizada para ser avaliada.")
        return redirect("detalhes_os", pk=os.id)

    fornecedor = os.contrato.empresa_terceira
    contrato = os.contrato
    avaliacao_existente = AvaliacaoFornecedor.objects.filter(os=os).first()

    if request.method == "POST":
        if avaliacao_existente:
            messages.info(request, "Esta OS já foi avaliada.")
            return redirect("detalhes_os", pk=os.id)

        nota_gestao = request.POST.get("nota_gestao")
        nota_tecnica = request.POST.get("nota_tecnica")
        nota_entrega = request.POST.get("nota_entrega")
        comentario = request.POST.get("comentario")

        AvaliacaoFornecedor.objects.create(
            empresa_terceira=fornecedor,
            contrato_terceiro=contrato,
            os=os,
            area_avaliadora="OS",
            avaliador=request.user,
            nota_gestao=nota_gestao,
            nota_tecnica=nota_tecnica,
            nota_entrega=nota_entrega,
            comentario=comentario,
        )

        return redirect("detalhes_os", pk=os.id)

    return render(request, "gestao_contratos/avaliar_os.html", {
        "os": os,
        "contrato": contrato,
        "fornecedor": fornecedor,
        "avaliacao": avaliacao_existente,
    })


@login_required
@financeiro_read_only
def detalhes_os(request, pk):
    if request.user.grupo not in ['suprimento', 'lider_contrato', 'coordenador', 'gerente', 'gerente_lider', 'gerente_contrato', 'financeiro', 'diretoria']:
        messages.error(request, "Você não tem permissão para isso.")
        return redirect('home')

    os = get_object_or_404(OS, pk=pk)
    if not can_read_os(request.user, os):
        messages.error(request, "Você não tem permissão para visualizar esta OS.")
        return redirect("home")


    fornecedor = os.contrato.empresa_terceira
    indicadores = Indicadores(empresa_terceira=fornecedor)
    avaliacao_os = os.avaliacoes.first()
    can_evaluate_os = (
        os.realizado
        and not avaliacao_os
        and (
            request.user.grupo == "gerente_contrato"
            or (request.user.grupo == "lider_contrato" and request.user == os.lider_contrato)
        )
    )

    context = {
        'os': os,
        'can_view_os_financial_details': can_view_object(request.user, os),
        'can_download_os': can_access_document(request.user, os),
        'can_manage_os_delivery': can_user_manage_os_delivery(request.user, os),
        'financial_bms': prepare_forecast_bms(request.user,fq.eager_bms(BM.objects.filter(os=os)).order_by('-data_pagamento','-pk')[:10]) if can_view_object(request.user, os) else [],
        'financial_nfs': NF.objects.filter(os=os, contrato_id=os.contrato_id).order_by('-data_pagamento','-pk')[:10] if can_view_object(request.user, os) else [],
        'has_financial_global_access': fq.can_view_financial_panel(request.user),
        'indicadores': indicadores,
        'avaliacao_os': avaliacao_os,
        'can_evaluate_os': can_evaluate_os,
        'duplicate_submission_token': _get_submission_token(request, f"duplicar_os:{os.pk}") if request.user.grupo == 'suprimento' else None,
    }

    return render(request, "gestao_contratos/os.html", context)


@login_required
def registrar_entrega_os(request, pk):
    os = get_object_or_404(OS, pk=pk)
    boletins = os.boletins_medicao.all()
    notas_fiscais = os.nota_fiscal.all()

    if request.user.grupo != "financeiro" and not can_user_manage_os_delivery(request.user, os):
        messages.error(request, "Você não tem permissão para isso.")
        return redirect("detalhes_os", pk=os.id)

    if os.status == "cancelada" and not (
        request.user.grupo == "financeiro" and request.method in {"GET", "HEAD"}
    ):
        messages.error(request, "Não é possível registrar entrega de uma OS cancelada.")
        return redirect("detalhes_os", pk=os.id)

    boletins_detalhados = []
    has_reprovacao_coordenador = False
    has_reprovacao_gerente = False
    tem_reprovacao_diretor = False

    for bm in boletins:
        operational_pending = bm_is_operationally_pending(bm)
        bm.shared_can_decide=bool(bm_approvals.pending_sides(request.user,bm))
        from .bm_cycle_views import info as cycle_info
        bm.ciclo_contexto=cycle_info(bm,request.user)
        can_approve_pagamento = user_can_approve_bm_payment(request.user, bm)

        if bm_has_operational_approval(bm):
            row_class = "table-success"
        elif bm.status_coordenador == "reprovado" or bm.status_gerente == "reprovado":
            row_class = "table-danger"
        else:
            row_class = "table-warning"

        if bm.status_coordenador == "reprovado":
            has_reprovacao_coordenador = True
        if bm.status_gerente == "reprovado":
            has_reprovacao_gerente = True
        if bm.aprovacao_pagamento == "reprovado":
            tem_reprovacao_diretor = True

        boletins_detalhados.append({
            "bm": bm,
            "row_class": row_class,
            "operational_pending": operational_pending,
            "can_approve_pagamento": can_approve_pagamento,
        })

    if request.method == "POST":
        if not can_user_manage_os_delivery(request.user, os):
            return JsonResponse({"success": False, "error": "Sem permissão para registrar entrega."}, status=403)
        form = RegistroEntregaOSForm(request.POST, instance=os, user=request.user)
        if form.is_valid():
            entrega = form.save(commit=False)

            entrega.realizado = True
            entrega.status = "finalizada"
            entrega.save()

            messages.success(request, "Entrega da OS registrada com sucesso.")
            return redirect("detalhes_os", pk=os.id)
    else:
        form = RegistroEntregaOSForm(instance=os, user=request.user)

    return render(
        request,
        "gestao_contratos/registrar_entrega_os.html",
        {
            "os": os,
            "form": form,
            "can_manage_delivery": can_user_manage_os_delivery(request.user, os),
            "can_approve_bm_as_lider": request.user.grupo in ["lider_contrato", "gerente_lider"] and can_user_manage_os_delivery(request.user, os),
            "can_approve_bm_as_gerente": request.user.grupo == "gerente_contrato",
            "boletins_detalhados": boletins_detalhados,
            "has_reprovacao_coordenador": has_reprovacao_coordenador,
            "has_reprovacao_gerente": has_reprovacao_gerente,
            "tem_reprovacao_diretor": tem_reprovacao_diretor,
            "notas_fiscais": notas_fiscais,
        }
    )

# Acompanhamento financeiro: somente consultas; as ações usam os fluxos existentes.
def financial_current_payment_period(today):
    bounds = CalendarioPagamento.objects.aggregate(
        previous=Max('data_pagamento', filter=Q(data_pagamento__lt=today)),
        upcoming=Min('data_pagamento', filter=Q(data_pagamento__gte=today)),
    )
    if bounds['previous'] and bounds['upcoming']:
        return bounds['previous'] + timedelta(days=1), bounds['upcoming'], ''
    # Não inventa datas de pagamento quando o calendário está incompleto.
    first = today.replace(day=1)
    next_month = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return first, next_month - timedelta(days=1), (
        'O calendário não possui as duas datas que delimitam o ciclo atual. '
        'O mês corrente foi usado como padrão; você pode ajustar as datas abaixo.'
    )


def financial_filter_form(request, *, current_payment_period=False):
    params = request.GET.copy()
    notice = ''
    if not params.get('historico'):
        today = timezone.localdate()
        first, last = date(today.year, 1, 1), date(today.year, 12, 31)
        if current_payment_period and any(name not in params for name in ('data_inicial', 'data_limite')):
            first, last, notice = financial_current_payment_period(today)
        params.setdefault('data_inicial', first.isoformat())
        params.setdefault('data_limite', last.isoformat())
    form = FiltroFinanceiroForm(params, user=request.user, dynamic_choices=current_payment_period)
    form.default_period_notice = notice
    return form


def nf_monthly_chart(series, include_plotlyjs="cdn"):
    if not series:
        return ''
    fig = go.Figure(go.Bar(x=[x['month'].strftime('%m/%Y') if x['month'] else 'Data não conhecida' for x in series],
        y=[float(x['total']) for x in series], marker_color='#0d7e66', name='Pago líquido por movimentos'))
    fig.update_layout(template='plotly_white', height=300, margin=dict(l=50,r=20,t=25,b=45),
        yaxis_title='Valor pago líquido (R$)', xaxis_title='Mês efetivo do movimento', autosize=True)
    return fig.to_html(full_html=False, include_plotlyjs=include_plotlyjs, config={'responsive': True, 'displaylogo': False})


def financial_period_label(form):
    if form.cleaned_data.get('historico'):
        return 'Todo o histórico'
    return f"{form.cleaned_data['data_inicial']:%d/%m/%Y} a {form.cleaned_data['data_limite']:%d/%m/%Y}"


def financial_forecast_url(form):
    params = {}
    if form.is_valid() and not form.cleaned_data.get('historico'):
        for name in ('data_inicial','data_limite'):
            params[name] = form.cleaned_data[name].isoformat()
    if form.is_valid() and form.cleaned_data.get('coordenador'):
        params['coordenador'] = form.cleaned_data['coordenador'].pk
    return reverse('previsao_pagamentos') + ('?' + urlencode(params) if params else '')


def financial_page_links(request, filter_params=None):
    params = (filter_params if filter_params is not None else request.GET).copy()
    for key in ('page','fila','registro','next'):
        params.pop(key, None)
    result = []
    for key, letter, title, help_text, kind in fq.QUEUE_DEFINITIONS:
        params['fila'] = key
        result.append(dict(key=key, letter=letter, title=title, help=help_text, kind=kind,
            url=reverse('pendencias_financeiras') + '?' + params.urlencode()))
    return result


def financial_kpi_cards(stats):
    specs = (
        ('previsto','Previsto','Eventos e OS, uma vez por origem; data prevista.'),
        ('medido','Medido','Participações de BM; data de referência do BM.'),
        ('autorizado','Autorizado pela Diretoria','Medição com aprovação operacional e autorização válidas; não é pagamento.'),
        ('faturado','Faturado','NFs de fornecedores cadastradas, pagas ou não.'),
        ('pago','Pago','Pagamentos menos estornos, pelas datas efetivas dos movimentos, inclusive registros em revisão.'),
        ('nao_autorizado','NF ainda não autorizada','Saldo pendente das NFs da fila C.'),
        ('a_pagar','NF liberada a pagar','Saldo pendente das NFs da fila D, incluindo pagamentos parciais.'),
        ('em_revisao','NF com saldo em revisão','Saldo pendente das NFs da fila F; avaliar o contexto.'),
    )
    return [dict(key=k,label=label,help=help_text,value=stats[k]) for k,label,help_text in specs]


FINANCIAL_HOME_CARDS = (
    ('reprovados', 'BMs com pagamento reprovado pela Diretoria', 'Reprovações ainda não tratadas; saem ao reprogramar ou aprovar novamente.', 'danger', 'bm', {}),
    ('autorizados', 'BMs aprovados pela Diretoria', 'Autorizações válidas sem NF vinculada.', 'success', 'bm', {'autorizacao': 'autorizado'}),
    ('diretoria', 'BMs aguardando Diretoria', 'Aprovados operacionalmente, aguardando autorização de pagamento.', 'warning', 'bm', {}),
    ('eventos_sem_medicao', 'Eventos previstos sem medição', 'Eventos com pagamento previsto no período atual e sem BM cadastrado.', 'info', 'evento', {}),
    ('pagamento', 'NFs aguardando pagamento', 'NFs liberadas com saldo pendente, incluindo pagamentos parciais.', 'success', 'nf', {'autorizacao': 'autorizado', 'pagamento': 'pendente'}),
    ('atencao', 'Registros que exigem atenção', 'BMs e NFs para revisão do contexto e do histórico.', 'danger', 'nf', {}),
)
FINANCIAL_PANEL_SELECTIONS = {key: (title, kind) for key, title, _, _, kind, _ in FINANCIAL_HOME_CARDS} | {
    'operacional': ('BMs aguardando avaliação', 'bm'),
    'sem_nf': ('BMs autorizados sem NF', 'bm'),
}


def financial_home_cards(counts, periods):
    cards = []
    for key, title, help_text, color, kind, filters in FINANCIAL_HOME_CARDS:
        period = periods.get(key)
        params = {'selecao': key, **filters}
        if period:
            params.update(data_inicial=period[0].isoformat(), data_limite=period[1].isoformat())
        else:
            params['historico'] = 'on'
        cards.append(dict(key=key, title=title, help=help_text, color=color, kind=kind,
                          count=counts[key], period=period, url=reverse('painel_financeiro') + '?' + urlencode(params)))
    return cards


def financial_home_director_period(request, current_period):
    dates = list(CalendarioPagamento.objects.filter(data_pagamento__lt=current_period[0])
                 .order_by('data_pagamento').values_list('data_pagamento', flat=True))
    periods = [(previous + timedelta(days=1), last) for previous, last in zip(dates, dates[1:])]
    requested = request.GET.get('diretoria_ate')
    index = next((index for index, (_, last) in enumerate(periods) if last.isoformat() == requested), len(periods))
    periods.append(current_period)
    anchor = '#bms-aguardando-diretoria'
    home_url = reverse('home')
    previous_url = home_url + '?' + urlencode({'diretoria_ate': periods[index - 1][1].isoformat()}) + anchor if index else ''
    if index == len(periods) - 1:
        next_url = ''
    elif index == len(periods) - 2:
        next_url = home_url + anchor
    else:
        next_url = home_url + '?' + urlencode({'diretoria_ate': periods[index + 1][1].isoformat()}) + anchor
    return periods[index], previous_url, next_url


def build_financial_home_context(request):
    today = timezone.localdate()
    first, last, period_notice = financial_current_payment_period(today)
    current_period = (first, last)
    director_period, previous_url, next_url = financial_home_director_period(request, current_period)
    data = fq.FinancialData(request.user, {'historico': True})
    pending_director = data.awaiting_director(*director_period)
    unmeasured_events = fq.FinancialData(request.user, {'data_inicial': first, 'data_limite': last}).events_without_measurement()
    counts = data.home_counts()
    counts.update(diretoria=pending_director.count(), eventos_sem_medicao=unmeasured_events.count())
    cards = financial_home_cards(counts, {'diretoria': director_period, 'eventos_sem_medicao': current_period})
    return_url = request.get_full_path()
    lists = []
    for key in ('reprovados', 'diretoria', 'autorizados', 'eventos_sem_medicao', 'pagamento'):
        card = next(c for c in cards if c['key'] == key).copy()
        if key == 'eventos_sem_medicao':
            card['rows'] = [fq.unmeasured_event_row(event, request.user) for event in unmeasured_events[:5]]
        elif key == 'diretoria':
            card['rows'] = fq.awaiting_director_rows(fq.eager_bms(pending_director.order_by('scheduled_date', 'pk'))[:5],
                                                   request.user, return_url)
        elif card['kind'] == 'bm':
            qs = data.queries[key]
            if key == 'autorizados':
                qs = qs.order_by('-data_aprovacao_diretor', '-data_pagamento', '-pk')
            else:
                qs = qs.annotate(priority_date=Coalesce('evento__data_entrega', 'os__data_entrega', 'data_pagamento')).order_by('priority_date', 'pk')
            card['rows'] = [fq.bm_row(bm, request.user, return_url) for bm in fq.eager_bms(qs)[:5]]
            if key == 'reprovados':
                from .bm_rejections import decorate
                card['rows'] = [decorate(row) for row in card['rows']]
        else:
            card['rows'] = fq.nf_rows(fq.eager_nfs(data.queries[key]).order_by('data_pagamento', 'pk')[:5], request.user, return_url)
        lists.append(card)
    return dict(painel_titulo='Painel do Financeiro', is_financeiro=True,
        financial_home_cards=cards, financial_home_counts=counts, financial_home_lists=lists,
        director_previous_url=previous_url, director_next_url=next_url, financial_home_period_notice=period_notice)


def financial_selection_context(request, data, key):
    title, kind = FINANCIAL_PANEL_SELECTIONS[key]
    if key == 'atencao':
        kind = request.GET.get('registro', 'nf')
    if kind == 'evento':
        page = Paginator(data.events_without_measurement(), 20).get_page(request.GET.get('page'))
        rows = [fq.unmeasured_event_row(event, request.user) for event in page]
    else:
        scheduled = key == 'diretoria' and not data.filters.get('historico')
        if scheduled:
            qs = data.awaiting_director(data.filters['data_inicial'], data.filters['data_limite']).order_by('scheduled_date', 'pk')
        else:
            qs = data.queries['atencao_' + kind if key == 'atencao' else key].order_by('-data_pagamento', '-pk')
        page = Paginator(fq.eager_bms(qs) if kind == 'bm' else fq.eager_nfs(qs), 20).get_page(request.GET.get('page'))
        return_url = request.get_full_path()
        if scheduled:
            rows = fq.awaiting_director_rows(page, request.user, return_url)
        elif kind == 'bm':
            rows = [fq.bm_row(b, request.user, return_url) for b in page]
        else:
            rows = fq.nf_rows(page, request.user, return_url)
    if key == 'reprovados':
        from .bm_rejections import decorate
        rows = [decorate(row) for row in rows]
    params = request.GET.copy(); params.pop('page', None)
    bm_params = params.copy(); bm_params['registro'] = 'bm'
    nf_params = params.copy(); nf_params['registro'] = 'nf'
    return dict(key=key, title=title, kind=kind, rows=rows, page_obj=page, pagination_query=params.urlencode(),
        bm_url='?' + bm_params.urlencode(), nf_url='?' + nf_params.urlencode())


@login_required
@require_safe
def opcoes_filtros_financeiros(request):
    if not fq.can_view_exclusive_financial_panel(request.user):
        return JsonResponse({'error': 'Esta página é exclusiva do grupo Financeiro.'}, status=403)
    names = ('lider_contrato', 'coordenador', 'fornecedor', 'projeto', 'contrato')
    params = {name: request.GET[name] for name in names if name in request.GET}
    params['historico'] = 'on'
    form = FiltroFinanceiroForm(params, user=request.user, dynamic_choices=True)
    if not form.is_valid():
        return JsonResponse({'error': 'Revise a combinação dos filtros selecionados.', 'errors': form.errors}, status=400)
    options = {}
    for name in ('fornecedor', 'projeto', 'contrato'):
        field = form.fields[name]
        options[name] = [{'value': str(obj.pk), 'label': field.label_from_instance(obj)} for obj in field.queryset]
    return JsonResponse({'options': options})


@login_required
@require_safe
def painel_financeiro(request):
    if not fq.can_view_exclusive_financial_panel(request.user):
        return HttpResponse('Esta página é exclusiva do grupo Financeiro.', status=403)
    selection = request.GET.get('selecao', '')
    if selection and selection not in FINANCIAL_PANEL_SELECTIONS:
        return HttpResponse('Seleção financeira inválida.', status=400)
    if selection == 'atencao' and request.GET.get('registro', 'nf') not in {'bm', 'nf'}:
        return HttpResponse('Tipo de registro inválido.', status=400)
    return render(request, 'financeiro/painel.html', build_financial_dashboard_context(request))


def build_financial_dashboard_context(request):
    form = financial_filter_form(request, current_payment_period=True)
    context = {'financial_form':form, 'financial_queues':[], 'is_financeiro':True,
        'financial_selection_key': request.GET.get('selecao', ''), 'financial_record_kind': request.GET.get('registro', 'nf')}
    if not form.is_valid():
        return context
    data = fq.FinancialData(request.user, form.cleaned_data)
    from .bm_rejections import decorate as rejection_row
    rejection_query = data.queries['reprovados']
    rejection_params = form.data.copy()
    rejection_params['historico'] = 'on'
    rejection_params['selecao'] = 'reprovados'
    rejection_params.pop('page', None)
    context['financial_rejected_card'] = dict(count=rejection_query.count(),
        rows=[rejection_row(fq.bm_row(bm, request.user, request.get_full_path()))
              for bm in fq.eager_bms(rejection_query.order_by('-data_aprovacao_diretor','-pk'))[:5]],
        url=reverse('painel_financeiro') + '?' + rejection_params.urlencode())
    stats = data.indicators()
    queues = financial_page_links(request, form.data)
    for queue in queues:
        key = queue['key']
        queue['count'] = stats[key + '_count']
        if key == 'atencao':
            queue['rows'] = [fq.bm_row(b,request.user,request.get_full_path()) for b in fq.eager_bms(data.queries['atencao_bm']).order_by('-data_pagamento','-pk')[:3]]
            queue['rows'] += fq.nf_rows(fq.eager_nfs(data.queries['atencao_nf']).order_by('-data_pagamento','-pk')[:3],request.user,request.get_full_path())
        elif queue['kind'] == 'bm':
            qs = data.queries[key].annotate(priority_date=Coalesce('evento__data_entrega','os__data_entrega','data_pagamento')).order_by('priority_date','pk')
            queue['rows'] = [fq.bm_row(b,request.user,request.get_full_path()) for b in fq.eager_bms(qs)[:5]]
        else:
            queue['rows'] = fq.nf_rows(fq.eager_nfs(data.queries[key]).order_by('-data_pagamento','-pk')[:5],request.user,request.get_full_path())
    context.update(financial_queues=queues, financial_stats=stats, financial_kpis=financial_kpi_cards(stats),
        financial_period=financial_period_label(form), financial_chart=nf_monthly_chart(fq.monthly_paid_series(data.nfs_scope,None if form.cleaned_data.get('historico') else form.cleaned_data.get('data_inicial'),None if form.cleaned_data.get('historico') else form.cleaned_data.get('data_limite'))),
        financial_forecast_url=financial_forecast_url(form))
    if context['financial_selection_key']:
        context['financial_selection'] = financial_selection_context(request, data, context['financial_selection_key'])
        context['financial_selection'].update(bm_count=stats['atencao_bm_count'], nf_count=stats['atencao_nf_count'])
    return context


@login_required
@require_safe
def pendencias_financeiras(request):
    if not fq.can_view_financial_panel(request.user):
        return HttpResponse('Acesso restrito aos perfis com consulta financeira global.',status=403)
    form = financial_filter_form(request)
    queues = financial_page_links(request)
    key = request.GET.get('fila','pagamento')
    queue = next((q for q in queues if q['key']==key),None)
    kind = request.GET.get('registro','nf') if key=='atencao' else (queue['kind'] if queue else '')
    if not queue or kind not in ('bm','nf'):
        return HttpResponse('Fila financeira inválida.',status=400)
    context = dict(financial_form=form,financial_queues=queues,queue=queue,rows=[],record_kind=kind)
    if form.is_valid():
        data = fq.FinancialData(request.user,form.cleaned_data)
        stats = data.indicators()
        for q in queues: q['count'] = stats[q['key']+'_count']
        qs = data.queries[key+'_'+kind if key=='atencao' else key].order_by('-data_pagamento','-pk')
        page = Paginator(fq.eager_bms(qs) if kind=='bm' else fq.eager_nfs(qs),20).get_page(request.GET.get('page'))
        rows = [fq.bm_row(b,request.user,request.get_full_path()) for b in page] if kind=='bm' else fq.nf_rows(page,request.user,request.get_full_path())
        params = request.GET.copy(); params.pop('page',None)
        bm_params=params.copy(); bm_params['registro']='bm'
        nf_params=params.copy(); nf_params['registro']='nf'
        context.update(rows=rows,page_obj=page,pagination_query=params.urlencode(),financial_stats=stats,
            financial_period=financial_period_label(form),financial_forecast_url=financial_forecast_url(form),
            attention_bm_url='?'+bm_params.urlencode(),attention_nf_url='?'+nf_params.urlencode())
    return render(request,'financeiro/pendencias.html',context)


@login_required
@require_safe
def detalhe_bm_financeiro(request,bm_id):
    from .bm_cycle_views import info as cycle_info
    bm = get_object_or_404(fq.eager_bms(fq.financial_bms()),pk=bm_id)
    if not (can_view_object(request.user,bm) and can_access_document(request.user,bm)):
        raise Http404
    qs = fq.eager_nfs(NF.objects.filter(bm=bm)).order_by('-data_pagamento','-pk')
    if not fq.can_view_financial_panel(request.user):
        if not bm.contrato_financeiro: raise Http404
        qs=qs.filter(evento_id=bm.evento_id,os_id=bm.os_id,contrato_id=bm.contrato_financeiro.pk)
        qs=qs.filter(pk__in=[nf.pk for nf in qs if can_view_object(request.user,nf) and can_access_document(request.user,nf)])
    from .bm_payment_views import prepare_payment_rows
    prepare_payment_rows([bm],request.user)
    reconciliation=fr.bm_totals(bm,qs)
    page=Paginator(qs,20).get_page(request.GET.get('page'))
    back=approval_return_url(request,reverse('home'))
    params=request.GET.copy(); params.pop('page',None)
    return render(request,'financeiro/detalhe_bm.html',dict(row=fq.bm_row(bm,request.user),
        rows=fq.nf_rows(page,request.user,request.get_full_path()),page_obj=page,pagination_query=params.urlencode(),
        shared_participations=[fq.bm_row(other,request.user) for other in fq.eager_bms(fq.financial_bms().filter(arquivo_bm=bm.arquivo_bm.name).exclude(pk=bm.pk))[:10]] if bm.arquivo_bm and fq.can_view_financial_panel(request.user) else [],
        reconciliation=reconciliation, return_url=back,can_delete=request.user.grupo in {'financeiro','suprimento'} and not NF.objects.filter(bm=bm).exists(),
        bm_history=RegistroAuditoria.objects.filter(content_type=ContentType.objects.get_for_model(BM),object_id=bm.pk).select_related('usuario').order_by('-data_hora','-pk')[:20] if fq.can_view_financial_panel(request.user) else [],
        can_approve_pagamento=user_can_approve_bm_payment(request.user,bm),
        ciclo=cycle_info(bm,request.user,history=True),
        shared_can_decide=bool(bm_approvals.pending_sides(request.user,bm)),
        delete_url=reverse('deletar_bm',args=[bm.pk])))


@login_required
@require_safe
def detalhe_nf(request,nf_id):
    nf=get_object_or_404(fq.eager_nfs(NF.objects.all()),pk=nf_id)
    if not (can_view_object(request.user,nf) and can_access_document(request.user,nf)):
        raise Http404
    if nf.bm_id and not (can_view_object(request.user,nf.bm) and can_access_document(request.user,nf.bm)):
        raise Http404
    row=fq.nf_rows([nf],request.user)[0]
    from . import payment_queries as pq
    movements=nf.movimentos.select_related('registrado_por','programacao','referencia_estorno').annotate(reverted_cents=Coalesce(Sum('estornos__centavos'),0)).order_by('-registrado_em','-pk')
    return render(request,'financeiro/detalhe_nf.html',dict(row=row,
        ledger_state=pq.financial_state(nf),movements=list(movements[:50]),movement_count=movements.count(),
        agreements=list(nf.reprogramacoes.select_related('registrado_por','programacao').order_by('-pk')[:50]),
        schedule_history=list(nf.programacoes.select_related('registrado_por','acordo').order_by('-pk')[:50]),
        can_operate=request.user.grupo in {'financeiro','suprimento'} and not nf.cancelada_em and nf.saldo_pendente>0,
        can_reverse=request.user.grupo=='suprimento',
        history_rows=fr.audit_rows(RegistroAuditoria.objects.filter(content_type=ContentType.objects.get_for_model(NF),object_id=nf.pk,operacao_financeira__isnull=False).select_related('usuario').order_by('-data_hora','-pk')[:20],request.user),
        legacy_history=RegistroAuditoria.objects.filter(content_type=ContentType.objects.get_for_model(NF),object_id=nf.pk,operacao_financeira__isnull=True).select_related('usuario').order_by('-data_hora','-pk')[:20] if fq.can_view_financial_panel(request.user) else [],
        diagnostic_reasons=fr.nf_diagnostic_reasons(nf),
        duplicates=fr.possible_duplicates(nf)[:10] if fq.can_view_financial_panel(request.user) else [],
        history_url=reverse('historico_financeiro')+'?'+urlencode({'nf_id':nf.pk}) if fq.can_view_financial_panel(request.user) else '',
        bm_row=fq.bm_row(nf.bm,request.user) if row['bm_url'] else None,
        return_url=approval_return_url(request,reverse('home')),is_financeiro=request.user.grupo=='financeiro'))


def conference_data(request):
    params=request.GET.copy()
    if not any(params.get(key) for key in ('data_inicial','data_limite','historico')):
        params['historico']='on'
    form=FiltroFinanceiroForm(params,user=request.user)
    return form,fq.FinancialData(request.user,form.cleaned_data) if form.is_valid() else None


@login_required
@require_safe
def conferencia_financeira(request):
    if not fq.can_view_financial_panel(request.user): return HttpResponse('Acesso restrito.',status=403)
    form,data=conference_data(request)
    kind=request.GET.get('visao','bm')
    if kind not in {'bm','nf','evento','os'}: return HttpResponse('Visão inválida.',status=400)
    context=dict(financial_form=form,kind=kind,conference_kind=kind,rows=[])
    if data:
        params=request.GET.copy(); params.pop('page',None)
        context.update(financial_period=financial_period_label(form),pagination_query=params.urlencode())
        if kind=='bm':
            qs=fq.eager_bms(fr.with_bm_totals(data.bms)).order_by('-data_pagamento','-pk')
            page=Paginator(qs,20).get_page(request.GET.get('page'))
            context['rows']=[fr.bm_reconciliation_row(b,request.user,request.get_full_path()) for b in page]
        elif kind=='nf':
            page=Paginator(fq.eager_nfs(fr.diagnostic_nfs(data.nfs)).order_by('-data_pagamento','-pk'),20).get_page(request.GET.get('page'))
            context['rows']=fq.nf_rows(page,request.user,request.get_full_path())
            for row in context['rows']: row['reasons']=fr.nf_diagnostic_reasons(row['record'])
        else:
            qs=fr.filtered_legacy_origins(data,kind).select_related('contrato_terceiro' if kind=='evento' else 'contrato').order_by('-pk')
            page=Paginator(qs,20).get_page(request.GET.get('page'))
            context['origins']=[dict(record=o,url=reverse('detalhes_entrega' if kind=='evento' else 'detalhes_os',args=[o.pk])) for o in page]
        context['page_obj']=page
        if form.cleaned_data.get('contrato'):
            contract=form.cleaned_data['contrato']
            stats=fq.FinancialData(request.user,{'historico':True,'contrato':contract}).indicators()
            position=fr.contract_position(contract,stats,fr.contract_reference(contract))
            context.update(contract=contract,contract_stats=position['stats'],contract_value=position['reference'],contract_alerts=position['alerts'])
    return render(request,'financeiro/conferencia.html',context)


@login_required
@require_safe
def exportar_conferencia_financeira(request):
    if not fq.can_view_financial_panel(request.user): return HttpResponse('Acesso restrito.',status=403)
    form,data=conference_data(request)
    if not data: return HttpResponse('Revise os filtros.',status=400)
    workbook=Workbook(write_only=True); sheet=workbook.create_sheet('Conferência por BM')
    sheet.append(['Participação ID','BM','Contrato financeiro','Fornecedor','Projeto','Medido','Faturado','Pago','Medido menos faturado','Faturado não pago'])
    def safe(value):
        if isinstance(value,str) and value.lstrip().startswith(('=','+','-','@')): return "'"+value
        return value
    qs=fq.eager_bms(fr.with_bm_totals(data.bms)).order_by('pk')
    if qs.count()>10000: return HttpResponse('Refine os filtros para exportar até 10.000 participações.',status=400)
    for bm in qs.iterator(chunk_size=200):
        contract=bm.contrato_financeiro
        sheet.append([safe(x) for x in [bm.pk,bm.numero_bm,contract.num_contrato if contract else '',
            contract.empresa_terceira.nome if contract else '',(bm.os.cod_projeto if bm.os_id else contract.cod_projeto if contract else None).cod_projeto if (bm.os.cod_projeto if bm.os_id else contract.cod_projeto if contract else None) else '',
            bm.valor_pago,bm.nf_billed,bm.nf_paid,bm.valor_pago-bm.nf_billed,bm.nf_billed-bm.nf_paid]])
    output=BytesIO(); workbook.save(output)
    response=HttpResponse(output.getvalue(),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition']='attachment; filename="conferencia_financeira.xlsx"'
    response['Cache-Control']='private, no-store'
    return response


@login_required
@require_safe
def historico_financeiro(request):
    if not fq.can_view_financial_panel(request.user): return HttpResponse('Acesso restrito.',status=403)
    qs=RegistroAuditoria.objects.filter(content_type=ContentType.objects.get_for_model(NF),operacao_financeira__isnull=False).select_related('usuario')
    for key in ('nf_id','contrato'):
        if request.GET.get(key):
            try: value=int(request.GET[key]); assert 0<value<2**63
            except (ValueError,AssertionError): return HttpResponse('Identificação inválida.',status=400)
            qs=qs.filter(object_id=value) if key=='nf_id' else qs.filter(Q(estado_anterior__contrato_id=value)|Q(estado_posterior__contrato_id=value))
    if request.GET.get('operacao'):
        if request.GET['operacao'] not in {'criacao','alteracao','pagamento','correcao_paga','desmarcacao','exclusao','liquidacao','estorno','programacao','reprogramacao','cancelamento'}: return HttpResponse('Operação inválida.',status=400)
        qs=qs.filter(operacao_financeira=request.GET['operacao'])
    for key,lookup in (('data_inicial','data_hora__date__gte'),('data_limite','data_hora__date__lte')):
        if request.GET.get(key):
            try: value=date.fromisoformat(request.GET[key])
            except ValueError: return HttpResponse('Data inválida.',status=400)
            qs=qs.filter(**{lookup:value})
    page=Paginator(qs.order_by('-data_hora','-pk'),20).get_page(request.GET.get('page'))
    params=request.GET.copy(); params.pop('page',None)
    return render(request,'financeiro/historico.html',dict(history_rows=fr.audit_rows(page,request.user),page_obj=page,pagination_query=params.urlencode()))


@login_required
@require_safe
def documento_historico_nf(request,event_id,side,field):
    from pathlib import PurePosixPath
    from django.http import FileResponse
    event=get_object_or_404(RegistroAuditoria,pk=event_id,content_type=ContentType.objects.get_for_model(NF),operacao_financeira__isnull=False)
    if not fr.can_view_audit(request.user,event) or side not in {'anterior','posterior'} or field not in {'arquivo_nf','comprovante_pagamento','documento_acordo'}: raise Http404
    state=event.estado_anterior if side=='anterior' else event.estado_posterior
    name=(state or {}).get(field)
    if not name or PurePosixPath(name).is_absolute() or '..' in PurePosixPath(name).parts or '\\' in name: raise Http404
    from .models import ReprogramacaoPagamento
    storage=ReprogramacaoPagamento._meta.get_field('documento').storage if field=='documento_acordo' else NF._meta.get_field(field).storage
    try: handle=storage.open(name,'rb')
    except (OSError,ValueError): raise Http404 from None
    response=FileResponse(handle,as_attachment=True,filename=PurePosixPath(name).name)
    response['X-Content-Type-Options']='nosniff'; response['Cache-Control']='private, no-store'
    return response
