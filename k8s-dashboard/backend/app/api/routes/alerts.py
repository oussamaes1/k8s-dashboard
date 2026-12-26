"""
Alerts API Routes
Endpoints for alert management and notifications
"""
from fastapi import APIRouter, HTTPException, Request, Depends
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field
from enum import Enum
import uuid
from app.api.routes.auth import get_current_user, verify_admin
from app.middleware import resolve_user_k8s_service
from app.services import monitor
from app.services.monitor import ALERT_METRICS, alert_rules
from app.utils.clock import now_iso

router = APIRouter()


class AlertSeverity(str, Enum):
    """Alert severity levels"""
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class AlertStatus(str, Enum):
    """Alert status"""
    ACTIVE = "active"
    ACKNOWLEDGED = "acknowledged"
    RESOLVED = "resolved"


class AlertRule(BaseModel):
    """Alert rule configuration"""
    name: str
    description: str = ""
    metric: Literal[ALERT_METRICS]
    operator: str = Field(..., pattern="^(gt|lt|eq|gte|lte)$")
    threshold: float
    severity: AlertSeverity = AlertSeverity.WARNING
    enabled: bool = True


class AlertAcknowledge(BaseModel):
    """Alert acknowledgement. Who acknowledged it comes from the login, not the request."""
    comment: Optional[str] = Field(None, max_length=500)


def _service(request: Request, current_user = Depends(get_current_user)):
    return resolve_user_k8s_service(request, current_user.id)


def _by_severity(alerts: List[Dict[str, Any]]) -> Dict[str, int]:
    return {s.value: sum(a["severity"] == s.value for a in alerts) for s in AlertSeverity}


def _update(service, alert_id: str, **changes) -> Dict[str, Any]:
    with service.state_lock:
        alert = service.alerts.get(alert_id)
        if alert is None:
            raise HTTPException(status_code=404, detail=f"Alert {alert_id} not found")
        alert.update(changes)
        return {k: v for k, v in alert.items() if k != "cleared"}


@router.get("/")
def get_alerts(
    status: Optional[AlertStatus] = None,
    severity: Optional[AlertSeverity] = None,
    service = Depends(_service),
) -> List[Dict[str, Any]]:
    """Alerts of the selected cluster, newest first"""
    return [
        a for a in monitor.evaluate_alerts(service)
        if (not status or a["status"] == status.value) and (not severity or a["severity"] == severity.value)
    ]


@router.get("/active")
def get_active_alerts(service = Depends(_service)) -> Dict[str, Any]:
    """Alerts that are not resolved, with a summary"""
    active = [a for a in monitor.evaluate_alerts(service) if a["status"] != "resolved"]
    return {"count": len(active), "by_severity": _by_severity(active), "alerts": active}


@router.get("/stats")
def get_alert_stats(service = Depends(_service)) -> Dict[str, Any]:
    """Alert statistics"""
    alerts = monitor.evaluate_alerts(service)
    count = {s.value: sum(a["status"] == s.value for a in alerts) for s in AlertStatus}
    return {
        "timestamp": now_iso(),
        "total_rules": len(alert_rules),
        "enabled_rules": sum(r["enabled"] for r in alert_rules.values()),
        "total_alerts": len(alerts),
        "active_alerts": count["active"],
        "acknowledged_alerts": count["acknowledged"],
        "resolved_alerts": count["resolved"],
        "alerts_last_24h": monitor.triggered_last_24h(alerts),
        "by_severity": _by_severity(alerts),
    }


@router.get("/{alert_id}")
def get_alert(alert_id: str, service = Depends(_service)) -> Dict[str, Any]:
    """One alert"""
    return _update(service, alert_id)


@router.post("/{alert_id}/acknowledge")
def acknowledge_alert(
    alert_id: str, ack: AlertAcknowledge, service = Depends(_service), user = Depends(get_current_user)
) -> Dict[str, Any]:
    """Mark an alert as seen"""
    return _update(service, alert_id, status="acknowledged", acknowledged_at=now_iso(),
                   acknowledged_by=user.username, acknowledgement_comment=ack.comment)


@router.post("/{alert_id}/resolve")
def resolve_alert(alert_id: str, service = Depends(_service)) -> Dict[str, Any]:
    """Close an alert. It only comes back if the problem goes away and then returns."""
    return _update(service, alert_id, status="resolved", resolved_at=now_iso())


# Alert Rules endpoints
@router.get("/rules/")
def get_alert_rules(_user: str = Depends(get_current_user)) -> List[Dict[str, Any]]:
    """Get all alert rules"""
    return list(alert_rules.values())


@router.post("/rules/")
def create_alert_rule(rule: AlertRule, _admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    """Create a new alert rule"""
    rule_id = f"rule-{uuid.uuid4().hex[:8]}"
    
    new_rule = {
        "id": rule_id,
        **rule.model_dump(mode="json"),
        "created": now_iso()
    }
    
    alert_rules[rule_id] = new_rule
    return new_rule


@router.get("/rules/{rule_id}")
def get_alert_rule(rule_id: str, _user: str = Depends(get_current_user)) -> Dict[str, Any]:
    """Get specific alert rule"""
    if rule_id not in alert_rules:
        raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found")
    return alert_rules[rule_id]


@router.put("/rules/{rule_id}")
def update_alert_rule(rule_id: str, rule: AlertRule, _admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    """Update an alert rule"""
    if rule_id not in alert_rules:
        raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found")
    
    existing = alert_rules[rule_id]
    updated_rule = {
        **existing,
        **rule.model_dump(mode="json"),
        "updated": now_iso()
    }
    
    alert_rules[rule_id] = updated_rule
    return updated_rule


@router.delete("/rules/{rule_id}")
def delete_alert_rule(rule_id: str, _admin: str = Depends(verify_admin)) -> Dict[str, str]:
    """Delete an alert rule"""
    if rule_id not in alert_rules:
        raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found")
    
    del alert_rules[rule_id]
    return {"message": f"Rule {rule_id} deleted successfully"}


@router.post("/rules/{rule_id}/toggle")
def toggle_alert_rule(rule_id: str, _admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    """Enable or disable an alert rule"""
    if rule_id not in alert_rules:
        raise HTTPException(status_code=404, detail=f"Rule {rule_id} not found")
    
    rule = alert_rules[rule_id]
    rule["enabled"] = not rule.get("enabled", True)
    
    return rule
