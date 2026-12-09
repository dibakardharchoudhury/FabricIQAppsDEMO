#!/usr/bin/env python3
"""Deploy HydroOperationsApp to a Fabric tenant and workspace.

This orchestrates the canonical HydroOperationsApp/DEPLOY.md flow while keeping
Rayfin and setup-live-auth as the implementation sources of truth. It is used by
the local "Initialize Your Fabric Demo" web app and can also be run directly.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ast
import base64
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Generator, TypeVar
from urllib.parse import parse_qs, quote, urlparse

import requests
from azure_cli_auth import CLI_BROWSER_AUTH_SETTINGS
from http_retries import get_with_read_retry


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


FABRIC_BASE = "https://api.fabric.microsoft.com/v1"
DEFAULT_APP_DISPLAY_NAME = "Hydro Operations Fabric Client"
APP_DISPLAY_NAME = os.environ.get("HYDRO_SPA_DISPLAY_NAME", "").strip() or DEFAULT_APP_DISPLAY_NAME
GUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")
HOSTING_URL_RE = re.compile(r"https://[a-z0-9-]+\.webapp\.fabricapps\.net")
APPBACKEND_CORS_PATHS = ("/graphql", "/api/auth/v1/token", "/connectors/hydrolakehouse/graphql",
                         "/connectors/hydrooperations/graphql")
APPBACKEND_READINESS_DELAYS = (0, 2, 5, 10, 20)
REQUIRED_DELEGATED = {
    "18a66f5f-dbdf-4c17-9dd7-1634712a9cbe": {"user_impersonation"},
    "2746ea77-4702-4b45-80ca-3c97e680e8b7": {"user_impersonation"},
    "00000009-0000-0000-c000-000000000000": {
        "GraphQLApi.Execute.All",
        "Workspace.Read.All",
        "Item.Read.All",
        "Item.Execute.All",
        "DataAgent.Execute.All",
        "Fabric.Embed",
    },
}
RESOURCE_NAMES = {
    "18a66f5f-dbdf-4c17-9dd7-1634712a9cbe": "Microsoft Foundry Agent Service",
    "2746ea77-4702-4b45-80ca-3c97e680e8b7": "Azure Data Explorer",
    "00000009-0000-0000-c000-000000000000": "Power BI Service / Microsoft Fabric",
}
STALE_TOKEN_CHALLENGE_RE = re.compile(
    r"TokenCreatedWithOutdatedPolicies|Continuous access evaluation|InteractionRequired|"
    r"AADSTS50076|AADSTS50079|AADSTS50173|does not exist in MSAL token cache|"
    r"Please run ['\"]?az login|Run ['\"]?az login",
    re.IGNORECASE,
)
RTI_ARTIFACT_SUFFIX_RE = r"[A-Za-z0-9]+(?:_[A-Za-z0-9]+)*"

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent.parent
APP_DIR = REPO_ROOT / "HydroOperationsApp"
RAYFIN_DIR = APP_DIR / "rayfin"
DEPENDENCY_STAMP = APP_DIR / "node_modules" / ".fabric-demo-package-lock.sha256"
AZURE_CLI_SESSION_ROOT = Path(tempfile.gettempdir()) / "fabric-demo-azure-cli"
_FABRIC_TOKEN_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_GRAPH_INTERACTIVE_ATTEMPTS: set[str] = set()


class DeploymentTimings:
    def __init__(self) -> None:
        self.started = time.monotonic()
        self.started_at = datetime.now(UTC).isoformat()
        self.steps: list[dict[str, Any]] = []
        self.step_started = self.started

    def _close(self, status: str, now: float) -> None:
        if self.steps and self.steps[-1]["status"] == "running":
            step = self.steps[-1]
            step.update(seconds=round(now - self.step_started, 3), status=status)
            print(f"TIMING [{step['section']}/8] {step['seconds']:.3f}s {status}: {step['label']}", flush=True)

    def stage(self, section: int, label: str) -> None:
        now = time.monotonic()
        self._close("completed", now)
        self.steps.append({"section": section, "label": label, "status": "running", "seconds": 0})
        self.step_started = now
        print(f"[{section}/8] {label}", flush=True)

    def finish(self, succeeded: bool) -> None:
        now = time.monotonic()
        self._close("completed" if succeeded else "failed", now)
        print("DEPLOY_TIMINGS=" + json.dumps({
            "started_at": self.started_at,
            "finished_at": datetime.now(UTC).isoformat(),
            "total_seconds": round(now - self.started, 3),
            "status": "succeeded" if succeeded else "failed",
            "steps": self.steps,
        }, separators=(",", ":")), flush=True)


class DeployError(RuntimeError):
    """Expected deployment failure with an operator-readable message."""


@contextmanager
def timed_operation(label: str) -> Generator[None, None, None]:
    started = time.monotonic()
    status = "failed"
    try:
        yield
        status = "completed"
    finally:
        print("DEPLOY_SUBSTEP_TIMING=" + json.dumps({
            "label": label, "seconds": round(time.monotonic() - started, 3), "status": status,
        }, separators=(",", ":")), flush=True)


class AzureCliReauthenticationError(DeployError):
    """Azure CLI operation failed after a clean tenant-scoped login."""


T = TypeVar("T")


class _HostingPage(HTMLParser):
    """Read identity-bearing HTML elements without executing the hosting sign-in flow."""

    def __init__(self) -> None:
        super().__init__()
        self.titles: list[str] = []
        self.headings: list[str] = []
        self.bootstraps: list[str] = []
        self.module_sources: list[str] = []
        self.signin_button = False
        self.signin_body = False
        self.app_root = False
        self._capture: tuple[str, list[str]] | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "title":
            self._capture = (tag, self.titles)
            self._text = []
        elif tag == "h1":
            self._capture = (tag, self.headings)
            self._text = []
        elif tag == "script":
            if attributes.get("id") == "sh-bootstrap" and attributes.get("type") == "application/json":
                self._capture = (tag, self.bootstraps)
                self._text = []
            if attributes.get("type") == "module" and attributes.get("src"):
                self.module_sources.append(str(attributes["src"]))
        elif tag == "body" and attributes.get("data-state") == "signin":
            self.signin_body = True
        elif tag == "button" and attributes.get("id") == "sh-signin":
            self.signin_button = True
        elif tag == "div" and attributes.get("id") == "root":
            self.app_root = True

    def handle_data(self, data: str) -> None:
        if self._capture:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._capture and self._capture[0] == tag:
            self._capture[1].append("".join(self._text).strip())
            self._capture = None
            self._text = []


def validate_hosted_page(
    hosting_url: str, workspace_id: str, item_id: str, tenant_id: str
) -> str:
    """Verify app-shell or identity-matched protected-gate availability, not browser acceptance."""
    if not HOSTING_URL_RE.fullmatch(hosting_url.removesuffix("/")):
        raise DeployError("Hosting verification requires the generated HTTPS Fabric hosting origin.")
    try:
        # Protected hosting negotiates a browser gate for HTML; */* instead returns JSON 401.
        response = get_with_read_retry(
            hosting_url, headers={"Accept": "text/html"}, timeout=60, allow_redirects=False
        )
    except requests.RequestException as exc:
        raise DeployError(f"Hosting availability verification failed: {exc}") from exc
    content_type = response.headers.get("Content-Type", "")
    if response.status_code != 200 or content_type.split(";", 1)[0].strip().lower() != "text/html":
        raise DeployError(
            f"Hosting verification failed: {hosting_url} returned HTTP {response.status_code} "
            f"with Content-Type {content_type or '(missing)'}. Expected identifiable HTML; "
            "an unauthorized response or redirect is not deployment verification."
        )
    page = _HostingPage()
    page.feed(response.text)
    page.close()
    if page.bootstraps:
        if (
            len(page.bootstraps) != 1
            or page.titles != ["Sign in required"]
            or "Sign in to continue" not in page.headings
            or not page.signin_body
            or not page.signin_button
        ):
            raise DeployError("Hosting verification failed: unrecognized Fabric protected sign-in gate.")
        try:
            bootstrap = json.loads(page.bootstraps[0])
        except (ValueError, TypeError) as exc:
            raise DeployError("Hosting verification failed: invalid protected-gate bootstrap JSON.") from exc
        if not isinstance(bootstrap, dict) or not isinstance(bootstrap.get("authorizeBrokerUrl"), str):
            raise DeployError("Hosting verification failed: missing protected-gate broker identity.")
        broker = urlparse(bootstrap["authorizeBrokerUrl"])
        parameters = parse_qs(broker.query, keep_blank_values=True)
        expected = {
            "workspaceId": workspace_id, "itemType": "AppBackend", "itemId": item_id,
            "extensionPath": "/brokeredauth", "ctid": tenant_id,
        }
        if (
            bootstrap.get("brokerOrigin") != "https://app.fabric.microsoft.com"
            or str(bootstrap.get("projectId", "")).casefold() != item_id.casefold()
            or broker.scheme != "https"
            or broker.netloc != "app.fabric.microsoft.com"
            or broker.path != "/secureItemEmbed"
            or broker.fragment
            or any(
                len(parameters.get(key, [])) != 1
                or parameters[key][0].casefold() != value.casefold()
                for key, value in expected.items()
            )
        ):
            raise DeployError(
                "Hosting verification failed: protected-gate Fabric broker, tenant, workspace, "
                "or AppBackend identity does not match this deployment."
            )
        state = "protected-sign-in-gate"
        print(
            "Hosting availability verified: identity-matched Fabric protected sign-in gate. "
            "The application bundle/UI was not loaded by this check.",
            flush=True,
        )
    elif (
        page.titles == ["Hydro Operations"]
        and page.app_root
        and any(re.fullmatch(r"/assets/index-[A-Za-z0-9_-]+\.js", source) for source in page.module_sources)
    ):
        state = "app-shell"
        print(
            "Hosting availability verified: Hydro Operations HTML shell references a built app bundle. "
            "JavaScript execution and authenticated UI behavior were not tested.",
            flush=True,
        )
    else:
        raise DeployError(
            "Hosting verification failed: HTML is neither the Hydro Operations app shell "
            "nor an identity-matched Fabric protected sign-in gate."
        )
    print(f"HOSTING_VERIFICATION={state}", flush=True)
    print("INTERACTIVE_APP_ACCEPTANCE=not-performed", flush=True)
    return state


def command_argv(executable: str, *args: str) -> list[str]:
    """Build an argv that can invoke .cmd shims on Windows without shell=True."""
    resolved = shutil.which(executable)
    if not resolved:
        raise DeployError(f"Required command '{executable}' was not found on PATH.")
    if os.name == "nt" and resolved.lower().endswith((".cmd", ".bat")):
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", executable, *args]
    return [resolved, *args]


def command_environment(argv: list[str], env: dict[str, str] | None = None) -> dict[str, str]:
    environment = {**(os.environ if env is None else env), "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    executable = Path(argv[0])
    if executable.is_absolute() and executable.name.casefold() in {"node", "node.exe"}:
        path_keys = [key for key in environment if key.casefold() == "path"]
        previous = environment[path_keys[0]] if path_keys else ""
        for key in path_keys:
            del environment[key]
        environment["PATH"] = os.pathsep.join(
            [str(executable.parent)] + ([previous] if previous else [])
        )
    return environment


def run_capture(argv: list[str], *, cwd: Path | None = None) -> str:
    proc = subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        env=command_environment(argv),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise DeployError(detail or f"Command failed with exit code {proc.returncode}.")
    return proc.stdout.strip()


def run_stream(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Run a command while forwarding output and retaining it for URL parsing."""
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd) if cwd else None,
        env=command_environment(argv, env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    lines: list[str] = []
    assert proc.stdout is not None
    for raw in proc.stdout:
        line = raw.rstrip("\n")
        lines.append(line)
        print(line, flush=True)
    returncode = proc.wait()
    output = "\n".join(lines)
    if returncode != 0:
        diagnostics = [
            line for line in lines
            if not line.lstrip().startswith("npm warn") and re.search(
                r"\b\w*Error:|\bnpm error (?:code|path|command)\b|"
                r"\b(?:ENOENT|EPERM|ENOTEMPTY|EBUSY|EACCES|ENAMETOOLONG)\b", line
            )
        ]
        detail = "\n".join(diagnostics[:8] or lines[-8:])[:4000]
        raise DeployError(f"Command failed with exit code {returncode}." + (f"\n{detail}" if detail else ""))
    return output


def az(*args: str) -> list[str]:
    return command_argv("az", *args)


_NODE24_EXECUTABLE: Path | None = None


def cached_node24_executable() -> Path | None:
    """Find a previously downloaded npx Node 24 runtime without invoking npx."""
    cache_roots = {
        Path(value).expanduser()
        for value in (
            os.environ.get("npm_config_cache"),
            str(Path(os.environ["LOCALAPPDATA"]) / "npm-cache")
            if os.environ.get("LOCALAPPDATA") else None,
            str(Path.home() / ".npm"),
        )
        if value
    }
    executable_name = "node.exe" if os.name == "nt" else "node"
    candidates = (
        executable
        for cache_root in cache_roots
        for executable in cache_root.glob(
            f"_npx/*/node_modules/node/bin/{executable_name}"
        )
    )
    for executable in sorted(candidates, key=lambda path: path.stat().st_mtime, reverse=True):
        try:
            version = run_capture([str(executable), "-p", "process.versions.node"])
        except (DeployError, OSError):
            continue
        if version.split(".", 1)[0] == "24":
            return executable
    return None


def node24_executable() -> Path:
    """Resolve and verify the Node 24 executable supplied by npx."""
    global _NODE24_EXECUTABLE
    if _NODE24_EXECUTABLE and _NODE24_EXECUTABLE.is_file():
        return _NODE24_EXECUTABLE
    cached = cached_node24_executable()
    if cached:
        _NODE24_EXECUTABLE = cached
        return cached
    executable = Path(
        run_capture(command_argv("npx", "-y", "-p", "node@24", "-c", "node -p process.execPath"))
    )
    if not executable.is_file():
        raise DeployError(f"Node 24 executable was not found at {executable}.")
    version = run_capture([str(executable), "-p", "process.versions.node"])
    if version.split(".", 1)[0] != "24":
        raise DeployError(f"Expected Node 24, but npx resolved Node {version} at {executable}.")
    _NODE24_EXECUTABLE = executable
    return executable


def npm_cli_path() -> Path:
    """Locate npm's JavaScript entry point so Node 24 can host it explicitly."""
    executable = shutil.which("npm")
    if not executable:
        raise DeployError("Required command 'npm' was not found on PATH.")
    npm_path = Path(executable)
    resolved = npm_path.resolve()
    candidates = [
        resolved if resolved.name == "npm-cli.js" else None,
        npm_path.parent / "node_modules" / "npm" / "bin" / "npm-cli.js",
        npm_path.parent.parent / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js",
        npm_path.parent.parent / "share" / "nodejs" / "npm" / "bin" / "npm-cli.js",
    ]
    for candidate in candidates:
        if candidate and candidate.is_file():
            return candidate
    raise DeployError(f"Could not locate npm-cli.js for {npm_path}.")


def npm24(*arguments: str) -> list[str]:
    """Run npm's CLI with Node 24, bypassing a global npm shim's Node version."""
    return [str(node24_executable()), str(npm_cli_path()), *arguments]


def rayfin24(*arguments: str) -> list[str]:
    """Run the installed Rayfin CLI directly with Node 24."""
    package_dir = APP_DIR / "node_modules" / "@microsoft" / "rayfin-cli"
    package = json.loads((package_dir / "package.json").read_text(encoding="utf-8"))
    entrypoint = package_dir / str((package.get("bin") or {}).get("rayfin") or "")
    if not entrypoint.is_file():
        raise DeployError("Installed Rayfin CLI entry point is unavailable.")
    return [str(node24_executable()), str(entrypoint), *arguments]


def node24_script(script: Path, *arguments: str) -> list[str]:
    """Run a repository JavaScript file directly with Node 24."""
    return [str(node24_executable()), str(script), *arguments]


def installed_rayfin_version() -> str:
    """Verify the local Rayfin package without loading project configuration."""
    package_dir = APP_DIR / "node_modules" / "@microsoft" / "rayfin-cli"
    package_path = package_dir / "package.json"
    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DeployError(f"Installed Rayfin package metadata is unavailable: {package_path}") from exc

    version = str(package.get("version") or "").strip()
    bin_path = package_dir / str((package.get("bin") or {}).get("rayfin") or "")
    if not version or not bin_path.is_file():
        raise DeployError("Installed Rayfin CLI package is incomplete.")
    return version


def stop_hydro_node_tooling() -> None:
    """Stop this app's Vite/esbuild processes before npm replaces node_modules."""
    if os.name != "nt":
        return

    app_path = str(APP_DIR).replace("'", "''")
    script = (
        "$app = '" + app_path + "'; "
        "$matches = Get-CimInstance Win32_Process | Where-Object { "
        "$_.ProcessId -ne $PID -and $_.CommandLine -and $_.CommandLine.IndexOf($app, "
        "[System.StringComparison]::OrdinalIgnoreCase) -ge 0 -and ("
        "$_.Name -eq 'esbuild.exe' -or $_.CommandLine -match "
        "'(?i)(vite(?:\\.js)?|npm(?:-cli\\.js)?\\s+run\\s+(dev|preview))') }; "
        "$ids = @($matches.ProcessId | Sort-Object -Unique); "
        "if ($ids.Count -gt 0) { Stop-Process -Id $ids -Force -ErrorAction SilentlyContinue; "
        "$ids -join ',' }"
    )
    stopped = run_capture(
        command_argv(
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            script,
        )
    )
    if stopped:
        print(
            f"Stopped Hydro Operations development tooling that was locking node_modules "
            f"(process IDs: {stopped}).",
            flush=True,
        )


def deploy_dependencies_ready() -> bool:
    """Return true when the locked top-level dependency tree is already usable."""
    package_lock = APP_DIR / "package-lock.json"
    required = (
        APP_DIR / "node_modules" / ".bin" / ("vite.cmd" if os.name == "nt" else "vite"),
        APP_DIR / "node_modules" / ".bin" / ("tsc.cmd" if os.name == "nt" else "tsc"),
    )
    if not all(path.is_file() for path in required):
        return False
    expected_fingerprint = hashlib.sha256(package_lock.read_bytes()).hexdigest()
    try:
        installed_fingerprint = DEPENDENCY_STAMP.read_text(encoding="ascii").strip()
    except OSError:
        return False
    if installed_fingerprint != expected_fingerprint:
        return False
    try:
        installed_rayfin_version()
        run_capture(npm24("ls", "--depth=0", "--json"), cwd=APP_DIR)
        return True
    except DeployError:
        return False


def ensure_deploy_dependencies() -> None:
    """Restore the locked Node toolchain and verify the local Rayfin CLI."""
    native_tool = (APP_DIR / "node_modules" / "@microsoft" / "rayfin-cli" / "node_modules"
                   / "@esbuild" / "win32-x64" / "esbuild.exe")
    if os.name == "nt" and len(str(native_tool)) >= 260:
        raise DeployError(
            f"Windows native-tool path is too long ({len(str(native_tool))} characters): {native_tool}. "
            "Use a shorter repository path, then retry; existing deployment state is retained."
        )
    manifests = (APP_DIR / "package.json", APP_DIR / "package-lock.json")
    missing = [path.name for path in manifests if not path.is_file()]
    if missing:
        raise DeployError(
            "Hydro Operations dependency manifest is incomplete; missing "
            f"{', '.join(missing)}. Restore the files from Git and retry."
        )
    if not shutil.which("npx"):
        raise DeployError(
            "Node.js/npm/npx are not installed or not on PATH. Install Node.js from "
            "https://nodejs.org/ (npm and npx are included), reopen the launcher, and retry. "
            "The deployer downloads Node 24 and installs Rayfin automatically afterward."
        )

    if deploy_dependencies_ready():
        print(
            f"Locked Hydro Operations dependencies already ready "
            f"(Rayfin {installed_rayfin_version()}); skipping npm ci.",
            flush=True,
        )
        return

    stop_hydro_node_tooling()
    print("Restoring locked Hydro Operations npm dependencies (including Rayfin)...", flush=True)
    try:
        command = npm24("ci", "--no-audit", "--no-fund", "--prefer-offline")
        try:
            run_stream(command, cwd=APP_DIR)
        except DeployError as exc:
            if (re.search(r"\b(?:ENOENT|ENAMETOOLONG|EACCES)\b", str(exc))
                    or not re.search(r"\b(?:ENOTEMPTY|EPERM|EBUSY)\b", str(exc))):
                raise
            print(
                "npm reported a file-lock/cleanup error; stopping app tooling and retrying once...",
                flush=True,
            )
            stop_hydro_node_tooling()
            run_stream(command, cwd=APP_DIR)
        version = installed_rayfin_version()
        DEPENDENCY_STAMP.write_text(
            hashlib.sha256((APP_DIR / "package-lock.json").read_bytes()).hexdigest(),
            encoding="ascii",
        )
    except DeployError as exc:
        raise DeployError(
            "Could not restore or verify the locked Hydro Operations npm dependencies. "
            "Check internet/proxy access to npm, write access to HydroOperationsApp/node_modules, "
            f"and package-lock.json, then retry. Underlying error: {exc}"
        ) from exc
    print(f"Rayfin dependency ready: {version}", flush=True)


def resolve_tenant_id(tenant: str) -> str:
    if GUID_RE.fullmatch(tenant):
        return tenant.lower()
    if not TENANT_RE.fullmatch(tenant):
        raise DeployError("Tenant must be a GUID or domain name.")
    response = get_with_read_retry(
        f"https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration",
        timeout=30, allow_redirects=False,
    )
    response.raise_for_status()
    match = re.fullmatch(
        r"https://login\.microsoftonline\.com/([0-9a-fA-F-]{36})/v2\.0",
        str(response.json().get("issuer") or ""),
    )
    if not match or not GUID_RE.fullmatch(match[1]):
        raise DeployError("The tenant domain did not resolve to an authoritative Entra tenant GUID.")
    return match[1].lower()


def ensure_azure_tenant(tenant: str) -> str:
    tenant_id = resolve_tenant_id(tenant)
    account = json.loads(run_capture(az("account", "show", "-o", "json")))
    active = str(account.get("tenantId") or "")
    if active.casefold() != tenant_id:
        raise DeployError(
            f"Azure CLI is signed into tenant {active or '(unknown)'}, not {tenant} ({tenant_id}). "
            "Use the local app's Switch button with the target tenant, then retry."
        )
    user = (account.get("user") or {}).get("name") or "current Azure CLI user"
    print(f"Azure identity: {user} (tenant {active})", flush=True)
    return tenant_id


def isolated_azure_cli_config(tenant: str) -> Path:
    """Return the tenant-scoped cache used only for CAE reauthentication."""
    safe_tenant = re.sub(r"[^A-Za-z0-9._-]", "_", tenant).casefold()
    pointer = AZURE_CLI_SESSION_ROOT / f"{safe_tenant}.active"
    if pointer.exists():
        try:
            name = pointer.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise DeployError("Could not read the active tenant-scoped CLI session.") from exc
        if not re.fullmatch(re.escape(safe_tenant) + r"\.session-[a-z0-9_]+", name):
            raise DeployError("Active tenant-scoped CLI session has an invalid directory name.")
        directory = AZURE_CLI_SESSION_ROOT / name
        if not directory.is_dir():
            raise DeployError("The active tenant-scoped CLI session directory is missing.")
        return directory
    return AZURE_CLI_SESSION_ROOT / safe_tenant


def prefer_tenant_scoped_azure_cli_config(tenant: str) -> bool:
    """Reuse a previously refreshed tenant cache before consulting the default cache."""
    config_dir = isolated_azure_cli_config(tenant)
    if not config_dir.is_dir():
        return False
    profile_path = config_dir / "azureProfile.json"
    try:
        profile = json.loads(profile_path.read_text(encoding="utf-8-sig")) if profile_path.is_file() else {}
    except (OSError, json.JSONDecodeError) as exc:
        raise DeployError(
            f"Could not read the tenant-scoped Azure CLI profile at {profile_path}. "
            "Use the local app's Switch button to refresh this tenant session."
        ) from exc
    accounts = profile.get("subscriptions", []) if isinstance(profile, dict) else None
    if not isinstance(accounts, list) or any(not isinstance(account, dict) for account in accounts):
        raise DeployError("The tenant-scoped Azure CLI profile has an invalid account list.")
    if not any(str(account.get("tenantId") or "").casefold() == tenant.casefold() for account in accounts):
        print(
            "No target-tenant account in the tenant-scoped cache; retaining the existing "
            "Azure CLI configuration for explicit tenant verification.",
            flush=True,
        )
        return False
    os.environ["AZURE_CONFIG_DIR"] = str(config_dir)
    print(f"Reusing tenant-scoped Azure CLI session at {config_dir}.", flush=True)
    return True


def secure_private_directory(directory: Path, *, recursive: bool = False) -> None:
    """Create an owner-only directory, including an explicit Windows ACL."""
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)
        if os.name == "nt":
            identity = run_capture(command_argv("whoami", "/user", "/fo", "csv", "/nh"))
            sid_match = re.search(r"S-\d+(?:-\d+)+", identity)
            if not sid_match:
                raise DeployError("Could not determine the current Windows user SID.")
            acl_command = command_argv(
                "icacls",
                str(directory),
                "/inheritance:r",
                "/grant:r",
                f"*{sid_match.group(0)}:(OI)(CI)F",
                "/grant:r",
                "*S-1-5-18:(OI)(CI)F",
            )
            run_capture(acl_command)
            if recursive and any(directory.iterdir()):
                run_capture(
                    command_argv(
                        "icacls",
                        str(directory / "*"),
                        "/inheritance:r",
                        "/grant:r",
                        f"*{sid_match.group(0)}:F",
                        "/grant:r",
                        "*S-1-5-18:F",
                        "/T",
                        "/C",
                    )
                )
    except (OSError, DeployError) as exc:
        raise DeployError(
            f"Could not secure the tenant-scoped Azure CLI cache at {directory}."
        ) from exc


