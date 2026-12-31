"""Serialized, atomic AI client configuration sync, Blender skills sync, and Caveman rule sync."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import pathlib
import re
import shutil
import sys
import threading
import time
import tomllib
from typing import Any

from .catalog import ToolSpec, localized_tool_modes
from .oauth import (
    MCP_REMOTE_NPX_SPEC,
    check_cli_oauth_ready,
    get_oauth_spec,
    resolve_cli_oauth_token,
    supports_oauth,
)
from .security import (
    NTFS_RACY_WINDOW_NS,
    auto_vault_key_for_tool,
    contains_embedded_secret,
    is_racy_stat_ns,
    ntfs_meta_sig,
    resolve_executable_no_cwd,
    split_postgres_uri_secret,
)
from .storage import WindowsDpapiVault, _atomic_write_text, rmtree_robust as _force_rmtree

_CONFIG_LOCK = threading.RLock()

AGY_SCOPED_MCP_PLUGIN_DIR = "aiconomy-scoped"
AGY_CAVEMAN_PLUGIN_DIR = "aiconomy-caveman"
AGY_ACTIVE_SKILLS_PLUGIN_DIR = "aiconomy-active-skills"

CODEX_BEGIN_TAG = "# >>> BEGIN AICONOMY >>>"
CODEX_END_TAG = "# <<< END AICONOMY <<<"
_LEGACY_CODEX_BEGIN_TAG = "# >>> BEGIN AI-ARAC-MERKEZI >>>"
_LEGACY_CODEX_END_TAG = "# <<< END AI-ARAC-MERKEZI <<<"

CAVEMAN_BEGIN_TAG = "<!-- BEGIN AICONOMY CAVEMAN MODE -->"
CAVEMAN_END_TAG = "<!-- END AICONOMY CAVEMAN MODE -->"
CAVEMAN_RULE_BEGIN_TAG = "<!-- BEGIN AICONOMY CAVEMAN RULE -->"
CAVEMAN_RULE_END_TAG = "<!-- END AICONOMY CAVEMAN RULE -->"

SKILL_RULE_BEGIN_PREFIX = "<!-- BEGIN AICONOMY SKILL RULE: "
SKILL_RULE_END_PREFIX = "<!-- END AICONOMY SKILL RULE: "

_CAVEMAN_MODE_DIRECTIVES: dict[int, str] = {
    0: (
        "## Active AIconomy Mode: Lite (-35%)\n"
        "- Keep clean grammatical sentences; cut ALL greetings, pleasantries, hedging, filler, and closing recaps.\n"
        "- Lead with the direct answer or action in sentence 1; max 1 short paragraph or compact bullet list.\n"
        "- Bad: \"Sure! Great question. Let's look into why this happens. In summary, check your token.\"\n"
        "- Good: \"Token expired in `auth.py`. Refresh credentials before retrying.\""
    ),
    1: (
        "## Active AIconomy Mode: Full (-65%)\n"
        "- Classic Caveman structure: `[thing] [action] [reason]. [next step].`\n"
        "- Drop articles (`a`/`an`/`the`), filler words (`just`/`really`/`basically`/`actually`/`simply`), and redundant pronouns.\n"
        "- Prefer short direct verbs (`fix` not `implement a solution for`, `use` not `leverage`).\n"
        "- Hard cap: **max 20 words per sentence/bullet**, one idea per line, active voice, imperative.\n"
        "- Bad: \"I took a look at your configuration and it seems the reason it fails is a missing port env var.\"\n"
        "- Good: \"Missing `PORT` env var breaks server startup. Set `PORT=8080` in `.env`.\""
    ),
    2: (
        "## Active AIconomy Mode: Ultra (-75%)\n"
        "- Maximum `ultracave` telegraphic compression: **grammar stripped — payload only**.\n"
        "- Terse fragments & bullet/table density; drop articles, copulas (`is`/`are`/`was`/`were`), prose transitions, and conjunctions when order/arrows (`->`) survive.\n"
        "- **One word when one word is enough** (`Yes.` / `Evet.` / `Done.` / `Tamam.`).\n"
        "- Hard cap: **max 12–15 words per fragment/bullet** (excluding verbatim code/paths/commands); state each fact ONCE, never restate.\n"
        "- Tool runs: one short line in, one short line out; zero mid-run narration.\n"
        "- Bad: \"Caveman zaten açık görünüyor, istersen diğer paketler için de yeni bir pin özelliği ekleyebiliriz.\"\n"
        "- Good: \"`Caveman` diskte aktif (`Ultra -75%`). Ek pin gereksiz — açık tüm skill'ler otomatik tetiklenir.\""
    ),
}


def _build_caveman_rule_markdown(mode_idx: int) -> str:
    m_idx = max(0, min(int(mode_idx), 2))
    directive = _CAVEMAN_MODE_DIRECTIVES[m_idx]
    return (
        "# AIconomy Caveman Response Rule (ALWAYS ON — Turn 1)\n\n"
        "**MANDATORY:** Enforce this style automatically from message #1 in EVERY reply (do NOT wait for `/caveman`). "
        "Deactivate ONLY if the user explicitly writes `stop caveman` or `normal mode`.\n\n"
        "## Non-Negotiable Rules\n"
        "- **Answer first:** First token is the answer/outcome. Zero greetings, pleasantries, hedging (`I think`/`might`/`sanırım`/`belki`), throat-clearing (`Let's check...`/`Hemen bakalım...`), or closing recaps (`Hope this helps`/`Başka sorun varsa...`).\n"
        "- **100% Exact Technical Fidelity:** Keep every technical fact, command, code block, file path, URL, version, flag, number, error string, and negation (`not`/`never`/`no`/`only`/`none`/`değil`/`yok`/`asla`/`hiç`/`yalnızca`) 100% exact and verbatim.\n"
        "- **User's Language, Never Cave-Roleplay:** Reply in the user's language. NEVER announce Caveman (`caveman mode on`, `Caveman:`) or fake cave-speak (`ugh`, `me fix`).\n"
        "- **Bounded Tool Runs:** Emit zero commentary between routine tool calls; state intent briefly only before multi-file edits or destructive commands.\n"
        "- **Scoped Auto-Clarity (Line-Scoped Only):** Use normal full grammar **ONLY on the specific sentence** delivering a security warning, irreversible destructive confirmation, persisted file/doc body, or direct clarifying question — keep all preceding/surrounding explanation bullets strictly compressed (NEVER drop Caveman for the whole reply just because it ends with a question).\n"
        "- **Pre-Send Check:** If line 1 announces what you are about to do, delete line 1. If the last line summarizes what you just said, delete the last line.\n\n"
        f"{directive}"
    )


def _sync_marked_markdown_block(md_path: pathlib.Path, block_body: str | None) -> None:
    """Insert/update or cleanly remove AIconomy's marked Caveman rule block without touching user rules."""
    pattern = re.compile(
        rf"\n*{re.escape(CAVEMAN_RULE_BEGIN_TAG)}.*?{re.escape(CAVEMAN_RULE_END_TAG)}\s*",
        flags=re.DOTALL,
    )
    if block_body is None:
        if not md_path.is_file():
            return
        raw = md_path.read_text(encoding="utf-8", errors="replace")
        if CAVEMAN_RULE_BEGIN_TAG not in raw:
            return
        cleaned = pattern.sub("\n", raw).strip()
        if cleaned:
            _atomic_write_text(md_path, cleaned + "\n")
        else:
            try:
                md_path.unlink(missing_ok=True)
            except OSError:
                pass
        return

    existing = md_path.read_text(encoding="utf-8", errors="replace") if md_path.is_file() else ""
    base = pattern.sub("\n", existing).rstrip()
    stamped_block = f"{CAVEMAN_RULE_BEGIN_TAG}\n{block_body.strip()}\n{CAVEMAN_RULE_END_TAG}\n"
    new_txt = f"{base}\n\n{stamped_block}" if base else stamped_block
    if new_txt != existing:
        _atomic_write_text(md_path, new_txt)


def _sync_agy_caveman_rule_bundle(plugins_root: pathlib.Path, block_body: str | None) -> None:
    """Write or remove an isolated Antigravity plugin bundle (`rules/AGENTS.md`) for Always-On Caveman."""
    bundle_dir = plugins_root / AGY_CAVEMAN_PLUGIN_DIR
    marker = bundle_dir / _AGY_SKILL_MARKER
    if block_body is None:
        if bundle_dir.is_dir() and (marker.is_file() or bundle_dir.name == AGY_CAVEMAN_PLUGIN_DIR):
            _force_rmtree(bundle_dir)
        return
    rules_dir = bundle_dir / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    plugin_json = json.dumps(
        {
            "name": AGY_CAVEMAN_PLUGIN_DIR,
            "displayName": "AIconomy Caveman Rule",
            "description": "Always-on Caveman token-saving response rule managed by AIconomy.",
        },
        ensure_ascii=False,
        indent=2,
    )
    _atomic_write_text(bundle_dir / "plugin.json", plugin_json + "\n")
    _atomic_write_text(rules_dir / "AGENTS.md", f"{CAVEMAN_RULE_BEGIN_TAG}\n{block_body.strip()}\n{CAVEMAN_RULE_END_TAG}\n")
    _atomic_write_text(marker, "managed-by-aiconomy:caveman\n")


def _sync_cursor_caveman_mdc(rules_dir: pathlib.Path, block_body: str | None) -> None:
    mdc_path = rules_dir / "aiconomy-caveman.mdc"
    if block_body is None:
        if mdc_path.is_file():
            try:
                mdc_path.unlink(missing_ok=True)
            except OSError:
                pass
        return
    mdc_txt = (
        "---\n"
        "description: AIconomy Caveman token-saving response rule\n"
        "alwaysApply: true\n"
        "---\n\n"
        f"{CAVEMAN_RULE_BEGIN_TAG}\n{block_body.strip()}\n{CAVEMAN_RULE_END_TAG}\n"
    )
    existing = mdc_path.read_text(encoding="utf-8", errors="replace") if mdc_path.is_file() else ""
    if mdc_txt != existing:
        _atomic_write_text(mdc_path, mdc_txt)


def skill_rule_tags(tool_id: str) -> tuple[str, str]:
    clean_id = _sanitize_skill_folder_name(tool_id)
    return (
        f"{SKILL_RULE_BEGIN_PREFIX}{clean_id} -->",
        f"{SKILL_RULE_END_PREFIX}{clean_id} -->",
    )


def _strip_skill_md_frontmatter(md_text: str) -> str:
    stripped = md_text.lstrip()
    if stripped.startswith("---"):
        parts = stripped.split("---", 2)
        if len(parts) >= 3:
            body = parts[2]
        else:
            body = md_text
    else:
        body = md_text
    body = re.sub(
        rf"\n*{re.escape(CAVEMAN_BEGIN_TAG)}.*?{re.escape(CAVEMAN_END_TAG)}\s*",
        "",
        body,
        flags=re.DOTALL,
    )
    return body.strip()


def _build_skill_tool_always_on_rule(
    tool_id: str,
    tool_name: str,
    kind: str,
    active_items: list[dict[str, str]],
    single_rule_md: pathlib.Path | None = None,
) -> str | None:
    """Build an Always-On rule block so enabled rules/skill packs activate automatically in every chat."""
    if not active_items:
        return None
    if single_rule_md is not None and single_rule_md.is_file() and (kind == "rule" or len(active_items) == 1):
        try:
            raw_md = single_rule_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw_md = ""
        body = _strip_skill_md_frontmatter(raw_md)
        if body and len(body) <= 4000:
            return (
                f"# AIconomy Active Rule: {tool_name} (`{tool_id}` — ALWAYS ON)\n\n"
                f"Apply this enabled rule automatically in every conversation turn without waiting for a slash command:\n\n"
                f"{body}"
            )

    names = [str(it.get("name") or it.get("id") or "").strip() for it in active_items]
    names = [n for n in names if n]
    if not names:
        return None
    priority = [n for n in names if n.startswith("using-") or n.endswith("-director")]
    ordered = priority + [n for n in names if n not in priority]
    shown = ordered[:24]
    extra_cnt = len(ordered) - len(shown)
    skills_csv = ", ".join(f"`{n}`" for n in shown)
    if extra_cnt > 0:
        skills_csv += f" (+{extra_cnt} more active)"
    router_hint = (
        f"- Priority entry skill(s): {', '.join(f'`{p}`' for p in priority)} — apply its workflow routing discipline from turn 1.\n"
        if priority
        else ""
    )
    return (
        f"# AIconomy Active Skill Pack: {tool_name} (`{tool_id}` — ALWAYS ON)\n\n"
        f"- **Status:** Enabled & started in AIconomy (`{len(ordered)}` active skill(s): {skills_csv}).\n"
        f"- **Auto-Activation (No Slash Command Needed):** Proactively check these active skills on EVERY turn. "
        f"Whenever the user's task touches a matching domain, immediately load that skill's `SKILL.md` and follow its workflow automatically without waiting for `/skill` invocation.\n"
        f"{router_hint}".rstrip()
    )


def _sync_keyed_skill_markdown_block(md_path: pathlib.Path, tool_id: str, block_body: str | None) -> bool:
    """Insert/update or remove ONLY `tool_id`'s keyed Always-On skill block, preserving user & sibling blocks."""
    begin_tag, end_tag = skill_rule_tags(tool_id)
    pattern = re.compile(
        rf"\n*{re.escape(begin_tag)}.*?{re.escape(end_tag)}\s*",
        flags=re.DOTALL,
    )
    if block_body is None:
        if not md_path.is_file():
            return False
        raw = md_path.read_text(encoding="utf-8", errors="replace")
        if begin_tag not in raw:
            return bool(raw.strip())
        cleaned = pattern.sub("\n", raw).strip()
        if cleaned:
            _atomic_write_text(md_path, cleaned + "\n")
            return True
        try:
            md_path.unlink(missing_ok=True)
        except OSError:
            pass
        return False

    existing = md_path.read_text(encoding="utf-8", errors="replace") if md_path.is_file() else ""
    stamped = f"{begin_tag}\n{block_body.strip()}\n{end_tag}\n"
    if begin_tag in existing and end_tag in existing:
        replaced = pattern.sub(f"\n\n{stamped}", existing).strip() + "\n"
        new_txt = replaced
    else:
        base = existing.rstrip()
        new_txt = f"{base}\n\n{stamped}" if base else stamped
    if new_txt != existing:
        _atomic_write_text(md_path, new_txt)
    return True


