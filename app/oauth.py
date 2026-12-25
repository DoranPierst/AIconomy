"""Browser OAuth 2.1 remote MCP endpoints and official CLI OAuth sign-in helpers (EN & TR)."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable

import psutil

from .mcp_bridge import _prepare_windows_batch_invocation
from .security import build_isolated_child_env, resolve_executable_no_cwd, without_pyinstaller_dll_dir

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
MCP_REMOTE_NPX_SPEC = "mcp-remote@0.18.3"
SNYK_NPX_SPEC = "snyk@1.1309.0"
RAILWAY_NPX_SPEC = "@railway/cli@5.75.0"


@dataclass(frozen=True)
class OAuthSupportSpec:
    kind: str  # "remote_mcp" | "cli_login"
    provider_label: str
    remote_mcp_url: str = ""
    cli_binary: str = ""
    login_args: tuple[str, ...] = ()
    status_args: tuple[str, ...] = ()
    token_args: tuple[str, ...] = ()


# Curated official OAuth 2.1 PKCE remote MCP endpoints & official CLI browser OAuth flows
OAUTH_TOOL_SPECS: dict[str, OAuthSupportSpec] = {
    # Official Remote OAuth 2.1 MCP servers (via mcp-remote -> opens browser consent automatically)
    "cloudflare_mcp": OAuthSupportSpec(
        kind="remote_mcp",
        provider_label="Cloudflare OAuth",
        remote_mcp_url="https://observability.mcp.cloudflare.com/mcp",
    ),
    "linear_mcp": OAuthSupportSpec(
        kind="remote_mcp",
        provider_label="Linear OAuth",
        remote_mcp_url="https://mcp.linear.app/mcp",
    ),
    "sentry_mcp": OAuthSupportSpec(
        kind="remote_mcp",
        provider_label="Sentry OAuth",
        remote_mcp_url="https://mcp.sentry.dev/mcp",
    ),
    "notion_mcp": OAuthSupportSpec(
        kind="remote_mcp",
        provider_label="Notion OAuth",
        remote_mcp_url="https://mcp.notion.com/mcp",
    ),
    "atlassian_mcp": OAuthSupportSpec(
        kind="remote_mcp",
        provider_label="Atlassian OAuth",
        remote_mcp_url="https://mcp.atlassian.com/v1/mcp",
    ),
    "supabase_mcp": OAuthSupportSpec(
        kind="remote_mcp",
        provider_label="Supabase OAuth",
        remote_mcp_url="https://mcp.supabase.com/mcp",
    ),
    "netlify_mcp": OAuthSupportSpec(
        kind="remote_mcp",
        provider_label="Netlify OAuth",
        remote_mcp_url="https://netlify-mcp.netlify.app/mcp",
    ),
    "stripe_mcp": OAuthSupportSpec(
        kind="remote_mcp",
        provider_label="Stripe OAuth",
        remote_mcp_url="https://mcp.stripe.com",
    ),
    "canva_mcp": OAuthSupportSpec(
        kind="remote_mcp",
        provider_label="Canva OAuth",
        remote_mcp_url="https://mcp.canva.com/mcp",
    ),
    "coderabbit_mcp": OAuthSupportSpec(
        kind="remote_mcp",
        provider_label="CodeRabbit OAuth",
        remote_mcp_url="https://mcp.coderabbit.ai/",
    ),
    "virustotal_mcp": OAuthSupportSpec(
        kind="remote_mcp",
        provider_label="VirusTotal OAuth",
        remote_mcp_url="https://ai.virustotal.com/mcp",
    ),
    # Official CLI Browser OAuth sign-in flows
    "github_mcp": OAuthSupportSpec(
        kind="cli_login",
        provider_label="GitHub CLI OAuth",
        cli_binary="gh",
        login_args=("auth", "login", "--web"),
        status_args=("auth", "status"),
        token_args=("auth", "token"),
    ),
    "gh_actions_mcp": OAuthSupportSpec(
        kind="cli_login",
        provider_label="GitHub CLI OAuth",
        cli_binary="gh",
        login_args=("auth", "login", "--web"),
        status_args=("auth", "status"),
        token_args=("auth", "token"),
    ),
    "azure_mcp": OAuthSupportSpec(
        kind="cli_login",
        provider_label="Azure CLI OAuth",
        cli_binary="az",
        login_args=("login",),
        status_args=("account", "show"),
    ),
    "gcloud_run_mcp": OAuthSupportSpec(
        kind="cli_login",
        provider_label="Google Cloud OAuth",
        cli_binary="gcloud",
        login_args=("auth", "application-default", "login"),
        status_args=("auth", "application-default", "print-access-token"),
    ),
    "snyk_mcp": OAuthSupportSpec(
        kind="cli_login",
        provider_label="Snyk Browser OAuth",
        cli_binary="npx",
        login_args=("-y", SNYK_NPX_SPEC, "auth"),
    ),
    "railway_mcp": OAuthSupportSpec(
        kind="cli_login",
        provider_label="Railway Browser OAuth",
        cli_binary="npx",
        login_args=("-y", RAILWAY_NPX_SPEC, "login"),
    ),
}


def get_oauth_spec(tool_id: str) -> OAuthSupportSpec | None:
    return OAUTH_TOOL_SPECS.get(tool_id)


def supports_oauth(tool_id: str) -> bool:
    return tool_id in OAUTH_TOOL_SPECS


def get_tool_auth_mode(tool: object) -> str:
    """Return 'oauth' when the tool explicitly uses a supported OAuth flow, else 'key'."""
    mode = str(getattr(tool, "auth_mode", "key") or "key").strip().lower()
    tid = str(getattr(tool, "id", "") or "").strip()
    if mode == "oauth" and supports_oauth(tid):
        return "oauth"
    return "key"


def _find_cli_bin(binary: str) -> str:
    return resolve_executable_no_cwd(binary)


def _run_cli_oauth_cmd(exe: str, args: tuple[str, ...] | list[str], timeout: float = 4.0) -> subprocess.CompletedProcess[str]:
    env = build_isolated_child_env({})
    arg_list = [str(a) for a in args]
    with without_pyinstaller_dll_dir():
        if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
            cmd_str = _prepare_windows_batch_invocation(exe, arg_list, env)
            return subprocess.run(
                cmd_str,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
                creationflags=NO_WINDOW,
                close_fds=True,
            )
        return subprocess.run(
            [exe, *arg_list],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=NO_WINDOW,
            close_fds=True,
        )


def _harden_mcp_auth_dir_acl(auth_dir: pathlib.Path) -> None:
    """Restrict ~/.mcp-auth directory permissions to the current user + Administrators/SYSTEM on Windows."""
    if os.name != "nt":
        try:
            auth_dir.chmod(0o700)
        except OSError:
            pass
        return
    icacls = resolve_executable_no_cwd("icacls")
    username = os.environ.get("USERNAME", "").strip()
    userdomain = os.environ.get("USERDOMAIN", "").strip()
    principal = f"{userdomain}\\{username}" if (userdomain and username) else username
    if not icacls or not principal:
        return
    try:
        with without_pyinstaller_dll_dir():
            subprocess.run(
                [
                    icacls,
                    str(auth_dir),
                    "/inheritance:r",
                    "/grant:r",
                    f"{principal}:(OI)(CI)F",
                    "*S-1-5-18:(OI)(CI)F",
                    "*S-1-5-32-544:(OI)(CI)F",
                ],
                capture_output=True,
                timeout=3,
                env=build_isolated_child_env({}),
                creationflags=NO_WINDOW,
                close_fds=True,
            )
    except Exception:
        pass


def resolve_cli_oauth_token(tool_id: str) -> str:
    """Resolve a live token from an authenticated local CLI (e.g. `gh auth token`) in RAM."""
    spec = OAUTH_TOOL_SPECS.get(tool_id)
    if spec is None or spec.kind != "cli_login" or not spec.token_args:
        return ""
    exe = _find_cli_bin(spec.cli_binary)
    if not exe:
        return ""
    try:
        proc = _run_cli_oauth_cmd(exe, spec.token_args, timeout=4.0)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip().splitlines()[0].strip()
    except Exception:
        pass
    return ""


def _has_snyk_oauth_session(home: pathlib.Path) -> bool:
    candidates = [home / ".config" / "configstore" / "snyk.json"]
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        candidates.append(pathlib.Path(appdata) / "configstore" / "snyk.json")
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        candidates.append(pathlib.Path(xdg) / "configstore" / "snyk.json")
    for p in candidates:
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(data, dict) and (str(data.get("api") or "").strip() or data.get("INTERNAL_OAUTH_TOKEN_STORAGE")):
                return True
        except Exception:
            continue
    return False


def _has_railway_oauth_session(home: pathlib.Path) -> bool:
    cfg = home / ".railway" / "config.json"
    if not cfg.is_file():
        return False
    try:
        data = json.loads(cfg.read_text(encoding="utf-8", errors="ignore"))
        if not isinstance(data, dict):
            return False
        user_obj = data.get("user")
        if isinstance(user_obj, dict) and str(user_obj.get("token") or "").strip():
            return True
        return bool(str(data.get("token") or "").strip())
    except Exception:
        return False


def _has_remote_mcp_cached_token(spec: OAuthSupportSpec, home: pathlib.Path) -> bool:
    auth_root = home / ".mcp-auth"
    if not auth_root.is_dir() or not spec.remote_mcp_url:
        return False
    url_hash = hashlib.md5(spec.remote_mcp_url.encode("utf-8")).hexdigest().lower()
    target_name = f"{url_hash}_tokens.json"
    try:
        for p in auth_root.rglob("*_tokens.json"):
            if p.name.lower() == target_name and p.is_file():
                data = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(data, dict) and str(data.get("access_token") or "").strip():
                    return True
    except Exception:
        return False
    return False


_CLI_OAUTH_CACHE_LOCK = threading.Lock()
_CLI_OAUTH_STATUS_CACHE: dict[tuple[str, str, str], tuple[float, bool]] = {}
_CLI_OAUTH_INFLIGHT: dict[tuple[str, str, str], tuple[int, int]] = {}
_CLI_OAUTH_CACHE_GEN: int = 0
_CLI_OAUTH_TOOL_GEN: dict[str, int] = {}
_CLI_OAUTH_TTL_SEC = 30.0


def invalidate_cli_oauth_cache(tool_id: str = "") -> None:
    """Clear cached CLI OAuth status probes (all tools when ``tool_id`` is empty)."""
    global _CLI_OAUTH_CACHE_GEN
    with _CLI_OAUTH_CACHE_LOCK:
        if not tool_id:
            _CLI_OAUTH_CACHE_GEN += 1
            _CLI_OAUTH_TOOL_GEN.clear()
            _CLI_OAUTH_STATUS_CACHE.clear()
            _CLI_OAUTH_INFLIGHT.clear()
        else:
            _CLI_OAUTH_TOOL_GEN[tool_id] = _CLI_OAUTH_TOOL_GEN.get(tool_id, 0) + 1
            for k in [key for key in _CLI_OAUTH_STATUS_CACHE if key[0] == tool_id]:
                _CLI_OAUTH_STATUS_CACHE.pop(k, None)
            for k in [key for key in _CLI_OAUTH_INFLIGHT if key[0] == tool_id]:
                _CLI_OAUTH_INFLIGHT.pop(k, None)


def _fast_cli_oauth_file_hint(cli_binary: str, home: pathlib.Path, *, explicit_home: bool = False) -> bool:
    """Zero-subprocess heuristic used on cold UI-thread renders while background CLI probe warms up."""
    appdata = (
        home / "AppData" / "Roaming"
        if explicit_home
        else pathlib.Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
    )
    b = (cli_binary or "").lower()
    if b == "gh":
        for p in (appdata / "GitHub CLI" / "hosts.yml", home / ".config" / "gh" / "hosts.yml"):
            try:
                if p.is_file() and p.stat().st_size > 10:
                    return True
            except OSError:
                continue
        return False
    if b == "az":
        p = home / ".azure" / "azureProfile.json"
        try:
            return p.is_file() and p.stat().st_size > 20
        except OSError:
            return False
    if b == "gcloud":
        for p in (
            appdata / "gcloud" / "application_default_credentials.json",
            home / ".config" / "gcloud" / "application_default_credentials.json",
        ):
            try:
                if p.is_file() and p.stat().st_size > 20:
                    return True
            except OSError:
                continue
        return False
    return False


def check_cli_oauth_ready(
    tool_id: str,
    home_dir: pathlib.Path | None = None,
    *,
    ui_nonblocking: bool = False,
) -> bool:
    """Return True when the tool's OAuth session actually has valid cached/CLI credentials."""
    spec = OAUTH_TOOL_SPECS.get(tool_id)
    if spec is None:
        return False
    explicit_home = home_dir is not None
    home = home_dir or pathlib.Path.home()
    if spec.kind == "remote_mcp":
        if not _find_cli_bin("npx"):
            return False
        return _has_remote_mcp_cached_token(spec, home)
    if tool_id == "snyk_mcp":
        return bool(_find_cli_bin("npx")) and _has_snyk_oauth_session(home)
    if tool_id == "railway_mcp":
        return bool(_find_cli_bin("npx")) and _has_railway_oauth_session(home)
    if not spec.status_args:
        return False
    exe = _find_cli_bin(spec.cli_binary)
    if not exe:
        return False

    cache_key = (tool_id, exe, str(home))
    now = time.monotonic()
    with _CLI_OAUTH_CACHE_LOCK:
        cached = _CLI_OAUTH_STATUS_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < _CLI_OAUTH_TTL_SEC:
            return cached[1]
        spawn_gen = (_CLI_OAUTH_CACHE_GEN, _CLI_OAUTH_TOOL_GEN.get(tool_id, 0))
        if ui_nonblocking:
            should_spawn = _CLI_OAUTH_INFLIGHT.get(cache_key) != spawn_gen
            if should_spawn:
                _CLI_OAUTH_INFLIGHT[cache_key] = spawn_gen

    if ui_nonblocking:
        if should_spawn:
            status_args = spec.status_args

            def _bg_probe() -> None:
                ok_val = False
                try:
                    proc = _run_cli_oauth_cmd(exe, status_args, timeout=4.0)
                    ok_val = proc.returncode == 0
                except Exception:
                    ok_val = False
                finally:
                    with _CLI_OAUTH_CACHE_LOCK:
                        cur_gen = (_CLI_OAUTH_CACHE_GEN, _CLI_OAUTH_TOOL_GEN.get(tool_id, 0))
                        if cur_gen == spawn_gen:
                            _CLI_OAUTH_STATUS_CACHE[cache_key] = (time.monotonic(), ok_val)
                        if _CLI_OAUTH_INFLIGHT.get(cache_key) == spawn_gen:
                            _CLI_OAUTH_INFLIGHT.pop(cache_key, None)

            threading.Thread(target=_bg_probe, daemon=True).start()
        return (
            cached[1]
            if cached is not None
            else _fast_cli_oauth_file_hint(spec.cli_binary, home, explicit_home=explicit_home)
        )

    try:
        proc = _run_cli_oauth_cmd(exe, spec.status_args, timeout=4.0)
        ok = proc.returncode == 0
    except Exception:
        ok = False
    with _CLI_OAUTH_CACHE_LOCK:
        cur_gen = (_CLI_OAUTH_CACHE_GEN, _CLI_OAUTH_TOOL_GEN.get(tool_id, 0))
        if cur_gen == spawn_gen:
            _CLI_OAUTH_STATUS_CACHE[cache_key] = (time.monotonic(), ok)
    return ok


