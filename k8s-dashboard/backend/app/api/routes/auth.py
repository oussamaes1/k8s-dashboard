"""
Authentication Routes with Role-Based Access Control
"""
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Optional, List
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
import jwt

from app.database import get_db, User
from app.config import settings
from app.utils.clock import now_iso, to_iso
from app.utils.security import hash_password, verify_password

router = APIRouter()
security = HTTPBearer(auto_error=False)

# Configuration – pulled from the centralised Settings object
SECRET_KEY = settings.SECRET_KEY
ALGORITHM = settings.ALGORITHM
ACCESS_TOKEN_EXPIRE_MINUTES = settings.ACCESS_TOKEN_EXPIRE_MINUTES


# Pydantic Models
class LoginRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    username: str
    email: str
    role: str


class UserResponse(BaseModel):
    username: str
    email: str
    role: str
    is_active: bool
    created_at: Optional[str] = None


class UserCreate(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=8, max_length=72)
    email: Optional[str] = None
    role: str = "user"


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=8, max_length=72)


class UserUpdate(BaseModel):
    email: Optional[str] = None
    role: Optional[str] = None
    is_active: Optional[bool] = None


class StatsResponse(BaseModel):
    total_users: int
    active_users: int
    admin_users: int
    regular_users: int


class UserStats(BaseModel):
    pods_viewed: int
    nodes_viewed: int
    alerts_count: int
    last_login: str


# Helper Functions
def get_password_hash(password: str) -> str:
    return hash_password(password)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: Session = Depends(get_db),
) -> User:
    """Return the signed-in user. Deleted and deactivated accounts lose access immediately."""
    def unauthorized(detail: str) -> HTTPException:
        return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)

    if credentials is None:
        raise unauthorized("Not authenticated")
    try:
        payload = jwt.decode(credentials.credentials, SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise unauthorized("Token has expired")
    except jwt.InvalidTokenError:
        raise unauthorized("Could not validate credentials")
    user = db.query(User).filter(User.username == payload.get("sub")).first()
    if user is None or not user.is_active:
        raise unauthorized("Account is not available")
    return user


def verify_token(user: User = Depends(get_current_user)) -> str:
    return user.username


def verify_admin(user: User = Depends(get_current_user)) -> str:
    if user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return user.username


def not_in_demo() -> None:
    """The demo account is shared by every visitor, so it must not change accounts or clusters."""
    if settings.DEMO_MODE:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not available in demo mode")


# Failed logins per (client, username), to slow down password guessing.
LOGIN_LIMIT, LOGIN_WINDOW = 10, 300
_failed_logins: dict = defaultdict(deque)


def _recent_failures(key) -> deque:
    if len(_failed_logins) > 10000:
        _failed_logins.clear()
    failures = _failed_logins[key]
    while failures and failures[0] < time.monotonic() - LOGIN_WINDOW:
        failures.popleft()
    return failures


# Authentication Endpoints
@router.get("/config")
def public_config():
    """What the login screen needs to know before anyone signs in."""
    return {
        "demo_mode": settings.DEMO_MODE,
        "allow_signup": settings.ALLOW_SIGNUP and not settings.DEMO_MODE,
        "write_actions": settings.ENABLE_WRITE_ACTIONS or settings.DEMO_MODE,
    }


@router.post("/login", response_model=TokenResponse)
def login(request: LoginRequest, http_request: Request, db: Session = Depends(get_db)):
    """Authenticate user and return JWT token with role"""
    client_host = http_request.client.host if http_request.client else ""
    failures = _recent_failures((client_host, request.username))
    if len(failures) >= LOGIN_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed logins. Try again in a few minutes.",
        )
    # Query user from database
    user = db.query(User).filter(User.username == request.username).first()
    
    if not user or not verify_password(request.password, user.hashed_password):
        failures.append(time.monotonic())
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password"
        )
    
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is inactive"
        )
    
    # Auto-upgrade legacy SHA-256 hashes to bcrypt on successful login
    if not user.hashed_password.startswith("$2b$"):
        user.hashed_password = hash_password(request.password)
        db.commit()
    
    # Create access token
    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={"sub": user.username, "role": user.role},
        expires_delta=access_token_expires
    )
    
    return TokenResponse(
        access_token=access_token,
        username=user.username,
        email=user.email,
        role=user.role
    )


@router.get("/verify")
def verify(username: str = Depends(verify_token), db: Session = Depends(get_db)):
    """Verify token validity"""
    user = db.query(User).filter(User.username == username).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return {
        "username": username,
        "role": user.role,
        "valid": True
    }


@router.post("/logout")
def logout(username: str = Depends(verify_token)):
    """Logout user (client-side token removal)"""
    return {"message": "Successfully logged out"}


