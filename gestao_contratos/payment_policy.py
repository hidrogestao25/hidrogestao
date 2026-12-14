"""Política temporária para a carga histórica, sem alterar decisões dos BMs."""
from django.conf import settings


def requires_operational_approval():
    return bool(getattr(settings, 'FINANCEIRO_EXIGIR_APROVACAO_OPERACIONAL', True))


def requires_director_approval():
    return bool(getattr(settings, 'FINANCEIRO_EXIGIR_APROVACAO_DIRETORIA', True))


def director_requirement_met(bm):
    return bool(bm and (not requires_director_approval() or bm.aprovacao_pagamento == 'aprovado'))


def operational_requirement_met(bm):
    from .permissions import bm_has_valid_operational_approval
    return bool(bm and (not requires_operational_approval() or bm_has_valid_operational_approval(bm)))
