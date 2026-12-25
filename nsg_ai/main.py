"""
NSG AI Platform — FastAPI Application  v2.0

Three parallel simulation paths coexist here:

  ┌─ NS-3 PATH (static REM heatmap) ───────────────────────────────────────────┐
  │  POST /ai/modify       LLM generates/modifies NSGSimulationConfig          │
  │  POST /run-simulation  ns3_bridge runs ns3-dev-rem-gen, returns .npy path  │
  │  GET  /schema          JSON schema for the frontend form builder            │
  └────────────────────────────────────────────────────────────────────────────┘

  ┌─ LIVE TRAFFIC PATH (analytical estimator, no subprocess) ──────────────────┐
  │  WS   /ws/live-traffic  streams {time, eMBB, uRLLC, mMTC, voice} frames    │
  │       every settings.report_interval_ms via ns3_bridge.                    │
  │       estimate_live_throughput() — see that function's docstring for the   │
  │       "why not the legacy NS-3 engine" rationale.                          │
  └────────────────────────────────────────────────────────────────────────────┘

  ┌─ LIVE METRICS PATH (InfluxDB analytics engine — legacy/unused) ────────────┐
  │  GET  /live-metrics    InfluxDB KPI query (live analytics stream)          │
  │  POST /generate-report LLM executive summary of simulation metrics         │
  │  GET  /engine-status   Analytics engine health check                       │
  │  POST /stop            Stop the running simulation                         │
  └────────────────────────────────────────────────────────────────────────────┘

  POST /reset   Reinitialise the LLM agent
  GET  /health  Liveness probe
"""
from __future__ import annotations

import asyncio
import datetime
import io
import json
import logging
import math
import os
import traceback
import threading
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import requests
from openai import APIError
from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, JSONResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from pydantic import BaseModel, ValidationError

import ns3_bridge
import store
import topology
import partition_advice
import partition_run
import partition_live
import partition_pool
from llm_agent import NSGAgent, decide_xapp_actions, AIUnavailableError, ai_configured
from ric_session import RicSessionManager
from nsoran_live import (run_live_proxy, run_live_traffic,
                         run_batch_simulation, summarise_batch_frames)
from campaign import (CampaignSpec, campaign_history, campaign_verdict, diff_configs,
                      diff_campaigns, evaluate, expand, horizon_violations,
                      partition_groups_of, known_partition_groups_of)
from engine_pool import pool
import auth as auth_mod
from auth import (Principal, current_principal, require_user, require_admin,
                  auth_required, require_ws)
from schema import (NSGSimulationConfig, WallMaterial, BuildingType,
                    PropagationScenario, QOS_5QI_CATALOGUE)
from engine_envelope import (clamp_gnb, clamp_ue, clamp_bw_mhz, clamp_freq_mhz,
                             ue_alloc, UE_PER_CELL_MAX, config_bw_mhz,
                             config_numerology, GNB_MIN, GNB_MAX, UE_MIN,
                             UE_MAX, UE_PER_CELL_MIN,
                             BW_MHZ_MIN, BW_MHZ_MAX, MIN_CELL_SEPARATION_M,
                             max_ue_per_cell_for_bw)
from xapp_template import XAPP_CONNECTOR_TEMPLATE, XAPP_CONNECTOR_REAL_TEMPLATE


# ═══════════════════════════════════════════════════════════════════════════════
# APPLICATION LIFECYCLE
# ═══════════════════════════════════════════════════════════════════════════════

logger = logging.getLogger(__name__)

_agent: NSGAgent | None = None

# Registry of active RIC test sessions (browser + external xApps share one sim).
ric_manager = RicSessionManager()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _agent
    _agent = NSGAgent()
    _hydrate_runs_from_disk()
    _hydrate_campaigns_from_disk()
    yield
    _agent = None


app = FastAPI(
    title="NSG AI Platform",
    version="2.0.0",
    description="AI-driven NS-3 Network Simulation API",
    lifespan=lifespan,
)


# Central API error handling. Keep FastAPI's existing "detail" contract.
_API_ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
    502: "upstream_error",
    503: "service_unavailable",
    504: "gateway_timeout",
}

_PUBLIC_SERVER_ERRORS = {
    500: "Internal server error.",
    502: "Upstream service failed.",
    503: "Service temporarily unavailable.",
    504: "Upstream service timed out.",
}


@app.exception_handler(StarletteHTTPException)
async def api_http_exception(request: Request, exc: StarletteHTTPException):
    status = exc.status_code
    if status >= 500:
        logger.warning(
            "HTTP %s on %s %s: %s",
            status, request.method, request.url.path, exc.detail
        )
    detail = (
        _PUBLIC_SERVER_ERRORS.get(status, "Server error.")
        if status >= 500 else exc.detail
    )
    return JSONResponse(
        status_code=status,
        content={
            "detail": detail,
            "code": _API_ERROR_CODES.get(status, f"http_{status}"),
        },
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def api_validation_exception(request: Request, exc: RequestValidationError):
    errors = [
        {k: v for k, v in error.items() if k not in ("input", "ctx")}
        for error in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content={"detail": errors, "code": "validation_error"},
    )


@app.exception_handler(Exception)
async def api_unhandled_exception(request: Request, exc: Exception):
    logger.error(
        "Unhandled API error on %s %s",
        request.method, request.url.path,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error.", "code": "internal_error"},
    )


# Explicit origins, not "*". The wildcard is invalid together with
# allow_credentials (the browser rejects the pair), and once auth ships the
# frontend sends an Authorization header, which is a credentialed request. The
# list comes from NSG_CORS_ORIGINS (comma-separated) and defaults to the local
# dev frontend.
_cors_origins = [o.strip() for o in os.environ.get(
    "NSG_CORS_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000").split(",")
    if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ═══════════════════════════════════════════════════════════════════════════════
# REQUEST / RESPONSE MODELS
# ═══════════════════════════════════════════════════════════════════════════════

class ModifyConfigRequest(BaseModel):
    """
    Body for POST /ai/modify.

    current_config:  The current NSGSimulationConfig serialised as JSON.
                     Pass {} to have the LLM generate a fresh configuration.
    prompt:          Natural-language modification request.
    history:         Optional prior conversation turns for multi-turn UX.
                     Each entry: {"role": "user"|"assistant", "content": "..."}.
                     Assistant turns should carry the previously returned config
                     as a JSON string so the model retains context.
    """
    current_config: dict[str, Any] = {}
    prompt: str
    history: list[dict[str, str]] = []


class RemPoint(BaseModel):
    """One sampled point from the NS-3 Radio Environment Map (REM)."""
    x: float
    y: float
    rsrp: float


class SimulationRunResult(BaseModel):
    """Response from POST /run-simulation."""
    status: str
    rem_hash: str
    config_path: str
    output_npy: str
    stdout: str
    heatmap: list[RemPoint] = []


class ReportMetrics(BaseModel):
    """Body for POST /generate-report."""
    tput: float
    power: float
    prb: float
    qos: float


# ═══════════════════════════════════════════════════════════════════════════════
# NS-3 PATH ENDPOINTS
# ═══════════════════════════════════════════════════════════════════════════════

# ── Per-user data ownership ──────────────────────────────────────────────────
# Runs, campaigns and scenarios carry an owner_id. Work is stamped with its
# creator, and listings show a user only their own — except an admin, who sees
# everything. When enforcement is OFF the whole thing is transparent: owner_id is
# whatever the (possibly anonymous) caller is, and nothing is filtered, which is
# exactly today's single-tenant behaviour.

def _owner_id(principal: "Principal") -> str | None:
    """Who owns work this caller creates. None when anonymous."""
    return principal.user_id


def _may_see(principal: "Principal", owner_id: str | None,
             include_others: bool = False) -> bool:
    """Ownership visibility for reads.

    Your own row is always visible. Un-owned rows (owner_id None) predate
    authentication and belong to nobody, so an admin sees them and a normal user
    does not. Rows owned by SOMEONE ELSE are visible only to an admin who asked
    for them — `include_others`.

    That last clause is the point: an admin who can see everything by default
    gets a list where their own three campaigns sit among a dozen of other
    people's with nothing to tell them apart. Oversight is still available, it
    is just requested rather than imposed.
    """
    if not auth_required():
        return True
    if owner_id is not None and owner_id == principal.user_id:
        return True
    if not principal.is_admin:
        return False
    return owner_id is None or include_others


# ═══════════════════════════════════════════════════════════════════════════════
# AUTHENTICATION — local login backed by this box's Postgres (see auth.py)
# ═══════════════════════════════════════════════════════════════════════════════

class RegisterRequest(BaseModel):
    username: str
    password: str


class LoginRequest(BaseModel):
    username: str
    password: str


def _public_user(u: dict) -> dict:
    return {"id": u["id"], "username": u["username"], "role": u["role"],
            "disabled": u.get("disabled", False)}


@app.post("/auth/register")
def auth_register(body: RegisterRequest,
                  principal: Principal = Depends(current_principal)) -> dict:
    """Create a login.

    Bootstrap rule: the FIRST user on an empty table becomes the admin, with no
    credential required — a fresh deployment has no one to authorise it. After
    that, only an admin may create users, so registration is not an open door.
    With enforcement off and users already present, an anonymous caller is still
    refused here: creating accounts is the one thing that stays admin-only
    regardless, or the switch would be meaningless.
    """
    username = (body.username or "").strip()
    if not username or len(username) > 64:
        raise HTTPException(status_code=422, detail="username must be 1-64 chars")
    if len(body.password or "") < 8:
        raise HTTPException(status_code=422, detail="password must be at least 8 chars")

    first_user = store.user_count() == 0
    if not first_user:
        if principal.anonymous or not principal.is_admin:
            raise HTTPException(status_code=403,
                                detail="only an administrator may create users")
    if store.get_user_by_username(username):
        raise HTTPException(status_code=409, detail="username already taken")

    role = "admin" if first_user else "user"
    user = store.create_user(uuid.uuid4().hex[:16], username,
                             auth_mod.hash_password(body.password), role)
    logger.info("user created: %s (role=%s, bootstrap=%s)", username, role, first_user)
    return _public_user(user)


@app.post("/auth/login")
def auth_login(body: LoginRequest) -> dict:
    """Exchange username + password for a bearer token.

    One message for both a missing user and a wrong password, so the endpoint
    does not confirm which usernames exist.
    """
    user = store.get_user_by_username((body.username or "").strip())
    if (user is None or user.get("disabled")
            or not auth_mod.verify_password(body.password or "", user["password_hash"])):
        raise HTTPException(status_code=401, detail="invalid username or password")
    store.touch_last_login(user["id"])
    token = auth_mod.create_token(user["id"], user["username"], user["role"])
    return {"access_token": token, "token_type": "bearer",
            "user": _public_user(user)}


@app.get("/auth/me")
def auth_me(principal: Principal = Depends(current_principal)) -> dict:
    """Who the caller is. Anonymous is a valid answer, not a 401 — the frontend
    uses it to decide whether to show a login form, and it reports whether this
    deployment enforces auth at all."""
    # `bootstrap` lets the login screen ask for a first admin instead of a
    # password nobody has yet — the register endpoint allows exactly one
    # anonymous creation while the table is empty.
    return {"authenticated": not principal.anonymous,
            "enforced": auth_required(),
            "bootstrap": store.user_count() == 0,
            "username": principal.username, "role": principal.role,
            "user_id": principal.user_id}


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


@app.post("/auth/password")
def auth_change_own_password(body: ChangePasswordRequest,
                             principal: Principal = Depends(require_user)) -> dict:
    """Change your OWN password, proving it with the current one.

    The current password is the only verification asked for, and that is
    deliberate. Anything else a reset flow might check — an email address, a
    username, a phone number — is not secret, so accepting it would let anyone
    who knows those facts take the account. A user who has forgotten their
    password cannot prove anything here; on an appliance with no signup and often
    no outbound mail, that case is an administrator's job (/auth/users/{id}/
    password, or tools/nsg_user.py on the box).
    """
    if principal.anonymous:
        raise HTTPException(status_code=401, detail="authentication required")
    if len(body.new_password or "") < 8:
        raise HTTPException(status_code=422,
                            detail="new password must be at least 8 chars")
    user = store.get_user(principal.user_id or "")
    if user is None:
        raise HTTPException(status_code=404, detail="no such user")
    if not auth_mod.verify_password(body.current_password or "",
                                    user["password_hash"]):
        raise HTTPException(status_code=403, detail="current password is wrong")
    if body.current_password == body.new_password:
        raise HTTPException(status_code=422,
                            detail="the new password must differ from the current one")
    store.set_user_password(user["id"], auth_mod.hash_password(body.new_password))
    return {"ok": True,
            "note": f"other sessions stay valid for up to "
                    f"{auth_mod.TOKEN_TTL_HOURS}h"}


@app.get("/auth/users")
def auth_list_users(principal: Principal = Depends(require_admin)) -> dict:
    return {"users": store.list_users()}


@app.post("/auth/users/{user_id}/disable")
def auth_disable_user(user_id: str,
                      principal: Principal = Depends(require_admin)) -> dict:
    if user_id == principal.user_id:
        raise HTTPException(status_code=400, detail="cannot disable your own account")
    if _last_active_admin(user_id):
        raise HTTPException(status_code=409,
                            detail="this is the last active administrator")
    if not store.set_user_disabled(user_id, True):
        raise HTTPException(status_code=404, detail="no such user")
    return {"ok": True}


class SetRoleRequest(BaseModel):
    role: str


class SetPasswordRequest(BaseModel):
    password: str


class SetUsernameRequest(BaseModel):
    username: str


def _last_active_admin(user_id: str) -> bool:
    """Would acting on this user leave the platform with no administrator?

    Guarded on every path that can remove admin access, because there is no
    self-service signup: an appliance with no active admin cannot grant anyone
    access again except through tools/nsg_user.py on the box itself.
    """
    admins = [u for u in store.list_users()
              if u["role"] == "admin" and not u["disabled"]]
    return len(admins) <= 1 and any(u["id"] == user_id for u in admins)


@app.post("/auth/users/{user_id}/role")
def auth_set_role(user_id: str, body: SetRoleRequest,
                  principal: Principal = Depends(require_admin)) -> dict:
    if body.role not in ("admin", "user"):
        raise HTTPException(status_code=422, detail="role must be 'admin' or 'user'")
    if body.role != "admin" and _last_active_admin(user_id):
        raise HTTPException(status_code=409,
                            detail="this is the last active administrator")
    if not store.set_user_role(user_id, body.role):
        raise HTTPException(status_code=404, detail="no such user")
    return {"ok": True, "role": body.role}


@app.post("/auth/users/{user_id}/password")
def auth_set_password(user_id: str, body: SetPasswordRequest,
                      principal: Principal = Depends(require_admin)) -> dict:
    """An administrator sets someone's password — the only reset path, since
    there is no email to send a link to on an on-prem appliance."""
    if len(body.password or "") < 8:
        raise HTTPException(status_code=422,
                            detail="password must be at least 8 chars")
    if not store.set_user_password(user_id, auth_mod.hash_password(body.password)):
        raise HTTPException(status_code=404, detail="no such user")
    # Existing tokens stay valid until they expire; say so rather than implying
    # the change cuts off an active session.
    return {"ok": True,
            "note": f"existing sessions remain valid for up to "
                    f"{auth_mod.TOKEN_TTL_HOURS}h"}


@app.post("/auth/users/{user_id}/username")
def auth_set_username(user_id: str, body: SetUsernameRequest,
                      principal: Principal = Depends(require_admin)) -> dict:
    """Rename a login.

    Renaming is safe for the person's work: every owned table keys on
    `owner_id`, so the name is a label and nothing follows it. A token already
    issued carries the OLD name in `preferred_username` until it expires, which
    is why the reply says so instead of pretending the change is instant.

    The same validation as registration, deliberately: a name that could not be
    created should not be reachable by renaming into it either.
    """
    username = (body.username or "").strip()
    if not username or len(username) > 64:
        raise HTTPException(status_code=422, detail="username must be 1-64 chars")
    existing = store.get_user_by_username(username)
    if existing and existing["id"] != user_id:
        raise HTTPException(status_code=409, detail="username already taken")
    if existing:
        return {"ok": True, "username": username, "note": "unchanged"}
    before = store.get_user(user_id)
    if not store.set_user_username(user_id, username):
        raise HTTPException(status_code=404, detail="no such user")
    logger.info("user renamed: %s -> %s",
                (before or {}).get("username", user_id), username)
    return {"ok": True, "username": username,
            "note": f"existing sessions keep the old name for up to "
                    f"{auth_mod.TOKEN_TTL_HOURS}h"}


@app.delete("/auth/users/{user_id}")
def auth_delete_user(user_id: str,
                     principal: Principal = Depends(require_admin)) -> dict:
    if user_id == principal.user_id:
        raise HTTPException(status_code=400, detail="cannot delete your own account")
    if _last_active_admin(user_id):
        raise HTTPException(status_code=409,
                            detail="this is the last active administrator")
    if not store.delete_user(user_id):
        raise HTTPException(status_code=404, detail="no such user")
    return {"ok": True}


@app.post("/auth/users/{user_id}/enable")
def auth_enable_user(user_id: str,
                     principal: Principal = Depends(require_admin)) -> dict:
    if not store.set_user_disabled(user_id, False):
        raise HTTPException(status_code=404, detail="no such user")
    return {"ok": True}


def _close_ai_turn(config: NSGSimulationConfig, principal: "Principal | None",
                   run_id: str | None = None) -> None:
    """Attribute a run to the prompt that produced its config, if there is one.

    Done by INFERENCE — the caller's newest turn that nothing has been attributed
    to, within the hour — so the data accumulates without the UI having to
    cooperate, which is the difference between a dataset and an intention. Every
    row linked this way is stamped `outcome_source="inferred"`, because a guess
    recorded as a fact is worse than no row.

    The outcome is read from the DIFF rather than asserted: identical config means
    the user accepted what the AI built, any difference means they corrected it.
    That distinction is the whole training signal.
    """
    try:
        turn = store.latest_pending_ai_interaction(
            _owner_id(principal) if principal else None)
        if not turn:
            return
        final = config.model_dump(mode="json")
        delta = diff_configs(turn.get("ai_config"), final)
        turn.update({
            "final_config": final,
            "config_diff": delta,
            "outcome": "accepted" if delta.get("total") == 0 else "edited",
            "outcome_source": "inferred",
            "run_id": run_id,
        })
        store.save_ai_interaction(turn)
    except Exception:  # noqa: BLE001
        logger.exception("could not close the AI interaction")


def _record_ai_turn(prompt: str, cfg: NSGSimulationConfig,
                    principal: "Principal | None") -> str | None:
    """Write down what the generator was asked and what it produced.

    A correction is the only signal that says where the model is wrong, and none
    of them were being kept. Recorded at ANSWER time with `outcome: "pending"`,
    because what the user does next — keep it, edit it, throw it away — is the
    label, and it does not exist yet.

    Never allowed to fail the request it observes: a generator that stops working
    because its telemetry broke is a worse product than one that loses a row.
    """
    try:
        iid = uuid.uuid4().hex[:12]
        store.save_ai_interaction({
            "id": iid,
            "created_at": _now_iso(),
            "owner_id": _owner_id(principal) if principal else None,
            "model": getattr(_agent, "model_name", None) or os.environ.get("NSG_LLM_MODEL"),
            "prompt": prompt,
            "ai_config": cfg.model_dump(mode="json"),
            "outcome": "pending",
        })
        return iid
    except Exception:  # noqa: BLE001
        logger.exception("could not record the AI interaction")
        return None


@app.post("/ai/modify", response_model=NSGSimulationConfig, dependencies=[Depends(require_user)])
def ai_modify(request: ModifyConfigRequest, response: Response,
              principal: Principal = Depends(require_user)) -> NSGSimulationConfig:
    """
    Apply a natural-language modification to the current simulation configuration.

    The LLM uses structured output (tool-calling) to guarantee a valid
    NSGSimulationConfig is returned — no regex extraction, no YAML merging.

    Typical call cycle:
      1. Frontend sends {} on first load → LLM generates a starter config.
      2. User edits → frontend sends the full current config + the change request.
      3. Backend returns the updated config → frontend re-renders the topology.
      4. When happy, user calls POST /run-simulation with the final config.
    """
    try:
        cfg = _agent.modify_configuration(
            current_config=request.current_config,
            user_prompt=request.prompt,
            history=request.history or None,
        )
        # In a HEADER, not the body: the response model is the config itself and
        # a caller that ignores this keeps working exactly as before.
        iid = _record_ai_turn(request.prompt, cfg, principal)
        if iid:
            response.headers["X-NSG-Interaction"] = iid
        return cfg
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "LLM returned a config that failed schema validation.",
                "errors": json.loads(exc.json()),
            },
        )
    except (AIUnavailableError, APIError):
        logger.warning("AI service unavailable", exc_info=True)
        raise HTTPException(status_code=503, detail="AI service unavailable")
    except Exception:
        logger.exception("AI configuration failed")
        raise HTTPException(status_code=500, detail="AI request failed")


