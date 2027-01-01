# Changelog

All notable changes to **AIconomy** are documented in this file.

## [1.11.7] - 2027-01-01

Fixes closed or windowless `Blockbench.exe` helper processes falsely triggering the `Plugin inactive (:39742)` banner instead of `Blockbench closed`, and refreshes stale GitHub Release asset URLs live when applying an update.

- **Accurate Blockbench Window Detection (`app/processes.py`):**
  - Updated `scan_live_process_locations()` to ignore Electron `--type=` helper processes for `Blockbench.exe` and require an actual visible GUI window (via `get_gui_window_titles`, matching Blender/Unity) or an active `:39742` listener before marking Blockbench open.
  - Prevents closed/exiting Blockbench instances from showing `Plugin inactive (:39742)` and opening Explorer for `blockbench_mcp.js` instead of showing `Launch Blockbench`.
- **Live Release Asset Refresh in Self-Updater (`app/updater.py`):**
  - Updated `apply_self_update()` to re-query GitHub Releases API live when a cached `UpdateCheckResult` has an empty `exe_download_url` (for example, when checked while CI was still compiling the new release), eliminating false `No compiled AIconomy.exe asset was found` errors.

## [1.11.6] - 2027-01-01

Shows step-by-step token setup instructions directly inside Tool Settings, guards `BBMCP_TOKEN` against accidentally pasted file paths, stops overwriting the clipboard when revealing `blockbench_mcp.js`, and removes background `gh auth status` polling for disabled OAuth tools.

- **In-Dialog Setup Guides & `BBMCP_TOKEN` Paste Guard (`app/ui/dialogs/tool_settings.py`, `app/ui/dialogs/settings.py`, `app/ui/controllers/host_controller.py`, `assets/catalog.json`, `assets/catalog.sha256`):**
  - Rendered `vault_key_desc` directly inside `ToolGearDialog` for all vault-key tools, plus an inline `Open Plugin File (blockbench_mcp.js)` button for `blockbench_mcp`.
  - Updated `blockbench_mcp` EN/TR descriptions (catalog revision `169`) with numbered steps pointing to `File -> Preferences -> Settings -> General -> MCP Access Token`, and stopped `reveal_blockbench_plugin` from overwriting the user's clipboard with the `.js` path.
  - Added `sanitize_and_validate_vault_key_value()` to strip accidental `Bearer ` prefixes and block saving a `.js` file path or URL into `BBMCP_TOKEN`.
- **Zero Subprocess Churn for Disabled CLI OAuth Tools (`app/tokens.py`):**
  - Disabled CLI-OAuth tools (`github_mcp`, `azure_mcp`, `gcloud_mcp`) now use zero-subprocess file hints during token-economy refreshes instead of spawning `gh auth status` every 60 seconds.

## [1.11.5] - 2027-01-01

Auto-launches Blockbench minimized on Start Tools, probes live `:39742` MCP plugin readiness, and adds a 1-click Explorer shortcut to load `blockbench_mcp.js`.

- **Blockbench Auto-Launch & Protection (`app/processes.py`):**
  - `enforce_tool_runtime_state()` now starts `Blockbench.exe` minimized (`SW_SHOWMINNOACTIVE`) whenever `blockbench_mcp` is enabled and tools start, while protecting `blockbench.exe` in `PROTECTED_EXES` so unsaved models are never closed on stop.
- **Live `:39742` Plugin Readiness & 1-Click Plugin Reveal (`app/processes.py`, `app/host_apps.py`, `app/ui/controllers/host_controller.py`):**
  - `scan_live_process_locations()` checks loopback port `39742` when Blockbench is running and reports `Plugin inactive (:39742)` instead of a false green `Ready` badge when the plugin is not loaded yet.
  - Added a 1-click `Open Plugin File (blockbench_mcp.js)` banner action that opens Explorer with `blockbench_mcp.js` selected and copies its path to the clipboard so users can drag it onto Blockbench once; future launches start the MCP server automatically.

## [1.11.4] - 2027-01-01

Adds required `BBMCP_TOKEN` DPAPI Vault support and plugin file guidance for Blockbench MCP, and fixes stdio E2E diagnostics so JSON-RPC error replies fail immediately instead of waiting 30 seconds for a timeout.

- **Blockbench MCP Token & Plugin Guidance (`assets/catalog.json`, `assets/catalog.sha256`, `app/environment.py`, `app/diagnostics.py`):**
  - Updated `blockbench_mcp` (catalog revision `168`) with `vault_key_name: "BBMCP_TOKEN"`, `vault_key_required: true`, `has_gear: true`, and EN/TR instructions showing where to load `blockbench_mcp.js` and copy `MCP Access Token`.
  - Added `find_blockbench_mcp_plugin_js()` to locate the bundled `@anningui/blockbench-mcp/dist/blockbench_mcp.js` plugin path and display it in Diagnostics when port `39742` is unreachable or returns `401`.
- **Fast-Fail Stdio JSON-RPC Error Reporting (`app/diagnostics.py`):**
  - Updated `_run_stdio_handshake()` to stop reading as soon as a JSON-RPC `error` payload arrives on stdout, surfacing the real error message in under a second instead of masking it as a 30s handshake timeout.

## [1.11.3] - 2027-01-01

Out-of-the-box TRELLIS.2 setup for fresh installs: PowerShell 5.1-safe helper scripts, automatic repair of hanging legacy `start.ps1` files, Always-On agent rules across AI clients, and automatic server startup and restart.

- **Fresh TRELLIS Helper Scripts & Legacy Repair (`app/trellis_installer.py`, `app/ui/dialogs/trellis_install.py`):**
  - `install_trellis_local()` now writes `start.ps1` (using `Invoke-WebRequest -UseBasicParsing` so Windows PowerShell 5.1 headless shells do not hang on IE/MSHTML), `stop.ps1`, and a zero-dependency `generate.py` client configured to the tool's port and default resolution.
  - Added `repair_legacy_trellis_start_script()` to patch pre-existing `start.ps1` files that call `Invoke-WebRequest` without `-UseBasicParsing`.
- **Always-On TRELLIS Agent Rules (`app/mcp_config.py`):**
  - Added `sync_trellis_rule_on_disk()` (called by `sync_custom_skill_tools_on_disk()`) to write a managed TRELLIS rule block into enabled AI clients (`AGY`, `CDX`, `CLD`, `CUR`) with the active `http://127.0.0.1:<port>` endpoint, install directory, resolution, direct `curl.exe /generate` command, PowerShell `-UseBasicParsing` requirement, and a rule against calling `start.ps1` or `stop.ps1`.
  - Cleanly removes the rule block when tools stop or TRELLIS is disabled.
- **Auto-Start & Settings Restart (`app/processes.py`, `app/ui/main_window.py`, `app/ui/controllers/runtime_controller.py`, `app/ui/controllers/host_controller.py`):**
  - `enforce_tool_runtime_state()` now starts `trellis-server.exe` automatically when TRELLIS is enabled and running, and restarts it whenever port, resolution, or install path changes in Tool Settings.
  - Raised `wait_for_started_ports()` timeout to `6.0s` (returns immediately once ports open) so cold GPU binds complete before health probing.

## [1.11.2] - 2026-12-30

Truthful on-disk installation verification during Settings JSON import, interactive Yes/No download prompt for missing imported tools, and real Download & Install buttons on uninstalled Plugins tab cards.

- **Import Disk Audit & Interactive Install Prompt (`app/ui/mixins/tray_updater_mixin.py`, `app/tokens.py`, `app/storage.py`, `app/ui/controllers/update_controller.py`, `app/i18n.py`):**
  - Added `ignore_installed_flag=True` to `is_tool_installed_for_tokens()` and verified every imported workspace tool against real disk files/packages during `import_from_file()`.
  - Auto-promoted tools where an AI flipped `enabled: true` in an edited JSON into the workspace and surfaced an interactive **Yes, Download & Install / No, Keep Uninstalled** dialog whenever imported tools are missing on disk.
  - Added per-tool `enable_after_ids` support to `run_library_install()` so clicking **Yes** downloads all missing tools with live `%` progress and automatically activates their imported `enabled` state, clients, and skill/sub-skill selections on disk.
- **No More Fake Green `Installed` Badges (`app/ui/tabs/plugins_tab.py`, `app/ui/controllers/health_controller.py`):**
  - Fixed `_build_plugin_card()` so workspace tools with `installed=False` show an amber **Not downloaded** badge + 1-click **Download & Install** button (instead of a green **Installed** badge with no install action).
  - Self-healed stale `installed=True` flags automatically during health scans whenever a tool reports `Not installed`.

## [1.11.1] - 2026-12-29

