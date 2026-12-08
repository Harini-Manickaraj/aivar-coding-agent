# AIVAR Autonomous AI Coding Agent

![Tests](https://github.com/Harini-Manickaraj/aivar-coding-agent/actions/workflows/tests.yml/badge.svg)

A sandboxed autonomous software engineering agent built in Python using the Google GenAI SDK (`gemini-3.8-flash` / `gemini-3.1-pro-preview` / `gemini-3.5-flash-lite` failover), featuring a shared ReAct loop for CLI and web UI, isolated workspace Git checkpoints with `/undo`, human-in-the-loop shell approvals, optional Docker command isolation, and an automated multi-trial + ablation evaluation suite.

## Demo Video
* **Full Walkthrough & Web Workbench Demo:** [Watch Video](https://drive.google.com/file/d/1bIHL_l0-lcP5iX4csZov3DsCdpdHm23b/view?usp=drive_link)

## Package Layout
* `aivar_agent/config.py`: Centralized paths, model failover list, command denylist, port/CORS origin helpers, and Docker settings.
* `aivar_agent/tools.py`: Sandboxed file tools, isolated `workspace/.git` checkpoints, unified diffs, and `run_command` (local default or optional `AIVAR_EXEC_MODE=docker` isolation).
* `aivar_agent/agent.py`: Shared ReAct loop (`run_agent`) with `on_event`, `confirm_command`, and `cancel` callbacks, model failover, history summarization with safe fallback, and JSONL telemetry (`traces/runs.jsonl`).
* `aivar_agent/server.py`: FastAPI workbench transport layer with `TrustedHostMiddleware`, dynamic Host/env-port CORS, per-process `SESSION_TOKEN` validation, and SSE streaming.

## Quick Start
```bash
pip install -r requirements.txt
cp .env.example .env                    # Add your GEMINI_API_KEY
python -m aivar_agent                   # Interactive CLI (supports /undo and exit)
python -m uvicorn aivar_agent.server:app  # Web Workbench UI (set AIVAR_PORT to override port)
```

Optional Docker sandbox mode for `run_command` (falls back to local execution with a notice if Docker is unavailable):
```bash
export AIVAR_EXEC_MODE=docker
```

## Verification & Benchmarks
```bash
python -m unittest discover -s tests -v     # 25 unit, security, hardening & web tests
python evals/run_evals.py --runs 3          # 7 tasks x 3 trials (pass@3) + ablation -> evals/results/<timestamp>.json
```

* **Multi-Trial Reliability (`pass@3` on `T1`–`T6`):** 18/18 trials passed across the 6 original tasks (`T1`–`T6`), including an independent edge-case test suite for `T2`. (`T7_inventory_ledger` has been added for larger-file ablation and has not yet been evaluated against the live Gemini API.)
* **Ablation Findings:** Removing `todo_write` and `edit_file` on small 10-line files (`T1`, `T3`) reduced median steps from `10–12` to `7–8` and cut token usage by ~54%. Larger-file ablation (`T7_inventory_ledger`) is currently **untested on larger files**.

See [`REPORT.md`](./REPORT.md) for the summary, architecture diagram, threat model, recorded `T1`–`T6` results, and known limitations, and [`CHANGES.md`](./CHANGES.md) for the hardening changelog.

## Known Limitations

- In default local mode (`AIVAR_EXEC_MODE=local`), `run_command` uses a regex denylist + `[y/n]` approval, not an OS sandbox (e.g., inline Python can bypass the regex check, as documented in `tests/test_hardening.py`). Set `AIVAR_EXEC_MODE=docker` for `--network none --read-only` container isolation.
- Denylist can block harmless commands (e.g. `os.environ` matches the `.env` rule).
- `/undo` covers only `write_file` / `edit_file`, not shell commands.

## Live Demo & Video Walkthrough

* **Live Web Application:** [https://aivar-coding-agent.onrender.com/](https://aivar-coding-agent.onrender.com/)
* **Video Demonstration:** [Watch Full Demo Video on Google Drive](https://drive.google.com/file/d/1vqeo4ynM9C1v80KVIXK5C0vDXfCn_DM2/view?usp=drive_link)
