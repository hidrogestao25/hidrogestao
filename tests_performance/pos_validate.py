"""Validação final da entrega, links e correspondência entre CSV e indicadores."""
import argparse
import csv
import json
from pathlib import Path
import re
from urllib.parse import unquote


EXPECTED = (
    'POS_CARGA_A_BASELINE_REPRODUCAO.md','POS_CARGA_B_CORRECAO_LIMITE_SQL.md',
    'POS_CARGA_C_CORRECAO_CONCORRENCIA_NF.md','POS_CARGA_D_CORRECAO_ERROS_PAGAMENTO.md',
    'POS_CARGA_E_OTIMIZACAO_CICLOS_PREVISAO.md','POS_CARGA_F_OTIMIZACAO_INDICADORES.md',
    'POS_CARGA_G_OTIMIZACAO_DASHBOARDS_CONTAS.md','POS_CARGA_H_SQLITE_TRANSACOES_CONFIGURACOES.md',
    'POS_CARGA_I_OTIMIZACAO_PAYLOAD_FRONTEND.md','POS_CARGA_J_OTIMIZACAO_EXPORTACOES_DOCUMENTOS.md',
    'POS_CARGA_K_RETESTE_CONCORRENCIA.md','POS_CARGA_L_BENCHMARK_COMPARATIVO.md',
    'POS_CARGA_M_RETESTE_RESISTENCIA.md','POS_CARGA_N_REGRESSAO_INTEGRIDADE.md',
    'MATRIZ_CORRECOES_POS_CARGA.md','MATRIZ_GARGALOS_ATUALIZADA.md','MATRIZ_EQUIVALENCIA_FUNCIONAL_POS_CARGA.md',
    'MATRIZ_CONCORRENCIA_ANTES_DEPOIS.md','MATRIZ_CAPACIDADE_OPERACIONAL_ATUALIZADA.md','BENCHMARK_ANTES_DEPOIS_POS_CARGA.md',
    'RELATORIO_CORRECOES_IMPLEMENTADAS.md','RELATORIO_OTIMIZACOES_IMPLEMENTADAS.md','RELATORIO_TESTES_REGRESSAO_POS_CARGA.md',
    'RELATORIO_INTEGRIDADE_FINANCEIRA_POS_CARGA.md','RECOMENDACOES_SQLITE_INFRAESTRUTURA.md','PLANO_ROLLBACK_POS_CARGA.md',
    'MATRIZ_PENDENCIAS_REMANESCENTES.md','RELATORIO_CONSOLIDADO_POS_CARGA.html','RESUMO_EXECUTIVO_POS_CARGA.md',
)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder',type=Path)
    opts=parser.parse_args()
    root=opts.folder
    assert all((root/name).is_file() and (root/name).stat().st_size>100 for name in EXPECTED)
    panel=(root/'RELATORIO_CONSOLIDADO_POS_CARGA.html').read_text(encoding='utf-8')
    charts=panel.count('class="plotly-graph-div"')
    assert charts==8,charts
    broken=[]
    for path in root.glob('*.md'):
        for href in re.findall(r'\]\(([^)]+)\)',path.read_text(encoding='utf-8')):
            if href.startswith(('http://','https://')):
                continue
            name=unquote(href.split('#',1)[0])
            if name and not (path.parent/name).exists():
                broken.append((path.name,name))
    assert not broken,broken
    data=json.loads((root/'evidencias/resumo-pos-carga.json').read_text(encoding='utf-8'))
    http=0
    for stage in data['stages']:
        total=next(row for row in stage['routes'] if row['kind']=='total')
        assert sum(total['outcomes'].values())==total['count'],stage['label']
        for row in stage['routes']:
            if row['count']<20:
                assert row['p95_ms'] is None,row
            if row['count']<100:
                assert row['p99_ms'] is None,row
        path=root/'evidencias/rodadas'/stage['round']/stage['label']/'requests.csv'
        if path.exists():
            with path.open(encoding='utf-8',newline='') as stream:
                phase='warm' if stage['label']=='BASE' else 'steady'
                count=sum(record['phase']==phase for record in csv.DictReader(stream))
            assert count==total['count'],(stage['round'],count,total['count'])
            http+=count
        else:
            assert total['count']==0,stage['round']
    source=data['source_verification']
    assert not source['unexpected_changes'] and not source['missing'],source
    if source['operational_data_changed']:
        activity=json.loads((root/'evidencias/atividade-operacional-externa.json').read_text(encoding='utf-8'))
        assert activity['user_confirmed'] and 'db.sqlite3' in source['external_activity_confirmed'],source
        assert activity['read_only_check']['integrity']==['ok'] and activity['read_only_check']['fk_errors']==0,activity
    assert source['head_before']==source['head_after'],source
    suites=data['suite_after']['blocks']
    passed=sum(block['executed']-len(block['failures'])-len(block['errors']) for block in suites)
    nf=[item['checks'] for name,item in data['nf'].items() if name.startswith('NF-DEPOIS-')]
    deterministic=[item['checks'] for name,item in data['concurrency'].items() if name.startswith('CONCORRENCIA-POS-')]
    coverage=[record['forecast_check'] for records in data['probes'].values() for record in records if 'forecast_check' in record]
    count_issues=[check for check in coverage if not all(check[key] for key in ('ordered_bms_equal','origins_equal','planned_equal','cash_equal'))]
    summary={'reports':len(EXPECTED),'charts':charts,'http':http,'stages':len(data['stages']),
             'regression_passed':passed,'suite_discovered':data['suite_after']['discovered'],
             'regression_failed':sum(len(b['failures'])+len(b['errors']) for b in suites),
             'nf_approved':sum(row['approved'] for row in nf),'nf_attempts':sum(row['attempts'] for row in nf),
             'concurrency_approved':sum(row['passed'] for row in deterministic),
             'forecast_population_checks':len(coverage),'forecast_population_issues':count_issues,
             'source_verification':source,'capacity':data['capacity']}
    print(json.dumps(summary,ensure_ascii=False),flush=True)
    assert passed==data['suite_after']['discovered'] and all(not block['exit'] for block in suites),summary
    assert not count_issues,count_issues


if __name__=='__main__':
    main()
