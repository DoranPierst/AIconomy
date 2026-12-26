"""Plugin update checking, package upgrades, Blender skills installation, and GitHub repo inspection (EN & TR)."""
from __future__ import annotations

import concurrent.futures
import contextlib
import dataclasses
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib
import traceback
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from .catalog import ToolSpec
from .host_apps import NO_WINDOW
from .mcp_bridge import _prepare_windows_batch_invocation
from .mcp_config import (
    _dedupe_yaml_frontmatter_keys,
    _force_rmtree,
    sync_blender_skills_on_disk,
    sync_caveman_on_disk,
    sync_custom_skill_tools_on_disk,
)
from .security import build_isolated_child_env, resolve_executable_no_cwd, without_pyinstaller_dll_dir
from .updater import get_current_app_version, parse_semver, resolve_github_latest_release_web


_INSTALL_TASK_LOCAL = threading.local()
_SUBPROC_PCT_RE = re.compile(r"\b(\d{1,3})\s*%")


@contextlib.contextmanager
def install_task_context(
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
):
    """Bind optional cancel_event & progress_cb to the current worker thread for `_run_isolated_cmd`."""
    prev_cancel = getattr(_INSTALL_TASK_LOCAL, "cancel_event", None)
    prev_prog = getattr(_INSTALL_TASK_LOCAL, "progress_cb", None)
    _INSTALL_TASK_LOCAL.cancel_event = cancel_event
    _INSTALL_TASK_LOCAL.progress_cb = progress_cb
    try:
        yield
    finally:
        _INSTALL_TASK_LOCAL.cancel_event = prev_cancel
        _INSTALL_TASK_LOCAL.progress_cb = prev_prog


def _parse_pkg_progress(line: str) -> tuple[int, str] | None:
    clean = line.strip()
    if not clean:
        return None
    low = clean.lower()
    m_pct = _SUBPROC_PCT_RE.search(clean)
    if m_pct:
        pct = max(0, min(100, int(m_pct.group(1))))
        if "resolving deltas" in low:
            return max(70, min(95, 70 + int(pct * 0.25))), clean[:90]
        if "receiving objects" in low or "counting objects" in low or "compressing objects" in low:
            return max(10, min(70, 10 + int(pct * 0.60))), clean[:90]
        return max(5, min(95, pct)), clean[:90]
    if "cloning into" in low:
        return 8, clean[:90]
    if "idealtree" in low or "resolving" in low or "resolved " in low:
        return 25, clean[:90]
    if "downloading" in low or "reify" in low or "prepared " in low:
        return 55, clean[:90]
    if "installed " in low or "added " in low or "up to date" in low:
        return 92, clean[:90]
    return None


def _kill_proc_tree_plugins(proc: subprocess.Popen[Any]) -> None:
    try:
        import psutil

        parent = psutil.Process(proc.pid)
        for ch in parent.children(recursive=True):
            with contextlib.suppress(Exception):
                ch.kill()
    except Exception:
        pass
    with contextlib.suppress(Exception):
        proc.kill()


def _run_isolated_cmd(cmd: list[str], timeout: int = 90) -> subprocess.CompletedProcess[str]:
    """Run a package/git subprocess with scrubbed host secrets, CWD-safe lookup, and lifecycle scripts disabled."""
    if not cmd:
        raise ValueError("Empty command")
    exe = cmd[0]
    if not pathlib.Path(exe).is_file():
        resolved = resolve_executable_no_cwd(exe)
        if resolved:
            exe = resolved
    env = build_isolated_child_env({})
    args = [str(a) for a in cmd[1:]]
    cancel_ev: threading.Event | None = getattr(_INSTALL_TASK_LOCAL, "cancel_event", None)
    prog_cb: Callable[[int, str], None] | None = getattr(_INSTALL_TASK_LOCAL, "progress_cb", None)

    if cancel_ev is None and prog_cb is None:
        with without_pyinstaller_dll_dir():
            if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
                cmd_str = _prepare_windows_batch_invocation(exe, args, env)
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
                [exe, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
                creationflags=NO_WINDOW,
                close_fds=True,
            )

    if cancel_ev is not None and cancel_ev.is_set():
        return subprocess.CompletedProcess(cmd, -1, "", "CANCELLED_BY_USER")

    if pathlib.Path(exe).stem.lower() == "git" and "clone" in args and "--progress" not in args:
        idx_c = args.index("clone")
        args = [*args[: idx_c + 1], "--progress", *args[idx_c + 1 :]]

    if prog_cb is not None:
        with contextlib.suppress(Exception):
            prog_cb(12, "")

    with without_pyinstaller_dll_dir():
        popen_arg: str | list[str] = (
            _prepare_windows_batch_invocation(exe, args, env)
            if (os.name == "nt" and exe.lower().endswith((".cmd", ".bat")))
            else [exe, *args]
        )
        proc = subprocess.Popen(
            popen_arg,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            creationflags=NO_WINDOW,
            close_fds=True,
        )

    if cancel_ev is not None:
        def _watch_cancel() -> None:
            while proc.poll() is None:
                if cancel_ev.is_set():
                    _kill_proc_tree_plugins(proc)
                    return
                time.sleep(0.12)

        threading.Thread(target=_watch_cancel, daemon=True).start()

    lines: list[str] = []
    deadline = time.monotonic() + float(timeout)
    last_pct = 12
    buf = ""
    if proc.stdout is not None:
        while True:
            if time.monotonic() > deadline:
                _kill_proc_tree_plugins(proc)
                raise subprocess.TimeoutExpired(cmd, timeout)
            if cancel_ev is not None and cancel_ev.is_set():
                _kill_proc_tree_plugins(proc)
                return subprocess.CompletedProcess(cmd, -1, "\n".join(lines), "CANCELLED_BY_USER")
            chunk = proc.stdout.read(256)
            if not chunk:
                break
            buf += chunk.decode("utf-8", errors="replace")
            while "\r" in buf or "\n" in buf:
                ir = buf.find("\r")
                in_ = buf.find("\n")
                sep = min(i for i in (ir, in_) if i >= 0)
                ln = buf[:sep].strip()
                buf = buf[sep + 1 :]
                if ln:
                    lines.append(ln)
                    if prog_cb is not None:
                        parsed = _parse_pkg_progress(ln)
                        if parsed is not None and parsed[0] > last_pct:
                            last_pct = parsed[0]
                            with contextlib.suppress(Exception):
                                prog_cb(last_pct, parsed[1])
        if buf.strip():
            lines.append(buf.strip())

    rc = proc.wait(timeout=15)
    if cancel_ev is not None and cancel_ev.is_set():
        return subprocess.CompletedProcess(cmd, -1, "\n".join(lines), "CANCELLED_BY_USER")
    out_txt = "\n".join(lines)
    return subprocess.CompletedProcess(cmd, rc, out_txt, "" if rc == 0 else out_txt)

NPM_PACKAGE_MAP: dict[str, str] = {
    "bla": "bla-agents",
    "gltf_transform": "3d-asset-processing-mcp",
    "context7": "@upstash/context7-mcp",
    "chrome_devtools": "chrome-devtools-mcp",
    "meshy": "@meshy-ai/meshy-mcp-server",
}

UV_TOOL_MAP: dict[str, str] = {
    "serena": "serena-agent",
    "unity_mcp": "mcpforunityserver",
}

PYPI_PACKAGE_MAP: dict[str, str] = {
    "serena": "serena-agent",
    "unity_mcp": "mcpforunityserver",
    "blender_mcp": "mcp-for-blender",
    "elevenlabs_mcp": "elevenlabs-mcp",
}


def resolve_dart_executable() -> str:
    """Resolve `dart` from PATH, `DART_SDK`, `FLUTTER_ROOT`, or a `flutter` SDK installation."""
    direct = resolve_executable_no_cwd("dart")
    if direct:
        return direct
    candidates: list[pathlib.Path] = []
    dart_sdk = os.environ.get("DART_SDK", "").strip()
    if dart_sdk:
        candidates.append(pathlib.Path(dart_sdk) / "bin" / ("dart.exe" if os.name == "nt" else "dart"))
    flutter_roots: list[pathlib.Path] = []
    fl_env = os.environ.get("FLUTTER_ROOT", "").strip()
    if fl_env:
        flutter_roots.append(pathlib.Path(fl_env))
    fl_exe = resolve_executable_no_cwd("flutter")
    if fl_exe:
        fl_bin = pathlib.Path(fl_exe).resolve().parent
        flutter_roots.append(fl_bin.parent)
    home = pathlib.Path.home()
    for base in (home / "flutter", home / "dev" / "flutter", pathlib.Path(r"C:\flutter"), pathlib.Path(r"C:\src\flutter")):
        flutter_roots.append(base)
    for root in flutter_roots:
        if os.name == "nt":
            candidates.append(root / "bin" / "cache" / "dart-sdk" / "bin" / "dart.exe")
            candidates.append(root / "bin" / "dart.bat")
        else:
            candidates.append(root / "bin" / "cache" / "dart-sdk" / "bin" / "dart")
            candidates.append(root / "bin" / "dart")
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return ""


def _extract_npm_package_name(tool: ToolSpec) -> str:
    """Resolve the canonical npm package name for any catalog or custom npx/npm tool."""
    if tool.id in NPM_PACKAGE_MAP:
        return NPM_PACKAGE_MAP[tool.id]
    cmd_txt = (tool.install_cmd or "").strip()
    if tool.mcp_command == "npx" or cmd_txt.startswith(("npx ", "npm ")):
        spec = _extract_npm_package_spec(tool)
        if spec and not spec.startswith(("http://", "https://", "git+", ".")):
            return _strip_npm_dist_tag(spec)
    return ""


def _extract_pypi_package_name(tool: ToolSpec) -> str:
    """Resolve the canonical PyPI package name for any catalog or custom uvx/uv tool."""
    if tool.id in PYPI_PACKAGE_MAP:
        return PYPI_PACKAGE_MAP[tool.id]
    if tool.id in UV_TOOL_MAP:
        return UV_TOOL_MAP[tool.id]
    cmd_txt = (tool.install_cmd or "").strip()
    if tool.mcp_command != "uvx" and not cmd_txt.startswith(("uvx ", "uv ")):
        return ""
    args_src = list(tool.mcp_args) if (tool.mcp_command == "uvx" and tool.mcp_args) else cmd_txt.split()[1:]
    if "--from" in args_src:
        idx_f = args_src.index("--from")
        if idx_f + 1 < len(args_src):
            from_val = args_src[idx_f + 1]
            if from_val.startswith(("git+", "http://", "https://")):
                return ""
            return re.split(r"==|>=|<=|~=|!=|@|\[", from_val, maxsplit=1)[0].strip()
    skip_next = False
    skip_words = {"tool", "install", "upgrade", "run", "--upgrade", "--reinstall", "--refresh"}
    for tok in args_src:
        if skip_next:
            skip_next = False
            continue
        if tok in ("--python", "-p", "--with", "--index-url", "--extra-index-url"):
            skip_next = True
            continue
        if tok.startswith("-") or tok in skip_words:
            continue
        if tok.startswith(("git+", "http://", "https://")):
            return ""
        base = re.split(r"==|>=|<=|~=|!=|@|\[", tok, maxsplit=1)[0].strip()
        if base:
            return base
    return ""


