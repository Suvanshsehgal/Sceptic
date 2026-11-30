"""
One release of the demo shop. Two containers run this same code with different release settings (v1 and v2),
and the router in router.py decides which one receives traffic.

Local and demo use only: /admin/fault has no login, so this service must never be published directly.
"""
import asyncio
import os
import random

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

VERSION = os.getenv("APPLICATION_VERSION", "1.0.0")
COMMIT_SHA = os.getenv("COMMIT_SHA", "shop-v1")
ENVIRONMENT = os.getenv("ENVIRONMENT", "production")
THEME_COLOR = os.getenv("SHOP_COLOR", "#8fb0ff")

PRODUCTS = [
    {"id": 1, "name": "Mechanical keyboard", "price": 4999},
    {"id": 2, "name": "27 inch monitor", "price": 18999},
    {"id": 3, "name": "USB-C hub", "price": 1999},
    {"id": 4, "name": "Noise cancelling headset", "price": 7499},
]

app = FastAPI(title="Demo Shop", version=VERSION)
fault = {"error_rate": 0, "latency_ms": 0}


class Fault(BaseModel):
    error_rate: int = Field(0, ge=0, le=100)
    latency_ms: int = Field(0, ge=0, le=5000)


async def _faulty():
    """Applies the injected fault. Returns an error response when this request should fail."""
    if fault["latency_ms"]:
        await asyncio.sleep(fault["latency_ms"] / 1000)
    if random.randint(1, 100) <= fault["error_rate"]:
        return JSONResponse({"detail": "Checkout service failed"}, status_code=500)
    return None


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/version")
def version():
    return {"service": "demo-shop", "version": VERSION, "commit_sha": COMMIT_SHA, "environment": ENVIRONMENT}


@app.get("/api/products")
async def products():
    return await _faulty() or {"version": VERSION, "products": PRODUCTS}


@app.post("/api/checkout")
async def checkout():
    return await _faulty() or {"status": "confirmed", "order_id": random.randint(1000, 9999), "version": VERSION}


@app.get("/admin/fault")
def get_fault():
    return fault


@app.post("/admin/fault")
def set_fault(settings: Fault):
    fault.update(settings.model_dump())
    return fault


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Demo Shop</title>
<style>
 body{margin:0;background:#0c0d0f;color:#ededef;font:15px/1.5 Inter,system-ui,sans-serif}
 main{max-width:880px;margin:0 auto;padding:32px 16px}
 header{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
 .badge{border:1px solid __COLOR__;color:__COLOR__;border-radius:999px;padding:4px 12px;font:12px monospace}
 .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:12px;margin-top:24px}
 .card{background:#131417;border:1px solid #24272d;border-radius:12px;padding:16px}
 button{margin-top:10px;background:#f2f2f4;color:#0c0d0f;border:0;border-radius:8px;padding:8px 14px;cursor:pointer}
 #msg{margin-top:20px;min-height:24px}.bad{color:#ef7674}.good{color:#7ccf9f}
</style></head><body><main>
<header><h1>Demo Shop</h1><span class="badge">release __VERSION__ &middot; __COMMIT__</span></header>
<div id="msg" role="status"></div><div class="grid" id="grid"></div>
<script>
const msg=(t,ok)=>{const m=document.getElementById('msg');m.textContent=t;m.className=ok?'good':'bad'};
async function load(){
 try{const r=await fetch('api/products');if(!r.ok)throw new Error(r.status);const d=await r.json();
  document.getElementById('grid').innerHTML=d.products.map(p=>
   `<div class="card"><b>${p.name}</b><div>Rs ${p.price}</div><button onclick="buy()">Buy now</button></div>`).join('')}
 catch(e){msg('The shop could not load products (error '+e.message+'). Reload to try again.',false)}
}
async function buy(){
 try{const r=await fetch('api/checkout',{method:'POST'});if(!r.ok)throw new Error(r.status);const d=await r.json();
  msg('Order '+d.order_id+' confirmed by release '+d.version,true)}
 catch(e){msg('Checkout failed (error '+e.message+')',false)}
}
load();
</script></main></body></html>"""


@app.get("/", response_class=HTMLResponse)
async def storefront():
    failed = await _faulty()
    if failed:
        return failed
    return PAGE.replace("__VERSION__", VERSION).replace("__COMMIT__", COMMIT_SHA).replace("__COLOR__", THEME_COLOR)
