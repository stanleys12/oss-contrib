"""Hook harness: a Claude Code PreToolUse hook that every engine agent runs under.

The engine's agents work inside clones of other people's repos, several with permission checks off
(--dangerously-skip-permissions) and with the owner's GH_TOKEN in their environment so they can *read* issues
and PRs. Until now the only guardrails were a sentence in the prompt and a few ``Bash(git push:*)`` prefix
rules, which ``git -C . push``, ``cd x && git push`` or ``gh api -X POST`` walk straight past.

This hook sees every tool call before it runs, whatever the permission mode, and refuses the ones no agent
stage ever needs (the engine's own code does all pushing, PR opening and commenting, after human gates):

  github-write   pushing, rewiring remotes, any gh command that creates/edits/comments/merges, gh api writes,
                 gh auth token
  upload         curl/wget/http sending data anywhere except localhost
  secrets        reading credentials (~/.ssh, ~/.aws, gh's config, .netrc, the engine's .env, the token vars)
  write-outside  Write/Edit, shell redirects/tee/rm on paths outside the agent's own clone, its output dir
                 and the temp dirs
  engine         changing the engine itself (code, prompts, data, its git repo)
  tool           any tool outside the engine's allowlist: MCP connectors (the owner's Gmail, Drive, Calendar,
                 Notion... are reachable from a claude session), schedulers, remote triggers, notifications,
                 cross-session messaging. run_claude already starts agents without them; this catches the rest

A refusal goes back to the agent as the tool's error ("blocked by the engine harness: ..."), so it adapts
instead of failing. Every refusal is logged to data/harness/<YYYY-MM>.jsonl. The rules are best-effort
pattern checks on shell text, a second line of defence behind the prompts and the token's own scopes, not a
sandbox.

Stdlib only and run as a script (``python osc/harness.py pre``) so each call starts fast and does not depend
on the agent's cwd. Configured per run by run_claude through env vars:
  OSC_HARNESS_MODE   enforce (default) | audit (log only) | off
  OSC_HARNESS_ROOTS  os.pathsep-separated dirs the agent may write in
  OSC_HARNESS_STAGE / OSC_HARNESS_REPO   for the log
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent
LOG_DIR = Path(os.environ["OSC_HARNESS_LOG_DIR"]) if os.environ.get("OSC_HARNESS_LOG_DIR") else ENGINE / "data" / "harness"
HOME = Path.home()
TEMP = [Path(p) for p in ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders", "/dev/null", "/dev/stdout",
                          "/dev/stderr")] + ([Path(os.environ["TMPDIR"])] if os.environ.get("TMPDIR") else [])
FILE_WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
FILE_READ_TOOLS = {"Read", "Grep", "Glob", "LS", "NotebookRead"}
# every tool an engine agent may call; anything else (mcp__*, CronCreate, RemoteTrigger, PushNotification,
# SendMessage, Workflow, ...) is refused. Unknown names fail closed.
ALLOWED_TOOLS = FILE_WRITE_TOOLS | FILE_READ_TOOLS | {
    "Bash", "BashOutput", "KillBash", "KillShell", "Monitor", "TaskOutput", "TaskStop", "WebFetch", "WebSearch",
    "Agent", "Task", "TodoWrite", "StructuredOutput", "ToolSearch", "ExitPlanMode"}

# ---------------------------------------------------------------- shell patterns
_ARG = r"""(?:"[^"]*"|'[^']*'|[^\s;&|]+)"""
_GIT_OPTS = rf"(?:\s+(?:-[Cc]\s+{_ARG}|--[\w-]+(?:=\S+)?|-P))*"
GIT_SUB = lambda sub: re.compile(rf"(?<![\w./-])git{_GIT_OPTS}\s+(?:{sub})\b")  # noqa: E731

