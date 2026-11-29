"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

import qt
import data
import constants
import components.actionfilter
import components.hotspots
import components.internals
import settings
import lexers

import gui.contextmenu
import gui.baseeditor

from typing import Any

"""
-----------------------------
Subclassed QScintilla widget used for displaying REPL messages, Python/C node trees, ...
-----------------------------
"""


class PlainEditor(gui.baseeditor.BaseEditor):
    # Class variables
    name: str | None = None
    _parent: Any = None
    main_form: Any = None
    current_icon: Any = None
    internals: Any = None
    savable = constants.CanSave.NO
    # Reference to the custom context menu
    context_menu: Any = None
    # Namespace references for grouping functionality
    hotspots: Any = None

    def __del__(self) -> None:
        try:
            self.hotspots = None
            try:
                # Clean up the lexer
                self.lexer().setParent(None)
                self.setLexer(None)
            except Exception:
                pass
            try:
                # REPL MESSAGES only clean up
                self.main_form.repl_messages_tab = None
            except Exception:
                pass
            # Clean up the decorated mouse press event
            self.mousePressEvent = None  # type: ignore[method-assign, assignment]
            # Clean up references
            self._parent = None
            self.main_form = None
            self.internals = None
            # Destroy self
            self.setParent(None)
            self.deleteLater()
        except Exception:
            pass

    def __init__(self, parent: Any, main_form: Any) -> None:
        # Initialize the superclass
        super().__init__()
        # Initialize components
        self.internals = components.internals.Internals(self, parent)
        self.add_corner_buttons()
        # Store the main form and parent widget references
        self._parent = parent
        self.main_form = main_form
        # Set font family and size
        self.setFont(settings.get_editor_font())
        # Set encoding format to UTF-8 (Unicode)
        self.setUtf8(True)
        # Tabs are spaces by default
        self.setIndentationsUseTabs(False)
        # Set line endings to be Unix style ("\n")
        self.setEolMode(qt.QsciScintilla.EolMode.EolUnix)
        # Initialize the namespace references
        self.hotspots = components.hotspots.Hotspots()
        # Set the initial zoom factor
        self.zoomTo(settings.get("editor")["zoom_factor"])
        # Set the theme
        self.set_theme(settings.get_theme())

    def add_corner_buttons(self) -> None:
        def clear() -> None:
            self.main_form.display.repl_clear_tab()

        # Clear messages
        self.internals.add_corner_button(
            "tango_icons/edit-clear.png", "Clear messages", clear
        )

    def contextMenuEvent(self, event: qt.QContextMenuEvent | None) -> None:
        # Built-in context menu
        #        super().contextMenuEvent(event)
        self.delete_context_menu()
        # Show a context menu according to the current lexer
        if event is None:
            return
        offset = (event.x(), event.y())
        self.context_menu = gui.contextmenu.create(
            self, self.main_form, offset=offset, _type="plain"
        )
        self.context_menu.popup_at_cursor()
        event.accept()

    def mousePressEvent(self, event: qt.QMouseEvent | None) -> None:
        """
        Overloaded mouse click event
        """
        # Execute the superclass mouse click event
        if event is not None:
            super().mousePressEvent(event)
        # Set focus to the clicked editor
        self.setFocus()
        # Set the last focused widget to the parent basic widget
        self.main_form.last_focused_widget = self._parent
        # Hide the function wheel if it is shown
        self.main_form.view.hide_all_overlay_widgets()
        # Reset the click&drag context menu action
        components.actionfilter.ActionFilter.clear_action()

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

    def goto_line(self, line_number: int) -> None:
        """Set focus and cursor to the selected line"""
        # Move the cursor to the start of the selected line
        self.setCursorPosition(line_number, 0)
        # Move the first displayed line to the top of the viewving area
        self.SendScintilla(qt.QsciScintillaBase.SCI_GOTOLINE, line_number)

    def convert_case(self, uppercase: bool = False) -> None:
        """Convert selected text in the scintilla document into the selected case letters"""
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

    def set_theme(self, theme: dict[str, Any]) -> None:
        # Set the lexer
        self.setLexer(lexers.Text(self))
        # Run the super-class method
        super().set_theme(theme)
