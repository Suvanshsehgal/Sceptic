"""
Blue-green router for the demo shop.

All traffic goes through this service to the one active release. Switching releases (a deployment or a rollback)
changes only where the router sends traffic. It exports the Prometheus metrics the Sceptic Watchdog reads and
sends a steady stream of test requests, so there is always something to measure.

Environment
  SHOP_RELEASES       name=url pairs by commit, e.g. "shop-v1=http://shop-v1:8000,shop-v2=http://shop-v2:8000"
  SHOP_SWITCH_TOKEN   required for /admin/*. Without it the admin routes refuse every request.
  SHOP_TRAFFIC_RPS    synthetic requests per second (default 4, 0 turns them off)
"""
import asyncio
import hmac
import itertools
import os
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest
from pydantic import BaseModel, Field

RELEASES = dict(
    pair.strip().split("=", 1)
    for pair in os.getenv("SHOP_RELEASES", "shop-v1=http://shop-v1:8000,shop-v2=http://shop-v2:8000").split(",")
)
SWITCH_TOKEN = os.getenv("SHOP_SWITCH_TOKEN", "")
TRAFFIC_RPS = float(os.getenv("SHOP_TRAFFIC_RPS", "4"))
UPSTREAM_TIMEOUT = 3.0

state = {"active": next(iter(RELEASES))}

registry = CollectorRegistry()
REQUESTS = Counter("http_requests_total", "Shop requests through the router", ["status_code"], registry=registry)
DURATION = Histogram(
    "http_request_duration_seconds", "Shop request latency", registry=registry,
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
# Start every status series at zero, so Prometheus increase() counts the first error too.
for code in ("200", "500", "502"):
    REQUESTS.labels(status_code=code)


async def forward(client: httpx.AsyncClient, method: str, path: str) -> Response:
    """Sends one request to the active release and records it."""
    start = time.perf_counter()
    try:
        upstream = await client.request(method, f"{RELEASES[state['active']]}/{path}", timeout=UPSTREAM_TIMEOUT)
        response = Response(upstream.content, upstream.status_code, media_type=upstream.headers.get("content-type"))
    except httpx.HTTPError:
        response = Response('{"detail":"The active release is not responding"}', 502, media_type="application/json")
    REQUESTS.labels(status_code=str(response.status_code)).inc()
    DURATION.observe(time.perf_counter() - start)
    return response


async def synthetic_traffic(client: httpx.AsyncClient) -> None:
    calls = itertools.cycle([("GET", "api/products"), ("POST", "api/checkout")])
    pending = set()
    while True:
        task = asyncio.create_task(forward(client, *next(calls)))
        pending.add(task)
        task.add_done_callback(pending.discard)
        await asyncio.sleep(1 / TRAFFIC_RPS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with httpx.AsyncClient() as client:
        app.state.client = client
        generator = asyncio.create_task(synthetic_traffic(client)) if TRAFFIC_RPS > 0 else None
        try:
            yield
        finally:
            if generator:
                generator.cancel()


app = FastAPI(title="Demo Shop Router", lifespan=lifespan)


def require_token(token: str) -> None:
    if not SWITCH_TOKEN or not hmac.compare_digest(token.encode(), SWITCH_TOKEN.encode()):
        raise HTTPException(status_code=403, detail="A valid switch token is required")


async def _probe(path: str) -> Response:
    """Health and version of the active release. These are not counted as shop traffic."""
    try:
        upstream = await app.state.client.get(f"{RELEASES[state['active']]}/{path}", timeout=UPSTREAM_TIMEOUT)
        return Response(upstream.content, upstream.status_code, media_type="application/json")
    except httpx.HTTPError:
        return Response('{"status":"unhealthy"}', 503, media_type="application/json")


@app.get("/health")
async def health():
    return await _probe("health")


@app.get("/version")
async def version():
    return await _probe("version")


@app.get("/metrics")
def metrics():
    return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)


class Switch(BaseModel):
    commit_sha: str


class Fault(BaseModel):
    error_rate: int = Field(0, ge=0, le=100)
    latency_ms: int = Field(0, ge=0, le=5000)


@app.get("/admin/state")
async def admin_state(x_switch_token: str = Header("")):
    require_token(x_switch_token)
    releases = []
    for commit, url in RELEASES.items():
        info = {"commit_sha": commit, "active": commit == state["active"], "healthy": False, "fault": None}
        try:
            health_resp = await app.state.client.get(f"{url}/health", timeout=1.5)
            info["healthy"] = health_resp.status_code == 200
            info["fault"] = (await app.state.client.get(f"{url}/admin/fault", timeout=1.5)).json()
        except (httpx.HTTPError, ValueError):
            pass
        releases.append(info)
    return {"active": state["active"], "releases": releases}


@app.post("/admin/switch")
def admin_switch(body: Switch, x_switch_token: str = Header("")):
    require_token(x_switch_token)
    if body.commit_sha not in RELEASES:
        raise HTTPException(status_code=404, detail=f"Unknown release '{body.commit_sha}'")
    state["active"] = body.commit_sha
    return {"active": state["active"]}


@app.post("/admin/fault/{commit_sha}")
async def admin_fault(commit_sha: str, body: Fault, x_switch_token: str = Header("")):
    require_token(x_switch_token)
    if commit_sha not in RELEASES:
        raise HTTPException(status_code=404, detail=f"Unknown release '{commit_sha}'")
    try:
        resp = await app.state.client.post(f"{RELEASES[commit_sha]}/admin/fault", json=body.model_dump(), timeout=3.0)
    except httpx.HTTPError:
        raise HTTPException(status_code=503, detail="That release is not running")
    return resp.json()


# Public storefront routes. Only these paths are forwarded, so /admin on a release cannot be reached from outside.
@app.get("/")
async def storefront(request: Request):
    return await forward(request.app.state.client, "GET", "")


@app.get("/api/products")
async def products(request: Request):
    return await forward(request.app.state.client, "GET", "api/products")


@app.post("/api/checkout")
async def checkout(request: Request):
    return await forward(request.app.state.client, "POST", "api/checkout")
