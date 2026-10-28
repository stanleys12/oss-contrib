"""Discussions answers, toward the Galaxy Brain achievement (user goal 2026-10-04).

Finds unanswered Q&A discussions in repos we already contribute to (open or merged PRs), picks the ones a
careful reader of the code can answer, and has an agent research and draft the answer in the clone. A
second pass checks every claim. Drafts land in data/discuss_state.json and on the dashboard.

Posting is off unless DISCUSS_AUTO_POST is true. Only an asker or a maintainer can mark an answer as
accepted, so the useful lever is answering questions whose asker is still around, in repos whose
maintainers mark answers.

  python -m osc.discuss --dry     # list candidates, spend nothing
  python -m osc.discuss           # draft (and post, if DISCUSS_AUTO_POST) up to DISCUSS_PER_RUN answers
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback

from . import config, db, log
from .analyzer import ensure_clone, workspace_path
from .claude_runner import extract_json, run_claude
from .daily import PROJECT
from .opener import _strip_dashes
from .responder import _clip, _epoch, _gh as _gh_raw


def _gh(*args: str, **kw) -> tuple[int, str]:
    """responder._gh, but a hung gh call becomes a normal failure (rc 124) instead of crashing the run (10-16)."""
    import subprocess
    try:
        return _gh_raw(*args, **kw)
    except subprocess.TimeoutExpired:
        return 124, "gh timed out"

STAGE = "discuss"
STATE_F = PROJECT / "data" / "discuss_state.json"
LOCK = PROJECT / "data" / "discuss.lock"

SEARCH = """query($q: String!, $after: String) { search(query: $q, type: DISCUSSION, first: 50, after: $after) { pageInfo { hasNextPage endCursor } nodes { ... on Discussion {
  id number title url body createdAt updatedAt isAnswered locked author { login } authorAssociation
  category { name isAnswerable } repository { nameWithOwner stargazerCount isArchived diskUsage defaultBranchRef { target { oid } } }
  comments(first: 20) { totalCount nodes { author { login } authorAssociation createdAt body isAnswer } }
} } } }"""

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "boolean"},
        "reason": {"type": "string", "description": "Why you answered or skipped."},
        "body": {"type": "string"},
        "claims": {"type": "array", "items": {"type": "string"}},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
    "required": ["answer", "reason"],
}

CHECK_SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}, "problems": {"type": "array", "items": {"type": "string"}}},
    "required": ["ok", "problems"],
}

CHECK_PROMPT = """You are checking a drafted answer to a GitHub Discussions question in `__REPO__` before it is posted under
someone's name. The repo is checked out here at the commit the answer links to. Be strict: a wrong answer in public is worse
than none.

Question: __TITLE__
__BODY__

Drafted answer:
__ANSWER__

Claims the author says they checked:
__CLAIMS__

