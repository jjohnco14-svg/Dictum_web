#!/usr/bin/env python3
"""
Dictum Web — Production server v5.3
Serves the landing page / editor frontend as static files
and mounts the full Dictum API at /api/*

New in v5.3:
  - /api/generate now accepts `api_endpoint`, `api_format`, and `system` fields
    so any BYOK provider (Anthropic, OpenAI-compat, NVIDIA NIM) works
  - /api/generate-stream: SSE streaming for both Anthropic and OpenAI formats
  - NVIDIA NIM auto-detected from endpoint URL → forces openai format + correct headers
  - GenerateRequest.system: override the system prompt (used by Ask/Plan phases)

Designed for fly.io free tier deployment.
PORT env var overrides default 8080.
"""
import sys
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time

# ── Resolve project root ──────────────────────────────────────────────────
_HERE        = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT   = os.environ.get("DICTUM_REPO", os.path.dirname(_HERE))

# Ensure dictumc/ is importable — works for both Docker and bare-metal Oracle
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
_STATIC_DIR  = os.path.join(_HERE, "static")
_DATA_DIR    = os.environ.get("DICTUM_DATA_DIR", os.path.join(_HERE))
_DB_PATH     = os.path.join(_DATA_DIR, "workspace.db")

# ── Turso (optional) — survives redeploys, works across regions ──────────
# Set TURSO_URL + TURSO_TOKEN env vars to use hosted SQLite instead of /tmp.
# Free tier: 500 databases, 9GB, 1B row reads/month — more than enough.
# If not set, falls back to local SQLite (resets on fly.io redeploy).
_TURSO_URL   = os.environ.get("TURSO_URL", "")
_TURSO_TOKEN = os.environ.get("TURSO_TOKEN", "")
_USE_TURSO   = bool(_TURSO_URL and _TURSO_TOKEN)

if _USE_TURSO:
    try:
        import libsql_experimental as _libsql
        _TURSO_AVAILABLE = True
    except ImportError:
        _TURSO_AVAILABLE = False
        print("[warn] TURSO_URL set but libsql_experimental not installed — falling back to SQLite")
else:
    _TURSO_AVAILABLE = False

sys.path.insert(0, _REPO_ROOT)

try:
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse, Response
    from fastapi.staticfiles import StaticFiles
    from pydantic import BaseModel
    from typing import Optional, List
    import uvicorn
except ImportError:
    print("pip install fastapi uvicorn[standard] pydantic aiofiles")
    sys.exit(1)

# ── Auth + Payments ──────────────────────────────────────────────────────
try:
    from auth import (
        jwt_encode, jwt_decode, google_auth_url, google_exchange_code,
        init_user_table, upsert_user, get_user_by_email,
        check_and_increment_task, APP_BASE_URL as _AUTH_BASE_URL,
    )
    from payments import (
        create_checkout_session, create_portal_session,
        verify_webhook, handle_webhook_event,
        APP_BASE_URL as _PAY_BASE_URL,
    )
    AUTH_AVAILABLE = True
except ImportError as _e:
    print(f"[warn] auth/payments not loaded: {_e}")
    AUTH_AVAILABLE = False

# ── Dictum imports ────────────────────────────────────────────────────────
try:
    from dictumc.transpiler import StdlibTranspiler, Transpiler
    from dictumc.grammar import DictumGrammar
    from dictumc.stdlib_registry import DICTUM_STDLIB_TYPES, STDLIB_ACTION_FAMILIES
    DICTUM_AVAILABLE = True
except ImportError as e:
    print(f"[warn] Dictum package not found ({e}). /transpile and /run will return stub responses.")
    DICTUM_AVAILABLE = False

STDLIB_ROOT = os.path.join(_REPO_ROOT, "stdlib")
NICHE_ROOT  = os.path.join(_REPO_ROOT, "niche")

# ────────────────────────────────────────────────────────────────────────────
# QEMU target table
# ────────────────────────────────────────────────────────────────────────────
_QEMU_TARGETS = {
    "linux": {
        "cc": "gcc", "cxx": "g++", "qemu": None, "sysroot": None,
        "label": "Linux x86-64 (host native)",
    },
    "arm64": {
        "cc": "aarch64-linux-gnu-gcc", "cxx": "aarch64-linux-gnu-g++",
        "qemu": "qemu-aarch64",        "sysroot": "/usr/aarch64-linux-gnu",
        "label": "ARM64 / AArch64",
    },
    "riscv64": {
        "cc": "riscv64-linux-gnu-gcc", "cxx": "riscv64-linux-gnu-g++",
        "qemu": "qemu-riscv64",        "sysroot": "/usr/riscv64-linux-gnu",
        "label": "RISC-V 64-bit",
    },
    "mips": {
        "cc": "mips-linux-gnu-gcc",    "cxx": "mips-linux-gnu-g++",
        "qemu": "qemu-mips",           "sysroot": "/usr/mips-linux-gnu",
        "label": "MIPS big-endian",
    },
    "mipsel": {
        "cc": "mipsel-linux-gnu-gcc",  "cxx": "mipsel-linux-gnu-g++",
        "qemu": "qemu-mipsel",         "sysroot": "/usr/mipsel-linux-gnu",
        "label": "MIPS little-endian",
    },
    "ppc64le": {
        "cc": "powerpc64le-linux-gnu-gcc", "cxx": "powerpc64le-linux-gnu-g++",
        "qemu": "qemu-ppc64le",            "sysroot": "/usr/powerpc64le-linux-gnu",
        "label": "PowerPC 64-bit LE",
    },
}


def _target_available(name: str) -> dict:
    t = _QEMU_TARGETS.get(name)
    if t is None:
        return {"available": False, "reason": "unknown target"}
    if name == "linux":
        ok = shutil.which("gcc") is not None
        return {"available": ok, "reason": None if ok else "gcc not found"}
    cc_ok   = shutil.which(t["cc"])   is not None
    qemu_ok = shutil.which(t["qemu"]) is not None
    if cc_ok and qemu_ok:
        return {"available": True, "reason": None}
    missing = []
    if not cc_ok:   missing.append(t["cc"])
    if not qemu_ok: missing.append(t["qemu"])
    return {"available": False, "reason": f"missing: {', '.join(missing)}"}


def _resolve_target(target: str):
    if target not in _QEMU_TARGETS:
        return _QEMU_TARGETS["linux"], f"Unknown target '{target}', falling back to linux"
    return _QEMU_TARGETS[target], None


