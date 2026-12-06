import json
import os
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel

from aivar_agent import tools
from aivar_agent.config import (
    COMMAND_DENYLIST,
    FAILOVER_COOLDOWN_SEC,
    FAILOVER_PASSES,
    MAX_HISTORY_TURNS,
    MODELS,
    TRACES_DIR,
    WORKSPACE_DIR,
)
from aivar_agent.tools import (
    edit_file,
    grep_search,
    list_files,
    read_file,
    run_command,
    todo_write,
    undo_last_checkpoint,
    write_file,
)

load_dotenv(encoding="utf-8-sig")  # utf-8-sig also tolerates a hidden BOM in .env
console = Console()


def _build_client() -> genai.Client:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is missing. Check your .env file.")
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=30000, retry_options=types.HttpRetryOptions(attempts=1)),
    )


ALL_TOOLS = {
    "list_files": list_files,
    "read_file": read_file,
    "write_file": write_file,
    "edit_file": edit_file,
    "grep_search": grep_search,
    "run_command": run_command,
    "todo_write": todo_write,
}

# Runtime context flags injected uniformly per tool name
TOOL_CONTEXT_KWARGS = {
    "run_command": lambda auto_approve, quiet: {"auto_approve": auto_approve},
    "todo_write": lambda auto_approve, quiet: {"quiet": quiet},
}


def _load_project_memory() -> str:
    """Loads optional workspace/AGENT.md instructions if present."""
    agent_md = WORKSPACE_DIR / "AGENT.md"
    if agent_md.exists() and agent_md.is_file():
        return f"\n\nProject-Specific Instructions (from AGENT.md):\n{agent_md.read_text(encoding='utf-8')[:3000]}"
    return ""


def _system_instruction(active_tool_names: set[str]) -> str:
    rules = [
        "You are an autonomous AI software engineering agent operating inside a sandboxed `workspace/` directory.",
        "Workflow rules:",
    ]
    if "todo_write" in active_tool_names:
        rules.append("- For multi-step tasks, call `todo_write` first to outline a brief plan.")
    rules.append("- Inspect existing files with `list_files`, `read_file`, or `grep_search` before modifying code.")
    if "edit_file" in active_tool_names:
        rules.append("- Prefer `edit_file` for targeted fixes on existing files and `write_file` for new files.")
    else:
        rules.append("- Use `write_file` to create or update files.")
    rules.append(
        "- Always verify your work by running tests or executing the script via `run_command` before finishing."
    )
    rules.append(
        "- If a command fails (non-zero exit code or STDERR), diagnose the error, fix the code, and re-run."
    )
    return "\n".join(rules) + _load_project_memory()


def _format_turn_for_summary(msg: types.Content) -> str:
    parts_summary = []
    for p in msg.parts or []:
        if getattr(p, "text", None):
            parts_summary.append(p.text[:300])
        elif getattr(p, "function_call", None):
            fc = p.function_call
            parts_summary.append(f"call:{fc.name}({json.dumps(dict(fc.args or {}), sort_keys=True)[:150]})")
        elif getattr(p, "function_response", None):
            fr = p.function_response
            parts_summary.append(f"result:{fr.name}->{str(fr.response)[:150]}")
    return f"{msg.role}: " + " | ".join(parts_summary)


def _summarize_dropped_turns(client: genai.Client, dropped: list[types.Content]) -> str | None:
    if not dropped:
        return None
    transcript = "\n".join(_format_turn_for_summary(m) for m in dropped)
    prompt = (
        "Summarize the following earlier agent steps concisely in 3-5 bullet points, "
        "preserving key files read/edited, test outcomes, and errors:\n\n"
        f"{transcript[:6000]}"
    )
    try:
        resp = client.models.generate_content(
            model=MODELS[0],
            contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
            config=types.GenerateContentConfig(temperature=0.1),
        )
        summary = (getattr(resp, "text", None) or "").strip()
        return summary or None
    except Exception:
        return None


def _has_function_response(msg: types.Content) -> bool:
    return any(getattr(p, "function_response", None) is not None for p in (msg.parts or []))


