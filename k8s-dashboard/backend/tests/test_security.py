import os

import pytest

from app.config import Settings, settings
from app.database import SessionLocal, Cluster
from app.services.kubernetes_service import KubernetesService
from tests.conftest import Api, FakeCluster


def add_cluster(api, fake, **extra):
    return api("POST", "/clusters/", json={"name": "c", "kubeconfig_content": fake.kubeconfig(), **extra})


def test_secrets_are_generated_and_kept(tmp_path):
    options = dict(DATA_DIR=str(tmp_path), SECRET_KEY="change-me-in-production", ENCRYPTION_KEY="", _env_file=None)
    first, second = Settings(**options), Settings(**options)
    assert len(first.SECRET_KEY) > 40 and first.SECRET_KEY == second.SECRET_KEY
    assert first.ENCRYPTION_KEY == second.ENCRYPTION_KEY
    assert os.stat(tmp_path / "secret_key").st_mode & 0o077 == 0


def test_no_default_password(client):
    r = client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin"})
    assert r.status_code == 401


def test_password_guessing_is_limited(client):
    body = {"username": "admin", "password": "wrong"}
    codes = [client.post("/api/v1/auth/login", json=body).status_code for _ in range(11)]
    assert codes == [401] * 10 + [429]


def test_signup_is_off_by_default(client, monkeypatch):
    body = {"username": "visitor", "password": "long-enough"}
    assert client.post("/api/v1/auth/signup", json=body).status_code == 403


def test_deactivated_user_loses_access_at_once(admin, make_user):
    bob = make_user("bob")
    assert bob("GET", "/auth/verify").status_code == 200
    admin("PUT", "/auth/users/bob", json={"is_active": False})
    assert bob("GET", "/auth/verify").status_code == 401


def test_every_data_route_needs_a_login(client):
    public = {"/api/v1/auth/login", "/api/v1/auth/signup", "/api/v1/auth/config"}
    checked = 0
    for path, methods in client.app.openapi()["paths"].items():
        if not path.startswith("/api/") or path in public:
            continue
        for method in methods:
            url = path.replace("{", "").replace("}", "").replace("cluster_id", "1")
            assert client.request(method, url).status_code == 401, f"{method} {path}"
            checked += 1
    assert checked > 30


def test_user_cannot_use_another_users_cached_cluster(admin, make_user, cluster):
    alice, mallory = make_user("alice"), make_user("mallory")
    cid = add_cluster(alice, cluster).json()["id"]
    assert alice("GET", f"/cluster/nodes?cluster_id={cid}").json()[0]["name"] == "node-real"  # now cached
    assert mallory("GET", f"/cluster/nodes?cluster_id={cid}").status_code == 404
    assert admin("GET", f"/cluster/nodes?cluster_id={cid}").status_code == 404


def test_user_does_not_get_the_servers_own_cluster(client, admin, make_user, cluster, monkeypatch):
    path = os.path.join(settings.DATA_DIR, "server-kubeconfig")
    with open(path, "w") as f:
        f.write(cluster.kubeconfig())
    monkeypatch.setattr(client.app.state, "k8s_service", KubernetesService(config_path=path))
    assert admin("GET", "/cluster/nodes").status_code == 200
    assert make_user("carol")("GET", "/cluster/nodes").status_code == 502


@pytest.mark.parametrize("user", [
    "{exec: {apiVersion: client.authentication.k8s.io/v1, command: touch, args: [MARKER]}}",
    "{auth-provider: {name: gcp}}",
    "{tokenFile: /etc/passwd}",
    "{client-certificate: /etc/passwd, client-key: /etc/passwd}",
])
def test_kubeconfig_cannot_run_commands_or_read_files(make_user, cluster, tmp_path, user):
    marker = tmp_path / "ran"
    content = cluster.kubeconfig(user=user.replace("MARKER", str(marker)))
    r = make_user("eve")("POST", "/clusters/", json={"name": "x", "kubeconfig_content": content})
    assert r.status_code == 400 and "not allowed" in r.json()["detail"]
    assert not marker.exists()


