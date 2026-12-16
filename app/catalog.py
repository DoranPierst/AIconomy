"""Built-in tool catalog, 94 Blender skills, project scopes, and starter profiles (100% EN & TR, emoji-free)."""
from __future__ import annotations

import pathlib
import time
from dataclasses import dataclass, field
from typing import Any

from .i18n import tr
from .library_catalog import _TR_LIBRARY_TEXT, build_library_catalog, load_catalog_document

BLENDER_SKILLS_94: list[str] = [
    "analog-found-footage-horror", "animation", "anime-style", "apocalypse-worlds", "archviz", "asset-optimization",
    "biome-worlds", "blender-director", "blender-modeler", "body-horror-style", "brutalist-mood", "camera-cinematography",
    "cartoon-style", "character-archetypes", "character-artist", "chibi-style", "cloth-sim", "collision-proxy",
    "comic-book-style", "compositing", "cosmic-eldritch-horror", "cozy-wholesome-mood", "creature-artist", "dark-gritty-mood",
    "dream-surreal-mood", "dream-weirdcore-style", "environment-artist", "export-pipeline", "fantasy-worlds", "folk-horror-style",
    "frutiger-aero-style", "genre-action-combat", "genre-card-party-idle", "genre-metroidvania-roguelike", "genre-narrative-vn", "genre-open-world-sandbox",
    "genre-puzzle-platformer", "genre-racing-sports", "genre-rpg", "genre-shooter", "genre-soulslike", "genre-stealth",
    "genre-strategy-sim", "genre-survival", "geometry-nodes", "godot-export", "hair-groom", "hand-painted-style",
    "hard-surface", "hd-2d-style", "historical-worlds", "horror-style", "indie-horror-aesthetics", "isometric-style",
    "lighting", "liminal-space-style", "lod-pipeline", "lookdev", "lowpoly-style", "manga-style",
    "mascot-puppet-horror", "materials", "minimalist-style", "neon-retrofuturism", "noir-style", "painterly-style",
    "physics-sim", "pixel-art-style", "procedural-modeling", "prop-artist", "psx-horror-style", "qa-review",
    "realistic-style", "rendering", "retopology", "retro-16bit-style", "retro-8bit-style", "rigging",
    "scene-assembly", "sci-fi-punk-worlds", "sculpting", "set-dressing", "stop-motion-craft-style", "stylized-style",
    "texture-workflow", "unity-export", "unreal-export", "uv-workflow", "vector-style", "vegetation-artist",
    "vehicle-artist", "vfx-fx", "visual-console-eras", "voxel-style",
]

# Neutral general-purpose default 3D skills (no genre bias for public releases)
BLENDER_SKILL_INDEX_TOKENS: int = 60

DEFAULT_ACTIVE_BLENDER_SKILLS: list[str] = [
    "blender-director",
    "blender-modeler",
    "hard-surface",
    "prop-artist",
    "uv-workflow",
    "materials",
    "lighting",
    "asset-optimization",
    "export-pipeline",
    "unity-export",
]

AI_CLIENTS: list[tuple[str, str]] = [
    ("AGY", "Google Antigravity"),
    ("CDX", "OpenAI Codex"),
    ("CLD", "Claude Code"),
    ("CUR", "Cursor"),
]

TOOL_KINDS: tuple[str, ...] = ("http", "stdio", "skill_pack", "rule", "cli")

BENEFIT_TAG_IDS: tuple[str, ...] = ("token_saver", "free_local")

GENERAL_TAG_IDS: tuple[str, ...] = (
    "coding_lsp",
    "desktop_ui",
    "git_repo",
    "web_browser",
    "docs_search",
    "modeling_3d",
    "style_3d",
    "shader_gpu",
    "audio_sfx",
    "design_ui",
    "database",
    "cloud_devops",
    "security",
    "testing_qa",
    "automation",
)

APP_SCOPE_IDS: tuple[str, ...] = (
    "unity",
    "blender",
    "chrome",
    "godot",
    "unreal",
    "figma",
    "blockbench",
    "docker",
    "obsidian",
    "notion",
    "jupyter",
)

SCOPED_APP_TAG_IDS: tuple[str, ...] = (
    "unity:automation",
    "unity:testing_qa",
    "unity:coding_lsp",
    "unity:shader_gpu",
    "blender:modeling_3d",
    "blender:style_3d",
    "chrome:testing_qa",
    "godot:modeling_3d",
    "godot:automation",
    "unreal:modeling_3d",
    "unreal:shader_gpu",
    "figma:design_ui",
    "blockbench:modeling_3d",
    "blockbench:style_3d",
    "docker:automation",
    "obsidian:docs_search",
    "notion:docs_search",
    "notion:automation",
    "jupyter:coding_lsp",
)

ALL_TAG_IDS: tuple[str, ...] = BENEFIT_TAG_IDS + GENERAL_TAG_IDS + SCOPED_APP_TAG_IDS

LIBRARY_CATEGORY_IDS: tuple[str, ...] = (
    "coding_dev",
    "git_vcs",
    "web_browser",
    "database_data",
    "cloud_devops",
    "game_3d",
    "design_ui",
    "productivity_docs",
    "security_qa",
    "ai_memory",
)

BLENDER_SKILL_GROUP_IDS: tuple[str, ...] = (
    "modeling",
    "uv_material",
    "lighting_render",
    "rig_anim_sim",
    "horror_mood",
    "engine_export",
)

_MODELING_SKILLS = frozenset(
    {
        "blender-director",
        "blender-modeler",
        "hard-surface",
        "prop-artist",
        "character-artist",
        "character-archetypes",
        "creature-artist",
        "environment-artist",
        "vegetation-artist",
        "vehicle-artist",
        "sculpting",
        "retopology",
        "geometry-nodes",
        "procedural-modeling",
        "archviz",
        "scene-assembly",
        "set-dressing",
    }
)
_LIGHTING_RENDER_SKILLS = frozenset({"lighting", "camera-cinematography", "rendering", "compositing"})
_RIG_ANIM_SIM_SKILLS = frozenset({"rigging", "animation", "cloth-sim", "hair-groom", "physics-sim", "vfx-fx"})
_HORROR_MOOD_SKILLS = frozenset(
    {
        "analog-found-footage-horror",
        "body-horror-style",
        "cosmic-eldritch-horror",
        "folk-horror-style",
        "horror-style",
        "indie-horror-aesthetics",
        "liminal-space-style",
        "mascot-puppet-horror",
        "psx-horror-style",
        "brutalist-mood",
        "cozy-wholesome-mood",
        "dark-gritty-mood",
        "dream-surreal-mood",
        "dream-weirdcore-style",
        "apocalypse-worlds",
        "biome-worlds",
        "fantasy-worlds",
        "historical-worlds",
        "sci-fi-punk-worlds",
    }
)
_ENGINE_EXPORT_SKILLS = frozenset(
    {
        "asset-optimization",
        "collision-proxy",
        "export-pipeline",
        "godot-export",
        "lod-pipeline",
        "qa-review",
        "unity-export",
        "unreal-export",
    }
)


def is_benefit_tag(tag_id: str) -> bool:
    return tag_id in BENEFIT_TAG_IDS


def split_scoped_tag(tag_id: str) -> tuple[str, str]:
    """Split 'app_id:sub_tag' into ('app_id', 'sub_tag'), or ('', tag_id) for general tags."""
    if ":" in tag_id:
        app_id, sub_id = tag_id.split(":", 1)
        return app_id, sub_id
    return "", tag_id


def app_scope_label(app_id: str, lang: str = "en") -> str:
    return tr(lang, f"tag_app_{app_id}")


def tag_sub_label(tag_id: str, lang: str = "en") -> str:
    """Return only the capability label part (e.g. 'Test & Kalite' for 'unity:testing_qa')."""
    _app_id, sub_id = split_scoped_tag(tag_id)
    return tr(lang, f"tag_{sub_id}")


