"""Política temporária para a carga histórica, sem alterar decisões dos BMs."""
from django.conf import settings


def requires_operational_approval():
    return bool(getattr(settings, 'FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL', True))


def requires_director_approval():
    return bool(getattr(settings, 'FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA', True))


def requires_renewal_on_rescheduling():
    return bool(getattr(settings, 'FINANCEIRO_RENOVAR_APROVACOES_REPROGRAMACAO', True))


def allows_early_rescheduling():
    return bool(getattr(settings, 'FINANCEIRO_PERMITIR_REPROGRAMACAO_ANTECIPADA', False))


def director_requirement_met(bm):
    return bool(bm and (not requires_director_approval() or bm.aprovacao_pagamento == 'aprovado'))


def operational_requirement_met(bm):
    from .permissions import bm_has_valid_operational_approval
    return bool(bm and (not requires_operational_approval() or bm_has_valid_operational_approval(bm)))
