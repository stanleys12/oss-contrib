"""Headless Claude Code runner.

Runs `claude -p` with stream-json output so every assistant step / tool call is mirrored into
the events table (the UI tails it). Returns the final result text, structured output (if a
JSON schema was given), cost and turn count.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config, log


@dataclass
class ClaudeResult:
    ok: bool
    text: str = ""
    structured: dict | list | None = None
    cost_usd: float = 0.0
    turns: int = 0
    session_id: str = ""
    duration_s: float = 0.0
    error: str = ""
    transcript_path: str = ""
    tool_calls: list = field(default_factory=list)
    contract: dict = field(default_factory=dict)   # {"version", "source", "valid", "errors", "repaired"} when a schema was given


# This machine has no Docker and no Linux containers for the agents. An agent that believes otherwise
# starts Docker.app and polls it (it once ran ~22h on ~2 cores for a single Linux-only build). We stop that
# two ways, independent of permission mode: a PATH shim that makes `docker` and friends fail instantly, and a
# deny-list the harness also applies. Agents verify fixes with native macOS builds/tests instead.
BLOCK_DOCKER = ["Bash(docker:*)", "Bash(docker-compose:*)", "Bash(colima:*)", "Bash(nerdctl:*)",
                "Bash(open -a Docker:*)", "Bash(open -a docker:*)"]


def _nodocker_path() -> str:
    """A dir of failing stubs for docker-family commands, prepended to the agent's PATH."""
    d = config.ROOT / ".tools" / "nodocker"
    d.mkdir(parents=True, exist_ok=True)
    stub = ("#!/bin/sh\n"
            "echo 'docker/containers are not available on this machine; this engine runs native macOS "
            "builds and tests only. Pick a fix you can verify without a Linux container.' >&2\n"
            "exit 127\n")
    for name in ("docker", "docker-compose", "colima", "nerdctl"):
        f = d / name
        if not f.exists() or f.read_text() != stub:
            f.write_text(stub)
            f.chmod(0o755)
    return str(d)


def _summarize_tool(name: str, inp: dict) -> str:
    try:
        if name in ("Read", "Write", "Edit", "MultiEdit"):
            return f"{name} {inp.get('file_path', '')}"
        if name == "Bash":
            return f"Bash: {str(inp.get('command', ''))[:160]}"
        if name in ("Grep", "Glob"):
            return f"{name} {inp.get('pattern', '')} {inp.get('path', '') or ''}"
        if name in ("WebFetch", "WebSearch"):
            return f"{name} {inp.get('url') or inp.get('query', '')}"
        if name == "Agent":
            return f"Agent: {str(inp.get('description', ''))[:100]}"
        return f"{name} {json.dumps(inp)[:120]}"
    except Exception:
        return name


