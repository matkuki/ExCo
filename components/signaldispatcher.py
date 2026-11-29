"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

from typing import Any

import data
import qt


class GlobalSignalDispatcher(qt.QObject):
    """
    Global signal dispatcher
    """

    update_title = qt.pyqtSignal()
    # An editor was created for a path ("" for an untitled document); the
    # path watcher takes one reference on it ('Tools.pathwatcher_add').
    editor_initialized = qt.pyqtSignal(str)
    # A save wrote the document to a *new* path (the first save of an
    # untitled document, or Save As); the watcher takes a reference on the
    # new path and the editor releases the previous one itself.
    editor_file_saved_as = qt.pyqtSignal(str)
    # Every successful save of an editor document (path), unlike
    # editor_file_saved_as which only fires when the path changed.
    editor_file_saved = qt.pyqtSignal(str)
    # An editor was destroyed; the watcher gives back its reference.
    editor_deleted = qt.pyqtSignal(str)
    # Emitted by the global exception hook (functions.exception_hook) so an
    # uncaught exception can be reported from any thread without quitting the
    # application.
    unhandled_exception = qt.pyqtSignal(str)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
