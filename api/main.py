"""FastAPI gateway. Tauri frontend talks to this via HTTP + WebSocket."""
import asyncio
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, field_validator

from contracts.task_spec import TaskSpec
from align.core import parse_answers_to_spec, synthesize_task_brief, ALIGN_QUESTIONS
from orchestrator.loop import run_verification
from orchestrator.egm_review import run_egm_review
from orchestrator.maker import make as run_maker
from orchestrator.checker import check as run_checker
from orchestrator import decision_log
from orchestrator.config_files import load_settings as _load_merged_settings
from orchestrator.config_files import save_settings_local as _save_local_settings

app = FastAPI(redirect_slashes=False)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# In-memory session store (single-user desktop app, no persistence needed)
sessions: dict[str, dict] = {}
ws_clients: dict[str, WebSocket] = {}


# ── request / response models ────────────────────────────────────────────

class TaskRequest(BaseModel):
    task: str
    forced_mode: str | None = None   # "direct" | "align" | "loop" — skips routing

    @field_validator("task")
    @classmethod
    def task_not_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("task must not be empty")
        return v


class ConverseRequest(BaseModel):
    message: str
    history: list[dict] = []   # [{role: "user"|"system", text: str}, ...]

    @field_validator("message")
    @classmethod
    def message_not_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("message must not be empty")
        return v


class ApproveRequest(BaseModel):
    session_id: str
    spec: dict             # TaskSpec fields confirmed by user


class DeliverRequest(BaseModel):
    session_id: str
    accepted: bool
    feedback: str = ""


class SettingsPayload(BaseModel):
    plan_model: str = "openrouter-classifier"    # D16: classifier / routing intent
    maker_model: str = "gpt-oss-120b"             # v3: 僅供 AgentOS 基礎設施相容，非主要執行路徑（Scream 為執行層）
    converse_model: str = "agnes"                 # fast model for /converse chat path
    checker_model: str = "gemini-flash"          # LLM path only; pytest path uses no model
    checker_fallbacks: list[str] = ["agnes"]
    routing_confidence_threshold: float = 0.8   # kept for reference; D11 now uses 3-way intent
    max_rounds: int = 5
    temperature: float = 0.7
    max_tokens: int = 2048
    system_prompt: str = ""
    mcp_servers: list[dict] = []
    api_keys: dict[str, str] = {}


SETTINGS_PATH = Path(__file__).parent.parent / "data" / "settings.json"


def _load_settings() -> dict:
    merged = _load_merged_settings()
    if merged:
        return merged
    return SettingsPayload().model_dump()


def _save_settings(data: dict):
    _save_local_settings(data)


# ── helpers ──────────────────────────────────────────────────────────────

async def push(session_id: str, event: str, data: Any):
    ws = ws_clients.get(session_id)
    if ws:
        try:
            await ws.send_text(json.dumps({"event": event, "data": data}))
        except Exception:
            pass


def _classify_intent(task: str) -> dict:
    """Return intent-gate decision trace for API-level direct vs align routing.

    Two-stage:
    1. Heuristic: pure-question → direct (trusted, no model needed).
    2. LLM 3-way routing intent: answer/code/unclear.
       unclear → decision="clarify_routing" (D11).
       Fallback error also returns unclear (safer to ask than guess).
    """
    from router.classifier import routing_intent

    t = task.strip()
    lo = t.lower()
    question_starters = (
        "什麼", "是什麼", "解釋", "說明", "如何", "為什麼", "怎麼", "請問",
        "what", "how", "why", "explain", "describe", "summarize", "who", "when", "where",
        "tell me", "show me",
    )
    task_verbs = (
        "實作", "建立", "實現", "開發", "設計", "寫一個", "建一個", "幫我做",
        "build", "implement", "create", "develop", "write a", "set up", "deploy",
    )
    matched_question = next((p for p in question_starters if lo.startswith(p)), None)
    matched_task_verb = next((v for v in task_verbs if v in lo), None)
    looks_like_question = (
        t.endswith("?") or t.endswith("？") or matched_question is not None or lo.endswith("是什麼")
    )
    looks_like_task = matched_task_verb is not None

    common_details = {
        "looks_like_question": looks_like_question,
        "looks_like_task": looks_like_task,
        "task_length": len(t),
    }

    # Heuristic fast-path: pure question, no build signal → direct (D11: trusted)
    if looks_like_question and not looks_like_task:
        return {
            "decision": "direct",
            "decision_source": "heuristic",
            "matched_keyword": matched_question or ("?" if t.endswith("?") or t.endswith("？") else "是什麼"),
            "confidence": 0.95,
            "classifier_model": None,
            "fallback_reason": None,
            "details": {**common_details, "heuristic_reason": "question_without_build_signal"},
        }

    # LLM 3-way routing intent (D11: unclear → clarify_routing)
    ri = routing_intent(task)
    ri_details = {
        **common_details,
        "routing_category": ri.category,
        "routing_reason": ri.reason,
        "routing_source": ri.source,
    }

    decision_map = {"answer": "direct", "code": "align", "unclear": "clarify_routing"}
    decision = decision_map.get(ri.category, "clarify_routing")

    return {
        "decision": decision,
        "decision_source": ri.source,
        "matched_keyword": matched_task_verb,
        "confidence": 0.9 if ri.category in ("answer", "code") and ri.source == "llm" else 0.5,
        "classifier_model": ri.classifier_model,
        "fallback_reason": ri.reason if ri.source == "fallback" else None,
        "details": ri_details,
    }


