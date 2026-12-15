# AIconomy — Engineering Discipline & Quality Gates

All contributors and AI agents modifying this repository MUST follow these non-negotiable engineering rules:

1. **Plan & Scope Before Editing:** Read the surrounding functions completely before patching. Never use short, ambiguous string-replacement targets that could match multiple blocks (especially inside large files like `app/ui/main_window.py`).
2. **Modular, Scalable Design:** Keep new business logic in dedicated, unit-testable modules under `app/` (`processes.py`, `plugins.py`, `diagnostics.py`, `auto_heal.py`, `environment.py`, `updater.py`, etc.) rather than growing UI classes into God-classes.
3. **Zero Static / Hardcoded Assumptions:** Ports, paths, GPU VRAM thresholds, tool counts, installed clients, and versions must always be derived dynamically from runtime state, config files, or live probes.
4. **Full EN & TR Parity:** Every user-visible string added to `app/i18n.py` or `app/catalog.py` must be added to both English (`en`) and Turkish (`tr`).
5. **Mandatory Pre-Commit & Pre-Release Verification:**
   - Review `git diff` completely before every commit (verify no duplicated methods, unintended replacements, or stray edits).
   - Run the full regression suite (`uv run python -m unittest tests/test_audit_regressions.py -v`), including the AST static quality gate (`test_ast_static_code_quality_gate`) and the Qt startup event-loop test.
   - Never tag or publish a GitHub Release without 100% passing tests; `.github/workflows/release.yml` enforces the full test suite before building and uploading `AIconomy.exe`.
6. **Security & Isolation:** Never write plaintext secrets to MCP config files; always strip PyInstaller `_MEI*` / `_PYI_*` environment variables via `clean_desktop_launch_env()` before spawning external apps or updater relaunchers.