def _trim_history(
    messages: list[types.Content],
    client: genai.Client | None = None,
    max_turns: int = MAX_HISTORY_TURNS,
) -> list[types.Content]:
    """Keeps initial prompt plus recent turns, summarizing dropped middle turns with strict user/model alternation."""
    if len(messages) <= max_turns:
        return messages

    keep_tail = max(1, max_turns - 1)
    candidate = list(messages[-keep_tail:])
    if len(candidate) >= len(messages):
        candidate = list(messages[1:])

    # Prefer cutting at the earliest plain-text user boundary; if none exists (single long tool-call run),
    # fall back to the earliest model boundary so no function_response is orphaned.
    plain_user_idx = next(
        (i for i, m in enumerate(candidate) if m.role == "user" and not _has_function_response(m)),
        None,
    )
    if plain_user_idx is not None:
        tail = candidate[plain_user_idx:]
    else:
        model_idx = next((i for i, m in enumerate(candidate) if m.role == "model"), None)
        tail = candidate[model_idx:] if model_idx is not None else []

    dropped_end = len(messages) - len(tail)
    dropped = messages[1:dropped_end] if dropped_end > 1 else []

    summary = _summarize_dropped_turns(client, dropped) if (client is not None and dropped) else None
    if summary:
        summary_turn = types.Content(
            role="model",
            parts=[types.Part.from_text(text=f"[Summary of earlier steps]\n{summary}")],
        )
        if not tail:
            return [messages[0], summary_turn]
        if tail[0].role == "user":
            return [messages[0], summary_turn, *tail]
        bridge = types.Content(role="user", parts=[types.Part.from_text(text="Continue from the summary above.")])
        return [messages[0], summary_turn, bridge, *tail]

    if not tail:
        return [messages[0]]
    if tail[0].role == "model":
        return [messages[0], *tail]
    trunc_notice = types.Content(
        role="model",
        parts=[types.Part.from_text(text="[Earlier turns truncated.]")],
    )
    return [messages[0], trunc_notice, *tail]


def call_gemini(
    client: genai.Client,
    messages: list[types.Content],
    active_tools: list,
    model_tracker: dict[str, str] | None = None,
):
    """Calls Gemini with explicit model failover, distinguishing transient vs fatal API errors."""
    last_error = None
    active_names = {fn.__name__ for fn in active_tools}
    trimmed_messages = _trim_history(messages, client=client)
    config = types.GenerateContentConfig(
        system_instruction=_system_instruction(active_names),
        tools=active_tools,
        temperature=0.2,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )

    for pass_num in range(1, FAILOVER_PASSES + 1):
        for model_name in MODELS:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=trimmed_messages,
                    config=config,
                )
                if model_tracker is not None:
                    model_tracker["model"] = model_name
                return response
            except errors.APIError as e:
                last_error = e
                if e.code in (429, 500, 502, 503, 504):
                    console.print(f"[yellow]Model {model_name} unavailable ({e.code}), switching to backup...[/yellow]")
                    continue
                raise RuntimeError(f"Fatal Gemini API Error ({e.code}): {e.message}") from e
            except Exception as e:
                last_error = e
                console.print(f"[yellow]Transient network issue on {model_name}: {e}, switching...[/yellow]")
                continue

        if pass_num < FAILOVER_PASSES:
            console.print(
                f"[yellow]All models busy on pass {pass_num}. "
                f"Waiting {FAILOVER_COOLDOWN_SEC}s before retrying...[/yellow]"
            )
            time.sleep(FAILOVER_COOLDOWN_SEC)

    raise RuntimeError(f"All fallback Gemini models failed. Last error: {last_error}")


def _is_cancelled(cancel: Any) -> bool:
    if cancel is None:
        return False
    if callable(cancel):
        return bool(cancel())
    is_set = getattr(cancel, "is_set", None)
    return bool(is_set()) if callable(is_set) else False


