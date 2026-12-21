"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

import ast
import base64
import collections
import enum
import html
import os
import os.path
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import traceback
import types
import functools
from functools import cmp_to_key
from pathlib import Path

from typing import *

import components.actionfilter
import components.internals
import components.osclipboard
import components.osicons
import components.standardplaces
import components.thesquid
import components.treefilter
import components.vcsstatus
import components.watchrelease
import constants
import data
import functions
import qt
import settings

from gui.dialogs import *
from gui.menu import *
from gui.stylesheets import *

# For type checking only (avoids circular imports)
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from gui.customeditor import CustomEditor


_collator: qt.QCollator = qt.QCollator()
_collator.setCaseSensitivity(qt.Qt.CaseSensitivity.CaseInsensitive)


def send2trash(path: str) -> None:
    """Move *path* to the recycle bin; the library is imported on first use
    (it pulls in pywin32 COM, ~17 ms at startup). Kept as a module attribute
    so tests can patch it."""
    from send2trash import send2trash as _send2trash

    _send2trash(path)


def _component_category(component: str) -> int:
    if component.startswith("."):
        return 0
    if component.startswith("_"):
        return 1
    return 2


def _compare_names(first: str, second: str) -> int:
    first_components: list[str] = first.replace("\\", "/").split("/")
    second_components: list[str] = second.replace("\\", "/").split("/")
    for first_component, second_component in zip(first_components, second_components):
        first_category = _component_category(first_component)
        second_category = _component_category(second_component)
        if first_category != second_category:
            return -1 if first_category < second_category else 1
        comparison = _collator.compare(first_component, second_component)
        if comparison != 0:
            return -1 if comparison < 0 else 1
    if len(first_components) == len(second_components):
        return 0
    return -1 if len(first_components) < len(second_components) else 1


_sort_key = cmp_to_key(_compare_names)


def _format_size(size_bytes: int) -> str:
    """
    A human readable size with dot thousands separators, e.g. '55.55 kB'.

    Byte counts below 1 kB stay exact with grouped thousands; anything larger
    is shown in kB/MB/GB/TB with a decimal point - '1.234.567 B' becomes
    '1.18 MB' - and grows up to the next unit at 1024.
    """
    size: float = float(size_bytes)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if size < 1024.0:
            if unit == "B":
                return "{} B".format(f"{int(size):,}".replace(",", "."))
            return "{:.2f} {}".format(size, unit)
        size /= 1024.0
    return "{:.2f} PB".format(size)


def _tooltip_lines(path: str, info: os.stat_result, size_text: str | None) -> str:
    """
    The metadata tooltip lines for a stat'ed *path*, size line from *size_text*.

    A file gets its own stat-based size when none is given; a directory is
    expected to pass its recursive total, because walking that tree is the
    expensive part and happens lazily on hover instead.
    """
    if size_text is None and stat.S_ISREG(info.st_mode):
        size_text = _format_size(int(info.st_size))

    def _when(stamp: float) -> str:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp))

    lines: list[str] = [path]
    if size_text is not None:
        lines.append("Size: " + size_text)
    lines.append("Created: {}".format(_when(float(info.st_ctime))))
    lines.append("Modified: {}".format(_when(float(info.st_mtime))))
    lines.append("Accessed: {}".format(_when(float(info.st_atime))))
    return "\n".join(lines)


def _tooltip_text(path: str, size_text: str | None) -> str | None:
    """The metadata tooltip for *path* with the already-computed *size_text*."""
    try:
        info: os.stat_result = os.stat(path)
    except OSError:
        return None
    return _tooltip_lines(path, info, size_text)


# A directory tooltip shows the total of everything under it, which usually
# means walking a whole tree. That walk now happens only once, on the first
# hover over the directory, and it is bounded, so a single huge subdirectory
# cannot stall the listing or the tooltip. A truncated result is shown with
# a '>' prefix rather than as if it were exact.
_MAX_DIR_SIZE_ENTRIES: int = 50_000


def _scan_directory_size(
    path: str, should_stop: Callable[[], bool] | None = None
) -> tuple[int, bool] | None:
    """
    Total regular-file size under *path*, or None when the tree is unreadable.

    Returns (total_bytes, truncated); a truncated scan stopped at
    _MAX_DIR_SIZE_ENTRIES files and so is only a lower bound. *should_stop*
    is polled per file, so a cancelled operation does not have to wait for
    the walk of a huge tree to end; a stopped scan reports itself truncated.
    """
    total: int = 0
    scanned: int = 0
    try:
        for root, _dirs, files in os.walk(path, followlinks=False):
            # Directories count towards the cap as well: a tree of many empty
            # (or file-less) directories was otherwise walked to the end.
            scanned += 1
            if scanned >= _MAX_DIR_SIZE_ENTRIES:
                return total, True
            for name in files:
                if scanned >= _MAX_DIR_SIZE_ENTRIES:
                    return total, True
                if should_stop is not None and should_stop():
                    return total, True
                scanned += 1
                try:
                    total += os.path.getsize(os.path.join(root, name))
                except OSError:
                    pass
    except OSError:
        return None
    return total, False


# The workers report progress at most this often. One queued signal per file
# meant 100k small files queued 100k GUI slots, so the bar and the summary
# trailed the disk by a long way and the window stuttered meanwhile.
PROGRESS_REPORT_INTERVAL_S: float = 0.05
# QProgressBar takes a 32-bit range; larger byte totals are shown scaled.
PROGRESS_BAR_INT_LIMIT: int = 2**31 - 1
PROGRESS_BAR_SCALED_STEPS: int = 1000


# Characters Windows refuses in a file name (the separators are refused on
# every platform, since a name holding one would move the item elsewhere).
_WINDOWS_RESERVED_NAME_CHARS: frozenset[str] = frozenset('<>:"|?*')


def _invalid_item_name(name: str) -> str | None:
    """Why *name* cannot be a file or directory name here, or None if it can.

    The explorer joins the typed name onto the item's directory, so a name
    holding a separator or '..' would rename the item *into another
    directory* instead of renaming it in place.
    """
    if name.strip() == "":
        return "the name is empty"
    if "/" in name or "\\" in name:
        return "the name may not contain '/' or '\\'"
    if name in (".", ".."):
        return "'.' and '..' are not names"
    if os.name == "nt":
        reserved: set[str] = {
            char for char in name if char in _WINDOWS_RESERVED_NAME_CHARS
        }
        if reserved or any(ord(char) < 32 for char in name):
            return "the name may not contain any of {}".format(
                " ".join(sorted(_WINDOWS_RESERVED_NAME_CHARS))
            )
        if name != name.rstrip(" ."):
            return "the name may not end in a space or a dot"
    return None


def _relative_to_directory(path: str, directory: str) -> str:
    """*path* with the leading *directory* removed, or *path* unchanged.

    Only the prefix is removed: `str.replace` also removed every later
    occurrence, so '/src/lib/src/x.c' under '/src' became '/lib/x.c'.
    """
    if path.startswith(directory):
        return path[len(directory) :]
    return path


class _HoverWorkers:
    """A few daemon threads shared by every explorer for hover work.

    Hovering used to start one thread per directory (a recursive size walk)
    and per image (a thumbnail decode), so sweeping the mouse down a long
    listing started dozens of concurrent walks that thrashed the disk. Here
    at most *threads* run at once, the newest request is served first (it is
    the row under the mouse), and requests beyond *backlog* are dropped
    oldest-first -- their *on_drop* callback runs on the submitting (GUI)
    thread, so the caller can forget it was in flight and ask again later.
    The threads are daemons: an unfinished walk never holds up shutdown.
    """

    def __init__(self, threads: int, backlog: int) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._pending: list[tuple[Callable[[], None], Callable[[], None] | None]] = []
        self._free: int = threads
        self._backlog: int = backlog

    def submit(
        self, work: Callable[[], None], on_drop: Callable[[], None] | None = None
    ) -> None:
        dropped: Callable[[], None] | None = None
        start: bool = False
        with self._lock:
            self._pending.append((work, on_drop))
            if len(self._pending) > self._backlog:
                dropped = self._pending.pop(0)[1]
            if self._free > 0:
                self._free -= 1
                start = True
        if dropped is not None:
            dropped()
        if start:
            threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    self._free += 1
                    return
                work: Callable[[], None] = self._pending.pop()[0]
            try:
                work()
            except Exception:
                traceback.print_exc()


_HOVER: _HoverWorkers = _HoverWorkers(threads=2, backlog=8)
# Shell icons of executables (see TreeExplorer._os_icon). Not `_HOVER`: its
# backlog of 8 would drop most of a screenful of .exe rows, which then keep
# their placeholder until something repaints them. One thread is enough; the
# shell serialises much of the work anyway.
_ICONS: _HoverWorkers = _HoverWorkers(threads=1, backlog=256)


class _OsIconCache:
    """Shell icons per file, shared by every explorer, least recently used out.

    An entry is (signature, icon, faded icon), where the signature is the
    file's (st_mtime_ns, st_size): a rebuilt executable is read again. A
    failure is cached as a None icon, or a file without an icon would be
    re-read on every paint. GUI thread only (it holds `QIcon`s).
    """

    def __init__(self, limit: int) -> None:
        self._limit: int = limit
        self._entries: collections.OrderedDict[
            str, tuple[tuple[int, int], qt.QIcon | None, qt.QIcon | None]
        ] = collections.OrderedDict()

    @staticmethod
    def key(path: str) -> str:
        return components.vcsstatus.path_key(path)

    def lookup(
        self, path: str, signature: tuple[int, int]
    ) -> tuple[bool, qt.QIcon | None]:
        """(known, icon) of *path* at *signature*.

        An entry of another signature is dropped and reported as unknown.
        """
        key: str = self.key(path)
        entry = self._entries.get(key)
        if entry is None:
            return False, None
        if entry[0] != signature:
            del self._entries[key]
            return False, None
        self._entries.move_to_end(key)
        return True, entry[1]

    def store(
        self, path: str, signature: tuple[int, int], icon: qt.QIcon | None
    ) -> None:
        key: str = self.key(path)
        self._entries[key] = (signature, icon, None)
        self._entries.move_to_end(key)
        while len(self._entries) > self._limit:
            self._entries.popitem(last=False)

    def faded(self, path: str, signature: tuple[int, int]) -> qt.QIcon | None:
        """The hidden-row variant of a cached icon, faded once per file."""
        key: str = self.key(path)
        entry = self._entries.get(key)
        if entry is None or entry[0] != signature or entry[1] is None:
            return None
        if entry[2] is None:
            entry = (entry[0], entry[1], functions.change_icon_opacity(entry[1], 0.3))
            self._entries[key] = entry
        return entry[2]

    def clear(self) -> None:
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)


OS_ICON_CACHE_LIMIT: int = 4096
_OS_ICON_CACHE: _OsIconCache = _OsIconCache(OS_ICON_CACHE_LIMIT)


def remove_readonly(func: Any, path: str, excinfo: Any) -> None:
    os.chmod(path, stat.S_IWRITE)
    func(path)


class _PasteCancelled(Exception):
    """Raised inside a copy callback when the user cancels a background paste."""


class PasteJob(NamedTuple):
    """One paste item, fully resolved on the GUI thread before work starts."""

    source: str
    destination: str
    itype: Any
    is_cut: bool
    is_symlink: bool
    name: str


class PasteOutcome(NamedTuple):
    """What the worker did, handed back to the GUI thread when it finishes."""

    pasted: int
    skipped: int
    total: int
    is_cut: bool
    cancelled: bool = False
    error: str | None = None
    # Identifies the explorer that started this paste: other tabs receive the
    # same queued signal but must not report or refresh for someone else's copy.
    owner: object | None = None
    # Jobs that raised. A failing item no longer stops the rest of the paste;
    # its traceback is part of *error*.
    failed: int = 0
    # (source, destination) of every item a cut actually moved. The explorer
    # hands them to 'Tools.relocate_open_paths' so open tabs follow: the
    # file watcher only reports a move into another directory as DELETED.
    moved: tuple[tuple[str, str], ...] = ()


class _DeleteCancelled(Exception):
    """Raised inside delete traversal when the user cancels a background delete."""


class DeleteJob(NamedTuple):
    """One delete item, validated on the GUI thread before work starts."""

    path: str
    itype: Any
    is_symlink: bool
    use_recycle_bin: bool


class DeleteOutcome(NamedTuple):
    """What the delete worker did, handed back to the GUI thread."""

    deleted: int
    total: int
    cancelled: bool = False
    errors: tuple[str, ...] = ()
    deleted_files: tuple[str, ...] = ()
    owner: object | None = None
    # Directories removed whole: files open in editors may live under them.
    deleted_directories: tuple[str, ...] = ()


def _paste_temp_path(path: str) -> str:
    """A unique sibling '.exco-tmp' staging path for *path*."""
    directory: str = os.path.dirname(path)
    base_name: str = os.path.basename(path)
    counter: int = 1
    candidate: str = os.path.join(directory, f"{base_name}.exco-tmp")
    while os.path.lexists(candidate):
        candidate = os.path.join(directory, f"{base_name}.exco-tmp{counter}")
        counter += 1
    return candidate


def _remove_path(path: str) -> bool:
    """Remove whatever is at *path*: a file, a link, a junction or a tree.

    Returns True when a real directory tree was removed (the caller then
    pauses briefly before reusing the name, which Windows needs). A link or
    junction to a directory is removed as a link -- never followed into its
    target, which `shutil.rmtree` refuses anyway.
    """
    is_junction: bool = bool(getattr(os.path, "isjunction", lambda _p: False)(path))
    if os.path.isdir(path) and not os.path.islink(path) and not is_junction:
        shutil.rmtree(path, onerror=remove_readonly)
        return True
    try:
        os.remove(path)
    except OSError:
        if os.path.isdir(path):
            os.rmdir(path)  # a directory symlink or junction on Windows
        else:
            remove_readonly(os.remove, path, None)  # a read-only file
    return False


class _PasteCoordinator(qt.QObject):
    """Owns the shared progress signals and the app-wide operation guard.

    The guard lives here rather than on a ``TreeExplorer`` because a paste
    consumes the clipboard shared by every explorer tab, and a delete uses the
    same footer progress row: only one background operation may run at a time.
    It also outlives a tab, so a worker still running when its tab closes
    releases the guard.
    """

    # Byte counts travel as Python objects: an `int` signal argument is a
    # 32-bit C++ int, which silently wrapped any paste or delete over 2 GiB
    # (6 GiB arrived as done=-2147483648, total=0).
    progress = qt.pyqtSignal(object, object, str, object)
    finished = qt.pyqtSignal(object)
    delete_progress = qt.pyqtSignal(object, object, str, object)
    delete_finished = qt.pyqtSignal(object)

    def __init__(self) -> None:
        super().__init__()
        self.busy: bool = False
        self.lock: threading.Lock = threading.Lock()
        # The running operation, so that quitting can cancel and await it.
        self.worker: threading.Thread | None = None
        self.cancel_event: threading.Event | None = None
        self.operation: str = ""
        # Connected first: the guard is freed before any tab's UI slot runs.
        self.finished.connect(self._on_finished)
        self.delete_finished.connect(self._on_finished)

    def track(
        self, worker: threading.Thread, cancel_event: threading.Event, operation: str
    ) -> None:
        """Remember the operation that now holds the guard."""
        with self.lock:
            self.worker = worker
            self.cancel_event = cancel_event
            self.operation = operation

    def release(self) -> None:
        """Free the guard and forget the operation."""
        with self.lock:
            self.busy = False
            self.worker = None
            self.cancel_event = None
            self.operation = ""

    @qt.pyqtSlot(object)
    def _on_finished(self, _outcome: object) -> None:
        self.release()


_PASTE: _PasteCoordinator = _PasteCoordinator()


def background_operation() -> str | None:
    """'paste' or 'delete' while a tree explorer operation runs, else None."""
    worker: threading.Thread | None = _PASTE.worker
    if worker is None or not worker.is_alive():
        return None
    return _PASTE.operation


def stop_background_operation(timeout: float) -> bool:
    """Cancel the running paste or delete and wait up to *timeout* seconds.

    Called when the application quits: the workers are daemon threads, so
    exiting under one killed it mid-operation -- an overwrite could be cut
    off after the old item was removed and before the staged copy was renamed
    into place, leaving only an '.exco-tmp' item. Cancel is cooperative (it
    is honoured between files), so a single huge file still finishes first;
    True when the worker stopped within *timeout*.
    """
    worker: threading.Thread | None = _PASTE.worker
    cancel_event: threading.Event | None = _PASTE.cancel_event
    if worker is None:
        return True
    if cancel_event is not None:
        cancel_event.set()
    worker.join(timeout)
    return not worker.is_alive()


class _PasteWorker(threading.Thread):
    """Perform the file I/O of a paste off the GUI thread.

    It receives only plain data and the module-level signals: no widget, model
    or clipboard is touched here. Collision dialogs and clipboard access were
    already resolved by the explorer on the GUI thread before it was started.
    """

    def __init__(
        self,
        jobs: list[PasteJob],
        is_cut: bool,
        skipped: int,
        total: int,
        cancel_event: threading.Event,
        owner: object,
    ) -> None:
        super().__init__(daemon=True)
        self.jobs: list[PasteJob] = jobs
        self.is_cut: bool = is_cut
        self.skipped: int = skipped
        self.total: int = total
        self.cancel_event: threading.Event = cancel_event
        self.owner: object = owner
        self.pasted: int = 0
        self.cancelled: bool = False
        self.errors: list[str] = []
        # Items that raised; an error outside any item is not one of them.
        self.failed: int = 0
        self._done: int = 0
        self._size: int = 0
        self._last_report: float = 0.0
        # Bytes per job from the up-front scan; a same-volume move advances
        # the bar by the whole job at once.
        self._sizes: dict[PasteJob, int] = {}
        # (source, destination) of the cut items that were moved completely.
        self.moved: list[tuple[str, str]] = []

    def run(self) -> None:
        try:
            self._size = self._scan_size()
            self._report("", force=True)
            for job in self.jobs:
                if self.cancel_event.is_set():
                    self.cancelled = True
                    break
                try:
                    self._paste_job(job)
                except _PasteCancelled:
                    raise
                except Exception:
                    # One unreadable or locked item no longer abandons the
                    # items after it, as the delete worker already behaved.
                    self.errors.append(traceback.format_exc())
                    self.failed += 1
                    continue
                self.pasted += 1
                if job.is_cut:
                    self.moved.append((job.source, job.destination))
            if not self.cancelled:
                self._report("", force=True)
        except _PasteCancelled:
            self.cancelled = True
        except BaseException:
            # Deliberately broad: this is the top of a worker thread, which
            # must always fall through to emit 'finished' below, or the
            # explorer stays "busy" forever.
            self.errors.append(traceback.format_exc())
        try:
            _PASTE.finished.emit(
                PasteOutcome(
                    pasted=self.pasted,
                    skipped=self.skipped,
                    total=self.total,
                    is_cut=self.is_cut,
                    cancelled=self.cancelled,
                    error="\n".join(self.errors) if self.errors else None,
                    owner=self.owner,
                    failed=self.failed,
                    moved=tuple(self.moved),
                )
            )
        except RuntimeError:
            pass  # no receiver left (only possible during interpreter shutdown)

    def _report(self, name: str, force: bool = False) -> None:
        """Emit progress, at most once per PROGRESS_REPORT_INTERVAL_S unless
        *force* (the first and the final report always go out)."""
        now: float = time.monotonic()
        if not force and now - self._last_report < PROGRESS_REPORT_INTERVAL_S:
            return
        self._last_report = now
        try:
            _PASTE.progress.emit(self._done, self._size, name, self.owner)
        except RuntimeError:
            pass  # no receiver left (only possible during interpreter shutdown)

    def _measure(self, job: PasteJob) -> int:
        """The bytes *job* copies. A cancelled walk returns what it counted."""
        source: str = job.source
        size: int = 0
        if job.is_symlink:
            return 0
        if os.path.isdir(source):
            for root, _dirs, files in os.walk(source, followlinks=False):
                if self.cancel_event.is_set():
                    return size
                for name in files:
                    try:
                        size += os.path.getsize(os.path.join(root, name))
                    except OSError:
                        pass
            return size
        try:
            return os.path.getsize(source)
        except OSError:
            return 0

    def _scan_size(self) -> int:
        """Total bytes to copy, so the bar can show real progress.

        Cancel is honoured inside the walk too: sizing a huge tree can take
        longer than copying a small one. A cancelled scan returns early and
        `run` sees the event before the first job. A cut is not sized here:
        within one volume it is a rename, and walking its whole tree first
        would make an instant move slow; `_paste_job` sizes it only if the
        rename fails and it has to be copied after all.
        """
        total: int = 0
        for job in self.jobs:
            if self.cancel_event.is_set():
                break
            size: int = 0 if job.is_cut else self._measure(job)
            self._sizes[job] = size
            total += size
        return total

    def _progress_copy2(self, source: str, destination: str) -> None:
        """``shutil.copytree`` callback that counts bytes and honours Cancel."""
        if self.cancel_event.is_set():
            raise _PasteCancelled()
        size: int = 0
        try:
            size = os.path.getsize(source)
        except OSError:
            pass
        shutil.copy2(source, destination)
        self._done += size
        self._report(os.path.basename(source))

    def _copy_file(self, source: str, destination: str) -> None:
        """Top-level file copy: the same ``shutil.copy`` the GUI path used."""
        if self.cancel_event.is_set():
            raise _PasteCancelled()
        size: int = 0
        try:
            size = os.path.getsize(source)
        except OSError:
            pass
        shutil.copy(source, destination)
        self._done += size
        self._report(os.path.basename(source))

    @staticmethod
    def _replace_with(temporary: str, destination: str) -> None:
        """Swap the staged *temporary* in for whatever is at *destination*."""
        if _remove_path(destination):
            time.sleep(0.1)  # Windows may still hold the removed tree's name
        os.rename(temporary, destination)

    def _move_job(self, job: PasteJob) -> bool:
        """Carry out a cut as a rename. False when that is not possible.

        A rename is instant on one volume, where copy + delete rewrote every
        byte (a 20 GB folder moved within a drive was copied in full). Across
        volumes `os.rename` raises before anything changes, and the caller
        falls back to copy + delete. An overwrite first renames the source to
        a staging name, so the item being replaced is only removed once the
        move is certain; a failure after that puts the source back.
        """
        if self.cancel_event.is_set():
            raise _PasteCancelled()
        source: str = job.source
        destination: str = job.destination
        if os.path.lexists(destination):
            temporary: str = _paste_temp_path(destination)
            try:
                os.rename(source, temporary)
            except OSError:
                return False
            try:
                self._replace_with(temporary, destination)
            except BaseException:
                # Cleanup, then re-raise: 'BaseException' on purpose, so the
                # move is rolled back even when the operation is interrupted.
                try:
                    os.rename(temporary, source)
                except OSError:
                    pass
                raise
        else:
            try:
                os.rename(source, destination)
            except OSError:
                return False
        self._done += self._sizes.get(job, 0)
        self._report(job.name)
        return True

    def _paste_job(self, job: PasteJob) -> None:
        """Copy (or move) one item, replacing whatever the user chose to
        overwrite at its destination, whatever kind of item that is."""
        if job.is_cut:
            if self._move_job(job):
                return
            # The rename was not possible (another volume): it is a copy now,
            # so it is sized now, and the bar's total grows by it.
            extra: int = self._measure(job)
            self._sizes[job] = extra
            self._size += extra
        source: str = job.source
        destination: str = job.destination
        is_directory: bool = job.itype in (
            TreeExplorer.ItemType.DIRECTORY,
            TreeExplorer.ItemType.BASE_DIRECTORY,
        )
        exists: bool = os.path.lexists(destination)
        temporary: str
        if job.is_symlink:
            target: str = os.readlink(source)
            if exists:
                # Staged: creating a link fails on Windows without Developer
                # Mode, and the item being overwritten must survive that.
                temporary = _paste_temp_path(destination)
                os.symlink(target, temporary, target_is_directory=is_directory)
                self._replace_with(temporary, destination)
            else:
                os.symlink(target, destination, target_is_directory=is_directory)
        elif is_directory:
            if exists:
                # Staged, so the item being overwritten -- a directory, a file
                # or a link of the same name -- survives a failed copy.
                temporary = _paste_temp_path(destination)
                try:
                    shutil.copytree(
                        source, temporary, copy_function=self._progress_copy2
                    )
                except BaseException:
                    # Cleanup, then re-raise: 'BaseException' on purpose, so
                    # the half-made copy is removed even when interrupted.
                    if os.path.isdir(temporary):
                        shutil.rmtree(temporary, onerror=remove_readonly)
                    raise
                self._replace_with(temporary, destination)
            else:
                try:
                    shutil.copytree(
                        source, destination, copy_function=self._progress_copy2
                    )
                except _PasteCancelled:
                    if os.path.isdir(destination):
                        shutil.rmtree(destination, onerror=remove_readonly)
                    raise
        elif exists and (os.path.isdir(destination) or os.path.islink(destination)):
            # shutil.copy onto a directory copies *into* it, and onto a link
            # writes through to the link's target: stage and swap instead.
            temporary = _paste_temp_path(destination)
            try:
                self._copy_file(source, temporary)
            except BaseException:
                # Cleanup, then re-raise: 'BaseException' on purpose, so the
                # half-made copy is removed even when interrupted.
                if os.path.lexists(temporary):
                    os.remove(temporary)
                raise
            self._replace_with(temporary, destination)
        else:
            try:
                self._copy_file(source, destination)
            except _PasteCancelled:
                if os.path.lexists(destination):
                    os.remove(destination)
                raise
        if job.is_cut:
            _remove_path(source)


class _DeleteWorker(threading.Thread):
    """Delete the resolved items off the GUI thread, reporting progress.

    Like ``_PasteWorker`` it receives plain records only: no widget, model or
    clipboard is touched here. Progress is byte based for permanent deletes,
    where files can be removed one at a time; a recycle-bin operation can only
    report after each whole item, since ``send2trash`` is a single call.
    """

    def __init__(
        self,
        jobs: list[DeleteJob],
        cancel_event: threading.Event,
        owner: object,
    ) -> None:
        super().__init__(daemon=True)
        self.jobs: list[DeleteJob] = jobs
        self.cancel_event: threading.Event = cancel_event
        self.owner: object = owner
        self.deleted: int = 0
        self.cancelled: bool = False
        self.errors: list[str] = []
        self.deleted_files: list[str] = []
        self.deleted_directories: list[str] = []
        self._done: int = 0
        self._size: int = 0
        self._last_report: float = 0.0
        # Sizes from the up-front scan, so a recycle-bin delete does not walk
        # each tree a second time just to advance the bar.
        self._sizes: dict[DeleteJob, int] = {}

    def run(self) -> None:
        try:
            self._size = self._scan_size()
            self._report("", force=True)
            for job in self.jobs:
                if self.cancel_event.is_set():
                    self.cancelled = True
                    break
                try:
                    self._delete_job(job)
                except _DeleteCancelled:
                    raise
                except BaseException:
                    # Worker thread: record the failure and go on with the
                    # next item (see the outer handler for why it is broad).
                    self.errors.append(traceback.format_exc())
                    continue
                self.deleted += 1
                if job.itype == TreeExplorer.ItemType.FILE:
                    self.deleted_files.append(job.path)
                else:
                    self.deleted_directories.append(job.path)
            if not self.cancelled:
                self._report("", force=True)
        except _DeleteCancelled:
            self.cancelled = True
        except BaseException:
            # Deliberately broad, as in the paste worker: always reach the
            # 'delete_finished' emit below.
            self.errors.append(traceback.format_exc())
        try:
            _PASTE.delete_finished.emit(
                DeleteOutcome(
                    deleted=self.deleted,
                    total=len(self.jobs),
                    cancelled=self.cancelled,
                    errors=tuple(self.errors),
                    deleted_files=tuple(self.deleted_files),
                    owner=self.owner,
                    deleted_directories=tuple(self.deleted_directories),
                )
            )
        except RuntimeError:
            pass  # no receiver left (only possible during interpreter shutdown)

    def _report(self, name: str, force: bool = False) -> None:
        """Emit progress, at most once per PROGRESS_REPORT_INTERVAL_S unless
        *force* (the first and the final report always go out)."""
        now: float = time.monotonic()
        if not force and now - self._last_report < PROGRESS_REPORT_INTERVAL_S:
            return
        self._last_report = now
        try:
            _PASTE.delete_progress.emit(self._done, self._size, name, self.owner)
        except RuntimeError:
            pass  # no receiver left (only possible during interpreter shutdown)

    def _job_size(self, job: DeleteJob) -> int:
        """The bytes *job* frees, measured once and cached for the bar."""
        cached: int | None = self._sizes.get(job)
        if cached is not None:
            return cached
        size: int = 0
        if job.is_symlink:
            size = 0
        elif os.path.isdir(job.path):
            scanned: tuple[int, bool] | None = _scan_directory_size(
                job.path, self.cancel_event.is_set
            )
            size = scanned[0] if scanned is not None else 0
        else:
            try:
                size = os.path.getsize(job.path)
            except OSError:
                size = 0
        self._sizes[job] = size
        return size

    def _scan_size(self) -> int:
        total: int = 0
        for job in self.jobs:
            if self.cancel_event.is_set():
                break
            total += self._job_size(job)
        return total

    @staticmethod
    def _remove(path: str, remove_function: Any) -> None:
        try:
            remove_function(path)
        except OSError:
            remove_readonly(remove_function, path, None)

    def _delete_tree(self, path: str) -> None:
        """Remove a directory bottom-up, checking Cancel between files."""
        for root, directories, files in os.walk(path, topdown=False, followlinks=False):
            for name in files:
                if self.cancel_event.is_set():
                    raise _DeleteCancelled()
                file_path: str = os.path.join(root, name)
                try:
                    size: int = os.path.getsize(file_path)
                except OSError:
                    size = 0
                self._remove(file_path, os.remove)
                self._done += size
                self._report(os.path.basename(file_path))
            for name in directories:
                if self.cancel_event.is_set():
                    raise _DeleteCancelled()
                directory_path: str = os.path.join(root, name)
                if os.path.islink(directory_path):
                    self._remove(directory_path, os.remove)
                else:
                    self._remove(directory_path, os.rmdir)
        if self.cancel_event.is_set():
            raise _DeleteCancelled()
        self._remove(path, os.rmdir)

    def _delete_job(self, job: DeleteJob) -> None:
        path: str = job.path
        if not os.path.lexists(path):
            return
        if job.use_recycle_bin:
            size: int = self._job_size(job)
            try:
                # send2trash's SHCreateItemFromParsingName fails with
                # E_INVALIDARG on forward-slash paths on Windows.
                send2trash(path.replace("/", os.sep))
            except OSError:
                # send2trash may fail on symlinks; fall back to unlinking the
                # symlink itself, exactly as the old GUI-thread path did.
                if not job.is_symlink:
                    raise
                self._remove(path, os.remove)
            self._done += size
            self._report(os.path.basename(path))
            return
        if job.is_symlink or not os.path.isdir(path):
            size = self._job_size(job)
            self._remove(path, os.remove)
            self._done += size
            self._report(os.path.basename(path))
            return
        self._delete_tree(path)


class TreeTabBase(qt.QWidget):
    """
    Container shared by the tree tabs: a filter bar on top, the tree below.

    The trees used to *be* the tab, which left nowhere to put a filter. A
    QTreeView cannot host a sibling widget - anything added to its layout is
    drawn inside the scroll area, so a bar lands centred over the rows instead
    of above them - so the tab is an ordinary widget holding the bar and the
    view.

    The view keeps everything Qt delivers to the tree (delegate, key release,
    mouse presses), because that is what has to happen on the widget that
    receives the events. The forwarding block below re-implements the view calls
    the handlers already make, so they keep reading the model directly: a filter
    on a QStandardItemModel hides rows in place, so a model index and a view
    index are the same index and there is nothing to translate.

    `findChildren(qt.QTreeView)` therefore finds the view, not the tab.
    """

    # Class variables
    main_form: Any = None
    _parent: qt.QWidget = None  # type: ignore[assignment]
    name: str = ""
    savable: constants.CanSave = constants.CanSave.NO  # type: ignore[assignment]
    tree_menu: Any = None
    internals: components.internals.Internals | None = None
    # Relayed from the view, which is where the events arrive. Kept here
    # because these signals used to live on the tree tab itself.
    key_release_signal = qt.pyqtSignal(str, dict)
    doubleClicked = qt.pyqtSignal(qt.QModelIndex)
    expanded = qt.pyqtSignal(qt.QModelIndex)
    # Set by _assemble()
    tree: qt.QTreeView = None  # type: ignore[assignment]
    filter_bar: Any = None
    row_filter: Any = None
    # Set by a subclass that offers a show/hide button for the filter bar
    filter_toggle: qt.QPushButton | None = None

    def __init__(self, parent: qt.QWidget | None, main_form: Any, name: str) -> None:
        """Initialization"""
        super().__init__(parent)
        self._parent = parent  # type: ignore[assignment]
        self.main_form = main_form
        self.name = name
        self.setFont(settings.get_current_font())

    def _assemble(self, placeholder: str) -> None:
        """Put the filter bar above the tree, in the tab's own layout"""
        self.main_layout: qt.QVBoxLayout = qt.QVBoxLayout()
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(0)
        self.setLayout(self.main_layout)
        self.filter_bar = components.treefilter.TreeFilterBar(self, placeholder)
        self.filter_bar.filter_changed.connect(self.set_filter_text)
        self.filter_bar.focus_in.connect(self.__filter_bar_focus_in)
        self.main_layout.addWidget(self.filter_bar)
        self.main_layout.addWidget(self.tree)
        # Relay the view's own signals, so code that connects to the tab keeps
        # working now that the tree lives inside it.
        self.tree.doubleClicked.connect(self.doubleClicked)
        self.tree.expanded.connect(self.expanded)

    def set_filter_text(self, text: str) -> None:
        """Filter the tree with *text*"""
        self.row_filter.set_filter_text(text)

    def __filter_bar_focus_in(self) -> None:
        """A click on the filter field is focus, so check the indication."""
        self.main_form.view.indication_check()

    def filter_text(self) -> str:
        """The active query, trimmed"""
        return self.row_filter.filter_text()

    def focus_filter(self) -> None:
        """Put the keyboard focus in the filter field, showing the bar first"""
        self.set_filter_bar_visible(True)
        self.filter_bar.focus_filter()

    def clear_filter(self) -> None:
        """Empty the filter field"""
        self.filter_bar.clear_filter()

    def is_filter_bar_visible(self) -> bool:
        """Whether the filter bar is shown"""
        return not self.filter_bar.isHidden()

    def set_filter_bar_visible(self, visible: bool) -> None:
        """Show or hide the filter bar, clearing the query when it is hidden"""
        if visible == self.is_filter_bar_visible():
            return
        field_had_focus = self.filter_bar.filter_edit.hasFocus()
        self.filter_bar.setVisible(visible)
        if not visible:
            # A hidden bar must not keep files out of sight: the query would be
            # invisible and impossible to edit.
            self.clear_filter()
            if field_had_focus:
                self.tree.setFocus()
        self.__sync_filter_toggle(visible)
        self.__update_filter_toggle_tooltip(visible)

    def toggle_filter_bar(self) -> None:
        """Show the filter bar if it is hidden, hide it otherwise"""
        self.set_filter_bar_visible(not self.is_filter_bar_visible())

    def __sync_filter_toggle(self, visible: bool) -> None:
        """Keep a subclass's footer toggle on the same state as the bar"""
        toggle = self.filter_toggle
        if toggle is None or toggle.isChecked() == visible:
            return
        toggle.blockSignals(True)
        try:
            toggle.setChecked(visible)
        finally:
            toggle.blockSignals(False)

    def __update_filter_toggle_tooltip(self, visible: bool) -> None:
        """Make a subclass's footer toggle say what it will do next"""
        toggle = self.filter_toggle
        if toggle is not None:
            toggle.setToolTip(
                "Hide the filter field (Ctrl+Alt+F focuses it)"
                if visible
                else "Show the filter field (Ctrl+Alt+F focuses it)"
            )

    def update_filter_styles(self) -> None:
        """Re-apply the theme to the bar after a theme change"""
        self.filter_bar.apply_theme(settings.get_theme())

    def _model_changed(self, model: qt.QStandardItemModel | None) -> None:
        """Hand the new model to the row filter"""
        self.row_filter.attach(model, self.tree)

    """
    View forwarding
    """

    def setModel(self, model: qt.QAbstractItemModel | None) -> None:
        """Point the view at *model* and let the row filter follow it.

        The filter lives on the tab, so this is the one place that hands a new
        model over: a rebuilt node tree or file listing comes back filtered.
        """
        self.tree.setModel(model)
        if isinstance(model, qt.QStandardItemModel):
            self.row_filter.attach(model, self.tree)
        else:
            # clean_model() hands over None. Letting go here stops the filter
            # from holding model signals on a model nothing shows any more.
            self.row_filter.detach()

    def model(self) -> qt.QAbstractItemModel | None:
        return self.tree.model()

    def header(self) -> qt.QHeaderView:
        return self.tree.header()  # type: ignore[return-value]

    def expand(self, index: qt.QModelIndex) -> None:
        self.tree.expand(index)

    def collapse(self, index: qt.QModelIndex) -> None:
        self.tree.collapse(index)

    def isExpanded(self, index: qt.QModelIndex) -> bool:
        return self.tree.isExpanded(index)

    def expandAll(self) -> None:
        self.tree.expandAll()

    def collapseAll(self) -> None:
        self.tree.collapseAll()

    def scrollTo(
        self,
        index: qt.QModelIndex,
        hint: qt.QAbstractItemView.ScrollHint = qt.QAbstractItemView.ScrollHint.EnsureVisible,
    ) -> None:
        self.tree.scrollTo(index, hint)

    def selectedIndexes(self) -> list[qt.QModelIndex]:
        return self.tree.selectedIndexes()

    def currentIndex(self) -> qt.QModelIndex:
        return self.tree.currentIndex()

    def selectionModel(self) -> qt.QItemSelectionModel | None:
        return self.tree.selectionModel()

    def setCurrentIndex(self, index: qt.QModelIndex) -> None:
        self.tree.setCurrentIndex(index)

    def setSelectionMode(self, mode: qt.QAbstractItemView.SelectionMode) -> None:
        self.tree.setSelectionMode(mode)

    def setSelectionBehavior(
        self, behavior: qt.QAbstractItemView.SelectionBehavior
    ) -> None:
        self.tree.setSelectionBehavior(behavior)

    def setUniformRowHeights(self, uniform: bool) -> None:
        self.tree.setUniformRowHeights(uniform)

    def setAnimated(self, enable: bool) -> None:
        self.tree.setAnimated(enable)

    def setExpandsOnDoubleClick(self, enable: bool) -> None:
        self.tree.setExpandsOnDoubleClick(enable)

    def setObjectName(self, name: str) -> None:  # type: ignore[override]
        # Both halves carry the name: the sheet's rules are written against the
        # tree, and the container is what the tab holds.
        super().setObjectName(name)
        self.tree.setObjectName(name)

    def setIconSize(self, size: qt.QSize) -> None:
        self.tree.setIconSize(size)

    def setEditTriggers(self, triggers: qt.QAbstractItemView.EditTrigger) -> None:
        self.tree.setEditTriggers(triggers)

    def setItemDelegate(self, delegate: qt.QAbstractItemDelegate) -> None:
        self.tree.setItemDelegate(delegate)

    def setItemDelegateForColumn(
        self, column: int, delegate: qt.QAbstractItemDelegate
    ) -> None:
        self.tree.setItemDelegateForColumn(column, delegate)

    def itemDelegate(self) -> qt.QAbstractItemDelegate | None:
        return self.tree.itemDelegate()

    def resizeColumnToContents(self, column: int) -> None:
        self.tree.resizeColumnToContents(column)

    def indexAt(self, position: qt.QPoint) -> qt.QModelIndex:
        return self.tree.indexAt(position)

    def visualRect(self, index: qt.QModelIndex) -> qt.QRect:
        return self.tree.visualRect(index)

    def visualItemRect(self, item: qt.QTreeWidgetItem) -> qt.QRect:
        return self.tree.visualItemRect(item)  # type: ignore[attr-defined]

    def setSelection(
        self,
        selection: qt.QItemSelection,
        command: qt.QItemSelectionModel.SelectionFlag,
    ) -> None:
        self.tree.setSelection(selection, command)  # type: ignore[arg-type]

    def edit(self, index: qt.QModelIndex) -> None:
        self.tree.edit(index)

    def clearSelection(self) -> None:
        self.tree.clearSelection()

    def setFocus(
        self, reason: qt.Qt.FocusReason = qt.Qt.FocusReason.OtherFocusReason
    ) -> None:
        self.tree.setFocus(reason)

    def setFocusPolicy(self, policy: qt.Qt.FocusPolicy) -> None:
        self.tree.setFocusPolicy(policy)

    def setStyleSheet(self, style: str) -> None:  # type: ignore[override]
        super().setStyleSheet(style)
        self.tree.setStyleSheet(style)

    def setEnabled(self, enabled: bool) -> None:
        super().setEnabled(enabled)
        self.tree.setEnabled(enabled)

    def setFont(self, font: qt.QFont) -> None:
        super().setFont(font)
        if self.tree is not None:
            self.tree.setFont(font)

    def viewport(self) -> qt.QWidget:
        return self.tree.viewport()  # type: ignore[return-value]

    def horizontalScrollBar(self) -> qt.QScrollBar:
        return self.tree.horizontalScrollBar()  # type: ignore[return-value]

    def verticalScrollBar(self) -> qt.QScrollBar:
        return self.tree.verticalScrollBar()  # type: ignore[return-value]

    def scrollPosition(self) -> qt.QPoint:
        return self.tree.scrollPosition()  # type: ignore[attr-defined]

    def setScrollPosition(self, position: qt.QPoint) -> None:
        self.tree.setScrollPosition(position)  # type: ignore[attr-defined]

    def horizontalScrollbarAction(self, action: int) -> None:
        self.tree.horizontalScrollbarAction(action)