def _strip_all_skill_markdown_blocks(md_path: pathlib.Path) -> None:
    """Remove all AIconomy keyed skill blocks from a project markdown file when cleaning a removed project."""
    if not md_path.is_file():
        return
    raw = md_path.read_text(encoding="utf-8", errors="replace")
    if SKILL_RULE_BEGIN_PREFIX not in raw:
        return
    pattern = re.compile(
        rf"\n*{re.escape(SKILL_RULE_BEGIN_PREFIX)}[A-Za-z0-9._-]+ -->.*?{re.escape(SKILL_RULE_END_PREFIX)}[A-Za-z0-9._-]+ -->\s*",
        flags=re.DOTALL,
    )
    cleaned = pattern.sub("\n", raw).strip()
    if cleaned:
        _atomic_write_text(md_path, cleaned + "\n")
    else:
        try:
            md_path.unlink(missing_ok=True)
        except OSError:
            pass


def _sync_agy_active_skills_rule_bundle(
    plugins_root: pathlib.Path,
    tool_id: str,
    block_body: str | None,
) -> None:
    """Maintain composable per-tool Always-On blocks inside `<plugins_root>/aiconomy-active-skills/rules/AGENTS.md`."""
    bundle_dir = plugins_root / AGY_ACTIVE_SKILLS_PLUGIN_DIR
    rules_md = bundle_dir / "rules" / "AGENTS.md"
    marker = bundle_dir / _AGY_SKILL_MARKER
    if block_body is None:
        if rules_md.is_file():
            still_has_content = _sync_keyed_skill_markdown_block(rules_md, tool_id, None)
            if not still_has_content and bundle_dir.is_dir():
                _force_rmtree(bundle_dir)
        elif bundle_dir.is_dir() and (marker.is_file() or bundle_dir.name == AGY_ACTIVE_SKILLS_PLUGIN_DIR):
            if not any(bundle_dir.rglob("AGENTS.md")):
                _force_rmtree(bundle_dir)
        return

    (bundle_dir / "rules").mkdir(parents=True, exist_ok=True)
    plugin_json = (
        json.dumps(
            {
                "name": AGY_ACTIVE_SKILLS_PLUGIN_DIR,
                "displayName": "AIconomy Active Skills Rules",
                "description": "Always-on activation rules for enabled skill packs and rules managed by AIconomy.",
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
    pjson_path = bundle_dir / "plugin.json"
    if not pjson_path.is_file() or pjson_path.read_text(encoding="utf-8", errors="replace") != plugin_json:
        _atomic_write_text(pjson_path, plugin_json)
    if not marker.is_file():
        _atomic_write_text(marker, "managed-by-aiconomy:active_skills\n")
    _sync_keyed_skill_markdown_block(rules_md, tool_id, block_body)


def _sync_cursor_skill_mdc(
    rules_dir: pathlib.Path,
    tool_id: str,
    tool_name: str,
    block_body: str | None,
) -> None:
    clean_id = _sanitize_skill_folder_name(tool_id)
    mdc_path = rules_dir / f"aiconomy-skill-{clean_id}.mdc"
    if block_body is None:
        if mdc_path.is_file():
            try:
                mdc_path.unlink(missing_ok=True)
            except OSError:
                pass
        return
    begin_tag, end_tag = skill_rule_tags(tool_id)
    safe_desc = re.sub(r"[\r\n]+", " ", tool_name or clean_id).strip()
    mdc_txt = (
        "---\n"
        f"description: AIconomy Always-On skill rule ({safe_desc})\n"
        "alwaysApply: true\n"
        "---\n\n"
        f"{begin_tag}\n{block_body.strip()}\n{end_tag}\n"
    )
    existing = mdc_path.read_text(encoding="utf-8", errors="replace") if mdc_path.is_file() else ""
    if mdc_txt != existing:
        _atomic_write_text(mdc_path, mdc_txt)


def has_skill_tool_always_on_rule(
    tool_id: str,
    client_code: str,
    *,
    home: pathlib.Path,
    agy_plugins_root: pathlib.Path | None = None,
    is_proj: bool = False,
    proj_root: pathlib.Path | None = None,
) -> tuple[bool, pathlib.Path]:
    """Return `(exists_on_disk, expected_rule_path)` for `tool_id`'s Always-On rule block on `client_code`."""
    clean_id = _sanitize_skill_folder_name(tool_id)
    begin_tag, _end_tag = skill_rule_tags(tool_id)
    if is_proj and proj_root is not None:
        if client_code == "AGY":
            rule_path = proj_root / ".agents" / "plugins" / AGY_ACTIVE_SKILLS_PLUGIN_DIR / "rules" / "AGENTS.md"
        elif client_code == "CDX":
            rule_path = proj_root / "AGENTS.md"
        elif client_code == "CLD":
            rule_path = proj_root / "CLAUDE.md"
        else:
            rule_path = proj_root / ".cursor" / "rules" / f"aiconomy-skill-{clean_id}.mdc"
    else:
        plug_root = agy_plugins_root or (home / ".gemini" / "config" / "plugins")
        if client_code == "AGY":
            rule_path = plug_root / AGY_ACTIVE_SKILLS_PLUGIN_DIR / "rules" / "AGENTS.md"
        elif client_code == "CDX":
            rule_path = home / ".codex" / "AGENTS.md"
        elif client_code == "CLD":
            rule_path = home / ".claude" / "CLAUDE.md"
        else:
            rule_path = home / ".cursor" / "rules" / f"aiconomy-skill-{clean_id}.mdc"
    exists = bool(
        rule_path.is_file()
        and begin_tag in rule_path.read_text(encoding="utf-8", errors="ignore")
    )
    return exists, rule_path


def _sync_skill_tool_always_on_rules(
    *,
    tool_id: str,
    tool_name: str,
    home: pathlib.Path,
    agy_plugins_root: pathlib.Path,
    installed_clients: set[str],
    want_agy: bool,
    want_cdx: bool,
    want_cld: bool,
    want_cur: bool,
    is_global_scope: bool,
    proj_scope: str,
    projects_map: dict[str, str] | None,
    rule_body: str | None,
) -> None:
    """Write or cleanly remove `tool_id`'s Always-On rule block across AGY, CDX, CLD, and CUR."""
    eff_body = rule_body if (rule_body and rule_body.strip()) else None

    if want_agy and eff_body and is_global_scope and ("AGY" in installed_clients or agy_plugins_root.parent.is_dir()):
        _sync_agy_active_skills_rule_bundle(agy_plugins_root, tool_id, eff_body)
    else:
        _sync_agy_active_skills_rule_bundle(agy_plugins_root, tool_id, None)

    cdx_global_md = home / ".codex" / "AGENTS.md"
    if want_cdx and eff_body and is_global_scope and ("CDX" in installed_clients or cdx_global_md.parent.is_dir()):
        _sync_keyed_skill_markdown_block(cdx_global_md, tool_id, eff_body)
    else:
        _sync_keyed_skill_markdown_block(cdx_global_md, tool_id, None)

    cld_global_md = home / ".claude" / "CLAUDE.md"
    if want_cld and eff_body and is_global_scope and ("CLD" in installed_clients or cld_global_md.parent.is_dir()):
        _sync_keyed_skill_markdown_block(cld_global_md, tool_id, eff_body)
    else:
        _sync_keyed_skill_markdown_block(cld_global_md, tool_id, None)

    cur_global_rules = home / ".cursor" / "rules"
    if want_cur and eff_body and is_global_scope and ("CUR" in installed_clients or (home / ".cursor").is_dir()):
        _sync_cursor_skill_mdc(cur_global_rules, tool_id, tool_name, eff_body)
    else:
        _sync_cursor_skill_mdc(cur_global_rules, tool_id, tool_name, None)

    if not projects_map:
        return
    for p_key, p_str in projects_map.items():
        p_root = pathlib.Path(p_str)
        if not p_root.is_dir():
            continue
        is_target_proj = (not is_global_scope) and (p_key == proj_scope)
        _sync_agy_active_skills_rule_bundle(
            p_root / ".agents" / "plugins",
            tool_id,
            eff_body if (is_target_proj and want_agy) else None,
        )
        _sync_keyed_skill_markdown_block(
            p_root / "AGENTS.md",
            tool_id,
            eff_body if (is_target_proj and want_cdx) else None,
        )
        _sync_keyed_skill_markdown_block(
            p_root / "CLAUDE.md",
            tool_id,
            eff_body if (is_target_proj and want_cld) else None,
        )
        _sync_cursor_skill_mdc(
            p_root / ".cursor" / "rules",
            tool_id,
            tool_name,
            eff_body if (is_target_proj and want_cur) else None,
        )


def _dedupe_yaml_frontmatter_keys(md_text: str) -> str:
    m_fm = re.match(r"\A(---\r?\n)(.*?\r?\n)(---(?:\r?\n|\Z))(.*)\Z", md_text, flags=re.DOTALL)
    if not m_fm:
        return md_text
    fm_body, close_delim, rest_body = m_fm.group(2), m_fm.group(3), m_fm.group(4)
    lines = fm_body.splitlines()
    out_lines: list[str] = []
    seen_per_indent: dict[int, set[str]] = {}
    block_scalar_parent_indent: int | None = None
    skip_duplicate_indent: int | None = None

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            if skip_duplicate_indent is None:
                out_lines.append(line)
            continue

        cur_indent = len(line) - len(line.lstrip(" "))
        if block_scalar_parent_indent is not None:
            if cur_indent > block_scalar_parent_indent:
                out_lines.append(line)
                continue
            block_scalar_parent_indent = None

        if skip_duplicate_indent is not None:
            if cur_indent > skip_duplicate_indent:
                continue
            skip_duplicate_indent = None

        m_seq = re.match(r"^(\s*)-\s+", line)
        if m_seq:
            seq_indent = len(m_seq.group(1))
            for d in [k for k in seen_per_indent if k >= seq_indent]:
                seen_per_indent.pop(d, None)
            out_lines.append(line)
            continue

        m_key = re.match(r"^(\s*)([A-Za-z0-9_-]+)\s*:(.*)$", line)
        if m_key:
            indent = len(m_key.group(1))
            key = m_key.group(2)
            val_rest = m_key.group(3).strip()
            for deeper in [k for k in seen_per_indent if k > indent]:
                seen_per_indent.pop(deeper, None)
            bucket = seen_per_indent.setdefault(indent, set())
            if key in bucket:
                skip_duplicate_indent = indent
                continue
            bucket.add(key)
            if re.match(r"^[|>][+-]?\d*(?:\s+#.*)?$", val_rest):
                block_scalar_parent_indent = indent
        out_lines.append(line)

    return "---\n" + "\n".join(out_lines) + "\n" + close_delim + rest_body


_AGY_SKILL_MARKER = ".aiconomy_managed"
_IGNORED_SKILL_SUBDIRS: frozenset[str] = frozenset(
    {
        "skills_disabled",
        "inactive-skills",
        "disabled-skills",
        ".git",
        ".agents",
        "node_modules",
        "__pycache__",
        "references",
        "template",
        "templates",
    }
)


def _sanitize_skill_folder_name(raw_name: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw_name or "").strip()).strip("._-")
    return clean or "skill"


def _remove_agy_skill_mirrors(agy_skills_root: pathlib.Path, mirror_prefix: str) -> None:
    """Remove AIconomy-managed Antigravity skill mirror folders for ``mirror_prefix``."""
    if not agy_skills_root.is_dir():
        return
    prefix_clean = _sanitize_skill_folder_name(mirror_prefix)
    direct = agy_skills_root / prefix_clean
    if direct.is_dir() and ((direct / _AGY_SKILL_MARKER).is_file() or prefix_clean == "caveman"):
        _force_rmtree(direct)
    for child in list(agy_skills_root.iterdir()):
        if not child.is_dir():
            continue
        if child.name.startswith(f"{prefix_clean}__") and (child / _AGY_SKILL_MARKER).is_file():
            _force_rmtree(child)


def _copy_single_skill_to_agy(
    src_dir: pathlib.Path,
    dst_dir: pathlib.Path,
    owner_id: str = "",
) -> None:
    if dst_dir.exists():
        _force_rmtree(dst_dir)
    dst_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        src_dir,
        dst_dir,
        ignore=shutil.ignore_patterns(".git", "__pycache__", ".DS_Store"),
    )
    dst_skill_md = dst_dir / "SKILL.md"
    if dst_skill_md.is_file():
        raw_md = dst_skill_md.read_text(encoding="utf-8", errors="replace")
        fixed_md = _dedupe_yaml_frontmatter_keys(raw_md)
        if fixed_md != raw_md:
            _atomic_write_text(dst_skill_md, fixed_md)
    marker_txt = f"managed-by-aiconomy:{owner_id}\n" if owner_id else "managed-by-aiconomy\n"
    _atomic_write_text(dst_dir / _AGY_SKILL_MARKER, marker_txt)


_SKILL_MD_FRONTMATTER_READ_BYTES: int = 16384


def _parse_skill_md_frontmatter_checked(skill_md: pathlib.Path) -> tuple[str, str, bool]:
    """Extract (name, description, read_ok) from SKILL.md YAML frontmatter without reading unbounded tails."""
    try:
        with open(skill_md, "rb") as fh:
            raw = fh.read(_SKILL_MD_FRONTMATTER_READ_BYTES)
        txt = raw.decode("utf-8", errors="ignore")[:2500]
    except OSError:
        return "", "", False
    name = ""
    desc = ""
    if txt.lstrip().startswith("---"):
        parts = txt.lstrip().split("---", 2)
        if len(parts) >= 3:
            fm = parts[1]
            m_n = re.search(r"(?m)^\s*name\s*:\s*['\"]?([^'\"\r\n]+?)['\"]?\s*$", fm)
            if m_n:
                name = m_n.group(1).strip()
            m_d = re.search(r"(?m)^\s*description\s*:\s*['\"]?([^'\"\r\n]+?)['\"]?\s*$", fm)
            if m_d:
                desc = m_d.group(1).strip()
    return name, desc, True


def _parse_skill_md_frontmatter(skill_md: pathlib.Path) -> tuple[str, str]:
    """Extract (name, description) from SKILL.md YAML frontmatter if present."""
    name, desc, _ok = _parse_skill_md_frontmatter_checked(skill_md)
    return name, desc


_SKILL_PACK_ITEMS_CACHE_LOCK = threading.Lock()
_SkillSigEntry = tuple[str, int, int, int, int, int, int, int, int, int]
_SKILL_PACK_ITEMS_CACHE: dict[str, tuple[tuple[_SkillSigEntry, ...], list[dict[str, str]]]] = {}


def _skill_md_sig_tuple(md_path: pathlib.Path, now_ns: int) -> tuple[int, int, int, int, int, int, int]:
    """Return (mtime_ns, ctime_ns, change_ns, usn, size, ino, racy_digest) for deterministic NTFS SKILL.md cache coherence."""
    try:
        st = md_path.stat()
    except OSError:
        return (0, 0, 0, 0, -1, 0, -1)
    mtime_ns = st.st_mtime_ns
    ctime_ns = st.st_ctime_ns
    change_ns, usn = ntfs_meta_sig(md_path, include_usn=True)
    size = st.st_size
    ino = st.st_ino
    if is_racy_stat_ns(now_ns, mtime_ns, ctime_ns, change_ns, NTFS_RACY_WINDOW_NS):
        try:
            with open(md_path, "rb") as fh:
                head = fh.read(_SKILL_MD_FRONTMATTER_READ_BYTES)
            racy_digest = int.from_bytes(hashlib.blake2b(head, digest_size=8).digest(), "little") or 1
        except OSError:
            racy_digest = -1
    else:
        racy_digest = 0
    return (mtime_ns, ctime_ns, change_ns, usn, size, ino, racy_digest)


def _walk_skill_pack_tree(
    src_dir: pathlib.Path,
) -> tuple[tuple[_SkillSigEntry, ...], list[pathlib.Path]]:
    """Prune ignored subdirs (.git, node_modules, template, etc.) while collecting racy-safe SKILL.md signature."""
    now_ns = time.time_ns()
    sig_entries: list[_SkillSigEntry] = []
    md_files: list[pathlib.Path] = []
    for cur_root, dirs, files in os.walk(src_dir):
        dirs[:] = sorted(d for d in dirs if d.lower() not in _IGNORED_SKILL_SUBDIRS)
        cur_path = pathlib.Path(cur_root)
        try:
            rel_str = str(cur_path.relative_to(src_dir))
        except ValueError:
            rel_str = ""
        try:
            dir_mtime = cur_path.stat().st_mtime_ns
            dir_change, _ = ntfs_meta_sig(cur_path, include_usn=False)
        except OSError:
            dir_mtime = 0
            dir_change = 0
        if "SKILL.md" in files:
            md_path = cur_path / "SKILL.md"
            md_mtime, md_ctime, md_change, md_usn, md_size, md_ino, md_digest = _skill_md_sig_tuple(md_path, now_ns)
            if cur_path != src_dir:
                md_files.append(md_path)
        else:
            md_mtime, md_ctime, md_change, md_usn, md_size, md_ino, md_digest = (0, 0, 0, 0, -1, 0, 0)
        sig_entries.append(
            (rel_str, dir_mtime, dir_change, md_mtime, md_ctime, md_change, md_usn, md_size, md_ino, md_digest)
        )
    md_files.sort()
    return tuple(sig_entries), md_files


def discover_custom_skill_pack_items(
    tool_id: str,
    *,
    agents_root: pathlib.Path | None = None,
) -> list[dict[str, str]]:
    """Dynamically discover all SKILL.md sub-skills inside a cloned custom skill pack (zero hardcoding)."""
    root = agents_root or (pathlib.Path.home() / ".agents")
    active_dir = root / "skills" / tool_id
    disabled_dir = root / "skills_disabled" / tool_id
    src_dir = active_dir if active_dir.is_dir() else (disabled_dir if disabled_dir.is_dir() else None)
    if src_dir is None:
        return []

    cache_key = f"{tool_id}::{src_dir.resolve()}"
    root_md = src_dir / "SKILL.md"
    if root_md.is_file():
        try:
            dir_mtime = src_dir.stat().st_mtime_ns
            dir_change, _ = ntfs_meta_sig(src_dir, include_usn=False)
        except OSError:
            dir_mtime = 0
            dir_change = 0
        md_mtime, md_ctime, md_change, md_usn, md_size, md_ino, md_digest = _skill_md_sig_tuple(root_md, time.time_ns())
        root_sig: tuple[_SkillSigEntry, ...] = (
            (".", dir_mtime, dir_change, md_mtime, md_ctime, md_change, md_usn, md_size, md_ino, md_digest),
        )
        if md_digest >= 0:
            with _SKILL_PACK_ITEMS_CACHE_LOCK:
                cached = _SKILL_PACK_ITEMS_CACHE.get(cache_key)
                if cached is not None and cached[0] == root_sig:
                    return [dict(it) for it in cached[1]]
        fm_name, fm_desc, read_ok = _parse_skill_md_frontmatter_checked(root_md)
        sid = _sanitize_skill_folder_name(tool_id)
        single = [{"id": sid, "name": fm_name or tool_id, "description": fm_desc}]
        if read_ok and md_digest >= 0:
            with _SKILL_PACK_ITEMS_CACHE_LOCK:
                _SKILL_PACK_ITEMS_CACHE[cache_key] = (root_sig, single)
        return [dict(it) for it in single]

    sig, md_files = _walk_skill_pack_tree(src_dir)
    sig_readable = all(entry[9] >= 0 for entry in sig)
    if sig_readable:
        with _SKILL_PACK_ITEMS_CACHE_LOCK:
            cached = _SKILL_PACK_ITEMS_CACHE.get(cache_key)
            if cached is not None and cached[0] == sig:
                return [dict(it) for it in cached[1]]

    out: list[dict[str, str]] = []
    seen: set[str] = set()
    all_reads_ok = sig_readable
    for skill_md in md_files:
        sub_id = _sanitize_skill_folder_name(skill_md.parent.name)
        if not sub_id or sub_id.lower() in _IGNORED_SKILL_SUBDIRS or sub_id in seen:
            continue
        seen.add(sub_id)
        fm_name, fm_desc, read_ok = _parse_skill_md_frontmatter_checked(skill_md)
        if not read_ok:
            all_reads_ok = False
        out.append({"id": sub_id, "name": fm_name or sub_id, "description": fm_desc})
    if all_reads_ok:
        with _SKILL_PACK_ITEMS_CACHE_LOCK:
            _SKILL_PACK_ITEMS_CACHE[cache_key] = (sig, out)
    return [dict(it) for it in out]


def _mirror_skill_dir_to_agy(
    src_dir: pathlib.Path,
    agy_skills_root: pathlib.Path,
    mirror_prefix: str,
    owner_id: str = "",
    excluded_subskills: set[str] | None = None,
) -> int:
    """Mirror one or more SKILL.md folders from ``src_dir`` into a target skills directory."""
    eff_owner = owner_id or mirror_prefix
    excl = {s.strip() for s in (excluded_subskills or set()) if s and s.strip()}
    if owner_id:
        _clean_managed_skills_in_dir(agy_skills_root, owner_id=eff_owner)
    else:
        _remove_agy_skill_mirrors(agy_skills_root, mirror_prefix)
    if not src_dir.is_dir():
        return 0
    prefix_clean = _sanitize_skill_folder_name(mirror_prefix)
    if (src_dir / "SKILL.md").is_file():
        if prefix_clean in excl:
            return 0
        dst_f = agy_skills_root / prefix_clean
        if dst_f.exists() and not (dst_f / _AGY_SKILL_MARKER).is_file() and prefix_clean != "caveman":
            return 0
        _copy_single_skill_to_agy(src_dir, dst_f, owner_id=eff_owner)
        return 1

    copied = 0
    seen_names: set[str] = set()
    _sig, md_files = _walk_skill_pack_tree(src_dir)
    for skill_md in md_files:
        skill_dir = skill_md.parent
        sub_name = _sanitize_skill_folder_name(skill_dir.name)
        if sub_name.lower() in _IGNORED_SKILL_SUBDIRS or sub_name in excl:
            continue
        target_name = f"{prefix_clean}__{sub_name}"
        if target_name in seen_names:
            continue
        seen_names.add(target_name)
        dst_f = agy_skills_root / target_name
        if dst_f.exists() and not (dst_f / _AGY_SKILL_MARKER).is_file():
            continue
        _copy_single_skill_to_agy(skill_dir, dst_f, owner_id=eff_owner)
        copied += 1
    return copied


def _sync_caveman_always_on_rules(
    *,
    home: pathlib.Path,
    agy_plugins_root: pathlib.Path,
    installed_clients: set[str],
    want_agy: bool,
    want_cdx: bool,
    want_cld: bool,
    want_cur: bool,
    is_global_scope: bool,
    proj_scope: str,
    projects_map: dict[str, str] | None,
    rule_body: str | None,
) -> None:
    """Write or cleanly remove Always-On Caveman rules across AGY, CDX, CLD, and CUR (global or project-scoped)."""
    # 1. Global rules
    if want_agy and is_global_scope and ("AGY" in installed_clients or agy_plugins_root.parent.is_dir()):
        _sync_agy_caveman_rule_bundle(agy_plugins_root, rule_body)
    else:
        _sync_agy_caveman_rule_bundle(agy_plugins_root, None)

    cdx_global_md = home / ".codex" / "AGENTS.md"
    if want_cdx and is_global_scope and ("CDX" in installed_clients or cdx_global_md.parent.is_dir()):
        _sync_marked_markdown_block(cdx_global_md, rule_body)
    else:
        _sync_marked_markdown_block(cdx_global_md, None)

    cld_global_md = home / ".claude" / "CLAUDE.md"
    if want_cld and is_global_scope and ("CLD" in installed_clients or cld_global_md.parent.is_dir()):
        _sync_marked_markdown_block(cld_global_md, rule_body)
    else:
        _sync_marked_markdown_block(cld_global_md, None)

    cur_global_rules = home / ".cursor" / "rules"
    if want_cur and is_global_scope and ("CUR" in installed_clients or (home / ".cursor").is_dir()):
        _sync_cursor_caveman_mdc(cur_global_rules, rule_body)
    else:
        _sync_cursor_caveman_mdc(cur_global_rules, None)

    # 2. Project-scoped rules
    if not projects_map:
        return
    for p_key, p_str in projects_map.items():
        p_root = pathlib.Path(p_str)
        if not p_root.is_dir():
            continue
        is_target_proj = (not is_global_scope) and (p_key == proj_scope)
        _sync_agy_caveman_rule_bundle(
            p_root / ".agents" / "plugins",
            rule_body if (is_target_proj and want_agy) else None,
        )
        _sync_marked_markdown_block(
            p_root / "AGENTS.md",
            rule_body if (is_target_proj and want_cdx) else None,
        )
        _sync_marked_markdown_block(
            p_root / "CLAUDE.md",
            rule_body if (is_target_proj and want_cld) else None,
        )
        _sync_cursor_caveman_mdc(
            p_root / ".cursor" / "rules",
            rule_body if (is_target_proj and want_cur) else None,
        )


def sync_caveman_on_disk(
    caveman_tool: ToolSpec,
    agents_root: pathlib.Path | None = None,
    agy_skills_root: pathlib.Path | None = None,
    lang: str = "en",
    runtime_active: bool = True,
    projects_map: dict[str, str] | None = None,
    home_dir: pathlib.Path | None = None,
) -> tuple[bool, str]:
    """Enable/disable Caveman on disk (Always-On rule + SKILL.md, global or project-scoped, isolated per client)."""
    with _CONFIG_LOCK:
        is_tr = lang == "tr"
        if home_dir is not None:
            home = home_dir
        elif agents_root is not None:
            home = agents_root.parent
        else:
            home = pathlib.Path.home()

        root = agents_root or (home / ".agents")
        if agy_skills_root is not None:
            agy_root = agy_skills_root
            agy_plugins_root = agy_skills_root.parent / "plugins"
        elif agents_root is not None and home_dir is None:
            agy_root = agents_root / "_agy_skills"
            agy_plugins_root = agents_root / "_agy_plugins"
        else:
            agy_root = home / ".gemini" / "config" / "skills"
            agy_plugins_root = home / ".gemini" / "config" / "plugins"

        installed_clients = detect_installed_ai_clients(home)
        active_dir = root / "skills" / "caveman"
        disabled_dir = root / "skills_disabled" / "caveman"

        if not active_dir.is_dir() and not disabled_dir.is_dir():
            _remove_agy_skill_mirrors(agy_root, "caveman")
            _sync_caveman_always_on_rules(
                home=home,
                agy_plugins_root=agy_plugins_root,
                installed_clients=installed_clients,
                want_agy=False,
                want_cdx=False,
                want_cld=False,
                want_cur=False,
                is_global_scope=True,
                proj_scope="GLOBAL",
                projects_map=projects_map,
                rule_body=None,
            )
            if projects_map:
                for p_str in projects_map.values():
                    _clean_managed_skills_in_dir(pathlib.Path(p_str) / ".agent" / "skills", owner_id="caveman")
                    _clean_managed_skills_in_dir(pathlib.Path(p_str) / ".agents" / "skills", owner_id="caveman")
            msg = (
                "Caveman kuralı diske kurulu değil."
                if is_tr
                else "Caveman rule is not installed on disk."
            )
            return False, msg

        want_base = bool(runtime_active and getattr(caveman_tool, "in_workspace", True) and caveman_tool.enabled)
        want_agy = bool(want_base and caveman_tool.clients.get("AGY", False))
        want_cdx = bool(want_base and caveman_tool.clients.get("CDX", False))
        want_cld = bool(want_base and caveman_tool.clients.get("CLD", False))
        want_cur = bool(want_base and caveman_tool.clients.get("CUR", False))
        want_agents = bool(want_cdx or want_cld or want_cur)
        proj_scope = str(getattr(caveman_tool, "project_scope", "GLOBAL") or "GLOBAL")
        is_global_scope = proj_scope == "GLOBAL" or not projects_map or proj_scope not in projects_map

        if not want_agy and not want_agents:
            if active_dir.is_dir():
                disabled_dir.parent.mkdir(parents=True, exist_ok=True)
                if disabled_dir.exists():
                    _force_rmtree(disabled_dir)
                shutil.move(str(active_dir), str(disabled_dir))
            _remove_agy_skill_mirrors(agy_root, "caveman")
            _sync_caveman_always_on_rules(
                home=home,
                agy_plugins_root=agy_plugins_root,
                installed_clients=installed_clients,
                want_agy=False,
                want_cdx=False,
                want_cld=False,
                want_cur=False,
                is_global_scope=True,
                proj_scope=proj_scope,
                projects_map=projects_map,
                rule_body=None,
            )
            if projects_map:
                for p_str in projects_map.values():
                    _clean_managed_skills_in_dir(pathlib.Path(p_str) / ".agent" / "skills", owner_id="caveman")
                    _clean_managed_skills_in_dir(pathlib.Path(p_str) / ".agents" / "skills", owner_id="caveman")
            msg = (
                "Caveman disk üzerinde devre dışı bırakıldı."
                if is_tr
                else "Caveman disabled on disk."
            )
            return True, msg

        # Position master copy according to whether global Codex/Claude/Cursor (~/.agents/skills) is enabled
        if want_agents and is_global_scope:
            if not active_dir.is_dir() and disabled_dir.is_dir():
                active_dir.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(disabled_dir), str(active_dir))
            master_dir = active_dir
        else:
            if active_dir.is_dir():
                disabled_dir.parent.mkdir(parents=True, exist_ok=True)
                if disabled_dir.exists():
                    _force_rmtree(disabled_dir)
                shutil.move(str(active_dir), str(disabled_dir))
            master_dir = disabled_dir

        m_idx = max(0, min(int(caveman_tool.mode_index), 2))
        skill_md = master_dir / "SKILL.md"
        if skill_md.is_file():
            orig_txt = skill_md.read_text(encoding="utf-8", errors="replace")
            cleaned = re.sub(
                rf"\n*{re.escape(CAVEMAN_BEGIN_TAG)}.*?{re.escape(CAVEMAN_END_TAG)}\s*",
                "",
                orig_txt,
                flags=re.DOTALL,
            ).rstrip()
            directive = _CAVEMAN_MODE_DIRECTIVES[m_idx]
            new_txt = f"{cleaned}\n\n{CAVEMAN_BEGIN_TAG}\n{directive}\n{CAVEMAN_END_TAG}\n"
            if new_txt != orig_txt:
                _atomic_write_text(skill_md, new_txt)

        # Antigravity automatically reads top-level ~/.agents/skills/<dir>/SKILL.md; skip duplicate agy_root copy when want_agents is also active
        if want_agy and not want_agents and is_global_scope:
            _mirror_skill_dir_to_agy(master_dir, agy_root, "caveman")
        else:
            _remove_agy_skill_mirrors(agy_root, "caveman")

        if projects_map:
            for p_key, p_str in projects_map.items():
                p_root = pathlib.Path(p_str)
                if is_global_scope or p_key != proj_scope or not want_agy:
                    _clean_managed_skills_in_dir(p_root / ".agent" / "skills", owner_id="caveman")
                if is_global_scope or p_key != proj_scope or not want_agents:
                    _clean_managed_skills_in_dir(p_root / ".agents" / "skills", owner_id="caveman")
            if not is_global_scope:
                p_target = pathlib.Path(projects_map[proj_scope])
                if p_target.is_dir():
                    if want_agy:
                        _mirror_skill_dir_to_agy(
                            master_dir, p_target / ".agent" / "skills", "caveman", owner_id="caveman"
                        )
                    if want_agents:
                        _mirror_skill_dir_to_agy(
                            master_dir, p_target / ".agents" / "skills", "caveman", owner_id="caveman"
                        )

        rule_body = _build_caveman_rule_markdown(m_idx)
        _sync_caveman_always_on_rules(
            home=home,
            agy_plugins_root=agy_plugins_root,
            installed_clients=installed_clients,
            want_agy=want_agy,
            want_cdx=want_cdx,
            want_cld=want_cld,
            want_cur=want_cur,
            is_global_scope=is_global_scope,
            proj_scope=proj_scope,
            projects_map=projects_map,
            rule_body=rule_body,
        )

        modes = localized_tool_modes(caveman_tool, lang)
        mode_lbl = modes[m_idx] if m_idx < len(modes) else "Full (-65%)"
        msg = (
            f"Caveman aktif ({mode_lbl})."
            if is_tr
            else f"Caveman enabled ({mode_lbl})."
        )
        return True, msg


