"""Benchmark diagnóstico e equivalência de páginas e arquivos em uma réplica."""
import argparse
from datetime import date, datetime, timezone as utc
from decimal import Decimal
import gzip
import hashlib
from io import BytesIO
import json
import re
from time import perf_counter, process_time
import traceback
from unittest.mock import patch
from zipfile import ZipFile

from .integrity import save, snapshot
from .run import prepare
from .sandbox import configure, run_directory


def digest(value):
    return hashlib.sha256(value).hexdigest()


def canonical(value):
    return digest(json.dumps(value, default=str, sort_keys=True, ensure_ascii=False).encode())


def html_digest(content):
    # CSRF, identificadores aleatórios de gráficos e tokens de submissão não
    # fazem parte da identidade material do BM. Tokens financeiros são mantidos.
    content = re.sub(rb'(name="(?:csrfmiddlewaretoken|submission_token)" value=")[^"]+', rb'\1[TOKEN]', content)
    content = re.sub(rb'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', b'[UUID]', content)
    return digest(content)


def zip_parts(content):
    with ZipFile(BytesIO(content)) as archive:
        assert archive.testzip() is None
        parts = {}
        for name in archive.namelist():
            data = archive.read(name)
            if name == 'docProps/core.xml':
                data = re.sub(rb'(<dcterms:(?:created|modified)\b[^>]*>)[^<]+', rb'\1[TIME]', data)
            parts[name] = digest(data)
        return parts


def html_structure(content):
    script = re.findall(rb'<script\b[^>]*>.*?</script\s*>', content, re.I | re.S)
    tables = re.findall(rb'<table\b[^>]*>.*?</table\s*>', content, re.I | re.S)
    forms = re.findall(rb'<form\b[^>]*>.*?</form\s*>', content, re.I | re.S)
    start = process_time()
    compressed = gzip.compress(content, compresslevel=6, mtime=0)
    cpu_ms = (process_time()-start)*1000
    assert gzip.decompress(compressed) == content
    return {'bytes': len(content), 'script_bytes': sum(map(len, script)), 'table_bytes': sum(map(len, tables)),
            'form_bytes': sum(map(len, forms)), 'rows': len(re.findall(rb'<tr\b', content, re.I)),
            'plotly_graphs': len(re.findall(rb'class="plotly-graph-div"', content)),
            'gzip_bytes': len(compressed), 'gzip_cpu_ms': cpu_ms}


def forecast_context(response):
    context = response.context
    bms = context['bms']
    financial = []
    for bm in bms:
        state = bm.ciclo_contexto or {}
        decision = bm.pagamento_diretoria or {}
        financial.append({'id': bm.pk, 'gross': str(bm.valor_pago), 'status': bm.status_geral,
            'project': bm.projeto_referencia, 'can_approve': bm.can_approve_pagamento,
            'cycle': {key: state.get(key) for key in ('version', 'stage', 'scheduled_date', 'previous_date',
                'paid_cents', 'balance_cents', 'billed_cents', 'measured_cents', 'can_decide', 'can_reprogram')},
            'decision': {key: decision.get(key) for key in ('token', 'can_decide', 'version', 'decision_cycle_id')}})
    return {'origins': len(context['pagamentos']), 'bms': len(bms),
            'origin_hash': canonical(context['pagamentos']), 'bm_hash': canonical(financial),
            'bm_ids_hash': canonical([bm.pk for bm in bms]),
            'totals': {key: str(context[key]) for key in ('total_previsto', 'total_pago',
                       'total_bm_pago', 'total_bm_previsto', 'nf_paid_total')}}


