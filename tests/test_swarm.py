"""The rescue swarm with scripted members on a real git repo: board, claims, the engine's acceptance checks, the
checker loop, waves, budget and the human hand-off are all real; only the model calls are fakes."""
import json
import re
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from osc import analyzer, config, contributor, quality, swarm, teams  # noqa: F401  (contributor first: it binds quality.lint_change at import)

REPO = "google/fakelib"
PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider"
ADDER = "def add(a, b):\n    # narrate: this adds the two numbers together\n    return a + b\n"
TEST = "from adder import add\n\n\ndef test_add():\n    assert add(2, 2) == 4\n"


def fake_lint(path, base, head, title, body, ai_policy=""):
    """Deterministic stand-in for the AI-pattern linter: narrating comments and benchmark claims cost points."""
    import subprocess
    diff = subprocess.run(["git", "diff", f"{base}...{head}"], cwd=path, capture_output=True, text=True).stdout
    findings = [{"rule": "narrating-comment", "severity": "high", "file": "adder.py", "line": 2, "text": "narrates the code"}
                for _ in re.findall(r"^\+.*# narrate", diff, re.M)]
    if "benchmark" in (body or ""):
        findings.append({"rule": "unverified-claim", "severity": "medium", "file": None, "line": None, "text": "benchmark claim"})
    score = max(0, 100 - 20 * len(findings))
    return {"score": score, "verdict": "clean" if score >= 85 else "sloppy", "counts": {}, "findings": findings}


@pytest.fixture
def world(engine_db, git_repo, tmp_path, monkeypatch):
    d, run = git_repo
    base = run("rev-parse", "HEAD").strip()
    run("checkout", "-qb", "osc/fix-adder")
    (d / "adder.py").write_text(ADDER + "".join(f"\n\ndef helper_{i}(x):\n    return x + {i}\n" for i in range(12)))
    (d / "test_adder.py").write_text(TEST)
    run("add", "-A")
    run("commit", "-qm", "Fix the adder")
    head = run("rev-parse", "HEAD").strip()
    run("checkout", "-q", "main")
    engine_db.upsert("repos", {"full_name": REPO, "stars": 5000, "raw": {"default_branch": "main"}}, "full_name")
    engine_db.upsert("opportunities", {"id": "opp-1", "repo": REPO, "kind": "bug", "title": "Fix the adder", "status": "needs_work"}, "id")
    engine_db.upsert("changes", {
        "id": "chg-1", "opportunity_id": "opp-1", "repo": REPO, "branch": "osc/fix-adder", "base_sha": base, "head_sha": head,
        "status": "needs_work", "pr_title": "Fix the adder", "pr_body": "Fixes the adder. I ran the benchmark suite.",
        "summary": "s", "why": "w", "tests_run": [{"command": f"{PYTEST} test_adder.py", "result": "1 passed"}],
        "diff_stats": {"total": 40}, "files_changed": ["adder.py", "test_adder.py"], "review_verdict": "revise", "review_round": 1,
        "review": {"verdict": "revise", "score": 6, "required_fixes": ["[craft] remove the narrating comment in adder.py",
                                                                         "[maintainer] the body claims a benchmark run that never happened",
                                                                         "[correctness] run the CUDA suite on a GPU"]},
        "handoff": {"pre_pr_steps": []}, "cost_usd": 1.0, "created_at": time.time(), "updated_at": time.time()}, "id")
    monkeypatch.setattr(analyzer, "live_path", lambda full: d)
    monkeypatch.setattr(analyzer, "osc_dir", lambda full: tmp_path / "out")
    monkeypatch.setattr(quality, "lint_change", fake_lint)
    monkeypatch.setattr(swarm, "toolchains", lambda: "- python3: 3.x\n- cuda: missing")
    swarm._ready_for = None
    calls = {"coder": 0, "writer": 0, "checker": 0, "triage": 0, "panel": 0, "times": {}}
    return SimpleNamespace(d=d, run=run, base=base, head=head, db=engine_db, calls=calls, mp=monkeypatch, tmp=tmp_path)