def tag_label(tag_id: str, lang: str = "en") -> str:
    app_id, sub_id = split_scoped_tag(tag_id)
    if app_id:
        return f"{app_scope_label(app_id, lang)}: {tr(lang, f'tag_{sub_id}')}"
    return tr(lang, f"tag_{sub_id}")


def category_label(cat_id: str, lang: str = "en") -> str:
    return tr(lang, f"cat_{cat_id}")


def blender_skill_group(skill_name: str) -> str:
    if skill_name in _MODELING_SKILLS:
        return "modeling"
    if skill_name in _LIGHTING_RENDER_SKILLS:
        return "lighting_render"
    if skill_name in _RIG_ANIM_SIM_SKILLS:
        return "rig_anim_sim"
    if skill_name in _HORROR_MOOD_SKILLS:
        return "horror_mood"
    if skill_name in _ENGINE_EXPORT_SKILLS or skill_name.startswith("genre-"):
        return "engine_export"
    return "uv_material"


def blender_group_label(group_id: str, lang: str = "en") -> str:
    return tr(lang, f"skgrp_{group_id}")


def recommended_blender_skills_for_tags(selected_tags: set[str]) -> set[str]:
    """Build a focused subset of Blender skills matching the user's selected task tags."""
    chosen: set[str] = set()
    has_mod = bool(selected_tags & {"modeling_3d", "blender:modeling_3d"})
    has_sty = bool(selected_tags & {"style_3d", "blender:style_3d"})
    has_uni = any(tg == "unity" or tg.startswith("unity:") for tg in selected_tags)
    has_shd = bool(selected_tags & {"shader_gpu", "unity:shader_gpu", "unreal:shader_gpu"})
    if has_mod:
        chosen.update(DEFAULT_ACTIVE_BLENDER_SKILLS)
    if has_sty:
        chosen.update(
            {
                "blender-director",
                "uv-workflow",
                "materials",
                "texture-workflow",
                "lookdev",
                "lighting",
                "stylized-style",
                "lowpoly-style",
            }
        )
    if has_uni and (has_mod or has_sty):
        chosen.update({"unity-export", "export-pipeline", "asset-optimization", "collision-proxy", "lod-pipeline"})
    if has_shd and (has_mod or has_sty):
        chosen.update({"materials", "lighting", "rendering", "lookdev"})
    return chosen if chosen else set(DEFAULT_ACTIVE_BLENDER_SKILLS)

_LEGACY_KIND_MAP: dict[str, str] = {
    "http": "http",
    "http servis": "http",
    "stdio": "stdio",
    "stdio mcp": "stdio",
    "skill_pack": "skill_pack",
    "skill paketi": "skill_pack",
    "skill pack": "skill_pack",
    "rule": "rule",
    "skill / kural": "rule",
    "cli": "cli",
    "cli / gpu": "cli",
}


def normalize_tool_kind(raw_kind: str) -> str:
    return _LEGACY_KIND_MAP.get((raw_kind or "").strip().lower(), "stdio")


def tool_kind_label(kind: str, lang: str = "en") -> str:
    code = normalize_tool_kind(kind)
    return tr(lang, f"kind_{code}")


_UNITY_PROJ_DETECT_CACHE: tuple[tuple[str, int], float, pathlib.Path | None] | None = None


def _detect_local_unity_project() -> pathlib.Path | None:
    global _UNITY_PROJ_DETECT_CACHE
    home = pathlib.Path.home()
    discover_fn: Any = None
    try:
        from .environment import discover_unity_hub_projects

        discover_fn = discover_unity_hub_projects
    except Exception:
        discover_fn = None

    cache_key = (str(home), id(discover_fn))
    now = time.monotonic()
    if _UNITY_PROJ_DETECT_CACHE is not None:
        prev_key, prev_ts, prev_val = _UNITY_PROJ_DETECT_CACHE
        if prev_key == cache_key and (now - prev_ts) < 10.0:
            return prev_val

    found: pathlib.Path | None = None
    if discover_fn is not None:
        try:
            hub_projs = discover_fn()
            if hub_projs:
                found = hub_projs[0]
        except Exception:
            found = None

    if found is None:
        for base_dir in [
            home / "Desktop",
            home / "Documents",
            home / "Projects",
            home / "Unity",
        ]:
            if base_dir.is_dir():
                for child in base_dir.iterdir():
                    if not child.is_dir():
                        continue
                    nested = child / child.name
                    if (nested / "Packages" / "manifest.json").is_file():
                        found = nested
                        break
                    if (child / "Packages" / "manifest.json").is_file():
                        found = child
                        break
            if found is not None:
                break

    _UNITY_PROJ_DETECT_CACHE = (cache_key, now, found)
    return found


def _detect_local_trellis_dir() -> str:
    candidates = [
        pathlib.Path.home() / "Trellis",
        pathlib.Path("C:/Trellis"),
        pathlib.Path("D:/Trellis"),
    ]
    for c in candidates:
        if c.is_dir():
            return str(c)
    return str(pathlib.Path.home() / "Trellis")


def default_projects_map() -> dict[str, str]:
    projs: dict[str, str] = {}
    detected = _detect_local_unity_project()
    if detected is not None:
        projs[detected.name] = str(detected)
    return projs


@dataclass
class CheckOption:
    key: str
    label: str
    enabled: bool = False
    help_text: str = ""


@dataclass
class ToolSpec:
    id: str
    name: str
    kind: str  # http | stdio | skill_pack | rule | cli
    version: str
    repo_url: str
    schema_tokens: int
    summary: str = ""
    details: str = ""
    when_to_use: str = ""
    latest_version: str = ""
    has_update: bool = False
    release_notes_url: str = ""
    enabled: bool = False
    clients: dict[str, bool] = field(default_factory=lambda: {"AGY": True, "CDX": True, "CLD": False, "CUR": False})
    scope_selectable: bool = True
    project_scope: str = "GLOBAL"
    fixed_location_label: str = ""
    live_location_detail: str = ""
    modes: list[str] = field(default_factory=list)
    mode_index: int = 0
    has_gear: bool = False
    gear_kind: str = "standard"  # standard | skills94 | skill_pack
    disabled_subskills: list[str] = field(default_factory=list)
    port: int | None = None
    health_url: str | None = None
    param_label: str = ""
    param_value: str = ""
    param_help: str = ""
    param_arg_flag: str = ""
    param_env_var: str = ""
    vault_key_name: str = ""
    vault_key_required: bool = False
    vault_key_desc: str = ""
    auth_mode: str = "key"  # key | oauth
    in_workspace: bool = True
    installed: bool = True
    category: str = "coding_dev"
    install_cmd: str = ""
    mcp_server_key: str = ""
    mcp_command: str = ""
    mcp_args: list[str] = field(default_factory=list)
    ai_question_hint: str = ""
    tags: list[str] = field(default_factory=list)
    options: list[CheckOption] = field(default_factory=list)
    last_ping: str = "Disabled"
    last_latency_ms: int = -1
    health_state: str = "off"  # ok | warn | error | idle | off


