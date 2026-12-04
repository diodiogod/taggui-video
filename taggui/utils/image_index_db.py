"""Database caching for image dimensions and metadata to speed up directory loading."""

import hashlib
import json
import math
import re
import sqlite3
import shutil
import time
import threading
import sys
from collections import OrderedDict
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Optional, List, Dict, Any
from utils.review_marks import (
    normalize_review_flags,
    normalize_review_rank,
    normalize_review_state,
)
from utils.settings import settings, DEFAULT_SETTINGS
from utils.search_text import matches_tag_search
from utils.background_progress import check_cancelled
from utils.sqlite_batches import execute_insert_batches
from utils.sidecar import preferred_taggui_sidecar_read_path, read_taggui_metadata
from utils.load_options import LimitedLoadOptions
from utils.ideogram_caption import (
    IdeogramCaptionError,
    discover_ideogram_caption,
    discover_ideogram_search_text,
    ideogram_caption_chips,
)
from utils.caption_annotations import caption_attention_counts, normalize_caption_entries


DB_VERSION = 11  # v11 adds structured review-mark persistence
ORDER_CACHE_VERSION = 3  # revision-owned, compact ordered views
RANDOM_ORDER_CACHE_VERSION = 4
_MIGRATABLE_DB_VERSIONS = frozenset({6, 7, 8, 9, 10})


class UnsupportedIndexVersion(Exception):
    """The folder index requires a compatible TagGUI version."""


def _check_index_version(conn):
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone():
        return
    row = conn.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
    if row is None:
        return
    try:
        version = int(row[0])
    except (TypeError, ValueError):
        version = None
    if version is None or not 1 <= version <= DB_VERSION:
        raise UnsupportedIndexVersion(
            f"This folder uses index version {row[0]!r}, which this TagGUI build "
            "cannot open. Open the folder with a compatible version of TagGUI."
        )


def _mapping_value(mapping: Any, key: str, default: Any = None) -> Any:
    if isinstance(mapping, dict):
        return mapping.get(key, default)
    try:
        return mapping[key]
    except Exception:
        return getattr(mapping, key, default)


def normalize_sidecar_rating(raw_rating: Any) -> float | None:
    if isinstance(raw_rating, bool) or not isinstance(raw_rating, (int, float)):
        return None
    rating_value = float(raw_rating)
    if not math.isfinite(rating_value):
        return None
    if 1.0 < rating_value <= 5.0:
        rating_value = rating_value / 5.0
    return max(0.0, min(1.0, rating_value))


def normalize_sidecar_bool(raw_value: Any) -> bool | None:
    if isinstance(raw_value, bool):
        return raw_value
    if isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
        if raw_value in (0, 0.0, 1, 1.0):
            return bool(raw_value)
    return None


def normalize_sidecar_timestamp(raw_value: Any) -> float | None:
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        return None
    timestamp_value = float(raw_value)
    if not math.isfinite(timestamp_value) or timestamp_value <= 0.0:
        return None
    return timestamp_value


def extract_sidecar_reaction_state(meta: Any) -> dict[str, Any] | None:
    if not isinstance(meta, dict) or meta.get('version') != 1:
        return None

    state: dict[str, Any] = {
        'rating': None,
        'love': None,
        'bomb': None,
        'reaction_updated_at': None,
    }
    if 'rating' in meta:
        state['rating'] = normalize_sidecar_rating(meta.get('rating'))
    if 'love' in meta:
        state['love'] = normalize_sidecar_bool(meta.get('love'))
    if 'bomb' in meta:
        state['bomb'] = normalize_sidecar_bool(meta.get('bomb'))
    if 'reaction_updated_at' in meta:
        state['reaction_updated_at'] = normalize_sidecar_timestamp(
            meta.get('reaction_updated_at')
        )
    return state


def extract_sidecar_review_state(meta: Any) -> dict[str, Any] | None:
    if not isinstance(meta, dict) or meta.get('version') != 1:
        return None

    state: dict[str, Any] = {
        'review_rank': None,
        'review_flags': None,
        'review_updated_at': None,
    }
    if 'review_rank' in meta:
        state['review_rank'] = normalize_review_rank(meta.get('review_rank'))
    if 'review_flags' in meta:
        state['review_flags'] = normalize_review_flags(meta.get('review_flags'))
    if 'review_updated_at' in meta:
        state['review_updated_at'] = normalize_sidecar_timestamp(
            meta.get('review_updated_at')
        )
    return state


def build_sidecar_reaction_recovery(db_state: Any, meta: Any) -> dict[str, Any] | None:
    sidecar_state = extract_sidecar_reaction_state(meta)
    if sidecar_state is None:
        return None

    try:
        db_rating = float(_mapping_value(db_state, 'rating', 0.0) or 0.0)
    except Exception:
        db_rating = 0.0
    db_rating = max(0.0, min(1.0, db_rating))
    db_love = bool(_mapping_value(db_state, 'love', False))
    db_bomb = bool(_mapping_value(db_state, 'bomb', False))
    db_reaction_updated_at = normalize_sidecar_timestamp(
        _mapping_value(db_state, 'reaction_updated_at')
    )

    sidecar_rating = sidecar_state.get('rating')
    sidecar_love = sidecar_state.get('love')
    sidecar_bomb = sidecar_state.get('bomb')
    sidecar_reaction_updated_at = sidecar_state.get('reaction_updated_at')

    sidecar_is_curated = (
        float(sidecar_rating or 0.0) > 0.0
        or sidecar_love is True
        or sidecar_bomb is True
    )
    if not sidecar_is_curated:
        return None

    next_rating = db_rating
    next_love = db_love
    next_bomb = db_bomb
    next_reaction_updated_at = db_reaction_updated_at
    changed = False

    if isinstance(sidecar_rating, float) and sidecar_rating > 0.0 and db_rating <= 0.0:
        next_rating = sidecar_rating
        changed = True
    if sidecar_love is True and not db_love:
        next_love = True
        changed = True
    if sidecar_bomb is True and not db_bomb:
        next_bomb = True
        changed = True
    if sidecar_reaction_updated_at is not None and db_reaction_updated_at is None:
        next_reaction_updated_at = sidecar_reaction_updated_at
        changed = True

    if not changed:
        return None

    return {
        'rating': float(next_rating or 0.0),
        'love': bool(next_love),
        'bomb': bool(next_bomb),
        'reaction_updated_at': next_reaction_updated_at,
    }


def build_sidecar_review_recovery(db_state: Any, meta: Any) -> dict[str, Any] | None:
    sidecar_state = extract_sidecar_review_state(meta)
    if sidecar_state is None:
        return None

    db_rank, db_flags = normalize_review_state(
        _mapping_value(db_state, 'review_rank', 0),
        _mapping_value(db_state, 'review_flags', 0),
    )
    db_review_updated_at = normalize_sidecar_timestamp(
        _mapping_value(db_state, 'review_updated_at')
    )

    sidecar_rank = sidecar_state.get('review_rank')
    sidecar_flags = sidecar_state.get('review_flags')
    sidecar_review_updated_at = sidecar_state.get('review_updated_at')

    has_sidecar_rank = sidecar_rank is not None
    has_sidecar_flags = sidecar_flags is not None
    if not has_sidecar_rank and not has_sidecar_flags and sidecar_review_updated_at is None:
        return None

    sidecar_rank_value, sidecar_flags_value = normalize_review_state(
        sidecar_rank if has_sidecar_rank else db_rank,
        sidecar_flags if has_sidecar_flags else db_flags,
    )

    if (
        sidecar_review_updated_at is not None
        and (
            db_review_updated_at is None
            or sidecar_review_updated_at > float(db_review_updated_at) + 1e-6
        )
    ):
        return {
            'review_rank': int(sidecar_rank_value),
            'review_flags': int(sidecar_flags_value),
            'review_updated_at': sidecar_review_updated_at,
        }

    next_rank = db_rank
    next_flags = db_flags
    next_review_updated_at = db_review_updated_at
    changed = False

    if has_sidecar_rank and db_rank <= 0 and sidecar_rank_value > 0:
        next_rank = int(sidecar_rank_value)
        changed = True
    if has_sidecar_flags:
        merged_flags = int(db_flags) | int(sidecar_flags_value)
        if merged_flags != int(db_flags):
            next_flags = merged_flags
            changed = True
    next_rank, next_flags = normalize_review_state(next_rank, next_flags)

    if sidecar_review_updated_at is not None and db_review_updated_at is None:
        next_review_updated_at = sidecar_review_updated_at
        changed = True

    if not changed:
        return None

    return {
        'review_rank': int(next_rank),
        'review_flags': int(next_flags),
        'review_updated_at': next_review_updated_at,
    }


def stable_random_sort_key(value: Any, seed: Any) -> int:
    """Return a deterministic 63-bit positive hash for seeded random ordering."""
    try:
        normalized_seed = int(seed or 0)
    except Exception:
        normalized_seed = 0
    normalized_value = '' if value is None else str(value)
    payload = f'{normalized_seed}:{normalized_value}'.encode('utf-8', 'surrogatepass')
    digest = hashlib.blake2b(payload, digest_size=8).digest()
    return int.from_bytes(digest, 'big', signed=False) & 0x7FFF_FFFF_FFFF_FFFF


