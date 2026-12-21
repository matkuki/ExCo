"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.

For complete license information of the dependencies, check the 'additional_licenses' directory.

The standard places of the current user and operating system: Home,
Desktop, Documents, Downloads, ..., plus the system and Ex.Co. folders the
tree explorer's Places menu offers.

The list is built in two steps. `gather_sources` reads the machine once (Qt's
`QStandardPaths`, which follows the Windows Known Folders -- OneDrive
redirection included -- the XDG user-dirs on Linux and the macOS defaults,
the environment, the temporary and working directories). `build_places` turns
those inputs into the menu entries without touching Qt or the machine itself
(the directory check is a parameter), so every platform's list can be
checked on any platform.
"""

import os
import tempfile
from typing import Callable, Mapping, NamedTuple

import data
import qt

# The menu groups, in menu order; a separator goes between the groups.
GROUP_USER: str = "user"
GROUP_SYSTEM: str = "system"
GROUP_EXCO: str = "exco"
GROUPS: tuple[str, ...] = (GROUP_USER, GROUP_SYSTEM, GROUP_EXCO)


class Place(NamedTuple):
    """One entry of the Places menu.

    ``path`` is None for Computer (the Windows drive list); ``icon`` names a
    feather glyph.
    """

    label: str
    path: str | None
    icon: str
    group: str


class PlaceSources(NamedTuple):
    """Everything `build_places` reads, so that it needs no machine."""

    # data.platform: "Windows", "Linux", "Darwin", ...
    platform: str
    home: str
    # The user folders by key ("desktop", "documents", ...); None or "" when
    # the platform has none.
    standard: Mapping[str, str | None]
    environment: Mapping[str, str]
    temp: str
    settings_directory: str
    working_directory: str


# The user folders under Home, in menu order: (key, label, feather glyph).
# The label of "videos" is "Movies" on macOS, as Finder names it.
USER_FOLDERS: tuple[tuple[str, str, str], ...] = (
    ("desktop", "Desktop", "monitor"),
    ("documents", "Documents", "file-text"),
    ("downloads", "Downloads", "download"),
    ("pictures", "Pictures", "image"),
    ("music", "Music", "music"),
    ("videos", "Videos", "film"),
)


def normalize(path: str) -> str:
    """Forward slashes and no trailing separator, like the explorer's paths."""
    unified: str = path.replace("\\", "/")
    if len(unified) > 1 and unified.endswith("/") and not unified.endswith(":/"):
        unified = unified.rstrip("/") or "/"
    return unified


def place_key(path: str, windows: bool) -> str:
    """A comparable form of *path* ('C:/Users/x/' and 'c:\\users\\x' match on
    Windows). Pure string work: *windows* says how to compare, not the host."""
    key: str = normalize(path)
    if windows:
        key = key.lower()
        if key.endswith(":"):
            key += "/"
    return key


def build_places(sources: PlaceSources, is_dir: Callable[[str], bool]) -> list[Place]:
    """The places to offer, in menu order, for *sources*.

    A folder that is missing or unreadable (``is_dir`` False) is left out
    rather than offered greyed out. Duplicates are dropped by path, first
    occurrence wins: so a user folder that the platform maps onto Home (an XDG
    folder disabled with "$HOME/", or a Windows folder never set up) is not
    offered a second time, and neither is a working directory that is Home.
    """
    windows: bool = sources.platform == "Windows"
    candidates: list[Place] = []

    def add(label: str, path: str | None, icon: str, group: str) -> None:
        if path is None:
            candidates.append(Place(label, None, icon, group))
        elif path:
            candidates.append(Place(label, normalize(path), icon, group))

    # The user's own folders
    add("Home", sources.home, "home", GROUP_USER)
    for key, label, icon in USER_FOLDERS:
        if key == "videos" and sources.platform == "Darwin":
            label = "Movies"
        add(label, sources.standard.get(key) or "", icon, GROUP_USER)
    if windows:
        # Personal and work OneDrive; the folder name is the useful label
        # ("OneDrive", "OneDrive - Company").
        for variable in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
            folder: str = sources.environment.get(variable, "")
            if folder:
                name: str = os.path.basename(normalize(folder)) or "OneDrive"
                add(name, folder, "cloud", GROUP_USER)

    # The operating system's places
    if windows:
        add("Computer", None, "hard-drive", GROUP_SYSTEM)
    elif sources.platform == "Darwin":
        add("Applications", "/Applications", "grid", GROUP_SYSTEM)
        add("Volumes", "/Volumes", "hard-drive", GROUP_SYSTEM)
    else:
        add("File system", "/", "hard-drive", GROUP_SYSTEM)
        user: str = sources.environment.get("USER", "") or os.path.basename(
            normalize(sources.home)
        )
        if user:
            add("Removable media", "/run/media/" + user, "disc", GROUP_SYSTEM)
            add("Removable media", "/media/" + user, "disc", GROUP_SYSTEM)
    add("Temporary files", sources.temp, "clock", GROUP_SYSTEM)

    # Ex.Co.'s own places
    add("Ex.Co. settings", sources.settings_directory, "settings", GROUP_EXCO)
    add("Working directory", sources.working_directory, "terminal", GROUP_EXCO)

    places: list[Place] = []
    seen: set[str] = set()
    for place in candidates:
        if place.path is not None:
            key = place_key(place.path, windows)
            if key in seen or not is_dir(place.path):
                continue
            seen.add(key)
        places.append(place)
    return places


def is_readable_directory(path: str) -> bool:
    """Whether *path* is a directory the explorer can list."""
    try:
        return os.path.isdir(path) and os.access(path, os.R_OK | os.X_OK)
    except (OSError, ValueError):
        return False


# QStandardPaths location per user-folder key
_QT_LOCATIONS: tuple[tuple[str, str], ...] = (
    ("desktop", "DesktopLocation"),
    ("documents", "DocumentsLocation"),
    ("downloads", "DownloadLocation"),
    ("pictures", "PicturesLocation"),
    ("music", "MusicLocation"),
    ("videos", "MoviesLocation"),
)


def _real(path: str) -> str:
    """*path* resolved (Windows 8.3 short names expanded), '' when empty."""
    if not path:
        return ""
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return path


def gather_sources() -> PlaceSources:
    """Read the inputs of `build_places` from this machine, now."""
    standard: dict[str, str | None] = {}
    for key, location_name in _QT_LOCATIONS:
        location: qt.QStandardPaths.StandardLocation = getattr(
            qt.QStandardPaths.StandardLocation, location_name
        )
        standard[key] = _real(qt.QStandardPaths.writableLocation(location))
    try:
        working_directory: str = os.getcwd()
    except OSError:
        # The working directory was deleted under the process
        working_directory = ""
    return PlaceSources(
        platform=data.platform,
        home=data.home_directory,
        standard=standard,
        environment=dict(os.environ),
        temp=_real(tempfile.gettempdir()),
        settings_directory=_real(data.settings_directory),
        working_directory=working_directory,
    )


def current_places() -> list[Place]:
    """The places to offer on this machine right now."""
    return build_places(gather_sources(), is_readable_directory)