Live host-app health detection, status badges, and 1-click Launch/Install banners across all companion desktop engines & apps (`Blockbench`, `Unreal Editor`, `Docker Desktop`, `Obsidian`, `Godot`, `FFmpeg`).

- **Live Running-Process Detection & Launchers (`app/processes.py`, `app/host_apps.py`, `app/ui/controllers/host_controller.py`, `app/i18n.py`):**
  - Added live process tracking for `Blockbench`, `Unreal Editor`, `Docker Desktop / dockerd`, and `Obsidian` so their MCP tools show accurate `closed` / `not installed` states and surface 1-click **Launch** or **Install** banners just like Blender and Unity.
  - Added missing-installation health warnings and 1-click **Install** banners for `Godot Engine` (`godot_mcp`) and `FFmpeg` (`ffmpeg_media_mcp`) without falsely requiring a pre-opened GUI window (since Godot MCP launches Godot directly).
- **Optional Figma Desktop Check (`app/environment.py`, `app/ui/dialogs/setup_wizard.py`):**
  - Marked `Figma` as optional (`required_for_tool=False`) since `figma_context_mcp` uses the cloud Figma REST API and does not require Figma Desktop installed.

## [1.11.0] - 2026-12-28

Full AI-editable Settings JSON export/import (including all enabled AND disabled Blender skills & per-pack sub-skills) and dynamic Setup Wizard companion-app installers for Godot, Blockbench, Unreal, Docker, Obsidian, FFmpeg, and Figma.

- **AI-Editable Full-Skills JSON Export & Import (`app/storage.py`, `app/ui/mixins/tray_updater_mixin.py`):**
  - `export_to_file()` now writes `_ai_edit_guide`, a complete `blender_skills` `true`/`false` map covering all 94+ Blender skills (enabled + disabled + on-disk), per-pack `subskills` `true`/`false` maps for every installed skill pack (Superpowers, Anthropic, Flutter, Cloudflare, Vercel, Earshot, Clipwing, etc.), `available_modes`, `kind`, and `summary`.
  - `StateStore.load_into()` seamlessly imports `blender_skills` and `tools.<id>.subskills` `true`/`false` maps (while remaining 100% backwards-compatible with legacy exports) and auto-promotes already-installed tools when an AI flips `enabled: true`.
- **Dynamic Companion App Installers in Setup Wizard (`app/environment.py`, `app/ui/dialogs/setup_wizard.py`, `app/i18n.py`):**
  - Added local executable detection, official download URLs, and verified `winget` IDs for **Godot Engine** (`godot_mcp`), **Blockbench** (`blockbench_mcp`), **Unreal Engine 5 / Epic Games Launcher** (`unreal_mcp`), **Docker Desktop** (`docker_mcp`), **Obsidian** (`obsidian_mcp`), **FFmpeg** (`ffmpeg_media_mcp`), and **Figma** (`figma_context_mcp`).
  - Setup Wizard Section 3 automatically surfaces the companion app whenever a matching MCP tool is in the workspace with an explicit explanation and 1-click **Install Automatically** (`winget` with live progress & Stop) + **Download Page** buttons.

## [1.10.9] - 2026-12-27

Relevance-ranked Plugins library search, Setup Wizard visibility for OAuth CLI runtimes (`gh`, `az`, `gcloud`), and 1-click inline CLI installation inside Tool Settings.

- **Smart Plugins Search Relevance (`app/ui/tabs/plugins_tab.py`):**
  - Added `_plugin_search_rank()` stripping URL host prefixes (`https://github.com/`) from `install_cmd` so searching `"github"` no longer surfaces unrelated cloned repositories ahead of **GitHub Official MCP** / **GitHub Actions MCP**, and ranking name/ID prefix matches at the top.
- **OAuth CLI Visibility in Setup Wizard & Tool Settings (`app/environment.py`, `app/ui/dialogs/setup_wizard.py`, `app/ui/dialogs/tool_settings.py`, `app/ui/controllers/host_controller.py`, `app/i18n.py`):**
  - Added `GitHub CLI (gh)`, `Azure CLI (az)`, and `Google Cloud CLI (gcloud)` to `inspect_runtimes()`, `WINGET_IDS`, and `required_runtimes_for_tools()` so Setup Wizard automatically surfaces them with an explicit *"Required if using Browser OAuth"* notice and 1-click `winget` install whenever a CLI-OAuth tool is in the workspace.
  - Added an inline 1-click **`Install {cli} CLI`** button inside Tool Settings' OAuth card whenever the required CLI binary is missing on PATH.

## [1.10.8] - 2026-12-26

Bundles **Earshot Sound Engine & Skills** (`Leonxlnx/earshot`, 922 sounds + automatic `earshot` CLI install) and **Clipwing Real SFX Skills** (`Clipwing/skills`) into the curated library catalog (`rev 167`).

- **Audio & Real SFX Curated Packs (`assets/catalog.json`, `assets/catalog.sha256`, `app/plugins.py`, `app/environment.py`):**
  - Added `earshot_skills` (`https://github.com/Leonxlnx/earshot.git`, `v1.0.0`, 2 skills: `earshot`, `real-sound`) with automatic companion `uv tool install --upgrade --reinstall` of the `earshot` CLI on install and clean `uv tool uninstall earshot` on removal, plus `uv` + `git` runtime checks in Setup Wizard.
  - Added `clipwing_sfx_skills` (`https://github.com/Clipwing/skills.git`, `v1.0.0`, 2 skills: `real-sfx`, `hyperframes-to-after-effects`) as a per-skill configurable `skill_pack` with full EN & TR parity.

## [1.10.7] - 2026-12-25

Fixes Cloudflare, Linear, Atlassian, and Netlify Browser OAuth endpoints (`/sse` -> `/mcp`) and surfaces clickable OAuth links and error feedback in Tool Settings.

- **Remote OAuth Endpoint Migration & Live URL Capture (`app/oauth.py`, `app/ui/dialogs/tool_settings.py`):**
  - Updated `cloudflare_mcp`, `linear_mcp`, `atlassian_mcp`, and `netlify_mcp` from deprecated `/sse` endpoints (`410 Gone` / `404`) to Streamable HTTP `/mcp` endpoints.
  - Streamed `mcp-remote` stderr in `launch_browser_oauth_flow()` to capture and display a clickable fallback OAuth authorization link in Tool Settings if the browser does not open automatically, and surfaced real connection errors instead of failing silently.

## [1.10.6] - 2026-12-25

Bundles Cloudflare's official **Cloudflare Official Skills** (`cloudflare/skills`, 25 platform skills) into the curated library catalog (`rev 166`).

- **Cloudflare Official Skills (`assets/catalog.json`, `assets/catalog.sha256`):**
  - Added `cloudflare_skills` (`https://github.com/cloudflare/skills.git`, `v1.0.4`, 25 official skills covering Workers best practices, Agents SDK, Durable Objects, Wrangler, Next.js/frameworks on Cloudflare, and web performance) as a per-skill configurable `skill_pack` with full EN & TR parity.

## [1.10.5] - 2026-12-24

Dismissible profile-switch suggestion banners, immediate stale-suggestion cleanup when Unity/Blender closes, and accurate banner headers.

- **Dismissible Profile Suggestion Banner (`app/ui/controllers/host_controller.py`):**
  - Added a **Dismiss** (`Kapat`) button next to the profile-switch action on `host_dep_banner` and tracked dismissed `(source_app, profile_id)` pairs so dismissed suggestions do not re-appear until the host app is closed and reopened.
  - Stopped wrapping profile-switch and AI-client notifications in the `"Host app not running:"` (`"Bağımlı program kapalı:"`) prefix.
- **Immediate Stale Suggestion Cleanup (`app/ui/controllers/host_controller.py`, `app/ui/controllers/health_controller.py`, `app/ui/dialogs/settings.py`):**
  - Tracked `source_app` (`unity` / `blender`) on `_suggested_auto_profile` and reconciled it against every 3-second `on_health_results()` live process scan so closed apps clear immediately even when another DCC app remains open.
  - Cleared any pending profile suggestion immediately when `auto_detect_apps` is disabled in Settings.

## [1.10.4] - 2026-12-24

Live percentage progress for plugin installations/updates and a Stop/Cancel button across both the Plugins tab and Setup Wizard.

- **Plugins Tab Live Progress & Stop Button (`app/plugins.py`, `app/ui/tabs/plugins_tab.py`, `app/ui/controllers/update_controller.py`, `app/ui/workers.py`):**
  - Added thread-scoped `install_task_context(cancel_event, progress_cb)` streaming live progress from `git clone --progress`, `npm`, and `uv` subprocesses onto the `0–100%` progress bar in the Plugins tab.
  - Added a **Stop** (`Durdur`) button next to the progress bar that terminates the active installer process tree immediately and cancels any remaining queued items.