Check that the answer actually answers the question, that every factual statement and every linked file and line is right
(open them), that nothing is invented, and that it reads like a plain, short human reply (no em or en dashes, no headings,
no bold, no filler phrases, no invented personal experience). Answer {"ok": true/false, "problems": [...]}."""


def _state() -> dict:
    try:
        st = json.loads(STATE_F.read_text())
    except Exception:
        st = {}
    st.setdefault("seen", {})
    st.setdefault("drafts", [])
    st.setdefault("ledger", {})
    return st


def _save(st: dict) -> None:
    st["drafts"] = st["drafts"][-200:]
    tmp = STATE_F.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(STATE_F)


def our_repos() -> list[str]:
    return [r["repo"] for r in db.rows("SELECT DISTINCT repo FROM changes WHERE status IN ('submitted','merged')")]


def pool() -> list[str]:
    """Repos whose Q&A we answer in: ones we contribute to, plus the best-ranked repos in our domains."""
    from .daily import DENY
    mine = our_repos()
    extra = [r["full_name"] for r in db.rows("SELECT full_name, raw FROM repos WHERE archived IS NOT 1 AND stars >= 1000 ORDER BY score DESC LIMIT ?",
                                             (int(config.setting("DISCUSS_EXTRA_REPOS")) * 2,))
             if r["full_name"] not in DENY and '"ai_prohibited": true' not in (r["raw"] or "")]
    from .backoff import repos as backed_off
    bo = backed_off()
    return [r for r in dict.fromkeys(mine + extra[:int(config.setting("DISCUSS_EXTRA_REPOS"))]) if r not in bo]


def accept_rate(repo: str, st: dict) -> float:
    """Share of answerable discussions that end with an accepted answer (cached a week). Askers in repos with
    a habit of marking answers are the ones who will mark ours."""
    c = st.setdefault("accept_rate", {}).get(repo)
    if c and time.time() - c["ts"] < 7 * 86400:
        return c["rate"]
    n = {}
    for k in ("answered", "unanswered"):
        rc, raw = _gh("api", "graphql", "-f", "query=query($q: String!) { search(query: $q, type: DISCUSSION, first: 1) { discussionCount } }",
                      "-f", f"q=repo:{repo} is:{k}")
        n[k] = json.loads(raw)["data"]["search"]["discussionCount"] if rc == 0 else 0
    tot = n["answered"] + n["unanswered"]
    rate = round(n["answered"] / tot, 3) if tot >= 10 else 0.0
    st["accept_rate"][repo] = {"ts": time.time(), "rate": rate, "n": tot}
    return rate


def _search(q: str, pages: int = 1) -> list[dict]:
    """Discussion search, up to `pages` x 50 results; a slow GitHub answer gets a second try before the page is given up."""
    out, after = [], None
    for _ in range(pages):
        page = None
        for attempt in (1, 2):
            args = ["api", "graphql", "-f", f"query={SEARCH}", "-f", f"q={q}"] + (["-f", f"after={after}"] if after else [])
            rc, raw = _gh(*args)
            if rc == 0:
                try:
                    page = (json.loads(raw).get("data") or {}).get("search") or {}
                    break
                except Exception:
                    pass
            if attempt == 1:
                time.sleep(3)
        if page is None:
            log.warn(STAGE, f"discussion search failed: {raw[:160]}")
            break
        out += [d for d in page.get("nodes") or [] if d]
        pi = page.get("pageInfo") or {}
        if not pi.get("hasNextPage"):
            break
        after = pi.get("endCursor")
    return out


def candidates(me: str, st: dict) -> list[dict]:
    """Unanswered Q&A worth answering: from the repos we know (pool) and, since 10-14, from a GitHub-wide search for
    recent how-to questions in any well-starred repo. Both go through the same filters and the accept-rate floor."""
    from .daily import DENY
    from .backoff import repos as backed_off
    now = time.time()
    max_age = float(config.setting("DISCUSS_MAX_AGE_DAYS")) * 86400
    min_rate = float(config.setting("DISCUSS_MIN_ACCEPT_RATE"))
    min_stars = int(config.setting("DISCUSS_MIN_STARS"))
    max_repo_kb = int(config.setting("DISCUSS_MAX_REPO_MB")) * 1024
    skip_repos = set(DENY) | set(backed_off())
    mine = set(our_repos())
    out, seen_urls = [], set()

    def consider(d: dict, wide: bool) -> None:
        if d.get("locked") or d.get("isAnswered") or not (d.get("category") or {}).get("isAnswerable"):
            return
        if d["url"] in st["seen"] or d["url"] in seen_urls or (d.get("author") or {}).get("login") == me:
            return
        repo = d["repository"]["nameWithOwner"]
        if repo in skip_repos or d["repository"].get("isArchived"):
            return
        if wide and int(d["repository"].get("stargazerCount") or 0) < min_stars:
            return
        if int(d["repository"].get("diskUsage") or 0) > max_repo_kb and not workspace_path(repo).exists():
            return                          # answering needs a clone; a multi-GB fetch is not worth one comment
        if len((d.get("body") or "").strip()) < 60:
            return                          # a title alone is never enough to answer from the code
        age = now - _epoch(d["createdAt"])
        if age > max_age or age < 3600:
            return
        cs = d["comments"]["nodes"]
        if any((c.get("author") or {}).get("login") == me for c in cs):
            return
        if any(c.get("authorAssociation") in ("MEMBER", "OWNER", "COLLABORATOR") for c in cs):
            return                          # a maintainer is already on it
        if d["comments"]["totalCount"] > 4:
            return
        asker = (d.get("author") or {}).get("login")
        if cs and (cs[-1].get("author") or {}).get("login") != asker:
            return                          # someone replied and the asker has not come back: probably answered
        rate = accept_rate(repo, st)
        if rate < min_rate:
            return                          # askers there rarely mark answers (our own repos included: agentscope-java was 0/12)
        asker_active = now - _epoch(d["updatedAt"]) < 3 * 86400
        d["_score"] = (4 * rate + (2 if asker_active else 0) + (1.5 if age < 4 * 86400 else 0)
                       + (1 if d["comments"]["totalCount"] == 0 else 0) + (0.5 if repo in mine else 0) - age / max_age)
        d["_source"] = "wide" if wide else "pool"
        seen_urls.add(d["url"])
        out.append(d)

    repos = pool()
    for i in range(0, len(repos), 6):          # the search query has a length limit
        for d in _search(" ".join(f"repo:{r}" for r in repos[i:i + 6]) + " is:unanswered is:open"):
            consider(d, wide=False)
    since = time.strftime("%Y-%m-%d", time.localtime(now - min(max_age, 7 * 86400)))
    for phrase in config.setting("DISCUSS_WIDE_QUERIES") or []:
        for d in _search(f'"{phrase}" is:unanswered is:open created:>={since} sort:created-desc', pages=int(config.setting("DISCUSS_WIDE_PAGES"))):
            consider(d, wide=True)
    log.info(STAGE, f"{len(out)} candidate question(s): {sum(1 for d in out if d['_source'] == 'pool')} from known repos, "
                    f"{sum(1 for d in out if d['_source'] == 'wide')} from the wide search")
    return sorted(out, key=lambda d: -d["_score"])


TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {"verdicts": {"type": "array", "items": {"type": "object", "properties": {
        "n": {"type": "integer"},
        "kind": {"type": "string", "enum": ["howto", "bug_report", "feature_request", "maintainer_decision", "hardware_or_env",
                                            "too_vague", "not_a_question", "opinion"]},
        "answerable_from_code": {"type": "boolean"},
        "why": {"type": "string"}}, "required": ["n", "kind", "answerable_from_code"]}}},
    "required": ["verdicts"],
}

TRIAGE_PROMPT = """You are sorting GitHub Discussions questions before anyone spends time on them. You do not have the code; a colleague
who DOES have the full source checkout and docs will answer the ones you keep. For each question decide what kind it is, and
whether that colleague could answer it with confidence from the code and docs alone, without hardware, accounts, private
data, or knowing the maintainers' plans. "howto" = the asker wants to know how the software works or how to do something
with it (usage, configuration, API, behaviour, where something lives). Bug reports, feature requests, "will you support X",
release/roadmap questions, hardware/performance tuning, "it broke after I upgraded" with no details, showcases and opinion
polls are NOT howto. When in doubt between howto and bug_report, pick howto if the asker is asking how to achieve a result
rather than reporting that the software is wrong. Do not use any tools. Reply with JSON only.

