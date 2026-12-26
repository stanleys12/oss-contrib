"""Policy: the one checkpoint every outward action and every agent run passes (governance layer 3).

Before this, the engine's rules lived in each module: the never-touch list and famous-repo gate were called
separately in ~8 files, pause was checked in a few, and each lane had its own budget. A new stage that forgot one
of those calls simply bypassed it (the same shape as the git-reset incident). This module is the single gate:

  require(action, repo)      before anything leaves the machine: opening a PR, pushing, commenting, editing or
                             closing a PR, requesting review, a Discussions answer, a security report, forking
  require_cmd(argv, repo)    the same, deciding the action from a gh/git command itself, so the engine's own small
                             gh helpers are covered without each call site naming its action
  record(action, repo, ok)   what actually happened, in the ledger the daily caps count
  agent_gate(stage)          before any agent starts: pause, an engine-wide daily spend cap across all lanes, and a
                             circuit breaker that stops a stage that keeps failing
  plan_gate(opp)             the optional human approval of a plan before money is spent building it

Rules for outward actions, in order: pause -> freeze switch -> never-touch list -> famous-repo gate (only for
actions that contact a project for the first time) -> per-action daily cap -> per-repo daily cap.
Everything is recorded in the policy_ledger table and shown on the dashboard's Governance page.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass

from . import config, db, log

STAGE = "policy"


class PolicyDenied(RuntimeError):
    def __init__(self, action: str, repo: str | None, reason: str):
        self.action, self.repo, self.reason = action, repo, reason
        super().__init__(f"policy refused {action}{' on ' + repo if repo else ''}: {reason}")


@dataclass
class Decision:
    allowed: bool
    action: str
    reason: str = ""

    def __bool__(self) -> bool:
        return self.allowed


# action -> (first contact with a project?, default daily cap or setting name, per-repo daily cap)
ACTIONS: dict[str, tuple[bool, int | str, int]] = {
    "open_pr":            (True,  "DAILY_TARGET_PRS", 2),
    "push_branch":        (True,  30, 4),
    "fork":               (True,  15, 2),
    "discussion_comment": (True,  "DISCUSS_MAX_PER_DAY", 6),
    "security_report":    (True,  3, 1),
    "advisory_pr":        (False, "ADVISORY_MAX_PER_DAY", 3),
    "reply_comment":      (False, 40, 12),
    "respond_push":       (False, 30, 6),
    "edit_pr":            (False, 30, 6),
    "close_pr":           (False, 5, 2),
    "request_review":     (False, 15, 4),
    "fork_sync":          (False, 60, 20),     # housekeeping on the owner's own fork (branch refs, file updates)
    "maintain_push":      (False, 6, 2),       # the owner's own repos
    "github_write":       (True,  10, 3),      # any other write the classifier recognises but has no name for
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS policy_ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL, kind TEXT, name TEXT, repo TEXT, ok INTEGER, cost REAL, note TEXT
);
CREATE INDEX IF NOT EXISTS policy_ledger_ts ON policy_ledger (ts);
CREATE TABLE IF NOT EXISTS policy_approvals (
  opp_id TEXT PRIMARY KEY, decision TEXT, ts REAL, note TEXT
);
"""
_ready_for: str | None = None


def _init() -> None:
    global _ready_for
    if _ready_for != str(db.DB_PATH):
        with db.tx() as con:
            con.executescript(_SCHEMA)
        _ready_for = str(db.DB_PATH)


def _exec(sql: str, args: tuple = ()) -> None:
    with db.tx() as con:
        con.execute(sql, args)


def _day_start() -> float:
    lt = time.localtime()
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def _cap(action: str) -> int:
    caps = config.setting("POLICY_DAILY_CAPS") or {}
    if action in caps:
        return int(caps[action])
    base = ACTIONS.get(action, ACTIONS["github_write"])[1]
    return int(config.setting(base)) if isinstance(base, str) else int(base)


def _repo_cap(action: str) -> int:
    caps = config.setting("POLICY_REPO_DAILY_CAPS") or {}
    return int(caps.get(action, ACTIONS.get(action, ACTIONS["github_write"])[2]))


def count_today(action: str, repo: str | None = None) -> int:
    _init()
    q = "SELECT COUNT(*) n FROM policy_ledger WHERE kind='action' AND name=? AND ok=1 AND ts>=?"
    args: list = [action, _day_start()]
    if repo:
        q += " AND lower(repo)=lower(?)"
        args.append(repo)
    return int(db.row(q, tuple(args))["n"])