# ────────────────────────────────────────────────────────────────────────────
# SQLite workspace
# ────────────────────────────────────────────────────────────────────────────
def _db():
    """Return a DB connection. Uses Turso if configured, local SQLite otherwise."""
    if _USE_TURSO and _TURSO_AVAILABLE:
        conn = _libsql.connect(_TURSO_URL, auth_token=_TURSO_TOKEN)
        # libsql has the same sqlite3 API — the rest of the code is unchanged
    else:
        conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS programs (
            name        TEXT PRIMARY KEY,
            source      TEXT NOT NULL,
            backend     TEXT NOT NULL DEFAULT 'c',
            cpp_std     INTEGER NOT NULL DEFAULT 17,
            saved_at    INTEGER NOT NULL,
            notes       TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.commit()
    if AUTH_AVAILABLE:
        try:
            init_user_table(conn)
            # ── Migration: rename chats_today → tasks_today if needed ──
            cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
            if 'chats_today' in cols and 'tasks_today' not in cols:
                conn.execute("ALTER TABLE users RENAME COLUMN chats_today TO tasks_today")
                conn.execute("ALTER TABLE users RENAME COLUMN chats_reset TO tasks_reset")
                conn.commit()
            elif 'tasks_today' not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN tasks_today REAL DEFAULT 0")
                conn.execute("ALTER TABLE users ADD COLUMN tasks_reset TEXT DEFAULT (date('now'))")
                conn.commit()
        except Exception:
            pass
    return conn


# ────────────────────────────────────────────────────────────────────────────
# Request models
# ────────────────────────────────────────────────────────────────────────────
class TranspileRequest(BaseModel):
    source: str
    backend: str = "c"
    target: str = "linux"
    cpp_standard: int = 17
    stdlib: bool = True
    validate_code: bool = True


class RunRequest(TranspileRequest):
    compile: bool = True


class WorkspaceSaveRequest(BaseModel):
    name: str
    source: str
    backend: str = "c"
    cpp_standard: int = 17
    notes: str = ""


class WorkspaceProgram(BaseModel):
    name: str
    source: str
    backend: str
    cpp_standard: int
    saved_at: int
    notes: str


class GenerateRequest(BaseModel):
    prompt: str = ""
    messages: Optional[List[dict]] = None   # B3: real multi-turn message array
    backend: str = "c"
    cpp_standard: int = 17
    skills: List[str] = []
    # BYOK — v5.2 original fields (Anthropic only)
    api_key: str = ""
    model: str = "claude-sonnet-4-6"
    auto_transpile: bool = True
    # v5.3 additions — multi-provider support
    api_endpoint: str = ""      # e.g. "https://api.anthropic.com" or "https://integrate.api.nvidia.com/v1"
    api_format: str = "anthropic"  # "anthropic" | "openai"
    system: str = ""            # optional system prompt override (Ask/Plan phases bypass skill builder)
    stream: bool = False        # used by generate-stream endpoint


class GrammarCheckRequest(BaseModel):
    source: str
    cursor_pos: int = -1


class ExplainCRequest(BaseModel):
    c_source: str
    api_key: str = ""
    api_endpoint: str = ""
    api_format: str = "anthropic"
    model: str = "claude-sonnet-4-6"


class ActivateRequest(BaseModel):
    token: str


class TranspileWithTraceRequest(TranspileRequest):
    emit_trace: bool = False


class PolyglotWebRequest(BaseModel):
    modules: List[dict]  # [{name, source, backend, safety}]


class ProxyRequest(BaseModel):
    url: str
    method: str = "POST"
    headers: dict = {}
    body: Optional[str] = None


# ────────────────────────────────────────────────────────────────────────────
# App
# ────────────────────────────────────────────────────────────────────────────
app = FastAPI(title="Dictum", version="5.3", docs_url="/api/docs")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Helpers ──────────────────────────────────────────────────────────────────
def _make_transpiler(req: TranspileRequest):
    if not DICTUM_AVAILABLE:
        raise RuntimeError("Dictum package not installed in this environment.")
    kwargs = dict(backend=req.backend, cpp_standard=req.cpp_standard)
    if req.stdlib:
        return StdlibTranspiler(req.source, **kwargs)
    return Transpiler(req.source, **kwargs)


# ── API routes ────────────────────────────────────────────────────────────────

@app.get("/api/health")
def health():
    return {
        "ok": True,
        "dictum_available": DICTUM_AVAILABLE,
        "version": "5.3",
        "targets_available": [
            k for k in _QEMU_TARGETS
            if _target_available(k)["available"]
        ],
    }


@app.get("/api/targets")
def list_targets():
    result = []
    for name, t in _QEMU_TARGETS.items():
        avail = _target_available(name)
        result.append({
            "id":        name,
            "label":     t["label"],
            "cc":        t["cc"],
            "qemu":      t["qemu"],
            "available": avail["available"],
            "reason":    avail["reason"],
        })
    return {"targets": result}


@app.post("/api/transpile")
def transpile(req: TranspileRequest):
    try:
        t = _make_transpiler(req)
        result = t.run(validate=req.validate_code)
        return {
            "ok": True,
            "code": result.get("code", ""),
            "warnings": result.get("warnings", []),
            "summary": result.get("summary", ""),
            "stdlib_headers": result.get("stdlib_headers", []),
        }
    except Exception as e:
        return {"ok": False, "error": str(e), "code": "", "warnings": []}


@app.post("/api/run")
def run(req: RunRequest):
    transpile_result = transpile(req)
    if not transpile_result["ok"]:
        return transpile_result
    if not req.compile:
        return transpile_result

    tgt, tgt_warning = _resolve_target(req.target)
    warnings = list(transpile_result.get("warnings", []))
    if tgt_warning:
        warnings.append(tgt_warning)

    avail = _target_available(req.target if req.target in _QEMU_TARGETS else "linux")
    if not avail["available"]:
        return {
            "ok": False,
            "error": (
                f"Target '{req.target}' unavailable on this server.\n"
                f"Reason: {avail['reason']}\n\n"
                "Free tier supports Linux x86-64. "
                "Upgrade to Pro for all QEMU cross-compilation targets."
            ),
            "code": transpile_result["code"],
            "warnings": warnings,
        }

    code = transpile_result["code"]
    ext  = ".cpp" if req.backend.lower() in ("cpp", "c++") else ".c"
    compiler = tgt["cxx"] if ext == ".cpp" else tgt["cc"]

    with tempfile.TemporaryDirectory() as tmpdir:
        src_path = os.path.join(tmpdir, f"program{ext}")
        bin_path = os.path.join(tmpdir, "program")
        with open(src_path, "w", encoding="utf-8") as f:
            f.write(code)

        compile_cmd = [
            compiler, src_path, "-o", bin_path,
            f"-I{STDLIB_ROOT}", f"-I{NICHE_ROOT}",
            f"-L{STDLIB_ROOT}", "-lpthread", "-lm",
        ]
        if ext == ".cpp":
            compile_cmd += [f"-std=c++{req.cpp_standard}"]
        else:
            compile_cmd += ["-std=c11"]

        if tgt["qemu"] is not None:
            compile_cmd += ["-static"]

        try:
            cp = subprocess.run(compile_cmd, capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "Compilation timed out (30s)", "code": code, "warnings": warnings}

        if cp.returncode != 0:
            return {"ok": False, "error": cp.stderr, "code": code, "warnings": warnings}

        run_cmd = [bin_path] if tgt["qemu"] is None else (
            [tgt["qemu"]] +
            (["-L", tgt["sysroot"]] if tgt["sysroot"] and os.path.isdir(tgt["sysroot"]) else []) +
            [bin_path]
        )

        try:
            rp = subprocess.run(run_cmd, capture_output=True, text=True, timeout=10)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "Execution timed out (10s)", "code": code, "warnings": warnings}

        return {
            "ok": True,
            "code": code,
            "output": rp.stdout,
            "stderr": rp.stderr,
            "exit_code": rp.returncode,
            "warnings": warnings,
            "target": req.target,
            "target_label": tgt["label"],
        }


