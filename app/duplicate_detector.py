"""Dynamic, read-only duplicate MCP/skill & token-bloat detector with safe external-config cleanup (EN & TR).

Security boundary:
- NEVER writes to or mutates AI editor protected internal configs (`~/.gemini/config/config.json`,
  `~/.claude/settings.json`, `~/.cursor/User/settings.json`) or native plugin directories.
- The ONLY permitted write operation is `clean_direct_config_conflict()` on external user MCP
  config files (`mcp_config.json`, `config.toml`, `.claude.json`, `mcp.json`, `.mcp.json`),
  protected by `_CONFIG_LOCK`, `.aiconomy-orig.bak` + `.bak` backups, and strict JSON/TOML
  syntax validation before atomic replacement.
"""
from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import shutil
import time
import tomllib
import urllib.parse
from typing import Any

from .catalog import ToolSpec
from .mcp_config import (
    AGY_ACTIVE_SKILLS_PLUGIN_DIR,
    AGY_CAVEMAN_PLUGIN_DIR,
    AGY_SCOPED_MCP_PLUGIN_DIR,
    _AGY_SKILL_MARKER,
    _CONFIG_LOCK,
    _IGNORED_SKILL_SUBDIRS,
    _atomic_write_text,
    _ensure_immutable_orig_backup,
    _entry_looks_aiconomy_managed,
    _load_managed_ledger,
    _sanitize_skill_folder_name,
)
from .oauth import get_oauth_spec, supports_oauth
from .storage import rmtree_robust as _rmtree_robust

EXCESSIVE_NATIVE_SKILLS_THRESHOLD = 40
DEFAULT_MCP_ESTIMATED_TOKENS = 2000
DEFAULT_SKILL_ESTIMATED_TOKENS = 180

_GENERIC_SKILL_PARENTS = frozenset({"skills", "skill", "rules", "agents", "plugins", ".", ""})
_PROTECTED_INTERNAL_FILENAMES = frozenset({"config.json", "settings.json"})
_CLEANABLE_MCP_FILENAMES = frozenset({"mcp_config.json", "config.toml", ".claude.json", "mcp.json", ".mcp.json"})
_AICONOMY_MANAGED_PLUGIN_DIRS = frozenset(
    {AGY_ACTIVE_SKILLS_PLUGIN_DIR, AGY_CAVEMAN_PLUGIN_DIR, AGY_SCOPED_MCP_PLUGIN_DIR}
)


@dataclasses.dataclass
class NativePluginEntry:
    editor: str
    plugin_id: str
    display_name: str
    plugin_dir: pathlib.Path
    enabled: bool = True
    is_aiconomy_managed: bool = False
    repo_slug: str = ""
    mcp_servers: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    mcp_fingerprints: dict[str, str] = dataclasses.field(default_factory=dict)
    skills: list[tuple[str, pathlib.Path]] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class ExternalMcpEntry:
    editor: str
    config_path: pathlib.Path
    config_format: str  # "json" | "toml"
    server_key: str
    normalized_name: str
    fingerprint: str
    raw_entry: dict[str, Any] = dataclasses.field(default_factory=dict)
    is_aiconomy_managed: bool = False


@dataclasses.dataclass
class DuplicateIssue:
    issue_id: str
    category: str  # "direct_config_conflict" | "aiconomy_native_conflict" | "intra_editor_bloat"
    editor: str
    title: str
    detail: str
    wasted_tokens_est: int
    config_path: str = ""
    config_format: str = ""
    server_key: str = ""
    aiconomy_tool_id: str = ""
    aiconomy_tool_name: str = ""
    native_plugin_id: str = ""
    native_plugin_dir: str = ""
    occurrence_count: int = 2
    native_plugin_targets: list[dict[str, Any]] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class DuplicateScanReport:
    issues: list[DuplicateIssue] = dataclasses.field(default_factory=list)
    total_wasted_tokens_est: int = 0
    native_plugin_count: int = 0
    native_skill_counts: dict[str, int] = dataclasses.field(default_factory=dict)
    lang: str = "en"
    active_native_plugins: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    disabled_backups: list[dict[str, Any]] = dataclasses.field(default_factory=list)

    @property
    def has_issues(self) -> bool:
        return bool(self.issues)

    @property
    def direct_conflicts(self) -> list[DuplicateIssue]:
        return [i for i in self.issues if i.category == "direct_config_conflict"]

    @property
    def aiconomy_conflicts(self) -> list[DuplicateIssue]:
        return [i for i in self.issues if i.category == "aiconomy_native_conflict"]

    @property
    def intra_bloat_issues(self) -> list[DuplicateIssue]:
        return [i for i in self.issues if i.category == "intra_editor_bloat"]


def normalize_server_name(raw_name: str) -> str:
    """Normalize an MCP server/plugin identifier for cross-source equivalence checks."""
    s = (raw_name or "").strip().lower()
    if not s:
        return ""
    for prefix in ("plugin:", "mcp:", "server:", "aiconomy:"):
        if s.startswith(prefix):
            s = s[len(prefix) :]
    # Collapse `plugin:foo:foo` style duplicated namespace segments
    if ":" in s:
        parts = [p for p in s.split(":") if p]
        if len(parts) >= 2 and parts[-1] == parts[-2]:
            s = parts[-1]
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    for pfx in ("mcp-server-", "mcp-remote-", "mcp-"):
        if s.startswith(pfx) and len(s) > len(pfx):
            s = s[len(pfx) :].strip("-")
            break
    changed = True
    while changed:
        changed = False
        for suffix in ("-mcp-server", "-mcp-remote", "-mcp", "-server", "-plugin"):
            if s.endswith(suffix) and len(s) > len(suffix):
                s = s[: -len(suffix)].strip("-")
                changed = True
                break
    return s


def extract_github_slug(text: str) -> str:
    """Extract canonical `owner/repo` slug from any GitHub URL or git remote string."""
    if not text:
        return ""
    m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", str(text), flags=re.IGNORECASE)
    if not m:
        return ""
    owner = m.group(1).strip().lower()
    repo = m.group(2).strip().lower().removesuffix(".git")
    return f"{owner}/{repo}" if (owner and repo) else ""


def _normalize_url_fingerprint(raw_url: str) -> str:
    u = (raw_url or "").strip()
    if not u:
        return ""
    try:
        parsed = urllib.parse.urlparse(u)
    except Exception:
        return ""
    if parsed.scheme.lower() not in ("http", "https", "ws", "wss") or not parsed.netloc:
        return ""
    host = parsed.netloc.lower()
    path = parsed.path.rstrip("/").lower()
    return f"url:{host}{path}"


def _strip_npm_version(pkg_spec: str) -> str:
    s = (pkg_spec or "").strip()
    if not s:
        return ""
    if s.startswith("@") and "/" in s:
        slash_i = s.find("/")
        at_i = s.find("@", slash_i + 1)
        return (s[:at_i] if at_i > 0 else s).lower()
    if "@" in s:
        return s.split("@", 1)[0].lower()
    return s.lower()


