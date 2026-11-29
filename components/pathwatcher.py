"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

import enum
import os
import threading
from typing import Any, Iterable, List, Optional, Set

import components.watchrelease
import functions
import qt
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer


def _is_unix_path_on_windows(raw_path: str) -> bool:
    """
    True for a unix-style path ("/home/user/x.py", e.g. one copied from a
    WSL shell) handed to Ex.Co. running on Windows. Windows file APIs cannot
    reach such a path, so it is not watched.

    The test must be made on the path *as given*, before
    'functions.normalize_path'. On Windows that function maps "/home/x" to
    "c:\\home\\x", so a check on the normalized path never matched. On
    Linux/macOS every absolute path starts with "/", so the old check
    ('os.path.isabs(p) and p.startswith("/")') matched *every* path there,
    'add_file'/'update_file_path' always returned False, and external
    changes to open documents were never detected on those platforms.

    A leading "//" is a UNC path written with forward slashes
    ("//server/share/x"), which Windows can open, so it is not rejected.
    """
    if os.name != "nt":
        return False
    return raw_path.startswith("/") and not raw_path.startswith("//")


class FileEvent(enum.Enum):
    """
    Enumeration of all possible file system events.

    'file_changed' carries '(event, source, destination, mtime)':
    'source' is always the *normalized* path ('functions.normalize_path'),
    which is the key consumers match their tabs against; 'destination' is only
    set for MOVED and is passed on exactly as the OS reported it, because the
    editor adopts it as the tab's new path and name (normalizing it would
    lower-case both on Windows).

    There used to be a 'RENAME' member as well. Nothing ever emitted it (a
    rename is reported as MOVED) and 'Tools.__file_change_handler' raised on
    it, so it was removed.
    """

    MODIFIED = enum.auto()
    CREATED = enum.auto()
    DELETED = enum.auto()
    MOVED = enum.auto()