_TRELLIS_RES_BY_MODE: dict[int, int] = {0: 512, 1: 1024, 2: 1536}


def _build_trellis_always_on_rule(
    root_dir: pathlib.Path,
    port: int,
    default_res: int,
) -> str:
    """Build compact Always-On agent instructions for an AIconomy-managed local TRELLIS.2 GPU server."""
    base_url = f"http://127.0.0.1:{int(port or 8790)}"
    gen_py = root_dir / "generate.py"
    cli_exe = root_dir / "runtime" / "trellis-cli.exe"
    lines = [
        "# AIconomy Local 3D Engine: TRELLIS.2 GPU Server (ALWAYS ON)",
        "",
        f"- **Managed Server URL:** `{base_url}` (default resolution: `{default_res}px`, install dir: `{root_dir}`).",
        "- **Lifecycle Managed by AIconomy:** `trellis-server.exe` is started and stopped automatically by AIconomy (per-stage GPU load/free; near-zero idle VRAM). **NEVER** run `start.ps1` or `stop.ps1` to restart or kill the server between batches.",
        f"- **Health Check (Zero-Hang):** Use `curl.exe -s {base_url}/health`, `Invoke-RestMethod {base_url}/health`, or `Invoke-WebRequest -UseBasicParsing -Uri '{base_url}/health' -TimeoutSec 2`. **NEVER** call `Invoke-WebRequest` without `-UseBasicParsing` in Windows PowerShell 5.1 (it hangs headless shells waiting on IE/MSHTML).",
        f"- **Direct HTTP 3D Generation (No Python Needed):** `curl.exe -fS -X POST {base_url}/generate -F \"image=@input.png\" -F \"resolution={default_res}\" -F \"seed=42\" -F \"bg_removal=birefnet\" -F \"webp=off\" -o output.glb`",
    ]
    if gen_py.is_file():
        lines.append(
            f"- **Python Helper:** `python \"{gen_py}\" <input.png> <output.glb> --resolution {default_res} --port {int(port or 8790)}`"
        )
    if cli_exe.is_file():
        lines.append(
            f"- **Offline CLI Fallback (only if server unreachable):** `\"{cli_exe}\" -m \"{root_dir / 'models'}\" -i <input.png> -o <output.glb> --res {default_res}`"
        )
    return "\n".join(lines)


