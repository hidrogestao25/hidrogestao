"""Torna reversível por configuração a dispensa operacional da carga histórica.

Mantém autorização da Diretoria, origem, saldo, autoria e imutabilidade.
Altera somente os predicados operacionais dos gatilhos existentes.
"""
import re
from django.db import migrations


PAYMENT_TRIGGERS = ('hidro_nf_authorized_insert', 'hidro_nf_authorized_update', 'hidro_pagamento_validate')
DUAL_TRIGGERS = ('hidro_pagamento_dual_bm', 'hidro_bm_dual_director')
OPERATIONAL = r"\(b.status_coordenador='aprovado' OR b.status_gerente='aprovado'\)\s+AND b.status_coordenador!='reprovado' AND b.status_gerente!='reprovado'"
PREFIX = 'hidro_exigir_aprovacao_operacional()=0 OR ('


def change(editor, reverse=False):
    if editor.connection.vendor != 'sqlite':
        raise RuntimeError('Homologue a política operacional neste motor antes de migrar.')
    replacements = []
    with editor.connection.cursor() as cursor:
        for name in PAYMENT_TRIGGERS + DUAL_TRIGGERS:
            row = cursor.execute('SELECT sql FROM sqlite_master WHERE type=\'trigger\' AND name=%s', [name]).fetchone()
            if not row:
                raise RuntimeError(f'Gatilho financeiro ausente: {name}')
            sql = row[0]
            if name in PAYMENT_TRIGGERS:
                pattern = r'\(' + re.escape(PREFIX) + '(' + OPERATIONAL + r')\)\)' if reverse else OPERATIONAL
                replacement = (lambda match: match.group(1)) if reverse else (lambda match: '(' + PREFIX + match.group(0) + '))')
                updated, count = re.subn(pattern, replacement, sql)
            else:
                old, new = 'WHEN ', 'WHEN hidro_exigir_aprovacao_operacional()=1 AND '
                if reverse:
                    old, new = new, old
                count = sql.count(old)
                updated = sql.replace(old, new, 1)
            if count != 1:
                raise RuntimeError(f'DDL inesperada para {name}: {count} predicados; nenhuma alteração aceita.')
            replacements.append((name, updated))
    for name, sql in replacements:
        editor.execute(f'DROP TRIGGER {name}')
        editor.execute(sql)


def forwards(apps, editor):
    change(editor)


def backwards(apps, editor):
    change(editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [('gestao_contratos', '0130_justificativa_pagamento_bm')]
    operations = [migrations.RunPython(forwards, backwards)]