def res(data, cost=0.1):
    return SimpleNamespace(structured=data, cost_usd=cost, ok=data is not None, error="", text="")


def open_ids(prompt, kind):
    return [int(x) for x in re.findall(rf"#(\d+) {kind} open", prompt)]


def default_triage(prompt):
    return {"tasks": [
        {"kind": "code", "title": "Remove the narrating comment in adder.py", "detail": "delete line 2", "files": ["adder.py"], "sources": ["R1", "L1"]},
        {"kind": "text", "title": "Drop the benchmark claim from the PR body", "detail": "no benchmark ran", "sources": ["R2", "L2"]},
        {"kind": "human", "title": "Run the CUDA suite on a GPU machine", "detail": "no GPU here", "sources": ["R3"]}],
        "dropped": [], "hopeless": ""}


def honest_coder(w, prompt):
    ids = open_ids(prompt, "code")
    src = (w.d / "adder.py").read_text().replace("    # narrate: this adds the two numbers together\n", "")
    (w.d / "adder.py").write_text(src)
    w.run("commit", "-qam", "Remove the narrating comment")
    return {"results": [{"task_id": i, "status": "done", "note": "removed it"} for i in ids], "new_tasks": [],
            "tests": [{"command": f"{PYTEST} test_adder.py", "result": "1 passed"}], "summary": "done"}


def honest_writer(w, prompt):
    ids = open_ids(prompt, "text")
    return {"results": [{"task_id": i, "status": "done", "note": "removed the claim"} for i in ids], "new_tasks": [],
            "pr_title": "Fix the adder", "pr_body": "Fixes the adder.\n\nStill to do before opening: run the CUDA suite.", "summary": "ok"}


def approving_checker(w, prompt):
    return {"checks": [{"task_id": int(i), "addressed": True, "note": "looks right"} for i in re.findall(r"^- #(\d+)", prompt, re.M)],
            "new_tasks": []}


def panel_by_content(w):
    def review(opp, repo, path, out, branch, base, build, diff, rnd, model, q=None, v=None):
        w.calls["panel"] += 1
        w.calls.setdefault("limitations", []).append(build.get("limitations"))
        left = []
        if "# narrate" in diff:
            left.append("[craft] remove the narrating comment")
        if "benchmark" in (build.get("pr_body") or ""):
            left.append("[maintainer] drop the benchmark claim")
        return ({"verdict": "revise" if left else "approve", "score": 6 if left else 8, "required_fixes": left, "slop_findings": []}, 0.3)
    return review


def install(w, triage=default_triage, coder=honest_coder, writer=honest_writer, checker=approving_checker, panel=None, delay=0.0):
    def agent(ctx, role, prompt, schema, n, **kw):
        w.calls[role] += 1
        t0 = time.time()
        time.sleep(delay)
        fn = {"triage": lambda p: triage(p), "coder": lambda p: coder(w, p), "writer": lambda p: writer(w, p),
              "checker": lambda p: checker(w, p)}[role]
        out = fn(prompt)
        w.calls["times"].setdefault(role, []).append((t0, time.time()))
        return res(out)
    w.mp.setattr(swarm, "_agent", agent)
    w.mp.setattr(teams, "review", panel or panel_by_content(w))


def change(w):
    return w.db.parse_json_fields(w.db.row("SELECT * FROM changes WHERE id='chg-1'"), ["handoff", "quality", "review", "tests_run"])