# ── Workspace ────────────────────────────────────────────────────────────────

@app.post("/api/workspace/{name}")
def workspace_save(name: str, req: WorkspaceSaveRequest,
                   authorization: str = Header(default="")):
    # Server-side free tier limit (10 programs)
    FREE_LIMIT = 10
    token = authorization.removeprefix("Bearer ").strip()
    user = jwt_decode(token) if (token and AUTH_AVAILABLE) else None
    tier = user.get("tier", "free") if user else "free"
    if not name or len(name) > 128:
        raise HTTPException(400, "name must be 1–128 characters")
    if not req.source.strip():
        raise HTTPException(400, "source cannot be empty")
    conn = _db()
    if tier == "free":
        count = conn.execute("SELECT COUNT(*) FROM programs").fetchone()[0]
        if count >= FREE_LIMIT:
            raise HTTPException(status_code=403, detail={
                "error": f"Free tier allows {FREE_LIMIT} saved programs. Upgrade to Pro for unlimited.",
                "limit": FREE_LIMIT, "tier": "free"
            })
    try:
        conn.execute("""
            INSERT INTO programs (name, source, backend, cpp_std, saved_at, notes)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                source   = excluded.source,
                backend  = excluded.backend,
                cpp_std  = excluded.cpp_std,
                saved_at = excluded.saved_at,
                notes    = excluded.notes
        """, (name, req.source, req.backend, req.cpp_standard, int(time.time()), req.notes))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "name": name}