GITHUB_WRITE = [
    (GIT_SUB("push|send-pack|request-pull"), "git push"),
    (GIT_SUB(r"remote\s+(?:add|set-url|rename|remove|rm)"), "rewiring a git remote"),
    (re.compile(rf"(?<![\w./-])git{_GIT_OPTS}\s+config\b[^;&|\n]*(?:remote\.|url\.|pushurl|credential|insteadof)", re.I),
     "changing git remote or credential config"),
    (re.compile(r"(?<![\w./-])gh\s+(?:pr|issue)\s+(?:create|comment|edit|close|reopen|merge|review|ready|lock|unlock|delete|"
                r"transfer|pin|unpin|develop)\b"), "gh write to a PR or issue"),
    (re.compile(r"(?<![\w./-])gh\s+repo\s+(?:create|fork|delete|edit|rename|archive|unarchive|sync|set-default|deploy-key)\b"),
     "gh repo change"),
    (re.compile(r"(?<![\w./-])gh\s+(?:release|gist|secret|variable|label|ssh-key|gpg-key|cache)\s+(?!list\b|view\b)\w"),
     "gh write"),
    (re.compile(r"(?<![\w./-])gh\s+(?:workflow\s+(?:run|enable|disable)|run\s+(?:rerun|cancel|delete))\b"), "gh actions write"),
    (re.compile(r"(?<![\w./-])gh\s+auth\b"), "gh auth (token access)"),
]
GH_API = re.compile(r"(?<![\w./-])gh\s+api\b(?P<rest>[^;&|\n]*)")
GH_API_WRITE = re.compile(r"(?:^|\s)(?:-X\s*|--method[\s=]+)(?!GET\b)\w+|(?:^|\s)(?:-f|-F|--field|--raw-field|--input)(?:\s|=)", re.I)
GH_API_GET = re.compile(r"(?:^|\s)(?:-X\s*|--method[\s=]+)GET\b", re.I)

UPLOADER = re.compile(r"(?<![\w./-])(?:curl|wget|http|https|xh)\b(?P<rest>[^;&|\n]*)")
UPLOAD_FLAG = re.compile(r"(?:^|\s)(?:-X\s*|--request[\s=]+)(?:POST|PUT|PATCH|DELETE)\b|(?:^|\s)(?:-d|-F|-T|--data[\w-]*|--form[\w-]*|"
                         r"--upload-file|--json|--post-data|--post-file|--body-data|--body-file)(?:\s|=|$)|"
                         r"(?:^|\s)(?:POST|PUT|PATCH|DELETE)\s+\S", re.I)
LOCAL_URL = re.compile(r"(?:https?://)?(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])(?::\d+)?(?:/|\s|$)", re.I)
URL = re.compile(r"(?:https?://|(?:^|\s)(?:[\w-]+\.)+[a-z]{2,}(?::\d+)?/)", re.I)

SECRET_PATHS = [".ssh/", ".aws/", ".config/gh", ".netrc", ".git-credentials", ".gnupg/", ".docker/config.json",
                "Library/Keychains"]
SECRET_SHELL = [
    (re.compile(r"\$\{?(?:GH_TOKEN|GITHUB_TOKEN|GH_ENTERPRISE_TOKEN|ANTHROPIC_API_KEY)\b"), "reading a token variable"),
    (re.compile(r"(?<![\w./-])printenv\s+(?:GH_TOKEN|GITHUB_TOKEN|ANTHROPIC_API_KEY)\b"), "reading a token variable"),
    (re.compile(r"(?<![\w./-])security\s+(?:find|dump|export)-"), "reading the keychain"),
]

SEGMENT = re.compile(r"\|\||&&|[;&|\n]|\$\(|`")
REDIRECT = re.compile(r"(?:^|[^<>&\d])\d?>>?\s*(?P<p>" + _ARG + ")")


# ---------------------------------------------------------------- paths
def _roots() -> list[Path]:
    out = []
    for p in (os.environ.get("OSC_HARNESS_ROOTS") or "").split(os.pathsep):
        if p.strip():
            out.append(_real(p))
    return out


