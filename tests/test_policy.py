"""Governance layer 3: the policy checkpoint (osc/policy.py) and its wiring."""
import ast
import re
import time
from pathlib import Path

import pytest

from osc import config, policy

OSC = Path(policy.__file__).parent


@pytest.fixture
def pol(engine_db, tmp_path, monkeypatch):
    from osc import pause
    monkeypatch.setattr(pause, "FLAG", tmp_path / "paused.json")
    monkeypatch.setattr(config, "SETTINGS_PATH", tmp_path / "settings.json")
    policy._ready_for = None
    return policy


def setting(monkeypatch, **kw):
    orig = config.setting
    monkeypatch.setattr(config, "setting", lambda n: kw[n] if n in kw else orig(n))


# ---------------------------------------------------------------- classification
@pytest.mark.parametrize("argv,action", [
    (["gh", "api", "-X", "POST", "repos/o/r/pulls", "--input", "-", "-q", ".html_url"], "open_pr"),
    (["gh", "api", "-X", "POST", "repos/github/advisory-database/pulls", "-f", "title=x"], "advisory_pr"),
    (["gh", "api", "-X", "POST", "repos/o/r/issues/5/comments", "-f", "body=hi", "-q", ".html_url"], "reply_comment"),
    (["gh", "api", "-X", "POST", "repos/o/r/pulls/5/comments/123/replies", "-f", "body=hi"], "reply_comment"),
    (["gh", "api", "-X", "PATCH", "repos/o/r/pulls/5", "-f", "body=new"], "edit_pr"),
    (["gh", "api", "-X", "PATCH", "repos/o/r/pulls/5", "-f", "state=closed", "-q", ".state"], "close_pr"),
    (["gh", "api", "-X", "POST", "repos/o/r/pulls/5/requested_reviewers", "-f", "reviewers[]=x"], "request_review"),
    (["gh", "api", "-X", "POST", "repos/o/r/security-advisories/reports", "--input", "-"], "security_report"),
    (["gh", "api", "-X", "POST", "repos/github/advisory-database/forks"], "fork"),
    (["gh", "api", "-X", "POST", "repos/me/advisory-database/merge-upstream", "-f", "branch=main"], "fork_sync"),
    (["gh", "api", "-X", "PUT", "repos/me/advisory-database/contents/a/b.json", "-f", "message=x"], "fork_sync"),
    (["gh", "api", "repos/o/r/issues/5/comments", "-f", "body=hi"], "reply_comment"),           # -f implies POST
    (["gh", "api", "graphql", "-f", "query=mutation($id: ID!) { addDiscussionComment(input: {}) { comment { url } } }"], "discussion_comment"),
    (["gh", "api", "graphql", "-f", "query=mutation { addStar(input: {}) { clientMutationId } }"], "github_write"),
    (["gh", "pr", "create", "--fill"], "open_pr"),
    (["gh", "pr", "comment", "5", "-b", "x"], "reply_comment"),
    (["gh", "repo", "fork", "o/r", "--clone=false"], "fork"),
    (["git", "push", "origin", "HEAD"], "github_write"),
    (["git", "-c", "credential.helper=x", "push", "-q", "origin", "HEAD:main"], "github_write"),
    # reads
    (["gh", "api", "user", "-q", ".login"], None),
    (["gh", "api", "-X", "GET", "search/issues", "-f", "q=author:me", "-q", ".total_count"], None),
    (["gh", "api", "graphql", "-f", "query={ viewer { login } }"], None),
    (["gh", "api", "repos/o/r/pulls?head=me:b&state=all", "-q", ".[0].html_url"], None),
    (["gh", "pr", "list", "--repo", "o/r"], None),
    (["gh", "issue", "view", "5", "--repo", "o/r"], None),
    (["git", "fetch", "origin"], None),
    (["git", "-c", "x=push", "log"], None),
])
def test_classify(argv, action):
    assert policy.classify(argv) == action


def test_repo_of():
    assert policy.repo_of(["api", "-X", "POST", "repos/o/r/issues/1/comments"]) == "o/r"
    assert policy.repo_of(["pr", "list", "--repo", "a/b"]) == "a/b"
    assert policy.repo_of(["api", "user"]) is None


# ---------------------------------------------------------------- the rules
def test_allowed_and_recorded(pol):
    d = pol.require("reply_comment", "google/fakelib")
    assert d and d.action == "reply_comment"
    pol.record(d, "google/fakelib", ok=True)
    assert pol.count_today("reply_comment") == 1 and pol.count_today("reply_comment", "GOOGLE/fakelib") == 1


def test_pause_blocks_every_outward_action(pol, tmp_path):
    (tmp_path / "paused.json").write_text('{"since": 1, "until": null}')
    for a in pol.ACTIONS:
        assert not pol.check(a, "google/x")
    with pytest.raises(pol.PolicyDenied, match="paused"):
        pol.require("open_pr", "google/x")