def test_token_clusters_require_https(make_user):
    r = make_user("dave")("POST", "/clusters/token",
                          json={"name": "x", "api_server_url": "http://10.0.0.1", "token": "t"})
    assert r.status_code == 400


def test_namespace_restriction_is_enforced(make_user, cluster):
    fred = make_user("fred")
    add_cluster(fred, cluster, allowed_namespaces=["shop"], is_namespace_restricted=True)
    assert [p["name"] for p in fred("GET", "/cluster/pods").json()] == ["web-1"]
    assert fred("GET", "/cluster/pods?namespace=secret").status_code == 403
    assert fred("GET", "/logs/pods/secret/db-1").status_code == 403
    assert [n["name"] for n in fred("GET", "/cluster/namespaces").json()] == ["shop"]


def test_deleting_a_cluster_erases_its_credentials(make_user, cluster):
    gina = make_user("gina")
    cid = add_cluster(gina, cluster).json()["id"]
    assert gina("DELETE", f"/clusters/{cid}").status_code == 204
    with SessionLocal() as db:
        assert db.get(Cluster, cid).encrypted_kubeconfig is None


def test_two_clusters_do_not_mix(cluster):
    other = FakeCluster("node-other")
    a = KubernetesService(api_server=cluster.url, token="token-a")
    b = KubernetesService(api_server=other.url, token="token-b")
    assert a.get_nodes()[0]["name"] == "node-real" and b.get_nodes()[0]["name"] == "node-other"
    assert "node-real" in a.get_node_usage() and "node-other" in b.get_node_usage()
    assert set(cluster.tokens) == {"Bearer token-a"} and set(other.tokens) == {"Bearer token-b"}


def test_token_connections_verify_certificates():
    service = KubernetesService(api_server="https://127.0.0.1:1", token="t")
    assert service._build_configuration().verify_ssl is True


def test_changes_are_off_by_default_and_audited_when_on(admin, cluster, monkeypatch):
    cid = add_cluster(admin, cluster).json()["id"]
    url = f"/cluster/deployments/shop/web/scale?replicas=3&cluster_id={cid}"
    assert admin("POST", url).status_code == 403
    assert not [r for r in cluster.requests if r[0] != "GET"]

    monkeypatch.setattr(settings, "ENABLE_WRITE_ACTIONS", True)
    assert admin("POST", url).status_code == 200
    method, path, body = [r for r in cluster.requests if r[0] != "GET"][0]
    assert (method, path) == ("PATCH", "/apis/apps/v1/namespaces/shop/deployments/web/scale")
    assert '"replicas": 3' in body or '"replicas":3' in body
    assert "scale_deployment" in admin("GET", "/auth/recent-activity").text
    admin("DELETE", f"/clusters/{cid}")


def test_only_admins_change_alert_rules(make_user):
    rule = {"name": "x", "metric": "cpu_percent", "operator": "gt", "threshold": 1}
    assert make_user("hank")("POST", "/alerts/rules/", json=rule).status_code == 403


def test_demo_account_cannot_change_accounts_or_clusters(client, admin, demo):
    assert admin("POST", "/auth/register", json={"username": "abc", "password": "long-enough"}).status_code == 403
    assert admin("POST", "/auth/change-password",
                 json={"current_password": "x", "new_password": "long-enough"}).status_code == 403
    assert admin("POST", "/clusters/", json={"name": "x", "kubeconfig_content": "x"}).status_code == 403


def test_demo_uses_its_own_database(tmp_path):
    s = Settings(DATA_DIR=str(tmp_path), DEMO_MODE=True, DATABASE_URL="sqlite:///real.db", _env_file=None)
    assert s.DATABASE_URL.endswith("demo.db")