@app.post("/ai/interactions/{interaction_id}/outcome")
def ai_interaction_outcome(interaction_id: str, config: NSGSimulationConfig | None = None,
                           outcome: str = "edited",
                           principal: Principal = Depends(require_user)) -> dict:
    """Say explicitly what happened to a generated config.

    The run hook infers this well enough for the common path, but inference cannot
    see the case that matters most: a config the user looked at and THREW AWAY.
    That never reaches a run, so without this it is invisible — and "the AI
    produced something nobody would run" is the strongest correction there is.
    """
    turn = store.get_ai_interaction(interaction_id)
    if turn is None:
        raise HTTPException(status_code=404, detail="interaction not found")
    if not _may_see(principal, turn.get("owner_id")):
        raise HTTPException(status_code=404, detail="interaction not found")
    if outcome not in ("accepted", "edited", "discarded"):
        raise HTTPException(status_code=422, detail="outcome must be accepted|edited|discarded")
    final = config.model_dump(mode="json") if config else None
    turn.update({
        "final_config": final,
        "config_diff": diff_configs(turn.get("ai_config"), final) if final else None,
        "outcome": outcome,
        "outcome_source": "explicit",
    })
    store.save_ai_interaction(turn)
    return {"id": interaction_id, "outcome": outcome, "outcome_source": "explicit"}


# A failed run says one of two completely different things, and lumping them
# together would poison the dataset in the direction that matters most.
_BENCH_FAILURES = ("error", "busy", "timeout", "engine-closed", "stopped", "interrupted")
_CONFIG_VERDICTS = ("crashed", "partial", "no_data", "truncated", "wall-capped")


def _label_quality(run: dict) -> str:
    """Does this run's outcome say something about the CONFIG, or about the bench?

    A config that crashed the engine is the most clearly labelled row in the
    table — "this does not work" is exactly what the envelope rules were
    hand-derived from. A run that failed because the engine was unreachable says
    NOTHING about the config, and filing it as a negative example teaches the
    generator that a perfectly good scenario is bad.

    The real case that prompted this: an interaction came back `run_status=error`
    and the error was `live engine unreachable at 127.0.0.1:8091` — the WSL distro
    had suspended. Same distinction target_search needed for "busy".
    """
    status = (run or {}).get("status")
    if status == "ok":
        return "ok"
    if status in _BENCH_FAILURES:
        return "bench_failure"
    if status in _CONFIG_VERDICTS:
        return "config_verdict"
    return "unknown"


@app.get("/ai/interactions")
def ai_interactions(limit: int = 200, mine: bool = True,
                    run_status: str | None = None,
                    principal: Principal = Depends(require_user)) -> dict:
    """The generator's own record: what it was asked, what it built, what was kept.

    Read this before training anything on it. `corrected_fields` is the point of
    the whole table — the fields a user keeps having to fix are a prompt problem
    today, long before there is enough data to be a fine-tuning problem.
    """
    rows = store.load_ai_interactions(
        limit=limit, owner_id=_owner_id(principal) if mine else None)

    # WHAT THE KEPT CONFIG ACTUALLY DID. A correction that produced a scenario the
    # engine could not run is not a bad row — it is the most clearly labelled row
    # in the table, "this config does not work" — but it has to be DISTINGUISHABLE
    # from a correction that produced a healthy run, or the two average into
    # nothing. The join was already possible (`run_id`) and nobody was making it,
    # which meant "my random experiments will pollute the data" was a fear with no
    # way to act on it. Now it is a filter.
    for r in rows:
        rid = r.get("run_id")
        if not rid:
            r["run_status"] = None
            r["label_quality"] = "not_run"
            continue
        rec = _SIM_RUNS.get(rid) or store.load_run(rid) or {}
        r["run_status"] = rec.get("status")
        summ = rec.get("summary") or {}
        r["run_dl_mbps_mean"] = summ.get("dl_mbps_mean")
        r["run_sim_span_s"] = summ.get("sim_span_s")
        r["label_quality"] = _label_quality(rec)

    by_run_status: dict[str, int] = {}
    by_label_quality: dict[str, int] = {}
    for r in rows:
        by_run_status[r.get("run_status") or "not run"] = (
            by_run_status.get(r.get("run_status") or "not run", 0) + 1)
        lq = r.get("label_quality") or "not_run"
        by_label_quality[lq] = by_label_quality.get(lq, 0) + 1

    field_counts: dict[str, int] = {}
    for r in rows:
        for c in ((r.get("config_diff") or {}).get("changed") or []):
            field_counts[c["path"]] = field_counts.get(c["path"], 0) + 1
    by_outcome: dict[str, int] = {}
    for r in rows:
        by_outcome[r.get("outcome") or "pending"] = by_outcome.get(r.get("outcome") or "pending", 0) + 1
    # Only the rows whose config was measured to WORK. This is the subset anyone
    # would train a generator on: prompt -> config -> a run that produced
    # readable DU metrics. The rest are kept, and kept separable.
    usable = [r for r in rows if r.get("run_status") == "ok"]
    if run_status:
        # e.g. ?run_status=ok for the training pool, or =crashed for the
        # configs that broke the engine — the envelope's raw material.
        rows = [r for r in rows if (r.get("run_status") or "not run") == run_status]
    return {
        "interactions": rows,
        "count": len(rows),
        "by_outcome": by_outcome,
        # "ok" is the trainable pool; "crashed"/"partial"/"no_data" are the
        # negative examples the envelope rules were hand-derived from.
        "by_run_status": by_run_status,
        # ok            -> the positive pool
        # config_verdict-> the NEGATIVE pool, and the envelope's raw material
        # bench_failure -> says nothing about the config; exclude from BOTH
        # not_run       -> no label yet
        "by_label_quality": by_label_quality,
        "usable_for_training": len(usable),
        "usable_as_negatives": sum(
            1 for r in rows if r.get("label_quality") == "config_verdict"),
        "unlabelled_bench_failures": sum(
            1 for r in rows if r.get("label_quality") == "bench_failure"),
        "corrected_fields": sorted(field_counts.items(), key=lambda kv: -kv[1])[:30],
    }


