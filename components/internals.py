"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

import re
import math
import typing
import importlib
import traceback
from typing import Any

import qt
import data
import settings
import functions


class Internals:
    """
    Icon manipulator for a widget inside a basic widget
    """

    _parent: Any = None
    __tab_widget: Any = None
    corner_groupbox: qt.QGroupBox | None = None
    __id_counter: int = 0
    __id: int = 0
    __module_customeditor: Any = None
    __module_plaineditor: Any = None
    __module_tabwidget: Any = None
    __module_textdiffer: Any = None

    def __init__(
        self,
        parent: Any = None,
        tab_widget: Any = None,
        forced_id: int | None = None,
    ) -> None:
        self._parent = parent
        self.__tab_widget = tab_widget
        if forced_id:
            self.__id = forced_id
        else:
            self.__id = Internals.__id_counter
        Internals.__id_counter += 1

        self.__module_customeditor = importlib.import_module("gui.customeditor")
        self.__module_plaineditor = importlib.import_module("gui.plaineditor")
        self.__module_tabwidget = importlib.import_module("gui.tabwidget")
        self.__module_textdiffer = importlib.import_module("gui.textdiffer")

    def __del__(self) -> None:
        self.remove_corner_groupbox()

    def get_id(self) -> int:
        return self.__id

    def set_icon(self, obj: Any, icon: Any) -> None:
        """
        Set the current icon and update it by sending the signal to the
        parent basic widget
        """
        obj.current_icon = icon
        self.update_icon(obj)

    def update_tab_widget(self, new_tab_widget: Any) -> None:
        self.__tab_widget = new_tab_widget

    def update_icon(self, obj: Any) -> None:
        try:
            self.__tab_widget.parent()
        except Exception:
            traceback.print_exc()
            self.__del__()
            return
        """
        Update the current icon and update it by sending the signal to the 
        parent basic widget
        """
        tab_widget = self.__tab_widget
        if isinstance(obj, self.__module_customeditor.CustomEditor):
            if isinstance(tab_widget, self.__module_tabwidget.TabWidget):
                tab_widget.update_tab_icon(obj)
                self.update_corner_widget(obj)
            elif isinstance(tab_widget, self.__module_textdiffer.TextDiffer):
                tab_widget._parent.update_tab_icon(obj)
        elif isinstance(obj, self.__module_plaineditor.PlainEditor):
            if isinstance(tab_widget, self.__module_tabwidget.TabWidget):
                tab_widget.update_tab_icon(obj)
        elif hasattr(obj, "_parent") and obj.current_icon is not None:
            obj._parent.update_tab_icon(obj)

    def update_corner_widget(self, obj: Any) -> bool | None:
        if self.corner_groupbox is not None:
            try:
                self.__tab_widget.parent()
            except Exception:
                self.__del__()
                return None
            tab_widget = self.__tab_widget
            self.show_corner_groupbox(tab_widget)
            return True
        else:
            return False

    def remove_corner_groupbox(self) -> None:
        if self.corner_groupbox is None:
            return
        self.corner_groupbox = None

    def create_corner_button(
        self, icon: Any, tooltip: str, function: Any
    ) -> qt.QToolButton:
        button = qt.QToolButton()
        if isinstance(icon, qt.QIcon):
            button.setIcon(icon)
        else:
            button.setIcon(functions.create_icon(icon))
        button.setPopupMode(qt.QToolButton.ToolButtonPopupMode.InstantPopup)
        button.setToolTip(tooltip)
        button.clicked.connect(function)
        return button

    def add_corner_button(
        self,
        icon: Any,
        tooltip: str,
        function: Any,
        index: int | None = None,
    ) -> int | None:
        try:
            self.__tab_widget.parent()
        except Exception:
            self.__del__()
            return None
        # Create the group box for buttons if needed
        reinit = False
        layout: qt.QLayout | None = None
        if self.corner_groupbox is not None:
            try:
                layout = self.corner_groupbox.layout()
            except Exception:
                reinit = True
        if self.corner_groupbox is None or reinit == True:
            self.corner_groupbox = qt.QGroupBox(self.__tab_widget)
            corner_layout = qt.QHBoxLayout()
            corner_layout.setSpacing(0)
            corner_layout.setContentsMargins(0, 0, 0, 0)
            self.corner_groupbox.setLayout(corner_layout)
            self.corner_groupbox.setStyleSheet("QGroupBox{border: 0px;}")
            self.corner_groupbox.show()
        # Add the button (left-to-right; index 0 is the leftmost button)
        button = self.create_corner_button(icon, tooltip, function)
        layout = self.corner_groupbox.layout()
        assert isinstance(layout, qt.QBoxLayout)
        button_index = index if index is not None else layout.count()
        layout.insertWidget(button_index, button)
        self._restyle_corner_button_icons(layout)
        return button_index

    def _restyle_corner_button_icons(self, layout: qt.QLayout) -> None:
        for i in range(layout.count()):
            item = layout.itemAt(i)
            if item is None:
                continue
            widget = item.widget()
            if not isinstance(widget, qt.QToolButton):
                continue
            if settings.get("custom_menu_scale") is not None:
                widget.setIconSize(
                    qt.QSize(
                        settings.get("custom_menu_scale"),
                        settings.get("custom_menu_scale"),
                    )
                )

    def restyle_corner_button_icons(self) -> None:
        if self.corner_groupbox is None:
            return
        layout = self.corner_groupbox.layout()
        if layout is None:
            return
        for i in range(layout.count()):
            item = layout.itemAt(i)
            if item is None:
                continue
            widget = item.widget()
            if not isinstance(widget, qt.QToolButton):
                continue
            if settings.get("custom_menu_scale") is not None:
                widget.setIconSize(
                    qt.QSize(
                        settings.get("custom_menu_scale"),
                        settings.get("custom_menu_scale"),
                    )
                )

    def update_corner_button_icon(self, icon: Any, index: int = 0) -> None:
        if self.corner_groupbox is None:
            return
        layout = self.corner_groupbox.layout()
        if layout is None:
            return
        item = layout.itemAt(index)
        if item is None:
            return
        widget = item.widget()
        if not isinstance(widget, qt.QToolButton):
            return
        if isinstance(icon, qt.QIcon):
            widget.setIcon(icon)
        else:
            widget.setIcon(functions.create_icon(icon))

    def show_corner_groupbox(self, tab_widget: Any) -> None:
        if self.corner_groupbox is None:
            return
        try:
            tab_widget.setCornerWidget(self.corner_groupbox)
            self.corner_groupbox.show()
            self.corner_groupbox.setStyleSheet("QGroupBox {border: 0px;}")
        except Exception:
            pass
