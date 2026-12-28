"""Rescue swarm: a self-organizing team that finishes changes stuck at "needs work" (governance layer 4).

The build pipeline is a fixed DAG: scout -> build -> lint -> review -> revise, and a stuck change gets one more
blunt pass of the whole builder with every complaint pasted in. That loop does not converge well: 196 of 289
revision rounds ended "needs work" again, often re-raising the same items, including ones nobody can do on this
machine (run the bazel / .NET 10 / CI suite), which keep a change stuck forever.

The swarm replaces that pass with a shared task board and specialists that coordinate through it:

  triage   reads every open finding (reviewers, linter, the engine's test re-runs), merges duplicates and writes
           the board: `code`, `text` or `human` tasks. Things this machine cannot verify become `human`.
  coder    claims open code tasks it can finish together, edits and tests, and reports each task done / cannot /
           human. It can post new tasks for the others.
  writer   owns the PR title and body; claims text tasks, posts code tasks when the text shows a code problem.
  checker  independently verifies every finished task against the commit that claims it; a miss reopens the
           task with the checker's note (twice and it is marked stuck).

Members pick their own work from the board and create work for each other; nobody hands out steps. Roles run
concurrently (the writer and the checker beside the coder); code edits are serialized on the one clone, so there
are no merge conflicts. When the board drains, the review panel is the gate: approve -> ready; new required fixes
-> one more wave; otherwise the change stays needs_work with a precise list of what is left.

It sits behind every other layer: each member's answer is held to its schema (layer 1), runs under the hook
harness (layer 2), passes the agent gate and the swarm's own budget (layer 3), and the engine keeps a coder's
commits only if teams.judge passes (tests that passed still pass, claimed passes are real, DCO kept, lint not
worse, diff not ballooned). Nothing here talks to GitHub. Tasks only a person can do end up on the change as
pre-PR steps and a HOLD note, so auto-open cannot skip them: the human checkpoint is explicit.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from . import config, db, log, teams
from .schemas import SWARM_CHECK_SCHEMA, SWARM_CODER_SCHEMA, SWARM_TRIAGE_SCHEMA, SWARM_WRITER_SCHEMA

STAGE = "swarm"
KINDS = ("code", "text", "human")
LIVE = ("open", "claimed", "done")              # done = claimed finished, waiting for the checker
FINAL = ("verified", "unverified", "human", "dropped", "stuck")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS swarm_runs (
  id TEXT PRIMARY KEY, change_id TEXT, repo TEXT, status TEXT, outcome TEXT, note TEXT, started_at REAL,
  ended_at REAL, budget_usd REAL, cost_usd REAL, waves INTEGER, head_before TEXT, head_after TEXT, stats TEXT
);
CREATE INDEX IF NOT EXISTS idx_swarm_runs_change ON swarm_runs(change_id);
CREATE TABLE IF NOT EXISTS swarm_tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, wave INTEGER, kind TEXT, title TEXT, detail TEXT, files TEXT,
  sources TEXT, status TEXT, owner TEXT, attempts INTEGER DEFAULT 0, note TEXT, work TEXT, created_by TEXT,
  created_at REAL, updated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_swarm_tasks_run ON swarm_tasks(run_id);
"""
_ready_for: str | None = None


def _init() -> None:
    global _ready_for
    if _ready_for != str(db.DB_PATH):
        with db.tx() as con:
            con.executescript(_SCHEMA)
        _ready_for = str(db.DB_PATH)


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", str(s).lower()).split())


