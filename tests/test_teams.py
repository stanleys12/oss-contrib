"""Governance layer 4: the review panel and the finisher (osc/teams.py)."""
import os
import subprocess
import sys
import threading
import time

import pytest

from osc import claude_runner, contracts, teams
from osc.schemas import REVIEW_SCHEMA


def rv(verdict="approve", score=8, fixes=(), slop=(), **kw):
    r = {"verdict": verdict, "score": score, "meaningfulness": 7, "correctness": 8, "style_conformance": 8, "test_quality": 7,
         "merge_likelihood": 7, "strengths": ["s"], "required_fixes": list(fixes), "suggestions": [], "maintainer_perspective": "",
         "reads_human": 8, "slop_findings": list(slop)}
    r.update(kw)
    return r


# ---------------------------------------------------------------- merging the panel
def test_unanimous_approve():
    m = teams.merge_panel({"correctness": rv(), "maintainer": rv(maintainer_perspective="they'd merge it"), "craft": rv()})
    assert m["verdict"] == "approve" and m["required_fixes"] == [] and m["maintainer_perspective"] == "they'd merge it"
    assert contracts.validate(REVIEW_SCHEMA, m) == []


def test_any_revise_revises_and_fixes_are_labelled():
    m = teams.merge_panel({"correctness": rv(), "maintainer": rv("revise", fixes=["link the issue"]), "craft": rv()})
    assert m["verdict"] == "revise" and m["required_fixes"] == ["[maintainer] link the issue"]


def test_any_reject_rejects():
    m = teams.merge_panel({"correctness": rv("reject", 2, ["premise is wrong"]), "maintainer": rv(), "craft": rv()})
    assert m["verdict"] == "reject" and m["score"] == 2


def test_failed_member_blocks_approval():
    m = teams.merge_panel({"correctness": rv(), "maintainer": {"_failed": True, "verdict": "revise"}, "craft": rv()})
    assert m["verdict"] == "revise" and "[maintainer] reviewer produced no verdict" in m["required_fixes"][0]
    assert m["_panel"]["maintainer"]["failed"] is True


def test_each_lens_owns_its_scores():
    m = teams.merge_panel({"correctness": rv(correctness=3, test_quality=2, reads_human=10),
                           "maintainer": rv(merge_likelihood=9, meaningfulness=9),
                           "craft": rv(reads_human=4, style_conformance=5)})
    assert (m["correctness"], m["test_quality"], m["merge_likelihood"], m["reads_human"], m["style_conformance"]) == (3, 2, 9, 4, 5)


def test_slop_blocks_approval_and_duplicates_collapse():
    m = teams.merge_panel({"correctness": rv(slop=["a.py:3 - narrating comment"]),
                           "maintainer": rv(), "craft": rv(slop=["a.py:3  -  narrating   comment", "b.py:9 - emoji"])})
    assert m["verdict"] == "revise" and len(m["slop_findings"]) == 2


# ---------------------------------------------------------------- running the panel
def test_panel_runs_in_parallel_holds_the_lock_and_merges(monkeypatch, tmp_path):
    from osc import contributor
    seen, lock_seen = [], []

    def fake_reviewer(opp, repo, path, out, branch, base, build, diff, rnd, model, quality=None, verification=None, lens=None):
        seen.append((lens, threading.get_ident()))
        lock_seen.append(claude_runner.held_lock(path / ".osc_agent_lock"))
        time.sleep(0.4)
        return rv("revise" if lens == "craft" else "approve", fixes=["drop the emoji"] if lens == "craft" else []), 1.0
    monkeypatch.setattr(contributor, "run_reviewer", fake_reviewer)
    t0 = time.time()
    m, cost = teams.review({"repo": "google/x"}, {}, tmp_path, tmp_path, "b", "base", {}, "diff", 1, "sonnet")
    assert time.time() - t0 < 1.0, "the three reviewers should run at the same time"
    assert sorted(l for l, _ in seen) == ["correctness", "craft", "maintainer"] and len({t for _, t in seen}) == 3
    assert all(lock_seen) and not (tmp_path / ".osc_agent_lock").exists()
    assert m["verdict"] == "revise" and m["required_fixes"] == ["[craft] drop the emoji"] and cost == 3.0
    assert (tmp_path / "review_round_1.json").exists()


def test_empty_panel_means_one_reviewer(monkeypatch, tmp_path):
    from osc import config, contributor
    orig = config.setting
    monkeypatch.setattr(config, "setting", lambda n: [] if n == "REVIEW_PANEL" else orig(n))
    calls = []
    monkeypatch.setattr(contributor, "run_reviewer", lambda *a, **k: calls.append(a) or (rv(), 1.0))
    m, _ = teams.review({"repo": "google/x"}, {}, tmp_path, tmp_path, "b", "base", {}, "diff", 1, "sonnet")
    assert len(calls) == 1 and len(calls[0]) == 12 and "_panel" not in m


