"""  
Cluster API Routes
Endpoints for Kubernetes cluster management with RBAC
"""
from fastapi import APIRouter, HTTPException, Request, Depends, Query
from typing import List, Optional, Dict, Any
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from app.api.routes.auth import get_current_user
from app.database import get_db
from app.middleware import resolve_user_k8s_service
from app.services import monitor
from app.services.anomaly_detector import FAILED_STATES
from app.services.audit_service import audit_service
from app.services.kubernetes_service import ClusterUnavailableError
from app.utils.clock import now_iso

router = APIRouter()


def _require_admin(current_user):
    """Ensure current user has admin role."""
    if getattr(current_user, "role", None) != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")


@router.get("/info")
def get_cluster_info(request: Request, current_user = Depends(get_current_user)) -> Dict[str, Any]:
    """Get cluster information"""
    try:
        return resolve_user_k8s_service(request, current_user.id).get_cluster_info()
    except (ClusterUnavailableError, HTTPException) as exc:
        return {
            "connected": False,
            "demo_mode": False,
            "kubernetes_version": None,
            "platform": None,
            "error": getattr(exc, "detail", None) or str(exc),
            "timestamp": now_iso(),
        }


@router.get("/health")
def get_cluster_health(request: Request, current_user = Depends(get_current_user)) -> Dict[str, Any]:
    """Get comprehensive cluster health analysis with anomaly detection"""
    k8s_service = resolve_user_k8s_service(request, current_user.id)
    return monitor.health(k8s_service)


@router.get("/nodes")
def get_nodes(request: Request, current_user = Depends(get_current_user)) -> List[Dict[str, Any]]:
    """Get all nodes in the cluster"""
    k8s_service = resolve_user_k8s_service(request, current_user.id)
    return k8s_service.get_nodes()


@router.get("/nodes/{node_name}")
def get_node(node_name: str, request: Request, current_user = Depends(get_current_user)) -> Dict[str, Any]:
    """Get specific node details"""
    k8s_service = resolve_user_k8s_service(request, current_user.id)
    nodes = k8s_service.get_nodes()
    
    for node in nodes:
        if node.get("name") == node_name:
            return node
    
    raise HTTPException(status_code=404, detail=f"Node {node_name} not found")


@router.get("/namespaces")
def get_namespaces(request: Request, current_user = Depends(get_current_user)) -> List[Dict[str, Any]]:
    """Get all namespaces"""
    k8s_service = resolve_user_k8s_service(request, current_user.id)
    return k8s_service.get_namespaces()


@router.get("/pods")
def get_pods(
    request: Request,
    namespace: Optional[str] = None,
    current_user = Depends(get_current_user)
) -> List[Dict[str, Any]]:
    """Get all pods, optionally filtered by namespace"""
    k8s_service = resolve_user_k8s_service(request, current_user.id)
    return k8s_service.get_pods(namespace)


@router.get("/pods/{namespace}/{pod_name}")
def get_pod(namespace: str, pod_name: str, request: Request, current_user = Depends(get_current_user)) -> Dict[str, Any]:
    """Get specific pod details"""
    k8s_service = resolve_user_k8s_service(request, current_user.id)
    pods = k8s_service.get_pods(namespace)
    
    for pod in pods:
        if pod.get("name") == pod_name:
            return pod
    
    raise HTTPException(status_code=404, detail=f"Pod {pod_name} not found in namespace {namespace}")


@router.get("/deployments")
def get_deployments(
    request: Request,
    namespace: Optional[str] = None,
    current_user = Depends(get_current_user)
) -> List[Dict[str, Any]]:
    """Get all deployments"""
    k8s_service = resolve_user_k8s_service(request, current_user.id)
    return k8s_service.get_deployments(namespace)


@router.get("/services")
def get_services(
    request: Request,
    namespace: Optional[str] = None,
    current_user = Depends(get_current_user)
) -> List[Dict[str, Any]]:
    """Get all services"""
    k8s_service = resolve_user_k8s_service(request, current_user.id)
    return k8s_service.get_services(namespace)


