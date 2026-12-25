"""Collects and parses recent log lines from several pods."""
import re
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

from app.services.kubernetes_service import ClusterUnavailableError, KubernetesService

MAX_PODS = 20
_LEVEL = re.compile(r"\b(DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|CRITICAL)\b", re.IGNORECASE)
_KLOG = re.compile(r"^([IWEF])\d{4}\s")  # Kubernetes components: "E0415 12:00:00 ..."


def severity_of(line: str) -> str:
    klog = _KLOG.match(line)
    if klog:
        return {"I": "INFO", "W": "WARN", "E": "ERROR", "F": "ERROR"}[klog.group(1)]
    match = _LEVEL.search(line)
    level = match.group(1).upper() if match else "INFO"
    return {"WARNING": "WARN", "FATAL": "ERROR", "CRITICAL": "ERROR"}.get(level, level)


def collect(
    service: KubernetesService,
    namespace: Optional[str],
    since_minutes: int,
    tail_lines: int = 200,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Return (entries newest first, how many pods were read, skipped or left out)."""
    pods = service.get_pods(namespace)
    entries: List[Dict[str, Any]] = []
    skipped = 0
    for pod in pods[:MAX_PODS]:
        container = pod["containers"][0] if pod["containers"] else None
        try:
            text = service.get_pod_logs(pod["name"], pod["namespace"], container, tail_lines,
                                        since_seconds=since_minutes * 60, timestamps=True)
        except ClusterUnavailableError:  # e.g. the container has not started yet
            skipped += 1
            continue
        for number, line in enumerate(text.splitlines()):
            stamp, _, message = line.partition(" ")
            if message.strip():
                entries.append({"id": f"{pod['namespace']}/{pod['name']}/{number}", "timestamp": stamp,
                                "severity": severity_of(message), "pod": pod["name"], "namespace": pod["namespace"],
                                "container": container, "message": message})
    entries.sort(key=lambda e: e["timestamp"], reverse=True)
    read = min(len(pods), MAX_PODS)
    return entries, {"pods_read": read - skipped, "pods_skipped": skipped, "pods_not_read": len(pods) - read}


def matches(entry: Dict[str, Any], query: Optional[str], severity: Optional[str]) -> bool:
    if severity and entry["severity"] != severity_of(severity):
        return False
    return not query or query.lower() in entry["message"].lower() or query.lower() in entry["pod"].lower()


def stats(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    levels = Counter(e["severity"] for e in entries)
    return {
        "total_entries": len(entries),
        "by_severity": {level: levels.get(level, 0) for level in ("INFO", "WARN", "ERROR", "DEBUG")},
        "by_namespace": dict(Counter(e["namespace"] for e in entries)),
        "top_pods": [{"name": n, "count": c} for n, c in Counter(e["pod"] for e in entries).most_common(5)],
    }
