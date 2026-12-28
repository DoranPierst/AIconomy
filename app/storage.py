"""Persistent SQLite log store, Windows DPAPI encrypted vault, and application state persistence."""
from __future__ import annotations

import base64
import contextlib
import ctypes
import ctypes.wintypes as wintypes
import datetime as dt
import json
import os
import pathlib
import shutil
import sqlite3
import stat
import threading
import time
from typing import Any

from .catalog import (
    BLENDER_SKILLS_94,
    CheckOption,
    DEFAULT_ACTIVE_BLENDER_SKILLS,
    ToolSpec,
    default_projects_map,
    normalize_tool_kind,
)
from .security import (
    NTFS_RACY_WINDOW_NS,
    auto_vault_key_for_tool,
    contains_embedded_secret,
    derive_vault_entropy,
    is_racy_stat_ns,
    ntfs_meta_sig,
    redact_secrets,
    turkish_casefold,
)

STATE_FILENAME = "aiconomy-state.json"
LOG_DB_FILENAME = "aiconomy.db"
VAULT_FILENAME = "aiconomy-vault.dpapi.json"

_LEGACY_FILES: tuple[tuple[str, str], ...] = (
    ("hub_state.json", STATE_FILENAME),
    ("ai_hub_logs.db", LOG_DB_FILENAME),
    ("vault.dpapi.json", VAULT_FILENAME),
)


def _has_explicit_package_pin(tool: ToolSpec) -> bool:
    if tool.mcp_command == "npx":
        return any((not a.startswith("-")) and "@" in a.lstrip("@") for a in (tool.mcp_args or []))
    if tool.mcp_command == "uvx":
        return any((not a.startswith("-")) and "==" in a for a in (tool.mcp_args or []))
    return False


def _resolve_builtin_tool_version_on_load(
    tool: ToolSpec,
    tdata: dict[str, Any],
    projects_map: dict[str, str],
    *,
    appdata_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
    npx_roots: list[pathlib.Path] | None = None,
) -> tuple[str, bool]:
    """Resolve a built-in tool's persisted version while healing stale pre-migration versions and honoring disk upgrades."""
    from .plugins import _format_version_tag, detect_verified_disk_version
    from .updater import parse_semver

    catalog_ver = tool.version
    saved_ver = str(tdata.get("version", "") or "").strip()
    saved_repo = str(tdata.get("repo_url", "") or "").strip()
    cur_repo = (tool.repo_url or "").strip()
    repo_matches = bool(saved_repo and cur_repo and saved_repo.rstrip("/").lower() == cur_repo.rstrip("/").lower())
    repo_changed = bool(saved_repo and cur_repo and not repo_matches)

    if repo_changed:
        disk_ver = detect_verified_disk_version(
            tool,
            appdata_dir=appdata_dir,
            projects_map=projects_map,
            home_dir=home_dir,
            npx_roots=npx_roots,
        )
        return (_format_version_tag(disk_ver) if disk_ver else catalog_ver, True)

    if not saved_ver or saved_ver.lstrip("vV") == catalog_ver.lstrip("vV"):
        return (catalog_ver, False)

    if repo_matches:
        if parse_semver(saved_ver) < parse_semver(catalog_ver):
            return (catalog_ver, True)
        return (_format_version_tag(saved_ver), False)

    disk_ver = detect_verified_disk_version(
        tool,
        appdata_dir=appdata_dir,
        projects_map=projects_map,
        home_dir=home_dir,
        npx_roots=npx_roots,
    )
    if disk_ver:
        best = _format_version_tag(disk_ver) if parse_semver(disk_ver) >= parse_semver(catalog_ver) else catalog_ver
        return (best, best != saved_ver)

    if (_has_explicit_package_pin(tool) or tool.id == "trellis") and (
        parse_semver(saved_ver)[0][0] > parse_semver(catalog_ver)[0][0]
    ):
        return (catalog_ver, True)

    if parse_semver(saved_ver) < parse_semver(catalog_ver):
        return (catalog_ver, True)

    return (_format_version_tag(saved_ver), False)


