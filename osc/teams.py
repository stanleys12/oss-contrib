"""Agent teams: small, bounded groups of specialists inside a pipeline stage (governance layer 4).

The pipeline stays a fixed DAG; only two stages get a team, each chosen from the engine's own outcome data:

  review panel   Three reviewers run in parallel on the same change, each owning one lens: correctness (is it right,
                 do the tests prove it, does the engine's re-run agree), maintainer (would this repo merge it: scope,
                 conventions, duplicates, PR text, policies) and craft (the machine-generated-code audit). Their
                 verdicts are merged by code, not by another agent: any reject rejects, any revise revises, approval
                 must be unanimous, and each lens's required fixes are kept and labelled.

  finisher       167 changes ended needs_work ($542, more than the 37 merged PRs cost) and 94 of those died at the
                 AI-pattern lint gate, mostly on mechanical findings (markdown in commit messages, duplicated blocks,
                 dashes, emoji, filler) the builder kept missing while juggling everything else. After a build round
                 that fails the lint gate, a narrow, cheaper specialist removes exactly those findings. The engine
                 keeps its work only if the builder's tests still pass when re-run, DCO sign-offs survive and the lint
                 score improves; otherwise the branch is reset to where the builder left it.

Each member's answer is held to its contract (layer 1), runs under the hook harness (layer 2) and passes the
agent gate (layer 3), exactly like any other agent.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import config, contracts, log
from .schemas import FINISH_SCHEMA

STAGE = "build"

LENSES = {
    None: "You are the only reviewer of this change: cover everything below with equal care.",
    "correctness": (
        "You are the CORRECTNESS reviewer on a three-person panel; two colleagues review maintainer fit and code craft "
        "in parallel. You own: whether the premise is real on the base commit, whether the change fixes it, edge cases, "
        "error paths, compatibility, and whether the tests exercise the fix and would fail on the base commit. Weigh the "
        "engine's own verification above the contributor's claims. Score `correctness` and `test_quality` with care. "
        "Put in `required_fixes` only problems of correctness or test proof; mention anything else under `suggestions`."),
    "maintainer": (
        "You are the MAINTAINER-FIT reviewer on a three-person panel; two colleagues review correctness and code craft "
        "in parallel. You own: would this repository's maintainers want this PR. Check the issue (open, unclaimed, agreed "
        "direction), duplicate or competing PRs, scope, the repo's conventions and contribution rules (issue-first, CLA, "
        "DCO, changelog, AI policy), and whether the PR title and body follow the template and read like a careful human "
        "contributor. Look at how similar PRs were received. Score `meaningfulness` and `merge_likelihood` with care and "
        "write `maintainer_perspective`. Put in `required_fixes` only maintainer-fit problems."),
    "craft": (
        "You are the CRAFT reviewer on a three-person panel; two colleagues review correctness and maintainer fit in "
        "parallel. You own the machine-generated-code audit below and style conformance: every added line should read "
        "like the surrounding file, written by a careful long-time contributor. List each instance in `slop_findings`. "
        "Score `style_conformance` and `reads_human` with care. Put in `required_fixes` only craft and style problems."),
}

# which lens is authoritative for each score; the rest come from the mean of the panel
OWNER = {"correctness": "correctness", "test_quality": "correctness", "meaningfulness": "maintainer",
         "merge_likelihood": "maintainer", "style_conformance": "craft", "reads_human": "craft"}
SCORES = ("score", "meaningfulness", "correctness", "style_conformance", "test_quality", "merge_likelihood", "reads_human")


def lens_text(lens: str | None) -> str:
    return LENSES.get(lens, LENSES[None])


def _dedupe(items) -> list:
    seen, out = set(), []
    for x in items:
        k = " ".join(str(x).lower().split())
        if k and k not in seen:
            seen.add(k)
            out.append(x)
    return out


def merge_panel(reviews: dict) -> dict:
    """Combine the panel's reviews into one REVIEW_SCHEMA verdict. Deterministic: no extra agent decides."""
    ok = {l: r for l, r in reviews.items() if isinstance(r, dict) and r.get("verdict") in ("approve", "revise", "reject")
          and not r.get("_failed")}
    failed = [l for l in reviews if l not in ok]
    verdicts = {l: r["verdict"] for l, r in ok.items()}
    if "reject" in verdicts.values():
        verdict = "reject"
    elif "revise" in verdicts.values() or len(ok) < len(reviews):
        verdict = "revise"
    else:
        verdict = "approve"
    merged: dict = {"verdict": verdict}
    for k in SCORES:
        vals = [float(r[k]) for r in ok.values() if isinstance(r.get(k), (int, float))]
        own = ok.get(OWNER.get(k, ""), {}).get(k)
        if k == "score":
            merged[k] = min(vals) if vals else 0
        else:
            merged[k] = float(own) if isinstance(own, (int, float)) else (round(sum(vals) / len(vals), 1) if vals else 0)
    merged["required_fixes"] = _dedupe([f"[{l}] {f}" for l, r in ok.items() for f in (r.get("required_fixes") or [])]
                                       + [f"[{l}] reviewer produced no verdict; review again" for l in failed])
    merged["slop_findings"] = _dedupe(f for r in ok.values() for f in (r.get("slop_findings") or []))
    merged["strengths"] = _dedupe(s for r in ok.values() for s in (r.get("strengths") or []))
    merged["suggestions"] = _dedupe(s for r in ok.values() for s in (r.get("suggestions") or []))
    mp = (ok.get("maintainer") or next(iter(ok.values()), {})).get("maintainer_perspective") or ""
    merged["maintainer_perspective"] = mp
    if verdict == "approve" and merged["slop_findings"]:
        merged["verdict"] = "revise"                    # same rule as the single reviewer: no approval with slop listed
        merged["required_fixes"].append("[craft] remove every listed machine-generated-code pattern")
    merged["_panel"] = {l: {"verdict": (r or {}).get("verdict", "none"), "score": (r or {}).get("score"),
                            "fixes": len((r or {}).get("required_fixes") or []), "failed": l in failed} for l, r in reviews.items()}
    return merged


