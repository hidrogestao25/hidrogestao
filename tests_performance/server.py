"""WSGI local para o ensaio, com workers e instrumentação optativa."""
from concurrent.futures import ThreadPoolExecutor
import argparse
from collections import Counter
from contextlib import ExitStack
from contextvars import ContextVar
from datetime import datetime, timezone
import importlib.util
import json
import os
import sys
import traceback
from time import perf_counter
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from .sandbox import configure, run_directory


_diagnostic_request = ContextVar("load_diagnostic_request", default=None)


def exception_details(error):
    cause = error.__cause__ or error
    return {"exception": type(error).__name__,
            "sqlite_code": getattr(cause, "sqlite_errorname", None),
            "sqlite_number": getattr(cause, "sqlite_errorcode", None),
            # Stack completo sem variáveis locais, valores de SQL ou corpo do POST.
            "traceback": "".join(traceback.format_tb(error.__traceback__))}


def capture_exception(sender, request, **kwargs):
    record = _diagnostic_request.get()
    error = sys.exc_info()[1]
    if record is not None and error is not None:
        record["unhandled_exception"] = exception_details(error)


class QuietHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


class PoolServer(WSGIServer):
    request_queue_size = 256

    def process_request(self, request, client_address):
        self.pool.submit(self._handle, request, client_address)

    def _handle(self, request, client_address):
        try:
            request.settimeout(self.channel_timeout)
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)