def test_freeze_blocks_outward_but_not_agents(pol, monkeypatch):
    setting(monkeypatch, POLICY_FREEZE=True)
    assert "frozen" in pol.check("open_pr", "google/x").reason
    assert pol.agent_gate("build")


def test_never_touch_list_wins_even_for_own_repo_actions(pol):
    for a in ("open_pr", "reply_comment", "respond_push", "maintain_push"):
        d = pol.check(a, "stepm01/LogWhisperer")
        assert not d and "never-touch" in d.reason, a


def test_famous_gate_only_for_first_contact(pol):
    assert not pol.check("open_pr", "nobody/tiny-project")
    assert not pol.check("discussion_comment", "nobody/tiny-project")
    assert not pol.check("security_report", "nobody/tiny-project")
    assert pol.check("reply_comment", "nobody/tiny-project")       # keep answering on PRs opened before the gate
    assert pol.check("respond_push", "nobody/tiny-project")
    assert pol.check("maintain_push", "stanleys12/skilljail")
    assert pol.check("open_pr", "google/anything")


def test_daily_cap_and_per_repo_cap(pol, monkeypatch):
    setting(monkeypatch, POLICY_DAILY_CAPS={"reply_comment": 3}, POLICY_REPO_DAILY_CAPS={"reply_comment": 2})
    for _ in range(2):
        pol.record("reply_comment", "google/a")
    d = pol.check("reply_comment", "google/a")
    assert not d and "per-repo daily cap reached: 2/2" in d.reason
    assert pol.check("reply_comment", "google/b")
    pol.record("reply_comment", "google/b")
    d = pol.check("reply_comment", "google/c")
    assert not d and "daily cap reached: 3/3" in d.reason
    pol.record("reply_comment", "google/c", ok=False)                # failed attempts do not count
    assert pol.count_today("reply_comment") == 3


def test_open_pr_cap_is_the_users_daily_target(pol, monkeypatch):
    setting(monkeypatch, DAILY_TARGET_PRS=2)
    pol.record("open_pr", "google/a"); pol.record("open_pr", "google/b")
    assert "2/2" in pol.check("open_pr", "google/c").reason


def test_refusals_are_logged(pol):
    with pytest.raises(pol.PolicyDenied):
        pol.require("open_pr", "nobody/tiny")
    st = pol.status()
    assert st["denied"][0]["name"] == "open_pr" and "famous" in st["denied"][0]["note"]


def test_unknown_action_is_refused(pol):
    assert not pol.check("tweet", None)


def test_gate_cmd_turns_refusal_into_a_failed_call(pol):
    d, refused = pol.gate_cmd(["gh", "api", "-X", "POST", "repos/nobody/tiny/pulls"])
    assert d is None and refused.startswith("refused by policy:")
    d, refused = pol.gate_cmd(["gh", "api", "user"])
    assert d is None and refused == ""                               # reads pass untouched


@pytest.mark.parametrize("modname", ["responder", "opener", "backoff", "advisory", "daily", "badges", "discuss", "disclose", "vulnscan", "today"])
def test_gh_helpers_refuse_without_calling_github(pol, monkeypatch, modname):
    import importlib
    from osc import responder
    mod = importlib.import_module(f"osc.{modname}")
    for m in {mod, responder}:
        if hasattr(m, "subprocess"):
            monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: pytest.fail("gh must not run"))
    rc, out = mod._gh("api", "-X", "POST", "repos/nobody/tiny/pulls", "-f", "title=x")   # a first-contact PR on a non-famous repo
    assert rc == 1 and "refused by policy" in out and "famous" in out


def test_responder_helper_records_allowed_writes(pol, monkeypatch):
    from osc import responder

    class R:
        returncode, stdout, stderr = 0, "https://github.com/google/x/pull/1#c", ""
    monkeypatch.setattr(responder.subprocess, "run", lambda *a, **k: R())
    rc, _ = responder._gh("api", "-X", "POST", "repos/google/x/issues/1/comments", "-f", "body=thanks")
    assert rc == 0 and pol.count_today("reply_comment", "google/x") == 1
    rc, _ = responder._gh("api", "repos/google/x/pulls/1")           # a read is not recorded
    assert pol.count_today("reply_comment") == 1


