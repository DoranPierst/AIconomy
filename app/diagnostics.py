"""End-to-end live MCP connection diagnostics (HTTP JSON-RPC, Blender socket, stdio handshake; EN & TR)."""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import threading
import time
import tomllib
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

import psutil

from .catalog import AI_CLIENTS, BLENDER_SKILLS_94, ToolSpec
from .host_apps import NO_WINDOW, without_pyinstaller_dll_dir
from .mcp_bridge import _prepare_windows_batch_invocation, _unwrap_node_batch
from .mcp_config import (
    AGY_CAVEMAN_PLUGIN_DIR,
    AGY_SCOPED_MCP_PLUGIN_DIR,
    CAVEMAN_RULE_BEGIN_TAG,
    build_effective_stdio_spec,
    discover_custom_skill_pack_items,
    has_skill_tool_always_on_rule,
    is_tool_credential_ready,
)
from .oauth import get_oauth_spec, supports_oauth
from .processes import (
    UNITY_RECONNECT_GRACE_SECONDS,
    get_unity_mcp_server_age_seconds,
    is_unity_editor_running,
    probe_unity_mcp_instances,
    wait_for_unity_mcp_session,
)
from .security import build_isolated_child_env, resolve_executable_no_cwd
from .storage import WindowsDpapiVault
from .tokens import estimate_tokens_from_tools_payload
from .updater import get_current_app_version


def _terminate_proc_tree(proc: subprocess.Popen[Any], wait_timeout: float = 1.2) -> None:
    """Terminate a spawned subprocess AND all recursive child processes (prevents orphaned node.exe/uvx.exe on Windows)."""
    children: list[psutil.Process] = []
    try:
        parent = psutil.Process(proc.pid)
        children = parent.children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        children = []

    for ch in children:
        try:
            ch.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    try:
        proc.terminate()
    except Exception:
        pass

    try:
        proc.wait(timeout=wait_timeout)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass

    if children:
        _gone, alive = psutil.wait_procs(children, timeout=0.8)
        for ch in alive:
            try:
                ch.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass


def _is_custom_skill_tool(tool: ToolSpec) -> bool:
    return bool(
        tool.id not in ("blender_skills", "caveman")
        and not tool.mcp_server_key
        and (tool.kind in ("skill_pack", "rule") or (tool.install_cmd or "").strip().startswith("git clone "))
    )


def _has_skill_mirror_in_root(skills_root: pathlib.Path, tool_id: str) -> bool:
    if not skills_root.is_dir():
        return False
    if (skills_root / tool_id / "SKILL.md").is_file() or (skills_root / tool_id).is_dir():
        return True
    return any(c.is_dir() and c.name.startswith(f"{tool_id}__") for c in skills_root.iterdir())


def _has_agy_skill_mirror_on_disk(home: pathlib.Path, tool_id: str) -> bool:
    return _has_skill_mirror_in_root(home / ".gemini" / "config" / "skills", tool_id)


def _verify_unity_mcp_session_e2e(
    port: int,
    ms: int,
    cfg_note: str,
    raw_prefix: str,
    lang: str = "en",
) -> tuple[bool, int, str, str] | None:
    """Verify live Unity Editor WebSocket session on `mcp-for-unity`, honoring the 30s reconnect backoff window."""
    is_tr = lang == "tr"
    inst_ok, insts, _inst_err = probe_unity_mcp_instances(port, timeout=1.5)
    if not inst_ok:
        return None
    if not insts:
        srv_age = get_unity_mcp_server_age_seconds(port)
        if srv_age is not None:
            if not is_unity_editor_running():
                lbl = (
                    f"Sunucu açık ({ms}ms), Unity Editör kapalı (0 oturum){cfg_note}"
                    if is_tr
                    else f"Server running ({ms}ms), Unity Editor closed (0 sessions){cfg_note}"
                )
                det = (
                    f"GET http://127.0.0.1:{port}/api/instances -> 0 bağlı Unity oturumu (Unity Editör kapalı).\n"
                    "Unity açıldığında Auto-Start ile otomatik bağlanacaktır."
                    if is_tr
                    else f"GET http://127.0.0.1:{port}/api/instances -> 0 connected Unity sessions (Unity Editor is closed).\n"
                    "Unity will connect automatically on launch via Auto-Start."
                )
                return False, ms, lbl, det
            wait_s = (
                min(34.0, max(8.0, UNITY_RECONNECT_GRACE_SECONDS - srv_age))
                if srv_age < UNITY_RECONNECT_GRACE_SECONDS
                else 2.0
            )
            inst_ok, insts, _inst_err = wait_for_unity_mcp_session(port, timeout=wait_s, poll_interval=1.2)
            if not inst_ok:
                return None
    if not insts:
        lbl = (
            f"Sunucu açık ({ms}ms), Unity bağlı değil (0 oturum){cfg_note}"
            if is_tr
            else f"Server running ({ms}ms), Unity not connected (0 sessions){cfg_note}"
        )
        det = (
            f"GET http://127.0.0.1:{port}/api/instances -> 0 bağlı Unity oturumu.\n"
            "Unity'de Window -> MCP for Unity -> Start/Connect tıklayın (kalıcı için Advanced -> Auto-Start on Load)."
            if is_tr
            else f"GET http://127.0.0.1:{port}/api/instances -> 0 connected Unity sessions.\n"
            "In Unity open Window -> MCP for Unity -> Start/Connect (enable Advanced -> Auto-Start on Load)."
        )
        return False, ms, lbl, det
    projs = ", ".join(str(x.get("project") or x.get("hash") or "Unity") for x in insts[:3])
    lbl = (
        f"Unity MCP OK ({len(insts)} oturum: {projs}, {ms}ms){cfg_note}"
        if is_tr
        else f"Unity MCP OK ({len(insts)} session: {projs}, {ms}ms){cfg_note}"
    )
    return True, ms, lbl, f"{raw_prefix}\ninstances={insts}"