def extract_mcp_fingerprint(
    entry: dict[str, Any] | None = None,
    *,
    command: str = "",
    args: list[str] | None = None,
    url: str = "",
) -> str:
    """Compute a canonical, version-independent fingerprint for an MCP server entry.

    Returns one of:
    - ``url:<host><path>`` for HTTP/SSE/remote MCP URLs (including ``mcp-remote <url>``)
    - ``npm:<unpinned-package>`` for npx/npm-launched servers
    - ``pypi:<normalized-package>`` for uvx/uv-launched servers
    - ``bin:<exe>:<subcmd>`` or ``bin:<exe>`` for local SDK/binary servers (e.g. ``bin:dart:mcp-server``)
    """
    raw = entry if isinstance(entry, dict) else {}
    eff_url = (
        url
        or str(raw.get("url") or "")
        or str(raw.get("serverUrl") or "")
        or str(raw.get("httpUrl") or "")
        or str(raw.get("sseUrl") or "")
    ).strip()
    if eff_url:
        fp = _normalize_url_fingerprint(eff_url)
        if fp:
            return fp

    eff_cmd = (command or str(raw.get("command") or "")).strip()
    raw_args = args if args is not None else raw.get("args")
    eff_args = [str(a).strip() for a in (raw_args or []) if str(a).strip()]

    # Check if any arg is a remote MCP URL (e.g. `npx -y mcp-remote@0.18.3 https://mcp.canva.com/mcp`)
    for a in eff_args:
        if a.lower().startswith(("http://", "https://")):
            fp = _normalize_url_fingerprint(a)
            if fp:
                return fp

    if not eff_cmd:
        return ""

    # Unwrap Windows `cmd /c ...` or `powershell -c ...`
    cmd_base = pathlib.PureWindowsPath(eff_cmd).name.lower()
    for ext in (".exe", ".cmd", ".bat"):
        if cmd_base.endswith(ext):
            cmd_base = cmd_base[: -len(ext)]
            break

    if cmd_base == "cmd" and eff_args and eff_args[0].lower() in ("/c", "/k") and len(eff_args) >= 2:
        eff_cmd = eff_args[1]
        eff_args = eff_args[2:]
        cmd_base = pathlib.PureWindowsPath(eff_cmd).name.lower()
        for ext in (".exe", ".cmd", ".bat"):
            if cmd_base.endswith(ext):
                cmd_base = cmd_base[: -len(ext)]
                break

    if cmd_base == "agy-npx":
        cmd_base = "npx"
    elif cmd_base == "agy-node":
        cmd_base = "node"

    if cmd_base in ("npx", "npm"):
        # Handle `-p <pkg>` / `--package <pkg>` / `--package=<pkg>` explicitly before positional fallback
        for i, tok in enumerate(eff_args):
            if tok in ("-p", "--package") and i + 1 < len(eff_args):
                pkg = _strip_npm_version(eff_args[i + 1])
                if pkg:
                    return f"npm:{pkg}"
            if tok.startswith("--package="):
                pkg = _strip_npm_version(tok.split("=", 1)[1])
                if pkg:
                    return f"npm:{pkg}"
        skip_next = False
        skip_words = {"install", "exec", "run", "i", "-y", "--yes", "-g", "-q", "--quiet"}
        for tok in eff_args:
            if skip_next:
                skip_next = False
                continue
            if tok in ("--registry", "--prefix", "--cache", "-c"):
                skip_next = True
                continue
            if tok.startswith("-") or tok.lower() in skip_words:
                continue
            pkg = _strip_npm_version(tok)
            if pkg:
                return f"npm:{pkg}"
        return ""

    if cmd_base in ("uvx", "uv"):
        from_val = ""
        for i, tok in enumerate(eff_args):
            if tok == "--from" and i + 1 < len(eff_args):
                from_val = eff_args[i + 1]
                break
            if tok.startswith("--from="):
                from_val = tok.split("=", 1)[1]
                break
        if from_val:
            gh = extract_github_slug(from_val)
            if gh:
                return f"git:{gh}"
            base = re.split(r"==|>=|<=|~=|!=|@|\[", from_val, maxsplit=1)[0].strip().lower()
            if base:
                return f"pypi:{re.sub(r'[-_.]+', '-', base)}"
        skip_next = False
        skip_words = {"tool", "run", "install", "upgrade", "--upgrade", "--reinstall", "--refresh"}
        for tok in eff_args:
            if skip_next:
                skip_next = False
                continue
            if tok in ("--python", "-p", "--with", "--index-url", "--extra-index-url"):
                skip_next = True
                continue
            if tok.startswith("-") or tok.lower() in skip_words:
                continue
            base = re.split(r"==|>=|<=|~=|!=|@|\[", tok, maxsplit=1)[0].strip().lower()
            if base:
                return f"pypi:{re.sub(r'[-_.]+', '-', base)}"
        return ""

    # Interpreter-launched scripts (avoid false collisions between unrelated `node .../dist/index.js` or `python .../server.py`)
    _INTERPRETERS = frozenset({"node", "python", "python3", "py", "deno", "bun", "ts-node", "tsx", "bash", "sh", "pwsh", "powershell"})
    _GENERIC_ENTRY_FILES = frozenset(
        {"index.js", "index.mjs", "index.cjs", "index.ts", "server.js", "main.js", "cli.js", "server.py", "main.py", "app.py", "__main__.py"}
    )
    _GENERIC_CODE_DIRS = frozenset({"dist", "build", "src", "lib", "bin", "out", "app", "server", "mcp", "scripts"})
    if cmd_base in _INTERPRETERS:
        # Handle `python -m <module>`
        for i, tok in enumerate(eff_args):
            if tok == "-m" and i + 1 < len(eff_args):
                mod = eff_args[i + 1].strip().lower()
                if mod:
                    return f"bin:{cmd_base}:-m:{mod}"
        for tok in eff_args:
            if tok.startswith("-"):
                continue
            norm_tok = tok.replace("\\", "/")
            p_obj = pathlib.PurePosixPath(norm_tok)
            fname = p_obj.name.lower()
            if fname in _GENERIC_ENTRY_FILES:
                # Include nearest non-generic parent folder to distinguish unrelated plugins
                parents = [part.lower() for part in p_obj.parts[:-1] if part and part not in ("/", ".", "..") and not part.endswith(":")]
                distinct = ""
                for part in reversed(parents):
                    if part not in _GENERIC_CODE_DIRS:
                        distinct = part
                        break
                if distinct:
                    return f"bin:{cmd_base}:{distinct}/{fname}"
                return f"bin:{cmd_base}:{norm_tok.lower()}"
            return f"bin:{cmd_base}:{fname}"
        return f"bin:{cmd_base}"

    # Binary + optional subcommand (e.g. `dart mcp-server` or `C:\...\dart.exe mcp-server`)
    sub = ""
    for tok in eff_args:
        if tok.startswith("-"):
            continue
        sub = pathlib.PureWindowsPath(tok).name.lower()
        break
    return f"bin:{cmd_base}:{sub}" if sub else f"bin:{cmd_base}"


def extract_skill_name(skill_md_path: pathlib.Path) -> str:
    """Extract canonical skill identifier from YAML frontmatter `name:`, falling back safely without `skills` collision."""
    try:
        head = skill_md_path.read_text(encoding="utf-8", errors="replace")[:4096]
    except OSError:
        head = ""

    m_fm = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", head, flags=re.DOTALL)
    if m_fm:
        for line in m_fm.group(1).splitlines():
            m_name = re.match(r"^[ \t]*name[ \t]*:[ \t]*(.+?)[ \t]*$", line)
            if m_name:
                raw_val = m_name.group(1).strip().strip('"').strip("'").strip()
                if raw_val:
                    return re.sub(r"\s+", "-", raw_val.lower())

    parent_name = skill_md_path.parent.name.strip().lower()
    if parent_name and parent_name not in _GENERIC_SKILL_PARENTS:
        return re.sub(r"\s+", "-", parent_name)

    # Avoid false collision when layout is `<plugin>/skills/SKILL.md`
    grandparent_name = skill_md_path.parent.parent.name.strip().lower()
    if grandparent_name and grandparent_name not in _GENERIC_SKILL_PARENTS:
        return re.sub(r"\s+", "-", grandparent_name)
    return ""


