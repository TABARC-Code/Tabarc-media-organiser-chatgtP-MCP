# Running the read-only prototype

**Status:** v0.1 alpha. This is a local inventory prototype, not a production organiser. It doesn't fetch media database matches, generate NFOs, rename files or apply proposed changes.

## Requirements

Python 3.11 or later. The initial supported environment is Linux; other platforms may work but have not been validated. A browser is needed for the local dashboard.

## Install

```bash
git clone https://github.com/TABARC-Code/Tabarc-media-organiser-chatgtP-MCP.git
cd Tabarc-media-organiser-chatgtP-MCP
git switch development/read-only-foundation
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]'
python -m tabarc_media
```

Visit **http://127.0.0.1:8787** on the same machine. The service deliberately binds to localhost, not every network interface.

Run the automated checks with `python -m pytest -q`.

### Other options

```bash
tabarc-media --port 8788 --data-dir /path/to/empty/local/state-folder
```

The default catalogue path is `~/.local/share/tabarc-media-organiser/catalogue.sqlite3`. Set `TABARC_DATA_DIR` to change this without passing `--data-dir`. Keep it on reliable **local storage**, outside all media roots. SQLite files, job history and write-ahead logs will be created there.

## Current operating safeguards

The service accepts localhost hostnames only, and the Linux alpha takes an exclusive catalogue lock so a second server cannot start against the same state directory. Library roots have recorded device/inode identities. A replaced directory or changed mount causes an error rather than silently reconciling an unrelated tree. The dashboard now offers an explicit root-review step, with recorded and current directory identities, a small sample of historical filenames, and a typed confirmation to approve a replacement.

File browsing now has search and numbered pages, and scan history distinguishes files seen from genuinely new or updated records. These improvements don't change the read-only nature of the prototype.

## First scan

1. Enter a library name, the **absolute path on the machine running the service**, and one or more media types. Select any applications that use the files; they are labels only at this stage, not active server connections.
2. Select Quiet, Balanced or Fast. These profiles change the delay between indexing batches. Resource metrics and operating-system-level scheduling controls are not implemented yet.
3. Add the library and click **Scan library**. The background worker reads names, sizes, file types and modification timestamps. It does not read entire video streams or calculate full hashes.
4. The dashboard shows the number of indexed files, job history and sample filename suggestions. Suggestions use filename patterns only: they are not authoritative matches. There is **no Apply button**.

Paused scans recheck the folder from the beginning when resumed. The dashboard reports progress while SQLite stages the new inventory in a temporary table. A clean scan publishes the inventory, updates the root and marks the job complete in one transaction. Pausing or losing access to a folder discards the staged changes and keeps the previous inventory. The new or updated count appears at completion.

## Recovering a changed mount

If a mount is replaced or remounted with a different recorded device/inode, the scan stops and keeps the existing catalogue intact. The path can be inspected through **Check root** beside the relevant library. Review the old and current identities, sample file status and actual contents of the mounted share before accepting a change.

Only use **Approve changed root** when the displayed folder really belongs to the intended library. Type `REAUTHORISE` in the confirmation field. The application records an audit event. The first successful scan after approval adds and updates the files it finds and keeps entries for missing files. A later complete scan may reconcile entries no longer present. An incomplete scan does not clear this safeguard.

Reauthorisation is blocked while a scan is active. If a mount is unavailable or redirected through a symbolic link, restore the path first; approval is not offered.

An ordinary remount can change the recorded device or inode. A network share can also return an empty listing without reporting an error or changing identity. If the share looks empty, check the mount before scanning. The catalogue cannot distinguish a silent outage from an intentionally emptied folder.

## Backing up the local catalogue

Stop the web service before running a backup. The snapshot operation uses SQLite's backup API, checks the result for corruption, writes a private file and refuses to overwrite an existing destination.

```bash
python -m tabarc_media --backup /home/user/backups/media-catalogue-2026-10-09.sqlite3
```

For a non-default catalogue location, also specify `--data-dir /path/to/state`. The destination directory must already exist and **must be outside all registered media roots**. The command checks the configured and resolved media paths and compares destination directories with recorded root identities. Use a separate local folder and keep mounts stable during the copy. A legacy catalogue without recorded identities cannot identify a moved directory by its old name alone. The backup contains your library paths, indexed filenames and job information, so treat it as private data. It is not encrypted.

The command refuses the catalogue lock and SQLite journal, WAL and shared memory filenames in the state directory. The service must release its lock before a backup can start.

### Checking a restored copy

1. Stop the service. Keep the existing state directory and the original snapshot intact.
2. Create an empty, private local directory outside the media folders. Copy the snapshot into it as `catalogue.sqlite3`. Leave the old journal, WAL and shared memory files behind.
3. Start the service with `tabarc-media --data-dir /absolute/path/to/restored-copy`. Check the library list, file counts, recent jobs and root identities before running a scan.
4. Stop this instance when you finish checking it. Starting the service with the original state directory returns you to the original catalogue.

I tested this procedure with a snapshot from the same version. It does not recover lost media files.

## Measuring scanner overhead

A disposable benchmark is included for comparing the three scan profiles without using real media. It creates tiny placeholder files in a temporary directory, indexes them twice and prints wall time, process CPU time, throughput and changed-record counts.

```bash
python tools/benchmark_scanner.py --files 2000 --profile quiet
python tools/benchmark_scanner.py --files 2000 --profile balanced
```

These numbers only measure the small-file inventory path on the current machine. They do not establish NAS performance, actual disk-I/O bandwidth, large-video parsing overhead or impact on Plex/Jellyfin playback. The profiles currently add pauses between batches; automatic media-server-idle detection is still planned.

## Limitations

- A server-side directory picker, media database lookups, metadata sidecars, duplicate detection, watcher service, API keys, AI/MCP connections and Plex/Jellyfin refreshes are not available yet.
- The interface doesn't presently allow removing a library or editing its settings. The SQLite catalogue persists across restarts.
- Filename suggestions are simple, unverified previews and may omit multi-episode, anime and edition details; do not use them as a source of truth.
- Large scans need temporary space for file metadata and enough local disk space for the final SQLite transaction. No performance claims have been established on large datasets.
- This is a localhost application without account authentication. **Do not expose it to the LAN or internet** using a reverse proxy without adding proper authentication and transport security.
- A read-only *application* does not make a writable filesystem mount read-only. Where possible, test against genuinely read-only media mounts or disposable fixtures.

Please report failing media scans with platform, Python version, filesystem type and an anonymised example path. Never post personal folder listings or API credentials in an issue.
