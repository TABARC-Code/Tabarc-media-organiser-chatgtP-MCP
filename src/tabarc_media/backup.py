"""Create consistent, private SQLite catalogue snapshots while the service is offline."""

import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from .instance_lock import CatalogueLock


def _check_destination(source: sqlite3.Connection, output: Path) -> None:
    # A directory can move without changing its identity. Also check the
    # configured path in case a replacement now occupies the original name.
    ancestors = set()
    for directory in output.parents:
        info = directory.stat()
        ancestors.add((info.st_dev, info.st_ino))
    columns = {row[1] for row in source.execute("PRAGMA table_info(libraries)")}
    identity = {"root_device", "root_inode"} <= columns
    fields = "root,root_device,root_inode" if identity else "root,NULL,NULL"
    for name, device, inode in source.execute(f"SELECT {fields} FROM libraries"):
        root = Path(name)
        if (output.is_relative_to(root) or (device, inode) in ancestors
                or output.is_relative_to(root.resolve(strict=False))):
            raise ValueError("A catalogue backup cannot be saved inside a media root.")


def backup_catalogue(data_dir: Path, destination: Path) -> Path:
    """Backup a catalogue without touching media or replacing existing files."""
    state = Path(data_dir).expanduser().resolve()
    database = state / "catalogue.sqlite3"
    if not database.is_file():
        raise ValueError("There is no existing catalogue in this state directory.")

    requested = Path(destination).expanduser()
    if not requested.is_absolute():
        raise ValueError("Choose an absolute path for the backup.")
    parent = requested.parent.resolve(strict=True)
    if not parent.is_dir():
        raise ValueError("The backup parent is not a directory.")
    output = parent / requested.name
    if parent == state and output.name in {
        database.name + "-wal", database.name + "-shm", database.name + "-journal",
        ".catalogue.lock",
    }:
        raise ValueError("This path is reserved for the live catalogue.")
    if output.exists() or output.is_symlink():
        raise FileExistsError("A backup already exists at that path.")

    lock = CatalogueLock(state)
    temporary = None
    try:
        # Open the catalogue read-only, and inspect its registered media roots.
        # Backups contain full paths and private collection information, so
        # they must never be saved inside a scanned library by accident.
        source_uri = "file:" + quote(str(database), safe="/") + "?mode=ro"
        with closing(sqlite3.connect(source_uri, uri=True)) as source:
            _check_destination(source, output)

            with tempfile.NamedTemporaryFile(
                mode="wb", prefix=".tabarc-backup-", suffix=".sqlite3",
                dir=parent, delete=False
            ) as staging:
                temporary = Path(staging.name)
            try:
                os.chmod(temporary, 0o600)
                with closing(sqlite3.connect(temporary)) as snapshot:
                    source.backup(snapshot, pages=64, sleep=0.03)
                    integrity = snapshot.execute("PRAGMA integrity_check").fetchone()[0]
                    if integrity != "ok":
                        raise RuntimeError("Catalogue backup failed its integrity check.")
                # Hard-link publication is atomic and refuses to overwrite an
                # existing destination, including one created during the copy.
                with temporary.open("rb") as saved:
                    os.fsync(saved.fileno())
                _check_destination(source, output)
                os.link(temporary, output)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        return output
    finally:
        lock.close()