def test_tool_connection_e2e(
    tool: ToolSpec,
    vault: WindowsDpapiVault,
    projects_map: dict[str, str],
    active_skills_count: int = 0,
    lang: str = "en",
    home_dir: pathlib.Path | None = None,
) -> tuple[bool, int, str, str]:
    """Run an end-to-end connection probe even when AI IDEs are closed.

    Returns (ok, latency_ms, short_summary, technical_detail).
    """
    is_tr = lang == "tr"
    home = home_dir or pathlib.Path.home()
    t0 = time.perf_counter()
    cfg_note = ""
    if tool.mcp_server_key:
        eff_scope = (tool.project_scope or "GLOBAL") if getattr(tool, "scope_selectable", True) else "GLOBAL"
        lookup_keys = [tool.mcp_server_key]
        if tool.id == "unity_mcp":
            for alt_k in ("unityMCP", "unity-mcp"):
                if alt_k not in lookup_keys:
                    lookup_keys.append(alt_k)
        ok_clients: list[str] = []
        miss_clients: list[str] = []
        for c_code, _c_name in AI_CLIENTS:
            if not tool.clients.get(c_code, False):
                continue
            try:
                p_ok, _p_msg, active_srv, _dis_k, c_path = inspect_client_config_file(
                    c_code, projects_map=projects_map, lang=lang, target_project_scope=eff_scope
                )
                if not c_path.is_file() and not active_srv:
                    continue
                if p_ok and any(k in active_srv for k in lookup_keys):
                    ok_clients.append(c_code)
                elif tool.enabled:
                    miss_clients.append(c_code)
            except Exception:
                pass
        note_parts: list[str] = []
        if ok_clients:
            note_parts.append(f"{', '.join(ok_clients)} config OK")
        if miss_clients:
            miss_lbl = "config eksik" if is_tr else "config missing"
            note_parts.append(f"{', '.join(miss_clients)} {miss_lbl}")
        if note_parts:
            cfg_note = " | " + " · ".join(note_parts)

    if not tool.enabled:
        return (
            False,
            -1,
            "Devre dışı (atlandı)" if is_tr else "Disabled (skipped)",
            "Araç kapalı; önce etkinleştirin." if is_tr else "Tool is disabled; enable it first.",
        )

    app_ver = get_current_app_version()

    if tool.id in ("serena", "unity_mcp") and tool.port:
        port = int(tool.port)
        url = f"http://127.0.0.1:{port}/mcp"
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "aiconomy-diagnostics", "version": app_ver},
                },
            }
        ).encode("utf-8")
        import http.client

        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.5)
            conn.request(
                "POST",
                "/mcp",
                body=payload,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "Connection": "close",
                },
            )
            resp = conn.getresponse()
            body = resp.read(2048).decode("utf-8", errors="replace")
            ms = max(1, int((time.perf_counter() - t0) * 1000))
            if resp.status in (400, 405, 406):
                lbl = f"HTTP sunucu aktif ({ms}ms, HTTP {resp.status}){cfg_note}" if is_tr else f"HTTP server reachable ({ms}ms, HTTP {resp.status}){cfg_note}"
                return True, ms, lbl, f"{url}: {body[:512]}"
            if resp.status >= 400:
                return False, -1, f"HTTP {resp.status}", body[:512]
            if "result" in body or "serverInfo" in body or resp.status == 200:
                if tool.id == "unity_mcp":
                    u_res = _verify_unity_mcp_session_e2e(
                        port, ms, cfg_note, f"POST {url} -> HTTP {resp.status}", lang=lang
                    )
                    if u_res is not None:
                        return u_res
                return True, ms, f"MCP Initialize OK ({ms}ms){cfg_note}", f"POST {url} -> HTTP {resp.status}\n{body[:400]}"
            return False, ms, f"HTTP {resp.status}", body[:400]
        except Exception as exc:
            lbl = f"Bağlantı yok (:{port})" if is_tr else f"No connection (:{port})"
            return False, -1, lbl, f"{url}: {exc}"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    if tool.id == "blender_mcp":
        port = int(tool.port or 9876)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.5) as s:
                s.settimeout(2.5)
                s.sendall(b'{"type":"get_scene_info","params":{}}')
                resp = s.recv(4096).decode("utf-8", errors="replace")
                ms = max(1, int((time.perf_counter() - t0) * 1000))
                if "result" in resp or "status" in resp or "name" in resp:
                    mcp_cmd = (tool.mcp_command or "uvx").strip()
                    if mcp_cmd and not resolve_executable_no_cwd(mcp_cmd):
                        lbl = (
                            f"Blender soketi OK ama '{mcp_cmd}' bulunamadı{cfg_note}"
                            if is_tr
                            else f"Blender socket OK, but '{mcp_cmd}' not found{cfg_note}"
                        )
                        det = (
                            f"127.0.0.1:{port} yanıt verdi ancak AI istemcilerinin Blender MCP'yi başlatması için '{mcp_cmd}' PATH'te yok."
                            if is_tr
                            else f"127.0.0.1:{port} responded, but '{mcp_cmd}' is missing from PATH so AI clients cannot spawn Blender MCP."
                        )
                        return False, ms, lbl, det
                    lbl = f"Blender sahne yanıtı OK ({ms}ms){cfg_note}" if is_tr else f"Blender scene response OK ({ms}ms){cfg_note}"
                    return True, ms, lbl, resp[:400]
                return False, ms, ("Boş soket yanıtı" if is_tr else "Empty socket response"), resp[:300]
        except Exception as exc:
            lbl = f"Blender :{port} bağlanamadı" if is_tr else f"Blender :{port} unreachable"
            return False, -1, lbl, str(exc)

    if tool.id == "trellis":
        port = int(tool.port or 8790)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                ms = max(1, int((time.perf_counter() - t0) * 1000))
                lbl = f"TRELLIS GPU sunucusu açık ({ms}ms)" if is_tr else f"TRELLIS GPU server running ({ms}ms)"
                return True, ms, lbl, f"127.0.0.1:{port} TCP OK"
        except OSError:
            cli_exe = pathlib.Path(tool.param_value) / "runtime" / "trellis-cli.exe"
            if cli_exe.is_file():
                ms = max(1, int((time.perf_counter() - t0) * 1000))
                lbl = f"CLI hazır, sunucu uykuda ({ms}ms)" if is_tr else f"CLI ready, server standby ({ms}ms)"
                return True, ms, lbl, str(cli_exe)
            return False, -1, ("TRELLIS kurulumu bulunamadı" if is_tr else "TRELLIS install not found"), str(cli_exe)

    if tool.mcp_command or getattr(tool, "auth_mode", "key") == "oauth":
        if not is_tool_credential_ready(tool, vault):
            lbl = f"Kimlik doğrulama eksik ({tool.vault_key_name or 'OAuth'})" if is_tr else f"Missing credential ({tool.vault_key_name or 'OAuth'})"
            det = "Ayarlar > API Anahtarları veya OAuth girişi yapın." if is_tr else "Configure in Settings > API Keys or sign in via OAuth."
            return False, -1, lbl, det

        spec = build_effective_stdio_spec(tool, vault, wrap_windows_npx=False)
        if spec is None:
            return False, -1, ("Yapılandırma eksik" if is_tr else "Configuration missing"), tool.name
        raw_bin, eff_args, eff_env = spec
        cmd_bin = resolve_executable_no_cwd(f"{raw_bin}.cmd") or resolve_executable_no_cwd(raw_bin)
        if not cmd_bin:
            lbl = f"Komut bulunamadı: {raw_bin}" if is_tr else f"Command not found: {raw_bin}"
            return False, -1, lbl, f"'{raw_bin}' is not on PATH."
        env = build_isolated_child_env(eff_env, allowed_secret_key=tool.vault_key_name)

        ok_s, ms_s, lbl_s, det_s = _run_stdio_handshake(cmd_bin, eff_args, env, t0, cfg_note, app_ver, lang=lang)
        if not ok_s and tool.id == "blockbench_mcp" and any(
            tok in det_s.lower() for tok in ("39742", "cannot reach blockbench", "401", "unauthorized")
        ):
            from .environment import find_blockbench_mcp_plugin_js

            plugin_js = find_blockbench_mcp_plugin_js(home_dir=home)
            hint = (
                f"\nBlockbench eklentisini yükleyin: File -> Plugins -> Load Plugin from File -> {plugin_js} "
                "(Tools -> MCP Server Status / Token'dan BBMCP_TOKEN kopyalayın)."
                if is_tr
                else f"\nLoad the Blockbench plugin: File -> Plugins -> Load Plugin from File -> {plugin_js} "
                "(copy BBMCP_TOKEN from Tools -> MCP Server Status / Token)."
            ) if plugin_js else (
                "\nBlockbench'te blockbench_mcp.js eklentisinin açık ve BBMCP_TOKEN'ın eşleştiğini doğrulayın."
                if is_tr
                else "\nVerify the blockbench_mcp.js plugin is loaded in Blockbench and BBMCP_TOKEN matches."
            )
            det_s = f"{det_s}{hint}"
        return ok_s, ms_s, lbl_s, det_s

    if tool.id == "blender_skills":
        plugin_dir = home / ".gemini" / "config" / "plugins" / "blender-skills"
        ok = (plugin_dir / "skills").is_dir() or (plugin_dir / "skills_disabled").is_dir()
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        tot_bs = len(BLENDER_SKILLS_94)
        lbl = (
            f"{active_skills_count}/{tot_bs} skill hazır" if ok else "Kurulu değil"
        ) if is_tr else (
            f"{active_skills_count}/{tot_bs} skills ready" if ok else "Not installed"
        )
        return ok, ms, lbl, str(plugin_dir)

    if tool.id == "caveman":
        is_proj = tool.project_scope != "GLOBAL" and bool(projects_map) and tool.project_scope in projects_map
        disabled_md = home / ".agents" / "skills_disabled" / "caveman" / "SKILL.md"
        if is_proj:
            p_base = pathlib.Path(projects_map[tool.project_scope])
            skill_md = p_base / ".agents" / "skills" / "caveman" / "SKILL.md"
            agy_md = p_base / ".agent" / "skills" / "caveman" / "SKILL.md"
            agy_rule = p_base / ".agents" / "plugins" / AGY_CAVEMAN_PLUGIN_DIR / "rules" / "AGENTS.md"
        else:
            skill_md = home / ".agents" / "skills" / "caveman" / "SKILL.md"
            agy_md = home / ".gemini" / "config" / "skills" / "caveman" / "SKILL.md"
            agy_rule = home / ".gemini" / "config" / "plugins" / AGY_CAVEMAN_PLUGIN_DIR / "rules" / "AGENTS.md"
        want_agy = bool(tool.clients.get("AGY", False))
        want_agents = bool(tool.clients.get("CDX", False) or tool.clients.get("CLD", False) or tool.clients.get("CUR", False))
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        # When global Agents (~/.agents/skills/caveman/SKILL.md) is active, Antigravity natively loads it without a 2x agy_md copy
        agy_skill_ok = agy_md.is_file() or (not is_proj and want_agents and skill_md.is_file())
        expect_agy_rule = is_proj or (home / ".gemini" / "config").is_dir() or (home / ".gemini" / "antigravity").is_dir()
        agy_rule_ok = (not expect_agy_rule) or (
            agy_rule.is_file()
            and CAVEMAN_RULE_BEGIN_TAG in agy_rule.read_text(encoding="utf-8", errors="ignore")
        )
        if want_agy and not (agy_skill_ok and agy_rule_ok):
            lbl = "AGY skill senkronu eksik" if is_tr else "AGY skill mirror missing"
            det_target = agy_rule if (agy_skill_ok and not agy_rule_ok) else agy_md
            return False, ms, lbl, f"{skill_md} -> {det_target}"
        if want_agents and not skill_md.is_file():
            lbl = "SKILL.md eksik" if is_tr else "SKILL.md missing"
            return False, ms, lbl, str(skill_md)
        if not want_agy and not want_agents:
            has_dis = disabled_md.is_file() or skill_md.is_file()
            lbl = (
                ("Hiçbir istemci seçili değil (diskte hazır)" if has_dis else "SKILL.md eksik")
                if is_tr
                else ("No clients selected (ready on disk)" if has_dis else "SKILL.md missing")
            )
            return has_dis, (ms if has_dis else -1), lbl, str(disabled_md if disabled_md.is_file() else skill_md)
        ok = (want_agy and agy_skill_ok and agy_rule_ok) or (want_agents and skill_md.is_file())
        lbl = ("SKILL.md doğrulandı" if ok else "SKILL.md eksik") if is_tr else ("SKILL.md verified" if ok else "SKILL.md missing")
        parts = [
            p
            for p, cond in (
                (str(skill_md), skill_md.is_file()),
                (f"AGY: {agy_md}", agy_md.is_file()),
                (f"AGY Rule: {agy_rule}", agy_rule.is_file()),
            )
            if cond
        ]
        return ok, ms, lbl, " | ".join(parts) or str(skill_md)

    if tool.id == "unity_pipeline":
        target_proj = projects_map.get(tool.project_scope, tool.param_value)
        manifest = pathlib.Path(target_proj) / "Packages" / "manifest.json"
        ok = manifest.is_file() and "com.unity.pipeline" in manifest.read_text(encoding="utf-8", errors="ignore")
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        lbl = ("Paket doğrulandı" if ok else "Paket eksik") if is_tr else ("Package verified" if ok else "Package missing")
        return ok, ms, lbl, str(manifest)

    if _is_custom_skill_tool(tool):
        is_proj = (
            getattr(tool, "scope_selectable", True)
            and tool.project_scope != "GLOBAL"
            and bool(projects_map)
            and tool.project_scope in projects_map
        )
        want_agy = bool(tool.clients.get("AGY", False))
        want_agents = bool(tool.clients.get("CDX", False) or tool.clients.get("CLD", False) or tool.clients.get("CUR", False))
        raw_dis_sub = getattr(tool, "disabled_subskills", None) or []
        dis_sub_set = {str(s).strip() for s in raw_dis_sub if str(s).strip()}
        base_act_dir = home / ".agents" / "skills" / tool.id
        base_dis_dir = home / ".agents" / "skills_disabled" / tool.id
        all_subskills_off = False
        if dis_sub_set and (base_act_dir.is_dir() or base_dis_dir.is_dir()):
            disc_items = discover_custom_skill_pack_items(tool.id, agents_root=home / ".agents")
            if disc_items and all(it["id"] in dis_sub_set for it in disc_items):
                all_subskills_off = True

        if is_proj:
            p_base = pathlib.Path(projects_map[tool.project_scope])
            has_agy = _has_skill_mirror_in_root(p_base / ".agent" / "skills", tool.id)
            has_agents = _has_skill_mirror_in_root(p_base / ".agents" / "skills", tool.id)
            agy_rule_exists, agy_rule_path = has_skill_tool_always_on_rule(
                tool.id, "AGY", home=home, is_proj=True, proj_root=p_base
            )
            agy_rule_ok = agy_rule_exists
            act_dir = p_base / ".agents" / "skills" / tool.id
            agy_ref = p_base / ".agent" / "skills" / tool.id
        else:
            act_dir = base_act_dir
            has_direct_agy = _has_agy_skill_mirror_on_disk(home, tool.id)
            has_agents = _has_skill_mirror_in_root(home / ".agents" / "skills", tool.id)
            is_single_root = (base_act_dir / "SKILL.md").is_file() or (base_dis_dir / "SKILL.md").is_file()
            agents_covers_agy = bool(want_agents and has_agents and (bool(dis_sub_set) or is_single_root))
            has_agy = has_direct_agy or agents_covers_agy
            expect_agy_rule = (home / ".gemini" / "config").is_dir() or (home / ".gemini" / "antigravity").is_dir()
            agy_rule_exists, agy_rule_path = has_skill_tool_always_on_rule(tool.id, "AGY", home=home)
            agy_rule_ok = (not expect_agy_rule) or agy_rule_exists
            agy_ref = home / ".gemini" / "config" / "skills" / tool.id
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        if all_subskills_off and not has_agy and not has_agents and not agy_rule_exists:
            lbl = "0 aktif alt skill (tümü kapalı)" if is_tr else "0 active sub-skills (all disabled)"
            return True, ms, lbl, str(base_dis_dir)
        if not want_agy and not want_agents:
            has_repo = base_act_dir.is_dir() or base_dis_dir.is_dir()
            lbl = (
                ("Hiçbir istemci seçili değil (diskte hazır)" if has_repo else "Skill kurulu değil")
                if is_tr
                else ("No clients selected (ready on disk)" if has_repo else "Skill not installed")
            )
            return has_repo, (ms if has_repo else -1), lbl, str(base_dis_dir if base_dis_dir.is_dir() else base_act_dir)
        if want_agy and (not has_agy or not agy_rule_ok):
            lbl = "AGY skill senkronu eksik" if is_tr else "AGY skill mirror missing"
            det_ref = agy_rule_path if (has_agy and not agy_rule_ok) else agy_ref
            return False, -1, lbl, str(det_ref)
        if want_agents and not has_agents:
            lbl = "Skill dizini eksik" if is_tr else "Skill directory missing"
            return False, -1, lbl, str(act_dir)
        ok = (want_agy and has_agy and agy_rule_ok) or (want_agents and has_agents)
        lbl = ("Skill doğrulandı" if ok else "Skill kurulu değil") if is_tr else ("Skill verified" if ok else "Skill not installed")
        return (ok, ms if ok else -1, lbl, str(act_dir if act_dir.exists() else agy_ref))

    return True, 1, ("Hazır" if is_tr else "Ready"), tool.summary


