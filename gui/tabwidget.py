"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

import functools
import os
import traceback
from typing import Any, Iterator, cast

import components.actionfilter
import components.thesquid
import constants
import data
import functions
import qt
import settings

from gui.custombuttons import *
from gui.customeditor import *
from gui.dialogs import *
from gui.externalprogram import *
from gui.hexview import *
from gui.markdownviewer import *
from gui.menu import *
from gui.plaineditor import *
from gui.templates import *
from gui.treedisplays import *


class TabWidget(qt.QTabWidget):
    """
    Basic widget used for holding QScintilla/QTextEdit objects
    """

    class CustomTabBar(qt.QTabBar):
        """
        Custom tab bar used to capture tab clicks, ...
        """

        # Reference to the parent widget
        _parent: Any = None
        # Reference to the main form
        main_form: Any = None
        # Reference to the tab menu
        tab_menu: Any = None

        def __init__(self, parent: Any) -> None:
            """
            Initialize the tab bar object
            """
            # Initialize superclass
            super().__init__(parent)
            # Store the parent reference
            self._parent = parent
            # Store the main form reference
            self.main_form = self._parent.main_form
            # Set style
            self.set_style()
            # Set default font
            self.setFont(settings.get_current_font())
            # Don't draw the background, only the tabs
            self.setDrawBase(False)

        def set_style(self) -> None:
            close_image = functions.get_resource_file(
                settings.get_theme()["close-image"]
            )
            close_hover_image = functions.get_resource_file(
                settings.get_theme()["close-hover-image"]
            )
            right_arrow_image = functions.get_resource_file(
                settings.get_theme()["right-arrow-image"]
            )
            right_arrow_hover_image = functions.get_resource_file(
                settings.get_theme()["right-arrow-hover-image"]
            )
            left_arrow_image = functions.get_resource_file(
                settings.get_theme()["left-arrow-image"]
            )
            left_arrow_hover_image = functions.get_resource_file(
                settings.get_theme()["left-arrow-hover-image"]
            )
            style = """
QTabBar::close-button {{
    image: url({})
}}
QTabBar::close-button:hover {{
    image: url({})
}}

QTabBar QToolButton {{
    margin-bottom: 1px;
    margin-left: 1px;
}}

QTabBar QToolButton::right-arrow {{
    image: url({});
}}
QTabBar QToolButton::right-arrow:hover {{
    image: url({});
}}

QTabBar QToolButton::left-arrow {{
    image: url({});
}}
QTabBar QToolButton::left-arrow:hover {{
    image: url({});
}}

QTabBar::tab {{
    background: {};
    border: 1px solid {};
    border-bottom-color: {};
    padding-top: 2px;
    padding-bottom: 2px;
    padding-left: 4px;
    padding-right: 4px;
    color: {};
}}
QTabBar::tab:hover {{
    background: {};
    border-bottom-color: {};
}}
QTabBar::tab:selected {{
    background: {};
    border: 1px solid {};
    border-bottom-color: {};
}}
            """.format(
                close_image,
                close_hover_image,
                right_arrow_image,
                right_arrow_hover_image,
                left_arrow_image,
                left_arrow_hover_image,
                settings.get_theme()["indication"]["passivebackground"],
                settings.get_theme()["indication"]["passiveborder"],
                settings.get_theme()["indication"]["passivebackground"],
                settings.get_theme()["fonts"]["default"]["color"],
                settings.get_theme()["indication"]["hover"],
                settings.get_theme()["indication"]["hover"],
                settings.get_theme()["indication"]["activebackground"],
                settings.get_theme()["indication"]["activeborder"],
                settings.get_theme()["indication"]["passivebackground"],
            )
            self.setStyleSheet(style)

        def mousePressEvent(self, event: qt.QMouseEvent | None) -> None:
            # Execute the superclass event method
            super().mousePressEvent(event)
            if event is None:
                return
            event_button = event.button()
            key_modifiers = qt.QApplication.keyboardModifiers()

            self._parent.store_drag_data()

        def contextMenuEvent(self, event: qt.QContextMenuEvent | None) -> None:
            # Clean up the old menu
            if self.tab_menu != None:
                self.tab_menu.setParent(None)
                self.tab_menu = None
            if event is None:
                return
            # A right-click on empty tab-bar space hits no tab: 'tabAt'
            # returns -1 and 'widget(-1)' is None. Every action in the tab
            # menu works on the clicked tab, and building the menu for None
            # raised, so there is no menu to show here.
            clicked_index = self.tabAt(event.pos())
            if clicked_index < 0:
                event.ignore()
                return
            # Create the popup tab context menu
            menu = self._parent.TabMenu(
                self,
                self.main_form,
                self._parent,
                self._parent.widget(clicked_index),
                event.pos(),
            )
            self.tab_menu = menu
            # Show the tab context menu
            cursor = qt.QCursor.pos()
            menu.popup(cursor)
            event.accept()

    class TabMenu(Menu):
        """
        Custom menu that appears when right clicking a tab
        """

        def __init__(
            self,
            parent: Any,
            main_form: Any,
            tab_widget: Any,
            widget: Any,
            cursor_position: qt.QPoint,
        ) -> None:
            # Nested function for updating the current working directory
            def update_cwd() -> None:
                # Get the document path
                path = os.path.dirname(widget.save_path)
                # Check if the path is not an empty string
                if path == "":
                    message = "Document path is not valid!"
                    main_form.display.repl_display_message(
                        message, message_type=constants.MessageType.WARNING
                    )
                    return
                main_form.set_cwd(path)

            # Initialize the superclass
            super().__init__(parent)
            # Change the basic widget name to lowercase
            tab_widget_name = tab_widget.name.lower()
            # Clear REPL MESSAGES tab action
            clear_repl_action = qt.QAction("Clear messages", self)
            clear_repl_action.setIcon(
                functions.create_icon("tango_icons/edit-clear.png")
            )
            clear_repl_action.triggered.connect(main_form.display.repl_clear_tab)

            if hasattr(widget, "save_path") == True:
                update_cwd_action = qt.QAction("Update CWD", self)
                update_cwd_action.setIcon(
                    functions.create_icon("tango_icons/update-cwd.png")
                )
                update_cwd_action.triggered.connect(update_cwd)
                self.addAction(update_cwd_action)
                self.addSeparator()
            # Add the 'copy file name to clipboard' action
            clipboard_copy_action = qt.QAction("Copy tab name to clipboard", self)

            def clipboard_copy() -> None:
                cb = data.application.clipboard()
                cb.clear(mode=cb.Mode.Clipboard)
                cb.setText(widget.name, mode=cb.Mode.Clipboard)

            clipboard_copy_action.setIcon(
                functions.create_icon("tango_icons/edit-copy.png")
            )
            clipboard_copy_action.triggered.connect(clipboard_copy)
            self.addAction(clipboard_copy_action)
            # Copy path.
            # The editor-only actions below are gated on the *clicked* tab
            # ('widget'), because that is the tab they act on. They used to
            # test the window's *current* tab instead, so right-clicking a
            # terminal or tree tab while an editor tab was current tried to
            # read 'widget.save_path' and raised: no menu appeared.
            if self.__check_for_editor(widget):
                clipboard_copy_path_action = qt.QAction(
                    "Copy document path to clipboard", self
                )

                def clipboard_path_copy() -> None:
                    cb = data.application.clipboard()
                    cb.clear(mode=cb.Mode.Clipboard)
                    cb.setText(widget.save_path, mode=cb.Mode.Clipboard)

                clipboard_copy_path_action.setIcon(
                    functions.create_icon("tango_icons/edit-copy.png")
                )
                clipboard_copy_path_action.triggered.connect(clipboard_path_copy)
                self.addAction(clipboard_copy_path_action)
            # Text diff to focused editor
            if self.__check_for_editor(widget):
                # Check if a editor is focused
                indicated_widget = main_form.get_tab_by_indication()
                if (
                    indicated_widget is not None
                    and isinstance(indicated_widget, CustomEditor)
                    and indicated_widget is not widget
                ):
                    # Text difference actions
                    diff_action = self.__create_diff_action(
                        "Text diff to focused window",
                        main_form,
                        indicated_widget,
                        widget,
                    )
                    self.addAction(diff_action)
            # Open path in explorer and hex-view
            if self.__check_for_editor(widget):
                # Open in Hex-View
                def open_hex() -> None:
                    file_path = widget.save_path
                    main_form.open_file_hex(file_path)

                action_open_hex = qt.QAction("Open with Hex-View", self)
                action_open_hex.triggered.connect(open_hex)
                icon = functions.create_icon("various/node_template.png")
                action_open_hex.setIcon(icon)
                self.addAction(action_open_hex)

                # Markdown viewer / preview actions (only for markdown files)
                if functions.get_file_type(widget.save_path) == "markdown":
                    # Open in Markdown-View
                    def open_markdown() -> None:
                        file_path = widget.save_path
                        main_form.open_file_markdown(file_path)

                    action_open_md = qt.QAction("Open with Markdown Viewer", self)
                    action_open_md.triggered.connect(open_markdown)
                    action_open_md.setIcon(
                        functions.create_icon("language_icons/markdown-original.svg")
                    )
                    self.addAction(action_open_md)

                    # Open rendered preview in browser
                    def open_md_preview() -> None:
                        file_path = widget.save_path
                        main_form.open_markdown_preview(file_path)

                    action_md_preview = qt.QAction(
                        "Open rendered preview in browser", self
                    )
                    action_md_preview.triggered.connect(open_md_preview)
                    action_md_preview.setIcon(
                        functions.create_icon("tango_icons/gnome-web-browser.png")
                    )
                    self.addAction(action_md_preview)

                open_in_explorer_action = qt.QAction("Open document in explorer", self)

                def open_in_explorer() -> None:
                    path = widget.save_path
                    try:
                        result = functions.open_item_in_explorer(path)
                    except Exception:
                        result = False
                    if result == False:
                        main_form.display.repl_display_error(
                            "Error opening path in explorer: '{}'".format(path)
                        )

                open_in_explorer_action.setIcon(
                    functions.create_icon("tango_icons/document-open.png")
                )
                open_in_explorer_action.triggered.connect(open_in_explorer)
                self.addAction(open_in_explorer_action)

            # Markdown viewer tab
            if isinstance(widget, MarkdownViewer):
                # Open rendered preview in browser
                def open_md_preview() -> None:
                    main_form.open_markdown_preview(widget.save_path)

                action_md_preview = qt.QAction("Open rendered preview in browser", self)
                action_md_preview.triggered.connect(open_md_preview)
                action_md_preview.setIcon(
                    functions.create_icon("tango_icons/gnome-web-browser.png")
                )
                self.addAction(action_md_preview)

            # Closing
            self.addSeparator()
            close_other_action = qt.QAction("Close all other tabs in this window", self)
            close_other_action.setIcon(
                functions.create_icon("tango_icons/close-all-tabs.png")
            )
            close_other_action.triggered.connect(
                functools.partial(main_form.close_window_tabs, tab_widget, widget)
            )
            self.addAction(close_other_action)

        def __check_for_editor(self, widget: Any) -> bool:
            """
            Return True if 'widget', the tab this menu was opened for, is a
            CustomEditor (and so has the 'save_path' the editor actions use).

            It used to take the TabWidget and test its *current* tab, which
            is not necessarily the tab that was right-clicked.
            """
            return isinstance(widget, CustomEditor)

        def __create_diff_action(
            self,
            action_name: str,
            main_form: Any,
            compare_tab_1: Any,
            compare_tab_2: Any,
        ) -> qt.QAction:
            def difference_function(
                main_form: Any, compare_tab_1: Any, compare_tab_2: Any
            ) -> None:
                # Check for text documents in both tabs
                if (
                    isinstance(compare_tab_1, CustomEditor) == False
                    and isinstance(compare_tab_1, PlainEditor) == False
                ):
                    main_form.display.repl_display_message(
                        "First tab is not a text document!",
                        message_type=constants.MessageType.ERROR,
                    )
                    return
                elif (
                    isinstance(compare_tab_2, CustomEditor) == False
                    and isinstance(compare_tab_2, PlainEditor) == False
                ):
                    main_form.display.repl_display_message(
                        "Second tab is not a text document!",
                        message_type=constants.MessageType.ERROR,
                    )
                    return
                # Initialize the compare parameters
                text_1 = compare_tab_1.text()
                text_1_name = compare_tab_1.name
                text_2 = compare_tab_2.text()
                text_2_name = compare_tab_2.name
                # Get the source paths (may be None for unsaved documents)
                text_1_path = compare_tab_1.save_path
                text_2_path = compare_tab_2.save_path
                # Display the text difference
                main_form.display.show_text_difference(
                    text_1,
                    text_2,
                    text_1_name,
                    text_2_name,
                    text_1_path,
                    text_2_path,
                )

            diff_action = qt.QAction(action_name, self)
            diff_action.setIcon(
                functions.create_icon("tango_icons/compare-text-main.png")
            )
            function = functools.partial(
                difference_function, main_form, compare_tab_1, compare_tab_2
            )
            diff_action.triggered.connect(function)
            return diff_action

    # Class variables
    # Name of the basic widget
    name: str = ""
    # Reference to the last file that was drag&dropped onto the main  form
    drag_dropped_file: str | None = None
    # Drag&Dropped text data
    drag_text: str | None = None
    # The source widgets of the drag&drop event
    drag_source: Any = None
    # QMainWindow
    _parent: Any = None
    main_form: Any = None
    # Custom tab bar
    custom_tab_bar: Any = None
    # Default font for textboxes
    default_editor_font: qt.QFont = qt.QFont(
        settings.get("current_font_name"), settings.get("current_font_size")
    )
    # Default font and icon size for the tab bar
    default_tab_font: Any = None
    default_icon_size: Any = None

    # Tab-bar stuff
    move_range: Any = None
    drag_lock: bool | None = None
    drag_event_data: Any = None

    # Box the tab widget belongs to
    box: Any = None

    def __init__(self, parent: Any, main_form: Any, box: Any) -> None:
        """Initialization"""
        # Initialize superclass, from which the current class is inherited,
        # THIS MUST BE DONE SO THAT THE SUPERCLASS EXECUTES ITS __init__ !!!!!!
        super().__init__(parent)
        self.setProperty("indicated", False)
        # Set various events and attributes
        # Save parent as a reference
        self._parent = parent
        self.main_form = main_form
        self.box = box
        # Set default font
        self.setFont(settings.get_current_font())
        # Initialize the custom tab bar
        self.custom_tab_bar = self.CustomTabBar(self)
        self.setTabBar(self.custom_tab_bar)
        # Enable drag&drop events
        self.setAcceptDrops(True)
        # Add close buttons to tabs
        self.setTabsClosable(True)
        # Set tabs as movable, so that you can move tabs with the mouse
        self.setMovable(True)
        # Add signal for coling a tab to the EVT_tabCloseRequested function
        self.tabCloseRequested.connect(self._signal_editor_tabclose)
        # Connect signal that fires when the tab index changes
        self.currentChanged.connect(self.__signal_editor_tabindex_change)
        # Store the default settings
        self.default_tab_font = cast(qt.QTabBar, self.tabBar()).font()
        self.default_icon_size = cast(qt.QTabBar, self.tabBar()).iconSize()
        # Install tab-bar's event filter
        cast(qt.QTabBar, self.tabBar()).installEventFilter(self)

    def customize_tab_bar(self) -> None:
        cast(qt.QTabBar, self.tabBar()).setFont(settings.get_menu_font())
        if settings.get("custom_menu_scale") != None:
            new_icon_size = functions.create_size(
                settings.get("custom_menu_scale"), settings.get("custom_menu_scale")
            )
            self.setIconSize(new_icon_size)
        else:
            self.setIconSize(self.default_icon_size)
        cast(qt.QTabBar, self.tabBar()).set_style()  # type: ignore[attr-defined]

    def __drag_filter(self, event: Any) -> None:
        self.drag_dropped_file = None
        self.drag_text = None
        self.drag_source = None
        if event.mimeData().hasUrls():
            url = event.mimeData().urls()[0]
            if url.isValid():
                # Filter out non file items
                if url.scheme() == "file":
                    # "toLocalFile" returns path to file
                    self.drag_dropped_file = url.toLocalFile()
                    event.accept()
        elif event.mimeData().text() != None:
            try:
                name, index = event.mimeData().text().split()
                # Don't accept drags into self
                if name != self.name:
                    self.drag_source = event.source()
                    self.drag_text = event.mimeData().text()
                    event.accept()
            except Exception:
                return

    def __init_drag_data(self, e: Any) -> None:
        self.indexTab = self.currentIndex()
        self.tabRect = cast(qt.QTabBar, self.tabBar()).tabRect(self.indexTab)
        self.pixmap = qt.QPixmap(self.tabRect.size())
        cast(qt.QTabBar, self.tabBar()).render(
            self.pixmap, qt.QPoint(), qt.QRegion(self.tabRect)
        )
        painter = qt.QPainter(self.pixmap)
        painter.setCompositionMode(
            painter.CompositionMode.CompositionMode_DestinationIn
        )
        painter.fillRect(self.pixmap.rect(), qt.QColor(0, 0, 0, 64))
        painter.end()

    def __start_tab_drag(self) -> None:
        index = self.currentIndex()
        if index != -1:
            mime_data = qt.QMimeData()
            #            mime_data.setText("{:s} {:d}".format(
            #                    self.name, index
            #                )
            #            )
            drag = qt.QDrag(self)
            drag.setMimeData(mime_data)
            drag.setPixmap(self.pixmap)
            drag.setHotSpot(
                qt.QPoint(int(self.tabRect.width() / 2), int(self.tabRect.height() / 2))
            )
            drag.exec(qt.Qt.DropAction.CopyAction | qt.Qt.DropAction.MoveAction)
            drag.destroyed.connect(self.__drag_destroyed)

    def store_drag_data(self) -> None:
        # Store drag information
        current_index = self.currentIndex()
        TabWidget.drag_event_data = {
            "name": self.tabText(current_index),
            "index": current_index,
            "widget": self.widget(current_index),
            "source": self,
        }

    def __drag_destroyed(self, *args: Any) -> None:
        for i in (10, 0):
            mouse_event = qt.QMouseEvent(
                qt.QEvent.Type.MouseButtonRelease,
                qt.QPointF(i, i),
                qt.QPointF(i, i),
                qt.QPointF(i, i),
                qt.Qt.MouseButton.LeftButton,
                qt.Qt.MouseButton.LeftButton,
                qt.Qt.KeyboardModifier.NoModifier,
            )
            data.application.sendEvent(self.tabBar(), mouse_event)

    def _setmove_range(self) -> None:
        tabRect = cast(qt.QTabBar, self.tabBar()).tabRect(self.currentIndex())
        pos = cast(qt.QTabBar, self.tabBar()).mapFromGlobal(qt.QCursor.pos())
        self.move_range = pos.x() - tabRect.left(), tabRect.right() - pos.x()

    def eventFilter(self, source: qt.QObject | None, event: qt.QEvent | None) -> bool:
        if event is None:
            return qt.QTabWidget.eventFilter(self, source, event)
        if (
            event.type() == qt.QEvent.Type.KeyPress
            or event.type() == qt.QEvent.Type.KeyRelease
        ):
            # Check indication
            self.main_form.view.indication_check()

        if source == self.tabBar():
            if (
                event.type() == qt.QEvent.Type.MouseButtonPress
                and event.buttons() == qt.Qt.MouseButton.LeftButton  # type: ignore[attr-defined]
            ):
                qt.QTimer.singleShot(0, self._setmove_range)
            elif event.type() == qt.QEvent.Type.MouseButtonRelease:
                self.move_range = None
            elif (
                event.type() == qt.QEvent.Type.MouseMove and self.move_range is not None
            ):
                pos = event.pos()  # type: ignore[attr-defined]
                if cast(qt.QTabBar, self.tabBar()).rect().contains(pos):
                    self.drag_lock = False
                else:
                    buttons = data.application.mouseButtons()
                    if buttons == qt.Qt.MouseButton.LeftButton:
                        if self.drag_lock == False:
                            if hasattr(self.main_form.display, "docking_overlay_show"):
                                self.drag_lock = True
                                self.main_form.display.docking_overlay_show()
                                self.__init_drag_data(event)
                                self.__start_tab_drag()
                    else:
                        self.drag_lock = False

                if (self.move_range is not None) and (pos.x() < self.move_range[0]):
                    return True
                elif (self.move_range is not None) and (
                    pos.x()
                    > cast(qt.QTabBar, self.tabBar()).width() - self.move_range[1]
                ):
                    return True
        return qt.QTabWidget.eventFilter(self, source, event)

    def dragEnterEvent(self, event: qt.QDragEnterEvent | None) -> None:
        """
        Qt Drag event that fires when you click and drag something onto the basic widget
        """
        if event is None:
            return
        self.__drag_filter(event)

        if TabWidget.drag_event_data is not None:
            current_source = event.source()
            if current_source is not None:
                TabWidget.drag_event_data["source"] = current_source

    def dropEvent(self, event: qt.QDropEvent | None) -> None:
        """
        Qt Drop event
        """
        if event is None:
            return
        try:
            if self.drag_dropped_file != None:
                # Open file in a new scintilla tab
                self.main_form.open_file(self.drag_dropped_file, self)
                event.accept()
            elif TabWidget.drag_event_data is not None:
                # Drag&drop widget event occured
                source = TabWidget.drag_event_data["source"]
                dragged_widget = TabWidget.drag_event_data.get("widget")
                # Locate the dragged tab by widget reference at drop time so
                # the deferred move never operates on a stale index.
                index = (
                    source.indexOf(dragged_widget)
                    if (source is not None and dragged_widget is not None)
                    else -1
                )
                if index == -1:
                    event.ignore()
                else:
                    # Qt's drag-and-drop cleanup is asynchronous. Modifying the
                    # widget hierarchy immediately causes paint errors because Qt
                    # is still finalizing the drop. Delay ensures cleanup
                    # completes before we move tabs around. The widget reference
                    # is passed through so drag_tab_in can re-resolve its index
                    # at execution time and bail out if the tab vanished in the
                    # meantime.
                    qt.QTimer.singleShot(
                        50, lambda: self.drag_tab_in(source, dragged_widget)
                    )
                    event.accept()
                    self.update()
                TabWidget.drag_event_data = None
            else:
                event.ignore()
            # Reset the drag&drop data attributes
            self.drag_dropped_file = None
            self.drag_text = None
        except Exception as ex:
            self.main_form.display.repl_display_error(traceback.format_exc())
            traceback.print_exc()
            event.ignore()

        # Hide the docking overlay
        if hasattr(self.main_form.display, "docking_overlay_hide"):
            self.main_form.display.docking_overlay_hide()

    def enterEvent(self, enter_event: qt.QEnterEvent | None) -> None:
        """Event that fires when the focus shifts to the TabWidget"""
        cw: Any = self.currentWidget()
        if cw != None:
            # Check if the current widget is a custom editor or a QTextEdit widget
            if isinstance(cw, CustomEditor):
                # Get currently selected tab in the basic widget and display its name and lexer
                self.main_form.display.write_to_statusbar(cw.name)
            else:
                # Display only the QTextEdit name
                self.main_form.display.write_to_statusbar(cw.name)

    def mousePressEvent(self, event: qt.QMouseEvent | None) -> None:
        super().mousePressEvent(event)
        # Set focus to the clicked basic widget
        self.setFocus()
        # Set Save/SaveAs buttons in the menubar
        self._set_save_status()
        # Store the last focused widget to the parent
        self.main_form.last_focused_widget = self
        # Hide the function wheel if it is shown
        self.main_form.view.hide_all_overlay_widgets()
        if (
            event is not None
            and event.button() == qt.Qt.MouseButton.RightButton
            and self.count() == 0
        ):
            # Show the function wheel if right clicked
            self.main_form.view.show_function_wheel()
        # Display the tab name in the log window
        current = self.currentWidget()
        if current is not None:
            tab_name = current.name  # type: ignore[attr-defined]
        else:
            # Clear the cursor positions in the statusbar
            self.main_form.display.update_cursor_position()
        # Reset the click&drag context menu action
        components.actionfilter.ActionFilter.clear_action()

        widget = self.currentWidget()
        if widget and isinstance(widget, ExternalWidget):
            widget.window_reference.raise_()

    def wheelEvent(self, wheel_event: qt.QWheelEvent | None) -> None:
        """
        QScintilla mouse wheel rotate event
        """
        if wheel_event is None:
            return
        key_modifiers = qt.QApplication.keyboardModifiers()
        delta = wheel_event.angleDelta().y()
        if delta < 0:
            if key_modifiers == qt.Qt.KeyboardModifier.ControlModifier:
                # Zoom out the scintilla tab view
                self.zoom_out()
        else:
            if key_modifiers == qt.Qt.KeyboardModifier.ControlModifier:
                # Zoom in the scintilla tab view
                self.zoom_in()
        # Handle the event
        if key_modifiers == qt.Qt.KeyboardModifier.ControlModifier:
            # Accept the event, the event will not be propageted(sent forward) to the parent
            wheel_event.accept()
        else:
            # Propagate(send forward) the wheel event to the parent
            wheel_event.ignore()

    def resizeEvent(self, event: qt.QResizeEvent | None) -> None:
        """Resize basic widget event"""
        # First execute the superclass resize event function
        super().resizeEvent(event)
        if event is not None:
            event.setAccepted(False)
        # Reposition the close button if needed
        self.close_button_reposition()

    def showEvent(self, event: qt.QShowEvent | None) -> None:
        super().showEvent(event)
        # Reposition the close button if needed
        self.close_button_reposition()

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

    def setTabText(self, *args: Any, **kwargs: Any) -> None:
        super().setTabText(*args, **kwargs)
        # Update window title
        data.signal_dispatcher.update_title.emit()

    def __signal_editor_tabindex_change(self, change_event: Any) -> None:
        """Signal when the tab index changes"""
        # Set Save/SaveAs buttons in the menubar
        self._set_save_status()
        # Check if there is a tab in the tab widget
        current_tab = self.currentWidget()
        # Update the icons of the tabs
        for i in range(self.count()):
            self.update_tab_icon(self.widget(i))
        # Check close button
        self.check_close_button()
        # Update the corner widgets
        if current_tab is not None and hasattr(current_tab, "internals"):
            current_tab.internals.update_tab_widget(self)
            if current_tab.internals.update_corner_widget(current_tab) == False:
                # Remove the corner widget if the current widget is of an unknown type
                self.setCornerWidget(None)
        else:
            # Remove the corner widget if there is no current tab active
            self.setCornerWidget(None)

        # Update window title
        data.signal_dispatcher.update_title.emit()

    def _signal_editor_tabclose(
        self, emmited_tab_number: int, force: bool = False
    ) -> bool:
        """
        Event that fires when a tab close.
        Returns True if the tab was closed, False if the close was cancelled.
        """

        # Nested function for clearing all bookmarks in the document
        def clear_document_bookmarks() -> None:
            # Check if bookmarks need to be cleared
            if isinstance(self.widget(emmited_tab_number), CustomEditor):
                self.main_form.bookmarks.remove_editor_all(
                    self.widget(emmited_tab_number)
                )

        # Store the tab reference
        tab = self.widget(emmited_tab_number)
        if tab is None:
            return False
        # Check if the document is modified
        if tab.savable == constants.CanSave.YES:  # type: ignore[attr-defined]
            if tab.save_status == constants.FileStatus.MODIFIED and force == False:  # type: ignore[attr-defined]
                # Display the close notification
                close_message = "Document '" + self.tabText(emmited_tab_number)
                close_message += "' has been modified!\nWhat do you wish to do?"
                reply = CloseEditorDialog.question(close_message)
                if reply == constants.DialogResult.SaveAndClose.value:
                    result = tab.save_document()  # type: ignore[attr-defined]
                    if result == False:
                        return False
                    clear_document_bookmarks()
                    # Close tab anyway
                    self.removeTab(emmited_tab_number)
                elif reply == constants.DialogResult.Close.value:
                    clear_document_bookmarks()
                    # Close tab anyway
                    self.removeTab(emmited_tab_number)
                else:
                    # Cancel tab closing
                    return False
            else:
                clear_document_bookmarks()
                # The document is unmodified
                self.removeTab(emmited_tab_number)
        else:
            clear_document_bookmarks()
            # The document cannot be saved, close it
            self.removeTab(emmited_tab_number)
        # Clean up the tab widget: prefer an explicit 'shutdown' method
        # (terminal tabs release their PTY there), fall back to the legacy
        # '__del__' convention for the other tab types
        if hasattr(tab, "shutdown"):
            tab.shutdown()  # type: ignore[attr-defined]
            # 'removeTab' does not delete the page: it stays a hidden child of
            # this TabWidget's internal stack for as long as the window
            # exists. Terminal, MarkdownViewer and HexView 'shutdown()' only
            # release their resources, so every closed tab of those types
            # used to stay alive until Ex.Co. exited. Schedule the deletion
            # here. 'TextDiffer.shutdown()' already calls 'deleteLater()'
            # itself, and Qt makes a second call harmless. (The '__del__'
            # tab types delete themselves where needed, e.g.
            # 'CustomEditor.__del__'.)
            if not qt.sip.isdeleted(tab):
                tab.deleteLater()
        elif hasattr(tab, "__del__"):
            tab.__del__()  # type: ignore[attr-defined]
        # Just in case, decrement the refcount of the tab (that's what del does)
        del tab
        return True

    def _signal_editor_cursor_change(
        self, cursor_line: int | None = None, cursor_column: int | None = None
    ) -> None:
        """
        Signal that fires when cursor position changes
        """
        sender = self.sender()
        index = sender.positionFromLineIndex(  # type: ignore[union-attr, attr-defined]
            cursor_line, cursor_column
        )
        self.main_form.display.update_cursor_position(cursor_line, cursor_column, index)

    def _set_save_status(self) -> None:
        """Enable/disable save/saveas buttons in the menubar"""
        cw: Any = self.currentWidget()
        if cw != None:
            # Check if the current widget is a custom editor or a QTextEdit widget
            if isinstance(cw, CustomEditor):
                # Get currently selected tab in the basic widget and display its name and lexer
                self.main_form.display.write_to_statusbar(cw.name)
            else:
                # Display only the QTextEdit name
                self.main_form.display.write_to_statusbar(cw.name)
            # Set the Save/SaveAs status of the menubar
            if cw.savable == constants.CanSave.YES:
                self.main_form.set_save_file_state(True)
            else:
                self.main_form.set_save_file_state(False)
        if self.count() == 0:
            self.main_form.set_save_file_state(False)

    def _signal_text_changed(self, widget: Any) -> None:
        """Signal that is emmited when the document text changes"""
        # Check if the current widget is valid
        if widget is None:
            return
        # Update the save status of the current widget
        if widget.savable == constants.CanSave.YES:
            # Set document as modified
            widget.save_status = constants.FileStatus.MODIFIED
            # Check if special character is already in the name of the tab
            self.set_text_changed(self.indexOf(widget))
        # Update margin width
        self.editor_update_margin()

    def set_text_changed(self, index: int) -> None:
        if not "*" in self.tabText(index):
            self.setTabText(index, f"*{self.tabText(index)}*")

    def reset_text_changed(self, index: int | None = None) -> None:
        """Reset the changed status of the current widget (remove the * symbols from the tab name)"""
        # Update the save status of the current widget
        if index is None:
            index = self.currentIndex()
        widget = self.widget(index)
        if widget is None:
            return
        if widget.savable == constants.CanSave.YES:  # type: ignore[attr-defined]
            widget.save_status = constants.FileStatus.OK  # type: ignore[attr-defined]
            self.setTabText(index, self.tabText(index).strip("*"))
            # Anchor the Scintilla save point so that a later undo/redo back to
            # this state fires SCN_SAVEPOINTREACHED and clears the asterisk.
            widget.anchor_savepoint()  # type: ignore[attr-defined]

    def _set_wait_animation(self, index: int, show: bool) -> None:
        tabBar = cast(qt.QTabBar, self.tabBar())
        if show:
            lbl = qt.QLabel(self)
            movie = qt.QMovie(
                os.path.join(data.resources_directory, "animations/wait.gif"),
                parent=lbl,
            )
            movie.setCacheMode(qt.QMovie.CacheMode.CacheAll)
            if settings.get("custom_menu_scale") != None:
                size = tuple(
                    [(x * settings.get("custom_menu_scale") / 16) for x in (16, 16)]
                )
            else:
                size = (16, 16)
            movie.setScaledSize(functions.create_size(*size))
            lbl.setMovie(movie)
            movie.start()
            tabBar.setTabButton(index, qt.QTabBar.ButtonPosition.LeftSide, lbl)
        else:
            tabBar.setTabButton(index, qt.QTabBar.ButtonPosition.LeftSide, None)

    def close_tab(self, tab: Any = None, force: bool = False) -> bool:
        """Close a tab in the basic widget; returns True if a tab was closed"""
        # Return if there are no tabs open. 'count' must be called: the old
        # 'self.count == 0' compared the bound method itself with 0, which
        # is always False, so this early return never happened.
        if self.count() == 0:
            return False
        # First check if a tab name was given
        if isinstance(tab, str):
            for i in range(0, self.count()):
                if self.tabText(i) == tab:
                    # Tab found, close it
                    return self._signal_editor_tabclose(i, force)
            return False
        elif isinstance(tab, int):
            # Close the tab
            return self._signal_editor_tabclose(tab, force)
        elif tab == None:
            # No tab number given, select the current tab for closing
            return self._signal_editor_tabclose(self.currentIndex(), force)
        else:
            for i in range(0, self.count()):
                # Close tab by reference
                if self.widget(i) == tab:
                    # Tab found, close it
                    return self._signal_editor_tabclose(i, force)
            return False

    def zoom_in(self) -> None:
        """Zoom in view function (it is the same for the CustomEditor and QTextEdit)"""
        # Zoom in
        try:
            current = self.currentWidget()
            if current is not None:
                current.zoomIn()  # type: ignore[attr-defined]
        except Exception:
            pass
        # Update the margin width
        self.editor_update_margin()

    def zoom_out(self) -> None:
        """Zoom out view function (it is the same for the CustomEditor and QTextEdit)"""
        # Zoom out
        try:
            current = self.currentWidget()
            if current is not None:
                current.zoomOut()  # type: ignore[attr-defined]
        except Exception:
            pass
        # Update the margin width
        self.editor_update_margin()

    def zoom_reset(self) -> None:
        """Reset the zoom to default"""
        # Check is the widget is a scintilla custom editor
        current = self.currentWidget()
        if isinstance(current, CustomEditor):
            # Reset zoom
            current.zoomTo(0)  # type: ignore[attr-defined]
            # Update the margin width
            self.editor_update_margin()
        elif isinstance(current, qt.QTextEdit):
            # Reset zoom
            current.setFont(self.default_editor_font)  # type: ignore[attr-defined]

    def plain_create_document(self, name: str) -> Any:
        """Create a plain vanilla scintilla document"""
        # Initialize the custom editor
        new_scintilla_tab = PlainEditor(self, self.main_form)
        # Add attributes for status of the document (!!you can add attributes to objects that have the __dict__ attribute!!)
        new_scintilla_tab.name = name
        # Initialize the scrollbars
        new_scintilla_tab.SendScintilla(qt.QsciScintillaBase.SCI_SETVSCROLLBAR, True)
        new_scintilla_tab.SendScintilla(qt.QsciScintillaBase.SCI_SETHSCROLLBAR, True)
        # Hide the margin
        new_scintilla_tab.setMarginWidth(1, 0)
        # Disable drops
        new_scintilla_tab.setAcceptDrops(False)
        # Add needed signals
        new_scintilla_tab.cursorPositionChanged.connect(
            self._signal_editor_cursor_change
        )

        # Customize the mouse click event for the plain document with a decorator
        def custom_mouse_click(function_to_decorate: Any) -> Any:
            def decorated_function(*args: Any, **kwargs: Any) -> None:
                function_to_decorate(*args, **kwargs)
                # Set Save/SaveAs buttons in the menubar
                self._set_save_status()

            return decorated_function

        # Add the custom click decorator to the mouse click function
        setattr(
            new_scintilla_tab,
            "mousePressEvent",
            custom_mouse_click(new_scintilla_tab.mousePressEvent),
        )
        # Return the scintilla reference
        return new_scintilla_tab

    def plain_add_document(self, document_name: str) -> Any:
        """Add a plain scintilla document to self(QTabWidget)"""
        # Create new scintilla object
        new_editor_tab = self.plain_create_document(document_name)
        # Add the scintilla document to the tab widget
        new_editor_tab_index = self.addTab(new_editor_tab, document_name)
        # Make new tab visible
        self.setCurrentIndex(new_editor_tab_index)
        # Return the reference to the new added scintilla tab widget
        return self.widget(new_editor_tab_index)

    def editor_create_document(self, file_with_path: str | None = None) -> CustomEditor:
        """Create and initialize a custom scintilla document"""
        # Initialize the custom editor
        new_scintilla_tab = CustomEditor(self, self.main_form, file_with_path)
        # Connect the signals
        new_scintilla_tab.textChanged.connect(new_scintilla_tab.text_changed)
        return new_scintilla_tab

    def editor_add_document(
        self,
        document_name: str,
        type: str | None = None,
        bypass_check: bool = False,
        index: int | None = None,
    ) -> Any:
        """Check tab type and add a document to self(QTabWidget)"""
        if type == "file":
            ## New tab is a file on disk
            file_type = "unknown"
            if bypass_check == False:
                file_type = functions.get_file_type(document_name)
            if file_type != "unknown" or bypass_check == True:
                # Test if file can be read
                if functions.test_text_file(document_name) == None:
                    self.main_form.display.repl_display_message(
                        "Testing for TEXT file failed!",
                        message_type=constants.MessageType.ERROR,
                    )
                    # File cannot be read
                    return None
                # Create new scintilla document
                new_editor_tab = self.editor_create_document(document_name)
                # Set the lexer that colour codes the document
                new_editor_tab.choose_lexer(file_type)
                # Add the scintilla document to the tab widget
                if index is None:
                    new_editor_tab_index = self.addTab(
                        new_editor_tab, os.path.basename(document_name)
                    )
                else:
                    new_editor_tab_index = self.insertTab(
                        index, new_editor_tab, os.path.basename(document_name)
                    )
                # Make the new tab visible
                self.setCurrentIndex(new_editor_tab_index)
                # Return the reference to the new added scintilla tab widget
                return self.widget(new_editor_tab_index)
            else:
                self.main_form.display.write_to_statusbar(
                    "Document is not a text file, doesn't exist or has an unsupported format!",
                    1500,
                )
                return None
        else:
            ## New tab is an empty tab
            # Create new scintilla object
            new_editor_tab = self.editor_create_document(document_name)
            # Add the scintilla document to the tab widget
            if index is None:
                new_editor_tab_index = self.addTab(new_editor_tab, document_name)
            else:
                new_editor_tab_index = self.insertTab(
                    index, new_editor_tab, document_name
                )
            # Make new tab visible
            self.setCurrentIndex(new_editor_tab_index)
            # Return the reference to the new added scintilla tab widget
            return self.widget(new_editor_tab_index)

    def hexview_add(self, file_path: str) -> Any:
        # Initialize the hex-view
        new_hexview = HexView(file_path, self, self.main_form)
        tab_text = "{} (Hex)".format(new_hexview.name)
        new_hexview_tab_index = self.addTab(new_hexview, tab_text)
        # Make new tab visible
        self.setCurrentIndex(new_hexview_tab_index)
        return self.widget(new_hexview_tab_index)

    def markdown_add(
        self, file_path: str, index: int | None = None, line: int | None = None
    ) -> Any:
        # Initialize the markdown viewer
        new_markdown = MarkdownViewer(file_path, self, self.main_form, line=line)
        tab_text = new_markdown.name
        if index is None:
            new_markdown_tab_index = self.addTab(new_markdown, tab_text)
        else:
            new_markdown_tab_index = self.insertTab(index, new_markdown, tab_text)
        # Make new tab visible
        self.setCurrentIndex(new_markdown_tab_index)
        return self.widget(new_markdown_tab_index)

    def switch_to_markdown_view(
        self, index: int | None, line: int | None = None
    ) -> None:
        """Close the editor tab at 'index' and open a markdown viewer in its place

        'line' is the 1-based first line visible in the editor, used to give
        the markdown viewer a comparable starting position.
        """
        if index is None or index < 0 or index >= self.count():
            return
        widget = self.widget(index)
        if not isinstance(widget, CustomEditor):
            return
        if widget.save_path == "":
            self.main_form.display.write_to_statusbar(
                "Document has no file on disk!", 3000
            )
            return
        if line is None:
            line = widget.firstVisibleLine() + 1
        file_path = widget.save_path
        # Close the editor (prompting for modified documents) first
        if self.close_tab(index) == False:
            # The close was cancelled
            return
        # Open the markdown viewer in the same position
        insert_index = min(index, self.count())
        self.main_form.open_file_markdown(
            file_path, tab_widget=self, index=insert_index, line=line
        )

    def switch_to_editor_view(self, index: int | None) -> None:
        """Close the markdown viewer tab at 'index' and open an editor in its place"""
        if index is None or index < 0 or index >= self.count():
            return
        widget = self.widget(index)
        if not isinstance(widget, MarkdownViewer):
            return
        file_path = widget.save_path
        # Close the markdown viewer (not savable, so never prompts)
        self.close_tab(index)
        # Open the editor in the same position
        insert_index = min(index, self.count())
        self.main_form.open_file(file_path, tab_widget=self, index=insert_index)

    terminal_count: int = 0

    def terminal_add(self, shell: str | None = None, cwd: str | None = None) -> Any:
        from gui.terminal import Terminal

        name = "TERMINAL-{}".format(self.terminal_count)
        self.terminal_count += 1
        # Initialize the terminal emulator
        new_terminal = Terminal(self, self.main_form, name, shell=shell, cwd=cwd)
        tab_text = name
        new_terminal_tab_index = self.addTab(new_terminal, tab_text)
        # Follow OSC title changes from the shell
        new_terminal.title_changed.connect(
            functools.partial(self._set_terminal_tab_title, new_terminal)
        )
        # Make new tab visible
        self.setCurrentIndex(new_terminal_tab_index)
        return self.widget(new_terminal_tab_index)

    def _set_terminal_tab_title(self, terminal: Any, title: str) -> None:
        """
        Set the tab title of a terminal following its OSC title changes

        The tab index is looked up by the widget reference at emit time, so
        tabs added/closed/reordered or moved into another window afterwards
        never make the update land on the wrong tab.
        """
        parent: Any = getattr(terminal, "_parent", None)
        if parent is not None:
            parent.set_tab_name(terminal, title)

    def tree_create_tab(self, tree_tab_name: str, tree_type: Any = None) -> Any:
        """Create and initialize a tree display widget"""
        # Initialize the custom editor
        if tree_type != None:
            new_tree_tab = tree_type(self, self.main_form)
        else:
            new_tree_tab = TreeDisplay(self, self.main_form)
        # Add attributes for status of the document
        new_tree_tab.name = tree_tab_name
        new_tree_tab.savable = constants.CanSave.NO
        # Return the reference to the new added tree tab widget
        return new_tree_tab

    def tree_add_tab(self, tree_tab_name: str, tree_type: Any = None) -> Any:
        """Create and initialize a tree display widget"""
        # Initialize the custom editor
        new_tree_tab = self.tree_create_tab(tree_tab_name, tree_type)
        # Add the tree tab to the tab widget
        new_tree_tab_index = self.addTab(new_tree_tab, tree_tab_name)
        # Return the reference to the new added tree tab widget
        return self.widget(new_tree_tab_index)

    def terminal_emulator_add(self, tab_name: str, program: str) -> Any:
        from gui.terminal import Terminal

        new_terminal = Terminal(self, self.main_form, tab_name, shell=program)
        # Add the terminal tab to the tab widget
        new_terminal_tab_index = self.addTab(new_terminal, tab_name)
        # Follow OSC title changes from the shell
        new_terminal.title_changed.connect(
            functools.partial(self._set_terminal_tab_title, new_terminal)
        )
        return self.widget(new_terminal_tab_index)

    def editor_update_margin(self) -> None:
        """
        Update margin width according to the number of lines in the current document
        """
        # Check is the widget is a scintilla custom editor
        current = self.currentWidget()
        if isinstance(current, CustomEditor):
            current.update_margin()  # type: ignore[attr-defined]

    def set_tab_name(self, tab: Any, new_text: str) -> None:
        """
        Set the name of a tab by passing a reference to it
        """
        # Cycle through all of the tabs
        for i in range(self.count()):
            if self.widget(i) == tab:
                # Set the new text of the tab
                self.setTabText(i, new_text)
                break

    def select_tab(
        self, direction: constants.Direction = constants.Direction.RIGHT
    ) -> None:
        """
        Select tab left/right of the currently selected tab
        """
        current_index = self.currentIndex()
        if direction == constants.Direction.RIGHT:
            # Check if the widget is already at the far right
            if current_index < cast(qt.QTabBar, self.tabBar()).count() - 1:
                new_index = current_index + 1
                self.setCurrentIndex(new_index)
        else:
            # Check if the widget is already at the far left
            if current_index > 0:
                new_index = current_index - 1
                self.setCurrentIndex(new_index)

    def move_tab(
        self, direction: constants.Direction = constants.Direction.RIGHT
    ) -> None:
        """
        Change the position of the current tab in the basic widget,
        according to the selected direction
        """
        # Store the current index and widget
        current_index = self.currentIndex()
        # Check the move direction
        if direction == constants.Direction.RIGHT:
            # Check if the widget is already at the far right
            if current_index < cast(qt.QTabBar, self.tabBar()).count() - 1:
                new_index = current_index + 1
                cast(qt.QTabBar, self.tabBar()).moveTab(current_index, new_index)
                # This hack is needed to correctly focus the moved tab
                self.setCurrentIndex(current_index)
                self.setCurrentIndex(new_index)
        else:
            # Check if the widget is already at the far left
            if current_index > 0:
                new_index = current_index - 1
                cast(qt.QTabBar, self.tabBar()).moveTab(current_index, new_index)
                # This hack is needed to correctly focus the moved tab
                self.setCurrentIndex(current_index)
                self.setCurrentIndex(new_index)

    def update_tab_icon(self, tab: Any) -> None:
        if (hasattr(tab, "current_icon") == True) and (tab.current_icon != None):
            self.setTabIcon(self.indexOf(tab), tab.current_icon)

    def _dedup_key(self, widget: Any) -> tuple[Any, Any]:
        """
        Return the ('check_open_file' type, path) identity key used to avoid
        duplicating a document when a tab is moved into a window that already
        contains it. Returns (None, None) for tab types that do not represent
        a reopening of the same document (terminals, tree displays, ...), or
        when the tab has no file path (e.g. a new, unsaved editor).
        """
        if isinstance(widget, CustomEditor) and widget.save_path:
            return constants.FileType.Text, widget.save_path
        elif isinstance(widget, HexView) and widget.save_path:
            return constants.FileType.Hex, widget.save_path
        elif isinstance(widget, MarkdownViewer) and widget.save_path:
            return constants.FileType.Markdown, widget.save_path
        else:
            return None, None

    def _dedup_target_index(self, check_type: Any, check_path: Any) -> int | None:
        """
        Return the index of an already-open tab in this window that represents
        the same document ('check_type', 'check_path'), or None. Scans only
        this window because the dragged tab itself is still in its source
        window and would otherwise shadow the lookup.
        """
        for index in range(self.count()):
            if self._dedup_key(self.widget(index)) == (check_type, check_path):
                return index
        return None

    def _reparent_tab(self, widget: Any, tab_widget: Any) -> None:
        """
        Re-point the '_parent' and 'internals' references of a tab that is
        being moved between windows, including any embedded editors it holds
        (notably the TextDiffer's two editors), so that runtime lookups keep
        targeting the new window. 'widget' is the moved tab, 'tab_widget' is
        the window it is being moved into.
        """
        if hasattr(widget, "_parent"):
            widget._parent = tab_widget
        if getattr(widget, "internals", None) is not None:
            widget.internals.update_tab_widget(tab_widget)
        from gui.textdiffer import TextDiffer

        if isinstance(widget, TextDiffer):
            if getattr(widget, "editor_1", None) is not None:
                self._reparent_tab(widget.editor_1, tab_widget)
            if getattr(widget, "editor_2", None) is not None:
                self._reparent_tab(widget.editor_2, tab_widget)

    def copy_editor_in(
        self, source_tab_widget: Any, source_index: int, focus_name: Any
    ) -> None:
        """Copy another CustomEditor widget into self"""
        # Create a new reference to the source custom editor
        source_widget = source_tab_widget.widget(source_index)
        # Check if the source tab is valid
        if source_widget == None:
            return
        # PlainEditor tabs should not be copied
        if isinstance(source_widget, CustomEditor) == False:
            self.main_form.display.repl_display_message(
                "Only custom editor tabs can be copied!",
                message_type=constants.MessageType.ERROR,
            )
            return
        # Check if the source file already exists in the target basic widget
        check_tab_widget, check_index = self.main_form.check_open_file(
            source_widget.save_path
        )
        if check_index is not None and check_tab_widget is self:
            # File is already open, focus it
            self.setCurrentIndex(check_index)
            return
        # Create a new editor document
        new_widget = self.editor_create_document(source_widget.save_path)
        # Add the copied custom editor to the target basic widget
        new_index = self.addTab(
            new_widget,
            source_tab_widget.tabIcon(source_index),
            source_tab_widget.tabText(source_index),
        )
        # Set focus to the copied widget
        self.setCurrentIndex(new_index)
        # Copy the source editor text and set the lexer accordigly
        source_widget.copy_self(new_widget)
        # Also reset the text change
        self.reset_text_changed(new_index)
        # Set Focus to the copied widget parent
        self.main_form.view.set_window_focus(focus_name)
        # Update the margin in the copied widget
        self.editor_update_margin()

    def move_editor_in(self, source_tab_widget: Any, source_index: int) -> None:
        """Move another CustomEditor widget into self without copying it"""
        moved_widget = source_tab_widget.widget(source_index)
        moved_widget_icon = source_tab_widget.tabIcon(source_index)
        moved_widget_text = source_tab_widget.tabText(source_index)
        # Check if the source tab is valid
        if moved_widget == None:
            return
        # PlainEditor tabs should not evaluate its name
        check_type, check_path = self._dedup_key(moved_widget)
        if check_type is not None:
            # Check if the source file already exists in the target basic widget
            existing_index = self._dedup_target_index(check_type, check_path)
            if existing_index is not None:
                # File is already open, focus it
                self.setCurrentIndex(existing_index)
                return
        # Move the custom editor widget from source to target
        new_index = self.addTab(moved_widget, moved_widget_icon, moved_widget_text)
        # Set focus to the copied widget
        self.setCurrentIndex(new_index)
        # Change the custom editor parent and internal references
        self._reparent_tab(self.widget(new_index), self)
        # Set Focus to the copied widget parent
        self.main_form.view.set_window_focus(source_tab_widget)
        # Update corner widget
        """
        This has to be done multiple times!
        Don't know why yet, maybe the PyQt parent transfer happens in the background???
        """
        for i in range(2):
            self.__signal_editor_tabindex_change(None)
            source_tab_widget.__signal_editor_tabindex_change(None)

    def drag_tab_in(self, source_tab_widget: Any, dragged_widget: Any) -> None:
        """
        Drag another gui.forms.customeditor.CustomEditor widget into self without copying it
        """
        # Validate the source tab by widget reference. The index is re-resolved
        # here (not at drop time) so a tab that vanished in the meantime is
        # ignored instead of moving whatever tab sits at the stale index.
        if source_tab_widget is None or dragged_widget is None:
            return
        source_index = source_tab_widget.indexOf(dragged_widget)
        if source_index == -1:
            return
        dragged_widget_icon = source_tab_widget.tabIcon(source_index)
        dragged_widget_text = source_tab_widget.tabText(source_index)
        # gui.forms.plaineditor.PlainEditor tabs should not evaluate its name
        check_type, check_path = self._dedup_key(dragged_widget)
        if check_type is not None:
            # Check if the source file already exists
            # in the target basic widget
            existing_index = self._dedup_target_index(check_type, check_path)
            if existing_index is not None:
                # File is already open, focus it
                self.setCurrentIndex(existing_index)
                self.main_form.view.set_window_focus(self)
                return
        # Move the custom editor widget from source to target
        source_tab_widget.removeTab(source_tab_widget.indexOf(dragged_widget))
        new_index = self.addTab(
            dragged_widget, dragged_widget_icon, dragged_widget_text
        )

        # Update source tab corner buttons
        def update_source(*args: Any) -> None:
            source_tab = source_tab_widget.currentWidget()
            if (
                source_tab is not None
                and getattr(source_tab, "internals", None) is not None
            ):
                if hasattr(source_tab, "add_corner_buttons"):
                    source_tab.internals.update_corner_widget(source_tab)  # type: ignore[attr-defined]
                    source_tab.internals.remove_corner_groupbox()  # type: ignore[attr-defined]
                    source_tab.add_corner_buttons()  # type: ignore[attr-defined]

        qt.QTimer.singleShot(5, update_source)
        # Set focus to the copied widget
        self.setCurrentIndex(new_index)
        # Change the custom editor parent and internal references
        tab = self.widget(new_index)
        self._reparent_tab(tab, self)

        def update_new(*args: Any) -> None:
            if tab is not None and getattr(tab, "internals", None) is not None:
                tab.internals.update_tab_widget(self)  # type: ignore[attr-defined]
                if hasattr(tab, "add_corner_buttons"):
                    tab.internals.update_corner_widget(tab)  # type: ignore[attr-defined]
                    tab.internals.remove_corner_groupbox()  # type: ignore[attr-defined]
                    tab.add_corner_buttons()  # type: ignore[attr-defined]

        qt.QTimer.singleShot(10, update_new)

        # Reindex the layout and focus the moved tab, so subsequent actions
        # target the window the tab was dropped into.
        self.main_form.view.reindex_all_windows()
        self.main_form.view.set_window_focus(self)

    def tabs(self) -> Iterator[Any]:
        for i in range(self.count()):
            yield self.widget(i)

    def close_all(self) -> None:
        for t in self.tabs():
            self.close_tab(t)

    def remove_from_box(self) -> None:
        main_form = self.main_form
        self.hide()
        self.setParent(None)
        # Repeat deletion for removal of newly emptied boxed
        for b in main_form.get_all_boxes():
            if b.is_empty() and b.objectName() != "Main":
                b.hide()
                b.setParent(None)
        # Reindex all tab widgets
        main_form.view.reindex_all_windows()

    def close_button_show(self) -> None:
        if not hasattr(self, "close_overlay"):
            close_button = StandardButton(
                self,
                self.main_form,
            )
            close_button.setIcon(functions.create_icon("various/close.png"))
            close_button.setIconSize(
                qt.QSize(
                    int(settings.get("tree_display_icon_size") * 2),
                    int(settings.get("tree_display_icon_size") * 2),
                )
            )
            tooltip = "Close this box"
            close_button.setToolTip(tooltip)
            close_button.setStatusTip(tooltip)
            close_button.set_click_function(self.remove_from_box)

            self.close_overlay = create_groupbox_borderless(parent=self)
            self.close_overlay.setAlignment(
                qt.Qt.AlignmentFlag.AlignRight | qt.Qt.AlignmentFlag.AlignVCenter
            )
            layout = qt.QHBoxLayout()
            self.close_overlay.setLayout(layout)
            layout.addWidget(close_button)
            layout.setAlignment(
                qt.Qt.AlignmentFlag.AlignRight | qt.Qt.AlignmentFlag.AlignTop
            )
            self.close_overlay.setParent(self)
        self.close_overlay.show()
        self.close_button_reposition()

    def close_button_hide(self) -> None:
        if hasattr(self, "close_overlay"):
            self.close_overlay.hide()

    def close_button_reposition(self) -> None:
        if hasattr(self, "close_overlay"):
            if self.close_overlay.isVisible():
                self.close_overlay.resize(self.size())

    def check_close_button(self) -> None:
        # Show the close button
        if self.count() == 0 and len(self.main_form.get_all_windows()) > 1:
            self.close_button_show()
            self.close_button_reposition()
        else:
            self.close_button_hide()