def _request_id_for(session_id: str) -> str:
    return sessions.get(session_id, {}).get("request_id", session_id)


# ── routes ───────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    return {"ok": True}


@app.get("/ready")
def readiness():
    """Readiness probe: checks that core databases are accessible.

    Returns {"ready": True/False, "dbs": {...}}.
    Does NOT block or raise — always returns 200 with status details.
    """
    from pathlib import Path as _Path
    from orchestrator import task_queue as _tq
    from orchestrator import knowledge as _brain

    base = _Path(__file__).resolve().parent.parent  # repo root
    dbs = {
        "task_queue": str(base / "data" / "task_queue.db"),
        "knowledge": str(base / "data" / "knowledge.db"),
    }
    db_status = {}
    all_ok = True
    for name, path_str in dbs.items():
        exists = _Path(path_str).exists()
        db_status[name] = {"exists": exists}
        if not exists:
            all_ok = False

    try:
        depth = _tq.queue_depth("pending")
        db_status["queue_depth"] = depth
    except Exception as e:
        db_status["queue_error"] = str(e)
        all_ok = False

    return {"ready": all_ok, "dbs": db_status}


@app.get("/settings")
def get_settings():
    return _load_settings()


@app.post("/settings")
def save_settings(payload: SettingsPayload):
    data = payload.model_dump()
    # write non-empty api keys to environment (runtime only, not .env file)
    for key, val in data.get("api_keys", {}).items():
        if val:
            os.environ[f"{key.upper()}_API_KEY"] = val
    _save_settings(data)
    return {"ok": True}


_or_free_cache: list[str] = []
_or_free_fetched_at: float = 0.0
_OR_CACHE_TTL = 3600.0  # 1 hour


