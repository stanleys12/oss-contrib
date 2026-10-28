"""Prestige gate (user 10-27): the engine only works on repos people in tech recognise on sight.

A repo passes if ANY of these holds:
  1. it belongs to a big-tech company, a top AI lab or a major foundation (ORGS below, with a small star floor
     so an abandoned internal sample doesn't count), or
  2. it is on FAMOUS (hand-picked flagship projects whose org isn't a company: linux, numpy, react...), or
  3. a model verdict says it is genuinely famous in the CS world. The model gives the evidence, the verdict is
     cached forever in data/prestige.json, and anything not yet judged is NOT allowed (fail closed).

Star counts alone are not enough: trending/hype repos rack up 40-80k stars without being known to anyone.
Run ``python -m osc.prestige --sweep`` to judge every un-judged repo in the DB (the daily run does this first).
"""
from __future__ import annotations

import json
import sys
import time

from . import config, db, log

STAGE = "prestige"
CACHE = config.DATA_DIR / "prestige.json"
ORG_MIN_STARS = 1000          # a big-tech org repo still has to be a real, used project
JUDGE_MIN_STARS = 5000        # below this nothing is "super well known"; don't even ask the model

# GitHub orgs (lower-case). Big tech, AI labs, and the foundations behind famous infrastructure.
ORGS = {
    # big tech
    "google", "google-deepmind", "googleapis", "googlecloudplatform", "google-research", "googlechrome",
    "chromium", "android", "flutter", "dart-lang", "golang", "bazelbuild", "protocolbuffers", "grpc",
    "tensorflow", "keras-team", "jax-ml", "angular", "firebase", "material-components", "puppeteer",
    "microsoft", "azure", "dotnet", "powershell", "vscode", "typescript",
    "facebook", "facebookresearch", "facebookincubator", "meta-llama", "pytorch", "react-native-community",
    "apple", "swiftlang", "ml-explore",
    "aws", "awslabs", "aws-samples", "amzn", "amazon-science",
    "nvidia", "nvidia-ai-blueprints", "nvidia-merlin", "rapidsai",
    "netflix", "uber", "airbnb", "stripe", "shopify", "cloudflare", "vercel", "linkedin", "twitter",
    "spotify", "dropbox", "pinterest", "lyft", "square", "block", "salesforce", "ibm", "intel", "amd",
    "rocm", "oracle", "redhat", "redhat-developer", "openshift", "vmware", "sap", "adobe", "alibaba",
    "tencent", "bytedance", "baidu", "paddlepaddle", "huawei", "samsung", "sony", "yandex",
    "github", "gitlab-org", "jetbrains", "docker", "hashicorp", "grafana", "elastic", "mongodb",
    "redis", "databricks", "snowflakedb", "confluentinc", "datadog", "palantir", "twilio",
    # AI labs
    "openai", "anthropics", "huggingface", "mistralai", "deepseek-ai", "qwenlm", "moonshotai",
    "thudm", "zai-org", "xai-org", "cohere-ai", "stability-ai", "allenai", "eleutherai", "togethercomputer",
    "ai2", "lmstudio-ai", "ollama", "langchain-ai", "run-llama", "vllm-project", "sgl-project", "ggml-org",
    "unslothai", "lm-sys",
    # foundations / flagship projects
    "apache", "kubernetes", "kubernetes-sigs", "cncf", "envoyproxy", "istio", "etcd-io", "containerd",
    "prometheus", "open-telemetry", "jaegertracing", "helm", "argoproj", "linkerd", "cilium",
    "python", "pypa", "rust-lang", "nodejs", "denoland", "oven-sh", "llvm", "gcc-mirror", "torvalds",
    "git", "mozilla", "mozilla-firefox", "nginx", "postgres", "mysql", "sqlite", "numpy", "scipy",
    "pandas-dev", "scikit-learn", "matplotlib", "jupyter", "jupyterlab", "ipython", "pallets",
    "django", "fastapi", "pydantic", "astral-sh", "rails", "laravel", "spring-projects", "vuejs",
    "sveltejs", "vitejs", "webpack", "babel", "eslint", "prettier", "nixos", "homebrew", "neovim",
    "vim", "tmux", "openssl", "curl", "ffmpeg", "blender", "godotengine", "home-assistant", "electron",
    "tauri-apps", "zed-industries", "ray-project", "dask", "duckdb", "clickhouse", "milvus-io",
    "qdrant", "supabase", "prisma", "tailwindlabs", "nextjs", "remix-run", "expressjs", "axios",
    "openclaw", "kubeflow", "mlflow", "wandb", "jax-ml", "numba", "pola-rs", "arrow", "openjdk",
    "kotlin", "jetpack", "square", "rust-analyzer", "tokio-rs", "hyperium", "serde-rs", "bevyengine",
    "wireshark", "nmap", "metasploit", "rapid7", "projectdiscovery", "owasp", "sigstore",
    "aquasecurity", "falcosecurity", "openssf", "ossf",
}