@app.post("/run-simulation", response_model=SimulationRunResult, dependencies=[Depends(require_user)])
def run_simulation(config: NSGSimulationConfig) -> dict:
    """
    Translate an NSGSimulationConfig to NS-3 JSON and run ns3-dev-rem-gen.

    This route is a regular `def` — FastAPI runs it in a thread pool
    automatically, so it will not block the event loop.

    Output: a NumPy array at /tmp/remPoints.npy with shape (N, 4):
      columns → [x_m, y_m, z_m, RSRP_dBm]
    This array is parsed and returned inline as `heatmap`: [{x, y, rsrp}, ...]
    so the frontend doesn't need filesystem access. Empty list if the binary
    produced no REM output.

    Production upgrade path:
      For simulations longer than ~30 s, offload to a Celery task and return
      a job ID here. Add GET /simulation-status/{job_id} for polling.
    """
    try:
        return ns3_bridge.run_simulation(config)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"NS-3 binary not reachable: {exc}",
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# Scenario translation lives in scenario_params.py (shared with the RL training kit).
from scenario_params import (  # noqa: F401  re-exported
    _layout_spread, _clamp, _SCEN_CENTER, _SCEN_MIN, _SCEN_MAX, _scene_centroid,
    _apply_offset, _to_scenario, _MIN_BS_HUB_M, _HUB_SHIFTS, _clear_hub_centroid,
    _UE_RATE_MIN, _UE_RATE_MAX, _ue_alloc, _CALL_MIN_S, _CALL_MAX_S, _CALL_PERIOD_S,
    _MAX_SVCS_PER_UE, _UE_SPEED_MIN, _UE_SPEED_MAX, _ue_speed_specs, _MAX_WP_PER_UE,
    _UE_Z_MIN, _UE_Z_MAX, _ue_waypoint_specs, _path_seconds, _ERROR_MODEL,
    _BEAMFORMING, _gnb_antenna_specs, _gnb_band_specs, _ue_heights, _CALL_DIST,
    _enum_str, _qci_or_default, _slice_policy_spec, _fault_spec, _ue_slice_specs,
    _ue_spread_m, _UE_FORMATION_M, _group_spread_m, _ue_scenario_positions,
    _MIN_UE_BS_M, _separate_ues, _rebalance_ue_cells, _fmt_positions, _WALL_CODE,
    _BLD_TYPE_CODE, _PROP_SCENARIO, _MAX_BUILDINGS, _building_rects, _fmt_buildings,
    _BLD_MARGIN_M, _push_out_of_buildings, _BLD_TOUCH_M, _placement_ok,
    _ensure_outdoor, _SLEEP_DEPTH, _SLEEP_WAKE_MS, _sleep_params, _first_not_none,
    nsoran_params,
)


def _nsoran_snapshot(run_url: str) -> dict | None:
    """What the engine has of the current run, or None.

    Only worth returning if it carries the DU metrics a caller reads — a
    snapshot from before the RAN scheduled anything is not a recovery, it is an
    empty result wearing one. A snapshot still `in_flight` is returned anyway:
    the run is going on without us, and partial real numbers beat a 502.
    """
    try:
        r = requests.get(run_url.rsplit("/run", 1)[0] + "/run/snapshot", timeout=20)
        if r.status_code != 200:
            return None
        snap = r.json()
    except (requests.RequestException, ValueError):
        return None
    if "DRB.UEThpDl" not in (snap.get("measurements") or {}):
        return None
    return snap


def _save_batch_run(run_id: str, config: NSGSimulationConfig, payload: dict,
                    kpm: dict, started_at: str, owner_id: str | None,
                    finished: bool) -> None:
    """Write a batch run into the same `runs` table the live path uses.

    A batch run used to exist ONLY as its HTTP response. Nothing wrote it down,
    so closing the tab lost it — which was a shrug at ninety seconds and is not
    at four hours. It goes in `summary` whole: a batch result is an AGGREGATE
    (one measurements dict over the run), not a frame series, so there is nothing
    to put in `frames` and `n_frames` stays 0. `kind` is what lets the listing
    tell the two apart without loading every run.
    """
    try:
        store.save_run({
            "id": run_id,
            "kind": "batch",
            "owner_id": owner_id,
            "started_at": started_at,
            "finished_at": _now_iso() if finished else None,
            "config": config.model_dump(mode="json"),
            "requested": {k: payload.get(k)
                          for k in ("n_gnb", "n_ue", "freq_hz", "bw_hz",
                                    "kpm_collect_s", "sim_time")},
            "status": kpm.get("status") or ("running" if not finished else "unknown"),
            "error": kpm.get("error"),
            "n_frames": 0,
            "summary": kpm,
            "status_lines": [],
            "frames": [],
        })
    except Exception:  # noqa: BLE001 — persistence must never fail the run
        logger.exception("could not persist batch run %s", run_id)

    # ALSO in the in-memory index, because /sim/runs lists that rather than the
    # database. Writing only to Postgres made a batch run invisible until the
    # next restart hydrated it — present, listed, and only after a reboot, which
    # is worse than either one consistently.
    rec = _SIM_RUNS.setdefault(run_id, {
        "id": run_id, "kind": "batch", "started_at": started_at,
        "config_name": config.name, "owner_id": owner_id,
        "frames_target": 0, "n_frames": 0,
    })
    rec.update(status=kpm.get("status") or ("running" if not finished else "unknown"),
               error=kpm.get("error"),
               finished_at=_now_iso() if finished else None)


def _batch_run_poller(run_id: str, config: NSGSimulationConfig, payload: dict,
                      url: str, started_at: str, owner_id: str | None,
                      stop: threading.Event) -> None:
    """Persist the engine's snapshot of THIS run while it is still going.

    The engine publishes itself to /run/snapshot; this is what makes that
    durable past the container. Without it a four-hour run is only as safe as
    one process and one /tmp.

    Same backoff as the engine's own snapshot cadence, and for the same reason —
    there is nothing to gain from asking more often than it writes.
    """
    interval = 30.0
    while not stop.wait(interval):
        snap = _nsoran_snapshot(url)
        # ONLY OUR RUN. The engine serves one at a time, but several callers can
        # be waiting on it, and a snapshot that belongs to someone else's run
        # would otherwise be filed under this id.
        if snap and snap.get("run_id") == run_id:
            _save_batch_run(run_id, config, payload, snap, started_at, owner_id,
                            finished=False)
        interval = min(300.0, interval * 1.5)


