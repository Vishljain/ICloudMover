# iCloud Mover

Bulk-transfers an iCloud Drive folder to an SSD on Windows. Built for jobs in the
tens of thousands of files, where the run has to survive stalls, reboots and
unplugged drives without losing its place or silently corrupting anything.

![screenshot](docs/screenshot.png)

## Running it

No dependencies beyond Python 3.9+ (uses only the standard library):

```bash
python main.py
```

Or double-click `Run.bat`. To produce a standalone `.exe` that needs no Python:

```bash
powershell -ExecutionPolicy Bypass -File build.ps1
```

## How to use it

1. **Source** — a dropdown of the iCloud roots found on this PC. See
   [iCloud Photos](#icloud-photos) below; Drive and Photos are separate roots
   and need one run each.
2. **Destination on SSD** — must be *outside* the iCloud folder; the app refuses
   otherwise.
3. **Manifest** — the resume file, named after the source
   (`<destination>\_icloudmover\iCloudDrive.db`) so two jobs never collide.
   Keep it. Point the app at the same manifest later and it picks up where it
   stopped.
4. Press **Start**. It scans first (seconds, no downloads), then transfers.

You can close the app, reboot, or unplug the SSD mid-run. Restart, choose the
same three folders, press Start — it re-checks nothing that is already done.

## Options

| Option | What it does |
| --- | --- |
| **Parallel files** | How many files download at once. 4 is a good default; more than 8 tends to make iCloud's sync engine slower, not faster. |
| **Retries per file** | Attempts before a file is left in the error report. Backoff is 5s, 20s, 80s, 320s. |
| **Stall timeout** | Seconds with *zero* bytes delivered before the read is cancelled and the file requeued, instead of hanging the run forever. iCloud hydrates a whole file before the first read returns, so this must exceed the time to download your single largest file. Default 900s clears a ~2 GB video on a slow link. Raise it if a big file keeps failing; lower it only if every file is small. |
| **Verify (SHA-256)** | Hashes what was read from iCloud, then re-reads the file off the SSD and compares. Catches truncated downloads and bad writes. Costs one extra SSD read per file. |
| **Skip files already on SSD** | Treats a destination file with matching size and mtime as done. Lets you point the app at a partly-finished copy made by other means. |
| **Keep PC awake** | Blocks sleep for the duration so an overnight run finishes. |
| **Free up space on source** | See below. |
| **Warn under (GB)** | Low-space warning threshold for the iCloud volume. |

## The on-demand files problem

Your iCloud files are placeholders: the name, size and date are on disk, the
contents are not. Reading one makes Windows download it — so this app hydrates
and copies in a single pass, and the bytes are never written twice.

The catch is where the downloads land. Hydrating 400 GB of iCloud Drive puts
400 GB on whatever drive iCloud lives on (normally `C:`) *before* any of it is
copied off. Two things guard against that:

- A watchdog checks free space on the source volume every 10 seconds. It warns
  under your threshold and **auto-pauses at 2 GB** rather than letting Windows
  run out of disk. Free some space and press Resume.
- **Free up space on source** releases each file's downloaded copy once it is on
  the SSD *and* hash-verified — the same operation as right-clicking in Explorer
  and choosing "Free up space". The file stays in iCloud and stays visible in the
  folder; only the local cache is dropped. Turn this on if iCloud Drive is bigger
  than your free space. It is off by default because it modifies the source.

## iCloud Photos

Yes, Photos works — it is a separate root, usually
`C:\Users\<you>\iCloudPhotos\Photos`, and its files are ordinary Cloud Files
placeholders (`RECALL_ON_DATA_ACCESS`), so they hydrate and copy exactly like
Drive files. Pick it from the Source dropdown and run a second job.

Two things to know before you rely on it as a photo backup:

- **The folder is flat, and some names are GUIDs.** Most files keep their
  `IMG_nnnn` names, but a minority arrive as
  `000757D0-1E45-482F-9C58-47E277C79E21.jpg`. Either way there is no date in the
  name and no folder hierarchy — capture dates live in each file's EXIF.
- **Albums do not exist as folders.** Album membership, keywords, favourites and
  People tags are Photos-library metadata, not filesystem structure, so a folder
  copy cannot preserve them. If you need those, use Photos' own export instead.

Live Photos come through as a still plus a separate `.mov`/`.mp4`.

### The reparse-tag trap

The `Photos` folder is a Cloud Files **sync root**: it carries
`FILE_ATTRIBUTE_REPARSE_POINT` but *not* the recall attributes, and its reparse
tag is `IO_REPARSE_TAG_CLOUD_3` (`0x9000301A`). Judging it by attributes alone
either skips the entire photo library or starts following junctions in circles,
so the scanner tests the reparse **tag** and refuses only
`IO_REPARSE_TAG_MOUNT_POINT` and `IO_REPARSE_TAG_SYMLINK`.

### Legacy `.icloud` stubs

Old versions of iCloud for Windows used hidden `.name.ext.icloud` stub files
instead of real placeholders. There is no supported way to force those down
programmatically. The app counts them, tells you how many it saw, and skips
them. To include them: right-click the folders in Explorer, choose **Always Keep
on This Device**, wait for the download, then press **Force rescan**.

## When something goes wrong

- **Requeue failed** — clears the attempt counters so Start retries every failed
  file. Useful after fixing whatever was wrong (offline, disk full, file locked).
- **Force rescan** — re-walks the source and picks up files added or changed
  since the last scan. Already-copied files are not touched.
- **Export error report** — CSV of every failure with path, size, attempt count
  and the exact error.

## Design notes

- **Manifest**: SQLite in WAL mode, one row per file. Writes go through a single
  background thread and commit in batches — per-row commits at 50k files cost
  hours. State is `pending → done | skipped | failed`.
- **Atomicity**: each file streams to `<name>.icmpart`, is fsynced, verified,
  then `os.replace`d into position. A crash can leave a `.part` file but never a
  half-written file that looks complete. Modification times are preserved.
- **Long paths**: every filesystem call uses the `\\?\` prefix. A deep iCloud
  tree exceeds 260 characters more often than you would think.
- **Stall recovery**: a monitor thread watches per-worker byte progress and uses
  `CancelSynchronousIo` to break a worker out of a read the sync engine has
  abandoned — the usual reason a big iCloud transfer is dead in the morning.
- **Skipped**: junctions and symlinks (by reparse tag, so no loops),
  `desktop.ini`, `thumbs.db`, `.DS_Store`, `Icon\r`, and `.Trash` folders
  (iCloud's recently-deleted bin — the log names each one it skips).

## Tested

- 50,000 files: scanned in 1.1 s, transferred with a mid-run pause and a hard
  stop/resume, 0 errors, all 50,000 present and byte-identical at the
  destination, no leftover temp files.
- Paths past `MAX_PATH`, Unicode names (Japanese, accented Latin), zero-byte
  files, corrupted destination re-copy, vanished source file, and the
  free-up-space attribute round trip.
- A junction pointing at its own ancestor: scan terminates, the junction is not
  followed, and only the 5 real files are copied.
- Metadata-only scan of a real iCloud for Windows install: a few thousand
  photos scanned in under a second, correctly reported as cloud-only, `.Trash`
  folders skipped, nothing hydrated.
- Real hydration end to end: ten genuine iCloud Photos placeholders downloaded
  and copied, source attributes observed changing from `0x00400020`
  (`RECALL_ON_DATA_ACCESS`) to `0x00000020`, every SHA-256 matching.