def _node_entry_exists(pkg_dir: pathlib.Path, rel_path: str) -> bool:
    """Verify whether a declared Node `bin`/`main` target exists (handling optional `.js`/`.cjs`/`.mjs` or directory `index.js`)."""
    clean_rel = rel_path.strip()
    if not clean_rel:
        return True
    cand = pkg_dir / clean_rel
    if cand.is_file():
        return True
    for ext in (".js", ".cjs", ".mjs"):
        if cand.with_name(cand.name + ext).is_file():
            return True
    if cand.is_dir() and any((cand / f"index{ext}").is_file() for ext in (".js", ".cjs", ".mjs")):
        return True
    return False


def _is_npm_package_dir_corrupt(pkg_dir: pathlib.Path) -> bool:
    """Return True if an installed npm package directory lacks `package.json` or any declared `bin`/`main` target."""
    pkg_json_file = pkg_dir / "package.json"
    if not pkg_json_file.is_file():
        return True
    try:
        pkg_doc = json.loads(pkg_json_file.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return True
    if not isinstance(pkg_doc, dict):
        return True
    entry_rels: list[str] = []
    bin_field = pkg_doc.get("bin")
    if isinstance(bin_field, str) and bin_field.strip():
        entry_rels.append(bin_field.strip())
    elif isinstance(bin_field, dict):
        entry_rels.extend(str(v).strip() for v in bin_field.values() if isinstance(v, str) and str(v).strip())
    elif isinstance(pkg_doc.get("main"), str) and str(pkg_doc["main"]).strip():
        entry_rels.append(str(pkg_doc["main"]).strip())
    for rel in entry_rels:
        if not _node_entry_exists(pkg_dir, rel):
            return True
    return False


def _is_npx_cache_entry_corrupt(cache_dir: pathlib.Path) -> bool:
    """Return True if an `_npx/<hash>` directory lacks `package.json` or any declared dependency `bin`/`main` target."""
    root_pkg_file = cache_dir / "package.json"
    if not root_pkg_file.is_file():
        return True
    try:
        root_doc = json.loads(root_pkg_file.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return True
    if not isinstance(root_doc, dict):
        return True
    deps = root_doc.get("dependencies")
    if not isinstance(deps, dict) or not deps:
        return False
    for dep_name in deps:
        dep_str = str(dep_name or "").strip()
        if not dep_str:
            continue
        pkg_dir = cache_dir / "node_modules" / pathlib.Path(*dep_str.split("/"))
        if _is_npm_package_dir_corrupt(pkg_dir):
            return True
    return False


def inspect_stdio_package_integrity(
    tool: ToolSpec,
    *,
    appdata_dir: pathlib.Path | None = None,
    npx_roots: list[pathlib.Path] | None = None,
    lang: str = "en",
) -> tuple[bool, str]:
    """Zero-subprocess (`<1ms`) disk integrity check for cached/installed `npx`, `npm`, and `uv` stdio packages."""
    from .plugins import _default_npx_cache_roots, _extract_npm_package_name, _extract_pypi_package_name

    is_tr = lang == "tr"
    roaming = appdata_dir or pathlib.Path(os.environ.get("APPDATA") or (pathlib.Path.home() / "AppData" / "Roaming"))

    npm_pkg = _extract_npm_package_name(tool)
    if npm_pkg:
        pkg_subpath = pathlib.Path(*npm_pkg.split("/"))
        global_pkg_dir = roaming / "npm" / "node_modules" / pkg_subpath
        if global_pkg_dir.is_dir() and _is_npm_package_dir_corrupt(global_pkg_dir):
            msg = (
                f"Cannot find module: bozuk global npm paketi ({global_pkg_dir})"
                if is_tr
                else f"Cannot find module: corrupt global npm package ({global_pkg_dir})"
            )
            return False, msg

        roots = npx_roots if npx_roots is not None else _default_npx_cache_roots(appdata_dir=appdata_dir)
        matching_npx: list[pathlib.Path] = []
        for root in roots:
            if not root.is_dir():
                continue
            with contextlib.suppress(OSError):
                for child in root.iterdir():
                    if not child.is_dir():
                        continue
                    matched = (child / "node_modules" / pkg_subpath).exists()
                    if not matched and (child / "package.json").is_file():
                        with contextlib.suppress(Exception):
                            doc = json.loads((child / "package.json").read_text(encoding="utf-8", errors="replace"))
                            deps = doc.get("dependencies") if isinstance(doc, dict) else None
                            if isinstance(deps, dict) and npm_pkg in deps:
                                matched = True
                    if matched:
                        matching_npx.append(child)
        if matching_npx and all(_is_npx_cache_entry_corrupt(c) for c in matching_npx):
            msg = (
                f"Cannot find module: bozuk npx önbelleği ({matching_npx[0]})"
                if is_tr
                else f"Cannot find module: corrupt npx cache ({matching_npx[0]})"
            )
            return False, msg
        return True, ""

    pypi_pkg = _extract_pypi_package_name(tool)
    if pypi_pkg:
        uv_tools_root = roaming / "uv" / "tools"
        norm_pkg = re.sub(r"[-_.]+", "-", pypi_pkg).lower()
        for cand_name in dict.fromkeys((pypi_pkg, norm_pkg)):
            t_dir = uv_tools_root / cand_name
            if not t_dir.is_dir():
                continue
            py_bin = (t_dir / "Scripts" / "python.exe") if os.name == "nt" else (t_dir / "bin" / "python")
            site_pkgs = (
                (t_dir / "Lib" / "site-packages")
                if os.name == "nt"
                else next(t_dir.glob("lib/python*/site-packages"), t_dir / "Lib" / "site-packages")
            )
            has_meta = site_pkgs.is_dir() and any(site_pkgs.glob("*.dist-info/METADATA"))
            if not py_bin.is_file() or not has_meta:
                msg = (
                    f"Bozuk uv araç ortamı ({t_dir})"
                    if is_tr
                    else f"Corrupt uv tool environment ({t_dir})"
                )
                return False, msg
        return True, ""

    return True, ""


def _prune_corrupt_npx_cache_dirs(
    npx_roots: list[pathlib.Path] | None = None,
    *,
    min_age_s: float = 3.0,
) -> int:
    """Remove half-extracted `_npx/<hash>` directories missing `package.json` or `bin`/`main` entrypoints."""
    from .storage import rmtree_robust

    if npx_roots is None:
        local_app = pathlib.Path(os.environ.get("LOCALAPPDATA") or (pathlib.Path.home() / "AppData" / "Local"))
        npx_roots = [local_app / "npm-cache" / "_npx", pathlib.Path.home() / ".npm" / "_npx"]
    removed = 0
    now_ts = time.time()
    for root in npx_roots:
        if not root.is_dir():
            continue
        with contextlib.suppress(OSError):
            for child in root.iterdir():
                if not child.is_dir():
                    continue
                try:
                    mtime = child.stat().st_mtime
                except OSError:
                    continue
                if min_age_s > 0 and (now_ts - mtime) < min_age_s:
                    continue
                if not _is_npx_cache_entry_corrupt(child):
                    continue
                with contextlib.suppress(OSError):
                    rmtree_robust(child)
                if not child.exists():
                    removed += 1
    return removed


def _try_clean_corrupt_npx_cache(err_text: str) -> bool:
    """If stderr reports a missing module/file/package.json inside `_npx/<hash>`, delete that broken cache dir."""
    from .storage import rmtree_robust

    if not err_text or "_npx" not in err_text.lower():
        return False
    low = err_text.lower()
    corruption_cues = (
        "cannot find module",
        "module_not_found",
        "err_module_not_found",
        "enoent",
        "package.json",
        "unexpected end of json input",
        "eexist",
    )
    if not any(cue in low for cue in corruption_cues):
        return False
    m = re.search(r"((?:[A-Za-z]:|/|\.)[^'\"\r\n]*?[\\/]_npx[\\/][0-9a-fA-F]+)", err_text)
    if not m:
        return False
    broken_dir = pathlib.Path(m.group(1))
    npx_parent = broken_dir.parent
    if npx_parent.name.lower() != "_npx" or not broken_dir.is_dir():
        return False
    try:
        rmtree_robust(broken_dir)
        return not broken_dir.exists()
    except OSError:
        return False


def _try_clean_corrupt_dart_mcp_cache(exe_bin: str, args: list[str], err_text: str) -> bool:
    """Detect and purge a corrupt Windows `dart mcp-server` app-bundle cache so the next run rebuilds cleanly."""
    from .storage import rmtree_robust

    if os.name != "nt":
        return False
    if "dart" not in pathlib.Path(exe_bin).stem.lower() or "mcp-server" not in args:
        return False
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app:
        return False
    bundle_dir = pathlib.Path(local_app) / "Dart" / "install" / "app-bundles" / "dart_mcp_server"
    if not bundle_dir.is_dir():
        return False
    low = (err_text or "").lower()
    dart_cache_cues = (
        "app-bundles",
        "dart_mcp_server",
        "snapshot",
        "kernel",
        "pub",
        "cache",
        "cannot find",
        "file system exception",
        "pathnotfoundexception",
    )
    if low and not any(cue in low for cue in dart_cache_cues):
        return False
    try:
        rmtree_robust(bundle_dir)
        return not bundle_dir.exists()
    except OSError:
        return False


def _run_stdio_handshake(
    cmd_bin: str,
    args: list[str],
    env: dict[str, str],
    t0: float,
    cfg_note: str,
    app_ver: str = "1.0.0",
    lang: str = "en",
    _retry_npx: bool = True,
) -> tuple[bool, int, str, str]:
    """Send a JSON-RPC initialize message over stdio and read the response with non-blocking stderr drain."""
    is_tr = lang == "tr"
    init_msg = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "aiconomy-diagnostics", "version": app_ver},
                },
            }
        )
        + "\n"
    )
    run_env = dict(env)
    exe_bin, eff_args = _unwrap_node_batch(cmd_bin, list(args))
    cmd_low = f"{cmd_bin} {exe_bin} {' '.join(eff_args[:2])}".lower()
    is_npx_runner = "npx" in cmd_low
    is_dart_mcp = "dart" in pathlib.Path(exe_bin).stem.lower() and "mcp-server" in eff_args
    is_pkg_runner = is_npx_runner or "uvx" in cmd_low or is_dart_mcp
    if is_npx_runner and _retry_npx:
        _prune_corrupt_npx_cache_dirs()
    timeout_s = 30.0 if is_pkg_runner else 10.0
    try:
        is_batch = os.name == "nt" and exe_bin.lower().endswith((".cmd", ".bat"))
        popen_cmd: str | list[str] = (
            _prepare_windows_batch_invocation(exe_bin, eff_args, run_env)
            if is_batch
            else [exe_bin, *eff_args]
        )
    except ValueError as exc:
        return False, -1, ("Geçersiz komut argümanı" if is_tr else "Invalid CLI argument"), str(exc)

    with without_pyinstaller_dll_dir():
        proc = subprocess.Popen(
            popen_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=run_env,
            creationflags=NO_WINDOW,
            close_fds=True,
        )
    out_lines: list[str] = []
    err_lines: list[str] = []

    def _reader() -> None:
        if proc.stdout:
            for line in proc.stdout:
                out_lines.append(line.strip())
                if '"result"' in line or '"serverInfo"' in line or ('"jsonrpc"' in line and '"error"' in line):
                    break

    def _err_reader() -> None:
        if proc.stderr:
            for line in proc.stderr:
                if len(err_lines) < 30:
                    err_lines.append(line.rstrip())

    rt = threading.Thread(target=_reader, daemon=True)
    et = threading.Thread(target=_err_reader, daemon=True)
    rt.start()
    et.start()
    retry_after_clean = False
    try:
        if proc.stdin:
            with contextlib.suppress(OSError):
                proc.stdin.write(init_msg)
                proc.stdin.flush()
        rt.join(timeout=timeout_s)
        elapsed_s = time.perf_counter() - t0
        ms = max(1, int(elapsed_s * 1000))
        joined = "\n".join(out_lines)
        if '"result"' in joined or '"serverInfo"' in joined:
            return True, ms, f"stdio MCP Handshake OK ({ms}ms){cfg_note}", joined[:400]
        rpc_err_msg = ""
        for raw_ln in out_lines:
            if '"error"' in raw_ln:
                try:
                    parsed_err = json.loads(raw_ln)
                    err_obj = parsed_err.get("error") if isinstance(parsed_err, dict) else None
                    if isinstance(err_obj, dict) and err_obj.get("message"):
                        rpc_err_msg = str(err_obj["message"]).strip()
                        break
                    if err_obj is not None:
                        rpc_err_msg = str(err_obj).strip()
                        break
                except Exception:
                    rpc_err_msg = raw_ln[:300]
                    break
        if rpc_err_msg:
            et.join(timeout=0.3)
            err_txt = "\n".join(err_lines)[:300].strip()
            lbl = (
                f"MCP hata yanıtı ({ms}ms)" if is_tr else f"MCP error response ({ms}ms)"
            )
            det = f"{rpc_err_msg}\n{err_txt}".strip() if err_txt and err_txt not in rpc_err_msg else rpc_err_msg
            return False, ms, lbl, det[:600]
        rc = proc.poll()
        if rc is None and not rt.is_alive():
            with contextlib.suppress(Exception):
                rc = proc.wait(timeout=0.35)
        et.join(timeout=0.3)
        err_txt = "\n".join(err_lines)[:400].strip()
        if _retry_npx and (
            _try_clean_corrupt_npx_cache(err_txt)
            or _try_clean_corrupt_dart_mcp_cache(exe_bin, eff_args, err_txt)
        ):
            retry_after_clean = True
        else:
            if rc is None:
                if rt.is_alive() or elapsed_s >= timeout_s * 0.9:
                    lbl = (
                        f"stdio el sıkışma zaman aşımı ({ms}ms)"
                        if is_tr
                        else f"stdio handshake timed out ({ms}ms)"
                    )
                    det = err_txt or (
                        f"Süreç başladı ancak {timeout_s:.0f} sn içinde MCP JSON-RPC yanıtı vermedi."
                        if is_tr
                        else f"Process started but returned no MCP JSON-RPC reply within {timeout_s:.0f}s."
                    )
                else:
                    lbl = (
                        f"stdio süreci yanıt vermeden kapandı ({ms}ms)"
                        if is_tr
                        else f"stdio process closed stdout without reply ({ms}ms)"
                    )
                    det = err_txt or joined or ("Süreç erken kapandı." if is_tr else "Process exited early.")
                return False, -1, lbl, det
            lbl = f"stdio çıkış kodu {rc}" if is_tr else f"stdio exit code {rc}"
            return False, -1, lbl, err_txt or joined or ("Süreç erken kapandı." if is_tr else "Process exited early.")
    finally:
        _terminate_proc_tree(proc, wait_timeout=1.5)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.close()

    if retry_after_clean:
        return _run_stdio_handshake(
            cmd_bin,
            args,
            env,
            time.perf_counter(),
            cfg_note,
            app_ver=app_ver,
            lang=lang,
            _retry_npx=False,
        )
    return False, -1, ("stdio hatası" if is_tr else "stdio error"), ""