def _fetch_openrouter_free(api_key: str) -> list[str]:
    import time
    import urllib.request
    global _or_free_cache, _or_free_fetched_at

    now = time.time()
    if _or_free_cache and now - _or_free_fetched_at < _OR_CACHE_TTL:
        return _or_free_cache

    try:
        req = urllib.request.Request(
            "https://openrouter.ai/api/v1/models",
            headers={"Authorization": f"Bearer {api_key}", "HTTP-Referer": "http://localhost"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read())
        free = [
            f"openrouter/{m['id']}"
            for m in data.get("data", [])
            if str(m.get("pricing", {}).get("prompt", "1")) == "0"
        ]
        _or_free_cache = sorted(free)
        _or_free_fetched_at = now
    except Exception:
        pass  # keep stale cache or return empty

    return _or_free_cache


@app.get("/models")
def list_models():
    from orchestrator.model_registry import PAID_MODELS
    settings = _load_settings()
    api_key = settings.get("api_keys", {}).get("openrouter") or os.environ.get("OPENROUTER_API_KEY", "")
    free = _fetch_openrouter_free(api_key) if api_key else []
    return {"free": free, "paid": PAID_MODELS}


def _make_loop_spec(task: str) -> TaskSpec:
    """Forced full Maker/Checker loop — skips align, keeps raw task as-is."""
    return TaskSpec(
        why=task,
        io_example={"input": task, "expected_output": "working code with passing tests"},
        taste=[
            "Output EXACTLY ONE ```python ... ``` fenced code block. No other code blocks.",
            "The single block must contain BOTH the implementation AND the pytest tests.",
            "NEVER use 'from solution import ...' or 'import solution' — "
            "define ALL functions in the same block as the tests.",
            "Tests must call the function directly, e.g. `assert flatten([1,[2]]) == [1,2]`.",
        ],
        boundaries=[],
        stop_on_metric="correctness and completeness",
        max_rounds=5,
    )


def _make_investigate_spec(task: str) -> TaskSpec:
    """Investigation task — delegates to Claude Code CLI (uses Pro + all tools)."""
    return TaskSpec(
        why=task,
        io_example={"input": task, "expected_output": "findings with concrete evidence and root cause"},
        taste=[
            "Use all available tools (browser, file system, bash) to gather real evidence.",
            "Report specific findings: file paths, line numbers, timestamps, exact values.",
            "State the root cause clearly at the end.",
        ],
        boundaries=["Do not guess without evidence", "Do not ask clarifying questions — investigate and report"],
        stop_on_metric="concrete findings with evidence",
        max_rounds=2,
        executor="claude-code",
    )


def _make_direct_spec(task: str) -> TaskSpec:
    """Minimal spec for a direct-answer task (single Maker pass)."""
    return TaskSpec(
        why=task,
        io_example={"input": task, "expected_output": "clear helpful response"},
        taste=[],
        boundaries=[],
        stop_on_metric="quality",
        max_rounds=1,
    )


@app.post("/converse")
async def converse_endpoint(req: ConverseRequest):
    """Chat path: blocking LLM call, returns full reply in HTTP body. No WS needed."""
    import litellm
    from orchestrator.model_registry import resolve as _resolve

    CONVERSE_TIMEOUT = 60  # seconds

    lm_messages = []
    for m in req.history[-10:]:
        role = "user" if m.get("role") == "user" else "assistant"
        lm_messages.append({"role": role, "content": m.get("text", "")})
    lm_messages.append({"role": "user", "content": req.message})

    try:
        converse_model = _load_settings().get("converse_model", "agnes")
        params = _resolve(converse_model)
        resp = await asyncio.wait_for(
            asyncio.to_thread(
                litellm.completion,
                messages=lm_messages,
                max_tokens=1024,
                temperature=0.7,
                **params,
            ),
            timeout=CONVERSE_TIMEOUT,
        )
        reply = resp.choices[0].message.content.strip()
    except asyncio.TimeoutError:
        reply = f"⏱ 回應逾時（>{CONVERSE_TIMEOUT}s），請再試一次。"
    except Exception as e:
        reply = f"⚠️ 發生錯誤：{e}"

    return {"reply": reply, "mode": "converse"}


_ROUTING_CLARIFY_QUESTION = (
    "我不確定這個任務是要我 (A) 直接回答就好，"
    "還是 (B) 做出可驗收的成果（寫程式／附測試）？"
    "請選 A 或 B。"
)


@app.post("/chat")
async def chat_endpoint(req: TaskRequest):
    """Smart routing: safety → clarify → confidence-gated intent → direct/align."""
    session_id = str(uuid.uuid4())[:8]

    # Safety gate ALWAYS runs first — even for forced_mode requests (D3 red line)
    from orchestrator.safety import is_dangerous
    dangerous, triggers = is_dangerous(req.task)
    if dangerous:
        sessions[session_id] = {"raw_task": req.task, "status": "confirm_dangerous"}
        return {"session_id": session_id, "mode": "confirm_dangerous", "triggers": triggers}

    # forced_mode == "loop": user explicitly chose full Maker/Checker, skip clarify + align
    if req.forced_mode == "loop":
        request_id = session_id
        spec = _make_loop_spec(req.task)
        decision_log.record_request_trace(
            request_id=request_id,
            session_id=session_id,
            entrypoint="chat",
            raw_task=req.task,
            latest_status="running",
            notes={"forced_mode": "loop"},
        )
        decision_log.record_intent_gate(
            request_id=request_id,
            session_id=session_id,
            decision="loop",
            decision_source="user_forced",
            confidence=1.0,
            details={"reason": "user picked override → direct full loop"},
        )
        sessions[session_id] = {
            "request_id": request_id,
            "raw_task": req.task,
            "status": "running",
            "spec": spec.model_dump(),
        }
        decision_log.update_request_status(request_id, "running")
        asyncio.create_task(_run_and_push(session_id, spec))
        return {"session_id": session_id, "mode": "loop"}

    # forced_mode == "investigate": delegate to Claude Code CLI
    if req.forced_mode == "investigate":
        request_id = session_id
        spec = _make_investigate_spec(req.task)
        decision_log.record_request_trace(
            request_id=request_id,
            session_id=session_id,
            entrypoint="chat",
            raw_task=req.task,
            latest_status="running",
            notes={"forced_mode": "investigate"},
        )
        sessions[session_id] = {
            "request_id": request_id,
            "raw_task": req.task,
            "status": "running",
            "spec": spec.model_dump(),
        }
        decision_log.update_request_status(request_id, "running")
        asyncio.create_task(_run_and_push(session_id, spec))
        return {"session_id": session_id, "mode": "investigate"}

    # forced_mode: user answered clarify_routing question — skip re-routing
    if req.forced_mode in ("direct", "align"):
        request_id = session_id
        decision_log.record_request_trace(
            request_id=request_id,
            session_id=session_id,
            entrypoint="chat_forced",
            raw_task=req.task,
            latest_status="pending_intent_gate",
            notes={"forced_mode": req.forced_mode},
        )
        decision_log.record_intent_gate(
            request_id=request_id,
            session_id=session_id,
            decision=req.forced_mode,
            decision_source="user_clarify_routing",
            confidence=1.0,
            details={"forced_mode": req.forced_mode},
        )
        if req.forced_mode == "direct":
            spec = _make_direct_spec(req.task)
            sessions[session_id] = {"request_id": request_id, "raw_task": req.task,
                                     "status": "running", "spec": spec.model_dump()}
            decision_log.update_request_status(request_id, "running")
            asyncio.create_task(_run_direct_and_push(session_id, spec))
            return {"session_id": session_id, "mode": "direct"}
        sessions[session_id] = {"request_id": request_id, "raw_task": req.task, "status": "aligning"}
        decision_log.update_request_status(request_id, "aligning")
        return {"session_id": session_id, "mode": "align", "questions": ALIGN_QUESTIONS}

    # Clarification gate — 0–1 LLM calls (content ambiguity, not routing ambiguity)
    from orchestrator.clarify import needs_clarification
    should_clarify, question = needs_clarification(req.task)
    if should_clarify:
        sessions[session_id] = {"raw_task": req.task, "status": "clarifying"}
        return {"session_id": session_id, "mode": "clarify", "question": question}

    request_id = session_id
    decision_log.record_request_trace(
        request_id=request_id,
        session_id=session_id,
        entrypoint="chat",
        raw_task=req.task,
        latest_status="pending_intent_gate",
        notes={"request_id_equals_session_id": True},
    )

    intent = _classify_intent(req.task)

    # D11: clarify_routing comes directly from _classify_intent (unclear category)
    if intent["decision"] == "clarify_routing":
        decision_log.record_intent_gate(
            request_id=request_id,
            session_id=session_id,
            decision="clarify_routing",
            decision_source=intent["decision_source"],
            matched_keyword=intent.get("matched_keyword"),
            confidence=intent.get("confidence"),
            classifier_model=intent.get("classifier_model"),
            fallback_reason=intent.get("fallback_reason"),
            details={**intent.get("details", {}), "trigger": "routing_intent_unclear"},
        )
        sessions[session_id] = {"raw_task": req.task, "status": "clarify_routing"}
        return {
            "session_id": session_id,
            "mode": "clarify_routing",
            "question": _ROUTING_CLARIFY_QUESTION,
            "options": ["A", "B"],
        }

    decision_log.record_intent_gate(
        request_id=request_id,
        session_id=session_id,
        decision=intent["decision"],
        decision_source=intent["decision_source"],
        matched_keyword=intent.get("matched_keyword"),
        confidence=intent.get("confidence"),
        classifier_model=intent.get("classifier_model"),
        fallback_reason=intent.get("fallback_reason"),
        details=intent.get("details"),
    )

    if intent["decision"] == "direct":
        spec = _make_direct_spec(req.task)
        sessions[session_id] = {
            "request_id": request_id,
            "raw_task": req.task,
            "status": "running",
            "spec": spec.model_dump(),
        }
        decision_log.update_request_status(request_id, "running")
        asyncio.create_task(_run_direct_and_push(session_id, spec))
        return {"session_id": session_id, "mode": "direct"}

    sessions[session_id] = {"request_id": request_id, "raw_task": req.task, "status": "aligning"}
    decision_log.update_request_status(request_id, "aligning")
    return {"session_id": session_id, "mode": "align", "questions": ALIGN_QUESTIONS}


async def _run_direct_and_push(session_id: str, spec: TaskSpec):
    """Single Maker call — no checker loop. For conversational / simple tasks."""
    loop = asyncio.get_event_loop()
    request_id = _request_id_for(session_id)

    def on_token(token: str):
        asyncio.run_coroutine_threadsafe(push(session_id, "token", {"text": token}), loop)

    try:
        result = await asyncio.to_thread(
            run_maker,
            spec,
            on_token=on_token,
            request_id=request_id,
            session_id=session_id,
        )
        output = result.output
        sessions[session_id]["status"] = "done"
        sessions[session_id]["output"] = output
        decision_log.update_request_status(request_id, "done")
        await push(session_id, "result", {
            "status": "done", "output": output,
            "rounds": 1, "final_score": None, "history": [],
        })
    except Exception as e:
        await push(session_id, "error", {"msg": str(e)})
        sessions[session_id]["status"] = "error"
        decision_log.update_request_status(request_id, "error")


@app.post("/task/submit")
async def submit_task(req: TaskRequest):
    """Legacy: P Gate step 1. Prefer /chat for new callers."""
    session_id = str(uuid.uuid4())[:8]
    request_id = session_id
    decision_log.record_request_trace(
        request_id=request_id,
        session_id=session_id,
        entrypoint="task_submit",
        raw_task=req.task,
        latest_status="aligning",
        notes={"request_id_equals_session_id": True, "legacy_entrypoint": True},
    )
    decision_log.record_intent_gate(
        request_id=request_id,
        session_id=session_id,
        decision="align",
        decision_source="legacy_submit",
        confidence=1.0,
        details={"reason": "legacy endpoint always enters align"},
    )
    sessions[session_id] = {"request_id": request_id, "raw_task": req.task, "status": "aligning"}
    return {"session_id": session_id, "questions": ALIGN_QUESTIONS}


@app.post("/task/approve")
async def approve_task(req: ApproveRequest):
    """P Gate step 2: user confirms spec → kick off Maker/Checker loop."""
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, "session not found")

    a = dict(req.spec)
    if not a.get("why"):
        a["why"] = session["raw_task"]

    # Safety gate — same function as /chat, covers answers filled during align
    from orchestrator.safety import is_dangerous
    combined_text = " ".join(str(v) for v in a.values())
    dangerous, triggers = is_dangerous(combined_text)
    if dangerous:
        return {"ok": False, "mode": "confirm_dangerous", "triggers": triggers,
                "session_id": req.session_id}

    spec = parse_answers_to_spec(a)

    # Synthesize a clear executable task brief and use it as the primary task description
    brief = synthesize_task_brief(a)
    spec = spec.model_copy(update={"why": brief})

    request_id = session.get("request_id", req.session_id)
    sessions[req.session_id]["spec"] = spec.model_dump()
    sessions[req.session_id]["status"] = "running"
    decision_log.update_request_status(request_id, "running")

    # Run loop in background, push updates via WebSocket
    asyncio.create_task(_run_and_push(req.session_id, spec))
    return {"ok": True, "session_id": req.session_id}