# ---------------------------------------------------------------- the board
class Board:
    """The shared task board: every member reads all of it and writes results back. Persisted to swarm_tasks."""

    def __init__(self, run_id: str, max_tasks: int):
        self.run_id, self.max_tasks = run_id, max_tasks
        self.tasks: dict[int, dict] = {}
        self.lock = threading.Lock()

    def add(self, kind: str, title: str, detail: str = "", files=None, sources=None, wave: int = 1,
            created_by: str = "triage") -> int | None:
        kind = kind if kind in KINDS else "code"
        title = str(title or "").strip()[:300]
        if len(title) < 3:
            return None
        with self.lock:
            if len(self.tasks) >= self.max_tasks:
                return None
            key = _norm(title)
            for t in self.tasks.values():          # the same task posted twice (or again in a later wave)
                if _norm(t["title"]) == key and t["status"] != "dropped":
                    return None
            now = time.time()
            row = {"run_id": self.run_id, "wave": wave, "kind": kind, "title": title, "detail": str(detail or "")[:3000],
                   "files": json.dumps([str(f) for f in (files or [])][:20]), "sources": json.dumps(list(sources or [])[:20]),
                   "status": "human" if kind == "human" else "open", "owner": "", "attempts": 0, "note": "", "work": "",
                   "created_by": created_by, "created_at": now, "updated_at": now}
            with db.tx() as con:
                cur = con.execute(f"INSERT INTO swarm_tasks ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
                tid = int(cur.lastrowid)
            row.update(id=tid, files=json.loads(row["files"]), sources=json.loads(row["sources"]))
            self.tasks[tid] = row
            return tid

    def set(self, tid: int, **kw) -> None:
        with self.lock:
            t = self.tasks.get(tid)
            if not t:
                return
            t.update(kw, updated_at=time.time())
            cols = {k: (json.dumps(v) if isinstance(v, (list, dict)) else v) for k, v in kw.items()} | {"updated_at": t["updated_at"]}
            with db.tx() as con:
                con.execute(f"UPDATE swarm_tasks SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?", (*cols.values(), tid))

    def where(self, status=None, kind=None) -> list[dict]:
        with self.lock:
            return [t for t in self.tasks.values() if (status is None or t["status"] in ((status,) if isinstance(status, str) else status))
                    and (kind is None or t["kind"] == kind)]

    def reopen(self, tid: int, why: str, max_attempts: int) -> None:
        t = self.tasks.get(tid)
        if not t:
            return
        n = int(t.get("attempts") or 0) + 1
        self.set(tid, status="stuck" if n >= max_attempts else "open", attempts=n, owner="", note=why[:1000])

    def render(self, viewer: str | None = None) -> str:
        """The board as one member sees it: its own claim reads "open (yours)", others' claims name the owner."""
        if not self.tasks:
            return "(empty)"
        out = []
        for t in sorted(self.tasks.values(), key=lambda t: t["id"]):
            if viewer and t["status"] == "claimed" and t["owner"] == viewer:
                status, who = "open", " (yours)"
            else:
                status, who = t["status"], (f" ({t['owner']})" if t["owner"] and t["status"] in ("claimed", "done", "checking") else "")
            files = f" [files: {', '.join(t['files'])}]" if t["files"] else ""
            note = f"\n    note: {t['note']}" if t["note"] else ""
            out.append(f"- #{t['id']} {t['kind']} {status}{who}: {t['title']}{files}\n    {t['detail']}{note}")
        return "\n".join(out)

    def summary(self) -> dict:
        c: dict[str, int] = {}
        for t in self.tasks.values():
            c[t["status"]] = c.get(t["status"], 0) + 1
        return c


# ---------------------------------------------------------------- environment facts for triage
_TOOLCHAINS: str | None = None
_PROBES = [("python3", ["python3", "--version"]), ("node", ["node", "--version"]), ("go", ["go", "version"]),
           ("cargo", ["cargo", "--version"]), ("dotnet", ["dotnet", "--list-sdks"]), ("java", ["java", "-version"]),
           ("mvn", ["mvn", "-v"]), ("gradle", ["gradle", "--version"]), ("bazel", ["bazel", "--version"]),
           ("cmake", ["cmake", "--version"]), ("ruby", ["ruby", "--version"]), ("swift", ["swift", "--version"])]


def toolchains() -> str:
    """What this machine can build and test with, so triage can tell `code` from `human` without guessing."""
    global _TOOLCHAINS
    if _TOOLCHAINS is None:
        lines = []
        for name, cmd in _PROBES:
            if not shutil.which(cmd[0]):
                lines.append(f"- {name}: missing")
                continue
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
                v = " ".join((r.stdout or r.stderr).split())[:120] or "present"
            except Exception:  # noqa: BLE001
                v = "present (version check failed)"
            lines.append(f"- {name}: {v}")
        lines.append("- macOS arm64, no GPU, no Docker or Linux containers, no CI. Network is available for reading.")
        _TOOLCHAINS = "\n".join(lines)
    return _TOOLCHAINS


# ---------------------------------------------------------------- running members
class Ctx:
    """Everything one rescue run knows. Only the main thread changes the clone; workers read."""

    def __init__(self, **kw):
        self.__dict__.update(kw)
        self.spent = 0.0
        self.records: list[dict] = []
        self.money = threading.Lock()

    def charge(self, role: str, cost: float, **rec) -> None:
        with self.money:
            self.spent += float(cost or 0)
        self.records.append({"role": role, "cost": round(float(cost or 0), 4), "t": round(time.time()), **rec})


def _agent(ctx: Ctx, role: str, prompt: str, schema: dict, n: int, **kw):
    """One member's turn. A seam for tests."""
    from .claude_runner import run_claude
    budget = float(config.setting(f"SWARM_{role.upper()}_BUDGET_USD"))
    return run_claude(prompt, ctx.path, model=config.setting(f"SWARM_{role.upper()}_MODEL"), stage=f"swarm-{role}",
                      repo=ctx.opp["repo"], json_schema=schema, max_budget_usd=budget,
                      transcript_path=ctx.out / f"{role}_{n}.jsonl", timeout_s=2400, **kw)


def _diff(ctx: Ctx, limit: int = 60_000) -> str:
    from .contributor import _git
    d = _git(ctx.path, "diff", f"{ctx.base}...{ctx.head}")
    return d if len(d) <= limit else d[:limit] + "\n... (diff truncated; read the files for the rest)"


def _fill(name: str, values: dict) -> str:
    from . import contracts
    return contracts.fill((config.PROMPTS_DIR / name).read_text(), values)


def _findings(ctx: Ctx) -> list[tuple[str, str]]:
    """Every open complaint about the change, with a stable id for triage to cite."""
    from . import contracts
    rv, q, out = ctx.review or {}, ctx.quality or {}, []
    for i, f in enumerate(rv.get("required_fixes") or [], 1):
        out.append((f"R{i}", f"reviewer required fix: {f}"))
    for i, f in enumerate(rv.get("slop_findings") or [], 1):
        out.append((f"S{i}", f"reviewer craft finding: {f}"))
    for i, f in enumerate(q.get("findings") or [], 1):
        where = f"{f.get('file') or 'PR'}:{f.get('line') or ''}"
        out.append((f"L{i}", f"lint [{f.get('severity')}] {f.get('rule')} at {where}: {f.get('text')}"))
    for i, t in enumerate([t for t in (ctx.verification or {}).get("tests") or []
                           if t.get("rerun") and not t.get("passed") and contracts.claimed_pass(t.get("claimed"))], 1):
        out.append((f"T{i}", f"the engine re-ran `{t['command']}` and it failed (exit {t.get('exit_code')}), though the PR says it passes"))
    for i, s in enumerate((ctx.handoff or {}).get("pre_pr_steps") or [], 1):
        out.append((f"P{i}", f"pre-PR step the builder listed for the human: {s}"))
    return out


def triage(ctx: Ctx, board: Board, wave: int, findings: list[tuple[str, str]]) -> str:
    """Write the board for a wave. Returns a reason if the change should not be rescued at all."""
    from .contributor import _contrib_text
    if not findings:
        return ""
    known = board.render() if board.tasks else "(nothing yet)"
    p = _fill("swarm_triage.md", {
        "__REPO__": ctx.opp["repo"], "__PR_TITLE__": ctx.title, "__SUMMARY__": ctx.change.get("summary"),
        "__FILES__": ", ".join(ctx.change.get("files_changed") or []) or None,
        "__FINDINGS__": "\n".join(f"[{i}] {t}" for i, t in findings) + (f"\n\nAlready on the board (do not repeat these):\n{known}" if board.tasks else ""),
        "__TOOLCHAINS__": toolchains(), "__CONTRIBUTING__": _contrib_text(ctx.repo)})
    res = _agent(ctx, "triage", p, SWARM_TRIAGE_SCHEMA, wave, max_turns=3, allowed_tools=[])
    ctx.charge("triage", res.cost_usd, wave=wave, ok=bool(res.structured))
    data = res.structured or {}
    if not data:
        # no triage answer: fall back to one task per finding, so the run is never blind
        for fid, text in findings:
            board.add("code", text[:200], text, sources=[fid], wave=wave, created_by="engine")
        return ""
    if (data.get("hopeless") or "").strip():
        return data["hopeless"].strip()
    for t in data.get("tasks") or []:
        board.add(t.get("kind"), t.get("title"), t.get("detail"), t.get("files"), t.get("sources"), wave, "triage")
    return ""


def _commit_rule(ctx: Ctx) -> str:
    from .opener import CLA_FAMILY
    owner = ctx.opp["repo"].split("/")[0]
    google = CLA_FAMILY.get(owner) == "google" or owner.lower().startswith("google")
    rule = []
    if ctx.repo.get("dco_required"):
        rule.append("Sign off every commit (`git commit -s`).")
    if ctx.trailer and not google:
        rule.append("Keep any Co-authored-by trailer the existing commits carry.")
    else:
        rule.append("Do not add AI attribution or Co-Authored-By trailers.")
    return " ".join(rule)


def _coder(ctx: Ctx, board: Board, n: int):
    from .contributor import _test_hint
    from .quality import format_findings
    p = _fill("swarm_coder.md", {"__REPO__": ctx.opp["repo"], "__BRANCH__": ctx.branch, "__BASE__": ctx.base,
                                 "__BOARD__": board.render("coder"), "__TEST_HINT__": _test_hint(ctx.path),
                                 "__COMMIT_RULE__": _commit_rule(ctx), "__DIFF__": _diff(ctx),
                                 "__LINT__": format_findings(ctx.quality, 40) if (ctx.quality or {}).get("findings") else "(none)",
                                 "__QUALITY_RULES__": (config.PROMPTS_DIR / "code_quality_rules.md").read_text()})
    return _agent(ctx, "coder", p, SWARM_CODER_SCHEMA, n, max_turns=int(config.setting("SWARM_CODER_MAX_TURNS")),
                  skip_permissions=True, settings_json={"includeCoAuthoredBy": bool(ctx.trailer)},
                  disallowed_tools=["Bash(git push:*)", "Bash(gh pr create:*)", "Bash(gh repo fork:*)"])


def _text_findings(ctx: Ctx) -> str:
    fs = [f for f in (ctx.quality or {}).get("findings") or [] if not f.get("file") or str(f.get("file")).startswith("PR")
          or "commit" in str(f.get("file")).lower()]
    return "\n".join(f"- {f.get('file') or 'PR'}:{f.get('line') or ''} [{f.get('severity')}] {f.get('rule')}: {f.get('text')}" for f in fs) or "(none)"


def _writer(ctx: Ctx, board: Board, n: int):
    from .contributor import _contrib_text
    p = _fill("swarm_writer.md", {"__REPO__": ctx.opp["repo"], "__BOARD__": board.render("writer"), "__CONTRIBUTING__": _contrib_text(ctx.repo),
                                  "__PR_TITLE__": ctx.title, "__PR_BODY__": (ctx.body or "")[:9000] or None, "__DIFF__": _diff(ctx, 40_000),
                                  "__LINT__": _text_findings(ctx)})
    return _agent(ctx, "writer", p, SWARM_WRITER_SCHEMA, n, max_turns=20, env_extra={"GIT_OPTIONAL_LOCKS": "0"},
                  allowed_tools=["Read", "Grep", "Glob", "Bash(git log:*)", "Bash(git show:*)", "Bash(gh issue view:*)", "Bash(gh pr view:*)"])


def _checker(ctx: Ctx, board: Board, tasks: list[dict], n: int):
    work = []
    for t in tasks:
        w = t.get("work") or {}
        if t["kind"] == "text":
            work.append(f"#{t['id']} (writer): PR text changed.\nNew title: {w.get('title')}\nNew body:\n{w.get('body')}")
        else:
            if w.get("from") == w.get("to"):
                work.append(f"#{t['id']} (developer): no commit; the developer says nothing needed to change. "
                            f"Developer's note: {w.get('note') or t.get('note') or ''}")
            else:
                work.append(f"#{t['id']} (developer): `git diff {w.get('from')} {w.get('to')}` (the commit range that claims it). "
                            f"Developer's note: {t.get('note') or w.get('note') or ''}")
    p = _fill("swarm_checker.md", {"__REPO__": ctx.opp["repo"],
                                   "__TASKS__": "\n".join(f"- #{t['id']} {t['kind']}: {t['title']}\n    {t['detail']}" for t in tasks),
                                   "__WORK__": "\n\n".join(work)})
    return _agent(ctx, "checker", p, SWARM_CHECK_SCHEMA, n, max_turns=25, env_extra={"GIT_OPTIONAL_LOCKS": "0"},
                  allowed_tools=["Read", "Grep", "Glob", "Bash(git show:*)", "Bash(git diff:*)", "Bash(git log:*)"])


# ---------------------------------------------------------------- folding results back into the board
def _post_new(board: Board, items, wave: int, who: str) -> int:
    return sum(1 for t in items or [] if board.add(t.get("kind"), t.get("title"), t.get("detail"), t.get("files"), [f"by {who}"], wave, who))


def _apply_coder(ctx: Ctx, board: Board, offered: list[int], start: str, res, wave: int) -> dict:
    from .contributor import _git, _run, _stage_leftovers
    data = res.structured or {}
    if _stage_leftovers(ctx.path):
        _run(["git", "commit", "-q", *(["-s"] if ctx.repo.get("dco_required") else []), "-m", ctx.title or ctx.opp["title"]], cwd=ctx.path)
    new_head = _git(ctx.path, "rev-parse", "HEAD").strip()
    results = {r["task_id"]: r for r in data.get("results") or [] if r.get("task_id") in offered}
    maxa = int(config.setting("SWARM_MAX_ATTEMPTS"))
    rec = {"head": new_head, "done": 0, "kept": False, "why": ""}
    done = [tid for tid, r in results.items() if r["status"] == "done"]
    for tid, r in results.items():
        if r["status"] == "cannot":
            board.set(tid, status="dropped", owner="coder", note=f"developer: {r['note']}"[:1000])
        elif r["status"] == "human":
            board.set(tid, status="human", owner="coder", note=f"developer: {r['note']}"[:1000])
    if new_head == start:                  # nothing to commit: a check-only task, or a claim with nothing behind it
        for tid in done:                   # the checker decides from the developer's note
            board.set(tid, status="done", owner="coder", note=results[tid]["note"][:1000],
                      work={"from": start, "to": start, "note": "no commit; " + results[tid]["note"][:500]})
        rec.update(why="no commit", done=len(done))
    else:
        limit = max(2 * ctx.diff_lines0, ctx.diff_lines0 + int(config.setting("SWARM_MAX_DIFF_GROWTH")))
        why, q2, v2 = teams.judge(ctx.path, ctx.repo, ctx.base, new_head, {"tests_run": ctx.tests}, ctx.quality, ctx.verification,
                                  ctx.title, ctx.body, extra_tests=data.get("tests") or [], max_growth=limit)
        if why:
            _git(ctx.path, "reset", "-q", "--hard", start)
            for tid in done:
                board.reopen(tid, f"the engine threw the developer's commit away: {why}", maxa)
            rec["why"] = why
            log.warn(STAGE, f"coder turn not kept: {why}", repo=ctx.opp["repo"])
        else:
            ctx.head, ctx.quality, ctx.verification = new_head, q2, v2
            for t in data.get("tests") or []:
                if t.get("command") not in {x.get("command") for x in ctx.tests}:
                    ctx.tests.append({"command": t.get("command"), "result": t.get("result")})
            for tid in done:
                board.set(tid, status="done", owner="coder", note=results[tid]["note"][:1000],
                          work={"from": start, "to": new_head, "note": results[tid]["note"][:500]})
            rec.update(kept=True, done=len(done), lint=q2.get("score"))
    for tid in offered:                                   # left untouched: count the offer so nothing spins forever
        if tid not in results and board.tasks[tid]["status"] == "claimed":
            t = board.tasks[tid]
            board.set(tid, status="open", owner="", attempts=int(t.get("attempts") or 0))
    rec["new"] = _post_new(board, data.get("new_tasks"), wave, "coder")
    return rec


def _apply_writer(ctx: Ctx, board: Board, offered: list[int], res, wave: int) -> dict:
    from .quality import lint_change
    data = res.structured or {}
    results = {r["task_id"]: r for r in data.get("results") or [] if r.get("task_id") in offered}
    maxa = int(config.setting("SWARM_MAX_ATTEMPTS"))
    title, body = (data.get("pr_title") or ctx.title or "").strip(), (data.get("pr_body") or ctx.body or "").strip()
    rec = {"done": 0, "kept": False, "why": ""}
    for tid, r in results.items():
        if r["status"] == "cannot":
            board.set(tid, status="dropped", owner="writer", note=f"writer: {r['note']}"[:1000])
        elif r["status"] == "human":
            board.set(tid, status="human", owner="writer", note=f"writer: {r['note']}"[:1000])
    done = [tid for tid, r in results.items() if r["status"] == "done"]
    if data and (title, body) != (ctx.title, ctx.body):
        q2 = lint_change(ctx.path, ctx.base, ctx.head, title, body, ai_policy=str((ctx.repo.get("raw") or {}).get("ai_policy") or ""))
        if q2["score"] < (ctx.quality or {}).get("score", 0):
            rec["why"] = f"lint score went down ({ctx.quality.get('score')} -> {q2['score']}){teams.introduced(ctx.quality, q2)}"
            for tid in done:
                board.reopen(tid, f"the engine kept the old text: {rec['why']}", maxa)
        else:
            old = {"title": ctx.title, "body": ctx.body}
            ctx.title, ctx.body, ctx.quality = title, body, q2
            for tid in done:
                board.set(tid, status="done", owner="writer", note=results[tid]["note"][:1000],
                          work={"title": title, "body": body[:6000], "old_title": old["title"]})
            rec.update(kept=True, done=len(done))
    elif data:                               # text unchanged: the writer says it already holds; the checker decides
        for tid in done:
            board.set(tid, status="done", owner="writer", note=results[tid]["note"][:1000],
                      work={"title": ctx.title, "body": (ctx.body or "")[:6000], "old_title": ctx.title})
        rec.update(done=len(done))
    for tid in offered:
        if board.tasks[tid]["status"] == "claimed":
            board.reopen(tid, "the writer did not take it", maxa)
    rec["new"] = _post_new(board, data.get("new_tasks"), wave, "writer")
    return rec


def _apply_checker(ctx: Ctx, board: Board, checked: list[int], res, wave: int) -> dict:
    data = res.structured or {}
    maxa = int(config.setting("SWARM_MAX_ATTEMPTS"))
    seen = set()
    rec = {"verified": 0, "reopened": 0}
    for c in data.get("checks") or []:
        tid = c.get("task_id")
        if tid not in checked or tid in seen:
            continue
        seen.add(tid)
        if c.get("addressed"):
            board.set(tid, status="verified", note=(board.tasks[tid]["note"] + f" | checker: {c.get('note', '')}")[:1000])
            rec["verified"] += 1
        else:
            board.reopen(tid, f"checker: {c.get('note', '')}", maxa)
            rec["reopened"] += 1
    for tid in checked:                     # no verdict: one more checker turn, then it stays unverified for the panel
        t = board.tasks[tid]
        if tid not in seen and t["status"] == "checking":
            n = int(t.get("checks") or 0) + 1
            t["checks"] = n
            board.set(tid, status="unverified" if n >= 2 else "done")
    rec["new"] = _post_new(board, data.get("new_tasks"), wave, "checker")
    return rec


# ---------------------------------------------------------------- one wave
def _wave(ctx: Ctx, board: Board, wave: int) -> None:
    """Run members until the board has nothing left that anyone can take, or the money runs out."""
    reserve = float(config.setting("SWARM_GATE_RESERVE_USD"))
    seq = {"coder": 0, "writer": 0, "checker": 0}
    idle_coder = 0
    running: dict = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        while True:
            affordable = ctx.spent < ctx.budget - reserve
            busy = {r for r, *_ in running.values()}
            if affordable and "coder" not in busy and idle_coder < 2:
                offer = [t["id"] for t in board.where("open", "code")][:int(config.setting("SWARM_CLAIM_SIZE"))]
                if offer:
                    for tid in offer:
                        board.set(tid, status="claimed", owner="coder")
                    seq["coder"] += 1
                    from .contributor import _git
                    start = _git(ctx.path, "rev-parse", "HEAD").strip()
                    running[pool.submit(_coder, ctx, board, seq["coder"] + 100 * wave)] = ("coder", offer, start)
            if affordable and "writer" not in busy:
                offer = [t["id"] for t in board.where("open", "text")]
                if offer:
                    for tid in offer:
                        board.set(tid, status="claimed", owner="writer")
                    seq["writer"] += 1
                    running[pool.submit(_writer, ctx, board, seq["writer"] + 100 * wave)] = ("writer", offer, None)
            if affordable and "checker" not in busy:
                todo = board.where("done")[:6]
                if todo:
                    for t in todo:
                        board.set(t["id"], status="checking")
                    seq["checker"] += 1
                    running[pool.submit(_checker, ctx, board, todo, seq["checker"] + 100 * wave)] = ("checker", [t["id"] for t in todo], None)
            if not running:
                break
            finished, _ = wait(list(running), return_when=FIRST_COMPLETED)
            for f in finished:
                role, ids, start = running.pop(f)
                try:
                    res = f.result()
                except Exception as e:  # noqa: BLE001
                    log.warn(STAGE, f"{role} crashed: {e}", repo=ctx.opp["repo"])
                    for tid in ids:
                        board.set(tid, status="open" if role != "checker" else "done", owner="")
                    if role == "coder":
                        idle_coder += 1
                    continue
                if role == "coder":
                    rec = _apply_coder(ctx, board, ids, start, res, wave)
                    idle_coder = 0 if rec.get("kept") or rec.get("new") else idle_coder + 1
                elif role == "writer":
                    rec = _apply_writer(ctx, board, ids, res, wave)
                else:
                    rec = _apply_checker(ctx, board, ids, res, wave)
                ctx.charge(role, res.cost_usd, wave=wave, ok=bool(res.structured), **rec)
                log.info(STAGE, f"wave {wave} {role}: {rec} board={board.summary()} spent=${ctx.spent:.2f}", repo=ctx.opp["repo"])
    for t in board.where(("open", "claimed", "checking")):    # left when money or patience ran out
        board.set(t["id"], status="open", owner="")


# ---------------------------------------------------------------- entry point
def rescuable(c: dict) -> str:
    """Why a change cannot go to the swarm, or ''."""
    if c.get("status") not in ("needs_work", "reviewed"):
        return f"change is {c.get('status')}, not needs_work"
    stats = c.get("diff_stats") or {}
    if isinstance(stats, str):
        stats = json.loads(stats or "{}")
    if (stats.get("total") or 0) < int(config.setting("MIN_DIFF_LINES")):
        return "diff too small to be worth finishing"
    if c.get("review_verdict") == "reject":
        return "the reviewer rejected it"
    from .daily import blocked, denied
    if denied(c["repo"]):
        return "on the never-touch list"
    if blocked(c["repo"]):
        return "not a famous / big-tech / AI-lab repo"
    return ""


def rescue(change_id: str, budget: float | None = None) -> dict:
    """Run the swarm on one needs_work change. Never pushes. Returns a summary dict."""
    from .analyzer import _default_branch, assert_workspace_free, live_path, osc_dir
    from .claude_runner import held_lock
    from .contributor import _git, _load_change
    _init()
    c, opp, repo = _load_change(change_id)
    c = db.parse_json_fields(c, ["diff_stats", "files_changed"])
    why = rescuable(c)
    if why:
        raise RuntimeError(f"not rescuable: {why}")
    if ((repo or {}).get("raw") or {}).get("ai_prohibited"):
        raise RuntimeError("not rescuable: the project bans AI-assisted PRs")
    path = live_path(c["repo"])
    assert_workspace_free(path)
    run_id = f"swm-{uuid.uuid4().hex[:8]}"
    out = osc_dir(c["repo"]) / change_id / run_id
    out.mkdir(parents=True, exist_ok=True)
    base_branch = _default_branch(path)
    _git(path, "checkout", "-q", c["branch"])
    head0 = _git(path, "rev-parse", "HEAD").strip()
    lock = path / ".osc_agent_lock"
    own = not held_lock(lock)
    if own:
        lock.write_text(f"swarm {os.getpid()} {int(time.time())}\n")
    budget = float(budget or config.setting("SWARM_BUDGET_USD"))
    handoff = c.get("handoff") or {}
    trailer = bool(config.setting("AI_COAUTHOR_TRAILER")) and not (repo.get("raw") or {}).get("no_ai_trailer")
    ctx = Ctx(change=c, opp=opp, repo=repo, path=path, out=out, branch=c["branch"], base=c["base_sha"], head=head0,
              title=c.get("pr_title") or "", body=c.get("pr_body") or "", quality=c.get("quality") or {}, review=c.get("review") or {},
              handoff=handoff, tests=[t for t in (c.get("tests_run") or []) if isinstance(t, dict)], budget=budget, trailer=trailer,
              verification={}, diff_lines0=int((c.get("diff_stats") or {}).get("total") or 0))
    try:
        return _run_and_record(c, opp, repo, ctx, board_args=(run_id, budget, head0, own, lock, handoff, out))
    finally:
        _git(path, "checkout", "-q", base_branch, check=False)


def _run_and_record(c, opp, repo, ctx, board_args) -> dict:
    from . import contracts
    from .contributor import _diff_stats, _git
    run_id, budget, head0, own, lock, handoff, out = board_args
    path, change_id = ctx.path, c["id"]
    db.upsert("swarm_runs", {"id": run_id, "change_id": change_id, "repo": c["repo"], "status": "running", "outcome": "", "note": "",
                             "started_at": time.time(), "budget_usd": budget, "cost_usd": 0, "waves": 0, "head_before": head0}, "id")
    db.update("changes", "id", change_id, {"status": "building", "status_note": f"rescue swarm {run_id} running", "updated_at": time.time()})
    board = Board(run_id, int(config.setting("SWARM_MAX_TASKS")))
    log.info(STAGE, f"rescue swarm {run_id} on {change_id} '{ctx.title}' (budget ${budget:.2f})", repo=c["repo"],
             data={"change_id": change_id, "run_id": run_id})
    outcome, note, review, wave = "needs_work", "", ctx.review, 0
    try:
        from .quality import lint_change
        ctx.quality = lint_change(path, ctx.base, head0, ctx.title, ctx.body, ai_policy=str((repo.get("raw") or {}).get("ai_policy") or ""))
        ctx.verification = contracts.verify_build(path, ctx.base, head0, {"tests_run": ctx.tests}, max_cmds=5)
        if not ctx.diff_lines0:
            ctx.diff_lines0 = _diff_stats(_git(path, "diff", f"{ctx.base}...{head0}"))["total"]
        findings = _findings(ctx)
        for wave in range(1, int(config.setting("SWARM_MAX_WAVES")) + 1):
            hopeless = triage(ctx, board, wave, findings)
            if hopeless:
                outcome, note = "hopeless", f"triage: {hopeless}"
                break
            if wave > 1 and not board.where("open"):
                note = "the panel's remaining asks are already on the board as human-only or stuck tasks"
                break
            _wave(ctx, board, wave)
            # the gate: the review panel sees the finished board, with the human-only steps named as deferred
            humans = [t["title"] for t in board.where("human")]
            stuck = [t["title"] for t in board.where("stuck")]
            build = {"pr_title": ctx.title, "pr_body": ctx.body, "summary": c.get("summary"), "why": c.get("why"), "tests_run": ctx.tests,
                     "limitations": "\n".join(x for x in [
                         c.get("limitations") or "",
                         ("Deferred to the human submitter before the PR is opened (this machine cannot do them; do not repeat "
                          "them as required fixes): " + "; ".join(humans)) if humans else ""] if x)}
            rnd = int(c.get("review_round") or 0) + wave
            review, rcost = teams.review(opp, repo, path, out, ctx.branch, ctx.base, build, _diff(ctx, 120_000), rnd,
                                         config.setting("REVIEWER_MODEL"), ctx.quality, ctx.verification)
            ctx.charge("panel", rcost, wave=wave, verdict=review.get("verdict"), score=review.get("score"))
            ctx.review = review
            lint_ok = (ctx.quality or {}).get("score", 0) >= int(config.setting("MIN_QUALITY_SCORE"))
            failed_rerun = [t for t in ctx.verification.get("tests") or [] if t.get("rerun") and not t.get("passed")
                            and contracts.claimed_pass(t.get("claimed"))]
            if review.get("verdict") == "approve" and lint_ok and not failed_rerun and not stuck:
                outcome = "ready"
                break
            if review.get("verdict") == "reject":
                outcome, note = "rejected", "panel rejected it: " + "; ".join(review.get("required_fixes") or [])[:400]
                break
            if ctx.spent >= budget - float(config.setting("SWARM_GATE_RESERVE_USD")):
                note = "budget spent"
                break
            ctx.handoff = {**handoff, "pre_pr_steps": []}       # already on the board as human tasks
            findings = _findings(ctx)
            if stuck:
                findings += [(f"X{i}", f"still unresolved after {config.setting('SWARM_MAX_ATTEMPTS')} tries: {t}") for i, t in enumerate(stuck, 1)]
            if not findings:
                break
        if outcome == "needs_work" and not note:
            note = "panel still asks for fixes after the swarm"
    except Exception as e:  # noqa: BLE001
        log.error(STAGE, f"rescue swarm {run_id} failed: {e}", repo=c["repo"])
        outcome, note = "failed", str(e)[:400]
        _git(path, "reset", "-q", "--hard", ctx.head)          # the last state the engine accepted
    finally:
        if own:
            lock.unlink(missing_ok=True)
    head = _git(path, "rev-parse", "HEAD").strip()
    diff = _git(path, "diff", f"{ctx.base}...{head}")
    stats = _diff_stats(diff)
    humans = [t for t in board.where("human")]
    steps = list(dict.fromkeys([*(t["title"] for t in humans), *(handoff.get("pre_pr_steps") or [])]))
    status = {"ready": "ready", "rejected": "rejected"}.get(outcome, "needs_work")
    if status == "ready":
        note = "rescued by the swarm: panel approved"
        if humans:
            note += "\nHOLD: do these yourself first, then clear this note: " + "; ".join(t["title"] for t in humans)
    elif outcome == "needs_work":
        left = [t["title"] for t in board.where(("open", "stuck"))]
        note = f"swarm: {note}" + (f"; still open: {'; '.join(left)[:300]}" if left else "") + (
            f"; only you can do: {'; '.join(t['title'] for t in humans)[:300]}" if humans else "")
    else:
        note = f"swarm {outcome}: {note}"
    handoff = {**handoff, "pre_pr_steps": steps,
               "swarm": {"run_id": run_id, "outcome": outcome, "cost": round(ctx.spent, 3), "board": board.summary(), "waves": wave}}
    from .schemas import BUILD_SCHEMA
    contracts.stamp(handoff, "build", BUILD_SCHEMA)
    patch = {"head_sha": head, "diff": diff, "diff_stats": stats, "files_changed": stats["files"], "pr_title": ctx.title, "pr_body": ctx.body,
             "quality": ctx.quality, "tests_run": ctx.tests, "handoff": handoff, "status": status, "status_note": note[:1500],
             "cost_usd": round(float(c.get("cost_usd") or 0) + ctx.spent, 3), "updated_at": time.time()}
    if review and review is not ctx.change.get("review"):
        patch.update(review=review, review_score=review.get("score"), review_verdict=review.get("verdict"),
                     review_round=int(c.get("review_round") or 0) + max(wave, 1))
    db.update("changes", "id", change_id, patch)
    db.update("opportunities", "id", c["opportunity_id"], {"status": status, "status_note": note[:500], "updated_at": time.time()})
    stats_run = {"board": board.summary(), "members": ctx.records}
    db.update("swarm_runs", "id", run_id, {"status": "done", "outcome": outcome, "note": note[:1000], "ended_at": time.time(),
                                           "cost_usd": round(ctx.spent, 3), "waves": wave, "head_after": head, "stats": json.dumps(stats_run)})
    (out / "board.json").write_text(json.dumps({"run": run_id, "outcome": outcome, "tasks": list(board.tasks.values()), **stats_run},
                                               indent=2, default=str))
    lvl = log.ok if status == "ready" else log.warn
    lvl(STAGE, f"rescue swarm {run_id}: {outcome} (${ctx.spent:.2f}, board {board.summary()})", repo=c["repo"])
    return {"run_id": run_id, "change": change_id, "status": status, "outcome": outcome, "note": note, "cost": round(ctx.spent, 3),
            "hold": "HOLD:" in note,
            "board": board.summary(), "verdict": (review or {}).get("verdict"), "lint": (ctx.quality or {}).get("score")}


def salvage_pass(cid: str) -> dict:
    """What the daily salvage loops run on a near-miss: the swarm, or (SWARM_SALVAGE off) one more builder round.
    A result with hold=True must not be prepared or opened automatically."""
    if config.setting("SWARM_SALVAGE"):
        return rescue(cid)
    from .contributor import revise_change
    return {**revise_change(cid, model=config.setting("BUILDER_MODEL")), "hold": False}


def runs(change_id: str | None = None, limit: int = 30) -> list[dict]:
    _init()
    q = "SELECT * FROM swarm_runs" + (" WHERE change_id=?" if change_id else "") + " ORDER BY started_at DESC LIMIT ?"
    rows = db.rows(q, ((change_id, limit) if change_id else (limit,)))
    for r in rows:
        r["stats"] = json.loads(r.get("stats") or "{}")
        r["tasks"] = [db.parse_json_fields(t, ["files", "sources", "work"])
                      for t in db.rows("SELECT * FROM swarm_tasks WHERE run_id=? ORDER BY id", (r["id"],))]
    return rows
