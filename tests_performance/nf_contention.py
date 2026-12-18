"""Repetições isoladas de cadastro concorrente, com validação de estados e arquivos."""
import argparse
from datetime import date
from decimal import Decimal
import json

from .concurrency import PDF, paired
from .http_client import Client, hidden
from .integrity import save, snapshot
from .run import prepare, servers
from .sandbox import configure, run_directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root')
    parser.add_argument('tag')
    parser.add_argument('--journal', choices=('DELETE', 'WAL'), required=True)
    parser.add_argument('--repeat', type=int, default=30)
    opts = parser.parse_args()
    if opts.repeat < 1 or not opts.tag.replace('-', '').isalnum():
        parser.error('Informe repetição positiva e etiqueta alfanumérica.')
    root = run_directory(opts.root)
    box, database, _ = prepare(root, 384, opts.tag, opts.journal)
    configure(root, database)
    import django
    django.setup()
    from django.db import connections
    from gestao_contratos import models as m
    from gestao_contratos.tests import BaseUserTestCase

    helper = BaseUserTestCase()
    finance = list(m.User.objects.filter(grupo='financeiro').order_by('pk')[:2])
    contract = m.ContratoTerceiros.objects.filter(guarda_chuva=True).first()
    other = m.ContratoTerceiros.objects.filter(guarda_chuva=True).exclude(empresa_terceira=contract.empresa_terceira).first()
    event = m.Evento.objects.filter(contrato_terceiro=contract).first()
    if event is None:
        event = helper.create_event(contrato=contract, empresa_terceira=contract.empresa_terceira)
    order_a = helper.create_os(contrato=contract, titulo='NF simultânea A')
    order_b = helper.create_os(contrato=contract, titulo='NF simultânea B')
    project = m.Contrato.objects.exclude(pk=contract.cod_projeto_id).first()
    order_b.cod_projeto = project
    order_b.coordenador = project.coordenador
    order_b.lider_contrato = project.lider_contrato
    order_b.save(update_fields=['cod_projeto', 'coordenador', 'lider_contrato'])
    order_c = helper.create_os(contrato=other, titulo='NF simultânea C')
    connections.close_all()
    before = snapshot(database)
    fixed = date(2026, 11, 18)
    rows = []
    next_bm = 200000

    def bm(origin):
        nonlocal next_bm
        next_bm += 1
        relations = {'evento': origin, 'contrato': origin.contrato_terceiro} if isinstance(origin, m.Evento) else {
            'os': origin, 'contrato': origin.contrato}
        return m.BM.objects.create(**relations, numero_bm=next_bm, parcela_paga=1,
            valor_pago=Decimal('100.00'), data_pagamento=fixed, status_gerente='aprovado', aprovacao_pagamento='aprovado')

    def action(client, participation, number):
        url = (f'/evento/{participation.evento_id}/cadastrar-nf/' if participation.evento_id else
               f'/os/{participation.os_id}/cadastrar-nf/')
        ready, content = client.request('nf-form', url, params={'bm': participation.pk}, capture=True)
        token = hidden(content, 'submission_token')
        if ready['status'] != 200 or not token:
            raise RuntimeError(f'Formulário indisponível ({ready["status"]})')
        fields = {'bm': participation.pk, 'numero_nf': number, 'serie': 'PC', 'tipo_documento': 'nf',
                  'data_emissao': fixed.isoformat(), 'valor_pago': '30,00', 'valor_pago_liquido': '26,00',
                  'parcela_paga': 1, 'data_pagamento': fixed.isoformat(), 'submission_token': token}

        def submit():
            record, body = client.request('nf-create', url, post=fields, kind='status', business='write',
                multipart=[('arquivo_nf', 'nf-sintetica.pdf', PDF)], allow=(400, 409))
            if 'json' in record.get('content_type', ''):
                record['success'] = bool(json.loads(body).get('success'))
            return record
        return submit

    def verify(participation, number):
        invoices = list(m.NF.objects.filter(bm=participation, numero_nf=number))
        valid = len(invoices) == 1 and all(
            nf.contrato_id == participation.contrato_financeiro.pk and
            nf.evento_id == participation.evento_id and nf.os_id == participation.os_id and
            nf.valor_pago == Decimal('30.00') and nf.valor_pago_liquido == Decimal('26.00') and
            not nf.movimentos.exists() and nf.arquivo_nf and nf.arquivo_nf.storage.exists(nf.arquivo_nf.name)
            for nf in invoices)
        return valid, [nf.pk for nf in invoices], [nf.arquivo_nf.name for nf in invoices]

    with servers(root, box, database, 6, 2, 5, False, 'auto') as configs:
        clients = [Client(config['port'], 'financeiro') for config in configs]
        try:
            for client, user in zip(clients, finance):
                if client.login(user.username)[-1]['outcome'] != 'ok':
                    raise RuntimeError('Falha na autenticação sintética.')
            for index in range(opts.repeat):
                same = bm(event if index % 2 == 0 else order_a)
                number = f'SAME-{index}'
                cases = [('mesma-identidade', [(same, number), (same, number)])]
                independent_origins = [(order_a, order_b), (order_a, order_c), (event, event)]
                origins = independent_origins[index % len(independent_origins)]
                cases.append(('independentes', [(bm(origin), f'IND-{index}-{i}') for i, origin in enumerate(origins)]))
                for scenario, items in cases:
                    initial = paired([action(client, *item) for client, item in zip(clients, items)])
                    recovered = []
                    if scenario == 'independentes':
                        for client, item, response in zip(clients, items, initial):
                            if response.get('status') == 409 and not m.NF.objects.filter(bm=item[0], numero_nf=item[1]).exists():
                                recovered.append(action(client, *item)())
                    checks = [verify(*item) for item in dict.fromkeys(items)]
                    accepted = sum(response.get('success', False) for response in [*initial, *recovered])
                    valid_http = not any(response.get('status') is None or response.get('status', 500) >= 500
                                         for response in [*initial, *recovered])
                    if scenario == 'mesma-identidade':
                        valid_http = valid_http and sorted(response.get('status') for response in initial) == [200, 409]
                    else:
                        valid_http = valid_http and all(response.get('success') or response.get('status') == 409
                                                       for response in initial)
                    files = [path for _, _, paths in checks for path in paths]
                    passed = valid_http and accepted == len(checks) and all(check[0] for check in checks) and len(files) == len(set(files))
                    row = {'scenario': scenario, 'iteration': index+1, 'passed': passed,
                           'initial': initial, 'recovered': recovered, 'checks': checks,
                           'bm_ids': [item[0].pk for item in items]}
                    rows.append(row)
                    save(box/'results.json', rows)
                    print(scenario, index+1, passed, flush=True)
        finally:
            for client in clients:
                client.close()
    connections.close_all()
    after = snapshot(database)
    report = {'journal': opts.journal, 'repeat': opts.repeat, 'attempts': len(rows),
              'approved': sum(row['passed'] for row in rows), 'technical_failures': sum(
                  response.get('status') is None or response.get('status', 0) >= 500
                  for row in rows for response in [*row['initial'], *row['recovered']]),
              'ledger_unchanged': before['ledger'] == after['ledger'], 'integrity': after['integrity'],
              'fk_errors': after['fk_errors'], 'schema_unchanged': before['schema']==after['schema'],
              'invalid_invoice_origins': after['invalid_invoice_origins'],
              'new_invoices': after['counts']['nf']-before['counts']['nf']}
    save(box/'before.json', before)
    save(box/'after.json', after)
    save(box/'checks.json', report)
    print(json.dumps(report, ensure_ascii=False), flush=True)
    return report['approved'] != len(rows) or not report['ledger_unchanged'] or bool(report['fk_errors'])


if __name__ == '__main__':
    raise SystemExit(main())
