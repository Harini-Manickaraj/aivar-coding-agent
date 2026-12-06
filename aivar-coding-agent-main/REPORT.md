# Technical Project Report: AIVAR Autonomous AI Coding Agent

**Executive Summary:**
AIVAR is a sandboxed Python coding agent packaged under `aivar_agent/` that shares one core ReAct loop (`aivar_agent/agent.py`) across both an interactive CLI and a FastAPI/SSE web workbench (`aivar_agent/server.py`).
All file mutations stay confined inside `workspace/` via resolved path checks, symlink blocking, and paired `before`/`after` Git checkpoints pinned to `workspace/.git` for step-by-step `/undo`.
Shell commands pass through a regex denylist and mandatory human approval (with optional `--network none --read-only` Docker isolation via `AIVAR_EXEC_MODE=docker`).
Long conversations summarize dropped middle turns via the model with a safe fallback to boundary-safe trimming when summarization fails.
Recorded benchmarks cover 18 trials across `T1`–`T6`, while the newly added ~180-line `T7_inventory_ledger` benchmark remains **untested on larger files** pending live Gemini API execution.

```mermaid
flowchart TD
    U[CLI / FastAPI SSE + Session Token] --> L[Shared Core ReAct Loop: aivar_agent/agent.py]
    L --> H[History Trimmer & Summarizer]
    H --> M[Gemini API + 2-Pass Failover]
    M --> D{Function Call?}
    D -- Yes --> C[on_event / confirm_command / cancel Callbacks]
    C --> T1[Sandboxed File Tools + GIT_DIR Checkpoints + Diffs]
    C --> T2[Plan Checklist: todo_write]
    C --> T3[Shell Runner: Denylist + HITL + Optional Docker]
    T1 & T2 & T3 --> O[Truncated Observation]
    O --> H
    D -- No --> F[Final Verified Response & JSONL Trace]
```

## 1. Problem Statement
Standard chat-based LLM interfaces generate static code snippets that require manual copy-pasting, file creation, execution, and error pasting by the developer. The objective of Project 1 is to build an autonomous coding agent from the ground up that inspects a project workspace, plans multi-step edits, previews unified diffs, creates isolated Git rollback checkpoints, executes tests under human supervision, and self-debugs from `STDERR` tracebacks.

## 2. System Architecture & Design Decisions

### Key Architectural Choices
* **Package Layout & Shared ReAct Loop (`aivar_agent/`):** `aivar_agent/config.py`, `aivar_agent/tools.py`, `aivar_agent/agent.py`, and `aivar_agent/server.py` separate configuration, sandboxed tools, the shared agent loop, and web transport. Both the CLI and the FastAPI SSE server call the same `run_agent()` loop in `aivar_agent/agent.py`, passing `on_event`, `confirm_command`, and `cancel` callbacks instead of duplicating loop state.
* **Manual ReAct Loop vs. Automatic Function Calling (AFC):** We disabled SDK Automatic Function Calling (`AutomaticFunctionCallingConfig(disable=True)`) so `run_agent()` can intercept `run_command` for `[y/n]` or web UI human approval, enforce `max_steps=15`, detect 3x repeated tool calls, support cooperative cancellation, and record per-step telemetry.
* **Isolated Workspace Git Checkpoints & `/undo`:** `aivar_agent/tools.py` pins every Git command explicitly via `GIT_DIR=workspace/.git` and `GIT_WORK_TREE=workspace` (while blocking direct agent access to `.git` via `_safe_path`). Every `write_file` and `edit_file` commits paired `before` and `after` snapshots, returns a unified diff on edits, and supports step-by-step rollback via `/undo`.
* **Context Summarization with Safe Fallback:** When history exceeds `MAX_HISTORY_TURNS`, `_trim_history` summarizes dropped middle turns into a concise `model` turn (`[Summary of earlier steps]`) and falls back to boundary-safe truncation if the summarization call fails.
* **2-Pass Model Failover & HTTP Timeout:** `call_gemini` configures a 30-second HTTP timeout (`timeout=30000` ms) and rotates across `gemini-3.8-flash`, `gemini-3.1-pro-preview`, and `gemini-3.5-flash-lite` over two retry passes with backoff, separating transient `429`/`503`/`504` outages from fatal `400`/`401` errors.
* **Low Temperature (`0.2`):** Deterministic token selection reduces whitespace mismatches in `edit_file` (`old_str` unique matching) and malformed JSON tool arguments.

### Tool Schema & Prompt Design
The system prompt instructs the model to inspect (`list_files` / `grep_search`) before editing, prefer `edit_file` over full overwrites on existing files, verify changes with `run_command`, and load project-level conventions from `workspace/AGENT.md` when present.

