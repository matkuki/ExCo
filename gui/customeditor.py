"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

import difflib
import os
import re
import sys

import components.actionfilter
import components.hotspots
import components.internals
import components.linelist
import components.thesquid
import constants
import data
import functions
import lexers
import qt
import settings
from typing import Any, Callable

import gui.contextmenu
from gui.baseeditor import BaseEditor
from gui.dialogs import YesNoDialog


class CustomEditor(BaseEditor):
    """
    QScintilla widget with added custom functions

    COMMENT:
        Functions treat items as if the starting index is 1 instead of 0!
        It's a little confusing at first, but you will get the hang of it.
        This is done because scintilla displays line numbers from index 1.
    """

    # Class variables
    _parent: Any = None
    main_form = None
    name = ""
    save_path = ""
    save_status = constants.FileStatus.OK
    savable = constants.CanSave.NO
    embedded = False
    modification_time = None
    # The file size recorded with 'modification_time' (see
    # update_document_modification_time).
    modification_size: int | None = None
    # Fingerprint (hash) of the document content at the latest save point.
    # Compares undo/redo results against the last saved/loaded state so the tab
    # title asterisk is cleared only when content actually matches the file.
    _saved_text_hash: int = hash("")
    # Current document type, initialized to text
    current_file_type = "TEXT"
    # Line ends used when this document is written to disk (detected from
    # the file on load, updated by an explicit line_ending save). The buffer
    # itself always holds LF; None falls back to the "end_of_line_mode" setting.
    _target_eol: str | None = None
    # Current tab icon
    current_icon = None
    # Layout index of the 'Change lexer' corner button (rightmost button)
    _lexer_button_index: int = 0
    internals: components.internals.Internals | None = None
    # Comment character/s that will be used in comment/uncomment functions
    comment_string = None
    # Oberon/Modula-2/CP have the begin('(*')/end('*)') commenting style,
    # set the attribute to signal this commenting style and the beginning
    # and end commenting string
    open_close_comment_style = False
    end_comment_string = None
    # Indicator enumerations
    HIGHLIGHT_INDICATOR = 0
    FIND_INDICATOR = 2
    REPLACE_INDICATOR = 3
    SELECTION_INDICATOR = 4
    # Line strings in a list, gets updated on every text change,
    # can be used like any other python list(append, extend, reverse, ...)
    line_list = None
    # List that holds the line numbers, gets updated on every text change
    line_count = None
    # Reference to the custom context menu
    context_menu = None
    # Selection anti-recursion lock
    selection_lock = None
    """Namespace references for grouping functionality"""
    hotspots = None
    bookmarks = None
    keyboard = None

    """
    Built-in and private functions
    """

    def __del__(self) -> None:
        # Run the teardown only once. 'TabWidget._signal_editor_tabclose'
        # calls '__del__()' explicitly when the tab is closed, and Python
        # calls it again when the object is collected. Before this guard the
        # second call repeated the cleanup and emitted 'editor_deleted' a
        # second time for the same file.
        if getattr(self, "_teardown_done", False):
            return
        self._teardown_done: bool = True
        try:
            # Clean up references
            self.line_list._parent = None  # type: ignore[attr-defined]
            self.line_list._clear()  # type: ignore[attr-defined]
            self._parent = None
            self.main_form = None
            # Disconnect signals
            try:
                self.cursorPositionChanged.disconnect()
                self.marginClicked.disconnect()
                self.linesChanged.disconnect()
            except Exception:
                pass
            # Clean up namespaces
            self.hotspots = None
            self.bookmarks.parent = None  # type: ignore[attr-defined]
            self.bookmarks = None
            self.keyboard.parent = None  # type: ignore[attr-defined]
            self.keyboard = None
            # Clean up special functions
            self.find = None  # type: ignore[assignment]
            self.save = None
            self.clear = None  # type: ignore[assignment]
            self.highlight = None
            # Clean up the corner widget
            self.current_icon = None
            self.internals = None
            # Clear the lexer
            self.clear_lexer()
            # Clean up the context menu if necessary
            self.delete_context_menu()
            # Disengage self from the parent and clean up self
            self.setParent(None)
            self.deleteLater()
        except Exception:
            pass

        # Signal file initialization
        if not qt.sip.isdeleted(data.signal_dispatcher):
            data.signal_dispatcher.editor_deleted.emit(self.save_path)

    def __init__(
        self, parent: Any, main_form: Any, file_with_path: str | None = None
    ) -> None:
        """
        Initialize the scintilla widget
        """
        # Initialize superclass, from which the current class is inherited,
        # THIS MUST BE DONE SO THAT THE SUPERCLASS EXECUTES ITS __init__ !!!!!!
        super().__init__(parent)
        # Set encoding format to UTF-8 (Unicode)
        self.setUtf8(True)
        # Set font family and size
        self.setFont(
            qt.QFont(
                settings.get("current_editor_font_name"),
                settings.get("current_editor_font_size"),
            )
        )
        # Set the margin type (0 is by default line numbers, 1 is for non code folding symbols and 2 is for code folding)
        self.setMarginType(0, qt.QsciScintilla.MarginType.NumberMargin)
        # Set margin width and font
        self.setMarginWidth(0, "00")
        self.setMarginsFont(settings.get_editor_font())
        # Reset the modified status of the document and record the fingerprint
        # of the pristine content so the save-point handler can tell whether an
        # undo/redo actually returned the document to the on-disk state.
        self.setModified(False)
        self._saved_text_hash = self._document_hash()
        # Set brace matching
        self.setBraceMatching(qt.QsciScintilla.BraceMatch.SloppyBraceMatch)
        self.setMatchedBraceBackgroundColor(
            qt.QColor(settings.get("editor")["brace_color"])
        )
        # Autoindentation enabled when using "Enter" to indent to the same level as the previous line
        self.setAutoIndent(True)
        # Tabs are spaces by default
        self.setIndentationsUseTabs(False)
        # Set automatic adjustment of the horizontal scrollbar, if available
        try:
            self.setScrollWidthTracking(True)
        except Exception:
            pass
        # Set tab space indentation width
        self.setTabWidth(settings.get("editor")["tab_width"])
        # Set backspace to delete by tab widths
        self.setBackspaceUnindents(True)
        # Scintilla widget must not accept drag/drop events, the cursor freezes if it does!!!
        self.setAcceptDrops(False)
        # The buffer always holds LF line ends; the file's own line endings
        # are applied only when the document is written to disk
        self.setEolMode(qt.QsciScintilla.EolMode.EolUnix)
        # Set the initial zoom factor
        self.zoomTo(settings.get("editor")["zoom_factor"])
        # Set multi-paste
        self.SendScintilla(self.SCI_SETMULTIPASTE, self.SC_MULTIPASTE_EACH)
        # Correct the file name if it is unspecified
        if file_with_path == None:
            file_with_path = ""
        # Add attributes for status of the document (!!you can add attributes to objects that have the __dict__ attribute!!)
        self._parent = parent
        self.main_form = main_form
        self.name = os.path.basename(file_with_path)
        # Set save name with path
        if os.path.dirname(file_with_path) != "":
            self.save_path = file_with_path
        else:
            self.save_path = ""
        # Replace back-slashes to forward-slashes on Windows
        if data.platform == "Windows":
            self.save_path = self.save_path.replace("\\", "/")
        # Reset the file save status
        self.save_status = constants.FileStatus.OK
        # Enable saving of the scintilla document
        self.savable = constants.CanSave.YES
        # Initialize instance variables
        self._init_special_functions()
        # Make second margin (the one to the right of the line number margin),
        # sensitive to mouseclicks
        self.setMarginSensitivity(1, True)
        # Add needed signals
        self.cursorPositionChanged.connect(self._cursor_position_changed)
        self.marginClicked.connect(self.__margin_clicked)
        self.linesChanged.connect(self.__lines_changed)
        self.selectionChanged.connect(self.__selection_changed)
        self.SCN_MODIFIED.connect(self.__text_modified)
        # Scintilla save point notifications: they fire when an undo/redo
        # carries the document back into (or out of) the state it had when the
        # save point was last set, letting us drop the "edited" asterisk only
        # when the content truly matches the file on disk.
        self.SCN_SAVEPOINTREACHED.connect(self.__savepoint_reached)
        self.SCN_SAVEPOINTLEFT.connect(self.__savepoint_left)
        self.SendScintilla(
            self.SCI_SETMODEVENTMASK,
            self.SC_MOD_INSERTTEXT | self.SC_MOD_DELETETEXT,
        )
        # Initialize components
        self.internals = components.internals.Internals(parent=self, tab_widget=parent)
        # Set the lexer to the default Plain Text
        self.choose_lexer("text")
        self.add_corner_buttons()
        # Setup autocompletion
        self.init_autocompletions()
        # Setup the LineList object that will hold the custom editor text as a list of lines
        self.line_list = components.linelist.LineList(self, self.text())
        # Reset the selection anti-recursion lock
        self.selection_lock = False
        # Bookmark initialization
        self._init_bookmark_marker()
        # Initialize the namespace references
        self.hotspots = components.hotspots.Hotspots()
        self.bookmarks = Bookmarks(self)
        self.keyboard = Keyboard(self)
        # Set cursor line visibility and color
        self.set_cursor_line_visibility(settings.get("editor")["cursor_line_visible"])
        # Make last line scrollable to the top
        self.SendScintilla(self.SCI_SETENDATLASTLINE, False)
        # Enable multiple cursors and multi-cursor typing
        self.SendScintilla(self.SCI_SETMULTIPLESELECTION, True)
        self.SendScintilla(self.SCI_SETADDITIONALSELECTIONTYPING, True)

        self.update_variable_settings()

        # Signal file initialization
        data.signal_dispatcher.editor_initialized.emit(self.save_path)

    def __setattr__(self, name: str, value: Any) -> None:
        """
        Special/magic method that is called everytime an attribute of
        the CustomEditor class is set.
        """
        # Filter out the line_list attribute
        if name == "line_list":
            # Check if the assigned object is NOT a LineList object
            if isinstance(value, components.linelist.LineList) == False:
                # Check the extend value type
                if isinstance(value, list) == False:
                    raise Exception("Reassignment value of line_list must be a list!")
                elif all(isinstance(item, str) for item in value) == False:
                    raise Exception("All value list items must be strings!")
                text = self.list_to_text(value)
                self.set_all_text(text)
                self.line_list.update_text_to_list(text)  # type: ignore[union-attr]
                # Cancel the assignment
                return
        # Call the superclasses/original __setattr__() special method
        super().__setattr__(name, value)

    def update_variable_settings(self) -> None:
        """These are global settings that are saved every time a setting is
        changed."""
        editor_settings = settings.get("editor")
        # Autocompletion
        if not self.isReadOnly():
            self.set_autocompletion(editor_settings["autocompletion"])
        else:
            self.set_autocompletion(False)
        # Word wrap
        self.set_wordwrap(editor_settings["word_wrap"])
        # Set font family and size
        self.setFont(settings.get_editor_font())
        # Set brace matching
        self.setBraceMatching(qt.QsciScintilla.BraceMatch.SloppyBraceMatch)
        self.setMatchedBraceBackgroundColor(qt.QColor(editor_settings["brace_color"]))
        # Set tab space indentation width
        self.setTabWidth(editor_settings["tab_width"])
        # Set line endings to be Unix style ("\n")
        self.setEolMode(qt.QsciScintilla.EolMode.EolUnix)
        # Set the initial zoom factor
        self.zoomTo(editor_settings["zoom_factor"])
        # Set cursor line visibility and color
        self.set_cursor_line_visibility(editor_settings["cursor_line_visible"])
        # Edge marker
        if editor_settings["edge_marker_visible"]:
            self.edge_marker_show()
        else:
            self.edge_marker_hide()
        # Tabs use spaces
        self.setIndentationsUseTabs(not editor_settings["tabs_use_spaces"])
        # Visibility of whitespace characters
        if editor_settings["whitespace_visible"]:
            self.setWhitespaceVisibility(
                qt.QsciScintilla.WhitespaceVisibility.WsVisible
            )
        else:
            self.setWhitespaceVisibility(
                qt.QsciScintilla.WhitespaceVisibility.WsInvisible
            )
        # Makefile special settings
        if isinstance(self.lexer(), lexers.Makefile):
            if editor_settings["makefile_uses_tabs"]:
                self.setIndentationsUseTabs(True)
            if editor_settings["makefile_whitespace_visible"]:
                self.setWhitespaceVisibility(
                    qt.QsciScintilla.WhitespaceVisibility.WsVisible
                )
        # Margin settings
        self.setMarginsFont(
            qt.QFont(
                settings.get("current_editor_font_name"),
                settings.get("current_editor_font_size"),
                weight=qt.QFont.Weight.Bold,
            )
        )
        self.update_margin()
        # Update style
        self.refresh_lexer()

    def __text_modified(
        self,
        position: int,
        modificationType: int,
        text: str,
        length: int,
        added: int,
        line: int,
        foldLevelNow: int,
        foldLevelPrev: int,
        token: int,
        annotationLinesAdded: int,
    ) -> None:
        lexer = self.lexer()
        if lexer is not None:
            if hasattr(lexer, "text_modified_callback"):
                lexer.text_modified_callback(
                    position,
                    modificationType,
                    text,
                    length,
                    added,
                    line,
                    foldLevelNow,
                    foldLevelPrev,
                    token,
                    annotationLinesAdded,
                )

    def _document_hash(self) -> int:
        """Hash of the current document content (normalized line endings)."""
        return hash(self._normalize_line_endings(self.text()))

    def anchor_savepoint(self) -> None:
        """Anchor the Scintilla save point at the current document content."""
        self._saved_text_hash = self._document_hash()
        self.SendScintilla(self.SCI_SETSAVEPOINT)

    def __savepoint_reached(self) -> None:
        """Document was undone/redone back to the anchored save point.

        Clear the edited-asterisk and the MODIFIED status only when the content
        really matches the last saved/loaded state; undoing past the save point
        re-anchors Scintilla's save point to the earlier state, which would
        falsely clear the asterisk without this content hash guard.
        """
        if self.savable != constants.CanSave.YES:
            return
        if self._document_hash() != self._saved_text_hash:
            return
        self.save_status = constants.FileStatus.OK
        index = self._parent.indexOf(self)
        if index != -1:
            self._parent.setTabText(index, self._parent.tabText(index).strip("*"))

    def __savepoint_left(self) -> None:
        """Document left the save point: ensure it is marked modified.

        The regular text change handler already marks the document dirty on
        every edit and undo/redo step; this only reinforces that state when
        Scintilla reports the save point being left.
        """
        if self.savable != constants.CanSave.YES:
            return
        self.save_status = constants.FileStatus.MODIFIED
        index = self._parent.indexOf(self)
        if index != -1:
            self._parent.set_text_changed(index)

    def _init_special_functions(self) -> None:
        """Initialize the methods for document manipulation"""
        # Set references to the special functions
        self.find = self.find_text  # type: ignore[assignment]
        self.save = self.save_document  # type: ignore[assignment]
        self.clear = self.clear_editor  # type: ignore[assignment]
        self.highlight = self.highlight_text  # type: ignore[assignment]

    def _filter_keypress(self, key_event: Any) -> bool:
        """Filter keypress for appropriate action"""
        # pressed_key = key_event.key()
        accept_keypress = False
        return accept_keypress

    def _init_bookmark_marker(self) -> None:
        """Initialize the marker for the bookmarks"""
        image_scale_size = functions.create_size(16, 16)
        bookmark_image = functions.create_pixmap("tango_icons/bookmark.png")
        bookmark_image = bookmark_image.scaled(image_scale_size)
        self.bookmark_marker = self.markerDefine(bookmark_image, 1)

    def __margin_clicked(self, margin: int, line: int, state: int) -> None:
        """Signal for a mouseclick on the margin"""
        # Adjust line index to the line list indexing (1..lines)
        adjusted_line = line + 1
        # Add/remove bookmark
        self.bookmarks.toggle_at_line(adjusted_line)  # type: ignore[union-attr]

    def _sync_bookmark_lines(self) -> None:
        """Re-read the stored bookmark line numbers from the markers' actual
        positions. Records whose marker no longer exists (its line was removed
        by a reload or a bulk edit, or the marker was deleted directly) are
        dropped instead of being left pointing at line 0."""
        main_form: Any = self.main_form
        marks = main_form.bookmarks.marks
        for i in marks:
            if marks[i]["editor"] != self:
                continue
            handle = marks[i]["handle"]
            if isinstance(handle, int) and handle >= 0:
                line = self.markerLine(handle) + 1
            else:
                line = 0
            if line < 1:
                # The marker is gone, remove the stale bookmark record
                main_form.bookmarks.remove_by_number(i)
            else:
                marks[i]["line"] = line

    def __lines_changed(self) -> None:
        """
        Signal that fires when the number of lines changes
        """
        self._sync_bookmark_lines()

    selection_lock = False

    def __selection_changed(self) -> None:
        """
        Signal that fires when selected text changes
        """
        # This function seems to be asynchronous so a lock
        # is required in order to prevent recursive access to
        # Python's objects
        if CustomEditor.selection_lock == False:
            CustomEditor.selection_lock = True
            selected_text = self.selectedText()
            self.clear_selection_highlights()
            if selected_text.isidentifier():
                self._highlight_selected_text(
                    selected_text, case_sensitive=False, regular_expression=True
                )
            CustomEditor.selection_lock = False

    def _cursor_position_changed(self, cursor_line: int, cursor_column: int) -> None:
        """Slot for the 'cursorPositionChanged' signal.

        The containing window is resolved through 'self._parent' at emit
        time, so the connection remains correct after the tab is moved
        between windows.
        """
        self._parent._signal_editor_cursor_change(cursor_line, cursor_column)

    def _skip_next_repl_focus(self) -> None:
        """
        Private function that is used to skip focusing the REPL after
        executing a REPL command, which I use to skip the REPL focusing
        when using the goto_line function for example.
        """
        # Disable REPL focus after the REPL evaluation
        self.main_form.repl.skip_next_repl_focus()  # type: ignore[union-attr]
        # Set focus to the basic widget that holds this document
        self.main_form.view.set_window_focus(self._parent)  # type: ignore[union-attr]

    def add_corner_buttons(self) -> None:
        def show_lexer_menu() -> None:
            def set_lexer(lexer: Any, lexer_name: str) -> None:
                try:
                    self.clear_lexer()
                    # Initialize and set the new lexer
                    lexer_instance = lexer()
                    self.set_lexer(lexer_instance, lexer_name)
                    # Change the corner widget (button) icon
                    self.internals.update_corner_button_icon(  # type: ignore[union-attr]
                        self.current_icon, index=self._lexer_button_index
                    )
                    self.internals.update_icon(self)  # type: ignore[union-attr]
                    # Display the lexer change
                    message = "Lexer changed to: {}".format(lexer_name)
                    self.main_form.display.repl_display_message(message)  # type: ignore[union-attr]
                except Exception as ex:
                    message = "Error with lexer selection!\n"
                    message += "Select a window widget with an opened document first."
                    self.main_form.display.repl_display_error(message)  # type: ignore[union-attr]
                    self.main_form.display.write_to_statusbar(message)  # type: ignore[union-attr]

            lexers_menu = self.main_form.display.create_lexers_menu(  # type: ignore[union-attr]
                "Change lexer", set_lexer
            )
            cursor = qt.QCursor.pos()
            lexers_menu.popup(cursor)

        # Markdown view switch and browser preview (only for markdown files);
        # the two leftmost buttons, keeping the lexer button rightmost
        if functions.get_file_type(self.save_path) == "markdown":

            def switch_to_markdown() -> None:
                index = self._parent.indexOf(self)
                if index < 0:
                    return
                first_visible = self.firstVisibleLine() + 1
                self._parent.switch_to_markdown_view(index, first_visible)

            def open_preview_in_browser() -> None:
                main_form: Any = self.main_form
                main_form.open_markdown_preview(self.save_path)

            self.internals.add_corner_button(  # type: ignore[union-attr]
                "tango_icons/document-print-preview.png",
                "Switch to Markdown view",
                switch_to_markdown,
            )
            self.internals.add_corner_button(  # type: ignore[union-attr]
                "tango_icons/gnome-web-browser.png",
                "Open rendered preview in browser",
                open_preview_in_browser,
            )

        # Edit session (rightmost button)
        self._lexer_button_index = self.internals.add_corner_button(  # type: ignore[union-attr,assignment]
            self.current_icon, "Change the current lexer", show_lexer_menu
        )

    """
    Qt QSciScintilla functions
    """

    def keyPressEvent(self, event: qt.QKeyEvent | None) -> None:
        """QScintila keyPressEvent, to catch which key was pressed"""
        # Hide the context menu if it is shown
        if self.context_menu != None:
            self.delete_context_menu()
        # Filter out TAB and SHIFT+TAB key combinations to override
        # the default indent/unindent functionality
        key = event.key()  # type: ignore[union-attr]
        if key == qt.Qt.Key.Key_Tab:
            self.custom_indent()
        elif key == qt.Qt.Key.Key_Backtab:
            self.custom_unindent()
        elif key == qt.Qt.Key.Key_Enter or key == qt.Qt.Key.Key_Return:
            super().keyPressEvent(event)  # type: ignore[arg-type]
            # Check for autoindent character list
            if hasattr(self.lexer(), "autoindent_characters"):
                current_line = self.getCursorPosition()[0]
                # The previous line only exists when Enter split a line below
                # the top of the document
                if current_line < 1:
                    return
                previous_line = self.line_list[current_line - 1]  # type: ignore[index]
                # Check that the last line is valid
                if len(previous_line) == 0:
                    return
                elif len(previous_line.rstrip()) == 0:
                    return
                last_character = previous_line.rstrip()[-1]
                last_word = previous_line.split()[-1].lower()
                if (
                    last_character in self.lexer().autoindent_characters  # type: ignore[attr-defined]
                    or last_word in self.lexer().autoindent_characters  # type: ignore[attr-defined]
                ):
                    line = self.line_list[current_line]  # type: ignore[index]
                    stripped_line = line.strip()
                    if stripped_line == "":
                        self.line_list[current_line] = (  # type: ignore[index]
                            line + " " * settings.get("editor")["tab_width"]
                        )
                        self.setCursorPosition(
                            current_line,
                            len(self.line_list[current_line]),  # type: ignore[index]
                        )
                    else:
                        whitespace = len(line) - len(line.lstrip())
                        self.line_list[current_line] = (  # type: ignore[index]
                            " " * whitespace
                            + " " * settings.get("editor")["tab_width"]
                            + stripped_line
                        )
                        # The line is not empty, move the cursor to the first
                        # non-whitespace character
                        self.setCursorPosition(
                            current_line,
                            whitespace + settings.get("editor")["tab_width"],
                        )
        else:
            # Execute the superclass method first, the same trick as in __init__ !
            super().keyPressEvent(event)  # type: ignore[arg-type]
            # Filter the event
            self._filter_keypress(event)

    def keyReleaseEvent(self, event: qt.QKeyEvent | None) -> None:
        """
        QScintila KeyReleaseEvent, to catch which key was released
        """
        # Execute the superclass method first, the same trick as in __init__ !
        super().keyReleaseEvent(event)

    def mousePressEvent(self, event: qt.QMouseEvent | None) -> None:
        """
        Overloaded mouse click event
        """
        # Execute the superclass method first, the same trick as in __init__ !
        super().mousePressEvent(event)  # type: ignore[arg-type]
        # Set focus to the clicked editor
        self.setFocus()
        # Set Save/SaveAs buttons in the menubar
        self._parent._set_save_status()
        # Update the cursor positions in the statusbar
        line = self.getCursorPosition()[0]
        column = self.getCursorPosition()[1]
        index = self.positionFromLineIndex(line, column)
        self.main_form.display.update_cursor_position(line, column, index)  # type: ignore[union-attr]
        # Set the last focused widget to the parent basic widget
        self.main_form.last_focused_widget = self._parent  # type: ignore[union-attr]
        # Hide the function wheel if it is shown
        self.main_form.view.hide_all_overlay_widgets()  # type: ignore[union-attr]
        # Hide the context menu if it is shown
        self.delete_context_menu()
        # Reset the click&drag context menu action
        components.actionfilter.ActionFilter.clear_action()

    def contextMenuEvent(self, event: qt.QContextMenuEvent | None) -> None:
        # Built-in context menu
        #        super().contextMenuEvent(event)
        # If the parent is a text differ return from this function
        if hasattr(self, "actual_parent"):
            return
        self.delete_context_menu()
        # Show a context menu according to the current lexer
        offset = (event.x(), event.y())  # type: ignore[union-attr]
        self.context_menu = gui.contextmenu.create(
            self, self.main_form, offset=offset, _type="special"
        )
        self.context_menu.popup_at_cursor()
        event.accept()  # type: ignore[union-attr]

    def wheelEvent(self, event: qt.QWheelEvent | None) -> None:
        """Mouse scroll event of the custom editor"""
        key_modifiers = qt.QApplication.keyboardModifiers()
        if key_modifiers != qt.Qt.KeyboardModifier.ControlModifier:
            # Execute the superclass method
            super().wheelEvent(event)  # type: ignore[arg-type]
        else:
            # Ignore the event, it will be propageted up to the parent objects
            event.ignore()  # type: ignore[union-attr]

    def text_changed(self) -> None:
        """Event that fires when the scintilla document text changes"""
        # Update the line list
        self.line_list.update_text_to_list(self.text())  # type: ignore[union-attr]
        # Update the line count list with a list comprehention
        self.line_count = [line for line in range(1, self.lines() + 1)]
        # Execute the parent basic widget signal
        self._parent._signal_text_changed(self)

    def setFocus(self) -> None:  # type: ignore[override]
        """Overridden focus event"""
        # Execute the supeclass focus function
        super().setFocus()
        # Check the save button status of the menubar
        self._parent._set_save_status()
        # Check indication
        self.main_form.view.indication_check()  # type: ignore[union-attr]

    def replaceSelectedText(self, *args: Any, **kwargs: Any) -> None:
        # Let Scintilla move the bookmark markers along with the edited text
        # instead of re-anchoring them at their old line numbers, then re-sync
        # the stored line numbers with the markers' actual positions. This
        # keeps bookmarks on the same content when lines are added or removed
        # above them (indent/unindent, line removal, comment toggles,
        # find&replace, code formatters).
        super().replaceSelectedText(*args, **kwargs)
        self._sync_bookmark_lines()

    """
    Line manipulation functions
    """

    def goto_line(self, line_number: int, skip_repl_focus: bool = True) -> None:
        """Set focus and cursor to the selected line"""
        # Check if the selected line is within the line boundaries of the current document
        line_number = self.check_line_numbering(line_number)
        # Move the cursor to the start of the selected line
        self.setCursorPosition(line_number, 0)
        # Move the first displayed line to the top of the viewing area minus an offset
        self.set_first_visible_line(line_number - 10)
        # Disable REPL focus after the REPL evaluation
        if skip_repl_focus == True:
            self._skip_next_repl_focus()

    def goto_index(self, index: int) -> None:
        self.SendScintilla(self.SCI_GOTOPOS, index)
        line, line_index = self.lineIndexFromPosition(index)
        self.set_first_visible_line(line - 10)
        self.setFocus()

    def set_first_visible_line(self, line_number: int) -> None:
        """Move the top of the viewing area to the selected line"""
        if line_number < 0:
            line_number = 0
        self.SendScintilla(qt.QsciScintillaBase.SCI_SETFIRSTVISIBLELINE, line_number)

    def remove_line(self, line_number: int) -> None:
        """Remove a line from the custom editor"""
        # Check if the selected line is within the line boundaries of the current document
        line_number = self.check_line_numbering(line_number)
        # Select the whole line text, "tab.lineLength(line_number)" doesn't work because a single UTF-8 character has the length of 2
        self.setSelection(line_number, 0, line_number + 1, 0)
        # Replace the line with an empty string
        self.replaceSelectedText("")

    def replace_line(self, replace_text: str, line_number: int) -> None:
        """
        Replace an entire line in a scintilla document
            - line_number has to be as displayed in a QScintilla widget, which is ""from 1 to number_of_lines""
        """
        # Check if the selected line is within the line boundaries of the current document
        line_number = self.check_line_numbering(line_number)
        if line_number < self.lines() - 1:
            # Select the whole line including its line end
            self.setSelection(line_number, 0, line_number + 1, 0)
            self.replaceSelectedText(replace_text + "\n")
        else:
            # The last line, do not add the newline character
            self.setSelection(line_number, 0, line_number, len(self.text(line_number)))
            self.replaceSelectedText(replace_text)

    def set_line(self, line_text: str, line_number: int) -> None:
        """Set the text of a line"""
        self.replace_line(line_text, line_number)

    def _transform_lines(
        self, line_from: int, line_to: int, transform_func: Any
    ) -> None:
        """Apply transform_func to each line in [line_from, line_to)
        (0-based, exclusive end) and replace."""
        if line_to <= line_from:
            return
        line_from = max(line_from, 0)
        line_to = min(line_to, self.lines())
        if line_to <= line_from:
            return
        end_line = line_to - 1
        # Select only the line contents; the end line's line end stays
        # untouched, so the replacement cannot consume or shift it.
        end_column = len(self.text(end_line).rstrip("\r\n"))
        self.setSelection(line_from, 0, end_line, end_column)
        lines = self.text_to_list(self.selectedText())
        for i in range(len(lines)):
            lines[i] = transform_func(lines[i])
        self.replaceSelectedText(self.list_to_text(lines))
        end_column = len(self.text(end_line).rstrip("\r\n"))
        self.setSelection(line_from, 0, end_line, end_column)

    def set_lines(
        self, line_from: int, line_to: int, list_of_strings: list[str]
    ) -> None:
        """
        Set the text of multiple lines in one operation.
        line_from/line_to are 0-based with an exclusive line_to.
        """
        if line_to - line_from != len(list_of_strings):
            raise Exception("Ranges of assignment don't match!")
        strings_iter = iter(list_of_strings)
        self._transform_lines(line_from, line_to, lambda _: next(strings_iter))
        if line_to > line_from:
            self.setCursorPosition(line_to - 1, 0)

    def set_all_text(self, text: str | list[str]) -> None:
        """
        Set the entire scintilla document text with a single select/replace routine.
        This function was added, because "setText()" function from Qscintilla
        cannot be undone!
        """
        # Check if the text is a list of lines
        if isinstance(text, list):
            # Join the list items into one string with newline as the delimiter
            text = "\n".join(text)
        # Select all the text in the document
        self.setSelection(0, 0, self.lines(), 0)
        # Replace it with the new text
        self.replaceSelectedText(text)

    def get_line_number(self) -> int:
        """return the line on which the cursor is"""
        return self.getCursorPosition()[0] + 1

    def get_line(self, line_number: int) -> str:
        """Return the text of the selected line in the scintilla document"""
        line_text = self.text(line_number - 1)
        return line_text.rstrip("\r\n")

    def get_lines(
        self, line_from: int | None = None, line_to: int | None = None
    ) -> list[str]:
        """Return the text of the lines [line_from, line_to)
        (0-based, exclusive end), or the whole document as a list of lines"""
        if line_from is None:
            line_from = 0
        if line_to is None:
            line_to = len(self.line_list) if self.line_list else 0
        return list(self.line_list[line_from:line_to]) if self.line_list else []

    def get_absolute_cursor_position(self) -> int:
        """
        Get the absolute cursor position using the line list
        NOTE:
            This function returns the actual length of characters,
            NOT the length of bytes!
        """
        return self.line_list.get_absolute_cursor_position()  # type: ignore[union-attr]

    def append_to_line(self, append_text: str, line_number: int) -> None:
        """Add text to the back of the line"""
        # Check if the appending text is valid
        if append_text != "" and append_text != None:
            # Append the text, stripping the newline characters from the current line text
            self.replace_line(
                self.get_line(line_number).rstrip() + append_text, line_number
            )

    def append_to_lines(self, *args: Any, **kwds: Any) -> None:
        """Add text to the back of the line range"""
        # Check the arguments and keyword arguments
        appending_text = ""
        sel_line_from, sel_index_from, sel_line_to, sel_index_to = self.getSelection()
        if (
            len(args) == 1
            and isinstance(args[0], str)
            and (sel_line_from == sel_line_to)
        ):
            # Append text to all lines
            appending_text = args[0]
            line_from = 1
            line_to = self.lines()
        elif (
            len(args) == 3
            and isinstance(args[0], str)
            and isinstance(args[1], int)
            and isinstance(args[2], int)
        ):
            # Append text to specified lines
            appending_text = args[0]
            line_from = args[1]
            line_to = args[2]
        elif sel_line_from != sel_line_to:
            # Append text to selected lines
            appending_text = args[0]
            line_from = sel_line_from + 1
            line_to = sel_line_to + 1
        else:
            self.main_form.display.write_to_statusbar(  # type: ignore[union-attr]
                "Wrong arguments to 'append' function!", 1000
            )
            return
        # Check if the appending text is valid
        if appending_text != "" and appending_text != None:
            self._transform_lines(
                line_from - 1, line_to, lambda line: line + appending_text
            )

    def prepend_to_line(self, append_text: str, line_number: int) -> None:
        """Add text to the front of the line"""
        # Check if the appending text is valid
        if append_text != "" and append_text != None:
            # Prepend the text, stripping the newline characters from the current line text
            self.replace_line(
                append_text + self.get_line(line_number).rstrip(), line_number
            )

    def prepend_to_lines(self, *args: Any, **kwds: Any) -> None:
        """Add text to the front of the line range"""
        # Check the arguments and keyword arguments
        prepending_text = ""
        sel_line_from, sel_index_from, sel_line_to, sel_index_to = self.getSelection()
        if (
            len(args) == 1
            and isinstance(args[0], str)
            and (sel_line_from == sel_line_to)
        ):
            # Prepend text to all lines
            prepending_text = args[0]
            line_from = 1
            line_to = self.lines()
        elif (
            len(args) == 3
            and isinstance(args[0], str)
            and isinstance(args[1], int)
            and isinstance(args[2], int)
        ):
            # Prepend text to specified lines
            prepending_text = args[0]
            line_from = args[1]
            line_to = args[2]
        elif sel_line_from != sel_line_to:
            # Prepend text to selected lines
            prepending_text = args[0]
            line_from = sel_line_from + 1
            line_to = sel_line_to + 1
        else:
            self.main_form.display.write_to_statusbar(  # type: ignore[union-attr]
                "Wrong arguments to 'prepend' function!", 1000
            )
            return
        # Check if the appending text is valid
        if prepending_text != "" and prepending_text != None:
            self._transform_lines(
                line_from - 1, line_to, lambda line: prepending_text + line
            )

    def _comment_lines_internal(self, line_from: int, line_to: int) -> None:
        """Comment lines line_from..line_to (1-based, inclusive) according to the currently set lexer."""
        if self.lexer().open_close_comment_style == True:  # type: ignore[attr-defined]
            self.prepend_to_lines(self.lexer().comment_string, line_from, line_to)  # type: ignore[attr-defined]
            self.append_to_lines(self.lexer().end_comment_string, line_from, line_to)  # type: ignore[attr-defined]
        else:
            self.prepend_to_lines(self.lexer().comment_string, line_from, line_to)  # type: ignore[attr-defined]

    def comment_line(self, line_number: int | None = None) -> None:
        """Comment a single line according to the currently set lexer"""
        if line_number == None:
            line_number = self.getCursorPosition()[0] + 1
        self._comment_lines_internal(line_number, line_number)
        self.setCursorPosition(line_number - 1, 0)

    def comment_lines(self, line_from: int = 0, line_to: int = 0) -> None:
        """Comment lines according to the currently set lexer"""
        if line_from == line_to:
            return
        self._comment_lines_internal(line_from, line_to)
        line_to_length = len(self.line_list[line_to - 1])  # type: ignore[index]
        self.setSelection(line_to - 1, line_to_length, line_from - 1, 0)

    def _uncomment_line_text(self, line_text: str) -> str:
        """Return uncommented version of a line's text, or unchanged if not commented."""
        if not line_text.lstrip().startswith(self.lexer().comment_string):  # type: ignore[attr-defined]
            return line_text
        if self.lexer().open_close_comment_style == True:  # type: ignore[attr-defined]
            result = line_text.replace(self.lexer().comment_string, "", 1)  # type: ignore[attr-defined]
            result = functions.right_replace(
                result,
                self.lexer().end_comment_string,  # type: ignore[attr-defined]
                "",
                1,
            )
            return result
        else:
            return line_text.replace(self.lexer().comment_string, "", 1)  # type: ignore[attr-defined]

    def uncomment_line(self, line_number: int | None = None) -> None:
        """Uncomment a single line according to the currently set lexer"""
        if line_number == None:
            line_number = self.getCursorPosition()[0] + 1
        new_text = self._uncomment_line_text(self.get_line(line_number))
        if new_text != self.get_line(line_number):
            self.replace_line(new_text, line_number)
            self.setCursorPosition(line_number - 1, 0)

    def uncomment_lines(self, line_from: int, line_to: int) -> None:
        """Uncomment lines according to the currently set lexer"""
        if line_from == line_to:
            return
        selected_lines = self.line_list[line_from - 1 : line_to]  # type: ignore[index]
        for i in range(len(selected_lines)):
            selected_lines[i] = self._uncomment_line_text(selected_lines[i])
        self.line_list[line_from - 1 : line_to] = selected_lines  # type: ignore[index]
        line_to_length = len(self.line_list[line_to - 1])  # type: ignore[index]
        self.setSelection(line_to - 1, line_to_length, line_from - 1, 0)

    def indent_lines_to_cursor(self) -> None:
        """
        Indent selected lines to the current cursor position in the document.
        P.S.:   Ex.Co. uses spaces as tabs by default, so if you copy text that
                contains tabs, the indent will not be correct unless you run the
                tabs_to_spaces function first!
        """
        # Get the cursor index in the current line and selected lines
        cursor_position = self.getCursorPosition()
        indent_space = cursor_position[1] * " "
        # Test if indenting one or many lines
        if self.getSelection() == (-1, -1, -1, -1):
            line_number = cursor_position[0]
            line = self.line_list[line_number].lstrip()  # type: ignore[index]
            self.line_list[line_number] = indent_space + line  # type: ignore[index]
        else:
            # Get the first and last selected line (0-based, inclusive)
            start_line_number = self.getSelection()[0]
            end_line_number = self.getSelection()[2]
            # Get the lines text as a list
            indented_lines = []
            line_list = self.get_lines(start_line_number, end_line_number + 1)
            for i in range(len(line_list)):
                line = line_list[i].lstrip()
                indented_lines.append(indent_space + line)
            # Select the text from the lines
            if end_line_number == (self.lines() - 1):
                # The last selected line is at the end of the document,
                # select every character to the end.
                self.setSelection(
                    start_line_number,
                    0,
                    end_line_number,
                    self.lineLength(end_line_number),
                )
            else:
                self.setSelection(
                    start_line_number,
                    0,
                    end_line_number,
                    self.lineLength(end_line_number) - 1,
                )
            # Replace the selected text with the prepended list merged into one string
            self.replaceSelectedText(self.list_to_text(indented_lines))
            # Move the cursor to the beggining of the restore line
            # to reset the document view to the beginning of the line
            self.setCursorPosition(cursor_position[0], 0)
            # Restore cursor back to the original position
            self.setCursorPosition(cursor_position[0], cursor_position[1])

    def custom_indent(self) -> None:
        """
        Scintila indents line-by-line, which is very slow for a large amount of lines. Try indenting 20000 lines.
        This is a custom indentation function that indents all lines in one operation.
        """
        tab_width = settings.get("editor")["tab_width"]
        # Check QScintilla's tab width
        if self.tabWidth() != tab_width:
            self.setTabWidth(tab_width)
        # Indent according to selection
        selection = self.getSelection()
        if selection == (-1, -1, -1, -1) or (
            selection[0] == selection[2] and selection[1] == selection[3]
        ):
            line_number, position = self.getCursorPosition()
            # Check if the indentation is the first function
            # that is exected in an empty editor
            if len(self.line_list) == 0:  # type: ignore[arg-type]
                line_text = ""
            else:
                line_text = self.line_list[line_number]  # type: ignore[index]
            # Check if there is no text before the cursor position in the current line
            if line_text[:position].strip() == "":
                for i, ch in enumerate(line_text):
                    # Find the first none space character
                    if ch != " ":
                        diff = tab_width - (i % tab_width)
                        adding_text = diff * " "
                        new_line = adding_text + line_text
                        self.line_list[line_number] = new_line  # type: ignore[index]
                        self.setCursorPosition(line_number, i + diff)
                        break
                else:
                    # No text in the current line
                    diff = tab_width - (position % tab_width)
                    adding_text = diff * " "
                    new_line = line_text[:position] + adding_text + line_text[position:]
                    self.line_list[line_number] = new_line  # type: ignore[index]
                    self.setCursorPosition(line_number, len(new_line))
            else:
                # There is text before the cursor
                diff = tab_width - (position % tab_width)
                adding_text = diff * " "
                new_line = line_text[:position] + adding_text + line_text[position:]
                self.line_list[line_number] = new_line  # type: ignore[index]
                self.setCursorPosition(line_number, position + diff)
        else:
            # MULTILINE INDENT - indent all visually selected lines regardless of end column
            selected_line = self.getCursorPosition()[0]
            # The slice bounds are 0-based with an exclusive end
            line_from = selection[0]
            # selection[3] is the end column; if 0, selection ends at start of next line
            # so the last selected line is selection[2] - 1
            if selection[3] == 0:
                line_to = selection[2]
            else:
                line_to = selection[2] + 1
            # Get the selected line list
            lines = self.line_list[line_from:line_to]  # type: ignore[index]
            # Set the indentation width
            indentation_string = tab_width * " "

            # Smart indentation that tabs to tab-width columns
            def indent_func(line: str) -> str:
                if line.strip() != "":
                    if line.startswith(" "):
                        leading_spaces = len(line) - len(line.lstrip())
                        diff = tab_width - (leading_spaces % tab_width)
                        adding_text = diff * " "
                        line = adding_text + line
                    else:
                        line = (tab_width * " ") + line
                return line

            # Indent the line list in place
            for i, line in enumerate(lines):
                lines[i] = indent_func(line)
            # Set the new line list in one operation
            self.line_list[line_from:line_to] = lines  # type: ignore[index]
            # Set the selection again according to which line was selected before the indent
            if selected_line == selection[0]:
                # This part is also to mimic the default indent functionality of Scintilla
                if selection[3] == 0:
                    select_from = selection[2]
                else:
                    select_from = selection[2] + 1
                select_from_length = 0
                select_to = selection[0]
                select_to_length = 0
            else:
                select_from = selection[0]
                select_from_length = 0
                select_to = selection[2]
                # This part is also to mimic the default indent functionality of Scintilla
                if selection[3] == 0:
                    select_to = selection[2]
                else:
                    select_to = selection[2] + 1
                select_to_length = 0
            self.setSelection(
                select_from, select_from_length, select_to, select_to_length
            )

    def custom_unindent(self) -> None:
        """
        Scintila unindents line-by-line, which is very slow for a large amount of lines. Try unindenting 20000 lines.
        This is a custom unindentation function that unindents all lines in one operation.
        """
        tab_width = settings.get("editor")["tab_width"]
        # Check QScintilla's tab width
        if self.tabWidth() != tab_width:
            self.setTabWidth(tab_width)
        # Unindent according to selection
        selection = self.getSelection()
        if selection == (-1, -1, -1, -1):
            line_number, position = self.getCursorPosition()
            line_text = self.line_list[line_number]  # type: ignore[index]
            if line_text == "":
                return
            elif line_text.strip() == "":
                # The line contains only spaces
                diff = len(line_text) % tab_width
                if diff == 0:
                    diff = tab_width
                new_length = len(line_text) - diff
                self.line_list[line_number] = self.line_list[line_number][:new_length]  # type: ignore[index]
                self.setCursorPosition(line_number, new_length)
            else:
                if line_text[0] != " ":
                    # Do not indent, just move the cursor back
                    if position == 0:
                        return
                    diff = position % tab_width
                    if diff == 0:
                        diff = tab_width
                    self.setCursorPosition(line_number, position - diff)
                elif line_text[:position].strip() == "":
                    # The line has spaces in the beginning
                    for i, ch in enumerate(line_text):
                        if ch != " ":
                            diff = i % tab_width
                            if diff == 0:
                                diff = tab_width
                            self.line_list[line_number] = self.line_list[line_number][  # type: ignore[index]
                                diff:
                            ]
                            self.setCursorPosition(line_number, i - diff)
                            break
                else:
                    # Move the cursor to the first none space character then repeat above code
                    diff = position % tab_width
                    if diff == 0:
                        diff = tab_width
                    self.setCursorPosition(line_number, position - diff)
        else:
            # MULTILINE UNINDENT - unindent all visually selected lines regardless of end column
            selected_line = self.getCursorPosition()[0]
            # The slice bounds are 0-based with an exclusive end
            line_from = selection[0]
            # selection[3] is the end column; if 0, selection ends at start of next line
            # so the last selected line is selection[2] - 1
            if selection[3] == 0:
                line_to = selection[2]
            else:
                line_to = selection[2] + 1
            # Get the selected line list
            lines = self.line_list[line_from:line_to]  # type: ignore[index]

            # Smart unindentation that unindents each line to the nearest tab column
            def unindent_func(line: str) -> str:
                if line.startswith(" "):
                    leading_spaces = len(line) - len(line.lstrip())
                    diff = leading_spaces % tab_width
                    if diff == 0:
                        diff = tab_width
                    line = line.replace(diff * " ", "", 1)
                return line

            # Unindent the line list in place
            for i, line in enumerate(lines):
                lines[i] = unindent_func(line)
            # Set the new line list in one operation
            self.line_list[line_from:line_to] = lines  # type: ignore[index]
            # Set the selection again according to which line was selected before the indent
            if selected_line == selection[0]:
                if selection[3] == 0:
                    select_from = selection[2]
                else:
                    select_from = selection[2] + 1
                select_from_length = 0
                select_to = selection[0]
                select_to_length = 0
            else:
                select_from = selection[0]
                select_from_length = 0
                select_to = selection[2]
                if selection[3] == 0:
                    select_to = selection[2]
                else:
                    select_to = selection[2] + 1
                select_to_length = 0
            self.setSelection(
                select_from, select_from_length, select_to, select_to_length
            )

    def text_to_list(self, input_text: str) -> list[str]:
        """Split the input text into a list of lines on any line-end form"""
        return components.linelist.split_lines(input_text)

    def list_to_text(self, line_list: list[str]) -> str:
        """Convert a list of lines to one string joined with LF"""
        return "\n".join(line_list)

    def toggle_comment_uncomment(self) -> None:
        """Toggle commenting for the selected lines"""
        # Check if the document is a valid programming language
        if self.lexer().comment_string == None:  # type: ignore[attr-defined]
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                "Lexer '{}' has no comment abillity!".format(self.lexer().language()),
                message_type=constants.MessageType.WARNING,
            )
            return
        # Test if there is no selected text
        if (
            self.getSelection() == (-1, -1, -1, -1)
            or self.getSelection()[0] == self.getSelection()[2]
        ):
            # No selected text
            line_number = self.getCursorPosition()[0] + 1
            line_text = self.get_line(line_number)
            # Un/comment only the current line (no arguments un/comments current line)
            if line_text.lstrip().startswith(self.lexer().comment_string):  # type: ignore[attr-defined]
                self.uncomment_line()
            else:
                self.comment_line()
        else:
            # Text is selected
            start_line_number = self.getSelection()[0] + 1
            first_selected_chars = self.selectedText()[
                0 : len(
                    self.lexer().comment_string  # type: ignore[attr-defined]
                )
            ]
            end_line_number = self.getSelection()[2] + 1
            # Choose un/commenting according to the first line in selection
            if first_selected_chars == self.lexer().comment_string:  # type: ignore[attr-defined]
                self.uncomment_lines(start_line_number, end_line_number)
            else:
                self.comment_lines(start_line_number, end_line_number)

    def for_each_line(self, in_func: Callable[[str], str]) -> None:
        """Apply function 'in_func' to lines"""
        # Check that in_func is really a function
        if callable(in_func) == False:
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                "'for_each_line' argument has to be a function!",
                message_type=constants.MessageType.ERROR,
            )
            return
        # Loop through the lines and apply the function to each line
        if (
            self.getSelection() == (-1, -1, -1, -1)
            or self.getSelection()[0] == self.getSelection()[2]
        ):
            # No selected text, apply function to the every line
            try:
                new_line_list = []
                function_returns_none = False
                for line in self.line_list:  # type: ignore[union-attr]
                    new_line = in_func(line)
                    if new_line == None:
                        function_returns_none = True
                        continue
                    new_line_list.append(new_line)
                if function_returns_none == False:
                    # Assign the new list over the old one
                    self.line_list = new_line_list  # type: ignore[assignment]
            except Exception as ex:
                self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                    "'for_each_line' has an error:\n" + str(ex),
                    message_type=constants.MessageType.ERROR,
                )
                return
        else:
            # Selected text, apply function to the selected lines only
            try:
                # Get the starting and end line as 0-based bounds with an
                # exclusive end
                start_line_number = self.getSelection()[0]
                end_line_number = self.getSelection()[2] + 1
                # Apply the function to the lines
                new_line_list = []
                function_returns_none = False
                for line in self.line_list[start_line_number:end_line_number]:  # type: ignore[index]
                    new_line = in_func(line)
                    if new_line == None:
                        function_returns_none = True
                        continue
                    new_line_list.append(new_line)
                if function_returns_none == False:
                    # Assign the new list over the old one
                    self.line_list[start_line_number:end_line_number] = new_line_list  # type: ignore[index]
            except Exception as ex:
                self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                    "'for_each_line' has an error:\n" + str(ex),
                    message_type=constants.MessageType.ERROR,
                )
                return

    def remove_empty_lines(self) -> None:
        new_line_list = []
        for line in self.line_list:  # type: ignore[union-attr]
            if line.strip() != "":
                new_line_list.append(line)
        # Assign the new list over the old one
        self.line_list = new_line_list  # type: ignore[assignment]

    """
    Search and replace functions
    """

    def find_text(
        self,
        search_text: str,
        case_sensitive: bool = False,
        search_forward: bool = True,
        regular_expression: bool = False,
    ) -> bool:
        """
        (SAME AS THE QSciScintilla.find, BUT THIS RETURNS A RESULT)
        Function to find an occurance of text in the current tab of a basic widget:
            - Python reguler expressions are used, not the Scintilla built in ones
            - function executes cyclically over the scintilla document, when it reaches the end of the document
            ! THERE IS A BUG WHEN SEARCHING FOR UNICODE STRINGS, THESE ARE ALWAYS CASE SENSITIVE
        """

        def focus_entire_found_text() -> None:
            """
            Nested function for selection the entire found text
            """
            # Save the currently found text selection attributes
            position = self.getSelection()
            # Set the cursor to the beginning of the line, so that in case the
            # found string index is behind the previous cursor index, the whole
            # found text is shown!
            self.setCursorPosition(position[0], 0)
            self.setSelection(position[0], position[1], position[2], position[3])

        # Set focus to the tab that will be searched
        self._parent.setCurrentWidget(self)
        if regular_expression == True:
            # Get the absolute cursor index from line/index position
            line, index = self.getCursorPosition()
            absolute_position = self.positionFromLineIndex(line, index)
            # Compile the search expression according to the case sensitivity
            if case_sensitive == True:
                compiled_search_re = re.compile(search_text)
            else:
                compiled_search_re = re.compile(search_text, re.IGNORECASE)
            # Search based on the search direction
            if search_forward == True:
                # Regex search from the absolute position to the end for the search expression
                search_result = re.search(
                    compiled_search_re, self.text()[absolute_position:]
                )
                if search_result != None:
                    # Select the found expression
                    result_start = absolute_position + search_result.start()
                    result_end = result_start + len(search_result.group(0))
                    self.setCursorPosition(0, result_start)
                    self.setSelection(0, result_start, 0, result_end)
                    # Return successful find
                    return constants.SearchResult.FOUND  # type: ignore[return-value]
                else:
                    # Begin a new search from the top of the document
                    search_result = re.search(compiled_search_re, self.text())
                    if search_result != None:
                        # Select the found expression
                        result_start = search_result.start()
                        result_end = result_start + len(search_result.group(0))
                        self.setCursorPosition(0, result_start)
                        self.setSelection(0, result_start, 0, result_end)
                        self.main_form.display.write_to_statusbar(  # type: ignore[union-attr]
                            "Reached end of document, started from the top again!"
                        )
                        # Return cycled find
                        return constants.SearchResult.CYCLED  # type: ignore[return-value]
                    else:
                        self.main_form.display.write_to_statusbar("Text was not found!")  # type: ignore[union-attr]
                        return constants.SearchResult.NOT_FOUND  # type: ignore[return-value]
            else:
                # Move the cursor one character back when searching backard
                # to not catch the same search result again
                cursor_position = self.get_absolute_cursor_position()
                search_text = self.text()[:cursor_position]
                # Regex search from the absolute position to the end for the search expression
                search_result = [  # type: ignore[assignment]
                    m for m in re.finditer(compiled_search_re, search_text)
                ]
                if search_result != []:
                    # Select the found expression
                    result_start = search_result[-1].start()  # type: ignore[union-attr,index]
                    result_end = search_result[-1].end()  # type: ignore[union-attr,index]
                    self.setCursorPosition(0, result_start)
                    self.setSelection(0, result_start, 0, result_end)
                    # Return successful find
                    return constants.SearchResult.FOUND  # type: ignore[return-value]
                else:
                    # Begin a new search from the top of the document
                    search_result = [  # type: ignore[assignment]
                        m for m in re.finditer(compiled_search_re, self.text())
                    ]
                    if search_result != []:
                        # Select the found expression
                        result_start = search_result[-1].start()  # type: ignore[union-attr,index]
                        result_end = search_result[-1].end()  # type: ignore[union-attr,index]
                        self.setCursorPosition(0, result_start)
                        self.setSelection(0, result_start, 0, result_end)
                        self.main_form.display.write_to_statusbar(  # type: ignore[union-attr]
                            "Reached end of document, started from the top again!"
                        )
                        # Return cycled find
                        return constants.SearchResult.CYCLED  # type: ignore[return-value]
                    else:
                        self.main_form.display.write_to_statusbar("Text was not found!")  # type: ignore[union-attr]
                        return constants.SearchResult.NOT_FOUND  # type: ignore[return-value]
        else:
            # Move the cursor one character back when searching backard
            # to not catch the same search result again
            if search_forward == False:
                line, index = self.getCursorPosition()
                self.setCursorPosition(line, index - 1)
            # "findFirst" is the QScintilla function for finding text in a document
            search_result = self.findFirst(  # type: ignore[assignment]
                search_text, False, case_sensitive, False, False, forward=search_forward
            )
            if search_result == False:
                # Try to find text again from the top or at the bottom of
                # the scintilla document, depending on the search direction
                if search_forward == True:
                    s_line = 0
                    s_index = 0
                else:
                    s_line = len(self.line_list) - 1  # type: ignore[arg-type]
                    s_index = len(self.text())
                inner_result = self.findFirst(
                    search_text,
                    False,
                    case_sensitive,
                    False,
                    False,
                    forward=search_forward,
                    line=s_line,
                    index=s_index,
                )
                if inner_result == False:
                    self.main_form.display.write_to_statusbar("Text was not found!")  # type: ignore[union-attr]
                    return constants.SearchResult.NOT_FOUND  # type: ignore[return-value]
                else:
                    self.main_form.display.write_to_statusbar(  # type: ignore[union-attr]
                        "Reached end of document, started from the other end again!"
                    )
                    focus_entire_found_text()
                    # Return cycled find
                    return constants.SearchResult.CYCLED  # type: ignore[return-value]
            else:
                # Found text
                self.main_form.display.write_to_statusbar(  # type: ignore[union-attr]
                    'Found text: "' + search_text + '"'
                )
                focus_entire_found_text()
                # Return successful find
                return constants.SearchResult.FOUND  # type: ignore[return-value]

    def find_all(
        self,
        search_text: str,
        case_sensitive: bool = False,
        regular_expression: bool = False,
        text_to_bytes: bool = False,
        whole_words: bool = False,
    ) -> list[tuple[int, int, int]]:
        """Find all instances of a string and return a list of (line, index_start, index_end)"""
        # Find all instances of the search string and return the list
        matches = functions.index_strings_in_text(
            search_text,
            self.text(),
            case_sensitive,
            regular_expression,
            text_to_bytes,
            whole_words,
        )
        return matches

    def find_and_replace(
        self,
        search_text: str,
        replace_text: str,
        case_sensitive: bool = False,
        search_forward: bool = True,
        regular_expression: bool = False,
    ) -> None:
        """Find next instance of the search string and replace it with the replace string"""
        if regular_expression == True:
            # Check if expression exists in the document
            search_result = self.find_text(
                search_text, case_sensitive, search_forward, regular_expression
            )
            if search_result != constants.SearchResult.NOT_FOUND:
                if case_sensitive == True:
                    compiled_search_re = re.compile(search_text)
                else:
                    compiled_search_re = re.compile(search_text, re.IGNORECASE)
                # The search expression is already selected from the find_text function
                found_expression = self.selectedText()
                # Save the found selected text line/index information
                saved_selection = self.getSelection()
                # Replace the search expression with the replace expression
                replacement = re.sub(compiled_search_re, replace_text, found_expression)
                # Replace selected text with replace text
                self.replaceSelectedText(replacement)
                # Select the newly replaced text
                self.main_form.display.repl_display_message(replacement)  # type: ignore[union-attr]
                self.setSelection(
                    saved_selection[0],
                    saved_selection[1],
                    saved_selection[2],
                    saved_selection[1] + len(replacement),
                )
                return True  # type: ignore[return-value]
            else:
                # Search text not found
                self.main_form.display.write_to_statusbar("Text was not found!")
                return False
        else:
            # Check if string exists in the document
            search_result = self.find_text(search_text, case_sensitive)
            if search_result != constants.SearchResult.NOT_FOUND:
                # Save the found selected text line/index information
                saved_selection = self.getSelection()
                # Replace selected text with replace text
                self.replaceSelectedText(replace_text)
                # Select the newly replaced text
                self.setSelection(
                    saved_selection[0],
                    saved_selection[1],
                    saved_selection[2],
                    saved_selection[1] + len(replace_text),
                )
                return True  # type: ignore[return-value]
            else:
                # Search text not found
                self.main_form.display.write_to_statusbar("Text was not found!")
                return False

    def replace_all(
        self,
        search_text: str,
        replace_text: str,
        case_sensitive: bool = False,
        regular_expression: bool = False,
    ) -> None:
        """
        Replace all occurences of a string in a scintilla document
        """
        # Store the current cursor position
        current_position = self.getCursorPosition()
        # Move cursor to the top of the document, so all the search string instances will be found
        self.setCursorPosition(0, 0)
        # Clear all previous highlights
        self.clear_highlights()
        # Setup the indicator style, the replace indicator is 1
        self.set_indicator("replace")
        # Correct the displayed file name
        if self.save_path == None or self.save_path == "":
            file_name = self._parent.tabText(self._parent.currentIndex())
        else:
            file_name = os.path.basename(self.save_path)
        # Check if there are any instances of the search text in the document
        # based on the regular expression flag
        search_result = None
        if regular_expression == True:
            # Check case sensitivity for regular expression
            if case_sensitive == True:
                compiled_search_re = re.compile(search_text)
            else:
                compiled_search_re = re.compile(search_text, re.IGNORECASE)
            search_result = re.search(compiled_search_re, self.text())
        else:
            search_result = self.find_text(search_text, case_sensitive)  # type: ignore[assignment]
        if search_result == constants.SearchResult.NOT_FOUND:
            message = "No matches were found in '{}'!".format(file_name)
            self.main_form.display.repl_display_message(
                message, message_type=constants.MessageType.WARNING
            )
            return
        # Use the re module to replace the text
        text = self.text()
        matches, replaced_text = functions.replace_and_index(
            text,
            search_text,
            replace_text,
            case_sensitive,
            regular_expression,
        )
        # Check if there were any matches or
        # if the search and replace text were equivalent!
        if matches != None:
            # Replace the text
            self.replace_entire_text(replaced_text)
            # Matches can only be displayed for non-regex functionality
            if regular_expression == True:
                # Build the list of matches used by the highlight_raw function
                corrected_matches = []
                for i in matches:
                    index = self.positionFromLineIndex(i, 0)
                    corrected_matches.append(
                        (
                            0,
                            index,
                            0,
                            index + len(self.text(i)),
                        )
                    )
                # Display the replacements in the REPL tab
                if (
                    len(corrected_matches)
                    < settings.get("editor")["maximum_highlights"]
                ):
                    message = "{} replacements:".format(file_name)
                    self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                        message, message_type=constants.MessageType.SUCCESS
                    )
                    for match in corrected_matches:
                        line = self.lineIndexFromPosition(match[1])[0] + 1
                        index = self.lineIndexFromPosition(match[1])[1]
                        message = "    replacement made in line:{:d}".format(line)
                        self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                            message, message_type=constants.MessageType.SUCCESS
                        )
                else:
                    message = "{:d} replacements made in {}!\n".format(
                        len(corrected_matches), file_name
                    )
                    message += "Too many to list individually!"
                    self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                        message, message_type=constants.MessageType.WARNING
                    )
                # Highlight and display the line difference between the old and new texts
                self.highlight_raw(corrected_matches)  # type: ignore[arg-type]
            else:
                # Display the replacements in the REPL tab
                if len(matches) < settings.get("editor")["maximum_highlights"]:
                    message = "{} replacements:".format(file_name)
                    self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                        message, message_type=constants.MessageType.SUCCESS
                    )
                    for match in matches:
                        line = self.lineIndexFromPosition(match[1])[0] + 1
                        index = self.lineIndexFromPosition(match[1])[1]
                        message = '    replaced "{}" in line:{:d} column:{:d}'.format(
                            search_text, line, index
                        )
                        self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                            message, message_type=constants.MessageType.SUCCESS
                        )
                else:
                    message = "{:d} replacements made in {}!\n".format(
                        len(matches), file_name
                    )
                    message += "Too many to list individually!"
                    self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                        message, message_type=constants.MessageType.WARNING
                    )
                # Highlight and display the replaced text
                self.highlight_raw(matches)
            # Restore the previous cursor position
            self.setCursorPosition(current_position[0], current_position[1])
        else:
            message = "The search string and replace string are equivalent!\n"
            message += (
                "Change the search/replace string or change the case sensitivity!"
            )
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                message, message_type=constants.MessageType.ERROR
            )

    def replace_in_selection(
        self,
        search_text: str,
        replace_text: str,
        case_sensitive: bool = False,
        regular_expression: bool = False,
    ) -> None:
        """Replace all occurences of a string in the current selection in the scintilla document"""
        # Get the start and end point of the selected text
        start_line, start_index, end_line, end_index = self.getSelection()
        # Get the currently selected text and use the re module to replace the text
        selected_text = self.selectedText()
        replaced_text = functions.regex_replace_text(
            selected_text, search_text, replace_text, case_sensitive, regular_expression
        )
        # Check if any replacements were made
        if replaced_text != selected_text:
            # Put the text back into the selection space and select it again
            self.replaceSelectedText(replaced_text)
            new_end_line = start_line
            new_end_index = start_index + len(bytearray(replaced_text, "utf-8"))
            self.setSelection(start_line, start_index, new_end_line, new_end_index)
        else:
            message = "No replacements were made!"
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                message, message_type=constants.MessageType.WARNING
            )

    def replace_entire_text(self, new_text: str) -> None:
        """
        Replace the entire text of the document
        """
        # Select the entire text
        self.selectAll(True)
        # Replace the text with the new
        self.replaceSelectedText(new_text)

    def convert_case(self, uppercase: bool = False) -> None:
        """
        Convert selected text in the scintilla document into the selected case letters
        """
        # Get the start and end point of the selected text
        start_line, start_index, end_line, end_index = self.getSelection()
        # Get the currently selected text
        selected_text = self.selectedText()
        # Convert it to the selected case
        if uppercase == False:
            selected_text = selected_text.lower()
        else:
            selected_text = selected_text.upper()
        # Replace the selection with the new upercase text
        self.replaceSelectedText(selected_text)
        # Reselect the previously selected text
        self.setSelection(start_line, start_index, end_line, end_index)

    """
    Highligting functions
    """

    def highlight_text(
        self,
        highlight_text: str,
        case_sensitive: bool = False,
        regular_expression: bool = False,
    ) -> None:
        """
        Highlight all instances of the selected text with a selected colour
        """
        # Setup the indicator style, the highlight indicator will be 0
        self.set_indicator("highlight")
        # Get all instances of the text using list comprehension and the re module
        matches = self.find_all(
            highlight_text, case_sensitive, regular_expression, text_to_bytes=True
        )
        # Check if the match list is empty
        if matches:
            # Use the raw highlight function to set the highlight indicators
            self.highlight_raw(matches)
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                "{:d} matches highlighted".format(len(matches))
            )
            # Set the cursor to the first highlight (I don't like this feature)
        #            self.find_text(highlight_text, case_sensitive, True, regular_expression)
        else:
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                "No matches found!", message_type=constants.MessageType.WARNING
            )

    def highlight_raw(self, highlight_list: list[tuple[int, int, int]]) -> None:
        """
        Core highlight function that uses Scintilla messages to style indicators.
        QScintilla's fillIndicatorRange function is to slow for large numbers of
        highlights!
        INFO:   This is done using the scintilla "INDICATORS" described in the official
                scintilla API (http://www.scintilla.org/ScintillaDoc.html#Indicators)
        """
        scintilla_command = qt.QsciScintillaBase.SCI_INDICATORFILLRANGE
        for highlight in highlight_list:
            start = highlight[1]
            length = highlight[3] - highlight[1]  # type: ignore[misc]
            self.SendScintilla(scintilla_command, start, length)

    def _highlight_selected_text(
        self,
        highlight_text: str,
        case_sensitive: bool = False,
        regular_expression: bool = False,
    ) -> None:
        """
        Same as the highlight_text function, but adapted for the use
        with the __selection_changed functionality.
        """
        # Setup the indicator style, the highlight indicator will be 0
        self.set_indicator("selection")
        # Get all instances of the text using list comprehension and the re module
        matches = self.find_all(
            highlight_text,
            case_sensitive,
            regular_expression,
            text_to_bytes=True,
            whole_words=True,
        )
        # Check if the match list is empty
        if matches:
            # Use the raw highlight function to set the highlight indicators
            self.highlight_raw(matches)

    def clear_highlights(self) -> None:
        """Clear all highlighted text"""
        # Clear the highlight indicators
        self.clearIndicatorRange(
            0,
            0,
            self.lines(),
            self.lineLength(self.lines() - 1),
            self.HIGHLIGHT_INDICATOR,
        )
        # Clear the replace indicators
        self.clearIndicatorRange(
            0,
            0,
            self.lines(),
            self.lineLength(self.lines() - 1),
            self.REPLACE_INDICATOR,
        )
        # Clear the find indicators
        self.clearIndicatorRange(
            0, 0, self.lines(), self.lineLength(self.lines() - 1), self.FIND_INDICATOR
        )

    def clear_selection_highlights(self) -> None:
        # Clear the selection indicators
        self.clearIndicatorRange(
            0,
            0,
            self.lines(),
            self.lineLength(self.lines() - 1),
            self.SELECTION_INDICATOR,
        )

    def _set_indicator(self, indicator: int, fore_color: str) -> None:
        """
        Set the indicator settings
        """
        self.indicatorDefine(
            qt.QsciScintilla.IndicatorStyle.StraightBoxIndicator, indicator
        )
        self.setIndicatorForegroundColor(qt.QColor(fore_color), indicator)
        self.SendScintilla(qt.QsciScintillaBase.SCI_SETINDICATORCURRENT, indicator)

    def set_indicator(self, indicator: str) -> None:
        """
        Select the indicator that will be used for use with
        Scintilla's indicator functionality
        """
        if indicator == "highlight":
            self._set_indicator(
                self.HIGHLIGHT_INDICATOR,
                settings.get_theme()["indication"]["highlight"],
            )
        elif indicator == "selection":
            self._set_indicator(
                self.SELECTION_INDICATOR,
                settings.get_theme()["indication"]["selection"],
            )
        elif indicator == "replace":
            self._set_indicator(
                self.REPLACE_INDICATOR, settings.get_theme()["indication"]["replace"]
            )
        elif indicator == "find":
            self._set_indicator(
                self.FIND_INDICATOR, settings.get_theme()["indication"]["find"]
            )
        else:
            raise Exception("Unknown indicator: {}".format(indicator))

    """
    Various CustomEditor functions
    """

    def check_line_numbering(self, line_number: int) -> int:
        """
        Check if the line number is in the bounds of the current document
        and return the filtered line number
        """
        # Convert the line numbering from the displayed 1-to-n to the array numbering of python 0-to-n
        line_number -= 1
        # Check if the line number is below the index 0
        if line_number < 0:
            line_number = 0
        elif line_number > self.lines() - 1:
            line_number = self.lines() - 1
        return line_number

    def save_document(
        self,
        saveas: bool = False,
        encoding: str = "utf-8",
        line_ending: str | None = None,
    ) -> bool:
        """
        Save a document to a file
        """
        # The path the document had before this save (empty: untitled). Used
        # after a successful write to move this editor's watch reference to a
        # new path (first save, Save As).
        previous_path: str = self.save_path
        # ... and the name and tab text, put back if the write fails: the new
        # path is adopted before the file is written, so a failed Save As left
        # the tab claiming a file that was never created (see
        # _restore_save_location).
        previous_name: str = self.name
        previous_tab_text: str = self._own_tab_text()
        if self.save_path == "" or saveas != False:
            # Tab has an empty directory attribute or "SaveAs" was invoked, select file using the QFileDialog
            # Get the filename from the QFileDialog window
            tab_text = self._parent.tabText(self._parent.indexOf(self))
            temp_save_path = qt.QFileDialog.getSaveFileName(
                self,
                "Save File: '{}'".format(tab_text),
                os.getcwd() + self.save_path,
                "All Files(*)",
            )
            # PyQt6's getOpenFileNames returns a tuple (files_list, selected_filter),
            # so pass only the files to the function
            temp_save_path = temp_save_path[0]  # type: ignore[assignment]
            # Check if the user has selected a file
            if temp_save_path == "":
                return False
            # Replace back-slashes to forward-slashes on Windows
            if data.platform == "Windows":
                temp_save_path = functions.unixify_path(temp_save_path)
            # Save the chosen file name to the document "save_path" attribute
            self.save_path = temp_save_path  # type: ignore[assignment]
        # Set the tab name by filtering it out from the QFileDialog result
        self.name = os.path.basename(self.save_path)
        # Change the displayed name of the tab in the basic widget
        self._parent.set_tab_name(self, self.name)
        # Determine the line ending to write the file with. The buffer itself
        # always holds LF, so this is the only place where the file's own form
        # is applied.
        if line_ending == None:
            target_eol = self._target_eol
            if target_eol == None:
                target_eol = components.linelist.eol_string(
                    int(settings.get("editor")["end_of_line_mode"])
                )
        else:
            # The line ending has to be a string
            if isinstance(line_ending, str) == False:
                self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                    "Line ending has to be a string!",
                    message_type=constants.MessageType.ERROR,
                )
                self._restore_save_location(
                    previous_path, previous_name, previous_tab_text
                )
                return False
            target_eol = line_ending
        # Remember the choice for the next save of this document
        self._target_eol = target_eol
        # Normalize the buffer and convert it to the target line endings
        file_text = self._normalize_line_endings(self.text())
        if target_eol != "\n":
            file_text = file_text.replace("\n", target_eol)
        save_result = functions.write_to_file(file_text, self.save_path, encoding)

        # Check save result
        if save_result == True:
            # Saving has succeded
            self.reset_text_changed()
            self.modification_time = os.path.getmtime(self.save_path)
            # Update the lexer for the document only if the lexer is not set
            if isinstance(self.lexer(), lexers.Text):
                file_type = functions.get_file_type(self.save_path)
                self.choose_lexer(file_type)
            # Update the settings manipulator with the new file
            self.main_form.settings.update_recent_list(self.save_path)  # type: ignore[union-attr]
            # Move this editor's watch reference when the document now lives
            # at a different path (first save of an untitled document, or
            # Save As). The editor took one reference on its path when it was
            # created ('editor_initialized') and gives one back for its final
            # path when it is destroyed ('editor_deleted'), so the reference
            # on the previous path is released here.
            #
            # This used to test 'self.save_path not in monitored_files',
            # which compared the unixified path with the normalized
            # (normcase'd, backslashed) entries: on Windows it was always
            # True, so 'editor_file_saved_as' fired on every plain save, and
            # the previous path of a Save As was never released.
            if self._is_new_save_location(previous_path, self.save_path):
                data.signal_dispatcher.editor_file_saved_as.emit(self.save_path)
                tools: Any = getattr(self.main_form, "tools", None)
                if previous_path and tools is not None:
                    tools.pathwatcher_remove(previous_path)
            # Let the tree explorers refresh their VCS state: an in-place
            # overwrite changes neither the directory nor the repository
            # metadata, so nothing else would notice the edit.
            if data.signal_dispatcher is not None:
                data.signal_dispatcher.editor_file_saved.emit(self.save_path)
            return True
        else:
            # Saving has failed: the document keeps the path it had.
            self._restore_save_location(previous_path, previous_name, previous_tab_text)
            error_message = "Error while trying to write file to disk:\n"
            error_message += str(save_result)
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                error_message, message_type=constants.MessageType.ERROR
            )
            self.main_form.display.write_to_statusbar(  # type: ignore[union-attr]
                "Saving to file failed, check path and disk space!"
            )
            return False

    def _restore_save_location(
        self, previous_path: str, previous_name: str, previous_tab_text: str
    ) -> None:
        """Undo a Save As whose write did not happen.

        Puts back the path, the name and the tab text the document had before
        'save_document' adopted the path chosen in the dialog. The document
        stays modified, and its watch reference stays on the previous path.
        """
        if self.save_path == previous_path:
            return
        self.save_path = previous_path
        self.name = previous_name
        index_of: Any = getattr(self._parent, "indexOf", None)
        set_text: Any = getattr(self._parent, "setTabText", None)
        index: int = index_of(self) if index_of is not None else -1
        if index != -1 and set_text is not None:
            set_text(index, previous_tab_text)

    def _own_tab_text(self) -> str:
        """This editor's tab text ("" when its parent is no tab widget)."""
        index_of: Any = getattr(self._parent, "indexOf", None)
        tab_text: Any = getattr(self._parent, "tabText", None)
        if index_of is None or tab_text is None:
            return ""
        index: int = index_of(self)
        return tab_text(index) if index != -1 else ""

    @staticmethod
    def _is_new_save_location(previous_path: str, current_path: str) -> bool:
        """True if a save wrote the document somewhere other than before.

        Compares normalized paths, so a Save As onto the same file under a
        different spelling ('C:/a.txt' vs 'c:\\A.TXT' on Windows) is not a
        new location.
        """
        if not current_path:
            return False
        if not previous_path:
            return True
        return functions.normalize_path(previous_path) != functions.normalize_path(
            current_path
        )

    def refresh_lexer(self) -> None:
        """
        Refresh the current lexer (used by themes)
        """
        self.set_theme(settings.get_theme())
        self.lexer().set_theme(settings.get_theme())  # type: ignore[attr-defined]

    def choose_lexer(self, file_type: str) -> None:
        """
        Choose the lexer from the file type parameter for the scintilla document
        """
        # Set the lexer for syntax highlighting according to file type
        self.current_file_type, lexer = lexers.get_lexer_from_file_type(file_type)
        # Check if a lexer was chosen
        if lexer is not None:
            self.set_lexer(lexer, file_type)
        else:
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                "Error while setting the lexer!",
                message_type=constants.MessageType.ERROR,
            )

    def clear_lexer(self) -> None:
        """
        Remove the lexer from the editor
        """
        if self.lexer() != None:
            self.lexer().deleteLater()
            self.lexer().setParent(None)
            self.setLexer(None)

    def set_lexer(self, lexer: qt.QsciLexer, file_type: str) -> None:
        """
        Function that actually sets the lexer
        """
        # First clear the lexer
        self.clear_lexer()
        # Save the current file type to a string
        self.current_file_type = file_type.upper()
        # Set the lexer default font family
        lexer.setDefaultFont(settings.get_editor_font())
        # Set the comment options
        result = lexers.get_comment_style_for_lexer(lexer)
        lexer.open_close_comment_style = result[0]  # type: ignore[attr-defined]
        lexer.comment_string = result[1]  # type: ignore[attr-defined]
        lexer.end_comment_string = result[2]  # type: ignore[attr-defined]
        # Set indentation style
        lexer.setAutoIndentStyle(
            qt.QsciScintilla.AiOpening or qt.QsciScintilla.AiOpening
        )
        # Set the lexer for the current scintilla document
        lexer.setParent(self)
        self.setLexer(lexer)
        # Reset the brace matching color
        self.reset_brace_matching()
        # Change the font style of comments so that they are the same as the default scintilla text
        # This is done using the low-level API function "SendScintilla" that is documented here:
        #     http://pyqt.sourceforge.net/Docs/QScintilla2/classQsciScintillaBase.html
        # With it you can invoke C functions documented here: http://www.scintilla.org/ScintillaDoc.html
        self.SendScintilla(
            qt.QsciScintillaBase.SCI_STYLESETFONT,
            1,
            settings.get("current_editor_font_name").encode("utf-8"),
        )
        # Enable code folding for the file type
        self.setFolding(qt.QsciScintilla.FoldStyle.PlainFoldStyle)
        # Get the icon according to the file type
        self.current_icon = functions.get_language_file_icon(file_type)
        # Update the icon on the parent basic widget
        self.internals.update_icon(self)  # type: ignore[union-attr]
        # Set the theme
        self.set_theme(settings.get_theme())
        # Update corner icons
        self.internals.update_corner_button_icon(  # type: ignore[union-attr]
            self.current_icon, index=self._lexer_button_index
        )
        self.internals.update_icon(self)  # type: ignore[union-attr]
        # Check for special lexer functionality
        qt.QTimer.singleShot(10, self.__check_special_lexer_functionality)

    def __check_special_lexer_functionality(self) -> None:
        if isinstance(self.lexer(), lexers.nim.Nim):
            pass

    def reset_brace_matching(self) -> None:
        # Reset the brace matching color
        self.setBraceMatching(qt.QsciScintilla.BraceMatch.SloppyBraceMatch)

    #        self.setMatchedBraceBackgroundColor(qt.QColor(settings.get("editor")['brace_color']))
    #        self.setMatchedBraceForegroundColor(settings.get_theme()["fonts"]["default"]["color"])

    def clear_editor(self) -> None:
        """Clear the text from the scintilla document"""
        self.SendScintilla(qt.QsciScintillaBase.SCI_CLEARALL)

    def tabs_to_spaces(self) -> None:
        """Convert all tab(\t) characters to spaces"""
        spaces = " " * settings.get("editor")["tab_width"]
        self.setText(self.text().replace("\t", spaces))

    def undo_all(self) -> None:
        """Repeat undo until there is something to undo"""
        while self.isUndoAvailable() == True:
            self.undo()

    def redo_all(self) -> None:
        """Repeat redo until there is something to redo"""
        while self.isRedoAvailable() == True:
            self.redo()

    def update_margin(self) -> None:
        """
        Update margin width according to the number of lines in the document
        """
        line_count = self.lines()
        # Set margin width
        self.setMarginWidth(0, str(line_count) + "0")

    def edge_marker_show(self) -> None:
        """Show the marker at the specified column number"""
        # Set the marker color to blue
        marker_color = settings.get("editor")["edge_marker_color"]
        # Set the column number where the marker will be shown
        marker_column = settings.get("editor")["edge_marker_column"]
        # Set the marker options
        self.setEdgeColor(qt.QColor(marker_color))
        self.setEdgeColumn(marker_column)
        self.setEdgeMode(qt.QsciScintilla.EdgeMode.EdgeLine)

    def edge_marker_hide(self) -> None:
        """Hide the column marker"""
        self.setEdgeMode(qt.QsciScintilla.EdgeMode.EdgeNone)

    def edge_marker_toggle(self) -> None:
        """Toggle edge marker display"""
        if self.edgeMode() == qt.QsciScintilla.EdgeMode.EdgeNone:
            self.edge_marker_show()
        else:
            self.edge_marker_hide()

    def reset_text_changed(self) -> None:
        self.update_document_modification_time()

        # Reset text changed indication
        self._parent.reset_text_changed(self._parent.indexOf(self))

    def update_document_modification_time(self) -> None:
        if self.save_path is None:
            return
        # Store the modification time, and the size next to it: together they
        # let 'Tools._change_already_known' skip the watcher echo of a save
        # without re-reading the whole file.
        info: os.stat_result = os.stat(self.save_path)
        self.modification_time = info.st_mtime
        self.modification_size = info.st_size

    @staticmethod
    def _normalize_line_endings(text: str) -> str:
        """Normalize CRLF/CR line endings to LF for content comparison."""
        return text.replace("\r\n", "\n").replace("\r", "\n")

    def update_target_eol(self, file_with_path: str) -> None:
        """Set the line ending used when this document is written to disk from
        the file's actual line endings.

        A file without any line ends keeps the current choice; with no previous
        choice either the "end_of_line_mode" setting is used as the fallback.
        """
        detected = functions.detect_file_eol(file_with_path)
        if detected is not None:
            self._target_eol = detected
        elif self._target_eol is None:
            self._target_eol = components.linelist.eol_string(
                int(settings.get("editor")["end_of_line_mode"])
            )

    def _apply_reload_diff(self, new_text: str) -> None:
        """Apply only the changed hunks of new_text to the document.

        Compared to a whole-text replace this keeps the undo history and the
        caret of the unchanged content intact. Line endings are normalized for
        the comparison, then the whole document is converted to the current EOL
        mode afterwards, so no mixed line endings remain.
        """
        old_norm = self._normalize_line_endings(self.text()).splitlines(True)
        new_norm = self._normalize_line_endings(new_text).splitlines(True)
        matcher = difflib.SequenceMatcher(None, old_norm, new_norm)
        # Group all reload edits into a single undo step so that Ctrl+Z undoes
        # the whole external change at once, not hunk by hunk.
        self.SendScintilla(self.SCI_BEGINUNDOACTION)
        try:
            # Apply bottom-up so earlier line indices stay valid.
            for opcode in reversed(matcher.get_opcodes()):
                tag, i1, i2, j1, j2 = opcode
                if tag == "equal":
                    continue
                self.setSelection(i1, 0, i2, 0)
                self.removeSelectedText()
                new_block = "".join(new_norm[j1:j2])
                if new_block:
                    self.setCursorPosition(i1, 0)
                    self.insert(new_block)
            # Convert the document to the current EOL mode so the reloaded
            # hunks do not leave mixed line endings behind. This is inside the
            # undo group so the whole reload is one undoable step.
            self.convertEols(self.eolMode())
        finally:
            self.SendScintilla(self.SCI_ENDUNDOACTION)

    def reload_file(self) -> None:
        """
        Reload current document from disk
        """
        # Check if file was loaded from or saved to disk
        if self.save_path == "":
            self.main_form.display.write_to_statusbar(  # type: ignore[union-attr]
                "Document has no file on disk!", 3000
            )
            return
        # Take the file's mtime *before* reading it, and record exactly this
        # value in every branch below. It describes the text that is about to
        # be read. The mtime used to be taken again at the end, after the
        # "Reload anyway?" dialog: a change made while the dialog was open
        # then got the newer mtime recorded against the older text that was
        # applied, so neither the mtime poll nor the watcher (see
        # 'Tools._change_already_known') ever reloaded it. If the file changes
        # between this stat and the read below, the newer text is read under
        # the older mtime, and the next poll merely re-reads identical text.
        disk_mtime: float | None
        disk_size: int | None
        try:
            disk_info: os.stat_result = os.stat(self.save_path)
            disk_mtime = disk_info.st_mtime
            disk_size = disk_info.st_size
        except OSError:
            disk_mtime = None
            disk_size = None
        # Open the file and read the contents
        try:
            disk_file_text = functions.read_file_to_string(self.save_path)
        except (OSError, UnicodeError, ValueError) as error:
            # P2-4 fix (Autor: OpenCode / Big Pickle): only file/decoding
            # failures mean "cannot reload"; other exceptions must not be
            # swallowed behind a generic status message.
            print(
                f"ExCo: cannot reload '{self.save_path}': {error}",
                file=sys.stderr,
            )
            self.main_form.display.write_to_statusbar("Error reloading file!", 3000)  # type: ignore[union-attr]
            return
        if disk_file_text is None:
            self.main_form.display.write_to_statusbar("Error reading file!", 3000)  # type: ignore[union-attr]
            return
        # Pick up the file's line endings first, so even a change that only
        # touches line endings (nothing to reload below) is remembered for the
        # next save.
        self.update_target_eol(self.save_path)
        # If the disk content is identical to the editor content there is
        # nothing to reload (this also covers reloads triggered by our own
        # save, and avoids destroying the undo history for no reason).
        # Compare with normalized line endings so that identical content that
        # only differs in CRLF/LF does not trigger a (harmful) full reload.
        if self._normalize_line_endings(disk_file_text) == self._normalize_line_endings(
            self.text()
        ):
            if disk_mtime is not None:
                self.modification_time = disk_mtime
                self.modification_size = disk_size
            return
        # Check the file status
        if self.save_status == constants.FileStatus.MODIFIED:
            # Display the close notification
            reload_message = (
                "Document '"
                + self.name
                + "' has been modified!\nReload it from disk anyway?"
            )
            reply = YesNoDialog.question(reload_message)
            if reply == constants.DialogResult.No.value:
                # Cancel tab file reloading. Acknowledge the version the user
                # was asked about so the mtime-based poller does not re-prompt
                # on every tick; a change made while the dialog was open has a
                # different mtime and is offered again.
                if disk_mtime is not None:
                    self.modification_time = disk_mtime
                    self.modification_size = disk_size
                return
        # Check if the name of the document is valid
        if self.name == "" or self.name is None:
            return
        # Save the current cursor position
        temp_position = self.getCursorPosition()
        first_visible_line = self.firstVisibleLine()
        # Reload the file by applying only the changed parts. This preserves
        # the undo history and caret position of the unchanged content.
        self._apply_reload_diff(disk_file_text)
        # Restore saved cursor position
        self.setCursorPosition(temp_position[0], temp_position[1])
        self.setFirstVisibleLine(first_visible_line)
        # Reset text changed indication. 'reset_text_changed' stores a fresh
        # mtime, so put back the one that belongs to the applied text.
        self.reset_text_changed()
        if disk_mtime is not None:
            self.modification_time = disk_mtime
            self.modification_size = disk_size

    def copy(self) -> None:
        super().copy()
        selected_text = self.selectedText()
        if selected_text:
            cb = data.application.clipboard()
            cb.clear(mode=cb.Mode.Clipboard)
            cb.setText(selected_text, mode=cb.Mode.Clipboard)

    # The annotation is a string because it names the class being defined.
    # Unquoted, it only worked on Python 3.14+ (lazy annotations, PEP 649);
    # Python 3.10-3.13 evaluate it when the 'def' runs, before 'CustomEditor'
    # exists, so importing this module raised NameError, contradicting the
    # documented "Python 3.10 or higher".
    def copy_self(self, new_editor: "CustomEditor | None") -> None:
        """Copy everything needed from self to the destination editor"""
        if new_editor is None:
            return
        # Copy all of the settings
        lexer_copy = self.lexer().__class__(new_editor)
        new_editor.set_lexer(lexer_copy, self.current_file_type)
        new_editor.setText(self.text())
        new_editor._target_eol = self._target_eol

    def toggle_wordwrap(self) -> None:
        """
        Toggle word wrap on/off.
        Wrap modes:
            qt.QsciScintilla.WrapMode.WrapNone - Lines are not wrapped.
            qt.QsciScintilla.WrapMode.WrapWord - Lines are wrapped at word boundaries.
            qt.QsciScintilla.WrapMode.WrapCharacter - Lines are wrapped at character boundaries.
            qt.QsciScintilla.WrapMode.WrapWhitespace - Lines are wrapped at whitespace boundaries.
        Wrap visual flags:
            qt.QsciScintilla.WrapVisualFlag.WrapFlagNone - No wrap flag is displayed.
            qt.QsciScintilla.WrapVisualFlag.WrapFlagByText - A wrap flag is displayed by the text.
            qt.QsciScintilla.WrapVisualFlag.WrapFlagByBorder - A wrap flag is displayed by the border.
            qt.QsciScintilla.WrapVisualFlag.WrapFlagInMargin - A wrap flag is displayed in the line number margin.
        Wrap indentation:
            qt.QsciScintilla.WrapIndentMode.WrapIndentFixed - Wrapped sub-lines are indented by the amount set by setWrapVisualFlags().
            qt.QsciScintilla.WrapIndentMode.WrapIndentSame - Wrapped sub-lines are indented by the same amount as the first sub-line.
            qt.QsciScintilla.WrapIndentMode.WrapIndentIndented - Wrapped sub-lines are indented by the same amount as the first sub-line plus one more level of indentation.
        """
        if self.wrapMode() == qt.QsciScintilla.WrapMode.WrapNone:
            self.setWrapMode(qt.QsciScintilla.WrapMode.WrapWord)
            self.setWrapVisualFlags(qt.QsciScintilla.WrapVisualFlag.WrapFlagByText)
            self.setWrapIndentMode(qt.QsciScintilla.WrapIndentMode.WrapIndentSame)
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                "Line wrapping ON", message_type=constants.MessageType.WARNING
            )
        else:
            self.setWrapMode(qt.QsciScintilla.WrapMode.WrapNone)
            self.setWrapVisualFlags(qt.QsciScintilla.WrapVisualFlag.WrapFlagNone)
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                "Line wrapping OFF", message_type=constants.MessageType.WARNING
            )

    def toggle_line_endings(self) -> None:
        """Set the visibility of the End-Of-Line character"""
        if self.eolVisibility() is True:
            self.setEolVisibility(False)
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                "EOL characters hidden", message_type=constants.MessageType.WARNING
            )
        else:
            self.setEolVisibility(True)
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                "EOL characters shown", message_type=constants.MessageType.WARNING
            )

    def set_cursor_line_visibility(self, new_state: bool) -> None:
        self.setCaretLineVisible(new_state)
        if new_state is True:
            if "cursor-line-background" not in settings.get_theme():
                self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                    "'cursor-line-background' color is not defined in the current theme!",
                    message_type=constants.MessageType.ERROR,
                )
            else:
                self.setCaretLineBackgroundColor(
                    qt.QColor(settings.get_theme()["cursor-line-background"])
                )

    def toggle_cursor_line_highlighting(self) -> None:
        new_state = bool(not self.SendScintilla(self.SCI_GETCARETLINEVISIBLE))
        self.set_cursor_line_visibility(new_state)
        if new_state is True:
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                "Cursor line highlighted", message_type=constants.MessageType.WARNING
            )
        else:
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                "Cursor line not highlighted",
                message_type=constants.MessageType.WARNING,
            )

    """
    CustomEditor autocompletion functions
    """

    def init_autocompletions(self, new_autocompletions: list = []) -> None:
        """Set the initial autocompletion functionality for the document"""
        self.autocompletion_disable()

    autocompletions_connected = False

    def autocompletion_enable(self, new_autocompletions: list = []) -> None:
        """Function for enabling the CustomEditor autocompletions"""
        # Set how many characters must be typed for the autocompletion popup to appear
        self.setAutoCompletionThreshold(1)
        # Set the source from where the autocompletions will be fetched
        self.setAutoCompletionSource(qt.QsciScintilla.AutoCompletionSource.AcsDocument)
        # Set autocompletion case sensitivity
        self.setAutoCompletionCaseSensitivity(False)
        # Correct autocompletion behaviour to select
        # the documents word case style instead of the
        # autocompletion's list's.
        if not self.autocompletions_connected:
            self.autocompletions_connected = True
            self.SCN_AUTOCCOMPLETED.connect(self._correct_autocompletion)

    splitter = re.compile(r"(\{\.|\.\}|\#|\'|\"\"\"|\n|\s+|\w+|\W)")

    def _correct_autocompletion(self, *args: Any) -> None:
        word, from_index, to_index, length = args
        word = word.decode("utf-8")
        current_line = self.getCursorPosition()[0]
        line = self.line_list[current_line]  # type: ignore[index]
        for token in self.splitter.findall(self.text()):
            if token.lower() == word.lower():
                self.line_list[current_line] = token.join(line.rsplit(word, 1))  # type: ignore[index]
                self.setCursorPosition(current_line, len(self.line_list[current_line]))  # type: ignore[index]
                break

    def autocompletion_disable(self) -> None:
        """Disable the CustomEditor autocompletions"""
        self.setAutoCompletionSource(qt.QsciScintilla.AutoCompletionSource.AcsNone)

    def set_autocompletion(self, state: bool) -> None:
        if state:
            self.autocompletion_enable()
        else:
            self.autocompletion_disable()

    def autocompletion_toggle(self) -> None:
        """Enable/disable autocompletions for the CustomEditor"""
        # Initilize the document name for displaying
        if self.save_path is None or self.save_path == "":
            document_name = self._parent.tabText(self._parent.currentIndex())
        else:
            document_name = os.path.basename(self.save_path)
        # Check the autocompletion source
        if (
            self.autoCompletionSource()
            == qt.QsciScintilla.AutoCompletionSource.AcsDocument
        ):
            self.autocompletion_disable()
            message = "Autocompletions DISABLED in {}".format(document_name)
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                message, message_type=constants.MessageType.WARNING
            )
            self.main_form.display.write_to_statusbar("Autocompletions DISABLED")  # type: ignore[union-attr]
        else:
            self.autocompletion_enable()
            message = "Autocompletions ENABLED in {}".format(document_name)
            self.main_form.display.repl_display_message(  # type: ignore[union-attr]
                message, message_type=constants.MessageType.SUCCESS
            )
            self.main_form.display.write_to_statusbar("Autocompletions ENABLED")  # type: ignore[union-attr]

    def set_wordwrap(self, state: bool) -> None:
        """
        Wrap modes:
            qt.QsciScintilla.WrapMode.WrapNone - Lines are not wrapped.
            qt.QsciScintilla.WrapMode.WrapWord - Lines are wrapped at word boundaries.
            qt.QsciScintilla.WrapMode.WrapCharacter - Lines are wrapped at character boundaries.
            qt.QsciScintilla.WrapMode.WrapWhitespace - Lines are wrapped at whitespace boundaries.
        Wrap visual flags:
            qt.QsciScintilla.WrapVisualFlag.WrapFlagNone - No wrap flag is displayed.
            qt.QsciScintilla.WrapVisualFlag.WrapFlagByText - A wrap flag is displayed by the text.
            qt.QsciScintilla.WrapVisualFlag.WrapFlagByBorder - A wrap flag is displayed by the border.
            qt.QsciScintilla.WrapVisualFlag.WrapFlagInMargin - A wrap flag is displayed in the line number margin.
        Wrap indentation:
            qt.QsciScintilla.WrapIndentMode.WrapIndentFixed - Wrapped sub-lines are indented by the amount set by setWrapVisualFlags().
            qt.QsciScintilla.WrapIndentMode.WrapIndentSame - Wrapped sub-lines are indented by the same amount as the first sub-line.
            qt.QsciScintilla.WrapIndentMode.WrapIndentIndented - Wrapped sub-lines are indented by the same amount as the first sub-line plus one more level of indentation.
        """
        if state:
            self.setWrapMode(qt.QsciScintilla.WrapMode.WrapWord)
            self.setWrapVisualFlags(qt.QsciScintilla.WrapVisualFlag.WrapFlagByText)
            self.setWrapIndentMode(qt.QsciScintilla.WrapIndentMode.WrapIndentSame)
        else:
            self.setWrapMode(qt.QsciScintilla.WrapMode.WrapNone)
            self.setWrapVisualFlags(qt.QsciScintilla.WrapVisualFlag.WrapFlagNone)


