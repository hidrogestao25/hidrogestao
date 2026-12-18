from http.client import HTTPConnection, HTTPException
from http.cookies import SimpleCookie
from io import BytesIO
import json
import re
from time import perf_counter
from urllib.parse import urlencode, urlsplit
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from .fixture import PASSWORD


class Client:
    def __init__(self, port, role, *, timeout=90, trace=False, running=None):
        self.connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
        self.cookies = {}
        self.role = role
        self.trace = trace
        self.running = running

    def close(self):
        self.connection.close()

    def request(self, name, path, *, params=None, post=None, ajax=False, want=200, kind="html",
                business="read", allow=(), capture=False, multipart=None):
        url = urlsplit(path)
        if not path.startswith("/") or url.scheme or url.netloc or path.startswith("//"):
            raise ValueError("O cliente de ensaio aceita apenas caminhos relativos ao WSGI local.")
        if params:
            path += "?" + urlencode(params)
        method = "GET" if post is None else "POST"
        request_id = uuid4().hex
        headers = {"X-Hidro-Scenario": name, "X-Hidro-Request-Id": request_id,
                   "X-Hidro-Role": self.role, "User-Agent": "HidroGestao-local-load"}
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{key}={value}" for key, value in self.cookies.items())
        if self.trace:
            headers["X-Hidro-Trace"] = "1"
        if ajax:
            headers["X-Requested-With"] = "XMLHttpRequest"
        if post is not None:
            headers["X-CSRFToken"] = self.cookies.get("csrftoken", "")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            payload = urlencode(post).encode()
            if multipart:
                boundary = f"hidro-carga-{uuid4().hex}"
                fields = []
                for key, value in post.items():
                    fields.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
                for field, filename, content in multipart:
                    fields.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\nContent-Type: application/pdf\r\n\r\n'.encode(), content, b"\r\n"])
                fields.append(f"--{boundary}--\r\n".encode())
                payload = b"".join(fields)
                headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        else:
            payload = None
        row = {"request_id": request_id, "name": name, "role": self.role, "method": method, "business": business,
               "status": None, "size": 0, "outcome": "technical", "lock": 0}
        start = perf_counter()
        body = bytearray()
        try:
            if self.running:
                self.running.enter()
            self.connection.request(method, path, body=payload, headers=headers)
            response = self.connection.getresponse()
            row["status"] = response.status
            row["location"] = response.getheader("Location", "")
            row["content_type"] = response.getheader("Content-Type", "")
            row["disposition"] = response.getheader("Content-Disposition", "")
            for header, key in (
                ("Lock", "lock"), ("App-Ms", "app_ms"), ("Django", "django"),
                ("Sqlite", "sqlite"), ("Sql-Ms", "sql_ms"), ("Begin", "begin"),
                ("Commit", "commit"), ("Rollback", "rollback"), ("Transaction-Ms", "transaction_ms"),
            ):
                val = response.getheader(f"X-Hidro-{header}")
                if val is not None:
                    row[key] = float(val)
            for key, header in response.getheaders():
                if key.lower() == "set-cookie":
                    bits = SimpleCookie()
                    bits.load(header)
                    for key, cookie in bits.items():
                        if cookie["max-age"] == "0":
                            self.cookies.pop(key, None)
                        else:
                            self.cookies[key] = cookie.value
            limit = 32 * 2**20 if capture else 384 * 2**10
            while part := response.read(64 * 2**10):
                row["size"] += len(part)
                body.extend(part[:max(0, limit - len(body))])
            if response.status == want and row["lock"] == 0:
                row["outcome"] = self.validate(row, body, kind, capture)
            elif response.status in allow and row["lock"] == 0:
                row["outcome"] = "business_rejection"
            if row["outcome"] != "ok" and "json" in row["content_type"]:
                obj = json.loads(body)
                row["response_error"] = json.dumps(obj, ensure_ascii=False)[:320]
        except (OSError, HTTPException, ValueError, BadZipFile) as error:
            row["exception"] = type(error).__name__
            self.connection.close()
        finally:
            row["ms"] = (perf_counter() - start) * 1000
            if self.running:
                self.running.leave()
        return row, bytes(body)

    def validate(self, row, body, kind, capture):
        if kind == "login":
            return "ok" if self.cookies.get("sessionid") and row["location"] == "/" else "functional"
        if kind == "json":
            obj = json.loads(body)
            if obj.get("success") and isinstance(obj.get("id"), int):
                row.update(movement_id=obj["id"], created=obj.get("created"))
                return "ok"
            return "functional"
        if kind in ("xlsx", "docm"):
            if not body.startswith(b"PK\x03\x04") or "attachment" not in row["disposition"].lower():
                return "functional"
            if capture:
                with ZipFile(BytesIO(body)) as archive:
                    part = "xl/workbook.xml" if kind == "xlsx" else "word/document.xml"
                    if part not in archive.namelist() or archive.testzip() is not None:
                        return "functional"
            return "ok"
        if kind == "pdf":
            return "ok" if body.startswith(b"%PDF") else "functional"
        if kind == "html":
            sample = body[:65536].lower()
            return "ok" if b"<html" in sample and b"<body" in sample else "functional"
        return "ok"

    def login(self, username):
        pre, _ = self.request("login-form", "/accounts/login/", business="session")
        if pre["outcome"] != "ok" or "csrftoken" not in self.cookies:
            return [pre]
        action, _ = self.request("login", "/accounts/login/", want=302, kind="login", business="session",
                                 post={"username": username, "password": PASSWORD, "next": "/"})
        return [pre, action]


def hidden(body, name):
    pattern = rb'<input\b[^>]*\bname="' + re.escape(name.encode()) + rb'"[^>]*\bvalue="([^"]*)"'
    match = re.search(pattern, body)
    return match[1].decode() if match is not None else None