async def _run_and_push(session_id: str, spec: TaskSpec):
    """Legacy: verify once and push result via WebSocket."""
    await push(session_id, "status", {"msg": "Verification started", "status": "running"})
    request_id = _request_id_for(session_id)

    try:
        result = await asyncio.to_thread(
            run_verification, spec, "",
            prev_score=None, max_rounds=spec.max_rounds,
        )
        sessions[session_id]["result"] = result
        sessions[session_id]["status"] = result["status"]
        decision_log.update_request_status(request_id, result["status"])
        await push(session_id, "result", result)
    except Exception as e:
        await push(session_id, "error", {"msg": str(e)})
        sessions[session_id]["status"] = "error"
        decision_log.update_request_status(request_id, "error")


@app.post("/task/deliver")
async def deliver(req: DeliverRequest):
    """A Gate: user accepts or rejects final output."""
    session = sessions.get(req.session_id)
    if not session:
        raise HTTPException(404, "session not found")
    session["delivered"] = req.accepted
    session["deliver_feedback"] = req.feedback
    return {"ok": True, "accepted": req.accepted}


# ── Blackboard HTTP API ────────────────────────────────────────────────────


class BlackboardWriteRequest(BaseModel):
    data: dict


@app.get("/blackboard/{key_prefix}")
def blackboard_read(key_prefix: str):
    """Read latest blackboard entry by key prefix."""
    from orchestrator import blackboard
    data = blackboard.read_latest(key_prefix)
    if data is None:
        raise HTTPException(404, f"no blackboard entry for prefix '{key_prefix}'")
    return data


