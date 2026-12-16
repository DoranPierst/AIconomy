"""Zero-Qt RAM secret bridge (`aiconomy-bridge.exe` / `AIconomy --mcp-exec <tool_id>`) for zero-plaintext configs."""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

from .security import (
    NTFS_RACY_WINDOW_NS,
    build_isolated_child_env,
    is_racy_stat_ns,
    ntfs_meta_sig,
    resolve_executable_no_cwd,
    split_postgres_uri_secret,
    without_pyinstaller_dll_dir,
)
from .storage import VAULT_FILENAME, WindowsDpapiVault

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
BRIDGE_MANIFEST_FILENAME = "aiconomy-bridge-specs.json"
BRIDGE_EXE_NAME = "aiconomy-bridge.exe"
_BridgeFileSig = tuple[int, int, int, int, int, int]
_BRIDGE_CACHE_LOCK = threading.Lock()
_BRIDGE_VERIFIED_SIGS: dict[str, tuple[str, _BridgeFileSig]] = {}
_PEER_HASH_CACHE: dict[str, tuple[_BridgeFileSig, str]] = {}
_ACTIVE_JOB_HANDLE: int = 0


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _ensure_kill_on_close_job() -> int:
    """Create (and attach self to) a Win32 Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""
    global _ACTIVE_JOB_HANDLE
    if os.name != "nt":
        return 0
    if _ACTIVE_JOB_HANDLE:
        return _ACTIVE_JOB_HANDLE
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.GetCurrentProcess.argtypes = []
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        h_job = k32.CreateJobObjectW(None, None)
        if not h_job:
            return 0
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = k32.SetInformationJobObject(
            wintypes.HANDLE(h_job),
            9,  # JobObjectExtendedLimitInformation
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            k32.CloseHandle(wintypes.HANDLE(h_job))
            return 0
        _ACTIVE_JOB_HANDLE = int(h_job)
        # Attach bridge process before spawn so children are born inside the Job Object
        k32.AssignProcessToJobObject(wintypes.HANDLE(_ACTIVE_JOB_HANDLE), k32.GetCurrentProcess())
    except Exception:
        pass
    return _ACTIVE_JOB_HANDLE


def _attach_kill_on_close_job(proc: subprocess.Popen[Any]) -> None:
    """Bind ``proc`` to a Win32 Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE so orphans cannot survive."""
    if os.name != "nt":
        return
    try:
        h_job = _ensure_kill_on_close_job()
        if not h_job:
            return
        proc_handle = int(getattr(proc, "_handle", 0) or 0)
        if proc_handle:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.AssignProcessToJobObject.restype = wintypes.BOOL
            k32.AssignProcessToJobObject(wintypes.HANDLE(h_job), wintypes.HANDLE(proc_handle))
    except Exception:
        pass


def _default_data_dir() -> pathlib.Path:
    if getattr(sys, "frozen", False):
        root = pathlib.Path(sys.executable).resolve().parent
    else:
        root = pathlib.Path(__file__).resolve().parent.parent
    if (root / "portable.txt").is_file():
        return root / "data"
    base = os.environ.get("LOCALAPPDATA") or str(pathlib.Path.home() / "AppData" / "Local")
    return pathlib.Path(base) / "AIconomy" / "data"


def _bundled_bridge_exe() -> pathlib.Path | None:
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            cand = pathlib.Path(meipass) / "assets" / BRIDGE_EXE_NAME
            if cand.is_file():
                return cand
        sib = pathlib.Path(sys.executable).resolve().parent / "assets" / BRIDGE_EXE_NAME
        if sib.is_file():
            return sib
    cand_dev = pathlib.Path(__file__).resolve().parent.parent / "assets" / BRIDGE_EXE_NAME
    return cand_dev if cand_dev.is_file() else None


def _bridge_cs_source() -> pathlib.Path | None:
    cand = pathlib.Path(__file__).resolve().parent / "bridge_host.cs"
    return cand if cand.is_file() else None


def _find_csc_compiler() -> pathlib.Path | None:
    windir = pathlib.Path(os.environ.get("WINDIR", r"C:\Windows"))
    for sub in ("Framework64", "Framework"):
        cand = windir / "Microsoft.NET" / sub / "v4.0.30319" / "csc.exe"
        if cand.is_file():
            return cand
    return None


def _bridge_file_sig(path: pathlib.Path) -> _BridgeFileSig | None:
    try:
        st = path.stat()
    except OSError:
        return None
    change_ns, usn = ntfs_meta_sig(path, include_usn=True)
    return (st.st_mtime_ns, st.st_ctime_ns, change_ns, usn, st.st_size, st.st_ino)


def _hash_file_sha256_cached(path: pathlib.Path) -> str:
    try:
        resolved = path.resolve()
        sig = _bridge_file_sig(resolved)
        if sig is None:
            return ""
        key = str(resolved)
        racy = is_racy_stat_ns(time.time_ns(), sig[0], sig[1], sig[2], NTFS_RACY_WINDOW_NS)
        if not racy:
            with _BRIDGE_CACHE_LOCK:
                cached = _PEER_HASH_CACHE.get(key)
                if cached is not None and cached[0] == sig:
                    return cached[1]
        digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
        sig_after = _bridge_file_sig(resolved) if not racy else None
        can_cache = bool(
            not racy
            and sig_after == sig
            and not is_racy_stat_ns(time.time_ns(), sig[0], sig[1], sig[2], NTFS_RACY_WINDOW_NS)
        )
        with _BRIDGE_CACHE_LOCK:
            if can_cache:
                _PEER_HASH_CACHE[key] = (sig, digest)
            else:
                _PEER_HASH_CACHE.pop(key, None)
        return digest
    except OSError:
        return ""


def verify_bridge_binary_hash(exe_path: pathlib.Path, data_dir: pathlib.Path) -> bool:
    """Verify that ``exe_path`` is the authentic, untampered ``<data_dir>/bin/aiconomy-bridge.exe``."""
    try:
        expected_exe = (data_dir / "bin" / BRIDGE_EXE_NAME).resolve()
        if exe_path.resolve() != expected_exe or not expected_exe.is_file():
            return False
        actual_sha = _hash_file_sha256_cached(expected_exe)
        if not actual_sha:
            return False
        sha_file = data_dir / "bin" / "aiconomy-bridge.sha256"
        if sha_file.is_file():
            raw = sha_file.read_text(encoding="utf-8").strip()
            if "|exe_sha256:" in raw:
                recorded_sha = raw.split("|exe_sha256:", 1)[1].strip()
                return bool(recorded_sha and recorded_sha == actual_sha)
        bundled = _bundled_bridge_exe()
        if bundled is not None and bundled.is_file():
            return _hash_file_sha256_cached(bundled) == actual_sha
    except OSError:
        return False
    return False


def _replace_exe_safely(src_or_tmp: pathlib.Path, dst_exe: pathlib.Path) -> bool:
    """Replace ``dst_exe`` safely, retrying across transient Windows Defender scan locks and NTFS image locks."""
    old_exe = dst_exe.with_suffix(".exe.old")
    try:
        old_exe.unlink(missing_ok=True)
    except OSError:
        pass
    for attempt in range(8):
        try:
            os.replace(src_or_tmp, dst_exe)
            return True
        except OSError:
            try:
                if dst_exe.is_file():
                    os.replace(dst_exe, old_exe)
                os.replace(src_or_tmp, dst_exe)
                return True
            except OSError:
                time.sleep(0.06 * (attempt + 1))
    try:
        if not dst_exe.is_file() and src_or_tmp.is_file():
            shutil.copy2(src_or_tmp, dst_exe)
    except OSError:
        pass
    try:
        src_or_tmp.unlink(missing_ok=True)
    except OSError:
        pass
    return dst_exe.is_file()


def ensure_fast_bridge_binary(data_dir: pathlib.Path | None = None) -> pathlib.Path | None:
    """Materialize the native ``aiconomy-bridge.exe`` into ``<data_dir>/bin`` (<85ms launch, zero _MEI temp)."""
    if os.name != "nt":
        return None
    ddir = data_dir or _default_data_dir()
    bin_dir = ddir / "bin"
    dst_exe = bin_dir / BRIDGE_EXE_NAME
    sha_file = bin_dir / "aiconomy-bridge.sha256"

    old_exe = dst_exe.with_suffix(".exe.old")
    if old_exe.is_file():
        try:
            old_exe.unlink()
        except OSError:
            pass

    cs_src = _bridge_cs_source()
    bundled = _bundled_bridge_exe()
    if cs_src is not None:
        desired_sig = "cs:" + hashlib.sha256(cs_src.read_bytes()).hexdigest()
    elif bundled is not None:
        desired_sig = "exe:" + hashlib.sha256(bundled.read_bytes()).hexdigest()
    else:
        return dst_exe if dst_exe.is_file() else None

    dst_key = str(dst_exe.resolve())
    if dst_exe.is_file():
        sig = _bridge_file_sig(dst_exe)
        if sig is not None and not is_racy_stat_ns(time.time_ns(), sig[0], sig[1], sig[2], NTFS_RACY_WINDOW_NS):
            with _BRIDGE_CACHE_LOCK:
                if _BRIDGE_VERIFIED_SIGS.get(dst_key) == (desired_sig, sig):
                    return dst_exe

    needs_rebuild = True
    if sha_file.is_file() and dst_exe.is_file():
        try:
            raw_sig = sha_file.read_text(encoding="utf-8").strip()
            if "|exe_sha256:" in raw_sig:
                src_part, exe_part = raw_sig.split("|exe_sha256:", 1)
                actual_exe_sha = _hash_file_sha256_cached(dst_exe)
                if src_part == desired_sig and actual_exe_sha and exe_part.strip() == actual_exe_sha:
                    needs_rebuild = False
        except OSError:
            needs_rebuild = True

    if needs_rebuild:
        bin_dir.mkdir(parents=True, exist_ok=True)
        tmp_exe = bin_dir / f"aiconomy-bridge-stage-{os.getpid()}-{threading.get_ident()}.exe"
        built_ok = False
        if bundled is not None and bundled.is_file() and (
            cs_src is None
            or getattr(sys, "frozen", False)
            or bundled.stat().st_mtime > cs_src.stat().st_mtime
        ):
            shutil.copy2(bundled, tmp_exe)
            built_ok = tmp_exe.is_file()
        elif cs_src is not None:
            csc = _find_csc_compiler()
            if csc is not None:
                try:
                    csc_args = [
                        str(csc),
                        "/nologo",
                        "/optimize+",
                        "/target:exe",
                        "/r:System.Web.Extensions.dll",
                        f"/out:{tmp_exe}",
                        str(cs_src),
                    ]
                    with without_pyinstaller_dll_dir():
                        proc = subprocess.run(
                            csc_args,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=30,
                            env=build_isolated_child_env({}),
                            creationflags=NO_WINDOW,
                            close_fds=True,
                        )
                    built_ok = proc.returncode == 0 and tmp_exe.is_file()
                except Exception:
                    built_ok = False
            if not built_ok and bundled is not None and bundled.is_file():
                shutil.copy2(bundled, tmp_exe)
                built_ok = tmp_exe.is_file()

        if built_ok and _replace_exe_safely(tmp_exe, dst_exe):
            try:
                with _BRIDGE_CACHE_LOCK:
                    _PEER_HASH_CACHE.pop(dst_key, None)
                    _BRIDGE_VERIFIED_SIGS.pop(dst_key, None)
                exe_sha = _hash_file_sha256_cached(dst_exe)
                if exe_sha:
                    sha_file.write_text(f"{desired_sig}|exe_sha256:{exe_sha}\n", encoding="utf-8")
            except OSError:
                pass

    if not dst_exe.is_file():
        return None

    for attempt in range(2):
        try:
            with without_pyinstaller_dll_dir():
                ping = subprocess.run(
                    [str(dst_exe), "--ping"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=8,
                    env=build_isolated_child_env({}),
                    creationflags=NO_WINDOW,
                    close_fds=True,
                )
            if ping.returncode == 0 and "AICONOMY_BRIDGE_OK" in ping.stdout:
                sig = _bridge_file_sig(dst_exe)
                with _BRIDGE_CACHE_LOCK:
                    if sig is not None and not is_racy_stat_ns(
                        time.time_ns(), sig[0], sig[1], sig[2], NTFS_RACY_WINDOW_NS
                    ):
                        _BRIDGE_VERIFIED_SIGS[dst_key] = (desired_sig, sig)
                    else:
                        _BRIDGE_VERIFIED_SIGS.pop(dst_key, None)
                return dst_exe
        except Exception:
            if attempt == 0:
                time.sleep(0.25)
    return None


def _pipe_device_path() -> str:
    custom = (os.environ.get("AICONOMY_PIPE_NAME") or "").strip()
    if custom:
        return rf"\\.\pipe\{custom}"
    suffix = (os.environ.get("USERNAME") or "user").replace(" ", "_")
    return rf"\\.\pipe\AIconomy.SingleInstance.{suffix}"


def _request_launch_from_running_gui(
    tool_id: str,
    data_dir: pathlib.Path,
) -> tuple[dict[str, Any] | None, bool, bool]:
    """Request authoritative RAM ``(cmd, args, env)`` launch spec from the unlocked AIconomy GUI.

    Returns ``(spec_dict, is_locked, is_denied)``.
    """
    pipe_path = _pipe_device_path()
    dir_b64 = base64.b64encode(str(data_dir.resolve()).encode("utf-8")).decode("ascii")
    try:
        with open(pipe_path, "r+b", buffering=0) as pipe:
            pipe.write(f"resolve_launch:{tool_id}|{dir_b64}\n".encode("ascii"))
            chunks: list[bytes] = []
            total_read = 0
            while total_read < 524288:
                try:
                    chunk = pipe.read(16384)
                except OSError:
                    if chunks:
                        break
                    raise
                if not chunk:
                    break
                chunks.append(chunk)
                total_read += len(chunk)
                if b"\n" in chunk:
                    break
            resp = b"".join(chunks)
            txt = resp.decode("ascii", errors="ignore").strip()
            if txt == "LOCKED":
                return None, True, False
            if txt == "DENIED" or not txt:
                return None, False, True
            if txt.startswith("LAUNCH:"):
                b64_part = txt.split(":", 1)[1].strip()
                raw_json = base64.b64decode(b64_part.encode("ascii")).decode("utf-8")
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    return parsed, False, False
    except OSError:
        return None, True, False
    except Exception:
        return None, False, True
    return None, False, True


def _write_err(msg: str) -> None:
    stream = getattr(sys, "stderr", None)
    if stream is not None:
        try:
            stream.write(msg)
            stream.flush()
        except Exception:
            pass


def _valid_stdio_stream(stream: object) -> object:
    """Return a valid inheritable stream/fd for subprocess.Popen even under PyInstaller --windowed."""
    if stream is not None:
        try:
            fd = stream.fileno()  # type: ignore[attr-defined]
            if isinstance(fd, int) and fd >= 0:
                return stream
        except Exception:
            pass
    return subprocess.DEVNULL


def _resolve_executable(cmd: str) -> str:
    return resolve_executable_no_cwd(cmd)


def _unwrap_node_batch(exe_path: str, cmd_args: list[str]) -> tuple[str, list[str]]:
    if os.name != "nt":
        return exe_path, cmd_args
    p = pathlib.Path(exe_path)
    low = p.name.lower()
    if low not in ("npx.cmd", "npm.cmd"):
        return exe_path, cmd_args
    js_name = "npx-cli.js" if low == "npx.cmd" else "npm-cli.js"
    for cand_node, cand_js in (
        (p.parent / "node.exe", p.parent / "node_modules" / "npm" / "bin" / js_name),
        (
            p.parent.parent / "apps" / "nodejs-lts" / "current" / "node.exe",
            p.parent.parent / "apps" / "nodejs-lts" / "current" / "node_modules" / "npm" / "bin" / js_name,
        ),
        (
            p.parent.parent / "apps" / "nodejs" / "current" / "node.exe",
            p.parent.parent / "apps" / "nodejs" / "current" / "node_modules" / "npm" / "bin" / js_name,
        ),
    ):
        if cand_node.is_file() and cand_js.is_file():
            return str(cand_node), [str(cand_js), *cmd_args]
    return exe_path, cmd_args


def _prep_batch_env_value(arg: str) -> str:
    if "\r" in arg or "\n" in arg or "\0" in arg:
        raise ValueError("Batch CLI argument must not contain newline or NUL characters.")
    s = re.sub(r'(\\*)"', lambda m: ("\\" * (len(m.group(1)) * 2)) + '""', arg)
    return re.sub(r"(\\*)$", lambda m: "\\" * (len(m.group(1)) * 2), s)


def _prepare_windows_batch_invocation(
    exe_path: str,
    cmd_args: list[str],
    child_env: dict[str, str],
) -> str:
    """Build an injection-proof ``cmd.exe /d /v:off /s /c`` command line using env-indirect arguments."""
    sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    cmd_exe = os.path.join(sys_root, "System32", "cmd.exe")
    if "\r" in exe_path or "\n" in exe_path or '"' in exe_path:
        raise ValueError("Invalid batch executable path.")
    refs: list[str] = []
    for idx, raw_arg in enumerate(cmd_args):
        if raw_arg == "":
            refs.append('""')
        else:
            env_key = f"__AIC_ARG_{idx}"
            child_env[env_key] = _prep_batch_env_value(raw_arg)
            refs.append(f'"%{env_key}%"')
    tail = f" {' '.join(refs)}" if refs else ""
    return f'"{cmd_exe}" /d /v:off /s /c ""{exe_path}"{tail}"'


def _inject_resolved_secret(
    secret_val: str,
    secret_flag: str,
    secret_env_var: str,
    cmd_args: list[str],
    tool_env: dict[str, str],
) -> None:
    if not secret_val:
        return
    if secret_flag == "__PG_POSITIONAL__":
        clean_pg, pg_pw = split_postgres_uri_secret(secret_val)
        if clean_pg and clean_pg not in cmd_args:
            cmd_args.append(clean_pg)
        if pg_pw:
            tool_env["PGPASSWORD"] = pg_pw
    elif secret_flag == "__POSITIONAL__":
        if secret_val not in cmd_args:
            cmd_args.append(secret_val)
    elif secret_flag and secret_flag not in cmd_args:
        cmd_args.extend([secret_flag, secret_val])
    if secret_env_var and secret_flag != "__PG_POSITIONAL__":
        tool_env[secret_env_var] = secret_val


def _resolve_oauth_cli_token(oauth_cli: str, oauth_targs: list[str]) -> str:
    cli_exe = _resolve_executable(oauth_cli)
    if not cli_exe:
        return ""
    child_env = build_isolated_child_env({})
    try:
        is_batch = os.name == "nt" and cli_exe.lower().endswith((".cmd", ".bat"))
        popen_cmd: str | list[str] = (
            _prepare_windows_batch_invocation(cli_exe, oauth_targs, child_env)
            if is_batch
            else [cli_exe, *oauth_targs]
        )
        with without_pyinstaller_dll_dir():
            proc = subprocess.run(
                popen_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=4,
                env=child_env,
                creationflags=NO_WINDOW,
                close_fds=True,
            )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip().splitlines()[0].strip()
    except Exception:
        pass
    return ""


def _resolve_from_manifest(
    tool_id: str,
    data_dir: pathlib.Path,
) -> tuple[str, str, list[str], dict[str, str], str] | int | None:
    """Fast pre-catalog path reading ``aiconomy-bridge-specs.json`` (<5ms) when vault is unprotected."""
    vault = WindowsDpapiVault(data_dir / VAULT_FILENAME)
    if vault.is_passphrase_enabled():
        auth_spec, is_locked, _is_denied = _request_launch_from_running_gui(tool_id, data_dir)
        if auth_spec is None:
            if is_locked:
                _write_err(
                    f"AIconomy vault is locked with a Master Passphrase. Open AIconomy and unlock your vault before starting '{tool_id}'.\n"
                )
            else:
                _write_err(
                    f"AIconomy --mcp-exec: launch denied for '{tool_id}' (ensure Tools are Started and tool is enabled in AIconomy).\n"
                )
            return 3
        t_name = str(auth_spec.get("name") or tool_id)
        r_cmd = str(auth_spec.get("cmd") or "").strip()
        if not r_cmd:
            return 2
        c_args = [str(x) for x in (auth_spec.get("args") or [])]
        t_env = {str(k): str(v) for k, v in (auth_spec.get("env") or {}).items()}
        v_key = str(auth_spec.get("vault_key") or "").strip()
        if bool(auth_spec.get("oauth_mode", False)):
            oauth_cli = str(auth_spec.get("oauth_cli_bin") or "").strip()
            oauth_targs = [str(x) for x in (auth_spec.get("oauth_token_args") or [])]
            vault_req = bool(auth_spec.get("vault_required", False))
            sec_flag = str(auth_spec.get("secret_arg_flag") or "").strip()
            sec_env = str(auth_spec.get("secret_env_var") or v_key).strip()
            tok = _resolve_oauth_cli_token(oauth_cli, oauth_targs) if oauth_cli else ""
            if not tok and vault_req:
                _write_err(f"AIconomy --mcp-exec: OAuth CLI token unavailable for '{t_name}'.\n")
                return 3
            _inject_resolved_secret(tok, sec_flag, sec_env, c_args, t_env)
        return t_name, r_cmd, c_args, t_env, v_key

    manifest_path = data_dir / BRIDGE_MANIFEST_FILENAME
    if not manifest_path.is_file():
        return None
    try:
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
        tools_map = doc.get("tools") if isinstance(doc, dict) else None
        if not isinstance(tools_map, dict) or tool_id not in tools_map:
            return None
        spec: dict[str, Any] = tools_map[tool_id]
        if not isinstance(spec, dict):
            return None
    except Exception:
        return None

    tool_name = str(spec.get("name") or tool_id)
    raw_cmd = str(spec.get("cmd") or "").strip()
    if not raw_cmd:
        return None
    cmd_args = [str(x) for x in (spec.get("args") or [])]
    tool_env = {str(k): str(v) for k, v in (spec.get("env") or {}).items()}
    vault_key = str(spec.get("vault_key") or "").strip()
    vault_req = bool(spec.get("vault_required", False))
    secret_flag = str(spec.get("secret_arg_flag") or "").strip()
    secret_env_var = str(spec.get("secret_env_var") or vault_key).strip()
    oauth_mode = bool(spec.get("oauth_mode", False))
    oauth_cli = str(spec.get("oauth_cli_bin") or "").strip()
    oauth_targs = [str(x) for x in (spec.get("oauth_token_args") or [])]

    secret_val = ""
    if oauth_mode and oauth_cli and vault_key:
        secret_val = _resolve_oauth_cli_token(oauth_cli, oauth_targs)
        if not secret_val and vault_req:
            _write_err(f"AIconomy --mcp-exec: OAuth CLI token unavailable for '{tool_name}'.\n")
            return 3
    elif vault_key:
        secret_val = vault.get_secret(vault_key)
        if not secret_val and vault_req:
            _write_err(f"AIconomy --mcp-exec: missing required credential for '{tool_name}'.\n")
            return 3

    _inject_resolved_secret(secret_val, secret_flag, secret_env_var, cmd_args, tool_env)
    return tool_name, raw_cmd, cmd_args, tool_env, vault_key


def run_mcp_exec_cli(argv: list[str]) -> int:
    """Launch an MCP stdio server with its DPAPI/OAuth secret injected purely in RAM."""
    if not argv:
        _write_err("Usage: AIconomy --mcp-exec <tool_id> [--data-dir <path>]\n")
        return 2

    tool_id = argv[0].strip()
    data_dir = _default_data_dir()
    idx = 1
    while idx < len(argv):
        if argv[idx] == "--data-dir" and idx + 1 < len(argv):
            data_dir = pathlib.Path(argv[idx + 1])
            idx += 2
        else:
            idx += 1

    fast_res = _resolve_from_manifest(tool_id, data_dir)
    if isinstance(fast_res, int):
        return fast_res

    if fast_res is not None:
        _tool_name, raw_cmd, cmd_args, tool_env, vault_key = fast_res
    else:
        # When an authoritative bridge manifest exists on disk, unlisted tools are stopped/disabled.
        if (data_dir / BRIDGE_MANIFEST_FILENAME).is_file():
            _write_err(
                f"AIconomy --mcp-exec: unknown or inactive tool '{tool_id}' (ensure Tools are Started and enabled).\n"
            )
            return 2

        from .catalog import build_default_catalog
        from .mcp_config import build_effective_stdio_spec
        from .storage import STATE_FILENAME, StateStore

        vault = WindowsDpapiVault(data_dir / VAULT_FILENAME)
        if vault.is_passphrase_enabled():
            _write_err(
                f"AIconomy vault is protected by a Master Passphrase. Open AIconomy and Start Tools before launching '{tool_id}'.\n"
            )
            return 3
        tools = build_default_catalog(data_dir=data_dir)
        store = StateStore(data_dir / STATE_FILENAME, vault=vault)
        store.load_into(tools, vault=vault)

        target = next(
            (t for t in tools if t.id == tool_id and getattr(t, "in_workspace", True) and t.enabled),
            None,
        )
        if target is None:
            _write_err(f"AIconomy --mcp-exec: unknown or disabled tool '{tool_id}'.\n")
            return 2

        vault_key = target.vault_key_name
        spec = build_effective_stdio_spec(target, vault, wrap_windows_npx=False)
        if spec is None:
            _write_err(f"AIconomy --mcp-exec: missing required credential for '{target.name}'.\n")
            return 3
        raw_cmd, cmd_args, tool_env = spec

    exe_path = _resolve_executable(raw_cmd) or raw_cmd
    exe_path, cmd_args = _unwrap_node_batch(exe_path, cmd_args)
    child_env = build_isolated_child_env(
        tool_env,
        allowed_secret_key=vault_key,
    )

    try:
        is_batch = os.name == "nt" and exe_path.lower().endswith((".cmd", ".bat"))
        popen_args: str | list[str] = (
            _prepare_windows_batch_invocation(exe_path, cmd_args, child_env)
            if is_batch
            else [exe_path, *cmd_args]
        )
    except ValueError as exc:
        _write_err(f"AIconomy --mcp-exec: invalid launch arguments for '{tool_id}': {exc}\n")
        return 2

    _ensure_kill_on_close_job()
    try:
        with without_pyinstaller_dll_dir():
            proc = subprocess.Popen(
                popen_args,
                stdin=_valid_stdio_stream(getattr(sys, "stdin", None)),
                stdout=_valid_stdio_stream(getattr(sys, "stdout", None)),
                stderr=_valid_stdio_stream(getattr(sys, "stderr", None)),
                env=child_env,
                creationflags=NO_WINDOW,
                close_fds=True,
            )
        _attach_kill_on_close_job(proc)
        return int(proc.wait())
    except FileNotFoundError:
        _write_err(f"AIconomy --mcp-exec: executable not found: {raw_cmd}\n")
        return 127
    except KeyboardInterrupt:
        return 0