def sync_trellis_rule_on_disk(
    tool: ToolSpec,
    *,
    home_dir: pathlib.Path | None = None,
    agy_plugins_root: pathlib.Path | None = None,
    runtime_active: bool = True,
    projects_map: dict[str, str] | None = None,
    lang: str = "en",
    installed_clients: set[str] | None = None,
) -> str:
    """Sync the Always-On TRELLIS.2 agent rule across enabled AI clients and auto-repair legacy ``start.ps1``."""
    home = home_dir or pathlib.Path.home()
    eff_agy_plugins = agy_plugins_root or (home / ".gemini" / "config" / "plugins")
    eff_installed = installed_clients if installed_clients is not None else detect_installed_ai_clients(home)

    root_str = (tool.param_value or "").strip()
    root_p = pathlib.Path(root_str) if root_str else None
    has_runtime = bool(
        root_p is not None
        and (
            (root_p / "runtime" / "trellis-server.exe").is_file()
            or (root_p / "runtime" / "trellis-cli.exe").is_file()
        )
    )
    want_on = bool(runtime_active and getattr(tool, "in_workspace", True) and tool.enabled and has_runtime)
    want_agy = bool(want_on and tool.clients.get("AGY", False))
    want_cdx = bool(want_on and tool.clients.get("CDX", False))
    want_cld = bool(want_on and tool.clients.get("CLD", False))
    want_cur = bool(want_on and tool.clients.get("CUR", False))

    rule_body: str | None = None
    if want_on and root_p is not None and (want_agy or want_cdx or want_cld or want_cur):
        from .trellis_installer import repair_legacy_trellis_start_script

        repair_legacy_trellis_start_script(root_p)
        eff_port = int(tool.port or 8790)
        eff_res = _TRELLIS_RES_BY_MODE.get(int(getattr(tool, "mode_index", 1)), 1024)
        rule_body = _build_trellis_always_on_rule(root_p, eff_port, eff_res)

    _sync_skill_tool_always_on_rules(
        tool_id="trellis",
        tool_name=tool.name,
        home=home,
        agy_plugins_root=eff_agy_plugins,
        installed_clients=eff_installed,
        want_agy=want_agy,
        want_cdx=want_cdx,
        want_cld=want_cld,
        want_cur=want_cur,
        is_global_scope=True,
        proj_scope="GLOBAL",
        projects_map=projects_map,
        rule_body=rule_body,
    )
    if rule_body is not None:
        return (
            f"TRELLIS kuralı senkronize edildi (:{int(tool.port or 8790)})"
            if lang == "tr"
            else f"Synced TRELLIS rule (:{int(tool.port or 8790)})"
        )
    return ""


def sync_custom_skill_tools_on_disk(
    tools: list[ToolSpec],
    agents_root: pathlib.Path | None = None,
    agy_skills_root: pathlib.Path | None = None,
    lang: str = "en",
    runtime_active: bool = True,
    projects_map: dict[str, str] | None = None,
    home_dir: pathlib.Path | None = None,
) -> list[str]:
    """Sync Git-cloned custom skill packs / rules (plus Always-On activation rules) across global or project-scoped AGY and Agents directories."""
    with _CONFIG_LOCK:
        is_tr = lang == "tr"
        if home_dir is not None:
            home = home_dir
        elif agents_root is not None:
            home = agents_root.parent
        else:
            home = pathlib.Path.home()

        root = agents_root or (home / ".agents")
        if agy_skills_root is not None:
            agy_root = agy_skills_root
            if agy_skills_root.parent.name == "config":
                agy_plugins_root = agy_skills_root.parent / "plugins"
            else:
                agy_plugins_root = home / ".gemini" / "config" / "plugins"
        elif agents_root is not None and home_dir is None:
            agy_root = agents_root / "_agy_skills"
            agy_plugins_root = home / ".gemini" / "config" / "plugins"
        else:
            agy_root = home / ".gemini" / "config" / "skills"
            agy_plugins_root = home / ".gemini" / "config" / "plugins"

        installed_clients = detect_installed_ai_clients(home)
        messages: list[str] = []
        for t in tools:
            if t.id in ("blender_skills", "caveman"):
                continue
            if t.id == "trellis":
                tr_msg = sync_trellis_rule_on_disk(
                    t,
                    home_dir=home,
                    agy_plugins_root=agy_plugins_root,
                    runtime_active=runtime_active,
                    projects_map=projects_map,
                    lang=lang,
                    installed_clients=installed_clients,
                )
                if tr_msg:
                    messages.append(tr_msg)
                continue
            is_skill_tool = (
                t.kind in ("skill_pack", "rule")
                or (t.install_cmd or "").strip().startswith("git clone ")
            )
            if not is_skill_tool or t.mcp_server_key:
                continue

            active_dir = root / "skills" / t.id
            disabled_dir = root / "skills_disabled" / t.id
            if not active_dir.is_dir() and not disabled_dir.is_dir():
                _clean_managed_skills_in_dir(root / "skills", owner_id=t.id)
                _remove_agy_skill_mirrors(root / "skills", t.id)
                _remove_agy_skill_mirrors(agy_root, t.id)
                _sync_skill_tool_always_on_rules(
                    tool_id=t.id,
                    tool_name=t.name,
                    home=home,
                    agy_plugins_root=agy_plugins_root,
                    installed_clients=installed_clients,
                    want_agy=False,
                    want_cdx=False,
                    want_cld=False,
                    want_cur=False,
                    is_global_scope=True,
                    proj_scope="GLOBAL",
                    projects_map=projects_map,
                    rule_body=None,
                )
                if projects_map:
                    for p_str in projects_map.values():
                        _clean_managed_skills_in_dir(pathlib.Path(p_str) / ".agent" / "skills", owner_id=t.id)
                        _clean_managed_skills_in_dir(pathlib.Path(p_str) / ".agents" / "skills", owner_id=t.id)
                continue

            want_on = bool(runtime_active and getattr(t, "in_workspace", True) and t.enabled)
            want_agy = bool(want_on and t.clients.get("AGY", False))
            want_cdx = bool(want_on and t.clients.get("CDX", False))
            want_cld = bool(want_on and t.clients.get("CLD", False))
            want_cur = bool(want_on and t.clients.get("CUR", False))
            want_agents = bool(want_cdx or want_cld or want_cur)
            proj_scope = str(getattr(t, "project_scope", "GLOBAL") or "GLOBAL")
            is_global_scope = (
                not getattr(t, "scope_selectable", True)
                or proj_scope == "GLOBAL"
                or not projects_map
                or proj_scope not in projects_map
            )

            if not want_agy and not want_agents:
                if active_dir.is_dir():
                    disabled_dir.parent.mkdir(parents=True, exist_ok=True)
                    if disabled_dir.exists():
                        _force_rmtree(disabled_dir)
                    shutil.move(str(active_dir), str(disabled_dir))
                _clean_managed_skills_in_dir(root / "skills", owner_id=t.id)
                _remove_agy_skill_mirrors(agy_root, t.id)
                _sync_skill_tool_always_on_rules(
                    tool_id=t.id,
                    tool_name=t.name,
                    home=home,
                    agy_plugins_root=agy_plugins_root,
                    installed_clients=installed_clients,
                    want_agy=False,
                    want_cdx=False,
                    want_cld=False,
                    want_cur=False,
                    is_global_scope=True,
                    proj_scope=proj_scope,
                    projects_map=projects_map,
                    rule_body=None,
                )
                if projects_map:
                    for p_str in projects_map.values():
                        _clean_managed_skills_in_dir(pathlib.Path(p_str) / ".agent" / "skills", owner_id=t.id)
                        _clean_managed_skills_in_dir(pathlib.Path(p_str) / ".agents" / "skills", owner_id=t.id)
                messages.append(f"{t.name}: {'devre dışı' if is_tr else 'disabled'}")
                continue

            disabled_sub = {str(s).strip() for s in (getattr(t, "disabled_subskills", None) or []) if str(s).strip()}

            if want_agents and is_global_scope and not disabled_sub:
                _clean_managed_skills_in_dir(root / "skills", owner_id=t.id)
                if not active_dir.is_dir() and disabled_dir.is_dir():
                    active_dir.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(disabled_dir), str(active_dir))
                master_dir = active_dir
            else:
                if active_dir.is_dir():
                    disabled_dir.parent.mkdir(parents=True, exist_ok=True)
                    if disabled_dir.exists():
                        _force_rmtree(disabled_dir)
                    shutil.move(str(active_dir), str(disabled_dir))
                master_dir = disabled_dir
                if want_agents and is_global_scope and disabled_sub:
                    # Keep the git repo pristine in skills_disabled/ while mirroring ONLY active sub-skills into ~/.agents/skills/
                    mirrored_agents = _mirror_skill_dir_to_agy(
                        master_dir,
                        root / "skills",
                        t.id,
                        owner_id=t.id,
                        excluded_subskills=disabled_sub,
                    )
                else:
                    mirrored_agents = 0
                    _clean_managed_skills_in_dir(root / "skills", owner_id=t.id)

            # Antigravity natively scans top-level ~/.agents/skills/<dir>/SKILL.md (single-skill or selective <id>__<sub>),
            # so avoid mirroring a second copy into ~/.gemini/config/skills when want_agents already exposed top-level skills.
            agents_covers_global_agy = bool(
                want_agents and is_global_scope and (bool(disabled_sub) or (master_dir / "SKILL.md").is_file())
            )
            if want_agy and is_global_scope and not agents_covers_global_agy:
                mirrored = _mirror_skill_dir_to_agy(
                    master_dir, agy_root, t.id, excluded_subskills=disabled_sub
                )
                messages.append(
                    f"{t.name}: AGY ({mirrored} skill)" if is_tr else f"{t.name}: AGY ({mirrored} skill(s))"
                )
            else:
                _remove_agy_skill_mirrors(agy_root, t.id)
                if want_agy and is_global_scope and agents_covers_global_agy:
                    cnt_shared = mirrored_agents if disabled_sub else 1
                    messages.append(
                        f"{t.name}: AGY+Agents ({cnt_shared} skill)"
                        if is_tr
                        else f"{t.name}: AGY+Agents ({cnt_shared} skill(s))"
                    )

            if projects_map:
                for p_key, p_str in projects_map.items():
                    p_root = pathlib.Path(p_str)
                    if is_global_scope or p_key != proj_scope or not want_agy:
                        _clean_managed_skills_in_dir(p_root / ".agent" / "skills", owner_id=t.id)
                    if is_global_scope or p_key != proj_scope or not want_agents:
                        _clean_managed_skills_in_dir(p_root / ".agents" / "skills", owner_id=t.id)
                if not is_global_scope:
                    p_target = pathlib.Path(projects_map[proj_scope])
                    if p_target.is_dir():
                        mirrored_proj = 0
                        if want_agy:
                            mirrored_proj = _mirror_skill_dir_to_agy(
                                master_dir,
                                p_target / ".agent" / "skills",
                                t.id,
                                owner_id=t.id,
                                excluded_subskills=disabled_sub,
                            )
                        if want_agents:
                            mirrored_proj = max(
                                mirrored_proj,
                                _mirror_skill_dir_to_agy(
                                    master_dir,
                                    p_target / ".agents" / "skills",
                                    t.id,
                                    owner_id=t.id,
                                    excluded_subskills=disabled_sub,
                                ),
                            )
                        messages.append(
                            f"{t.name}: {proj_scope} ({mirrored_proj} skill)"
                            if is_tr
                            else f"{t.name}: {proj_scope} ({mirrored_proj} skill(s))"
                        )

            all_items = discover_custom_skill_pack_items(t.id, agents_root=root)
            active_items = [it for it in all_items if it.get("id") not in disabled_sub]
            single_md = (master_dir / "SKILL.md") if (master_dir / "SKILL.md").is_file() else None
            rule_body = _build_skill_tool_always_on_rule(
                t.id,
                t.name,
                t.kind,
                active_items,
                single_rule_md=single_md,
            )
            _sync_skill_tool_always_on_rules(
                tool_id=t.id,
                tool_name=t.name,
                home=home,
                agy_plugins_root=agy_plugins_root,
                installed_clients=installed_clients,
                want_agy=want_agy,
                want_cdx=want_cdx,
                want_cld=want_cld,
                want_cur=want_cur,
                is_global_scope=is_global_scope,
                proj_scope=proj_scope,
                projects_map=projects_map,
                rule_body=rule_body,
            )
        return messages


