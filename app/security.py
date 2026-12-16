"""Security primitives: secret redaction, least-privilege env scrubbing, and PBKDF2 vault entropy."""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sys
import threading
import urllib.parse
from typing import Iterable, Iterator

_DLL_DIR_LOCK = threading.Lock()


@contextlib.contextmanager
def without_pyinstaller_dll_dir() -> Iterator[None]:
    """Temporarily clear Windows SetDllDirectoryW so child processes never inherit PyInstaller _MEI DLL locks.

    PyInstaller's --onefile bootloader sets the process DLL search directory to ``sys._MEIPASS``.
    Windows inherits that PEB setting across ``CreateProcessW``, causing spawned desktop apps
    (Unity, Blender, PowerShell updater, HTTP/stdio servers, CLI tools) to load DLLs from ``_MEI*``
    and preventing PyInstaller from removing its temp folder on exit/self-update.
    """
    if os.name != "nt" or not getattr(sys, "frozen", False):
        yield
        return
    import ctypes

    k32 = ctypes.windll.kernel32
    buf = ctypes.create_unicode_buffer(32768)
    with _DLL_DIR_LOCK:
        n = int(k32.GetDllDirectoryW(len(buf), buf) or 0)
        prev = buf.value if n > 0 else None
        if prev:
            k32.SetDllDirectoryW(None)
        try:
            yield
        finally:
            if prev:
                k32.SetDllDirectoryW(prev)

PBKDF2_ITERATIONS: int = 600_000

# Pre-compiled patterns for automatic secret redaction and plaintext leak prevention
_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:sk|rk|pk)_(?:live|test|proj|[A-Za-z0-9]{14,})[A-Za-z0-9_-]*\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:ntn_[A-Za-z0-9]{14,}|secret_[A-Za-z0-9]{20,})\b"),
    re.compile(r"\bsbp_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"\bsntryu_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"\bglsa_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{14,}\b"),
    re.compile(r"\br8_[A-Za-z0-9]{14,}\b"),
    re.compile(r"\bfigd_[A-Za-z0-9_-]{14,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\blin_api_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\btvly-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bfc-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bpplx-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
    re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]+"),
    re.compile(r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]+"),
)

