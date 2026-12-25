"""Contracts: the fixed shape of everything one engine stage hands the next (governance layer 1).

Every agent call already asks for JSON matching a schema (--json-schema), but until now that was a request, not
a check. If the structured output was missing, each call site scraped whatever JSON it could find in the reply
and carried on, each with its own ad-hoc defaults, so a malformed handoff travelled downstream silently. Stored
handoffs had no version, prompts were filled with str.replace (a renamed placeholder stayed in the prompt; a
missing value became the word "None"), and the builder's own claims about its tests and files went straight to
the reviewer and into the PR text.

This module is the single place that fixes that:

  validate(schema, data)    a dependency-free checker for the JSON-Schema subset the engine uses
  accept(schema, ...)       the one way an agent's answer is accepted: structured output, else JSON in the text,
                            and only if it validates. run_claude uses it and does one cheap repair turn when needed.
  stamp(...) / normalize()  a version stamp (schema fingerprint) on stored handoffs, and filling a stored record
                            written under an older schema so readers never crash on a missing field
  fill(template, values)    strict prompt filling: every placeholder must be supplied and used, None -> "(none)"
  unfilled(prompt)          placeholders from prompts/*.md still present in a prompt (run_claude refuses those runs)
  verify_build(...)         the engine's own record of what changed (git) and re-run of the builder's test
                            commands, compared with what the builder claimed
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from pathlib import Path

from . import config

# ---------------------------------------------------------------- validation
_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def validate(schema: dict, data, path: str = "$") -> list[str]:
    """Errors (empty = valid) for the subset of JSON Schema the engine's schemas use: type (incl. lists), properties,
    required, items, enum, minimum, maximum, minItems, maxItems, minLength, additionalProperties: false."""
    errs: list[str] = []
    if not isinstance(schema, dict):
        return errs
    t = schema.get("type")
    if t:
        types = t if isinstance(t, list) else [t]
        if not any(_TYPES.get(x, lambda v: True)(data) for x in types):
            return [f"{path}: expected {'/'.join(types)}, got {type(data).__name__}"]
    if "enum" in schema and data not in schema["enum"]:
        errs.append(f"{path}: {data!r} is not one of {schema['enum']}")
    if isinstance(data, (int, float)) and not isinstance(data, bool):
        if "minimum" in schema and data < schema["minimum"]:
            errs.append(f"{path}: {data} < minimum {schema['minimum']}")
        if "maximum" in schema and data > schema["maximum"]:
            errs.append(f"{path}: {data} > maximum {schema['maximum']}")
    if isinstance(data, str) and "minLength" in schema and len(data) < schema["minLength"]:
        errs.append(f"{path}: shorter than {schema['minLength']}")
    if isinstance(data, dict):
        props = schema.get("properties") or {}
        for k in schema.get("required") or []:
            if k not in data:
                errs.append(f"{path}.{k}: required field missing")
        for k, v in data.items():
            if k in props:
                errs += validate(props[k], v, f"{path}.{k}")
            elif schema.get("additionalProperties") is False and not k.startswith("_"):
                errs.append(f"{path}.{k}: unexpected field")
    if isinstance(data, list):
        if "minItems" in schema and len(data) < schema["minItems"]:
            errs.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(data) > schema["maxItems"]:
            errs.append(f"{path}: more than {schema['maxItems']} items")
        if isinstance(schema.get("items"), dict):
            for i, v in enumerate(data):
                errs += validate(schema["items"], v, f"{path}[{i}]")
    return errs[:50]


def fingerprint(schema: dict) -> str:
    """Short stable id of a schema version: changes whenever the contract changes."""
    return hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()[:10]


def accept(schema: dict, structured, text: str) -> tuple[dict | list | None, str, list[str]]:
    """(data, source, errors). data is None unless it validates. source: structured | text | none."""
    from .claude_runner import extract_json
    errors: list[str] = []
    for source, cand in (("structured", structured), ("text", None)):
        if source == "text":
            cand = extract_json(text)
        if cand is None:
            continue
        e = validate(schema, cand)
        if not e:
            return cand, source, []
        errors = [f"{source}: {x}" for x in e]
    return None, "none", errors or ["no JSON answer"]


def load_file(path: Path, schema: dict):
    """An agent's answer written to a file (the prompts ask for one as a backup): only if it validates."""
    try:
        d = json.loads(Path(path).read_text())
    except Exception:
        return None
    return d if not validate(schema, d) else None


def repair_prompt(errors: list[str]) -> str:
    return ("Your final answer did not match the required JSON schema:\n" + "\n".join(f"- {e}" for e in errors[:15]) +
            "\n\nDo not redo the work and do not run any tools. Reply only with the corrected final answer as JSON "
            "matching the schema, keeping every value you already determined.")


# ---------------------------------------------------------------- versioned handoffs
def stamp(data: dict, name: str, schema: dict) -> dict:
    """Mark a stored handoff with the contract it was written under."""
    if isinstance(data, dict):
        data["_contract"] = {"name": name, "version": fingerprint(schema), "at": round(time.time())}
    return data