- **Setup Wizard Stop Button (`app/environment.py`, `app/ui/dialogs/setup_wizard.py`, `app/i18n.py`):**
  - Added `cancel_event` support to `install_winget_package()` and `install_uv_windows()` plus a **Stop** (`Durdur`) button in the Setup Wizard footer to abort active downloads/installs immediately.

## [1.10.3] - 2026-12-24

Automatic focus-return rescan in Setup Wizard after external installers or SDK wizards complete.

- **Auto-Rescan on Window Focus (`app/ui/dialogs/setup_wizard.py`):**
  - Added debounced `changeEvent` (`QEvent.Type.ActivationChange`) rescanning whenever the user returns to the Setup Wizard after launching an external installer/wizard (Android Studio SDK Setup, Unity Hub, Blender, or an AI client) so readiness badges update automatically without clicking Rescan.

## [1.10.2] - 2026-12-24

Live download percentage & phase streaming in Setup Wizard, automatic Android Studio launch after `winget` install for SDK setup, and preserved post-action status feedback.

- **Live Setup Wizard Progress (`app/environment.py`, `app/ui/dialogs/setup_wizard.py`, `app/ui/workers.py`):**
  - Replaced blocking `subprocess.run()` in `install_winget_package()` with live streaming output + `parse_winget_progress_line()` showing real download `%`, `MB / GB`, hash verification, and installer phases directly on a determinate `0–100%` progress bar (timeout extended from `300s` to `900s` for large SDKs).
  - Added streamed `Content-Length` download percentage reporting for `install_uv_windows()`.
- **Zero-Friction Android Studio SDK Handoff (`app/environment.py`, `app/ui/dialogs/setup_wizard.py`, `app/i18n.py`):**
  - Automatically launches Android Studio (`launch_android_studio()`) immediately after `winget install Google.AndroidStudio` finishes if `adb.exe` is not yet present so the user goes straight into the SDK Setup Wizard without guessing.
  - Detects installed Android Studio without `adb.exe` and surfaces **`SDK Pending`** + **Open Android Studio** instead of repeating **Install Automatically**.
  - Preserves action outcome messages in `SetupWizardDialog` across the automatic post-action rescan instead of overwriting them immediately.

## [1.10.1] - 2026-12-24

Bundles Google's official **Android CLI** skill plugin into the curated library catalog (`rev 165`) with automatic Android SDK / ADB readiness diagnostics.

- **Android CLI (Official Skill) (`assets/catalog.json`, `assets/catalog.sha256`, `app/environment.py`):**
  - Added `android_cli_skills` (`https://github.com/android/android-cli-plugin.git`, `v1.1.0`) as a configurable `skill_pack` with full EN & TR parity.
  - Linked `android_cli_skills` to the dynamic `Android SDK / ADB` runtime probe in Setup Wizard.

## [1.10.0] - 2026-12-24

Curated catalog expansion (`rev 164`) for Flutter & mobile development (`Mobile MCP` and `Flutter & Dart Official Skills`), dynamic `Flutter & Dart CLI` and `Android SDK / ADB` environment diagnostics, and automatic Windows `dart mcp-server` bundle-cache recovery.

- **Curated Library Expansion (`assets/catalog.json`, `assets/catalog.sha256`):**
  - Added **Mobile MCP** (`mobile_mcp`, pinned `npx -y @mobilenext/mobile-mcp@1.0.23`) for controlling Android emulators, iOS simulators, and physical devices (screenshots, taps, swipes, UI tree, APK install, crash logs) with full EN & TR parity.
  - Added **Flutter & Dart Official Skills** (`flutter_dart_skills`, `flutter/agent-plugins` `v1.0.9`, 25 official skills) as a per-skill configurable `skill_pack` with full EN & TR parity.
  - Added `.agents` to `_IGNORED_SKILL_SUBDIRS` in `app/mcp_config.py` so cloned plugin repos mirror only their official `skills/` entries.
- **Flutter & Android CLI Readiness Diagnostics (`app/environment.py`, `app/ui/dialogs/setup_wizard.py`, `app/i18n.py`):**
  - Added dynamic `Flutter & Dart CLI` (`flutter`, `dart`) and `Android SDK / ADB` (`adb` via PATH / `ANDROID_HOME` / `ANDROID_SDK_ROOT` / `%LOCALAPPDATA%\Android\Sdk` + Android Studio installer links) probes in Setup Wizard, surfaced automatically when Flutter or Mobile MCP tools are in the workspace.
- **Windows Dart MCP Cache Auto-Heal (`app/diagnostics.py`):**
  - Increased `dart mcp-server` first-run handshake timeout to `30s` and added `_try_clean_corrupt_dart_mcp_cache()` to automatically purge corrupt `%LOCALAPPDATA%\Dart\install\app-bundles\dart_mcp_server` caches and retry cleanly.

## [1.9.1] - 2026-12-19

Full-strength Always-On `Caveman` (`Lite` / `Full` / `Ultra` `ultracave`) enforcement from message #1 and automatic composable Always-On activation rules for all enabled skill packs and rules (`Superpowers`, `Blender Skills`, `Anthropic Official Skills`, `Vercel Agent Skills`, and custom GitHub rules/packs).

- **Full-Strength Turn-1 `Caveman` Ruleset (`app/mcp_config.py`, `app/auto_heal.py`):**
  - Upgraded `_build_caveman_rule_markdown()` from a brief summary to the complete official `caveman` / `ultracave` structural ruleset matching the user's selected mode (`Lite -35%`, `Full -65%` max 20 words/line, `Ultra -75%` stripped-grammar telegraphic fragments & max 12–15 words/bullet), complete with Bad/Good examples, bounded tool narration, and a Pre-Send Check.
  - Scoped Auto-Clarity strictly to the specific warning/confirmation/question sentence so ending a reply with a question never drops Caveman compression across preceding explanation bullets.
- **Automatic Composable Always-On Rules for All Enabled Skills & Rules (`app/mcp_config.py`, `app/diagnostics.py`, `app/auto_heal.py`, `app/duplicate_detector.py`, `app/plugins.py`):**
  - Added keyed per-tool Always-On rule blocks (`<!-- BEGIN AICONOMY SKILL RULE: <id> --> ... <!-- END AICONOMY SKILL RULE: <id> -->`) synced automatically across selected AI clients (`AGY` `aiconomy-active-skills/rules/AGENTS.md`, `CDX` `AGENTS.md`, `CLD` `CLAUDE.md`, `CUR` `aiconomy-skill-<id>.mdc`) in both `GLOBAL` and project scopes whenever a skill pack or rule is enabled and started — and removed cleanly on stop, disable, or uninstall.
  - Embeds single-file `rule` `SKILL.md` bodies directly for zero-latency turn-1 execution, while generating compact active-skill & router directives (e.g. `using-superpowers`, `blender-director`) for multi-skill packs without context bloat.
  - Extended per-client E2E diagnostics (including 2x-AGY deduplicated `Blender Skills`) and background Auto-Heal to detect and repair missing or leaked Always-On skill rule blocks automatically.

## [1.9.0] - 2026-12-19

Global silent exception & crash guard, `<1ms` main-table stdio package integrity probes, Bitdefender-safe 1-click permanent Windows installation (`%LOCALAPPDATA%\Programs\AIconomy`) with zero-subprocess `.lnk` shortcuts & tray autostart, and project/engine-based automatic profile matching.

- **Global Silent Exception & Native Fault Guard (`app/crash_guard.py`, `main.py`):**
  - Added `install_crash_guard()` hooking `sys.excepthook`, `threading.excepthook`, and rotating `faulthandler` crash dumps (`aiconomy-crash.log`, capped at `512 KB`) so windowless `console=False` builds never swallow unexpected Qt slot or worker-thread errors.
  - Scrubs all embedded and unlocked DPAPI vault secrets via `redact_secrets()`, deduplicates rapid identical exception bursts (`5s` window), and writes directly into the **Logs** tab (`ERR` / `Runtime Guard`).
- **Main-Table `<1ms` Stdio Package Integrity Probe (`app/diagnostics.py`, `app/processes.py`, `app/auto_heal.py`):**
  - Added `inspect_stdio_package_integrity()` inside `probe_tool_health()` to detect half-extracted or missing `bin`/`main` targets across `_npx`, global `npm`, and `uv/tools` environments with zero subprocess overhead — surfacing **`Corrupt package`** (`WARN`) directly in the main Tools table with 1-click Auto-Heal repair.
