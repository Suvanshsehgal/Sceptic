import os
import re
import sys
import json
import asyncio
import hmac
import hashlib
import logging
import secrets
import uuid
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from typing import List, Optional
from uuid import UUID

from fastapi import FastAPI, Depends, HTTPException, status, Request, Query
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
import httpx
from sqlalchemy import select, text
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

# Ensure backend and worker directories are on sys.path
backend_dir = os.path.abspath(os.path.dirname(__file__))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

worker_dir = os.path.abspath(os.path.join(backend_dir, "..", "worker"))
if worker_dir not in sys.path:
    sys.path.insert(0, worker_dir)

from database import async_engine, get_db
import models
import schemas
from auth import (
    create_access_token,
    verify_access_token,
    get_current_user,
    get_optional_current_user,
    get_google_auth_url,
    exchange_google_code_for_user_info,
    hash_password,
    verify_password,
    GOOGLE_CLIENT_ID
)
from feature_scoper import evaluate_feature_proposal
from watchdog import PipelineWatchdog
from gatekeeper import DeploymentGatekeeper
from rollback_agent import RollbackAgent
import a2a_subset as a2a  # in-house A2A subset (the official SDK is used by a2a_interop)
import a2a_interop
import adk_agents
import reports
import live_demo
from pydantic import BaseModel, Field

try:
    from celery_app import execute_audit_pipeline
except ImportError:
    execute_audit_pipeline = None

logger = logging.getLogger("sceptic.api")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")


def _guard_text(text, kind, source):
    """Input guardrail for user text that reaches an LLM. Imported lazily so the API starts without the worker path."""
    import guardrails  # worker_dir is already on sys.path (see the imports at the top of this module)
    return guardrails.check_and_log(text, kind, source)


def is_production() -> bool:
    return os.getenv("ENVIRONMENT", "development").strip().lower() == "production"


def mock_login_allowed() -> bool:
    """Mock login impersonates any email, so it is disabled in production and can be turned off explicitly."""
    if is_production():
        return False
    return os.getenv("ALLOW_MOCK_LOGIN", "true").strip().lower() != "false"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Ensure database schema has hashed_password column
    try:
        async with async_engine.begin() as conn:
            await conn.execute(text("ALTER TABLE users ADD COLUMN IF NOT EXISTS hashed_password VARCHAR(255);"))
        logger.info("Database schema verified: users.hashed_password column is present.")
    except Exception as e:
        logger.warning(f"Could not verify users.hashed_password column: {e}")
    yield


app = FastAPI(
    title="Sceptic Backend",
    description="Independent AI-Generated Code Verification System",
    version="0.2.0",
    lifespan=lifespan
)

# Enable CORS for web frontend
_cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Phase D: the CrewAI Rollback Advisor, served over the official A2A protocol (a2a-sdk) at /a2a-interop/advisor.
app.mount(a2a_interop.ADVISOR_PATH, a2a_interop.build_advisor_app())

# Live demo of the post-deployment agents. Every route answers 404 unless DEMO_MODE=true.
app.include_router(live_demo.router)

# Temporary in-memory state store for CSRF validation during OAuth flow
oauth_states = {}


# ========================================================
# 1. HEALTH CHECKS
# ========================================================

@app.get("/health")
async def health_check():
    """General health check endpoint."""
    return {
        "status": "ok",
        "message": "Backend is reachable",
        "database_status": "Connected (PostgreSQL)",
        "redis_configured": bool(os.getenv("REDIS_URL") or os.getenv("CELERY_BROKER_URL"))
    }


@app.get("/health/db")
async def health_db_check(db: AsyncSession = Depends(get_db)):
    """
    Dedicated database health check endpoint executing a lightweight query (SELECT 1).
    """
    try:
        result = await db.execute(text("SELECT 1"))
        scalar_val = result.scalar()
        return {
            "status": "healthy",
            "database": scalar_val
        }
    except Exception as e:
        logger.error(f"Database health check failed: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database is unreachable"
        )


# ========================================================
# 2. AUTHENTICATION & GOOGLE OAUTH ROUTES
# ========================================================

@app.get("/auth/google/login")
async def google_login(redirect_uri: Optional[str] = None):
    """
    Generates the Google OAuth authorization URL.
    Returns JSON with the URL, or can redirect directly.
    """
    state = secrets.token_urlsafe(32)
    oauth_states[state] = {"created_at": secrets.token_hex(8), "redirect_uri": redirect_uri}
    auth_url = get_google_auth_url(state=state, redirect_uri=redirect_uri)
    return {
        "auth_url": auth_url,
        "state": state
    }


