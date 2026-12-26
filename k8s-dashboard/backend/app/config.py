"""
Application configuration.

Values come from environment variables or a `.env` file. Secrets that are not
set are generated once and stored in DATA_DIR, so no install ever runs with a
key that is published in this repository.
"""
import os
import secrets
from pathlib import Path
from typing import List

from cryptography.fernet import Fernet
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _is_placeholder(value: str) -> bool:
    return not value or value.lower().startswith("change-me")


def _load_or_create_secret(path: Path, generate) -> str:
    """Return the secret stored at `path`, creating it (owner-only) if missing."""
    if path.exists():
        return path.read_text().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    value = generate()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(value)
    return value


class Settings(BaseSettings):
    # App
    APP_NAME: str = "K8s Dashboard API"
    APP_VERSION: str = "1.1.0"
    DEBUG: bool = False
    DATA_DIR: str = "./data"
    DATABASE_URL: str = ""

    # Demo mode serves sample data only and never contacts a cluster.
    DEMO_MODE: bool = False

    # Security
    SECRET_KEY: str = ""
    ENCRYPTION_KEY: str = ""
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 480
    ADMIN_PASSWORD: str = ""
    ALLOW_SIGNUP: bool = False

    # Restarting pods and scaling deployments are off unless enabled.
    ENABLE_WRITE_ACTIONS: bool = False
    # Let non-admin users without their own cluster see the server's cluster.
    SHARE_DEFAULT_CLUSTER: bool = False

    # API
    API_V1_PREFIX: str = "/api/v1"

    # Kubernetes
    K8S_IN_CLUSTER: bool = False
    K8S_CONFIG_PATH: str = "~/.kube/config"
    K8S_NAMESPACE: str = "default"

    # Anomaly detection
    ANOMALY_CONTAMINATION: float = 0.1
    ANOMALY_N_ESTIMATORS: int = 100
    SAMPLE_INTERVAL_SECONDS: float = 10

    # Logging
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

    # CORS
    CORS_ORIGINS: str = Field(
        default="http://localhost:3000,http://localhost:5173,http://127.0.0.1:3000,http://127.0.0.1:5173"
    )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    @model_validator(mode="after")
    def _fill_defaults(self):
        data_dir = Path(self.DATA_DIR)
        data_dir.mkdir(parents=True, exist_ok=True)
        if _is_placeholder(self.SECRET_KEY):
            self.SECRET_KEY = _load_or_create_secret(
                data_dir / "secret_key", lambda: secrets.token_urlsafe(48)
            )
        if _is_placeholder(self.ENCRYPTION_KEY):
            self.ENCRYPTION_KEY = _load_or_create_secret(
                data_dir / "encryption_key", lambda: Fernet.generate_key().decode()
            )
        if self.DEMO_MODE:
            # Separate database: the public demo login must never exist in a real one.
            self.DATABASE_URL = f"sqlite:///{data_dir / 'demo.db'}"
        elif not self.DATABASE_URL:
            self.DATABASE_URL = "sqlite:///./k8s_dashboard.db"
        return self

    @property
    def cors_origins_list(self) -> List[str]:
        return [item.strip() for item in self.CORS_ORIGINS.split(",") if item.strip()]


settings = Settings()
