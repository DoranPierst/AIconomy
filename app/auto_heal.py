"""Expanded Auto-Heal engine: classifies log errors/warnings and heals runtime, skill, config, and host issues."""
from __future__ import annotations

import dataclasses
import pathlib
import re
import time
from typing import Any

from .catalog import ToolSpec
from .host_apps import launch_host_app_for_tool
from .mcp_config import (
    discover_custom_skill_pack_items,
    has_skill_tool_always_on_rule,
    sync_blender_skills_on_disk,
    sync_caveman_on_disk,
    sync_custom_skill_tools_on_disk,
    sync_mcp_json_clients,
)
from .oauth import supports_oauth
from .plugins import can_uninstall_tool_from_disk, install_library_tool, update_single_tool
from .processes import (
    enforce_tool_runtime_state,
    find_port_owner,
    free_trellis_vram,
    kill_zombie_port_process,
    scan_live_process_locations,
    wait_for_started_ports,
    wait_for_unity_mcp_session,
)
from .storage import WindowsDpapiVault


@dataclasses.dataclass(frozen=True)
class HealPlan:
    """Actionable Auto-Heal remediation plan linked to a tool or log entry."""

    action_id: str
    tool_id: str
    tool_name: str
    label: str
    detail: str
    port: int = 0
    vault_key_name: str = ""
    host_kind: str = ""


_DEFAULT_PORT_TOOL_MAP: dict[int, str] = {
    9121: "serena",
    8080: "unity_mcp",
    9876: "blender_mcp",
    8790: "trellis",
}


def _build_port_tool_map(tools: list[ToolSpec]) -> dict[int, str]:
    """Build dynamic port -> tool_id map preferring live configured ToolSpec ports."""
    mapping = dict(_DEFAULT_PORT_TOOL_MAP)
    for t in tools:
        if t.port:
            mapping[int(t.port)] = t.id
    return mapping


def _tool_port(tools: list[ToolSpec], tool_id: str, default_port: int) -> int:
    t = next((x for x in tools if x.id == tool_id), None)
    return int(t.port) if (t is not None and t.port) else default_port


def _match_tool_for_log(entry: dict[str, Any], tools: list[ToolSpec]) -> ToolSpec | None:
    tool_lbl = str(entry.get("tool") or "").strip().lower()
    raw_port = entry.get("port")
    port_num = int(raw_port) if isinstance(raw_port, int) and raw_port > 0 else 0
    port_map = _build_port_tool_map(tools)

    if tool_lbl:
        for t in tools:
            if t.name.lower() == tool_lbl or t.id.lower() == tool_lbl:
                return t
        for t in tools:
            if t.name.lower() in tool_lbl or (len(tool_lbl) >= 4 and tool_lbl in t.name.lower()):
                return t
    if port_num:
        for t in tools:
            if t.port and int(t.port) == port_num:
                return t
        mapped_id = port_map.get(port_num)
        if mapped_id:
            return next((t for t in tools if t.id == mapped_id), None)

    blob = f"{entry.get('summary', '')} {entry.get('raw_detail', '')}".lower()
    for t in tools:
        if getattr(t, "in_workspace", True) or t.id in ("caveman", "blender_skills", "blender_mcp", "unity_mcp", "serena", "trellis"):
            if t.name.lower() in blob or t.id.replace("_", " ") in blob or t.id in blob:
                return t
    return None


def _extract_port_from_text(
    entry: dict[str, Any],
    tool: ToolSpec | None,
    tools: list[ToolSpec] | None = None,
) -> int:
    raw_port = entry.get("port")
    if isinstance(raw_port, int) and raw_port > 0:
        return raw_port
    if tool is not None and tool.port:
        return int(tool.port)
    blob = f"{entry.get('tool', '')} {entry.get('summary', '')} {entry.get('raw_detail', '')}"
    known_ports = set(_build_port_tool_map(tools or []).keys())
    for m_col in re.finditer(r":(\d{4,5})\b", blob):
        p_cand = int(m_col.group(1))
        if p_cand in known_ports:
            return p_cand
    m2 = re.search(r"port\s*:?\s*(\d{4,5})", blob, re.IGNORECASE)
    if m2:
        p_cand = int(m2.group(1))
        if 1 <= p_cand <= 65535:
            return p_cand
    m3 = re.search(r"127\.0\.0\.1:(\d{4,5})\b", blob)
    if m3:
        p_cand = int(m3.group(1))
        if 1 <= p_cand <= 65535:
            return p_cand
    return 0


