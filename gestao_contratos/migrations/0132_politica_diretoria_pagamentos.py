"""Dispensa da Diretoria configurável; preserva origem, saldo e autoria."""
from django.db import migrations

TRIGGERS = ('hidro_nf_authorized_insert', 'hidro_nf_authorized_update', 'hidro_pagamento_validate')
ORIGINAL = "b.aprovacao_pagamento='aprovado'"
CONFIGURABLE = "(hidro_exigir_aprovacao_diretoria()=0 OR b.aprovacao_pagamento='aprovado')"


def change(editor, reverse=False):
    if editor.connection.vendor != 'sqlite':
        raise RuntimeError('Homologue a dispensa de aprovação da Diretoria neste motor antes de migrar.')
    old, new = (CONFIGURABLE, ORIGINAL) if reverse else (ORIGINAL, CONFIGURABLE)
    replacements = []
    with editor.connection.cursor() as cursor:
        for name in TRIGGERS:
            row = cursor.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=%s", [name]).fetchone()
            if not row or row[0].count(old) != 1 or (not reverse and CONFIGURABLE in row[0]):
                raise RuntimeError(f'DDL inesperada para {name}; nenhuma alteração aceita.')
            replacements.append((name, row[0].replace(old, new, 1)))
    for name, sql in replacements:
        editor.execute(f'DROP TRIGGER {name}')
        editor.execute(sql)


def forwards(apps, editor):
    change(editor)


def backwards(apps, editor):
    change(editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [('gestao_contratos', '0131_politica_operacional_pagamentos')]
    operations = [migrations.RunPython(forwards, backwards)]
