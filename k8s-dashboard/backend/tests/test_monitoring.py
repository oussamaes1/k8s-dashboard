import random

import pytest

from app.services import monitor
from app.services.anomaly_detector import AnomalyDetector
from app.services.kubernetes_service import KubernetesService, quantity
from app.services.log_reader import severity_of
from tests.conftest import FakeCluster


@pytest.fixture
def real(client, admin, cluster, monkeypatch):
    service = KubernetesService(api_server=cluster.url, token="t")
    monkeypatch.setattr(client.app.state, "k8s_service", service)
    return service


@pytest.mark.parametrize("text,value", [("250m", 0.25), ("4", 4), ("1Gi", 1024 ** 3), ("500000000n", 0.5),
                                         ("24191164Ki", 24191164 * 1024), ("N/A", 0), (None, 0)])
def test_quantities(text, value):
    assert quantity(text) == pytest.approx(value)


def test_utilisation_comes_from_the_cluster(admin, real):
    current = admin("GET", "/metrics/current").json()
    assert current["cluster"]["cpu_utilization_percent"] == 25.0
    assert current["cluster"]["memory_utilization_percent"] == 50.0
    assert current["demo_mode"] is False and current["network_available"] is False
    history = admin("GET", "/metrics/history").json()["data"]
    assert {p["cpu_percent"] for p in history} == {25.0} and history[0]["network_in"] is None


def test_missing_metrics_server_is_reported_not_invented(client, admin, monkeypatch):
    fake = FakeCluster(metrics=False)
    monkeypatch.setattr(client.app.state, "k8s_service", KubernetesService(api_server=fake.url, token="t"))
    current = admin("GET", "/metrics/current").json()
    assert current["cluster"]["cpu_utilization_percent"] is None and current["metrics_available"] is False


def test_failing_cluster_gives_errors_not_sample_data(admin, real, cluster):
    cluster.fail = True
    for path in ("/cluster/pods", "/cluster/nodes", "/cluster/summary", "/cluster/health", "/metrics/current",
                 "/metrics/history", "/logs/search?query=a", "/logs/stats", "/alerts/active", "/namespaces"):
        assert admin("GET", path).status_code == 502, path


def test_no_cluster_says_so(admin):
    info = admin("GET", "/cluster/info").json()
    assert info["connected"] is False and info["demo_mode"] is False and info["error"]


def test_crash_loop_is_visible(admin, real):
    pods = {p["name"]: p["status"] for p in admin("GET", "/cluster/pods").json()}
    assert pods == {"web-1": "Running", "db-1": "CrashLoopBackOff"}
    health = admin("GET", "/cluster/health").json()
    assert health["health_score"] < 90 and any("db-1" in w["message"] for w in health["warnings"])


def test_log_search_reads_real_lines(admin, real):
    found = admin("GET", "/logs/search?query=payment&severity=error").json()
    assert found["count"] == 2 and found["pods_read"] == 2
    assert {e["message"] for e in found["logs"]} == {"ERROR payment failed"}
    assert admin("GET", "/logs/search?query=nothing-like-this").json()["count"] == 0
    assert admin("GET", "/logs/stats").json()["stats"]["by_severity"]["ERROR"] == 2


@pytest.mark.parametrize("line,level", [("E0415 12:00:00.1 1 x.go] failed", "ERROR"), ("level=warning msg=x", "WARN"),
                                         ("hello", "INFO"), ("FATAL: no db", "ERROR")])
def test_log_levels(line, level):
    assert severity_of(line) == level


def test_alert_lifecycle(admin, real, cluster):
    alert = admin("GET", "/alerts/active").json()["alerts"][0]
    assert alert["resource"] == "db-1" and alert["value"] == 9
    seen = admin("POST", f"/alerts/{alert['id']}/acknowledge", json={"acknowledged_by": "someone-else"}).json()
    assert seen["acknowledged_by"] == "admin"
    admin("POST", f"/alerts/{alert['id']}/resolve")
    assert admin("GET", "/alerts/active").json()["count"] == 0  # stays closed while unchanged

    original = cluster.pod
    cluster.pod = lambda name, ns, restarts=0, waiting=None: original(name, ns)
    monitor.evaluate_alerts(real)  # problem gone
    cluster.pod = original
    assert admin("GET", "/alerts/active").json()["count"] == 1  # and back again


def test_health_keeps_working_after_the_model_is_trained(admin, real):
    # The original version crashed on the 50th request.
    assert {admin("GET", "/cluster/health").status_code for _ in range(60)} == {200}
    assert admin("GET", "/metrics/summary").json()["model_trained"] is True


def test_detector_flags_an_outlier_and_not_normal_values():
    rng = random.Random(1)
    detector = AnomalyDetector()
    for _ in range(200):
        detector.observe({"cpu_percent": rng.gauss(40, 4), "memory_percent": rng.gauss(55, 3)})
    bad, score, details = detector.detect({"cpu_percent": 97, "memory_percent": 93}, record=True)
    assert bad is True and score > 0.1 and details["contributing_factors"][0]["severity"] == "high"
    assert detector.detect({"cpu_percent": 40, "memory_percent": 55})[0] is False
    assert len(detector.get_anomaly_history()) == 1


def test_timestamps_are_utc(admin, real):
    assert admin("GET", "/metrics/current").json()["timestamp"].endswith("Z")


def test_demo_mode_works_everywhere(admin, demo):
    for path in ("/cluster/info", "/cluster/health", "/cluster/summary", "/cluster/pods", "/cluster/events",
                 "/metrics/current", "/metrics/history", "/metrics/summary", "/logs/aggregate", "/logs/stats",
                 "/logs/search?query=database", "/alerts/active", "/alerts/stats", "/namespaces",
                 "/namespaces/production/summary", "/namespaces/production/health"):
        assert admin("GET", path).status_code == 200, path
    assert admin("GET", "/cluster/info").json()["demo_mode"] is True
    assert len(admin("GET", "/metrics/history").json()["data"]) >= 60
    assert {a["resource"] for a in admin("GET", "/alerts/active").json()["alerts"]} >= {"node-2"}
    assert admin("POST", "/cluster/deployments/production/web-frontend/scale?replicas=5").status_code == 200
    names = [p["name"] for p in admin("GET", "/cluster/pods?namespace=production").json()]
    assert sum(n.startswith("web-frontend") for n in names) == 5