class ImageIndexDB:
    """SQLite database for caching image dimensions and metadata."""

    DB_DIR_NAME = '.taggui'
    DB_FILE_NAME = 'index.db'
    LEGACY_DB_NAME = '.taggui_index.db'
    BUNDLE_SUFFIXES = ('', '-wal', '-shm')
    INTERNAL_DIR_NAMES = {DB_DIR_NAME, '.taggui_profiles'}
    RATING_MIGRATION_DONE_KEY = 'rating_migration_v1_done'
    RATING_MIGRATION_LAST_ID_KEY = 'rating_migration_v1_last_id'
    SIDECAR_REACTION_MIGRATION_DONE_KEY = 'sidecar_reaction_migration_v1_done'
    SIDECAR_REACTION_MIGRATION_LAST_ID_KEY = 'sidecar_reaction_migration_v1_last_id'
    SIDECAR_REVIEW_MIGRATION_DONE_KEY = 'sidecar_review_migration_v1_done'
    SIDECAR_REVIEW_MIGRATION_LAST_ID_KEY = 'sidecar_review_migration_v1_last_id'
    MARKING_MIGRATION_DONE_KEY = 'marking_migration_v1_done'
    MARKING_MIGRATION_LAST_ID_KEY = 'marking_migration_v1_last_id'
    IDEOGRAM_MIGRATION_DONE_KEY = 'ideogram_caption_migration_v1_done'
    IDEOGRAM_MIGRATION_LAST_ID_KEY = 'ideogram_caption_migration_v1_last_id'
    IDEOGRAM_RECONCILE_LAST_ID_KEY = 'ideogram_caption_reconcile_v1_last_id'
    TAG_MIGRATION_DONE_KEY = 'tag_migration_v1_done'
    TAG_MIGRATION_LAST_ID_KEY = 'tag_migration_v1_last_id'
    TAG_RECONCILE_LAST_ID_KEY = 'tag_reconcile_v1_last_id'

    @classmethod
    def db_dir_path(cls, directory_path: Path) -> Path:
        return Path(directory_path) / cls.DB_DIR_NAME

    @classmethod
    def db_base_path(cls, directory_path: Path) -> Path:
        return cls.db_dir_path(directory_path) / cls.DB_FILE_NAME

    @classmethod
    def legacy_db_base_path(cls, directory_path: Path) -> Path:
        return Path(directory_path) / cls.LEGACY_DB_NAME

    @classmethod
    def bundle_paths_for_base(cls, base_path: Path) -> list[Path]:
        base_str = str(base_path)
        return [Path(base_str + suffix) for suffix in cls.BUNDLE_SUFFIXES]

    @classmethod
    def active_bundle_paths(cls, directory_path: Path) -> list[Path]:
        return cls.bundle_paths_for_base(cls.db_base_path(directory_path))

    @classmethod
    def legacy_bundle_paths(cls, directory_path: Path) -> list[Path]:
        return cls.bundle_paths_for_base(cls.legacy_db_base_path(directory_path))

    @classmethod
    def all_bundle_paths(cls, directory_path: Path, include_legacy: bool = True) -> list[Path]:
        paths = cls.active_bundle_paths(directory_path)
        if include_legacy:
            paths.extend(cls.legacy_bundle_paths(directory_path))
        return paths

    @classmethod
    def delete_database_bundle(cls, directory_path: Path, include_legacy: bool = True) -> list[Path]:
        """Delete current DB bundle files (and optional legacy bundle files)."""
        removed: list[Path] = []
        for path in cls.all_bundle_paths(directory_path, include_legacy=include_legacy):
            if not path.exists():
                continue
            try:
                path.unlink()
                removed.append(path)
            except Exception:
                continue

        db_dir = cls.db_dir_path(directory_path)
        try:
            if db_dir.exists() and db_dir.is_dir() and not any(db_dir.iterdir()):
                db_dir.rmdir()
        except Exception:
            pass

        return removed

    @classmethod
    def total_database_bundle_size(cls, directory_path: Path, include_legacy: bool = True) -> int:
        """Return total bytes used by the DB bundle for one dataset directory."""
        total_size = 0
        for path in cls.all_bundle_paths(directory_path, include_legacy=include_legacy):
            if not path.exists():
                continue
            try:
                total_size += path.stat().st_size
            except Exception:
                continue
        return total_size

    def __init__(self, directory_path: Path, *, read_only_path=None, dimension_cache_enabled: bool | None = None):
        """Initialize database for given directory."""
        if read_only_path is not None:
            self.enabled = True
        elif dimension_cache_enabled is not None:
            self.enabled = dimension_cache_enabled
        else:
            self.enabled = settings.value('enable_dimension_cache',
                                          defaultValue=DEFAULT_SETTINGS['enable_dimension_cache'],
                                          type=bool)

        self._directory_path = Path(directory_path)
        self.db_dir = self.db_dir_path(self._directory_path)
        self.db_path = self.db_base_path(self._directory_path)
        self.legacy_db_path = self.legacy_db_base_path(self._directory_path)
        self.conn = None
        self.schema_error: str | None = None
        self._order_cache_signature = None
        self._filter_tokenizer = None
        self._filter_query_state = threading.local()
        self._filter_crop_cache: dict[str, tuple[float, int, tuple[int, int, int, int] | None]] = {}

        # Re-entrant so write helpers can safely call commit() while locked.
        self._db_lock = threading.RLock()

        self._read_only = read_only_path is not None
        if self._read_only:
            self.db_path = Path(read_only_path)
            # Counts read the existing index; never initialize or migrate it.
            self.conn = sqlite3.connect(
                self.db_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.25)
            self.conn.row_factory = sqlite3.Row
            self._register_filter_functions()
            return

        if self.enabled:
            self._init_db()

    def _ensure_connection(self):
        """Ensure database connection is open and active."""
        if not self.enabled or self.schema_error: return False
        with self._db_lock:
            try:
                if self.conn:
                    self.conn.execute("SELECT 1")
                    return True
            except (sqlite3.Error, AttributeError):
                pass
            if self._read_only:
                return False
            
            try:
                # print(f"[DB] Reconnecting to {self.db_path.name}...")
                self._init_db()
                return self.conn is not None
            except Exception as e:
                print(f"[DB] Reconnect failed: {e}")
                return False

    def configure_filter_tokenizer(self, tokenizer):
        """Set the tokenizer used by the paginated ``tokens`` SQL filter."""
        with self._db_lock:
            self._filter_tokenizer = tokenizer

    def invalidate_filter_crop_cache(self, media_path=None):
        """Drop cached crop metadata after a sidecar edit."""
        with self._db_lock:
            if media_path is None:
                self._filter_crop_cache.clear()
                return
            try:
                sidecar_path = preferred_taggui_sidecar_read_path(Path(media_path))
                if sidecar_path is not None:
                    self._filter_crop_cache.pop(str(sidecar_path), None)
            except (OSError, TypeError, ValueError):
                self._filter_crop_cache.clear()

    def _register_filter_functions(self):
        """Register Python-backed predicates needed by paginated filters."""
        if not self.conn:
            return
        self.conn.create_function(
            'TAGGUI_TOKEN_COUNT',
            1,
            self._sql_token_count,
        )
        self.conn.create_function(
            'TAGGUI_TARGET_MATCH',
            4,
            self._sql_target_match,
        )
        self.conn.create_function(
            'TAGGUI_MARKING_VIEW_MATCH',
            10,
            self._sql_marking_view_match,
        )
        self.conn.create_function('TAGGUI_NAME_MATCH', 2, self._sql_name_match)
        self.conn.create_function('TAGGUI_PATH_MATCH', 3, self._sql_path_match)
        self.conn.create_function('TAGGUI_LABEL_MATCH', 2, self._sql_label_match)
        self.conn.create_function('TAGGUI_TAG_SEARCH', 2, matches_tag_search, deterministic=True)
        def regexp(pattern, string):
            if string is None:
                return False
            try:
                return re.search(pattern, string) is not None
            except re.error:
                return False
        self.conn.create_function('REGEXP', 2, regexp)

    def _sql_token_count(self, caption) -> int:
        """Return the same token count used by the in-memory proxy filter."""
        try:
            tokenizer = self._filter_tokenizer
            if tokenizer is None:
                return 0
            text = str(caption or '')
            state = self._filter_query_state
            memo = getattr(state, 'token_counts', None)
            if memo is not None:
                cached = memo.get(text)
                if cached is not None and cached[0] is tokenizer:
                    memo.move_to_end(text)
                    return cached[1]
            count = len(tokenizer(text).input_ids) - 2
            if memo is not None and len(text) <= 4096:
                # Tag-index plans revisit captions in nonconsecutive order.
                # Bound retained text and mapping overhead, and never retain
                # derived counts past this aggregate statement.
                cost = sys.getsizeof(text) + 256
                previous = memo.pop(text, None)
                if previous is not None:
                    state.token_bytes -= previous[2]
                memo[text] = (tokenizer, count, cost)
                state.token_bytes += cost
                while len(memo) > 4096 or state.token_bytes > 2 * 1024 * 1024:
                    _, removed = memo.popitem(last=False)
                    state.token_bytes -= removed[2]
            return count
        except Exception:
            return 0

    @staticmethod
    def _sql_label_match(label, pattern) -> int:
        return int(fnmatchcase(str(label or ''), str(pattern or '')))

    @staticmethod
    def _sql_name_match(file_name, pattern) -> int:
        normalized = str(file_name or '').replace('\\', '/')
        name = normalized.rsplit('/', 1)[-1]
        return int(fnmatchcase(name, f'*{str(pattern or '')}*'))

    @staticmethod
    def _sql_path_match(file_name, directory_path, pattern) -> int:
        relative = str(file_name or '').replace('\\', '/')
        base = str(directory_path or '').replace('\\', '/').rstrip('/')
        absolute = f'{base}/{relative}' if base else relative
        needle = str(pattern or '').replace('\\', '/')
        wrapped = f'*{needle}*'
        return int(
            fnmatchcase(relative, wrapped)
            or fnmatchcase(absolute, wrapped)
        )

    def _sql_target_match(self, file_name, width, height, target) -> int:
        """Check a target bucket using the application's target resolver."""
        try:
            from PySide6.QtCore import QSize
            from utils.target_dimension import get as get_target_dimension

            dimensions = str(target or '').replace(':', 'x').split('x')
            if len(dimensions) != 2:
                return 0
            target_width, target_height = (int(value) for value in dimensions)
            crop = self._read_filter_crop(file_name)
            source_width, source_height = (
                (crop[2], crop[3])
                if crop is not None
                else (int(width or 0), int(height or 0))
            )
            resolved = get_target_dimension(QSize(source_width, source_height))
            return int(
                resolved.width() == target_width
                and resolved.height() == target_height
            )
        except Exception:
            return 0

    def _read_filter_crop(self, file_name) -> tuple[int, int, int, int] | None:
        """Read and cache the current crop rectangle for a relative media path."""
        try:
            media_path = self._directory_path / str(file_name or '').replace('\\', '/')
            sidecar_path = preferred_taggui_sidecar_read_path(media_path)
            if sidecar_path is None:
                return None
            stat = sidecar_path.stat()
            cache_key = str(sidecar_path)
            cached = self._filter_crop_cache.get(cache_key)
            signature = (float(stat.st_mtime), int(stat.st_size))
            if cached and cached[:2] == signature:
                return cached[2]

            crop = None
            if stat.st_size > 0:
                meta = read_taggui_metadata(sidecar_path)
                raw_crop = meta.get('crop') if isinstance(meta, dict) and meta.get('version') == 1 else None
                if isinstance(raw_crop, (list, tuple)) and len(raw_crop) == 4:
                    x, y, width, height = (int(round(float(value))) for value in raw_crop)
                    if width < 0:
                        x += width
                        width = -width
                    if height < 0:
                        y += height
                        height = -height
                    if width > 0 and height > 0:
                        crop = (x, y, width, height)

            self._filter_crop_cache[cache_key] = (signature[0], signature[1], crop)
            return crop
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None

    def _sql_marking_view_match(
        self,
        file_name,
        x,
        y,
        width,
        height,
        image_width,
        image_height,
        label,
        pattern,
        mode,
    ) -> int:
        """Match a marking against the current crop viewport for SQL filters."""
        try:
            if not fnmatchcase(str(label or ''), str(pattern or '')):
                return 0
            marking_x, marking_y = int(x), int(y)
            marking_width, marking_height = int(width), int(height)
            if marking_width < 0:
                marking_x += marking_width
                marking_width = -marking_width
            if marking_height < 0:
                marking_y += marking_height
                marking_height = -marking_height
            if marking_width <= 0 or marking_height <= 0:
                return 0

            crop = self._read_filter_crop(file_name)
            if crop is None:
                crop = (0, 0, max(0, int(image_width or 0)), max(0, int(image_height or 0)))
            crop_x, crop_y, crop_width, crop_height = crop

            marking_right = marking_x + marking_width
            marking_bottom = marking_y + marking_height
            crop_right = crop_x + crop_width
            crop_bottom = crop_y + crop_height
            intersects = (
                marking_x < crop_right
                and marking_right > crop_x
                and marking_y < crop_bottom
                and marking_bottom > crop_y
            )
            if not intersects:
                return 0
            if str(mode or '').lower() == 'visible':
                return 1

            contained = (
                crop_x <= marking_x
                and crop_y <= marking_y
                and marking_right <= crop_right
                and marking_bottom <= crop_bottom
            )
            return int(not contained)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _normalize_bindings(bindings) -> tuple:
        """Normalize SQL bindings into a tuple."""
        if bindings is None:
            return ()
        if isinstance(bindings, tuple):
            return bindings
        if isinstance(bindings, list):
            return tuple(bindings)
        return (bindings,)

    _init_lock = threading.Lock() # Class-level lock for migrations

    @staticmethod
    def _create_image_markings_schema(cursor):
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS image_markings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                image_id INTEGER NOT NULL,
                label TEXT NOT NULL,
                type TEXT NOT NULL,
                confidence REAL DEFAULT 1.0,
                x INTEGER,
                y INTEGER,
                width INTEGER,
                height INTEGER,
                FOREIGN KEY (image_id) REFERENCES images(id) ON DELETE CASCADE
            )
        ''')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_markings_image_id ON image_markings(image_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_markings_label ON image_markings(label)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_markings_type ON image_markings(type)')

    def _init_db(self):
        """Create database and tables if they don't exist."""
        try:
            with ImageIndexDB._init_lock:
                self._prepare_db_location()
                self.conn = sqlite3.connect(str(self.db_path), timeout=60.0, check_same_thread=False)  # Increased timeout for migrations
                _check_index_version(self.conn)
                self.conn.row_factory = sqlite3.Row  # Access columns by name
                self._register_filter_functions()

                # Enable WAL mode for better concurrency (allows simultaneous reads/writes)
                self.conn.execute('PRAGMA journal_mode=WAL')
                self.conn.execute('PRAGMA synchronous=NORMAL')  # Faster writes, still safe with WAL
                self.conn.execute('PRAGMA cache_size=-64000')  # 64MB cache for large folders

                # Use immediate transactions to reduce lock contention
                self.conn.isolation_level = 'IMMEDIATE'

                try:
                    self.conn.create_function(
                        "STABLE_RANDOM_KEY",
                        2,
                        stable_random_sort_key,
                        deterministic=True,
                    )
                except TypeError:
                    self.conn.create_function(
                        "STABLE_RANDOM_KEY",
                        2,
                        stable_random_sort_key,
                    )

                cursor = self.conn.cursor()

                # Create schema
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS meta (
                        key TEXT PRIMARY KEY,
                        value TEXT
                    )
                ''')

                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS images (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        file_name TEXT UNIQUE NOT NULL,
                        width INTEGER,
                        height INTEGER,
                        aspect_ratio REAL,
                        is_video INTEGER NOT NULL,
                        video_fps REAL,
                        video_duration REAL,
                        video_frame_count INTEGER,
                        mtime REAL NOT NULL,
                        rating REAL DEFAULT 0.0,
                        love INTEGER DEFAULT 0,
                        bomb INTEGER DEFAULT 0,
                        reaction_updated_at REAL,
                        review_rank INTEGER DEFAULT 0,
                        review_flags INTEGER DEFAULT 0,
                        review_updated_at REAL,
                        caption_needs_review_count INTEGER DEFAULT 0,
                        caption_excluded_count INTEGER DEFAULT 0,
                        indexed_at REAL,
                        thumbnail_cached INTEGER DEFAULT 0,
                        file_size INTEGER,
                        file_type TEXT,
                        ctime REAL,
                        txt_sidecar_mtime REAL
                    )
                ''')

                # Separate tags table for efficient querying
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS image_tags (
                        image_id INTEGER NOT NULL,
                        tag TEXT NOT NULL,
                        PRIMARY KEY (image_id, tag),
                        FOREIGN KEY (image_id) REFERENCES images(id) ON DELETE CASCADE
                    )
                ''')

                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS directories (
                        dir_path TEXT PRIMARY KEY,
                        mtime REAL NOT NULL,
                        scanned_at REAL NOT NULL
                    )
                ''')
                self._create_ideogram_caption_schema(cursor)
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS ordered_image_cache (
                        cache_key TEXT NOT NULL,
                        rank INTEGER NOT NULL,
                        image_id INTEGER NOT NULL,
                        PRIMARY KEY (cache_key, rank),
                        UNIQUE (cache_key, image_id),
                        FOREIGN KEY (image_id) REFERENCES images(id) ON DELETE CASCADE
                    )
                ''')
                self._create_image_markings_schema(cursor)

                # Old folder DBs may already exist without newer columns.
                # Ensure schema columns exist before creating indexes that
                # reference them, otherwise CREATE INDEX can fail early and
                # abort initialization before the migration/self-heal path.
                cursor.execute("PRAGMA table_info(images)")
                columns = [info[1] for info in cursor.fetchall()]
                for column_name, ddl in (
                    # Index creation happens before the version-specific rebuild
                    # below. Very old caches therefore need every indexed column
                    # present temporarily, or initialization stops before it can
                    # detect and rebuild their obsolete schema.
                    ('aspect_ratio', 'ALTER TABLE images ADD COLUMN aspect_ratio REAL'),
                    ('rating', 'ALTER TABLE images ADD COLUMN rating REAL DEFAULT 0.0'),
                    ('indexed_at', 'ALTER TABLE images ADD COLUMN indexed_at REAL'),
                    ('thumbnail_cached', 'ALTER TABLE images ADD COLUMN thumbnail_cached INTEGER DEFAULT 0'),
                    ('file_size', 'ALTER TABLE images ADD COLUMN file_size INTEGER'),
                    ('file_type', 'ALTER TABLE images ADD COLUMN file_type TEXT'),
                    ('ctime', 'ALTER TABLE images ADD COLUMN ctime REAL'),
                    ('txt_sidecar_mtime', 'ALTER TABLE images ADD COLUMN txt_sidecar_mtime REAL'),
                    ('love', 'ALTER TABLE images ADD COLUMN love INTEGER DEFAULT 0'),
                    ('bomb', 'ALTER TABLE images ADD COLUMN bomb INTEGER DEFAULT 0'),
                    ('reaction_updated_at', 'ALTER TABLE images ADD COLUMN reaction_updated_at REAL'),
                    ('review_rank', 'ALTER TABLE images ADD COLUMN review_rank INTEGER DEFAULT 0'),
                    ('review_flags', 'ALTER TABLE images ADD COLUMN review_flags INTEGER DEFAULT 0'),
                    ('review_updated_at', 'ALTER TABLE images ADD COLUMN review_updated_at REAL'),
                    ('caption_needs_review_count', 'ALTER TABLE images ADD COLUMN caption_needs_review_count INTEGER DEFAULT 0'),
                    ('caption_excluded_count', 'ALTER TABLE images ADD COLUMN caption_excluded_count INTEGER DEFAULT 0'),
                ):
                    if column_name not in columns:
                        cursor.execute(ddl)
                        columns.append(column_name)

                # Create indexes for fast queries
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_mtime ON images(mtime)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_filename ON images(file_name)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_aspect_ratio ON images(aspect_ratio)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_is_video ON images(is_video)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_rating ON images(rating)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_love ON images(love)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_bomb ON images(bomb)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_reaction_updated_at ON images(reaction_updated_at)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_review_rank ON images(review_rank)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_review_flags ON images(review_flags)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_review_updated_at ON images(review_updated_at)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_caption_review ON images(caption_needs_review_count)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_caption_excluded ON images(caption_excluded_count)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_thumbnail_cached ON images(thumbnail_cached)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_tags_tag ON image_tags(tag)')
                cursor.execute('CREATE INDEX IF NOT EXISTS idx_tags_image_id ON image_tags(image_id)')

                # Check version
                cursor.execute('SELECT value FROM meta WHERE key = ?', ('version',))
                row = cursor.fetchone()

                if row is None:
                    # New database, set version
                    cursor.execute('INSERT INTO meta (key, value) VALUES (?, ?)',
                                 ('version', str(DB_VERSION)))
                    self.conn.commit()
                elif int(row['value']) != DB_VERSION:
                    old_version = int(row['value'])
                    if old_version in _MIGRATABLE_DB_VERSIONS:
                        print(f'Database version mismatch (v{old_version} -> v{DB_VERSION}), migrating incrementally...')
                        if old_version <= 6:
                            self._create_image_markings_schema(cursor)
                        cursor.execute("PRAGMA table_info(images)")
                        columns = [info[1] for info in cursor.fetchall()]
                        if 'txt_sidecar_mtime' not in columns:
                            cursor.execute('ALTER TABLE images ADD COLUMN txt_sidecar_mtime REAL')
                        if 'love' not in columns:
                            cursor.execute('ALTER TABLE images ADD COLUMN love INTEGER DEFAULT 0')
                        if 'bomb' not in columns:
                            cursor.execute('ALTER TABLE images ADD COLUMN bomb INTEGER DEFAULT 0')
                        if 'reaction_updated_at' not in columns:
                            cursor.execute('ALTER TABLE images ADD COLUMN reaction_updated_at REAL')
                        if 'review_rank' not in columns:
                            cursor.execute('ALTER TABLE images ADD COLUMN review_rank INTEGER DEFAULT 0')
                        if 'review_flags' not in columns:
                            cursor.execute('ALTER TABLE images ADD COLUMN review_flags INTEGER DEFAULT 0')
                        if 'review_updated_at' not in columns:
                            cursor.execute('ALTER TABLE images ADD COLUMN review_updated_at REAL')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_love ON images(love)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_bomb ON images(bomb)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_reaction_updated_at ON images(reaction_updated_at)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_review_rank ON images(review_rank)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_review_flags ON images(review_flags)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_review_updated_at ON images(review_updated_at)')
                        cursor.execute('UPDATE meta SET value = ? WHERE key = ?',
                                     (str(DB_VERSION), 'version'))
                        self.conn.commit()
                    else:
                        # Recognized legacy cache versions require the existing rebuild.
                        print(f'Database version mismatch (v{row["value"]} -> v{DB_VERSION}), recreating tables...')
                        cursor.execute('DROP TABLE IF EXISTS image_markings')
                        cursor.execute('DROP TABLE IF EXISTS images')
                        cursor.execute('DROP TABLE IF EXISTS image_tags')
                        cursor.execute('UPDATE meta SET value = ? WHERE key = ?',
                                     (str(DB_VERSION), 'version'))
                        self.conn.commit()
                        cursor.execute('''
                            CREATE TABLE images (
                                id INTEGER PRIMARY KEY AUTOINCREMENT,
                                file_name TEXT UNIQUE NOT NULL,
                                width INTEGER,
                                height INTEGER,
                                aspect_ratio REAL,
                                is_video INTEGER NOT NULL,
                                video_fps REAL,
                                video_duration REAL,
                                video_frame_count INTEGER,
                                mtime REAL NOT NULL,
                                rating REAL DEFAULT 0.0,
                                love INTEGER DEFAULT 0,
                                bomb INTEGER DEFAULT 0,
                                reaction_updated_at REAL,
                                review_rank INTEGER DEFAULT 0,
                                review_flags INTEGER DEFAULT 0,
                                review_updated_at REAL,
                                caption_needs_review_count INTEGER DEFAULT 0,
                                caption_excluded_count INTEGER DEFAULT 0,
                                indexed_at REAL,
                                thumbnail_cached INTEGER DEFAULT 0,
                                file_size INTEGER,
                                file_type TEXT,
                                ctime REAL,
                                txt_sidecar_mtime REAL
                            )
                        ''')
                        cursor.execute('''
                            CREATE TABLE image_tags (
                                image_id INTEGER NOT NULL,
                                tag TEXT NOT NULL,
                                PRIMARY KEY (image_id, tag),
                                FOREIGN KEY (image_id) REFERENCES images(id) ON DELETE CASCADE
                            )
                        ''')
                        self._create_image_markings_schema(cursor)
                        self._create_ideogram_caption_schema(cursor)
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_mtime ON images(mtime)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_filename ON images(file_name)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_aspect_ratio ON images(aspect_ratio)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_is_video ON images(is_video)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_rating ON images(rating)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_love ON images(love)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_bomb ON images(bomb)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_reaction_updated_at ON images(reaction_updated_at)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_review_rank ON images(review_rank)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_review_flags ON images(review_flags)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_review_updated_at ON images(review_updated_at)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_thumbnail_cached ON images(thumbnail_cached)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_tags_tag ON image_tags(tag)')
                        cursor.execute('CREATE INDEX IF NOT EXISTS idx_tags_image_id ON image_tags(image_id)')
                else:
                    # Existing database (v6), check for missing columns (migration from v5)
                    cursor.execute("PRAGMA table_info(images)")
                    columns = [info[1] for info in cursor.fetchall()]
                    
                    if 'file_size' not in columns:
                        print("Migrating DB: Adding file_size column...")
                        cursor.execute('ALTER TABLE images ADD COLUMN file_size INTEGER')
                        self.conn.commit()
                        
                    if 'file_type' not in columns:
                        print("Migrating DB: Adding file_type column...")
                        cursor.execute('ALTER TABLE images ADD COLUMN file_type TEXT')
                        self.conn.commit()
                        
                    if 'ctime' not in columns:
                        print("Migrating DB: Adding ctime column...")
                        cursor.execute('ALTER TABLE images ADD COLUMN ctime REAL')
                        self.conn.commit()

                    if 'txt_sidecar_mtime' not in columns:
                        print("Migrating DB: Adding txt_sidecar_mtime column...")
                        cursor.execute('ALTER TABLE images ADD COLUMN txt_sidecar_mtime REAL')
                        self.conn.commit()
                    if 'love' not in columns:
                        print("Migrating DB: Adding love column...")
                        cursor.execute('ALTER TABLE images ADD COLUMN love INTEGER DEFAULT 0')
                        self.conn.commit()
                    if 'bomb' not in columns:
                        print("Migrating DB: Adding bomb column...")
                        cursor.execute('ALTER TABLE images ADD COLUMN bomb INTEGER DEFAULT 0')
                        self.conn.commit()
                    if 'reaction_updated_at' not in columns:
                        print("Migrating DB: Adding reaction_updated_at column...")
                        cursor.execute('ALTER TABLE images ADD COLUMN reaction_updated_at REAL')
                        self.conn.commit()
                    if 'review_rank' not in columns:
                        print("Migrating DB: Adding review_rank column...")
                        cursor.execute('ALTER TABLE images ADD COLUMN review_rank INTEGER DEFAULT 0')
                        self.conn.commit()
                    if 'review_flags' not in columns:
                        print("Migrating DB: Adding review_flags column...")
                        cursor.execute('ALTER TABLE images ADD COLUMN review_flags INTEGER DEFAULT 0')
                        self.conn.commit()
                    if 'review_updated_at' not in columns:
                        print("Migrating DB: Adding review_updated_at column...")
                        cursor.execute('ALTER TABLE images ADD COLUMN review_updated_at REAL')
                        self.conn.commit()
                    if 'caption_needs_review_count' not in columns:
                        cursor.execute('ALTER TABLE images ADD COLUMN caption_needs_review_count INTEGER DEFAULT 0')
                        self.conn.commit()
                    if 'caption_excluded_count' not in columns:
                        cursor.execute('ALTER TABLE images ADD COLUMN caption_excluded_count INTEGER DEFAULT 0')
                        self.conn.commit()
                        
                    # Ensure indexes exist
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_filename ON images(file_name)')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_aspect_ratio ON images(aspect_ratio)')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_is_video ON images(is_video)')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_rating ON images(rating)')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_love ON images(love)')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_bomb ON images(bomb)')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_reaction_updated_at ON images(reaction_updated_at)')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_review_rank ON images(review_rank)')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_review_flags ON images(review_flags)')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_review_updated_at ON images(review_updated_at)')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_thumbnail_cached ON images(thumbnail_cached)')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_ctime ON images(ctime)')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_images_file_size ON images(file_size)')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_tags_tag ON image_tags(tag)')
                    cursor.execute('CREATE INDEX IF NOT EXISTS idx_tags_image_id ON image_tags(image_id)')
                    self._create_image_markings_schema(cursor)
                    self._create_ideogram_caption_schema(cursor)
                    self.conn.commit()

                self._create_order_view_schema(self.conn.cursor())
                self.conn.commit()

        except UnsupportedIndexVersion as e:
            if self.conn is not None:
                self.conn.close()
                self.conn = None
            self.schema_error = str(e)
            print(f'[DB] {self.schema_error}')
        except sqlite3.Error as e:
            print(f'Failed to initialize database: {e}')
            if self.conn:
                try:
                    self.conn.close()
                except Exception:
                    pass
                self.conn = None

            error_text = str(e).lower()
            corruption_markers = (
                'database disk image is malformed',
                'file is not a database',
                'unsupported file format',
                'not a database',
            )
            should_recreate = any(marker in error_text for marker in corruption_markers)

            # Schema mistakes must never silently wipe DB-only curator data.
            # Only recreate when SQLite is explicitly reporting corruption.
            if should_recreate:
                print('[DB] Initialization failed due to corruption; recreating DB bundle.')
                try:
                    self.delete_database_bundle(self._directory_path, include_legacy=False)
                    self._init_db()  # Retry once after cleanup
                except Exception:
                    pass

    def _prepare_db_location(self):
        """Ensure the DB folder exists and migrate a legacy root-level DB if needed."""
        self.db_dir.mkdir(parents=True, exist_ok=True)

        if self.db_path.exists():
            return

        legacy_bundle = [path for path in self.bundle_paths_for_base(self.legacy_db_path) if path.exists()]
        if not legacy_bundle:
            return

        # Check the root-level index before moving its SQLite bundle.
        if self.legacy_db_path.exists():
            legacy = sqlite3.connect(self.legacy_db_path.resolve().as_uri() + '?mode=ro', uri=True)
            try:
                _check_index_version(legacy)
            except sqlite3.DatabaseError as error:
                # Let the normal initialization path handle a corrupt legacy DB
                # after its bundle has been moved to the current location.
                if error.sqlite_errorcode not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                    raise
            finally:
                legacy.close()

        moved_any = False
        legacy_base_name = self.legacy_db_path.name
        new_base_name = self.db_path.name

        for src in legacy_bundle:
            suffix = src.name[len(legacy_base_name):]
            dst = self.db_path.with_name(new_base_name + suffix)
            if dst.exists():
                continue
            try:
                src.rename(dst)
            except OSError:
                shutil.move(str(src), str(dst))
            moved_any = True

        if moved_any:
            print(f"[DB] Migrated legacy index to {self.DB_DIR_NAME}/{self.DB_FILE_NAME}")

    def get_cached_info(self, file_name: str, mtime: float,
                        file_size: int | None = None) -> Optional[dict]:
        """
        Get cached image info if it exists and is up-to-date.

        Args:
            file_name: Name of the image file
            mtime: Current modification time of the file
            file_size: Current file size when already available from ``stat()``

        Returns:
            Dict with dimensions and metadata, or None if cache miss/stale
        """
        if not self.enabled or not self.conn:
            return None

        try:
            cursor = self.conn.cursor()
            cursor.execute('''
                SELECT width, height, is_video, video_fps, video_duration,
                       video_frame_count, mtime, thumbnail_cached, rating,
                       love, bomb, reaction_updated_at,
                       review_rank, review_flags, review_updated_at,
                       caption_needs_review_count, caption_excluded_count,
                       file_size
                FROM images
                WHERE file_name = ?
            ''', (file_name,))

            row = cursor.fetchone()
            if row is None:
                return None

            # Check if file was modified since cache
            if abs(row['mtime'] - mtime) > 0.1:  # Allow 0.1s tolerance
                return None
            if (
                file_size is not None
                and row['file_size'] is not None
                and int(row['file_size']) != int(file_size)
            ):
                return None

            result = {
                'dimensions': (row['width'], row['height']),
                'is_video': bool(row['is_video']),
                'thumbnail_cached': bool(row['thumbnail_cached']),
                'rating': float(row['rating'] or 0.0),
                'love': bool(row['love']),
                'bomb': bool(row['bomb']),
                'reaction_updated_at': (
                    float(row['reaction_updated_at'])
                    if row['reaction_updated_at'] is not None else None
                ),
                'review_rank': int(row['review_rank'] or 0),
                'review_flags': int(row['review_flags'] or 0),
                'review_updated_at': (
                    float(row['review_updated_at'])
                    if row['review_updated_at'] is not None else None
                ),
                'caption_needs_review_count': int(row['caption_needs_review_count'] or 0),
                'caption_excluded_count': int(row['caption_excluded_count'] or 0),
            }

            if row['is_video']:
                result['video_metadata'] = {
                    'fps': row['video_fps'],
                    'duration': row['video_duration'],
                    'frame_count': row['video_frame_count']
                }

            return result

        except sqlite3.Error as e:
            print(f'Database read error: {e}')
            return None

    def save_info(self, file_name: str, width: int, height: int,
                  is_video: bool, mtime: float, video_metadata: Optional[dict] = None,
                  rating: float = 0.0, file_size: int = None, file_type: str = None,
                  ctime: float = None, reaction_updated_at: float | None = None,
                  review_rank: int = 0, review_flags: int = 0,
                  review_updated_at: float | None = None):
        """
        Save image info to cache.

        Args:
            file_name: Name of the image file
            width: Image width in pixels
            height: Image height in pixels
            is_video: Whether this is a video file
            mtime: File modification time
            video_metadata: Optional dict with fps, duration, frame_count
            rating: Image rating (0.0 to 5.0)
            file_size: File size in bytes (optional)
            file_type: File extension (optional)
            ctime: Creation time (optional)
        """
        if not self.enabled or not self.conn:
            return

        video_fps = None
        video_duration = None
        video_frame_count = None

        if is_video and video_metadata:
            video_fps = video_metadata.get('fps')
            video_duration = video_metadata.get('duration')
            video_frame_count = video_metadata.get('frame_count')

        # Calculate aspect ratio
        aspect_ratio = width / height if height > 0 else 1.0
        indexed_at = time.time()
        review_rank, review_flags = normalize_review_state(review_rank, review_flags)
        review_updated_at = normalize_sidecar_timestamp(review_updated_at)
        
        # For inserts we still want a usable ctime fallback, but updates must
        # not rewrite an existing stable ctime just because the caller omitted
        # it. Enrichment relies on this to avoid mutating ctime-based sort order.
        insert_ctime = mtime if ctime is None else ctime

        # Retry with exponential backoff for locked database
        max_retries = 3
        for attempt in range(max_retries):
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    # Use INSERT ... ON CONFLICT to preserve thumbnail_cached flag
                    cursor.execute('''
                        INSERT INTO images
                        (file_name, width, height, aspect_ratio, is_video, video_fps,
                         video_duration, video_frame_count, mtime, rating, reaction_updated_at, indexed_at,
                         file_size, file_type, ctime, review_rank, review_flags, review_updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(file_name) DO UPDATE SET
                            width = excluded.width,
                            height = excluded.height,
                            aspect_ratio = excluded.aspect_ratio,
                            is_video = excluded.is_video,
                            video_fps = excluded.video_fps,
                            video_duration = excluded.video_duration,
                            video_frame_count = excluded.video_frame_count,
                            mtime = excluded.mtime,
                            rating = CASE
                                WHEN ABS(COALESCE(excluded.rating, 0.0)) > 0.000001
                                    THEN excluded.rating
                                ELSE images.rating
                            END,
                            reaction_updated_at = COALESCE(images.reaction_updated_at, excluded.reaction_updated_at),
                            review_rank = CASE
                                WHEN excluded.review_updated_at IS NOT NULL
                                     AND (
                                         images.review_updated_at IS NULL
                                         OR excluded.review_updated_at >= images.review_updated_at
                                     )
                                THEN excluded.review_rank
                                WHEN COALESCE(images.review_rank, 0) <= 0
                                     AND COALESCE(excluded.review_rank, 0) > 0
                                THEN excluded.review_rank
                                ELSE images.review_rank
                            END,
                            review_flags = CASE
                                WHEN excluded.review_updated_at IS NOT NULL
                                     AND (
                                         images.review_updated_at IS NULL
                                         OR excluded.review_updated_at >= images.review_updated_at
                                     )
                                THEN excluded.review_flags
                                WHEN COALESCE(images.review_flags, 0) = 0
                                     AND COALESCE(excluded.review_flags, 0) != 0
                                THEN excluded.review_flags
                                ELSE images.review_flags
                            END,
                            review_updated_at = CASE
                                WHEN excluded.review_updated_at IS NOT NULL
                                     AND (
                                         images.review_updated_at IS NULL
                                         OR excluded.review_updated_at >= images.review_updated_at
                                     )
                                THEN excluded.review_updated_at
                                ELSE images.review_updated_at
                            END,
                            indexed_at = excluded.indexed_at,
                            file_size = COALESCE(excluded.file_size, images.file_size),
                            file_type = COALESCE(NULLIF(excluded.file_type, ''), images.file_type),
                            ctime = CASE
                                WHEN images.ctime IS NOT NULL THEN images.ctime
                                ELSE excluded.ctime
                            END
                            -- thumbnail_cached intentionally NOT updated (preserve existing value)
                    ''', (file_name, width, height, aspect_ratio, int(is_video), video_fps,
                          video_duration, video_frame_count, mtime, rating, reaction_updated_at, indexed_at,
                          file_size, file_type, insert_ctime, review_rank, review_flags, review_updated_at))
                return  # Success

            except sqlite3.OperationalError as e:
                if 'locked' in str(e).lower() and attempt < max_retries - 1:
                    # Database locked, retry with backoff
                    time.sleep(0.1 * (2 ** attempt))  # 0.1s, 0.2s, 0.4s
                    continue
                print(f'Database write error: {e}')
                return

            except sqlite3.Error as e:
                print(f'Database write error: {e}')
                return
            except sqlite3.Error as e:
                print(f'Database write error: {e}')
                return

    def bulk_insert_files(self, file_paths: List[Path], directory_path: Path,
                          progress_callback=None, *, cancelled=None):
        """
        Bulk insert initial file records into the database.
        Used when initializing large folders to ensure DB has records for pagination.
        Skips files that already exist in DB.

        Args:
            progress_callback: Optional callable(current, total) for UI progress.
        """
        if not self.enabled or not self.conn or not file_paths:
            return

        # Prepare data chunks for insertion
        files_data = []
        now = time.time()

        # Get set of existing filenames to avoid duplicates (faster than INSERT OR IGNORE for 1M files)
        try:
             existing_files = set(self.get_all_paths())
        except Exception:
             existing_files = set()

        new_files_count = 0
        total_files = len(file_paths)
        for i, path in enumerate(file_paths):
             check_cancelled(cancelled)
             try:
                 rel_path = str(path.relative_to(directory_path))
             except ValueError:
                 rel_path = path.name

             if rel_path in existing_files:
                 continue

             try:
                 stat = path.stat()
                 mtime = stat.st_mtime
                 ctime = stat.st_ctime
                 file_size = stat.st_size
             except (OSError, FileNotFoundError):
                 continue

             check_cancelled(cancelled)
             suffix = path.suffix.lower()
             is_video = suffix in ['.mp4', '.avi', '.mov', '.mkv', '.webm']
             file_type = suffix.lstrip('.') if suffix else ''

             files_data.append((
                 rel_path,
                 None, None, 1.0,  # Placeholder dims
                 int(is_video),
                 None, None, None, # Video metadata
                 mtime, 0.0, now,
                 file_size, file_type, ctime
             ))
             new_files_count += 1

             if len(files_data) >= 5000:
                 self._bulk_insert_chunk(files_data)
                 files_data = []

             # Progress every 10k files (covers both new and skipped)
             if (i + 1) % 10000 == 0:
                 if progress_callback:
                     progress_callback(i + 1, total_files)
                 if new_files_count % 50000 == 0 and new_files_count > 0:
                     print(f"[DB] Indexed {new_files_count:,}/{total_files:,} new files...")

        if files_data:
             self._bulk_insert_chunk(files_data)

        if new_files_count > 0:
             print(f"[DB] Bulk inserted {new_files_count:,} new files")

    @staticmethod
    def _relative_path_insert_row(rel_path, directory_path, indexed_at):
        path = directory_path / rel_path
        stat = path.stat()
        suffix = path.suffix.lower()
        return (
            rel_path, None, None, 1.0,
            int(suffix in {'.mp4', '.avi', '.mov', '.mkv', '.webm'}),
            None, None, None, stat.st_mtime, 0.0, indexed_at,
            stat.st_size, suffix.lstrip('.'), stat.st_ctime,
        )

    def bulk_insert_relative_paths(self, rel_paths: List[str], directory_path: Path,
                                   progress_callback=None):
        """
        Bulk insert file records from relative paths.
        Intended for incremental refreshes where the caller already knows which
        paths are new, avoiding a full DB path-set load.
        """
        if not self.enabled or not self.conn or not rel_paths:
            return

        files_data = []
        now = time.time()
        total_files = len(rel_paths)
        new_files_count = 0

        for i, rel_path in enumerate(rel_paths):
            try:
                files_data.append(self._relative_path_insert_row(rel_path, directory_path, now))
            except (OSError, ValueError):
                continue
            new_files_count += 1

            if len(files_data) >= 5000:
                self._bulk_insert_chunk(files_data)
                files_data = []

            if (i + 1) % 10000 == 0 and progress_callback:
                progress_callback(i + 1, total_files)

        if files_data:
            self._bulk_insert_chunk(files_data)

        if new_files_count > 0:
            print(f"[DB] Bulk inserted {new_files_count:,} new files")

    def apply_directory_path_changes(self, added_paths, removed_paths, dir_mtimes):
        """Commit a scanned path delta and its signatures as a single update."""
        now = time.time()
        # Stat before starting the write transaction. A path that has already
        # changed invalidates the scan and must leave its signatures retryable.
        rows = [
            self._relative_path_insert_row(path, self._directory_path, now)
            for path in added_paths
        ]
        with self._db_lock:
            if not self._ensure_connection():
                raise sqlite3.OperationalError("Folder index is unavailable")
            with self.conn:
                cursor = self.conn.cursor()
                cursor.execute('BEGIN IMMEDIATE')
                removed = self._delete_image_rows(cursor, removed_paths)
                inserted = self._insert_image_rows(cursor, rows, strict=True) if rows else 0
                if removed or inserted:
                    cursor.execute('DELETE FROM ordered_image_cache')
                self._write_directory_signatures(cursor, dir_mtimes)
            if removed or inserted:
                self._order_cache_signature = None
        if removed:
            print(f'[DB] Removed {removed:,} deleted images from index.')
        if inserted:
            print(f'[DB] Bulk inserted {inserted:,} new files')
        return inserted, removed


    def run_maintenance(self, directory_path: Path):
        """Run maintenance: backfill metadata and reset suspicious dimensions."""
        try:
            cursor = self.conn.cursor()
            
            # 1. Reset suspicious image dimensions to force a re-scan with
            # Smart Logic. Video dimensions already come from the media probe,
            # so extreme portrait/panorama videos are valid and must not be
            # invalidated on every launch.
            # Thresholds match Smart Verification (0.2, 5.0, 12000px).
            cursor.execute("""
                UPDATE images 
                SET width=NULL, height=NULL, aspect_ratio=1.0 
                WHERE width > 0 AND height > 0 
                AND COALESCE(is_video, 0) = 0
                AND (
                    (CAST(width AS FLOAT)/height < 0.2 OR CAST(width AS FLOAT)/height > 5.0)
                    OR
                    (width > 12000 OR height > 12000)
                )
            """)
            if cursor.rowcount > 0:
                print(f"[DB] Maintenance: Reset dimensions for {cursor.rowcount} suspicious items (will be re-scanned).")
                self.conn.commit()

            # 2. Backfill missing metadata
            # Find entries with missing metadata (size OR type OR ctime)
            cursor.execute("SELECT id, file_name FROM images WHERE file_size IS NULL OR file_type IS NULL OR ctime IS NULL")
            rows = cursor.fetchall()
            
            updates = []
            if rows:
                print(f"[DB] Backfilling metadata for {len(rows)} legacy items...")
                
                batch_size = 1000
                for i, (row_id, rel_path) in enumerate(rows):
                    try:
                        full_path = directory_path / rel_path
                        if not full_path.exists():
                            continue
                            
                        stat = full_path.stat()
                        suffix = full_path.suffix.lower().lstrip('.')
                        
                        updates.append((stat.st_size, suffix, stat.st_ctime, row_id))
                    except (OSError, ValueError):
                        continue
                    
                    if len(updates) >= batch_size:
                        cursor.executemany("UPDATE images SET file_size=?, file_type=?, ctime=? WHERE id=?", updates)
                        self.conn.commit()
                        updates = []
                
            if updates:
                cursor.executemany("UPDATE images SET file_size=?, file_type=?, ctime=? WHERE id=?", updates)
                self.conn.commit()

            if rows:
                print(f"[DB] Backfill complete.")

            # 3. One-time/Incremental curator migration: JSON sidecars -> DB rating/love/bomb.
            migrated, scanned, done = self.migrate_reactions_from_sidecars(directory_path)
            if migrated > 0:
                print(f"[DB] Reaction migration: restored {migrated} curated item(s) from {scanned} candidate sidecar(s).")
            elif not done and scanned > 0:
                print(f"[DB] Reaction migration: scanned {scanned} candidate sidecar(s) (no new curator data yet).")

            # 4. One-time/Incremental markings migration: JSON sidecars -> DB markings index.
            migrated_markings, scanned_marking_sidecars, marking_done = self.migrate_markings_from_sidecars(directory_path)
            if migrated_markings > 0:
                print(f"[DB] Marking migration: imported {migrated_markings} marking(s) from {scanned_marking_sidecars} candidate sidecar(s).")
            elif not marking_done and scanned_marking_sidecars > 0:
                print(f"[DB] Marking migration: scanned {scanned_marking_sidecars} candidate sidecar(s) (no indexed markings yet).")

            self.migrate_caption_attention_from_sidecars(directory_path)
            
        except sqlite3.Error as e:
            print(f"[DB] Maintenance error: {e}")

    def migrate_caption_attention_from_sidecars(self, directory_path: Path) -> int:
        """One-time backfill of caption-status counts from TagGUI JSON sidecars."""
        migration_key = 'caption_attention_migration_v1_done'
        if not self.enabled or not self.conn:
            return 0
        with self._db_lock:
            cursor = self.conn.cursor()
            cursor.execute('SELECT value FROM meta WHERE key = ?', (migration_key,))
            if cursor.fetchone() is not None:
                return 0
            cursor.execute('SELECT id, file_name FROM images')
            rows = cursor.fetchall()

        updates = []
        for image_id, file_name in rows:
            sidecar_path = preferred_taggui_sidecar_read_path(directory_path / str(file_name))
            if sidecar_path is None:
                continue
            try:
                with sidecar_path.open(encoding='utf-8') as source:
                    payload = json.load(source)
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            workspace = payload.get('caption_workspace') if isinstance(payload, dict) else None
            if not isinstance(workspace, dict) or workspace.get('version') != 1:
                continue
            needs_review, excluded = caption_attention_counts(
                normalize_caption_entries(workspace.get('entries'))
            )
            updates.append((needs_review, excluded, int(image_id)))

        with self._db_lock:
            cursor = self.conn.cursor()
            if updates:
                cursor.executemany(
                    '''UPDATE images
                       SET caption_needs_review_count = ?, caption_excluded_count = ?
                       WHERE id = ?''',
                    updates,
                )
            cursor.execute(
                'INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)',
                (migration_key, '1'),
            )
            self.conn.commit()
        return len(updates)

    def migrate_ratings_from_sidecars(
        self,
        directory_path: Path,
        *,
        batch_size: int = 2000,
        max_seconds: float = 2.5,
    ) -> tuple[int, int, bool]:
        """
        Incrementally migrate legacy rating values from JSON sidecars into DB.

        Returns:
            (migrated_count, scanned_sidecars_count, done)
        """
        if not self.enabled or not self.conn:
            return 0, 0, True

        if batch_size <= 0:
            batch_size = 2000
        if max_seconds <= 0:
            max_seconds = 2.5

        start_ts = time.monotonic()
        migrated_total = 0
        scanned_sidecars = 0

        done = False
        last_id = 0
        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.execute(
                    'SELECT value FROM meta WHERE key = ?',
                    (self.RATING_MIGRATION_DONE_KEY,),
                )
                row = cursor.fetchone()
                if row is not None and str(row[0]) == '1':
                    return 0, 0, True

                cursor.execute(
                    'SELECT value FROM meta WHERE key = ?',
                    (self.RATING_MIGRATION_LAST_ID_KEY,),
                )
                last_row = cursor.fetchone()
                if last_row is not None:
                    try:
                        last_id = int(last_row[0])
                    except Exception:
                        last_id = 0
        except sqlite3.Error:
            return 0, 0, True

        while (time.monotonic() - start_ts) < max_seconds:
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        '''
                        SELECT id, file_name
                        FROM images
                        WHERE id > ? AND COALESCE(rating, 0) <= 0.0
                        ORDER BY id
                        LIMIT ?
                        ''',
                        (int(last_id), int(batch_size)),
                    )
                    rows = cursor.fetchall()
            except sqlite3.Error:
                break

            if not rows:
                done = True
                break

            updates: list[tuple[float, int]] = []
            for row in rows:
                try:
                    row_id = int(row['id'] if isinstance(row, sqlite3.Row) else row[0])
                    rel_path = str(row['file_name'] if isinstance(row, sqlite3.Row) else row[1])
                except Exception:
                    continue

                if row_id > last_id:
                    last_id = row_id

                sidecar_path = preferred_taggui_sidecar_read_path(directory_path / rel_path)
                if sidecar_path is None:
                    continue
                try:
                    if sidecar_path.stat().st_size <= 0:
                        continue
                except OSError:
                    continue

                scanned_sidecars += 1
                try:
                    with sidecar_path.open(encoding='UTF-8') as fp:
                        meta = json.load(fp)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    continue

                raw_rating = meta.get('rating') if isinstance(meta, dict) else None
                if not isinstance(raw_rating, (int, float)):
                    continue

                rating_value = float(raw_rating)
                # Legacy-safe normalization: accept old 0..5 values too.
                if rating_value > 1.0 and rating_value <= 5.0:
                    rating_value = rating_value / 5.0
                rating_value = max(0.0, min(1.0, rating_value))

                # Skip explicit zeros; DB default already represents "no rating".
                if rating_value <= 0.0:
                    continue

                updates.append((rating_value, row_id))

            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    if updates:
                        cursor.executemany(
                            'UPDATE images SET rating = ? WHERE id = ?',
                            updates,
                        )
                        migrated_total += len(updates)

                    cursor.execute(
                        '''
                        INSERT INTO meta (key, value)
                        VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        ''',
                        (self.RATING_MIGRATION_LAST_ID_KEY, str(int(last_id))),
                    )

                    self.conn.commit()
            except sqlite3.Error:
                break

            if len(rows) < batch_size:
                done = True
                break

        if done:
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        '''
                        INSERT INTO meta (key, value)
                        VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        ''',
                        (self.RATING_MIGRATION_DONE_KEY, '1'),
                    )
                    self.conn.commit()
            except sqlite3.Error:
                pass

        return migrated_total, scanned_sidecars, done

    def migrate_tags_from_sidecars(
        self,
        directory_path: Path,
        tag_separator: str,
        *,
        batch_size: int = 2000,
        max_seconds: float = 2.5,
    ) -> tuple[int, int, bool]:
        """
        Incrementally reconcile legacy .txt sidecar tags into the DB tag index.

        Returns:
            (migrated_image_count, scanned_sidecars_count, done)
        """
        if not self.enabled or not self.conn:
            return 0, 0, True

        if batch_size <= 0:
            batch_size = 2000
        if max_seconds <= 0:
            max_seconds = 2.5

        start_ts = time.monotonic()
        migrated_total = 0
        scanned_sidecars = 0
        done = False
        last_id = 0

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.execute(
                    'SELECT value FROM meta WHERE key = ?',
                    (self.TAG_MIGRATION_DONE_KEY,),
                )
                row = cursor.fetchone()
                if row is not None and str(row[0]) == '1':
                    return 0, 0, True

                cursor.execute(
                    'SELECT value FROM meta WHERE key = ?',
                    (self.TAG_MIGRATION_LAST_ID_KEY,),
                )
                last_row = cursor.fetchone()
                if last_row is not None:
                    try:
                        last_id = int(last_row[0])
                    except Exception:
                        last_id = 0
        except sqlite3.Error:
            return 0, 0, True

        while (time.monotonic() - start_ts) < max_seconds:
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        '''
                        SELECT id, file_name, txt_sidecar_mtime
                        FROM images
                        WHERE id > ?
                        ORDER BY id
                        LIMIT ?
                        ''',
                        (int(last_id), int(batch_size)),
                    )
                    rows = cursor.fetchall()
                    if not rows:
                        done = True
                        break

                    image_ids = []
                    stored_mtimes: dict[int, float | None] = {}
                    rel_paths: dict[int, str] = {}
                    for row in rows:
                        try:
                            image_id = int(row['id'] if isinstance(row, sqlite3.Row) else row[0])
                            rel_path = str(row['file_name'] if isinstance(row, sqlite3.Row) else row[1])
                            raw_mtime = (
                                row['txt_sidecar_mtime'] if isinstance(row, sqlite3.Row) else row[2]
                            )
                        except Exception:
                            continue
                        image_ids.append(image_id)
                        rel_paths[image_id] = rel_path
                        stored_mtimes[image_id] = (
                            float(raw_mtime) if raw_mtime is not None else None
                        )
                        if image_id > last_id:
                            last_id = image_id

                    if not image_ids:
                        if len(rows) < batch_size:
                            done = True
                        continue

                    placeholders = ','.join('?' for _ in image_ids)
                    cursor.execute(
                        f'''
                        SELECT image_id, tag
                        FROM image_tags
                        WHERE image_id IN ({placeholders})
                        ORDER BY image_id, rowid
                        ''',
                        tuple(image_ids),
                    )
                    current_tag_rows = cursor.fetchall()
            except sqlite3.Error:
                break

            db_tags_by_image: dict[int, list[str]] = {image_id: [] for image_id in image_ids}
            for row in current_tag_rows:
                try:
                    image_id = int(row['image_id'] if isinstance(row, sqlite3.Row) else row[0])
                    tag = str(row['tag'] if isinstance(row, sqlite3.Row) else row[1])
                except Exception:
                    continue
                if image_id in db_tags_by_image:
                    db_tags_by_image[image_id].append(tag)

            mtime_only_updates: list[tuple[float | None, int]] = []
            rewritten_images: list[tuple[int, float | None, list[str]]] = []

            for image_id in image_ids:
                rel_path = rel_paths.get(image_id)
                if not rel_path:
                    continue

                text_path = (directory_path / rel_path).with_suffix('.txt')
                current_txt_mtime: float | None = None
                sidecar_tags: list[str] = []
                db_tags = [
                    tag for tag in (db_tags_by_image.get(image_id) or [])
                    if tag and tag != '__no_tags__'
                ]
                stored_txt_mtime = stored_mtimes.get(image_id)

                if text_path.exists():
                    try:
                        current_txt_mtime = float(text_path.stat().st_mtime)
                    except OSError:
                        current_txt_mtime = None

                if ((current_txt_mtime is None and stored_txt_mtime is None and not db_tags)
                        or (current_txt_mtime is not None
                            and stored_txt_mtime is not None
                            and abs(current_txt_mtime - stored_txt_mtime) <= 0.001)):
                    continue

                if text_path.exists():
                    scanned_sidecars += 1
                    try:
                        caption = text_path.read_text(encoding='utf-8', errors='replace')
                    except OSError:
                        caption = ''
                    if caption:
                        sidecar_tags = [
                            tag.strip()
                            for tag in caption.split(tag_separator)
                            if tag.strip()
                        ]

                unique_sidecar_tags = list(dict.fromkeys(sidecar_tags))
                if unique_sidecar_tags == db_tags:
                    mtime_only_updates.append((current_txt_mtime, image_id))
                    continue

                rewritten_images.append((image_id, current_txt_mtime, unique_sidecar_tags))

            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    if rewritten_images:
                        rewrite_ids = [image_id for image_id, _, _ in rewritten_images]
                        placeholders = ','.join('?' for _ in rewrite_ids)
                        cursor.execute(
                            f'DELETE FROM image_tags WHERE image_id IN ({placeholders})',
                            rewrite_ids,
                        )

                        insert_rows: list[tuple[int, str]] = []
                        for image_id, _, tags in rewritten_images:
                            if tags:
                                insert_rows.extend((image_id, tag) for tag in tags)
                            else:
                                insert_rows.append((image_id, '__no_tags__'))
                        if insert_rows:
                            execute_insert_batches(cursor,
                                'INSERT INTO image_tags (image_id, tag) VALUES (?, ?)',
                                insert_rows,
                            )
                        cursor.executemany(
                            'UPDATE images SET txt_sidecar_mtime = ? WHERE id = ?',
                            [(mtime, image_id) for image_id, mtime, _ in rewritten_images],
                        )
                        migrated_total += len(rewritten_images)

                    if mtime_only_updates:
                        cursor.executemany(
                            'UPDATE images SET txt_sidecar_mtime = ? WHERE id = ?',
                            mtime_only_updates,
                        )

                    cursor.execute(
                        '''
                        INSERT INTO meta (key, value)
                        VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        ''',
                        (self.TAG_MIGRATION_LAST_ID_KEY, str(int(last_id))),
                    )
                    self.conn.commit()
            except sqlite3.Error:
                break

            if len(rows) < batch_size:
                done = True
                break

        if done:
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        '''
                        INSERT INTO meta (key, value)
                        VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        ''',
                        (self.TAG_MIGRATION_DONE_KEY, '1'),
                    )
                    self.conn.commit()
            except sqlite3.Error:
                pass

        return migrated_total, scanned_sidecars, done

    def import_sidecar_ratings(self, updates: List[tuple[float, int]]) -> int:
        """Apply sidecar-derived ratings to unrated DB rows in one batch."""
        if not self.enabled or not self.conn or not updates:
            return 0

        normalized_updates: list[tuple[float, int]] = []
        for rating, image_id in updates:
            try:
                rating_value = float(rating)
                row_id = int(image_id)
            except Exception:
                continue
            rating_value = max(0.0, min(1.0, rating_value))
            if rating_value <= 0.0 or row_id <= 0:
                continue
            normalized_updates.append((rating_value, row_id))

        if not normalized_updates:
            return 0

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.executemany(
                    '''
                    UPDATE images
                    SET rating = ?
                    WHERE id = ? AND COALESCE(rating, 0.0) <= 0.0
                    ''',
                    normalized_updates,
                )
                changed = int(cursor.rowcount or 0)
                self.conn.commit()
                return changed
        except sqlite3.Error as e:
            print(f'Database rating import error: {e}')
            return 0

    def import_sidecar_reactions(
        self,
        updates: List[tuple[float, bool, bool, float | None, int]],
    ) -> int:
        """Apply sidecar-derived curator state to DB rows in one batch."""
        if not self.enabled or not self.conn or not updates:
            return 0

        normalized_updates: list[tuple[float, int, int, float | None, int]] = []
        for rating, love, bomb, reaction_updated_at, image_id in updates:
            try:
                rating_value = float(rating or 0.0)
                row_id = int(image_id)
            except Exception:
                continue
            rating_value = max(0.0, min(1.0, rating_value))
            if row_id <= 0:
                continue
            normalized_updates.append(
                (
                    rating_value,
                    int(bool(love)),
                    int(bool(bomb)),
                    normalize_sidecar_timestamp(reaction_updated_at),
                    row_id,
                )
            )

        if not normalized_updates:
            return 0

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.executemany(
                    '''
                    UPDATE images
                    SET
                        rating = CASE
                            WHEN COALESCE(rating, 0.0) <= 0.0 AND ? > 0.0 THEN ?
                            ELSE rating
                        END,
                        love = CASE
                            WHEN COALESCE(love, 0) = 0 AND ? != 0 THEN ?
                            ELSE love
                        END,
                        bomb = CASE
                            WHEN COALESCE(bomb, 0) = 0 AND ? != 0 THEN ?
                            ELSE bomb
                        END,
                        reaction_updated_at = CASE
                            WHEN reaction_updated_at IS NULL
                                 AND ? IS NOT NULL
                                 AND (
                                     ? > 0.0
                                     OR ? != 0
                                     OR ? != 0
                                     OR COALESCE(rating, 0.0) > 0.0
                                     OR COALESCE(love, 0) != 0
                                     OR COALESCE(bomb, 0) != 0
                                 )
                            THEN ?
                            ELSE reaction_updated_at
                        END
                    WHERE id = ?
                    ''',
                    [
                        (
                            rating_value,
                            rating_value,
                            love_value,
                            love_value,
                            bomb_value,
                            bomb_value,
                            reaction_ts,
                            rating_value,
                            love_value,
                            bomb_value,
                            reaction_ts,
                            row_id,
                        )
                        for rating_value, love_value, bomb_value, reaction_ts, row_id in normalized_updates
                    ],
                )
                self.conn.commit()
                return len(normalized_updates)
        except sqlite3.Error as e:
            print(f'Database reaction import error: {e}')
            return 0

    def migrate_reactions_from_sidecars(
        self,
        directory_path: Path,
        *,
        batch_size: int = 2000,
        max_seconds: float = 2.5,
    ) -> tuple[int, int, bool]:
        """
        Incrementally restore curator state from JSON sidecars into the DB.

        Returns:
            (migrated_count, scanned_sidecars_count, done)
        """
        if not self.enabled or not self.conn:
            return 0, 0, True

        if batch_size <= 0:
            batch_size = 2000
        if max_seconds <= 0:
            max_seconds = 2.5

        start_ts = time.monotonic()
        migrated_total = 0
        scanned_sidecars = 0
        done = False
        last_id = 0
        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.execute(
                    'SELECT value FROM meta WHERE key = ?',
                    (self.SIDECAR_REACTION_MIGRATION_DONE_KEY,),
                )
                row = cursor.fetchone()
                if row is not None and str(row[0]) == '1':
                    return 0, 0, True

                cursor.execute(
                    'SELECT value FROM meta WHERE key = ?',
                    (self.SIDECAR_REACTION_MIGRATION_LAST_ID_KEY,),
                )
                last_row = cursor.fetchone()
                if last_row is not None:
                    try:
                        last_id = int(last_row[0])
                    except Exception:
                        last_id = 0
        except sqlite3.Error:
            return 0, 0, True

        while (time.monotonic() - start_ts) < max_seconds:
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        '''
                        SELECT id, file_name, rating, love, bomb, reaction_updated_at
                        FROM images
                        WHERE id > ?
                          AND (
                              COALESCE(rating, 0) <= 0.0
                              OR COALESCE(love, 0) = 0
                              OR COALESCE(bomb, 0) = 0
                              OR reaction_updated_at IS NULL
                          )
                        ORDER BY id
                        LIMIT ?
                        ''',
                        (int(last_id), int(batch_size)),
                    )
                    rows = cursor.fetchall()
            except sqlite3.Error:
                break

            if not rows:
                done = True
                break

            updates: list[tuple[float, int, int, float | None, int]] = []
            for row in rows:
                try:
                    row_id = int(row['id'] if isinstance(row, sqlite3.Row) else row[0])
                    rel_path = str(row['file_name'] if isinstance(row, sqlite3.Row) else row[1])
                except Exception:
                    continue

                if row_id > last_id:
                    last_id = row_id

                sidecar_path = preferred_taggui_sidecar_read_path(directory_path / rel_path)
                if sidecar_path is None:
                    continue
                try:
                    if sidecar_path.stat().st_size <= 0:
                        continue
                except OSError:
                    continue

                scanned_sidecars += 1
                try:
                    with sidecar_path.open(encoding='UTF-8') as fp:
                        meta = json.load(fp)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    continue

                merged_state = build_sidecar_reaction_recovery(row, meta)
                if not merged_state:
                    continue

                updates.append(
                    (
                        float(merged_state.get('rating', 0.0) or 0.0),
                        int(bool(merged_state.get('love', False))),
                        int(bool(merged_state.get('bomb', False))),
                        merged_state.get('reaction_updated_at'),
                        row_id,
                    )
                )

            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    if updates:
                        cursor.executemany(
                            '''
                            UPDATE images
                            SET
                                rating = CASE
                                    WHEN COALESCE(rating, 0.0) <= 0.0 AND ? > 0.0 THEN ?
                                    ELSE rating
                                END,
                                love = CASE
                                    WHEN COALESCE(love, 0) = 0 AND ? != 0 THEN ?
                                    ELSE love
                                END,
                                bomb = CASE
                                    WHEN COALESCE(bomb, 0) = 0 AND ? != 0 THEN ?
                                    ELSE bomb
                                END,
                                reaction_updated_at = CASE
                                    WHEN reaction_updated_at IS NULL
                                         AND ? IS NOT NULL
                                         AND (
                                             ? > 0.0
                                             OR ? != 0
                                             OR ? != 0
                                             OR COALESCE(rating, 0.0) > 0.0
                                             OR COALESCE(love, 0) != 0
                                             OR COALESCE(bomb, 0) != 0
                                         )
                                    THEN ?
                                    ELSE reaction_updated_at
                                END
                            WHERE id = ?
                            ''',
                            [
                                (
                                    rating_value,
                                    rating_value,
                                    love_value,
                                    love_value,
                                    bomb_value,
                                    bomb_value,
                                    reaction_ts,
                                    rating_value,
                                    love_value,
                                    bomb_value,
                                    reaction_ts,
                                    row_id,
                                )
                                for rating_value, love_value, bomb_value, reaction_ts, row_id in updates
                            ],
                        )
                        migrated_total += len(updates)

                    cursor.execute(
                        '''
                        INSERT INTO meta (key, value)
                        VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        ''',
                        (self.SIDECAR_REACTION_MIGRATION_LAST_ID_KEY, str(int(last_id))),
                    )

                    self.conn.commit()
            except sqlite3.Error:
                break

            if len(rows) < batch_size:
                done = True
                break

        if done:
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        '''
                        INSERT INTO meta (key, value)
                        VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        ''',
                        (self.SIDECAR_REACTION_MIGRATION_DONE_KEY, '1'),
                    )
                    self.conn.commit()
            except sqlite3.Error:
                pass

        return migrated_total, scanned_sidecars, done

    def import_sidecar_review_state(
        self,
        updates: List[tuple[int, int, float | None, int]],
    ) -> int:
        """Apply sidecar-derived review state to DB rows in one batch."""
        if not self.enabled or not self.conn or not updates:
            return 0

        normalized_updates: list[tuple[int, int, float | None, int]] = []
        for review_rank, review_flags, review_updated_at, image_id in updates:
            try:
                row_id = int(image_id)
            except Exception:
                continue
            if row_id <= 0:
                continue
            normalized_rank, normalized_flags = normalize_review_state(
                review_rank,
                review_flags,
            )
            normalized_updates.append(
                (
                    int(normalized_rank),
                    int(normalized_flags),
                    normalize_sidecar_timestamp(review_updated_at),
                    row_id,
                )
            )

        if not normalized_updates:
            return 0

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.executemany(
                    '''
                    UPDATE images
                    SET review_rank = ?, review_flags = ?, review_updated_at = ?
                    WHERE id = ?
                    ''',
                    normalized_updates,
                )
                self.conn.commit()
                return len(normalized_updates)
        except sqlite3.Error as e:
            print(f'Database review import error: {e}')
            return 0

    def migrate_review_state_from_sidecars(
        self,
        directory_path: Path,
        *,
        batch_size: int = 2000,
        max_seconds: float = 2.5,
    ) -> tuple[int, int, bool]:
        """
        Incrementally restore structured review state from JSON sidecars.

        Returns:
            (migrated_count, scanned_sidecars_count, done)
        """
        if not self.enabled or not self.conn:
            return 0, 0, True

        if batch_size <= 0:
            batch_size = 2000
        if max_seconds <= 0:
            max_seconds = 2.5

        start_ts = time.monotonic()
        migrated_total = 0
        scanned_sidecars = 0
        done = False
        last_id = 0
        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.execute(
                    'SELECT value FROM meta WHERE key = ?',
                    (self.SIDECAR_REVIEW_MIGRATION_DONE_KEY,),
                )
                row = cursor.fetchone()
                if row is not None and str(row[0]) == '1':
                    return 0, 0, True

                cursor.execute(
                    'SELECT value FROM meta WHERE key = ?',
                    (self.SIDECAR_REVIEW_MIGRATION_LAST_ID_KEY,),
                )
                last_row = cursor.fetchone()
                if last_row is not None:
                    try:
                        last_id = int(last_row[0])
                    except Exception:
                        last_id = 0
        except sqlite3.Error:
            return 0, 0, True

        while (time.monotonic() - start_ts) < max_seconds:
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        '''
                        SELECT id, file_name, review_rank, review_flags, review_updated_at
                        FROM images
                        WHERE id > ?
                        ORDER BY id
                        LIMIT ?
                        ''',
                        (int(last_id), int(batch_size)),
                    )
                    rows = cursor.fetchall()
            except sqlite3.Error:
                break

            if not rows:
                done = True
                break

            updates: list[tuple[int, int, float | None, int]] = []
            for row in rows:
                try:
                    row_id = int(row['id'] if isinstance(row, sqlite3.Row) else row[0])
                    rel_path = str(row['file_name'] if isinstance(row, sqlite3.Row) else row[1])
                except Exception:
                    continue

                if row_id > last_id:
                    last_id = row_id

                sidecar_path = preferred_taggui_sidecar_read_path(directory_path / rel_path)
                if sidecar_path is None:
                    continue
                try:
                    if sidecar_path.stat().st_size <= 0:
                        continue
                except OSError:
                    continue

                scanned_sidecars += 1
                try:
                    with sidecar_path.open(encoding='UTF-8') as fp:
                        meta = json.load(fp)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    continue

                merged_state = build_sidecar_review_recovery(row, meta)
                if not merged_state:
                    continue

                updates.append(
                    (
                        int(merged_state.get('review_rank', 0) or 0),
                        int(merged_state.get('review_flags', 0) or 0),
                        merged_state.get('review_updated_at'),
                        row_id,
                    )
                )

            migrated_total += int(self.import_sidecar_review_state(updates) or 0)

            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        '''
                        INSERT INTO meta (key, value)
                        VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        ''',
                        (self.SIDECAR_REVIEW_MIGRATION_LAST_ID_KEY, str(int(last_id))),
                    )
                    self.conn.commit()
            except sqlite3.Error:
                break

            if len(rows) < batch_size:
                done = True
                break

        if done:
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        '''
                        INSERT INTO meta (key, value)
                        VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        ''',
                        (self.SIDECAR_REVIEW_MIGRATION_DONE_KEY, '1'),
                    )
                    self.conn.commit()
            except sqlite3.Error:
                pass

        return migrated_total, scanned_sidecars, done

    def migrate_markings_from_sidecars(
        self,
        directory_path: Path,
        *,
        batch_size: int = 1000,
        max_seconds: float = 2.5,
    ) -> tuple[int, int, bool]:
        """
        Incrementally migrate existing sidecar markings into the DB search index.

        Returns:
            (migrated_markings_count, scanned_sidecars_count, done)
        """
        if not self.enabled or not self.conn:
            return 0, 0, True

        if batch_size <= 0:
            batch_size = 1000
        if max_seconds <= 0:
            max_seconds = 2.5

        start_ts = time.monotonic()
        migrated_total = 0
        scanned_sidecars = 0
        done = False
        last_id = 0

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.execute(
                    'SELECT value FROM meta WHERE key = ?',
                    (self.MARKING_MIGRATION_DONE_KEY,),
                )
                row = cursor.fetchone()
                if row is not None and str(row[0]) == '1':
                    return 0, 0, True

                cursor.execute(
                    'SELECT value FROM meta WHERE key = ?',
                    (self.MARKING_MIGRATION_LAST_ID_KEY,),
                )
                last_row = cursor.fetchone()
                if last_row is not None:
                    try:
                        last_id = int(last_row[0])
                    except Exception:
                        last_id = 0
        except sqlite3.Error:
            return 0, 0, True

        while (time.monotonic() - start_ts) < max_seconds:
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        '''
                        SELECT id, file_name
                        FROM images
                        WHERE id > ?
                        ORDER BY id
                        LIMIT ?
                        ''',
                        (int(last_id), int(batch_size)),
                    )
                    rows = cursor.fetchall()
            except sqlite3.Error:
                break

            if not rows:
                done = True
                break

            pending_rows: list[tuple[int, str, str, float, int | None, int | None, int | None, int | None]] = []
            processed_ids: list[int] = []
            for row in rows:
                try:
                    row_id = int(row['id'] if isinstance(row, sqlite3.Row) else row[0])
                    rel_path = str(row['file_name'] if isinstance(row, sqlite3.Row) else row[1])
                except Exception:
                    continue

                if row_id > last_id:
                    last_id = row_id
                processed_ids.append(row_id)

                sidecar_path = preferred_taggui_sidecar_read_path(directory_path / rel_path)
                if sidecar_path is None:
                    continue
                try:
                    if sidecar_path.stat().st_size <= 0:
                        continue
                except OSError:
                    continue

                scanned_sidecars += 1
                try:
                    with sidecar_path.open(encoding='UTF-8') as fp:
                        meta = json.load(fp)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    continue

                raw_markings = meta.get('markings') if isinstance(meta, dict) else None
                if not isinstance(raw_markings, list):
                    continue

                for marking in raw_markings:
                    if not isinstance(marking, dict):
                        continue
                    rect = marking.get('rect')
                    if not isinstance(rect, (list, tuple)) or len(rect) < 4:
                        continue
                    try:
                        x, y, width, height = [int(round(float(v))) for v in rect[:4]]
                    except Exception:
                        continue
                    label = str(marking.get('label') or '').strip()
                    marking_type = str(marking.get('type') or '').strip().lower()
                    if not label or not marking_type:
                        continue
                    try:
                        confidence = float(marking.get('confidence', 1.0) or 1.0)
                    except Exception:
                        confidence = 1.0
                    pending_rows.append(
                        (row_id, label, marking_type, confidence, x, y, width, height)
                    )

            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    if processed_ids:
                        placeholders = ','.join('?' for _ in processed_ids)
                        cursor.execute(
                            f'DELETE FROM image_markings WHERE image_id IN ({placeholders})',
                            processed_ids,
                        )
                    if pending_rows:
                        execute_insert_batches(cursor,
                            '''
                            INSERT INTO image_markings
                            (image_id, label, type, confidence, x, y, width, height)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            ''',
                            pending_rows,
                        )
                        migrated_total += len(pending_rows)
                    cursor.execute(
                        '''
                        INSERT INTO meta (key, value)
                        VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        ''',
                        (self.MARKING_MIGRATION_LAST_ID_KEY, str(int(last_id))),
                    )
                    self.conn.commit()
            except sqlite3.Error:
                break

            if len(rows) < batch_size:
                done = True
                break

        if done:
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        '''
                        INSERT INTO meta (key, value)
                        VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        ''',
                        (self.MARKING_MIGRATION_DONE_KEY, '1'),
                    )
                    self.conn.commit()
            except sqlite3.Error:
                pass

        return migrated_total, scanned_sidecars, done


    @staticmethod
    def _insert_image_rows(cursor, rows, *, strict=False):
        insert = 'INSERT' if strict else 'INSERT OR IGNORE'
        on_conflict = 'ON CONFLICT(file_name) DO NOTHING' if strict else ''
        return execute_insert_batches(cursor, f'''
            {insert} INTO images
            (file_name, width, height, aspect_ratio, is_video, video_fps,
             video_duration, video_frame_count, mtime, rating, indexed_at,
             file_size, file_type, ctime)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            {on_conflict}
        ''', rows)

    def _bulk_insert_chunk(self, data_chunk):
        """Helper to insert a chunk of data."""
        with self._db_lock:
            try:
                cursor = self.conn.cursor()
                inserted = self._insert_image_rows(cursor, data_chunk)
                if inserted:
                    cursor.execute('DELETE FROM ordered_image_cache')
                self.conn.commit()
                if inserted:
                    self._order_cache_signature = None
            except sqlite3.Error as e:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                print(f'Database bulk insert error: {e}')

    def _create_ideogram_caption_schema(self, cursor):
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS image_ideogram_captions (
                image_id INTEGER PRIMARY KEY,
                search_text TEXT NOT NULL,
                sidecar_mtime REAL,
                FOREIGN KEY (image_id) REFERENCES images(id) ON DELETE CASCADE
            )
        ''')
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_ideogram_caption_image_id '
            'ON image_ideogram_captions(image_id)'
        )
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS image_ideogram_terms (
                image_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                label TEXT NOT NULL,
                value TEXT NOT NULL,
                element_index INTEGER,
                FOREIGN KEY (image_id) REFERENCES images(id) ON DELETE CASCADE
            )
        ''')
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_ideogram_terms_value '
            'ON image_ideogram_terms(value)'
        )
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_ideogram_terms_kind_value '
            'ON image_ideogram_terms(kind, value)'
        )
        cursor.execute(
            'CREATE INDEX IF NOT EXISTS idx_ideogram_terms_image_id '
            'ON image_ideogram_terms(image_id)'
        )

    def _ideogram_sidecar_index_state(
        self,
        media_path: Path,
    ) -> tuple[float | None, str, list[tuple[str, str, str, int | None]]]:
        preferred_path = Path(media_path).with_suffix('.ideogram.json')
        legacy_path = Path(media_path).with_suffix('.json')
        sidecar_path = preferred_path if preferred_path.exists() else legacy_path
        sidecar_mtime = None
        try:
            if sidecar_path.exists():
                sidecar_mtime = float(sidecar_path.stat().st_mtime)
        except OSError:
            sidecar_mtime = None
        search_text = discover_ideogram_search_text(Path(media_path))
        terms: list[tuple[str, str, str, int | None]] = []
        try:
            caption = discover_ideogram_caption(Path(media_path))
        except IdeogramCaptionError:
            caption = None
        if caption is not None:
            for chip in ideogram_caption_chips(caption, include_palette=True):
                value = str(chip.text or '').strip()
                if value:
                    terms.append((
                        str(chip.kind),
                        str(chip.label),
                        value,
                        chip.element_index,
                    ))
        return sidecar_mtime, search_text, terms

    def _replace_ideogram_terms(
        self,
        cursor,
        image_id: int,
        terms: list[tuple[str, str, str, int | None]],
    ):
        cursor.execute(
            'DELETE FROM image_ideogram_terms WHERE image_id = ?',
            (image_id,),
        )
        if terms:
            execute_insert_batches(cursor,
                '''
                INSERT INTO image_ideogram_terms
                    (image_id, kind, label, value, element_index)
                VALUES (?, ?, ?, ?, ?)
                ''',
                [
                    (image_id, kind, label, value, element_index)
                    for kind, label, value, element_index in terms
                ],
            )

    def set_ideogram_caption_text_for_file(
        self,
        file_name: str,
        media_path: Path,
    ) -> None:
        """Refresh flattened Ideogram search text for one indexed file."""
        if not self.enabled or not self.conn:
            return
        sidecar_mtime, search_text, terms = self._ideogram_sidecar_index_state(media_path)
        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.execute(
                    'SELECT id FROM images WHERE file_name = ?',
                    (file_name,),
                )
                row = cursor.fetchone()
                if row is None:
                    return
                image_id = int(row[0])
                if not search_text and sidecar_mtime is None:
                    cursor.execute(
                        'DELETE FROM image_ideogram_captions WHERE image_id = ?',
                        (image_id,),
                    )
                    self._replace_ideogram_terms(cursor, image_id, [])
                else:
                    cursor.execute(
                        '''
                        INSERT INTO image_ideogram_captions
                            (image_id, search_text, sidecar_mtime)
                        VALUES (?, ?, ?)
                        ON CONFLICT(image_id) DO UPDATE SET
                            search_text = excluded.search_text,
                            sidecar_mtime = excluded.sidecar_mtime
                        ''',
                        (image_id, search_text, sidecar_mtime),
                    )
                    self._replace_ideogram_terms(cursor, image_id, terms)
                self.conn.commit()
        except sqlite3.Error as e:
            print(f'Database Ideogram caption update error: {e}')

    def migrate_ideogram_captions_from_sidecars(
        self,
        directory_path: Path,
        *,
        batch_size: int = 2000,
        max_seconds: float = 2.5,
    ) -> tuple[int, int, bool]:
        """Incrementally backfill Ideogram caption search text from sidecars."""
        if not self.enabled or not self.conn or not directory_path:
            return 0, 0, True
        if batch_size <= 0:
            batch_size = 2000
        if max_seconds <= 0:
            max_seconds = 2.5

        try:
            done_value = self.get_meta_value(self.IDEOGRAM_MIGRATION_DONE_KEY)
            if done_value == '1':
                return 0, 0, True
            last_id = int(self.get_meta_value(self.IDEOGRAM_MIGRATION_LAST_ID_KEY, '0') or 0)
        except Exception:
            last_id = 0

        updated_total = 0
        scanned_sidecars = 0
        done = False
        start_ts = time.monotonic()

        while (time.monotonic() - start_ts) < max_seconds:
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        '''
                        SELECT images.id, images.file_name,
                               image_ideogram_captions.sidecar_mtime,
                               image_ideogram_captions.search_text
                        FROM images
                        LEFT JOIN image_ideogram_captions
                            ON image_ideogram_captions.image_id = images.id
                        WHERE images.id > ?
                        ORDER BY images.id
                        LIMIT ?
                        ''',
                        (int(last_id), int(batch_size)),
                    )
                    rows = cursor.fetchall()
            except sqlite3.Error:
                break

            if not rows:
                done = True
                break

            updated_total += self._reconcile_ideogram_rows(rows, directory_path)
            for row in rows:
                try:
                    rel_path = str(row['file_name'] if isinstance(row, sqlite3.Row) else row[1])
                    last_id = int(row['id'] if isinstance(row, sqlite3.Row) else row[0])
                except Exception:
                    continue
                media_path = directory_path / rel_path
                if media_path.with_suffix('.ideogram.json').exists() or media_path.with_suffix('.json').exists():
                    scanned_sidecars += 1

            self.set_meta_value(self.IDEOGRAM_MIGRATION_LAST_ID_KEY, str(int(last_id)))
            if len(rows) < batch_size:
                done = True
                break

        if done:
            self.set_meta_value(self.IDEOGRAM_MIGRATION_DONE_KEY, '1')
        return updated_total, scanned_sidecars, done

    def reconcile_ideogram_captions_for_relative_paths(
        self,
        directory_path: Path,
        rel_paths: list[str],
        *,
        batch_size: int = 1000,
    ) -> int:
        """Reconcile Ideogram caption rows for specific relative media paths."""
        if not self.enabled or not self.conn or not directory_path or not rel_paths:
            return 0

        normalized_paths = []
        for rel_path in rel_paths:
            path_text = str(rel_path or '').strip()
            if path_text and path_text not in normalized_paths:
                normalized_paths.append(path_text)
        if not normalized_paths:
            return 0

        rows = []
        query_batch = 500
        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                for start in range(0, len(normalized_paths), query_batch):
                    batch_paths = normalized_paths[start:start + query_batch]
                    placeholders = ','.join('?' for _ in batch_paths)
                    cursor.execute(
                        f'''
                        SELECT images.id, images.file_name,
                               image_ideogram_captions.sidecar_mtime,
                               image_ideogram_captions.search_text
                        FROM images
                        LEFT JOIN image_ideogram_captions
                            ON image_ideogram_captions.image_id = images.id
                        WHERE images.file_name IN ({placeholders})
                        ORDER BY images.id
                        ''',
                        tuple(batch_paths),
                    )
                    rows.extend(cursor.fetchall())
        except sqlite3.Error:
            return 0

        return self._reconcile_ideogram_rows(
            rows,
            directory_path,
            batch_size=batch_size,
        )

    def reconcile_ideogram_captions_incremental(
        self,
        directory_path: Path,
        *,
        batch_size: int = 2000,
        max_seconds: float = 1.5,
    ) -> tuple[int, int, bool]:
        """Reconcile one bounded batch of Ideogram caption rows."""
        if not self.enabled or not self.conn or not directory_path:
            return 0, 0, False
        if batch_size <= 0:
            batch_size = 2000
        if max_seconds <= 0:
            max_seconds = 1.5

        try:
            last_id = int(self.get_meta_value(self.IDEOGRAM_RECONCILE_LAST_ID_KEY, '0') or 0)
        except Exception:
            last_id = 0

        updated_total = 0
        processed_total = 0
        wrapped = False
        start_ts = time.monotonic()

        while (time.monotonic() - start_ts) < max_seconds:
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        '''
                        SELECT images.id, images.file_name,
                               image_ideogram_captions.sidecar_mtime,
                               image_ideogram_captions.search_text
                        FROM images
                        LEFT JOIN image_ideogram_captions
                            ON image_ideogram_captions.image_id = images.id
                        WHERE images.id > ?
                        ORDER BY images.id
                        LIMIT ?
                        ''',
                        (int(last_id), int(batch_size)),
                    )
                    rows = cursor.fetchall()
            except sqlite3.Error:
                break

            if not rows:
                if last_id != 0:
                    self.set_meta_value(self.IDEOGRAM_RECONCILE_LAST_ID_KEY, '0')
                    wrapped = True
                break

            updated_total += self._reconcile_ideogram_rows(
                rows,
                directory_path,
                batch_size=batch_size,
            )
            processed_total += len(rows)
            try:
                last_row = rows[-1]
                last_id = int(last_row['id'] if isinstance(last_row, sqlite3.Row) else last_row[0])
            except Exception:
                break

            if len(rows) < batch_size:
                self.set_meta_value(self.IDEOGRAM_RECONCILE_LAST_ID_KEY, '0')
                wrapped = True
                break
            self.set_meta_value(self.IDEOGRAM_RECONCILE_LAST_ID_KEY, str(int(last_id)))

        return updated_total, processed_total, wrapped

    def _reconcile_ideogram_rows(
        self,
        rows,
        directory_path: Path,
        *,
        batch_size: int = 1000,
    ) -> int:
        if not rows:
            return 0

        updated_total = 0
        batch_size = max(1, int(batch_size))
        for start in range(0, len(rows), batch_size):
            batch = rows[start:start + batch_size]
            upserts: list[tuple[int, str, float | None, list[tuple[str, str, str, int | None]]]] = []
            deletes: list[int] = []
            for row in batch:
                try:
                    image_id = int(row['id'] if isinstance(row, sqlite3.Row) else row[0])
                    rel_path = str(row['file_name'] if isinstance(row, sqlite3.Row) else row[1])
                    stored_mtime = row['sidecar_mtime'] if isinstance(row, sqlite3.Row) else row[2]
                    stored_text = row['search_text'] if isinstance(row, sqlite3.Row) else row[3]
                except Exception:
                    continue

                current_mtime, current_text, current_terms = self._ideogram_sidecar_index_state(
                    directory_path / rel_path
                )
                normalized_stored_mtime = (
                    float(stored_mtime) if stored_mtime is not None else None
                )
                if (
                    current_mtime is not None
                    and normalized_stored_mtime is not None
                    and abs(current_mtime - normalized_stored_mtime) <= 0.001
                    and str(stored_text or '') == current_text
                ):
                    continue
                if current_mtime is None and normalized_stored_mtime is None and not current_text and not stored_text:
                    continue

                if not current_text and current_mtime is None:
                    deletes.append(image_id)
                else:
                    upserts.append((image_id, current_text, current_mtime, current_terms))

            if not upserts and not deletes:
                continue
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    if deletes:
                        placeholders = ','.join('?' for _ in deletes)
                        cursor.execute(
                            f'DELETE FROM image_ideogram_captions WHERE image_id IN ({placeholders})',
                            deletes,
                        )
                        cursor.execute(
                            f'DELETE FROM image_ideogram_terms WHERE image_id IN ({placeholders})',
                            deletes,
                        )
                        updated_total += len(deletes)
                    if upserts:
                        execute_insert_batches(cursor,
                            '''
                            INSERT INTO image_ideogram_captions
                                (image_id, search_text, sidecar_mtime)
                            VALUES (?, ?, ?)
                            ON CONFLICT(image_id) DO UPDATE SET
                                search_text = excluded.search_text,
                                sidecar_mtime = excluded.sidecar_mtime
                            ''',
                            [
                                (image_id, search_text, sidecar_mtime)
                                for image_id, search_text, sidecar_mtime, _terms in upserts
                            ],
                        )
                        for image_id, _search_text, _sidecar_mtime, terms in upserts:
                            self._replace_ideogram_terms(cursor, image_id, terms)
                        updated_total += len(upserts)
                    self.conn.commit()
            except sqlite3.Error:
                continue

        return updated_total

    def set_markings_for_image(self, image_id: int, markings: List[Dict[str, Any]]):
        """Replace searchable markings for one image."""
        if not self.enabled or not self.conn:
            return

        normalized_rows: list[tuple[int, str, str, float, int | None, int | None, int | None, int | None]] = []
        for marking in markings or []:
            if not isinstance(marking, dict):
                continue

            rect = marking.get('rect')
            if isinstance(rect, (list, tuple)) and len(rect) >= 4:
                try:
                    x, y, width, height = [int(round(float(v))) for v in rect[:4]]
                except Exception:
                    x = y = width = height = None
            else:
                x = y = width = height = None

            label = str(marking.get('label') or '').strip()
            marking_type = str(marking.get('type') or '').strip().lower()
            if not label or not marking_type:
                continue

            try:
                confidence = float(marking.get('confidence', 1.0) or 1.0)
            except Exception:
                confidence = 1.0

            normalized_rows.append(
                (image_id, label, marking_type, confidence, x, y, width, height)
            )

        try:
            cursor = self.conn.cursor()
            cursor.execute('DELETE FROM image_markings WHERE image_id = ?', (image_id,))
            if normalized_rows:
                execute_insert_batches(cursor,
                    '''
                    INSERT INTO image_markings
                    (image_id, label, type, confidence, x, y, width, height)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ''',
                    normalized_rows,
                )
            self.commit()
        except sqlite3.Error as e:
            print(f'Database marking write error: {e}')
    def commit(self):
        """Commit pending transactions."""
        if not self.conn:
            return

        # Retry with exponential backoff for locked database
        max_retries = 3
        for attempt in range(max_retries):
            try:
                with self._db_lock:
                    self.conn.commit()
                return  # Success

            except sqlite3.OperationalError as e:
                if 'locked' in str(e).lower() and attempt < max_retries - 1:
                    # Database locked, retry with backoff
                    time.sleep(0.1 * (2 ** attempt))  # 0.1s, 0.2s, 0.4s
                    continue
                print(f'Database commit error: {e}')
                return

            except sqlite3.Error as e:
                print(f'Database commit error: {e}')
                return

    def close(self):
        """Close the database connection after any in-flight operation finishes."""
        with self._db_lock:
            conn = self.conn
            self.conn = None
            if conn is None:
                return
            try:
                conn.commit()
            except sqlite3.Error:
                pass
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def __del__(self):
        """Ensure connection is closed on deletion."""
        self.close()

    # ========== Paginated Query Methods ==========

    def count(self, filter_sql: str = '', bindings: tuple = ()) -> int:
        """Get total count of images, optionally filtered."""
        if not self._ensure_connection():
            return 0

        try:
            cursor = self.conn.cursor()
            query = 'SELECT COUNT(*) FROM images'
            if filter_sql:
                query += f' WHERE {filter_sql}'
            cursor.execute(query, bindings)
            return cursor.fetchone()[0]
        except sqlite3.Error as e:
            print(f'Database count error: {e}')
            return 0

    def count_or_raise(self, filter_sql='', bindings=()):
        """Owned preparation must distinguish query failure from an empty view."""
        if not self._ensure_connection():
            raise sqlite3.OperationalError('Database is unavailable')
        with self._db_lock:
            query = 'SELECT COUNT(*) FROM images'
            if filter_sql:
                query += f' WHERE {filter_sql}'
            return int(self.conn.execute(query, self._normalize_bindings(bindings)).fetchone()[0])

    @staticmethod
    def _reaction_sort_bucket_expr() -> str:
        return (
            "CASE "
            "WHEN COALESCE(love, 0) != 0 AND COALESCE(bomb, 0) = 0 AND COALESCE(rating, 0) > 0 THEN 0 "
            "WHEN COALESCE(love, 0) != 0 AND COALESCE(bomb, 0) = 0 THEN 1 "
            "WHEN COALESCE(love, 0) != 0 AND COALESCE(bomb, 0) != 0 AND COALESCE(rating, 0) > 0 THEN 2 "
            "WHEN COALESCE(love, 0) != 0 AND COALESCE(bomb, 0) != 0 THEN 3 "
            "WHEN COALESCE(love, 0) = 0 AND COALESCE(bomb, 0) = 0 THEN 4 "
            "ELSE 5 END"
        )

    @classmethod
    def _reaction_sort_time_expr(cls) -> str:
        active_curated = (
            "(COALESCE(rating, 0) > 0 OR COALESCE(love, 0) != 0 OR COALESCE(bomb, 0) != 0)"
        )
        return (
            "COALESCE("
            f"CASE WHEN {active_curated} THEN reaction_updated_at END, "
            "ctime, mtime)"
        )

    def _sort_terms(self, sort_field: str, sort_dir: str, sort_expr=None):
        """Canonical SQL ordering shared by pages and NULL-safe rank lookup."""
        if sort_field == 'review_time':
            latest = 'MAX(COALESCE(review_updated_at, 0), COALESCE(reaction_updated_at, 0))'
            return (
                (f'({latest} = 0)', 'ASC'),
                (latest, sort_dir),
                ('file_name', 'ASC'),
                ('id', 'ASC'),
            )
        if sort_field == 'love_rate_bomb':
            reverse = sort_dir == 'DESC'
            return (
                (self._reaction_sort_bucket_expr(), 'DESC' if reverse else 'ASC'),
                ('COALESCE(rating, 0)', 'ASC' if reverse else 'DESC'),
                (self._reaction_sort_time_expr(), 'ASC' if reverse else 'DESC'),
                ('file_name', sort_dir), ('id', sort_dir),
            )
        return ((sort_expr, sort_dir), ('id', sort_dir))

    def _resolve_sort_order(self, sort_field: str, sort_dir: str = 'DESC', **kwargs) -> tuple[str, str, Optional[str], str]:
        """Normalize sort parameters and return the SQL ORDER BY clause."""
        valid_sort_fields = {
            'mtime', 'file_name', 'aspect_ratio', 'rating', 'width', 'height',
            'id', 'RANDOM()', 'width * height', 'file_size', 'file_type',
            'ctime', 'love_rate_bomb', 'review_time'
        }
        if sort_field not in valid_sort_fields:
            sort_field = 'mtime'

        normalized_dir = sort_dir.upper()
        if normalized_dir not in ('ASC', 'DESC'):
            normalized_dir = 'DESC'

        if sort_field in ('love_rate_bomb', 'review_time'):
            order_clause = ', '.join(f'{expr} {direction}' for expr, direction
                                     in self._sort_terms(sort_field, normalized_dir))
            return sort_field, normalized_dir, None, order_clause

        sort_expr = sort_field
        if sort_field == 'RANDOM()':
            seed = kwargs.get('random_seed', 1234567)
            sort_expr = f"STABLE_RANDOM_KEY(file_name, {int(seed)})"
        elif sort_field == 'ctime':
            sort_expr = 'COALESCE(ctime, mtime)'
        elif sort_field == 'file_size':
            sort_expr = 'COALESCE(file_size, 0)'

        order_clause = ', '.join(f'{expr} {direction}' for expr, direction
                                 in self._sort_terms(sort_field, normalized_dir, sort_expr))
        return sort_field, normalized_dir, sort_expr, order_clause

    @staticmethod
    def _create_order_view_schema(cursor):
        """Track relevant writes across connections; native cache flags are excluded."""
        cursor.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('order_revision','0')")
        cursor.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('random_order_revision','0')")
        for event in ('INSERT', 'DELETE', 'UPDATE'):
            operation = 'UPDATE OF id, file_name, is_video' if event == 'UPDATE' else event
            condition = (
                ' WHEN OLD.id IS NOT NEW.id OR OLD.file_name IS NOT NEW.file_name '
                'OR OLD.is_video IS NOT NEW.is_video' if event == 'UPDATE' else ''
            )
            cursor.execute(f'''CREATE TRIGGER IF NOT EXISTS random_order_images_{event.lower()}
                AFTER {operation} ON images{condition} BEGIN
                UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='random_order_revision'; END''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS ordered_views (
            id INTEGER PRIMARY KEY AUTOINCREMENT, cache_key TEXT UNIQUE NOT NULL,
            canonical_key TEXT NOT NULL, revision INTEGER NOT NULL)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS ordered_view_items (
            view_id INTEGER NOT NULL, rank INTEGER NOT NULL, image_id INTEGER NOT NULL,
            PRIMARY KEY(view_id,rank), UNIQUE(view_id,image_id))''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS image_scopes (
            scope_id TEXT NOT NULL, file_name TEXT NOT NULL,
            PRIMARY KEY(scope_id,file_name)) WITHOUT ROWID''')
        tables = ('images', 'image_tags', 'image_markings',
                  'image_ideogram_captions', 'image_ideogram_terms')
        trigger_version = cursor.execute("SELECT value FROM meta WHERE key='order_trigger_version'").fetchone()
        replace_triggers = trigger_version is None or trigger_version[0] != '2'
        for table in tables:
            columns = [row[1] for row in cursor.execute(f'PRAGMA table_info({table})')]
            relevant = [name for name in columns if name not in
                        ('thumbnail_cached', 'indexed_at', 'txt_sidecar_mtime')]
            changed = ' OR '.join(f'OLD.{name} IS NOT NEW.{name}' for name in relevant)
            for event in ('INSERT', 'DELETE', 'UPDATE'):
                name = f'order_revision_{table}_{event.lower()}'
                if replace_triggers:
                    cursor.execute(f'DROP TRIGGER IF EXISTS {name}')
                operation = f'UPDATE OF {",".join(relevant)}' if event == 'UPDATE' else event
                condition = f' WHEN {changed}' if event == 'UPDATE' else ''
                cursor.execute(f'''CREATE TRIGGER IF NOT EXISTS {name}
                    AFTER {operation} ON {table}{condition} BEGIN
                    UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='order_revision'; END''')
        if replace_triggers:
            cursor.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('order_trigger_version','2')")

    def _order_revision(self, revision_key='order_revision'):
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (revision_key,)).fetchone()
        return int(row[0]) if row else 0

    def register_path_scope(self, relative_paths):
        """Publish immutable membership usable by helper DB connections.

        Each SQL query binds one identity, even beyond SQLite's variable limit.
        Retain membership for in-flight readers; scopes are derived index data.
        """
        names = sorted(set(str(path).replace('\\', '/') for path in relative_paths))
        identity = hashlib.sha256(json.dumps(names, ensure_ascii=True,
                                             separators=(',', ':')).encode()).hexdigest()
        if not self._ensure_connection():
            raise sqlite3.OperationalError('Scope database is unavailable')
        with self._db_lock:
            existing = self.conn.execute('SELECT count(*) FROM image_scopes WHERE scope_id=?',
                                         (identity,)).fetchone()[0]
            if existing == len(names):
                return identity  # Identical membership needs no writer ownership.
        with self._db_lock, self.conn:
            execute_insert_batches(self.conn.cursor(),
                'INSERT OR IGNORE INTO image_scopes(scope_id,file_name) VALUES(?,?)',
                ((identity, name) for name in names))
        return identity

    @staticmethod
    def _order_cache_revision_key(sort_field, filter_sql, bindings):
        # A seeded random order depends on paths and IDs. The built-in media
        # filter also depends on is_video. Other filters can depend on metadata.
        if sort_field == 'RANDOM()' and not bindings and filter_sql in ('', 'is_video = 0', 'is_video = 1'):
            return 'random_order_revision'
        return 'order_revision'

    def _order_cache_key(self, sort_field: str, sort_dir: str, filter_sql: str, bindings: tuple, **kwargs) -> tuple:
        """Stable cache key for the current ordered view."""
        random_seed = int(kwargs.get('random_seed', 0) or 0) if sort_field == 'RANDOM()' else 0
        revision_key = self._order_cache_revision_key(sort_field, filter_sql, bindings)
        return (
            RANDOM_ORDER_CACHE_VERSION if revision_key == 'random_order_revision' else ORDER_CACHE_VERSION,
            str(sort_field or ''),
            str(sort_dir or ''),
            str(filter_sql or ''),
            tuple(self._normalize_bindings(bindings)),
            random_seed,
            self._order_revision(revision_key),
        )

    @staticmethod
    def _serialize_order_cache_key(cache_key: tuple) -> str:
        """Serialize cache key for durable DB storage."""
        canonical = json.dumps(list(cache_key), separators=(',', ':'), ensure_ascii=True)
        return hashlib.sha256(canonical.encode('utf-8')).hexdigest()

    def _should_use_order_cache_for_page(self, page: int, page_size: int, sort_field: str) -> bool:
        """Use materialized rank cache for deep pages and random ordering."""
        try:
            page = max(0, int(page))
            page_size = max(1, int(page_size))
        except Exception:
            return False
        return str(sort_field) == 'RANDOM()' or (page * page_size) >= 50000

    def _should_use_order_cache_for_rank(self, start_rank: int, sort_field: str) -> bool:
        """Use materialized rank cache for deep rank-range queries and random ordering."""
        try:
            start_rank = max(0, int(start_rank))
        except Exception:
            return False
        return str(sort_field) == 'RANDOM()' or start_rank >= 50000

    def _ensure_order_cache(self, *, sort_field: str, sort_dir: str,
                            filter_sql: str = '', bindings: tuple = (), **kwargs) -> bool:
        """Keep compact revision-owned orders, without replacing another reader's view."""
        if not self._ensure_connection():
            return False
        try:
            with self._db_lock:
                sort_field, sort_dir, _, order = self._resolve_sort_order(sort_field, sort_dir, **kwargs)
                safe_bindings = self._normalize_bindings(bindings)
                # Reusing an accepted order is read-only. A background writer
                # must not make every cached page wait for write ownership.
                key = self._order_cache_key(sort_field,sort_dir,filter_sql,safe_bindings,**kwargs)
                text = self._serialize_order_cache_key(key)
                canonical = json.dumps(list(key),separators=(',', ':'),ensure_ascii=True)
                existing = self.conn.execute(
                    'SELECT canonical_key FROM ordered_views WHERE cache_key=?',(text,)).fetchone()
                if existing is not None and existing[0] == canonical:
                    self._order_cache_signature = key
                    return True
                # Acquire SQLite write ownership before reading the revision.
                # A concurrent metadata writer cannot race the rank-table build.
                with self.conn:
                    self.conn.execute("UPDATE meta SET value=value WHERE key='order_revision'")
                    migration = self.conn.execute("SELECT value FROM meta WHERE key='compact_order_cache'").fetchone()
                    if migration is None:
                        # Only derived ranks are discarded. Defer this one-time
                        # cleanup until a durable order is actually requested.
                        self.conn.execute('DELETE FROM ordered_image_cache')
                        self.conn.execute('DROP INDEX IF EXISTS idx_ordered_image_cache_image')
                        self.conn.execute("INSERT INTO meta(key,value) VALUES('compact_order_cache','1')")
                    key = self._order_cache_key(sort_field, sort_dir, filter_sql, safe_bindings, **kwargs)
                    text = self._serialize_order_cache_key(key)
                    canonical = json.dumps(list(key), separators=(',', ':'), ensure_ascii=True)
                    existing = self.conn.execute(
                        'SELECT id,canonical_key FROM ordered_views WHERE cache_key=?', (text,)).fetchone()
                    if existing is not None and existing[1] == canonical:
                        self._order_cache_signature = key
                        return True
                    if existing is not None:
                        self.conn.execute('DELETE FROM ordered_view_items WHERE view_id=?', (existing[0],))
                        self.conn.execute('DELETE FROM ordered_views WHERE id=?', (existing[0],))
                    started = time.perf_counter()
                    cursor = self.conn.execute(
                        'INSERT INTO ordered_views(cache_key,canonical_key,revision) VALUES(?,?,?)',
                        (text, canonical, key[-1]))
                    view_id = cursor.lastrowid
                    query = ('INSERT INTO ordered_view_items(view_id,rank,image_id) '
                             f'SELECT ?, ROW_NUMBER() OVER (ORDER BY {order})-1,id FROM images')
                    if filter_sql:
                        query += f' WHERE {filter_sql}'
                    self.conn.execute(query, (view_id,) + safe_bindings)
                    # Four most recent views bound storage. Evicted or revised
                    # readers fall back to their exact direct query, never an
                    # incorrect empty page. Empty views have a header too.
                    self.conn.execute('DELETE FROM ordered_view_items WHERE view_id IN '
                                      '(SELECT id FROM ordered_views ORDER BY id DESC LIMIT -1 OFFSET 4)')
                    self.conn.execute('DELETE FROM ordered_views WHERE id IN '
                                      '(SELECT id FROM ordered_views ORDER BY id DESC LIMIT -1 OFFSET 4)')
                    self._order_cache_signature = key
                    print(f'[DB] Rebuilt owned order in {(time.perf_counter()-started)*1000:.0f}ms')
                return True
        except sqlite3.Error as error:
            self._order_cache_signature = None
            print(f'Database order cache error: {error}')
            return False

    def get_rank_of_image(self, rel_path: str, sort_field: str = 'file_name', sort_dir: str = 'ASC',
                          filter_sql: str = '', bindings: tuple = (), **kwargs) -> int:
        """Return the rank in exactly the same NULL/tie order as get_page."""
        if not self._ensure_connection():
            return -1
        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                safe_bindings = self._normalize_bindings(bindings)
                sort_field, sort_dir, sort_expr, _ = self._resolve_sort_order(
                    sort_field, sort_dir, **kwargs)
                terms = self._sort_terms(sort_field, sort_dir, sort_expr)
                values_sql = ', '.join(expr for expr, _ in terms)
                suffix = f' AND ({filter_sql})' if filter_sql else ''
                candidates = list(dict.fromkeys((rel_path, rel_path.replace('\\', '/'),
                                                rel_path.replace('/', '\\'))))
                target = None
                for candidate in candidates:
                    cursor.execute(f'SELECT {values_sql} FROM images WHERE file_name = ?{suffix} LIMIT 1',
                                   (candidate,) + safe_bindings)
                    target = cursor.fetchone()
                    if target is not None:
                        break
                if target is None:
                    cursor.execute(f'SELECT {values_sql} FROM images WHERE lower(file_name) = lower(?){suffix} LIMIT 1',
                                   (rel_path,) + safe_bindings)
                    target = cursor.fetchone()
                if target is None:
                    return -1
                if sort_field == 'RANDOM()':
                    self._ensure_order_cache(sort_field=sort_field,sort_dir=sort_dir,
                                             filter_sql=filter_sql,bindings=safe_bindings,**kwargs)
                key = self._order_cache_key(sort_field,sort_dir,filter_sql,safe_bindings,**kwargs)
                canonical = json.dumps(list(key),separators=(',', ':'),ensure_ascii=True)
                cached = cursor.execute('''SELECT c.rank FROM ordered_views v
                    JOIN ordered_view_items c ON c.view_id=v.id
                    WHERE v.cache_key=? AND v.canonical_key=? AND c.image_id=?
                      AND v.revision=(SELECT CAST(value AS INTEGER) FROM meta WHERE key=?)''',
                    (self._serialize_order_cache_key(key), canonical, target[-1],
                     self._order_cache_revision_key(sort_field, filter_sql, safe_bindings))).fetchone()
                if cached is not None:
                    return int(cached[0])
                clauses, rank_bindings = [], []
                prefix, prefix_values = [], []
                for (expr, direction), value in zip(terms, target):
                    if value is None:
                        before = f'{expr} IS NOT NULL' if direction == 'DESC' else '0'
                        before_values = []
                    elif direction == 'ASC':
                        before = f'({expr} IS NULL OR {expr} < ?)'
                        before_values = [value]
                    else:
                        before = f'{expr} > ?'
                        before_values = [value]
                    clauses.append('(' + ' AND '.join(prefix + [before]) + ')')
                    rank_bindings.extend(prefix_values + before_values)
                    # IS compares equal values including NULL without inventing
                    # a sentinel that could conflict with real sort values.
                    prefix.append(f'{expr} IS ?')
                    prefix_values.append(value)
                where = '(' + ' OR '.join(clauses) + ')'
                if filter_sql:
                    where = f'({filter_sql}) AND {where}'
                cursor.execute(f'SELECT COUNT(*) FROM images WHERE {where}',
                               safe_bindings + tuple(rank_bindings))
                return int(cursor.fetchone()[0])
        except sqlite3.Error as error:
            print(f'Database rank query error: {error}')
            return -1

    def count_cached_thumbnails(self) -> int:
        """Get count of images with cached thumbnails."""
        return self.count(filter_sql='thumbnail_cached = 1')

    def get_page(self, page: int, page_size: int = 1000,
                 sort_field: str = 'mtime', sort_dir: str = 'DESC',
                 filter_sql: str = '', bindings: tuple = (), **kwargs) -> List[Dict[str, Any]]:
        """
        Get a page of images from the database.

        Args:
            page: Page number (0-indexed)
            page_size: Number of images per page
            sort_field: Column to sort by (mtime, file_name, aspect_ratio, rating)
            sort_dir: Sort direction (ASC or DESC)
            filter_sql: Optional WHERE clause (without WHERE keyword)
            bindings: Parameters for the filter_sql

        Returns:
            List of image dictionaries
        """
        if not self._ensure_connection():
            return []

        sort_field, sort_dir, _, order_clause = self._resolve_sort_order(
            sort_field, sort_dir, **kwargs
        )

        if not kwargs.pop('_direct_order', False) and self._should_use_order_cache_for_page(page, page_size, sort_field):
            if self._ensure_order_cache(
                sort_field=sort_field,
                sort_dir=sort_dir,
                filter_sql=filter_sql,
                bindings=bindings,
                **kwargs,
            ):
                try:
                    with self._db_lock:
                        cursor = self.conn.cursor()
                        start_rank = max(0, int(page) * int(page_size))
                        end_rank = start_rank + max(1, int(page_size))
                        cursor.execute(
                            '''
                            SELECT i.id, i.file_name, i.width, i.height, i.aspect_ratio, i.is_video,
                                   i.video_fps, i.video_duration, i.video_frame_count, i.mtime, i.rating,
                                   i.love, i.bomb, i.reaction_updated_at,
                                   i.review_rank, i.review_flags, i.review_updated_at,
                                   i.file_size, i.file_type, i.ctime
                            FROM ordered_view_items c
                            JOIN ordered_views v ON v.id = c.view_id
                            JOIN images i ON i.id = c.image_id
                            WHERE v.cache_key = ? AND v.revision = (SELECT CAST(value AS INTEGER) FROM meta WHERE key=?) AND c.rank >= ? AND c.rank < ?
                            ORDER BY c.rank
                            ''',
                            (self._serialize_order_cache_key(
                                self._order_cache_key(sort_field, sort_dir, filter_sql, bindings, **kwargs)
                             ), self._order_cache_revision_key(sort_field, filter_sql, bindings),
                             start_rank, end_rank),
                        )
                        rows = cursor.fetchall()
                        if not rows:
                            return self.get_page(page, page_size, sort_field, sort_dir,
                                                 filter_sql, bindings, _direct_order=True, **kwargs)
                        first = rows[0]
                        if isinstance(first, sqlite3.Row):
                            return [dict(row) for row in rows]
                        col_names = [desc[0] for desc in cursor.description] if cursor.description else []
                        if col_names:
                            return [dict(zip(col_names, row)) for row in rows]
                        return []
                except sqlite3.Error as e:
                    print(f'Database cached page query error: {e}')

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                offset = page * page_size

                query = f'''
                    SELECT id, file_name, width, height, aspect_ratio, is_video,
                           video_fps, video_duration, video_frame_count, mtime, rating,
                           love, bomb, reaction_updated_at,
                           review_rank, review_flags, review_updated_at,
                           file_size, file_type, ctime
                    FROM images
                '''
                if filter_sql:
                    query += f' WHERE {filter_sql} '
                    
                query += f' ORDER BY {order_clause} LIMIT ? OFFSET ?'

                safe_bindings = self._normalize_bindings(bindings)
                cursor.execute(query, safe_bindings + (page_size, offset))
                rows = cursor.fetchall()
                if not rows:
                    return []

                # sqlite3.Row normally supports dict(row), but under some reconnect/concurrency
                # conditions rows may be plain tuples. Handle both robustly.
                first = rows[0]
                if isinstance(first, sqlite3.Row):
                    return [dict(row) for row in rows]

                col_names = [desc[0] for desc in cursor.description] if cursor.description else []
                if col_names:
                    return [dict(zip(col_names, row)) for row in rows]
                return []

        except sqlite3.Error as e:
            print(f'Database query error: {e}')
            return []

    def get_ordered_image_ids(
        self,
        sort_field: str = 'mtime',
        sort_dir: str = 'DESC',
        filter_sql: str = '',
        bindings: tuple = (),
        **kwargs,
    ) -> List[int]:
        """Snapshot ordered IDs for a stable long-running batch operation."""
        if not self._ensure_connection():
            return []

        _, _, _, order_clause = self._resolve_sort_order(
            sort_field,
            sort_dir,
            **kwargs,
        )
        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                query = 'SELECT id FROM images'
                if filter_sql:
                    query += f' WHERE {filter_sql}'
                query += f' ORDER BY {order_clause}'
                cursor.execute(query, self._normalize_bindings(bindings))
                return [int(row[0]) for row in cursor.fetchall()]
        except sqlite3.Error as e:
            print(f'Database ordered-ID query error: {e}')
            return []

    def get_ordered_aspect_ratios(self, sort_field: str = 'mtime', sort_dir: str = 'DESC',
                                 filter_sql: str = '', bindings: tuple = (), **kwargs) -> List[float]:
        """
        Get ALL aspect ratios sorted and filtered.
        Used for global masonry layout calculation.
        """
        if not self._ensure_connection():
            return []

        sort_field, sort_dir, _, order_clause = self._resolve_sort_order(
            sort_field, sort_dir, **kwargs
        )

        try:
            with self._db_lock:
                cursor = self.conn.cursor()

                query = f'SELECT aspect_ratio FROM images'
                if filter_sql:
                    query += f' WHERE {filter_sql} '
                
                query += f' ORDER BY {order_clause}'

                safe_bindings = self._normalize_bindings(bindings)
                cursor.execute(query, safe_bindings)
                return [row[0] if row[0] is not None else 1.0 for row in cursor.fetchall()]

        except sqlite3.Error as e:
            print(f'Database query error: {e}')
            return []

    def get_limited_paths(self, load_options: LimitedLoadOptions | None) -> List[str]:
        """Return one ordered subset of relative paths for a limited folder view."""
        normalized = (
            load_options.normalized()
            if isinstance(load_options, LimitedLoadOptions)
            else None
        )
        if normalized is None or not self._ensure_connection():
            return []

        sort_field, sort_dir, _, order_clause = self._resolve_sort_order(
            normalized.db_sort_field,
            normalized.sort_dir,
        )
        limit_value = max(1, int(normalized.limit))

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.execute(
                    f'''
                    SELECT file_name
                    FROM images
                    ORDER BY {order_clause}
                    LIMIT ?
                    ''',
                    (limit_value,),
                )
                return [str(row[0]) for row in cursor.fetchall() if row and row[0]]
        except sqlite3.Error as e:
            print(f'Database limited-path query error: {e}')
            return []

    def get_image_by_id(self, image_id: int) -> Optional[Dict[str, Any]]:
        """Get a single image by ID."""
        if not self.enabled or not self.conn:
            return None

        try:
            cursor = self.conn.cursor()
            cursor.execute('''
                SELECT id, file_name, width, height, aspect_ratio, is_video,
                       video_fps, video_duration, video_frame_count, mtime, rating,
                       love, bomb, reaction_updated_at,
                       review_rank, review_flags, review_updated_at,
                       file_size, file_type, ctime
                FROM images WHERE id = ?
            ''', (image_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
        except sqlite3.Error as e:
            print(f'Database query error: {e}')
            return None

    def get_images_by_ids(self, image_ids: List[int]) -> List[Dict[str, Any]]:
        """Get multiple images by their IDs."""
        if not self.enabled or not self.conn or not image_ids:
            return []

        try:
            ordered_ids = [int(image_id) for image_id in image_ids]
            rows_by_id: dict[int, Dict[str, Any]] = {}
            with self._db_lock:
                cursor = self.conn.cursor()
                # Stay below SQLite's common 999-variable limit.
                batch_size = 500
                for i in range(0, len(ordered_ids), batch_size):
                    batch = ordered_ids[i:i + batch_size]
                    placeholders = ','.join('?' * len(batch))
                    cursor.execute(f'''
                        SELECT id, file_name, width, height, aspect_ratio, is_video,
                               video_fps, video_duration, video_frame_count, mtime, rating,
                               love, bomb, reaction_updated_at,
                               review_rank, review_flags, review_updated_at,
                               file_size, file_type, ctime
                        FROM images WHERE id IN ({placeholders})
                    ''', batch)
                    for row in cursor.fetchall():
                        item = dict(row)
                        rows_by_id[int(item['id'])] = item

            return [rows_by_id[image_id] for image_id in ordered_ids
                    if image_id in rows_by_id]
        except sqlite3.Error as e:
            print(f'Database query error: {e}')
            return []

    def get_image_ids_for_paths(self, file_names) -> Dict[str, int]:
        """Resolve many relative file names without one query per path."""
        normalized_paths = [str(file_name) for file_name in file_names if file_name]
        if not self.enabled or not self._ensure_connection() or not normalized_paths:
            return {}

        result: Dict[str, int] = {}
        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                batch_size = 500
                for offset in range(0, len(normalized_paths), batch_size):
                    batch = normalized_paths[offset:offset + batch_size]
                    placeholders = ','.join('?' * len(batch))
                    cursor.execute(
                        f'SELECT file_name, id FROM images '
                        f'WHERE file_name IN ({placeholders})',
                        tuple(batch),
                    )
                    for row in cursor.fetchall():
                        result[str(row[0])] = int(row[1])
            return result
        except sqlite3.Error as e:
            print(f'Database path-ID query error: {e}')
            return {}

    def get_all_paths(self, *, raise_errors=False) -> List[str]:
        """Get all cached file paths (for fast reboot without rescanning)."""
        if not self.enabled or not self.conn:
            if raise_errors:
                raise sqlite3.OperationalError("Folder index is unavailable")
            return []

        try:
            cursor = self.conn.cursor()
            cursor.execute('SELECT file_name FROM images')
            return [row[0] for row in cursor.fetchall()]
        except sqlite3.Error:
            if raise_errors:
                raise
            return []

    def get_meta_value(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """Get a value from DB meta table."""
        if not self._ensure_connection():
            return default
        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.execute('SELECT value FROM meta WHERE key = ?', (key,))
                row = cursor.fetchone()
                if row is None:
                    return default
                if isinstance(row, sqlite3.Row):
                    return row['value']
                return row[0] if row else default
        except sqlite3.Error:
            return default

    def set_meta_value(self, key: str, value: str):
        """Persist one value in DB meta table."""
        if not self._ensure_connection():
            return
        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.execute(
                    '''
                    INSERT INTO meta (key, value)
                    VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    ''',
                    (str(key), str(value)),
                )
                self.conn.commit()
        except sqlite3.Error:
            return

    def get_directory_signatures(self) -> Dict[str, float]:
        """Return stored directory mtimes keyed by relative directory path."""
        if not self._ensure_connection():
            return {}

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.execute('SELECT dir_path, mtime FROM directories')
                rows = cursor.fetchall()
                return {
                    str(row['dir_path'] if isinstance(row, sqlite3.Row) else row[0]).replace('\\', '/'): (
                        float(row['mtime']) if isinstance(row, sqlite3.Row) else float(row[1])
                    )
                    for row in rows
                }
        except sqlite3.Error:
            return {}

    @staticmethod
    def _write_directory_signatures(cursor, dir_mtimes):
        cursor.execute('DELETE FROM directories')
        now = time.time()
        cursor.executemany(
            'INSERT INTO directories (dir_path, mtime, scanned_at) VALUES (?, ?, ?)',
            [(str(path).replace('\\', '/'), float(mtime), now)
             for path, mtime in sorted(dir_mtimes.items())],
        )

    def replace_directory_signatures(self, dir_mtimes: Dict[str, float]):
        """Replace the persisted directory signature snapshot."""
        if not self._ensure_connection():
            return

        try:
            with self._db_lock, self.conn:
                self._write_directory_signatures(self.conn.cursor(), dir_mtimes)
        except sqlite3.Error as e:
            print(f'Database directory signature write error: {e}')

    # ========== Tag Management ==========

    def get_tags_for_image(self, image_id: int) -> List[str]:
        """Get all tags for a specific image."""
        if not self.enabled or not self._ensure_connection():
            return []

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                # Keep the original caption/tag sequence as inserted in DB.
                # Without explicit ordering SQLite may return rows via index order
                # (e.g. lexicographic tag order), which scrambles descriptive text.
                cursor.execute(
                    'SELECT tag FROM image_tags WHERE image_id = ? ORDER BY rowid ASC',
                    (image_id,),
                )
                return [row[0] for row in cursor.fetchall()]
        except sqlite3.Error as e:
            print(f'Database tag query error: {e}')
            return []

    def get_tags_for_images(self, image_ids: List[int]) -> Dict[int, List[str]]:
        """Get tags for multiple images in a single query."""
        if not self.enabled or not self._ensure_connection() or not image_ids:
            return {}

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                result: Dict[int, List[str]] = {img_id: [] for img_id in image_ids}
                
                # Batch queries to avoid SQLite limit (usually 999)
                batch_size = 50
                for i in range(0, len(image_ids), batch_size):
                    batch = image_ids[i:i + batch_size]
                    placeholders = ','.join('?' * len(batch))
                    cursor.execute(f'''
                        SELECT image_id, tag FROM image_tags
                        WHERE image_id IN ({placeholders})
                        ORDER BY image_id, rowid
                    ''', tuple(batch))

                    for row in cursor.fetchall():
                        if not row or len(row) < 2:
                            continue
                        if row[0] in result:
                            result[row[0]].append(row[1])
                
                return result
        except sqlite3.Error as e:
            print(f'Database tag query error: {e}')
            return {}

    def set_tags_for_image(self, image_id: int, tags: List[str]):
        """Replace all tags for an image."""
        if not self.enabled or not self.conn:
            return

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                # Delete existing tags
                cursor.execute('DELETE FROM image_tags WHERE image_id = ?', (image_id,))
                # Insert new tags (deduplicated to prevent UNIQUE constraint errors)
                if tags:
                    unique_tags = list(dict.fromkeys(tags))  # Preserve order, remove duplicates
                    execute_insert_batches(cursor,
                        'INSERT INTO image_tags (image_id, tag) VALUES (?, ?)',
                        [(image_id, tag) for tag in unique_tags]
                    )
            self.commit()
        except sqlite3.Error as e:
            print(f'Database tag write error: {e}')

    def add_tag_to_image(self, image_id: int, tag: str):
        """Add a single tag to an image."""
        if not self.enabled or not self.conn:
            return

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.execute(
                    'INSERT OR IGNORE INTO image_tags (image_id, tag) VALUES (?, ?)',
                    (image_id, tag)
                )
            self.commit()
        except sqlite3.Error as e:
            print(f'Database tag write error: {e}')

    def set_caption_attention_counts(
        self,
        image_id: int,
        needs_review_count: int,
        excluded_count: int,
    ):
        """Update searchable caption-classification summary counts."""
        if not self.enabled or not self.conn:
            return
        try:
            with self._db_lock:
                self.conn.execute(
                    '''UPDATE images
                       SET caption_needs_review_count = ?, caption_excluded_count = ?
                       WHERE id = ?''',
                    (
                        max(0, int(needs_review_count)),
                        max(0, int(excluded_count)),
                        int(image_id),
                    ),
                )
            self.commit()
        except sqlite3.Error as exc:
            print(f'Database caption-status update error: {exc}')

    def set_txt_sidecar_mtime(self, image_id: int, txt_sidecar_mtime: float | None):
        """Persist the observed .txt sidecar mtime for one image."""
        if not self.enabled or not self.conn:
            return

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.execute(
                    'UPDATE images SET txt_sidecar_mtime = ? WHERE id = ?',
                    (txt_sidecar_mtime, image_id)
                )
            self.commit()
        except sqlite3.Error as e:
            print(f'Database tag write error: {e}')

    def reconcile_tags_in_subtrees(
        self,
        directory_path: Path,
        subtree_roots: list[str],
        tag_separator: str,
        *,
        batch_size: int = 1000,
    ) -> int:
        """Reconcile DB tag rows against current .txt sidecars in changed subtrees."""
        if (not self.enabled or not self.conn or not directory_path
                or not subtree_roots):
            return 0

        normalized_roots = []
        for root in subtree_roots:
            root_text = str(root or '').replace("\\", "/").strip("/")
            if root_text not in normalized_roots:
                normalized_roots.append(root_text)

        select_sql = 'SELECT id, file_name, txt_sidecar_mtime FROM images'
        bindings: list[str] = []
        if '' not in normalized_roots:
            clauses = []
            for root in normalized_roots:
                native_root = str(Path(root))
                clauses.append('(file_name = ? OR file_name LIKE ?)')
                bindings.extend([native_root, str(Path(native_root) / '%')])
            select_sql += ' WHERE ' + ' OR '.join(clauses)
        select_sql += ' ORDER BY id'

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                cursor.execute(select_sql, tuple(bindings))
                rows = cursor.fetchall()
        except sqlite3.Error:
            return 0

        return self._reconcile_tag_rows(
            rows,
            directory_path,
            tag_separator,
            batch_size=batch_size,
        )

    def _reconcile_tag_rows(
        self,
        rows,
        directory_path: Path,
        tag_separator: str,
        *,
        batch_size: int = 1000,
    ) -> int:
        """Reconcile DB tag rows for a preselected set of image rows."""
        if not rows:
            return 0

        updated_images = 0
        for start in range(0, len(rows), max(1, int(batch_size))):
            batch = rows[start:start + max(1, int(batch_size))]
            image_ids = []
            rel_paths_by_id: dict[int, str] = {}
            stored_sidecar_mtimes: dict[int, float | None] = {}
            for row in batch:
                try:
                    image_id = int(row['id'] if isinstance(row, sqlite3.Row) else row[0])
                    rel_path = str(row['file_name'] if isinstance(row, sqlite3.Row) else row[1])
                    stored_txt_mtime = (
                        row['txt_sidecar_mtime'] if isinstance(row, sqlite3.Row) else row[2]
                    )
                except Exception:
                    continue
                image_ids.append(image_id)
                rel_paths_by_id[image_id] = rel_path
                stored_sidecar_mtimes[image_id] = (
                    float(stored_txt_mtime) if stored_txt_mtime is not None else None
                )

            if not image_ids:
                continue

            tags_map = self.get_tags_for_images(image_ids)
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    for image_id in image_ids:
                        rel_path = rel_paths_by_id.get(image_id)
                        if not rel_path:
                            continue

                        text_path = (directory_path / rel_path).with_suffix('.txt')
                        current_txt_mtime: float | None = None
                        sidecar_tags: list[str] = []
                        if text_path.exists():
                            try:
                                current_txt_mtime = float(text_path.stat().st_mtime)
                                caption = text_path.read_text(encoding='utf-8', errors='replace')
                            except OSError:
                                caption = ''
                                current_txt_mtime = None
                            if caption:
                                sidecar_tags = [t.strip() for t in caption.split(tag_separator) if t.strip()]

                        db_tags = [
                            tag for tag in (tags_map.get(image_id, []) or [])
                            if tag and tag != '__no_tags__'
                        ]
                        stored_txt_mtime = stored_sidecar_mtimes.get(image_id)
                        if ((current_txt_mtime is None and stored_txt_mtime is None and not db_tags)
                                or (current_txt_mtime is not None
                                    and stored_txt_mtime is not None
                                    and abs(current_txt_mtime - stored_txt_mtime) <= 0.001)):
                            continue

                        if sidecar_tags == db_tags:
                            cursor.execute(
                                'UPDATE images SET txt_sidecar_mtime = ? WHERE id = ?',
                                (current_txt_mtime, image_id)
                            )
                            continue

                        cursor.execute('DELETE FROM image_tags WHERE image_id = ?', (image_id,))
                        if sidecar_tags:
                            unique_tags = list(dict.fromkeys(sidecar_tags))
                            execute_insert_batches(cursor,
                                'INSERT INTO image_tags (image_id, tag) VALUES (?, ?)',
                                [(image_id, tag) for tag in unique_tags]
                            )
                        else:
                            cursor.execute(
                                'INSERT OR IGNORE INTO image_tags (image_id, tag) VALUES (?, ?)',
                                (image_id, '__no_tags__')
                            )
                        cursor.execute(
                            'UPDATE images SET txt_sidecar_mtime = ? WHERE id = ?',
                            (current_txt_mtime, image_id)
                        )
                        updated_images += 1
                    self.conn.commit()
            except sqlite3.Error:
                continue

        return updated_images

    def reconcile_tags_for_relative_paths(
        self,
        directory_path: Path,
        rel_paths: list[str],
        tag_separator: str,
        *,
        batch_size: int = 1000,
    ) -> int:
        """Reconcile DB tag rows against .txt sidecars for specific relative paths."""
        if not self.enabled or not self.conn or not directory_path or not rel_paths:
            return 0

        normalized_paths: list[str] = []
        for rel_path in rel_paths:
            path_text = str(rel_path or '').strip()
            if not path_text:
                continue
            if path_text not in normalized_paths:
                normalized_paths.append(path_text)
        if not normalized_paths:
            return 0

        rows = []
        query_batch = 500
        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                for start in range(0, len(normalized_paths), query_batch):
                    batch_paths = normalized_paths[start:start + query_batch]
                    placeholders = ','.join('?' for _ in batch_paths)
                    cursor.execute(
                        f'''
                        SELECT id, file_name, txt_sidecar_mtime
                        FROM images
                        WHERE file_name IN ({placeholders})
                        ORDER BY id
                        ''',
                        tuple(batch_paths),
                    )
                    rows.extend(cursor.fetchall())
        except sqlite3.Error:
            return 0

        return self._reconcile_tag_rows(
            rows,
            directory_path,
            tag_separator,
            batch_size=batch_size,
        )

    def reconcile_tags_incremental(
        self,
        directory_path: Path,
        tag_separator: str,
        *,
        batch_size: int = 2000,
        max_seconds: float = 1.5,
    ) -> tuple[int, int, bool]:
        """
        Reconcile one bounded batch of DB tag rows against sidecar mtimes.

        Returns:
            (updated_images, processed_rows, wrapped_to_start)
        """
        if not self.enabled or not self.conn or not directory_path:
            return 0, 0, False

        if batch_size <= 0:
            batch_size = 2000
        if max_seconds <= 0:
            max_seconds = 1.5

        try:
            last_id = int(self.get_meta_value(self.TAG_RECONCILE_LAST_ID_KEY, '0') or 0)
        except Exception:
            last_id = 0

        updated_total = 0
        processed_total = 0
        wrapped = False
        start_ts = time.monotonic()

        while (time.monotonic() - start_ts) < max_seconds:
            try:
                with self._db_lock:
                    cursor = self.conn.cursor()
                    cursor.execute(
                        '''
                        SELECT id, file_name, txt_sidecar_mtime
                        FROM images
                        WHERE id > ?
                        ORDER BY id
                        LIMIT ?
                        ''',
                        (int(last_id), int(batch_size)),
                    )
                    rows = cursor.fetchall()
            except sqlite3.Error:
                break

            if not rows:
                if last_id != 0:
                    self.set_meta_value(self.TAG_RECONCILE_LAST_ID_KEY, '0')
                    wrapped = True
                break

            updated_total += self._reconcile_tag_rows(
                rows,
                directory_path,
                tag_separator,
                batch_size=batch_size,
            )
            processed_total += len(rows)

            try:
                last_row = rows[-1]
                last_id = int(last_row['id'] if isinstance(last_row, sqlite3.Row) else last_row[0])
            except Exception:
                break

            if len(rows) < batch_size:
                self.set_meta_value(self.TAG_RECONCILE_LAST_ID_KEY, '0')
                wrapped = True
                break

            self.set_meta_value(self.TAG_RECONCILE_LAST_ID_KEY, str(int(last_id)))

        return updated_total, processed_total, wrapped

    @staticmethod
    def _delete_image_rows(cursor, rel_paths):
        removed = 0
        # Bound parameters for each statement, including index cleanup.
        batch_size = min(1000, cursor.connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER))
        for index in range(0, len(rel_paths), batch_size):
            paths = rel_paths[index:index + batch_size]
            placeholders = ','.join('?' for _ in paths)
            ids = [
                row[0] for row in cursor.execute(
                    f'SELECT id FROM images WHERE file_name IN ({placeholders})', paths
                )
            ]
            if not ids:
                continue
            id_ph = ','.join('?' for _ in ids)
            for table in ('image_tags', 'image_markings', 'image_ideogram_captions', 'image_ideogram_terms'):
                cursor.execute(f'DELETE FROM {table} WHERE image_id IN ({id_ph})', ids)
            cursor.execute(f'DELETE FROM images WHERE id IN ({id_ph})', ids)
            removed += cursor.rowcount
        return removed

    def remove_images_by_paths(self, rel_paths: list):
        """Remove images (and their tags) from the DB by relative path."""
        if not self.enabled or not self.conn or not rel_paths:
            return 0
        with self._db_lock:
            try:
                cursor = self.conn.cursor()
                removed = self._delete_image_rows(cursor, rel_paths)
                if removed:
                    cursor.execute('DELETE FROM ordered_image_cache')
                self.conn.commit()
                if removed:
                    self._order_cache_signature = None
                    print(f'[DB] Removed {removed} deleted images from index.')
                return removed
            except Exception as e:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                print(f'[DB] Error removing deleted images: {e}')
                return 0

    def remove_tag_from_image(self, image_id: int, tag: str):
        """Remove a single tag from an image."""
        if not self.enabled or not self.conn:
            return

        try:
            cursor = self.conn.cursor()
            cursor.execute(
                'DELETE FROM image_tags WHERE image_id = ? AND tag = ?',
                (image_id, tag)
            )
            self.commit()
        except sqlite3.Error as e:
            print(f'Database tag write error: {e}')

    def get_all_tags(self, *, raise_errors: bool = False) -> List[Dict[str, Any]]:
        """Get all unique tags with their usage counts."""
        if not self.enabled or not self.conn:
            if raise_errors:
                raise sqlite3.OperationalError('Tag database is unavailable')
            return []

        try:
            cursor = self.conn.cursor()
            cursor.execute('''
                SELECT tag, COUNT(*) as count
                FROM image_tags
                WHERE tag != '__no_tags__'
                GROUP BY tag
                ORDER BY count DESC
            ''')
            return [{'tag': row[0], 'count': row[1]} for row in cursor.fetchall()]
        except sqlite3.Error as e:
            if raise_errors:
                raise
            print(f'Database tag query error: {e}')
            return []

    def get_filtered_tags(
        self,
        filter_sql: str = '',
        bindings: tuple = (),
        *, raise_errors: bool = False,
    ) -> List[Dict[str, Any]]:
        """Get tag counts across every image matching the active DB filter."""
        if not self.enabled or not self.conn:
            if raise_errors:
                raise sqlite3.OperationalError('Tag database is unavailable')
            return []

        try:
            query = '''
                SELECT image_tags.tag, COUNT(*) AS count
                FROM image_tags
                JOIN images ON images.id = image_tags.image_id
                WHERE image_tags.tag != '__no_tags__'
            '''
            if filter_sql:
                query += f' AND ({filter_sql})'
            query += ' GROUP BY image_tags.tag ORDER BY count DESC'
            with self._db_lock:
                cursor = self.conn.cursor()
                state = self._filter_query_state
                previous_counts = getattr(state, 'token_counts', None)
                previous_bytes = getattr(state, 'token_bytes', 0)
                state.token_counts, state.token_bytes = OrderedDict(), 0
                try:
                    cursor.execute(query, tuple(bindings or ()))
                    rows = cursor.fetchall()
                finally:
                    state.token_counts = previous_counts
                    state.token_bytes = previous_bytes
            return [{'tag': row[0], 'count': row[1]} for row in rows]
        except sqlite3.Error as e:
            if raise_errors:
                raise
            print(f'Database filtered tag query error: {e}')
            return []

    def get_all_ideogram_terms(self) -> List[Dict[str, Any]]:
        """Get structured Ideogram caption terms with usage counts."""
        if not self.enabled or not self.conn:
            return []

        try:
            cursor = self.conn.cursor()
            cursor.execute('''
                SELECT kind, label, value, COUNT(DISTINCT image_id) as count
                FROM image_ideogram_terms
                WHERE value != ''
                GROUP BY kind, label, value
                ORDER BY count DESC, value COLLATE NOCASE ASC
            ''')
            return [
                {
                    'kind': row[0],
                    'label': row[1],
                    'value': row[2],
                    'count': row[3],
                }
                for row in cursor.fetchall()
            ]
        except sqlite3.Error as e:
            print(f'Database Ideogram term query error: {e}')
            return []

    # ... (get_images_with_tag skipped) ...

    def get_files_with_tag(self, tag: str) -> List[str]:
        """Get list of filenames that have a specific tag."""
        if not self.enabled or not self.conn:
             return []
        try:
             cursor = self.conn.cursor()
             cursor.execute('''
                 SELECT i.file_name 
                 FROM images i
                 JOIN image_tags it ON i.id = it.image_id
                 WHERE it.tag = ?
             ''', (tag,))
             return [row[0] for row in cursor.fetchall()]
        except sqlite3.Error as e:
             print(f'Database query error: {e}')
             return []

    def get_image_count(self) -> int:
        """Get total number of images in DB."""
        if not self.enabled or not self.conn:
             return 0
        try:
             cursor = self.conn.cursor()
             cursor.execute('SELECT COUNT(*) FROM images')
             return cursor.fetchone()[0]
        except sqlite3.Error as e:
             print(f'Database query error: {e}')
             return 0

    def get_placeholder_files_in_range(self, start_rank: int, end_rank: int,
                                       sort_field: str = 'file_name',
                                       sort_dir: str = 'ASC',
                                       filter_sql: str = '',
                                       bindings: tuple = (),
                                       **kwargs) -> List[str]:
        """Get unenriched file names within a rank range (page).

        Uses the same sort order as get_page so ranks correspond to pages.
        Returns file_name values that still need dimension or video metadata
        enrichment.
        """
        if not self.enabled or not self.conn:
            return []

        sort_field, sort_dir, _, order_clause = self._resolve_sort_order(
            sort_field, sort_dir, **kwargs
        )

        if self._should_use_order_cache_for_rank(start_rank, sort_field):
            if self._ensure_order_cache(
                sort_field=sort_field,
                sort_dir=sort_dir,
                filter_sql=filter_sql,
                bindings=bindings,
                **kwargs,
            ):
                try:
                    with self._db_lock:
                        cursor = self.conn.cursor()
                        safe_start = max(0, int(start_rank))
                        safe_end = max(safe_start, int(end_rank))
                        cursor.execute(
                            '''
                            WITH valid_view AS (
                                SELECT id FROM ordered_views
                                WHERE cache_key = ?
                                  AND revision = (SELECT CAST(value AS INTEGER) FROM meta WHERE key=?)
                            )
                            SELECT i.file_name, c.rank
                            FROM ordered_view_items c
                            JOIN images i ON i.id = c.image_id
                            WHERE c.view_id = (SELECT id FROM valid_view)
                              AND c.rank >= ?
                              AND c.rank < ?
                              AND (
                                  i.width IS NULL
                                  OR (i.is_video = 1 AND i.video_frame_count IS NULL)
                              )
                            UNION ALL SELECT NULL, -1 FROM valid_view
                            ORDER BY 2
                            ''',
                            (self._serialize_order_cache_key(
                                self._order_cache_key(sort_field, sort_dir, filter_sql, bindings, **kwargs)
                             ), self._order_cache_revision_key(sort_field, filter_sql, bindings),
                             safe_start, safe_end),
                        )
                        rows = cursor.fetchall()
                        if rows:
                            return [row[0] for row in rows if row[0] is not None]
                except sqlite3.Error as e:
                    print(f'Database cached placeholder range query error: {e}')

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                page_size = end_rank - start_rank

                inner_query = 'SELECT file_name, width, is_video, video_frame_count FROM images'
                if filter_sql:
                    inner_query += f' WHERE {filter_sql}'
                inner_query += f' ORDER BY {order_clause} LIMIT ? OFFSET ?'

                safe_bindings = self._normalize_bindings(bindings)
                query = (
                    f'SELECT file_name FROM ({inner_query}) sub '
                    'WHERE sub.width IS NULL OR (sub.is_video = 1 AND sub.video_frame_count IS NULL)'
                )
                cursor.execute(query, safe_bindings + (page_size, start_rank))
                return [row[0] for row in cursor.fetchall()]
        except sqlite3.Error as e:
            print(f'Database placeholder range query error: {e}')
            return []

    def get_placeholder_files(self, limit: int = 1000) -> List[str]:
        """
        Get list of files that have placeholder dimensions (need enrichment)
        OR videos missing frame metadata OR have no tags indexed.
        """
        if not self.enabled or not self.conn:
            return []

        try:
            cursor = self.conn.cursor()
            # Find files with missing dims OR no presence in image_tags table
            # Using LEFT JOIN is usually faster than NOT IN for this check
            cursor.execute('''
                SELECT DISTINCT file_name FROM images 
                LEFT JOIN image_tags ON images.id = image_tags.image_id
                WHERE images.width IS NULL 
                   OR (images.is_video = 1 AND images.video_frame_count IS NULL)
                   OR image_tags.image_id IS NULL
                LIMIT ?
            ''', (limit,))
            return [row[0] for row in cursor.fetchall()]
        except sqlite3.Error as e:
            print(f'Database query error: {e}')
            return []

    def get_images_with_tag(self, tag: str, page: int = 0, page_size: int = 1000) -> List[Dict[str, Any]]:
        """Get paginated images that have a specific tag."""
        if not self.enabled or not self.conn:
            return []

        try:
            cursor = self.conn.cursor()
            offset = page * page_size
            cursor.execute('''
                SELECT i.id, i.file_name, i.width, i.height, i.aspect_ratio, i.is_video,
                       i.video_fps, i.video_duration, i.video_frame_count, i.mtime, i.rating,
                       i.love, i.bomb
                FROM images i
                INNER JOIN image_tags t ON i.id = t.image_id
                WHERE t.tag = ?
                ORDER BY i.mtime DESC
                LIMIT ? OFFSET ?
            ''', (tag, page_size, offset))
            return [dict(row) for row in cursor.fetchall()]
        except sqlite3.Error as e:
            print(f'Database query error: {e}')
            return []

    # ========== Rating Management ==========

    def set_rating(self, image_id: int, rating: float, reaction_updated_at: float | None = None,
                   *, timestamp_if_missing: bool = True):
        """Set rating for an image."""
        if not self.enabled or not self.conn:
            return

        with self._db_lock:
            try:
                cursor = self.conn.cursor()
                if reaction_updated_at is None and timestamp_if_missing:
                    reaction_updated_at = time.time()
                cursor.execute(
                    'UPDATE images SET rating = ?, reaction_updated_at = ? WHERE id = ?',
                    (rating, normalize_sidecar_timestamp(reaction_updated_at), image_id),
                )
                self.conn.commit()
            except sqlite3.Error as e:
                print(f'Database rating write error: {e}')

    def set_reactions(self, image_id: int, love: bool, bomb: bool,
                      reaction_updated_at: float | None = None, *, timestamp_if_missing: bool = True):
        """Set DB-only love/bomb reaction flags for one image."""
        if not self.enabled or not self.conn:
            return

        with self._db_lock:
            try:
                cursor = self.conn.cursor()
                if reaction_updated_at is None and timestamp_if_missing:
                    reaction_updated_at = time.time()
                cursor.execute(
                    'UPDATE images SET love = ?, bomb = ?, reaction_updated_at = ? WHERE id = ?',
                    (int(bool(love)), int(bool(bomb)),
                     normalize_sidecar_timestamp(reaction_updated_at), image_id),
                )
                self.conn.commit()
            except sqlite3.Error as e:
                print(f'Database reaction write error: {e}')

    def set_review_state(
        self,
        image_id: int,
        review_rank: int,
        review_flags: int,
        review_updated_at: float | None = None,
    ):
        """Persist structured review state for one image."""
        if not self.enabled or not self.conn:
            return

        normalized_rank, normalized_flags = normalize_review_state(
            review_rank,
            review_flags,
        )
        normalized_review_updated_at = normalize_sidecar_timestamp(review_updated_at)

        with self._db_lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    '''
                    UPDATE images
                    SET review_rank = ?, review_flags = ?, review_updated_at = ?
                    WHERE id = ?
                    ''',
                    (
                        int(normalized_rank),
                        int(normalized_flags),
                        normalized_review_updated_at,
                        image_id,
                    ),
                )
                self.conn.commit()
            except sqlite3.Error as e:
                print(f'Database review write error: {e}')

    def clear_all_review_state(self, review_updated_at: float | None = None) -> int:
        """Clear structured review state for every cached image in the folder DB."""
        if not self.enabled or not self.conn:
            return 0

        normalized_review_updated_at = normalize_sidecar_timestamp(review_updated_at)

        with self._db_lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    '''
                    UPDATE images
                    SET review_rank = 0, review_flags = 0, review_updated_at = ?
                    WHERE COALESCE(review_rank, 0) != 0 OR COALESCE(review_flags, 0) != 0
                    ''',
                    (normalized_review_updated_at,),
                )
                affected = int(cursor.rowcount or 0)
                self.conn.commit()
                return affected
            except sqlite3.Error as e:
                print(f'Database review clear error: {e}')
                return 0

    def get_review_states_for_paths(self, rel_paths) -> dict[str, dict]:
        """Return structured review state keyed by relative media path."""
        paths = [str(path) for path in rel_paths if str(path)]
        if not self.enabled or not self.conn or not paths:
            return {}
        result = {}
        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                for offset in range(0, len(paths), 400):
                    batch = paths[offset:offset + 400]
                    placeholders = ','.join('?' for _ in batch)
                    cursor.execute(
                        f'''SELECT file_name, rating, love, bomb, reaction_updated_at,
                                   review_rank, review_flags, review_updated_at
                            FROM images WHERE file_name IN ({placeholders})''',
                        tuple(batch),
                    )
                    for (file_name, rating, love, bomb, reaction_updated_at,
                         rank, flags, updated_at) in cursor.fetchall():
                        result[str(file_name)] = {
                            'rating': float(rating or 0.0),
                            'love': bool(love),
                            'bomb': bool(bomb),
                            'reaction_updated_at': reaction_updated_at,
                            'review_rank': int(rank or 0),
                            'review_flags': int(flags or 0),
                            'review_updated_at': updated_at,
                        }
        except sqlite3.Error as exc:
            print(f'Database review snapshot error: {exc}')
        return result

    def mark_thumbnail_cached(self, file_name: str, cached: bool = True):
        """Mark thumbnail as cached/uncached for an image (thread-safe)."""
        if not self.enabled or not self.conn:
            return

        # Use lock to prevent concurrent access from multiple threads
        with self._db_lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('UPDATE images SET thumbnail_cached = ? WHERE file_name = ?',
                             (1 if cached else 0, file_name))
                affected = cursor.rowcount
                self.conn.commit()

                # Debug: warn if UPDATE matched no rows (first 5 misses only)
                if affected == 0 and not hasattr(self, '_warned_miss_count'):
                    self._warned_miss_count = 0
                if affected == 0 and self._warned_miss_count < 5:
                    print(f'[DB] UPDATE matched 0 rows for: {file_name}')
                    self._warned_miss_count += 1
                    if self._warned_miss_count == 5:
                        print('[DB] (suppressing further warnings...)')

            except sqlite3.Error as e:
                print(f'Database thumbnail cache flag write error: {e}')

    def update_image_dimensions(self, file_name: str, width: int, height: int):
        """Persist dimensions for an existing DB row without disturbing other metadata."""
        if not self.enabled:
            return

        if not file_name:
            return

        try:
            width = int(width)
            height = int(height)
        except Exception:
            return

        if width <= 0 or height <= 0:
            return

        normalized_file_name = str(file_name)
        try:
            candidate_path = Path(normalized_file_name)
            if candidate_path.is_absolute():
                normalized_file_name = str(candidate_path.relative_to(self._directory_path))
        except Exception:
            normalized_file_name = str(file_name)

        aspect_ratio = width / height if height > 0 else 1.0

        with self._db_lock:
            conn = self.conn
            if conn is None:
                return
            try:
                cursor = conn.cursor()
                cursor.execute(
                    '''
                    UPDATE images
                    SET width = ?, height = ?, aspect_ratio = ?
                    WHERE file_name = ?
                    ''',
                    (width, height, aspect_ratio, normalized_file_name),
                )
                conn.commit()
            except sqlite3.Error as e:
                print(f'Database image dimension write error: {e}')

    @staticmethod
    def update_indexed_media_path(cursor, normalized_old, normalized_new, mtime, ctime, file_size, file_type):
        """Update the media row and invalidate saved ranks in the caller's transaction."""
        cursor.execute(
            '''
            UPDATE images
            SET file_name = ?,
                mtime = COALESCE(?, mtime),
                ctime = COALESCE(?, ctime),
                file_size = COALESCE(?, file_size),
                file_type = COALESCE(?, file_type)
            WHERE file_name = ?
            ''',
            (
                normalized_new,
                mtime,
                ctime,
                file_size,
                file_type,
                normalized_old,
            ),
        )
        changed = bool(cursor.rowcount)
        if changed:
            cursor.execute('DELETE FROM ordered_image_cache')
        return changed

    def rename_image_path(
        self,
        old_file_name: str,
        new_file_name: str,
        *,
        directory_path: Path | None = None,
        replace_stale_destination: bool = False,
    ) -> bool:
        """Rename one indexed path, optionally replacing a stale target atomically."""
        if not self.enabled or not self.conn:
            return False
        if not old_file_name or not new_file_name or old_file_name == new_file_name:
            return False

        base_dir = directory_path or self._directory_path
        normalized_old = str(old_file_name)
        normalized_new = str(new_file_name)
        full_new_path = None
        try:
            old_candidate = Path(normalized_old)
            if old_candidate.is_absolute():
                normalized_old = str(old_candidate.relative_to(base_dir))
        except Exception:
            normalized_old = str(old_file_name)
        try:
            new_candidate = Path(normalized_new)
            if new_candidate.is_absolute():
                full_new_path = new_candidate
                normalized_new = str(new_candidate.relative_to(base_dir))
            else:
                full_new_path = base_dir / new_candidate
        except Exception:
            normalized_new = str(new_file_name)
            try:
                full_new_path = base_dir / normalized_new
            except Exception:
                full_new_path = None

        file_size = None
        mtime = None
        ctime = None
        file_type = None
        if full_new_path is not None:
            try:
                stat = full_new_path.stat()
                file_size = int(stat.st_size)
                mtime = float(stat.st_mtime)
                ctime = float(stat.st_ctime)
                file_type = str(full_new_path.suffix).lower().lstrip('.')
            except Exception:
                pass

        with self._db_lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute('SELECT id FROM images WHERE file_name = ?', (normalized_old,))
                row = cursor.fetchone()
                if not row:
                    return False
                source_id = int(row[0])

                if replace_stale_destination:
                    cursor.execute(
                        'SELECT id FROM images WHERE file_name = ?',
                        (normalized_new,),
                    )
                    destination_row = cursor.fetchone()
                    if destination_row and int(destination_row[0]) != source_id:
                        destination_id = int(destination_row[0])
                        for table in (
                            'image_tags',
                            'image_markings',
                            'image_ideogram_captions',
                            'image_ideogram_terms',
                        ):
                            cursor.execute(
                                f'DELETE FROM {table} WHERE image_id = ?',
                                (destination_id,),
                            )
                        cursor.execute(
                            'DELETE FROM images WHERE id = ?',
                            (destination_id,),
                        )

                changed = self.update_indexed_media_path(
                    cursor, normalized_old, normalized_new, mtime, ctime, file_size, file_type
                )
                self.conn.commit()
                if changed:
                    self._order_cache_signature = None
                return changed
            except sqlite3.IntegrityError:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                return False
            except sqlite3.Error as e:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                print(f'Database image rename error: {e}')
                return False

    def rename_path_prefix(
        self,
        old_path: Path | str,
        new_path: Path | str,
        *,
        directory_path: Path | None = None,
    ) -> bool:
        """Atomically rewrite indexed media paths below a moved directory."""
        if not self.enabled or not self.conn:
            return False
        base_dir = Path(directory_path or self._directory_path)
        try:
            old_rel = Path(old_path).relative_to(base_dir)
            new_rel = Path(new_path).relative_to(base_dir)
        except (TypeError, ValueError):
            return False
        old_parts = tuple(part.casefold() for part in old_rel.parts)
        with self._db_lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute("SELECT id, file_name FROM images")
                rows = cursor.fetchall()
                changes = []
                for image_id, file_name in rows:
                    candidate = Path(str(file_name))
                    parts = tuple(part.casefold() for part in candidate.parts)
                    if parts[:len(old_parts)] != old_parts:
                        continue
                    suffix = Path(*candidate.parts[len(old_rel.parts):])
                    changes.append((int(image_id), str(new_rel / suffix)))
                if not changes:
                    return True
                changed_ids = {image_id for image_id, _ in changes}
                destinations = {new_name.casefold() for _, new_name in changes}
                for image_id, file_name in rows:
                    if int(image_id) not in changed_ids and str(file_name).casefold() in destinations:
                        return False
                cursor.execute("BEGIN IMMEDIATE")
                for image_id, new_name in changes:
                    cursor.execute(
                        "UPDATE images SET file_name = ? WHERE id = ?",
                        (new_name, image_id),
                    )
                cursor.execute("DELETE FROM ordered_image_cache")
                self.conn.commit()
                self._order_cache_signature = None
                return True
            except sqlite3.Error as exc:
                try:
                    self.conn.rollback()
                except sqlite3.Error:
                    pass
                print(f"Database folder-path rename error: {exc}")
                return False

    def clone_curator_metadata(self, source_file_name: str, destination_file_name: str) -> bool:
        """Clone user-authored index metadata between two already indexed files."""
        if not self.enabled or not self.conn:
            return False
        with self._db_lock:
            try:
                cursor = self.conn.cursor()
                cursor.execute(
                    'SELECT id FROM images WHERE file_name = ?',
                    (str(source_file_name),),
                )
                source_row = cursor.fetchone()
                cursor.execute(
                    'SELECT id FROM images WHERE file_name = ?',
                    (str(destination_file_name),),
                )
                destination_row = cursor.fetchone()
                if not source_row or not destination_row:
                    return False
                source_id = int(source_row[0])
                destination_id = int(destination_row[0])

                cursor.execute(
                    '''
                    UPDATE images
                    SET rating = (SELECT rating FROM images WHERE id = ?),
                        love = (SELECT love FROM images WHERE id = ?),
                        bomb = (SELECT bomb FROM images WHERE id = ?),
                        reaction_updated_at = (
                            SELECT reaction_updated_at FROM images WHERE id = ?
                        ),
                        review_rank = (SELECT review_rank FROM images WHERE id = ?),
                        review_flags = (SELECT review_flags FROM images WHERE id = ?),
                        review_updated_at = (
                            SELECT review_updated_at FROM images WHERE id = ?
                        )
                    WHERE id = ?
                    ''',
                    (
                        source_id,
                        source_id,
                        source_id,
                        source_id,
                        source_id,
                        source_id,
                        source_id,
                        destination_id,
                    ),
                )

                for table in (
                    'image_tags',
                    'image_markings',
                    'image_ideogram_captions',
                    'image_ideogram_terms',
                ):
                    cursor.execute(
                        f'DELETE FROM {table} WHERE image_id = ?',
                        (destination_id,),
                    )
                cursor.execute(
                    '''
                    INSERT OR IGNORE INTO image_tags(image_id, tag)
                    SELECT ?, tag FROM image_tags
                    WHERE image_id = ?
                    ORDER BY rowid ASC
                    ''',
                    (destination_id, source_id),
                )
                cursor.execute(
                    '''
                    INSERT INTO image_markings(
                        image_id, label, type, confidence, x, y, width, height
                    )
                    SELECT ?, label, type, confidence, x, y, width, height
                    FROM image_markings WHERE image_id = ?
                    ''',
                    (destination_id, source_id),
                )
                cursor.execute(
                    '''
                    INSERT INTO image_ideogram_captions(
                        image_id, search_text, sidecar_mtime
                    )
                    SELECT ?, search_text, sidecar_mtime
                    FROM image_ideogram_captions WHERE image_id = ?
                    ''',
                    (destination_id, source_id),
                )
                cursor.execute(
                    '''
                    INSERT INTO image_ideogram_terms(
                        image_id, kind, label, value, element_index
                    )
                    SELECT ?, kind, label, value, element_index
                    FROM image_ideogram_terms WHERE image_id = ?
                    ''',
                    (destination_id, source_id),
                )
                cursor.execute('DELETE FROM ordered_image_cache')
                self.conn.commit()
                self._order_cache_signature = None
                return True
            except sqlite3.Error as e:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                print(f'Database metadata clone error: {e}')
                return False

    def invalidate_order_cache(self) -> None:
        """Invalidate materialized ranks after paths are added, removed, or renamed."""
        self._order_cache_signature = None
        if not self.enabled or not self.conn:
            return
        with self._db_lock:
            try:
                self.conn.execute(
                    "UPDATE meta SET value=CAST(value AS INTEGER)+1 "
                    "WHERE key IN ('order_revision', 'random_order_revision')"
                )
                self.conn.commit()
            except sqlite3.Error as e:
                print(f'Database order cache invalidation error: {e}')

    # ========== Image ID Lookup ==========

    def get_image_id(self, file_name: str) -> Optional[int]:
        """Get image ID by file name."""
        if not self.enabled or not self.conn:
            return None

        try:
            cursor = self.conn.cursor()
            cursor.execute('SELECT id FROM images WHERE file_name = ?', (file_name,))
            row = cursor.fetchone()
            return row[0] if row else None
        except sqlite3.Error as e:
            print(f'Database query error: {e}')
            return None

    # ========== Bulk Tag Operations ==========

    def count_tag_matches(self, pattern: str, use_regex: bool = False, whole_tag_only: bool = True) -> int:
        """Count tag matches across all images in database."""
        if not self.enabled or not self.conn:
            return 0

        try:
            cursor = self.conn.cursor()
            if whole_tag_only:
                if use_regex:
                    # Use custom REGEXP function (full match)
                    cursor.execute('SELECT COUNT(*) FROM image_tags WHERE tag REGEXP ?', (f'^{pattern}$',))
                else:
                    # Exact match
                    cursor.execute('SELECT COUNT(*) FROM image_tags WHERE tag = ?', (pattern,))
            else:
                if use_regex:
                    # Partial match with regex
                    cursor.execute('SELECT COUNT(*) FROM image_tags WHERE tag REGEXP ?', (pattern,))
                else:
                    # Match within tag (substring)
                    cursor.execute('SELECT COUNT(*) FROM image_tags WHERE tag LIKE ?', (f'%{pattern}%',))

            return cursor.fetchone()[0]
        except sqlite3.Error as e:
            print(f'Database tag count error: {e}')
            return 0

    def find_replace_tags(self, find_text: str, replace_text: str, use_regex: bool = False) -> int:
        """
        Find and replace text in all tags across the database.

        Returns number of affected images.
        """
        if not self.enabled or not self.conn:
            return 0

        try:
            cursor = self.conn.cursor()

            if use_regex:
                # Placeholder for complex regex logic I accidentally overwrote
                print("Warning: Regex find/replace logic currently disabled")
                return 0

            else:
                # Simple SQL replace
                cursor.execute(f'''
                    UPDATE image_tags 
                    SET tag = REPLACE(tag, ?, ?) 
                    WHERE tag LIKE ?
                ''', (find_text, replace_text, f'%{find_text}%'))
                count = cursor.rowcount
            
            self.conn.commit()
            return count

        except sqlite3.Error as e:
            print(f'Database find/replace error: {e}')
            return 0

    def get_files_matching_tag_text(self, text: str, use_regex: bool = False) -> List[str]:
        """Return distinct file names whose tags match the provided text."""
        if not self.enabled or not self._ensure_connection() or not text:
            return []

        try:
            with self._db_lock:
                cursor = self.conn.cursor()
                if use_regex:
                    cursor.execute(
                        '''
                        SELECT DISTINCT images.file_name
                        FROM images
                        JOIN image_tags ON image_tags.image_id = images.id
                        WHERE image_tags.tag REGEXP ?
                        ''',
                        (text,),
                    )
                else:
                    cursor.execute(
                        '''
                        SELECT DISTINCT images.file_name
                        FROM images
                        JOIN image_tags ON image_tags.image_id = images.id
                        WHERE image_tags.tag LIKE ?
                        ''',
                        (f'%{text}%',),
                    )
                return [str(row[0]) for row in cursor.fetchall()]
        except sqlite3.Error as e:
            print(f'Database tag match query error: {e}')
            return []



    def get_all_image_ids(self, filter_sql: str = '', bindings: tuple = ()) -> List[int]:
        """Get all image IDs, optionally filtered."""
        if not self.enabled or not self.conn:
            return []

        try:
            cursor = self.conn.cursor()
            query = 'SELECT id FROM images'
            if filter_sql:
                query += f' WHERE {filter_sql}'
            cursor.execute(query, bindings)
            return [row[0] for row in cursor.fetchall()]
        except sqlite3.Error as e:
            print(f'Database query error: {e}')
            return []

    def backfill_missing_metadata(self, directory_path: Path):
        """
        Backfill missing metadata (size, type, ctime) for existing records.
        Safe to call repeatedly - only selects rows with NULL fields.
        """
        if not self.enabled or not self.conn:
            return

        try:
            cursor = self.conn.cursor()
            # Find ID and name for rows missing any new metadata
            cursor.execute('''
                SELECT id, file_name FROM images 
                WHERE file_size IS NULL OR file_type IS NULL OR ctime IS NULL
            ''')
            rows = cursor.fetchall()
            
            if not rows:
                return
                
            print(f"[DB] Backfilling metadata for {len(rows)} images...")
            updates = []
            
            for i_row, row in enumerate(rows):
                img_id = row[0]
                file_name = row[1]
                full_path = directory_path / file_name

                # Yield GIL every 10 files so the main thread's event loop stays
                # responsive. Without this, 1000+ stat() calls hold the GIL for
                # 1-2 seconds, freezing scroll input.
                if i_row > 0 and i_row % 10 == 0:
                    time.sleep(0.002)

                try:
                    stat = full_path.stat()
                    size = stat.st_size
                    ctime = stat.st_ctime
                    # Standardize extension logic
                    suffix = full_path.suffix.lower()
                    ftype = suffix.lstrip('.') if suffix else ''

                    updates.append((size, ftype, ctime, img_id))
                except (OSError, FileNotFoundError):
                    # File might have been deleted, skip or mark?
                    # For now just skip, it will be cleaned up on next full scan
                    continue
            
            
            batch_size = 50
            for i in range(0, len(updates), batch_size):
                batch = updates[i:i + batch_size]
                try:
                    cursor.executemany('''
                        UPDATE images 
                        SET file_size = ?, file_type = ?, ctime = ?
                        WHERE id = ?
                    ''', batch)
                    self.conn.commit()
                    # print(f"[DB] Backfill batch {i//batch_size + 1} done")
                    time.sleep(0.01) # Yield slightly
                except sqlite3.Error as e:
                    print(f"Backfill batch error: {e}")
            
            print(f"[DB] Backfill complete: Updated {len(updates)} records")
                
        except sqlite3.Error as e:
            print(f"Database backfill error: {e}")
