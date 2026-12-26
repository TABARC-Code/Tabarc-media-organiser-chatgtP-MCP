"""SQLite catalogue. Media itself is never written by this module."""

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

KINDS = {
    "film": {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".wmv", ".webm", ".ts"},
    "ebook": {".epub", ".mobi", ".azw", ".azw3", ".pdf", ".djvu", ".fb2"},
    "audiobook": {".m4b", ".aa", ".aax"},
    "music": {".flac", ".mp3", ".m4a", ".ogg", ".opus", ".wav", ".aiff"},
    "comic": {".cbz", ".cbr", ".cb7"},
    "photo": {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".heic", ".dng", ".cr2", ".nef", ".arw"},
    "sidecar": {".nfo", ".opf", ".srt", ".ass", ".vtt", ".xmp", ".xml"},
}
VALID_MEDIA = frozenset({"films", "television", "anime", "ebooks", "audiobooks", "music", "comics", "photographs", "home-videos", "other"})
VALID_APPS = frozenset({"plex", "jellyfin", "emby", "calibre", "audiobookshelf", "kavita", "komga", "navidrome", "folders"})
SCAN_PROFILES = frozenset({"quiet", "balanced", "fast"})

def classify(name: str) -> str:
    suffix = Path(name).suffix.lower()
    for kind, extensions in KINDS.items():
        if suffix in extensions:
            return kind
    return "other"

def utc_now() -> float:
    return time.time()