def _execute_tool_call(
    fn_name: str,
    fn_args: dict[str, Any],
    step: int,
    active_map: dict[str, Callable[..., str]],
    auto_approve: bool,
    quiet: bool,
    confirm_command: Callable[[str, int], bool] | None,
    emit: Callable[[dict[str, Any]], None],
) -> tuple[str, bool, str]:
    """Executes one tool call with uniform denylist, approval, and security reporting."""
    is_security_block = False
    security_reason = ""

    if fn_name == "run_command":
        cmd = fn_args.get("command", "")
        for blocked in COMMAND_DENYLIST:
            if re.search(blocked, cmd, flags=re.IGNORECASE):
                is_security_block = True
                security_reason = f"Security Error: Command blocked by denylist policy (matched `{blocked}`)."
                return security_reason, is_security_block, security_reason

        runner = active_map.get("run_command")
        if runner is None:
            return "Error: Tool 'run_command' is not available.", False, ""

        if not auto_approve and confirm_command is not None:
            approved = confirm_command(cmd, step)
            if not approved:
                return "Command cancelled by user.", False, ""
            result = runner(cmd, auto_approve=True)
        else:
            result = runner(cmd, auto_approve=auto_approve)
        return result, False, ""

    if fn_name == "todo_write":
        tasks = fn_args.get("tasks", [])
        completed = fn_args.get("completed", [])
        todo_fn = active_map.get("todo_write", todo_write)
        result = todo_fn(tasks=tasks, completed=completed, quiet=quiet)
        emit({
            "type": "plan_update",
            "tasks": list(tools._CURRENT_PLAN),
            "completed": list(completed or []),
        })
        return result, False, ""

    if fn_name == "edit_file":
        edit_fn = active_map.get("edit_file", edit_file)
        result = edit_fn(**fn_args)
        if "Diff:\n" in result:
            raw_diff = result.split("Diff:\n", 1)[1]
            emit({
                "type": "diff_ready",
                "step": step,
                "file_path": fn_args.get("file_path", ""),
                "diff": raw_diff,
            })
        if "Access denied" in result:
            is_security_block = True
            security_reason = result
        return result, is_security_block, security_reason

    if fn_name in active_map:
        try:
            extra_kwargs = TOOL_CONTEXT_KWARGS.get(fn_name, lambda *_: {})(auto_approve, quiet)
            result = active_map[fn_name](**fn_args, **extra_kwargs)
        except TypeError as e:
            result = f"Error: Invalid arguments for '{fn_name}': {e}"
        except Exception as e:
            result = f"Error executing '{fn_name}': {e}"

        if isinstance(result, str) and ("Access denied" in result or "Security Error" in result):
            is_security_block = True
            security_reason = result
        return result, is_security_block, security_reason

    return f"Error: Tool '{fn_name}' is not available.", False, ""