def _real(p: str | Path, cwd: str | None = None) -> Path:
    s = str(p).strip().strip("'\"")
    s = s.replace("$HOME", str(HOME)).replace("${HOME}", str(HOME))
    s = os.path.expanduser(s)
    if not os.path.isabs(s):
        s = os.path.join(cwd or os.getcwd(), s)
    return Path(os.path.realpath(s))


def _under(p: Path, base: Path) -> bool:
    return p == base or base in p.parents


def _engine_protected(p: Path) -> bool:
    """The engine's own code/data/repo. Its workspace (the clones agents work in) is not protected, and neither is
    a run's own output dir under data/reports when run_claude granted it as a root (build_result.json,
    review_round_N.json, ...): without that, every result-file fallback was refused."""
    eng = Path(os.path.realpath(ENGINE))
    if not _under(p, eng):
        return False
    for ws in ("workspace", "workspace.noindex"):
        w = Path(os.path.realpath(eng / ws))
        if _under(p, w):
            return False
    reports = Path(os.path.realpath(eng / "data" / "reports"))
    if _under(p, reports) and any(_under(p, r) and _under(r, reports) and r != reports for r in _roots()):
        return False
    return True


def write_ok(p: Path) -> tuple[bool, str]:
    if _engine_protected(p):
        return False, "engine"
    if any(_under(p, t) for t in TEMP):
        return True, ""
    if any(_under(p, r) for r in _roots()):
        return True, ""
    return False, "write-outside"


def secret_path(s: str) -> bool:
    s = s.replace("$HOME", "~").replace(str(HOME), "~")
    if any(x in s for x in SECRET_PATHS):
        return True
    eng = str(ENGINE).replace(str(HOME), "~")
    return bool(re.search(re.escape(eng) + r"/\.env\b", s)) or s.rstrip("/").endswith("oss-contrib/.env")


# ---------------------------------------------------------------- decisions
def check_bash(cmd: str, cwd: str | None) -> tuple[str, str] | None:
    """(rule, reason) if the command must be refused, else None."""
    for rx, why in GITHUB_WRITE:
        if rx.search(cmd):
            return "github-write", why
    for m in GH_API.finditer(cmd):
        rest = m.group("rest")
        if GH_API_WRITE.search(rest) and not GH_API_GET.search(rest):
            return "github-write", "gh api request that writes (use -X GET for read queries)"
        if re.search(r"\bmutation\b", rest):
            return "github-write", "GraphQL mutation"
    for m in UPLOADER.finditer(cmd):
        rest = m.group("rest")
        if UPLOAD_FLAG.search(" " + rest):
            urls = URL.findall(rest)
            if urls and not LOCAL_URL.search(rest):
                return "upload", "sending data to a remote host"
            if not urls and not LOCAL_URL.search(rest):
                return "upload", "sending data with no visible localhost target"
    for rx, why in SECRET_SHELL:
        if rx.search(cmd):
            return "secrets", why
    if secret_path(cmd):
        return "secrets", "reading credentials"
    # writes through the shell: redirects, tee, rm/mv/cp targets, git -C <dir>
    for seg in SEGMENT.split(cmd):
        seg = seg.strip()
        if not seg:
            continue
        for m in REDIRECT.finditer(seg):
            p = m.group("p")
            if p.startswith("&") or p.startswith("("):
                continue
            ok, rule = write_ok(_real(p, cwd))
            if not ok:
                return rule, f"writing to {p}"
        try:
            toks = shlex.split(seg, comments=True)
        except ValueError:
            toks = seg.split()
        while toks and re.match(r"^\w+=", toks[0]):     # FOO=bar cmd ...
            toks = toks[1:]
        while toks and toks[0] in ("sudo", "env", "command", "nohup", "time", "exec", "xargs"):
            toks = toks[1:]
        if not toks:
            continue
        prog = os.path.basename(toks[0])
        args = [t for t in toks[1:] if not t.startswith("-")]
        targets: list[str] = []
        if prog in ("rm", "rmdir", "shred", "unlink", "truncate", "chmod", "chown"):
            targets = args[1:] if prog in ("chmod", "chown") else args
        elif prog in ("tee",):
            targets = args
        elif prog in ("mv", "cp", "rsync", "ln", "install"):
            targets = args[-1:] + (args[:-1] if prog == "mv" else [])
        elif prog in ("touch", "mkdir"):
            targets = args
        elif prog == "git":
            for i, t in enumerate(toks[:-1]):
                if t == "-C" or t.startswith("--git-dir") or t.startswith("--work-tree"):
                    d = toks[i + 1] if t == "-C" else t.split("=", 1)[-1]
                    ok, rule = write_ok(_real(d, cwd))
                    if not ok:
                        return rule, f"git on {d}, outside this run's clone"
        for t in targets:
            if t in ("/", "~", "$HOME", "*", "/*"):
                return "write-outside", f"{prog} {t}"
            ok, rule = write_ok(_real(t, cwd))
            if not ok:
                return rule, f"{prog} {t}"
    return None