@contextmanager
def azure_cli_authentication_environment() -> Generator[None, None, None]:
    """Keep browser login and child commands on the same cache on every OS."""
    settings = CLI_BROWSER_AUTH_SETTINGS
    previous = {key: os.environ.get(key) for key in settings}
    os.environ.update(settings)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def graph_claims_challenge(tenant: str) -> str | None:
    """Read Graph's actual CAE challenge using the CLI command's resource."""
    try:
        payload = json.loads(run_capture(az(
            "account", "get-access-token", "--tenant", tenant,
            "--resource", "https://graph.microsoft.com/", "-o", "json",
        )))
    except DeployError as exc:
        if not STALE_TOKEN_CHALLENGE_RE.search(str(exc)):
            raise
        print("Graph token acquisition requires sign-in; requesting Graph-scoped login.", flush=True)
        return None
    except ValueError as exc:
        raise DeployError("Azure CLI returned invalid Microsoft Graph token metadata.") from exc
    token = payload.get("accessToken") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise DeployError("Azure CLI returned an empty Microsoft Graph token.")
    try:
        response = requests.get(
            "https://graph.microsoft.com/v1.0/applications?$top=1&$select=appId",
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise DeployError("Could not read the Microsoft Graph authentication challenge.") from exc
    if response.status_code == 200:
        print("Microsoft Graph accepts the cached token; reusing the existing CLI session without sign-in.", flush=True)
        return ""
    header = response.headers.get("WWW-Authenticate", "")
    match = re.search(r'\bclaims="([A-Za-z0-9_+/=-]+)"', header)
    if response.status_code != 401 or 'error="insufficient_claims"' not in header or not match:
        raise DeployError(
            f"Microsoft Graph challenge probe returned HTTP {response.status_code} "
            "without a usable CAE claims challenge."
        )
    encoded = match[1]
    try:
        claims = json.loads(base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True))
    except (ValueError, UnicodeDecodeError) as exc:
        raise DeployError("Microsoft Graph returned an invalid CAE claims challenge.") from exc
    if not isinstance(claims, dict) or not isinstance(claims.get("access_token"), dict):
        raise DeployError("Microsoft Graph CAE challenge is missing access_token claims.")
    print("Microsoft Graph requires a claims-aware sign-in; retaining its resource challenge.", flush=True)
    return encoded


def reauthenticate_azure_cli(tenant: str, operation: str, *, graph: bool = False) -> None:
    challenge = graph_claims_challenge(tenant) if graph else None
    if graph:
        if challenge == "":
            return
        identity = tenant.casefold()
        if identity in _GRAPH_INTERACTIVE_ATTEMPTS:
            raise DeployError(
                "Microsoft Graph still requires interaction after the deployment's sign-in attempt. "
                "No further sign-in popup will be opened; verify the resource sign-in policy before retrying."
            )
        ensure_azure_tenant(tenant)
        _GRAPH_INTERACTIVE_ATTEMPTS.add(identity)
        print(
            f"Microsoft Graph requires sign-in before {operation}; reusing the existing CLI cache. "
            "One interactive Graph sign-in is allowed per deployment process.",
            flush=True,
        )
        # Match CLI resource_to_scopes("https://graph.microsoft.com/"), including its slash.
        run_stream(az(
            "login", "--tenant", tenant, "--allow-no-subscriptions",
            "--scope", "https://graph.microsoft.com//.default",
            *(("--claims-challenge", challenge) if challenge else ()),
            "--only-show-errors", "--output", "none",
        ))
        ensure_azure_tenant(tenant)
        return
    print(
        f"Azure CLI authentication needs to be refreshed before {operation}. "
        f"Opening Microsoft sign-in for tenant {tenant}...",
        flush=True,
    )
    safe_tenant = re.sub(r"[^A-Za-z0-9._-]", "_", tenant).casefold()
    secure_private_directory(AZURE_CLI_SESSION_ROOT)
    try:
        config_dir = Path(tempfile.mkdtemp(prefix=f"{safe_tenant}.session-", dir=AZURE_CLI_SESSION_ROOT))
    except OSError as exc:
        raise DeployError("Could not create a fresh tenant-scoped CLI session; existing sessions are unchanged.") from exc
    secure_private_directory(config_dir)
    previous_config = os.environ.get("AZURE_CONFIG_DIR")
    os.environ["AZURE_CONFIG_DIR"] = str(config_dir)
    print(f"Using fresh Azure CLI session at {config_dir}; existing sessions remain untouched.", flush=True)
    try:
        run_stream(
            az(
                "login",
                "--tenant",
                tenant,
                "--allow-no-subscriptions",
                "--only-show-errors",
                "--output",
                "none",
            )
        )
        ensure_azure_tenant(tenant)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=f"{safe_tenant}.active-",
            dir=AZURE_CLI_SESSION_ROOT, delete=False,
        ) as stream:
            stream.write(config_dir.name)
            stream.flush()
            os.fsync(stream.fileno())
            temporary = Path(stream.name)
        try:
            temporary.replace(AZURE_CLI_SESSION_ROOT / f"{safe_tenant}.active")
        finally:
            if temporary.exists():
                temporary.unlink()
    except (OSError, DeployError) as exc:
        if previous_config is None:
            os.environ.pop("AZURE_CONFIG_DIR", None)
        else:
            os.environ["AZURE_CONFIG_DIR"] = previous_config
        raise DeployError(
            "Fresh Azure CLI sign-in or session activation failed; previous sessions were preserved. "
            f"Underlying error: {exc}"
        ) from exc


def run_with_azure_cli_reauthentication(
    tenant: str,
    operation: str,
    action: Callable[[], T],
    *,
    graph: bool = False,
) -> T:
    """Recover a stale token once, preserving Graph's resource claims."""
    try:
        return action()
    except DeployError as exc:
        if not STALE_TOKEN_CHALLENGE_RE.search(str(exc)):
            raise

    try:
        _FABRIC_TOKEN_CACHE.clear()
        if graph:
            reauthenticate_azure_cli(tenant, operation, graph=True)
        else:
            reauthenticate_azure_cli(tenant, operation)
    except DeployError as exc:
        raise AzureCliReauthenticationError(str(exc)) from exc
    delays = (0, 2, 5, 10, 20) if graph else (0,)
    for attempt, delay in enumerate(delays):
        if delay:
            print(f"Waiting {delay}s for Microsoft Graph claims propagation before {operation}.", flush=True)
            time.sleep(delay)
        try:
            return action()
        except DeployError as exc:
            if not STALE_TOKEN_CHALLENGE_RE.search(str(exc)):
                raise AzureCliReauthenticationError(str(exc)) from exc
            if attempt + 1 == len(delays):
                raise AzureCliReauthenticationError(
                    f"Azure CLI authentication was still rejected by Continuous Access Evaluation while "
                    f"{operation}, even after a resource-aware tenant-scoped login. "
                    "Deployment stopped without bypassing Conditional Access. "
                    "The resource still rejects the CLI credential; deployment is not verified."
                ) from exc
    raise AssertionError("Authentication retry schedule must not be empty.")