def migrate_legacy_data_files(data_dir: pathlib.Path) -> None:
    """Copy legacy v1.3.x data filenames to clean AIconomy filenames once (non-destructive)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    for old_name, new_name in _LEGACY_FILES:
        old_p = data_dir / old_name
        new_p = data_dir / new_name
        if old_p.is_file() and not new_p.exists():
            try:
                shutil.copy2(old_p, new_p)
            except OSError:
                continue


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    """Atomically write UTF-8 text via a temporary sibling file and ``os.replace`` (with Windows Defender lock retry)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    prev_mtime = 0
    with contextlib.suppress(OSError):
        prev_mtime = path.stat().st_mtime_ns
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="") as fh:
            fh.write(content)
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        with contextlib.suppress(OSError):
            precise_ns = max((time.time_ns() // 100) * 100, prev_mtime + 100)
            os.utime(tmp_path, ns=(precise_ns, precise_ns))
        last_err: OSError | None = None
        for attempt in range(4):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.02 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        with contextlib.suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink()


def rmtree_robust(target: pathlib.Path, retries: int = 3) -> None:
    """Remove a directory tree cleanly on Windows even when read-only (.git) files or brief Defender locks exist."""
    def _clear_ro(func: Any, p: str, _exc: Any) -> None:
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            func(p)
        except OSError:
            pass

    last_err: Exception | None = None
    for attempt in range(max(1, retries)):
        if not target.exists():
            return
        try:
            shutil.rmtree(target, onexc=_clear_ro)
        except TypeError:
            shutil.rmtree(target, onerror=_clear_ro)
        except OSError as exc:
            last_err = exc
        if not target.exists():
            return
        if attempt < retries - 1:
            time.sleep(0.18 * (attempt + 1))
    if target.exists():
        try:
            shutil.rmtree(target, onexc=_clear_ro)
        except TypeError:
            shutil.rmtree(target, onerror=_clear_ro)
        if target.exists() and last_err is not None:
            raise last_err


class DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


class WindowsDpapiVault:
    """Windows session-scoped CryptProtectData (DPAPI) encrypted API key vault with optional PBKDF2 PIN entropy."""

    META_KEY = "__vault_meta__"
    VERIFIER_PLAINTEXT = "AICONOMY_VAULT_OK_V1"
    _RACY_WINDOW_NS = NTFS_RACY_WINDOW_NS

    def __init__(self, vault_file: pathlib.Path) -> None:
        self.vault_file = vault_file
        self.vault_file.parent.mkdir(parents=True, exist_ok=True)
        self._entropy: bytes | None = None
        self._lock = threading.RLock()
        self._cached_protected: bool | None = None
        self._read_failed: bool = False
        self._doc_gen: int = 0
        self._own_write_sig: tuple[int, int, int, int, int, int] | None = None
        self._raw_cache_sig: tuple[int, int, int, int, int, int] | None = None
        self._raw_cache_doc: dict[str, Any] = {}
        self._dec_cache_sig: tuple[int, int, int, int, int, int, int, bytes | None] | None = None
        self._dec_cache_map: dict[str, str] = {}
        self._unlocked_cache_sig: tuple[int, int, int, int, int, int, int, bytes | None] | None = None
        self._unlocked_cache_vals: list[str] = []

    def _stat_sig(self, st: os.stat_result) -> tuple[int, int, int, int, int, int]:
        change_ns, usn = ntfs_meta_sig(self.vault_file, include_usn=True)
        return (
            st.st_mtime_ns,
            st.st_ctime_ns,
            change_ns,
            usn,
            st.st_size,
            st.st_ino,
        )

    def _invalidate_caches(self) -> None:
        self._doc_gen += 1
        self._raw_cache_sig = None
        self._raw_cache_doc = {}
        self._dec_cache_sig = None
        self._dec_cache_map = {}
        self._unlocked_cache_sig = None
        self._unlocked_cache_vals = []

    @staticmethod
    def _free_local_blob(ptr: Any) -> None:
        k32 = ctypes.windll.kernel32
        k32.LocalFree.argtypes = [ctypes.c_void_p]
        k32.LocalFree.restype = ctypes.c_void_p
        k32.LocalFree(ctypes.cast(ptr, ctypes.c_void_p))

    @staticmethod
    def _make_entropy_blob(entropy: bytes | None) -> tuple[Any, Any]:
        if not entropy:
            return None, None
        ebuf = ctypes.create_string_buffer(entropy, len(entropy))
        eblob = DATA_BLOB(len(entropy), ctypes.cast(ebuf, ctypes.POINTER(ctypes.c_char)))
        return ebuf, ctypes.byref(eblob)

    @classmethod
    def _protect(cls, raw_text: str, entropy: bytes | None = None) -> str:
        data = raw_text.encode("utf-8")
        buf = ctypes.create_string_buffer(data, len(data))
        blob_in = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        _ebuf, entropy_ptr = cls._make_entropy_blob(entropy)
        blob_out = DATA_BLOB()
        ok = ctypes.windll.crypt32.CryptProtectData(
            ctypes.byref(blob_in),
            "AIconomyVault",
            entropy_ptr,
            None,
            None,
            0x01,  # CRYPTPROTECT_UI_FORBIDDEN
            ctypes.byref(blob_out),
        )
        if not ok:
            raise OSError("Windows DPAPI encryption failed.")
        try:
            encrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
            return base64.b64encode(encrypted).decode("ascii")
        finally:
            cls._free_local_blob(blob_out.pbData)

    @classmethod
    def _unprotect(cls, cipher_b64: str, entropy: bytes | None = None) -> str:
        raw = base64.b64decode(cipher_b64.encode("ascii"))
        buf = ctypes.create_string_buffer(raw, len(raw))
        blob_in = DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        _ebuf, entropy_ptr = cls._make_entropy_blob(entropy)
        blob_out = DATA_BLOB()
        ok = ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(blob_in),
            None,
            entropy_ptr,
            None,
            None,
            0x01,
            ctypes.byref(blob_out),
        )
        if not ok:
            raise OSError("Windows DPAPI decryption failed.")
        try:
            plain = ctypes.string_at(blob_out.pbData, blob_out.cbData)
            return plain.decode("utf-8")
        finally:
            cls._free_local_blob(blob_out.pbData)

    @classmethod
    def protect_staging_value(cls, raw_text: str) -> str:
        """Encrypt a pending secret with session DPAPI while the Master Passphrase vault is locked."""
        if os.name == "nt":
            return cls._protect(raw_text, entropy=None)
        return base64.b64encode(raw_text.encode("utf-8")).decode("ascii")

    @classmethod
    def unprotect_staging_value(cls, cipher_b64: str) -> str:
        """Decrypt a session-DPAPI staged secret for promotion into the unlocked vault."""
        if os.name == "nt":
            return cls._unprotect(cipher_b64, entropy=None)
        return base64.b64decode(cipher_b64.encode("ascii")).decode("utf-8")

    def _read_raw_doc(self, *, strict: bool = False) -> dict[str, Any]:
        with self._lock:
            st = None
            try:
                st = self.vault_file.stat()
            except FileNotFoundError:
                self._invalidate_caches()
                self._read_failed = False
                self._cached_protected = False
                return {}
            except OSError:
                st = None

            if not strict and st is not None and not self._read_failed:
                cur_sig = self._stat_sig(st)
                if self._own_write_sig is not None and cur_sig != self._own_write_sig:
                    self._own_write_sig = None
                is_trusted = (
                    cur_sig == self._own_write_sig
                    or not is_racy_stat_ns(
                        time.time_ns(), cur_sig[0], cur_sig[1], cur_sig[2], self._RACY_WINDOW_NS
                    )
                )
                if is_trusted and self._raw_cache_sig == cur_sig:
                    return dict(self._raw_cache_doc)

            last_exc: Exception | None = None
            for attempt in range(5):
                try:
                    doc = json.loads(self.vault_file.read_text(encoding="utf-8"))
                    if not isinstance(doc, dict):
                        raise ValueError("Vault JSON root must be an object.")
                    self._read_failed = False
                    meta = doc.get(self.META_KEY)
                    self._cached_protected = bool(isinstance(meta, dict) and meta.get("protected"))
                    if doc != self._raw_cache_doc:
                        self._doc_gen += 1
                        self._dec_cache_sig = None
                        self._dec_cache_map = {}
                        self._unlocked_cache_sig = None
                        self._unlocked_cache_vals = []
                    try:
                        st_after = self.vault_file.stat()
                        sig_after = self._stat_sig(st_after)
                        if self._own_write_sig is not None and sig_after != self._own_write_sig:
                            self._own_write_sig = None
                        if (
                            sig_after == self._own_write_sig
                            or not is_racy_stat_ns(
                                time.time_ns(), sig_after[0], sig_after[1], sig_after[2], self._RACY_WINDOW_NS
                            )
                        ):
                            self._raw_cache_sig = sig_after
                        else:
                            self._raw_cache_sig = None
                        self._raw_cache_doc = dict(doc)
                    except OSError:
                        self._raw_cache_sig = None
                        self._raw_cache_doc = {}
                    return doc
                except OSError as exc:
                    last_exc = exc
                    if attempt < 4:
                        time.sleep(0.02 * (attempt + 1))
                        continue
                except Exception as exc:
                    last_exc = exc
                    break
            self._invalidate_caches()
            self._read_failed = True
            if strict:
                raise (last_exc if last_exc is not None else OSError("Unable to read encrypted vault file."))
            return {}

    def _write_raw_doc(self, doc: dict[str, Any]) -> None:
        with self._lock:
            _atomic_write_text(self.vault_file, json.dumps(doc, indent=2))
            meta = doc.get(self.META_KEY)
            self._cached_protected = bool(isinstance(meta, dict) and meta.get("protected"))
            self._read_failed = False
            self._invalidate_caches()
            try:
                sig_after = self._stat_sig(self.vault_file.stat())
                self._own_write_sig = sig_after
                self._raw_cache_sig = sig_after
                self._raw_cache_doc = dict(doc)
            except OSError:
                self._own_write_sig = None

    def _read_map(self, *, strict: bool = False) -> dict[str, str]:
        with self._lock:
            raw = self._read_raw_doc(strict=strict)
            return {k: v for k, v in raw.items() if not k.startswith("__") and isinstance(v, str)}

    def is_passphrase_enabled(self) -> bool:
        with self._lock:
            doc = self._read_raw_doc(strict=False)
            if self._read_failed:
                # Fail closed on transient file locks or unreadable existing vault files
                return self._cached_protected is not False
            meta = doc.get(self.META_KEY)
            return bool(isinstance(meta, dict) and meta.get("protected"))

    def is_locked(self) -> bool:
        with self._lock:
            return self.is_passphrase_enabled() and self._entropy is None

    def lock(self) -> None:
        with self._lock:
            self._entropy = None
            self._dec_cache_sig = None
            self._dec_cache_map = {}
            self._unlocked_cache_sig = None
            self._unlocked_cache_vals = []

    def unlock(self, passphrase: str) -> bool:
        with self._lock:
            doc = self._read_raw_doc(strict=False)
            if self._read_failed:
                return False
            meta = doc.get(self.META_KEY)
            if not isinstance(meta, dict) or not meta.get("protected"):
                self._entropy = None
                self._dec_cache_sig = None
                self._dec_cache_map = {}
                self._unlocked_cache_sig = None
                return True
            if not passphrase:
                return False
            try:
                salt = base64.b64decode(str(meta["salt_b64"]).encode("ascii"))
                verifier = str(meta["verifier"])
                candidates = [passphrase]
                stripped = passphrase.strip()
                if stripped and stripped != passphrase:
                    candidates.append(stripped)
                for cand_pw in candidates:
                    try:
                        cand = derive_vault_entropy(cand_pw, salt)
                        if self._unprotect(verifier, entropy=cand) == self.VERIFIER_PLAINTEXT:
                            self._entropy = cand
                            self._dec_cache_sig = None
                            self._dec_cache_map = {}
                            self._unlocked_cache_sig = None
                            return True
                    except Exception:
                        continue
            except Exception:
                return False
            return False

    def set_passphrase(self, new_passphrase: str, current_passphrase: str = "") -> bool:
        """Enable, change, or clear (when new_passphrase == '') the vault Master Passphrase."""
        with self._lock:
            if self.is_locked() and not self.unlock(current_passphrase):
                return False
            try:
                secret_map = self._read_map(strict=True)
            except Exception:
                return False
            decrypted: dict[str, str] = {}
            for k, enc in secret_map.items():
                try:
                    decrypted[k] = self._unprotect(enc, entropy=self._entropy)
                except Exception:
                    return False

            has_new = bool(new_passphrase and new_passphrase.strip())
            new_doc: dict[str, Any] = {}
            if has_new:
                salt = os.urandom(16)
                new_ent = derive_vault_entropy(new_passphrase, salt)
                new_doc[self.META_KEY] = {
                    "protected": True,
                    "salt_b64": base64.b64encode(salt).decode("ascii"),
                    "verifier": self._protect(self.VERIFIER_PLAINTEXT, entropy=new_ent),
                }
                for k, plain_val in decrypted.items():
                    if plain_val:
                        new_doc[k] = self._protect(plain_val, entropy=new_ent)
                self._entropy = new_ent
            else:
                for k, plain_val in decrypted.items():
                    if plain_val:
                        new_doc[k] = self._protect(plain_val, entropy=None)
                self._entropy = None

            self._write_raw_doc(new_doc)
            return True

    def has_key_entry(self, key_name: str) -> bool:
        """Return True when a cipher entry exists on disk (even while locked)."""
        with self._lock:
            return bool(key_name and key_name in self._read_map())

    def set_secret(self, key_name: str, secret_value: str) -> None:
        with self._lock:
            if self.is_locked():
                raise PermissionError("Vault is locked; unlock with Master Passphrase first.")
            doc = self._read_raw_doc(strict=True)
            cleaned = secret_value.strip()
            if not cleaned:
                doc.pop(key_name, None)
            else:
                doc[key_name] = self._protect(cleaned, entropy=self._entropy)
            self._write_raw_doc(doc)

    def get_secret(self, key_name: str) -> str:
        with self._lock:
            if not key_name or self.is_locked():
                return ""
            secret_map = self._read_map()
            raw_sig = self._raw_cache_sig
            if raw_sig is not None:
                dec_sig = (*raw_sig, self._doc_gen, self._entropy)
                if self._dec_cache_sig != dec_sig:
                    self._dec_cache_sig = dec_sig
                    self._dec_cache_map = {}
                if key_name in self._dec_cache_map:
                    return self._dec_cache_map[key_name]
            enc = secret_map.get(key_name)
            if not enc:
                if raw_sig is not None:
                    self._dec_cache_map[key_name] = ""
                return ""
            try:
                plain = self._unprotect(enc, entropy=self._entropy)
            except Exception:
                plain = ""
            if raw_sig is not None:
                self._dec_cache_map[key_name] = plain
            return plain

    def has_secret(self, key_name: str) -> bool:
        with self._lock:
            if self.is_locked():
                return self.has_key_entry(key_name)
            return bool(self.get_secret(key_name))

    def all_unlocked_values(self) -> list[str]:
        with self._lock:
            if self.is_locked():
                return []
            secret_map = self._read_map()
            raw_sig = self._raw_cache_sig
            sig = (*raw_sig, self._doc_gen, self._entropy) if raw_sig is not None else None
            if sig is not None and self._unlocked_cache_sig == sig:
                return list(self._unlocked_cache_vals)
            vals: list[str] = []
            for k in secret_map:
                v = self.get_secret(k)
                if v:
                    vals.append(v)
            if sig is not None:
                self._unlocked_cache_sig = sig
                self._unlocked_cache_vals = vals
            return list(vals)


class LogDatabase:
    """Persistent SQLite log store for errors, warnings, and operational events (auto-redacts secrets)."""

    MAX_LOG_ROWS = 5000

    def __init__(self, db_path: pathlib.Path, vault: WindowsDpapiVault | None = None) -> None:
        self.db_path = db_path
        self.vault = vault
        self._db_lock = threading.RLock()
        self._inserts_since_prune: int = 0
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.create_function("AIC_FOLD", 1, turkish_casefold)
        return contextlib.closing(conn)

    def _prune_locked(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "DELETE FROM logs WHERE id <= COALESCE((SELECT id FROM logs ORDER BY id DESC LIMIT 1 OFFSET ?), 0)",
            (self.MAX_LOG_ROWS,),
        )

    def _init_db(self) -> None:
        with self._db_lock, self._connect() as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    level TEXT NOT NULL,
                    tool TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    raw_detail TEXT NOT NULL,
                    port INTEGER
                )
                """
            )
            cur = conn.execute("SELECT COUNT(*) FROM logs")
            if cur.fetchone()[0] == 0:
                now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                conn.execute(
                    "INSERT INTO logs (ts, level, tool, summary, raw_detail, port) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        now,
                        "INFO",
                        "AIconomy",
                        "AIconomy initialized.",
                        "SQLite log database and Windows DPAPI vault ready.",
                        None,
                    ),
                )
            else:
                self._prune_locked(conn)

    def add(self, level: str, tool: str, summary: str, raw_detail: str = "", port: int | None = None) -> None:
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        extra = self.vault.all_unlocked_values() if self.vault is not None else ()
        safe_summary = redact_secrets(summary, extra_secrets=extra)
        safe_raw = redact_secrets(raw_detail or summary, extra_secrets=extra)
        with contextlib.suppress(sqlite3.Error, OSError), self._db_lock, self._connect() as conn, conn:
            conn.execute(
                "INSERT INTO logs (ts, level, tool, summary, raw_detail, port) VALUES (?, ?, ?, ?, ?, ?)",
                (ts, level, tool, safe_summary, safe_raw, port),
            )
            self._inserts_since_prune += 1
            if self._inserts_since_prune >= 100:
                self._prune_locked(conn)
                self._inserts_since_prune = 0

    def clear(self) -> None:
        with contextlib.suppress(sqlite3.Error, OSError), self._db_lock, self._connect() as conn, conn:
            conn.execute("DELETE FROM logs")

    def query(self, level: str = "ALL", tool: str = "ALL", search: str = "", limit: int = 200) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if level != "ALL":
            clauses.append("level = ?")
            params.append(level)
        if tool != "ALL":
            clauses.append("tool = ?")
            params.append(tool)
        if search.strip():
            clauses.append("(AIC_FOLD(summary) LIKE ? OR AIC_FOLD(raw_detail) LIKE ? OR AIC_FOLD(tool) LIKE ?)")
            q = f"%{turkish_casefold(search.strip())}%"
            params.extend([q, q, q])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT id, ts, level, tool, summary, raw_detail, port FROM logs {where} ORDER BY id DESC LIMIT ?"
        params.append(limit)
        try:
            with self._db_lock, self._connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        except (sqlite3.Error, OSError):
            return []
        return [
            {
                "id": r[0],
                "ts": r[1],
                "level": r[2],
                "tool": r[3],
                "summary": r[4],
                "raw_detail": r[5],
                "port": r[6],
            }
            for r in rows
        ]

    def counts_by_level(self) -> dict[str, int]:
        out = {"ERR": 0, "WARN": 0, "INFO": 0, "DBG": 0}
        with contextlib.suppress(sqlite3.Error, OSError), self._db_lock, self._connect() as conn:
            for lvl, cnt in conn.execute("SELECT level, COUNT(*) FROM logs GROUP BY level"):
                out[lvl] = cnt
        return out


def normalize_custom_presets(
    meta: dict[str, Any],
    top_raw: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Normalize and merge user profiles across canonical and legacy state keys without dropping any profile."""
    changed = False
    sources: list[Any] = []
    if isinstance(top_raw, dict):
        for k in ("custom_presets", "custom_profiles", "saved_profiles"):
            if k in top_raw:
                sources.append(top_raw.get(k))
                changed = True
    for k in ("custom_profiles", "saved_profiles"):
        if k in meta:
            sources.append(meta.pop(k, None))
            changed = True
    raw_main = meta.get("custom_presets")
    if not isinstance(raw_main, dict):
        changed = True
    sources.append(raw_main)

    normalized: dict[str, dict[str, Any]] = {}

    def _ingest_entry(raw_name: Any, raw_val: Any) -> None:
        nonlocal changed
        name = str(raw_name or "").strip()
        if not name:
            changed = True
            return
        if isinstance(raw_val, list):
            tools_from_list = {
                str(tid).strip(): {"in_workspace": True, "enabled": True}
                for tid in raw_val
                if str(tid).strip()
            }
            normalized[name] = {
                "name": name,
                "saved_at": "",
                "enabled_count": len(tools_from_list),
                "tools": tools_from_list,
            }
            changed = True
            return
        if not isinstance(raw_val, dict):
            changed = True
            return
        entry = dict(raw_val)
        if entry.get("name") != name:
            entry["name"] = name
            changed = True
        raw_ts = entry.get("saved_at")
        safe_ts = "" if raw_ts is None else str(raw_ts)
        if raw_ts != safe_ts or "saved_at" not in entry:
            entry["saved_at"] = safe_ts
            changed = True
        raw_tools = entry.get("tools")
        if isinstance(raw_tools, dict):
            tools_map = raw_tools
        elif isinstance(raw_tools, list) or isinstance(entry.get("enable"), list):
            src_list = raw_tools if isinstance(raw_tools, list) else entry.get("enable", [])
            tools_map = {
                str(tid).strip(): {"in_workspace": True, "enabled": True}
                for tid in src_list
                if str(tid).strip()
            }
            entry["tools"] = tools_map
            changed = True
        else:
            tools_map = {}
            entry["tools"] = tools_map
            changed = True

        derived_cnt = sum(1 for tv in tools_map.values() if isinstance(tv, dict) and tv.get("enabled"))
        raw_cnt = entry.get("enabled_count")
        if tools_map:
            safe_cnt = derived_cnt
        else:
            try:
                safe_cnt = max(0, int(raw_cnt)) if raw_cnt is not None else 0
            except (TypeError, ValueError):
                safe_cnt = 0
        if raw_cnt != safe_cnt or not isinstance(raw_cnt, int):
            entry["enabled_count"] = safe_cnt
            changed = True
        normalized[name] = entry

    for src in sources:
        if isinstance(src, dict):
            for k, v in src.items():
                _ingest_entry(k, v)
        elif isinstance(src, list):
            changed = True
            for item in src:
                if isinstance(item, dict):
                    nm = item.get("name") or item.get("title") or item.get("id")
                    _ingest_entry(nm, item)

    meta["custom_presets"] = normalized
    return normalized, changed