class TreeViewBase(qt.QTreeView):
    """
    The view half of a tree tab: the behaviour Qt delivers to the tree itself.

    A plain widget has no rows, so the scroll area, the delegate, the key
    release bookkeeping and the mouse presses all belong here. The container
    forwards the rest.
    """

    # Custom item delegate
    class CustomItemDelegate(qt.QStyledItemDelegate):
        def helpEvent(
            self,
            event: qt.QHelpEvent | None,
            view: qt.QAbstractItemView | None,
            option: qt.QStyleOptionViewItem,
            index: qt.QModelIndex,
        ) -> bool:
            # The explorer tooltips are resolved lazily per row (the recursive
            # directory size lives on a worker thread), so the container tab
            # answers the tooltip request instead of the item having one set.
            # Tabs without a resolver (the node tree, the sessions tree) keep
            # the default QStyledItemDelegate behaviour.
            if event is not None and view is not None and view.parent() is not None:
                if event.type() == qt.QEvent.Type.ToolTip:
                    resolve = getattr(view.parent(), "_resolve_item_tooltip", None)
                    if resolve is not None:
                        model: qt.QAbstractItemModel | None = index.model()
                        item: qt.QStandardItem | None = (
                            model.itemFromIndex(index)
                            if isinstance(model, qt.QStandardItemModel)
                            else None
                        )
                        if item is not None:
                            text: str | None = resolve(item, event.globalPos())
                            if text is not None:
                                qt.QToolTip.showText(event.globalPos(), text, view)
                                return True
            return super().helpEvent(event, view, option, index)

        def initStyleOption(  # type: ignore[override]
            self,
            option: qt.QStyleOptionViewItem,
            index: qt.QModelIndex,
        ) -> None:
            super().initStyleOption(option, index)
            # A tab that offers `_vcs_decoration` (the explorer) tints a row
            # and suffixes its state letter, and one that offers `_os_icon`
            # paints an executable with its shell icon. This is done here, on
            # the option, and never in the model: a model write raises
            # itemChanged, which the explorer reads as a rename. sizeHint()
            # goes through this too, so the painted width and the scroll
            # range agree.
            view: qt.QWidget | None = option.widget  # type: ignore[assignment]
            tab: Any = view.parent() if view is not None else None
            os_icon: Any = getattr(tab, "_os_icon", None)
            decorate: Any = getattr(tab, "_vcs_decoration", None)
            if os_icon is None and decorate is None:
                return
            model: qt.QAbstractItemModel | None = index.model()
            if not isinstance(model, qt.QStandardItemModel):
                return
            item: qt.QStandardItem | None = model.itemFromIndex(index)
            if item is None:
                return
            if os_icon is not None:
                icon: qt.QIcon | None = os_icon(item)
                if icon is not None:
                    option.icon = icon
                    option.features |= (
                        qt.QStyleOptionViewItem.ViewItemFeature.HasDecoration
                    )
            if decorate is None:
                return
            decoration: tuple[str, qt.QColor] | None = decorate(item)
            if decoration is None:
                return
            letter, color = decoration
            if letter:
                option.text = f"{option.text}  {letter}"
            palette: qt.QPalette = option.palette
            palette.setColor(qt.QPalette.ColorRole.Text, color)
            palette.setColor(qt.QPalette.ColorRole.HighlightedText, color)
            option.palette = palette

        def createEditor(
            self,
            parent: qt.QWidget,  # type: ignore[override]
            option: qt.QStyleOptionViewItem,
            index: qt.QModelIndex,
        ) -> qt.QWidget:
            editor = qt.QLineEdit(parent)
            editor.setStyleSheet(StyleSheetLineEdit.standard())
            return editor

        def setEditorData(self, editor: qt.QWidget, index: qt.QModelIndex) -> None:  # type: ignore[override]
            editor.setText(index.data())  # type: ignore[attr-defined]

        def setModelData(
            self,
            editor: qt.QWidget,  # type: ignore[override]
            model: qt.QAbstractItemModel,  # type: ignore[override]
            index: qt.QModelIndex,
        ) -> None:
            model.setData(index, editor.text())  # type: ignore[attr-defined]

    # Signals
    key_release_signal = qt.pyqtSignal(str, dict)

    # Class variables
    main_form: Any = None
    _parent: qt.QWidget = None  # type: ignore[assignment]
    name: str = ""
    key_release_lock: bool = False
    default_menu_font: qt.QFont | None = None
    # Set by the container: what to do about a press and a key release.
    pressed_handler: Any = None
    key_release_handler: Any = None
    # Set by the container: what to do when an editor commits or closes.
    # These are the view's own virtual slots -- the tab is an ordinary widget
    # holding the view, so overriding them there would never be called.
    commit_handler: Any = None
    editor_closed_handler: Any = None

    def mousePressEvent(self, event: qt.QMouseEvent) -> None:  # type: ignore[override]
        """Forwarded to the tab, which owns the focus and save bookkeeping"""
        super().mousePressEvent(event)
        if self.pressed_handler is not None:
            self.pressed_handler(event)

    def commitData(self, editor: qt.QWidget) -> None:  # type: ignore[override]
        """Forwarded to the tab before the delegate writes the model."""
        if self.commit_handler is not None:
            self.commit_handler(editor)
        return super().commitData(editor)

    def closeEditor(self, *args: Any) -> None:
        """Forwarded to the tab before Qt reverts or destroys the editor."""
        if self.editor_closed_handler is not None:
            self.editor_closed_handler(args[0])
        return super().closeEditor(*args)

    def eventFilter(self, object: qt.QObject, event: qt.QEvent) -> bool:  # type: ignore[override]
        if not self.key_release_lock:
            # Check for keyboard releases
            if event.type() == qt.QEvent.Type.KeyRelease:
                key = data.keys[event.key()]  # type: ignore[attr-defined]
                modifiers = event.modifiers()  # type: ignore[attr-defined]
                modifier_shift = (
                    modifiers & qt.Qt.KeyboardModifier.ShiftModifier
                ) == qt.Qt.KeyboardModifier.ShiftModifier
                modifier_control = (
                    modifiers & qt.Qt.KeyboardModifier.ControlModifier
                ) == qt.Qt.KeyboardModifier.ControlModifier
                modifier_alt = (
                    modifiers & qt.Qt.KeyboardModifier.AltModifier
                ) == qt.Qt.KeyboardModifier.AltModifier
                modifier_meta = (
                    modifiers & qt.Qt.KeyboardModifier.MetaModifier
                ) == qt.Qt.KeyboardModifier.MetaModifier
                modifier_keypad = (
                    modifiers & qt.Qt.KeyboardModifier.KeypadModifier
                ) == qt.Qt.KeyboardModifier.KeypadModifier
                modifier_dict = {
                    "shift": modifier_shift,
                    "control": modifier_control,
                    "alt": modifier_alt,
                    "meta": modifier_meta,
                    "keypad": modifier_keypad,
                }
                # Emit a signal for a keyrelease
                self.key_release_signal.emit(key, modifier_dict)
                if self.key_release_handler is not None:
                    self.key_release_handler(key, modifier_dict)

        return super().eventFilter(object, event)

    def lock_key_release(self) -> None:
        """Stop emitting key releases while a modal child is up"""
        self.key_release_lock = True

    def unlock_key_release(self) -> None:
        """Resume emitting key releases"""
        self.key_release_lock = False


# Rows built per event-loop pass when a found-files tree is constructed on
# the GUI thread (TreeDisplay._add_items_to_tree).
ITEMS_BUILD_CHUNK: int = 2000


class Directory:
    """
    Object for holding directory/file information when building directory trees
    """

    item: qt.QStandardItem
    directories: dict[str, "Directory"]
    files: dict[str, qt.QStandardItem]

    def __init__(self, input_item: qt.QStandardItem) -> None:
        """Initialization"""
        self.item = input_item
        self.directories = {}
        self.files = {}

    def add_directory(self, dir_name: str, dir_item: qt.QStandardItem) -> "Directory":
        # Create a new instance of Directory class using the __class__ dunder method
        new_directory = self.__class__(dir_item)
        # Add the new directory to the dictionary
        self.directories[dir_name] = new_directory
        # Add the new directory item to the parent(self)
        self.item.appendRow(dir_item)
        # Return the directory object reference
        return new_directory

    def add_file(self, file_name: str, file_item: qt.QStandardItem) -> None:
        self.files[file_name] = file_item
        # Add the new file item to the parent(self)
        self.item.appendRow(file_item)