def fabric_headers(tenant: str) -> dict[str, str]:
    key = (tenant.casefold(), os.environ.get("AZURE_CONFIG_DIR", ""))
    cached = _FABRIC_TOKEN_CACHE.get(key)
    if cached is not None and cached[0] > time.time() + 120:
        return {"Authorization": f"Bearer {cached[1]}"}
    _FABRIC_TOKEN_CACHE.pop(key, None)
    command = az(
        "account",
        "get-access-token",
        "--tenant",
        tenant,
        "--resource",
        "https://api.fabric.microsoft.com",
        "-o",
        "json",
    )
    output = run_with_azure_cli_reauthentication(
        tenant,
        "accessing the Fabric workspace",
        lambda: run_capture(command),
    )
    try:
        metadata = json.loads(output)
    except json.JSONDecodeError as error:
        raise DeployError("Azure CLI did not return valid Fabric token metadata.") from error
    if not isinstance(metadata, dict):
        raise DeployError("Azure CLI Fabric token metadata must be an object.")
    token, expires = metadata.get("accessToken"), metadata.get("expires_on")
    if not isinstance(token, str) or not token.strip() or type(expires) is not int:
        raise DeployError("Azure CLI Fabric token metadata requires accessToken and expires_on; upgrade Azure CLI.")
    if expires <= time.time():
        raise DeployError("Azure CLI returned an expired Fabric token; sign in again.")
    if GUID_RE.fullmatch(tenant) and str(metadata.get("tenant", "")).casefold() != tenant.casefold():
        raise DeployError("Azure CLI returned a Fabric token for a different tenant.")
    _FABRIC_TOKEN_CACHE[key] = (expires, token)
    return {"Authorization": f"Bearer {token}"}


def fabric_get(path: str, headers: dict[str, str]) -> dict[str, Any]:
    response = get_with_read_retry(f"{FABRIC_BASE}/{path.lstrip('/')}", headers=headers, timeout=60)
    if not response.ok:
        raise DeployError(f"Fabric API GET {path} failed: HTTP {response.status_code} {response.text}")
    return response.json()


def check_capacity_availability(capacity_id: str, headers: dict[str, str]) -> None:
    url = f"{FABRIC_BASE}/capacities"
    seen_tokens: set[str] = set()
    while True:
        response = get_with_read_retry(url, headers=headers, timeout=60)
        if response.status_code == 403:
            print(
                "WARNING: Capacity-list access is unavailable. Capacity state is unverified; "
                "the mandatory deployment endpoint checks must still pass.",
                flush=True,
            )
            return
        if not response.ok:
            raise DeployError(
                f"Fabric capacity availability check failed: HTTP {response.status_code} {response.text}"
            )
        page = response.json()
        if not isinstance(page, dict):
            raise DeployError("Fabric capacity availability response is not an object.")
        items = page.get("value")
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise DeployError("Fabric capacity availability response omitted a valid capacity list.")
        for item in items:
            if str(item.get("id") or "").casefold() != capacity_id.casefold():
                continue
            state = item.get("state")
            if state != "Active":
                raise DeployError(
                    f"Assigned Fabric capacity '{item.get('displayName') or capacity_id}' "
                    f"({capacity_id}) is {state or 'in an unknown state'}, not Active. "
                    "Deployment stopped before changing SPA, agents or Rayfin state. "
                    "Ask the capacity owner to restore availability, then rerun this command. "
                    "No resume, resize or reassignment was attempted."
                )
            print(f"Assigned Fabric capacity is Active ({capacity_id}).", flush=True)
            return
        token = page.get("continuationToken")
        if not token:
            if page.get("continuationUri"):
                raise DeployError("Fabric capacity pagination omitted its continuation token.")
            break
        if not isinstance(token, str) or token in seen_tokens:
            raise DeployError("Fabric capacity pagination returned an invalid or repeated token.")
        seen_tokens.add(token)
        url = f"{FABRIC_BASE}/capacities?continuationToken={quote(token, safe='')}"
    print(
        f"WARNING: Assigned capacity {capacity_id} is not visible to this identity. "
        "Capacity state is unverified; the mandatory deployment endpoint checks must still pass.",
        flush=True,
    )


def resolve_workspace(workspace: str, tenant: str) -> tuple[str, str, str]:
    headers = fabric_headers(tenant)
    if GUID_RE.fullmatch(workspace):
        item = fabric_get(f"workspaces/{workspace}", headers)
        capacity_id = str(item.get("capacityId") or "")
        if not GUID_RE.fullmatch(capacity_id):
            raise DeployError(f"Fabric workspace '{workspace}' is not assigned to a usable capacity.")
        check_capacity_availability(capacity_id, headers)
        return workspace, str(item.get("displayName") or workspace), capacity_id

    matches: list[dict[str, Any]] = []
    url: str | None = f"{FABRIC_BASE}/workspaces"
    while url:
        response = get_with_read_retry(url, headers=headers, timeout=60)
        if not response.ok:
            raise DeployError(f"Could not list Fabric workspaces: HTTP {response.status_code} {response.text}")
        page = response.json()
        matches.extend(
            item
            for item in page.get("value", [])
            if str(item.get("displayName") or "").casefold() == workspace.casefold()
        )
        url = page.get("continuationUri")
    if not matches:
        raise DeployError(f"No accessible Fabric workspace named '{workspace}' was found.")
    if len(matches) > 1:
        ids = ", ".join(str(item.get("id")) for item in matches)
        raise DeployError(f"Multiple workspaces are named '{workspace}': {ids}. Use the workspace GUID.")
    workspace_id = str(matches[0]["id"])
    capacity_id = str(matches[0].get("capacityId") or "")
    if not GUID_RE.fullmatch(capacity_id):
        item = fabric_get(f"workspaces/{workspace_id}", headers)
        capacity_id = str(item.get("capacityId") or "")
    if not GUID_RE.fullmatch(capacity_id):
        raise DeployError(f"Fabric workspace '{workspace}' is not assigned to a usable capacity.")
    check_capacity_availability(capacity_id, headers)
    return workspace_id, str(matches[0]["displayName"]), capacity_id


def warn_live_auth(message: str) -> None:
    print(
        f"WARNING: {message}\n"
        "Fabric app deployment will continue, but browser sign-in and live Fabric data features "
        "may remain unavailable until an Entra administrator completes the SPA setup.",
        flush=True,
    )


def existing_spa_candidate(tenant: str) -> str | None:
    values, _ = current_rayfin_target()
    candidate = values.get("RAYFIN_PUBLIC_AAD_CLIENT_ID", "")
    configured_tenant = values.get("RAYFIN_PUBLIC_TENANT_ID", "")
    if configured_tenant.casefold() == tenant.casefold() and GUID_RE.fullmatch(candidate):
        return candidate
    return None


def ensure_spa_service_principal(client_id: str) -> None:
    try:
        run_capture(az("ad", "sp", "show", "--id", client_id, "--output", "none"))
        return
    except DeployError:
        pass

    try:
        run_capture(az("ad", "sp", "create", "--id", client_id, "--output", "none"))
        print(f"Created tenant service principal for SPA {client_id}.", flush=True)
    except DeployError as exc:
        warn_live_auth(
            f"The enterprise application/service principal for SPA {client_id} is missing and "
            f"could not be created ({exc}). Consent can be granted after an Entra administrator "
            "creates the enterprise application."
        )


def resolve_spa(client_id: str | None, tenant: str) -> str | None:
    if client_id:
        if not GUID_RE.fullmatch(client_id):
            raise DeployError("SPA client id must be a GUID.")
        try:
            run_with_azure_cli_reauthentication(
                tenant, "verifying the requested tenant SPA app registration",
                lambda: run_capture(az("ad", "app", "show", "--id", client_id, "--output", "none")),
                graph=True,
            )
            print(f"Using requested SPA app registration: {client_id}", flush=True)
        except DeployError as exc:
            raise DeployError(
                f"The requested SPA {client_id} could not be verified. Deployment stopped "
                f"before changing Rayfin state. Underlying error: {exc}"
            ) from exc
        ensure_spa_service_principal(client_id)
        return client_id

    fallback = existing_spa_candidate(tenant)
    discovery_command = az(
        "ad",
        "app",
        "list",
        "--display-name",
        APP_DISPLAY_NAME,
        "--query",
        "[].appId",
        "-o",
        "json",
    )
    try:
        discovery_output = run_with_azure_cli_reauthentication(
            tenant,
            "discovering the tenant SPA app registration",
            lambda: run_capture(discovery_command),
            graph=True,
        )
    except AzureCliReauthenticationError:
        raise
    except DeployError as exc:
        if fallback and not STALE_TOKEN_CHALLENGE_RE.search(str(exc)):
            warn_live_auth(
                f"Tenant SPA discovery failed ({exc}); reusing the unverified client ID "
                f"from the existing Rayfin environment: {fallback}."
            )
            return fallback
        if not STALE_TOKEN_CHALLENGE_RE.search(str(exc)):
            warn_live_auth(f"Tenant SPA discovery failed and no existing client ID is available ({exc}).")
            return None
        raise
    try:
        apps = json.loads(discovery_output)
    except json.JSONDecodeError as exc:
        if fallback:
            warn_live_auth(
                f"Tenant SPA discovery failed ({exc}); reusing the unverified client ID "
                f"from the existing Rayfin environment: {fallback}."
            )
            return fallback
        warn_live_auth(f"Tenant SPA discovery failed and no existing client ID is available ({exc}).")
        return None
    if len(apps) == 1:
        print(f"Reusing tenant SPA app registration: {apps[0]}", flush=True)
        app_id = str(apps[0])
        ensure_spa_service_principal(app_id)
        return app_id
    if len(apps) > 1:
        if fallback and fallback in apps:
            warn_live_auth(
                f"Multiple app registrations are named '{APP_DISPLAY_NAME}'; reusing the "
                f"existing Rayfin client ID {fallback}."
            )
            return fallback
        warn_live_auth(
            f"Multiple app registrations are named '{APP_DISPLAY_NAME}' and none can be "
            "selected safely. Enter the intended SPA client ID on a later deployment."
        )
        return None

    print(f"Creating tenant SPA app registration '{APP_DISPLAY_NAME}'...", flush=True)
    try:
        app_id = run_capture(
            az(
                "ad",
                "app",
                "create",
                "--display-name",
                APP_DISPLAY_NAME,
                "--sign-in-audience",
                "AzureADMyOrg",
                "--query",
                "appId",
                "-o",
                "tsv",
            )
        )
    except DeployError as exc:
        warn_live_auth(
            f"Could not create the single-tenant SPA '{APP_DISPLAY_NAME}'. "
            "Ask an Application Administrator / Cloud Application Administrator to create it "
            "and configure its SPA redirect URIs and delegated permissions. Ask a Privileged "
            "Role Administrator / Global Administrator to grant tenant-wide admin consent. "
            "The deployed hosting URL can be added afterward. "
            f"Underlying Azure CLI error: {exc}"
        )
        return None
    if not GUID_RE.fullmatch(app_id):
        warn_live_auth(f"Azure CLI returned an invalid SPA client ID: {app_id!r}.")
        return None
    print(f"Created SPA app registration: {app_id}", flush=True)
    ensure_spa_service_principal(app_id)
    return app_id