@app.post("/blackboard/{key}")
def blackboard_write(key: str, req: BlackboardWriteRequest):
    """Write to blackboard under the given key."""
    from orchestrator import blackboard
    path = blackboard.write(key, req.data)
    return {"ok": True, "path": str(path)}


# ── executor registry ──────────────────────────────────────────────────────


@app.get("/executors")
def list_executors():
    """List all registered executors."""
    from orchestrator import executor_registry
    return {"executors": executor_registry.list_all()}


# ── knowledge base (腦庫) HTTP API ──────────────────────────────────────────


class KnowledgeWriteRequest(BaseModel):
    content: str
    metadata: dict = {}


@app.post("/knowledge/{key:path}")
def knowledge_write(key: str, req: KnowledgeWriteRequest):
    """Write a knowledge entry."""
    from orchestrator.knowledge import write_knowledge, ensure_schema
    ensure_schema()
    entry_id = write_knowledge(key, req.content, metadata=req.metadata)
    return {"ok": True, "entry_id": entry_id}


@app.get("/knowledge/search")
def knowledge_search(q: str, limit: int = 10):
    """Full-text search across knowledge entries."""
    from orchestrator.knowledge import search_knowledge, ensure_schema
    ensure_schema()
    entries = search_knowledge(q, limit=limit)
    return {"entries": entries}


@app.get("/knowledge/id/{entry_id}")
def knowledge_get(entry_id: str):
    """Get a single knowledge entry by its ID."""
    from orchestrator.knowledge import get_knowledge, ensure_schema
    ensure_schema()
    entry = get_knowledge(entry_id)
    if entry is None:
        raise HTTPException(404, f"no knowledge entry with id '{entry_id}'")
    return entry


@app.get("/knowledge/{key:path}")
def knowledge_read(key: str, limit: int = 20):
    """Read knowledge entries by key prefix."""
    from orchestrator.knowledge import read_knowledge, ensure_schema
    ensure_schema()
    entries = read_knowledge(key, limit=limit)
    return {"entries": entries}


# ── brain consolidation (記憶固化) ──────────────────────────────────────────


class ConsolidateRequest(BaseModel):
    experiences: list[dict] = []

    @field_validator("experiences")
    @classmethod
    def experiences_not_empty(cls, v: list[dict]) -> list[dict]:
        if not v:
            raise ValueError("experiences must not be empty")
        for i, exp in enumerate(v):
            if "domain" not in exp or "what" not in exp:
                raise ValueError(f"experience[{i}] requires 'domain' and 'what' fields")
        return v


class ConsolidateResponse(BaseModel):
    ok: bool
    genes: list[dict] = []
    errors: list[str] = []