# ---------------------------------------------------------------- outward actions
def check(action: str, repo: str | None = None) -> Decision:
    from .daily import blocked, denied
    from .pause import is_paused
    if action not in ACTIONS:
        return Decision(False, action, f"unknown action {action!r} (add it to policy.ACTIONS)")
    if is_paused():
        return Decision(False, action, "the engine is paused")
    if config.setting("POLICY_FREEZE"):
        return Decision(False, action, "outward actions are frozen (POLICY_FREEZE); agents may still work locally")
    if repo and denied(repo):
        return Decision(False, action, f"{repo} is on the never-touch list")
    first_contact = ACTIONS[action][0]
    if repo and first_contact and blocked(repo):
        from .prestige import why
        return Decision(False, action, f"{repo} is not a famous / big-tech / AI-lab repo ({why(repo)[1]})")
    cap = _cap(action)
    n = count_today(action)
    if n >= cap:
        return Decision(False, action, f"daily cap reached: {n}/{cap} {action} today")
    if repo:
        rc = _repo_cap(action)
        nr = count_today(action, repo)
        if nr >= rc:
            return Decision(False, action, f"per-repo daily cap reached: {nr}/{rc} {action} on {repo} today")
    return Decision(True, action)


def require(action: str, repo: str | None = None) -> Decision:
    d = check(action, repo)
    if not d:
        _init()
        _exec("INSERT INTO policy_ledger (ts, kind, name, repo, ok, cost, note) VALUES (?, 'denied', ?, ?, 0, 0, ?)",
                   (time.time(), action, repo or "", d.reason[:300]))
        log.warn(STAGE, f"refused {action}: {d.reason}", repo=repo)
        raise PolicyDenied(action, repo, d.reason)
    return d


def record(action: str | Decision | None, repo: str | None = None, ok: bool = True, note: str = "") -> None:
    if action is None:
        return
    name = action.action if isinstance(action, Decision) else action
    _init()
    _exec("INSERT INTO policy_ledger (ts, kind, name, repo, ok, cost, note) VALUES (?, 'action', ?, ?, ?, 0, ?)",
               (time.time(), name, repo or "", int(bool(ok)), str(note)[:300]))


_ENDPOINTS = [
    (re.compile(r"repos/[^/]+/[^/]+/pulls/\d+/comments/\d+/replies$"), "reply_comment"),
    (re.compile(r"repos/[^/]+/[^/]+/issues/\d+/comments$"), "reply_comment"),
    (re.compile(r"repos/[^/]+/[^/]+/pulls/\d+/comments$"), "reply_comment"),
    (re.compile(r"repos/[^/]+/[^/]+/pulls/\d+/reviews$"), "reply_comment"),
    (re.compile(r"repos/[^/]+/[^/]+/pulls/\d+/requested_reviewers$"), "request_review"),
    (re.compile(r"repos/github/advisory-database/pulls$"), "advisory_pr"),
    (re.compile(r"repos/[^/]+/[^/]+/pulls$"), "open_pr"),
    (re.compile(r"repos/[^/]+/[^/]+/security-advisories/reports$"), "security_report"),
    (re.compile(r"repos/[^/]+/[^/]+/forks$"), "fork"),
    (re.compile(r"repos/[^/]+/[^/]+/(merge-upstream|git/refs.*|contents/.+)$"), "fork_sync"),
]


