"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

import os
from typing import Any, Optional

import qt
import constants
import functions
import components.internals

from gui.templates import *
from gui.stylesheets import *


class HexView(qt.QFrame):
    # Class variables
    name: str | None = None
    _parent: Any = None
    main_form: Any = None
    current_icon: Any = None
    internals: Any = None
    savable = constants.CanSave.NO
    save_path: str | None = None
    # Reference to the custom context menu
    context_menu: Any = None

    def __init__(self, file_path: str, parent: Any, main_form: Any) -> None:
        super().__init__(parent)
        self.name = os.path.basename(file_path)
        self.save_path = file_path
        self._parent = parent
        self.main_form = main_form

        self.current_icon = functions.create_icon("various/node_template.png")
        self.internals = components.internals.Internals(parent=self, tab_widget=parent)
        self.internals.update_icon(self)

        # Store the modification time for change detection
        modification_time: Optional[float] = None
        try:
            modification_time = os.path.getmtime(file_path)
        except OSError:
            pass
        self.modification_time = modification_time

        # Take a reference on the file in the shared path watcher; True means
        # this view holds one and gives it back in 'shutdown'. References are
        # counted, so a hex view and an editor of the same file no longer
        # switch the watch off for each other.
        self._added_watch = False
        main_form_tools = getattr(main_form, "tools", None)
        if main_form_tools is not None:
            if main_form_tools.pathwatcher_add(file_path):
                self._added_watch = True

        # Initialize widgets
        self.__initialize_view()

        # Update style
        self.update_style()

        # Show the file data
        self.reload_file()

    def __initialize_view(self) -> None:
        # Initialize view element caches
        self.__cache_views: dict[str, Any] = {}
        self.__cache_labels: dict[str, Any] = {}
        self.__cache_buttons: dict[str, Any] = {}
        self.__cache_comboboxes: dict[str, Any] = {}

        # Layout
        layout = create_layout(layout=LayoutType.Vertical)
        layout.setSizeConstraint(qt.QLayout.SizeConstraint.SetNoConstraint)
        self.setLayout(layout)

        # Scroll area
        scroll_area = create_scroll_area()
        layout.addWidget(scroll_area)
        # Main view
        main_view = create_groupbox_with_layout(
            parent=self,
            name="HexMainView",
            borderless=True,
            layout=LayoutType.Vertical,
        )
        scroll_area.setWidget(main_view)
        self.__cache_views["main"] = main_view
        main_layout = main_view.layout()
        assert main_layout is not None

        # Table cache
        self.cache_table: dict[str, Any] = {}

        ## Main table
        new_table = HexTable(self, self.main_form)
        new_table.setObjectName("MainTable")
        tooltip = "This table is used for displaying hex data."
        new_table.setToolTip(tooltip)
        new_table.setStatusTip(tooltip)
        main_layout.addWidget(new_table)
        self.cache_table["main"] = new_table

    """
    Events
    """

    def keyPressEvent(self, event: qt.QKeyEvent | None) -> None:
        super().keyPressEvent(event)
        self.main_form.view.indication_check()

    def mousePressEvent(self, event: qt.QMouseEvent | None) -> None:
        super().mousePressEvent(event)
        self.main_form.view.indication_check()
        self.main_form.last_focused_widget = self._parent

    def hasFocus(self) -> bool:
        return self.cache_table["main"].hasFocus()

    """
    General
    """

    def show_file_hex_data(self, byte_data: bytes) -> None:
        table = self.cache_table["main"]

        # Clean the model
        model = table.model()
        if model is not None:
            table.setModel(None)
            model.deleteLater()

        # Table Settings
        table.verticalHeader().hide()
        table.setSelectionBehavior(qt.QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(qt.QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionMode(qt.QAbstractItemView.SelectionMode.SingleSelection)
        #        table.itemSelectionChanged.connect(self._table_selection_changed)
        #        table.itemClicked.connect(self._table_item_clicked)

        table.setSortingEnabled(False)
        table.setUpdatesEnabled(False)

        verticalHeader = table.verticalHeader()
        verticalHeader.setSectionResizeMode(qt.QHeaderView.ResizeMode.Fixed)
        horizontalHeader = table.horizontalHeader()
        horizontalHeader.setSectionResizeMode(qt.QHeaderView.ResizeMode.Fixed)

        # Size of a row (usually 16)
        size = 16

        # Parse the data into lists of 'size'
        chunks = [byte_data[x : x + size] for x in range(0, len(byte_data), size)]

        # Add the data
        address = 0
        address_offset = 0
        rows = []
        for row_number, chunk in enumerate(chunks):
            if len(chunk) < size:
                chunk_length = len(chunk)
                chunk_list = [
                    f"{chunk[i]:02x}" if i < chunk_length else " " for i in range(size)
                ]
            else:
                chunk_list = [f"{c:02x}" for c in chunk]
            # Address
            current_address = address + address_offset
            address_offset += size
            address_string = "{:04x}".format(current_address)
            # ASCII string
            ascii_list = []
            for num in chunk:
                char = chr(num)
                if (
                    char
                    in r"""0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ!"#$%&'()*+,-./:;<=>?@[\]^_`{|}~ """
                ):
                    ascii_list.append(char)
                else:
                    ascii_list.append(".")
            ascii_string = "".join(ascii_list)
            # Create row
            row = [address_string] + chunk_list + [ascii_string]
            rows.append(row)

        model = HexTableModel(rows, table)
        table.setModel(model)

        # Column widths
        widths = [
            100,
            *[40 for x in range(size)],
            140,
        ]
        for i, w in enumerate(widths):
            table.setColumnWidth(i, w)

        table.setUpdatesEnabled(True)

    def reload_file(self) -> None:
        assert self.save_path is not None
        with open(self.save_path, "rb") as f:
            content = f.read()
        self.show_file_hex_data(content)
        try:
            self.modification_time = os.path.getmtime(self.save_path)
        except OSError:
            self.modification_time = None

    def update_style(self) -> None:
        # Frame
        self.setStyleSheet(StyleSheetFrame.standard())

        # Table style
        for k, v in self.cache_table.items():
            v.horizontalHeader().setSectionResizeMode(
                qt.QHeaderView.ResizeMode.ResizeToContents
            )
            v.verticalScrollBar().setContextMenuPolicy(
                qt.Qt.ContextMenuPolicy.NoContextMenu
            )
            v.horizontalScrollBar().setContextMenuPolicy(
                qt.Qt.ContextMenuPolicy.NoContextMenu
            )

        # Rest
        for k, v in self.__cache_buttons.items():
            v.update_style()
        for k, v in self.__cache_labels.items():
            v.update_style()
        for k, v in self.__cache_comboboxes.items():
            v.update_style()

    def shutdown(self) -> None:
        if not self._added_watch:
            return
        self._added_watch = False
        tools = getattr(self.main_form, "tools", None)
        if tools is not None:
            tools.pathwatcher_remove(self.save_path)


class HexTable(qt.QTableView):
    def __init__(self, parent: Any, main_form: Any) -> None:
        super().__init__(parent)
        self.main_form = main_form

    def keyPressEvent(self, event: qt.QKeyEvent | None) -> None:
        super().keyPressEvent(event)
        self.main_form.view.indication_check()

    def mousePressEvent(self, event: qt.QMouseEvent | None) -> None:
        super().mousePressEvent(event)
        self.main_form.view.indication_check()
        parent: Any = self.parent()
        while not hasattr(parent, "_parent"):
            parent = parent.parent()
        self.main_form.last_focused_widget = parent._parent


class HexTableModel(qt.QAbstractTableModel):
    def __init__(self, row_data: list[list[str]] | None, parent: Any = None) -> None:
        super().__init__(parent)
        self.__row_data = row_data
        self.__last_index: int = 0
        self.__headers: dict[int, str] = {}
        if (row_data is not None) and (len(row_data) > 0):
            self.__last_index = len(row_data[0]) - 1
            self.__headers = {0: "Address", self.__last_index: "ASCII"}
            for i in range(len(row_data[0]) - 2):
                self.__headers[i + 1] = "{:02x}".format(i)

    def rowCount(self, parent: Any = None) -> int:
        if self.__row_data is None:
            return 0
        return len(self.__row_data)

    def columnCount(self, parent: Any = None) -> int:
        if self.__row_data is None:
            return 0
        return len(self.__row_data[0]) if self.rowCount() else 0

    def data(
        self, index: qt.QModelIndex, role: int = qt.Qt.ItemDataRole.DisplayRole
    ) -> Any:
        if self.__row_data is None:
            return None
        if role == qt.Qt.ItemDataRole.DisplayRole:
            return self.__row_data[index.row()][index.column()]

        elif role == qt.Qt.ItemDataRole.TextAlignmentRole:
            column = index.column()
            if column == self.__last_index:
                return qt.Qt.AlignmentFlag.AlignLeft | qt.Qt.AlignmentFlag.AlignVCenter
            else:
                return (
                    qt.Qt.AlignmentFlag.AlignHCenter | qt.Qt.AlignmentFlag.AlignVCenter
                )

    def headerData(
        self,
        section: int,
        orientation: qt.Qt.Orientation,
        role: int = qt.Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if (
            orientation == qt.Qt.Orientation.Horizontal
            and role == qt.Qt.ItemDataRole.DisplayRole
        ):
            return self.__headers[section]
        return super().headerData(section, orientation, role)