def _extract_tools_from_jsonrpc_text(raw_body: str) -> list[dict] | None:
    """Parse either a direct JSON-RPC reply or SSE `data: {...}` lines to extract `result.tools`."""
    candidates: list[str] = []
    stripped = raw_body.strip()
    if stripped.startswith("{"):
        candidates.append(stripped)
    for line in raw_body.splitlines():
        ls = line.strip()
        if ls.startswith("data:"):
            payload = ls[5:].strip()
            if payload.startswith("{"):
                candidates.append(payload)
        elif ls.startswith("{"):
            candidates.append(ls)
    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                res = obj.get("result")
                if isinstance(res, dict) and isinstance(res.get("tools"), list):
                    return res["tools"]
        except Exception:
            continue
    return None


def measure_tool_schema_tokens(
    tool: ToolSpec,
    vault: WindowsDpapiVault,
) -> int | None:
    """Query live MCP `tools/list` (HTTP or stdio) and compute exact schema token footprint, or None if unreachable."""
    app_ver = get_current_app_version()

    # 1. Local HTTP Streamable MCP servers (Serena, Unity MCP)
    if tool.id in ("serena", "unity_mcp") and tool.port:
        url = f"http://127.0.0.1:{int(tool.port)}/mcp"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        init_payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "aiconomy-schema-meter", "version": app_ver},
                },
            }
        ).encode("utf-8")
        try:
            req1 = urllib.request.Request(url, data=init_payload, method="POST", headers=headers)
            session_id = ""
            with urllib.request.urlopen(req1, timeout=3.5) as r1:
                session_id = str(r1.headers.get("Mcp-Session-Id") or r1.headers.get("mcp-session-id") or "").strip()
                _ = r1.read(8192)
            req_headers = dict(headers)
            if session_id:
                req_headers["Mcp-Session-Id"] = session_id
            try:
                notif = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode("utf-8")
                with urllib.request.urlopen(
                    urllib.request.Request(url, data=notif, method="POST", headers=req_headers), timeout=2.0
                ):
                    pass
            except Exception:
                pass
            list_payload = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}).encode("utf-8")
            with urllib.request.urlopen(
                urllib.request.Request(url, data=list_payload, method="POST", headers=req_headers), timeout=4.5
            ) as r2:
                body2 = r2.read(524288).decode("utf-8", errors="replace")
            tools_arr = _extract_tools_from_jsonrpc_text(body2)
            if tools_arr is not None:
                return estimate_tokens_from_tools_payload(tools_arr)
        except Exception:
            return None
        return None

    # 2. Stdio MCP servers
    if not (tool.mcp_command or getattr(tool, "auth_mode", "key") == "oauth"):
        return None
    if not is_tool_credential_ready(tool, vault):
        return None
    spec = build_effective_stdio_spec(tool, vault, wrap_windows_npx=False)
    if spec is None:
        return None
    raw_bin, eff_args, eff_env = spec
    cmd_bin = resolve_executable_no_cwd(f"{raw_bin}.cmd") or resolve_executable_no_cwd(raw_bin)
    if not cmd_bin:
        return None
    env = build_isolated_child_env(eff_env, allowed_secret_key=tool.vault_key_name)

    try:
        with without_pyinstaller_dll_dir():
            proc = subprocess.Popen(
                [cmd_bin, *eff_args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=NO_WINDOW,
                close_fds=True,
            )
    except Exception:
        return None

    found_tools: list[dict] | None = None
    init_done = threading.Event()
    list_done = threading.Event()

    def _reader() -> None:
        nonlocal found_tools
        if not proc.stdout:
            return
        for raw_line in proc.stdout:
            ls = raw_line.strip()
            if not ls.startswith("{"):
                continue
            try:
                msg = json.loads(ls)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("id") == 1 and "result" in msg:
                init_done.set()
            elif msg.get("id") == 2 and isinstance(msg.get("result"), dict):
                t_arr = msg["result"].get("tools")
                if isinstance(t_arr, list):
                    found_tools = t_arr
                list_done.set()
                break

    rt = threading.Thread(target=_reader, daemon=True)
    rt.start()
    try:
        if proc.stdin:
            init_line = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "aiconomy-schema-meter", "version": app_ver},
                    },
                }
            )
            proc.stdin.write(init_line + "\n")
            proc.stdin.flush()
            if init_done.wait(timeout=5.5):
                proc.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
                proc.stdin.write('{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n')
                proc.stdin.flush()
                list_done.wait(timeout=5.5)
        if found_tools is not None:
            return estimate_tokens_from_tools_payload(found_tools)
    except Exception:
        return None
    finally:
        _terminate_proc_tree(proc, wait_timeout=1.2)
    return None


