import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

# The fake cluster is local, so a proxy configured on this machine must not be used.
for _name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(_name, None)
    os.environ.pop(_name.lower(), None)

# Settings are read at import time, so point them at a scratch folder first.
_tmp = tempfile.mkdtemp()
os.environ.update(
    DATA_DIR=_tmp,
    DATABASE_URL=f"sqlite:///{_tmp}/test.db",
    ADMIN_PASSWORD="admin-test-password",
    K8S_CONFIG_PATH=f"{_tmp}/missing-kubeconfig",
    SAMPLE_INTERVAL_SECONDS="0",
    SECRET_KEY="",
    ENCRYPTION_KEY="",
)

from fastapi.testclient import TestClient  # noqa: E402

from app.api.routes import auth  # noqa: E402
from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.services.cluster_manager import cluster_manager  # noqa: E402
from app.services.demo_service import DemoKubernetesService  # noqa: E402


class FakeCluster:
    """A tiny HTTP server that answers like the Kubernetes API."""

    def __init__(self, name="node-real", metrics=True):
        self.name, self.metrics, self.fail = name, metrics, False
        self.requests, self.tokens = [], []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def handle_request(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode()
                url = urlparse(self.path)
                outer.requests.append((self.command, url.path, body))
                outer.tokens.append(self.headers.get("Authorization"))
                status, answer = outer.answer(self.command, url.path, parse_qs(url.query))
                data = answer.encode() if isinstance(answer, str) else json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/plain" if isinstance(answer, str) else "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_DELETE = do_PATCH = handle_request

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def pod(self, name, namespace, restarts=0, waiting=None):
        state = {"waiting": {"reason": waiting}} if waiting else {"running": {}}
        return {
            "metadata": {"name": name, "namespace": namespace, "creationTimestamp": "2026-01-01T00:00:00Z"},
            "spec": {"nodeName": self.name, "containers": [{"name": "main", "image": "x"}]},
            "status": {"phase": "Running", "podIP": "10.0.0.1", "containerStatuses": [
                {"name": "main", "ready": True, "restartCount": restarts, "image": "x", "imageID": "x", "state": state}]},
        }

    def answer(self, method, path, query):
        if path in ("/version", "/version/"):
            return 200, {"major": "1", "minor": "31", "gitVersion": "v1.31.0", "platform": "linux/amd64",
                         "gitCommit": "", "gitTreeState": "", "buildDate": "", "goVersion": "", "compiler": ""}
        if self.fail:
            return 500, {"message": "boom"}
        if method != "GET":
            return 200, {}
        pods = [self.pod("web-1", "shop"), self.pod("db-1", "secret", restarts=9, waiting="CrashLoopBackOff")]
        if path == "/api/v1/nodes":
            return 200, {"items": [{
                "metadata": {"name": self.name, "creationTimestamp": "2026-01-01T00:00:00Z"},
                "status": {"capacity": {"cpu": "3920m", "memory": "8Gi", "pods": "110"},
                           "conditions": [{"type": "Ready", "status": "True"}]}}]}
        if path == "/api/v1/namespaces":
            return 200, {"items": [{"metadata": {"name": n}, "status": {"phase": "Active"}} for n in ("shop", "secret")]}
        if path == "/apis/metrics.k8s.io/v1beta1/nodes":
            if not self.metrics:
                return 404, {"message": "not found"}
            return 200, {"items": [{"metadata": {"name": self.name}, "usage": {"cpu": "980m", "memory": "4Gi"}}]}
        if path == "/api/v1/pods":
            return 200, {"items": pods}
        if path.endswith("/log"):
            return 200, ("2026-01-01T10:00:00.000000000Z INFO started\n"
                         "2026-01-01T10:00:01.000000000Z ERROR payment failed\n")
        if path.startswith("/api/v1/namespaces/") and path.endswith("/pods"):
            return 200, {"items": [p for p in pods if p["metadata"]["namespace"] == path.split("/")[4]]}
        return 200, {"items": []}

    def kubeconfig(self, user='{token: "tok"}', cluster_extra=""):
        return f"""apiVersion: v1
kind: Config
current-context: c
contexts: [{{name: c, context: {{cluster: c, user: u}}}}]
clusters: [{{name: c, cluster: {{server: "{self.url}"{cluster_extra}}}}}]
users: [{{name: u, user: {user}}}]
"""


class Api:
    """TestClient plus a login."""

    def __init__(self, client, username, password):
        self.client = client
        response = client.post("/api/v1/auth/login", json={"username": username, "password": password})
        assert response.status_code == 200, response.text
        self.headers = {"Authorization": f"Bearer {response.json()['access_token']}"}

    def __call__(self, method, path, **kwargs):
        return self.client.request(method, f"/api/v1{path}", headers=self.headers, **kwargs)


@pytest.fixture(autouse=True)
def clean_state():
    auth._failed_logins.clear()
    cluster_manager.clear_cache()
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def admin(client):
    return Api(client, "admin", "admin-test-password")


@pytest.fixture
def make_user(client, admin):
    created = []

    def make(name):
        response = admin("POST", "/auth/register", json={"username": name, "password": "user-password"})
        assert response.status_code == 200, response.text
        created.append(name)
        return Api(client, name, "user-password")

    yield make
    for name in created:
        admin("DELETE", f"/auth/users/{name}")


@pytest.fixture
def cluster():
    fake = FakeCluster()
    yield fake
    fake.server.shutdown()


@pytest.fixture
def demo(client, monkeypatch):
    monkeypatch.setattr(settings, "DEMO_MODE", True)
    monkeypatch.setattr(app.state, "k8s_service", DemoKubernetesService())
    return client
