"""Dialog windows for AIconomy."""
from __future__ import annotations

from .add_repo import AddRepoDialog
from .app_update import AppUpdateDialog
from .blender_skills import BlenderSkillsDialog
from .diagnostics import DiagnosticsDialog
from .manage_profiles import ManageProfilesDialog
from .profile_wizard import ProfileWizardDialog
from .settings import SettingsDialog
from .setup_wizard import SetupWizardDialog
from .skill_pack import SkillPackDialog
from .token_breakdown import TokenBreakdownDialog
from .tool_info import ToolInfoDialog
from .tool_settings import ToolGearDialog
from .trellis_install import TrellisInstallerDialog

__all__ = [
    "AddRepoDialog",
    "AppUpdateDialog",
    "BlenderSkillsDialog",
    "DiagnosticsDialog",
    "ManageProfilesDialog",
    "ProfileWizardDialog",
    "SettingsDialog",
    "SetupWizardDialog",
    "SkillPackDialog",
    "TokenBreakdownDialog",
    "ToolGearDialog",
    "ToolInfoDialog",
    "TrellisInstallerDialog",
]
