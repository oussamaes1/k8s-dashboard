"""Turns raw cluster data into utilisation, history, health and alerts."""
import hashlib
import operator
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.config import settings
from app.services.anomaly_detector import FAILED_STATES
from app.services.kubernetes_service import KubernetesService, quantity
from app.utils.clock import now_iso, to_iso

OPERATORS = {"gt": operator.gt, "lt": operator.lt, "eq": operator.eq, "gte": operator.ge, "lte": operator.le}
ALERT_METRICS = ("cpu_percent", "memory_percent", "pod_restarts", "pods_failed", "pods_pending", "nodes_not_ready")

DEFAULT_RULES = [
    ("rule-1", "High CPU Usage", "Node CPU above 80%", "cpu_percent", 80.0, "warning"),
    ("rule-2", "Critical Memory Usage", "Node memory above 95%", "memory_percent", 95.0, "critical"),
    ("rule-3", "Pod Restart Alert", "Pod restarted more than 5 times", "pod_restarts", 5.0, "error"),
    ("rule-4", "Node Not Ready", "A node stopped reporting Ready", "nodes_not_ready", 0.0, "critical"),
]
alert_rules: Dict[str, Dict[str, Any]] = {
    rid: {"id": rid, "name": name, "description": text, "metric": metric, "operator": "gt",
          "threshold": threshold, "severity": severity, "enabled": True, "created": now_iso()}
    for rid, name, text, metric, threshold, severity in DEFAULT_RULES
}


def _percent(used: Optional[float], capacity: float) -> Optional[float]:
    return round(used / capacity * 100, 1) if used is not None and capacity else None


def node_utilisation(nodes: List[Dict], usage: Optional[Dict[str, Dict[str, float]]]) -> Dict[str, Dict[str, Optional[float]]]:
    result = {}
    for node in nodes:
        used = (usage or {}).get(node["name"], {})
        result[node["name"]] = {
            "cpu_percent": _percent(used.get("cpu"), quantity(node.get("cpu"))),
            "memory_percent": _percent(used.get("memory"), quantity(node.get("memory"))),
        }
    return result


def cluster_utilisation(nodes: List[Dict], usage: Optional[Dict[str, Dict[str, float]]]) -> Dict[str, Optional[float]]:
    """Percent of total capacity, counting only nodes that report usage."""
    reporting = [n for n in nodes if n["name"] in (usage or {})]
    return {
        f"{kind}_percent": _percent(
            sum(usage[n["name"]][kind] for n in reporting) if reporting else None,
            sum(quantity(n.get(kind)) for n in reporting),
        )
        for kind in ("cpu", "memory")
    }


def snapshot(service: KubernetesService) -> Dict[str, Any]:
    """Read the cluster once and record a history sample when one is due."""
    nodes, pods, usage = service.get_nodes(), service.get_pods(), service.get_node_usage()
    data = {
        "nodes": nodes,
        "pods": pods,
        "node_usage": node_utilisation(nodes, usage),
        "usage": cluster_utilisation(nodes, usage),
        "network": service.get_network_rates(),
        "metrics_available": usage is not None,
    }
    with service.state_lock:
        if service.demo and not service.history:
            _seed_demo_history(service, nodes, len(pods))
        last = service.history[-1]["_time"] if service.history else 0
        if time.time() - last >= settings.SAMPLE_INTERVAL_SECONDS:
            service.history.append(_point(time.time(), data["usage"], len(pods), data["network"]))
            service.detector.observe(health_metrics(data))
    return data


def _point(t: float, usage: Dict, pod_count: int, network: Dict) -> Dict[str, Any]:
    return {"_time": t, "timestamp": to_iso(datetime.fromtimestamp(t, timezone.utc)),
            **usage, "disk_percent": None, "pod_count": pod_count, **network}


def _seed_demo_history(service, nodes: List[Dict], pod_count: int) -> None:
    now = time.time()
    for minutes in range(60, 0, -1):
        t = now - minutes * 60
        service.history.append(
            _point(t, cluster_utilisation(nodes, service.usage_at(t)), pod_count, service.network_at(t)))