class Bookmarks:
    """
    Bookmark functionality
    """

    def __init__(self, parent: CustomEditor) -> None:
        """
        Initialization of the Editing object instance
        """
        # Get the reference to the MainWindow parent object instance
        self._parent = parent

    def toggle(self) -> None:
        """
        Add/Remove a bookmark at the current line
        """
        # Get the cursor line position
        current_line = self._parent.getCursorPosition()[0] + 1
        # Toggle the bookmark
        self.toggle_at_line(current_line)

    def toggle_at_line(self, line: int) -> None:
        """
        Toggle a bookmarks at the specified line
        (Line indexing has to be 1..lines)
        """
        # MarkerAdd function needs the standard line indexing
        scintilla_line = line - 1
        # Check if the line is already bookmarked
        bookmarks: Any = self._parent.main_form.bookmarks  # type: ignore[union-attr]
        if bookmarks.check(self._parent, line) is None:
            new_marker_index = bookmarks.add(self._parent, line)
            if new_marker_index is not None:
                handle = self._parent.markerAdd(
                    scintilla_line, self._parent.bookmark_marker
                )
                self._parent.main_form.bookmarks.marks[new_marker_index]["handle"] = (  # type: ignore[union-attr]
                    handle
                )
        else:
            self._parent.main_form.bookmarks.remove_by_reference(self._parent, line)  # type: ignore[union-attr]
            self._parent.markerDelete(scintilla_line, self._parent.bookmark_marker)

    def add_marker_at_line(self, line: int) -> int:
        # MarkerAdd function needs the standard line indexing
        scintilla_line = line - 1
        handle = self._parent.markerAdd(scintilla_line, self._parent.bookmark_marker)
        return handle

    def remove_marker_at_line(self, line: int) -> None:
        # MarkerAdd function needs the standard line indexing
        scintilla_line = line - 1
        self._parent.markerDelete(scintilla_line, self._parent.bookmark_marker)