class TreeDisplay(TreeTabBase):
    # Class variables
    parent: qt.QWidget = None  # type: ignore[assignment]
    main_form: Any = None
    name: str = ""
    savable: constants.CanSave = constants.CanSave.NO  # type: ignore[assignment]
    current_icon: qt.QIcon | None = None
    internals: components.internals.Internals | None = None
    tree_display_type: constants.TreeDisplayType | None = None
    tree_menu: Any = None
    bound_tab: Any = None
    worker_thread: qt.QThread | None = None
    open_in_explorer_text: str = "Open in explorer"
    # Identifies the found-files build in progress; replaced (or cleared with
    # the model) to stop an older chunked build.
    _items_build_token: object | None = None
    # Attributes specific to the display data
    bound_node_tab: Any = None
    # Node icons
    node_icons: dict[str, qt.QIcon]
    folder_icon: qt.QIcon
    goto_icon: qt.QIcon
    python_icon: qt.QIcon
    nim_icon: qt.QIcon
    c_icon: qt.QIcon
    cpp_icon: qt.QIcon

    def __del__(self) -> None:
        try:
            # Clean up the tree model
            try:
                self.clean_model()
            except Exception:
                pass
            # Disconnect signals
            try:
                self.doubleClicked.disconnect()
                self.expanded.disconnect()
            except Exception:
                pass
            # Let go of the rows the filter hid
            try:
                self.row_filter.detach()
            except Exception:
                pass
            # Clean up the file watcher
            try:
                self.__file_watcher.directoryChanged.disconnect()
                watched = self.__file_watcher.directories()
                if watched:
                    self.__file_watcher.removePaths(watched)
            except Exception:
                pass
            # Clean up main references
            self.main_form.node_tree_tab = None
            self._parent = None  # type: ignore[assignment]
            self.main_form = None
            self.internals = None
            self.bound_tab = None
            if self.tree_menu is not None:
                self.tree_menu.setParent(None)
                self.tree_menu = None
            if self.worker_thread is not None:
                self.worker_thread.stop()  # type: ignore[attr-defined]
                self.worker_thread.wait()
                self.worker_thread.quit()
                self.worker_thread = None
            # Clean up self
            self.setParent(None)
            self.deleteLater()
        except Exception:
            pass

    def parent_destroyed(self, event: qt.QEvent) -> None:
        # Connect the bound tab 'destroy' signal to this function
        # for automatic closing of this tree widget
        if self._parent is not None:
            self._parent.close_tab(self)  # type: ignore[attr-defined]

    def __init__(self, parent: qt.QWidget | None = None, main_form: Any = None) -> None:
        """Initialization"""
        # Initialize the superclass: the filter bar and the tree it filters
        super().__init__(parent, main_form, "Tree display")
        # Initialize components
        self.internals = components.internals.Internals(
            parent=parent, tab_widget=parent
        )
        # The tree, and the filter bar above it
        self.tree = TreeViewBase(self)
        self.tree.main_form = main_form
        self.tree._parent = parent  # type: ignore[assignment]
        self.tree.name = self.name
        self.tree.key_release_lock = False
        self._assemble("Filter nodes")
        # The rows are hidden in place, so a model index is a view index
        self.row_filter = components.treefilter.HiddenRowFilter(self, None)
        # Disable node expansion on double click
        self.setExpandsOnDoubleClick(False)
        # Connect the click and doubleclick signal
        self.doubleClicked.connect(self.__item_double_click)
        #        self.clicked.connect(self._item_click)
        # Connect the doubleclick signal
        self.expanded.connect(self._check_contents)
        # Initialize the icons
        # Node icons
        self.node_icons = {
            "module": functions.create_icon("various/node_module.png"),
            "import": functions.create_icon("various/node_module.png"),
            "function": functions.create_icon("various/node_procedure.png"),
            "procedure": functions.create_icon("various/node_procedure.png"),
            "proc": functions.create_icon("various/node_procedure.png"),
            "func": functions.create_icon("various/node_procedure.png"),
            "method": functions.create_icon("various/node_method.png"),
            "getter": functions.create_icon("various/node_method.png"),
            "property": functions.create_icon("various/node_method.png"),
            "var": functions.create_icon("various/node_variable.png"),
            "let": functions.create_icon("various/node_variable.png"),
            "variable": functions.create_icon("various/node_variable.png"),
            "alias": functions.create_icon("various/node_alias.png"),
            "externvar": functions.create_icon("various/node_variable.png"),
            "prototype": functions.create_icon("various/node_function.png"),
            "typedef": functions.create_icon("various/node_type.png"),
            "struct": functions.create_icon("various/node_type.png"),
            "enum": functions.create_icon("various/node_type.png"),
            "union": functions.create_icon("various/node_type.png"),
            "type": functions.create_icon("various/node_type.png"),
            "constant": functions.create_icon("various/node_const.png"),
            "const": functions.create_icon("various/node_const.png"),
            "enumerator": functions.create_icon("various/node_const.png"),
            "include": functions.create_icon("various/node_module.png"),
            "define": functions.create_icon("various/node_macro.png"),
            "pragma": functions.create_icon("various/node_pragma.png"),
            "undef": functions.create_icon("various/node_macro.png"),
            "error": functions.create_icon("various/node_macro.png"),
            "macro": functions.create_icon("various/node_macro.png"),
            "member": functions.create_icon("various/node_method.png"),
            "converter": functions.create_icon("various/node_converter.png"),
            "namespace": functions.create_icon("various/node_namespace.png"),
            "template": functions.create_icon("various/node_template.png"),
            "class": functions.create_icon("various/node_class.png"),
            "iterator": functions.create_icon("various/node_iterator.png"),
            "nothing": functions.create_icon("various/node_unknown.png"),
            "unknown": functions.create_icon("various/node_unknown.png"),
        }
        self.python_icon = functions.create_icon("language_icons/python-original.svg")
        self.nim_icon = functions.create_icon("language_icons/nim-original.svg")
        self.c_icon = functions.create_icon("language_icons/c-original.svg")
        self.cpp_icon = functions.create_icon("language_icons/cplusplus-original.svg")
        # File searching icons
        self.file_icon = functions.create_icon("tango_icons/file.png")
        self.folder_icon = functions.create_icon("tango_icons/folder.png")
        self.goto_icon = functions.create_icon("tango_icons/edit-goto.png")

        # Install event filter. The key releases arrive at the view, so the
        # filter is installed on the view as well.
        self.tree.installEventFilter(self.tree)
        # Set the item delegate
        self.tree.setItemDelegate(TreeViewBase.CustomItemDelegate())
        # Presses are delivered to the view, and the handler needs the tab's
        # references.
        self.tree.pressed_handler = self._on_mouse_pressed

        # Set the icon size for every node
        self.update_icon_size()

        # File system watcher for auto-refresh
        self._current_directory = None
        self._dir_watch_timer: qt.QTimer | None = None
        # When the last watcher refresh started (time.monotonic), for the
        # minimum interval between refreshes (see __directory_changed).
        self._last_dir_refresh: float = 0.0
        self.__file_watcher = qt.QFileSystemWatcher(self)
        self.__file_watcher.directoryChanged.connect(self.__directory_changed)
        # Let go of the watch while Ex.Co. renames an ancestor directory
        # (see components/watchrelease.py).
        components.watchrelease.register(self)

    def release_watches_under(self, path: str) -> list[str]:
        """Stop watching the shown directory if it lies on or below *path*."""
        return components.watchrelease.release_qt_watcher(self.__file_watcher, path)

    def restore_watches(self, directories: list[str]) -> None:
        components.watchrelease.restore_qt_watcher(self.__file_watcher, directories)

    def update_icon_size(self) -> None:
        self.setIconSize(
            functions.create_size(
                settings.get("tree_display_icon_size"),
                settings.get("tree_display_icon_size"),
            )
        )

    def __directory_changed(self, path: str) -> None:
        """Arrange one refresh for the changes seen so far.

        Same policy as TreeExplorer.__schedule_watch_reload: a pending
        refresh already covers a new event, so the timer is never restarted,
        and refreshes are at least WATCH_RELOAD_MIN_INTERVAL_MS apart. The
        timer used to be stopped and restarted on every event, so a directory
        that kept changing (a build writing its output) postponed the refresh
        for as long as the stream lasted -- and each refresh is a full
        recursive walk of the tree.

        Only the top directory is watched (QFileSystemWatcher is not
        recursive), so a change deeper in the shown tree does not refresh it.
        """
        if self._current_directory is None:
            return
        if self._dir_watch_timer is None:
            self._dir_watch_timer = qt.QTimer(self)
            self._dir_watch_timer.setSingleShot(True)
            self._dir_watch_timer.timeout.connect(self.__refresh_directory)
        if self._dir_watch_timer.isActive():
            return
        since_last_ms: float = (time.monotonic() - self._last_dir_refresh) * 1000
        delay: int = max(
            WATCH_RELOAD_DEBOUNCE_MS,
            int(WATCH_RELOAD_MIN_INTERVAL_MS - since_last_ms),
        )
        self._dir_watch_timer.start(delay)

    def __refresh_directory(self) -> None:
        """Re-display the current directory after a filesystem change."""
        if self._current_directory is not None:
            self._last_dir_refresh = time.monotonic()
            self.display_directory_tree(self._current_directory)

    def get_node_icon(self, icon_name: str) -> qt.QIcon:
        if icon_name in self.node_icons.keys():
            return self.node_icons[icon_name]
        else:
            return self.node_icons["unknown"]

    def setFocus(
        self, reason: qt.Qt.FocusReason = qt.Qt.FocusReason.OtherFocusReason
    ) -> None:
        """Overridden focus event"""
        # Execute the supeclass focus function
        super().setFocus(reason)
        # Check indication
        self.main_form.view.indication_check()

    def _on_mouse_pressed(self, event: qt.QMouseEvent) -> None:
        """Bookkeeping for a press on the tree, called from the view.

        The view calls super() on itself first, so this must not: it would go
        to the tab, which is a plain widget and never sees the press.
        """
        # Set the focus
        self.setFocus()
        # Set the last focused widget to the parent basic widget
        self.main_form.last_focused_widget = self._parent
        # Set Save/SaveAs buttons in the menubar
        self._parent._set_save_status()  # type: ignore[attr-defined]
        # Get the index of the clicked item and execute the item's procedure
        if event.button() == qt.Qt.MouseButton.RightButton:
            index = self.indexAt(event.pos())
            self._item_click(index)
        # Reset the click&drag context menu action
        components.actionfilter.ActionFilter.clear_action()

    def _item_click(self, model_index: qt.QModelIndex) -> None:
        if self.tree_display_type == constants.TreeDisplayType.FILES:
            item = self.model().itemFromIndex(model_index)  # type: ignore[union-attr]
            if hasattr(item, "is_dir") == True or hasattr(item, "is_base") == True:

                def update_cwd() -> None:
                    self.main_form.set_cwd(item.full_name)

                cursor = qt.QCursor.pos()

                if self.tree_menu is not None:
                    self.tree_menu.setParent(None)
                    self.tree_menu = None

                self.tree_menu = Menu(self)

                # Open path in explorer
                open_in_explorer_action = qt.QAction(self.open_in_explorer_text, self)

                def open_in_explorer() -> None:
                    path = item.full_name
                    try:
                        result = functions.open_item_in_explorer(path)
                    except Exception:
                        result = False
                    if result == False:
                        self.main_form.display.repl_display_error(
                            "Error opening path in explorer: {}".format(path)
                        )

                open_in_explorer_action.setIcon(
                    functions.create_icon("tango_icons/document-open.png")
                )
                open_in_explorer_action.triggered.connect(open_in_explorer)
                self.tree_menu.addAction(open_in_explorer_action)

                # Open in terminal
                item_full_name = getattr(item, "full_name", None)
                if item_full_name is not None:
                    terminal_path = functions.resolve_terminal_directory(
                        item_full_name, True
                    )

                    def open_in_terminal() -> None:
                        self.main_form.open_terminal_in_directory(
                            terminal_path, self._parent
                        )

                    open_in_terminal_action = qt.QAction("Open in Terminal", self)
                    open_in_terminal_action.setIcon(
                        functions.create_icon("tango_icons/utilities-terminal.png")
                    )
                    open_in_terminal_action.triggered.connect(open_in_terminal)
                    self.tree_menu.addAction(open_in_terminal_action)

                    # Open in external terminal
                    def open_in_external_terminal() -> None:
                        self.main_form.open_external_terminal(terminal_path)

                    open_in_external_terminal_action = qt.QAction(
                        "Open in External Terminal", self
                    )
                    open_in_external_terminal_action.setIcon(
                        functions.create_icon("tango_icons/utilities-terminal.png")
                    )
                    open_in_external_terminal_action.triggered.connect(
                        open_in_external_terminal
                    )
                    self.tree_menu.addAction(open_in_external_terminal_action)
                    self.tree_menu.addSeparator()

                # Clipboard copy name
                clipboard_copy_action = qt.QAction(
                    "Copy directory name to clipboard", self
                )

                def clipboard_copy() -> None:
                    cb = data.application.clipboard()
                    cb.clear(mode=cb.Mode.Clipboard)
                    cb.setText(item.text(), mode=cb.Mode.Clipboard)

                clipboard_copy_action.setIcon(
                    functions.create_icon("tango_icons/edit-copy.png")
                )
                clipboard_copy_action.triggered.connect(clipboard_copy)
                self.tree_menu.addAction(clipboard_copy_action)
                # Clipboard copy path
                clipboard_copy_path_action = qt.QAction(
                    "Copy directory path to clipboard", self
                )

                def clipboard_copy() -> None:
                    cb = data.application.clipboard()
                    cb.clear(mode=cb.Mode.Clipboard)
                    cb.setText(item.full_name, mode=cb.Mode.Clipboard)

                clipboard_copy_path_action.setIcon(
                    functions.create_icon("tango_icons/edit-copy.png")
                )
                clipboard_copy_path_action.triggered.connect(clipboard_copy)
                self.tree_menu.addAction(clipboard_copy_path_action)
                self.tree_menu.addSeparator()

                # Update CWD
                action_update_cwd = qt.QAction("Update CWD", self.tree_menu)
                action_update_cwd.triggered.connect(update_cwd)
                icon = functions.create_icon("tango_icons/update-cwd.png")
                action_update_cwd.setIcon(icon)
                self.tree_menu.addAction(action_update_cwd)

                if hasattr(item, "is_base") == True:

                    def update_to_parent() -> None:
                        parent_directory = os.path.abspath(
                            os.path.join(item.full_name, os.pardir)
                        )
                        self.main_form.set_cwd(parent_directory)

                    action_update_to_parent = qt.QAction(
                        "Update CWD to parent", self.tree_menu
                    )
                    action_update_to_parent.triggered.connect(update_to_parent)
                    icon = functions.create_icon("tango_icons/update-cwd.png")
                    action_update_to_parent.setIcon(icon)
                    self.tree_menu.addAction(action_update_to_parent)
                    self.tree_menu.addSeparator()

                    def one_dir_up() -> None:
                        def func() -> None:
                            parent_directory = os.path.abspath(
                                os.path.join(item.full_name, os.pardir)
                            )
                            self.main_form.display.show_directory_tree(parent_directory)

                        qt.QTimer.singleShot(250, func)

                    action_one_dir_up = qt.QAction(
                        "One directory up ..", self.tree_menu
                    )
                    action_one_dir_up.triggered.connect(one_dir_up)
                    icon = functions.create_icon("tango_icons/one-dir-up.png")
                    action_one_dir_up.setIcon(icon)
                    self.tree_menu.addAction(action_one_dir_up)
                self.tree_menu.popup(cursor)
            elif hasattr(item, "full_name") == True:

                def open_file() -> None:
                    self.main_form.open_file(item.full_name)

                cursor = qt.QCursor.pos()

                if self.tree_menu is not None:
                    self.tree_menu.setParent(None)
                    self.tree_menu = None

                self.tree_menu = Menu(self)
                # Open in Ex.Co.
                action_open_file = qt.QAction("Open", self.tree_menu)
                action_open_file.triggered.connect(open_file)
                icon = functions.create_icon("tango_icons/document-open.png")
                action_open_file.setIcon(icon)
                self.tree_menu.addAction(action_open_file)

                # Open with system
                def open_system() -> None:
                    try:
                        if data.platform == "Windows":
                            os.startfile(item.full_name)
                        else:
                            subprocess.Popen(["xdg-open", item.full_name])
                    except Exception:
                        self.main_form.display.repl_display_error(
                            traceback.format_exc()
                        )

                action_open = qt.QAction("Open with system", self.tree_menu)
                action_open.triggered.connect(open_system)
                icon = functions.create_icon("tango_icons/open-with-default-app.png")
                action_open.setIcon(icon)
                self.tree_menu.addAction(action_open)

                # Open in Hex-View
                def open_hex() -> None:
                    if item.attributes.itype == TreeExplorer.ItemType.FILE:
                        file_path = item.attributes.path
                        self.open_file_hex_signal.emit(file_path)  # type: ignore[attr-defined]
                    else:
                        self.main_form.display.repl_display_error(
                            "Item of type '{}' cannot be opened in the Hex-View!".format(
                                item.attributes.itype
                            )
                        )

                action_open_hex = qt.QAction("Open with Hex-View", self.tree_menu)
                action_open_hex.triggered.connect(open_hex)
                icon = functions.create_icon("various/node_template.png")
                action_open_hex.setIcon(icon)
                self.tree_menu.addAction(action_open_hex)

                # Open with Markdown Viewer (only for markdown documents)
                if functions.get_file_type(item.full_name) == "markdown":

                    def open_markdown() -> None:
                        if hasattr(item.attributes, "itype"):
                            if item.attributes.itype == TreeExplorer.ItemType.FILE:
                                file_path = item.attributes.path
                                self.open_file_markdown_signal.emit(file_path)  # type: ignore[attr-defined]
                            else:
                                self.main_form.display.repl_display_error(
                                    "Item of type '{}' cannot be opened in the Markdown Viewer!".format(
                                        item.attributes.itype
                                    )
                                )
                        else:
                            self.open_file_markdown_signal.emit(item.full_name)  # type: ignore[attr-defined]

                    action_open_markdown = qt.QAction(
                        "Open with Markdown Viewer", self.tree_menu
                    )
                    action_open_markdown.triggered.connect(open_markdown)
                    icon = functions.create_icon("language_icons/markdown-original.svg")
                    action_open_markdown.setIcon(icon)
                    self.tree_menu.addAction(action_open_markdown)

                # Open path in explorer
                open_in_explorer_action = qt.QAction(self.open_in_explorer_text, self)

                def open_in_explorer() -> None:
                    path = item.full_name
                    try:
                        result = functions.open_item_in_explorer(path)
                    except Exception:
                        result = False
                    if result == False:
                        self.main_form.display.repl_display_error(
                            "Error opening path in explorer: {}".format(path)
                        )

                open_in_explorer_action.setIcon(
                    functions.create_icon("tango_icons/document-open.png")
                )
                open_in_explorer_action.triggered.connect(open_in_explorer)
                self.tree_menu.addAction(open_in_explorer_action)

                # Open in terminal
                terminal_path = functions.resolve_terminal_directory(
                    item.full_name, False
                )

                def open_in_terminal() -> None:
                    self.main_form.open_terminal_in_directory(
                        terminal_path, self._parent
                    )

                open_in_terminal_action = qt.QAction("Open in Terminal", self)
                open_in_terminal_action.setIcon(
                    functions.create_icon("tango_icons/utilities-terminal.png")
                )
                open_in_terminal_action.triggered.connect(open_in_terminal)
                self.tree_menu.addAction(open_in_terminal_action)

                # Open in external terminal
                def open_in_external_terminal() -> None:
                    self.main_form.open_external_terminal(terminal_path)

                open_in_external_terminal_action = qt.QAction(
                    "Open in External Terminal", self
                )
                open_in_external_terminal_action.setIcon(
                    functions.create_icon("tango_icons/utilities-terminal.png")
                )
                open_in_external_terminal_action.triggered.connect(
                    open_in_external_terminal
                )
                self.tree_menu.addAction(open_in_external_terminal_action)
                self.tree_menu.addSeparator()

                # Copy name to clipboard
                clipboard_copy_action = qt.QAction("Copy file name to clipboard", self)

                def clipboard_copy() -> None:
                    cb = data.application.clipboard()
                    cb.clear(mode=cb.Mode.Clipboard)
                    cb.setText(item.text(), mode=cb.Mode.Clipboard)

                clipboard_copy_action.setIcon(
                    functions.create_icon("tango_icons/edit-copy.png")
                )
                clipboard_copy_action.triggered.connect(clipboard_copy)
                self.tree_menu.addAction(clipboard_copy_action)
                # Clipboard copy path
                clipboard_copy_path_action = qt.QAction(
                    "Copy file path to clipboard", self
                )

                def clipboard_copy() -> None:
                    cb = data.application.clipboard()
                    cb.clear(mode=cb.Mode.Clipboard)
                    cb.setText(item.full_name, mode=cb.Mode.Clipboard)

                clipboard_copy_path_action.setIcon(
                    functions.create_icon("tango_icons/edit-copy.png")
                )
                clipboard_copy_path_action.triggered.connect(clipboard_copy)
                self.tree_menu.addAction(clipboard_copy_path_action)
                self.tree_menu.addSeparator()

                def update_to_parent() -> None:
                    directory = os.path.dirname(item.full_name)
                    self.main_form.set_cwd(directory)

                action_update_to_parent = qt.QAction("Update CWD", self.tree_menu)
                action_update_to_parent.triggered.connect(update_to_parent)
                icon = functions.create_icon("tango_icons/update-cwd.png")
                action_update_to_parent.setIcon(icon)
                self.tree_menu.addAction(action_update_to_parent)
                self.tree_menu.popup(cursor)

        elif self.tree_display_type == constants.TreeDisplayType.NODES:

            def goto_item() -> None:
                # Parse the node
                self._node_item_parse(item)

            def copy_node_to_clipboard() -> None:
                try:
                    cb = data.application.clipboard()
                    cb.clear(mode=cb.Mode.Clipboard)
                    cb.setText(item_text.split()[0], mode=cb.Mode.Clipboard)
                except Exception:
                    pass

            def open_document() -> None:
                # Focus the bound tab in its parent window
                self.bound_tab._parent.setCurrentWidget(self.bound_tab)

            item = self.model().itemFromIndex(model_index)  # type: ignore[union-attr]
            if item == None:
                return
            item_text = item.text()
            cursor = qt.QCursor.pos()

            if self.tree_menu is not None:
                self.tree_menu.setParent(None)
                self.tree_menu = None

            self.tree_menu = Menu(self)

            show_menu = True
            if hasattr(item, "line_number") == True or "line:" in item_text:
                action_goto_line = qt.QAction("Goto node item", self.tree_menu)
                action_goto_line.triggered.connect(goto_item)
                icon = functions.create_icon("tango_icons/edit-goto.png")
                action_goto_line.setIcon(icon)
                self.tree_menu.addAction(action_goto_line)
                action_copy = qt.QAction("Copy name", self.tree_menu)
                action_copy.triggered.connect(copy_node_to_clipboard)
                icon = functions.create_icon("tango_icons/edit-copy.png")
                action_copy.setIcon(icon)
                self.tree_menu.addAction(action_copy)
            elif "DOCUMENT" in item_text:
                action_open = qt.QAction("Focus document", self.tree_menu)
                action_open.triggered.connect(open_document)
                icon = functions.create_icon("tango_icons/document-open.png")
                action_open.setIcon(icon)
                self.tree_menu.addAction(action_open)
            else:
                show_menu = False

            if show_menu:
                self.tree_menu.popup(cursor)

    def __item_double_click(self, model_index: qt.QModelIndex) -> None:
        """
        Function connected to the doubleClicked signal of the tree display
        """
        # Use the item text according to the tree display type
        if self.tree_display_type == constants.TreeDisplayType.NODES:
            # Get the text of the double clicked item
            item = self.model().itemFromIndex(model_index)  # type: ignore[union-attr]
            self._node_item_parse(item)
        elif self.tree_display_type == constants.TreeDisplayType.FILES:
            # Get the double clicked item
            item = self.model().itemFromIndex(model_index)  # type: ignore[union-attr]
            # Test if the item has the 'full_name' attribute
            if hasattr(item, "is_dir") == True:
                # Expand/collapse the directory node
                if self.isExpanded(item.index()) == True:
                    self.collapse(item.index())
                else:
                    self.expand(item.index())
                return
            elif hasattr(item, "full_name") == True:
                # Open the file
                self.main_form.open_file(file=item.full_name)
        elif self.tree_display_type == constants.TreeDisplayType.FILES_WITH_LINES:
            # Get the double clicked item
            item = self.model().itemFromIndex(model_index)  # type: ignore[union-attr]
            # Test if the item has the 'full_name' attribute
            if hasattr(item, "full_name") == False:
                return
            # Open the file
            self.main_form.open_file(file=item.full_name)
            # Check if a line item was clicked
            if hasattr(item, "line_number") == True:
                # Goto the stored line number
                document = self.main_form.get_tab_by_save_path(item.full_name)
                document.goto_line(item.line_number)

    def _node_item_parse(self, item: qt.QStandardItem) -> None:
        # Check if the bound tab has been cleaned up and has no parent
        if self.bound_tab == None or self.bound_tab._parent == None:
            self.main_form.display.repl_display_message(
                "The bound tab has been closed! Reload the tree display.",
                message_type=constants.MessageType.ERROR,
            )
            return
        # Check the item text
        item_text = item.text()
        if hasattr(item, "line_number") == True:
            # Goto the stored line number
            self.bound_tab._parent.setCurrentWidget(self.bound_tab)
            self.bound_tab.goto_line(item.line_number)  # type: ignore[attr-defined]
        elif "line:" in item_text:
            # Parse the line number out of the item text
            line = item_text.split()[-1]
            start_index = line.index(":") + 1
            end_index = -1
            line_number = int(line[start_index:end_index])
            # Focus the bound tab in its parent window
            self.bound_tab._parent.setCurrentWidget(self.bound_tab)
            # Go to the item line number
            self.bound_tab.goto_line(line_number)
        elif "DOCUMENT" in item_text:
            # Focus the bound tab in its parent window
            self.bound_tab._parent.setCurrentWidget(self.bound_tab)

    def _check_contents(self) -> None:
        # Update the horizontal scrollbar width
        self.resize_horizontal_scrollbar()

    def set_display_type(self, tree_type: constants.TreeDisplayType) -> None:
        """Set the tree display type attribute"""
        self.tree_display_type = tree_type

    def resize_horizontal_scrollbar(self) -> None:
        """
        Resize the header so the horizontal scrollbar will have the correct width
        """
        for i in range(self.model().rowCount()):  # type: ignore[union-attr]
            self.resizeColumnToContents(i)

    def display_python_nodes_in_list(
        self,
        custom_editor: Any,
        import_nodes: list,
        class_nodes: list,
        function_nodes: list,
        global_vars: list,
        parse_error: bool = False,
    ) -> None:
        """Display the input python data in the tree display"""
        # Store the custom editor tab that for quicker navigation
        self.bound_tab = custom_editor
        # Set the tree display type to NODE
        self.set_display_type(constants.TreeDisplayType.NODES)
        # Define the document name, type
        document_name = os.path.basename(custom_editor.save_path)
        document_name_text = "DOCUMENT: {:s}".format(document_name)
        document_type_text = "TYPE: {:s}".format(custom_editor.current_file_type)
        # Define the display structure texts
        import_text = "IMPORTS:"
        class_text = "CLASS/METHOD TREE:"
        function_text = "FUNCTIONS:"
        # Initialize the tree display to Python file type
        self.setSelectionBehavior(qt.QAbstractItemView.SelectionBehavior.SelectRows)
        tree_model = qt.QStandardItemModel()
        tree_model.setHorizontalHeaderLabels([document_name])
        self.clean_model()
        self.setModel(tree_model)
        self.setUniformRowHeights(True)
        # Add the file attributes to the tree display
        description_brush = qt.QBrush(
            qt.QColor(settings.get_theme()["fonts"]["keyword"]["color"])
        )
        description_font = qt.QFont(
            settings.get("current_font_name"),
            settings.get("current_font_size"),
            qt.QFont.Weight.Bold,
        )
        item_document_name = qt.QStandardItem(document_name_text)
        item_document_name.setEditable(False)
        item_document_name.setForeground(description_brush)
        item_document_name.setFont(description_font)
        item_document_type = qt.QStandardItem(document_type_text)
        item_document_type.setEditable(False)
        item_document_type.setForeground(description_brush)
        item_document_type.setFont(description_font)
        item_document_type.setIcon(self.python_icon)
        tree_model.appendRow(item_document_name)
        tree_model.appendRow(item_document_type)
        # Set the label properties
        label_brush = qt.QBrush(
            qt.QColor(settings.get_theme()["fonts"]["singlequotedstring"]["color"])
        )
        label_font = qt.QFont(
            settings.get("current_font_name"),
            settings.get("current_font_size"),
            qt.QFont.Weight.Bold,
        )
        # Check if there was a parsing error
        if parse_error != False:
            error_brush = qt.QBrush(qt.QColor(180, 0, 0))
            error_font = qt.QFont(
                settings.get("current_font_name"),
                settings.get("current_font_size"),
                qt.QFont.Weight.Bold,
            )
            item_error = qt.QStandardItem("ERROR PARSING FILE!")
            item_error.setEditable(False)
            item_error.setForeground(error_brush)
            item_error.setFont(error_font)
            item_error.setIcon(self.get_node_icon("nothing"))
            tree_model.appendRow(item_error)
            # Show the error message
            error_font = settings.get_current_font()
            item_error_msg = qt.QStandardItem(str(parse_error))
            item_error_msg.setEditable(False)
            item_error_msg.setForeground(error_brush)
            item_error_msg.setFont(error_font)
            line_number = int(re.search(r"line (\d+)", str(parse_error)).group(1))  # type: ignore[union-attr]
            item_error_msg.line_number = line_number  # type: ignore[attr-defined]
            tree_model.appendRow(item_error_msg)
            return
        """Imported module filtering"""
        item_imports = qt.QStandardItem(import_text)
        item_imports.setEditable(False)
        item_imports.setForeground(label_brush)
        item_imports.setFont(label_font)
        for node in import_nodes:
            node_text = str(node[0]) + " (line:"
            node_text += str(node[1]) + ")"
            item_import_node = qt.QStandardItem(node_text)
            item_import_node.setEditable(False)
            item_import_node.setIcon(self.get_node_icon("import"))
            item_imports.appendRow(item_import_node)
        if import_nodes == []:
            item_no_imports = qt.QStandardItem("No imports found")
            item_no_imports.setEditable(False)
            item_no_imports.setIcon(self.get_node_icon("nothing"))
            item_imports.appendRow(item_no_imports)
        # Append the import node to the model
        tree_model.appendRow(item_imports)
        if import_nodes == []:
            self.expand(item_imports.index())
        """Class nodes filtering"""
        item_classes = qt.QStandardItem(class_text)
        item_classes.setEditable(False)
        item_classes.setForeground(label_brush)
        item_classes.setFont(label_font)
        # Check deepest nest level and store it
        max_level = 0
        for node in class_nodes:
            for child in node[1]:
                child_level = child[0] + 1
                if child_level > max_level:
                    max_level = child_level
        # Initialize the base level references to the size of the deepest nest level
        base_node_items: list[Optional[qt.QStandardItem]] = [None] * max_level
        base_node_type: list[Optional[int]] = [None] * max_level
        # Create class nodes as tree items
        for node in class_nodes:
            # Construct the parent node
            node_text = str(node[0].name) + " (line:"
            node_text += str(node[0].lineno) + ")"
            parent_tree_node = qt.QStandardItem(node_text)
            parent_tree_node.setEditable(False)
            parent_tree_node.setIcon(self.get_node_icon("class"))
            # Create a list that will hold the child nodes
            child_nodes = []
            # Create base nodes
            # Create the child nodes and add them to list
            for i, child in enumerate(node[1]):
                """!! child_level IS THE INDENTATION LEVEL !!"""
                child_level = child[0]
                child_object = child[1]
                child_text = str(child_object.name) + " (line:"
                child_text += str(child_object.lineno) + ")"
                child_tree_node = qt.QStandardItem(child_text)
                child_tree_node.setEditable(False)
                # Save the base node, its type for adding children to it
                base_node_items[child_level] = child_tree_node
                if isinstance(child_object, ast.ClassDef) == True:
                    base_node_type[child_level] = 0
                elif isinstance(child_object, ast.FunctionDef) == True:
                    base_node_type[child_level] = 1
                # Check if the child is a child of a child.
                if child_level != 0:
                    # Set the child icon
                    if isinstance(child_object, ast.ClassDef) == True:
                        child_tree_node.setIcon(self.get_node_icon("class"))
                    else:
                        # Set method/function icon according to the previous base node type
                        if base_node_type[child_level - 1] == 0:
                            child_tree_node.setIcon(self.get_node_icon("method"))
                        elif base_node_type[child_level - 1] == 1:
                            child_tree_node.setIcon(self.get_node_icon("procedure"))
                    # Determine the parent node level
                    level_retraction = 1
                    parent_level = child_level - level_retraction
                    parent_node = None
                    while parent_node == None and parent_level >= 0:
                        parent_node = base_node_items[parent_level]
                        level_retraction += 1
                        parent_level = child_level - level_retraction
                    # Add the child node to the parent node
                    parent_node.appendRow(child_tree_node)  # type: ignore[union-attr]
                    # Sort the base node children
                    parent_node.sortChildren(0)  # type: ignore[union-attr]
                else:
                    # Set the icon for the
                    if isinstance(child_object, ast.ClassDef) == True:
                        child_tree_node.setIcon(self.get_node_icon("class"))
                    elif isinstance(child_object, ast.FunctionDef) == True:
                        child_tree_node.setIcon(self.get_node_icon("method"))
                    child_nodes.append(child_tree_node)
            # Append the child nodes to the parent and sort them
            for cn in child_nodes:
                parent_tree_node.appendRow(cn)
            parent_tree_node.sortChildren(0)
            # Append the parent to the model and sort them
            item_classes.appendRow(parent_tree_node)
            item_classes.sortChildren(0)
        # Append the class nodes to the model
        tree_model.appendRow(item_classes)
        # Check if there were any nodes found
        if class_nodes == []:
            item_no_classes = qt.QStandardItem("No classes found")
            item_no_classes.setEditable(False)
            item_no_classes.setIcon(self.get_node_icon("nothing"))
            item_classes.appendRow(item_no_classes)
        """Function nodes filtering"""
        item_functions = qt.QStandardItem(function_text)
        item_functions.setEditable(False)
        item_functions.setForeground(label_brush)
        item_functions.setFont(label_font)
        # Create function nodes as tree items
        for func in function_nodes:
            # Set the function node text
            func_text = func.name + " (line:"
            func_text += str(func.lineno) + ")"
            # Construct the node and add it to the tree
            function_node = qt.QStandardItem(func_text)
            function_node.setEditable(False)
            function_node.setIcon(self.get_node_icon("procedure"))
            item_functions.appendRow(function_node)
        item_functions.sortChildren(0)
        # Check if there were any nodes found
        if function_nodes == []:
            item_no_functions = qt.QStandardItem("No functions found")
            item_no_functions.setEditable(False)
            item_no_functions.setIcon(self.get_node_icon("nothing"))
            item_functions.appendRow(item_no_functions)
        # Append the function nodes to the model
        tree_model.appendRow(item_functions)
        # Expand the base nodes
        self.expand(item_classes.index())
        self.expand(item_functions.index())
        # Resize the header so the horizontal scrollbar will have the correct width
        self.resize_horizontal_scrollbar()

    def construct_node(
        self, node: Any, parent_is_class: bool = False
    ) -> qt.QStandardItem:
        # Construct the node text
        node_text = str(node.name) + " (line:"
        node_text += str(node.line_number) + ")"
        tree_node = qt.QStandardItem(node_text)
        tree_node.setEditable(False)
        if node.type == "class":
            tree_node.setIcon(self.get_node_icon("class"))
        elif node.type == "function":
            if parent_is_class == False:
                tree_node.setIcon(self.get_node_icon("procedure"))
            else:
                tree_node.setIcon(self.get_node_icon("method"))
        elif node.type == "global_variable":
            tree_node.setIcon(self.get_node_icon("variable"))
        # Append the children
        node_is_class = False
        if node.type == "class":
            node_is_class = True
        for child_node in node.children:
            tree_node.appendRow(self.construct_node(child_node, node_is_class))
        # Sort the child node alphabetically
        tree_node.sortChildren(0)
        # Return the node
        return tree_node

    def display_python_nodes_in_tree(
        self, custom_editor: Any, python_node_tree: Any, parse_error: bool = False
    ) -> None:
        """Display the input python data in the tree display"""
        # Store the custom editor tab that for quicker navigation
        self.bound_tab = custom_editor
        # Set the tree display type to NODE
        self.set_display_type(constants.TreeDisplayType.NODES)
        # Define the document name, type
        document_name = os.path.basename(custom_editor.save_path)
        document_name_text = "DOCUMENT: {:s}".format(document_name)
        document_type_text = "TYPE: {:s}".format(custom_editor.current_file_type)
        # Define the display structure texts
        import_text = "IMPORTS:"
        global_vars_text = "GLOBALS:"
        class_text = "CLASS/METHOD TREE:"
        function_text = "FUNCTIONS:"
        # Initialize the tree display to Python file type
        self.setSelectionBehavior(qt.QAbstractItemView.SelectionBehavior.SelectRows)
        tree_model = qt.QStandardItemModel()
        #        tree_model.setHorizontalHeaderLabels([document_name])
        self.header().hide()
        self.clean_model()
        self.setModel(tree_model)
        self.setUniformRowHeights(True)
        # Add the file attributes to the tree display
        description_brush = qt.QBrush(
            qt.QColor(settings.get_theme()["fonts"]["keyword"]["color"])
        )
        description_font = qt.QFont(
            settings.get("current_font_name"),
            settings.get("current_font_size"),
            qt.QFont.Weight.Bold,
        )
        item_document_name = qt.QStandardItem(document_name_text)
        item_document_name.setEditable(False)
        item_document_name.setForeground(description_brush)
        item_document_name.setFont(description_font)
        item_document_type = qt.QStandardItem(document_type_text)
        item_document_type.setEditable(False)
        item_document_type.setForeground(description_brush)
        item_document_type.setFont(description_font)
        item_document_type.setIcon(self.python_icon)
        tree_model.appendRow(item_document_name)
        tree_model.appendRow(item_document_type)
        # Set the label properties
        label_brush = qt.QBrush(
            qt.QColor(settings.get_theme()["fonts"]["singlequotedstring"]["color"])
        )
        label_font = qt.QFont(
            settings.get("current_font_name"),
            settings.get("current_font_size"),
            qt.QFont.Weight.Bold,
        )
        # Check if there was a parsing error
        if parse_error != False:
            error_brush = qt.QBrush(qt.QColor(180, 0, 0))
            error_font = qt.QFont(
                settings.get("current_font_name"),
                settings.get("current_font_size"),
                qt.QFont.Weight.Bold,
            )
            item_error = qt.QStandardItem("ERROR PARSING FILE!")
            item_error.setEditable(False)
            item_error.setForeground(error_brush)
            item_error.setFont(error_font)
            item_error.setIcon(self.get_node_icon("nothing"))
            tree_model.appendRow(item_error)
            # Show the error message
            error_font = settings.get_current_font()
            item_error_msg = qt.QStandardItem(str(parse_error))
            item_error_msg.setEditable(False)
            item_error_msg.setForeground(error_brush)
            item_error_msg.setFont(error_font)
            try:
                line_number = int(re.search(r"line (\d+)", str(parse_error)).group(1))  # type: ignore[union-attr]
                item_error_msg.line_number = line_number  # type: ignore[attr-defined]
            except Exception:
                pass
            tree_model.appendRow(item_error_msg)
            return
        # Create the filtered node lists
        import_nodes = [x for x in python_node_tree if x.type == "import"]
        class_nodes = [x for x in python_node_tree if x.type == "class"]
        function_nodes = [x for x in python_node_tree if x.type == "function"]
        globals_nodes = [x for x in python_node_tree if x.type == "global_variable"]
        """Imported module filtering"""
        item_imports = qt.QStandardItem(import_text)
        item_imports.setEditable(False)
        item_imports.setForeground(label_brush)
        item_imports.setFont(label_font)
        for node in import_nodes:
            node_text = str(node.name) + " (line:"
            node_text += str(node.line_number) + ")"
            item_import_node = qt.QStandardItem(node_text)
            item_import_node.setEditable(False)
            item_import_node.setIcon(self.get_node_icon("import"))
            item_imports.appendRow(item_import_node)
        if import_nodes == []:
            item_no_imports = qt.QStandardItem("No imports found")
            item_no_imports.setEditable(False)
            item_no_imports.setIcon(self.get_node_icon("nothing"))
            item_imports.appendRow(item_no_imports)
        # Append the import node to the model
        tree_model.appendRow(item_imports)
        if import_nodes == []:
            self.expand(item_imports.index())
        """Global variable nodes filtering"""
        item_globals = qt.QStandardItem(global_vars_text)
        item_globals.setEditable(False)
        item_globals.setForeground(label_brush)
        item_globals.setFont(label_font)
        # Check if there were any nodes found
        if globals_nodes == []:
            item_no_globals = qt.QStandardItem("No global variables found")
            item_no_globals.setEditable(False)
            item_no_globals.setIcon(self.get_node_icon("nothing"))
            item_globals.appendRow(item_no_globals)
        else:
            # Create the function nodes and add them to the tree
            for node in globals_nodes:
                item_globals.appendRow(self.construct_node(node))
        # Append the function nodes to the model
        tree_model.appendRow(item_globals)
        if globals_nodes == []:
            self.expand(item_globals.index())
        """Class nodes filtering"""
        item_classes = qt.QStandardItem(class_text)
        item_classes.setEditable(False)
        item_classes.setForeground(label_brush)
        item_classes.setFont(label_font)
        # Check if there were any nodes found
        if class_nodes == []:
            item_no_classes = qt.QStandardItem("No classes found")
            item_no_classes.setEditable(False)
            item_no_classes.setIcon(self.get_node_icon("nothing"))
            item_classes.appendRow(item_no_classes)
        else:
            # Create the class nodes and add them to the tree
            for node in class_nodes:
                item_classes.appendRow(self.construct_node(node, True))
        # Append the class nodes to the model
        tree_model.appendRow(item_classes)
        """Function nodes filtering"""
        item_functions = qt.QStandardItem(function_text)
        item_functions.setEditable(False)
        item_functions.setForeground(label_brush)
        item_functions.setFont(label_font)
        # Check if there were any nodes found
        if function_nodes == []:
            item_no_functions = qt.QStandardItem("No functions found")
            item_no_functions.setEditable(False)
            item_no_functions.setIcon(self.get_node_icon("nothing"))
            item_functions.appendRow(item_no_functions)
        else:
            # Create the function nodes and add them to the tree
            for node in function_nodes:
                item_functions.appendRow(self.construct_node(node))
        # Append the function nodes to the model
        tree_model.appendRow(item_functions)
        """Finalization"""
        # Expand the base nodes
        self.expand(item_classes.index())
        self.expand(item_functions.index())
        # Resize the header so the horizontal scrollbar will have the correct width
        self.resize_horizontal_scrollbar()

    def display_nodes(
        self, custom_editor: Any, module: Any, parser_icon: qt.QIcon
    ) -> None:
        """
        Display the input general (Ctags) data in a tree structure
        """
        # Store the custom editor tab that for quicker navigation
        self.bound_tab = custom_editor
        # Set the tree display type to NODE
        self.set_display_type(constants.TreeDisplayType.NODES)
        # Set the label properties
        label_brush = qt.QBrush(
            qt.QColor(settings.get_theme()["fonts"]["singlequotedstring"]["color"])
        )
        label_font = qt.QFont(
            settings.get("current_font_name"),
            settings.get("current_font_size"),
            qt.QFont.Weight.Bold,
        )

        # Filter the nodes
        def display_node(
            tree_node: qt.QStandardItem | qt.QStandardItemModel, c_node: Any
        ) -> None:
            node_group: dict[str, list] = {}
            for v in c_node.children:
                if v.type in node_group.keys():
                    node_group[v.type].append(v)
                else:
                    node_group[v.type] = [v]
            # Initialize a list of struct references for later addition of their members
            item_cache: dict = {}
            node_cache: dict = {}
            # Add The nodes to the tree using the parent tree node
            for k in sorted(node_group.keys()):
                if k == "member":
                    continue
                group_name = k.upper()
                item = qt.QStandardItem("{}:".format(group_name))
                current_list = node_group[k]
                if k in self.node_icons.keys():
                    icon = self.get_node_icon(k)
                else:
                    icon = self.get_node_icon("unknown")
                    self.main_form.display.repl_display_warning(
                        "[TreeDisplay] Unknown node: {}".format(k)
                    )

                item.setEditable(False)
                item.setForeground(label_brush)
                item.setFont(label_font)
                # Create nodes as tree items
                current_list = sorted(current_list, key=lambda x: x.name)
                for n in current_list:
                    node_string = "{}:{}".format(n.type, n.name)
                    if node_string not in node_cache.keys() and n.parent is None:
                        # Set the function node text
                        node_text = n.name + " (line:"
                        node_text += str(n.line_number) + ")"
                        # Construct the node and add it to the tree
                        node = qt.QStandardItem(node_text)
                        node.setEditable(False)
                        node.setIcon(icon)

                        if n.children != []:
                            display_node(node, n)

                        item.appendRow(node)

                        node_cache[node_string] = node

                # Check if there were any nodes found
                #                if current_list == []:
                #                    item_no_nodes = qt.QStandardItem("No items found")
                #                    item_no_nodes.setEditable(False)
                #                    item.appendRow(item_no_nodes)
                # Append the nodes to the parent node
                tree_node.appendRow(item)
                item_cache[k] = item

            # Add the struct members directly to the structs
            for k, v in node_group.items():
                for n in v:
                    if n.parent is None:
                        continue
                    # Set the function node text
                    node_text = n.name + " (line:"
                    node_text += str(n.line_number) + ")"
                    # Construct the node and add it to the tree
                    node = qt.QStandardItem(node_text)
                    node.setEditable(False)
                    node.setIcon(self.get_node_icon(n.type))
                    parent_string = "{}:{}".format(n.parent_type, n.parent)
                    if parent_string not in node_cache.keys():
                        parent_node_text = "{} (undefined)".format(n.parent)
                        parent_node = qt.QStandardItem(parent_node_text)
                        parent_node.setEditable(False)
                        parent_node.setIcon(self.get_node_icon(n.parent_type))
                        node_cache[parent_string] = parent_node
                        parent_type_string = n.parent_type
                        if parent_type_string not in item_cache.keys():
                            item = qt.QStandardItem(
                                "{}:".format(parent_type_string.upper())
                            )
                            item.setEditable(False)
                            item.setForeground(label_brush)
                            item.setFont(label_font)
                            tree_node.appendRow(item)
                            item_cache[parent_type_string] = item
                        item_cache[parent_type_string].appendRow(parent_node)
                    node_cache[parent_string].appendRow(node)

        # Define the document name, type
        document_name = os.path.basename(custom_editor.save_path)
        document_name_text = "DOCUMENT: {:s}".format(document_name)
        document_type_text = "TYPE: {:s}".format(custom_editor.current_file_type)
        document_type_icon = parser_icon
        # Initialize the tree display
        self.setSelectionBehavior(qt.QAbstractItemView.SelectionBehavior.SelectRows)
        tree_model = qt.QStandardItemModel()
        #        tree_model.setHorizontalHeaderLabels([document_name])
        self.header().hide()
        self.clean_model()
        self.setModel(tree_model)
        self.setUniformRowHeights(True)
        # Add the file attributes to the tree display
        description_brush = qt.QBrush(
            qt.QColor(settings.get_theme()["fonts"]["keyword"]["color"])
        )
        description_font = qt.QFont(
            settings.get("current_font_name"),
            settings.get("current_font_size"),
            qt.QFont.Weight.Bold,
        )
        item_document_name = qt.QStandardItem(document_name_text)
        item_document_name.setEditable(False)
        item_document_name.setForeground(description_brush)
        item_document_name.setFont(description_font)
        item_document_type = qt.QStandardItem(document_type_text)
        item_document_type.setEditable(False)
        item_document_type.setForeground(description_brush)
        item_document_type.setFont(description_font)
        item_document_type.setIcon(document_type_icon)
        tree_model.appendRow(item_document_name)
        tree_model.appendRow(item_document_type)
        # Add the items recursively
        display_node(tree_model, module[0])
        # Clean the empty base items
        empty_nodes = [
            i
            for i in range(self.model().rowCount())  # type: ignore[union-attr]
            if not self.model().item(i, 0).hasChildren() and i > 1  # type: ignore[union-attr]
        ]
        empty_nodes.reverse()
        for en in empty_nodes:
            self.model().removeRow(en)  # type: ignore[union-attr]
        # Resize the header so the horizontal scrollbar will have the correct width
        self.resize_horizontal_scrollbar()

    def display_nim_nodes_new(
        self, custom_editor: "CustomEditor", nim_nodes: Dict[str, List[Dict[str, Any]]]
    ) -> None:
        """Display the Nim nodes in a tree structure."""
        # Store the custom editor tab for quicker navigation
        self.bound_tab: "CustomEditor" = custom_editor
        self.set_display_type(constants.TreeDisplayType.NODES)

        # Initialize UI settings
        self.setSelectionBehavior(qt.QAbstractItemView.SelectionBehavior.SelectRows)
        self.setUniformRowHeights(True)
        self.header().hide()

        # Create model and clear previous content
        tree_model: qt.QStandardItemModel = qt.QStandardItemModel()
        self.clean_model()
        self.setModel(tree_model)

        # Cache theme and font settings
        theme: Dict[str, Any] = settings.get_theme()
        font_name: str = settings.get("current_font_name")
        font_size: int = settings.get("current_font_size")

        # Create description styling (reused for header items)
        description_brush: qt.QBrush = qt.QBrush(
            qt.QColor(theme["fonts"]["keyword"]["color"])
        )
        description_font: qt.QFont = qt.QFont(
            font_name, font_size, qt.QFont.Weight.Bold
        )

        # Add document header
        document_name: str = os.path.basename(custom_editor.save_path)
        document_name_text: str = f"DOCUMENT: {document_name}"
        document_type_text: str = f"TYPE: {custom_editor.current_file_type}"

        item_document_name: qt.QStandardItem = qt.QStandardItem(document_name_text)
        item_document_name.setEditable(False)
        item_document_name.setForeground(description_brush)
        item_document_name.setFont(description_font)
        item_document_name.setIcon(self.file_icon)

        item_document_type: qt.QStandardItem = qt.QStandardItem(document_type_text)
        item_document_type.setEditable(False)
        item_document_type.setForeground(description_brush)
        item_document_type.setFont(description_font)
        item_document_type.setIcon(self.nim_icon)

        tree_model.appendRow(item_document_name)
        tree_model.appendRow(item_document_type)

        # Add nodes section if there are any nodes
        if nim_nodes:
            # Create label styling for node categories
            label_brush: qt.QBrush = qt.QBrush(
                qt.QColor(theme["fonts"]["singlequotedstring"]["color"])
            )
            label_font: qt.QFont = qt.QFont(font_name, font_size, qt.QFont.Weight.Bold)

            # Sort node types alphabetically for consistent display
            sorted_node_types: List[str] = sorted(nim_nodes.keys())

            for node_type in sorted_node_types:
                type_nodes: List[Dict[str, Any]] = nim_nodes[node_type]
                if not type_nodes:
                    continue

                # Create parent item for this node type
                parent_item: qt.QStandardItem = qt.QStandardItem(f"{node_type}:")
                parent_item.setEditable(False)
                parent_item.setForeground(label_brush)
                parent_item.setFont(label_font)
                tree_model.appendRow(parent_item)

                # Sort nodes by name (case-insensitive) and add as children
                sorted_nodes: List[Dict[str, Any]] = sorted(
                    type_nodes, key=lambda x: x["name"].lower()
                )

                for node in sorted_nodes:
                    child_item: qt.QStandardItem = qt.QStandardItem(node["name"])
                    child_item.setEditable(False)

                    # Add line number as custom attribute
                    if "line" in node:
                        child_item.line_number = node["line"]  # type: ignore[attr-defined]

                    # Set icon based on node type
                    icon: Optional[qt.QIcon] = self.get_node_icon(node_type)
                    if icon:
                        child_item.setIcon(icon)

                    parent_item.appendRow(child_item)

        # Expand all nodes for better visibility
        self.expandAll()

    def display_nim_nodes(self, custom_editor: Any, nim_nodes: Any) -> None:
        """Display the Nim nodes in a tree structure"""
        # Store the custom editor tab that for quicker navigation
        self.bound_tab = custom_editor
        # Set the tree display type to NODE
        self.set_display_type(constants.TreeDisplayType.NODES)
        # Define the document name, type
        document_name = os.path.basename(custom_editor.save_path)
        document_name_text = "DOCUMENT: {:s}".format(document_name)
        document_type_text = "TYPE: {:s}".format(custom_editor.current_file_type)
        # Initialize the tree display
        self.setSelectionBehavior(qt.QAbstractItemView.SelectionBehavior.SelectRows)
        tree_model = qt.QStandardItemModel()
        self.header().hide()
        self.clean_model()
        self.setModel(tree_model)
        self.setUniformRowHeights(True)
        # Add the file attributes to the tree display
        description_brush = qt.QBrush(
            qt.QColor(settings.get_theme()["fonts"]["keyword"]["color"])
        )
        description_font = qt.QFont(
            settings.get("current_font_name"),
            settings.get("current_font_size"),
            qt.QFont.Weight.Bold,
        )
        item_document_name = qt.QStandardItem(document_name_text)
        item_document_name.setEditable(False)
        item_document_name.setForeground(description_brush)
        item_document_name.setFont(description_font)
        item_document_type = qt.QStandardItem(document_type_text)
        item_document_type.setEditable(False)
        item_document_type.setForeground(description_brush)
        item_document_type.setFont(description_font)
        item_document_type.setIcon(self.nim_icon)
        tree_model.appendRow(item_document_name)
        tree_model.appendRow(item_document_type)
        """Add the nodes"""
        label_brush = qt.QBrush(
            qt.QColor(settings.get_theme()["fonts"]["singlequotedstring"]["color"])
        )
        label_font = qt.QFont(
            settings.get("current_font_name"),
            settings.get("current_font_size"),
            qt.QFont.Weight.Bold,
        )

        # Nested function for creating a tree node
        def create_tree_node(
            node_text: str,
            node_text_brush: qt.QBrush | None,
            node_text_font: qt.QFont | None,
            node_icon: qt.QIcon | None,
            node_line_number: int | None,
        ) -> qt.QStandardItem:
            tree_node = qt.QStandardItem(node_text)
            tree_node.setEditable(False)
            if node_text_brush is not None:
                tree_node.setForeground(node_text_brush)
            if node_text_font is not None:
                tree_node.setFont(node_text_font)
            if node_icon is not None:
                tree_node.setIcon(node_icon)
            if node_line_number is not None:
                tree_node.line_number = node_line_number  # type: ignore[attr-defined]
            return tree_node

        # Nested recursive function for displaying nodes
        def show_nim_node(
            tree: qt.QStandardItem, parent_node: qt.QStandardItem | None, new_node: Any
        ) -> None:
            # Nested function for retrieving the nodes name attribute case insensitively
            def get_case_insensitive_name(item: Any) -> str:
                name = item.name
                return name.lower()

            # Check if parent node is set, else append to the main tree model
            appending_node = parent_node
            if parent_node == None:
                appending_node = tree
            if new_node.imports != []:
                item_imports_node = create_tree_node(
                    "IMPORTS:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_imports_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.imports.sort(key=get_case_insensitive_name)
                # new_node.imports.sort(key=operator.attrgetter('name'))
                for module in new_node.imports:
                    item_module_node = create_tree_node(
                        module.name,
                        None,
                        None,
                        self.get_node_icon("import"),
                        module.line + 1,
                    )
                    item_imports_node.appendRow(item_module_node)
            if new_node.types != []:
                item_types_node = create_tree_node(
                    "TYPES:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_types_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.types.sort(key=get_case_insensitive_name)
                for type in new_node.types:
                    item_type_node = create_tree_node(
                        type.name, None, None, self.get_node_icon("type"), type.line + 1
                    )
                    item_types_node.appendRow(item_type_node)
            if new_node.consts != []:
                item_consts_node = create_tree_node(
                    "CONSTANTS:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_consts_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.consts.sort(key=get_case_insensitive_name)
                for const in new_node.consts:
                    item_const_node = create_tree_node(
                        const.name,
                        None,
                        None,
                        self.get_node_icon("const"),
                        const.line + 1,
                    )
                    item_consts_node.appendRow(item_const_node)
            if new_node.lets != []:
                item_lets_node = create_tree_node(
                    "SINGLE ASSIGNMENT VARIABLES:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_lets_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.consts.sort(key=get_case_insensitive_name)
                for let in new_node.lets:
                    item_let_node = create_tree_node(
                        let.name, None, None, self.get_node_icon("const"), let.line + 1
                    )
                    item_lets_node.appendRow(item_let_node)
            if new_node.vars != []:
                item_vars_node = create_tree_node(
                    "VARIABLES:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_vars_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.vars.sort(key=get_case_insensitive_name)
                for var in new_node.vars:
                    item_var_node = create_tree_node(
                        var.name,
                        None,
                        None,
                        self.get_node_icon("variable"),
                        var.line + 1,
                    )
                    item_vars_node.appendRow(item_var_node)
            if new_node.procedures != []:
                item_procs_node = create_tree_node(
                    "PROCEDURES:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_procs_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.procedures.sort(key=get_case_insensitive_name)
                for proc in new_node.procedures:
                    item_proc_node = create_tree_node(
                        proc.name,
                        None,
                        None,
                        self.get_node_icon("procedure"),
                        proc.line + 1,
                    )
                    item_procs_node.appendRow(item_proc_node)
                    show_nim_node(None, item_proc_node, proc)  # type: ignore[arg-type]
            if new_node.forward_declarations != []:
                item_fds_node = create_tree_node(
                    "FORWARD DECLARATIONS:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_fds_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.forward_declarations.sort(key=get_case_insensitive_name)
                for proc in new_node.forward_declarations:
                    item_fd_node = create_tree_node(
                        proc.name,
                        None,
                        None,
                        self.get_node_icon("procedure"),
                        proc.line + 1,
                    )
                    item_fds_node.appendRow(item_fd_node)
                    show_nim_node(None, item_fd_node, proc)  # type: ignore[arg-type]
            if new_node.converters != []:
                item_converters_node = create_tree_node(
                    "CONVERTERS:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_converters_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.converters.sort(key=get_case_insensitive_name)
                for converter in new_node.converters:
                    item_converter_node = create_tree_node(
                        converter.name,
                        None,
                        None,
                        self.get_node_icon("converter"),
                        converter.line + 1,
                    )
                    item_converters_node.appendRow(item_converter_node)
                    show_nim_node(None, item_converter_node, converter)  # type: ignore[arg-type]
            if new_node.iterators != []:
                item_iterators_node = create_tree_node(
                    "ITERATORS:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_iterators_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.iterators.sort(key=get_case_insensitive_name)
                for iterator in new_node.iterators:
                    item_iterator_node = create_tree_node(
                        iterator.name,
                        None,
                        None,
                        self.get_node_icon("iterator"),
                        iterator.line + 1,
                    )
                    item_iterators_node.appendRow(item_iterator_node)
                    show_nim_node(None, item_iterator_node, iterator)  # type: ignore[arg-type]
            if new_node.methods != []:
                item_methods_node = create_tree_node(
                    "METHODS:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_methods_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.methods.sort(key=get_case_insensitive_name)
                for method in new_node.methods:
                    item_method_node = create_tree_node(
                        method.name,
                        None,
                        None,
                        self.get_node_icon("method"),
                        method.line + 1,
                    )
                    item_methods_node.appendRow(item_method_node)
                    show_nim_node(None, item_method_node, method)  # type: ignore[arg-type]
            if new_node.properties != []:
                item_properties_node = create_tree_node(
                    "PROPERTIES:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_properties_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.properties.sort(key=get_case_insensitive_name)
                for property in new_node.properties:
                    item_property_node = create_tree_node(
                        property.name,
                        None,
                        None,
                        self.get_node_icon("method"),
                        property.line + 1,
                    )
                    item_properties_node.appendRow(item_property_node)
                    show_nim_node(None, item_property_node, property)  # type: ignore[arg-type]
            if new_node.macros != []:
                item_macros_node = create_tree_node(
                    "MACROS:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_macros_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.macros.sort(key=get_case_insensitive_name)
                for macro in new_node.macros:
                    item_macro_node = create_tree_node(
                        macro.name,
                        None,
                        None,
                        self.get_node_icon("macro"),
                        macro.line + 1,
                    )
                    item_macros_node.appendRow(item_macro_node)
                    show_nim_node(None, item_macro_node, macro)  # type: ignore[arg-type]
            if new_node.templates != []:
                item_templates_node = create_tree_node(
                    "TEMPLATES:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_templates_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.templates.sort(key=get_case_insensitive_name)
                for template in new_node.templates:
                    item_template_node = create_tree_node(
                        template.name,
                        None,
                        None,
                        self.get_node_icon("template"),
                        template.line + 1,
                    )
                    item_templates_node.appendRow(item_template_node)
                    show_nim_node(None, item_template_node, template)  # type: ignore[arg-type]
            if new_node.objects != []:
                item_classes_node = create_tree_node(
                    "OBJECTS:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_classes_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.objects.sort(key=get_case_insensitive_name)
                for obj in new_node.objects:
                    item_class_node = create_tree_node(
                        obj.name, None, None, self.get_node_icon("class"), obj.line + 1
                    )
                    item_classes_node.appendRow(item_class_node)
                    show_nim_node(None, item_class_node, obj)  # type: ignore[arg-type]
            if new_node.namespaces != []:
                item_namespaces_node = create_tree_node(
                    "NAMESPACES:", label_brush, label_font, None, None
                )
                appending_node.appendRow(item_namespaces_node)  # type: ignore[union-attr]
                # Sort the list by the name attribute
                new_node.namespaces.sort(key=get_case_insensitive_name)
                for namespace in new_node.namespaces:
                    item_namespace_node = create_tree_node(
                        namespace.name,
                        None,
                        None,
                        self.get_node_icon("namespace"),
                        namespace.line + 1,
                    )
                    item_namespaces_node.appendRow(item_namespace_node)
                    show_nim_node(None, item_namespace_node, namespace)  # type: ignore[arg-type]

        show_nim_node(tree_model, None, nim_nodes)  # type: ignore[arg-type]

    def clean_model(self) -> None:
        # Whatever is still being built belongs to the model about to go.
        self._items_build_token = None
        if self.model() is not None:
            self.model().setParent(None)  # type: ignore[union-attr]
            self.setModel(None)

    def _init_found_files_options(
        self, search_text: str | None, directory: str, custom_text: str | None = None
    ) -> qt.QStandardItemModel:
        # Initialize the tree display to the found files type
        self.horizontalScrollbarAction(1)
        self.setSelectionBehavior(qt.QAbstractItemView.SelectionBehavior.SelectRows)
        tree_model = qt.QStandardItemModel()
        tree_model.setHorizontalHeaderLabels(["FOUND FILES TREE"])
        self.header().hide()
        self.clean_model()
        self.setModel(tree_model)
        self.setUniformRowHeights(True)
        """Define the description details"""
        # Font
        description_brush = qt.QBrush(
            qt.QColor(settings.get_theme()["fonts"]["keyword"]["color"])
        )
        description_font = qt.QFont(
            settings.get("current_font_name"),
            settings.get("current_font_size"),
            qt.QFont.Weight.Bold,
        )
        # Directory item
        item_directory = qt.QStandardItem(
            "BASE DIRECTORY: {:s}".format(directory.replace("\\", "/"))
        )
        item_directory.setEditable(False)
        item_directory.setForeground(description_brush)
        item_directory.setFont(description_font)
        # Search item, display according to the custom text parameter
        if custom_text == None:
            item_search_text = qt.QStandardItem("FILE HAS: {:s}".format(search_text))
        else:
            item_search_text = qt.QStandardItem(custom_text)
        item_search_text.setEditable(False)
        item_search_text.setForeground(description_brush)
        item_search_text.setFont(description_font)
        tree_model.appendRow(item_directory)
        tree_model.appendRow(item_search_text)
        return tree_model

    def _init_replace_in_files_options(
        self, search_text: str, replace_text: str, directory: str
    ) -> qt.QStandardItemModel:
        # Initialize the tree display to the found files type
        self.horizontalScrollbarAction(1)
        self.setSelectionBehavior(qt.QAbstractItemView.SelectionBehavior.SelectRows)
        tree_model = qt.QStandardItemModel()
        tree_model.setHorizontalHeaderLabels(["REPLACED IN FILES TREE"])
        self.header().hide()
        self.clean_model()
        self.setModel(tree_model)
        self.setUniformRowHeights(True)
        """Define the description details"""
        # Font
        description_brush = qt.QBrush(
            qt.QColor(settings.get_theme()["fonts"]["default"]["color"])
        )
        description_font = qt.QFont(
            settings.get("current_font_name"),
            settings.get("current_font_size"),
            qt.QFont.Weight.Bold,
        )
        # Directory item
        item_directory = qt.QStandardItem(
            "BASE DIRECTORY: {:s}".format(directory.replace("\\", "/"))
        )
        item_directory.setEditable(False)
        item_directory.setForeground(description_brush)
        item_directory.setFont(description_font)
        # Search item
        item_search_text = qt.QStandardItem("SEARCH TEXT: {:s}".format(search_text))
        item_search_text.setEditable(False)
        item_search_text.setForeground(description_brush)
        item_search_text.setFont(description_font)
        # Replace item
        item_replace_text = qt.QStandardItem("REPLACE TEXT: {:s}".format(replace_text))
        item_replace_text.setEditable(False)
        item_replace_text.setForeground(description_brush)
        item_replace_text.setFont(description_font)
        tree_model.appendRow(item_directory)
        tree_model.appendRow(item_search_text)
        tree_model.appendRow(item_replace_text)
        return tree_model

    def _sort_item_list(
        self,
        items: list,
        base_directory: str,
        should_stop: Callable[[], bool] | None = None,
        files_out: set[str] | None = None,
    ) -> list:
        """
        Helper function for sorting a file/directory list so that
        all of the directories are before any files in the list.

        *should_stop* is polled per item (a stopped sort returns []), and
        *files_out*, when given, receives the items found to be files, so the
        caller does not stat every path a second time.
        """
        sorted_directories: list[str] = []
        # Membership is tested against a set: the list lookup made this
        # quadratic, which froze the GUI on a large find-in-files result.
        seen_directories: set[str] = set()
        sorted_files: list[str] = []
        for item in items:
            if should_stop is not None and should_stop():
                return []
            _dir: str
            is_directory: bool = os.path.isdir(item)
            if is_directory:
                _dir = item
            else:
                _dir = os.path.dirname(item)
            if _dir not in seen_directories:
                seen_directories.add(_dir)
                sorted_directories.append(_dir)
            if not is_directory and os.path.isfile(item):
                sorted_files.append(item)
                if files_out is not None:
                    files_out.add(item)
        # Remove the base directory from the directory list, it is not needed
        if base_directory in sorted_directories:
            sorted_directories.remove(base_directory)
        # Sort the two lists case insensitively
        sorted_directories.sort(key=_sort_key)
        sorted_files.sort(key=_sort_key)
        # Combine the file and directory lists
        sorted_items = sorted_directories + sorted_files
        return sorted_items

    def _add_items_to_tree(
        self, tree_model: qt.QStandardItemModel, directory: str, items: list
    ) -> None:
        """
        Add the found *items* (paths) under *directory* to *tree_model*.

        The worker thread only does the file-system part -- sorting and
        telling files from directories -- and hands back plain data. The
        QStandardItems, icons and fonts are built here on the GUI thread, a
        chunk per event-loop pass so a huge result does not freeze the
        window: Qt does not support QPixmap/QIcon outside the GUI thread, and
        `functions.create_icon` also fills a cache shared with it.
        """
        label_brush = qt.QBrush(
            qt.QColor(settings.get_theme()["fonts"]["singlequotedstring"]["color"])
        )
        label_font = qt.QFont(
            settings.get("current_font_name"),
            settings.get("current_font_size"),
            qt.QFont.Weight.Bold,
        )
        # A newer listing supersedes this one, including its chunked build.
        self._items_build_token = token = object()
        if items == []:
            item_no_files_found = qt.QStandardItem("No items found")
            item_no_files_found.setEditable(False)
            item_no_files_found.setIcon(self.get_node_icon("nothing"))
            item_no_files_found.setForeground(label_brush)
            item_no_files_found.setFont(label_font)
            tree_model.appendRow(item_no_files_found)
            return
        # Set the UNIX file format to the directory
        directory = directory.replace("\\", "/")
        sort_item_list = self._sort_item_list

        class ProcessThread(qt.QThread):
            finished = qt.pyqtSignal(object)
            stop_flag = False

            def stop(self) -> None:
                self.stop_flag = True

            def stopped(self) -> bool:
                return self.stop_flag

            def run(self) -> None:
                # Plain data only: (path, is_file) in display order. The sort
                # is the expensive part (a stat per path), so it is what has
                # to stop when a newer listing asks the thread to.
                files: set[str] = set()
                ordered: list[str] = sort_item_list(
                    items, directory, self.stopped, files
                )
                if self.stop_flag:
                    return
                plan: list[tuple[str, bool]] = [
                    (item_with_path, item_with_path in files)
                    for item_with_path in ordered
                ]
                self.finished.emit(plan)

        def build(plan: list[tuple[str, bool]]) -> Iterator[None]:
            """Build the rows of *plan*, yielding between chunks."""
            item_brush = qt.QBrush(
                qt.QColor(settings.get_theme()["fonts"]["default"]["color"])
            )
            item_font = settings.get_current_font()
            # Create the base directory item that will hold all of the found files
            item_base_directory = qt.QStandardItem(directory)
            item_base_directory.setEditable(False)
            item_base_directory.setForeground(label_brush)
            item_base_directory.setFont(label_font)
            item_base_directory.setIcon(self.folder_icon)
            # Python attributes on the item mark it as the base directory.
            item_base_directory.is_base = True  # type: ignore[attr-defined]
            item_base_directory.full_name = directory  # type: ignore[attr-defined]
            base_directory = Directory(item_base_directory)
            # Files directly in the base directory are added last, sorted
            base_files: dict[str, qt.QStandardItem] = {}
            for index, (item_with_path, is_file) in enumerate(plan):
                if index % ITEMS_BUILD_CHUNK == ITEMS_BUILD_CHUNK - 1:
                    yield
                if is_file:
                    file = _relative_to_directory(item_with_path, directory)
                    file_name = os.path.basename(file)
                    directory_name = os.path.dirname(file)
                    # Strip the first "/" from the files directory
                    if directory_name.startswith("/"):
                        directory_name = directory_name[1:]
                    item_file = qt.QStandardItem(file_name)
                    item_file.setEditable(False)
                    item_file.setForeground(item_brush)
                    item_file.setFont(item_font)
                    file_type = functions.get_file_type(file_name, check_content=False)
                    item_file.setIcon(functions.get_language_file_icon(file_type))  # type: ignore[arg-type]
                    # The full path rides on the item as a Python attribute.
                    item_file.full_name = item_with_path  # type: ignore[attr-defined]
                    if directory_name == "":
                        base_files[file_name] = item_file
                    else:
                        current_directory = base_directory
                        for dir in directory_name.split("/"):
                            if dir in current_directory.directories:
                                current_directory = current_directory.directories[dir]
                        current_directory.add_file(file_name, item_file)
                else:
                    directory_name = _relative_to_directory(item_with_path, directory)
                    if directory_name.startswith("/"):
                        directory_name = directory_name[1:]
                    current_directory = base_directory
                    for dir in directory_name.split("/"):
                        if dir in current_directory.directories:
                            current_directory = current_directory.directories[dir]
                        else:
                            item_new_directory = qt.QStandardItem(dir)
                            item_new_directory.setEditable(False)
                            item_new_directory.setIcon(self.folder_icon)
                            item_new_directory.setForeground(item_brush)
                            item_new_directory.setFont(item_font)
                            item_new_directory.is_dir = True  # type: ignore[attr-defined]
                            item_new_directory.full_name = item_with_path  # type: ignore[attr-defined]
                            current_directory = current_directory.add_directory(
                                dir, item_new_directory
                            )
            for file_key in sorted(base_files, key=_sort_key):
                base_directory.add_file(file_key, base_files[file_key])
            # Attached only when complete, so the view never lays out a
            # half-built tree.
            tree_model.appendRow(item_base_directory)
            if self._parent is None:
                return
            self.expand(item_base_directory.index())
            self.resize_horizontal_scrollbar()
            self._parent._set_wait_animation(self._parent.indexOf(self), False)  # type: ignore[attr-defined]

        @qt.pyqtSlot(object)
        def completed(plan: list[tuple[str, bool]]) -> None:
            if token is not self._items_build_token or self._parent is None:
                return
            steps: Iterator[None] = build(plan)

            def step() -> None:
                if token is not self._items_build_token:
                    return  # a newer listing took over
                try:
                    next(steps)
                except StopIteration:
                    return
                except RuntimeError:
                    return  # the model or the tab was deleted meanwhile
                qt.QTimer.singleShot(0, step)

            step()

        if self.worker_thread is not None:
            # Stop it first: a bare wait() blocked the GUI thread until
            # the previous build had finished on its own.
            self.worker_thread.stop()  # type: ignore[attr-defined]
            self.worker_thread.wait()
        self.worker_thread = ProcessThread()
        self.worker_thread.setTerminationEnabled(True)
        self.worker_thread.finished.connect(completed)
        self.worker_thread.start()

    def _add_items_with_lines_to_tree(
        self, tree_model: qt.QStandardItemModel, directory: str, items: dict
    ) -> None:
        """Helper function for adding files to a tree view"""
        item_brush = qt.QBrush(
            qt.QColor(settings.get_theme()["fonts"]["default"]["color"])
        )
        item_font = settings.get_current_font()
        # Check if any files were found
        if items != {}:
            # Set the UNIX file format to the directory
            directory = directory.replace("\\", "/")
            """Adding the files"""
            label_brush = qt.QBrush(
                qt.QColor(settings.get_theme()["fonts"]["singlequotedstring"]["color"])
            )
            label_font = qt.QFont(
                settings.get("current_font_name"),
                settings.get("current_font_size"),
                qt.QFont.Weight.Bold,
            )
            # Create the base directory item that will hold all of the found files
            item_base_directory = qt.QStandardItem(directory)
            item_base_directory.setEditable(False)
            item_base_directory.setForeground(label_brush)
            item_base_directory.setFont(label_font)
            item_base_directory.setIcon(self.folder_icon)
            # Create the base directory object that will hold everything else
            base_directory = Directory(item_base_directory)
            # Create the files that will be added last directly to the base directory
            base_files = {}
            # Sort the the item list so that all of the directories are before the files
            items_list = list(items.keys())
            sorted_items = self._sort_item_list(items_list, directory)
            # Loop through the files while creating the directory tree
            for item_with_path in sorted_items:
                if os.path.isfile(item_with_path):
                    file = _relative_to_directory(item_with_path, directory)
                    file_name = os.path.basename(file)
                    directory_name = os.path.dirname(file)
                    # Strip the first "/" from the files directory
                    if directory_name.startswith("/"):
                        directory_name = directory_name[1:]
                    # Initialize the file item
                    item_file = qt.QStandardItem(file_name)
                    item_file.setEditable(False)
                    file_type = functions.get_file_type(file_name, check_content=False)
                    item_file.setIcon(functions.get_language_file_icon(file_type))  # type: ignore[arg-type]
                    item_file.setForeground(item_brush)
                    item_file.setFont(item_font)
                    # Add an atribute that will hold the full file name to the QStandartItem.
                    # It's a python object, attributes can be added dynamically!
                    item_file.full_name = item_with_path  # type: ignore[attr-defined]
                    for line in items[item_with_path]:
                        # Adjust the line numbering to Ex.Co. (1 to end)
                        line += 1
                        # Create the goto line item
                        item_line = qt.QStandardItem("line {:d}".format(line))
                        item_line.setEditable(False)
                        item_line.setIcon(self.goto_icon)
                        item_line.setForeground(item_brush)
                        item_line.setFont(item_font)
                        # Add the file name and line number as attributes
                        item_line.full_name = item_with_path  # type: ignore[attr-defined]
                        item_line.line_number = line  # type: ignore[attr-defined]
                        item_file.appendRow(item_line)
                    # Check if the file is in the base directory
                    if directory_name == "":
                        # Store the file item for adding to the bottom of the tree
                        base_files[file_name] = item_file
                    else:
                        # Check the previous file items directory structure
                        parsed_directory_list = directory_name.split("/")
                        # Create the new directories
                        current_directory = base_directory
                        for dir in parsed_directory_list:
                            # Check if the current loop directory already exists
                            if dir in current_directory.directories:
                                current_directory = current_directory.directories[dir]
                        # Add the file to the directory
                        current_directory.add_file(file_name, item_file)
                else:
                    directory_name = _relative_to_directory(item_with_path, directory)
                    # Strip the first "/" from the files directory
                    if directory_name.startswith("/"):
                        directory_name = directory_name[1:]
                    # Check the previous file items directory structure
                    parsed_directory_list = directory_name.split("/")
                    # Create the new directories
                    current_directory = base_directory
                    for dir in parsed_directory_list:
                        # Check if the current loop directory already exists
                        if dir in current_directory.directories:
                            current_directory = current_directory.directories[dir]
                        else:
                            # Create the new directory item
                            item_new_directory = qt.QStandardItem(dir)
                            item_new_directory.setEditable(False)
                            item_new_directory.setIcon(self.folder_icon)
                            item_new_directory.setForeground(item_brush)
                            item_new_directory.setFont(item_font)
                            # Add an indicating attribute that shows the item is a directory.
                            # It's a python object, attributes can be added dynamically!
                            item_new_directory.is_dir = True  # type: ignore[attr-defined]
                            current_directory = current_directory.add_directory(
                                dir, item_new_directory
                            )
            # Add the base level files from the stored dictionary, first sort them
            for file_key in sorted(base_files, key=_sort_key):
                base_directory.add_file(file_key, base_files[file_key])
            tree_model.appendRow(item_base_directory)
            # Expand the base directory item
            self.expand(item_base_directory.index())
            # Resize the header so the horizontal scrollbar will have the correct width
            self.resize_horizontal_scrollbar()
        else:
            item_no_files_found = qt.QStandardItem("No items found")
            item_no_files_found.setEditable(False)
            item_no_files_found.setIcon(self.get_node_icon("nothing"))
            item_no_files_found.setForeground(item_brush)
            item_no_files_found.setFont(item_font)
            tree_model.appendRow(item_no_files_found)

    def display_directory_tree(self, directory: str) -> None:
        """
        Display the selected directory in a tree view structure
        """
        # Store the current directory for auto-refresh
        self._current_directory = directory  # type: ignore[assignment]
        # Update the file watcher to watch this directory. (No mute flag is
        # needed around this: QFileSystemWatcher never emits from inside
        # removePaths/addPath.)
        watched = self.__file_watcher.directories()
        if watched:
            self.__file_watcher.removePaths(watched)
        if os.path.isdir(directory) and not self.__file_watcher.addPath(directory):
            print(
                "ExCo: cannot watch '{}' for changes; the tree will not "
                "refresh on its own.".format(directory),
                file=sys.stderr,
            )
        # Set the tree display type to FILES
        self.set_display_type(constants.TreeDisplayType.FILES)
        # Create the walk generator that returns all files/subdirectories
        try:
            walk_generator = os.walk(directory)
        except Exception:
            self.main_form.display.repl_display_message(
                "Invalid directory!", message_type=constants.MessageType.ERROR
            )
            return
        # Initialize and display the search options
        tree_model = self._init_found_files_options(
            None, directory, custom_text="DISPLAYING ALL FILES/SUBDIRECTORIES"
        )

        class ProcessThread(qt.QThread):
            finished = qt.pyqtSignal(list)
            stop_flag = False

            def stop(self) -> None:
                self.stop_flag = True

            def run(self) -> None:
                # Initialize the list that will hold both the directories and files
                found_items = []
                for item in walk_generator:
                    if self.stop_flag:
                        return

                    base_directory = item[0]
                    for _dir in item[1]:
                        found_items.append(
                            os.path.join(base_directory, _dir).replace("\\", "/")
                        )
                    for file in item[2]:
                        found_items.append(
                            os.path.join(base_directory, file).replace("\\", "/")
                        )
                self.finished.emit(found_items)

        def completed(items: list) -> None:
            # Add the items to the treeview
            self._add_items_to_tree(tree_model, directory, items)

        def hide_wait() -> None:
            # The worker's finished signal fires on its last line, so the tab
            # spinner is cleared before the items are added to the model.
            parent: Any = self._parent
            parent._set_wait_animation(parent.indexOf(self), False)

        if self.worker_thread is not None:
            # Stop it first: a bare wait() blocked the GUI thread until the
            # previous walk -- of a whole drive, possibly -- had finished.
            # The file watcher lands here 100 ms after any change.
            self.worker_thread.stop()  # type: ignore[attr-defined]
            self.worker_thread.wait()
        self._parent._set_wait_animation(self._parent.indexOf(self), True)  # type: ignore[attr-defined]
        self.worker_thread = ProcessThread()
        self.worker_thread.setTerminationEnabled(True)
        self.worker_thread.finished.connect(hide_wait)
        self.worker_thread.finished.connect(completed)
        self.worker_thread.start()

    def display_found_files(
        self, search_text: str, found_files: list, directory: str
    ) -> None:
        """
        Display files that were found using the 'functions' module's
        find_files function
        """
        # Check if found files are valid
        if found_files == None:
            self.main_form.display.repl_display_message(
                "Error in finding files!", message_type=constants.MessageType.WARNING
            )
            return
        # Set the tree display type to FILES
        self.set_display_type(constants.TreeDisplayType.FILES)
        # Initialize and display the search options
        tree_model = self._init_found_files_options(search_text, directory)
        # Sort the found file list
        found_files.sort(key=_sort_key)
        # Add the items to the treeview
        self._add_items_to_tree(tree_model, directory, found_files)

    def display_found_files_with_lines(
        self,
        search_title: str,
        search_text: str,
        search_dir: str,
        case_sensitive: bool,
        search_subdirs: bool,
        break_on_find: bool,
        file_filter: str,
    ) -> None:
        """
        Display files with lines that were found using the 'functions'
        module's find_in_files function
        """
        # Set the tree display type to NODE
        self.set_display_type(constants.TreeDisplayType.FILES_WITH_LINES)
        # Initialize and display the search options
        tree_model = self._init_found_files_options(search_title, search_dir)

        class ProcessThread(qt.QThread):
            finished = qt.pyqtSignal(dict)
            error = qt.pyqtSignal(str)
            stop_flag = False

            def stop(self) -> None:
                self.stop_flag = True

            def stopped(self) -> bool:
                return self.stop_flag

            def run(self) -> None:
                # Initialize the list that will hold both the directories and files
                found_items = functions.find_files_with_text_enum(
                    search_text,
                    search_dir,
                    case_sensitive,
                    search_subdirs,
                    break_on_find,
                    file_filter,
                    self.stopped,
                )
                if isinstance(found_items, dict):
                    self.finished.emit(found_items)
                else:
                    self.error.emit(found_items)

        # Each search gets a generation number, and its result handlers act
        # only while their generation is still the newest. Starting a search
        # while another runs stops the old thread, and
        # 'find_files_with_text_enum' then returns "Search canceled!", which
        # the old thread emitted as an error. That queued signal reached the
        # GUI thread *after* the new search had started. It showed a bogus
        # error, wrote an error row into the abandoned model, and its
        # 'reset()' hid the *new* search's wait animation. Disconnecting the
        # old thread (below) is not enough on its own, because a queued
        # signal that was already posted is still delivered.
        self._find_in_files_generation: int = (
            getattr(self, "_find_in_files_generation", 0) + 1
        )
        search_generation: int = self._find_in_files_generation

        def is_current_search() -> bool:
            return search_generation == self._find_in_files_generation

        def reset() -> None:
            # Resize the header so the horizontal scrollbar will have the correct width
            self.resize_horizontal_scrollbar()
            # Hide the wait animation
            if self._parent is not None:
                self._parent._set_wait_animation(self._parent.indexOf(self), False)  # type: ignore[attr-defined]

        def completed(found_items: dict) -> None:
            # A superseded search must not touch the tree or the spinner
            if not is_current_search():
                return
            # Check if the TreeDisplay underlying C++ object is alive
            if self._parent is None:
                reset()
                return
            # Check of the function return is valid
            if found_items == {}:
                message = "No files found!"
                # Check if any files were found
                self.main_form.display.repl_display_message(
                    message, message_type=constants.MessageType.WARNING
                )
                self.main_form.display.write_to_statusbar(message, 2000)
                # Display error in tree widget
                brush = qt.QBrush(
                    qt.QColor(settings.get_theme()["fonts"]["error"]["color"])
                )
                font = qt.QFont(
                    settings.get("current_font_name"),
                    settings.get("current_font_size"),
                    qt.QFont.Weight.Bold,
                )
                error_item = qt.QStandardItem(message)
                error_item.setEditable(False)
                error_item.setForeground(brush)
                error_item.setFont(font)
                tree_model.appendRow(error_item)
                reset()
                return
            # Add the items with lines to the treeview
            self._add_items_with_lines_to_tree(tree_model, search_dir, found_items)
            reset()

        def error(message: str) -> None:
            # A superseded (cancelled) search must not report its
            # "Search canceled!" or touch the tree / spinner
            if not is_current_search():
                return
            try:
                # Check if any files were found
                self.main_form.display.repl_display_error(message)
                self.main_form.display.write_to_statusbar(message, 2000)
                # Display error in tree widget
                brush = qt.QBrush(
                    qt.QColor(settings.get_theme()["fonts"]["error"]["color"])
                )
                font = qt.QFont(
                    settings.get("current_font_name"),
                    settings.get("current_font_size"),
                    qt.QFont.Weight.Bold,
                )
                error_item = qt.QStandardItem(message)
                error_item.setEditable(False)
                error_item.setForeground(brush)
                error_item.setFont(font)
                tree_model.appendRow(error_item)
                reset()
            except Exception:
                # The error display itself failed (e.g. the tab is gone);
                # nothing more to show, but leave a trace.
                traceback.print_exc()

        if self.worker_thread is not None:
            self.worker_thread.stop()  # type: ignore[attr-defined]
            self.worker_thread.wait()
            # Detach the previous search's handlers; a signal that was already
            # queued is filtered out by 'is_current_search' instead. The
            # previous worker may be one of this tab's other ProcessThread
            # types, which have no 'error' signal, hence 'getattr'.
            for signal_name in ("finished", "error"):
                old_signal: Any = getattr(self.worker_thread, signal_name, None)
                if old_signal is None:
                    continue
                try:
                    old_signal.disconnect()
                except (TypeError, RuntimeError):
                    pass
        self._parent._set_wait_animation(self._parent.indexOf(self), True)  # type: ignore[attr-defined]
        self.worker_thread = ProcessThread()
        self.worker_thread.setTerminationEnabled(True)
        self.worker_thread.finished.connect(completed)
        self.worker_thread.error.connect(error)
        self.worker_thread.start()

    def display_replacements_in_files(
        self, search_text: str, replace_text: str, replaced_files: dict, directory: str
    ) -> None:
        """
        Display files with lines that were replaces using the 'functions'
        module's replace_text_in_files_enum function
        """
        # Check if found files are valid
        if replaced_files == None:
            self.main_form.display.repl_display_message(
                "Error in finding files!", message_type=constants.MessageType.WARNING
            )
            return
        # Set the tree display type to NODE
        self.set_display_type(constants.TreeDisplayType.FILES_WITH_LINES)
        # Initialize and display the search options
        tree_model = self._init_replace_in_files_options(
            search_text, replace_text, directory
        )
        # Add the items with lines to the treeview
        self._add_items_with_lines_to_tree(tree_model, directory, replaced_files)


if data.platform == "Windows":
    import win32api


class TreeDisplayBase(TreeTabBase):
    """
    Container for a file-explorer style tree tab.

    The tree itself is a TreeViewBase child: it is what receives the key
    releases, the mouse presses and the delegate callbacks, so the event filter
    and the press handler live on the view and reach the tab through the
    references below.
    """

    # Class variables
    _parent: qt.QWidget = None  # type: ignore[assignment]
    main_form: Any = None
    name: str = ""
    savable: constants.CanSave = constants.CanSave.NO  # type: ignore[assignment]
    tree_menu: Any = None
    internals: components.internals.Internals | None = None
    default_menu_font: qt.QFont | None = None

    def __del__(self) -> None:
        try:
            try:
                model = self.model()
                if model:
                    root = model.invisibleRootItem()  # type: ignore[attr-defined]
                    # Snapshot first, then clear deepest items first: removing
                    # rows frees their items, which would break a lazy walk
                    # (and a parent has to outlive its children's clean-up).
                    # The old loops removed rows by ascending index, so every
                    # other row survived, and the second loop called
                    # 'removeRow(column)' instead of removing columns.
                    for item in reversed(list(self.iterate_items(root))):
                        if item is None:
                            continue
                        try:
                            item.setData(None)
                            item.removeRows(0, item.rowCount())
                        except RuntimeError:
                            # Already freed together with its parent
                            continue
            except Exception:
                pass
            # Clean up the tree model
            try:
                self._clean_model()
            except Exception:
                pass
            # Disconnect signals
            try:
                self.tree.doubleClicked.disconnect()
                self.tree.expanded.disconnect()
            except Exception:
                pass
            self._parent = None  # type: ignore[assignment]
            self.main_form = None
            self.internals = None
            if self.tree_menu is not None:
                self.tree_menu.setParent(None)
                self.tree_menu = None
            # The rows were hidden by the filter, not deleted: un-hide them
            # before the view goes, so a re-attached tab is not blank.
            try:
                self.row_filter.detach()
            except Exception:
                pass
            # Clean up self
            self.setParent(None)
            self.deleteLater()
        except Exception:
            pass

    def __init__(self, parent: qt.QWidget, main_form: Any, name: str) -> None:
        # Initialize the superclass
        super().__init__(parent, main_form, name)
        # Initialize everything else
        self.internals = components.internals.Internals(
            parent=parent, tab_widget=parent
        )
        # Set default font
        self.setFont(settings.get_current_font())
        # The tree, and the filter bar above it
        self.tree = TreeViewBase(self)
        self.tree.main_form = main_form
        self.tree._parent = parent  # type: ignore[assignment]
        self.tree.name = name
        self.tree.key_release_lock = False
        self._assemble("Filter files")
        # The rows are hidden in place, so a model index is a view index
        self.row_filter = components.treefilter.HiddenRowFilter(
            self, self._always_visible_row
        )
        # Set the icon size for every node
        self.update_icon_size()
        # Set the nodes to be animated on expand/contract
        self.tree.setAnimated(True)
        # Disable node expansion on double click
        self.tree.setExpandsOnDoubleClick(False)
        # Install event filter. The key releases arrive at the view, so the
        # filter is installed on the view as well.
        self.tree.installEventFilter(self.tree)
        # Set the item delegate
        self.tree.setItemDelegate(TreeViewBase.CustomItemDelegate())
        # Relay the view's key releases to the tab's own signal
        self.tree.key_release_signal.connect(self.key_release_signal)
        # Presses and key releases are delivered to the view, and both handlers
        # need the tab's references.
        self.tree.key_release_handler = self._on_key_release
        self.tree.pressed_handler = self._on_mouse_pressed
        self.tree.commit_handler = self._on_commit_data
        self.tree.editor_closed_handler = self._on_editor_closed

    def _always_visible_row(self, item: qt.QStandardItem) -> bool:
        """Whether *item* bypasses the filter. Overridden per tree."""
        return False

    def _on_commit_data(self, editor: qt.QWidget) -> None:
        """The view is about to write an editor's text into the model."""
        return None

    def _on_editor_closed(self, editor: qt.QWidget) -> None:
        """The view's editor closed, whether it committed or was reverted."""
        return None

    @qt.pyqtSlot(str, dict)
    def _on_key_release(self, key: str, modifiers: dict[str, bool]) -> None:
        """The view saw a key release. Subclasses act on it."""
        return None

    def _on_mouse_pressed(self, event: qt.QMouseEvent) -> None:
        """The view saw a press. Clear a selection that hit nothing."""
        index = self.tree.indexAt(event.pos())
        if index.isValid() == False:
            self.tree.clearSelection()
        # Set the focus
        self.setFocus()
        # Set the last focused widget to the parent basic widget
        self.main_form.last_focused_widget = self._parent
        # Set Save/SaveAs buttons in the menubar
        self._parent._set_save_status()  # type: ignore[attr-defined]
        # Reset the click&drag context menu action
        components.actionfilter.ActionFilter.clear_action()

    def _lock_key_release(self) -> None:
        self.tree.lock_key_release()  # type: ignore[attr-defined]

    def _unlock_key_release(self) -> None:
        self.tree.unlock_key_release()  # type: ignore[attr-defined]

    """
    Private/Internal functions
    """

    def create_standard_item(
        self,
        text: str,
        bold: bool = False,
        icon: qt.QIcon = None,  # type: ignore[assignment]
    ) -> qt.QStandardItem:
        # Font
        #        brush = qt.QBrush(qt.QColor(settings.get_theme()["fonts"]["keyword"]["color"]))
        font = settings.get_current_font()
        font.setBold(bold)
        # Item initialization
        item = qt.QStandardItem(text)
        item.setEditable(False)
        #        item.setForeground(brush)
        item.setFont(font)
        # Set icon if needed
        if icon is not None:
            item.setIcon(icon)
        return item

    def _create_menu(self) -> Menu:
        self.tree_menu = Menu(self)
        self.default_menu_font = self.tree_menu.font()
        return self.tree_menu

    def _clean_model(self) -> None:
        if self.model() is not None:
            self.model().setParent(None)  # type: ignore[union-attr]
            self.setModel(None)

    def _check_contents(self) -> None:
        # Update the horizontal scrollbar width
        self._resize_horizontal_scrollbar()

    def _resize_horizontal_scrollbar(self) -> None:
        """
        Resize the header so the horizontal scrollbar will have the correct width
        """
        for i in range(self.model().rowCount()):  # type: ignore[union-attr]
            self.resizeColumnToContents(i)

    """
    Overridden functions
    """

    def setFocus(
        self, reason: qt.Qt.FocusReason = qt.Qt.FocusReason.OtherFocusReason
    ) -> None:
        """
        Overridden focus event
        """
        # Execute the supeclass focus function
        super().setFocus(reason)
        # Check indication
        self.main_form.view.indication_check()

    """
    Public functions
    """

    def update_styles(self) -> None:
        self.update_icon_size()
        self.setFont(settings.get_current_font())
        self.update_filter_styles()

    def update_icon_size(self) -> None:
        self.setIconSize(
            functions.create_size(
                settings.get("tree_display_icon_size"),
                settings.get("tree_display_icon_size"),
            )
        )

    def iterate_items(self, root: qt.QStandardItem) -> Iterator[qt.QStandardItem]:
        """
        Iterator that returns all tree items recursively
        """
        if root is not None:
            stack = [root]
            while stack:
                parent = stack.pop(0)
                for row in range(parent.rowCount()):
                    for column in range(parent.columnCount()):
                        child = parent.child(row, column)
                        if child is not None:
                            yield child
                            if child.hasChildren():
                                stack.append(child)


# How many locations the explorer's back and forward stacks remember.
NAV_HISTORY_LIMIT: int = 100

# How long display_directory waits for its background scan before it lets the
# listing land later instead. A local directory answers well within it, so
# the call stays synchronous; a slow network share or an offline drive (whose
# scandir can block for a minute) no longer freezes the window.
LISTING_SYNC_WAIT_S: float = 0.25


class DirectoryEntry(NamedTuple):
    """One row of a listing, read off the GUI thread: plain data only."""

    name: str
    path: str
    is_dir: bool
    hidden: bool
    # The language key for the row's icon ('/' for a directory,
    # 'executable' for an executable without a language).
    file_type: str
    # (st_mtime_ns, st_size) of a file whose row shows the shell's own icon
    # (Windows, `components.osicons.OS_ICON_SUFFIXES`); None for every other
    # row. It versions the shared icon cache without a stat on the GUI thread.
    os_icon: tuple[int, int] | None = None


# The file type key of an executable, mapped to `functions.get_executable_icon`.
EXECUTABLE_FILE_TYPE: str = "executable"
# Any execute permission bit.
_EXECUTE_BITS: int = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
# Outside Windows, the extensions an executable may have: a program is
# normally named without one. The execute bit alone is no proof, since an
# NTFS or FAT mount marks every file executable, pictures and notes included.
EXECUTABLE_SUFFIXES: frozenset[str] = frozenset(
    {"", ".appimage", ".run", ".bin", ".out", ".elf"}
)


def _entry_stat(entry: "os.DirEntry[str]") -> os.stat_result | None:
    """The unfollowed stat of a scandir entry, or None if it cannot be read.

    On Windows it comes with the directory listing and needs no system call.
    """
    try:
        return entry.stat(follow_symlinks=False)
    except OSError:
        return None


def _entry_hidden(
    entry: "os.DirEntry[str]", info: os.stat_result | None = None
) -> bool:
    """Whether a scandir entry is hidden, from data scandir already read.

    On Windows the HIDDEN/SYSTEM attributes come with the directory listing
    (`st_file_attributes` of the unfollowed stat, which needs no extra system
    call), replacing a `GetFileAttributes` call per row. *info* is that stat
    when the caller already has it.
    """
    if data.platform == "Windows":
        if info is None:
            info = _entry_stat(entry)
            if info is None:
                return False
        attributes: int = getattr(info, "st_file_attributes", 0)
        return bool(
            attributes & (stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM)
        )
    return entry.name.startswith(".")


def _is_executable_entry(entry: "os.DirEntry[str]") -> bool:
    """Whether a (non-Windows) scandir entry is a regular file someone may run.

    It needs an execute bit and a name an executable has (see
    `EXECUTABLE_SUFFIXES`). The stat follows a symlink, as the explorer opens
    its target. Costs a system call, so it is asked only of files that have
    no language type.
    """
    if components.osicons.suffix(entry.name) not in EXECUTABLE_SUFFIXES:
        return False
    try:
        info: os.stat_result = entry.stat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and bool(info.st_mode & _EXECUTE_BITS)


def _read_directory(directory: str) -> list[DirectoryEntry]:
    """The entries of *directory*, read in one `scandir` pass. Raises OSError.

    Touches no Qt object, so it runs on a worker thread. The directory flag
    and (on Windows) the hidden attributes come with the listing itself; a
    row costs no system call of its own except for a symlink, whose target
    has to be checked (a symlink or junction is followed, as `isdir` did),
    and, outside Windows, for a file without a language type, whose execute
    bits decide whether it gets the executable icon.
    """
    with os.scandir(directory) as scan:
        found: list[os.DirEntry[str]] = list(scan)
    base: str = functions.unixify_path_keep_symlink(directory).rstrip("/")
    windows: bool = data.platform == "Windows"
    entries: list[DirectoryEntry] = []
    for entry in found:
        try:
            is_directory: bool = entry.is_dir()
        except OSError:
            is_directory = False
        full_path: str = base + "/" + entry.name
        info: os.stat_result | None = _entry_stat(entry) if windows else None
        os_icon: tuple[int, int] | None = None
        file_type: str
        if is_directory:
            file_type = "/"
        else:
            file_type = functions.get_file_type(full_path, check_content=False)
            if windows:
                if components.osicons.wants_os_icon(entry.name):
                    if info is not None:
                        os_icon = (info.st_mtime_ns, info.st_size)
                    if components.osicons.is_pe_icon_file(entry.name):
                        file_type = EXECUTABLE_FILE_TYPE
            elif file_type == "text" and _is_executable_entry(entry):
                file_type = EXECUTABLE_FILE_TYPE
        entries.append(
            DirectoryEntry(
                entry.name,
                full_path,
                is_directory,
                _entry_hidden(entry, info),
                file_type,
                os_icon,
            )
        )
    return entries


def _directory_vanished(path: str) -> bool:
    """Whether *path* is known to be no directory any more (deleted, renamed).

    Only "not found" and "not a directory" count. Any other error (a network
    share that is offline, a drive that is not ready, access denied) is no
    proof that the directory is gone, and the explorer must not walk away
    from a folder because of a short outage. Stats the path, so it belongs on
    a worker thread unless the path is known to be reachable.
    """
    try:
        return not stat.S_ISDIR(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except (OSError, ValueError):
        return False


def _nearest_existing_ancestor(path: str) -> str | None:
    """The closest parent of *path* that has not vanished, unixified.

    Walks up one level at a time ('C:/a/b/c' -> 'C:/a/b' -> 'C:/a' -> 'C:/'),
    so a whole deleted subtree is skipped in one go. None when even the root
    is gone (a removed drive). Stats each level, see '_directory_vanished'.
    """
    current: str = os.path.normpath(path)
    while True:
        parent: str = os.path.dirname(current)
        if not parent or parent == current:
            return None
        current = parent
        if not _directory_vanished(current):
            # Keep a symlink/junction on the way as the link path, the way
            # the explorer's own row paths do (no realpath).
            return functions.unixify_path_keep_symlink(current)


class _DirectoryScan:
    """One background read of a directory; *notify* runs when it is done.

    *notify* is called on the worker thread (the explorer turns it into a
    queued signal). `done` is set first, so a caller waiting on it with a
    timeout sees the result as soon as it exists.
    """

    def __init__(
        self, directory: str, notify: Callable[["_DirectoryScan"], None]
    ) -> None:
        self.directory: str = directory
        self.entries: list[DirectoryEntry] | None = None
        self.error: OSError | None = None
        # The directory's st_mtime_ns taken just before it is read (None if
        # it could not be stat'ed). The explorer only starts watching the
        # directory when the listing lands, so an entry created, deleted or
        # renamed while the read ran would never be reported by the watcher;
        # comparing this with the mtime at landing time catches that gap
        # (see TreeExplorer.__commit_listing). Written before 'done' is set,
        # so a reader that saw 'done' sees it.
        self.started_mtime_ns: int | None = None
        self.done: threading.Event = threading.Event()
        self._notify: Callable[["_DirectoryScan"], None] = notify
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            try:
                self.started_mtime_ns = os.stat(self.directory).st_mtime_ns
            except OSError:
                self.started_mtime_ns = None
            self.entries = _read_directory(self.directory)
        except OSError as error:
            self.error = error
        except Exception as error:  # a listing must never kill the thread
            self.error = OSError(str(error))
        finally:
            self.done.set()
            self._notify(self)


class _ListingRequest(NamedTuple):
    """A display_directory call, kept while its scan is still running."""

    directory: str
    disk: bool
    scroll_restore: bool
    # Back/Forward were moving through the stacks when it was asked for.
    traversing: bool
    # Called with the final result once the listing landed (or failed).
    then: Callable[[bool], None] | None
    scan: _DirectoryScan


# Watcher reloads: the first change after a quiet spell is shown after the
# short debounce, but a directory that keeps changing (a log written every
# 100 ms, a build's output) is reloaded at most once per minimum interval.
# The old timer restarted on every event, so a steady stream of changes could
# also hold the reload off for as long as it lasted.
WATCH_RELOAD_DEBOUNCE_MS: int = 100
WATCH_RELOAD_MIN_INTERVAL_MS: int = 500


# --- image preview in the tooltip -----------------------------------------
# Hovering an image file shows a thumbnail under the usual metadata. The
# thumbnail is decoded on a worker thread, straight to its target size.
IMAGE_PREVIEW_WIDTH: int = 320
IMAGE_PREVIEW_HEIGHT: int = 240
# Files above this size, and images with more pixels than the second limit
# (a decompression bomb decodes into gigabytes), are not decoded at all.
IMAGE_PREVIEW_MAX_BYTES: int = 64 * 1024 * 1024
IMAGE_PREVIEW_MAX_PIXELS: int = 100_000_000
# Formats worth a preview. The intersection with what Qt can read is used: the
# reader list also holds 'pdf' (it renders a page, which is not a thumbnail of
# the file) and a few formats that are not pictures to anyone.
IMAGE_PREVIEW_SUFFIXES: frozenset[str] = frozenset(
    {
        "png",
        "jpg",
        "jpeg",
        "jfif",
        "gif",
        "bmp",
        "webp",
        "ico",
        "svg",
        "svgz",
        "tif",
        "tiff",
        "tga",
        "icns",
    }
)
_previewable_suffixes: frozenset[str] | None = None


class ImagePreview(NamedTuple):
    """What the tooltip shows of an image.

    *width* and *height* are the image's own size. *png* is the thumbnail, or
    empty when the image is too large to decode (the size is still known).
    """

    width: int
    height: int
    png: bytes


def _is_previewable_image(path: str) -> bool:
    """Whether *path* has the suffix of an image Qt can read and we preview."""
    global _previewable_suffixes
    if _previewable_suffixes is None:
        readable: set[str] = {
            fmt.data().decode("ascii", "ignore").lower()
            for fmt in qt.QImageReader.supportedImageFormats()
        }
        _previewable_suffixes = IMAGE_PREVIEW_SUFFIXES & readable
    return os.path.splitext(path)[1].lstrip(".").lower() in _previewable_suffixes


def _build_image_preview(path: str) -> ImagePreview | None:
    """The thumbnail of the image at *path*, or None when it cannot be read.

    Runs on a worker thread, so it deals in QImage and bytes only (a QPixmap
    belongs to the GUI thread). The header gives the size without decoding;
    a larger image is decoded *directly* to the thumbnail size, a smaller one
    is never enlarged, and an EXIF rotation is applied.
    """
    reader: qt.QImageReader = qt.QImageReader(path)
    reader.setAutoTransform(True)
    size: qt.QSize = reader.size()
    if not size.isValid() or size.width() <= 0 or size.height() <= 0:
        return None
    width: int = size.width()
    height: int = size.height()
    transformation: Any = reader.transformation()
    if transformation & qt.QImageIOHandler.Transformation.TransformationRotate90:
        width, height = height, width
    if width * height > IMAGE_PREVIEW_MAX_PIXELS:
        return ImagePreview(width, height, b"")
    if size.width() > IMAGE_PREVIEW_WIDTH or size.height() > IMAGE_PREVIEW_HEIGHT:
        reader.setScaledSize(
            size.scaled(
                IMAGE_PREVIEW_WIDTH,
                IMAGE_PREVIEW_HEIGHT,
                qt.Qt.AspectRatioMode.KeepAspectRatio,
            )
        )
    image: qt.QImage = reader.read()
    if image.isNull():
        return None
    buffer: qt.QBuffer = qt.QBuffer()
    buffer.open(qt.QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        return None
    png_bytes: bytes = buffer.data().data()
    return ImagePreview(width, height, png_bytes)


def _rich_preview_tooltip(text: str, preview: ImagePreview) -> str:
    """The metadata *text* as a rich-text tooltip with the preview under it.

    The text is escaped (a file name may hold '&'), kept on one line per entry
    as the plain tooltip is, and the thumbnail is embedded as a data: URI so
    nothing is read from disk again.
    """
    body: str = html.escape(text).replace("\n", "<br>")
    body += "<br>Dimensions: {} x {}".format(preview.width, preview.height)
    if preview.png:
        body += '<br><img src="data:image/png;base64,{}">'.format(
            base64.b64encode(preview.png).decode("ascii")
        )
    return '<html><div style="white-space: nowrap">{}</div></html>'.format(body)


# Height of the repository line below the footer buttons.
VCS_ROW_HEIGHT: int = 20
# Height of the progress row shown while a background paste or delete runs.
PASTE_PROGRESS_ROW_HEIGHT: int = 24
# Elision width used before the progress row has been laid out for the first
# time. Once it has, the label's real width is used instead.
PROGRESS_LABEL_FALLBACK_WIDTH: int = 160
# Horizontal padding of the repository label, both sides together (the
# footer stylesheet uses half of it on each side).
VCS_LABEL_PADDING: int = 8
# The Places button is wider than the other footer buttons: its icon is the
# home icon with the feather chevron-down after it (`_places_icon`).
PLACES_ICON_SIZE: qt.QSize = qt.QSize(27, 16)
PLACES_BUTTON_WIDTH: int = 35
# Where the chevron's 14 px box starts: the glyph fills the middle of its
# box, so this leaves about 3 px between the house and the chevron.
PLACES_CHEVRON_X: int = 15


class NavLocation(NamedTuple):
    """Somewhere the explorer can be: a directory, or the drive list.

    ``path`` is None for the Computer (drives) view. ``disk`` is what
    ``display_directory`` needs to rebuild a drive's own listing.
    """

    path: str | None
    disk: bool = False


# Feather glyph per repository-menu entry, keyed by the label prefix that
# StatusSnapshot.copy_entries emits. Separators (None) and any label that does
# not start with a known prefix simply carry no icon.
_VCS_MENU_ICONS: tuple[tuple[str, str], ...] = (
    ("Copy branch name", "git-branch"),
    ("Copy bookmark", "bookmark"),
    ("Copy upstream", "upload-cloud"),
    ("Copy full commit hash", "hash"),
    ("Copy short commit hash", "git-commit"),
    ("Copy tag", "tag"),
    ("Copy repository path", "folder"),
)


def _feather_icon(name: str) -> qt.QIcon:
    """A feather glyph that stays visible on this theme's panel backgrounds

    The chrome (footer bar, menus) is light on the Air theme and dark on every
    other bundled theme, the same split StyleSheetTreeWidget uses for its
    branch chevrons, so Air takes the mid-grey set and the rest the light-grey
    one; the black set would disappear on the dark backgrounds.
    """
    variant: str = (
        "air-grey" if settings.get_theme()["name"] == "Air" else "air-light-grey"
    )
    return functions.create_icon("feather/{}/{}.svg".format(variant, name))


def _places_icon() -> qt.QIcon:
    """The Places button's icon: the home icon, then the feather chevron-down

    One icon rather than an icon plus text: a QPushButton renders no rich
    text, and its own menu indicator needs setMenu(). The chevron comes in
    the theme's variant (`_feather_icon`), so the icon is rebuilt on a theme
    change. It is drawn once per device pixel ratio, so it stays sharp on a
    scaled screen; QIcon.paint renders each part at the painter's ratio.
    """
    home: qt.QIcon = functions.create_icon("tango_icons/go-home.png")
    chevron: qt.QIcon = _feather_icon("chevron-down")
    width: int = PLACES_ICON_SIZE.width()
    height: int = PLACES_ICON_SIZE.height()
    icon: qt.QIcon = qt.QIcon()
    for ratio in (1.0, 2.0):
        pixmap: qt.QPixmap = qt.QPixmap(round(width * ratio), round(height * ratio))
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(qt.Qt.GlobalColor.transparent)
        painter: qt.QPainter = qt.QPainter(pixmap)
        home.paint(painter, qt.QRect(0, 0, height, height))
        # Set a little low, the chevron sits level with the house's walls
        chevron.paint(painter, qt.QRect(PLACES_CHEVRON_X, 3, 14, 14))
        painter.end()
        icon.addPixmap(pixmap)
    return icon


class TreeExplorer(TreeDisplayBase):
    # Item type enumeration
    class ItemType(enum.Enum):
        FILE = enum.auto()
        DIRECTORY = enum.auto()
        BASE_DIRECTORY = enum.auto()
        DISK = enum.auto()
        NEW_FILE = enum.auto()
        NEW_DIRECTORY = enum.auto()
        RENAME_FILE = enum.auto()
        RENAME_DIRECTORY = enum.auto()
        COMPUTER = enum.auto()

    # Signals
    open_file_signal = qt.pyqtSignal(str)
    open_file_hex_signal = qt.pyqtSignal(str)
    open_file_markdown_signal = qt.pyqtSignal(str)
    # A worker-thread directory-size scan finished (path, full tooltip text).
    __tooltip_ready = qt.pyqtSignal(str, object)
    # A worker-thread image thumbnail is ready (path, file signature, preview).
    __preview_ready = qt.pyqtSignal(str, object, object)
    # A worker read an executable's shell icon (path, file signature,
    # list[QImage] | None).
    __os_icon_ready = qt.pyqtSignal(str, object, object)
    # A background directory scan finished (the _DirectoryScan).
    __listing_scanned = qt.pyqtSignal(object)
    # A worker-thread poll fingerprint is ready (directory, fingerprint). The
    # fingerprint is a 64-bit hash: an `int` signal argument is a 32-bit C++
    # int and would truncate it, so it travels as a Python object.
    __vcs_poll_result = qt.pyqtSignal(str, object)
    # A worker checked whether the shown directory still exists:
    # (directory, (vanished: bool, nearest existing ancestor: str | None)).
    __shown_directory_checked = qt.pyqtSignal(str, object)
    # Instance variables (set in __init__)
    __tooltip_cache: dict[str, str]
    __tooltip_inflight: set[str]
    __tooltip_complete: set[str]
    __tooltip_current: tuple[str, qt.QPoint] | None
    __preview_cache: dict[str, tuple[tuple[int, int], ImagePreview | None]]
    __preview_inflight: set[str]
    # Rows of the shown listing that show a shell icon: path -> signature.
    __os_icon_rows: dict[str, tuple[int, int]]
    # Cache keys of the shell icons being read.
    __os_icon_inflight: set[str]

    # Attributes
    current_viewed_directory: str | None = None
    default_menu_font: qt.QFont | None = None
    base_item: qt.QStandardItem | None = None
    added_item: qt.QStandardItem | None = None
    renamed_item: qt.QStandardItem | None = None
    # The root row doubles as the path of the listing: a press on it opens an
    # editor holding the full path, and a confirmed, readable path points the
    # whole view at that directory. While it is open these fields hold the
    # row, its original label and path and the live editor, so that Escape or
    # a press anywhere else can put everything back exactly as it was.
    editing_root_item: qt.QStandardItem | None = None
    __root_edit_text: str = ""
    __root_edit_path: str = ""
    __root_edit_editor: qt.QLineEdit | None = None
    __root_edit_cancelled: bool = False
    __pending_root_path: str | None = None
    # The cut/copy clipboard is deliberately shared by every explorer tab, so
    # an item cut in one tab can be pasted into another. Only a cut that
    # actually moved something releases it -- the sources are gone by then --
    # while a copy keeps it, so the same selection can be pasted into as many
    # directories as wanted. The same items are published on the system
    # clipboard (see components.osclipboard), which is what lets the OS file
    # manager paste them, and its own copies and cuts are pasted from here.
    cut_items: list[types.SimpleNamespace] | None = None
    copy_items: list[types.SimpleNamespace] | None = None
    open_in_explorer_text: str = "Open in explorer"
    __last_changed_path: str | None = None
    # A listing rebuild asked for from inside itemChanged, run once the event
    # loop is back (see __refresh_later).
    __refresh_queued: bool = False
    # A watcher reload that arrived while an editor was open; it runs when
    # the editor closes (see __directory_process).
    __reload_after_edit: bool = False
    # When the last watcher reload ran (time.monotonic), for the rate limit.
    __last_watch_reload: float = 0.0
    # A slow listing finished while an inline editor was open.
    __landing_after_edit: bool = False
    # Icons per (file type, hidden): building one per row, and fading a fresh
    # 256 px pixmap for every hidden row, dominated a large listing.
    __row_icons: dict[tuple[str, bool], qt.QIcon]
    # Instance variables (set in __init__)
    project_icon: qt.QIcon
    file_icon: qt.QIcon
    folder_icon: qt.QIcon
    disk_icon: qt.QIcon
    computer: qt.QIcon
    goto_icon: qt.QIcon
    directory_changed_timer: qt.QTimer
    vcs_label: qt.QLabel
    vcs_row: qt.QWidget
    vcs_row_layout: qt.QHBoxLayout
    footer_buttons: qt.QWidget
    action_button: qt.QPushButton
    __action_menu: Menu | None = None
    __vcs_menu: Menu | None = None
    nav_back_button: qt.QPushButton
    nav_forward_button: qt.QPushButton
    nav_up_button: qt.QPushButton
    nav_places_button: qt.QPushButton
    __places_menu: Menu | None = None
    __nav_back: list[NavLocation]
    __nav_forward: list[NavLocation]
    __nav_current: NavLocation | None
    __nav_traversing: bool
    __vcs_repo: components.vcsstatus.RepoInfo | None
    __vcs_key: str | None
    __vcs_snapshot: components.vcsstatus.StatusSnapshot | None
    # The poll baseline from the last answer; None until one arrives.
    __vcs_fingerprint: int | None
    __vcs_poll_pending: bool
    # Status requests made so far; `refresh_view` compares it to see whether
    # the listing it asked for re-queried the repository.
    __vcs_requests: int
    # A shown-directory existence check is running on the hover pool.
    __vanish_check_pending: bool
    # Shared background-operation state. The workers are deliberately not
    # QThreads: the coordinator's queued signals deliver results on the GUI
    # thread.
    paste_progress_row: qt.QWidget
    paste_progress_label: qt.QLabel
    paste_progress_bar: qt.QProgressBar
    paste_cancel_button: qt.QPushButton
    __paste_worker: _PasteWorker | None
    __paste_cancel_event: threading.Event | None
    __paste_active: bool
    __paste_destination: str | None
    __paste_token: object | None
    # The same hidden footer row and cancel button serve deletes as well.
    __delete_worker: _DeleteWorker | None
    __delete_cancel_event: threading.Event | None
    __delete_active: bool
    __delete_viewed_directory: str | None
    __delete_token: object | None
    __delete_verb: str

    def __init__(self, parent: qt.QWidget, main_form: Any) -> None:
        # Initialize the superclass
        super().__init__(parent, main_form, "Tree Explorer")
        self.setAnimated(True)
        self.setObjectName("TreeExplorer")
        self.setSelectionMode(qt.QAbstractItemView.SelectionMode.ExtendedSelection)
        # Icons
        self.project_icon = functions.create_icon("tango_icons/sessions.png")
        self.file_icon = functions.create_icon("tango_icons/file.png")
        self.folder_icon = functions.create_icon("tango_icons/document-open.png")
        self.disk_icon = functions.create_icon("tango_icons/harddisk.png")
        self.computer = functions.create_icon("tango_icons/computer.png")
        self.goto_icon = functions.create_icon("tango_icons/edit-goto.png")
        # Connect signals
        self.tree.doubleClicked.connect(self.__item_double_click)
        self.key_release_signal.connect(self.__keyrelease_slot)
        # Internals
        self.internals.set_icon(  # type: ignore[union-attr]
            self, functions.create_icon("tango_icons/system-show-cwd-tree-blue.png")
        )
        # File watcher: to watch for displayed directory modifications
        self.__file_watcher = qt.QFileSystemWatcher(self)
        self.__file_watcher.directoryChanged.connect(self.__directory_changed)
        # Let go of the watch while Ex.Co. renames an ancestor directory
        # (see components/watchrelease.py).
        components.watchrelease.register(self)
        self.__paste_release: components.watchrelease.ReleaseToken = []
        self.directory_changed_timer = qt.QTimer(self)
        self.directory_changed_timer.setInterval(WATCH_RELOAD_DEBOUNCE_MS)
        self.directory_changed_timer.setSingleShot(True)
        self.__row_icons = {}
        # Directory reads run on worker threads (see display_directory).
        self.__scans: dict[str, _DirectoryScan] = {}
        self.__pending_listing: _ListingRequest | None = None
        self.__prescanned: _DirectoryScan | None = None
        self.__listing_scanned.connect(self.__on_listing_scanned)
        self.directory_changed_timer.timeout.connect(self.__directory_process)
        # Tooltips resolve lazily on first hover: the stat is cheap, the
        # recursive directory size runs on a worker thread. The caches are
        # cleared on every listing, so a stale size never survives a refresh.
        self.__tooltip_cache = {}
        self.__tooltip_inflight = set()
        self.__tooltip_complete = set()
        self.__tooltip_current = None
        self.__tooltip_ready.connect(self.on_tooltip_ready)
        # Image thumbnails for the tooltip: decoded on a worker thread, cached
        # per file version, cleared with the tooltips on every listing.
        self.__preview_cache = {}
        self.__preview_inflight = set()
        self.__preview_ready.connect(self.on_preview_ready)
        # Shell icons of executables: read on a worker thread for the rows
        # being painted, kept in the cache every explorer shares.
        self.__os_icon_rows = {}
        self.__os_icon_inflight = set()
        self.__os_icon_ready.connect(self.on_os_icon_ready)
        # Background pastes report through the shared coordinator, so the
        # single-paste guard survives a tab being closed mid-copy.
        self.__paste_worker = None
        self.__paste_cancel_event = None
        self.__paste_active = False
        self.__paste_destination = None
        self.__paste_token = None
        self.__delete_worker = None
        self.__delete_cancel_event = None
        self.__delete_active = False
        self.__delete_viewed_directory = None
        self.__delete_token = None
        self.__delete_verb = "Deleting"
        _PASTE.progress.connect(self.on_paste_progress)
        _PASTE.finished.connect(self.on_paste_finished)
        _PASTE.delete_progress.connect(self.on_delete_progress)
        _PASTE.delete_finished.connect(self.on_delete_finished)
        # Version-control state (git / Mercurial). The shared provider runs
        # the status command off the GUI thread; the rows are decorated by the
        # view's delegate through `_vcs_decoration`, never through the model.
        self.__vcs_repo = None
        self.__vcs_key = None
        self.__vcs_snapshot = None
        self.__vcs_fingerprint = None
        self.__vcs_poll_pending = False
        self.__vcs_requests = 0
        self.__vcs_poll_result.connect(self.__on_vcs_poll_result)
        vcs_provider = components.vcsstatus.provider()
        vcs_provider.status_ready.connect(self.__on_vcs_status)
        vcs_provider.metadata_changed.connect(self.__on_vcs_metadata)
        if data.signal_dispatcher is not None:
            data.signal_dispatcher.editor_file_saved.connect(self.__on_editor_saved)
        # An edit by another program changes nothing a watcher sees, so a
        # visible explorer compares a cheap fingerprint of its directory.
        self.__vcs_poll_timer = qt.QTimer(self)
        self.__vcs_poll_timer.setInterval(components.vcsstatus.POLL_INTERVAL_MS)
        self.__vcs_poll_timer.timeout.connect(self.__vcs_poll)
        # The same tick checks that the shown directory still exists. A
        # deleted folder is reported by the directory watcher, but a renamed
        # or moved one (also a recycle-bin delete) is not -- on Windows the
        # watcher stays silent and keeps watching the old path.
        self.__vanish_check_pending = False
        self.__shown_directory_checked.connect(self.__on_shown_directory_checked)
        self.__vcs_poll_timer.timeout.connect(self.__poll_shown_directory)
        self.__vcs_poll_timer.start()
        # Navigation history: where the view has been, and where Back/Forward go
        self.__nav_back = []
        self.__nav_forward = []
        self.__nav_current = None
        self.__nav_traversing = False
        # Create the top footer toolbar with action buttons
        self._create_footer_toolbar()
        self.__update_nav_buttons()
        # The filter is an on-demand tool: start with the bar hidden.
        self.set_filter_bar_visible(False)

    def _create_footer_toolbar(self) -> None:
        """Create the top footer toolbar with action buttons."""
        # The footer is one container (one border-bottom) holding two rows: the
        # 28 px row of buttons, and the repository line below it when there is one.
        self.footer = qt.QWidget(self)
        self.footer.setObjectName("TreeExplorerFooter")
        footer_rows = qt.QVBoxLayout(self.footer)
        footer_rows.setContentsMargins(0, 0, 0, 0)
        footer_rows.setSpacing(0)

        # The repository line ('git: main · 7b05e612 · 2M 1A'). On a wide tab it
        # sits at the right end of the button row; on a narrow one it is moved
        # into this row below the buttons (`__place_vcs_label`), so it never
        # takes width from them. The row is hidden whenever the label is not
        # in it, and outside a repository.
        self.vcs_row = qt.QWidget(self.footer)
        self.vcs_row.setObjectName("tree_explorer_vcs_row")
        self.vcs_row.setFixedHeight(VCS_ROW_HEIGHT)
        self.vcs_row.hide()
        self.vcs_row_layout = qt.QHBoxLayout(self.vcs_row)
        self.vcs_row_layout.setContentsMargins(8, 0, 8, 2)
        self.vcs_row_layout.setSpacing(0)
        self.vcs_label = qt.QLabel("", self.vcs_row)
        self.vcs_label.setObjectName("tree_explorer_vcs_label")
        self.vcs_label.hide()
        # Ignored, not Preferred, in *both* places: a QLabel asks for its whole
        # text as a minimum width, which would keep the explorer wide -- and,
        # inline, would stop it from ever getting narrow enough to move the
        # label down. It takes the room that is left and clips (the tooltip and
        # the menu have the full values).
        self.vcs_label.setSizePolicy(
            qt.QSizePolicy.Policy.Ignored, qt.QSizePolicy.Policy.Preferred
        )
        # The tool name is a link that opens the copy menu
        self.vcs_label.setTextInteractionFlags(
            qt.Qt.TextInteractionFlag.LinksAccessibleByMouse
        )
        self.vcs_label.setOpenExternalLinks(False)
        self.vcs_label.linkActivated.connect(self.__on_vcs_link)
        self.vcs_row_layout.addWidget(self.vcs_label)

        # The row of buttons, with a horizontal layout
        self.footer_buttons = qt.QWidget(self.footer)
        self.footer_buttons.setFixedHeight(28)
        footer_rows.addWidget(self.footer_buttons)
        footer_rows.addWidget(self.vcs_row)

        # The progress row is the last one, and hidden until a paste or delete
        # starts. It must stay last: the repository-line placement checks in
        # tree_vcs_test.py expect the button and repository rows at 0 and 1,
        # and a hidden row contributes nothing to the footer's size hint.
        self.paste_progress_row = qt.QWidget(self.footer)
        self.paste_progress_row.setObjectName("tree_explorer_paste_progress_row")
        self.paste_progress_row.setFixedHeight(PASTE_PROGRESS_ROW_HEIGHT)
        progress_layout: qt.QHBoxLayout = qt.QHBoxLayout(self.paste_progress_row)
        progress_layout.setContentsMargins(8, 0, 8, 2)
        progress_layout.setSpacing(components.treefilter.BAR_SPACING)
        self.paste_progress_label = qt.QLabel("", self.paste_progress_row)
        self.paste_progress_label.setObjectName("tree_explorer_paste_label")
        # Unlike the repository label this row has a stretching sibling, so a
        # stretch factor on the label is essential: without one the bar takes
        # all the space and the name is never painted. Expanding also keeps the
        # label's own size hint in the layout calculation; a hard minimum would
        # force the footer wider than a narrow tab.
        self.paste_progress_label.setSizePolicy(
            qt.QSizePolicy.Policy.Expanding, qt.QSizePolicy.Policy.Preferred
        )
        self.paste_progress_bar = qt.QProgressBar(self.paste_progress_row)
        self.paste_progress_bar.setObjectName("tree_explorer_paste_progress")
        self.paste_progress_bar.setTextVisible(True)
        self.paste_progress_bar.setAlignment(
            qt.Qt.AlignmentFlag.AlignHCenter | qt.Qt.AlignmentFlag.AlignVCenter
        )
        self.paste_cancel_button = qt.QPushButton("Cancel", self.paste_progress_row)
        self.paste_cancel_button.setObjectName("tree_explorer_paste_cancel")
        self.paste_cancel_button.setFixedHeight(18)
        self.paste_cancel_button.clicked.connect(self.__cancel_operation)
        progress_layout.addWidget(self.paste_progress_label, 1)
        progress_layout.addWidget(self.paste_progress_bar, 2)
        progress_layout.addWidget(self.paste_cancel_button)
        self.paste_progress_row.hide()
        footer_rows.addWidget(self.paste_progress_row)

        self.footer_layout = qt.QHBoxLayout(self.footer_buttons)
        self.footer_layout.setContentsMargins(8, 2, 8, 2)
        self.footer_layout.setSpacing(components.treefilter.BAR_SPACING)
        # No setAlignment() on this layout, deliberately: a layout with an
        # alignment shrinks to its own size hint, and the repository label (when
        # it is in this row) asks for no width at all (Ignored policy), so it
        # was laid out 0 px wide and the text was missing. The buttons are
        # fixed-size and fill the 24 px row exactly, so there is nothing to
        # align vertically anyway.

        # Navigation: back, forward, up, places
        self.nav_back_button = self._add_footer_button(
            functions.create_icon("tango_icons/go-previous.png"),
            "Back (Alt+Left)",
            self.navigate_back,
        )
        self.nav_forward_button = self._add_footer_button(
            functions.create_icon("tango_icons/go-next.png"),
            "Forward (Alt+Right)",
            self.navigate_forward,
        )
        self.nav_up_button = self._add_footer_button(
            functions.create_icon("tango_icons/go-up.png"),
            "Up (Alt+Up)",
            self.navigate_up,
        )
        self.nav_places_button = self._add_footer_places_button()
        # Separator
        self._make_vline()
        # Actions (new file / new directory) behind one popup button
        self.action_button = self._add_footer_action_button(
            _feather_icon("more-horizontal"),
            "Action",
        )
        # Separator
        self._make_vline()
        # Show/hide the filter bar
        self.filter_toggle = self._add_footer_button(
            functions.create_icon("tango_icons/system-search.png"),
            "Hide the filter field (Ctrl+Alt+F focuses it)",
            self.set_filter_bar_visible,
            checkable=True,
        )

        # The buttons stay packed to the left: this spacer takes the spare width
        # whenever the repository label is not in this row (it is on the line
        # below, or hidden). Inline, the label is added with stretch 1 and so
        # takes it instead -- with no stretch anywhere, a layout of fixed-size
        # widgets spreads them over the whole width.
        self.footer_layout.addStretch(0)

        # Apply theme-aware styling (border-bottom only, no side margins)
        self._apply_footer_theme(settings.get_theme())

        # Insert the footer above the tree. The filter bar, built by the base
        # class, stays between them so it appears directly under the footer.
        self.main_layout.insertWidget(0, self.footer)

    def _create_footer_button(
        self, icon: qt.QIcon, tooltip: str, checkable: bool = False
    ) -> qt.QPushButton:
        """Build a flat, icon-only button and put it in the footer bar."""
        button = qt.QPushButton(self.footer)
        button.setObjectName("tree_explorer_footer_button")
        button.setIcon(icon)
        button.setToolTip(tooltip)
        button.setFlat(True)
        button.setCheckable(checkable)
        button.setFixedSize(24, 24)
        button.setIconSize(qt.QSize(16, 16))
        self.footer_layout.addWidget(button)
        return button

    def _add_footer_button(
        self,
        icon: qt.QIcon,
        tooltip: str,
        function: Callable[..., Any],
        checkable: bool = False,
    ) -> qt.QPushButton:
        """Add a flat, icon-only action button to the footer bar."""
        button = self._create_footer_button(icon, tooltip, checkable)
        if checkable:
            button.toggled.connect(function)
        else:
            button.clicked.connect(function)
        return button

    def _add_footer_action_button(self, icon: qt.QIcon, tooltip: str) -> qt.QPushButton:
        """Add the footer's Action button: one button that pops up its menu

        The footer sits at the top of the tab, so the menu opens downward
        (the same as the repository label's copy menu).
        """
        button = self._create_footer_button(icon, tooltip)
        button.clicked.connect(lambda checked=False: self.__show_action_menu(button))
        return button

    def _add_footer_places_button(self) -> qt.QPushButton:
        """Add the footer's Places button: a dropdown of the standard places

        It replaced the Home button. A click only pops up the menu, whose
        first entry is Home; the chevron after the house says so. The menu is
        not attached with setMenu(): QPushButton then opens it with a blocking
        exec(), and builds it once, while this one is rebuilt on every click
        so that it follows folders that appeared or went away.
        """
        button = self._create_footer_button(_places_icon(), "Places")
        button.setIconSize(PLACES_ICON_SIZE)
        button.setFixedSize(PLACES_BUTTON_WIDTH, 24)
        button.clicked.connect(lambda checked=False: self.__show_places_menu(button))
        return button

    def __show_places_menu(self, button: qt.QPushButton) -> None:
        """The footer's Places menu: the user's and the system's standard
        places, plus Ex.Co.'s own (settings, working directory)

        Built from `components.standardplaces.current_places()` each time,
        so a folder that does not exist (or cannot be read) is simply not
        offered. The place being shown is checked and bold. Choosing one is a
        new navigation (`navigate_to_place`).
        """
        if self.__places_menu is not None:
            self.__places_menu.setParent(None)  # type: ignore[call-overload]
            self.__places_menu.deleteLater()
        menu: Menu = Menu(self)
        self.__places_menu = menu
        current: NavLocation | None = self.__nav_current
        group: str | None = None
        for place in components.standardplaces.current_places():
            if group is not None and place.group != group:
                menu.addSeparator()
            group = place.group
            # '&' would be taken for a mnemonic marker ("OneDrive - A&B")
            action: qt.QAction = qt.QAction(place.label.replace("&", "&&"), menu)
            action.setIcon(_feather_icon(place.icon))
            action.setToolTip("All drives" if place.path is None else place.path)
            location: NavLocation = NavLocation(place.path, place.path is None)
            if self.__nav_same(current, location):
                action.setCheckable(True)
                action.setChecked(True)
                # Only the weight is set, so the rest still comes from the
                # menu's own font
                bold: qt.QFont = qt.QFont()
                bold.setBold(True)
                action.setFont(bold)
            action.triggered.connect(
                lambda checked=False, place=place: self.navigate_to_place(place)
            )
            menu.addAction(action)
        origin: qt.QPoint = button.mapToGlobal(qt.QPoint(0, button.height()))
        menu.popup(origin)

    def __displayed_directory(self) -> str | None:
        """The directory the view is listing, or None when it lists none

        Answer it from the model's root row rather than from
        ``current_viewed_directory``: the Computer (drives) view has a root row
        without a path, and that variable still holds the folder the drive
        list was opened from, which is no longer what the view shows.
        """
        attributes: Any = getattr(self.base_item, "attributes", None)
        path: Any = getattr(attributes, "path", None)
        return path if isinstance(path, str) else None

    def __show_action_menu(self, button: qt.QPushButton) -> None:
        """The footer's Action menu: the displayed directory's own actions

        It carries the generic options the directory offers in the tree's
        right-click menu, so they are reachable without right-clicking the
        root row: create a file or a directory, paste, refresh, open the
        folder (file explorer / terminal), copy its path and update the CWD.
        Row-only entries (rename, delete, cut/copy of an item) stay in that
        item's own menu.
        """
        if self.__action_menu is not None:
            self.__action_menu.setParent(None)  # type: ignore[call-overload]
            self.__action_menu.deleteLater()
        menu: Menu = Menu(self)
        self.__action_menu = menu
        new_file_action: qt.QAction = qt.QAction("New file", menu)
        new_file_action.setIcon(functions.create_icon("tango_icons/document-new.png"))
        new_file_action.triggered.connect(self.new_file)
        menu.addAction(new_file_action)
        new_directory_action: qt.QAction = qt.QAction("New directory", menu)
        new_directory_action.setIcon(
            functions.create_icon("tango_icons/folder-new.png")
        )
        new_directory_action.triggered.connect(self.new_directory)
        menu.addAction(new_directory_action)

        directory: str | None = self.__displayed_directory()
        # Paste, only when the clipboard has something to paste into it
        if directory is not None and self.__has_pasteable_items():
            menu.addSeparator()
            paste_action: qt.QAction = qt.QAction("Paste", menu)
            paste_action.setIcon(functions.create_icon("tango_icons/edit-paste.png"))
            paste_action.triggered.connect(self.__paste_items)
            menu.addAction(paste_action)

        menu.addSeparator()
        refresh_action: qt.QAction = qt.QAction("Refresh view", menu)
        refresh_action.setIcon(functions.create_icon("tango_icons/view-refresh.png"))
        refresh_action.triggered.connect(self.refresh_view)
        menu.addAction(refresh_action)

        if directory is not None:

            def open_in_explorer() -> None:
                try:
                    if data.platform == "Windows":
                        os.startfile(directory)
                    else:
                        subprocess.Popen(["xdg-open", directory])
                except Exception:
                    self.main_form.display.repl_display_error(traceback.format_exc())

            explorer_action: qt.QAction = qt.QAction(self.open_in_explorer_text, menu)
            explorer_action.setIcon(
                functions.create_icon("tango_icons/document-open.png")
            )
            explorer_action.triggered.connect(open_in_explorer)
            menu.addAction(explorer_action)

            def open_in_terminal() -> None:
                self.main_form.open_terminal_in_directory(directory, self._parent)

            terminal_action: qt.QAction = qt.QAction("Open in Terminal", menu)
            terminal_action.setIcon(
                functions.create_icon("tango_icons/utilities-terminal.png")
            )
            terminal_action.triggered.connect(open_in_terminal)
            menu.addAction(terminal_action)

            def open_in_external_terminal() -> None:
                self.main_form.open_external_terminal(directory)

            external_terminal_action: qt.QAction = qt.QAction(
                "Open in External Terminal", menu
            )
            external_terminal_action.setIcon(
                functions.create_icon("tango_icons/utilities-terminal.png")
            )
            external_terminal_action.triggered.connect(open_in_external_terminal)
            menu.addAction(external_terminal_action)

            menu.addSeparator()

            def copy_path() -> None:
                clipboard = data.application.clipboard()
                clipboard.clear(mode=clipboard.Mode.Clipboard)
                clipboard.setText(directory, mode=clipboard.Mode.Clipboard)
                self.main_form.display.repl_display_message(
                    'Copied to clipboard: "{}"'.format(directory)
                )

            copy_path_action: qt.QAction = qt.QAction(
                "Copy directory path to clipboard", menu
            )
            copy_path_action.setIcon(functions.create_icon("tango_icons/edit-copy.png"))
            copy_path_action.triggered.connect(copy_path)
            menu.addAction(copy_path_action)

            def update_cwd() -> None:
                self.main_form.set_cwd(directory)

            cwd_action: qt.QAction = qt.QAction("Update CWD", menu)
            cwd_action.setIcon(functions.create_icon("tango_icons/update-cwd.png"))
            cwd_action.triggered.connect(update_cwd)
            menu.addAction(cwd_action)

            # The root row's editor: only a listing has one (not the drive list)
            if self.base_item is not None:
                root_item: qt.QStandardItem = self.base_item
                change_directory_action: qt.QAction = qt.QAction(
                    "Change directory", menu
                )
                change_directory_action.setIcon(self.goto_icon)
                change_directory_action.triggered.connect(
                    lambda checked=False: self.__start_root_edit(root_item)
                )
                menu.addAction(change_directory_action)

        origin: qt.QPoint = button.mapToGlobal(qt.QPoint(0, button.height()))
        menu.popup(origin)

    def _make_vline(self) -> None:
        """Add a thin vertical separator to the footer bar."""
        line = qt.QWidget(self.footer)
        line.setObjectName("tree_explorer_vline")
        line.setFixedWidth(1)
        self.footer_layout.addWidget(line)

    def _apply_footer_theme(self, theme: dict[str, Any]) -> None:
        """Style the footer bar with the colours of the active theme."""
        background = theme["linemargin"]["background"]
        border = theme["scrollbar"]["handle"]
        button_border = theme["indication"]["passiveborder"]
        hover = theme["indication"]["hover"]
        progressbar = theme["indication"]["progressbar"]
        # The bar's percentage is painted over the green chunk as well as the
        # groove. In three of the four bundled themes the (light) default
        # foreground gives ~1.5:1 against that chunk, so choose black or white
        # from the chunk's lightness. This also holds for user-made themes.
        progress_text: str = (
            "#000000"
            if qt.QColor(progressbar["chunk"]).lightness() >= 128
            else "#ffffff"
        )
        self.footer.setStyleSheet(
            f"""
#TreeExplorerFooter {{
    background-color: {background};
    border-bottom: 1px solid {border};
}}
QPushButton#tree_explorer_footer_button {{
    background: transparent;
    border: 1px solid {button_border};
    padding: 1px 3px;
}}
QPushButton#tree_explorer_footer_button:disabled {{
    border: 1px solid {border};
}}
QPushButton#tree_explorer_footer_button:hover {{
    background: {hover};
}}
QPushButton#tree_explorer_footer_button:checked {{
    background: {hover};
    border: 1px solid {theme["indication"]["activeborder"]};
}}
QWidget#tree_explorer_vline {{
    background-color: {border};
    min-width: 1px;
    max-width: 1px;
}}
QLabel#tree_explorer_vcs_label {{
    background: transparent;
    border: none;
    color: {theme["linemargin"]["foreground"]};
    padding: 0px {VCS_LABEL_PADDING // 2}px;
}}
QWidget#tree_explorer_paste_progress_row {{
    background-color: {background};
    border-bottom: 1px solid {border};
}}
QLabel#tree_explorer_paste_label {{
    background: transparent;
    border: none;
    color: {theme["linemargin"]["foreground"]};
}}
QProgressBar#tree_explorer_paste_progress {{
    background: {background};
    border: 1px solid {button_border};
    color: {progress_text};
    text-align: center;
}}
QProgressBar#tree_explorer_paste_progress::chunk {{
    background-color: {progressbar["chunk"]};
}}
QPushButton#tree_explorer_paste_cancel {{
    background: transparent;
    border: 1px solid {button_border};
    padding: 1px 6px;
    text-align: center;
    color: {theme["linemargin"]["foreground"]};
}}
QPushButton#tree_explorer_paste_cancel:hover {{
    background: {hover};
}}
QPushButton#tree_explorer_paste_cancel:disabled {{
    border: 1px solid {border};
}}
"""
        )
        # An explicit font, because re-parenting a widget under a stylesheet
        # drops the one it inherited: moved between the rows (`__place_vcs_label`)
        # the label came out as the application default, 9 pt Sans Serif, next to
        # a 10 pt Selawik tab. An explicit font survives the move, and it also
        # keeps `__vcs_label_width` independent of where the label is. This runs
        # on every style update, so a font change is followed.
        self.vcs_label.setFont(self.font())
        # A QLabel paints rich-text anchors with the application palette, not
        # the widget's, so the themed colour is embedded in the anchor markup
        # by __vcs_update_label. Refresh it now after a theme change.
        if self.__vcs_snapshot is not None:
            self.__vcs_update_label()

    def update_styles(self) -> None:
        """Re-apply the theme to the tree and the footer bar."""
        super().update_styles()
        self._apply_footer_theme(settings.get_theme())
        # The Places chevron comes in the theme's feather variant
        self.nav_places_button.setIcon(_places_icon())

    def new_file(self) -> None:
        """Create a new file in the current directory."""
        if not self.base_item:
            return
        create_file_item = self.create_standard_item(
            "", bold=False, icon=self.file_icon
        )
        create_file_item.attributes = self.__create_item_attribute(  # type: ignore[attr-defined]
            TreeExplorer.ItemType.NEW_FILE,
            self.current_viewed_directory,  # type: ignore[arg-type]
        )
        create_file_item.setEditable(True)
        self.base_item.appendRow(create_file_item)
        self.added_item = create_file_item
        index = create_file_item.index()
        self.scrollTo(index)
        self.start_editing_item(index)

    def new_directory(self) -> None:
        """Create a new directory in the current directory."""
        if not self.base_item:
            return
        create_directory_item = self.create_standard_item(
            "", bold=False, icon=self.folder_icon
        )
        create_directory_item.attributes = self.__create_item_attribute(  # type: ignore[attr-defined]
            TreeExplorer.ItemType.NEW_DIRECTORY,
            self.current_viewed_directory,  # type: ignore[arg-type]
        )
        create_directory_item.setEditable(True)
        self.base_item.appendRow(create_directory_item)
        self.added_item = create_directory_item
        index = create_directory_item.index()
        self.scrollTo(index)
        self.start_editing_item(index)

    def _always_visible_row(self, item: qt.QStandardItem) -> bool:
        """
        The rows the filter must never hide.

        The drive rows on the Windows view are the only way into a disk, and a
        filter that hid them would strand the user. The rows being created or
        renamed are on screen for the user to type into, so they stay too.
        (There is no '..' row to protect any more: leaving a directory is the
        footer's Up button, which no filter can touch.)

        The base directory row is deliberately *not* in the list. It is the one
        top-level row of a listing rather than a row among siblings, and an
        exempt row takes its whole subtree with it - exempting it would leave
        the filter with nothing to do. It stays by the ordinary rule: while a
        descendant matches.
        """
        if not hasattr(item, "attributes"):
            return False
        itype = getattr(item.attributes, "itype", None)
        if itype is None:
            return False
        return itype in (
            TreeExplorer.ItemType.DISK,
            TreeExplorer.ItemType.COMPUTER,
            TreeExplorer.ItemType.NEW_FILE,
            TreeExplorer.ItemType.NEW_DIRECTORY,
            TreeExplorer.ItemType.RENAME_FILE,
            TreeExplorer.ItemType.RENAME_DIRECTORY,
        )

    @qt.pyqtSlot(str)
    def __directory_changed(self, path: str) -> None:
        if self.__paste_active or self.__delete_active:
            # A background paste or delete changes the watched directory many
            # times. Rebuilding the model on each event would fight the worker;
            # its finish slot refreshes the view exactly once instead.
            return
        self.__last_changed_path = path
        self.__schedule_watch_reload()

    def __schedule_watch_reload(self) -> None:
        """Arrange one reload for the changes seen so far.

        A pending reload already covers a new event, so the timer is never
        restarted (restarting it let a steady stream of events postpone the
        reload indefinitely). The delay is the debounce, stretched so that
        reloads are at least WATCH_RELOAD_MIN_INTERVAL_MS apart.
        """
        if self.directory_changed_timer.isActive():
            return
        since_last_ms: float = (time.monotonic() - self.__last_watch_reload) * 1000
        delay: int = max(
            WATCH_RELOAD_DEBOUNCE_MS,
            int(WATCH_RELOAD_MIN_INTERVAL_MS - since_last_ms),
        )
        self.directory_changed_timer.start(delay)

    def __directory_process(self) -> None:
        path: str | None = self.__last_changed_path
        shown_directory: str | None = self.current_viewed_directory
        if path is None or shown_directory is None:
            return
        if self.__path_key(path) != self.__path_key(shown_directory) or (
            self.__nav_current is not None and self.__nav_current.path is None
        ):
            # The view has moved on (or shows the drive list) since the change
            # was seen: reloading would take it back to where it was.
            self.__last_changed_path = None
            return
        if self.__pending_listing is not None:
            # A listing is on its way and will show the directory as it is
            # then; a reload now would replace (and lose) a slow navigation.
            return
        if self.__editing_in_progress():
            # Rebuilding the model now would destroy the row being typed into
            # and the half-typed name with it. Reload once the editor closes.
            self.__reload_after_edit = True
            return
        if _directory_vanished(path):
            # The shown directory itself was deleted (Qt reports that, then
            # drops the watch). Reloading it only reported "Cannot open
            # directory" and kept the stale listing; move to the nearest
            # parent that still exists instead. Stat'ing on the GUI thread is
            # fine here: the watcher just delivered an event for this path.
            self.__leave_vanished_directory(path, _nearest_existing_ancestor(path))
            return
        self.__last_watch_reload = time.monotonic()
        selected, current = self.__selection_paths()

        def landed(shown: bool) -> None:
            if shown:
                self.__restore_selection(selected, current)

        self.display_directory(path, scroll_restore=True, then=landed)

    def __selection_paths(self) -> tuple[list[str], str | None]:
        """The paths of the selected rows and of the current row."""
        model: qt.QAbstractItemModel | None = self.model()
        if not isinstance(model, qt.QStandardItemModel):
            return [], None
        selected: list[str] = []
        for index in self.selectedIndexes():
            if index.column() != 0:
                continue
            path: Any = getattr(
                getattr(model.itemFromIndex(index), "attributes", None), "path", None
            )
            if isinstance(path, str):
                selected.append(path)
        current_item: qt.QStandardItem | None = model.itemFromIndex(self.currentIndex())
        current: Any = getattr(getattr(current_item, "attributes", None), "path", None)
        return selected, current if isinstance(current, str) else None

    def __restore_selection(self, selected: list[str], current: str | None) -> None:
        """Select the rows of *selected* again after a rebuild, by path.

        The watcher reload rebuilds every row, which used to drop the
        selection each time anything in the directory changed. Rows whose
        path is gone are simply not selected.
        """
        model: qt.QAbstractItemModel | None = self.model()
        selection_model: qt.QItemSelectionModel | None = self.selectionModel()
        if not isinstance(model, qt.QStandardItemModel) or selection_model is None:
            return
        if not selected and current is None:
            return
        root: qt.QStandardItem | None = model.invisibleRootItem()
        if root is None:
            return
        rows: dict[str, qt.QStandardItem] = {}
        for item in self.iterate_items(root):
            path: Any = getattr(getattr(item, "attributes", None), "path", None)
            if isinstance(path, str):
                rows.setdefault(self.__path_key(path), item)
        if current is not None and self.__path_key(current) in rows:
            selection_model.setCurrentIndex(
                rows[self.__path_key(current)].index(),
                qt.QItemSelectionModel.SelectionFlag.NoUpdate,
            )
        # ClearAndSelect drops the rows selected before it, so only the first
        # row may clear; the rest are added with Select.
        flag: qt.QItemSelectionModel.SelectionFlag = (
            qt.QItemSelectionModel.SelectionFlag.ClearAndSelect
        )
        for path in selected:
            row: qt.QStandardItem | None = rows.get(self.__path_key(path))
            if row is None:
                continue
            selection_model.select(
                row.index(), flag | qt.QItemSelectionModel.SelectionFlag.Rows
            )
            flag = qt.QItemSelectionModel.SelectionFlag.Select

    def __editing_in_progress(self) -> bool:
        """Whether an inline editor (rename, new item, root path) is open."""
        if self.editing_root_item is not None:
            return True
        return bool(self.tree.state() == qt.QAbstractItemView.State.EditingState)

    @qt.pyqtSlot(str, dict)
    def __keyrelease_slot(self, key: str, modifiers: dict[str, bool]) -> None:
        # Copy
        if key == "Key_C" and modifiers["control"] == True:
            self.__copy_items()

        # Cut
        if key == "Key_X" and modifiers["control"] == True:
            self.__cut_items()

        # Paste
        if key == "Key_V" and modifiers["control"] == True:
            self.__paste_items()

        # delete
        if key == "Key_Delete":
            self.__delete_items()

        # Navigation history
        if modifiers["alt"] == True:
            if key == "Key_Left":
                self.navigate_back()
            elif key == "Key_Right":
                self.navigate_forward()
            elif key == "Key_Up":
                self.navigate_up()

    def __init_tree_model(self) -> qt.QStandardItemModel:
        self.horizontalScrollbarAction(1)
        self.setSelectionBehavior(qt.QAbstractItemView.SelectionBehavior.SelectRows)
        tree_model: qt.QStandardItemModel = qt.QStandardItemModel()
        tree_model.setHorizontalHeaderLabels(["TREE FILE EXPLORER"])
        self.header().hide()
        self._clean_model()
        self.setModel(tree_model)
        self.setUniformRowHeights(True)
        return tree_model

    def __create_item_attribute(
        self,
        itype: "TreeExplorer.ItemType",
        path: str,
        hidden: bool = False,
        disk: bool = False,
        hide_menu: bool = False,
    ) -> types.SimpleNamespace:
        return types.SimpleNamespace(
            itype=itype, path=path, hidden=hidden, disk=disk, hide_menu=hide_menu
        )

    def start_editing_item(self, index: qt.QModelIndex) -> None:
        self._lock_key_release()
        self.edit(index)

    def _on_commit_data(self, editor: qt.QWidget) -> None:
        self.__commit_data(editor)

    def _on_editor_closed(self, editor: qt.QWidget) -> None:
        self.__item_editing_closed(editor)

    def __commit_data(self, editor: qt.QWidget) -> None:
        searched_item: str = editor.text()  # type: ignore[attr-defined]
        root: qt.QStandardItem = self.model().invisibleRootItem()  # type: ignore[union-attr]
        for it in self.iterate_items(root):
            if it is None or not hasattr(it, "attributes"):
                continue
            if (
                it.text() == searched_item
                and it.attributes.itype == TreeExplorer.ItemType.FILE
            ):
                self.setCurrentIndex(it.index())
                break
            elif (
                it.text() == searched_item
                and it.attributes.itype == TreeExplorer.ItemType.DIRECTORY
            ):
                self.setCurrentIndex(it.index())
                break

    def __item_editing_closed(self, widget: qt.QWidget) -> None:
        """
        Signal that fires when editing was canceled/ended
        """
        # Check if the directory name is valid
        if self.added_item is not None and self.added_item.text() == "":
            self.base_item.removeRow(self.added_item.row())  # type: ignore[union-attr]
            self.added_item = None
        elif self.renamed_item is not None:
            # Reset item type back to original when cancelling rename
            if (
                self.renamed_item.attributes.itype  # type: ignore[attr-defined]
                == TreeExplorer.ItemType.RENAME_DIRECTORY
            ):
                self.renamed_item.attributes.itype = TreeExplorer.ItemType.DIRECTORY  # type: ignore[attr-defined]
            else:
                self.renamed_item.attributes.itype = TreeExplorer.ItemType.FILE  # type: ignore[attr-defined]
            self.renamed_item = None
        if self.editing_root_item is not None:
            self.__reset_root_edit()
        self._unlock_key_release()
        if self.__landing_after_edit:
            # A slow listing finished while the editor was open; it lands
            # after this closeEditor (and before any postponed reload).
            self.__landing_after_edit = False
            qt.QTimer.singleShot(0, self.__land_pending)
        if self.__reload_after_edit:
            # A change on disk arrived while the editor was open. The timer
            # defers it past this closeEditor, as the watcher itself would.
            self.__reload_after_edit = False
            self.directory_changed_timer.start(100)

    """
    Root row editing

    The root row is the path of the listing, so it is the one editable row
    that is not renamed on disk: a confirmed path points the whole view at
    another directory. Only Enter confirms; Escape, or a press anywhere off
    the editor, restores the row and leaves the listing alone.
    """

    def __is_root_item(self, item: qt.QStandardItem | None) -> bool:
        """Whether *item* is the top row built for the viewed directory."""
        if item is None or self.base_item is None:
            return False
        attributes = getattr(item, "attributes", None)
        if attributes is None:
            return False
        if attributes.itype not in (
            TreeExplorer.ItemType.BASE_DIRECTORY,
            TreeExplorer.ItemType.DISK,
        ):
            return False
        if item is self.base_item:
            return True
        try:
            return item.index() == self.base_item.index()
        except RuntimeError:
            return False

    def __path_key(self, path: str) -> str:
        """A comparable form of *path*, so 'D:' and 'D:/' are the same root."""
        normalised: str = os.path.normcase(os.path.normpath(path))
        if os.name == "nt" and normalised.endswith(":"):
            normalised += "\\"
        return normalised

    def __resolve_root_path(self, entered: str) -> str:
        """Turn what the user typed into a display path, or '' when empty."""
        text_value: str = entered.strip()
        if (
            len(text_value) >= 2
            and text_value[0] == text_value[-1]
            and text_value[0] in ('"', "'")
        ):
            text_value = text_value[1:-1].strip()
        if text_value == "":
            return ""
        text_value = os.path.expandvars(os.path.expanduser(text_value))
        if not os.path.isabs(text_value):
            base: str = self.current_viewed_directory or os.getcwd()
            text_value = os.path.join(base, text_value)
        display: str = functions.unixify_path(os.path.normpath(text_value))
        if os.name == "nt" and display.endswith(":"):
            display += "/"
        return display

    def __restore_root_text(self) -> None:
        """Put the original label back without treating it as a new path."""
        item: qt.QStandardItem | None = self.editing_root_item
        if item is None:
            return
        cancelled: bool = self.__root_edit_cancelled
        self.__root_edit_cancelled = True
        try:
            item.setText(self.__root_edit_text)
        except RuntimeError:
            pass
        finally:
            self.__root_edit_cancelled = cancelled

    def __reset_root_edit(self) -> None:
        """End the root edit and release everything it installed."""
        item: qt.QStandardItem | None = self.editing_root_item
        self.editing_root_item = None
        self.__root_edit_editor = None
        self.__root_edit_cancelled = False
        if item is not None:
            try:
                item.setEditable(False)
            except RuntimeError:
                pass
        self._unlock_key_release()
        application: qt.QCoreApplication | None = qt.QApplication.instance()
        if application is not None:
            application.removeEventFilter(self)

    def __active_editor(self) -> qt.QLineEdit | None:
        """
        The editor the view is using right now.

        A closed editor is cached rather than destroyed, so a plain child
        lookup can hand back a hidden editor from the previous edit; the live
        one is the child that was not hidden.
        """
        viewport: qt.QWidget | None = self.tree.viewport()
        if viewport is None:
            return None
        for candidate in viewport.findChildren(qt.QLineEdit):
            if not candidate.isHidden():
                return candidate
        return None

    def __start_root_edit(self, item: qt.QStandardItem) -> None:
        """Make the root row editable, pre-filled with the viewed path."""
        if self.editing_root_item is not None or self.added_item is not None:
            return
        attributes = getattr(item, "attributes", None)
        path = getattr(attributes, "path", None)
        if not isinstance(path, str):
            return
        self.__root_edit_text = item.text()
        self.__root_edit_path = path
        self.__root_edit_cancelled = False
        item.setEditable(True)
        self.editing_root_item = item
        self.start_editing_item(item.index())
        editor: qt.QLineEdit | None = self.__active_editor()
        if editor is None:
            self.__reset_root_edit()
            return
        self.__root_edit_editor = editor
        editor.selectAll()
        application: qt.QCoreApplication | None = qt.QApplication.instance()
        if application is not None:
            application.installEventFilter(self)

    def __cancel_root_edit(self) -> None:
        """Close the root editor without committing anything."""
        if self.editing_root_item is None:
            return
        self.__root_edit_cancelled = True
        editor: qt.QLineEdit | None = self.__root_edit_editor
        if editor is None:
            self.__reset_root_edit()
            return
        self.tree.closeEditor(
            editor, qt.QAbstractItemDelegate.EndEditHint.RevertModelCache
        )

    def __commit_root_edit(self, item: qt.QStandardItem) -> None:
        """Act on the path typed into the root row."""
        entered: str = item.text()
        resolved: str = self.__resolve_root_path(entered)
        if resolved == "":
            self.__report_root_error(entered)
            self.__restore_root_text()
            return
        if self.__path_key(resolved) == self.__path_key(self.__root_edit_path):
            self.__restore_root_text()
            return
        readable: bool = False
        try:
            readable = os.path.isdir(resolved)
        except OSError:
            readable = False
        if not readable:
            self.__report_root_error(entered)
            self.__restore_root_text()
            return
        # The listing is rebuilt by the event loop: rebuilding it here would
        # free the model item Qt is still writing into (see AGENTS.md).
        self.__restore_root_text()
        self.__pending_root_path = resolved
        qt.QTimer.singleShot(0, self.__apply_pending_root)

    def __report_root_error(self, entered: str) -> None:
        """Report a path the view cannot show."""
        self.main_form.display.repl_display_error(
            "Cannot change root directory: '{}' is not a readable directory!".format(
                entered
            )
        )
        self.main_form.display.write_to_statusbar("Cannot change root directory!", 3000)

    def __apply_pending_root(self) -> None:
        path: str | None = self.__pending_root_path
        self.__pending_root_path = None
        if path is None:
            return
        self.display_directory(path)

    def __root_item_pressed(self, event: qt.QMouseEvent) -> None:
        """A left press on the root row opens the path editor."""
        if self.editing_root_item is not None:
            return
        index: qt.QModelIndex = self.indexAt(event.pos())
        if not index.isValid():
            return
        model: qt.QAbstractItemModel | None = self.model()
        if model is None or not isinstance(model, qt.QStandardItemModel):
            return
        item: qt.QStandardItem | None = model.itemFromIndex(index)
        if item is None or not self.__is_root_item(item):
            return
        # The branch indicator sits in the indentation band left of the row's
        # own rect: a press there belongs to the expander, not the editor.
        rect: qt.QRect = self.visualRect(index)
        if event.pos().x() < rect.left():
            return
        self.__start_root_edit(item)

    def eventFilter(self, object: qt.QObject, event: qt.QEvent) -> bool:  # type: ignore[override]
        """
        Cancels the root edit on any press that is not on its editor.

        A click elsewhere takes the focus from the editor, and the view would
        then commit the typed text; cancelling first is what keeps "click
        outside" from navigating anywhere.
        """
        if (
            self.editing_root_item is not None
            and event.type() == qt.QEvent.Type.MouseButtonPress
        ):
            editor: qt.QLineEdit | None = self.__root_edit_editor
            target: qt.QWidget | None = (
                object if isinstance(object, qt.QWidget) else None
            )
            try:
                off_editor: bool = (
                    target is None
                    or editor is None
                    or (target is not editor and not editor.isAncestorOf(target))
                )
            except RuntimeError:
                off_editor = True
            if off_editor:
                self.__cancel_root_edit()
        return False

    def _safely_remove_row(self, item: qt.QStandardItem) -> bool:
        parent: qt.QStandardItem | None = item.parent()
        if parent is None:
            return False
        row: int = item.row()
        if row < 0 or row >= parent.rowCount():
            return False
        parent.removeRow(row)
        return True

    def __item_changed(self, item: qt.QStandardItem, role: int = -1) -> None:
        """
        Callback connected to the displays
        QStandardItemModel 'itemChanged' signal
        """
        # Hiding a row is a filter decision, not an edit. This handler is
        # connected to the source model, so it sees every write the filter
        # makes. It cannot recognise them from the role argument - PyQt6 hands
        # an itemChanged slot a role of -1 whatever changed - so it asks the
        # filter whether it is inside its own write.
        if self.row_filter.is_applying:
            return
        if not hasattr(item, "attributes"):
            return
        if self.editing_root_item is not None and self.__is_root_item(item):
            # A root edit is confirmed by Enter (the text is already the new
            # path); anything that merely restores the old label is ignored.
            if not self.__root_edit_cancelled:
                self.__commit_root_edit(item)
            return
        if (
            item.attributes.itype == TreeExplorer.ItemType.RENAME_FILE
            or item.attributes.itype == TreeExplorer.ItemType.RENAME_DIRECTORY
        ):
            # Reset the type first
            if item.attributes.itype == TreeExplorer.ItemType.RENAME_DIRECTORY:
                item.attributes.itype = TreeExplorer.ItemType.DIRECTORY
                item_text: str = "Directory"
            else:
                item.attributes.itype = TreeExplorer.ItemType.FILE
                item_text = "File"
            # Initialize the names
            old_name: str = item.attributes.path
            entered: str = item.text()
            problem: str | None = _invalid_item_name(entered)
            if problem is not None:
                item.setEditable(False)
                self.main_form.display.repl_display_message(
                    "Cannot rename {} to '{}': {}!".format(
                        item_text.lower(), entered, problem
                    ),
                    message_type=constants.MessageType.ERROR,
                )
                self.__refresh_later()
                return
            new_name: str = os.path.join(os.path.dirname(item.attributes.path), entered)
            # Check if the names are different
            old_name = functions.unixify_path_keep_symlink(old_name)
            new_name = functions.unixify_path_keep_symlink(new_name)
            if old_name == new_name:
                return
            # Check if an item with the same name as the renamed item already
            # exists. A case-only rename ('foo' -> 'Foo') on a case-insensitive
            # filesystem finds the item itself, which is not a collision.
            item.setEditable(False)
            case_only: bool = os.path.normcase(old_name) == os.path.normcase(new_name)
            if os.path.lexists(new_name) and not case_only:
                self.main_form.display.repl_display_message(
                    "{} '{}' already exists!".format(item_text, new_name),
                    message_type=constants.MessageType.ERROR,
                )
                self.__refresh_later()
                return
            # Rename the item
            try:
                # Windows refuses to rename a directory while anything below it
                # is watched (an open file's directory, another tab's listing,
                # a repository's metadata): release those watches meanwhile.
                with components.watchrelease.released(old_name):
                    os.rename(old_name, new_name)
                item.attributes.path = new_name
                # Open tabs of the file, or of files inside the directory,
                # follow it: renaming a directory gives the file watcher
                # nothing to report for the files inside.
                self.__relocate_open_tabs(old_name, new_name)
                self.main_form.display.repl_display_success(
                    "Renamed {}:\n    '{}'\n  to:\n    '{}'!".format(
                        item_text.lower(), old_name, new_name
                    )
                )
            except Exception:
                self.main_form.display.repl_display_error(traceback.format_exc())
                self.main_form.display.repl_display_error(
                    "Error while renaming {}: '{}'!".format(
                        item_text.lower(), item.attributes.path
                    )
                )
                self.__refresh_later()
                return
            # Finish editing and reset the view
            self.renamed_item = None

        elif (
            item.attributes.itype == TreeExplorer.ItemType.NEW_DIRECTORY
            or item.attributes.itype == TreeExplorer.ItemType.NEW_FILE
        ):
            new_entry: str = item.text()
            path: str = os.path.join(item.attributes.path, new_entry)
            item.attributes.path = functions.unixify_path_keep_symlink(path)
            if item.attributes.itype == TreeExplorer.ItemType.NEW_DIRECTORY:
                item.attributes.itype = TreeExplorer.ItemType.DIRECTORY
                item_text = "Directory"
            else:
                item.attributes.itype = TreeExplorer.ItemType.FILE
                item_text = "File"
            invalid: str | None = _invalid_item_name(new_entry)
            if invalid is not None:
                self.__remove_row_later(item)
                self.main_form.display.repl_display_message(
                    "Cannot create {} '{}': {}!".format(
                        item_text.lower(), new_entry, invalid
                    ),
                    message_type=constants.MessageType.ERROR,
                )
                return
            if os.path.lexists(item.attributes.path):
                self.__remove_row_later(item)
                self.main_form.display.repl_display_message(
                    "{} '{}' already exists!".format(item_text, item.attributes.path),
                    message_type=constants.MessageType.ERROR,
                )
                return
            # Create the directory
            try:
                if item.attributes.itype == TreeExplorer.ItemType.DIRECTORY:
                    os.mkdir(item.attributes.path)
                else:
                    open(item.attributes.path, "a").close()
                self.main_form.display.repl_display_message(
                    "Created {}: '{}'!".format(item_text.lower(), item.attributes.path),
                    message_type=constants.MessageType.SUCCESS,
                )
            except Exception:
                self.__remove_row_later(item)
                self.main_form.display.repl_display_message(
                    "Error while creating {}: '{}'!".format(
                        item_text.lower(), item.attributes.path
                    ),
                    message_type=constants.MessageType.ERROR,
                )
                return
            # Finish editing and reset the view
            item.setEditable(False)
            self.added_item = None

    def __refresh_later(self) -> None:
        """Rebuild the listing once the event loop is back.

        Called from `__item_changed`, which runs inside Qt's
        `QStandardItem.setData()`: rebuilding the model there frees the very
        item Qt is still writing into -- the non-deterministic access
        violation AGENTS.md describes. Requests coalesce into one rebuild.
        """
        if self.__refresh_queued:
            return
        self.__refresh_queued = True
        qt.QTimer.singleShot(0, self.__apply_queued_refresh)

    def __apply_queued_refresh(self) -> None:
        self.__refresh_queued = False
        if self.current_viewed_directory is None:
            return
        self.display_directory(self.current_viewed_directory, scroll_restore=False)

    def __remove_row_later(self, item: qt.QStandardItem) -> None:
        """Drop *item*'s row once `itemChanged` has unwound (see above).

        The pending new item is released at once, so it can never be left
        pointing at a row that is about to go. A rebuild in between already
        removed the row with its model, which is fine.
        """
        if self.added_item is item:
            self.added_item = None

        def remove(row_item: qt.QStandardItem = item) -> None:
            try:
                self._safely_remove_row(row_item)
            except RuntimeError:
                pass  # the listing was rebuilt in the meantime

        qt.QTimer.singleShot(0, remove)

    def refresh(self) -> bool:
        directory: str | None = self.current_viewed_directory
        if (
            directory is not None
            and self.__shows_directory()
            and _directory_vanished(directory)
        ):
            # Refresh (or a paste/delete finishing) on a folder that is gone:
            # go to the nearest parent that exists, as the watcher does.
            return self.__leave_vanished_directory(
                directory, _nearest_existing_ancestor(directory)
            )
        return self.display_directory(
            directory,  # type: ignore[arg-type]
            scroll_restore=False,
        )

    def refresh_view(self) -> bool:
        """The "Refresh view" menu entry: reload the listing *and* the
        repository state, bypassing what the VCS status caches.

        A listing that lands re-queries the status anyway (`__vcs_refresh`),
        and the cached commit details are dropped first so that query re-reads
        them too (`forget_head`). When the listing cannot land (the directory
        has become unreadable), the status of what is shown is queried on its
        own; a slow read still pending is left alone, as its landing queries.
        Paste and delete keep calling the plain `refresh`, which leaves the
        commit details cached.
        """
        repo: components.vcsstatus.RepoInfo | None = self.__vcs_repo
        if repo is not None:
            components.vcsstatus.forget_head(repo)
        requests: int = self.__vcs_requests
        result: bool = self.refresh()
        directory: str | None = self.current_viewed_directory
        if (
            self.__vcs_requests == requests
            and self.__pending_listing is None
            and directory is not None
            and self.__shows_directory()
        ):
            self.__vcs_refresh(directory)
        return result

    def __shows_directory(self) -> bool:
        """Whether the view lists a directory (not the drive list)."""
        if self.current_viewed_directory is None:
            return False
        return not (self.__nav_current is not None and self.__nav_current.path is None)

    def __leave_vanished_directory(self, directory: str, ancestor: str | None) -> bool:
        """The shown *directory* is gone: show its nearest existing parent.

        *ancestor* comes from '_nearest_existing_ancestor' (None: even the
        root is gone, e.g. a removed drive, which falls back to the drive list
        on Windows). Pending watcher reloads of the vanished directory are
        dropped. Returns whether a directory listing was shown.
        """
        self.directory_changed_timer.stop()
        self.__last_changed_path = None
        self.__reload_after_edit = False
        display: Any = self.main_form.display
        if ancestor is None:
            display.repl_display_message(
                "Directory '{}' no longer exists.".format(directory),
                message_type=constants.MessageType.WARNING,
            )
            if data.platform == "Windows":
                self.display_windows_disks()
            return False
        display.repl_display_message(
            "Directory '{}' no longer exists, showing '{}' instead.".format(
                directory, ancestor
            ),
            message_type=constants.MessageType.WARNING,
        )
        display.write_to_statusbar("Directory no longer exists, moved up.", 3000)
        return self.display_directory(ancestor)

    def __poll_shown_directory(self) -> None:
        """Timer tick: check on a worker that the shown directory still exists.

        Catches what the directory watcher does not report: the folder being
        renamed or moved away (a recycle-bin delete is such a move). Only a
        visible explorer checks, one check at a time, and never while a
        listing, a paste or a delete is under way.
        """
        directory: str | None = self.current_viewed_directory
        if directory is None or not self.__shows_directory() or not self.isVisible():
            return
        if self.__vanish_check_pending or self.__pending_listing is not None:
            return
        if self.__paste_active or self.__delete_active:
            return
        self.__vanish_check_pending = True
        _HOVER.submit(
            functools.partial(self.__compute_shown_directory_check, directory),
            on_drop=self.__vanish_check_dropped,
        )

    def __compute_shown_directory_check(self, directory: str) -> None:
        """Worker thread: does *directory* still exist, and if not, where to go."""
        vanished: bool = _directory_vanished(directory)
        ancestor: str | None = (
            _nearest_existing_ancestor(directory) if vanished else None
        )
        try:
            self.__shown_directory_checked.emit(directory, (vanished, ancestor))
        except RuntimeError:
            pass  # the explorer was destroyed during the check

    def __vanish_check_dropped(self) -> None:
        self.__vanish_check_pending = False

    @qt.pyqtSlot(str, object)
    def __on_shown_directory_checked(self, directory: str, result: object) -> None:
        self.__vanish_check_pending = False
        vanished, ancestor = cast(tuple[bool, "str | None"], result)
        if not vanished:
            return
        current: str | None = self.current_viewed_directory
        if (
            current is None
            or not self.__shows_directory()
            or self.__path_key(current) != self.__path_key(directory)
        ):
            return  # the view moved on while the check ran
        if self.__pending_listing is not None or self.__editing_in_progress():
            return  # the next tick tries again
        self.__leave_vanished_directory(directory, ancestor)

    def __item_right_click(self, model_index: qt.QModelIndex) -> None:
        item: qt.QStandardItem | None = self.model().itemFromIndex(model_index)  # type: ignore[union-attr]
        cursor: qt.QPoint = qt.QCursor.pos()
        # Clean up the menu if needed
        if self.tree_menu is not None:
            self.tree_menu.setParent(None)
            self.tree_menu.deleteLater()
        # Initialize the menu
        self.tree_menu = Menu(self)
        self.default_menu_font = self.tree_menu.font()

        # First check if the click was in an empty space
        # and create item actions accordingly
        if item is not None:
            if hasattr(item, "attributes") == False:
                return
            elif item.attributes.hide_menu == True:  # type: ignore[attr-defined]
                return

            # Open the current item
            def open_item() -> None:
                self.open_item(item)

            title: str = "Open directory"
            icon: qt.QIcon = "tango_icons/document-open.png"  # type: ignore[assignment]
            if item.attributes.itype == TreeExplorer.ItemType.FILE:  # type: ignore[attr-defined]
                title = "Open file"
            open_action: qt.QAction = qt.QAction(title, self.tree_menu)
            open_action.triggered.connect(open_item)
            icon = functions.create_icon(icon)  # type: ignore[arg-type]
            open_action.setIcon(icon)
            if item.attributes.itype in [  # type: ignore[attr-defined]
                TreeExplorer.ItemType.FILE,
                TreeExplorer.ItemType.DIRECTORY,
                TreeExplorer.ItemType.BASE_DIRECTORY,
                TreeExplorer.ItemType.DISK,
            ]:
                self.tree_menu.addAction(open_action)

            # The root row is also the path of the listing: offer the same
            # path editor a left press opens, right below "Open directory".
            if self.__is_root_item(item):

                def change_directory() -> None:
                    self.__start_root_edit(item)

                change_directory_action = qt.QAction("Change directory", self.tree_menu)
                change_directory_action.setIcon(self.goto_icon)
                change_directory_action.triggered.connect(change_directory)
                self.tree_menu.addAction(change_directory_action)

            # Open with system
            def open_system() -> None:
                try:
                    if data.platform == "Windows":
                        os.startfile(item.attributes.path)  # type: ignore[attr-defined]
                    else:
                        subprocess.Popen(["xdg-open", item.attributes.path])  # type: ignore[attr-defined]
                except Exception:
                    self.main_form.display.repl_display_error(traceback.format_exc())

            # Open with system
            if item.attributes.itype == TreeExplorer.ItemType.FILE:  # type: ignore[attr-defined]
                action_open_system = qt.QAction("Open with system", self.tree_menu)
                action_open_system.triggered.connect(open_system)
                icon = functions.create_icon("tango_icons/open-with-default-app.png")
                action_open_system.setIcon(icon)
                self.tree_menu.addAction(action_open_system)

                # Open with Hex-View
                def open_hex() -> None:
                    if item.attributes.itype == TreeExplorer.ItemType.FILE:  # type: ignore[attr-defined]
                        file_path = item.attributes.path  # type: ignore[attr-defined]
                        self.open_file_hex_signal.emit(file_path)
                    else:
                        self.main_form.display.repl_display_error(
                            "Item of type '{}' cannot be opened in the Hex-View!".format(
                                item.attributes.itype  # type: ignore[attr-defined]
                            )
                        )

                action_open_hex = qt.QAction("Open with Hex-View", self.tree_menu)
                action_open_hex.triggered.connect(open_hex)
                icon = functions.create_icon("various/node_template.png")
                action_open_hex.setIcon(icon)
                self.tree_menu.addAction(action_open_hex)

                # Open with Markdown Viewer (only for markdown documents)
                if functions.get_file_type(item.attributes.path) == "markdown":  # type: ignore[attr-defined]

                    def open_markdown() -> None:
                        file_path = item.attributes.path  # type: ignore[attr-defined]
                        self.open_file_markdown_signal.emit(file_path)

                    action_open_markdown = qt.QAction(
                        "Open with Markdown Viewer", self.tree_menu
                    )
                    action_open_markdown.triggered.connect(open_markdown)
                    icon = functions.create_icon("language_icons/markdown-original.svg")
                    action_open_markdown.setIcon(icon)
                    self.tree_menu.addAction(action_open_markdown)

            # Open path in explorer
            open_in_explorer_action = qt.QAction(self.open_in_explorer_text, self)

            def open_in_explorer() -> None:
                path = item.attributes.path  # type: ignore[attr-defined]
                if item.attributes.itype == TreeExplorer.ItemType.FILE:  # type: ignore[attr-defined]
                    try:
                        result = functions.open_item_in_explorer(path)
                    except Exception:
                        result = False
                    if result == False:
                        self.main_form.display.repl_display_error(
                            "Error opening path in explorer: {}".format(path)
                        )
                else:
                    try:
                        if data.platform == "Windows":
                            os.startfile(path)
                        else:
                            subprocess.Popen(["xdg-open", path])
                    except Exception:
                        self.main_form.display.repl_display_error(
                            traceback.format_exc()
                        )

            open_in_explorer_action.setIcon(
                functions.create_icon("tango_icons/document-open.png")
            )
            open_in_explorer_action.triggered.connect(open_in_explorer)
            if item.attributes.itype in [  # type: ignore[attr-defined]
                TreeExplorer.ItemType.FILE,
                TreeExplorer.ItemType.DIRECTORY,
                TreeExplorer.ItemType.BASE_DIRECTORY,
                TreeExplorer.ItemType.DISK,
            ]:
                self.tree_menu.addAction(open_in_explorer_action)

                # Open in terminal
                terminal_path = functions.resolve_terminal_directory(
                    item.attributes.path,  # type: ignore[attr-defined]
                    item.attributes.itype  # type: ignore[attr-defined]
                    in [
                        TreeExplorer.ItemType.DIRECTORY,
                        TreeExplorer.ItemType.BASE_DIRECTORY,
                        TreeExplorer.ItemType.DISK,
                    ],
                )

                def open_in_terminal() -> None:
                    self.main_form.open_terminal_in_directory(
                        terminal_path, self._parent
                    )

                open_in_terminal_action = qt.QAction("Open in Terminal", self.tree_menu)
                open_in_terminal_action.setIcon(
                    functions.create_icon("tango_icons/utilities-terminal.png")
                )
                open_in_terminal_action.triggered.connect(open_in_terminal)
                self.tree_menu.addAction(open_in_terminal_action)

                # Open in external terminal
                def open_in_external_terminal() -> None:
                    self.main_form.open_external_terminal(terminal_path)

                open_in_external_terminal_action = qt.QAction(
                    "Open in External Terminal", self.tree_menu
                )
                open_in_external_terminal_action.setIcon(
                    functions.create_icon("tango_icons/utilities-terminal.png")
                )
                open_in_external_terminal_action.triggered.connect(
                    open_in_external_terminal
                )
                self.tree_menu.addAction(open_in_external_terminal_action)

            # Copy item name to clipboard
            def copy_item_name_to_clipboard() -> None:
                text = os.path.basename(item.attributes.path)  # type: ignore[attr-defined]
                cb = data.application.clipboard()
                cb.clear(mode=cb.Mode.Clipboard)
                cb.setText(text, mode=cb.Mode.Clipboard)
                self.main_form.display.repl_display_message(
                    'Copied to clipboard: "{}"'.format(text)
                )

            action_copy_clipboard = qt.QAction(
                "Copy item name to clipboard", self.tree_menu
            )
            action_copy_clipboard.triggered.connect(copy_item_name_to_clipboard)
            icon = functions.create_icon("tango_icons/edit-copy.png")
            action_copy_clipboard.setIcon(icon)
            if item.attributes.itype in [  # type: ignore[attr-defined]
                TreeExplorer.ItemType.FILE,
                TreeExplorer.ItemType.DIRECTORY,
                TreeExplorer.ItemType.BASE_DIRECTORY,
            ]:
                self.tree_menu.addAction(action_copy_clipboard)

            # Copy item path to clipboard
            def copy_item_path_to_clipboard() -> None:
                text = item.attributes.path  # type: ignore[attr-defined]
                cb = data.application.clipboard()
                cb.clear(mode=cb.Mode.Clipboard)
                cb.setText(text, mode=cb.Mode.Clipboard)
                self.main_form.display.repl_display_message(
                    'Copied to clipboard: "{}"'.format(text)
                )

            action_copy_clipboard = qt.QAction(
                "Copy item path to clipboard", self.tree_menu
            )
            action_copy_clipboard.triggered.connect(copy_item_path_to_clipboard)
            icon = functions.create_icon("tango_icons/edit-copy.png")
            action_copy_clipboard.setIcon(icon)
            if item.attributes.itype in [  # type: ignore[attr-defined]
                TreeExplorer.ItemType.FILE,
                TreeExplorer.ItemType.DIRECTORY,
                TreeExplorer.ItemType.BASE_DIRECTORY,
                TreeExplorer.ItemType.DISK,
            ]:
                self.tree_menu.addAction(action_copy_clipboard)

            # Update current working directory
            def update_cwd() -> None:
                if item.attributes.itype == TreeExplorer.ItemType.FILE:  # type: ignore[attr-defined]
                    path = os.path.dirname(item.attributes.path)  # type: ignore[attr-defined]
                else:
                    path = item.attributes.path  # type: ignore[attr-defined]
                self.main_form.set_cwd(path)

            title = "Update CWD"
            if item.attributes.itype == TreeExplorer.ItemType.FILE:  # type: ignore[attr-defined]
                title = "Update CWD to parent directory"
            action_update_cwd = qt.QAction(title, self.tree_menu)
            action_update_cwd.triggered.connect(update_cwd)
            icon = functions.create_icon("tango_icons/update-cwd.png")
            action_update_cwd.setIcon(icon)
            if item.attributes.itype in [  # type: ignore[attr-defined]
                TreeExplorer.ItemType.FILE,
                TreeExplorer.ItemType.DIRECTORY,
                TreeExplorer.ItemType.BASE_DIRECTORY,
            ]:
                self.tree_menu.addAction(action_update_cwd)

            # Separator
            if not self.tree_menu.isEmpty() and (
                item.attributes.itype  # type: ignore[attr-defined]
                in [
                    TreeExplorer.ItemType.FILE,
                    TreeExplorer.ItemType.DIRECTORY,
                    TreeExplorer.ItemType.BASE_DIRECTORY,
                ]
                or self.__has_pasteable_items()
            ):
                self.tree_menu.addSeparator()
            # Cut item
            cut_items_action = qt.QAction("Cut", self.tree_menu)
            cut_items_action.triggered.connect(self.__cut_items)
            icon = functions.create_icon("tango_icons/edit-cut.png")
            cut_items_action.setIcon(icon)
            if item.attributes.itype in [  # type: ignore[attr-defined]
                TreeExplorer.ItemType.FILE,
                TreeExplorer.ItemType.DIRECTORY,
            ]:
                self.tree_menu.addAction(cut_items_action)
            # Copy item
            copy_item_action = qt.QAction("Copy", self.tree_menu)
            copy_item_action.triggered.connect(self.__copy_items)
            icon = functions.create_icon("tango_icons/edit-copy.png")
            copy_item_action.setIcon(icon)
            if item.attributes.itype in [  # type: ignore[attr-defined]
                TreeExplorer.ItemType.FILE,
                TreeExplorer.ItemType.DIRECTORY,
                TreeExplorer.ItemType.BASE_DIRECTORY,
            ]:
                self.tree_menu.addAction(copy_item_action)
            # Paste item
            paste_item_action = qt.QAction("Paste", self.tree_menu)
            paste_item_action.triggered.connect(self.__paste_items)
            icon = functions.create_icon("tango_icons/edit-paste.png")
            paste_item_action.setIcon(icon)
            if self.__has_pasteable_items():
                self.tree_menu.addAction(paste_item_action)

            # Rename item
            if item.attributes.itype in [  # type: ignore[attr-defined]
                TreeExplorer.ItemType.FILE,
                TreeExplorer.ItemType.DIRECTORY,
            ]:
                # Separator
                self.tree_menu.addSeparator()

                def rename_item() -> None:
                    if len(self.selectedIndexes()) > 1:
                        self.main_form.display.repl_display_warning(
                            "Renaming allows only one item at a time!"
                        )
                        return
                    item.setEditable(True)
                    if item.attributes.itype == TreeExplorer.ItemType.DIRECTORY:  # type: ignore[attr-defined]
                        item.attributes.itype = TreeExplorer.ItemType.RENAME_DIRECTORY  # type: ignore[attr-defined]
                    else:
                        item.attributes.itype = TreeExplorer.ItemType.RENAME_FILE  # type: ignore[attr-defined]
                    index = item.index()
                    self.scrollTo(index)
                    # Start editing the new empty directory name
                    self.start_editing_item(index)
                    self.renamed_item = item

                rename_item_action = qt.QAction("Rename", self.tree_menu)
                rename_item_action.triggered.connect(rename_item)
                icon = functions.create_icon("tango_icons/delete-end-line.png")
                rename_item_action.setIcon(icon)
                self.tree_menu.addAction(rename_item_action)

                # Delete item
                delete_item_action = qt.QAction("Delete", self.tree_menu)
                delete_item_action.triggered.connect(self.__delete_items)
                icon = functions.create_icon("tango_icons/session-remove.png")
                delete_item_action.setIcon(icon)
                self.tree_menu.addAction(delete_item_action)
        else:
            # Paste item
            paste_item_action = qt.QAction("Paste", self.tree_menu)
            paste_item_action.triggered.connect(self.__paste_items)
            icon = functions.create_icon("tango_icons/edit-paste.png")
            paste_item_action.setIcon(icon)
            if self.__has_pasteable_items():
                self.tree_menu.addAction(paste_item_action)
        # Add the actions that are on every menu
        # Separator
        if not self.tree_menu.isEmpty():
            self.tree_menu.addSeparator()
        # New file
        refresh_action = qt.QAction("Refresh view", self.tree_menu)
        refresh_action.triggered.connect(self.refresh_view)
        icon = functions.create_icon("tango_icons/view-refresh.png")
        refresh_action.setIcon(icon)
        self.tree_menu.addAction(refresh_action)

        # New file
        def new_file() -> None:
            # Get the path
            path = self.current_viewed_directory
            # Create a new file item for editing
            create_file_item = self.create_standard_item(
                "", bold=False, icon=self.file_icon
            )
            create_file_item.attributes = self.__create_item_attribute(  # type: ignore[attr-defined]
                TreeExplorer.ItemType.NEW_FILE,
                path,  # type: ignore[arg-type]
            )
            create_file_item.setEditable(True)
            self.base_item.appendRow(create_file_item)  # type: ignore[union-attr]
            self.added_item = create_file_item
            index = create_file_item.index()
            self.scrollTo(index)
            # Start editing the new empty file name
            self.start_editing_item(index)

        new_file_action = qt.QAction("New file", self.tree_menu)
        new_file_action.triggered.connect(new_file)
        icon = functions.create_icon("tango_icons/document-new.png")
        new_file_action.setIcon(icon)
        self.tree_menu.addAction(new_file_action)

        # New directory
        def new_directory() -> None:
            # Get the path
            path = self.current_viewed_directory
            # Create a new directory item for editing
            create_directory_item = self.create_standard_item(
                "", bold=False, icon=self.folder_icon
            )
            create_directory_item.attributes = self.__create_item_attribute(  # type: ignore[attr-defined]
                TreeExplorer.ItemType.NEW_DIRECTORY,
                path,  # type: ignore[arg-type]
            )
            create_directory_item.setEditable(True)
            self.base_item.appendRow(create_directory_item)  # type: ignore[union-attr]
            self.added_item = create_directory_item
            index = create_directory_item.index()
            self.scrollTo(index)
            # Start editing the new empty directory name
            self.start_editing_item(index)

        new_directory_action = qt.QAction("New Directory", self.tree_menu)
        new_directory_action.triggered.connect(new_directory)
        icon = functions.create_icon("tango_icons/folder-new.png")
        new_directory_action.setIcon(icon)
        self.tree_menu.addAction(new_directory_action)
        # Show the menu
        self.tree_menu.popup(cursor)

    def __paste_copy_path(self, new_path: str, itype: "TreeExplorer.ItemType") -> str:
        """
        Build a '-copy' destination for an existing item, auto-incrementing
        with a trailing number until the name is free.
        For files the '-copy' is inserted before the extension.
        """
        directory = os.path.dirname(new_path)
        base_name = os.path.basename(new_path)
        counter = 1
        if itype in [
            TreeExplorer.ItemType.DIRECTORY,
            TreeExplorer.ItemType.BASE_DIRECTORY,
        ]:
            new_name = f"{base_name}-copy"
        else:
            stem, extension = os.path.splitext(base_name)
            new_name = f"{stem}-copy{extension}"
        candidate = os.path.join(directory, new_name)
        while os.path.lexists(candidate):
            if itype in [
                TreeExplorer.ItemType.DIRECTORY,
                TreeExplorer.ItemType.BASE_DIRECTORY,
            ]:
                new_name = f"{base_name}-copy{counter}"
            else:
                new_name = f"{stem}-copy{counter}{extension}"
            candidate = os.path.join(directory, new_name)
            counter += 1
        return candidate

    def __paste_temp_path(self, new_path: str) -> str:
        """
        Build a unique sibling '.exco-tmp' staging path for 'new_path',
        auto-incrementing with a trailing number until the name is free.
        """
        return _paste_temp_path(new_path)

    def __resolve_paste_target(
        self,
        path: str,
        itype: "TreeExplorer.ItemType",
        base_name: str,
        new_path: str,
    ) -> tuple[str | None, constants.DialogResult | None]:
        """
        Resolve the destination of a single paste item.
        Free targets are used directly; on a collision the user chooses
        between overwrite, overwrite-all, a '-copy' rename, rename-all,
        skip, or skip-all.

        Returns (destination, response); response identifies the 'all'
        choices so the caller can apply them to the remaining items.
        """
        if not os.path.lexists(new_path):
            return (new_path, None)
        message: str = (
            f'The item "{base_name}" already exists!\n'
            "Do you want to overwrite it, paste it as a renamed copy, or skip it?"
        )
        reply: int = OverwriteDialog.question(message)
        if reply == constants.DialogResult.Yes.value:
            return (new_path, constants.DialogResult.Yes)
        if reply == constants.DialogResult.OverwriteAll.value:
            return (new_path, constants.DialogResult.OverwriteAll)
        if reply == constants.DialogResult.Rename.value:
            return (
                self.__paste_copy_path(new_path, itype),
                constants.DialogResult.Rename,
            )
        if reply == constants.DialogResult.RenameAll.value:
            return (
                self.__paste_copy_path(new_path, itype),
                constants.DialogResult.RenameAll,
            )
        if reply == constants.DialogResult.SkipAll.value:
            return (None, constants.DialogResult.SkipAll)
        return (None, constants.DialogResult.No)

    def __clipboard_key(self, path: str) -> str:
        return os.path.normcase(os.path.abspath(path))

    def __item_from_path(self, path: str) -> types.SimpleNamespace:
        return self.__create_item_attribute(
            TreeExplorer.ItemType.DIRECTORY
            if os.path.isdir(path)
            else TreeExplorer.ItemType.FILE,
            path,
        )

    def __in_app_clipboard(self) -> tuple[list[types.SimpleNamespace], bool]:
        """The items of the in-app clipboard and whether they are to be
        moved."""
        if TreeExplorer.cut_items is not None:
            return (TreeExplorer.cut_items, True)
        return (TreeExplorer.copy_items or [], False)

    def __has_pasteable_items(self) -> bool:
        """Whether a paste would have anything to paste.

        The system clipboard counts too, since the OS file manager's own
        copies and cuts land there."""
        if TreeExplorer.cut_items is not None or TreeExplorer.copy_items is not None:
            return True
        try:
            return components.osclipboard.get_files() is not None
        except Exception:
            return False

    def __collect_paste_items(self) -> tuple[list[types.SimpleNamespace], bool] | None:
        """Resolve what a paste should work on: the items and whether they
        are to be moved, or None when there is nothing at all.

        The system clipboard is asked first, so items copied or cut in the
        OS file manager paste here as well. When it holds exactly the items
        of the in-app clipboard that list wins, since it also knows what
        each item is, which the paths alone cannot tell."""
        try:
            system: tuple[list[str], bool] | None = components.osclipboard.get_files()
        except Exception:
            system = None
        in_app: list[types.SimpleNamespace]
        is_cut: bool
        in_app, is_cut = self.__in_app_clipboard()
        if system is None:
            return (in_app, is_cut) if in_app else None
        paths: list[str]
        move: bool
        paths, move = system
        if in_app and {self.__clipboard_key(p) for p in paths} == {
            self.__clipboard_key(i.path) for i in in_app
        }:
            return (in_app, is_cut)
        return ([self.__item_from_path(path) for path in paths], move)

    def __publish_to_system_clipboard(
        self, items: list[types.SimpleNamespace], move: bool
    ) -> None:
        """Hand the items to the system clipboard, so that the OS file
        manager can paste them.

        Best effort: the in-app clipboard remains the source of truth, so a
        clipboard that cannot be written only costs the OS interop."""
        try:
            components.osclipboard.set_files([i.path for i in items], move)
        except Exception:
            self.main_form.display.repl_display_error(traceback.format_exc())

    def __release_system_clipboard(self) -> None:
        """Empty the system clipboard once a cut consumed its sources."""
        try:
            components.osclipboard.clear_files()
        except Exception:
            self.main_form.display.repl_display_error(traceback.format_exc())

    def _set_progress_text(self, text: str) -> None:
        """Show *text* in the progress row, elided to the label's width.

        The full value stays in the tooltip, so a clipped file name can still
        be inspected. The fallback width is only used before the row has been
        laid out; afterwards the label's real width drives the elision.
        """
        label: qt.QLabel = self.paste_progress_label
        label.setToolTip(text)
        width: int = label.width() or PROGRESS_LABEL_FALLBACK_WIDTH
        label.setText(
            label.fontMetrics().elidedText(text, qt.Qt.TextElideMode.ElideRight, width)
        )

    def _reset_progress_row(self) -> None:
        """Hide the shared row and clear every trace of the last operation."""
        self.paste_progress_row.hide()
        self.paste_cancel_button.setEnabled(True)
        self._set_progress_text("")
        self.paste_progress_bar.setRange(0, 1)
        self.paste_progress_bar.setValue(0)

    def _set_progress_bytes(self, done: int, total: int) -> None:
        """Show *done* of *total* bytes on the shared bar.

        `QProgressBar` ranges are 32-bit too, so a total beyond that is shown
        in thousandths instead; anything smaller keeps its exact byte range.
        """
        maximum: int = max(int(total), 1)
        value: int = int(done)
        if maximum > PROGRESS_BAR_INT_LIMIT:
            value = value * PROGRESS_BAR_SCALED_STEPS // maximum
            maximum = PROGRESS_BAR_SCALED_STEPS
        self.paste_progress_bar.setRange(0, maximum)
        self.paste_progress_bar.setValue(max(min(value, maximum), 0))

    @qt.pyqtSlot(object, object, str, object)
    def on_paste_progress(
        self, done: int, total: int, name: str, owner: object
    ) -> None:
        """GUI slot: show the worker's byte progress and the current file."""
        if owner is not self.__paste_token:
            return
        self._set_progress_bytes(done, total)
        self._set_progress_text("Pasting {}...".format(name) if name else "Pasting...")

    @qt.pyqtSlot(object)
    def on_paste_finished(self, outcome: object) -> None:
        """GUI slot: report the result, release a consumed cut, refresh once."""
        result: PasteOutcome = cast(PasteOutcome, outcome)
        if result.owner is not self.__paste_token:
            return  # another tab's paste; the coordinator still freed the guard
        destination: str | None = self.__paste_destination
        self._reset_progress_row()
        self.__paste_worker = None
        self.__paste_cancel_event = None
        try:
            # Watch again what the cut released (where it still exists), then
            # let the open tabs follow the files it moved (see PasteOutcome).
            self.__restore_paste_release()
            for moved_source, moved_destination in result.moved:
                self.__relocate_open_tabs(moved_source, moved_destination)
            if result.error is not None:
                self.main_form.display.repl_display_error(result.error)
            if result.error is None or result.failed:
                # Failed items are counted in the summary; a paste that broke
                # outside any item has only its traceback to report.
                summary: str = "{} {} of {} item{}".format(
                    "Moved" if result.is_cut else "Pasted",
                    result.pasted,
                    result.total,
                    "" if result.total == 1 else "s",
                )
                if result.skipped:
                    summary += ", skipped {}".format(result.skipped)
                if result.failed:
                    summary += ", failed {}".format(result.failed)
                if result.cancelled:
                    summary += ", cancelled"
                self.main_form.display.repl_display_message(summary + ".")
            # A cut consumed the sources, so it has to release the clipboard;
            # a copy keeps it, so the same selection can be pasted into another
            # directory. A paste that landed nothing -- or failed or was
            # cancelled -- keeps it too, so it can be retried.
            if (
                result.is_cut
                and result.pasted > 0
                and not result.cancelled
                and result.error is None
            ):
                TreeExplorer.cut_items = None
                TreeExplorer.copy_items = None
                self.__release_system_clipboard()
            viewed: str | None = self.current_viewed_directory
            if (
                destination is not None
                and viewed is not None
                and functions.are_paths_same(destination, viewed)
            ):
                self.refresh()
        finally:
            self.__paste_active = False
            self.__paste_destination = None
            self.__paste_token = None

    def release_watches_under(self, path: str) -> list[str]:
        """Stop watching the shown directory if it lies on or below *path*."""
        return components.watchrelease.release_qt_watcher(self.__file_watcher, path)

    def restore_watches(self, directories: list[str]) -> None:
        components.watchrelease.restore_qt_watcher(self.__file_watcher, directories)

    def __restore_paste_release(self) -> None:
        """Re-watch what a cut released for its moves (see __paste_items)."""
        token: components.watchrelease.ReleaseToken = self.__paste_release
        self.__paste_release = []
        components.watchrelease.restore(token)

    def __relocate_open_tabs(self, old_path: str, new_path: str) -> None:
        """Let open tabs follow a file or directory this explorer moved."""
        tools: Any = getattr(self.main_form, "tools", None)
        relocate: Any = getattr(tools, "relocate_open_paths", None)
        if relocate is None:
            return
        try:
            relocate(old_path, new_path)
        except Exception:
            traceback.print_exc()

    def __abort_paste(self) -> None:
        """Release the guard when preparation fails before the worker starts."""
        self.__restore_paste_release()
        _PASTE.release()
        self.__paste_active = False
        self.__paste_destination = None
        self.__paste_token = None
        self._reset_progress_row()

    @qt.pyqtSlot(object, object, str, object)
    def on_delete_progress(
        self, done: int, total: int, name: str, owner: object
    ) -> None:
        """GUI slot: show the delete worker's progress in the shared row."""
        if owner is not self.__delete_token:
            return
        self._set_progress_bytes(done, total)
        self._set_progress_text(
            "{} {}...".format(self.__delete_verb, name)
            if name
            else "{}...".format(self.__delete_verb)
        )

    @qt.pyqtSlot(object)
    def on_delete_finished(self, outcome: object) -> None:
        """GUI slot: report the delete, release watched files and refresh once."""
        result: DeleteOutcome = cast(DeleteOutcome, outcome)
        if result.owner is not self.__delete_token:
            return
        viewed: str | None = self.__delete_viewed_directory
        self._reset_progress_row()
        self.__delete_worker = None
        self.__delete_cancel_event = None
        try:
            for error in result.errors:
                self.main_form.display.repl_display_error(error)
            summary: str = "Deleted {} of {} item{}".format(
                result.deleted,
                result.total,
                "" if result.total == 1 else "s",
            )
            if result.cancelled:
                summary += ", cancelled"
            self.main_form.display.repl_display_message(summary + ".")
            # Open tabs of what was deleted keep their text but are marked
            # modified, with one warning (Tools.flag_deleted_paths). Done here
            # because the watches are dropped just below, possibly before the
            # watcher's own DELETED events arrive.
            tools: Any = getattr(self.main_form, "tools", None)
            flag_deleted: Any = getattr(tools, "flag_deleted_paths", None)
            if flag_deleted is not None:
                try:
                    flag_deleted(
                        list(result.deleted_files)
                        + self.__monitored_under(result.deleted_directories)
                    )
                except Exception:
                    traceback.print_exc()
            for path in result.deleted_files:
                # The file is gone for good: drop the watch for every tab
                # still showing it, not just one owner's reference.
                self.main_form.tools.pathwatcher_remove(path, force=True)
            self.__unwatch_under(result.deleted_directories)
            if (
                viewed is not None
                and self.current_viewed_directory is not None
                and functions.are_paths_same(viewed, self.current_viewed_directory)
            ):
                self.refresh()
        finally:
            self.__delete_active = False
            self.__delete_viewed_directory = None
            self.__delete_token = None
            self.__delete_verb = "Deleting"

    def __unwatch_under(self, directories: tuple[str, ...]) -> None:
        """Stop watching the open files that lived under deleted *directories*.

        Only the deleted files themselves used to be released, so an editor
        open on a file inside a deleted folder kept a dangling watch.
        """
        for path in self.__monitored_under(directories):
            self.main_form.tools.pathwatcher_remove(path, force=True)

    def __monitored_under(self, directories: tuple[str, ...]) -> list[str]:
        """The watched files that lie inside any of *directories*."""
        if not directories:
            return []
        watcher: Any = getattr(self.main_form.tools, "path_watcher", None)
        monitored: Any = getattr(watcher, "get_monitored_files", None)
        if monitored is None:
            return []
        prefixes: list[str] = [
            self.__path_key(directory).rstrip(os.sep) + os.sep
            for directory in directories
        ]
        return [
            path
            for path in list(monitored())
            if any(self.__path_key(path).startswith(prefix) for prefix in prefixes)
        ]

    def __abort_delete(self) -> None:
        """Release the shared guard when delete preparation fails."""
        _PASTE.release()
        self.__delete_active = False
        self.__delete_viewed_directory = None
        self.__delete_token = None
        self.__delete_verb = "Deleting"
        self._reset_progress_row()

    def __cancel_operation(self) -> None:
        """Cancel whichever background operation currently owns the row."""
        if self.__delete_cancel_event is not None:
            self.__delete_cancel_event.set()
            self.paste_cancel_button.setEnabled(False)
        elif self.__paste_cancel_event is not None:
            self.__paste_cancel_event.set()
            self.paste_cancel_button.setEnabled(False)

    def __cancel_paste(self) -> None:
        """Ask the worker to stop between files; it owns the actual cleanup."""
        self.__cancel_operation()

    def __paste_items(self) -> None:
        """Resolve a paste on the GUI thread, then copy it in the background.

        Clipboard access and the overwrite dialogs must stay on the GUI thread;
        only the resolved list of jobs crosses to ``_PasteWorker``. The
        module-level coordinator serialises pastes from every explorer tab,
        since they all share the one cut/copy clipboard.
        """
        if self.current_viewed_directory is None:
            self.main_form.display.repl_display_message(
                "Cannot paste: no directory is currently viewed!"
            )
            return
        with _PASTE.lock:
            if _PASTE.busy:
                self.main_form.display.repl_display_warning(
                    "Another paste is already in progress!"
                )
                return
            _PASTE.busy = True
        try:
            collected: tuple[list[types.SimpleNamespace], bool] | None
            collected = self.__collect_paste_items()
            if collected is None:
                self.main_form.display.repl_display_error(
                    "Copy AND Cut items list is empty!\n"
                    + "Cannot perform this action!"
                )
                self.__abort_paste()
                return
            items: list[types.SimpleNamespace]
            is_cut: bool
            items, is_cut = collected
            destination_dir: str = self.current_viewed_directory
            jobs: list[PasteJob] = []
            force_overwrite: bool = False
            force_copy: bool = False
            force_skip: bool = False
            skipped_count: int = 0
            for it in items:
                path: str = it.path
                itype: "TreeExplorer.ItemType" = it.itype
                base_name: str = os.path.basename(path)
                new_path: str = os.path.join(destination_dir, base_name)
                if functions.are_paths_same(path, new_path):
                    self.main_form.display.repl_display_warning(
                        "Skipped '{}': it is already in this directory!".format(
                            base_name
                        )
                    )
                    skipped_count += 1
                    continue
                is_symlink: bool = os.path.islink(path)
                if (
                    not is_symlink
                    and itype
                    in (
                        TreeExplorer.ItemType.DIRECTORY,
                        TreeExplorer.ItemType.BASE_DIRECTORY,
                    )
                    and (
                        functions.are_paths_same(path, destination_dir)
                        or functions.is_parent_directory(
                            base_path=path, tested_path=destination_dir
                        )
                    )
                ):
                    # copytree would walk into its own growing output until
                    # the path got too long or the disk filled up.
                    self.main_form.display.repl_display_warning(
                        "Skipped '{}': a directory cannot be pasted into "
                        "itself or one of its subdirectories!".format(base_name)
                    )
                    skipped_count += 1
                    continue
                destination: str | None
                if os.path.lexists(new_path):
                    if force_overwrite:
                        destination = new_path
                    elif force_copy:
                        destination = self.__paste_copy_path(new_path, itype)
                    elif force_skip:
                        destination = None
                    else:
                        destination, response = self.__resolve_paste_target(
                            path, itype, base_name, new_path
                        )
                        if response is constants.DialogResult.OverwriteAll:
                            force_overwrite = True
                        elif response is constants.DialogResult.RenameAll:
                            force_copy = True
                        elif response is constants.DialogResult.SkipAll:
                            force_skip = True
                else:
                    destination = new_path
                if destination is None:
                    skipped_count += 1
                    continue
                jobs.append(
                    PasteJob(path, destination, itype, is_cut, is_symlink, base_name)
                )
            self.__paste_destination = destination_dir
            self.__paste_active = True
            self.paste_cancel_button.setEnabled(True)
            self._reset_progress_row()
            self._set_progress_text("Pasting...")
            self.paste_progress_row.show()
            cancel_event: threading.Event = threading.Event()
            self.__paste_cancel_event = cancel_event
            token: object = object()
            self.__paste_token = token
            # A cut moves its sources with a rename, which Windows refuses
            # for a directory while anything below it is watched. Release
            # those watches until the worker is done (on_paste_finished).
            if is_cut:
                self.__paste_release = components.watchrelease.release(
                    [job.source for job in jobs]
                )
            self.__paste_worker = _PasteWorker(
                jobs, is_cut, skipped_count, len(items), cancel_event, token
            )
            _PASTE.track(self.__paste_worker, cancel_event, "paste")
            self.__paste_worker.start()
        except Exception:
            self.__abort_paste()
            self.main_form.display.repl_display_error(traceback.format_exc())
            # The clipboard is kept on failure, so the paste can be retried.

    def __copy_items(self) -> None:
        items: list[types.SimpleNamespace] = []
        for i in self.selectedIndexes():
            it: qt.QStandardItem = self.model().itemFromIndex(i)  # type: ignore[union-attr]
            if it is None or not hasattr(it, "attributes"):
                continue
            if it.attributes.disk:
                continue
            if it.attributes.itype in [
                TreeExplorer.ItemType.FILE,
                TreeExplorer.ItemType.DIRECTORY,
                TreeExplorer.ItemType.BASE_DIRECTORY,
            ]:
                items.append(it.attributes)
        if len(items) == 0:
            self.main_form.display.repl_display_message("Nothing selected to copy!")
            return
        TreeExplorer.cut_items = None
        TreeExplorer.copy_items = items
        self.__publish_to_system_clipboard(items, move=False)
        self.main_form.display.repl_display_message("Copied items:")
        for i in items:  # type: ignore[assignment]
            self.main_form.display.repl_display_message(
                '  {}: "{}"'.format(i.itype.name.lower(), i.path)  # type: ignore[attr-defined]
            )

    def __cut_items(self) -> None:
        items: list[types.SimpleNamespace] = []
        for i in self.selectedIndexes():
            it: qt.QStandardItem = self.model().itemFromIndex(i)  # type: ignore[union-attr]
            if it is None or not hasattr(it, "attributes"):
                continue
            if it.attributes.disk:
                continue
            if it.attributes.itype in [
                TreeExplorer.ItemType.FILE,
                TreeExplorer.ItemType.DIRECTORY,
            ]:
                items.append(it.attributes)
        if len(items) == 0:
            self.main_form.display.repl_display_message("Nothing selected to cut!")
            return
        TreeExplorer.cut_items = items
        TreeExplorer.copy_items = None
        self.__publish_to_system_clipboard(items, move=True)
        self.main_form.display.repl_display_message("Cut items:")
        for i in items:  # type: ignore[assignment]
            self.main_form.display.repl_display_message(
                '  {}: "{}"'.format(i.itype.name.lower(), i.path)  # type: ignore[attr-defined]
            )

    def __delete_items(self) -> None:
        """Validate a delete on the GUI thread, then delete in the background.

        The confirmation, the "cannot delete" guards and the path-watcher
        cleanup all stay here or in the finish slot; only the resolved
        ``DeleteJob`` records cross to ``_DeleteWorker``. The shared footer row
        shows progress, and the shared guard keeps a delete from racing a paste.
        """
        items: list[types.SimpleNamespace] = []
        selected: list[types.SimpleNamespace] = []
        for i in self.selectedIndexes():
            item: qt.QStandardItem = self.model().itemFromIndex(i)  # type: ignore[union-attr]
            if item is None or not hasattr(item, "attributes"):
                continue
            selected.append(item.attributes)
            if item.attributes.disk:
                continue
            if item.attributes.itype in [
                TreeExplorer.ItemType.FILE,
                TreeExplorer.ItemType.DIRECTORY,
            ]:
                items.append(item.attributes)
        if len(items) == 0:
            if len(selected) == 0:
                self.main_form.display.repl_display_warning(
                    "Nothing selected to delete!"
                )
            else:
                self.main_form.display.repl_display_warning(
                    "The viewed directory and the drives cannot be deleted!"
                )
            return
        with _PASTE.lock:
            if _PASTE.busy:
                self.main_form.display.repl_display_warning(
                    "Another paste or delete is already in progress!"
                )
                return
        message: str = "What would you like to do with the {} selected items?".format(
            len(items)
        )
        reply: int = DeleteDialog.warning(message)
        if reply == constants.DialogResult.Cancel.value:
            return
        elif reply == constants.DialogResult.RecycleBin.value:
            use_recycle_bin: bool = True
        elif reply == constants.DialogResult.PermanentDelete.value:
            use_recycle_bin = False
        else:
            return
        jobs: list[DeleteJob] = []
        for it in items:
            path: str = it.path
            if not os.path.lexists(path):
                self.main_form.display.repl_display_message(
                    "Item '{}'\n does not seem to exist!!".format(path),
                    message_type=constants.MessageType.WARNING,
                )
                continue
            if functions.are_paths_same(path, self.current_viewed_directory):
                self.main_form.display.repl_display_warning(
                    "Cannot delete the path that you are currently viewing!\n"
                    + f"  {path}"
                )
                continue
            elif functions.is_parent_directory(
                base_path=path,
                tested_path=self.current_viewed_directory,  # type: ignore[arg-type]
            ):
                self.main_form.display.repl_display_warning(
                    "Cannot delete a path above the path that you are "
                    + "currently viewing!\n"
                    + f"  {path}"
                )
                continue
            jobs.append(
                DeleteJob(path, it.itype, os.path.islink(path), use_recycle_bin)
            )
        if not jobs:
            return
        with _PASTE.lock:
            if _PASTE.busy:
                self.main_form.display.repl_display_warning(
                    "Another paste or delete is already in progress!"
                )
                return
            _PASTE.busy = True
        try:
            self.__delete_viewed_directory = self.current_viewed_directory
            self.__delete_active = True
            self.__delete_verb = "Recycling" if use_recycle_bin else "Deleting"
            self.paste_cancel_button.setEnabled(True)
            self._reset_progress_row()
            self._set_progress_text("{}...".format(self.__delete_verb))
            self.paste_progress_row.show()
            cancel_event: threading.Event = threading.Event()
            self.__delete_cancel_event = cancel_event
            token: object = object()
            self.__delete_token = token
            self.__delete_worker = _DeleteWorker(jobs, cancel_event, token)
            _PASTE.track(self.__delete_worker, cancel_event, "delete")
            self.__delete_worker.start()
        except Exception:
            self.__abort_delete()
            self.main_form.display.repl_display_error(traceback.format_exc())

    def __open_items(self, model_index: qt.QModelIndex | None = None) -> None:
        try:
            indexes: tuple[qt.QModelIndex, ...]
            if model_index is not None:
                indexes = (model_index,)
            else:
                indexes = self.selectedIndexes()  # type: ignore[assignment]
            for i in indexes:
                item: qt.QStandardItem = self.model().itemFromIndex(i)  # type: ignore[union-attr]
                if item is None:
                    continue
                self.open_item(item)
        except Exception:
            self.main_form.display.repl_display_error(traceback.format_exc())

    def __item_double_click(self, model_index: qt.QModelIndex) -> None:
        self.__open_items(model_index)

    def scroll_and_ensure_item_visible(self, item: qt.QStandardItem) -> None:
        """Scroll the tree view to ensure the given item is visible.

        Args:
            item: The QStandardItem to scroll into view.
        """
        self.scrollTo(
            item.index(),
            qt.QAbstractItemView.ScrollHint.EnsureVisible,
        )

    def open_item(self, item: qt.QStandardItem) -> None:
        if hasattr(item, "attributes") == False:
            index: qt.QModelIndex = item.index()
            if self.isExpanded(index):
                self.collapse(index)
            else:
                self.expand(index)
            return
        if item.attributes.itype in [  # type: ignore[attr-defined]
            TreeExplorer.ItemType.DIRECTORY,
            TreeExplorer.ItemType.BASE_DIRECTORY,
        ]:
            item_attributes: Any = item.attributes  # type: ignore[attr-defined]
            self.display_directory(
                item_attributes.path,
                disk=item_attributes.disk,
            )
        if item.attributes.itype == TreeExplorer.ItemType.FILE:  # type: ignore[attr-defined]
            self.open_file_signal.emit(item.attributes.path)  # type: ignore[attr-defined]
        if item.attributes.itype == TreeExplorer.ItemType.DISK:  # type: ignore[attr-defined]
            if data.platform == "Windows":
                self.display_windows_disks()

    def display_windows_disks(self) -> None:
        """Populate the view with the logical drives of the machine.

        Drive rows are typed as directories so that they navigate like any
        other folder, and are flagged as disks to keep them out of the
        cut, copy and delete paths, which would otherwise take a whole drive
        with them.
        """
        if data.platform != "Windows":
            return
        # The drive list supersedes a slow listing still on its way, and it
        # no longer shows the folder it was opened from, so that folder's
        # changes must not reload it over the drive list.
        if self.__pending_listing is not None:
            self.__pending_listing = None
            self.__show_listing_wait(False)
        self.directory_changed_timer.stop()
        self.__last_changed_path = None
        self.__reload_after_edit = False
        watched: list[str] = self.__file_watcher.directories()
        if watched:
            self.__file_watcher.removePaths(watched)
        self.__os_icon_rows = {}
        tree_model: qt.QStandardItemModel = self.__init_tree_model()
        base_item: qt.QStandardItem = self.create_standard_item(
            "Computer", bold=False, icon=self.computer
        )
        base_item.attributes = self.__create_item_attribute(  # type: ignore[attr-defined]
            TreeExplorer.ItemType.COMPUTER,
            None,  # type: ignore[arg-type]
        )
        tree_model.appendRow(base_item)
        drives: str = win32api.GetLogicalDriveStrings()
        drives_list: list[str] = drives.split("\000")[:-1]
        for d in drives_list:
            d = functions.unixify_path(d)
            item: qt.QStandardItem = self.create_standard_item(
                d, bold=False, icon=self.disk_icon
            )
            item.attributes = self.__create_item_attribute(  # type: ignore[attr-defined]
                TreeExplorer.ItemType.DIRECTORY, d, disk=True
            )
            base_item.appendRow(item)
        self.base_item = base_item
        self.setModel(tree_model)
        tree_model.itemChanged.connect(self.__item_changed)
        self.expand(base_item.index())
        self.__vcs_clear()
        self.__nav_record(NavLocation(None, True))

    def __row_icon(self, file_type: str, hidden: bool) -> qt.QIcon:
        """The icon of a row of *file_type* ('/' for a directory), cached.

        A hidden row's icon is faded once per type instead of once per row.
        """
        key: tuple[str, bool] = (file_type, hidden)
        icon: qt.QIcon | None = self.__row_icons.get(key)
        if icon is None:
            if file_type == "/":
                icon = self.folder_icon
            elif file_type == EXECUTABLE_FILE_TYPE:
                icon = functions.get_executable_icon()
            else:
                icon = functions.get_language_file_icon(file_type)
            if hidden:
                icon = functions.change_icon_opacity(icon, 0.3)
            self.__row_icons[key] = icon
        return icon

    def create_directory_list(self, directory: str) -> list[qt.QStandardItem]:
        """The rows of *directory*, folders first. Raises OSError if unreadable.

        display_directory reads the directory on a worker thread first and
        leaves the result in `__prescanned`, which is used when it is for this
        directory; any other call reads it here. Either way the rows are built
        on the GUI thread. This stays the one entry point of a listing, which
        is what the tests patch to make a directory unreadable.
        """
        scan: _DirectoryScan | None = self.__prescanned
        entries: list[DirectoryEntry]
        if (
            scan is not None
            and scan.done.is_set()
            and isinstance(directory, str)
            and self.__path_key(scan.directory) == self.__path_key(directory)
        ):
            if scan.error is not None:
                raise scan.error
            entries = scan.entries or []
        else:
            entries = _read_directory(directory)
        dir_items: list[qt.QStandardItem] = []
        file_items: list[qt.QStandardItem] = []
        os_icon_rows: dict[str, tuple[int, int]] = {}
        for entry in entries:
            if entry.os_icon is not None and not entry.is_dir:
                os_icon_rows[entry.path] = entry.os_icon
            item: qt.QStandardItem = self.create_standard_item(
                entry.name,
                bold=False,
                icon=self.__row_icon(entry.file_type, entry.hidden),
            )
            item.attributes = self.__create_item_attribute(  # type: ignore[attr-defined]
                TreeExplorer.ItemType.DIRECTORY
                if entry.is_dir
                else TreeExplorer.ItemType.FILE,
                entry.path,
                entry.hidden,
            )
            if entry.is_dir:
                dir_items.append(item)
            else:
                file_items.append(item)
        dir_items.sort(key=lambda s: _sort_key(s.text()))
        file_items.sort(key=lambda s: _sort_key(s.text()))
        item_list: list[qt.QStandardItem] = dir_items + file_items
        self.__os_icon_rows = os_icon_rows
        return item_list

    """
    Overriden events
    """

    def _resolve_item_tooltip(
        self, item: qt.QStandardItem, pos: qt.QPoint
    ) -> str | None:
        """The metadata tooltip, a live line with the VCS state, and for an
        image file its thumbnail (decoded in the background: the first hover
        shows the text, the picture is swapped in when it is ready)."""
        text: str | None = self.__resolve_base_tooltip(item, pos)
        attributes: Any = getattr(item, "attributes", None)
        path: str | None = getattr(attributes, "path", None)
        if text is None or not isinstance(path, str):
            return text
        self.__start_preview(path, getattr(attributes, "itype", None))
        return self.__finish_tooltip(path, text)

    def __finish_tooltip(self, path: str, text: str) -> str:
        """The final tooltip for *path*: the VCS line is added, and when the
        image preview is ready the whole thing becomes rich text with it."""
        text = self.__with_vcs_line(path, text)
        cached: tuple[tuple[int, int], ImagePreview | None] | None = (
            self.__preview_cache.get(path)
        )
        if cached is None or cached[1] is None:
            return text
        return _rich_preview_tooltip(text, cached[1])

    def __start_preview(self, path: str, itype: Any) -> None:
        """Begin decoding a thumbnail for an image file, once per file version.

        The cache entry carries the file's (mtime, size): a file that changed
        is decoded again, and a stale preview is dropped at once rather than
        shown until the new one arrives. A failure is cached too, or a broken
        image would be retried on every hover.
        """
        if itype != TreeExplorer.ItemType.FILE or not _is_previewable_image(path):
            return
        try:
            info: os.stat_result = os.stat(path)
        except OSError:
            return
        signature: tuple[int, int] = (info.st_mtime_ns, info.st_size)
        cached = self.__preview_cache.get(path)
        if cached is not None:
            if cached[0] == signature:
                return
            del self.__preview_cache[path]
        if path in self.__preview_inflight:
            return
        if info.st_size > IMAGE_PREVIEW_MAX_BYTES:
            self.__preview_cache[path] = (signature, None)
            return
        self.__preview_inflight.add(path)
        _HOVER.submit(
            functools.partial(self.__compute_preview, path, signature),
            on_drop=functools.partial(self.__preview_inflight.discard, path),
        )

    def __compute_preview(self, path: str, signature: tuple[int, int]) -> None:
        """Worker thread: decode the thumbnail, then hand it to the GUI thread."""
        preview: ImagePreview | None = _build_image_preview(path)
        try:
            self.__preview_ready.emit(path, signature, preview)
        except RuntimeError:
            pass  # the explorer was destroyed while the image decoded

    @qt.pyqtSlot(str, object, object)
    def on_preview_ready(self, path: str, signature: object, preview: object) -> None:
        self.__preview_inflight.discard(path)
        self.__preview_cache[path] = (
            cast(tuple[int, int], signature),
            cast("ImagePreview | None", preview),
        )
        if preview is None or self.__tooltip_current is None:
            return
        if self.__tooltip_current[0] != path:
            return
        base: str | None = self.__tooltip_cache.get(path)
        if base is not None and qt.QToolTip.isVisible():
            qt.QToolTip.showText(
                self.__tooltip_current[1], self.__finish_tooltip(path, base), self.tree
            )

    def _os_icon(self, item: qt.QStandardItem) -> qt.QIcon | None:
        """The shell icon to paint for *item*, or None to keep its own icon.

        Asked by the delegate for every row it paints, so only the rows on
        screen are ever read. A row whose icon is not cached yet starts a read
        on the `_ICONS` worker and keeps its placeholder (the executable icon,
        or its language icon) until the result repaints the view; a file
        that has no icon, or could not be read, keeps it for good. No stat
        here: the file's signature came with the listing.
        """
        if not self.__os_icon_rows:
            return None
        attributes: Any = getattr(item, "attributes", None)
        if attributes is None or attributes.itype != TreeExplorer.ItemType.FILE:
            return None
        path: Any = attributes.path
        if not isinstance(path, str):
            return None
        signature: tuple[int, int] | None = self.__os_icon_rows.get(path)
        if signature is None:
            return None
        known: bool
        icon: qt.QIcon | None
        known, icon = _OS_ICON_CACHE.lookup(path, signature)
        if known:
            if icon is not None and attributes.hidden:
                return _OS_ICON_CACHE.faded(path, signature)
            return icon
        key: str = _OS_ICON_CACHE.key(path)
        if key not in self.__os_icon_inflight:
            self.__os_icon_inflight.add(key)
            _ICONS.submit(
                functools.partial(self.__compute_os_icon, path, signature),
                on_drop=functools.partial(self.__os_icon_inflight.discard, key),
            )
        return None

    def __compute_os_icon(self, path: str, signature: tuple[int, int]) -> None:
        """Worker thread: read the shell icon, then hand it to the GUI thread."""
        images: list[qt.QImage] | None = components.osicons.extract_shell_icon(path)
        try:
            self.__os_icon_ready.emit(path, signature, images)
        except RuntimeError:
            pass  # the explorer was destroyed while the icon was read

    @qt.pyqtSlot(str, object, object)
    def on_os_icon_ready(self, path: str, signature: object, images: object) -> None:
        """Cache a read shell icon (or the failure) and repaint the rows.

        The `QIcon` is built here: a `QPixmap` belongs to the GUI thread.
        """
        self.__os_icon_inflight.discard(_OS_ICON_CACHE.key(path))
        icon: qt.QIcon | None = None
        if isinstance(images, list) and images:
            icon = qt.QIcon()
            for image in images:
                icon.addPixmap(qt.QPixmap.fromImage(image))
            if icon.isNull():
                icon = None
        _OS_ICON_CACHE.store(path, cast(tuple[int, int], signature), icon)
        if icon is not None and path in self.__os_icon_rows:
            viewport: qt.QWidget | None = self.tree.viewport()
            if viewport is not None:
                viewport.update()

    def __with_vcs_line(self, path: str, text: str) -> str:
        """*text* with a 'VCS: <state>' line when *path* has a state.

        The row of the repository's own root directory gets the repository
        block instead: branch, checked-out commit and change counts.
        """
        snapshot = self.__vcs_snapshot
        if snapshot is None or snapshot.error is not None:
            return text
        if components.vcsstatus.path_key(path) == components.vcsstatus.path_key(
            snapshot.root
        ):
            return "{}\n\n{}".format(text, self.__vcs_repository_block(snapshot))
        state = snapshot.state_for(path)
        if state is None:
            return text
        return "{}\nVCS: {} ({})".format(text, state.name.lower(), snapshot.kind)

    def __resolve_base_tooltip(
        self, item: qt.QStandardItem, pos: qt.QPoint
    ) -> str | None:
        """
        The tooltip for *item*, resolved when the tooltip is first shown.

        Nothing is computed while the listing is built. The hover itself pays
        for one stat, which feeds the path, created, modified and accessed
        lines; the recursive directory size is the expensive part, so the
        first hover over a directory shows a 'Size: ...' placeholder, computes
        the total on a worker thread, and swaps the real line in if the
        tooltip is still showing. Resolved text is cached per path and cleared
        on every listing.
        """
        attributes = getattr(item, "attributes", None)
        item_path = getattr(attributes, "path", None)
        itype = getattr(attributes, "itype", None)
        if not isinstance(item_path, str) or itype not in (
            TreeExplorer.ItemType.FILE,
            TreeExplorer.ItemType.DIRECTORY,
            TreeExplorer.ItemType.BASE_DIRECTORY,
        ):
            return None
        cached: str | None = self.__tooltip_cache.get(item_path)
        if cached is not None:
            self.__tooltip_current = (item_path, pos)
            return cached
        try:
            info: os.stat_result = os.stat(item_path)
        except OSError:
            self.__tooltip_complete.add(item_path)
            return None
        if itype == TreeExplorer.ItemType.FILE:
            text: str = _tooltip_lines(item_path, info, None)
            self.__tooltip_cache[item_path] = text
            self.__tooltip_complete.add(item_path)
        else:
            text = _tooltip_lines(item_path, info, "...")
            self.__tooltip_cache[item_path] = text
            if item_path not in self.__tooltip_inflight:
                self.__tooltip_inflight.add(item_path)
                _HOVER.submit(
                    functools.partial(self.__compute_size_tooltip, item_path),
                    on_drop=functools.partial(self.__tooltip_dropped, item_path),
                )
        self.__tooltip_current = (item_path, pos)
        return text

    def __compute_size_tooltip(self, path: str) -> None:
        """Worker thread: the recursive directory total, then the full tooltip."""
        scan: tuple[int, bool] | None = _scan_directory_size(path)
        size_text: str | None
        if scan is None:
            size_text = None
        else:
            total, truncated = scan
            size_text = _format_size(total)
            if truncated:
                size_text = "> " + size_text
        try:
            self.__tooltip_ready.emit(path, _tooltip_text(path, size_text))
        except RuntimeError:
            pass  # the explorer was destroyed while the tree was walked

    def __tooltip_dropped(self, path: str) -> None:
        """The pool dropped this size request: let a later hover ask again."""
        self.__tooltip_inflight.discard(path)
        if self.__tooltip_cache.get(path, "").find("Size: ...") >= 0:
            del self.__tooltip_cache[path]

    @qt.pyqtSlot(str, object)
    def on_tooltip_ready(self, path: str, text: object) -> None:
        self.__tooltip_inflight.discard(path)
        if text is not None:
            self.__tooltip_cache[path] = str(text)
        self.__tooltip_complete.add(path)
        if self.__tooltip_current is not None and self.__tooltip_current[0] == path:
            _path, pos = self.__tooltip_current
            if qt.QToolTip.isVisible() and text is not None:
                shown: str = self.__finish_tooltip(path, str(text))
                qt.QToolTip.showText(pos, shown, self.tree)

    def _on_mouse_pressed(self, event: qt.QMouseEvent) -> None:
        # The view saw a press: the base class handles the bookkeeping, then
        # a right press builds the context menu and a left press on the root
        # row opens the path editor.
        super()._on_mouse_pressed(event)
        if event.button() == qt.Qt.MouseButton.RightButton:
            self.__apply_right_click(event)
        elif event.button() == qt.Qt.MouseButton.LeftButton:
            self.__root_item_pressed(event)
        elif event.button() == qt.Qt.MouseButton.BackButton:
            self.navigate_back()
        elif event.button() == qt.Qt.MouseButton.ForwardButton:
            self.navigate_forward()

    def mousePressEvent(self, event: qt.QMouseEvent) -> None:  # type: ignore[override]
        # A press that reaches the tab directly (rather than the inner view)
        # has to build the same menu.
        super().mousePressEvent(event)
        if event.button() == qt.Qt.MouseButton.RightButton:
            self.__apply_right_click(event)

    def __apply_right_click(self, event: qt.QMouseEvent) -> None:
        # The context menu operates on the current selection, so the pressed
        # row has to be selected before it is built.
        index: qt.QModelIndex = self.indexAt(event.pos())
        selection_model: qt.QItemSelectionModel | None = self.selectionModel()
        if index.isValid() and selection_model is not None:
            # A right click inside the selection keeps it, a click outside
            # it narrows the selection to the pressed row.
            if not selection_model.isSelected(index):
                selection_model.select(
                    index,
                    qt.QItemSelectionModel.SelectionFlag.ClearAndSelect
                    | qt.QItemSelectionModel.SelectionFlag.Rows,
                )
        self.__item_right_click(index)

    """
    Public functions
    """

    def display_directory(
        self,
        directory: str,
        disk: bool = False,
        scroll_restore: bool = False,
        then: Callable[[bool], None] | None = None,
    ) -> bool:
        """Populate the view with the contents of *directory*.

        Return False (after reporting) when the directory cannot be listed,
        eg. a protected system directory such as 'C:/PerfLogs'. Nothing is
        committed in that case: the previous listing, the current directory
        and the file watcher stay exactly as they were, so the view can never
        end up claiming to show a directory it was never able to read.

        The one exception is a freshly created explorer, which has no model
        to keep (eg. a restored layout pointing at a now protected folder):
        it gets a well-formed empty listing instead of no model at all.

        The directory is read on a worker thread. Up to LISTING_SYNC_WAIT_S
        is waited for it, which covers any local directory, and the listing
        then lands before this returns, exactly as before. A slower read (a
        network share, an offline drive) returns True at once with the old
        listing still shown and the tab's spinner on; the listing lands, or
        the error is reported, when the read finishes -- unless a newer
        listing was asked for meanwhile, which supersedes it. *then* is
        called with the final result either way, which is where callers put
        what has to follow the landing (history, selection).
        """
        # Rebuilding the listing replaces the row a root edit is open on: do
        # not leave an edit behind that points at a row the model dropped.
        if self.editing_root_item is not None:
            self.__reset_root_edit()
        if not isinstance(directory, str):
            return False
        pending: _ListingRequest | None = self.__pending_listing
        is_reload: bool = self.current_viewed_directory is not None and (
            self.__path_key(directory) == self.__path_key(self.current_viewed_directory)
        )
        if (
            is_reload
            and pending is not None
            and self.__path_key(pending.directory) != self.__path_key(directory)
        ):
            # A refresh of the directory being left while a slow navigation
            # is pending: the navigation wins, the refresh would only cancel it.
            if then is not None:
                then(False)
            return True
        request: _ListingRequest = _ListingRequest(
            directory,
            disk,
            scroll_restore,
            self.__nav_traversing,
            then,
            # A reload wants the directory as it is now, so it never reuses a
            # read that started before the change it reloads for.
            self.__scan_for(directory, fresh=is_reload),
        )
        self.__pending_listing = request
        if request.scan.done.wait(LISTING_SYNC_WAIT_S):
            return self.__complete_listing(request)
        self.__show_listing_wait(True)
        self.main_form.display.write_to_statusbar(
            "Listing '{}' ...".format(directory), 3000
        )
        return True

    def __scan_for(self, directory: str, fresh: bool = False) -> _DirectoryScan:
        """The read of *directory* already under way, or a new one (always a
        new one when *fresh*)."""
        key: str = self.__path_key(directory)
        running: _DirectoryScan | None = self.__scans.get(key)
        if not fresh and running is not None and not running.done.is_set():
            return running
        scan: _DirectoryScan = _DirectoryScan(directory, self.__notify_scanned)
        self.__scans[key] = scan
        return scan

    def __notify_scanned(self, scan: _DirectoryScan) -> None:
        """Worker thread: hand a finished read to the GUI thread."""
        try:
            self.__listing_scanned.emit(scan)
        except RuntimeError:
            pass  # the explorer was destroyed while the directory was read

    @qt.pyqtSlot(object)
    def __on_listing_scanned(self, scan: object) -> None:
        """A read finished; land the listing still waiting for it, if any."""
        finished: _DirectoryScan = cast(_DirectoryScan, scan)
        key: str = self.__path_key(finished.directory)
        if self.__scans.get(key) is finished:
            del self.__scans[key]
        request: _ListingRequest | None = self.__pending_listing
        if request is None or request.scan is not finished:
            return  # landed already, or superseded by a newer listing
        if self.__editing_in_progress():
            # Replacing the model under an open editor would drop the name
            # being typed (Qt releases the editor without closeEditor).
            # It lands when the editor closes.
            self.__landing_after_edit = True
            return
        self.__complete_listing(request)

    def __land_pending(self) -> None:
        """Land a listing that finished while an editor was open."""
        request: _ListingRequest | None = self.__pending_listing
        if request is not None and request.scan.done.is_set():
            self.__complete_listing(request)

    def __show_listing_wait(self, waiting: bool) -> None:
        """The tab's spinner while a slow read is pending."""
        parent: Any = getattr(self, "_parent", None)
        animate: Any = getattr(parent, "_set_wait_animation", None)
        index_of: Any = getattr(parent, "indexOf", None)
        if animate is None or index_of is None:
            return
        try:
            animate(index_of(self), waiting)
        except Exception:
            pass  # cosmetic only

    def __complete_listing(self, request: _ListingRequest) -> bool:
        """Land *request* now that its read is done, then call its `then`."""
        if self.__pending_listing is request:
            self.__pending_listing = None
            self.__show_listing_wait(False)
        traversing: bool = self.__nav_traversing
        self.__nav_traversing = request.traversing
        self.__prescanned = request.scan
        try:
            readable: bool = self.__commit_listing(
                request.directory, request.disk, request.scroll_restore
            )
        finally:
            self.__prescanned = None
            self.__nav_traversing = traversing
        if request.then is not None:
            request.then(readable)
        return readable

    def __commit_listing(
        self, directory: str, disk: bool, scroll_restore: bool
    ) -> bool:
        """Show *directory*, whose read has finished (see display_directory)."""
        if self.editing_root_item is not None:
            self.__reset_root_edit()
        readable: bool = True
        try:
            lst: list[qt.QStandardItem] = self.create_directory_list(directory)
        except OSError as error:
            message = "Cannot open directory '{}':\n  {}".format(
                directory, error.strerror or error
            )
            self.main_form.display.repl_display_error(message)
            self.main_form.display.write_to_statusbar("Cannot open directory!", 3000)
            readable = False
            lst = []
            if self.model() is not None:
                return False

        # Watch the directory now shown. (A '_refresh_in_progress' flag used
        # to be raised around this block to mute the watcher, but
        # QFileSystemWatcher never emits from inside removePaths/addPath --
        # its events arrive later through the event loop -- so the flag never
        # muted anything and was removed.)
        watched_directories: list[str] = self.__file_watcher.directories()
        if len(watched_directories) > 0:
            self.__file_watcher.removePaths(watched_directories)
        directory_stat: os.stat_result | None = None
        if readable:
            try:
                directory_stat = os.stat(directory)
            except OSError:
                directory_stat = None
        changed_during_scan: bool = False
        if directory_stat is not None and stat.S_ISDIR(directory_stat.st_mode):
            if not self.__file_watcher.addPath(directory):
                # inotify watch limit, an unsupported file system, ...: the
                # listing will not follow changes on its own. Say so once per
                # listing instead of failing silently.
                print(
                    "ExCo: cannot watch '{}' for changes; use Refresh to "
                    "update the listing.".format(directory),
                    file=sys.stderr,
                )
            scan: _DirectoryScan | None = self.__prescanned
            if (
                scan is not None
                and scan.started_mtime_ns is not None
                and self.__path_key(scan.directory) == self.__path_key(directory)
                and directory_stat.st_mtime_ns != scan.started_mtime_ns
            ):
                # An entry changed while the directory was being read, before
                # the watch above existed: the listing may already be stale.
                changed_during_scan = True

        scroll_position: tuple[int, int] = (
            self.horizontalScrollBar().value(),
            self.verticalScrollBar().value(),
        )

        if readable and (
            self.current_viewed_directory is None
            or self.__path_key(self.current_viewed_directory)
            != self.__path_key(directory)
        ):
            # A different directory: a reload still pending for the old one
            # (a timer, or one postponed behind an editor) must not fire.
            self.directory_changed_timer.stop()
            self.__last_changed_path = None
            self.__reload_after_edit = False
        self.current_viewed_directory = directory
        # A new listing invalidates every cached tooltip: sizes may have
        # changed, and the items themselves are about to be rebuilt. In-flight
        # requests are kept: forgetting them started a duplicate walk for
        # every hover after a refresh. Their result lands in the new cache.
        self.__tooltip_cache = {}
        self.__tooltip_complete = set()
        self.__tooltip_current = None
        self.__preview_cache = {}
        tree_model, base_item = self.__build_directory_model(directory, disk, lst)
        self.base_item = base_item
        self.setModel(tree_model)
        tree_model.itemChanged.connect(self.__item_changed)
        self.expand(base_item.index())
        self.__vcs_refresh(directory)
        # Make sure the base item is visible
        self.scroll_and_ensure_item_visible(base_item)

        if scroll_restore:

            def __scroll_restore() -> None:
                x: int
                y: int
                x, y = scroll_position
                self.horizontalScrollBar().setValue(x)
                self.verticalScrollBar().setValue(y)

            qt.QTimer.singleShot(0, __scroll_restore)

        self.__update_tab_title()
        if readable:
            self.__nav_record(NavLocation(directory, disk))
        if changed_during_scan:
            # Reload it once, exactly as if the watcher had seen the change
            # (debounced and rate limited, selection kept).
            self.__last_changed_path = directory
            self.__schedule_watch_reload()
        return readable

    def __build_directory_model(
        self, directory: str, disk: bool, items: list[qt.QStandardItem]
    ) -> tuple[qt.QStandardItemModel, qt.QStandardItem]:
        """Build the model holding *items* under the row for *directory*."""
        tree_model: qt.QStandardItemModel = self.__init_tree_model()
        sd: tuple[str, str] = os.path.splitdrive(directory)
        base_item: qt.QStandardItem
        if disk == True:
            base_item = self.create_standard_item(
                directory, bold=False, icon=self.disk_icon
            )
            base_item.attributes = self.__create_item_attribute(  # type: ignore[attr-defined]
                TreeExplorer.ItemType.DISK, directory
            )
            tree_model.appendRow(base_item)
        elif sd[1] != "" and sd[1] != "\\":
            base_item = self.create_standard_item(
                functions.unixify_path(directory), bold=False, icon=self.folder_icon
            )
            base_item.attributes = self.__create_item_attribute(  # type: ignore[attr-defined]
                TreeExplorer.ItemType.BASE_DIRECTORY, directory
            )
            tree_model.appendRow(base_item)
        else:
            base_item = self.create_standard_item(
                sd[0], bold=False, icon=self.disk_icon
            )
            base_item.attributes = self.__create_item_attribute(  # type: ignore[attr-defined]
                TreeExplorer.ItemType.DISK, directory
            )
            tree_model.appendRow(base_item)
        for item in items:
            base_item.appendRow(item)
        return tree_model, base_item

    # ------------------------------------------------------------------
    # Navigation history (back / forward / up / places)
    # ------------------------------------------------------------------
    def __nav_same(self, first: NavLocation | None, second: NavLocation | None) -> bool:
        """Whether two locations are the same place ('D:' and 'd:/' are)."""
        if first is None or second is None:
            return first is second
        if first.path is None or second.path is None:
            return first.path is None and second.path is None
        return self.__path_key(first.path) == self.__path_key(second.path)

    def __nav_record(self, location: NavLocation) -> None:
        """The view has just landed on *location*: remember where it was.

        History follows where the view *lands* rather than who asked, so every
        way of navigating (opening a folder, editing the root path, the main
        window, a restored layout) is covered, and a refresh -- which lands on
        the same place -- records nothing. While back/forward are moving
        through the stacks the stacks are theirs to maintain.
        """
        current: NavLocation | None = self.__nav_current
        if self.__nav_same(current, location):
            self.__nav_current = location
        else:
            if current is not None and not self.__nav_traversing:
                self.__nav_back.append(current)
                del self.__nav_back[:-NAV_HISTORY_LIMIT]
                self.__nav_forward.clear()
            self.__nav_current = location
        self.__update_nav_buttons()

    def __nav_go(self, location: NavLocation, then: Callable[[bool], None]) -> bool:
        """Show *location* without recording it as a new navigation.

        *then* runs once the location has landed (at once, or after a slow
        read), with whether it could be shown.
        """
        self.__nav_traversing = True
        try:
            if location.path is None:
                if data.platform != "Windows":
                    return False
                self.display_windows_disks()
                then(True)
                return True
            return bool(
                self.display_directory(location.path, disk=location.disk, then=then)
            )
        finally:
            self.__nav_traversing = False

    def __nav_step(
        self, source: list[NavLocation], destination: list[NavLocation]
    ) -> bool:
        """Back (*source* = back stack) or Forward (*source* = forward stack).

        The entry moves between the stacks only once its listing has landed:
        a target that has since been deleted or become unreadable reports the
        usual error and leaves the history exactly as it was.
        """
        if not source:
            return False
        current: NavLocation | None = self.__nav_current
        target: NavLocation = source[-1]

        def landed(shown: bool) -> None:
            if not shown:
                return
            if source and source[-1] is target:
                source.pop()
            if current is not None:
                destination.append(current)
            self.__update_nav_buttons()

        return self.__nav_go(target, landed)

    def navigate_back(self) -> bool:
        """Go to the previous location. False when there is none, or it can
        no longer be shown (the error is reported and the history is kept)."""
        return self.__nav_step(self.__nav_back, self.__nav_forward)

    def navigate_forward(self) -> bool:
        """Undo the last Back. Same contract as `navigate_back`."""
        return self.__nav_step(self.__nav_forward, self.__nav_back)

    def navigate_up(self) -> bool:
        """Go to the parent directory -- or, from a drive root, to the drive
        list -- and select the folder the user came from.

        Unlike Back and Forward this is a new navigation: it is pushed on the
        history like opening a folder.
        """
        current: NavLocation | None = self.__nav_current
        parent: NavLocation | None = self.__nav_parent(current)
        if current is None or parent is None:
            return False
        came_from: str | None = current.path

        def landed(shown: bool) -> None:
            if shown and came_from is not None:
                self.__select_path(came_from)

        if parent.path is None:
            self.display_windows_disks()
            landed(True)
            return True
        return bool(self.display_directory(parent.path, disk=parent.disk, then=landed))

    def navigate_home(self) -> bool:
        """Go to the current user's home directory.

        Like Up this is a new navigation, so the place it leaves is pushed on
        the back stack and Forward is cleared. The Places menu offers the same
        as its first entry.
        """
        home: str = data.home_directory
        if not home:
            return False
        return bool(self.display_directory(home))

    def navigate_to_place(self, place: components.standardplaces.Place) -> bool:
        """Show *place*, an entry of the Places menu: a new navigation, like
        Up and Home. Computer (``path`` None) is the drive list, Windows only.
        False when the place cannot be shown (the error is reported)."""
        if place.path is None:
            if data.platform != "Windows":
                return False
            self.display_windows_disks()
            return True
        return bool(self.display_directory(place.path))

    def __nav_parent(self, location: NavLocation | None) -> NavLocation | None:
        """The location Up leads to, or None (drive list, filesystem root)."""
        if location is None or location.path is None:
            return None
        parent: str = functions.unixify_path_keep_symlink(
            os.path.join(location.path, os.pardir)
        )
        if self.__path_key(parent) == self.__path_key(location.path):
            # A root: on Windows the next step up is the list of drives
            return NavLocation(None, True) if data.platform == "Windows" else None
        return NavLocation(parent, False)

    def __select_path(self, path: str) -> None:
        """Select and scroll to the row of *path* in the current listing."""
        model: qt.QAbstractItemModel | None = self.model()
        if model is None:
            return
        key: str = self.__path_key(path)
        for item in self.iterate_items(model.invisibleRootItem()):  # type: ignore[attr-defined]
            candidate: Any = getattr(getattr(item, "attributes", None), "path", None)
            if isinstance(candidate, str) and self.__path_key(candidate) == key:
                self.setCurrentIndex(item.index())

                def scroll(row: qt.QStandardItem = item) -> None:
                    try:
                        self.scroll_and_ensure_item_visible(row)
                    except RuntimeError:
                        pass  # the listing was rebuilt in the meantime

                qt.QTimer.singleShot(0, scroll)
                return

    @staticmethod
    def __nav_label(location: NavLocation) -> str:
        return "Computer" if location.path is None else location.path

    def __update_nav_buttons(self) -> None:
        """Enable the footer buttons that lead somewhere, and name where."""
        targets: list[tuple[qt.QPushButton, NavLocation | None, str, str]] = [
            (
                self.nav_back_button,
                self.__nav_back[-1] if self.__nav_back else None,
                "Back",
                "Alt+Left",
            ),
            (
                self.nav_forward_button,
                self.__nav_forward[-1] if self.__nav_forward else None,
                "Forward",
                "Alt+Right",
            ),
            (
                self.nav_up_button,
                self.__nav_parent(self.__nav_current),
                "Up",
                "Alt+Up",
            ),
        ]
        for button, target, verb, shortcut in targets:
            button.setEnabled(target is not None)
            where: str = "" if target is None else " to " + self.__nav_label(target)
            button.setToolTip("{}{} ({})".format(verb, where, shortcut))

    def __vcs_clear(self) -> None:
        """Forget the repository: the listing is not inside one."""
        self.__vcs_repo = None
        self.__vcs_key = None
        self.__vcs_snapshot = None
        self.__vcs_fingerprint = None
        components.vcsstatus.provider().hold(self, None)
        self.__vcs_update_label()

    def __vcs_refresh(self, directory: str) -> None:
        """Find the repository of *directory* and ask for fresh status.

        The cached snapshot, when there is one, decorates the rows at once so
        a refresh does not flicker; the answer replaces it a moment later.
        """
        self.__vcs_clear()
        if not settings.get("tree_explorer_vcs_status"):
            return
        repo = components.vcsstatus.find_repo(directory)
        if repo is None:
            return
        provider = components.vcsstatus.provider()
        self.__vcs_repo = repo
        self.__vcs_key = components.vcsstatus.VcsStatusProvider.key_for(repo, directory)
        # Held while shown, so the cache never evicts it (nor stops watching
        # its repository's metadata) under an idle tab.
        provider.hold(self, self.__vcs_key)
        self.__vcs_snapshot = provider.cached(self.__vcs_key)
        self.__vcs_request(directory, repo)
        self.__vcs_update_label()

    @qt.pyqtSlot(str)
    def __on_vcs_metadata(self, root_key: str) -> None:
        """A commit/checkout changed the repository this tab shows."""
        repo = self.__vcs_repo
        directory = self.current_viewed_directory
        if repo is None or directory is None:
            return
        if components.vcsstatus.path_key(repo.root) == root_key:
            self.__vcs_request(directory, repo)

    @qt.pyqtSlot(str)
    def __on_editor_saved(self, path: str) -> None:
        """A document was saved: re-query when it lies in the shown repository.

        Saving overwrites the file in place, which neither the directory
        watcher nor the repository-metadata watcher can see.
        """
        repo = self.__vcs_repo
        directory = self.current_viewed_directory
        if repo is None or directory is None:
            return
        root: str = components.vcsstatus.path_key(repo.root)
        saved: str = components.vcsstatus.path_key(path)
        if saved.startswith(root + os.sep):
            self.__vcs_request(directory, repo)

    def __vcs_request(
        self, directory: str, repo: components.vcsstatus.RepoInfo
    ) -> None:
        """Ask for fresh status.

        The poll baseline comes back with the answer
        (`StatusSnapshot.fingerprints`): the provider's worker takes it just
        before the query starts, so an edit made while it runs still differs
        at the next poll -- and the directory scan no longer runs on the GUI
        thread at every listing.
        """
        self.__vcs_requests += 1
        components.vcsstatus.provider().request(directory, repo)

    def __vcs_repository_block(
        self, snapshot: components.vcsstatus.StatusSnapshot
    ) -> str:
        """The repository lines of the root row's tooltip."""
        lines: list[str] = [
            "Repository: {}".format(snapshot.kind),
            "Branch: {}".format(snapshot.branch),
        ]
        tracking = snapshot.tracking
        if tracking is not None and tracking.upstream is not None:
            lines.append("Upstream: {}".format(tracking.describe()))
        head = snapshot.head
        if head is not None:
            lines.append("Commit: {}".format(head.commit))
            lines.append("    {}".format(head.subject))
            lines.append("    {}, {}".format(head.author, head.date))
            if head.tags:
                lines.append("Tags: {}".format(", ".join(head.tags)))
            if head.phase:
                lines.append("Phase: {}".format(head.phase))
        lines.append("Changes: {}".format(snapshot.describe_counts()))
        return "\n".join(lines)

    def __vcs_poll(self) -> None:
        """Re-query when a file in the listed directory changed on disk.

        Catches an edit by another program (a formatter in the terminal, an
        external editor), which neither the directory watcher, the metadata
        watcher nor ExCo's own save signal can see. Only a *visible* explorer
        polls, and only when the fingerprint moved, so an idle one costs a
        directory scan every few seconds and no process.
        """
        repo = self.__vcs_repo
        directory = self.current_viewed_directory
        if repo is None or directory is None or not self.isVisible():
            return
        if self.__vcs_poll_pending:
            return  # a slow (network) scan must not pile up behind itself
        if components.vcsstatus.provider().is_running(self.__vcs_key):
            return  # the answer under way brings a fresh baseline
        # The scan runs on a worker thread: on a network share it is a round
        # trip per entry, which stalled the GUI every POLL_INTERVAL_MS.
        self.__vcs_poll_pending = True
        skip = components.vcsstatus.ignored_by(self.__vcs_snapshot)
        _HOVER.submit(
            functools.partial(self.__compute_vcs_poll, directory, skip),
            on_drop=self.__vcs_poll_dropped,
        )

    def __compute_vcs_poll(self, directory: str, skip: Any) -> None:
        """Worker thread: fingerprint *directory*, then hand it back."""
        fingerprint: int = components.vcsstatus.directory_fingerprint(directory, skip)
        try:
            self.__vcs_poll_result.emit(directory, fingerprint)
        except RuntimeError:
            pass  # the explorer was destroyed during the scan

    def __vcs_poll_dropped(self) -> None:
        self.__vcs_poll_pending = False

    @qt.pyqtSlot(str, object)
    def __on_vcs_poll_result(self, directory: str, fingerprint: object) -> None:
        self.__vcs_poll_pending = False
        repo = self.__vcs_repo
        current = self.current_viewed_directory
        if repo is None or current is None:
            return
        if self.__path_key(directory) != self.__path_key(current):
            return  # the view moved on while the scan ran
        if self.__vcs_fingerprint is None:
            self.__vcs_fingerprint = int(cast(int, fingerprint))
        elif fingerprint != self.__vcs_fingerprint:
            self.__vcs_request(current, repo)

    @qt.pyqtSlot(str, object)
    def __on_vcs_status(self, key: str, snapshot: Any) -> None:
        if key != self.__vcs_key:
            return
        self.__vcs_snapshot = snapshot
        directory: str | None = self.current_viewed_directory
        if directory is not None:
            fingerprints: dict[str, int] = getattr(snapshot, "fingerprints", {})
            self.__vcs_fingerprint = fingerprints.get(
                components.vcsstatus.path_key(directory)
            )
        self.__vcs_update_label()
        if self.model() is not None:
            self.viewport().update()
            self._resize_horizontal_scrollbar()

    def __vcs_update_label(self) -> None:
        """Footer label: 'git: main \u00b7 7b05e612 \u00b7 3M 1A 2?', hidden outside a repo.

        The tool name is a link that opens the copy menu (`__on_vcs_link`); the
        loading and error states are plain text, so nothing there is clickable.
        """
        repo = self.__vcs_repo
        if repo is None:
            self.vcs_label.hide()
            self.vcs_row.hide()
            return
        snapshot = self.__vcs_snapshot
        self.vcs_label.setTextFormat(qt.Qt.TextFormat.PlainText)
        if snapshot is None:
            self.vcs_label.setText(
                "{}: {}".format(repo.kind, components.vcsstatus.read_branch(repo))
            )
            self.vcs_label.setToolTip(repo.root)
        elif snapshot.error is not None:
            self.vcs_label.setText("{} \u00b7 !".format(snapshot.summary()))
            self.vcs_label.setToolTip("{}\n{}".format(repo.root, snapshot.error))
        else:
            self.vcs_label.setTextFormat(qt.Qt.TextFormat.RichText)
            link_color: str = components.vcsstatus.theme_link_color(
                settings.get_theme()
            )
            self.vcs_label.setText(snapshot.summary_rich(link_color))
            self.vcs_label.setToolTip(
                "{}\nClick '{}' for the branch, commit and more to copy".format(
                    repo.root, repo.kind
                )
            )
        self.vcs_label.show()
        self.__place_vcs_label()

    def resizeEvent(self, event: qt.QResizeEvent) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self.__place_vcs_label()

    def __footer_buttons_width(self) -> int:
        """The width the button row needs by itself, label excluded.

        The buttons and separators have fixed widths, so their minimum widths
        are their widths -- unlike `width()`, which is meaningless before the
        widgets have been shown.
        """
        layout: qt.QHBoxLayout = self.footer_layout
        margins: qt.QMargins = layout.contentsMargins()
        width: int = margins.left() + margins.right()
        count: int = 0
        for index in range(layout.count()):
            item: qt.QLayoutItem | None = layout.itemAt(index)
            widget: qt.QWidget | None = item.widget() if item is not None else None
            if widget is None or widget is self.vcs_label:
                continue
            width += widget.minimumWidth()
            count += 1
        return width + layout.spacing() * max(count - 1, 0)

    def __vcs_label_width(self) -> int:
        """The width the label's text needs, in whichever row it is.

        Measured here because `QLabel.sizeHint()` is not stable across a
        re-parenting (450 px before the move, 416 after, for the same text), so
        deciding from it made the placement flap at the threshold.
        """
        label: qt.QLabel = self.vcs_label
        document: qt.QTextDocument = qt.QTextDocument()
        document.setDefaultFont(label.font())
        document.setDocumentMargin(0)
        if label.textFormat() == qt.Qt.TextFormat.RichText:
            document.setHtml(label.text())
        else:
            document.setPlainText(label.text())
        return int(document.idealWidth()) + 1 + VCS_LABEL_PADDING

    def __vcs_inline_width(self) -> int:
        """The tab width from which the label fits in the button row.

        The buttons, then two gaps (before the trailing spacer and between it
        and the label), then the text.
        """
        return (
            self.__footer_buttons_width()
            + 2 * self.footer_layout.spacing()
            + self.__vcs_label_width()
        )

    def __place_vcs_label(self) -> None:
        """Put the repository label where it fits.

        At the right end of the button row when the tab is wide enough for the
        buttons *and* the whole label, otherwise on the line below them. The
        label's own width asks for nothing (see the size policy), so this
        decision cannot feed back into the tab's minimum width.
        """
        label: qt.QLabel = self.vcs_label
        inline: bool = self.width() >= self.__vcs_inline_width()
        in_buttons: bool = self.footer_layout.indexOf(label) >= 0
        if inline != in_buttons:
            # A layout re-shows a re-parented widget unless it was explicitly
            # hidden, which is exactly the state wanted here (no repository).
            if inline:
                self.vcs_row_layout.removeWidget(label)
                # stretch 1: it, not the spacer before it, takes the spare width
                self.footer_layout.addWidget(label, 1)
            else:
                self.footer_layout.removeWidget(label)
                self.vcs_row_layout.addWidget(label)
        label.setAlignment(
            (
                qt.Qt.AlignmentFlag.AlignRight
                if inline
                else qt.Qt.AlignmentFlag.AlignLeft
            )
            | qt.Qt.AlignmentFlag.AlignVCenter
        )
        self.vcs_row.setVisible(not inline and not label.isHidden())

    def __on_vcs_link(self, link: str) -> None:
        """The tool name in the footer label was clicked: pop up the copy menu.

        It lists what `StatusSnapshot.copy_entries` offers for the repository
        (branch, upstream, commit ids, tags, path), each with a feather glyph,
        and opens downward from the label, since the footer is at the top of
        the tab.
        """
        snapshot = self.__vcs_snapshot
        if link != "vcs:menu" or snapshot is None or snapshot.error is not None:
            return
        if self.__vcs_menu is not None:
            self.__vcs_menu.setParent(None)  # type: ignore[call-overload]
            self.__vcs_menu.deleteLater()
        menu: Menu = Menu(self)
        self.__vcs_menu = menu
        for entry in snapshot.copy_entries():
            if entry is None:
                menu.addSeparator()
                continue
            text, value, what = entry
            # '&' would be taken for a mnemonic marker (a branch may hold one)
            action: qt.QAction = qt.QAction(text.replace("&", "&&"), menu)
            icon_name: str | None = self.__vcs_menu_icon_name(text)
            if icon_name is not None:
                action.setIcon(_feather_icon(icon_name))
            action.triggered.connect(
                lambda checked=False, value=value, what=what: self.__vcs_copy(
                    value, what
                )
            )
            menu.addAction(action)
        origin: qt.QPoint = self.vcs_label.mapToGlobal(
            qt.QPoint(0, self.vcs_label.height())
        )
        menu.popup(origin)

    @staticmethod
    def __vcs_menu_icon_name(text: str) -> str | None:
        """The feather glyph that belongs to a copy-entry label, if any"""
        for prefix, icon_name in _VCS_MENU_ICONS:
            if text.startswith(prefix):
                return icon_name
        return None

    def __vcs_copy(self, value: str, what: str) -> None:
        """Put *value* on the clipboard and say so in the statusbar."""
        clipboard = qt.QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(value)
        self.main_form.display.write_to_statusbar("Copied {}".format(what), 3000)

    def _vcs_decoration(self, item: qt.QStandardItem) -> tuple[str, qt.QColor] | None:
        """(state letter, colour) for the delegate, or None for a clean row.

        Only real files and directories are decorated; the navigation, drive
        and in-progress rows are not versioned things. An ignored entry is
        tinted but carries no letter.
        """
        snapshot = self.__vcs_snapshot
        if snapshot is None or snapshot.error is not None:
            return None
        attributes = getattr(item, "attributes", None)
        if attributes is None or attributes.disk:
            return None
        if attributes.itype not in (
            TreeExplorer.ItemType.FILE,
            TreeExplorer.ItemType.DIRECTORY,
        ):
            return None
        if not isinstance(attributes.path, str):
            return None
        state = snapshot.state_for(attributes.path)
        if state is None:
            return None
        color = qt.QColor(components.vcsstatus.theme_color(settings.get_theme(), state))
        letter: str = (
            "" if state == components.vcsstatus.VcsState.IGNORED else state.letter
        )
        return letter, color

    def __update_tab_title(self) -> None:
        if self.parent() is not None and self.parent().parent() is not None:  # type: ignore[union-attr]
            tab_widget: qt.QWidget = cast(qt.QWidget, self.parent().parent())  # type: ignore[union-attr]
            path: Path = Path(self.current_viewed_directory)  # type: ignore[arg-type]

            base_path: str
            if path.name == "":
                if os.name == "nt" and path.drive:
                    base_path = f"{path.drive}/"
                else:
                    base_path = str(path) if str(path) else "/"
            else:
                base_path = path.name

            tab_widget.set_tab_name(  # type: ignore[attr-defined]
                self,
                f"{constants.SpecialTabNames.FileExplorer.value}: {base_path}",
            )
