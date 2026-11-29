"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

from typing import Any

import uuid
import weakref
import qt
import data
import settings

from gui.stylesheets import *


class Menu(qt.QMenu):
    # Every live Menu, so 'update_styles' can restyle them all (e.g. after
    # the menu font setting changes).
    #
    # The values are *weak* references. With a plain dict the cache held a
    # strong reference to every Menu ever made, so none of them could be
    # freed: a menu built per right-click (tab bar, tree, markdown viewer,
    # ...) piled up for the whole session, and '__del__' below could never
    # run. Menus with a Qt parent are kept alive by sip for as long as the
    # parent owns them, so they stay in the cache and keep being restyled.
    # A menu detached with 'setParent(None)' and dropped (the pattern the
    # per-right-click menus use) is now collected and leaves the cache
    # automatically.
    menu_cache: "weakref.WeakValueDictionary[uuid.UUID, Menu]" = (
        weakref.WeakValueDictionary()
    )
    _id: uuid.UUID

    @staticmethod
    def update_styles() -> None:
        delete_list: list[uuid.UUID] = []
        # Iterate over a snapshot: restyling can run Python code that drops
        # the last reference to a menu, and a WeakValueDictionary must not
        # change size while it is being iterated.
        for k, v in list(Menu.menu_cache.items()):
            try:
                v.update_style()
            except Exception:
                delete_list.append(k)
        for d in delete_list:
            Menu.menu_cache.pop(d, None)

    def __del__(self) -> None:
        self.menu_cache.pop(self._id, None)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._id = uuid.uuid4()
        Menu.menu_cache[self._id] = self
        # Set options
        self.setToolTipsVisible(True)
        # Update style
        self.update_style()

    def setStyle(self, *args: Any, **kwargs: Any) -> None:
        super().setStyle(*args, **kwargs)
        self.update_style()

    def update_style(self) -> None:
        # Set the default font
        self.setFont(settings.get_menu_font())


class MenuBar(qt.QMenuBar):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Restyle
        self.update_style()

    def update_style(self) -> None:
        # Set the font from the menu font setting
        self.setFont(settings.get_menu_font())