- **1-Click Permanent Windows Installation, Zero-Subprocess Shortcuts & Tray Autostart (`app/system_install.py`, `app/ui/dialogs/settings.py`, `main.py`):**
  - Added 1-click permanent installation out of `Downloads` into `%LOCALAPPDATA%\Programs\AIconomy\AIconomy.exe` with seamless `--post-update-relaunch` handoff.
  - Implemented pure in-process `[MS-SHLLINK]` `.lnk` shortcut creation using Win32 `SHGetKnownFolderPath` and `ILCreateFromPathW` (supporting redirected/localized Windows Desktop and Start Menu paths with zero `powershell.exe` or `wscript.exe` spawns).
  - Added **Start AIconomy minimized in system tray when Windows starts** (`HKCU\Software\Microsoft\Windows\CurrentVersion\Run` with `--start-in-tray`).
- **Project & Engine Automatic Profile Matching (`app/ui/mixins/profiles_mixin.py`, `app/ui/controllers/host_controller.py`, `app/ui/dialogs/settings.py`, `app/ui/dialogs/manage_profiles.py`):**
  - Added `resolve_matching_profile_for_context()` matching live opened Unity `-projectPath` folders and Blender sessions against explicit **Settings > Projects -> Link Profile...** bindings, project-named saved profiles, project-scoped profiles, and engine defaults.
  - Automatically switches profiles when on a named/empty layout, while protecting unsaved ad-hoc `Custom` layouts with a non-destructive 1-click **Switch to Profile** banner button.

## [1.8.7] - 2026-12-19

Corrupt `_npx` entrypoint auto-recovery, Auto-Heal `_npx` cache eviction, accurate Windows `cmd /c` stdio crash classification, persistent built-in `uvx`/`npx` version pinning across restarts, and non-SemVer Git tag filtering.

- **Corrupt `_npx` Cache Entry-Point Detection & Auto-Heal Eviction (`app/diagnostics.py`, `app/plugins.py`, `app/auto_heal.py`):**
  - Extended `_prune_corrupt_npx_cache_dirs()` with `_is_npx_cache_entry_corrupt()` to validate declared `bin`/`main` target files inside `_npx/<hash>/node_modules/<pkg>` (catching half-extracted or AV-quarantined entrypoints such as missing `dist/server.js` when `package.json` still exists).
  - Broadened `_try_clean_corrupt_npx_cache()` to purge broken `_npx/<hash>` directories and automatically retry the stdio MCP handshake once on `Cannot find module`, `MODULE_NOT_FOUND`, `ERR_MODULE_NOT_FOUND`, and `ENOENT` errors.
  - Added `purge_npx_package_cache()` across `install_library_tool()`, `update_single_tool()`, and `uninstall_library_tool()` (and synced repaired version pins in `execute_background_heal_plan`) so Auto-Heal **Repair / Reinstall Tool** clears broken `_npx/<hash>` caches instead of leaving pinned `npx -y pkg@ver` commands trapped on corrupt cache entries.
- **Accurate Early Crash vs. Timeout Classification on Windows Batch Runners (`app/diagnostics.py`):**
  - Added `proc.wait(timeout=0.35)` after early `stdout` EOF in `_run_stdio_handshake()` so Windows `cmd.exe /d /s /c` wrappers propagate real non-zero exit codes (`stdio exit code 1`) instead of misreporting sub-second crashes as `"stdio handshake timed out"`.
- **Persistent Built-In `uvx`/`npx` Version Pinning & Non-SemVer Tag Guards (`app/storage.py`, `app/plugins.py`, `app/ui/controllers/update_controller.py`):**
  - Bound `repo_url` onto persisted tool entries, separated `detect_verified_disk_version()` from fallback version resolution, normalized stale pre-migration state versions (`gltf_transform`, `trellis`) while preserving upgraded rules (`caveman`), and invoked `sync_pinned_version_on_tool()` during `StateStore.load_into()`, `on_plugin_check_done()`, and `on_lib_install_item_done()` (with live MCP config resync when active pins advance, e.g. `mcp-for-blender==2.6.7`).
  - Added `_extract_clean_semver_tag()` and `_format_version_tag()` to ignore non-SemVer monorepo commit-SHA tags (preventing malformed badges like `vagent-skills-<sha>`).

## [1.8.6] - 2026-12-19

Guaranteed Bitdefender/Windows-safe post-update auto-relaunch, instant (`<120ms`) native C-bootloader live extraction splash with seamless Qt handoff, and Windows PE `VSVersionInfo` binary identity hardening.

- **Post-Update Auto-Relaunch & Mutex Shutdown-Race Fix (`app/updater.py`, `app/ui/dialogs/app_update.py`, `main.py`):**
  - Replaced the `powershell.exe -WindowStyle Hidden` + `CREATE_NO_WINDOW | DETACHED_PROCESS` relauncher (which aborted in Windows ConsoleHost before executing `-Command` and triggered Bitdefender `BDProtSrv` behavioral blocks) with direct Win32 `CreateProcessW` execution of the newly swapped `AIconomy.exe --post-update-relaunch` — preserving Unicode/Turkish directory paths with spaces (`D:\Windows Klasörleri\...`) losslessly.
  - Captured PyInstaller's parent bootloader PID (`AICONOMY_BOOT_PID`) *before* `os.replace(current_exe, old_exe)`, unwound `AppUpdateDialog.exec()` cleanly via `QTimer.singleShot(0, ...)` before quitting, waited for exiting parent/bootloader PIDs on relaunch, retried `.exe.old` cleanup, and added bounded Win32 single-instance mutex retry (`_acquire_single_instance_mutex`) closing duplicate handles before sleeping so restarts never exit silently during shutdown overlap.
  - Hardened `parse_semver()` to compare 3-segment and 4+-segment version strings without raising `int` vs `tuple` `TypeError`.
- **Instant Native C-Bootloader Splash & Real Incremental Startup (`AIconomy.spec`, `main.py`, `app/ui/splash.py`, `app/ui/main_window.py`, `app/mcp_config.py`):**
  - Added `AIconomyBootSplash` (`468x276` version-stamped dark card with Windows `Segoe UI`/`Consolas` rendering) inside the PyInstaller C bootloader so clicking `AIconomy.exe` opens the splash in `<120ms` and advances a live progress bar (`2% -> 54%`) as each real `.dll`/`.pyd` extracts from the archive.
  - Trimmed heavy pre-splash imports from `app/ui/splash.py`, added immediate `self.repaint()` on every initialization step, handed off seamlessly from C bootloader (`54%`) to Qt `StartupSplashScreen` (`55% -> 100%`) without resetting progress, removed `200ms` + `160ms` artificial startup timers, and suppressed bootloader splash on CLI `--mcp-exec` fallbacks (`PYINSTALLER_SUPPRESS_SPLASH_SCREEN=1`).
- **Antivirus / Windows PE Hardening (`AIconomy.spec`, `AGENTS.md`):**
  - Disabled UPX packing (`upx=False`) and stamped dynamic Windows PE `VSVersionInfo` (`CompanyName`, `ProductName`, `FileDescription`, `FileVersion`, `OriginalFilename`) from `version.json` to reduce heuristic false positives on unsigned builds; codified SemVer 2.0.0 (`MAJOR.MINOR.PATCH`) in `AGENTS.md`.

## [1.8.5] - 2026-12-18

Profile creation confirmation flow (`Save current setup?` Yes / No / Cancel), preserved & normalized user-saved profiles with multi-select deletion, and 2x-deduped AGY skill diagnostics & Auto-Heal alignment.

- **"+ Create Profile" Confirmation Flow & Overwrite Protection (`app/ui/mixins/profiles_mixin.py`, `app/ui/tabs/tools_tab.py`, `app/i18n.py`):**
  - Clicking **+ Create Profile** now asks **"Do you want to save your current setup as a profile?"** (**Yes** saves the active workspace tool/client/scope/skill layout immediately; **No** opens the 0-based task profile wizard; **Cancel / Esc** aborts cleanly).
  - Fixed silent profile overwrites when an active custom profile was already selected: `_save_custom_preset()` now suggests a non-colliding name (`... (2)`) when creating new presets and always prompts before overwriting any existing saved profile.
- **Saved Profiles Visibility, Normalization & Deletion UX (`app/storage.py`, `app/ui/dialogs/manage_profiles.py`, `app/ui/mixins/tray_updater_mixin.py`, `app/ui/main_window.py`):**
  - Preserved user-added `custom_presets` across settings backup imports (`import_from_file`) so profiles created after an older backup never disappear from **My Saved Profiles**.
  - Added `normalize_custom_presets()` for legacy/malformed profile entries, reset orphan `active_profile` pointers cleanly to `Custom`, expanded the profile selector popup to `25` visible items, and enhanced `ManageProfilesDialog` (**My Saved Profiles**) with `[Active]` badges, automatic active/first-row selection, multi-select deletion, `Delete` shortcut key, and in-place reload.