def test_member_prompts_carry_their_lens(monkeypatch, tmp_path):
    from osc import contributor
    prompts = {}

    def fake_run(prompt, cwd, **kw):
        prompts[kw["stage"]] = (prompt, kw["max_budget_usd"], str(kw["transcript_path"]))
        r = claude_runner.ClaudeResult(ok=True)
        r.structured = rv()
        return r
    monkeypatch.setattr(contributor, "run_claude", fake_run)
    teams.review({"repo": "google/x"}, {"full_name": "google/x"}, tmp_path, tmp_path, "b", "base", {"tests_run": []}, "diff", 2, "sonnet")
    assert set(prompts) == {"review-correctness", "review-maintainer", "review-craft"}
    p, budget, tp = prompts["review-craft"]
    assert "You are the CRAFT reviewer" in p and "review_round_2_craft.json" in p and tp.endswith("reviewer_2_craft.jsonl")
    assert budget == 2.0 and contracts.unfilled(p) == []


def test_held_lock(tmp_path):
    lock = tmp_path / ".osc_agent_lock"
    assert not claude_runner.held_lock(lock)
    lock.write_text(f"panel {os.getpid()} 1\n")
    assert claude_runner.held_lock(lock)
    dead = subprocess.Popen([sys.executable, "-c", "pass"]); dead.wait()
    lock.write_text(f"build {dead.pid} 1\n")
    assert not claude_runner.held_lock(lock)                           # a killed agent's lock is stale


# ---------------------------------------------------------------- the finisher
SLOPPY_MSG = "**Fix the adder**\n\n## Summary\n- handles edge cases robustly\n"
CLEAN_MSG = "Fix the adder for negative numbers\n"


@pytest.fixture
def sloppy(git_repo):
    d, run = git_repo
    base = run("rev-parse", "HEAD").strip()
    (d / "adder.py").write_text("def add(a, b):\n    return a + b\n")
    (d / "test_adder.py").write_text("from adder import add\n\n\ndef test_add():\n    assert add(-1, 1) == 0\n")
    run("add", "-A")
    run("commit", "-qm", SLOPPY_MSG)
    head = run("rev-parse", "HEAD").strip()
    from osc.quality import lint_change
    build = {"pr_title": "Fix the adder", "pr_body": "This PR seamlessly fixes the adder — robust and comprehensive \U0001F680",
             "tests_run": [{"command": f"{sys.executable} -m pytest -q -p no:cacheprovider test_adder.py", "result": "1 passed"}]}
    q = lint_change(d, base, head, build["pr_title"], build["pr_body"])
    v = contracts.verify_build(d, base, head, build)
    assert teams.needs_finish(q), q["score"]
    return d, run, base, head, build, q, v


def fake_finisher(action):
    def run(prompt, cwd, **kw):
        assert kw["stage"] == "finish" and "markdown-in-commit" in prompt and contracts.unfilled(prompt) == []
        action(cwd)
        r = claude_runner.ClaudeResult(ok=True, cost_usd=0.4)
        r.structured = {"fixed": ["markdown-in-commit", "emoji"], "skipped": [], "pr_title": "Fix the adder",
                        "pr_body": "Fixes the adder for negative numbers.", "tests": [], "summary": "s"}
        return r
    return run


def test_finisher_kept_when_it_helps(sloppy, monkeypatch, tmp_path):
    d, run, base, head, build, q, v = sloppy

    def reword(cwd):
        subprocess.run(["git", "reset", "-q", "--soft", base], cwd=cwd, check=True)
        subprocess.run(["git", "commit", "-qm", CLEAN_MSG], cwd=cwd, check=True)
    monkeypatch.setattr(claude_runner, "run_claude", fake_finisher(reword))
    out = teams.finish({"repo": "google/x", "title": "t"}, {}, d, tmp_path, "b", base, head, build, q, v, 1)
    assert out["accepted"] and out["head_sha"] != head and out["quality"]["score"] > q["score"]
    assert out["pr_body"] == "Fixes the adder for negative numbers." and out["record"]["note"] == "kept"
    assert run("log", "-1", "--format=%B").strip() == CLEAN_MSG.strip()


def test_finisher_reverted_when_it_breaks_a_passing_test(sloppy, monkeypatch, tmp_path):
    d, run, base, head, build, q, v = sloppy

    def break_it(cwd):
        (cwd / "adder.py").write_text("def add(a, b):\n    return a - b\n")
        subprocess.run(["git", "commit", "-qam", CLEAN_MSG], cwd=cwd, check=True)
    monkeypatch.setattr(claude_runner, "run_claude", fake_finisher(break_it))
    out = teams.finish({"repo": "google/x", "title": "t"}, {}, d, tmp_path, "b", base, head, build, q, v, 1)
    assert not out["accepted"] and "it broke" in out["record"]["note"]
    assert run("rev-parse", "HEAD").strip() == head and "a + b" in (d / "adder.py").read_text()   # branch restored
    assert out["pr_body"] == build["pr_body"]


