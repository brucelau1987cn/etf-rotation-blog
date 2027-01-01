#!/usr/bin/env python3
"""Direct Cloudflare Pages deployment, cache purge, and production probes."""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Iterable, Mapping

ROOT = Path(__file__).resolve().parents[1]
PAGES_ENV = Path("/root/.hermes/credentials/cloudflare-pages.env")
GLOBAL_ENV = Path("/root/.hermes/credentials/cloudflare-global.env")
PROJECT = "etf-rotation-blog"
ZONE_NAME = "peekabo.cc"
try:
    from shadow_dirty_files import SHADOW_DIRTY_FILES
except ModuleNotFoundError:
    from scripts.shadow_dirty_files import SHADOW_DIRTY_FILES
EXTERNAL_DIRTY = {
    "public/data/korea-tech-factor-shadow.json",
    "public/data/us-selector-shadow.json",
    "public/data/a-compass-dashboard.json",
    "public/data/a-share-mid-macro.json",
    "public/data/etf-garden-pool.json",
    "public/data/garden-recommendations.json",
    "public/data/model-lab/a-share-research-audit.json",
    "public/data/us-compass-learning.json",
    "public/data/us-compass-health.json",
    "public/data/us-compass-rotation-map.json",
    "public/data/us-compass-risk.json",
    "public/data/us-compass-shadow.json",
    "public/data/us-compass-research.json",
    "public/data/us-etf-backtest.json",
    "public/data/us-etf-flower-history.json",
    "public/data/us-etf-garden.json",
    "public/data/us-etf-pool.json",
    "public/data/us-macro-dashboard.json",
    "src/content/blog/2026-07-29.md",
}
JSON_PROBE_ATTEMPTS = 65
JSON_PROBE_DELAY_SECONDS = 5
URL_PROBE_ATTEMPTS = 8
URL_PROBE_DELAY_SECONDS = 3
# `npx wrangler` resolves the newest published version, and the configured npm
# mirror (registry.npmmirror.com) lags the upstream registry by a patch. On
# 2026-10-28 the resolved wrangler@4.154.0 required miniflare@5.20261023.1-beta,
# which the mirror had not synced yet, so every publisher died at the deploy step
# with `npm error notarget No matching version found for miniflare@...`.
# Pin a known-good spec (4.153.0 -> miniflare@5.20261023.0-beta, present on the
# mirror). `WRANGLER_SPEC` may override the pin for a future upgrade; the value is
# validated so a bare `wrangler` (which would re-resolve "latest") cannot creep back.
WRANGLER_SPEC_DEFAULT = "wrangler@4.153.0"
WRANGLER_SPEC_PATTERN = re.compile(r"^wrangler@\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?$")

# This host reaches Cloudflare's API and the Pages upload endpoint over a
# flaky public path. Measured on 2026-10-28: a direct api.cloudflare.com
# request took 7.0s and the 17:39 precious-inventory publish died with
# `TypeError: fetch failed`, while the same request through the local
# HTTP-CONNECT bridge (which tunnels through the 206 jump host's SOCKS5)
# took 0.9s and succeeded.
#
# Wrangler honours HTTP_PROXY/HTTPS_PROXY (and needs NODE_USE_ENV_PROXY=1 on
# Node 22+ so the built-in fetch picks them up), so pointing it at the local
# bridge removes the flakiness without touching a single caller.
PROXY_BRIDGE = "http://127.0.0.1:8899"
DEPLOY_ATTEMPTS = 3
DEPLOY_RETRY_DELAY_SECONDS = 20
CLOUDFLARE_REQUEST_ATTEMPTS = 3
CLOUDFLARE_REQUEST_DELAY_SECONDS = 5


def proxy_bridge_available(bridge: str | None = None) -> bool:
    """True when the local HTTP-CONNECT bridge is listening."""
    target = bridge or os.environ.get("HERMES_PROXY_BRIDGE", PROXY_BRIDGE)
    if not target:
        return False
    host, port = _split_proxy_target(target)
    if not host:
        return False
    try:
        with socket.create_connection((host, port), timeout=3):
            return True
    except (OSError, ValueError):
        return False