_EMPTY = {"string": "", "array": [], "object": {}, "boolean": False, "number": 0, "integer": 0, "null": None}


def normalize(data, schema: dict, name: str = "") -> tuple[dict, list[str]]:
    """Make a stored record readable under the current schema: missing required fields get the empty value for
    their type, wrong-typed ones are replaced. Returns (record, what was fixed). Never raises."""
    if not isinstance(data, dict):
        data = {}
    fixed = []
    props = schema.get("properties") or {}
    for k in schema.get("required") or []:
        t = (props.get(k) or {}).get("type", "string")
        t = t[0] if isinstance(t, list) else t
        if k not in data or validate(props.get(k) or {}, data[k]):
            fixed.append(f"{k}: {'missing' if k not in data else 'wrong type'}")
            data[k] = json.loads(json.dumps(_EMPTY.get(t, "")))
    old = (data.get("_contract") or {}).get("version")
    if old and old != fingerprint(schema):
        fixed.append(f"written under contract {old}, read under {fingerprint(schema)}")
    return data, fixed


# ---------------------------------------------------------------- prompt filling
PLACEHOLDER = re.compile(r"__[A-Z][A-Z0-9_]{1,40}__")


class PromptError(ValueError):
    pass


def _render(v) -> str:
    if v is None or v == "" or v == []:
        return "(none)"
    if isinstance(v, (list, tuple)):
        return "\n".join(f"  - {x}" for x in v)
    if isinstance(v, dict):
        return json.dumps(v, indent=1)
    return str(v)


def fill(template: str, values: dict) -> str:
    """Fill __NAME__ placeholders. Every placeholder in the template must be supplied and every supplied key must
    be in the template, so a rename on either side fails loudly instead of shipping a broken prompt."""
    need = set(PLACEHOLDER.findall(template))
    given = set(values)
    if need - given:
        raise PromptError(f"prompt placeholders with no value: {sorted(need - given)}")
    if given - need:
        raise PromptError(f"values for placeholders the prompt does not have: {sorted(given - need)}")
    # one pass, so a value that itself contains __X__ text is never re-substituted
    return PLACEHOLDER.sub(lambda m: _render(values[m.group(0)]), template)


_KNOWN: set[str] | None = None


def known_placeholders() -> set[str]:
    global _KNOWN
    if _KNOWN is None:
        _KNOWN = set()
        for p in config.PROMPTS_DIR.glob("*.md"):
            _KNOWN |= set(PLACEHOLDER.findall(p.read_text()))
    return _KNOWN


def unfilled(prompt: str) -> list[str]:
    """Engine placeholders (names used in prompts/*.md) still present in a prompt about to be sent."""
    return sorted(set(PLACEHOLDER.findall(prompt)) & known_placeholders())


# ---------------------------------------------------------------- verifying the builder's claims
_TEST_SEG = re.compile(
    r"^(?:(?:[A-Z_][A-Z0-9_]*=\S*\s+)*)"
    r"(?:cd\s+\S+|source\s+\S+|\.\s+\S+|export\s+\S+|"
    r"(?:(?:uv|poetry|pdm|hatch|pipenv|rye)\s+run\s+)?(?:\S*/)?(?:python3?(?:\.\d+)?\s+-m\s+)?(?:pytest|tox|nox|unittest)\b.*|"
    r"(?:\S*/)?python3?(?:\.\d+)?\s+\S*(?:test|check)\S*\.py\b.*|"
    r"(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|check|typecheck|lint)\b.*|npx\s+(?:jest|vitest|mocha|tsc)\b.*|"
    r"go\s+(?:test|vet|build)\b.*|cargo\s+(?:test|check|clippy|build)\b.*|make\s+(?:test|check|lint)\b.*|"
    r"(?:\./)?gradlew\s+\S*test\S*.*|mvn\s+(?:-\S+\s+)*test\b.*|bazel\s+test\b.*|ctest\b.*|dotnet\s+test\b.*|"
    r"swift\s+test\b.*|ruff\s+check\b.*|mypy\b.*)$")


def rerunnable(cmd: str) -> bool:
    """A test command the engine may re-run itself: every && / ; segment is a known test runner or env setup,
    and the hook harness would allow it."""
    from . import harness
    segs = [s.strip() for s in re.split(r"&&|;", cmd or "") if s.strip()]
    if not segs or len(cmd) > 400 or re.search(r"[|`]|\$\(|>|<", cmd):
        return False
    return all(_TEST_SEG.match(s) for s in segs) and harness.check_bash(cmd, None) is None


def claimed_pass(result: str) -> bool | None:
    r = (result or "").lower()
    if re.search(r"\b(fail|failed|failing|error|errors)\b", r) and not re.search(r"\b0 (failed|errors?)\b", r):
        return False
    if re.search(r"\b(pass|passed|passing|ok|success|succeeded|green)\b", r):
        return True
    return None


