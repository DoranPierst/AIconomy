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
from app.catalog import BLENDER_SKILL_INDEX_TOKENS, ToolSpec, build_default_catalog
from app.diagnostics import _run_stdio_handshake, inspect_client_config_file
from app.environment import natural_version_key as _natural_version_key
from app.host_apps import clean_desktop_launch_env, is_unity_project_dir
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
        self.assertEqual(len(lib_specs), 100)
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

                # Lazy plugin cards: 0 QFrames built on Tab 0 cold-start; populated on Tab 1 activation; cleared/rebuilt on state import
                self.assertEqual(len(getattr(win, "_plugin_card_cache", {})), 0)
                win.tabs.setCurrentIndex(1)
                exp_path = pathlib.Path(td) / "exported.json"
                win.export_to_file(exp_path)
                self.assertGreater(len(getattr(win, "_plugin_card_cache", {})), 0)
                win.import_from_file(exp_path)
                cached_cards = getattr(win, "_plugin_card_cache", {})
                live_tool_objs = {id(t) for t in win.tools}
                self.assertTrue(len(live_tool_objs) > 0 and isinstance(cached_cards, dict))
                win.tabs.setCurrentIndex(0)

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

                # Lazy Tab 1: 0 plugin cards materialized until Tab 1 is opened; TRELLIS card must show Install / Choose Model button
                self.assertEqual(len(win._plugin_card_cache), 0)
                win.tabs.setCurrentIndex(1)
                tr_card = win._plugin_card_cache.get("trellis")
                self.assertIsNotNone(tr_card)
                tr_btns = [b.text() for b in tr_card[1].findChildren(QPushButton)]
                self.assertTrue(
                    any("Model" in txt for txt in tr_btns),
                    f"Expected Model tier installer button on TRELLIS card, got {tr_btns}",
                )
                win.tabs.setCurrentIndex(0)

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

    def test_wp1_modular_controllers_and_bugfixes(self) -> None:
        """Verify WP1 controller separation, MainWindow backward compatibility, epoch guards, and fixed bugs."""
        import time as _t
        from PySide6.QtWidgets import QApplication
        from app.ui.controllers import (
            HealthController,
            HostController,
            RuntimeController,
            UpdateController,
        )
        from app.ui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            win = MainWindow(data_dir=pathlib.Path(td), sync_live_environment=False)
            try:
                # 1. All 4 modular controllers attached & initialized
                self.assertIsInstance(win.runtime_ctrl, RuntimeController)
                self.assertIsInstance(win.health_ctrl, HealthController)
                self.assertIsInstance(win.update_ctrl, UpdateController)
                self.assertIsInstance(win.host_ctrl, HostController)
                self.assertFalse(win._health_pending)

                # Backward-compatible API surface on MainWindow
                for attr in (
                    "start_all_tools",
                    "stop_all_tools",
                    "run_health_scan",
                    "open_diagnostics",
                    "run_plugin_update_check",
                    "install_and_add_tool",
                    "add_tool_to_workspace",
                    "remove_tool_from_workspace",
                    "open_trellis_installer",
                    "open_setup_wizard",
                    "run_duplicate_scan_async",
                    "btn_runtime",
                    "dup_conflict_banner",
                    "vram_bar",
                ):
                    self.assertTrue(hasattr(win, attr), f"MainWindow missing backward-compatible attr: {attr}")

                # Wait for initial probe -> stopped
                deadline = _t.monotonic() + 4.0
                while _t.monotonic() < deadline and win._runtime_state == "probing":
                    app.processEvents()
                    _t.sleep(0.05)
                self.assertEqual(win._runtime_state, "stopped")

                # 2. RuntimeController state machine + epoch guard
                c7 = next(t for t in win.tools if t.id == "context7")
                c7.in_workspace = True
                c7.installed = True
                c7.enabled = True
                prev_epoch = win._runtime_epoch
                win.start_all_tools()
                self.assertGreater(win._runtime_epoch, prev_epoch)
                deadline = _t.monotonic() + 4.0
                while _t.monotonic() < deadline and win._runtime_state != "running":
                    app.processEvents()
                    _t.sleep(0.05)
                self.assertEqual(win._runtime_state, "running")
                self.assertTrue(win.runtime_started)

                # Stale epoch health result MUST be ignored
                c7.health_state = "ok"
                win.health_ctrl.on_health_results(
                    [(c7.id, False, "error", "stale", -1, "old", "loc")],
                    live_map={},
                    silent=True,
                    epoch=win._runtime_epoch - 1,
                )
                self.assertEqual(c7.health_state, "ok")

                # 3. HealthController.run_health_scan MUST emit 4-arg health_done (with epoch_snap)
                captured_health: list[tuple] = []
                conn = win.bridge.health_done.connect(lambda *args: captured_health.append(args))
                try:
                    with (
                        mock.patch("app.ui.controllers.health_controller.scan_live_process_locations", return_value={}),
                        mock.patch(
                            "app.ui.controllers.health_controller.probe_tool_health",
                            return_value=(True, "ok", "12ms", 12, "ok", "loc"),
                        ),
                    ):
                        win.health_ctrl.run_health_scan(silent=True)
                        dl = _t.monotonic() + 3.0
                        while _t.monotonic() < dl and not captured_health:
                            app.processEvents()
                            _t.sleep(0.03)
                finally:
                    win.bridge.health_done.disconnect(conn)
                self.assertEqual(len(captured_health), 1)
                self.assertEqual(len(captured_health[0]), 4)
                self.assertEqual(captured_health[0][3], win._runtime_epoch)

                # Stop tools cleanly
                win.stop_all_tools()
                deadline = _t.monotonic() + 4.0
                while _t.monotonic() < deadline and win._runtime_state != "stopped":
                    app.processEvents()
                    _t.sleep(0.05)
                self.assertEqual(win._runtime_state, "stopped")

                # 4. UpdateController: QFileDialog available, batch skips uninstalling, atomic swap bridge emits
                import app.ui.controllers.update_controller as uc_mod

                self.assertTrue(hasattr(uc_mod, "QFileDialog"))
                win._uninstalling_tool_ids.add(c7.id)
                win.update_ctrl.run_batch_update([c7])
                self.assertFalse(win.updating_busy)
                win._uninstalling_tool_ids.discard(c7.id)

                applied_ev: list[tuple] = []
                conn_ap = win.bridge.app_apply_done.connect(lambda *args: applied_ev.append(args))
                try:
                    fake_chk = UpdateCheckResult(
                        ok=True,
                        has_update=True,
                        local_version="1.7.5",
                        remote_version="1.7.6",
                        changelog="Test",
                        release_notes_url="",
                        exe_download_url="https://github.com/DoranPierst/AIconomy/releases/download/v1.7.6/AIconomy.exe",
                        repo_url="https://github.com/DoranPierst/AIconomy",
                        can_git_pull=False,
                        message="Update available",
                    )
                    with mock.patch(
                        "app.ui.controllers.update_controller.apply_self_update",
                        return_value=(True, "swap_exe", "swapped"),
                    ):
                        win.update_ctrl.apply_app_self_update_async(fake_chk)
                        dl = _t.monotonic() + 3.0
                        while _t.monotonic() < dl and not applied_ev:
                            app.processEvents()
                            _t.sleep(0.03)
                finally:
                    win.bridge.app_apply_done.disconnect(conn_ap)
                self.assertEqual(applied_ev, [(True, "swap_exe", "swapped")])

                # 5. HostController: VRAM & DCC telemetry
                win.host_ctrl.on_vram_done("NVIDIA GeForce RTX 4070", 4096, 12288)
                self.assertTrue(win._has_nvidia_gpu)
                self.assertEqual(win._gpu_total_mb, 12288)
                self.assertIn("RTX 4070", win.vram_lbl.text())
                win.host_ctrl.on_dcc_done({"unity": True, "blender": False, "trellis_server": False})
                self.assertTrue(win.last_detected_apps["unity"])
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_wp2_dynamic_duplicate_detector_and_ui_safety(self) -> None:
        """Verify WP2 dynamic 3-category detector, safe .bak JSON/TOML cleanup, protected config.json immutability, and Qt UI."""
        from PySide6.QtWidgets import QApplication
        from app.duplicate_detector import (
            DuplicateScanReport,
            EXCESSIVE_NATIVE_SKILLS_THRESHOLD,
            clean_direct_config_conflict,
            extract_mcp_fingerprint,
            extract_skill_name,
            normalize_server_name,
            scan_duplicate_configs_and_bloat,
        )
        from app.ui.dialogs.diagnostics import DiagnosticsDialog
        from app.ui.main_window import MainWindow

        self.assertEqual(EXCESSIVE_NATIVE_SKILLS_THRESHOLD, 40)

        # 1. Pure normalization & fingerprinting checks (zero hardcoded tool names)
        self.assertEqual(normalize_server_name("plugin:wordpress"), "wordpress")
        self.assertEqual(normalize_server_name("wordpress_mcp"), "wordpress")
        self.assertEqual(
            extract_mcp_fingerprint({"serverUrl": "https://mcp.canva.com/mcp"}),
            extract_mcp_fingerprint(command="npx", args=["-y", "mcp-remote@0.18.3", "https://mcp.canva.com/mcp"]),
        )
        self.assertEqual(
            extract_mcp_fingerprint({"command": r"C:\sdk\flutter\bin\cache\dart-sdk\bin\dart.exe", "args": ["mcp-server"]}),
            extract_mcp_fingerprint(command="dart", args=["mcp-server"]),
        )

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            fake_home = base / "home"
            data_dir = base / "data"
            data_dir.mkdir(parents=True)

            # Protected internal editor configs (MUST NEVER BE MODIFIED!)
            agy_internal = fake_home / ".gemini" / "config" / "config.json"
            agy_internal.parent.mkdir(parents=True, exist_ok=True)
            agy_internal_raw = json.dumps(
                {
                    "plugins": {
                        "wordpress": {"installedFrom": {"id": "official/wordpress"}},
                        "canva": {"installedFrom": {"id": "partners/canva"}},
                        "flutter": {"installedFrom": {"id": "official/flutter"}},
                        "disabled-plug": {"enabled": False},
                    }
                },
                indent=2,
            )
            agy_internal.write_text(agy_internal_raw, encoding="utf-8")

            cld_internal = fake_home / ".claude" / "settings.json"
            cld_internal.parent.mkdir(parents=True, exist_ok=True)
            cld_internal_raw = json.dumps({"enabledPlugins": {"off-claude-plug@mkt": False}}, indent=2)
            cld_internal.write_text(cld_internal_raw, encoding="utf-8")

            cur_internal = fake_home / ".cursor" / "User" / "settings.json"
            cur_internal.parent.mkdir(parents=True, exist_ok=True)
            cur_internal_raw = json.dumps({"editor.fontSize": 14}, indent=2)
            cur_internal.write_text(cur_internal_raw, encoding="utf-8")

            # AGY native plugins: wordpress (MCP), canva (MCP), flutter (MCP), disabled-plug (disabled!), aiconomy-caveman (managed!)
            agy_plugs = fake_home / ".gemini" / "config" / "plugins"
            (agy_plugs / "wordpress").mkdir(parents=True)
            (agy_plugs / "wordpress" / "plugin.json").write_text('{"name":"wordpress","displayName":"WordPress"}', encoding="utf-8")
            (agy_plugs / "wordpress" / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"wordpress": {"command": "npx", "args": ["-y", "@automattic/mcp-wordpress-remote@0.5.0"]}}}),
                encoding="utf-8",
            )

            (agy_plugs / "canva").mkdir(parents=True)
            (agy_plugs / "canva" / "plugin.json").write_text('{"name":"canva","displayName":"Canva"}', encoding="utf-8")
            (agy_plugs / "canva" / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"canva": {"serverUrl": "https://mcp.canva.com/mcp"}}}),
                encoding="utf-8",
            )
            # Inactive skills MUST be excluded
            (agy_plugs / "canva" / "inactive-skills" / "dup-skill").mkdir(parents=True)
            (agy_plugs / "canva" / "inactive-skills" / "dup-skill" / "SKILL.md").write_text("---\nname: shared-skill\n---\n", encoding="utf-8")

            (agy_plugs / "flutter").mkdir(parents=True)
            (agy_plugs / "flutter" / "plugin.json").write_text('{"name":"flutter","displayName":"Flutter"}', encoding="utf-8")
            (agy_plugs / "flutter" / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"dart-mcp-server": {"command": r"C:\tools\flutter\bin\cache\dart-sdk\bin\dart.exe", "args": ["mcp-server"]}}}),
                encoding="utf-8",
            )

            # Disabled native plugin MUST NOT trigger conflicts
            (agy_plugs / "disabled-plug").mkdir(parents=True)
            (agy_plugs / "disabled-plug" / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"disabled-srv": {"url": "https://disabled.example.com/mcp"}}}),
                encoding="utf-8",
            )

            # AIconomy-managed plugin MUST NOT be flagged as conflicting native plugin
            (agy_plugs / "aiconomy-caveman").mkdir(parents=True)
            (agy_plugs / "aiconomy-caveman" / ".aiconomy_managed").write_text("managed-by-aiconomy:caveman\n", encoding="utf-8")

            # Two distinct plugins with `<plugin>/skills/SKILL.md` (no frontmatter) MUST NOT falsely collide as "skills"
            (agy_plugs / "alpha-pack" / "skills").mkdir(parents=True)
            (agy_plugs / "alpha-pack" / "skills" / "SKILL.md").write_text("# Alpha Pack\n", encoding="utf-8")
            (agy_plugs / "beta-pack" / "skills").mkdir(parents=True)
            (agy_plugs / "beta-pack" / "skills" / "SKILL.md").write_text("# Beta Pack\n", encoding="utf-8")
            self.assertEqual(extract_skill_name(agy_plugs / "alpha-pack" / "skills" / "SKILL.md"), "alpha-pack")
            self.assertEqual(extract_skill_name(agy_plugs / "beta-pack" / "skills" / "SKILL.md"), "beta-pack")

            # Intra-editor 3x duplicated skill + 2x duplicated MCP + >40 skills bloat
            for idx, pname in enumerate(("pack-one", "pack-two", "pack-three")):
                sk_d = agy_plugs / pname / "skills" / "shared-cred"
                sk_d.mkdir(parents=True)
                (sk_d / "SKILL.md").write_text("---\nname: shared-cred\n---\n# Creds\n", encoding="utf-8")
                if idx < 2:
                    (agy_plugs / pname / "mcp_config.json").write_text(
                        json.dumps({"mcpServers": {"dev-docs": {"serverUrl": "https://docs.example.dev/mcp"}}}),
                        encoding="utf-8",
                    )
            for k in range(42):
                d_many = agy_plugs / "big-pack" / "skills" / f"extra-skill-{k:02d}"
                d_many.mkdir(parents=True)
                (d_many / "SKILL.md").write_text(f"---\nname: extra-skill-{k:02d}\n---\n", encoding="utf-8")

            # Disabled Claude plugin MUST be skipped
            cld_off = fake_home / ".claude" / "plugins" / "off-claude-plug"
            cld_off.mkdir(parents=True)
            (cld_off / ".mcp.json").write_text(
                json.dumps({"mcpServers": {"off-cld": {"url": "https://off.claude.example/mcp"}}}),
                encoding="utf-8",
            )

            # Codex native plugin + unmanaged external config.toml conflict (Category 1 TOML)
            cdx_plug = fake_home / ".codex" / "plugins" / "canva"
            cdx_plug.mkdir(parents=True)
            (cdx_plug / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"canva": {"url": "https://mcp.canva.com/mcp"}}}),
                encoding="utf-8",
            )
            cdx_cfg = fake_home / ".codex" / "config.toml"
            cdx_cfg.write_text(
                '[mcp_servers.canva]\nurl = "https://mcp.canva.com/mcp"\n\n'
                '[mcp_servers.canva.env]\nFOO = "bar"\n\n'
                '[mcp_servers.keep_me]\ncommand = "node"\nargs = ["keep.js"]\n',
                encoding="utf-8",
            )

            # AGY external mcp_config.json:
            # - `wordpress`: UNMANAGED user entry -> Category 1!
            # - `canva`: MANAGED by AIconomy ledger + enabled tool -> NOT Category 1 (handled by Category 2!)
            # - `disabled-srv`: matches disabled plugin -> NOT flagged!
            # - `user-own`: unique user entry -> preserved!
            agy_mcp = fake_home / ".gemini" / "config" / "mcp_config.json"
            agy_mcp.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "wordpress": {"command": "npx", "args": ["-y", "@automattic/mcp-wordpress-remote@0.4.0"]},
                            "canva": {"command": "npx", "args": ["-y", "mcp-remote@0.18.3", "https://mcp.canva.com/mcp"]},
                            "disabled-srv": {"url": "https://disabled.example.com/mcp"},
                            "user-own": {"command": "python", "args": ["-m", "my_custom_mcp"]},
                        }
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            # Write AIconomy ledger marking ONLY `canva` as AIconomy-managed
            ledger_file = data_dir / "aiconomy-managed-mcp.json"
            ledger_file.write_text(
                json.dumps({"version": 1, "files": {os.path.normcase(str(agy_mcp.resolve())): ["canva"]}}),
                encoding="utf-8",
            )

            # Enable `canva_mcp` and `flutter_dart_mcp` in AIconomy tools (wordpress_mcp stays OFF)
            tools = build_default_catalog(data_dir=data_dir)
            for tid in ("canva_mcp", "flutter_dart_mcp"):
                t_obj = next(t for t in tools if t.id == tid)
                t_obj.in_workspace = True
                t_obj.installed = True
                t_obj.enabled = True
                t_obj.clients = {"AGY": True, "CDX": False, "CLD": False, "CUR": False}

            report = scan_duplicate_configs_and_bloat(tools, home_dir=fake_home, data_dir=data_dir, lang="en")
            self.assertTrue(report.has_issues)
            self.assertGreater(report.total_wasted_tokens_est, 0)

            # Category 1 assertions
            cat1_keys = {(i.editor, i.server_key) for i in report.direct_conflicts}
            self.assertIn(("AGY", "wordpress"), cat1_keys)
            self.assertIn(("CDX", "canva"), cat1_keys)
            # Managed `canva` in AGY MUST NOT be double-counted in Category 1; disabled plugin MUST NOT be flagged
            self.assertNotIn(("AGY", "canva"), cat1_keys)
            self.assertNotIn(("AGY", "disabled-srv"), cat1_keys)

            # Category 2 assertions
            cat2_pairs = {(i.editor, i.aiconomy_tool_id, i.native_plugin_id) for i in report.aiconomy_conflicts}
            self.assertIn(("AGY", "canva_mcp", "canva"), cat2_pairs)
            self.assertIn(("AGY", "flutter_dart_mcp", "flutter"), cat2_pairs)

            # Category 3 assertions
            bloat_ids = {i.issue_id: i for i in report.intra_bloat_issues}
            self.assertIn("cat3_skill:AGY:shared-cred", bloat_ids)
            self.assertEqual(bloat_ids["cat3_skill:AGY:shared-cred"].occurrence_count, 3)
            self.assertIn("cat3_mcp:AGY:url:docs.example.dev/mcp", bloat_ids)
            self.assertEqual(bloat_ids["cat3_mcp:AGY:url:docs.example.dev/mcp"].occurrence_count, 2)
            self.assertIn("cat3_bloat:AGY", bloat_ids)
            self.assertGreater(bloat_ids["cat3_bloat:AGY"].occurrence_count, 40)
            self.assertNotIn("cat3_skill:AGY:skills", bloat_ids)
            self.assertNotIn("cat3_skill:AGY:shared-skill", bloat_ids)

            # Hard security boundary: clean_direct_config_conflict MUST REFUSE protected internal configs & plugin dirs!
            for forbidden in (agy_internal, cld_internal, cur_internal, agy_plugs / "wordpress" / "mcp_config.json"):
                ok_f, _msg_f = clean_direct_config_conflict(forbidden, "wordpress", lang="en")
                self.assertFalse(ok_f, f"Security boundary breached for {forbidden}")

            # Safe Category 1 cleanup on AGY JSON and CDX TOML
            ok_agy, _ = clean_direct_config_conflict(agy_mcp, "wordpress", "json", lang="en")
            self.assertTrue(ok_agy)
            self.assertTrue(agy_mcp.with_name("mcp_config.json.aiconomy-orig.bak").is_file())
            self.assertTrue(agy_mcp.with_name("mcp_config.json.bak").is_file())
            after_agy = json.loads(agy_mcp.read_text(encoding="utf-8"))
            self.assertNotIn("wordpress", after_agy["mcpServers"])
            self.assertIn("user-own", after_agy["mcpServers"])
            self.assertIn("canva", after_agy["mcpServers"])

            ok_cdx, _ = clean_direct_config_conflict(cdx_cfg, "canva", "toml", lang="en")
            self.assertTrue(ok_cdx)
            self.assertTrue(cdx_cfg.with_name("config.toml.aiconomy-orig.bak").is_file())
            self.assertTrue(cdx_cfg.with_name("config.toml.bak").is_file())
            after_cdx = tomllib.loads(cdx_cfg.read_text(encoding="utf-8"))
            self.assertNotIn("canva", after_cdx.get("mcp_servers", {}))
            self.assertIn("keep_me", after_cdx.get("mcp_servers", {}))

            # Protected internal editor configs MUST remain 100% byte-for-byte untouched!
            self.assertEqual(agy_internal.read_text(encoding="utf-8"), agy_internal_raw)
            self.assertEqual(cld_internal.read_text(encoding="utf-8"), cld_internal_raw)
            self.assertEqual(cur_internal.read_text(encoding="utf-8"), cur_internal_raw)

            # Headless Qt UI: dup_conflict_banner hidden by default & when clean, shown ONLY with real issues
            app = QApplication.instance() or QApplication([])
            win = MainWindow(data_dir=data_dir, sync_live_environment=False)
            try:
                self.assertTrue(win.dup_conflict_banner.isHidden())
                win._on_duplicate_scan_done(DuplicateScanReport())
                self.assertTrue(win.dup_conflict_banner.isHidden())
                win._on_duplicate_scan_done(report)
                self.assertFalse(win.dup_conflict_banner.isHidden())
                self.assertIn(str(len(report.issues)), win.dup_conflict_lbl.text())

                # DiagnosticsDialog Tab 1 renders cards while preserving Tab 0 widgets
                dlg = DiagnosticsDialog(win, initial_tab=DiagnosticsDialog.TAB_DUPLICATES)
                try:
                    self.assertEqual(dlg.diag_tabs.currentIndex(), DiagnosticsDialog.TAB_DUPLICATES)
                    self.assertTrue(hasattr(dlg, "tbl"))
                    self.assertTrue(hasattr(dlg, "client_cmb"))
                    self.assertTrue(hasattr(dlg, "detail_box"))
                    self.assertGreater(dlg.dup_cards_lay.count(), len(report.issues) - 1)
                finally:
                    dlg.close()
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_wp3_official_catalog_expansion_and_dart_support(self) -> None:
        """Verify 8 new official catalog plugins, pinned versions, OAuth specs, EN/TR parity, and Dart SDK handling."""
        from app.catalog import ALL_TAG_IDS, LIBRARY_CATEGORY_IDS, localized_tool_text
        from app.mcp_config import MCP_REMOTE_NPX_SPEC as CFG_MCP_REMOTE
        from app.oauth import MCP_REMOTE_NPX_SPEC as OAUTH_MCP_REMOTE
        from app.plugins import can_uninstall_tool_from_disk, check_single_tool_update, install_library_tool

        self.assertEqual(OAUTH_MCP_REMOTE, "mcp-remote@0.18.3")
        self.assertEqual(CFG_MCP_REMOTE, OAUTH_MCP_REMOTE)

        doc = load_catalog_document(force_reload=True)
        self.assertGreaterEqual(int(doc.get("catalog_revision", 0)), 168)
        lib_specs = build_library_catalog()
        self.assertEqual(len(lib_specs), 100)
        all_specs = build_default_catalog()
        self.assertEqual(len(all_specs), 117)

        by_id = {t.id: t for t in lib_specs}
        new_ids = (
            "wordpress_mcp",
            "firebase_mcp",
            "canva_mcp",
            "flutter_dart_mcp",
            "coderabbit_mcp",
            "virustotal_mcp",
            "google_maps_mcp",
            "gemini_api_docs_mcp",
            "mobile_mcp",
            "flutter_dart_skills",
            "android_cli_skills",
            "cloudflare_skills",
            "earshot_skills",
            "clipwing_sfx_skills",
        )
        for tid in new_ids:
            self.assertIn(tid, by_id, f"Missing new catalog tool: {tid}")
            sp = by_id[tid]
            self.assertFalse(sp.in_workspace, f"{tid} must start out of workspace")
            self.assertFalse(sp.installed, f"{tid} must start uninstalled")
            self.assertFalse(sp.enabled, f"{tid} must start disabled")
            self.assertNotIn("@latest", sp.install_cmd)
            for a in sp.mcp_args:
                self.assertNotIn("@latest", a)
            self.assertIn(sp.category, LIBRARY_CATEGORY_IDS)
            for tg in sp.tags:
                self.assertIn(tg, ALL_TAG_IDS)
            self.assertNotEqual(localized_tool_text(sp, "summary", "tr"), sp.summary)
            self.assertNotEqual(localized_tool_text(sp, "details", "tr"), sp.details)
            self.assertNotEqual(localized_tool_text(sp, "when_to_use", "tr"), sp.when_to_use)

        # Specific verified configurations
        self.assertFalse(by_id["firebase_mcp"].vault_key_required)
        self.assertEqual(by_id["firebase_mcp"].mcp_args, ["-y", "firebase-tools@15.40.0", "mcp"])
        self.assertTrue(by_id["wordpress_mcp"].has_gear)
        self.assertEqual(by_id["wordpress_mcp"].param_env_var, "WP_API_URL")

        for oa_id, exp_url in (
            ("canva_mcp", "https://mcp.canva.com/mcp"),
            ("coderabbit_mcp", "https://mcp.coderabbit.ai/"),
            ("virustotal_mcp", "https://ai.virustotal.com/mcp"),
        ):
            self.assertIn(oa_id, OAUTH_TOOL_SPECS)
            self.assertEqual(OAUTH_TOOL_SPECS[oa_id].remote_mcp_url, exp_url)
            self.assertTrue(by_id[oa_id].has_gear)
            self.assertEqual(by_id[oa_id].auth_mode, "oauth")

        # Flutter/Dart MCP: built-in SDK server, no false monorepo GitHub tag updates, safe install check
        dart_tool = by_id["flutter_dart_mcp"]
        self.assertEqual(dart_tool.mcp_command, "dart")
        self.assertEqual(dart_tool.mcp_args, ["mcp-server"])
        self.assertFalse(can_uninstall_tool_from_disk(dart_tool))
        with mock.patch("app.plugins.resolve_github_latest_release_web", side_effect=AssertionError("Must not query monorepo tag!")):
            chk = check_single_tool_update(dart_tool)
            self.assertFalse(chk.has_update)
        with mock.patch("app.plugins.resolve_dart_executable", return_value=""):
            ok_miss, _v, msg_miss, _r = install_library_tool(dart_tool, set(), lang="en")
            self.assertFalse(ok_miss)
            self.assertIn("Dart", msg_miss)
        with (
            mock.patch("app.plugins.resolve_dart_executable", return_value=r"C:\flutter\bin\dart.bat"),
            mock.patch("app.plugins._run_isolated_cmd", return_value=subprocess.CompletedProcess(["dart", "--version"], 0, "Dart SDK version: 3.9.0", "")),
        ):
            ok_found, _v, _msg_found, _r = install_library_tool(dart_tool, set(), lang="tr")
            self.assertTrue(ok_found)

        # Mobile MCP + Flutter & Dart Official Skills + runtime diagnostics + Dart cache auto-heal
        mob_tool = by_id["mobile_mcp"]
        self.assertEqual(mob_tool.mcp_args, ["-y", "@mobilenext/mobile-mcp@1.0.23"])
        fskills_tool = by_id["flutter_dart_skills"]
        self.assertEqual(fskills_tool.kind, "skill_pack")
        self.assertEqual(fskills_tool.gear_kind, "skill_pack")
        self.assertTrue(fskills_tool.has_gear)

        from app.environment import parse_winget_progress_line, required_runtimes_for_tools
        from app.diagnostics import _try_clean_corrupt_dart_mcp_cache

        p_sz = parse_winget_progress_line("  ██████░░  512 MB / 1.00 GB", "Android SDK / ADB", is_tr=True)
        self.assertIsNotNone(p_sz)
        self.assertEqual(p_sz[0], 45)
        self.assertIn("%50", p_sz[1])
        self.assertIn("512 MB / 1.00 GB", p_sz[1])
        p_hash = parse_winget_progress_line("Successfully verified installer hash", "Android SDK / ADB", is_tr=False)
        self.assertEqual(p_hash[0], 88)
        p_inst = parse_winget_progress_line("Starting package install...", "Android SDK / ADB", is_tr=True)
        self.assertEqual(p_inst[0], 92)
        p_done = parse_winget_progress_line("Successfully installed", "Android SDK / ADB", is_tr=True)
        self.assertEqual(p_done[0], 100)

        req_mob = required_runtimes_for_tools([mob_tool])
        self.assertEqual(set(req_mob.keys()), {"node", "android_sdk"})
        req_acli = required_runtimes_for_tools([by_id["android_cli_skills"]])
        self.assertEqual(set(req_acli.keys()), {"git", "android_sdk"})
        req_ear = required_runtimes_for_tools([by_id["earshot_skills"]])
        self.assertEqual(set(req_ear.keys()), {"git", "uv"})
        req_flt = required_runtimes_for_tools([dart_tool, fskills_tool])
        self.assertEqual(set(req_flt.keys()), {"flutter", "git"})

        with tempfile.TemporaryDirectory() as td_dart:
            bundle = pathlib.Path(td_dart) / "Dart" / "install" / "app-bundles" / "dart_mcp_server"
            bundle.mkdir(parents=True, exist_ok=True)
            (bundle / "corrupt.snapshot").write_text("bad", encoding="utf-8")
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": td_dart}):
                cleaned = _try_clean_corrupt_dart_mcp_cache(
                    r"C:\flutter\bin\dart.bat",
                    ["mcp-server"],
                    "FileSystemException: dart_mcp_server app-bundles cache error",
                )
            self.assertTrue(cleaned)
            self.assertFalse(bundle.exists())

    def test_wp2_wp3_edge_cases_toml_fingerprints_and_diag_actions(self) -> None:
        """Verify legacy managed-plugin exclusion, interpreter/flag fingerprints, inline/indented TOML cleanup, Dart exe preference, and Tab 1 UI clicks."""
        import os as _os
        import time as _t
        import tomllib
        from PySide6.QtWidgets import QApplication, QLabel, QPushButton
        from app.duplicate_detector import (
            clean_direct_config_conflict,
            extract_mcp_fingerprint,
            normalize_server_name,
            scan_duplicate_configs_and_bloat,
        )
        from app.mcp_config import build_effective_stdio_spec
        from app.plugins import resolve_dart_executable
        from app.ui.dialogs.diagnostics import DiagnosticsDialog
        from app.ui.main_window import MainWindow

        # 1. Interpreter script fingerprint collision protection + flag parsing
        fp_alpha = extract_mcp_fingerprint({"command": "node", "args": ["/plugins/alpha/dist/index.js"]})
        fp_beta = extract_mcp_fingerprint({"command": "node", "args": ["/plugins/beta/dist/index.js"]})
        self.assertNotEqual(fp_alpha, fp_beta)
        fp_py_a = extract_mcp_fingerprint({"command": "python", "args": ["C:/tools/proj_a/src/server.py"]})
        fp_py_b = extract_mcp_fingerprint({"command": "python", "args": ["C:/tools/proj_b/src/server.py"]})
        self.assertNotEqual(fp_py_a, fp_py_b)
        self.assertEqual(
            extract_mcp_fingerprint({"command": "python", "args": ["-m", "my_custom_mcp"]}),
            "bin:python:-m:my_custom_mcp",
        )
        self.assertEqual(
            extract_mcp_fingerprint({"command": "npx", "args": ["-y", "-p", "@scope/my-mcp@1.2.3", "my-bin"]}),
            "npm:@scope/my-mcp",
        )
        self.assertEqual(
            extract_mcp_fingerprint({"command": "uvx", "args": ["--from=my_pkg==2.0.0", "my-cmd"]}),
            "pypi:my-pkg",
        )
        self.assertEqual(normalize_server_name("plugin:wordpress:wordpress"), "wordpress")
        self.assertEqual(normalize_server_name("mcp-server-wordpress-plugin"), "wordpress")

        # 2. Inline TOML, dotted TOML, and indented-section preservation during cleanup
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            toml_inline = root / "config.toml"
            toml_inline.write_text(
                '[mcp_servers]\n'
                'wordpress = { command = "npx", args = ["-y", "@automattic/mcp-wordpress-remote@0.5.6"] }\n'
                'keepme = { command = "npx", args = ["-y", "@upstash/context7-mcp@2.1.0"] }\n\n'
                '  [user_profile]\n'
                '  model = "o3"\n',
                encoding="utf-8",
            )
            ok_in, _m_in = clean_direct_config_conflict(toml_inline, "wordpress", "toml", lang="en")
            self.assertTrue(ok_in)
            parsed_in = tomllib.loads(toml_inline.read_text(encoding="utf-8"))
            self.assertNotIn("wordpress", parsed_in.get("mcp_servers", {}))
            self.assertIn("keepme", parsed_in.get("mcp_servers", {}))
            self.assertEqual(parsed_in.get("user_profile", {}).get("model"), "o3")

            toml_indented = root / "indented_dir" / "config.toml"
            toml_indented.parent.mkdir(parents=True, exist_ok=True)
            toml_indented.write_text(
                'mcp_servers.dotted_wp = { command = "npx", args = ["-y", "@automattic/mcp-wordpress-remote"] }\n\n'
                '  [mcp_servers.wordpress]\n'
                '  command = "npx"\n'
                '  args = ["-y", "@automattic/mcp-wordpress-remote@0.5.6"]\n\n'
                '  [user_profile]\n'
                '  model = "o4-mini"\n',
                encoding="utf-8",
            )
            ok_ind, _m_ind = clean_direct_config_conflict(toml_indented, "wordpress", "toml", lang="en")
            self.assertTrue(ok_ind)
            parsed_ind = tomllib.loads(toml_indented.read_text(encoding="utf-8"))
            self.assertNotIn("wordpress", parsed_ind.get("mcp_servers", {}))
            self.assertIn("dotted_wp", parsed_ind.get("mcp_servers", {}))
            self.assertEqual(parsed_ind.get("user_profile", {}).get("model"), "o4-mini")

            ok_dot, _m_dot = clean_direct_config_conflict(toml_indented, "dotted_wp", "toml", lang="en")
            self.assertTrue(ok_dot)
            parsed_dot = tomllib.loads(toml_indented.read_text(encoding="utf-8"))
            self.assertNotIn("dotted_wp", parsed_dot.get("mcp_servers", {}))
            self.assertEqual(parsed_dot.get("user_profile", {}).get("model"), "o4-mini")

        # 3. Legacy Turkish AIconomy-managed plugin exclusion, corrupt JSON tolerance, repo_slug safety, and real Tab 1 UI clicks
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            fake_home = pathlib.Path(td) / "home"
            data_dir = pathlib.Path(td) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)

            agy_plugs = fake_home / ".gemini" / "config" / "plugins"
            # Legacy AIconomy-managed plugin (old Turkish brand, NO .aiconomy_managed file)
            legacy_managed = agy_plugs / "blender-skills"
            (legacy_managed / "skills" / "lighting").mkdir(parents=True, exist_ok=True)
            (legacy_managed / "plugin.json").write_text(
                json.dumps(
                    {
                        "name": "blender-skills",
                        "description": "94 uzman Blender üretim skill paketi (AI Araç Merkezi tarafından seçici yönetilir)",
                        "repository": "https://github.com/arjun988/blender-skills",
                    }
                ),
                encoding="utf-8",
            )
            (legacy_managed / "skills" / "lighting" / "SKILL.md").write_text("---\nname: lighting\n---\n", encoding="utf-8")

            # Corrupt plugin.json should never crash scanner
            corrupt_plug = agy_plugs / "broken-plug"
            corrupt_plug.mkdir(parents=True, exist_ok=True)
            (corrupt_plug / "plugin.json").write_text("{not valid json", encoding="utf-8")

            # Native plugin with special HTML chars in displayName + MCP server
            wp_plug = agy_plugs / "wordpress"
            wp_plug.mkdir(parents=True, exist_ok=True)
            (wp_plug / "plugin.json").write_text(
                json.dumps({"name": "wordpress", "displayName": "WordPress <Official> & Co"}),
                encoding="utf-8",
            )
            (wp_plug / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"wordpress": {"command": "npx", "args": ["-y", "@automattic/mcp-wordpress-remote@0.5.6"]}}}),
                encoding="utf-8",
            )

            # Skill-only native plugin sharing same repo_url as an MCP tool -> MUST NOT false-match MCP tool
            skill_only_plug = agy_plugs / "firebase-skills-only"
            (skill_only_plug / "skills" / "fb-guide").mkdir(parents=True, exist_ok=True)
            (skill_only_plug / "plugin.json").write_text(
                json.dumps({"name": "firebase-skills-only", "repository": "https://github.com/firebase/firebase-tools"}),
                encoding="utf-8",
            )
            (skill_only_plug / "skills" / "fb-guide" / "SKILL.md").write_text("---\nname: fb-guide\n---\n", encoding="utf-8")

            # Two active native plugins duplicating a skill -> Category 3 with native_plugin_dir populated
            for p_nm in ("dup_a", "dup_b"):
                p_dir = agy_plugs / p_nm
                (p_dir / "skills" / "shared-sk").mkdir(parents=True, exist_ok=True)
                (p_dir / "plugin.json").write_text(json.dumps({"name": p_nm}), encoding="utf-8")
                (p_dir / "skills" / "shared-sk" / "SKILL.md").write_text("---\nname: shared-sk\n---\n", encoding="utf-8")

            # Canva native MCP plugin -> Category 2 conflict with HTML special chars in displayName
            canva_plug = agy_plugs / "canva"
            canva_plug.mkdir(parents=True, exist_ok=True)
            (canva_plug / "plugin.json").write_text(
                json.dumps({"name": "canva", "displayName": "Canva <Official> & Co"}),
                encoding="utf-8",
            )
            (canva_plug / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"canva": {"url": "https://mcp.canva.com/mcp"}}}),
                encoding="utf-8",
            )

            # External AGY mcp_config.json with Category 1 direct conflict (`wordpress`)
            agy_mcp_cfg = fake_home / ".gemini" / "config" / "mcp_config.json"
            agy_mcp_cfg.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "wordpress": {"command": "npx", "args": ["-y", "@automattic/mcp-wordpress-remote@0.5.6"]},
                            "user_keep": {"command": "npx", "args": ["-y", "custom-user-srv@1.0.0"]},
                        }
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            win = MainWindow(data_dir=data_dir, sync_live_environment=False)
            try:
                bs = next(t for t in win.tools if t.id == "blender_skills")
                bs.in_workspace = True
                bs.enabled = True
                bs.clients["AGY"] = True

                fb = next(t for t in win.tools if t.id == "firebase_mcp")
                fb.in_workspace = True
                fb.enabled = True
                fb.clients["AGY"] = True

                cv = next(t for t in win.tools if t.id == "canva_mcp")
                cv.in_workspace = True
                cv.enabled = True
                cv.clients["AGY"] = True

                rep = scan_duplicate_configs_and_bloat(win.tools, home_dir=fake_home, data_dir=data_dir, lang=win.lang)
                self.assertEqual(rep.lang, win.lang)
                # Legacy blender-skills MUST NOT trigger Category 2 self-conflict
                self.assertFalse(any(i.aiconomy_tool_id == "blender_skills" for i in rep.aiconomy_conflicts))
                # Skill-only firebase plugin sharing repo_url MUST NOT falsely conflict with firebase_mcp
                self.assertFalse(any(i.aiconomy_tool_id == "firebase_mcp" for i in rep.aiconomy_conflicts))
                # Canva MCP MUST trigger Category 2
                self.assertTrue(any(i.aiconomy_tool_id == "canva_mcp" for i in rep.aiconomy_conflicts))
                # Category 1 direct conflict (`wordpress`) detected
                self.assertTrue(any(i.server_key == "wordpress" for i in rep.direct_conflicts))
                # Category 3 intra_editor_bloat MUST populate native_plugin_dir so UI button renders
                self.assertTrue(rep.intra_bloat_issues)
                self.assertTrue(all(bool(i.native_plugin_dir) for i in rep.intra_bloat_issues))

                # Open DiagnosticsDialog Tab 1, verify HTML escaping + real button clicks
                win._on_duplicate_scan_done(rep)
                dlg = DiagnosticsDialog(win, initial_tab=DiagnosticsDialog.TAB_DUPLICATES)
                try:
                    dlg._dup_home_dir = fake_home
                    # HTML-escaped title present
                    lbl_texts = [lbl.text() for lbl in dlg.dup_cards_host.findChildren(QLabel)]
                    self.assertTrue(any("&lt;Official&gt;" in txt and "&amp;" in txt for txt in lbl_texts))

                    # Single top-bar Open Plugin Folder button visible (no per-card clutter) + Action button on Cat 3
                    self.assertFalse(dlg.btn_dup_open_root.isHidden())
                    btns = dlg.dup_cards_host.findChildren(QPushButton)
                    btn_texts = [b.text() for b in btns]
                    self.assertIn(tr(dlg.lang, "dup_btn_action"), btn_texts)

                    # Click "Safe Clean (.bak)" button and wait for rescan
                    clean_btn = next(b for b in btns if "Safe Clean" in b.text() or "Güvenli Temizle" in b.text())
                    clean_btn.click()
                    deadline = _t.monotonic() + 3.0
                    while _t.monotonic() < deadline and (dlg._dup_scanning or (dlg._dup_report and dlg._dup_report.direct_conflicts)):
                        app.processEvents()
                        _t.sleep(0.05)
                    self.assertNotIn("wordpress", json.loads(agy_mcp_cfg.read_text(encoding="utf-8"))["mcpServers"])
                    self.assertFalse(dlg._dup_report.direct_conflicts)

                    # Cat 2 card exposes clean "Keep AIconomy" & "Keep AGY" choice; removing AIconomy copy with backup resolves conflict
                    btns2 = [b.text() for b in dlg.dup_cards_host.findChildren(QPushButton)]
                    self.assertIn(tr(dlg.lang, "dup_btn_keep_aiconomy"), btns2)
                    self.assertIn(tr(dlg.lang, "dup_btn_keep_editor", editor="AGY"), btns2)
                    cat2_issue = dlg._dup_report.aiconomy_conflicts[0]
                    dlg._remove_aiconomy_tool_copy(cat2_issue, create_backup=True)
                    deadline = _t.monotonic() + 3.0
                    while _t.monotonic() < deadline and (dlg._dup_scanning or (dlg._dup_report and dlg._dup_report.aiconomy_conflicts)):
                        app.processEvents()
                        _t.sleep(0.05)
                    self.assertFalse(cv.enabled)
                    self.assertFalse(cv.in_workspace)
                    self.assertFalse(dlg._dup_report.aiconomy_conflicts)
                    self.assertTrue(any(p.name.endswith(".backup") for p in win.data_dir.iterdir()))
                finally:
                    dlg.close()
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

        # 4. Dart SDK resolution prefers native dart.exe over dart.bat, and wraps .bat in cmd /c on Windows
        with tempfile.TemporaryDirectory() as td:
            fl_root = pathlib.Path(td) / "flutter"
            fl_bin = fl_root / "bin"
            dart_exe = fl_root / "bin" / "cache" / "dart-sdk" / "bin" / ("dart.exe" if _os.name == "nt" else "dart")
            dart_bat = fl_bin / ("dart.bat" if _os.name == "nt" else "dart")
            fl_exe = fl_bin / ("flutter.bat" if _os.name == "nt" else "flutter")
            dart_exe.parent.mkdir(parents=True, exist_ok=True)
            dart_exe.write_text("", encoding="utf-8")
            dart_bat.write_text("", encoding="utf-8")
            fl_exe.write_text("", encoding="utf-8")

            def _fake_resolve(cmd_name: str) -> str:
                if cmd_name == "dart":
                    return ""
                if cmd_name == "flutter":
                    return str(fl_exe)
                return ""

            with (
                mock.patch("app.plugins.resolve_executable_no_cwd", side_effect=_fake_resolve),
                mock.patch.dict(_os.environ, {"DART_SDK": "", "FLUTTER_ROOT": ""}, clear=False),
            ):
                resolved = resolve_dart_executable()
                self.assertEqual(pathlib.Path(resolved).resolve(), dart_exe.resolve())

            if _os.name == "nt":
                dart_tool = next(t for t in build_library_catalog() if t.id == "flutter_dart_mcp")
                vault = WindowsDpapiVault(pathlib.Path(td) / "vault.json")
                with (
                    mock.patch("app.mcp_config.resolve_executable_no_cwd", return_value=str(dart_bat)),
                ):
                    cmd, args, _env = build_effective_stdio_spec(dart_tool, vault, wrap_windows_npx=True)
                    self.assertEqual(cmd, "cmd")
                    self.assertEqual(args[:2], ["/c", str(dart_bat)])

    def test_v181_pyinstaller_dll_dir_isolation_and_native_plugin_backup_restore(self) -> None:
        """Verify SetDllDirectoryW _MEI isolation, detached updater relauncher, sibling .backup disable/backup/restore, and Qt Tab 1 escaping."""
        import ctypes
        from PySide6.QtWidgets import QApplication, QCheckBox, QPushButton
        from app.duplicate_detector import (
            backup_native_plugin_dir,
            disable_native_plugin_to_backup,
            list_disabled_native_plugins,
            remove_native_plugin_dir,
            restore_disabled_native_plugin,
            scan_duplicate_configs_and_bloat,
        )
        from app.host_apps import without_pyinstaller_dll_dir
        from app.ui.dialogs.diagnostics import DiagnosticsDialog
        from app.ui.main_window import MainWindow
        from app.updater import perform_exe_atomic_swap

        # 1. without_pyinstaller_dll_dir clears SetDllDirectoryW(None) during child Popen and restores previous path
        set_calls: list[object] = []

        def _fake_get_dll_dir(_n: int, buf: ctypes.Array) -> int:
            val = r"C:\Temp\_MEI_FAKE_1234"
            buf.value = val
            return len(val)

        def _fake_set_dll_dir(path_val: object) -> int:
            set_calls.append(path_val)
            return 1

        fake_k32 = mock.Mock()
        fake_k32.GetDllDirectoryW.side_effect = _fake_get_dll_dir
        fake_k32.SetDllDirectoryW.side_effect = _fake_set_dll_dir
        with (
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch.object(ctypes, "windll", mock.Mock(kernel32=fake_k32), create=True),
        ):
            with without_pyinstaller_dll_dir():
                self.assertEqual(set_calls, [None])
            self.assertEqual(set_calls, [None, r"C:\Temp\_MEI_FAKE_1234"])

        # 2. perform_exe_atomic_swap spawns detached PowerShell with close_fds=True, cwd=exe.parent, DEVNULL stdio, and boot-PID wait
        with tempfile.TemporaryDirectory() as td:
            cur_e = pathlib.Path(td) / "AIconomy.exe"
            new_e = pathlib.Path(td) / "AIconomy.exe.new"
            cur_e.write_bytes(b"MZold")
            new_e.write_bytes(b"MZnew")
            with mock.patch("subprocess.Popen") as m_pop:
                perform_exe_atomic_swap(cur_e, new_e, spawn_relauncher=True)
                self.assertTrue(m_pop.called)
                kw = m_pop.call_args.kwargs
                self.assertEqual(pathlib.Path(kw["cwd"]).resolve(), pathlib.Path(td).resolve())
                self.assertTrue(kw.get("close_fds"))
                self.assertEqual(kw.get("stdin"), subprocess.DEVNULL)
                self.assertEqual(kw.get("stdout"), subprocess.DEVNULL)
                self.assertEqual(kw.get("stderr"), subprocess.DEVNULL)
                self.assertIn("AICONOMY_BOOT_PID", kw.get("env") or {})

        # 3. Safe sibling .backup backup, disable, security refusal, and 1-click restore (never touches config.json!)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            home = pathlib.Path(td) / "home"
            cfg_dir = home / ".gemini" / "config"
            plugs_dir = cfg_dir / "plugins"
            p_alpha = plugs_dir / "alpha-science"
            p_beta = plugs_dir / "beta-science"
            for p_dir, nm in ((p_alpha, "alpha-science"), (p_beta, "beta-science")):
                (p_dir / "skills" / "shared-skill").mkdir(parents=True)
                (p_dir / "plugin.json").write_text(json.dumps({"name": nm}), encoding="utf-8")
                (p_dir / "skills" / "shared-skill" / "SKILL.md").write_text("---\nname: shared-skill\n---\n# s\n", encoding="utf-8")
            # Built-in & AIconomy-managed plugins MUST be refused
            builtin_p = home / "builtin" / "plugins" / "swarm"
            builtin_p.mkdir(parents=True)
            agy_cav = plugs_dir / "aiconomy-caveman"
            agy_cav.mkdir(parents=True)
            (agy_cav / "plugin.json").write_text('{"name":"aiconomy-caveman"}', encoding="utf-8")
            cfg_json = cfg_dir / "config.json"
            cfg_json.write_text('{"protected": true}', encoding="utf-8")
            cfg_bytes_before = cfg_json.read_bytes()

            ok_bi, _msg_bi, _ = disable_native_plugin_to_backup(builtin_p, lang="tr")
            self.assertFalse(ok_bi)
            ok_mg, _msg_mg, _ = disable_native_plugin_to_backup(agy_cav, lang="tr")
            self.assertFalse(ok_mg)

            # Backup copies into sibling plugins_backups/<name>.backup (NOT inside plugins/)
            ok_b1, _m1, b1_path = backup_native_plugin_dir(p_alpha, lang="tr")
            self.assertTrue(ok_b1)
            self.assertEqual(pathlib.Path(b1_path).parent.name, "plugins_backups")
            self.assertTrue(pathlib.Path(b1_path).name.endswith(".backup"))
            self.assertTrue(p_alpha.is_dir())
            # Second backup does not overwrite first
            ok_b2, _m2, b2_path = backup_native_plugin_dir(p_alpha, lang="tr")
            self.assertTrue(ok_b2)
            self.assertNotEqual(b1_path, b2_path)

            # Before disable: 2x duplicate skill issue with 2 plugin targets
            rep_before = scan_duplicate_configs_and_bloat([], home_dir=home, lang="tr")
            self.assertEqual(len(rep_before.intra_bloat_issues), 1)
            self.assertEqual(len(rep_before.intra_bloat_issues[0].native_plugin_targets), 2)

            # Disable moves into sibling plugins_disabled/alpha-science.backup & clears duplicate
            ok_d, _md, d_path = disable_native_plugin_to_backup(p_alpha, lang="tr")
            self.assertTrue(ok_d)
            self.assertFalse(p_alpha.exists())
            self.assertEqual(pathlib.Path(d_path).parent.name, "plugins_disabled")
            self.assertEqual(pathlib.Path(d_path).name, "alpha-science.backup")
            self.assertEqual(cfg_json.read_bytes(), cfg_bytes_before)

            rep_after = scan_duplicate_configs_and_bloat([], home_dir=home, lang="tr")
            self.assertEqual(len(rep_after.issues), 0)
            self.assertEqual(len(rep_after.disabled_backups), 1)
            self.assertEqual(rep_after.disabled_backups[0]["plugin_id"], "alpha-science")

            # Restore puts alpha-science cleanly back into plugins/
            ok_r, _mr = restore_disabled_native_plugin(d_path, lang="tr")
            self.assertTrue(ok_r)
            self.assertTrue(p_alpha.is_dir())
            self.assertEqual(list_disabled_native_plugins(home_dir=home), [])
            self.assertEqual(cfg_json.read_bytes(), cfg_bytes_before)

            # 4. Headless Qt DiagnosticsDialog Tab 1 escapes '&' as '&&', supports checkboxes + bulk label + Action + Restore
            app = QApplication.instance() or QApplication([])
            win = MainWindow(data_dir=pathlib.Path(td) / "data", sync_live_environment=False)
            try:
                win.lang = "tr"
                dlg = DiagnosticsDialog(win, initial_tab=DiagnosticsDialog.TAB_DUPLICATES)
                try:
                    dlg._dup_home_dir = home
                    dlg.render_duplicate_report(rep_before)
                    tab_txt = dlg.diag_tabs.tabText(DiagnosticsDialog.TAB_DUPLICATES)
                    self.assertIn("&&", tab_txt, f"Expected Qt-escaped '&&' in tab text, got: {tab_txt!r}")
                    btn_texts = [b.text() for b in dlg.dup_cards_host.findChildren(QPushButton)]
                    self.assertIn(tr("tr", "dup_btn_action"), btn_texts)
                    cbs = dlg.dup_cards_host.findChildren(QCheckBox)
                    self.assertGreaterEqual(len(cbs), 2)
                    cbs[0].setChecked(True)
                    self.assertEqual(dlg.btn_dup_bulk.text(), tr("tr", "dup_btn_bulk_cnt", n=1))

                    # Render post-disable state and verify 1-click Restore button appears
                    dlg.render_duplicate_report(rep_after)
                    btn_texts_after = [b.text() for b in dlg.dup_cards_host.findChildren(QPushButton)]
                    self.assertIn(tr("tr", "dup_btn_restore_plugin"), btn_texts_after)
                finally:
                    dlg.close()
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

            # 5. Permanent remove: read-only file inside plugin dir MUST be removed cleanly on first attempt
            import stat as _stat

            ro_file = p_alpha / "locked_readonly.txt"
            ro_file.write_text("readonly-content", encoding="utf-8")
            os.chmod(ro_file, _stat.S_IREAD)

            # Grouping check: adding 2 more shared skills across the exact same pair still yields ONE grouped card!
            for extra_sk in ("shared-uv", "shared-creds"):
                for p_dir in (p_alpha, p_beta):
                    (p_dir / "skills" / extra_sk).mkdir(parents=True, exist_ok=True)
                    (p_dir / "skills" / extra_sk / "SKILL.md").write_text(f"---\nname: {extra_sk}\n---\n", encoding="utf-8")
            rep_grouped = scan_duplicate_configs_and_bloat([], home_dir=home, lang="tr")
            self.assertEqual(len(rep_grouped.intra_bloat_issues), 1)
            self.assertIn("3 Ortak Yetenek", rep_grouped.intra_bloat_issues[0].title)
            self.assertEqual(rep_grouped.intra_bloat_issues[0].wasted_tokens_est, 3 * 180)

            ok_rm1, _mrm1, rm_bak = remove_native_plugin_dir(p_alpha, create_backup=True, lang="tr")
            self.assertTrue(ok_rm1)
            self.assertFalse(p_alpha.exists())
            self.assertTrue(pathlib.Path(rm_bak).is_dir())
            self.assertEqual(pathlib.Path(rm_bak).parent.name, "plugins_backups")

            ok_rm2, _mrm2, rm_nobak = remove_native_plugin_dir(p_beta, create_backup=False, lang="tr")
            self.assertTrue(ok_rm2)
            self.assertFalse(p_beta.exists())
            self.assertEqual(rm_nobak, "")
            self.assertEqual(cfg_json.read_bytes(), cfg_bytes_before)

    def test_v183_dynamic_skill_pack_gear_filtering_and_tokens(self) -> None:
        """Verify dynamic SKILL.md discovery, selective AGY/Agents sync, token scaling, StateStore persistence, and SkillPackDialog."""
        from PySide6.QtWidgets import QApplication
        from app.mcp_config import discover_custom_skill_pack_items, sync_custom_skill_tools_on_disk
        from app.tokens import compute_token_breakdown
        from app.ui.dialogs.skill_pack import SkillPackDialog

        catalog = build_default_catalog()
        by_id = {t.id: t for t in catalog}
        for sid in ("superpowers", "anthropic_skills", "vercel_agent_skills"):
            self.assertTrue(by_id[sid].has_gear, f"{sid} must have gear icon")
            self.assertEqual(by_id[sid].gear_kind, "skill_pack")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            home = pathlib.Path(td) / "home"
            agents_root = home / ".agents"
            agy_root = home / ".gemini" / "config" / "skills"
            sp_repo = agents_root / "skills" / "superpowers"
            for sub, desc in (
                ("writing-plans", "Write implementation plans before coding"),
                ("test-driven-development", "Always write failing tests first"),
                ("systematic-debugging", "Root-cause debugging workflow"),
            ):
                d = sp_repo / "skills" / sub
                d.mkdir(parents=True)
                (d / "SKILL.md").write_text(
                    f"---\nname: {sub}\ndescription: {desc}\n---\n# {sub}\n",
                    encoding="utf-8",
                )

            items = discover_custom_skill_pack_items("superpowers", agents_root=agents_root)
            self.assertEqual([it["id"] for it in items], ["systematic-debugging", "test-driven-development", "writing-plans"])
            self.assertIn("Root-cause", items[0]["description"])

            sp = by_id["superpowers"]
            sp.in_workspace = True
            sp.installed = True
            sp.enabled = True
            sp.clients = {"AGY": True, "CDX": True, "CLD": False, "CUR": False}
            sp.disabled_subskills = ["systematic-debugging", "writing-plans"]

            # Selective sync with AGY+CDX active mirrors ONLY test-driven-development into ~/.agents/skills (no 2x AGY copy!)
            sync_custom_skill_tools_on_disk([sp], agents_root=agents_root, agy_skills_root=agy_root, runtime_active=True)
            self.assertFalse((agy_root / "superpowers__test-driven-development").exists())
            self.assertFalse((agy_root / "superpowers__writing-plans").exists())
            self.assertFalse((agy_root / "superpowers__systematic-debugging").exists())
            self.assertTrue((agents_root / "skills" / "superpowers__test-driven-development" / "SKILL.md").is_file())
            self.assertFalse((agents_root / "skills" / "superpowers__writing-plans").exists())
            self.assertTrue((agents_root / "skills_disabled" / "superpowers").is_dir())

            # AGY-only mode mirrors ONLY test-driven-development into ~/.gemini/config/skills
            sp.clients = {"AGY": True, "CDX": False, "CLD": False, "CUR": False}
            sync_custom_skill_tools_on_disk([sp], agents_root=agents_root, agy_skills_root=agy_root, runtime_active=True)
            self.assertTrue((agy_root / "superpowers__test-driven-development" / "SKILL.md").is_file())
            self.assertFalse((agents_root / "skills" / "superpowers__test-driven-development").exists())
            sp.clients = {"AGY": True, "CDX": True, "CLD": False, "CUR": False}
            sync_custom_skill_tools_on_disk([sp], agents_root=agents_root, agy_skills_root=agy_root, runtime_active=True)

            # Token budget scales proportionally (1/3 of 675 = 225)
            tb = compute_token_breakdown([sp], 0, {}, installed_clients={"AGY"}, home_dir=home)
            self.assertEqual(tb.active_tokens, round(sp.schema_tokens / 3))

            # StateStore persists disabled_subskills cleanly across reload
            sf = pathlib.Path(td) / "state.json"
            vault = WindowsDpapiVault(pathlib.Path(td) / "vault.json")
            st = StateStore(sf, vault=vault)
            st.save([sp], set(), {}, {sp.id})
            fresh_sp = next(t for t in build_default_catalog() if t.id == "superpowers")
            st.load_into([fresh_sp], vault=vault)
            self.assertEqual(fresh_sp.disabled_subskills, ["systematic-debugging", "writing-plans"])

            # Headless Qt SkillPackDialog toggles & saves disabled_subskills
            app = QApplication.instance() or QApplication([])
            dlg = SkillPackDialog(None, sp, items, sp.disabled_subskills, lang="tr")
            try:
                self.assertEqual(dlg.draft_active, {"test-driven-development"})
                dlg.btn_all_on.click()
                self.assertEqual(len(dlg.draft_active), 3)
                dlg._on_toggled("writing-plans", False)
                dlg._on_save()
                self.assertEqual(dlg.saved_disabled, ["writing-plans"])
            finally:
                dlg.close()

    def test_audit_faz2_dynamic_coverage_2x_agy_dedupe_and_bridge_env_parity(self) -> None:
        """Verify Faz 2 dynamic coverage across all 111+custom tools, 2x AGY deduplication, bridge_host.cs env parity, and Category 1b conflicts."""
        import re as _re
        from PySide6.QtWidgets import QApplication, QMenu, QMessageBox
        from app.duplicate_detector import (
            claude_cache_plugin_cli_guidance,
            disable_native_plugin_to_backup,
            is_claude_cache_plugin_dir,
            scan_duplicate_configs_and_bloat,
        )
        from app.mcp_config import (
            discover_custom_skill_pack_items,
            sync_blender_skills_on_disk,
            sync_custom_skill_tools_on_disk,
        )
        from app.plugins import detect_installed_local_version, uninstall_library_tool
        from app.security import (
            _HIJACK_ENV_EXACT,
            _SENSITIVE_ENV_EXACT,
            _SENSITIVE_ENV_SUFFIXES,
            build_isolated_child_env,
        )
        from app.ui.dialogs.add_repo import AddRepoDialog
        from app.ui.dialogs.diagnostics import DiagnosticsDialog
        from app.ui.main_window import MainWindow

        # 1. security.py <-> bridge_host.cs 100% env list parity + PyInstaller _MEI*/_PYI_* scrubbing
        cs_text = (REPO_ROOT / "app" / "bridge_host.cs").read_text(encoding="utf-8")

        def _extract_cs_set(field_name: str) -> set[str]:
            m = _re.search(rf"{field_name}\s*=\s*new\s+[^\{{]+\{{([^\}}]+)\}}", cs_text, flags=_re.DOTALL)
            self.assertIsNotNone(m, f"Missing {field_name} in bridge_host.cs")
            return set(_re.findall(r'"([^"]+)"', m.group(1)))

        self.assertEqual(set(_SENSITIVE_ENV_EXACT), _extract_cs_set("SensitiveEnvExact"))
        self.assertEqual(set(_HIJACK_ENV_EXACT), _extract_cs_set("HijackEnvExact"))
        self.assertEqual(set(_SENSITIVE_ENV_SUFFIXES), _extract_cs_set("SensitiveEnvSuffixes"))

        fake_base_env = {
            "PATH": os.pathsep.join([r"C:\Temp\_MEI99999", r"C:\Windows\System32"]),
            "_MEIPASS": r"C:\Temp\_MEI99999",
            "_PYI_APPLICATION_HOME_DIR": r"C:\Temp\_MEI99999",
            "QT_PLUGIN_PATH": r"C:\Temp\_MEI99999\PySide6\plugins",
            "OPENAI_API_KEY": "sk-secret1234567890123456",
            "NODE_OPTIONS": "--require evil.js",
        }
        cleaned_env = build_isolated_child_env({}, base_env=fake_base_env)
        for leak_key in ("_MEIPASS", "_PYI_APPLICATION_HOME_DIR", "QT_PLUGIN_PATH", "OPENAI_API_KEY", "NODE_OPTIONS"):
            self.assertNotIn(leak_key, cleaned_env)
        self.assertNotIn("_MEI99999", cleaned_env.get("PATH", ""))
        self.assertIn(r"C:\Windows\System32", cleaned_env.get("PATH", ""))

        # 2. 2x AGY deduplication for blender_skills + template exclusion + orphan <id>__* cleanup + cloned version read
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            home = pathlib.Path(td) / "home"
            bs_root = home / ".gemini" / "config" / "plugins" / "blender-skills"
            for sk in ("animation", "lighting"):
                d = bs_root / "skills" / sk
                d.mkdir(parents=True)
                (d / "SKILL.md").write_text(f"---\nname: {sk}\ndescription: {sk}\n---\n", encoding="utf-8")

            # AGY + CDX active globally -> skills live ONLY in ~/.agents/skills/blender-skills__* (0 in ~/.gemini/.../skills)
            ok_bs, _ = sync_blender_skills_on_disk(
                {"animation"},
                True,
                clients={"AGY": True, "CDX": True, "CLD": False, "CUR": False},
                home_dir=home,
            )
            self.assertTrue(ok_bs)
            self.assertTrue((home / ".agents" / "skills" / "blender-skills__animation" / "SKILL.md").is_file())
            self.assertFalse((bs_root / "skills" / "animation" / "SKILL.md").exists())
            self.assertTrue((bs_root / "skills_disabled" / "animation" / "SKILL.md").is_file())

            # AGY-only active globally -> skills move back to ~/.gemini/.../skills and ~/.agents/skills/blender-skills__* is cleaned
            ok_bs2, _ = sync_blender_skills_on_disk(
                {"animation"},
                True,
                clients={"AGY": True, "CDX": False, "CLD": False, "CUR": False},
                home_dir=home,
            )
            self.assertTrue(ok_bs2)
            self.assertTrue((bs_root / "skills" / "animation" / "SKILL.md").is_file())
            self.assertFalse((home / ".agents" / "skills" / "blender-skills__animation").exists())

            # Custom skill pack: template/ excluded, cloned version read from .claude-plugin/plugin.json, and orphan <id>__* cleaned
            agents_root = home / ".agents"
            agy_skills_root = home / ".gemini" / "config" / "skills"
            pack_repo = agents_root / "skills" / "anthropic_skills"
            (pack_repo / ".claude-plugin").mkdir(parents=True)
            (pack_repo / ".claude-plugin" / "plugin.json").write_text('{"version": "2.4.1"}', encoding="utf-8")
            for sub in ("frontend-design", "webapp-testing", "template"):
                sd = pack_repo / ("template" if sub == "template" else f"skills/{sub}")
                sd.mkdir(parents=True)
                (sd / "SKILL.md").write_text(f"---\nname: {sub}\ndescription: {sub} desc\n---\n", encoding="utf-8")

            disc = discover_custom_skill_pack_items("anthropic_skills", agents_root=agents_root)
            self.assertEqual([it["id"] for it in disc], ["frontend-design", "webapp-testing"])

            cat = build_default_catalog()
            by_id = {t.id: t for t in cat}
            anth = by_id["anthropic_skills"]
            self.assertEqual(detect_installed_local_version(anth, home_dir=home), "2.4.1")
            anth.in_workspace = True
            anth.installed = True
            anth.enabled = True
            anth.clients = {"AGY": True, "CDX": True, "CLD": False, "CUR": False}
            anth.disabled_subskills = ["webapp-testing"]

            sync_custom_skill_tools_on_disk([anth], agents_root=agents_root, agy_skills_root=agy_skills_root, runtime_active=True)
            self.assertTrue((agents_root / "skills" / "anthropic_skills__frontend-design" / "SKILL.md").is_file())
            self.assertFalse((agents_root / "skills" / "anthropic_skills__template").exists())
            self.assertFalse((agy_skills_root / "anthropic_skills__frontend-design").exists())

            # Uninstalling / removing repo cleans orphan <id>__* mirrors in ~/.agents/skills
            with mock.patch("pathlib.Path.home", return_value=home):
                ok_un, *_ = uninstall_library_tool(anth, lang="tr")
            self.assertTrue(ok_un)
            self.assertFalse((agents_root / "skills" / "anthropic_skills__frontend-design").exists())
            self.assertFalse((agents_root / "skills_disabled" / "anthropic_skills").exists())

            # 3. duplicate_detector: Category 1b external MCP <-> active AIconomy tool, agy-node + server.json, Claude cache CLI guidance
            cur_cfg = home / ".cursor" / "mcp.json"
            cur_cfg.parent.mkdir(parents=True, exist_ok=True)
            cur_cfg.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "my-manual-context7": {
                                "command": r"C:\App\Antigravity\bin\agy-npx.cmd",
                                "args": ["-y", "@upstash/context7-mcp@2.1.1"],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            cld_cache_plugin = home / ".claude" / "plugins" / "cache" / "claude-plugins-official" / "context7" / "1.0.0"
            cld_cache_plugin.mkdir(parents=True, exist_ok=True)
            (cld_cache_plugin / "server.json").write_text(
                json.dumps({"packages": [{"registryType": "npm", "identifier": "@upstash/context7-mcp"}]}),
                encoding="utf-8",
            )
            self.assertTrue(is_claude_cache_plugin_dir(cld_cache_plugin))
            ok_dis_cache, msg_cache, _ = disable_native_plugin_to_backup(cld_cache_plugin, lang="tr")
            self.assertFalse(ok_dis_cache)
            self.assertIn("claude plugin disable context7", msg_cache)

            c7 = by_id["context7"]
            c7.in_workspace = True
            c7.installed = True
            c7.enabled = True
            c7.clients = {"AGY": True, "CDX": False, "CLD": True, "CUR": True}

            rep = scan_duplicate_configs_and_bloat(cat, home_dir=home, lang="tr")
            self.assertIn("context7", [i.aiconomy_tool_id for i in rep.direct_conflicts])
            self.assertIn("context7", [i.aiconomy_tool_id for i in rep.aiconomy_conflicts])
            # Uninstalled catalog skill packs (e.g., vercel_agent_skills) must NOT be treated as active AIconomy skills
            self.assertFalse(any(i.aiconomy_tool_id == "vercel_agent_skills" for i in rep.issues))

            # 4. Dynamic library catalog gear rules + AddRepoDialog dynamic skill_count tokens + DiagnosticsDialog Claude cache warning
            for t in cat:
                if t.id in OAUTH_TOOL_SPECS:
                    self.assertTrue(t.has_gear, f"OAuth tool {t.id} must dynamically get has_gear=True")
                if t.kind == "skill_pack" and not t.mcp_server_key:
                    self.assertTrue(t.has_gear, f"Skill pack {t.id} must dynamically get has_gear=True")
                    self.assertEqual(t.gear_kind, "skills94" if t.id == "blender_skills" else "skill_pack")

            app = QApplication.instance() or QApplication([])
            win = MainWindow(data_dir=pathlib.Path(td) / "data", sync_live_environment=False)
            try:
                win.lang = "tr"
                captured_actions: list[str] = []

                class _NonModalMenu(QMenu):
                    def exec(self, *_args: object) -> None:  # type: ignore[override]
                        captured_actions.extend(a.text() for a in self.actions())
                        return None

                with mock.patch("app.ui.main_window.QMenu", _NonModalMenu):
                    win._show_more_menu()
                self.assertIn(tr("tr", "menu_copy_report"), captured_actions)

                add_dlg = AddRepoDialog(win)
                try:
                    add_dlg.detected_candidate = {
                        "id": "gh_test_custom_skills",
                        "name": "custom-skills (test)",
                        "version": "v1.2.0",
                        "description": "Custom multi-skill repo",
                        "stars": 42,
                        "kind": "skill_pack",
                        "install_cmd": "git clone https://github.com/test/custom-skills.git",
                        "mcp_command": "",
                        "mcp_args": [],
                        "skill_count": 8,
                        "needs_api_key": False,
                        "vault_key_name": "",
                        "repo_url": "https://github.com/test/custom-skills",
                    }
                    add_dlg._add_repo()
                    added = add_dlg.added_tool
                    self.assertIsNotNone(added)
                    assert added is not None
                    self.assertEqual(added.schema_tokens, 8 * BLENDER_SKILL_INDEX_TOKENS)
                    self.assertTrue(added.has_gear)
                    self.assertEqual(added.gear_kind, "skill_pack")
                finally:
                    add_dlg.close()

                diag_dlg = DiagnosticsDialog(win, initial_tab=DiagnosticsDialog.TAB_DUPLICATES)
                try:
                    with mock.patch.object(QMessageBox, "warning") as warn_mock:
                        diag_dlg._prompt_native_plugin_action(
                            [{"plugin_dir": str(cld_cache_plugin), "plugin_id": "context7", "editor": "Claude"}]
                        )
                        warn_mock.assert_called_once()
                        self.assertIn("claude plugin disable context7", warn_mock.call_args[0][2])
                finally:
                    diag_dlg.close()
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_audit_faz3_faz4_vault_cache_lazy_cards_spec_and_slim_mainwindow(self) -> None:
        """Verify Faz 3 DPAPI/disk/OAuth/icon caches, WA_Hover table, lazy Tab 1 cards, Faz 4 <920-line MainWindow & AIconomy.spec."""
        import time as _t
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication
        from app.mcp_config import discover_custom_skill_pack_items
        from app.oauth import invalidate_cli_oauth_cache
        from app.ui.icons import make_icon, make_status_dot_pixmap
        from app.ui.main_window import MainWindow

        # 1. WindowsDpapiVault stat-signature cache avoids redundant disk reads + CryptUnprotectData & invalidates on write/lock/delete
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            vfile = pathlib.Path(td) / VAULT_FILENAME
            vault = WindowsDpapiVault(vfile)
            vault.set_secret("OPENAI_API_KEY", "sk-cache-alpha-123456")
            self.assertEqual(vault.get_secret("OPENAI_API_KEY"), "sk-cache-alpha-123456")

            with (
                mock.patch.object(pathlib.Path, "read_text", side_effect=AssertionError("read_text must hit cache")),
                mock.patch.object(WindowsDpapiVault, "_unprotect", side_effect=AssertionError("_unprotect must hit cache")),
            ):
                self.assertTrue(vault.has_secret("OPENAI_API_KEY"))
                self.assertEqual(vault.get_secret("OPENAI_API_KEY"), "sk-cache-alpha-123456")
                self.assertFalse(vault.has_secret("MISSING_KEY"))

            # Overwrite and empty-delete MUST immediately invalidate cache even within same millisecond
            vault.set_secret("OPENAI_API_KEY", "sk-cache-beta-789012")
            self.assertEqual(vault.get_secret("OPENAI_API_KEY"), "sk-cache-beta-789012")
            vault.set_secret("OPENAI_API_KEY", "")
            self.assertFalse(vault.has_secret("OPENAI_API_KEY"))
            self.assertEqual(vault.get_secret("OPENAI_API_KEY"), "")

            # 2. discover_custom_skill_pack_items mtime cache invalidates immediately when a new SKILL.md folder is added
            agents_root = pathlib.Path(td) / "home" / ".agents"
            sp_dir = agents_root / "skills" / "superpowers" / "skills"
            (sp_dir / "brainstorming").mkdir(parents=True)
            (sp_dir / "brainstorming" / "SKILL.md").write_text("---\nname: brainstorming\n---\n", encoding="utf-8")
            self.assertEqual([x["id"] for x in discover_custom_skill_pack_items("superpowers", agents_root=agents_root)], ["brainstorming"])
            _t.sleep(0.01)
            (sp_dir / "writing-plans").mkdir(parents=True)
            (sp_dir / "writing-plans" / "SKILL.md").write_text("---\nname: writing-plans\n---\n", encoding="utf-8")
            self.assertEqual(
                [x["id"] for x in discover_custom_skill_pack_items("superpowers", agents_root=agents_root)],
                ["brainstorming", "writing-plans"],
            )

            # 3. UI-nonblocking check_cli_oauth_ready returns immediately without blocking UI thread
            invalidate_cli_oauth_cache()
            fake_home = pathlib.Path(td) / "oauth_home"
            gh_hosts = fake_home / ".config" / "gh" / "hosts.yml"
            gh_hosts.parent.mkdir(parents=True)
            gh_hosts.write_text("github.com:\n    user: octocat\n", encoding="utf-8")

            def _slow_cli(*_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
                _t.sleep(0.35)
                return subprocess.CompletedProcess(args=["gh"], returncode=0, stdout="ok\n", stderr="")

            with (
                mock.patch("app.oauth._find_cli_bin", return_value=r"C:\fake\gh.exe"),
                mock.patch("app.oauth._run_cli_oauth_cmd", side_effect=_slow_cli),
                mock.patch.dict(os.environ, {"APPDATA": str(fake_home / "AppData")}, clear=False),
            ):
                t0 = _t.monotonic()
                ready_hint = check_cli_oauth_ready("github_mcp", home_dir=fake_home, ui_nonblocking=True)
                elapsed = _t.monotonic() - t0
                self.assertTrue(ready_hint)
                self.assertLess(elapsed, 0.15, f"ui_nonblocking check blocked for {elapsed:.3f}s!")
                _t.sleep(0.45)
            invalidate_cli_oauth_cache()

            # 4. Icon/dot cache, WA_Hover table, parented WorkerBridge, lazy Tab 1 cards, and <920-line MainWindow
            app = QApplication.instance() or QApplication([])
            self.assertIs(make_icon("gear", "#e2e8f0", 15), make_icon("gear", "#e2e8f0", 15))
            self.assertIs(make_status_dot_pixmap("#22c55e", 8), make_status_dot_pixmap("#22c55e", 8))

            win = MainWindow(data_dir=pathlib.Path(td) / "mw_data", sync_live_environment=False)
            try:
                self.assertIs(win.bridge.parent(), win)
                self.assertTrue(win.table.testAttribute(Qt.WidgetAttribute.WA_Hover))
                self.assertEqual(len(win._plugin_card_cache), 0)
                win.tabs.setCurrentIndex(1)
                self.assertEqual(len(win._plugin_card_cache), len(win.tools))
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

        mw_line_cnt = len((REPO_ROOT / "app" / "ui" / "main_window.py").read_text(encoding="utf-8").splitlines())
        self.assertLess(mw_line_cnt, 920, f"Expected MainWindow < 920 lines, got {mw_line_cnt}")

        # 5. Single-source AIconomy.spec contract: preserves PySide6.QtNetwork while stripping 125 bloat binaries/translations/assets
        spec_txt = (REPO_ROOT / "AIconomy.spec").read_text(encoding="utf-8")
        self.assertNotIn('"PySide6.QtNetwork"', spec_txt)
        self.assertNotIn("'PySide6.QtNetwork'", spec_txt)
        self.assertIn("opengl32sw.dll", spec_txt)
        self.assertIn("qt6quick.dll", spec_txt)
        self.assertNotIn("screenshot_dark.png", [line for line in spec_txt.splitlines() if "assets/" in line])
        bat_txt = (REPO_ROOT / "build_exe.bat").read_text(encoding="utf-8")
        yml_txt = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertIn("AIconomy.spec", bat_txt)
        self.assertIn("AIconomy.spec", yml_txt)

    def test_audit_reviewer_cache_coherence_zero_subskills_and_i18n_callsites(self) -> None:
        """Lock reviewer fixes: zero missing tr() keys, deep npm/uv/skill cache coherence, 0-subskill heal stability, and lazy Tab 0->1 theme/lang purge."""
        import ast
        import shutil
        from PySide6.QtWidgets import QApplication
        from app.mcp_config import discover_custom_skill_pack_items, sync_custom_skill_tools_on_disk
        from app.oauth import invalidate_cli_oauth_cache
        from app.tokens import _is_mcp_pkg_cached_on_disk
        from app.trellis_installer import GpuHardwareInfo
        from app.ui.dialogs.trellis_install import TrellisInstallerDialog
        from app.ui.main_window import MainWindow

        # 1. Every literal tr(..., "key") across main.py + app/ + tests/ MUST exist in TRANSLATIONS["en"] and ["tr"]
        en_keys = set(TRANSLATIONS["en"])
        tr_keys = set(TRANSLATIONS["tr"])
        self.assertEqual(en_keys, tr_keys)
        py_files = [REPO_ROOT / "main.py", *sorted((REPO_ROOT / "app").rglob("*.py")), *sorted((REPO_ROOT / "tests").rglob("*.py"))]
        for pf in py_files:
            if pf.name == "i18n.py":
                continue
            tree = ast.parse(pf.read_text(encoding="utf-8"), filename=str(pf))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "tr":
                    if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                        k = node.args[1].value
                        self.assertIn(k, en_keys, f"Missing i18n key {k!r} at {pf}:{node.lineno}")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            base = pathlib.Path(td)

            # 2. Deep grandchild package cache coherence (uv wheels-v*/pypi/<pkg>, npm @scope/<pkg>, _npx/<hash>/node_modules/<pkg>)
            h_pkg = base / "pkg_home"
            pypi_dir = h_pkg / "AppData" / "Local" / "uv" / "cache" / "wheels-v5" / "pypi"
            pypi_dir.mkdir(parents=True)
            uv_t = ToolSpec(
                id="t_uv_deep", name="UV Deep", category="coding_dev", kind="stdio",
                version="v1.0.0", repo_url="", schema_tokens=100, summary="", details="", when_to_use="",
                mcp_command="uvx", mcp_args=["mcp-server-git"],
            )
            self.assertFalse(_is_mcp_pkg_cached_on_disk(uv_t, h_pkg, explicit_home=True))
            (pypi_dir / "mcp-server-git").mkdir()
            self.assertTrue(_is_mcp_pkg_cached_on_disk(uv_t, h_pkg, explicit_home=True))

            scope_dir = h_pkg / "AppData" / "Roaming" / "npm" / "node_modules" / "@modelcontextprotocol"
            (scope_dir / "server-memory").mkdir(parents=True)
            npm_t = ToolSpec(
                id="t_npm_scoped", name="NPM Scoped", category="coding_dev", kind="stdio",
                version="v1.0.0", repo_url="", schema_tokens=100, summary="", details="", when_to_use="",
                mcp_command="npx", mcp_args=["-y", "@modelcontextprotocol/server-filesystem"],
            )
            self.assertFalse(_is_mcp_pkg_cached_on_disk(npm_t, h_pkg, explicit_home=True))
            (scope_dir / "server-filesystem").mkdir()
            self.assertTrue(_is_mcp_pkg_cached_on_disk(npm_t, h_pkg, explicit_home=True))

            npx_nm = h_pkg / "AppData" / "Local" / "npm-cache" / "_npx" / "a1b2c3d4" / "node_modules"
            npx_nm.mkdir(parents=True)
            npx_t = ToolSpec(
                id="t_npx_deep", name="NPX Deep", category="coding_dev", kind="stdio",
                version="v1.0.0", repo_url="", schema_tokens=100, summary="", details="", when_to_use="",
                mcp_command="npx", mcp_args=["-y", "some-mcp-pkg"],
            )
            self.assertFalse(_is_mcp_pkg_cached_on_disk(npx_t, h_pkg, explicit_home=True))
            (npx_nm / "some-mcp-pkg").mkdir()
            self.assertTrue(_is_mcp_pkg_cached_on_disk(npx_t, h_pkg, explicit_home=True))
            # Tight zero-sleep same-tick NTFS loop: child mkdir/rmdir + new _npx/<hash2> + new uv wheels-v6
            for idx in range(25):
                h_race = base / f"race_pkg_{idx}"
                nm_r = h_race / "AppData" / "Local" / "npm-cache" / "_npx" / "h1" / "node_modules"
                nm_r.mkdir(parents=True)
                self.assertFalse(_is_mcp_pkg_cached_on_disk(npx_t, h_race, explicit_home=True))
                (nm_r / "some-mcp-pkg").mkdir()
                self.assertTrue(_is_mcp_pkg_cached_on_disk(npx_t, h_race, explicit_home=True))
                (nm_r / "some-mcp-pkg").rmdir()
                self.assertFalse(_is_mcp_pkg_cached_on_disk(npx_t, h_race, explicit_home=True))
                (h_race / "AppData" / "Local" / "npm-cache" / "_npx" / "h2" / "node_modules" / "some-mcp-pkg").mkdir(parents=True)
                self.assertTrue(_is_mcp_pkg_cached_on_disk(npx_t, h_race, explicit_home=True))
                uv_r = h_race / "AppData" / "Local" / "uv" / "cache"
                (uv_r / "wheels-v5" / "pypi").mkdir(parents=True)
                self.assertFalse(_is_mcp_pkg_cached_on_disk(uv_t, h_race, explicit_home=True))
                (uv_r / "wheels-v6" / "pypi" / "mcp-server-git").mkdir(parents=True)
                self.assertTrue(_is_mcp_pkg_cached_on_disk(uv_t, h_race, explicit_home=True))

            # 3. Nested plugins/core/skills/<subskill>/SKILL.md discovery & in-place SKILL.md frontmatter edit coherence
            ag_nested = base / "nested_agents"
            nested_skills = ag_nested / "skills" / "nested_pack" / "plugins" / "core" / "skills"
            (nested_skills / "alpha").mkdir(parents=True)
            (nested_skills / "alpha" / "SKILL.md").write_text("---\nname: alpha\ndescription: v1\n---\n", encoding="utf-8")
            d1 = discover_custom_skill_pack_items("nested_pack", agents_root=ag_nested)
            self.assertEqual([x["id"] for x in d1], ["alpha"])
            self.assertEqual(d1[0]["description"], "v1")
            (nested_skills / "beta").mkdir(parents=True)
            (nested_skills / "beta" / "SKILL.md").write_text("---\nname: beta\ndescription: v1\n---\n", encoding="utf-8")
            import time as _t
            _t.sleep(0.01)
            (nested_skills / "alpha" / "SKILL.md").write_text("---\nname: alpha\ndescription: v2\n---\n", encoding="utf-8")
            d2 = discover_custom_skill_pack_items("nested_pack", agents_root=ag_nested)
            self.assertEqual([x["id"] for x in d2], ["alpha", "beta"])
            self.assertEqual(d2[0]["description"], "v2")
            # Zero-sleep equal-byte-length in-place SKILL.md edits (both multi-skill and single-skill root)
            (nested_skills / "alpha" / "SKILL.md").write_text("---\nname: alpha\ndescription: v3\n---\n", encoding="utf-8")
            self.assertEqual(discover_custom_skill_pack_items("nested_pack", agents_root=ag_nested)[0]["description"], "v3")
            single_root = ag_nested / "skills" / "single_pack"
            single_root.mkdir(parents=True)
            (single_root / "SKILL.md").write_text("---\nname: sp\ndescription: s1\n---\n", encoding="utf-8")
            self.assertEqual(discover_custom_skill_pack_items("single_pack", agents_root=ag_nested)[0]["description"], "s1")
            (single_root / "SKILL.md").write_text("---\nname: sp\ndescription: s2\n---\n", encoding="utf-8")
            self.assertEqual(discover_custom_skill_pack_items("single_pack", agents_root=ag_nested)[0]["description"], "s2")
            # Backdated-mtime copy2/replace, >8KB UTF-8 (<2500 chars) frontmatter, transient OSError non-poisoning, and skills<->skills_disabled toggle
            old_ns = _t.time_ns() - 5_000_000_000
            bak_s1 = base / "bak_s1.md"
            bak_s2 = base / "bak_s2.md"
            bak_s1.write_text("---\nname: sp\ndescription: c1\n---\n", encoding="utf-8")
            bak_s2.write_text("---\nname: sp\ndescription: c2\n---\n", encoding="utf-8")
            os.utime(bak_s1, ns=(old_ns, old_ns))
            os.utime(bak_s2, ns=(old_ns, old_ns))
            shutil.copy2(bak_s1, single_root / "SKILL.md")
            os.utime(single_root, ns=(old_ns, old_ns))
            self.assertEqual(discover_custom_skill_pack_items("single_pack", agents_root=ag_nested)[0]["description"], "c1")
            shutil.copy2(bak_s2, single_root / "SKILL.md")
            os.utime(single_root, ns=(old_ns, old_ns))
            self.assertEqual(discover_custom_skill_pack_items("single_pack", agents_root=ag_nested)[0]["description"], "c2")
            with mock.patch("builtins.open", side_effect=PermissionError("transient lock")):
                _ = discover_custom_skill_pack_items("single_pack", agents_root=ag_nested)
            self.assertEqual(discover_custom_skill_pack_items("single_pack", agents_root=ag_nested)[0]["description"], "c2")
            pad_utf8 = "\U0001f680" * 2100
            (single_root / "SKILL.md").write_text(f'---\ncomment: "{pad_utf8}"\nname: sp\ndescription: u1\n---\n', encoding="utf-8")
            self.assertEqual(discover_custom_skill_pack_items("single_pack", agents_root=ag_nested)[0]["description"], "u1")
            (single_root / "SKILL.md").write_text(f'---\ncomment: "{pad_utf8}"\nname: sp\ndescription: u2\n---\n', encoding="utf-8")
            self.assertEqual(discover_custom_skill_pack_items("single_pack", agents_root=ag_nested)[0]["description"], "u2")
            (ag_nested / "skills_disabled").mkdir(parents=True, exist_ok=True)
            shutil.move(str(single_root), str(ag_nested / "skills_disabled" / "single_pack"))
            (ag_nested / "skills_disabled" / "single_pack" / "SKILL.md").write_text("---\nname: sp\ndescription: mv1\n---\n", encoding="utf-8")
            self.assertEqual(discover_custom_skill_pack_items("single_pack", agents_root=ag_nested)[0]["description"], "mv1")
            (ag_nested / "skills_disabled" / "single_pack" / "SKILL.md").write_text("---\nname: sp\ndescription: mv2\n---\n", encoding="utf-8")
            shutil.move(str(ag_nested / "skills_disabled" / "single_pack"), str(single_root))
            self.assertEqual(discover_custom_skill_pack_items("single_pack", agents_root=ag_nested)[0]["description"], "mv2")
            # Transient scandir OSError on settled _npx / uv cache roots MUST NOT poison caches with ()
            h_scandir = base / "scandir_err_home"
            npx_sc = h_scandir / "AppData" / "Local" / "npm-cache" / "_npx"
            (npx_sc / "hs1" / "node_modules" / "some-mcp-pkg").mkdir(parents=True)
            uv_sc = h_scandir / "AppData" / "Local" / "uv" / "cache"
            (uv_sc / "wheels-v5" / "pypi" / "mcp-server-git").mkdir(parents=True)
            os.utime(npx_sc, ns=(old_ns, old_ns))
            os.utime(uv_sc, ns=(old_ns, old_ns))
            _t.sleep(0.12)
            with mock.patch("app.tokens.os.scandir", side_effect=PermissionError("transient scandir lock")):
                self.assertFalse(_is_mcp_pkg_cached_on_disk(npx_t, h_scandir, explicit_home=True))
                self.assertFalse(_is_mcp_pkg_cached_on_disk(uv_t, h_scandir, explicit_home=True))
            self.assertTrue(_is_mcp_pkg_cached_on_disk(npx_t, h_scandir, explicit_home=True))
            self.assertTrue(_is_mcp_pkg_cached_on_disk(uv_t, h_scandir, explicit_home=True))

            # 4. Disabling all subskills in a multi-skill pack MUST NOT trigger infinite auto-heal drift
            h_zero = base / "zero_home"
            s_zero = h_zero / ".agents" / "skills" / "pack_all_off" / "skills"
            for sid in ("s1", "s2"):
                (s_zero / sid).mkdir(parents=True)
                (s_zero / sid / "SKILL.md").write_text(f"---\nname: {sid}\n---\n", encoding="utf-8")
            t_zero = ToolSpec(
                id="pack_all_off", name="Pack All Off", category="coding_dev", kind="skill_pack",
                version="v1.0.0", repo_url="", schema_tokens=200, summary="", details="", when_to_use="",
                in_workspace=True, installed=True, enabled=True,
                clients={"AGY": True, "CDX": True, "CLD": False, "CUR": False},
                disabled_subskills=["s1", "s2"],
            )
            sync_custom_skill_tools_on_disk(
                [t_zero], runtime_active=True,
                agents_root=h_zero / ".agents",
                agy_skills_root=h_zero / ".gemini" / "config" / "skills",
            )
            with mock.patch("pathlib.Path.home", return_value=h_zero):
                h_res = probe_tool_health(t_zero, 0, {}, {}, runtime_active=True)
                self.assertTrue(h_res[0])
                self.assertEqual(h_res[1], "ok")
                plans = detect_background_heal_plans([t_zero], {}, [(t_zero.id, *h_res)], runtime_running=True, home_dir=h_zero)
                self.assertEqual(plans, [])

            # 5. Vault rapid passphrase -> lock -> unlock -> set_secret coherence + home_dir-isolated OAuth hint
            vault = WindowsDpapiVault(base / "rapid_vault.dpapi.json")
            vault.set_secret("RAPID_KEY", "val-initial-123456")
            self.assertTrue(vault.set_passphrase("MasterPass#2026!"))
            vault.lock()
            self.assertTrue(vault.is_locked())
            self.assertEqual(vault.get_secret("RAPID_KEY"), "")
            self.assertTrue(vault.unlock("MasterPass#2026!"))
            self.assertEqual(vault.get_secret("RAPID_KEY"), "val-initial-123456")
            vault.set_secret("RAPID_KEY", "val-updated-654321")
            self.assertEqual(vault.get_secret("RAPID_KEY"), "val-updated-654321")
            self.assertEqual(vault.all_unlocked_values(), ["val-updated-654321"])
            # Dual-instance + external in-place equal-size vault write coherence in same NTFS tick
            v_shared = base / "shared_vault.dpapi.json"
            v_writer = WindowsDpapiVault(v_shared)
            v_reader = WindowsDpapiVault(v_shared)
            v_writer.set_secret("SHARED_K", "same-len-11111")
            snap_1 = v_shared.read_text(encoding="utf-8")
            self.assertEqual(v_reader.get_secret("SHARED_K"), "same-len-11111")
            v_writer.set_secret("SHARED_K", "same-len-22222")
            snap_2 = v_shared.read_text(encoding="utf-8")
            self.assertEqual(v_reader.get_secret("SHARED_K"), "same-len-22222")
            self.assertEqual(v_reader.all_unlocked_values(), ["same-len-22222"])
            v_shared.write_text(snap_1, encoding="utf-8")
            self.assertEqual(v_writer.get_secret("SHARED_K"), "same-len-11111")
            v_shared.write_text(snap_2, encoding="utf-8")
            self.assertEqual(v_writer.get_secret("SHARED_K"), "same-len-22222")
            # Backdated-mtime shutil.copy2 vault backup restore + bridge hash copy2 tamper coherence (same-tick & post-settle)
            from app.mcp_bridge import _hash_file_sha256_cached

            vb_a = base / "vb_a.json"
            vb_b = base / "vb_b.json"
            vb_a.write_text(snap_1, encoding="utf-8")
            vb_b.write_text(snap_2, encoding="utf-8")
            os.utime(vb_a, ns=(old_ns, old_ns))
            os.utime(vb_b, ns=(old_ns, old_ns))
            shutil.copy2(vb_a, v_shared)
            self.assertEqual(v_reader.get_secret("SHARED_K"), "same-len-11111")
            _t.sleep(0.12)
            self.assertEqual(v_reader.get_secret("SHARED_K"), "same-len-11111")
            shutil.copy2(vb_b, v_shared)
            self.assertEqual(v_reader.get_secret("SHARED_K"), "same-len-22222")

            br_good = base / "br_good.exe"
            br_bad = base / "br_bad.exe"
            br_dst = base / "br_dst.exe"
            br_good.write_bytes(b"MZ_BRIDGE_AUTH_0001")
            br_bad.write_bytes(b"MZ_BRIDGE_TAMP_0001")
            os.utime(br_good, ns=(old_ns, old_ns))
            os.utime(br_bad, ns=(old_ns, old_ns))
            shutil.copy2(br_good, br_dst)
            h_good = _hash_file_sha256_cached(br_dst)
            shutil.copy2(br_bad, br_dst)
            h_bad = _hash_file_sha256_cached(br_dst)
            self.assertNotEqual(h_good, h_bad)
            _t.sleep(0.12)
            self.assertEqual(_hash_file_sha256_cached(br_dst), h_bad)
            shutil.copy2(br_good, br_dst)
            self.assertEqual(_hash_file_sha256_cached(br_dst), h_good)

            invalidate_cli_oauth_cache()
            empty_home = base / "empty_oauth_home"
            empty_home.mkdir()
            with (
                mock.patch("app.oauth._find_cli_bin", return_value=r"C:\fake\gh.exe"),
                mock.patch("app.oauth._run_cli_oauth_cmd", return_value=subprocess.CompletedProcess(["gh"], 1, "", "")),
            ):
                self.assertFalse(check_cli_oauth_ready("github_mcp", home_dir=empty_home, ui_nonblocking=True))
            # Sync & async OAuth probes in-flight across invalidate_cli_oauth_cache MUST NOT poison cache or block re-probe
            invalidate_cli_oauth_cache()
            ev_s1 = threading.Event()
            ev_go1 = threading.Event()
            oauth_calls = [0]

            def _staged_oauth_cli(*_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
                oauth_calls[0] += 1
                if oauth_calls[0] == 1:
                    ev_s1.set()
                    ev_go1.wait(2.0)
                    return subprocess.CompletedProcess(["gh"], 1, "", "")
                return subprocess.CompletedProcess(["gh"], 0, "ok", "")

            with (
                mock.patch("app.oauth._find_cli_bin", return_value=r"C:\fake\gh.exe"),
                mock.patch("app.oauth._run_cli_oauth_cmd", side_effect=_staged_oauth_cli),
            ):
                th_sync = threading.Thread(
                    target=lambda: check_cli_oauth_ready("github_mcp", home_dir=empty_home, ui_nonblocking=False)
                )
                th_sync.start()
                ev_s1.wait(1.0)
                invalidate_cli_oauth_cache("github_mcp")
                ev_go1.set()
                th_sync.join(2.0)
                self.assertTrue(check_cli_oauth_ready("github_mcp", home_dir=empty_home, ui_nonblocking=False))

                invalidate_cli_oauth_cache()
                ev_s1.clear()
                ev_go1.clear()
                oauth_calls[0] = 0
                check_cli_oauth_ready("github_mcp", home_dir=empty_home, ui_nonblocking=True)
                ev_s1.wait(1.0)
                invalidate_cli_oauth_cache("github_mcp")
                check_cli_oauth_ready("github_mcp", home_dir=empty_home, ui_nonblocking=True)
                ev_go1.set()
                _t.sleep(0.15)
                self.assertTrue(check_cli_oauth_ready("github_mcp", home_dir=empty_home, ui_nonblocking=True))
            invalidate_cli_oauth_cache()

            # 6. Lazy Tab 0 -> theme/lang switch detaches layout items immediately & TrellisInstallerDialog btn_browse is localized
            app = QApplication.instance() or QApplication([])
            win = MainWindow(data_dir=base / "ui_data", sync_live_environment=False)
            try:
                win.tabs.setCurrentIndex(1)
                self.assertGreater(win.plugins_lay.count(), 0)
                win.tabs.setCurrentIndex(0)
                win.set_theme("light")
                self.assertEqual(win.plugins_lay.count(), 0)
                self.assertEqual(len(win._plugin_card_cache), 0)
                win.set_language("tr")
                self.assertEqual(win.plugins_lay.count(), 0)
                win.tabs.setCurrentIndex(1)
                self.assertEqual(len(win._plugin_card_cache), len(win.tools))

                tr_tool = next(t for t in win.tools if t.id == "trellis")
                with mock.patch("app.ui.dialogs.trellis_install.detect_gpu_hardware") as m_gpu:
                    m_gpu.return_value = GpuHardwareInfo("nvidia", "RTX 4070", 12288, "8.9", "cuda", "q8")
                    tdlg = TrellisInstallerDialog(win, tr_tool)
                    try:
                        self.assertEqual(tdlg.btn_browse.text(), tr("tr", "btn_browse"))
                        self.assertNotEqual(tdlg.btn_browse.text(), "btn_browse")
                    finally:
                        tdlg.close()
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_profiles_visibility_deletion_and_create_save_current_prompt(self) -> None:
        from PySide6.QtCore import QTimer, Qt
        from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
        from app.ui.dialogs import ManageProfilesDialog
        from app.ui.main_window import MainWindow

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            # Pre-seed legacy/malformed profile structures on disk to verify normalization
            seed_state = {
                "meta": {
                    "lang": "tr",
                    "active_profile": "custom:silinmis_eski_profil",
                    "custom_profiles": {
                        "LegacyListeProfil": ["serena", "caveman"],
                    },
                    "custom_presets": {
                        "MalformedCountProfil": {
                            "saved_at": None,
                            "enabled_count": None,
                            "tools": {"serena": {"in_workspace": True, "enabled": True}},
                        },
                    },
                },
                "tools": {
                    "serena": {"in_workspace": True, "installed": True, "enabled": True},
                    "caveman": {"in_workspace": True, "installed": True, "enabled": True},
                },
            }
            (base / STATE_FILENAME).write_text(json.dumps(seed_state, ensure_ascii=False), encoding="utf-8")

            app = QApplication.instance() or QApplication([])
            win = MainWindow(data_dir=base, sync_live_environment=False)
            try:
                # 1. Orphan active_profile must reset to '' ('Özel') rather than selecting disabled header
                self.assertEqual(win.meta.get("active_profile"), "")
                self.assertEqual(win.profile_cmb.itemData(win.profile_cmb.currentIndex()), "")
                presets = win._get_custom_presets()
                self.assertIn("LegacyListeProfil", presets)
                self.assertIn("MalformedCountProfil", presets)
                self.assertEqual(presets["LegacyListeProfil"]["enabled_count"], 2)
                self.assertEqual(presets["MalformedCountProfil"]["enabled_count"], 1)

                # Export an older backup BEFORE adding newer user profiles
                backup_json = base / "older_backup.json"
                win.export_to_file(backup_json)

                # 2. Clicking '+ Profil Oluştur' (btn_new_profile.click() emits clicked(False)) MUST prompt Yes/No/Cancel
                wiz_opened = [0]

                class _FakeWizard:
                    def __init__(self, parent: MainWindow) -> None:
                        wiz_opened[0] += 1
                        self.result_name = "SifirdanYeniProfil"
                        self.result_tool_ids = {"caveman"}
                        self.result_skills: set[str] = set()
                        self.result_tags = ["token_saver"]

                    def exec(self) -> int:
                        return int(QDialog.DialogCode.Accepted)

                # 2a. Cancel -> neither saves current setup nor opens 0-based ProfileWizardDialog
                with (
                    mock.patch.object(win, "_ask_save_current_before_create", return_value="cancel") as m_ask,
                    mock.patch("app.ui.mixins.profiles_mixin.ProfileWizardDialog", _FakeWizard),
                ):
                    win.btn_new_profile.click()
                    self.assertEqual(m_ask.call_count, 1)
                    self.assertEqual(wiz_opened[0], 0)

                # 2b. Real QMessageBox modal event-loop button wiring: Yes -> 'yes', No -> 'no', Cancel -> 'cancel'
                seen_choices: list[str] = []
                for want_text in (tr("tr", "btn_yes"), tr("tr", "btn_no"), tr("tr", "btn_cancel")):
                    def _click_modal_btn(target_lbl: str = want_text) -> None:
                        w = QApplication.activeModalWidget()
                        self.assertIsInstance(w, QMessageBox)
                        if isinstance(w, QMessageBox):
                            btn = next(b for b in w.buttons() if b.text() == target_lbl)
                            btn.click()

                    QTimer.singleShot(0, _click_modal_btn)
                    seen_choices.append(win._ask_save_current_before_create())
                self.assertEqual(seen_choices, ["yes", "no", "cancel"])

                # 2c. Yes -> saves current setup; second Yes suggests non-colliding default name & confirms overwrite
                win.projects_map["project-train-unity"] = str(base)
                observed_defaults: list[str] = []

                def _fake_get_text_first(_parent: object, _title: str, _label: str, text: str = "") -> tuple[str, bool]:
                    observed_defaults.append(text)
                    return ("project-train-unity", True)

                with (
                    mock.patch.object(win, "_ask_save_current_before_create", return_value="yes"),
                    mock.patch("app.ui.mixins.profiles_mixin.QInputDialog.getText", side_effect=_fake_get_text_first),
                ):
                    win.btn_new_profile.click()
                self.assertIn("project-train-unity", win._get_custom_presets())
                self.assertEqual(win.meta.get("active_profile"), "custom:project-train-unity")

                def _fake_get_text_second(_parent: object, _title: str, _label: str, text: str = "") -> tuple[str, bool]:
                    observed_defaults.append(text)
                    return (text, True)

                with (
                    mock.patch.object(win, "_ask_save_current_before_create", return_value="yes"),
                    mock.patch("app.ui.mixins.profiles_mixin.QInputDialog.getText", side_effect=_fake_get_text_second),
                ):
                    win.btn_new_profile.click()
                self.assertEqual(observed_defaults[-1], "project-train-unity (2)")
                self.assertIn("project-train-unity (2)", win._get_custom_presets())

                # 2d. No -> launches 0-based ProfileWizardDialog and saves resulting profile
                with (
                    mock.patch.object(win, "_ask_save_current_before_create", return_value="no"),
                    mock.patch("app.ui.mixins.profiles_mixin.ProfileWizardDialog", _FakeWizard),
                ):
                    win.btn_new_profile.click()
                self.assertEqual(wiz_opened[0], 1)
                self.assertIn("SifirdanYeniProfil", win._get_custom_presets())

                # 3. Importing older backup MUST preserve user profiles added later so they remain visible & deletable
                win.import_from_file(backup_json)
                after_imp = set(win._get_custom_presets().keys())
                for expected_name in (
                    "LegacyListeProfil",
                    "MalformedCountProfil",
                    "project-train-unity",
                    "project-train-unity (2)",
                    "SifirdanYeniProfil",
                ):
                    self.assertIn(expected_name, after_imp)
                    self.assertGreaterEqual(win.profile_cmb.findData(f"custom:{expected_name}"), 0)

                # 4. ManageProfilesDialog shows all profiles, auto-selects active/first row, and deletes cleanly
                win.apply_custom_preset("SifirdanYeniProfil")
                mdlg = ManageProfilesDialog(win)
                try:
                    listed_names = [
                        str(mdlg.list_w.item(i).data(Qt.ItemDataRole.UserRole) or "")
                        for i in range(mdlg.list_w.count())
                    ]
                    self.assertEqual(set(listed_names), after_imp)
                    self.assertEqual(mdlg._selected_name(), "SifirdanYeniProfil")
                    self.assertTrue(mdlg.btn_delete.isEnabled())
                    self.assertTrue(mdlg.btn_rename.isEnabled())
                    self.assertTrue(mdlg.btn_apply.isEnabled())

                    # Delete active profile -> clears active_profile to '' and removes from combo & disk
                    with mock.patch(
                        "app.ui.dialogs.manage_profiles.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes,
                    ):
                        mdlg._delete_selected()
                    self.assertNotIn("SifirdanYeniProfil", win._get_custom_presets())
                    self.assertEqual(win.meta.get("active_profile"), "")
                    self.assertEqual(win.profile_cmb.findData("custom:SifirdanYeniProfil"), -1)

                    # Multi-select delete remaining added profiles
                    mdlg.list_w.selectAll()
                    with mock.patch(
                        "app.ui.dialogs.manage_profiles.QMessageBox.question",
                        return_value=QMessageBox.StandardButton.Yes,
                    ):
                        mdlg._delete_selected()
                    self.assertEqual(win._get_custom_presets(), {})
                finally:
                    mdlg.close()

                disk_doc = json.loads((base / STATE_FILENAME).read_text(encoding="utf-8"))
                self.assertEqual(disk_doc["meta"]["custom_presets"], {})

                # 5. Caveman & selective skill_pack 2x-AGY-deduped diagnostics + Auto-Heal end-to-end resolution
                from app.auto_heal import execute_background_heal_plan
                from app.diagnostics import test_tool_connection_e2e, test_tool_for_client_e2e

                iso_home = base / "iso_home"
                (iso_home / ".gemini" / "config").mkdir(parents=True)
                (iso_home / ".codex").mkdir(parents=True)
                cv_dir = iso_home / ".agents" / "skills" / "caveman"
                cv_dir.mkdir(parents=True)
                (cv_dir / "SKILL.md").write_text("---\nname: caveman\n---\n# Caveman\n", encoding="utf-8")

                cv_tool = next(t for t in win.tools if t.id == "caveman")
                cv_tool.in_workspace = True
                cv_tool.installed = True
                cv_tool.enabled = True
                cv_tool.clients = {"AGY": True, "CDX": True, "CLD": False, "CUR": False}

                ok_sync, _ = sync_caveman_on_disk(
                    cv_tool,
                    agents_root=iso_home / ".agents",
                    agy_skills_root=iso_home / ".gemini" / "config" / "skills",
                    lang="tr",
                    runtime_active=True,
                    projects_map={},
                    home_dir=iso_home,
                )
                self.assertTrue(ok_sync)
                # Duplicate ~/.gemini/config/skills/caveman MUST be omitted when CDX (.agents/skills) is active
                self.assertFalse((iso_home / ".gemini" / "config" / "skills" / "caveman" / "SKILL.md").exists())
                self.assertTrue((iso_home / ".agents" / "skills" / "caveman" / "SKILL.md").is_file())

                ok_all, _ms, msg_all, _raw = test_tool_connection_e2e(
                    cv_tool, win.vault, {}, lang="tr", home_dir=iso_home
                )
                self.assertTrue(ok_all, msg_all)
                for c_code, exp_badge in (("AGY", "pass"), ("CDX", "pass"), ("CLD", "off_client"), ("CUR", "off_client")):
                    ok_c, _ms_c, msg_c, _raw_c, badge_c = test_tool_for_client_e2e(
                        cv_tool, c_code, win.vault, {}, runtime_active=True, lang="tr", home_dir=iso_home
                    )
                    self.assertTrue(ok_c, f"{c_code}: {msg_c}")
                    self.assertEqual(badge_c, exp_badge)

                # Simulate broken AGY rule -> diagnostics detects it -> Auto-Heal fixes it -> diagnostics passes!
                agy_rule_md = iso_home / ".gemini" / "config" / "plugins" / AGY_CAVEMAN_PLUGIN_DIR / "rules" / "AGENTS.md"
                agy_rule_md.unlink()
                ok_broken, _, msg_broken, raw_broken = test_tool_connection_e2e(
                    cv_tool, win.vault, {}, lang="tr", home_dir=iso_home
                )
                self.assertFalse(ok_broken)
                self.assertIn("AGY skill senkronu eksik", msg_broken)

                win.logs.add("WARN", "Caveman", f"Tanılama başarısız: {msg_broken}", raw_broken)
                win._refresh_logs_tab()
                warn_row = next(r for r in win._current_logs if r["tool"] == "Caveman" and r["level"] == "WARN")
                warn_id = int(warn_row["id"])
                self.assertIn(warn_id, win._log_heal_plans)

                with mock.patch("pathlib.Path.home", return_value=iso_home):
                    h_ok, h_sum, h_raw = execute_background_heal_plan(
                        win._log_heal_plans[warn_id],
                        win.tools,
                        win.active_skills,
                        {},
                        win.vault,
                        lang="tr",
                        runtime_active=True,
                    )
                self.assertTrue(h_ok, h_sum)
                win.logs.add("INFO", "Caveman", tr("tr", "log_auto_heal", note=f" ({h_sum})"), h_raw)
                win._refresh_logs_tab()
                # Historical WARN row must now be marked resolved (no longer keeping an active Fix button)
                self.assertNotIn(warn_id, win._log_heal_plans)
                ok_fixed, _, msg_fixed, _ = test_tool_connection_e2e(
                    cv_tool, win.vault, {}, lang="tr", home_dir=iso_home
                )
                self.assertTrue(ok_fixed, msg_fixed)

                # Selective skill_pack (AGY+CDX with 1 disabled subskill) must also pass ALL + AGY + CDX diagnostics
                sp_repo = iso_home / ".agents" / "skills_disabled" / "sel_pack"
                for sub_nm in ("sub_a", "sub_b"):
                    (sp_repo / "skills" / sub_nm).mkdir(parents=True)
                    (sp_repo / "skills" / sub_nm / "SKILL.md").write_text(f"---\nname: {sub_nm}\n---\n", encoding="utf-8")
                sp_tool = ToolSpec(
                    id="sel_pack", name="Sel Pack", category="coding_dev", kind="skill_pack",
                    version="v1.0.0", repo_url="", schema_tokens=300, summary="", details="", when_to_use="",
                    in_workspace=True, installed=True, enabled=True,
                    clients={"AGY": True, "CDX": True, "CLD": False, "CUR": False},
                    disabled_subskills=["sub_b"],
                )
                sync_custom_skill_tools_on_disk(
                    [sp_tool],
                    agents_root=iso_home / ".agents",
                    agy_skills_root=iso_home / ".gemini" / "config" / "skills",
                    lang="tr",
                    runtime_active=True,
                )
                self.assertTrue(test_tool_connection_e2e(sp_tool, win.vault, {}, lang="tr", home_dir=iso_home)[0])
                self.assertEqual(
                    test_tool_for_client_e2e(sp_tool, "AGY", win.vault, {}, runtime_active=True, lang="tr", home_dir=iso_home)[4],
                    "pass",
                )
                self.assertEqual(
                    test_tool_for_client_e2e(sp_tool, "CDX", win.vault, {}, runtime_active=True, lang="tr", home_dir=iso_home)[4],
                    "pass",
                )
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_post_update_relaunch_turkish_paths_and_startup_splash_handoff(self) -> None:
        import time as _t
        from PySide6.QtWidgets import QApplication
        import main as main_mod
        from app.mcp_config import build_mcp_exec_launcher_entry
        from app.ui.dialogs.app_update import AppUpdateDialog
        from app.ui.main_window import MainWindow
        from app.updater import parse_semver, perform_exe_atomic_swap

        self.assertLess(parse_semver("1.8.5"), parse_semver("1.8.5.1"))
        self.assertEqual(parse_semver("1.8.6"), parse_semver("1.8.6.0"))
        self.assertLess(parse_semver("1.8.6"), parse_semver("1.9.0"))

        # 1. Direct Win32 CreateProcessW relaunch (no PowerShell -EncodedCommand / DETACHED_PROCESS ConsoleHost abort)
        with tempfile.TemporaryDirectory() as td:
            tr_dir = pathlib.Path(td) / "Windows Klasörleri" / "Downloads [Test]"
            tr_dir.mkdir(parents=True, exist_ok=True)
            cur_exe = tr_dir / "AIconomy.exe"
            new_exe = tr_dir / "AIconomy.exe.new"
            cur_exe.write_bytes(b"MZ_OLD_V184")
            new_exe.write_bytes(b"MZ_NEW_V186")

            fake_parent_proc = mock.Mock()
            fake_parent_proc.name.return_value = "AIconomy.exe"
            polluted_env = {
                "_MEIPASS": r"C:\Temp\_MEI_STALE",
                "_MEIPASS2": r"C:\Temp\_MEI_STALE",
                "_PYI_APPLICATION_HOME_DIR": r"C:\Temp\_MEI_STALE",
                "_PYI_SPLASH_IPC": "54321",
                "QT_PLUGIN_PATH": r"C:\Temp\_MEI_STALE\PySide6\plugins",
                "PATH": r"C:\Temp\_MEI_STALE;C:\Windows\System32",
            }
            with (
                mock.patch.dict(os.environ, polluted_env, clear=False),
                mock.patch("os.getpid", return_value=42424),
                mock.patch("os.getppid", return_value=41414),
                mock.patch("psutil.Process", return_value=fake_parent_proc),
                mock.patch("subprocess.Popen") as m_pop,
            ):
                swapped, old_path = perform_exe_atomic_swap(cur_exe, new_exe, spawn_relauncher=True)

            self.assertTrue(swapped)
            self.assertEqual(cur_exe.read_bytes(), b"MZ_NEW_V186")
            self.assertEqual(old_path.read_bytes(), b"MZ_OLD_V184")
            self.assertTrue(m_pop.called)
            spawn_argv = m_pop.call_args.args[0]
            spawn_kw = m_pop.call_args.kwargs
            self.assertEqual(spawn_argv, [str(cur_exe), "--post-update-relaunch"])
            self.assertEqual(pathlib.Path(spawn_kw["cwd"]).resolve(), tr_dir.resolve())
            self.assertTrue(spawn_kw.get("close_fds"))
            passed_env = spawn_kw.get("env") or {}
            self.assertEqual(passed_env.get("AICONOMY_PARENT_PID"), "42424")
            self.assertEqual(passed_env.get("AICONOMY_BOOT_PID"), "41414")
            for leak_k in ("_MEIPASS", "_MEIPASS2", "_PYI_APPLICATION_HOME_DIR", "_PYI_SPLASH_IPC", "QT_PLUGIN_PATH"):
                self.assertNotIn(leak_k, passed_env)
            self.assertNotIn("_MEI_STALE", passed_env.get("PATH", ""))
            # Must NEVER combine DETACHED_PROCESS (0x08) with CREATE_NO_WINDOW (0x08000000)
            cflags = int(spawn_kw.get("creationflags") or 0)
            self.assertEqual(cflags & 0x00000008, 0)

            # Verify new instance waits for parent + bootloader PIDs, scrubs relaunch env, and cleans .exe.old
            alive_checks = [True, True, False, False]
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "AICONOMY_PARENT_PID": "42424",
                        "AICONOMY_BOOT_PID": "41414",
                        "AICONOMY_OLD_EXE": str(old_path),
                    },
                    clear=False,
                ),
                mock.patch("psutil.pid_exists", side_effect=lambda _p: alive_checks.pop(0) if alive_checks else False),
                mock.patch("time.sleep"),
            ):
                main_mod._wait_for_relaunch_parent_pids(max_wait_s=5.0)
                self.assertNotIn("AICONOMY_PARENT_PID", os.environ)
                self.assertNotIn("AICONOMY_BOOT_PID", os.environ)
                self.assertNotIn("AICONOMY_OLD_EXE", os.environ)

            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "executable", str(cur_exe)),
            ):
                main_mod._cleanup_old_exe_swap(retry_attempts=3)
            self.assertFalse(old_path.exists())

        # 2. Single-instance mutex shutdown-race retry (must close duplicate handle before sleeping & acquire cleanly)
        closed_handles: list[int] = []
        create_calls = [0]
        err_seq = [183, 183, 0]
        fake_create_err = [0]

        def _fake_create_mutex(_sec: object, _own: bool, _name: str) -> int:
            idx = min(create_calls[0], len(err_seq) - 1)
            create_calls[0] += 1
            fake_create_err[0] = err_seq[idx]
            return 400 + create_calls[0]

        fake_k32 = mock.Mock()
        fake_k32.CreateMutexW.side_effect = _fake_create_mutex
        fake_k32.OpenMutexW.return_value = 0
        fake_k32.CloseHandle.side_effect = lambda h: (closed_handles.append(int(h)), True)[1]

        with (
            mock.patch("ctypes.get_last_error", side_effect=lambda: fake_create_err[0]),
            mock.patch.object(main_mod, "_activate_running_instance", return_value=False),
            mock.patch.object(main_mod, "_terminate_stale_instances", return_value=0),
            mock.patch("time.sleep"),
        ):
            mtx_h, cont = main_mod._acquire_single_instance_mutex(fake_k32, is_relaunch=True)
        self.assertTrue(cont)
        self.assertEqual(mtx_h, 403)
        self.assertEqual(closed_handles, [401, 402])

        # 3. Frozen --mcp-exec fallback suppresses bootloader splash; AppUpdateDialog unwinds modal loop cleanly
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            ready_fired = [0]
            win = MainWindow(
                data_dir=base,
                sync_live_environment=False,
                on_startup_ready=lambda: ready_fired.__setitem__(0, ready_fired[0] + 1),
            )
            try:
                t_sample = win.tools[0]
                with (
                    mock.patch("app.mcp_bridge.ensure_fast_bridge_binary", return_value=None),
                    mock.patch.object(sys, "frozen", True, create=True),
                ):
                    entry = build_mcp_exec_launcher_entry(t_sample, win.vault)
                self.assertEqual(entry.get("env"), {"PYINSTALLER_SUPPRESS_SPLASH_SCREEN": "1"})

                deadline = _t.monotonic() + 3.0
                while _t.monotonic() < deadline and ready_fired[0] == 0:
                    app.processEvents()
                    _t.sleep(0.02)
                self.assertEqual(ready_fired[0], 1)

                quit_called = [0]
                with mock.patch("app.ui.dialogs.app_update.check_for_app_updates") as m_chk:
                    from app.updater import UpdateCheckResult

                    m_chk.return_value = UpdateCheckResult(True, False, "1.8.5", "1.8.5", "", "", "", "", False, "ok")
                    dlg = AppUpdateDialog(win, initial_result=m_chk.return_value)
                    dlg.show()
                    app.processEvents()
                    with mock.patch.object(win, "_quit_app", side_effect=lambda: quit_called.__setitem__(0, quit_called[0] + 1)):
                        dlg._on_applied(True, "swap_exe", "v9.9.9 ok")
                        app.processEvents()
                    self.assertEqual(quit_called[0], 1)
                    dlg.close()
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_v187_npx_cache_heal_pin_persistence_and_tag_guards(self) -> None:
        """Verify v1.8.7 corrupt _npx bin/main recovery, purge on heal/install, early cmd crash exit code, pin persistence, and SemVer tag filtering."""
        from app.diagnostics import (
            _is_npx_cache_entry_corrupt,
            _prune_corrupt_npx_cache_dirs,
            _run_stdio_handshake,
            _try_clean_corrupt_npx_cache,
        )
        from app.plugins import (
            _extract_clean_semver_tag,
            _format_version_tag,
            _read_npx_cached_version,
            check_single_tool_update,
            purge_npx_package_cache,
        )

        # 1. Corrupt _npx/<hash> missing bin target (`dist/server.js`) detected & pruned while healthy sibling survives
        with tempfile.TemporaryDirectory() as td:
            npx_root = pathlib.Path(td) / "npm-cache" / "_npx"
            broken = npx_root / "257969ecb0d5f17c"
            broken_pkg = broken / "node_modules" / "3d-asset-processing-mcp"
            (broken_pkg / "dist").mkdir(parents=True)
            (broken / "package.json").write_text(
                '{"dependencies":{"3d-asset-processing-mcp":"0.0.1-beta.6"}}',
                encoding="utf-8",
            )
            (broken_pkg / "package.json").write_text(
                '{"name":"3d-asset-processing-mcp","version":"0.0.1-beta.6","bin":{"3d-asset-processing-mcp":"./dist/server.js"}}',
                encoding="utf-8",
            )
            (broken_pkg / "dist" / "server.d.ts").write_text("export {};\n", encoding="utf-8")

            healthy = npx_root / "aabbccdd11223344"
            healthy_pkg = healthy / "node_modules" / "3d-asset-processing-mcp"
            (healthy_pkg / "dist").mkdir(parents=True)
            (healthy / "package.json").write_text(
                '{"dependencies":{"3d-asset-processing-mcp":"0.0.1-beta.6"}}',
                encoding="utf-8",
            )
            (healthy_pkg / "package.json").write_text(
                '{"name":"3d-asset-processing-mcp","version":"0.0.1-beta.6","bin":{"3d-asset-processing-mcp":"./dist/server.js"}}',
                encoding="utf-8",
            )
            (healthy_pkg / "dist" / "server.js").write_text("console.log('ok');\n", encoding="utf-8")

            self.assertTrue(_is_npx_cache_entry_corrupt(broken))
            self.assertFalse(_is_npx_cache_entry_corrupt(healthy))
            self.assertEqual(_read_npx_cached_version("3d-asset-processing-mcp", npx_roots=[npx_root]), "0.0.1-beta.6")

            removed = _prune_corrupt_npx_cache_dirs([npx_root], min_age_s=0.0)
            self.assertEqual(removed, 1)
            self.assertFalse(broken.exists())
            self.assertTrue(healthy.exists())

            # 2. _try_clean_corrupt_npx_cache cleans MODULE_NOT_FOUND / Cannot find module inside _npx/<hash>
            broken2 = npx_root / "deadbeef99887766"
            (broken2 / "node_modules" / "3d-asset-processing-mcp").mkdir(parents=True)
            err_trace = (
                "node:internal/modules/cjs/loader:1568\n"
                f"Error: Cannot find module '{broken2 / 'node_modules' / '3d-asset-processing-mcp' / 'dist' / 'server.js'}'\n"
            )
            self.assertTrue(_try_clean_corrupt_npx_cache(err_trace))
            self.assertFalse(broken2.exists())
            self.assertTrue(healthy.exists())

            # 3. purge_npx_package_cache evicts only target package cache, preserving unrelated packages
            other = npx_root / "1122334455667788"
            other_pkg = other / "node_modules" / "@upstash" / "context7-mcp"
            other_pkg.mkdir(parents=True)
            (other / "package.json").write_text('{"dependencies":{"@upstash/context7-mcp":"1.0.0"}}', encoding="utf-8")
            (other_pkg / "package.json").write_text('{"name":"@upstash/context7-mcp","version":"1.0.0"}', encoding="utf-8")

            evicted = purge_npx_package_cache("3d-asset-processing-mcp", npx_roots=[npx_root])
            self.assertEqual(evicted, 1)
            self.assertFalse(healthy.exists())
            self.assertTrue(other.exists())

        # 4. Early crash (stdout EOF before timeout while cmd wrapper exits 1) reports exit code, NEVER fake timeout
        import io
        import time as _t

        fake_proc = mock.MagicMock()
        fake_proc.pid = 99999999
        fake_proc.stdin = io.StringIO()
        fake_proc.stdout = io.StringIO("")
        fake_proc.stderr = io.StringIO("Error: Cannot find module 'server.js'\n")
        fake_proc.poll.return_value = None  # Simulates cmd.exe wrapper still tearing down right at stdout EOF
        fake_proc.wait.return_value = 1

        with (
            mock.patch("subprocess.Popen", return_value=fake_proc),
            mock.patch("app.diagnostics._terminate_proc_tree"),
        ):
            ok_h, ms_h, lbl_h, det_h = _run_stdio_handshake(
                "npx.cmd",
                ["-y", "broken-pkg"],
                {},
                _t.perf_counter(),
                "",
                lang="tr",
                _retry_npx=False,
            )
        self.assertFalse(ok_h)
        self.assertEqual(ms_h, -1)
        self.assertIn("stdio çıkış kodu 1", lbl_h)
        self.assertNotIn("zaman aşımı", lbl_h)
        self.assertIn("Cannot find module", det_h)

        # 5. StateStore.load_into syncs upgraded built-in pins (`blender_mcp` 2.6.7), normalizes stale pre-migration versions (`gltf_transform` v4.5.1, `trellis` v1.1.0), and preserves `caveman` v5.1.0
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            roaming = base / "Roaming"
            fake_home = base / "Home"
            fake_npx = base / "Local" / "npm-cache" / "_npx"
            dist_info = roaming / "uv" / "tools" / "mcp-for-blender" / "Lib" / "site-packages" / "mcp_for_blender-2.6.7.dist-info"
            dist_info.mkdir(parents=True)
            (dist_info / "METADATA").write_text("Name: mcp-for-blender\nVersion: 2.6.7\n", encoding="utf-8")

            state_path = base / STATE_FILENAME
            legacy_doc = {
                "active_blender_skills": ["blender-director"],
                "meta": {"first_run_dismissed": True},
                "tools": {
                    "blender_mcp": {"name": "Blender MCP", "version": "v2.6.7", "in_workspace": True, "installed": True, "enabled": True},
                    "gltf_transform": {"name": "glTF-Transform MCP", "version": "v4.5.1", "in_workspace": True, "installed": True, "enabled": True},
                    "trellis": {"name": "TRELLIS (local GPU)", "version": "v1.1.0", "in_workspace": True, "installed": True, "enabled": False},
                    "caveman": {"name": "Caveman", "version": "v5.1.0", "in_workspace": True, "installed": True, "enabled": True},
                },
            }
            state_path.write_text(json.dumps(legacy_doc), encoding="utf-8")
            vault = WindowsDpapiVault(base / VAULT_FILENAME)
            store = StateStore(state_path, vault=vault)
            cat = build_default_catalog()
            store.load_into(cat, vault=vault, appdata_dir=roaming, home_dir=fake_home, npx_roots=[fake_npx])
            by_id = {t.id: t for t in cat}

            self.assertEqual(by_id["blender_mcp"].version, "v2.6.7")
            self.assertEqual(by_id["blender_mcp"].mcp_args, ["mcp-for-blender==2.6.7"])
            self.assertEqual(by_id["blender_mcp"].install_cmd, "uvx mcp-for-blender==2.6.7")
            self.assertEqual(by_id["gltf_transform"].version, "v0.0.1-beta.6")
            self.assertEqual(by_id["gltf_transform"].mcp_args, ["-y", "3d-asset-processing-mcp@0.0.1-beta.6"])
            self.assertEqual(by_id["trellis"].version, "v0.8.1")
            self.assertEqual(by_id["caveman"].version, "v5.1.0")

            resaved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(resaved["tools"]["gltf_transform"]["repo_url"], "https://github.com/GeoLibra/3d-asset-processing-mcp")
            self.assertEqual(resaved["tools"]["gltf_transform"]["version"], "v0.0.1-beta.6")

        # 6. Non-SemVer monorepo commit-SHA tags never produce `vagent-skills-...`
        self.assertEqual(_extract_clean_semver_tag("agent-skills-18e8440f8e9eebe072fe1617bf19af957e942a97"), "")
        self.assertEqual(_extract_clean_semver_tag("nightly-20261219"), "")
        self.assertEqual(_extract_clean_semver_tag("v5.1.0"), "5.1.0")
        self.assertEqual(_extract_clean_semver_tag("agent-skills-v1.4.2"), "1.4.2")
        self.assertEqual(_format_version_tag("1.8.7"), "v1.8.7")
        self.assertEqual(_format_version_tag("custom-branch"), "custom-branch")

        vas = next(t for t in build_default_catalog() if t.id == "vercel_agent_skills")
        with (
            mock.patch("app.plugins.detect_installed_local_version", return_value="1.0.0"),
            mock.patch(
                "app.plugins.resolve_github_latest_release_web",
                return_value=(
                    "agent-skills-18e8440f8e9eebe072fe1617bf19af957e942a97",
                    "https://github.com/vercel-labs/agent-skills/releases/tag/agent-skills-18e8440f8e9eebe072fe1617bf19af957e942a97",
                    True,
                ),
            ),
        ):
            chk = check_single_tool_update(vas)
        self.assertEqual(chk.local_version, "v1.0.0")
        self.assertEqual(chk.latest_version, "v1.0.0")
        self.assertNotIn("vagent-skills", chk.latest_version)
        self.assertFalse(chk.has_update)

    def test_v190_crash_guard_stdio_integrity_system_install_and_auto_profile(self) -> None:
        """Verify v1.9.0 crash guard secret redaction, <1ms stdio package integrity probe, MS-SHLLINK permanent installer, and auto-profile matching."""
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication, QMessageBox
        from app.auto_heal import classify_log_for_auto_heal
        from app.crash_guard import (
            CRASH_LOG_FILENAME,
            install_crash_guard,
            record_unhandled_exception,
            uninstall_crash_guard,
        )
        from app.diagnostics import inspect_stdio_package_integrity
        from app.processes import probe_tool_health
        from app.system_install import (
            _CLSID_SHELL_LINK,
            _LNK_HEADER_SIZE,
            build_autostart_command,
            create_windows_shortcut,
            get_permanent_install_exe,
            install_app_to_local_programs,
            is_running_from_permanent_install,
            is_running_from_volatile_folder,
            set_windows_autostart_enabled,
        )
        from app.ui.dialogs.manage_profiles import ManageProfilesDialog
        from app.ui.dialogs.settings import SettingsDialog
        from app.ui.main_window import MainWindow

        # 1. Global Crash Guard: secret redaction, deduplication, LogDatabase ERR row, and clean hook teardown
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            vault = WindowsDpapiVault(base / VAULT_FILENAME)
            vault.set_secret("OPENAI_API_KEY", "sk-LiveSecretToken9988776655443322")
            logs_db = LogDatabase(base / LOG_DB_FILENAME, vault=vault)

            class _DummyWin:
                lang = "tr"

                def __init__(self) -> None:
                    self.vault = vault
                    self.logs = logs_db

            dummy_w = _DummyWin()
            prev_sys = sys.excepthook
            prev_thr = threading.excepthook
            try:
                crash_file = install_crash_guard(base, win_provider=lambda: dummy_w, enable_faulthandler=True)
                self.assertNotEqual(sys.excepthook, prev_sys)
                self.assertNotEqual(threading.excepthook, prev_thr)

                try:
                    raise RuntimeError("Callback failed using sk-LiveSecretToken9988776655443322")
                except RuntimeError as exc:
                    recorded1 = record_unhandled_exception(type(exc), exc, exc.__traceback__, thread_name="Worker-1")
                    recorded2 = record_unhandled_exception(type(exc), exc, exc.__traceback__, thread_name="Worker-1")

                self.assertTrue(recorded1)
                self.assertFalse(recorded2)  # Deduplicated within 5s burst window
                self.assertFalse(record_unhandled_exception(SystemExit, SystemExit(0), None))

                crash_txt = crash_file.read_text(encoding="utf-8")
                self.assertIn("RuntimeError", crash_txt)
                self.assertNotIn("sk-LiveSecretToken9988776655443322", crash_txt)
                self.assertTrue((base / CRASH_LOG_FILENAME).is_file())

                rows = logs_db.query(level="ERR")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["tool"], "Runtime Guard")
                self.assertNotIn("sk-LiveSecretToken9988776655443322", rows[0]["summary"])
                self.assertNotIn("sk-LiveSecretToken9988776655443322", rows[0]["raw_detail"])
            finally:
                uninstall_crash_guard()
            self.assertEqual(sys.excepthook, prev_sys)
            self.assertEqual(threading.excepthook, prev_thr)

        # 2. <1ms Zero-Subprocess Stdio Package Integrity Probe -> WARN badge + Auto-Heal plan
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            roaming = base / "Roaming"
            local_app = base / "Local"
            npx_root = local_app / "npm-cache" / "_npx"

            cat = build_default_catalog()
            gltf = next(t for t in cat if t.id == "gltf_transform")
            gltf.in_workspace = True
            gltf.installed = True
            gltf.enabled = True

            # Uncached on-demand npx package is healthy (not falsely flagged before first run)
            ok0, err0 = inspect_stdio_package_integrity(gltf, appdata_dir=roaming, npx_roots=[npx_root], lang="tr")
            self.assertTrue(ok0)
            self.assertEqual(err0, "")

            # Corrupt _npx cache entry missing `dist/server.js` immediately flags corrupt package
            broken_npx = npx_root / "257969ecb0d5f17c"
            broken_pkg = broken_npx / "node_modules" / "3d-asset-processing-mcp"
            (broken_pkg / "dist").mkdir(parents=True)
            (broken_npx / "package.json").write_text('{"dependencies":{"3d-asset-processing-mcp":"0.0.1-beta.6"}}', encoding="utf-8")
            (broken_pkg / "package.json").write_text(
                '{"name":"3d-asset-processing-mcp","version":"0.0.1-beta.6","bin":{"3d-asset-processing-mcp":"./dist/server.js"}}',
                encoding="utf-8",
            )
            ok1, err1 = inspect_stdio_package_integrity(gltf, appdata_dir=roaming, npx_roots=[npx_root], lang="tr")
            self.assertFalse(ok1)
            self.assertIn("Cannot find module", err1)

            with (
                mock.patch("app.processes.resolve_executable_no_cwd", return_value=r"C:\Program Files\nodejs\npx.cmd"),
                mock.patch("app.diagnostics.inspect_stdio_package_integrity", return_value=(False, err1)),
            ):
                p_ok, h_state, ping_lbl, _ms, p_det, _loc = probe_tool_health(
                    gltf, 10, {}, {}, lang="tr", runtime_active=True
                )
            self.assertFalse(p_ok)
            self.assertEqual(h_state, "warn")
            self.assertEqual(ping_lbl, "Paket bozuk")
            heal = classify_log_for_auto_heal(
                {"level": "WARN", "tool": gltf.name, "summary": ping_lbl, "raw_detail": p_det},
                cat,
                lang="tr",
            )
            self.assertIsNotNone(heal)
            assert heal is not None
            self.assertEqual(heal.action_id, "install_missing_tool")

            # Corrupt uv tool environment missing Scripts/python.exe
            bm = next(t for t in cat if t.id == "blender_mcp")
            bad_uv = roaming / "uv" / "tools" / "mcp-for-blender" / "Lib" / "site-packages"
            bad_uv.mkdir(parents=True)
            ok_uv, err_uv = inspect_stdio_package_integrity(bm, appdata_dir=roaming, npx_roots=[npx_root], lang="en")
            self.assertFalse(ok_uv)
            self.assertIn("Corrupt uv tool environment", err_uv)

        # 3. Permanent Windows Installer, Zero-Subprocess [MS-SHLLINK] .lnk Writer, and HKCU Tray Autostart
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            dl_dir = base / "Downloads"
            dl_dir.mkdir(parents=True)
            # Non-executable dummy payload (never executed — respects live AV sensors)
            fake_exe = dl_dir / "AIconomy.exe"
            fake_exe.write_bytes(b"AICONOMY_DUMMY_PAYLOAD_V190")
            local_app = base / "LocalAppData"
            sm_dir = base / "StartMenu" / "Programs"
            dk_dir = base / "Türkçe Masaüstü"

            self.assertTrue(is_running_from_volatile_folder(fake_exe))
            self.assertFalse(is_running_from_permanent_install(fake_exe, localappdata_dir=local_app))

            with mock.patch("app.system_install.is_windows_autostart_enabled", return_value=False):
                ok_inst, dest_exe, _inst_msg = install_app_to_local_programs(
                    source_exe=fake_exe,
                    localappdata_dir=local_app,
                    start_menu_dir=sm_dir,
                    desktop_dir=dk_dir,
                    create_start_menu=True,
                    create_desktop=True,
                    relaunch_installed=False,
                    lang="tr",
                )
            self.assertTrue(ok_inst)
            self.assertEqual(dest_exe, get_permanent_install_exe(localappdata_dir=local_app))
            self.assertEqual(dest_exe.read_bytes(), b"AICONOMY_DUMMY_PAYLOAD_V190")
            self.assertTrue(is_running_from_permanent_install(dest_exe, localappdata_dir=local_app))
            self.assertFalse(is_running_from_volatile_folder(dest_exe, localappdata_dir=local_app))

            sm_lnk = sm_dir / "AIconomy.lnk"
            dk_lnk = dk_dir / "AIconomy.lnk"
            self.assertTrue(sm_lnk.is_file())
            self.assertTrue(dk_lnk.is_file())
            lnk_bytes = dk_lnk.read_bytes()
            self.assertEqual(int.from_bytes(lnk_bytes[:4], "little"), _LNK_HEADER_SIZE)
            self.assertEqual(lnk_bytes[4:20], _CLSID_SHELL_LINK)
            self.assertIn(str(dest_exe.resolve()).encode("utf-16-le"), lnk_bytes)

            tray_lnk = create_windows_shortcut(base / "Tray.lnk", dest_exe, arguments="--start-in-tray")
            self.assertIn("--start-in-tray".encode("utf-16-le"), tray_lnk.read_bytes())

            auto_cmd = build_autostart_command(dest_exe)
            self.assertTrue(auto_cmd.endswith(" --start-in-tray"))
            fake_reg_key = mock.MagicMock()
            fake_reg_key.__enter__.return_value = fake_reg_key
            with mock.patch("app.system_install.winreg") as m_reg:
                m_reg.HKEY_CURRENT_USER = 1
                m_reg.KEY_SET_VALUE = 2
                m_reg.REG_SZ = 1
                m_reg.CreateKeyEx.return_value = fake_reg_key
                ok_as1, _ = set_windows_autostart_enabled(True, exe_path=dest_exe, lang="tr")
                self.assertTrue(ok_as1)
                m_reg.SetValueEx.assert_called_once()
                ok_as2, _ = set_windows_autostart_enabled(False, exe_path=dest_exe, lang="tr")
                self.assertTrue(ok_as2)
                m_reg.DeleteValue.assert_called_once()

        # 4. Project / Engine Auto-Profile Matching, Explicit Binding, Unsaved Custom Layout Protection, & Settings UI
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            proj_dir = base / "project-train-unity"
            proj_dir.mkdir(parents=True)
            win = MainWindow(data_dir=base, sync_live_environment=False)
            try:
                win.projects_map["project-train-unity"] = str(proj_dir)
                presets = win._get_custom_presets()
                presets["project-train-unity"] = {
                    "name": "project-train-unity",
                    "saved_at": "2026-12-19 13:00",
                    "enabled_count": 1,
                    "active_blender_skills": ["blender-director"],
                    "tools": {"serena": {"in_workspace": True, "enabled": True}},
                }
                presets["custom-override"] = {
                    "name": "custom-override",
                    "saved_at": "2026-12-19 13:05",
                    "enabled_count": 1,
                    "active_blender_skills": ["blender-director"],
                    "tools": {"caveman": {"in_workspace": True, "enabled": True}},
                }

                # Automatic match by project name
                pid1, ttl1, ctx1, spec1 = win.resolve_matching_profile_for_context(str(proj_dir), unity_open=True)
                self.assertEqual((pid1, ttl1, ctx1, spec1), ("custom:project-train-unity", "project-train-unity", "project-train-unity", True))

                # Explicit project -> profile binding overrides name match
                win.meta["project_profiles"] = {"project-train-unity": "custom:custom-override"}
                pid2, ttl2, _ctx2, spec2 = win.resolve_matching_profile_for_context(str(proj_dir), unity_open=True)
                self.assertEqual((pid2, ttl2, spec2), ("custom:custom-override", "custom-override", True))

                # Case A: Named active profile + auto_switch_profiles=True -> switches automatically
                win.meta["active_profile"] = "builtin:token_saver_only"
                win.meta["auto_switch_profiles"] = True
                win.last_detected_apps = {"unity": False, "blender": False, "trellis_server": False}
                win.host_ctrl.on_dcc_done(
                    {"unity": True, "blender": False, "trellis_server": False, "unity_project_path": str(proj_dir)}
                )
                self.assertEqual(win.meta["active_profile"], "custom:custom-override")

                # Case B: Unsaved ad-hoc Custom layout (`active_profile == ""` with enabled tool) -> protected, offers 1-click banner switch
                win.meta["active_profile"] = ""
                ser = next(t for t in win.tools if t.id == "serena")
                ser.in_workspace = True
                ser.installed = True
                ser.enabled = True
                win.last_detected_apps = {"unity": False, "blender": False, "trellis_server": False}
                win.host_ctrl.on_dcc_done(
                    {"unity": True, "blender": False, "trellis_server": False, "unity_project_path": str(proj_dir)}
                )
                self.assertEqual(win.meta["active_profile"], "")  # Unsaved layout preserved!
                self.assertIsNotNone(getattr(win, "_suggested_auto_profile", None))
                win.host_ctrl.handle_launch_host_app({"action": "apply_suggested_profile", "profile_id": "custom:custom-override"})
                self.assertEqual(win.meta["active_profile"], "custom:custom-override")

                # Deleting bound custom profile cleans project_profiles binding
                mp_dlg = ManageProfilesDialog(win)
                try:
                    with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                        for i in range(mp_dlg.list_w.count()):
                            it = mp_dlg.list_w.item(i)
                            if it.data(Qt.ItemDataRole.UserRole) == "custom-override":
                                mp_dlg.list_w.setCurrentRow(i)
                                break
                        mp_dlg._delete_selected()
                finally:
                    mp_dlg.close()
                self.assertNotIn("project-train-unity", win.get_project_profiles_map())

                # SettingsDialog initializes new v1.9.0 controls cleanly in both languages
                for lang_code in ("tr", "en"):
                    win.set_language(lang_code)
                    s_dlg = SettingsDialog(win)
                    try:
                        self.assertTrue(hasattr(s_dlg, "auto_switch_prof_cb"))
                        self.assertTrue(hasattr(s_dlg, "win_autostart_cb"))
                        self.assertTrue(hasattr(s_dlg, "btn_proj_bind_prof"))
                    finally:
                        s_dlg.close()
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_v191_full_strength_caveman_and_always_on_skill_rules(self) -> None:
        """Verify v1.9.1 full-strength Caveman modes + composable Always-On rules for enabled skill packs and rules."""
        from app.auto_heal import detect_background_heal_plans, execute_background_heal_plan
        from app.diagnostics import test_tool_connection_e2e, test_tool_for_client_e2e
        from app.duplicate_detector import scan_duplicate_configs_and_bloat
        from app.mcp_config import (
            AGY_ACTIVE_SKILLS_PLUGIN_DIR,
            AGY_CAVEMAN_PLUGIN_DIR,
            _build_caveman_rule_markdown,
            cleanup_removed_project_configs,
            skill_rule_tags,
            sync_blender_skills_on_disk,
            sync_caveman_on_disk,
            sync_custom_skill_tools_on_disk,
        )
        from app.plugins import uninstall_library_tool

        # 1. Full-strength Caveman rules across all 3 modes (Lite / Full / Ultra)
        lite_md = _build_caveman_rule_markdown(0)
        full_md = _build_caveman_rule_markdown(1)
        ultra_md = _build_caveman_rule_markdown(2)
        for md_txt in (lite_md, full_md, ultra_md):
            self.assertIn("ALWAYS ON — Turn 1", md_txt)
            self.assertIn("Scoped Auto-Clarity", md_txt)
            self.assertIn("Pre-Send Check", md_txt)
        self.assertIn("Lite (-35%)", lite_md)
        self.assertIn("max 20 words", full_md)
        self.assertIn("ultracave", ultra_md)
        self.assertIn("max 12–15 words", ultra_md)

        # 2. Composable Always-On rules for Caveman + Superpowers + Blender Skills + single-file custom rule
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            home = pathlib.Path(td) / "home"
            (home / ".gemini" / "config").mkdir(parents=True)
            (home / ".codex").mkdir(parents=True)
            (home / ".claude").mkdir(parents=True)
            (home / ".cursor").mkdir(parents=True)

            cdx_agents = home / ".codex" / "AGENTS.md"
            cdx_agents.write_text("# User Custom Codex Rule\nKeep tests deterministic.\n", encoding="utf-8")

            # Install Caveman (Ultra mode = 2)
            cav_dir = home / ".agents" / "skills" / "caveman"
            cav_dir.mkdir(parents=True)
            (cav_dir / "SKILL.md").write_text("---\nname: caveman\n---\n# Caveman\n", encoding="utf-8")

            # Install Superpowers (multi-skill pack with using-superpowers + tdd + disabled subskill)
            sp_dir = home / ".agents" / "skills" / "superpowers"
            for sub in ("using-superpowers", "test-driven-development", "brainstorming"):
                sd = sp_dir / "skills" / sub
                sd.mkdir(parents=True)
                (sd / "SKILL.md").write_text(f"---\nname: {sub}\ndescription: {sub}\n---\n# {sub}\n", encoding="utf-8")

            # Install single-file custom rule
            rule_dir = home / ".agents" / "skills" / "team_style_rule"
            rule_dir.mkdir(parents=True)
            (rule_dir / "SKILL.md").write_text(
                "---\nname: team-style-rule\ndescription: Strict SQL snake_case\n---\nAlways name SQL columns in snake_case.\n",
                encoding="utf-8",
            )

            # Install Blender Skills
            bs_dir = home / ".gemini" / "config" / "plugins" / "blender-skills" / "skills"
            for sk in ("blender-director", "hard-surface"):
                (bs_dir / sk).mkdir(parents=True)
                (bs_dir / sk / "SKILL.md").write_text(f"---\nname: {sk}\n---\n# {sk}\n", encoding="utf-8")

            cat = {t.id: t for t in build_default_catalog()}
            cav_tool = cat["caveman"]
            cav_tool.in_workspace = True
            cav_tool.installed = True
            cav_tool.enabled = True
            cav_tool.mode_index = 2
            cav_tool.clients = {"AGY": True, "CDX": True, "CLD": True, "CUR": True}

            sp_tool = cat["superpowers"]
            sp_tool.in_workspace = True
            sp_tool.installed = True
            sp_tool.enabled = True
            sp_tool.disabled_subskills = ["brainstorming"]
            sp_tool.clients = {"AGY": True, "CDX": True, "CLD": True, "CUR": True}

            bs_tool = cat["blender_skills"]
            bs_tool.in_workspace = True
            bs_tool.installed = True
            bs_tool.enabled = True
            bs_tool.clients = {"AGY": True, "CDX": True, "CLD": False, "CUR": True}

            custom_rule = ToolSpec(
                id="team_style_rule",
                name="Team Style Rule",
                category="coding_dev",
                kind="rule",
                version="v1.0.0",
                repo_url="https://github.com/example/team-style-rule",
                schema_tokens=150,
                summary="Team SQL rule",
                details="",
                when_to_use="",
                install_cmd="git clone https://github.com/example/team-style-rule",
                in_workspace=True,
                installed=True,
                enabled=True,
                clients={"AGY": True, "CDX": True, "CLD": False, "CUR": False},
            )

            sync_caveman_on_disk(cav_tool, runtime_active=True, home_dir=home)
            sync_blender_skills_on_disk(
                {"blender-director", "hard-surface"},
                True,
                clients=bs_tool.clients,
                runtime_active=True,
                home_dir=home,
            )
            sync_custom_skill_tools_on_disk([sp_tool, custom_rule], runtime_active=True, home_dir=home)

            agy_cav_md = home / ".gemini" / "config" / "plugins" / AGY_CAVEMAN_PLUGIN_DIR / "rules" / "AGENTS.md"
            agy_act_md = home / ".gemini" / "config" / "plugins" / AGY_ACTIVE_SKILLS_PLUGIN_DIR / "rules" / "AGENTS.md"
            self.assertTrue(agy_cav_md.is_file())
            self.assertIn("ultracave", agy_cav_md.read_text(encoding="utf-8"))
            self.assertTrue(agy_act_md.is_file())

            act_txt = agy_act_md.read_text(encoding="utf-8")
            for tid in ("blender_skills", "superpowers", "team_style_rule"):
                b_tag, e_tag = skill_rule_tags(tid)
                self.assertIn(b_tag, act_txt)
                self.assertIn(e_tag, act_txt)
            # Active skills included, disabled sub-skill excluded, single-file rule body embedded verbatim
            self.assertIn("`using-superpowers`", act_txt)
            self.assertIn("`test-driven-development`", act_txt)
            self.assertNotIn("`brainstorming`", act_txt)
            self.assertIn("`blender-director`", act_txt)
            self.assertIn("Always name SQL columns in snake_case.", act_txt)

            # Codex AGENTS.md preserves user rule + Caveman + all 3 skill blocks without clobbering
            cdx_txt = cdx_agents.read_text(encoding="utf-8")
            self.assertIn("Keep tests deterministic.", cdx_txt)
            self.assertIn(CAVEMAN_RULE_BEGIN_TAG, cdx_txt)
            for tid in ("blender_skills", "superpowers", "team_style_rule"):
                self.assertIn(skill_rule_tags(tid)[0], cdx_txt)

            # Cursor rules created ONLY for enabled CUR tools (caveman, superpowers, blender_skills; NOT team_style_rule)
            self.assertTrue((home / ".cursor" / "rules" / "aiconomy-caveman.mdc").is_file())
            self.assertTrue((home / ".cursor" / "rules" / "aiconomy-skill-superpowers.mdc").is_file())
            self.assertTrue((home / ".cursor" / "rules" / "aiconomy-skill-blender_skills.mdc").is_file())
            self.assertFalse((home / ".cursor" / "rules" / "aiconomy-skill-team_style_rule.mdc").exists())

            # Duplicate detector must treat `aiconomy-active-skills` as AIconomy-managed (0 false positives)
            dup_rep = scan_duplicate_configs_and_bloat(
                [cav_tool, sp_tool, bs_tool, custom_rule], lang="tr", home_dir=home
            )
            self.assertFalse(any(AGY_ACTIVE_SKILLS_PLUGIN_DIR in i.native_plugin_id for i in dup_rep.issues))

            # Per-client E2E diagnostics pass across AGY + CDX (including 2x-AGY deduped Blender Skills!)
            vault = WindowsDpapiVault(pathlib.Path(td) / "v.json")
            for t_chk, sk_n in ((sp_tool, 0), (custom_rule, 0), (bs_tool, 2)):
                for c_code in ("AGY", "CDX"):
                    ok_c, _, msg_c, _, badge_c = test_tool_for_client_e2e(
                        t_chk, c_code, vault, {}, active_skills_count=sk_n, runtime_active=True, lang="tr", home_dir=home
                    )
                    self.assertTrue(ok_c, f"{t_chk.id}/{c_code}: {msg_c}")
                    self.assertEqual(badge_c, "pass")

            # Deleting AGY Always-On skill rule triggers diagnostics failure + background Auto-Heal plan -> heals cleanly
            agy_act_md.unlink()
            self.assertFalse(test_tool_connection_e2e(sp_tool, vault, {}, lang="tr", home_dir=home)[0])
            plans = detect_background_heal_plans(
                [sp_tool],
                {},
                [(sp_tool.id, True, "ok", "OK", 1, "", "")],
                runtime_running=True,
                lang="tr",
                home_dir=home,
            )
            self.assertEqual(len(plans), 1)
            self.assertEqual(plans[0].action_id, "sync_skills_mirror")
            with mock.patch("pathlib.Path.home", return_value=home):
                h_ok, _, _ = execute_background_heal_plan(
                    plans[0], [sp_tool], set(), {}, vault, lang="tr", runtime_active=True
                )
            self.assertTrue(h_ok)
            self.assertTrue(test_tool_connection_e2e(sp_tool, vault, {}, lang="tr", home_dir=home)[0])

            # Project-scoped switch + cleanup_removed_project_configs + full stop cleanup
            proj_dir = pathlib.Path(td) / "ProjAlpha"
            proj_dir.mkdir()
            pmap = {"ProjAlpha": str(proj_dir)}
            custom_rule.project_scope = "ProjAlpha"
            sync_custom_skill_tools_on_disk([custom_rule], runtime_active=True, projects_map=pmap, home_dir=home)
            self.assertNotIn(skill_rule_tags("team_style_rule")[0], agy_act_md.read_text(encoding="utf-8"))
            self.assertTrue(
                (proj_dir / ".agents" / "plugins" / AGY_ACTIVE_SKILLS_PLUGIN_DIR / "rules" / "AGENTS.md").is_file()
            )
            cleanup_removed_project_configs(proj_dir, [custom_rule], lang="tr")
            self.assertFalse((proj_dir / ".agents" / "plugins" / AGY_ACTIVE_SKILLS_PLUGIN_DIR).exists())
            self.assertFalse((proj_dir / "AGENTS.md").exists())

            # Stopping all tools removes all skill blocks and deletes `aiconomy-active-skills` bundle cleanly
            sync_blender_skills_on_disk(
                {"blender-director", "hard-surface"},
                True,
                clients=bs_tool.clients,
                runtime_active=False,
                home_dir=home,
            )
            sync_custom_skill_tools_on_disk(
                [sp_tool, custom_rule], runtime_active=False, projects_map=pmap, home_dir=home
            )
            self.assertFalse((home / ".gemini" / "config" / "plugins" / AGY_ACTIVE_SKILLS_PLUGIN_DIR).exists())
            self.assertFalse((home / ".cursor" / "rules" / "aiconomy-skill-superpowers.mdc").exists())
            self.assertIn("Keep tests deterministic.", cdx_agents.read_text(encoding="utf-8"))
            for tid in ("blender_skills", "superpowers", "team_style_rule"):
                self.assertNotIn(skill_rule_tags(tid)[0], cdx_agents.read_text(encoding="utf-8"))

            # Uninstalling a skill pack also wipes any leftover Always-On rule block
            sync_custom_skill_tools_on_disk([sp_tool], runtime_active=True, home_dir=home)
            self.assertTrue(agy_act_md.is_file())
            with mock.patch("pathlib.Path.home", return_value=home):
                ok_un, _, _ = uninstall_library_tool(sp_tool, lang="tr")
            self.assertTrue(ok_un)
            self.assertFalse((home / ".gemini" / "config" / "plugins" / AGY_ACTIVE_SKILLS_PLUGIN_DIR).exists())

    def test_host_profile_suggestion_banner_dismiss_autoclear_and_prefix(self) -> None:
        from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QPushButton
        from app.ui.controllers.host_controller import HostController

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)

        class _FakeWin:
            def __init__(self) -> None:
                self.lang = "tr"
                self.meta: dict[str, Any] = {
                    "theme": "dark",
                    "auto_detect_apps": True,
                    "auto_switch_profiles": False,
                    "active_profile": "",
                }
                self._env_snapshot = None
                self.runtime_started = False
                self._latest_live_map: dict[str, str] = {}
                self.projects_map: dict[str, str] = {}
                self.last_detected_apps: dict[str, Any] = {"unity": False, "blender": False, "unity_project_path": ""}
                self._dcc_busy = False
                self._suggested_auto_profile = None
                self._dismissed_profile_suggestions: set[tuple[str, str]] = set()
                self.host_dep_banner = QFrame()
                self.host_dep_lbl = QLabel("")
                self.host_dep_btns_lay = QHBoxLayout()
                self.host_dep_banner.setLayout(self.host_dep_btns_lay)
                self.status_msgs: list[str] = []

            def workspace_tools(self) -> list[Any]:
                return []

            def resolve_matching_profile_for_context(self, proj_path: str, *, unity_open: bool, blender_open: bool):
                if unity_open:
                    return ("proj_train", "project-train-unity", "project-train-unity", True)
                return ("", "", "", False)

            def set_status(self, msg: str) -> None:
                self.status_msgs.append(msg)

            def update_vram_visibility(self) -> None:
                pass

        win = _FakeWin()
        ctrl = HostController(win)  # type: ignore[arg-type]
        ctrl.update_vram_visibility = lambda: None  # type: ignore[method-assign]

        # 1. Unity opens -> suggestion banner appears WITHOUT "Bağımlı program kapalı:" prefix and WITH a Dismiss button
        ctrl.on_dcc_done({"unity": True, "blender": False, "unity_project_path": r"C:\Dev\project-train-unity"})
        self.assertIsNotNone(win._suggested_auto_profile)
        self.assertEqual(win._suggested_auto_profile["source_app"], "unity")
        self.assertFalse(win.host_dep_banner.isHidden())
        self.assertNotIn("Bağımlı program kapalı", win.host_dep_lbl.text())
        self.assertIn("project-train-unity", win.host_dep_lbl.text())
        btn_texts = [
            win.host_dep_btns_lay.itemAt(i).widget().text()
            for i in range(win.host_dep_btns_lay.count())
            if isinstance(win.host_dep_btns_lay.itemAt(i).widget(), QPushButton)
        ]
        self.assertIn("Kapat", btn_texts)
        self.assertTrue(any("Profiline Geç" in txt for txt in btn_texts))

        # 2. Clicking Dismiss hides banner and suppresses re-showing while Unity stays open
        ctrl.dismiss_suggested_profile()
        self.assertIsNone(win._suggested_auto_profile)
        self.assertTrue(win.host_dep_banner.isHidden())
        ctrl.on_dcc_done({"unity": True, "blender": False, "unity_project_path": r"C:\Dev\project-train-unity"})
        self.assertIsNone(win._suggested_auto_profile)

        # 3. Unity closes and reopens -> suggestion shows again; then 3s live scan sees Unity closed (even with Blender open) -> clears
        ctrl.on_dcc_done({"unity": False, "blender": False, "unity_project_path": ""})
        ctrl.on_dcc_done({"unity": True, "blender": False, "unity_project_path": r"C:\Dev\project-train-unity"})
        self.assertIsNotNone(win._suggested_auto_profile)
        cleared = ctrl.reconcile_suggested_profile_with_live_map({"unity_open": "0", "blender_open": "1"})
        self.assertTrue(cleared)
        self.assertIsNone(win._suggested_auto_profile)
        ctrl.refresh_host_dep_banner()
        self.assertTrue(win.host_dep_banner.isHidden())

        # 4. Disabling auto_detect_apps clears any pending suggestion immediately on refresh
        win._suggested_auto_profile = {
            "profile_id": "proj_train",
            "profile_title": "project-train-unity",
            "context": "project-train-unity",
            "source_app": "unity",
        }
        win.meta["auto_detect_apps"] = False
        ctrl.refresh_host_dep_banner()
        self.assertIsNone(win._suggested_auto_profile)
        self.assertTrue(win.host_dep_banner.isHidden())

        win.host_dep_banner.close()
        win.host_dep_banner.deleteLater()
        win.host_dep_lbl.deleteLater()
        app.processEvents()

    def test_remote_oauth_mcp_endpoints_and_url_extraction(self) -> None:
        from app.oauth import OAUTH_TOOL_SPECS, _extract_oauth_auth_url

        for tid in ("cloudflare_mcp", "linear_mcp", "atlassian_mcp", "netlify_mcp"):
            spec = OAUTH_TOOL_SPECS[tid]
            self.assertTrue(spec.remote_mcp_url.endswith("/mcp"), f"{tid}: {spec.remote_mcp_url}")

        remote = "https://observability.mcp.cloudflare.com/mcp"
        self.assertEqual(
            _extract_oauth_auth_url(f"Connecting to remote server: {remote}", remote, expect_url_next=False),
            "",
        )
        auth_u = "https://dash.cloudflare.com/oauth2/auth?client_id=abc&response_type=code"
        self.assertEqual(
            _extract_oauth_auth_url(auth_u, remote, expect_url_next=True),
            auth_u,
        )

    def test_library_search_ranking_and_oauth_cli_runtimes(self) -> None:
        from app.catalog import build_default_catalog
        from app.environment import (
            BlenderReadiness,
            EnvironmentSnapshot,
            RuntimeReadiness,
            UnityReadiness,
            WINGET_IDS,
            active_oauth_cli_runtimes,
            required_runtimes_for_tools,
        )
        from app.ui.tabs.plugins_tab import _plugin_search_rank

        by_id = {t.id: t for t in build_default_catalog()}
        gh_mcp = by_id["github_mcp"]
        gh_act = by_id["gh_actions_mcp"]
        cf_sk = by_id["cloudflare_skills"]
        ear_sk = by_id["earshot_skills"]

        # Searching "github" must rank GitHub tools at tier 0 and ignore unrelated https://github.com/ clone URLs
        self.assertEqual(_plugin_search_rank(gh_mcp, "github", "tr"), 0)
        self.assertEqual(_plugin_search_rank(gh_act, "github", "tr"), 0)
        self.assertIsNone(_plugin_search_rank(cf_sk, "github", "tr"))
        self.assertIsNone(_plugin_search_rank(ear_sk, "github", "tr"))

        # GitHub MCP always surfaces 'gh' in Setup Wizard runtimes, but only counts as missing when OAuth mode is active
        self.assertEqual(WINGET_IDS.get("gh"), "GitHub.cli")
        req_gh = required_runtimes_for_tools([gh_mcp])
        self.assertIn("gh", req_gh)
        gh_mcp.auth_mode = "key"
        self.assertEqual(active_oauth_cli_runtimes([gh_mcp]), set())
        gh_mcp.auth_mode = "oauth"
        self.assertEqual(active_oauth_cli_runtimes([gh_mcp]), {"gh"})

        snap = EnvironmentSnapshot(
            clients=(),
            runtimes=(
                RuntimeReadiness("node", "Node.js", True, "node.exe", "v20", "", ""),
                RuntimeReadiness("gh", "GitHub CLI (gh)", False, "", "", "", "GitHub.cli"),
            ),
            unity=UnityReadiness(False, "", False, "", False, "", False, False, False, False),
            blender=BlenderReadiness(False, "", "", False, (), False),
            winget_available=True,
        )
        cnt_key = snap.missing_summary_count({"github_mcp"}, required_runtimes={"node", "gh"}, oauth_cli_runtimes=set())
        cnt_oauth = snap.missing_summary_count({"github_mcp"}, required_runtimes={"node", "gh"}, oauth_cli_runtimes={"gh"})
        self.assertEqual(cnt_oauth, cnt_key + 1)

    def test_ai_editable_full_skills_json_export_and_import_roundtrip(self) -> None:
        from app.catalog import BLENDER_SKILLS_94, build_default_catalog
        from app.storage import StateStore, WindowsDpapiVault

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            # Seed a custom skill pack (superpowers) with 3 skills on disk
            sp_root = home / ".agents" / "skills_disabled" / "superpowers" / "skills"
            for sk in ("brainstorming", "systematic-debugging", "writing-plans"):
                d = sp_root / sk
                d.mkdir(parents=True, exist_ok=True)
                (d / "SKILL.md").write_text(f"---\nname: {sk}\ndescription: {sk}\n---\n# {sk}\n", encoding="utf-8")
            # Seed an extra 95th Blender skill on disk under skills_disabled
            extra_bs = home / ".gemini" / "config" / "plugins" / "blender-skills" / "skills_disabled" / "extra-custom-skill"
            extra_bs.mkdir(parents=True, exist_ok=True)
            (extra_bs / "SKILL.md").write_text("---\nname: extra-custom-skill\n---\n", encoding="utf-8")

            vault = WindowsDpapiVault(root / "v.json")
            store = StateStore(root / "state.json", vault=vault)
            tools = build_default_catalog()
            default_ids = {t.id for t in tools}
            by_id = {t.id: t for t in tools}
            by_id["superpowers"].in_workspace = True
            by_id["superpowers"].installed = True
            by_id["superpowers"].enabled = True
            by_id["superpowers"].disabled_subskills = ["writing-plans"]
            by_id["context7"].in_workspace = False
            by_id["context7"].installed = True
            by_id["context7"].enabled = False

            active_bs = {"blender-director", "hard-surface"}
            exported = store.serialize(
                tools, active_bs, {"theme": "dark"}, default_ids, for_export=True, home_dir=home
            )

            # 1. Export must include AI edit guide, ALL Blender skills (active + disabled + on-disk), modes, and subskills
            self.assertIn("_ai_edit_guide", exported)
            self.assertNotIn("active_blender_skills", exported)
            bs_map = exported["blender_skills"]
            self.assertGreaterEqual(len(bs_map), len(BLENDER_SKILLS_94) + 1)
            self.assertTrue(bs_map["blender-director"])
            self.assertTrue(bs_map["hard-surface"])
            self.assertFalse(bs_map["animation"])
            self.assertFalse(bs_map["extra-custom-skill"])

            sp_exp = exported["tools"]["superpowers"]
            self.assertEqual(
                sp_exp["subskills"],
                {"brainstorming": True, "systematic-debugging": True, "writing-plans": False},
            )
            self.assertNotIn("disabled_subskills", sp_exp)
            self.assertIn("available_modes", exported["tools"]["caveman"])
            self.assertIn("summary", exported["tools"]["context7"])

            # 2. Simulate an AI editing the exported JSON (flip Blender skills, flip subskills, enable installed tool)
            exported["blender_skills"]["blender-director"] = False
            exported["blender_skills"]["animation"] = True
            exported["blender_skills"]["extra-custom-skill"] = True
            exported["tools"]["superpowers"]["subskills"]["writing-plans"] = True
            exported["tools"]["superpowers"]["subskills"]["brainstorming"] = False
            exported["tools"]["context7"]["enabled"] = True  # installed=True, in_workspace=False -> auto-promotes

            store.state_file.write_text(json.dumps(exported, ensure_ascii=False, indent=2), encoding="utf-8")
            fresh_tools = build_default_catalog()
            loaded_bs, _meta = store.load_into(fresh_tools, vault=vault, home_dir=home)
            fresh_by_id = {t.id: t for t in fresh_tools}

            self.assertEqual(loaded_bs, {"hard-surface", "animation", "extra-custom-skill"})
            self.assertEqual(fresh_by_id["superpowers"].disabled_subskills, ["brainstorming"])
            self.assertTrue(fresh_by_id["context7"].in_workspace)
            self.assertTrue(fresh_by_id["context7"].enabled)

    def test_companion_apps_setup_wizard_detection_and_missing_count(self) -> None:
        from app.environment import (
            BlenderReadiness,
            CompanionAppReadiness,
            EnvironmentSnapshot,
            OFFICIAL_URLS,
            UnityReadiness,
            WINGET_IDS,
            detect_companion_app_exe,
            inspect_companion_apps,
        )

        for cid in ("godot", "blockbench", "unreal", "docker", "obsidian", "ffmpeg", "figma"):
            self.assertTrue(OFFICIAL_URLS.get(cid, "").startswith("https://"), f"Missing URL: {cid}")
            self.assertTrue(bool(WINGET_IDS.get(cid)), f"Missing winget ID: {cid}")

        with tempfile.TemporaryDirectory() as td:
            fake_home = pathlib.Path(td)
            bb_exe = fake_home / "AppData" / "Local" / "Programs" / "Blockbench" / "Blockbench.exe"
            bb_exe.parent.mkdir(parents=True, exist_ok=True)
            bb_exe.write_bytes(b"MZ")
            with mock.patch("app.environment.resolve_executable_no_cwd", return_value=""):
                self.assertEqual(detect_companion_app_exe("blockbench", home_dir=fake_home), str(bb_exe))
                comps = inspect_companion_apps(home_dir=fake_home)
                by_cid = {c.id: c for c in comps}
                self.assertTrue(by_cid["blockbench"].installed)
                self.assertIn("godot_mcp", by_cid["godot"].tool_ids)

        snap = EnvironmentSnapshot(
            clients=(),
            runtimes=(),
            unity=UnityReadiness(False, "", False, "", False, "", False, False, False, False),
            blender=BlenderReadiness(False, "", "", False, (), False),
            winget_available=True,
            companion_apps=(
                CompanionAppReadiness("godot", "Godot Engine", ("godot_mcp",), False, "", OFFICIAL_URLS["godot"], WINGET_IDS["godot"], True),
                CompanionAppReadiness("blockbench", "Blockbench", ("blockbench_mcp",), True, "C:/Blockbench.exe", OFFICIAL_URLS["blockbench"], WINGET_IDS["blockbench"], True),
            ),
        )
        base_cnt = snap.missing_summary_count(set(), required_runtimes=set())
        godot_cnt = snap.missing_summary_count({"godot_mcp"}, required_runtimes=set())
        bb_cnt = snap.missing_summary_count({"blockbench_mcp"}, required_runtimes=set())
        self.assertEqual(godot_cnt, base_cnt + 1)
        self.assertEqual(bb_cnt, base_cnt)

    def test_companion_live_host_health_and_banners_across_engines(self) -> None:
        from app.catalog import build_default_catalog
        from app.host_apps import get_missing_host_dependencies
        from app.processes import probe_tool_health

        by_id = {t.id: t for t in build_default_catalog()}
        bb = by_id["blockbench_mcp"]
        gd = by_id["godot_mcp"]
        dk = by_id["docker_mcp"]
        for t in (bb, gd, dk):
            t.in_workspace = True
            t.installed = True
            t.enabled = True

        with (
            mock.patch("app.processes.resolve_executable_no_cwd", return_value="C:/bin/tool.exe"),
            mock.patch("app.host_apps.resolve_executable_no_cwd", return_value="C:/bin/tool.exe"),
            mock.patch("app.diagnostics.inspect_stdio_package_integrity", return_value=(True, "")),
        ):
            # 1. None installed -> warn + install_companion banners
            with mock.patch("app.environment.detect_companion_app_exe", return_value=""):
                ok_bb, st_bb, lbl_bb, *_ = probe_tool_health(bb, 0, {}, {}, lang="tr", runtime_active=True)
                ok_gd, st_gd, lbl_gd, *_ = probe_tool_health(gd, 0, {}, {}, lang="tr", runtime_active=True)
                self.assertFalse(ok_bb)
                self.assertEqual(st_bb, "warn")
                self.assertIn("Blockbench", lbl_bb)
                self.assertFalse(ok_gd)
                self.assertEqual(st_gd, "warn")
                self.assertIn("Godot", lbl_gd)
                deps = get_missing_host_dependencies([bb, gd, dk], {}, {}, lang="tr")
                dep_actions = {(d["host"], d["action"]) for d in deps}
                self.assertIn(("blockbench", "install_companion"), dep_actions)
                self.assertIn(("godot", "install_companion"), dep_actions)
                self.assertIn(("docker", "install_companion"), dep_actions)

            # 2. Installed but closed -> Blockbench & Docker show 'closed' + launch banner; Godot is OK (no false nag!)
            with mock.patch("app.environment.detect_companion_app_exe", return_value="C:/Apps/app.exe"):
                ok_bb2, st_bb2, lbl_bb2, *_ = probe_tool_health(bb, 0, {}, {}, lang="tr", runtime_active=True)
                ok_gd2, st_gd2, _lbl_gd2, *_ = probe_tool_health(gd, 0, {}, {}, lang="tr", runtime_active=True)
                self.assertFalse(ok_bb2)
                self.assertEqual(st_bb2, "idle")
                self.assertIn("kapalı", lbl_bb2)
                self.assertTrue(ok_gd2)
                self.assertEqual(st_gd2, "ok")
                deps2 = get_missing_host_dependencies([bb, gd, dk], {}, {}, lang="tr")
                dep_actions2 = {(d["host"], d["action"]) for d in deps2}
                self.assertIn(("blockbench", "launch"), dep_actions2)
                self.assertIn(("docker", "launch"), dep_actions2)
                self.assertNotIn(("godot", "launch"), dep_actions2)

                # 3. Blockbench & Docker running -> OK and zero missing banners
                live_ok = {"blockbench_open": "1", "docker_open": "1"}
                ok_bb3, st_bb3, *_ = probe_tool_health(bb, 0, {}, live_ok, lang="tr", runtime_active=True)
                self.assertTrue(ok_bb3)
                self.assertEqual(st_bb3, "ok")
                self.assertEqual(get_missing_host_dependencies([bb, gd, dk], live_ok, {}, lang="tr"), [])

    def test_import_missing_tools_disk_audit_prompt_and_plugins_install_btn(self) -> None:
        from PySide6.QtWidgets import QApplication, QLabel, QPushButton
        from app.ui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            data_dir = root / "data"
            home = root / "home"
            home.mkdir(parents=True, exist_ok=True)
            data_dir.mkdir(parents=True, exist_ok=True)

            # Seed an imported JSON where AI flipped enabled=True on uninstalled library skill packs
            import_doc = {
                "meta": {"lang": "tr", "theme": "dark"},
                "tools": {
                    "android_cli_skills": {
                        "name": "Android CLI (Official Skill)",
                        "in_workspace": True,
                        "installed": True,
                        "enabled": True,
                        "clients": {"AGY": True},
                    },
                    "cloudflare_skills": {
                        "name": "Cloudflare Official Skills",
                        "in_workspace": False,
                        "installed": False,
                        "enabled": True,
                        "clients": {"AGY": True},
                    },
                },
            }
            imp_path = root / "ai_edited.json"
            imp_path.write_text(json.dumps(import_doc, ensure_ascii=False, indent=2), encoding="utf-8")

            win = MainWindow(data_dir=data_dir, sync_live_environment=False)
            try:
                # 1. Import reconciles against empty fake home -> BOTH packs detected as NOT installed on disk
                missing = win.import_from_file(imp_path, home_dir=home)
                missing_ids = {t.id for t in missing}
                self.assertIn("android_cli_skills", missing_ids)
                self.assertIn("cloudflare_skills", missing_ids)

                by_id = {t.id: t for t in win.tools}
                acli = by_id["android_cli_skills"]
                cf = by_id["cloudflare_skills"]
                self.assertTrue(acli.in_workspace)
                self.assertFalse(acli.installed)
                self.assertTrue(acli.enabled)
                # AI flipping only enabled=True must promote in_workspace=True so it appears in missing list
                self.assertTrue(cf.in_workspace)
                self.assertFalse(cf.installed)
                self.assertTrue(cf.enabled)

                # 2. Plugins tab card for uninstalled workspace tool MUST show 'İndir ve Kur', NEVER fake 'Kurulu'
                win.tabs.setCurrentIndex(1)
                win._refresh_plugins_tab(force_cards=True)
                app.processEvents()
                card_entry = win._plugin_card_cache.get("android_cli_skills")
                self.assertIsNotNone(card_entry)
                card_w = card_entry[1]
                btn_txts = [b.text() for b in card_w.findChildren(QPushButton)]
                lbl_txts = [l.text() for l in card_w.findChildren(QLabel)]
                self.assertTrue(any("İndir" in txt or "Kur" in txt for txt in btn_txts), f"Buttons: {btn_txts}")
                self.assertNotIn("Kurulu", lbl_txts)

                # 3. Clicking 'No' on prompt leaves tools uninstalled; clicking 'Yes' installs & keeps enabled=True
                from PySide6.QtWidgets import QMessageBox

                class _DeclineBox:
                    Icon = QMessageBox.Icon
                    ButtonRole = QMessageBox.ButtonRole

                    def __init__(self, *_a: Any, **_k: Any) -> None:
                        self._btns: list[str] = []

                    def setIcon(self, *_a: Any) -> None:
                        pass

                    def setWindowTitle(self, *_a: Any) -> None:
                        pass

                    def setText(self, *_a: Any) -> None:
                        pass

                    def addButton(self, txt: str, *_a: Any) -> str:
                        self._btns.append(txt)
                        return txt

                    def setDefaultButton(self, *_a: Any) -> None:
                        pass

                    def exec(self) -> int:
                        return 0

                    def clickedButton(self) -> str:
                        return self._btns[-1]

                with mock.patch("app.ui.mixins.tray_updater_mixin.QMessageBox", _DeclineBox):
                    accepted = win._prompt_install_missing_imported_tools(missing)
                self.assertFalse(accepted)
                self.assertFalse(acli.installed)

                class _AcceptBox(_DeclineBox):
                    def clickedButton(self) -> str:
                        return self._btns[0]

                with mock.patch("app.ui.mixins.tray_updater_mixin.QMessageBox", _AcceptBox):
                    accepted2 = win._prompt_install_missing_imported_tools(missing)
                self.assertTrue(accepted2)
                self.assertTrue(acli.installed)
                self.assertTrue(acli.enabled)
                self.assertTrue(cf.installed)
                self.assertTrue(cf.enabled)
            finally:
                win.close()
                win.deleteLater()
                app.processEvents()

    def test_trellis_fresh_install_scripts_always_on_rule_and_autostart(self) -> None:
        """Fresh TRELLIS install writes safe PowerShell/Python helpers, repairs legacy start.ps1, writes Always-On agent rules, and auto-starts/restarts trellis-server.exe."""
        import hashlib
        import io
        import zipfile
        from app.mcp_config import (
            AGY_ACTIVE_SKILLS_PLUGIN_DIR,
            skill_rule_tags,
            sync_custom_skill_tools_on_disk,
        )
        from app.processes import enforce_tool_runtime_state
        from app.trellis_installer import (
            TrellisDownloadItem,
            install_trellis_local,
            repair_legacy_trellis_start_script,
        )

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            dest = base / "TrellisFresh"
            home = base / "home"
            (home / ".gemini" / "config").mkdir(parents=True)
            (home / ".codex").mkdir(parents=True)
            (home / ".claude").mkdir(parents=True)
            (home / ".cursor").mkdir(parents=True)

            # 1. Fresh install generates start.ps1 (-UseBasicParsing), stop.ps1, and generate.py (no stop.ps1 call)
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("trellis-server.exe", b"MZ_TRELLIS_SERVER")
                zf.writestr("trellis-cli.exe", b"MZ_TRELLIS_CLI")
            zip_bytes = zbuf.getvalue()
            zip_sha = hashlib.sha256(zip_bytes).hexdigest()
            gguf_bytes = b"GGUF_FAKE_WEIGHTS_123456"
            gguf_sha = hashlib.sha256(gguf_bytes).hexdigest()

            plan_items = [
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
                    url="https://huggingface.co/ilintar/trellis2-gguf/resolve/main/q8/birefnet.gguf",
                    dest_path=dest / "models" / "birefnet.gguf",
                    expected_bytes=len(gguf_bytes),
                    expected_sha256=gguf_sha,
                    is_runtime_zip=False,
                ),
            ]

            class _FakeResp:
                def __init__(self, payload: bytes) -> None:
                    self._bio = io.BytesIO(payload)
                    self.status = 200

                def read(self, n: int = -1) -> bytes:
                    return self._bio.read(n)

                def __enter__(self) -> "_FakeResp":
                    return self

                def __exit__(self, *_a: Any) -> bool:
                    return False

            class _FakeOpener:
                def open(self, req: Any, timeout: float = 60) -> _FakeResp:
                    u = req.full_url if hasattr(req, "full_url") else str(req)
                    return _FakeResp(zip_bytes if u.endswith(".zip") else gguf_bytes)

            with mock.patch("app.trellis_installer.resolve_trellis_download_plan", return_value=("v0.8.1", plan_items)), \
                 mock.patch("urllib.request.build_opener", return_value=_FakeOpener()):
                ok_i, _ver, _msg = install_trellis_local("q8", "cuda", dest, lang="tr")
            self.assertTrue(ok_i)

            start_ps1 = dest / "start.ps1"
            stop_ps1 = dest / "stop.ps1"
            gen_py = dest / "generate.py"
            self.assertTrue(start_ps1.is_file())
            self.assertTrue(stop_ps1.is_file())
            self.assertTrue(gen_py.is_file())

            start_txt = start_ps1.read_text(encoding="utf-8")
            self.assertIn("-UseBasicParsing", start_txt)
            self.assertNotRegex(start_txt, r"Invoke-WebRequest(?![^\r\n]*-UseBasicParsing)")
            gen_txt = gen_py.read_text(encoding="utf-8")
            self.assertIn("/generate", gen_txt)
            self.assertNotIn("stop.ps1", gen_txt)

            # 2. Legacy broken start.ps1 (missing -UseBasicParsing) is auto-repaired idempotently
            legacy_dir = base / "LegacyTrellis"
            (legacy_dir / "runtime").mkdir(parents=True)
            (legacy_dir / "runtime" / "trellis-server.exe").write_bytes(b"MZ")
            legacy_ps1 = legacy_dir / "start.ps1"
            legacy_ps1.write_text(
                "$ErrorActionPreference = 'Stop'\n"
                "try { if ((Invoke-WebRequest -Uri 'http://127.0.0.1:8790/health' -TimeoutSec 2).Content.Trim() -eq 'ok') { exit 0 } } catch {}\n"
                "try { if ((Invoke-WebRequest -Uri 'http://127.0.0.1:8790/health' -TimeoutSec 2).Content.Trim() -eq 'ok') { exit 0 } } catch {}\n",
                encoding="utf-8",
            )
            self.assertTrue(repair_legacy_trellis_start_script(legacy_dir))
            repaired_txt = legacy_ps1.read_text(encoding="utf-8")
            self.assertEqual(repaired_txt.count("-UseBasicParsing"), 2)
            self.assertNotRegex(repaired_txt, r"Invoke-WebRequest(?![^\r\n]*-UseBasicParsing)")
            # Second call is a no-op (idempotent)
            self.assertFalse(repair_legacy_trellis_start_script(legacy_dir))

            # 3. Always-On TRELLIS rule syncs to enabled clients only, includes port/res/API/warnings, and cleans up on pause/disable
            tr_tool = next(t for t in build_default_catalog() if t.id == "trellis")
            tr_tool.in_workspace = True
            tr_tool.installed = True
            tr_tool.enabled = True
            tr_tool.param_value = str(dest)
            tr_tool.port = 8795
            tr_tool.mode_index = 1  # 1024px
            tr_tool.clients = {"AGY": True, "CDX": True, "CLD": False, "CUR": True}

            sync_custom_skill_tools_on_disk([tr_tool], runtime_active=True, home_dir=home)
            begin_tag, _end_tag = skill_rule_tags("trellis")
            agy_md = home / ".gemini" / "config" / "plugins" / AGY_ACTIVE_SKILLS_PLUGIN_DIR / "rules" / "AGENTS.md"
            cdx_md = home / ".codex" / "AGENTS.md"
            cld_md = home / ".claude" / "CLAUDE.md"
            cur_mdc = home / ".cursor" / "rules" / "aiconomy-skill-trellis.mdc"

            self.assertTrue(agy_md.is_file())
            agy_txt = agy_md.read_text(encoding="utf-8")
            self.assertIn(begin_tag, agy_txt)
            self.assertIn("http://127.0.0.1:8795", agy_txt)
            self.assertIn("1024", agy_txt)
            self.assertIn(str(dest), agy_txt)
            self.assertIn("/generate", agy_txt)
            self.assertIn("-UseBasicParsing", agy_txt)
            self.assertIn("stop.ps1", agy_txt)
            self.assertTrue(cdx_md.is_file() and begin_tag in cdx_md.read_text(encoding="utf-8"))
            self.assertFalse(cld_md.is_file())
            self.assertTrue(cur_mdc.is_file() and begin_tag in cur_mdc.read_text(encoding="utf-8"))

            # Stopping runtime removes TRELLIS rule cleanly across all clients
            sync_custom_skill_tools_on_disk([tr_tool], runtime_active=False, home_dir=home)
            self.assertFalse((home / ".gemini" / "config" / "plugins" / AGY_ACTIVE_SKILLS_PLUGIN_DIR).exists())
            self.assertFalse(cur_mdc.exists())
            if cdx_md.is_file():
                self.assertNotIn(begin_tag, cdx_md.read_text(encoding="utf-8"))

            # 4. enforce_tool_runtime_state auto-starts TRELLIS when enabled+allow_start, restarts on restart_if_running, stops on disabled
            with mock.patch("app.processes.find_port_owner", return_value=(0, "")), \
                 mock.patch("app.host_apps.subprocess.Popen") as m_popen:
                note = enforce_tool_runtime_state(
                    tr_tool, {}, allow_stop=False, allow_start=True, lang="tr"
                )
            self.assertIn("8795", note)
            m_popen.assert_called_once()
            cmd_used = m_popen.call_args.args[0]
            self.assertIn("--port", cmd_used)
            self.assertIn("8795", cmd_used)
            self.assertIn("--res", cmd_used)
            self.assertIn("1024", cmd_used)

            # Restart kills old instance then starts with new resolution
            tr_tool.mode_index = 0  # 512px
            with mock.patch("app.processes.free_trellis_vram", return_value=(True, "stopped PID 1")) as m_free, \
                 mock.patch("app.processes._wait_for_port_release"), \
                 mock.patch("app.processes.find_port_owner", return_value=(0, "")), \
                 mock.patch("app.host_apps.subprocess.Popen") as m_popen_r:
                note_r = enforce_tool_runtime_state(
                    tr_tool, {}, allow_stop=True, allow_start=True, restart_if_running=True, lang="en"
                )
            m_free.assert_called_once()
            m_popen_r.assert_called_once()
            self.assertIn("512", m_popen_r.call_args.args[0])
            self.assertIn("8795", note_r)

    def test_blockbench_mcp_vault_token_plugin_path_and_instant_jsonrpc_error(self) -> None:
        """Blockbench MCP requires BBMCP_TOKEN in catalog, locates bundled blockbench_mcp.js, and stdio handshake fails fast on JSON-RPC error instead of 30s timeout."""
        import sys
        import time
        from app.catalog import localized_tool_text
        from app.diagnostics import _run_stdio_handshake
        from app.environment import find_blockbench_mcp_plugin_js
        from app.library_catalog import load_catalog_document

        # 1. Catalog entry enforces BBMCP_TOKEN with gear & EN/TR descriptions and valid SHA-256
        doc = load_catalog_document(force_reload=True)
        self.assertGreaterEqual(int(doc.get("catalog_revision", 0)), 168)
        by_id = {t.id: t for t in build_default_catalog()}
        bb = by_id["blockbench_mcp"]
        self.assertEqual(bb.vault_key_name, "BBMCP_TOKEN")
        self.assertTrue(bb.vault_key_required)
        self.assertTrue(bb.has_gear)
        self.assertIn("blockbench_mcp.js", localized_tool_text(bb, "vault_key_desc", "en"))
        self.assertIn("blockbench_mcp.js", localized_tool_text(bb, "vault_key_desc", "tr"))

        # 2. find_blockbench_mcp_plugin_js discovers global npm and _npx cached plugin files
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            fake_home = base / "home"
            fake_appdata = base / "roaming"
            npx_plugin = (
                fake_home / "AppData" / "Local" / "npm-cache" / "_npx" / "abc123"
                / "node_modules" / "@anningui" / "blockbench-mcp" / "dist" / "blockbench_mcp.js"
            )
            npx_plugin.parent.mkdir(parents=True)
            npx_plugin.write_text("// plugin", encoding="utf-8")
            self.assertEqual(
                find_blockbench_mcp_plugin_js(home_dir=fake_home, appdata_dir=fake_appdata),
                str(npx_plugin),
            )
            npm_plugin = fake_appdata / "npm" / "node_modules" / "@anningui" / "blockbench-mcp" / "dist" / "blockbench_mcp.js"
            npm_plugin.parent.mkdir(parents=True)
            npm_plugin.write_text("// global plugin", encoding="utf-8")
            self.assertEqual(
                find_blockbench_mcp_plugin_js(home_dir=fake_home, appdata_dir=fake_appdata),
                str(npm_plugin),
            )

        # 3. _run_stdio_handshake fails fast (<5s, NEVER 30s timeout) when server emits JSON-RPC error on stdout and stays open
        fake_gw = (
            "import sys, time, json; "
            "line = sys.stdin.readline(); "
            "sys.stderr.write('[bbmcp-gateway] not reachable yet: http://127.0.0.1:39742/mcp\\n'); sys.stderr.flush(); "
            "sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':1,'error':{'code':-32000,'message':'Cannot reach Blockbench on http://127.0.0.1:39742/mcp'}}) + '\\n'); "
            "sys.stdout.flush(); "
            "time.sleep(25)"
        )
        t0 = time.perf_counter()
        ok, _ms, lbl, det = _run_stdio_handshake(
            sys.executable, ["-c", fake_gw], dict(os.environ), t0, "", lang="tr"
        )
        elapsed = time.perf_counter() - t0
        self.assertFalse(ok)
        self.assertLess(elapsed, 5.0, f"Handshake waited {elapsed:.1f}s instead of failing fast on JSON-RPC error")
        self.assertNotIn("zaman aşımı", lbl.lower())
        self.assertIn("39742", det)

    def test_blockbench_auto_launch_protected_and_39742_plugin_probe(self) -> None:
        """Blockbench MCP auto-launches Blockbench minimized on Start Tools, protects Blockbench.exe from kill, and surfaces :39742 plugin banner when plugin is inactive."""
        from app.host_apps import get_missing_host_dependencies
        from app.processes import PROTECTED_EXES, enforce_tool_runtime_state, probe_tool_health

        self.assertIn("blockbench.exe", PROTECTED_EXES)

        by_id = {t.id: t for t in build_default_catalog()}
        bb = by_id["blockbench_mcp"]
        bb.in_workspace = True
        bb.installed = True
        bb.enabled = True

        # 1. Start Tools auto-launches Blockbench minimized when installed and not already running
        with mock.patch("app.processes.psutil.process_iter", return_value=[]), \
             mock.patch("app.environment.detect_companion_app_exe", return_value=r"C:\Apps\Blockbench.exe"), \
             mock.patch("app.host_apps.launch_host_app_for_tool", return_value=(True, "Launched Blockbench")) as m_launch:
            note = enforce_tool_runtime_state(bb, {}, allow_stop=False, allow_start=True, lang="tr")
        m_launch.assert_called_once()
        self.assertEqual(m_launch.call_args.args[0], "blockbench")
        self.assertIn("Blockbench", note)

        # 2. Already running Blockbench is NOT launched twice
        fake_proc = mock.MagicMock()
        fake_proc.info = {"name": "Blockbench.exe"}
        with mock.patch("app.processes.psutil.process_iter", return_value=[fake_proc]), \
             mock.patch("app.environment.detect_companion_app_exe", return_value=r"C:\Apps\Blockbench.exe"), \
             mock.patch("app.host_apps.launch_host_app_for_tool") as m_launch2:
            note2 = enforce_tool_runtime_state(bb, {}, allow_stop=False, allow_start=True, lang="en")
        m_launch2.assert_not_called()
        self.assertEqual(note2, "")

        # 3. Open Blockbench with :39742 plugin inactive -> warn + 1-click reveal_blockbench_plugin banner
        with mock.patch("app.environment.detect_companion_app_exe", return_value=r"C:\Apps\Blockbench.exe"), \
             mock.patch("app.diagnostics.inspect_stdio_package_integrity", return_value=(True, "")), \
             mock.patch("app.processes.resolve_executable_no_cwd", return_value=r"C:\node\npx.cmd"), \
             mock.patch("app.environment.find_blockbench_mcp_plugin_js", return_value=r"C:\npm\blockbench_mcp.js"):
            live_no_plug = {"blockbench_open": "1", "blockbench_mcp_ready": "0"}
            ok_np, st_np, lbl_np, _ms, det_np, _loc = probe_tool_health(bb, 0, {}, live_no_plug, lang="tr", runtime_active=True)
            self.assertFalse(ok_np)
            self.assertEqual(st_np, "warn")
            self.assertIn("39742", lbl_np)
            self.assertIn("blockbench_mcp.js", det_np)
            deps = get_missing_host_dependencies([bb], live_no_plug, {}, lang="tr")
            self.assertEqual([(d["host"], d["action"]) for d in deps], [("blockbench", "reveal_blockbench_plugin")])
            self.assertEqual(deps[0].get("plugin_path"), r"C:\npm\blockbench_mcp.js")

            # Once :39742 plugin is listening -> green OK and zero banners
            live_ready = {"blockbench_open": "1", "blockbench_mcp_ready": "1"}
            ok_rd, st_rd, *_ = probe_tool_health(bb, 0, {}, live_ready, lang="tr", runtime_active=True)
            self.assertTrue(ok_rd)
            self.assertEqual(st_rd, "ok")
            self.assertEqual(get_missing_host_dependencies([bb], live_ready, {}, lang="tr"), [])

    def test_v1116_gear_vault_guide_bbmcp_token_guard_and_disabled_oauth_no_churn(self) -> None:
        """ToolGearDialog renders vault_key_desc, SettingsDialog blocks pasted .js paths in BBMCP_TOKEN (and strips Bearer prefix), and disabled OAuth tools do not trigger gh auth status churn."""
        from PySide6.QtWidgets import QApplication, QLabel
        from app.catalog import localized_tool_text
        from app.library_catalog import load_catalog_document
        from app.ui.dialogs.settings import sanitize_and_validate_vault_key_value
        from app.ui.dialogs.tool_settings import ToolGearDialog
        from app.ui.main_window import MainWindow

        doc = load_catalog_document(force_reload=True)
        self.assertGreaterEqual(int(doc.get("catalog_revision", 0)), 169)

        # 1. BBMCP_TOKEN validator blocks accidentally pasted blockbench_mcp.js file path and strips 'Bearer ' prefix
        ok_p, _v_p, err_p = sanitize_and_validate_vault_key_value(
            "BBMCP_TOKEN",
            r"C:\Users\AnilC\AppData\Roaming\npm\node_modules\@anningui\blockbench-mcp\dist\blockbench_mcp.js",
            lang="tr",
        )
        self.assertFalse(ok_p)
        self.assertIn("MCP Access Token", err_p)

        ok_b, v_b, err_b = sanitize_and_validate_vault_key_value("BBMCP_TOKEN", "Bearer abcdef1234567890", lang="en")
        self.assertTrue(ok_b)
        self.assertEqual(v_b, "abcdef1234567890")
        self.assertEqual(err_b, "")

        # 2. ToolGearDialog displays vault_key_desc right inside the gear card + disabled OAuth tool causes zero probes
        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            win = MainWindow(data_dir=pathlib.Path(td) / "d", sync_live_environment=False)
            try:
                bb = next(t for t in win.tools if t.id == "blockbench_mcp")
                bb.in_workspace = True
                bb.enabled = True
                desc_tr = localized_tool_text(bb, "vault_key_desc", "tr")
                self.assertIn("Preferences", desc_tr)
                self.assertIn("MCP Access Token", desc_tr)

                dlg = ToolGearDialog(win, bb, "Global")
                try:
                    lbls = " ".join(lbl.text() for lbl in dlg.findChildren(QLabel))
                    self.assertIn("MCP Access Token", lbls)
                finally:
                    dlg.close()
                    dlg.deleteLater()

                # Disabled github_mcp (oauth) must NOT spawn gh auth status via check_cli_oauth_ready during token economy scan
                gh = next(t for t in win.tools if t.id == "github_mcp")
                gh.in_workspace = True
                gh.enabled = False
                gh.auth_mode = "oauth"
                with mock.patch("app.tokens.check_cli_oauth_ready") as m_oauth:
                    win._calculate_token_economy()
                m_oauth.assert_not_called()
            finally:
                win.force_quit = True
                win.close()
                app.processEvents()

    def test_v1117_windowless_blockbench_reported_closed_and_updater_refreshes_asset_url(self) -> None:
        """Windowless or helper-only Blockbench.exe processes must report Blockbench as closed (not 'Plugin inactive'), and apply_self_update re-queries GitHub release assets when cached exe_download_url is empty."""
        from app.processes import scan_live_process_locations
        from app.updater import UpdateCheckResult, apply_self_update

        class _FakeProc:
            def __init__(self, pid: int, name: str, exe: str, cmd: list[str]) -> None:
                self.pid = pid
                self.info = {"pid": pid, "name": name}
                self._exe = exe
                self._cmd = cmd

            def exe(self) -> str:
                return self._exe

            def cmdline(self) -> list[str]:
                return self._cmd

        # 1. Windowless / helper-only Blockbench processes with :39742 closed MUST NOT set blockbench_open="1"
        helper_proc = _FakeProc(201, "Blockbench.exe", r"C:\Apps\Blockbench.exe", [r"C:\Apps\Blockbench.exe", "--type=renderer"])
        zombie_main = _FakeProc(200, "Blockbench.exe", r"C:\Apps\Blockbench.exe", [r"C:\Apps\Blockbench.exe"])
        with mock.patch("app.processes.psutil.process_iter", return_value=[zombie_main, helper_proc]), \
             mock.patch("app.processes.get_gui_window_titles", return_value={}), \
             mock.patch("app.processes.socket.create_connection", side_effect=OSError("refused")):
            live_closed = scan_live_process_locations(lang="tr")
        self.assertNotIn("blockbench_open", live_closed)
        self.assertNotIn("blockbench_mcp_ready", live_closed)

        # Visible GUI Blockbench window with :39742 refused -> blockbench_open="1", blockbench_mcp_ready="0"
        with mock.patch("app.processes.psutil.process_iter", return_value=[zombie_main, helper_proc]), \
             mock.patch("app.processes.get_gui_window_titles", return_value={200: "Blockbench"}), \
             mock.patch("app.processes.socket.create_connection", side_effect=OSError("refused")):
            live_open_no_plug = scan_live_process_locations(lang="tr")
        self.assertEqual(live_open_no_plug.get("blockbench_open"), "1")
        self.assertEqual(live_open_no_plug.get("blockbench_mcp_ready"), "0")

        # 2. apply_self_update re-queries release asset URL live when check_res had stale empty exe_download_url
        stale_res = UpdateCheckResult(
            ok=True,
            has_update=True,
            local_version="1.11.5",
            remote_version="1.11.6",
            changelog="test",
            release_notes_url="https://github.com/DoranPierst/AIconomy/releases/tag/v1.11.6",
            exe_download_url="",
            repo_url="https://github.com/DoranPierst/AIconomy",
            can_git_pull=False,
            message="update",
            exe_sha256="",
        )
        fresh_url = "https://github.com/DoranPierst/AIconomy/releases/download/v1.11.6/AIconomy.exe"
        fresh_sha = "a" * 64
        with mock.patch("sys.frozen", True, create=True), \
             mock.patch(
                 "app.updater._fetch_release_exe_metadata_api",
                 return_value=("1.11.6", "", "", fresh_url, fresh_sha),
             ) as m_meta, \
             mock.patch("app.updater.check_directory_writable", return_value=(False, "readonly-stop-test")):
            ok_u, _mode, msg_u = apply_self_update(stale_res, lang="tr")
        m_meta.assert_called_once()
        self.assertFalse(ok_u)
        self.assertIn("yazma izni yok", msg_u)
        self.assertNotIn("derlenmiş AIconomy.exe bulunamadı", msg_u)


if __name__ == "__main__":
    unittest.main(verbosity=2)