def review(opp: dict, repo: dict, path: Path, out: Path, branch: str, base: str, build: dict, diff: str, rnd: int,
           model: str, quality: dict | None = None, verification: dict | None = None) -> tuple[dict, float]:
    """One review round: the panel in parallel when REVIEW_PANEL is set, otherwise the single generalist reviewer."""
    from .contributor import run_reviewer
    lenses = [l for l in (config.setting("REVIEW_PANEL") or []) if l in LENSES]
    if not lenses:
        return run_reviewer(opp, repo, path, out, branch, base, build, diff, rnd, model, quality, verification)
    from .claude_runner import held_lock
    lock = path / ".osc_agent_lock"                      # held for the whole panel so no member releases it early
    own = not held_lock(lock)                            # unless a caller (the rescue swarm) already holds it
    if own:
        lock.write_text(f"review-panel {os.getpid()} {int(time.time())}\n")
    try:
        with ThreadPoolExecutor(max_workers=len(lenses)) as pool:
            futs = {l: pool.submit(run_reviewer, opp, repo, path, out, branch, base, build, diff, rnd, model, quality,
                                   verification, l) for l in lenses}
            results = {}
            for l, f in futs.items():
                try:
                    results[l] = f.result()
                except Exception as e:  # noqa: BLE001
                    log.warn(STAGE, f"panel reviewer '{l}' crashed: {e}", repo=opp["repo"])
                    results[l] = ({"_failed": True, "verdict": "revise", "required_fixes": [str(e)[:200]]}, 0.0)
    finally:
        if own:
            lock.unlink(missing_ok=True)
    merged = merge_panel({l: r for l, (r, _) in results.items()})
    cost = sum(c for _, c in results.values())
    (out / f"review_round_{rnd}.json").write_text(json.dumps(merged, indent=2))
    log.info(STAGE, "review panel round %d: %s" % (rnd, ", ".join(f"{l}={v['verdict']}" for l, v in merged["_panel"].items()))
             + f" -> {merged['verdict']}", repo=opp["repo"])
    return merged, cost


