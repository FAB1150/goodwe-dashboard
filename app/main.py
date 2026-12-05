"""Web portal for the settings of a GoodWe ES/EM inverter.

No periodic polling: the inverter is read only when the page (or a section) is opened
or refreshed, and written only when a save is confirmed.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import base64
import ipaddress
import logging
import os
import secrets
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field as PField

from . import es
from . import protocol as p
from . import safety
from . import safety_catalog as safety_cat
from .store import Store
from .transport import Exchange, InverterUnreachable, UdpClient, WriteNotAllowed, dry_run_exchange

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("portal")

WRITES_ENABLED = os.environ.get("WRITES_ENABLED", "false").lower() in ("1", "true", "yes")
PORTAL_USER = os.environ.get("PORTAL_USER", "admin")
PORTAL_PASSWORD = os.environ.get("PORTAL_PASSWORD", "")
CACHE_MAX_AGE = 600  # seconds: older cached data is re-read before preparing a write
PLAN_TTL = 300

STATIC = Path(__file__).parent / "static"

app = FastAPI(title="GoodWe portal", docs_url=None, redoc_url=None)
store = Store()


# ---------------------------------------------------------------------------
# Simple authentication (HTTP Basic), active only when PORTAL_PASSWORD is set
# ---------------------------------------------------------------------------


@app.middleware("http")
async def basic_auth(request: Request, call_next):  # noqa: ANN001
    if PORTAL_PASSWORD and request.url.path != "/health":
        ok = False
        header = request.headers.get("authorization", "")
        if header.lower().startswith("basic "):
            try:
                user, _, pwd = base64.b64decode(header[6:]).decode().partition(":")
                ok = secrets.compare_digest(user, PORTAL_USER) and secrets.compare_digest(pwd, PORTAL_PASSWORD)
            except (ValueError, UnicodeDecodeError):
                ok = False
        if not ok:
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="GoodWe portal"'})
    return await call_next(request)


# ---------------------------------------------------------------------------
# In-memory state
# ---------------------------------------------------------------------------


class State:
    def __init__(self) -> None:
        self.client: UdpClient | None = None
        self.raw: dict[str, bytes] = {}
        self.read_at: dict[str, float] = {}
        self.plans: dict[str, tuple[float, es.WritePlan]] = {}

    def get_client(self) -> UdpClient:
        cfg = store.get_config()
        host = cfg.get("host") or ""
        if not host:
            raise HTTPException(400, "Set the inverter IP address first.")
        port = int(cfg.get("port") or 8899)
        if not self.client or self.client.host != host or self.client.port != port:
            self.client = UdpClient(host, port)
            self.raw.clear()
            self.read_at.clear()
        return self.client


state = State()


def _exchanges(trace: list[Exchange]) -> list[dict]:
    return [asdict(x) for x in trace]


async def _read(keys: list[str], steps: list[es.ReadStep], trace: list[Exchange]) -> dict[str, str]:
    """Run the requested reads; return errors by key (other reads carry on)."""
    client = state.get_client()
    errors: dict[str, str] = {}
    for step in steps:
        if step.key not in keys:
            continue
        try:
            resp = await client.request(step.request, step.description, trace)
            data = resp.data if isinstance(resp, p.Aa55Response) else resp
            state.raw[step.key] = data
            state.read_at[step.key] = time.time()
        except (InverterUnreachable, p.ProtocolError) as e:
            errors[step.key] = str(e)
            if isinstance(e, InverterUnreachable):
                # if the module is silent there is no point in trying the other reads
                for other in steps:
                    if other.key in keys and other.key not in errors and other.key not in state.raw:
                        errors[other.key] = "not read: the inverter is not responding"
                break
    return errors


def _view() -> dict[str, Any]:
    """Decode the cached raw data into what the page shows."""
    out: dict[str, Any] = {"read_at": state.read_at}
    if "device_info" in state.raw:
        info = es.parse_device_info(state.raw["device_info"])
        out["device"] = [f.as_dict() for f in es.device_info_fields(info)]
        out["device_warning"] = (
            "" if info.family_ok else
            f"Serial number {info.serial!r} does not look like an ES/EM: the portal's commands are meant for that family."
        )
    offgrid_raw = None
    if "offgrid_dod" in state.raw and len(state.raw["offgrid_dod"]) == 2:
        offgrid_raw = int.from_bytes(state.raw["offgrid_dod"], "big")
    dred = int.from_bytes(state.raw["dred"], "big") if len(state.raw.get("dred", b"")) == 2 else None
    if "settings" in state.raw:
        s = es.parse_settings(state.raw["settings"])
        out["settings"] = {
            k: [f.as_dict() for f in v] for k, v in es.settings_fields(s, offgrid_raw, dred).items()
        }
        out["work_mode"] = s.get("work_mode")
        out["soc_protect_on"] = es.soc_protect_on(s)
    if "eco" in state.raw:
        out["eco"] = [g.as_dict() for g in es.parse_eco_groups(state.raw["eco"])]
    safety_blocks = {k: v for k, v in state.raw.items() if k.startswith("safety_")}
    if safety_blocks:
        out["safety"] = safety.fields(safety_blocks)
    return out


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


class ConfigIn(BaseModel):
    host: str
    port: int = PField(8899, ge=1, le=65535)


@app.get("/health")
async def health() -> dict:
    return {"ok": True}


@app.get("/api/config")
async def get_config() -> dict:
    cfg = store.get_config()
    return {**cfg, "writes_enabled": WRITES_ENABLED}


@app.get("/api/safety-countries")
async def safety_countries() -> dict:
    from .safety_countries import SAFETY_COUNTRIES
    return {"countries": [[k, v] for k, v in SAFETY_COUNTRIES.items()]}


@app.post("/api/config")
async def set_config(cfg: ConfigIn) -> dict:
    host = cfg.host.strip()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not host or any(c.isspace() for c in host) or len(host) > 253:
            raise HTTPException(400, "Invalid address.")
    saved = store.set_config(host=host, port=cfg.port)
    state.client = None
    state.raw.clear()
    state.read_at.clear()
    return {**saved, "writes_enabled": WRITES_ENABLED}


@app.post("/api/read")
async def read_all() -> JSONResponse:
    """Full read (page opened / refreshed)."""
    trace: list[Exchange] = []
    steps = es.page_read_steps()
    errors = await _read([s.key for s in steps], steps, trace)
    return JSONResponse({"data": _view(), "errors": errors, "exchanges": _exchanges(trace)})


@app.post("/api/read/protection")
async def read_protection() -> JSONResponse:
    """Grid interface protection parameters: read only on request."""
    trace: list[Exchange] = []
    steps = safety.block_read_steps()
    errors = await _read([s.key for s in steps], steps, trace)
    return JSONResponse({"data": _view(), "errors": errors, "exchanges": _exchanges(trace)})


@app.get("/api/state")
async def cached_view() -> dict:
    return {"data": _view()}


class PlanIn(BaseModel):
    setting: str
    value: Any = None
    group: dict | None = None
    groups: list[dict] | None = None
    unlock: str | None = None  # must equal safety.UNLOCK_PHRASE to build a safety write
    confirm: str | None = None  # safety country only: must equal safety.COUNTRY_PHRASE


def _group_from(g: dict) -> es.EcoGroup:
    power = abs(int(g["power_abs"])) * (-1 if g.get("mode") == "charge" else 1)
    return es.EcoGroup(int(g["index"]), str(g["start"]), str(g["end"]), power, bool(g.get("enabled", True)), int(g["days"]))


async def _ensure_fresh(keys: list[str]) -> None:
    stale = [k for k in keys if k not in state.raw or time.time() - state.read_at.get(k, 0) > CACHE_MAX_AGE]
    if stale:
        trace: list[Exchange] = []
        errors = await _read(stale, es.page_read_steps(), trace)
        if errors:
            raise HTTPException(503, "Could not read the current state before the change: " + "; ".join(errors.values()))


def _build_plan(req: PlanIn) -> es.WritePlan:
    s = es.parse_settings(state.raw["settings"]) if "settings" in state.raw else None
    groups = es.parse_eco_groups(state.raw["eco"]) if "eco" in state.raw else []
    st = req.setting
    try:
        if st == "work_mode":
            return es.plan_work_mode(s.get("work_mode") if s else None, int(req.value))
        if st == "soc_protect":
            return es.plan_soc_protect(s, bool(req.value))
        if st == "ongrid_dod":
            return es.plan_ongrid_dod(s, int(req.value))
        if st == "offgrid_dod":
            cur = None
            if "offgrid_dod" in state.raw and len(state.raw["offgrid_dod"]) == 2:
                cur = 100 - int.from_bytes(state.raw["offgrid_dod"], "big")
            return es.plan_offgrid_dod(cur, int(req.value))
        if st == "export_limit_w":
            return es.plan_export_limit(s, int(req.value))
        if st == "export_limit_enabled":
            return es.plan_export_limit_enabled(s, bool(req.value))
        if st == "shadow_scan":
            return es.plan_shadow_scan(s, bool(req.value))
        if st == "backup_supply":
            return es.plan_backup_supply(s, bool(req.value))
        if st == "battery_activated":
            return es.plan_battery_activated(s, bool(req.value))
        if st == "detection_mode":
            return es.plan_detection_mode(s, int(req.value))
        if st == "overload_reset":
            return es.plan_overload_reset()
        if st == "dred":
            dred = int.from_bytes(state.raw["dred"], "big") if len(state.raw.get("dred", b"")) == 2 else None
            return es.plan_dred(dred, bool(req.value))
        if st == "safety_country":
            if (req.unlock or "") != safety.UNLOCK_PHRASE or (req.confirm or "") != safety.COUNTRY_PHRASE:
                raise HTTPException(403, "Changing the safety country needs the safety unlock and its own confirmation.")
            cur = es.parse_device_info(state.raw["device_info"]).safety_country_code if "device_info" in state.raw else None
            return safety.plan_safety_country(cur, int(req.value))
        if st.startswith("safety:"):
            if (req.unlock or "") != safety.UNLOCK_PHRASE:
                raise HTTPException(403, "Safety editing is locked. Unlock it before changing a protection parameter.")
            reg = int(st.split(":", 1)[1], 16)
            return safety.plan_safety(reg, req.value)
        if st == "eco_schedule":
            return es.plan_eco_schedule(groups, [_group_from(g) for g in (req.groups or [])])
        if st == "eco_group":
            return es.plan_eco_group(groups, _group_from(req.group or {}))
        if st == "eco_switch":
            g = req.group or {}
            return es.plan_eco_switch(groups, int(g["index"]), bool(g["enabled"]))
    except (KeyError, TypeError, ValueError) as e:
        raise HTTPException(400, f"Invalid value: {e}") from e
    raise HTTPException(400, f"Unknown or non-writable setting: {st}")


@app.post("/api/prepare")
async def prepare(req: PlanIn) -> dict:
    """Prepare a change: return the frames that would be sent, to be confirmed."""
    state.get_client()
    if req.setting.startswith("safety:"):
        # the safety block must already have been read via "Read protection parameters"
        reg = int(req.setting.split(":", 1)[1], 16)
        block = next((f"safety_{k}" for k, start, count in safety_cat.BLOCKS if start <= reg < start + count), None)
        if block not in state.raw:
            raise HTTPException(400, "Read the protection parameters first.")
    elif req.setting == "safety_country":
        await _ensure_fresh(["device_info"])
    elif req.setting == "dred":
        if "dred" not in state.raw:
            raise HTTPException(400, "Read from the inverter first.")
    else:
        needed = ["settings", "eco"] if req.setting.startswith("eco") else ["settings"]
        if req.setting == "offgrid_dod":
            needed = ["offgrid_dod"]
        await _ensure_fresh(needed)
    plan = _build_plan(req)
    frames = []
    for step in plan.steps:
        try:
            frames.append(asdict(dry_run_exchange(step.request, step.description)))
        except WriteNotAllowed as e:
            raise HTTPException(403, f"Command blocked: {e}") from e
    now = time.time()
    state.plans = {k: v for k, v in state.plans.items() if now - v[0] < PLAN_TTL}
    plan_id = uuid.uuid4().hex
    state.plans[plan_id] = (now, plan)
    return {
        "id": plan_id,
        "setting": plan.setting,
        "label": plan.label,
        "before": plan.before,
        "after": plan.after,
        "warning": plan.warning,
        "frames": frames,
        "writes_enabled": WRITES_ENABLED,
    }


class ExecuteIn(BaseModel):
    id: str
    dry_run: bool = True


@app.post("/api/execute")
async def execute(req: ExecuteIn) -> dict:
    entry = state.plans.pop(req.id, None)
    if not entry or time.time() - entry[0] > PLAN_TTL:
        raise HTTPException(410, "Change expired: prepare it again.")
    plan = entry[1]
    dry = req.dry_run or not WRITES_ENABLED
    trace: list[Exchange] = []
    outcome = "ok"
    message = ""
    if dry:
        trace = [dry_run_exchange(s.request, s.description) for s in plan.steps]
        outcome = "dry run"
        message = (
            "Dry run: no command sent." if WRITES_ENABLED else
            "Writes are disabled (WRITES_ENABLED=false): no command sent."
        )
    else:
        client = state.get_client()
        for step in plan.steps:
            try:
                resp = await client.request(step.request, step.description, trace)
            except (InverterUnreachable, p.ProtocolError, WriteNotAllowed) as e:
                outcome = "error"
                message = str(e)
                break
            acked = resp.is_ack if isinstance(resp, p.Aa55Response) else True
            if step.must_ack and not acked:
                outcome = "rejected"
                message = f"The inverter did not acknowledge '{step.description}' (reply {resp.data.hex(' ').upper()})."
                break
    reread: Any = None
    if not dry and plan.verify:
        await asyncio.sleep(0.5)
        for k in plan.verify:
            state.read_at.pop(k, None)
        verify_trace: list[Exchange] = []
        errors = await _read(plan.verify, es.page_read_steps() + safety.block_read_steps(), verify_trace)
        trace.extend(verify_trace)
        view = _view()
        reread = _extract(plan.setting, view)
        if isinstance(plan.after, list) and isinstance(reread, list):
            wanted = {g["index"] for g in plan.after}
            reread = [g for g in reread if g["index"] in wanted]
        if errors:
            message = (message + " " if message else "") + "Read-back failed: " + "; ".join(errors.values())
            if outcome == "ok":
                outcome = "not verified"
        elif outcome == "ok" and not _matches(plan, reread):
            outcome = "not applied"
            message = "The inverter acknowledged the command but the value read back differs from the requested one."
    frames = _exchanges(trace)
    store.log_change(plan.setting, plan.label, plan.before, plan.after, reread, outcome, dry, frames)
    return {"outcome": outcome, "message": message, "reread": reread, "exchanges": frames, "data": _view()}


def _extract(setting: str, view: dict) -> Any:
    if setting == "eco_schedule":
        return view.get("eco")
    if setting.startswith("eco_group_"):
        idx = int(setting.split("_")[2]) - 1
        groups = view.get("eco") or []
        g = next((x for x in groups if x["index"] == idx), None)
        if g and setting.endswith("_switch"):
            return "enabled" if g["enabled"] else "disabled"
        return g
    if setting == "safety_country":
        if "device_info" not in state.raw:
            return None
        info = es.parse_device_info(state.raw["device_info"])
        return f"{info.safety_country} (code {info.safety_country_code})"
    if setting.startswith("safety:"):
        reg = int(setting.split(":", 1)[1], 16)
        blocks = {k: v for k, v in state.raw.items() if k.startswith("safety_")}
        return safety.reread_value(reg, blocks)
    for fields in view.get("settings", {}).values():
        for f in fields:
            if f["key"] == setting:
                return f["value"]
    return None


def _matches(plan: es.WritePlan, reread: Any) -> bool:
    keys = ("start", "end", "power", "enabled", "days")
    if isinstance(plan.after, list) and isinstance(reread, list):
        by_index = {g["index"]: g for g in reread}
        return all(
            g["index"] in by_index and all(g[k] == by_index[g["index"]][k] for k in keys) for g in plan.after
        )
    if isinstance(plan.after, dict) and isinstance(reread, dict):
        keys = ("start", "end", "power", "enabled", "days")
        return all(plan.after.get(k) == reread.get(k) for k in keys)
    return plan.after == reread


@app.get("/api/changes")
async def changes() -> dict:
    return {"changes": store.list_changes()}


@app.exception_handler(InverterUnreachable)
async def unreachable_handler(_: Request, exc: InverterUnreachable) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(exc)})


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------

class _RevalidatedStatic(StaticFiles):
    """Static files the browser must revalidate (ETag) on every load, so a redeploy is seen at once."""

    async def get_response(self, path, scope):  # noqa: ANN001
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/static", _RevalidatedStatic(directory=STATIC), name="static")

# Version tag of the static files, added to their URLs in index.html: a new build gets new URLs,
# so no browser can keep using an old app.js or style.css with a new page.
ASSET_VERSION = hashlib.sha256(
    b"".join(f.read_bytes() for f in sorted(STATIC.iterdir()) if f.is_file())
).hexdigest()[:12]


@app.get("/")
async def index() -> HTMLResponse:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    html = re.sub(r'(/static/[\w.-]+\.(?:js|css))"', rf'\1?v={ASSET_VERSION}"', html)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})
