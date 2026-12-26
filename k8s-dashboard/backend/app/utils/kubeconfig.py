"""Validation of user-supplied cluster credentials."""
from typing import Any, Dict
from urllib.parse import urlparse

import yaml

MAX_KUBECONFIG_BYTES = 1024 * 1024

# These make the Kubernetes client run programs or read files on *our* server.
_FORBIDDEN_USER_KEYS = ("exec", "auth-provider", "tokenFile", "client-certificate", "client-key")
_FORBIDDEN_CLUSTER_KEYS = ("certificate-authority",)


def parse_kubeconfig(content: str) -> Dict[str, Any]:
    """Parse and validate a kubeconfig, raising ValueError if it is unsafe or malformed."""
    if len(content.encode()) > MAX_KUBECONFIG_BYTES:
        raise ValueError("Kubeconfig is too large")
    try:
        config = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise ValueError("Kubeconfig is not valid YAML") from exc
    if not isinstance(config, dict):
        raise ValueError("Kubeconfig must be a YAML mapping")
    for key in ("clusters", "contexts", "users"):
        if not isinstance(config.get(key), list) or not config[key]:
            raise ValueError(f"Kubeconfig has no '{key}'")
    if not config.get("current-context"):
        raise ValueError("Kubeconfig has no 'current-context'")

    _reject(config["users"], "user", _FORBIDDEN_USER_KEYS)
    _reject(config["clusters"], "cluster", _FORBIDDEN_CLUSTER_KEYS)
    return config


def _reject(entries, section: str, forbidden) -> None:
    for entry in entries:
        body = entry.get(section) if isinstance(entry, dict) else None
        if not isinstance(body, dict):
            raise ValueError(f"Kubeconfig has a malformed '{section}' entry")
        for key in forbidden:
            if key in body:
                raise ValueError(
                    f"Kubeconfig uses '{key}', which is not allowed here. "
                    "Use embedded credentials instead: kubectl config view --raw --flatten --minify"
                )


def validate_api_server(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("API server URL must start with https://")
    return url