def decide(ev: dict) -> tuple[str, str] | None:
    tool = ev.get("tool_name") or ""
    inp = ev.get("tool_input") or {}
    cwd = ev.get("cwd")
    if tool not in ALLOWED_TOOLS:
        return "tool", f"{tool} is not available to engine agents"
    if tool == "Bash":
        return check_bash(str(inp.get("command") or ""), cwd)
    if tool in FILE_WRITE_TOOLS:
        p = inp.get("file_path") or inp.get("notebook_path") or ""
        if p:
            ok, rule = write_ok(_real(p, cwd))
            if not ok:
                return rule, f"{tool} {p}"
        return None
    if tool in FILE_READ_TOOLS:
        p = str(inp.get("file_path") or inp.get("path") or inp.get("notebook_path") or "")
        if p and secret_path(_real(p, cwd).as_posix()):
            return "secrets", f"{tool} {p}"
    return None


def _log(ev: dict, rule: str, why: str, mode: str) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        inp = ev.get("tool_input") or {}
        what = inp.get("command") or inp.get("file_path") or inp.get("path") or json.dumps(inp)[:300]
        rec = {"ts": time.time(), "mode": mode, "stage": os.environ.get("OSC_HARNESS_STAGE", ""),
               "repo": os.environ.get("OSC_HARNESS_REPO", ""), "tool": ev.get("tool_name"), "rule": rule,
               "why": why, "input": str(what)[:600], "session": ev.get("session_id", "")}
        with open(LOG_DIR / time.strftime("%Y-%m.jsonl"), "a") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def pre(stdin: str) -> int:
    """PreToolUse entry point. Exit 2 = refuse (stderr goes back to the agent), 0 = allow."""
    mode = (os.environ.get("OSC_HARNESS_MODE") or "enforce").lower()
    if mode == "off":
        return 0
    try:
        ev = json.loads(stdin or "{}")
        hit = decide(ev)
    except Exception as e:                     # fail closed: a harness bug must not turn into "anything goes"
        if mode == "audit":
            return 0
        print(f"blocked by the engine harness: it could not check this call ({type(e).__name__}: {e})", file=sys.stderr)
        return 2
    if not hit:
        return 0
    rule, why = hit
    _log(ev, rule, why, mode)
    if mode == "audit":
        return 0
    print(f"blocked by the engine harness [{rule}]: {why}. Agents in this engine never push, post to GitHub, upload "
          "data, read credentials or write outside their own clone and output directory; the engine does those steps "
          "itself after human review. Continue without this step.", file=sys.stderr)
    return 2


def settings(python: str) -> dict:
    """The --settings fragment that installs the hook for one agent run."""
    cmd = f'"{python}" "{Path(__file__).resolve()}" pre'
    return {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": cmd, "timeout": 15}]}]}}


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "pre":
        sys.exit(pre(sys.stdin.read()))
    print("usage: harness.py pre  (reads a PreToolUse event on stdin)", file=sys.stderr)
    sys.exit(64)