def run_claude(prompt: str, cwd: Path, *, model: str, max_turns: int, stage: str, repo: str | None,
               allowed_tools: list[str] | None = None, disallowed_tools: list[str] | None = None,
               skip_permissions: bool = False, json_schema: dict | None = None, max_budget_usd: float | None = None,
               append_system_prompt: str | None = None, transcript_path: Path | None = None, settings_json: dict | None = None,
               env_extra: dict | None = None, timeout_s: int = 3600,
               write_roots: list[Path] | None = None, resume_session: str | None = None) -> ClaudeResult:
    bin_ = config.claude_binary()
    cmd = [bin_, "-p", "--verbose", "--output-format", "stream-json", "--model", model, "--max-turns", str(max_turns)]
    if resume_session:
        cmd += ["--resume", resume_session]
    if skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    if allowed_tools:
        cmd += ["--allowedTools", *allowed_tools]
    dt = list(disallowed_tools or []) + BLOCK_DOCKER
    cmd += ["--disallowedTools", *dt]
    if json_schema:
        cmd += ["--json-schema", json.dumps(json_schema)]
    if max_budget_usd:
        cmd += ["--max-budget-usd", str(max_budget_usd)]
    if append_system_prompt:
        cmd += ["--append-system-prompt", append_system_prompt]
    settings = dict(settings_json or {})
    harness_mode = str(config.setting("HARNESS_MODE")).lower()
    if harness_mode != "off":                # every agent runs under the PreToolUse hook harness (osc/harness.py)
        from . import harness
        hooks = harness.settings(sys.executable)["hooks"]
        for ev, entries in (settings.get("hooks") or {}).items():
            hooks.setdefault(ev, []).extend(entries)
        settings["hooks"] = hooks
    if settings:
        cmd += ["--settings", json.dumps(settings)]

    env = os.environ.copy()
    env.pop("CLAUDECODE", None)              # allow nesting when launched from inside Claude Code
    env.pop("CLAUDE_CODE_ENTRYPOINT", None)
    env["GH_TOKEN"] = config.github_token()  # lets the agent use `gh` read-only for issue/PR research
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["PATH"] = _nodocker_path() + os.pathsep + env.get("PATH", "")  # docker-family commands fail fast here
    roots = [cwd] + ([Path(transcript_path).parent] if transcript_path else []) + [Path(r) for r in (write_roots or [])]
    env.update({"OSC_HARNESS_MODE": harness_mode, "OSC_HARNESS_STAGE": stage, "OSC_HARNESS_REPO": repo or "",
                "OSC_HARNESS_ROOTS": os.pathsep.join(str(Path(r).resolve()) for r in roots)})
    if env_extra:
        env.update(env_extra)

    t0 = time.time()
    res = ClaudeResult(ok=False)
    from . import policy
    gate = policy.agent_gate(stage)          # pause, engine-wide daily spend cap, circuit breaker (governance layer 3)
    if not gate:
        res.error = gate.reason
        log.warn(stage, f"claude not started: {gate.reason}", repo=repo)
        return res
    from . import contracts
    left = contracts.unfilled(prompt)
    if left:                                   # a renamed/missing value: never send a half-filled prompt
        res.error = f"prompt has unfilled placeholders {left}"
        log.error(stage, f"claude not started: {res.error}", repo=repo)
        return res
    lock = cwd / ".osc_agent_lock"
    if held_lock(lock):
        lock = None                          # someone else (e.g. a review panel) holds it and will release it
    else:
        try:
            lock.write_text(f"{stage} {os.getpid()} {int(t0)}\n")
        except Exception:
            lock = None
    tp = transcript_path or (config.LOGS_DIR / f"claude-{stage}-{int(t0)}.jsonl")
    res.transcript_path = str(tp)
    log.info(stage, f"claude start model={model} max_turns={max_turns} cwd={cwd.name}", repo=repo,
             data={"cmd": " ".join(c if len(c) < 60 else c[:57] + "..." for c in cmd[1:])})
    try:
        proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, bufsize=1)
    except FileNotFoundError as e:
        res.error = f"claude binary missing: {e}"
        return res
    assert proc.stdin and proc.stdout
    proc.stdin.write(prompt)
    proc.stdin.close()
    last_text = ""
    with open(tp, "w") as tf:
        for line in proc.stdout:
            tf.write(line)
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            et = ev.get("type")
            if et == "system" and ev.get("subtype") == "init":
                res.session_id = ev.get("session_id", "")
            elif et == "assistant":
                for blk in (ev.get("message") or {}).get("content", []):
                    if blk.get("type") == "text" and blk.get("text", "").strip():
                        last_text = blk["text"]
                        log.info(stage, "💬 " + last_text.strip()[:400], repo=repo)
                    elif blk.get("type") == "tool_use":
                        s = _summarize_tool(blk.get("name", "?"), blk.get("input") or {})
                        res.tool_calls.append(s)
                        log.info(stage, "🔧 " + s, repo=repo)
            elif et == "result":
                res.text = ev.get("result") or last_text
                res.cost_usd = float(ev.get("total_cost_usd") or 0)
                res.turns = int(ev.get("num_turns") or 0)
                res.structured = ev.get("structured_output")
                res.ok = not ev.get("is_error", False)
                if ev.get("is_error"):
                    res.error = str(ev.get("result") or ev.get("error") or "unknown error")[:2000]
            if time.time() - t0 > timeout_s:
                proc.kill()
                res.error = f"timeout after {timeout_s}s"
                break
    stderr = proc.stderr.read() if proc.stderr else ""
    proc.wait()
    if lock:
        try:
            lock.unlink()
        except Exception:
            pass
    res.duration_s = round(time.time() - t0, 1)
    if proc.returncode != 0 and not res.error:
        res.error = f"exit {proc.returncode}: {stderr[-1500:]}"
        res.ok = False
    policy.record_agent(stage, repo, res.ok, res.cost_usd, res.error)
    if json_schema is not None:
        _enforce_contract(res, json_schema, stage=stage, repo=repo, cwd=cwd, model=model, transcript_path=tp,
                          repairable=not resume_session and "timeout" not in res.error, settings_json=settings_json,
                          skip_permissions=skip_permissions, env_extra=env_extra, write_roots=write_roots)
    lvl = log.ok if res.ok else log.error
    lvl(stage, f"claude done ok={res.ok} turns={res.turns} cost=${res.cost_usd:.2f} {res.duration_s}s"
        + (f" err={res.error[:200]}" if res.error else ""), repo=repo)
    return res


