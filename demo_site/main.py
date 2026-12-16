"""Demo shop: a fake website we can break on purpose.

SitePulse monitors this site. During the demo we switch its mode
to see the dashboards, alerts and logs react:

  POST /chaos/ok     -> normal, fast answers
  POST /chaos/slow   -> every answer takes ~3 seconds
  POST /chaos/down   -> every answer is HTTP 503
"""

import asyncio

from fastapi import FastAPI, HTTPException, Response

app = FastAPI(title="Demo Shop")
state = {"mode": "ok"}
MODES = {"ok", "slow", "down"}


@app.get("/")
async def home():
    if state["mode"] == "slow":
        await asyncio.sleep(3)
    if state["mode"] == "down":
        return Response("Service Unavailable", status_code=503)
    return {"shop": "Demo Shop", "status": "open"}


@app.post("/chaos/{mode}")
def set_mode(mode: str):
    if mode not in MODES:
        raise HTTPException(400, f"mode must be one of {sorted(MODES)}")
    state["mode"] = mode
    return {"mode": mode}
