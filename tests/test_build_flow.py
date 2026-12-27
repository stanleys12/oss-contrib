"""The real build_opportunity loop with fake agents: does layer 1 catch a builder that lies about its tests?"""
import sys

import pytest

from osc import contributor

REPO = "google/fakelib"     # a big-tech org repo, so the famous-repo gate lets it through
PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider"


@pytest.fixture
def setup(engine_db, git_repo, tmp_path, monkeypatch):
    d, run = git_repo
    engine_db.upsert("repos", {"full_name": REPO, "stars": 5000, "raw": {"default_branch": "main"}}, "full_name")
    engine_db.upsert("opportunities", {"id": "opp-1", "repo": REPO, "kind": "bug", "title": "Fix the adder",
                                       "summary": "adder is wrong", "rationale": "r", "approach": "a", "evidence": ["x.py:1"],
                                       "risk": "low", "scope": "1 file", "confidence": 0.9, "accept_likelihood": 0.8,
                                       "duplicate_check": "none", "status": "proposed"}, "id")
    monkeypatch.setattr(contributor, "ensure_clone", lambda *a, **k: d)
    monkeypatch.setattr(contributor, "osc_dir", lambda full: tmp_path / "out")
    monkeypatch.setattr(contributor, "lint_change", lambda *a, **k: {"score": 100, "verdict": "clean", "counts": {}, "findings": []})
    monkeypatch.setattr(contributor.time, "sleep", lambda s: None)
    seen = {"reviews": [], "builds": 0}

    def reviewer(opp, repo, path, out, branch, base, build, diff, rnd, model, quality=None, verification=None, lens=None):
        seen["reviews"].append(verification)
        return {"verdict": "approve", "score": 9, "required_fixes": [], "slop_findings": [], "strengths": [],
                "suggestions": [], "maintainer_perspective": "looks fine"}, 0.1
    monkeypatch.setattr(contributor, "run_reviewer", reviewer)
    return d, run, seen


def make_builder(d, run, seen, passing: bool):
    def builder(opp, repo, path, out, branch, feedback, model):
        seen["builds"] += 1
        body = "\n".join(f"def helper_{i}(x):\n    return x + {i}\n" for i in range(14))
        (d / "test_adder.py").write_text(f"# round {seen['builds']}\n" + body + f"\n\ndef test_adder():\n    assert 1 + 1 == {2 if passing else 3}\n")
        run("add", "-A")
        run("commit", "-qm", f"round {seen['builds']}")
        return {"completed": True, "summary": "s", "why": "w", "files_changed": ["test_adder.py"],
                "tests_run": [{"command": f"{PYTEST} test_adder.py", "result": "1 passed"}],   # always claims a pass
                "limitations": "", "pr_title": "Fix the adder", "pr_body": "b", "pre_pr_steps": [], "issue_comment": "",
                "post_pr_notes": []}, 0.5
    return builder


def test_lying_builder_cannot_get_approved(setup, monkeypatch):
    d, run, seen = setup
    monkeypatch.setattr(contributor, "run_builder", make_builder(d, run, seen, passing=False))
    ch = contributor.build_opportunity("opp-1", max_rounds=2)
    # the reviewer approved both rounds, but the engine's own re-run failed, so it can never become 'ready'
    assert seen["builds"] == 2
    assert ch["status"] == "needs_work", ch.get("status_note")
    assert ch["review"]["verdict"] == "revise"
    assert any("fails when the engine re-runs it" in f for f in ch["review"]["required_fixes"])
    v = seen["reviews"][0]
    assert v["tests"][0]["rerun"] and not v["tests"][0]["passed"]
    assert any("passed, but it exited" in m for m in v["mismatches"])
    assert ch["handoff"]["verification"]["mismatches"]
    assert ch["handoff"]["_contract"]["name"] == "build"
    assert ch["files_changed"] == ["test_adder.py"]


def test_honest_builder_goes_ready(setup, monkeypatch):
    d, run, seen = setup
    monkeypatch.setattr(contributor, "run_builder", make_builder(d, run, seen, passing=True))
    ch = contributor.build_opportunity("opp-1", max_rounds=2)
    assert seen["builds"] == 1
    assert ch["status"] == "ready", ch.get("status_note")
    assert seen["reviews"][0]["verified_pass"] is True and seen["reviews"][0]["mismatches"] == []
