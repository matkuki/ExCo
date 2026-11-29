"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

##  FILE DESCRIPTION:
##      Module used to save, load, ... settings of Ex.Co.

import json
import os
import os.path
import shutil
import copy
import sys
import threading
import traceback
from collections import UserDict
from typing import Any, Callable, cast

import data
import filefunctions

import functions
import settings.constants
import settings.functions


def _validate_session_group(group: Any, source: str, require_mk1_files: bool) -> None:
    """Validate one legacy session group before any storage is mutated.

    P2-3 fix (Autor: OpenCode / Big Pickle): MK-0/MK-1/MK-2 loaders used to
    index nested dictionaries directly. A truncated or hand-edited legacy file
    could therefore raise halfway through a migration after some settings had
    already been replaced. Validation is read-only and runs first.
    """
    if not isinstance(group, dict):
        raise ValueError(f"{source}: session group is not an object")
    if not isinstance(group.get("name"), str):
        raise ValueError(f"{source}: session group has no name")
    if not isinstance(group.get("chain"), list):
        raise ValueError(f"{source}: session group 'chain' is not a list")
    if not isinstance(group.get("sessions", {}), dict):
        raise ValueError(f"{source}: session group 'sessions' is not an object")
    if not isinstance(group.get("groups", {}), dict):
        raise ValueError(f"{source}: session group 'groups' is not an object")

    for child in group.get("groups", {}).values():
        _validate_session_group(child, source, require_mk1_files)

    for session_name, session in group.get("sessions", {}).items():
        if not isinstance(session_name, str) or not isinstance(session, dict):
            raise ValueError(f"{source}: invalid session '{session_name}'")
        if not isinstance(session.get("name"), str):
            raise ValueError(f"{source}: session '{session_name}' has no name")
        if not isinstance(session.get("chain"), list):
            raise ValueError(f"{source}: session '{session_name}' has no chain")
        if require_mk1_files:
            for window_key in (
                "main-window-files",
                "upper-window-files",
                "lower-window-files",
            ):
                window = session.get(window_key)
                if not isinstance(window, dict) or not isinstance(
                    window.get("files"), list
                ):
                    raise ValueError(
                        f"{source}: session '{session_name}' has no '{window_key}.files'"
                    )


def _validate_migration_data(
    settings_data: Any, source: str, require_mk1_files: bool = False
) -> dict[str, Any]:
    """Return validated legacy settings data, or raise ValueError."""
    if not isinstance(settings_data, dict):
        raise ValueError(f"{source}: settings root is not an object")
    sessions = settings_data.get("stored_sessions")
    if not isinstance(sessions, dict):
        raise ValueError(f"{source}: 'stored_sessions' is not an object")
    _validate_session_group(sessions.get("main"), source, require_mk1_files)
    return settings_data


def _validate_mk0_data(old_data: Any, source: str) -> dict[str, Any]:
    """Validate the dictionary returned by the MK-0 Python settings parser."""
    if not isinstance(old_data, dict):
        raise ValueError(f"{source}: settings root is not an object")
    for key in ("theme", "recent_files", "sessions", "context_menu_functions"):
        if key not in old_data:
            raise ValueError(f"{source}: missing '{key}'")
    if not isinstance(old_data["recent_files"], list):
        raise ValueError(f"{source}: 'recent_files' is not a list")
    if not isinstance(old_data["sessions"], dict):
        raise ValueError(f"{source}: 'sessions' is not an object")
    if not isinstance(old_data["context_menu_functions"], dict):
        raise ValueError(f"{source}: 'context_menu_functions' is not an object")
    for name, session in old_data["sessions"].items():
        if not isinstance(name, str) or not isinstance(session, dict):
            raise ValueError(f"{source}: invalid session '{name}'")
    return old_data


