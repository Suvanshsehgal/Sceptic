"""
Live demo: an automatic post-deployment loop over the demo shop, with a timeline the web portal draws.

Every few seconds the loop runs the Watchdog and the Gatekeeper on the active deployment. After two failing checks
in a row it asks the Rollback Advisor over A2A, then sends the rollback to the Rollback agent over A2A (or waits for
a person to approve it), and finally confirms that the service recovered.

The loop only coordinates. Verdicts, safety checks and the rollback itself come from the existing agents.

Enabled only when DEMO_MODE=true. State is kept in memory, so it needs a single backend process.

Environment
  DEMO_OWNER_EMAIL         if set, only this account can see and control the demo
  DEMO_TICK_SECONDS        seconds between checks (default 5)
  DEMO_MAX_MINUTES         monitoring stops by itself after this long (default 45)
  SHOP_ROUTER_URL          the demo shop router (default http://shop-router:8000)
  SHOP_SWITCH_TOKEN        token for the router's admin routes
  SHOP_PUBLIC_URL          browser link to the shop (default /shop/)
"""
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import a2a_interop
import a2a_subset as a2a
import adk_agents
import models
from auth import create_access_token, get_current_user
from database import AsyncSessionLocal, get_db
from gatekeeper import DeploymentGatekeeper
from watchdog import PipelineWatchdog

logger = logging.getLogger("sceptic.live_demo")

PROJECT_NAME = "Live Demo Shop"
FAILS_BEFORE_ACTION = 2
VERIFY_TIMEOUT_SECONDS = 90

RELEASES = {
    "v1": {"commit_sha": "shop-v1", "version": "1.0.0"},
    "v2": {"commit_sha": "shop-v2", "version": "2.0.0"},
}


def enabled() -> bool:
    return os.getenv("DEMO_MODE", "false").strip().lower() == "true"


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- the demo shop router

async def router_call(method: str, path: str, body: Optional[dict] = None) -> dict:
    base = os.getenv("SHOP_ROUTER_URL", "http://shop-router:8000").rstrip("/")
    headers = {"X-Switch-Token": os.getenv("SHOP_SWITCH_TOKEN", "")}
    async with httpx.AsyncClient(timeout=8) as client:
        resp = await client.request(method, f"{base}{path}", json=body, headers=headers)
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------- session state

class DemoSession:
    """The one running demo. The demo shop is a single shared target, so there is only ever one."""

    def __init__(self) -> None:
        self.task: Optional[asyncio.Task] = None
        self.reset()

    def reset(self) -> None:
        self.owner_id = None
        self.owner_email = ""
        self.project_id = None
        self.deployment_id = None
        self.auto_rollback = True
        self.events: List[Dict[str, Any]] = []
        self.event_seq = 0
        self.history: List[Dict[str, Any]] = []
        self.started_at: Optional[datetime] = None
        self.clear_incident()

    def clear_incident(self) -> None:
        self.phase = "IDLE"
        self.fail_count = 0
        self.verify_deadline: Optional[datetime] = None
        self.incident_started: Optional[datetime] = None
        self.recovery_seconds: Optional[float] = None
        self.pending_reason = ""
        self.pending_source = ""
        self.agents: Dict[str, Dict[str, str]] = {
            name: {"status": "idle", "detail": ""}
            for name in ("watchdog", "gatekeeper", "advisor", "rollback", "recovery")
        }

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def agent(self, name: str, status: str, detail: str = "") -> None:
        self.agents[name] = {"status": status, "detail": detail[:400]}

    def log(self, agent: str, level: str, message: str) -> None:
        self.event_seq += 1
        self.events.append({
            "id": self.event_seq, "time": _now().isoformat(),
            "agent": agent, "level": level, "message": message[:500],
        })
        del self.events[:-80]


session = DemoSession()
action_lock = asyncio.Lock()


async def _new_deployment(db: AsyncSession, release: str, previous_id=None) -> models.Deployment:
    info = RELEASES[release]
    deployment = models.Deployment(
        project_id=session.project_id,
        commit_sha=info["commit_sha"],
        version=info["version"],
        image_name="sceptic-demo-shop",
        image_tag=info["version"],
        environment="production",
        status="ACTIVE",
        deployed_at=_now(),
        previous_deployment_id=previous_id,
    )
    db.add(deployment)
    await db.commit()
    await db.refresh(deployment)
    return deployment