def _read_uv_tool_installed_version(pkg_name: str, *, appdata_dir: pathlib.Path | None = None) -> str:
    """Read the real installed PyPI distribution version from `%APPDATA%/uv/tools/<pkg>` without spawning uv."""
    if not pkg_name:
        return ""
    roaming = appdata_dir or pathlib.Path(os.environ.get("APPDATA", str(pathlib.Path.home() / "AppData" / "Roaming")))
    tool_dir = roaming / "uv" / "tools" / pkg_name / "Lib" / "site-packages"
    if not tool_dir.is_dir():
        return ""
    norm_target = re.sub(r"[-_.]+", "-", pkg_name).lower()
    try:
        for dist_info in tool_dir.glob("*.dist-info"):
            dist_pkg = dist_info.name.removesuffix(".dist-info").rsplit("-", 1)[0]
            if re.sub(r"[-_.]+", "-", dist_pkg).lower() != norm_target:
                continue
            meta = dist_info / "METADATA"
            if meta.is_file():
                for line in meta.read_text(encoding="utf-8", errors="ignore").splitlines()[:40]:
                    if line.startswith("Version:"):
                        ver = line.split(":", 1)[1].strip().lstrip("vV")
                        if ver:
                            return ver
    except OSError:
        pass
    return ""


def _read_npm_global_installed_version(pkg_name: str, *, appdata_dir: pathlib.Path | None = None) -> str:
    """Read the real installed global npm package version from `%APPDATA%/npm/node_modules/<pkg>/package.json`."""
    if not pkg_name:
        return ""
    roaming = appdata_dir or pathlib.Path(os.environ.get("APPDATA", str(pathlib.Path.home() / "AppData" / "Roaming")))
    pkg_json = roaming / "npm" / "node_modules" / pathlib.Path(*pkg_name.split("/")) / "package.json"
    if not pkg_json.is_file():
        return ""
    try:
        data = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
        return str(data.get("version") or "").strip().lstrip("vV")
    except Exception:
        return ""