def run_agent(
    user_prompt: str,
    messages: list[types.Content] | None = None,
    max_steps: int = 15,
    auto_approve: bool = False,
    quiet: bool = False,
    enabled_tools: list[str] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    confirm_command: Callable[[str, int], bool] | None = None,
    cancel: Any = None,
    client_factory: Callable[[], genai.Client] | None = None,
    llm_caller: Callable[..., Any] | None = None,
    tool_overrides: dict[str, Callable[..., str]] | None = None,
    recent_calls: list[str] | None = None,
) -> dict[str, Any]:
    """Shared ReAct agent loop used by CLI, web server, and evaluation harness."""
    if messages is None:
        messages = []
    if recent_calls is None:
        recent_calls = []

    def emit(event: dict[str, Any]) -> None:
        if on_event is not None:
            on_event(event)

    active_map = (
        {name: ALL_TOOLS[name] for name in enabled_tools if name in ALL_TOOLS}
        if enabled_tools is not None
        else dict(ALL_TOOLS)
    )
    if tool_overrides:
        for name, fn in tool_overrides.items():
            if name in active_map:
                active_map[name] = fn
    active_tool_list = list(active_map.values())

    active_client_factory = client_factory or _build_client
    active_llm_caller = llm_caller or call_gemini

    try:
        client = active_client_factory()
    except Exception as e:
        if on_event is None:
            raise
        if not os.getenv("GEMINI_API_KEY") or "GEMINI_API_KEY" in str(e):
            error_msg = (
                "GEMINI_API_KEY is missing from environment. Please create a .env file "
                "in the project root with GEMINI_API_KEY=your_gemini_api_key and restart."
            )
            emit({"type": "error", "message": error_msg, "title": "GEMINI_API_KEY Missing", "code": "MISSING_KEY"})
        else:
            error_msg = (
                f"Failed to initialize Gemini client: {e}. Please check your GEMINI_API_KEY in .env."
            )
            emit({"type": "error", "message": error_msg, "title": "Client Initialization Error", "code": "INIT_ERROR"})
        emit({"type": "done"})
        return {"success": False, "error": error_msg, "model": MODELS[0]}

    messages.append(types.Content(role="user", parts=[types.Part.from_text(text=user_prompt)]))

    start_time = time.perf_counter()
    total_tokens = 0
    trace_events: list[dict[str, Any]] = []
    model_tracker = {"model": MODELS[0]}

    emit({"type": "run_started", "prompt": user_prompt, "max_steps": max_steps})

    try:
        for step in range(1, max_steps + 1):
            if _is_cancelled(cancel):
                elapsed = time.perf_counter() - start_time
                cancel_msg = "Agent run cancelled."
                emit({"type": "cancelled", "step": step - 1, "message": cancel_msg})
                return {
                    "success": False,
                    "cancelled": True,
                    "steps": step - 1,
                    "tokens": total_tokens,
                    "elapsed": elapsed,
                    "output": cancel_msg,
                    "model": model_tracker["model"],
                }

            if not quiet:
                console.print(f"\n[bold cyan]--- Step {step}/{max_steps}: Agent Thinking ---[/bold cyan]")
            emit({"type": "step_start", "step": step, "max_steps": max_steps})

            try:
                if active_llm_caller is call_gemini:
                    response = active_llm_caller(client, messages, active_tool_list, model_tracker=model_tracker)
                else:
                    response = active_llm_caller(client, messages, active_tool_list)
            except Exception as e:
                if on_event is None:
                    raise
                err_msg = f"Gemini API failure at step {step}: {e}"
                emit({
                    "type": "error",
                    "step": step,
                    "message": err_msg,
                    "title": "Gemini API Error",
                    "code": "API_ERROR",
                })
                return {
                    "success": False,
                    "steps": step,
                    "tokens": total_tokens,
                    "elapsed": time.perf_counter() - start_time,
                    "output": err_msg,
                    "model": model_tracker["model"],
                }

            if response.usage_metadata and response.usage_metadata.total_token_count:
                total_tokens += response.usage_metadata.total_token_count

            emit({
                "type": "telemetry",
                "steps": step,
                "max_steps": max_steps,
                "tokens": total_tokens,
                "model": model_tracker["model"],
            })

            if (
                not response.candidates
                or not response.candidates[0].content
                or not response.candidates[0].content.parts
            ):
                msg = "Agent stopped: Received an empty or safety-blocked model response."
                messages.append(types.Content(role="model", parts=[types.Part.from_text(text=msg)]))
                emit({"type": "assistant_done", "step": step, "text": msg, "success": False})
                return {
                    "success": False,
                    "steps": step,
                    "tokens": total_tokens,
                    "elapsed": time.perf_counter() - start_time,
                    "output": msg,
                    "model": model_tracker["model"],
                }

            assistant_content = response.candidates[0].content
            messages.append(assistant_content)

            function_calls = [p.function_call for p in assistant_content.parts if p.function_call]

            if not function_calls:
                final_text = response.text or "(Task completed with no text summary.)"
                elapsed = time.perf_counter() - start_time
                if not quiet:
                    console.print(Panel(Markdown(final_text), title="✅ Agent Finished", border_style="green"))
                    console.print(f"[dim]Stats: {step} steps | {total_tokens} tokens | {elapsed:.2f}s[/dim]")
                emit({
                    "type": "assistant_done",
                    "step": step,
                    "text": final_text,
                    "steps": step,
                    "tokens": total_tokens,
                    "elapsed": round(elapsed, 2),
                    "success": True,
                })
                _save_trace(user_prompt, trace_events, success=True, steps=step, tokens=total_tokens, elapsed=elapsed)
                return {
                    "success": True,
                    "steps": step,
                    "tokens": total_tokens,
                    "elapsed": elapsed,
                    "output": final_text,
                    "model": model_tracker["model"],
                }

            response_parts = []
            for call in function_calls:
                if _is_cancelled(cancel):
                    elapsed = time.perf_counter() - start_time
                    cancel_msg = "Agent run cancelled."
                    emit({"type": "cancelled", "step": step, "message": cancel_msg})
                    return {
                        "success": False,
                        "cancelled": True,
                        "steps": step,
                        "tokens": total_tokens,
                        "elapsed": elapsed,
                        "output": cancel_msg,
                        "model": model_tracker["model"],
                    }

                fn_name = call.name
                fn_args = dict(call.args) if call.args else {}
                call_sig = f"{fn_name}:{json.dumps(fn_args, sort_keys=True)}"
                recent_calls.append(call_sig)

                if not quiet:
                    console.print(f"[bold yellow]🔧 Tool Call:[/bold yellow] {fn_name}({fn_args})")
                emit({"type": "tool_call", "step": step, "tool": fn_name, "args": fn_args})

                result, is_security_block, security_reason = _execute_tool_call(
                    fn_name=fn_name,
                    fn_args=fn_args,
                    step=step,
                    active_map=active_map,
                    auto_approve=auto_approve,
                    quiet=quiet,
                    confirm_command=confirm_command,
                    emit=emit,
                )

                if len(recent_calls) >= 3 and len(set(recent_calls[-3:])) == 1:
                    result += (
                        "\n\n[SYSTEM WARNING]: You have repeated this exact tool call 3 times. "
                        "Stop repeating it and try a different approach."
                    )

                if is_security_block:
                    emit({
                        "type": "security_block",
                        "step": step,
                        "tool": fn_name,
                        "reason": security_reason,
                        "args": fn_args,
                    })

                if not quiet:
                    preview = result if len(result) <= 600 else result[:600] + "\n... [truncated in CLI]"
                    console.print(Panel(preview, title=f"Result from {fn_name}", border_style="blue"))

                trace_events.append({"step": step, "tool": fn_name, "args": fn_args, "result_preview": result[:300]})
                emit({
                    "type": "tool_result",
                    "step": step,
                    "tool": fn_name,
                    "args": fn_args,
                    "result": result,
                    "is_security_block": is_security_block,
                })

                if fn_name in {"write_file", "edit_file", "run_command"}:
                    emit({
                        "type": "file_mutation",
                        "step": step,
                        "tool": fn_name,
                        "file_path": fn_args.get("file_path", ""),
                    })

                response_parts.append(
                    types.Part.from_function_response(name=fn_name, response={"result": result})
                )

            messages.append(types.Content(role="user", parts=response_parts))

        elapsed = time.perf_counter() - start_time
        timeout_msg = f"Stopped after reaching max_steps={max_steps}."
        messages.append(types.Content(role="model", parts=[types.Part.from_text(text=timeout_msg)]))
        if not quiet:
            console.print(f"[bold red]{timeout_msg}[/bold red]")
        emit({
            "type": "assistant_done",
            "step": max_steps,
            "text": timeout_msg,
            "steps": max_steps,
            "tokens": total_tokens,
            "elapsed": round(elapsed, 2),
            "success": False,
        })
        _save_trace(user_prompt, trace_events, success=False, steps=max_steps, tokens=total_tokens, elapsed=elapsed)
        return {
            "success": False,
            "steps": max_steps,
            "tokens": total_tokens,
            "elapsed": elapsed,
            "output": timeout_msg,
            "model": model_tracker["model"],
        }
    finally:
        emit({"type": "done"})