_OAUTH_URL_RE = re.compile(r"https://[^\s\"'<>)\]]+")


def _extract_oauth_auth_url(line: str, remote_mcp_url: str, *, expect_url_next: bool) -> str:
    """Extract an OAuth authorization URL emitted by `mcp-remote` while ignoring the remote server URL itself."""
    base_clean = (remote_mcp_url or "").strip().rstrip("/").lower()
    for m in _OAUTH_URL_RE.finditer(line or ""):
        cand = m.group(0).rstrip(".,;:")
        cand_low = cand.lower().rstrip("/")
        if cand_low == base_clean:
            continue
        if expect_url_next or any(tok in cand_low for tok in ("authorize", "oauth", "login", "consent", "client_id=")):
            return cand
    return ""


def launch_browser_oauth_flow(
    tool_id: str,
    lang: str = "en",
    *,
    on_url: Callable[[str], None] | None = None,
    on_error: Callable[[str], None] | None = None,
) -> tuple[bool, str]:
    """Trigger the non-blocking browser OAuth consent flow for a supported tool."""
    is_tr = lang == "tr"
    invalidate_cli_oauth_cache(tool_id)
    spec = OAUTH_TOOL_SPECS.get(tool_id)
    if spec is None:
        return (
            False,
            "Bu araç için tarayıcı OAuth desteği yok." if is_tr else "Browser OAuth is not supported for this tool.",
        )

    if spec.kind == "remote_mcp":
        npx_bin = _find_cli_bin("npx")
        if not npx_bin:
            return (
                False,
                "OAuth köprüsü için Node.js (npx) gerekli." if is_tr else "Node.js (npx) is required for mcp-remote OAuth.",
            )
        try:
            auth_dir = pathlib.Path.home() / ".mcp-auth"
            auth_dir.mkdir(parents=True, exist_ok=True)
            _harden_mcp_auth_dir_acl(auth_dir)
            child_env = build_isolated_child_env({})
            mr_args = ["-y", MCP_REMOTE_NPX_SPEC, spec.remote_mcp_url]
            from .host_apps import without_pyinstaller_dll_dir

            with without_pyinstaller_dll_dir():
                if os.name == "nt" and npx_bin.lower().endswith((".cmd", ".bat")):
                    cmd_str = _prepare_windows_batch_invocation(npx_bin, mr_args, child_env)
                    proc = subprocess.Popen(
                        cmd_str,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=child_env,
                        creationflags=NO_WINDOW,
                        close_fds=True,
                    )
                else:
                    proc = subprocess.Popen(
                        [npx_bin, *mr_args],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=child_env,
                        creationflags=NO_WINDOW,
                        close_fds=True,
                    )

            def _monitor_oauth_helper(p: subprocess.Popen[str]) -> None:
                found_url = False
                expect_url_next = False
                err_lines: list[str] = []

                def _read_stderr() -> None:
                    nonlocal found_url, expect_url_next
                    if p.stderr is None:
                        return
                    try:
                        for raw_line in p.stderr:
                            line = raw_line.strip()
                            if not line:
                                continue
                            low = line.lower()
                            if "authorize this client" in low or "visit:" in low:
                                expect_url_next = True
                            if not found_url:
                                auth_url = _extract_oauth_auth_url(
                                    line, spec.remote_mcp_url, expect_url_next=expect_url_next
                                )
                                if auth_url:
                                    found_url = True
                                    expect_url_next = False
                                    if on_url is not None:
                                        try:
                                            on_url(auth_url)
                                        except Exception:
                                            pass
                                    continue
                            if any(tok in low for tok in ("error", "failed", "410", "404", "enotfound", "econnrefused")):
                                if len(err_lines) < 4:
                                    err_lines.append(line[:240])
                    except Exception:
                        pass

                reader = threading.Thread(target=_read_stderr, daemon=True)
                reader.start()
                try:
                    rc = p.wait(timeout=120)
                    reader.join(timeout=1.5)
                    if not found_url and rc != 0 and on_error is not None:
                        detail = err_lines[0] if err_lines else f"exit code {rc}"
                        try:
                            on_error(detail)
                        except Exception:
                            pass
                except subprocess.TimeoutExpired:
                    try:
                        parent = psutil.Process(p.pid)
                        for ch in parent.children(recursive=True):
                            try:
                                ch.terminate()
                            except Exception:
                                pass
                        parent.terminate()
                    except Exception:
                        pass
                finally:
                    if p.stdin:
                        try:
                            p.stdin.close()
                        except Exception:
                            pass

            threading.Thread(target=_monitor_oauth_helper, args=(proc,), daemon=True).start()
            msg = (
                f"{spec.provider_label} tarayıcı yetkilendirmesi başlatıldı (tarayıcınızda İzin Ver'e tıklayın)."
                if is_tr
                else f"Launched {spec.provider_label} in your browser (click Authorize in the opened tab)."
            )
            return True, msg
        except Exception as exc:
            return False, (f"OAuth başlatılamadı: {exc}" if is_tr else f"Failed to launch OAuth: {exc}")

    exe = _find_cli_bin(spec.cli_binary)
    if not exe:
        msg = (
            f"'{spec.cli_binary}' CLI aracı bulunamadı. Lütfen önce {spec.cli_binary} kurun veya API anahtarı modunu kullanın."
            if is_tr
            else f"'{spec.cli_binary}' CLI was not found on PATH. Install '{spec.cli_binary}' first or use API key mode."
        )
        return False, msg

    try:
        # Open an interactive terminal/browser login for CLI OAuth (`gh auth login --web`, `az login`, etc.)
        from .host_apps import without_pyinstaller_dll_dir

        child_env = build_isolated_child_env({})
        with without_pyinstaller_dll_dir():
            if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
                cmd_str = _prepare_windows_batch_invocation(exe, list(spec.login_args), child_env)
                subprocess.Popen(cmd_str, env=child_env, close_fds=True)
            else:
                subprocess.Popen([exe, *spec.login_args], env=child_env, close_fds=True)
        msg = (
            f"{spec.provider_label} giriş penceresi açıldı."
            if is_tr
            else f"Opened {spec.provider_label} sign-in flow."
        )
        return True, msg
    except Exception as exc:
        return False, (f"OAuth başlatılamadı: {exc}" if is_tr else f"Failed to start OAuth: {exc}")