class SettingsManipulator:
    """
    Object that will be used for saving, loading, ... all of the Ex.Co. settings
    """

    __error_lock: bool = False

    def __error_check(self) -> bool:
        if self.__error_lock:
            raise Exception("[Settings] An error occurred during loading of settings!")
        return False

    def __init__(self) -> None:
        # Set the current active settings file path
        self.active_settings_file: str = functions.unixify_join(
            data.settings_directory, settings.constants.settings_filename["mark-3"]
        )
        active_settings_file_exists: str | None = self.check_settings_file(
            self.active_settings_file
        )

        # Create storage
        self.storage: SettingsStorage = SettingsStorage(
            file_path=self.active_settings_file,
            default_settings=settings.constants.default_settings,
        )

        # Create the session manipulator
        self.sessions: Sessions = Sessions(self)

        # Create the settings file path
        functions.create_directory(data.settings_directory)
        self.set("settings_filename_with_path", self.active_settings_file)

        # Check if the settings file exists
        if active_settings_file_exists is None:
            old_files: dict[str, str] = {}
            for k, v in settings.constants.settings_filename.items():
                old_files[k] = functions.unixify_join(data.settings_directory, v)
            try:
                if os.path.isfile(old_files["mark-2"]):
                    # Convert MK-II setting file to to MK-III
                    self.__load_mk2(old_files["mark-2"])
                elif os.path.isfile(old_files["mark-1"]):
                    # P0-1 fix (Autor: OpenCode / Big Pickle): an MK-1-only
                    # upgrade must open mark-1, not the absent mark-2 path.
                    # Convert MK-I setting file to MK-III
                    self.__load_mk1(old_files["mark-1"])
                elif os.path.isfile(old_files["mark-0"]):
                    # Convert MK-0 setting file to to MK-1
                    self.__load_mk0(old_files["mark-0"])
                else:
                    self.sessions.set_sessions(self.sessions.get_sessions())
            except (
                OSError,
                ImportError,
                SyntaxError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
            ) as error:
                # P2-3 fix (Autor: OpenCode / Big Pickle): a malformed legacy
                # file no longer aborts startup or partially replaces settings.
                # The old file is never written or deleted on this path; start
                # from defaults and let the normal loader create MK-3 storage.
                traceback.print_exc()
                print(
                    f"ExCo: legacy settings migration failed ({error}); "
                    "the old file was left untouched.",
                    file=sys.stderr,
                )
                self.storage.data.clear()
                self.storage.update_without_saving(
                    copy.deepcopy(settings.constants.default_settings)
                )
                # Keep the active MK-3 path: default_settings was computed at
                # import time and can still point at the real user directory.
                self.set("settings_filename_with_path", self.active_settings_file)
                self.sessions.set_sessions(
                    copy.deepcopy(
                        settings.constants.default_settings["stored_sessions"]
                    )
                )
        # Load the settings from the settings file
        self.load_settings()
        # Also correct the install-location keys when the load above failed
        # (on success 'load_settings' has done this already).
        self.__apply_runtime_paths()

    def __apply_runtime_paths(self) -> None:
        """
        Point 'application-directory' and 'resources-directory' at the Ex.Co.
        installation that is running now.

        The two keys are part of 'default_settings', so they are saved into
        the user's settings file, and saved values win over the defaults on
        load. After Ex.Co. was moved or reinstalled, the session source
        loader ('Sessions.exco_restore') and the About dialog went on using
        the *old* location. They are not user preferences, so the live values
        always replace the stored ones. The values are written straight into
        the in-memory storage: no save, no change notification, and no
        dependency on the settings error lock.
        """
        self.storage.data["application-directory"] = data.application_directory
        self.storage.data["resources-directory"] = data.resources_directory

    def __load_mk0(self, old_file_path: str) -> None:
        oldsettings: Any = None
        try:
            import settings.old.settings as oldsettings_module

            oldsettings = oldsettings_module
        except ImportError as error:
            # P2-4 fix (Autor: OpenCode / Big Pickle): a missing legacy parser
            # is a real diagnostic, not an invisible reason to lose sessions.
            print(
                f"ExCo: MK-0 settings parser is unavailable: {error}", file=sys.stderr
            )
        if oldsettings is None:
            self.sessions.set_sessions(self.sessions.get_sessions())
            return
        old_data = _validate_mk0_data(
            oldsettings.parse_settings_file(old_file_path), old_file_path
        )
        for k, v in old_data["sessions"].items():
            v["Name"] = k
        self.set("theme", old_data["theme"])
        self.set("recent_files", old_data["recent_files"])
        self.set("stored_sessions", old_data["sessions"])
        self.set("context_menu_functions", old_data["context_menu_functions"])

    def __load_mk1(self, old_file_path: str) -> None:
        # Load data from file
        settings_data: dict[str, Any] = _validate_migration_data(
            cast(dict[str, Any], functions.load_json_file(old_file_path)),
            old_file_path,
            require_mk1_files=True,
        )
        # P2-3 fix (Autor: OpenCode / Big Pickle): the complete MK-1 shape is
        # checked above, before update_without_saving can touch live settings.
        # Update storage
        self.storage.update_without_saving(settings_data)
        # Persist the migrated data once; see 'update_without_saving'.
        self.storage.save()
        # Overwrite settings with the active settings file
        self.set("settings_filename_with_path", self.active_settings_file)

        def recurse_groups(item: dict[str, Any]) -> None:
            # Sessions
            if "sessions" in item.keys():
                for k, v in item["sessions"].items():
                    new_session: dict[str, Any] = {
                        "name": v["name"],
                        "chain": v["chain"],
                        "layout": None,
                    }
                    layout = json.loads(settings.constants.default_layout)
                    windows: dict[str, Any] = {
                        "main-window-files": layout["BOXES"]["0"]["BOX-H"]["0"][
                            "BOX-V"
                        ]["0"]["TABS"],
                        "upper-window-files": layout["BOXES"]["0"]["BOX-H"]["1"][
                            "BOX-V"
                        ]["0"]["BOX-H"]["0"]["TABS"],
                        "lower-window-files": layout["BOXES"]["0"]["BOX-H"]["1"][
                            "BOX-V"
                        ]["1"]["BOX-H"]["0"]["TABS"],
                    }
                    for kk, vv in windows.items():
                        files = v[kk]["files"]
                        for f in files:
                            if isinstance(f, dict):
                                vv[f["path"]] = [
                                    "CustomEditor",
                                    0,
                                    [
                                        f["line"],
                                        f["index"],
                                        f["first-visible-line"],
                                    ],
                                ]
                            else:
                                vv[f] = ["CustomEditor", 0, [0, 0, 0]]
                    new_session["layout"] = layout
                    for kk, vv in windows.items():
                        v.pop(kk)
                    v["layout"] = layout
            # Groups
            if "groups" in item.keys():
                for k, v in item["groups"].items():
                    recurse_groups(v)

        sessions = settings_data["stored_sessions"]
        recurse_groups(sessions["main"])
        self.set("settings_filename_with_path", self.active_settings_file)
        self.sessions.set_sessions(sessions)

    def __load_mk2(self, old_file_path: str) -> None:
        # Load data from file
        settings_data: dict[str, Any] = _validate_migration_data(
            cast(dict[str, Any], functions.load_json_file(old_file_path)),
            old_file_path,
        )
        # P2-3 fix (Autor: OpenCode / Big Pickle): validate first so a truncated
        # MK-2 file cannot leave a half-migrated settings storage behind.
        # Update storage
        self.storage.update_without_saving(settings_data)
        # Persist the migrated data once; see 'update_without_saving'.
        self.storage.save()
        # Overwrite settings with the active settings file
        self.set("settings_filename_with_path", self.active_settings_file)
        # Update the settings to the new file
        self.sessions.set_sessions(settings_data["stored_sessions"])

    def get(self, name: str) -> Any:
        return self.storage[name]

    def set(self, name: str, value: Any) -> None:
        if self.__error_check():
            return

        self.storage[name] = value

    def add_change_listener(self, callback: Callable[[str, Any], None]) -> None:
        """
        Register a callback to be invoked as callback(key, value) after
        any real settings change is saved to disk.
        """
        self.storage.add_change_listener(callback)

    def remove_change_listener(self, callback: Callable[[str, Any], None]) -> None:
        """
        Unregister a previously registered settings change callback.
        """
        self.storage.remove_change_listener(callback)

    def check_settings_file(self, settings_file_path: str) -> str | None:
        """
        Check if the settings file exists
        """
        return functions.test_text_file(settings_file_path)

    def get_settings_file(self) -> str:
        return self.get("settings_filename_with_path")

    def clear_recent_files(self) -> None:
        if self.__error_check():
            return

        self.set("recent_files", [])

    def load_settings(self, latch_on_error: bool = True) -> bool:
        """
        Load all setting from the settings file.

        Args:
            latch_on_error: When True (the start-up load in '__init__'), a
                failure sets the error lock. After that every 'set()' raises,
                so a settings file that could not be read is never
                overwritten with defaults. Pass False for a *refresh* of
                settings that already loaded fine (see 'Sessions.get_group').
                A failure then keeps the in-memory settings (nothing is
                reset to defaults) and does not latch the lock.

        A successful load clears the error lock again: the storage then
        mirrors the file on disk, so writing it back is safe.

        Why the distinction: 'Sessions.get_group' re-reads the file on every
        session lookup. When every failure latched the lock, one transient
        read error (e.g. the file briefly locked on Windows while another
        Ex.Co. instance replaced it) disabled saving settings for the rest
        of the session.
        """
        # A failed refresh restores this, so it never changes the lock state
        lock_before_load: bool = self.__error_lock
        try:
            # Load data from file
            settings_data: dict[str, Any] = cast(
                dict[str, Any],
                functions.load_json_file(self.get("settings_filename_with_path")),
            )

            # Update storage
            self.storage.update_without_saving(settings_data)
            # The file was read and parsed and the storage now mirrors it, so
            # writing settings back is safe again: lift a lock that an earlier
            # failed load may have set (see the docstring). This has to happen
            # here, *before* 'set_sessions' below, which saves through 'set()'
            # and would otherwise raise on the still-latched lock, making a
            # successful reload impossible. A failure later in this method
            # (e.g. a missing "stored_sessions") latches the lock again in the
            # handler below.
            self.__error_lock = False
            # The install-location keys must describe the code that is
            # running now, not whatever was saved earlier.
            self.__apply_runtime_paths()

            # Sessions
            self.sessions.set_sessions(settings_data["stored_sessions"])

            # Check if old-style session file
            if self.sessions.check_old_style_sessions():
                self.sessions.set_sessions(self.sessions.get_sessions())
            # Return success
            return True
        except (
            OSError,
            UnicodeError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
        ) as error:
            # P2-4 fix (Autor: OpenCode / Big Pickle): only data/file failures
            # latch the error lock; every failure now leaves a traceback and the
            # offending path in the output log.
            traceback.print_exc()
            print(
                f"ExCo: failed to load '{self.storage.get('settings_filename_with_path')}': {error}",
                file=sys.stderr,
            )
            # Set the error flag, unless this was only a refresh of settings
            # that are already loaded (see the docstring): a failed refresh
            # leaves the lock exactly as it was before the attempt.
            self.__error_lock = True if latch_on_error else lock_before_load
            # Return error
            return False

    def add_recent_file(self, new_file: str) -> None:
        """
        Add a new file to the recent file list
        """
        if self.__error_check():
            return

        # Replace back-slashes to forward-slashes on Windows
        if data.platform == "Windows":
            new_file = new_file.replace("\\", "/")

        max_count: int = self.get("max-number-of-recent-files")
        current_list: list[str] = self.get("recent_files").copy()

        # Trim the list down to the maximum allowed length
        while len(current_list) > max_count:
            current_list.pop(0)

        # The file is already at the top, nothing changes
        if current_list and current_list[-1] == new_file:
            return

        # Remove every existing occurrence, then push the file to the top
        while new_file in current_list:
            current_list.remove(new_file)
        current_list.append(new_file)
        # Keep the list within the maximum length after the append
        while len(current_list) > max_count:
            current_list.pop(0)

        self.set("recent_files", current_list)

    def save_last_layout(self, layout: Any) -> None:
        if self.__error_check():
            return

        filepath = os.path.join(
            data.settings_directory, self.get("last-layout-filename")
        )
        with open(filepath, "w+", encoding="utf-8") as f:
            f.write(json.dumps(layout, indent=2, ensure_ascii=False))