async def _audited(db, request, user, action, kind, name, namespace, func, *args) -> None:
    """Run a change against the cluster and record the outcome in the audit log."""
    error = None
    try:
        await run_in_threadpool(func, *args)
    except Exception as exc:
        error = exc
    await audit_service.log_action(
        db=db,
        user_id=user.id,
        cluster_id=getattr(request.state, "cluster_id", None),
        action=action,
        resource_type=kind,
        resource_name=name,
        namespace=namespace,
        status="failed" if error else "success",
        error_message=str(error) if error else None,
    )
    if error:
        raise error


@router.post("/pods/{namespace}/{pod_name}/restart")
async def restart_pod(
    namespace: str,
    pod_name: str,
    request: Request,
    current_user = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Delete a pod so its controller recreates it (admin only, needs ENABLE_WRITE_ACTIONS)."""
    _require_admin(current_user)
    service = await run_in_threadpool(resolve_user_k8s_service, request, current_user.id)
    await _audited(db, request, current_user, "restart_pod", "pod", pod_name, namespace,
                   service.delete_pod, namespace, pod_name)
    return {
        "success": True,
        "message": f"Pod '{pod_name}' deleted; its controller will recreate it",
        "pod_name": pod_name,
        "namespace": namespace,
    }


@router.post("/deployments/{namespace}/{deployment_name}/scale")
async def scale_deployment(
    namespace: str,
    deployment_name: str,
    request: Request,
    replicas: int = Query(..., ge=0, le=100),
    current_user = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Scale a deployment (admin only, needs ENABLE_WRITE_ACTIONS)."""
    _require_admin(current_user)
    service = await run_in_threadpool(resolve_user_k8s_service, request, current_user.id)
    await _audited(db, request, current_user, "scale_deployment", "deployment", deployment_name, namespace,
                   service.scale_deployment, namespace, deployment_name, replicas)
    return {
        "success": True,
        "message": f"Deployment '{deployment_name}' scaled to {replicas} replicas",
        "deployment_name": deployment_name,
        "namespace": namespace,
        "replicas": replicas,
    }


@router.get("/events")
def get_events(
    request: Request,
    namespace: Optional[str] = None,
    limit: int = Query(default=100, ge=1, le=1000),
    current_user = Depends(get_current_user)
) -> List[Dict[str, Any]]:
    """Get cluster events"""
    k8s_service = resolve_user_k8s_service(request, current_user.id)
    return k8s_service.get_events(namespace, limit)


@router.get("/summary")
def get_cluster_summary(request: Request, current_user = Depends(get_current_user)) -> Dict[str, Any]:
    """Get cluster summary with counts"""
    k8s_service = resolve_user_k8s_service(request, current_user.id)
    
    nodes = k8s_service.get_nodes()
    pods = k8s_service.get_pods()
    deployments = k8s_service.get_deployments()
    services = k8s_service.get_services()
    namespaces = k8s_service.get_namespaces()
    
    return {
        "nodes": {
            "total": len(nodes),
            "ready": sum(1 for n in nodes if n.get("status") == "Ready"),
            "not_ready": sum(1 for n in nodes if n.get("status") != "Ready")
        },
        "pods": {
            "total": len(pods),
            "running": sum(1 for p in pods if p.get("status") == "Running"),
            "pending": sum(1 for p in pods if p.get("status") == "Pending"),
            "failed": sum(1 for p in pods if p.get("status") in FAILED_STATES),
            "total_restarts": sum(p.get("restarts", 0) for p in pods)
        },
        "deployments": {
            "total": len(deployments),
            "healthy": sum(1 for d in deployments if d.get("ready_replicas", 0) == d.get("replicas", 0))
        },
        "services": {
            "total": len(services)
        },
        "namespaces": {
            "total": len(namespaces)
        }
    }
