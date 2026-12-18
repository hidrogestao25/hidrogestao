from django.db import migrations, models


TABLE = 'gestao_contratos_nf'
FIELD = 'valor_pago_liquido'
GROSS_CHANGED = 'OLD.valor_pago IS NOT NEW.valor_pago'
NET_CHANGED = f' OR OLD.{FIELD} IS NOT NEW.{FIELD}'
TRIGGER_CHANGES = {
    'hidro_nf_paid_reason': [(GROSS_CHANGED, GROSS_CHANGED + NET_CHANGED, 4)],
    'hidro_nf_audit_insert': [("'valor_pago',NEW.valor_pago", f"'valor_pago',NEW.valor_pago,'{FIELD}',NEW.{FIELD}", 1)],
    'hidro_nf_audit_update': [
        (GROSS_CHANGED, GROSS_CHANGED + NET_CHANGED, 1),
        ("'valor_pago',OLD.valor_pago", f"'valor_pago',OLD.valor_pago,'{FIELD}',OLD.{FIELD}", 1),
        ("'valor_pago',NEW.valor_pago", f"'valor_pago',NEW.valor_pago,'{FIELD}',NEW.{FIELD}", 1),
    ],
    'hidro_nf_audit_delete': [("'valor_pago',OLD.valor_pago", f"'valor_pago',OLD.valor_pago,'{FIELD}',OLD.{FIELD}", 1)],
}


def replace_triggers(editor, *, reverse=False):
    with editor.connection.cursor() as cursor:
        triggers = cursor.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name=%s ORDER BY rowid", [TABLE],
        ).fetchall()
    if not TRIGGER_CHANGES.keys() <= {name for name, _ in triggers}:
        raise RuntimeError('A trilha de NF está incompleta. Confira as migrações aplicadas.')

    definitions = []
    for name, sql in triggers:
        for before, after, count in TRIGGER_CHANGES.get(name, ()):
            if reverse:
                before, after = after, before
            if sql.count(before) != count:
                raise RuntimeError(f'Definição inesperada do gatilho {name}. Confira o esquema de origem.')
            sql = sql.replace(before, after)
        definitions.append(sql)

    # A ordem relativa de criação preserva a sequência usada no ledger legado.
    for name, _ in triggers:
        editor.execute(f'DROP TRIGGER {editor.quote_name(name)}')
    for sql in definitions:
        editor.execute(sql)


def forwards(apps, editor):
    if editor.connection.vendor != 'sqlite':
        raise RuntimeError('A trilha de NF requer a migração equivalente para este banco.')
    # ALTER nativo preserva índices, FKs e gatilhos que referenciam a tabela.
    editor.execute(f'''ALTER TABLE {TABLE} ADD COLUMN {FIELD} decimal
        CHECK ({FIELD} IS NULL OR (
            typeof({FIELD}) IN ('integer', 'real') AND {FIELD} >= 0
            AND {FIELD} <= valor_pago AND {FIELD} <= 9999999999.99
            AND {FIELD} = round({FIELD}, 2)
        ))''')
    replace_triggers(editor)


def backwards(apps, editor):
    replace_triggers(editor, reverse=True)
    editor.execute(f'ALTER TABLE {TABLE} DROP COLUMN {FIELD}')


class Migration(migrations.Migration):
    dependencies = [('gestao_contratos', '0133_revisoes_diretoria_bm')]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunPython(forwards, backwards)],
            state_operations=[
                migrations.AlterField(
                    model_name='nf', name='valor_pago',
                    field=models.DecimalField(
                        'Valor pago bruto', max_digits=12, decimal_places=2, default=0,
                        help_text='Informe o valor total bruto da Nota Fiscal, antes das retenções e deduções. '
                                  'Este valor será utilizado nos cálculos financeiros do sistema.',
                    ),
                ),
                migrations.AddField(
                    model_name='nf', name=FIELD,
                    field=models.DecimalField(
                        'Valor pago líquido', max_digits=12, decimal_places=2, null=True, blank=True,
                        help_text='Informe o valor líquido da Nota Fiscal, após as retenções e deduções aplicáveis. '
                                  'Este campo possui caráter informativo e não interfere nos cálculos financeiros do sistema.',
                    ),
                ),
            ],
        ),
    ]