_BEARER_RE = re.compile(r"(?i)(\bBearer\s+)(?!\*\*\*REDACTED\*\*\*)([A-Za-z0-9._~+/=-]{10,})")
_FLAG_QUOTED_RE = re.compile(
    r"""(?i)(--(?:api[-_]?key|access[-_]?token|auth[-_]?token|token|secret|password|pat)(?:\s*=\s*|\s+)(["']))(?!\*\*\*REDACTED\*\*\*)([^"'\r\n]{4,})(\2)"""
)
_FLAG_KEY_RE = re.compile(
    r"""(?i)(--(?:api[-_]?key|access[-_]?token|auth[-_]?token|token|secret|password|pat)(?:\s*=\s*|\s+))(?!["'])(?!\*\*\*REDACTED\*\*\*)([^\s"']+)"""
)
_KV_JSON_SECRET_RE = re.compile(
    r"""(?i)(["'](?:[A-Z0-9_]+_(?:API_?KEY|SECRET|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|PRIVATE_?KEY|PERSONAL_ACCESS_TOKEN|PASSWORD|PASSWD|PAT|DSN)|(?!(?:MAX|MIN|INPUT|OUTPUT|TOTAL|SCHEMA|ACTIVE|SAVED|PROMPT|COMPLETION|CONTEXT)_TOKEN\b)[A-Z0-9_]+_TOKEN|(?:API_?KEY|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|PRIVATE_?KEY|PERSONAL_ACCESS_TOKEN|PASSWORD|PASSWD|PGPASSWORD|MYSQL_PWD))["']\s*:\s*["'])(?!\*\*\*REDACTED\*\*\*)([^"'\r\n]{4,})(["'])"""
)
_KV_SECRET_RE = re.compile(
    r"""(?i)(\b(?:[A-Z0-9_]+_(?:API_?KEY|SECRET|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|PRIVATE_?KEY|PERSONAL_ACCESS_TOKEN|PASSWORD|PASSWD|PAT|DSN)|(?!(?:MAX|MIN|INPUT|OUTPUT|TOTAL|SCHEMA|ACTIVE|SAVED|PROMPT|COMPLETION|CONTEXT)_TOKEN\b)[A-Z0-9_]+_TOKEN|(?:API_?KEY|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|PRIVATE_?KEY|PERSONAL_ACCESS_TOKEN|PASSWORD|PASSWD|PGPASSWORD|MYSQL_PWD))\b\s*[=:]\s*["']?)(?!\*\*\*REDACTED\*\*\*)(?!\d+\b)([^\s"',;}{]{6,})"""
)
_URI_CRED_RE = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@\"']*:)(?!\*\*\*REDACTED\*\*\*)([^@\s/\"']+)(@)"
)
_URI_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:password|passwd|pwd|api_key|apikey|access_token|auth_token|token|secret)=)(?!\*\*\*REDACTED\*\*\*)([^&#\s\"']+)"
)
_GENERIC_URI_PW_RE = re.compile(
    r"^[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@\"']*:([^@\s/\"']+)@",
)
_PG_URI_SPLIT_RE = re.compile(
    r"^((?:postgres|postgresql)://)([^/\s:@\"']*)(?::([^@\s/\"']*))?(@.+)$",
    flags=re.IGNORECASE,
)

# Interpreter startup / preload hooks stripped from untrusted child processes unless explicitly allowed
_HIJACK_ENV_EXACT: frozenset[str] = frozenset(
    {
        "NODE_OPTIONS",
        "NPM_CONFIG_SCRIPT_SHELL",
        "PYTHONSTARTUP",
        "PYTHONPATH",
        "PYTHONHOME",
        "DOTNET_STARTUP_HOOKS",
        "COR_ENABLE_PROFILING",
        "CORECLR_ENABLE_PROFILING",
        "JAVA_TOOL_OPTIONS",
        "_JAVA_OPTIONS",
        "RUBYOPT",
        "PERL5OPT",
    }
)

# Environment variable names/suffixes stripped from child MCP processes unless explicitly owned by that tool
_SENSITIVE_ENV_EXACT: frozenset[str] = frozenset(
    {
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITHUB_PERSONAL_ACCESS_TOKEN",
        "GITLAB_PERSONAL_ACCESS_TOKEN",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "ELEVENLABS_API_KEY",
        "MESHY_API_KEY",
        "CONTEXT7_API_KEY",
        "STRIPE_SECRET_KEY",
        "SUPABASE_ACCESS_TOKEN",
        "NOTION_TOKEN",
        "SENTRY_ACCESS_TOKEN",
        "CLOUDFLARE_API_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AZURE_CLIENT_SECRET",
        "PGPASSWORD",
        "MYSQL_PWD",
        "DATABASE_URL",
        "POSTGRES_URL",
        "POSTGRES_CONNECTION_URI",
        "MONGODB_URI",
        "MDB_MCP_CONNECTION_STRING",
        "REDIS_URL",
    }
)

_SENSITIVE_ENV_SUFFIXES: tuple[str, ...] = (
    "_API_KEY",
    "_SECRET",
    "_SECRET_KEY",
    "_ACCESS_TOKEN",
    "_AUTH_TOKEN",
    "_PERSONAL_ACCESS_TOKEN",
    "_PRIVATE_KEY",
    "_PASSWORD",
    "_PASSWD",
    "_TOKEN",
    "_PAT",
    "_DSN",
    "_CONNECTION_STRING",
    "_CONNECTION_URI",
)


def derive_vault_entropy(passphrase: str, salt: bytes) -> bytes:
    """Derive a 32-byte optional DPAPI entropy key from a user passphrase using PBKDF2-HMAC-SHA256."""
    return hashlib.pbkdf2_hmac(
        "sha256",
        passphrase.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
        dklen=32,
    )


def auto_vault_key_for_tool(tool_id: str) -> str:
    """Deterministic DPAPI vault slot name when a user enters a secret in a generic parameter field."""
    clean = re.sub(r"[^A-Z0-9]+", "_", (tool_id or "CUSTOM").upper()).strip("_") or "CUSTOM"
    return f"AICONOMY_PARAM_{clean}"


def turkish_casefold(text: str) -> str:
    """Locale-safe casefold matching Turkish dotted/dotless I (İ/i, I/ı) and English I/i seamlessly."""
    return (text or "").replace("İ", "i").replace("ı", "i").replace("I", "i").casefold()


def resolve_executable_no_cwd(cmd: str, path_env: str | None = None) -> str:
    """Resolve ``cmd`` along absolute ``PATH`` entries (never CWD); returns ``""`` when not found."""
    raw = (cmd or "").strip()
    if not raw:
        return ""
    if os.path.isabs(raw):
        return os.path.abspath(raw) if os.path.isfile(raw) else ""
    raw_path = os.environ.get("PATH", "") if path_env is None else path_env
    search_dirs: list[str] = []
    for entry in raw_path.split(os.pathsep):
        d = entry.strip().strip('"')
        if not d or d in (".", "./", ".\\") or not os.path.isabs(d):
            continue
        search_dirs.append(d)
    if path_env is None and os.name == "nt":
        home = os.path.expanduser("~")
        appdata = os.environ.get("APPDATA", "")
        prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        extra_dirs = [
            os.path.join(home, ".local", "bin"),
            os.path.join(home, ".cargo", "bin"),
            os.path.join(prog_files, "nodejs"),
            os.path.join(prog_files, "Git", "cmd"),
        ]
        if appdata:
            extra_dirs.append(os.path.join(appdata, "npm"))
        for extra in extra_dirs:
            if os.path.isabs(extra) and os.path.isdir(extra) and extra not in search_dirs:
                search_dirs.append(extra)
    exts = (".cmd", ".exe", ".bat", "") if os.name == "nt" else ("",)
    has_ext = os.name == "nt" and os.path.splitext(raw)[1].lower() in (".exe", ".cmd", ".bat", ".com")
    check_exts = ("",) if has_ext else exts
    for d in search_dirs:
        for ext in check_exts:
            cand = os.path.join(d, f"{raw}{ext}")
            if os.path.isfile(cand):
                return os.path.abspath(cand)
    return ""


def contains_embedded_secret(text: str) -> bool:
    """Return True if ``text`` contains an API token, Bearer secret, key=value password, or URI password."""
    s = (text or "").strip()
    if not s:
        return False
    if _URI_CRED_RE.search(s) or _URI_QUERY_SECRET_RE.search(s):
        return True
    if (
        _BEARER_RE.search(s)
        or _FLAG_QUOTED_RE.search(s)
        or _FLAG_KEY_RE.search(s)
        or _KV_JSON_SECRET_RE.search(s)
        or _KV_SECRET_RE.search(s)
    ):
        return True
    return any(pat.search(s) for pat in _TOKEN_PATTERNS)


def _extract_uri_secret_values(uri: str) -> list[str]:
    """Extract embedded passwords/tokens from userinfo or query parameters of any URI."""
    s = (uri or "").strip()
    out: list[str] = []
    m = _GENERIC_URI_PW_RE.match(s)
    if m and m.group(1):
        out.append(urllib.parse.unquote(m.group(1)))
    for qm in _URI_QUERY_SECRET_RE.finditer(s):
        if qm.group(2):
            out.append(urllib.parse.unquote(qm.group(2)))
    return out


def split_postgres_uri_secret(uri: str) -> tuple[str, str]:
    """Strip inline password (userinfo or ``?password=``) from a PostgreSQL URI so it travels via PGPASSWORD."""
    s = (uri or "").strip()
    pw_found = ""
    m = _PG_URI_SPLIT_RE.match(s)
    if m:
        scheme, user, raw_pw, host_part = m.group(1), m.group(2), m.group(3) or "", m.group(4)
        if raw_pw:
            pw_found = urllib.parse.unquote(raw_pw)
            s = f"{scheme}{user}{host_part}" if user else f"{scheme}{host_part.lstrip('@')}"
    if s.lower().startswith(("postgres://", "postgresql://")) and "?" in s:
        base_part, query_part = s.split("?", 1)
        kept_pairs: list[str] = []
        for pair in query_part.split("&"):
            if "=" in pair:
                qk, qv = pair.split("=", 1)
                if qk.lower() in ("password", "passwd", "pwd") and qv:
                    if not pw_found:
                        pw_found = urllib.parse.unquote(qv)
                    continue
            if pair:
                kept_pairs.append(pair)
        s = f"{base_part}?{'&'.join(kept_pairs)}" if kept_pairs else base_part
    return s, pw_found


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Mask API keys, tokens, URI passwords, Bearer headers, and known vault secrets from logs/prompts."""
    if not text:
        return text
    out = text
    for raw_sec in extra_secrets:
        s = (raw_sec or "").strip()
        if len(s) >= 6 and s in out:
            out = out.replace(s, "***REDACTED***")
        if "://" in s:
            _clean_u, pg_pw = split_postgres_uri_secret(s)
            for cand_pw in ([pg_pw] if pg_pw else []) + _extract_uri_secret_values(s):
                if len(cand_pw) >= 4 and cand_pw in out:
                    out = out.replace(cand_pw, "***REDACTED***")
    out = _URI_CRED_RE.sub(r"\1***REDACTED***\3", out)
    out = _URI_QUERY_SECRET_RE.sub(r"\1***REDACTED***", out)
    for pat in _TOKEN_PATTERNS:
        out = pat.sub("***REDACTED***", out)
    out = _BEARER_RE.sub(r"\1***REDACTED***", out)
    out = _FLAG_QUOTED_RE.sub(r"\1***REDACTED***\4", out)
    out = _FLAG_KEY_RE.sub(r"\1***REDACTED***", out)
    out = _KV_JSON_SECRET_RE.sub(r"\1***REDACTED***\3", out)
    out = _KV_SECRET_RE.sub(r"\1***REDACTED***", out)
    return out


_PYINSTALLER_LEAK_VARS: tuple[str, ...] = (
    "_MEIPASS",
    "_MEIPASS2",
    "QT_PLUGIN_PATH",
    "QT_QPA_PLATFORM_PLUGIN_PATH",
    "QML2_IMPORT_PATH",
    "TCL_LIBRARY",
    "TK_LIBRARY",
)


def strip_pyinstaller_env(env: dict[str, str]) -> dict[str, str]:
    """Strip PyInstaller _MEI*/_PYI_*/Qt loader vars and _MEI PATH entries from ``env`` in-place."""
    meipass = str(getattr(sys, "_MEIPASS", "") or "").strip()
    for k in _PYINSTALLER_LEAK_VARS:
        env.pop(k, None)
    for k in [key for key in list(env.keys()) if key.upper().startswith(("_PYI_", "_MEI"))]:
        env.pop(k, None)
    raw_path = env.get("PATH", "")
    if meipass:
        norm_mei = os.path.normcase(os.path.abspath(meipass))
        kept = [
            p
            for p in raw_path.split(os.pathsep)
            if p and not os.path.normcase(os.path.abspath(p.strip('"'))).startswith(norm_mei)
        ]
        env["PATH"] = os.pathsep.join(kept)
    elif "_mei" in raw_path.lower():
        kept = [p for p in raw_path.split(os.pathsep) if p and "_mei" not in p.lower()]
        env["PATH"] = os.pathsep.join(kept)
    return env


def build_isolated_child_env(
    allowed_Tool_env: dict[str, str],
    allowed_secret_key: str = "",
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return a child process environment with unrelated host API keys/tokens, hijack hooks, and PyInstaller _MEI leaks scrubbed."""
    src = dict(os.environ if base_env is None else base_env)
    keep_upper = {k.upper() for k in allowed_Tool_env}
    if allowed_secret_key:
        keep_upper.add(allowed_secret_key.upper())

    cleaned: dict[str, str] = {}
    for k, v in src.items():
        ku = k.upper()
        if ku == "NPM_CONFIG_IGNORE_SCRIPTS":
            continue
        if ku not in keep_upper:
            if (
                ku in _SENSITIVE_ENV_EXACT
                or ku in _HIJACK_ENV_EXACT
                or any(ku.endswith(sfx) for sfx in _SENSITIVE_ENV_SUFFIXES)
            ):
                continue
        cleaned[k] = v

    strip_pyinstaller_env(cleaned)
    cleaned["npm_config_ignore_scripts"] = "true"
    if os.name == "nt":
        cleaned["NoDefaultCurrentDirectoryInExePath"] = "1"
    cleaned.update(allowed_Tool_env)
    return cleaned


NTFS_RACY_WINDOW_NS: int = 100_000_000
_FILETIME_UNIX_EPOCH_TICKS: int = 116_444_736_000_000_000
_FSCTL_READ_FILE_USN_DATA: int = 0x000900EB

if os.name == "nt":
    import ctypes as _ct
    from ctypes import wintypes as _wt

    class _FILE_BASIC_INFO(_ct.Structure):
        _fields_ = [
            ("CreationTime", _ct.c_int64),
            ("LastAccessTime", _ct.c_int64),
            ("LastWriteTime", _ct.c_int64),
            ("ChangeTime", _ct.c_int64),
            ("FileAttributes", _wt.DWORD),
        ]

    _NTFS_K32 = _ct.WinDLL("kernel32", use_last_error=True)
    _NTFS_K32.CreateFileW.argtypes = [
        _wt.LPCWSTR,
        _wt.DWORD,
        _wt.DWORD,
        _ct.c_void_p,
        _wt.DWORD,
        _wt.DWORD,
        _wt.HANDLE,
    ]
    _NTFS_K32.CreateFileW.restype = _wt.HANDLE
    _NTFS_K32.GetFileInformationByHandleEx.argtypes = [
        _wt.HANDLE,
        _ct.c_int,
        _ct.c_void_p,
        _wt.DWORD,
    ]
    _NTFS_K32.GetFileInformationByHandleEx.restype = _wt.BOOL
    _NTFS_K32.DeviceIoControl.argtypes = [
        _wt.HANDLE,
        _wt.DWORD,
        _ct.c_void_p,
        _wt.DWORD,
        _ct.c_void_p,
        _wt.DWORD,
        _ct.POINTER(_wt.DWORD),
        _ct.c_void_p,
    ]
    _NTFS_K32.DeviceIoControl.restype = _wt.BOOL
    _NTFS_K32.CloseHandle.argtypes = [_wt.HANDLE]
    _NTFS_K32.CloseHandle.restype = _wt.BOOL
    _INVALID_HANDLE_VALUES = (-1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF)


def ntfs_meta_sig(path: os.PathLike[str] | str, *, include_usn: bool = True) -> tuple[int, int]:
    """Return ``(change_time_ns, usn)`` from a single attribute-only Win32 handle (non-blocking, non-admin).

    ``usn`` (NTFS/ReFS Update Sequence Number via ``FSCTL_READ_FILE_USN_DATA``) advances monotonically on every file
    mutation — even when ``CopyFile2`` / ``shutil.copy2`` or ``os.utime`` copies backdated ``LastWriteTime`` and ``ChangeTime``.
    """
    if os.name != "nt":
        return (0, 0)
    try:
        p_str = os.fspath(path)
        h = _NTFS_K32.CreateFileW(p_str, 0x80, 7, None, 3, 0x02000000, None)
        if (not h or h in _INVALID_HANDLE_VALUES) and len(p_str) >= 248 and not p_str.startswith("\\\\"):
            h = _NTFS_K32.CreateFileW("\\\\?\\" + os.path.abspath(p_str), 0x80, 7, None, 3, 0x02000000, None)
        if not h or h in _INVALID_HANDLE_VALUES:
            return (0, 0)
        try:
            change_ns = 0
            info = _FILE_BASIC_INFO()
            if (
                _NTFS_K32.GetFileInformationByHandleEx(h, 0, _ct.byref(info), _ct.sizeof(info))
                and info.ChangeTime > _FILETIME_UNIX_EPOCH_TICKS
            ):
                change_ns = int((info.ChangeTime - _FILETIME_UNIX_EPOCH_TICKS) * 100)
            usn = 0
            if include_usn:
                buf = _ct.create_string_buffer(128)
                ret = _wt.DWORD(0)
                if _NTFS_K32.DeviceIoControl(
                    h, _FSCTL_READ_FILE_USN_DATA, None, 0, buf, 128, _ct.byref(ret), None
                ) and ret.value >= 32:
                    raw = buf.raw
                    major = int.from_bytes(raw[4:6], "little", signed=False)
                    if major == 2:
                        usn = int.from_bytes(raw[24:32], "little", signed=True)
                    elif major == 3 and ret.value >= 48:
                        usn = int.from_bytes(raw[40:48], "little", signed=True)
            return (change_ns, usn)
        finally:
            _NTFS_K32.CloseHandle(h)
    except Exception:
        return (0, 0)


def is_racy_stat_ns(
    now_ns: int,
    mtime_ns: int,
    ctime_ns: int = 0,
    change_ns: int = 0,
    window_ns: int = NTFS_RACY_WINDOW_NS,
) -> bool:
    """Return True if any file/directory timestamp falls inside the active NTFS kernel tick window."""
    if mtime_ns <= 0 or abs(now_ns - mtime_ns) <= window_ns:
        return True
    if ctime_ns > 0 and abs(now_ns - ctime_ns) <= window_ns:
        return True
    if change_ns > 0 and abs(now_ns - change_ns) <= window_ns:
        return True
    return False
