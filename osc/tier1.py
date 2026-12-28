"""Tier-1 quota keeper: at least TIER1_DAILY_MIN PR a day in a flagship ("tier 1") repo (user 2026-10-09).

The general quota keeper (osc/quota.py) opens PRs anywhere that clears the gates. This adds a standing
daily goal that at least one of those PRs lands in a flagship / resume-tier project: the `tier1` domain
(llvm, cilium, opencv, kotlin, next.js, svelte, RustPython, oxc, typst, ...). It reuses the exact same
build + review + compliance gates, so it never forces a low-value PR into a flagship repo; on a day it
can't find a gate-passing tier-1 opportunity it says so in the digest instead of lowering the bar.

Flagship repos that cannot be auto-opened are simply never picked: torvalds/linux, golang/go and
WebKit/WebKit don't take outside GitHub PRs, and CLA-gated families (cpython/PSF, kubernetes/CNCF,
pytorch/Meta, openssl) stay out until their CLA is signed (see osc/opener.py). The goal is served by
the broad set of flagship repos that do accept outside PRs without a CLA.

launchd runs this a few times a day. It shares daily.LOCK (so it never overlaps the scheduled daily or
quota runs) and keeps its own budget ledger in data/daily_state.json under TIER1_RESCUE_USD, so it never
spends the general rescue money.
"""
from __future__ import annotations

import json
import os
import re
import signal
import sys
import time
import traceback

from . import config, db, log
from .daily import (DENY, blocked, LOCK, PROJECT, _not_openable, _pid_alive, build, candidates,
                    needs_gpu, scout, send_digest)
from .housekeeping import apply_isolation, cleanup

STAGE = "tier1"
STATE_F = PROJECT / "data" / "daily_state.json"
LAST_HOUR = 24
FIRST_HOUR = 0
_SEEDS = set(config.DOMAINS["tier1"]["seeds"])
_PR_URL = re.compile(r"https?://github\.com/([^/]+/[^/]+?)(?:/|$)")


def _state() -> dict:
    return json.loads(STATE_F.read_text()) if STATE_F.exists() else {}


def _charge(day: str, usd: float) -> float:
    """Record tier-1 spend in its own ledger (shared file, but the daily lock serialises writes)."""
    st = _state()
    st.setdefault("tier1_ledger", {})[day] = round(float(st.get("tier1_ledger", {}).get(day, 0)) + usd, 2)
    STATE_F.write_text(json.dumps(st))
    return st["tier1_ledger"][day]


def _left(day: str) -> float:
    return float(config.setting("TIER1_RESCUE_USD")) - float(_state().get("tier1_ledger", {}).get(day, 0))


def _is_tier1(repo_full: str) -> bool:
    """A flagship repo: a tier1 seed, or one the scanner filed under the tier1 domain."""
    if repo_full in _SEEDS:
        return True
    r = db.row("SELECT domain, domains FROM repos WHERE full_name=?", (repo_full,))
    if not r:
        return False
    if r.get("domain") == "tier1":
        return True
    try:
        return "tier1" in json.loads(r.get("domains") or "[]")
    except Exception:
        return False


def opened_tier1(day: str) -> list[str]:
    """PR urls opened today (by us, anywhere) that landed in a tier-1 repo. GitHub is the source of truth."""
    from .opener import opened_on
    out = []
    for url in opened_on(day):
        m = _PR_URL.match(url)
        if m and _is_tier1(m.group(1)):
            out.append(url)
    return out


def _met(day: str) -> list[str]:
    got = opened_tier1(day)
    return got if len(got) >= int(config.setting("TIER1_DAILY_MIN")) else []