def build_default_catalog(data_dir: pathlib.Path | None = None) -> list[ToolSpec]:
    u_proj = _detect_local_unity_project()
    u_path = str(u_proj) if u_proj else ""
    u_parent = str(u_proj.parent) if u_proj else ""
    u_audio = str(u_proj / "Assets" / "Audio") if u_proj else ""
    t_dir = _detect_local_trellis_dir()

    starter_tools = [
        ToolSpec(
            id="blender_skills",
            name="Blender Skills",
            category="game_3d",
            kind="skill_pack",
            version="v1.3.0",
            repo_url="https://github.com/arjun988/blender-skills",
            schema_tokens=len(BLENDER_SKILLS_94) * BLENDER_SKILL_INDEX_TOKENS,
            summary="Exclusively for Blender: 94 specialist SKILL.md guides (modeling, UV, materials, lighting, engine export).",
            details="Teaches AI coding agents clean topology, hard-surface rules, PBR shading, lighting, and Unity/Unreal/Godot export standards. Use Configure to enable only the skills needed right now and save context tokens.",
            when_to_use="Enable while creating 3D assets, scenes, or materials in Blender; disable for pure software or web projects.",
            enabled=False,
            clients={"AGY": True, "CDX": True, "CLD": False, "CUR": False},
            scope_selectable=True,
            project_scope="GLOBAL",
            has_gear=True,
            gear_kind="skills94",
            install_cmd="git clone https://github.com/arjun988/blender-skills.git",
            tags=["blender:modeling_3d", "blender:style_3d", "free_local"],
        ),
        ToolSpec(
            id="bla",
            name="BLA (Blind LLM Agents)",
            category="security_qa",
            kind="stdio",
            version="v3.5.2",
            repo_url="https://github.com/qybaihe/bla",
            schema_tokens=3800,
            summary="Protects shipped web apps and bundles against automated AI reverse engineering.",
            details="Adds honey source maps, SHA-256 sibling file sealing, and agent-resistant directives to compiled bundles without slowing down runtime performance.",
            when_to_use="Enable when hardening a production web build; keep disabled during normal local development.",
            enabled=False,
            clients={"AGY": True, "CDX": False, "CLD": False, "CUR": False},
            scope_selectable=True,
            project_scope="GLOBAL",
            has_gear=False,
            install_cmd="npm install -g bla-agents@3.5.2",
            mcp_server_key="bla-agents",
            mcp_command="npx",
            mcp_args=["-y", "bla-agents@3.5.2", "mcp"],
            tags=["security", "web_browser", "free_local"],
        ),
        ToolSpec(
            id="caveman",
            name="Caveman",
            category="ai_memory",
            kind="rule",
            version="v1.4.1",
            repo_url="https://github.com/JuliusBrussee/caveman",
            schema_tokens=200,
            summary="Output-token reduction rule cutting verbose filler by 35% to 75% without reducing code quality.",
            details="Keeps AI responses concise and technical while preserving full code accuracy. Toggling off moves the skill out of active skills; changing mode updates the active compression directive on disk.",
            when_to_use="Safe to keep enabled most of the time. Switch to Lite or disable when writing long-form documentation.",
            enabled=False,
            clients={"AGY": True, "CDX": True, "CLD": True, "CUR": True},
            scope_selectable=True,
            project_scope="GLOBAL",
            modes=["Lite (-35%)", "Full (-65%)", "Ultra (-75%)"],
            mode_index=1,
            has_gear=True,
            install_cmd="git clone https://github.com/JuliusBrussee/caveman.git",
            tags=["token_saver", "coding_lsp", "free_local"],
        ),
        ToolSpec(
            id="superpowers",
            name="Superpowers (Engineering Skills)",
            category="coding_dev",
            kind="skill_pack",
            version="v7.1.0",
            repo_url="https://github.com/obra/superpowers",
            schema_tokens=675,
            summary="15 disciplined software engineering skills: brainstorming, planning, TDD, systematic debugging, code review, and verification.",
            details="Open-source agentic engineering methodology (obra/superpowers). Guides AI agents to plan before coding, write tests first (TDD), debug systematically, and verify changes before declaring completion across AGY, Codex, Claude Code, and Cursor.",
            when_to_use="Enable on coding and architecture projects to enforce disciplined planning, TDD, and verification; disable for pure 3D/creative work to save tokens.",
            enabled=False,
            clients={"AGY": True, "CDX": True, "CLD": True, "CUR": True},
            scope_selectable=True,
            project_scope="GLOBAL",
            has_gear=True,
            gear_kind="skill_pack",
            install_cmd="git clone https://github.com/obra/superpowers.git",
            tags=["coding_lsp", "security", "free_local"],
        ),
        ToolSpec(
            id="anthropic_skills",
            name="Anthropic Official Skills",
            category="ai_memory",
            kind="skill_pack",
            version="v1.0.0",
            repo_url="https://github.com/anthropics/skills",
            schema_tokens=900,
            summary="20 official Anthropic agent skills covering frontend design, webapp testing, MCP builder, skill creator, and office docs (PDF/DOCX/PPTX/XLSX).",
            details="Official public repository of Agent Skills from Anthropic (anthropics/skills). Mirrors SKILL.md modules cleanly into active AI client skill directories with global or project scope.",
            when_to_use="Enable when building web UIs, testing web apps, authoring MCP servers/skills, or generating structured documents.",
            enabled=False,
            clients={"AGY": True, "CDX": True, "CLD": True, "CUR": True},
            scope_selectable=True,
            project_scope="GLOBAL",
            has_gear=True,
            gear_kind="skill_pack",
            install_cmd="git clone https://github.com/anthropics/skills.git",
            tags=["coding_lsp", "web_browser", "free_local"],
        ),
        ToolSpec(
            id="vercel_agent_skills",
            name="Vercel Agent Skills",
            category="web_browser",
            kind="skill_pack",
            version="v1.0.0",
            repo_url="https://github.com/vercel-labs/agent-skills",
            schema_tokens=405,
            summary="9 official Vercel engineering skills: React best practices, composition patterns, web design guidelines, React Native, and optimization.",
            details="Official collection of frontend and full-stack engineering skills from Vercel Labs (vercel-labs/agent-skills) for clean, scalable React, Next.js, and web architecture.",
            when_to_use="Enable on React, Next.js, TypeScript, or web frontend projects; disable on non-web projects.",
            enabled=False,
            clients={"AGY": True, "CDX": True, "CLD": True, "CUR": True},
            scope_selectable=True,
            project_scope="GLOBAL",
            has_gear=True,
            gear_kind="skill_pack",
            install_cmd="git clone https://github.com/vercel-labs/agent-skills.git",
            tags=["web_browser", "coding_lsp", "free_local"],
        ),
        ToolSpec(
            id="serena",
            name="Serena",
            category="coding_dev",
            kind="http",
            version="v0.9.2",
            repo_url="https://github.com/oraios/serena",
            schema_tokens=4200,
            summary="LSP-powered semantic code navigation and symbol search for large codebases.",
            details="Finds symbol definitions, references, and classes via Language Server Protocol instead of loading entire source files into context, saving tokens and speeding up refactoring.",
            when_to_use="Enable on medium or large codebases (Unity C#, Python, TypeScript); disable for single-file scripts.",
            enabled=False,
            clients={"AGY": True, "CDX": True, "CLD": False, "CUR": False},
            scope_selectable=True,
            project_scope="GLOBAL",
            modes=["Read-only (Planning)", "Editing enabled"],
            mode_index=0,
            has_gear=True,
            port=9121,
            param_label="LSP Server Port",
            param_value="9121",
            param_help="Local HTTP port for Serena MCP server (default: 9121).",
            install_cmd="uv tool install serena-agent",
            mcp_server_key="serena",
            tags=["coding_lsp", "token_saver", "desktop_ui"],
            options=[
                CheckOption(
                    "no_dashboard",
                    "Keep web dashboard closed (--open-web-dashboard false)",
                    True,
                    "ON: Passes --open-web-dashboard False and --enable-gui-log-window False when launching Serena.\nOFF: Allows Serena to open its local browser dashboard on launch.",
                ),
            ],
        ),
        ToolSpec(
            id="unity_mcp",
            name="Unity MCP",
            category="game_3d",
            kind="http",
            version="v2.2.0",
            repo_url="https://github.com/CoplayDev/unity-mcp",
            schema_tokens=4600,
            summary="Works exclusively inside an open Unity Editor: inspects and edits scenes, prefabs, materials, and components.",
            details="Communicates over a local HTTP bridge (:8080) with the MCP for Unity Editor package so agents can inspect hierarchies, edit GameObjects, read console errors, and automate scene setup.",
            when_to_use="Enable when Unity Editor is open and you want scene/editor automation; disable when Unity is closed to save ~4.6K schema tokens.",
            enabled=False,
            clients={"AGY": True, "CDX": True, "CLD": False, "CUR": False},
            scope_selectable=True,
            project_scope="GLOBAL",
            has_gear=True,
            port=8080,
            param_label="Unity HTTP Port",
            param_value="8080",
            param_help="Local HTTP port matching the MCP for Unity window inside Unity Editor (default: 8080).",
            install_cmd="uv tool install --python 3.12 mcpforunityserver",
            mcp_server_key="unityMCP",
            tags=["unity:automation", "free_local"],
        ),
        ToolSpec(
            id="unity_pipeline",
            name="Unity Pipeline",
            category="game_3d",
            kind="cli",
            version="v0.8.0-exp.1",
            repo_url="https://docs.unity3d.com/",
            schema_tokens=900,
            summary="Exclusively for Unity 6 projects: fast background C# method-reload, compilation, test execution, and Play verification.",
            details="Uses Unity's pipeline automation CLI to reload modified C# methods without full Domain Reload stalls and capture background camera screenshots.",
            when_to_use="Enable during active C# iteration in Unity 6 projects; disable for non-Unity work.",
            enabled=False,
            clients={"AGY": True, "CDX": True, "CLD": False, "CUR": False},
            scope_selectable=True,
            project_scope="GLOBAL",
            has_gear=True,
            param_label="Unity Project Path",
            param_value=u_path,
            param_help="Root directory of your Unity project (containing Assets and Packages).",
            tags=["unity:testing_qa", "unity:coding_lsp", "free_local"],
        ),
        ToolSpec(
            id="renderdoc_mcp",
            name="RenderDoc MCP",
            category="game_3d",
            kind="stdio",
            version="v0.2.7",
            repo_url="https://github.com/Linkingooo/renderdoc-mcp",
            schema_tokens=2900,
            summary="Inspects RenderDoc (.rdc) frame captures for draw calls, HLSL shaders, CBuffers, and GPU bottlenecks.",
            details="Allows AI agents to read real GPU pipeline state, constant buffer values, depth/normal passes, and draw-call bottlenecks directly from .rdc captures.",
            when_to_use="Enable only when debugging graphics, custom shaders (HLSL/URP/HDRP), or draw-call performance.",
            enabled=False,
            clients={"AGY": True, "CDX": True, "CLD": False, "CUR": False},
            scope_selectable=True,
            project_scope="GLOBAL",
            has_gear=True,
            param_label="Default .rdc Folder",
            param_value=u_parent,
            param_help="Default directory where your RenderDoc frame capture (.rdc) files are saved.",
            param_env_var="RENDERDOC_CAPTURE_DIR",
            install_cmd="uvx renderdoc-mcp==0.2.7",
            mcp_server_key="renderdoc-mcp",
            mcp_command="uvx",
            mcp_args=["renderdoc-mcp==0.2.7"],
            tags=["shader_gpu", "unity:shader_gpu", "free_local"],
        ),
        ToolSpec(
            id="blender_mcp",
            name="Blender MCP",
            category="game_3d",
            kind="stdio",
            version="v2.6.6",
            repo_url="https://github.com/ahujasid/mcp-for-blender",
            schema_tokens=2800,
            summary="Works exclusively with an open Blender session over socket (:9876) for live 3D modeling and scene editing.",
            details="Runs bpy commands inside an open Blender scene for modeling, UV unwrapping, material assignment, camera/light setup, and optional PolyHaven asset import.",
            when_to_use="Enable while Blender is open and you want live scene manipulation; disable when Blender is closed.",
            enabled=False,
            clients={"AGY": True, "CDX": True, "CLD": False, "CUR": False},
            scope_selectable=False,
            fixed_location_label="fixed_blender",
            has_gear=True,
            port=9876,
            param_label="Blender Socket Port",
            param_value="9876",
            param_help="Local TCP port configured in the BlenderMCP add-on panel (default: 9876; passed via BLENDER_PORT when customized).",
            install_cmd="uvx mcp-for-blender==2.6.6",
            mcp_server_key="blender",
            mcp_command="uvx",
            mcp_args=["mcp-for-blender==2.6.6"],
            tags=["blender:modeling_3d", "free_local"],
        ),
        ToolSpec(
            id="trellis",
            name="TRELLIS (local GPU)",
            category="game_3d",
            kind="cli",
            version="v0.8.1",
            repo_url="https://github.com/pwilkin/trellis.cpp",
            schema_tokens=1100,
            summary="Local 3D .glb generator (trellis.cpp): supports 8GB (Q4), 12-16GB (Q8), and 24GB+ (F16) VRAM via CUDA or Vulkan.",
            details="Native GGML/C++ port of Microsoft TRELLIS.2 — requires zero Python or CUDA Toolkit setup. Download from the Plugins library by picking your GPU VRAM tier: Q4 (~6.1 GB, 8 GB+ VRAM), Q8 (~9.3 GB, 12–16 GB+ VRAM), or F16 (~15.3 GB, 24 GB+ VRAM). Because weights are large (6–16 GB), initial setup takes several minutes and is fully resumable with SHA-256 verification.",
            when_to_use="Enable when generating local 3D meshes from images; disable and free VRAM when running heavy game engines.",
            enabled=False,
            clients={"AGY": True, "CDX": True, "CLD": False, "CUR": False},
            scope_selectable=False,
            fixed_location_label="fixed_local_gpu",
            modes=["512px Resolution (Fast / Low VRAM)", "1024px Resolution (Balanced / 16 GB)", "1536px Resolution (Ultra / 24 GB+ only)"],
            mode_index=1,
            has_gear=True,
            port=8790,
            health_url="http://127.0.0.1:8790/health",
            param_label="TRELLIS Install Folder",
            param_value=t_dir,
            param_help="Local installation directory containing TRELLIS runtime and GGUF model weights (Q4 8GB+ / Q8 12-16GB+ / F16 24GB+).",
            tags=["modeling_3d", "free_local"],
        ),
        ToolSpec(
            id="gltf_transform",
            name="glTF-Transform MCP",
            category="game_3d",
            kind="stdio",
            version="v0.0.1-beta.6",
            repo_url="https://github.com/GeoLibra/3d-asset-processing-mcp",
            schema_tokens=2100,
            summary="Optimizes .glb/.gltf 3D models (decimation, vertex welding, texture resize) without opening Blender.",
            details="Processes high-poly generated or exported meshes to fit game-engine budgets using weld, prune, simplify, and texture downscaling.",
            when_to_use="Enable when preparing 3D assets for import into a game engine; keep disabled otherwise.",
            enabled=False,
            clients={"AGY": True, "CDX": True, "CLD": False, "CUR": False},
            scope_selectable=True,
            project_scope="GLOBAL",
            has_gear=False,
            install_cmd="npx -y 3d-asset-processing-mcp@0.0.1-beta.6",
            mcp_server_key="3d-asset-processing",
            mcp_command="npx",
            mcp_args=["-y", "3d-asset-processing-mcp@0.0.1-beta.6"],
            tags=["modeling_3d", "free_local"],
        ),
        ToolSpec(
            id="elevenlabs_mcp",
            name="ElevenLabs MCP",
            category="game_3d",
            kind="stdio",
            version="v0.12.2",
            repo_url="https://github.com/elevenlabs/elevenlabs-mcp",
            schema_tokens=2600,
            summary="Generates sound effects (SFX), ambient audio, and voice lines from text prompts.",
            details="Creates game audio, footsteps, UI feedback sounds, ambience, and dialogue via ElevenLabs API. Requires ELEVENLABS_API_KEY in Settings > API Keys.",
            when_to_use="Enable when producing SFX or voice assets; disable afterward to save schema tokens and API credits.",
            enabled=False,
            clients={"AGY": True, "CDX": False, "CLD": False, "CUR": False},
            scope_selectable=True,
            project_scope="GLOBAL",
            has_gear=True,
            param_label="Audio Output Folder",
            param_value=u_audio,
            param_help="Directory passed via ELEVENLABS_MCP_OUTPUT_PATH where generated audio files are saved.",
            param_env_var="ELEVENLABS_MCP_OUTPUT_PATH",
            vault_key_name="ELEVENLABS_API_KEY",
            vault_key_required=True,
            vault_key_desc="ElevenLabs Voice & SFX API key",
            install_cmd="uvx elevenlabs-mcp==0.12.2",
            mcp_server_key="elevenlabs",
            mcp_command="uvx",
            mcp_args=["elevenlabs-mcp==0.12.2"],
            tags=["audio_sfx"],
        ),
        ToolSpec(
            id="meshy",
            name="Meshy MCP",
            category="game_3d",
            kind="stdio",
            version="v0.6.12",
            repo_url="https://github.com/meshy-dev/meshy-mcp-server",
            schema_tokens=2300,
            summary="Cloud text/image-to-3D generation, PBR retexturing, and clean Quad remeshing.",
            details="Uses the Meshy cloud API for 3D generation, automated PBR texturing, and animation-friendly quad topology. Requires MESHY_API_KEY in Settings > API Keys.",
            when_to_use="Enable only when intentionally spending Meshy cloud credits; keep disabled otherwise.",
            enabled=False,
            clients={"AGY": False, "CDX": False, "CLD": False, "CUR": False},
            scope_selectable=False,
            fixed_location_label="fixed_cloud",
            has_gear=True,
            vault_key_name="MESHY_API_KEY",
            vault_key_required=True,
            vault_key_desc="Meshy 3D Cloud API key",
            install_cmd="npx -y @meshy-ai/meshy-mcp-server@0.6.12",
            mcp_server_key="meshy",
            mcp_command="npx",
            mcp_args=["-y", "@meshy-ai/meshy-mcp-server@0.6.12"],
            tags=["modeling_3d", "style_3d"],
        ),
        ToolSpec(
            id="context7",
            name="Context7 Docs MCP",
            category="productivity_docs",
            kind="stdio",
            version="v4.7.3",
            repo_url="https://github.com/upstash/context7",
            schema_tokens=1600,
            summary="Fetches up-to-date official documentation and working API snippets for modern libraries.",
            details="Prevents outdated API hallucinations by pulling live version-specific docs for frameworks like Unity, PySide6, React, Next.js, Tailwind, and Vite. Works without an API key (optional CONTEXT7_API_KEY raises rate limits).",
            when_to_use="Useful across almost any active software project (~1.6K modest schema cost).",
            enabled=False,
            clients={"AGY": True, "CDX": True, "CLD": True, "CUR": True},
            scope_selectable=True,
            project_scope="GLOBAL",
            has_gear=True,
            vault_key_name="CONTEXT7_API_KEY",
            vault_key_required=False,
            vault_key_desc="Context7 Docs API key (optional)",
            install_cmd="npx -y @upstash/context7-mcp@4.7.3",
            mcp_server_key="context7",
            mcp_command="npx",
            mcp_args=["-y", "@upstash/context7-mcp@4.7.3"],
            tags=["docs_search", "token_saver", "coding_lsp"],
        ),
        ToolSpec(
            id="chrome_devtools",
            name="Chrome DevTools MCP",
            category="web_browser",
            kind="stdio",
            version="v1.13.0",
            repo_url="https://github.com/ChromeDevTools/chrome-devtools-mcp",
            schema_tokens=3400,
            summary="For Chrome / Web projects only: inspects console errors, DOM layout, network requests, and Lighthouse performance.",
            details="Drives a live browser instance to verify responsive mobile layouts, Core Web Vitals, SEO metadata, broken links, and interactive UI flows.",
            when_to_use="Enable during web frontend debugging or pre-release Lighthouse/SEO audits; disable for desktop/game work.",
            enabled=False,
            clients={"AGY": True, "CDX": False, "CLD": False, "CUR": False},
            scope_selectable=True,
            project_scope="GLOBAL",
            has_gear=True,
            install_cmd="npx -y chrome-devtools-mcp@1.13.0",
            mcp_server_key="chrome-devtools",
            mcp_command="npx",
            mcp_args=["-y", "chrome-devtools-mcp@1.13.0"],
            tags=["web_browser", "chrome:testing_qa", "free_local"],
            options=[
                CheckOption(
                    "headless_mode",
                    "Run Chrome headless (--headless)",
                    False,
                    "ON: Appends --headless to chrome-devtools-mcp so checks run without opening a visible window.\nOFF: Opens a visible Chrome window during automation.",
                ),
                CheckOption(
                    "isolated_profile",
                    "Use isolated temporary profile (--isolated)",
                    False,
                    "ON: Appends --isolated so each browser session runs in a clean temporary user profile.\nOFF: Uses Chrome's persistent automation profile.",
                ),
            ],
        ),
    ]
    from .oauth import supports_oauth

    # Fresh installs start completely clean: zero pre-installed tools in the workspace.
    for t in starter_tools:
        t.in_workspace = False
        t.installed = False

    all_tools = starter_tools + build_library_catalog(data_dir=data_dir)
    for t in all_tools:
        if supports_oauth(t.id):
            t.has_gear = True
        if t.kind == "skill_pack" and t.id != "blender_skills" and not t.mcp_server_key:
            t.has_gear = True
            t.gear_kind = "skill_pack"
    return all_tools