def detect_installed_ai_clients(
    home_dir: pathlib.Path | None = None,
    *,
    fallback_agy: bool = False,
) -> set[str]:
    """Detect which AI coding clients (AGY, CDX, CLD, CUR) are actually installed on this machine."""
    from .environment import inspect_ai_clients

    detected = {
        c.code
        for c in inspect_ai_clients(home_dir=home_dir)
        if c.state in ("ready", "installed_unopened")
    }
    if not detected and fallback_agy:
        detected.add("AGY")
    return detected


def _clean_managed_skills_in_dir(
    skills_root: pathlib.Path,
    prefix: str = "",
    owner_id: str = "",
) -> None:
    """Remove directories marked with ``.aiconomy_managed`` inside ``skills_root`` (scoped to ``owner_id`` when given)."""
    if not skills_root.is_dir():
        return
    for child in list(skills_root.iterdir()):
        if not child.is_dir():
            continue
        if prefix and not child.name.startswith(prefix):
            continue
        marker = child / _AGY_SKILL_MARKER
        if not marker.is_file():
            continue
        if owner_id:
            try:
                raw_m = marker.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                raw_m = ""
            if ":" in raw_m:
                if raw_m.split(":", 1)[1].strip() != owner_id:
                    continue
            elif owner_id != "blender_skills" and child.name != owner_id and not child.name.startswith(f"{owner_id}__"):
                continue
        _force_rmtree(child)


def unique_project_key(folder_path: pathlib.Path, projects_map: dict[str, str]) -> str:
    """Return a non-colliding project key for ``folder_path`` without overwriting distinct folders."""
    norm_new = str(folder_path.resolve())
    for existing_k, existing_v in projects_map.items():
        try:
            if str(pathlib.Path(existing_v).resolve()) == norm_new:
                return existing_k
        except OSError:
            continue
    base = folder_path.name or "Project"
    if base not in projects_map:
        return base
    parent_nm = folder_path.parent.name
    cand = f"{base} ({parent_nm})" if parent_nm else f"{base} (2)"
    if cand not in projects_map:
        return cand
    idx = 2
    while f"{cand} ({idx})" in projects_map:
        idx += 1
    return f"{cand} ({idx})"


def _sync_agy_scoped_mcp_plugin(proj_dir: pathlib.Path, wanted_entries: dict[str, dict[str, Any]]) -> bool:
    """Write or remove ``<proj_dir>/.agents/plugins/aiconomy-scoped/{plugin.json,mcp_config.json}`` for AGY."""
    bundle_dir = proj_dir / ".agents" / "plugins" / AGY_SCOPED_MCP_PLUGIN_DIR
    mcp_json_path = bundle_dir / "mcp_config.json"
    marker = bundle_dir / _AGY_SKILL_MARKER
    if not wanted_entries:
        if bundle_dir.is_dir() and (marker.is_file() or bundle_dir.name == AGY_SCOPED_MCP_PLUGIN_DIR):
            _force_rmtree(bundle_dir)
            return True
        return False

    bundle_dir.mkdir(parents=True, exist_ok=True)
    plugin_doc = {
        "name": AGY_SCOPED_MCP_PLUGIN_DIR,
        "displayName": f"AIconomy Scoped MCP ({proj_dir.name})",
        "description": "Project-scoped MCP servers managed by AIconomy.",
    }
    mcp_doc = {"mcpServers": wanted_entries}
    mcp_serialized = json.dumps(mcp_doc, ensure_ascii=False, indent=2) + "\n"
    json.loads(mcp_serialized)

    prev_txt = mcp_json_path.read_text(encoding="utf-8", errors="replace") if mcp_json_path.is_file() else ""
    _atomic_write_text(bundle_dir / "plugin.json", json.dumps(plugin_doc, ensure_ascii=False, indent=2) + "\n")
    _atomic_write_text(marker, "managed-by-aiconomy:scoped_mcp\n")
    if mcp_serialized != prev_txt:
        _atomic_write_text(mcp_json_path, mcp_serialized)
        return True
    return False


def _strip_project_codex_block_if_present(codex_cfg: pathlib.Path) -> None:
    if not codex_cfg.is_file():
        return
    try:
        orig = codex_cfg.read_text(encoding="utf-8-sig")
        if CODEX_BEGIN_TAG not in orig and _LEGACY_CODEX_BEGIN_TAG not in orig:
            return
        cleaned = _strip_marked_codex_blocks(orig).strip()
        if cleaned:
            _atomic_write_text(codex_cfg, cleaned + "\n")
        else:
            codex_cfg.unlink(missing_ok=True)
    except OSError:
        pass


def cleanup_removed_project_configs(proj_dir: pathlib.Path | str, tools: list[ToolSpec], lang: str = "en") -> None:
    """Clean AIconomy-managed MCP entries, rules, and skill copies from a removed project directory."""
    proj_dir = pathlib.Path(proj_dir)
    if not proj_dir.is_dir():
        return
    ws_tools = [t for t in tools if getattr(t, "in_workspace", True)]
    managed_keys = {t.mcp_server_key for t in ws_tools if t.mcp_server_key}
    if any(t.id == "unity_mcp" for t in ws_tools):
        managed_keys.add("unity-mcp")
        managed_keys.add("unityMCP")
    with _CONFIG_LOCK:
        for rel_cfg in (".mcp.json", ".cursor/mcp.json"):
            p_cfg = proj_dir / rel_cfg
            if p_cfg.is_file():
                try:
                    _rewrite_mcp_json(
                        p_cfg,
                        managed_keys,
                        {},
                        create_if_missing=False,
                        lang=lang,
                        force_remove_keys=managed_keys,
                    )
                except Exception:
                    pass
        _sync_agy_scoped_mcp_plugin(proj_dir, {})
        _sync_agy_caveman_rule_bundle(proj_dir / ".agents" / "plugins", None)
        act_skills_bundle = proj_dir / ".agents" / "plugins" / AGY_ACTIVE_SKILLS_PLUGIN_DIR
        if act_skills_bundle.is_dir():
            _force_rmtree(act_skills_bundle)
        _strip_project_codex_block_if_present(proj_dir / ".codex" / "config.toml")
        _sync_marked_markdown_block(proj_dir / "AGENTS.md", None)
        _sync_marked_markdown_block(proj_dir / "CLAUDE.md", None)
        _strip_all_skill_markdown_blocks(proj_dir / "AGENTS.md")
        _strip_all_skill_markdown_blocks(proj_dir / "CLAUDE.md")
        _sync_cursor_caveman_mdc(proj_dir / ".cursor" / "rules", None)
        cur_rules_dir = proj_dir / ".cursor" / "rules"
        if cur_rules_dir.is_dir():
            for mdc_file in list(cur_rules_dir.glob("aiconomy-skill-*.mdc")):
                try:
                    mdc_file.unlink(missing_ok=True)
                except OSError:
                    pass
        _clean_managed_skills_in_dir(proj_dir / ".agent" / "skills")
        _clean_managed_skills_in_dir(proj_dir / ".agents" / "skills")


def sync_blender_skills_on_disk(
    active_skills: set[str],
    plugin_enabled: bool,
    project_scope: str = "GLOBAL",
    projects_map: dict[str, str] | None = None,
    lang: str = "en",
    clients: dict[str, bool] | None = None,
    runtime_active: bool = True,
    home_dir: pathlib.Path | None = None,
) -> tuple[bool, str]:
    """Sync active Blender skills (plus Always-On activation rules) per client (AGY vs CDX/CLD/CUR) or into the selected project."""
    with _CONFIG_LOCK:
        is_tr = lang == "tr"
        home = home_dir or pathlib.Path.home()
        agy_plugins_root = home / ".gemini" / "config" / "plugins"
        installed_clients = detect_installed_ai_clients(home)
        target_root = agy_plugins_root / "blender-skills"
        skills_dir = target_root / "skills"
        disabled_dir = target_root / "skills_disabled"
        agents_skills_root = home / ".agents" / "skills"

        if not skills_dir.is_dir() and not disabled_dir.is_dir():
            _clean_managed_skills_in_dir(agents_skills_root, prefix="blender-skills__")
            _clean_managed_skills_in_dir(agents_skills_root, owner_id="blender_skills")
            _sync_skill_tool_always_on_rules(
                tool_id="blender_skills",
                tool_name="Blender Skills",
                home=home,
                agy_plugins_root=agy_plugins_root,
                installed_clients=installed_clients,
                want_agy=False,
                want_cdx=False,
                want_cld=False,
                want_cur=False,
                is_global_scope=True,
                proj_scope="GLOBAL",
                projects_map=projects_map,
                rule_body=None,
            )
            if projects_map:
                for p_str in projects_map.values():
                    _clean_managed_skills_in_dir(pathlib.Path(p_str) / ".agent" / "skills", owner_id="blender_skills")
                    _clean_managed_skills_in_dir(pathlib.Path(p_str) / ".agents" / "skills", owner_id="blender_skills")
            msg = (
                "Blender Skills henüz diske indirilmedi (Eklentiler sekmesinden kurabilirsiniz)."
                if is_tr
                else "Blender Skills is not installed on disk yet (install from the Plugins tab)."
            )
            return False, msg

        skills_dir.mkdir(parents=True, exist_ok=True)
        disabled_dir.mkdir(parents=True, exist_ok=True)

        eff_enabled = bool(plugin_enabled and runtime_active)
        c_map = clients if clients is not None else {"AGY": True}
        want_agy = bool(eff_enabled and c_map.get("AGY", False))
        want_cdx = bool(eff_enabled and c_map.get("CDX", False))
        want_cld = bool(eff_enabled and c_map.get("CLD", False))
        want_cur = bool(eff_enabled and c_map.get("CUR", False))
        want_agents = bool(want_cdx or want_cld or want_cur)

        is_global_scope = project_scope == "GLOBAL" or not projects_map or project_scope not in projects_map
        # When want_agents is also active globally, ~/.agents/skills/blender-skills__* already serves AGY (prevents 2x load)
        global_agy_effective = active_skills if (want_agy and not want_agents and is_global_scope) else set()

        moved = 0
        for folder in list(skills_dir.iterdir()) + list(disabled_dir.iterdir()):
            if not folder.is_dir() or folder.name == "references":
                continue
            should_be_on = folder.name in global_agy_effective
            desired_parent = skills_dir if should_be_on else disabled_dir
            if folder.parent != desired_parent:
                dest = desired_parent / folder.name
                if dest.exists():
                    _force_rmtree(dest)
                shutil.move(str(folder), str(dest))
                moved += 1

        # Sync global ~/.agents/skills/blender-skills__* for CDX / CLD / CUR isolation
        _clean_managed_skills_in_dir(agents_skills_root, prefix="blender-skills__")
        _clean_managed_skills_in_dir(agents_skills_root, owner_id="blender_skills")
        all_pool = {f.name: f for f in list(skills_dir.iterdir()) + list(disabled_dir.iterdir()) if f.is_dir()}
        eff_active_names = sorted(name for name in active_skills if name in all_pool and name != "references")
        if want_agents and is_global_scope and eff_active_names:
            agents_skills_root.mkdir(parents=True, exist_ok=True)
            for name in eff_active_names:
                src_f = all_pool.get(name)
                if src_f is not None:
                    _copy_single_skill_to_agy(
                        src_f,
                        agents_skills_root / f"blender-skills__{name}",
                        owner_id="blender_skills",
                    )
            if "references" in all_pool:
                dst_ref_global = agents_skills_root / "references"
                if not dst_ref_global.exists() or (dst_ref_global / _AGY_SKILL_MARKER).is_file():
                    _copy_single_skill_to_agy(all_pool["references"], dst_ref_global, owner_id="blender_skills")

        # Always clean stale AIconomy-managed Blender copies across non-target projects (never touches other skills!)
        if projects_map:
            for p_key, p_dir_str in projects_map.items():
                p_root = pathlib.Path(p_dir_str)
                if is_global_scope or p_key != project_scope or not want_agy:
                    _clean_managed_skills_in_dir(p_root / ".agent" / "skills", owner_id="blender_skills")
                if is_global_scope or p_key != project_scope or not want_agents:
                    _clean_managed_skills_in_dir(p_root / ".agents" / "skills", owner_id="blender_skills")

        bs_rule_items = [{"id": nm, "name": nm} for nm in eff_active_names] if (want_agy or want_agents) else []
        bs_rule_body = _build_skill_tool_always_on_rule(
            "blender_skills",
            "Blender Skills",
            "skill_pack",
            bs_rule_items,
        )
        _sync_skill_tool_always_on_rules(
            tool_id="blender_skills",
            tool_name="Blender Skills",
            home=home,
            agy_plugins_root=agy_plugins_root,
            installed_clients=installed_clients,
            want_agy=want_agy,
            want_cdx=want_cdx,
            want_cld=want_cld,
            want_cur=want_cur,
            is_global_scope=is_global_scope,
            proj_scope=project_scope,
            projects_map=projects_map,
            rule_body=bs_rule_body,
        )

        if not is_global_scope and projects_map:
            proj_dir = pathlib.Path(projects_map[project_scope])
            if proj_dir.is_dir():
                target_buckets: list[tuple[bool, pathlib.Path]] = [
                    (want_agy, proj_dir / ".agent" / "skills"),
                    (want_agents, proj_dir / ".agents" / "skills"),
                ]
                for should_write, bucket_dir in target_buckets:
                    _clean_managed_skills_in_dir(bucket_dir, owner_id="blender_skills")
                    if should_write and eff_active_names:
                        bucket_dir.mkdir(parents=True, exist_ok=True)
                        for name in eff_active_names:
                            src_f = all_pool.get(name)
                            if src_f is None:
                                continue
                            dst_f = bucket_dir / name
                            if dst_f.exists() and not (dst_f / _AGY_SKILL_MARKER).is_file():
                                # Preserve user's own non-AIconomy skill folder if same name exists
                                continue
                            _copy_single_skill_to_agy(src_f, dst_f, owner_id="blender_skills")
                        if "references" in all_pool:
                            dst_ref = bucket_dir / "references"
                            if not dst_ref.exists() or (dst_ref / _AGY_SKILL_MARKER).is_file():
                                _copy_single_skill_to_agy(all_pool["references"], dst_ref, owner_id="blender_skills")
                cnt = len(eff_active_names) if (want_agy or want_agents) else 0
                msg = (
                    f"'{project_scope}' projesine senkronlandı ({cnt} skill)."
                    if is_tr
                    else f"Synced to project '{project_scope}' ({cnt} skills)."
                )
                return True, msg

        eff_cnt = len(eff_active_names) if (want_agy or want_agents) else 0
        msg = (
            f"Global senkronizasyon tamamlandı ({moved} taşındı, {eff_cnt} aktif)."
            if is_tr
            else f"Global sync complete ({moved} moved, {eff_cnt} active)."
        )
        return True, msg