class Sessions:
    def __init__(self, parent: SettingsManipulator) -> None:
        # Store the parent reference
        self.__parent: SettingsManipulator = parent

        # Initialize an empty sessions list
        self.__sessions: dict[str, Any] = {"main": self.create_empty_session_group()}

    def check_old_style_sessions(self) -> bool:
        if "main" not in self.__sessions.keys():
            new_sessions: dict[str, Any] = {
                "main": {
                    "name": "main",
                    "chain": [],
                    "groups": {},
                    "sessions": {},
                }
            }
            for k, v in sorted(self.__sessions.items(), key=lambda x: x[0].lower()):
                group = new_sessions["main"]
                for g in v["Group"]:
                    if g not in group["groups"].keys():
                        group["groups"][g] = {
                            "name": g,
                            "chain": [],
                            "groups": {},
                            "sessions": {},
                        }
                        if group["chain"] is not None:
                            for x in group["chain"]:
                                group["groups"][g]["chain"].append(x)
                        group["groups"][g]["chain"].append(g)
                    group = group["groups"][g]
                if k not in group["sessions"].keys():
                    group["sessions"][k] = {
                        "name": k,
                        "chain": [],
                        "main-window-files": v["Main window files"],
                        "upper-window-files": v["Upper window files"],
                        "lower-window-files": v["Lower window files"],
                    }
                    if group["chain"] is not None:
                        for x in group["chain"]:
                            group["sessions"][k]["chain"].append(x)
            self.__sessions = new_sessions
            return True
        return False

    def set_sessions(self, new_sessions: dict[str, Any]) -> None:
        self.__sessions = new_sessions
        self.store_sessions()

    def store_sessions(self) -> None:
        self.__parent.set("stored_sessions", self.__sessions)

    def get_sessions(self) -> dict[str, Any]:
        return self.__sessions

    def create_empty_session(
        self, name: str = "", chain: list[str] | None = None, layout: Any = ""
    ) -> dict[str, Any]:
        if chain is None:
            chain = []
        return {
            "name": name,
            "chain": chain,
            "layout": layout,
        }

    def create_empty_session_group(
        self,
        name: str = "",
        chain: list[str] | None = None,
        groups: dict[str, Any] | None = None,
        sessions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if chain is None:
            chain = []
        if groups is None:
            groups = {}
        if sessions is None:
            sessions = {}
        return {"name": name, "chain": chain, "groups": groups, "sessions": sessions}

    def add_session(
        self,
        session_name: str,
        session_group_chain: list[str],
        layout: Any,
    ) -> None:
        """
        Add a new session to the stored session list
        """
        # Create the new session object
        new_session = self.create_empty_session(
            name=session_name,
            chain=session_group_chain,
            layout=layout,
        )
        # Add/replace the session in the dictionary
        group = self.__sessions["main"]
        for c in new_session["chain"]:
            group = group["groups"][c]
        group["sessions"][session_name] = new_session
        # Save the new settings
        self.store_sessions()

    def add_group(self, group_name: str, group_chain: list[str]) -> None:
        """
        Add a new group to the stored session list
        """
        # Create the new group object
        new_group = self.create_empty_session_group(
            name=group_name, chain=group_chain, groups={}, sessions={}
        )
        # Add/replace the session in the dictionary
        group = self.__sessions["main"]
        for c in group_chain:
            group = group["groups"][c]
        group["groups"][group_name] = new_group
        # Save the new settings
        self.store_sessions()

    def remove_session(self, session_to_remove: dict[str, Any]) -> bool:
        """
        Remove a session from the stored session list
        """
        group = self.__sessions["main"]
        for c in session_to_remove["chain"]:
            group = group["groups"][c]
        if session_to_remove["name"] in group["sessions"].keys():
            # Remove the session from the stored session list
            group["sessions"].pop(session_to_remove["name"])
            # Save the new settings
            self.store_sessions()
            return True
        # Signal that the session was not removed
        return False

    def remove_group(self, remove_group: dict[str, Any]) -> bool:
        """
        Remove an entire group from the stored session list
        """
        group = self.__sessions["main"]
        if len(remove_group["chain"]) > 0:
            for c in remove_group["chain"]:
                group = group["groups"][c]
        if remove_group["name"] in group["groups"].keys():
            # Remove the session from the stored session list
            group["groups"].pop(remove_group["name"])
            # Save the new settings
            self.store_sessions()
            return True
        # Signal that the group was not removed
        return False

    def sort_sessions(self) -> None:
        """
        Sort the stored sessions alphabetically by name
        """
        # Create a new empty dict
        sorted_sessions: dict[str, Any] = {}
        # Add sorted keys
        for k in sorted(self.__sessions.keys(), key=lambda x: x.lower()):
            sorted_sessions[k] = self.__sessions[k]
        # Sort the stored sessions
        self.__sessions = sorted_sessions

    def get_session(self, name: str, chain: list[str]) -> dict[str, Any] | None:
        """
        Look up a stored session by name and ancestor group chain.

        Returns None when a group in the chain is missing or when the group
        holds no session of that name.
        """
        group = self.get_group(chain)
        if group is None:
            return None
        return group["sessions"].get(name)

    def get_group(self, chain: list[str]) -> dict[str, Any] | None:
        """
        Look up a stored group by its ancestor group chain.

        Returns None when any group in the chain is missing, instead of
        raising KeyError out of a Qt slot.
        """
        # Update sessions. This is a refresh of already-loaded settings, so a
        # transient read failure must not latch the settings error lock.
        self.__parent.load_settings(latch_on_error=False)

        group = self.__sessions.get("main")
        if group is None:
            return None
        for c in chain:
            group = group["groups"].get(c)
            if group is None:
                return None
        return group

    def rename_group(self, group: dict[str, Any], new_group_name: str) -> None:
        """
        Rename a group and rewrite the ancestor chains of all its descendants.

        A group is never a member of its own chain: the chain holds the
        ancestor groups only. The group's own name therefore sits at index
        len(group["chain"]) of every descendant chain, while the group
        itself is shorter than that index and has to be left alone.
        """

        def rewrite_chain(grp: dict[str, Any], new_name: str, in_level: int) -> None:
            if in_level < len(grp["chain"]):
                grp["chain"][in_level] = new_name
            for child_group in grp["groups"].values():
                rewrite_chain(child_group, new_name, in_level)
            for session in grp["sessions"].values():
                if in_level < len(session["chain"]):
                    session["chain"][in_level] = new_name

        level = len(group["chain"])
        rewrite_chain(group, new_group_name, level)
        group["name"] = new_group_name


class SettingsStorage(UserDict[str, Any]):
    """
    A simple settings manager that loads/saves settings from a JSON file.
    Settings are saved to the file only when a value genuinely changes,
    or on initial load if the file doesn't exist/is corrupted.

    When setting or updating, if a value is a dictionary and the existing
    value for that key is also a dictionary, they are recursively merged.
    """

    def __init__(
        self,
        file_path: str,
        default_settings: dict[str, Any],
        print_func: Callable[[str], None] = print,
    ) -> None:
        """
        Initializes the Settings manager.

        Args:
            file_path (str): The absolute path to the JSON file where settings
                             will be stored.
            default_settings (Dict[str, Any]): A dictionary of default settings.
                                               These will be used if the settings file
                                               doesn't exist or is empty.
                                               Must not be None.
            print_func (Callable[[str], None], optional): A custom function to use
                                                           for printing messages.
                                                           Defaults to the built-in print().
        """
        super().__init__()
        self.file_path: str = file_path
        if default_settings is None:
            raise Exception("Default settings are needed here!")
        self.__default_settings: dict[str, Any] = default_settings
        self.__print: Callable[[str], None] = print_func
        # Callbacks invoked as callback(key, value) after any real setting change
        self.change_listeners: list[Callable[[str, Any], None]] = []

        self.__load()

    def echo(self, message: str) -> None:
        """
        Custom print method for the Settings class, using the provided print_func.

        Args:
            message (str): The message string to print.
        """
        self.__print(message)

    def __backup_file(self) -> None:
        # Create a copy of the settings file
        settings_file = self.file_path
        settings_copy = (
            f"{settings_file}.{functions.get_default_datetime_formatted_string()}.bak"
        )
        shutil.copy(settings_file, settings_copy)

    def __load(self) -> None:
        """
        Loads settings from the JSON file. If the file doesn't exist or is invalid,
        it uses the default settings and saves them to the file immediately.
        """
        if not os.path.exists(self.file_path):
            self.echo(
                f"Settings file not found at '{self.file_path}'.\nUsing default settings.\n"
            )
            # Use the intelligent update to set defaults, enabling recursive merging
            # if default_settings contains nested dicts
            self.data.clear()  # Ensure data is empty before applying defaults
            self.update(
                self.__default_settings, _initial_load=True
            )  # Pass a flag to prevent saving here
            # The initial load ensures default settings are applied and saved if needed
            if (
                self.data != self.__default_settings
            ):  # Only save if something was actually changed/merged
                self.__save()
            elif not os.path.exists(
                self.file_path
            ):  # Ensure a file is written if it truly didn't exist
                self.__save()
            return

        try:
            with open(self.file_path, "r", encoding="utf-8") as f:
                loaded_data = json.load(f)
                # First, apply defaults. Then, apply loaded data on top, merging recursively.
                self.data.clear()  # Clear existing data to ensure defaults are the base
                self.update(self.__default_settings, _initial_load=True)
                self.update(loaded_data, _initial_load=True)  # Merge loaded data
                if (
                    self.data != loaded_data
                ):  # If merging changed something from purely loaded
                    self.__save()  # Save if the merge process modified something
        except json.JSONDecodeError:
            self.echo(
                f"Error decoding JSON from '{self.file_path}'.\n"
                "File might be corrupted.\n"
                f"Using default settings and overwriting the file.\n"
                f"A backup copy will be created of the invalid file!\n"
            )

            # Create a copy of the invalid settings file
            self.__backup_file()

            self.data.clear()
            self.update(self.__default_settings, _initial_load=True)
            self.__save()
        except Exception as e:
            self.echo(
                f"An unexpected error occurred while loading settings from '{self.file_path}':\n  -> {e}.\n"
                f"Using default settings.\n"
            )

            # Create a copy of the invalid settings file
            self.__backup_file()

            self.data.clear()
            self.update(self.__default_settings, _initial_load=True)
            self.__save()

    def __save(self) -> None:
        """
        Immediately writes the current settings to the JSON file.
        """
        try:
            os.makedirs(os.path.dirname(self.file_path), exist_ok=True)
            filefunctions.write_json_file(self.file_path, self.data)
            self.echo(f"Settings saved to '{self.file_path}'.")
        except Exception as e:
            self.echo(f"Error saving settings to '{self.file_path}': {e}'")

    def __setitem__(self, key: str, value: Any) -> None:
        """
        Overrides the dictionary's __setitem__ method to save settings
        only if the value truly changes or it's a new key.
        For mutable types (dict, list, set, tuple), performs deep comparison
        and stores a deep copy to prevent external mutations.
        """
        changed = False

        # Check if both existing and new values are mutable types that need deep comparison
        if key in self.data:
            existing = self.data[key]

            # Handle dict, list, tuple: deep recursive comparison
            if isinstance(existing, (dict, list, tuple)) and isinstance(
                value, (dict, list, tuple)
            ):
                if type(existing) is type(value) and self._deep_equal(existing, value):
                    return
                self.echo(f"Setting '{key}' ({type(value).__name__}) updated.")
                super().__setitem__(key, copy.deepcopy(value))
                changed = True

            # Handle sets
            elif isinstance(existing, set) and isinstance(value, set):
                if existing == value:
                    return
                self.echo(f"Setting '{key}' (set) updated.")
                super().__setitem__(key, copy.deepcopy(value))
                changed = True

            # Handle all other types (including immutable types)
            else:
                if existing == value:
                    return
                self.echo(f"Setting '{key}' changed.")
                # Deep copy mutable types, direct assignment for immutable
                if isinstance(value, (dict, list, set)):
                    super().__setitem__(key, copy.deepcopy(value))
                else:
                    super().__setitem__(key, value)
                changed = True
        else:
            # New key
            self.echo(f"Setting '{key}' added.")
            # Deep copy mutable types to prevent external mutations
            if isinstance(value, (dict, list, set, tuple)):
                super().__setitem__(key, copy.deepcopy(value))
            else:
                super().__setitem__(key, value)
            changed = True

        if changed:
            self.__save()
            self._notify_change(key)

    def _deep_equal(self, a: Any, b: Any) -> bool:
        """Recursive deep equality for nested dict/list/tuple structures."""
        if type(a) is not type(b):
            return False
        if isinstance(a, dict):
            if len(a) != len(b):
                return False
            return all(k in b and self._deep_equal(v, b[k]) for k, v in a.items())
        if isinstance(a, (list, tuple)):
            if len(a) != len(b):
                return False
            return all(self._deep_equal(v1, v2) for v1, v2 in zip(a, b))
        return a == b

    def __delitem__(self, key: str) -> None:
        """
        Overrides the dictionary's __delitem__ method to save settings
        only if the key-value pair was actually deleted.
        """
        if key in self.data:
            self.echo(f"Setting '{key}' deleted.")  # Message updated
            super().__delitem__(key)
            self.__save()
        else:
            self.echo(
                f"Attempted to delete non-existent setting '{key}'. No action, no save."
            )
            raise KeyError(f"'{key}' not found in settings.")

    def _deep_merge(
        self, base: dict[str, Any], overlay: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Recursively merge *overlay* into *base*, returning the result.

        Keys present in *overlay* overwrite those in *base*. When both values are
        dicts, they are merged recursively rather than replaced, so that new
        keys added to a default nested dict (e.g. a new keyboard shortcut) are
        preserved even when the user's saved settings predate them.
        """
        result = dict(base)
        for key, value in overlay.items():
            if (
                key in result
                and isinstance(result[key], dict)
                and isinstance(value, dict)
            ):
                result[key] = self._deep_merge(result[key], value)
            else:
                result[key] = value
        return result

    def update(  # type: ignore[override]
        self, other: Any = None, _initial_load: bool = False, **kwargs: Any
    ) -> None:
        """
        Overrides the update method to save settings only if the data truly changes.
        If a value is a dictionary and the existing item is also a dictionary,
        it performs a recursive update.
        """
        _changed = False
        changed_keys: list[str] = []

        def _set_item_and_check_change(key: str, value: Any) -> None:
            nonlocal _changed, changed_keys
            if key in self.data and self.data[key] == value:
                return
            super(SettingsStorage, self).__setitem__(key, value)
            _changed = True
            if key not in changed_keys:
                changed_keys.append(key)

        if other:
            other_items = other.items() if hasattr(other, "keys") else other
            for key, value in other_items:
                if (
                    key in self.data
                    and isinstance(self.data[key], dict)
                    and isinstance(value, dict)
                ):
                    merged = self._deep_merge(self.data[key], value)
                    if merged != self.data[key]:
                        self.data[key] = merged
                        _changed = True
                        if key not in changed_keys:
                            changed_keys.append(key)
                else:
                    _set_item_and_check_change(key, value)

        for key, value in kwargs.items():
            if (
                key in self.data
                and isinstance(self.data[key], dict)
                and isinstance(value, dict)
            ):
                merged = self._deep_merge(self.data[key], value)
                if merged != self.data[key]:
                    self.data[key] = merged
                    _changed = True
                    if key not in changed_keys:
                        changed_keys.append(key)
            else:
                _set_item_and_check_change(key, value)

        if _changed and not _initial_load:
            self.__save()
            for key in changed_keys:
                self._notify_change(key)

    def update_without_saving(self, other: Any = None, **kwargs: Any) -> None:
        """
        Updates the settings without triggering a save operation.
        Useful for batch updates where you'll manually call save() later.
        This method will *not* perform recursive dictionary merging.
        It will overwrite entire dictionaries if present in 'other' or 'kwargs'.

        The values are written straight into 'self.data'. The old version
        called 'UserDict.update', which assigns through the overridden
        '__setitem__', so it *did* save the whole file to disk and notify
        every change listener once per changed key: the opposite of what the
        name and this docstring promise. A migration rewrote the settings
        file once per key. A caller that needs the result on disk must call
        'save()' afterwards: a following 'set(...)' does NOT do it when the
        value it sets already equals the stored one (that is exactly the case
        for 'stored_sessions' after a migration, which therefore called
        'save()' explicitly).

        Mutable values are deep-copied, as '__setitem__' does, so a caller
        that keeps mutating its own dict cannot change the stored settings
        behind the storage's back.
        """
        incoming: dict[str, Any] = {}
        if other:
            incoming.update(other.items() if hasattr(other, "keys") else other)
        incoming.update(kwargs)
        for key, value in incoming.items():
            self.data[key] = copy.deepcopy(value)
        self.echo("Settings updated without saving to disk.")

    def save(self) -> None:
        """Write the current in-memory settings to disk now (one write)."""
        self.__save()

    def clear(self) -> None:
        """
        Overries the clear method to save settings only if there were items to clear.
        """
        if self.data:  # Only save if data was cleared
            self.echo("All settings cleared.")
            super().clear()
            self.__save()
        else:
            self.echo("Settings were already empty. No clear action, no save.")

    def add_change_listener(self, callback: Callable[[str, Any], None]) -> None:
        """
        Register a callback to be invoked as callback(key, value) after
        any real settings change is saved to disk.
        """
        if callback not in self.change_listeners:
            self.change_listeners.append(callback)

    def remove_change_listener(self, callback: Callable[[str, Any], None]) -> None:
        """
        Unregister a previously registered settings change callback.
        """
        if callback in self.change_listeners:
            self.change_listeners.remove(callback)

    def _notify_change(self, key: str) -> None:
        for listener in self.change_listeners:
            try:
                listener(key, self.data.get(key))
            except Exception:
                pass

    def set_default(self, key: str, value: Any) -> None:
        """
        Sets a default value for a setting if it doesn't already exist.
        If the default value is a dictionary and the existing item is also
        a dictionary, it performs a recursive update.
        This will save if the key is new or a nested dict is merged.
        """
        if key not in self:
            self.echo(f"Setting default '{key}' applied.")
            self[key] = (
                value  # Use self[key] to trigger __setitem__ (which handles recursion)
            )
        elif isinstance(self.data.get(key), dict) and isinstance(value, dict):
            # If default is a dict and existing is a dict, attempt to merge
            initial_snapshot = json.dumps(self.data[key], sort_keys=True)
            self.data[key].update(value)  # This performs the merge
            if json.dumps(self.data[key], sort_keys=True) != initial_snapshot:
                self.echo(f"Setting default '{key}' (nested dict) merged.")
                self.__save()
            else:
                self.echo(
                    f"Setting '{key}' already exists and merge resulted in no changes, default not applied."
                )
        else:
            self.echo(f"Setting '{key}' already exists, default not applied.")