def inspect_client_config_file(
    client_code: str,
    projects_map: dict[str, str] | None = None,
    lang: str = "en",
    target_project_scope: str | None = None,
    home_dir: pathlib.Path | None = None,
) -> tuple[bool, str, dict[str, dict[str, Any]], set[str], pathlib.Path]:
    """Parse a real AI client's config file and return (parse_ok, summary_msg, active_servers, disabled_keys, path)."""
    is_tr = lang == "tr"
    home = home_dir or pathlib.Path.home()
    code = (client_code or "AGY").upper()
    is_scoped_req = bool(
        target_project_scope
        and target_project_scope != "GLOBAL"
        and projects_map
        and target_project_scope in projects_map
    )

    if code == "CDX":
        if is_scoped_req and projects_map and target_project_scope:
            cfg_path = pathlib.Path(projects_map[target_project_scope]) / ".codex" / "config.toml"
        else:
            cfg_path = home / ".codex" / "config.toml"

        active: dict[str, dict[str, Any]] = {}
        disabled: set[str] = set()
        if cfg_path.is_file():
            try:
                raw = cfg_path.read_text(encoding="utf-8-sig")
                data = tomllib.loads(raw) if raw.strip() else {}
            except Exception as exc:
                msg = (
                    f"TOML sözdizimi hatası ({cfg_path.name}): {exc}"
                    if is_tr
                    else f"TOML syntax error ({cfg_path.name}): {exc}"
                )
                return False, msg, {}, set(), cfg_path
            all_srv = data.get("mcp_servers") if isinstance(data.get("mcp_servers"), dict) else {}
            for k, v in all_srv.items():
                if not isinstance(v, dict):
                    continue
                if v.get("enabled") is False:
                    disabled.add(str(k))
                else:
                    active[str(k)] = v

        if projects_map and target_project_scope is None:
            for proj_dir_s in projects_map.values():
                p_cfg = pathlib.Path(proj_dir_s) / ".codex" / "config.toml"
                if not p_cfg.is_file():
                    continue
                try:
                    p_raw = p_cfg.read_text(encoding="utf-8-sig")
                    p_data = tomllib.loads(p_raw) if p_raw.strip() else {}
                    p_srv = p_data.get("mcp_servers") if isinstance(p_data.get("mcp_servers"), dict) else {}
                    for k, v in p_srv.items():
                        if isinstance(v, dict) and v.get("enabled") is not False:
                            active[str(k)] = v
                except Exception as exc:
                    msg = (
                        f"Proje TOML hatası ({p_cfg}): {exc}"
                        if is_tr
                        else f"Project TOML error ({p_cfg}): {exc}"
                    )
                    return False, msg, active, disabled, p_cfg

        if not cfg_path.is_file() and not active:
            msg = (
                f"Codex config.toml bulunamadı ({cfg_path})"
                if is_tr
                else f"Codex config.toml not found ({cfg_path})"
            )
            return True, msg, {}, disabled, cfg_path
        msg = (
            f"TOML geçerli: {len(active)} aktif MCP ({cfg_path})"
            if is_tr
            else f"Valid TOML: {len(active)} active MCP(s) ({cfg_path})"
        )
        return True, msg, active, disabled, cfg_path

    cfg_map = {
        "AGY": home / ".gemini" / "config" / "mcp_config.json",
        "CLD": home / ".claude.json",
        "CUR": home / ".cursor" / "mcp.json",
    }
    rel_map = {
        "AGY": str(pathlib.Path(".agents") / "plugins" / AGY_SCOPED_MCP_PLUGIN_DIR / "mcp_config.json"),
        "CLD": ".mcp.json",
        "CUR": ".cursor/mcp.json",
    }
    if is_scoped_req and projects_map and target_project_scope and code in rel_map:
        cfg_path = pathlib.Path(projects_map[target_project_scope]) / rel_map[code]
    else:
        cfg_path = cfg_map.get(code, cfg_map["AGY"])

    active = {}
    if cfg_path.is_file():
        try:
            raw = cfg_path.read_text(encoding="utf-8-sig")
            data = json.loads(raw) if raw.strip() else {}
            if not isinstance(data, dict):
                raise ValueError("JSON root must be an object")
        except Exception as exc:
            msg = (
                f"JSON sözdizimi hatası ({cfg_path.name}): {exc}"
                if is_tr
                else f"JSON syntax error ({cfg_path.name}): {exc}"
            )
            return False, msg, {}, set(), cfg_path
        srv = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else {}
        for k, v in srv.items():
            if isinstance(v, dict):
                active[str(k)] = v

    # When target_project_scope is None (banner summary or full leak sweep), merge all project configs too
    if code in rel_map and projects_map and target_project_scope is None:
        rel_name = rel_map[code]
        for proj_dir_s in projects_map.values():
            p_cfg = pathlib.Path(proj_dir_s) / rel_name
            if not p_cfg.is_file():
                continue
            try:
                p_data = json.loads(p_cfg.read_text(encoding="utf-8-sig") or "{}")
                p_srv = p_data.get("mcpServers") if isinstance(p_data, dict) and isinstance(p_data.get("mcpServers"), dict) else {}
                for k, v in p_srv.items():
                    if isinstance(v, dict):
                        active[str(k)] = v
            except Exception as exc:
                msg = (
                    f"Proje JSON hatası ({p_cfg}): {exc}"
                    if is_tr
                    else f"Project JSON error ({p_cfg}): {exc}"
                )
                return False, msg, active, set(), p_cfg

    if not cfg_path.is_file() and not active:
        msg = (
            f"{code} config dosyası henüz yok ({cfg_path})"
            if is_tr
            else f"{code} config file not created yet ({cfg_path})"
        )
        return True, msg, {}, set(), cfg_path

    msg = (
        f"JSON geçerli: {len(active)} MCP ({cfg_path})"
        if is_tr
        else f"Valid JSON: {len(active)} MCP(s) ({cfg_path})"
    )
    return True, msg, active, set(), cfg_path


def _run_http_mcp_init(
    url: str,
    t0: float,
    cfg_note: str,
    app_ver: str = "1.0.0",
    lang: str = "en",
) -> tuple[bool, int, str, str]:
    is_tr = lang == "tr"
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "aiconomy-diagnostics", "version": app_ver},
            },
        }
    ).encode("utf-8")
    parsed_u = urllib.parse.urlparse(url)
    if parsed_u.scheme == "http" and parsed_u.hostname in ("127.0.0.1", "localhost"):
        import http.client

        conn: http.client.HTTPConnection | None = None
        try:
            port_u = int(parsed_u.port or 80)
            path_u = parsed_u.path or "/mcp"
            if parsed_u.query:
                path_u = f"{path_u}?{parsed_u.query}"
            conn = http.client.HTTPConnection(parsed_u.hostname, port_u, timeout=3.5)
            conn.request(
                "POST",
                path_u,
                body=payload,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "Connection": "close",
                },
            )
            resp = conn.getresponse()
            body = resp.read(2048).decode("utf-8", errors="replace")
            ms = max(1, int((time.perf_counter() - t0) * 1000))
            if resp.status in (400, 405, 406):
                lbl = (
                    f"HTTP sunucu aktif ({ms}ms, HTTP {resp.status}){cfg_note}"
                    if is_tr
                    else f"HTTP server reachable ({ms}ms, HTTP {resp.status}){cfg_note}"
                )
                return True, ms, lbl, f"{url}: {body[:512]}"
            if resp.status >= 400:
                return False, -1, f"HTTP {resp.status}", body[:512]
            if "result" in body or "serverInfo" in body or resp.status == 200:
                return True, ms, f"MCP Initialize OK ({ms}ms){cfg_note}", f"POST {url} -> HTTP {resp.status}\n{body[:400]}"
            return False, ms, f"HTTP {resp.status}", body[:400]
        except Exception as exc:
            lbl = f"Bağlantı yok ({url})" if is_tr else f"No connection ({url})"
            return False, -1, lbl, f"{url}: {exc}"
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            body = resp.read(2048).decode("utf-8", errors="replace")
            ms = max(1, int((time.perf_counter() - t0) * 1000))
            if "result" in body or "serverInfo" in body or resp.status == 200:
                return True, ms, f"MCP Initialize OK ({ms}ms){cfg_note}", f"POST {url} -> HTTP {resp.status}\n{body[:400]}"
            return False, ms, f"HTTP {resp.status}", body[:400]
    except urllib.error.HTTPError as exc:
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        err_b = exc.read(512).decode("utf-8", errors="replace")
        if exc.code in (400, 405, 406):
            lbl = (
                f"HTTP sunucu aktif ({ms}ms, HTTP {exc.code}){cfg_note}"
                if is_tr
                else f"HTTP server reachable ({ms}ms, HTTP {exc.code}){cfg_note}"
            )
            return True, ms, lbl, f"{url}: {err_b}"
        return False, -1, f"HTTP {exc.code}", err_b
    except Exception as exc:
        lbl = f"Bağlantı yok ({url})" if is_tr else f"No connection ({url})"
        return False, -1, lbl, f"{url}: {exc}"