def read_rayfin_env(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if env_path.exists():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            if "=" not in raw or raw.lstrip().startswith("#"):
                continue
            key, value = raw.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def current_rayfin_target() -> tuple[dict[str, str], dict[str, Any] | None]:
    values = read_rayfin_env(RAYFIN_DIR / ".env")

    state_path = RAYFIN_DIR / ".deployments.json"
    if not state_path.exists():
        return values, None
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        active = state.get("active")
        deployment = (state.get("deployments") or {}).get(active)
        return values, deployment if isinstance(deployment, dict) else None
    except (json.JSONDecodeError, OSError):
        return values, None


def fabric_item_exists(workspace_id: str, item_id: str, tenant: str) -> bool:
    """Return false for deleted saved items; fail for other Fabric API errors."""
    if not GUID_RE.fullmatch(item_id):
        return False
    response = get_with_read_retry(
        f"{FABRIC_BASE}/workspaces/{workspace_id}/items/{item_id}",
        headers=fabric_headers(tenant),
        timeout=60,
    )
    if response.status_code == 200:
        return True
    if response.status_code == 404:
        return False
    raise DeployError(
        f"Could not validate saved Fabric item {item_id}: "
        f"HTTP {response.status_code} {response.text}"
    )


def regional_rayfin_endpoint_matches(
    api_url: str, capacity_id: str, workspace_id: str, item_id: str, tenant: str
) -> bool:
    if not all(GUID_RE.fullmatch(value) for value in (capacity_id, workspace_id, item_id, tenant)):
        return False
    expected_path = (
        f"/v1/tenants/{tenant}/workspaces/{workspace_id}"
        f"/appbackends/{item_id}/BaaSService"
    )
    if not re.fullmatch(
        r"https://[a-z][a-z0-9-]*\.pbidedicated\.windows\.net"
        + re.escape(expected_path),
        api_url.rstrip("/"),
        re.IGNORECASE,
    ):
        return False
    headers = fabric_headers(tenant)
    workspace = fabric_get(f"workspaces/{workspace_id}", headers)
    if str(workspace.get("capacityId") or "").casefold() != capacity_id.casefold():
        return False
    properties = fabric_get(
        f"workspaces/{workspace_id}/appBackends/{item_id}/__private/extended-properties",
        headers,
    )
    endpoint = (properties.get("extendedProperties") or {}).get("BaaSEndpoint")
    return isinstance(endpoint, str) and endpoint.rstrip("/") == api_url.rstrip("/")


def rayfin_api_targets_capacity(
    values: dict[str, str], deployment: dict[str, Any], capacity_id: str
) -> bool:
    expected_path = f"/capacities/{capacity_id.casefold()}/"
    urls = (
        values.get("RAYFIN_PUBLIC_API_URL", ""),
        str(deployment.get("fabricApiUrl") or ""),
    )
    if all(expected_path in url.casefold() for url in urls):
        return True
    if not urls[0] or urls[0].rstrip("/") != urls[1].rstrip("/"):
        return False
    return regional_rayfin_endpoint_matches(
        urls[0], capacity_id,
        str(deployment.get("fabricWorkspaceId") or ""),
        str(deployment.get("fabricItemId") or ""),
        str(deployment.get("fabricTenantId") or ""),
    )


def validate_rayfin_endpoint_contract(
    capacity_id: str, workspace_id: str, item_id: str, tenant: str
) -> str:
    values, deployment = current_rayfin_target()
    env_url = values.get("RAYFIN_PUBLIC_API_URL", "").rstrip("/")
    deployment_url = str((deployment or {}).get("fabricApiUrl") or "").rstrip("/")
    if not env_url or env_url != deployment_url:
        raise DeployError(
            "Rayfin endpoint validation failed: rayfin/.env and deployment state do not "
            "contain the same API URL."
        )

    parsed = urlparse(env_url)
    expected_host = f"{capacity_id.replace('-', '').casefold()}.pbidedicated.windows.net"
    expected_path = (
        f"/webapi/capacities/{capacity_id.casefold()}/workloads/baas/baasservice/"
        f"automatic/v1/workspaces/{workspace_id.casefold()}/appbackends/{item_id.casefold()}"
    )
    capacity_endpoint = (
        parsed.scheme == "https"
        and parsed.netloc == expected_host
        and parsed.path.rstrip("/").casefold() == expected_path
        and not parsed.query
        and not parsed.fragment
    )
    if not capacity_endpoint and not regional_rayfin_endpoint_matches(
        env_url, capacity_id, workspace_id, item_id, tenant
    ):
        raise DeployError(
            "Rayfin endpoint validation failed: generated API URL does not target the current "
            f"capacity/workspace/AppBackend ({capacity_id}/{workspace_id}/{item_id}). "
            f"Found: {env_url or '(missing)'}"
        )
    print("Validated Rayfin endpoint against the current Fabric deployment.", flush=True)
    return env_url


def validate_rayfin_publishable_key() -> str:
    values, deployment = current_rayfin_target()
    env_key = values.get("RAYFIN_PUBLIC_PUBLISHABLE_KEY", "")
    deployment_key = str((deployment or {}).get("publishableKey") or "")
    if not env_key.startswith("pk-") or env_key != deployment_key:
        raise DeployError(
            "Rayfin publishable-key validation failed: rayfin/.env and deployment state "
            "do not contain the same valid publishable key."
        )
    return env_key


def validate_appbackend_cors(
    api_url: str, hosting_url: str, publishable_key: str, *, energy_enabled: bool = False
) -> None:
    origin = urlparse(hosting_url).scheme + "://" + str(urlparse(hosting_url).netloc)
    preflight_headers = {
        "Origin": origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type,x-publishable-key",
    }
    post_headers = {
        "Origin": origin,
        "Content-Type": "application/json",
        "x-publishable-key": publishable_key,
    }
    post_bodies = {
        "/graphql": {"query": "query { __typename }"},
        "/api/auth/v1/token": {},
        "/connectors/hydrolakehouse/graphql": {"query": "query { __typename }"},
        "/connectors/hydrooperations/graphql": {"query": "query { __typename }"},
    }
    paths = APPBACKEND_CORS_PATHS
    if energy_enabled:
        paths = (*paths, "/connectors/hydrogeo/graphql")
        post_bodies["/connectors/hydrogeo/graphql"] = {"query": "query { __typename }"}
    failures: list[str] = []
    for path in paths:
        last_failure = "no response"
        for delay in APPBACKEND_READINESS_DELAYS:
            if delay:
                time.sleep(delay)
            try:
                response = requests.options(
                    f"{api_url}{path}",
                    headers=preflight_headers,
                    timeout=60,
                )
                allow_origin = response.headers.get("Access-Control-Allow-Origin", "")
                allow_headers = {
                    value.strip().casefold()
                    for value in response.headers.get(
                        "Access-Control-Allow-Headers", ""
                    ).split(",")
                    if value.strip()
                }
                required_headers = {"authorization", "content-type", "x-publishable-key"}
                if not (
                    200 <= response.status_code < 300
                    and allow_origin in {"*", origin}
                    and required_headers.issubset(allow_headers)
                ):
                    last_failure = (
                        f"preflight HTTP {response.status_code}; Access-Control-Allow-Origin="
                        f"{allow_origin or '(missing)'}; Access-Control-Allow-Headers="
                        f"{response.headers.get('Access-Control-Allow-Headers', '(missing)')}"
                    )
                    continue

                post_response = requests.post(
                    f"{api_url}{path}",
                    headers=post_headers,
                    json=post_bodies[path],
                    timeout=60,
                )
                post_allow_origin = post_response.headers.get(
                    "Access-Control-Allow-Origin", ""
                )
                expected_status = (
                    post_response.status_code == 401
                    if path.startswith("/connectors/")
                    else post_response.status_code == 200
                    if path == "/graphql"
                    else 200 <= post_response.status_code < 500
                    and post_response.status_code not in {404, 405}
                )
                if expected_status and post_allow_origin in {"*", origin}:
                    print(
                        f"Validated AppBackend browser path: {path} "
                        f"(preflight HTTP {response.status_code}, POST HTTP "
                        f"{post_response.status_code}, origin {post_allow_origin}).",
                        flush=True,
                    )
                    break
                last_failure = (
                    f"POST HTTP {post_response.status_code}; Access-Control-Allow-Origin="
                    f"{post_allow_origin or '(missing)'}"
                )
            except requests.RequestException as exc:
                last_failure = str(exc)
        else:
            failures.append(f"- {path}: {last_failure}")

    if failures:
        raise DeployError(
            "AppBackend browser readiness failed after runtime settings were reapplied:\n"
            + "\n".join(failures)
            + "\nThe deployment is not healthy; do not treat the hosted HTML page as success."
        )


def _canonical_graph_binding(raw: str) -> str:
    value = raw.strip()
    if value in ("", "''", '""'):
        return ""
    cli_quoted = value.startswith('"') and value.endswith('"')
    if value.startswith("'") and value.endswith("'"):
        value = value[1:-1]
    if len(value) > 1024 * 1024:
        raise DeployError("The operator-provided Ontology graph binding exceeds the producer size limit.")
    # Undo only the bounded Rayfin 1.36 writer/reader mismatch, at the producer.
    # The browser still accepts strict JSON only; identities are verified below.
    for layer in range(16):
        try:
            decoded = json.loads(value)
        except ValueError:
            if not cli_quoted or not value.startswith("{") or not value.endswith("}"):
                break
            try:
                decoded = json.loads('"' + value + '"')
            except ValueError:
                break
            if len(decoded) >= len(value):
                break
            value = decoded
            continue
        if isinstance(decoded, dict):
            try:
                encoded = json.dumps(decoded, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            except ValueError:
                break
            encoded = re.sub(
                r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})',
                lambda match: "\\u" + format(ord(json.loads('"' + match.group(0) + '"')), "04x"),
                encoded,
            )
            return encoded.replace("'", r"\u0027").replace("$", r"\u0024")
        if layer == 0 and cli_quoted and isinstance(decoded, str):
            value = decoded
            continue
        break
    raise DeployError("The operator-provided Ontology graph binding is invalid JSON.")


def _public_config_value(values: dict[str, str], key: str) -> str:
    value = values.get(key, "").strip()
    if key == "RAYFIN_PUBLIC_ONTOLOGY_GRAPH_BINDING":
        return _canonical_graph_binding(value)
    if value.startswith('"') and value.endswith('"'):
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, str) else value
        except ValueError:
            return value[1:-1]
    return value[1:-1] if value.startswith("'") and value.endswith("'") else value


def _workspace_artifacts(workspace_id: str, headers: dict[str, str]) -> list[dict[str, Any]]:
    path = f"workspaces/{workspace_id}/items"
    next_path: str | None = path
    seen_pages: set[str] = set()
    items: list[dict[str, Any]] = []
    while next_path:
        if next_path in seen_pages or len(seen_pages) >= 100:
            raise DeployError("Target-workspace artifact listing exceeded its pagination bound.")
        seen_pages.add(next_path)
        page = fabric_get(next_path, headers)
        entries = page.get("value")
        if not isinstance(entries, list) or any(
            not isinstance(item, dict) or not item.get("id") or not item.get("type")
            or not item.get("displayName")
            or (item.get("workspaceId") and str(item["workspaceId"]).casefold() != workspace_id.casefold())
            for item in entries
        ):
            raise DeployError("Target-workspace artifact listing is malformed or contains another workspace.")
        items.extend(entries)
        continuation = page.get("continuationUri")
        token = page.get("continuationToken")
        next_path = None
        if continuation:
            if not isinstance(continuation, str):
                raise DeployError("Invalid Fabric artifact continuation URI.")
            parsed = urlparse(continuation)
            if (
                parsed.scheme != "https" or parsed.netloc != "api.fabric.microsoft.com"
                or parsed.path != f"/v1/{path}" or parsed.fragment
            ):
                raise DeployError("Refusing artifact continuation outside the selected workspace.")
            next_path = path + (f"?{parsed.query}" if parsed.query else "")
        elif token:
            if not isinstance(token, str):
                raise DeployError("Invalid Fabric artifact continuation token.")
            next_path = f"{path}?continuationToken={quote(token, safe='')}"
    if len({item["id"] for item in items}) != len(items):
        raise DeployError("Target-workspace artifact listing contains duplicate identities.")
    return items


def _lineage_graph_binding(
    workspace_id: str,
    ontology: dict[str, Any],
    items: list[dict[str, Any]],
    headers: dict[str, str],
) -> dict[str, str] | None:
    ontology_id = str(ontology["id"])
    metadata = fabric_get(
        f"workspaces/{workspace_id}/ontologies/{quote(ontology_id, safe='')}", headers
    )
    if (
        metadata.get("id") != ontology_id
        or (metadata.get("workspaceId") and str(metadata["workspaceId"]).casefold() != workspace_id.casefold())
        or not isinstance(metadata.get("properties"), dict)
        or type(metadata["properties"].get("generation")) is not int
        or metadata["properties"]["generation"] != 2
    ):
        raise DeployError("The selected Ontology is not a verified generation-2 item in the target workspace.")

    if not any(item["type"] == "GraphModel" for item in items):
        return None

    lineage = fabric_get(
        f"workspaces/{workspace_id}/items/{quote(ontology_id, safe='')}/relations/downstream?beta=true",
        headers,
    )
    related_items = lineage.get("items")
    relations = lineage.get("relations")
    if not isinstance(related_items, list) or not isinstance(relations, list):
        raise DeployError("Ontology downstream lineage response is malformed.")
    related_by_id = {
        str(item["id"]): item for item in related_items
        if isinstance(item, dict) and item.get("id")
    }
    workspace_by_id = {str(item["id"]): item for item in items}
    graph_ids = {
        str(relation["itemId"])
        for relation in relations
        if isinstance(relation, dict)
        and str(relation.get("dependentOnItemId", "")).casefold() == ontology_id.casefold()
        and relation.get("relationType") == "CascadeDelete"
        and related_by_id.get(str(relation.get("itemId")), {}).get("type") == "GraphIndex"
        and str(related_by_id[str(relation["itemId"])].get("workspaceId", "")).casefold() == workspace_id.casefold()
        and workspace_by_id.get(str(relation.get("itemId")), {}).get("type") == "GraphModel"
    }
    if len(graph_ids) > 1:
        raise DeployError("Ontology lineage identifies multiple materialized GraphModels; graph ownership is ambiguous.")
    if not graph_ids:
        return None
    return {
        "workspaceId": workspace_id,
        "ontologyId": ontology_id,
        "graphModelId": next(iter(graph_ids)),
    }


def resolve_public_artifact_config(
    workspace_id: str, tenant: str, configured: dict[str, str]
) -> dict[str, str]:
    """Resolve public data pointers from target metadata only; never follow old env URLs."""
    headers = fabric_headers(tenant)
    items = _workspace_artifacts(workspace_id, headers)
    same_scope = (
        _public_config_value(configured, "RAYFIN_PUBLIC_WORKSPACE_ID").casefold() == workspace_id.casefold()
        and _public_config_value(configured, "RAYFIN_PUBLIC_TENANT_ID").casefold() == tenant.casefold()
    )
    hints = configured if same_scope else {}

    def select(kind: str, name_key: str, convention: str, *, required: bool = False) -> dict[str, Any] | None:
        candidates = [item for item in items if item["type"] == kind]
        name = _public_config_value(hints, name_key)
        exact = [item for item in candidates if item["displayName"] == name] if name else []
        matches = exact or [item for item in candidates if re.fullmatch(convention, str(item["displayName"]))]
        if len(matches) > 1:
            raise DeployError(
                f"Ambiguous target-workspace {kind} candidates; set {name_key} to a unique "
                "verified name in this workspace before deploying."
            )
        if not matches and required:
            raise DeployError(
                f"No verified {kind} matches {name_key} or the RTI naming convention in the target workspace."
            )
        return matches[0] if matches else None

    eventhouse = select(
        "Eventhouse",
        "RAYFIN_PUBLIC_EVENTHOUSE_NAME",
        rf"RTI_Demo_Eventhouse(?:_{RTI_ARTIFACT_SUFFIX_RE})?",
        required=True,
    )
    assert eventhouse is not None
    databases = []
    for item in items:
        if item["type"] != "KQLDatabase":
            continue
        detail = fabric_get(f"workspaces/{workspace_id}/kqlDatabases/{quote(str(item['id']), safe='')}", headers)
        if (
            detail.get("id") != item["id"]
            or (detail.get("workspaceId") and str(detail["workspaceId"]).casefold() != workspace_id.casefold())
            or not isinstance(detail.get("properties"), dict)
        ):
            raise DeployError("KQL database metadata does not match its target-workspace identity.")
        if str(detail["properties"].get("parentEventhouseItemId", "")).casefold() == str(eventhouse["id"]).casefold():
            databases.append(detail)
    configured_database = _public_config_value(hints, "RAYFIN_PUBLIC_KQL_DATABASE")
    named_databases = [item for item in databases if item.get("displayName") == configured_database]
    matches = named_databases or databases
    if len(matches) != 1:
        raise DeployError(
            "Expected one KQL database with a verified parentEventhouseItemId matching the selected "
            "Eventhouse; if multiple exist, set RAYFIN_PUBLIC_KQL_DATABASE to a unique associated database name."
        )
    database = matches[0]
    cluster_uri = str(database["properties"].get("queryServiceUri") or "")
    uri = urlparse(cluster_uri)
    if (
        not database.get("displayName") or uri.scheme != "https" or not uri.hostname
        or uri.username or uri.password or uri.query or uri.fragment or uri.path not in ("", "/")
    ):
        raise DeployError("The target Eventhouse's KQL database has no valid HTTPS queryServiceUri or display name.")

    pipeline = select("DataPipeline", "RAYFIN_PUBLIC_STREAM_PIPELINE_NAME", r"02_Pipe_Stream")
    notebook = select("Notebook", "RAYFIN_PUBLIC_POSTSEED_NOTEBOOK_NAME", r"RTI_011_seed_sql_wire_graphql_agent")
    lakehouse = select(
        "Lakehouse",
        "RAYFIN_PUBLIC_LAKEHOUSE_NAME",
        rf"Energy_IQ_LakehouseRTI(?:_{RTI_ARTIFACT_SUFFIX_RE})?",
        required=True,
    )
    assert lakehouse is not None
    lakehouse_detail = fabric_get(
        f"workspaces/{workspace_id}/lakehouses/{quote(str(lakehouse['id']), safe='')}", headers
    )
    lakehouse_properties = lakehouse_detail.get("properties")
    sql_endpoint = lakehouse_properties.get("sqlEndpointProperties") if isinstance(lakehouse_properties, dict) else None
    sql_endpoint_id = str(sql_endpoint.get("id") or "") if isinstance(sql_endpoint, dict) else ""
    if (
        lakehouse_detail.get("id") != lakehouse["id"]
        or (lakehouse_detail.get("workspaceId") and lakehouse_detail["workspaceId"] != workspace_id)
        or not GUID_RE.fullmatch(sql_endpoint_id)
    ):
        raise DeployError("The selected Lakehouse has no verified SQL analytics endpoint identity.")
    dashboard = select(
        "KQLDashboard",
        "RAYFIN_PUBLIC_KQL_DASHBOARD_NAME",
        rf"RTI_Demo_OPCUA_TelemetryStats(?:_{RTI_ARTIFACT_SUFFIX_RE})?",
    )
    values = {
        "RAYFIN_PUBLIC_EVENTHOUSE_NAME": str(eventhouse["displayName"]),
        "RAYFIN_PUBLIC_EVENTHOUSE_ID": str(eventhouse["id"]),
        "RAYFIN_PUBLIC_KQL_DATABASE": str(database["displayName"]),
        "RAYFIN_PUBLIC_KQL_DATABASE_ID": str(database["id"]),
        "RAYFIN_PUBLIC_KQL_CLUSTER_URI": cluster_uri.rstrip("/"),
        "RAYFIN_PUBLIC_LAKEHOUSE_SQL_ENDPOINT": "",
        "RAYFIN_PUBLIC_LAKEHOUSE_SQL_ENDPOINT_ID": sql_endpoint_id,
        "RAYFIN_PUBLIC_ONTOLOGY_NAME": "",
        "RAYFIN_PUBLIC_ONTOLOGY_ID": "",
        "RAYFIN_PUBLIC_ONTOLOGY_GRAPH_BINDING": "",
        "RAYFIN_PUBLIC_OPERATIONAL_SQL_DATABASE_ID": "",
        "RAYFIN_PUBLIC_GEO_LAKEHOUSE_NAME": "",
        "RAYFIN_PUBLIC_GEO_LAKEHOUSE_ID": "",
        "RAYFIN_PUBLIC_GEO_SQL_ENDPOINT_ID": "",
    }
    geo_name = str(lakehouse["displayName"]).replace("Energy_IQ_LakehouseRTI", "Hydro_GeoContext", 1)
    geo_matches = [item for item in items if item["type"] == "Lakehouse"
                   and item.get("description") == f"Feature bootstrap {workspace_id}: energy context"]
    if not geo_matches:
        geo_matches = [item for item in items if item["type"] == "Lakehouse" and item["displayName"] == geo_name]
    if len(geo_matches) > 1:
        raise DeployError("Multiple GeoContext Lakehouses match the selected workspace; refusing an arbitrary target.")
    geo = geo_matches[0] if geo_matches else None
    if geo is not None:
        geo_detail = fabric_get(f"workspaces/{workspace_id}/lakehouses/{geo['id']}", headers)
        geo_properties = geo_detail.get("properties")
        geo_endpoint = geo_properties.get("sqlEndpointProperties") if isinstance(geo_properties, dict) else None
        geo_endpoint_id = str(geo_endpoint.get("id") or "") if isinstance(geo_endpoint, dict) else ""
        if (geo_detail.get("id") != geo["id"]
                or geo_detail.get("workspaceId", workspace_id) != workspace_id
                or not GUID_RE.fullmatch(geo_endpoint_id)
                or geo_endpoint_id.casefold() == sql_endpoint_id.casefold()):
            raise DeployError("The selected GeoContext Lakehouse has no distinct verified SQL analytics endpoint.")
        values.update({
            "RAYFIN_PUBLIC_GEO_LAKEHOUSE_NAME": str(geo["displayName"]),
            "RAYFIN_PUBLIC_GEO_LAKEHOUSE_ID": str(geo["id"]),
            "RAYFIN_PUBLIC_GEO_SQL_ENDPOINT_ID": geo_endpoint_id,
        })
    from operational_store_support import active_operational_items, OPERATIONAL_STORE_DESCRIPTION
    stores = active_operational_items(items)
    if len(stores) > 1:
        raise DeployError("Multiple shared operational stores match the explicit setup name.")
    if stores:
        store = fabric_get(f"workspaces/{workspace_id}/sqlDatabases/{stores[0]['id']}", headers)
        if store.get("description") != OPERATIONAL_STORE_DESCRIPTION or store.get("id") != stores[0]["id"]:
            raise DeployError("Shared operational SQL identity/ownership marker verification failed.")
        values["RAYFIN_PUBLIC_OPERATIONAL_SQL_DATABASE_ID"] = store["id"]
    for prefix, item, default_name in [
        ("STREAM_PIPELINE", pipeline, "02_Pipe_Stream"),
        ("POSTSEED_NOTEBOOK", notebook, "RTI_011_seed_sql_wire_graphql_agent"),
        ("LAKEHOUSE", lakehouse, ""), ("KQL_DASHBOARD", dashboard, ""),
    ]:
        values[f"RAYFIN_PUBLIC_{prefix}_NAME"] = str(item["displayName"]) if item else default_name
        values[f"RAYFIN_PUBLIC_{prefix}_ID"] = str(item["id"]) if item else ""

    ontology_name = _public_config_value(hints, "RAYFIN_PUBLIC_ONTOLOGY_NAME")
    ontologies = [item for item in items if item["type"] == "Ontology"]
    explicit_binding = os.environ.get("HYDRO_ONTOLOGY_GRAPH_BINDING", "").strip()
    if explicit_binding:
        operator_binding = json.loads(_canonical_graph_binding(explicit_binding))
        selected = [item for item in ontologies if item["id"] == operator_binding.get("ontologyId")]
        if operator_binding.get("workspaceId") != workspace_id or len(selected) != 1:
            raise DeployError("The operator-provided Ontology graph binding does not select an Ontology in the target workspace.")
        ontology_name = selected[0]["displayName"]
    named_ontologies = (
        [item for item in ontologies if item["displayName"] == ontology_name]
        if ontology_name else []
    )
    selected_ontologies = named_ontologies or ontologies
    if len(selected_ontologies) > 1:
        raise DeployError(
            "The target workspace contains multiple Ontologies; set RAYFIN_PUBLIC_ONTOLOGY_NAME "
            "to the intended generation-2 item."
        )
    selected_ontology = selected_ontologies[0] if selected_ontologies else None
    lineage_binding = (
        _lineage_graph_binding(workspace_id, selected_ontology, items, headers)
        if selected_ontology else None
    )
    if selected_ontology:
        values["RAYFIN_PUBLIC_ONTOLOGY_NAME"] = str(selected_ontology["displayName"])
        values["RAYFIN_PUBLIC_ONTOLOGY_ID"] = str(selected_ontology["id"])
    if lineage_binding:
        values["RAYFIN_PUBLIC_ONTOLOGY_GRAPH_BINDING"] = json.dumps(
            lineage_binding, separators=(",", ":")
        )

    binding_text = (
        _canonical_graph_binding(explicit_binding) if explicit_binding
        else _public_config_value(hints, "RAYFIN_PUBLIC_ONTOLOGY_GRAPH_BINDING")
    )
    if explicit_binding and lineage_binding:
        supplied = json.loads(binding_text)
        if any(supplied.get(key) != value for key, value in lineage_binding.items()):
            raise DeployError("The operator-provided Ontology graph binding conflicts with authoritative target lineage.")
        values["RAYFIN_PUBLIC_ONTOLOGY_GRAPH_BINDING"] = binding_text
    if binding_text and not lineage_binding:
        try:
            binding = json.loads(binding_text)
        except ValueError as exc:
            raise DeployError("The operator-provided Ontology graph binding is invalid JSON.") from exc
        by_id = {str(item["id"]): item for item in items}
        if (
            not isinstance(binding, dict) or binding.get("workspaceId") != workspace_id
            or binding.get("ontologyId") != values["RAYFIN_PUBLIC_ONTOLOGY_ID"]
            or by_id.get(str(binding.get("ontologyId")), {}).get("type") != "Ontology"
            or by_id.get(str(binding.get("graphModelId")), {}).get("type") != "GraphModel"
        ):
            raise DeployError(
                "The operator-provided Ontology graph binding does not match the target workspace's "
                "Ontology/GraphModel identities. Clear it or provide a verified mapping; graph ownership is never guessed."
            )
        values["RAYFIN_PUBLIC_ONTOLOGY_GRAPH_BINDING"] = binding_text
    return values