class ApplicationMetrics:
    def __init__(self, app, trace, diagnostic=False, round_name=""):
        self.app = app
        self.trace = trace
        self.diagnostic = diagnostic
        self.round_name = round_name

    def __call__(self, environ, start_response):
        from django.db import connection, OperationalError

        label = environ.get("HTTP_X_HIDRO_SCENARIO", "")
        traced = self.trace and environ.get("HTTP_X_HIDRO_TRACE") == "1"
        diagnostic = self.diagnostic
        transaction_traced = traced or (diagnostic and environ.get("REQUEST_METHOD") == "POST")
        counts = Counter()
        started = perf_counter()
        transaction_start = None
        record = {"kind": "request-diagnostic", "round": self.round_name,
                  "request_id": environ.get("HTTP_X_HIDRO_REQUEST_ID", ""),
                  "route": label, "path": environ.get("PATH_INFO"), "method": environ.get("REQUEST_METHOD"),
                  "role": environ.get("HTTP_X_HIDRO_ROLE", ""),
                  "timestamp": datetime.now(timezone.utc).isoformat(),
                  "pid": os.getpid(), "sql_errors": [], "transactions": []}
        token = _diagnostic_request.set(record if diagnostic else None)

        def execute(callback, sql, params, many, context):
            t0 = perf_counter() if transaction_traced else None
            try:
                return callback(sql, params, many, context)
            except OperationalError as error:
                cause = error.__cause__
                code = getattr(cause, "sqlite_errorname", "") or ""
                if code.startswith(("SQLITE_LOCKED", "SQLITE_BUSY")) or "locked" in str(error).lower():
                    counts["lock"] += 1
                    print(json.dumps({"kind": "sqlite-lock", "scenario": label,
                                      "code": code, "pid": os.getpid()}), flush=True)
                if diagnostic:
                    record["sql_errors"].append(exception_details(error))
                raise
            finally:
                if transaction_traced:
                    counts["django"] += 1
                    counts["sql_ms"] += (perf_counter() - t0) * 1000

        def trace_callback(sql):
            nonlocal transaction_start
            counts["sqlite"] += 1
            command = sql.upper().lstrip()
            for keyword in ("BEGIN", "COMMIT", "ROLLBACK"):
                if command.startswith(keyword):
                    counts[keyword.lower()] += 1
            if command.startswith("BEGIN"):
                transaction_start = perf_counter()
                if diagnostic:
                    record["transactions"].append({"id": f"{record['request_id']}:{len(record['transactions'])+1}",
                        "begin_ms": (transaction_start-started)*1000})
            elif command.startswith(("COMMIT","ROLLBACK")) and transaction_start is not None:
                duration = (perf_counter()-transaction_start)*1000
                counts["transaction_ms"] += duration
                if diagnostic:
                    record["transactions"][-1].update(end=command.split()[0], duration_ms=duration)
                transaction_start=None

        def output(status, headers, exc_info=None):
            record["http_status"] = int(status.split()[0])
            headers.append(("X-Hidro-Lock", str(counts["lock"])))
            headers.append(("X-Hidro-App-Ms", f"{(perf_counter() - started) * 1000:.3f}"))
            if traced:
                for key in ("django", "sqlite", "sql_ms", "begin", "commit", "rollback", "transaction_ms"):
                    headers.append(("X-Hidro-" + key.replace("_", "-"), f"{counts[key]:.3f}"))
            return start_response(status, headers, exc_info)

        raw = None
        from django.core.signals import request_started
        stack = ExitStack()

        # Primeiro o Django encerra conexões antigas e instala seus wrappers
        # permanentes ao abrir a nova. Só então instalamos o wrapper temporário.
        def attach(sender, **kwargs):
            nonlocal raw
            if kwargs.get("environ") is environ:
                connection.ensure_connection()
                record['wrapper_depth_before'] = len(connection.execute_wrappers)
                stack.enter_context(connection.execute_wrapper(execute))
                if transaction_traced:
                    raw = connection.connection
                    raw.set_trace_callback(trace_callback)

        request_started.connect(attach, weak=False)
        try:
            return self.app(environ, output)
        finally:
            request_started.disconnect(attach)
            try:
                if raw is not None:
                    raw.set_trace_callback(None)
            finally:
                stack.close()
            record['wrapper_depth_after'] = len(connection.execute_wrappers)
            if diagnostic and (record.get("http_status", 500) >= 500 or record["method"] == "POST" or record["sql_errors"]):
                record.update(elapsed_ms=(perf_counter()-started)*1000, counters=dict(counts))
                print(json.dumps(record, ensure_ascii=False), flush=True)
            _diagnostic_request.reset(token)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("database")
    parser.add_argument("--ready", required=True)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--channel-timeout", type=int, default=120)
    parser.add_argument("--busy", type=float)
    parser.add_argument("--engine", choices=("auto", "waitress", "reference"), default="auto")
    parser.add_argument("--trace", action="store_true")
    opts = parser.parse_args()
    directory = run_directory(opts.root)
    ready = (directory / opts.ready).resolve()
    if not ready.is_relative_to(directory):
        parser.error("O arquivo de prontidão precisa ficar no ambiente isolado.")
    configure(directory, opts.database, busy=opts.busy)
    from django.core.wsgi import get_wsgi_application
    diagnostic = os.environ.get("HIDRO_LOAD_DIAGNOSTIC") == "1"
    app = ApplicationMetrics(get_wsgi_application(), opts.trace, diagnostic, directory.joinpath(opts.ready).parent.name)
    if diagnostic:
        from django.core.signals import got_request_exception
        got_request_exception.connect(capture_exception, weak=False)
    engine = opts.engine
    if engine == "auto":
        engine = "waitress" if importlib.util.find_spec("waitress") else "reference"
    if engine == "waitress":
        from waitress import create_server
        server = create_server(app, host="127.0.0.1", port=opts.port, threads=opts.threads,
                               connection_limit=256, backlog=256, channel_timeout=opts.channel_timeout)
        port = server.effective_port
        serve = server.run
    else:
        server = make_server("127.0.0.1", opts.port, app, server_class=PoolServer,
                             handler_class=QuietHandler)
        server.pool = ThreadPoolExecutor(max_workers=opts.threads)
        server.channel_timeout=opts.channel_timeout
        port = server.server_port
        serve = server.serve_forever
    temp = ready.with_suffix(".tmp")
    temp.write_text(json.dumps(dict(port=int(port), pid=os.getpid(), engine=engine,
                                    threads=opts.threads, trace=opts.trace,
                                    channel_timeout=opts.channel_timeout)), encoding="utf-8")
    temp.replace(ready)
    serve()


if __name__ == "__main__":
    main()
