"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

import os
import json
import time
import sys
import socket
import functools
import traceback
import multiprocessing
import multiprocessing.connection
from typing import *

import qt
import data
import functions
import components.processcontroller


DEBUG_MODE = False
STATUS_MODE = False


"""
IPC-based communicator
"""
ADDRESS = "localhost"
PORT = 19991
PASSWORD = "ExCo"


def debug_echo(obj: Any, *messages: Any) -> None:
    if DEBUG_MODE:
        print(
            "[{}-{}]".format(obj.__class__.__name__, obj.name),
            " ".join([str(x) for x in messages]),
        )


def status_echo(obj: Any, *messages: Any) -> None:
    if STATUS_MODE:
        print(
            "[{}-{}]".format(obj.__class__.__name__, obj.name),
            " ".join([str(x) for x in messages]),
        )


class CommClient:
    connection: Any = None
    # Callbacks
    receive_callback: Any = None

    def __init__(self, name: str, receive_callback: Any) -> None:
        self.running = False
        self.name = name
        self.receive_callback = receive_callback
        functions.create_thread(self.reinitialize)

    def __del__(self) -> None:
        self.running = False
        if self.connection is not None:
            self.connection.close()

    def reinitialize(self) -> None:
        initialized = False
        while initialized == False:
            try:
                self.connection = multiprocessing.connection.Client(
                    (ADDRESS, PORT), authkey=PASSWORD.encode("utf-8")
                )
                functions.create_thread(self.recv_loop)
                initialized = True
            except KeyboardInterrupt as ke:
                raise ke
            except Exception as ex:
                debug_echo(self, "init error, trying again ...")

    def recv_loop(self) -> None:
        try:
            debug_echo(self, "[CommClient] Receiving ...")
            self.running = True
            while self.running == True:
                if self.connection.poll():
                    status_echo(self, "recv")
                    _data = self.connection.recv()
                    status_echo(self, "recv success")
                    debug_echo(self, "Received:\n{}".format(_data))
                    self.receive_callback(_data)
                else:
                    time.sleep(0.1)
        except Exception as ex:
            debug_echo(self, "recv loop error:\n{}".format(str(ex)))
            self.reinitialize()

    def send(self, message: Any) -> None:
        self.connection.send(message)


class CommListener:
    running: bool = False
    stored_connections: list[tuple[Any, Any]] = []
    connection: Any = None
    # Callbacks
    stopped_callback: Any = None

    def __init__(self, name: str, stopped_callback: Any) -> None:
        self.running = False
        self.name = name
        self.stored_connections = []
        self.connection = None
        self.stopped_callback = stopped_callback
        functions.create_thread(self.connecting_loop)

    def __del__(self) -> None:
        self.running = False
        if self.connection is not None:
            self.connection.close()
        for c in self.stored_connections:
            c[0].close()

    def connecting_loop(self) -> None:
        try:
            with multiprocessing.connection.Listener(
                (ADDRESS, PORT), authkey=PASSWORD.encode("utf-8")
            ) as listener:
                debug_echo(self, "Listening ...")
                self.running = True
                while self.running == True:
                    try:
                        conn = listener.accept()
                        self._create_listening_thread(conn, listener.last_accepted)
                    except socket.timeout:
                        pass
        except Exception as ex:
            debug_echo(self, ex)
            self.running = False
            time.sleep(0.1)
            self.stopped_callback()

    def _create_listening_thread(self, connection: Any, last_accepted: Any) -> None:
        self.stored_connections.append((connection, last_accepted))
        functions.create_thread(self._listen, connection, last_accepted)

    def _listen(self, conn: Any, last_accepted: Any) -> None:
        status_echo(self, "START")
        try:
            while self.running:
                status_echo(self, "listen")
                self.connection = conn
                _data = conn.recv()
                self.connection = None
                status_echo(self, "listen success")
                #                debug_echo(self, "received data:", _data)
                # Resend to all connections
                self.send(_data)
        except Exception:
            self.connection = None
            status_echo(self, "listen error")
            debug_echo(self, f"Connection '{last_accepted[1]}' broken!")
            self.stored_connections.remove((conn, last_accepted))
        status_echo(self, "END")

    def send(self, message: Any) -> None:
        for co, info in self.stored_connections:
            co.send(message)

    def close_connections(self) -> None:
        for co, info in self.stored_connections:
            co.close()


