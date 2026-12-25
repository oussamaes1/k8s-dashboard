"""
Logs API Routes
"""
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query, Request

from app.api.routes.auth import get_current_user
from app.middleware import resolve_user_k8s_service
from app.services import log_reader
from app.utils.clock import now_iso

router = APIRouter()


def _service(request: Request, current_user = Depends(get_current_user)):
    return resolve_user_k8s_service(request, current_user.id)


@router.get("/pods/{namespace}/{pod_name}")
def get_pod_logs(
    namespace: str,
    pod_name: str,
    container: Optional[str] = None,
    tail_lines: int = Query(default=100, ge=1, le=5000),
    service = Depends(_service),
) -> Dict[str, Any]:
    """Logs of one pod"""
    return {
        "pod": pod_name,
        "namespace": namespace,
        "container": container,
        "lines": tail_lines,
        "logs": service.get_pod_logs(pod_name, namespace, container, tail_lines),
        "timestamp": now_iso(),
    }


@router.get("/search")
def search_logs(
    query: str = Query(..., min_length=1),
    namespace: Optional[str] = None,
    severity: Optional[str] = None,
    limit: int = Query(default=100, ge=1, le=1000),
    since_minutes: int = Query(default=60, ge=1, le=1440),
    service = Depends(_service),
) -> Dict[str, Any]:
    """Search recent log lines (up to 20 pods, 200 lines each)"""
    entries, coverage = log_reader.collect(service, namespace, since_minutes)
    found = [e for e in entries if log_reader.matches(e, query, severity)][:limit]
    return {"query": query, "namespace": namespace, "severity": severity,
            "count": len(found), "logs": found, **coverage}


@router.get("/aggregate")
def get_aggregated_logs(
    namespace: Optional[str] = None,
    severity: Optional[str] = None,
    since_minutes: int = Query(default=60, ge=1, le=1440),
    limit: int = Query(default=200, ge=1, le=1000),
    service = Depends(_service),
) -> Dict[str, Any]:
    """Recent log lines from all pods, newest first"""
    entries, coverage = log_reader.collect(service, namespace, since_minutes, tail_lines=50)
    found = [e for e in entries if log_reader.matches(e, None, severity)][:limit]
    return {"namespace": namespace, "since_minutes": since_minutes,
            "count": len(found), "logs": found, **coverage}


@router.get("/stats")
def get_log_stats(
    namespace: Optional[str] = None,
    since_minutes: int = Query(default=60, ge=1, le=1440),
    service = Depends(_service),
) -> Dict[str, Any]:
    """Counts over the recent log lines that were read"""
    entries, coverage = log_reader.collect(service, namespace, since_minutes)
    return {"timestamp": now_iso(), "since_minutes": since_minutes,
            "stats": log_reader.stats(entries), "demo_mode": service.demo, **coverage}