def history(service: KubernetesService, limit: int, since_minutes: Optional[int] = None) -> List[Dict[str, Any]]:
    snapshot(service)
    with service.state_lock:
        points = list(service.history)
    if since_minutes:
        points = [p for p in points if p["_time"] >= time.time() - since_minutes * 60]
    return [{k: v for k, v in p.items() if k != "_time"} for p in points[-limit:]]


# --------------------------------------------------------------------- health
def health_metrics(data: Dict[str, Any]) -> Dict[str, float]:
    nodes, pods = data["nodes"], data["pods"]
    metrics = {
        "node_count": len(nodes),
        "node_ready_percent": 100 * sum(n["status"] == "Ready" for n in nodes) / len(nodes) if nodes else 0,
        "pod_count": len(pods),
        "pod_running_percent": 100 * sum(p["status"] == "Running" for p in pods) / len(pods) if pods else 0,
        "pod_failed_count": sum(p["status"] in FAILED_STATES for p in pods),
        # worst pod, not the sum: a sum only ever grows on a healthy, long-lived cluster
        "pod_restarts": max((p["restarts"] for p in pods), default=0),
    }
    for key, value in data["usage"].items():
        if value is not None:
            metrics[key] = value
    return {k: float(v) for k, v in metrics.items()}


SEVERITY_COST = {"critical": 30, "high": 12, "medium": 5, "low": 1}


def find_issues(data: Dict[str, Any], events: List[Dict]) -> List[Dict[str, Any]]:
    issues = []

    def add(kind, severity, resource, message, namespace=None):
        issues.append({"type": kind, "severity": severity, "resource": resource,
                       "namespace": namespace, "message": message})

    for node in data["nodes"]:
        if node["status"] != "Ready":
            add("node", "critical", node["name"], f"Node {node['name']} is not ready")
        memory = data["node_usage"][node["name"]]["memory_percent"]
        if memory is not None and memory > 95:
            add("node", "high", node["name"], f"Node {node['name']} memory is at {memory}%")
    for pod in data["pods"]:
        if pod["status"] in FAILED_STATES:
            add("pod", "high", pod["name"], f"Pod {pod['name']} is in {pod['status']} state", pod["namespace"])
        elif pod["restarts"] > 3:
            add("pod", "medium", pod["name"], f"Pod {pod['name']} has {pod['restarts']} restarts", pod["namespace"])
    for event in events:
        if event["type"] == "Warning":
            add("event", "low", event["object"], event["message"] or "Unknown warning", event["namespace"])
    return issues


def recommendations(issues: List[Dict]) -> List[str]:
    result = []
    if any(i["type"] == "node" and i["severity"] == "critical" for i in issues):
        result.append("Check nodes that are not ready: kubectl describe node <name>")
    if any("memory is at" in i["message"] for i in issues):
        result.append("A node is almost out of memory: move or limit its largest pods")
    if any(i["type"] == "pod" and i["severity"] == "high" for i in issues):
        result.append("Check the logs of failing pods, starting with the last error line")
    if any("restarts" in i["message"] for i in issues):
        result.append("Look into pods that restart often: possible crash loop or memory limit")
    if not result:
        result.append("Review the warning events" if issues else "No problems found")
    return result