- **2x-Deduped AGY Skill Diagnostics & Auto-Heal Resolution (`app/diagnostics.py`, `app/auto_heal.py`, `app/ui/tabs/logs_tab.py`):**
  - Aligned global and per-client (`ALL` / `AGY` / `CDX`) diagnostics for **Caveman** and selective/single-root **Skill Packs** with `v1.8.4` 2x Antigravity skill deduplication (`~/.agents/skills` shared top-level loading), eliminating false `"AGY skill mirror missing"` warnings after Auto-Heal.
  - Updated the **Logs** tab so prior `WARN`/`ERR` rows automatically switch from an active **Fix Issue** button to a **Resolved** badge once a newer successful `Auto-recovery:` entry is recorded for that tool.

## [1.8.4] - 2026-12-16

41% smaller single-source `AIconomy.exe` build, NTFS USN/ChangeTime-coherent caches, smooth non-blocking UI & lazy card rendering, 2x Antigravity skill deduplication, expanded dynamic conflict detection, and codebase dead-code cleanup.

- **41.4% Smaller Standalone Build & Cold-Start Speedup (`AIconomy.spec`, `main.py`, `build_exe.bat`, `.github/workflows/release.yml`):**
  - Consolidated packaging into tracked `AIconomy.spec` (preserving `PySide6.QtNetwork` IPC while pruning unused `opengl32sw.dll`, `Qt6Quick`/`Qml`/`Pdf`/`OpenGL`/`Svg`/`VirtualKeyboard` binaries, `.qm` translations, and non-runtime assets), shrinking `AIconomy.exe` from `46.94 MB` to **`27.52 MB`**.
  - Deferred heavy UI/dialog imports past single-instance mutex and splash display, made `library_catalog` initialization lazy, and switched the 111-card Plugins tab to on-demand lazy construction.
- **UI Fluidity & NTFS USN/ChangeTime-Coherent Caching (`app/security.py`, `app/storage.py`, `app/tokens.py`, `app/oauth.py`, `app/mcp_bridge.py`, `app/ui/widgets.py`, `app/ui/tabs/`):**
  - Added deterministic Win32 `FILE_BASIC_INFO.ChangeTime` + NTFS `FSCTL_READ_FILE_USN_DATA` `Usn` + `100ms` racy-window signatures for DPAPI vault reads (`~120` reads/cycle -> `1` metadata check), `npm`/`uv` package probes, `SKILL.md` frontmatter discovery, and bridge binary SHA-256 verification.
  - Made UI-thread CLI OAuth checks (`gh`, `az`, `gcloud`) non-blocking with generation-versioned background probes, added `120ms`/`150ms` search debouncing, replaced global `QApplication` mouse filtering with local `WA_Hover` row tracking, cached status/action pixmaps, and collapsed `stop_all_managed_services()` into a single `psutil` pass.
- **2x AGY Skill Deduplication & 100% Dynamic Coverage (`app/mcp_config.py`, `app/duplicate_detector.py`, `app/plugins.py`, `app/catalog.py`, `app/ui/controllers/`):**
  - Prevented duplicate 2x Antigravity skill loading when `AGY` + `CDX` are enabled together (`blender_skills` and selective `skill_pack` mirrors), cleaned orphan `~/.agents/skills/<id>__*` mirrors on uninstall, and excluded `template/SKILL.md` scaffolding.
  - Expanded `duplicate_detector` to catch external MCP config (`mcp_config.json`/`.claude.json`/`.cursor/mcp.json`/`config.toml`) <-> active AIconomy overlaps, read `skills_disabled` + `disabled_subskills` in stopped mode, recognize `agy-node` and `server.json`, protect Claude `plugins/cache` directories with CLI guidance, and auto-refresh the top conflict banner on `flush_live_sync()`.
  - Preserved OAuth (`azure_mcp`, `gcloud_run_mcp`) and `skill_pack` gear metadata across remote catalog updates, scaled custom GitHub `skill_pack` tokens dynamically by `skill_count`, and read local manifest versions across all cloned skill packs.
- **Child-Process Isolation & Dead-Code Cleanup (`app/security.py`, `app/processes.py`, `app/ui/main_window.py`, `app/i18n.py`):**
  - Unified PyInstaller `_MEI*`/`_PYI_*`/`QT_PLUGIN_PATH` scrubbing into `build_isolated_child_env()`, enforced `without_pyinstaller_dll_dir()` + `close_fds=True` across external launches, and replaced remaining `shutil.which()` calls with `resolve_executable_no_cwd()`.
  - Removed legacy `app/system_ops.py` and `app/main_window.py` shims, unused methods/fields/imports, 18 orphan EN/TR i18n keys, unused icon branches, and dead QSS selectors, slimming `MainWindow` from `1,215` to **`888` lines**.

## [1.8.3] - 2026-12-16

Dynamic selective Skill Pack configuration (`⚙`) for all skill packs, grouped shared duplicate skill cards, and Windows-robust plugin removal.

- **Dynamic Selective Skill Pack Gear (`app/ui/dialogs/skill_pack.py`, `app/mcp_config.py`, `app/tokens.py`, `app/catalog.py`, `app/storage.py`, `app/ui/tabs/tools_tab.py`, `app/ui/main_window.py`):**
  - Enabled the gear icon (`⚙`) and live `{on} / {tot}` skill pill on **Superpowers**, **Anthropic Official Skills**, **Vercel Agent Skills**, and any custom GitHub-added `skill_pack` (zero hardcoded skill lists).
  - `discover_custom_skill_pack_items()` reads YAML frontmatter `name` & `description` from every `SKILL.md` on disk; unchecked skills are persisted in `ToolSpec.disabled_subskills`, excluded from AGY/Codex/project mirrors while keeping the Git repo clean, and reflected immediately in active/saved token budgets.
- **Grouped Duplicate Skill Cards & Robust Windows Deletion (`app/duplicate_detector.py`, `app/ui/dialogs/diagnostics.py`):**
  - Grouped multiple duplicated skills sharing the exact same set of active editor plugins into a single clean card (e.g., `3x Tekrarlanan 3 Ortak Yetenek`) instead of repeating identical plugin rows across multiple cards.
  - Added `_rmtree_robust()` (clearing Windows read-only attributes + 3x transient lock retries) and `_move_dir_robust()` so deleting/disabling plugins completes cleanly on the first attempt without partial remnants.
  - Added `_dup_rescan_pending` queueing in `DiagnosticsDialog` so back-to-back rescans are never dropped.

## [1.8.2] - 2026-12-16

Unified, uncluttered Duplicates & Token Bloat UI with 2-step choice + optional `.backup` confirmation, multi-select bulk actions, and plain Turkish terminology.

- **Unified Card Layout & Plain Terminology (`app/ui/dialogs/diagnostics.py`, `app/i18n.py`, `app/duplicate_detector.py`):**
  - Unified badge height (`22px`), row layout, and right-aligned button sizing (`130px x 26px`) across all conflict and bloat cards; removed redundant per-card "Open Plugin Folder" and duplicate "Backup" clutter.
  - Replaced technical `"native"` wording in Turkish with plain `"Editör Eklentisi"` (`AGY` / `Claude` / `Cursor`) and fixed the `"~23K tok token"` duplicate unit label.
- **2-Step Choice Flow & Multi-Select Bulk Actions (`app/duplicate_detector.py`, `app/ui/dialogs/diagnostics.py`):**
  - **Keep AIconomy vs Keep {Editor}:** Choosing **Keep AIconomy** (or clicking **Action...** on any editor plugin row) opens a clean 2-step flow: **Disable** (moves to sibling `plugins_disabled/*.backup`), **Remove** (asks *"Create `.backup` before removing? Yes / No"*), or **Backup Only**. Choosing **Keep {Editor}** removes the AIconomy panel copy with an optional `aiconomy-state.json.backup` snapshot.
  - **Bulk Action & Restore All:** Added multi-select checkboxes on editor plugin rows + top-bar **Bulk Action (N)...** + **Select All / Clear** in **Manage All**, plus **Restore All (N)** for quarantined `.backup` plugins.

## [1.8.1] - 2026-12-16

Eliminates PyInstaller `_MEI*` temp cleanup warnings on self-update and upgrades the Duplicates & Token Bloat tab with 1-click Agent Disable (`.backup`), Backup, and Restore controls.