# ---------------------------------------------------------------- finisher
def needs_finish(quality: dict) -> bool:
    return bool(quality) and (quality.get("score", 100) < config.setting("MIN_QUALITY_SCORE")
                              or any(f.get("severity") == "high" for f in quality.get("findings") or []))


def _git(path: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(path), capture_output=True, text=True, timeout=120).stdout


def _signed_off(path: Path, base: str, head: str) -> bool:
    msgs = _git(path, "log", "--format=%B%x00", f"{base}..{head}").split("\0")
    return all("Signed-off-by:" in m for m in msgs if m.strip())


def introduced(before: dict, after: dict, n: int = 6) -> str:
    """The lint findings an edit added, as text for the agent's next attempt ("" if none can be named)."""
    key = lambda f: (f.get("rule"), f.get("file"), str(f.get("text"))[:80])  # noqa: E731
    old = {key(f) for f in (before or {}).get("findings") or []}
    new = [f for f in (after or {}).get("findings") or [] if key(f) not in old]
    if not new:
        return ""
    return "; new findings: " + "; ".join(f"{f.get('file') or 'PR'}:{f.get('line') or ''} {f.get('rule')}: {f.get('text')}" for f in new[:n])


def judge(path: Path, repo: dict, base_sha: str, new_head: str, build: dict, quality: dict, verification: dict,
          title: str, body: str, extra_tests: list | None = None, max_growth: int | None = None) -> tuple[str, dict, dict]:
    """The engine's own acceptance check for an agent's edits to a branch, shared by the finisher and the rescue
    swarm. Returns (why_not, quality, verification); why_not is "" when the work may be kept: the diff is not
    empty, every test that passed before still passes when re-run (and any new test the agent says passes really
    does), DCO sign-offs survive, the lint score did not drop and the diff did not balloon."""
    from .quality import lint_change
    diff = _git(path, "diff", f"{base_sha}...{new_head}")
    if not diff.strip():
        return "it emptied the diff", quality, verification
    tests, seen = [], set()
    for t in list(build.get("tests_run") or []) + list(extra_tests or []):
        if isinstance(t, dict) and t.get("command") not in seen:
            seen.add(t.get("command"))
            tests.append(t)
    v2 = contracts.verify_build(path, base_sha, new_head, {**build, "tests_run": tests}, max_cmds=5)
    passed_before = {t["command"] for t in verification.get("tests") or [] if t.get("passed")}
    broke = [t["command"] for t in v2["tests"] if t.get("rerun") and not t.get("passed") and t["command"] in passed_before]
    if broke:
        return f"it broke {', '.join(f'`{c}`' for c in broke)}", quality, verification
    claimed = {str(t.get("command")) for t in extra_tests or []}
    lied = [t["command"] for t in v2["tests"] if t["command"] in claimed and t.get("rerun") and not t.get("passed")
            and contracts.claimed_pass(t.get("claimed"))]
    if lied:
        return f"it said {', '.join(f'`{c}`' for c in lied)} passes, but it fails when the engine re-runs it", quality, verification
    if repo.get("dco_required") and not _signed_off(path, base_sha, new_head):
        return "it dropped a DCO Signed-off-by line", quality, verification
    q2 = lint_change(path, base_sha, new_head, title or "", body or "", ai_policy=str((repo.get("raw") or {}).get("ai_policy") or ""))
    if q2["score"] < quality.get("score", 0):
        return f"lint score went down ({quality.get('score')} -> {q2['score']}){introduced(quality, q2)}", quality, verification
    if max_growth is not None:
        lines = sum(1 for l in diff.splitlines() if l[:1] in "+-" and not l.startswith(("+++", "---")))
        if lines > max_growth:
            return f"the diff grew to {lines} lines (limit {max_growth}); keep the change focused", quality, verification
    return "", q2, v2


