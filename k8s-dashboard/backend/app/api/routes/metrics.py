"""
Metrics API Routes
Endpoints for cluster metrics and anomaly detection
"""
from fastapi import APIRouter, HTTPException, Query, Request, Depends
from typing import Dict, Any, List, Optional
from pydantic import BaseModel
from app.api.routes.auth import get_current_user
from app.middleware import resolve_user_k8s_service
from app.services import monitor
from app.services.anomaly_detector import AnomalyDetector
from app.services.kubernetes_service import quantity
from app.utils.clock import now_iso

router = APIRouter()


class MetricsInput(BaseModel):
    """Input model for metrics"""
    cpu_percent: float = 0
    memory_percent: float = 0
    disk_percent: float = 0
    network_in_bytes: float = 0
    network_out_bytes: float = 0
    pod_count: float = 0
    pod_restarts: float = 0


def _service(request: Request, current_user = Depends(get_current_user)):
    return resolve_user_k8s_service(request, current_user.id)


@router.get("/current")
def get_current_metrics(service = Depends(_service)) -> Dict[str, Any]:
    """Current cluster totals. Utilisation is null when metrics-server is not installed."""
    data = monitor.snapshot(service)
    nodes, pods = data["nodes"], data["pods"]
    return {
        "timestamp": now_iso(),
        "cluster": {
            "nodes_total": len(nodes),
            "nodes_ready": sum(n["status"] == "Ready" for n in nodes),
            "pods_total": len(pods),
            "pods_running": sum(p["status"] == "Running" for p in pods),
            "pods_pending": sum(p["status"] == "Pending" for p in pods),
            "total_restarts": sum(p["restarts"] for p in pods),
            "cpu_utilization_percent": data["usage"]["cpu_percent"],
            "memory_utilization_percent": data["usage"]["memory_percent"],
        },
        "resources": {
            "total_cpu_capacity": sum(quantity(n["cpu"]) for n in nodes),
            "total_memory_capacity": round(sum(quantity(n["memory"]) for n in nodes) / 1024 ** 2),  # MiB
            "total_pods_capacity": int(sum(quantity(n["pods"]) for n in nodes)),
        },
        "metrics_available": data["metrics_available"],
        "network_available": data["network"]["network_in"] is not None,
        "demo_mode": service.demo,
    }


@router.get("/nodes/{node_name}")
def get_node_metrics(node_name: str, service = Depends(_service)) -> Dict[str, Any]:
    """Usage of one node"""
    data = monitor.snapshot(service)
    node = next((n for n in data["nodes"] if n["name"] == node_name), None)
    if node is None:
        raise HTTPException(status_code=404, detail=f"Node {node_name} not found")
    usage = data["node_usage"][node_name]
    return {
        "node": node_name,
        "timestamp": now_iso(),
        "cpu": {"capacity": node["cpu"], "usage_percent": usage["cpu_percent"]},
        "memory": {"capacity": node["memory"], "usage_percent": usage["memory_percent"]},
        "pods": {
            "capacity": node["pods"],
            "running": sum(p["node"] == node_name and p["status"] == "Running" for p in data["pods"]),
        },
    }


@router.post("/detect")
def detect_anomaly(metrics: MetricsInput, _user = Depends(get_current_user)) -> Dict[str, Any]:
    """Check values you provide against fixed thresholds (the trained model only fits live cluster data)."""
    values = metrics.model_dump()
    is_anomaly, score, details = AnomalyDetector.check_rules(values)
    return {"is_anomaly": is_anomaly, "anomaly_score": score, "details": details, "input_metrics": values}


@router.get("/anomalies")
def get_anomaly_history(
    limit: int = Query(default=20, ge=1, le=100), service = Depends(_service)
) -> List[Dict[str, Any]]:
    """Anomalies found in this cluster since the server started, newest first"""
    return service.detector.get_anomaly_history(limit)


@router.get("/summary")
def get_metrics_summary(service = Depends(_service)) -> Dict[str, Any]:
    """What the anomaly model has learned so far"""
    return service.detector.get_metrics_summary()


@router.get("/history")
def get_metrics_history(
    metric: Optional[str] = None,
    limit: int = Query(default=360, ge=1, le=1440),
    since_minutes: Optional[int] = Query(default=None, ge=1, le=1440),
    service = Depends(_service),
) -> Dict[str, Any]:
    """Samples recorded while the dashboard was in use (kept in memory)"""
    points = monitor.history(service, limit, since_minutes)
    if metric:
        points = [{"timestamp": p["timestamp"], metric: p.get(metric)} for p in points]
    return {"data": points, "metric": metric or "all", "count": len(points)}