class PathWatcher(qt.QObject):
    """
    A class to monitor file system changes for specific files using watchdog.
    Files can be dynamically added and removed from monitoring.

    Ownership: one file can be wanted by several tabs at once (an editor, a
    hex view and a Markdown viewer of the same file, or an editor being moved
    to another window). Each 'add_file' takes one reference on the path and
    each 'remove_file' gives one back; the path is watched until the last
    reference is returned. Before this, the paths were a plain set: whoever
    called 'remove_file' first switched the watch off for every other tab
    still showing the file, and those tabs only noticed external changes
    through the 5 s mtime poll in 'Tools'.

    Threading: every method except the watchdog callbacks is called on the
    GUI thread. The observer threads only read 'monitored_files' (under
    '_lock') and emit 'file_changed'.
    """

    # Define a custom signal that matches the callback's signature
    file_changed = qt.pyqtSignal(object, str, object, object)

    ECHO_ENABLED: bool = False  # Class variable to control echo output

    def __init__(self, parent: Optional[qt.QObject] = None) -> None:
        """
        Initialize the PathWatcher.
        """
        super().__init__(parent)
        self.monitored_files: Set[str] = set()  # Set of files being monitored
        # Normalized path -> number of owners that called 'add_file' for it
        # and have not yet called 'remove_file'. The keys are always exactly
        # 'monitored_files'.
        self._owners: dict[str, int] = {}
        self._files_by_directory: dict[
            str, set[str]
        ] = {}  # Directory -> files mapping for O(1) lookups
        self.observers: dict[
            str, Any
        ] = {}  # Dictionary mapping directory paths to observers
        # Directory -> its (st_dev, st_ino) when its observer started (None if
        # it could not be stat'ed). A directory that is deleted and created
        # again is a *new* directory: the old observer stays alive but its
        # handle still points at the deleted one and never reports again.
        # A changed identity is how that is noticed (see rearm_directories).
        self._identities: dict[str, Optional[tuple[int, int]]] = {}
        self._lock: threading.Lock = (
            threading.Lock()
        )  # Thread safety for file list operations
        self._is_stopping: threading.Event = (
            threading.Event()
        )  # Signals that monitoring is stopping
        # Let go of the observers while Ex.Co. renames an ancestor directory
        # (see components/watchrelease.py).
        components.watchrelease.register(self)

    def release_watches_under(self, path: str) -> list[str]:
        """Stop the observers of directories on or below *path*.

        The files stay tracked. 'restore_watches' (or 'rearm_directories')
        starts them again where the directory still exists; a directory that
        was moved away is picked up by 'update_file_path' when the tabs follow.
        """
        with self._lock:
            directories: list[str] = [
                d for d in self.observers if components.watchrelease.is_under(d, path)
            ]
        for directory in directories:
            self._stop_watching_directory(directory)
        return directories

    def restore_watches(self, directories: list[str]) -> None:
        self.rearm_directories(directories)

    def echo(self, *messages: str) -> None:
        """Print a message only if ECHO_ENABLED is True."""
        if self.ECHO_ENABLED:
            print(f"[{self.__class__.__name__}]", *messages)

    def _is_stopping_active(self) -> bool:
        """Check if stopping is in progress."""
        return self._is_stopping.is_set()

    def _set_stopping(self) -> None:
        """Signal that monitoring is stopping."""
        self._is_stopping.set()

    def _reset_stopping(self) -> None:
        """Reset the stopping flag."""
        self._is_stopping.clear()

    def add_file(self, file_path: str) -> bool:
        """
        Take one reference on a file, starting to monitor it if it is new.

        Args:
            file_path: Path to the file to monitor

        Returns:
            True if the caller now holds a reference (the file is monitored,
            either newly or already), so it must call 'remove_file' once when
            it no longer needs the watch; False if the file cannot be watched
            (empty path, unix path on Windows, missing directory, observer
            failure), in which case nothing is held.

            This used to return False for an already monitored file, which
            made the second owner skip its 'remove_file' while the first
            owner's 'remove_file' switched the watch off for both.
        """
        # An untitled editor announces itself with an empty 'save_path'.
        # 'normalize_path("")' is the current working directory, so the CWD
        # was registered as a "file" and an observer started on its parent;
        # Ex.Co. changes the CWD on every file open, so the matching removal
        # usually missed and the observer thread stayed for the session.
        if not file_path:
            return False
        # Checked on the raw path, before normalization and on Windows only;
        # see '_is_unix_path_on_windows' for why.
        if _is_unix_path_on_windows(file_path):
            self.echo(
                f"Skipping WSL/unix path (not accessible via Windows APIs): {file_path}"
            )
            return False

        file_path = functions.normalize_path(file_path)
        directory = os.path.dirname(file_path)

        if not os.path.isdir(directory):
            self.echo(f"Directory {directory} does not exist")
            return False

        # An observer kept from before its directory was deleted and created
        # again would be reused below and never report anything.
        if directory in self.observers:
            self.rearm_directories([directory])

        with self._lock:
            if file_path in self.monitored_files:
                self._owners[file_path] = self._owners.get(file_path, 0) + 1
                self.echo(
                    f"File {file_path} is already being monitored "
                    f"({self._owners[file_path]} owners)"
                )
                return True

            self.monitored_files.add(file_path)
            self._owners[file_path] = 1

            # Track file by directory for O(1) lookups
            if directory not in self._files_by_directory:
                self._files_by_directory[directory] = set()
            self._files_by_directory[directory].add(file_path)

            # If we're not already watching this directory, start watching it
            if directory not in self.observers:
                try:
                    self._start_watching_directory(directory)
                except Exception as ex:
                    self.echo(f"Failed to start watching {directory}: {ex}")
                    self.monitored_files.discard(file_path)
                    self._owners.pop(file_path, None)
                    self._files_by_directory[directory].discard(file_path)
                    if not self._files_by_directory[directory]:
                        del self._files_by_directory[directory]
                    return False

            self.echo(f"Added {file_path} to monitoring list")
            return True

    def remove_file(self, file_path: str, force: bool = False) -> bool:
        """
        Give back one reference on a file; stop monitoring it with the last.

        Args:
            file_path: Path to the file to stop monitoring
            force: Drop the file regardless of how many owners hold it. Used
                when the file itself is gone for good (deleted from the tree
                explorer), not by tabs closing.

        Returns:
            True if a reference was given back (the file may still be
            monitored for its other owners, see 'is_monitored'), False if the
            file was not monitored at all.
        """
        if not file_path:
            return False
        file_path = functions.normalize_path(file_path)

        dir_to_stop = None
        with self._lock:
            if file_path not in self.monitored_files:
                self.echo(f"File {file_path} is not being monitored")
                return False

            remaining: int = 0 if force else self._owners.get(file_path, 1) - 1
            if remaining > 0:
                self._owners[file_path] = remaining
                self.echo(f"Released {file_path} ({remaining} owners left)")
                return True

            directory = os.path.dirname(file_path)
            self.monitored_files.remove(file_path)
            self._owners.pop(file_path, None)

            # Use directory mapping for O(1) lookup
            if directory in self._files_by_directory:
                self._files_by_directory[directory].discard(file_path)
                if not self._files_by_directory[directory]:
                    del self._files_by_directory[directory]

            still_needed = directory in self._files_by_directory and bool(
                self._files_by_directory[directory]
            )

            if not still_needed and directory in self.observers:
                dir_to_stop = directory

        if dir_to_stop:
            self._stop_watching_directory(dir_to_stop)

        self.echo(f"Removed {file_path} from monitoring list")
        return True

    def get_monitored_files(self) -> List[str]:
        """
        Get a copy of the list of monitored files.

        Returns:
            Copy of the monitored files list
        """
        with self._lock:
            return list(self.monitored_files)

    def is_monitored(self, file_path: str) -> bool:
        """True if *file_path* (any spelling) is currently being monitored."""
        if not file_path:
            return False
        normalized: str = functions.normalize_path(file_path)
        with self._lock:
            return normalized in self.monitored_files

    def owner_count(self, file_path: str) -> int:
        """How many owners hold a reference on *file_path* (0: not monitored)."""
        if not file_path:
            return 0
        normalized: str = functions.normalize_path(file_path)
        with self._lock:
            return self._owners.get(normalized, 0)

    # 'clear_all_files' was removed: nothing called it, and 'stop_monitoring'
    # is what the main window uses on shutdown.

    @staticmethod
    def _directory_identity(directory: str) -> Optional[tuple[int, int]]:
        """'(st_dev, st_ino)' of *directory*, or None if it cannot be stat'ed."""
        try:
            info: os.stat_result = os.stat(directory)
        except OSError:
            return None
        return (info.st_dev, info.st_ino)

    def directory_snapshot(
        self,
    ) -> list[tuple[str, bool, Optional[tuple[int, int]]]]:
        """'(directory, has observer, identity at start)' per tracked directory.

        Taken on the GUI thread and checked on a worker thread by
        'directories_needing_rearm' (the mtime poll in 'Tools').
        """
        with self._lock:
            return [
                (
                    directory,
                    directory in self.observers,
                    self._identities.get(directory),
                )
                for directory in self._files_by_directory
            ]

    @classmethod
    def directories_needing_rearm(
        cls, snapshot: list[tuple[str, bool, Optional[tuple[int, int]]]]
    ) -> list[str]:
        """The directories of *snapshot* whose observer must be stopped or started.

        Stats each directory, so it runs on a worker thread. An observed
        directory needs it when it is gone or is no longer the directory the
        observer was started on; an unobserved (vanished) one when it exists
        again.
        """
        needed: list[str] = []
        for directory, has_observer, recorded in snapshot:
            current: Optional[tuple[int, int]] = cls._directory_identity(directory)
            if has_observer:
                if current is None or (recorded is not None and current != recorded):
                    needed.append(directory)
            elif current is not None:
                needed.append(directory)
        return needed

    def rearm_directories(self, directories: Iterable[str]) -> list[str]:
        """Bring the observers of *directories* in line with the disk.

        - An observer whose directory is gone is stopped; the files stay
          tracked (their tabs are still open).
        - An observer whose directory was deleted and created again (another
          identity) is replaced by a new one.
        - A tracked directory without an observer that exists again gets one.

        Called on the GUI thread: from 'add_file', from the mtime poll and
        when a watched file is reported deleted. Returns the directories that
        got a new observer.
        """
        restarted: list[str] = []
        for directory in directories:
            with self._lock:
                has_observer: bool = directory in self.observers
                recorded: Optional[tuple[int, int]] = self._identities.get(directory)
                tracked: bool = bool(self._files_by_directory.get(directory))
            current: Optional[tuple[int, int]] = self._directory_identity(directory)
            if has_observer:
                if current is not None and (recorded is None or current == recorded):
                    continue  # the observer still watches this directory
                self._stop_watching_directory(directory)
                self.echo(f"Observer of {directory} stopped (directory gone/replaced)")
            if tracked and current is not None:
                try:
                    self._start_watching_directory(directory)
                    restarted.append(directory)
                    self.echo(f"Observer of {directory} re-armed")
                except Exception as ex:
                    self.echo(f"Failed to re-arm {directory}: {ex}")
        return restarted

    def _start_watching_directory(self, directory: str) -> None:
        """Start watching a directory with a new observer."""
        self._reset_stopping()
        directory = functions.normalize_path(directory)
        handler: FileChangeHandler = FileChangeHandler(self)
        observer = Observer()

        # Track that we are about to start it
        self.observers[directory] = observer

        try:
            observer.schedule(handler, directory, recursive=False)
            observer.start()
            self._identities[directory] = self._directory_identity(directory)
            self.echo(f"Started watching directory: {directory}")
        except Exception as e:
            self.echo(f"Failed to start watching {directory}: {e}")
            # Clean up if failed
            try:
                observer.stop()
                observer.join()
            except Exception:
                pass
            del self.observers[directory]
            raise

    def _stop_watching_directory(self, directory: str) -> None:
        """Stop watching a directory and clean up the observer."""
        observer = self.observers.pop(directory, None)
        self._identities.pop(directory, None)
        if observer:
            try:
                observer.stop()
                observer.join()
                self.echo(f"Stopped watching directory: {directory}")
            except Exception as e:
                self.echo(f"Error while stopping observer for {directory}: {e}")

    def _handle_file_event(
        self,
        event_type: FileEvent,
        source_path: str,
        destination_path: Optional[str],
        modification_time: Optional[float],
    ) -> None:
        """
        Handle a file system event for one of our monitored files.

        Args:
            event_type: Type of event (FileEvent enum value)
            source_path: Source path of the file
            destination_path: Destination path (only for MOVED events)
        """
        if destination_path:
            self.echo(f"File {event_type.name}: {source_path} -> {destination_path}")
        else:
            self.echo(f"File {event_type.name}: {source_path}")

        # Call the callback if provided. Emission originates on the watchdog
        # observer thread, so consumers must receive it on the GUI thread.
        self.file_changed.emit(
            event_type, source_path, destination_path, modification_time
        )

    def stop_monitoring(self) -> None:
        """Stop all monitoring and clean up resources."""
        self._set_stopping()  # Signal to callbacks first
        dirs_to_stop = []
        with self._lock:
            for directory in list(self.observers.keys()):
                dirs_to_stop.append(directory)

        for directory in dirs_to_stop:
            self._stop_watching_directory(directory)
        self.echo("Stopped all monitoring")

    def update_file_path(self, old_path: str, new_path: str) -> bool:
        """
        Update a monitored file path (useful for external move operations).

        Args:
            old_path: Current path being monitored
            new_path: New path to monitor instead

        Every owner of the old path becomes an owner of the new one (the
        tabs that followed the file keep exactly one reference each). If the
        new path is already monitored -- another tab has the destination open
        -- the two owner counts are merged; this used to return False and
        leave the old path monitored forever while the tab had moved on.

        The new directory's observer is started *before* anything is
        changed. If it cannot be started the old path stays monitored and
        False is returned; the old code had already removed the old path and
        stopped its observer by then, so a failure left the file unwatched.

        Args:
            old_path: Current path being monitored
            new_path: New path to monitor instead

        Returns:
            True if update was successful, False otherwise
        """
        # Checked on the raw path, before normalization and on Windows only;
        # see '_is_unix_path_on_windows' for why.
        if _is_unix_path_on_windows(new_path):
            self.echo(
                f"Skipping WSL/unix path (not accessible via Windows APIs): {new_path}"
            )
            return False

        old_path = functions.normalize_path(old_path)
        new_path = functions.normalize_path(new_path)
        new_directory = os.path.dirname(new_path)

        if not os.path.isdir(new_directory):
            self.echo(f"Directory {new_directory} does not exist")
            return False

        with self._lock:
            if old_path not in self.monitored_files:
                self.echo(f"File {old_path} is not being monitored")
                return False
            if old_path == new_path:
                # A case-only rename on Windows normalizes to the same key:
                # the watch already covers it.
                return True
            dir_to_start: Optional[str] = (
                new_directory if new_directory not in self.observers else None
            )

        # Start the new observer first, outside the lock (starting a watchdog
        # observer can take a moment and the handler threads need the lock).
        if dir_to_start is not None:
            try:
                self._start_watching_directory(dir_to_start)
            except Exception as ex:
                self.echo(f"Failed to start watching {dir_to_start}: {ex}")
                return False

        with self._lock:
            moved_owners: int = self._owners.pop(old_path, 1)
            self.monitored_files.discard(old_path)
            old_directory: str = os.path.dirname(old_path)
            if old_directory in self._files_by_directory:
                self._files_by_directory[old_directory].discard(old_path)
                if not self._files_by_directory[old_directory]:
                    del self._files_by_directory[old_directory]

            self.monitored_files.add(new_path)
            self._owners[new_path] = self._owners.get(new_path, 0) + moved_owners
            self._files_by_directory.setdefault(new_directory, set()).add(new_path)

            # Stop watching the old directory if nothing else lives there
            dir_to_stop: Optional[str] = None
            if (
                old_directory not in self._files_by_directory
                and old_directory in self.observers
            ):
                dir_to_stop = old_directory

        if dir_to_stop is not None:
            self._stop_watching_directory(dir_to_stop)

        self.echo(f"Updated file path: {old_path} -> {new_path}")
        return True