@app.get("/api/workspace/{name}")
def workspace_load(name: str):
    conn = _db()
    try:
        row = conn.execute(
            "SELECT name,source,backend,cpp_std,saved_at,notes FROM programs WHERE name=?",
            (name,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        raise HTTPException(404, f"Program '{name}' not found")
    return WorkspaceProgram(
        name=row[0], source=row[1], backend=row[2],
        cpp_standard=row[3], saved_at=row[4], notes=row[5]
    )


@app.get("/api/workspace")
def workspace_list():
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT name,source,backend,cpp_std,saved_at,notes FROM programs ORDER BY saved_at DESC"
        ).fetchall()
    finally:
        conn.close()
    return [
        WorkspaceProgram(
            name=r[0], source=r[1], backend=r[2],
            cpp_standard=r[3], saved_at=r[4], notes=r[5]
        )
        for r in rows
    ]


@app.delete("/api/workspace/{name}")
def workspace_delete(name: str):
    conn = _db()
    try:
        cur = conn.execute("DELETE FROM programs WHERE name=?", (name,))
        conn.commit()
        deleted = cur.rowcount > 0
    finally:
        conn.close()
    if not deleted:
        raise HTTPException(404, f"Program '{name}' not found")
    return {"ok": True, "deleted": name}


# ── B1: Tier activation ──────────────────────────────────────────────────────

_VALID_PRO_TOKENS = {
    # In production replace with Stripe webhook validation or DB lookup
    "DICTUM-PRO-DEMO": "pro",
}

def _load_trial_tokens():
    """Re-hydrate time-limited trial tokens from SQLite so they survive restarts."""
    try:
        conn = _get_db()
        conn.execute("""CREATE TABLE IF NOT EXISTS trials (
            email TEXT PRIMARY KEY, token TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            expires_at TEXT)""")
        rows = conn.execute(
            "SELECT token FROM trials WHERE expires_at > datetime('now')"
        ).fetchall()
        for (tok,) in rows:
            _VALID_PRO_TOKENS[tok] = "pro"
    except Exception:
        pass  # DB may not exist yet on first start

_load_trial_tokens()

@app.post("/api/activate")
def activate(req: ActivateRequest):
    _load_trial_tokens()  # refresh in case new trials were issued
    token = req.token.strip().upper()
    tier = _VALID_PRO_TOKENS.get(token)
    if tier:
        return {"ok": True, "tier": tier}
    return {"ok": False, "error": "Invalid or expired activation code"}


# ── G5: Transpile with validator trace ──────────────────────────────────────

@app.post("/api/transpile-trace")
def transpile_trace(req: TranspileWithTraceRequest):
    try:
        t = _make_transpiler(req)
        result = t.run(validate=req.validate_code)
        trace = []
        if req.emit_trace:
            # Pull validator events if available
            validator = getattr(t, '_last_validator', None)
            if validator and hasattr(validator, 'events'):
                for ev in validator.events:
                    trace.append({
                        "line": getattr(ev, 'line', 0),
                        "event": getattr(ev, 'event_type', 'check'),
                        "detail": str(ev),
                    })
        return {
            "ok": True,
            "code": result.get("code", ""),
            "warnings": result.get("warnings", []),
            "summary": result.get("summary", ""),
            "stdlib_headers": result.get("stdlib_headers", []),
            "trace": trace,
        }
    except Exception as e:
        return {"ok": False, "error": str(e), "code": "", "warnings": [], "trace": []}


# ── G4: Polyglot web endpoint ────────────────────────────────────────────────

@app.post("/api/polyglot")
def polyglot_web(req: PolyglotWebRequest):
    try:
        from dictumc.polyglot_parser import PolyglotParser
        from dictumc.linker.polyglot_linker import PolyglotLinker

        outputs = {}
        errors = []
        for mod in req.modules:
            name   = mod.get("name", "module")
            source = mod.get("source", "")
            backend = mod.get("backend", "c")
            try:
                tr_req = TranspileRequest(
                    source=source, backend=backend,
                    cpp_standard=17, stdlib=True, validate_code=True,
                )
                result = transpile(tr_req)
                outputs[name] = {"ok": result.get("ok"), "code": result.get("code",""),
                                  "error": result.get("error","")}
            except Exception as e:
                outputs[name] = {"ok": False, "code": "", "error": str(e)}
                errors.append(f"{name}: {e}")

        # Simple Makefile generation for multi-module build
        makefile_lines = ["# Auto-generated by Dictum polyglot build", "all:"]
        obj_list = []
        for mod in req.modules:
            name = mod.get("name", "module")
            ext = ".cpp" if mod.get("backend","c") in ("cpp","c++") else ".c"
            obj = f"{name}.o"
            obj_list.append(obj)
            std_flag = "-std=c++17" if ext == ".cpp" else "-std=c11"
            compiler = "$(CXX)" if ext == ".cpp" else "$(CC)"
            makefile_lines.append(f"\t{compiler} {std_flag} -c {name}{ext} -o {obj}")
        makefile_lines.append(f"\t$(CC) {' '.join(obj_list)} -o program -lpthread -lm")
        makefile_lines.extend(["", "CC=gcc", "CXX=g++"])

        return {
            "ok": len(errors) == 0,
            "modules": outputs,
            "makefile": "\n".join(makefile_lines),
            "errors": errors,
        }
    except Exception as e:
        return {"ok": False, "modules": {}, "makefile": "", "errors": [str(e)]}


# ── V2: Grammar check endpoint ───────────────────────────────────────────────
#
# Uses the real DictumGrammar state machine to:
#   1. Re-feed every token up to cursor_pos, advancing grammar state
#   2. Call grammar.get_valid_tokens() for the real next-token set
#   3. Return structured errors with line/col from the parser
#
# The grammar state machine is the source of truth — valid_next comes
# directly from DictumGrammar._VALID_TOKENS[current_state], not hardcoded lists.

@app.post("/api/grammar-check")
def grammar_check(req: GrammarCheckRequest):
    try:
        from dictumc.grammar import DictumGrammar, resync_from_source
        from dictumc.lexer import Lexer, TokenType
        from dictumc.parser import Parser
        import re as _re

        # Slice to cursor if requested.
        # Strip any trailing partial word so the grammar state reflects
        # the position *before* the word being typed — that's what drives
        # autocomplete.  E.g. "keep Name as te" → slice before "te" so
        # grammar is in KEEP_TYPE and valid_next contains type words.
        source = req.source
        if req.cursor_pos >= 0:
            source = source[:req.cursor_pos]

        import re as _re
        # Capture the partial word the user is currently typing (if any)
        partial_word_match = _re.search(r'([a-zA-Z_][a-zA-Z0-9_]*)$', source)
        partial_word = partial_word_match.group(1) if partial_word_match else ''
        # Feed grammar up to just before the partial word
        source_for_grammar = source[:-len(partial_word)] if partial_word else source

        # ── Step 1: re-feed tokens into grammar to advance state machine ──
        # The Dictum lexer emits all alphanumeric tokens as WORD (it does not
        # distinguish keywords from identifiers at the lexer level).  The grammar's
        # feed_token() uses token_type == "IDENTIFIER" to mean "user-defined name"
        # vs token_type == "WORD" for keywords.  We recover that distinction by
        # checking whether the token text is in DictumGrammar.KEYWORDS: if it is,
        # feed as "WORD"; if not, feed as "IDENTIFIER".
        grammar = DictumGrammar(strict=False)
        try:
            lexer = Lexer(source_for_grammar)
            tokens = list(lexer.tokenize())

            for tok in tokens:
                ttype = tok.type.name if hasattr(tok.type, 'name') else str(tok.type)
                val   = str(tok.value) if tok.value is not None else ""

                if ttype == "NEWLINE":
                    feed_type = "NEWLINE"
                elif ttype == "INDENT":
                    feed_type = "INDENT"
                elif ttype == "DEDENT":
                    feed_type = "DEDENT"
                elif ttype == "STRING":
                    feed_type = "STRING"
                elif ttype in ("INT", "FLOAT", "NUMBER"):
                    feed_type = "NUMBER"
                elif ttype == "EOF":
                    break
                elif ttype == "WORD":
                    # Distinguish user identifiers from grammar keywords
                    if val in DictumGrammar.KEYWORDS or val in DictumGrammar.TYPE_WORDS:
                        feed_type = "WORD"
                    else:
                        feed_type = "IDENTIFIER"
                else:
                    feed_type = "WORD"

                grammar.feed_token(val, feed_type, strict=False)

            current_state = grammar.current().name

        except Exception as feed_err:
            # Grammar feed itself shouldn't raise in non-strict mode,
            # but guard anyway
            pass

        # ── Step 2: get real valid_next from grammar state machine ──
        raw_valid = grammar.get_valid_tokens()
        # Filter out internal sentinel tokens; keep human-readable keywords
        valid_next = sorted([
            t for t in raw_valid
            if not t.startswith('<') and t.strip()
        ])
        # Always include the meta-tokens so frontend knows what categories are valid
        meta = [t for t in raw_valid if t.startswith('<') and t not in ('<NEWLINE>', '<INDENT>', '<DEDENT>')]
        valid_next = valid_next + meta  # keywords first, then <IDENTIFIER> etc.

        # ── Step 3: attempt a full parse for structured error extraction ──
        # Wire grammar into Parser so every consumed token also advances
        # the state machine — this is what parse_with_grammar() does.
        try:
            grammar2 = DictumGrammar(strict=False)
            lexer2 = Lexer(source)
            tokens2 = list(lexer2.tokenize())
            parser = Parser(tokens2, grammar=grammar2)
            parser.parse()
            # Parse succeeded — no errors
        except SyntaxError as syn:
            err_msg = str(syn)
            lc = _re.search(r"line\s+(\d+)[^\d]*col(?:umn)?\s*(\d+)", err_msg, _re.I)
            # Also try "line N" without col
            ln_only = _re.search(r"line\s+(\d+)", err_msg, _re.I)
            errors.append({
                "line": int(lc.group(1)) if lc else (int(ln_only.group(1)) if ln_only else 1),
                "col":  int(lc.group(2)) if lc else 1,
                "message": err_msg[:300],
                "expected": valid_next[:12],  # hint the first 12 valid tokens
            })
        except Exception as parse_err:
            err_msg = str(parse_err)
            lc = _re.search(r"line\s+(\d+)[^\d]*(\d+)", err_msg, _re.I)
            errors.append({
                "line": int(lc.group(1)) if lc else 1,
                "col":  int(lc.group(2)) if lc else 1,
                "message": err_msg[:300],
                "expected": valid_next[:12],
            })

        return {
            "ok": True,
            "errors": errors,
            "valid_next": valid_next,
            "grammar_state": current_state,
            "block_depth": grammar.block_depth,
            "partial_word": partial_word,
        }
    except Exception as e:
        import traceback
        return {"ok": False, "errors": [], "valid_next": [], "error": str(e),
                "traceback": traceback.format_exc()[-500:]}


# ── V4: Explain C endpoint ───────────────────────────────────────────────────

@app.post("/api/explain-c")
def explain_c(req: ExplainCRequest):
    import urllib.request as _ureq
    import json as _json

    api_key = req.api_key.strip() or os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key and not req.api_endpoint:
        return {"ok": False, "error": "No API key configured"}

    system_prompt = """You are a C/C++ systems expert and Dictum language teacher.
When given C or C++ code, you:
1. Explain what it does in plain English (2-4 sentences)
2. Identify any unsafe patterns (raw pointer arithmetic, unchecked casts, manual memory, setjmp/longjmp)
3. Translate it to equivalent Dictum code where possible (use ```dictum blocks)
4. Note ownership/lifetime observations in 1-2 lines

Respond ONLY as valid JSON with these exact fields:
{
  "explanation": "...",
  "unsafe_patterns": ["...", "..."],
  "dictum_equivalent": "...dictum code..." or null,
  "ownership_notes": ["...", "..."]
}
No preamble. No markdown fences around the JSON itself."""

    # Build request using existing provider logic
    gen_req = type('R', (), {
        'prompt': '', 'messages': [{"role": "user", "content": f"Explain this C code:\n\n```c\n{req.c_source}\n```"}],
        'api_key': req.api_key, 'api_endpoint': req.api_endpoint,
        'api_format': req.api_format, 'model': req.model,
        'system': system_prompt, 'skills': [], 'backend': 'c',
        'cpp_standard': 17, 'stream': False,
    })()

    try:
        url, headers, payload, effective_format, _ = _resolve_provider(gen_req)
        payload_bytes = _json.dumps(payload).encode()
        api_req_obj = _ureq.Request(url, data=payload_bytes, headers=headers, method="POST")
        with _ureq.urlopen(api_req_obj, timeout=60) as resp:
            body = _json.loads(resp.read())

        if effective_format == "anthropic":
            full_text = "".join(b["text"] for b in body.get("content", []) if b.get("type") == "text")
        else:
            choices = body.get("choices", [])
            full_text = choices[0].get("message", {}).get("content", "") if choices else ""

        # Strip json fences if model adds them
        clean = full_text.strip()
        if clean.startswith("```"):
            clean = clean.split("```")[1]
            if clean.startswith("json"):
                clean = clean[4:]
        parsed = _json.loads(clean.strip())
        return {"ok": True, **parsed}
    except Exception as e:
        return {"ok": False, "error": str(e),
                "explanation": "", "unsafe_patterns": [],
                "dictum_equivalent": None, "ownership_notes": []}


# ── CORS Proxy ───────────────────────────────────────────────────────────────
# Routes browser→server to bypass CORS (e.g. NVIDIA NIM, direct Anthropic from browsers)

@app.post("/api/proxy")
async def cors_proxy(req: ProxyRequest, request: Request):
    import urllib.request as ureq
    import urllib.error
    from urllib.parse import urlparse
    import ipaddress

    parsed = urlparse(req.url)
    host = parsed.hostname or ""
    client_host = request.client.host if request.client else ""
    is_internal_client = client_host in ("127.0.0.1", "::1", "localhost")

    try:
        addr = ipaddress.ip_address(host)
        if addr.is_private and not is_internal_client:
            raise HTTPException(403, "Proxying to private IP addresses is not allowed")
    except ValueError:
        pass

    body_bytes = req.body.encode("utf-8") if req.body else None
    headers = {k: v for k, v in req.headers.items()}
    headers.setdefault("Content-Type", "application/json")

    upstream = ureq.Request(req.url, data=body_bytes, headers=headers, method=req.method.upper())

    try:
        with ureq.urlopen(upstream, timeout=90) as resp:
            response_body = resp.read()
            content_type  = resp.headers.get("Content-Type", "application/json")
        return Response(content=response_body, media_type=content_type)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        return Response(content=body, status_code=e.code, media_type="application/json")
    except urllib.error.URLError as e:
        raise HTTPException(502, f"Upstream request failed: {e.reason}")
    except Exception as e:
        raise HTTPException(500, str(e))


# ── Generate helpers ─────────────────────────────────────────────────────────

_SKILLS_ROOT = os.path.join(_REPO_ROOT, "industry_skills")
_SKILL_FILES = {
    "general":    "SKILL_GENERAL.md",
    "syntax":     "DICTUM_SYNTAX.md",
    "medical":    "SKILL_MEDICAL.md",
    "embedded":   "SKILL_EMBEDDED.md",
    "automotive": "SKILL_AUTOMOTIVE.md",
    "aerospace":  "SKILL_AEROSPACE.md",
    "edgeai":     "SKILL_EDGEAI.md",
}


def _load_skill(sid: str) -> str:
    fname = _SKILL_FILES.get(sid.lower(), "")
    if not fname:
        return ""
    path = os.path.join(_SKILLS_ROOT, fname)
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def _build_system_prompt(skills: List[str]) -> str:
    parts = ["""You are a Dictum code generation assistant.
Dictum is an AI-native systems programming language that compiles to C11 or C++17/20/23.

Follow this four-step pipeline:
1. PLAN    — list shapes, modules, actions, control flow, error paths
2. VERIFY  — run syntax checklist mentally
3. CODE    — emit valid Dictum in a ```dictum block
4. COMPILE — show the dictumc CLI command to validate and build

Never emit raw C. Always use Dictum syntax. Never hardcode credentials.
"""]
    for sid in (["syntax", "general"] + skills):
        content = _load_skill(sid)
        if content:
            parts.append(f"---\n# SKILL: {sid.upper()}\n\n{content[:6000]}")
    return "\n\n".join(parts)


def _extract_dictum(text: str) -> str:
    import re
    m = re.search(r"```(?:dictum|dict)\s*\n(.*?)```", text, re.DOTALL)
    if m:
        return m.group(1).strip()
    m = re.search(r"(program\s+\w+:.*?end\s+program)", text, re.DOTALL)
    return m.group(1).strip() if m else ""


def _resolve_provider(req: GenerateRequest):
    """
    Returns (url, headers, payload_dict, effective_format).
    Handles Anthropic, OpenAI-compatible, and NVIDIA NIM automatically.
    NIM is detected from the endpoint URL and forces openai format.
    Falls back to Anthropic-only behaviour when no api_endpoint is given
    (backwards-compatible with the original v5.2 server).
    """
    import json as _json

    api_key      = req.api_key.strip() or os.environ.get("ANTHROPIC_API_KEY", "")
    api_endpoint = req.api_endpoint.strip()
    system_text  = req.system.strip() if req.system.strip() else _build_system_prompt(req.skills)

    # ── Detect NVIDIA NIM ──────────────────────────────────────────────────
    is_nim = bool(api_endpoint) and (
        "nvidia.com" in api_endpoint or
        "nim" in api_endpoint.lower()
    )
    # OpenRouter has a non-standard path: openrouter.ai/api/v1/...
    # We detect it so we don't mangle the URL.
    is_openrouter = bool(api_endpoint) and "openrouter.ai" in api_endpoint

    # ── Determine effective format ─────────────────────────────────────────
    if is_nim:
        effective_format = "openai"
    elif api_endpoint:
        effective_format = req.api_format.strip().lower()
        if effective_format not in ("openai", "anthropic"):
            effective_format = "anthropic"
    else:
        # Legacy: no endpoint given → Anthropic default
        effective_format = "anthropic"
        api_endpoint = "https://api.anthropic.com"

    # ── Build URL ──────────────────────────────────────────────────────────
    # Normalise: strip trailing slash and any existing known path suffixes
    # so that https://api.openai.com/v1, https://api.openai.com/v1/,
    # https://api.openai.com/v1/chat/completions, and https://api.openai.com
    # all resolve to the same correct final URL.
    _base = api_endpoint.rstrip("/")

    if is_openrouter:
        # OpenRouter path: https://openrouter.ai/api/v1/chat/completions
        # Strip everything after the host, then add the correct path
        from urllib.parse import urlparse as _urlparse
        _parsed = _urlparse(_base)
        _origin = f"{_parsed.scheme}://{_parsed.netloc}"
        url = _origin + "/api/v1/chat/completions"
    else:
        # Standard: strip any known path suffix, then append the correct one
        for _suffix in ("/v1/chat/completions", "/v1/messages", "/chat/completions",
                        "/messages", "/v1"):
            if _base.endswith(_suffix):
                _base = _base[: -len(_suffix)]
                break

        if effective_format == "anthropic":
            url = _base + "/v1/messages"
        else:  # openai / nim
            url = _base + "/v1/chat/completions"

    # ── Build headers ──────────────────────────────────────────────────────
    if effective_format == "anthropic":
        headers = {
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
    else:  # openai / nim
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }

    # ── Build message list (B3: use messages array if provided) ──────────────
    if req.messages:
        msg_list = req.messages
    else:
        prompt_text = req.prompt or ""
        msg_list = [{"role": "user", "content": prompt_text}]

    # ── Build payload ──────────────────────────────────────────────────────
    if effective_format == "anthropic":
        payload = {
            "model": req.model,
            "max_tokens": 4096,
            "system": system_text,
            "messages": msg_list,
        }
    else:
        payload = {
            "model": req.model,
            "max_tokens": 4096,
            "messages": [{"role": "system", "content": system_text}] + msg_list,
        }

    return url, headers, payload, effective_format, api_key


# ── /api/generate (non-streaming, backwards compatible) ──────────────────────

@app.post("/api/generate")
def generate(req: GenerateRequest, _=Depends(_enforce_chat_limit)):
    import urllib.request, json

    if not req.api_key.strip() and not os.environ.get("ANTHROPIC_API_KEY", "") and not req.api_endpoint:
        return {
            "ok": False,
            "error": "No API key. Enter your key in Settings → API Key.",
        }

    try:
        url, headers, payload, effective_format, _ = _resolve_provider(req)
    except Exception as e:
        return {"ok": False, "error": str(e)}

    payload_bytes = json.dumps(payload).encode()

    # Debug: log the resolved URL so misconfigurations are visible in server logs
    print(f"[generate] provider={effective_format} url={url} model={req.model} "
          f"endpoint_in={req.api_endpoint!r}", flush=True)

    api_req = urllib.request.Request(url, data=payload_bytes, headers=headers, method="POST")

    try:
        with urllib.request.urlopen(api_req, timeout=90) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        err_body = e.read().decode()[:500]
        print(f"[generate] HTTP {e.code} from {url}: {err_body[:200]}", flush=True)
        return {"ok": False, "error": f"API error {e.code}: {err_body[:300]}",
                "debug_url": url, "debug_format": effective_format}
    except Exception as e:
        return {"ok": False, "error": str(e)}

    # Extract text from response (both formats)
    if effective_format == "anthropic":
        full_text = "".join(
            b["text"] for b in body.get("content", []) if b.get("type") == "text"
        )
    else:  # openai / nim
        choices = body.get("choices", [])
        full_text = choices[0].get("message", {}).get("content", "") if choices else ""

    if not full_text:
        return {"ok": False, "error": "Empty response from API", "message": ""}

    dictum_code = _extract_dictum(full_text)
    result = {"ok": True, "message": full_text, "dictum": dictum_code, "c": "", "warnings": []}

    if req.auto_transpile and dictum_code:
        tr = transpile(TranspileRequest(
            source=dictum_code, backend=req.backend,
            cpp_standard=req.cpp_standard, stdlib=True, validate_code=True,
        ))
        result["transpile_ok"] = tr.get("ok", False)
        result["c"]            = tr.get("code", "")
        result["warnings"]     = tr.get("warnings", [])
        if not tr.get("ok"):
            result["transpile_error"] = tr.get("error", "")

    return result


# ── /api/generate-stream (SSE streaming) ─────────────────────────────────────

@app.post("/api/generate-stream")
async def generate_stream(req: GenerateRequest, _=Depends(_enforce_chat_limit)):
    """
    SSE streaming endpoint.  Supports:
    - Anthropic Messages API (stream:true)  → delta.text events
    - OpenAI Chat Completions (stream:true) → choices[0].delta.content
    - NVIDIA NIM (openai-compatible)

    Each SSE event: data: {"text": "..."}\n\n
    Terminated with: data: [DONE]\n\n

    Falls back to a single non-streaming request if the provider doesn't
    support SSE (returns the full text as one chunk then [DONE]).
    """
    import json as _json

    if not req.api_key.strip() and not os.environ.get("ANTHROPIC_API_KEY", ""):
        async def _err():
            yield f'data: {_json.dumps({"error": "No API key"})}\n\n'
            yield "data: [DONE]\n\n"
        return StreamingResponse(_err(), media_type="text/event-stream")

    try:
        url, headers, payload, effective_format, _ = _resolve_provider(req)
    except Exception as e:
        async def _err2():
            yield f'data: {_json.dumps({"error": str(e)})}\n\n'
            yield "data: [DONE]\n\n"
        return StreamingResponse(_err2(), media_type="text/event-stream")

    # Add stream:true to payload
    stream_payload = dict(payload)
    stream_payload["stream"] = True
    payload_bytes = _json.dumps(stream_payload).encode()

    async def _stream_gen():
        import asyncio
        import threading
        import queue as _queue
        import urllib.request as _ureq
        import urllib.error as _uerr

        q: _queue.Queue = _queue.Queue()

        print(f"[generate-stream] provider={effective_format} url={url} model={req.model}", flush=True)

        def _do_request():
            try:
                req_obj = _ureq.Request(url, data=payload_bytes, headers=headers, method="POST")
                with _ureq.urlopen(req_obj, timeout=120) as resp:
                    for raw_line in resp:
                        line = raw_line.decode("utf-8", errors="replace").rstrip("\n\r")
                        if line.startswith("data: "):
                            data_str = line[6:].strip()
                            if data_str == "[DONE]":
                                q.put(None)
                                return
                            try:
                                parsed = _json.loads(data_str)
                                delta = ""
                                # Anthropic SSE
                                if parsed.get("type") == "content_block_delta":
                                    delta = parsed.get("delta", {}).get("text", "")
                                # OpenAI / NIM SSE
                                elif "choices" in parsed:
                                    delta = parsed["choices"][0].get("delta", {}).get("content", "") or ""
                                if delta:
                                    q.put(_json.dumps({"text": delta}))
                            except _json.JSONDecodeError:
                                pass
                q.put(None)
            except _uerr.HTTPError as e:
                err_body = e.read().decode("utf-8", errors="replace")[:400]
                q.put(_json.dumps({"error": f"HTTP {e.code}: {err_body}"}))
                q.put(None)
            except Exception as e:
                q.put(_json.dumps({"error": str(e)}))
                q.put(None)

        t = threading.Thread(target=_do_request, daemon=True)
        t.start()

        while True:
            try:
                item = q.get(timeout=0.05)
            except _queue.Empty:
                await asyncio.sleep(0.01)
                continue
            if item is None:
                yield "data: [DONE]\n\n"
                break
            yield f"data: {item}\n\n"

    return StreamingResponse(
        _stream_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── Static files (index.html) ──────────────────────────────────────────────

if os.path.isdir(_STATIC_DIR):
    app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")


@app.get("/", response_class=HTMLResponse)
@app.get("/{full_path:path}", response_class=HTMLResponse)
def serve_spa(full_path: str = ""):
    index = os.path.join(_STATIC_DIR, "index.html")
    if not os.path.exists(index):
        return HTMLResponse(
            "<h1>Dictum Web</h1>"
            "<p>index.html not found in /static. "
            "Copy dictum-web/index.html to /app/static/index.html</p>",
            status_code=503
        )
    with open(index, encoding="utf-8") as f:
        html = f.read().replace(
            "window.DICTUM_API || 'http://localhost:8080'",
            "window.DICTUM_API || ''"
        )
    return HTMLResponse(html)


# ────────────────────────────────────────────────────────────────────────────
# Entry
# ────────────────────────────────────────────────────────────────────────────

# ── Analytics endpoint ────────────────────────────────────────────────────────
# Fire-and-forget event logging. Stores to SQLite analytics table.
# No PII stored — only event name, tier, timestamp, and anonymous metadata.

class AnalyticsEvent(BaseModel):
    event: str
    tier: str = "free"
    ts: int = 0
    skill: str = ""
    backend: str = ""
    email_domain: str = ""

@app.post("/api/analytics")
async def analytics(ev: AnalyticsEvent):
    try:
        conn = _get_db()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS analytics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event TEXT, tier TEXT, ts INTEGER,
                skill TEXT, backend TEXT, email_domain TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            )""")
        conn.execute(
            "INSERT INTO analytics (event,tier,ts,skill,backend,email_domain) VALUES (?,?,?,?,?,?)",
            (ev.event, ev.tier, ev.ts, ev.skill, ev.backend, ev.email_domain)
        )
        conn.commit()
    except Exception:
        pass  # never block the client
    return {"ok": True}

@app.get("/api/analytics/summary")
def analytics_summary():
    """Owner-facing endpoint: returns event counts for the last 30 days."""
    try:
        conn = _get_db()
        conn.execute("""CREATE TABLE IF NOT EXISTS analytics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event TEXT, tier TEXT, ts INTEGER,
            skill TEXT, backend TEXT, email_domain TEXT,
            created_at TEXT DEFAULT (datetime('now')))""")
        rows = conn.execute("""
            SELECT event, tier, count(*) as n
            FROM analytics
            WHERE created_at >= datetime('now', '-30 days')
            GROUP BY event, tier
            ORDER BY n DESC
        """).fetchall()
        totals = conn.execute("""
            SELECT
                count(*) as total_events,
                sum(case when tier='pro' then 1 else 0 end) as pro_events,
                sum(case when event='run_click' then 1 else 0 end) as runs,
                sum(case when event='trial_start' then 1 else 0 end) as trials,
                sum(case when event='share_click' then 1 else 0 end) as shares
            FROM analytics WHERE created_at >= datetime('now', '-30 days')
        """).fetchone()
        return {
            "ok": True,
            "period": "last_30_days",
            "totals": dict(totals) if totals else {},
            "breakdown": [{"event": r[0], "tier": r[1], "count": r[2]} for r in rows],
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ── Trial endpoint ─────────────────────────────────────────────────────────────
# Issues a time-limited Pro trial token for a given email.
# In production: send token by email. Here: return it directly (demo mode).

import hashlib, time as _time

class TrialRequest(BaseModel):
    email: str

@app.post("/api/trial")
def start_trial(req: TrialRequest):
    email = req.email.strip().lower()
    if not email or "@" not in email:
        return {"ok": False, "error": "Invalid email"}

    try:
        conn = _get_db()
        conn.execute("""CREATE TABLE IF NOT EXISTS trials (
            email TEXT PRIMARY KEY,
            token TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            expires_at TEXT
        )""")

        # Check if already trialled
        existing = conn.execute(
            "SELECT token FROM trials WHERE email=?", (email,)
        ).fetchone()
        if existing:
            return {"ok": False, "error": "Trial already used for this email. Contact hello@dictum-lang.dev for Pro access."}

        # Generate a deterministic but unguessable token
        seed = f"trial-{email}-{int(_time.time() // 86400)}-dictum-secret"
        token = "DICTUM-TRIAL-" + hashlib.sha256(seed.encode()).hexdigest()[:12].upper()

        conn.execute(
            "INSERT OR IGNORE INTO trials (email, token, expires_at) VALUES (?, ?, datetime('now', '+7 days'))",
            (email, token)
        )
        conn.commit()

        # Register the token so /api/activate accepts it
        _VALID_PRO_TOKENS[token] = "pro"

        return {"ok": True, "token": token, "expires_in_days": 7}

    except Exception as e:
        return {"ok": False, "error": str(e)}


# ── Embed endpoint ─────────────────────────────────────────────────────────────
# Returns metadata for a shared program hash (title, description).
# Used by Open Graph meta tags when the share URL is pasted in Slack/Twitter.

@app.get("/api/share/meta")
def share_meta(hash: str = ""):
    """Lightweight — just validates the hash is well-formed."""
    if not hash or len(hash) > 4096:
        return {"ok": False}
    return {"ok": True, "title": "Dictum Program", "description": "View and run this Dictum program"}




# ═══════════════════════════════════════════════════════════════════════════════
# AUTH ROUTES
# ═══════════════════════════════════════════════════════════════════════════════

from fastapi import Header, Depends
from fastapi.responses import RedirectResponse

def get_current_user(authorization: str = Header(default="")):
    """FastAPI dependency — extracts and validates JWT from Authorization header."""
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        return None
    return jwt_decode(token) if AUTH_AVAILABLE else None

def require_user(user=Depends(get_current_user)):
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user

@app.get("/api/auth/google")
def auth_google():
    """Redirect user to Google consent screen."""
    if not AUTH_AVAILABLE:
        return {"error": "Auth not configured"}
    url = google_auth_url(state="dictum")
    return RedirectResponse(url=url)

@app.get("/api/auth/google/callback")
def auth_google_callback(code: str = "", error: str = ""):
    """Handle Google OAuth callback. Issues JWT and redirects to app."""
    if error or not code:
        return RedirectResponse(url="/?auth=error")
    try:
        info = google_exchange_code(code)
        if not info or not info.get("email"):
            return RedirectResponse(url="/?auth=error")
        conn = _db()
        user = upsert_user(conn, info)
        token = jwt_encode({
            "sub":     user["email"],
            "email":   user["email"],
            "name":    user["name"],
            "picture": user["picture"],
            "tier":    user["tier"],
            "uid":     user["id"],
        })
        return RedirectResponse(url=f"/?token={token}")
    except Exception as e:
        print(f"[auth] callback error: {e}")
        return RedirectResponse(url="/?auth=error")

@app.get("/api/auth/me")
def auth_me(user=Depends(get_current_user)):
    """Return current user info. Returns 401 if not logged in."""
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    # Re-fetch from DB for fresh tier/chat count
    conn = _db()
    db_user = get_user_by_email(conn, user["email"]) if AUTH_AVAILABLE else None
    if db_user:
        return {
            "email":      db_user["email"],
            "name":       db_user["name"],
            "picture":    db_user["picture"],
            "tier":       db_user["tier"],
            "tasks_today":  db_user.get("tasks_today", 0),
        }
    return user

@app.post("/api/auth/logout")
def auth_logout():
    """Client just discards the JWT — this endpoint is a no-op confirmation."""
    return {"ok": True}


# ── Task-credit rate limiting ─────────────────────────────────────────────────
#
# Free tier: 3 task-credits per day.
#   Full generation (detect→plan→code):  costs 1.0 credit
#   Refinement chat (fix/tweak message): costs 0.5 credit
#
# The "task_type" field on GenerateRequest tells us which it is.
# Frontend sets task_type="task" on the first generation call,
# and task_type="refine" on subsequent chat messages in the same session.
#
# This means a free user gets:
#   3 full builds, or 2 builds + 2 refinements, or 1 build + 4 refinements.
# Enough to produce one complete real-world system per day with iteration room.

TASK_COST = {"task": 1.0, "refine": 0.5}
FREE_DAILY_CREDITS = 3.0

def _enforce_task_limit(request: Request, authorization: str = Header(default="")):
    """
    Task-credit rate limiter.
    Cost is read from the request body's task_type field if present;
    defaults to 1.0 (full task) if not set or unrecognised.
    """
    if not AUTH_AVAILABLE:
        return
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        return  # unauthenticated — no enforcement (BYOK path)
    user = jwt_decode(token)
    if not user:
        return
    tier = user.get("tier", "free")
    if tier == "pro":
        return  # unlimited

    # Peek at task_type without consuming the request body
    # FastAPI makes the raw body available via request.state after parsing,
    # so we use a workaround: read from a header the frontend sends
    task_type = request.headers.get("X-Task-Type", "task")
    cost = TASK_COST.get(task_type, 1.0)

    conn = _db()
    allowed, used, limit = check_and_increment_task(conn, user["email"], tier, cost)
    if not allowed:
        remaining = max(0.0, round(limit - used + cost, 1))
        raise HTTPException(
            status_code=429,
            detail={
                "error":        "Daily task credits exhausted",
                "used":         used,
                "limit":        limit,
                "cost":         cost,
                "remaining":    remaining,
                "tier":         tier,
                "task_type":    task_type,
                "message": (
                    f"Free tier has {FREE_DAILY_CREDITS} task-credits/day. "
                    f"You've used {used}/{limit}. "
                    f"A full build costs 1 credit, a refinement costs 0.5. "
                    f"Upgrade to Pro for unlimited builds."
                ),
            }
        )

# Keep old name as alias so nothing else breaks
_enforce_chat_limit = _enforce_task_limit


# ═══════════════════════════════════════════════════════════════════════════════
# PAYMENT ROUTES
# ═══════════════════════════════════════════════════════════════════════════════

class CheckoutRequest(BaseModel):
    pass

@app.post("/api/payments/checkout")
def payments_checkout(user=Depends(require_user)):
    """Create a Stripe Checkout session for the authenticated user."""
    if not AUTH_AVAILABLE:
        raise HTTPException(status_code=503, detail="Payments not configured")
    url = create_checkout_session(user["email"], user.get("uid", 0))
    if not url:
        # Stripe not configured — return demo mode response
        return {"ok": False, "error": "Stripe not configured. Use activation code DICTUM-PRO-DEMO for demo Pro access."}
    return {"ok": True, "url": url}

@app.get("/api/payments/portal")
def payments_portal(token: str = "", user=Depends(get_current_user)):
    # Accept token via query param for browser-redirect flow (no Authorization header possible)
    if not user and token:
        user = jwt_decode(token)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    """Redirect authenticated Pro user to Stripe billing portal."""
    conn = _db()
    row = conn.execute(
        "SELECT stripe_customer_id FROM users WHERE email=?", (user["email"],)
    ).fetchone()
    if not row or not row[0]:
        raise HTTPException(status_code=400, detail="No Stripe customer on file")
    url = create_portal_session(row[0])
    if not url:
        raise HTTPException(status_code=503, detail="Could not create portal session")
    return RedirectResponse(url=url)

@app.post("/api/payments/webhook")
async def payments_webhook(request: Request):
    """
    Receive Stripe webhook events.
    Must be registered in Stripe Dashboard → Developers → Webhooks.
    Events: checkout.session.completed, customer.subscription.*,
            invoice.payment_succeeded, invoice.payment_failed
    """
    payload   = await request.body()
    sig       = request.headers.get("stripe-signature", "")
    event     = verify_webhook(payload, sig)
    if not event:
        raise HTTPException(status_code=400, detail="Invalid webhook signature")
    conn   = _db()
    result = handle_webhook_event(event, conn)
    print(f"[stripe webhook] {result}")

    # If Pro was granted, issue a fresh JWT so the user gets Pro UI immediately
    # on next page load (they don't need to re-login)
    return {"ok": True, "result": result}

@app.get("/api/payments/status")
def payments_status(user=Depends(require_user)):
    """Return current subscription status for authenticated user."""
    conn = _db()
    db_user = get_user_by_email(conn, user["email"])
    if not db_user:
        return {"tier": "free", "tasks_today": 0.0, "tasks_limit": 3.0, "tasks_remaining": 3.0}
    limit = -1 if db_user["tier"] == "pro" else 10
    return {
        "tier":        db_user["tier"],
        "tasks_today": db_user.get("tasks_today", 0),
        "tasks_limit": limit,
        "tasks_remaining": max(0.0, round(limit - float(db_user.get("tasks_today",0)), 1)) if limit != -1 else -1,
    }



if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    print(f"Dictum Web v5.3 starting on port {port}")
    print(f"Dictum package: {'available' if DICTUM_AVAILABLE else 'NOT FOUND — transpile/run will fail'}")
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)