def test_finisher_reverted_when_it_drops_dco(sloppy, monkeypatch, tmp_path):
    d, run, base, head, build, q, v = sloppy
    run("commit", "-q", "--amend", "-s", "-m", SLOPPY_MSG)                # the builder's commit was signed off
    head = run("rev-parse", "HEAD").strip()

    def reword_unsigned(cwd):
        subprocess.run(["git", "reset", "-q", "--soft", base], cwd=cwd, check=True)
        subprocess.run(["git", "commit", "-qm", CLEAN_MSG], cwd=cwd, check=True)
    monkeypatch.setattr(claude_runner, "run_claude", fake_finisher(reword_unsigned))
    out = teams.finish({"repo": "google/x", "title": "t"}, {"dco_required": 1}, d, tmp_path, "b", base, head, build, q, v, 1)
    assert not out["accepted"] and "Signed-off-by" in out["record"]["note"] and run("rev-parse", "HEAD").strip() == head


def test_finisher_that_changes_nothing_is_not_kept(sloppy, monkeypatch, tmp_path):
    d, run, base, head, build, q, v = sloppy

    def nothing(cwd):
        pass

    def run_fake(prompt, cwd, **kw):
        r = claude_runner.ClaudeResult(ok=True)
        r.structured = {"fixed": [], "skipped": [], "pr_title": build["pr_title"], "pr_body": build["pr_body"], "tests": [], "summary": ""}
        return r
    monkeypatch.setattr(claude_runner, "run_claude", run_fake)
    out = teams.finish({"repo": "google/x", "title": "t"}, {}, d, tmp_path, "b", base, head, build, q, v, 1)
    assert not out["accepted"] and out["record"]["note"] == "it changed nothing"


def test_build_loop_uses_the_finisher_then_the_panel(engine_db, git_repo, tmp_path, monkeypatch):
    """The real build_opportunity: a sloppy build fails the real lint gate, the finisher cleans it, the panel approves."""
    from osc import contributor
    d, run = git_repo
    engine_db.upsert("repos", {"full_name": "google/fakelib", "stars": 5000, "raw": {"default_branch": "main"}}, "full_name")
    engine_db.upsert("opportunities", {"id": "opp-1", "repo": "google/fakelib", "kind": "bug", "title": "Fix the adder", "summary": "s",
                                       "approach": "a", "status": "proposed", "confidence": 0.9, "accept_likelihood": 0.9}, "id")
    monkeypatch.setattr(contributor, "ensure_clone", lambda *a, **k: d)
    monkeypatch.setattr(contributor, "osc_dir", lambda full: tmp_path / "out")
    base = run("rev-parse", "HEAD").strip()
    body = "\n".join(f"def helper_{i}(x):\n    return x * {i} + 1\n\n" for i in range(12))

    def builder(opp, repo, path, out, branch, feedback, model):
        (d / "adder.py").write_text("def add(a, b):\n    return a + b\n\n\n" + body)
        (d / "test_adder.py").write_text("from adder import add\n\n\ndef test_add():\n    assert add(-1, 1) == 0\n")
        run("add", "-A"); run("commit", "-qm", SLOPPY_MSG)
        return {"completed": True, "summary": "s", "why": "w", "files_changed": ["adder.py", "test_adder.py"],
                "tests_run": [{"command": f"{sys.executable} -m pytest -q -p no:cacheprovider test_adder.py", "result": "1 passed"}],
                "limitations": "", "pr_title": "Fix the adder", "pr_body": "This PR seamlessly fixes the adder \U0001F680",
                "pre_pr_steps": [], "issue_comment": "", "post_pr_notes": []}, 1.0
    monkeypatch.setattr(contributor, "run_builder", builder)

    def reword(cwd):
        subprocess.run(["git", "reset", "-q", "--soft", base], cwd=cwd, check=True)
        subprocess.run(["git", "commit", "-qm", CLEAN_MSG], cwd=cwd, check=True)
    monkeypatch.setattr(claude_runner, "run_claude", fake_finisher(reword))
    lenses = []
    monkeypatch.setattr(contributor, "run_reviewer", lambda *a, **k: lenses.append(a[12] if len(a) > 12 else None) or (rv(), 0.2))
    ch = contributor.build_opportunity("opp-1", max_rounds=1)
    assert ch["handoff"]["finisher"][0]["accepted"] is True
    assert sorted(lenses) == ["correctness", "craft", "maintainer"]
    assert ch["review"]["verdict"] == "approve" and ch["status"] == "ready", ch["status_note"]
    assert ch["pr_body"] == "Fixes the adder for negative numbers." and ch["quality"]["score"] >= 85
    assert run("log", "-1", "--format=%s", ch["branch"]).strip() == CLEAN_MSG.strip()