def classify(argv: list[str]) -> str | None:
    """The outward action a gh/git command performs, or None if it only reads."""
    a = [str(x) for x in argv]
    if not a:
        return None
    prog = a[0].rsplit("/", 1)[-1]
    if prog == "git":
        sub = next((x for i, x in enumerate(a[1:], 1) if not x.startswith("-") and a[i - 1] not in ("-c", "-C")), "")
        return "github_write" if sub in ("push", "send-pack") else None
    if prog != "gh" or len(a) < 2:
        return None
    if a[1] in ("pr", "issue") and len(a) > 2 and a[2] in ("create", "comment", "edit", "close", "reopen", "merge", "review", "ready"):
        return {"create": "open_pr" if a[1] == "pr" else "github_write", "comment": "reply_comment", "edit": "edit_pr",
                "close": "close_pr", "review": "reply_comment"}.get(a[2], "github_write")
    if a[1] == "repo" and len(a) > 2 and a[2] == "fork":
        return "fork"
    if a[1] == "repo" and len(a) > 2 and a[2] in ("create", "delete", "edit", "rename", "archive", "sync"):
        return "github_write"
    if a[1] != "api":
        return None
    method, fields, endpoint, query = None, False, None, ""
    i = 2
    while i < len(a):
        x = a[i]
        if x in ("-X", "--method") and i + 1 < len(a):
            method = a[i + 1].upper(); i += 2; continue
        if x.startswith("--method="):
            method = x.split("=", 1)[1].upper(); i += 1; continue
        if x in ("-f", "-F", "--field", "--raw-field") and i + 1 < len(a):
            fields = True
            if a[i + 1].startswith("query="):
                query = a[i + 1]
            i += 2; continue
        if x == "--input":
            fields = True; i += 2; continue
        if x in ("-q", "--jq", "-H", "--header", "-t", "--template", "--hostname", "--cache") and i + 1 < len(a):
            i += 2; continue
        if not x.startswith("-") and endpoint is None:
            endpoint = x.split("?", 1)[0].lstrip("/")
        i += 1
    if endpoint == "graphql":
        if re.search(r"\bmutation\b", query):
            return "discussion_comment" if "addDiscussionComment" in query else "github_write"
        return None
    if method is None:
        method = "POST" if fields else "GET"
    if method == "GET":
        return None
    for rx, name in _ENDPOINTS:
        if endpoint and rx.search(endpoint):
            if name == "open_pr" and method != "POST":
                return "github_write"
            return name
    if endpoint and re.search(r"repos/[^/]+/[^/]+/pulls/\d+$", endpoint) and method == "PATCH":
        return "close_pr" if any(x == "state=closed" for x in a) else "edit_pr"
    return "github_write"


def require_cmd(argv: list[str], repo: str | None, action: str | None = None) -> Decision | None:
    """For the engine's own gh/git calls: None for reads; for writes, the policy decision (raises if refused).
    `action` names the action explicitly when the command alone is ambiguous (e.g. which kind of push)."""
    act = classify(argv)
    if act is None:
        return None
    return require(action or act, repo)


def repo_of(argv) -> str | None:
    """owner/name from a gh api endpoint (repos/OWNER/NAME/...) or a --repo/-R flag."""
    a = [str(x) for x in argv]
    for i, x in enumerate(a):
        if x in ("--repo", "-R") and i + 1 < len(a):
            return a[i + 1]
        m = re.match(r"^/?repos/([^/?\s]+/[^/?\s]+)", x)
        if m:
            return m.group(1)
    return None


def gate_cmd(argv, repo: str | None = None, action: str | None = None) -> tuple[Decision | None, str]:
    """For the engine's gh helpers: (decision, '') to go ahead, or (None, 'refused by policy: ...') which the helper
    returns as an ordinary failed call, so callers handle it like any other API error."""
    try:
        return require_cmd(list(argv), repo or repo_of(argv), action), ""
    except PolicyDenied as e:
        return None, f"refused by policy: {e.reason}"


# ---------------------------------------------------------------- agent runs
def spend_today() -> float:
    _init()
    return float(db.row("SELECT COALESCE(SUM(cost), 0) s FROM policy_ledger WHERE kind='agent' AND ts>=?", (_day_start(),))["s"])


def record_agent(stage: str, repo: str | None, ok: bool, cost: float, note: str = "") -> None:
    _init()
    _exec("INSERT INTO policy_ledger (ts, kind, name, repo, ok, cost, note) VALUES (?, 'agent', ?, ?, ?, ?, ?)",
               (time.time(), stage, repo or "", int(bool(ok)), float(cost or 0), str(note)[:300]))


def breaker(stage: str) -> tuple[bool, str]:
    """(open, why): a stage whose last N runs all failed, the newest within the window, is stopped for a cooldown."""
    _init()
    n = int(config.setting("BREAKER_FAILS"))
    rows = db.rows("SELECT ts, ok, note FROM policy_ledger WHERE kind='agent' AND name=? ORDER BY ts DESC LIMIT ?", (stage, n))
    if len(rows) < n or any(r["ok"] for r in rows):
        return False, ""
    newest = rows[0]["ts"]
    until = newest + float(config.setting("BREAKER_COOLDOWN_H")) * 3600
    if time.time() < until:
        return True, (f"{stage} failed {n} times in a row (last: {rows[0]['note'][:120] or 'no detail'}); "
                      f"stopped until {time.strftime('%H:%M', time.localtime(until))}")
    return False, ""