@app.get("/auth/google/callback")
async def google_callback(
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    mock_email: Optional[str] = None,
    mock_name: Optional[str] = None,
    db: AsyncSession = Depends(get_db)
):
    """
    Handles the Google OAuth redirect callback.
    Exchange code for user profile, links/creates User and AuthAccount, and issues JWT.
    Supports a mock parameter for hermetic test execution without external networks.
    """
    if error:
        raise HTTPException(status_code=400, detail=f"Google OAuth error: {error}")

    user_info = None
    if mock_email:
        if not mock_login_allowed():
            raise HTTPException(status_code=403, detail="Mock login is disabled in this environment.")
        # Hermetic testing bypass
        user_info = {
            "sub": f"mock-sub-{mock_email}",
            "email": mock_email,
            "name": mock_name or mock_email.split("@")[0],
            "picture": "https://lh3.googleusercontent.com/mock-avatar.png"
        }
    else:
        if not code or not state:
            raise HTTPException(status_code=400, detail="Missing authorization code or state")

        if state not in oauth_states:
            raise HTTPException(status_code=400, detail="Invalid or expired OAuth state")

        saved_state = oauth_states.pop(state)
        redirect_uri = saved_state.get("redirect_uri")

        try:
            user_info = await exchange_google_code_for_user_info(code, redirect_uri=redirect_uri)
        except Exception as e:
            logger.error(f"Failed to exchange Google OAuth code: {str(e)}")
            raise HTTPException(status_code=400, detail=f"Google authentication failed: {str(e)}")

    email = user_info.get("email")
    name = user_info.get("name") or email.split("@")[0]
    avatar_url = user_info.get("picture")
    google_sub = user_info.get("sub")

    if not email or not google_sub:
        raise HTTPException(status_code=400, detail="Incomplete profile returned from Google")

    # Find or create User
    stmt_user = select(models.User).filter(models.User.email == email)
    res_user = await db.execute(stmt_user)
    user = res_user.scalars().first()

    if not user:
        user = models.User(
            name=name,
            email=email,
            avatar_url=avatar_url
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)

    # Find or create AuthAccount
    stmt_account = select(models.AuthAccount).filter(
        models.AuthAccount.provider == "google",
        models.AuthAccount.provider_account_id == google_sub
    )
    res_account = await db.execute(stmt_account)
    auth_account = res_account.scalars().first()

    if not auth_account:
        auth_account = models.AuthAccount(
            user_id=user.id,
            provider="google",
            provider_account_id=google_sub
        )
        db.add(auth_account)
        await db.commit()

    # Issue access token
    access_token = create_access_token(data={"sub": str(user.id), "email": user.email, "name": user.name})

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": {
            "id": str(user.id),
            "name": user.name,
            "email": user.email,
            "avatar_url": user.avatar_url,
            "created_at": user.created_at.isoformat(),
            "updated_at": user.updated_at.isoformat()
        }
    }


@app.post("/auth/register", response_model=schemas.TokenResponse, status_code=status.HTTP_201_CREATED)
async def register(
    payload: schemas.UserRegister,
    db: AsyncSession = Depends(get_db)
):
    """
    Register a new user account with email and password.
    Shares the same profile with Google OAuth users.
    """
    clean_email = payload.email.strip().lower()
    clean_name = payload.name.strip()

    if not clean_email or "@" not in clean_email:
        raise HTTPException(status_code=400, detail="Invalid email address.")
    if len(payload.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters long.")

    stmt = select(models.User).filter(models.User.email == clean_email)
    res = await db.execute(stmt)
    existing_user = res.scalars().first()

    if existing_user:
        if existing_user.hashed_password:
            raise HTTPException(status_code=400, detail="An account with this email already exists. Please log in.")
        # The account was created through Google OAuth. Attaching a password here would let anyone who
        # knows the email take over the account, so the owner must sign in with Google instead.
        raise HTTPException(
            status_code=400,
            detail="This email belongs to a Google account. Sign in with Google instead."
        )

    # Create new User
    user = models.User(
        name=clean_name or clean_email.split("@")[0],
        email=clean_email,
        hashed_password=hash_password(payload.password)
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    # Automatically create default project for this user
    default_proj = models.Project(
        user_id=user.id,
        name=f"{user.name}'s Project",
        description="Default project created on registration"
    )
    db.add(default_proj)
    await db.commit()

    access_token = create_access_token(
        data={"sub": str(user.id), "email": user.email, "name": user.name}
    )

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": user
    }


@app.post("/auth/login", response_model=schemas.TokenResponse)
async def login(
    payload: schemas.UserLogin,
    db: AsyncSession = Depends(get_db)
):
    """
    Authenticate an existing user with email and password.
    Returns JWT access token and user profile.
    """
    clean_email = payload.email.strip().lower()

    stmt = select(models.User).filter(models.User.email == clean_email)
    res = await db.execute(stmt)
    user = res.scalars().first()

    if not user:
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    if not user.hashed_password:
        raise HTTPException(
            status_code=400,
            detail="This account was registered using Google. Please log in with Google, or register a password."
        )

    if not verify_password(payload.password, user.hashed_password):
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    access_token = create_access_token(
        data={"sub": str(user.id), "email": user.email, "name": user.name}
    )

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": user
    }


@app.get("/auth/me", response_model=schemas.UserResponse)
async def get_me(current_user: models.User = Depends(get_current_user)):
    """Retrieve profile of currently authenticated user."""
    return current_user


# ========================================================
# 3. PROJECT ROUTES (USER-OWNED)
# ========================================================