def _rebind_public_env(text: str, values: dict[str, str]) -> str:
    def line_for(key: str, value: str) -> str:
        if key == "RAYFIN_PUBLIC_ONTOLOGY_GRAPH_BINDING":
            binding = _canonical_graph_binding(value)
            return f"{key}='{binding}'" if binding else f"{key}="
        encoded = json.dumps(value, ensure_ascii=False) if re.search(r'''[\s#'"\\]''', value) else value
        return f"{key}={encoded}"

    remaining = dict(values)
    lines = []
    for line in text.splitlines():
        key = line.split("=", 1)[0].strip()
        if re.fullmatch(r"(?:VITE_)?RAYFIN_PUBLIC_STID_GRAPHQL_(?:NAME|ID|URL)", key):
            continue
        if "=" in line and key in values:
            line = line_for(key, values[key])
            remaining.pop(key, None)
        lines.append(line)
    for key, value in remaining.items():
        lines.append(line_for(key, value))
    return "\n".join(lines) + "\n"


def configure_app_feature_flags(env_path: Path, *, enable_energy_map: bool) -> None:
    key = "RAYFIN_PUBLIC_ENABLE_ENERGY_MAP"
    value = "true" if enable_energy_map else "false"
    content = env_path.read_text(encoding="utf-8")
    pattern = rf"(?m)^{key}=.*$"
    if re.search(pattern, content):
        content = re.sub(pattern, f"{key}={value}", content)
    else:
        content = content.rstrip("\r\n") + f"\n{key}={value}\n"
    env_path.write_text(content, encoding="utf-8", newline="\n")


def energy_state_path(tenant: str, workspace_id: str) -> Path:
    return Path(tempfile.gettempdir()) / "fabric-demo-energy" / tenant / f"{workspace_id}.json"