class FileChangeHandler(FileSystemEventHandler):
    """Event handler for watchdog that filters events to only monitored files."""

    def __init__(self, path_watcher: PathWatcher) -> None:
        self.path_watcher: PathWatcher = path_watcher
        super().__init__()

    def echo(self, *messages: str) -> None:
        """Print a message only if ECHO_ENABLED is True."""
        if PathWatcher.ECHO_ENABLED:
            print(f"[{self.__class__.__name__}]", *messages)

    def __handle_change(
        self,
        event_type: FileEvent,
        source_path: str,
        destination_path: Optional[str] = None,
    ) -> None:
        """
        Handle a file system event for a monitored file.
        Called from the watchdog observer thread.
        """
        if self.path_watcher._is_stopping_active():
            return

        source_path = functions.normalize_path(source_path)

        normalized_destination: Optional[str] = None
        if destination_path is not None:
            normalized_destination = functions.normalize_path(destination_path)

        with self.path_watcher._lock:
            # Early return if not monitored to avoid expensive syscalls
            source_monitored = source_path in self.path_watcher.monitored_files
            destination_monitored = (
                normalized_destination is not None
                and normalized_destination in self.path_watcher.monitored_files
            )
            if not source_monitored and not destination_monitored:
                self.echo(f"Ignored unmonitored file: {source_path}")
                return

        if event_type == FileEvent.MOVED:
            if (
                destination_monitored
                and not source_monitored
                and normalized_destination is not None
            ):
                # A watched file replaced by an atomic-write tool (write to a
                # temp file, then os.replace/rename over the original) is
                # reported as MOVED with an unmonitored source and a monitored
                # destination. The destination still holds our file, so surface
                # it as a modification of that watched path.
                replace_mtime: Optional[float] = None
                try:
                    replace_mtime = os.path.getmtime(normalized_destination)
                except (FileNotFoundError, PermissionError):
                    pass
                self.path_watcher._handle_file_event(
                    FileEvent.MODIFIED, normalized_destination, None, replace_mtime
                )
                self.echo(f"File replaced via rename: {normalized_destination}")
                return
            if source_monitored and normalized_destination is not None:
                # The watched file itself was moved elsewhere. Relay the move so
                # the editor tab can follow the file to its new location. The
                # destination goes out as reported (not normalized): the tab
                # adopts it as its path and name, see 'FileEvent'.
                move_mtime: Optional[float] = None
                try:
                    move_mtime = os.path.getmtime(normalized_destination)
                except (FileNotFoundError, PermissionError):
                    pass
                self.path_watcher._handle_file_event(
                    FileEvent.MOVED, source_path, destination_path, move_mtime
                )
                self.echo(f"File moved: {source_path} -> {destination_path}")
                return
            return

        if event_type == FileEvent.DELETED:
            # DO NOT remove file from monitored_files here.
            #
            # Many external tools (formatters, editors, linters) use atomic-write:
            #   1. write content to a temp file
            #   2. rename/move temp over original
            # This generates a DELETED event (step 2 removes the original inode)
            # followed almost immediately by a CREATED event (new file at same path).
            #
            # Previously we discarded the path from monitored_files on DELETED,
            # which caused the subsequent CREATED event to be ignored (the file
            # wasn't in the monitored set anymore). Result: the editor never
            # reloaded and the tab got marked with "*" incorrectly.
            #
            # By keeping the path in monitored_files, the CREATED event flows
            # through normally and the editor reloads from the new file content.
            # The file entry is properly cleaned up when the editor tab closes
            # (via PathWatcher.remove_file called from editor_deleted signal).
            #
            # Downside: if a file is truly deleted and never re-created, the
            # monitored_files entry is stale until the editor closes. This is
            # an acceptable resource cost (one string per open file) that avoids
            # the far worse UX of silent stale content after atomic writes.
            self.path_watcher._handle_file_event(
                FileEvent.DELETED, source_path, None, None
            )
            self.echo(f"File deleted: {source_path}")
            return

        mtime: Optional[float] = None
        try:
            mtime = os.path.getmtime(source_path)
        except (FileNotFoundError, PermissionError) as e:
            self.echo(f"Could not access mtime for {source_path}: {e}")
            if not os.path.exists(source_path):
                self.path_watcher._handle_file_event(
                    FileEvent.DELETED, source_path, None, None
                )
                return

        self.path_watcher._handle_file_event(
            event_type, source_path, destination_path, mtime
        )
        self.echo(
            f"Handled change event: {event_type.name} on {source_path} with mtime {mtime}"
        )

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            src_path = (
                event.src_path.decode("utf-8")
                if isinstance(event.src_path, bytes)
                else event.src_path
            )
            self.__handle_change(FileEvent.MODIFIED, src_path, None)

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            src_path = (
                event.src_path.decode("utf-8")
                if isinstance(event.src_path, bytes)
                else event.src_path
            )
            self.__handle_change(FileEvent.CREATED, src_path, None)

    def on_deleted(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            src_path = (
                event.src_path.decode("utf-8")
                if isinstance(event.src_path, bytes)
                else event.src_path
            )
            self.__handle_change(FileEvent.DELETED, src_path, None)

    def on_moved(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            src_path = (
                event.src_path.decode("utf-8")
                if isinstance(event.src_path, bytes)
                else event.src_path
            )
            dest_path = (
                event.dest_path.decode("utf-8")
                if isinstance(event.dest_path, bytes)
                else event.dest_path
            )
            self.__handle_change(FileEvent.MOVED, src_path, dest_path)
