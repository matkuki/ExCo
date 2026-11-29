"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

import os
import os.path
import sys
import traceback
import functools
import textwrap
from typing import Any

import qt
import data
import settings
import functions


def __get_fonts_from_resources() -> list[str]:
    directory = data.fonts_directory
    font_file_list: list[str] = []
    for root, dirs, files in os.walk(directory):
        for file in files:
            if file.lower().endswith((".ttf", ".otf")):
                font_file_list.append(functions.unixify_join(root, file))
    return font_file_list


# Set once the bundled 'resources/fonts' files have been registered with Qt.
# 'QFontDatabase.addApplicationFont' registers a file again on every call, so
# re-running it each time the user changes the application font (the settings
# GUI calls 'set_application_font' on every change) only piled up duplicate
# registrations.
_resource_fonts_registered: bool = False


def _register_resource_fonts() -> None:
    """Register every bundled .ttf/.otf font with Qt, once per process."""
    global _resource_fonts_registered
    if _resource_fonts_registered:
        return
    for file in __get_fonts_from_resources():
        qt.QFontDatabase.addApplicationFont(file)
    _resource_fonts_registered = True


def set_application_font(name: str, size: int) -> None:
    """
    Apply font family 'name' at point size 'size' to the whole application.

    Both arguments are honoured. The function used to overwrite 'name' with
    the stored 'current_font_name' setting and to ignore 'size' entirely,
    reading both back from the settings instead; every caller passes those
    same settings values, so behaviour for them is unchanged.

    A family that is not installed or bundled no longer raises. It used to
    raise "[Fonts] Could not find correct font!", and because 'exco.py' calls
    this before the main window exists, a single bad font name in the user
    settings stopped Ex.Co. from starting at all. Now a warning goes to
    stderr and the font is applied anyway: Qt substitutes the closest
    available family, which keeps the editor usable so the setting can be
    corrected from the settings GUI.
    """
    # Load the fonts from 'resources/fonts'
    _register_resource_fonts()

    # Check if font is properly loaded. The QFontDatabase class now has only
    # static member functions; its constructor has been deprecated.
    search_font_name = name.lower()
    font_found: bool = any(
        search_font_name in fontname.lower() for fontname in qt.QFontDatabase.families()
    )
    if not font_found:
        print(
            f"[Fonts] Font family '{name}' was not found; "
            "Qt will substitute the closest available family.",
            file=sys.stderr,
        )

    # Apply the font for the whole application
    font = qt.QFont(name, int(size))
    application: Any = data.application
    application.setFont(font)