def verify_build(path: Path, base_sha: str, head_sha: str, build: dict, max_cmds: int = 3, timeout_s: int = 900) -> dict:
    """Facts the engine establishes itself, compared with the builder's claims:
      files_changed  from git, not the builder's list
      tests          up to max_cmds of the builder's reported test commands, re-run in the clone
      mismatches     human-readable disagreements (claimed pass but fails, files claimed but not changed, ...)"""
    import os
    out = {"files_changed": [], "tests": [], "mismatches": [], "at": round(time.time())}
    try:
        names = subprocess.run(["git", "diff", "--name-only", f"{base_sha}...{head_sha}"], cwd=str(path), capture_output=True,
                               text=True, timeout=60).stdout.split()
    except Exception as e:
        names = []
        out["mismatches"].append(f"could not read the diff: {e}")
    out["files_changed"] = names
    claimed = set(build.get("files_changed") or [])
    phantom = sorted(claimed - set(names))
    if phantom:
        out["mismatches"].append(f"builder listed files it did not change: {', '.join(phantom[:8])}")
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY")}
    env.update({"CI": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    before = _dirty(path)
    tried = 0
    for t in build.get("tests_run") or []:
        cmd, claim = str(t.get("command") or "").strip(), str(t.get("result") or "")
        if not cmd:
            continue
        if tried >= max_cmds or not rerunnable(cmd):
            out["tests"].append({"command": cmd, "claimed": claim[:200], "rerun": False,
                                 "note": "not re-run (limit reached)" if tried >= max_cmds else "not re-run (not a recognised test command)"})
            continue
        tried += 1
        t0 = time.time()
        try:
            p = subprocess.run(["/bin/bash", "-c", cmd], cwd=str(path), capture_output=True, text=True, timeout=timeout_s, env=env)
            rc, tail = p.returncode, (p.stdout + p.stderr)[-1500:]
        except subprocess.TimeoutExpired:
            rc, tail = None, f"timed out after {timeout_s}s"
        rec = {"command": cmd, "claimed": claim[:200], "rerun": True, "exit_code": rc, "passed": rc == 0,
               "seconds": round(time.time() - t0, 1), "tail": tail}
        out["tests"].append(rec)
        if claimed_pass(claim) and rc != 0:
            out["mismatches"].append(f"builder said `{cmd}` passed, but it {'timed out' if rc is None else f'exited {rc}'} when the engine re-ran it")
    _restore(path, before)            # the re-run must leave the clone exactly as the builder left it
    if not (build.get("tests_run") or []):
        out["mismatches"].append("builder reported no tests")
    out["verified_pass"] = any(x.get("passed") for x in out["tests"]) and not any(x.get("rerun") and not x.get("passed") for x in out["tests"])
    return out


def _dirty(path: Path) -> set[str]:
    r = subprocess.run(["git", "status", "--porcelain", "-z", "--untracked-files=all"], cwd=str(path), capture_output=True, text=True)
    return {e for e in r.stdout.split("\0") if e}


def _restore(path: Path, before: set[str]) -> None:
    """Undo whatever the test re-run changed in the working tree (caches, build output, edited fixtures)."""
    import shutil
    for e in _dirty(path) - before:
        code, rel = e[:2], e[3:]
        target = Path(path) / rel
        if code == "??":
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target, ignore_errors=True)
            else:
                target.unlink(missing_ok=True)
        else:
            subprocess.run(["git", "checkout", "-q", "--", rel], cwd=str(path), capture_output=True)
    # empty dirs left behind (git status does not list them)
    for d in sorted((p for p in Path(path).rglob("*") if p.is_dir() and ".git" not in p.parts), key=lambda p: -len(p.parts)):
        try:
            if not any(d.iterdir()) and not subprocess.run(["git", "ls-files", "--error-unmatch", str(d)], cwd=str(path),
                                                            capture_output=True).returncode == 0:
                if not any(str(d.relative_to(path)) == b[3:].rstrip("/") for b in before):
                    d.rmdir()
        except OSError:
            pass


def format_verification(v: dict) -> str:
    """For the reviewer's prompt: what the engine itself observed."""
    if not v:
        return "(not verified)"
    lines = [f"Files changed (from git): {', '.join(v.get('files_changed') or []) or '(none)'}"]
    for t in v.get("tests") or []:
        if t.get("rerun"):
            lines.append(f"- `{t['command']}` re-run by the engine: {'PASSED' if t.get('passed') else 'FAILED (exit ' + str(t.get('exit_code')) + ')'}"
                         + ("" if t.get("passed") else f"\n  output tail:\n  " + str(t.get("tail", ""))[-600:].replace("\n", "\n  ")))
        else:
            lines.append(f"- `{t['command']}`: {t.get('note')} (builder claimed: {t.get('claimed')})")
    if v.get("mismatches"):
        lines.append("Claims that did NOT match what the engine observed (treat as blocking until explained or fixed):")
        lines += [f"- {m}" for m in v["mismatches"]]
    return "\n".join(lines)