def test_discussion_post_carries_the_repo(pol, monkeypatch):
    from osc import discuss, responder
    seen = {}

    def fake_run(argv, **k):
        seen["argv"] = argv

        class R:
            returncode, stderr = 0, ""
            stdout = '{"data": {"addDiscussionComment": {"comment": {"url": "u"}}}}'
        return R()
    monkeypatch.setattr(responder.subprocess, "run", fake_run)
    d = {"id": "D1", "repository": {"nameWithOwner": "nobody/tiny"}}
    with pytest.raises(RuntimeError, match="refused by policy"):
        discuss.post(d, "an answer")                                   # not a famous repo -> refused, nothing sent
    assert "argv" not in seen
    d["repository"]["nameWithOwner"] = "google/x"
    assert discuss.post(d, "an answer") == "u"
    assert pol.count_today("discussion_comment", "google/x") == 1


# ---------------------------------------------------------------- agent gate
def test_engine_wide_spend_cap(pol, monkeypatch):
    setting(monkeypatch, ENGINE_DAILY_USD=10.0)
    pol.record_agent("build", "google/x", True, 6.0)
    assert pol.agent_gate("scout")
    pol.record_agent("review", "google/x", True, 4.5)
    g = pol.agent_gate("scout")
    assert not g and "$10.50 of $10" in g.reason


def test_circuit_breaker_opens_and_closes(pol, monkeypatch):
    setting(monkeypatch, BREAKER_FAILS=3, BREAKER_COOLDOWN_H=1.0)
    for _ in range(2):
        pol.record_agent("vulnscan", None, False, 0.1, "API overloaded")
    assert pol.agent_gate("vulnscan")
    pol.record_agent("vulnscan", None, False, 0.1, "API overloaded")
    g = pol.agent_gate("vulnscan")
    assert not g and "failed 3 times in a row" in g.reason and "API overloaded" in g.reason
    assert pol.agent_gate("build")                                     # other stages unaffected
    assert pol.status()["breakers"][0]["stage"] == "vulnscan"
    real = time.time
    monkeypatch.setattr(policy.time, "time", lambda: real() + 3601)
    assert pol.agent_gate("vulnscan")                                  # cooldown over: one more try allowed
    monkeypatch.setattr(policy.time, "time", real)
    pol.record_agent("vulnscan", None, True, 0.1)
    assert pol.agent_gate("vulnscan")


def test_run_claude_obeys_the_agent_gate(pol, monkeypatch, tmp_path):
    from osc import claude_runner
    setting(monkeypatch, ENGINE_DAILY_USD=1.0)
    pol.record_agent("build", None, True, 2.0)
    monkeypatch.setattr(claude_runner.config, "claude_binary", lambda: "claude")
    monkeypatch.setattr(claude_runner.config, "github_token", lambda: "t")
    monkeypatch.setattr(claude_runner.subprocess, "Popen", lambda *a, **k: pytest.fail("must not start claude"))
    r = claude_runner.run_claude("hello", tmp_path, model="haiku", max_turns=1, stage="scout", repo=None)
    assert not r.ok and "spend cap" in r.error


# ---------------------------------------------------------------- plan approval
OPP = {"id": "opp-1", "kind": "bug", "confidence": 0.5, "accept_likelihood": 0.9}


def test_plan_modes(pol, monkeypatch):
    setting(monkeypatch, PLAN_APPROVAL="off")
    assert pol.plan_gate(OPP) == ("build", "")
    setting(monkeypatch, PLAN_APPROVAL="risky", PLAN_AUTO_MIN_CONFIDENCE=0.7, PLAN_AUTO_MIN_ACCEPT=0.55, PLAN_APPROVAL_KINDS=["feature"])
    g, why = pol.plan_gate(OPP)
    assert g == "await" and "confidence 0.50 < 0.7" in why
    assert pol.plan_gate({**OPP, "confidence": 0.9})[0] == "build"
    assert "always needs approval" in pol.plan_gate({**OPP, "confidence": 0.9, "kind": "feature"})[1]
    setting(monkeypatch, PLAN_APPROVAL="all")
    assert pol.plan_gate({**OPP, "confidence": 1})[0] == "await"


def test_build_waits_for_approval_then_builds(pol, monkeypatch, engine_db, git_repo, tmp_path):
    from osc import contributor
    d, run = git_repo
    setting(monkeypatch, PLAN_APPROVAL="all")
    engine_db.upsert("repos", {"full_name": "google/fakelib", "stars": 5000, "raw": {"default_branch": "main"}}, "full_name")
    engine_db.upsert("opportunities", {"id": "opp-1", "repo": "google/fakelib", "kind": "bug", "title": "t", "summary": "s",
                                       "approach": "a", "status": "proposed", "confidence": 0.9, "accept_likelihood": 0.9}, "id")
    monkeypatch.setattr(contributor, "ensure_clone", lambda *a, **k: pytest.fail("must not clone before approval"))
    ch = contributor.build_opportunity("opp-1")
    assert ch["id"] is None and ch["status"] == "awaiting_approval"
    assert engine_db.row("SELECT status FROM opportunities WHERE id='opp-1'")["status"] == "awaiting_approval"
    assert [o["id"] for o in pol.status()["awaiting"]] == ["opp-1"]
    pol.decide_plan("opp-1", "reject")
    assert contributor.build_opportunity("opp-1")["status"] == "rejected"
    pol.decide_plan("opp-1", "approve")
    assert engine_db.row("SELECT status FROM opportunities WHERE id='opp-1'")["status"] == "proposed"
    called = {}
    monkeypatch.setattr(contributor, "ensure_clone", lambda *a, **k: called.setdefault("clone", d))
    monkeypatch.setattr(contributor, "osc_dir", lambda full: tmp_path / "out")
    monkeypatch.setattr(contributor, "run_builder", lambda *a, **k: ({"completed": False, "abandon_reason": "test stop"}, 0.0))
    contributor.build_opportunity("opp-1")
    assert called["clone"] == d                                         # approved -> it really builds