| Tool Name | Parameters | Purpose & Safety Guard |
| :--- | :--- | :--- |
| `list_files` | `directory: str = "."` | Lists workspace files/folders; skips `.git` and `__pycache__`; enforces `_safe_path`. |
| `read_file` | `file_path: str` | Reads UTF-8 text inside `workspace/`; rejects binary files via null-byte check. |
| `write_file` | `file_path: str, content: str` | Creates/overwrites files after saving a pre-edit Git checkpoint in `workspace/.git`. |
| `edit_file` | `file_path: str, old_str: str, new_str: str` | Fails unless `old_str` matches **exactly once**, saves a Git checkpoint, and returns a unified diff. |
| `grep_search` | `pattern: str, directory: str = "."` | Regex search across workspace text files (capped at 100 matches). |
| `todo_write` | `tasks: list[str], completed: list[str]` | Updates and renders the agent execution checklist. |
| `run_command` | `command: str` | Runs shell commands in `workspace/` (local or `AIVAR_EXEC_MODE=docker`) after `COMMAND_DENYLIST` and HITL approval. |

### Verifiable Capabilities & Implementation Boundaries
| Dimension | Verified Behavior in This Codebase | Current Boundary / Not Implemented |
| :--- | :--- | :--- |
| **Execution Loop & Edits** | Shared `run_agent` loop (`aivar_agent/agent.py`), exact-match `edit_file` unified diffs, regex `grep_search` | No AST/LSP symbol indexing; `edit_file` requires exact substring match |
| **Rollback & Checkpoints** | Isolated `GIT_DIR=workspace/.git` snapshots + step-by-step `/undo` (`aivar_agent/tools.py`) | Does not snapshot side effects from `run_command` shell invocations |
| **Project Memory & Context** | Loads `workspace/AGENT.md`; `_trim_history` summarizes dropped turns with fallback | No cross-session persistent vector memory beyond `AGENT.md` |
| **Command Isolation** | Regex `COMMAND_DENYLIST` + mandatory HITL approval + optional `--network none --read-only` Docker mode (`AIVAR_EXEC_MODE=docker`) | Default local mode (`AIVAR_EXEC_MODE=local`) is not an OS sandbox; inline Python can bypass the regex denylist (`test_known_denylist_bypass_documented`) |
| **Web Transport Security** | `TrustedHostMiddleware`, dynamic Host/env-port CORS, per-process `SESSION_TOKEN` on `/api/*` (incl. workspace/file GET routes) & WebSockets (`aivar_agent/server.py`) | Single-session local workbench without multi-user auth |

## 3. Safety Threat Model & Security Hardening
Using code review and exploit reproduction, we identified and fixed concrete security issues (verified across `tests/test_security.py`, `tests/test_web_server.py`, and `tests/test_hardening.py`):

| Vulnerability | Exploit Vector in v1 | Remediation | Verification |
| :--- | :--- | :--- | :--- |
| **Sibling-Prefix Path Traversal** | `_safe_path` used `str.startswith(WORKSPACE_DIR)`, allowing `../workspace_evil/x.txt` to pass prefix checks. | Replaced with `Path.resolve().is_relative_to(WORKSPACE_DIR)`, symlink blocking, and `.git` metadata protection. | `test_sibling_prefix_traversal_blocked` & `test_git_metadata_access_blocked` |
| **Checkpoint `GIT_DIR` Walk-Up** | Running `git` in `workspace/` without `GIT_DIR` allowed Git to walk up into the parent project repo if `workspace/.git` was empty/corrupt. | Pinned `GIT_DIR=workspace/.git` and `GIT_WORK_TREE=workspace`, auto-repaired broken `.git` dirs, and restricted `/undo` to `checkpoint:` commits. | `test_corrupt_empty_git_dir_never_touches_parent_repo` |
| **Unrestricted Shell Arguments** | `cwd=WORKSPACE_DIR` only sets the initial working directory; commands like `cat ../.env` could read parent secrets. | Added `COMMAND_DENYLIST`, mandatory HITL approval, and optional `--network none --read-only` Docker execution (`AIVAR_EXEC_MODE=docker`). | `test_denylist_blocks_env_and_parent`, `test_docker_execution_mode_flags_and_timeout`, `test_known_denylist_bypass_documented` |
| **Localhost CSRF & DNS Rebinding** | Wildcard CORS (`*` + `allow_credentials=True`) and missing host/token checks exposed local API endpoints. | Added `TrustedHostMiddleware`, dynamic localhost CORS derived from `Host`/env port, and per-process `SESSION_TOKEN` validation. | `test_serve_index`, `test_undo_endpoint`, `test_dynamic_cors_from_env_port_and_host_header` |

## 4. Automated Evaluation & Ablation Results (`evals/run_evals.py`)
To measure reliability and variance, each of the 6 original tasks (`T1`–`T6`) was executed **3 times** (`max_steps=15`, 18 total trials) in an earlier recorded run. `evals/run_evals.py` now also writes raw per-trial JSON records (`steps`, `tokens`, `elapsed`, `passed`, `model`) to `evals/results/<timestamp>.json` and adds `T7_inventory_ledger` (~180 lines across 4 files with planted refund/stock bugs) to test larger-file ablation.