async def _start_baseline(db: AsyncSession) -> None:
    """Puts the shop on the good release with no faults and records that as the current deployment."""
    for release in RELEASES.values():
        try:
            await router_call("POST", f"/admin/fault/{release['commit_sha']}", {"error_rate": 0, "latency_ms": 0})
        except httpx.HTTPError:
            session.log("shop", "warn", f"Release {release['version']} is not running")
    await router_call("POST", "/admin/switch", {"commit_sha": RELEASES["v1"]["commit_sha"]})
    deployment = await _new_deployment(db, "v1")
    session.deployment_id = deployment.id
    session.log("pipeline", "info", "Release 1.0.0 is live and recorded as the active deployment")


# ---------------------------------------------------------------- the loop

async def _request_rollback(deployment_id, reason: str, source: str) -> None:
    """Sends the rollback to the Rollback agent over A2A, with a short-lived token for the demo owner."""
    token = create_access_token(
        {"sub": str(session.owner_id), "email": session.owner_email}, expires_delta=timedelta(minutes=5)
    )
    session.phase = "ROLLING_BACK"
    session.agent("rollback", "running", "Running the five safety checks")
    session.log("rollback", "info", "Rollback requested over A2A")
    try:
        reply = await a2a.send_message(
            f"{a2a.SELF_BASE_URL}/a2a/rollback",
            {"deployment_id": str(deployment_id), "reason": reason[:300], "trigger_source": source},
            f"Bearer {token}",
        )
        result = reply["rollback"]
    except (a2a.A2AError, httpx.HTTPError, KeyError) as exc:
        session.phase = "NEEDS_ATTENTION"
        session.agent("rollback", "fail", str(exc))
        session.log("rollback", "error", f"The Rollback agent could not be reached: {exc}")
        return

    for name, check in (result.get("safety_checks") or {}).items():
        passed = bool(check.get("passed"))
        session.log("rollback", "ok" if passed else "error",
                    f"Safety check {name}: {'passed' if passed else 'failed'}")
    if result.get("success"):
        from uuid import UUID
        session.deployment_id = UUID(str(result["target_deployment_id"]))
        session.agent("rollback", "ok", result.get("message", ""))
        session.log("rollback", "ok", result.get("message", "Rollback succeeded"))
        session.phase = "VERIFYING"
        session.verify_deadline = _now() + timedelta(seconds=VERIFY_TIMEOUT_SECONDS)
        session.agent("recovery", "running", "Waiting for healthy metrics")
    else:
        session.phase = "NEEDS_ATTENTION"
        session.agent("rollback", "fail", result.get("message", ""))
        session.log("rollback", "error", f"Rollback {result.get('status')}: {result.get('message')}")


async def _handle_incident(watch, gate) -> None:
    failing = [f for f in (watch.findings + gate.findings) if f.severity in ("CRITICAL", "HIGH")
               and f.finding_type not in ("UNRESOLVED", "METRIC_UNAVAILABLE")]
    types = ", ".join(sorted({f.finding_type for f in failing})) or "failed checks"
    source = "WATCHDOG" if watch.status.value == "FAIL" else "GATEKEEPER"
    session.pending_reason = f"{source.title()} reported {types}"
    session.pending_source = source
    session.log(source.lower(), "error", f"Incident confirmed: {types}")

    session.phase = "ADVISING"
    session.agent("advisor", "running", "Asking the CrewAI advisor over A2A")
    triage = await a2a_interop.triage(await adk_agents.probe_runtime())
    advice = (triage.get("advisor") or {}).get("advice")
    if advice:
        session.agent("advisor", "ok", f"{advice['recommendation']}: {advice['reason']}")
        session.log("advisor", "info", f"Advice over A2A: {advice['recommendation']}. {advice['reason']}")
    else:
        error = (triage.get("advisor") or {}).get("error", "no reply")
        session.agent("advisor", "warn", error)
        session.log("advisor", "warn", f"Advisor unavailable ({error}). The advice is optional.")

    if session.auto_rollback:
        await _request_rollback(session.deployment_id, session.pending_reason, session.pending_source)
    else:
        session.phase = "AWAITING_APPROVAL"
        session.agent("rollback", "waiting", "Waiting for your approval")
        session.log("rollback", "warn", "Waiting for a person to approve the rollback")