def pick_tier1(n: int, reanalyze_days: float | None = None) -> list[str]:
    """Best tier-1 repos to scout now: the same openability filters daily.pick_repos uses, tier1 domain only."""
    from .scanner import rank
    from .backoff import is_backed_off
    reanalyze = float(reanalyze_days if reanalyze_days is not None else config.setting("DAILY_REANALYZE_DAYS")) * 86400
    now = time.time()
    busy = {r["repo"] for r in db.rows("SELECT DISTINCT repo FROM changes WHERE status IN ('submitted','ready','prepared','approved')")}
    picked, seen = [], set()
    for r in rank(limit=int(config.setting("DAILY_RANK_DEPTH")), domain="tier1"):
        full = r["full_name"]
        if full in seen or blocked(full) or full in busy or r.get("archived") or is_backed_off(full):
            continue
        seen.add(full)
        raw = r.get("raw") if isinstance(r.get("raw"), dict) else json.loads(r.get("raw") or "{}")
        if raw.get("ai_prohibited") or r.get("status") == "skipped" or needs_gpu(r):
            continue
        if config.setting("AUTO_OPEN") and _not_openable(r):
            continue   # a PR there could never be opened automatically (CLA, non-GitHub, weak repo)
        if (r.get("analyzed_at") or 0) > now - reanalyze:
            continue
        picked.append(full)
        if len(picked) >= n:
            break
    return picked


def _ready_tier1() -> list[str]:
    """Change ids already built and openable whose repo is tier-1 (best-first per opener.backlog)."""
    from .opener import backlog
    out = []
    for cid in backlog():
        row = db.row("SELECT repo FROM changes WHERE id=?", (cid,))
        if row and _is_tier1(row["repo"]):
            out.append(cid)
    return out


def salvage(day: str, limit: int = 2) -> str | None:
    """The rescue swarm (or one more builder round) on recent near-miss tier-1 changes (reviewer 6+/10, openable repo)."""
    from .contributor import prepare_submission
    from .compliance import check_change
    from .opener import open_quota, blocker
    from .backoff import is_backed_off
    rows = db.rows("SELECT * FROM changes WHERE status='needs_work' AND created_at>? AND review_score>=6 "
                   "ORDER BY review_score DESC", (time.time() - 5 * 86400,))
    tried = 0
    for c in rows:
        if tried >= limit or _left(day) <= 2 or _met(day):
            break
        if not _is_tier1(c["repo"]):
            continue
        repo = db.row("SELECT * FROM repos WHERE full_name=?", (c["repo"],)) or {}
        if blocked(c["repo"]) or is_backed_off(c["repo"]) or needs_gpu(repo) or _not_openable({"repo": c["repo"]}) or int(c.get("review_round") or 0) >= 5:
            continue
        note = c.get("status_note") or ""
        if "HOLD" in note or "BLOCKED" in note or "too small" in note:
            continue
        if blocker({**c, "status": "ready", "review_verdict": "approve", "review_score": 10}):
            continue
        tried += 1
        log.info(STAGE, f"salvage {c['id']} {c['repo']} (review {c['review_score']})")
        try:
            from .swarm import salvage_pass
            r = salvage_pass(c["id"])
            cost = float(r.get("cost") or 0)
            if r.get("status") == "ready" and not r.get("hold"):
                prepare_submission(c["id"])
                comp = check_change(c["id"], agent=True)
                cost += float(comp.get("cost_usd") or 0)
                _charge(day, cost)
                att = open_quota(1, only=[c["id"]])
                if att and att[0].get("opened"):
                    return att[0]["url"]
            else:
                _charge(day, cost)
        except Exception as e:
            log.warn(STAGE, f"salvage {c['id']} failed: {e}")
    return None