def classify_log_for_auto_heal(
    entry: dict[str, Any],
    tools: list[ToolSpec],
    vault: WindowsDpapiVault | None = None,
    lang: str = "en",
) -> HealPlan | None:
    """Inspect a log row and return a HealPlan if Auto-Heal can resolve it, else None."""
    lvl = str(entry.get("level") or "").upper()
    if lvl not in ("ERR", "WARN"):
        return None

    is_tr = lang == "tr"
    summary = str(entry.get("summary") or "")
    raw = str(entry.get("raw_detail") or "")
    tool_col = str(entry.get("tool") or "")
    blob = f"{tool_col}\n{summary}\n{raw}".lower()

    tool = _match_tool_for_log(entry, tools)
    t_id = tool.id if tool else ""
    t_name = tool.name if tool else (tool_col or "AIconomy")
    port = _extract_port_from_text(entry, tool, tools)
    port_map = _build_port_tool_map(tools)
    serena_port = _tool_port(tools, "serena", 9121)
    unity_port = _tool_port(tools, "unity_mcp", 8080)
    blender_port = _tool_port(tools, "blender_mcp", 9876)
    trellis_port = _tool_port(tools, "trellis", 8790)

    # 0. Missing uv/uvx runtime
    if "uv bulunamadı" in blob or "uvx bulunamadı" in blob or "uvx eksik" in blob or "uv package manager not found" in blob or "'uvx' not found" in blob or "uvx missing" in blob:
        return HealPlan(
            action_id="install_uv",
            tool_id=t_id,
            tool_name=t_name,
            label="uv / uvx Kur (1 Tık)" if is_tr else "Install uv / uvx (1-Click)",
            detail=(
                "Resmi uv ve uvx araçlarını indirip PATH'e ekler."
                if is_tr
                else "Downloads official uv and uvx binaries and adds them to PATH."
            ),
        )

    # 0b. Unity Editor disconnected / Auto-Start disabled
    if (t_id == "unity_mcp" or "unity" in blob) and (
        "0 oturum" in blob
        or "0 sessions" in blob
        or "unity bağlı değil" in blob
        or "unity not connected" in blob
        or "unity kapalı" in blob
        or "unity closed" in blob
    ):
        return HealPlan(
            action_id="enable_unity_autostart",
            tool_id="unity_mcp",
            tool_name="Unity MCP",
            label="Unity Köprüsünü Bağla" if is_tr else "Connect Unity Bridge",
            detail=(
                "Unity EditorPrefs 'Auto-Start on Load' ve portu ayarlar, sunucuyu doğrular ve açık Unity oturumunun bağlanmasını bekler."
                if is_tr
                else "Configures Unity EditorPrefs 'Auto-Start on Load' & port, verifies the server, and waits for the open Unity Editor session to connect."
            ),
            port=port or unity_port,
        )

    # 0c. Blender MCP addon missing
    if (t_id == "blender_mcp" or "blender" in blob) and ("eklentisi eksik" in blob or "eklenti eksik" in blob or "addon missing" in blob or "blender_mcp.py" in blob):
        return HealPlan(
            action_id="install_blender_addon",
            tool_id="blender_mcp",
            tool_name="Blender MCP",
            label="Blender Eklentisini Kur" if is_tr else "Install Blender Addon",
            detail=(
                "Blender MCP eklentisini kurar ve Blender tercihlerinde etkinleştirir."
                if is_tr
                else "Installs the Blender MCP addon and enables it in Blender preferences."
            ),
        )

    # 1. Vault Master Passphrase locked
    if (
        "kasa kilitli" in blob
        or "vault is locked" in blob
        or "vault locked" in blob
        or "exit code 3" in blob
        or "çıkış kodu 3" in blob
        or (vault is not None and vault.is_locked() and ("passphrase" in blob or "parola" in blob))
    ):
        return HealPlan(
            action_id="unlock_vault_pin",
            tool_id=t_id,
            tool_name=t_name,
            label="Kasa Kilidini Aç" if is_tr else "Unlock Vault",
            detail=(
                "Kasa kilidini açmak için Ayarlar > API Anahtarları penceresini açar."
                if is_tr
                else "Opens Settings > API Keys to unlock the DPAPI vault."
            ),
        )

    # 2. Missing required API key (or OAuth setup)
    key_match = re.search(r"\b([A-Z][A-Z0-9_]{2,}_(?:API_KEY|KEY|TOKEN|SECRET))\b", f"{summary} {raw}")
    missing_key_hint = (
        "anahtar eksik" in blob
        or "api anahtarı eksik" in blob
        or "missing key" in blob
        or "api key missing" in blob
        or ("missing " in blob and key_match is not None)
    )
    if missing_key_hint:
        key_name = (tool.vault_key_name if tool and tool.vault_key_name else "") or (
            key_match.group(1) if key_match else ""
        )
        can_oauth = bool(tool and supports_oauth(tool.id))
        return HealPlan(
            action_id="configure_vault_key",
            tool_id=t_id,
            tool_name=t_name,
            label=(
                ("OAuth / Anahtar Ayarla" if can_oauth else "API Anahtarı Gir")
                if is_tr
                else ("Setup OAuth / Key" if can_oauth else "Configure API Key")
            ),
            detail=(
                f"{t_name} için eksik kimlik bilgisini ({key_name or 'OAuth'}) yapılandırır."
                if is_tr
                else f"Opens credential setup ({key_name or 'OAuth'}) for {t_name}."
            ),
            vault_key_name=key_name,
        )

    # 3. Skill / Rule / Antigravity mirror missing or out of sync
    is_skill_tool = bool(
        tool
        and (
            tool.id in ("caveman", "blender_skills")
            or (
                not tool.mcp_server_key
                and (tool.kind in ("skill_pack", "rule") or (tool.install_cmd or "").strip().startswith("git clone "))
            )
        )
    )
    skill_err_hint = (
        "agy skill" in blob
        or "skill.md eksik" in blob
        or "skill.md missing" in blob
        or "kurulu değil" in blob
        or "not installed" in blob
        or "senkronu eksik" in blob
        or "mirror missing" in blob
    )
    if is_skill_tool and (skill_err_hint or "skill" in blob or "caveman" in blob):
        return HealPlan(
            action_id="sync_skills_mirror",
            tool_id=t_id,
            tool_name=t_name,
            label="Skill Kur ve Senkronla" if is_tr else "Install & Sync Skills",
            detail=(
                f"{t_name} dosyalarını kurar ve Antigravity (~/.gemini/config/skills) ile eşitler."
                if is_tr
                else f"Installs {t_name} if missing and syncs disk + Antigravity skill mirrors."
            ),
        )

    # 4. Zombie / stuck port process
    zombie_hint = (
        "zombie" in blob
        or "asılı" in blob
        or "stuck" in blob
        or "eaddrinuse" in blob
        or "address already in use" in blob
        or "kapalı ama port" in blob
        or "still open" in blob
    )
    if zombie_hint and port > 0:
        return HealPlan(
            action_id="clean_zombie_port",
            tool_id=t_id,
            tool_name=t_name,
            label=f"Port :{port} Temizle" if is_tr else f"Clean Port :{port}",
            detail=(
                f"Port :{port} üzerindeki asılı arka plan sürecini temizler (açık editörler korunur)."
                if is_tr
                else f"Releases stuck background process on port :{port} (protects visible editors)."
            ),
            port=port,
        )

    # 5. Local HTTP MCP server offline / HTTP error (Serena, Unity MCP)
    http_err_hint = (
        "çevrimdışı" in blob
        or "offline" in blob
        or "yanıt vermiyor" in blob
        or "no response" in blob
        or "http hatası" in blob
        or "http err" in blob
        or "connection refused" in blob
        or "bağlantı reddedildi" in blob
        or "sunucu yanıt" in blob
    )
    if (t_id in ("serena", "unity_mcp") or port in (serena_port, unity_port)) and http_err_hint:
        target_id = t_id or port_map.get(port, "")
        target_port = port or (serena_port if target_id == "serena" else unity_port)
        return HealPlan(
            action_id="restart_http_server",
            tool_id=target_id,
            tool_name=t_name,
            label="Sunucuyu Yeniden Başlat" if is_tr else "Restart Server",
            detail=(
                f"{t_name} yerel HTTP sunucusunu (:{target_port}) yeniden başlatıp configleri yeniler."
                if is_tr
                else f"Restarts local HTTP server for {t_name} (:{target_port}) and resyncs configs."
            ),
            port=target_port,
        )

    # 6. AI client config write/read/sync error
    cfg_hint = (
        "mcp_config.json" in blob
        or "config.toml" in blob
        or ".claude.json" in blob
        or ".cursor/mcp.json" in blob
        or "cdx hatası" in blob
        or "cdx error" in blob
        or "yazma hatası" in blob
        or "write error" in blob
        or "config senkron" in blob
        or "config sync" in blob
    )
    if cfg_hint:
        return HealPlan(
            action_id="resync_client_configs",
            tool_id=t_id,
            tool_name=t_name,
            label="Configleri Yeniden Yaz" if is_tr else "Resync Configs",
            detail=(
                "Tüm AI istemci config dosyalarını ve skill aynalarını güvenli biçimde yeniden yazar."
                if is_tr
                else "Atomically resyncs all AI client config files and skill mirrors."
            ),
        )

    # 7. Plugin update check failure
    if "güncelleme kontrol" in blob or "update check" in blob:
        return HealPlan(
            action_id="refresh_plugin_updates",
            tool_id=t_id,
            tool_name=t_name,
            label="Kontrolü Tekrarla" if is_tr else "Retry Update Check",
            detail=(
                "Eklenti sürüm kontrolünü yeniden çalıştırır."
                if is_tr
                else "Retries the plugin update check."
            ),
        )

    # 8. Missing binary / broken npm or uv package / install failure
    install_err_hint = (
        "kurulum hatası" in blob
        or "installation error" in blob
        or "kurulu değil" in blob
        or "not installed" in blob
        or "komut bulunamadı" in blob
        or "command not found" in blob
        or "cannot find module" in blob
        or "paket bozuk" in blob
        or "corrupt package" in blob
        or "corrupt npx" in blob
        or "corrupt global npm" in blob
        or "corrupt uv tool" in blob
        or "bozuk npx" in blob
        or "bozuk global npm" in blob
        or "bozuk uv araç" in blob
        or "exit code" in blob
        or "çıkış kodu" in blob
        or "güncelleme hatası" in blob
        or "update failed" in blob
    )
    if tool is not None and install_err_hint and can_uninstall_tool_from_disk(tool):
        return HealPlan(
            action_id="install_missing_tool",
            tool_id=tool.id,
            tool_name=tool.name,
            label="Aracı Onar / Yeniden Kur" if is_tr else "Repair / Reinstall Tool",
            detail=(
                f"{tool.name} paketini yeniden indirip kurar ve istemci configlerini günceller."
                if is_tr
                else f"Re-downloads and reinstalls {tool.name}, then resyncs client configs."
            ),
        )

    # 9. Host app closed / Blender socket missing
    blender_sock_hint = (
        "kapalı" in blob
        or "closed" in blob
        or "soket" in blob
        or "socket" in blob
        or str(blender_port) in blob
        or "connection refused" in blob
    )
    if (t_id == "blender_mcp" or "blender" in blob) and blender_sock_hint:
        b_port = int(tool.port or blender_port) if tool and tool.id == "blender_mcp" else blender_port
        return HealPlan(
            action_id="launch_host_app",
            tool_id="blender_mcp",
            tool_name="Blender MCP",
            label="Blender'ı Başlat" if is_tr else "Launch Blender",
            detail=(
                f"Blender uygulamasını başlatır ve :{b_port} MCP soketini yeniden tarar."
                if is_tr
                else f"Launches Blender and re-scans the :{b_port} MCP socket."
            ),
            port=b_port,
            host_kind="blender",
        )

    # 10. TRELLIS / GPU VRAM OOM
    vram_hint = (
        "cuda out of memory" in blob
        or ("vram" in blob and ("dolu" in blob or "oom" in blob or "error" in blob or "hata" in blob))
        or ((t_id == "trellis" or port == trellis_port) and ("oom" in blob or "memory" in blob or "bellek" in blob))
    )
    if vram_hint:
        return HealPlan(
            action_id="free_gpu_vram",
            tool_id="trellis",
            tool_name="TRELLIS",
            label="GPU VRAM Boşalt" if is_tr else "Free GPU VRAM",
            detail=(
                "Arka plandaki TRELLIS GPU sunucusunu durdurup VRAM belleğini boşaltır."
                if is_tr
                else "Stops background TRELLIS GPU server to release VRAM."
            ),
            port=trellis_port,
        )

    return None


