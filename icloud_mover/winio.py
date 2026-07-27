"""Windows-specific filesystem helpers.

Everything here exists because of three realities on Windows:

* iCloud Drive files are Cloud Filter API *placeholders*. They look like normal
  files but hold no data until something reads them, at which point the sync
  engine downloads ("hydrates") them. We detect that state from file attributes.
* Paths longer than 260 characters need the ``\\\\?\\`` prefix, and a 50k-file
  iCloud tree reliably contains some.
* A read against a stalled sync engine blocks forever. ``CancelSynchronousIo``
  is the only way to break a worker out of it.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

# --- File attribute bits -----------------------------------------------------
FILE_ATTRIBUTE_DIRECTORY = 0x00000010
FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
FILE_ATTRIBUTE_OFFLINE = 0x00001000
FILE_ATTRIBUTE_PINNED = 0x00080000
FILE_ATTRIBUTE_UNPINNED = 0x00100000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x00040000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000

# Any of these means "the bytes are not on this disk yet".
DEHYDRATED_MASK = (
    FILE_ATTRIBUTE_OFFLINE
    | FILE_ATTRIBUTE_RECALL_ON_OPEN
    | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
)

# --- Reparse tags ------------------------------------------------------------
IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
IO_REPARSE_TAG_SYMLINK = 0xA000000C
IO_REPARSE_TAG_CLOUD = 0x9000001A
# CLOUD_1 .. CLOUD_F differ only in one nibble; mask it out to match the family.
CLOUD_TAG_MASK = 0xFFFF0FFF

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_kernel32.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_kernel32.OpenThread.restype = wintypes.HANDLE
_kernel32.CancelSynchronousIo.argtypes = (wintypes.HANDLE,)
_kernel32.CancelSynchronousIo.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.SetThreadExecutionState.argtypes = (ctypes.c_uint,)
_kernel32.SetThreadExecutionState.restype = ctypes.c_uint
_kernel32.GetFileAttributesW.argtypes = (wintypes.LPCWSTR,)
_kernel32.GetFileAttributesW.restype = wintypes.DWORD
_kernel32.SetFileAttributesW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD)
_kernel32.SetFileAttributesW.restype = wintypes.BOOL

INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF

THREAD_TERMINATE = 0x0001

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_AWAYMODE_REQUIRED = 0x00000040


def long_path(path: str) -> str:
    """Return *path* in a form that is immune to the 260-character MAX_PATH limit."""
    p = os.path.abspath(path)
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):  # UNC share
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def display_path(path: str) -> str:
    """Strip the ``\\\\?\\`` prefix again so paths are readable in the UI."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def is_dehydrated(attributes: int) -> bool:
    """True if the file is an iCloud placeholder whose contents must be downloaded."""
    return bool(attributes & DEHYDRATED_MASK)


def is_cloud_tag(tag: int) -> bool:
    """True for the IO_REPARSE_TAG_CLOUD family (CLOUD, CLOUD_1 .. CLOUD_F)."""
    return (tag & CLOUD_TAG_MASK) == IO_REPARSE_TAG_CLOUD


def should_skip_reparse(attributes: int, tag: int) -> bool:
    """True only for junctions and symlinks, which we refuse to follow.

    The tag is what matters here, not the attributes. A Cloud Files sync root
    -- iCloud Photos is one, tagged IO_REPARSE_TAG_CLOUD_3 -- carries the
    reparse bit but *not* the recall bits, so any attribute-only test either
    skips the whole photo library or starts following junctions in circles.
    """
    if not attributes & FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    return tag in (IO_REPARSE_TAG_MOUNT_POINT, IO_REPARSE_TAG_SYMLINK)


def free_space(path: str) -> int:
    """Bytes available to the caller on the volume containing *path*."""
    free = ctypes.c_ulonglong(0)
    ok = ctypes.windll.kernel32.GetDiskFreeSpaceExW(
        ctypes.c_wchar_p(path), ctypes.byref(free), None, None
    )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    return free.value


def free_up_space(path: str) -> None:
    """Ask the sync engine to drop the local copy again, keeping the placeholder.

    This is exactly what Explorer's "Free up space" does: mark the file
    unpinned and let the Cloud Files platform evict the cached bytes. The file
    stays in iCloud and stays visible in the folder -- only the local cache
    goes. Without this, downloading a 500 GB iCloud Drive would need 500 GB
    free on C: before any of it reaches the SSD.
    """
    attrs = _kernel32.GetFileAttributesW(path)
    if attrs == INVALID_FILE_ATTRIBUTES:
        raise ctypes.WinError(ctypes.get_last_error())
    new = (attrs | FILE_ATTRIBUTE_UNPINNED) & ~FILE_ATTRIBUTE_PINNED
    if new != attrs and not _kernel32.SetFileAttributesW(path, new):
        raise ctypes.WinError(ctypes.get_last_error())


class ThreadIoCanceller:
    """Lets a monitor thread abort a blocking read on a worker thread.

    Construct it *on* the worker thread (it captures that thread's id), then
    call :meth:`cancel` from anywhere.
    """

    def __init__(self, native_thread_id: int):
        self._handle = _kernel32.OpenThread(THREAD_TERMINATE, False, native_thread_id)

    def cancel(self) -> bool:
        if not self._handle:
            return False
        return bool(_kernel32.CancelSynchronousIo(self._handle))

    def close(self) -> None:
        if self._handle:
            _kernel32.CloseHandle(self._handle)
            self._handle = None


def keep_awake(enabled: bool) -> None:
    """Stop Windows from sleeping mid-transfer (the disk may still spin down)."""
    if enabled:
        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED
        if _kernel32.SetThreadExecutionState(flags) == 0:
            # Away mode is not available on every machine; retry without it.
            _kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    else:
        _kernel32.SetThreadExecutionState(ES_CONTINUOUS)
