---
name: resume-new
description: >-
  Resume the latest conversation for the current project across multi-harness
  agent tools. Automatically resolves the active harness's own session store:
  OMP (~/.omp), Claude Code (~/.claude), Codex (~/.codex), and Antigravity
  (~/.gemini/antigravity*). Trigger on /resume-new or when asked to load or
  resume the previous session in the current workspace.
---

# Resume Latest Conversation (`/resume-new`)

Locate and restore context from the latest conversation in the current working directory using the active harness's own storage.

## Harness Storage Mapping

| Harness | Auto-detect signals | Session store |
|---|---|---|
| `omp` | `PI_SESSION_FILE` / `PI_SESSION_ID` / `PI_ARTIFACTS_DIR` / `PI_CODING_AGENT_DIR` / `OMP_*` / parent `omp` | `~/.omp/agent/` (`agent.db`, `history.db`, `sessions/`) |
| `cc` | `CLAUDECODE` / `CLAUDE_CODE_*` / `CLAUDE_PROJECT_DIR` / parent `claude` | `~/.claude/projects/<encoded-cwd>/*.jsonl` |
| `codex` | `CODEX_THREAD_ID` / `CODEX_*` / parent `codex` | `~/.codex/` (`state_*.sqlite`, `session_index.jsonl`, `sessions/`) |
| `agy` | `ANTIGRAVITY_*` / parent `agy` or `antigravity` | `~/.gemini/antigravity-cli/` & `~/.gemini/antigravity/` (`conversation_summaries.db`, `brain/*/transcript.jsonl`) |

The bundled script automatically skips the current active session and brand-new `/resume-new`-only sessions.

## Workflow

> All commands below reference `scripts/resume_sessions.py` relative to this skill's directory — run them from the skill directory, or prefix the script with its absolute path.

### 1. Discover Recent Conversations

Run:

```bash
python3 scripts/resume_sessions.py list --cwd "$PWD" --limit 10
```

- If the user passed a harness argument (e.g. `/resume-new omp`, `/resume-new cc`, `/resume-new codex`, `/resume-new agy`, `/resume-new all`), append `--harness <name>`.
- If auto-detection reports `unknown` (isolated shell without env/parent visibility), re-run with `--harness <omp|cc|codex|agy>` matching your own runtime.
- If no conversations exist in the current harness for `$PWD`, say so clearly and offer to search across all harnesses (`--harness all`).

### 2. Present Latest Match and Confirm

Show the newest conversation (`#1`) concisely:
- Harness, Title, Session ID, Last Updated, Summary / Last Prompt

Ask for confirmation using the active harness's interactive prompt tool (`AskUserQuestion` / `ask_question` / `ask` / `request_user_input`, or numbered choices in plain text if unavailable):
1. 恢复并继续
2. 查看更多对话（列出最多 10 条历史会话供挑选）
3. 取消

If the user chooses **查看更多对话**, display the numbered list from Step 1 and let them pick one.

### 3. Load Conversation Context

Once a session is chosen, load its structured recap and recent turns:

```bash
python3 scripts/resume_sessions.py read --harness <harness> --id <session_id> --turns 8
```

- If the returned context is compacted or still missing specific details referenced by the user, re-run with `--turns 16` or read the reported `Path` / `Artifacts` files directly.

### 4. Brief and Continue

1. Summarize the prior session concisely: core objective, completed progress/conclusions, and pending work or blockers.
2. Ask whether to continue from where it left off (or immediately execute if the user already stated the next step).