@app.post("/ric/validate-nsoran")
def ric_validate_nsoran(config: NSGSimulationConfig, sim_time: int = 20,
                        partition_groups: int = 1,
                        principal: Principal = Depends(require_user)) -> dict:
    """
    Run the REAL ns-O-RAN engine — FlexRIC (real near-RT RIC) + ns-3.42 mmWave RAN
    over real E2AP/SCTP, running as a container worker — DRIVEN BY THIS SCENARIO,
    and return its MEASURED 5G KPM (throughput / PRB / SINR). Highest-fidelity
    tier: real 5G stack, not a model.

    Config-driven (Level 1): cell count, UE count, centre frequency, bandwidth and
    spatial scale come from `config`. The engine's fixed 4000x4000 hub-and-ring
    layout can't reproduce exact per-gNB positions / per-slice traffic (that needs
    a C++ rebuild), but the RIC now sees the RIGHT number of cells + UEs at the
    right band and scale — so it validates the shape of the user's design.

    Reached at NSG_NSORAN_URL (default http://localhost:8090; mirrored WSL
    networking). Regular def → threadpool; the run takes ~1 min.
    """
    payload = {"sim_time": sim_time, **nsoran_params(config)}
    url = os.environ.get("NSG_NSORAN_URL", "http://localhost:8090").rstrip("/") + "/run"

    # PARTITIONED: the same scenario as N processes of whole cells, one engine
    # instance each, merged back into one result. Splitting is the only speed
    # lever with real headroom (measured 2.1x end to end at four groups, and the
    # partitions see three simulated seconds for every one the whole run
    # manages), but it is not free — `partition_advice` computes the trade and
    # the panel shows it, so by the time a number arrives here the choice has
    # been made knowingly.
    #
    # The pool is LEASED for the run and dropped afterwards. Leaving instances
    # standing would idle containers, and sizing it per run is what lets a route
    # accept this at all: until now the pool was a shell script run by hand.
    if partition_groups and partition_groups > 1:
        n_gnb = int(payload.get("n_gnb") or 1)
        if n_gnb % partition_groups:
            raise HTTPException(
                status_code=422,
                detail=f"{partition_groups} groups does not divide {n_gnb} cells evenly — "
                       f"a cell is the smallest unit a process can hold")
        run_id = uuid.uuid4().hex[:12]
        payload["run_id"] = run_id
        started_at = _now_iso()
        _close_ai_turn(config, principal, run_id)
        owner_id = _owner_id(principal) if principal else None
        try:
            with partition_pool.leased(partition_groups) as ports:
                merged = partition_run.run_partitioned(payload, partition_groups, ports)
        except ValueError as exc:            # refused, not broken: a bad shape or too few cores
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("partitioned run failed")
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        merged["run_id"] = run_id
        _save_batch_run(run_id, config, payload, merged, started_at, owner_id,
                        finished=True)
        # SAME SHAPE AS THE WHOLE RUN. The un-partitioned path answers
        # {"status", "run_id", "kpm"} and everything downstream reads
        # `result.kpm`; returning the merged result flat made one route hand back
        # two shapes depending on an argument, and a caller that did not know
        # about partitioning would read nothing at all — silently, because the
        # keys are absent rather than wrong.
        return {"status": "ok", "run_id": run_id, "kpm": merged}

    # THE RUN IS WRITTEN DOWN, not just answered. It gets an id before it starts,
    # a poller persists the engine's snapshot of it while it goes, and the final
    # result is stored whichever way it ends — so a closed tab, a restarted
    # backend or a lost connection costs the reference to the run, not the run.
    run_id = uuid.uuid4().hex[:12]
    payload["run_id"] = run_id
    started_at = _now_iso()
    _close_ai_turn(config, principal, run_id)
    owner_id = _owner_id(principal) if principal else None
    stop = threading.Event()
    threading.Thread(target=_batch_run_poller,
                     args=(run_id, config, payload, url, started_at, owner_id, stop),
                     daemon=True).start()
    try:
        # MIRROR THE ENGINE'S OWN BUDGET, do not guess at it. engine_service's
        # `_script_budget` is 40 + 15/gNB + the KPM collection window + 100, and
        # run_scenario retries once when ns-3 hits its startup race — so giving
        # up earlier than twice that abandons a run the engine is still working
        # on, and now also throws away the partial result it would have salvaged
        # on its own timeout. The old constant 560 happened to cover two attempts
        # at 7 gNB and nothing else; `kpm_collect_s` can make one attempt alone
        # longer than that.
        n_gnb = int(payload.get("n_gnb") or 4)
        n_ue = int(payload.get("n_ue") or 4)
        collect = payload.get("kpm_collect_s")
        collect = (max(10, min(14400, int(collect))) if collect
                   else max(10, min(180, n_ue * 8 // 5)))
        budget = 2 * (40 + n_gnb * 15 + collect + 100) + 60
        resp = requests.post(url, json=payload, timeout=budget)
        resp.raise_for_status()
        kpm = resp.json()
        _save_batch_run(run_id, config, payload, kpm, started_at, owner_id,
                        finished=True)
        return {"status": "ok", "run_id": run_id, "kpm": kpm}
    except requests.RequestException as exc:
        # LOSING THE CONNECTION IS NOT LOSING THE RUN. The engine publishes the
        # run to disk as it goes and serves it at /run/snapshot, so before
        # reporting a failure, ask what it actually has. This is the difference
        # between a four-hour run whose POST timed out costing four hours and
        # costing nothing — and it also covers the backend being restarted
        # mid-run, which no timeout of ours can help with.
        snap = _nsoran_snapshot(url)
        if snap and snap.get("run_id") == run_id:
            snap["recovered_from_snapshot"] = True
            snap["recovery_reason"] = str(exc)[:200]
            _save_batch_run(run_id, config, payload, snap, started_at, owner_id,
                            finished=not snap.get("in_flight"))
            return {"status": "ok", "run_id": run_id, "kpm": snap}
        raise HTTPException(status_code=502, detail=f"ns-O-RAN engine unreachable/failed: {exc}")
    finally:
        stop.set()


# ═══════════════════════════════════════════════════════════════════════════════
# PHASE 1 — BATCH SIMULATION RUNS (config → run to completion → full dataset)
# The pivot from RIC-test-only to a full RAN scenario simulator: a run executes
# the scenario headless on the real ns-O-RAN engine, captures the WHOLE per-tick
# per-cell/UE/slice time-series (not just a summary), and stores it as a dataset.
# Runs take minutes, so /sim/run is a background job you poll.
# ═══════════════════════════════════════════════════════════════════════════════

_SIM_RUNS: dict[str, dict] = {}
# Runs and campaigns now persist to Postgres (see store.py). The old
# sim_runs/ and campaigns/ directories are left on disk untouched: they hold
# development-era results, and deleting evidence to tidy a refactor is not a
# trade worth making. Nothing reads them any more.


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


async def _run_fast_tier(config: NSGSimulationConfig, params: dict,
                         frames: int) -> dict:
    """The fast tier as a batch run, shaped like the engine's.

    `tier_b.frames` already emits the shape the live bridge emits, so the
    same `summarise_batch_frames` reads it and a campaign scores the two
    tiers on one axis. What it CANNOT share is the horizon: ns-3 gives
    whatever its wall budget buys, this gives exactly `frames` windows of
    `ind_period_s` each, so the run reports its own span rather than
    inheriting a cap that does not apply to it.
    """
    import tier_b
    from nsoran_live import _rate_of_imsi_map
    demand = {i: m * 1e6 for i, m in _rate_of_imsi_map(config).items()}
    t0 = time.monotonic()
    got = await asyncio.to_thread(tier_b.frames, params, frames,
                                  demand_bps=demand)
    # The keys `_sim_job` reads, all of them. A partial dict here fails with
    # a KeyError deep in the persist step, after the run has already been
    # written as "running" — which is a campaign stuck forever rather than a
    # campaign that failed.
    span = round(got[-1]["sim_t"], 2) if got else 0.0
    # WHICH FAULTS ACTUALLY FIRED. The horizon audit compares
    # `anomalies_configured` against `anomalies_fired`, and a tier that
    # never reports the second is a tier where every run with an anomaly
    # warns that none of them happened — which, until this tier honoured
    # the schedule at all, was true. It is not any more.
    import tier_b as _tb
    fired, seen = [], set()
    for f in got:
        for ev in _tb.faults_firing(params, f["sim_t"], _tb.window_s(params)):
            if ev not in seen:
                seen.add(ev)
                fired.append(f"[NSG-FAULT] {ev} at sim_t={f['sim_t']:g}")

    # Aggregate only Fast-tier telemetry; absent Slow-tier health does not
    # mean that its engine counters have been checked and found clean.
    health: dict[str, dict] = {}
    for f in got:
        for name, info in (f.get("metric_health") or {}).items():
            if not isinstance(info, dict):
                continue
            agg = health.setdefault(name, {
                "dropped": 0, "all_dropped_frames": 0, "caveats": {},
            })
            agg["dropped"] += int(info.get("dropped") or 0)
            agg["all_dropped_frames"] += int(bool(info.get("all_dropped")))
            agg["caveats"].update(info.get("caveats") or {})

    return {
        "status": "done", "error": None, "frames": got, "n_frames": len(got),
        "metric_health": health or None,
        "status_lines": [
            f"fast tier: {len(got)} windows, {span:g} simulated seconds "
            f"in {time.monotonic() - t0:.2f} s wall",
            "no ns-3 process, no engine lock, no wall budget — the horizon "
            "is exactly the frames requested",
        ],
        "fault_events": fired or None, "partitioned": False,
        "wall_s": time.monotonic() - t0, "tier": "fast",
    }


async def _sim_job(run_id: str, config: NSGSimulationConfig, params: dict, frames: int,
                   live_addr: str | None = None, wall_cap_s: float = 900.0,
                   partition_groups: int = 1, tier: str = "slow") -> None:
    """Background worker: run the batch, summarise, persist the dataset.

    `partition_groups` > 1 runs the scenario as that many ns-3 processes of whole
    cells and merges the streams. This is the STREAMING path — the one a
    campaign and the RIC real engine drive — so it leases live bridge addresses
    rather than batch ports, and the merged frames go through the same
    `summarise_batch_frames` as a whole run's.
    """
    try:
        # Progress is published into the run record as it happens, so GET
        # /sim/run/{id} answers "how far along is it" while the run is still going
        # — a campaign otherwise shows a spinner for minutes with no way to tell
        # a working run from a stuck one.
        def _progress(info: dict, _rid: str = run_id) -> None:
            rec = _SIM_RUNS.get(_rid)
            if rec is not None:
                rec["progress"] = info
                rec["n_frames"] = info.get("n_frames", rec.get("n_frames", 0))

        if tier == "fast":
            # No engine, no lock, no bridge — so no partitioning either:
            # partitioning exists to buy ns-3 a longer horizon per process
            # and this tier has no horizon problem.
            res = await _run_fast_tier(config, params, frames)
        elif partition_groups and partition_groups > 1:
            n_gnb = int(params.get("n_gnb") or 1)
            if n_gnb % partition_groups:
                raise ValueError(
                    f"{partition_groups} groups does not divide {n_gnb} cells evenly "
                    f"— a cell is the smallest unit a process can hold")
            async with partition_pool.aleased(partition_groups) as addrs:
                res = await partition_live.run_partitioned_live(
                    config, params, partition_groups, addrs,
                    frames_target=frames, wall_cap_s=wall_cap_s,
                    on_progress=_progress)
        else:
            res = await run_batch_simulation(config, params, frames_target=frames,
                                             wall_cap_s=wall_cap_s,
                                             on_progress=_progress, live_addr=live_addr)
        # Pass the staged-fault audit in: `anomalies_configured` vs
        # `anomalies_fired` is what exposes a fault scheduled beyond the run's
        # simulated horizon, which otherwise returns healthy metrics and passes.
        summary = summarise_batch_frames(
            res["frames"], res.get("fault_events"),
            len(getattr(config, "anomalies", None) or []))
        if "metric_health" in res:
            summary = {**(summary or {}),
                       "metric_health": res["metric_health"]}
        dataset = {
            "id": run_id,
            "started_at": _SIM_RUNS[run_id]["started_at"],
            "finished_at": _now_iso(),
            "config": config.model_dump(mode="json"),
            "requested": _SIM_RUNS[run_id]["requested"],
            "status": res["status"],
            "error": res.get("error"),
            "n_frames": res["n_frames"],
            # What the run was ALLOWED, stored beside what it got. "wall-capped"
            # with no cap recorded leaves the reader guessing whether a short
            # result was the scenario or the budget.
            "wall_cap_s": wall_cap_s,
            "summary": summary,
            "status_lines": res["status_lines"],
            "frames": res["frames"],
            # save_run MERGES, so a key left out here is written as NULL over the
            # start record. Without this a normal user got 404 on their own
            # finished run; an admin, who sees unowned rows, never noticed.
            "owner_id": _SIM_RUNS[run_id].get("owner_id"),
        }
        # The shape travels WITH the run. A partitioned result read next month —
        # in Compare, in a report, in the campaign history — has to say what it
        # cost, because the picker that warned about it is long gone.
        if res.get("partitioned"):
            dataset["summary"] = {**(summary or {}),
                                  "partitioned": True,
                                  "partitions": res.get("partitions"),
                                  "partition_shape": res.get("partition_shape"),
                                  "partition_notes": res.get("partition_notes"),
                                  "per_partition": res.get("per_partition")}
        store.save_run(dataset)
        _SIM_RUNS[run_id].update(status=res["status"], error=res.get("error"),
                                 n_frames=res["n_frames"],
                                 summary=dataset["summary"],
                                 finished_at=dataset["finished_at"])
    except Exception as exc:  # noqa: BLE001
        logger.exception("batch sim job %s failed", run_id)
        _SIM_RUNS[run_id].update(status="error", error=str(exc), finished_at=_now_iso())


@app.post("/sim/run")
async def sim_run(config: NSGSimulationConfig, frames: int = 80,
                  wall_cap_s: float = 900.0, partition_groups: int = 1,
                  tier: Literal["slow", "fast"] = "slow",
                  principal: Principal = Depends(require_user)) -> dict:
    """Start a batch simulation run of the given scenario on the real engine.
    Returns immediately with a run id; poll GET /sim/run/{id} for status + data.

    `frames` is a CEILING on captured KPM windows, not a horizon. ns-3 mmWave
    runs at a few percent of real time (measured ~3.3% for 3 gNB / 6 UE, less
    for heavier scenes), so a run usually ends at the wall cap with status
    "wall-capped" rather than at `frames`.

    `wall_cap_s` IS the horizon, and it is what a long run moves. THIS is the
    path for one: it streams KPM out as it arrives and stores frames as they
    land, where a batch `/ric/validate-nsoran` run holds a single request open
    and is capped at four hours for that reason. The engine's own session cap
    now follows this value instead of sitting at a fixed 1200 s underneath it,
    which is what used to turn a longer request into a misreported
    "engine-closed" at twenty minutes.

    Two days is the ceiling here, and it is a sanity bound rather than a measured
    one — the longest session ever verified alive is 300 s, so treat anything
    approaching it as an experiment, not a promise."""
    frames = max(4, min(600, int(frames)))
    wall_cap_s = max(30.0, min(172800.0, float(wall_cap_s)))
    run_id = uuid.uuid4().hex[:12]
    params = nsoran_params(config)
    _SIM_RUNS[run_id] = {
        "id": run_id,
        "status": "running",
        "started_at": _now_iso(),
        "finished_at": None,
        "config_name": config.name,
        "requested": {k: params.get(k) for k in ("n_gnb", "n_ue", "freq_hz", "bw_hz")},
        "kind": "fast" if tier == "fast" else "live",
        "tier": tier,
        "frames_target": frames,
        "wall_cap_s": wall_cap_s,
        "n_frames": 0,
        "owner_id": _owner_id(principal),
    }
    # The scenario just became something someone RAN, which is the moment their
    # edit stops being a draft and becomes the label on the prompt behind it.
    _close_ai_turn(config, principal, run_id)
    asyncio.create_task(_sim_job(run_id, config, params, frames,
                                 wall_cap_s=wall_cap_s,
                                 partition_groups=partition_groups, tier=tier))
    return {"run_id": run_id, "status": "running", "frames_target": frames,
            "wall_cap_s": wall_cap_s, "partition_groups": partition_groups,
            "tier": tier}


@app.get("/sim/runs")
def sim_runs(all: bool = False,
             principal: Principal = Depends(require_user)) -> dict:
    """List runs (metadata only, newest first) — no frames, so it stays small."""
    names = store.usernames_by_id()
    runs = [{**{k: v for k, v in r.items() if k != "summary"},
             "owner": names.get(r.get("owner_id") or "")}
            for r in _SIM_RUNS.values() if _may_see(principal, r.get("owner_id"), all)]
    runs.sort(key=lambda r: r.get("started_at") or "", reverse=True)
    return {"runs": runs}


@app.get("/sim/run/{run_id}")
def sim_run_get(run_id: str,
                principal: Principal = Depends(require_user)) -> dict:
    """Full dataset for a finished run (frames + summary), or the live record
    while it's still running. 404 rather than 403 when it belongs to someone
    else, so the endpoint does not confirm a run id exists for other users."""
    mem = _SIM_RUNS.get(run_id)
    if mem is not None and not _may_see(principal, mem.get("owner_id")):
        raise HTTPException(status_code=404, detail="run not found")
    stored = store.load_run(run_id)
    if stored is not None:
        if not _may_see(principal, stored.get("owner_id")):
            raise HTTPException(status_code=404, detail="run not found")
        return stored
    if mem is not None:
        return mem
    raise HTTPException(status_code=404, detail="run not found")


def _hydrate_runs_from_disk() -> None:
    """Load the run index at startup.

    The datasets were always persisted; the INDEX was not, so every backend
    restart emptied /sim/runs while the evidence sat on disk. Harmless for a
    single interactive session, fatal for a campaign — comparing this week's
    result to last week's requires last week's run to still be listed.

    A running run keeps its in-memory record: it holds live progress the stored
    row does not have yet, and overwriting it would make an active run look
    finished.
    """
    for run_id, meta in store.load_run_index().items():
        _SIM_RUNS.setdefault(run_id, meta)
    logger.info("loaded %d stored simulation run(s)", len(_SIM_RUNS))


# ═══════════════════════════════════════════════════════════════════════════════
# PHASE 2 — TEST CAMPAIGNS (suite of runs -> thresholds -> verdict)
# One run says what happened; a campaign says whether it is still good enough.
# Runs execute SEQUENTIALLY: the engine serves one session at a time, so a
# parallel campaign would collide as [BUSY] rather than finish sooner.
# ═══════════════════════════════════════════════════════════════════════════════

_CAMPAIGNS: dict[str, dict] = {}

# How long to wait out the engine's own lock between runs. It releases only as
# the previous process exits, which is seconds after the run "finishes".
_BUSY_RETRIES = 6
_BUSY_WAIT_S = 15

# The recovery pause between consecutive runs now lives in engine_pool, because
# it is a property of ONE engine rather than of the campaign: sustained
# back-to-back sessions measurably slow an instance down (median wall 23s -> 29s
# over forty runs, recovering on its own when left alone). With a pool the next
# run goes to a rested instance instead of everyone waiting. See
# engine_pool.COOLDOWN_S / NSG_ENGINE_COOLDOWN_S.


def _inconclusive_reason(status: str, summary: dict | None) -> str | None:
    """Why this run cannot be scored — or None if it can.

    A threshold compares a MEASUREMENT. When the run produced none, comparing
    against 0 manufactures a verdict out of nothing: the campaign that prompted
    this reported "Downlink (mean) >= 10, measured 0" for a run that had timed
    out after 6 windows with no UE attached. The scenario was not tested.
    """
    if status not in ("done", "wall-capped"):
        return (f"the run ended as '{status}', so its numbers describe a broken "
                f"run rather than the scenario")
    s = summary or {}
    if not (s.get("ticks") or 0):
        return "the engine reported no KPM window at all"
    if not (s.get("ue_count_mean") or 0):
        return ("no UE ever reported — the RAN never scheduled anything, so "
                "throughput and PRB are absent rather than low. Below 3 cells "
                "this engine does not decode DU metrics at all")
    return None


def _bench_failure(run_state: dict) -> bool:
    """Did the BENCH fail, rather than the scenario?

    A run that produced ZERO frames never simulated anything, so it says nothing
    about the configuration under test. The engine does still crash: on
    2026-09-03 ns-3 segfaulted in e2sim's subscription handling, right after
    decoding the RIC subscription, and the run came back with 0 frames.

    That was ONE event, not a rate. It failed to reproduce in 32 further runs
    across three setups — isolated sessions, campaign-condition concurrency, and
    cold containers — so it is a rare race rather than the "one in four" the
    single observation first suggested. The retry stays: it is cheap, and a rare
    crash still ruins a long campaign that would otherwise have to be rerun.

    Retried ONCE, and the retry is logged: a configuration that genuinely crashes
    the engine every time still ends as an error, it just costs one extra run to
    establish that. Silently rerunning until something passes would be scoring
    the bench, not the scenario.
    """
    if run_state.get("status") not in ("timeout", "error"):
        return False
    return not (run_state.get("n_frames") or 0)


def _engine_busy(run_state: dict) -> bool:
    """Did this run come back because the engine was still holding its lock?

    Distinguished from a real failure on purpose: a busy engine says nothing
    about the scenario, so retrying is correct and scoring it as a FAIL is not.
    """
    if run_state.get("status") == "busy":
        return True
    return "busy" in (run_state.get("error") or "").lower()


def _campaign_save(record: dict) -> None:
    store.save_campaign(record)


def _hydrate_campaigns_from_disk() -> None:
    # A campaign that was mid-flight when the process died is not running any
    # more, and neither is the run it was in the middle of; leaving either
    # "running" makes the UI poll a job that no longer exists. Two UPDATEs do
    # this before anything is read, so the records load already correct.
    store.mark_interrupted()

    for record in store.load_campaigns().values():
        # Correct verdicts that the current rules say should never have been
        # issued: a run that measured nothing cannot pass or fail a threshold.
        # This is not rewriting a judgement — it is withdrawing one that was made
        # about a run which was never scoreable (a timed-out run with 0 UEs was
        # filed as "the scenario missed its throughput target").
        for run in record.get("runs", []):
            if run.get("verdict") in ("pass", "fail"):
                why = _inconclusive_reason(run.get("status", ""), run.get("summary"))
                if why:
                    run["verdict"] = "error"
                    run["violations"] = []
                    run["error"] = run.get("error") or why
        if record.get("runs"):
            record["verdict"] = campaign_verdict(
                [r.get("verdict") or "error" for r in record["runs"]])
        _CAMPAIGNS[record["id"]] = record
    logger.info("loaded %d stored campaign(s)", len(_CAMPAIGNS))


def _campaign_brief(record: dict) -> dict:
    """List view — drops per-run summaries so the listing stays small."""
    return {k: v for k, v in record.items() if k != "runs"} | {
        "run_count": len(record.get("runs", [])),
        "failed": sum(1 for r in record.get("runs", []) if r.get("verdict") == "fail"),
        # From the RESULTS, not the request: the campaigns table has no column
        # for the requested shape, so it came back None after a restart and the
        # History row forgot what it had shown an hour earlier.
        "partition_groups": known_partition_groups_of(record),
    }


async def _campaign_run_one(campaign_id: str, record: dict, spec: CampaignSpec,
                            planned, slot: int, live_addr: str) -> None:
    """Execute and score ONE planned run on ONE engine instance."""
    if True:
        entry = {
            "label": planned.label, "item_label": planned.item_label,
            "repeat": planned.repeat, "seed": planned.seed,
            "run_id": None, "status": "running", "verdict": None,
            "violations": [], "summary": None, "error": None,
            "started_at": _now_iso(), "finished_at": None,
            # The exact scenario this run executed, seed included. A result whose
            # scenario cannot be identified is an anecdote — and the report had
            # no way to describe what was under test.
            "config": planned.config.model_dump(mode="json"),
        }
        # The slot was pre-created in plan order; publish this run's "started"
        # state into it rather than appending a second copy.
        record["runs"][slot] = entry
        _campaign_save(record)

        run_id = uuid.uuid4().hex[:12]
        entry["run_id"] = run_id
        params = nsoran_params(planned.config)
        _SIM_RUNS[run_id] = {
            "id": run_id, "status": "running", "started_at": _now_iso(),
            "finished_at": None, "config_name": planned.config.name,
            "requested": {k: params.get(k) for k in ("n_gnb", "n_ue", "freq_hz", "bw_hz")},
            "frames_target": planned.frames, "n_frames": 0,
            "campaign_id": campaign_id,
            "owner_id": record.get("owner_id"),
        }
        # Persist the run row NOW, not when it finishes. campaign_runs.run_id is
        # a foreign key into runs, and with concurrent runs a campaign save
        # triggered by run A carries run B's freshly-assigned id — which did not
        # exist yet, so the whole campaign job died on a ForeignKeyViolation and
        # left B stuck "running" forever. Sequentially this never showed: only
        # one id was ever in flight, and it was already written by save time.
        store.save_run({**_SIM_RUNS[run_id],
                        "config": planned.config.model_dump(mode="json"),
                        "frames": []})
        # Awaited, not spawned: the engine runs one session at a time — and it
        # holds its lock until the previous process actually exits, so a
        # back-to-back campaign races itself. MEASURED: run 2 of a 2-repeat
        # campaign came back "busy" with zero ticks, which scored as a FAIL of
        # the scenario. Without this retry every campaign with more than one run
        # fails from its second run onward — i.e. every campaign worth running.
        # Same wait-it-out the fidelity harness already does (run_real).
        groups = int(getattr(spec, "partition_groups", 1) or 1)
        tier = str(getattr(spec, "tier", "slow") or "slow")
        # The wall budget is the REAL horizon on this path and it was never
        # passed, so every campaign run silently took the 900 s default while
        # the card promised whatever its frame count implied. A six-cell
        # scenario asked for 50 frames collected 39 and covered 1.1 simulated
        # seconds; the run itself said "timeout".
        cap = float(getattr(spec, "wall_cap_s", 900.0) or 900.0)
        # ONE BUDGET FOR THE WHOLE ENTRY, retries included. Each attempt used to
        # start the budget again, which was survivable at the old fixed 900 s
        # and is not once the budget is a choice: a run given an hour spent
        # THREE of them retrying, and the campaign sat "running" the whole time
        # with nothing to show. A retry is for an engine that was busy, which
        # costs seconds — it is not a reason to buy another full horizon.
        deadline = time.monotonic() + cap + _BUSY_RETRIES * _BUSY_WAIT_S
        for attempt in range(_BUSY_RETRIES):
            left = deadline - time.monotonic()
            if left < 30:
                logger.warning("campaign %s: %s out of budget after %d attempt(s)",
                               campaign_id, planned.label, attempt)
                break
            await _sim_job(run_id, planned.config, params, planned.frames,
                           live_addr=live_addr, partition_groups=groups,
                           wall_cap_s=min(cap, left), tier=tier)
            if tier == "fast" or not _engine_busy(_SIM_RUNS[run_id]):
                break
            logger.info("campaign %s: engine busy on %s, retry %d/%d",
                        campaign_id, planned.label, attempt + 1, _BUSY_RETRIES)
            await asyncio.sleep(_BUSY_WAIT_S)

        # One more attempt when the BENCH failed rather than the scenario. Kept
        # separate from the busy loop above and deliberately not a loop: this
        # retries a crash, and a configuration that crashes every time must still
        # be reported as an error rather than retried until the campaign gives up.
        if tier != "fast" and _bench_failure(_SIM_RUNS[run_id]):
            logger.warning("campaign %s: %s produced no frames (%s) — retrying "
                           "once; this is a bench failure, not a scenario result",
                           campaign_id, planned.label,
                           _SIM_RUNS[run_id].get("status"))
            entry["bench_retry"] = True
            await asyncio.sleep(_BUSY_WAIT_S)
            left = deadline - time.monotonic()
            if left >= 30:
                await _sim_job(run_id, planned.config, params, planned.frames,
                               live_addr=live_addr, partition_groups=groups,
                               wall_cap_s=min(cap, left))
            else:
                logger.warning("campaign %s: %s had no budget left to retry the "
                               "bench failure", campaign_id, planned.label)

        run_state = _SIM_RUNS[run_id]
        entry["status"] = run_state.get("status", "unknown")
        entry["summary"] = run_state.get("summary")
        entry["error"] = run_state.get("error")
        entry["finished_at"] = _now_iso()

        # Only a run that actually MEASURED something may be scored. Everything
        # else is a bench failure, and calling it a scenario FAIL is a lie the
        # report then repeats: a timed-out run came back with 6 ticks, 0 UEs and
        # dl_mbps_mean 0.0, and the campaign filed it as "the scenario missed its
        # throughput threshold". The scenario was never given the chance.
        inconclusive = _inconclusive_reason(entry["status"], entry["summary"])
        if entry["status"] == "error" or entry["summary"] is None or _engine_busy(run_state):
            entry["verdict"] = "error"
        elif inconclusive:
            entry["verdict"] = "error"
            entry["error"] = entry["error"] or inconclusive
        else:
            verdict, violations = evaluate(entry["summary"], spec.thresholds)
            entry["verdict"] = verdict
            entry["violations"] = [v.model_dump() for v in violations]
            # A scenario that staged faults none of which fired measured the
            # HEALTHY network — so a PASS here is about a test that did not
            # happen. Not downgraded to a failure (the thresholds were honestly
            # met) but never left silent, which is how it slipped through before.
            configured = entry["summary"].get("anomalies_configured") or 0
            fired = entry["summary"].get("anomalies_fired") or 0
            if configured and not fired:
                entry["warning"] = (
                    f"{configured} anomaly/anomalies were configured and NONE "
                    f"fired — start_s is in simulated seconds and this run only "
                    f"reached a fraction of one. The result describes a healthy "
                    f"network, not a faulted one."
                )
            elif configured:
                # Some fired, so the check above stays quiet — but a scenario can
                # stage one fault at 0.05 s and another at 5 s, and only the first
                # is ever reached. Partial coverage was the silent case.
                for hv in horizon_violations(planned.config.anomalies, entry["summary"]):
                    entry["warning"] = (
                        f"{fired} of {configured} anomalies fired: {hv.expected}. "
                        f"The later faults were never injected, so this run does "
                        f"not describe the scenario as written."
                    )

        record["verdict"] = campaign_verdict([r["verdict"] for r in record["runs"]])
        _campaign_save(record)
        # The entry was pre-created in plan order so the UI can show the whole
        # suite while it fills in; write this run's result into its own slot
        # rather than appending, which concurrency would scramble.
        record["runs"][slot] = entry
        record["verdict"] = campaign_verdict(
            [r.get("verdict") or "running" for r in record["runs"]])
        _campaign_save(record)


async def _campaign_job(campaign_id: str, spec: CampaignSpec) -> None:
    """Execute the campaign's runs, scoring each as it lands.

    Runs go to a POOL of engine instances rather than one engine in sequence.
    A run is single-core by construction (ns-3 has one ordered event queue), so
    the way to finish a suite sooner is more engines, not a faster engine:
    measured on this path, six concurrent runs returned 5.8x the throughput for
    4% more wall time each, all six clean.

    With a one-instance pool this behaves exactly as the sequential version did,
    which is the default until an operator sets NSG_ENGINE_POOL.
    """
    record = _CAMPAIGNS[campaign_id]
    plan = list(expand(spec))

    # Pre-create every entry in plan order. Concurrent runs finish out of order,
    # and appending as they land would leave the report in completion order with
    # no way to line a result up against the plan.
    record["runs"] = [{
        "label": pl.label, "item_label": pl.item_label, "repeat": pl.repeat,
        "seed": pl.seed, "run_id": None, "status": "queued", "verdict": None,
        "violations": [], "summary": None, "error": None,
        "started_at": None, "finished_at": None,
        "config": pl.config.model_dump(mode="json"),
    } for pl in plan]
    _campaign_save(record)

    engines = pool()
    logger.info("campaign %s: %d run(s) over %d engine instance(s), %d partition(s) each",
                campaign_id, len(plan), engines.size,
                int(getattr(spec, "partition_groups", 1) or 1))

    # A PARTITIONED campaign runs its scenarios one at a time, and that is the
    # design rather than a limitation. Partitioning already uses every core for
    # ONE scenario, so also running scenarios concurrently would oversubscribe
    # the machine — past the physical core count the wall clock keeps improving
    # while UEs stop being served and every run still reports ok. The suite
    # therefore takes about as long either way; what changes is that each run
    # covers several times more simulated time, which is what a campaign is
    # short of. The instances come from partition_pool, so the campaign pool is
    # not touched at all in this mode.
    groups = int(getattr(spec, "partition_groups", 1) or 1)

    async def one(slot: int, planned) -> None:
        # Stop between runs, not inside one: a run already on an engine is left
        # to finish, because killing it mid-flight leaves the container holding a
        # half-torn-down session and the next campaign meets [BUSY].
        if record.get("stop_requested"):
            record["runs"][slot]["status"] = "stopped"
            return
        if spec.tier == "fast":
            await _campaign_run_one(campaign_id, record, spec, planned, slot, None)
            return
        if groups > 1:
            await _campaign_run_one(campaign_id, record, spec, planned, slot, None)
            return
        async with engines.acquire() as addr:
            if record.get("stop_requested"):
                record["runs"][slot]["status"] = "stopped"
                return
            await _campaign_run_one(campaign_id, record, spec, planned, slot, addr)

    # return_exceptions: one run blowing up must not abandon the rest of the
    # suite with no verdict and no explanation. Sequentially an exception ended
    # the campaign, which was survivable because nothing else was in flight;
    # with a pool it would strand every concurrent sibling.
    results = await asyncio.gather(*(one(i, pl) for i, pl in enumerate(plan)),
                                   return_exceptions=True)
    for slot, res in enumerate(results):
        if isinstance(res, BaseException):
            logger.exception("campaign %s: run %d failed", campaign_id, slot,
                             exc_info=res)
            row = record["runs"][slot]
            row["status"] = row.get("status") or "error"
            row["verdict"] = "error"
            row["error"] = row.get("error") or f"{type(res).__name__}: {res}"

    record["status"] = "stopped" if record.get("stop_requested") else "done"
    record["finished_at"] = _now_iso()
    record["verdict"] = campaign_verdict(
        [r.get("verdict") or "error" for r in record["runs"]
         if r.get("status") != "stopped"] or ["error"])
    _campaign_save(record)
def _campaign_or_404(campaign_id: str, principal: "Principal") -> dict:
    """Fetch a campaign the caller is allowed to see, else 404. One place, so
    every by-id route (get, delete, stop, compare, datasets) enforces ownership
    the same way and none can forget."""
    rec = _CAMPAIGNS.get(campaign_id)
    if rec is None or not _may_see(principal, rec.get("owner_id")):
        raise HTTPException(status_code=404, detail="campaign not found")
    return rec


@app.post("/campaigns")
async def campaign_create(spec: CampaignSpec,
                          principal: Principal = Depends(require_user)) -> dict:
    """Start a campaign: every item run at every seed, each scored against the
    thresholds. Returns immediately; poll GET /campaigns/{id}.

    Runs execute across the engine pool (engine_pool.py). One run is single-core
    by construction, so a suite finishes sooner by using more engine instances,
    not a faster engine: measured 5.8x throughput at six concurrent runs for 4%
    more wall time each. With the default one-instance pool this is sequential,
    exactly as before."""
    campaign_id = uuid.uuid4().hex[:12]
    planned = expand(spec)
    record = {
        "id": campaign_id,
        "name": spec.name,
        "description": spec.description,
        "status": "running",
        "verdict": None,
        "created_at": _now_iso(),
        "finished_at": None,
        "base_seed": spec.base_seed,
        "tier": spec.tier,
        # THE SHAPE IS PART OF WHAT THIS CAMPAIGN IS. A suite run as three
        # processes per scenario and one run whole are different instruments —
        # different handover retention, different horizon — and History lists
        # them side by side. Recorded like base_seed, for the same reason: a
        # result whose conditions cannot be read back is an anecdote.
        "partition_groups": int(getattr(spec, "partition_groups", 1) or 1),
        "wall_cap_s": float(getattr(spec, "wall_cap_s", 900.0) or 900.0),
        "thresholds": [t.model_dump() for t in spec.thresholds],
        "planned": [{"label": p.label, "seed": p.seed, "frames": p.frames}
                    for p in planned],
        "stop_requested": False,
        "owner_id": _owner_id(principal),
        "runs": [],
    }
    _CAMPAIGNS[campaign_id] = record
    _campaign_save(record)
    asyncio.create_task(_campaign_job(campaign_id, spec))
    return {"campaign_id": campaign_id, "status": "running",
            "planned_runs": len(planned)}


@app.get("/campaigns")
def campaign_list(all: bool = False,
                  principal: Principal = Depends(require_user)) -> dict:
    """Campaigns, newest first, without per-run detail.

    `all=true` is an administrator asking to see other people's campaigns too;
    without it the list is your own plus the un-owned rows that predate auth.
    """
    names = store.usernames_by_id()
    items = [{**_campaign_brief(c), "owner": names.get(c.get("owner_id") or "")}
             for c in _CAMPAIGNS.values()
             if _may_see(principal, c.get("owner_id"), all)]
    items.sort(key=lambda c: c.get("created_at") or "", reverse=True)
    return {"campaigns": items}


# Declared BEFORE /campaigns/{campaign_id}: FastAPI matches in definition order,
# so with the parameterised route first this would resolve as campaign_id
# "history" and 404.
@app.get("/campaigns/history")
def campaign_history_route(name: str | None = None, limit: int = 12,
                           principal: Principal = Depends(require_user)) -> dict:
    """A suite's campaigns lined up in time: scenario × campaign, with the
    metrics each was judged on.

    `name` picks the suite (campaigns sharing a name are reruns of it). Without
    it, the newest campaign's name is used — the common case is "show me how the
    thing I just ran has been trending"."""
    visible = [c for c in _CAMPAIGNS.values()
               if _may_see(principal, c.get("owner_id"))]
    if not visible:
        return {"suite": None, "suites": [], "scenarios": [], "campaigns": []}
    suites = sorted({c["name"] for c in visible})
    if name is None:
        newest = max(visible, key=lambda c: c.get("created_at") or "")
        name = newest["name"]
    records = [c for c in visible
               if c["name"] == name and c.get("runs")]
    return {"suite": name, "suites": suites,
            **campaign_history(records, max(2, min(50, limit)))}


@app.get("/campaigns/{campaign_id}")
def campaign_get(campaign_id: str,
                 principal: Principal = Depends(require_user)) -> dict:
    """Full campaign record: thresholds, per-run verdicts and violations."""
    return _campaign_or_404(campaign_id, principal)


@app.get("/campaigns/{campaign_id}/datasets")
def campaign_datasets(campaign_id: str,
                      principal: Principal = Depends(require_user)) -> dict:
    """Every run's frames for this campaign, in one response.

    The exporters need the whole time series; fetching it a run at a time meant
    one request per run, serialised, each carrying a full frame list. This is the
    same data as one query. Large by nature — call it when exporting, not while
    rendering.
    """
    _campaign_or_404(campaign_id, principal)
    return {"datasets": store.load_campaign_datasets(campaign_id)}


@app.post("/campaigns/{campaign_id}/stop")
def campaign_stop(campaign_id: str,
                  principal: Principal = Depends(require_user)) -> dict:
    """Ask a running campaign to stop after the current run.

    Not a kill: the run already on the engine finishes and is scored, then the
    queue is abandoned. The results collected so far stay — a campaign stopped
    after 4 of 10 runs is 4 runs of evidence, not a discarded one."""
    record = _campaign_or_404(campaign_id, principal)
    if record.get("status") != "running":
        return {"campaign_id": campaign_id, "status": record.get("status"),
                "stop_requested": False}
    record["stop_requested"] = True
    _campaign_save(record)
    return {"campaign_id": campaign_id, "status": "stopping", "stop_requested": True}


@app.get("/campaigns/{campaign_id}/compare")
def campaign_compare(campaign_id: str, to: str,
                     principal: Principal = Depends(require_user)) -> dict:
    """Diff this campaign against a baseline: per scenario, what moved and by how
    much, and whether the move is bigger than the baseline's own seed-to-seed
    spread. `to` is the BASELINE's id (the thing being compared against)."""
    # Both sides go through the ownership gate: comparing against a campaign you
    # cannot see would leak its metrics.
    current = _campaign_or_404(campaign_id, principal)
    baseline = _campaign_or_404(to, principal)
    if campaign_id == to:
        raise HTTPException(status_code=400, detail="a campaign cannot be its own baseline")
    return diff_campaigns(baseline, current)


@app.delete("/campaigns/{campaign_id}")
def campaign_delete(campaign_id: str,
                    principal: Principal = Depends(require_user)) -> dict:
    """Forget a campaign. The underlying run datasets are left alone — they are
    evidence, and other campaigns or comparisons may reference them."""
    _campaign_or_404(campaign_id, principal)
    if _CAMPAIGNS[campaign_id].get("status") == "running":
        raise HTTPException(status_code=409,
                            detail="campaign is still running — stop it first")
    _CAMPAIGNS.pop(campaign_id)
    store.delete_campaign(campaign_id)
    return {"deleted": campaign_id}


# ═══════════════════════════════════════════════════════════════════════════════
# SAVED SCENARIOS
# Named configurations, kept server-side. They used to live in the browser's
# localStorage, which meant they could not be opened on another machine, could
# not be shared, and — the reason the load path needs a normaliser — kept
# whatever shape the schema had on the day they were saved, indefinitely.
# ═══════════════════════════════════════════════════════════════════════════════

class ScenarioSave(BaseModel):
    name: str
    config: NSGSimulationConfig      # validated here, not merely stored
    description: str | None = None
    source: str | None = None        # 'ai' | 'manual' | 'preset'


@app.get("/scenarios")
def scenarios_list(all: bool = False,
                   principal: Principal = Depends(require_user)) -> dict:
    names = store.usernames_by_id()
    rows = [x for x in store.load_scenarios()
            if _may_see(principal, x.get("owner_id"), all)]
    for x in rows:
        x["owner"] = names.get(x.get("owner_id") or "")
    return {"scenarios": rows}


@app.post("/scenarios")
def scenario_save(req: ScenarioSave,
                  principal: Principal = Depends(require_user)) -> dict:
    """Store a named snapshot of a configuration.

    The config goes through the schema on the way in. A rejected save is far
    kinder than a stored one that cannot be loaded: the browser-side version
    accepted anything and surfaced the problem months later, on load, as a
    canvas crash reading a field that never existed in that record.
    """
    entry = {
        "id": uuid.uuid4().hex[:12],
        "name": (req.name or "").strip() or "Untitled scenario",
        "description": req.description,
        "config": req.config.model_dump(mode="json"),
        "source": req.source,
    }
    entry["owner_id"] = _owner_id(principal)
    store.save_scenario(entry)
    return {"scenario": entry}


@app.delete("/scenarios/{scenario_id}")
def scenario_delete(scenario_id: str,
                    principal: Principal = Depends(require_user)) -> dict:
    _owned = next((x for x in store.load_scenarios() if x["id"] == scenario_id), None)
    if _owned is not None and not _may_see(principal, _owned.get("owner_id")):
        raise HTTPException(status_code=404, detail="scenario not found")
    if not store.delete_scenario(scenario_id):
        raise HTTPException(status_code=404, detail="scenario not found")
    return {"deleted": scenario_id}


@app.post("/scenario/generate", dependencies=[Depends(require_user)])
def scenario_generate(req: topology.TopologyRequest) -> dict:
    """Procedural topology — hex, Manhattan street grid, or scattered.

    VIAVI's Scenario_Generation block: ask for "7 cells, hexagonal, 350 m apart,
    2 UEs each" instead of placing every cell by hand. Returns a complete
    NSGSimulationConfig, already validated, so the caller can run it or edit it.

    The generator's real job is the engine's validated envelope: cell count,
    UEs per cell, clearance from the LTE anchor, UEs off their own tower and
    spread across cells, and non-overlapping buildings that never swallow a UE
    spawn. Each of those is a way a hand-built scenario returns zero DU metrics
    or aborts ns-3 — see engines/nsoran. A generated scenario is one that RUNS.
    """
    cfg = topology.generate(req)
    # Validate here rather than at the caller: a generator that can emit an
    # invalid config is not doing its job.
    #
    # And return the VALIDATED MODEL, not the dict that went in. The generator
    # only writes the fields it cares about, so the raw dict is missing every
    # defaulted one — including nested objects like radio.antenna. Anything
    # downstream that reads a default it did not have to think about (the
    # topology canvas does exactly this) then crashes on undefined. Dumping the
    # model materialises the whole config, which is what a generator should
    # hand back anyway.
    model = NSGSimulationConfig(**cfg)
    cfg = model.model_dump(mode="json")
    return {"config": cfg,
            "summary": {"layout": req.layout, "cells": len(cfg["base_stations"]),
                        "ues": sum(g["count"] for g in cfg["ue_groups"]),
                        "buildings": len(cfg["buildings"])}}


@app.post("/partition/advice")
def partition_advice_route(config: NSGSimulationConfig) -> dict:
    """How should this scenario be split across processes, and what does it cost?

    A scenario can run as one ns-3 process or as N processes of whole cells.
    Splitting is the only speed lever with real headroom — every single-process
    lever stacked is about 2.2x — and the cost depends entirely on the shape:
    at twelve cells, two, three and four groups cost NOTHING in handovers while
    speed goes 2.2x to 6.7x, and only below three cells per group does handover
    start to disappear.

    This returns every shape with its estimated trade so the choice is made
    knowingly. The numbers are a law fitted to measurement (~7%), not a
    per-scenario prediction, and the response says so — a caller that presents
    them as measurements is misusing them.

    Note the counts are taken from the CLAMPED engine view, not the raw config,
    so the advice describes the run that would actually happen.
    """
    p = nsoran_params(config)
    n_cells = int(p.get("n_gnb") or 1)
    # The REAL split per shape, not UEs divided by groups. Computing it here
    # costs nothing (it is the same nearest-cell assignment the run would do)
    # and it is the difference between advising "50 UEs each" and showing the
    # 75 / 25 / 50 that actually happens.
    splits = {g: partition_run.split_counts(p, g)
              for g in range(1, n_cells + 1) if n_cells % g == 0}
    return partition_advice.advise(n_cells, int(p.get("n_ue") or 1), splits=splits,
                                   params=p)


@app.post("/config/normalize")
def config_normalize(raw: dict) -> dict:
    """Run a config through the schema and return it COMPLETE.

    The config editor writes its result straight into the browser's store, so
    nothing had ever filled in the fields pydantic fills. A field declared with
    `default_factory` shows up in the JSON schema with neither a `default` nor a
    place in `required` — `radio.antenna` and `radio.sleep` are exactly that — so
    a base station added in the editor arrived with no antenna and the canvas died
    on `bs.radio.antenna.type`.

    Normalising here closes the class rather than the instance: every future
    default_factory field, every omitted nested model and every out-of-range value
    is either filled or reported, by the same code that guards the engines.
    """
    try:
        cfg = NSGSimulationConfig.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": "Config failed schema validation.",
                    "errors": json.loads(exc.json())},
        )
    return {"config": cfg.model_dump(mode="json")}


@app.get("/schema")
def get_schema() -> dict:
    """
    Return the JSON schema for NSGSimulationConfig.
    Useful for:
      - Auto-generating frontend forms (react-hook-form + zod)
      - Validating configs client-side before submitting
      - Documenting the API contract
    """
    # ui_json_schema, not model_json_schema: the latter strips numeric bounds
    # for Anthropic's structured-output API, and the config editor needs them.
    return NSGSimulationConfig.ui_json_schema()


# ═══════════════════════════════════════════════════════════════════════════════
# LIVE TRAFFIC PATH ENDPOINTS (analytical estimator, no subprocess)
# ═══════════════════════════════════════════════════════════════════════════════

@app.websocket("/ws/live-traffic")
async def ws_live_traffic(websocket: WebSocket) -> None:
    """
    Live Traffic Mode: streams per-slice throughput estimates.

    Protocol:
      1. Client connects, then sends one JSON message — the full
         NSGSimulationConfig to simulate (same shape as POST /run-simulation's
         body).
      2. Server validates it, then sends one frame every
         settings.report_interval_ms:
           {"time": tick, "eMBB": <Mbps>, "uRLLC": <Mbps>,
            "mMTC": <Mbps>, "voice": <Mbps>}
      3. Streaming continues until the client disconnects (closes the socket).
         There is no in-band stop command — closing the connection IS stop.

    No subprocess, no NS-3 binary, no event loop blocking: estimate_live_throughput()
    is a pure-Python analytical model (Option B from the Live Traffic Mode
    architecture review — see ns3_bridge.py's module docstring), so each tick
    is just a synchronous function call followed by asyncio.sleep().

    Guarded before accept(): with enforcement on, an unauthenticated socket is
    closed with 1008 and a readable reason rather than accepted and left silent,
    which is the hardest failure to diagnose from the client end.
    """
    if await require_ws(websocket) is None:
        return
    await websocket.accept()

    try:
        raw_config = await websocket.receive_json()
        cfg = NSGSimulationConfig.model_validate(raw_config)
    except WebSocketDisconnect:
        return
    except ValidationError as exc:
        await websocket.send_json({
            "type": "error",
            "message": "Config failed schema validation.",
            "errors": json.loads(exc.json()),
        })
        await websocket.close()
        return
    except Exception as exc:
        await websocket.send_json({"type": "error", "message": str(exc)})
        await websocket.close()
        return

    # REAL engine: Live Traffic now streams MEASURED KPM from the ns-O-RAN
    # engine instead of the analytical estimator — per-slice throughput from
    # each UE's real slice tag, measured power, PRB%, QoS satisfaction. The
    # engine boots ~40 s before the first frame and shares its single-session
    # lock with the RIC Test tab (a busy engine yields a clear error frame).
    # The analytical estimator (ns3_bridge.estimate_live_throughput) stays for
    # the coverage/REM paths but no longer feeds this dashboard.
    try:
        await run_live_traffic(websocket, cfg, nsoran_params(cfg))
    except WebSocketDisconnect:
        logger.info("Live traffic client disconnected")
    except Exception as exc:
        logger.exception("Live traffic stream error")
        try:
            await websocket.send_json({"type": "error", "message": str(exc)})
        except Exception:
            pass  # socket is most likely already gone


# ═══════════════════════════════════════════════════════════════════════════════
# RIC TEST PATH — simplified E2 (bidirectional: KPM up, RC control down)
# ═══════════════════════════════════════════════════════════════════════════════

@app.websocket("/ws/e2")
async def ws_e2(websocket: WebSocket) -> None:
    """
    Simplified E2 interface for RIC testing, with SHARED SESSIONS so a browser
    and a user's external xApp (their AI under test) can drive/observe the same
    emulated RAN.

    First message from the client selects create-or-join:
      • CREATE — send the NSGSimulationConfig (bare object, or {"config": {...},
        "label": "..."}). Server creates a session and replies
        {"type": "session", "session_id": "<8-hex>"}. The browser shows this id.
      • JOIN — send {"join": "<session_id>", "label": "my-xapp"}. The external
        xApp joins the browser's existing session.

    After that, for every connected client:
      • KPM report frames stream every report_interval_ms (broadcast to all):
          {"type": "kpm", "tick", "cells", "ue_groups", "slices", "control_state"}
      • The client may send RC control commands any time; each is applied to the
        SHARED sim and echoed to ALL clients as
          {"type": "control_event", "command", "ack", "source"}
        so the browser observes what the xApp did (and vice-versa). The sender
        also gets a direct {"type": "control_ack", ...}.

    NOT standards-compliant O-RAN E2 (no E2AP/ASN.1/SCTP) — our own JSON contract
    with the same closed-loop semantics. Full E2 compliance is a later milestone.
    """
    if await require_ws(websocket) is None:
        return
    await websocket.accept()

    try:
        first = await websocket.receive_json()
    except WebSocketDisconnect:
        return

    # ── Resolve session: join existing, or create new from config ─────────────
    if isinstance(first, dict) and "join" in first:
        session = ric_manager.get(first["join"])
        if session is None:
            await websocket.send_json({"type": "error", "message": f"session '{first['join']}' not found"})
            await websocket.close()
            return
        label = str(first.get("label", "xapp"))
        is_owner = False
    else:
        raw = first.get("config", first) if isinstance(first, dict) else first
        try:
            cfg = NSGSimulationConfig.model_validate(raw)
        except ValidationError as exc:
            await websocket.send_json({
                "type": "error",
                "message": "Config failed schema validation.",
                "errors": json.loads(exc.json()),
            })
            await websocket.close()
            return
        except Exception as exc:
            await websocket.send_json({"type": "error", "message": str(exc)})
            await websocket.close()
            return
        interval_s = max(0.2, cfg.settings.report_interval_ms / 1000)
        session = ric_manager.create(cfg, interval_s)
        label = str(first.get("label", "observer")) if isinstance(first, dict) else "observer"
        is_owner = True  # the creator (browser) owns the session lifecycle
        await websocket.send_json({"type": "session", "session_id": session.id})

    session.add_client(websocket, label)
    # Immediate snapshot so a joiner doesn't wait a full interval for first data.
    await websocket.send_json({"type": "kpm", **session.sim.get_kpm_report()})
    await session.broadcast({"type": "roster", "clients": session.roster()})

    try:
        while True:
            # A customer's xApp is ARBITRARY code — it will eventually emit a
            # malformed frame (non-JSON, a list, a wrong-typed field). Without a
            # per-message guard those raised out to the handler's broad except,
            # which silently dropped the client (and, for the session OWNER, tore
            # down the whole session). Reject the message, keep the connection.
            try:
                msg = await websocket.receive_json()
            except ValueError:      # includes json.JSONDecodeError
                await websocket.send_json({
                    "type": "control_ack", "success": False,
                    "detail": "malformed message: expected a JSON object"})
                continue
            if not isinstance(msg, dict):
                await websocket.send_json({
                    "type": "control_ack", "success": False,
                    "detail": f"malformed message: expected an object, got {type(msg).__name__}"})
                continue

            # Start/stop the built-in LLM-driven AI xApp (browser-triggered,
            # runs server-side so the LLM key never leaves the backend).
            if isinstance(msg, dict) and "ai_xapp" in msg:
                spec = msg["ai_xapp"] or {}
                if spec.get("enabled"):
                    goal = str(spec.get("goal") or "keep QoS high and save energy where possible")
                    llm_config = spec.get("llm")  # optional: user's own model
                    has_override = bool(
                        isinstance(llm_config, dict)
                        and llm_config.get("model")
                        and llm_config.get("api_key")
                    )
                    if not ai_configured() and not has_override:
                        await websocket.send_json({
                            "type": "ai_status",
                            "running": False,
                            "error": "AI service unavailable",
                        })
                        continue
                    session.start_ai(goal, decide_xapp_actions, llm_config)
                    using = (llm_config or {}).get("model") or "built-in"
                    await session.broadcast({"type": "ai_status", "running": True, "goal": goal, "model": using})
                else:
                    session.stop_ai()
                    await session.broadcast({"type": "ai_status", "running": False})
                continue

            # Operator injects an anomaly (cell fault / traffic surge) the AI
            # under test must respond to.
            if isinstance(msg, dict) and "inject" in msg:
                try:
                    ack = await session.inject_anomaly(msg["inject"] or {}, label)
                except Exception as exc:  # noqa: BLE001 — bad operator payload
                    ack = {"action": "inject", "success": False,
                           "detail": f"rejected: {type(exc).__name__}"}
                await websocket.send_json({"type": "inject_ack", **ack})
                continue

            # Same guard for control: a wrong-typed field (prb_percent "abc") or a
            # missing key must come back as a failed ack, not kill the xApp.
            try:
                ack = await session.apply_control(msg, label)
            except Exception as exc:  # noqa: BLE001 — arbitrary client payload
                logger.warning("rejected malformed control from %s: %r (%s)",
                               label, msg, exc)
                ack = {"action": msg.get("action"), "success": False,
                       "detail": f"rejected: {type(exc).__name__}"}
            await websocket.send_json({"type": "control_ack", **ack})
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("RIC E2 client (%s) error on session %s", label, session.id)
    finally:
        session.remove_client(websocket)
        if is_owner:
            # Owner left → end the whole session (kick xApps, stop the AI).
            await session.close_all()
            ric_manager.drop(session)
        else:
            await session.broadcast({"type": "roster", "clients": session.roster()})
            ric_manager.drop_if_empty(session)
        logger.info("RIC E2 client (%s) left session %s", label, session.id)


@app.websocket("/ws/e2-real")
async def ws_e2_real(websocket: WebSocket) -> None:
    """
    LIVE external-xApp session on the REAL ns-O-RAN engine (not the analytical
    RicSimulation behind /ws/e2). Proxies the WebSocket to the engine container's
    live bridge (:8091): the real ns-3 mmWave RAN runs, KPM frames stream out,
    and the client's control commands drive real E2SM-RC on the running RAN.

    Same accessible JSON contract as /ws/e2 (the customer's xApp needs no FlexRIC
    SDK) — but every command lands on real hardware-grade E2AP. One live session
    at a time (the engine runs a single ns-3 scenario).

    This is the contract a CUSTOMER's xApp speaks, so the token may arrive either
    as an Authorization header (what a non-browser client should use) or as
    `?token=` (what a browser is forced into). With enforcement off — the default
    — an xApp that predates authentication connects exactly as before.
    """
    if await require_ws(websocket) is None:
        return
    await websocket.accept()
    try:
        await run_live_proxy(websocket, nsoran_params)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("live e2-real proxy error")
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


def _connector_token(request: Request) -> str:
    """The token to bake into a downloaded xApp connector.

    Only when this deployment enforces auth — otherwise the generated file stays
    byte-identical to what customers already have. It is the CALLER's own token,
    so the connector inherits exactly their access and nothing more, and it
    expires with it; the file says so, because a credential in a downloaded file
    that silently stops working is worse than one that explains itself.
    """
    if not auth_required():
        return ""
    header = request.headers.get("authorization") or ""
    return header[7:].strip() if header.lower().startswith("bearer ") else ""


@app.get("/ric/xapp-connector", dependencies=[Depends(require_user)])
def xapp_connector(request: Request, session: str = "") -> Response:
    """
    Return a turnkey Python xApp connector, pre-filled with the WebSocket URL and
    the caller's session id. The user downloads this, drops their model into
    decide(), and runs it on their own machine — their AI connects over /ws/e2
    and drives control. Nothing of theirs runs on our servers.
    """
    host   = request.headers.get("host", "localhost:8000")
    scheme = "wss" if request.url.scheme == "https" else "ws"
    ws_url = f"{scheme}://{host}/ws/e2"

    content = (
        XAPP_CONNECTOR_TEMPLATE
        .replace("__WS_URL__", ws_url)
        .replace("__API_TOKEN__", _connector_token(request))
        .replace("__SESSION_ID__", session or "PASTE_SESSION_ID_HERE")
    )
    return Response(
        content=content,
        media_type="text/x-python",
        headers={"Content-Disposition": "attachment; filename=nsg_xapp.py"},
    )


@app.get("/ric/xapp-connector-real", dependencies=[Depends(require_user)])
def xapp_connector_real(request: Request, session: str = "") -> Response:
    """
    Turnkey Python xApp connector for the REAL engine (/ws/e2-real). The user
    drops their trained model into decide() and runs it; their control becomes
    real E2SM-RC on the running RAN, and they receive the real live KPM stream.

    Pass ?session=<id> (the UI does this while a live session is running) so the
    xApp JOINS that session: one engine run, the operator's scenario, and every
    action visible in the UI. Without it, connecting starts a fresh session on
    the engine's default scenario.
    """
    host   = request.headers.get("host", "localhost:8000")
    scheme = "wss" if request.url.scheme == "https" else "ws"
    ws_url = f"{scheme}://{host}/ws/e2-real"

    content = (XAPP_CONNECTOR_REAL_TEMPLATE
               .replace("__WS_URL__", ws_url)
               .replace("__API_TOKEN__", _connector_token(request))
               .replace("__SESSION_ID__", session or ""))
    return Response(
        content=content,
        media_type="text/x-python",
        headers={"Content-Disposition": "attachment; filename=nsg_xapp_real.py"},
    )


_NSG_AI_DIR       = Path(__file__).resolve().parent          # nsg_ai/
_TRAINING_KIT_DIR = _NSG_AI_DIR.parent / "training_kit"

# Everything `nsg_ran_env` imports from nsg_ai/, directly or not, including the
# lazy imports inside functions. test_training_kit.py unzips the kit into an
# empty folder and runs it, so a missing module fails there, not at a user's.
TRAINING_KIT_MODULES = (
    "ric_sim.py", "ns3_bridge.py", "schema.py", "scenario_params.py",
    "engine_envelope.py", "tier_b.py", "window_model.py", "mi_error_model.py",
    "mi_tables.py", "mcs.py", "kpm_health.py",
)


@app.get("/ric/training-kit", dependencies=[Depends(require_user)])
def training_kit() -> Response:
    """
    Return the self-contained RL training kit as a zip: the Gymnasium
    environment + its simulation engine (physics, sim, schema) + a training
    example + docs. The user trains an agent LOCALLY against this (millions of
    fast local steps, zero server load), then deploys the trained model via the
    xApp connector.

    The engine files are read from the LIVE nsg_ai/ package at request time, so a
    downloaded kit always ships the current schema/sim — never a stale snapshot.
    (training_kit/ keeps them as symlinks into nsg_ai/ so local in-place runs use
    the same source.) The modules bundled are TRAINING_KIT_MODULES; if any of
    them grows a new nsg_ai dependency, add it there — test_training_kit.py
    fails until you do.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        # Environment + example + docs (kit-specific, from training_kit/).
        for name in ("nsg_ran_env.py", "train_example.py", "requirements.txt", "README.md"):
            z.writestr(name, (_TRAINING_KIT_DIR / name).read_text(encoding="utf-8"))
        # The env's engine — pure-Python sim + physics + schema, LIVE from nsg_ai/.
        for name in TRAINING_KIT_MODULES:
            z.writestr(name, (_NSG_AI_DIR / name).read_text(encoding="utf-8"))
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=nsg_training_kit.zip"},
    )


# ═══════════════════════════════════════════════════════════════════════════════
# LIVE METRICS PATH ENDPOINTS (InfluxDB analytics stream)
# ═══════════════════════════════════════════════════════════════════════════════

_EMPTY_METRICS = {"results": [{"series": []}, {"series": []}, {"series": []}]}
_INFLUX_BASE   = "http://localhost:29501"


@app.get("/live-metrics", dependencies=[Depends(require_user)])
def get_live_metrics() -> dict:
    """
    Pull real-time KPIs from InfluxDB (populated by the analytics engine).
    Returns empty series when no simulation is running.

    Note: this endpoint is tied to the live analytics path.
    For NS-3 path metrics, parse the remPoints.npy output directly.
    """
    try:
        status = requests.get(
            f"{_INFLUX_BASE}/sba/tests/status/current", timeout=2
        )
        db_name = status.json().get("id")
        if not db_name:
            return _EMPTY_METRICS

        q = (
            'SELECT '
            'last("DRB.UEThpDl") AS tput, '
            'last("PEE.AvgPower") AS power, '
            'last("RRU.PrbUsedDl") AS prb_u, '
            'last("RRU.PrbAvailDl") AS prb_a, '
            'last("Viavi.QoS.Score") AS qos, '
            'last("RRC.ConnMean") AS conn_ues, '
            'last("Viavi.PEE.EnergyEfficiency") AS energy_eff, '
            'last("Viavi.UE.Rsrp") AS rsrp, '
            'last("MM.HoExeInterSucc") AS ho_inter, '
            'last("MM.HoExeIntraSucc") AS ho_intra '
            'FROM "CellReports"'
        )
        res = requests.get(
            f"{_INFLUX_BASE}/sba/influx/query",
            params={"db": db_name, "q": q},
            timeout=5,
        )
        if res.status_code != 200:
            return _EMPTY_METRICS

        outer   = res.json().get("results", [])
        if not outer or "series" not in outer[0]:
            return _EMPTY_METRICS

        series = outer[0]["series"][0]
        cols   = series["columns"]
        vals   = series["values"][0]

        def v(name: str) -> float:
            return vals[cols.index(name)] if name in cols else 0.0

        tput       = v("tput")
        power_mw   = v("power")
        prb_u      = v("prb_u")
        prb_a      = v("prb_a")
        raw_qos    = float(v("qos") or 100)
        conn_ues   = v("conn_ues")
        energy_eff = v("energy_eff")
        rsrp       = v("rsrp")
        handover   = int(v("ho_inter") + v("ho_intra"))

        power_dbm = 10 * math.log10(power_mw) if power_mw > 0 else 0.0
        prb_pct   = (prb_u / prb_a * 100) if prb_a > 0 else 0.0

        # Composite QoS formula (throughput + load + raw score)
        tput_score = min((tput / 0.5) * 100, 100)
        load_score = 100 - max(0.0, (prb_pct - 70) * 3.3)
        qos = max(5.0, min(tput_score * 0.45 + load_score * 0.45 + raw_qos * 0.1, 100.0))

        return {
            "results": [{
                "series": [{
                    "columns": [
                        "time", "tput", "power", "prb", "qos",
                        "conn_ues", "energy_eff", "rsrp", "handover",
                    ],
                    "values": [[
                        vals[0],
                        round(tput, 3),
                        round(power_dbm, 1),
                        round(prb_pct, 1),
                        round(qos, 1),
                        int(conn_ues or 0),
                        round(energy_eff or 0, 2),
                        round(rsrp or 0, 1),
                        handover,
                    ]],
                }],
            }, {"series": []}, {"series": []}],
        }

    except Exception as exc:
        print(f"[live-metrics] {exc}")
        return _EMPTY_METRICS


@app.post("/generate-report", dependencies=[Depends(require_user)])
def generate_report(metrics: ReportMetrics) -> dict:
    """LLM executive summary of the latest simulation KPIs."""
    prompt = (
        "Analyze the following 5G network simulation results as a senior telecom engineer:\n"
        f"  - Average Throughput    : {metrics.tput} Gbps\n"
        f"  - Average Power         : {metrics.power} dBm\n"
        f"  - PRB Utilization       : {metrics.prb}%\n"
        f"  - Network QoS Score     : {metrics.qos}/100\n\n"
        "Write a concise executive summary (2–3 sentences) highlighting key findings "
        "and any immediate optimization recommendations."
    )
    try:
        report = _agent.generate_text(prompt)
        return {"status": "success", "report": report}
    except (AIUnavailableError, APIError):
        logger.warning("AI service unavailable", exc_info=True)
        raise HTTPException(status_code=503, detail="AI service unavailable")
    except Exception:
        logger.exception("AI report failed")
        raise HTTPException(status_code=500, detail="Report generation failed")


@app.get("/envelope")
def engine_envelope_limits(bw_mhz: float | None = None,
                           numerology: int = 2,
                           n_gnb: int | None = None) -> dict:
    """The measured engine envelope, so the CANVAS can warn while a scenario is
    being drawn instead of the backend clamping it silently at run time.

    Drawing is where a scenario gets too big: a few clicks add UE groups of 40
    and 80, and nothing said the run would then be capped. The clamp is still
    the safety net — this is the part that lets someone avoid needing it.
    """
    return {
        # WHOSE LIMITS THESE ARE. Every number below was measured on ns-3 —
        # where the mmWave scheduler splits a transport block to zero, where
        # its heap corrupts, where a run is capped. The FAST TIER has none of
        # that code: `tools/fast_tier_envelope.py` runs 48 cells and 5,760
        # UEs clean, every UE served, 44 MB, and beats real time to 48 cells
        # / 1,440 UEs. Its only limit is that a window eventually costs more
        # wall clock than the simulated second it stands for — and it still
        # produces the window. A caller that shows these must say which tier.
        "tier": "slow",
        "fast_tier": {
            "aborts": False,
            "measured_clean": {"cells": 48, "ues": 5760, "rss_mb": 44},
            "real_time_to": {"cells": 48, "ues": 1440, "ms_per_window": 781},
            "note": "no hard ceiling — past the real-time point it is slower, "
                    "not broken",
        },
        "gnb_min": GNB_MIN, "gnb_max": GNB_MAX,
        "ue_min": UE_MIN, "ue_max": UE_MAX,
        "ue_per_cell_min": UE_PER_CELL_MIN, "ue_per_cell_max": UE_PER_CELL_MAX,
        "bw_mhz_min": BW_MHZ_MIN, "bw_mhz_max": BW_MHZ_MAX,
        "min_cell_separation_m": MIN_CELL_SEPARATION_M,
        # `ue_practical_max` is gone with the span-law fields. All three were
        # fitted to sweep data whose every span_s came through the engine's old
        # five-second KPM collection window, so they described the window; the
        # clean re-measurement on 1.12 found the simulated horizon is under one
        # second at EVERY size, which leaves no threshold for a "practical max"
        # to mark. The canvas must not warn on any of it.
        # What remains is the cap that depends on the scenario, computed HERE so
        # the canvas never reimplements the model: it interpolates measured
        # crash points and is not a flat ratio, and it is null when the caller
        # did not say what it is drawing.
        "ue_per_cell_max_for_bw": (
            max_ue_per_cell_for_bw(bw_mhz, numerology) if bw_mhz else None),
    }


@app.get("/engine-pool", dependencies=[Depends(require_user)])
async def engine_pool_status() -> dict:
    """How many ns-O-RAN engines will actually serve a campaign.

    Campaign runs go to a pool, and a configured instance that is not running is
    skipped — correct, but invisible: the campaign then runs sequentially and the
    only symptom is that runs which "started together" finish minutes apart. This
    says so before the run rather than leaving it to be inferred.
    """
    p = pool()
    instances = await p.health()
    alive = sum(1 for i in instances if i["alive"])

    # BUSY IS NOT DEAD, and the probe alone cannot tell them apart: the bridge
    # serves one connection at a time and listens with a backlog of 1, so while
    # a run is in flight it REFUSES the probe exactly as a stopped container
    # would. The backend knows the difference without asking — it started the
    # run — so it says so here, rather than letting a normal campaign report
    # "0 of 1 engines reachable" and read as a broken engine.
    in_flight = sum(1 for r in _SIM_RUNS.values() if r.get("status") == "running")
    return {"configured": p.size, "alive": alive, "instances": instances,
            "runs_in_flight": in_flight,
            "concurrent_runs": max(1, alive)}


@app.get("/engine-status", dependencies=[Depends(require_user)])
def get_engine_status() -> dict:
    """Analytics engine health check."""
    try:
        res = requests.get(
            f"{_INFLUX_BASE}/sba/tests/status/current", timeout=2
        )
        return res.json()
    except Exception:
        return {"status": "offline"}


@app.post("/stop", dependencies=[Depends(require_user)])
def stop_engine() -> dict:
    """Stop the currently running simulation."""
    for path in ["/sba/tests/run", "/sba/tests/status/all"]:
        try:
            requests.delete(f"{_INFLUX_BASE}{path}", timeout=5)
        except Exception:
            pass
    return {"status": "success"}


# ═══════════════════════════════════════════════════════════════════════════════
# UTILITY ENDPOINTS
# ═══════════════════════════════════════════════════════════════════════════════

@app.post("/reset", dependencies=[Depends(require_user)])
def reset_agent() -> dict:
    """Reinitialise the LLM agent (clears any in-memory state)."""
    global _agent
    _agent = NSGAgent()
    return {"status": "success", "message": "Agent reinitialized"}


# ── What stays open, and why ─────────────────────────────────────────────────
# With NSG_AUTH_REQUIRED=1 everything that acts on someone's work, spends money,
# or returns the running network's data needs a token. These do not, and each one
# is a decision rather than an oversight:
#
#   /health             a liveness probe; a monitor that needs credentials to ask
#                       "are you alive" is a monitor that reports the wrong thing
#                       when the credentials expire
#   /auth/login         obviously
#   /schema, /envelope  product METADATA — the config editor's field list and the
#                       measured limits. No user data, and tools/preflight.py
#                       probes /schema unauthenticated precisely as a check that
#                       the backend still has its parameter list
#   /config/normalize   a pure function over a payload the caller already holds
#
# Everything else on this file carries require_user. The audit that found the gap
# is a route-by-route scan; re-run it after adding an endpoint.
@app.get("/ai/status", dependencies=[Depends(require_user)])
def ai_status() -> dict:
    configured = ai_configured()
    return {
        "configured": configured,
        "status": "configured" if configured else "unconfigured",
    }

@app.get("/health")
def health() -> dict:
    """Liveness probe for container orchestration."""
    return {"status": "ok", "agent_ready": _agent is not None}


# ═══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