def check_forecast(response, user):
    """Verifica a população esperada de origem e a lista ordenada de BMs."""
    from django.db.models import Q, Sum
    from gestao_contratos import bm_cycles, payment_queries as pq
    from gestao_contratos.bm_cycle_views import access, info
    from gestao_contratos.forms import FiltroBMsPrevisaoForm
    from gestao_contratos.views import (forecast_bms, forecast_period_start,
        filter_payment_events_for_user, filter_payment_os_for_user)

    context=response.context
    form=context['form']
    end=form.cleaned_data['data_limite']
    start,_=forecast_period_start(form.cleaned_data.get('data_inicial'),end)
    period=Q(data_prevista_pagamento__range=(start,end)) | Q(nota_fiscal__movimentos__data_pagamento__range=(start,end))
    events=filter_payment_events_for_user(user,period).distinct().order_by()
    orders=filter_payment_os_for_user(user,period).distinct().order_by()
    count=events.count()+orders.count()
    planned=sum((query.filter(data_prevista_pagamento__range=(start,end)).aggregate(value=Sum(field))['value'] or Decimal(0)
                 for query,field in ((events,'valor_previsto'),(orders,'valor'))),Decimal(0))
    cash=sum((pq.cash_amount(values) for query,kind in ((events,'evento'),(orders,'os'))
              for values in pq.origin_cash(query,kind,start,end).values()),Decimal(0))
    ids=[]
    for bm in forecast_bms(user,start,end):
        if 'aprovado' in (bm.status_coordenador,bm.status_gerente,bm.status_lider_documental,bm.status_lider_financeiro):
            ids.append(bm.pk)
            continue
        if not access(user,bm):
            continue
        # A decisão legada da Diretoria pode mudar de significado no ciclo atual.
        state=info(bm,user)
        _,_,status=bm_cycles.director_payment_decision(state,bm.aprovacao_pagamento)
        bm.ciclo_contexto=state
        bm.pagamento_diretoria={'status':status}
        if FiltroBMsPrevisaoForm.has_approval(bm):
            ids.append(bm.pk)
    actual=[bm.pk for bm in context['bms']]
    return {'expected_origins':count,'expected_bms':len(ids),'ordered_bms_equal':ids==actual,
            'origins_equal':count==len(context['pagamentos']), 'planned_equal':planned==context['total_previsto'],
            'cash_equal':cash==context['total_pago'],'expected_bm_ids_hash':canonical(ids)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root')
    parser.add_argument('tag')
    parser.add_argument('--volume', type=int, default=384)
    parser.add_argument('--repeats', type=int, default=2)
    parser.add_argument('--routes', nargs='+')
    parser.add_argument('--accurate-queries', action='store_true',
                        help='Conta execuções Django pelo wrapper, sem depender da limpeza de queries_log.')
    opts = parser.parse_args()
    if not opts.tag.replace('-', '').isalnum() or opts.repeats < 1:
        parser.error('Etiqueta alfanumérica e repetições positivas obrigatórias.')
    root = run_directory(opts.root)
    box, database, data = prepare(root, opts.volume, opts.tag, 'DELETE')
    configure(root, database)
    import django
    django.setup()
    import psutil
    from django.db import connection, connections
    from django.test import Client
    from django.test.utils import CaptureQueriesContext, setup_test_environment
    from gestao_contratos import models as m

    setup_test_environment()
    before = snapshot(database)
    process = psutil.Process()
    window = data['window']
    routes = [('previsao-diretoria', 'diretoria', '/previsao-pagamentos/', window, 'html'),
              ('previsao-financeiro', 'financeiro', '/previsao-pagamentos/', window, 'html'),
              ('previsao-gerente', 'gerente', '/previsao-pagamentos/', window, 'html'),
              ('home-suprimento', 'suprimento', '/', {}, 'html'), ('home-financeiro', 'financeiro', '/', {}, 'html'),
              ('home-diretoria', 'diretoria', '/', {}, 'html'), ('home-gerente', 'gerente', '/', {}, 'html'),
              ('home-lider', 'lider_contrato', '/', {}, 'html'),
              ('indicadores', 'suprimento', '/indicadores-suprimento/', {}, 'html'),
              ('contas', 'diretoria', '/financeiro/contas-a-pagar/', {'historico': '1'}, 'html'),
              ('contrato', 'suprimento', f'/contratos_fornecedores/{data["contracts"][0]}/', {}, 'html'),
              ('projetos', 'diretoria', '/contratos/', {}, 'html'),
              ('ordens', 'diretoria', '/ordens-servico/', {}, 'html'),
              ('xlsx-contas', 'suprimento', '/financeiro/relatorios/contas/', {'historico':'1'}, 'xlsx'),
              ('xlsx-bms', 'suprimento', '/previsao-pagamentos/bms/excel/', window, 'xlsx')]
    if opts.volume == 384:
        req = m.SolicitacaoOrdemServico.objects.filter(arquivada=False, cancelada_em__isnull=True).first()
        if req:
            routes.append(('docm', 'suprimento', f'/ordem-servico/{req.pk}/gerar-docm/', {}, 'docm'))
    if opts.routes:
        routes = [route for route in routes if route[0] in opts.routes]
    elif opts.volume > 384:
        routes = [route for route in routes if route[0] in {'previsao-diretoria','home-diretoria','contas','projetos','ordens'}]
    records = []
    day = date(2026, 12, 17)
    now = datetime(2026, 12, 17, 15, tzinfo=utc.utc)
    with patch('django.utils.timezone.localdate', return_value=day), patch('django.utils.timezone.now', return_value=now):
        for name, role, path, params, kind in routes:
            client = Client(HTTP_HOST='127.0.0.1')
            user = m.User.objects.filter(grupo=role).order_by('id').first()
            client.force_login(user)
            for index in range(opts.repeats):
                trace_count = 0
                django_count = 0

                def count(sql):
                    nonlocal trace_count
                    trace_count += 1

                def count_django(execute, sql, params, many, context):
                    nonlocal django_count
                    django_count += 1
                    return execute(sql, params, many, context)

                connection.ensure_connection()
                raw = connection.connection
                raw.set_trace_callback(count)
                start, cpu = perf_counter(), process_time()
                try:
                    if opts.accurate_queries:
                        with connection.execute_wrapper(count_django):
                            response = client.post(path, params) if kind == 'docm' else client.get(path, params)
                    else:
                        with CaptureQueriesContext(connection) as queries:
                            response = client.post(path, params) if kind == 'docm' else client.get(path, params)
                    record = {'route': name, 'role': role, 'run': index+1, 'status': response.status_code,
                              'elapsed_ms': (perf_counter()-start)*1000, 'cpu_ms': (process_time()-cpu)*1000,
                              'django_queries': django_count if opts.accurate_queries else len(queries),
                              'query_counter':'execute_wrapper' if opts.accurate_queries else 'capture_context',
                              'sqlite_events': trace_count,
                              'rss_bytes': process.memory_info().rss, 'bytes': len(response.content)}
                except Exception as error:
                    record = {'route': name, 'role': role, 'run': index+1, 'exception': type(error).__name__,
                              'sqlite_code': getattr(error.__cause__, 'sqlite_errorname', None),
                              'elapsed_ms': (perf_counter()-start)*1000, 'sqlite_events': trace_count}
                    (box/f'{name}-{index+1}-traceback.txt').write_text(traceback.format_exc(), encoding='utf-8')
                    response = None
                finally:
                    raw.set_trace_callback(None)
                if response is not None and response.status_code == 200:
                    if kind == 'html':
                        record['html_hash'] = html_digest(response.content)
                        record['payload'] = html_structure(response.content)
                        if name.startswith('previsao-'):
                            record['forecast'] = forecast_context(response)
                            if opts.accurate_queries:
                                record['forecast_check'] = check_forecast(response,user)
                    else:
                        record['zip_parts'] = zip_parts(response.content)
                records.append(record)
                save(box/'results.json', records)
                print(name, index+1, record.get('status', record.get('exception')), round(record['elapsed_ms']), flush=True)
                if response is None:
                    break
    connections.close_all()
    after = snapshot(database)
    save(box/'before.json', before)
    save(box/'after.json', after)
    save(box/'checks.json', {'ledger_unchanged':before['ledger']==after['ledger'],
         'integrity': after['integrity'], 'fk_errors':after['fk_errors'], 'schema_unchanged':before['schema']==after['schema']})


if __name__ == '__main__':
    main()