def get_default_tool_spec(tool_id: str, data_dir: pathlib.Path | None = None) -> ToolSpec | None:
    """Return a fresh factory-default ToolSpec for ``tool_id`` (or None for custom repos)."""
    for spec in build_default_catalog(data_dir=data_dir):
        if spec.id == tool_id:
            return spec
    return None


# Turkish translations for built-in catalog entries (100% parity with English defaults above)
_TR_TOOL_TEXT: dict[str, dict[str, Any]] = {
    "blender_skills": {
        "summary": "Sadece Blender üretimi içindir: 94 uzman SKILL.md rehberi (modelleme, UV, materyal, ışıklandırma, motor dışa aktarımı).",
        "details": "Yapay zeka ajanlarına temiz topoloji, hard-surface, PBR materyal, ışıklandırma ve Unity/Unreal/Godot dışa aktarım standartlarını öğretir. Ayarlar penceresinden yalnızca o an gereken skill'leri seçerek bağlam tokenı tasarruf edebilirsiniz.",
        "when_to_use": "Blender'da 3D modelleme, sahne kurulumu veya materyal hazırlarken açın; yalnızca yazılım/web geliştirirken kapatın.",
    },
    "bla": {
        "summary": "Yayınlanan web uygulamalarını ve paketleri yapay zeka tabanlı tersine mühendisliğe karşı korur.",
        "details": "Derlenmiş çıktılara yanıltıcı kaynak haritaları (Honey SourceMaps), SHA-256 dosya mühürleme ve ajan direnci yönergeleri ekler; çalışma zamanı hızını düşürmez.",
        "when_to_use": "Web uygulamasını canlı yayına (production build) hazırlarken açın; günlük geliştirme sırasında kapalı tutun.",
    },
    "caveman": {
        "summary": "Kod kalitesini düşürmeden gereksiz laf kalabalığını keserek çıktı token tüketimini %35-%75 azaltan kural.",
        "details": "Yapay zeka yanıtlarını teknik, kısa ve doğrudan tutar. Kapatıldığında kural dosyası aktif klasörden çıkarılır; mod değiştirildiğinde diskteki sıkıştırma seviyesi güncellenir.",
        "when_to_use": "Çoğu zaman açık bırakılabilir. Uzun anlatımlı dokümantasyon yazarken Lite moda alabilir veya kapatabilirsiniz.",
        "modes": ["Lite (-35%)", "Full (-65%)", "Ultra (-75%)"],
    },
    "superpowers": {
        "summary": "15 disiplinli yazılım mühendisliği yeteneği: planlama, TDD (önce test), sistematik hata ayıklama, kod inceleme ve doğrulama.",
        "details": "Açık kaynak mühendislik metodolojisi (obra/superpowers). Yapay zeka ajanlarını kodlamadan önce plan yapmaya, test yazmaya, kök neden analiziyle hata ayıklamaya ve bitirdim demeden doğrulama koşmaya zorlar.",
        "when_to_use": "Kodlama, refactor ve mimari projelerde açın; saf 3D/tasarım işlerinde token tasarrufu için kapatabilirsiniz. (AGY Marketplace'te de kuruluysa çift yüklenmemesi için tek yerden aktif tutun.)",
    },
    "anthropic_skills": {
        "summary": "Anthropic'in 20 resmi ajan yeteneği: frontend tasarımı, web uygulama testi, MCP/skill oluşturma ve PDF/DOCX/PPTX/XLSX üretimi.",
        "details": "Anthropic'in resmi açık kaynak skill deposu (anthropics/skills). Seçtiğiniz AI editörlerine global veya proje bazlı olarak temiz biçimde eşitlenir.",
        "when_to_use": "Web arayüzü, web test otomasyonu, MCP geliştirme veya ofis dokümanı üretirken açın.",
    },
    "vercel_agent_skills": {
        "summary": "Vercel'in 9 resmi mühendislik yeteneği: React en iyi pratikleri, kompozisyon desenleri, web tasarım kılavuzları ve performans optimizasyonu.",
        "details": "Vercel Labs'in resmi frontend ve full-stack mühendislik yetenek paketi (vercel-labs/agent-skills). Ölçeklenebilir React/Next.js/TypeScript mimarisi için kılavuzlar sunar.",
        "when_to_use": "React, Next.js veya web frontend projelerinde açın; oyun motoru/backend işlerinde kapatabilirsiniz.",
    },
    "serena": {
        "summary": "Büyük kod tabanları için Dil Sunucusu (LSP) tabanlı sembol ve referans analizi.",
        "details": "Tüm dosyaları bağlama yüklemek yerine Dil Sunucusu üzerinden doğrudan sınıf, fonksiyon ve referansları bulur; token tasarrufu ve hız sağlar.",
        "when_to_use": "Orta ve büyük ölçekli projelerde (Unity C#, Python, TypeScript vb.) açın; tek dosyalık işlerde kapatabilirsiniz.",
        "modes": ["Salt-okunur (Analiz)", "Düzenleme açık"],
        "param_label": "LSP Sunucu Portu",
        "param_help": "Serena yerel HTTP sunucu portu (varsayılan: 9121).",
        "options": {
            "no_dashboard": (
                "Web panelini kapalı tut (--open-web-dashboard false)",
                "AÇIK: Serena başlatılırken --open-web-dashboard False ve --enable-gui-log-window False parametrelerini iletir.\nKAPALI: Başlangıçta yerel izleme sayfasının tarayıcıda açılmasına izin verir.",
            ),
        },
    },
    "unity_mcp": {
        "summary": "Sadece açık Unity Editörü üzerinde çalışır: sahne hiyerarşisi, prefab, materyal ve bileşenleri yönetir.",
        "details": "Unity içindeki yerel HTTP köprüsü (:8080) üzerinden çalışır; yapay zekanın objeleri incelemesini, bileşen düzenlemesini ve konsol hatalarını okumasını sağlar.",
        "when_to_use": "Unity Editör açıkken sahne/editör otomasyonu için açın; Unity kapalıyken ~4.6K şema tokenı harcamaması için kapatın.",
        "param_label": "Unity HTTP Portu",
        "param_help": "Unity Editör içindeki MCP for Unity penceresiyle eşleşen yerel port (varsayılan: 8080).",
    },
    "unity_pipeline": {
        "summary": "Sadece Unity 6 projeleri içindir: arka planda hızlı C# Method-Reload, derleme, test ve Play doğrulaması yapar.",
        "details": "Tam Domain Reload beklemeleri yerine yalnızca değişen C# metotlarını yenileyip arka planda sahne ekran görüntüsü doğrulaması yapılmasını sağlar.",
        "when_to_use": "Unity 6 projelerinde sık C# iterasyonu yaparken açın; Unity dışı işlerde kapatın.",
        "param_label": "Unity Proje Klasörü",
        "param_help": "İçinde Assets ve Packages bulunan Unity proje kök klasörü.",
    },
    "renderdoc_mcp": {
        "summary": "RenderDoc (.rdc) kare kayıtlarında draw call, HLSL shader, CBuffer ve GPU darboğazlarını analiz eder.",
        "details": "Yapay zeka ajanlarının tahmin yürütmek yerine gerçek GPU durumunu, Constant Buffer değerlerini ve ara pass dokularını doğrudan .rdc kaydından okumasını sağlar.",
        "when_to_use": "Yalnızca grafik hatası, özel shader (HLSL/URP/HDRP) veya draw-call darboğazı incelerken açın.",
        "param_label": "Varsayılan .rdc Klasörü",
        "param_help": "RenderDoc kare yakalama (.rdc) dosyalarınızın bulunduğu varsayılan klasör.",
    },
    "blender_mcp": {
        "summary": "Sadece açık Blender oturumu üzerinde çalışır: soket (:9876) üzerinden canlı 3D model üretir ve sahneyi düzenler.",
        "details": "Açık Blender sahnesinde bpy komutları çalıştırarak modelleme, UV açma, materyal atama, kamera/ışık kurulumu ve isteğe bağlı PolyHaven indirmesi yapar.",
        "when_to_use": "Blender açıkken canlı sahne düzenlemesi yaptıracağınız zaman açın; Blender kapalıyken kapalı tutun.",
        "param_label": "Blender Soket Portu",
        "param_help": "Blender içindeki BlenderMCP eklentisinin dinlediği yerel TCP portu (varsayılan: 9876; değiştirildiğinde BLENDER_PORT ile iletilir).",
    },
    "trellis": {
        "summary": "Yerel 3D (.glb) üretici (trellis.cpp): CUDA veya Vulkan ile 8GB (Q4), 12-16GB (Q8) ve 24GB+ (F16) VRAM seçenekleri.",
        "details": "Microsoft TRELLIS.2'nin yerel C++/GGML motorudur; Python veya CUDA Toolkit kurulumu gerektirmez. Kütüphaneden ekran kartı VRAM'inize uygun paketi seçip otomatik kurabilirsiniz: Q4 (~6.1 GB, 8 GB+ VRAM), Q8 (~9.3 GB, 12-16 GB+ VRAM) veya F16 (~15.3 GB, 24 GB+ VRAM). Dosyalar büyük (6-16 GB) olduğu için kurulum uzun sürebilir; indirme kaldığı yerden devam eder ve SHA-256 ile doğrulanır.",
        "when_to_use": "Yerel GPU ile görselden 3D model üretirken açın; ağır oyun motorları çalışırken kapatıp VRAM boşaltın.",
        "modes": ["512px Çözünürlük (Hızlı / Düşük VRAM)", "1024px Çözünürlük (Dengeli / 16 GB)", "1536px Çözünürlük (Ultra / 24 GB+ gerekir)"],
        "param_label": "TRELLIS Kurulum Klasörü",
        "param_help": "Yerel TRELLIS çalışma zamanı ve GGUF model ağırlıklarının bulunduğu klasör (Q4 8GB+ / Q8 12-16GB+ / F16 24GB+).",
    },
    "gltf_transform": {
        "summary": ".glb/.gltf 3D modellerini Blender açmadan oyun bütçesine göre optimize eder (poligon ve doku küçültme).",
        "details": "Yüksek poligonlu modelleri çift vertex birleştirme (weld), temizleme (prune), sadeleştirme (simplify) ve doku boyut küçültmeyle oyun motoruna hazırlar.",
        "when_to_use": "3D modelleri oyun motoruna aktarmadan önce optimize ederken açın; diğer zamanlarda kapalı tutun.",
    },
    "elevenlabs_mcp": {
        "summary": "Metin komutlarından oyun içi ses efekti (SFX), ambiyans ve karakter seslendirmesi üretir.",
        "details": "Ayak sesi, arayüz sesi, atmosfer ve diyalogları ElevenLabs API üzerinden üretir. Ayarlar > API Anahtarları altından ELEVENLABS_API_KEY girilmesi gerekir.",
        "when_to_use": "Ses efekti veya dublaj üretirken açın; sonrasında kredi ve token tasarrufu için kapatın.",
        "param_label": "Ses Çıktı Klasörü",
        "param_help": "Üretilen ses dosyalarının kaydedileceği klasör (ELEVENLABS_MCP_OUTPUT_PATH ortam değişkeni olarak iletilir).",
        "vault_key_desc": "ElevenLabs Ses & SFX API anahtarı",
    },
    "meshy": {
        "summary": "Bulut üzerinden metin/görselden 3D model üretimi, PBR doku kaplama ve temiz Quad topoloji dönüşümü.",
        "details": "Yerel GPU üretimi uygun olmadığında Meshy bulut API'si ile 3D üretim, otomatik PBR kaplama ve animasyona uygun Quad remesh yapar. MESHY_API_KEY gerektirir.",
        "when_to_use": "Yalnızca bilinçli olarak Meshy bulut kredisi kullanacağınız zaman açın; normalde kapalı tutun.",
        "vault_key_desc": "Meshy 3D Bulut API anahtarı",
    },
    "context7": {
        "summary": "Güncel kütüphane ve framework'ler için canlı resmi doküman ve çalışan API örnekleri çeker.",
        "details": "Unity, PySide6, React, Next.js, Tailwind ve Vite gibi araçların en son sürüm dokümanlarını getirerek eski bilgiyle uydurma kod yazılmasını önler. Anahtarsız ücretsiz çalışır (isteğe bağlı CONTEXT7_API_KEY limit artırır).",
        "when_to_use": "Aktif yazılım geliştirilen neredeyse tüm projelerde açık tutulabilir (~1.6K düşük şema yükü).",
        "vault_key_desc": "Context7 Docs API anahtarı (isteğe bağlı)",
    },
    "chrome_devtools": {
        "summary": "Sadece Chrome / Web projeleri içindir: konsol hatalarını, DOM düzenini, ağ isteklerini ve Lighthouse hızını denetler.",
        "details": "Canlı tarayıcıda mobil uyumluluk, Core Web Vitals, SEO meta etiketleri, kırık linkler ve etkileşimli UI akışlarını test eder.",
        "when_to_use": "Web arayüzü ayıklarken veya yayın öncesi Lighthouse/SEO denetiminde açın; masaüstü/oyun projelerinde kapatın.",
        "options": {
            "headless_mode": (
                "Chrome'u arka planda görünmez (--headless) çalıştır",
                "AÇIK: chrome-devtools-mcp komutuna --headless bayrağı ekler; görünür pencere açmadan test eder.\nKAPALI: Otomasyon sırasında canlı Chrome penceresini gösterir.",
            ),
            "isolated_profile": (
                "İzole geçici profil kullan (--isolated)",
                "AÇIK: --isolated bayrağı ekleyerek her oturumu temiz geçici bir Chrome profilinde çalıştırır.\nKAPALI: Kalıcı otomasyon profilini kullanır.",
            ),
        },
    },
}