async def tick() -> None:
    """One monitoring cycle."""
    async with AsyncSessionLocal() as db:
        deployment = (await db.execute(
            select(models.Deployment).filter(models.Deployment.id == session.deployment_id)
        )).scalars().first()
        if deployment is None:
            raise RuntimeError("The monitored deployment no longer exists")
        watch = await PipelineWatchdog().evaluate(deployment, db)
        gate = await DeploymentGatekeeper().evaluate(deployment, db)

    snapshot = watch.telemetry_snapshot
    session.history.append({
        "time": _now().isoformat(), "health": snapshot.health_status, "requests": snapshot.request_count,
        "error_rate": snapshot.error_rate, "latency_p95": snapshot.latency_p95,
        "watchdog": watch.status.value, "gatekeeper": gate.status.value,
    })
    del session.history[:-60]

    failed = "FAIL" in (watch.status.value, gate.status.value)
    for name, result in (("watchdog", watch), ("gatekeeper", gate)):
        problems = [f.description for f in result.findings if f.severity in ("CRITICAL", "HIGH")
                    and f.finding_type not in ("UNRESOLVED", "METRIC_UNAVAILABLE")]
        if result.status.value == "FAIL":
            session.agent(name, "fail", problems[0] if problems else result.summary)
        else:
            # A missing image digest keeps the Gatekeeper UNRESOLVED, which is reported but is not a failure.
            session.agent(name, "ok", "No failures" if result.status.value == "PASS" else "No failures, some checks unresolved")

    if session.phase == "VERIFYING":
        if not failed and watch.status.value == "PASS":
            session.recovery_seconds = round((_now() - session.incident_started).total_seconds(), 1)
            session.agent("recovery", "ok", f"Healthy again after {session.recovery_seconds}s")
            session.log("recovery", "ok", f"Service recovered {session.recovery_seconds}s after detection")
            session.phase, session.fail_count = "RECOVERED", 0
        elif _now() > session.verify_deadline:
            session.agent("recovery", "fail", "Still failing after the rollback")
            session.log("recovery", "error", "The service is still failing after the rollback. A person must look.")
            session.phase = "NEEDS_ATTENTION"
        return

    if session.phase in ("AWAITING_APPROVAL", "NEEDS_ATTENTION"):
        # One incident gets one rollback attempt. The loop re-arms only after the service is healthy again.
        if not failed:
            session.log("watchdog", "ok", "Checks pass again, monitoring resumed")
            session.clear_incident()
            session.phase = "MONITORING"
        return

    if not failed:
        session.fail_count = 0
        if session.phase == "SUSPECT":
            session.phase = "MONITORING"
        return

    session.fail_count += 1
    if session.fail_count == 1:
        # A new incident: forget what the previous one left on the screen.
        for name in ("advisor", "rollback", "recovery"):
            session.agent(name, "idle")
        session.recovery_seconds = None
        session.incident_started = _now()
        session.phase = "SUSPECT"
        session.log("watchdog", "warn", "A check failed. Confirming with one more check.")
    elif session.fail_count >= FAILS_BEFORE_ACTION:
        await _handle_incident(watch, gate)


async def monitor() -> None:
    interval = float(os.getenv("DEMO_TICK_SECONDS", "5"))
    deadline = _now() + timedelta(minutes=float(os.getenv("DEMO_MAX_MINUTES", "45")))
    while _now() < deadline:
        try:
            async with action_lock:
                await tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("live demo check failed")
            session.log("pipeline", "error", f"Check failed: {type(exc).__name__}: {exc}")
        await asyncio.sleep(interval)
    session.log("pipeline", "info", "Monitoring stopped after the time limit")


async def stop_monitor() -> None:
    if session.running:
        session.task.cancel()
        try:
            await session.task
        except asyncio.CancelledError:
            pass
    session.task = None


# ---------------------------------------------------------------- API

router = APIRouter(prefix="/live-demo", tags=["live-demo"])


def demo_user(current_user: models.User = Depends(get_current_user)) -> models.User:
    if not enabled():
        raise HTTPException(status_code=404, detail="The live demo is not enabled on this server")
    owner = os.getenv("DEMO_OWNER_EMAIL", "").strip().lower()
    if owner and current_user.email.lower() != owner:
        raise HTTPException(status_code=403, detail="The live demo is reserved for another account")
    if session.running and session.owner_id != current_user.id:
        raise HTTPException(status_code=409, detail="Another account is running the live demo")
    return current_user


def running_user(current_user: models.User = Depends(demo_user)) -> models.User:
    if not session.running or session.owner_id != current_user.id:
        raise HTTPException(status_code=409, detail="Start the demo first")
    return current_user


class StartRequest(BaseModel):
    auto_rollback: bool = True


class FaultRequest(BaseModel):
    kind: str  # errors, slow, clear


@router.get("/state")
async def get_state(current_user: models.User = Depends(demo_user), db: AsyncSession = Depends(get_db)):
    try:
        shop = await router_call("GET", "/admin/state")
    except (httpx.HTTPError, ValueError) as exc:
        shop = {"active": None, "releases": [], "error": f"Shop router unreachable: {type(exc).__name__}"}
    mine = session.owner_id == current_user.id
    deployment = None
    if mine and session.deployment_id:
        row = (await db.execute(
            select(models.Deployment).filter(models.Deployment.id == session.deployment_id)
        )).scalars().first()
        if row:
            deployment = {"id": str(row.id), "version": row.version, "commit_sha": row.commit_sha, "status": row.status}
    return {
        "running": session.running and mine,
        "phase": session.phase if mine else "IDLE",
        "auto_rollback": session.auto_rollback,
        "recovery_seconds": session.recovery_seconds if mine else None,
        "agents": session.agents,
        "events": list(reversed(session.events)) if mine else [],
        "history": session.history if mine else [],
        "deployment": deployment,
        "shop": shop,
        "shop_url": os.getenv("SHOP_PUBLIC_URL", "/shop/"),
    }