class IpcCommunicator(qt.QObject):
    """
    Object for passing messages between processes/applications
    """

    # Signals
    received: qt.pyqtSignal = qt.pyqtSignal(object)

    # Attributes
    name: str | None = None
    client: CommClient | None = None
    listener: CommListener | None = None
    comm_thread: qt.QThread | None = None

    def __init__(self, name: str) -> None:
        super().__init__()

        self.comm_thread = qt.QThread()
        self.moveToThread(self.comm_thread)
        # Connect the startup function of communicator
        self.comm_thread.started.connect(functools.partial(self.initialize, name))
        # Start the process
        self.comm_thread.start()

    def __del__(self) -> None:
        assert self.comm_thread is not None
        self.comm_thread.exit()
        del self.client
        del self.listener

    def initialize(self, name: str) -> None:
        self.name = name
        self.client = CommClient(self.name, self.receive)
        self.listener = CommListener(self.name, self.listener_stopped)

    def listener_stopped(self) -> None:
        assert self.name is not None
        self.listener = CommListener(self.name, self.listener_stopped)

    def receive(self, message: Any) -> None:
        self.received.emit(message)

    def send_to_server(self, message: Any) -> None:
        assert self.client is not None
        self.client.send((self.name, message))

    def multisend(self, message: Any) -> None:
        assert self.listener is not None
        self.listener.send((self.name, message))

    @qt.pyqtSlot(object)
    def send(self, message: Any) -> None:
        assert self.listener is not None
        if self.listener.running == True:
            self.multisend(message)
        else:
            self.send_to_server(message)


"""
File-based communicator
"""


class FileCommunicator(qt.QObject):
    """
    Object for communicating between processes using files
    """

    # Signals
    received: qt.pyqtSignal = qt.pyqtSignal(object)

    # How long to wait before retrying an inbox file that could not be
    # removed (e.g. briefly locked by a virus scanner).
    RETRY_MS: int = 500

    def __init__(self, name: str, pid: int | None = None) -> None:
        super().__init__()

        self.__name: str = name
        # The PID whose inbox this communicator drains (the tests pass one).
        self.__pid: int = os.getpid() if pid is None else pid
        # Re-entrancy state, per instance (it used to be a class-level lock
        # and queue shared by every instance). A 'received' slot can open a
        # modal dialog; a change seen from inside its event loop is drained
        # once the outer pass is done.
        self.__draining: bool = False
        self.__drain_again: bool = False

        # Watch the settings directory: every inbox file is created there.
        # (Only 'directoryChanged' matters; no single file is watched, so the
        # old 'fileChanged' connection never fired and was removed.)
        self.__file_watcher: qt.QFileSystemWatcher = qt.QFileSystemWatcher(self)
        self.__file_watcher.directoryChanged.connect(self.__directory_changed)
        self.__watch_settings_directory()

        # A message can already be waiting: the PID list is published at
        # startup before the main window (and this communicator) exist, so a
        # second launch in that window wrote its inbox file before anything
        # watched for it, and no event ever came. Drain once the event loop
        # runs -- after the owner has connected 'received'.
        qt.QTimer.singleShot(0, self.__process_change)

    def __watch_settings_directory(self) -> None:
        """(Re-)add the settings directory to the watcher, reporting failure."""
        directory: str = data.settings_directory
        if directory in self.__file_watcher.directories():
            return
        if not os.path.isdir(directory):
            return
        if not self.__file_watcher.addPath(directory):
            print(
                "ExCo: cannot watch '{}'; messages from other Ex.Co. "
                "processes will not arrive.".format(directory),
                file=sys.stderr,
            )

    def __directory_changed(self, path: str) -> None:
        # Qt drops a watched directory that is removed; if '~/.exco' was
        # re-created, watch it again.
        self.__watch_settings_directory()
        self.__process_change()

    def __process_change(self) -> None:
        """Deliver every pending inbox message, oldest first."""
        if self.__draining:
            self.__drain_again = True
            return
        self.__draining = True
        try:
            while True:
                self.__drain_again = False
                for path in components.processcontroller.inbox_message_paths(
                    self.__pid
                ):
                    message: object = self.__take_message(path)
                    if message is None:
                        continue
                    try:
                        self.received.emit(("FileCommunicator", message))
                    except Exception:
                        traceback.print_exc()
                if not self.__drain_again:
                    break
        finally:
            self.__draining = False
        # The PID list may have been rewritten by an instance starting at the
        # same time, without this one in it.
        try:
            components.processcontroller.ensure_registered(self.__pid)
        except Exception:
            traceback.print_exc()

    def __take_message(self, path: str) -> object:
        """Read, close and remove one inbox file; its message, or None.

        The file is removed *before* the message is acted on. This used to
        be the other way round, with the file still open while 'received'
        ran (opening files, possibly a modal dialog): on Windows another
        sender could not replace the inbox meanwhile (PermissionError, so it
        started a full second instance instead), on other systems the
        receiver then deleted that newer, unread message, and a slot that
        raised left the file behind to be delivered again on the next change.
        """
        try:
            with open(path, "r", encoding="utf-8") as handle:
                text: str = handle.read()
        except FileNotFoundError:
            return None
        except OSError:
            traceback.print_exc()
            qt.QTimer.singleShot(self.RETRY_MS, self.__process_change)
            return None
        try:
            os.remove(path)
        except FileNotFoundError:
            return None
        except OSError:
            # Not removable right now: deliver it later rather than twice.
            traceback.print_exc()
            qt.QTimer.singleShot(self.RETRY_MS, self.__process_change)
            return None
        try:
            return json.loads(text)
        except ValueError as error:
            # Removed already, so a malformed file is reported once instead
            # of on every later change in the settings directory.
            print(
                f"ExCo: ignoring malformed IPC message '{path}': {error}",
                file=sys.stderr,
            )
            return None
