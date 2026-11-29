"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.

Code-formatting and analysis tools.

Wraps formatters (black, autopep8, clang-format, zig, nim) and
linters (ruff, pyflakes). Also manages the file-system path watcher.
Namespace class attached to the MainWindow instance.
"""

import os
import sys
import threading
import traceback
from typing import Any, Iterator, Optional

import qt
import constants
import data
import functions
import settings
from components.pathwatcher import FileEvent, PathWatcher


class _MtimePollRelay(qt.QObject):
    """Carries the result of an mtime poll from its worker thread to the GUI.

    'Tools' is a plain Python object, so it cannot own a signal itself. The
    relay is created on the GUI thread and connected with a queued
    connection, so 'polled' always reaches 'Tools._on_poll_result' there.
    """

    # list[str]: the save paths whose disk mtime differs from the tab's
    polled = qt.pyqtSignal(object)


class Tools:
    """
    Helper functions for everything
    """

    # How long after a DELETED event a file must still be missing to count as
    # deleted (an atomic re-write re-creates it within milliseconds).
    DELETE_CHECK_MS: int = 1500

    # Class variables
    _parent: Any
    path_watcher: PathWatcher

    def __init__(self, parent: Any) -> None:
        """
        Initialization of the Tools object instance
        """
        # Get the reference to the MainWindow parent object instance
        self._parent = parent

        # Debounce timers, the reload re-entrancy guard and the poll relay
        self._init_change_tracking()

        # Initialize the file-system watcher
        self.path_watcher = PathWatcher()
        self.path_watcher.file_changed.connect(  # type: ignore[call-arg]
            self.__file_change_handler,
            qt.Qt.ConnectionType.QueuedConnection,
        )
        signal_dispatcher: Any = data.signal_dispatcher
        signal_dispatcher.editor_initialized.connect(self.pathwatcher_add)
        signal_dispatcher.editor_file_saved_as.connect(self.pathwatcher_add)
        signal_dispatcher.editor_deleted.connect(self.pathwatcher_remove)
        # P2-2 fix (Autor: OpenCode / Big Pickle): an in-app save emits an
        # explicit notification. Other tabs editing the same file reload from
        # that signal instead of waiting for watchdog rename/MOVE synthesis.
        signal_dispatcher.editor_file_saved.connect(self.__on_editor_saved)

        # Periodic mtime re-check as a safety net for file-system events the
        # watcher missed (it only watches the open file's parent directory).
        self._mtime_poll_timer = qt.QTimer(self._parent)
        self._mtime_poll_timer.setInterval(settings.get("file-watch-mtime-poll-ms"))
        self._mtime_poll_timer.timeout.connect(self._poll_editor_mtimes)
        self._mtime_poll_timer.start()

    def _init_change_tracking(self) -> None:
        """Create the state the reload/poll machinery needs.

        A separate method so the headless tests, which build 'Tools' with
        '__new__' (no main window), get exactly the same state.
        """
        # Debounce timers: normalized path → single-shot QTimer
        self._reload_timers: dict[str, qt.QTimer] = {}
        # 'id()' of every tab currently inside '_reload_tab'. A reload of an
        # editor with unsaved changes asks "Reload anyway?" in a modal dialog,
        # whose nested event loop keeps the poll timer and the watcher
        # running; without this guard each poll tick (and each watcher event)
        # opened another identical dialog on top of the first.
        self._reloading_tabs: set[int] = set()
        # The mtime poll runs its stat() calls on a worker thread (an
        # unreachable network path blocks for the OS timeout, which used to
        # freeze the GUI once per tab every poll). Only one poll at a time.
        self._poll_in_flight: bool = False
        self._poll_relay: _MtimePollRelay = _MtimePollRelay()
        # Pending "was it really deleted?" checks: normalized path -> timer.
        self._delete_checks: dict[str, qt.QTimer] = {}
        self._poll_relay.polled.connect(  # type: ignore[call-arg]
            self._on_poll_result,
            qt.Qt.ConnectionType.QueuedConnection,
        )

    def _iter_tabs(self) -> Iterator[Any]:
        """Yield every tab widget across all tab widgets in the main window."""
        for tab_widget in self._parent.get_all_windows():
            for i in range(tab_widget.count()):
                yield tab_widget.widget(i)

    def _iter_tab_entries(self) -> Iterator[tuple[Any, Any]]:
        """Yield '(tab_widget, tab)' for every tab of every tab widget."""
        for tab_widget in self._parent.get_all_windows():
            for i in range(tab_widget.count()):
                yield tab_widget, tab_widget.widget(i)

    @staticmethod
    def _retarget_tab(tab_widget: Any, tab: Any, new_path: str) -> None:
        """Point *tab* at *new_path*: its 'save_path', name and tab text.

        The tab text is set through the tab widget that holds the tab. The
        MOVED handler used to call 'tab.parent().setTabText': a page of a
        QTabWidget is parented to the widget's internal QStackedWidget, which
        has no 'setTabText', so the visible tab name never changed. A modified
        document keeps its '*name*' marker.
        """
        tab.save_path = new_path
        tab.name = os.path.basename(new_path)
        index_of: Any = getattr(tab_widget, "indexOf", None)
        set_text: Any = getattr(tab_widget, "setTabText", None)
        if index_of is None or set_text is None:
            return
        index: int = index_of(tab)
        if index == -1:
            return
        tab_text: Any = getattr(tab_widget, "tabText", None)
        old_text: str = tab_text(index) if tab_text is not None else ""
        set_text(index, f"*{tab.name}*" if "*" in old_text else tab.name)

    def relocate_open_paths(self, old_path: str, new_path: str) -> int:
        """Ex.Co. moved *old_path* to *new_path*: make the open tabs follow.

        *old_path* may be a file (every tab showing it) or a directory (every
        tab showing a file anywhere under it). Each such tab gets its new path,
        name and tab text, and the watch moves with it. Returns how many tabs
        were moved.

        Needed because the watcher cannot see these moves: it watches each
        file's directory non-recursively, so a file moved into another
        directory (the tree explorer's cut/paste) is reported as DELETED only
        -- deliberately ignored, see __file_change_handler -- and renaming a
        directory reports nothing for the files inside. The tab then kept the
        old path, and saving it silently re-created the file there.
        """
        if not old_path or not new_path:
            return 0
        old_key: str = functions.normalize_path(old_path)
        old_prefix: str = old_key.rstrip(os.sep) + os.sep
        followed: set[str] = set()
        moved: int = 0
        for tab_widget, tab in list(self._iter_tab_entries()):
            try:
                tab_key: Optional[str] = self._tab_path(tab)
                if tab_key is None:
                    continue
                if tab_key == old_key:
                    target: str = new_path
                elif tab_key.startswith(old_prefix):
                    # 'relpath' matches the prefix case-insensitively on
                    # Windows but keeps the file's own spelling for the rest.
                    target = os.path.join(
                        new_path, os.path.relpath(tab.save_path, old_path)
                    )
                else:
                    continue
                target = functions.unixify_path_keep_symlink(target)
                if tab_key not in followed:
                    followed.add(tab_key)
                    self.path_watcher.update_file_path(tab.save_path, target)
                self._retarget_tab(tab_widget, tab, target)
                moved += 1
            except (OSError, TypeError, ValueError, AttributeError):
                traceback.print_exc()
        return moved

    def _tab_path(self, tab: Any) -> Optional[str]:
        """Return the normalized save path of a tab, or None if it has none."""
        save_path = getattr(tab, "save_path", None)
        if not save_path:
            return None
        return functions.normalize_path(save_path)

    def _reload_tab(self, tab: Any) -> None:
        """Reload a tab from its file on disk by whatever API it exposes.

        Not re-entrant per tab: while a tab's reload is still running (it is
        showing its "Reload anyway?" dialog) a second request for the same
        tab is dropped. When the dialog closes the tab records the mtime of
        the text it actually has (see 'CustomEditor.reload_file'), so a
        change made in the meantime is still found by the next poll.
        """
        key: int = id(tab)
        if key in self._reloading_tabs:
            return
        self._reloading_tabs.add(key)
        try:
            if hasattr(tab, "reload_file"):
                tab.reload_file()
            elif hasattr(tab, "reload_from_disk"):
                tab.reload_from_disk()
        finally:
            self._reloading_tabs.discard(key)

    @staticmethod
    def _change_already_known(tab: Any) -> bool:
        """True if a watcher event cannot mean anything new for *tab*.

        That is the case for an editor with unsaved changes whose file still
        has exactly the mtime the editor recorded when it last loaded or
        saved it: the event was the echo of Ex.Co.'s own atomic save (it
        arrives up to the 200 ms debounce later, when the user may already
        be typing again) or a change that does not touch the content
        (attributes, ACLs, last-access time -- watchdog subscribes to all of
        them on Windows). Reloading would only ask "Reload anyway?" for
        nothing, and a "Yes" would drop the keystrokes typed since the save.

        A tab *without* unsaved changes is skipped only when the size is
        unchanged too ('modification_size', recorded by the editor next to the
        mtime). Its reload would merely re-read and compare the whole file on
        the GUI thread after every save; the size keeps a file system with a
        coarse mtime (FAT: 2 s) from hiding a real change. A tab that records
        no size (hex view, Markdown viewer) is reloaded as before.
        """
        recorded: Any = getattr(tab, "modification_time", None)
        if recorded is None:
            return False
        try:
            info: os.stat_result = os.stat(tab.save_path)
        except (OSError, TypeError, ValueError):
            return False
        if info.st_mtime != recorded:
            return False
        if getattr(tab, "save_status", None) == constants.FileStatus.MODIFIED:
            return True
        recorded_size: Any = getattr(tab, "modification_size", None)
        return recorded_size is not None and info.st_size == recorded_size

    def _schedule_reload(self, path: str) -> None:
        normalized = functions.normalize_path(path)
        timer = self._reload_timers.get(normalized)
        if timer is not None:
            timer.stop()
        else:
            timer = qt.QTimer(self._parent)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda p=normalized: self._do_reload(p))
            self._reload_timers[normalized] = timer
        timer.start(200)

    def _do_reload(self, normalized_path: str) -> None:
        # The debounce timer is a child of the main window and 'single shot':
        # once it has fired nothing deletes it, so one QTimer leaked per
        # reload burst. Schedule its deletion (safe from its own timeout).
        fired_timer = self._reload_timers.pop(normalized_path, None)
        if isinstance(fired_timer, qt.QTimer) and not qt.sip.isdeleted(fired_timer):
            fired_timer.deleteLater()
        # Snapshot the tabs: a reload can open a modal dialog, and the user
        # can close or move tabs from inside its event loop.
        for tab in list(self._iter_tabs()):
            try:
                if self._tab_path(tab) != normalized_path:
                    continue
                if self._change_already_known(tab):
                    continue
                self._reload_tab(tab)
            except (OSError, TypeError, ValueError, AttributeError) as error:
                # P2-4 fix (Autor: OpenCode / Big Pickle): watcher-triggered
                # reload failures are logged rather than discarded.
                traceback.print_exc()
                print(
                    f"ExCo: watcher reload failed for '{normalized_path}': {error}",
                    file=sys.stderr,
                )

    def _poll_editor_mtimes(self) -> None:
        """Periodically fall back on mtime comparison for missed events.

        The tabs are read here, on the GUI thread; the stat() calls run on a
        worker thread and the stale paths come back through '_poll_relay'
        ('_on_poll_result'). A tick that finds the previous poll still
        running (a slow network share) is skipped.
        """
        if self._poll_in_flight:
            return
        snapshot: list[tuple[str, float]] = []
        for tab in self._iter_tabs():
            save_path: Optional[str] = getattr(tab, "save_path", None)
            modification_time: Any = getattr(tab, "modification_time", None)
            if not save_path or modification_time is None:
                continue
            snapshot.append((save_path, modification_time))
        if not snapshot:
            return
        directories: list[Any] = self.path_watcher.directory_snapshot()
        self._poll_in_flight = True
        worker = threading.Thread(
            target=self._poll_worker,
            args=(snapshot, directories),
            name="ExCo mtime poll",
            daemon=True,
        )
        try:
            worker.start()
        except RuntimeError:
            # Cannot start a thread (interpreter shutting down): try again
            # on the next tick rather than staying "in flight" forever.
            self._poll_in_flight = False

    @staticmethod
    def _find_stale_paths(snapshot: list[tuple[str, float]]) -> list[str]:
        """The paths of *snapshot* whose disk mtime differs from the recorded one.

        Any difference counts, not only a newer mtime: a file replaced by an
        older copy (restored from a backup, 'cp -p', unpacked from an archive)
        has an older mtime and used to be ignored. Unreadable paths (deleted,
        unreachable) are skipped.
        """
        stale: list[str] = []
        for save_path, recorded in snapshot:
            try:
                if os.path.getmtime(save_path) != recorded:
                    stale.append(save_path)
            except (OSError, ValueError):
                continue
        return stale

    def _poll_worker(
        self, snapshot: list[tuple[str, float]], directories: list[Any] | None = None
    ) -> None:
        """Worker thread: stat the snapshot and hand the result to the GUI.

        Also checks the watcher's directories: an observer whose directory
        was deleted (or deleted and created again) has to be re-armed, see
        'PathWatcher.rearm_directories'.
        """
        stale: list[str] = []
        rearm: list[str] = []
        try:
            stale = self._find_stale_paths(snapshot)
            if directories:
                rearm = PathWatcher.directories_needing_rearm(directories)
        finally:
            try:
                self._poll_relay.polled.emit((stale, rearm))
            except RuntimeError:
                pass  # the relay is gone: the application is shutting down

    def _on_poll_result(self, result: object) -> None:
        """GUI thread: re-arm dead observers, schedule reloads for stale paths."""
        self._poll_in_flight = False
        stale: Any = result
        rearm: Any = []
        if isinstance(result, tuple):
            stale, rearm = result
        if rearm:
            self.path_watcher.rearm_directories(rearm)
        for save_path in stale if isinstance(stale, list) else []:
            self._schedule_reload(save_path)

    def _schedule_delete_check(self, path: str) -> None:
        """Check *path* again in DELETE_CHECK_MS: is it really gone?

        A DELETED event alone means nothing: atomic-write tools (formatters,
        editors, Ex.Co. itself) delete or replace the file and create it
        again milliseconds later. Only a file still missing after the delay
        is treated as deleted.
        """
        normalized: str = functions.normalize_path(path)
        timer: qt.QTimer | None = self._delete_checks.get(normalized)
        if timer is None:
            timer = qt.QTimer(self._parent)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda p=normalized: self._run_delete_check(p))
            self._delete_checks[normalized] = timer
        timer.start(self.DELETE_CHECK_MS)

    def _run_delete_check(self, normalized_path: str) -> None:
        timer: qt.QTimer | None = self._delete_checks.pop(normalized_path, None)
        if isinstance(timer, qt.QTimer) and not qt.sip.isdeleted(timer):
            timer.deleteLater()
        # The directory may be the thing that went away (or came back as a
        # new directory): bring its observer in line first.
        self.path_watcher.rearm_directories([os.path.dirname(normalized_path)])
        self.flag_deleted_paths([normalized_path])

    def flag_deleted_paths(self, paths: list[str]) -> int:
        """Mark the open tabs of files that no longer exist; return how many.

        An editor tab keeps its text, gets the '*' modified marker (so closing
        it asks before the text is lost) and can be saved to write the file
        back; one warning lists the files. Paths that exist again are
        skipped. Used for the watcher's DELETED events and by the tree
        explorer for the files it deleted itself.

        Before this, a deleted file left no trace at all: saving the tab
        silently re-created it, because the atomic writer creates a temp file
        next to it and renames it into place.
        """
        flagged: int = 0
        gone: list[str] = []
        keys: set[str] = set()
        for path in paths:
            if not path or os.path.exists(path):
                continue
            keys.add(functions.normalize_path(path))
        if not keys:
            return 0
        for tab_widget, tab in list(self._iter_tab_entries()):
            try:
                tab_key: Optional[str] = self._tab_path(tab)
                if tab_key is None or tab_key not in keys:
                    continue
                if tab.save_path not in gone:
                    gone.append(tab.save_path)
                mark: Any = getattr(tab_widget, "_signal_text_changed", None)
                if (
                    mark is not None
                    and getattr(tab, "savable", None) == constants.CanSave.YES
                ):
                    mark(tab)
                flagged += 1
            except (OSError, TypeError, ValueError, AttributeError):
                traceback.print_exc()
        if gone:
            display: Any = getattr(self._parent, "display", None)
            message: str = (
                "Deleted on disk (the open tab keeps its text; save it to "
                "write the file back):\n    " + "\n    ".join(gone)
            )
            if display is not None:
                display.repl_display_message(
                    message, message_type=constants.MessageType.WARNING
                )
                display.write_to_statusbar("An open file was deleted on disk!", 5000)
            else:
                print(f"ExCo: {message}", file=sys.stderr)
        return flagged

    def __on_editor_saved(self, path: str) -> None:
        """Reload stale tabs for a file saved by Ex.Co. in this process.

        P2-2 fix (Autor: OpenCode / Big Pickle): the saving tab has already
        recorded the new mtime, so only other tabs with an older mtime need a
        reload. This makes the handoff independent of watchdog event ordering.
        """
        normalized: str = functions.normalize_path(path)
        try:
            disk_mtime: float = os.path.getmtime(path)
        except OSError:
            return
        # Snapshot: a reload may open a modal dialog (see _do_reload).
        for tab in list(self._iter_tabs()):
            try:
                if self._tab_path(tab) != normalized:
                    continue
                tab_mtime: Any = getattr(tab, "modification_time", None)
                if tab_mtime is not None and tab_mtime >= disk_mtime:
                    continue
                self._reload_tab(tab)
            except (OSError, TypeError, ValueError, AttributeError) as error:
                # P2-4 fix (Autor: OpenCode / Big Pickle): a broken tab must not
                # silently swallow a failed explicit reload.
                traceback.print_exc()
                print(
                    f"ExCo: explicit reload failed for '{path}': {error}",
                    file=sys.stderr,
                )

    def __file_change_handler(
        self,
        event_type: FileEvent,
        source: str,
        destination: Optional[str],
        modification_time: Optional[float],
    ) -> None:
        """Handle all file events with consistent signature."""

        match event_type:
            case FileEvent.CREATED:
                self._schedule_reload(source)

            case FileEvent.MODIFIED:
                self._schedule_reload(source)

            case FileEvent.DELETED:
                # Not acted on directly: atomic-write tools (formatters,
                # editors, Ex.Co. itself) delete or replace the file and
                # create it again milliseconds later, and the CREATED event
                # that follows reloads it. Marking the tab modified right here
                # used to put a false '*' on it and made the following reload
                # ask "Reload anyway?" for nothing.
                #
                # So the file stays watched (pathwatcher.py: __handle_change)
                # and is checked again after DELETE_CHECK_MS. Only a file that
                # is still gone then is flagged (flag_deleted_paths). The old
                # claim here, that a true deletion surfaces when the user
                # saves, was wrong: saving silently re-created the file.
                self._schedule_delete_check(source)

            case FileEvent.MOVED:
                source_norm = functions.normalize_path(source)
                destination_norm = (
                    functions.normalize_path(destination) if destination else None
                )
                followed = False
                # Snapshot: a reload may open a modal dialog (see _do_reload).
                for tab_widget, tab in list(self._iter_tab_entries()):
                    try:
                        tab_save = self._tab_path(tab)
                        if tab_save is None:
                            continue
                        if (
                            destination is not None
                            and destination_norm is not None
                            and tab_save == source_norm
                            and destination_norm != source_norm
                        ):
                            # The open file itself was moved; follow it so the
                            # tab keeps editing the relocated file.
                            if not followed:
                                self.path_watcher.update_file_path(
                                    source_norm, destination_norm
                                )
                                followed = True
                            self._retarget_tab(
                                tab_widget, tab, functions.unixify_path(destination)
                            )
                            self._reload_tab(tab)
                        elif tab_save == source_norm or tab_save == destination_norm:
                            # Another file was moved onto one of our open files.
                            self._reload_tab(tab)
                    except (OSError, TypeError, ValueError, AttributeError) as error:
                        # P2-4 fix (Autor: OpenCode / Big Pickle): a failed MOVE
                        # handoff is visible in the output log.
                        traceback.print_exc()
                        print(
                            f"ExCo: MOVE reload failed for '{source}': {error}",
                            file=sys.stderr,
                        )

            case _:
                # Raising here, inside a queued slot, achieved nothing but a
                # traceback; report the unexpected event and carry on.
                print(
                    f"ExCo: ignoring unknown file event {event_type!r} for '{source}'",
                    file=sys.stderr,
                )

    def pathwatcher_add(self, path: str) -> bool:
        """Take one watch reference on *path* (see 'PathWatcher.add_file').

        True means the caller holds a reference and must give it back with
        'pathwatcher_remove'. An empty path (an untitled editor) is ignored.
        """
        if not path:
            return False
        return self.path_watcher.add_file(path)

    def pathwatcher_remove(self, path: str, force: bool = False) -> bool:
        """Give back one watch reference on *path*; *force* drops all of them.

        The pending reload for the path is cancelled only once nobody watches
        it any more: another tab still showing the file still wants it.
        """
        if not path:
            return False
        released: bool = self.path_watcher.remove_file(path, force=force)
        if not self.path_watcher.is_monitored(path):
            normalized: str = functions.normalize_path(path)
            for pending in (self._reload_timers, self._delete_checks):
                timer = pending.pop(normalized, None)
                if isinstance(timer, qt.QTimer) and not qt.sip.isdeleted(timer):
                    timer.stop()
                    # The timer is a child of the main window; deleting it
                    # here keeps one QTimer from leaking per closed tab.
                    timer.deleteLater()
        return released

    def pretty_print_text(self, _type: constants.FormatterType, **kwargs: Any) -> None:
        import components.codequality

        tab = self._parent.get_tab_by_indication()

        if not hasattr(tab, "text"):
            self._parent.display.repl_display_error(
                f"Indicated tab is not an editor! ('{tab.__class__.__name__}')"
            )
            return

        if _type == constants.FormatterType.JSON:
            prettyfied_string = components.codequality.pretty_print_json(
                tab.text(), **kwargs
            )
        elif _type == constants.FormatterType.XML:
            prettyfied_string = components.codequality.pretty_print_xml(
                tab.text(), **kwargs
            )
        elif _type == constants.FormatterType.HTML_Python_Standard_Library:
            prettyfied_string = components.codequality.pretty_print_html_python_stdlib(
                tab.text()
            )
        elif _type == constants.FormatterType.HTML_BeautifulSoup:
            prettyfied_string = (
                components.codequality.custom_format_html_document_beautifulsoup(
                    tab.text(), **kwargs
                )
            )
        else:
            self._parent.display.repl_display_error(
                f"Unknown pretty_print type: '{_type}'"
            )
            return

        tab.set_all_text(prettyfied_string)

    def format_python_all_text(self, library: str) -> None:
        import components.codequality

        tab = self._parent.get_tab_by_indication()

        if not hasattr(tab, "text"):
            self._parent.display.repl_display_error(
                f"Indicated tab is not an editor! ('{tab.__class__.__name__}')"
            )
            return

        first_line: int = tab.firstVisibleLine()
        cursor_line: int
        cursor_index: int
        cursor_line, cursor_index = tab.getCursorPosition()
        code: str = tab.text()

        formatted_code: str = components.codequality.format_python_code(code, library)

        tab.set_all_text(formatted_code)

        tab.setCursorPosition(cursor_line, cursor_index)
        tab.setFirstVisibleLine(first_line)

    def format_python_selected_text(self, library: str) -> None:
        import components.codequality

        tab = self._parent.get_tab_by_indication()

        if not hasattr(tab, "selectedText") or not hasattr(tab, "hasSelectedText"):
            self._parent.display.repl_display_error(
                f"Indicated tab is not an editor! ('{tab.__class__.__name__}')"
            )
            return
        elif not tab.hasSelectedText():
            self._parent.display.repl_display_error("No text selected in the editor!)")
            return

        code: str = tab.selectedText()

        formatted_code: str = components.codequality.format_python_code(code, library)

        tab.replaceSelectedText(formatted_code)

    def format_c_cpp_all_text(self, library: str, style: str = "LLVM") -> None:
        import components.codequality

        tab = self._parent.get_tab_by_indication()

        if not hasattr(tab, "text"):
            self._parent.display.repl_display_error(
                f"Indicated tab is not an editor! ('{tab.__class__.__name__}')"
            )
            return

        first_line: int = tab.firstVisibleLine()
        cursor_line: int
        cursor_index: int
        cursor_line, cursor_index = tab.getCursorPosition()
        code: str = tab.text()

        if library == "clang-format":
            formatted_code: str = components.codequality.format_clangformat_c_cpp(
                source_code=code, style=style
            )

        else:
            raise Exception(
                f"[C/C++-FORMATTING] Unknown foramtter library selected: '{library}'"
            )

        tab.set_all_text(formatted_code)

        tab.setCursorPosition(cursor_line, cursor_index)
        tab.setFirstVisibleLine(first_line)

    def format_zig_all_text(
        self,
    ) -> None:
        import components.codequality

        tab = self._parent.get_tab_by_indication()

        if not hasattr(tab, "text"):
            self._parent.display.repl_display_error(
                f"Indicated tab is not an editor! ('{tab.__class__.__name__}')"
            )
            return

        first_line: int = tab.firstVisibleLine()
        cursor_line: int
        cursor_index: int
        cursor_line, cursor_index = tab.getCursorPosition()
        code: str = tab.text()

        formatted_code: str = components.codequality.format_zig_code(
            zig_code_string=code
        )

        tab.set_all_text(formatted_code)

        tab.setCursorPosition(cursor_line, cursor_index)
        tab.setFirstVisibleLine(first_line)

    def format_nim_file(
        self,
    ) -> None:
        import components.codequality

        tab = self._parent.get_tab_by_indication()

        if not hasattr(tab, "save_path"):
            self._parent.display.repl_display_error(
                f"Indicated tab is not an editor! ('{tab.__class__.__name__}')"
            )
            return

        first_line: int = tab.firstVisibleLine()
        cursor_line: int
        cursor_index: int
        cursor_line, cursor_index = tab.getCursorPosition()
        nim_file_path: str = tab.save_path

        components.codequality.format_nim_file(file_path=nim_file_path)

        tab.setCursorPosition(cursor_line, cursor_index)
        tab.setFirstVisibleLine(first_line)

    def analyze_python_file(self, library: str) -> None:
        import components.codequality

        tab = self._parent.get_tab_by_indication()

        if not hasattr(tab, "save_path"):
            self._parent.display.repl_display_error(
                f"Indicated tab is not an editor! ('{tab.__class__.__name__}')"
            )
            return

        file_path: str = tab.save_path

        exit_code: int
        if library == "ruff":
            analysis_results_or_error: str
            exit_code, analysis_results_or_error = (
                components.codequality.analyze_ruff_file(file_path)
            )
            if exit_code != 0:
                self._parent.display.repl_display_message("Ruff results:")
                self._parent.display.repl_display_message(analysis_results_or_error)
            else:
                self._parent.display.repl_display_success("Ruff says everything is ok.")

        elif library == "pyflakes":
            stdout: str
            stderr: str
            exit_code, stdout, stderr = components.codequality.analyze_pyflakes_file(
                file_path
            )
            if exit_code != 0:
                self._parent.display.repl_display_message("Pyflakes results:")
                self._parent.display.repl_display_message(stdout)
            else:
                self._parent.display.repl_display_success(
                    "Pyflakes says everything is ok."
                )

        else:
            raise Exception(
                f"[PYTHON-ANALYZING] Unknown analyzer library selected: '{library}'"
            )