def _read_cloned_skill_pack_version(tool_id: str, *, home_dir: pathlib.Path | None = None) -> str:
    """Read version metadata from any Git-cloned skill pack directory in ~/.agents/skills or skills_disabled."""
    if not tool_id:
        return ""
    home = home_dir or pathlib.Path.home()
    for sub in ("skills", "skills_disabled"):
        repo_dir = home / ".agents" / sub / tool_id
        if not repo_dir.is_dir():
            continue
        for rel_json in (
            "plugin.json",
            ".claude-plugin/plugin.json",
            "gemini-extension.json",
            "version.json",
            "package.json",
        ):
            jf = repo_dir / rel_json
            if jf.is_file():
                try:
                    data = json.loads(jf.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(data, dict):
                        ver = str(data.get("version") or "").strip().lstrip("vV")
                        if ver:
                            return ver
                except Exception:
                    pass
        pyproj = repo_dir / "pyproject.toml"
        if pyproj.is_file():
            try:
                doc = tomllib.loads(pyproj.read_text(encoding="utf-8", errors="replace"))
                proj = doc.get("project")
                if isinstance(proj, dict):
                    ver = str(proj.get("version") or "").strip().lstrip("vV")
                    if ver:
                        return ver
            except Exception:
                pass
    return ""


def _default_npx_cache_roots(
    appdata_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> list[pathlib.Path]:
    if appdata_dir is not None:
        return [appdata_dir.parent / "Local" / "npm-cache" / "_npx"]
    home = home_dir or pathlib.Path.home()
    local_app = pathlib.Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
    return [local_app / "npm-cache" / "_npx", home / ".npm" / "_npx"]


def purge_npx_package_cache(
    pkg_name: str,
    npx_roots: list[pathlib.Path] | None = None,
) -> int:
    """Purge all `_npx/<hash>` cache directories matching `pkg_name` so `npx -y pkg@ver` fetches a clean copy."""
    clean_pkg = _strip_npm_dist_tag((pkg_name or "").strip())
    if not clean_pkg:
        return 0
    roots = npx_roots if npx_roots is not None else _default_npx_cache_roots()
    pkg_subpath = pathlib.Path(*clean_pkg.split("/"))
    removed = 0
    for root in roots:
        if not root.is_dir():
            continue
        for child in list(root.iterdir()):
            if not child.is_dir():
                continue
            matched = (child / "node_modules" / pkg_subpath).exists()
            if not matched:
                root_pj = child / "package.json"
                if root_pj.is_file():
                    try:
                        doc = json.loads(root_pj.read_text(encoding="utf-8", errors="replace"))
                        deps = doc.get("dependencies") if isinstance(doc, dict) else None
                        if isinstance(deps, dict) and clean_pkg in deps:
                            matched = True
                    except Exception:
                        pass
            if matched:
                _force_rmtree(child)
                if not child.exists():
                    removed += 1
    return removed


def _read_npx_cached_version(
    pkg_name: str,
    *,
    npx_roots: list[pathlib.Path] | None = None,
    appdata_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> str:
    """Read the highest healthy cached version of `pkg_name` inside `_npx/<hash>/node_modules/<pkg>/package.json`."""
    clean_pkg = _strip_npm_dist_tag((pkg_name or "").strip())
    if not clean_pkg:
        return ""
    from .diagnostics import _is_npx_cache_entry_corrupt

    roots = npx_roots if npx_roots is not None else _default_npx_cache_roots(appdata_dir=appdata_dir, home_dir=home_dir)
    pkg_subpath = pathlib.Path(*clean_pkg.split("/"))
    found_vers: list[str] = []
    for root in roots:
        if not root.is_dir():
            continue
        for child in root.iterdir():
            if not child.is_dir() or _is_npx_cache_entry_corrupt(child):
                continue
            pj = child / "node_modules" / pkg_subpath / "package.json"
            if not pj.is_file():
                continue
            try:
                doc = json.loads(pj.read_text(encoding="utf-8", errors="replace"))
                ver = str(doc.get("version") or "").strip().lstrip("vV")
                if ver:
                    found_vers.append(ver)
            except Exception:
                continue
    if not found_vers:
        return ""
    return max(found_vers, key=parse_semver)


def _extract_clean_semver_tag(raw_tag: str) -> str:
    """Extract a clean SemVer string (`X.Y.Z...`) from a Git tag, rejecting commit-SHA or non-SemVer CI tags."""
    s = (raw_tag or "").strip()
    if not s:
        return ""
    m_direct = re.fullmatch(r"[vV]?(\d+\.\d+(?:\.\d+)*(?:[-+][0-9A-Za-z.-]+)?)", s)
    if m_direct:
        return m_direct.group(1)
    m_prefixed = re.fullmatch(r"(?:[A-Za-z0-9_./@-]+?[@/-])[vV]?(\d+\.\d+(?:\.\d+)*(?:[-+][0-9A-Za-z.-]+)?)", s)
    if m_prefixed:
        return m_prefixed.group(1)
    return ""


def _format_version_tag(ver: str) -> str:
    """Format a version string with a leading `v` only when it starts with a numeric version segment."""
    clean = (ver or "").strip()
    if not clean:
        return "v0.0.0"
    if clean[0] in ("v", "V") and len(clean) > 1 and clean[1].isdigit():
        return f"v{clean[1:]}"
    if clean[0].isdigit():
        return f"v{clean}"
    return clean


def detect_verified_disk_version(
    tool: ToolSpec,
    *,
    appdata_dir: pathlib.Path | None = None,
    projects_map: dict[str, str] | None = None,
    home_dir: pathlib.Path | None = None,
    npx_roots: list[pathlib.Path] | None = None,
) -> str:
    """Return strictly verified on-disk installed version (without falling back to `tool.version`), or `""`."""
    home = home_dir or pathlib.Path.home()

    if tool.id == "blender_skills":
        p_json = home / ".gemini" / "config" / "plugins" / "blender-skills" / "plugin.json"
        if p_json.is_file():
            try:
                disk_v = str(json.loads(p_json.read_text(encoding="utf-8")).get("version", "")).strip().lstrip("vV")
                if disk_v:
                    return disk_v
            except Exception:
                pass
        return ""

    if tool.id == "trellis":
        from .trellis_installer import read_installed_trellis_meta

        t_meta = read_installed_trellis_meta((tool.param_value or "").strip())
        t_ver = str(t_meta.get("version") or "").strip().lstrip("vV")
        return t_ver

    if (
        not tool.mcp_server_key
        and (tool.kind in ("skill_pack", "rule") or (tool.install_cmd or "").strip().startswith("git clone "))
    ):
        return _read_cloned_skill_pack_version(tool.id, home_dir=home)

    if tool.id == "unity_pipeline":
        candidates: list[pathlib.Path] = []
        if projects_map and tool.project_scope in projects_map:
            candidates.append(pathlib.Path(projects_map[tool.project_scope]))
        if (tool.param_value or "").strip():
            candidates.append(pathlib.Path(tool.param_value.strip()))
        if projects_map:
            candidates.extend(pathlib.Path(p) for p in projects_map.values() if p)
        for proj_dir in candidates:
            for fname in ("packages-lock.json", "manifest.json"):
                fp = proj_dir / "Packages" / fname
                if fp.is_file():
                    try:
                        data = json.loads(fp.read_text(encoding="utf-8", errors="replace"))
                        deps = data.get("dependencies") or {}
                        val = deps.get("com.unity.pipeline")
                        if isinstance(val, dict):
                            v = str(val.get("version") or "").strip().lstrip("vV")
                            if v:
                                return v
                        elif isinstance(val, str) and val.strip() and not val.startswith(("http", "file:")):
                            return val.strip().lstrip("vV")
                    except Exception:
                        pass
        return ""

    pypi_pkg = _extract_pypi_package_name(tool)
    if pypi_pkg:
        return _read_uv_tool_installed_version(pypi_pkg, appdata_dir=appdata_dir)

    npm_pkg = _extract_npm_package_name(tool)
    if npm_pkg:
        npm_v = _read_npm_global_installed_version(npm_pkg, appdata_dir=appdata_dir)
        if npm_v:
            return npm_v
        return _read_npx_cached_version(
            npm_pkg,
            npx_roots=npx_roots,
            appdata_dir=appdata_dir,
            home_dir=home,
        )

    return ""


def detect_installed_local_version(
    tool: ToolSpec,
    *,
    appdata_dir: pathlib.Path | None = None,
    projects_map: dict[str, str] | None = None,
    home_dir: pathlib.Path | None = None,
    npx_roots: list[pathlib.Path] | None = None,
) -> str:
    """Detect the real on-disk installed version for a tool before comparing against remote registries."""
    fallback = tool.version.strip().lstrip("vV") or "1.0.0"
    verified = detect_verified_disk_version(
        tool,
        appdata_dir=appdata_dir,
        projects_map=projects_map,
        home_dir=home_dir,
        npx_roots=npx_roots,
    )
    return verified or fallback


def _user_agent() -> str:
    return f"AIconomy/{get_current_app_version()}"


@dataclasses.dataclass(frozen=True)
class PluginCheckResult:
    """Immutable result emitted from background update checks (K9 thread safety)."""

    tool_id: str
    tool_name: str
    local_version: str
    latest_version: str
    has_update: bool
    release_notes_url: str
    error_detail: str = ""


def install_or_update_blender_skills(active_skills: set[str], lang: str = "en") -> tuple[bool, str, str]:
    """Download arjun988/blender-skills into the Antigravity plugin folder and apply active skill split."""
    is_tr = lang == "tr"
    target_root = pathlib.Path.home() / ".gemini" / "config" / "plugins" / "blender-skills"
    legacy_tmp = target_root.parent / "_tmp_blender_skills_clone"
    if legacy_tmp.exists():
        _force_rmtree(legacy_tmp)

    temp_clone = pathlib.Path(tempfile.mkdtemp(prefix="aiconomy_bs_"))
    clone_dest = temp_clone / "repo"
    try:
        proc = _run_isolated_cmd(
            ["git", "clone", "--depth", "1", "https://github.com/arjun988/blender-skills.git", str(clone_dest)],
            timeout=90,
        )
        if proc.returncode != 0:
            err = proc.stderr.strip()
            return False, "", (f"Git clone başarısız: {err}" if is_tr else f"Git clone failed: {err}")

        src_skills = clone_dest / ".claude" / "skills"
        if not src_skills.is_dir():
            return False, "", (
                "Repo içinde .claude/skills klasörü bulunamadı."
                if is_tr
                else "Directory .claude/skills was not found in the repository."
            )

        ver_tag = "v1.3.0"
        ver_json = clone_dest / "version.json"
        if ver_json.is_file():
            try:
                v_raw = json.loads(ver_json.read_text(encoding="utf-8")).get("version", "")
                if v_raw:
                    ver_tag = v_raw if str(v_raw).startswith("v") else f"v{v_raw}"
            except Exception:
                pass

        skills_dir = target_root / "skills"
        disabled_dir = target_root / "skills_disabled"
        skills_dir.mkdir(parents=True, exist_ok=True)
        disabled_dir.mkdir(parents=True, exist_ok=True)

        src_refs = src_skills / "references"
        if src_refs.is_dir():
            for dst_parent in (skills_dir, disabled_dir):
                dst_ref = dst_parent / "references"
                if dst_ref.exists():
                    _force_rmtree(dst_ref)
                shutil.copytree(src_refs, dst_ref)

        count = 0
        for item in src_skills.iterdir():
            if not item.is_dir() or item.name == "references":
                continue
            skill_md = item / "SKILL.md"
            if not skill_md.is_file():
                continue
            txt = skill_md.read_text(encoding="utf-8", errors="replace")
            txt = _dedupe_yaml_frontmatter_keys(txt)
            skill_md.write_text(txt, encoding="utf-8")

            for cleanup in (skills_dir / item.name, disabled_dir / item.name):
                if cleanup.exists():
                    _force_rmtree(cleanup)

            dest = (skills_dir if item.name in active_skills else disabled_dir) / item.name
            shutil.copytree(item, dest)
            count += 1

        plugin_json = {
            "name": "blender-skills",
            "displayName": "Blender Skills (94 Specialist Pack)",
            "version": ver_tag.lstrip("v"),
            "description": "94 specialist Blender production skills managed selectively by AIconomy.",
            "repository": "https://github.com/arjun988/blender-skills",
        }
        (target_root / "plugin.json").write_text(json.dumps(plugin_json, ensure_ascii=False, indent=2), encoding="utf-8")
        msg = (
            f"{count} Blender skill güncellendi ({ver_tag}); {len(active_skills)} açık, {count - len(active_skills)} kapalı."
            if is_tr
            else f"Updated {count} Blender skills ({ver_tag}); {len(active_skills)} enabled, {count - len(active_skills)} disabled."
        )
        return True, ver_tag, msg
    except Exception as exc:
        return False, "", (f"Kurulum hatası: {exc}" if is_tr else f"Install error: {exc}")
    finally:
        _force_rmtree(temp_clone)


def _repo_url_matches_github(raw_meta_text: str, owner: str, repo: str) -> bool:
    """Return True when a registry repository/homepage string references github.com/<owner>/<repo>."""
    if not raw_meta_text:
        return False
    pat = re.compile(rf"github\.com[:/]{re.escape(owner)}/{re.escape(repo)}(?:\.git|/|$|\"|\s|#)", re.IGNORECASE)
    return bool(pat.search(raw_meta_text))


def _verify_npm_package_ownership(
    owner: str,
    repo: str,
    branch: str,
    headers: dict[str, str],
) -> tuple[bool, str, str]:
    """Read package.json from GitHub and verify npm registry repository.url points back to owner/repo."""
    try:
        raw_req = urllib.request.Request(
            f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/package.json",
            headers={"User-Agent": headers.get("User-Agent", _user_agent())},
        )
        with urllib.request.urlopen(raw_req, timeout=6) as resp:
            pkg_json = json.loads(resp.read().decode("utf-8"))
        pkg_name = str(pkg_json.get("name") or "").strip()
        if not pkg_name or pkg_json.get("private") is True:
            return False, "", ""

        enc = pkg_name.replace("/", "%2F")
        npm_req = urllib.request.Request(
            f"https://registry.npmjs.org/{enc}/latest",
            headers={"User-Agent": headers.get("User-Agent", _user_agent())},
        )
        with urllib.request.urlopen(npm_req, timeout=6) as resp:
            npm_meta = json.loads(resp.read().decode("utf-8"))

        ver = str(npm_meta.get("version") or "").strip()
        repo_blob = json.dumps(
            {"repository": npm_meta.get("repository"), "homepage": npm_meta.get("homepage")},
            ensure_ascii=False,
        )
        if ver and _repo_url_matches_github(repo_blob, owner, repo):
            return True, pkg_name, ver
        return False, pkg_name, ver
    except Exception:
        return False, "", ""


def _verify_pypi_package_ownership(
    owner: str,
    repo: str,
    branch: str,
    headers: dict[str, str],
) -> tuple[bool, str, str]:
    """Read pyproject.toml from GitHub and verify PyPI project_urls/home_page points back to owner/repo."""
    try:
        raw_req = urllib.request.Request(
            f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/pyproject.toml",
            headers={"User-Agent": headers.get("User-Agent", _user_agent())},
        )
        with urllib.request.urlopen(raw_req, timeout=6) as resp:
            toml_txt = resp.read().decode("utf-8", errors="ignore")
        m = re.search(r'(?m)^\s*name\s*=\s*["\']([A-Za-z0-9._-]+)["\']', toml_txt)
        if not m:
            return False, "", ""
        pkg_name = m.group(1).strip()

        pypi_req = urllib.request.Request(
            f"https://pypi.org/pypi/{pkg_name}/json",
            headers={"User-Agent": headers.get("User-Agent", _user_agent())},
        )
        with urllib.request.urlopen(pypi_req, timeout=6) as resp:
            pypi_meta = json.loads(resp.read().decode("utf-8"))

        info = pypi_meta.get("info") or {}
        ver = str(info.get("version") or "").strip()
        urls_blob = json.dumps(
            {"project_urls": info.get("project_urls"), "home_page": info.get("home_page")},
            ensure_ascii=False,
        )
        if ver and _repo_url_matches_github(urls_blob, owner, repo):
            return True, pkg_name, ver
        return False, pkg_name, ver
    except Exception:
        return False, "", ""


def inspect_github_repo(repo_url: str, github_token: str = "", lang: str = "en") -> dict[str, Any]:
    """Query GitHub API and verify npm/PyPI repository ownership to prevent typosquatting."""
    is_tr = lang == "tr"
    m = re.search(r"github\.com/([^/\s]+)/([^/\s#?]+)", repo_url)
    if not m:
        raise ValueError(
            "Geçerli bir GitHub repo adresi girin (örn: https://github.com/owner/repo)."
            if is_tr
            else "Enter a valid GitHub repository URL (e.g. https://github.com/owner/repo)."
        )
    owner, repo = m.group(1), m.group(2).removesuffix(".git")
    headers = {"User-Agent": _user_agent()}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    req = urllib.request.Request(f"https://api.github.com/repos/{owner}/{repo}", headers=headers)
    with urllib.request.urlopen(req, timeout=8) as resp:
        meta = json.loads(resp.read().decode("utf-8"))

    branch = meta.get("default_branch", "main")
    tree_req = urllib.request.Request(
        f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1",
        headers=headers,
    )
    with urllib.request.urlopen(tree_req, timeout=8) as resp:
        tree_data = json.loads(resp.read().decode("utf-8"))

    paths = [item.get("path", "") for item in tree_data.get("tree", [])]
    skill_files = [p for p in paths if p.endswith("SKILL.md")]
    has_pkg = "package.json" in paths
    has_py = "pyproject.toml" in paths
    env_example_files = [p for p in paths if p.endswith(".env.example") or p == ".env.sample"]
    needs_key = any("API_KEY" in p.upper() for p in paths) or bool(env_example_files)
    vault_key_name = ""
    if env_example_files:
        try:
            env_rel = sorted(env_example_files, key=len)[0]
            env_req = urllib.request.Request(
                f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{urllib.parse.quote(env_rel)}",
                headers={"User-Agent": _user_agent()},
            )
            with urllib.request.urlopen(env_req, timeout=4) as env_resp:
                env_txt = env_resp.read(16384).decode("utf-8", errors="ignore")
            m_env_key = re.search(
                r"^[ \t]*(?:export[ \t]+)?([A-Z][A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|URI|URL|DSN))[ \t]*=",
                env_txt,
                flags=re.MULTILINE,
            )
            if m_env_key:
                vault_key_name = m_env_key.group(1)
        except Exception:
            pass
    if needs_key and not vault_key_name:
        clean_repo_tok = re.sub(r"[^A-Z0-9]+", "_", repo.upper()).strip("_")
        clean_repo_tok = re.sub(r"(?:_MCP(?:_SERVER)?|_SERVER)$", "", clean_repo_tok) or "CUSTOM_TOOL"
        vault_key_name = f"{clean_repo_tok}_API_KEY"

    detected_ver = "v1.0.0"
    registry_verified = True
    security_warning = ""

    if len(skill_files) > 1:
        kind = "skill_pack"
        cmd = f"git clone https://github.com/{owner}/{repo}.git"
        mcp_cmd, mcp_args = "", []
    elif len(skill_files) == 1 and not has_pkg and not has_py:
        kind = "rule"
        cmd = f"git clone https://github.com/{owner}/{repo}.git"
        mcp_cmd, mcp_args = "", []
    elif has_pkg:
        ok_npm, pkg_name, pkg_ver = _verify_npm_package_ownership(owner, repo, branch, headers)
        if ok_npm and pkg_name and pkg_ver:
            kind = "stdio"
            detected_ver = f"v{pkg_ver.lstrip('vV')}"
            pinned = f"{pkg_name}@{pkg_ver}"
            cmd = f"npx -y {pinned}"
            mcp_cmd, mcp_args = "npx", ["-y", pinned]
        else:
            kind = "cli"
            cmd = f"git clone https://github.com/{owner}/{repo}.git"
            mcp_cmd, mcp_args = "", []
            registry_verified = False
            cand_lbl = pkg_name or repo
            security_warning = (
                f"Güvenlik uyarısı: npm üzerindeki '{cand_lbl}' paketinin bu GitHub deposuna ({owner}/{repo}) ait olduğu doğrulanamadı. "
                "Olası sahte paket (typosquatting) riskine karşı otomatik npx komutu engellendi; güvenli git clone moduna alındı."
                if is_tr
                else f"Security warning: Could not verify that npm package '{cand_lbl}' is owned by {owner}/{repo}. "
                "Automatic npx execution was blocked to prevent typosquatting; switched to safe git clone."
            )
    elif has_py:
        ok_pypi, pkg_name, pkg_ver = _verify_pypi_package_ownership(owner, repo, branch, headers)
        if ok_pypi and pkg_name and pkg_ver:
            kind = "stdio"
            detected_ver = f"v{pkg_ver.lstrip('vV')}"
            pinned = f"{pkg_name}=={pkg_ver}"
            cmd = f"uvx {pinned}"
            mcp_cmd, mcp_args = "uvx", [pinned]
        else:
            kind = "cli"
            cmd = f"git clone https://github.com/{owner}/{repo}.git"
            mcp_cmd, mcp_args = "", []
            registry_verified = False
            cand_lbl = pkg_name or repo
            security_warning = (
                f"Güvenlik uyarısı: PyPI üzerindeki '{cand_lbl}' paketinin bu GitHub deposuna ({owner}/{repo}) ait olduğu doğrulanamadı. "
                "Olası sahte paket riskine karşı otomatik uvx komutu engellendi; güvenli git clone moduna alındı."
                if is_tr
                else f"Security warning: Could not verify that PyPI package '{cand_lbl}' is owned by {owner}/{repo}. "
                "Automatic uvx execution was blocked to prevent typosquatting; switched to safe git clone."
            )
    else:
        kind = "cli"
        cmd = f"git clone https://github.com/{owner}/{repo}.git"
        mcp_cmd, mcp_args = "", []

    return {
        "id": f"gh_{owner}_{repo}".lower().replace("-", "_"),
        "name": f"{repo} ({owner})",
        "version": detected_ver,
        "description": meta.get("description") or ("GitHub üzerinden algılanan araç." if is_tr else "Tool detected from GitHub."),
        "stars": meta.get("stargazers_count", 0),
        "kind": kind,
        "install_cmd": cmd,
        "mcp_command": mcp_cmd,
        "mcp_args": mcp_args,
        "skill_count": len(skill_files),
        "needs_api_key": needs_key,
        "vault_key_name": vault_key_name,
        "repo_url": f"https://github.com/{owner}/{repo}",
        "registry_verified": registry_verified,
        "security_warning": security_warning,
    }


def check_single_tool_update(tool: ToolSpec, github_token: str = "") -> PluginCheckResult:
    """Comprehensive read-only version check across all catalog/custom tools & companion addons.

    Never mutates ``tool`` (safe on worker threads).
    """
    local_ver = detect_installed_local_version(tool)
    remote_ver = local_ver
    notes_url = ""
    err_detail = ""
    companion_needs_update = False

    gh_match = re.search(r"github\.com/([^/\s]+)/([^/\s#?]+)", tool.repo_url)
    if gh_match:
        gh_owner, gh_repo = gh_match.group(1), gh_match.group(2).removesuffix(".git")
        notes_url = f"https://github.com/{gh_owner}/{gh_repo}/releases"
    else:
        gh_owner, gh_repo = "", ""

    ua = _user_agent()
    headers = {"User-Agent": ua}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    npm_pkg = _extract_npm_package_name(tool)
    pypi_pkg = _extract_pypi_package_name(tool)
    resolved_remote = False

    try:
        if tool.id == "blender_skills":
            notes_url = "https://github.com/arjun988/blender-skills/blob/main/CHANGELOG.md"
            req = urllib.request.Request(
                "https://raw.githubusercontent.com/arjun988/blender-skills/main/version.json",
                headers={"User-Agent": ua},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                v_raw = str(json.loads(resp.read().decode("utf-8")).get("version", "")).strip().lstrip("vV")
                if v_raw:
                    remote_ver = v_raw
                    resolved_remote = True

        elif tool.id == "unity_pipeline":
            remote_ver = local_ver
            notes_url = tool.repo_url if tool.repo_url.startswith("http") else ""
            resolved_remote = True

        elif tool.mcp_command == "dart":
            # Built-in Dart/Flutter SDK MCP server (`dart mcp-server`): avoid false-positive monorepo tags (e.g. skills-v1.1.0)
            remote_ver = local_ver
            notes_url = tool.repo_url if tool.repo_url.startswith("http") else ""
            resolved_remote = True

        elif npm_pkg:
            encoded_pkg = npm_pkg.replace("/", "%2F")
            req = urllib.request.Request(
                f"https://registry.npmjs.org/{encoded_pkg}/latest",
                headers={"User-Agent": ua},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    meta = json.loads(resp.read().decode("utf-8"))
                    v_raw = str(meta.get("version", "")).strip().lstrip("vV")
                    if v_raw:
                        remote_ver = v_raw
                        resolved_remote = True
                if not notes_url:
                    notes_url = f"https://www.npmjs.com/package/{npm_pkg}?activeTab=versions"
            except urllib.error.HTTPError as npm_exc:
                if npm_exc.code != 404 or not (gh_owner and gh_repo):
                    raise

        elif pypi_pkg:
            req = urllib.request.Request(
                f"https://pypi.org/pypi/{pypi_pkg}/json",
                headers={"User-Agent": ua},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    meta = json.loads(resp.read().decode("utf-8"))
                    v_raw = str(meta.get("info", {}).get("version", "")).strip().lstrip("vV")
                    if v_raw:
                        remote_ver = v_raw
                        resolved_remote = True
                if not notes_url:
                    notes_url = f"https://pypi.org/project/{pypi_pkg}/#history"
            except urllib.error.HTTPError as pypi_exc:
                if pypi_exc.code != 404 or not (gh_owner and gh_repo):
                    raise

        if not resolved_remote and gh_owner and gh_repo:
            used_api = False
            if github_token:
                try:
                    req = urllib.request.Request(
                        f"https://api.github.com/repos/{gh_owner}/{gh_repo}/releases/latest",
                        headers=headers,
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        rel = json.loads(resp.read().decode("utf-8"))
                        clean_tag = _extract_clean_semver_tag(str(rel.get("tag_name", "")))
                        if clean_tag:
                            remote_ver = clean_tag
                        if rel.get("html_url"):
                            notes_url = str(rel["html_url"])
                        used_api = True
                except urllib.error.HTTPError as api_exc:
                    if api_exc.code == 404:
                        used_api = True
                    elif api_exc.code not in (403, 429):
                        raise

            if not used_api:
                raw_tag, tag_url, web_ok = resolve_github_latest_release_web(gh_owner, gh_repo, ua, timeout=5.0)
                clean_tag = _extract_clean_semver_tag(raw_tag)
                if clean_tag:
                    remote_ver = clean_tag
                if tag_url:
                    notes_url = tag_url
                if not web_ok:
                    err_detail = f"Connection failed — https://github.com/{gh_owner}/{gh_repo}/releases/latest"
    except urllib.error.HTTPError as http_exc:
        if http_exc.code != 404:
            err_detail = f"HTTP {http_exc.code} ({http_exc.reason}) — URL: {http_exc.url}"
    except Exception as exc:
        err_detail = f"{type(exc).__name__}: {exc}"

    # Companion addon version/protocol check for Blender MCP (catches stale blender_mcp.py even if server matches)
    if tool.id == "blender_mcp":
        try:
            from .environment import inspect_blender_mcp_addon_versions

            b_info = inspect_blender_mcp_addon_versions()
            if b_info.get("outdated"):
                companion_needs_update = True
            # Also flag upgrade if user's tool is still pinned to deprecated blender-mcp wrapper
            if any("blender-mcp" in str(a) for a in (tool.mcp_args or [])):
                companion_needs_update = True
        except Exception:
            pass

    has_upd = parse_semver(remote_ver) > parse_semver(local_ver) or companion_needs_update
    return PluginCheckResult(
        tool_id=tool.id,
        tool_name=tool.name,
        local_version=_format_version_tag(local_ver),
        latest_version=_format_version_tag(remote_ver),
        has_update=has_upd,
        release_notes_url=notes_url,
        error_detail=err_detail,
    )


def check_all_tools_updates_parallel(
    tools: list[ToolSpec],
    github_token: str = "",
) -> tuple[list[PluginCheckResult], list[tuple[str, str]]]:
    """Check updates for all tools in parallel without mutating any ToolSpec objects."""
    results: list[PluginCheckResult] = []
    errors: list[tuple[str, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        future_map = {pool.submit(check_single_tool_update, t, github_token): t for t in tools}
        for fut, t in future_map.items():
            try:
                res = fut.result()
                results.append(res)
                if res.error_detail:
                    errors.append((t.name, res.error_detail))
            except Exception as exc:
                errors.append((t.name, f"{type(exc).__name__}: {exc}"))
    return results, errors


def _fmt_cmd_raw(cmd: list[str], proc: subprocess.CompletedProcess[str], is_tr: bool) -> str:
    if is_tr:
        return f"Komut: {' '.join(cmd)}\nÇıkış kodu: {proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return f"Command: {' '.join(cmd)}\nExit code: {proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def is_manual_local_tool(tool: ToolSpec) -> bool:
    """Return True for advanced local/engine tools that require manual setup instead of 1-click download."""
    return tool.id in ("trellis", "unity_pipeline")


def detect_manual_tool_installed(
    tool: ToolSpec,
    projects_map: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Verify whether a manual local tool's real runtime/package exists on disk."""
    if tool.id == "trellis":
        base_str = (tool.param_value or "").strip()
        if base_str:
            rt_dir = pathlib.Path(base_str) / "runtime"
            for exe_name in ("trellis-server.exe", "trellis-cli.exe"):
                cand = rt_dir / exe_name
                if cand.is_file():
                    return True, str(cand)
            return False, str(rt_dir / "trellis-server.exe")
        return False, str(pathlib.Path.home() / "Trellis" / "runtime" / "trellis-server.exe")

    if tool.id == "unity_pipeline":
        candidates: list[pathlib.Path] = []
        if projects_map and tool.project_scope in projects_map:
            candidates.append(pathlib.Path(projects_map[tool.project_scope]))
        if (tool.param_value or "").strip():
            candidates.append(pathlib.Path(tool.param_value.strip()))
        if projects_map:
            for p_str in projects_map.values():
                if p_str:
                    candidates.append(pathlib.Path(p_str))
        seen: set[str] = set()
        for proj_dir in candidates:
            key = os.path.normcase(str(proj_dir))
            if key in seen:
                continue
            seen.add(key)
            manifest = proj_dir / "Packages" / "manifest.json"
            if manifest.is_file():
                try:
                    if "com.unity.pipeline" in manifest.read_text(encoding="utf-8", errors="ignore"):
                        return True, str(manifest)
                except OSError:
                    pass
        first_exp = str(candidates[0] / "Packages" / "manifest.json") if candidates else "Packages/manifest.json"
        return False, first_exp

    return False, ""


def update_single_tool(
    tool: ToolSpec,
    active_skills: set[str],
    install_if_missing: bool = False,
    lang: str = "en",
) -> tuple[bool, str, str, str]:
    """Safely upgrade (or install when ``install_if_missing=True``) a single tool.

    Returns (ok, new_version_tag, short_summary, raw_log_detail). Never mutates ``tool``.
    """
    is_tr = lang == "tr"
    ua = _user_agent()
    try:
        if tool.id == "blender_skills":
            plugin_dir = pathlib.Path.home() / ".gemini" / "config" / "plugins" / "blender-skills"
            is_installed = (plugin_dir / "skills").is_dir() or (plugin_dir / "skills_disabled").is_dir()
            if is_installed or install_if_missing:
                ok, ver_tag, msg = install_or_update_blender_skills(active_skills, lang=lang)
                return ok, ver_tag or tool.version, msg, msg
            msg = (
                "Henüz indirilmedi (kurmak için seçip 'Seçilenleri kur / güncelle' tıklayın)."
                if is_tr
                else "Not installed yet (select and click 'Install / Update selected')."
            )
            return True, tool.version, msg, msg

        if tool.id == "caveman":
            active_dir = pathlib.Path.home() / ".agents" / "skills" / "caveman"
            disabled_dir = pathlib.Path.home() / ".agents" / "skills_disabled" / "caveman"
            cav_dir = active_dir if active_dir.is_dir() else (disabled_dir if disabled_dir.is_dir() else active_dir)
            if (cav_dir / ".git").is_dir():
                cmd = ["git", "-C", str(cav_dir), "pull", "--ff-only"]
                proc = _run_isolated_cmd(cmd, timeout=30)
                raw = _fmt_cmd_raw(cmd, proc, is_tr)
                if proc.returncode == 0:
                    out = proc.stdout.strip() or ("Güncel." if is_tr else "Up to date.")
                    return True, tool.version, f"git pull: {out}", raw
                err_first = (proc.stderr.strip() or proc.stdout.strip() or "git error").splitlines()[0]
                return False, "", f"git pull: {err_first}", raw

            has_existing_md = (cav_dir / "SKILL.md").is_file()
            if not has_existing_md and not install_if_missing:
                msg = (
                    "Caveman henüz indirilmedi."
                    if is_tr
                    else "Caveman is not installed on disk yet."
                )
                return True, tool.version, msg, str(cav_dir)

            # Brand-new PC install OR HTTPS update: fetch latest official SKILL.md via HTTPS (no Git required)
            raw_url = "https://raw.githubusercontent.com/JuliusBrussee/caveman/main/skills/caveman/SKILL.md"
            try:
                req = urllib.request.Request(raw_url, headers={"User-Agent": ua})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    skill_txt = resp.read().decode("utf-8", errors="replace")
                if "name:" in skill_txt and len(skill_txt.strip()) > 60:
                    cav_dir.mkdir(parents=True, exist_ok=True)
                    clean_md = _dedupe_yaml_frontmatter_keys(skill_txt)
                    (cav_dir / "SKILL.md").write_text(clean_md, encoding="utf-8")
                    msg = (
                        f"Caveman kuralı güncellendi: {cav_dir}"
                        if (has_existing_md and is_tr)
                        else (
                            f"Updated Caveman rule: {cav_dir}"
                            if has_existing_md
                            else (
                                f"Caveman kuralı indirildi ve kuruldu: {cav_dir}"
                                if is_tr
                                else f"Downloaded and installed Caveman rule: {cav_dir}"
                            )
                        )
                    )
                    return True, (tool.latest_version or tool.version), msg, raw_url
            except Exception as dl_exc:
                dl_err = str(dl_exc)
            else:
                dl_err = "Unexpected SKILL.md payload"

            if has_existing_md:
                msg = (
                    "Çevrimdışı: mevcut yerel SKILL.md korundu."
                    if is_tr
                    else "Offline: existing local SKILL.md preserved."
                )
                return True, tool.version, msg, str(cav_dir / "SKILL.md")

            git_exe = resolve_executable_no_cwd("git")
            if not git_exe:
                err_msg = (
                    f"Caveman indirilemedi ({dl_err}) ve Git bulunamadı."
                    if is_tr
                    else f"Failed to download Caveman ({dl_err}) and Git was not found."
                )
                return False, "", err_msg, raw_url

            tmp_cav = pathlib.Path(tempfile.mkdtemp(prefix="aiconomy_cav_"))
            try:
                clone_dst = tmp_cav / "repo"
                cmd = [git_exe, "clone", "--depth", "1", "https://github.com/JuliusBrussee/caveman.git", str(clone_dst)]
                proc = _run_isolated_cmd(cmd, timeout=60)
                raw = _fmt_cmd_raw(cmd, proc, is_tr)
                if proc.returncode != 0:
                    err_first = (proc.stderr.strip() or proc.stdout.strip() or "git clone error").splitlines()[0]
                    return False, "", f"git clone: {err_first}", raw
                src_md = clone_dst / "skills" / "caveman" / "SKILL.md"
                if not src_md.is_file():
                    src_md = clone_dst / "SKILL.md"
                if not src_md.is_file():
                    return (
                        False,
                        "",
                        "Caveman deposunda SKILL.md bulunamadı." if is_tr else "SKILL.md not found in Caveman repository.",
                        raw,
                    )
                active_dir.mkdir(parents=True, exist_ok=True)
                clean_md = _dedupe_yaml_frontmatter_keys(src_md.read_text(encoding="utf-8", errors="replace"))
                (active_dir / "SKILL.md").write_text(clean_md, encoding="utf-8")
                msg = (
                    f"Caveman kuralı Git üzerinden kuruldu: {active_dir}"
                    if is_tr
                    else f"Installed Caveman rule via Git: {active_dir}"
                )
                return True, tool.version, msg, raw
            finally:
                _force_rmtree(tmp_cav)

        if tool.id in UV_TOOL_MAP:
            pkg = UV_TOOL_MAP[tool.id]
            uv_exe = resolve_executable_no_cwd("uv")
            if not uv_exe:
                msg = "uv paket yöneticisi bulunamadı." if is_tr else "uv package manager not found on PATH."
                return False, "", msg, pkg
            if install_if_missing:
                cmd = [uv_exe, "tool", "install", "--upgrade"]
                if pkg == "mcpforunityserver":
                    cmd.extend(["--python", "3.12"])
                cmd.append(pkg)
            else:
                cmd = [uv_exe, "tool", "upgrade", pkg]

            proc = _run_isolated_cmd(cmd, timeout=90)
            combined = (proc.stdout + "\n" + proc.stderr).strip()
            raw = _fmt_cmd_raw(cmd, proc, is_tr)
            if proc.returncode == 0 or "Nothing to upgrade" in combined or "already installed" in combined.lower():
                det_ver = tool.latest_version or tool.version
                try:
                    l_proc = _run_isolated_cmd([uv_exe, "tool", "list"], timeout=15)
                    if l_proc.returncode == 0:
                        m_uv = re.search(rf"(?m)^{re.escape(pkg)}\s+v?([0-9][^\s]+)", l_proc.stdout)
                        if m_uv:
                            det_ver = f"v{m_uv.group(1).lstrip('vV')}"
                except Exception:
                    pass
                return True, det_ver, (f"uv tool ({pkg}): Güncel ({det_ver})." if is_tr else f"uv tool ({pkg}): Up to date ({det_ver})."), raw
            if "is not installed" in combined.lower() and not install_if_missing:
                msg = (
                    f"{pkg} özel dizinde kurulu (mevcut kurulum korundu)."
                    if is_tr
                    else f"{pkg} is installed in a custom path (existing installation preserved)."
                )
                return True, tool.version, msg, raw
            first_line = (proc.stderr.strip() or proc.stdout.strip() or "uv tool error").splitlines()[0]
            return False, "", f"uv tool ({pkg}): {first_line}", raw

        if tool.id in NPM_PACKAGE_MAP:
            pkg = NPM_PACKAGE_MAP[tool.id]
            latest_ver = ""
            try:
                encoded_pkg = pkg.replace("/", "%2F")
                req = urllib.request.Request(f"https://registry.npmjs.org/{encoded_pkg}/latest", headers={"User-Agent": ua})
                with urllib.request.urlopen(req, timeout=6) as resp:
                    meta = json.loads(resp.read().decode("utf-8"))
                    latest_ver = meta.get("version", "")
            except Exception as exc:
                err_lbl = f"npm sorgu hatası ({pkg}): {exc}" if is_tr else f"npm lookup error ({pkg}): {exc}"
                return False, "", err_lbl, traceback.format_exc()

            new_v_tag = f"v{latest_ver}" if latest_ver else tool.version
            target_spec = f"{pkg}@{latest_ver}" if latest_ver else pkg
            npm_exe = resolve_executable_no_cwd("npm")
            if not npm_exe:
                msg = (
                    "Node.js / npm bulunamadı. Lütfen Node.js kurun."
                    if is_tr
                    else "Node.js / npm not found on PATH. Please install Node.js."
                )
                return False, "", msg, target_spec
            purge_npx_package_cache(pkg)
            cmd = [npm_exe, "install", "-g", "--ignore-scripts", "--no-fund", "--no-audit", target_spec]
            proc = _run_isolated_cmd(cmd, timeout=90)
            raw = _fmt_cmd_raw(cmd, proc, is_tr)
            if proc.returncode != 0 and "EEXIST" in (proc.stderr + "\n" + proc.stdout):
                cache_cmd = [npm_exe, "cache", "add", target_spec]
                proc2 = _run_isolated_cmd(cache_cmd, timeout=90)
                raw = raw + "\n\n" + _fmt_cmd_raw(cache_cmd, proc2, is_tr)
                proc = proc2
            if proc.returncode != 0:
                first_err = (proc.stderr.strip() or proc.stdout.strip() or "npm install error").splitlines()[0]
                return False, "", f"npm install ({pkg}): {first_err}", raw
            purge_npx_package_cache(pkg)
            msg = (
                f"{pkg} global olarak {new_v_tag} sürümüne güncellendi (--ignore-scripts)."
                if is_tr
                else f"Updated {pkg} globally to {new_v_tag} (--ignore-scripts)."
            )
            return True, new_v_tag, msg, raw

        if tool.id in PYPI_PACKAGE_MAP:
            pkg = PYPI_PACKAGE_MAP[tool.id]
            latest_ver = ""
            try:
                req = urllib.request.Request(f"https://pypi.org/pypi/{pkg}/json", headers={"User-Agent": ua})
                with urllib.request.urlopen(req, timeout=6) as resp:
                    meta = json.loads(resp.read().decode("utf-8"))
                    latest_ver = meta.get("info", {}).get("version", "")
            except Exception as exc:
                err_lbl = f"PyPI sorgu hatası ({pkg}): {exc}" if is_tr else f"PyPI lookup error ({pkg}): {exc}"
                return False, "", err_lbl, traceback.format_exc()
            new_v_tag = f"v{latest_ver}" if latest_ver else tool.version
            uv_exe = resolve_executable_no_cwd("uv")
            if not uv_exe:
                msg = "uv paket yöneticisi bulunamadı. Lütfen uv kurun." if is_tr else "uv package manager not found on PATH. Please install uv."
                return False, "", msg, pkg
            if not latest_ver:
                msg = f"PyPI sürüm bilgisi alınamadı ({pkg})." if is_tr else f"Could not resolve PyPI version ({pkg})."
                return False, "", msg, pkg
            target_py = f"{pkg}=={latest_ver}"
            cmd = [uv_exe, "tool", "install", "--upgrade", target_py]
            proc = _run_isolated_cmd(cmd, timeout=90)
            comb = (proc.stdout + "\n" + proc.stderr).strip()
            raw = _fmt_cmd_raw(cmd, proc, is_tr)
            if proc.returncode != 0 and "no executables are provided" in comb.lower():
                warm_cmd = [uv_exe, "tool", "run", "--refresh", target_py, "--help"]
                proc2 = _run_isolated_cmd(warm_cmd, timeout=60)
                raw = raw + "\n\n" + _fmt_cmd_raw(warm_cmd, proc2, is_tr)
                if proc2.returncode == 0:
                    proc = proc2
                    comb = (proc2.stdout + "\n" + proc2.stderr).strip()
            if proc.returncode == 0 or "already installed" in comb.lower() or "nothing to upgrade" in comb.lower():
                addon_note = ""
                if tool.id == "blender_mcp":
                    try:
                        from .environment import find_blender_installations, install_and_enable_blender_addon

                        if find_blender_installations():
                            ok_ad, ad_msg = install_and_enable_blender_addon(
                                lang=lang,
                                package_spec=target_py,
                            )
                            addon_note = f" | {ad_msg}"
                            raw = f"{raw}\n\n[Blender Addon Sync] ok={ok_ad}: {ad_msg}"
                    except Exception as ad_exc:
                        raw = f"{raw}\n\n[Blender Addon Sync Error] {ad_exc}"
                msg = (
                    f"{pkg} {new_v_tag} sürümüne güncellendi.{addon_note}"
                    if is_tr
                    else f"Updated {pkg} to {new_v_tag}.{addon_note}"
                )
                return True, new_v_tag, msg, raw
            first_err = (proc.stderr.strip() or proc.stdout.strip() or "uv tool install error").splitlines()[0]
            return False, "", f"uv ({pkg}): {first_err}", raw

        if tool.id == "trellis":
            found, found_path = detect_manual_tool_installed(tool)
            if found:
                msg = (
                    "Yerel TRELLIS kurulumu doğrulandı (mevcut ağırlık dosyaları korundu)."
                    if is_tr
                    else "Local TRELLIS installation verified (existing weights preserved)."
                )
                return True, tool.version, msg, found_path
            msg = (
                "TRELLIS henüz kurulu değil: Eklentiler kütüphanesindeki 'Kur / Model Seç...' penceresinden ekran kartınıza uygun paketi (8 GB Q4 / 12-16 GB Q8 / 24 GB+ F16) seçip otomatik kurabilir veya mevcut klasörünüzü bağlayabilirsiniz."
                if is_tr
                else "TRELLIS is not installed yet: click 'Install / Choose Model...' in the Plugins library to pick your VRAM tier (8 GB Q4 / 12-16 GB Q8 / 24 GB+ F16) and install automatically, or link an existing folder."
            )
            return False, "", msg, f"{found_path}\n{tool.repo_url}"

        if tool.id == "unity_pipeline":
            found, found_path = detect_manual_tool_installed(tool)
            if found:
                msg = (
                    "Unity Pipeline (com.unity.pipeline) paket kurulumu doğrulandı."
                    if is_tr
                    else "Unity Pipeline (com.unity.pipeline) package installation verified."
                )
                return True, tool.version, msg, found_path
            msg = (
                "Unity Pipeline (com.unity.pipeline) bir Unity 6 UPM paketidir; Unity Package Manager üzerinden projenize ekledikten sonra proje klasörünü bağlayın."
                if is_tr
                else "Unity Pipeline (com.unity.pipeline) is a Unity 6 UPM package; install it via Unity Package Manager and link your project folder."
            )
            return False, "", msg, f"{found_path}\n{tool.repo_url}"

        if tool.mcp_command == "dart":
            dart_exe = resolve_dart_executable()
            if not dart_exe:
                msg = (
                    "Dart / Flutter SDK bulunamadı. Lütfen Dart 3.9+ veya Flutter SDK kurup PATH'e ekleyin."
                    if is_tr
                    else "Dart / Flutter SDK not found. Install Dart 3.9+ or Flutter SDK and add it to PATH."
                )
                return False, "", msg, "dart mcp-server"
            ver_out = ""
            try:
                proc = _run_isolated_cmd([dart_exe, "--version"], timeout=15)
                ver_out = (proc.stdout + "\n" + proc.stderr).strip()
            except Exception:
                ver_out = dart_exe
            msg = (
                f"Dart/Flutter SDK yerleşik `dart mcp-server` doğrulandı: {dart_exe}"
                if is_tr
                else f"Verified built-in Dart/Flutter SDK `dart mcp-server`: {dart_exe}"
            )
            return True, tool.version, msg, ver_out or dart_exe

        cmd_chk = (tool.install_cmd or "").strip()
        if tool.mcp_command in ("npx", "uvx") or cmd_chk.startswith(("npx ", "npm ", "uvx ", "uv ", "git clone ")):
            return install_library_tool(tool, active_skills, lang=lang, upgrade_to_latest=True)

        if "github.com/" in tool.repo_url:
            m = re.search(r"github\.com/([^/\s]+)/([^/\s#?]+)", tool.repo_url)
            if m:
                owner, repo = m.group(1), m.group(2).removesuffix(".git")
                raw_tag, tag_url, web_ok = resolve_github_latest_release_web(owner, repo, ua, timeout=6.0)
                clean_tag = _extract_clean_semver_tag(raw_tag)
                if clean_tag:
                    v_t = _format_version_tag(clean_tag)
                    msg = (
                        f"GitHub son sürümü doğrulandı: {v_t}"
                        if is_tr
                        else f"Verified latest GitHub release: {v_t}"
                    )
                    return True, v_t, msg, tag_url
                if not web_ok:
                    err_lbl = "GitHub bağlantı hatası." if is_tr else "GitHub connection error."
                    return False, "", err_lbl, tool.repo_url
            return True, tool.version, ("GitHub kaynağı güncel." if is_tr else "GitHub source verified."), tool.repo_url

        return True, tool.version, ("Sürüm kontrolü tamamlandı." if is_tr else "Version check complete."), tool.name
    except FileNotFoundError as fnf_exc:
        missing_bin = str(fnf_exc.filename or fnf_exc)
        msg = (
            f"Gerekli araç bulunamadı ({missing_bin}). Git, uv veya Node.js kurulu olduğundan emin olun."
            if is_tr
            else f"Required executable not found ({missing_bin}). Ensure Git, uv, or Node.js is installed."
        )
        return False, "", msg, traceback.format_exc()
    except Exception as exc:
        return False, "", (f"Beklenmeyen güncelleme hatası: {exc}" if is_tr else f"Unexpected update error: {exc}"), traceback.format_exc()


def _extract_npm_package_spec(tool: ToolSpec) -> str:
    if tool.mcp_command == "npx" and tool.mcp_args:
        for arg in tool.mcp_args:
            if not arg.startswith("-"):
                return arg
    tokens = tool.install_cmd.strip().split()
    skip = {"npx", "npm", "npm.cmd", "install", "i", "-g", "-y", "--yes"}
    for tok in tokens:
        if tok in skip or tok.startswith("-"):
            continue
        return tok
    return ""


def _strip_npm_dist_tag(pkg_spec: str) -> str:
    if pkg_spec.startswith("@"):
        slash_idx = pkg_spec.find("/")
        if slash_idx > 0 and "@" in pkg_spec[slash_idx + 1 :]:
            return pkg_spec[: pkg_spec.rfind("@")]
        return pkg_spec
    if "@" in pkg_spec:
        return pkg_spec.split("@", 1)[0]
    return pkg_spec


def install_library_tool(
    tool: ToolSpec,
    active_skills: set[str],
    lang: str = "en",
    upgrade_to_latest: bool = False,
) -> tuple[bool, str, str, str]:
    """Download and install (or upgrade when ``upgrade_to_latest=True``) a library tool onto the user's PC.

    Returns (ok, installed_version_tag, short_summary, raw_log_detail). Never mutates ``tool``.
    """
    is_tr = lang == "tr"
    ua = _user_agent()
    try:
        if (
            tool.id in ("blender_skills", "caveman")
            or tool.id in UV_TOOL_MAP
            or tool.id in NPM_PACKAGE_MAP
        ):
            return update_single_tool(tool, active_skills, install_if_missing=True, lang=lang)

        cmd_text = tool.install_cmd.strip()

        # 0. Built-in Dart / Flutter SDK MCP server (`dart mcp-server`)
        if tool.mcp_command == "dart":
            return update_single_tool(tool, active_skills, install_if_missing=True, lang=lang)

        # 1. Node / npm / npx MCP packages
        if tool.mcp_command == "npx" or cmd_text.startswith(("npx ", "npm ")):
            pkg_spec = _extract_npm_package_spec(tool)
            if not pkg_spec:
                return (
                    False,
                    "",
                    "Geçerli bir npm paket adı bulunamadı." if is_tr else "Could not determine npm package name.",
                    cmd_text,
                )
            npm_exe = resolve_executable_no_cwd("npm")
            if not npm_exe:
                return (
                    False,
                    "",
                    "Node.js / npm bulunamadı. Lütfen Node.js kurun."
                    if is_tr
                    else "Node.js / npm not found on PATH. Please install Node.js.",
                    cmd_text,
                )
            base_pkg = _strip_npm_dist_tag(pkg_spec)
            resolved_latest = ""
            if upgrade_to_latest and base_pkg:
                try:
                    enc = base_pkg.replace("/", "%2F")
                    req = urllib.request.Request(f"https://registry.npmjs.org/{enc}/latest", headers={"User-Agent": ua})
                    with urllib.request.urlopen(req, timeout=6) as resp:
                        resolved_latest = str(json.loads(resp.read().decode("utf-8")).get("version", "") or "").strip()
                except Exception:
                    resolved_latest = tool.latest_version.strip().lstrip("vV")
                if resolved_latest:
                    pkg_spec = f"{base_pkg}@{resolved_latest}"

            purge_npx_package_cache(base_pkg)
            cmd = [npm_exe, "install", "-g", "--ignore-scripts", "--no-fund", "--no-audit", pkg_spec]
            proc = _run_isolated_cmd(cmd, timeout=120)
            raw = _fmt_cmd_raw(cmd, proc, is_tr)
            if proc.returncode != 0 and "EEXIST" in (proc.stderr + "\n" + proc.stdout):
                cache_cmd = [npm_exe, "cache", "add", pkg_spec]
                proc2 = _run_isolated_cmd(cache_cmd, timeout=120)
                raw = raw + "\n\n" + _fmt_cmd_raw(cache_cmd, proc2, is_tr)
                proc = proc2

            if proc.returncode != 0:
                first_err = (proc.stderr.strip() or proc.stdout.strip() or "npm install error").splitlines()[0]
                return False, "", f"npm ({pkg_spec}): {first_err}", raw

            purge_npx_package_cache(base_pkg)

            ver_tag = f"v{resolved_latest}" if resolved_latest else tool.version
            if not resolved_latest:
                try:
                    enc = base_pkg.replace("/", "%2F")
                    req = urllib.request.Request(f"https://registry.npmjs.org/{enc}/latest", headers={"User-Agent": ua})
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        v_str = json.loads(resp.read().decode("utf-8")).get("version", "")
                        if v_str:
                            ver_tag = f"v{v_str}"
                except Exception:
                    pass
            msg = (
                f"npm paketi indirildi ve kuruldu: {base_pkg}"
                if is_tr
                else f"Downloaded and installed npm package: {base_pkg}"
            )
            return True, ver_tag, msg, raw

        # 2. Python / uv / uvx MCP packages
        if tool.mcp_command == "uvx" or cmd_text.startswith(("uvx ", "uv ")):
            uv_exe = resolve_executable_no_cwd("uv")
            if not uv_exe:
                return (
                    False,
                    "",
                    "uv paket yöneticisi bulunamadı. Lütfen uv kurun."
                    if is_tr
                    else "uv package manager not found on PATH. Please install uv.",
                    cmd_text,
                )
            args_src = list(tool.mcp_args) if tool.mcp_command == "uvx" and tool.mcp_args else cmd_text.split()[1:]
            from_spec = ""
            pkg_spec = ""
            idx = 0
            while idx < len(args_src):
                tok = args_src[idx]
                if tok == "--from" and idx + 1 < len(args_src):
                    from_spec = args_src[idx + 1]
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                pkg_spec = tok
                break

            if not pkg_spec:
                return (
                    False,
                    "",
                    "Geçerli bir uv paket adı bulunamadı." if is_tr else "Could not determine uv package name.",
                    cmd_text,
                )

            clean_pkg = re.split(r"==|@", pkg_spec, maxsplit=1)[0] if not pkg_spec.startswith("@") else pkg_spec.removesuffix("@latest")
            resolved_pypi = ""
            if upgrade_to_latest and not from_spec:
                try:
                    req = urllib.request.Request(f"https://pypi.org/pypi/{clean_pkg}/json", headers={"User-Agent": ua})
                    with urllib.request.urlopen(req, timeout=6) as resp:
                        resolved_pypi = str(json.loads(resp.read().decode("utf-8")).get("info", {}).get("version", "") or "").strip()
                except Exception:
                    resolved_pypi = tool.latest_version.strip().lstrip("vV")
                if resolved_pypi:
                    pkg_spec = f"{clean_pkg}=={resolved_pypi}"

            if from_spec:
                extra_flags = ["--upgrade", "--reinstall"] if upgrade_to_latest else ["--upgrade"]
                cmd = [uv_exe, "tool", "install", *extra_flags, "--from", from_spec, clean_pkg]
            else:
                cmd = [uv_exe, "tool", "install", "--upgrade", pkg_spec.removesuffix("@latest")]

            proc = _run_isolated_cmd(cmd, timeout=120)
            combined = (proc.stdout + "\n" + proc.stderr).strip()
            raw = _fmt_cmd_raw(cmd, proc, is_tr)

            if proc.returncode != 0 and "no executables are provided" in combined.lower():
                warm_cmd = [uv_exe, "tool", "run", pkg_spec, "--help"]
                proc2 = _run_isolated_cmd(warm_cmd, timeout=60)
                raw = raw + "\n\n" + _fmt_cmd_raw(warm_cmd, proc2, is_tr)
                if proc2.returncode == 0:
                    proc = proc2

            if proc.returncode == 0 or "already installed" in combined.lower() or "nothing to upgrade" in combined.lower():
                ver_tag = tool.version
                if not from_spec:
                    try:
                        req = urllib.request.Request(f"https://pypi.org/pypi/{clean_pkg}/json", headers={"User-Agent": ua})
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            v_str = json.loads(resp.read().decode("utf-8")).get("info", {}).get("version", "")
                            if v_str:
                                ver_tag = f"v{v_str}"
                    except Exception:
                        pass
                msg = (
                    f"uv aracı indirildi ve kuruldu: {clean_pkg}"
                    if is_tr
                    else f"Downloaded and installed uv tool: {clean_pkg}"
                )
                return True, ver_tag, msg, raw

            first_err = (proc.stderr.strip() or proc.stdout.strip() or "uv tool install error").splitlines()[0]
            return False, "", f"uv ({clean_pkg}): {first_err}", raw

        # 3. Git repository skill packs / rules
        if cmd_text.startswith("git clone ") and tool.repo_url:
            git_exe = resolve_executable_no_cwd("git")
            if not git_exe:
                return (
                    False,
                    "",
                    "Git bulunamadı. Lütfen Git kurun." if is_tr else "Git executable not found on PATH.",
                    cmd_text,
                )
            dest_dir = pathlib.Path.home() / ".agents" / "skills" / tool.id
            disabled_dir = pathlib.Path.home() / ".agents" / "skills_disabled" / tool.id
            dest_dir.parent.mkdir(parents=True, exist_ok=True)
            if not dest_dir.exists() and disabled_dir.is_dir():
                shutil.move(str(disabled_dir), str(dest_dir))
            elif disabled_dir.exists():
                _force_rmtree(disabled_dir)
            if (dest_dir / ".git").is_dir():
                cmd = [git_exe, "-C", str(dest_dir), "pull", "--ff-only"]
            else:
                if dest_dir.exists():
                    _force_rmtree(dest_dir)
                cmd = [git_exe, "clone", "--depth", "1", tool.repo_url, str(dest_dir)]
            proc = _run_isolated_cmd(cmd, timeout=90)
            raw = _fmt_cmd_raw(cmd, proc, is_tr)
            if proc.returncode != 0:
                first_err = (proc.stderr.strip() or proc.stdout.strip() or "git clone error").splitlines()[0]
                return False, "", f"git: {first_err}", raw

            if tool.id == "earshot_skills" and (dest_dir / "pyproject.toml").is_file():
                uv_exe = resolve_executable_no_cwd("uv")
                if not uv_exe:
                    return (
                        False,
                        "",
                        "Earshot CLI kurulumu için uv paket yöneticisi gerekli. Lütfen Kurulum Sihirbazından uv kurun."
                        if is_tr
                        else "uv package manager is required to install the Earshot CLI. Please install uv from Setup Wizard.",
                        raw,
                    )
                uv_cmd = [uv_exe, "tool", "install", "--upgrade", "--reinstall", str(dest_dir)]
                uv_proc = _run_isolated_cmd(uv_cmd, timeout=240)
                raw = raw + "\n\n" + _fmt_cmd_raw(uv_cmd, uv_proc, is_tr)
                if uv_proc.returncode != 0:
                    err_u = (uv_proc.stderr.strip() or uv_proc.stdout.strip() or "uv tool install error").splitlines()[0]
                    return False, "", f"earshot CLI (uv): {err_u}", raw
                msg = (
                    f"Earshot skill paketi + CLI kuruldu: {dest_dir}"
                    if is_tr
                    else f"Installed Earshot skill pack + CLI: {dest_dir}"
                )
                return True, (tool.latest_version or tool.version), msg, raw

            msg = f"Git deposu kuruldu: {dest_dir}" if is_tr else f"Cloned repository to {dest_dir}"
            return True, (tool.latest_version or tool.version), msg, raw

        return update_single_tool(tool, active_skills, install_if_missing=True, lang=lang)
    except subprocess.TimeoutExpired:
        msg = "İndirme zaman aşımına uğradı (120 sn)." if is_tr else "Download timed out (120s)."
        return False, "", msg, traceback.format_exc()
    except Exception as exc:
        msg = f"Kurulum hatası: {exc}" if is_tr else f"Installation error: {exc}"
        return False, "", msg, traceback.format_exc()


def sync_pinned_version_on_tool(tool: ToolSpec, new_ver: str) -> None:
    """Update or pin @X.Y.Z / ==X.Y.Z version specifiers in tool.mcp_args and tool.install_cmd."""
    clean_v = (new_ver or "").strip().lstrip("vV")
    if not clean_v:
        return
    if tool.mcp_command == "npx" and tool.mcp_args:
        updated_args: list[str] = []
        changed_from_to: tuple[str, str] | None = None
        for a in tool.mcp_args:
            if not a.startswith("-") and changed_from_to is None and a != "mcp":
                base = _strip_npm_dist_tag(a)
                if base:
                    new_spec = f"{base}@{clean_v}"
                    changed_from_to = (a, new_spec)
                    updated_args.append(new_spec)
                    continue
            updated_args.append(a)
        tool.mcp_args = updated_args
        if changed_from_to and changed_from_to[0] in tool.install_cmd:
            tool.install_cmd = tool.install_cmd.replace(changed_from_to[0], changed_from_to[1], 1)
    elif tool.mcp_command == "uvx" and tool.mcp_args:
        updated_uv: list[str] = []
        changed_uv: tuple[str, str] | None = None
        skip_next = False
        for a in tool.mcp_args:
            if skip_next:
                skip_next = False
                updated_uv.append(a)
                continue
            if a == "--from":
                skip_next = True
                updated_uv.append(a)
                continue
            if not a.startswith("-") and not a.startswith("git+") and changed_uv is None:
                # Do not pin binary entrypoint when `--from git+...` was used earlier
                if "--from" in tool.mcp_args:
                    updated_uv.append(a)
                    continue
                base = a.split("==", 1)[0]
                if tool.id == "blender_mcp" and base == "blender-mcp":
                    base = "mcp-for-blender"
                new_spec = f"{base}=={clean_v}"
                changed_uv = (a, new_spec)
                updated_uv.append(new_spec)
                continue
            updated_uv.append(a)
        tool.mcp_args = updated_uv
        if changed_uv and changed_uv[0] in tool.install_cmd:
            tool.install_cmd = tool.install_cmd.replace(changed_uv[0], changed_uv[1], 1)


def can_uninstall_tool_from_disk(tool: ToolSpec) -> bool:
    """Return True when AIconomy can cleanly uninstall this tool's package/files from disk."""
    if tool.id in ("unity_pipeline", "trellis"):
        return False
    if tool.id in ("blender_skills", "caveman") or tool.id in UV_TOOL_MAP or tool.id in NPM_PACKAGE_MAP:
        return True
    cmd_text = (tool.install_cmd or "").strip()
    if tool.mcp_command in ("npx", "uvx") or cmd_text.startswith(("npx ", "npm ", "uvx ", "uv ", "git clone ")):
        return True
    return False


def _uninstall_uv_tool_or_fallback(pkg: str, is_tr: bool) -> tuple[bool, str, str]:
    """Uninstall a uv-managed tool via `uv tool uninstall`, or cleanly purge disk artifacts if `uv` is missing."""
    uv_exe = resolve_executable_no_cwd("uv")
    if uv_exe and pathlib.Path(uv_exe).is_file():
        cmd = [uv_exe, "tool", "uninstall", pkg]
        proc = _run_isolated_cmd(cmd, timeout=60)
        raw = _fmt_cmd_raw(cmd, proc, is_tr)
        comb = (proc.stdout + "\n" + proc.stderr).lower()
        if proc.returncode == 0 or "is not installed" in comb or "nothing to uninstall" in comb:
            msg = f"uv aracı bilgisayardan kaldırıldı: {pkg}" if is_tr else f"Uninstalled uv tool: {pkg}"
            return True, msg, raw
        err_line = (proc.stderr.strip() or proc.stdout.strip() or "uv uninstall error").splitlines()[0]
        return False, f"uv ({pkg}): {err_line}", raw

    # Fallback when uv.exe is not installed/removed from PC: clean any uv tool folder + receipt shims directly
    removed: list[str] = []
    uv_tool_roots = [
        pathlib.Path(os.environ.get("APPDATA", "")) / "uv" / "tools" if os.environ.get("APPDATA") else None,
        pathlib.Path.home() / ".local" / "share" / "uv" / "tools",
    ]
    local_bin = pathlib.Path.home() / ".local" / "bin"
    norm_pkg = pkg.strip().lower().replace("_", "-")
    for root in uv_tool_roots:
        if root is None or not root.is_dir():
            continue
        for cand in (root / pkg, root / norm_pkg):
            if not cand.is_dir():
                continue
            receipt = cand / "uv-receipt.toml"
            if receipt.is_file():
                try:
                    txt = receipt.read_text(encoding="utf-8", errors="ignore")
                    for m in re.finditer(r'name\s*=\s*"([^"]+)"', txt):
                        ep = m.group(1).strip()
                        for ext in (".exe", ".cmd", ""):
                            bpath = local_bin / f"{ep}{ext}"
                            if bpath.is_file():
                                bpath.unlink(missing_ok=True)
                                removed.append(str(bpath))
                except Exception:
                    pass
            _force_rmtree(cand)
            removed.append(str(cand))

    for ext in (".exe", ".cmd", ""):
        direct_bin = local_bin / f"{pkg}{ext}"
        if direct_bin.is_file():
            direct_bin.unlink(missing_ok=True)
            removed.append(str(direct_bin))

    if removed:
        msg = (
            f"uv bulunamadı; diskteki paket dosyaları temizlendi ({pkg})."
            if is_tr
            else f"uv not found; removed local package files directly ({pkg})."
        )
        return True, msg, "\n".join(removed)

    msg = (
        f"uv kurulu değil ve diskte {pkg} paketi bulunamadı; kayıt temizlendi."
        if is_tr
        else f"uv is not installed and no local files were found for {pkg}; state cleared."
    )
    return True, msg, pkg


def uninstall_library_tool(
    tool: ToolSpec,
    lang: str = "en",
    projects_map: dict[str, str] | None = None,
) -> tuple[bool, str, str]:
    """Remove an installed plugin package or skill directory from the user's PC.

    Returns (ok, short_summary, raw_log_detail). Never mutates ``tool``.
    """
    is_tr = lang == "tr"
    try:
        if tool.id == "blender_skills":
            target_root = pathlib.Path.home() / ".gemini" / "config" / "plugins" / "blender-skills"
            if target_root.exists():
                _force_rmtree(target_root)
            sync_blender_skills_on_disk(
                set(),
                False,
                lang=lang,
                runtime_active=False,
                projects_map=projects_map,
            )
            msg = "Blender Skills diskten kaldırıldı." if is_tr else "Uninstalled Blender Skills from disk."
            return True, msg, str(target_root)

        if tool.id == "caveman":
            for sub in ("skills", "skills_disabled"):
                p = pathlib.Path.home() / ".agents" / sub / "caveman"
                if p.exists():
                    _force_rmtree(p)
            sync_caveman_on_disk(tool, lang=lang, runtime_active=False, projects_map=projects_map)
            msg = "Caveman kuralı diskten kaldırıldı." if is_tr else "Uninstalled Caveman rule from disk."
            return True, msg, str(pathlib.Path.home() / ".agents")

        if tool.id in UV_TOOL_MAP:
            return _uninstall_uv_tool_or_fallback(UV_TOOL_MAP[tool.id], is_tr)

        cmd_text = (tool.install_cmd or "").strip()
        if tool.id in NPM_PACKAGE_MAP or tool.mcp_command == "npx" or cmd_text.startswith(("npx ", "npm ")):
            pkg_raw = NPM_PACKAGE_MAP.get(tool.id) or _extract_npm_package_spec(tool)
            base_pkg = _strip_npm_dist_tag(pkg_raw)
            if not base_pkg:
                return False, ("npm paket adı bulunamadı." if is_tr else "Could not determine npm package."), cmd_text
            purged_npx = purge_npx_package_cache(base_pkg)
            npm_exe = resolve_executable_no_cwd("npm")
            if not npm_exe or not pathlib.Path(npm_exe).is_file():
                if purged_npx > 0:
                    msg = f"npx önbelleği temizlendi: {base_pkg}" if is_tr else f"Purged npx cache: {base_pkg}"
                    return True, msg, base_pkg
                return False, ("npm bulunamadı." if is_tr else "npm not found on PATH."), base_pkg
            cmd = [npm_exe, "uninstall", "-g", base_pkg]
            proc = _run_isolated_cmd(cmd, timeout=90)
            raw = _fmt_cmd_raw(cmd, proc, is_tr)
            if proc.returncode == 0:
                msg = f"npm paketi bilgisayardan kaldırıldı: {base_pkg}" if is_tr else f"Uninstalled npm package: {base_pkg}"
                return True, msg, raw
            err_line = (proc.stderr.strip() or proc.stdout.strip() or "npm uninstall error").splitlines()[0]
            return False, f"npm ({base_pkg}): {err_line}", raw

        if tool.mcp_command == "uvx" or cmd_text.startswith(("uvx ", "uv ")):
            args_src = list(tool.mcp_args) if tool.mcp_command == "uvx" and tool.mcp_args else cmd_text.split()[1:]
            pkg_spec = ""
            idx = 0
            while idx < len(args_src):
                tok = args_src[idx]
                if tok == "--from" and idx + 1 < len(args_src):
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                pkg_spec = tok
                break
            clean_pkg = re.split(r"==|@", pkg_spec, maxsplit=1)[0]
            if not clean_pkg:
                return False, ("uv paket adı bulunamadı." if is_tr else "Could not determine uv package."), cmd_text
            return _uninstall_uv_tool_or_fallback(clean_pkg, is_tr)

        if cmd_text.startswith("git clone ") or (not tool.mcp_server_key and tool.kind in ("skill_pack", "rule")):
            agents_root = pathlib.Path.home() / ".agents"
            for sub in ("skills", "skills_disabled"):
                p = agents_root / sub / tool.id
                if p.exists():
                    _force_rmtree(p)
            sync_custom_skill_tools_on_disk(
                [tool],
                lang=lang,
                runtime_active=False,
                projects_map=projects_map,
            )
            dest_dir = agents_root / "skills" / tool.id
            if tool.id == "earshot_skills":
                _uninstall_uv_tool_or_fallback("earshot", is_tr)
            msg = f"Skill klasörü silindi: {dest_dir}" if is_tr else f"Removed skill folder: {dest_dir}"
            return True, msg, str(dest_dir)

        msg = "Panelden çıkarıldı." if is_tr else "Removed from workspace."
        return True, msg, cmd_text
    except Exception as exc:
        msg = f"Kaldırma hatası: {exc}" if is_tr else f"Uninstall error: {exc}"
        return False, msg, traceback.format_exc()