def hunt(day: str) -> str | None:
    """Scout + build tier-1 repos until a tier-1 PR opens, money runs out, or the day ends."""
    focus = (PROJECT / "prompts" / "focus_tier1.md").read_text()
    widened = rescanned = False
    tried: set[str] = set()
    start_day = day
    while not _met(day) and _left(day) > 3 and time.strftime("%Y-%m-%d") == start_day:
        repos = pick_tier1(int(config.setting("TIER1_MAX_REPOS")), reanalyze_days=3 if widened else None)
        sc = scout(repos, focus) if repos else {}
        _charge(day, sum(x.get("cost", 0) for x in sc.values()))
        cands = [o for o in candidates(repos) if _is_tier1(o["repo"]) and o["id"] not in tried]
        if not cands:
            if not widened:
                widened = True
                log.info(STAGE, "picker dry; widening to tier-1 repos scouted 3+ days ago")
                continue
            if not rescanned:
                rescanned = True
                log.info(STAGE, "still dry; refreshing tier-1 discovery")
                try:
                    from .scanner import run_scan
                    run_scan(["tier1"], use_search=True)
                except Exception as e:
                    log.warn(STAGE, f"tier-1 scan failed: {e}")
                continue
            log.warn(STAGE, "no tier-1 candidates left today")
            return None
        n = min(len(cands), 3)
        tried |= {o["id"] for o in cands[:n]}
        out = build(cands[:n], _left(day), n, float(config.setting("MIN_FREE_GB")), open_left=1)
        _charge(day, sum(b.get("cost", 0) for b in out))
        for b in out:
            if b.get("opened"):
                return b["opened"]
    return None


def run() -> dict:
    db.init()
    apply_isolation()
    day = time.strftime("%Y-%m-%d")
    if not config.setting("AUTO_OPEN"):
        return {"skipped": "AUTO_OPEN off"}
    got = _met(day)
    if got:
        return {"met": got}        # a tier-1 PR is already open today; nothing more to do
    if time.localtime().tm_hour >= LAST_HOUR:
        return {"skipped": "too late today"}
    if time.localtime().tm_hour < FIRST_HOUR and "--now" not in sys.argv:
        return {"skipped": "daily runs go first"}
    if LOCK.exists():
        try:
            other = int(LOCK.read_text().strip() or 0)
        except ValueError:
            other = 0
        if other > 0 and _pid_alive(other) and time.time() - LOCK.stat().st_mtime < 6 * 3600:
            log.info(STAGE, f"daily/quota/tier1 run already active (pid {other}); next slot")
            return {"skipped": "lock"}
        LOCK.unlink(missing_ok=True)
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(str(os.getpid()))
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(SystemExit(143)))
    t0 = time.time()
    url = None
    try:
        from .opener import open_quota
        log.warn(STAGE, f"no tier-1 PR yet on {day}; hunting (tier-1 budget left ${_left(day):.0f})")
        ready = _ready_tier1()
        att = open_quota(1, only=ready) if ready else []
        url = next((a["url"] for a in att if a.get("opened")), None)
        url = url or salvage(day)
        url = url or hunt(day)
        cleanup(dry_run=False)
        spent = float(_state().get("tier1_ledger", {}).get(day, 0))
        if url:
            log.ok(STAGE, f"tier-1 goal met: {url}")
            send_digest(f"[oss-contrib] {day}: tier-1 PR opened in {url.split('github.com/')[-1].split('/pull')[0]}",
                        f"Today's flagship (tier-1) PR is up: {url}\n\nTier-1 spend today: ${spent:.1f}\n")
        else:
            log.warn(STAGE, f"still no tier-1 PR after {round(time.time()-t0)}s; tier-1 spend ${spent:.1f}")
            if not _met(day) and (_left(day) <= 3 or time.localtime().tm_hour >= 23):
                send_digest(f"[oss-contrib] {day}: no tier-1 PR today",
                            f"Couldn't find a flagship (tier-1) opportunity that clears the gates today — the bar\n"
                            f"was not lowered to force one. Tier-1 spend ${spent:.1f}. "
                            f"(The general daily quota is unaffected and runs on its own.)\n"
                            f"See {PROJECT}/logs/daily-{day}.log\n")
        return {"opened": url}
    except Exception:
        log.error(STAGE, "tier-1 run crashed:\n" + traceback.format_exc())
        raise
    finally:
        LOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    print(json.dumps(run(), default=str))