@router.post("/change-password", dependencies=[Depends(not_in_demo)])
def change_password(
    request: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Change password for the currently authenticated user"""
    if not verify_password(request.current_password, current_user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect",
        )
    current_user.hashed_password = hash_password(request.new_password)
    db.commit()
    return {"message": "Password changed successfully"}


# User Management Endpoints (Admin Only)
@router.get("/users", response_model=List[UserResponse])
def get_users(username: str = Depends(verify_admin), db: Session = Depends(get_db)):
    """Get all users (Admin only)"""
    users = db.query(User).all()
    return [
        UserResponse(
            username=user.username,
            email=user.email,
            role=user.role,
            is_active=user.is_active,
            created_at=to_iso(user.created_at)
        )
        for user in users
    ]


@router.post("/signup", response_model=UserResponse)
def signup(user: UserCreate, db: Session = Depends(get_db)):
    """Public user registration - creates regular users. Off unless ALLOW_SIGNUP=true."""
    if not settings.ALLOW_SIGNUP or settings.DEMO_MODE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sign-up is disabled. Ask an administrator to create your account.",
        )
    # Check if username exists
    existing_user = db.query(User).filter(User.username == user.username).first()
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username already exists"
        )
    
    # Check if email already exists
    if user.email:
        existing_email = db.query(User).filter(User.email == user.email).first()
        if existing_email:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email already registered"
            )
    
    # Create new user (always regular user for public signup)
    new_user = User(
        username=user.username,
        email=user.email or f"{user.username}@k8s-dashboard.com",
        hashed_password=get_password_hash(user.password),
        role="user",  # Always user role for public signup
        is_active=True
    )
    
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    
    return UserResponse(
        username=new_user.username,
        email=new_user.email,
        role=new_user.role,
        is_active=new_user.is_active,
        created_at=to_iso(new_user.created_at)
    )


@router.post("/register", response_model=UserResponse, dependencies=[Depends(not_in_demo)])
def create_user(user: UserCreate, admin_username: str = Depends(verify_admin), db: Session = Depends(get_db)):
    """Create new user (Admin only) - can create admin or regular users"""
    # Check if username exists
    existing_user = db.query(User).filter(User.username == user.username).first()
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username already exists"
        )
    
    if user.email and db.query(User).filter(User.email == user.email).first():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Email already registered")

    if user.role not in ["admin", "user"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid role. Must be 'admin' or 'user'"
        )
    
    # Create new user
    new_user = User(
        username=user.username,
        email=user.email or f"{user.username}@k8s-dashboard.com",
        hashed_password=get_password_hash(user.password),
        role=user.role,
        is_active=True
    )
    
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    
    return UserResponse(
        username=new_user.username,
        email=new_user.email,
        role=new_user.role,
        is_active=new_user.is_active,
        created_at=to_iso(new_user.created_at)
    )


@router.put("/users/{target_username}", response_model=UserResponse, dependencies=[Depends(not_in_demo)])
def update_user(
    target_username: str,
    user_update: UserUpdate,
    admin_username: str = Depends(verify_admin),
    db: Session = Depends(get_db)
):
    """Update user (Admin only)"""
    user = db.query(User).filter(User.username == target_username).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    if target_username == admin_username and (user_update.role == "user" or user_update.is_active is False):
        raise HTTPException(status_code=400, detail="You cannot remove your own admin access")
    if user_update.email:
        taken = db.query(User).filter(User.email == user_update.email, User.id != user.id).first()
        if taken:
            raise HTTPException(status_code=400, detail="Email already registered")
        user.email = user_update.email
    if user_update.role and user_update.role in ["admin", "user"]:
        user.role = user_update.role
    if user_update.is_active is not None:
        user.is_active = user_update.is_active
    
    db.commit()
    db.refresh(user)
    
    return UserResponse(
        username=user.username,
        email=user.email,
        role=user.role,
        is_active=user.is_active,
        created_at=to_iso(user.created_at)
    )


@router.delete("/users/{target_username}", dependencies=[Depends(not_in_demo)])
def delete_user(target_username: str, admin_username: str = Depends(verify_admin), db: Session = Depends(get_db)):
    """Delete user (Admin only)"""
    user = db.query(User).filter(User.username == target_username).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    if target_username == admin_username:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete your own account"
        )
    
    db.delete(user)
    db.commit()
    return {"message": f"User {target_username} deleted successfully"}


@router.get("/stats", response_model=StatsResponse)
def get_stats(username: str = Depends(verify_admin), db: Session = Depends(get_db)):
    """Get user statistics (Admin only)"""
    total = db.query(User).count()
    active = db.query(User).filter(User.is_active == True).count()
    admins = db.query(User).filter(User.role == "admin").count()
    regular = db.query(User).filter(User.role == "user").count()
    
    return StatsResponse(
        total_users=total,
        active_users=active,
        admin_users=admins,
        regular_users=regular
    )


# User-specific Endpoints
@router.get("/user-stats", response_model=UserStats)
def get_user_stats(username: str = Depends(verify_token), db: Session = Depends(get_db)):
    """Get current user's statistics from real database"""
    from app.database import AuditLog, Cluster

    user = db.query(User).filter(User.username == username).first()
    cluster_count = db.query(Cluster).filter(Cluster.user_id == user.id).count() if user else 0
    audit_count = db.query(AuditLog).filter(AuditLog.user_id == user.id).count() if user else 0

    return UserStats(
        pods_viewed=audit_count,
        nodes_viewed=cluster_count,
        alerts_count=0,
        last_login=to_iso(user.updated_at) if user and user.updated_at else now_iso()
    )


@router.get("/recent-activity")
def get_recent_activity(username: str = Depends(verify_token), db: Session = Depends(get_db)):
    """Get user's recent activity from audit logs"""
    from app.database import AuditLog

    user = db.query(User).filter(User.username == username).first()
    if not user:
        return []

    logs = (
        db.query(AuditLog)
        .filter(AuditLog.user_id == user.id)
        .order_by(AuditLog.timestamp.desc())
        .limit(10)
        .all()
    )

    return [
        {
            "action": f"{log.action} {log.resource_type or ''} {log.resource_name or ''}".strip(),
            "timestamp": to_iso(log.timestamp) or "",
        }
        for log in logs
    ]