def held_lock(lock: Path) -> bool:
    """True if a live process holds this clone's agent lock ("stage pid t0"); a dead holder's lock is stale."""
    try:
        pid = int(lock.read_text().split()[1])
    except Exception:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _enforce_contract(res: ClaudeResult, schema: dict, *, stage: str, repo: str | None, cwd: Path, model: str,
                      transcript_path: Path, repairable: bool, **kw) -> None:
    """Governance layer 1: an agent's answer is accepted only if it validates against its schema. If it does not,
    resume the same session once and ask for the corrected JSON (no tools, tiny budget). Afterwards
    res.structured is either valid data or None; call sites never parse free text themselves."""
    from . import contracts
    data, source, errors = contracts.accept(schema, res.structured, res.text)
    res.contract = {"version": contracts.fingerprint(schema), "source": source, "valid": data is not None,
                    "errors": errors, "repaired": False}
    if data is None and repairable and res.session_id:
        log.warn(stage, f"answer broke its contract ({'; '.join(errors[:3])[:300]}); asking for a corrected answer", repo=repo)
        fix = run_claude(contracts.repair_prompt(errors), cwd, model=model, max_turns=3, stage=stage + "-repair", repo=repo,
                         json_schema=schema, max_budget_usd=0.5, timeout_s=600, resume_session=res.session_id,
                         transcript_path=transcript_path.with_name(transcript_path.stem + "-repair.jsonl"), **kw)
        res.cost_usd += fix.cost_usd
        if fix.contract.get("valid"):
            data, source, errors = fix.structured, "repair", []
            res.contract.update({"source": "repair", "valid": True, "errors": [], "repaired": True})
            res.ok = res.ok or fix.ok
        else:
            res.contract["errors"] = errors + [f"repair: {e}" for e in (fix.contract.get("errors") or [fix.error or "failed"])[:5]]
    res.structured = data
    if data is None:
        log.error(stage, f"no valid answer: {'; '.join(res.contract['errors'][:3])[:400]}", repo=repo)


def extract_json(text: str):
    """Best-effort: find the largest JSON object/array in free text."""
    if not text:
        return None
    text = text.strip()
    for cand in (text,):
        try:
            return json.loads(cand)
        except Exception:
            pass
    import re
    m = re.search(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", text, re.S)
    if m:
        try:
            return json.loads(m.group(1))
        except Exception:
            pass
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = text.find(opener), text.rfind(closer)
        if i != -1 and j > i:
            try:
                return json.loads(text[i:j + 1])
            except Exception:
                continue
    return None