__ITEMS__"""


def triage(cands: list[dict], st: dict) -> tuple[list[dict], float]:
    """Cheap no-tools pass (user 10-14: aim for 10 answers a day): drop what the full agent would decline anyway, before
    any repo gets cloned. 33 drafts on the first wide run produced 1 answer; 24 of the 33 were obviously not how-to questions."""
    kept, cost = [], 0.0
    tri = st.setdefault("triaged", {})
    todo = [d for d in cands if d["url"] not in tri]
    kept += [d for d in cands if tri.get(d["url"]) == "howto"]
    for i in range(0, len(todo), 12):
        batch = todo[i:i + 12]
        items = "\n\n".join(f"### {k + 1}. [{d['repository']['nameWithOwner']}] {d['title']}\n{_clip(d.get('body') or '', 1200)}" for k, d in enumerate(batch))
        res = run_claude(TRIAGE_PROMPT.replace("__ITEMS__", items), PROJECT, model=config.setting("DISCUSS_TRIAGE_MODEL"), max_turns=3,
                         stage="discuss-triage", repo=None, json_schema=TRIAGE_SCHEMA, max_budget_usd=0.3, timeout_s=300,
                         disallowed_tools=["Bash", "Read", "Grep", "Glob", "LS", "Edit", "Write", "WebFetch", "WebSearch", "Task", "NotebookEdit"])
        cost += res.cost_usd
        v = res.structured if isinstance(res.structured, dict) else extract_json(res.text)
        verdicts = {int(x.get("n", 0)): x for x in ((v or {}).get("verdicts") or []) if isinstance(x, dict)}
        for k, d in enumerate(batch):
            x = verdicts.get(k + 1)
            if not x:                   # no verdict: let the full agent decide, as before
                kept.append(d)
                continue
            # keep every howto: the full agent (with the code) is the judge of answerability, and a decline there costs ~$0.10.
            # Triage's job is only to drop what no amount of code reading can answer.
            ok = x.get("kind") == "howto"
            tri[d["url"]] = "howto" if ok else f"{x.get('kind')}: {str(x.get('why', ''))[:120]}"
            if ok:
                kept.append(d)
            else:
                st["seen"][d["url"]] = time.time()
    if len(tri) > 3000:                 # keep the state file small
        for u in list(tri)[:-2000]:
            tri.pop(u, None)
    log.info(STAGE, f"triage kept {len(kept)} of {len(cands)} candidate(s) (${cost:.2f})")
    return sorted(kept, key=lambda d: -d["_score"]), cost


def _comments_text(d: dict) -> str:
    cs = d["comments"]["nodes"]
    if not cs:
        return "(none)"
    return "\n\n".join(f"{(c.get('author') or {}).get('login')} ({c.get('authorAssociation')}): {_clip(c.get('body'), 2500)}" for c in cs)


def draft(d: dict) -> tuple[dict, float]:
    repo = d["repository"]["nameWithOwner"]
    path = ensure_clone(repo)
    sha = (d["repository"].get("defaultBranchRef") or {}).get("target", {}).get("oid") or "HEAD"
    p = (config.PROMPTS_DIR / "discuss.md").read_text()
    for k, v in {"__REPO__": repo, "__TITLE__": d["title"], "__URL__": d["url"], "__WHEN__": d["createdAt"][:10],
                 "__AUTHOR__": (d.get("author") or {}).get("login") or "someone", "__BODY__": _clip(d.get("body"), 8000),
                 "__COMMENTS__": _comments_text(d), "__SHA__": sha}.items():
        p = p.replace(k, v)
    res = run_claude(p, path, model=config.setting("DISCUSS_MODEL"), max_turns=80, stage=STAGE, repo=repo, json_schema=ANSWER_SCHEMA,
                     max_budget_usd=float(config.setting("DISCUSS_BUDGET_USD")), timeout_s=2400,
                     allowed_tools=["Read", "Grep", "Glob", "LS", "Bash(git log:*)", "Bash(git show:*)", "Bash(git grep:*)", "Bash(git blame:*)",
                                    "Bash(gh issue view:*)", "Bash(gh pr view:*)", "Bash(gh search:*)", "Bash(python:*)", "Bash(python3:*)",
                                    "Bash(uv:*)", "Bash(.venv/bin/*)", "Bash(cat:*)", "Bash(ls:*)", "Bash(grep:*)", "Bash(rg:*)"])
    a = res.structured if isinstance(res.structured, dict) else extract_json(res.text)
    if not isinstance(a, dict):
        a = {"answer": False, "reason": f"no answer from agent: {res.error[:200]}"}
    cost = res.cost_usd
    if a.get("answer") and a.get("body"):
        cp = CHECK_PROMPT
        for k, v in {"__REPO__": repo, "__TITLE__": d["title"], "__BODY__": _clip(d.get("body"), 6000), "__ANSWER__": a["body"],
                     "__CLAIMS__": "\n".join(f"- {c}" for c in a.get("claims") or []) or "(none)"}.items():
            cp = cp.replace(k, v)
        chk = run_claude(cp, path, model=config.setting("REVIEWER_MODEL"), max_turns=40, stage="discuss-check", repo=repo, json_schema=CHECK_SCHEMA,
                         max_budget_usd=1.5, timeout_s=1200,
                         allowed_tools=["Read", "Grep", "Glob", "LS", "Bash(git log:*)", "Bash(git show:*)", "Bash(git grep:*)", "Bash(cat:*)", "Bash(grep:*)"])
        cost += chk.cost_usd
        v = chk.structured if isinstance(chk.structured, dict) else extract_json(chk.text) or {"ok": False, "problems": ["checker gave no verdict"]}
        a["check"] = v
        if not v.get("ok"):
            a["answer"] = False
            a["reason"] = "checker: " + "; ".join(v.get("problems") or [])[:400]
        a["body"] = _strip_dashes(a["body"]).strip()
    return a, cost


def post(d: dict, body: str, reply_to: str | None = None, disclose: bool = True) -> str:
    note = config.setting("DISCUSS_DISCLOSURE")
    if disclose and note and note not in body:
        body = body.rstrip() + "\n\n" + note
    if reply_to:
        q = 'mutation($id: ID!, $body: String!, $r: ID!) { addDiscussionComment(input: {discussionId: $id, body: $body, replyToId: $r}) { comment { url } } }'
        rc, out = _gh("api", "graphql", "-f", f"query={q}", "-f", f"id={d['id']}", "-f", f"body={body}", "-f", f"r={reply_to}")
        if rc != 0:
            raise RuntimeError(f"reply failed: {out[:200]}")
        return json.loads(out)["data"]["addDiscussionComment"]["comment"]["url"]
    q = 'mutation($id: ID!, $body: String!) { addDiscussionComment(input: {discussionId: $id, body: $body}) { comment { url } } }'
    rc, out = _gh("api", "graphql", "-f", f"query={q}", "-f", f"id={d['id']}", "-f", f"body={body}")
    if rc != 0:
        raise RuntimeError(f"post failed: {out[:200]}")
    return json.loads(out)["data"]["addDiscussionComment"]["comment"]["url"]


def accepted(me: str) -> list[str]:
    """Discussions where one of our comments was marked as the answer (Galaxy Brain counts these)."""
    rc, raw = _gh("api", "graphql", "-f", "query=query($q: String!) { search(query: $q, type: DISCUSSION, first: 50) { nodes { ... on Discussion { url answer { author { login } } } } } }",
                  "-f", f"q=commenter:{me} is:answered")
    if rc != 0:
        return []
    return [n["url"] for n in json.loads(raw)["data"]["search"]["nodes"] if n and ((n.get("answer") or {}).get("author") or {}).get("login") == me]


THREAD = """query($o: String!, $n: String!, $k: Int!) { repository(owner: $o, name: $n) { defaultBranchRef { target { oid } } discussion(number: $k) {
  id number title url body createdAt updatedAt isAnswered locked author { login } answer { author { login } }
  repository { nameWithOwner defaultBranchRef { target { oid } } } category { name isAnswerable }
  comments(first: 40) { totalCount nodes { id url author { login } authorAssociation createdAt body isAnswer upvoteCount
    replies(first: 30) { nodes { id author { login } createdAt body } } } }
} } }"""

# askers write in their own language (agentscope-java#3530 thanked us in Chinese and was missed)
THANKS = re.compile(r"\b(thanks?|thank you|thx|works?( now)?|worked|that did it|solved|fixed it|perfect|got it working|that helped|found the issue|gracias|merci|danke|obrigado)\b|感谢|谢谢|解决了|帮助|ありがとう|감사", re.I)
# "still" alone is not a complaint ("the filesystem was still using the old config" explained a fix on #3522); need a problem word with it
UNRESOLVED = re.compile(r"\?|\bbut\b|however|still (not|doesn|does not|fails?|failing|broken|getting|see|have|happens)|doesn.t|didn.t|\berror\b|not work", re.I)


def _thread(url: str) -> dict | None:
    owner, name, _, num = url.split("github.com/")[1].split("#")[0].split("/")[:4]
    rc, raw = _gh("api", "graphql", "-f", f"query={THREAD}", "-f", f"o={owner}", "-f", f"n={name}", "-F", f"k={int(num)}")
    return ((json.loads(raw).get("data") or {}).get("repository") or {}).get("discussion") if rc == 0 else None


def _track(rec: dict, d: dict, me: str) -> dict | None:
    """Record what happened to one posted answer (for the dashboard tracker) and return our comment node.
    outcome: accepted | answered_by:<login> | locked | open."""
    rec["checked"] = time.time()
    asker = (d.get("author") or {}).get("login")
    ours = next((c for c in d["comments"]["nodes"] if c["url"] == rec["posted"].split("?")[0] or (c.get("author") or {}).get("login") == me), None)
    if ours:
        rec["upvotes"] = int(ours.get("upvoteCount") or 0)
        replies = (ours.get("replies") or {}).get("nodes") or []
        rec["asker_replies"] = sum(1 for r in replies if (r.get("author") or {}).get("login") == asker)
        rec["asker_replies"] += sum(1 for c in d["comments"]["nodes"] if (c.get("author") or {}).get("login") == asker and c["createdAt"] > ours["createdAt"])
    ans_by = ((d.get("answer") or {}).get("author") or {}).get("login")
    if ans_by == me:
        if not rec.get("accepted"):
            rec["accepted"] = time.time()
            log.ok(STAGE, f"answer accepted: {rec['posted']}", repo=rec["repo"])
        rec["outcome"] = "accepted"
    elif d.get("isAnswered"):
        rec["outcome"] = f"answered_by:{ans_by or '?'}"
    elif d.get("locked"):
        rec["outcome"] = "locked"
    else:
        rec["outcome"] = "open"
    return ours


def refresh(me: str, st: dict) -> dict:
    """Dashboard refresh: re-check every posted answer (30 days), post nothing, spend nothing."""
    for rec in st["drafts"]:
        url = rec.get("posted") or ""
        if url.startswith("https://") and time.time() - rec["ts"] < 30 * 86400:
            d = _thread(url)
            if d:
                _track(rec, d, me)
    _save(st)
    return tracker(st)


def tracker(st: dict) -> dict:
    """What the top-of-dashboard strip shows: answers given, askers who came back, nudges, acceptances."""
    posted = [r for r in st.get("drafts", []) if str(r.get("posted", "")).startswith("https://")]
    t0 = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
    rows = [{"repo": r.get("repo"), "title": r.get("title"), "url": r["posted"], "ts": r["ts"], "asker_replies": int(r.get("asker_replies") or 0),
             "upvotes": int(r.get("upvotes") or 0), "nudged": bool(r.get("nudged")), "followups": int(r.get("followups") or 0),
             "outcome": r.get("outcome") or "open", "checked": r.get("checked")} for r in sorted(posted, key=lambda r: -r["ts"])]
    return {"answers": len(posted), "answers_today": sum(1 for r in posted if r["ts"] >= t0),
            "replied": sum(1 for r in rows if r["asker_replies"]), "nudged": sum(1 for r in rows if r["nudged"]),
            "accepted": sum(1 for r in rows if r["outcome"] == "accepted"),
            "answered_by_other": sum(1 for r in rows if r["outcome"].startswith("answered_by")),
            "needed": 2, "target_today": int(config.setting("DISCUSS_DAILY_TARGET")),
            "last_checked": max((r["checked"] or 0 for r in rows), default=None), "rows": rows}


def followups(me: str, st: dict) -> list[dict]:
    """Our posted answers in the last 21 days: answer the asker's follow-up, or, when they said it worked but did
    not mark it, add one short note (once per discussion)."""
    done = []
    for rec in st["drafts"]:
        url = rec.get("posted") or ""
        if not url.startswith("https://") or time.time() - rec["ts"] > 21 * 86400 or rec.get("accepted"):
            continue
        d = _thread(url)
        if not d:
            continue
        ours = _track(rec, d, me)
        if rec["outcome"] != "open" or not ours:
            continue
        asker = (d.get("author") or {}).get("login")
        msgs = [(c["createdAt"], (c.get("author") or {}).get("login"), c["body"]) for c in d["comments"]["nodes"]]
        msgs += [(r["createdAt"], (r.get("author") or {}).get("login"), r["body"]) for r in (ours.get("replies") or {}).get("nodes") or []]
        last_ours = max(t for t, who, _ in msgs if who == me)
        new = [(t, who, b) for t, who, b in msgs if t > last_ours and who == asker]
        if not new:
            continue
        text = "\n\n".join(b for _, _, b in new)
        if THANKS.search(text) and len(text) < 400 and not UNRESOLVED.search(text):
            if rec.get("nudged"):
                continue
            body = "Glad that worked. If it answers your question, marking it as the answer helps the next person who searches for this."
            rec["nudged"] = post(d, body, reply_to=ours["id"], disclose=False)
            done.append({"url": rec["nudged"], "kind": "nudge"})
            log.ok(STAGE, f"asked {asker} to mark the answer: {rec['nudged']}", repo=rec["repo"])
            continue
        if int(rec.get("followups") or 0) >= 3:
            continue
        thread = "\n\n".join(f"{who}: {_clip(b, 2500)}" for t, who, b in sorted(msgs))
        d["body"] = (d.get("body") or "") + f"\n\n---- The conversation so far (you are {me}, your earlier answer is in it). {asker} replied to you; answer that reply. ----\n" + thread
        d["comments"]["nodes"] = []
        a, cost = draft(d)
        st["ledger"][time.strftime("%Y-%m-%d")] = round(float(st["ledger"].get(time.strftime("%Y-%m-%d"), 0)) + cost, 2)
        rec["followups"] = int(rec.get("followups") or 0) + 1
        if a.get("answer") and a.get("body") and config.setting("DISCUSS_AUTO_POST"):
            u = post(d, a["body"], reply_to=ours["id"], disclose=False)
            done.append({"url": u, "kind": "follow-up"})
            log.ok(STAGE, f"followed up {u}", repo=rec["repo"])
        else:   # lm-eval#4233 burned all three tries in silence; at least say why
            rec.setdefault("followup_declines", []).append(str(a.get("reason", ""))[:300])
            log.warn(STAGE, f"follow-up {rec['followups']}/3 declined on {url}: {str(a.get('reason', ''))[:200]}", repo=rec["repo"])
    return done


def run(dry: bool = False) -> dict:
    db.init()
    rc, me = _gh("api", "user", "-q", ".login")
    if rc != 0:
        raise RuntimeError(me[:160])
    st = _state()
    cands = candidates(me, st)
    if dry:
        return {"candidates": [{"url": d["url"], "title": d["title"], "score": round(d["_score"], 2), "comments": d["comments"]["totalCount"]} for d in cands[:20]],
                "accepted_so_far": accepted(me)}
    if LOCK.exists():
        return {"skipped": "lock"}
    LOCK.write_text(str(os.getpid()))
    day = time.strftime("%Y-%m-%d")
    done = []
    try:
        try:
            fu = followups(me, st)
            _save(st)
        except Exception as e:
            fu = []
            log.warn(STAGE, f"follow-ups failed: {e}")
        try:
            cands, tcost = triage(cands, st)
            st["ledger"][day] = round(float(st["ledger"].get(day, 0)) + tcost, 2)
            _save(st)
        except Exception as e:
            log.warn(STAGE, f"triage failed, drafting everything: {e}")
        posted_today = sum(1 for r in st["drafts"] if str(r.get("posted", "")).startswith("http")
                           and r["ts"] >= time.mktime(time.strptime(day, "%Y-%m-%d")))
        log.info(STAGE, f"today {posted_today}/{int(config.setting('DISCUSS_DAILY_TARGET'))} answers posted (target), cap {int(config.setting('DISCUSS_MAX_PER_DAY'))}")
        # drafts that passed the checker earlier and are still unanswered go first
        if config.setting("DISCUSS_AUTO_POST"):
            for rec in [r for r in st["drafts"] if r["answer"] and not r["posted"] and time.time() - r["ts"] < 3 * 86400]:
                if len(done) >= int(config.setting("DISCUSS_PER_RUN")):
                    break
                owner, rest = rec["url"].split("github.com/")[1].split("/", 1)
                num = int(rest.rsplit("/", 1)[1])
                rc, raw = _gh("api", "graphql", "-f", "query=query($o:String!,$n:String!,$k:Int!){repository(owner:$o,name:$n){discussion(number:$k){id isAnswered locked}}}",
                              "-f", f"o={owner}", "-f", f"n={rest.split('/')[0]}", "-F", f"k={num}")
                dd = (json.loads(raw).get("data") or {}).get("repository", {}).get("discussion") if rc == 0 else None
                if not dd or dd["isAnswered"] or dd["locked"]:
                    rec["posted"] = "skipped: answered or locked meanwhile"
                    continue
                rec["posted"] = post(dd, rec["body"])
                log.ok(STAGE, f"answered {rec['posted']}", repo=rec["repo"])
                done.append(rec)
                _save(st)
        for d in cands:
            if len(done) >= int(config.setting("DISCUSS_PER_RUN")) or float(st["ledger"].get(day, 0)) >= float(config.setting("DISCUSS_DAILY_USD")):
                break
            t0 = time.mktime(time.strptime(day, "%Y-%m-%d"))
            if sum(1 for r in st["drafts"] if str(r.get("posted", "")).startswith("http") and r["ts"] >= t0) >= int(config.setting("DISCUSS_MAX_PER_DAY")):
                log.info(STAGE, "daily answer cap reached; drafting stops until tomorrow")
                break
            st["seen"][d["url"]] = time.time()
            try:
                a, cost = draft(d)
            except Exception as e:
                log.warn(STAGE, f"draft failed for {d['url']}: {e}")
                _save(st)
                continue
            st["ledger"][day] = round(float(st["ledger"].get(day, 0)) + cost, 2)
            rec = {"ts": time.time(), "url": d["url"], "repo": d["repository"]["nameWithOwner"], "title": d["title"], "answer": bool(a.get("answer")),
                   "reason": a.get("reason", ""), "body": a.get("body", ""), "cost": round(cost, 2), "posted": ""}
            if rec["answer"] and config.setting("DISCUSS_AUTO_POST"):
                rec["posted"] = post(d, rec["body"])
                log.ok(STAGE, f"answered {rec['posted']}", repo=rec["repo"])
            elif rec["answer"]:
                log.ok(STAGE, f"drafted an answer for {d['url']} (auto-post is off)", repo=rec["repo"])
            st["drafts"].append(rec)
            _save(st)
            if rec["answer"]:
                done.append(rec)
        st["accepted"] = accepted(me)
        _save(st)
        return {"answered": [{"url": r["url"], "posted": r["posted"]} for r in done], "follow_ups": fu, "accepted_so_far": st["accepted"]}
    except Exception:
        log.error(STAGE, "discuss run crashed:\n" + traceback.format_exc())
        raise
    finally:
        LOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    print(json.dumps(run(dry="--dry" in sys.argv[1:]), indent=1, default=str))