def _read_json_file_ro(path: pathlib.Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace").strip()
        if not raw:
            return {}
        doc = json.loads(raw)
        return doc if isinstance(doc, dict) else {}
    except Exception:
        return {}


def _read_agy_disabled_plugins_ro(home: pathlib.Path) -> set[str]:
    """Strictly read-only inspection of `~/.gemini/config/config.json` for disabled plugins."""
    doc = _read_json_file_ro(home / ".gemini" / "config" / "config.json")
    disabled: set[str] = set()
    plugs = doc.get("plugins")
    if isinstance(plugs, dict):
        for k, v in plugs.items():
            if isinstance(v, dict) and v.get("enabled") is False:
                disabled.add(str(k).strip().lower())
    elif isinstance(plugs, list):
        for item in plugs:
            if isinstance(item, dict) and item.get("enabled") is False and item.get("name"):
                disabled.add(str(item["name"]).strip().lower())
    dis_list = doc.get("disabledPlugins")
    if isinstance(dis_list, list):
        for k in dis_list:
            if k:
                disabled.add(str(k).strip().lower())
    return disabled


def _read_claude_disabled_plugins_ro(home: pathlib.Path) -> set[str]:
    """Strictly read-only inspection of `~/.claude/settings.json` for disabled plugins."""
    doc = _read_json_file_ro(home / ".claude" / "settings.json")
    disabled: set[str] = set()
    en_map = doc.get("enabledPlugins")
    if isinstance(en_map, dict):
        for k, v in en_map.items():
            if v is False:
                sk = str(k).strip().lower()
                disabled.add(sk)
                if "@" in sk:
                    disabled.add(sk.split("@", 1)[0])
    return disabled


def _is_aiconomy_managed_plugin_dir(plugin_dir: pathlib.Path, plugin_meta: dict[str, Any]) -> bool:
    if (plugin_dir / _AGY_SKILL_MARKER).is_file():
        return True
    if plugin_dir.name.lower() in _AICONOMY_MANAGED_PLUGIN_DIRS:
        return True
    desc = str(plugin_meta.get("description") or "").lower()
    if any(
        marker in desc
        for marker in (
            "managed by aiconomy",
            "managed selectively by aiconomy",
            "aiconomy tarafından",
            "ai araç merkezi",
            "ai-arac-merkezi",
        )
    ):
        return True
    return False


def _extract_plugin_mcp_servers(plugin_dir: pathlib.Path, plugin_meta: dict[str, Any]) -> dict[str, dict[str, Any]]:
    servers: dict[str, dict[str, Any]] = {}
    for container in (plugin_meta.get("mcpServers"), plugin_meta.get("servers")):
        if isinstance(container, dict):
            for k, v in container.items():
                if isinstance(v, dict):
                    servers[str(k)] = v

    for fname in ("mcp_config.json", ".mcp.json", "mcp.json", "server.json"):
        doc = _read_json_file_ro(plugin_dir / fname)
        if not doc:
            continue
        for container_key in ("mcpServers", "servers"):
            sub = doc.get(container_key)
            if isinstance(sub, dict):
                for k, v in sub.items():
                    if isinstance(v, dict):
                        servers[str(k)] = v
        if fname == "server.json":
            srv_key = str(doc.get("name") or plugin_dir.name).strip() or plugin_dir.name
            if "/" in srv_key:
                srv_key = srv_key.rsplit("/", 1)[-1]
            remotes = doc.get("remotes")
            if isinstance(remotes, list):
                for rem in remotes:
                    if isinstance(rem, dict) and str(rem.get("url") or "").strip():
                        servers.setdefault(srv_key, {"url": str(rem["url"]).strip()})
            pkgs = doc.get("packages")
            if isinstance(pkgs, list):
                for pkg in pkgs:
                    if not isinstance(pkg, dict):
                        continue
                    reg = str(pkg.get("registryType") or pkg.get("registry_type") or "").strip().lower()
                    ident = str(pkg.get("identifier") or pkg.get("name") or "").strip()
                    if not ident:
                        continue
                    if reg == "npm":
                        servers.setdefault(srv_key, {"command": "npx", "args": ["-y", ident]})
                    elif reg in ("pypi", "python"):
                        servers.setdefault(srv_key, {"command": "uvx", "args": [ident]})
        # Some Claude plugins put server keys directly at root of `.mcp.json`
        elif "mcpServers" not in doc and "servers" not in doc:
            for k, v in doc.items():
                if isinstance(v, dict) and any(
                    fld in v for fld in ("command", "url", "serverUrl", "httpUrl", "type")
                ):
                    servers[str(k)] = v
    return servers


def _collect_plugin_skills(plugin_dir: pathlib.Path) -> list[tuple[str, pathlib.Path]]:
    out: list[tuple[str, pathlib.Path]] = []
    seen_paths: set[str] = set()
    try:
        for md in sorted(plugin_dir.rglob("SKILL.md")):
            rel_parts = {p.lower() for p in md.relative_to(plugin_dir).parts[:-1]}
            if rel_parts & _IGNORED_SKILL_SUBDIRS:
                continue
            key_p = os.path.normcase(str(md))
            if key_p in seen_paths:
                continue
            seen_paths.add(key_p)
            sname = extract_skill_name(md)
            if sname:
                out.append((sname, md))
    except OSError:
        pass
    return out


def _read_plugin_meta_ro(plugin_dir: pathlib.Path) -> dict[str, Any]:
    for cand in (
        plugin_dir / "plugin.json",
        plugin_dir / ".claude-plugin" / "plugin.json",
        plugin_dir / "gemini-extension.json",
        plugin_dir / "server.json",
    ):
        if cand.is_file():
            meta = _read_json_file_ro(cand)
            if meta:
                return meta
    return {}


def _extract_plugin_repo_slug(plugin_dir: pathlib.Path, plugin_meta: dict[str, Any]) -> str:
    for fld in ("repository", "homepage", "repo_url", "url"):
        val = plugin_meta.get(fld)
        if isinstance(val, dict):
            val = val.get("url") or ""
        slug = extract_github_slug(str(val or ""))
        if slug:
            return slug
    git_cfg = plugin_dir / ".git" / "config"
    if git_cfg.is_file():
        try:
            slug = extract_github_slug(git_cfg.read_text(encoding="utf-8", errors="ignore"))
            if slug:
                return slug
        except OSError:
            pass
    return ""


def _scan_plugin_root_dir(
    editor: str,
    plugins_root: pathlib.Path,
    disabled_ids: set[str],
) -> list[NativePluginEntry]:
    entries: list[NativePluginEntry] = []
    if not plugins_root.is_dir():
        return entries
    try:
        children = sorted(p for p in plugins_root.iterdir() if p.is_dir())
    except OSError:
        return entries

    for pdir in children:
        if pdir.name.startswith(".") or pdir.name.lower() in ("cache", "marketplaces", "node_modules"):
            continue
        meta = _read_plugin_meta_ro(pdir)
        pid = str(meta.get("name") or pdir.name).strip()
        is_disabled = (pdir.name.lower() in disabled_ids) or (pid.lower() in disabled_ids) or (meta.get("enabled") is False)
        is_managed = _is_aiconomy_managed_plugin_dir(pdir, meta)
        mcps = _extract_plugin_mcp_servers(pdir, meta)
        fps = {k: extract_mcp_fingerprint(v) for k, v in mcps.items()}
        skills = _collect_plugin_skills(pdir)
        entries.append(
            NativePluginEntry(
                editor=editor,
                plugin_id=pid,
                display_name=str(meta.get("displayName") or pid),
                plugin_dir=pdir,
                enabled=not is_disabled,
                is_aiconomy_managed=is_managed,
                repo_slug=_extract_plugin_repo_slug(pdir, meta),
                mcp_servers=mcps,
                mcp_fingerprints=fps,
                skills=skills,
            )
        )
    return entries


def _scan_claude_cache_plugins(
    home: pathlib.Path,
    disabled_ids: set[str],
) -> list[NativePluginEntry]:
    """Scan Claude Code plugin cache (`~/.claude/plugins/cache/<marketplace>/<plugin>/<ver>`)."""
    cache_root = home / ".claude" / "plugins" / "cache"
    if not cache_root.is_dir():
        return []
    entries: list[NativePluginEntry] = []
    seen_ids: set[str] = set()
    try:
        for mkt_dir in sorted(p for p in cache_root.iterdir() if p.is_dir()):
            for plug_dir in sorted(p for p in mkt_dir.iterdir() if p.is_dir()):
                ver_dirs = sorted((p for p in plug_dir.iterdir() if p.is_dir()), reverse=True)
                target = ver_dirs[0] if ver_dirs else plug_dir
                meta = _read_plugin_meta_ro(target)
                pid = str(meta.get("name") or plug_dir.name).strip()
                if pid.lower() in seen_ids:
                    continue
                seen_ids.add(pid.lower())
                full_key = f"{pid.lower()}@{mkt_dir.name.lower()}"
                is_disabled = (pid.lower() in disabled_ids) or (full_key in disabled_ids)
                mcps = _extract_plugin_mcp_servers(target, meta)
                fps = {k: extract_mcp_fingerprint(v) for k, v in mcps.items()}
                skills = _collect_plugin_skills(target)
                entries.append(
                    NativePluginEntry(
                        editor="CLD",
                        plugin_id=pid,
                        display_name=str(meta.get("displayName") or pid),
                        plugin_dir=target,
                        enabled=not is_disabled,
                        is_aiconomy_managed=_is_aiconomy_managed_plugin_dir(target, meta),
                        repo_slug=_extract_plugin_repo_slug(target, meta),
                        mcp_servers=mcps,
                        mcp_fingerprints=fps,
                        skills=skills,
                    )
                )
    except OSError:
        pass
    return entries


def _scan_unmanaged_global_skills(
    editor: str,
    skills_root: pathlib.Path,
    aiconomy_skill_tool_ids: set[str],
) -> list[tuple[str, str, pathlib.Path]]:
    """Return `(source_label, skill_name, skill_md_path)` for unmanaged global skills (excluding AIconomy & disabled)."""
    out: list[tuple[str, str, pathlib.Path]] = []
    if not skills_root.is_dir():
        return out
    try:
        for child in sorted(skills_root.iterdir()):
            if not child.is_dir():
                continue
            low_name = child.name.lower()
            if low_name in _IGNORED_SKILL_SUBDIRS:
                continue
            if (child / _AGY_SKILL_MARKER).is_file():
                continue
            if low_name in aiconomy_skill_tool_ids:
                continue
            for md in sorted(child.rglob("SKILL.md")):
                rel_parts = {p.lower() for p in md.relative_to(child).parts[:-1]}
                if rel_parts & _IGNORED_SKILL_SUBDIRS:
                    continue
                sname = extract_skill_name(md)
                if sname:
                    out.append((f"global:{child.name}", sname, md))
    except OSError:
        pass
    return out


def _scan_external_mcp_configs(
    home: pathlib.Path,
    tools: list[ToolSpec],
    data_dir: pathlib.Path | None,
) -> list[ExternalMcpEntry]:
    ledger = _load_managed_ledger(data_dir) if data_dir is not None else {}
    ws_tools = [t for t in tools if getattr(t, "in_workspace", True)]
    active_by_key: dict[str, ToolSpec] = {t.mcp_server_key: t for t in ws_tools if t.mcp_server_key and t.enabled}
    all_ws_by_key: dict[str, ToolSpec] = {t.mcp_server_key: t for t in ws_tools if t.mcp_server_key}

    entries: list[ExternalMcpEntry] = []

    def _is_managed(cfg_path: pathlib.Path, srv_key: str, raw_entry: dict[str, Any]) -> bool:
        cfg_norm = os.path.normcase(str(cfg_path.resolve()))
        tracked_keys = ledger.get(cfg_norm, set())
        if srv_key in tracked_keys and srv_key in active_by_key:
            return True
        if _entry_looks_aiconomy_managed(srv_key, raw_entry, active_by_key):
            return True
        # Also recognize direct bridge entries even if tool was temporarily toggled
        cmd_s = str(raw_entry.get("command") or "").lower()
        args_j = " ".join(str(a).lower() for a in (raw_entry.get("args") or []))
        if "aiconomy-bridge" in cmd_s or "--mcp-exec" in args_j:
            return True
        if srv_key in tracked_keys and _entry_looks_aiconomy_managed(srv_key, raw_entry, all_ws_by_key):
            return True
        return False

    json_targets = [
        ("AGY", home / ".gemini" / "config" / "mcp_config.json"),
        ("CLD", home / ".claude.json"),
        ("CUR", home / ".cursor" / "mcp.json"),
    ]
    for ed, cfg_path in json_targets:
        doc = _read_json_file_ro(cfg_path)
        servers = doc.get("mcpServers")
        if not isinstance(servers, dict):
            continue
        for srv_key, raw_entry in servers.items():
            if not isinstance(raw_entry, dict):
                continue
            if raw_entry.get("disabled") is True or raw_entry.get("enabled") is False:
                continue
            entries.append(
                ExternalMcpEntry(
                    editor=ed,
                    config_path=cfg_path,
                    config_format="json",
                    server_key=str(srv_key),
                    normalized_name=normalize_server_name(str(srv_key)),
                    fingerprint=extract_mcp_fingerprint(raw_entry),
                    raw_entry=raw_entry,
                    is_aiconomy_managed=_is_managed(cfg_path, str(srv_key), raw_entry),
                )
            )

    codex_cfg = home / ".codex" / "config.toml"
    if codex_cfg.is_file():
        try:
            doc_toml = tomllib.loads(codex_cfg.read_text(encoding="utf-8-sig", errors="replace"))
        except Exception:
            doc_toml = {}
        mcp_tbl = doc_toml.get("mcp_servers")
        if isinstance(mcp_tbl, dict):
            for srv_key, raw_entry in mcp_tbl.items():
                if not isinstance(raw_entry, dict):
                    continue
                if raw_entry.get("enabled") is False:
                    continue
                entries.append(
                    ExternalMcpEntry(
                        editor="CDX",
                        config_path=codex_cfg,
                        config_format="toml",
                        server_key=str(srv_key),
                        normalized_name=normalize_server_name(str(srv_key)),
                        fingerprint=extract_mcp_fingerprint(raw_entry),
                        raw_entry=raw_entry,
                        is_aiconomy_managed=_is_managed(codex_cfg, str(srv_key), raw_entry),
                    )
                )

    return entries


def _tool_effective_fingerprints(tool: ToolSpec) -> set[str]:
    fps: set[str] = set()
    if tool.mcp_command or tool.mcp_args:
        fp = extract_mcp_fingerprint(command=tool.mcp_command, args=list(tool.mcp_args or []))
        if fp:
            fps.add(fp)
    if supports_oauth(tool.id):
        ospec = get_oauth_spec(tool.id)
        if ospec and ospec.remote_mcp_url:
            fp_o = extract_mcp_fingerprint(url=ospec.remote_mcp_url)
            if fp_o:
                fps.add(fp_o)
    if tool.health_url:
        fp_h = extract_mcp_fingerprint(url=tool.health_url)
        if fp_h:
            fps.add(fp_h)
    return fps


def _tool_local_skill_names(
    tool: ToolSpec,
    home: pathlib.Path,
    managed_plugins: list[NativePluginEntry] | None = None,
) -> set[str]:
    """Dynamically collect active local SKILL.md names owned by an AIconomy skill/rule tool without hardcoded tool IDs."""
    names: set[str] = set()
    id_variants = {tool.id.lower(), tool.id.lower().replace("_", "-"), tool.id.lower().replace("-", "_")}
    norm_id = normalize_server_name(tool.id)
    repo_slug = extract_github_slug(tool.repo_url)
    raw_dis = getattr(tool, "disabled_subskills", None) or []
    disabled_sub = {str(s).strip().lower() for s in raw_dis if str(s).strip()} | {
        _sanitize_skill_folder_name(str(s)).lower() for s in raw_dis if str(s).strip()
    }

    def _add_skills_from_dir(root_dir: pathlib.Path) -> None:
        for sn, md_path in _collect_plugin_skills(root_dir):
            parent_id = _sanitize_skill_folder_name(md_path.parent.name).lower()
            if "__" in parent_id:
                parent_id = parent_id.split("__", 1)[1]
            if disabled_sub and (sn.lower() in disabled_sub or parent_id in disabled_sub):
                continue
            names.add(sn)

    # 1. `~/.agents/skills/<id>`, `~/.agents/skills_disabled/<id>` (AGY-only master), and AIconomy-marked `<id>__*` mirrors
    for skills_container in (home / ".agents" / "skills", home / ".agents" / "skills_disabled"):
        if not skills_container.is_dir():
            continue
        for variant in id_variants:
            src_dir = skills_container / variant
            if src_dir.is_dir():
                _add_skills_from_dir(src_dir)
    for mirror_root in (home / ".agents" / "skills", home / ".gemini" / "config" / "skills"):
        if not mirror_root.is_dir():
            continue
        try:
            for child in mirror_root.iterdir():
                if not child.is_dir():
                    continue
                low_c = child.name.lower()
                if any(low_c.startswith(f"{v}__") for v in id_variants) and (child / _AGY_SKILL_MARKER).is_file():
                    _add_skills_from_dir(child)
        except OSError:
            pass

    # 2. Any already-discovered AIconomy-managed plugin directory matching this tool dynamically by ID/slug/repo
    for mp in managed_plugins or []:
        mp_norm = normalize_server_name(mp.plugin_id)
        if (
            mp.plugin_id.lower() in id_variants
            or mp.plugin_dir.name.lower() in id_variants
            or (norm_id and mp_norm == norm_id)
            or (repo_slug and mp.repo_slug and mp.repo_slug == repo_slug)
        ):
            for sn, md_path in mp.skills:
                parent_id = _sanitize_skill_folder_name(md_path.parent.name).lower()
                if disabled_sub and (sn.lower() in disabled_sub or parent_id in disabled_sub):
                    continue
                names.add(sn)
    return names


def scan_duplicate_configs_and_bloat(
    tools: list[ToolSpec],
    *,
    home_dir: pathlib.Path | None = None,
    data_dir: pathlib.Path | None = None,
    lang: str = "en",
    skill_threshold: int = EXCESSIVE_NATIVE_SKILLS_THRESHOLD,
) -> DuplicateScanReport:
    """Dynamically scan all installed AI editors for duplicate MCP configs, AIconomy overlaps, and context bloat.

    100% read-only; never modifies any file on disk.
    """
    is_tr = lang == "tr"
    home = home_dir or pathlib.Path.home()

    aiconomy_skill_tool_ids: set[str] = set()
    for t in tools:
        is_active_or_installed = bool(
            getattr(t, "installed", False) or (getattr(t, "in_workspace", False) and t.enabled)
        )
        if is_active_or_installed and getattr(t, "kind", "") in ("skill_pack", "rule"):
            tid_low = t.id.lower()
            aiconomy_skill_tool_ids.add(tid_low)
            aiconomy_skill_tool_ids.add(tid_low.replace("_", "-"))
            aiconomy_skill_tool_ids.add(tid_low.replace("-", "_"))

    # 1. Read-only discovery of active native plugins across all 4 editors
    agy_disabled = _read_agy_disabled_plugins_ro(home)
    cld_disabled = _read_claude_disabled_plugins_ro(home)

    editor_plugin_roots: dict[str, pathlib.Path] = {
        "AGY": home / ".gemini" / "config" / "plugins",
        "CLD": home / ".claude" / "plugins",
        "CUR": home / ".cursor" / "plugins",
        "CDX": home / ".codex" / "plugins",
    }

    native_plugins: list[NativePluginEntry] = []
    native_plugins.extend(_scan_plugin_root_dir("AGY", editor_plugin_roots["AGY"], agy_disabled))
    native_plugins.extend(_scan_plugin_root_dir("CLD", editor_plugin_roots["CLD"], cld_disabled))
    native_plugins.extend(_scan_claude_cache_plugins(home, cld_disabled))
    native_plugins.extend(_scan_plugin_root_dir("CUR", editor_plugin_roots["CUR"], set()))
    native_plugins.extend(_scan_plugin_root_dir("CDX", editor_plugin_roots["CDX"], set()))

    managed_plugins = [p for p in native_plugins if p.is_aiconomy_managed]
    active_native = [p for p in native_plugins if p.enabled and not p.is_aiconomy_managed]

    # Global unmanaged skills per editor
    global_skills_by_editor: dict[str, list[tuple[str, str, pathlib.Path]]] = {
        "AGY": _scan_unmanaged_global_skills("AGY", home / ".gemini" / "config" / "skills", aiconomy_skill_tool_ids),
        "CLD": _scan_unmanaged_global_skills("CLD", home / ".claude" / "skills", aiconomy_skill_tool_ids),
        "CUR": _scan_unmanaged_global_skills("CUR", home / ".cursor" / "skills", aiconomy_skill_tool_ids),
        "CDX": _scan_unmanaged_global_skills("CDX", home / ".codex" / "skills", aiconomy_skill_tool_ids),
    }

    # 2. Read-only scan of external MCP configs
    external_mcps = _scan_external_mcp_configs(home, tools, data_dir)

    issues: list[DuplicateIssue] = []

    # ------------------------------------------------------------------
    # CATEGORY 1: Direct External Config <-> Native Plugin OR Active AIconomy Tool Conflict
    # ------------------------------------------------------------------
    emitted_cat1_ext: set[tuple[str, str]] = set()
    for ext in external_mcps:
        if ext.is_aiconomy_managed:
            continue
        for plug in active_native:
            if plug.editor != ext.editor or not plug.mcp_servers:
                continue
            matched_native_key = ""
            for nk, nfp in plug.mcp_fingerprints.items():
                if ext.fingerprint and nfp and ext.fingerprint == nfp:
                    matched_native_key = nk
                    break
                if ext.normalized_name and ext.normalized_name == normalize_server_name(nk):
                    matched_native_key = nk
                    break
            if not matched_native_key and ext.normalized_name and ext.normalized_name == normalize_server_name(plug.plugin_id):
                matched_native_key = next(iter(plug.mcp_servers.keys()))
            if not matched_native_key:
                continue

            est_tok = DEFAULT_MCP_ESTIMATED_TOKENS
            title = (
                f"[{ext.editor}] Doğrudan Config Çakışması: {ext.server_key} ↔ plugin:{plug.plugin_id}"
                if is_tr
                else f"[{ext.editor}] Direct Config Conflict: {ext.server_key} ↔ plugin:{plug.plugin_id}"
            )
            detail = (
                f"'{ext.config_path.name}' içindeki '{ext.server_key}' MCP kaydı, aktif native '{plug.display_name}' "
                f"eklentisinin '{matched_native_key}' sunucusuyla birebir çakışıyor (2x şema yükü)."
                if is_tr
                else f"External MCP entry '{ext.server_key}' in '{ext.config_path.name}' duplicates active native plugin "
                f"'{plug.display_name}' ('{matched_native_key}'), causing 2x tool schema burn."
            )
            issues.append(
                DuplicateIssue(
                    issue_id=f"cat1:{ext.editor}:{ext.server_key}:{plug.plugin_id}",
                    category="direct_config_conflict",
                    editor=ext.editor,
                    title=title,
                    detail=detail,
                    wasted_tokens_est=est_tok,
                    config_path=str(ext.config_path),
                    config_format=ext.config_format,
                    server_key=ext.server_key,
                    native_plugin_id=plug.plugin_id,
                    native_plugin_dir=str(plug.plugin_dir),
                    occurrence_count=2,
                )
            )
            emitted_cat1_ext.add((ext.editor, ext.server_key))
            break

    active_ws_tools = [t for t in tools if getattr(t, "in_workspace", True) and t.enabled]

    # Category 1b: Unmanaged manual entry in external MCP config duplicating an active AIconomy MCP tool
    for ext in external_mcps:
        if ext.is_aiconomy_managed or (ext.editor, ext.server_key) in emitted_cat1_ext:
            continue
        for tool in active_ws_tools:
            if not tool.clients.get(ext.editor, False):
                continue
            t_fps = _tool_effective_fingerprints(tool)
            if not tool.mcp_server_key and not t_fps:
                continue
            t_norms = {
                n for n in (normalize_server_name(tool.mcp_server_key), normalize_server_name(tool.id)) if n
            }
            matched = bool(ext.fingerprint and ext.fingerprint in t_fps) or bool(
                ext.normalized_name and ext.normalized_name in t_norms
            )
            if not matched:
                continue
            # When AIconomy is running passive/offline and the user's config holds the exact same server_key,
            # AIconomy's own sync manages that key; flag when key differs OR ledger already tracks AIconomy's separate key.
            if ext.server_key == tool.mcp_server_key:
                continue
            est_tok = max(int(getattr(tool, "schema_tokens", 0) or 0), DEFAULT_MCP_ESTIMATED_TOKENS)
            title = (
                f"[{ext.editor}] Doğrudan Config ↔ AIconomy Çakışması: {ext.server_key} ↔ {tool.name}"
                if is_tr
                else f"[{ext.editor}] Direct Config ↔ AIconomy Conflict: {ext.server_key} ↔ {tool.name}"
            )
            detail = (
                f"'{ext.config_path.name}' içindeki harici '{ext.server_key}' kaydı, AIconomy'de aktif olan "
                f"'{tool.name}' aracıyla aynı MCP sunucusunu 2 kez yüklüyor."
                if is_tr
                else f"Unmanaged entry '{ext.server_key}' in '{ext.config_path.name}' duplicates active AIconomy tool "
                f"'{tool.name}', loading the same MCP server twice."
            )
            issues.append(
                DuplicateIssue(
                    issue_id=f"cat1_aic:{ext.editor}:{ext.server_key}:{tool.id}",
                    category="direct_config_conflict",
                    editor=ext.editor,
                    title=title,
                    detail=detail,
                    wasted_tokens_est=est_tok,
                    config_path=str(ext.config_path),
                    config_format=ext.config_format,
                    server_key=ext.server_key,
                    aiconomy_tool_id=tool.id,
                    aiconomy_tool_name=tool.name,
                    occurrence_count=2,
                )
            )
            emitted_cat1_ext.add((ext.editor, ext.server_key))
            break

    # ------------------------------------------------------------------
    # CATEGORY 2: Active AIconomy Tool <-> Active Native Plugin Conflict
    # ------------------------------------------------------------------
    seen_cat2: set[tuple[str, str, str]] = set()
    for tool in active_ws_tools:
        t_fps = _tool_effective_fingerprints(tool)
        t_norm_keys = {
            k
            for k in (normalize_server_name(tool.mcp_server_key), normalize_server_name(tool.id))
            if k
        }
        t_repo_slug = extract_github_slug(tool.repo_url)
        is_skill_tool = tool.kind in ("skill_pack", "rule")
        t_skill_names = _tool_local_skill_names(tool, home, managed_plugins) if is_skill_tool else set()

        for plug in active_native:
            if not tool.clients.get(plug.editor, False):
                continue
            dedupe_key = (plug.editor, tool.id, plug.plugin_id)
            if dedupe_key in seen_cat2:
                continue

            match_reason = ""
            # 1) Fingerprint match
            if t_fps:
                for nk, nfp in plug.mcp_fingerprints.items():
                    if nfp and nfp in t_fps:
                        match_reason = f"fingerprint ({nfp})"
                        break
            # 2) Normalized MCP server name match
            if not match_reason and tool.mcp_server_key and plug.mcp_servers:
                norm_t_mcp = normalize_server_name(tool.mcp_server_key)
                for nk in plug.mcp_servers:
                    if norm_t_mcp and norm_t_mcp == normalize_server_name(nk):
                        match_reason = f"server '{nk}'"
                        break
            # 3) GitHub repo slug match (for MCP tools, only match native plugins that actually register an MCP server)
            if (
                not match_reason
                and t_repo_slug
                and plug.repo_slug
                and t_repo_slug == plug.repo_slug
                and (is_skill_tool or bool(plug.mcp_servers))
            ):
                match_reason = f"repo {t_repo_slug}"
            # 4) Skill pack name / SKILL.md overlap
            if not match_reason and is_skill_tool:
                plug_skill_names = {sn for sn, _p in plug.skills}
                overlap = sorted(t_skill_names & plug_skill_names)
                if overlap:
                    match_reason = f"SKILL.md ({', '.join(overlap[:3])})"
                elif normalize_server_name(plug.plugin_id) in t_norm_keys:
                    match_reason = f"plugin '{plug.plugin_id}'"
            # 5) MCP tool with matching plugin id (when plugin provides an MCP or skills for that exact service)
            if not match_reason and tool.mcp_server_key and plug.mcp_servers:
                if normalize_server_name(plug.plugin_id) == normalize_server_name(tool.mcp_server_key):
                    match_reason = f"plugin '{plug.plugin_id}'"

            if not match_reason:
                continue

            seen_cat2.add(dedupe_key)
            est_tok = max(int(getattr(tool, "schema_tokens", 0) or 0), 500)
            title = (
                f"[{plug.editor}] AIconomy ↔ Editör Çakışması: {tool.name} ↔ {plug.display_name}"
                if is_tr
                else f"[{plug.editor}] AIconomy ↔ Editor Overlap: {tool.name} ↔ {plug.display_name}"
            )
            detail = (
                f"'{tool.name}' hem AIconomy'de açık hem de {plug.editor} editörünün '{plug.display_name}' eklentisi aktif "
                f"(eşleşme: {match_reason}). Aynı araç şeması bağlama 2 kez yüklenir."
                if is_tr
                else f"'{tool.name}' is enabled in AIconomy while {plug.editor} editor plugin '{plug.display_name}' is also "
                f"active (matched by {match_reason}), doubling context token cost."
            )
            issues.append(
                DuplicateIssue(
                    issue_id=f"cat2:{plug.editor}:{tool.id}:{plug.plugin_id}",
                    category="aiconomy_native_conflict",
                    editor=plug.editor,
                    title=title,
                    detail=detail,
                    wasted_tokens_est=est_tok,
                    aiconomy_tool_id=tool.id,
                    aiconomy_tool_name=tool.name,
                    native_plugin_id=plug.plugin_id,
                    native_plugin_dir=str(plug.plugin_dir),
                    occurrence_count=2,
                    native_plugin_targets=[_plugin_target_dict(plug)],
                )
            )

    # ------------------------------------------------------------------
    # CATEGORY 3: Intra-Editor Native Duplication (2x-4x) & Skill Bloat
    # ------------------------------------------------------------------
    native_skill_counts: dict[str, int] = {}
    editors_with_native = sorted({p.editor for p in active_native} | {ed for ed, g in global_skills_by_editor.items() if g})

    for ed in editors_with_native:
        ed_plugins = [p for p in active_native if p.editor == ed]
        ed_plug_by_id = {p.plugin_id: p for p in ed_plugins}
        ed_global_skills = global_skills_by_editor.get(ed, [])
        ed_plugins_root = editor_plugin_roots.get(ed)
        ed_plugins_dir_str = str(ed_plugins_root) if (ed_plugins_root is not None and ed_plugins_root.is_dir()) else ""

        # 3a. Duplicate MCPs across >=2 active native plugins
        mcp_sources: dict[str, list[str]] = {}
        mcp_labels: dict[str, str] = {}
        for p in ed_plugins:
            seen_in_plugin: set[str] = set()
            for nk, nfp in p.mcp_fingerprints.items():
                key_id = nfp or f"name:{normalize_server_name(nk)}"
                if not key_id or key_id in seen_in_plugin:
                    continue
                seen_in_plugin.add(key_id)
                mcp_sources.setdefault(key_id, []).append(p.plugin_id)
                mcp_labels.setdefault(key_id, nk)

        for key_id, srcs in sorted(mcp_sources.items()):
            if len(srcs) < 2:
                continue
            lbl = mcp_labels.get(key_id, key_id)
            occ = len(srcs)
            est_tok = (occ - 1) * DEFAULT_MCP_ESTIMATED_TOKENS
            title = (
                f"[{ed}] Editör İçi {occ}x Tekrarlanan MCP: {lbl}"
                if is_tr
                else f"[{ed}] {occ}x Duplicated Editor MCP: {lbl}"
            )
            detail = (
                f"'{lbl}' MCP sunucusu {occ} farklı aktif editör eklentisinde tanımlı: {', '.join(srcs)}."
                if is_tr
                else f"MCP server '{lbl}' is registered across {occ} active editor plugins: {', '.join(srcs)}."
            )
            issues.append(
                DuplicateIssue(
                    issue_id=f"cat3_mcp:{ed}:{key_id}",
                    category="intra_editor_bloat",
                    editor=ed,
                    title=title,
                    detail=detail,
                    wasted_tokens_est=est_tok,
                    native_plugin_dir=ed_plugins_dir_str,
                    occurrence_count=occ,
                    native_plugin_targets=[_plugin_target_dict(ed_plug_by_id[s]) for s in srcs if s in ed_plug_by_id],
                )
            )

        # 3b. Duplicate SKILL.md names across >=2 native plugins / unmanaged global skills
        skill_sources: dict[str, list[str]] = {}
        total_skills = 0
        for p in ed_plugins:
            seen_sk_in_plug: set[str] = set()
            for sname, _path in p.skills:
                total_skills += 1
                if sname not in seen_sk_in_plug:
                    seen_sk_in_plug.add(sname)
                    skill_sources.setdefault(sname, []).append(p.plugin_id)
        for src_lbl, sname, _path in ed_global_skills:
            total_skills += 1
            if src_lbl not in skill_sources.get(sname, []):
                skill_sources.setdefault(sname, []).append(src_lbl)

        native_skill_counts[ed] = total_skills

        # Group duplicate skills that share the exact same set of active sources into one clean card
        grouped_skills: dict[tuple[str, ...], list[str]] = {}
        for sname, srcs in sorted(skill_sources.items()):
            if len(srcs) < 2:
                continue
            src_key = tuple(sorted(srcs))
            grouped_skills.setdefault(src_key, []).append(sname)

        for src_key, snames in sorted(grouped_skills.items()):
            srcs = list(src_key)
            occ = len(srcs)
            n_sk = len(snames)
            est_tok = n_sk * (occ - 1) * DEFAULT_SKILL_ESTIMATED_TOKENS
            shown_names = ", ".join(snames[:4]) + (f" +{n_sk - 4}" if n_sk > 4 else "")
            if n_sk == 1:
                sname = snames[0]
                issue_id = f"cat3_skill:{ed}:{sname}"
                title = (
                    f"[{ed}] Editör İçi {occ}x Tekrarlanan Yetenek: {sname}"
                    if is_tr
                    else f"[{ed}] {occ}x Duplicated Editor Skill: {sname}"
                )
                detail = (
                    f"'{sname}' yeteneği {occ} farklı kaynakta aktif: {', '.join(srcs)}."
                    if is_tr
                    else f"Skill '{sname}' is loaded from {occ} active sources: {', '.join(srcs)}."
                )
            else:
                issue_id = f"cat3_skills:{ed}:{'+'.join(srcs)}"
                title = (
                    f"[{ed}] Editör İçi {occ}x Tekrarlanan {n_sk} Ortak Yetenek ({shown_names})"
                    if is_tr
                    else f"[{ed}] {occ}x Duplicated {n_sk} Shared Editor Skills ({shown_names})"
                )
                detail = (
                    f"{n_sk} ortak yetenek ({shown_names}) aynı {occ} kaynakta tekrarlanıyor: {', '.join(srcs)}."
                    if is_tr
                    else f"{n_sk} shared skills ({shown_names}) are duplicated across the same {occ} sources: {', '.join(srcs)}."
                )
            issues.append(
                DuplicateIssue(
                    issue_id=issue_id,
                    category="intra_editor_bloat",
                    editor=ed,
                    title=title,
                    detail=detail,
                    wasted_tokens_est=est_tok,
                    native_plugin_dir=ed_plugins_dir_str,
                    occurrence_count=occ,
                    native_plugin_targets=[_plugin_target_dict(ed_plug_by_id[s]) for s in srcs if s in ed_plug_by_id],
                )
            )

        # 3c. Excessive total active native skills threshold
        if total_skills > skill_threshold:
            extra_cnt = total_skills - skill_threshold
            est_tok = extra_cnt * DEFAULT_SKILL_ESTIMATED_TOKENS
            title = (
                f"[{ed}] Aşırı Aktif Editör Yeteneği ({total_skills} > {skill_threshold})"
                if is_tr
                else f"[{ed}] Excessive Active Editor Skills ({total_skills} > {skill_threshold})"
            )
            detail = (
                f"{ed} editöründe {total_skills} aktif eklenti yeteneği tespit edildi (önerilen eşik: {skill_threshold}). "
                f"Kullanmadığınız editör eklentilerini kapatarak bağlam penceresini rahatlatabilirsiniz."
                if is_tr
                else f"Detected {total_skills} active editor plugin skills in {ed} (recommended threshold: {skill_threshold}). "
                f"Disabling unused editor plugins reduces system-prompt context bloat."
            )
            heaviest = sorted(
                [p for p in ed_plugins if p.skills or p.mcp_servers],
                key=lambda x: (len(x.skills) + len(x.mcp_servers) * 5, x.plugin_id.lower()),
                reverse=True,
            )
            issues.append(
                DuplicateIssue(
                    issue_id=f"cat3_bloat:{ed}",
                    category="intra_editor_bloat",
                    editor=ed,
                    title=title,
                    detail=detail,
                    wasted_tokens_est=est_tok,
                    native_plugin_dir=ed_plugins_dir_str,
                    occurrence_count=total_skills,
                    native_plugin_targets=[_plugin_target_dict(p) for p in heaviest],
                )
            )

    total_wasted = sum(max(0, int(i.wasted_tokens_est)) for i in issues)
    active_native_dicts = [
        _plugin_target_dict(p)
        for p in sorted(
            active_native,
            key=lambda x: (len(x.skills) + len(x.mcp_servers) * 5, x.plugin_id.lower()),
            reverse=True,
        )
    ]
    disabled_backups = list_disabled_native_plugins(home_dir=home)
    return DuplicateScanReport(
        issues=issues,
        total_wasted_tokens_est=total_wasted,
        native_plugin_count=len(active_native),
        native_skill_counts=native_skill_counts,
        lang=lang,
        active_native_plugins=active_native_dicts,
        disabled_backups=disabled_backups,
    )


def _split_toml_dotted_key(raw_path: str) -> list[str]:
    """Split a TOML dotted key/header path into unquoted segments (respecting quoted dots)."""
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    for ch in raw_path.strip():
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if quote == '"' and ch == "\\":
            escaped = True
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                buf.append(ch)
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == ".":
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
        else:
            buf.append(ch)
    seg = "".join(buf).strip()
    if seg:
        parts.append(seg)
    return parts


def _parse_toml_table_header(line: str) -> list[str] | None:
    """Return parsed key path if ``line`` is a TOML ``[table]`` or ``[[array_table]]`` header."""
    s = line.strip()
    if not s.startswith("["):
        return None
    is_array = s.startswith("[[")
    inner_start = 2 if is_array else 1
    quote: str | None = None
    escaped = False
    end_idx = -1
    for i in range(inner_start, len(s)):
        ch = s[i]
        if escaped:
            escaped = False
            continue
        if quote == '"' and ch == "\\":
            escaped = True
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "]":
            if is_array:
                if i + 1 < len(s) and s[i + 1] == "]":
                    end_idx = i
                    break
            else:
                end_idx = i
                break
    if end_idx < 0:
        return None
    rest = s[end_idx + (2 if is_array else 1) :].strip()
    if rest and not rest.startswith("#"):
        return None
    return _split_toml_dotted_key(s[inner_start:end_idx])


def _parse_toml_assignment(line: str) -> tuple[list[str], str] | None:
    """Return ``(key_segments, rhs_text)`` if ``line`` is a TOML key = value assignment."""
    s = line.strip()
    if not s or s.startswith("#") or s.startswith("["):
        return None
    quote: str | None = None
    escaped = False
    eq_idx = -1
    for i, ch in enumerate(s):
        if escaped:
            escaped = False
            continue
        if quote == '"' and ch == "\\":
            escaped = True
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "#":
            return None
        elif ch == "=":
            eq_idx = i
            break
    if eq_idx <= 0:
        return None
    lhs_parts = _split_toml_dotted_key(s[:eq_idx])
    if not lhs_parts:
        return None
    return lhs_parts, s[eq_idx + 1 :]


def _scan_toml_line_delimiters(text: str, in_ml_quote: str | None) -> tuple[int, str | None]:
    """Return ``(net_bracket_brace_delta, ending_multiline_quote)`` for a TOML text fragment."""
    delta = 0
    i = 0
    n = len(text)
    quote: str | None = None
    escaped = False
    while i < n:
        if in_ml_quote is not None:
            if in_ml_quote == '"""' and text[i] == "\\":
                i += 2
                continue
            if text.startswith(in_ml_quote, i):
                in_ml_quote = None
                i += 3
                continue
            i += 1
            continue
        ch = text[i]
        if quote is not None:
            if escaped:
                escaped = False
            elif quote == '"' and ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch == "#":
            break
        if text.startswith('"""', i):
            in_ml_quote = '"""'
            i += 3
            continue
        if text.startswith("'''", i):
            in_ml_quote = "'''"
            i += 3
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch in ("{", "["):
            delta += 1
        elif ch in ("}", "]"):
            delta -= 1
        i += 1
    return delta, in_ml_quote


def _remove_toml_mcp_section(toml_text: str, server_key: str) -> tuple[str, bool]:
    """Remove `[mcp_servers.<key>]` tables, subtables, dotted keys, and inline-table entries safely."""
    lines = toml_text.splitlines(keepends=True)
    kept: list[str] = []
    cur_table: list[str] = []
    in_ml_quote: str | None = None
    skipping_table = False
    skipping_assign_depth = 0
    skipping_assign_active = False
    removed_any = False

    for line in lines:
        if skipping_assign_active:
            delta, in_ml_quote = _scan_toml_line_delimiters(line, in_ml_quote)
            skipping_assign_depth = max(0, skipping_assign_depth + delta)
            if skipping_assign_depth == 0 and in_ml_quote is None:
                skipping_assign_active = False
            continue

        if in_ml_quote is None:
            hdr = _parse_toml_table_header(line)
            if hdr is not None:
                cur_table = hdr
                if len(cur_table) >= 2 and cur_table[0] == "mcp_servers" and cur_table[1] == server_key:
                    skipping_table = True
                    removed_any = True
                    continue
                skipping_table = False
                kept.append(line)
                continue

        if skipping_table:
            _delta, in_ml_quote = _scan_toml_line_delimiters(line, in_ml_quote)
            continue

        if in_ml_quote is None:
            assign = _parse_toml_assignment(line)
            if assign is not None:
                lhs_parts, rhs = assign
                full_path = cur_table + lhs_parts
                if len(full_path) >= 2 and full_path[0] == "mcp_servers" and full_path[1] == server_key:
                    removed_any = True
                    delta, in_ml_quote = _scan_toml_line_delimiters(rhs, None)
                    skipping_assign_depth = max(0, delta)
                    if skipping_assign_depth > 0 or in_ml_quote is not None:
                        skipping_assign_active = True
                    continue

        _delta, in_ml_quote = _scan_toml_line_delimiters(line, in_ml_quote)
        kept.append(line)

    out = "".join(kept)
    out = re.sub(r"\n{3,}", "\n\n", out)
    if out.strip():
        out = out.strip("\r\n") + "\n"
    else:
        out = ""
    return out, removed_any


def clean_direct_config_conflict(
    config_path: str | pathlib.Path,
    server_key: str,
    config_format: str = "",
    *,
    lang: str = "en",
) -> tuple[bool, str]:
    """Safely remove a Category-1 duplicate MCP entry from an external user MCP config with backups & syntax checks.

    Refuses unconditionally to touch any protected editor internal settings file (`config.json`, `settings.json`)
    or any file inside a native `plugins/` folder.
    """
    is_tr = lang == "tr"
    if not config_path or not server_key:
        return False, ("Geçersiz temizleme parametresi." if is_tr else "Invalid cleanup parameters.")

    raw_cfg = pathlib.Path(config_path)
    cfg = raw_cfg.resolve()
    raw_low_name = raw_cfg.name.lower()
    raw_low_parts = {p.lower() for p in raw_cfg.parts}
    low_name = cfg.name.lower()
    low_parts = {p.lower() for p in cfg.parts}

    # HARD SECURITY BOUNDARY: Never touch editor internal config.json / settings.json or native plugin files
    if (
        raw_low_name in _PROTECTED_INTERNAL_FILENAMES
        or low_name in _PROTECTED_INTERNAL_FILENAMES
        or "plugins" in raw_low_parts
        or "plugins" in low_parts
        or raw_low_name not in _CLEANABLE_MCP_FILENAMES
        or low_name not in _CLEANABLE_MCP_FILENAMES
    ):
        msg = (
            f"Güvenlik engeli: '{cfg.name}' korunan editör dosyasıdır ve AIconomy tarafından değiştirilemez."
            if is_tr
            else f"Security block: '{cfg.name}' is a protected editor file and cannot be modified by AIconomy."
        )
        return False, msg

    if not cfg.is_file():
        msg = (
            f"Config dosyası bulunamadı: {cfg}"
            if is_tr
            else f"Config file not found: {cfg}"
        )
        return False, msg

    fmt = (config_format or ("toml" if low_name.endswith(".toml") else "json")).lower()

    with _CONFIG_LOCK:
        try:
            if fmt == "json":
                raw_txt = cfg.read_text(encoding="utf-8-sig")
                doc = json.loads(raw_txt) if raw_txt.strip() else {}
                if not isinstance(doc, dict) or not isinstance(doc.get("mcpServers"), dict):
                    return (
                        False,
                        (f"'{cfg.name}' içinde mcpServers bölümü bulunamadı." if is_tr else f"No mcpServers object in '{cfg.name}'."),
                    )
                if server_key not in doc["mcpServers"]:
                    return (
                        True,
                        (f"'{server_key}' kaydı zaten temizlenmiş." if is_tr else f"Entry '{server_key}' is already removed."),
                    )
                doc["mcpServers"].pop(server_key, None)
                serialized = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
                json.loads(serialized)  # Mandatory syntax gate before disk write
                _ensure_immutable_orig_backup(cfg)
                shutil.copyfile(cfg, cfg.with_suffix(cfg.suffix + ".bak"))
                _atomic_write_text(cfg, serialized)
                msg = (
                    f"'{server_key}' çakışan kaydı '{cfg.name}' dosyasından güvenli şekilde temizlendi (.bak yedeği alındı)."
                    if is_tr
                    else f"Safely removed duplicate '{server_key}' from '{cfg.name}' (.bak backup saved)."
                )
                return True, msg

            if fmt == "toml":
                raw_txt = cfg.read_text(encoding="utf-8-sig")
                parsed = tomllib.loads(raw_txt) if raw_txt.strip() else {}
                mcp_tbl = parsed.get("mcp_servers")
                if not isinstance(mcp_tbl, dict) or server_key not in mcp_tbl:
                    return (
                        True,
                        (f"'{server_key}' kaydı zaten temizlenmiş." if is_tr else f"Entry '{server_key}' is already removed."),
                    )
                updated_toml, removed_any = _remove_toml_mcp_section(raw_txt, server_key)
                if not removed_any:
                    return (
                        False,
                        (f"'{server_key}' bölümü TOML içinde bulunamadı." if is_tr else f"Section '{server_key}' not found in TOML."),
                    )
                parsed_after = tomllib.loads(updated_toml) if updated_toml.strip() else {}
                after_mcp = parsed_after.get("mcp_servers")
                if isinstance(after_mcp, dict) and server_key in after_mcp:
                    return (
                        False,
                        (
                            f"'{server_key}' kaydı TOML içinde hâlâ mevcut; dosya değiştirilmedi."
                            if is_tr
                            else f"Entry '{server_key}' still present in TOML; file left untouched."
                        ),
                    )
                _ensure_immutable_orig_backup(cfg)
                shutil.copyfile(cfg, cfg.with_suffix(cfg.suffix + ".bak"))
                _atomic_write_text(cfg, updated_toml)
                msg = (
                    f"'{server_key}' çakışan kaydı '{cfg.name}' dosyasından güvenli şekilde temizlendi (.bak yedeği alındı)."
                    if is_tr
                    else f"Safely removed duplicate '{server_key}' from '{cfg.name}' (.bak backup saved)."
                )
                return True, msg

            return False, (f"Desteklenmeyen config biçimi: {fmt}" if is_tr else f"Unsupported config format: {fmt}")
        except Exception as exc:
            return False, (f"Temizleme hatası: {exc}" if is_tr else f"Cleanup error: {exc}")


# ---------------------------------------------------------------------------
# Safe sibling-folder native plugin backup, disable (.backup), and restore
# ---------------------------------------------------------------------------

def _plugin_target_dict(plug: NativePluginEntry) -> dict[str, Any]:
    return {
        "editor": plug.editor,
        "plugin_id": plug.plugin_id,
        "display_name": plug.display_name or plug.plugin_id,
        "plugin_dir": str(plug.plugin_dir),
        "skill_count": len(plug.skills),
        "mcp_count": len(plug.mcp_servers),
    }


def is_claude_cache_plugin_dir(plugin_dir: str | pathlib.Path) -> bool:
    """Return True if ``plugin_dir`` points inside Claude Code's ``.claude/plugins/cache/...`` tree."""
    if not plugin_dir:
        return False
    parts = [p.lower() for p in pathlib.Path(plugin_dir).parts]
    for idx in range(len(parts) - 2):
        if parts[idx] == ".claude" and parts[idx + 1] == "plugins" and parts[idx + 2] == "cache":
            return True
    return False


def claude_cache_plugin_cli_guidance(
    plugin_dir: str | pathlib.Path,
    plugin_id: str = "",
    *,
    lang: str = "en",
) -> str:
    """Build actionable CLI instructions for managing a Claude Code marketplace cache plugin."""
    is_tr = lang == "tr"
    p_obj = pathlib.Path(plugin_dir) if plugin_dir else pathlib.Path()
    pid = (plugin_id or "").strip()
    if not pid and p_obj.parts:
        parts = list(p_obj.parts)
        low_parts = [p.lower() for p in parts]
        for idx in range(len(low_parts) - 3):
            if low_parts[idx] == ".claude" and low_parts[idx + 1] == "plugins" and low_parts[idx + 2] == "cache":
                if idx + 4 < len(parts):
                    pid = parts[idx + 4]
                elif idx + 3 < len(parts):
                    pid = parts[idx + 3]
                break
        if not pid:
            pid = p_obj.name
    pid = pid or "plugin-name"
    if is_tr:
        return (
            f"Claude Code 'plugins/cache' eklentisi ('{pid}') doğrudan klasör taşınarak kapatılamaz "
            f"(Claude önbelleği ve settings.json kaydı bozulabilir).\n\n"
            f"Terminalde şu resmi Claude CLI komutlarından birini çalıştırın (veya Claude içinde /plugin menüsünü kullanın):\n"
            f"  claude plugin disable {pid}\n"
            f"  claude plugin uninstall {pid}"
        )
    return (
        f"Claude Code marketplace cache plugin ('{pid}') cannot be disabled by moving its cache folder "
        f"(doing so desynchronizes Claude's plugin cache).\n\n"
        f"Run one of the official Claude CLI commands in your terminal (or use /plugin inside Claude Code):\n"
        f"  claude plugin disable {pid}\n"
        f"  claude plugin uninstall {pid}"
    )


def _validate_native_plugin_dir(
    plugin_dir: str | pathlib.Path,
    *,
    lang: str = "en",
) -> tuple[pathlib.Path | None, str]:
    """Validate that ``plugin_dir`` is a user-installed native plugin directly under a ``plugins`` directory.

    Refuses built-in plugins, Claude cache dirs (returns CLI guidance), protected internal config files,
    non-plugin paths, and AIconomy-managed bundles.
    """
    is_tr = lang == "tr"
    if not plugin_dir:
        return None, ("Geçersiz eklenti yolu." if is_tr else "Invalid plugin path.")
    raw = pathlib.Path(plugin_dir)
    if is_claude_cache_plugin_dir(raw):
        return None, claude_cache_plugin_cli_guidance(raw, lang=lang)
    if not raw.is_dir():
        return None, (
            f"Eklenti klasörü bulunamadı: {raw}" if is_tr else f"Plugin folder not found: {raw}"
        )
    resolved = raw.resolve()
    if is_claude_cache_plugin_dir(resolved):
        return None, claude_cache_plugin_cli_guidance(resolved, lang=lang)
    low_parts = {p.lower() for p in resolved.parts}
    if "builtin" in low_parts:
        return None, (
            "Yerleşik (built-in) editör eklentileri taşınamaz."
            if is_tr
            else "Built-in editor plugins cannot be moved."
        )
    if resolved.parent.name.lower() != "plugins":
        return None, (
            "Güvenlik engeli: Yalnızca 'plugins' dizini altındaki eklenti klasörleri işlenebilir."
            if is_tr
            else "Security block: Only plugin folders directly inside a 'plugins' directory are permitted."
        )
    if resolved.name.lower() in _AICONOMY_MANAGED_PLUGIN_DIRS or (resolved / _AGY_SKILL_MARKER).is_file():
        return None, (
            "Bu klasör AIconomy tarafından yönetiliyor; AIconomy ana panelinden kapatabilirsiniz."
            if is_tr
            else "This folder is managed by AIconomy; disable it from AIconomy's main Tools tab."
        )
    meta = _read_json_file_ro(resolved / "plugin.json") or _read_json_file_ro(resolved / ".claude-plugin" / "plugin.json")
    if _is_aiconomy_managed_plugin_dir(resolved, meta):
        return None, (
            "Bu klasör AIconomy tarafından yönetiliyor; AIconomy ana panelinden kapatabilirsiniz."
            if is_tr
            else "This folder is managed by AIconomy; disable it from AIconomy's main Tools tab."
        )
    return resolved, ""


def _unique_backup_dest(target_root: pathlib.Path, plugin_name: str) -> pathlib.Path:
    cand = target_root / f"{plugin_name}.backup"
    if not cand.exists():
        return cand
    ts = time.strftime("%Y%m%d_%H%M%S")
    cand2 = target_root / f"{plugin_name}_{ts}.backup"
    idx = 2
    while cand2.exists():
        cand2 = target_root / f"{plugin_name}_{ts}_{idx}.backup"
        idx += 1
    return cand2


def backup_native_plugin_dir(
    plugin_dir: str | pathlib.Path,
    *,
    lang: str = "en",
) -> tuple[bool, str, str]:
    """Copy a native plugin into sibling ``plugins_backups/<name>.backup`` without modifying ``config.json``.

    Stored next to ``plugins/`` (never inside ``plugins/``) so the editor never double-loads the backup copy.
    """
    is_tr = lang == "tr"
    src, err = _validate_native_plugin_dir(plugin_dir, lang=lang)
    if src is None:
        return False, err, ""
    backups_root = src.parent.parent / "plugins_backups"
    try:
        backups_root.mkdir(parents=True, exist_ok=True)
        dest = _unique_backup_dest(backups_root, src.name)
        shutil.copytree(src, dest)
        msg = (
            f"'{src.name}' yedeği alındı: {dest}"
            if is_tr
            else f"Backup created for '{src.name}': {dest}"
        )
        return True, msg, str(dest)
    except Exception as exc:
        return False, (f"Yedekleme hatası: {exc}" if is_tr else f"Backup error: {exc}"), ""


def _move_dir_robust(src: pathlib.Path, dest: pathlib.Path, retries: int = 3) -> None:
    """Move a directory with short retries across transient Windows Defender / editor file locks."""
    last_err: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            shutil.move(str(src), str(dest))
            return
        except OSError as exc:
            last_err = exc
            if attempt < retries - 1:
                time.sleep(0.18 * (attempt + 1))
    if last_err is not None:
        raise last_err


def disable_native_plugin_to_backup(
    plugin_dir: str | pathlib.Path,
    *,
    lang: str = "en",
) -> tuple[bool, str, str]:
    """Disable a native plugin by moving it to sibling ``plugins_disabled/<name>.backup`` (100% reversible).

    Never edits ``config.json`` or ``settings.json`` and never leaves ``.backup`` inside ``plugins/``
    (where editors would still scan and load ``plugin.json``).
    """
    is_tr = lang == "tr"
    src, err = _validate_native_plugin_dir(plugin_dir, lang=lang)
    if src is None:
        return False, err, ""
    disabled_root = src.parent.parent / "plugins_disabled"
    try:
        disabled_root.mkdir(parents=True, exist_ok=True)
        dest = _unique_backup_dest(disabled_root, src.name)
        _move_dir_robust(src, dest)
        msg = (
            f"'{src.name}' editörde devre dışı bırakıldı (yedek: {dest.parent.name}/{dest.name}). Tek tıkla geri yükleyebilirsiniz."
            if is_tr
            else f"Disabled '{src.name}' in editor (moved to {dest.parent.name}/{dest.name}). You can restore it with 1 click."
        )
        return True, msg, str(dest)
    except Exception as exc:
        return False, (f"Devre dışı bırakma hatası: {exc}" if is_tr else f"Disable error: {exc}"), ""


def list_disabled_native_plugins(
    *,
    home_dir: pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    """Return all ``*.backup`` plugin folders currently quarantined in sibling ``plugins_disabled`` directories."""
    home = home_dir or pathlib.Path.home()
    roots = [
        ("AGY", home / ".gemini" / "config" / "plugins_disabled"),
        ("CLD", home / ".claude" / "plugins_disabled"),
        ("CUR", home / ".cursor" / "plugins_disabled"),
    ]
    out: list[dict[str, Any]] = []
    for editor, droot in roots:
        if not droot.is_dir():
            continue
        try:
            children = sorted(droot.iterdir(), key=lambda x: x.name.lower())
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or not child.name.lower().endswith(".backup"):
                continue
            base_name = child.name[:-7]  # strip ".backup"
            orig_name = re.sub(r"_\d{8}_\d{6}(?:_\d+)?$", "", base_name) or base_name
            out.append(
                {
                    "editor": editor,
                    "plugin_id": orig_name,
                    "backup_name": child.name,
                    "backup_dir": str(child),
                    "restore_parent": str(droot.parent / "plugins"),
                }
            )
    return out


def restore_disabled_native_plugin(
    backup_dir: str | pathlib.Path,
    *,
    lang: str = "en",
) -> tuple[bool, str]:
    """Restore a quarantined ``plugins_disabled/<name>.backup`` folder back into ``plugins/<name>``."""
    is_tr = lang == "tr"
    if not backup_dir:
        return False, ("Geçersiz yedek yolu." if is_tr else "Invalid backup path.")
    raw = pathlib.Path(backup_dir)
    if not raw.is_dir():
        return False, (f"Yedek klasörü bulunamadı: {raw}" if is_tr else f"Backup folder not found: {raw}")
    src = raw.resolve()
    if src.parent.name.lower() != "plugins_disabled" or not src.name.lower().endswith(".backup"):
        return False, (
            "Güvenlik engeli: Yalnızca 'plugins_disabled/*.backup' klasörleri geri yüklenebilir."
            if is_tr
            else "Security block: Only 'plugins_disabled/*.backup' folders can be restored."
        )
    base_name = src.name[:-7]
    orig_name = re.sub(r"_\d{8}_\d{6}(?:_\d+)?$", "", base_name) or base_name
    plugins_root = src.parent.parent / "plugins"
    dest = plugins_root / orig_name
    if dest.exists():
        return False, (
            f"'{orig_name}' zaten aktif eklentiler klasöründe mevcut; üzerine yazılmadı."
            if is_tr
            else f"'{orig_name}' already exists in active plugins; restore aborted to avoid overwriting."
        )
    try:
        plugins_root.mkdir(parents=True, exist_ok=True)
        _move_dir_robust(src, dest)
        msg = (
            f"'{orig_name}' geri yüklendi ({dest})."
            if is_tr
            else f"Restored '{orig_name}' to {dest}."
        )
        return True, msg
    except Exception as exc:
        return False, (f"Geri yükleme hatası: {exc}" if is_tr else f"Restore error: {exc}")


def remove_native_plugin_dir(
    plugin_dir: str | pathlib.Path,
    *,
    create_backup: bool = True,
    lang: str = "en",
) -> tuple[bool, str, str]:
    """Permanently remove a user-installed native plugin folder with optional sibling ``.backup`` copy first.

    Applies the same strict security boundary as ``disable_native_plugin_to_backup``: never modifies
    ``config.json``/``settings.json``, never deletes built-in or AIconomy-managed plugins.
    """
    is_tr = lang == "tr"
    src, err = _validate_native_plugin_dir(plugin_dir, lang=lang)
    if src is None:
        return False, err, ""
    backup_path = ""
    if create_backup:
        ok_b, msg_b, backup_path = backup_native_plugin_dir(src, lang=lang)
        if not ok_b or not backup_path or not pathlib.Path(backup_path).is_dir():
            return False, msg_b, ""
    try:
        _rmtree_robust(src)
        if backup_path:
            b_obj = pathlib.Path(backup_path)
            msg = (
                f"'{src.name}' kaldırıldı (yedek alındı: {b_obj.parent.name}/{b_obj.name})."
                if is_tr
                else f"Removed '{src.name}' (backup saved at {b_obj.parent.name}/{b_obj.name})."
            )
        else:
            msg = (
                f"'{src.name}' yedek alınmadan kaldırıldı."
                if is_tr
                else f"Removed '{src.name}' without backup."
            )
        return True, msg, backup_path
    except Exception as exc:
        return False, (f"Kaldırma hatası: {exc}" if is_tr else f"Remove error: {exc}"), backup_path


def backup_aiconomy_state_file(
    state_file: str | pathlib.Path,
    *,
    lang: str = "en",
) -> tuple[bool, str, str]:
    """Create a sibling ``.backup`` snapshot of ``aiconomy-state.json`` in the same folder."""
    is_tr = lang == "tr"
    if not state_file:
        return False, ("Geçersiz durum dosyası yolu." if is_tr else "Invalid state file path."), ""
    src = pathlib.Path(state_file)
    if not src.is_file():
        return False, (f"Durum dosyası bulunamadı: {src}" if is_tr else f"State file not found: {src}"), ""
    dest = src.with_name(f"{src.name}.backup")
    if dest.exists():
        ts = time.strftime("%Y%m%d_%H%M%S")
        dest = src.with_name(f"{src.stem}_{ts}{src.suffix}.backup")
    try:
        shutil.copy2(src, dest)
        msg = (
            f"AIconomy ayar yedeği alındı: {dest.name}"
            if is_tr
            else f"AIconomy settings backup saved: {dest.name}"
        )
        return True, msg, str(dest)
    except Exception as exc:
        return False, (f"Yedekleme hatası: {exc}" if is_tr else f"Backup error: {exc}"), ""
