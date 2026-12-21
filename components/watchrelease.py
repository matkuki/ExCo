"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.

Release every directory watch under a path while Ex.Co. itself renames or
moves that path.

Windows refuses to rename or move a directory while a handle is open on a
directory *inside* it ("Access is denied", WinError 5). Every watcher holds
such a handle on the directory it watches: the watchdog observers of
'components.pathwatcher.PathWatcher' (one per directory of an open file),
each tree tab's QFileSystemWatcher (the directory it shows) and the VCS
provider's watch on '.git'/'.hg'. So with a file open in 'proj/src/x.py',
renaming 'proj' in the tree explorer failed. (Renaming the watched directory
itself is allowed; only its ancestors are blocked.)

Every watch holder registers itself here and implements:

    release_watches_under(path: str) -> list[str]
        stop watching every directory equal to or below *path*; return them
    restore_watches(directories: list[str]) -> None
        watch them again where they still exist

'release(paths)' / 'restore(token)' bracket an operation that runs
asynchronously (the explorer's paste worker); 'released(path)' brackets a
synchronous one. Programs other than Ex.Co. are still refused while Ex.Co.
watches below the directory they rename; that is how Windows works.
"""

import contextlib
import os
import traceback
import weakref
from typing import Any, Iterator

import functions

_holders: "weakref.WeakSet[Any]" = weakref.WeakSet()

# What 'release' hands back: the released directories per holder.
ReleaseToken = list[tuple[Any, list[str]]]


def register(holder: Any) -> None:
    """Add a watch holder (kept weakly: a destroyed tab drops out)."""
    _holders.add(holder)


def is_under(directory: str, base: str) -> bool:
    """True if *directory* is *base* or lies below it (normalized paths)."""
    key: str = functions.normalize_path(directory)
    base_key: str = functions.normalize_path(base)
    return key == base_key or key.startswith(base_key.rstrip(os.sep) + os.sep)


def release(paths: list[str]) -> ReleaseToken:
    """Stop every registered watch on or below any of *paths*."""
    token: ReleaseToken = []
    for holder in list(_holders):
        released: list[str] = []
        for path in paths:
            try:
                released.extend(holder.release_watches_under(path))
            except Exception:
                traceback.print_exc()
        if released:
            token.append((holder, released))
    return token


def restore(token: ReleaseToken) -> None:
    """Watch again what 'release' stopped, where it still exists."""
    for holder, directories in token:
        try:
            holder.restore_watches(directories)
        except Exception:
            traceback.print_exc()


@contextlib.contextmanager
def released(path: str) -> Iterator[None]:
    """Run the 'with' body with every watch on or below *path* released."""
    token: ReleaseToken = release([path])
    try:
        yield
    finally:
        restore(token)


def release_qt_watcher(watcher: Any, path: str) -> list[str]:
    """'release_watches_under' for a QFileSystemWatcher."""
    directories: list[str] = [d for d in watcher.directories() if is_under(d, path)]
    if directories:
        watcher.removePaths(directories)
    return directories


def restore_qt_watcher(watcher: Any, directories: list[str]) -> None:
    """'restore_watches' for a QFileSystemWatcher."""
    for directory in directories:
        if os.path.isdir(directory) and directory not in watcher.directories():
            watcher.addPath(directory)
