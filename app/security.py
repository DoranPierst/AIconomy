"""Security primitives: secret redaction, least-privilege env scrubbing, and PBKDF2 vault entropy."""
from __future__ import annotations

import hashlib
import os
import re
import urllib.parse
from typing import Iterable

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


def build_isolated_child_env(
    allowed_Tool_env: dict[str, str],
    allowed_secret_key: str = "",
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return a child process environment with unrelated host API keys/tokens and hijack hooks scrubbed."""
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

    cleaned["npm_config_ignore_scripts"] = "true"
    if os.name == "nt":
        cleaned["NoDefaultCurrentDirectoryInExePath"] = "1"
    cleaned.update(allowed_Tool_env)
    return cleaned
