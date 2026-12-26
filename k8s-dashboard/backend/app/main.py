"""
FastAPI Main Application
Kubernetes Cluster Monitoring and Management Dashboard
Multi-User, Multi-Cluster Support
"""
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import settings
from app.api.routes import alerts, auth, cluster, clusters, logs, metrics, namespaces
from app.services.demo_service import DemoKubernetesService
from app.services.kubernetes_service import (
    ClusterUnavailableError,
    KubernetesService,
    NamespaceForbiddenError,
    WriteActionsDisabledError,
)
from app.middleware import UserContextMiddleware, ClusterIsolationMiddleware
from app.database import init_db, SessionLocal, create_default_admin

# Configure logging
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL),
    format=settings.LOG_FORMAT
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan events"""
    logger.info("Starting K8s Dashboard API...")
    init_db()
    db = SessionLocal()
    try:
        create_default_admin(db)
    finally:
        db.close()

    if settings.DEMO_MODE:
        logger.warning("DEMO MODE: showing sample data. Sign in with demo / demo.")
        app.state.k8s_service = DemoKubernetesService()
    else:
        app.state.k8s_service = KubernetesService(
            in_cluster=settings.K8S_IN_CLUSTER, config_path=settings.K8S_CONFIG_PATH
        )
    yield


# Create FastAPI application with redirect_slashes=False to prevent Authorization header loss
app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="A small Kubernetes dashboard with anomaly detection",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
    redirect_slashes=False
)


@app.exception_handler(ClusterUnavailableError)
async def cluster_unavailable(_: Request, exc: ClusterUnavailableError):
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.exception_handler(NamespaceForbiddenError)
@app.exception_handler(WriteActionsDisabledError)
async def action_forbidden(_: Request, exc: Exception):
    return JSONResponse(status_code=403, content={"detail": str(exc)})


# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Add custom middleware for user context and cluster isolation
app.add_middleware(UserContextMiddleware)
app.add_middleware(ClusterIsolationMiddleware)

# Include API routes
app.include_router(
    auth.router,
    prefix=f"{settings.API_V1_PREFIX}/auth",
    tags=["Authentication"]
)

app.include_router(
    clusters.router,
    prefix=f"{settings.API_V1_PREFIX}/clusters",
    tags=["Cluster Management"]
)
app.include_router(
    cluster.router,
    prefix=f"{settings.API_V1_PREFIX}/cluster",
    tags=["Cluster"]
)
app.include_router(
    metrics.router,
    prefix=f"{settings.API_V1_PREFIX}/metrics",
    tags=["Metrics"]
)
app.include_router(
    logs.router,
    prefix=f"{settings.API_V1_PREFIX}/logs",
    tags=["Logs"]
)
app.include_router(
    alerts.router,
    prefix=f"{settings.API_V1_PREFIX}/alerts",
    tags=["Alerts"]
)

app.include_router(
    namespaces.router,
    prefix=f"{settings.API_V1_PREFIX}/namespaces",
    tags=["Namespaces"]
)


@app.get("/", tags=["Health"])
async def root():
    """Root endpoint - API health check"""
    return {
        "status": "healthy",
        "app": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "message": "K8s Dashboard API is running"
    }


@app.get("/health", tags=["Health"])
async def health_check(request: Request):
    """Health check endpoint"""
    return {
        "status": "healthy",
        "demo_mode": settings.DEMO_MODE,
        "kubernetes_connected": request.app.state.k8s_service.is_connected(),
    }
