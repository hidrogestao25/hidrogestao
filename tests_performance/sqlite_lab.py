"""Mede contenção em cópias de arquivo usando processos SQLite independentes."""
import argparse
from multiprocessing import get_context
from pathlib import Path
import shutil
import sqlite3
from time import perf_counter, sleep

from .integrity import save
from .sandbox import run_directory


TABLE = "gestao_contratos_calendariopagamento"


def actor(path, kind, busy, seconds, acquired, results):
    with sqlite3.connect(path, timeout=busy, isolation_level=None) as db:
        code, first, second = None, None, None
        start = perf_counter()
        begin_ms = commit_ms = None
        try:
            if kind in ("holder", "reader-holder"):
                if kind == "holder":
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(f"UPDATE {TABLE} SET observacao='holder' WHERE id=1")
                else:
                    db.execute("BEGIN")
                    first = db.execute(f"SELECT observacao FROM {TABLE} WHERE id=1").fetchone()[0]
                acquired.set()
                sleep(seconds)
                if kind == "reader-holder":
                    second = db.execute(f"SELECT observacao FROM {TABLE} WHERE id=1").fetchone()[0]
                db.execute("COMMIT")
            else:
                if not acquired.wait(timeout=10):
                    raise TimeoutError("O dono da transação não sinalizou aquisição.")
                start = perf_counter()
                if kind == "reader":
                    first = db.execute(f"SELECT observacao FROM {TABLE} WHERE id=1").fetchone()[0]
                else:
                    db.execute("BEGIN IMMEDIATE")
                    begin_ms = (perf_counter() - start) * 1000
                    db.execute(f"UPDATE {TABLE} SET observacao='contender' WHERE id=1")
                    t0 = perf_counter()
                    db.execute("COMMIT")
                    commit_ms = (perf_counter() - t0) * 1000
        except sqlite3.OperationalError as error:
            code = getattr(error, "sqlite_errorname", "OperationalError")
            if db.in_transaction:
                db.execute("ROLLBACK")
        results.put(dict(role=kind, sqlite_code=code, elapsed_ms=round((perf_counter()-start)*1000, 3),
                         begin_ms=begin_ms, commit_ms=commit_ms, first=first, second=second))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("--volume", type=int, default=384)
    parser.add_argument("--hold", type=float, default=.7)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--output", default="sqlite-lab")
    args = parser.parse_args()
    root = run_directory(args.root)
    if not args.output.replace("-", "").isalnum():
        parser.error("Use etiqueta local alfanumérica.")
    out = root / "rodadas" / args.output
    out.mkdir(parents=True, exist_ok=False)
    results = []
    ctx = get_context("spawn")
    for mode in ("DELETE", "WAL"):
        for busy in (0.2, 1.5, 5):
            for holder, contender in (("holder", "writer"), ("reader-holder", "writer"), ("holder", "reader")):
                for repetition in range(args.rounds):
                    artifact = out / f"{mode}-{busy}-{holder}-{contender}-{repetition}.sqlite3"
                    shutil.copyfile(root / f"fixture-{args.volume}.sqlite3", artifact)
                    with sqlite3.connect(artifact) as db:
                        assert db.execute("PRAGMA journal_mode="+mode).fetchone()[0].upper() == mode
                    acquired, queue = ctx.Event(), ctx.Queue()
                    a = ctx.Process(target=actor, args=(artifact, holder, 5, args.hold, acquired, queue))
                    b = ctx.Process(target=actor, args=(artifact, contender, busy, args.hold, acquired, queue))
                    # Inicia ambos antes do sinal e cronometra a partir da aquisição.
                    b.start()
                    a.start()
                    outcome = [queue.get(timeout=20) for _ in range(2)]
                    a.join(10)
                    b.join(10)
                    assert a.exitcode == b.exitcode == 0
                    with sqlite3.connect(artifact.as_uri()+"?mode=ro", uri=True) as db:
                        ok = db.execute("PRAGMA integrity_check").fetchone()[0]
                        fk = len(db.execute("PRAGMA foreign_key_check").fetchall())
                        final = db.execute(f"SELECT observacao FROM {TABLE} WHERE id=1").fetchone()[0]
                    row = dict(mode=mode, busy_seconds=busy, case=holder+"/"+contender, repetition=repetition,
                               outcome=outcome, integrity=ok, fk_errors=fk, final=final)
                    results.append(row)
                    save(out / "results.json", results)
                    print(mode, busy, row["case"], repetition, outcome, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