# famous repos whose owner is a person or a small org (lower-case full names)
FAMOUS = {
    "facebook/react", "torvalds/linux", "ohmyzsh/ohmyzsh", "neovim/neovim", "junegunn/fzf", "burntsushi/ripgrep",
    "sharkdp/bat", "sharkdp/fd", "jqlang/jq", "tldr-pages/tldr", "excalidraw/excalidraw", "obsidianmd/obsidian-releases",
    "karpathy/nanogpt", "karpathy/llm.c", "karpathy/nanochat", "comfyanonymous/comfyui", "automatic1111/stable-diffusion-webui",
    "hiyouga/llamafactory", "ultralytics/ultralytics", "open-webui/open-webui", "lobehub/lobe-chat", "n8n-io/n8n",
    "langgenius/dify", "significant-gravitas/autogpt", "microsoft/vscode", "denoland/deno", "oven-sh/bun",
    "httpie/cli", "yt-dlp/yt-dlp", "syncthing/syncthing", "caddyserver/caddy", "traefik/traefik", "gohugoio/hugo",
    "go-gitea/gitea", "minio/minio", "pocketbase/pocketbase", "immich-app/immich", "jellyfin/jellyfin",
    "zed-industries/zed", "warpdotdev/warp", "alacritty/alacritty", "wez/wezterm", "helix-editor/helix",
    "astral-sh/uv", "astral-sh/ruff", "psf/black", "pytest-dev/pytest", "python-poetry/poetry", "tqdm/tqdm",
    "psf/requests", "encode/httpx", "tiangolo/fastapi", "streamlit/streamlit", "gradio-app/gradio",
    "docling-project/docling", "browser-use/browser-use", "crewaiinc/crewai", "microsoft/autogen", "aider-ai/aider",
}

PROMPT = """You decide which GitHub repos are FAMOUS — known on sight to most software engineers, or an official
product/library of a major tech company or top AI lab. Be strict:
  * famous: a household name in the CS/dev world (e.g. react, numpy, redis, ffmpeg, llama.cpp, ComfyUI, ripgrep),
    or an official repo of Google, Microsoft, Meta, Apple, Amazon, NVIDIA, OpenAI, Anthropic, DeepMind, etc.
  * NOT famous: trending/hype repos with inflated stars, someone's personal agent framework, awesome-lists,
    tutorials, niche tools only a sub-community knows, forks, clones, "X but in Rust" projects nobody uses.
Stars are NOT evidence on their own. If you don't confidently recognise the project, it is NOT famous.

Repos (full_name | stars | description):
__LIST__

Return JSON {"verdicts": [{"repo": full_name, "famous": bool, "why": "<= 15 words"}]} with one entry per repo."""

SCHEMA = {"type": "object", "required": ["verdicts"], "properties": {"verdicts": {"type": "array", "items": {
    "type": "object", "required": ["repo", "famous", "why"],
    "properties": {"repo": {"type": "string"}, "famous": {"type": "boolean"}, "why": {"type": "string"}}}}}}

_cache: dict | None = None


def _load() -> dict:
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(CACHE.read_text())
        except Exception:
            _cache = {}
    return _cache


def _save(c: dict) -> None:
    CACHE.write_text(json.dumps(c, indent=1, sort_keys=True))


def _stars(full: str) -> int | None:
    r = db.row("SELECT stars FROM repos WHERE lower(full_name)=lower(?)", (full,))
    return int(r["stars"] or 0) if r else None


def why(full: str, stars: int | None = None) -> tuple[bool, str]:
    """(allowed, reason). Pure lookup: no network, no model."""
    f = (full or "").lower()
    owner = f.split("/", 1)[0]
    if f in FAMOUS:
        return True, "famous project"
    stars = _stars(full) if stars is None else stars
    if owner in ORGS:
        big = stars is None or stars >= ORG_MIN_STARS      # unknown to the DB yet: the org alone decides
        return big, (f"{owner} org" if big else f"{owner} org but only {stars} stars")
    stars = stars or 0
    v = _load().get(f)
    if v is None:
        return False, "not judged yet" if stars >= JUDGE_MIN_STARS else f"not well known ({stars} stars)"
    return bool(v["famous"]), v.get("why", "")


def allowed(full: str, stars: int | None = None) -> bool:
    return why(full, stars)[0]


def sweep(limit: int | None = None, batch: int = 60) -> dict:
    """Judge every repo in the DB that the lists don't decide and that has enough stars to possibly be famous."""
    from .claude_runner import run_claude, extract_json
    c = _load()
    todo = []
    for r in db.rows("SELECT full_name, stars, description FROM repos WHERE stars>=? ORDER BY stars DESC", (JUDGE_MIN_STARS,)):
        f = r["full_name"].lower()
        if f in FAMOUS or f.split("/", 1)[0] in ORGS or f in c:
            continue
        todo.append(r)
    if limit:
        todo = todo[:limit]
    judged = famous = 0
    cost = 0.0
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        lst = "\n".join(f"{r['full_name']} | {r['stars']} | {(r['description'] or '')[:140]}" for r in chunk)
        res = run_claude(PROMPT.replace("__LIST__", lst), config.ROOT, model=config.setting("PRESTIGE_MODEL"),
                         max_turns=2, stage=STAGE, repo=None, allowed_tools=[], json_schema=SCHEMA,
                         max_budget_usd=1.0, timeout_s=600)
        cost += res.cost_usd
        d = res.structured if isinstance(res.structured, dict) else extract_json(res.text)
        names = {r["full_name"].lower() for r in chunk}
        for v in (d or {}).get("verdicts") or []:
            f = str(v.get("repo", "")).lower()
            if f in names:
                c[f] = {"famous": bool(v.get("famous")), "why": str(v.get("why", ""))[:120], "at": time.time()}
                judged += 1
                famous += bool(v.get("famous"))
        _save(c)
    log.info(STAGE, f"sweep judged {judged}/{len(todo)} repos, {famous} famous, ${cost:.2f}")
    return {"todo": len(todo), "judged": judged, "famous": famous, "cost": round(cost, 2)}


def main(argv: list[str]) -> int:
    db.init()
    if "--sweep" in argv:
        print(json.dumps(sweep(), indent=1))
        return 0
    for full in argv:
        print(full, why(full))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
