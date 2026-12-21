"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.

For complete license information of the dependencies, check the 'additional_licenses' directory.

The icons the operating system shows for executables, read off the GUI thread.

The tree explorer asks for these only for rows it is painting, on a worker
thread: the Windows shell needs 2-30 ms per file the first time. This module
touches no widget and no `QPixmap` (both belong to the GUI thread), only
`QImage`, so it is safe on any thread. The caller turns the images into a
`QIcon` on the GUI thread.
"""

import os
import threading
from typing import Any

import data
import qt

# The attribute SHGFI_USEFILEATTRIBUTES pretends the (unread) file has.
FILE_ATTRIBUTE_NORMAL: int = 0x80


# The kinds the Windows shell draws with an icon of their own (or of their
# type, for libraries and installers) instead of the generic document icon.
OS_ICON_SUFFIXES: frozenset[str] = frozenset(
    {
        ".exe",
        ".scr",
        ".cpl",
        ".com",
        ".lnk",
        ".ico",
        ".cur",
        ".msi",
        ".dll",
        ".sys",
    }
)
# The kinds that may carry an icon of their own. For one that has none,
# Windows draws its generic application icon; the explorer shows its own
# executable icon instead, the same one it shows when reading fails.
PE_ICON_SUFFIXES: frozenset[str] = frozenset({".exe", ".scr", ".cpl", ".com"})


def suffix(name: str) -> str:
    """The lowercase extension of *name*, with its dot ('' for none)."""
    return os.path.splitext(name)[1].lower()


def wants_os_icon(name: str) -> bool:
    """Whether the row of the file *name* shows the shell's icon on Windows."""
    return suffix(name) in OS_ICON_SUFFIXES


def is_pe_icon_file(name: str) -> bool:
    """Whether *name* is an executable that may embed its own icon."""
    return suffix(name) in PE_ICON_SUFFIXES


# The system image list index of Windows' generic application icon (the icon
# of an .exe that has none), once known. Filled by the workers.
_generic_icon_index: int | None = None
_generic_icon_lock: threading.Lock = threading.Lock()


def _system_icon_index(shell: Any, shellcon: Any, path: str, generic: bool) -> int:
    """The system image list index of *path*'s small shell icon (-1 if none).

    With *generic* the file is not read: the shell answers for its suffix.
    """
    flags: int = shellcon.SHGFI_SYSICONINDEX | shellcon.SHGFI_SMALLICON
    attributes: int = 0
    if generic:
        flags |= shellcon.SHGFI_USEFILEATTRIBUTES
        attributes = FILE_ATTRIBUTE_NORMAL
    result: Any
    info: Any
    result, info = shell.SHGetFileInfo(path, attributes, flags)
    if not result or not info:
        return -1
    return int(info[1])


def _has_generic_icon(shell: Any, shellcon: Any, path: str) -> bool:
    """Whether the shell draws *path* with the generic application icon.

    That is what Windows does for an executable that has no icon of its
    own, and the explorer shows its own executable icon for it instead.

    The shell is asked rather than the file, and the comparison is with the
    application icon rather than the icon of *path*'s own type:
    - Counting the icons embedded in the file (`ExtractIconEx`) misses a
      .cpl that embeds none, which Explorer still draws with the Control
      Panel icon (Firewall.cpl, irprops.cpl).
    - The Control Panel icon is the .cpl type's own icon. Comparing with the
      type's icon would therefore take every .cpl for an iconless one.
    """
    global _generic_icon_index
    with _generic_icon_lock:
        generic: int | None = _generic_icon_index
    if generic is None:
        generic = _system_icon_index(shell, shellcon, "file.exe", True)
        if generic < 0:
            return False
        with _generic_icon_lock:
            _generic_icon_index = generic
    return _system_icon_index(shell, shellcon, path, False) == generic


def extract_shell_icon(path: str) -> list[qt.QImage] | None:
    """The small and large shell icons of *path*, or None.

    None means "no icon": not on Windows, pywin32 missing, the shell could
    not read the file, or an executable the shell draws with the generic
    application icon. The caller then keeps its fallback. Never raises.
    """
    if data.platform != "Windows":
        return None
    try:
        import pythoncom
        import win32gui
        from win32com.shell import shell, shellcon  # type: ignore[import-untyped]
    except ImportError:
        return None
    # The shell refuses forward slashes, which is how the explorer's row
    # paths are written.
    native: str = os.path.normpath(path)
    try:
        pythoncom.CoInitialize()
    except Exception:
        return None
    try:
        if is_pe_icon_file(native) and _has_generic_icon(shell, shellcon, native):
            return None
        base_flags: int = shellcon.SHGFI_ICON
        if suffix(native) == ".lnk":
            base_flags |= shellcon.SHGFI_LINKOVERLAY
        images: list[qt.QImage] = []
        for size_flag in (shellcon.SHGFI_SMALLICON, shellcon.SHGFI_LARGEICON):
            result: Any
            info: Any
            result, info = shell.SHGetFileInfo(native, 0, base_flags | size_flag)
            hicon: int = info[0] if info else 0
            if not result or not hicon:
                continue
            try:
                # The stubs type the handle as a voidptr; an int is what
                # pywin32 hands out and what PyQt accepts.
                image: qt.QImage = qt.QImage.fromHICON(hicon)  # type: ignore[arg-type]
            finally:
                win32gui.DestroyIcon(hicon)
            if not image.isNull():
                images.append(image)
        return images or None
    except Exception:
        return None
    finally:
        try:
            pythoncom.CoUninitialize()
        except Exception:
            pass
