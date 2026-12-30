"""Engram: O(1) spatial and app-profile memory for Kessel.

A tiny SQLite store (no daemon) that remembers, per application, whether
structured (a11y) inspection tends to return nothing and where UI targets
were last seen, as window-normalized coordinates. Lookups are primary-key
reads (<1 ms). The store never raises on disk/SQLite errors: it degrades to
a silent no-op so callers can treat it as purely advisory.
"""

from __future__ import annotations

import ntpath
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

ENV_DB = "KESSEL_ENGRAM_DB"
BUSY_TIMEOUT_MS = 1500
EMPTY_STREAK_THRESHOLD = 2
BOOT_EMA_ALPHA = 0.3

_NON_KEY = re.compile(r"[^a-z0-9_]+")


def _is_windows(platform: str | None = None) -> bool:
    if platform is not None:
        plat = str(platform).lower()
        return plat in ("win32", "nt", "windows") or plat.startswith("win")
    return os.name == "nt" or sys.platform.lower() in ("win32", "nt", "windows")


def _env_value(env: Mapping[str, str] | None, key: str) -> str:
    source = os.environ if env is None else env
    if key in source:
        return source.get(key) or ""
    wanted = key.casefold()
    for name, value in source.items():
        if str(name).casefold() == wanted:
            return str(value or "")
    return ""


def _home_dir(env: Mapping[str, str] | None) -> Path:
    raw = _env_value(env, "USERPROFILE") or _env_value(env, "HOME")
    if raw:
        return Path(raw)
    return Path.home()


def _join_path(base: str | Path, *parts: str) -> Path:
    text = str(base)
    if os.name == "nt" or "\\" in text or (len(text) > 1 and text[1] == ":"):
        return Path(ntpath.normpath(ntpath.join(text, *parts)))
    return Path(text).joinpath(*parts)


def default_db_path(
    env: Mapping[str, str] | None = None, platform: str | None = None
) -> Path:
    """Engram database path: ``%LOCALAPPDATA%\\kessel`` on Windows, XDG-style on POSIX."""
    override = _env_value(env, ENV_DB).strip()
    if override and override.lower() not in ("off", "none"):
        return Path(override).expanduser()
    if _is_windows(platform):
        local = _env_value(env, "LOCALAPPDATA")
        base = local if local else str(_home_dir(env) / "AppData" / "Local")
        return _join_path(base, "kessel", "engram.db")
    return Path.home() / ".local/share/kessel/engram.db"


