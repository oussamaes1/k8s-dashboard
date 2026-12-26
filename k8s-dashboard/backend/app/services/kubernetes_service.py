"""
Kubernetes access layer.

One KubernetesService instance represents one cluster. It owns its own API
client, metric history and anomaly detector, so clusters never share state.

Errors are raised, never hidden behind sample data: sample data only exists in
DemoKubernetesService (see demo_service.py).
"""
import logging
import os
import threading
import time
from collections import deque
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from kubernetes.utils.quantity import parse_quantity

from app.config import settings
from app.services.anomaly_detector import AnomalyDetector
from app.utils.clock import now_iso, to_iso

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = (3, 15)  # connect, read (seconds)
RECONNECT_INTERVAL = 30


class ClusterUnavailableError(Exception):
    """The cluster cannot be reached or rejected the request."""


class NamespaceForbiddenError(Exception):
    """The namespace is outside the ones allowed for this cluster."""


class WriteActionsDisabledError(Exception):
    """A change was requested while ENABLE_WRITE_ACTIONS is off."""


def quantity(value: Any) -> float:
    """Convert a Kubernetes quantity ('250m', '16Gi', '123n') to a float in base units."""
    try:
        return float(parse_quantity(str(value)))
    except (ValueError, TypeError, ArithmeticError):
        return 0.0