- **Fixed PyInstaller `_MEI*` Temp Folder Lock on Exit & Self-Update (`app/host_apps.py`, `app/processes.py`, `app/updater.py`):** Added a thread-safe `without_pyinstaller_dll_dir()` guard that temporarily clears Windows `SetDllDirectoryW(None)` during `subprocess.Popen` (and restores it immediately in `finally:`), preventing spawned desktop apps (`Unity`, `Blender`, `RenderDoc`, `TRELLIS`, `serena`, `mcp-for-unity`, and the PowerShell relauncher) from inheriting `_MEI*` and locking `VCRUNTIME140.dll`. Hardened the self-update PowerShell relauncher with `DETACHED_PROCESS`, `close_fds=True`, `DEVNULL` stdio, and waiting for both Python and parent PyInstaller bootloader PIDs (`AICONOMY_BOOT_PID`).
- **Actionable Duplicate & Bloat Controls (`app/duplicate_detector.py`, `app/ui/dialogs/diagnostics.py`, `app/i18n.py`):**
  - Fixed Qt mnemonic escaping (`&&`) in the **Duplicates & Token Bloat** tab title so `&` renders properly instead of `_`.
  - Added safe sibling-directory actions (never modifying `config.json`/`settings.json`, never leaving `.backup` inside `plugins/`, and refusing built-in or AIconomy-managed plugins):
    - **Disable in Agent (`.backup`):** Moves native plugin into sibling `plugins_disabled/<name>.backup` (1-click reversible).
    - **Backup:** Copies native plugin into sibling `plugins_backups/<name>.backup` (timestamped on repeat, non-destructive).
    - **1-Click Restore Section:** Lists all quarantined `plugins_disabled/*.backup` folders with instant restore back to `plugins/`.
    - **Inline Plugin Controls & Manage All Modal:** Category 2 cards offer side-by-side **Disable in Agent (`.backup`)**, **Disable AIconomy Copy**, and **Backup** buttons; Category 3 cards list affected/heaviest plugins inline with 1-click disable/backup plus a **Manage All** dialog when >4 plugins are involved.

## [1.8.0] - 2026-12-16

Major modular architecture refactor, dynamic cross-editor 2x Token Burn & Duplicate Detector, and 8 newly verified official catalog integrations (111 total tools).

- **Modular Controller Architecture (`app/ui/controllers/`):** Refactored `app/ui/main_window.py` (`2,453 -> 1,186` lines) into 4 independently testable controllers (`RuntimeController`, `HealthController`, `UpdateController`, `HostController`) while preserving 100% backward-compatible public APIs, Qt signals, and widget names. Fixed latent `QFileDialog` import, `auto_heal_tool_async` 4-arg `health_done` emit, `QTimer.singleShot` receiver binding, and `_health_pending` initialization bugs.
- **Dynamic Cross-Editor 2x Token Burn & Duplicate Detector (`app/duplicate_detector.py`, `app/ui/dialogs/diagnostics.py`, `app/ui/main_window.py`):** Zero-hardcoding read-only scanner across AGY, CDX, CLD, and CUR detecting:
  1. Direct external MCP config duplicates (`mcp_config.json`, `config.toml`, `.claude.json`, `.cursor/mcp.json`) overlapping active native plugins — with 1-click `.bak` + `.aiconomy-orig.bak` syntax-validated safe cleanup (including JSON & TOML table/inline/indented-section handling).
  2. AIconomy ↔ Native plugin overlaps (by normalized server name, package/command/URL fingerprint, GitHub slug, or `SKILL.md` name) — offering "Manage via AIconomy Only" guidance or 1-click "Disable AIconomy Copy".
  3. Intra-editor 2x–4x repeated skills/MCPs and excessive active native skill bloat (`>40` skills), surfaced via a conditional top banner and dedicated **Diagnostics → Duplicates & Token Bloat** tab (100% EN/TR parity).
  - **Strict Security Boundary:** Unconditionally refuses to write to or mutate protected internal editor settings (`config.json`, `settings.json`) or native `plugins/` directories.
- **8 Newly Verified Official MCP Plugins (`assets/catalog.json` rev 163, `assets/catalog.sha256`, `app/oauth.py`, `app/plugins.py`):** Added `wordpress_mcp` (`@automattic/mcp-wordpress-remote@0.5.6`), `firebase_mcp` (`firebase-tools@15.40.0 mcp`), `canva_mcp` (OAuth), `flutter_dart_mcp` (`dart mcp-server` with native `dart.exe` precedence, Windows `.bat` wrapping, and monorepo tag guard), `coderabbit_mcp` (`https://mcp.coderabbit.ai/` OAuth), `virustotal_mcp` (OAuth), `google_maps_mcp`, and `gemini_api_docs_mcp` — all clean uninstalled defaults (`in_workspace=False`, `installed=False`, zero unpinned `@latest`). Unified `MCP_REMOTE_NPX_SPEC` to `mcp-remote@0.18.3`.

## [1.7.5] - 2026-12-15

Disciplined engineering skill packs in the Plugins library and mandatory CI/AST quality gates.

- **Official Engineering Skill Packs Added to Library (`app/catalog.py`):**
  - **Superpowers (`obra/superpowers`, v7.1.0):** 15 disciplined engineering workflow skills (`brainstorming`, `writing-plans`, `executing-plans`, `test-driven-development`, `systematic-debugging`, `verification-before-completion`, `requesting-code-review`, `receiving-code-review`, `git-worktrees`, parallel subagents).
  - **Anthropic Official Skills (`anthropics/skills`):** 20 official Anthropic agent skills (`frontend-design`, `webapp-testing`, `mcp-builder`, `skill-creator`, `pdf`/`docx`/`pptx`/`xlsx`, `doc-coauthoring`).
  - **Vercel Agent Skills (`vercel-labs/agent-skills`):** 9 official React, Next.js, web design, and optimization engineering skills.
- **Mandatory AST & CI Release Quality Gate (`.github/workflows/release.yml`, `tests/test_audit_regressions.py`, `AGENTS.md`):** Added `test_ast_static_code_quality_gate_and_skill_packs` validating every `.py` module for duplicate methods/functions/syntax errors, added repo-level engineering rules in `AGENTS.md`, and wired the full regression suite into GitHub Actions so no broken build can ever be released.
- **Fixed Windows CI Catalog SHA-256 Line-Ending Mismatch (`.gitattributes`, `app/library_catalog.py`):** Caught immediately by the new CI quality gate — `windows-latest` Git checkouts (`core.autocrlf=true`) converted `assets/catalog.json` from LF to CRLF, causing `verify_catalog_bytes()` to reject the 86-tool library manifest in packaged CI builds. Added `.gitattributes` enforcing `eol=lf` on text manifests and made `verify_catalog_bytes()` accept canonical LF-normalized bytes while still rejecting any content tampering.

## [1.7.4] - 2026-12-15

Critical hotfix resolving the disabled **Start Tools** button on startup introduced in `v1.7.2`.

- **Startup Probe & Timers Restored (`app/ui/main_window.py`):** Fixed an accidental method insertion inside `MainWindow.__init__` that detached `self.tick_timer`, `_run_initial_runtime_probe()`, `_run_env_readiness_scan()`, and startup update checks, leaving the runtime state stuck in `"probing"` (`Start Tools` disabled). Wrapped `_run_initial_runtime_probe`'s background worker in `try/finally` so the UI can never deadlock in `"probing"`, and added an end-to-end Qt event-loop startup regression test.

## [1.7.3] - 2026-12-15

Hotfix release resolving the PyInstaller `Failed to load Python DLL` error on Windows during in-app self-update relaunch.

- **Clean Self-Update Relaunch Environment (`app/updater.py`, `app/host_apps.py`):** Switched the frozen and source update relaunchers from raw `os.environ.copy()` to `clean_desktop_launch_env()`, stripping all `_MEI*` / `_PYI_*` PyInstaller variables (including `_PYI_APPLICATION_HOME_DIR` and `_PYI_PARENT_PROCESS_LEVEL`) and `_MEI` `PATH` entries in both Python and PowerShell before `Start-Process`, with a 400ms bootloader cleanup grace delay so newly updated `AIconomy.exe` instances always extract a fresh runtime cleanly.

## [1.7.2] - 2026-12-15

Patch release eliminating false `0 sessions` Unity MCP warnings and fixing Unity Bridge Auto-Heal end-to-end.