def _tr_tool_bucket(tool_id: str) -> dict[str, Any]:
    if tool_id in _TR_TOOL_TEXT:
        return _TR_TOOL_TEXT[tool_id]
    if not _TR_LIBRARY_TEXT:
        load_catalog_document()
    return _TR_LIBRARY_TEXT.get(tool_id) or {}


def localized_tool_text(tool: ToolSpec, field_name: str, lang: str = "en") -> str:
    if lang == "tr":
        tr_entry = _tr_tool_bucket(tool.id)
        if field_name in tr_entry and isinstance(tr_entry[field_name], str):
            return tr_entry[field_name]
    return str(getattr(tool, field_name, "") or "")


def localized_tool_modes(tool: ToolSpec, lang: str = "en") -> list[str]:
    if lang == "tr":
        tr_entry = _tr_tool_bucket(tool.id)
        if "modes" in tr_entry:
            return list(tr_entry["modes"])
    return list(tool.modes)


def localized_option_text(tool_id: str, opt: CheckOption, lang: str = "en") -> tuple[str, str]:
    if lang == "tr":
        tr_opts = _tr_tool_bucket(tool_id).get("options", {})
        if opt.key in tr_opts:
            return tr_opts[opt.key]
    return opt.label, opt.help_text


_SKILL_DESC_EN: dict[str, str] = {
    "blender-director": "Scene planning, composition, and overall 3D production direction standards.",
    "blender-modeler": "Clean quad topology, edge flow, modifiers, and core 3D modeling standards.",
    "hard-surface": "Mechanical parts, vehicles, bevel/boolean workflows, and clean hard-surface modeling.",
    "prop-artist": "Game-ready interactive props and environmental asset creation standards.",
    "lowpoly-style": "Low-polygon budgets, readable silhouettes, and optimized real-time mesh styling.",
    "psx-horror-style": "PS1/PSX low-res texture, affine feel, and retro horror atmosphere guidelines.",
    "horror-style": "Dark atmosphere, eerie proportions, and tension-driven lighting and materials.",
    "indie-horror-aesthetics": "Weathered textures and grounded indie horror visual language.",
    "uv-workflow": "Seam placement, texel density balancing, and clean UV unwrapping.",
    "materials": "PBR shader node setups (Roughness, Metallic, Normal) and realistic surface rules.",
    "asset-optimization": "Polycount, draw-call, material slot, and memory optimization before engine export.",
    "unity-export": "Unity axis conventions (-Z forward, Y up), scale=1.0, and FBX/GLB export checklist.",
    "unreal-export": "Unreal Engine scale, pivots, UCX collision proxies, and FBX export standards.",
    "godot-export": "Godot Engine glTF/GLB scene, material, and collision export workflow.",
    "export-pipeline": "Asset naming, pivot reset, transform application, and clean export validation.",
    "collision-proxy": "Low-poly invisible collision shells and physics proxy authoring.",
    "lod-pipeline": "Distance-based LOD0/LOD1/LOD2 generation and screen-size validation.",
    "lighting": "Three-point lighting, dramatic shadows, volumetrics, and mood illumination.",
    "rigging": "Armatures, IK/FK constraints, and weight painting for deforming or mechanical assets.",
    "animation": "Keyframes, looping game cycles, timing, and NLA animation standards.",
    "geometry-nodes": "Parametric and procedural asset creation with Blender Geometry Nodes.",
    "sculpting": "High-frequency organic sculpting, multiresolution, and surface detail workflows.",
    "retopology": "Converting high-poly sculpts into clean animation-ready low-poly quad meshes.",
    "texture-workflow": "Normal/AO/curvature baking, texture atlases, and memory-efficient texturing.",
}