@app.post("/brain/consolidate", response_model=ConsolidateResponse)
def brain_consolidate(req: ConsolidateRequest):
    """Consolidate session experiences into knowledge base genes.

    Each experience should have:
      - domain (str): coding|architecture|workflow|debugging|model-choice|tooling
      - type (str): bug-fix|decision|insight|pattern|workflow
      - what (str): description
      - fix (str, optional): resolution (for bug-fix type)
      - tags (list[str], optional)
    """
    from orchestrator.knowledge import ensure_schema, consolidate_experiences
    ensure_schema()
    try:
        genes = consolidate_experiences(req.experiences)
        return ConsolidateResponse(ok=True, genes=genes)
    except Exception as e:
        return ConsolidateResponse(ok=False, errors=[str(e)])


# ── web search ─────────────────────────────────────────────────────────────


class SearchRequest(BaseModel):
    query: str
    count: int = 5


@app.post("/search")
async def search_web_endpoint(req: SearchRequest):
    """Search the web via the web-search executor.

    Returns JSON with keys: query, results (list of {title, url, snippet}), count, error.
    """
    from orchestrator import executor_registry

    try:
        output = await asyncio.to_thread(
            executor_registry.run, "web-search", req.query
        )
        data = json.loads(output)
        # Trim results to requested count
        if data.get("results") and len(data["results"]) > req.count:
            data["results"] = data["results"][:req.count]
            data["count"] = len(data["results"])
        return data
    except Exception as e:
        return {"query": req.query, "results": [], "count": 0, "error": str(e)}


@app.get("/search")
async def search_web_get(q: str, count: int = 5):
    """GET variant — convenient for quick lookups."""
    from orchestrator import executor_registry

    try:
        output = await asyncio.to_thread(
            executor_registry.run, "web-search", q
        )
        data = json.loads(output)
        if data.get("results") and len(data["results"]) > count:
            data["results"] = data["results"][:count]
            data["count"] = len(data["results"])
        return data
    except Exception as e:
        return {"query": q, "results": [], "count": 0, "error": str(e)}


# ── skill bridge ─────────────────────────────────────────────────────────


@app.post("/skill-bridge/scan")
def skill_bridge_scan():
    """Scan .claude/skills/ and auto-register executable skills as executors."""
    from orchestrator.skill_bridge import scan
    return scan(force=True)


# ── B 端點：手動佇列 API ──────────────────────────────────────────────────
# 設計原則：端點只做「收參數 → 呼叫 task_queue → 回傳結果」，不含任何業務邏輯。
# 安全檢查（safety gate）在 runner 執行任務時進行，不在入隊時擋。
# source 欄位存入 notes，不改 task_queue schema。


_VALID_SOURCES = frozenset({"A", "B"})


class QueuePushRequest(BaseModel):
    source: str = "B"
    spec: dict


class QueueTaskSummary(BaseModel):
    task_id: str
    source: str
    status: str
    attempt_count: int
    last_score: float | None
    cost_usd: float
    created_at: str


class TriageSuggestResponse(BaseModel):
    task_id: str
    query: str = ""
    suggestions: list[dict] = []


@app.post("/queue/push")
def queue_push(req: QueuePushRequest):
    """手動把任務放入佇列。source 只接受 'A' 或 'B'，未傳預設 'B'。"""
    from orchestrator import task_queue
    from pydantic import ValidationError

    # source 合法性檢查：只接受 A/B，非法值回 422（審計欄位不能靜默竄改）
    if req.source not in _VALID_SOURCES:
        raise HTTPException(422, f"source must be 'A' or 'B', got {req.source!r}")

    # 用 TaskSpec 驗證 spec；端點內部手動建構不會觸發 FastAPI 的 422 handler，
    # 需自行 catch ValidationError 並轉成 HTTPException(422)
    try:
        spec = TaskSpec(**req.spec)
    except ValidationError as exc:
        # exc.errors() 含不可 JSON 序列化的 ValueError 物件（Pydantic v2 ctx.error），
        # 改用 str(exc) 確保 HTTPException detail 可正確序列化
        raise HTTPException(422, detail=str(exc))

    task_id = task_queue.push(spec, notes={"source": req.source})
    return {"task_id": task_id}


@app.get("/queue/status")
def queue_status():
    """回傳佇列各狀態計數 + 今日已花費（USD）。五個狀態 key 永遠都在。"""
    from orchestrator import task_queue

    counts = task_queue.count_by_status()
    spent = task_queue.ledger_spent_today()
    return {
        "pending":   counts["pending"],
        "running":   counts["running"],
        "passed":    counts["passed"],
        "escalated": counts["escalated"],
        "dead":      counts["dead"],
        "spent_today_usd": spent,
    }


