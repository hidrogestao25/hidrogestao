"""Reprovações ainda não tratadas por reprogramação ou nova aprovação."""
from datetime import timezone as datetime_timezone
from django.db.models import F, Func, BooleanField, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import bm_cycles as cycles


def current_rejection(db, bm_id):
    bm = cycles.row(db, 'SELECT aprovacao_pagamento,data_aprovacao_diretor,justificativa_reprovacao_diretor FROM gestao_contratos_bm WHERE id=?', (bm_id,))
    if not bm:
        return None
    decision = None
    latest_rescheduling = None
    has_cycles = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gestao_contratos_ciclopagamentobm'").fetchone()
    has_revisions = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gestao_contratos_revisaodiretoriaciclobm'").fetchone()
    current = cycles.head(db, bm_id) if has_cycles else None
    while current:
        if latest_rescheduling is None and current['tipo'] == 'reprogramacao':
            latest_rescheduling = current
        if decision is None:
            revision = cycles.row(db, 'SELECT * FROM gestao_contratos_revisaodiretoriaciclobm WHERE ciclo_id=? ORDER BY id DESC LIMIT 1', (current['id'],)) if has_revisions else None
            decision = revision or cycles.row(db, "SELECT * FROM gestao_contratos_decisaociclobm WHERE ciclo_id=? AND etapa='diretoria'", (current['id'],))
        if decision is not None and latest_rescheduling is not None:
            break
        current = cycles.row(db, 'SELECT * FROM gestao_contratos_ciclopagamentobm WHERE id=?', (current['anterior_id'],)) if current['anterior_id'] else None
    original_is_newer = bm['data_aprovacao_diretor'] and (not decision or bm['data_aprovacao_diretor'] > decision['registrado_em'])
    if decision and not original_is_newer:
        if decision['situacao'] != 'reprovado':
            return None
        if latest_rescheduling and decision['ciclo_id'] < latest_rescheduling['id']:
            return None
        return dict(reason=decision['justificativa'], date=decision['registrado_em'], cycle_id=decision['ciclo_id'])
    if bm['aprovacao_pagamento'] != 'reprovado':
        return None
    if latest_rescheduling and (not bm['data_aprovacao_diretor'] or bm['data_aprovacao_diretor'] <= latest_rescheduling['registrado_em']):
        return None
    return dict(reason=bm['justificativa_reprovacao_diretor'] or '', date=bm['data_aprovacao_diretor'], cycle_id=None)


def pending_query(prefix=''):
    return Q(Func(F(prefix+'pk'), function='hidro_bm_rejection_pending', output_field=BooleanField()))


def decorate(row):
    info = current_rejection(cycles.raw_connection(), row['id'])
    if info and info['date']:
        date = parse_datetime(info['date'])
        info['date'] = timezone.make_aware(date, datetime_timezone.utc) if date and timezone.is_naive(date) else date
    row['rejection'] = info
    if info:
        row['director'] = 'Reprovado'
        if info['reason']:
            row['reasons'] = [*row.get('reasons', []), 'Justificativa da Diretoria: ' + info['reason']]
    return row