def agent_gate(stage: str) -> Decision:
    import os
    from .pause import is_paused
    if not os.environ.get("OSC_IGNORE_PAUSE") and is_paused():
        return Decision(False, "agent", "engine paused by user")
    cap = float(config.setting("ENGINE_DAILY_USD"))
    spent = spend_today()
    if spent >= cap:
        return Decision(False, "agent", f"engine-wide daily spend cap reached: ${spent:.2f} of ${cap:.0f}")
    is_open, why = breaker(stage)
    if is_open:
        return Decision(False, "agent", why)
    return Decision(True, "agent")


# ---------------------------------------------------------------- human approval of plans
def plan_needs_approval(opp: dict) -> str:
    """Why this opportunity's plan needs a human yes before building ('' = it does not)."""
    mode = str(config.setting("PLAN_APPROVAL")).lower()
    if mode == "all":
        return "every plan needs approval (PLAN_APPROVAL=all)"
    if mode == "risky":
        c, a = float(opp.get("confidence") or 0), float(opp.get("accept_likelihood") or 0)
        cmin, amin = float(config.setting("PLAN_AUTO_MIN_CONFIDENCE")), float(config.setting("PLAN_AUTO_MIN_ACCEPT"))
        why = [f"confidence {c:.2f} < {cmin}" for _ in [0] if c < cmin] + [f"accept likelihood {a:.2f} < {amin}" for _ in [0] if a < amin]
        if str(opp.get("kind")) in (config.setting("PLAN_APPROVAL_KINDS") or []):
            why.append(f"kind '{opp.get('kind')}' always needs approval")
        return "; ".join(why)
    return ""


def approval(opp_id: str) -> str | None:
    _init()
    r = db.row("SELECT decision FROM policy_approvals WHERE opp_id=?", (opp_id,))
    return r["decision"] if r else None


def plan_gate(opp: dict) -> tuple[str, str]:
    """('build' | 'await' | 'rejected', reason)."""
    dec = approval(opp["id"])
    if dec == "approve":
        return "build", "approved by you"
    if dec == "reject":
        return "rejected", "you rejected this plan"
    why = plan_needs_approval(opp)
    return ("await", why) if why else ("build", "")


def decide_plan(opp_id: str, decision: str, note: str = "") -> dict:
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be approve or reject")
    _init()
    _exec("INSERT OR REPLACE INTO policy_approvals (opp_id, decision, ts, note) VALUES (?, ?, ?, ?)",
               (opp_id, decision, time.time(), note[:300]))
    status = "proposed" if decision == "approve" else "rejected"
    db.update("opportunities", "id", opp_id, {"status": status, "status_note": f"plan {decision}d by you", "updated_at": time.time()})
    log.info(STAGE, f"plan {opp_id} {decision}d")
    return {"opp_id": opp_id, "decision": decision}


# ---------------------------------------------------------------- dashboard
def status() -> dict:
    _init()
    t0 = _day_start()
    acts = {r["name"]: r["n"] for r in db.rows(
        "SELECT name, COUNT(*) n FROM policy_ledger WHERE kind='action' AND ok=1 AND ts>=? GROUP BY name", (t0,))}
    denied = db.rows("SELECT ts, name, repo, note FROM policy_ledger WHERE kind='denied' ORDER BY ts DESC LIMIT 25")
    stages = [r["name"] for r in db.rows("SELECT DISTINCT name FROM policy_ledger WHERE kind='agent' AND ts>=?", (time.time() - 7 * 86400,))]
    breakers = [{"stage": s, "why": w} for s in stages for o, w in [breaker(s)] if o]
    waiting = db.rows("SELECT id, repo, kind, title, summary, approach, confidence, accept_likelihood, status_note, updated_at "
                      "FROM opportunities WHERE status='awaiting_approval' ORDER BY updated_at DESC LIMIT 100")
    harness_log = config.DATA_DIR / "harness" / time.strftime("%Y-%m.jsonl")
    hb = []
    if harness_log.exists():
        for line in harness_log.read_text().splitlines()[-25:]:
            try:
                hb.append(json.loads(line))
            except Exception:
                pass
    return {
        "spend_today": round(spend_today(), 2), "spend_cap": float(config.setting("ENGINE_DAILY_USD")),
        "frozen": bool(config.setting("POLICY_FREEZE")), "plan_mode": str(config.setting("PLAN_APPROVAL")),
        "actions": [{"action": a, "today": acts.get(a, 0), "cap": _cap(a)} for a in ACTIONS],
        "denied": denied, "breakers": breakers, "awaiting": waiting, "harness_blocks": list(reversed(hb)),
        "harness_mode": str(config.setting("HARNESS_MODE")),
    }
