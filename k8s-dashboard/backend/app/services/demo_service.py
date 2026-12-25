"""Sample cluster used only when DEMO_MODE=true. It never contacts Kubernetes."""
import math
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.services.kubernetes_service import KubernetesService
from app.utils.clock import now_iso, to_iso

GIB = 1024 ** 3


def _ago(**kwargs) -> str:
    return to_iso(datetime.now(timezone.utc) - timedelta(**kwargs))


def _wave(t: float, base: float, size: float, period: float, phase: float = 0) -> float:
    """Smooth, repeatable variation so demo charts look like real load."""
    return base + size * (0.7 * math.sin(2 * math.pi * t / period + phase)
                          + 0.3 * math.sin(2 * math.pi * t / (period / 3.7) + phase))


class DemoKubernetesService(KubernetesService):
    demo = True

    def __init__(self):
        self.allowed_namespaces = None
        self._connected = False
        self._lock = threading.Lock()
        self._init_state()
        self._nodes = [
            {"name": f"node-{i}", "status": "Ready", "roles": roles, "cpu": cpu, "memory": mem,
             "pods": "110", "os": "Ubuntu 24.04", "kernel": "6.8.0",
             "container_runtime": "containerd://1.7.22", "created": _ago(days=90)}
            for i, roles, cpu, mem in (
                (1, ["control-plane"], "4", "16Gi"), (2, ["worker"], "8", "32Gi"), (3, ["worker"], "8", "32Gi"))
        ]
        self._deployments = [
            self._deployment("nginx", "default", 2, 2),
            self._deployment("api-server", "production", 2, 1),
            self._deployment("web-frontend", "production", 3, 3),
            self._deployment("grafana", "monitoring", 1, 1),
        ]
        self._pods = [
            self._pod("redis-master-0", "default", "node-2", "redis"),
            self._pod("prometheus-0", "monitoring", "node-2", "prometheus", restarts=1),
            self._pod("nginx-7bf8c77b5b-x2j4k", "default", "node-2", "nginx"),
            self._pod("nginx-7bf8c77b5b-p9w3d", "default", "node-3", "nginx"),
            self._pod("api-server-6f8d9c7b8-abc12", "production", "node-3", "api", "CrashLoopBackOff", 8),
            self._pod("api-server-6f8d9c7b8-k7m2q", "production", "node-2", "api"),
            self._pod("web-frontend-5d4c3b2a1-xyz99", "production", "node-3", "web"),
            self._pod("web-frontend-5d4c3b2a1-h4t8r", "production", "node-2", "web"),
            self._pod("web-frontend-5d4c3b2a1-n6v1c", "production", "node-3", "web"),
            self._pod("grafana-7c8b6a5d4-qrs78", "monitoring", "node-3", "grafana"),
        ]

    @staticmethod
    def _pod(name, namespace, node, container, status="Running", restarts=0) -> Dict[str, Any]:
        return {"name": name, "namespace": namespace, "status": status, "node": node,
                "ip": f"10.244.{node[-1]}.{sum(map(ord, name)) % 250 + 2}", "containers": [container],
                "restarts": restarts, "created": _ago(days=3)}

    @staticmethod
    def _deployment(name, namespace, replicas, ready) -> Dict[str, Any]:
        return {"name": name, "namespace": namespace, "replicas": replicas, "ready_replicas": ready,
                "available_replicas": ready, "strategy": "RollingUpdate", "created": _ago(days=30)}

    @staticmethod
    def _filter(items: List[Dict[str, Any]], namespace: Optional[str]) -> List[Dict[str, Any]]:
        return [dict(i) for i in items if not namespace or i["namespace"] == namespace]

    def ensure_connected(self) -> bool:
        return False

    def get_cluster_info(self) -> Dict[str, Any]:
        return {"kubernetes_version": "v1.31.2 (demo)", "platform": "linux/amd64",
                "connected": False, "demo_mode": True, "timestamp": now_iso()}

    def get_nodes(self):
        return [dict(n) for n in self._nodes]

    def get_namespaces(self):
        return [{"name": n, "status": "Active", "created": _ago(days=90)}
                for n in ("default", "kube-system", "monitoring", "production")]

    def get_pods(self, namespace=None):
        return self._filter(self._pods, namespace)

    def get_deployments(self, namespace=None):
        return self._filter(self._deployments, namespace)

    def get_services(self, namespace=None):
        def svc(name, ns, kind, ip, port, external=None):
            return {"name": name, "namespace": ns, "type": kind, "cluster_ip": ip, "external_ip": external,
                    "ports": [{"port": port, "target_port": port, "protocol": "TCP"}], "created": _ago(days=30)}
        return self._filter([
            svc("kubernetes", "default", "ClusterIP", "10.96.0.1", 443),
            svc("nginx", "default", "LoadBalancer", "10.96.10.50", 80, "203.0.113.10"),
            svc("api", "production", "ClusterIP", "10.96.20.100", 8080),
            svc("prometheus", "monitoring", "NodePort", "10.96.30.50", 9090),
        ], namespace)

    def get_events(self, namespace=None, limit=100):
        def event(kind, reason, message, ns, obj, count, minutes):
            return {"type": kind, "reason": reason, "message": message, "namespace": ns, "object": obj,
                    "count": count, "first_seen": _ago(minutes=minutes + 30), "last_seen": _ago(minutes=minutes)}
        return self._filter([
            event("Warning", "BackOff", "Back-off restarting failed container api", "production",
                  "Pod/api-server-6f8d9c7b8-abc12", 24, 2),
            event("Warning", "Unhealthy", "Readiness probe failed: connection refused", "production",
                  "Pod/api-server-6f8d9c7b8-abc12", 9, 4),
            event("Normal", "ScalingReplicaSet", "Scaled up replica set web-frontend-5d4c3b2a1 to 3",
                  "production", "Deployment/web-frontend", 1, 38),
            event("Normal", "Pulled", "Container image already present on machine", "default",
                  "Pod/nginx-7bf8c77b5b-x2j4k", 1, 55),
        ], namespace)[:limit]

    def get_pod_logs(self, name, namespace, container=None, tail_lines=100, since_seconds=None, timestamps=False):
        pod = next((p for p in self._pods if p["name"] == name and p["namespace"] == namespace), None)
        if pod is None:
            return ""
        if pod["status"] == "Running":
            lines = [(9, "INFO  GET /health 200 2ms"), (7, "INFO  GET /api/items 200 41ms"),
                     (5, "WARN  slow query took 812ms"), (3, "INFO  GET /health 200 2ms"),
                     (1, "INFO  POST /api/orders 201 63ms")]
        else:
            lines = [(6, "INFO  Starting api"), (5, "INFO  Connecting to database db:5432"),
                     (4, "ERROR Database connection refused (db:5432)"), (3, "ERROR Startup failed, exiting with code 1")]
        lines = [(m, t) for m, t in lines if not since_seconds or m * 60 <= since_seconds][-tail_lines:]
        return "\n".join(f"{_ago(minutes=m)} {t}" if timestamps else t for m, t in lines)

    def get_node_usage(self):
        return self.usage_at(time.time())

    def usage_at(self, t: float) -> Dict[str, Dict[str, float]]:
        # node-2 sits above the memory alert threshold on purpose.
        return {
            "node-1": {"cpu": 4 * _wave(t, 28, 6, 1500) / 100, "memory": 16 * GIB * _wave(t, 46, 2, 2400) / 100},
            "node-2": {"cpu": 8 * _wave(t, 61, 12, 1800, 1) / 100, "memory": 32 * GIB * _wave(t, 96.6, 0.4, 2100) / 100},
            "node-3": {"cpu": 8 * _wave(t, 44, 10, 1300, 2) / 100, "memory": 32 * GIB * _wave(t, 58, 3, 2700, 1) / 100},
        }

    def get_network_rates(self):
        return self.network_at(time.time())

    def network_at(self, t: float) -> Dict[str, Optional[float]]:
        return {"network_in": _wave(t, 310, 90, 1700), "network_out": _wave(t, 170, 55, 1700, 0.6)}

    def delete_pod(self, namespace, pod_name):
        for pod in self._pods:
            if pod["name"] == pod_name and pod["namespace"] == namespace:
                pod.update(restarts=0, created=now_iso())

    def scale_deployment(self, namespace, deployment_name, replicas):
        deployment = next((d for d in self._deployments
                           if d["name"] == deployment_name and d["namespace"] == namespace), None)
        if deployment is None:
            return
        deployment.update(replicas=replicas, ready_replicas=replicas, available_replicas=replicas)
        mine = [p for p in self._pods if p["namespace"] == namespace and p["name"].startswith(deployment_name + "-")]
        others = [p for p in self._pods if p not in mine]
        mine = mine[:replicas]
        while len(mine) < replicas:
            n = len(mine)
            mine.append(self._pod(f"{deployment_name}-demo-{n:05d}", namespace, f"node-{n % 2 + 2}", deployment_name))
        self._pods = others + mine