def _is_http_mcp_tool(t: ToolSpec) -> bool:
    return bool(t.port and t.id in ("serena", "unity_mcp"))


def is_tool_credential_ready(t: ToolSpec, vault: WindowsDpapiVault) -> bool:
    """Return True when the tool's active auth_mode ('oauth' or 'key') has usable credentials."""
    if getattr(t, "auth_mode", "key") == "oauth" and supports_oauth(t.id):
        ospec = get_oauth_spec(t.id)
        if ospec and ospec.kind == "remote_mcp":
            from .security import resolve_executable_no_cwd

            return bool(resolve_executable_no_cwd("npx"))
        if ospec and ospec.kind == "cli_login":
            return check_cli_oauth_ready(t.id)
    if t.vault_key_required and t.vault_key_name:
        return vault.has_secret(t.vault_key_name)
    return True


def build_mcp_exec_launcher_entry(t: ToolSpec, vault: WindowsDpapiVault) -> dict[str, Any]:
    """Build a zero-plaintext --mcp-exec config entry so secrets never touch disk JSON/TOML files."""
    from .mcp_bridge import ensure_fast_bridge_binary

    data_dir = vault.vault_file.resolve().parent
    data_dir_str = str(data_dir)
    fast_bridge = ensure_fast_bridge_binary(data_dir)
    if fast_bridge is not None:
        return {
            "command": str(fast_bridge.resolve()),
            "args": ["--mcp-exec", t.id, "--data-dir", data_dir_str],
        }
    exe_str = str(pathlib.Path(sys.executable).resolve())
    if getattr(sys, "frozen", False):
        return {
            "command": exe_str,
            "args": ["--mcp-exec", t.id, "--data-dir", data_dir_str],
            "env": {"PYINSTALLER_SUPPRESS_SPLASH_SCREEN": "1"},
        }
    main_py = str(pathlib.Path(__file__).resolve().parent.parent / "main.py")
    return {
        "command": exe_str,
        "args": [main_py, "--mcp-exec", t.id, "--data-dir", data_dir_str],
    }


def _migrate_inline_tool_secret(t: ToolSpec, vault: WindowsDpapiVault) -> None:
    """Ensure any secret accidentally placed in ``t.param_value`` is moved into DPAPI vault in RAM."""
    pv = (t.param_value or "").strip()
    if not pv or not contains_embedded_secret(pv):
        return
    vk = t.vault_key_name or auto_vault_key_for_tool(t.id)
    if not t.vault_key_name:
        t.vault_key_name = vk
    if not vault.is_locked():
        vault.set_secret(vk, pv)
        t.param_value = ""


def _resolve_tool_plain_args_and_env(
    t: ToolSpec,
    *,
    strip_embedded_arg_secrets: bool = False,
) -> tuple[list[str], dict[str, str]]:
    """Resolve non-secret CLI option flags and parameter args/env for a stdio ToolSpec in one place."""
    if strip_embedded_arg_secrets:
        args = [str(a) for a in t.mcp_args if not contains_embedded_secret(str(a))]
    else:
        args = [str(a) for a in t.mcp_args]
    opt_map = {o.key: bool(o.enabled) for o in t.options}
    if t.id == "chrome_devtools":
        if opt_map.get("headless_mode", False) and "--headless" not in args:
            args.append("--headless")
        if opt_map.get("isolated_profile", False) and "--isolated" not in args:
            args.append("--isolated")

    plain_env: dict[str, str] = {}
    p_val = "" if contains_embedded_secret(t.param_value) else t.param_value.strip()
    if t.id == "blender_mcp":
        b_port = int(t.port or (int(p_val) if p_val.isdigit() else 9876))
        if b_port != 9876:
            plain_env["BLENDER_PORT"] = str(b_port)
    elif t.id == "elevenlabs_mcp" and p_val:
        plain_env["ELEVENLABS_MCP_OUTPUT_PATH"] = p_val
    elif t.id == "renderdoc_mcp" and p_val:
        plain_env["RENDERDOC_CAPTURE_DIR"] = p_val
    else:
        if p_val and getattr(t, "param_env_var", ""):
            plain_env[t.param_env_var] = p_val
        if p_val and getattr(t, "param_arg_flag", ""):
            if t.param_arg_flag == "__POSITIONAL__":
                if p_val not in args:
                    args.append(p_val)
            elif t.param_arg_flag not in args:
                args.extend([t.param_arg_flag, p_val])
    return args, plain_env


def write_bridge_specs_manifest(
    tools: list[ToolSpec],
    vault: WindowsDpapiVault,
    runtime_active: bool = True,
) -> None:
    """Write secret-free launch specifications for ``aiconomy-bridge.exe`` (<85ms zero-extraction launch)."""
    from .mcp_bridge import BRIDGE_MANIFEST_FILENAME

    data_dir = vault.vault_file.resolve().parent
    manifest_path = data_dir / BRIDGE_MANIFEST_FILENAME
    entries: dict[str, dict[str, Any]] = {}
    if runtime_active:
        for t in tools:
            if not getattr(t, "in_workspace", True) or not t.enabled or _is_http_mcp_tool(t):
                continue
            is_oauth = getattr(t, "auth_mode", "key") == "oauth" and supports_oauth(t.id)
            ospec = get_oauth_spec(t.id) if is_oauth else None
            if ospec is not None and ospec.kind == "remote_mcp":
                continue
            if not t.mcp_command:
                continue

            _migrate_inline_tool_secret(t, vault)
            args, plain_env = _resolve_tool_plain_args_and_env(t, strip_embedded_arg_secrets=True)

            use_oauth_cli = bool(is_oauth and ospec is not None and ospec.kind == "cli_login" and ospec.token_args)
            sec_flag = ""
            sec_env_var = t.vault_key_name
            if not use_oauth_cli:
                if t.id == "postgres_mcp":
                    sec_flag = "__PG_POSITIONAL__"
                    sec_env_var = ""
                elif t.vault_key_name.startswith("AICONOMY_PARAM_"):
                    sec_flag = getattr(t, "param_arg_flag", "") or ""
                    sec_env_var = getattr(t, "param_env_var", "") or t.vault_key_name

            entries[t.id] = {
                "name": t.name,
                "cmd": t.mcp_command,
                "args": args,
                "env": plain_env,
                "vault_key": t.vault_key_name,
                "vault_required": bool(t.vault_key_required),
                "secret_arg_flag": sec_flag,
                "secret_env_var": sec_env_var,
                "oauth_mode": use_oauth_cli,
                "oauth_cli_bin": ospec.cli_binary if (use_oauth_cli and ospec is not None) else "",
                "oauth_token_args": list(ospec.token_args) if (use_oauth_cli and ospec is not None) else [],
            }

    payload = json.dumps({"version": 1, "tools": entries}, ensure_ascii=False, indent=2)
    try:
        _atomic_write_text(manifest_path, payload)
    except OSError:
        pass


def build_effective_stdio_spec(
    t: ToolSpec,
    vault: WindowsDpapiVault,
    wrap_windows_npx: bool = True,
    override_secret: str | None = None,
    defer_cli_oauth: bool = False,
) -> tuple[str, list[str], dict[str, str]] | None:
    """Resolve effective in-RAM (command, args, env) for a stdio MCP tool, or None when credentials are missing."""
    is_oauth = getattr(t, "auth_mode", "key") == "oauth" and supports_oauth(t.id)
    ospec = get_oauth_spec(t.id) if is_oauth else None

    if ospec is not None and ospec.kind == "remote_mcp":
        cmd = "npx"
        args = ["-y", MCP_REMOTE_NPX_SPEC, ospec.remote_mcp_url]
        if wrap_windows_npx and os.name == "nt":
            cmd = "cmd"
            args = ["/c", "npx", *args]
        return cmd, args, {}

    if not t.mcp_command:
        return None
    _migrate_inline_tool_secret(t, vault)
    if (
        not is_oauth
        and t.vault_key_required
        and t.vault_key_name
        and override_secret is None
        and not vault.has_secret(t.vault_key_name)
    ):
        return None
    if not is_oauth and t.vault_key_required and override_secret is not None and not override_secret:
        return None

    args, env = _resolve_tool_plain_args_and_env(t, strip_embedded_arg_secrets=False)
    if is_oauth and ospec is not None and ospec.kind == "cli_login":
        if not defer_cli_oauth and ospec.token_args and t.vault_key_name:
            cli_tok = resolve_cli_oauth_token(t.id)
            if not cli_tok and t.vault_key_required:
                return None
            if cli_tok:
                env[t.vault_key_name] = cli_tok
    elif t.vault_key_name:
        secret = override_secret if override_secret is not None else vault.get_secret(t.vault_key_name)
        if secret:
            if t.id == "postgres_mcp":
                clean_uri, pg_pw = split_postgres_uri_secret(secret)
                if clean_uri and clean_uri not in args:
                    args.append(clean_uri)
                if pg_pw:
                    env["PGPASSWORD"] = pg_pw
            elif t.vault_key_name.startswith("AICONOMY_PARAM_"):
                target_env = getattr(t, "param_env_var", "") or t.vault_key_name
                env[target_env] = secret
                p_flag = getattr(t, "param_arg_flag", "")
                if p_flag == "__POSITIONAL__":
                    if secret not in args:
                        args.append(secret)
                elif p_flag and p_flag not in args:
                    args.extend([p_flag, secret])
            else:
                env[t.vault_key_name] = secret

    cmd = t.mcp_command
    raw_sys_path = os.environ.get("PATH", "")
    if wrap_windows_npx and os.name == "nt" and cmd.lower() == "npx":
        cmd = "cmd"
        args = ["/c", "npx", *args]
    elif os.name == "nt" and cmd.lower() == "uvx" and not resolve_executable_no_cwd("uvx", path_env=raw_sys_path):
        uvx_abs = resolve_executable_no_cwd("uvx")
        if uvx_abs:
            cmd = uvx_abs
    elif cmd.lower() == "dart":
        dart_path = resolve_executable_no_cwd("dart", path_env=raw_sys_path)
        if not dart_path:
            from .plugins import resolve_dart_executable

            dart_path = resolve_dart_executable()
            if dart_path:
                cmd = dart_path
        if wrap_windows_npx and os.name == "nt" and dart_path.lower().endswith((".bat", ".cmd")):
            cmd = "cmd"
            args = ["/c", dart_path, *args]

    return cmd, args, env