def test_governance_api(pol, monkeypatch, engine_db):
    from fastapi.testclient import TestClient
    from osc import server
    monkeypatch.setattr(server, "enqueue", lambda kind, target, params: 42)
    engine_db.upsert("opportunities", {"id": "opp-9", "repo": "google/x", "title": "t", "status": "awaiting_approval"}, "id")
    c = TestClient(server.app)
    g = c.get("/api/governance").json()
    assert {"spend_today", "spend_cap", "actions", "denied", "breakers", "awaiting", "harness_blocks", "plan_mode"} <= set(g)
    assert g["awaiting"][0]["id"] == "opp-9"
    r = c.post("/api/governance/plans/opp-9", json={"decision": "approve"}).json()
    assert r["job"] == 42 and engine_db.row("SELECT status FROM opportunities WHERE id='opp-9'")["status"] == "queued"
    assert c.post("/api/governance/plans/nope", json={"decision": "approve"}).status_code == 404
    assert c.post("/api/governance/plans/opp-9", json={"decision": "maybe"}).status_code == 400
    assert c.post("/api/governance/settings", json={"PLAN_APPROVAL": "sometimes"}).status_code == 400
    assert c.post("/api/governance/settings", json={"PLAN_APPROVAL": "risky", "POLICY_FREEZE": True}).status_code == 200
    assert config._load_settings_file()["PLAN_APPROVAL"] == "risky" and config._load_settings_file()["POLICY_FREEZE"] is True


# ---------------------------------------------------------------- nothing bypasses the checkpoint
WRITE_HINTS = ('"-X", "POST"', '"-X", "PATCH"', '"-X", "PUT"', '"-X", "DELETE"', '"push"', "addDiscussionComment",
               '"repo", "fork"', '"pr", "create"', '"pr", "comment"', '"issue", "comment"')


def test_every_github_write_in_the_engine_goes_through_policy():
    """Static scan: any function in osc/ whose source contains a GitHub write must call policy (directly, or through a
    module _gh helper that does). A new stage that writes to GitHub without the checkpoint fails this test."""
    missing = []
    for f in sorted(OSC.glob("*.py")):
        if f.name in ("policy.py", "harness.py"):
            continue
        src = f.read_text()
        tree = ast.parse(src)
        helpers = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_gh"
                   and "policy.gate_cmd" in ast.get_source_segment(src, n)}
        imported_gh = "_gh as _gh_raw" in src and "from .responder import" in src
        for n in ast.walk(tree):
            if not isinstance(n, ast.FunctionDef) or n.name == "_gh":
                continue
            seg = ast.get_source_segment(src, n) or ""
            if not any(h in seg for h in WRITE_HINTS):
                continue
            direct_subprocess = "subprocess.run(" in seg or "_sh(" in seg or "_run(" in seg
            through_helper = "_gh(" in seg and (helpers or imported_gh)
            if "policy." in seg or (through_helper and not direct_subprocess):
                continue
            if through_helper and direct_subprocess and "policy." not in seg:
                # mixed: the helper covers its calls, but a direct subprocess write would not be
                pass
            missing.append(f"{f.name}:{n.lineno} {n.name}")
    assert not missing, "GitHub writes that bypass osc/policy.py: " + ", ".join(missing)


def test_every_gh_helper_is_wrapped():
    """Any function, whatever its name, that runs gh with caller-supplied arguments must go through the checkpoint."""
    unwrapped = []
    for f in sorted(OSC.glob("*.py")):
        src = f.read_text()
        for n in ast.walk(ast.parse(src)):
            if isinstance(n, ast.FunctionDef):
                seg = ast.get_source_segment(src, n)
                if re.search(r'subprocess\.run\(\["gh", \*\w+\]', seg) and "policy.gate_cmd" not in seg:
                    unwrapped.append(f"{f.name}:{n.lineno} {n.name}")
    assert not unwrapped, "gh helpers without the policy checkpoint: " + ", ".join(unwrapped)
