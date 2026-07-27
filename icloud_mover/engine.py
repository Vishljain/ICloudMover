"""Scan and transfer engine.

The unit of work is one file, and every file goes through the same path:

    hydrate (by reading it) -> stream to a .part file -> verify -> rename

Reading a dehydrated iCloud placeholder is what triggers the download, so
hydration and copying are the same pass -- the bytes are never written to the
source disk twice. A stall monitor watches every worker and cancels reads that
the sync engine has stopped feeding, which is the single most common way a
large iCloud transfer dies overnight.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import queue
import threading
import time
from dataclasses import dataclass, field

from .manifest import Manifest
from .winio import (
    FILE_ATTRIBUTE_DIRECTORY,
    ThreadIoCanceller,
    display_path,
    free_space,
    free_up_space,
    is_dehydrated,
    keep_awake,
    long_path,
    should_skip_reparse,
)

CHUNK = 1024 * 1024
VERIFY_CHUNK = 4 * 1024 * 1024
PART_SUFFIX = ".icmpart"

DEFAULT_EXCLUDES = ("desktop.ini", "thumbs.db", ".ds_store", "icon\r")
# iCloud Drive's recently-deleted bin. Copying it would resurrect deleted files
# into the backup; the scan logs whenever it skips one of these.
DEFAULT_EXCLUDE_DIRS = (".trash",)


class Aborted(Exception):
    """Raised inside a worker when the user stops the run."""


@dataclass
class Config:
    source: str = ""
    dest: str = ""
    workers: int = 4
    verify: bool = True
    skip_existing: bool = True
    max_attempts: int = 4
    # Seconds with *zero* bytes delivered before a read is treated as dead.
    # iCloud hydrates a whole file before the first read returns, so this has to
    # clear the slowest plausible download of the largest file in the library --
    # a multi-GB video on a slow link. Cancelling a healthy transfer sends it
    # into a retry loop it may never escape; waiting too long only idles one
    # worker. Err long.
    stall_timeout: float = 900.0
    keep_awake: bool = True
    # Release the hydrated copy on the iCloud volume once a file is safely on
    # the SSD. Off by default because it modifies the source folder.
    free_source_space: bool = False
    # Warn below this; auto-pause at 2 GB so a full C: cannot wreck the run.
    min_source_free_gb: float = 15.0
    excludes: tuple = DEFAULT_EXCLUDES
    exclude_dirs: tuple = DEFAULT_EXCLUDE_DIRS
    manifest_path: str = ""


@dataclass
class WorkerSlot:
    rel: str = ""
    size: int = 0
    done: int = 0
    updated: float = 0.0
    active: bool = False
    cancelled: bool = False
    canceller: ThreadIoCanceller | None = None


@dataclass
class Stats:
    phase: str = "idle"  # idle|scanning|running|paused|stopping|finished
    scanned_files: int = 0
    scanned_bytes: int = 0
    placeholders: int = 0
    legacy_stubs: int = 0
    total_files: int = 0
    total_bytes: int = 0
    done_files: int = 0
    done_bytes: int = 0
    skipped_files: int = 0
    failed_files: int = 0  # refreshed from the manifest at start and end
    error_events: int = 0  # every failure this run, including ones later retried
    session_bytes: int = 0
    freed_bytes: int = 0
    source_free: int = 0
    started: float = 0.0
    workers: list = field(default_factory=list)


class TransferEngine:
    def __init__(self, config: Config, log=None):
        self.cfg = config
        self.stats = Stats()
        self._log_fn = log or (lambda msg: None)
        self._lock = threading.Lock()
        self._pause = threading.Event()
        self._pause.set()  # set == running
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._queue: queue.Queue = queue.Queue(maxsize=2000)
        self._feed_done = threading.Event()
        self._inflight: set[str] = set()
        self._dirs_made: set[str] = set()
        self._dir_lock = threading.Lock()
        self.manifest: Manifest | None = None
        self._finished = threading.Event()

    # -- public control -------------------------------------------------------

    def start(self) -> None:
        self._stop.clear()
        self._pause.set()
        self._finished.clear()
        self._feed_done.clear()
        self.stats.error_events = 0
        t = threading.Thread(target=self._run, name="engine", daemon=True)
        t.start()
        self._threads = [t]

    def pause(self) -> None:
        self._pause.clear()
        with self._lock:
            self.stats.phase = "paused"
        self.log("Paused.")

    def resume(self) -> None:
        with self._lock:
            self.stats.phase = "running"
        self._pause.set()
        self.log("Resumed.")

    def stop(self) -> None:
        with self._lock:
            self.stats.phase = "stopping"
        self._stop.set()
        self._pause.set()  # release anyone blocked on the pause gate
        self.log("Stopping after current files...")

    def wait(self, timeout=None) -> bool:
        return self._finished.wait(timeout)

    def log(self, msg: str) -> None:
        self._log_fn(msg)

    # -- gates ----------------------------------------------------------------

    def _check(self) -> None:
        """Honour pause/stop. Called between chunks, so response is immediate."""
        if self._stop.is_set():
            raise Aborted()
        if not self._pause.is_set():
            self._pause.wait()
            if self._stop.is_set():
                raise Aborted()

    # -- scan -----------------------------------------------------------------

    def _excluded(self, name: str) -> bool:
        low = name.lower()
        for pat in self.cfg.excludes:
            p = pat.lower()
            if low == p or fnmatch.fnmatch(low, p):
                return True
        return False

    def scan(self, manifest: Manifest) -> None:
        """Walk the source tree and record every file in the manifest.

        Placeholder metadata (name, size, mtime) is available without
        downloading anything, so a full 50k scan costs seconds, not hours.
        """
        with self._lock:
            self.stats.phase = "scanning"
            self.stats.scanned_files = 0
            self.stats.scanned_bytes = 0
            self.stats.placeholders = 0
            self.stats.legacy_stubs = 0

        root = long_path(self.cfg.source)
        batch: list[tuple] = []
        stack = [(root, "")]

        while stack:
            self._check()
            abs_dir, rel_dir = stack.pop()
            try:
                entries = list(os.scandir(abs_dir))
            except OSError as exc:
                self.log(f"Cannot list {display_path(abs_dir)}: {exc}")
                continue

            for entry in entries:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    self.log(f"Cannot stat {entry.name}: {exc}")
                    continue
                attrs = getattr(st, "st_file_attributes", 0)
                tag = getattr(st, "st_reparse_tag", 0)

                if should_skip_reparse(attrs, tag):
                    continue  # junction or symlink; do not follow

                rel = f"{rel_dir}\\{entry.name}" if rel_dir else entry.name

                if attrs & FILE_ATTRIBUTE_DIRECTORY:
                    if entry.name.lower() in self.cfg.exclude_dirs:
                        self.log(f"Skipping folder {rel}")
                        continue
                    stack.append((os.path.join(abs_dir, entry.name), rel))
                    continue

                if entry.name.startswith(".") and entry.name.endswith(".icloud"):
                    # Legacy stub from pre-CloudFilter iCloud for Windows. There
                    # is no supported way to force these down from code.
                    with self._lock:
                        self.stats.legacy_stubs += 1
                    continue

                if self._excluded(entry.name):
                    continue

                dehydrated = is_dehydrated(attrs)
                batch.append((rel, st.st_size, st.st_mtime, dehydrated))
                with self._lock:
                    self.stats.scanned_files += 1
                    self.stats.scanned_bytes += st.st_size
                    if dehydrated:
                        self.stats.placeholders += 1

                if len(batch) >= 2000:
                    manifest.add_batch(batch)
                    batch.clear()

        if batch:
            manifest.add_batch(batch)
        manifest.set_meta("scan_complete", "1")
        manifest.set_meta("scanned_at", str(time.time()))

    # -- feeder ---------------------------------------------------------------

    def _feeder(self, manifest: Manifest) -> None:
        watermark = ""
        idle_rounds = 0
        try:
            while not self._stop.is_set():
                rows = manifest.next_pending(watermark, 500)
                if rows:
                    idle_rounds = 0
                    for row in rows:
                        self._enqueue(row)
                        watermark = row[0]
                    continue

                # Nothing fresh: look for failures whose backoff has elapsed.
                retry = manifest.next_retryable(
                    self.cfg.max_attempts, time.time(), 200
                )
                retry = [r for r in retry if r[0] not in self._inflight]
                if retry:
                    idle_rounds = 0
                    for row in retry:
                        self._enqueue(row)
                    continue

                # Workers may still be producing new failures; wait a little
                # before concluding there is genuinely nothing left.
                if self._queue.empty() and not self._inflight:
                    idle_rounds += 1
                    if idle_rounds >= 4:
                        break
                else:
                    idle_rounds = 0
                if self._stop.wait(1.0):
                    break
        finally:
            self._feed_done.set()
            for _ in range(self.cfg.workers):
                try:
                    self._queue.put_nowait(None)
                except queue.Full:
                    pass

    def _enqueue(self, row) -> None:
        # Registered as in-flight *before* it is visible to a worker, otherwise a
        # fast worker can discard the key before the feeder adds it and the row
        # stays in-flight forever.
        with self._lock:
            self._inflight.add(row[0])
        while not self._stop.is_set():
            try:
                self._queue.put(row, timeout=0.5)
                return
            except queue.Full:
                continue
        with self._lock:
            self._inflight.discard(row[0])

    # -- workers --------------------------------------------------------------

    def _worker(self, index: int, manifest: Manifest) -> None:
        slot = self.stats.workers[index]
        slot.canceller = ThreadIoCanceller(threading.get_native_id())
        try:
            while True:
                try:
                    item = self._queue.get(timeout=0.5)
                except queue.Empty:
                    if self._stop.is_set() or self._feed_done.is_set():
                        break
                    continue
                if item is None:
                    break
                rel, size, mtime, attempts = item
                try:
                    self._check()
                    self._transfer(rel, size, mtime, slot, manifest)
                except Aborted:
                    with self._lock:
                        self._inflight.discard(rel)
                    break
                except Exception as exc:  # noqa: BLE001 - reported, never fatal
                    self._fail(manifest, rel, attempts, exc)
                finally:
                    with self._lock:
                        self._inflight.discard(rel)
                        slot.active = False
                        slot.cancelled = False
                        slot.rel = ""
        finally:
            if slot.canceller:
                slot.canceller.close()
                slot.canceller = None

    def _fail(self, manifest: Manifest, rel: str, attempts: int, exc: Exception) -> None:
        if isinstance(exc, FileNotFoundError):
            # The source file is gone; retrying cannot help.
            delay = float("inf")
        else:
            # 5s, 20s, 80s, 320s -- a stalled sync engine needs room to recover.
            delay = 5.0 * (4 ** min(attempts, 3))
        manifest.mark_failed(rel, f"{type(exc).__name__}: {exc}", time.time() + delay)
        with self._lock:
            self.stats.error_events += 1
        self.log(f"FAILED {rel}: {exc}")

    def _ensure_dir(self, path: str) -> None:
        if path in self._dirs_made:
            return
        with self._dir_lock:
            if path in self._dirs_made:
                return
            os.makedirs(path, exist_ok=True)
            self._dirs_made.add(path)

    def _transfer(
        self, rel: str, size: int, mtime: float, slot: WorkerSlot, manifest: Manifest
    ) -> None:
        src = long_path(os.path.join(self.cfg.source, rel))
        dst = long_path(os.path.join(self.cfg.dest, rel))

        if self.cfg.skip_existing:
            try:
                st = os.stat(dst)
                if st.st_size == size and abs(st.st_mtime - mtime) <= 2:
                    manifest.mark_skipped(rel)
                    with self._lock:
                        self.stats.skipped_files += 1
                        self.stats.done_bytes += size
                    return
            except OSError:
                pass

        self._ensure_dir(os.path.dirname(dst))
        tmp = dst + PART_SUFFIX

        with self._lock:
            slot.rel = rel
            slot.size = size
            slot.done = 0
            slot.updated = time.monotonic()
            slot.active = True
            slot.cancelled = False

        digest = hashlib.sha256()
        copied = 0
        try:
            with open(src, "rb", buffering=0) as fsrc, open(tmp, "wb", buffering=0) as fdst:
                while True:
                    self._check()
                    chunk = fsrc.read(CHUNK)  # hydrates the placeholder
                    if not chunk:
                        break
                    fdst.write(chunk)
                    digest.update(chunk)
                    copied += len(chunk)
                    with self._lock:
                        slot.done = copied
                        slot.updated = time.monotonic()
                        self.stats.done_bytes += len(chunk)
                        self.stats.session_bytes += len(chunk)
                fdst.flush()
                os.fsync(fdst.fileno())

            with self._lock:
                slot.active = False

            if self.cfg.verify:
                if not self._verify(tmp, digest.hexdigest()):
                    raise OSError("verification failed: destination hash mismatch")

            os.replace(tmp, dst)
            os.utime(dst, (time.time(), mtime))
        except BaseException:
            with self._lock:
                # Roll the counter back so a retry does not double-count bytes.
                self.stats.done_bytes -= copied
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

        manifest.mark_done(rel, digest.hexdigest())
        with self._lock:
            self.stats.done_files += 1

        if self.cfg.free_source_space:
            # Only now that the copy is on the SSD and hash-verified.
            try:
                free_up_space(src)
                with self._lock:
                    self.stats.freed_bytes += copied
            except OSError:
                pass  # best effort; a full disk is caught by the watchdog

    def _verify(self, path: str, expected: str) -> bool:
        """Re-read what actually landed on the SSD and compare hashes."""
        h = hashlib.sha256()
        with open(path, "rb", buffering=0) as f:
            while True:
                self._check()
                chunk = f.read(VERIFY_CHUNK)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest() == expected

    # -- stall monitor --------------------------------------------------------

    def _monitor(self) -> None:
        last_space_check = 0.0
        warned = False
        while not self._stop.is_set() and not self._finished.is_set():
            if self._stop.wait(2.0):
                return
            if not self._pause.is_set():
                continue
            now = time.monotonic()

            # Hydration writes to the iCloud volume before we read it back, so
            # that disk -- not the SSD -- is what runs out first.
            if now - last_space_check > 10:
                last_space_check = now
                try:
                    avail = free_space(self.cfg.source)
                except OSError:
                    avail = -1
                if avail >= 0:
                    with self._lock:
                        self.stats.source_free = avail
                    if avail < 2 * 1024**3:
                        self.log(
                            f"Only {_h(avail)} left on the iCloud Drive volume - "
                            "pausing. Free up space (or enable 'Free up space on "
                            "source'), then press Resume."
                        )
                        self.pause()
                        continue
                    limit = self.cfg.min_source_free_gb * 1024**3
                    if avail < limit and not warned:
                        warned = True
                        self.log(
                            f"Low space on the iCloud Drive volume: {_h(avail)} left. "
                            "Downloaded files accumulate there until they are freed."
                        )
                    elif avail >= limit:
                        warned = False

            with self._lock:
                slots = list(self.stats.workers)
            for slot in slots:
                if not slot.active or slot.cancelled:
                    continue
                if now - slot.updated > self.cfg.stall_timeout and slot.canceller:
                    slot.cancelled = True
                    self.log(
                        f"Stalled {int(now - slot.updated)}s on {slot.rel} "
                        "- cancelling read, will retry later."
                    )
                    slot.canceller.cancel()

    # -- main -----------------------------------------------------------------

    def _run(self) -> None:
        manifest = None
        try:
            self.stats.started = time.time()
            self.stats.session_bytes = 0
            manifest = Manifest(self.cfg.manifest_path)
            self.manifest = manifest
            self._check_job_identity(manifest)

            if self.cfg.keep_awake:
                keep_awake(True)

            if manifest.get_meta("scan_complete") != "1":
                self.log("Scanning source (placeholders are not downloaded yet)...")
                self.scan(manifest)
                self.log(
                    f"Scan complete: {self.stats.scanned_files:,} files, "
                    f"{_h(self.stats.scanned_bytes)}, "
                    f"{self.stats.placeholders:,} still in the cloud."
                )
                if self.stats.legacy_stubs:
                    self.log(
                        f"{self.stats.legacy_stubs:,} legacy .icloud stubs skipped - "
                        "right-click those folders in Explorer and choose "
                        "'Always Keep on This Device', then rescan."
                    )
            else:
                self.log("Resuming from existing manifest (skipping rescan).")

            self._load_totals(manifest)
            self._space_check()

            remaining = self.stats.total_files - (
                self.stats.done_files + self.stats.skipped_files
            )
            self.log(f"{remaining:,} files to transfer.")

            with self._lock:
                self.stats.phase = "running"
                self.stats.workers = [WorkerSlot() for _ in range(self.cfg.workers)]

            monitor = threading.Thread(target=self._monitor, name="stall", daemon=True)
            monitor.start()

            workers = [
                threading.Thread(
                    target=self._worker, args=(i, manifest), name=f"copy-{i}", daemon=True
                )
                for i in range(self.cfg.workers)
            ]
            for w in workers:
                w.start()

            feeder = threading.Thread(
                target=self._feeder, args=(manifest,), name="feeder", daemon=True
            )
            feeder.start()
            feeder.join()
            for w in workers:
                w.join()

            manifest.flush()
            self._load_totals(manifest)
            phase = "stopped" if self._stop.is_set() else "finished"
            with self._lock:
                self.stats.phase = phase
            self.log(
                f"{phase.title()}: {self.stats.done_files:,} copied, "
                f"{self.stats.skipped_files:,} already present, "
                f"{self.stats.failed_files:,} failed."
            )
        except Aborted:
            with self._lock:
                self.stats.phase = "stopped"
            self.log("Stopped.")
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.stats.phase = "error"
            self.log(f"Engine error: {type(exc).__name__}: {exc}")
        finally:
            if self.cfg.keep_awake:
                keep_awake(False)
            if manifest:
                try:
                    manifest.close()
                except Exception:  # noqa: BLE001
                    pass
            self._finished.set()

    def _check_job_identity(self, manifest: Manifest) -> None:
        src = manifest.get_meta("source")
        dst = manifest.get_meta("dest")
        if src and (src != self.cfg.source or dst != self.cfg.dest):
            raise RuntimeError(
                "This manifest belongs to a different job "
                f"({src} -> {dst}). Choose a new manifest file."
            )
        manifest.set_meta("source", self.cfg.source)
        manifest.set_meta("dest", self.cfg.dest)

    def _load_totals(self, manifest: Manifest) -> None:
        t = manifest.totals()
        with self._lock:
            self.stats.total_files = t.get("files", 0)
            self.stats.total_bytes = t.get("bytes", 0)
            self.stats.done_files = t.get("done_files", 0)
            self.stats.skipped_files = t.get("skipped_files", 0)
            self.stats.failed_files = t.get("failed_files", 0)
            self.stats.done_bytes = t.get("done_bytes", 0) + t.get("skipped_bytes", 0)

    def _space_check(self) -> None:
        needed = self.stats.total_bytes - self.stats.done_bytes
        try:
            avail = free_space(self.cfg.dest)
        except OSError:
            return
        if needed > avail:
            self.log(
                f"WARNING: destination has {_h(avail)} free but about "
                f"{_h(needed)} is still to copy."
            )


def _h(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:,.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"