@app.get("/projects", response_model=List[schemas.ProjectResponse])
async def list_projects(
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """List all projects owned by the authenticated user."""
    stmt = (
        select(models.Project)
        .filter(models.Project.user_id == current_user.id)
        .order_by(models.Project.created_at.desc())
    )
    result = await db.execute(stmt)
    return result.scalars().all()


@app.post("/projects", response_model=schemas.ProjectResponse, status_code=status.HTTP_201_CREATED)
async def create_project(
    project_in: schemas.ProjectCreate,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Create a new project owned by the authenticated user."""
    # Check if a project with this name or repo URL already exists for the user
    stmt = select(models.Project).filter(
        models.Project.user_id == current_user.id,
        models.Project.name == project_in.name
    )
    result = await db.execute(stmt)
    existing = result.scalars().first()
    if existing:
        return existing

    new_project = models.Project(
        user_id=current_user.id,
        name=project_in.name,
        repository_url=project_in.repository_url,
        default_branch=project_in.default_branch or "main",
        description=project_in.description
    )
    db.add(new_project)
    await db.commit()
    await db.refresh(new_project)
    return new_project


@app.get("/projects/{project_id}", response_model=schemas.ProjectResponse)
async def get_project(
    project_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Retrieve a project by ID, strictly enforcing user ownership."""
    stmt = select(models.Project).filter(
        models.Project.id == project_id,
        models.Project.user_id == current_user.id
    )
    result = await db.execute(stmt)
    project = result.scalars().first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


@app.get("/projects/{project_id}/audits", response_model=List[schemas.AuditRunResponse])
async def list_project_audits(
    project_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Retrieve all audit runs belonging to a user's project."""
    # Verify project ownership
    stmt_p = select(models.Project).filter(
        models.Project.id == project_id,
        models.Project.user_id == current_user.id
    )
    res_p = await db.execute(stmt_p)
    if not res_p.scalars().first():
        raise HTTPException(status_code=404, detail="Project not found")

    stmt = (
        select(models.AuditRun)
        .join(models.PullRequest, models.AuditRun.pull_request_id == models.PullRequest.id)
        .filter(models.PullRequest.project_id == project_id)
        .options(
            selectinload(models.AuditRun.pull_request),
            selectinload(models.AuditRun.findings)
        )
        .order_by(models.AuditRun.created_at.desc())
    )
    result = await db.execute(stmt)
    return result.scalars().all()


@app.post("/projects/{project_id}/audits", response_model=schemas.AuditRunResponse, status_code=status.HTTP_201_CREATED)
async def create_cli_audit(
    project_id: UUID,
    payload: schemas.CLIAuditSubmission,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Save an in-process CLI verification audit run and findings to PostgreSQL."""
    # 1. Verify project ownership
    stmt_p = select(models.Project).filter(
        models.Project.id == project_id,
        models.Project.user_id == current_user.id
    )
    res_p = await db.execute(stmt_p)
    project = res_p.scalars().first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    # 2. Get or create a PullRequest record for CLI audits in this project
    repo_name = project.name.replace(" ", "-").lower()
    stmt_pr = select(models.PullRequest).filter(
        models.PullRequest.project_id == project_id,
        models.PullRequest.repository == repo_name
    ).order_by(models.PullRequest.created_at.desc())
    res_pr = await db.execute(stmt_pr)
    pr = res_pr.scalars().first()

    if not pr:
        pr = models.PullRequest(
            project_id=project_id,
            repository=repo_name,
            pr_number=1,
            title=f"CLI Audit: {project.name}",
            description=f"Automated CLI audits for {project.name}",
            latest_commit_sha=payload.commit_sha or "cli-head",
            author=current_user.name
        )
        db.add(pr)
        await db.commit()
        await db.refresh(pr)

    # 3. Create completed AuditRun
    now = datetime.now(timezone.utc)
    idempotency_key = f"cli_{uuid.uuid4().hex[:12]}"
    audit_run = models.AuditRun(
        pull_request_id=pr.id,
        commit_sha=payload.commit_sha or "cli-head",
        status="COMPLETED",
        trace_id=payload.trace_id,
        trust_score=payload.trust_score,
        summary=payload.summary or f"CLI verification completed with trust score {payload.trust_score:.1f}%",
        recommendation=payload.recommendation or "APPROVE",
        idempotency_key=idempotency_key,
        created_at=now,
        started_at=now,
        completed_at=now
    )
    db.add(audit_run)
    await db.commit()
    await db.refresh(audit_run)

    # 4. Add findings
    for f in payload.findings:
        agent_name = f.get("agent_name") or f.get("agent") or "verifier"
        sev = (f.get("severity") or "INFO").upper()
        title = f.get("title") or f.get("message") or f.get("called_api") or "Verification finding"
        desc = f.get("description") or str(f.get("evidence", ""))
        fp = f.get("file_path") or payload.target_path
        ln = f.get("line_number")
        ev = f.get("evidence")
        if isinstance(ev, (dict, list)):
            ev_data = ev
        elif ev is not None:
            ev_data = {"raw": str(ev)}
        else:
            ev_data = None

        finding_rec = models.AgentFinding(
            audit_run_id=audit_run.id,
            agent_name=agent_name,
            severity=sev,
            status=str(f.get("status") or "OPEN")[:50],
            title=str(title)[:500],
            description=desc,
            file_path=str(fp)[:1000] if fp else None,
            line_number=ln if isinstance(ln, int) else None,
            evidence=ev_data,
            recommendation=f.get("recommendation")
        )
        db.add(finding_rec)

    await db.commit()

    # Re-fetch with relationships loaded
    stmt_full = (
        select(models.AuditRun)
        .options(
            selectinload(models.AuditRun.pull_request),
            selectinload(models.AuditRun.findings)
        )
        .filter(models.AuditRun.id == audit_run.id)
    )
    res_full = await db.execute(stmt_full)
    return res_full.scalars().first()


# ========================================================
# 4. FEATURE ANALYSIS ROUTES
# ========================================================

@app.post("/projects/{project_id}/feature-analyses", response_model=schemas.FeatureAnalysisResponse, status_code=status.HTTP_201_CREATED)
async def create_feature_analysis(
    project_id: UUID,
    analysis_in: schemas.FeatureAnalysisCreate,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Generates and stores a feature analysis for a project.
    Used by `sceptic newfeature` and Web UI.
    """
    # Verify ownership
    stmt_p = select(models.Project).filter(
        models.Project.id == project_id,
        models.Project.user_id == current_user.id
    )
    res_p = await db.execute(stmt_p)
    project = res_p.scalars().first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    desc = analysis_in.feature_description
    verdict = _guard_text(desc, "feature", "feature.analysis")
    if not verdict.allowed:
        raise HTTPException(status_code=400, detail="Feature description rejected by input guardrail: " + "; ".join(verdict.reasons))

    # Dynamic evaluation using Groq LLM (openai/gpt-oss-120b) or semantic fallback
    eval_result = await evaluate_feature_proposal(
        feature_description=desc,
        project_name=project.name,
        project_description=project.description,
        repository_url=project.repository_url
    )

    analysis_record = models.FeatureAnalysis(
        project_id=project.id,
        user_id=current_user.id,
        feature_description=desc,
        feasibility_score=eval_result["feasibility_score"],
        complexity_score=eval_result["complexity_score"],
        risk_score=eval_result["risk_score"],
        confidence_score=eval_result["confidence_score"],
        analysis=eval_result["analysis"],
        implementation_plan=eval_result["implementation_plan"]
    )

    db.add(analysis_record)
    await db.commit()
    await db.refresh(analysis_record)
    return analysis_record


@app.get("/projects/{project_id}/feature-analyses", response_model=List[schemas.FeatureAnalysisResponse])
async def list_project_feature_analyses(
    project_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """List all feature analyses for a project."""
    stmt_p = select(models.Project).filter(
        models.Project.id == project_id,
        models.Project.user_id == current_user.id
    )
    res_p = await db.execute(stmt_p)
    if not res_p.scalars().first():
        raise HTTPException(status_code=404, detail="Project not found")

    stmt = (
        select(models.FeatureAnalysis)
        .filter(models.FeatureAnalysis.project_id == project_id)
        .order_by(models.FeatureAnalysis.created_at.desc())
    )
    result = await db.execute(stmt)
    return result.scalars().all()


@app.get("/feature-analyses/{analysis_id}", response_model=schemas.FeatureAnalysisResponse)
async def get_feature_analysis(
    analysis_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """Get single feature analysis detail with ownership check."""
    stmt = select(models.FeatureAnalysis).filter(
        models.FeatureAnalysis.id == analysis_id,
        models.FeatureAnalysis.user_id == current_user.id
    )
    result = await db.execute(stmt)
    record = result.scalars().first()
    if not record:
        raise HTTPException(status_code=404, detail="Feature analysis not found")
    return record


# ========================================================
# 5. AUDIT RUN ROUTES
# ========================================================

@app.get("/audits", response_model=List[schemas.AuditRunResponse])
async def get_audits(
    skip: int = 0,
    limit: int = 100,
    project_id: Optional[UUID] = None,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Retrieve paginated audit runs owned by the authenticated user.
    Optionally filters by project_id. Audits from other users' projects are never returned.
    """
    stmt = (
        select(models.AuditRun)
        .join(models.PullRequest, models.AuditRun.pull_request_id == models.PullRequest.id)
        .join(models.Project, models.PullRequest.project_id == models.Project.id)
        .filter(models.Project.user_id == current_user.id)
        .options(
            selectinload(models.AuditRun.pull_request),
            selectinload(models.AuditRun.findings)
        )
    )

    if project_id:
        stmt = stmt.filter(models.PullRequest.project_id == project_id)

    stmt = stmt.order_by(models.AuditRun.created_at.desc()).offset(skip).limit(limit)
    result = await db.execute(stmt)
    audits = result.scalars().all()
    return audits


@app.get("/audits/{audit_id}", response_model=schemas.AuditRunResponse)
async def get_audit(
    audit_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Retrieve a single audit run by UUID with all its findings and PR metadata.
    Returns 404 for audits that belong to another user's project.
    """
    stmt = (
        select(models.AuditRun)
        .join(models.PullRequest, models.AuditRun.pull_request_id == models.PullRequest.id)
        .join(models.Project, models.PullRequest.project_id == models.Project.id)
        .options(
            selectinload(models.AuditRun.pull_request),
            selectinload(models.AuditRun.findings)
        )
        .filter(models.AuditRun.id == audit_id, models.Project.user_id == current_user.id)
    )
    result = await db.execute(stmt)
    audit = result.scalars().first()
    if not audit:
        raise HTTPException(status_code=404, detail="Audit not found")
    return audit


STREAM_POLL_SECONDS = 1.0
STREAM_MAX_SECONDS = 900


async def _stream_user(
    request: Request,
    token: Optional[str],
    db: AsyncSession
) -> Optional[models.User]:
    """Resolves the user from a Bearer header or, for EventSource clients, a ?token= query parameter."""
    raw = token
    if not raw:
        header = request.headers.get("Authorization", "")
        if header.lower().startswith("bearer "):
            raw = header[7:]
    if not raw:
        return None
    payload = verify_access_token(raw)
    if not payload:
        return None
    try:
        user_id = UUID(str(payload.get("sub")))
    except (ValueError, TypeError):
        return None
    res = await db.execute(select(models.User).filter(models.User.id == user_id))
    return res.scalars().first()


@app.get("/audits/{audit_id}/stream")
async def stream_audit_progress(
    audit_id: UUID,
    request: Request,
    token: Optional[str] = Query(None, description="JWT for EventSource clients that cannot send headers"),
    db: AsyncSession = Depends(get_db)
):
    """
    Server-Sent Events stream of an audit's progress. Emits an 'progress' event whenever the state changes
    (per-agent completion, status, trust score) and a final 'done' event when the audit completes or fails.
    """
    user = await _stream_user(request, token, db)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication token is required")

    stmt = (
        select(models.AuditRun)
        .join(models.PullRequest, models.AuditRun.pull_request_id == models.PullRequest.id)
        .join(models.Project, models.PullRequest.project_id == models.Project.id)
        .filter(models.AuditRun.id == audit_id, models.Project.user_id == user.id)
        .execution_options(populate_existing=True)
    )
    first = (await db.execute(stmt)).scalars().first()
    if not first:
        raise HTTPException(status_code=404, detail="Audit not found")

    async def event_stream():
        loop = asyncio.get_running_loop()
        deadline = loop.time() + STREAM_MAX_SECONDS
        last_payload = None
        while True:
            audit = (await db.execute(stmt)).scalars().first()
            if audit is None:
                yield "event: error\ndata: {\"detail\": \"Audit not found\"}\n\n"
                return
            snapshot = {
                "status": audit.status,
                "trust_score": audit.trust_score,
                "recommendation": audit.recommendation,
                "progress": audit.progress or {"stage": audit.status, "agents": {}},
            }
            payload = json.dumps(snapshot, default=str)
            if payload != last_payload:
                yield f"event: progress\ndata: {payload}\n\n"
                last_payload = payload
            if audit.status in ("COMPLETED", "FAILED"):
                yield f"event: done\ndata: {payload}\n\n"
                return
            if loop.time() > deadline:
                yield "event: timeout\ndata: {\"detail\": \"Stream closed after the maximum wait; poll GET /audits/{id}\"}\n\n"
                return
            await asyncio.sleep(STREAM_POLL_SECONDS)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/webhook")
async def receive_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    """
    Webhook Receiver for PR events with idempotency enforcement.

    When GITHUB_WEBHOOK_SECRET is set, the X-Hub-Signature-256 header must match an HMAC-SHA256 of the raw body.
    In production the secret is mandatory. Only a signed request may link the PR to a project via project_id.
    """
    raw_body = await request.body()
    webhook_secret = os.getenv("GITHUB_WEBHOOK_SECRET", "")
    signature_verified = False
    if webhook_secret:
        provided = request.headers.get("X-Hub-Signature-256", "")
        expected = "sha256=" + hmac.new(webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(provided, expected):
            raise HTTPException(status_code=401, detail="Invalid webhook signature")
        signature_verified = True
    elif is_production():
        raise HTTPException(status_code=503, detail="GITHUB_WEBHOOK_SECRET must be configured in production")

    try:
        payload = json.loads(raw_body)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    # Extract repository information
    repo = payload.get("repository")
    if isinstance(repo, dict):
        repo_name = repo.get("full_name") or repo.get("name")
    else:
        repo_name = repo

    # Extract pull request & commit information
    pr_data = payload.get("pull_request")
    if isinstance(pr_data, dict):
        pr_number = pr_data.get("number")
        commit_sha = pr_data.get("head", {}).get("sha")
        branch_name = pr_data.get("head", {}).get("ref")
        title = pr_data.get("title")
        description = pr_data.get("body")
        author = pr_data.get("user", {}).get("login")
    else:
        pr_number = payload.get("pr_number")
        commit_sha = payload.get("commit_sha")
        branch_name = payload.get("branch_name")
        title = payload.get("title")
        description = payload.get("description")
        author = payload.get("author")

    # Optional project linkage
    project_id_str = payload.get("project_id")
    project_id = None
    if project_id_str and signature_verified:
        try:
            project_id = UUID(str(project_id_str))
        except ValueError:
            pass

    # Validation
    if not repo_name or pr_number is None or not commit_sha:
        raise HTTPException(
            status_code=400,
            detail="Missing required fields: repository, pr_number, and commit_sha are mandatory."
        )

    logger.info(f"Webhook received: {repo_name} PR #{pr_number} (commit: {commit_sha})")

    # Retrieve or create PullRequest
    stmt = select(models.PullRequest).filter(
        models.PullRequest.repository == repo_name,
        models.PullRequest.pr_number == pr_number
    )
    result = await db.execute(stmt)
    pr = result.scalars().first()

    if not pr:
        pr = models.PullRequest(
            repository=repo_name,
            pr_number=pr_number,
            title=title,
            description=description,
            source_branch=branch_name,
            author=author,
            latest_commit_sha=commit_sha,
            project_id=project_id
        )
        db.add(pr)
        await db.commit()
        await db.refresh(pr)
    else:
        # Check idempotency: unique idempotency_key per repository + PR + commit
        idempotency_key = f"{repo_name}#{pr_number}@{commit_sha}"
        stmt_audit = select(models.AuditRun).filter(
            models.AuditRun.pull_request_id == pr.id,
            models.AuditRun.idempotency_key == idempotency_key
        ).order_by(models.AuditRun.created_at.desc())
        audit_res = await db.execute(stmt_audit)
        existing_audit = audit_res.scalars().first()

        if existing_audit:
            logger.info(f"Idempotency hit: AuditRun #{existing_audit.id} already exists for {idempotency_key}")
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={
                    "status": "ALREADY_EXISTS",
                    "audit_run_id": str(existing_audit.id),
                    "pull_request_id": str(pr.id),
                    "message": "Audit for this commit is already in progress or completed."
                }
            )

        # Update latest commit info on existing PR
        pr.latest_commit_sha = commit_sha
        if branch_name:
            pr.source_branch = branch_name
        if project_id and not pr.project_id:
            pr.project_id = project_id
        await db.commit()
        await db.refresh(pr)

    idempotency_key = f"{repo_name}#{pr_number}@{commit_sha}"

    # Create new AuditRun
    audit_run = models.AuditRun(
        pull_request_id=pr.id,
        commit_sha=commit_sha,
        status="QUEUED",
        idempotency_key=idempotency_key
    )
    db.add(audit_run)
    await db.commit()
    await db.refresh(audit_run)

    # Queue Celery task if broker available
    task_id = None
    if execute_audit_pipeline:
        try:
            task = execute_audit_pipeline.delay(str(audit_run.id), payload)
            task_id = task.id
            logger.info(f"Queued Celery task {task_id} for AuditRun {audit_run.id}")
        except Exception as e:
            logger.warning(f"Could not dispatch to Celery broker (offline in mock/test): {str(e)}")

    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={
            "status": "QUEUED",
            "audit_run_id": str(audit_run.id),
            "pull_request_id": str(pr.id),
            "task_id": task_id
        }
    )


# ========================================================
# 7. DEPLOYMENT & OBSERVABILITY ROUTES (PHASE 10)
# ========================================================

async def _get_authorized_project(
    project_id: UUID,
    user_id: UUID,
    db: AsyncSession
) -> models.Project:
    """Helper to verify and return a user's owned project."""
    stmt = select(models.Project).filter(
        models.Project.id == project_id,
        models.Project.user_id == user_id
    )
    res = await db.execute(stmt)
    project = res.scalars().first()
    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found"
        )
    return project


async def _get_authorized_deployment(
    deployment_id: UUID,
    user_id: UUID,
    db: AsyncSession
) -> models.Deployment:
    """Helper to verify and return a deployment belonging to a user's project."""
    stmt = (
        select(models.Deployment)
        .join(models.Project, models.Deployment.project_id == models.Project.id)
        .filter(
            models.Deployment.id == deployment_id,
            models.Project.user_id == user_id
        )
    )
    res = await db.execute(stmt)
    deployment = res.scalars().first()
    if not deployment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Deployment not found"
        )
    return deployment


@app.post(
    "/projects/{project_id}/deployments",
    response_model=schemas.DeploymentResponse,
    status_code=status.HTTP_201_CREATED
)
async def create_deployment(
    project_id: UUID,
    payload: schemas.DeploymentCreate,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Create a new deployment under an authorized project.
    Strictly verifies user ownership through Project -> User.
    """
    await _get_authorized_project(project_id, current_user.id, db)

    # If previous_deployment_id is provided, verify it belongs to this project
    if payload.previous_deployment_id:
        prev_stmt = select(models.Deployment).filter(
            models.Deployment.id == payload.previous_deployment_id,
            models.Deployment.project_id == project_id
        )
        prev_res = await db.execute(prev_stmt)
        if not prev_res.scalars().first():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="previous_deployment_id must refer to a deployment within the same project"
            )

    deployment = models.Deployment(
        project_id=project_id,
        commit_sha=payload.commit_sha,
        image_name=payload.image_name,
        image_tag=payload.image_tag,
        image_digest=payload.image_digest,
        environment=payload.environment,
        version=payload.version,
        status=payload.status.value if hasattr(payload.status, "value") else str(payload.status),
        deployed_at=payload.deployed_at,
        completed_at=payload.completed_at,
        previous_deployment_id=payload.previous_deployment_id
    )
    db.add(deployment)
    await db.commit()
    await db.refresh(deployment)
    return deployment


@app.get(
    "/projects/{project_id}/deployments",
    response_model=List[schemas.DeploymentResponse]
)
async def list_project_deployments(
    project_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    List all deployments under an authorized project.
    """
    await _get_authorized_project(project_id, current_user.id, db)

    stmt = (
        select(models.Deployment)
        .filter(models.Deployment.project_id == project_id)
        .order_by(models.Deployment.created_at.desc())
    )
    res = await db.execute(stmt)
    return res.scalars().all()


@app.get(
    "/deployments/{deployment_id}",
    response_model=schemas.DeploymentResponse
)
async def get_deployment(
    deployment_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Retrieve deployment details by ID.
    Strictly verifies ownership through Deployment -> Project -> User.
    """
    return await _get_authorized_deployment(deployment_id, current_user.id, db)


@app.patch(
    "/deployments/{deployment_id}/status",
    response_model=schemas.DeploymentResponse
)
async def update_deployment_status(
    deployment_id: UUID,
    payload: schemas.DeploymentStatusUpdate,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Update the lifecycle status and timestamps of an authorized deployment.
    """
    deployment = await _get_authorized_deployment(deployment_id, current_user.id, db)
    deployment.status = payload.status.value if hasattr(payload.status, "value") else str(payload.status)
    if payload.deployed_at is not None:
        deployment.deployed_at = payload.deployed_at
    if payload.completed_at is not None:
        deployment.completed_at = payload.completed_at
    await db.commit()
    await db.refresh(deployment)
    return deployment


@app.get("/deployments/{deployment_id}/live")
async def deployment_live_metrics(
    deployment_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Current health, error rate, and p95 latency read live from the target service and Prometheus.
    Nothing is stored. Use POST /deployments/{id}/watchdog/check to record a snapshot.
    """
    await _get_authorized_deployment(deployment_id, current_user.id, db)
    watchdog = PipelineWatchdog()
    async with httpx.AsyncClient() as client:
        health_status, health_finding = await watchdog.check_health(client)
        total, errors, error_rate, latency_avg, latency_p95, metric_findings = await watchdog.evaluate_metrics(client)
    findings = ([health_finding] if health_finding else []) + metric_findings
    return {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "health_status": health_status,
        "request_count": total,
        "error_count": errors,
        "error_rate": error_rate,
        "latency_avg": latency_avg,
        "latency_p95": latency_p95,
        "findings": [
            {"finding_type": f.finding_type, "severity": f.severity, "description": f.description}
            for f in findings
        ],
    }


@app.get(
    "/deployments/{deployment_id}/telemetry",
    response_model=List[schemas.TelemetrySnapshotResponse]
)
async def list_deployment_telemetry(
    deployment_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    List telemetry observations for an authorized deployment.
    """
    await _get_authorized_deployment(deployment_id, current_user.id, db)

    stmt = (
        select(models.TelemetrySnapshot)
        .filter(models.TelemetrySnapshot.deployment_id == deployment_id)
        .order_by(models.TelemetrySnapshot.timestamp.desc())
    )
    res = await db.execute(stmt)
    return res.scalars().all()


@app.post(
    "/deployments/{deployment_id}/telemetry",
    response_model=schemas.TelemetrySnapshotResponse,
    status_code=status.HTTP_201_CREATED
)
async def record_telemetry_snapshot(
    deployment_id: UUID,
    payload: schemas.TelemetrySnapshotCreate,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Record a new telemetry observation for an authorized deployment.
    """
    await _get_authorized_deployment(deployment_id, current_user.id, db)

    snapshot = models.TelemetrySnapshot(
        deployment_id=deployment_id,
        timestamp=payload.timestamp,
        health_status=payload.health_status,
        request_count=payload.request_count,
        error_count=payload.error_count,
        error_rate=payload.error_rate,
        latency_avg=payload.latency_avg,
        latency_p95=payload.latency_p95
    )
    db.add(snapshot)
    await db.commit()
    await db.refresh(snapshot)
    return snapshot


@app.post(
    "/deployments/{deployment_id}/watchdog/check",
    response_model=schemas.WatchdogCheckResult
)
async def check_deployment_watchdog(
    deployment_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Execute runtime health, latency, and error-rate verification using Pipeline Watchdog.
    Persists real telemetry observations and returns structured findings.
    """
    deployment = await _get_authorized_deployment(deployment_id, current_user.id, db)
    watchdog = PipelineWatchdog()
    return await watchdog.evaluate(deployment, db)


@app.post(
    "/deployments/{deployment_id}/gatekeeper/check",
    response_model=schemas.GatekeeperCheckResult
)
async def check_deployment_gatekeeper(
    deployment_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Execute deterministic deployment integrity and configuration drift verification using Gatekeeper.
    Idempotently records detected drift events and returns structured findings.
    """
    deployment = await _get_authorized_deployment(deployment_id, current_user.id, db)
    gatekeeper = DeploymentGatekeeper()
    return await gatekeeper.evaluate(deployment, db)


@app.get(
    "/deployments/{deployment_id}/drift",
    response_model=List[schemas.DriftEventResponse]
)
async def list_deployment_drift(
    deployment_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    List drift events recorded for an authorized deployment.
    """
    await _get_authorized_deployment(deployment_id, current_user.id, db)

    stmt = (
        select(models.DriftEvent)
        .filter(models.DriftEvent.deployment_id == deployment_id)
        .order_by(models.DriftEvent.detected_at.desc())
    )
    res = await db.execute(stmt)
    return res.scalars().all()


@app.get(
    "/deployments/{deployment_id}/drift-events",
    response_model=List[schemas.DriftEventResponse]
)
async def list_deployment_drift_events(
    deployment_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    List drift events recorded for an authorized deployment (canonical /drift-events endpoint).
    """
    return await list_deployment_drift(deployment_id, current_user, db)


@app.post(
    "/deployments/{deployment_id}/drift",
    response_model=schemas.DriftEventResponse,
    status_code=status.HTTP_201_CREATED
)
async def record_drift_event(
    deployment_id: UUID,
    payload: schemas.DriftEventCreate,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Record a detected drift event for an authorized deployment.
    """
    await _get_authorized_deployment(deployment_id, current_user.id, db)

    event = models.DriftEvent(
        deployment_id=deployment_id,
        drift_type=payload.drift_type,
        expected_value=payload.expected_value,
        actual_value=payload.actual_value,
        severity=payload.severity,
        description=payload.description,
        detected_at=payload.detected_at,
        resolved_at=payload.resolved_at
    )
    db.add(event)
    await db.commit()
    await db.refresh(event)
    return event


@app.get(
    "/deployments/{deployment_id}/rollbacks",
    response_model=List[schemas.RollbackRecordResponse]
)
async def list_deployment_rollbacks(
    deployment_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    List rollback operations recorded for an authorized deployment.
    """
    await _get_authorized_deployment(deployment_id, current_user.id, db)

    stmt = (
        select(models.RollbackRecord)
        .filter(models.RollbackRecord.deployment_id == deployment_id)
        .order_by(models.RollbackRecord.created_at.desc())
    )
    res = await db.execute(stmt)
    return res.scalars().all()


@app.post(
    "/deployments/{deployment_id}/rollbacks",
    response_model=schemas.RollbackRecordResponse,
    status_code=status.HTTP_201_CREATED
)
async def record_rollback(
    deployment_id: UUID,
    payload: schemas.RollbackRecordCreate,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Record a rollback operation for an authorized deployment.
    """
    deployment = await _get_authorized_deployment(deployment_id, current_user.id, db)

    # If target_deployment_id is provided, verify it belongs to the same project
    if payload.target_deployment_id:
        target_stmt = select(models.Deployment).filter(
            models.Deployment.id == payload.target_deployment_id,
            models.Deployment.project_id == deployment.project_id
        )
        target_res = await db.execute(target_stmt)
        if not target_res.scalars().first():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="target_deployment_id must belong to the same project"
            )

    record = models.RollbackRecord(
        deployment_id=deployment_id,
        target_deployment_id=payload.target_deployment_id,
        reason=payload.reason,
        trigger_source=payload.trigger_source,
        status=payload.status,
        safety_check_result=payload.safety_check_result,
        started_at=payload.started_at,
        completed_at=payload.completed_at,
        error_message=payload.error_message
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return record


@app.post(
    "/deployments/{deployment_id}/rollback",
    response_model=schemas.RollbackExecutionResponse,
    status_code=status.HTTP_200_OK
)
async def execute_deployment_rollback(
    deployment_id: UUID,
    payload: schemas.RollbackTriggerRequest,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Execute controlled post-deployment recovery using the Sceptic Rollback Agent.
    Evaluates deployment validity, discovers previous known-good deployment,
    performs mandatory safety checks, locks operation, executes recovery,
    and validates service health & commit SHA.
    """
    deployment = await _get_authorized_deployment(deployment_id, current_user.id, db)
    agent = RollbackAgent()
    return await agent.evaluate_and_execute(
        deployment=deployment,
        reason=payload.reason,
        trigger_source=payload.trigger_source,
        db=db,
        explicit_target_id=payload.target_deployment_id,
        allow_unsafe_migration=payload.allow_unsafe_migration
    )


@app.post(
    "/deployments/{deployment_id}/rollback/check",
    response_model=schemas.RollbackSafetyEvaluationResponse,
    status_code=status.HTTP_200_OK
)
async def check_deployment_rollback_safety(
    deployment_id: UUID,
    payload: schemas.RollbackTriggerRequest,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Dry-run pre-flight safety evaluation for rollback without acquiring locks or executing recovery.
    """
    deployment = await _get_authorized_deployment(deployment_id, current_user.id, db)
    agent = RollbackAgent()
    return await agent.evaluate_safety(
        deployment=deployment,
        reason=payload.reason,
        trigger_source=payload.trigger_source,
        db=db,
        explicit_target_id=payload.target_deployment_id,
        allow_unsafe_migration=payload.allow_unsafe_migration
    )



# ========================================================
# PHASE 3: A2A agents (Watchdog -> Rollback)
# ========================================================
def _a2a_error(request_id, code: int, message: str, status_code: int = 400) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}},
        status_code=status_code,
    )


@app.get("/a2a/watchdog/.well-known/agent.json")
async def a2a_watchdog_card():
    """Public agent card for the Watchdog agent."""
    return a2a.agent_card("watchdog")


@app.get("/a2a/rollback/.well-known/agent.json")
async def a2a_rollback_card():
    """Public agent card for the Rollback agent."""
    return a2a.agent_card("rollback")


@app.post("/a2a/rollback")
async def a2a_rollback(
    request: Request,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    A2A message/send to the Rollback agent. Payload: {deployment_id, reason, trigger_source}.
    The rollback still goes through the five pre-flight safety checks; nothing is skipped for A2A callers.
    """
    try:
        body = await request.json()
    except ValueError:
        return _a2a_error(None, -32700, "invalid JSON", 400)
    request_id = body.get("id") if isinstance(body, dict) else None
    try:
        data = a2a.read_request(body)
        deployment_id = UUID(str(data.get("deployment_id")))
    except (a2a.A2AError, ValueError) as exc:
        return _a2a_error(request_id, -32602, str(exc))

    deployment = await _get_authorized_deployment(deployment_id, current_user.id, db)
    result = await RollbackAgent().evaluate_and_execute(
        deployment=deployment,
        reason=str(data.get("reason", "")),
        trigger_source=str(data.get("trigger_source", "WATCHDOG")),
        db=db,
    )
    return a2a.make_response(request_id, {"rollback": result.model_dump(mode="json")})


@app.post("/deployments/{deployment_id}/triage")
async def triage_deployment(
    deployment_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Phase D triage: runs the Watchdog probe, sends it to the CrewAI Rollback Advisor over A2A, and returns the
    deterministic summary with the advice. Nothing is rolled back here: rollback_executed is always false.
    """
    await _get_authorized_deployment(deployment_id, current_user.id, db)
    probe = await adk_agents.probe_runtime()
    result = await a2a_interop.triage(probe)
    result["summary"] = adk_agents.deterministic_summary(probe)
    return result


@app.post("/a2a/watchdog")
async def a2a_watchdog(
    request: Request,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    A2A message/send to the Watchdog agent. Payload: {deployment_id}.
    Runs the runtime check. On FAIL, it sends an A2A message to the Rollback agent using the same bearer token.
    """
    try:
        body = await request.json()
    except ValueError:
        return _a2a_error(None, -32700, "invalid JSON", 400)
    request_id = body.get("id") if isinstance(body, dict) else None
    try:
        data = a2a.read_request(body)
        deployment_id = UUID(str(data.get("deployment_id")))
    except (a2a.A2AError, ValueError) as exc:
        return _a2a_error(request_id, -32602, str(exc))

    deployment = await _get_authorized_deployment(deployment_id, current_user.id, db)
    watch = await PipelineWatchdog().evaluate(deployment, db)
    rollback_reply = None
    if watch.status == schemas.VerificationStatus.FAIL:
        # Automatic rollback is opt-in. The Watchdog probes one shared target, so a failure there says nothing
        # specific about this deployment. Without the opt-in, a person must start the rollback.
        if os.getenv("SCEPTIC_A2A_AUTO_ROLLBACK", "false").strip().lower() == "true":
            try:
                rollback_reply = await a2a.send_message(
                    f"{a2a.SELF_BASE_URL}/a2a/rollback",
                    {
                        "deployment_id": str(deployment.id),
                        "reason": f"Watchdog FAIL: {watch.summary}",
                        "trigger_source": "WATCHDOG",
                    },
                    request.headers.get("authorization"),
                )
            except a2a.A2AError as exc:
                rollback_reply = {"error": str(exc)}
        else:
            rollback_reply = {
                "status": "APPROVAL_REQUIRED",
                "reason": "Automatic rollback is disabled. Set SCEPTIC_A2A_AUTO_ROLLBACK=true, or call POST /deployments/{id}/rollback.",
            }
    return a2a.make_response(
        request_id,
        {"watchdog": watch.model_dump(mode="json"), "rollback": rollback_reply},
    )


# ========================================================
# PHASE 4: Markdown incident reports and LLM Q&A
# ========================================================
class ReportAskRequest(BaseModel):
    source: str = Field(..., min_length=1, max_length=100)
    question: str = Field(..., min_length=3, max_length=500)


_DEPLOYMENT_REPORT_RE = re.compile(
    r"^deployment-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})-\d{8}T\d{6}\.md$"
)


@app.post("/deployments/{deployment_id}/report")
async def create_deployment_report(
    deployment_id: UUID,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Run the Watchdog narrator and save a Markdown incident report under reports/.
    The probe checks the configured TARGET_SERVICE_URL, the same as the Watchdog endpoint.
    """
    deployment = await _get_authorized_deployment(deployment_id, current_user.id, db)
    result = await adk_agents.run_watchdog_agent()
    markdown = reports.render_incident_report(
        deployment_label=f"{deployment.environment} {deployment.commit_sha[:12]}",
        probe=result["probe"],
        summary=result["summary"],
        llm_used=result["llm_used"],
    )
    name = f"deployment-{deployment.id}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.md"
    reports.write_incident_report(name, markdown)
    return {"report_name": name, "llm_used": result["llm_used"], "markdown": markdown}


@app.post("/reports/ask")
async def ask_report(
    payload: ReportAskRequest,
    current_user: models.User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Answer a question from one runbook or report. A deployment report is readable only by a user who can
    access that deployment.
    """
    match = _DEPLOYMENT_REPORT_RE.match(payload.source)
    if match:
        await _get_authorized_deployment(UUID(match.group(1)), current_user.id, db)
    verdict = _guard_text(payload.question, "question", "reports.ask")
    if not verdict.allowed:
        raise HTTPException(status_code=400, detail="Question rejected by input guardrail: " + "; ".join(verdict.reasons))
    return await adk_agents.answer_from_source(payload.source, payload.question)