def test_rescue_finishes_the_change_and_holds_it_for_the_human_step(world):
    install(world)
    out = swarm.rescue("chg-1")
    c = change(world)
    assert out["status"] == "ready", out
    assert c["status"] == "ready"
    assert "HOLD:" in c["status_note"] and "CUDA" in c["status_note"]            # auto-open cannot skip the human step
    assert "Run the CUDA suite on a GPU machine" in c["handoff"]["pre_pr_steps"]
    assert "# narrate" not in c["diff"] and "benchmark" not in c["pr_body"]
    assert c["quality"]["score"] == 100
    assert c["handoff"]["swarm"]["outcome"] == "ready"
    assert ".osc_agent_lock" not in c["diff"]                                     # the held lock never gets committed
    assert world.run("rev-parse", "--abbrev-ref", "HEAD").strip() == "main"       # the clone is left on main
    assert not (world.d / ".osc_agent_lock").exists()
    assert "Deferred to the human submitter" in world.calls["limitations"][0]
    tasks = {t["title"]: t for t in swarm.runs("chg-1")[0]["tasks"]}
    assert tasks["Remove the narrating comment in adder.py"]["status"] == "verified"
    assert tasks["Drop the benchmark claim from the PR body"]["status"] == "verified"
    assert tasks["Run the CUDA suite on a GPU machine"]["status"] == "human"
    assert world.calls["panel"] == 1 and world.calls["checker"] >= 1


def test_writer_and_checker_work_beside_the_coder(world):
    install(world, delay=0.4)
    swarm.rescue("chg-1")
    (c0, c1), (w0, w1) = world.calls["times"]["coder"][0], world.calls["times"]["writer"][0]
    assert w0 < c1 and c0 < w1                                                   # their turns overlapped


def test_a_coder_that_breaks_a_passing_test_is_thrown_away(world):
    def breaker(w, prompt):
        ids = open_ids(prompt, "code")
        (w.d / "adder.py").write_text("def add(a, b):\n    return a - b\n")
        w.run("commit", "-qam", "oops")
        return {"results": [{"task_id": i, "status": "done", "note": "done"} for i in ids], "new_tasks": [], "tests": [], "summary": ""}
    install(world, coder=breaker)
    out = swarm.rescue("chg-1")
    c = change(world)
    assert out["status"] == "needs_work"
    assert c["head_sha"] == world.head                                             # nothing the engine rejected survives
    t = {t["title"]: t for t in swarm.runs("chg-1")[0]["tasks"]}["Remove the narrating comment in adder.py"]
    assert t["status"] == "stuck" and "threw the developer's commit away" in t["note"] and "broke" in t["note"]
    assert world.calls["coder"] == 2                                              # retried once, then stuck


def test_a_coder_that_lies_about_a_new_test_is_thrown_away(world):
    def liar(w, prompt):
        ids = open_ids(prompt, "code")
        honest_coder(w, prompt)
        (w.d / "test_more.py").write_text("def test_more():\n    assert False\n")
        w.run("add", "-A")
        w.run("commit", "-qm", "more tests")
        return {"results": [{"task_id": i, "status": "done", "note": "done"} for i in ids], "new_tasks": [],
                "tests": [{"command": f"{PYTEST} test_more.py", "result": "1 passed"}], "summary": ""}
    install(world, coder=liar)
    swarm.rescue("chg-1")
    t = {t["title"]: t for t in swarm.runs("chg-1")[0]["tasks"]}["Remove the narrating comment in adder.py"]
    assert "fails when the engine re-runs it" in t["note"]


def test_the_checker_bounces_unfinished_work_back(world):
    code_checks = []

    def strict(w, prompt):
        out = []
        for i, kind in re.findall(r"^- #(\d+) (\w+)", prompt, re.M):
            ok = kind != "code" or bool(code_checks)
            if kind == "code":
                code_checks.append(i)
            out.append({"task_id": int(i), "addressed": ok, "note": "ok" if ok else "missed the second comment"})
        return {"checks": out, "new_tasks": []}
    coder_calls = []

    def coder(w, prompt):
        coder_calls.append(prompt)
        if len(coder_calls) == 1:
            return honest_coder(w, prompt)
        (w.d / "adder.py").write_text((w.d / "adder.py").read_text() + "\n")
        w.run("commit", "-qam", "second pass")
        return {"results": [{"task_id": i, "status": "done", "note": "really done"} for i in open_ids(prompt, "code")],
                "new_tasks": [], "tests": [], "summary": ""}
    install(world, coder=coder, checker=strict)
    out = swarm.rescue("chg-1")
    assert len(coder_calls) == 2 and "checker: missed the second comment" in coder_calls[1]   # the note reached the retry
    assert out["status"] == "ready"


