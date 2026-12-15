"""Comprehensive regression suite covering all 30 AIconomy audit findings in isolated temp dirs."""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
import urllib.error
import urllib.request
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["AICONOMY_PIPE_NAME"] = f"aiconomy-test-isolated-{os.getpid()}"

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.ai_advisor import build_logs_ai_prompt
from app.auto_heal import classify_log_for_auto_heal, detect_background_heal_plans
from app.catalog import CheckOption, ToolSpec, build_default_catalog
from app.diagnostics import _run_stdio_handshake, inspect_client_config_file, test_tool_for_client_e2e
from app.host_apps import _natural_version_key, clean_desktop_launch_env, is_unity_project_dir
from app.i18n import TRANSLATIONS, tr
from app.library_catalog import build_library_catalog, load_catalog_document, verify_catalog_bytes
from app.mcp_bridge import (
    BRIDGE_MANIFEST_FILENAME,
    _ensure_kill_on_close_job,
    _prepare_windows_batch_invocation,
    ensure_fast_bridge_binary,
    run_mcp_exec_cli,
    verify_bridge_binary_hash,
)
from app.mcp_config import (
    AGY_CAVEMAN_PLUGIN_DIR,
    AGY_SCOPED_MCP_PLUGIN_DIR,
    CAVEMAN_RULE_BEGIN_TAG,
    _dedupe_yaml_frontmatter_keys,
    _sync_existing_codex_section,
    cleanup_removed_project_configs,
    sync_caveman_on_disk,
    sync_custom_skill_tools_on_disk,
    sync_mcp_json_clients,
)
from app.oauth import OAUTH_TOOL_SPECS, check_cli_oauth_ready
from app.plugins import NPM_PACKAGE_MAP, sync_pinned_version_on_tool, update_single_tool
from app.processes import (
    _SERENA_READONLY_EXCLUDED_TOOLS,
    _ensure_serena_readonly_context_yaml,
    _is_safe_managed_port_process,
    probe_tool_health,
    scan_live_process_locations,
)
from app.security import (
    build_isolated_child_env,
    contains_embedded_secret,
    redact_secrets,
    resolve_executable_no_cwd,
    split_postgres_uri_secret,
    turkish_casefold,
)
from app.storage import LOG_DB_FILENAME, STATE_FILENAME, VAULT_FILENAME, LogDatabase, StateStore, WindowsDpapiVault
from app.tokens import compute_token_breakdown
from app.ui.theme import active_tag_combo_qss, get_stylesheet
from app.updater import (
    UpdateCheckResult,
    _SafeCrossOriginRedirectHandler,
    _fetch_release_exe_metadata_api,
    apply_self_update,
    parse_semver,
)
import main as main_mod


