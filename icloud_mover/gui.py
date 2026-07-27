"""Tkinter front end.

All engine communication is one-way and polled: worker threads only ever touch
``engine.stats`` and a log queue, and the UI reads them on a timer. Tkinter is
not thread-safe, and a 50k-file run generates far too many events to marshal
one at a time.
"""

from __future__ import annotations

import csv
import os
import queue
import re
import threading
import time
import tkinter as tk
from collections import deque
from tkinter import filedialog, messagebox, ttk

from .engine import Config, TransferEngine
from .manifest import Manifest

POLL_MS = 500
RATE_WINDOW = 30.0  # seconds of history behind the throughput/ETA figures

#: Returned by _with_manifest when the manifest could not be opened at all.
UNAVAILABLE = object()


def human(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def duration(seconds: float) -> str:
    if seconds is None or seconds != seconds or seconds in (float("inf"),):
        return "--:--:--"
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}"


class App(ttk.Frame):
    def __init__(self, master: tk.Tk):
        super().__init__(master, padding=10)
        self.master.title("iCloud Drive -> SSD Mover")
        self.master.geometry("1000x730")
        self.master.minsize(880, 660)
        self.grid(sticky="nsew")
        master.columnconfigure(0, weight=1)
        master.rowconfigure(0, weight=1)

        self.engine: TransferEngine | None = None
        # Tracked explicitly rather than read back from the widgets: Tk returns
        # button state as a str or a Tcl object depending on internal interning,
        # so `btn["state"] == "disabled"` is not reliably True even when it is.
        self._ui_busy = False
        self.log_queue: queue.Queue = queue.Queue()
        self.samples: deque = deque()
        self._last_phase = ""
        self._worker_rows: list[str] = []

        self.var_source = tk.StringVar()
        self.var_dest = tk.StringVar()
        self.var_manifest = tk.StringVar()
        self.var_workers = tk.IntVar(value=4)
        self.var_attempts = tk.IntVar(value=4)
        self.var_stall = tk.IntVar(value=900)
        self.var_verify = tk.BooleanVar(value=True)
        self.var_skip = tk.BooleanVar(value=True)
        self.var_awake = tk.BooleanVar(value=True)
        self.var_free = tk.BooleanVar(value=False)
        self.var_minfree = tk.IntVar(value=15)
        self.var_status = tk.StringVar(value="Idle.")

        self._build()
        self._guess_icloud_folder()
        self.after(POLL_MS, self._poll)
        master.protocol("WM_DELETE_WINDOW", self._on_close)

    # -- layout ---------------------------------------------------------------

    def _build(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(4, weight=1)

        paths = ttk.LabelFrame(self, text="Folders", padding=8)
        paths.grid(row=0, column=0, sticky="ew")
        paths.columnconfigure(1, weight=1)
        # iCloud Drive and iCloud Photos are separate roots, so the source is a
        # dropdown of whatever was detected rather than a plain entry.
        ttk.Label(paths, text="Source (iCloud folder)").grid(
            row=0, column=0, sticky="w", pady=2
        )
        self.cmb_source = ttk.Combobox(paths, textvariable=self.var_source)
        self.cmb_source.grid(row=0, column=1, sticky="ew", padx=6, pady=2)
        ttk.Button(paths, text="Browse...", command=self._pick_source).grid(
            row=0, column=2, pady=2
        )
        self._path_row(paths, 1, "Destination on SSD", self.var_dest, self._pick_dest)
        self._path_row(
            paths, 2, "Manifest (resume file)", self.var_manifest, self._pick_manifest
        )

        opts = ttk.LabelFrame(self, text="Options", padding=8)
        opts.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        ttk.Label(opts, text="Parallel files:").grid(row=0, column=0, sticky="w")
        ttk.Spinbox(opts, from_=1, to=16, width=5, textvariable=self.var_workers).grid(
            row=0, column=1, sticky="w", padx=(4, 16)
        )
        ttk.Label(opts, text="Retries per file:").grid(row=0, column=2, sticky="w")
        ttk.Spinbox(opts, from_=1, to=20, width=5, textvariable=self.var_attempts).grid(
            row=0, column=3, sticky="w", padx=(4, 16)
        )
        ttk.Label(opts, text="Stall timeout (s):").grid(row=0, column=4, sticky="w")
        ttk.Spinbox(
            opts, from_=30, to=3600, increment=30, width=6, textvariable=self.var_stall
        ).grid(row=0, column=5, sticky="w", padx=(4, 16))
        ttk.Checkbutton(opts, text="Verify (SHA-256)", variable=self.var_verify).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(6, 0)
        )
        ttk.Checkbutton(
            opts, text="Skip files already on SSD", variable=self.var_skip
        ).grid(row=1, column=2, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Checkbutton(opts, text="Keep PC awake", variable=self.var_awake).grid(
            row=1, column=4, columnspan=2, sticky="w", pady=(6, 0)
        )
        ttk.Checkbutton(
            opts,
            text="Free up space on source after each verified copy",
            variable=self.var_free,
            command=self._explain_free,
        ).grid(row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Label(opts, text="Warn under (GB):").grid(row=2, column=4, sticky="w", pady=(6, 0))
        ttk.Spinbox(
            opts, from_=2, to=500, increment=5, width=6, textvariable=self.var_minfree
        ).grid(row=2, column=5, sticky="w", padx=(4, 0), pady=(6, 0))

        btns = ttk.Frame(self)
        btns.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        self.btn_start = ttk.Button(btns, text="Start", command=self._start)
        self.btn_start.pack(side="left")
        self.btn_pause = ttk.Button(
            btns, text="Pause", command=self._pause, state="disabled"
        )
        self.btn_pause.pack(side="left", padx=4)
        self.btn_stop = ttk.Button(btns, text="Stop", command=self._stop, state="disabled")
        self.btn_stop.pack(side="left")
        ttk.Separator(btns, orient="vertical").pack(side="left", fill="y", padx=10)
        self.btn_retry = ttk.Button(
            btns, text="Requeue failed", command=self._requeue_failed
        )
        self.btn_retry.pack(side="left")
        self.btn_rescan = ttk.Button(btns, text="Force rescan", command=self._force_rescan)
        self.btn_rescan.pack(side="left", padx=4)
        self.btn_export = ttk.Button(
            btns, text="Export error report", command=self._export
        )
        self.btn_export.pack(side="left")

        prog = ttk.LabelFrame(self, text="Progress", padding=8)
        prog.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        prog.columnconfigure(0, weight=1)
        self.bar = ttk.Progressbar(prog, mode="determinate", maximum=1000)
        self.bar.grid(row=0, column=0, sticky="ew")
        self.lbl_stats = ttk.Label(prog, text="", font=("Segoe UI", 9))
        self.lbl_stats.grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.lbl_rate = ttk.Label(prog, text="", font=("Segoe UI", 9))
        self.lbl_rate.grid(row=2, column=0, sticky="w")

        nb = ttk.Notebook(self)
        nb.grid(row=4, column=0, sticky="nsew", pady=(8, 0))

        act = ttk.Frame(nb, padding=4)
        nb.add(act, text="Active transfers")
        act.columnconfigure(0, weight=1)
        act.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            act, columns=("file", "size", "pct"), show="headings", height=7
        )
        self.tree.heading("file", text="File")
        self.tree.heading("size", text="Size")
        self.tree.heading("pct", text="Progress")
        self.tree.column("file", width=640, anchor="w")
        self.tree.column("size", width=100, anchor="e")
        self.tree.column("pct", width=100, anchor="e")
        self.tree.grid(row=0, column=0, sticky="nsew")

        logf = ttk.Frame(nb, padding=4)
        nb.add(logf, text="Log")
        logf.columnconfigure(0, weight=1)
        logf.rowconfigure(0, weight=1)
        self.log = tk.Text(logf, height=10, wrap="none", state="disabled")
        self.log.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(logf, orient="vertical", command=self.log.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.log.configure(yscrollcommand=sb.set)

        ttk.Label(self, textvariable=self.var_status, anchor="w").grid(
            row=5, column=0, sticky="ew", pady=(6, 0)
        )

    def _path_row(self, parent, row, label, var, command) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=2)
        ttk.Entry(parent, textvariable=var).grid(
            row=row, column=1, sticky="ew", padx=6, pady=2
        )
        ttk.Button(parent, text="Browse...", command=command).grid(row=row, column=2, pady=2)

    # -- helpers --------------------------------------------------------------

    def _guess_icloud_folder(self) -> None:
        home = os.path.expanduser("~")
        candidates = [
            os.path.join(home, "iCloudDrive"),
            os.path.join(home, "iCloud Drive"),
            os.path.join(home, "iCloudPhotos"),
            os.path.join(home, "Pictures", "iCloud Photos"),
            os.path.join(home, "OneDrive", "iCloudDrive"),
        ]
        found = [c for c in candidates if os.path.isdir(c)]
        self.cmb_source.configure(values=found)
        if found:
            self.var_source.set(found[0])
            for f in found:
                self._log(f"Found {f}")
            if len(found) > 1:
                self._log(
                    "Drive and Photos are separate roots - run one, then pick the "
                    "other from the dropdown and run it again."
                )
        else:
            self._log("Pick your iCloud folder to begin.")

    def _default_manifest(self) -> str:
        """Name the manifest after the source so Drive and Photos never collide."""
        dst = self.var_dest.get().strip()
        if not dst:
            return ""
        base = os.path.basename(os.path.normpath(self.var_source.get().strip()))
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", base) or "manifest"
        return os.path.join(dst, "_icloudmover", f"{safe}.db")

    def _pick_source(self) -> None:
        d = filedialog.askdirectory(title="Select the iCloud folder to copy from")
        if d:
            self.var_source.set(os.path.normpath(d))

    def _pick_dest(self) -> None:
        d = filedialog.askdirectory(title="Select the destination folder on your SSD")
        if d:
            self.var_dest.set(os.path.normpath(d))
            if not self.var_manifest.get():
                self.var_manifest.set(self._default_manifest())

    def _pick_manifest(self) -> None:
        f = filedialog.asksaveasfilename(
            title="Manifest file",
            defaultextension=".db",
            filetypes=[("Manifest", "*.db")],
            confirmoverwrite=False,
        )
        if f:
            self.var_manifest.set(os.path.normpath(f))

    def _explain_free(self) -> None:
        if not self.var_free.get():
            return
        ok = messagebox.askokcancel(
            "Free up space on source",
            "After a file is copied AND its SHA-256 verified, its downloaded copy "
            "in the iCloud Drive folder is released, the same as Explorer's "
            '"Free up space".\n\n'
            "The file stays in iCloud and stays visible in the folder - only the "
            "local cache is dropped.\n\n"
            "Turn this on when your iCloud Drive is larger than the free space on "
            "the drive it lives on. Leave it off if you want the source folder "
            "untouched.",
        )
        if not ok:
            self.var_free.set(False)

    def _log(self, msg: str) -> None:
        self.log_queue.put(f"{time.strftime('%H:%M:%S')}  {msg}")

    def _config(self) -> Config | None:
        src, dst = self.var_source.get().strip(), self.var_dest.get().strip()
        if not src or not os.path.isdir(src):
            messagebox.showerror("Source", "Pick a valid iCloud Drive folder.")
            return None
        if not dst:
            messagebox.showerror("Destination", "Pick a destination folder.")
            return None
        os.makedirs(dst, exist_ok=True)
        if os.path.normcase(os.path.abspath(dst)).startswith(
            os.path.normcase(os.path.abspath(src)) + os.sep
        ):
            messagebox.showerror(
                "Destination",
                "The destination is inside the source folder. Pick a folder outside "
                "iCloud Drive, or the copy will feed on itself.",
            )
            return None
        manifest = self.var_manifest.get().strip() or self._default_manifest()
        self.var_manifest.set(manifest)
        return Config(
            source=src,
            dest=dst,
            workers=max(1, self.var_workers.get()),
            verify=self.var_verify.get(),
            skip_existing=self.var_skip.get(),
            max_attempts=max(1, self.var_attempts.get()),
            stall_timeout=float(max(30, self.var_stall.get())),
            keep_awake=self.var_awake.get(),
            free_source_space=self.var_free.get(),
            min_source_free_gb=float(max(2, self.var_minfree.get())),
            manifest_path=manifest,
        )

    def _running(self) -> bool:
        return self.engine is not None and not self.engine._finished.is_set()

    # -- actions --------------------------------------------------------------

    def _start(self) -> None:
        if self._running():
            return
        cfg = self._config()
        if not cfg:
            return
        self.samples.clear()
        self.engine = TransferEngine(cfg, log=self._log)
        self.engine.start()
        self._ui_busy = True
        self.btn_start.configure(state="disabled")
        self.btn_pause.configure(state="normal", text="Pause")
        self.btn_stop.configure(state="normal")
        for b in (self.btn_retry, self.btn_rescan):
            b.configure(state="disabled")

    def _pause(self) -> None:
        if not self._running():
            return
        if self.engine.stats.phase == "paused":
            self.engine.resume()
            self.btn_pause.configure(text="Pause")
        else:
            self.engine.pause()
            self.btn_pause.configure(text="Resume")

    def _stop(self) -> None:
        if self._running():
            self.engine.stop()
            self.btn_stop.configure(state="disabled")

    def _with_manifest(self, fn):
        """Open the manifest outside a run (the engine owns it while running).

        Returns UNAVAILABLE rather than None when the manifest cannot be opened,
        so callers can tell that apart from a callback that simply returns
        nothing -- set_meta does, and using None for both silently swallowed the
        confirmation message.
        """
        if self._running():
            messagebox.showinfo("Busy", "Stop the transfer first.")
            return UNAVAILABLE
        path = self.var_manifest.get().strip()
        if not path or not os.path.exists(path):
            messagebox.showerror("Manifest", "No manifest file yet - run a scan first.")
            return UNAVAILABLE
        m = Manifest(path)
        try:
            return fn(m)
        finally:
            m.close()

    def _requeue_failed(self) -> None:
        n = self._with_manifest(lambda m: m.requeue_failed())
        if n is not UNAVAILABLE:
            self._log(f"Requeued {n:,} failed files. Press Start to retry them.")

    def _force_rescan(self) -> None:
        if self._with_manifest(lambda m: m.set_meta("scan_complete", "0")) is not UNAVAILABLE:
            self._log("Next Start will rescan the source for new or changed files.")

    def _export(self) -> None:
        rows = self._with_manifest(lambda m: m.failures())
        if rows is UNAVAILABLE:
            return
        if not rows:
            messagebox.showinfo("Errors", "No failed files recorded.")
            return
        path = filedialog.asksaveasfilename(
            title="Save error report",
            defaultextension=".csv",
            filetypes=[("CSV", "*.csv")],
            initialfile="icloud-mover-errors.csv",
        )
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["relative_path", "size_bytes", "attempts", "error"])
            w.writerows(rows)
        self._log(f"Wrote {len(rows):,} errors to {path}")

    # -- polling --------------------------------------------------------------

    def _poll(self) -> None:
        self._drain_log()
        if self.engine:
            self._refresh(self.engine.stats)
        self.after(POLL_MS, self._poll)

    def _drain_log(self) -> None:
        lines = []
        while True:
            try:
                lines.append(self.log_queue.get_nowait())
            except queue.Empty:
                break
        if not lines:
            return
        self.log.configure(state="normal")
        self.log.insert("end", "\n".join(lines) + "\n")
        # Keep the widget bounded; a long run can emit tens of thousands of lines.
        if int(self.log.index("end-1c").split(".")[0]) > 4000:
            self.log.delete("1.0", "2000.0")
        self.log.see("end")
        self.log.configure(state="disabled")
        self.var_status.set(lines[-1])

    def _refresh(self, s) -> None:
        now = time.monotonic()
        # Only sample while bytes are actually moving. Points carried over from
        # the scan (or a previous run) would make the first ETA wildly optimistic.
        if s.phase != self._last_phase:
            self.samples.clear()
            self._last_phase = s.phase
        if s.phase == "running":
            self.samples.append((now, s.session_bytes))
        while self.samples and now - self.samples[0][0] > RATE_WINDOW:
            self.samples.popleft()
        rate = 0.0
        if len(self.samples) >= 2:
            dt = self.samples[-1][0] - self.samples[0][0]
            db = self.samples[-1][1] - self.samples[0][1]
            rate = db / dt if dt > 0 else 0.0

        if s.phase == "scanning":
            self.bar.configure(mode="indeterminate")
            self.bar.step(4)
            self.lbl_stats.configure(
                text=f"Scanning...  {s.scanned_files:,} files  "
                f"({human(s.scanned_bytes)}),  {s.placeholders:,} still in the cloud"
            )
            self.lbl_rate.configure(text="")
        else:
            self.bar.configure(mode="determinate")
            frac = (s.done_bytes / s.total_bytes) if s.total_bytes else 0.0
            self.bar.configure(value=min(1000, int(frac * 1000)))
            handled = s.done_files + s.skipped_files
            self.lbl_stats.configure(
                text=f"{handled:,} / {s.total_files:,} files   "
                f"{human(s.done_bytes)} / {human(s.total_bytes)}   "
                f"({frac * 100:.1f}%)   "
                f"copied {s.done_files:,} | already there {s.skipped_files:,} | "
                f"errors {s.error_events:,}"
            )
            remaining = max(0, s.total_bytes - s.done_bytes)
            eta = remaining / rate if rate > 1 else None
            elapsed = time.time() - s.started if s.started else 0
            extra = f"   source disk free {human(s.source_free)}" if s.source_free else ""
            if s.freed_bytes:
                extra += f"   reclaimed {human(s.freed_bytes)}"
            self.lbl_rate.configure(
                text=f"{human(rate)}/s   ETA {duration(eta)}   "
                f"elapsed {duration(elapsed)}   [{s.phase}]{extra}"
            )

        self._refresh_workers(s)

        if s.phase in ("finished", "stopped", "error") and self._ui_busy:
            self._ui_busy = False
            self.btn_start.configure(state="normal")
            self.btn_pause.configure(state="disabled", text="Pause")
            self.btn_stop.configure(state="disabled")
            for b in (self.btn_retry, self.btn_rescan):
                b.configure(state="normal")

    def _refresh_workers(self, s) -> None:
        slots = list(s.workers)
        while len(self._worker_rows) < len(slots):
            self._worker_rows.append(self.tree.insert("", "end", values=("", "", "")))
        while len(self._worker_rows) > len(slots):
            self.tree.delete(self._worker_rows.pop())
        for iid, slot in zip(self._worker_rows, slots):
            if slot.active and slot.rel:
                pct = (slot.done / slot.size * 100) if slot.size else 0.0
                label = "stalled" if slot.cancelled else f"{pct:.0f}%"
                self.tree.item(
                    iid, values=(slot.rel, human(slot.size), label)
                )
            else:
                self.tree.item(iid, values=("idle", "", ""))

    def _on_close(self) -> None:
        if self._running():
            if not messagebox.askyesno(
                "Quit",
                "A transfer is running. Stop it and quit?\n\n"
                "Progress is saved - you can resume later with the same manifest.",
            ):
                return
            self.engine.stop()
            threading.Thread(target=self.engine.wait, args=(15,), daemon=True).start()
        self.master.destroy()


def main() -> None:
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()