- **Preserve Live Unity Bridge on Startup (`stop_all_managed_services(..., preserve_connected_unity=True)`):** Opening AIconomy no longer kills an already-running `mcp-for-unity` server that has an active Unity Editor WebSocket session, avoiding Unity's 30-second `ReconnectTailInterval` backoff sleep so clicking **Start Tools** connects in ~1ms.
- **Smart 36s Unity Reconnect Grace Window (`probe_tool_health`, `test_tool_connection_e2e`, `MainWindow`):** When `mcp-for-unity` freshly starts while Unity Editor is open, AIconomy displays a calm `Unity connecting... (:8080)` state (no false `WARN`), automatically re-probes every 3.5s until green, and Diagnostics waits out the remaining reconnect window so E2E tests pass on the first run. Also clearly reports `Unity closed (:8080)` when Unity Editor is not running.
- **Real End-to-End Unity Auto-Heal (`Connect Unity Bridge`):** Ensures `EditorPrefs` Auto-Start & port, starts `mcp-for-unity` if offline, installs missing `com.coplaydev.unity-mcp` UPM package into the open Unity project if absent, actively polls up to 34s for a live Unity session, and never falsely reports success while `0 sessions` remain.
- **Comprehensive Version Checking & Companion Addon Sync (All 100+ Tools):**
  - Dynamic npm & PyPI package resolution now checks live registry versions for all 62 `npx` and 32 `uvx` catalog/custom tools (instead of only 9 hardcoded entries) and reads real on-disk installed versions (`uv/tools/*.dist-info`, global `npm/node_modules`, `packages-lock.json`, `plugin.json`) plus `pwilkin/trellis.cpp` releases.
  - Migrated Blender MCP from deprecated `blender-mcp` wrapper to canonical `mcp-for-blender`, added Blender `blender_mcp.py` addon protocol parity checking (`ADDON_PROTOCOL_VERSION` vs `EXPECTED_ADDON_PROTOCOL_VERSION`), surfaced outdated addon status in Setup Center & Auto-Fix, and automated `install-addon` sync whenever Blender MCP updates.

## [1.7.1] - 2026-12-15

Patch release adding a free multi-select checkbox filter in the Plugins library and fixing the GitHub Actions release workflow.

- **Multi-Select Checkbox Status Filter (Plugins):** Replaced the single-select status dropdown with a free multi-select checkbox menu (`Installed (in Tools)`, `Installed (Hidden)`, `Not downloaded (Library)`, `No API key required`, `Updates available`, plus `Clear filters`) with live counts so any combination can be toggled freely (e.g., `Installed (Hidden)` only, all installed together, or `Installed + Not downloaded`).
- **GitHub Actions Release Workflow Fix:** Updated `.github/workflows/release.yml` action commit SHAs to verified upstream releases (`actions/checkout` v7.0.1, `astral-sh/setup-uv` v10.4.2, `softprops/action-gh-release` v3.0.6), resolving the `Unable to resolve action astral-sh/setup-uv` failure in `v1.7.0`.

## [1.7.0] - 2026-12-15

Major dynamic architecture, zero-to-ready setup, TRELLIS GPU tier installer, and Unity/stdio reliability release (100% EN & TR).

### Zero-to-Ready Onboarding & Dynamic Setup Center
- **Clean Fresh Install & Startup Splash Screen:** All 100 catalog tools now start uninstalled (`in_workspace=False, installed=False`) on brand-new machines with a clean empty-workspace guide and live progress splash screen (existing user `aiconomy-state.json` preserved).
- **Dynamic Setup & Readiness Center (`SetupWizardDialog`):** Adapts automatically to detected AI coding editors (opt-in `winget` installers for `Antigravity`, `Codex`, `Claude Code`, and `Cursor`), required runtimes (`uv`, `Node.js`, `Git` filtered strictly by workspace plugins), and engine bridges (`Unity`, `Blender`, `RenderDoc`, `TRELLIS`). **Auto-Fix Missing** never installs optional desktop applications and visibly disables when all requirements are satisfied.

### TRELLIS Automatic GGUF Tier Installer & Live GPU VRAM Awareness
- **Resumable SHA-256 Verified GGUF Installer:** Native `pwilkin/trellis.cpp` + `ilintar/trellis2-gguf` installer supporting **Q4 (8GB+)**, **Q8 (12–16GB+)**, and **F16 (24GB+)** quantization tiers across **CUDA / CUDA 12 / Vulkan / ROCm** with HTTP Range resume, zip-slip protection, and automatic detection of pre-existing installs.
- **Dynamic GPU VRAM Warnings:** Resolution warnings (`512px`, `1024px`, `1536px`) evaluate the machine's actual detected VRAM rather than static assumptions; TRELLIS tray/footer VRAM controls stay hidden whenever TRELLIS is off or absent.

### Unity MCP, Blender & `stdio` Reliability Fixes
- **Canonical `unityMCP` Registration & Live Session Verification:** Switched `unity_mcp` to canonical key `"unityMCP"` (cleaning legacy `"unity-mcp"` automatically), fixed Unity EditorPrefs `Auto-Start on Load` + `HttpUrl` Registry wiring, bypassed Windows WinINet proxy on `127.0.0.1` probes via direct `http.client.HTTPConnection`, and guarded against launching bare `Unity.exe` without a valid project.
- **Automatic Corrupt `_npx` Cache Pruning & 30s Cold-Start Handshake:** Added `_prune_corrupt_npx_cache_dirs()` before `npx` diagnostics and raised package-runner (`npx`/`uvx`) stdio handshake timeout to `30s`, eliminating mid-extract `_npx` cache corruption and cold-start timeouts (e.g. `glTF-Transform MCP`).

### Fully Dynamic UI, Ports, Reports & Auto-Heal
- **Zero Static Assumptions Across UI & Core:** Client columns, newly added tool bindings, Diagnostics targets, Token Breakdown cards, Settings backup paths, and config sync summaries dynamically reflect installed/active AI editors. Kind filter, scope port labels (`Blender (:{port})`, `Local GPU (:{port})`), Diagnostics port-release bar, Settings toggles, DCC watcher, tray menu, `stop_all_managed_services`, `kill_zombie_port_process`, and Auto-Heal all resolve configured tool ports and active state dynamically.
- **Accurate Live Diagnostics Reports:** `Copy report` in Diagnostics now copies the exact live E2E table results (plus failed `stderr` details) rather than unrelated workspace tools, and omits GPU VRAM when no GPU tool is active.

## [1.6.0] - 2026-11-19

Major security hardening, keyless Browser OAuth, live protocol measurement, and modular architecture release across all 5 engineering phases.

### Zero-Plaintext Credentials, Vault PIN & Browser OAuth (Faz 1)
- **Zero-Plaintext `--mcp-exec` Native RAM Bridge:** Replaced raw API key writes in `mcp_config.json`, `.claude.json`, `.cursor/mcp.json`, and `config.toml` with a zero-extraction native `aiconomy-bridge` launcher (`<85ms` warm start, zero `_MEI*` extraction, zero GUI `.exe` lock) that decrypts secrets solely in RAM and scrubs unrelated host environment variables (`OPENAI_API_KEY`, `STRIPE_SECRET_KEY`, etc.) from child MCP processes.
- **Browser OAuth 2.1 & Official CLI Sign-In (14 Tools):** Added keyless browser OAuth authentication (`mcp-remote` OAuth 2.1 PKCE for Cloudflare, Linear, Sentry, Notion, Atlassian, Supabase, Netlify, Stripe; official CLI browser login for GitHub, GitHub Actions, Azure, Google Cloud, Snyk, Railway).
- **Optional Vault Master Passphrase (`PBKDF2-SHA256 + DPAPI`), Auto-Redaction & Kernel-Verified Pipe:** Added optional `600,000`-iteration `PBKDF2-HMAC-SHA256` + `CryptProtectData` entropy protection in `Settings > API Keys`, automatic secret redaction (`***REDACTED***`) in SQLite logs and AI troubleshooting prompts, and `UserAccessOption` + Win32 `GetNamedPipeClientProcessId` peer verification for single-secret resolution.

### Supply-Chain Armor & SHA-256 Verified Updater (Faz 2)
- **Version Pinning & `--ignore-scripts` Protection:** Pinned all `@latest` package tags across the 100-tool catalog to verified npm/PyPI versions and enforced `npm install -g --ignore-scripts` by default to prevent silent lifecycle script execution.
- **Anti-Typosquatting `Add from GitHub` Verification:** `inspect_github_repo` now inspects the repository's `package.json` / `pyproject.toml` and verifies on npm/PyPI that `repository.url` / `project_urls` points back to that exact GitHub `owner/repo`, blocking automatic `npx` / `uvx` execution when ownership mismatches.
- **Locked Official Update Channel + Mandatory SHA-256 Digest Check:** Locked self-updates strictly to `https://github.com/DoranPierst/AIconomy` and verified downloaded `AIconomy.exe` binaries byte-for-byte against the official GitHub Release `sha256` digest before replacement (deleting `.exe.new` immediately on mismatch).

### Live `tools/list` Schema Measurement & Local Port Protection (Faz 3)
- **Live MCP `tools/list` Schema Token Meter:** Queries live HTTP and `stdio` MCP servers (`initialize` + `tools/list`) to measure real tool schema footprints, caches results per `(tool_id, version, mode_index, options)`, and displays **Measured** vs **Estimated** badges plus a **Measure Live Schemas** action in `Token Usage Breakdown`.
- **Auto-Stop Local HTTP MCP Servers on Idle:** Optional security setting in `Settings > General` automatically stops local HTTP MCP servers (`:9121`, `:8080`) after 5 minutes when no AI coding editor (`Antigravity`, `Cursor`, `Claude`, `Codex`) is open.

