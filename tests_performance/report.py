"""Consolida métricas verificadas, tabelas Markdown e gráficos Plotly locais."""
import argparse
from collections import Counter, defaultdict
import csv
import html
import json
from pathlib import Path
import shutil
import statistics

from .integrity import save
from .run import percentile
from .sandbox import ROOT, run_directory


SLUG = "teste_carga_2026_12_16"


def read(path, default=None):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else default


def f(value, decimals=2):
    if value is None:
        return "—"
    return f"{value:,.{decimals}f}".replace(",", "_").replace(".", ",").replace("_", ".")


def table(head, rows):
    return "| " + " | ".join(head) + " |\n|" + "|".join(["---"]*len(head)) + "|\n" + "".join(
        "| " + " | ".join(str(x).replace("|", r"\|").replace("\n"," ") for x in row) + " |\n" for row in rows)


def total(stage):
    return next(row for row in stage["routes"] if row["kind"] == "total")


def rate(stats):
    outcomes = stats["outcomes"]
    return 100*sum(outcomes.get(x, 0) for x in ("technical","functional"))/max(stats["count"],1)


def csv_rows(path):
    with path.open("r", encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def collect(root, evidence):
    stages = []
    resources = defaultdict(list)
    requests = defaultdict(list)
    logs = {}
    cases = {}
    for folder in sorted((root/"rodadas").iterdir()):
        if not folder.is_dir():
            continue
        proof = evidence/folder.name
        proof.mkdir(parents=True, exist_ok=True)
        for file in ("result.json","results.json","checks.json","before.json","after.json","locust_stats.csv",
                     "locust_failures.csv","locust_stats_history.csv","locust.log","profile.json",
                     "checks-recovered.json","after-recovered.json"):
            candidate = folder/file
            if candidate.is_file():
                shutil.copyfile(candidate, proof/file)
        if len(tuple(folder.glob("worker-*.log"))):
            logs[folder.name] = []
        for log in folder.glob("worker-*.log"):
            shutil.copyfile(log, proof/log.name)
            logs[folder.name].append((proof/log.name).relative_to(evidence.parent).as_posix())
        if folder.name=="PROFILE" or folder.name.startswith("DIAGNOSTICO-"):
            for text in folder.glob("*.txt"):
                shutil.copyfile(text, proof/text.name)
        if (folder/"checks.json").is_file():
            cases[folder.name] = {"checks":read(folder/"checks.json"), "cases":read(folder/"results.json",[])}
        elif folder.name.startswith("CONCORRENCIA") and (folder/"results.json").is_file():
            cases[folder.name] = {"checks":read(folder/"checks-recovered.json",{"partial":True}),
                                  "cases":read(folder/"results.json",[])}
        run_result = read(folder/"result.json",{})
        for summary in sorted(folder.glob("*/summary.json"), key=lambda item: item.stat().st_mtime_ns):
            stage = read(summary)
            if "routes" not in stage:
                continue
            stage["round"] = folder.name
            stage["stage_folder"] = summary.parent.name
            stage["integrity"] = read(summary.parent/"integrity-check.json",{})
            stage["round_integrity"] = run_result.get("integrity",{})
            stage["complete"] = not stage.get("stop_reason") and bool(stage["integrity"])
            key = (stage["round"], stage["label"])
            sub = proof/summary.parent.name
            sub.mkdir(exist_ok=True)
            for file in ("summary.json","resources.json","requests.csv","integrity-check.json"):
                item = summary.parent/file
                if item.is_file():
                    shutil.copyfile(item, sub/file)
            resource_file = summary.parent/"resources.json"
            resources[key] = read(resource_file,[])
            if (summary.parent/"requests.csv").exists():
                requests[key] = csv_rows(summary.parent/"requests.csv")
            stages.append(stage)
    return stages, resources, requests, logs, cases


def make_chart(title, x, y, *, kind="line", width=None):
    import plotly.graph_objects as go
    plot = go.Figure()
    for name, values in y.items():
        if kind=="bar":
            plot.add_trace(go.Bar(x=x,y=values,name=name))
        else:
            plot.add_trace(go.Scatter(x=x,y=values,name=name,mode="lines+markers", connectgaps=False))
    plot.update_layout(title=title, template="plotly_white", hovermode="closest", barmode="group",
                       margin=dict(l=60,r=26,t=58,b=85), height=410, width=width)
    plot.update_xaxes(automargin=True)
    return plot


def interactive(path, stages, resources, requests, sqlite, baseline, progressive, mixes, volume, spike, soak):
    from plotly.io import to_html
    series = progressive+[s for s in stages if s["round"].startswith("ESTRESSE-")]
    pop=[f"{s['label']} · {s['users']} UV" for s in series]
    summaries=[total(s) for s in series]
    figures = [
        make_chart("Latência HTTP por nível de usuários",pop,{"P50 ms":[a["p50_ms"] for a in summaries],
                   "P95 ms":[a["p95_ms"] for a in summaries]}),
        make_chart("Throughput HTTP por nível",pop,{"req/s":[a["rps"] for a in summaries]}),
        make_chart("Taxa de erro técnico ou funcional",pop,{"%":[rate(a) for a in summaries]}),
        make_chart("Pico de CPU do host",pop,{"CPU %":[s.get("peak_cpu_pct") for s in series]}),
        make_chart("Pico de memória RSS dos workers",pop,{"MiB":[(s.get("worker_peak_rss") or 0)/2**20 for s in series]}),
        make_chart("Bloqueios de SQLite observados no ORM",pop,{"eventos":[s.get("all_locks") for s in series]}),
    ]
    route_ms = []
    for name in sorted({row["name"] for s in baseline for row in s["routes"] if row["kind"]=="rota"}):
        dataset = sorted(float(r["ms"]) for s in baseline for r in requests[(s["round"],s["label"])]
                         if r["name"]==name and r["phase"]=="warm")
        if dataset:
            route_ms.append((name,statistics.mean(dataset),percentile(dataset,.50),percentile(dataset,.95),percentile(dataset,.99)))
    figures.append(make_chart("Média por rota nas referências", [r[0] for r in route_ms],
                              {"ms":[r[1] for r in route_ms]},kind="bar"))
    figures.append(make_chart("Percentis por rota nas referências", [r[0] for r in route_ms],
                              {"P50 ms":[r[2] for r in route_ms],"P95 ms":[r[3] for r in route_ms],
                               "P99 ms":[r[4] for r in route_ms]},kind="bar"))
    vols=sorted({s["volume"] for s in volume})
    forecasts=[]
    simple=[]
    concentrated_forecasts=[]
    for vol in vols:
        selected=[s for s in volume if s["volume"]==vol and s["label"]=="BASE" and "CONCENTRADO" not in s["round"]]
        concentrated = [r["p50_ms"] for s in volume if s["volume"]==vol and "CONCENTRADO" in s["round"]
                        for r in s["routes"] if r["kind"]=="rota" and r["name"]=="previsao"]
        def med(route):
            vals=[r["p50_ms"] for s in selected for r in s["routes"] if r["name"]==route and r["kind"]=="rota"
                  and r["outcomes"].get("ok",0)==r["count"] and r["count"]]
            return vals[0] if vals else None
        forecasts.append(med("previsao"))
        simple.append(med("contratos"))
        concentrated_forecasts.append(concentrated[0] if concentrated else None)
    figures.append(make_chart("Volume de BMs e latência HTTP",[str(n) for n in vols],
                              {"Previsão dispersa P50 ms":forecasts,"Previsão concentrada P50 ms":concentrated_forecasts,
                               "Contratos P50 ms":simple}))
    ml=[s["label"] for s in mixes]
    wp=[100*s.get("business_mix",{}).get("write",0)/max(sum(s.get("business_mix",{}).values()),1) for s in mixes]
    figures.append(make_chart("Composição observada por operação de negócio",ml,
                              {"Leituras %":[100-x for x in wp],"Escritas %":wp},kind="bar"))
    chosen = soak[-1:] or progressive[-1:]
    time_series=[r for s in chosen for r in resources[(s["round"],s["label"])]]
    from plotly.subplots import make_subplots
    import plotly.graph_objects as go
    trend=make_subplots(rows=2,cols=1,shared_xaxes=True,vertical_spacing=.09,
                        specs=[[{"secondary_y":True}],[{"secondary_y":True}]])
    minutes=[r["elapsed"]/60 for r in time_series]
    trend.add_trace(go.Scatter(x=minutes,y=[r.get("cpu_pct") for r in time_series],
                    name="CPU host %",mode="lines"),row=1,col=1)
    trend.add_trace(go.Scatter(x=minutes,y=[sum(v.get("rss_bytes",0) for k,v in r["processes"].items()
                    if k.startswith("worker"))/2**20 for r in time_series],name="RSS workers MiB",
                    mode="lines"),row=1,col=1,secondary_y=True)
    buckets=defaultdict(list)
    if chosen:
        for r in requests[(chosen[0]["round"],chosen[0]["label"])]:
            if r["phase"]=="steady":
                buckets[int(float(r["elapsed"])//60)].append(float(r["ms"]))
    minute_marks=sorted(buckets)
    trend.add_trace(go.Scatter(x=minute_marks,y=[len(buckets[m])/60 for m in minute_marks],
                   name="HTTP concluídas / s por minuto",mode="lines+markers"),row=2,col=1)
    trend.add_trace(go.Scatter(x=minute_marks,y=[percentile(sorted(buckets[m]),.95)/1000
                    if len(buckets[m])>=20 else None for m in minute_marks],
                    name="P95 por minuto (s)",mode="lines+markers"),row=2,col=1,secondary_y=True)
    trend.update_yaxes(title_text="CPU %",row=1,col=1)
    trend.update_yaxes(title_text="RSS MiB",row=1,col=1,secondary_y=True)
    trend.update_yaxes(title_text="HTTP/s",row=2,col=1)
    trend.update_yaxes(title_text="P95 (s)",row=2,col=1,secondary_y=True)
    trend.update_xaxes(title_text="Minutos desde a rampa",row=2,col=1)
    trend.update_layout(title="Série temporal · "+(chosen[0]["label"] if chosen else "sem rodada"),
                        template="plotly_white",height=560,margin=dict(l=70,r=70,t=60,b=45))
    figures.append(trend)
    figures.append(make_chart("Eficiência sob carga",pop,
                              {"requisições em voo":[s.get("peak_inflight") for s in series],
                               "req/s":[a["rps"] for a in summaries]}))
    figures.append(make_chart("Pico e recuperação", [s["label"] for s in spike],
                              {"P95 ms":[total(s)["p95_ms"] for s in spike],
                               "P50 ms":[total(s)["p50_ms"] for s in spike]}))
    labs = [a for a in sqlite if a["case"]=="reader-holder/writer"]
    lab_labels=[f"{x['mode']} · {x['busy_seconds']}s" for x in labs]
    figures.append(make_chart("SQLite · commit tentando avançar durante uma leitura",lab_labels,
                   {"Tempo do escritor ms":[next(r["elapsed_ms"] for r in x["outcome"] if r["role"]=="writer")
                                           for x in labs]},kind="bar"))
    parts = [to_html(fig, full_html=False, include_plotlyjs=i==0,
                     config={"responsive":True,"displaylogo":False}) for i,fig in enumerate(figures)]
    data = "".join(f"<tr><td>{html.escape(s['round'])}</td><td>{html.escape(s['label'])}</td><td>{s['volume']:,}</td>"
                   f"<td>{total(s)['count']}</td><td>{f(total(s)['rps'])}</td><td>{f(total(s)['p95_ms'])}</td>"
                   f"<td>{f(rate(total(s)))}%</td></tr>" for s in stages if not s["round"].startswith("SMOKE"))
    path.write_text("""
<!DOCTYPE html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>HidroGestão · Teste de carga</title><style>
body{margin:0;background:#f4f7f8;color:#1c292f;font:16px system-ui,sans-serif}main{max-width:1220px;margin:auto;padding:28px}
h1{font-size:2rem;margin:.4em 0}a{color:#136b58}table{width:100%;border-collapse:collapse;background:white;margin-bottom:26px}
td,th{padding:.7em;border-bottom:1px solid #dce5e7;text-align:left}.figure{background:white;margin:18px 0;border:1px solid #dce5e7}
</style><main><h1>HidroGestão · Teste de carga</h1>
<p>Medidas locais em SQLite de arquivo e dados sintéticos. Séries vazias ou lacunas indicam amostra insuficiente ou cenário não executado.</p>
<p><a href="RESUMO_EXECUTIVO_TESTE_CARGA.md">Resumo executivo</a> · <a href="evidencias/resumo.json">Dados comparáveis em JSON</a></p>
<table><thead><tr><th>Rodada</th><th>Etapa</th><th>BMs</th><th>HTTP</th><th>req/s</th><th>P95 ms</th><th>Erros</th></tr></thead><tbody>
""" + data + "</tbody></table>"+"".join('<section class="figure">'+part+"</section>" for part in parts)
                   +"</main></html>", encoding="utf-8")


def phase_rows(stages):
    result=[]
    for s in stages:
        a=total(s)
        result.append((s["round"]+"/"+s["label"],s["volume"],s["users"],s.get("authenticated","—"),
              s.get("peak_inflight","—"),f(s.get("steady_s",s["seconds"])),a["count"],f(a["rps"],3),
              f(a["p50_ms"]),f(a["p95_ms"]),f(a["p99_ms"]),f(rate(a))+"%",a["locks"],
              s.get("stop_reason") or ("concluído" if s["complete"] else "integridade pendente")))
    return table(["Rodada","BMs","UV","Sessões","Pico em voo","Estável s","HTTP","req/s","P50 ms","P95 ms",
                  "P99 ms","Erros","Locks","Encerramento"],result)


def gate(route):
    if route in ("dashboard","indicadores"):
        return 3000
    if route == "previsao":
        return 5000
    if route == "pagamento":
        return 3000
    if route.startswith("xlsx") or route in ("download","docm"):
        return 10000
    if route in ("login","login-form"):
        return None
    return 1000


def capacity(stages):
    output=[]
    for stage in stages:
        summary=total(stage)
        routes={r["name"]:r for r in stage["routes"] if r["kind"]=="rota" and gate(r["name"]) is not None}
        poor = [f"{name} {f(r['p95_ms'])} ms" for name,r in routes.items()
                if r["p95_ms"] is not None and r["p95_ms"] > gate(name)]
        missing=[name for name,r in routes.items() if r["p95_ms"] is None]
        for mandatory in ("dashboard","previsao"):
            if mandatory not in routes:
                missing.append(mandatory)
        good = stage["complete"] and rate(summary)<1 and not poor and not missing and not stage["integrity"].get("issues")
        output.append((stage,good,poor,missing))
    return output


def report(root, out):
    evidence=out/"evidencias"
    evidence.mkdir(parents=True,exist_ok=True)
    stages,resources,requests,logs,cases=collect(root,evidence)
    env=read(root/"environment.json",{})
    campaign=read(root/"campaign.json",[])
    resume=read(root/"resume-results.json",[])
    post=read(root/"post-results.json",[])
    interruption=read(root/"resume-interruption.json",{})
    sources=read(root/"source-verification.json",{})
    fixtures=[read(p) for p in sorted(root.glob("fixture-*.json"), key=lambda p:int(p.stem.split("-")[-1]))]
    sqlite=read(root/"rodadas"/"sqlite-lab"/"results.json",[])
    locust_runs = {folder.name:read(folder/"result.json",{})
                   for folder in sorted((root/"rodadas").glob("LOCUST*")) if folder.is_dir()}
    locust=next((r for r in reversed(list(locust_runs.values())) if r.get("locust_exit")==0),{})
    locust_stats=[]
    for tag in locust_runs:
        path=root/"rodadas"/tag/"locust_stats.csv"
        if path.is_file():
            locust_stats.extend((tag,row) for row in csv_rows(path) if row.get("Name")=="Aggregated")
    baseline=[s for s in stages if s["round"].startswith("BASE")]
    progressive=[s for s in stages if s["round"]=="PROGRESSIVO"]
    spike=[s for s in stages if s["round"]=="SPIKE"]
    soak=[s for s in stages if s["round"]=="SOAK"]
    soak_errors=[(s["label"],r["name"],r["method"],r.get("status") or "sem resposta",
                  r.get("exception") or "—",f(float(r["ms"])),r.get("lock") or "0")
                 for s in soak for r in requests[(s["round"],s["label"])]
                 if r["outcome"] in ("technical","functional")]
    stress=[s for s in stages if s["round"].startswith("ESTRESSE")]
    volume=[s for s in stages if s["round"].startswith("VOLUME")]
    policy_probe=[s for s in stages if s["round"]=="POLITICA-DECLARADA"]
    mixes=[s for s in stages if s["round"] in ("COMPOSICAO","C06")]
    experiments=[s for s in stages if s["round"].startswith("HTTP-")]
    verified=[s for s in stages if s["complete"]]
    stopped=[s for s in stages if s.get("stop_reason")]
    maximum=max(stages,key=lambda s:s["users"],default=None)
    peak_rps=max(stages,key=lambda s:total(s)["rps"],default=None)
    findings=capacity(progressive+stress)
    sustained=max((stage for stage,good,_,_ in findings if good),key=lambda s:s["users"],default=None)
    primary={"dashboard","previsao","projetos","contratos","solicitacoes","ordens","contas"}
    def eligible_for_core(stage):
        routes={r["name"]:r for r in stage["routes"] if r["kind"]=="rota"}
        return stage["complete"] and not stage["integrity"].get("issues") and rate(total(stage))<1 and all(
            routes.get(name,{}).get("p95_ms") is not None and routes[name]["p95_ms"] <= gate(name) for name in primary)
    core = max((s for s in progressive if eligible_for_core(s)),key=lambda s:s["users"],default=None)
    degradations=[(s,r["name"],r["p95_ms"]) for s in progressive+stress
                  for r in s["routes"] if r["kind"]=="rota" and r["p95_ms"] is not None and gate(r["name"])
                  and r["p95_ms"] > gate(r["name"])]
    cap_text=(f"{sustained['users']} UV em {sustained['label']}" if sustained else
              f"{core['users']} UV no núcleo de rotas com amostra; a mistura completa não foi certificada"
              if core else "Não demonstrada para a mistura completa com amostra suficiente e todas as metas")
    max_text=(f"{maximum['users']} UV alvo, {maximum.get('authenticated',0)} sessões e pico de "
              f"{maximum.get('peak_inflight',0)} requisições em voo" if maximum else "sem medição")
    latency=[float(row["ms"]) for v in requests.values() for row in v
             if row["phase"] in ("steady","warm") and row["business"]!="session"]
    latency.sort()
    measured_http=sum(total(s)["count"] for s in stages)
    measured_technical=sum(total(s)["outcomes"].get("technical",0) for s in stages)
    measured_functional=sum(total(s)["outcomes"].get("functional",0) for s in stages)
    ram_peak=max([s.get("worker_peak_rss") or 0 for s in stages],default=0)/2**20
    cpu_peak=max([s.get("peak_cpu_pct") or 0 for s in stages],default=0)
    audit=[]
    for label,item in cases.items():
        audit.extend((label,case["case"],case["status"],case.get("reason") or json.dumps(case.get("state",{}),
                     ensure_ascii=False)) for case in item["cases"])
    conc_ok=sum(result[2]=="passou" for result in audit)
    all_financial=sum(max((s.get("round_integrity",{}).get("new_movements",0) for s in stages if s["round"]==name),default=0)
                      for name in {s["round"] for s in stages})
    lock_count=sum(s.get("all_locks") or total(s)["locks"] for s in stages)
    unsafe=[s["round"]+":"+s["label"] for s in stages if s["integrity"].get("issues")]
    verified_storage=sum(1 for s in verified if not s["integrity"].get("issues"))
    dup=sum(row["checks"].get("ledger_lost_or_changed",0) for row in cases.values())
    duplicates=sum(max((s.get("round_integrity",{}).get("duplicate_confirmations",0) for s in stages if s["round"]==name),default=0)
                   for name in {s["round"] for s in stages})
    deterministic_errors=[
        (label,case["case"],row.get("status","—"),row.get("lock",0))
        for label,item in cases.items() for case in item["cases"] for row in case.get("actions",[])
        if row.get("outcome")=="technical"
    ]
    deterministic_locks=sum(row[3] or 0 for row in deterministic_errors)
    recovery_checks=[read(p) for p in sorted((root/"rodadas").glob("RECUPERACAO-*/results.json"))]
    profiles=read(root/"rodadas"/"PROFILE"/"profile.json",{})
    diagnoses=[read(path) for path in sorted((root/"rodadas").glob("DIAGNOSTICO-*/results.json"))]
    scope_proof=read(root/"scope-verification.json",[])
    storage_proof=read(root/"storage-verification.json",[])
    role_probe=read(root/"rodadas"/"PERFIS-COMPLEMENTARES"/"results.json",{})
    local_policy=read(root/"local-financial-policy.json",{})
    forbidden=next((item for item in audit if item[1].startswith("17-")),None)
    access=("0 acessos indevidos nos controles executados" if forbidden and forbidden[2]=="passou" else "parcial ou não verificado")
    biggest=[(s,r) for s in volume+baseline for r in s["routes"] if r["kind"]=="rota" and r["max_ms"] is not None
             and r["outcomes"].get("ok",0)==r["count"] and r["count"]]
    worst=max(biggest,key=lambda row:row[1]["max_ms"],default=None)
    status_note=("Os resultados refletem o laboratório local, com gerador e workers no mesmo host. "
                 "Tempos de paredes e de SQLite podem incorporar contenção de CPU, do cliente e do dispositivo compartilhado.")
    notation=("P90 exige 10 observações, P95 exige 20 e P99 exige 100 em cada agrupamento. "
              "Tempos são ponta a ponta. O trace SQLite inclui eventos internos e não é contagem de consultas independentes.")
    reference="[Fase 7 · Benchmark anterior](../fase_7_2026_12_16/FASE_7H_BENCHMARK_GLOBAL.md)"
    out_links="[Dados JSON e CSV por rodada](evidencias/resumo.json) · [Painel HTML](RELATORIO_CONSOLIDADO_TESTE_CARGA.html)"
    full=[s for s in progressive if s["complete"]]
    plan=read(ROOT/"tests_performance"/"config.json",{})
    by_deck= {s["label"]:s for s in progressive}
    decline_10_20 = ""
    if "L03" in by_deck and "L04" in by_deck:
        a,b=total(by_deck["L03"]),total(by_deck["L04"])
        decline_10_20 = (f"Na progressão com a mesma mistura, 10 UV atingiram {f(a['rps'],3)} req/s e 20 UV "
                         f"atingiram {f(b['rps'],3)} req/s, com P95 de {f(a['p95_ms'])} e {f(b['p95_ms'])} ms. "
                         "A redução de throughput junto com aumento de latência caracteriza perda de eficiência "
                         "nessa configuração. O estresse com peso distinto de previsão é um cenário separado.")
    diagnostic_note=""
    if diagnoses:
        diagnosed=next((item for item in diagnoses if item.get("exception") and item.get("failed_sql_shape")),
                       next((item for item in diagnoses if item.get("exception")),None))
        if diagnosed:
            diagnostic_note=(f"A previsão da Diretoria em {f(diagnosed['volume'],0)} BMs retornou erro HTTP 500. "
                f"O diagnóstico separado reproduziu {diagnosed['exception']} — {diagnosed.get('message','')}. "
                "O traceback aponta a avaliação do prefetch das OS em views.py:11429; o erro ocorre com "
                "um usuário. O ledger foi conferido após o diagnóstico.")
            for shape in diagnosed.get("failed_sql_shape",[]):
                diagnostic_note+=(f" A instrução rejeitada contém {shape['parameters']} parâmetros, "
                    f"{shape['or_terms']} operadores OR e {shape['and_terms']} operadores AND, "
                    f"com as tabelas {', '.join(shape['tables'])}. O formato da instrução está registrado na evidência diagnóstica.")
    profile_parts=[]
    targets=("prepare_forecast_bms","bm_cycle_views.py:27(info)","bm_cycles.py:97(financial_state)",
             "base.py:166(render)","build_user_sla_responsibility_map")
    for label,info in profiles.items():
        profile_path=root/"rodadas"/"PROFILE"/info["profile"]
        lines=profile_path.read_text(encoding="utf-8").splitlines() if profile_path.is_file() else []
        for name in targets:
            line=next((line for line in lines if name in line and len(line.split())>=6),None)
            if line:
                fields=line.split(maxsplit=5)
                profile_parts.append((label,fields[5],fields[0],fields[3]))
    write_trace=[r for (round_name,_),rr in requests.items() if round_name=="TRACE-PAGAMENTOS"
                 for r in rr if r["name"]=="pagamento" and r["outcome"]=="ok"]
    def trace_median(key):
        values=[float(r[key]) for r in write_trace if r.get(key)]
        return f(statistics.median(values)) if values else "—"
    family_rows=[
        ("Referência","384 BMs e perfis","concluída" if baseline else "pendente"),
        ("Progressiva","1–200 UV",", ".join(s["label"] for s in progressive) or "—"),
        ("Composição","C01–C06",", ".join(s["label"] for s in mixes) or "—"),
        ("Estresse","50, 100, 150, 200, 300 e 500 UV",", ".join(s["label"] for s in stress) or "—"),
        ("Picos","5→30, 10→50, 20→100, 30→200",", ".join(s["label"] for s in spike) or "—"),
        ("Resistência","30, 60, 120 e 240 minutos",", ".join(f"{s['label']} {f(s['steady_s']/60)} min" for s in soak) or "sem conclusão"),
        ("Volume","384–25.000 BMs",", ".join(str(x) for x in sorted({s["volume"] for s in volume})) or "—"),
        ("Concorrência","16 cenários obrigatórios e complementos",", ".join(cases.keys()) or "—"),
        ("SQLite","Processos, journal, busy timeout, workers",f"{len(sqlite)} provas isoladas e {len(experiments)} etapas HTTP"),
        ("Locust","Leitura autenticada","concluída" if locust else "não concluída"),
        ("Recuperação fiscal","Reenvio normal em duas cópias",f"{sum(bool(r.get('valid')) for r in recovery_checks)} aprovações"),
    ]

    def md(name, body):
        (out/(name+".md")).write_text(body.strip()+"\n", encoding="utf-8", newline="\n")

    md("TESTE_CARGA_PLANEJAMENTO", f"""# Planejamento e execução de carga

O objetivo foi medir capacidade de um conjunto específico de fixtures e recursos, com autenticação, autorização, formulários e CSRF da aplicação. Os scripts alteram apenas cópias descartáveis. Foram usados perfis de Suprimento, Financeiro, Diretoria, gerência de contrato, liderança, coordenação e gerência técnica. As proporções são hipóteses de trabalho.

A referência HTTP individual precedeu as rodadas oficiais concorrentes. O smoke inicial de engenharia é identificado à parte. A progressão utiliza rampas e tempos de espera entre ações. A análise inclui pico, estresse, resistência, leituras/escritas, variações de volume e comparações SQLite. Cada rodada de escrita passa por conciliação e integridade.

{table(["Etapa","UV","Rampa s","Estável s","Observado"],[
    (x["id"],x["usuarios"],x["rampa_s"],x["estavel_s"],
     next((s.get("stop_reason") or "executado" for s in progressive if s["label"]==x["id"]),"não executado"))
     for x in plan.get("progressiva",[])])}

Waitress atende somente em 127.0.0.1. Serviços externos usam SMTP locmem. O gerador não segue redirects e só aceita caminhos relativos do worker criado. A carga reduz ou para ao atingir janelas de CPU, memória, disco, erros ou lock técnico sustentado. A configuração usa CPU superior a 95% por 25 s, menos de 10% de RAM, menos de 2 GiB de disco, sidecars acima de 512 MiB e taxa de erro acima de 5% na janela de 30 s com amostra mínima. Essas são guardas do laboratório.

{notation} {reference} · {out_links}

Os ensaios iniciados em 16/12/2026 foram retomados em 17/12/2026. A primeira tentativa de 1.000 BMs falhou na prontidão do worker durante o intervalo de suspensão. A tentativa de 5.000 BMs anterior à retomada foi invalidada por atravessar esse intervalo. Logs preservados. O controlador da retomada solicita temporariamente ao Windows manter o sistema ativo, revertendo a solicitação ao fim do ensaio.

{table(["Execução complementar","Código de saída","Tempo s"],[(x["name"],x["code"],f(x["seconds"])) for x in campaign+resume])}

{table(["Verificação pós-carga","Código de saída","Tempo s"],[(x["name"],x["status"],f(x["seconds"])) for x in post])}
""")
    host=env.get("system",{})
    storage=read(root.parent/"storage.json",{})
    if storage:
        env["storage"]=storage
    md("TESTE_CARGA_AMBIENTE_EXECUCAO", f"""# Ambiente de execução

{table(["Componente","Valor"],[
    ("Sistema",host.get("platform","—")),("CPU",host.get("processor","—")),
    ("Núcleos físicos/lógicos",f"{host.get('physical','—')}/{host.get('logical','—')}"),
    ("RAM total/disponível antes da coleta",f"{f((host.get('ram_total_bytes') or 0)/2**30)} / {f((host.get('ram_available_bytes') or 0)/2**30)} GiB"),
    ("Armazenamento",f"C: {storage.get('media_type','')} · {storage.get('bus','')} · {storage.get('filesystem','')}"
     if storage else "Volume local C:. Tecnologia do disco da partição não confirmada."),
    ("Espaço disponível no início",f"{f((host.get('disk_free_bytes') or 0)/2**30)} GiB"),
    ("Python / Django / SQLite",f"{host.get('python','—')} / {env.get('django','—')} / {env.get('sqlite','—')}"),
    ("Ferramentas",json.dumps(env.get("tools",{}),ensure_ascii=False)),
    ("Servidor padrão", "Waitress, 1 processo × 8 threads; fila de 256, timeout de canal ocioso de 120 s"),
    ("Cliente HTTP", "Timeout de 90 s; conexões independentes por usuário; sem solicitação de assets/CDN"),
    ("Django",f"cache {env.get('settings',{}).get('cache_backend','—')}; conexão {env.get('settings',{}).get('connection_max_age','—')}"),
    ("SQLite",json.dumps(env.get("settings",{}).get("db_pragmas_read_probe",{}),ensure_ascii=False)),
    ("SMTP", "locmem; endereços example.invalid, credenciais reais não lidas"),
])}

{table(["Dependência","Pin do projeto","Instalada","Coincide"],[(k,v["pin"],v["resolved"],v["matches"])
    for k,v in env.get("declared",{}).items()])}

A aplicação foi documentada para publicação em PythonAnywhere. Número de workers, proxy, timeouts, CPU e armazenamento do destino são desconhecidos. Os bindings conhecidos nesta rodada são exclusivamente locais. As dependências adicionais foram instaladas em pasta descartável, e os pacotes não foram incorporados ao requirements do projeto. k6 e JMeter não estavam disponíveis; Locust foi avaliado e teve execução dedicada quando o artefato está presente. Para controle de composição, abortos e provas, a campanha principal usa um gerador Python com telemetria psutil.

Na campanha principal foi usada a política sintética estrita da Fase 7, com aprovação operacional e da Diretoria exigidas, renovação desligada e reprogramação antecipada desligada. O código do projeto declara aprovação operacional e da Diretoria desligadas por padrão, renovação desligada e reprogramação antecipada ligada. A verificação somente das quatro chaves booleanas do .env local não encontrou declarações booleanas explícitas. A rodada POLITICA-DECLARADA ensaia os valores padrão; a política efetiva do destino remoto continua desconhecida. Credenciais reais não foram usadas.

{status_note} [Configuração Waitress](https://docs.pylonsproject.org/projects/waitress/en/stable/arguments.html) · [Inventário de runtime](evidencias/environment.json) · [Documentação de publicação](../../README.md)
""")
    md("TESTE_CARGA_DADOS_SINTETICOS",f"""# Bases sintéticas e afinidade dos papéis

{table(["BMs","Projetos","Fornecedores","Contratos","OS","NFs","Movimentos","Programações","Ciclos","Bytes","FK"],[
    (x["volumes"]["bms"],x["volumes"]["projects"],x["volumes"]["suppliers"],x["volumes"]["contracts"],
     x["volumes"]["orders"],x["volumes"]["invoices"],x["counts"]["PagamentoNF"],x["counts"]["ProgramacaoPagamento"],
     x["counts"]["CicloPagamentoBM"],x["bytes"],x["foreign_key_errors"]) for x in fixtures])}

Seed 42616. Foram gerados clientes, centros e vínculos de perfil, fornecedores, projetos ativos/encerrados, contrato guarda-chuva com OS em projetos distintos, solicitações de OS, aditivos, datas concentradas no período financeiro, flutuação de aprovação, gross/net incluindo NULL, documentos sintéticos, ledger, auditoria e ciclos. Estornos, programação de parcelas e movimentos ordinários usam os serviços existentes. Registros de calendário e feriado foram adicionados só à fixture.

A distribuição principal usa mais contratos conforme o volume, com atribuição determinística e janela financeira concentrada. O gerador aceita distribuição concentrada em três contratos para comparação específica. CSVs e JSONs informam qual distribuição foi executada. Valores de acordos de NF e reprogramação do ciclo de BM são objetos diferentes. A base principal registra ciclos e programações e não presume que todo BM tenha acordo vigente ou toda solicitação esteja em onboarding.

Cada worker usa cópia da fase correspondente, com schema completo e gatilhos. As sessões são independentes. A amostra HTTP exerce permissões normais do perfil, com concessão de arquivamento e cancelamento apenas a usuários sintéticos de Suprimento para esse fluxo. As sementes de dados são reproduzíveis estruturalmente. Timestamps de banco, hashes de senha e chaves de documento podem variar.

Os grupos operacionais usados na mistura são sete. Os grupos adicionais definidos no model User são gerente_lider e fornecedor; sua verificação complementar tem cenário próprio. As proporções dos primeiros degraus variam devido à amostra reduzida, enquanto o grupo completo de 20 corresponde às proporções planejadas.

{table(["Grupo adicional","Operação","HTTP","Resultado"],[
    (r["role"],r["name"],r["status"],r["outcome"]) for r in role_probe.get("rows",[])])}

[Gerador](../../tests_performance/fixture.py) · [Metadados das bases](evidencias/fixtures.json)
""")
    cold=[(s["round"],r["role"],r["name"],f(float(r["ms"])),r["django"],r["sqlite"],r["size"])
          for s in baseline for r in requests[(s["round"],s["label"])] if r["phase"]=="first"]
    base_rows=[]
    for stage in baseline:
        for r in stage["routes"]:
            if r["kind"]!="rota":continue
            raw=[x for x in requests[(stage["round"],stage["label"])] if x["name"]==r["name"] and x["phase"]=="warm"]
            django=[float(x["django"]) for x in raw if x["django"]]
            traces=[float(x["sqlite"]) for x in raw if x["sqlite"]]
            base_rows.append((r["name"],r["count"],f(r["min_ms"]),f(r["mean_ms"]),f(r["p50_ms"]),
             f(r["p90_ms"]),f(r["p95_ms"]),f(r["p99_ms"]),f(r["max_ms"]),
             f(statistics.median(django)) if django else "—",f(statistics.median(traces)) if traces else "—",
             f(r["mean_bytes"],0)))
    md("TESTE_CARGA_BASELINE",f"""# Referência HTTP individual

{notation} O primeiro acesso de cada roteiro é separado. Ele é frio em relação à rota/usuário, mas não implica cache de disco limpo ou worker recém-iniciado para todas as rotas. A captura de trace aumenta custo e é usada para diagnóstico, fora dos degraus principais.

{table(["Rota","n","Mínimo ms","Média ms","P50","P90","P95","P99","Máx","Django med.","SQLite med.","Bytes méd."],base_rows)}

{table(["Rodada","Perfil","Primeiro acesso","ms","Django","SQLite","Bytes"],cold)}

{out_links}
""")
    md("TESTE_CARGA_PROGRESSIVA",f"""# Carga HTTP progressiva

{phase_rows(progressive)}
Os contadores distinguem usuários virtuais, sessões autenticadas e requisições em voo. As métricas usam somente a fase estável; a fase de drenagem é registrada no CSV. Um HTTP 200 vazio, arquivo malformado em amostra validada, redirecionamento de login indevido ou resposta JSON inconsistente é tratado como falso sucesso funcional.

{table(["Degrau","Comprovação de meta","P95 acima da meta","Sem p95 suficiente"],[
    (s["label"],"sim" if ok else "não demonstrada",", ".join(poor) or "—",", ".join(missing) or "—")
    for s,ok,poor,missing in findings if s["round"]=="PROGRESSIVO"])}

{out_links}
""")
    md("TESTE_CARGA_LEITURA_ESCRITA",f"""# Composição de leitura e escrita

{phase_rows(mixes)}
{table(["Cenário","Alvo escrita","Leituras","Escritas","% real","GET/POST estável","Confirmações na rodada"],[
    (s["label"],f(s["write_target"]*100,0)+"%",s["business_mix"].get("read",0),s["business_mix"].get("write",0),
     f(100*s["business_mix"].get("write",0)/max(sum(s["business_mix"].values()),1))+"%",
     json.dumps(s["http_mix"]),s["integrity"].get("confirmed_movements","—")) for s in mixes])}

A proporção de negócio exclui autenticação e privilegia perfis com competência para pagamento. C06 utiliza apenas Financeiro e Suprimento. Escrita é um novo pagamento parcial de R$ 0,25 no ledger, com chave própria e conferência contra o estado final. A mistura representa esse caminho, não uma distribuição estatística de todos os cadastros da empresa. A conciliação por etapa em COMPOSICAO é acumulada na cópia da rodada.
""")
    md("TESTE_ESTRESSE_SISTEMA",f"""# Teste de estresse

{phase_rows(stress)}
As etapas de estresse são curtas e condicionadas à recuperação válida do spike. O degrau de 100 só é iniciado se o de 50 não parar por segurança, tiver erro inferior a 1% e mantiver P95 abaixo de 5 s. Níveis de 150, 200, 300 e 500 estão no planejamento e só deveriam avançar após evidências das fases precedentes. Os resultados não constituem promessa de capacidade.

{status_note} {out_links}
""")
    md("TESTE_PICOS_UTILIZACAO",f"""# Picos e recuperação

{phase_rows(spike)}
O mesmo processo WSGI e a mesma cópia em arquivo foram usados ao longo das fases. O piloto de pico usa 5 → 30 → 5 clientes, com novas sessões após cada transição. Isso inclui custo de autenticação no início do degrau e representa chegada de uma nova onda de carga. Os valores da fase estável são comparados separadamente da rampa.
""")
    md("TESTE_RESISTENCIA_SOAK",f"""# Resistência e tendência temporal

{phase_rows(soak)}
{table(["Estágio planejado","Status desta execução"],[
    (str(x["usuarios"])+" UV por "+str(x["estavel_s"]//60)+" min",
     next((s.get("stop_reason") or ("concluído" if s["complete"] else "parcial")
           for s in soak if s["users"]==x["usuarios"] and s["requested_s"]==x["estavel_s"]),"não executado"))
    for x in plan.get("soak",[])])}

O gráfico temporal mostra RSS e CPU durante a carga sustentada. Presença de tendência de memória exige observar a série, GC e fase de warmup. Um período de 30 minutos não demonstra estabilidade por várias horas. Os tempos maiores permanecem parametrizáveis. {out_links}
""")
    if soak:
        def resource_window(stage, last=False):
            data = [item for item in resources[(stage["round"],stage["label"])]
                    if item["elapsed"] >= (stage.get("ramp_s",0)+60)]
            window = data[-12:] if last else data[:12]
            return (
                f(statistics.median(sum(p.get("rss_bytes",0) for name,p in r["processes"].items()
                     if name.startswith("worker"))/2**20 for r in window)) if window else "—",
                f(statistics.mean(r.get("cpu_pct",0) or 0 for r in window)) if window else "—",
                f(window[-1]["db_bytes"]/2**20) if window else "—"
            )
        target=out/"TESTE_RESISTENCIA_SOAK.md"
        with target.open("a",encoding="utf-8") as stream:
            stream.write("\n"+table(["Etapa","Janela","RSS mediano MiB","CPU host média %","DB MiB"],[
                (s["label"],label,*resource_window(s,last)) for s in soak
                for label,last in (("Primeiro minuto após aquecimento",False),("Último minuto",True))
            ]))
            comparison=[]
            for s in soak:
                stable=[r for r in requests[(s["round"],s["label"])] if r["phase"]=="steady"]
                start=s.get("ramp_s",0)
                end=start+s.get("steady_s",0)
                for name,lo,hi in (("Primeiros cinco minutos",start,min(end,start+300)),
                                   ("Últimos cinco minutos",max(start,end-300),end)):
                    block=[r for r in stable if lo<=float(r["elapsed"])<hi]
                    durations=sorted(float(r["ms"]) for r in block)
                    errors=sum(r["outcome"] in ("technical","functional") for r in block)
                    comparison.append((s["label"],name,len(block),f(len(block)/max(hi-lo,.01),3),
                        f(percentile(durations,.95)),errors,sum(r.get("created")=="True" for r in block)))
            stream.write("\n"+table(["Etapa","Janela","HTTP","req/s","P95 ms","Erros","Pagamentos confirmados"],comparison))
            if soak_errors:
                stream.write("\n## Falhas registradas na resistência\n\n"+table(
                    ["Etapa","Rota","Método","HTTP","Exceção do cliente","Latência ms","Locks"],soak_errors)+
                    "\nAs respostas HTTP 500 em pagamentos não trouxeram um erro de lock interceptado. "
                    "O traceback dessas respostas não foi coletado, portanto sua causa permanece aberta. "
                    "O balanço final conciliou os movimentos efetivamente registrados. A interrupção ocorreu pela regra de segurança "
                    "da janela móvel, mesmo com taxa acumulada inferior ao limite. A rodada não completou a duração estável prevista.\n")
            stream.write("\nA aplicação e o gerador compartilham o host. A contagem de conexões SQLite abertas não foi "
                         "medida pelo sistema operacional; threads e requisições em voo foram coletadas. "
                         "Uma tendência de RSS depende de confirmação com mais de uma duração de soak.\n")
    md("TESTE_CONCORRENCIA_FINANCEIRA",f"""# Concorrência financeira e operacional

Barreiras liberam requisições com sessões próprias e operações Django com conexões independentes. Os testes HTTP acionam a autorização e o CSRF de cada ação. A alteração de observação do calendário e testes de decisão em ciclo chamam os serviços ou ORM do cenário descartável, com essa diferença registrada no JSON.

{table(["Rodada","Caso","Resultado","Estado observado"],audit)}
Casos verdes: {conc_ok} de {len(audit)} executados. Uma recusa prevista é aceita apenas quando as verificações de estado do cenário confirmam atomicidade, identidade fiscal e critérios de autorização. Os casos verificam também anexos e arquivos gerados. Um 302 sem alteração real não é aceito como confirmação de mutação.

Na primeira tentativa, o formulário de arquivamento/cancelamento não continha a confirmação obrigatória e o roteiro auxiliar de liderança referenciava diretamente a liderança nula de um contrato guarda-chuva. Ambos os problemas do roteiro foram corrigidos e as evidências iniciais foram preservadas. Os ensaios completos posteriores no modo DELETE e WAL testaram os fluxos por barreira, com perfis e projetos compatíveis.

{table(["Rodada","Aprovados","Falhas/bloqueios","Integridade física","FK","Movimentos existentes alterados"],[
    (label, item["checks"].get("passed","—"),item["checks"].get("failed_or_blocked","—"),
     item["checks"].get("integrity","—"),item["checks"].get("fk_errors","—"),
     item["checks"].get("ledger_lost_or_changed","—"))
    for label,item in cases.items()])}

{table(["Arquivo","Verificação final"],[(label,json.dumps(item["checks"],ensure_ascii=False)) for label,item in cases.items()])}

## Recuperação de uma NF independente

{table(["Origem da evidência","HTTP no reenvio normal","NF confirmada","NF do outro projeto preservada","Caso aprovado"],[
    (r.get("source","—"),r.get("http",{}).get("status","—"),r.get("success","—"),
     r.get("existing_invoice_preserved","—"),r.get("valid","—")) for r in recovery_checks])}

Este ensaio demonstra os interleavings exercitados. Ele não prova inexistência de condições de corrida em todo o sistema.
""")
    md("TESTE_CONTENCAO_SQLITE",f"""# SQLite · Contenção e configuração

{phase_rows(experiments)}

## Processos independentes

{table(["Journal","Timeout s","Par","Contender ms","BEGIN ms","COMMIT ms","Código SQLite","Integridade"],[
    (r["mode"],r["busy_seconds"],r["case"],f(other["elapsed_ms"]),f(other["begin_ms"]),
     f(other["commit_ms"]),other["sqlite_code"] or "—",r["integrity"])
    for r in sqlite for other in r["outcome"] if other["role"]==r["case"].split("/")[1]])}

O caso com escrita retida compara aquisição pelo segundo escritor. O caso com leitura retida compara quanto o commit precisa esperar com DELETE ou se progride enquanto o leitor mantém sua visão anterior com WAL. O timeout baixo reproduz SQLITE_BUSY sob espera controlada. Uma diferença nesse experimento não é ganho de desempenho automaticamente replicável na mistura HTTP.

## Transações no fluxo real de pagamento instrumentado

{table(["Amostras","Django, mediana","SQLite trace, mediana","BEGIN","COMMIT","ROLLBACK","Tempo mediano até início de COMMIT/ROLLBACK"],
    [(len(write_trace),trace_median("django"),trace_median("sqlite"),
      int(sum(float(r.get("begin") or 0) for r in write_trace)),
      int(sum(float(r.get("commit") or 0) for r in write_trace)),
      int(sum(float(r.get("rollback") or 0) for r in write_trace)),
      trace_median("transaction_ms")+" ms")] if write_trace else [])}

A janela transacional acima vai do callback de trace BEGIN ao callback de trace COMMIT/ROLLBACK; o tempo de execução do próprio commit pode estar fora dessa janela. O laboratório de contenção mede separadamente o tempo de commit e espera de lock. A instrumentação não integra a curva de capacidade.

Os parâmetros de busy timeout, threads, workers e journal foram aplicados somente às cópias de ensaio. O teste não reduziu durabilidade, não desativou constraints e não mudou gatilhos. Aumentar workers não permite dois escritores SQLite simultâneos no mesmo arquivo. Altera a capacidade de concorrer pelas transações e pode aumentar latência ou a taxa de rejeição. Se houver bloqueios de ORM, o registro do worker indica o evento interceptado. Bloqueios escondidos atrás de mensagens de negócio ou ocorridos em código SQLite nativo não devem ser inferidos como mensurados.

## Falhas técnicas dos cenários determinísticos

{table(["Rodada","Caso","HTTP","Locks interceptados"],deterministic_errors)}

A repetição do cadastro concorrente de NFs envolve duas sessões autorizadas. A integridade física e os invariantes financeiros são verificações distintas da disponibilidade da operação.

{out_links}
""")
    md("TESTE_ESCALABILIDADE_VOLUME",f"""# Volume de dados e escala

{phase_rows(volume)}
{table(["Rodada","BMs","UV","Rota","n","P50 ms","P95 ms","Maior ms","Bytes méd.","HTTP","Erros"],[
    (s["round"],s["volume"],s["users"],r["name"],r["count"],f(r["p50_ms"]),f(r["p95_ms"]),f(r["max_ms"]),
     f(r["mean_bytes"],0),json.dumps(r["http"]),f(rate(r))+"%")
    for s in volume for r in s["routes"] if r["kind"]=="rota"])}

As latências de respostas HTTP 500 indicam tempo até a falha, não velocidade da funcionalidade. O gráfico de previsão por volume inclui somente amostras válidas. Diagnóstico separado:

{table(["BMs","Exceção","Mensagem","Integridade"],[
    (x["volume"],x.get("exception") or "—",x.get("message") or "—",x["integrity"]) for x in diagnoses])}

{diagnostic_note}

## Política financeira declarada pelo código

{phase_rows(policy_probe)}
{table(["Rota","n","P50 ms","Máximo ms"],[
    (r["name"],r["count"],f(r["p50_ms"]),f(r["max_ms"])) for s in policy_probe for r in s["routes"] if r["kind"]=="rota"])}

O teste aumenta projetos, fornecedores, contratos, OS, BMs e NFs. Os tamanhos representam cenários distintos e variam também a dispersão da carga por projeto. Uma rodada de lista em 25 mil BMs não demonstra viabilidade de previsão completa no mesmo tamanho. Nas áreas mais custosas, a amostra separa uma requisição por vez e registra honestamente a ausência de P95/P99. A referência anterior da Diretoria com 10 mil BMs é histórica e não se confunde com essa distribuição ou com uma rodada instrumentada.

A progressão inicial ocorreu em 16/12/2026 e parte das medições de volume em 17/12/2026 após a retomada. A janela do calendário de pagamento usada nas requisições e as datas das fixtures são reproduzíveis, mas relógio do aplicativo, processos e carga externa do host podem variar entre dias.

{reference} · {out_links}
""")
    md("TESTE_INTEGRIDADE_POS_CARGA",f"""# Integridade e conciliação pós-carga

{table(["Rodada","Etapa","Novos movimentos","Centavos líquidos novos","Perdas/mudanças","Duplicidades","Verificação"],[
    (s["round"],s["label"],s["integrity"].get("new_movements","—"),s["integrity"].get("cash_delta_cents","—"),
     s["integrity"].get("ledger_lost_or_changed","—"),s["integrity"].get("duplicate_confirmations","—"),
     "; ".join(s["integrity"].get("issues",[])) or ("reconciliado" if s["complete"] else "parcial"))
     for s in stages])}

Os arquivos before/after registram integrity_check, foreign_key_check, schema e triggers, ledger de centavos, somas bruto/líquido, saldo ativo e apropriação por projeto/contrato/OS. Nos cenários de escrita, o conjunto de movimentos incrementais deve coincidir com os IDs adquiridos nas respostas e a variação de caixa e saldo deve ser a soma dos centavos esperados. Leitura semântica e estado resultante são critérios de sucesso.

Rodadas/etapas reconciliadas sem ressalvas: {verified_storage}. Rolagem de saldo e movimentos da campanha principal: {all_financial} movimentos novos reconciliados ou identificados nos deltas de rodada. Casos determinísticos têm verificações próprias e números independentes. Controles de acesso: {access}. Perdas ou mudanças em movimentos existentes no ensaio determinístico: {dup}. Relatórios com divergência: {", ".join(unsafe) or "nenhum entre etapas consolidadas"}.

Confirmações de movimento indevidamente repetidas no roteiro de pagamentos da campanha principal: {duplicates}. Os testes de liquidação repetida e reenvio de uma chave idempotente conferem separadamente número de movimentos e saldo.

## Identidades e apropriação por projeto

{table(["Rodada","NFs de origem","Identidades alteradas","Novas NFs","Duplicidades candidatas","Referências de arquivo ausentes","Escopos divergentes","OK"],[
    (r["round"],r["original_nf_count"],r["original_identity_changes"],r["new_nf_count"],len(r["duplicate_candidates"]),
     len(r["missing_referenced_documents"]),r["incorrect_allocation_count"],r["ok"]) for r in scope_proof])}

O verificador complementar compara campos fiscais persistidos, identificação de projeto/contrato/OS, documentos referenciados e deltas de movimentos por escopo. Os cenários determinísticos que criam NFs têm verificações específicas para os novos registros.

{table(["Conjunto de réplicas","Bancos","Arquivos referenciados","Não referenciados (candidatos)","Referências ausentes"],[
    (r["dataset"],r["databases"],r["referenced"],len(r["unreferenced_candidates"]),len(r["missing_references"]))
    for r in storage_proof])}

Arquivos não referenciados são candidatos de investigação no próprio diretório sintético compartilhado entre as rodadas. Nenhum arquivo foi removido como consequência desta verificação.
""")
    md("RELATORIO_CONSUMO_RECURSOS",f"""# Recursos do host, gerador e servidor

{table(["Rodada","Etapa","UV","Pico CPU host %","Pico RSS workers MiB","RAM livre mín GiB","Pico HTTP em voo"],[
    (s["round"],s["label"],s["users"],f(s.get("peak_cpu_pct")),f((s["worker_peak_rss"] or 0)/2**20),
     f((s.get("ram_min_available") or 0)/2**30),s.get("peak_inflight","—")) for s in stages])}

Os CSVs de requisições e JSONs de amostras incluem CPU por processo em unidades de um núcleo, threads, RSS, memória disponível, paginação, bytes de I/O do host e dos processos, disco restante, tamanho do SQLite e sidecars. Contadores de host incluem atividades não relacionadas. A diferença entre dois contadores de I/O é uma estimativa de bytes de host/processo, não atribuição de custo a determinada consulta. O cliente e o servidor compartilham CPU, disco e RAM. Sem métricas de rede fora de loopback ou latência física do dispositivo.

{table(["Rodada","Etapa","Máx CPU dos workers (% de um núcleo)","Leitura host MiB","Escrita host MiB","Crescimento DB MiB"],[
    (s["round"],s["label"],f(max((sum(v.get("cpu_pct_one_core",0) or 0 for k,v in x["processes"].items()
                   if k.startswith("worker")) for x in resources[(s["round"],s["label"])]),default=0)),
     f(((resources[(s["round"],s["label"])][-1].get("host_read_bytes") or 0)-(resources[(s["round"],s["label"])][0].get("host_read_bytes") or 0))/2**20),
     f(((resources[(s["round"],s["label"])][-1].get("host_write_bytes") or 0)-(resources[(s["round"],s["label"])][0].get("host_write_bytes") or 0))/2**20),
     f((resources[(s["round"],s["label"])][-1]["db_bytes"]-resources[(s["round"],s["label"])][0]["db_bytes"])/2**20))
     for s in stages if resources[(s["round"],s["label"])]])}

{out_links}
""")
    b=[r for s in baseline for r in s["routes"] if r["kind"]=="rota"]
    b_by_name={r["name"]:r for r in b}
    issues=[
        ("G00","Cadastro fiscal concorrente","Nos ensaios DELETE e WAL, os casos de mesma NF e de projetos independentes produziram HTTP 500 e SQLITE_BUSY; no cenário de mesma identidade fiscal restou uma NF.",
         "Alta · disponibilidade operacional","gestao_contratos/views.py:12357, :12450; workflows.py:35",
         "Caracterizar a aquisição de escrita e o tratamento de conflitos transacionais. Usar teste de reenvio normal com estado, histórico e autorização conferidos; evitar gravações financeiras duplicadas."),
        ("G01","Previsão e ciclos",f"Ref. 384 BMs, média observada {f(b_by_name.get('previsao',{}).get('mean_ms'))} ms. "
          f"Maior tempo da matriz: {worst[1]['name']+' '+f(worst[1]['max_ms'])+' ms' if worst else '—'}.",
          "Alta","gestao_contratos/views.py:11154, :11178, :11231; bm_cycles.py:97 e :351",
          "Separar trace de UDF/ORM e custo de template; testar paridade sob escrita concorrente."),
        ("G02","Indicadores e propriedades ORM",f"Referência HTTP avaliada no volume 384 ({f(b_by_name.get('indicadores',{}).get('mean_ms'))} ms de média).",
          "Moderada","gestao_contratos/views.py:2515; models.py · Indicadores",
          "Medir relações e agregações por propriedade. Retirar redundância somente com equivalência de valores e ordem."),
        ("G03","SQLite, serialização de escrita",f"{lock_count} eventos interceptados nas etapas HTTP de carga; {int(deterministic_locks)} em falhas técnicas dos pares. Compare os códigos no laboratório.",
          "Alta sob escrita","gestao_contratos/payment_services.py:31; financial_audit.py",
          "Medir tempo de BEGIN e COMMIT, retry autorizado e reconciliar toda escrita."),
        ("G04","Exportações e documentos",f"XLSX de contas {f(b_by_name.get('xlsx-contas',{}).get('mean_ms'))} ms; consideram payloads e custos distintos.",
          "Moderada","gestao_contratos/financial_exports.py; bm_forecast_exports.py; views.py · replace_placeholders_in_docm",
          "Isolar montagem, SQL, escrita Office e volume efetivo. Usar identidade de células e ZIP."),
        ("G05","Limite do processo e fila WSGI",f"Pico medido de {f(cpu_peak)}% de CPU total e {f(ram_peak)} MiB dos workers; observar CPU de processo e filas.",
          "Hipótese condicionada","tests_performance/server.py · configuração de workers e threads",
          "Comparar processos com a mesma mistura, respeitando contenção de escritor e RSS."),
        ("G06","Transferência de HTML",f"Previsão com 384 BMs, bytes médios no baseline {f(b_by_name.get('previsao',{}).get('mean_bytes'),0)}.",
          "Moderada","gestao_contratos/templates/gestao_contratos/previsao_pagamentos.html",
          "Separar payload, compressão do proxy e DOM de latência local. Ensaiar em navegador e destino."),
    ]
    if diagnostic_note:
        issues.insert(1,("G07","Limite de expressão SQLite na previsão",diagnostic_note,
                         "Alta · indisponibilidade por volume","gestao_contratos/views.py:11302–11429 · prefetch de OS",
                         "Avaliar carregamento em lotes mantendo filtros, ordenação e relações; testar conjuntos com mais de mil relacionados e visibilidade concorrente."))
    if soak_errors:
        issues.insert(1,("G08","Degradação durante resistência",f"{len(soak_errors)} erros na rodada de resistência, interrompida pela regra de segurança. "
                         "Timeouts de previsão e HTTP 500 de pagamento registrados. A causa dos 500 segue em aberto.",
                         "Alta · estabilidade","evidencias/SOAK/SOAK/requests.csv",
                         "Reproduzir com captura de exceções e identificação de requisição, acompanhar tempo por fase e reconciliar movimentos confirmados antes de ampliar a duração."))
    md("MATRIZ_GARGALOS_DESEMPENHO","# Gargalos e hipóteses\n\n"+table(
        ["ID","Funcionalidade","Evidência","Gravidade","Caminho","Recomendação e verificação"],issues)+
        "\nLatência e contadores são observações. Causa em CPU, fila, templates ou consulta é hipótese quando o custo ainda não foi isolado. "+out_links+
        "\n\n## cProfile separado da capacidade HTTP\n\n"+
        table(["Perfil","Chamadas","Tempo de profiling s","Bytes","Detalhe"],[
            (name,x["calls"],f(x["profile_seconds"]),x["bytes"],f"[Perfil](evidencias/PROFILE/{x['profile']})")
            for name,x in profiles.items()])+
        "\n"+table(["Perfil","Função no perfil","Chamadas","Tempo cumulativo s"],profile_parts)+
        "\nTempos cumulativos incluem chamadas aninhadas e não devem ser somados para reconstruir a duração da requisição.")
    md("MATRIZ_CAPACIDADE_OPERACIONAL",f"""# Capacidade operacional por evidência

{table(["Métrica","Resultado"],[
    ("Capacidade sustentável para a mistura avaliada",cap_text),
    ("Capacidade máxima com execução observada",max_text),
    ("Maior throughput estável",f"{f(total(peak_rps)['rps'],3)} req/s em {peak_rps['label']}" if peak_rps else "—"),
    ("Primeiro desvio de P95 local observado na progressão/estresse",
     (f"{degradations[0][0]['label']} · {degradations[0][1]} · {f(degradations[0][2])} ms"
      if degradations else "não comprovado ou amostra insuficiente")),
    ("Interrupção por limite de segurança",", ".join(s["label"] for s in stopped) or "nenhuma interrupção registrada por esse critério"),
    ("Ponto de falha por volume",diagnostic_note or "não observado"),
])}

{decline_10_20}

{table(["UV","Meta operacional comprovada no valor exato","Evidência e limite"],[
    (n,"sim" if any(s["users"]==n and ok for s,ok,_,_ in findings) else "não demonstrada",
     ", ".join(s["round"]+"/"+s["label"] for s in stages if s["users"]==n) or "não executado com esse número exato")
     for n in (10,25,50,100,200)])}

Um degrau incompleto ou que viola critérios provisórios participa da capacidade máxima observada, sem valer como capacidade sustentável. Um pico de requisições em voo mede trabalho simultâneo no cliente, incluindo espera em fila. As métricas por perfil e rota encontram-se nos summaries da evidência. {out_links}
""")
    md("RECOMENDACOES_INFRAESTRUTURA",f"""# Recomendações de infraestrutura

| Demanda alvo | Referência e passo verificável |
|---|---|
| 10 UV | Comparar esquema 1×8 com 2×4 de modo pareado e conferir p95 de previsão, painel e lock de escrita. O consumo do gerador deve ser distinguido. |
| 25 UV | Repita em 25 UV de forma explícita, próximo aos picos medidos. Separe gerador, servidor e coleta do navegador em ambiente semelhante à publicação. |
| 50 UV | Só considere configuração sustentada após verificação das metas por rota e uma janela de resistência; um estresse curto mede degradação e recuperação. |
| 100 UV | Exige teste de capacidade dedicado com distribuição de tarefas, I/O e limite de sessões. Não usar números do host local para dimensionar o destino diretamente. |
| 200 UV | Sem projeção numérica comprovada. Use capacidade por worker medida sob as mesmas rotas antes de dimensionar processamento, fila e disco. |

Manter SSD/localidade do banco quando confirmados, monitorar tempo de escrita, lock, tamanho de WAL, disco disponível e backups. Uma restauração de backup em cópia representativa tem precedência sobre adoção de WAL em produção. Não recomendar timeout tão curto que transforme espera transitória em rejeição permanente. Fixar P95 por rota e alertas separados de erros de integridade e resultado de negócio.

SQLite deve ser avaliado pelo tempo em transação, mistura de escrita e latência das consultas mais pesadas. PostgreSQL só deve entrar em ensaio comparativo se o volume real de gravadores concorrentes e os bloqueios persistirem após reduzir trabalho por transação e confirmar recuperação. O ensaio não mede troca de banco; não há capacidade PostgreSQL comprovada. Redis e Celery dependem de métricas específicas de cache ou fila de arquivos e submissão inadiável. Balancear workers não elimina contenção no arquivo SQLite.

O host local usado para comparação tem {host.get("physical","—")} núcleos físicos, {host.get("logical","—")} lógicos e
{f((host.get("ram_total_bytes") or 0)/2**30)} GiB de RAM. A telemetria mostra pico de {f(cpu_peak)}% de CPU do host e
{f(ram_peak)} MiB de RSS somado dos workers nos cenários realizados. Isso é uma caracterização, não uma especificação de compra.

As etapas de escrita intensiva de dez usuários incluem comparação 1 processo × 8 threads em DELETE e WAL, além de 2 processos × 4 threads em WAL. A configuração com dois processos é uma alternativa para ensaio pareado dos painéis e previsão, mantendo o armazenamento local NVMe. O monitoramento não indicou uma reserva de RAM inferior ao limite de segurança nas etapas concluídas; elevar RAM sem evidência de pressão de memória não resolve o custo de consulta e renderização. Para os volumes com prefetch que atingem limite de expressão, a correção no caminho de leitura é prévia a qualquer dimensionamento de hardware por volume.
""")
    md("PLANO_OTIMIZACAO_POS_TESTE_CARGA", """# Plano pós-teste de carga

| Prioridade | Trabalho | Condição de aceite |
|---|---|---|
| 1 | Tratar o erro técnico no cadastro concorrente de NFs com validação de conflito, atomicidade e reenvio | Estado e histórico corretos em mesma identidade fiscal e projetos independentes; ação recuperável sem duplicação |
| 1 | Reproduzir HTTP 500 de pagamento e degradação no soak com captura de exceções e identificação de requisições | Causa isolada, recuperação conciliada e nova resistência sem acionamento do limite de segurança |
| 2 | Profilar previsão/ciclos, SQL nativo, template e payload em volume realista | Melhorar P95 sem mudar data vigente, decisão, agrupamento, escopo de acesso ou centavos |
| 3 | Medir agregações repetidas nas propriedades de indicadores | SQL, impacto no HTML, testes de concorrência e equivalência sobre série/total |
| 4 | Identificar transações mais longas no ledger, medir busy timeout e WAL | Sem perda, duplicação ou alteração fiscal; confirmar benefício na resposta HTTP |
| 5 | Ensaiar exportações e limiares de geração síncrona | Resultado de célula e DOCM idêntico; medir tempo e memória por tamanho |
| 6 | Homologar WSGI/proxy e recuperação de backup no ambiente representativo | Benchmark com host de carga dedicado, TLS/estáticos e cenário de restauração |
| 7 | Avaliar migração e filas diante de demanda comprovada | Comparação pareada, plano de migração, rollback e aprovação para mudanças de arquitetura |

O trabalho de desempenho nesta rodada é evidência para decisão. Nenhuma dessas intervenções é aplicada no código do sistema pela bateria de teste.
""")
    md("RESUMO_EXECUTIVO_TESTE_CARGA",f"""# HidroGestão · Carga, concorrência e escalabilidade

{table(["Indicador","Resultado"],[
    ("Capacidade sustentável",cap_text),("Capacidade máxima testada",max_text),
    ("Primeiro limite de p95 observado",f"{degradations[0][0]['label']} · {degradations[0][1]}" if degradations else "não demonstrado por amostra"),
    ("Ponto de saturação observado", "Entre 10 e 20 UV na progressão com a mesma mistura" if decline_10_20 else "não demonstrado"),
    ("Maior throughput",f"{f(total(peak_rps)['rps'],3)} req/s em {peak_rps['round']}/{peak_rps['label']}" if peak_rps else "—"),
    ("Tempo médio global fora da autenticação",f(statistics.mean(latency))+" ms" if latency else "—"),
    ("P95/P99 global das amostras agrupadas",f"{f(percentile(latency,.95))}/{f(percentile(latency,.99))} ms"),
    ("P95/P99 por rota e perfil","Ver summary.json por etapa. — indica amostra insuficiente."),
    ("Erro técnico/funcional na maior carga",f(rate(total(maximum)))+"%" if maximum else "—"),
    ("Erros técnicos no conjunto HTTP medido",f"{measured_technical}/{measured_http} ({f(100*measured_technical/max(measured_http,1))}%)"),
    ("Erros funcionais no conjunto HTTP medido",f"{measured_functional}/{measured_http} ({f(100*measured_functional/max(measured_http,1))}%)"),
    ("Resistência", " / ".join(f"{f(s['steady_s'])} s estáveis · {s.get('stop_reason') or 'concluída'} · {len(soak_errors)} erros registrados no ensaio" for s in soak) or "pendente"),
    ("Picos CPU e RSS workers",f"{f(cpu_peak)}% total, {f(ram_peak)} MiB"),
    ("Bloqueios ORM observados",f"{lock_count} nas etapas HTTP; {int(deterministic_locks)} em falhas determinísticas"),
    ("Rodadas/etapas com problema de integridade",", ".join(unsafe) or "nenhum entre os deltas consolidados"),
    ("Conciliação determinística",f"{conc_ok} de {len(audit)} casos aprovados; {dup} movimentos existentes perdidos/alterados"),
    ("Pagamentos indevidamente duplicados na campanha",duplicates),
    ("Perda de dados financeiros preexistentes", f"{dup} movimentos existentes perdidos ou alterados nos casos determinísticos; nenhuma divergência nos deltas consolidados" if not unsafe else f"{dup} movimentos existentes perdidos ou alterados; verificar as rodadas com divergência"),
    ("Acessos indevidos",access),
    ("Rota mais lenta em referência/volume",worst[1]["name"]+" · "+f(worst[1]["max_ms"])+" ms em "+worst[0]["round"] if worst else "—"),
    ("Principal gargalo","Previsão de pagamentos, carregamento das OS e processamento repetido de ciclos/estados"),
    ("SQLite",f"Limite de escritor observado no experimento DELETE/WAL. Rodadas HTTP destacam a dependência da proporção de escritas."),
    ("Migração de banco","Demanda e ganho em PostgreSQL ainda não demonstrados")
])}

## Execução e limites

{len(stages)} etapas HTTP registradas, {len(verified)} concluídas e {len(stopped)} com interrupção em fase medida. Duas tentativas de volume iniciadas antes da retomada foram descartadas da curva de desempenho. A tabela de planejamento discrimina degraus omitidos e tempo de execução. Evidências complementares incluem {len(sqlite)} provas SQLite com processos independentes e Locust {"executado com sucesso" if locust else "sem execução concluída"}. A capacidade é específica do host, dos workers, da cópia em arquivo e das rotas testadas.

{table(["Locust","HTTP","Falhas","Média ms","P95 ms","P99 ms","req/s"],[
    (tag,row["Request Count"],row["Failure Count"],f(float(row["Average Response Time"])),row["95%"],
     row["99%"] if int(row["Request Count"])>=100 else "—",f(float(row["Requests/s"]))) for tag,row in locust_stats])}

## Parecer

- **Desempenho e escala.** {cap_text}. A previsão concentra custo na combinação de SQL nativo, iteração de estados e render. Os indicadores exibiram consultas agregadas relevantes no fixture de referência. Priorize a previsão, as propriedades repetidas e o tamanho de resposta.
{diagnostic_note}
- **Estabilidade e recuperação.** Compare fases de pico e retorno no mesmo worker. A resistência disponível consta no relatório de soak. Não extrapole durações não ensaiadas.
- **Concorrência e integridade.** {conc_ok} de {len(audit)} casos aprovados na campanha determinística. Resultados não aprovados precisam de reprodução com o cenário preservado antes de mudanças funcionais. A consistência fiscal foi conferida em centavos, não inferida de status HTTP.
- **Segurança e banco.** {access}. SQLite demonstrou contenção esperada sob escritor concorrente. Considere teste pareado de PostgreSQL se a demanda de escrita do ambiente representativo comprovar bloqueios e perda de capacidade.
- **Infraestrutura e capacidade.** Repita no destino com gerador separado, mesmo proxy/TLS, volume e papéis autorizados. A infraestrutura observada é {host.get("processor","—")} e {f((host.get("ram_total_bytes") or 0)/2**30)} GiB de RAM. Um degrau curto fora da meta não é capacidade sustentada.

O checkout de produção da aplicação não recebeu intervenções. Schema, dados e serviços usados nos ensaios pertencem às cópias. {out_links}

## Cobertura de execução

{table(["Família","Planejamento","Efetivamente executado"],family_rows)}

As rodadas progressivas L05–L10 e níveis de estresse superiores a 50 foram postergados na campanha: os degraus medidos já apresentaram degradação relevante da previsão e o critério para escalar o estresse além de 50 não foi atingido. O teste de previsão integral da expansão de 25 mil BMs foi adiado pela falha em volume inferior. A amostra de maior volume é composta por listagens selecionadas. As rodadas de resistência superiores à primeira exigem avaliação dedicada em ambiente representativo; a duração efetivamente medida está no relatório de soak.

{decline_10_20}

## Entrega e auditoria

{table(["Conferência","Resultado"],[
    ("HEAD",sources.get("head_after","—")),
    ("Arquivos de referência verificados",sources.get("hashed_reference_files","—")),
    ("Arquivos de referência iguais",sources.get("stable","—")),
    ("Diferenças operacionais/fontes",sources.get("changed_operational_or_source",[])),
    ("Bytecode alterado",sources.get("cache_changed",[]))
])}

- [Matriz de capacidade](MATRIZ_CAPACIDADE_OPERACIONAL.md)
- [Concorrência financeira](TESTE_CONCORRENCIA_FINANCEIRA.md)
- [Matriz de gargalos](MATRIZ_GARGALOS_DESEMPENHO.md)
- [Contenção SQLite](TESTE_CONTENCAO_SQLITE.md)
- [Escalabilidade por volume](TESTE_ESCALABILIDADE_VOLUME.md)
- [Recursos e resistência](RELATORIO_CONSUMO_RECURSOS.md) · [Soak](TESTE_RESISTENCIA_SOAK.md)
- [Infraestrutura](RECOMENDACOES_INFRAESTRUTURA.md) · [Plano pós-teste](PLANO_OTIMIZACAO_POS_TESTE_CARGA.md)
""")
    save(evidence/"resumo.json",dict(stages=stages,safety=cases,sqlite_lab=sqlite,locust=locust_runs,
                             environment=env,campaign=campaign,resume=resume,interruption=interruption,
                             source_verification=sources,local_financial_policy=local_policy,
                             recovery=recovery_checks,profiles=profiles,diagnoses=diagnoses,
                             scope_verification=scope_proof,complementary_roles=role_probe))
    all_fixtures=fixtures+[read(p) for p in sorted((root/"concentrado").glob("fixture-*.json"))]
    save(evidence/"fixtures.json", [{k:v for k,v in x.items() if k not in
          {"login","projects","suppliers","contracts","orders","requests","bms","invoices","payable","without_nf"}} for x in all_fixtures])
    save(evidence/"environment.json",env)
    save(evidence/"campaign.json",campaign)
    save(evidence/"resume-results.json",resume)
    save(evidence/"source-verification.json",sources)
    save(evidence/"interruption.json",interruption)
    save(evidence/"scope-verification.json",scope_proof)
    save(evidence/"storage-verification.json",storage_proof)
    save(evidence/"post-results.json",post)
    from .run import export_rows
    export_rows(evidence/"metricas_por_rota.csv",[
        {"round":s["round"],"stage":s["label"],"volume":s["volume"],"users":s["users"],**r}
        for s in stages for r in s["routes"]
    ])
    interactive(out/"RELATORIO_CONSOLIDADO_TESTE_CARGA.html",stages,resources,requests,sqlite,baseline,
                progressive,mixes,volume,spike,soak)
    print(f"{len(stages)} etapas HTTP, {len(audit)} verificações concorrentes, {len(sqlite)} testes SQLite.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("--out", default=str(ROOT/"documentacao"/SLUG))
    opts = parser.parse_args()
    root = run_directory(opts.root)
    report(root,Path(opts.out).resolve())


if __name__ == "__main__":
    main()
