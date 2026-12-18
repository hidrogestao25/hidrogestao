"""Executa cenários HTTP apenas contra workers locais criados pelo próprio ensaio."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import csv
import json
import os
from pathlib import Path
from random import Random
import shutil
import sqlite3
import statistics
import subprocess
import sys
from threading import Event, Lock
from time import monotonic, perf_counter, sleep
from uuid import uuid4

from .http_client import Client
from .integrity import reconcile, save, snapshot
from .monitor import Monitor
from .sandbox import run_directory
from .scenarios import FINANCE, choose_read, payment, reads_for_baseline


def percentile(values, q):
    threshold = {0.50: 1, 0.90: 10, 0.95: 20, 0.99: 100}[q]
    if len(values) < threshold:
        return None
    index = (len(values) - 1) * q
    left = int(index)
    return round(values[left] + (values[min(left + 1, len(values) - 1)] - values[left]) * (index - left), 3)


def aggregates(rows, elapsed, resources):
    groups = defaultdict(list)
    for row in rows:
        groups[("rota", row["name"])].append(row)
        groups[("rota-perfil", row["name"]+"/"+row["role"])].append(row)
    groups["total", "todas"] = rows
    data = []
    for (kind, name), xs in groups.items():
        durations = sorted(r["ms"] for r in xs)
        statuses = Counter(r["outcome"] for r in xs)
        data.append({
            "kind": kind, "name": name, "count": len(xs), "rps": round(len(xs) / max(elapsed, .01), 3),
            "min_ms": round(durations[0], 3) if durations else None,
            "mean_ms": round(statistics.mean(durations), 3) if durations else None,
            "p50_ms": percentile(durations, .50), "p90_ms": percentile(durations, .90),
            "p95_ms": percentile(durations, .95), "p99_ms": percentile(durations, .99),
            "max_ms": round(durations[-1], 3) if durations else None,
            "outcomes": dict(statuses), "http": dict(Counter(str(r["status"]) for r in xs)),
            "locks": int(sum(r.get("lock", 0) for r in xs)), "bytes": sum(r["size"] for r in xs),
            "mean_bytes": round(statistics.mean(r["size"] for r in xs), 2) if xs else None,
        })
    samples = [r.get("cpu_pct") for r in resources if r.get("cpu_pct") is not None]
    avail = [r["ram_available_bytes"] for r in resources if r.get("ram_available_bytes") is not None]
    workers = [sum(p.get("rss_bytes", 0) for k, p in r["processes"].items() if k.startswith("worker")) for r in resources]
    return {"seconds": round(elapsed, 3), "routes": data, "peak_cpu_pct": max(samples, default=None),
            "worker_peak_rss": max(workers, default=None), "ram_min_available": min(avail, default=None)}


class Requests:
    def __init__(self):
        self.lock = Lock()
        self.inflight = 0
        self.peak_inflight = 0
        self.logged_in = 0
        self.rows = []

    def enter(self):
        with self.lock:
            self.inflight += 1
            self.peak_inflight = max(self.peak_inflight, self.inflight)

    def leave(self):
        with self.lock:
            self.inflight -= 1

    def add(self, row, start, steady):
        row["elapsed"] = round(monotonic() - start, 5)
        row["phase"] = "steady" if row["elapsed"] >= steady else "ramp"
        with self.lock:
            self.rows.append(row)


@contextmanager
def servers(root, box, database, threads, workers, busy, trace, engine, channel_timeout=120):
    processes, streams, configs = [], [], []
    try:
        for i in range(workers):
            dest = box.joinpath(f"worker-{i}.ready.json")
            logfile = box.joinpath(f"worker-{i}.log")
            stream = logfile.open("wb")
            streams.append(stream)
            cmd = [sys.executable, "-B", "-m", "tests_performance.server", str(root), str(database),
                   "--ready", dest.relative_to(root).as_posix(), "--threads", str(threads), "--engine", engine,
                   "--channel-timeout", str(channel_timeout)]
            if busy is not None:
                cmd += ["--busy", str(busy)]
            if trace:
                cmd.append("--trace")
            proc = subprocess.Popen(cmd, stdout=stream, stderr=subprocess.STDOUT)
            processes.append(proc)
        deadline = monotonic() + 80
        for i, proc in enumerate(processes):
            dest = box.joinpath(f"worker-{i}.ready.json")
            while not dest.exists():
                if proc.poll() is not None or monotonic() >= deadline:
                    raise RuntimeError(f"Worker sem prontidão: {box / f'worker-{i}.log'}")
                sleep(.2)
            configs.append(json.loads(dest.read_text(encoding="utf-8")))
        yield configs
    finally:
        for proc in processes:
            if proc.poll() is None:
                proc.terminate()
        for proc in processes:
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for stream in streams:
            stream.close()


def prepare(root, volume, tag, journal):
    manifest = json.loads((root / f"fixture-{volume}.json").read_text(encoding="utf-8"))
    box = root / "rodadas" / tag
    box.mkdir(parents=True, exist_ok=False)
    sql = box / "ensaio.sqlite3"
    shutil.copyfile(root / f"fixture-{volume}.sqlite3", sql)
    with sqlite3.connect(sql) as db:
        applied = db.execute("PRAGMA journal_mode="+journal).fetchone()[0]
        if applied.lower() != journal.lower():
            raise RuntimeError(f"SQLite retornou {applied} para {journal}.")
    return box, sql, manifest


def export_rows(path, rows):
    if not rows:
        return
    fields = sorted({key for item in rows for key in item})
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        writer.writerows(rows)


def stop_reason(resources, requests, workers):
    latest = resources[-1]
    if len(resources) >= 2 and latest["elapsed"] - resources[-2]["elapsed"] > 30:
        return "intervalo de telemetria superior a 30 s; possível suspensão ou interrupção do host"
    if any(not latest["processes"].get(f"worker{i}") for i in range(workers)):
        return "processo WSGI indisponível ou sem telemetria"
    if latest.get("ram_available_bytes", float("inf")) < latest.get("ram_total_bytes", 0) * .10:
        return "RAM disponível abaixo de 10%"
    if latest["available_disk_bytes"] < 2 * 2**30:
        return "menos de 2 GiB de disco disponível"
    if latest["sidecars_bytes"] > 512 * 2**20:
        return "sidecars SQLite acima de 512 MiB"
    if len(resources) >= 6 and all((r.get("cpu_pct") or 0) > 95 for r in resources[-6:]):
        return "CPU do host acima de 95% por 25 segundos"
    edge = latest["elapsed"]
    if edge >= 35:
        recent = [r for r in requests.rows if edge-30 <= r["elapsed"] <= edge]
        errors = sum(r["outcome"] in ("technical", "functional") for r in recent)
        previous = [r for r in recent if r["elapsed"] <= edge-10]
        previous_errors = sum(r["outcome"] in ("technical", "functional") for r in previous)
        if len(recent) >= 20 and errors / len(recent) > .05 and previous and previous_errors / len(previous) > .05:
            return "erros técnicos/funcionais acima de 5% na janela de 30 segundos"
    return None


def sample(monitor, apps, sql, elapsed, requests, users):
    item = monitor.sample(apps, sql)
    item.update(elapsed=round(elapsed, 3), completed_http=len(requests.rows),
                active_http=requests.inflight, sessions=requests.logged_in, target_users=users)
    return item


def stage(label, population, ramp, duration, writes, configs, data, sql, *, high=False, routes=None,
          timeout=90, read_delay=(0.8, 2.6), finance_only=False, checkpoint=None):
    start = monotonic()
    stop = Event()
    requests = Requests()
    resources = []
    monitor = Monitor()
    actors = data["login"]
    if finance_only:
        actors = [a for a in actors if a["role"] in FINANCE]
    if population > len(actors):
        raise ValueError("O cenário pede mais sessões próprias que usuários sintéticos disponíveis.")
    actors = actors[:population]
    eligible = sum(actor["role"] in FINANCE for actor in actors) / len(actors)
    write_chance = min(writes / eligible, 1.0) if eligible else 0.0
    apps = {"generator": os.getpid(), **{f"worker{i}": c["pid"] for i, c in enumerate(configs)}}

    def actor_loop(index, actor):
        if stop.wait(ramp * index / population):
            return
        port = configs[index % len(configs)]["port"]
        rand = Random(data["seed"] + index)
        client = Client(port, actor["role"], timeout=timeout, running=requests,
                        trace=configs[index % len(configs)]["trace"])
        try:
            login = client.login(actor["username"])
            for row in login:
                requests.add(row, start, ramp)
            if not client.cookies.get("sessionid"):
                return
            with requests.lock:
                requests.logged_in += 1
            while not stop.is_set():
                if actor["role"] in FINANCE and writes and rand.random() < write_chance:
                    row = payment(client, rand.choice(data["payable"]))
                else:
                    name, path, params = choose_read(actor["role"], data, rand, high=high, routes=routes)
                    row, _ = client.request(name, path, params=params)
                requests.add(row, start, ramp)
                if stop.wait(rand.uniform(*read_delay)):
                    break
        finally:
            client.close()

    reason = None
    last_checkpoint = -30
    with ThreadPoolExecutor(max_workers=population) as pool:
        jobs = [pool.submit(actor_loop, i, actor) for i, actor in enumerate(actors)]
        deadline = start + ramp + duration
        while monotonic() < deadline:
            current = sample(monitor, apps, sql, monotonic()-start, requests, population)
            resources.append(current)
            reason = stop_reason(resources, requests, len(configs))
            if checkpoint is not None and current["elapsed"] - last_checkpoint >= 30:
                with requests.lock:
                    counts = Counter(r["outcome"] for r in requests.rows)
                    balance = sum(r.get("created") is True for r in requests.rows)
                temporary = checkpoint.with_suffix(".tmp")
                save(temporary, dict(label=label, planned_s=duration, ramp_s=ramp, elapsed_s=current["elapsed"],
                        telemetry=current, peak_inflight=requests.peak_inflight,
                        outcomes=dict(counts), confirmed_movements=balance, stop_reason=reason))
                temporary.replace(checkpoint)
                last_checkpoint = current["elapsed"]
            if reason:
                break
            stop.wait(min(5, max(0, deadline - monotonic())))
        stop.set()
        for job in jobs:
            job.result()
    elapsed = monotonic() - start
    if reason is None and resources and elapsed - resources[-1]["elapsed"] > 120:
        reason = "intervalo superior a 120 s sem telemetria durante drenagem; rodada não sustentada"
    steady_elapsed = max(0, min(elapsed, ramp + duration) - ramp)
    for row in requests.rows:
        if row["elapsed"] > ramp + duration:
            row["phase"] = "drain"
    steady = [row for row in requests.rows if row["phase"] == "steady"]
    stats = aggregates(steady, steady_elapsed, resources)
    stats.update(label=label, users=population, authenticated=requests.logged_in, peak_inflight=requests.peak_inflight,
                 ramp_s=ramp, requested_s=duration, actual_s=round(elapsed, 3),
                 steady_s=round(steady_elapsed, 3), stop_reason=reason,
                 business_mix=dict(Counter(row["business"] for row in steady if row["business"] != "session")),
                 http_mix=dict(Counter(row["method"] for row in steady)), write_target=writes,
                 all_http=len(requests.rows), all_locks=int(sum(row["lock"] for row in requests.rows)))
    return stats, requests.rows, resources


def baseline(configs, data, sql, repeats, roles=None, selected=None, timeout=90):
    start = monotonic()
    requests = Requests()
    monitor = Monitor()
    apps = {"generator": os.getpid(), **{f"worker{i}": c["pid"] for i, c in enumerate(configs)}}
    roles_seen = set()
    resources = []
    interruption = None
    for actor in data["login"]:
        role = actor["role"]
        if role in roles_seen or (roles is not None and role not in roles):
            continue
        roles_seen.add(role)
        with client_session(configs[0]["port"], role, configs[0]["trace"], requests, timeout) as client:
            for row in client.login(actor["username"]):
                requests.add(row, start, 0)
            if not client.cookies.get("sessionid"):
                continue
            for name, path, params, kind in reads_for_baseline(role, data):
                if selected is not None and name not in selected:
                    continue
                for n in range(repeats + 1):
                    row, _ = client.request(name, path, params=params, kind=kind, capture=kind == "xlsx")
                    requests.add(row, start, 0)
                    row["phase"] = "first" if n == 0 else "warm"
                    resources.append(sample(monitor, apps, sql, monotonic()-start, requests, 1))
                    if row["status"] is None or row["ms"] > max(180_000, timeout*2000):
                        interruption = "timeout, desconexão ou intervalo excessivo; referência interrompida"
                        break
                if interruption:
                    break
        if interruption:
            break
    elapsed = monotonic() - start
    summary = aggregates([r for r in requests.rows if r["phase"] == "warm"], elapsed, resources)
    summary.update(label="BASE", users=1, authenticated=len(roles_seen), peak_inflight=requests.peak_inflight,
                   stop_reason=interruption)
    return summary, requests.rows, resources


@contextmanager
def client_session(port, role, trace, requests, timeout=90):
    client = Client(port, role, trace=trace, running=requests, timeout=timeout)
    try:
        yield client
    finally:
        client.close()


def run(opts):
    root = run_directory(opts.root)
    box, sql, data = prepare(root, opts.volume, opts.tag, opts.journal)
    before = snapshot(sql)
    save(box / "before.json", before)
    t0 = perf_counter()
    output = []
    all_rows = []
    timeout=max(120,opts.baseline_timeout+15) if opts.baseline else 120
    with servers(root, box, sql, opts.threads, opts.workers, opts.busy, opts.trace, opts.engine,
                 channel_timeout=timeout) as configs:
        print("READY", opts.tag, configs, flush=True)
        plans = opts.stage or [(opts.tag, opts.users, opts.ramp, opts.seconds, opts.writes)]
        if opts.baseline:
            plans = [("BASE", 1, 0, 0, 0)]
        for name, users, ramp, duration, writes in plans:
            if opts.baseline:
                result, rows, resources = baseline(configs, data, sql, opts.repeats, opts.roles, opts.routes,
                                                    opts.baseline_timeout)
            else:
                result, rows, resources = stage(name, users, ramp, duration, writes, configs, data, sql,
                    high=opts.high, routes=opts.routes, finance_only=opts.finance_only,
                    checkpoint=box / (name+"-progress.json"))
            current = dict(result, volume=opts.volume, workers=configs, journal=opts.journal, busy=opts.busy,
                           financial_policy=os.environ.get("HIDRO_LOAD_POLICY", "estrita"),
                           distribution=data["distribution"])
            output.append(current)
            all_rows.extend(rows)
            target = box / name
            target.mkdir(exist_ok=False)
            export_rows(target / "requests.csv", rows)
            save(target / "resources.json", resources)
            save(target / "summary.json", current)
            print("RESULT", name, json.dumps({"routes": [r for r in current["routes"] if r["kind"] == "total"],
                  "users": current["users"], "peak_inflight": current["peak_inflight"],
                  "stop": current.get("stop_reason")}, ensure_ascii=False), flush=True)
            after_stage = snapshot(sql)
            report = reconcile(before, after_stage, all_rows)
            save(target / "integrity-check.json", report)
            if report["issues"] or current.get("stop_reason"):
                break
            if not opts.baseline and name != plans[-1][0]:
                sleep(opts.recovery)
    after = snapshot(sql)
    save(box / "after.json", after)
    report = reconcile(before, after, all_rows)
    save(box / "result.json", {"stages": output, "integrity": report, "runtime_s": round(perf_counter()-t0, 3)})
    print("INTEGRITY", json.dumps(report, ensure_ascii=False), flush=True)
    return bool(report["issues"]) or any(s.get("stop_reason") for s in output)


def parse_stage(text):
    name, users, ramp, duration, writes = text.split(":")
    if not name or not name.replace("-", "").replace("_", "").isalnum():
        raise ValueError("O nome da etapa deve ser local e alfanumérico.")
    return name, int(users), int(ramp), int(duration), float(writes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("tag")
    parser.add_argument("--volume", type=int, default=384)
    parser.add_argument("--engine", choices=("auto", "waitress", "reference"), default="auto")
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--busy", type=float)
    parser.add_argument("--journal", choices=("DELETE", "WAL"), default="DELETE")
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--repeats", type=int, default=4)
    parser.add_argument("--baseline-timeout", type=int, choices=(90,120,180), default=90)
    parser.add_argument("--roles", nargs="+")
    parser.add_argument("--routes", nargs="+")
    parser.add_argument("--trace", action="store_true")
    parser.add_argument("--high", action="store_true")
    parser.add_argument("--finance-only", action="store_true")
    parser.add_argument("--users", type=int, default=1)
    parser.add_argument("--ramp", type=int, default=10)
    parser.add_argument("--seconds", type=int, default=180)
    parser.add_argument("--writes", type=float, default=0)
    parser.add_argument("--recovery", type=int, default=10)
    parser.add_argument("--stage", action="append", type=parse_stage)
    opts = parser.parse_args()
    if not opts.tag.replace("-", "").replace("_", "").isalnum():
        parser.error("Use uma etiqueta local alfanumérica.")
    if not 1 <= opts.workers <= 4 or not 1 <= opts.threads <= 32:
        parser.error("Limite do laboratório: 1–4 processos e 1–32 threads por processo.")
    for _, users, ramp, duration, writes in opts.stage or [("", opts.users, opts.ramp, opts.seconds, opts.writes)]:
        if not 1 <= users <= 500 or duration <= 0 or ramp < 0 or not 0 <= writes <= 1:
            parser.error("Etapa fora dos limites do laboratório.")
    return run(opts)


if __name__ == "__main__":
    raise SystemExit(main())