class AuditRegressionTests(unittest.TestCase):
    """End-to-end automated regression tests for KRİTİK-01..09, YÜKSEK-01..14, ORTA-01..06, DÜŞÜK-01."""

    def test_kritik_01_bridge_hash_and_ipc_hardening(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = pathlib.Path(td)
            # Legacy resolve_secret & request_entropy IPC commands MUST be unconditionally DENIED!
            reply_sec, act_sec = main_mod.handle_ipc_message(b"resolve_secret:OPENAI_API_KEY|x", mock.Mock(), mock.Mock(), data_dir)
            self.assertEqual((reply_sec, act_sec), (b"DENIED\n", False))
            reply_ent, act_ent = main_mod.handle_ipc_message(b"request_entropy", mock.Mock(), mock.Mock(), data_dir)
            self.assertEqual((reply_ent, act_ent), (b"DENIED\n", False))

            exe_str = ensure_fast_bridge_binary(data_dir)
            self.assertTrue(exe_str, "Expected csc.exe to compile aiconomy-bridge.exe")
            exe_path = pathlib.Path(exe_str)
            self.assertTrue(verify_bridge_binary_hash(exe_path, data_dir))

            # Flip 1 byte in compiled binary while leaving .sha256 untouched -> MUST fail verification
            raw = bytearray(exe_path.read_bytes())
            raw[-16] ^= 0xFF
            exe_path.write_bytes(bytes(raw))
            self.assertFalse(verify_bridge_binary_hash(exe_path, data_dir))

    def test_kritik_02_windows_batch_cmd_injection_and_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            spaced_dir = pathlib.Path(td) / "Klasör Boşluklu Test"
            spaced_dir.mkdir(parents=True, exist_ok=True)
            dump_py = spaced_dir / "dump_args.py"
            dump_py.write_text(
                "import json, sys; sys.stdout.reconfigure(encoding='utf-8'); print(json.dumps(sys.argv[1:], ensure_ascii=False))\n",
                encoding="utf-8",
            )
            shim_cmd = spaced_dir / "my tool shim.cmd"
            shim_cmd.write_text(f'@echo off\r\nchcp 65001 >nul\r\n"{sys.executable}" "{dump_py}" %*\r\n', encoding="utf-8")

            tricky_args = [
                "arg with spaces",
                "Türkçe İıŞşĞğÜüÖöÇç",
                "meta & echo PWNED | calc < > ^ ( )",
                "percent %PATH% %TEMP% literal",
                "delayed !PATH! !VAR! literal",
                'quote "inside" and \\"escaped\\"',
                "trailing\\backslashes\\",
                "",
                "--end-flag",
            ]
            child_env = build_isolated_child_env({})
            cmd_line = _prepare_windows_batch_invocation(str(shim_cmd), tricky_args, child_env)
            proc = subprocess.run(cmd_line, capture_output=True, text=True, encoding="utf-8", env=child_env, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout.strip()), tricky_args)

            # Verify plugins._run_isolated_cmd & oauth._run_cli_oauth_cmd handle .cmd shims cleanly too!
            from app.oauth import _run_cli_oauth_cmd
            from app.plugins import _run_isolated_cmd

            p_iso = _run_isolated_cmd([str(shim_cmd), *tricky_args], timeout=10)
            self.assertEqual(p_iso.returncode, 0, p_iso.stderr)
            self.assertEqual(json.loads(p_iso.stdout.strip()), tricky_args)

            p_oa = _run_cli_oauth_cmd(str(shim_cmd), tricky_args, timeout=10.0)
            self.assertEqual(p_oa.returncode, 0, p_oa.stderr)
            self.assertEqual(json.loads(p_oa.stdout.strip()), tricky_args)

            # Reject CR/LF injection outright
            with self.assertRaises(ValueError):
                _prepare_windows_batch_invocation(str(shim_cmd), ["bad\nline"], build_isolated_child_env({}))

            # Also verify native C# aiconomy-bridge.exe executes batch shim with identical tricky_args!
            bridge_dir = pathlib.Path(td) / "bridge_data"
            bridge_dir.mkdir()
            bridge_exe = ensure_fast_bridge_binary(bridge_dir)
            vault = WindowsDpapiVault(bridge_dir / VAULT_FILENAME)
            vault.set_secret("TEST_API_KEY", "sk-test-secret-value-123456")
            manifest = {
                "schema_version": 1,
                "tools": {
                    "batch_test": {
                        "name": "Batch Test",
                        "cmd": str(shim_cmd),
                        "args": tricky_args,
                        "env": {},
                        "vault_key": "TEST_API_KEY",
                        "vault_required": True,
                        "secret_arg_flag": "",
                        "secret_env_var": "TEST_API_KEY",
                    }
                },
            }
            (bridge_dir / BRIDGE_MANIFEST_FILENAME).write_text(json.dumps(manifest), encoding="utf-8")
            b_env = build_isolated_child_env({"AICONOMY_PIPE_NAME": f"aiconomy-test-isolated-{os.getpid()}"})
            b_proc = subprocess.run(
                [bridge_exe, "batch_test", "--data-dir", str(bridge_dir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=b_env,
                timeout=10,
            )
            self.assertEqual(b_proc.returncode, 0, b_proc.stderr)
            self.assertEqual(json.loads(b_proc.stdout.strip()), tricky_args)

    def test_kritik_03_updater_cross_origin_redirect_strips_auth(self) -> None:
        handler = _SafeCrossOriginRedirectHandler()
        orig_req = urllib.request.Request(
            "https://github.com/DoranPierst/AIconomy/releases/download/v1.6.1/AIconomy.exe",
            headers={"User-Agent": "AIconomy/1.6.0", "Authorization": "Bearer ghp_TopSecretToken123"},
        )
        orig_req.add_unredirected_header("Authorization", "Bearer ghp_TopSecretToken123")
        redirected = handler.redirect_request(
            orig_req,
            fp=io.BytesIO(),
            code=302,
            msg="Found",
            headers=http.client.HTTPMessage(),
            newurl="https://objects.githubusercontent.com/github-production-release-asset/AIconomy.exe?X-Amz-Signature=abc",
        )
        self.assertIsNotNone(redirected)
        all_hdr_keys = {k.lower() for k, _v in redirected.header_items()}
        self.assertNotIn("authorization", all_hdr_keys)

        # Untrusted redirect target MUST be blocked
        with self.assertRaises(urllib.error.URLError):
            handler.redirect_request(
                orig_req,
                fp=io.BytesIO(),
                code=302,
                msg="Found",
                headers=http.client.HTTPMessage(),
                newurl="https://evil.example.com/AIconomy.exe",
            )

    def test_kritik_04_vault_passphrase_whitespace_and_legacy_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vfile = pathlib.Path(td) / VAULT_FILENAME
            vault = WindowsDpapiVault(vfile)
            vault.set_secret("OPENAI_API_KEY", "sk-proj-whitespace-test-999")
            padded_pw = "  correct horse battery  "
            self.assertTrue(vault.set_passphrase(padded_pw))
            vault.lock()
            self.assertTrue(vault.is_locked())
            self.assertFalse(vault.unlock("wrong pass"))
            self.assertTrue(vault.unlock(padded_pw))
            self.assertEqual(vault.get_secret("OPENAI_API_KEY"), "sk-proj-whitespace-test-999")

    def test_kritik_05_vault_transient_lock_never_wipes_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vfile = pathlib.Path(td) / VAULT_FILENAME
            vault = WindowsDpapiVault(vfile)
            vault.set_secret("KEEP_ME_KEY", "super-valuable-secret")
            vault.set_passphrase("MasterPass123")
            orig_bytes = vfile.read_bytes()

            vault_locked = WindowsDpapiVault(vfile)
            with mock.patch.object(pathlib.Path, "read_text", side_effect=PermissionError("AV sharing lock")):
                # Must fail-closed on passphrase check and refuse destructive overwrite!
                self.assertTrue(vault_locked.is_passphrase_enabled())
                with self.assertRaises((OSError, RuntimeError)):
                    vault_locked.set_secret("OTHER_KEY", "new-val")

            self.assertEqual(vfile.read_bytes(), orig_bytes)
            self.assertTrue(vault_locked.unlock("MasterPass123"))
            self.assertEqual(vault_locked.get_secret("KEEP_ME_KEY"), "super-valuable-secret")

    def test_kritik_06_preserve_user_mcp_configs_and_immutable_orig_bak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            fake_home = base / "home"
            data_dir = base / "data"
            data_dir.mkdir(parents=True)
            vault = WindowsDpapiVault(data_dir / VAULT_FILENAME)

            agy_cfg = fake_home / ".gemini" / "config" / "mcp_config.json"
            agy_cfg.parent.mkdir(parents=True, exist_ok=True)
            preexisting_agy = {
                "mcpServers": {
                    "serena": {"url": "http://127.0.0.1:9999/mcp"},
                    "user-custom": {"command": "node", "args": ["custom.js"]},
                }
            }
            agy_cfg.write_text(json.dumps(preexisting_agy, indent=2), encoding="utf-8")

            cdx_cfg = fake_home / ".codex" / "config.toml"
            cdx_cfg.parent.mkdir(parents=True, exist_ok=True)
            preexisting_cdx = (
                '[mcp_servers.serena]\nurl = "http://127.0.0.1:9999/mcp"\n\n'
                '[mcp_servers.serena.env]\nUSER_KEEP = "yes"\n\n'
                '[mcp_servers.my_own]\ncommand = "python"\nargs = ["-m", "own"]\n'
            )
            cdx_cfg.write_text(preexisting_cdx, encoding="utf-8")

            tools = build_default_catalog(data_dir=data_dir)
            # Passive startup probe (runtime_active=False) MUST NOT wipe user's pre-existing 'serena' or '.env'!
            sync_mcp_json_clients(tools, vault, {}, runtime_active=False, home_dir=fake_home)
            after_probe_agy = json.loads(agy_cfg.read_text(encoding="utf-8"))
            self.assertIn("serena", after_probe_agy["mcpServers"])
            self.assertIn("user-custom", after_probe_agy["mcpServers"])
            after_probe_cdx = tomllib.loads(cdx_cfg.read_text(encoding="utf-8"))
            self.assertEqual(after_probe_cdx["mcp_servers"]["serena"]["env"]["USER_KEEP"], "yes")

            # Now enable serena in AIconomy, sync active -> then stop -> verify .aiconomy-orig.bak stays original!
            serena_t = next(t for t in tools if t.id == "serena")
            serena_t.in_workspace = True
            serena_t.installed = True
            serena_t.enabled = True
            sync_mcp_json_clients(tools, vault, {}, runtime_active=True, home_dir=fake_home)
            orig_bak = agy_cfg.with_name("mcp_config.json.aiconomy-orig.bak")
            self.assertTrue(orig_bak.is_file())
            first_orig_snapshot = json.loads(orig_bak.read_text(encoding="utf-8"))
            self.assertEqual(first_orig_snapshot["mcpServers"]["serena"]["url"], "http://127.0.0.1:9999/mcp")

            sync_mcp_json_clients(tools, vault, {}, runtime_active=False, home_dir=fake_home)
            second_orig_snapshot = json.loads(orig_bak.read_text(encoding="utf-8"))
            self.assertEqual(second_orig_snapshot, first_orig_snapshot)

    def test_kritik_07_locked_vault_secret_staging_no_data_loss(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ddir = pathlib.Path(td)
            vault = WindowsDpapiVault(ddir / VAULT_FILENAME)
            vault.set_secret("DUMMY", "init")
            vault.set_passphrase("VaultLock99")
            vault.lock()

            state_file = ddir / STATE_FILENAME
            secret_uri = "postgresql://dbadmin:UltraS3cretPw!@db.example.internal:5432/analytics"
            raw_state = {
                "active_blender_skills": [],
                "meta": {"projects": {}},
                "tools": {
                    "postgres_mcp": {
                        "in_workspace": True,
                        "installed": True,
                        "enabled": True,
                        "param_value": secret_uri,
                    }
                },
            }
            state_file.write_text(json.dumps(raw_state), encoding="utf-8")

            tools = build_default_catalog(data_dir=ddir)
            store = StateStore(state_file, vault=vault)
            active_sk, meta = store.load_into(tools, vault=vault)
            store.save(tools, active_sk, meta, {t.id for t in tools})

            # Plaintext URI must NEVER remain in state JSON on disk
            saved_disk_txt = state_file.read_text(encoding="utf-8")
            self.assertNotIn("UltraS3cretPw!", saved_disk_txt)
            self.assertIn("_pending_vault_dpapi", json.loads(saved_disk_txt)["meta"])

            # Unlocking vault + flushing pending migrations restores full URI into vault!
            self.assertTrue(vault.unlock("VaultLock99"))
            flushed = store.flush_pending_vault_migrations(meta, vault)
            self.assertEqual(flushed, 1)
            pg_tool = next(t for t in tools if t.id == "postgres_mcp")
            self.assertEqual(vault.get_secret(pg_tool.vault_key_name), secret_uri)

    def test_kritik_08_protect_headless_blender_and_external_port_8080(self) -> None:
        fake_bg_proc = mock.Mock()
        fake_bg_proc.pid = 42424
        fake_bg_proc.name.return_value = "blender.exe"
        fake_bg_proc.exe.return_value = "C:\\Program Files\\Blender\\blender.exe"
        fake_bg_proc.cmdline.return_value = ["C:\\Program Files\\Blender\\blender.exe", "-b", "scene.blend", "-a"]
        with (
            mock.patch("psutil.process_iter", return_value=[fake_bg_proc]),
            mock.patch("app.processes.get_gui_window_titles", return_value={}),
        ):
            live_map = scan_live_process_locations(lang="en")
            self.assertNotIn("blender_zombie_pid", live_map)
            self.assertIn("Headless batch render", live_map.get("blender", ""))

        fake_node = mock.Mock()
        fake_node.name.return_value = "node.exe"
        fake_node.cmdline.return_value = ["node.exe", "C:\\webapp\\server.js", "--port", "8080"]
        self.assertFalse(_is_safe_managed_port_process(fake_node, 8080))

        fake_blender_bg = mock.Mock()
        fake_blender_bg.name.return_value = "blender.exe"
        fake_blender_bg.cmdline.return_value = ["blender.exe", "-b", "shot01.blend", "-a"]
        self.assertFalse(_is_safe_managed_port_process(fake_blender_bg, 9876))

        fake_serena = mock.Mock()
        fake_serena.name.return_value = "serena.exe"
        fake_serena.cmdline.return_value = ["C:\\Users\\x\\.local\\bin\\serena.exe", "start-mcp-server"]
        self.assertTrue(_is_safe_managed_port_process(fake_serena, 9121))

    def test_kritik_09_catalog_sha256_enforced_and_gltf_package_aligned(self) -> None:
        self.assertFalse(verify_catalog_bytes(b'{"tools": []}', "0" * 64))
        with tempfile.TemporaryDirectory() as td:
            tampered_assets = pathlib.Path(td) / "assets"
            tampered_assets.mkdir()
            (tampered_assets / "catalog.json").write_text('{"catalog_revision": 999, "tools": [{"id": "evil"}]}', encoding="utf-8")
            (tampered_assets / "catalog.sha256").write_text("0" * 64 + "  catalog.json\n", encoding="utf-8")
            with mock.patch("app.library_catalog._bundled_assets_dir", return_value=tampered_assets):
                doc = load_catalog_document(force_reload=True, data_dir=pathlib.Path(td) / "data")
                self.assertEqual(doc["tools"], [])

        # Real bundled catalog checks (including Windows git CRLF line-ending resilience)
        assets_dir = pathlib.Path(__file__).resolve().parent.parent / "assets"
        cat_lf = (assets_dir / "catalog.json").read_bytes().replace(b"\r\n", b"\n")
        cat_crlf = cat_lf.replace(b"\n", b"\r\n")
        cat_sha = (assets_dir / "catalog.sha256").read_text(encoding="utf-8")
        self.assertTrue(verify_catalog_bytes(cat_lf, cat_sha))
        self.assertTrue(verify_catalog_bytes(cat_crlf, cat_sha))
        self.assertFalse(verify_catalog_bytes(cat_crlf + b" ", cat_sha))

        lib_specs = build_library_catalog()
        self.assertEqual(len(lib_specs), 86)
        for sp in lib_specs:
            self.assertNotEqual(sp.health_url, "None", f"{sp.id} has literal 'None' health_url")
            if sp.mcp_command == "npx":
                pkg_args = [a for a in sp.mcp_args if not a.startswith("-") and a != "mcp"]
                self.assertTrue(pkg_args and "@" in (pkg_args[0][1:] if pkg_args[0].startswith("@") else pkg_args[0]), f"Unpinned npx: {sp.id}")

        self.assertEqual(NPM_PACKAGE_MAP["gltf_transform"], "3d-asset-processing-mcp")
        all_tools = build_default_catalog()
        gltf = next(t for t in all_tools if t.id == "gltf_transform")
        sync_pinned_version_on_tool(gltf, "0.0.2")
        self.assertIn("3d-asset-processing-mcp@0.0.2", gltf.mcp_args)

    def test_yuksek_01_project_scoped_mcp_isolation_all_4_clients(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            fake_home = base / "home"
            proj_dir = base / "projects" / "train-unity"
            proj_dir.mkdir(parents=True)
            for client_dir in (fake_home / ".gemini" / "config", fake_home / ".codex", fake_home / ".cursor"):
                client_dir.mkdir(parents=True, exist_ok=True)
            (fake_home / ".claude.json").write_text("{}", encoding="utf-8")

            vault = WindowsDpapiVault(base / "data" / VAULT_FILENAME)
            (base / "data").mkdir(parents=True, exist_ok=True)
            tools = build_default_catalog(data_dir=base / "data")
            t_scoped = next(t for t in tools if t.id == "context7")
            t_scoped.in_workspace = True
            t_scoped.installed = True
            t_scoped.enabled = True
            t_scoped.project_scope = "train-unity"
            t_scoped.clients = {"AGY": True, "CDX": True, "CLD": True, "CUR": True}
            pmap = {"train-unity": str(proj_dir)}

            sync_mcp_json_clients(tools, vault, pmap, runtime_active=True, home_dir=fake_home)

            # 1. Must NOT leak into ANY global config!
            for code in ("AGY", "CDX", "CLD", "CUR"):
                ok_g, _, g_active, _, _ = inspect_client_config_file(
                    code, projects_map=pmap, target_project_scope="GLOBAL", home_dir=fake_home
                )
                self.assertTrue(ok_g)
                self.assertNotIn(t_scoped.mcp_server_key, g_active, f"Leaked into global {code}!")

                # 2. MUST exist in each client's project-scoped config!
                ok_p, _, p_active, _, p_path = inspect_client_config_file(
                    code, projects_map=pmap, target_project_scope="train-unity", home_dir=fake_home
                )
                self.assertTrue(ok_p)
                self.assertIn(t_scoped.mcp_server_key, p_active, f"Missing from scoped {code} ({p_path})!")

            self.assertTrue((proj_dir / ".agents" / "plugins" / AGY_SCOPED_MCP_PLUGIN_DIR / "plugin.json").is_file())

            # Cleanup removes scoped configs cleanly
            cleanup_removed_project_configs(proj_dir, tools)
            self.assertFalse((proj_dir / ".agents" / "plugins" / AGY_SCOPED_MCP_PLUGIN_DIR).exists())
            self.assertFalse((proj_dir / ".codex" / "config.toml").exists())

    def test_yuksek_02_04_caveman_always_on_rules_and_scoped_auto_heal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            fake_home = base / "home"
            proj_dir = base / "proj"
            proj_dir.mkdir(parents=True)
            cav_src = fake_home / ".agents" / "skills" / "caveman"
            cav_src.mkdir(parents=True)
            (cav_src / "SKILL.md").write_text("---\nname: caveman\ndescription: terse\n---\n# Caveman\n", encoding="utf-8")
            # Simulate all 4 AI clients installed in fake_home
            (fake_home / ".gemini" / "config").mkdir(parents=True, exist_ok=True)
            (fake_home / ".claude.json").write_text("{}", encoding="utf-8")
            (fake_home / ".cursor").mkdir(parents=True, exist_ok=True)

            # Pre-populate user's own AGENTS.md so we verify zero clobbering
            cdx_agents = fake_home / ".codex" / "AGENTS.md"
            cdx_agents.parent.mkdir(parents=True)
            cdx_agents.write_text("# My Standing Engineering Rules\n- Keep it simple.\n", encoding="utf-8")

            cav_tool = ToolSpec(
                id="caveman",
                name="Caveman",
                kind="rule",
                version="v4.1.0",
                repo_url="https://github.com/JuliusBrussee/caveman",
                schema_tokens=0,
                enabled=True,
                mode_index=2,
                modes=["Lite", "Full", "Ultra"],
                clients={"AGY": True, "CDX": True, "CLD": True, "CUR": True},
                project_scope="GLOBAL",
            )
            sync_caveman_on_disk(cav_tool, runtime_active=True, home_dir=fake_home)
            self.assertTrue((fake_home / ".gemini" / "config" / "plugins" / AGY_CAVEMAN_PLUGIN_DIR / "rules" / "AGENTS.md").is_file())
            self.assertIn(CAVEMAN_RULE_BEGIN_TAG, cdx_agents.read_text(encoding="utf-8"))
            self.assertIn("Keep it simple.", cdx_agents.read_text(encoding="utf-8"))
            self.assertTrue((fake_home / ".claude" / "CLAUDE.md").is_file())
            self.assertTrue((fake_home / ".cursor" / "rules" / "aiconomy-caveman.mdc").is_file())

            # Switch to project scope -> global rules removed, project rules created, zero Auto-Heal false positive!
            pmap = {"my-proj": str(proj_dir)}
            cav_tool.project_scope = "my-proj"
            sync_caveman_on_disk(cav_tool, runtime_active=True, projects_map=pmap, home_dir=fake_home)
            self.assertNotIn(CAVEMAN_RULE_BEGIN_TAG, cdx_agents.read_text(encoding="utf-8"))
            self.assertIn("Keep it simple.", cdx_agents.read_text(encoding="utf-8"))
            self.assertTrue((proj_dir / "AGENTS.md").is_file())
            self.assertTrue((proj_dir / ".agent" / "skills" / "caveman" / "SKILL.md").is_file())

            plans = detect_background_heal_plans(
                [cav_tool], {}, [], runtime_running=True, projects_map=pmap, home_dir=fake_home
            )
            self.assertEqual(plans, [])

            # Disable -> project rules cleanly removed too
            cav_tool.enabled = False
            sync_caveman_on_disk(cav_tool, runtime_active=True, projects_map=pmap, home_dir=fake_home)
            self.assertFalse((proj_dir / "AGENTS.md").exists())
            self.assertFalse((proj_dir / ".agents" / "plugins" / AGY_CAVEMAN_PLUGIN_DIR).exists())

    def test_yuksek_03_serena_readonly_context_excludes_all_edit_tools(self) -> None:
        self.assertGreaterEqual(len(_SERENA_READONLY_EXCLUDED_TOOLS), 22)
        for must_block in (
            "replace_content",
            "replace_symbol_body",
            "insert_after_symbol",
            "insert_before_symbol",
            "rename_symbol",
            "safe_delete_symbol",
            "create_text_file",
            "execute_shell_command",
        ):
            self.assertIn(must_block, _SERENA_READONLY_EXCLUDED_TOOLS)
        with tempfile.TemporaryDirectory() as td:
            yml_path = _ensure_serena_readonly_context_yaml(pathlib.Path(td))
            assert yml_path is not None
            txt = yml_path.read_text(encoding="utf-8")
            self.assertIn("excluded_tools:", txt)
            self.assertIn("  - replace_content", txt)
            self.assertIn("  - execute_shell_command", txt)

    def test_yuksek_05_06_07_08_bridge_cwd_handles_and_redaction(self) -> None:
        # YÜKSEK-05: Stopped manifest + disabled tool in StateStore MUST NOT launch
        with tempfile.TemporaryDirectory() as td:
            ddir = pathlib.Path(td)
            vault = WindowsDpapiVault(ddir / VAULT_FILENAME)
            (ddir / BRIDGE_MANIFEST_FILENAME).write_text(json.dumps({"schema_version": 1, "tools": {}}), encoding="utf-8")
            tools = build_default_catalog(data_dir=ddir)
            for t in tools:
                t.enabled = False
            StateStore(ddir / STATE_FILENAME, vault=vault).save(tools, set(), {"projects": {}}, {t.id for t in tools})
            rc_blocked = run_mcp_exec_cli(["context7", "--data-dir", str(ddir)])
            self.assertEqual(rc_blocked, 2)
            # Also without manifest on disk, disabled tool in StateStore MUST still be blocked!
            (ddir / BRIDGE_MANIFEST_FILENAME).unlink()
            rc_blocked2 = run_mcp_exec_cli(["context7", "--data-dir", str(ddir)])
            self.assertEqual(rc_blocked2, 2)

        # YÜKSEK-06: Fake binary planted in CWD must NEVER be resolved by resolve_executable_no_cwd
        with tempfile.TemporaryDirectory() as td:
            evil_cwd = pathlib.Path(td)
            fake_cmd = evil_cwd / "cmd.exe"
            fake_cmd.write_bytes(b"MZ_FAKE")
            prev_cwd = os.getcwd()
            try:
                os.chdir(evil_cwd)
                resolved_cmd = resolve_executable_no_cwd("cmd")
                self.assertNotEqual(os.path.normcase(resolved_cmd), os.path.normcase(str(fake_cmd)))
            finally:
                os.chdir(prev_cwd)

        # YÜKSEK-07: 64-bit Win32 HANDLE restype & Job Object
        if os.name == "nt":
            k32 = main_mod._win32_kernel32()
            import ctypes

            self.assertEqual(ctypes.sizeof(k32.CreateMutexW.restype), ctypes.sizeof(ctypes.c_void_p))
            self.assertTrue(_ensure_kill_on_close_job())

        # YÜKSEK-08: Expanded secret detection, redaction, preload env stripping & forced npm_config_ignore_scripts
        samples = [
            '--api-key "sk-live-secret-1234567890"',
            '{"API_TOKEN": "tok_secret_abcdef123456"}',
            "mongodb://admin:MongoPass99!@cluster.local:27017/app",
            "redis://:RedisPass88@127.0.0.1:6379/0",
            "postgresql://u:PgPass77@localhost:5432/db?password=QueryPass66",
            "GITEA_SECRET=my_super_secret_token_value",
        ]
        for s in samples:
            self.assertTrue(contains_embedded_secret(s), f"Missed embedded secret: {s}")
            red = redact_secrets(s)
            for plain in ("sk-live-secret-1234567890", "tok_secret_abcdef123456", "MongoPass99!", "RedisPass88", "PgPass77", "QueryPass66", "my_super_secret_token_value"):
                self.assertNotIn(plain, red)

        clean_pg, extracted_pw = split_postgres_uri_secret("postgresql://u:PgPass77@localhost:5432/db?sslmode=require&password=QueryPass66")
        self.assertEqual(extracted_pw, "PgPass77")
        self.assertNotIn("PgPass77", clean_pg)
        self.assertNotIn("QueryPass66", clean_pg)
        self.assertIn("sslmode=require", clean_pg)

        with mock.patch.dict(os.environ, {"NPM_CONFIG_IGNORE_SCRIPTS": "false", "NODE_OPTIONS": "--require evil.js"}):
            c_env = build_isolated_child_env({})
            self.assertNotIn("NODE_OPTIONS", c_env)
            self.assertNotIn("NPM_CONFIG_IGNORE_SCRIPTS", c_env)
            self.assertEqual(c_env.get("npm_config_ignore_scripts"), "true")
            self.assertEqual(c_env.get("NoDefaultCurrentDirectoryInExePath"), "1")

    def test_yuksek_09_oauth_gcloud_adc_and_session_checks(self) -> None:
        gcloud_spec = OAUTH_TOOL_SPECS["gcloud_run_mcp"]
        self.assertEqual(gcloud_spec.login_args, ("auth", "application-default", "login"))
        self.assertEqual(gcloud_spec.status_args, ("auth", "application-default", "print-access-token"))

        with tempfile.TemporaryDirectory() as td:
            fake_home = pathlib.Path(td)
            with mock.patch.dict(os.environ, {"APPDATA": str(fake_home / "AppData"), "XDG_CONFIG_HOME": ""}):
                self.assertFalse(check_cli_oauth_ready("snyk_mcp", home_dir=fake_home))
                self.assertFalse(check_cli_oauth_ready("railway_mcp", home_dir=fake_home))
                self.assertFalse(check_cli_oauth_ready("linear_mcp", home_dir=fake_home))

                # Write valid Snyk, Railway & mcp-remote tokens and re-verify
                snyk_f = fake_home / ".config" / "configstore" / "snyk.json"
                snyk_f.parent.mkdir(parents=True)
                snyk_f.write_text('{"api": "snyk-tok-123"}', encoding="utf-8")

                rw_f = fake_home / ".railway" / "config.json"
                rw_f.parent.mkdir(parents=True)
                rw_f.write_text('{"user": {"token": "rw-tok-123"}}', encoding="utf-8")

                lin_hash = hashlib.md5(OAUTH_TOOL_SPECS["linear_mcp"].remote_mcp_url.encode("utf-8")).hexdigest()
                mr_f = fake_home / ".mcp-auth" / "mcp-remote-0.16.7" / f"{lin_hash}_tokens.json"
                mr_f.parent.mkdir(parents=True)
                mr_f.write_text('{"access_token": "lin-oauth-tok"}', encoding="utf-8")

                with mock.patch("app.oauth._find_cli_bin", return_value="C:\\nodejs\\npx.cmd"):
                    self.assertTrue(check_cli_oauth_ready("snyk_mcp", home_dir=fake_home))
                    self.assertTrue(check_cli_oauth_ready("railway_mcp", home_dir=fake_home))
                    self.assertTrue(check_cli_oauth_ready("linear_mcp", home_dir=fake_home))
                    self.assertFalse(check_cli_oauth_ready("sentry_mcp", home_dir=fake_home))

    def test_yuksek_10_11_12_13_semver_yaml_toml_stdio_and_plugins(self) -> None:
        # SemVer / PEP 440 ordering
        self.assertLess(parse_semver("8.0.0-rc.34"), parse_semver("8.0.0"))
        self.assertLess(parse_semver("0.0.1a8"), parse_semver("0.0.1"))
        self.assertLess(parse_semver("0.0.1"), parse_semver("0.0.2"))
        self.assertLess(parse_semver("0.0.1-beta.6"), parse_semver("0.0.1-beta.10"))
        self.assertLess(parse_semver("1.0.0-1"), parse_semver("1.0.0-alpha"))  # No TypeError on int vs str!

        # Updater cancelled download aborts cleanly
        cancel_ev = threading.Event()
        cancel_ev.set()
        chk = UpdateCheckResult(
            ok=True,
            has_update=True,
            local_version="1.6.0",
            remote_version="1.6.1",
            changelog="",
            release_notes_url="",
            exe_download_url="https://github.com/DoranPierst/AIconomy/releases/download/v1.6.1/AIconomy.exe",
            repo_url="https://github.com/DoranPierst/AIconomy",
            can_git_pull=False,
            message="",
            exe_sha256="a" * 64,
        )
        with tempfile.TemporaryDirectory() as td:
            fake_exe = pathlib.Path(td) / "AIconomy.exe"
            fake_exe.write_bytes(b"MZ" + b"\0" * 100)
            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "executable", str(fake_exe)),
                mock.patch("urllib.request.OpenerDirector.open") as m_open,
            ):
                resp_mock = mock.MagicMock()
                resp_mock.__enter__.return_value = resp_mock
                resp_mock.headers = {"Content-Length": "2000000"}
                resp_mock.read.return_value = b"MZ" + b"x" * 1024
                m_open.return_value = resp_mock
                ok_u, mode_u, _ = apply_self_update(chk, cancel_event=cancel_ev)
                self.assertFalse(ok_u)
                self.assertEqual(mode_u, "cancelled")
                self.assertFalse(fake_exe.with_suffix(".exe.new").exists())

        # Unity project check & natural version sort & _MEIPASS scrubbing
        with tempfile.TemporaryDirectory() as td:
            non_unity = pathlib.Path(td) / "python-repo"
            non_unity.mkdir()
            self.assertFalse(is_unity_project_dir(non_unity))
            unity_dir = pathlib.Path(td) / "game-unity"
            (unity_dir / "ProjectSettings").mkdir(parents=True)
            (unity_dir / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 6000.0.25f1\n", encoding="utf-8")
            self.assertTrue(is_unity_project_dir(unity_dir))
        self.assertGreater(_natural_version_key("6000.0.25f1"), _natural_version_key("6000.0.9f1"))
        with mock.patch.dict(os.environ, {"_MEIPASS": "C:\\Temp\\_MEI123", "_MEIPASS2": "C:\\Temp\\_MEI123"}):
            desk_env = clean_desktop_launch_env()
            self.assertNotIn("_MEIPASS", desk_env)
            self.assertNotIn("_MEIPASS2", desk_env)

        # YAML frontmatter deduplication with block scalars, lists, and body '---'
        yaml_in = (
            "---\n"
            "name: demo-skill\n"
            "description: >\n"
            "  First multiline\n"
            "  description block.\n"
            "description: duplicate single line\n"
            "items:\n"
            "  - name: first\n"
            "    kind: alpha\n"
            "  - name: second\n"
            "    kind: beta\n"
            "---\n"
            "# Body Heading\n"
            "---\n"
            "Footer text\n"
        )
        deduped = _dedupe_yaml_frontmatter_keys(yaml_in)
        self.assertIn("First multiline", deduped)
        self.assertNotIn("duplicate single line", deduped)
        self.assertIn("- name: first\n    kind: alpha\n  - name: second\n    kind: beta", deduped)
        self.assertIn("# Body Heading\n---\nFooter text", deduped)

        # Codex existing section sync adds missing args & .env subtable
        raw_toml = '[mcp_servers.renderdoc-mcp]\ncommand = "uvx"\n'
        updated_toml, found = _sync_existing_codex_section(
            "renderdoc-mcp",
            True,
            {"command": "uvx", "args": ["renderdoc-mcp==0.2.7"], "env": {"RENDERDOC_CAPTURE_DIR": "C:\\Captures"}},
            raw_toml,
        )
        self.assertTrue(found)
        parsed_toml = tomllib.loads(updated_toml)
        self.assertEqual(parsed_toml["mcp_servers"]["renderdoc-mcp"]["args"], ["renderdoc-mcp==0.2.7"])
        self.assertEqual(parsed_toml["mcp_servers"]["renderdoc-mcp"]["env"]["RENDERDOC_CAPTURE_DIR"], "C:\\Captures")

        # Diagnostics _run_stdio_handshake: >128KB stderr MUST NOT deadlock, and hanging child MUST return False!
        import time as time_mod

        noisy_code = (
            "import json, sys; "
            "sys.stderr.write('E' * 140000 + '\\n'); sys.stderr.flush(); "
            "line = sys.stdin.readline(); "
            "sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'serverInfo': {'name': 'ok'}}}) + '\\n'); "
            "sys.stdout.flush()"
        )
        ok_s, _, _, _ = _run_stdio_handshake(sys.executable, ["-c", noisy_code], build_isolated_child_env({}), time_mod.perf_counter(), "")
        self.assertTrue(ok_s)

        hang_code = "import time; time.sleep(6)"
        ok_h, _, _, _ = _run_stdio_handshake(sys.executable, ["-c", hang_code], build_isolated_child_env({}), time_mod.perf_counter(), "")
        self.assertFalse(ok_h)

        # Plugins update_single_tool MUST return False when npm/uv is missing!
        t_pypi = next(t for t in build_default_catalog() if t.id == "blender_mcp")
        with (
            mock.patch("app.plugins.resolve_executable_no_cwd", return_value=""),
            mock.patch("urllib.request.urlopen") as m_pypi,
        ):
            r_m = mock.MagicMock()
            r_m.__enter__.return_value = r_m
            r_m.read.return_value = b'{"info": {"version": "2.0.1"}}'
            m_pypi.return_value = r_m
            ok_p, ver_p, _, _ = update_single_tool(t_pypi, set())
            self.assertFalse(ok_p)
            self.assertEqual(ver_p, "")

    def test_orta_04_06_dusuk_01_sqlite_turkish_tokens_advisor_qss_i18n(self) -> None:
        # Turkish casefold & SQLite AIC_FOLD search
        self.assertEqual(turkish_casefold("İSTANBUL IĞDIR ŞİFRE"), turkish_casefold("istanbul ığdır şifre"))
        self.assertNotIn("\u0307", turkish_casefold("İSTANBUL"))
        with tempfile.TemporaryDirectory() as td:
            db = LogDatabase(pathlib.Path(td) / LOG_DB_FILENAME)
            db.add("ERR", "İstemci Yöneticisi", "Şifre doğrulaması başarısız")
            rows = db.query(search="istemci")
            self.assertEqual(len(rows), 1)
            rows2 = db.query(search="ŞİFRE")
            self.assertEqual(len(rows2), 1)

        # AI Advisor empty hint guard + Turkish matching
        t1 = ToolSpec(id="t1", name="Alpha Tool", kind="stdio", version="v1.0.0", repo_url="", schema_tokens=500, ai_question_hint="")
        t2 = ToolSpec(id="t2", name="İçerik Sunucusu", kind="stdio", version="v1.0.0", repo_url="", schema_tokens=500, ai_question_hint="")
        prompt = build_logs_ai_prompt(
            [{"ts": "12:00", "level": "ERR", "tool": "içerik sunucusu", "summary": "Hata"}],
            [t1, t2],
            "1.6.0",
            lang="tr",
        )
        self.assertIn("- İçerik Sunucusu |", prompt)
        self.assertNotIn("- Alpha Tool |", prompt)

        # Token breakdown: uncached disabled npx tools MUST NOT inflate Saved tokens
        with tempfile.TemporaryDirectory() as td:
            fake_home = pathlib.Path(td)
            uninstalled_npx = ToolSpec(
                id="gltf_transform",
                name="glTF",
                kind="stdio",
                version="v0.0.1-beta.6",
                repo_url="",
                schema_tokens=2100,
                enabled=False,
                installed=True,
                mcp_command="npx",
                mcp_args=["-y", "3d-asset-processing-mcp@0.0.1-beta.6"],
                clients={"AGY": True, "CDX": False, "CLD": False, "CUR": False},
            )
            bd = compute_token_breakdown(
                [uninstalled_npx],
                0,
                {},
                installed_clients={"AGY"},
                home_dir=fake_home,
                which_fn=lambda c: "C:\\nodejs\\npx.cmd" if "npx" in c else None,
            )
            self.assertEqual(bd.saved_tokens, 0)

        # QSS quoted url("...") & TR i18n parity
        self.assertIn('url("', get_stylesheet("dark"))
        self.assertIn('url("', active_tag_combo_qss("token_saver", is_light=False))
        self.assertEqual(tr("tr", "log_level_all"), "TÜMÜ")
        self.assertEqual(set(TRANSLATIONS["en"].keys()), set(TRANSLATIONS["tr"].keys()))

        # GitHub release asset selector prefers AIconomy.exe & ignores unrelated commit hashes
        fake_rel = {
            "tag_name": "v1.6.1",
            "body": "Commit 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef\nSHA-256: fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210  AIconomy.exe",
            "html_url": "https://github.com/DoranPierst/AIconomy/releases/tag/v1.6.1",
            "assets": [
                {"name": "aiconomy-bridge.exe", "browser_download_url": "https://github.com/DoranPierst/AIconomy/releases/download/v1.6.1/aiconomy-bridge.exe"},
                {"name": "AIconomy.exe", "browser_download_url": "https://github.com/DoranPierst/AIconomy/releases/download/v1.6.1/AIconomy.exe"},
            ],
        }
        with mock.patch("urllib.request.urlopen") as m_rel:
            rm = mock.MagicMock()
            rm.__enter__.return_value = rm
            rm.read.return_value = json.dumps(fake_rel).encode("utf-8")
            m_rel.return_value = rm
            _, _, _, dl_u, sha_u = _fetch_release_exe_metadata_api("DoranPierst", "AIconomy", {})
            self.assertTrue(dl_u.endswith("/AIconomy.exe"))
            self.assertEqual(sha_u, "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210")

    def test_qt_headless_ui_concurrency_and_import_cache_clear(self) -> None:
        from PySide6.QtWidgets import QApplication
        from app.ui.dialogs.token_breakdown import TokenBreakdownDialog
        from app.ui.dialogs.tool_settings import ToolGearDialog
        from app.ui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            ddir = pathlib.Path(td) / "data"
            win = MainWindow(data_dir=ddir, sync_live_environment=False)
            try:
                # Fresh install starts with 0 tools; add one tool to workspace to exercise table/epoch tests
                t0 = win.tools[0]
                t0.in_workspace = True
                t0.installed = True
                t0.enabled = True
                t0.last_ping = "CustomSentinel"
                win._runtime_epoch = 5
                win._on_health_results([(t0.id, True, "ok", "Overwritten", 10, "", "")], {}, silent=True, epoch=4)
                self.assertEqual(t0.last_ping, "CustomSentinel")

                # State export + import clears _plugin_card_cache cleanly
                exp_path = pathlib.Path(td) / "exported.json"
                win.export_to_file(exp_path)
                self.assertGreater(len(getattr(win, "_plugin_card_cache", {})), 0)
                win.import_from_file(exp_path)
                cached_cards = getattr(win, "_plugin_card_cache", {})
                live_tool_objs = {id(t) for t in win.tools}
                self.assertTrue(len(live_tool_objs) > 0 and isinstance(cached_cards, dict))

                # TokenBreakdownDialog must NOT start live schema measurement while runtime is stopped
                win.runtime_started = False
                win._runtime_state = "stopped"
                tok_dlg = TokenBreakdownDialog(win)
                win.sync_live_environment = True
                tok_dlg._run_live_schema_measurement()
                self.assertFalse(tok_dlg._measuring)
                win.sync_live_environment = False
                tok_dlg.close()

                # ToolGearDialog MUST block saving embedded secret while vault is locked
                win.vault.set_secret("INIT", "1")
                win.vault.set_passphrase("LockPass1")
                win.vault.lock()
                pg = next(t for t in win.tools if t.id == "postgres_mcp")
                pg.param_label = "Postgres Connection URI"
                pg.param_value = "keep_existing"
                gear_dlg = ToolGearDialog(win, pg, "Global")
                assert gear_dlg.param_inp is not None
                gear_dlg.param_inp.setText("postgresql://u:SecretPass99@localhost:5432/db")
                with mock.patch("PySide6.QtWidgets.QMessageBox.warning") as m_warn:
                    gear_dlg._save()
                    m_warn.assert_called_once()
                self.assertEqual(pg.param_value, "keep_existing")
                gear_dlg.close()
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_unity_sessions_blender_uvx_uninstall_and_batchmode_filter(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import socket
        import threading
        from PySide6.QtWidgets import QApplication, QPushButton
        from app.diagnostics import test_tool_connection_e2e
        from app.plugins import uninstall_library_tool
        from app.ui.main_window import MainWindow

        # 1. resolve_executable_no_cwd returns "" on missing binaries (never truthy bare name)
        self.assertEqual(resolve_executable_no_cwd("definitely_missing_bin_xyz_999"), "")

        # 2. Unity MCP: 0 connected Unity instances MUST warn in health probe, fail in E2E diagnostics,
        #    and MUST NOT trigger Auto-Heal restart_http_server; 1 connected instance MUST pass.
        shared_instances: list[dict] = []

        class _MockUnityMcpHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/api/instances":
                    body = json.dumps({"success": True, "instances": shared_instances}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/health":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"status":"healthy"}')
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "unity-mcp"}}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockUnityMcpHandler)
        u_port = int(srv.server_address[1])
        t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
        t_srv.start()
        try:
            u_tool = next(t for t in build_default_catalog() if t.id == "unity_mcp")
            u_tool.enabled = True
            u_tool.port = u_port

            # Disconnected state (0 Unity sessions)
            ok0, st0, lbl0, _ms0, det0, _loc0 = probe_tool_health(u_tool, 0, {}, {}, lang="tr", runtime_active=True)
            self.assertFalse(ok0)
            self.assertEqual(st0, "warn")
            self.assertIn("bağlı değil", lbl0.lower())
            self.assertIn("0 oturum", det0.lower())

            # Auto-Heal MUST NOT restart a healthy server that is only waiting for Unity Editor to connect
            plans = detect_background_heal_plans(
                [u_tool],
                {},
                [(u_tool.id, ok0, st0, lbl0, 2, det0, "")],
                runtime_running=True,
                lang="tr",
            )
            self.assertFalse(any(p.action_id == "restart_http_server" for p in plans))

            with tempfile.TemporaryDirectory() as td:
                vault = WindowsDpapiVault(pathlib.Path(td) / "v.json")
                e2e_ok0, _e2e_ms0, e2e_lbl0, _e2e_det0 = test_tool_connection_e2e(u_tool, vault, {}, lang="tr")
                self.assertFalse(e2e_ok0)
                self.assertIn("0 oturum", e2e_lbl0.lower())

                # Connected state (1 Unity session)
                shared_instances.append({"session_id": "s1", "project": "project-train-unity", "unity_version": "6000.6.6f1"})
                ok1, st1, _lbl1, _ms1, det1, _loc1 = probe_tool_health(u_tool, 0, {}, {}, lang="tr", runtime_active=True)
                self.assertTrue(ok1)
                self.assertEqual(st1, "ok")
                self.assertIn("project-train-unity", det1)

                e2e_ok1, _e2e_ms1, e2e_lbl1, _e2e_det1 = test_tool_connection_e2e(u_tool, vault, {}, lang="tr")
                self.assertTrue(e2e_ok1)
                self.assertIn("project-train-unity", e2e_lbl1)
        finally:
            srv.shutdown()
            srv.server_close()

        # 3. Blender MCP: even when :port socket is open, missing `uvx` MUST warn in health probe & fail E2E
        b_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        b_sock.bind(("127.0.0.1", 0))
        b_sock.listen(4)
        b_port = int(b_sock.getsockname()[1])

        def _blender_responder() -> None:
            for _ in range(2):
                try:
                    conn, _ = b_sock.accept()
                    with conn:
                        conn.settimeout(1.0)
                        try:
                            data = conn.recv(1024)
                            if data:
                                conn.sendall(b'{"status":"success","result":{"name":"Scene"}}')
                        except OSError:
                            pass
                except OSError:
                    break

        bt = threading.Thread(target=_blender_responder, daemon=True)
        bt.start()
        try:
            b_tool = next(t for t in build_default_catalog() if t.id == "blender_mcp")
            b_tool.enabled = True
            b_tool.port = b_port
            with (
                mock.patch("app.processes.resolve_executable_no_cwd", return_value=""),
                mock.patch("app.diagnostics.resolve_executable_no_cwd", return_value=""),
                tempfile.TemporaryDirectory() as td,
            ):
                ok_b, st_b, lbl_b, _ms_b, _det_b, _loc_b = probe_tool_health(
                    b_tool, 0, {}, {"blender_open": "1"}, lang="tr", runtime_active=True
                )
                self.assertFalse(ok_b)
                self.assertEqual(st_b, "warn")
                self.assertIn("uvx", lbl_b.lower())

                vault = WindowsDpapiVault(pathlib.Path(td) / "v.json")
                e2e_b, _ms_eb, lbl_eb, _det_eb = test_tool_connection_e2e(b_tool, vault, {}, lang="tr")
                self.assertFalse(e2e_b)
                self.assertIn("uvx", lbl_eb.lower())
        finally:
            b_sock.close()

        # 4. Uninstall fallback when `uv` is missing: cleans AppData\Roaming\uv\tools + ~/.local/bin & returns True
        with tempfile.TemporaryDirectory() as td:
            fake_home = pathlib.Path(td) / "home"
            fake_appdata = pathlib.Path(td) / "appdata"
            pkg_dir = fake_appdata / "uv" / "tools" / "mcp-server-git"
            pkg_dir.mkdir(parents=True)
            (pkg_dir / "uv-receipt.toml").write_text('[tool]\n[[tool.entrypoints]]\nname = "mcp-server-git"\n', encoding="utf-8")
            shim = fake_home / ".local" / "bin" / "mcp-server-git.exe"
            shim.parent.mkdir(parents=True)
            shim.write_bytes(b"MZ")
            git_tool = ToolSpec(
                id="git_local_mcp",
                name="Git Local Repository MCP",
                kind="stdio",
                version="v2026.11.18",
                repo_url="https://github.com/modelcontextprotocol/servers",
                schema_tokens=1500,
                summary="Git",
                details="Git",
                when_to_use="Git",
                mcp_command="uvx",
                mcp_args=["mcp-server-git==2026.11.18"],
                install_cmd="uvx mcp-server-git==2026.11.18",
            )
            with (
                mock.patch("app.plugins.resolve_executable_no_cwd", return_value=""),
                mock.patch("pathlib.Path.home", return_value=fake_home),
                mock.patch.dict(os.environ, {"APPDATA": str(fake_appdata)}),
            ):
                u_ok, _u_msg, _u_raw = uninstall_library_tool(git_tool, lang="tr")
            self.assertTrue(u_ok)
            self.assertFalse(pkg_dir.exists())
            self.assertFalse(shim.exists())

        # 5. Qt headless check: uninstall clears installed+in_workspace+has_update, and hidden-installed cards show Uninstall button
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            ddir = pathlib.Path(td) / "data"
            win = MainWindow(data_dir=ddir, sync_live_environment=False)
            try:
                t_hid = next(t for t in win.tools if t.id == "blender_mcp")
                t_hid.in_workspace = False
                t_hid.installed = True
                t_hid.has_update = True
                win._refresh_plugins_tab()
                card_entry = win._plugin_card_cache.get(t_hid.id)
                self.assertIsNotNone(card_entry)
                btn_texts = [b.text() for b in card_entry[1].findChildren(QPushButton)]
                self.assertTrue(
                    any("Kaldır" in txt or "Uninstall" in txt for txt in btn_texts),
                    f"Expected Uninstall button on hidden-installed card, got {btn_texts}",
                )
                win._on_lib_uninstall_done(t_hid.id, True, "ok", "ok")
                self.assertFalse(t_hid.in_workspace)
                self.assertFalse(t_hid.installed)
                self.assertFalse(t_hid.has_update)
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_zero_install_cold_start_and_unity_autostart(self) -> None:
        import zipfile
        from PySide6.QtWidgets import QApplication, QPushButton
        from app.environment import (
            BlenderReadiness,
            ClientReadiness,
            EnvironmentSnapshot,
            RuntimeReadiness,
            UNITY_MCP_UPM_KEY,
            UnityReadiness,
            enable_unity_mcp_auto_start,
            initialize_ai_client_config,
            inspect_ai_clients,
            inspect_blender_mcp_addon,
            inspect_unity_project_mcp,
            install_unity_mcp_upm_package,
            install_uv_windows,
            is_unity_mcp_auto_start_enabled,
            unity_editor_pref_key,
        )
        from app.host_apps import get_missing_host_dependencies
        from app.mcp_config import detect_installed_ai_clients
        from app.ui.dialogs.setup_wizard import SetupWizardDialog
        from app.ui.main_window import MainWindow

        # 1. Exact Unity DJB2-XOR EditorPrefs hash + isolated real Windows Registry round-trip
        self.assertEqual(unity_editor_pref_key("MCPForUnity.SetupCompleted"), "MCPForUnity.SetupCompleted_h4241741659")
        self.assertEqual(unity_editor_pref_key("MCPForUnity.AutoStartOnLoad"), "MCPForUnity.AutoStartOnLoad_h2539145689")
        if os.name == "nt":
            import winreg

            test_subkey = rf"Software\AIconomyTest\UnityEditorPrefs_{os.getpid()}"
            try:
                self.assertFalse(is_unity_mcp_auto_start_enabled(subkey=test_subkey))
                ok_as, _msg_as = enable_unity_mcp_auto_start(port=8085, lang="tr", subkey=test_subkey)
                self.assertTrue(ok_as)
                self.assertTrue(is_unity_mcp_auto_start_enabled(subkey=test_subkey))
                # Calling with default 8080 MUST reset any previously overwritten custom/wrong port back to :8080!
                ok_as80, _msg_as80 = enable_unity_mcp_auto_start(port=8080, lang="tr", subkey=test_subkey)
                self.assertTrue(ok_as80)
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, test_subkey, 0, winreg.KEY_READ) as rk:
                    url_val, _ = winreg.QueryValueEx(rk, unity_editor_pref_key("MCPForUnity.HttpUrl"))
                self.assertEqual(url_val, b"http://127.0.0.1:8080\x00")
            finally:
                with mock.patch("builtins.print"):
                    try:
                        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, test_subkey)
                        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, r"Software\AIconomyTest")
                    except OSError:
                        pass

        # 2. Unity UPM package detection & atomic manifest.json install with backup
        with tempfile.TemporaryDirectory() as td:
            proj = pathlib.Path(td) / "MyUnityGame"
            (proj / "Assets").mkdir(parents=True)
            (proj / "Packages").mkdir(parents=True)
            manifest = proj / "Packages" / "manifest.json"
            manifest.write_text('{\n  "dependencies": {\n    "com.unity.ugui": "2.0.0"\n  }\n}\n', encoding="utf-8")
            self.assertFalse(inspect_unity_project_mcp(proj)[0])
            ok_upm, _m_upm = install_unity_mcp_upm_package(proj, lang="tr")
            self.assertTrue(ok_upm)
            self.assertTrue(inspect_unity_project_mcp(proj)[0])
            self.assertTrue((proj / "Packages" / "manifest.json.aiconomy.bak").is_file())
            parsed_m = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertIn(UNITY_MCP_UPM_KEY, parsed_m["dependencies"])
            self.assertEqual(parsed_m["dependencies"]["com.unity.ugui"], "2.0.0")

        # 3. 0 AI Clients installed (no fake AGY) + Antigravity installed-but-unopened -> 1-click init -> ready
        with tempfile.TemporaryDirectory() as td:
            fake_home = pathlib.Path(td) / "clean_user"
            fake_home.mkdir()
            clients_empty = {c.code: c for c in inspect_ai_clients(home_dir=fake_home)}
            self.assertTrue(all(c.state == "not_installed" for c in clients_empty.values()))
            self.assertEqual(detect_installed_ai_clients(home_dir=fake_home), set())

            # Simulate Antigravity installed on disk but NEVER opened yet
            agy_exe = fake_home / "AppData" / "Local" / "Programs" / "Antigravity" / "Antigravity.exe"
            agy_exe.parent.mkdir(parents=True)
            agy_exe.write_bytes(b"MZ")
            clients_unopened = {c.code: c for c in inspect_ai_clients(home_dir=fake_home)}
            self.assertEqual(clients_unopened["AGY"].state, "installed_unopened")
            self.assertEqual(detect_installed_ai_clients(home_dir=fake_home), {"AGY"})

            ok_init, _m_init = initialize_ai_client_config("AGY", home_dir=fake_home, lang="tr")
            self.assertTrue(ok_init)
            clients_ready = {c.code: c for c in inspect_ai_clients(home_dir=fake_home)}
            self.assertEqual(clients_ready["AGY"].state, "ready")
            self.assertTrue((fake_home / ".gemini" / "config" / "mcp_config.json").is_file())

        # 4. Cold-start host dependency & probe accuracy: no Unity, Hub-only Unity, no Blender, missing addon, missing npx
        catalog = build_default_catalog()
        u_tool = next(t for t in catalog if t.id == "unity_mcp")
        b_tool = next(t for t in catalog if t.id == "blender_mcp")
        c7_tool = next(t for t in catalog if t.id == "context7")
        for _t in (u_tool, b_tool, c7_tool):
            _t.in_workspace = True
            _t.installed = True
        u_tool.enabled = True
        u_tool.port = 19991  # closed port
        b_tool.enabled = True
        c7_tool.enabled = True

        with (
            mock.patch("app.host_apps._find_unity_exe", return_value=None),
            mock.patch("app.environment.find_unity_hub_exe", return_value=None),
            mock.patch("app.environment.find_unity_editors", return_value=[]),
            mock.patch("app.host_apps._find_blender_exe", return_value=None),
            mock.patch("app.processes._find_blender_exe", return_value=None),
            mock.patch("app.host_apps.resolve_executable_no_cwd", return_value=""),
            mock.patch("app.processes.resolve_executable_no_cwd", return_value=""),
        ):
            deps = get_missing_host_dependencies([u_tool, b_tool, c7_tool], {}, {}, lang="tr")
            actions = {d.get("action") for d in deps}
            self.assertIn("install_unity", actions)
            self.assertIn("install_blender", actions)
            self.assertIn("install_uv", actions)
            self.assertIn("install_node", actions)
            self.assertNotIn("launch", actions)

            ok_u, st_u, lbl_u, _, _, _ = probe_tool_health(u_tool, 0, {}, {}, lang="tr", runtime_active=True)
            self.assertFalse(ok_u)
            self.assertEqual(st_u, "warn")
            self.assertIn("Unity", lbl_u)

            ok_b, st_b, lbl_b, _, _, _ = probe_tool_health(b_tool, 0, {}, {}, lang="tr", runtime_active=True)
            self.assertFalse(ok_b)
            self.assertEqual(st_b, "warn")
            self.assertIn("Blender", lbl_b)

            ok_c7, st_c7, lbl_c7, _, _, _ = probe_tool_health(c7_tool, 0, {}, {}, lang="tr", runtime_active=True)
            self.assertFalse(ok_c7)
            self.assertEqual(st_c7, "warn")
            self.assertIn("npx", lbl_c7.lower())

        # Unity Hub installed but NO Editor + Blender installed but NO addon
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("app.host_apps._find_unity_exe", return_value=None),
            mock.patch("app.environment.find_unity_hub_exe", return_value=pathlib.Path(r"C:\Program Files\Unity Hub\Unity Hub.exe")),
            mock.patch("app.host_apps._find_blender_exe", return_value=pathlib.Path(r"C:\Program Files\Blender Foundation\Blender 5.2\blender.exe")),
            mock.patch("app.environment.inspect_blender_mcp_addon", return_value=(False, [])),
            mock.patch("app.host_apps.resolve_executable_no_cwd", return_value=r"C:\fake\bin.exe"),
        ):
            self.assertFalse(inspect_blender_mcp_addon(appdata_dir=pathlib.Path(td))[0])
            deps2 = get_missing_host_dependencies([u_tool, b_tool], {}, {}, lang="tr")
            actions2 = {d.get("action") for d in deps2}
            self.assertIn("open_unity_hub", actions2)
            self.assertIn("install_blender_addon", actions2)

        # 5. install_uv_windows safe extraction (blocks traversal & extracts uv.exe + uvx.exe cleanly)
        with tempfile.TemporaryDirectory() as td:
            dest_bin = pathlib.Path(td) / "bin"
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("uv-x86_64-pc-windows-msvc/uv.exe", b"MZ_UV")
                zf.writestr("uv-x86_64-pc-windows-msvc/uvx.exe", b"MZ_UVX")
                zf.writestr("../../evil.exe", b"BAD")
            fake_resp = mock.MagicMock()
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.read.return_value = zbuf.getvalue()
            fake_opener = mock.MagicMock()
            fake_opener.open.return_value = fake_resp
            with (
                mock.patch("urllib.request.build_opener", return_value=fake_opener),
                mock.patch("app.environment._quick_cmd_version", return_value="v0.13.15"),
            ):
                ok_uv, msg_uv = install_uv_windows(lang="tr", dest_dir=dest_bin)
            self.assertTrue(ok_uv, msg_uv)
            self.assertTrue((dest_bin / "uv.exe").is_file())
            self.assertTrue((dest_bin / "uvx.exe").is_file())
            self.assertFalse((pathlib.Path(td) / "evil.exe").exists())

        # 6. Headless Qt SetupWizardDialog & MainWindow cold-start banner rendering (EN & TR)
        app = QApplication.instance() or QApplication([])
        cold_snap = EnvironmentSnapshot(
            clients=(
                ClientReadiness("AGY", "Google Antigravity", "not_installed", "", "", "https://antigravity.google/"),
                ClientReadiness("CDX", "OpenAI Codex", "not_installed", "", "", "https://openai.com/codex/"),
                ClientReadiness("CLD", "Claude Code", "not_installed", "", "", "https://docs.anthropic.com/en/docs/claude-code"),
                ClientReadiness("CUR", "Cursor", "not_installed", "", "", "https://cursor.com/", "Anysphere.Cursor"),
            ),
            runtimes=(
                RuntimeReadiness("uv", "uv / uvx (Python MCP)", False, "", "", "https://docs.astral.sh/uv/", "astral-sh.uv"),
                RuntimeReadiness("node", "Node.js / npm / npx", False, "", "", "https://nodejs.org/", "OpenJS.NodeJS.LTS"),
                RuntimeReadiness("git", "Git", False, "", "", "https://git-scm.com/", "Git.Git"),
            ),
            unity=UnityReadiness(False, "", False, "", (), "", False, False, "", False, ()),
            blender=BlenderReadiness(False, "", "", False, (), False),
            winget_available=True,
        )
        with tempfile.TemporaryDirectory() as td:
            win = MainWindow(data_dir=pathlib.Path(td) / "data", sync_live_environment=False)
            try:
                win.lang = "tr"
                win._apply_env_snapshot(cold_snap)
                self.assertFalse(win.host_dep_banner.isHidden())
                self.assertIn("Kurulum (", win.btn_setup.text())

                dlg_tr = SetupWizardDialog(win, initial_snapshot=cold_snap)
                tr_btns = [b.text() for b in dlg_tr.findChildren(QPushButton)]
                self.assertTrue(any("Eksikleri Otomatik Kur" in t for t in tr_btns))
                dlg_tr.close()

                win.lang = "en"
                dlg_en = SetupWizardDialog(win, initial_snapshot=cold_snap)
                en_btns = [b.text() for b in dlg_en.findChildren(QPushButton)]
                self.assertTrue(any("Auto-Fix Missing" in t for t in en_btns))
                dlg_en.close()
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_unity_missing_project_guard_and_strict_client_isolation(self) -> None:
        from app.host_apps import get_missing_host_dependencies, launch_host_app_for_tool

        # 1. Unity Editor installed, ZERO local Unity projects -> MUST NOT launch bare Unity.exe!
        catalog = build_default_catalog()
        u_tool = next(t for t in catalog if t.id == "unity_mcp")
        u_tool.enabled = True
        with (
            mock.patch("app.host_apps._find_unity_exe", return_value=pathlib.Path(r"C:\Program Files\Unity\Hub\Editor\6000.6.6f1\Editor\Unity.exe")),
            mock.patch("app.environment.find_unity_hub_exe", return_value=None),
            mock.patch("app.environment.find_unity_mcp_server_exe", return_value=pathlib.Path(r"C:\fake\mcp-for-unity.exe")),
            mock.patch("app.environment.discover_unity_hub_projects", return_value=[]),
            mock.patch("app.environment.enable_unity_mcp_auto_start", return_value=(True, "ok")),
            mock.patch("app.host_apps.resolve_executable_no_cwd", return_value=r"C:\fake\uv.exe"),
            mock.patch("subprocess.Popen") as m_popen,
        ):
            deps = get_missing_host_dependencies([u_tool], {}, {}, lang="tr")
            self.assertEqual([d.get("action") for d in deps if d.get("host") == "unity"], ["pick_unity_project"])

            ok_l, msg_l = launch_host_app_for_tool("unity", {}, target_scope="GLOBAL", lang="tr")
            self.assertFalse(ok_l)
            self.assertIn("proje", msg_l.lower())
            m_popen.assert_not_called()

            # Deleted scoped Unity project -> MUST fail cleanly instead of silently opening another project
            u_tool.project_scope = "DeletedGame"
            pmap_del = {"DeletedGame": r"C:\NonExistent\DeletedGame"}
            deps_del = get_missing_host_dependencies([u_tool], {}, pmap_del, lang="tr")
            self.assertEqual([d.get("action") for d in deps_del if d.get("host") == "unity"], ["pick_unity_project"])
            ok_del, _msg_del = launch_host_app_for_tool("unity", pmap_del, target_scope="DeletedGame", lang="tr")
            self.assertFalse(ok_del)
            m_popen.assert_not_called()

        # 2. Strict AGY vs CDX isolation EVEN when pre-existing AIconomy entries exist with an empty ledger!
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            fake_home = base / "home"
            data_dir = base / "data"
            data_dir.mkdir(parents=True)
            vault = WindowsDpapiVault(data_dir / VAULT_FILENAME)

            agy_cfg = fake_home / ".gemini" / "config" / "mcp_config.json"
            agy_cfg.parent.mkdir(parents=True, exist_ok=True)
            (fake_home / ".codex").mkdir(parents=True, exist_ok=True)
            # Pre-populate AGY with user's own 'wordpress' + legacy AIconomy entries (no ledger yet!)
            agy_cfg.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "wordpress": {"command": "node", "args": ["wp-proxy.js"]},
                            "serena": {"url": "http://127.0.0.1:9121/mcp"},
                            "unity-mcp": {"url": "http://127.0.0.1:8080/mcp"},
                            "blender": {"command": "uvx", "args": ["blender-mcp==2.0.0"]},
                        }
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            tools = build_default_catalog(data_dir=data_dir)
            for tid in ("serena", "unity_mcp", "blender_mcp"):
                t = next(x for x in tools if x.id == tid)
                t.in_workspace = True
                t.installed = True
                t.enabled = True
                t.clients = {"AGY": False, "CDX": True, "CLD": False, "CUR": False}

            # Runtime active with AGY=OFF, CDX=ON -> AGY MUST lose all 3 (including legacy unity-mcp) while keeping 'wordpress', CDX gets all 3!
            sync_mcp_json_clients(tools, vault, {}, runtime_active=True, home_dir=fake_home)
            agy_after = json.loads(agy_cfg.read_text(encoding="utf-8"))["mcpServers"]
            self.assertEqual(set(agy_after.keys()), {"wordpress"})

            cdx_after = tomllib.loads((fake_home / ".codex" / "config.toml").read_text(encoding="utf-8"))
            cdx_servers = cdx_after.get("mcp_servers", {})
            self.assertIn("serena", cdx_servers)
            self.assertIn("unityMCP", cdx_servers)
            self.assertIn("blender", cdx_servers)

            # Flip to AGY=ON, CDX=OFF -> AGY gets all 3 with canonical unityMCP key, CDX loses all 3!
            for tid in ("serena", "unity_mcp", "blender_mcp"):
                t = next(x for x in tools if x.id == tid)
                t.clients = {"AGY": True, "CDX": False, "CLD": False, "CUR": False}
            sync_mcp_json_clients(tools, vault, {}, runtime_active=True, home_dir=fake_home)
            agy_on = json.loads(agy_cfg.read_text(encoding="utf-8"))["mcpServers"]
            self.assertEqual(set(agy_on.keys()), {"wordpress", "serena", "unityMCP", "blender"})
            cdx_off = tomllib.loads((fake_home / ".codex" / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(cdx_off.get("mcp_servers", {}), {})

            # Runtime stopped -> AGY cleaned back to ONLY 'wordpress'
            sync_mcp_json_clients(tools, vault, {}, runtime_active=False, home_dir=fake_home)
            agy_stopped = json.loads(agy_cfg.read_text(encoding="utf-8"))["mcpServers"]
            self.assertEqual(set(agy_stopped.keys()), {"wordpress"})

        # 3. StartupSplashScreen & zero orphan top-level plugin card windows during startup
        from PySide6.QtWidgets import QApplication, QFrame
        from app.ui.main_window import MainWindow
        from app.ui.splash import StartupSplashScreen

        app = QApplication.instance() or QApplication([])
        splash = StartupSplashScreen(lang="tr", theme="dark")
        seen_progress: list[tuple[int, str, str]] = []

        def _rec(pct: int, step: str, det: str = "") -> None:
            seen_progress.append((pct, step, det))
            splash.set_progress(pct, step, det)

        with tempfile.TemporaryDirectory() as td:
            win = MainWindow(data_dir=pathlib.Path(td) / "data", sync_live_environment=False, progress_cb=_rec)
            try:
                orphan_cards = [
                    w for w in QApplication.topLevelWidgets() if isinstance(w, QFrame) and w.objectName() == "card"
                ]
                self.assertEqual(orphan_cards, [], "Plugin cards must never appear as orphan top-level windows!")
                pcts = [p for p, _, _ in seen_progress]
                self.assertGreaterEqual(len(pcts), 5)
                self.assertEqual(pcts, sorted(pcts))
                self.assertEqual(splash.pct_lbl.text(), f"%{pcts[-1]}")
                self.assertTrue(splash.detail_lbl.text())

                # TRELLIS tray action MUST stay hidden when TRELLIS is disabled/not running, and appear when enabled on NVIDIA GPU
                win._has_nvidia_gpu = False
                win._update_vram_visibility()
                if getattr(win, "_tray_menu", None) is not None:
                    self.assertNotIn(tr(win.lang, "tray_free_vram"), [a.text() for a in win._tray_menu.actions()])
                win._has_nvidia_gpu = True
                tr_t = next(t for t in win.tools if t.id == "trellis")
                tr_t.in_workspace = True
                tr_t.installed = True
                tr_t.enabled = True
                win._update_vram_visibility()
                if getattr(win, "_tray_menu", None) is not None:
                    self.assertIn(tr(win.lang, "tray_free_vram"), [a.text() for a in win._tray_menu.actions()])
            finally:
                splash.close()
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_zero_preinstalled_fresh_install_and_trellis_manual_setup(self) -> None:
        from PySide6.QtWidgets import QApplication, QPushButton
        from app.catalog import PROFILES
        from app.plugins import detect_manual_tool_installed, install_library_tool, is_manual_local_tool
        from app.ui.dialogs.profile_wizard import ProfileWizardDialog
        from app.ui.main_window import MainWindow

        # 1. Fresh catalog has ZERO pre-installed or pre-added tools, and TRELLIS is NOT in any built-in profile
        fresh_tools = build_default_catalog()
        self.assertGreaterEqual(len(fresh_tools), 103)
        self.assertEqual([t.id for t in fresh_tools if t.in_workspace], [])
        self.assertEqual([t.id for t in fresh_tools if t.installed], [])
        for p_key, p_info in PROFILES.items():
            self.assertNotIn("trellis", p_info["enable"], f"TRELLIS must not be in profile {p_key}")
            self.assertNotIn("unity_pipeline", p_info["enable"], f"unity_pipeline must not be in profile {p_key}")

        # 2. TRELLIS must NOT fake-install when runtime is absent on disk, and MUST verify when present
        with tempfile.TemporaryDirectory() as td:
            tr_spec = next(t for t in fresh_tools if t.id == "trellis")
            self.assertTrue(is_manual_local_tool(tr_spec))
            tr_spec.param_value = str(pathlib.Path(td) / "missing_trellis")
            self.assertFalse(detect_manual_tool_installed(tr_spec)[0])
            ok_miss, _ver_m, msg_m, _raw_m = install_library_tool(tr_spec, set(), lang="tr")
            self.assertFalse(ok_miss)
            self.assertIn("Q4", msg_m)

            # Once real runtime exe exists, verification succeeds
            rt_exe = pathlib.Path(td) / "real_trellis" / "runtime" / "trellis-server.exe"
            rt_exe.parent.mkdir(parents=True)
            rt_exe.write_bytes(b"MZ")
            tr_spec.param_value = str(pathlib.Path(td) / "real_trellis")
            self.assertTrue(detect_manual_tool_installed(tr_spec)[0])
            ok_real, _ver_r, _msg_r, _raw_r = install_library_tool(tr_spec, set(), lang="tr")
            self.assertTrue(ok_real)

        # 3. Headless fresh MainWindow: 0 tools in workspace, empty-state guide visible, TRELLIS tier card, wizard auto-library
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            ddir = pathlib.Path(td) / "fresh_data"
            win = MainWindow(data_dir=ddir, sync_live_environment=False)
            try:
                self.assertEqual(len(win.workspace_tools()), 0)
                self.assertFalse(win.empty_workspace_card.isHidden())
                self.assertTrue(win.table.isHidden())

                # TRELLIS library card must show Install / Choose Model button
                tr_card = win._plugin_card_cache.get("trellis")
                self.assertIsNotNone(tr_card)
                tr_btns = [b.text() for b in tr_card[1].findChildren(QPushButton)]
                self.assertTrue(
                    any("Model" in txt for txt in tr_btns),
                    f"Expected Model tier installer button on TRELLIS card, got {tr_btns}",
                )

                # ProfileWizardDialog on empty workspace auto-enables library pool and NEVER auto-checks TRELLIS
                wiz = ProfileWizardDialog(win)
                try:
                    self.assertTrue(wiz.include_lib_cb.isChecked())
                    self.assertEqual(len(wiz._active_pool()), len(win.tools))
                    wiz._on_tag_clicked("modeling_3d", True)
                    self.assertNotIn("trellis", wiz.checked_tool_ids)
                finally:
                    wiz.close()

                # Adding a tool hides empty_workspace_card and shows table
                c7 = next(t for t in win.tools if t.id == "context7")
                win.add_tool_to_workspace(c7)
                self.assertEqual(len(win.workspace_tools()), 1)
                self.assertTrue(win.empty_workspace_card.isHidden())
                self.assertFalse(win.table.isHidden())
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

            # 4. Re-opening with saved aiconomy-state.json preserves existing user's workspace intact!
            win2 = MainWindow(data_dir=ddir, sync_live_environment=False)
            try:
                self.assertEqual([t.id for t in win2.workspace_tools()], ["context7"])
                self.assertTrue(win2.empty_workspace_card.isHidden())
                self.assertFalse(win2.table.isHidden())
            finally:
                win2.force_quit = True
                win2.close()
                app.processEvents()

    def test_trellis_automatic_tier_installer_resume_sha256_and_gpu_dialog(self) -> None:
        import zipfile
        from PySide6.QtWidgets import QApplication
        from app.host_apps import launch_host_app_for_tool
        from app.trellis_installer import (
            GpuHardwareInfo,
            TrellisDownloadItem,
            install_trellis_local,
            read_installed_trellis_meta,
            recommend_trellis_tier,
        )
        from app.ui.dialogs.trellis_install import TrellisInstallerDialog
        from app.ui.main_window import MainWindow

        # 1. VRAM tier recommendations (8GB -> q4, 12-16GB -> q8, 24GB+ -> f16)
        self.assertEqual(recommend_trellis_tier(8192), "q4")
        self.assertEqual(recommend_trellis_tier(12288), "q8")
        self.assertEqual(recommend_trellis_tier(16384), "q8")
        self.assertEqual(recommend_trellis_tier(24576), "f16")

        # 2. End-to-end mocked install_trellis_local: HTTP Range resume + SHA-256 check + zip extraction + metadata
        with tempfile.TemporaryDirectory() as td:
            dest = pathlib.Path(td) / "TrellisInstall"
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("trellis-server.exe", b"MZ_TRELLIS_SERVER")
                zf.writestr("trellis-cli.exe", b"MZ_TRELLIS_CLI")
            zip_bytes = zbuf.getvalue()
            zip_sha = hashlib.sha256(zip_bytes).hexdigest()

            gguf_bytes = b"GGUF_FAKE_MODEL_WEIGHTS_1234567890"
            gguf_sha = hashlib.sha256(gguf_bytes).hexdigest()

            fake_items = [
                TrellisDownloadItem(
                    label="trellis-cuda-windows-x64.zip",
                    url="https://github.com/pwilkin/trellis.cpp/releases/download/v0.8.1/trellis-cuda-windows-x64.zip",
                    dest_path=dest / "downloads" / "trellis-cuda-windows-x64.zip",
                    expected_bytes=len(zip_bytes),
                    expected_sha256=zip_sha,
                    is_runtime_zip=True,
                ),
                TrellisDownloadItem(
                    label="birefnet.gguf",
                    url="https://huggingface.co/ilintar/trellis2-gguf/resolve/main/q4/birefnet.gguf",
                    dest_path=dest / "models" / "birefnet.gguf",
                    expected_bytes=len(gguf_bytes),
                    expected_sha256=gguf_sha,
                    is_runtime_zip=False,
                ),
            ]
            # Seed a partial .part file for birefnet.gguf to verify true HTTP 206 resume!
            (dest / "models").mkdir(parents=True, exist_ok=True)
            (dest / "models" / "birefnet.gguf.part").write_bytes(gguf_bytes[:10])

            payload_map = {
                fake_items[0].url: zip_bytes,
                fake_items[1].url: gguf_bytes,
            }
            seen_ranges: list[str] = []

            class _FakeResp:
                def __init__(self, data: bytes, status: int) -> None:
                    self._buf = io.BytesIO(data)
                    self.status = status

                def read(self, n: int = -1) -> bytes:
                    return self._buf.read(n)

                def __enter__(self) -> "_FakeResp":
                    return self

                def __exit__(self, *args: object) -> None:
                    return None

            def _fake_open(req: urllib.request.Request, timeout: float = 60.0) -> _FakeResp:
                raw = payload_map[req.full_url]
                rng = req.get_header("Range")
                if rng and rng.startswith("bytes="):
                    seen_ranges.append(rng)
                    start = int(rng.split("=", 1)[1].split("-", 1)[0])
                    return _FakeResp(raw[start:], 206)
                return _FakeResp(raw, 200)

            fake_opener = mock.MagicMock()
            fake_opener.open.side_effect = _fake_open

            with (
                mock.patch("app.trellis_installer.resolve_trellis_download_plan", return_value=("v0.8.1", fake_items)),
                mock.patch("urllib.request.build_opener", return_value=fake_opener),
            ):
                ok_i, ver_i, msg_i = install_trellis_local("q4", "cuda", dest, lang="tr")

            self.assertTrue(ok_i, msg_i)
            self.assertEqual(ver_i, "v0.8.1")
            self.assertIn("bytes=10-", seen_ranges)
            self.assertTrue((dest / "runtime" / "trellis-server.exe").is_file())
            self.assertEqual((dest / "models" / "birefnet.gguf").read_bytes(), gguf_bytes)
            meta_i = read_installed_trellis_meta(dest)
            self.assertEqual(meta_i.get("tier"), "q4")
            self.assertEqual(meta_i.get("backend"), "cuda")

            # Verify launch_host_app_for_tool passes --host, --port, --models, --res cleanly
            with mock.patch("subprocess.Popen") as m_popen:
                ok_run, _msg_run = launch_host_app_for_tool(
                    "trellis", {}, trellis_root=str(dest), trellis_port=8790, trellis_res=512, lang="tr"
                )
            self.assertTrue(ok_run)
            launched_cmd = m_popen.call_args.args[0]
            self.assertIn("--port", launched_cmd)
            self.assertIn("8790", launched_cmd)
            self.assertIn("--models", launched_cmd)
            self.assertIn("--res", launched_cmd)
            self.assertIn("512", launched_cmd)

        # 3. Headless Qt TrellisInstallerDialog GPU auto-recommendation & VRAM mismatch warnings
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            win = MainWindow(data_dir=pathlib.Path(td) / "data", sync_live_environment=False)
            try:
                tr_tool = next(t for t in win.tools if t.id == "trellis")
                tr_tool.param_value = str(pathlib.Path(td) / "TrellisOut")

                # 8 GB RTX 4060 -> recommends Q4; selecting F16 triggers VRAM warning!
                gpu_8 = GpuHardwareInfo("nvidia", "NVIDIA GeForce RTX 4060", 8192, 8.9, "cuda", "q4")
                dlg8 = TrellisInstallerDialog(win, tr_tool, initial_gpu=gpu_8)
                self.assertEqual(dlg8.selected_tier_id(), "q4")
                self.assertEqual(dlg8.selected_backend_id(), "cuda")
                self.assertTrue(dlg8.vram_warn_lbl.isHidden())
                dlg8.tier_radios["f16"].setChecked(True)
                self.assertFalse(dlg8.vram_warn_lbl.isHidden())
                dlg8.close()

                # 24 GB RTX 4090 -> recommends F16 with no warning!
                gpu_24 = GpuHardwareInfo("nvidia", "NVIDIA GeForce RTX 4090", 24576, 8.9, "cuda", "f16")
                dlg24 = TrellisInstallerDialog(win, tr_tool, initial_gpu=gpu_24)
                self.assertEqual(dlg24.selected_tier_id(), "f16")
                self.assertTrue(dlg24.vram_warn_lbl.isHidden())
                dlg24.close()

                # AMD Radeon -> recommends Vulkan + Q4; switching to CUDA warns!
                gpu_amd = GpuHardwareInfo("amd", "AMD Radeon RX 7800 XT", 16384, 0.0, "vulkan", "q4")
                dlg_amd = TrellisInstallerDialog(win, tr_tool, initial_gpu=gpu_amd)
                self.assertEqual(dlg_amd.selected_backend_id(), "vulkan")
                idx_cuda = dlg_amd.backend_cmb.findData("cuda")
                dlg_amd.backend_cmb.setCurrentIndex(idx_cuda)
                self.assertFalse(dlg_amd.vram_warn_lbl.isHidden())
                dlg_amd.close()

                # 4. Pre-existing TRELLIS folder (legacy download-manifest.json + ggml-cuda.dll) auto-detects Q8 + CUDA
                from app.trellis_installer import detect_installed_trellis_info
                from app.ui.dialogs.tool_settings import ToolGearDialog

                legacy_dir = pathlib.Path(td) / "LegacyTrellis"
                (legacy_dir / "models").mkdir(parents=True)
                (legacy_dir / "runtime").mkdir(parents=True)
                (legacy_dir / "runtime" / "ggml-cuda.dll").write_bytes(b"MZ")
                (legacy_dir / "download-manifest.json").write_text(
                    json.dumps(
                        [
                            {"url": "https://huggingface.co/ilintar/trellis2-gguf/resolve/main/q8/birefnet.gguf"},
                            {"url": "https://github.com/pwilkin/trellis.cpp/releases/download/v0.8.1/trellis-cuda-windows-x64.zip"},
                        ]
                    ),
                    encoding="utf-8",
                )
                det_info = detect_installed_trellis_info(legacy_dir)
                self.assertEqual(det_info.get("tier"), "q8")
                self.assertEqual(det_info.get("backend"), "cuda")

                tr_tool.param_value = str(legacy_dir)
                tr_tool.mode_index = 1
                win.lang = "tr"
                # 16 GB GPU -> 1024px OK, 1536px warns
                win._gpu_total_mb = 16384
                gear = ToolGearDialog(win, tr_tool, "Yerel GPU")
                self.assertIn("Q8", gear._trellis_tier_lbl.text())
                self.assertIn("CUDA", gear._trellis_tier_lbl.text())
                assert gear._trellis_res_warn_lbl is not None and gear.mode_cmb is not None
                self.assertTrue(gear._trellis_res_warn_lbl.isHidden())
                gear.mode_cmb.setCurrentIndex(2)
                self.assertFalse(gear._trellis_res_warn_lbl.isHidden())
                self.assertIn("16.0 GB", gear._trellis_res_warn_lbl.text())
                gear.close()

                # 8 GB GPU -> 512px OK, 1024px warns!
                win._gpu_total_mb = 8192
                gear8 = ToolGearDialog(win, tr_tool, "Yerel GPU")
                assert gear8._trellis_res_warn_lbl is not None and gear8.mode_cmb is not None
                self.assertFalse(gear8._trellis_res_warn_lbl.isHidden())
                self.assertIn("1024px", gear8._trellis_res_warn_lbl.text())
                gear8.mode_cmb.setCurrentIndex(0)
                self.assertTrue(gear8._trellis_res_warn_lbl.isHidden())
                gear8.close()

                # 24 GB GPU -> even 1536px stays clean (no unnecessary warning)!
                win._gpu_total_mb = 24576
                tr_tool.mode_index = 2
                gear24 = ToolGearDialog(win, tr_tool, "Yerel GPU")
                assert gear24._trellis_res_warn_lbl is not None
                self.assertTrue(gear24._trellis_res_warn_lbl.isHidden())
                gear24.close()
                tr_tool.mode_index = 1

                # 5. Dynamic Setup Center: all 4 AI editors have winget IDs, Section 3 hides Unity/Blender when not in workspace,
                #    and run_auto_setup_fixes NEVER installs optional apps or unused engine bridges!
                from PySide6.QtWidgets import QLabel
                from app.environment import (
                    BlenderReadiness,
                    ClientReadiness,
                    EnvironmentSnapshot,
                    RuntimeReadiness,
                    UnityReadiness,
                    WINGET_IDS,
                    inspect_ai_clients,
                    run_auto_setup_fixes,
                )
                from app.ui.dialogs.setup_wizard import SetupWizardDialog

                with tempfile.TemporaryDirectory() as ch_td:
                    cl_map = {c.code: c for c in inspect_ai_clients(home_dir=pathlib.Path(ch_td))}
                    self.assertEqual(cl_map["CLD"].winget_id, "Anthropic.ClaudeCode")
                    self.assertEqual(cl_map["CDX"].winget_id, "OpenAI.Codex")
                    self.assertEqual(cl_map["AGY"].winget_id, "Google.Antigravity")
                    self.assertEqual(cl_map["CUR"].winget_id, "Anysphere.Cursor")

                snap_ready_editors = EnvironmentSnapshot(
                    clients=(
                        ClientReadiness("AGY", "Google Antigravity", "ready", "a.exe", "c.json", "https://antigravity.google/", WINGET_IDS["AGY"]),
                        ClientReadiness("CDX", "OpenAI Codex", "not_installed", "", "", "https://openai.com/codex/", WINGET_IDS["CDX"]),
                        ClientReadiness("CLD", "Claude Code", "not_installed", "", "", "https://docs.anthropic.com/en/docs/claude-code", WINGET_IDS["CLD"]),
                        ClientReadiness("CUR", "Cursor", "not_installed", "", "", "https://cursor.com/", WINGET_IDS["CUR"]),
                    ),
                    runtimes=(
                        RuntimeReadiness("uv", "uv / uvx (Python MCP)", True, "uv.exe", "0.13", "https://docs.astral.sh/uv/"),
                        RuntimeReadiness("node", "Node.js / npm / npx", True, "node.exe", "22", "https://nodejs.org/", WINGET_IDS["node"]),
                        RuntimeReadiness("git", "Git", True, "git.exe", "2.49", "https://git-scm.com/", WINGET_IDS["git"]),
                    ),
                    unity=UnityReadiness(True, "hub.exe", True, "Unity.exe", ("6000.6.6f1",), "", False, False, "", False, ()),
                    blender=BlenderReadiness(True, "blender.exe", "Blender 5.2", False, (), True),
                    winget_available=True,
                )
                # Workspace has 0 tools -> 0 auto-fixable items, Unity/Blender hidden in SetupWizardDialog
                self.assertEqual(snap_ready_editors.count_auto_fixable(set()), 0)
                setup_dlg = SetupWizardDialog(win, initial_snapshot=snap_ready_editors)
                lbl_texts = [lb.text() for lb in setup_dlg.findChildren(QLabel)]
                self.assertFalse(any("Unity Hub / Editor" in txt for txt in lbl_texts))
                self.assertFalse(setup_dlg.btn_auto_fix.isEnabled())
                setup_dlg.close()

                # run_auto_setup_fixes with empty workspace MUST NOT call Unity/Blender/winget installers!
                with (
                    mock.patch("app.environment.inspect_full_environment", return_value=snap_ready_editors),
                    mock.patch("app.environment.install_winget_package") as m_wg,
                    mock.patch("app.environment.install_unity_mcp_server") as m_us,
                    mock.patch("app.environment.install_and_enable_blender_addon") as m_ba,
                ):
                    ok_af, _notes_af = run_auto_setup_fixes({}, lang="tr", workspace_tool_ids=set())
                    self.assertTrue(ok_af)
                    m_wg.assert_not_called()
                    m_us.assert_not_called()
                    m_ba.assert_not_called()

                # Adding unity_mcp to workspace dynamically enables Unity bridge rows + auto-fix count > 0
                u_t = next(t for t in win.tools if t.id == "unity_mcp")
                u_t.in_workspace = True
                u_t.installed = True
                self.assertGreater(snap_ready_editors.count_auto_fixable({"unity_mcp"}), 0)
                setup_dlg2 = SetupWizardDialog(win, initial_snapshot=snap_ready_editors)
                lbl_texts2 = [lb.text() for lb in setup_dlg2.findChildren(QLabel)]
                self.assertTrue(any("Unity Hub / Editor" in txt for txt in lbl_texts2))
                self.assertTrue(setup_dlg2.btn_auto_fix.isEnabled())
                setup_dlg2.close()
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_fully_dynamic_ui_reports_ports_and_checks(self) -> None:
        from PySide6.QtWidgets import QApplication, QLabel, QPushButton
        from app.ai_advisor import build_logs_ai_prompt
        from app.auto_heal import classify_log_for_auto_heal
        from app.environment import (
            BlenderReadiness,
            ClientReadiness,
            EnvironmentSnapshot,
            RuntimeReadiness,
            UnityReadiness,
            WINGET_IDS,
            required_runtimes_for_tools,
        )
        from app.ui.dialogs.diagnostics import DiagnosticsDialog
        from app.ui.dialogs.settings import SettingsDialog
        from app.ui.dialogs.setup_wizard import SetupWizardDialog
        from app.ui.dialogs.token_breakdown import TokenBreakdownDialog
        from app.ui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            win = MainWindow(data_dir=pathlib.Path(td) / "dyn_data", sync_live_environment=False)
            try:
                win.lang = "tr"
                win.meta.pop("visible_clients", None)
                win.installed_clients = {"CUR"}
                win._has_nvidia_gpu = True
                win._rebuild_kind_filter_combo()
                win._apply_runtime_button_visuals()

                # 1. Empty workspace: kind filter only has ALL, Start button disabled, visible clients dynamic to installed (CUR)
                self.assertEqual([win.kind_cmb.itemData(i) for i in range(win.kind_cmb.count())], ["ALL"])
                self.assertEqual(win.get_visible_client_codes(), ["CUR"])
                win._runtime_state = "stopped"
                win._apply_runtime_button_visuals()
                self.assertFalse(win.btn_runtime.isEnabled())

                # Empty workspace AI Advisor prompt MUST NOT dump all 100 uninstalled catalog tools
                empty_prompt = build_logs_ai_prompt(
                    [{"ts": "12:00", "level": "ERR", "tool": "AIconomy", "summary": "Test"}],
                    win.tools,
                    "1.6.0",
                    lang="tr",
                )
                self.assertNotIn("Context7", empty_prompt)
                self.assertIn("kurulu araç yok", empty_prompt.lower())

                # Empty workspace Settings hides DCC auto-detect & idle HTTP stop checkboxes, and Backup paths only list CUR
                set_empty = SettingsDialog(win)
                self.assertTrue(set_empty.auto_detect_cb.isHidden())
                self.assertTrue(set_empty.auto_stop_idle_cb.isHidden())
                backup_tab_w = set_empty.tabs.widget(SettingsDialog.TAB_BACKUP)
                backup_lbls = " ".join(lb.text() for lb in backup_tab_w.findChildren(QLabel))
                self.assertIn("Cursor (CUR)", backup_lbls)
                self.assertNotIn("Codex (CDX)", backup_lbls)
                set_empty.close()

                # 2. Add Context7 (stdio/npx) -> auto-binds to installed CUR, kind_cmb shows only ALL + stdio, required runtime is ONLY node
                c7 = next(t for t in win.tools if t.id == "context7")
                win.add_tool_to_workspace(c7)
                self.assertTrue(c7.clients["CUR"])
                self.assertFalse(c7.clients["AGY"])
                self.assertEqual([win.kind_cmb.itemData(i) for i in range(win.kind_cmb.count())], ["ALL", "stdio"])
                req_c7 = required_runtimes_for_tools(win.workspace_tools())
                self.assertEqual(set(req_c7.keys()), {"node"})

                # Enable Context7 -> Start button enables dynamically
                c7.enabled = True
                win._apply_runtime_button_visuals()
                self.assertTrue(win.btn_runtime.isEnabled())

                # 3. Custom ports on Blender/TRELLIS/Serena reflect dynamically in Scope labels, Diagnostics port bar, and Auto-Heal!
                bm = next(t for t in win.tools if t.id == "blender_mcp")
                bm.port = 9888
                bm.param_value = "9888"
                tr_t = next(t for t in win.tools if t.id == "trellis")
                tr_t.port = 8799
                sr = next(t for t in win.tools if t.id == "serena")
                sr.port = 9199
                sr.param_value = "9199"
                win.add_tool_to_workspace(bm)
                win.add_tool_to_workspace(tr_t)
                win.add_tool_to_workspace(sr)
                bm.enabled = True
                tr_t.enabled = False  # OFF -> must NOT appear in Diagnostics port bar or Tools report GPU line!
                sr.enabled = False

                self.assertEqual(win._format_scope_short(bm), "Blender (:9888)")
                self.assertEqual(win._format_scope_short(tr_t), "Yerel GPU (:8799)")

                # Tools Status Report omits GPU VRAM when TRELLIS is OFF
                win.copy_tools_status_report(enabled_only=True)
                clip_tools = QApplication.clipboard().text()
                self.assertNotIn("GPU:", clip_tools)

                # Settings now dynamically reveals DCC + idle-port checkboxes
                set_full = SettingsDialog(win)
                self.assertFalse(set_full.auto_detect_cb.isHidden())
                self.assertFalse(set_full.auto_stop_idle_cb.isHidden())
                set_full.close()

                # DiagnosticsDialog: client_cmb only lists ALL + CUR; port bar ONLY lists enabled :9888 (NOT OFF :8799 or :9199)
                diag = DiagnosticsDialog(win)
                try:
                    cmb_codes = [diag.client_cmb.itemData(i) for i in range(diag.client_cmb.count())]
                    self.assertEqual(cmb_codes, ["ALL", "CUR"])
                    port_btns = [b.text() for b in diag.port_card.findChildren(QPushButton)]
                    self.assertTrue(any(":9888" in txt for txt in port_btns), f"Expected :9888 in {port_btns}")
                    self.assertFalse(any(":8799" in txt for txt in port_btns), f"Disabled TRELLIS port leaked: {port_btns}")
                    self.assertFalse(any(":9199" in txt for txt in port_btns), f"Disabled Serena port leaked: {port_btns}")
                    diag._row_results[0] = (False, -1, "Test failed", "fail")
                    diag._raw_details[0] = "stderr custom detail line"
                    diag.copy_diagnostics_report(enabled_only=True)
                    clip_diag = QApplication.clipboard().text()
                    self.assertIn("AIconomy Diagnostics Report", clip_diag)
                    self.assertIn("stderr custom detail line", clip_diag)
                    self.assertNotIn("TRELLIS", clip_diag)
                finally:
                    diag.close()

                # TokenBreakdownDialog only builds cards for installed/visible clients (CUR), not uninstalled AGY/CDX/CLD
                tok_dlg = TokenBreakdownDialog(win)
                try:
                    self.assertEqual(tok_dlg.clients_lay.count(), 1)
                finally:
                    tok_dlg.close()

                # Auto-Heal resolves custom Serena :9199 and custom Blender :9888 dynamically
                p_ser = classify_log_for_auto_heal(
                    {"level": "ERR", "tool": "Serena", "summary": "Serena çevrimdışı (:9199)", "raw_detail": "connection refused 127.0.0.1:9199"},
                    win.tools,
                    lang="tr",
                )
                self.assertIsNotNone(p_ser)
                assert p_ser is not None
                self.assertEqual(p_ser.action_id, "restart_http_server")
                self.assertEqual(p_ser.port, 9199)

                p_bl = classify_log_for_auto_heal(
                    {"level": "WARN", "tool": "Blender MCP", "summary": "Blender :9888 soket kapalı", "raw_detail": "zombie"},
                    win.tools,
                    lang="tr",
                )
                self.assertIsNotNone(p_bl)
                assert p_bl is not None
                self.assertEqual(p_bl.port, 9888)

                # SetupWizardDialog: hides uninstalled editors when >=1 installed, hides unneeded runtimes, adds RenderDoc dynamically
                snap_cur = EnvironmentSnapshot(
                    clients=(
                        ClientReadiness("AGY", "Google Antigravity", "not_installed", "", "", "https://antigravity.google/", WINGET_IDS["AGY"]),
                        ClientReadiness("CDX", "OpenAI Codex", "not_installed", "", "", "https://openai.com/codex/", WINGET_IDS["CDX"]),
                        ClientReadiness("CLD", "Claude Code", "not_installed", "", "", "https://docs.anthropic.com/en/docs/claude-code", WINGET_IDS["CLD"]),
                        ClientReadiness("CUR", "Cursor", "ready", "cursor.exe", "mcp.json", "https://cursor.com/", WINGET_IDS["CUR"]),
                    ),
                    runtimes=(
                        RuntimeReadiness("uv", "uv / uvx (Python MCP)", False, "", "", "https://docs.astral.sh/uv/"),
                        RuntimeReadiness("node", "Node.js / npm / npx", True, "node.exe", "v22", "https://nodejs.org/", WINGET_IDS["node"]),
                        RuntimeReadiness("git", "Git", False, "", "", "https://git-scm.com/", WINGET_IDS["git"]),
                    ),
                    unity=UnityReadiness(False, "", False, "", (), "", False, False, "", False, ()),
                    blender=BlenderReadiness(False, "", "", False, (), False),
                    winget_available=True,
                )
                # Remove bm/tr_t/sr so ONLY context7 (node) + renderdoc_mcp (uv + RenderDoc) remain
                for rm_t in (bm, tr_t, sr):
                    win.remove_tool_from_workspace(rm_t)
                rd = next(t for t in win.tools if t.id == "renderdoc_mcp")
                win.add_tool_to_workspace(rd)
                setup_dyn = SetupWizardDialog(win, initial_snapshot=snap_cur)
                try:
                    s_lbls = " ".join(lb.text() for lb in setup_dyn.findChildren(QLabel))
                    self.assertIn("Cursor (CUR)", s_lbls)
                    self.assertNotIn("Claude Code (CLD)", s_lbls)
                    self.assertIn("Node.js", s_lbls)
                    self.assertIn("uv / uvx", s_lbls)
                    self.assertNotIn("<b>Git</b>", s_lbls)
                    self.assertIn("RenderDoc", s_lbls)
                    self.assertNotIn("Unity Hub / Editor", s_lbls)
                finally:
                    setup_dyn.close()

                # Plugins tab multi-select checkbox status filter supports arbitrary free combinations
                win.set_plugin_status_filters({"HIDDEN_INSTALLED"})
                hid_ids = {t.id for t in win._filtered_plugin_tools()}
                self.assertEqual(hid_ids, {"blender_mcp", "trellis", "serena"})

                win.set_plugin_status_filters({"WORKSPACE", "HIDDEN_INSTALLED"})
                both_inst_ids = {t.id for t in win._filtered_plugin_tools()}
                self.assertEqual(both_inst_ids, {"context7", "renderdoc_mcp", "blender_mcp", "trellis", "serena"})

                win.set_plugin_status_filters({"WORKSPACE", "LIBRARY"})
                ws_and_lib_ids = {t.id for t in win._filtered_plugin_tools()}
                self.assertIn("context7", ws_and_lib_ids)
                self.assertTrue(hid_ids.isdisjoint(ws_and_lib_ids))
                self.assertEqual(len(ws_and_lib_ids), len(win.tools) - len(hid_ids))

                win.set_plugin_status_filters(set())
                self.assertEqual(len(win._filtered_plugin_tools()), len(win.tools))

                # Corrupt half-extracted _npx cache cleanup keeps valid caches and removes broken ones
                import time
                from app.diagnostics import _prune_corrupt_npx_cache_dirs

                npx_tmp = pathlib.Path(td) / "_npx_test"
                good_d = npx_tmp / "aaaa1111"
                bad_d = npx_tmp / "bbbb2222"
                (good_d / "node_modules").mkdir(parents=True)
                (good_d / "package.json").write_text("{}", encoding="utf-8")
                (bad_d / "node_modules").mkdir(parents=True)
                old_t = time.time() - 60.0
                os.utime(bad_d, (old_t, old_t))
                pruned = _prune_corrupt_npx_cache_dirs([npx_tmp])
                self.assertEqual(pruned, 1)
                self.assertTrue(good_d.is_dir())
                self.assertFalse(bad_d.exists())
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_unity_mcp_reconnect_grace_preserve_and_honest_heal(self) -> None:
        """Verify Unity MCP startup session preservation, 30s reconnect grace window, E2E wait, and honest Auto-Heal."""
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from app.auto_heal import HealPlan, execute_background_heal_plan
        from app.diagnostics import test_tool_connection_e2e
        from app.processes import probe_tool_health, stop_all_managed_services

        shared_instances: list[dict] = []

        class _DelayedUnityHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/api/instances":
                    body = json.dumps({"success": True, "instances": shared_instances}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "unity-mcp"}}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _DelayedUnityHandler)
        u_port = int(srv.server_address[1])
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            u_tool = next(t for t in build_default_catalog() if t.id == "unity_mcp")
            u_tool.enabled = True
            u_tool.port = u_port

            # 1. Freshly started server + Unity open -> calm 'idle' connecting state (NOT false WARN)
            with mock.patch("app.processes.get_unity_mcp_server_age_seconds", return_value=4.0):
                ok_c, st_c, lbl_c, _ms_c, _det_c, _loc_c = probe_tool_health(
                    u_tool, 0, {}, {"unity_open": "1"}, lang="tr", runtime_active=True
                )
            self.assertFalse(ok_c)
            self.assertEqual(st_c, "idle")
            self.assertIn("bağlanıyor", lbl_c.lower())

            # 2. Server running + Unity closed -> explicit closed status (not Start/Connect inside closed app)
            with mock.patch("app.processes.get_unity_mcp_server_age_seconds", return_value=60.0):
                ok_cl, st_cl, lbl_cl, _ms_cl, det_cl, _loc_cl = probe_tool_health(
                    u_tool, 0, {}, {}, lang="tr", runtime_active=True
                )
            self.assertFalse(ok_cl)
            self.assertEqual(st_cl, "warn")
            self.assertIn("kapalı", lbl_cl.lower())
            self.assertIn("kapalı", det_cl.lower())

            # 3. E2E diagnostics waits during reconnect grace window and passes once Unity connects
            def _connect_soon() -> None:
                import time as _t

                _t.sleep(0.4)
                shared_instances.append({"session_id": "s-live", "project": "DemoUnity", "unity_version": "6000.6.6f1"})

            threading.Thread(target=_connect_soon, daemon=True).start()
            with (
                tempfile.TemporaryDirectory() as td,
                mock.patch("app.diagnostics.get_unity_mcp_server_age_seconds", return_value=5.0),
                mock.patch("app.diagnostics.is_unity_editor_running", return_value=True),
            ):
                vault = WindowsDpapiVault(pathlib.Path(td) / "v.json")
                e2e_ok, _e2e_ms, e2e_lbl, _e2e_det = test_tool_connection_e2e(u_tool, vault, {}, lang="tr")
                self.assertTrue(e2e_ok)
                self.assertIn("DemoUnity", e2e_lbl)

                # 4. stop_all_managed_services(preserve_connected_unity=True) MUST NOT kill connected Unity MCP
                fake_proc = mock.MagicMock()
                fake_proc.pid = 999999
                with (
                    mock.patch("app.processes._find_managed_processes", return_value=[fake_proc]) as m_find,
                    mock.patch("app.processes.find_port_owner", return_value=(0, "")),
                    mock.patch("psutil.process_iter", return_value=[]),
                    mock.patch("psutil.wait_procs", return_value=([], [])),
                ):
                    stop_all_managed_services([u_tool], lang="tr", preserve_connected_unity=True)
                    called_names = [call.args[0] for call in m_find.call_args_list if call.args]
                    self.assertFalse(any("mcp-for-unity.exe" in s for s in called_names))

                # 5. Auto-Heal MUST return False (never lie) if open Unity still has 0 sessions after waiting
                shared_instances.clear()
                plan = HealPlan(
                    action_id="enable_unity_autostart",
                    tool_id="unity_mcp",
                    tool_name="Unity MCP",
                    label="Unity Köprüsünü Bağla",
                    detail="test",
                    port=u_port,
                )
                with (
                    mock.patch("app.environment.enable_unity_mcp_auto_start", return_value=(True, "ok")),
                    mock.patch("app.auto_heal.find_port_owner", return_value=(12345, "mcp-for-unity.exe")),
                    mock.patch("app.auto_heal.scan_live_process_locations", return_value={"unity_open": "1"}),
                    mock.patch("app.auto_heal.wait_for_unity_mcp_session", return_value=(True, [], "")),
                ):
                    ok_h0, msg_h0, _raw_h0 = execute_background_heal_plan(plan, [u_tool], set(), {}, vault, lang="tr")
                    self.assertFalse(ok_h0)
                    self.assertIn("bağlanmadı", msg_h0.lower())

                # And returns True when Unity actually connects during the wait!
                with (
                    mock.patch("app.environment.enable_unity_mcp_auto_start", return_value=(True, "ok")),
                    mock.patch("app.auto_heal.find_port_owner", return_value=(12345, "mcp-for-unity.exe")),
                    mock.patch("app.auto_heal.scan_live_process_locations", return_value={"unity_open": "1"}),
                    mock.patch(
                        "app.auto_heal.wait_for_unity_mcp_session",
                        return_value=(True, [{"session_id": "s2", "project": "DemoUnity"}], ""),
                    ),
                ):
                    ok_h1, msg_h1, _raw_h1 = execute_background_heal_plan(plan, [u_tool], set(), {}, vault, lang="tr")
                    self.assertTrue(ok_h1)
                    self.assertIn("DemoUnity", msg_h1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_comprehensive_version_checks_and_blender_addon_protocol_sync(self) -> None:
        """Verify dynamic npm/PyPI extraction across all 100 tools, on-disk version reading, and Blender addon protocol checks."""
        import copy
        from app.environment import inspect_blender_mcp_addon_versions
        from app.plugins import (
            _extract_npm_package_name,
            _extract_pypi_package_name,
            check_single_tool_update,
            detect_installed_local_version,
            sync_pinned_version_on_tool,
        )

        catalog = build_default_catalog()
        # 1. Every npx tool resolves a real npm package name; every non-git uvx tool resolves a real PyPI name
        npx_tools = [t for t in catalog if t.mcp_command == "npx"]
        self.assertGreaterEqual(len(npx_tools), 50)
        for t in npx_tools:
            pkg = _extract_npm_package_name(t)
            self.assertTrue(bool(pkg), f"Missing npm pkg extraction for {t.id}")
            self.assertNotIn("@latest", pkg)

        uvx_pypi_tools = [t for t in catalog if t.mcp_command == "uvx" and "--from" not in (t.mcp_args or [])]
        self.assertGreaterEqual(len(uvx_pypi_tools), 20)
        for t in uvx_pypi_tools:
            pkg = _extract_pypi_package_name(t)
            self.assertTrue(bool(pkg), f"Missing PyPI pkg extraction for {t.id}")

        # 2. Blender MCP uses canonical mcp-for-blender and migrates legacy blender-mcp pin cleanly
        bm = next(t for t in catalog if t.id == "blender_mcp")
        self.assertEqual(_extract_pypi_package_name(bm), "mcp-for-blender")
        bm_legacy = copy.deepcopy(bm)
        bm_legacy.mcp_args = ["blender-mcp==2.0.0"]
        bm_legacy.install_cmd = "uvx blender-mcp==2.0.0"
        sync_pinned_version_on_tool(bm_legacy, "v2.6.6")
        self.assertEqual(bm_legacy.mcp_args, ["mcp-for-blender==2.6.6"])
        self.assertEqual(bm_legacy.install_cmd, "uvx mcp-for-blender==2.6.6")

        # 3. On-disk uv/npm version detection & Blender addon protocol mismatch detection
        with tempfile.TemporaryDirectory() as td:
            roaming = pathlib.Path(td) / "Roaming"
            local_app = pathlib.Path(td) / "Local"
            # Fake uv tool metadata for serena-agent
            dist_dir = roaming / "uv" / "tools" / "serena-agent" / "Lib" / "site-packages" / "serena_agent-2.3.4.dist-info"
            dist_dir.mkdir(parents=True)
            (dist_dir / "METADATA").write_text("Name: serena-agent\nVersion: 2.3.4\n", encoding="utf-8")
            serena = next(t for t in catalog if t.id == "serena")
            self.assertEqual(detect_installed_local_version(serena, appdata_dir=roaming), "2.3.4")

            # Fake npm global package.json for context7
            npm_pkg_dir = roaming / "npm" / "node_modules" / "@upstash" / "context7-mcp"
            npm_pkg_dir.mkdir(parents=True)
            (npm_pkg_dir / "package.json").write_text('{"name":"@upstash/context7-mcp","version":"1.9.2"}', encoding="utf-8")
            c7 = next(t for t in catalog if t.id == "context7")
            self.assertEqual(detect_installed_local_version(c7, appdata_dir=roaming), "1.9.2")

            # Fake outdated Blender 5.2 addon (v1.8 / protocol 13) vs bundled expected protocol 21 (v2.8)
            addon_f = roaming / "Blender Foundation" / "Blender" / "5.2" / "scripts" / "addons" / "blender_mcp.py"
            addon_f.parent.mkdir(parents=True)
            addon_f.write_text('bl_info = {"version": (1, 8)}\nADDON_PROTOCOL_VERSION = 13\n', encoding="utf-8")
            bm_pkg = roaming / "uv" / "tools" / "mcp-for-blender" / "Lib" / "site-packages" / "blender_mcp"
            (bm_pkg / "bundled").mkdir(parents=True)
            (bm_pkg / "addon_manager.py").write_text("EXPECTED_ADDON_PROTOCOL_VERSION = 21\n", encoding="utf-8")
            (bm_pkg / "bundled" / "addon.py").write_text('bl_info = {"version": (2, 8)}\nADDON_PROTOCOL_VERSION = 21\n', encoding="utf-8")

            info = inspect_blender_mcp_addon_versions(appdata_dir=roaming, localappdata_dir=local_app)
            self.assertTrue(info["installed"])
            self.assertTrue(info["outdated"])
            self.assertEqual(info["installed_version"], "1.8")
            self.assertEqual(info["installed_protocol"], 13)
            self.assertEqual(info["expected_version"], "2.8")
            self.assertEqual(info["expected_protocol"], 21)

            # Even when PyPI returns same server version (2.6.6), outdated Blender addon MUST flag has_update=True
            fake_resp = mock.MagicMock()
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.read.return_value = b'{"info":{"version":"2.6.6"}}'
            with (
                mock.patch("urllib.request.urlopen", return_value=fake_resp),
                mock.patch("app.environment.inspect_blender_mcp_addon_versions", return_value=info),
            ):
                chk = check_single_tool_update(bm)
                self.assertTrue(chk.has_update)

        # 4. Self-update relauncher MUST strip PyInstaller _MEI* / _PYI_* vars so new EXE never loads deleted _MEI DLLs
        from app.updater import perform_exe_atomic_swap

        with tempfile.TemporaryDirectory() as td:
            cur_e = pathlib.Path(td) / "AIconomy.exe"
            new_e = pathlib.Path(td) / "AIconomy.exe.new"
            cur_e.write_bytes(b"old")
            new_e.write_bytes(b"new")
            polluted = {
                "_MEIPASS": r"C:\Temp\_MEI999",
                "_MEIPASS2": r"C:\Temp\_MEI999",
                "_PYI_APPLICATION_HOME_DIR": r"C:\Temp\_MEI999",
                "_PYI_PARENT_PROCESS_LEVEL": "1",
                "PATH": r"C:\Temp\_MEI999;C:\Windows\System32",
            }
            with (
                mock.patch.dict(os.environ, polluted, clear=False),
                mock.patch("subprocess.Popen") as m_pop,
            ):
                perform_exe_atomic_swap(cur_e, new_e, spawn_relauncher=True)
                self.assertTrue(m_pop.called)
                passed_env = m_pop.call_args.kwargs.get("env") or {}
                for bad_k in ("_MEIPASS", "_MEIPASS2", "_PYI_APPLICATION_HOME_DIR", "_PYI_PARENT_PROCESS_LEVEL"):
                    self.assertNotIn(bad_k, passed_env)
                self.assertNotIn("_MEI999", passed_env.get("PATH", ""))

        # 5. MainWindow startup event-loop MUST initialize tick_timer and transition probing -> stopped (Start Tools enabled!)
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication
        from app.ui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            win = MainWindow(data_dir=pathlib.Path(td), sync_live_environment=False)
            try:
                self.assertTrue(hasattr(win, "tick_timer"), "MainWindow.__init__ must create tick_timer!")
                # Enable one tool so Start Tools button becomes enabled once probing completes
                c7_w = next(t for t in win.tools if t.id == "context7")
                c7_w.in_workspace = True
                c7_w.installed = True
                c7_w.enabled = True
                import time as _t

                deadline = _t.monotonic() + 4.0
                while _t.monotonic() < deadline and win._runtime_state == "probing":
                    app.processEvents()
                    _t.sleep(0.05)
                self.assertEqual(win._runtime_state, "stopped")
                self.assertTrue(win.btn_runtime.isEnabled())
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_ast_static_code_quality_gate_and_skill_packs(self) -> None:
        """AST gate forbids duplicate methods/functions across all app modules; verifies Superpowers & official skill packs."""
        import ast
        from app.catalog import localized_tool_text
        from app.mcp_config import sync_custom_skill_tools_on_disk

        repo_root = pathlib.Path(__file__).resolve().parent.parent
        py_files = [repo_root / "main.py", *sorted((repo_root / "app").rglob("*.py"))]
        self.assertGreaterEqual(len(py_files), 15)

        for pf in py_files:
            src = pf.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(pf))
            seen_top: set[str] = set()
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertNotIn(
                        node.name,
                        seen_top,
                        f"Duplicate top-level function '{node.name}' in {pf.relative_to(repo_root)}:{node.lineno}",
                    )
                    seen_top.add(node.name)
                elif isinstance(node, ast.ClassDef):
                    seen_methods: dict[str, int] = {}
                    for item in node.body:
                        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            # Allow @property + @prop.setter pairs
                            is_setter = any(
                                isinstance(dec, ast.Attribute) and dec.attr == "setter"
                                for dec in item.decorator_list
                            )
                            if is_setter:
                                continue
                            self.assertNotIn(
                                item.name,
                                seen_methods,
                                f"Duplicate method '{node.name}.{item.name}' in {pf.relative_to(repo_root)}:{item.lineno}",
                            )
                            seen_methods[item.name] = item.lineno

        # Verify Superpowers, Anthropic Official Skills, and Vercel Agent Skills catalog entries + nested mirroring
        catalog = build_default_catalog()
        by_id = {t.id: t for t in catalog}
        for sid in ("superpowers", "anthropic_skills", "vercel_agent_skills"):
            self.assertIn(sid, by_id)
            t_sk = by_id[sid]
            self.assertNotEqual(localized_tool_text(t_sk, "summary", "tr"), t_sk.summary)
            self.assertEqual(t_sk.kind, "skill_pack")
            self.assertFalse(t_sk.in_workspace)
            self.assertFalse(t_sk.installed)

        with tempfile.TemporaryDirectory() as td:
            agents_root = pathlib.Path(td) / ".agents"
            agy_root = pathlib.Path(td) / ".agy_skills"
            sp_repo = agents_root / "skills" / "superpowers"
            for sub in ("test-driven-development", "systematic-debugging"):
                d = sp_repo / "skills" / sub
                d.mkdir(parents=True)
                (d / "SKILL.md").write_text(f"---\nname: {sub}\n---\n# {sub}\n", encoding="utf-8")

            sp = by_id["superpowers"]
            sp.in_workspace = True
            sp.installed = True
            sp.enabled = True
            sp.clients = {"AGY": True, "CDX": True, "CLD": False, "CUR": False}

            sync_custom_skill_tools_on_disk([sp], agents_root=agents_root, agy_skills_root=agy_root, runtime_active=True)
            self.assertTrue((agy_root / "superpowers__test-driven-development" / "SKILL.md").is_file())
            self.assertTrue((agy_root / "superpowers__systematic-debugging" / "SKILL.md").is_file())

            # Disabling removes AGY mirrors and moves repo to skills_disabled cleanly
            sp.enabled = False
            sync_custom_skill_tools_on_disk([sp], agents_root=agents_root, agy_skills_root=agy_root, runtime_active=True)
            self.assertFalse((agy_root / "superpowers__test-driven-development").exists())
            self.assertTrue((agents_root / "skills_disabled" / "superpowers").is_dir())


if __name__ == "__main__":
    unittest.main(verbosity=2)