def _split_proxy_target(target: str) -> tuple[str, int]:
    """Split "http://host:port" into ("host", port)."""
    parsed = urllib.parse.urlsplit(target if "://" in target else f"http://{target}")
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return host, int(port)


def proxy_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for wrangler: route Cloudflare traffic through the bridge.

    The bridge is optional — when it is not listening, fall back to the direct
    path rather than failing the deploy outright.
    """
    env = dict(base or os.environ)
    bridge = env.get("HERMES_PROXY_BRIDGE", PROXY_BRIDGE)
    if not bridge or not proxy_bridge_available(bridge):
        return env
    env["HTTP_PROXY"] = bridge
    env["HTTPS_PROXY"] = bridge
    env["NODE_USE_ENV_PROXY"] = "1"
    return env


def wrangler_spec() -> str:
    spec = (os.environ.get("WRANGLER_SPEC") or "").strip() or WRANGLER_SPEC_DEFAULT
    if not WRANGLER_SPEC_PATTERN.match(spec):
        raise RuntimeError(
            f"WRANGLER_SPEC must pin an explicit version like wrangler@4.153.0 (got {spec!r})"
        )
    return spec


def load_env_file(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        result[key.strip()] = value.strip().strip('"').strip("'")
    return result


def foreign_dirty_paths(lines: list[str]) -> list[str]:
    paths: list[str] = []
    for line in lines:
        path = line[3:].strip() if len(line) >= 4 else ""
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        if path and path not in EXTERNAL_DIRTY and not path.startswith("public/data/") and not path.startswith("src/content/blog/"):
            paths.append(path)
    return paths


def quarantine_unowned_shadow_dirty(owned: Iterable[str] = ()) -> list[str]:
    """Restore tracked shadow files the caller will not commit to HEAD bytes.

    generate_data_catalog.py hashes worktree bytes, so a publisher that
    regenerates and commits catalog.json while another job's shadow data is
    dirty bakes hashes of bytes that never enter the commit. A clean checkout
    then regenerates a different catalog and the nightly candidate build dies
    with "candidate build rewrote managed public artifacts".

    2026-10-31: the weekly US research publish committed a catalog describing a
    dirty a-han-precise-signals.json (observation_date 2026-10-29) while HEAD
    still held the 2026-10-28 file — every clean-tree build after that failed.

    Call this before generating the catalog, with the paths the publisher will
    actually commit. Unowned shadow files are restored; the owning cron rewrites
    them on its next run.
    """
    owned_set = {str(path) for path in owned}
    result = subprocess.run(
        ["git", "status", "--porcelain"], cwd=ROOT, text=True, capture_output=True, check=True,
    )
    restored: list[str] = []
    for line in result.stdout.splitlines():
        path = line[3:].strip() if len(line) >= 4 else ""
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        if not path or path in owned_set or path not in EXTERNAL_DIRTY | SHADOW_DIRTY_FILES:
            continue
        if subprocess.run(
            ["git", "cat-file", "-e", f"HEAD:{path}"], cwd=ROOT, capture_output=True,
        ).returncode != 0:
            continue  # untracked: nothing to restore to
        subprocess.run(["git", "checkout", "--", path], cwd=ROOT, capture_output=True, check=True)
        restored.append(path)
    return restored


def ensure_release_scope(*, root: Path | None = None) -> None:
    if root is not None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        status = subprocess.check_output(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"],
            cwd=root, env=env,
        )
        if status:
            raise RuntimeError("pinned Pages release requires a clean candidate checkout")
        return
    result = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=ROOT, text=True, capture_output=True, check=True,
    )
    foreign = foreign_dirty_paths(result.stdout.splitlines())
    if foreign:
        raise RuntimeError(f"Pages release requires a clean worktree; foreign dirty paths: {foreign}")


def restore_tracked_public_files() -> None:
    for path in EXTERNAL_DIRTY:
        if not path.startswith("public/"):
            continue
        lookup = subprocess.run(
            ["git", "ls-tree", "--name-only", "HEAD", "--", path],
            cwd=ROOT, capture_output=True, check=True,
        )
        if lookup.stdout.splitlines() != [path.encode()]:
            continue
        result = subprocess.run(
            ["git", "show", f"HEAD:{path}"], cwd=ROOT, capture_output=True, check=True,
        )
        target = ROOT / "dist" / Path(path).relative_to("public")
        target.parent.mkdir(parents=True, exist_ok=True)
        if path == "public/data/garden-recommendations.json":
            try:
                from .recommendation_asset import package_recommendations
            except ImportError:
                from recommendation_asset import package_recommendations
            package_recommendations(ROOT / "dist", result.stdout)
        else:
            target.write_bytes(result.stdout)


def deploy_pages(*, root: Path | None = None, commit: str | None = None,
                 before_upload: Callable[[], None] | None = None) -> str:
    """Deploy with bounded retries; a failed pre-upload gate aborts the loop."""
    if root is None and commit is None:
        ensure_release_scope()
        restore_tracked_public_files()
    else:
        if root is None or not re.fullmatch(r"[0-9a-f]{40}", commit or ""):
            raise RuntimeError("pinned Pages release requires a candidate root and full commit SHA")
        git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        head = subprocess.check_output(["git", "--no-replace-objects", "rev-parse", "HEAD"],
                                       cwd=root, env=git_env, text=True).strip()
        if head != commit:
            raise RuntimeError("Pages candidate HEAD differs from release commit")
        ensure_release_scope(root=root)
    env = {**os.environ, **load_env_file(PAGES_ENV)}
    if commit is not None:
        env = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    if not env.get("CLOUDFLARE_API_TOKEN"):
        raise RuntimeError("CLOUDFLARE_API_TOKEN is missing")
    command = ["npx", "--yes", wrangler_spec(), "pages", "deploy", "dist", "--project-name", PROJECT, "--commit-dirty=true"]
    if commit is not None:
        command[-1:] = ["--branch", "main", "--commit-hash", commit, "--commit-dirty=false"]
    # A deploy is a single-shot upload: a flaky socket halfway through leaves
    # no deployment behind, so a transient failure must not be fatal. Retry
    # through the bridge, which turns the 2026-10-28 `TypeError: fetch failed`
    # kills into a success.
    last_error = ""
    for attempt in range(1, DEPLOY_ATTEMPTS + 1):
        attempt_env = proxy_env(env)
        if before_upload is not None:
            before_upload()
        result = subprocess.run(command, cwd=root or ROOT, env=attempt_env, text=True, capture_output=True)
        output = (getattr(result, "stdout", "") or "") + "\n" + (getattr(result, "stderr", "") or "")
        if result.returncode == 0:
            if "pages.dev" not in output and "Deployment complete" not in output:
                raise RuntimeError("Wrangler output lacks deployment completion evidence")
            return output.strip()
        last_error = output.strip()[-800:]
        if attempt < DEPLOY_ATTEMPTS:
            print(
                f"wrangler pages deploy attempt {attempt}/{DEPLOY_ATTEMPTS} failed "
                f"(rc={result.returncode}); retrying in {DEPLOY_RETRY_DELAY_SECONDS}s",
                flush=True,
            )
            time.sleep(DEPLOY_RETRY_DELAY_SECONDS)
    raise RuntimeError(f"wrangler pages deploy failed after {DEPLOY_ATTEMPTS} attempts: {last_error}")


def verify_production_deployment(output: str, commit: str) -> str:
    # Wrangler prints the immutable deployment URL and can print a mutable alias
    # on a separate line. Only the URL introducing the deployment is evidence.
    urls = set(re.findall(
        rf"(?:Take a peek over at |Visit your deployment at )"
        rf"(https://[a-z0-9-]+\.{re.escape(PROJECT)}\.pages\.dev)(?![a-z0-9.-])", output,
    ))
    if len(urls) != 1:
        raise RuntimeError("Wrangler did not identify exactly one deployment URL")
    url = urls.pop()
    account = load_env_file(PAGES_ENV).get("CLOUDFLARE_ACCOUNT_ID", "")
    if not re.fullmatch(r"[0-9a-f]{32}", account):
        raise RuntimeError("Pages account ID is missing or invalid")
    endpoint = (f"https://api.cloudflare.com/client/v4/accounts/{account}/pages/projects/"
                f"{PROJECT}/deployments?env=production&per_page=25")
    for attempt in range(URL_PROBE_ATTEMPTS):
        rows = cloudflare_request(endpoint).get("result") or []
        for row in rows:
            if row.get("url") != url:
                continue
            metadata = (row.get("deployment_trigger") or {}).get("metadata") or {}
            stage = row.get("latest_stage") or {}
            if (row.get("environment") != "production" or metadata.get("branch") != "main"
                    or metadata.get("commit_hash") != commit):
                raise RuntimeError("Pages deployment identity differs from production candidate")
            if stage.get("name") == "deploy" and stage.get("status") == "success":
                return url
            if stage.get("status") in {"failure", "canceled"}:
                raise RuntimeError(f"Pages deployment failed: {url}")
        if attempt < URL_PROBE_ATTEMPTS - 1:
            time.sleep(URL_PROBE_DELAY_SECONDS)
    raise RuntimeError(f"Pages production deployment not verified: {url}")


def cloudflare_request(url: str, *, method: str = "GET", body: dict | None = None) -> dict:
    credentials = load_env_file(GLOBAL_ENV)
    request = urllib.request.Request(
        url,
        method=method,
        headers={
            "X-Auth-Email": credentials["CLOUDFLARE_EMAIL"],
            "X-Auth-Key": credentials["CLOUDFLARE_API_KEY"],
            "Content-Type": "application/json",
        },
        data=json.dumps(body).encode("utf-8") if body is not None else None,
    )
    # api.cloudflare.com is reachable over the local SOCKS bridge far more
    # reliably than over the direct path (7.0s vs 0.9s on 2026-10-28), and a
    # purge that fails after a successful upload leaves the custom domain
    # serving stale assets. When the bridge is down, fall back to direct.
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": PROXY_BRIDGE, "https": PROXY_BRIDGE})
        if proxy_bridge_available()
        else urllib.request.ProxyHandler({})
    )
    last_error: Exception | None = None
    for attempt in range(1, CLOUDFLARE_REQUEST_ATTEMPTS + 1):
        try:
            with opener.open(request, timeout=30) as response:
                payload = json.load(response)
            break
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt >= CLOUDFLARE_REQUEST_ATTEMPTS:
                raise RuntimeError(
                    f"Cloudflare API request failed after {CLOUDFLARE_REQUEST_ATTEMPTS} attempts: {exc}"
                ) from exc
            time.sleep(CLOUDFLARE_REQUEST_DELAY_SECONDS)
    else:  # pragma: no cover - loop always breaks or raises
        raise RuntimeError(f"Cloudflare API request failed: {last_error}")
    if not payload.get("success"):
        raise RuntimeError(f"Cloudflare API request failed: {payload.get('errors')}")
    return payload


def purge_custom_domain() -> None:
    query = urllib.parse.urlencode({"name": ZONE_NAME, "status": "active", "per_page": 1})
    zones = cloudflare_request(f"https://api.cloudflare.com/client/v4/zones?{query}")
    rows = zones.get("result") or []
    if len(rows) != 1:
        raise RuntimeError(f"Cloudflare zone lookup returned {len(rows)} rows")
    zone_id = rows[0]["id"]
    cloudflare_request(
        f"https://api.cloudflare.com/client/v4/zones/{zone_id}/purge_cache",
        method="POST",
        body={"purge_everything": True},
    )


def is_transient_http_status(code: int) -> bool:
    """True for statuses Pages returns while an edge is still converging.

    5xx and 429 are propagation/warm-up noise; retrying them is correct.
    4xx (403/404) means the route or credential is genuinely wrong and
    retrying only delays the real failure.
    """
    return code >= 500 or code == 429


def probe_urls(urls: Iterable[str]) -> None:
    for url in urls:
        separator = "&" if "?" in url else "?"
        for attempt in range(URL_PROBE_ATTEMPTS):
            request = urllib.request.Request(
                f"{url}{separator}bust={time.time_ns()}",
                headers={"User-Agent": "HermesPagesRelease/1.0", "Cache-Control": "no-cache"},
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    if response.status != 200:
                        raise RuntimeError(f"production probe failed: {url} HTTP {response.status}")
                    response.read(1024)
                break
            except urllib.error.HTTPError as exc:
                # 4xx 是真实的路由/权限问题，立即失败；5xx/429 是 Pages 传播期的
                # 边缘瞬时错误（2026-11-10 17:30 金银库存发布即因一次 HTTP 500
                # 被判失败，而数据其实已经上线），必须重试到预算耗尽。
                if not is_transient_http_status(exc.code) or attempt >= URL_PROBE_ATTEMPTS - 1:
                    raise RuntimeError(f"production probe failed: {url} HTTP {exc.code}") from exc
                time.sleep(URL_PROBE_DELAY_SECONDS)
            except OSError as exc:
                if attempt >= URL_PROBE_ATTEMPTS - 1:
                    raise RuntimeError(
                        f"production probe connection failed after {URL_PROBE_ATTEMPTS} attempts: {url}: {exc}"
                    ) from exc
                time.sleep(URL_PROBE_DELAY_SECONDS)


def probe_json_matches(matches: dict[str, Path]) -> None:
    _probe_json(matches, exact=False)


def probe_json_bytes(matches: Mapping[str, Path | bytes]) -> None:
    _probe_json(matches, exact=True)


def _probe_json(matches: Mapping[str, Path | bytes], *, exact: bool) -> None:
    for url, source in matches.items():
        if isinstance(source, bytes):
            if not exact:
                raise ValueError("byte expectations require exact JSON readback")
            expected = source
        else:
            path = source if source.is_absolute() else ROOT / source
            expected = path.read_bytes() if exact else json.loads(path.read_text(encoding="utf-8"))
        for attempt in range(JSON_PROBE_ATTEMPTS):
            separator = "&" if "?" in url else "?"
            request = urllib.request.Request(
                f"{url}{separator}bust={time.time_ns()}",
                headers={"User-Agent": "HermesPagesRelease/1.0", "Cache-Control": "no-cache"},
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    actual = response.read() if exact else json.load(response)
            except urllib.error.HTTPError as exc:
                # 与 probe_urls 同理：传播期的 5xx/429 属于瞬时错误，用同一份
                # 65 次预算重试；4xx 说明路径或鉴权真的不对，立即失败。
                if not is_transient_http_status(exc.code) or attempt >= JSON_PROBE_ATTEMPTS - 1:
                    raise RuntimeError(f"production JSON probe failed: {url} HTTP {exc.code}") from exc
                time.sleep(JSON_PROBE_DELAY_SECONDS)
                continue
            except OSError as exc:
                if attempt >= JSON_PROBE_ATTEMPTS - 1:
                    raise RuntimeError(
                        f"production JSON probe connection failed after {JSON_PROBE_ATTEMPTS} attempts: {url}: {exc}"
                    ) from exc
                time.sleep(JSON_PROBE_DELAY_SECONDS)
                continue
            if actual == expected:
                break
            if attempt < JSON_PROBE_ATTEMPTS - 1:
                time.sleep(JSON_PROBE_DELAY_SECONDS)
        else:
            raise RuntimeError(f"production JSON differs from local release artifact after retries: {url}")


def release_pages(probes: Iterable[str], json_matches: dict[str, Path] | None = None) -> str:
    output = deploy_pages()
    purge_custom_domain()
    probe_urls(probes)
    if json_matches:
        probe_json_matches(json_matches)
    return output