class Keyboard:
    """
    Keyboard command assignment, ...
    Relevant Scintilla items:
        SCI_ASSIGNCMDKEY(int keyDefinition, int sciCommand)
        SCI_CLEARCMDKEY(int keyDefinition)
        SCI_CLEARALLCMDKEYS
        SCI_NULL
    """

    _parent = None
    # GNU/Linux and Windows bindings copied from Scintila source 'KeyMap.cxx'
    bindings = None
    scintilla_keys = None
    valid_modifiers = None

    def init_bindings(self) -> None:
        self.bindings = {
            "Down": qt.QsciScintillaBase.SCI_LINEDOWN,
            "Down+Shift": qt.QsciScintillaBase.SCI_LINEDOWNEXTEND,
            "Down+Ctrl": qt.QsciScintillaBase.SCI_LINESCROLLDOWN,
            "Down+Alt+Shift": qt.QsciScintillaBase.SCI_LINEDOWNRECTEXTEND,
            "Up": qt.QsciScintillaBase.SCI_LINEUP,
            "Up+Shift": qt.QsciScintillaBase.SCI_LINEUPEXTEND,
            "Up+Ctrl": qt.QsciScintillaBase.SCI_LINESCROLLUP,
            "Up+Alt+Shift": qt.QsciScintillaBase.SCI_LINEUPRECTEXTEND,
            "[+Ctrl": qt.QsciScintillaBase.SCI_PARAUP,
            "[+Ctrl+Shift": qt.QsciScintillaBase.SCI_PARAUPEXTEND,
            "]+Ctrl": qt.QsciScintillaBase.SCI_PARADOWN,
            "]+Ctrl+Shift": qt.QsciScintillaBase.SCI_PARADOWNEXTEND,
            "Left": qt.QsciScintillaBase.SCI_CHARLEFT,
            "Left+Shift": qt.QsciScintillaBase.SCI_CHARLEFTEXTEND,
            "Left+Ctrl": qt.QsciScintillaBase.SCI_WORDLEFT,
            "Left+Shift+Ctrl": qt.QsciScintillaBase.SCI_WORDLEFTEXTEND,
            "Left+Alt+Shift": qt.QsciScintillaBase.SCI_CHARLEFTRECTEXTEND,
            "Right": qt.QsciScintillaBase.SCI_CHARRIGHT,
            "Right+Shift": qt.QsciScintillaBase.SCI_CHARRIGHTEXTEND,
            "Right+Ctrl": qt.QsciScintillaBase.SCI_WORDRIGHT,
            "Right+Shift+Ctrl": qt.QsciScintillaBase.SCI_WORDRIGHTEXTEND,
            "Right+Alt+Shift": qt.QsciScintillaBase.SCI_CHARRIGHTRECTEXTEND,
            "/+Ctrl": qt.QsciScintillaBase.SCI_WORDPARTLEFT,
            "/+Ctrl+Shift": qt.QsciScintillaBase.SCI_WORDPARTLEFTEXTEND,
            "\\+Ctrl": qt.QsciScintillaBase.SCI_WORDPARTRIGHT,
            "\\+Ctrl+Shift": qt.QsciScintillaBase.SCI_WORDPARTRIGHTEXTEND,
            "Home": qt.QsciScintillaBase.SCI_VCHOME,
            "Home+Shift": qt.QsciScintillaBase.SCI_VCHOMEEXTEND,
            settings.get("keyboard-shortcuts")["editor"][
                "go_to_start"
            ]: qt.QsciScintillaBase.SCI_DOCUMENTSTART,
            settings.get("keyboard-shortcuts")["editor"][
                "select_to_start"
            ]: qt.QsciScintillaBase.SCI_DOCUMENTSTARTEXTEND,
            "Home+Alt": qt.QsciScintillaBase.SCI_HOMEDISPLAY,
            "Home+Alt+Shift": qt.QsciScintillaBase.SCI_VCHOMERECTEXTEND,
            "End": qt.QsciScintillaBase.SCI_LINEEND,
            "End+Shift": qt.QsciScintillaBase.SCI_LINEENDEXTEND,
            settings.get("keyboard-shortcuts")["editor"][
                "go_to_end"
            ]: qt.QsciScintillaBase.SCI_DOCUMENTEND,
            settings.get("keyboard-shortcuts")["editor"][
                "select_to_end"
            ]: qt.QsciScintillaBase.SCI_DOCUMENTENDEXTEND,
            "End+Alt": qt.QsciScintillaBase.SCI_LINEENDDISPLAY,
            "End+Alt+Shift": qt.QsciScintillaBase.SCI_LINEENDRECTEXTEND,
            settings.get("keyboard-shortcuts")["editor"][
                "scroll_up"
            ]: qt.QsciScintillaBase.SCI_PAGEUP,
            settings.get("keyboard-shortcuts")["editor"][
                "select_page_up"
            ]: qt.QsciScintillaBase.SCI_PAGEUPEXTEND,
            "PageUp+Alt+Shift": qt.QsciScintillaBase.SCI_PAGEUPRECTEXTEND,
            settings.get("keyboard-shortcuts")["editor"][
                "scroll_down"
            ]: qt.QsciScintillaBase.SCI_PAGEDOWN,
            settings.get("keyboard-shortcuts")["editor"][
                "select_page_down"
            ]: qt.QsciScintillaBase.SCI_PAGEDOWNEXTEND,
            "PageDown+Alt+Shift": qt.QsciScintillaBase.SCI_PAGEDOWNRECTEXTEND,
            "Delete": qt.QsciScintillaBase.SCI_CLEAR,
            "Delete+Shift": qt.QsciScintillaBase.SCI_CUT,
            settings.get("keyboard-shortcuts")["editor"][
                "delete_end_of_word"
            ]: qt.QsciScintillaBase.SCI_DELWORDRIGHT,
            settings.get("keyboard-shortcuts")["editor"][
                "delete_end_of_line"
            ]: qt.QsciScintillaBase.SCI_DELLINERIGHT,
            "Insert": qt.QsciScintillaBase.SCI_EDITTOGGLEOVERTYPE,
            "Insert+Shift": qt.QsciScintillaBase.SCI_PASTE,
            "Insert+Ctrl": qt.QsciScintillaBase.SCI_COPY,
            "Escape": qt.QsciScintillaBase.SCI_CANCEL,
            "Backspace": qt.QsciScintillaBase.SCI_DELETEBACK,
            "Backspace+Shift": qt.QsciScintillaBase.SCI_DELETEBACK,
            settings.get("keyboard-shortcuts")["editor"][
                "delete_start_of_word"
            ]: qt.QsciScintillaBase.SCI_DELWORDLEFT,
            "Backspace+Alt": qt.QsciScintillaBase.SCI_UNDO,
            settings.get("keyboard-shortcuts")["editor"][
                "delete_start_of_line"
            ]: qt.QsciScintillaBase.SCI_DELLINELEFT,
            settings.get("keyboard-shortcuts")["editor"][
                "undo"
            ]: qt.QsciScintillaBase.SCI_UNDO,
            settings.get("keyboard-shortcuts")["editor"][
                "redo"
            ]: qt.QsciScintillaBase.SCI_REDO,
            settings.get("keyboard-shortcuts")["editor"][
                "cut"
            ]: qt.QsciScintillaBase.SCI_CUT,
            settings.get("keyboard-shortcuts")["editor"][
                "copy"
            ]: qt.QsciScintillaBase.SCI_COPY,
            settings.get("keyboard-shortcuts")["editor"][
                "paste"
            ]: qt.QsciScintillaBase.SCI_PASTE,
            settings.get("keyboard-shortcuts")["editor"][
                "select_all"
            ]: qt.QsciScintillaBase.SCI_SELECTALL,
            settings.get("keyboard-shortcuts")["editor"][
                "indent"
            ]: qt.QsciScintillaBase.SCI_TAB,
            settings.get("keyboard-shortcuts")["editor"][
                "unindent"
            ]: qt.QsciScintillaBase.SCI_BACKTAB,
            "Return": qt.QsciScintillaBase.SCI_NEWLINE,
            "Return+Shift": qt.QsciScintillaBase.SCI_NEWLINE,
            "Add+Ctrl": qt.QsciScintillaBase.SCI_ZOOMIN,
            "Subtract+Ctrl": qt.QsciScintillaBase.SCI_ZOOMOUT,
            "Divide+Ctrl": qt.QsciScintillaBase.SCI_SETZOOM,
            settings.get("keyboard-shortcuts")["editor"][
                "line_cut"
            ]: qt.QsciScintillaBase.SCI_LINECUT,
            settings.get("keyboard-shortcuts")["editor"][
                "line_delete"
            ]: qt.QsciScintillaBase.SCI_LINEDELETE,
            settings.get("keyboard-shortcuts")["editor"][
                "line_copy"
            ]: qt.QsciScintillaBase.SCI_LINECOPY,
            settings.get("keyboard-shortcuts")["editor"][
                "line_transpose"
            ]: qt.QsciScintillaBase.SCI_LINETRANSPOSE,
            settings.get("keyboard-shortcuts")["editor"][
                "line_selection_duplicate"
            ]: qt.QsciScintillaBase.SCI_SELECTIONDUPLICATE,
            "U+Ctrl": qt.QsciScintillaBase.SCI_LOWERCASE,
            "U+Ctrl+Shift": qt.QsciScintillaBase.SCI_UPPERCASE,
        }
        self.scintilla_keys = {
            "down": qt.QsciScintillaBase.SCK_DOWN,
            "up": qt.QsciScintillaBase.SCK_UP,
            "left": qt.QsciScintillaBase.SCK_LEFT,
            "right": qt.QsciScintillaBase.SCK_RIGHT,
            "home": qt.QsciScintillaBase.SCK_HOME,
            "end": qt.QsciScintillaBase.SCK_END,
            "pageup": qt.QsciScintillaBase.SCK_PRIOR,
            "pagedown": qt.QsciScintillaBase.SCK_NEXT,
            "delete": qt.QsciScintillaBase.SCK_DELETE,
            "insert": qt.QsciScintillaBase.SCK_INSERT,
            "escape": qt.QsciScintillaBase.SCK_ESCAPE,
            "backspace": qt.QsciScintillaBase.SCK_BACK,
            "tab": qt.QsciScintillaBase.SCK_TAB,
            "return": qt.QsciScintillaBase.SCK_RETURN,
            "add": qt.QsciScintillaBase.SCK_ADD,
            "subtract": qt.QsciScintillaBase.SCK_SUBTRACT,
            "divide": qt.QsciScintillaBase.SCK_DIVIDE,
            "win": qt.QsciScintillaBase.SCK_WIN,
            "rwin": qt.QsciScintillaBase.SCK_RWIN,
            "menu": qt.QsciScintillaBase.SCK_MENU,
        }
        self.valid_modifiers = [
            qt.QsciScintillaBase.SCMOD_NORM,
            qt.QsciScintillaBase.SCMOD_SHIFT,
            qt.QsciScintillaBase.SCMOD_CTRL,
            qt.QsciScintillaBase.SCMOD_ALT,
            qt.QsciScintillaBase.SCMOD_SUPER,
            qt.QsciScintillaBase.SCMOD_META,
        ]

    def __init__(self, parent: CustomEditor) -> None:
        """
        Initialization of the Keyboard object instance
        """
        # Get the reference to the MainWindow parent object instance
        self._parent = parent
        # Assign keyboard commands
        self.init_bindings()
        self.clear_all_keys()
        bindings = self.bindings
        set_key_combination = self.set_key_combination
        for keys in bindings:  # type: ignore[union-attr]
            set_key_combination(keys, bindings[keys])  # type: ignore[index]

    def _parse_key_string(self, key_string: str) -> int:
        """
        Parse a '+' delimited string for a key combination
        """
        split_keys = key_string.replace(" ", "").lower().split("+")
        # Check for to many keys in binding
        if len(split_keys) > 4:
            raise ValueError("Too many items in key string!")
        # Parse the items
        modifiers = []
        key_combination = 0
        if "ctrl" in split_keys:
            modifiers.append(qt.QsciScintillaBase.SCMOD_CTRL)
            split_keys.remove("ctrl")
        if "alt" in split_keys:
            modifiers.append(qt.QsciScintillaBase.SCMOD_ALT)
            split_keys.remove("alt")
        if "shift" in split_keys:
            modifiers.append(qt.QsciScintillaBase.SCMOD_SHIFT)
            split_keys.remove("shift")
        if "meta" in split_keys:
            modifiers.append(qt.QsciScintillaBase.SCMOD_META)
            split_keys.remove("meta")
        base_key = split_keys[0]
        if len(split_keys) == 0:
            raise ValueError("Key string has to have a base character!")
        if len(base_key) != 1:
            if base_key in self.scintilla_keys:  # type: ignore[operator]
                key_combination = self.scintilla_keys[base_key]  # type: ignore[index]
            else:
                raise ValueError("Unknown base key!")
        else:
            key_combination = ord(base_key.upper())
        if modifiers != []:
            for m in modifiers:
                key_combination += m << 16
        return key_combination

    def _check_keys(self, key: str | int, modifier: int | None = None) -> int:
        """Check the validity of the key and modifier"""
        if isinstance(key, str) is True:
            if len(key) != 1:  # type: ignore[arg-type]
                if modifier != None:
                    raise ValueError(
                        "modifier argument has to be 'None' with a key string!"
                    )
                # key argument is going to be parsed as a combination
                key = self._parse_key_string(key)  # type: ignore[arg-type]
            else:
                if key in self.scintilla_keys:  # type: ignore[operator]
                    key = self.scintilla_keys[key]  # type: ignore[index]
                else:
                    key = ord(key)  # type: ignore[arg-type]
        if modifier == None:
            key_combination = key
        else:
            if not (modifier in self.valid_modifiers):  # type: ignore[operator]
                raise ValueError(
                    "The keyboard modifier is not valid: {}".format(modifier)
                )
            key_combination = key + (modifier << 16)  # type: ignore[operator]
        return key_combination  # type: ignore[return-value]

    def clear_all_keys(self) -> None:
        """
        Clear all mappings from the internal Scintilla mapping table
        """
        self._parent.SendScintilla(qt.QsciScintillaBase.SCI_CLEARALLCMDKEYS)  # type: ignore[union-attr]

    def clear_key_combination(
        self, key: str | int, modifier: int | None = None
    ) -> None:
        """
        Clear the key combination from the internal Scintilla Mapping
        Raw example of clearing the CTRL+X (Cut text function) combination:
            cmain.SendScintilla(
                qt.QsciScintillaBase.SCI_CLEARCMDKEY,
                ord('X') + (qt.QsciScintillaBase.SCMOD_CTRL << 16)
            )
        """
        try:
            key_combination = self._check_keys(key, modifier)
        except Exception as ex:
            self._parent.main_form.display.repl_display_message(  # type: ignore[union-attr]
                str(ex), message_type=constants.MessageType.ERROR
            )
            return
        self._parent.SendScintilla(  # type: ignore[union-attr]
            qt.QsciScintillaBase.SCI_CLEARCMDKEY, key_combination
        )

    def set_key_combination(
        self, key: str | int, command: int, modifier: int | None = None
    ) -> None:
        """
        Assign a key combination to a command.
        Parameters:
            key - character or key string combination
            command - Scintilla command that will execute on the key combination
            modifier - Ctrl, Alt, ...
        Raw example of assigning CTRL+D to the Cut function:
            cmain.SendScintilla(
                qt.QsciScintillaBase.SCI_ASSIGNCMDKEY,
                ord('D') + (qt.QsciScintillaBase.SCMOD_CTRL << 16),
                qt.QsciScintillaBase.SCI_CUT
            )
        """
        try:
            key_combination = self._check_keys(key, modifier)
        except Exception as ex:
            self._parent.main_form.display.repl_display_message(  # type: ignore[union-attr]
                str(ex), message_type=constants.MessageType.ERROR
            )
            return
        self._parent.SendScintilla(  # type: ignore[union-attr]
            qt.QsciScintillaBase.SCI_ASSIGNCMDKEY, key_combination, command
        )
