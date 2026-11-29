"""
Standalone CLI to send messages to running Ex.Co. instance(s).

Reads ~/.exco/pid_list.txt to discover live instances, writes JSON
to a new inbox file per target (~/.exco/instance_{PID}_<time>_<token>.json).

Usage:
    python exco_send_message.py open file1.py file2.py
    python exco_send_message.py open --line 42 main.py
    python exco_send_message.py show
    python exco_send_message.py --raw '{"command":"open","arguments":["f.py"],"line":42}'
    python exco_send_message.py --pid 1234 open file.py
"""

import argparse
import json
import os
import secrets
import stat
import sys
import time

SETTINGS_DIR = os.path.join(os.path.expanduser("~"), ".exco")
PID_FILE = os.path.join(SETTINGS_DIR, "pid_list.txt")


def _read_pids() -> list[int]:
    if not os.path.isfile(PID_FILE):
        return []
    pids = []
    with open(PID_FILE, "r") as f:
        for line in f:
            pid = line.strip()
            if pid.isdigit():
                pids.append(int(pid))
    return pids


def _atomic_write_json(path: str, message: dict) -> None:
    """Write a complete inbox file or leave the previous one untouched.

    P1-4 fix (Autor: OpenCode / Big Pickle): the external sender uses the same
    temp-file/fsync/rename contract as the in-process IPC writer.
    """
    directory = os.path.dirname(os.path.abspath(path))
    temp_path = os.path.join(directory, f".exco-write-{secrets.token_hex(8)}.tmp")
    data = json.dumps(message, indent=4, ensure_ascii=False).encode("utf-8")
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(temp_path, flags, 0o666)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(temp_path, stat.S_IMODE(os.stat(path).st_mode))
        except OSError:
            pass
        os.replace(temp_path, path)
        temp_path = ""
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass


def send_to_instance(pid: int, message: dict) -> None:
    # One file per message, named like 'processcontroller.inbox_message_path'
    # ('instance_<pid>_<time_ns>_<token>.json'): the receiver drains them in
    # send order. The single 'instance_<pid>.json' this used to overwrite lost
    # a message whenever two senders wrote before the receiver had read.
    name = f"instance_{pid}_{time.time_ns():020d}_{secrets.token_hex(4)}.json"
    _atomic_write_json(os.path.join(SETTINGS_DIR, name), message)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Send messages to running Ex.Co. instance(s)"
    )
    parser.add_argument(
        "command",
        nargs="?",
        choices=["open", "show"],
        help="Built-in command: open <files...> or show",
    )
    parser.add_argument(
        "arguments",
        nargs="*",
        help="Arguments for the command (e.g. file paths)",
    )
    parser.add_argument(
        "--line",
        type=int,
        default=None,
        help="Line number to jump to (only for open command)",
    )
    parser.add_argument(
        "--raw",
        type=str,
        metavar="JSON",
        help="Raw JSON message",
    )
    parser.add_argument(
        "--pid",
        type=int,
        default=None,
        help="Target specific PID (default: all)",
    )

    args = parser.parse_args()

    if args.raw:
        try:
            message = json.loads(args.raw)
        except json.JSONDecodeError as e:
            print(f"Invalid JSON: {e}", file=sys.stderr)
            sys.exit(1)
    elif args.command:
        arguments = args.arguments
        if args.command == "open":
            # The receiving instance resolves a relative path against *its*
            # working directory, not this script's, so a relative path opened
            # the wrong file or none. Send absolute paths. (--raw messages are
            # passed through untouched.)
            arguments = [os.path.abspath(path) for path in arguments]
        message = {"command": args.command, "arguments": arguments}
        if args.line is not None:
            message["line"] = args.line
    else:
        parser.print_help()
        sys.exit(1)

    pids = [args.pid] if args.pid is not None else _read_pids()
    if not pids:
        print("No running Ex.Co. instances found.", file=sys.stderr)
        sys.exit(1)

    for pid in pids:
        send_to_instance(pid, message)
        print(f"Sent to PID {pid}: {json.dumps(message)}")


if __name__ == "__main__":
    main()