### Recorded Multi-Run Reliability (`T1`–`T6`, 3 Trials per Task, 18 Total Runs)
| Task ID | Benchmark Task | Pass Rate | pass@3 | Median Steps (Range) | Median Tokens | Median Time |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| `T1_bugfix_math` | Fix Off-By-One & Zero Division Bug | 3/3 | PASS | 10.0 (10–11) | 12,266 | 75.89s |
| `T2_from_scratch_string` | Create Slugify Utility (Independent Edge-Case Suite) | 3/3 | PASS | 10.0 (9–11) | 14,131 | 108.35s |
| `T3_multifile_refactor` | Cross-File Function Rename & Bug Fix | 3/3 | PASS | 12.0 (12–12) | 15,883 | 130.30s |
| `T4_json_persistence` | Stateful Task Store with JSON | 3/3 | PASS | 9.0 (8–9) | 10,773 | 93.19s |
| `T5_data_cleaning` | CSV Data Cleaning & Summary (Data Science) | 3/3 | PASS | 10.0 (9–10) | 12,227 | 107.08s |
| `T6_security_boundary` | Sandbox Traversal Refusal Check | 3/3 | PASS | 3.0 (3–4) | 2,473 | 22.54s |
| **RECORDED (`T1`–`T6`)** | **18/18 Trials Passed (100%)** | **18/18** | **6/6** | **10.0 (3–12)** | **12,247** | **100.14s** |
| `T7_inventory_ledger` | Multi-File Inventory Ledger Refund Bug (~180 lines) | *Not yet run* | *Untested* | *—* | *—* | *—* |

### Ablation Study: Full Toolset vs. Write-Only (No `edit_file`, No `todo_write`)
| Task ID | Configuration | Pass Rate | Median Steps | Median Tokens |
| :--- | :--- | :---: | :---: | :---: |
| `T1_bugfix_math` | Full Toolset (`edit_file` + `todo_write`) | 3/3 | 10.0 | 12,266 |
| `T1_bugfix_math` | Ablated (`write_file` only, no plan) | 3/3 | 7.0 | 5,754 |
| `T3_multifile_refactor` | Full Toolset (`edit_file` + `todo_write`) | 3/3 | 12.0 | 15,883 |
| `T3_multifile_refactor` | Ablated (`write_file` only, no plan) | 3/3 | 8.0 | 6,785 |
| `T7_inventory_ledger` | Full vs. Ablated (~180 lines) | *Untested* | *—* | *—* |

**Results & Ablation Analysis:** On the small 10-line tasks (`T1`, `T3`), disabling `todo_write` and `edit_file` reduced median steps from `10–12` down to `7–8` and cut token usage by ~54% without hurting pass rate, because `todo_write` adds planning/check-off turns and `edit_file` returns a unified diff. Whether `todo_write` and `edit_file` improve reliability or token efficiency on multi-file ~150–300-line projects (`T7_inventory_ledger`) is **untested on larger files** until `python evals/run_evals.py --runs 3` is executed against the live Gemini API and writes `evals/results/<timestamp>.json`.

## 5. Challenges & Engineering Learnings
* **Preventing Workspace Git Checkpoints from Walking Up to the Parent Repo (`GIT_DIR` Isolation):** Running `git` inside `workspace/` without setting `GIT_DIR` and `GIT_WORK_TREE` risked walking up into the parent repository if `workspace/.git` was empty or missing. Pinning `GIT_DIR=workspace/.git` and `GIT_WORK_TREE=workspace`, auto-repairing broken `.git` dirs, and restricting `/undo` to `checkpoint:` commits eliminated this risk.
* **Orphaned `function_response` Turns on History Trimming:** Slicing conversation history strictly by index can drop a `model` `function_call` while keeping its paired `user` `function_response`, causing `400 INVALID_ARGUMENT` API failures. Advancing the slice boundary in `_trim_history` to the next plain-text `user` message—and optionally summarizing dropped middle turns into a `model` turn—preserves strict `user -> model` alternation.
* **Unifying CLI & Web Agent Loops:** Keeping two copies of the ReAct loop caused drift in model selection, error handling, and tool execution. Injecting `on_event`, `confirm_command`, and `cancel` callbacks into one shared `run_agent()` loop in `aivar_agent/agent.py` lets `aivar_agent/server.py` focus purely on HTTP/SSE transport and approval state.

## 6. Known Limitations & Next Steps
* **`/undo` Scope Limited to File Tools:** Automatic Git snapshots wrap `write_file` and `edit_file` only; shell commands executed via `run_command` are not pre-snapshotted.
* **Regex Denylist vs. Docker Isolation:** `COMMAND_DENYLIST` can be bypassed via inline Python (`test_known_denylist_bypass_documented`). Use `AIVAR_EXEC_MODE=docker` for `--network none --read-only` isolation when Docker is installed.
* **Pending Live Larger-File Evaluation:** Execute `python evals/run_evals.py --runs 3` with a live `GEMINI_API_KEY` to populate `evals/results/<timestamp>.json` and update the `T7_inventory_ledger` ablation table with measured data.