def _test_config_entry_live(
    entry: dict[str, Any],
    t0: float,
    cfg_note: str,
    app_ver: str,
    lang: str = "en",
    tool_id: str = "",
) -> tuple[bool, int, str, str]:
    """Execute the exact HTTP URL or stdio command+args+env stored in a client's config file."""
    is_tr = lang == "tr"
    url = str(entry.get("url") or entry.get("serverUrl") or "").strip()
    if url:
        ok_h, ms_h, msg_h, raw_h = _run_http_mcp_init(url, t0, cfg_note, app_ver=app_ver, lang=lang)
        if ok_h and tool_id == "unity_mcp":
            try:
                parsed = urllib.parse.urlparse(url)
                u_port = int(parsed.port or 8080)
            except Exception:
                u_port = 8080
            u_res = _verify_unity_mcp_session_e2e(u_port, ms_h, cfg_note, raw_h, lang=lang)
            if u_res is not None:
                return u_res
        return ok_h, ms_h, msg_h, raw_h

    raw_cmd = str(entry.get("command") or "").strip()
    raw_args = [str(a) for a in (entry.get("args") or [])]
    raw_env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
    if not raw_cmd:
        return (
            False,
            -1,
            "Config girdisinde komut/URL eksik" if is_tr else "Config entry missing command/URL",
            json.dumps(entry, ensure_ascii=False),
        )
    resolved_bin = raw_cmd if pathlib.Path(raw_cmd).is_file() else resolve_executable_no_cwd(raw_cmd)
    cmd_bin = resolved_bin if (resolved_bin and pathlib.Path(resolved_bin).is_file()) else ""
    if not cmd_bin:
        lbl = f"Komut bulunamadı: {raw_cmd}" if is_tr else f"Command not found: {raw_cmd}"
        return False, -1, lbl, f"command={raw_cmd!r}, args={raw_args!r}"

    clean_raw_env = {str(k): str(v) for k, v in raw_env.items()}
    env = build_isolated_child_env(clean_raw_env)
    return _run_stdio_handshake(cmd_bin, raw_args, env, t0, cfg_note, app_ver=app_ver, lang=lang)


def _check_dry_run_readiness(
    tool: ToolSpec,
    vault: WindowsDpapiVault,
    projects_map: dict[str, str],
    active_skills_count: int,
    lang: str = "en",
    home_dir: pathlib.Path | None = None,
) -> tuple[bool, int, str, str, str]:
    """Run an honest readiness dry-run while tools are stopped (never pretends HTTP servers are running)."""
    is_tr = lang == "tr"
    home = home_dir or pathlib.Path.home()
    t0 = time.perf_counter()
    app_ver = get_current_app_version()

    if tool.id in ("serena", "unity_mcp") and tool.port:
        port = int(tool.port)
        local_bin = home / ".local" / "bin"
        if tool.id == "serena":
            found = (local_bin / "serena.exe").is_file() or bool(resolve_executable_no_cwd("serena"))
            bin_lbl = str(local_bin / "serena.exe")
        else:
            found = (
                (local_bin / "mcp-for-unity.exe").is_file()
                or (local_bin / "unity-mcp.exe").is_file()
                or bool(
                    resolve_executable_no_cwd("mcp-for-unity")
                    or resolve_executable_no_cwd("unity-mcp")
                    or resolve_executable_no_cwd("uvx")
                )
            )
            bin_lbl = str(local_bin / "mcp-for-unity.exe")
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        if found:
            lbl = (
                f"Durduruldu — başlatılmaya hazır (:{port} kapalı)"
                if is_tr
                else f"Stopped — binary ready (:{port} closed)"
            )
            return True, ms, lbl, f"Binary OK ({bin_lbl}); HTTP :{port} stopped as expected.", "ready_stopped"
        lbl = (
            "Kurulu değil (ikili bulunamadı)" if is_tr else "Not installed (executable missing)"
        )
        return False, -1, lbl, f"Missing executable: {bin_lbl}", "fail"

    if tool.id == "blender_mcp":
        port = int(tool.port or 9876)
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        has_uvx = bool(
            resolve_executable_no_cwd("uvx")
            or resolve_executable_no_cwd("mcp-for-blender")
            or resolve_executable_no_cwd("blender-mcp")
        )
        if not has_uvx:
            return False, -1, ("uvx / mcp-for-blender bulunamadı" if is_tr else "uvx / mcp-for-blender not found"), "PATH check failed", "fail"
        lbl = (
            f"Durduruldu — köprü hazır (:{port})" if is_tr else f"Stopped — bridge ready (:{port})"
        )
        return True, ms, lbl, f"Blender bridge binary verified; tools currently stopped.", "ready_stopped"

    if tool.id == "caveman":
        act_md = home / ".agents" / "skills" / "caveman" / "SKILL.md"
        dis_md = home / ".agents" / "skills_disabled" / "caveman" / "SKILL.md"
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        if act_md.is_file() or dis_md.is_file():
            src = act_md if act_md.is_file() else dis_md
            lbl = "Durduruldu — SKILL.md diskte hazır" if is_tr else "Stopped — SKILL.md ready on disk"
            return True, ms, lbl, str(src), "ready_stopped"
        return False, -1, ("SKILL.md eksik (kurulu değil)" if is_tr else "SKILL.md missing (not installed)"), str(act_md), "fail"

    if tool.id == "blender_skills":
        plugin_dir = home / ".gemini" / "config" / "plugins" / "blender-skills"
        ok = (plugin_dir / "skills").is_dir() or (plugin_dir / "skills_disabled").is_dir()
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        tot_bs = len(BLENDER_SKILLS_94)
        if ok:
            lbl = (
                f"Durduruldu — {active_skills_count}/{tot_bs} skill diskte hazır"
                if is_tr
                else f"Stopped — {active_skills_count}/{tot_bs} skills ready on disk"
            )
            return True, ms, lbl, str(plugin_dir), "ready_stopped"
        return False, -1, ("Blender Skills kurulu değil" if is_tr else "Blender Skills not installed"), str(plugin_dir), "fail"

    if _is_custom_skill_tool(tool):
        act_dir = home / ".agents" / "skills" / tool.id
        dis_dir = home / ".agents" / "skills_disabled" / tool.id
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        if act_dir.is_dir() or dis_dir.is_dir():
            src = act_dir if act_dir.is_dir() else dis_dir
            lbl = "Durduruldu — skill diskte hazır" if is_tr else "Stopped — skill ready on disk"
            return True, ms, lbl, str(src), "ready_stopped"
        lbl = "Skill kurulu değil (eksik)" if is_tr else "Skill not installed (missing)"
        return False, -1, lbl, str(act_dir), "fail"

    if tool.mcp_command or getattr(tool, "auth_mode", "key") == "oauth":
        is_oauth = getattr(tool, "auth_mode", "key") == "oauth" and supports_oauth(tool.id)
        if (
            not is_oauth
            and tool.vault_key_name
            and vault.is_locked()
            and (tool.vault_key_required or vault.has_key_entry(tool.vault_key_name))
        ):
            lbl = "Kasa kilitli (PIN girin)" if is_tr else "Vault is locked (enter Master Passphrase)"
            return False, -1, lbl, f"Vault locked for {tool.vault_key_name}", "fail"

        if not is_tool_credential_ready(tool, vault):
            lbl = (
                f"Kimlik doğrulama eksik ({tool.vault_key_name or 'OAuth'})"
                if is_tr
                else f"Missing credential ({tool.vault_key_name or 'OAuth'})"
            )
            return False, -1, lbl, "Configure API key or OAuth first.", "fail"

        ospec = get_oauth_spec(tool.id) if is_oauth else None
        if ospec is not None and ospec.kind == "remote_mcp":
            npx_bin = resolve_executable_no_cwd("npx.cmd") or resolve_executable_no_cwd("npx")
            ms = max(1, int((time.perf_counter() - t0) * 1000))
            if not npx_bin:
                lbl = "Komut bulunamadı: npx" if is_tr else "Command not found: npx"
                return False, -1, lbl, "Node.js (npx) is required for mcp-remote OAuth.", "fail"
            lbl = (
                f"Ön kontrol OK — OAuth köprüsü hazır ({ms}ms — durduruldu)"
                if is_tr
                else f"Dry-run OK — OAuth bridge ready ({ms}ms — stopped)"
            )
            return True, ms, lbl, f"npx={npx_bin} | url={ospec.remote_mcp_url} (side-effect-free dry-run)", "ready_stopped"

        spec = build_effective_stdio_spec(tool, vault, wrap_windows_npx=False)
        if spec is None:
            return False, -1, ("Yapılandırma eksik" if is_tr else "Configuration missing"), tool.name, "fail"
        raw_bin, eff_args, _eff_env = spec
        cmd_bin = (
            raw_bin
            if pathlib.Path(raw_bin).is_file()
            else (resolve_executable_no_cwd(f"{raw_bin}.cmd") or resolve_executable_no_cwd(raw_bin))
        )
        if not cmd_bin:
            lbl = f"Komut bulunamadı: {raw_bin}" if is_tr else f"Command not found: {raw_bin}"
            return False, -1, lbl, f"'{raw_bin}' is not on PATH.", "fail"
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        dry_lbl = (
            f"Ön kontrol OK — ikili hazır ({ms}ms — durduruldu)"
            if is_tr
            else f"Dry-run OK — binary & auth ready ({ms}ms — stopped)"
        )
        return True, ms, dry_lbl, f"binary={cmd_bin} | args={eff_args} (side-effect-free dry-run)", "ready_stopped"

    ok, ms, msg, raw = test_tool_connection_e2e(
        tool, vault, projects_map, active_skills_count, lang=lang, home_dir=home
    )
    return ok, ms, (f"{msg} (durduruldu)" if (ok and is_tr) else (f"{msg} (stopped)" if ok else msg)), raw, (
        "ready_stopped" if ok else "fail"
    )