class KubernetesService:
    demo = False

    def __init__(
        self,
        in_cluster: bool = False,
        config_path: Optional[str] = None,
        config_dict: Optional[Dict[str, Any]] = None,
        api_server: Optional[str] = None,
        token: Optional[str] = None,
        allowed_namespaces: Optional[List[str]] = None,
    ):
        """
        Exactly one credential source is used, in this order: in_cluster,
        api_server + token, config_dict, config_path.

        allowed_namespaces: None means unrestricted; a list (even empty) is enforced.
        """
        self.in_cluster = in_cluster
        self.config_path = config_path
        self.config_dict = config_dict
        self.api_server = api_server
        self.token = token
        self.allowed_namespaces = allowed_namespaces
        self._connected = False
        self._last_attempt = 0.0
        self._lock = threading.Lock()
        self._init_state()
        self.connect()

    def _init_state(self) -> None:
        self.detector = AnomalyDetector(
            contamination=settings.ANOMALY_CONTAMINATION,
            n_estimators=settings.ANOMALY_N_ESTIMATORS,
        )
        self.history: deque = deque(maxlen=1440)
        self.alerts: Dict[str, Dict[str, Any]] = {}
        self.state_lock = threading.RLock()

    # ------------------------------------------------------------ connection
    def connect(self) -> bool:
        """(Re)build the API client and check that the cluster answers."""
        self._last_attempt = time.monotonic()
        try:
            api = client.ApiClient(self._build_configuration())
            client.VersionApi(api).get_code(_request_timeout=REQUEST_TIMEOUT)
        except Exception as exc:
            logger.warning("Kubernetes cluster not reachable: %s", exc)
            self._connected = False
            return False
        self._core_v1 = client.CoreV1Api(api)
        self._apps_v1 = client.AppsV1Api(api)
        self._custom = client.CustomObjectsApi(api)
        self._version = client.VersionApi(api)
        self._connected = True
        return True

    def _build_configuration(self) -> client.Configuration:
        # A private Configuration: the library's global default would be shared
        # between clusters and could send one user's request to another cluster.
        cfg = client.Configuration()
        if self.in_cluster:
            config.load_incluster_config(client_configuration=cfg)
        elif self.api_server and self.token:
            cfg.host = self.api_server
            cfg.api_key = {"authorization": self.token}
            cfg.api_key_prefix = {"authorization": "Bearer"}
        elif self.config_dict:
            config.load_kube_config_from_dict(self.config_dict, client_configuration=cfg)
        else:
            config.load_kube_config(config_file=self.config_path, client_configuration=cfg)

        # Inside Docker, "localhost" is the container. Reach the host instead but
        # keep verifying the certificate against the original name.
        hostname = urlparse(cfg.host).hostname
        if os.path.exists("/.dockerenv") and hostname in ("127.0.0.1", "localhost"):
            cfg.host = cfg.host.replace(hostname, "host.docker.internal", 1)
            cfg.tls_server_name = hostname
        return cfg

    def is_connected(self) -> bool:
        return self._connected

    def ensure_connected(self) -> bool:
        """Retry a failed connection, at most once every RECONNECT_INTERVAL seconds."""
        with self._lock:
            if not self._connected and time.monotonic() - self._last_attempt > RECONNECT_INTERVAL:
                self.connect()
        return self._connected

    def _call(self, func: Callable, *args, **kwargs):
        self._require_connection()
        kwargs.setdefault("_request_timeout", REQUEST_TIMEOUT)
        try:
            return func(*args, **kwargs)
        except ApiException as exc:
            logger.warning("Kubernetes API error %s: %s", exc.status, exc.reason)
            raise ClusterUnavailableError(
                f"Kubernetes API returned {exc.status} {exc.reason}"
            ) from exc
        except Exception as exc:
            logger.warning("Kubernetes request failed: %s", exc)
            raise ClusterUnavailableError("The Kubernetes cluster did not respond") from exc

    # ------------------------------------------------------------ namespaces
    def check_namespace(self, namespace: str) -> None:
        if self.allowed_namespaces is not None and namespace not in self.allowed_namespaces:
            raise NamespaceForbiddenError(f"Namespace '{namespace}' is not allowed for this cluster")

    def _require_connection(self) -> None:
        if not self._connected:
            raise ClusterUnavailableError("No Kubernetes cluster is connected")

    def _list(self, api: str, namespaced_method: str, all_method: str, namespace: Optional[str], **kwargs) -> list:
        """List objects without ever crossing the namespace restriction."""
        self._require_connection()
        namespaced = getattr(getattr(self, api), namespaced_method)
        everywhere = getattr(getattr(self, api), all_method)
        if namespace:
            self.check_namespace(namespace)
            return self._call(namespaced, namespace, **kwargs).items
        if self.allowed_namespaces is not None:
            items: list = []
            for name in self.allowed_namespaces:
                items.extend(self._call(namespaced, name, **kwargs).items)
            return items
        return self._call(everywhere, **kwargs).items

    # ----------------------------------------------------------------- reads
    def get_cluster_info(self) -> Dict[str, Any]:
        self._require_connection()
        version = self._call(self._version.get_code)
        return {
            "kubernetes_version": version.git_version,
            "platform": version.platform,
            "connected": True,
            "demo_mode": False,
            "timestamp": now_iso(),
        }

    def get_nodes(self) -> List[Dict[str, Any]]:
        self._require_connection()
        return [self._parse_node(node) for node in self._call(self._core_v1.list_node).items]

    def get_namespaces(self) -> List[Dict[str, Any]]:
        self._require_connection()
        if self.allowed_namespaces is not None:
            # A restricted credential often may not list namespaces at all.
            return [{"name": n, "status": "Active", "created": None} for n in self.allowed_namespaces]
        return [
            {
                "name": ns.metadata.name,
                "status": ns.status.phase,
                "created": to_iso(ns.metadata.creation_timestamp),
            }
            for ns in self._call(self._core_v1.list_namespace).items
        ]

    def get_pods(self, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        pods = self._list(
            "_core_v1",
            "list_namespaced_pod",
            "list_pod_for_all_namespaces",
            namespace,
        )
        return [self._parse_pod(pod) for pod in pods]

    def get_deployments(self, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        items = self._list(
            "_apps_v1",
            "list_namespaced_deployment",
            "list_deployment_for_all_namespaces",
            namespace,
        )
        return [self._parse_deployment(item) for item in items]

    def get_services(self, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        items = self._list(
            "_core_v1",
            "list_namespaced_service",
            "list_service_for_all_namespaces",
            namespace,
        )
        return [self._parse_service(item) for item in items]

    def get_events(self, namespace: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        items = self._list(
            "_core_v1",
            "list_namespaced_event",
            "list_event_for_all_namespaces",
            namespace,
            limit=limit,
        )
        events = [self._parse_event(item) for item in items]
        events.sort(key=lambda e: e.get("last_seen") or "", reverse=True)
        return events[:limit]

    def get_pod_logs(
        self,
        name: str,
        namespace: str,
        container: Optional[str] = None,
        tail_lines: int = 100,
        since_seconds: Optional[int] = None,
        timestamps: bool = False,
    ) -> str:
        self.check_namespace(namespace)
        options: Dict[str, Any] = {"tail_lines": tail_lines, "timestamps": timestamps}
        if container:
            options["container"] = container
        if since_seconds:
            options["since_seconds"] = since_seconds
        self._require_connection()
        return self._call(self._core_v1.read_namespaced_pod_log, name, namespace, **options) or ""

    def get_node_usage(self) -> Optional[Dict[str, Dict[str, float]]]:
        """
        CPU (cores) and memory (bytes) used per node, from metrics-server.
        None when metrics-server is not installed.
        """
        self._require_connection()
        try:
            result = self._custom.list_cluster_custom_object(
                "metrics.k8s.io", "v1beta1", "nodes", _request_timeout=REQUEST_TIMEOUT
            )
        except Exception as exc:
            logger.info("metrics-server not available: %s", getattr(exc, "reason", exc))
            return None
        return {
            item["metadata"]["name"]: {
                "cpu": quantity(item.get("usage", {}).get("cpu", 0)),
                "memory": quantity(item.get("usage", {}).get("memory", 0)),
            }
            for item in result.get("items", [])
        }

    def get_network_rates(self) -> Dict[str, Optional[float]]:
        """metrics-server has no network data, so real clusters report None."""
        return {"network_in": None, "network_out": None}

    # ---------------------------------------------------------------- writes
    def _check_write(self, namespace: str) -> None:
        if not settings.ENABLE_WRITE_ACTIONS:
            raise WriteActionsDisabledError(
                "This dashboard is read-only. Set ENABLE_WRITE_ACTIONS=true to allow changes."
            )
        self.check_namespace(namespace)
        self._require_connection()

    def delete_pod(self, namespace: str, pod_name: str) -> None:
        self._check_write(namespace)
        self._call(self._core_v1.delete_namespaced_pod, pod_name, namespace)

    def scale_deployment(self, namespace: str, deployment_name: str, replicas: int) -> None:
        self._check_write(namespace)
        self._call(
            self._apps_v1.patch_namespaced_deployment_scale,
            deployment_name,
            namespace,
            {"spec": {"replicas": replicas}},
        )

    # --------------------------------------------------------------- parsers
    @staticmethod
    def _parse_node(node) -> Dict[str, Any]:
        ready = next((c.status for c in node.status.conditions or [] if c.type == "Ready"), "Unknown")
        info = node.status.node_info
        capacity = node.status.capacity or {}
        roles = [
            key.split("/", 1)[1]
            for key in (node.metadata.labels or {})
            if key.startswith("node-role.kubernetes.io/")
        ]
        return {
            "name": node.metadata.name,
            "status": "Ready" if ready == "True" else "NotReady",
            "roles": roles or ["worker"],
            "cpu": capacity.get("cpu", "N/A"),
            "memory": capacity.get("memory", "N/A"),
            "pods": capacity.get("pods", "N/A"),
            "os": info.os_image if info else "N/A",
            "kernel": info.kernel_version if info else "N/A",
            "container_runtime": info.container_runtime_version if info else "N/A",
            "created": to_iso(node.metadata.creation_timestamp),
        }

    @staticmethod
    def _parse_pod(pod) -> Dict[str, Any]:
        statuses = pod.status.container_statuses or []
        # "phase" stays Running while a container crash-loops; show the real reason.
        waiting = next(
            (
                s.state.waiting.reason
                for s in statuses
                if s.state and s.state.waiting and s.state.waiting.reason
                and s.state.waiting.reason not in ("ContainerCreating", "PodInitializing")
            ),
            None,
        )
        return {
            "name": pod.metadata.name,
            "namespace": pod.metadata.namespace,
            "status": waiting or pod.status.phase,
            "node": pod.spec.node_name,
            "ip": pod.status.pod_ip,
            "containers": [c.name for c in pod.spec.containers],
            "restarts": sum(s.restart_count or 0 for s in statuses),
            "created": to_iso(pod.metadata.creation_timestamp),
        }

    @staticmethod
    def _parse_deployment(deployment) -> Dict[str, Any]:
        return {
            "name": deployment.metadata.name,
            "namespace": deployment.metadata.namespace,
            "replicas": deployment.spec.replicas or 0,
            "ready_replicas": deployment.status.ready_replicas or 0,
            "available_replicas": deployment.status.available_replicas or 0,
            "strategy": deployment.spec.strategy.type if deployment.spec.strategy else "N/A",
            "created": to_iso(deployment.metadata.creation_timestamp),
        }

    @staticmethod
    def _parse_service(service) -> Dict[str, Any]:
        return {
            "name": service.metadata.name,
            "namespace": service.metadata.namespace,
            "type": service.spec.type,
            "cluster_ip": service.spec.cluster_ip,
            "external_ip": service.spec.external_i_ps[0] if service.spec.external_i_ps else None,
            "ports": [
                {"port": p.port, "target_port": p.target_port, "protocol": p.protocol}
                for p in (service.spec.ports or [])
            ],
            "created": to_iso(service.metadata.creation_timestamp),
        }

    @staticmethod
    def _parse_event(event) -> Dict[str, Any]:
        return {
            "type": event.type,
            "reason": event.reason,
            "message": event.message or "",
            "namespace": event.metadata.namespace,
            "object": f"{event.involved_object.kind}/{event.involved_object.name}",
            "count": event.count or 1,
            "first_seen": to_iso(event.first_timestamp or event.event_time),
            "last_seen": to_iso(event.last_timestamp or event.event_time),
        }