_SKILL_DESC_TR: dict[str, str] = {
    "blender-director": "Sahne planlama, kompozisyon ve genel 3D üretim yönetmenliği kurallarını uygular.",
    "blender-modeler": "Temiz dörtgen topoloji, kenar akışı (edge flow) ve temel 3D modelleme standartlarını uygular.",
    "hard-surface": "Metal, mekanik parça, araç ve sert yüzey (bevel/boolean) modelleme kurallarını açar.",
    "prop-artist": "Oyun içi etkileşimli eşya ve çevre objeleri (prop) üretim standartlarını öğretir.",
    "lowpoly-style": "Düşük poligon bütçesi, okunabilir silüet ve performanslı oyun estetiği kurallarını uygular.",
    "psx-horror-style": "PS1/PSX dönemi düşük çözünürlüklü retro korku dokusu ve atmosfer kurallarını açar.",
    "horror-style": "Karanlık atmosfer, gerilimli ışıklandırma ve tekinsiz oran kurallarını verir.",
    "indie-horror-aesthetics": "Bağımsız korku oyunlarına özgü eskitilmiş doku ve sahne dili kurallarını açar.",
    "uv-workflow": "Dikiş izi (seam) gizleme, texel yoğunluğu dengeleme ve temiz UV açma kurallarını öğretir.",
    "materials": "PBR materyal düğümleri (Roughness, Metallic, Normal) ve gerçekçi yüzey kurallarını açar.",
    "asset-optimization": "Oyun motoruna aktarmadan önce poligon, draw-call ve bellek optimizasyonu uygular.",
    "unity-export": "Unity için doğru eksen (-Z ileri / Y yukarı), ölçek (1.0) ve FBX/GLB aktarım kurallarını uygular.",
    "unreal-export": "Unreal Engine uyumlu ölçek, pivot, UCX çarpışma kabuğu ve FBX dışa aktarım kurallarını açar.",
    "godot-export": "Godot Engine uyumlu glTF/GLB sahne, materyal ve çarpışma aktarım kurallarını açar.",
    "export-pipeline": "Varlık isimlendirme, pivot sıfırlama, transform uygulama ve hatasız dışa aktarım kontrol listesini çalıştırır.",
    "collision-proxy": "Oyun motoru fiziği için düşük poligonlu görünmez çarpışma (collider) kabuğu üretimini öğretir.",
    "lod-pipeline": "Uzaklığa göre otomatik detay düşüren LOD0/LOD1/LOD2 seviyelerini üretme kurallarını açar.",
    "lighting": "Üç noktalı ışık, dramatik gölge, hacimsel sis ve sahne aydınlatma kurallarını öğretir.",
    "rigging": "Karakter ve mekanik objeler için kemik (armature), IK/FK ve ağırlık boyama kurallarını açar.",
    "animation": "Anahtar kare, döngüsel oyun animasyonu, zamanlama ve NLA standartlarını uygular.",
    "geometry-nodes": "Blender Geometry Nodes ile parametrik ve prosedürel model üretimi kurallarını açar.",
    "sculpting": "Organik detay ve yüksek poligon heykel (sculpt) iş akışı kurallarını öğretir.",
    "retopology": "Yüksek poligonlu modelleri animasyona uygun temiz düşük poligonlu dörtgen ağa dönüştürür.",
    "texture-workflow": "Normal/AO/curvature haritası pişirme (baking) ve doku optimizasyonu iş akışını açar.",
}