class StateStore:
    """Persist tool states, 94 Blender skills, profiles, projects, and user preferences."""

    _LEGACY_DUMMY_DB_URIS: frozenset[str] = frozenset(
        {
            "postgresql://localhost:5432/postgres",
            "mongodb://127.0.0.1:27017",
            "redis://127.0.0.1:6379/0",
        }
    )

    def __init__(self, state_file: pathlib.Path, vault: WindowsDpapiVault | None = None) -> None:
        self.state_file = state_file
        self.vault = vault
        self._store_lock = threading.RLock()
        self.state_file.parent.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _stage_secret_while_locked(meta: dict[str, Any], vk: str, plain_val: str) -> None:
        pending = meta.get("_pending_vault_dpapi")
        if not isinstance(pending, dict):
            pending = {}
            meta["_pending_vault_dpapi"] = pending
        pending[vk] = WindowsDpapiVault.protect_staging_value(plain_val)

    def flush_pending_vault_migrations(
        self,
        meta: dict[str, Any],
        eff_vault: WindowsDpapiVault | None = None,
    ) -> bool:
        """Promote session-DPAPI staged secrets into the unlocked Master Passphrase vault."""
        v = eff_vault or self.vault
        if v is None or v.is_locked():
            return False
        pending = meta.get("_pending_vault_dpapi")
        if not isinstance(pending, dict) or not pending:
            return False
        remaining: dict[str, str] = {}
        changed = False
        for vk, enc in list(pending.items()):
            if not isinstance(vk, str) or not isinstance(enc, str) or not vk or not enc:
                changed = True
                continue
            try:
                plain = WindowsDpapiVault.unprotect_staging_value(enc)
                if plain and (not v.has_key_entry(vk) or contains_embedded_secret(plain)):
                    v.set_secret(vk, plain)
                changed = True
            except Exception:
                remaining[vk] = enc
        if remaining:
            meta["_pending_vault_dpapi"] = remaining
        else:
            meta.pop("_pending_vault_dpapi", None)
        return changed

    def _migrate_tool_secret_in_ram(
        self,
        t: ToolSpec,
        eff_vault: WindowsDpapiVault | None,
        meta: dict[str, Any] | None = None,
    ) -> bool:
        """Move any legacy URI or embedded secret out of ``t.param_value`` into DPAPI vault (or safe DPAPI staging)."""
        pv = (t.param_value or "").strip()
        if not pv:
            return False
        is_db_uri_tool = t.id in ("postgres_mcp", "mongodb_mcp", "redis_mcp")
        has_secret = contains_embedded_secret(pv)
        if not is_db_uri_tool and not has_secret:
            return False

        if is_db_uri_tool and pv in self._LEGACY_DUMMY_DB_URIS:
            t.param_value = ""
            return True

        vk = t.vault_key_name or auto_vault_key_for_tool(t.id)
        if not t.vault_key_name:
            t.vault_key_name = vk
        if eff_vault is not None and not eff_vault.is_locked():
            if not eff_vault.has_key_entry(vk) or has_secret:
                eff_vault.set_secret(vk, pv)
            t.param_value = ""
            return True
        if meta is not None:
            self._stage_secret_while_locked(meta, vk, pv)
            t.param_value = ""
            return True
        return False

    def _scrub_custom_presets_in_meta(
        self,
        meta: dict[str, Any],
        by_id: dict[str, ToolSpec],
        eff_vault: WindowsDpapiVault | None,
    ) -> bool:
        """Scrub and migrate any DB URI or embedded secret inside ``meta['custom_presets']`` into DPAPI vault."""
        presets = meta.get("custom_presets")
        if not isinstance(presets, dict):
            return False
        scrubbed = False
        for pdata in presets.values():
            if not isinstance(pdata, dict):
                continue
            tools_map = pdata.get("tools")
            if not isinstance(tools_map, dict):
                continue
            for tid, tcfg in tools_map.items():
                if not isinstance(tcfg, dict):
                    continue
                pv = str(tcfg.get("param_value") or "").strip()
                if not pv:
                    continue
                is_db_uri_tool = tid in ("postgres_mcp", "mongodb_mcp", "redis_mcp")
                has_secret = contains_embedded_secret(pv)
                if not is_db_uri_tool and not has_secret:
                    continue
                if is_db_uri_tool and pv in self._LEGACY_DUMMY_DB_URIS:
                    tcfg["param_value"] = ""
                    scrubbed = True
                    continue
                spec = by_id.get(tid)
                vk = (spec.vault_key_name if spec and spec.vault_key_name else "") or auto_vault_key_for_tool(tid)
                if spec is not None and not spec.vault_key_name:
                    spec.vault_key_name = vk
                if eff_vault is not None and not eff_vault.is_locked():
                    if not eff_vault.has_key_entry(vk) or has_secret:
                        eff_vault.set_secret(vk, pv)
                else:
                    self._stage_secret_while_locked(meta, vk, pv)
                tcfg["param_value"] = ""
                scrubbed = True
        return scrubbed

    def load_into(
        self,
        tools: list[ToolSpec],
        vault: WindowsDpapiVault | None = None,
        *,
        appdata_dir: pathlib.Path | None = None,
        home_dir: pathlib.Path | None = None,
        npx_roots: list[pathlib.Path] | None = None,
    ) -> tuple[set[str], dict[str, Any]]:
        with self._store_lock:
            eff_vault = vault or self.vault
            active_skills = set(DEFAULT_ACTIVE_BLENDER_SKILLS)
            meta: dict[str, Any] = {
                "theme": "dark",
                "minimize_to_tray": False,
                "auto_detect_apps": True,
                "first_run_dismissed": False,
                "projects": default_projects_map(),
                "checked_blender_skills": [],
                "sort_key": "enabled",
                "sort_desc": True,
                "active_profile": "",
                "custom_presets": {},
            }
            if not self.state_file.is_file():
                return active_skills, meta
            try:
                raw = json.loads(self.state_file.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("State root must be a JSON object")
            except Exception:
                with contextlib.suppress(OSError):
                    shutil.copyfile(self.state_file, self.state_file.with_suffix(".json.corrupt.bak"))
                return active_skills, meta

            # Existing users who already had a state file shouldn't see the first-run welcome banner
            meta["first_run_dismissed"] = True

            if isinstance(raw.get("blender_skills"), dict):
                active_skills = {
                    str(k).strip()
                    for k, v in raw["blender_skills"].items()
                    if str(k).strip() and bool(v)
                }
            elif isinstance(raw.get("active_blender_skills"), list):
                active_skills = set(raw["active_blender_skills"])
            saved_meta = raw.get("meta", {})
            saved_projs = saved_meta.get("projects", {})
            merged_projs = default_projects_map()
            if isinstance(saved_projs, dict):
                for k, v in saved_projs.items():
                    v_str = str(v).strip()
                    if v_str:
                        merged_projs[str(k)] = v_str
            if isinstance(saved_meta, dict):
                meta.update(saved_meta)
            meta["projects"] = merged_projs

            # Migrate legacy sort_key values -> "enabled"
            if meta.get("sort_key") in ("usage", "mode"):
                meta["sort_key"] = "enabled"

            # Migrate legacy list active_profiles -> single active_profile key if empty
            if not meta.get("active_profile") and isinstance(meta.get("active_profiles"), list):
                ap = meta["active_profiles"]
                if len(ap) == 1:
                    meta["active_profile"] = f"builtin:{ap[0]}"

            _legacy_prof_map = {
                "builtin:unity_game": "builtin:unity_shader",
                "builtin:asset_3d": "builtin:modeling_3d",
                "builtin:web_release": "builtin:web_security",
                "builtin:zero_token": "builtin:token_saver_only",
            }
            cur_ap = str(meta.get("active_profile") or "")
            if cur_ap in _legacy_prof_map:
                meta["active_profile"] = _legacy_prof_map[cur_ap]

            _norm_presets, presets_migrated = normalize_custom_presets(meta, top_raw=raw)
            scrubbed_any = self.flush_pending_vault_migrations(meta, eff_vault) or presets_migrated
            by_id = {t.id: t for t in tools}
            tools_raw = raw.get("tools", {})
            if not isinstance(tools_raw, dict):
                tools_raw = {}
            for tid, tdata in tools_raw.items():
                if not isinstance(tdata, dict):
                    continue
                if tid in by_id:
                    t = by_id[tid]
                    if "in_workspace" in tdata:
                        t.in_workspace = bool(tdata["in_workspace"])
                    elif tdata.get("enabled"):
                        t.in_workspace = True
                    if "installed" in tdata:
                        t.installed = bool(tdata["installed"])
                    elif t.in_workspace:
                        t.installed = True
                    if tdata.get("auth_mode") in ("key", "oauth"):
                        t.auth_mode = str(tdata["auth_mode"])
                    t.enabled = bool(tdata.get("enabled", t.enabled))
                    if t.enabled and t.installed and not t.in_workspace:
                        t.in_workspace = True
                    if not t.in_workspace:
                        t.enabled = False
                    if isinstance(tdata.get("clients"), dict):
                        t.clients.update({k: bool(v) for k, v in tdata["clients"].items()})
                    if t.scope_selectable and "project_scope" in tdata:
                        sc = str(tdata["project_scope"])
                        t.project_scope = sc if (sc == "GLOBAL" or sc in merged_projs) else "GLOBAL"
                    if t.modes:
                        t.mode_index = max(0, min(int(tdata.get("mode_index", t.mode_index)), len(t.modes) - 1))
                    else:
                        t.mode_index = 0
                    if not t.vault_key_name and str(tdata.get("vault_key_name", "")).startswith("AICONOMY_PARAM_"):
                        t.vault_key_name = str(tdata["vault_key_name"])
                    t.param_value = str(tdata.get("param_value", t.param_value))
                    if self._migrate_tool_secret_in_ram(t, eff_vault, meta=meta):
                        scrubbed_any = True
                    if t.id in ("serena", "unity_mcp", "blender_mcp") and t.param_value.isdigit():
                        p_int = int(t.param_value)
                        if 1 <= p_int <= 65535:
                            t.port = p_int
                    resolved_ver, ver_migrated = _resolve_builtin_tool_version_on_load(
                        t,
                        tdata,
                        merged_projs,
                        appdata_dir=appdata_dir,
                        home_dir=home_dir,
                        npx_roots=npx_roots,
                    )
                    t.version = resolved_ver
                    if ver_migrated:
                        scrubbed_any = True
                    from .plugins import sync_pinned_version_on_tool

                    sync_pinned_version_on_tool(t, t.version)
                    opt_map = tdata.get("options", {})
                    if isinstance(opt_map, dict):
                        for opt in t.options:
                            if opt.key in opt_map:
                                opt.enabled = bool(opt_map[opt.key])
                    raw_sub_map = tdata.get("subskills")
                    raw_dis_sub = tdata.get("disabled_subskills")
                    if isinstance(raw_sub_map, dict):
                        t.disabled_subskills = sorted(
                            {
                                str(k).strip()
                                for k, v in raw_sub_map.items()
                                if str(k).strip() and not bool(v)
                            }
                        )
                    elif isinstance(raw_dis_sub, list):
                        t.disabled_subskills = sorted({str(s).strip() for s in raw_dis_sub if str(s).strip()})
                    if t.kind == "skill_pack" and t.id != "blender_skills" and not t.mcp_server_key:
                        t.has_gear = True
                        t.gear_kind = "skill_pack"
                elif tdata.get("_custom"):
                    try:
                        raw_name = str(tdata.get("name") or "").strip()
                        if not raw_name:
                            continue
                        raw_modes = [str(m) for m in (tdata.get("modes") or []) if m is not None]
                        raw_midx = int(tdata.get("mode_index", 0) or 0)
                        safe_midx = max(0, min(raw_midx, len(raw_modes) - 1)) if raw_modes else 0
                        scope_sel = bool(tdata.get("scope_selectable", True))
                        raw_sc = str(tdata.get("project_scope", "GLOBAL"))
                        safe_sc = (
                            (raw_sc if (raw_sc == "GLOBAL" or raw_sc in merged_projs) else "GLOBAL")
                            if scope_sel
                            else "GLOBAL"
                        )
                        raw_clients = tdata.get("clients")
                        safe_clients = (
                            {str(k): bool(v) for k, v in raw_clients.items()}
                            if isinstance(raw_clients, dict)
                            else {"AGY": True, "CDX": True, "CLD": False, "CUR": False}
                        )
                        cust_opts: list[CheckOption] = []
                        for o in tdata.get("custom_options") or []:
                            if isinstance(o, dict) and o.get("key") and o.get("label"):
                                cust_opts.append(
                                    CheckOption(
                                        str(o["key"]),
                                        str(o["label"]),
                                        bool(o.get("enabled", False)),
                                        str(o.get("help_text", "")),
                                    )
                                )
                        cust_t = ToolSpec(
                            id=str(tid),
                            name=raw_name,
                            kind=normalize_tool_kind(str(tdata.get("kind", "stdio"))),
                            version=str(tdata.get("version", "v1.0.0")),
                            repo_url=str(tdata.get("repo_url", "")),
                            schema_tokens=int(tdata.get("schema_tokens", 1800) or 1800),
                            summary=str(tdata.get("summary", "")),
                            details=str(tdata.get("details", "")),
                            when_to_use=str(tdata.get("when_to_use", "")),
                            enabled=bool(tdata.get("enabled", True)) and bool(tdata.get("in_workspace", True)),
                            clients=safe_clients,
                            scope_selectable=scope_sel,
                            project_scope=safe_sc,
                            fixed_location_label=str(tdata.get("fixed_location_label", "")),
                            modes=raw_modes,
                            mode_index=safe_midx,
                            has_gear=bool(
                                tdata.get("has_gear", False)
                                or (normalize_tool_kind(str(tdata.get("kind", ""))) == "skill_pack" and not str(tdata.get("mcp_server_key", "")))
                            ),
                            gear_kind=(
                                "skill_pack"
                                if normalize_tool_kind(str(tdata.get("kind", ""))) == "skill_pack" and not str(tdata.get("mcp_server_key", ""))
                                else str(tdata.get("gear_kind", "standard") or "standard")
                            ),
                            disabled_subskills=(
                                sorted(
                                    {
                                        str(k).strip()
                                        for k, v in tdata["subskills"].items()
                                        if str(k).strip() and not bool(v)
                                    }
                                )
                                if isinstance(tdata.get("subskills"), dict)
                                else (
                                    sorted({str(s).strip() for s in tdata.get("disabled_subskills", []) if str(s).strip()})
                                    if isinstance(tdata.get("disabled_subskills"), list)
                                    else []
                                )
                            ),
                            param_label=str(tdata.get("param_label", "")),
                            param_value=str(tdata.get("param_value", "")),
                            param_help=str(tdata.get("param_help", "")),
                            param_arg_flag=str(tdata.get("param_arg_flag", "")),
                            param_env_var=str(tdata.get("param_env_var", "")),
                            vault_key_name=str(tdata.get("vault_key_name", "")),
                            vault_key_required=bool(tdata.get("vault_key_required", False)),
                            vault_key_desc=str(tdata.get("vault_key_desc", "")),
                            auth_mode=str(tdata.get("auth_mode", "key")),
                            in_workspace=bool(tdata.get("in_workspace", True)),
                            installed=bool(tdata.get("installed", True)),
                            category=str(tdata.get("category", "coding_dev")),
                            install_cmd=str(tdata.get("install_cmd", "")),
                            mcp_server_key=str(tdata.get("mcp_server_key", tid)),
                            mcp_command=str(tdata.get("mcp_command", "")),
                            mcp_args=[str(a) for a in (tdata.get("mcp_args") or [])],
                            ai_question_hint=str(
                                tdata.get(
                                    "ai_question_hint",
                                    "How should I optimize this tool's settings for my project?",
                                )
                            ),
                            tags=[str(x) for x in (tdata.get("tags") or ["automation"]) if x],
                            options=cust_opts,
                        )
                    except Exception:
                        continue
                    if self._migrate_tool_secret_in_ram(cust_t, eff_vault, meta=meta):
                        scrubbed_any = True
                    tools.append(cust_t)

            by_id_all = {t.id: t for t in tools}
            if self._scrub_custom_presets_in_meta(meta, by_id_all, eff_vault):
                scrubbed_any = True

            if scrubbed_any:
                with contextlib.suppress(OSError):
                    self.save(tools, active_skills, meta, set(by_id.keys()))
            return active_skills, meta

    def serialize(
        self,
        tools: list[ToolSpec],
        active_skills: set[str],
        meta: dict[str, Any],
        default_ids: set[str],
        *,
        for_export: bool = False,
        home_dir: pathlib.Path | None = None,
    ) -> dict[str, Any]:
        with self._store_lock:
            normalize_custom_presets(meta)
            self.flush_pending_vault_migrations(meta, self.vault)
            by_id_all = {t.id: t for t in tools}
            self._scrub_custom_presets_in_meta(meta, by_id_all, self.vault)
            eff_home = home_dir or pathlib.Path.home()
            discover_pack_fn = None
            if for_export:
                from .mcp_config import discover_custom_skill_pack_items

                discover_pack_fn = discover_custom_skill_pack_items

            tools_dict: dict[str, Any] = {}
            for t in tools:
                self._migrate_tool_secret_in_ram(t, self.vault, meta=meta)
                safe_pv = "" if contains_embedded_secret(t.param_value) else t.param_value
                entry: dict[str, Any] = {
                    "name": t.name,
                    "version": t.version,
                    "repo_url": t.repo_url,
                    "in_workspace": bool(getattr(t, "in_workspace", True)),
                    "installed": bool(getattr(t, "installed", getattr(t, "in_workspace", True))),
                    "auth_mode": str(getattr(t, "auth_mode", "key")),
                    "enabled": bool(t.enabled and getattr(t, "in_workspace", True)),
                    "clients": dict(t.clients),
                    "project_scope": t.project_scope,
                    "mode_index": t.mode_index,
                    "param_value": safe_pv,
                    "options": {o.key: o.enabled for o in t.options},
                }
                dis_sub_set = {
                    str(s).strip()
                    for s in (getattr(t, "disabled_subskills", None) or [])
                    if str(s).strip()
                }
                emitted_subskills_map = False
                if for_export:
                    entry["kind"] = normalize_tool_kind(t.kind)
                    if t.summary:
                        entry["summary"] = t.summary
                    if t.modes:
                        entry["available_modes"] = list(t.modes)
                    if t.id == "blender_skills":
                        entry["skills_ref"] = "Edit top-level 'blender_skills' (true/false map for all Blender skills)."
                    elif (
                        discover_pack_fn is not None
                        and t.kind == "skill_pack"
                        and not t.mcp_server_key
                    ):
                        pack_items = discover_pack_fn(t.id, agents_root=eff_home / ".agents")
                        all_sub_ids = sorted(
                            {str(it.get("id") or "").strip() for it in pack_items if str(it.get("id") or "").strip()}
                            | dis_sub_set
                        )
                        if all_sub_ids:
                            entry["subskills"] = {sid: (sid not in dis_sub_set) for sid in all_sub_ids}
                            emitted_subskills_map = True

                if dis_sub_set and not emitted_subskills_map:
                    entry["disabled_subskills"] = sorted(dis_sub_set)
                if t.vault_key_name.startswith("AICONOMY_PARAM_"):
                    entry["vault_key_name"] = t.vault_key_name
                if t.id not in default_ids:
                    safe_args = [a for a in t.mcp_args if not contains_embedded_secret(str(a))]
                    entry.update(
                        {
                            "_custom": True,
                            "kind": normalize_tool_kind(t.kind),
                            "category": getattr(t, "category", "coding_dev"),
                            "version": t.version,
                            "repo_url": t.repo_url,
                            "schema_tokens": t.schema_tokens,
                            "summary": t.summary,
                            "details": t.details,
                            "when_to_use": t.when_to_use,
                            "scope_selectable": t.scope_selectable,
                            "fixed_location_label": t.fixed_location_label,
                            "modes": t.modes,
                            "has_gear": t.has_gear,
                            "param_label": t.param_label,
                            "param_value": safe_pv,
                            "param_help": t.param_help,
                            "param_arg_flag": getattr(t, "param_arg_flag", ""),
                            "param_env_var": getattr(t, "param_env_var", ""),
                            "vault_key_name": t.vault_key_name,
                            "vault_key_required": t.vault_key_required,
                            "vault_key_desc": getattr(t, "vault_key_desc", ""),
                            "install_cmd": "" if contains_embedded_secret(t.install_cmd) else t.install_cmd,
                            "mcp_server_key": t.mcp_server_key,
                            "mcp_command": t.mcp_command,
                            "mcp_args": safe_args,
                            "ai_question_hint": t.ai_question_hint,
                            "tags": list(t.tags),
                            "custom_options": [
                                {"key": o.key, "label": o.label, "enabled": o.enabled, "help_text": o.help_text}
                                for o in t.options
                            ],
                        }
                    )
                tools_dict[t.id] = entry

            if for_export:
                all_blender_names: set[str] = set(BLENDER_SKILLS_94) | {
                    str(s).strip() for s in active_skills if str(s).strip()
                }
                bs_root = eff_home / ".gemini" / "config" / "plugins" / "blender-skills"
                for sub_nm in ("skills", "skills_disabled"):
                    sd = bs_root / sub_nm
                    if sd.is_dir():
                        try:
                            for child in sd.iterdir():
                                if child.is_dir() and child.name != "references" and (child / "SKILL.md").is_file():
                                    all_blender_names.add(child.name)
                        except OSError:
                            pass
                blender_map = {nm: (nm in active_skills) for nm in sorted(all_blender_names)}
                return {
                    "_ai_edit_guide": (
                        "AI-editable AIconomy settings snapshot. Both enabled (true) and disabled (false) tools and skills are listed. "
                        "Flip tools.<id>.enabled (and in_workspace: true if adding a library tool), tools.<id>.clients, tools.<id>.options, "
                        "tools.<id>.mode_index (see available_modes), tools.<id>.subskills (true/false), and top-level blender_skills (true/false), "
                        "then re-import this JSON in AIconomy to apply all changes."
                    ),
                    "exported_at": dt.datetime.now().isoformat(timespec="seconds"),
                    "blender_skills": blender_map,
                    "meta": meta,
                    "tools": tools_dict,
                }

            return {
                "exported_at": dt.datetime.now().isoformat(timespec="seconds"),
                "active_blender_skills": sorted(active_skills),
                "meta": meta,
                "tools": tools_dict,
            }

    def save(
        self, tools: list[ToolSpec], active_skills: set[str], meta: dict[str, Any], default_ids: set[str]
    ) -> None:
        with self._store_lock:
            payload = self.serialize(tools, active_skills, meta, default_ids)
            _atomic_write_text(self.state_file, json.dumps(payload, ensure_ascii=False, indent=2))