def test_tool_for_client_e2e(
    tool: ToolSpec,
    client_code: str,
    vault: WindowsDpapiVault,
    projects_map: dict[str, str],
    active_skills_count: int = 0,
    runtime_active: bool = True,
    lang: str = "en",
    home_dir: pathlib.Path | None = None,
) -> tuple[bool, int, str, str, str]:
    """Run live or dry-run diagnostics either globally ('ALL') or strictly against one client ('AGY'/'CDX'/'CLD'/'CUR').

    Returns (ok, latency_ms, short_summary, technical_detail, badge_state).
    ``badge_state`` is one of: 'pass', 'ready_stopped', 'stopped', 'off_client', 'fail'.
    """
    is_tr = lang == "tr"
    code = (client_code or "ALL").upper()
    t0 = time.perf_counter()
    app_ver = get_current_app_version()

    if code == "ALL":
        if not runtime_active:
            return _check_dry_run_readiness(
                tool, vault, projects_map, active_skills_count, lang=lang, home_dir=home_dir
            )
        ok, ms, msg, raw = test_tool_connection_e2e(
            tool, vault, projects_map, active_skills_count, lang=lang, home_dir=home_dir
        )
        return ok, ms, msg, raw, ("pass" if ok else "fail")

    # Per-client verification (AGY / CDX / CLD / CUR)
    parse_ok, cfg_msg, active_servers, disabled_keys, cfg_path = inspect_client_config_file(
        code, projects_map=projects_map, lang=lang, home_dir=home_dir
    )
    if not parse_ok:
        return False, -1, cfg_msg, f"File: {cfg_path}\n{cfg_msg}", "fail"

    client_allowed = bool(tool.clients.get(code, False))
    shared_agent_peers = (
        [p for p in ("CDX", "CLD", "CUR") if p != code and bool(tool.clients.get(p, False))]
        if code in ("CDX", "CLD", "CUR")
        else []
    )
    home = home_dir or pathlib.Path.home()

    # Skill / Rule per-client checks
    if tool.id == "caveman":
        is_proj = tool.project_scope != "GLOBAL" and bool(projects_map) and tool.project_scope in projects_map
        want_agents_any = any(bool(tool.clients.get(p, False)) for p in ("CDX", "CLD", "CUR"))
        if is_proj:
            p_base = pathlib.Path(projects_map[tool.project_scope])
            rel_sub = (".agent", "skills") if code == "AGY" else (".agents", "skills")
            target_md = p_base.joinpath(*rel_sub, "caveman", "SKILL.md")
            shared_agents_md = p_base / ".agents" / "skills" / "caveman" / "SKILL.md"
            if code == "AGY":
                rule_path = p_base / ".agents" / "plugins" / AGY_CAVEMAN_PLUGIN_DIR / "rules" / "AGENTS.md"
            elif code == "CDX":
                rule_path = p_base / "AGENTS.md"
            elif code == "CLD":
                rule_path = p_base / "CLAUDE.md"
            else:
                rule_path = p_base / ".cursor" / "rules" / "aiconomy-caveman.mdc"
        else:
            shared_agents_md = home / ".agents" / "skills" / "caveman" / "SKILL.md"
            target_md = (
                home / ".gemini" / "config" / "skills" / "caveman" / "SKILL.md"
                if code == "AGY"
                else shared_agents_md
            )
            if code == "AGY":
                rule_path = home / ".gemini" / "config" / "plugins" / AGY_CAVEMAN_PLUGIN_DIR / "rules" / "AGENTS.md"
            elif code == "CDX":
                rule_path = home / ".codex" / "AGENTS.md"
            elif code == "CLD":
                rule_path = home / ".claude" / "CLAUDE.md"
            else:
                rule_path = home / ".cursor" / "rules" / "aiconomy-caveman.mdc"

        direct_skill_exists = target_md.is_file()
        agy_deduped_via_agents = bool(code == "AGY" and not is_proj and want_agents_any and shared_agents_md.is_file())
        skill_exists = direct_skill_exists or (agy_deduped_via_agents if client_allowed else False)
        eff_skill_path = target_md if direct_skill_exists else (shared_agents_md if agy_deduped_via_agents else target_md)
        rule_exists = bool(
            rule_path.is_file()
            and CAVEMAN_RULE_BEGIN_TAG in rule_path.read_text(encoding="utf-8", errors="ignore")
        )
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        if not client_allowed:
            if rule_exists:
                lbl = (
                    f"Sızıntı: {code} kapalı ama Caveman kuralı hâlâ aktif!"
                    if is_tr
                    else f"Leak: {code} disabled but Caveman rule is still active!"
                )
                return False, ms, lbl, str(rule_path), "fail"
            if direct_skill_exists and shared_agent_peers and runtime_active:
                peers_s = "/".join(shared_agent_peers)
                lbl = (
                    f"{code} için kapalı (ortak .agents/skills {peers_s} için aktif)"
                    if is_tr
                    else f"Disabled for {code} (shared .agents/skills active for {peers_s})"
                )
                return True, ms, lbl, str(target_md), "off_client"
            if direct_skill_exists:
                lbl = (
                    f"Sızıntı: {code} kapalı ama SKILL.md hâlâ aktif!"
                    if is_tr
                    else f"Leak: {code} disabled but SKILL.md is still active!"
                )
                return False, ms, lbl, str(target_md), "fail"
            lbl = (
                f"{code} için kapalı (doğrulandı)" if is_tr else f"Disabled for {code} (verified)"
            )
            return True, ms, lbl, f"Verified absent: {rule_path}", "off_client"
        if not runtime_active:
            if direct_skill_exists or (code == "AGY" and not is_proj and shared_agents_md.is_file()) or rule_exists:
                lbl = (
                    f"Uyarı: Durduruldu ama {code} Caveman hâlâ aktif"
                    if is_tr
                    else f"Warning: Stopped but {code} Caveman still active"
                )
                return False, ms, lbl, f"{eff_skill_path} | {rule_path}", "fail"
            return _check_dry_run_readiness(
                tool, vault, projects_map, active_skills_count, lang=lang, home_dir=home
            )
        expect_agy_rule = is_proj or (home / ".gemini" / "config").is_dir() or (home / ".gemini" / "antigravity").is_dir()
        rule_ok = rule_exists or (
            not is_proj
            and (
                (code != "AGY" and not rule_path.parent.is_dir())
                or (code == "AGY" and not expect_agy_rule)
            )
        )
        if skill_exists and rule_ok:
            lbl = (
                f"{code} Kural + SKILL.md doğrulandı" if is_tr else f"{code} Rule + SKILL.md verified"
            )
            return True, ms, lbl, f"{rule_path} | {eff_skill_path}", "pass"
        lbl = (
            f"{code} kural/skill dizininde eksik!" if is_tr else f"Missing in {code} rule/skills directory!"
        )
        return False, -1, lbl, f"Expected: {rule_path} & {eff_skill_path}", "fail"

    if tool.id == "blender_skills":
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        is_global = tool.project_scope == "GLOBAL" or not projects_map or tool.project_scope not in projects_map
        want_agents_any = any(bool(tool.clients.get(p, False)) for p in ("CDX", "CLD", "CUR"))
        p_base = None if is_global else pathlib.Path(projects_map[tool.project_scope])
        rule_exists, rule_path = has_skill_tool_always_on_rule(
            "blender_skills",
            code,
            home=home,
            is_proj=not is_global,
            proj_root=p_base,
        )
        ag_root = home / ".agents" / "skills"
        shared_agents_bs = ag_root.is_dir() and any(
            d.is_dir() and d.name.startswith("blender-skills__") for d in ag_root.iterdir()
        )
        if is_global:
            if code == "AGY":
                plugin_skills = home / ".gemini" / "config" / "plugins" / "blender-skills" / "skills"
                direct_exists = plugin_skills.is_dir() and any(
                    d.is_dir() and d.name != "references" for d in plugin_skills.iterdir()
                )
                agy_deduped = bool(want_agents_any and shared_agents_bs)
                exists_for_client = direct_exists or (agy_deduped if client_allowed else False)
                target_path_str = str(plugin_skills if (direct_exists or not agy_deduped) else (ag_root / "blender-skills__*"))
            else:
                direct_exists = shared_agents_bs
                exists_for_client = direct_exists
                target_path_str = str(ag_root / "blender-skills__*")
        else:
            rel_sub = (".agent", "skills") if code == "AGY" else (".agents", "skills")
            p_skills = p_base.joinpath(*rel_sub) if p_base is not None else home / ".agents" / "skills"
            direct_exists = False
            if p_skills.is_dir():
                for d in p_skills.iterdir():
                    mfile = d / ".aiconomy_managed"
                    if not d.is_dir() or not mfile.is_file() or d.name == "references":
                        continue
                    mtxt = mfile.read_text(encoding="utf-8", errors="ignore").strip()
                    if ":" not in mtxt or mtxt.split(":", 1)[1].strip() == "blender_skills":
                        direct_exists = True
                        break
            exists_for_client = direct_exists
            target_path_str = str(p_skills)

        if not client_allowed:
            if rule_exists:
                lbl = (
                    f"Sızıntı: {code} kapalı ama Blender kuralı hâlâ aktif!"
                    if is_tr
                    else f"Leak: {code} disabled but Blender rule is still active!"
                )
                return False, ms, lbl, str(rule_path), "fail"
            if direct_exists and shared_agent_peers and runtime_active:
                peers_s = "/".join(shared_agent_peers)
                lbl = (
                    f"{code} için kapalı (ortak .agents/skills {peers_s} için aktif)"
                    if is_tr
                    else f"Disabled for {code} (shared .agents/skills active for {peers_s})"
                )
                return True, ms, lbl, target_path_str, "off_client"
            if direct_exists:
                lbl = (
                    f"Sızıntı: {code} kapalı ama Blender skill'leri hâlâ aktif!"
                    if is_tr
                    else f"Leak: {code} disabled but Blender skills are still active!"
                )
                return False, ms, lbl, target_path_str, "fail"
            lbl = f"{code} için kapalı (doğrulandı)" if is_tr else f"Disabled for {code} (verified)"
            return True, ms, lbl, target_path_str, "off_client"
        if not runtime_active:
            if direct_exists or (code == "AGY" and is_global and shared_agents_bs) or rule_exists:
                lbl = (
                    f"Uyarı: Durduruldu ama {code} Blender skill'leri hâlâ aktif!"
                    if is_tr
                    else f"Warning: Stopped but {code} Blender skills still active!"
                )
                return False, ms, lbl, f"{target_path_str} | {rule_path}", "fail"
            return _check_dry_run_readiness(
                tool, vault, projects_map, active_skills_count, lang=lang, home_dir=home
            )
        expect_agy_rule = (not is_global) or (home / ".gemini" / "config").is_dir() or (home / ".gemini" / "antigravity").is_dir()
        expect_client_rule = (
            expect_agy_rule
            if code == "AGY"
            else (
                (not is_global)
                or ((home / ".cursor").is_dir() if code == "CUR" else rule_path.parent.is_dir())
            )
        )
        rule_ok = (active_skills_count <= 0) or rule_exists or (not expect_client_rule)
        if exists_for_client and rule_ok:
            lbl = (
                f"{code} için {active_skills_count}/94 skill aktif"
                if is_tr
                else f"{active_skills_count}/94 skills active for {code}"
            )
            return True, ms, lbl, f"{rule_path} | {target_path_str}", "pass"
        if exists_for_client and not rule_ok:
            lbl = (
                f"{code} Always-On kuralı eksik!"
                if is_tr
                else f"Missing {code} Always-On skill rule!"
            )
            return False, -1, lbl, str(rule_path), "fail"
        return False, -1, ("Aktif Blender skill bulunamadı" if is_tr else "No active Blender skills found"), target_path_str, "fail"

    if _is_custom_skill_tool(tool):
        ms = max(1, int((time.perf_counter() - t0) * 1000))
        is_proj = (
            getattr(tool, "scope_selectable", True)
            and tool.project_scope != "GLOBAL"
            and bool(projects_map)
            and tool.project_scope in projects_map
        )
        want_agents_any = any(bool(tool.clients.get(p, False)) for p in ("CDX", "CLD", "CUR"))
        raw_dis_sub = getattr(tool, "disabled_subskills", None) or []
        dis_sub_set = {str(s).strip() for s in raw_dis_sub if str(s).strip()}
        base_act_dir = home / ".agents" / "skills" / tool.id
        base_dis_dir = home / ".agents" / "skills_disabled" / tool.id
        all_subskills_off = False
        if dis_sub_set and (base_act_dir.is_dir() or base_dis_dir.is_dir()):
            disc_items = discover_custom_skill_pack_items(tool.id, agents_root=home / ".agents")
            if disc_items and all(it["id"] in dis_sub_set for it in disc_items):
                all_subskills_off = True

        p_base = pathlib.Path(projects_map[tool.project_scope]) if is_proj else None
        rule_exists, rule_path = has_skill_tool_always_on_rule(
            tool.id,
            code,
            home=home,
            is_proj=is_proj,
            proj_root=p_base,
        )

        if is_proj and p_base is not None:
            rel_sub = (".agent", "skills") if code == "AGY" else (".agents", "skills")
            p_skills = p_base.joinpath(*rel_sub)
            direct_exists = _has_skill_mirror_in_root(p_skills, tool.id)
            exists_for_client = direct_exists
            target_desc = str(p_skills / tool.id)
        elif code == "AGY":
            direct_exists = _has_agy_skill_mirror_on_disk(home, tool.id)
            has_shared_agents = _has_skill_mirror_in_root(home / ".agents" / "skills", tool.id)
            is_single_root = (base_act_dir / "SKILL.md").is_file() or (base_dis_dir / "SKILL.md").is_file()
            agents_covers_agy = bool(want_agents_any and has_shared_agents and (bool(dis_sub_set) or is_single_root))
            exists_for_client = direct_exists or (agents_covers_agy if client_allowed else False)
            target_desc = str(
                (home / ".gemini" / "config" / "skills" / tool.id)
                if (direct_exists or not agents_covers_agy)
                else (home / ".agents" / "skills")
            )
        else:
            direct_exists = _has_skill_mirror_in_root(home / ".agents" / "skills", tool.id)
            exists_for_client = direct_exists
            target_desc = str(base_act_dir if base_act_dir.is_dir() else (home / ".agents" / "skills"))

        if not client_allowed:
            if rule_exists:
                lbl = (
                    f"Sızıntı: {code} kapalı ama Always-On skill kuralı hâlâ aktif!"
                    if is_tr
                    else f"Leak: {code} disabled but Always-On skill rule is still active!"
                )
                return False, ms, lbl, str(rule_path), "fail"
            if direct_exists and shared_agent_peers and runtime_active:
                peers_s = "/".join(shared_agent_peers)
                lbl = (
                    f"{code} için kapalı (ortak .agents/skills {peers_s} için aktif)"
                    if is_tr
                    else f"Disabled for {code} (shared .agents/skills active for {peers_s})"
                )
                return True, ms, lbl, target_desc, "off_client"
            if direct_exists:
                lbl = (
                    f"Sızıntı: {code} kapalı ama skill dizini hâlâ aktif!"
                    if is_tr
                    else f"Leak: {code} disabled but skill folder is still active!"
                )
                return False, ms, lbl, target_desc, "fail"
            return True, ms, (f"{code} için kapalı (doğrulandı)" if is_tr else f"Disabled for {code} (verified)"), target_desc, "off_client"
        if not runtime_active:
            stopped_leak = (
                direct_exists
                or rule_exists
                or (code == "AGY" and not is_proj and _has_skill_mirror_in_root(home / ".agents" / "skills", tool.id))
            )
            if stopped_leak:
                lbl = (
                    f"Uyarı: Durduruldu ama {code} skill dizini hâlâ aktif!"
                    if is_tr
                    else f"Warning: Stopped but {code} skill folder still active!"
                )
                return False, ms, lbl, f"{target_desc} | {rule_path}", "fail"
            return _check_dry_run_readiness(
                tool, vault, projects_map, active_skills_count, lang=lang, home_dir=home
            )
        if all_subskills_off and not direct_exists and not rule_exists:
            lbl = (
                f"{code} için 0 aktif alt skill (tümü kapalı)"
                if is_tr
                else f"0 active sub-skills for {code} (all disabled)"
            )
            return True, ms, lbl, str(base_dis_dir), "pass"
        expect_agy_rule = is_proj or (home / ".gemini" / "config").is_dir() or (home / ".gemini" / "antigravity").is_dir()
        expect_client_rule = (
            expect_agy_rule
            if code == "AGY"
            else (
                is_proj
                or ((home / ".cursor").is_dir() if code == "CUR" else rule_path.parent.is_dir())
            )
        )
        rule_ok = all_subskills_off or rule_exists or (not expect_client_rule)
        if exists_for_client and rule_ok:
            return True, ms, (f"{code} Kural + Skill doğrulandı" if is_tr else f"{code} Rule + Skill verified"), f"{rule_path} | {target_desc}", "pass"
        if exists_for_client and not rule_ok:
            return False, -1, (f"{code} Always-On skill kuralı eksik!" if is_tr else f"Missing {code} Always-On skill rule!"), str(rule_path), "fail"
        return False, -1, (f"{code} skill dizininde eksik!" if is_tr else f"Missing in {code} skills directory!"), target_desc, "fail"

    # CLI-only tools (no MCP server key)
    if not tool.mcp_server_key:
        if not client_allowed:
            return True, 1, (f"{code} için kapalı" if is_tr else f"Disabled for {code}"), tool.name, "off_client"
        if not runtime_active:
            return _check_dry_run_readiness(tool, vault, projects_map, active_skills_count, lang=lang)
        ok, ms, msg, raw = test_tool_connection_e2e(tool, vault, projects_map, active_skills_count, lang=lang)
        return ok, ms, msg, raw, ("pass" if ok else "fail")

    # MCP tool per-client check (AGY / CDX / CLD / CUR)
    lookup_keys = [tool.mcp_server_key]
    if tool.id == "unity_mcp":
        for alt_k in ("unityMCP", "unity-mcp"):
            if alt_k not in lookup_keys:
                lookup_keys.append(alt_k)

    found_key = next((k for k in lookup_keys if k in active_servers), "")
    is_disabled_in_cfg = any(k in disabled_keys for k in lookup_keys)
    ms_now = max(1, int((time.perf_counter() - t0) * 1000))

    if not client_allowed:
        if found_key:
            lbl = (
                f"Sızıntı: {code} kapalı ama {cfg_path.name} içinde hâlâ kayıtlı!"
                if is_tr
                else f"Leak: {code} disabled but still registered in {cfg_path.name}!"
            )
            return False, ms_now, lbl, f"{cfg_path}\nentry={active_servers[found_key]}", "fail"
        lbl = f"{code} için kapalı (config temiz)" if is_tr else f"Disabled for {code} (config clean)"
        return True, ms_now, lbl, f"{cfg_path}: not registered", "off_client"

    if not runtime_active:
        if found_key:
            lbl = (
                f"Uyarı: Durduruldu ama {cfg_path.name} içinde hâlâ aktif!"
                if is_tr
                else f"Warning: Stopped but still active in {cfg_path.name}!"
            )
            return False, ms_now, lbl, f"{cfg_path}\nentry={active_servers[found_key]}", "fail"
        ok_d, ms_d, msg_d, raw_d, st_d = _check_dry_run_readiness(tool, vault, projects_map, active_skills_count, lang=lang)
        note_clean = f" | {code} config temiz" if is_tr else f" | {code} config paused"
        return ok_d, ms_d, f"{msg_d}{note_clean}", f"{cfg_path}\n{raw_d}", st_d

    # Running & client allowed: entry MUST exist in client's exact target config file (and NOT leak globally if scoped)!
    eff_scope = (tool.project_scope or "GLOBAL") if getattr(tool, "scope_selectable", True) else "GLOBAL"
    if eff_scope != "GLOBAL":
        if not projects_map or eff_scope not in projects_map:
            lbl = (
                f"Proje kapsamı eksik: '{eff_scope}'"
                if is_tr
                else f"Project scope folder missing: '{eff_scope}'"
            )
            return False, -1, lbl, f"Scope '{eff_scope}' not found in projects_map", "fail"
        g_ok, g_msg, g_active, _g_dis, g_path = inspect_client_config_file(
            code,
            projects_map=projects_map,
            lang=lang,
            target_project_scope="GLOBAL",
            home_dir=home_dir,
        )
        if not g_ok:
            return False, -1, g_msg, f"File: {g_path}\n{g_msg}", "fail"
        leaked_global = next((k for k in lookup_keys if k in g_active), "")
        if leaked_global:
            lbl = (
                f"Sızıntı: Proje kapsamlı araç global {g_path.name} içinde kayıtlı!"
                if is_tr
                else f"Leak: Project-scoped tool still registered in global {g_path.name}!"
            )
            return False, ms_now, lbl, f"{g_path}\nentry={g_active[leaked_global]}", "fail"

    if code in ("AGY", "CDX", "CLD", "CUR"):
        s_ok, s_msg, s_active, s_dis, s_path = inspect_client_config_file(
            code,
            projects_map=projects_map,
            lang=lang,
            target_project_scope=eff_scope,
            home_dir=home_dir,
        )
        if not s_ok:
            return False, -1, s_msg, f"File: {s_path}\n{s_msg}", "fail"
        active_servers = s_active
        disabled_keys = s_dis
        cfg_path = s_path
        found_key = next((k for k in lookup_keys if k in active_servers), "")
        is_disabled_in_cfg = any(k in disabled_keys for k in lookup_keys)

    if not found_key:
        if is_disabled_in_cfg:
            lbl = (
                f"{cfg_path.name} içinde enabled = false!"
                if is_tr
                else f"Marked enabled = false in {cfg_path.name}!"
            )
        else:
            lbl = (
                f"{code} config dosyasında ({cfg_path.name}) kayıtlı değil!"
                if is_tr
                else f"Not registered in {code} config ({cfg_path.name})!"
            )
        return False, -1, lbl, f"Checked {cfg_path} for keys {lookup_keys}", "fail"

    entry = active_servers[found_key]
    cfg_note = f" | {code} config OK ({found_key})"
    ok_l, ms_l, msg_l, raw_l = _test_config_entry_live(
        entry, t0, cfg_note, app_ver=app_ver, lang=lang, tool_id=tool.id
    )
    return ok_l, ms_l, msg_l, f"Config: {cfg_path} [{found_key}]\n{raw_l}", ("pass" if ok_l else "fail")
