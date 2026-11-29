"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

import os
import re
import secrets
import sys
import time
import traceback
from typing import Any

import data
import filefunctions
import functions


PID_FILE: str = functions.unixify_join(data.settings_directory, "pid_list.txt")

# Inbox files in the settings directory. Every message is its own file,
# 'instance_<pid>_<time_ns>_<token>.json': the receiver drains them in name
# (= send) order and removes each one *before* acting on it. There used to be
# a single 'instance_<pid>.json' per receiver, which every sender overwrote:
# two senders in quick succession (several files opened at once from the file
# manager start one Ex.Co. process each) lost all but the last message, and
# on Windows a sender could not replace the inbox at all while the receiver
# still had it open. The legacy single-file name is still read, for messages
# from an older sender.
_INBOX_NAME: "re.Pattern[str]" = re.compile(
    r"^instance_(\d+)(?:_\d+_[0-9a-f]+)?\.json$"
)


def is_pid_running(pid: int) -> bool:
    import psutil

    try:
        if not psutil.pid_exists(pid):
            return False

        process = psutil.Process(pid)
        if not process.is_running():
            return False

        name = process.name().lower()
        # P0-4 fix (Autor: OpenCode / Big Pickle): the old check was
        # `if "python" in name or "exco":`, which was always true and made every
        # PID look like a live Ex.Co. instance.
        # P1-3 fix (Autor: OpenCode / Big Pickle): a frozen Ex.Co. process is
        # named ExCo.exe, while a source checkout runs under a generic
        # python.exe, so require exco.py in its command line; unrelated Python
        # jobs must not keep the IPC instance list alive.
        if "exco" in name:
            return True
        if "python" not in name:
            return False
        try:
            cmdline: list[str] = [
                str(arg).replace("\\", "/").lower() for arg in process.cmdline()
            ]
        except Exception:
            return False
        return any(os.path.basename(arg) == "exco.py" for arg in cmdline)
    except Exception:
        return False


def _read_pid_list() -> list[int]:
    """The PIDs in the PID file, in file order (newest first), without duplicates."""
    pids: list[int] = []
    if os.path.isfile(PID_FILE):
        with open(PID_FILE, "r", encoding="utf-8") as f:
            for line in f:
                pid_str = line.strip()
                if pid_str.isdigit() and int(pid_str) not in pids:
                    pids.append(int(pid_str))
    return pids


def get_running_pids() -> list[int]:
    """The live Ex.Co. PIDs, newest first.

    'check_opened_excos' writes the starting instance's PID first, so the
    file order is the start order, newest first. It used to be returned
    sorted by PID number, which says nothing about age.
    """
    return [pid for pid in _read_pid_list() if is_pid_running(pid)]


def inbox_path(pid: int) -> str:
    """The legacy single inbox file of *pid* (read, never written any more)."""
    return functions.unixify_join(data.settings_directory, f"instance_{pid}.json")


def inbox_message_path(pid: int) -> str:
    """A fresh, unique inbox file name for one message to *pid*.

    The nanosecond timestamp makes the names sort in send order; the token
    keeps two senders in the same nanosecond apart.
    """
    return functions.unixify_join(
        data.settings_directory,
        f"instance_{pid}_{time.time_ns():020d}_{secrets.token_hex(4)}.json",
    )


def inbox_message_paths(pid: int) -> list[str]:
    """The pending inbox files of *pid*, oldest first (the legacy file first)."""
    try:
        names: list[str] = os.listdir(data.settings_directory)
    except OSError:
        return []
    legacy: str = f"instance_{pid}.json"
    found: list[str] = sorted(
        name for name in names if name != legacy and _inbox_owner(name) == pid
    )
    if legacy in names:
        found.insert(0, legacy)
    return [functions.unixify_join(data.settings_directory, name) for name in found]


def _inbox_owner(file_name: str) -> int | None:
    """The receiver PID an inbox file name is addressed to, or None."""
    match = _INBOX_NAME.match(file_name)
    return int(match.group(1)) if match else None


def send_to_instance(pid: int, message: dict[str, Any]) -> str:
    """Write *message* to a new inbox file of *pid*; return the file's path."""
    path = inbox_message_path(pid)
    # P1-4 fix (Autor: OpenCode / Big Pickle): publish through the shared atomic
    # JSON writer so a crash cannot leave a half-written inbox message.
    filefunctions.write_json_file(path, message, indent=4)
    return path