class Catalogue:
    def __init__(self, directory: Path):
        self.directory = Path(directory).expanduser().resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db_path = self.directory / "catalogue.sqlite3"
        self.write_lock = threading.RLock()
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS libraries (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    root TEXT UNIQUE NOT NULL, media_types TEXT NOT NULL,
                    applications TEXT NOT NULL,
                    scan_profile TEXT NOT NULL DEFAULT 'balanced',
                    added_at REAL NOT NULL,
                    last_scan_at REAL,
                    root_device INTEGER,
                    root_inode INTEGER,
                    hold_prune INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS files (
                    id INTEGER PRIMARY KEY, library_id INTEGER NOT NULL
                      REFERENCES libraries(id) ON DELETE CASCADE,
                    relative_path TEXT NOT NULL, kind TEXT NOT NULL,
                    size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
                    observed_at REAL NOT NULL,
                    UNIQUE(library_id, relative_path)
                );
                CREATE INDEX IF NOT EXISTS files_library ON files(library_id);
                CREATE TABLE IF NOT EXISTS root_events (
                    id INTEGER PRIMARY KEY,
                    library_id INTEGER NOT NULL REFERENCES libraries(id),
                    previous_device INTEGER,
                    previous_inode INTEGER,
                    new_device INTEGER NOT NULL,
                    new_inode INTEGER NOT NULL,
                    confirmed_at REAL NOT NULL,
                    reason TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS root_events_library ON root_events(library_id);
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY, library_id INTEGER NOT NULL,
                    state TEXT NOT NULL, seen INTEGER NOT NULL DEFAULT 0,
                    changed INTEGER NOT NULL DEFAULT 0,
                    errors INTEGER NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
            """)
            if "scan_profile" not in {
                row["name"] for row in db.execute("PRAGMA table_info(libraries)")
            }:
                db.execute("ALTER TABLE libraries ADD COLUMN scan_profile TEXT NOT NULL DEFAULT 'balanced'")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(libraries)")}
            for column in ("root_device", "root_inode"):
                if column not in columns:
                    db.execute(f"ALTER TABLE libraries ADD COLUMN {column} INTEGER")
            if "hold_prune" not in columns:
                db.execute("ALTER TABLE libraries ADD COLUMN hold_prune INTEGER NOT NULL DEFAULT 0")
            # Legacy roots haven't been checked against a stored identity yet.
            # Their first full scan can establish one without pruning old rows.
            # A process can disappear mid-scan. The next start can resume safely
            # by rescanning; untouched files remain in the catalogue.
            db.execute("UPDATE jobs SET state='paused', message='Interrupted on restart' WHERE state='running'")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=15)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=15000")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _dict(row):
        if row is None:
            return None
        return dict(row)

    def libraries(self):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM libraries ORDER BY id").fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["media_types"] = json.loads(item["media_types"])
            item["applications"] = json.loads(item["applications"])
            result.append(item)
        return result

    def library(self, library_id: int):
        return next((lib for lib in self.libraries() if lib["id"] == library_id), None)

    def add_library(self, name: str, root: Path, media_types: list[str],
                    applications: list[str], scan_profile: str = "balanced"):
        root = root.expanduser()
        if not root.is_absolute() or root.is_symlink() or not root.is_dir():
            raise ValueError("Choose an existing, absolute directory (not a symbolic link).")
        root = root.resolve(strict=True)
        root_stat = root.stat()
        if not root.is_dir():
            raise ValueError("The media root must be a directory.")
        if self.directory == root or self.directory.is_relative_to(root) or root.is_relative_to(self.directory):
            raise ValueError("The catalogue directory cannot be inside the media root, or vice versa.")
        if not name.strip() or len(name) > 100:
            raise ValueError("Enter a library name of 1–100 characters.")
        if not media_types or not set(media_types).issubset(VALID_MEDIA):
            raise ValueError("Select at least one recognised media type.")
        if not set(applications).issubset(VALID_APPS):
            raise ValueError("Unknown media application.")
        if scan_profile not in SCAN_PROFILES:
            raise ValueError("Unknown resource profile.")
        for item in self.libraries():
            existing = Path(item["root"])
            if root.is_relative_to(existing) or existing.is_relative_to(root):
                raise ValueError("Overlapping library folders cannot be indexed separately.")
        try:
            with self.write_lock, self.connect() as db:
                cursor = db.execute(
                    """INSERT INTO libraries(name,root,media_types,applications,scan_profile,
                       added_at,root_device,root_inode) VALUES(?,?,?,?,?,?,?,?)""",
                    (name.strip(), str(root), json.dumps(sorted(set(media_types))),
                     json.dumps(sorted(set(applications))), scan_profile, utc_now(),
                     root_stat.st_dev, root_stat.st_ino)
                )
                return cursor.lastrowid
        except sqlite3.IntegrityError as exc:
            raise ValueError("This folder is already registered.") from exc

    def jobs(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 40")]

    def job(self, job_id: int):
        with self.connect() as db:
            return self._dict(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    def new_job(self, library_id: int):
        with self.write_lock, self.connect() as db:
            cursor = db.execute(
                "INSERT INTO jobs(library_id,state,created_at,updated_at) VALUES(?,'running',?,?)",
                (library_id, utc_now(), utc_now())
            )
            return cursor.lastrowid

    def update_job(self, job_id: int, state: str | None = None,
                   seen: int | None = None, changed: int | None = None,
                   errors: int | None = None, message: str | None = None):
        fields, args = ["updated_at=?"], [utc_now()]
        for key, val in (("state", state), ("seen", seen), ("changed", changed),
                         ("errors", errors), ("message", message)):
            if val is not None:
                fields.append(f"{key}=?")
                args.append(val)
        with self.write_lock, self.connect() as db:
            db.execute(f"UPDATE jobs SET {', '.join(fields)} WHERE id=?",
                       (*args, job_id))

    def upsert_batch(self, library_id: int, files: list[tuple[str, str, int, int, float]]) -> int:
        if not files:
            return 0
        with self.write_lock, self.connect() as db:
            # Compare just this batch before updating timestamps. The UI needs
            # to know what genuinely changed, not how often it was rescanned.
            markers = ",".join("?" for _ in files)
            previous = {
                row["relative_path"]: (row["kind"], row["size"], row["mtime_ns"])
                for row in db.execute(
                    f"""SELECT relative_path,kind,size,mtime_ns FROM files
                         WHERE library_id=? AND relative_path IN ({markers})""",
                    (library_id, *(entry[0] for entry in files))
                )
            }
            changed = sum(
                previous.get(path) != (kind, size, mtime_ns)
                for path, kind, size, mtime_ns, _ in files
            )
            db.executemany(
                """INSERT INTO files(library_id,relative_path,kind,size,mtime_ns,observed_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(library_id,relative_path)
                   DO UPDATE SET kind=excluded.kind,size=excluded.size,
                      mtime_ns=excluded.mtime_ns,observed_at=excluded.observed_at""",
                [(library_id, *f) for f in files]
            )
        return changed

    @contextmanager
    def scan_buffer(self):
        # A connection owns its temporary table. Closing it discards an
        # interrupted run, even when the same job is resumed after a restart.
        with self.connect() as db:
            db.execute("""CREATE TEMP TABLE observed (
                relative_path TEXT PRIMARY KEY, kind TEXT NOT NULL,
                size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
                observed_at REAL NOT NULL
            ) WITHOUT ROWID""")
            yield db

    @staticmethod
    def stage_batch(db, files):
        with db:
            db.executemany("INSERT INTO temp.observed VALUES(?,?,?,?,?)", files)

    def finalise_scan(self, db, library_id: int, job_id: int,
                      root_device: int, root_inode: int):
        # Commit the inventory, pruning hold and job result together. The
        # temporary table records membership independently of the wall clock.
        with self.write_lock, db:
            db.execute("BEGIN IMMEDIATE")
            stored = db.execute(
                "SELECT root_device,root_inode,hold_prune FROM libraries WHERE id=?", (library_id,)
            ).fetchone()
            if stored is None:
                raise ValueError("Library no longer exists.")
            recorded = (stored["root_device"], stored["root_inode"])
            if recorded != (None, None) and recorded != (root_device, root_inode):
                raise ValueError("Library root changed since registration. Catalogue left untouched.")
            if not stored["hold_prune"] and recorded != (None, None):
                db.execute("""DELETE FROM files WHERE library_id=? AND NOT EXISTS (
                    SELECT 1 FROM temp.observed o WHERE o.relative_path=files.relative_path
                )""", (library_id,))
            seen = db.execute("SELECT count(*) FROM temp.observed").fetchone()[0]
            changed = db.execute("""
                SELECT count(*) FROM temp.observed o
                LEFT JOIN files f ON f.library_id=? AND f.relative_path=o.relative_path
                WHERE f.id IS NULL OR (f.kind,f.size,f.mtime_ns) != (o.kind,o.size,o.mtime_ns)
            """, (library_id,)).fetchone()[0]
            db.execute("""
                INSERT INTO files(library_id,relative_path,kind,size,mtime_ns,observed_at)
                SELECT ?,relative_path,kind,size,mtime_ns,observed_at FROM temp.observed WHERE 1
                ON CONFLICT(library_id,relative_path) DO UPDATE SET
                    kind=excluded.kind,size=excluded.size,mtime_ns=excluded.mtime_ns,
                    observed_at=excluded.observed_at
            """, (library_id,))
            now = utc_now()
            db.execute(
                """UPDATE libraries SET last_scan_at=?,root_device=?,root_inode=?,
                   hold_prune=0 WHERE id=?""",
                (now, root_device, root_inode, library_id)
            )
            result = db.execute(
                """UPDATE jobs SET state='completed',seen=?,changed=?,errors=0,
                   message='',updated_at=? WHERE id=? AND library_id=? AND state='running'""",
                (seen, changed, now, job_id, library_id)
            )
            if result.rowcount != 1:
                raise ValueError("Scan job is no longer active.")

    def root_review(self, library_id: int):
        """Inspect the configured directory without changing media or catalogue state."""
        library = self.library(library_id)
        if library is None:
            raise ValueError("Library does not exist.")
        root = Path(library["root"])
        recorded = (library["root_device"], library["root_inode"])
        current = None
        problem = None
        try:
            # A redirected path must never be accepted as the old mount.
            if root.is_symlink() or root.resolve(strict=True) != root or not root.is_dir():
                raise ValueError("The configured path is missing or redirected.")
            stat = root.stat()
            current = (stat.st_dev, stat.st_ino)
        except (OSError, ValueError, RuntimeError) as exc:
            problem = str(exc)
        status = (
            "unavailable" if current is None else
            "unverified" if recorded == (None, None) else
            "unchanged" if recorded == current else "changed"
        )
        with self.connect() as db:
            total = db.execute(
                "SELECT COUNT(*) FROM files WHERE library_id=?", (library_id,)
            ).fetchone()[0]
            sample = [dict(row) for row in db.execute(
                """SELECT relative_path,size FROM files
                   WHERE library_id=? ORDER BY relative_path LIMIT 8""",
                (library_id,)
            )]
            history = [dict(row) for row in db.execute(
                """SELECT previous_device,previous_inode,new_device,new_inode,
                          confirmed_at,reason FROM root_events
                   WHERE library_id=? ORDER BY id DESC LIMIT 5""",
                (library_id,)
            )]
        # Keep this inspection small. It is a hint for the person reviewing
        # a remount, not an automatic proof that two directories are identical.
        if current is not None:
            for item in sample:
                candidate = root / item["relative_path"]
                try:
                    if candidate.is_symlink() or not candidate.resolve(
                        strict=True
                    ).is_relative_to(root):
                        raise ValueError("Path is redirected.")
                    info = candidate.stat()
                    item["current"] = (
                        "same_size" if info.st_size == item["size"]
                        else "different_size"
                    )
                except (OSError, ValueError, RuntimeError):
                    item["current"] = "missing"
        return {
            "library_id": library_id, "library": library["name"],
            "root": library["root"], "status": status,
            "recorded": {"device": recorded[0], "inode": recorded[1]},
            "current": None if current is None else {
                "device": current[0], "inode": current[1]
            },
            "indexed_files": total, "sample": sample,
            "hold_prune": bool(library["hold_prune"]), "history": history,
            "problem": problem,
        }

    def reauthorise_root(
        self, library_id: int, previous_device: int, previous_inode: int,
        new_device: int, new_inode: int, confirmation: str
    ):
        """Approve an explicitly inspected root; retain old catalogue records."""
        if confirmation != "REAUTHORISE":
            raise ValueError("Type REAUTHORISE to confirm this root change.")
        with self.write_lock, self.connect() as db:
            row = db.execute(
                """SELECT root,root_device,root_inode FROM libraries
                   WHERE id=?""", (library_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Library does not exist.")
            previous = (row["root_device"], row["root_inode"])
            proposed = (new_device, new_inode)
            if previous != (previous_device, previous_inode):
                raise ValueError("The registered root changed during review. Start again.")
            if previous == proposed:
                raise ValueError("This directory is already authorised.")
            root = Path(row["root"])
            try:
                if root.is_symlink() or root.resolve(strict=True) != root or not root.is_dir():
                    raise ValueError("The proposed root is unavailable or redirected.")
                stat = root.stat()
            except OSError as exc:
                raise ValueError("The proposed root is unavailable.") from exc
            if (stat.st_dev, stat.st_ino) != proposed:
                raise ValueError("The directory changed during confirmation. Review it again.")
            db.execute(
                """UPDATE libraries SET root_device=?,root_inode=?,
                   hold_prune=1 WHERE id=?""",
                (new_device, new_inode, library_id)
            )
            db.execute(
                """INSERT INTO root_events(
                   library_id,previous_device,previous_inode,new_device,new_inode,
                   confirmed_at,reason
                ) VALUES(?,?,?,?,?,?,?)""",
                (library_id, previous_device, previous_inode, new_device, new_inode,
                 utc_now(), "Explicit confirmation; retain index on first completed scan")
            )
        return self.root_review(library_id)

    def files(self, library_id: int, limit: int = 100, search: str = "", offset: int = 0):
        with self.connect() as db:
            if search:
                escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                rows = db.execute(
                    """SELECT relative_path,kind,size,mtime_ns FROM files
                       WHERE library_id=? AND relative_path LIKE ? ESCAPE '\\'
                       ORDER BY relative_path LIMIT ? OFFSET ?""",
                    (library_id, f"%{escaped}%", limit, offset)
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT relative_path,kind,size,mtime_ns FROM files WHERE library_id=? ORDER BY relative_path LIMIT ? OFFSET ?",
                    (library_id, limit, offset)
                ).fetchall()
        return [dict(row) for row in rows]

    def status(self):
        with self.connect() as db:
            libraries = db.execute("SELECT COUNT(*) FROM libraries").fetchone()[0]
            files = db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            kinds = {r["kind"]: r["n"] for r in db.execute(
                "SELECT kind, COUNT(*) AS n FROM files GROUP BY kind ORDER BY kind")}
        return {"libraries": libraries, "files": files, "by_kind": kinds,
                "mode": "read-only", "version": "0.1.0-alpha"}