@app.get("/queue/list")
def queue_list(status: str | None = None, limit: int = 100):
    """列出任務。status 可選；未傳列全部。回傳精簡欄位陣列。"""
    from orchestrator import task_queue

    if status is not None and status not in task_queue.VALID_STATUSES:
        raise HTTPException(422, f"status must be one of {sorted(task_queue.VALID_STATUSES)}")

    if status is None:
        rows = task_queue.list_all(limit=limit)
    else:
        rows = task_queue.list_triage(status=status, limit=limit)

    tasks = [
        QueueTaskSummary(
            task_id=r["task_id"],
            source=r.get("notes", {}).get("source", "B"),
            status=r["status"],
            attempt_count=r["attempt_count"],
            last_score=r.get("last_score"),
            cost_usd=r.get("cost_usd", 0.0),
            created_at=r["created_at"],
        )
        for r in rows
    ]
    return {"tasks": [t.model_dump() for t in tasks], "count": len(tasks)}


@app.get("/queue/task/{task_id}")
def queue_get_task(task_id: str):
    """取得單一任務詳情。找不到回 404。"""
    from orchestrator import task_queue

    task = task_queue.get_task(task_id)
    if task is None:
        raise HTTPException(404, f"task '{task_id}' not found")
    return task


@app.get("/queue/triage/suggest/{task_id}")
def triage_suggest(task_id: str):
    """Auto-suggest fix for an escalated task from knowledge base."""
    from orchestrator import task_queue
    from orchestrator.triage import suggest_fix as _suggest

    task = task_queue.get_task(task_id)
    if task is None:
        raise HTTPException(404, f"task '{task_id}' not found")
    if task["status"] != "escalated":
        raise HTTPException(422, "task is not escalated, current status: " + task["status"])

    suggestion = _suggest(task)
    if suggestion is None:
        return {"task_id": task_id, "query": "", "suggestions": []}
    return suggestion


# ── Agnes multimodal ──────────────────────────────────────────────────────


class AnalyzeImageRequest(BaseModel):
    image_url: str | None = None
    image_base64: str | None = None
    prompt: str = "Describe this image in detail."


class GenerateImageRequest(BaseModel):
    prompt: str
    size: str = "1024x1024"
    n: int = 1


class GenerateVideoRequest(BaseModel):
    prompt: str


@app.post("/vision/analyze")
async def vision_analyze(req: AnalyzeImageRequest):
    """Analyze an image via Agnes vision model."""
    from orchestrator.agnes import analyze_image

    try:
        result = await asyncio.to_thread(
            analyze_image,
            image_url=req.image_url,
            image_base64=req.image_base64,
            prompt=req.prompt,
        )
        return result
    except Exception as e:
        return {"analysis": "", "error": str(e)}


@app.post("/image/generate")
async def image_generate(req: GenerateImageRequest):
    """Generate an image via Agnes image model."""
    from orchestrator.agnes import generate_image

    try:
        result = await asyncio.to_thread(
            generate_image, prompt=req.prompt, size=req.size, n=req.n
        )
        return result
    except Exception as e:
        return {"url": "", "error": str(e)}


@app.post("/video/generate")
async def video_generate(req: GenerateVideoRequest):
    """Submit a video generation task (async, returns task_id)."""
    from orchestrator.agnes import generate_video

    try:
        result = await asyncio.to_thread(generate_video, prompt=req.prompt)
        return result
    except Exception as e:
        return {"task_id": "", "status": "error", "error": str(e)}


@app.get("/video/status/{task_id}")
async def video_status(task_id: str):
    """Poll video generation status by task_id."""
    from orchestrator.agnes import get_video_status

    try:
        result = await asyncio.to_thread(get_video_status, task_id=task_id)
        return result
    except Exception as e:
        return {"status": "error", "error": str(e)}


# ── synchronous task execution ─────────────────────────────────────────────


class TaskRunRequest(BaseModel):
    task: str
    executor: str = "litellm"  # "litellm" | "claude-code"

    @field_validator("executor")
    @classmethod
    def executor_valid(cls, v: str) -> str:
        if v not in ("litellm", "claude-code"):
            raise ValueError("executor must be 'litellm' or 'claude-code'")
        return v


class TaskRunResponse(BaseModel):
    status: str
    output: str = ""
    error: str = ""


# ── /task/make (new — Scream → AgentOS maker) ────────────────────────────────


class MakeRequest(BaseModel):
    why: str
    executor: str = "litellm"


class MakeResponse(BaseModel):
    output: str = ""
    error: str = ""


@app.post("/task/make")
async def task_make(req: MakeRequest):
    """One-shot maker call. Scream sends a brief, gets output back."""
    from orchestrator.safety import is_dangerous
    dangerous, triggers = is_dangerous(req.why)
    if dangerous:
        return MakeResponse(error=f"Dangerous task blocked: {', '.join(triggers)}")

    spec = TaskSpec(
        why=req.why,
        io_example={"input": req.why, "expected_output": "working output"},
        taste=[], boundaries=[], stop_on_metric="quality", max_rounds=1,
    )
    if req.executor != "litellm":
        spec = spec.model_copy(update={"executor": req.executor})

    try:
        result = await asyncio.to_thread(run_maker, spec)
        return MakeResponse(output=result.output)
    except Exception as e:
        return MakeResponse(error=str(e))


# ── /task/verify (new — AgentOS → Claude CLI checker) ────────────────────────


