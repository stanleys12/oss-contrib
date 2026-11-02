"""Pause switch for everything heavy (user 2026-10-14: pause builds so the Mac stops being slow and burning battery).

One flag file, ``data/paused.json``. Three places honour it:
  * the launchd entry scripts (``scripts/*.sh``) run ``python -m osc.pause --gate`` first and exit quietly while
    paused, so a scheduled run — and its ``caffeinate`` that keeps the Mac awake — never even starts;
  * the dashboard Worker leaves queued jobs in the queue while paused;
  * :func:`claude_runner.run_claude` refuses to start a new agent while paused (defence in depth for a run that
    was already underway when the pause began).
Pausing also stops what is running right now: every scheduled-run process tree (caffeinate -> python -m osc.X ->
claude / builds / tests) and the dashboard worker's live agent children. Nothing outside this project is touched —
processes are found by their ``-m osc.<module>`` command line or by descent from one, never by a bare ``claude``
pattern (other apps on this Mac run ``claude -p`` too).

User 11-01: a pause must make the engine feel like it isn't installed. So pausing ALSO unloads and disables every
com.stanleyshen.osc-* launchd job (dashboard included, so nothing is scheduled, nothing survives a reboot) and kills
every engine process (discuss and the disk guard too). Resuming re-enables and reloads them:
    ~/oss-contrib/scripts/resume.sh      (or: python -m osc.pause --resume)
There is no timed auto-resume any more: with nothing running, nothing could perform it.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import config

FLAG = config.DATA_DIR / "paused.json"
# scheduled heavy runs; housekeeping (disk guard) and the dashboard itself keep running.
# `discuss` (Galaxy Brain answers) is deliberately NOT here: user 10-14 wants it running even while the engine is paused
# (scripts/discuss.sh sets OSC_IGNORE_PAUSE=1 and skips the gate).
HEAVY_MODULES = ("daily", "quota", "tier1", "responder", "maintain", "advisory", "vulnscan",
                 "pipeline", "contributor", "opener", "helpwanted")


def status() -> dict:
    """{'paused': bool, 'since': ts|None, 'until': ts|None, 'reason': str, 'running': n} — expiry is applied here."""
    try:
        st = json.loads(FLAG.read_text())
    except Exception:
        return {"paused": False, "since": None, "until": None, "reason": "", "running": 0}
    until = st.get("until")
    if until and time.time() >= float(until):
        FLAG.unlink(missing_ok=True)      # auto-resume
        return {"paused": False, "since": None, "until": None, "reason": "", "running": 0}
    return {"paused": True, "since": st.get("since"), "until": until, "reason": st.get("reason", ""),
            "running": len(_engine_pids())}


def is_paused() -> bool:
    """Flag-file check only — no ps(1). The worker polls this every 5s; a ps that hung past its timeout
    once killed the worker thread (10-16)."""
    try:
        st = json.loads(FLAG.read_text())
    except Exception:
        return False
    until = st.get("until")
    if until and time.time() >= float(until):
        FLAG.unlink(missing_ok=True)      # auto-resume
        return False
    return True


def pause(hours: float | None = None, reason: str = "paused from the dashboard", stop_running: bool = True) -> dict:
    """Full stop. `hours` is accepted for old callers and ignored (no process is left to auto-resume)."""
    FLAG.write_text(json.dumps({"since": time.time(), "until": None, "reason": reason}, indent=2))
    jobs = _launchd_off()
    stopped = _stop_running(everything=True)
    return {**status(), "stopped": stopped, "jobs_unloaded": jobs,
            "resume_with": str(config.ROOT / "scripts" / "resume.sh")}


def resume() -> dict:
    FLAG.unlink(missing_ok=True)
    jobs = _launchd_on()
    return {**status(), "jobs_loaded": jobs}


# ---------------------------------------------------------------------------------------------
# launchd: every com.stanleyshen.osc-* agent
# ---------------------------------------------------------------------------------------------
AGENTS = Path.home() / "Library" / "LaunchAgents"
DASHBOARD = "com.stanleyshen.osc-dashboard"


def _plists() -> list[Path]:
    return sorted(AGENTS.glob("com.stanleyshen.osc-*.plist"))


def _lc(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=20)


def _launchd_off() -> list[str]:
    dom = f"gui/{os.getuid()}"
    done = []
    for p in _plists():
        label = p.stem
        _lc("disable", f"{dom}/{label}")          # stays off across logins/reboots
        if label == DASHBOARD:
            continue                              # unloaded last, below, so a dashboard click still gets its reply
        _lc("bootout", f"{dom}/{label}")
        done.append(label)
    # the dashboard may be the process running this code: unload it from a detached shell after we have answered
    subprocess.Popen(["/bin/sh", "-c", f"sleep 2; launchctl bootout {dom}/{DASHBOARD}"],
                     start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return done + [DASHBOARD]


def _launchd_on() -> list[str]:
    dom = f"gui/{os.getuid()}"
    done = []
    for p in _plists():
        label = p.stem
        _lc("enable", f"{dom}/{label}")
        _lc("bootstrap", dom, str(p))              # errors if already loaded; the check below is what counts
        if _lc("print", f"{dom}/{label}").returncode == 0:
            done.append(label)
    return done


# ---------------------------------------------------------------------------------------------
# process discovery / stopping — ps(1) only, no psutil in the venv
# ---------------------------------------------------------------------------------------------
def _ps() -> list[tuple[int, int, str]]:
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True, timeout=10).stdout
    rows = []
    for ln in out.splitlines():
        parts = ln.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]), int(parts[1]), parts[2]))
    return rows


def _descendants(roots: set[int], rows: list[tuple[int, int, str]]) -> set[int]:
    found, frontier = set(roots), set(roots)
    while frontier:
        nxt = {pid for pid, ppid, _ in rows if ppid in frontier and pid not in found}
        found |= nxt
        frontier = nxt
    return found


def _engine_pids(rows: list[tuple[int, int, str]] | None = None, everything: bool = False) -> set[int]:
    """Everything heavy that belongs to this engine: scheduled-run trees (including their caffeinate parent) and
    the dashboard server's children (its worker's agents / tests) — but never the server itself or this process."""
    rows = rows or _ps()
    root = str(config.ROOT)
    me = os.getpid()
    heavy_roots, server_pids = set(), set()
    for pid, ppid, cmd in rows:
        if pid == me or root not in cmd:
            continue
        if "osc.py serve" in cmd or "-m osc.server" in cmd or "uvicorn" in cmd:
            server_pids.add(pid)
        elif any(f"-m osc.{m}" in cmd for m in HEAVY_MODULES) or (everything and ("-m osc." in cmd or "/oss-contrib/scripts/" in cmd)):
            heavy_roots.add(pid)
    parents = {pid: (ppid, cmd) for pid, ppid, cmd in rows}
    for pid in list(heavy_roots):          # the `caffeinate -i -s python -m osc.X` wrapper keeps the Mac awake
        ppid, _ = parents.get(pid, (0, ""))
        if ppid in parents and parents[ppid][1].startswith(("caffeinate", "/usr/bin/caffeinate")):
            heavy_roots.add(ppid)
    pids = _descendants(heavy_roots, rows) | (_descendants(server_pids, rows) - server_pids)
    pids.discard(me)
    return pids


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _stop_running(everything: bool = False) -> list[str]:
    """Kill engine processes. The dashboard server itself is left to its launchd bootout (see _launchd_off)."""
    rows = _ps()
    pids = _engine_pids(rows, everything)
    names = {pid: cmd for pid, _, cmd in rows}
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.time() + 4
    while time.time() < deadline and any(_alive(p) for p in pids):
        time.sleep(0.2)
    for pid in pids:
        if _alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    _clear_stale_locks()
    return [f"{pid} {names.get(pid, '?')[:90]}" for pid in sorted(pids)]


def _clear_stale_locks() -> None:
    """A killed agent leaves `.osc_agent_lock` ("stage pid t0") in its clone; housekeeping would then keep the
    clone forever as 'locked'. Remove locks whose pid is gone. The daily.lock is handled by daily.py itself."""
    for lock in config.WORKSPACE_DIR.glob("*/.osc_agent_lock"):
        try:
            parts = lock.read_text().split()
            if len(parts) >= 2 and parts[1].isdigit() and not _alive(int(parts[1])):
                lock.unlink()
        except Exception:
            pass
    daily_lock = config.DATA_DIR / "daily.lock"
    try:
        pid = int((daily_lock.read_text().strip() or "0"))
        if pid and not _alive(pid):
            daily_lock.unlink()
    except Exception:
        pass


def main(argv: list[str]) -> int:
    if "--gate" in argv:                       # for the launchd scripts: exit 1 while paused, silently otherwise
        st = status()
        if st["paused"]:
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} engine paused ({st['reason']}); skipping this run")
            return 1
        return 0
    if "--pause" in argv:
        hrs = None
        if "--hours" in argv:
            hrs = float(argv[argv.index("--hours") + 1])
        print(json.dumps(pause(hrs, reason="paused from the command line"), indent=1))
        return 0
    if "--resume" in argv:
        print(json.dumps(resume(), indent=1))
        return 0
    print(json.dumps(status(), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