def describe_blender_skill(skill_name: str, lang: str = "en") -> str:
    """Explain the effect of enabling or disabling a Blender skill in English or Turkish."""
    readable = skill_name.replace("-", " ").title()
    if lang == "tr":
        core = _SKILL_DESC_TR.get(skill_name)
        if not core:
            if "horror" in skill_name:
                core = f"'{readable}' korku alt türüne özgü atmosfer, ışık ve yüzey kurallarını uygular."
            elif skill_name.startswith("genre-"):
                core = f"'{readable.replace('Genre ', '')}' oyun türüne uygun kamera açısı, okunabilirlik ve ölçek kurallarını uygular."
            elif "style" in skill_name or "mood" in skill_name:
                core = f"'{readable}' görsel sanat tarzına uygun renk paleti, oran ve gölgelendirme kurallarını açar."
            elif "worlds" in skill_name:
                core = f"'{readable}' çevre tasarımı için mimari, bitki örtüsü ve sahne kurulum kurallarını öğretir."
            elif "artist" in skill_name:
                core = f"'{readable}' uzmanlık alanına ait profesyonel 3D üretim standartlarını uygular."
            else:
                core = f"Blender'da '{readable}' aşaması için uzman kontrol listesi ve üretim kurallarını devreye sokar."
        return (
            f"AÇIK: {core} (~{BLENDER_SKILL_INDEX_TOKENS} indeks tokenı başlangıç yükü).\n"
            f"KAPALI: AI başlangıç indeksine yüklenmez (~{BLENDER_SKILL_INDEX_TOKENS} token tasarruf)."
        )

    core = _SKILL_DESC_EN.get(skill_name)
    if not core:
        if "horror" in skill_name:
            core = f"Applies atmosphere, lighting, and material conventions for the '{readable}' horror sub-genre."
        elif skill_name.startswith("genre-"):
            core = f"Applies readability, camera framing, and asset scale rules tailored for '{readable.replace('Genre ', '')}' games."
        elif "style" in skill_name or "mood" in skill_name:
            core = f"Provides palette, proportion, and shading direction for the '{readable}' visual style."
        elif "worlds" in skill_name:
            core = f"Guides architecture, foliage, and environment layout for '{readable}' worlds."
        elif "artist" in skill_name:
            core = f"Applies specialist 3D production standards for '{readable}' assets."
        else:
            core = f"Enables specialist production guidelines and checklists for '{readable}' in Blender."
    return (
        f"ON: {core} (~{BLENDER_SKILL_INDEX_TOKENS} index tokens startup load).\n"
        f"OFF: Excluded from startup skill index (~{BLENDER_SKILL_INDEX_TOKENS} tokens saved)."
    )