def test_members_post_work_for_each_other(world):
    def coder(w, prompt):
        r = honest_coder(w, prompt)
        if "Mention the empty-input case" not in prompt:
            r["new_tasks"] = [{"kind": "text", "title": "Mention the empty-input case in the PR body", "detail": "the fix changes it"}]
        return r
    seen = []

    def writer(w, prompt):
        seen.append(prompt)
        return honest_writer(w, prompt)
    install(world, coder=coder, writer=writer, delay=0.05)
    swarm.rescue("chg-1")
    t = {t["title"]: t for t in swarm.runs("chg-1")[0]["tasks"]}
    assert t["Mention the empty-input case in the PR body"]["created_by"] == "coder"
    assert t["Mention the empty-input case in the PR body"]["status"] == "verified"
    assert any("Mention the empty-input case" in p for p in seen)


def test_second_wave_takes_new_panel_fixes(world):
    panels = iter([
        {"verdict": "revise", "score": 7, "required_fixes": ["[correctness] handle negative numbers"], "slop_findings": []},
        {"verdict": "approve", "score": 8, "required_fixes": [], "slop_findings": []}])

    def panel(*a, **k):
        world.calls["panel"] += 1
        return next(panels), 0.3

    def triage(prompt):
        if "handle negative numbers" in prompt:
            assert "Already on the board" in prompt
            return {"tasks": [{"kind": "code", "title": "Handle negative numbers", "detail": "d", "files": ["adder.py"], "sources": ["R1"]}],
                    "dropped": [], "hopeless": ""}
        return default_triage(prompt)

    def coder(w, prompt):
        if "Handle negative numbers" in prompt:
            (w.d / "adder.py").write_text((w.d / "adder.py").read_text() + "\n\ndef neg(x):\n    return -x\n")
            w.run("commit", "-qam", "negatives")
            return {"results": [{"task_id": i, "status": "done", "note": "ok"} for i in open_ids(prompt, "code")], "new_tasks": [], "tests": [], "summary": ""}
        return honest_coder(w, prompt)
    install(world, triage=triage, coder=coder, panel=panel)
    out = swarm.rescue("chg-1")
    assert out["status"] == "ready" and world.calls["panel"] == 2 and world.calls["triage"] == 2
    assert swarm.runs("chg-1")[0]["waves"] == 2


def test_no_second_panel_when_only_human_steps_remain(world):
    def panel(*a, **k):
        world.calls["panel"] += 1
        return {"verdict": "revise", "score": 7, "required_fixes": ["[correctness] run the CUDA suite"], "slop_findings": []}, 0.3

    def triage(prompt):
        if "run the CUDA suite" in prompt and "Already on the board" in prompt:
            return {"tasks": [], "dropped": [{"source": "R1", "reason": "already a human task"}], "hopeless": ""}
        return default_triage(prompt)
    install(world, triage=triage, panel=panel)
    out = swarm.rescue("chg-1")
    c = change(world)
    assert out["status"] == "needs_work" and world.calls["panel"] == 1
    assert "only you can do: Run the CUDA suite" in c["status_note"]


def test_hopeless_change_spends_nothing_more(world):
    install(world, triage=lambda p: {"tasks": [], "dropped": [], "hopeless": "the issue was fixed upstream last week"})
    out = swarm.rescue("chg-1")
    assert out["outcome"] == "hopeless" and world.calls["coder"] == 0 and world.calls["panel"] == 0
    assert "fixed upstream" in change(world)["status_note"]


def test_budget_stops_new_turns(world, monkeypatch):
    orig = config.setting
    monkeypatch.setattr(config, "setting", lambda n: {"SWARM_BUDGET_USD": 1.35, "SWARM_GATE_RESERVE_USD": 1.2}.get(n, orig(n)))

    def pricey_triage(prompt):
        return default_triage(prompt)
    install(world, triage=pricey_triage)
    out = swarm.rescue("chg-1")
    # triage (0.1) + one round of members (0.1 each) leaves less than the budget minus the panel reserve
    assert world.calls["coder"] <= 1 and out["cost"] <= 1.35 + 0.5