@router.post("/start")
async def start(body: StartRequest, current_user: models.User = Depends(demo_user),
                db: AsyncSession = Depends(get_db)):
    async with action_lock:
        if session.running:
            session.auto_rollback = body.auto_rollback
            return {"running": True}
        session.reset()
        session.owner_id, session.owner_email = current_user.id, current_user.email
        session.auto_rollback = body.auto_rollback
        # A new project per run: the Rollback agent searches the project's history for a known-good deployment,
        # so records from an earlier run must not be offered as targets.
        project = models.Project(user_id=current_user.id, name=f"{PROJECT_NAME} {_now():%d %b %H:%M:%S}",
                                 description="Blue-green demo shop watched by the post-deployment agents")
        db.add(project)
        await db.commit()
        await db.refresh(project)
        session.project_id = project.id
        try:
            await _start_baseline(db)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=503, detail=f"The demo shop is not reachable: {exc}")
        session.phase = "MONITORING"
        session.started_at = _now()
        session.task = asyncio.create_task(monitor())
    return {"running": True}


@router.post("/stop")
async def stop(current_user: models.User = Depends(demo_user)):
    await stop_monitor()
    session.phase = "IDLE"
    return {"running": False}


@router.post("/deploy-v2")
async def deploy_v2(current_user: models.User = Depends(running_user), db: AsyncSession = Depends(get_db)):
    async with action_lock:
        current = (await db.execute(
            select(models.Deployment).filter(models.Deployment.id == session.deployment_id)
        )).scalars().first()
        if current is None or current.commit_sha == RELEASES["v2"]["commit_sha"]:
            raise HTTPException(status_code=409, detail="Release 2.0.0 is already the active deployment")
        try:
            await router_call("POST", f"/admin/fault/{RELEASES['v2']['commit_sha']}", {"error_rate": 0, "latency_ms": 0})
            await router_call("POST", "/admin/switch", {"commit_sha": RELEASES["v2"]["commit_sha"]})
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=503, detail=f"Release 2.0.0 could not be deployed: {exc}")
        deployment = await _new_deployment(db, "v2", previous_id=current.id)
        session.deployment_id = deployment.id
        session.clear_incident()
        session.phase = "MONITORING"
        session.log("pipeline", "info", "Release 2.0.0 deployed. Traffic now goes to the new release.")
    return {"deployment_id": str(deployment.id)}


@router.post("/fault")
async def inject_fault(body: FaultRequest, current_user: models.User = Depends(running_user)):
    settings = {"errors": (60, 0), "slow": (0, 1500), "clear": (0, 0)}.get(body.kind)
    if settings is None:
        raise HTTPException(status_code=400, detail="kind must be errors, slow or clear")
    try:
        active = (await router_call("GET", "/admin/state"))["active"]
        await router_call("POST", f"/admin/fault/{active}", {"error_rate": settings[0], "latency_ms": settings[1]})
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"Could not change the fault: {exc}")
    session.log("you", "warn" if body.kind != "clear" else "info",
                {"errors": "Injected 60% errors", "slow": "Added 1.5s of latency", "clear": "Cleared the fault"}[body.kind])
    return {"ok": True}


@router.post("/drift")
async def cause_drift(current_user: models.User = Depends(running_user)):
    """Moves traffic to the other release without recording a deployment, which is configuration drift."""
    try:
        active = (await router_call("GET", "/admin/state"))["active"]
        other = next(r["commit_sha"] for r in RELEASES.values() if r["commit_sha"] != active)
        await router_call("POST", "/admin/switch", {"commit_sha": other})
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"Could not switch the release: {exc}")
    session.log("you", "warn", f"Traffic was moved to {other} without recording a deployment")
    return {"active": other}


@router.post("/approve")
async def approve(current_user: models.User = Depends(running_user)):
    async with action_lock:
        if session.phase != "AWAITING_APPROVAL":
            raise HTTPException(status_code=409, detail="No rollback is waiting for approval")
        session.log("you", "ok", f"Rollback approved by {current_user.email}")
        await _request_rollback(session.deployment_id, session.pending_reason, "MANUAL")
    return {"phase": session.phase}