def _has_dir_skill_mirror(skills_root: pathlib.Path, tool_id: str) -> bool:
    if not skills_root.is_dir():
        return False
    if (skills_root / tool_id).is_dir():
        return True
    return any(c.is_dir() and c.name.startswith(f"{tool_id}__") for c in skills_root.iterdir())


def detect_background_heal_plans(
    tools: list[ToolSpec],
    live_map: dict[str, str],
    health_results: list[tuple[str, bool, str, str, int, str, str]],
    runtime_running: bool,
    lang: str = "en",
    projects_map: dict[str, str] | None = None,
    home_dir: pathlib.Path | None = None,
) -> list[HealPlan]:
    """Identify safe issues that can be repaired automatically in the background."""
    if not runtime_running:
        return []
    is_tr = lang == "tr"
    by_id = {t.id: t for t in tools}
    plans: list[HealPlan] = []
    seen_keys: set[str] = set()
    projs = projects_map or {}

    def _add(p: HealPlan) -> None:
        k = f"{p.action_id}:{p.tool_id}:{p.port}"
        if k not in seen_keys:
            seen_keys.add(k)
            plans.append(p)

    home = home_dir or pathlib.Path.home()

    for tid, ok, h_state, _ping_str, _ms, _detail, _loc in health_results:
        t = by_id.get(tid)
        if t is None or not getattr(t, "in_workspace", True) or not t.enabled:
            continue

        # A. Local HTTP MCP server offline while runtime is running (never restart when only waiting for Unity session)
        if tid in ("serena", "unity_mcp") and t.port and not ok and h_state == "error" and runtime_running:
            _add(
                HealPlan(
                    action_id="restart_http_server",
                    tool_id=t.id,
                    tool_name=t.name,
                    label="Sunucuyu Yeniden Başlat" if is_tr else "Restart Server",
                    detail=f"Auto-heal HTTP server {t.name} (:{int(t.port)})",
                    port=int(t.port),
                )
            )

        # B. Windowless zombie blender.exe holding port 9876 (never touches visible GUI Blender or -b batch jobs)
        if tid == "blender_mcp" and live_map.get("blender_zombie_pid") and live_map.get("blender_open") != "1":
            b_port = int(t.port or 9876)
            _add(
                HealPlan(
                    action_id="clean_zombie_port",
                    tool_id=t.id,
                    tool_name=t.name,
                    label=f"Port :{b_port} Temizle" if is_tr else f"Clean Port :{b_port}",
                    detail="Clean windowless stuck blender.exe zombie process",
                    port=b_port,
                )
            )

        # C. Caveman or Antigravity skill/rule mirror drift while enabled (global or project-scoped)
        if tid == "caveman":
            active_md = home / ".agents" / "skills" / "caveman" / "SKILL.md"
            disabled_md = home / ".agents" / "skills_disabled" / "caveman" / "SKILL.md"
            agy_md = home / ".gemini" / "config" / "skills" / "caveman" / "SKILL.md"
            agy_rule = home / ".gemini" / "config" / "plugins" / "aiconomy-caveman" / "rules" / "AGENTS.md"
            has_any_copy = active_md.is_file() or disabled_md.is_file()
            want_agy = bool(t.clients.get("AGY", False))
            want_agents = bool(t.clients.get("CDX", False) or t.clients.get("CLD", False) or t.clients.get("CUR", False))
            is_global = t.project_scope == "GLOBAL" or not projs or t.project_scope not in projs
            if is_global:
                expect_agy_rule = (home / ".gemini" / "config").is_dir() or (home / ".gemini" / "antigravity").is_dir()
                rule_ok = (not expect_agy_rule) or (
                    agy_rule.is_file()
                    and "Pre-Send Check" in agy_rule.read_text(encoding="utf-8", errors="ignore")
                )
                if want_agents:
                    agy_ok = active_md.is_file() and rule_ok and not agy_md.is_file()
                    agy_drift = (want_agy and not agy_ok) or (not want_agy and (agy_md.is_file() or agy_rule.is_file()))
                else:
                    agy_ok = agy_md.is_file() and rule_ok
                    agy_drift = (want_agy and not agy_ok) or (not want_agy and (agy_md.is_file() or agy_rule.is_file()))
                agents_drift = (want_agents and not active_md.is_file()) or (not want_agents and active_md.is_file())
            else:
                p_root = pathlib.Path(projs[t.project_scope])
                if not p_root.is_dir():
                    continue
                p_agy_md = p_root / ".agent" / "skills" / "caveman" / "SKILL.md"
                p_agy_rule = p_root / ".agents" / "plugins" / "aiconomy-caveman" / "rules" / "AGENTS.md"
                p_ag_md = p_root / ".agents" / "skills" / "caveman" / "SKILL.md"
                p_agy_ok = p_agy_md.is_file() and p_agy_rule.is_file()
                agy_drift = (
                    agy_md.is_file()
                    or agy_rule.is_file()
                    or (want_agy and not p_agy_ok)
                    or (not want_agy and (p_agy_md.is_file() or p_agy_rule.is_file()))
                )
                agents_drift = (
                    active_md.is_file()
                    or (want_agents and not p_ag_md.is_file())
                    or (not want_agents and p_ag_md.is_file())
                )
            if has_any_copy and (agy_drift or agents_drift):
                _add(
                    HealPlan(
                        action_id="sync_skills_mirror",
                        tool_id=t.id,
                        tool_name=t.name,
                        label="Skill Senkronla" if is_tr else "Sync Skills",
                        detail="Reconcile Caveman rule/skill and per-client isolation",
                    )
                )

        # D. Custom Git skill pack / rule drift while enabled (global or project-scoped)
        elif (
            tid != "blender_skills"
            and not t.mcp_server_key
            and (t.kind in ("skill_pack", "rule") or (t.install_cmd or "").strip().startswith("git clone "))
        ):
            act_dir = home / ".agents" / "skills" / t.id
            dis_dir = home / ".agents" / "skills_disabled" / t.id
            agents_skills_dir = home / ".agents" / "skills"
            agy_root = home / ".gemini" / "config" / "skills"
            has_global_agy = _has_dir_skill_mirror(agy_root, t.id)
            has_global_agents = _has_dir_skill_mirror(agents_skills_dir, t.id)
            has_any_copy = act_dir.is_dir() or dis_dir.is_dir()
            want_agy = bool(t.clients.get("AGY", False))
            want_agents = bool(
                t.clients.get("CDX", False) or t.clients.get("CLD", False) or t.clients.get("CUR", False)
            )
            is_global = (
                not getattr(t, "scope_selectable", True)
                or t.project_scope == "GLOBAL"
                or not projs
                or t.project_scope not in projs
            )
            raw_dis_sub = getattr(t, "disabled_subskills", None) or []
            dis_sub_set = {str(s).strip() for s in raw_dis_sub if str(s).strip()}
            has_disabled_sub = bool(dis_sub_set)
            all_subskills_off = False
            if has_any_copy and has_disabled_sub:
                disc_items = discover_custom_skill_pack_items(t.id, agents_root=home / ".agents")
                if disc_items and all(it["id"] in dis_sub_set for it in disc_items):
                    all_subskills_off = True
            if is_global:
                expect_agy_rule = (home / ".gemini" / "config").is_dir() or (home / ".gemini" / "antigravity").is_dir()
                agy_rule_exists, _ = has_skill_tool_always_on_rule(t.id, "AGY", home=home)
                if all_subskills_off:
                    agy_drift = has_global_agy or agy_rule_exists
                    agents_drift = act_dir.is_dir() or has_global_agents
                else:
                    is_single_root = (act_dir / "SKILL.md").is_file() or (dis_dir / "SKILL.md").is_file()
                    agents_covers_agy = want_agents and (has_disabled_sub or is_single_root)
                    agy_rule_drift = (want_agy and expect_agy_rule and not agy_rule_exists) or (
                        not want_agy and agy_rule_exists
                    )
                    if agents_covers_agy:
                        agy_drift = has_global_agy or agy_rule_drift
                    else:
                        agy_drift = (want_agy and not has_global_agy) or (not want_agy and has_global_agy) or agy_rule_drift
                    if want_agents and has_disabled_sub:
                        agents_drift = act_dir.is_dir() or not has_global_agents
                    else:
                        agents_drift = (want_agents and not act_dir.is_dir()) or (not want_agents and has_global_agents)
            else:
                p_root = pathlib.Path(projs[t.project_scope])
                if not p_root.is_dir():
                    continue
                p_has_agy = _has_dir_skill_mirror(p_root / ".agent" / "skills", t.id)
                p_has_agents = _has_dir_skill_mirror(p_root / ".agents" / "skills", t.id)
                g_agy_rule_exists, _ = has_skill_tool_always_on_rule(t.id, "AGY", home=home)
                p_agy_rule_exists, _ = has_skill_tool_always_on_rule(
                    t.id, "AGY", home=home, is_proj=True, proj_root=p_root
                )
                if all_subskills_off:
                    agy_drift = has_global_agy or p_has_agy or g_agy_rule_exists or p_agy_rule_exists
                    agents_drift = act_dir.is_dir() or has_global_agents or p_has_agents
                else:
                    p_rule_drift = (
                        g_agy_rule_exists
                        or (want_agy and not p_agy_rule_exists)
                        or (not want_agy and p_agy_rule_exists)
                    )
                    agy_drift = has_global_agy or (want_agy and not p_has_agy) or (not want_agy and p_has_agy) or p_rule_drift
                    agents_drift = has_global_agents or (want_agents and not p_has_agents) or (not want_agents and p_has_agents)
            if has_any_copy and (agy_drift or agents_drift):
                _add(
                    HealPlan(
                        action_id="sync_skills_mirror",
                        tool_id=t.id,
                        tool_name=t.name,
                        label="Skill Senkronla" if is_tr else "Sync Skills",
                        detail=f"Reconcile {t.name} skill and per-client isolation",
                    )
                )

    return plans