def _build_mcp_entry(t: ToolSpec, vault: WindowsDpapiVault) -> dict[str, Any] | None:
    """Build a disk-safe MCP client config entry with ZERO plaintext API keys, tokens, or DB passwords."""
    if _is_http_mcp_tool(t):
        return {"url": f"http://127.0.0.1:{t.port}/mcp"}
    _migrate_inline_tool_secret(t, vault)
    if not is_tool_credential_ready(t, vault):
        return None

    is_oauth = getattr(t, "auth_mode", "key") == "oauth" and supports_oauth(t.id)
    ospec = get_oauth_spec(t.id) if is_oauth else None

    if is_oauth and ospec is not None:
        if ospec.kind == "remote_mcp":
            if os.name == "nt":
                return {"command": "cmd", "args": ["/c", "npx", "-y", MCP_REMOTE_NPX_SPEC, ospec.remote_mcp_url]}
            return {"command": "npx", "args": ["-y", MCP_REMOTE_NPX_SPEC, ospec.remote_mcp_url]}
        if ospec.token_args:
            return build_mcp_exec_launcher_entry(t, vault)

    # Whenever a tool uses a required or stored vault secret, or has any embedded secret, route through --mcp-exec!
    if not is_oauth and t.vault_key_name and (t.vault_key_required or vault.has_key_entry(t.vault_key_name)):
        return build_mcp_exec_launcher_entry(t, vault)
    if contains_embedded_secret(t.param_value) or any(contains_embedded_secret(str(a)) for a in t.mcp_args):
        return build_mcp_exec_launcher_entry(t, vault)

    spec = build_effective_stdio_spec(t, vault, wrap_windows_npx=True)
    if spec is None:
        return None
    cmd, args, env = spec
    if any(contains_embedded_secret(str(a)) for a in args) or any(
        contains_embedded_secret(str(v)) for v in env.values()
    ):
        return build_mcp_exec_launcher_entry(t, vault)
    entry: dict[str, Any] = {"command": cmd, "args": args}
    if env:
        entry["env"] = env
    return entry


def _ensure_immutable_orig_backup(cfg_path: pathlib.Path) -> None:
    """Create a one-time immutable ``.aiconomy-orig.bak`` snapshot before AIconomy ever alters a user config."""
    if not cfg_path.is_file():
        return
    orig_bak = cfg_path.with_name(cfg_path.name + ".aiconomy-orig.bak")
    if not orig_bak.exists():
        try:
            shutil.copyfile(cfg_path, orig_bak)
        except OSError:
            pass


def _load_managed_ledger(data_dir: pathlib.Path) -> dict[str, set[str]]:
    ledger_path = data_dir / "aiconomy-managed-mcp.json"
    if not ledger_path.is_file():
        return {}
    try:
        doc = json.loads(ledger_path.read_text(encoding="utf-8"))
        files_map = doc.get("files") if isinstance(doc, dict) else None
        if isinstance(files_map, dict):
            return {
                str(k): {str(x) for x in v if x}
                for k, v in files_map.items()
                if isinstance(v, list)
            }
    except Exception:
        pass
    return {}