DEFAULT_DB_PATH = default_db_path()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS app_profiles (
    app_key TEXT PRIMARY KEY,
    app TEXT NOT NULL,
    preferred_mode TEXT NOT NULL DEFAULT 'auto',
    empty_structured_streak INTEGER NOT NULL DEFAULT 0,
    last_structured_count INTEGER NOT NULL DEFAULT 0,
    avg_boot_ms REAL NOT NULL DEFAULT 0,
    samples INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ui_anchors (
    app_key TEXT NOT NULL,
    target_key TEXT NOT NULL,
    app TEXT NOT NULL,
    anchor_text TEXT NOT NULL DEFAULT '',
    norm_x REAL NOT NULL,
    norm_y REAL NOT NULL,
    submit_works INTEGER,
    hits INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL,
    PRIMARY KEY (app_key, target_key)
);
CREATE INDEX IF NOT EXISTS idx_ui_anchors_app ON ui_anchors(app_key);
CREATE INDEX IF NOT EXISTS idx_ui_anchors_updated ON ui_anchors(updated_at);
CREATE INDEX IF NOT EXISTS idx_app_profiles_updated ON app_profiles(updated_at);
"""


@dataclass
class AppProfile:
    app: str
    preferred_mode: str
    empty_structured_streak: int
    last_structured_count: int
    avg_boot_ms: float
    samples: int
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AnchorEntry:
    app: str
    target_key: str
    anchor_text: str
    norm_x: float
    norm_y: float
    submit_works: bool | None
    hits: int
    updated_at: float

    def to_pixels(self, win_w: int, win_h: int) -> tuple[float, float]:
        return (self.norm_x * win_w, self.norm_y * win_h)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


class EngramStore:
    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        clock_fn: Callable[[], float] = time.time,
        env: Mapping[str, str] | None = None,
        platform: str | None = None,
    ) -> None:
        self._clock = clock_fn
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        if db_path is None:
            override = _env_value(env, ENV_DB)
            if override is not None and override.strip().lower() in ("off", "none"):
                return
            db_path = default_db_path(env=env, platform=platform)
        try:
            target = str(db_path)
            if target != ":memory:":
                Path(target).expanduser().parent.mkdir(parents=True, exist_ok=True)
                target = str(Path(target).expanduser())
            conn = sqlite3.connect(
                target,
                timeout=BUSY_TIMEOUT_MS / 1000.0,
                isolation_level=None,
                check_same_thread=False,
            )
            try:
                conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
                if target != ":memory:":
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                conn.executescript(_SCHEMA)
            except Exception:
                conn.close()
                raise
            self._conn = conn
        except (sqlite3.Error, OSError, ValueError):
            self._conn = None

    @property
    def enabled(self) -> bool:
        return self._conn is not None

    @staticmethod
    def normalize_key(text: str) -> str:
        decomposed = unicodedata.normalize("NFKD", str(text).casefold())
        stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
        return _NON_KEY.sub("", stripped)

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """Serialized write transaction; raises sqlite3.Error on failure."""
        with self._lock:
            conn = self._conn
            assert conn is not None
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    # ---- app profiles -------------------------------------------------

    @staticmethod
    def _profile_from_row(row: tuple) -> AppProfile:
        return AppProfile(
            app=row[0],
            preferred_mode=row[1],
            empty_structured_streak=int(row[2]),
            last_structured_count=int(row[3]),
            avg_boot_ms=float(row[4]),
            samples=int(row[5]),
            updated_at=float(row[6]),
        )

    _PROFILE_COLS = (
        "app, preferred_mode, empty_structured_streak, last_structured_count, "
        "avg_boot_ms, samples, updated_at"
    )

    def get_profile(self, app: str) -> AppProfile | None:
        key = self.normalize_key(app)
        if self._conn is None or not key:
            return None
        try:
            with self._lock:
                row = self._conn.execute(
                    f"SELECT {self._PROFILE_COLS} FROM app_profiles WHERE app_key=?",
                    (key,),
                ).fetchone()
        except sqlite3.Error:
            return None
        return self._profile_from_row(row) if row else None

    def record_inspect(
        self,
        app: str,
        *,
        structured_count: int,
        latency_ms: float = 0.0,
        used_ocr: bool = False,
    ) -> AppProfile | None:
        # latency_ms / used_ocr are accepted for caller convenience; the
        # mode decision depends only on structured_count.
        key = self.normalize_key(app)
        if self._conn is None or not key:
            return None
        now = self._clock()
        try:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT empty_structured_streak FROM app_profiles WHERE app_key=?",
                    (key,),
                ).fetchone()
                streak = int(row[0]) if row else 0
                streak = streak + 1 if structured_count == 0 else 0
                if streak >= EMPTY_STREAK_THRESHOLD:
                    mode = "ocr"
                elif structured_count > 0:
                    mode = "structured"
                else:
                    mode = "auto"
                conn.execute(
                    "INSERT INTO app_profiles (app_key, app, preferred_mode, "
                    "empty_structured_streak, last_structured_count, updated_at) "
                    "VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(app_key) DO UPDATE SET app=excluded.app, "
                    "preferred_mode=excluded.preferred_mode, "
                    "empty_structured_streak=excluded.empty_structured_streak, "
                    "last_structured_count=excluded.last_structured_count, "
                    "updated_at=excluded.updated_at",
                    (key, app, mode, streak, int(structured_count), now),
                )
        except sqlite3.Error:
            return None
        return self.get_profile(app)

    def should_skip_structured(self, app: str, *, ttl_s: float = 300.0) -> bool:
        profile = self.get_profile(app)
        if profile is None:
            return False
        if profile.empty_structured_streak < EMPTY_STREAK_THRESHOLD:
            return False
        return (self._clock() - profile.updated_at) <= ttl_s

    def record_boot_ms(self, app: str, boot_ms: float) -> None:
        key = self.normalize_key(app)
        if self._conn is None or not key:
            return
        boot_ms = max(0.0, float(boot_ms))
        now = self._clock()
        try:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT avg_boot_ms, samples FROM app_profiles WHERE app_key=?",
                    (key,),
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO app_profiles (app_key, app, avg_boot_ms, "
                        "samples, updated_at) VALUES (?,?,?,?,?)",
                        (key, app, boot_ms, 1, now),
                    )
                    return
                avg, samples = float(row[0]), int(row[1])
                if samples <= 0:
                    new_avg = boot_ms
                else:
                    new_avg = BOOT_EMA_ALPHA * boot_ms + (1 - BOOT_EMA_ALPHA) * avg
                conn.execute(
                    "UPDATE app_profiles SET avg_boot_ms=?, samples=?, "
                    "empty_structured_streak=0, updated_at=? WHERE app_key=?",
                    (new_avg, samples + 1, now, key),
                )
        except sqlite3.Error:
            return

    # ---- anchors ------------------------------------------------------

    _ANCHOR_COLS = (
        "app, target_key, anchor_text, norm_x, norm_y, submit_works, hits, updated_at"
    )

    @staticmethod
    def _anchor_from_row(row: tuple) -> AnchorEntry:
        return AnchorEntry(
            app=row[0],
            target_key=row[1],
            anchor_text=row[2],
            norm_x=float(row[3]),
            norm_y=float(row[4]),
            submit_works=None if row[5] is None else bool(row[5]),
            hits=int(row[6]),
            updated_at=float(row[7]),
        )

    def _read_anchor(self, app_key: str, target_key: str) -> AnchorEntry | None:
        with self._lock:
            row = self._conn.execute(  # type: ignore[union-attr]
                f"SELECT {self._ANCHOR_COLS} FROM ui_anchors "
                "WHERE app_key=? AND target_key=?",
                (app_key, target_key),
            ).fetchone()
        return self._anchor_from_row(row) if row else None

    def remember_anchor(
        self,
        app: str,
        target_key: str,
        *,
        anchor_text: str,
        rel_x: float,
        rel_y: float,
        win_w: int,
        win_h: int,
        submit_works: bool | None = None,
    ) -> AnchorEntry | None:
        key = self.normalize_key(app)
        tkey = self.normalize_key(target_key)
        if self._conn is None or not key or not tkey or win_w <= 0 or win_h <= 0:
            return None
        nx = _clamp01(rel_x / win_w)
        ny = _clamp01(rel_y / win_h)
        now = self._clock()
        try:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT hits, submit_works FROM ui_anchors "
                    "WHERE app_key=? AND target_key=?",
                    (key, tkey),
                ).fetchone()
                if row is None:
                    sw = None if submit_works is None else int(bool(submit_works))
                    conn.execute(
                        "INSERT INTO ui_anchors (app_key, target_key, app, "
                        "anchor_text, norm_x, norm_y, submit_works, hits, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (key, tkey, app, anchor_text, nx, ny, sw, 1, now),
                    )
                else:
                    sw = row[1] if submit_works is None else int(bool(submit_works))
                    conn.execute(
                        "UPDATE ui_anchors SET app=?, anchor_text=?, norm_x=?, "
                        "norm_y=?, submit_works=?, hits=hits+1, updated_at=? "
                        "WHERE app_key=? AND target_key=?",
                        (app, anchor_text, nx, ny, sw, now, key, tkey),
                    )
        except sqlite3.Error:
            return None
        try:
            return self._read_anchor(key, tkey)
        except sqlite3.Error:
            return None

    def lookup_anchor(
        self, app: str, target_key: str, *, ttl_s: float = 604800.0
    ) -> AnchorEntry | None:
        key = self.normalize_key(app)
        tkey = self.normalize_key(target_key)
        if self._conn is None or not key or not tkey:
            return None
        try:
            entry = self._read_anchor(key, tkey)
        except sqlite3.Error:
            return None
        if entry is None or (self._clock() - entry.updated_at) > ttl_s:
            return None
        return entry

    def invalidate_anchor(self, app: str, target_key: str) -> bool:
        key = self.normalize_key(app)
        tkey = self.normalize_key(target_key)
        if self._conn is None or not key or not tkey:
            return False
        try:
            with self._tx() as conn:
                cur = conn.execute(
                    "DELETE FROM ui_anchors WHERE app_key=? AND target_key=?",
                    (key, tkey),
                )
                return cur.rowcount > 0
        except sqlite3.Error:
            return False

    # ---- summary ------------------------------------------------------

    def hints_for_app(self, app: str) -> dict:
        key = self.normalize_key(app)
        if self._conn is None or not key:
            return {}
        profile = self.get_profile(app)
        try:
            with self._lock:
                rows = self._conn.execute(
                    f"SELECT {self._ANCHOR_COLS} FROM ui_anchors WHERE app_key=? "
                    "ORDER BY hits DESC, target_key",
                    (key,),
                ).fetchall()
        except sqlite3.Error:
            rows = []
        if profile is None and not rows:
            return {}
        anchors: dict[str, dict[str, Any]] = {}
        for row in rows:
            a = self._anchor_from_row(row)
            anchors[a.target_key] = {
                "text": a.anchor_text,
                "norm": [a.norm_x, a.norm_y],
                "submit_works": a.submit_works,
            }
        return {
            "preferred_mode": profile.preferred_mode if profile else "auto",
            "skip_structured": self.should_skip_structured(app),
            "avg_boot_ms": profile.avg_boot_ms if profile else 0.0,
            "anchors": anchors,
        }

    def close(self) -> None:
        with self._lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def __del__(self) -> None:
        # Windows cannot unlink a SQLite file while a handle is still open; release it on garbage collection.
        try:
            self.close()
        except Exception:
            pass