def execute_background_heal_plan(
    plan: HealPlan,
    tools: list[ToolSpec],
    active_skills: set[str],
    projects_map: dict[str, str],
    vault: WindowsDpapiVault,
    lang: str = "en",
    runtime_active: bool = True,
) -> tuple[bool, str, str]:
    """Execute a non-UI HealPlan on a worker thread. Returns (ok, short_summary, raw_detail)."""
    is_tr = lang == "tr"
    by_id = {t.id: t for t in tools}
    tool = by_id.get(plan.tool_id) if plan.tool_id else None

    try:
        if plan.action_id == "restart_http_server":
            if tool is None:
                return False, ("Hedef araç bulunamadı." if is_tr else "Target tool not found."), plan.tool_id
            if not runtime_active:
                enforce_tool_runtime_state(
                    tool,
                    projects_map,
                    allow_stop=True,
                    allow_start=False,
                    restart_if_running=False,
                    lang=lang,
                )
                cfg_msgs = sync_mcp_json_clients(tools, vault, projects_map, lang=lang, runtime_active=False)
                msg = (
                    f"{tool.name} sıfırlandı (Araçları Başlat dediğinizde temiz çalışacak)."
                    if is_tr
                    else f"{tool.name} reset cleanly (will launch when you click Start Tools)."
                )
                return True, msg, "\n".join([msg, *cfg_msgs])

            note = enforce_tool_runtime_state(
                tool,
                projects_map,
                allow_stop=False,
                allow_start=True,
                restart_if_running=True,
                lang=lang,
            )
            if tool.port:
                wait_for_started_ports([int(tool.port)], timeout=3.0)
            cfg_msgs = sync_mcp_json_clients(tools, vault, projects_map, lang=lang, runtime_active=True)
            if note:
                msg = f"{tool.name}: {note.strip()}"
                return True, msg, "\n".join([msg, *cfg_msgs])
            msg = (
                f"{tool.name} zaten çalışıyor veya ikili dosya bulunamadı."
                if is_tr
                else f"{tool.name} is already running or its executable was not found."
            )
            return False, msg, "\n".join([msg, *cfg_msgs])

        if plan.action_id == "clean_zombie_port":
            if plan.port <= 0:
                return False, ("Geçersiz port." if is_tr else "Invalid port."), ""
            bm_t = by_id.get("blender_mcp")
            b_port = int(bm_t.port or 9876) if bm_t else 9876
            ok, msg = kill_zombie_port_process(plan.port, lang=lang, blender_port=b_port)
            extra = ""
            if runtime_active and ok and tool is not None and tool.enabled and tool.id in ("serena", "unity_mcp"):
                time.sleep(0.4)
                extra = enforce_tool_runtime_state(tool, projects_map, allow_stop=False, allow_start=True, lang=lang)
            full_msg = f"{msg}{extra}"
            return ok, full_msg, full_msg

        if plan.action_id == "sync_skills_mirror":
            if tool is None:
                return False, ("Skill aracı bulunamadı." if is_tr else "Skill tool not found."), plan.tool_id
            raw_parts: list[str] = []
            if tool.id == "caveman":
                home = pathlib.Path.home()
                has_disk = (home / ".agents" / "skills" / "caveman" / "SKILL.md").is_file() or (
                    home / ".agents" / "skills_disabled" / "caveman" / "SKILL.md"
                ).is_file()
                if not has_disk:
                    ok_i, _ver, i_msg, i_raw = update_single_tool(tool, active_skills, install_if_missing=True, lang=lang)
                    raw_parts.append(i_raw or i_msg)
                    if not ok_i:
                        return False, i_msg, "\n".join(raw_parts)
                ok_s, s_msg = sync_caveman_on_disk(
                    tool, lang=lang, runtime_active=runtime_active, projects_map=projects_map
                )
                raw_parts.append(s_msg)
                return ok_s, s_msg, "\n".join(raw_parts)

            if tool.id == "blender_skills":
                plugin_dir = pathlib.Path.home() / ".gemini" / "config" / "plugins" / "blender-skills"
                if not (plugin_dir / "skills").is_dir() and not (plugin_dir / "skills_disabled").is_dir():
                    ok_i, _ver, i_msg, i_raw = update_single_tool(tool, active_skills, install_if_missing=True, lang=lang)
                    raw_parts.append(i_raw or i_msg)
                    if not ok_i:
                        return False, i_msg, "\n".join(raw_parts)
                ok_s, s_msg = sync_blender_skills_on_disk(
                    active_skills,
                    bool(getattr(tool, "in_workspace", True) and tool.enabled),
                    tool.project_scope,
                    projects_map,
                    lang=lang,
                    clients=dict(tool.clients),
                    runtime_active=runtime_active,
                )
                raw_parts.append(s_msg)
                return ok_s, s_msg, "\n".join(raw_parts)

            # Custom Git skill pack / rule
            home = pathlib.Path.home()
            has_custom = (home / ".agents" / "skills" / tool.id).is_dir() or (
                home / ".agents" / "skills_disabled" / tool.id
            ).is_dir()
            if not has_custom and (tool.install_cmd or "").strip().startswith("git clone "):
                ok_i, _ver, i_msg, i_raw = install_library_tool(tool, active_skills, lang=lang)
                raw_parts.append(i_raw or i_msg)
                if not ok_i:
                    return False, i_msg, "\n".join(raw_parts)
            s_msgs = sync_custom_skill_tools_on_disk(
                [tool], lang=lang, runtime_active=runtime_active, projects_map=projects_map
            )
            summary = " | ".join(s_msgs) if s_msgs else (
                f"{tool.name} skill senkronizasyonu tamamlandı." if is_tr else f"Synced {tool.name} skill mirror."
            )
            raw_parts.append(summary)
            return True, summary, "\n".join(raw_parts)

        if plan.action_id == "resync_client_configs":
            raw_parts = []
            bs_tool = by_id.get("blender_skills")
            if bs_tool:
                _ok, b_msg = sync_blender_skills_on_disk(
                    active_skills,
                    bool(getattr(bs_tool, "in_workspace", True) and bs_tool.enabled),
                    bs_tool.project_scope,
                    projects_map,
                    lang=lang,
                    clients=dict(bs_tool.clients),
                    runtime_active=runtime_active,
                )
                raw_parts.append(b_msg)
            cv_tool = by_id.get("caveman")
            if cv_tool:
                _ok, c_msg = sync_caveman_on_disk(
                    cv_tool, lang=lang, runtime_active=runtime_active, projects_map=projects_map
                )
                raw_parts.append(c_msg)
            raw_parts.extend(
                sync_custom_skill_tools_on_disk(
                    tools, lang=lang, runtime_active=runtime_active, projects_map=projects_map
                )
            )
            cfg_msgs = sync_mcp_json_clients(tools, vault, projects_map, lang=lang, runtime_active=runtime_active)
            raw_parts.extend(cfg_msgs)
            summary = " | ".join(cfg_msgs) if cfg_msgs else (
                "İstemci config dosyaları yenilendi." if is_tr else "AI client configs resynced."
            )
            return True, summary, "\n".join(raw_parts)

        if plan.action_id == "install_missing_tool":
            if tool is None:
                return False, ("Kurulacak araç bulunamadı." if is_tr else "Tool to install not found."), plan.tool_id
            ok_i, _ver, i_msg, i_raw = install_library_tool(tool, active_skills, lang=lang)
            if ok_i:
                if _ver:
                    from .plugins import _format_version_tag, sync_pinned_version_on_tool

                    tool.version = _format_version_tag(_ver)
                    sync_pinned_version_on_tool(tool, _ver)
                sync_mcp_json_clients(tools, vault, projects_map, lang=lang, runtime_active=runtime_active)
                sync_custom_skill_tools_on_disk(
                    [tool], lang=lang, runtime_active=runtime_active, projects_map=projects_map
                )
            return ok_i, i_msg, i_raw or i_msg

        if plan.action_id == "launch_host_app":
            tr_tool = by_id.get("trellis")
            bm_tool = by_id.get("blender_mcp")
            um_tool = by_id.get("unity_mcp")
            tr_res_map = {0: 512, 1: 1024, 2: 1536}
            tr_res = tr_res_map.get(int(tr_tool.mode_index), 1024) if tr_tool else 1024
            ok_h, h_msg = launch_host_app_for_tool(
                host_kind=plan.host_kind or "blender",
                projects_map=projects_map,
                target_scope=tool.project_scope if tool else "GLOBAL",
                headless=False,
                trellis_root=tr_tool.param_value if tr_tool else "",
                lang=lang,
                blender_port=int(bm_tool.port or 9876) if bm_tool else 9876,
                unity_port=int(um_tool.port or 8080) if um_tool else 8080,
                trellis_port=int(tr_tool.port or 8790) if tr_tool else 8790,
                trellis_res=tr_res,
            )
            return ok_h, h_msg, h_msg

        if plan.action_id == "install_uv":
            from .environment import install_uv_windows

            ok_u, u_msg = install_uv_windows(lang=lang)
            return ok_u, u_msg, u_msg

        if plan.action_id == "enable_unity_autostart":
            from .environment import (
                enable_unity_mcp_auto_start,
                inspect_unity_project_mcp,
                install_unity_mcp_upm_package,
            )

            um_tool = by_id.get("unity_mcp")
            eff_u_port = int(plan.port or (um_tool.port if um_tool and um_tool.port else 8080))
            notes: list[str] = []
            ok_a, a_msg = enable_unity_mcp_auto_start(port=eff_u_port, lang=lang)
            if a_msg:
                notes.append(a_msg)

            # Ensure mcp-for-unity server is actually running without killing a live bridge
            owner_pid, _owner_name = find_port_owner(eff_u_port)
            if not owner_pid and um_tool is not None:
                um_tool.enabled = True
                note_srv = enforce_tool_runtime_state(
                    um_tool,
                    projects_map,
                    allow_stop=False,
                    allow_start=True,
                    restart_if_running=False,
                    lang=lang,
                )
                if note_srv:
                    notes.append(note_srv.strip(" ()"))
                wait_for_started_ports([eff_u_port], timeout=3.0)

            live_map = scan_live_process_locations(lang=lang)
            if live_map.get("unity_open") != "1":
                msg = (
                    f"Unity Auto-Start (:{eff_u_port}) ve MCP sunucusu hazır; Unity Editör şu an kapalı, açtığınızda otomatik bağlanacaktır."
                    if is_tr
                    else f"Unity Auto-Start (:{eff_u_port}) and MCP server are ready; Unity Editor is currently closed and will auto-connect on launch."
                )
                return ok_a, msg, "\n".join(notes + [msg])

            # Ensure the open Unity project actually has com.coplaydev.unity-mcp installed
            open_proj = str(live_map.get("unity_project_path") or "").strip()
            if open_proj and pathlib.Path(open_proj).is_dir():
                has_upm, _upm_det = inspect_unity_project_mcp(open_proj)
                if not has_upm:
                    ok_upm, upm_msg = install_unity_mcp_upm_package(open_proj, lang=lang)
                    notes.append(upm_msg)
                    if not ok_upm:
                        return False, upm_msg, "\n".join(notes)

            # Wait up to 34s to cover Unity WebSocketTransportClient's 30s ReconnectTailInterval
            inst_ok, insts, inst_err = wait_for_unity_mcp_session(eff_u_port, timeout=34.0, poll_interval=1.2)
            if inst_ok and insts:
                projs = ", ".join(str(x.get("project") or x.get("hash") or "Unity") for x in insts[:3])
                msg = (
                    f"Unity MCP bağlandı ({len(insts)} oturum: {projs})."
                    if is_tr
                    else f"Unity MCP connected ({len(insts)} session: {projs})."
                )
                return True, msg, "\n".join(notes + [msg])

            fail_msg = (
                f"Auto-Start (:{eff_u_port}) kaydedildi ve 34 sn beklendi ancak açık Unity oturumu bağlanmadı. "
                "Unity, Auto-Start açılmadan önce başlatılmış veya oturum manuel kapatılmış olabilir: "
                "Unity'de bir kez Window -> MCP for Unity -> Connect tıklayın veya Unity'yi yeniden başlatın (sonraki açılışlarda otomatik bağlanır)."
                if is_tr
                else f"Auto-Start (:{eff_u_port}) was saved and waited 34s, but the open Unity Editor did not connect. "
                "Unity may have launched before Auto-Start was enabled or its session was manually stopped: "
                "click Window -> MCP for Unity -> Connect once or restart Unity (future launches connect automatically)."
            )
            if inst_err:
                notes.append(inst_err)
            return False, fail_msg, "\n".join(notes + [fail_msg])

        if plan.action_id == "install_blender_addon":
            from .environment import install_and_enable_blender_addon

            ok_b, b_msg = install_and_enable_blender_addon(lang=lang)
            return ok_b, b_msg, b_msg

        if plan.action_id == "free_gpu_vram":
            ok_v, v_msg = free_trellis_vram(lang=lang)
            return ok_v, v_msg, v_msg

        return False, ("Desteklenmeyen onarım eylemi." if is_tr else "Unsupported heal action."), plan.action_id
    except Exception as exc:
        msg = f"Oto-Onarım hatası: {exc}" if is_tr else f"Auto-Heal error: {exc}"
        return False, msg, repr(exc)