PROFILES: dict[str, dict[str, Any]] = {
    "desktop_coding": {
        "title_key": "prof_desktop_coding_title",
        "desc_key": "prof_desktop_coding_desc",
        "enable": {"serena", "context7", "caveman"},
        "tags": ["coding_lsp", "desktop_ui", "docs_search"],
    },
    "unity_shader": {
        "title_key": "prof_unity_shader_title",
        "desc_key": "prof_unity_shader_desc",
        "enable": {"unity_mcp", "renderdoc_mcp", "serena", "context7", "caveman"},
        "tags": ["unity:automation", "unity:coding_lsp", "unity:shader_gpu", "shader_gpu"],
    },
    "modeling_3d": {
        "title_key": "prof_modeling_3d_title",
        "desc_key": "prof_modeling_3d_desc",
        "enable": {"blender_mcp", "blender_skills", "gltf_transform", "caveman"},
        "tags": ["blender:modeling_3d", "blender:style_3d", "modeling_3d"],
    },
    "web_security": {
        "title_key": "prof_web_security_title",
        "desc_key": "prof_web_security_desc",
        "enable": {"chrome_devtools", "bla", "serena", "context7", "caveman"},
        "tags": ["web_browser", "chrome:testing_qa", "security"],
    },
    "token_saver_only": {
        "title_key": "prof_token_saver_only_title",
        "desc_key": "prof_token_saver_only_desc",
        "enable": {"caveman"},
        "tags": ["token_saver"],
    },
}


def profile_title(profile_key: str, lang: str = "en") -> str:
    info = PROFILES.get(profile_key)
    if not info:
        return profile_key
    return tr(lang, info["title_key"])


def profile_desc(profile_key: str, lang: str = "en") -> str:
    info = PROFILES.get(profile_key)
    if not info:
        return ""
    return tr(lang, info["desc_key"])