def finish(opp: dict, repo: dict, path: Path, out: Path, branch: str, base_sha: str, head_sha: str, build: dict,
           quality: dict, verification: dict, rnd: int) -> dict:
    """Run the finisher on a branch that failed the lint gate. Returns
    {"accepted", "head_sha", "quality", "verification", "pr_title", "pr_body", "cost", "record"}; when not accepted
    the branch is back at head_sha and the caller keeps what it had."""
    from .claude_runner import run_claude
    from .contributor import _stage_leftovers, _test_hint, _run
    from .quality import format_findings
    keep = {"accepted": False, "head_sha": head_sha, "quality": quality, "verification": verification,
            "pr_title": build.get("pr_title"), "pr_body": build.get("pr_body"), "cost": 0.0}
    p = contracts.fill((config.PROMPTS_DIR / "finisher.md").read_text(), {
        "__REPO__": opp["repo"], "__BRANCH__": branch, "__BASE__": base_sha, "__FINDINGS__": format_findings(quality),
        "__TEST_HINT__": _test_hint(path), "__QUALITY_RULES__": (config.PROMPTS_DIR / "code_quality_rules.md").read_text(),
        "__PR_TITLE__": build.get("pr_title"), "__PR_BODY__": str(build.get("pr_body") or "")[:8000] or None,
    })
    res = run_claude(p, path, model=config.setting("FINISHER_MODEL"), max_turns=int(config.setting("FINISHER_MAX_TURNS")),
                     stage="finish", repo=opp["repo"], skip_permissions=True, settings_json={"includeCoAuthoredBy": False},
                     disallowed_tools=["Bash(git push:*)", "Bash(gh pr create:*)", "Bash(gh repo fork:*)"], json_schema=FINISH_SCHEMA,
                     max_budget_usd=float(config.setting("FINISHER_BUDGET_USD")), transcript_path=out / f"finisher_{rnd}.jsonl",
                     timeout_s=2400)
    keep["cost"] = res.cost_usd
    fin = res.structured or {}
    rec = {"round": rnd, "fixed": len(fin.get("fixed") or []), "skipped": fin.get("skipped") or [], "summary": fin.get("summary", ""),
           "score_before": quality.get("score"), "cost": round(res.cost_usd, 2)}
    keep["record"] = rec
    if _stage_leftovers(path):
        _run(["git", "commit", "-q", *(["-s"] if repo.get("dco_required") else []), "-m",
              build.get("pr_title") or opp["title"]], cwd=path)
    new_head = _git(path, "rev-parse", "HEAD").strip()
    title = fin.get("pr_title") or build.get("pr_title") or ""
    body = fin.get("pr_body") or build.get("pr_body") or ""

    def revert(why: str) -> dict:
        if new_head != head_sha:
            _git(path, "reset", "-q", "--hard", head_sha)
        rec.update(accepted=False, note=why)
        log.warn(STAGE, f"finisher round {rnd} not kept: {why}", repo=opp["repo"])
        return keep

    if new_head == head_sha and title == build.get("pr_title") and body == build.get("pr_body"):
        return revert("it changed nothing")
    why, q2, v2 = judge(path, repo, base_sha, new_head, build, quality, verification, title, body)
    if why:
        return revert(why)
    rec.update(accepted=True, score_after=q2["score"], note="kept")
    log.ok(STAGE, f"finisher round {rnd}: lint {quality.get('score')} -> {q2['score']}, {rec['fixed']} findings fixed", repo=opp["repo"])
    return {"accepted": True, "head_sha": new_head, "quality": q2, "verification": v2, "pr_title": title, "pr_body": body,
            "cost": res.cost_usd, "record": rec}