### `nvml.dll` Zero-Subprocess VRAM, Adaptive Sleep & True Uninstall (Faz 4)
- **In-Process `nvml.dll` (`ctypes`) GPU VRAM Reader:** Replaced periodic `nvidia-smi.exe` subprocess spawns with direct in-memory `nvml.dll` `ctypes` queries (`<0.1ms` cached, `0` subprocesses).
- **Adaptive System Tray Sleep Mode:** Throttles background status polling to once every 60 seconds and pauses VRAM/DCC checks while minimized to the system tray, refreshing instantaneously when restored.
- **True Package Uninstall (`Hide from Tools Only` vs `Uninstall from PC`):** Removing an installed plugin now lets you either hide it from `Tools` or run a real disk uninstall (`npm uninstall -g`, `uv tool uninstall`, or skill folder removal) and revert its state to `Not downloaded`.

### SHA-256 Remote `catalog.json` & Modular Architecture (Faz 5)
- **SHA-256 Verified `assets/catalog.json`:** Externalized the 86-tool library catalog into `assets/catalog.json` + `assets/catalog.sha256` with offline-first loading and SHA-256 verified remote catalog refresh (`More -> Refresh remote catalog`) without requiring a new `.exe` build.
- **Modular `MainWindow` Mixins:** Extracted profile orchestration (`ProfilesMixin`) and system tray / updater / backup workflows (`TrayUpdaterMixin`) into dedicated `app/ui/mixins/` modules.

## [1.5.0] - 2026-11-19

Major feature, UX, and catalog release introducing passive runtime control, a curated 100-tool library with zero auto-downloads, interactive token share analytics, task-driven profile creation, and dynamic DPAPI key management.

### Runtime Control & Real Settings Wiring
- **Passive Startup & Locked Start/Stop Control:** AIconomy never auto-starts background servers on launch. A single bidirectional top-bar and tray button (**Start Tools** green <-> **Stop Tools** amber) locks during transitions until `psutil.wait_procs` and TCP port release checks finish cleanly.
- **100% Real CLI, Env & Disk Settings:** Removed all placeholder modes and options; wired real runtime behaviors including **Caveman** disk rule toggling and `Lite/Full/Ultra` compression directives, **Serena** `--mode` / `--port` / `--open-web-dashboard False`, **Chrome DevTools** `--headless` / `--isolated`, **Blender MCP** `BLENDER_PORT`, **ElevenLabs** `ELEVENLABS_MCP_OUTPUT_PATH`, and declarative `param_arg_flag` / `param_env_var` bindings across library tools.
- **Windows `cmd /c npx` Compatibility & API Key Guard:** Wraps `npx` stdio MCP servers with `cmd /c npx` on Windows to prevent `spawn npx ENOENT` errors in Claude Code and Cursor, flags missing required API keys (`API key missing`) instead of falsely reporting `Ready`, dims uninstalled AI clients, and adds per-tool **Reset to Defaults**.

### Token Analytics, Priority Tags & Task Profile Wizard
- **Clickable Token Usage Breakdown:** Clicking the footer token badge opens an interactive breakdown dialog showing per-client 200K context load (`AGY`, `CDX`, `CLD`, `CUR`), aligned percentage share bars, **Token Saver** vs **Capability Schema** roles, and instant inline toggles.
- **General vs. Dynamic App-Specific Scoped Tags:** Separated general cross-project tags (`Coding & LSP`, `Desktop & UI`, `Testing & QA`, `Automation`, etc.) from host-application scoped tags (`Unity: Testing & QA`, `Unity: Automation`, `Blender: 3D Modeling`, `Chrome: Testing & QA`, `Godot`, `Unreal`, `Figma`, etc.) in calm muted per-tag hues that glow only when selected.
- **`+ Create Profile` 3-Tier Task Wizard:** Organizes filters into **Advantage**, **General Tags**, and dynamic **App-Specific Rows** built from your installed plugins (click an app name like `Unity` or `Blender` to toggle its entire row at once, or pick individual sub-tags with zero cross-engine false positives).

### Curated 100-Tool Library & On-Demand Installer
- **Uninstalled 86-Tool Library + One-Click `Download & Install`:** `Tools` displays your installed workspace tools (`14` starter tools out of the box), while `Plugins` lists **86** additional Windows-compatible MCP/Skill/Rule tools in an uninstalled library state (`Not downloaded`). Clicking **Download & Install** downloads and installs the package (`npm` / `uv` / `git`) in the background with live progress and adds it to `Tools`.
- **Dynamic Windows DPAPI Vault:** `Settings > API Keys` automatically surfaces encrypted DPAPI inputs in a scrollable view for any workspace tool that supports an API key while preserving previously saved keys.

## [1.4.0] - 2026-11-19

Major public-release overhaul focused on reliability, minimalist UX, modular architecture, and 100% English + Turkish localization.

### UI & UX Redesign
- **Streamlined 3-Tab Layout:** Consolidated 5 tabs into **Tools**, **Plugins**, and **Logs**, moving API Keys, Projects, Appearance, Language, Tray behavior, and Backup/Restore into a tabbed **Settings** dialog and moving E2E tests + Stuck Port cleanup into a unified **Diagnostics** dialog.
- **Emoji-Free Minimalist Interface:** Replaced all UI emojis with crisp HiDPI `QPainter` vector icons, subtle status dots (`StatusBadgeWidget`), custom `ToggleSwitch` controls, and anti-aliased chevron dropdown arrows across Dark and Light themes.
- **Unified Profile Selector:** Replaced redundant quick-preset buttons with a single top-bar **Profile** dropdown covering built-in profiles (`Unity & Shader`, `3D Assets`, `Web`, `Minimal`) and user-saved custom profiles, plus a **Manage Profiles** dialog with JSON export/import.
- **Cleaner 6-Column Tools Matrix:** Removed the non-live Usage column, added clickable inline update pills (`v1.0.8 -> v2.3.0`), double-click detail view, right-click context menu, and a dismissible first-run welcome banner with neutral out-of-the-box defaults.
- **Localized System Tray:** Added full English/Turkish tray menu translation and a configurable **Minimize to system tray on close** preference.

### Reliability, Safety & Architecture
- **Managed-Only Process Control:** Stopping Unity MCP or Serena now targets only explicitly managed executables and command lines instead of killing arbitrary services on port `:8080` or `:9121`.
- **Serialized Atomic Config Sync:** Debounced background config writer with an in-process lock, atomic temp-file writes, no-op skipping, and automatic `.bak` backups before any change.
- **Reliable Single-Instance IPC:** Replaced window-title lookup with `QLocalServer` + per-session named mutex so second launches focus the existing window regardless of UI language.
- **Non-Blocking Background Workers & Thread Safety:** Moved `nvidia-smi` VRAM polling and DCC detection off the UI thread, guarded concurrent scans, and isolated worker threads with deep-copy snapshots and Qt signal delivery.
- **Windows AppData Storage & Non-Destructive Migration:** Stores state, SQLite logs, and DPAPI key vault in `%LOCALAPPDATA%\AIconomy\data` (`aiconomy-state.json`, `aiconomy.db`, `aiconomy-vault.dpapi.json`), with automatic one-time migration from legacy filenames and optional `portable.txt` opt-in.
- **Modular Codebase:** Split `app/system_ops.py` into `processes`, `host_apps`, `mcp_config`, `plugins`, and `diagnostics`, and split `app/main_window.py` into `app/ui/{theme,icons,widgets,workers,main_window}`, `app/ui/tabs/*`, and `app/ui/dialogs/*`.

### Localization & Repo Hygiene
- **100% English & Turkish Parity:** Removed 6 incomplete machine-translated languages and verified exact 1:1 key parity across all UI tabs, dialogs, backend status/error messages, catalog descriptions, and 94 Blender skill entries.
- **Tag-Only Release Workflow:** Updated `.github/workflows/release.yml` to build and publish releases exclusively on `v*` tags and `workflow_dispatch`.
- **Encrypted Windows DPAPI Vault:** Stores API credentials encrypted at rest via Windows `CryptProtectData`.

## [1.3.0 - 1.3.3] - 2026-11-18

- Rebranded from legacy name to **AIconomy** with new transparent vector-style `.ico` / `.png` icon and explicit Windows `AppUserModelID`.
- Added in-app GitHub Releases self-updater and standalone PyInstaller `.exe` packaging.

## [1.0.0 - 1.2.x] - 2026-11-17

- Initial PySide6 desktop manager for MCP servers, AI client config sync (`AGY`, `CDX`, `CLD`, `CUR`), 94 Blender skills toggle manager, SQLite diagnostic logs, and Windows DPAPI API key vault.