def test_triage_failure_falls_back_to_one_task_per_finding(world):
    install(world, triage=lambda p: None)
    swarm.rescue("chg-1")
    tasks = swarm.runs("chg-1")[0]["tasks"]
    assert len(tasks) >= 3 and all(t["created_by"] == "engine" for t in tasks)


@pytest.mark.parametrize("patch,why", [
    ({"status": "ready"}, "not needs_work"), ({"diff_stats": json.dumps({"total": 3})}, "too small"),
    ({"review_verdict": "reject"}, "rejected"), ({"repo": "stepm01/LogWhisperer"}, "never-touch")])
def test_rescuable_refusals(world, patch, why):
    install(world)
    world.db.update("changes", "id", "chg-1", patch)
    with pytest.raises(RuntimeError, match=why):
        swarm.rescue("chg-1")
    assert world.calls["triage"] == 0


def test_board_dedupes_and_caps(engine_db):
    swarm._ready_for = None
    swarm._init()
    b = swarm.Board("r", max_tasks=3)
    assert b.add("code", "Fix the thing", "d")
    assert b.add("code", "fix  the THING!", "d") is None
    assert b.add("bogus-kind", "Other", "d") and b.tasks[max(b.tasks)]["kind"] == "code"
    assert b.add("human", "Sign the CLA") and b.tasks[max(b.tasks)]["status"] == "human"
    assert b.add("code", "One too many") is None
    tid = min(b.tasks)
    b.reopen(tid, "no", 2)
    assert b.tasks[tid]["status"] == "open"
    b.reopen(tid, "no", 2)
    assert b.tasks[tid]["status"] == "stuck"


def test_threads_never_touch_git_writes(world, monkeypatch):
    """Only the main thread integrates: every git commit/reset the engine itself runs happens there."""
    from osc import contributor
    main = threading.main_thread()
    real = contributor._git

    def guard(path, *args, **kw):
        if args and args[0] in ("commit", "reset", "checkout", "add"):
            assert threading.current_thread() is main, args
        return real(path, *args, **kw)
    monkeypatch.setattr(contributor, "_git", guard)
    install(world, delay=0.05)
    assert swarm.rescue("chg-1")["status"] == "ready"


def test_check_only_task_goes_to_the_checker_not_back_to_the_coder(world, monkeypatch):
    orig = config.setting
    monkeypatch.setattr(config, "setting", lambda n: 1 if n == "SWARM_CLAIM_SIZE" else orig(n))   # one task per turn

    def triage(prompt):
        t = default_triage(prompt)
        t["tasks"].append({"kind": "code", "title": "Run the formatter on adder.py", "detail": "nothing may change", "sources": ["L1"]})
        return t
    seen = []

    def coder(w, prompt):
        r = honest_coder(w, prompt) if "narrate" in (w.d / "adder.py").read_text() else {
            "results": [{"task_id": i, "status": "done", "note": "ran black --check adder.py: 1 file would be left unchanged"}
                        for i in open_ids(prompt, "code")], "new_tasks": [], "tests": [], "summary": ""}
        return r

    def checker(w, prompt):
        seen.append(prompt)
        return approving_checker(w, prompt)
    install(world, triage=triage, coder=coder, checker=checker)
    swarm.rescue("chg-1")
    t = {t["title"]: t for t in swarm.runs("chg-1")[0]["tasks"]}["Run the formatter on adder.py"]
    assert t["status"] == "verified"
    assert any("no commit; ran black --check" in p for p in seen)


def test_writer_sees_the_pr_text_lint_findings(world):
    seen = []

    def writer(w, prompt):
        seen.append(prompt)
        return honest_writer(w, prompt)
    install(world, writer=writer)
    swarm.rescue("chg-1")
    assert "unverified-claim: benchmark claim" in seen[0]