def health(service: KubernetesService) -> Dict[str, Any]:
    data = snapshot(service)
    events = service.get_events()
    metrics = health_metrics(data)
    with service.state_lock:
        is_anomaly, score, details = service.detector.detect(metrics, record=True)
    issues = find_issues(data, events)

    cost = {s: SEVERITY_COST[s] * sum(i["severity"] == s for i in issues) for s in SEVERITY_COST}
    cost["low"] = min(cost["low"], 10)
    if details["method"] == "isolation_forest":
        cost["anomaly"] = 15 * score
    health_score = max(0, round(100 - sum(cost.values())))
    status = "healthy" if health_score >= 90 else "warning" if health_score >= 60 else "critical"

    def card(i):
        return {"resource_type": i["type"], "name": i["resource"], "namespace": i["namespace"],
                "severity": i["severity"], "message": i["message"]}

    anomalies = []
    if is_anomaly:
        names = ", ".join(f["feature"] for f in details["contributing_factors"][:3])
        anomalies.append({"resource_type": "cluster", "name": "Unusual cluster behaviour", "severity": "high",
                          "message": f"Unusual values: {names}" if names else "Unusual combination of metrics",
                          "details": {f["feature"]: round(f.get("current_value", f.get("value", 0)), 1)
                                      for f in details["contributing_factors"]}})
    return {
        "health_score": health_score,
        "status": status,
        "is_anomaly": is_anomaly,
        "anomaly_score": score,
        "detection_method": details["method"],
        "metrics": metrics,
        "nodes": {"total": len(data["nodes"])},
        "pods": {"total": len(data["pods"])},
        "deployments": {"total": len(service.get_deployments())},
        "issues": issues,
        "anomalies": anomalies,
        "warnings": [card(i) for i in issues],
        "recommendations": recommendations(issues),
        "demo_mode": service.demo,
        "timestamp": now_iso(),
    }


# --------------------------------------------------------------------- alerts
def _readings(data: Dict[str, Any], metric: str) -> List[Dict[str, Any]]:
    """Every (resource, value) a rule on `metric` should be compared with."""
    if metric in ("cpu_percent", "memory_percent"):
        return [{"resource": name, "namespace": None, "value": use[metric]}
                for name, use in data["node_usage"].items() if use[metric] is not None]
    if metric == "pod_restarts":
        return [{"resource": p["name"], "namespace": p["namespace"], "value": p["restarts"]} for p in data["pods"]]
    if metric == "nodes_not_ready":
        value = sum(n["status"] != "Ready" for n in data["nodes"])
    elif metric == "pods_failed":
        value = sum(p["status"] in FAILED_STATES for p in data["pods"])
    elif metric == "pods_pending":
        value = sum(p["status"] == "Pending" for p in data["pods"])
    else:
        return []
    return [{"resource": "cluster", "namespace": None, "value": value}]


def evaluate_alerts(service: KubernetesService) -> List[Dict[str, Any]]:
    """Compare current readings with the enabled rules and update this cluster's alerts."""
    data = snapshot(service)
    with service.state_lock:
        firing = set()
        for rule in list(alert_rules.values()):
            if not rule["enabled"]:
                continue
            for reading in _readings(data, rule["metric"]):
                if not OPERATORS[rule["operator"]](reading["value"], rule["threshold"]):
                    continue
                key = f"{rule['id']}|{reading['namespace']}|{reading['resource']}"
                alert_id = "alert-" + hashlib.sha256(key.encode()).hexdigest()[:12]
                firing.add(alert_id)
                alert = service.alerts.get(alert_id)
                if alert is None or alert.get("cleared"):
                    alert = {"id": alert_id, "status": "active", "triggered_at": now_iso(), "acknowledged_at": None,
                             "acknowledged_by": None, "resolved_at": None, "cleared": False}
                    service.alerts[alert_id] = alert
                unit = "%" if rule["metric"].endswith("percent") else ""
                alert.update(rule_id=rule["id"], rule_name=rule["name"], severity=rule["severity"],
                             threshold=rule["threshold"], message=f"{rule['metric'].replace('_', ' ')} is "
                             f"{reading['value']}{unit} on {reading['resource']}", **reading)
        for alert_id, alert in service.alerts.items():
            if alert_id not in firing and not alert["cleared"]:
                alert["cleared"] = True
                if alert["status"] != "resolved":
                    alert.update(status="resolved", resolved_at=now_iso())
        # keep the newest 500
        for old in sorted(service.alerts, key=lambda a: service.alerts[a]["triggered_at"])[:-500]:
            del service.alerts[old]
        alerts = [{k: v for k, v in a.items() if k != "cleared"} for a in service.alerts.values()]
    return sorted(alerts, key=lambda a: a["triggered_at"], reverse=True)


def triggered_last_24h(alerts: List[Dict]) -> int:
    cutoff = to_iso(datetime.now(timezone.utc) - timedelta(hours=24))
    return sum(a["triggered_at"] >= cutoff for a in alerts)