# How long 'send_to_newest' waits for the receiver to take its message before
# it falls back to the legacy inbox name (see '_hand_over').
HANDOVER_WAIT_S: float = 3.0


def _hand_over(pid: int, path: str, wait_s: float) -> None:
    """Make sure an Ex.Co. of an older version can read *path* too.

    An older receiver only reads the single 'instance_<pid>.json', so a
    per-message file would never be read by it, and the file this process
    handed over would never open. Wait up to *wait_s* for the receiver to
    take the file (a current one does that within milliseconds); if it is
    still there, rename it to the legacy name, which every version reads.
    Renaming (instead of copying) keeps it a single delivery: a current
    receiver that is merely slow reads the legacy name just as well. Nothing
    is ever deleted, so a receiver that is still starting gets it either way.
    """
    deadline: float = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if not os.path.exists(path):
            return  # taken
        time.sleep(0.05)
    legacy: str = inbox_path(pid)
    if os.path.exists(legacy):
        return  # another legacy message is pending; never overwrite it
    try:
        os.replace(path, legacy)
    except FileNotFoundError:
        pass  # taken in the meantime
    except OSError:
        traceback.print_exc()


def send_to_newest(message: dict[str, Any], wait_s: float | None = None) -> int | None:
    """Send *message* to the most recently started other live instance.

    Returns its PID, or None when no other instance is running. Opening a
    file from outside used to 'broadcast' it, so with two instances running
    the file opened in both. *wait_s* (default HANDOVER_WAIT_S) is how long
    to wait for the receiver to take the message, see '_hand_over'.
    """
    own_pid: int = os.getpid()
    for pid in get_running_pids():
        if pid != own_pid:
            path: str = send_to_instance(pid, message)
            _hand_over(pid, path, HANDOVER_WAIT_S if wait_s is None else wait_s)
            return pid
    return None


def broadcast(message: dict[str, Any], exclude_self: bool = True) -> list[int]:
    own_pid = os.getpid()
    targets: list[int] = []
    for pid in get_running_pids():
        if exclude_self and pid == own_pid:
            continue
        send_to_instance(pid, message)
        targets.append(pid)
    return targets


def ensure_registered(pid: int) -> bool:
    """Put *pid* back into the PID file if it is missing; True if it was added.

    Two instances starting at the same time both read the PID file, prepend
    themselves and write it back; the last writer wins and the other instance
    drops out of the list, so it is never sent an "open" message again. A
    running instance calls this whenever the settings directory changes (the
    PID file being rewritten is such a change) and re-adds itself *at the
    end*: it is older than the instances listed before it.
    """
    try:
        listed: list[int] = _read_pid_list()
    except OSError:
        return False
    if pid in listed:
        return False
    live: list[int] = [p for p in listed if is_pid_running(p)]
    write_result = filefunctions.write_to_file(
        "\n".join(str(p) for p in live + [pid]), PID_FILE
    )
    if isinstance(write_result, Exception):
        print(
            f"ExCo: cannot re-register in the PID list: {write_result}", file=sys.stderr
        )
        return False
    return True


def _cleanup_stale_inboxes(live_pids: set[int]) -> None:
    for fname in os.listdir(data.settings_directory):
        owner: int | None = _inbox_owner(fname)
        if owner is not None and owner not in live_pids:
            try:
                os.remove(os.path.join(data.settings_directory, fname))
            except OSError:
                pass


def check_opened_excos() -> int:
    try:
        live_pids = get_running_pids()
        all_pids = [str(os.getpid())] + [str(p) for p in live_pids if p != os.getpid()]

        # P1-4 fix (Autor: OpenCode / Big Pickle): the PID list is written
        # atomically and a failed write is raised instead of being ignored.
        write_result = filefunctions.write_to_file("\n".join(all_pids), PID_FILE)
        if isinstance(write_result, Exception):
            raise write_result

        _cleanup_stale_inboxes(set(int(p) for p in all_pids))

        return len(all_pids)
    except (OSError, TypeError, ValueError) as error:
        # P2-4 fix (Autor: OpenCode / Big Pickle): a bare handler used to turn
        # every failure into -1 without evidence. Keep the return contract but
        # leave the context in the redirected output log.
        traceback.print_exc()
        print(f"ExCo: PID list refresh failed: {error}", file=sys.stderr)
        return -1