def resolve_energy_map_setting(
    tenant: str,
    workspace_id: str,
    values: dict[str, str],
    public_artifacts: dict[str, str],
    selection: bool | None,
) -> bool:
    same_scope = (
        _public_config_value(values, "RAYFIN_PUBLIC_TENANT_ID").casefold() == tenant.casefold()
        and _public_config_value(values, "RAYFIN_PUBLIC_WORKSPACE_ID").casefold() == workspace_id.casefold()
    )
    local_enabled = same_scope and _public_config_value(values, "RAYFIN_PUBLIC_ENABLE_ENERGY_MAP") == "true"
    checkpoint = energy_state_path(tenant, workspace_id)
    if not checkpoint.exists():
        return local_enabled if selection is None else selection
    try:
        state = json.loads(checkpoint.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DeployError("Cannot read the target's energy setup checkpoint; refusing to change map visibility.") from exc
    if not isinstance(state, dict) or state.get("workspace_id") != workspace_id:
        raise DeployError("Energy setup checkpoint does not belong to the selected workspace.")
    saved = state.get("energy_map_enabled")
    if saved is not None and type(saved) is not bool:
        raise DeployError("Energy setup checkpoint contains an invalid map visibility setting.")
    if selection is not None:
        state["energy_map_enabled"] = selection
        pending = checkpoint.with_suffix(".tmp")
        pending.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        pending.replace(checkpoint)
        return selection
    prepared = isinstance(state.get("energy_map_verification"), dict) and bool(state["energy_map_verification"])
    enabled = saved if saved is not None else prepared or local_enabled
    if enabled and (prepared or saved is True):
        if not state.get("energy_lakehouse_id") or state["energy_lakehouse_id"] != public_artifacts.get("RAYFIN_PUBLIC_GEO_LAKEHOUSE_ID"):
            raise DeployError("Prepared energy map does not match the live target GeoContext Lakehouse.")
        from feature_workspace import FeatureWorkspaceError

        try:
            energy_workspace(tenant, workspace_id).verify_energy()
        except FeatureWorkspaceError as exc:
            raise DeployError(f"Prepared energy map readback failed; refusing to hide or publish a broken map: {exc}") from exc
        print("Preserving the target's prepared energy map after live read-model verification.", flush=True)
    return enabled


def prepare_rayfin_env(
    tenant: str,
    workspace_id: str,
    workspace_name: str,
    capacity_id: str,
    client_id: str | None,
    *,
    enable_energy_map: bool | None = None,
) -> bool:
    values, deployment = current_rayfin_target()
    same_workspace = (
        _public_config_value(values, "RAYFIN_PUBLIC_TENANT_ID").casefold() == tenant.casefold()
        and _public_config_value(values, "RAYFIN_PUBLIC_WORKSPACE_ID").casefold() == workspace_id.casefold()
    )
    foundry_settings = {
        key: _public_config_value(values, key)
        for key in (
            "RAYFIN_PUBLIC_FOUNDRY_SUBSCRIPTION_ID", "RAYFIN_PUBLIC_FOUNDRY_PROJECT_RESOURCE_ID",
            "RAYFIN_PUBLIC_FOUNDRY_PROJECT_ENDPOINT", "RAYFIN_PUBLIC_FOUNDRY_DEPLOYMENT",
            "RAYFIN_PUBLIC_FOUNDRY_RESOURCE_SUFFIX",
            "RAYFIN_PUBLIC_FOUNDRY_IQ_CONNECTION_NAME", "RAYFIN_PUBLIC_FOUNDRY_ONTOLOGY_CONNECTION_NAME",
        )
        if same_workspace and _public_config_value(values, key)
    }
    public_artifacts = resolve_public_artifact_config(workspace_id, tenant, values)
    enable_energy_map = resolve_energy_map_setting(
        tenant, workspace_id, values, public_artifacts, enable_energy_map,
    )
    same_target = deployment and all(
        (
            values.get("FABRIC_WORKSPACE_NAME") == workspace_name,
            values.get("RAYFIN_PUBLIC_WORKSPACE_ID", "").casefold() == workspace_id.casefold(),
            values.get("RAYFIN_PUBLIC_TENANT_ID", "").casefold() == tenant.casefold(),
            values.get("RAYFIN_PUBLIC_AAD_CLIENT_ID", "").casefold()
            == (client_id or "").casefold(),
            str(deployment.get("fabricWorkspaceId") or "").casefold() == workspace_id.casefold(),
            str(deployment.get("fabricTenantId") or "").casefold() == tenant.casefold(),
        )
    )
    target_matches = bool(
        same_target and rayfin_api_targets_capacity(values, deployment, capacity_id)
    )
    if same_target and not target_matches:
        print(
            "Saved Rayfin API URL targets a previous Fabric capacity; rotating state "
            "before reprovisioning.",
            flush=True,
        )
    if target_matches:
        item_id = str(deployment.get("fabricItemId") or "")
        if fabric_item_exists(workspace_id, item_id, tenant):
            env_path = RAYFIN_DIR / ".env"
            env_path.write_text(
                _rebind_public_env(env_path.read_text(encoding="utf-8"), public_artifacts),
                encoding="utf-8", newline="\n",
            )
            configure_app_feature_flags(env_path, enable_energy_map=enable_energy_map)
            print("Rebound public artifact configuration from verified target-workspace metadata.", flush=True)
            print("Existing Rayfin state already targets this tenant/workspace; reusing it.", flush=True)
            return True
        print(f"Saved Fabric AppBackend {item_id or '(missing)'} no longer exists; resetting state.", flush=True)

    backup_root = Path(tempfile.gettempdir()) / "fabric-demo-rayfin-backups"
    backup_root.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ-")
    backup_dir = Path(tempfile.mkdtemp(prefix=timestamp, dir=backup_root))
    for name in (".env", ".env.local", ".deployments.json"):
        source = RAYFIN_DIR / name
        if source.exists():
            shutil.move(source, backup_dir / name)
    print(f"Previous Rayfin state backed up to {backup_dir}", flush=True)

    template = (RAYFIN_DIR / ".env.example").read_text(encoding="utf-8")
    replacements = {
        "<your Fabric workspace display name>": workspace_name,
        "<your Fabric workspace GUID>": workspace_id,
        "<your Entra SPA app (client) id>": client_id or "",
        "<your Entra tenant id>": tenant,
    }
    for placeholder, value in replacements.items():
        if placeholder not in template:
            raise DeployError(f"Expected placeholder {placeholder!r} is missing from rayfin/.env.example.")
        template = template.replace(placeholder, value)
    (RAYFIN_DIR / ".env").write_text(
        _rebind_public_env(template, {**public_artifacts, **foundry_settings}), encoding="utf-8", newline="\n",
    )
    configure_app_feature_flags(RAYFIN_DIR / ".env", enable_energy_map=enable_energy_map)
    print("Generated fresh rayfin/.env for the target workspace.", flush=True)
    return False


def validate_fabric_app(workspace_id: str, tenant: str) -> str:
    """Fail unless the expected Fabric AppBackend exists in the target workspace."""
    _, deployment = current_rayfin_target()
    item_id = str((deployment or {}).get("fabricItemId") or "")
    if not GUID_RE.fullmatch(item_id):
        raise DeployError("Rayfin deployment state does not contain a valid Fabric AppBackend item id.")
    item = fabric_get(f"workspaces/{workspace_id}/items/{item_id}", fabric_headers(tenant))
    if item.get("type") != "AppBackend" or str(item.get("workspaceId")) != workspace_id:
        raise DeployError(
            f"Fabric item validation failed for {item_id}: expected AppBackend in workspace {workspace_id}."
        )
    print(f"Validated Fabric AppBackend {item_id}.", flush=True)
    return item_id


def validate_entra_live_auth(client_id: str, hosting_url: str) -> None:
    """Validate every Entra runtime contract required for a usable deployment."""
    app = json.loads(run_capture(az("ad", "app", "show", "--id", client_id, "-o", "json")))
    redirect_uris = set((app.get("spa") or {}).get("redirectUris") or [])
    if hosting_url not in redirect_uris:
        raise DeployError(f"SPA redirect validation failed: {hosting_url} is not registered on {client_id}.")
    print(f"Entra redirect check passed: {hosting_url}", flush=True)

    required_access = {
        str(block.get("resourceAppId")): {
            str(access.get("id"))
            for access in block.get("resourceAccess") or []
            if access.get("type") == "Scope"
        }
        for block in app.get("requiredResourceAccess") or []
    }
    resource_sp_ids: dict[str, str] = {}
    permission_issues: list[str] = []
    for resource_app_id, scope_values in REQUIRED_DELEGATED.items():
        resource = json.loads(
            run_capture(az("ad", "sp", "show", "--id", resource_app_id, "-o", "json"))
        )
        resource_sp_ids[resource_app_id] = str(resource.get("id") or "")
        scope_ids = {
            str(scope.get("value")): str(scope.get("id"))
            for scope in resource.get("oauth2PermissionScopes") or []
            if scope.get("value") in scope_values
        }
        configured_ids = required_access.get(resource_app_id, set())
        missing_configured = {
            scope for scope, scope_id in scope_ids.items() if scope_id not in configured_ids
        } | (scope_values - set(scope_ids))
        if missing_configured:
            permission_issues.append(
                f"- {RESOURCE_NAMES[resource_app_id]}: app registration is missing requested "
                f"scope(s): {', '.join(sorted(missing_configured))}."
            )
    if permission_issues:
        raise DeployError(
            "Delegated API permission configuration is incomplete:\n"
            + "\n".join(permission_issues)
            + f"\nFix: Entra admin center > App registrations > {APP_DISPLAY_NAME} > "
            "API permissions > Add a permission."
        )
    print("Entra API permission check passed: all required delegated scopes are configured.", flush=True)

    client_sp_id = run_capture(az("ad", "sp", "show", "--id", client_id, "--query", "id", "-o", "tsv"))
    grants = json.loads(
        run_capture(
            az(
                "rest",
                "--method",
                "GET",
                "--uri",
                f"https://graph.microsoft.com/v1.0/servicePrincipals/{client_sp_id}/oauth2PermissionGrants",
                "--query",
                "value",
                "-o",
                "json",
            )
        )
    )
    current_user = json.loads(run_capture(az("ad", "signed-in-user", "show", "-o", "json")))
    current_user_id = str(current_user.get("id") or "")
    current_user_name = str(current_user.get("userPrincipalName") or current_user_id)
    principal_fallbacks: list[str] = []
    consent_issues: list[str] = []
    for resource_app_id, scope_values in REQUIRED_DELEGATED.items():
        tenant_grants = [
            grant
            for grant in grants
            if grant.get("resourceId") == resource_sp_ids[resource_app_id]
            and grant.get("consentType") == "AllPrincipals"
        ]
        tenant_scopes = {
            scope
            for grant in tenant_grants
            for scope in str(grant.get("scope") or "").split()
        }
        missing = scope_values - tenant_scopes
        if not missing:
            continue

        principal_scopes = {
            scope
            for grant in grants
            if grant.get("resourceId") == resource_sp_ids[resource_app_id]
            and grant.get("consentType") == "Principal"
            and grant.get("principalId") == current_user_id
            for scope in str(grant.get("scope") or "").split()
        }
        principal_missing = missing - principal_scopes
        if principal_missing:
            other_user_grants = [
                grant
                for grant in grants
                if grant.get("resourceId") == resource_sp_ids[resource_app_id]
                and grant.get("consentType") == "Principal"
                and grant.get("principalId") != current_user_id
            ]
            found = "no consent grant"
            if tenant_scopes or principal_scopes:
                found = "partial consent"
            elif other_user_grants:
                found = f"per-user consent for {len(other_user_grants)} other user(s), not {current_user_name}"
            consent_issues.append(
                f"- {RESOURCE_NAMES[resource_app_id]}: missing consent for "
                f"{', '.join(sorted(principal_missing))}; found {found}."
            )
            continue
        principal_fallbacks.append(RESOURCE_NAMES[resource_app_id])
    if consent_issues:
        raise DeployError(
            "Delegated API scopes are configured, but OAuth consent is not granted:\n"
            + "\n".join(consent_issues)
            + "\nThe API permissions list declares requested scopes; it is not proof of consent. "
            "Every required scope needs tenant-wide consent or consent for the current user.\n"
            f"Fix: Entra admin center > App registrations > {APP_DISPLAY_NAME} > "
            "API permissions > Grant admin consent for <tenant>. A disabled button means the "
            "signed-in administrator lacks a consent-granting directory role. Alternatively, if "
            "tenant policy allows user consent, sign in to the deployed app as the intended user "
            "and accept the prompt, then rerun verification."
        )
    if principal_fallbacks:
        print(
            "WARNING: live-auth consent is current-user only for resources "
            f"{', '.join(principal_fallbacks)}. Consent covers this operator, but an enterprise "
            "rollout requires Privileged Role Administrator / Global Administrator to grant "
            "tenant-wide admin consent (AllPrincipals).",
            flush=True,
        )
    print(f"Validated all Entra live-auth contracts for SPA {client_id}.", flush=True)


def validate_entra_live_auth_with_reauth(
    client_id: str,
    hosting_url: str,
    tenant: str,
) -> None:
    """Retry final Entra contract validation after a stale-token challenge."""
    run_with_azure_cli_reauthentication(
        tenant,
        "validating browser sign-in readiness",
        lambda: validate_entra_live_auth(client_id, hosting_url),
        graph=True,
    )


def rayfin_environment(tenant: str) -> dict[str, str]:
    """Pass the validated Azure CLI identity only to each Rayfin child process."""
    token = fabric_headers(tenant)["Authorization"].removeprefix("Bearer ").strip()
    if not token:
        raise DeployError("Azure CLI returned an empty Fabric token; Rayfin deployment stopped.")
    return {**os.environ, "RAYFIN_TOKEN": token, "RAYFIN_TENANT_ID": tenant}


def ensure_rayfin_login(tenant: str, workspace_id: str) -> None:
    environment = rayfin_environment(tenant)
    headers = {"Authorization": f"Bearer {environment['RAYFIN_TOKEN']}"}
    workspace = fabric_get(f"workspaces/{workspace_id}", headers)
    if str(workspace.get("id", "")).casefold() != workspace_id.casefold():
        raise DeployError("The tenant-scoped Rayfin token did not verify the selected workspace.")
    print(
        "Verified the tenant-scoped ambient Rayfin token against the selected Fabric workspace; "
        "every Rayfin command receives this identity explicitly.",
        flush=True,
    )


def export_frontend_env() -> None:
    run_stream(
        node24_script(APP_DIR / "scripts" / "export-env.mjs"),
        cwd=APP_DIR,
    )


def run_rayfin_deployment(command: list[str], tenant: str) -> str:
    try:
        try:
            return run_stream(command, cwd=APP_DIR, env=rayfin_environment(tenant))
        except DeployError as exc:
            if (command[-3:] != ["up", "staticapp", "deploy"]
                    or not re.search(r"Static deploy failed:[^\r\n]*\b401\b", str(exc))):
                raise
            print(
                "WARNING: Fabric rejected the static-app upload with HTTP 401. "
                "Refreshing the tenant-scoped token and retrying the upload once without rebuilding.",
                flush=True,
            )
            _FABRIC_TOKEN_CACHE.pop((tenant.casefold(), os.environ.get("AZURE_CONFIG_DIR", "")), None)
            return run_stream(
                [*command, "--skip-build"], cwd=APP_DIR, env=rayfin_environment(tenant),
            )
    finally:
        # Rayfin also rewrites .env after the prebuild hook and on failed up runs.
        # Regenerate through the repository producer; never patch generated files.
        export_frontend_env()


def validate_lakehouse_connector_apply(
    output: str, connector_name: str | tuple[str, ...] = "hydrolakehouse",
) -> None:
    """Rayfin can exit zero on partial connector failure; require both steps."""
    records = []
    for line in output.splitlines():
        if line.strip().startswith("{"):
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    if not records:
        raise DeployError("Rayfin returned no connector apply JSON receipt.")
    receipt = records[-1]
    if not isinstance(receipt, dict) or receipt.get("status") != "success":
        raise DeployError("Lakehouse connector application did not succeed.")
    required = {connector_name} if isinstance(connector_name, str) else set(connector_name)
    if not required:
        raise DeployError("Connector verification requires at least one connector.")
    generated_names: set[str] | None = None
    for key, status in (("generate", "generated"), ("results", "success")):
        rows = receipt.get(key)
        if (not isinstance(rows, list) or not rows
                or any(not isinstance(row, dict) or not isinstance(row.get("name"), str)
                       or row.get("status") != status for row in rows)):
            raise DeployError(f"Lakehouse connector {key} was missing, skipped or failed.")
        names = [row["name"] for row in rows]
        if (len(set(names)) != len(names) or not required.issubset(names)
                or isinstance(connector_name, str) and len(rows) != 1
                or generated_names is not None and generated_names != set(names)):
            raise DeployError(f"Lakehouse connector {key} was missing, skipped or failed.")
        generated_names = set(names)


def configure_geo_connector(*, enabled: bool) -> None:
    """Keep the optional connector declaration consistent with the target's source flag."""
    config = RAYFIN_DIR / "rayfin.yml"
    text = config.read_text(encoding="utf-8")
    block = (
        "  - name: hydrogeo\n"
        "    type: fabric-sqlanalytics\n"
        "    config:\n"
        "      workspaceId: ${RAYFIN_PUBLIC_WORKSPACE_ID}\n"
        "      itemId: ${RAYFIN_PUBLIC_GEO_SQL_ENDPOINT_ID}\n"
        "    auth:\n"
        "      type: delegated\n"
        "    operations:\n"
        "      - name: read\n"
    )
    matches = list(re.finditer(r"(?ms)^  - name: hydrogeo\r?\n.*?(?=^  - name: |^\S|\Z)", text))
    if len(matches) > 1:
        raise DeployError("Duplicate hydrogeo connector declarations.")
    if matches and matches[0].group().strip() != block.strip():
        raise DeployError("The hydrogeo declaration differs from the managed read-only connector.")
    if matches and not enabled:
        text = text[:matches[0].start()] + text[matches[0].end():]
    elif enabled and not matches:
        if not re.search(r"(?m)^connectors:\s*$", text):
            raise DeployError("rayfin.yml is missing its connector list.")
        text = text.rstrip() + "\n" + block
    if text != config.read_text(encoding="utf-8"):
        config.write_text(text, encoding="utf-8", newline="\n")


def current_git_push_target() -> tuple[str, str]:
    """Return a non-main branch and its matching origin upstream."""
    branch = run_capture(command_argv("git", "branch", "--show-current"), cwd=REPO_ROOT)
    if not branch or branch == "main":
        raise DeployError("Automatic config persistence refuses to commit or push the main branch.")
    upstream = run_capture(
        command_argv(
            "git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}",
        ),
        cwd=REPO_ROOT,
    )
    if upstream != f"origin/{branch}":
        raise DeployError(
            f"Current branch '{branch}' must track 'origin/{branch}' before deployment; "
            f"found '{upstream or '(none)'}'."
        )
    return branch, upstream


def validate_git_push_ready() -> None:
    """Ensure automatic config persistence cannot absorb unrelated tracked work."""
    branch, upstream = current_git_push_target()
    if run_capture(
        command_argv("git", "status", "--porcelain", "--untracked-files=no"), cwd=REPO_ROOT,
    ):
        raise DeployError(
            "Automatic config persistence requires a clean tracked working tree. "
            "Commit tracked changes or clear 'Commit generated hosting origin'."
        )
    run_stream(command_argv("git", "fetch", "origin"), cwd=REPO_ROOT)
    counts = run_capture(
        command_argv("git", "rev-list", "--left-right", "--count", f"HEAD...{upstream}"),
        cwd=REPO_ROOT,
    ).split()
    if len(counts) != 2:
        raise DeployError(f"Could not determine divergence from {upstream}.")
    if counts[0] != "0":
        raise DeployError(f"Local {branch} has unpushed commits. Push or reconcile them before deploying.")
    if counts[1] != "0":
        run_stream(command_argv("git", "merge", "--ff-only", upstream), cwd=REPO_ROOT)


def persist_generated_origin(workspace_name: str) -> None:
    branch, upstream = current_git_push_target()
    config = APP_DIR / "rayfin" / "rayfin.yml"
    relative = config.relative_to(REPO_ROOT).as_posix()
    if not run_capture(command_argv("git", "diff", "--", relative), cwd=REPO_ROOT):
        print("Rayfin redirect configuration was already current; no Git commit needed.", flush=True)
        return
    run_stream(command_argv("git", "fetch", "origin"), cwd=REPO_ROOT)
    counts = run_capture(
        command_argv("git", "rev-list", "--left-right", "--count", f"HEAD...{upstream}"),
        cwd=REPO_ROOT,
    ).split()
    if len(counts) != 2 or counts[1] != "0":
        raise DeployError(f"{upstream} changed during deployment. Merge it, then rerun deploy.")
    run_stream(command_argv("git", "add", relative), cwd=REPO_ROOT)
    run_stream(
        command_argv(
            "git", "commit", "-m", f"deploy: register {workspace_name} app origin",
            "-m", "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>",
        ),
        cwd=REPO_ROOT,
    )
    run_stream(command_argv("git", "push", "origin", branch), cwd=REPO_ROOT)


def _unique_redirect_uris(*groups: list[str]) -> list[str]:
    """Return redirect URIs in stable order with blanks and duplicates removed."""
    result: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for raw in group:
            uri = str(raw or "").strip()
            if not uri or uri in seen:
                continue
            seen.add(uri)
            result.append(uri)
    return result


def _redirects_with_current_hosting(redirects: list[str], hosting_url: str) -> list[str]:
    # setup-live-auth selects the last Fabric origin; only the returned deployment URL is authoritative.
    return _unique_redirect_uris([uri for uri in redirects if uri != hosting_url], [hosting_url])


def read_entra_spa_redirects(client_id: str) -> list[str]:
    """Read the SPA redirect URIs currently registered in Entra."""
    app = json.loads(run_capture(az("ad", "app", "show", "--id", client_id, "-o", "json")))
    return [
        str(uri).strip()
        for uri in ((app.get("spa") or {}).get("redirectUris") or [])
        if str(uri).strip()
    ]


def read_entra_spa_redirects_with_reauth(client_id: str, tenant: str) -> list[str]:
    """Retry an Entra redirect snapshot after a stale-token CAE challenge."""
    return run_with_azure_cli_reauthentication(
        tenant,
        "reading the existing SPA redirects",
        lambda: read_entra_spa_redirects(client_id),
        graph=True,
    )


def _rayfin_redirect_block() -> tuple[Path, list[str], int, int, int, str]:
    """Locate services.auth.allowedRedirectUris in rayfin.yml."""
    config = RAYFIN_DIR / "rayfin.yml"
    lines = config.read_text(encoding="utf-8").splitlines(keepends=True)
    key_index = next(
        (index for index, line in enumerate(lines) if line.strip() == "allowedRedirectUris:"),
        None,
    )
    if key_index is None:
        raise DeployError("rayfin.yml does not contain services.auth.allowedRedirectUris.")

    key_indent = len(lines[key_index]) - len(lines[key_index].lstrip())
    end_index = key_index + 1
    while end_index < len(lines):
        line = lines[end_index]
        if line.strip():
            indent = len(line) - len(line.lstrip())
            if indent <= key_indent:
                break
        end_index += 1

    newline = "\r\n" if lines[key_index].endswith("\r\n") else "\n"
    return config, lines, key_index, end_index, key_indent, newline


def write_rayfin_redirects(redirects: list[str]) -> list[str]:
    """Rebuild rayfin.yml from the caller's current Entra snapshot plus localhost."""
    config, lines, key_index, end_index, key_indent, newline = _rayfin_redirect_block()
    # Local rayfin.yml origins may belong to stale deployments; Entra is authoritative.
    merged = _unique_redirect_uris(redirects, ["http://localhost:5173"])
    replacement = [lines[key_index]]
    replacement.extend(
        f"{' ' * (key_indent + 2)}- {uri}{newline}"
        for uri in merged
    )
    config.write_text(
        "".join(lines[:key_index] + replacement + lines[end_index:]),
        encoding="utf-8",
    )
    return merged


def validate_spa_redirect_preservation(
    client_id: str,
    expected: list[str],
    tenant: str,
) -> None:
    """Fail if any redirect URI captured/configured before deployment disappeared."""
    current = set(read_entra_spa_redirects_with_reauth(client_id, tenant))
    missing = [uri for uri in expected if uri not in current]
    if missing:
        raise DeployError(
            "SPA redirect preservation check failed. The deployment removed or failed to register "
            f"these URI(s) on {client_id}: {', '.join(missing)}"
        )
    print(
        f"Entra redirect preservation check passed: {len(expected)} required URI(s) are present.",
        flush=True,
    )


APPBACKEND_IDENTITY_KEYS = (
    "RAYFIN_PUBLIC_ITEM_ID", "RAYFIN_PUBLIC_API_URL", "RAYFIN_PUBLIC_PUBLISHABLE_KEY",
)


def appbackend_identity_present() -> bool:
    values, _ = current_rayfin_target()
    return all(_public_config_value(values, key) for key in APPBACKEND_IDENTITY_KEYS)


def ensure_appbackend_identity(tenant: str, workspace_id: str) -> None:
    """The Hosted Agent is configured from the AppBackend's identity, which Rayfin writes when it provisions.

    A target that has no AppBackend yet would otherwise stop at Foundry provisioning, so create the backend (without
    static hosting) first. Existing targets already carry the identity and skip this entirely."""
    print(
        "Foundry: backend gateway - preparing the Fabric AppBackend identity required by the Hosted Agent; "
        "this does not publish the website.",
        flush=True,
    )
    if appbackend_identity_present():
        print("Reusing the configured AppBackend identity; no backend creation is needed.", flush=True)
        return
    values, _ = current_rayfin_target()
    if not GUID_RE.fullmatch(_public_config_value(values, "RAYFIN_PUBLIC_OPERATIONAL_SQL_DATABASE_ID")):
        raise DeployError("Complete the current shared Lakehouse/SQL setup before creating an AppBackend.")
    print(
        "No AppBackend exists for this target yet; creating the Fabric App item and its SQL/GraphQL dependencies "
        "without static hosting so the Hosted Agent can be configured against its identity. "
        "Website publication follows verified agent setup; backend preparation alone does not publish it.",
        flush=True,
    )
    ensure_rayfin_login(tenant, workspace_id)
    run_rayfin_deployment(
        rayfin24("up", "--workspace-id", workspace_id, "--exclude-services", "staticHosting", "--yes"), tenant,
    )
    if not appbackend_identity_present():
        raise DeployError(
            "Rayfin created the backend but did not record its identity (RAYFIN_PUBLIC_ITEM_ID, "
            "RAYFIN_PUBLIC_API_URL, RAYFIN_PUBLIC_PUBLISHABLE_KEY) in rayfin/.env; the Hosted Agent cannot be "
            "configured. Stop and report this output."
        )


def ensure_hosted_source_prerequisites(tenant: str, workspace_id: str) -> None:
    values, _ = current_rayfin_target()
    notebook_id = _public_config_value(values, "RAYFIN_PUBLIC_POSTSEED_NOTEBOOK_ID")
    backend_id = _public_config_value(values, "RAYFIN_PUBLIC_ITEM_ID")
    lakehouse_id = _public_config_value(values, "RAYFIN_PUBLIC_LAKEHOUSE_ID")
    if not all(GUID_RE.fullmatch(value) for value in (notebook_id, backend_id, lakehouse_id)):
        raise DeployError("Fresh deployment requires verified NB11, AppBackend and Lakehouse identities.")
    headers = fabric_headers(tenant)
    backend = fabric_get(f"workspaces/{workspace_id}/items/{backend_id}", headers)
    if backend.get("id") != backend_id or backend.get("type") != "AppBackend" or not backend.get("displayName"):
        raise DeployError("Cannot resolve this AppBackend's explicit operational SQL target.")
    if _published_operational_source_ready(workspace_id, values, "", headers, required=False):
        bind_operational_store_env(workspace_id, headers)
        print("Verified ontology-associated operational SQL; no NB11 execution or demo DML needed.", flush=True)
        return
    legacy = [item for item in _workspace_artifacts(workspace_id, headers)
              if item["type"] == "SQLDatabase" and item["displayName"] == backend["displayName"]]
    if len(legacy) != 1:
        raise DeployError("The AppBackend's exact legacy SQL item could not be verified.")
    from sync_workspace_from_git import (
        Fabric, ensure_spark_runtime, notebook_definition, verify_environment_runtimes,
    )

    fabric = Fabric(tenant)
    definition = notebook_definition(fabric, workspace_id, notebook_id)
    parts = [part for part in definition["parts"]
             if part["path"] in ("notebook-content.ipynb", "notebook-content.py")]
    if len(parts) != 1:
        raise DeployError("NB11 bootstrap contract could not be read as one notebook definition.")
    source = base64.b64decode(parts[0]["payload"]).decode("utf-8")
    if parts[0]["path"].endswith(".py"):
        code = source
        metadata = re.search(r"(?m)^# METADATA \*+\n\n((?:# META[^\n]*\n)+)", source)
        if metadata is None:
            raise DeployError("Native NB11 has no verifiable dependency metadata.")
        notebook = {"metadata": json.loads("\n".join(
            line.removeprefix("# META ") for line in metadata[1].splitlines()))}
    else:
        notebook = json.loads(source)
        code = "\n".join("".join(cell["source"]) for cell in notebook["cells"] if cell["cell_type"] == "code")
    expected = (SCRIPT_DIR.parent.parent / "Notebooks" /
                "RTI_011_seed_sql_wire_graphql_agent.Notebook" / "notebook-content.py").read_text(encoding="utf-8")
    if ast.dump(ast.parse(code)) != ast.dump(ast.parse(expected)):
        raise DeployError(
            "Live NB11 differs from this repository's verified non-seeding bootstrap contract. "
            "Sync the current Git branch into the workspace before deploying; no notebook was run."
        )
    binding = notebook.get("metadata", {}).get("dependencies", {}).get("lakehouse", {})
    if (binding.get("default_lakehouse") != lakehouse_id
            or binding.get("default_lakehouse_workspace_id") != workspace_id):
        raise DeployError(
            "NB11 is not bound to the selected workspace's Lakehouse. Complete target setup "
            "before deploying; no notebook was run."
        )
    ensure_spark_runtime(fabric.request, workspace_id)
    verify_environment_runtimes(fabric.request, workspace_id)
    jobs_path = f"workspaces/{workspace_id}/items/{notebook_id}/jobs/instances"
    jobs = fabric_get(jobs_path, headers)
    if not isinstance(jobs.get("value"), list) or jobs.get("continuationToken") or jobs.get("continuationUri"):
        raise DeployError("Cannot verify an idle NB11 from its complete job inventory.")
    if any(job.get("status") in ("NotStarted", "InProgress") for job in jobs["value"]):
        raise DeployError("NB11 is already active. Let it finish before retrying deployment.")
    print("Preparing shared operational SQL and ontology guidance through NB11; no demo DML.", flush=True)
    response = requests.post(
        f"{FABRIC_BASE}/workspaces/{workspace_id}/notebooks/{notebook_id}/jobs/execute/instances?beta=false",
        headers=headers, json={"parameters": [
            {"name": "seed_demo_data", "value": False, "type": "Boolean"},
            {"name": "provision_shared_store", "value": True, "type": "Boolean"},
            {"name": "legacy_sql_db_item_id", "value": legacy[0]["id"], "type": "Text"},
            {"name": "project_ontology_item_id", "value": _public_config_value(
                values, "RAYFIN_PUBLIC_ONTOLOGY_ID"), "type": "Text"},
        ]}, timeout=60,
    )
    if response.status_code != 202:
        raise DeployError(f"NB11 bootstrap start failed: HTTP {response.status_code} {response.text}")
    location = response.headers.get("Location", "")
    prefixes = [f"{FABRIC_BASE}/workspaces/{workspace_id}/{kind}/{notebook_id}/jobs/instances/"
                for kind in ("items", "notebooks")]
    if not any(location.startswith(prefix) and GUID_RE.fullmatch(location[len(prefix):]) for prefix in prefixes):
        raise DeployError("NB11 bootstrap did not return a verified target-workspace job location.")
    deadline = time.monotonic() + 15 * 60
    last_status = None
    while time.monotonic() < deadline:
        result = fabric_get(location[len(FABRIC_BASE) + 1:], headers)
        status = result.get("status")
        if status != last_status:
            print(f"NB11 bootstrap: {status} ({location})", flush=True)
            last_status = status
        if status == "Completed":
            break
        if status not in ("NotStarted", "InProgress"):
            raise DeployError(f"NB11 bootstrap failed: {json.dumps(result)}")
        time.sleep(4)
    else:
        raise DeployError(f"NB11 bootstrap exceeded 15 minutes. Inspect the existing job before retrying: {location}")
    if not _published_operational_source_ready(workspace_id, values, "", headers):
        raise DeployError("NB11 completed but its ontology-associated operational SQL could not be verified.")
    bind_operational_store_env(workspace_id, headers)
    print("Verified ontology-associated operational SQL before Foundry provisioning.", flush=True)


def bind_operational_store_env(workspace_id, headers) -> None:
    from operational_store_support import active_operational_items, OPERATIONAL_STORE_DESCRIPTION
    stores = active_operational_items(_workspace_artifacts(workspace_id, headers))
    if len(stores) != 1:
        raise DeployError("The shared operational SQL Database could not be resolved exactly.")
    item = fabric_get(f"workspaces/{workspace_id}/sqlDatabases/{stores[0]['id']}", headers)
    if item.get("id") != stores[0]["id"] or item.get("description") != OPERATIONAL_STORE_DESCRIPTION:
        raise DeployError("The shared operational SQL Database failed identity verification.")
    path = RAYFIN_DIR / ".env"
    path.write_text(_rebind_public_env(path.read_text(encoding="utf-8"), {
        "RAYFIN_PUBLIC_OPERATIONAL_SQL_DATABASE_ID": item["id"],
    }), encoding="utf-8")


def _published_operational_source_ready(
    workspace_id, values, sql_name, headers, *, required=True,
    definition_cache: dict[tuple[str, str, str], dict] | None = None,
) -> bool:
    from operational_store_support import is_operational_store_name
    from provision_foundry_agents import (
        read_data_agent_definition, verify_published_identity,
    )

    ontology_id = _public_config_value(values, "RAYFIN_PUBLIC_ONTOLOGY_ID")
    if not GUID_RE.fullmatch(ontology_id):
        raise DeployError("Data Agent SQL publication requires the verified selected Ontology item ID.")
    ontology = fabric_get(f"workspaces/{workspace_id}/ontologies/{ontology_id}", headers)
    if ontology.get("id") != ontology_id or type(ontology.get("properties", {}).get("generation")) is not int \
            or ontology["properties"]["generation"] != 2:
        raise DeployError("Data Agent SQL publication requires a verified numeric generation-2 Ontology.")
    items = _workspace_artifacts(workspace_id, headers)
    configured_sql_id = _public_config_value(values, "RAYFIN_PUBLIC_OPERATIONAL_SQL_DATABASE_ID")
    databases = [
        item for item in items if item["type"] == "SQLDatabase"
        and (item["displayName"] == sql_name or is_operational_store_name(item["displayName"]))
        and (not configured_sql_id or item["id"] == configured_sql_id)
    ]
    if not databases and not required:
        return False
    if len(databases) != 1:
        raise DeployError("Cannot resolve exactly one operational SQL Database for this AppBackend.")
    matches = []
    for agent in items:
        if agent["type"] != "DataAgent" or not agent["displayName"].startswith("RTI_Demo_Agent_"):
            continue
        definition = read_data_agent_definition(
            sys.modules[__name__], workspace_id, agent["id"], headers, definition_cache=definition_cache,
        )
        try:
            verify_published_identity(definition, workspace_id, ontology_id)
        except RuntimeError:
            continue
        matches.append(definition)
    if len(matches) != 1:
        raise DeployError("Exactly one published Data Agent must match the verified v2 Ontology.")
    from operational_store_support import WEATHER_PROJECT_ENTITIES, SQL_PROJECT_ENTITIES, project_source_expressions
    from ontology_notebook_support import _verify_definition
    extension = read_data_agent_definition(
        sys.modules[__name__], workspace_id, ontology_id, headers, collection="ontologies",
        definition_cache=definition_cache,
    )
    expected = []
    def require(path, text):
        expected.append({"path": path, "payload": base64.b64encode(text.encode()).decode()})
    for entity, physical in {**SQL_PROJECT_ENTITIES, **{
            name: source[0] for name, source in WEATHER_PROJECT_ENTITIES.items()}}.items():
        alias = "HydroProject_" + entity
        expression = "HydroProjectLakehouse" if entity in WEATHER_PROJECT_ENTITIES else "HydroProjectOperations"
        require(f"entities/{entity}.tmdl", f"entity {entity}\n\tbackingTable: {alias}\n")
        require(f"tables/{alias}.tmdl",
                f"table {alias}\n\tpartition {alias} = entity\n\t\tmode: directLake\n\t\tsource\n"
                f"\t\t\tentityName: {physical}\n\t\t\tschemaName: dbo\n\t\t\texpressionSource: {expression}\n")
    require("expressions.tmdl", "\n".join(project_source_expressions(
        workspace_id, _public_config_value(values, "RAYFIN_PUBLIC_LAKEHOUSE_ID"), databases[0]["id"])))
    actual_paths = {part["path"] for part in extension["definition"]["parts"]}
    if any(part["path"] not in actual_paths for part in expected):
        return False
    try:
        _verify_definition(expected, extension["definition"]["parts"])
    except RuntimeError as exc:
        raise DeployError(f"Project ontology source-binding readback failed: {exc}") from exc
    return True


def verify_lakehouse_connector(tenant: str) -> dict[str, int]:
    command = [str(node24_executable()), "--import", "tsx", str(APP_DIR / "scripts" / "local-fabric-sources.mjs")]

    def invoke(payload: dict) -> dict:
        result = subprocess.run(
            command, cwd=APP_DIR, input=json.dumps(payload), capture_output=True,
            text=True, encoding="utf-8", timeout=120, check=False,
        )
        lines = [line.removeprefix("__HYDRO_RESULT__=") for line in result.stdout.splitlines()
                 if line.startswith("__HYDRO_RESULT__=")]
        if len(lines) != 1:
            raise DeployError("Lakehouse connector verification returned no unambiguous source receipt.")
        envelope = json.loads(lines[0])
        if result.returncode or envelope.get("ok") is not True:
            raise DeployError(f"Lakehouse connector verification failed: {envelope.get('error', 'source read failed')}")
        return envelope["result"]

    configuration = invoke({"action": "configuration"})
    power_bi_token = run_with_azure_cli_reauthentication(
        tenant, "verifying the Lakehouse connector",
        lambda: run_capture(az("account", "get-access-token", "--tenant", tenant,
                              "--resource", "https://analysis.windows.net/powerbi/api",
                              "--query", "accessToken", "-o", "tsv")),
    )
    result = invoke({
        "action": "verify_lakehouse_connector", "configuration_digest": configuration["configuration_digest"],
        "tokens": {"fabric": fabric_headers(tenant)["Authorization"].removeprefix("Bearer ").strip(),
                   "graphql": power_bi_token},
    })
    counts = result.get("counts")
    if (not isinstance(counts, dict) or set(counts) != {"facilities", "equipment", "instruments"}
            or any(type(count) is not int or count <= 0 for count in counts.values())):
        raise DeployError("Lakehouse connector did not return complete nonempty asset inventories.")
    print(f"Verified connector source readiness with the deployment identity: {counts}. "
          "This does not certify signed-in SPA or Foundry agent execution.", flush=True)
    return counts

def provision_foundry_agents(tenant: str, workspace_id: str) -> None:
    values, _ = current_rayfin_target()
    if not GUID_RE.fullmatch(_public_config_value(values, "RAYFIN_PUBLIC_ONTOLOGY_ID")):
        raise DeployError(
            "The verified selected Ontology item ID is missing. Resolve the target workspace's "
            "generation-2 Ontology before Foundry setup; native graph materialization is not required. "
            "Stopped before AppBackend or Foundry provisioning."
        )
    foundry_spec = importlib.util.spec_from_file_location(
        "provision_foundry_agents", SCRIPT_DIR / "provision_foundry_agents.py"
    )
    if not foundry_spec or not foundry_spec.loader:
        raise DeployError("Foundry provisioning module is unavailable.")
    foundry = importlib.util.module_from_spec(foundry_spec)
    foundry_spec.loader.exec_module(foundry)
    with timed_operation("Foundry publishing-tool preflight"):
        hosted = foundry._load_sibling("deploy_hosted_agent")
        hosted.ensure_azd_ready(sys.modules[__name__], tenant)
    with timed_operation("Foundry project/model preflight"):
        selection = foundry.resolve_project(sys.modules[__name__], tenant, workspace_id)

    def prepare_image() -> None:
        with timed_operation("Foundry immutable image preparation (overlaps backend)"):
            foundry.prepare_hosted_image(sys.modules[__name__], tenant, selection)

    def prepare_backend() -> None:
        with timed_operation("Foundry Fabric backend gateway"):
            ensure_appbackend_identity(tenant, workspace_id)
        with timed_operation("Foundry operational source verification"):
            ensure_hosted_source_prerequisites(tenant, workspace_id)

    if not appbackend_identity_present():
        if not selection.project_id:
            selection = foundry.resolve_project(
                sys.modules[__name__], tenant, workspace_id, allow_create=True,
                creation_settings=selection.creation_settings,
            )
        print("Foundry: preparing the source image alongside the independent Fabric backend gateway.", flush=True)
        with ThreadPoolExecutor(max_workers=1) as pool:
            image = pool.submit(prepare_image)
            prepare_backend()
            image.result()
    else:
        prepare_backend()
    foundry.provision(sys.modules[__name__], tenant, workspace_id, selection=selection)


def prepare_energy_and_foundry(
    tenant: str, workspace_id: str, *, publish_energy: Callable[[], None] | None = None,
) -> None:
    from feature_workspace import FeatureWorkspaceError

    publish_energy = publish_energy or energy_workspace(tenant, workspace_id).publish_energy

    def finish_energy() -> None:
        with timed_operation("Full Deploy energy finalization (parallel with Foundry)"):
            try:
                publish_energy()
            except FeatureWorkspaceError as error:
                raise DeployError(f"Energy finalization failed: {error}") from error

    print(
        "Full Deploy: Energy finalization and Foundry setup run concurrently. "
        "App publication waits for both; only this process updates app configuration.",
        flush=True,
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        energy_job = pool.submit(finish_energy)
        with timed_operation("Full Deploy Foundry setup (parallel with Energy)"):
            provision_foundry_agents(tenant, workspace_id)
        energy_job.result()


def verify_foundry_agents(tenant: str, workspace_id: str) -> None:
    from provision_foundry_agents import verify_existing

    verify_existing(sys.modules[__name__], tenant, workspace_id)


def energy_workspace(tenant: str, workspace_id: str):
    from feature_workspace import EnergyConfig, FeatureWorkspace

    items = _workspace_artifacts(workspace_id, fabric_headers(tenant))
    matches = [item for item in items if item["type"] == "Eventhouse"
               and re.fullmatch(rf"RTI_Demo_Eventhouse_({RTI_ARTIFACT_SUFFIX_RE})", item["displayName"])]
    if len(matches) != 1:
        raise DeployError("Run Fabric setup first: energy setup requires one unambiguous RTI Eventhouse.")
    suffix = matches[0]["displayName"].removeprefix("RTI_Demo_Eventhouse_")
    checkpoint = energy_state_path(tenant, workspace_id)
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    return FeatureWorkspace(EnergyConfig(
        tenant, workspace_id, checkpoint, suffix,
    ), REPO_ROOT)


def deploy(args: argparse.Namespace) -> None:
    _FABRIC_TOKEN_CACHE.clear()
    timings = DeploymentTimings()
    succeeded = False
    try:
        with azure_cli_authentication_environment():
            _deploy(args, timings)
        succeeded = True
    finally:
        _FABRIC_TOKEN_CACHE.clear()
        timings.finish(succeeded)


def _deploy(args: argparse.Namespace, timings: DeploymentTimings) -> None:
    timings.stage(1, "Checking Azure tenant and Fabric workspace")
    if args.push_config:
        validate_git_push_ready()
    prefer_tenant_scoped_azure_cli_config(args.tenant)
    tenant_id = ensure_azure_tenant(args.tenant)
    workspace_id, workspace_name, capacity_id = resolve_workspace(args.workspace, tenant_id)
    print(f"Target workspace: {workspace_name} ({workspace_id})", flush=True)

    stage = getattr(args, "stage", "all")
    energy_setting = getattr(args, "energy_map", "keep")
    core_prepared = getattr(args, "energy_read_models_only", False)
    if core_prepared and (stage not in ("energy", "all")
                          or stage == "all" and energy_setting != "enabled"):
        raise DeployError(
            "--energy-read-models-only requires --stage energy, or --stage all --energy-map enabled "
            "after successful Core setup."
        )
    if stage == "energy":
        from feature_workspace import FeatureWorkspaceError

        timings.stage(2, "Preparing energy sources and verifying serving readback")
        print("Energy: setup - preparing map sources independently of app publication.", flush=True)
        try:
            energy = energy_workspace(tenant_id, workspace_id)
            if getattr(args, "energy_read_models_only", False):
                energy.publish_energy()
            else:
                energy.prepare_energy()
        except FeatureWorkspaceError as exc:
            raise DeployError(str(exc)) from exc
        values, _ = current_rayfin_target()
        resolve_energy_map_setting(tenant_id, workspace_id, values, {}, True)
        if (_public_config_value(values, "RAYFIN_PUBLIC_TENANT_ID") == tenant_id
                and _public_config_value(values, "RAYFIN_PUBLIC_WORKSPACE_ID") == workspace_id):
            configure_app_feature_flags(RAYFIN_DIR / ".env", enable_energy_map=True)
        print("ENERGY_SETUP_SUCCESS (source readback verified; app publication is separate).", flush=True)
        return

    feature_workspace = None
    enable_energy_map = None if energy_setting == "keep" else energy_setting == "enabled"
    if os.environ.get("FABRIC_FEATURE_CONFIG", "").strip():
        from feature_workspace import FeatureWorkspace, FeatureWorkspaceError, load_feature_config

        try:
            feature_config = load_feature_config(tenant_id, workspace_id)
            if feature_config is None:
                raise DeployError("Feature bootstrap configuration was not loaded.")
            if energy_setting != "keep" and enable_energy_map != feature_config.enable_energy_map:
                raise DeployError("Energy-map selection conflicts with FABRIC_FEATURE_CONFIG; use one consistent target configuration.")
            enable_energy_map = feature_config.enable_energy_map
            feature_workspace = FeatureWorkspace(feature_config, REPO_ROOT)
        except (FeatureWorkspaceError, ValueError, OSError) as exc:
            raise DeployError(f"Feature bootstrap configuration failed: {exc}") from exc

    timings.stage(2, "Resolving the tenant SPA app registration")
    client_id = resolve_spa(args.client_id, tenant_id)
    if not client_id:
        raise DeployError(
            "A usable Entra SPA Application (client) ID is required. Deployment stopped before "
            "changing Rayfin state so the app cannot be published with broken browser sign-in. "
            f"Ask an Entra administrator to create or identify '{APP_DISPLAY_NAME}', "
            "then retry with --client-id <guid>."
        )

    # Capture both configuration sources BEFORE any Rayfin command can modify Entra.
    # A shared SPA may already serve several Fabric webapps, so losing even one existing
    # redirect URI is a deployment failure.
    try:
        original_entra_redirects = read_entra_spa_redirects_with_reauth(client_id, tenant_id)
    except (DeployError, json.JSONDecodeError) as exc:
        raise DeployError(
            f"Could not snapshot existing SPA redirect URIs for {client_id}. "
            "Refusing to deploy because redirect preservation cannot be guaranteed. "
            f"Underlying error: {exc}"
        ) from exc
    print(
        f"Captured {len(original_entra_redirects)} existing Entra SPA redirect URI(s) "
        "for preservation.",
        flush=True,
    )

    write_rayfin_redirects(
        _unique_redirect_uris(original_entra_redirects, ["http://localhost:5173"])
    )

    if feature_workspace and stage == "all" and not core_prepared:
        try:
            feature_workspace.prepare()
        except FeatureWorkspaceError as exc:
            raise DeployError(str(exc)) from exc

    timings.stage(3, "Preparing target configuration and checking deployment prerequisites")
    if stage == "all" and energy_setting == "enabled" and not feature_workspace and not core_prepared:
        from feature_workspace import FeatureWorkspaceError

        try:
            energy_workspace(tenant_id, workspace_id).prepare_energy()
        except FeatureWorkspaceError as exc:
            raise DeployError(str(exc)) from exc
    reuse_deployment = prepare_rayfin_env(
        tenant_id,
        workspace_id,
        workspace_name,
        capacity_id,
        client_id,
        enable_energy_map=enable_energy_map,
    )
    if feature_workspace and not core_prepared:
        feature_workspace.configure_app(RAYFIN_DIR / ".env")
    values, _ = current_rayfin_target()
    configure_geo_connector(
        enabled=_public_config_value(values, "RAYFIN_PUBLIC_ENABLE_ENERGY_MAP") == "true",
    )
    ensure_deploy_dependencies()
    run_stream(node24_script(APP_DIR / "scripts" / "validate-env.mjs"), cwd=APP_DIR)
    if stage == "app":
        if not reuse_deployment:
            raise DeployError("Run Deploy app & agents to prepare this target's AppBackend and agents before website-only publication.")
        verify_foundry_agents(tenant_id, workspace_id)
    else:
        if stage == "all" and core_prepared:
            prepare_energy_and_foundry(
                tenant_id, workspace_id,
                publish_energy=feature_workspace.publish_energy if feature_workspace else None,
            )
            reuse_deployment = appbackend_identity_present()
            if not reuse_deployment:
                raise DeployError("Combined setup did not retain the verified AppBackend identity; no app was published.")
        else:
            provision_foundry_agents(tenant_id, workspace_id)
            if stage == "app-agents":
                reuse_deployment = appbackend_identity_present()
                if not reuse_deployment:
                    raise DeployError("Agent setup did not retain the verified AppBackend identity; no app was published.")
        if stage == "foundry":
            print(
                "FOUNDRY_SETUP_SUCCESS (backend identity and multi-agent configuration readback verified; "
                "no website published; agent execution is separate).",
                flush=True,
            )
            return
    values, _ = current_rayfin_target()
    if _public_config_value(values, "RAYFIN_PUBLIC_ENABLE_ENERGY_MAP") == "true":
        from feature_workspace import FeatureWorkspaceError

        try:
            energy = energy_workspace(tenant_id, workspace_id)
            energy.verify_energy()
            print("Energy: reusing prepared setup; app publication does not run Geo notebooks or republish the map agent.",
                  flush=True)
        except FeatureWorkspaceError as exc:
            raise DeployError(f"Energy prerequisites failed; run the local energy setup module first: {exc}") from exc

    timings.stage(4, "Authenticating Rayfin to the target tenant")
    ensure_rayfin_login(tenant_id, workspace_id)

    timings.stage(5, "Provisioning backend, database schema, and static app")
    if reuse_deployment:
        print("Existing backend is healthy; deploying static content without reprovisioning it.", flush=True)
        command = rayfin24("up", "staticapp", "deploy")
    else:
        command = rayfin24("up", "--workspace-id", workspace_id, "--yes")
    output = run_rayfin_deployment(command, args.tenant)
    urls = HOSTING_URL_RE.findall(output)
    if not urls:
        raise DeployError("Rayfin completed without reporting a Fabric hosting URL.")
    hosting_url = urls[-1]

    timings.stage(6, "Adding the current app URL to the preserved redirect configuration")
    rayfin_redirects = write_rayfin_redirects(
        _redirects_with_current_hosting(original_entra_redirects, hosting_url)
    )
    # Only this tenant's own URIs can be asserted against Entra; teammate origins are not registered here.
    required_entra_redirects = _unique_redirect_uris(original_entra_redirects, [hosting_url])
    print(
        f"Rayfin redirect configuration now contains {len(rayfin_redirects)} URI(s).",
        flush=True,
    )
    print(
        "Reapplying backend runtime settings and database configuration so managed-service "
        "restarts cannot retain stale CORS state.",
        flush=True,
    )
    with timed_operation("Reapply backend runtime/CORS and database settings"):
        run_rayfin_deployment(
            rayfin24(
                "up", "--workspace-id", workspace_id,
                "--exclude-services", "staticHosting", "--yes",
            ),
            args.tenant,
        )
    energy_enabled = _public_config_value(values, "RAYFIN_PUBLIC_ENABLE_ENERGY_MAP") == "true"
    connector_names = ("hydrolakehouse", "hydrooperations") + (("hydrogeo",) if energy_enabled else ())
    with timed_operation("Generate/apply all connectors and verify individual receipts"):
        connector_output = run_rayfin_deployment(
            rayfin24("up", "connector", "apply", "--json"), args.tenant,
        )
        validate_lakehouse_connector_apply(connector_output, connector_names)

    timings.stage(7, "Setting up browser sign-in (redirect, permissions, and consent)")
    if client_id:
        try:
            write_rayfin_redirects(_redirects_with_current_hosting(
                read_entra_spa_redirects_with_reauth(client_id, tenant_id), hosting_url,
            ))
            run_with_azure_cli_reauthentication(
                tenant_id,
                "configuring browser sign-in",
                lambda: run_stream(
                    node24_script(APP_DIR / "scripts" / "setup-live-auth.mjs"),
                    cwd=APP_DIR,
                    env={**os.environ, "FABRIC_DEMO_AUTH_OWNER": "orchestrator"},
                ),
               graph=True,
            )
        except DeployError as exc:
            if feature_workspace:
                raise DeployError("Feature deployment stopped: browser sign-in setup failed.") from exc
            warn_live_auth(f"Automated SPA configuration did not complete ({exc}).")
    else:
        warn_live_auth(
            "SPA configuration was skipped because no usable Application (client) ID is available."
        )

    timings.stage(8, "Checking the hosted page, Fabric backend, and sign-in readiness")
    with timed_operation("Hosted-page and Fabric backend identity readback"):
        item_id = validate_fabric_app(workspace_id, args.tenant)
        hosting_state = validate_hosted_page(hosting_url, workspace_id, item_id, args.tenant)
    with timed_operation("Endpoint identity and browser-equivalent CORS/POST readiness"):
        api_url = validate_rayfin_endpoint_contract(capacity_id, workspace_id, item_id, tenant_id)
        publishable_key = validate_rayfin_publishable_key()
        validate_appbackend_cors(api_url, hosting_url, publishable_key, energy_enabled=energy_enabled)
    print(
        "LAKEHOUSE_CONNECTOR_DATA_ACCEPTANCE=not-performed "
        "(use normal Fabric browser sign-in to verify all nine entities; "
        "connector apply and protected transport readiness are not source-execution certification).",
        flush=True,
    )
    if client_id:
        # Redirect preservation is a hard safety contract: never report success if a URI
        # that existed in Entra before deployment disappeared.
        with timed_operation("Entra redirect preservation, permissions and consent readback"):
            validate_spa_redirect_preservation(client_id, required_entra_redirects, tenant_id)
            validate_entra_live_auth_with_reauth(client_id, hosting_url, tenant_id)
    else:
        warn_live_auth(
            f"Entra validation was skipped. After an administrator creates the SPA, register "
            f"{hosting_url} as its redirect URI and run npm run setup-live-auth."
        )
    if feature_workspace and stage == "all":
        try:
            feature_workspace.finish(lakehouse_counts=verify_lakehouse_connector(tenant_id))
        except FeatureWorkspaceError as exc:
            raise DeployError(str(exc)) from exc
    print(f"DEPLOYED_APP_URL={hosting_url}", flush=True)

    if args.push_config:
        branch, _ = current_git_push_target()
        print(f"Persisting Rayfin redirect configuration to origin/{branch}...", flush=True)
        persist_generated_origin(workspace_name)
    print(
        f"SUCCESS: Hydro Operations deployment checks passed at {hosting_url} "
        f"(hosting: {hosting_state}; interactive authenticated app acceptance not performed).",
        flush=True,
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True, help="Target Entra tenant GUID or domain.")
    parser.add_argument("--workspace", required=True, help="Target Fabric workspace GUID or name.")
    parser.add_argument("--client-id", help="Existing SPA app client id; auto-resolved/created when omitted.")
    parser.add_argument("--stage", choices=("all", "energy", "foundry", "app-agents", "app"), default="all",
                        help="app-agents updates Foundry then publishes the app without repeating Core/Energy; "
                             "advanced app verifies existing Foundry without provisioning it.")
    parser.add_argument("--energy-map", choices=("keep", "enabled", "disabled"), default="keep",
                        help="Keep this target's visibility setting, or explicitly enable/disable energy navigation.")
    parser.add_argument("--energy-read-models-only", action="store_true",
                        help="After Core setup, finalize energy without reingestion; with --stage all, "
                             "overlap Energy/Foundry and publish the app only after both succeed.")
    parser.add_argument(
        "--push-config",
        action="store_true",
        help="Commit and push Rayfin's generated hosting origin to the current tracked feature branch.",
    )
    args = parser.parse_args()
    args.tenant = args.tenant.strip()
    args.workspace = args.workspace.strip()
    args.client_id = args.client_id.strip() if args.client_id else None
    if not TENANT_RE.fullmatch(args.tenant):
        parser.error("tenant must be a GUID or domain name")
    if not args.workspace or len(args.workspace) > 256:
        parser.error("workspace must be a GUID or display name")
    return args


if __name__ == "__main__":
    try:
        arguments = parse_args()
        arguments.tenant = resolve_tenant_id(arguments.tenant)
        deploy(arguments)
    except (DeployError, requests.RequestException, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1) from exc