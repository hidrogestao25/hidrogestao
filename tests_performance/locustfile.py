"""Amostra autenticada de leituras em um worker local criado pelo runner."""
from collections import deque
import json
import os
from pathlib import Path
from random import Random
from urllib.parse import urlsplit

from gevent.lock import Semaphore
from locust import HttpUser, between, task
from locust.exception import StopUser

from tests_performance.fixture import PASSWORD
from tests_performance.scenarios import choose_read


data = json.loads(Path(os.environ["HIDRO_LOCUST_MANIFEST"]).read_text(encoding="utf-8"))
actors = deque(data["login"])
gate = Semaphore()


class HidroUser(HttpUser):
    wait_time = between(.8, 2.6)

    def on_start(self):
        endpoint = urlsplit(self.host or "")
        if endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1" or endpoint.username is not None:
            raise ValueError("O teste com Locust é restrito ao worker escutando em loopback.")
        with gate:
            if not actors:
                raise StopUser()
            self.actor = actors.popleft()
        self.rand = Random(data["seed"]+self.actor["id"])
        with self.client.get("/accounts/login/", name="login-form", catch_response=True, timeout=45) as page:
            if page.status_code != 200 or not self.client.cookies.get("csrftoken"):
                page.failure("Formulário de login ou token CSRF indisponível")
                raise StopUser()
        with self.client.post("/accounts/login/", data={"username": self.actor["username"],
            "password": PASSWORD, "next": "/", "csrfmiddlewaretoken": self.client.cookies.get("csrftoken")},
            name="login", allow_redirects=False, catch_response=True, timeout=45) as page:
            if page.status_code != 302 or not self.client.cookies.get("sessionid"):
                page.failure("A sessão sintética não foi estabelecida")
                raise StopUser()
            page.success()

    @task
    def action(self):
        role = self.actor["role"]
        name, path, fields = choose_read(role, data, self.rand)
        with self.client.get(path, params=fields, name=f"{role}/{name}", catch_response=True,
                             allow_redirects=False, timeout=70) as response:
            content = response.content[:65536].lower()
            if response.status_code != 200 or b"<html" not in content or b"<body" not in content:
                response.failure("Não retornou a página autenticada esperada")