def _save_managed_ledger(data_dir: pathlib.Path, ledger: dict[str, set[str]]) -> None:
    ledger_path = data_dir / "aiconomy-managed-mcp.json"
    serial = {"version": 1, "files": {k: sorted(v) for k, v in ledger.items() if v}}
    try:
        _atomic_write_text(ledger_path, json.dumps(serial, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        pass


def _entry_looks_aiconomy_managed(key: str, entry: Any, tools_by_key: dict[str, ToolSpec] | None) -> bool:
    """Return True when an existing JSON/TOML MCP entry matches AIconomy's own generated spec (safe across upgrades)."""
    if not isinstance(entry, dict):
        return False
    cmd_s = str(entry.get("command") or "").lower()
    args_list = [str(a).lower() for a in (entry.get("args") or [])] if isinstance(entry.get("args"), list) else []
    args_joined = " ".join(args_list)
    if "aiconomy-bridge" in cmd_s or "--mcp-exec" in args_joined:
        return True
    if not tools_by_key:
        return False
    tool = tools_by_key.get(key)
    if tool is None:
        return False
    if _is_http_mcp_tool(tool) and tool.port:
        url_s = str(entry.get("url") or "").strip().rstrip("/")
        return url_s == f"http://127.0.0.1:{int(tool.port)}/mcp"
    # Stdio tool: check whether command/args reference AIconomy's package token (without matching unrelated custom servers)
    if tool.mcp_command and tool.mcp_args:
        pkg_tokens = [
            re.split(r"==|@(?!/)", str(a), maxsplit=1)[0].lower()
            for a in tool.mcp_args
            if str(a) and not str(a).startswith("-") and str(a).lower() not in ("/c", "npx", "uvx", "mcp")
        ]
        # Handle scoped npm packages (@scope/pkg@1.2.3 -> @scope/pkg)
        norm_tokens: list[str] = []
        for a in tool.mcp_args:
            sa = str(a).strip()
            if not sa or sa.startswith("-") or sa.lower() in ("/c", "npx", "uvx", "mcp"):
                continue
            if sa.startswith("@") and "/" in sa:
                slash_i = sa.find("/")
                at_i = sa.find("@", slash_i + 1)
                norm_tokens.append((sa[:at_i] if at_i > 0 else sa).lower())
            else:
                norm_tokens.append(re.split(r"==|@", sa, maxsplit=1)[0].lower())
        tokens = norm_tokens or pkg_tokens
        if tokens and any(tok and tok in args_joined for tok in tokens):
            return True
    return False


def _rewrite_mcp_json(
    cfg_path: pathlib.Path,
    managed_keys: set[str],
    wanted_entries: dict[str, dict[str, Any]],
    create_if_missing: bool,
    lang: str = "en",
    ledger: dict[str, set[str]] | None = None,
    force_remove_keys: set[str] | None = None,
    tools_by_key: dict[str, ToolSpec] | None = None,
) -> tuple[bool, str]:
    """Update only AIconomy-managed keys in an mcpServers JSON file.

    Returns (written, error_message). Preserves pre-existing custom user entries that AIconomy never wrote.
    """
    is_tr = lang == "tr"
    if not cfg_path.is_file() and not (create_if_missing and wanted_entries):
        return False, ""
    data: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            raw_txt = cfg_path.read_text(encoding="utf-8-sig")
            data = json.loads(raw_txt) if raw_txt.strip() else {}
        except Exception as exc:
            return False, (f"okuma hatası ({exc})" if is_tr else f"read error ({exc})")
        if not isinstance(data, dict):
            return False, ("beklenmeyen JSON biçimi" if is_tr else "unexpected JSON format")
    original = copy.deepcopy(data)

    cfg_key = os.path.normcase(str(cfg_path.resolve()))
    if ledger is not None:
        tracked = ledger.setdefault(cfg_key, set())
        removable = (managed_keys & tracked) | set(wanted_entries.keys()) | (force_remove_keys or set())
    else:
        removable = managed_keys

    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    for key in list(servers.keys()):
        if key in removable or (
            key in managed_keys and _entry_looks_aiconomy_managed(key, servers.get(key), tools_by_key)
        ):
            servers.pop(key, None)
            if ledger is not None:
                ledger.setdefault(cfg_key, set()).add(key)
    servers.update(wanted_entries)
    if ledger is not None and wanted_entries:
        ledger.setdefault(cfg_key, set()).update(wanted_entries.keys())
    if servers or "mcpServers" in data:
        data["mcpServers"] = servers

    if data == original:
        return False, ""
    serialized = json.dumps(data, ensure_ascii=False, indent=2)
    json.loads(serialized)  # Mandatory syntax gate before disk write
    if cfg_path.is_file():
        _ensure_immutable_orig_backup(cfg_path)
        shutil.copyfile(cfg_path, cfg_path.with_suffix(cfg_path.suffix + ".bak"))
    _atomic_write_text(cfg_path, serialized)
    return True, ""


def sync_mcp_json_clients(
    tools: list[ToolSpec],
    vault: WindowsDpapiVault,
    projects_map: dict[str, str] | None = None,
    lang: str = "en",
    runtime_active: bool = True,
    extra_managed_keys: set[str] | None = None,
    home_dir: pathlib.Path | None = None,
) -> list[str]:
    """Synchronize all AI client config files under a single lock to avoid concurrent writes."""
    with _CONFIG_LOCK:
        return _sync_mcp_json_clients_impl(
            tools,
            vault,
            projects_map,
            lang=lang,
            runtime_active=runtime_active,
            extra_managed_keys=extra_managed_keys,
            home_dir=home_dir,
        )


def _repair_glued_toml_headers(toml_text: str) -> str:
    """Repair any corrupted '[section]key = val' lines missing a newline after the closing bracket."""
    return re.sub(
        r"^(\[[^\r\n\]]+\])([ \t]*[A-Za-z0-9_.-]+[ \t]*=)",
        r"\1\n\2",
        toml_text,
        flags=re.MULTILINE,
    )


def _format_toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key)


def _strip_marked_codex_blocks(toml_text: str) -> str:
    cleaned = toml_text
    for begin_tag, end_tag in (
        (CODEX_BEGIN_TAG, CODEX_END_TAG),
        (_LEGACY_CODEX_BEGIN_TAG, _LEGACY_CODEX_END_TAG),
    ):
        cleaned = re.sub(
            rf"\n?{re.escape(begin_tag)}.*?{re.escape(end_tag)}\n?",
            "\n",
            cleaned,
            flags=re.DOTALL,
        )
    return cleaned.rstrip()


def _upsert_toml_args_assignment(body_text: str, args_toml_inner: str) -> str:
    m_args = re.search(r"^[ \t]*args[ \t]*=[ \t]*\[", body_text, flags=re.MULTILINE)
    if not m_args:
        trimmed = body_text.rstrip("\r\n")
        return (trimmed + f"\nargs = [{args_toml_inner}]\n\n") if trimmed else f"args = [{args_toml_inner}]\n"
    idx_scan = m_args.end() - 1
    depth = 0
    in_dq = False
    in_sq = False
    esc = False
    end_idx = -1
    while idx_scan < len(body_text):
        ch = body_text[idx_scan]
        if in_dq:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_dq = False
        elif in_sq:
            if ch == "'":
                in_sq = False
        else:
            if ch == '"':
                in_dq = True
            elif ch == "'":
                in_sq = True
            elif ch == "#":
                nl = body_text.find("\n", idx_scan)
                if nl < 0:
                    break
                idx_scan = nl
                continue
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    end_idx = idx_scan + 1
                    break
        idx_scan += 1
    if end_idx < 0:
        return body_text
    return body_text[: m_args.start()] + f"args = [{args_toml_inner}]" + body_text[end_idx:]


def _remove_toml_args_assignment(body_text: str) -> str:
    m_args = re.search(r"^[ \t]*args[ \t]*=[ \t]*\[", body_text, flags=re.MULTILINE)
    if not m_args:
        return body_text
    replaced = _upsert_toml_args_assignment(body_text, "__AICONOMY_DROP__")
    return re.sub(r"^[ \t]*args = \[__AICONOMY_DROP__\][ \t]*\r?\n?", "", replaced, count=1, flags=re.MULTILINE)


def _strip_codex_env_subtable(sec_name: str, text_in: str, *, only_if_secret: bool = False) -> str:
    env_pat = re.compile(
        rf'^\[mcp_servers\.(?:"{re.escape(sec_name)}"|\'{re.escape(sec_name)}\'|{re.escape(sec_name)})\.env\][ \t]*(?:#[^\r\n]*)?(?:\r?\n|\Z)',
        flags=re.MULTILINE,
    )
    pos = 0
    while True:
        m_env = env_pat.search(text_in, pos)
        if not m_env:
            break
        e_start = m_env.end()
        next_s = re.search(r"^\[", text_in[e_start:], flags=re.MULTILINE)
        e_end = e_start + next_s.start() if next_s else len(text_in)
        env_chunk = text_in[e_start:e_end]
        if only_if_secret and not contains_embedded_secret(env_chunk):
            pos = e_end
            continue
        prefix = text_in[: m_env.start()].rstrip(" \t\r\n")
        suffix = text_in[e_end:].lstrip("\r\n")
        text_in = (prefix + "\n\n" + suffix) if (prefix and suffix) else (prefix + suffix)
        pos = len(prefix)
    return text_in


def _sync_existing_codex_section(
    sec_name: str,
    should_enable: bool,
    desired_entry: dict[str, Any] | None,
    text_in: str,
) -> tuple[str, bool]:
    hdr_pat = re.compile(
        rf'^\[mcp_servers\.(?:"{re.escape(sec_name)}"|\'{re.escape(sec_name)}\'|{re.escape(sec_name)})\][ \t]*(?:#[^\r\n]*)?(?:\r?\n|\Z)',
        flags=re.MULTILINE,
    )
    m = hdr_pat.search(text_in)
    if not m:
        return text_in, False
    header_chunk = m.group(0)
    start = m.end()
    next_sec = re.search(r"^\[", text_in[start:], flags=re.MULTILINE)
    end = start + next_sec.start() if next_sec else len(text_in)
    body = text_in[start:end]
    val_str = "true" if should_enable else "false"
    if re.search(r"^[ \t]*enabled[ \t]*=[ \t]*(?:true|false)", body, flags=re.MULTILINE):
        body = re.sub(
            r"^[ \t]*enabled[ \t]*=[ \t]*(?:true|false)",
            f"enabled = {val_str}",
            body,
            count=1,
            flags=re.MULTILINE,
        )
    else:
        body = f"enabled = {val_str}\n" + body.lstrip("\r\n")

    env_block_txt = ""
    if should_enable and desired_entry is not None:
        if "url" in desired_entry:
            url_toml = json.dumps(desired_entry["url"])
            body = re.sub(r"^[ \t]*command[ \t]*=[^\r\n]*\r?\n?", "", body, flags=re.MULTILINE)
            body = _remove_toml_args_assignment(body)
            if re.search(r"^[ \t]*url[ \t]*=", body, flags=re.MULTILINE):
                body = re.sub(
                    r"^[ \t]*url[ \t]*=[^\r\n]*",
                    lambda _m, u=url_toml: f"url = {u}",
                    body,
                    count=1,
                    flags=re.MULTILINE,
                )
            else:
                body = body.rstrip("\r\n") + f"\nurl = {url_toml}\n\n"
        elif "command" in desired_entry:
            cmd_toml = json.dumps(desired_entry["command"])
            args_toml = ", ".join(json.dumps(a) for a in desired_entry.get("args", []))
            body = re.sub(r"^[ \t]*url[ \t]*=[^\r\n]*\r?\n?", "", body, flags=re.MULTILINE)
            if re.search(r"^[ \t]*command[ \t]*=", body, flags=re.MULTILINE):
                body = re.sub(
                    r"^[ \t]*command[ \t]*=[^\r\n]*",
                    lambda _m, c=cmd_toml: f"command = {c}",
                    body,
                    count=1,
                    flags=re.MULTILINE,
                )
            else:
                body = body.rstrip("\r\n") + f"\ncommand = {cmd_toml}\n"
            body = _upsert_toml_args_assignment(body, args_toml)
            env_dict = desired_entry.get("env") or {}
            if env_dict:
                safe_sec = _format_toml_key(sec_name)
                env_lines = [f"[mcp_servers.{safe_sec}.env]"]
                for ek, ev in env_dict.items():
                    env_lines.append(f"{_format_toml_key(ek)} = {json.dumps(ev)}")
                env_block_txt = "\n".join(env_lines) + "\n\n"

    if not header_chunk.endswith("\n"):
        header_chunk = header_chunk + "\n"
    if env_block_txt:
        body = body.rstrip("\r\n") + "\n\n" + env_block_txt
    updated_txt = text_in[: m.start()] + header_chunk + body + text_in[end:]
    if should_enable and desired_entry is not None:
        # Remove any older duplicate .env subtable outside the freshly synced section
        if not desired_entry.get("env"):
            updated_txt = _strip_codex_env_subtable(sec_name, updated_txt)
        else:
            # Keep the first (freshly inserted) .env subtable and drop trailing duplicates
            env_pat = re.compile(
                rf'^\[mcp_servers\.(?:"{re.escape(sec_name)}"|\'{re.escape(sec_name)}\'|{re.escape(sec_name)})\.env\][ \t]*(?:#[^\r\n]*)?(?:\r?\n|\Z)',
                flags=re.MULTILINE,
            )
            matches = list(env_pat.finditer(updated_txt))
            if len(matches) > 1:
                for extra_m in reversed(matches[1:]):
                    es = extra_m.end()
                    ns = re.search(r"^\[", updated_txt[es:], flags=re.MULTILINE)
                    ee = es + ns.start() if ns else len(updated_txt)
                    updated_txt = updated_txt[: extra_m.start()].rstrip(" \t\r\n") + "\n\n" + updated_txt[ee:].lstrip("\r\n")
    else:
        updated_txt = _strip_codex_env_subtable(sec_name, updated_txt, only_if_secret=True)
    return updated_txt, True


def _sync_codex_toml_file(
    codex_cfg: pathlib.Path,
    wanted_tools: list[ToolSpec],
    all_ws_tools: list[ToolSpec],
    vault: WindowsDpapiVault,
    *,
    runtime_active: bool,
    allow_create: bool,
    ledger: dict[str, set[str]],
    force_remove_keys: set[str] | None = None,
    delete_if_empty_project_file: bool = False,
) -> tuple[bool, int]:
    """Synchronize a global or project ``config.toml`` with syntax verification and ledger protection."""
    wanted_by_id: dict[str, dict[str, Any]] = {}
    if runtime_active:
        for t in wanted_tools:
            if t.mcp_server_key and t.enabled and t.clients.get("CDX", False):
                entry = _build_mcp_entry(t, vault)
                if entry is not None:
                    wanted_by_id[t.id] = entry

    if not codex_cfg.is_file() and not (allow_create and wanted_by_id):
        return False, 0

    orig_toml = codex_cfg.read_text(encoding="utf-8-sig") if codex_cfg.is_file() else ""
    cleaned = _repair_glued_toml_headers(_strip_marked_codex_blocks(orig_toml))
    base_parsed = tomllib.loads(cleaned) if cleaned.strip() else {}

    cfg_key = os.path.normcase(str(codex_cfg.resolve()))
    tracked = ledger.setdefault(cfg_key, set())
    force_rem = force_remove_keys or set()

    alias_map: dict[str, ToolSpec] = {}
    legacy_alias_keys: set[str] = set()
    for t in all_ws_tools:
        if t.mcp_server_key:
            alias_map[t.mcp_server_key] = t
            if t.id == "unity_mcp":
                alias_map["unity-mcp"] = t
                legacy_alias_keys.add("unity-mcp")

    existing_codex_map = base_parsed.get("mcp_servers") or {}
    handled_existing: set[str] = set()
    for sec_key, t_obj in alias_map.items():
        is_legacy_alias = sec_key in legacy_alias_keys
        eff_entry = None if is_legacy_alias else wanted_by_id.get(t_obj.id)
        should_enable = eff_entry is not None
        looks_ours = _entry_looks_aiconomy_managed(sec_key, existing_codex_map.get(sec_key), alias_map)
        # Never mutate custom pre-existing user sections until AIconomy manages them
        if not should_enable and sec_key not in tracked and sec_key not in force_rem and not looks_ours:
            continue
        cleaned, found_sec = _sync_existing_codex_section(sec_key, should_enable, eff_entry, cleaned)
        if found_sec:
            if not is_legacy_alias:
                handled_existing.add(t_obj.id)
            if should_enable or looks_ours or sec_key in force_rem:
                tracked.add(sec_key)

    existing_codex_servers = set((base_parsed.get("mcp_servers") or {}).keys())
    cdx_lines: list[str] = [CODEX_BEGIN_TAG]
    cdx_added = 0
    for t in wanted_tools:
        entry = wanted_by_id.get(t.id)
        if entry is None:
            continue
        tracked.add(t.mcp_server_key)
        if t.id in handled_existing or t.mcp_server_key in existing_codex_servers:
            cdx_added += 1
            continue
        safe_key = _format_toml_key(t.mcp_server_key)
        if "url" in entry:
            cdx_lines.append(f"[mcp_servers.{safe_key}]")
            cdx_lines.append(f"url = {json.dumps(entry['url'])}")
            cdx_added += 1
        else:
            args_toml = ", ".join(json.dumps(a) for a in entry.get("args", []))
            cdx_lines.append(f"[mcp_servers.{safe_key}]")
            cdx_lines.append(f"command = {json.dumps(entry['command'])}")
            cdx_lines.append(f"args = [{args_toml}]")
            env_dict = entry.get("env") or {}
            if env_dict:
                cdx_lines.append(f"[mcp_servers.{safe_key}.env]")
                for ek, ev in env_dict.items():
                    cdx_lines.append(f"{_format_toml_key(ek)} = {json.dumps(ev)}")
            cdx_added += 1
    cdx_lines.append(CODEX_END_TAG)

    if cdx_added > 0:
        prefix_clean = cleaned.rstrip()
        new_toml = (prefix_clean + "\n\n" + "\n".join(cdx_lines) + "\n") if prefix_clean else ("\n".join(cdx_lines) + "\n")
    else:
        if delete_if_empty_project_file and not cleaned.strip():
            if codex_cfg.is_file():
                codex_cfg.unlink(missing_ok=True)
                return True, 0
            return False, 0
        new_toml = (cleaned.rstrip() + "\n") if cleaned.strip() else ""

    if new_toml.strip():
        tomllib.loads(new_toml)

    if new_toml != orig_toml:
        if codex_cfg.is_file():
            _ensure_immutable_orig_backup(codex_cfg)
            shutil.copyfile(codex_cfg, codex_cfg.with_suffix(".toml.bak"))
        _atomic_write_text(codex_cfg, new_toml)
        return True, cdx_added
    return False, cdx_added


def _is_tool_project_scoped(t: ToolSpec) -> bool:
    return bool(getattr(t, "scope_selectable", True) and str(getattr(t, "project_scope", "GLOBAL") or "GLOBAL") != "GLOBAL")


def _sync_mcp_json_clients_impl(
    tools: list[ToolSpec],
    vault: WindowsDpapiVault,
    projects_map: dict[str, str] | None = None,
    lang: str = "en",
    runtime_active: bool = True,
    extra_managed_keys: set[str] | None = None,
    home_dir: pathlib.Path | None = None,
) -> list[str]:
    """Write global and project-scoped MCP client configs (AGY, CDX, CLD, CUR) with .orig.bak & .bak backups."""
    is_tr = lang == "tr"
    unchanged_word = "değişmedi" if is_tr else "unchanged"
    projects_map = projects_map or {}
    home = home_dir or pathlib.Path.home()
    data_dir = vault.vault_file.resolve().parent
    ledger = _load_managed_ledger(data_dir)
    installed_clients = detect_installed_ai_clients(home)
    client_paths = {
        "AGY": home / ".gemini" / "config" / "mcp_config.json",
        "CLD": home / ".claude.json",
        "CUR": home / ".cursor" / "mcp.json",
    }
    messages: list[str] = []
    write_bridge_specs_manifest(tools, vault, runtime_active=runtime_active)

    ws_tools = [t for t in tools if getattr(t, "in_workspace", True)]
    managed_keys = {t.mcp_server_key for t in ws_tools if t.mcp_server_key}
    tools_by_key: dict[str, ToolSpec] = {t.mcp_server_key: t for t in ws_tools if t.mcp_server_key}
    if any(t.id == "unity_mcp" for t in ws_tools):
        managed_keys.add("unity-mcp")
        managed_keys.add("unityMCP")
        u_spec = next((t for t in ws_tools if t.id == "unity_mcp"), None)
        if u_spec is not None:
            tools_by_key["unity-mcp"] = u_spec
            tools_by_key["unityMCP"] = u_spec
    force_keys = {k for k in (extra_managed_keys or set()) if k}
    if force_keys:
        managed_keys.update(force_keys)

    # 1. Global JSON configs (AGY, CLD, CUR) — strictly exclude project-scoped and unchecked-client tools
    for code, cfg_path in client_paths.items():
        wanted: dict[str, dict[str, Any]] = {}
        client_force_rem = set(force_keys)
        if runtime_active:
            for t in ws_tools:
                if not t.mcp_server_key:
                    continue
                if t.enabled and (not t.clients.get(code, False) or _is_tool_project_scoped(t)):
                    # Active tool explicitly routed away from this client/global scope -> enforce removal
                    client_force_rem.add(t.mcp_server_key)
                    if t.id == "unity_mcp":
                        client_force_rem.add("unity-mcp")
                        client_force_rem.add("unityMCP")
                    continue
                if not (t.enabled and t.clients.get(code, False)):
                    continue
                if _is_tool_project_scoped(t):
                    continue
                entry = _build_mcp_entry(t, vault)
                if entry:
                    wanted[t.mcp_server_key] = entry
        allow_create = bool(runtime_active and wanted and code in installed_clients)
        try:
            written, err = _rewrite_mcp_json(
                cfg_path,
                managed_keys,
                wanted,
                create_if_missing=allow_create,
                lang=lang,
                ledger=ledger,
                force_remove_keys=client_force_rem,
                tools_by_key=tools_by_key,
            )
        except Exception as exc:
            written, err = False, (f"yazma hatası ({exc})" if is_tr else f"write error ({exc})")
        if err:
            messages.append(f"{code}: {err}")
        elif cfg_path.is_file():
            messages.append(f"{code} Global ({len(wanted)} MCP{'' if written else f', {unchanged_word}'})")

    # 2. Project-scoped configs (AGY .agents/plugins, CDX .codex/config.toml, CLD .mcp.json, CUR .cursor/mcp.json)
    for proj_name, proj_dir_str in projects_map.items():
        proj_dir = pathlib.Path(proj_dir_str)
        if not proj_dir.is_dir():
            continue
        scoped_tools = (
            [
                t
                for t in ws_tools
                if t.mcp_server_key and t.enabled and _is_tool_project_scoped(t) and t.project_scope == proj_name
            ]
            if runtime_active
            else []
        )

        # AGY project-scoped plugin bundle
        p_agy_wanted: dict[str, dict[str, Any]] = {}
        for t in scoped_tools:
            if t.clients.get("AGY", False):
                entry = _build_mcp_entry(t, vault)
                if entry:
                    p_agy_wanted[t.mcp_server_key] = entry
        try:
            if _sync_agy_scoped_mcp_plugin(proj_dir, p_agy_wanted):
                messages.append(f"{proj_name}/AGY ({len(p_agy_wanted)} MCP)")
        except Exception as exc:
            messages.append(f"{proj_name}/AGY: {exc}")

        # CDX project-scoped .codex/config.toml
        p_codex_cfg = proj_dir / ".codex" / "config.toml"
        try:
            cdx_p_written, cdx_p_cnt = _sync_codex_toml_file(
                p_codex_cfg,
                scoped_tools,
                ws_tools,
                vault,
                runtime_active=runtime_active,
                allow_create=bool(runtime_active and ("CDX" in installed_clients or any(t.clients.get("CDX", False) for t in scoped_tools))),
                ledger=ledger,
                force_remove_keys=force_keys,
                delete_if_empty_project_file=True,
            )
            if cdx_p_written:
                messages.append(f"{proj_name}/.codex/config.toml ({cdx_p_cnt} MCP)")
        except Exception as exc:
            messages.append(f"{proj_name}/.codex/config.toml: {exc}")

        # CLD & CUR project-scoped JSON configs
        for target_code, rel_cfg in [("CLD", ".mcp.json"), ("CUR", ".cursor/mcp.json")]:
            p_wanted: dict[str, dict[str, Any]] = {}
            for t in scoped_tools:
                if t.clients.get(target_code, False):
                    entry = _build_mcp_entry(t, vault)
                    if entry:
                        p_wanted[t.mcp_server_key] = entry
            p_cfg = proj_dir / rel_cfg
            try:
                written, err = _rewrite_mcp_json(
                    p_cfg,
                    managed_keys,
                    p_wanted,
                    create_if_missing=bool(runtime_active and p_wanted),
                    lang=lang,
                    ledger=ledger,
                    force_remove_keys=force_keys,
                )
            except Exception as exc:
                written, err = False, (f"yazma hatası ({exc})" if is_tr else f"write error ({exc})")
            if err:
                messages.append(f"{proj_name}/{rel_cfg}: {err}")
            elif written:
                messages.append(f"{proj_name}/{rel_cfg} ({len(p_wanted)} MCP)")

    # 3. Global Codex config (~/.codex/config.toml) — strictly global tools only
    codex_cfg = home / ".codex" / "config.toml"
    global_cdx_tools = [t for t in ws_tools if not _is_tool_project_scoped(t)]
    cdx_force_rem = set(force_keys)
    if runtime_active:
        for t in ws_tools:
            if t.mcp_server_key and t.enabled and (not t.clients.get("CDX", False) or _is_tool_project_scoped(t)):
                cdx_force_rem.add(t.mcp_server_key)
                if t.id == "unity_mcp":
                    cdx_force_rem.add("unity-mcp")
                    cdx_force_rem.add("unityMCP")
    allow_global_cdx = bool(runtime_active and ("CDX" in installed_clients or codex_cfg.parent.is_dir()))
    try:
        cdx_written, cdx_cnt = _sync_codex_toml_file(
            codex_cfg,
            global_cdx_tools,
            ws_tools,
            vault,
            runtime_active=runtime_active,
            allow_create=allow_global_cdx,
            ledger=ledger,
            force_remove_keys=cdx_force_rem,
            delete_if_empty_project_file=False,
        )
        if codex_cfg.is_file():
            messages.append(f"CDX ({cdx_cnt} MCP{'' if cdx_written else f', {unchanged_word}'})")
    except Exception as exc:
        messages.append(f"CDX hatası ({exc})" if is_tr else f"CDX error ({exc})")

    _save_managed_ledger(data_dir, ledger)
    return messages
