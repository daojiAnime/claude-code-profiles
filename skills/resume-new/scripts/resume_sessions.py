#!/usr/bin/env python3
"""Multi-harness conversation discovery and context loader for /resume-new.

Supports:
  - omp   (~/.omp/agent)
  - cc    (~/.claude)
  - codex (~/.codex)
  - agy   (~/.gemini/antigravity-cli & ~/.gemini/antigravity)

Zero external dependencies (Python 3 stdlib only).
"""

from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

HOME = Path.home()
VALID_HARNESSES = ("omp", "cc", "codex", "agy")

SELF_INVOKE_RE = re.compile(
    r"^\s*(?:/|[$])?(?:source-command-)?resume-new(?:\s+(?:omp|cc|claude|codex|agy|all))?\s*$",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def norm_path(p: str) -> str:
    if not p:
        return ""
    expanded = os.path.expanduser(p)
    return os.path.abspath(expanded).rstrip("/\\") or "/"


def cwd_variants(cwd: str) -> set[str]:
    out: set[str] = set()
    if not cwd:
        return out
    a = norm_path(cwd)
    out.add(a)
    try:
        r = os.path.realpath(a).rstrip("/\\") or "/"
        out.add(r)
    except OSError:
        pass
    return out


def open_sqlite_ro(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file():
        return None
    try:
        uri = f"file:{db_path.as_posix()}?mode=ro"
        return sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        return None


def parse_ts_to_epoch(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    if isinstance(val, (int, float)):
        v = float(val)
        return v / 1000.0 if v > 1e12 else v
    s = str(val).strip()
    if not s:
        return 0.0
    if s.isdigit():
        v = float(s)
        return v / 1000.0 if v > 1e12 else v
    # Handle ISO timestamps including 'Z' and space separator
    s_iso = s.replace("Z", "+00:00")
    try:
        return dt.datetime.fromisoformat(s_iso).timestamp()
    except ValueError:
        pass
    # Truncate overly precise fractional seconds if needed
    m = re.match(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$", s_iso)
    if m:
        base, frac, tz = m.groups()
        frac6 = (frac or "")[:6].ljust(6, "0") if frac else ""
        fixed = f"{base}.{frac6}{tz}" if frac6 else f"{base}{tz}"
        try:
            return dt.datetime.fromisoformat(fixed).timestamp()
        except ValueError:
            pass
    return 0.0


def fmt_local_time(epoch: float) -> str:
    if not epoch or epoch <= 0:
        return "unknown"
    try:
        return dt.datetime.fromtimestamp(epoch).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, ValueError, OverflowError):
        return "unknown"


def clean_inline(text: str, max_len: int = 160) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    if len(s) > max_len:
        return s[: max_len - 1].rstrip() + "…"
    return s


def truncate_block(text: str, max_len: int = 1200) -> str:
    s = (text or "").strip()
    if len(s) <= max_len:
        return s
    half = max_len // 2
    return s[:half].rstrip() + "\n…[truncated]…\n" + s[-(max_len - half) :].lstrip()


def read_head_lines(path: Path, max_bytes: int = 65536, max_lines: int = 120) -> list[str]:
    try:
        with path.open("rb") as f:
            raw = f.read(max_bytes)
    except OSError:
        return []
    lines = raw.decode("utf-8", errors="ignore").splitlines()
    return lines[:max_lines]


def read_tail_lines(path: Path, max_bytes: int = 524288) -> list[str]:
    try:
        sz = path.stat().st_size
        with path.open("rb") as f:
            if sz > max_bytes:
                f.seek(sz - max_bytes)
                raw = f.read(max_bytes)
                lines = raw.decode("utf-8", errors="ignore").splitlines()
                # Drop potentially partial first line
                return lines[1:] if len(lines) > 1 else lines
            raw = f.read()
            return raw.decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return []


def strip_xml_tag(text: str, tag: str) -> str:
    m = re.search(rf"<{tag}>\s*(.*?)\s*</{tag}>", text, re.DOTALL)
    return m.group(1).strip() if m else text.strip()


def is_self_resume_prompt(text: str | None) -> bool:
    if not text:
        return False
    return bool(SELF_INVOKE_RE.match(text.strip()))


def is_noise_user_text(text: str) -> bool:
    t = text.strip()
    if not t:
        return True
    noise_prefixes = (
        "# AGENTS.md instructions",
        "<environment_context>",
        "<external_codex_apps_",
        "<local-command-",
        "<command-name>",
        "<command-message>",
        "<system-reminder>",
        "<session-context>",
        "<permissions instructions>",
        "<collaboration_mode>",
    )
    if any(t.startswith(p) for p in noise_prefixes):
        return True
    if t == "[Request interrupted by user]":
        return True
    return False


def strip_system_reminders(text: str) -> str:
    return re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.DOTALL).strip()


# ---------------------------------------------------------------------------
# Harness & active-session detection
# ---------------------------------------------------------------------------


def get_process_ancestry(max_depth: int = 14) -> list[tuple[int, str, str]]:
    """Return [(pid, comm, args), ...] walking up from current process."""
    chain: list[tuple[int, str, str]] = []
    pid = os.getpid()
    seen: set[int] = set()
    for _ in range(max_depth):
        if pid <= 1 or pid in seen:
            break
        seen.add(pid)
        try:
            out = subprocess.check_output(
                ["ps", "-o", "ppid=,comm=,args=", "-p", str(pid)],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            ).strip()
        except Exception:
            break
        if not out:
            break
        parts = out.split(None, 2)
        if len(parts) < 2:
            break
        try:
            ppid = int(parts[0])
        except ValueError:
            break
        comm = parts[1]
        args = parts[2] if len(parts) > 2 else comm
        chain.append((pid, comm, args))
        pid = ppid
    return chain


def find_cc_session_by_ancestry(ancestry: list[tuple[int, str, str]]) -> str | None:
    cc_root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (HOME / ".claude"))
    sess_dir = cc_root / "sessions"
    if not sess_dir.is_dir():
        return None
    for pid, _, _ in ancestry:
        f = sess_dir / f"{pid}.json"
        if f.is_file():
            try:
                data = json.loads(f.read_text(encoding="utf-8", errors="ignore"))
                sid = data.get("sessionId")
                if sid:
                    return str(sid)
            except Exception:
                pass
    return None


def detect_runtime() -> dict[str, Any]:
    """Detect active harness and current session id/file."""
    env = os.environ

    def nonempty(*keys: str) -> str:
        for k in keys:
            v = env.get(k, "").strip()
            if v:
                return v
        return ""

    ancestry = get_process_ancestry()

    # 1. Strong runtime env vars (non-empty only!)
    if nonempty(
        "ANTIGRAVITY_AGENT",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_APP_DATA_DIR",
        "ANTIGRAVITY_AGENTAPI_EXE",
    ):
        return {
            "harness": "agy",
            "reason": "env:ANTIGRAVITY_*",
            "current_id": nonempty("ANTIGRAVITY_CONVERSATION_ID"),
            "current_file": "",
            "app_data_dir": nonempty("ANTIGRAVITY_APP_DATA_DIR"),
        }

    if nonempty(
        "PI_SESSION_FILE",
        "PI_SESSION_ID",
        "PI_ARTIFACTS_DIR",
        "PI_CODING_AGENT_DIR",
        "OMP_PROFILE",
        "OMP_DAEMON_DIR",
        "PI_TOOL_BRIDGE_SESSION",
    ):
        sfile = nonempty("PI_SESSION_FILE")
        sid = nonempty("PI_SESSION_ID")
        if not sid and sfile:
            m = re.search(r"_([0-9a-f-]{16,})\.jsonl$", sfile, re.IGNORECASE)
            if m:
                sid = m.group(1)
        return {
            "harness": "omp",
            "reason": "env:PI_*/OMP_*",
            "current_id": sid,
            "current_file": sfile,
            "app_data_dir": "",
        }

    if nonempty(
        "CODEX_THREAD_ID",
        "CODEX_SANDBOX",
        "CODEX_SANDBOX_NETWORK_DISABLED",
        "CODEX_MANAGED_BY_NPM",
        "CODEX_MANAGED_BY_BUN",
        "CODEX_CI",
    ):
        return {
            "harness": "codex",
            "reason": "env:CODEX_*",
            "current_id": nonempty("CODEX_THREAD_ID"),
            "current_file": "",
            "app_data_dir": "",
        }

    if nonempty(
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_PROJECT_DIR",
        "CLAUDE_CODE_SSE_PORT",
    ):
        sid = nonempty("CLAUDE_CODE_SESSION_ID") or (find_cc_session_by_ancestry(ancestry) or "")
        return {
            "harness": "cc",
            "reason": "env:CLAUDECODE",
            "current_id": sid,
            "current_file": "",
            "app_data_dir": "",
        }

    # 2. Process ancestry inspection
    for pid, comm, args in ancestry[1:]:
        base = os.path.basename(comm).lower()
        low_args = args.lower()
        if base == "omp" or "/omp" in low_args or "oh-my-pi" in low_args:
            return {
                "harness": "omp",
                "reason": f"proc:{base}({pid})",
                "current_id": "",
                "current_file": "",
                "app_data_dir": "",
            }
        if base == "claude" or "claude-code" in low_args:
            sid = find_cc_session_by_ancestry(ancestry) or ""
            return {
                "harness": "cc",
                "reason": f"proc:{base}({pid})",
                "current_id": sid,
                "current_file": "",
                "app_data_dir": "",
            }
        if base == "codex" or "@openai/codex" in low_args:
            return {
                "harness": "codex",
                "reason": f"proc:{base}({pid})",
                "current_id": "",
                "current_file": "",
                "app_data_dir": "",
            }
        if base in ("agy", "antigravity") or "antigravity" in low_args:
            return {
                "harness": "agy",
                "reason": f"proc:{base}({pid})",
                "current_id": "",
                "current_file": "",
                "app_data_dir": "",
            }

    # 3. MCP / plugin sandbox fallback (e.g., agy-codemode)
    plugin_hint = (env.get("PLUGIN_DATA", "") + " " + env.get("PLUGIN_ROOT", "")).lower()
    if "antigravity" in plugin_hint:
        return {
            "harness": "agy",
            "reason": "env:PLUGIN_DATA/ROOT(antigravity)",
            "current_id": "",
            "current_file": "",
            "app_data_dir": "",
        }
    if "/.omp/" in plugin_hint:
        return {
            "harness": "omp",
            "reason": "env:PLUGIN_DATA/ROOT(omp)",
            "current_id": "",
            "current_file": "",
            "app_data_dir": "",
        }
    if "/.claude/" in plugin_hint:
        return {
            "harness": "cc",
            "reason": "env:PLUGIN_DATA/ROOT(claude)",
            "current_id": "",
            "current_file": "",
            "app_data_dir": "",
        }
    if "/.codex/" in plugin_hint:
        return {
            "harness": "codex",
            "reason": "env:PLUGIN_DATA/ROOT(codex)",
            "current_id": "",
            "current_file": "",
            "app_data_dir": "",
        }

    return {
        "harness": "unknown",
        "reason": "undetected",
        "current_id": "",
        "current_file": "",
        "app_data_dir": "",
    }


# ---------------------------------------------------------------------------
# Harness 1: OMP (~/.omp/agent)
# ---------------------------------------------------------------------------


def omp_agent_dir() -> Path:
    custom = os.environ.get("PI_CODING_AGENT_DIR", "").strip()
    if custom:
        return Path(os.path.expanduser(custom))
    return HOME / ".omp" / "agent"


def omp_candidate_session_dirs(cwd: str) -> list[Path]:
    sessions_root = omp_agent_dir() / "sessions"
    if not sessions_root.is_dir():
        return []
    home_str = str(HOME).rstrip("/")
    candidates: list[str] = []
    for p in cwd_variants(cwd):
        if p == home_str:
            candidates.append("-")
        elif p.startswith(home_str + "/"):
            rel = p[len(home_str) :]  # starts with /
            candidates.append(rel.replace("/", "-"))
        else:
            # Outside $HOME: /private/tmp -> --private-tmp--
            cleaned = p.lstrip("/").replace("/", "-")
            candidates.append(f"--{cleaned}--")
            candidates.append("-" + cleaned)
    found: list[Path] = []
    seen: set[Path] = set()
    for name in candidates:
        d = sessions_root / name
        if d.is_dir() and d not in seen:
            seen.add(d)
            found.append(d)
    return found


def omp_load_history_enrichment() -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Return (titles_by_sid, recaps_by_sid, last_prompt_by_sid) from history.db."""
    titles: dict[str, str] = {}
    recaps: dict[str, str] = {}
    last_prompts: dict[str, str] = {}
    conn = open_sqlite_ro(omp_agent_dir() / "history.db")
    if not conn:
        return titles, recaps, last_prompts
    try:
        try:
            for sid, title in conn.execute("SELECT session_id, title FROM session_titles"):
                if sid and title:
                    titles[str(sid)] = str(title)
        except sqlite3.Error:
            pass
        try:
            for sid, recap in conn.execute(
                "SELECT session_id, recap FROM session_recaps ORDER BY created_at ASC, id ASC"
            ):
                if sid and recap:
                    recaps[str(sid)] = str(recap)
        except sqlite3.Error:
            pass
        try:
            for sid, prompt in conn.execute(
                "SELECT session_id, prompt FROM history WHERE session_id IS NOT NULL ORDER BY created_at ASC, id ASC"
            ):
                if sid and prompt and not is_self_resume_prompt(str(prompt)):
                    last_prompts[str(sid)] = str(prompt)
        except sqlite3.Error:
            pass
    finally:
        conn.close()
    return titles, recaps, last_prompts


def omp_extract_message_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                t = str(b.get("text") or "").strip()
                if t:
                    parts.append(t)
        return "\n".join(parts).strip()
    return ""


def omp_peek_jsonl(path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "id": "",
        "cwd": "",
        "title": "",
        "created_at": 0.0,
        "first_user": "",
        "user_count_head": 0,
    }
    for line in read_head_lines(path, max_bytes=65536, max_lines=80):
        try:
            o = json.loads(line)
        except Exception:
            continue
        t = o.get("type")
        if t in ("title", "title_change") and o.get("title"):
            info["title"] = str(o["title"]).strip()
        elif t == "session":
            info["id"] = str(o.get("id") or info["id"])
            info["cwd"] = str(o.get("cwd") or info["cwd"])
            if o.get("title") and not info["title"]:
                info["title"] = str(o["title"]).strip()
            if o.get("timestamp"):
                info["created_at"] = parse_ts_to_epoch(o["timestamp"])
        elif t == "message":
            m = o.get("message") or {}
            if m.get("role") == "user":
                txt = omp_extract_message_text(m)
                if txt and not is_noise_user_text(txt):
                    info["user_count_head"] += 1
                    if not info["first_user"]:
                        info["first_user"] = txt
    if not info["id"]:
        m = re.search(r"_([0-9a-f-]{16,})\.jsonl$", path.name, re.IGNORECASE)
        if m:
            info["id"] = m.group(1)
    return info


def list_omp(cwd: str, limit: int, exclude_ids: set[str], exclude_files: set[str], include_self: bool) -> list[dict[str, Any]]:
    variants = cwd_variants(cwd)
    titles_db, recaps_db, last_prompts_db = omp_load_history_enrichment()

    # Map by session id (or file path fallback)
    by_id: dict[str, dict[str, Any]] = {}

    # 1. agent.db threads table
    conn = open_sqlite_ro(omp_agent_dir() / "agent.db")
    if conn:
        try:
            placeholders = ",".join("?" for _ in variants)
            q = f"SELECT id, updated_at, rollout_path, cwd, source_kind FROM threads WHERE cwd IN ({placeholders}) ORDER BY updated_at DESC"
            for sid, updated_at, rpath, tcwd, skind in conn.execute(q, tuple(variants)):
                p = Path(rpath) if rpath else None
                if not p or not p.is_file():
                    continue
                mtime = p.stat().st_mtime
                ts = max(parse_ts_to_epoch(updated_at), mtime)
                by_id[str(sid)] = {
                    "harness": "omp",
                    "id": str(sid),
                    "path": str(p),
                    "cwd": str(tcwd),
                    "updated_epoch": ts,
                    "source_kind": str(skind or "cli"),
                }
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    # 2. Direct sessions directory scan (catches sessions not yet flushed to agent.db)
    for sdir in omp_candidate_session_dirs(cwd):
        for p in sdir.glob("*.jsonl"):
            if not p.is_file():
                continue
            m = re.search(r"_([0-9a-f-]{16,})\.jsonl$", p.name, re.IGNORECASE)
            sid = m.group(1) if m else p.stem
            if sid in by_id:
                by_id[sid]["updated_epoch"] = max(by_id[sid]["updated_epoch"], p.stat().st_mtime)
                continue
            peek = omp_peek_jsonl(p)
            sid = peek["id"] or sid
            if sid in by_id:
                continue
            by_id[sid] = {
                "harness": "omp",
                "id": sid,
                "path": str(p),
                "cwd": peek["cwd"] or cwd,
                "updated_epoch": p.stat().st_mtime,
                "source_kind": "cli",
                "_peek": peek,
            }

    # Sort descending by updated_epoch before peeking metadata (so we only peek top candidates)
    ordered = sorted(by_id.values(), key=lambda x: x["updated_epoch"], reverse=True)
    results: list[dict[str, Any]] = []
    for item in ordered:
        sid = item["id"]
        fpath = item["path"]
        real_f = norm_path(os.path.realpath(fpath)) if os.path.exists(fpath) else ""
        if sid in exclude_ids or (real_f and real_f in exclude_files):
            continue
        peek = item.pop("_peek", None) or omp_peek_jsonl(Path(fpath))
        if not include_self and peek["user_count_head"] <= 1 and is_self_resume_prompt(peek["first_user"]):
            continue
        title = titles_db.get(sid) or peek["title"] or clean_inline(peek["first_user"], 80) or "(untitled)"
        recap = recaps_db.get(sid, "")
        last_prompt = last_prompts_db.get(sid, "")
        item["title"] = clean_inline(title, 100)
        item["summary"] = clean_inline(recap, 200) if recap else clean_inline(peek["first_user"], 160)
        item["last_prompt"] = clean_inline(last_prompt, 160) if last_prompt else ""
        item["updated_at"] = fmt_local_time(item["updated_epoch"])
        item["size_kb"] = round(Path(fpath).stat().st_size / 1024, 1)
        results.append(item)
        if len(results) >= limit:
            break
    return results


def read_omp(session_id_or_path: str, cwd: str, turns: int) -> dict[str, Any]:
    target_path: Path | None = None
    sid = session_id_or_path
    p_cand = Path(os.path.expanduser(session_id_or_path))
    if p_cand.is_file():
        target_path = p_cand
    else:
        conn = open_sqlite_ro(omp_agent_dir() / "agent.db")
        if conn:
            try:
                row = conn.execute(
                    "SELECT id, rollout_path FROM threads WHERE id = ? OR id LIKE ? ORDER BY updated_at DESC LIMIT 1",
                    (session_id_or_path, f"{session_id_or_path}%"),
                ).fetchone()
                if row and row[1] and Path(row[1]).is_file():
                    sid = str(row[0])
                    target_path = Path(row[1])
            except sqlite3.Error:
                pass
            finally:
                conn.close()
        if not target_path:
            for sdir in omp_candidate_session_dirs(cwd) + [omp_agent_dir() / "sessions"]:
                for p in sdir.rglob(f"*{session_id_or_path}*.jsonl"):
                    if p.is_file():
                        target_path = p
                        break
                if target_path:
                    break
    if not target_path or not target_path.is_file():
        return {"error": f"OMP session not found: {session_id_or_path}"}

    peek = omp_peek_jsonl(target_path)
    sid = peek["id"] or sid
    titles_db, recaps_db, _ = omp_load_history_enrichment()

    # Scan tail (up to 1 MB) for latest title_change, compaction, and recent turns
    tail_lines = read_tail_lines(target_path, max_bytes=1024 * 1024)
    latest_title = titles_db.get(sid) or peek["title"]
    compaction_summary = ""
    recent_msgs: list[dict[str, str]] = []
    last_ts = target_path.stat().st_mtime

    for line in tail_lines:
        try:
            o = json.loads(line)
        except Exception:
            continue
        t = o.get("type")
        if o.get("timestamp"):
            last_ts = max(last_ts, parse_ts_to_epoch(o["timestamp"]))
        if t in ("title", "title_change") and o.get("title"):
            latest_title = str(o["title"]).strip()
        elif t in ("compaction", "branch_summary"):
            s = o.get("summary") or o.get("content") or ""
            if isinstance(s, str) and s.strip():
                compaction_summary = s.strip()
        elif t == "message":
            m = o.get("message") or {}
            role = m.get("role")
            if role not in ("user", "assistant"):
                continue
            txt = omp_extract_message_text(m)
            if not txt:
                continue
            if role == "user" and is_noise_user_text(txt):
                continue
            recent_msgs.append({"role": role, "text": truncate_block(txt, 1400)})

    return {
        "harness": "omp",
        "id": sid,
        "path": str(target_path),
        "cwd": peek["cwd"] or cwd,
        "title": latest_title or "(untitled)",
        "updated_at": fmt_local_time(last_ts),
        "recap": recaps_db.get(sid, ""),
        "compaction_summary": truncate_block(compaction_summary, 2000) if compaction_summary else "",
        "first_user_prompt": truncate_block(peek["first_user"], 800) if peek["first_user"] else "",
        "recent_turns": recent_msgs[-(turns * 2) :],
    }


# ---------------------------------------------------------------------------
# Harness 2: Claude Code (~/.claude)
# ---------------------------------------------------------------------------


def cc_root_dir() -> Path:
    custom = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if custom:
        return Path(os.path.expanduser(custom))
    return HOME / ".claude"


def cc_encode_cwd(path: str) -> str:
    return re.sub(r"[^a-zA-Z0-9-]", "-", path)


def cc_find_project_dirs(cwd: str) -> list[Path]:
    proj_root = cc_root_dir() / "projects"
    if not proj_root.is_dir():
        return []
    variants = cwd_variants(cwd)
    found: list[Path] = []
    seen: set[Path] = set()
    for v in variants:
        cand = proj_root / cc_encode_cwd(v)
        if cand.is_dir() and cand not in seen:
            seen.add(cand)
            found.append(cand)
    if found:
        return found

    # Fallback: scan directory names loosely or peek first jsonl cwd
    for d in proj_root.iterdir():
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True)[:2]:
            if f.name.startswith("agent-"):
                continue
            for line in read_head_lines(f, max_bytes=16384, max_lines=25):
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                fcwd = o.get("cwd")
                if fcwd and norm_path(fcwd) in variants:
                    found.append(d)
                    break
            if d in found:
                break
    return found


def cc_extract_msg_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return strip_system_reminders(content)
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                t = strip_system_reminders(str(b.get("text") or ""))
                if t:
                    parts.append(t)
        return "\n".join(parts).strip()
    return ""


def cc_peek_jsonl(path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "id": path.stem,
        "cwd": "",
        "git_branch": "",
        "custom_title": "",
        "ai_title": "",
        "summary": "",
        "last_prompt": "",
        "first_user": "",
        "user_count": 0,
        "last_ts": path.stat().st_mtime,
    }
    head = read_head_lines(path, max_bytes=65536, max_lines=100)
    tail = read_tail_lines(path, max_bytes=262144)

    for line in head:
        try:
            o = json.loads(line)
        except Exception:
            continue
        t = o.get("type")
        if o.get("sessionId") and info["id"] == path.stem:
            info["id"] = str(o["sessionId"])
        if o.get("cwd") and not info["cwd"]:
            info["cwd"] = str(o["cwd"])
        if o.get("gitBranch") and not info["git_branch"]:
            info["git_branch"] = str(o["gitBranch"])
        if t == "summary" and o.get("summary"):
            info["summary"] = str(o["summary"]).strip()
        elif t == "custom-title" and o.get("customTitle"):
            info["custom_title"] = str(o["customTitle"]).strip()
        elif t == "ai-title" and o.get("aiTitle"):
            info["ai_title"] = str(o["aiTitle"]).strip()
        elif t == "last-prompt" and o.get("lastPrompt"):
            info["last_prompt"] = str(o["lastPrompt"]).strip()
        elif t == "user" and not o.get("isMeta") and not o.get("isCompactSummary"):
            txt = cc_extract_msg_text(o.get("message") or {})
            if txt and not is_noise_user_text(txt):
                info["user_count"] += 1
                if not info["first_user"]:
                    info["first_user"] = txt

    for line in tail:
        try:
            o = json.loads(line)
        except Exception:
            continue
        t = o.get("type")
        if o.get("timestamp"):
            info["last_ts"] = max(info["last_ts"], parse_ts_to_epoch(o["timestamp"]))
        if o.get("gitBranch"):
            info["git_branch"] = str(o["gitBranch"])
        if t == "summary" and o.get("summary"):
            info["summary"] = str(o["summary"]).strip()
        elif t == "custom-title" and o.get("customTitle"):
            info["custom_title"] = str(o["customTitle"]).strip()
        elif t == "ai-title" and o.get("aiTitle"):
            info["ai_title"] = str(o["aiTitle"]).strip()
        elif t == "last-prompt" and o.get("lastPrompt"):
            info["last_prompt"] = str(o["lastPrompt"]).strip()
    return info


def list_cc(cwd: str, limit: int, exclude_ids: set[str], include_self: bool) -> list[dict[str, Any]]:
    pdirs = cc_find_project_dirs(cwd)
    files: list[Path] = []
    for d in pdirs:
        for f in d.glob("*.jsonl"):
            if f.is_file() and not f.name.startswith("agent-"):
                files.append(f)
    files.sort(key=lambda x: x.stat().st_mtime, reverse=True)

    results: list[dict[str, Any]] = []
    for f in files:
        if f.stem in exclude_ids:
            continue
        peek = cc_peek_jsonl(f)
        sid = peek["id"]
        if sid in exclude_ids:
            continue
        if not include_self and peek["user_count"] <= 1 and is_self_resume_prompt(peek["first_user"]):
            continue
        title = (
            peek["custom_title"]
            or peek["ai_title"]
            or peek["summary"]
            or clean_inline(peek["first_user"], 80)
            or "(untitled)"
        )
        summary = peek["summary"] or peek["last_prompt"] or peek["first_user"]
        results.append(
            {
                "harness": "cc",
                "id": sid,
                "path": str(f),
                "cwd": peek["cwd"] or cwd,
                "git_branch": peek["git_branch"],
                "title": clean_inline(title, 100),
                "summary": clean_inline(summary, 200),
                "last_prompt": clean_inline(peek["last_prompt"], 160),
                "updated_epoch": peek["last_ts"],
                "updated_at": fmt_local_time(peek["last_ts"]),
                "size_kb": round(f.stat().st_size / 1024, 1),
            }
        )
        if len(results) >= limit:
            break
    return results


def read_cc(session_id_or_path: str, cwd: str, turns: int) -> dict[str, Any]:
    target: Path | None = None
    p_cand = Path(os.path.expanduser(session_id_or_path))
    if p_cand.is_file():
        target = p_cand
    else:
        for d in cc_find_project_dirs(cwd):
            exact = d / f"{session_id_or_path}.jsonl"
            if exact.is_file():
                target = exact
                break
            for f in d.glob(f"{session_id_or_path}*.jsonl"):
                if f.is_file() and not f.name.startswith("agent-"):
                    target = f
                    break
            if target:
                break
        if not target:
            proj_root = cc_root_dir() / "projects"
            if proj_root.is_dir():
                for f in proj_root.glob(f"*/{session_id_or_path}*.jsonl"):
                    if f.is_file() and not f.name.startswith("agent-"):
                        target = f
                        break

    if not target or not target.is_file():
        return {"error": f"Claude Code session not found: {session_id_or_path}"}

    peek = cc_peek_jsonl(target)
    tail = read_tail_lines(target, max_bytes=1024 * 1024)
    compaction_summary = ""
    recent_msgs: list[dict[str, str]] = []

    for line in tail:
        try:
            o = json.loads(line)
        except Exception:
            continue
        t = o.get("type")
        if o.get("isCompactSummary"):
            txt = cc_extract_msg_text(o.get("message") or {})
            if txt:
                compaction_summary = txt
            continue
        if t in ("user", "assistant") and not o.get("isMeta") and not o.get("isSidechain"):
            txt = cc_extract_msg_text(o.get("message") or {})
            if not txt:
                continue
            if t == "user" and is_noise_user_text(txt):
                continue
            recent_msgs.append({"role": t, "text": truncate_block(txt, 1400)})

    title = peek["custom_title"] or peek["ai_title"] or peek["summary"] or "(untitled)"
    return {
        "harness": "cc",
        "id": peek["id"],
        "path": str(target),
        "cwd": peek["cwd"] or cwd,
        "git_branch": peek["git_branch"],
        "title": title,
        "summary": peek["summary"],
        "last_prompt": truncate_block(peek["last_prompt"], 600) if peek["last_prompt"] else "",
        "updated_at": fmt_local_time(peek["last_ts"]),
        "compaction_summary": truncate_block(compaction_summary, 2000) if compaction_summary else "",
        "first_user_prompt": truncate_block(peek["first_user"], 800) if peek["first_user"] else "",
        "recent_turns": recent_msgs[-(turns * 2) :],
    }


# ---------------------------------------------------------------------------
# Harness 3: Codex (~/.codex)
# ---------------------------------------------------------------------------


def codex_root_dir() -> Path:
    custom = os.environ.get("CODEX_HOME", "").strip()
    if custom:
        return Path(os.path.expanduser(custom))
    return HOME / ".codex"


def codex_find_state_db() -> Path | None:
    root = codex_root_dir()
    dbs = list(root.glob("state_*.sqlite"))
    if not dbs:
        cand = root / "state.sqlite"
        return cand if cand.is_file() else None

    def ver(p: Path) -> int:
        m = re.search(r"state_(\d+)\.sqlite$", p.name)
        return int(m.group(1)) if m else 0

    dbs.sort(key=ver, reverse=True)
    return dbs[0]


def codex_load_session_index() -> dict[str, str]:
    idx_file = codex_root_dir() / "session_index.jsonl"
    names: dict[str, str] = {}
    if not idx_file.is_file():
        return names
    try:
        with idx_file.open("r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                tid = o.get("id")
                tname = o.get("thread_name")
                if tid and tname:
                    names[str(tid)] = str(tname).strip()
    except OSError:
        pass
    return names


def list_codex(
    cwd: str, limit: int, exclude_ids: set[str], include_self: bool, include_archived: bool = False
) -> list[dict[str, Any]]:
    variants = cwd_variants(cwd)
    idx_names = codex_load_session_index()
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    db_path = codex_find_state_db()
    conn = open_sqlite_ro(db_path) if db_path else None
    if conn:
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(threads)")}
            sel_recency = "COALESCE(NULLIF(recency_at_ms, 0), updated_at_ms, updated_at * 1000)" if "recency_at_ms" in cols else "updated_at * 1000"
            sel_preview = "preview" if "preview" in cols else "''"
            sel_name = "name" if "name" in cols else "''"
            sel_agent_path = "AND (agent_path IS NULL OR agent_path = '')" if "agent_path" in cols else ""
            arch_clause = "" if include_archived else "AND archived = 0"
            placeholders = ",".join("?" for _ in variants)
            q = f"""
                SELECT id, rollout_path, cwd, title, {sel_name}, first_user_message, {sel_preview},
                       git_branch, {sel_recency} AS sort_ms, source
                FROM threads
                WHERE cwd IN ({placeholders})
                  {arch_clause}
                  AND source NOT LIKE '{{"subagent"%'
                  {sel_agent_path}
                ORDER BY sort_ms DESC
                LIMIT ?
            """
            rows = conn.execute(q, (*variants, limit * 3)).fetchall()
            for r in rows:
                tid, rpath, tcwd, title, name, first_msg, preview, branch, sort_ms, source = r
                tid = str(tid)
                if tid in exclude_ids or tid in seen_ids:
                    continue
                if not include_self and is_self_resume_prompt(first_msg or title):
                    continue
                seen_ids.add(tid)
                epoch = parse_ts_to_epoch(sort_ms)
                best_title = idx_names.get(tid) or name or title or clean_inline(first_msg, 80) or "(untitled)"
                best_summary = preview or first_msg or title or ""
                size_kb = 0.0
                if rpath and Path(rpath).is_file():
                    size_kb = round(Path(rpath).stat().st_size / 1024, 1)
                results.append(
                    {
                        "harness": "codex",
                        "id": tid,
                        "path": str(rpath or ""),
                        "cwd": str(tcwd),
                        "git_branch": str(branch or ""),
                        "title": clean_inline(best_title, 100),
                        "summary": clean_inline(best_summary, 200),
                        "updated_epoch": epoch,
                        "updated_at": fmt_local_time(epoch),
                        "size_kb": size_kb,
                    }
                )
                if len(results) >= limit:
                    break
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    # Fallback if DB missing or yielded nothing: scan recent rollout-*.jsonl files
    if not results:
        sess_root = codex_root_dir() / "sessions"
        if sess_root.is_dir():
            rollouts = sorted(
                sess_root.glob("*/*/*/rollout-*.jsonl"),
                key=lambda x: x.stat().st_mtime,
                reverse=True,
            )[:120]
            for f in rollouts:
                first_lines = read_head_lines(f, max_bytes=16384, max_lines=5)
                if not first_lines:
                    continue
                try:
                    meta = json.loads(first_lines[0])
                except Exception:
                    continue
                if meta.get("type") != "session_meta":
                    continue
                pl = meta.get("payload") or {}
                fcwd = pl.get("cwd", "")
                if norm_path(fcwd) not in variants:
                    continue
                tid = str(pl.get("id") or pl.get("session_id") or f.stem)
                if tid in exclude_ids or tid in seen_ids:
                    continue
                seen_ids.add(tid)
                epoch = f.stat().st_mtime
                results.append(
                    {
                        "harness": "codex",
                        "id": tid,
                        "path": str(f),
                        "cwd": fcwd,
                        "git_branch": "",
                        "title": clean_inline(idx_names.get(tid) or tid, 100),
                        "summary": "",
                        "updated_epoch": epoch,
                        "updated_at": fmt_local_time(epoch),
                        "size_kb": round(f.stat().st_size / 1024, 1),
                    }
                )
                if len(results) >= limit:
                    break

    return results


def codex_extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") in ("input_text", "output_text", "text"):
                t = str(b.get("text") or "").strip()
                if t:
                    parts.append(t)
        return "\n".join(parts).strip()
    return ""


def read_codex(session_id_or_path: str, cwd: str, turns: int) -> dict[str, Any]:
    target: Path | None = None
    meta: dict[str, Any] = {
        "id": session_id_or_path,
        "cwd": cwd,
        "title": "",
        "first_user_prompt": "",
        "git_branch": "",
        "updated_at": "",
    }
    idx_names = codex_load_session_index()

    p_cand = Path(os.path.expanduser(session_id_or_path))
    if p_cand.is_file():
        target = p_cand
    else:
        db_path = codex_find_state_db()
        conn = open_sqlite_ro(db_path) if db_path else None
        if conn:
            try:
                row = conn.execute(
                    "SELECT id, rollout_path, cwd, title, first_user_message, git_branch, updated_at FROM threads WHERE id = ? OR id LIKE ? ORDER BY updated_at DESC LIMIT 1",
                    (session_id_or_path, f"{session_id_or_path}%"),
                ).fetchone()
                if row:
                    meta["id"] = str(row[0])
                    meta["cwd"] = str(row[2] or cwd)
                    meta["title"] = idx_names.get(meta["id"]) or str(row[3] or "")
                    meta["first_user_prompt"] = str(row[4] or "")
                    meta["git_branch"] = str(row[5] or "")
                    meta["updated_at"] = fmt_local_time(parse_ts_to_epoch(row[6]))
                    if row[1] and Path(row[1]).is_file():
                        target = Path(row[1])
            except sqlite3.Error:
                pass
            finally:
                conn.close()

        if not target:
            sess_root = codex_root_dir() / "sessions"
            if sess_root.is_dir():
                for f in sess_root.rglob(f"*{session_id_or_path}*.jsonl"):
                    if f.is_file():
                        target = f
                        break

    if not target or not target.is_file():
        if meta["title"] or meta["first_user_prompt"]:
            return {"harness": "codex", **meta, "path": "", "recent_turns": []}
        return {"error": f"Codex session not found: {session_id_or_path}"}

    tail = read_tail_lines(target, max_bytes=1024 * 1024)
    recent_msgs: list[dict[str, str]] = []
    compaction_summary = ""
    last_agent_summary = ""

    for line in tail:
        try:
            o = json.loads(line)
        except Exception:
            continue
        t = o.get("type")
        pl = o.get("payload")
        if not isinstance(pl, dict):
            continue
        pt = pl.get("type")
        if t == "event_msg":
            if pt == "task_complete" and pl.get("last_agent_message"):
                last_agent_summary = str(pl["last_agent_message"]).strip()
            elif pt == "context_compacted":
                s = pl.get("summary") or pl.get("message") or ""
                if isinstance(s, str) and s.strip():
                    compaction_summary = s.strip()
        elif t == "response_item" and pt == "message":
            role = pl.get("role")
            if role not in ("user", "assistant"):
                continue
            txt = codex_extract_content_text(pl.get("content"))
            if not txt:
                continue
            if role == "user" and is_noise_user_text(txt):
                continue
            recent_msgs.append({"role": role, "text": truncate_block(txt, 1400)})

    if not meta["updated_at"]:
        meta["updated_at"] = fmt_local_time(target.stat().st_mtime)
    if not meta["title"]:
        meta["title"] = idx_names.get(meta["id"]) or "(untitled)"

    return {
        "harness": "codex",
        "id": meta["id"],
        "path": str(target),
        "cwd": meta["cwd"],
        "git_branch": meta["git_branch"],
        "title": meta["title"],
        "updated_at": meta["updated_at"],
        "compaction_summary": truncate_block(compaction_summary, 2000) if compaction_summary else "",
        "last_agent_message": truncate_block(last_agent_summary, 1400) if last_agent_summary else "",
        "first_user_prompt": truncate_block(meta["first_user_prompt"], 800) if meta["first_user_prompt"] else "",
        "recent_turns": recent_msgs[-(turns * 2) :],
    }


# ---------------------------------------------------------------------------
# Harness 4: Antigravity (~/.gemini/antigravity-cli & ~/.gemini/antigravity)
# ---------------------------------------------------------------------------


def agy_base_dirs() -> list[Path]:
    dirs: list[Path] = []
    seen: set[Path] = set()
    env_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    candidates = []
    if env_dir:
        candidates.append(Path(os.path.expanduser(env_dir)))
    candidates.extend([HOME / ".gemini" / "antigravity-cli", HOME / ".gemini" / "antigravity"])
    for c in candidates:
        if c.is_dir() and c not in seen:
            seen.add(c)
            dirs.append(c)
    return dirs


def agy_workspace_matches(workspace_uris_raw: str, variants: set[str]) -> bool:
    if not workspace_uris_raw:
        return False
    try:
        uris = json.loads(workspace_uris_raw)
        if not isinstance(uris, list):
            uris = [str(workspace_uris_raw)]
    except Exception:
        uris = [str(workspace_uris_raw)]

    for u in uris:
        s = str(u).strip()
        if s.startswith("file://"):
            parsed = urlparse(s)
            path_part = unquote(parsed.path)
            if norm_path(path_part) in variants:
                return True
        else:
            if norm_path(s) in variants:
                return True
    return False


def agy_resolve_transcript(conv_id: str, app_data_dir_hint: str = "") -> Path | None:
    search_bases: list[Path] = []
    if app_data_dir_hint:
        p = Path(app_data_dir_hint)
        if not p.is_absolute():
            p = HOME / ".gemini" / app_data_dir_hint
        if p.is_dir():
            search_bases.append(p)
    for b in agy_base_dirs():
        if b not in search_bases:
            search_bases.append(b)
    for b in search_bases:
        t = b / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        if t.is_file():
            return t
    return None


def agy_clean_user_input(content: str) -> str:
    txt = strip_xml_tag(content, "USER_REQUEST")
    txt = re.sub(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", txt, flags=re.DOTALL).strip()
    return txt


def agy_peek_transcript(path: Path) -> tuple[str, int]:
    first_user = ""
    user_count = 0
    for line in read_head_lines(path, max_bytes=65536, max_lines=60):
        try:
            o = json.loads(line)
        except Exception:
            continue
        if o.get("type") == "USER_INPUT" and o.get("content"):
            txt = agy_clean_user_input(str(o["content"]))
            if txt and not is_noise_user_text(txt):
                user_count += 1
                if not first_user:
                    first_user = txt
    return first_user, user_count


def list_agy(cwd: str, limit: int, exclude_ids: set[str], include_self: bool) -> list[dict[str, Any]]:
    variants = cwd_variants(cwd)
    merged: dict[str, dict[str, Any]] = {}

    for base in agy_base_dirs():
        conn = open_sqlite_ro(base / "conversation_summaries.db")
        if not conn:
            continue
        try:
            rows = conn.execute(
                """
                SELECT conversation_id, title, preview, step_count, last_modified_time,
                       workspace_uris, parent_conversation_id, app_data_dir
                FROM conversation_summaries
                WHERE (parent_conversation_id IS NULL OR parent_conversation_id = '')
                ORDER BY last_modified_time DESC
                LIMIT 300
                """
            ).fetchall()
            for r in rows:
                cid, title, preview, steps, lmt, uris_raw, _, app_dir = r
                cid = str(cid)
                if cid in exclude_ids:
                    continue
                if not agy_workspace_matches(str(uris_raw or ""), variants):
                    continue
                epoch = parse_ts_to_epoch(lmt)
                tpath = agy_resolve_transcript(cid, str(app_dir or base.name))
                existing = merged.get(cid)
                if existing:
                    # Keep richest metadata across cli & desktop DBs
                    if not existing["title"] and title:
                        existing["title"] = str(title)
                    if not existing["preview"] and preview:
                        existing["preview"] = str(preview)
                    if epoch > existing["updated_epoch"]:
                        existing["updated_epoch"] = epoch
                    if not existing["path"] and tpath:
                        existing["path"] = str(tpath)
                    if int(steps or 0) > existing["step_count"]:
                        existing["step_count"] = int(steps or 0)
                else:
                    merged[cid] = {
                        "harness": "agy",
                        "id": cid,
                        "path": str(tpath) if tpath else "",
                        "cwd": cwd,
                        "app_data_dir": str(app_dir or base.name),
                        "title": str(title or ""),
                        "preview": str(preview or ""),
                        "step_count": int(steps or 0),
                        "updated_epoch": epoch,
                    }
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    ordered = sorted(merged.values(), key=lambda x: x["updated_epoch"], reverse=True)
    results: list[dict[str, Any]] = []
    for item in ordered:
        first_user = ""
        user_count = 0
        tpath = Path(item["path"]) if item["path"] else None
        if tpath and tpath.is_file():
            first_user, user_count = agy_peek_transcript(tpath)
            item["size_kb"] = round(tpath.stat().st_size / 1024, 1)
        else:
            item["size_kb"] = 0.0
        if not include_self and user_count <= 1 and is_self_resume_prompt(first_user):
            continue
        title = item["title"] or clean_inline(first_user, 80) or "(untitled)"
        summary = item["preview"] or first_user or title
        item["title"] = clean_inline(title, 100)
        item["summary"] = clean_inline(summary, 200)
        item["updated_at"] = fmt_local_time(item["updated_epoch"])
        item.pop("preview", None)
        results.append(item)
        if len(results) >= limit:
            break
    return results


def read_agy(session_id_or_path: str, cwd: str, turns: int) -> dict[str, Any]:
    cid = session_id_or_path
    tpath: Path | None = None
    title = ""
    updated_at = ""

    p_cand = Path(os.path.expanduser(session_id_or_path))
    if p_cand.is_file():
        tpath = p_cand
    else:
        for base in agy_base_dirs():
            conn = open_sqlite_ro(base / "conversation_summaries.db")
            if not conn:
                continue
            try:
                row = conn.execute(
                    "SELECT conversation_id, title, last_modified_time, app_data_dir FROM conversation_summaries WHERE conversation_id = ? OR conversation_id LIKE ? ORDER BY last_modified_time DESC LIMIT 1",
                    (session_id_or_path, f"{session_id_or_path}%"),
                ).fetchone()
                if row:
                    cid = str(row[0])
                    if row[1] and not title:
                        title = str(row[1])
                    if row[2] and not updated_at:
                        updated_at = fmt_local_time(parse_ts_to_epoch(row[2]))
                    tpath = agy_resolve_transcript(cid, str(row[3] or base.name))
                    if tpath and title:
                        break
            except sqlite3.Error:
                pass
            finally:
                conn.close()
        if not tpath:
            tpath = agy_resolve_transcript(cid)

    if not tpath or not tpath.is_file():
        return {"error": f"Antigravity conversation transcript not found: {session_id_or_path}"}

    first_user, _ = agy_peek_transcript(tpath)
    tail = read_tail_lines(tpath, max_bytes=1024 * 1024)
    recent_msgs: list[dict[str, str]] = []
    last_ts = tpath.stat().st_mtime

    for line in tail:
        try:
            o = json.loads(line)
        except Exception:
            continue
        if o.get("created_at"):
            last_ts = max(last_ts, parse_ts_to_epoch(o["created_at"]))
        t = o.get("type")
        if t == "USER_INPUT" and o.get("content"):
            txt = agy_clean_user_input(str(o["content"]))
            if txt and not is_noise_user_text(txt):
                recent_msgs.append({"role": "user", "text": truncate_block(txt, 1400)})
        elif t == "PLANNER_RESPONSE" and o.get("content"):
            txt = str(o["content"]).strip()
            if txt:
                recent_msgs.append({"role": "assistant", "text": truncate_block(txt, 1400)})

    # List top-level markdown artifacts in brain/<cid>/
    brain_dir = tpath.parents[2]
    artifacts = [
        str(p)
        for p in sorted(brain_dir.glob("*.md"))
        if p.is_file() and not p.name.endswith(".metadata.json")
    ]

    return {
        "harness": "agy",
        "id": cid,
        "path": str(tpath),
        "cwd": cwd,
        "title": title or clean_inline(first_user, 80) or "(untitled)",
        "updated_at": updated_at or fmt_local_time(last_ts),
        "first_user_prompt": truncate_block(first_user, 800) if first_user else "",
        "artifacts": artifacts,
        "recent_turns": recent_msgs[-(turns * 2) :],
    }


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def normalize_harness_name(name: str) -> str:
    n = (name or "auto").strip().lower()
    aliases = {
        "claude": "cc",
        "claude-code": "cc",
        "claudecode": "cc",
        "antigravity": "agy",
        "antigravity-cli": "agy",
        "pi": "omp",
        "oh-my-pi": "omp",
    }
    return aliases.get(n, n)


def format_list_text(payload: dict[str, Any]) -> str:
    lines = [
        f"Harness: {payload['harness']} (detected: {payload['detected_harness']} via {payload['detection_reason']})",
        f"Project: {payload['cwd']}",
    ]
    if payload.get("excluded_current_id"):
        lines.append(f"Skipped current session: {payload['excluded_current_id']}")
    sessions = payload["sessions"]
    if not sessions:
        lines.append("No matching conversations found.")
        return "\n".join(lines)
    lines.append(f"Found {len(sessions)} conversation(s):")
    for i, s in enumerate(sessions, 1):
        branch = f" [{s['git_branch']}]" if s.get("git_branch") else ""
        h_tag = f"[{s['harness']}] " if payload["harness"] == "all" else ""
        lines.append(f"\n{i}. {h_tag}{s['title']}{branch}")
        lines.append(f"   ID:      {s['id']}")
        lines.append(f"   Updated: {s['updated_at']}  ({s.get('size_kb', 0)} KB)")
        if s.get("summary"):
            lines.append(f"   Summary: {s['summary']}")
        lp = s.get("last_prompt", "")
        sm = s.get("summary", "")
        if lp and not (sm and sm.startswith(lp[:40].rstrip("…"))):
            lines.append(f"   Last:    {lp}")
        if s.get("path"):
            lines.append(f"   Path:    {s['path']}")
    return "\n".join(lines)


def format_read_text(data: dict[str, Any]) -> str:
    if data.get("error"):
        return f"ERROR: {data['error']}"
    lines = [
        f"Harness: {data['harness']}",
        f"ID:      {data['id']}",
        f"Title:   {data.get('title', '')}",
        f"CWD:     {data.get('cwd', '')}",
        f"Updated: {data.get('updated_at', '')}",
    ]
    if data.get("git_branch"):
        lines.append(f"Branch:  {data['git_branch']}")
    if data.get("path"):
        lines.append(f"Path:    {data['path']}")
    if data.get("artifacts"):
        lines.append("Artifacts:")
        for a in data["artifacts"]:
            lines.append(f"  - {a}")
    if data.get("recap"):
        lines.append(f"\n--- Recap ---\n{data['recap']}")
    if data.get("summary"):
        lines.append(f"\n--- Summary ---\n{data['summary']}")
    if data.get("compaction_summary"):
        lines.append(f"\n--- Compaction Summary ---\n{data['compaction_summary']}")
    if data.get("first_user_prompt"):
        lines.append(f"\n--- Initial User Goal ---\n{data['first_user_prompt']}")
    if data.get("last_prompt"):
        lines.append(f"\n--- Last User Prompt ---\n{data['last_prompt']}")
    if data.get("last_agent_message"):
        lines.append(f"\n--- Last Agent Completion ---\n{data['last_agent_message']}")
    turns = data.get("recent_turns") or []
    if turns:
        lines.append(f"\n--- Recent Conversation ({len(turns)} messages) ---")
        for m in turns:
            role_label = "USER" if m["role"] == "user" else "ASSISTANT"
            lines.append(f"\n[{role_label}]\n{m['text']}")
    return "\n".join(lines)


def cmd_list(args: argparse.Namespace) -> int:
    runtime = detect_runtime()
    requested = normalize_harness_name(args.harness)
    harness = runtime["harness"] if requested == "auto" else requested

    cwd = norm_path(args.cwd or os.getcwd())
    same_runtime = harness in (runtime["harness"], "all")
    active_id = runtime.get("current_id", "") if same_runtime else ""
    exclude_ids = {x for x in [active_id, args.exclude_id or ""] if x}
    exclude_files = set()
    if same_runtime and runtime.get("current_file") and os.path.exists(runtime["current_file"]):
        exclude_files.add(norm_path(os.path.realpath(runtime["current_file"])))

    if harness == "unknown":
        payload = {
            "harness": "unknown",
            "detected_harness": "unknown",
            "detection_reason": runtime["reason"],
            "cwd": cwd,
            "sessions": [],
            "hint": "Pass --harness omp|cc|codex|agy|all",
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2) if args.format == "json" else format_list_text(payload))
        return 2

    targets = list(VALID_HARNESSES) if harness == "all" else [harness]
    sessions: list[dict[str, Any]] = []
    for h in targets:
        if h == "omp":
            sessions.extend(list_omp(cwd, args.limit, exclude_ids, exclude_files, args.include_self))
        elif h == "cc":
            sessions.extend(list_cc(cwd, args.limit, exclude_ids, args.include_self))
        elif h == "codex":
            sessions.extend(list_codex(cwd, args.limit, exclude_ids, args.include_self, args.include_archived))
        elif h == "agy":
            sessions.extend(list_agy(cwd, args.limit, exclude_ids, args.include_self))

    sessions.sort(key=lambda x: x.get("updated_epoch", 0.0), reverse=True)
    sessions = sessions[: args.limit]

    payload = {
        "harness": harness,
        "detected_harness": runtime["harness"],
        "detection_reason": runtime["reason"],
        "cwd": cwd,
        "excluded_current_id": active_id,
        "sessions": sessions,
    }
    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_list_text(payload))
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    runtime = detect_runtime()
    requested = normalize_harness_name(args.harness)
    harness = runtime["harness"] if requested == "auto" else requested
    cwd = norm_path(args.cwd or os.getcwd())

    if harness not in VALID_HARNESSES:
        err = {"error": f"Unknown harness '{harness}'. Pass --harness omp|cc|codex|agy."}
        print(json.dumps(err, ensure_ascii=False, indent=2) if args.format == "json" else err["error"])
        return 2

    if harness == "omp":
        data = read_omp(args.id, cwd, args.turns)
    elif harness == "cc":
        data = read_cc(args.id, cwd, args.turns)
    elif harness == "codex":
        data = read_codex(args.id, cwd, args.turns)
    else:
        data = read_agy(args.id, cwd, args.turns)

    if args.format == "json":
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(format_read_text(data))
    return 1 if data.get("error") else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Multi-harness session finder & reader for /resume-new")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="List recent conversations for current project")
    p_list.add_argument("--harness", default="auto", help="auto|omp|cc|codex|agy|all")
    p_list.add_argument("--cwd", default="", help="Project working directory (defaults to current directory)")
    p_list.add_argument("--limit", type=int, default=10, help="Max sessions to return")
    p_list.add_argument("--exclude-id", default="", help="Additional session ID to skip")
    p_list.add_argument("--include-self", action="store_true", help="Do not filter /resume-new-only sessions")
    p_list.add_argument("--include-archived", action="store_true", help="Include archived Codex threads")
    p_list.add_argument("--format", choices=("text", "json"), default="text")
    p_list.set_defaults(func=cmd_list)

    p_read = sub.add_parser("read", help="Read structured resume context for a conversation")
    p_read.add_argument("--harness", default="auto", help="auto|omp|cc|codex|agy")
    p_read.add_argument("--id", required=True, help="Session/conversation ID (full or prefix) or file path")
    p_read.add_argument("--cwd", default="", help="Project working directory")
    p_read.add_argument("--turns", type=int, default=8, help="Recent user/assistant turn pairs to include")
    p_read.add_argument("--format", choices=("text", "json"), default="text")
    p_read.set_defaults(func=cmd_read)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