class VerifyRequest(BaseModel):
    why: str
    output: str
    prev_score: float | None = None
    max_rounds: int = 5


@app.post("/task/verify")
async def task_verify(req: VerifyRequest):
    """Single verification cycle: check → decide (pass/retry/escalate)."""
    spec = TaskSpec(
        why=req.why,
        io_example={"input": req.why, "expected_output": ""},
        taste=[], boundaries=[], stop_on_metric="quality", max_rounds=req.max_rounds,
    )
    try:
        result = await asyncio.to_thread(
            run_verification, spec, req.output,
            prev_score=req.prev_score, max_rounds=req.max_rounds,
        )
        # Session D: auto-consolidate terminal outcomes into the brain.
        # Best-effort (never raises); gated by settings.auto_consolidate (default on).
        if _load_settings().get("auto_consolidate", True):
            from orchestrator.auto_consolidate import auto_consolidate
            genes = await asyncio.to_thread(auto_consolidate, spec, result)
            if genes:
                result["consolidated"] = [g["key"] for g in genes]
        return result
    except Exception as e:
        return {"status": "escalate", "score": 0.0, "feedback": str(e),
                "passed": False, "source": "error"}


# ── /task/run (legacy, kept for backward compatibility) ──────────────────────


@app.post("/task/run", response_model=TaskRunResponse)
async def task_run(req: TaskRunRequest):
    """Legacy: synchronous maker call. Returns output or error."""
    TASK_RUN_TIMEOUT = 300
    from orchestrator.safety import is_dangerous
    dangerous, triggers = is_dangerous(req.task)
    if dangerous:
        return TaskRunResponse(status="blocked",
                               error=f"Dangerous command blocked: {', '.join(triggers)}")

    spec = TaskSpec(
        why=req.task,
        io_example={"input": req.task, "expected_output": "working output"},
        taste=[], boundaries=[], stop_on_metric="quality", max_rounds=1,
    )
    if req.executor == "claude-code":
        spec = spec.model_copy(update={"executor": "claude-code"})

    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(run_maker, spec),
            timeout=TASK_RUN_TIMEOUT,
        )
        return TaskRunResponse(status="done", output=result.output)
    except asyncio.TimeoutError:
        return TaskRunResponse(status="timeout", error=f"Task exceeded {TASK_RUN_TIMEOUT}s timeout")
    except Exception as e:
        return TaskRunResponse(status="error", error=str(e))


# ── EGM Goldfish Review via API ────────────────────────────────────────────
# Elephant = the long-context caller (Muse) holding project context.
# Goldfish = fresh `claude --print` subprocesses (see orchestrator/egm_review.py),
# each given ONLY the spec doc + source paths, no conversation history.
# NOTE: verbatim upstream EGM skill prompts were NOT imported (execution-risk
# check on the upstream clone, 2026-12-04); the reviewer prompt in
# egm_review.py is a compatible scaffold written for this repo.


class EgmReviewRequest(BaseModel):
    spec_path: str
    source_paths: list[str] = []
    reviewers: int = 3
    cwd: str | None = None


@app.post("/egm/review")
async def egm_review(req: EgmReviewRequest):
    """Run N fresh-subprocess goldfish reviewers over a spec + its sources."""
    if not req.spec_path:
        raise HTTPException(400, "spec_path must not be empty")
    if req.reviewers < 1 or req.reviewers > 10:
        raise HTTPException(400, "reviewers must be between 1 and 10")
    repo_root = Path(__file__).parent.parent.resolve()
    cwd_path = Path(req.cwd).resolve() if req.cwd else repo_root
    try:
        cwd_path.relative_to(repo_root)
    except ValueError:
        raise HTTPException(400, "cwd must be inside the agent-sandbox repo")
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(
                run_egm_review,
                req.spec_path,
                req.source_paths,
                reviewers=req.reviewers,
                cwd=cwd_path,
            ),
            timeout=600,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(503, str(e))
    except asyncio.TimeoutError:
        raise HTTPException(504, "EGM review exceeded 600s timeout")
    return result


@app.get("/session/{session_id}")
def get_session(session_id: str):
    s = sessions.get(session_id)
    if not s:
        raise HTTPException(404, "session not found")
    return s


@app.get("/cost")
def get_cost():
    """Return current routing event count from SQLite decision log."""
    import sqlite3

    decision_log.ensure_schema()
    db = decision_log.get_db_path()
    if not db.exists():
        return {"total_usd": 0.0, "calls": 0}

    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM routing_events WHERE event_type = 'execution_route'"
        ).fetchone()
    finally:
        conn.close()
    return {"total_usd": 0.0, "calls": row[0] if row else 0}


# ── WebSocket ─────────────────────────────────────────────────────────────

@app.websocket("/ws/{session_id}")
async def ws_endpoint(websocket: WebSocket, session_id: str):
    await websocket.accept()
    ws_clients[session_id] = websocket
    try:
        while True:
            await websocket.receive_text()  # keep alive
    except WebSocketDisconnect:
        ws_clients.pop(session_id, None)