def _save_trace(prompt: str, events: list[dict], success: bool, steps: int, tokens: int, elapsed: float) -> None:
    record = {
        "timestamp": datetime.now(UTC).isoformat(),
        "prompt": prompt,
        "success": success,
        "steps": steps,
        "tokens": tokens,
        "elapsed_sec": round(elapsed, 2),
        "events": events,
    }
    trace_file = TRACES_DIR / "runs.jsonl"
    with trace_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def run_cli() -> None:
    console.print(
        Panel(
            "[bold green]AIVAR Personal AI Coding Agent (v2 Hardened)[/bold green]\n"
            "Commands: [bold]/undo[/bold] to roll back last file edit | [bold]exit[/bold] to quit.",
            expand=False,
        )
    )
    conversation_history: list[types.Content] = []
    while True:
        try:
            task = input("\nYou > ").strip()
            if not task:
                continue
            if task.lower() in {"exit", "quit"}:
                break
            if task.lower() == "/undo":
                msg = undo_last_checkpoint()
                console.print(f"[bold magenta]↩ {msg}[/bold magenta]")
                continue
            run_agent(task, messages=conversation_history, auto_approve=False)
        except KeyboardInterrupt:
            console.print("\n[yellow]Session interrupted. Goodbye![/yellow]")
            break


if __name__ == "__main__":
    run_cli()
