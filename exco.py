"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

##  FILE DESCRIPTION:
##      Execute this file to start Ex.Co.

import os
import sys
import argparse
import traceback
from typing import Any
import qt
import data
import settings
import functions
import components.processcontroller

# The heavy GUI modules (gui.mainwindow, fonts, signal dispatcher, ...) are
# imported inside 'main' once it is certain this process becomes a full
# instance: a process that only hands its files over to a running instance
# never pays for them.


def parse_arguments():
    """
    Parse Ex.Co. command line arguments
    """

    # Nested function for input file parsing
    def parse_file_list(files_string):
        return files_string.split(";")

    # Initialize the argument parser
    arg_parser = argparse.ArgumentParser()
    # Version number
    arg_parser.add_argument(
        "-v",
        "--version",
        action="version",
        version="Ex.Co. Version: {:s}".format(data.application_version),
    )
    # Debug mode
    arg_parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        default=False,
        dest="debug_mode",
        # The flag is still used: 'main' skips 'functions.output_redirect()'
        # when it is set, so stdout/stderr stay on the console instead of
        # going to '~/.exco/output/output.txt'. The help used to say "Not
        # used anymore", which was wrong.
        help="Enable debug mode: keep stdout/stderr on the console "
        "instead of redirecting them to the output log file.",
    )
    # Logging mode
    arg_parser.add_argument(
        "-l",
        "--logging",
        action="store_true",
        default=False,
        dest="logging_mode",
        help="Show the logging window on startup.",
    )
    # Logging mode
    arg_parser.add_argument(
        "-n",
        "--new",
        action="store_true",
        default=False,
        dest="new_document",
        help="""
                  Create a new document in the main window on startup.
                  This flag can be overriden with the --files flag.
                  """,
    )
    # Add a file group to the argument parser
    file_group = arg_parser.add_argument_group("input file options")
    # Input files
    file_group.add_argument(
        "-f",
        "--files",
        type=parse_file_list,
        help="""
                    List of files to open on startup, separated
                    by semicolons (';'). This flag overrides the --new flag.
                    """,
    )
    # Single file argument
    help_string = "Single file passed as an argument, "
    help_string += 'Used for openning files with a desktops "Open with..." functionality'
    file_group.add_argument(
        "single_file", action="store", nargs="?", default=None, help=help_string
    )
    parsed_options = arg_parser.parse_args()
    return parsed_options


def _configure_altgr_platform() -> None:
    """Let Windows report AltGr as Qt.GroupSwitchModifier.

    Windows delivers AltGr as Ctrl+Alt, so a menu shortcut on that
    combination (Ctrl+Alt+F = focus tree filter) matches the character
    keydown and consumes it: the layout character ('[' on the Slovenian
    layout) never reaches the editor. The platform option has to be in
    place before the QApplication is created.
    """
    if sys.platform != "win32":
        return
    platform = os.environ.get("QT_QPA_PLATFORM", "")
    if platform in ("", "windows"):
        os.environ["QT_QPA_PLATFORM"] = "windows:altgr"
    elif platform.startswith("windows:") and "altgr" not in platform.split(":"):
        os.environ["QT_QPA_PLATFORM"] = platform + ":altgr"


def main():
    """
    Main function of Ex.Co.
    """

    # No uncaught exception may ever take the application down: PyQt6 aborts
    # the process when an exception escapes a slot while 'sys.excepthook' is
    # the default. Install the hooks before anything else and independently of
    # the output redirection below: '--debug' skips the redirect, and a failure
    # of the redirect was only printed, so in both cases the hook was missing.
    functions.install_exception_hooks()

    # Check arguments
    options = parse_arguments()
    data.command_line_options = options
    if options.debug_mode == True:
        data.debug_mode = True
    else:
        # Redirect output to a file
        try:
            functions.output_redirect()
        except Exception:
            traceback.print_exc()
    if options.logging_mode == True:
        data.logging_mode = True
    # Build the list of files to open on startup.
    # 'options.files' is already a list: argparse runs 'parse_file_list' on
    # the --files string. The single positional file is appended to it. This
    # code used to call '.split(";")' on that list, so passing both --files
    # and a positional file (e.g. 'exco.py -f "a.txt;b.txt" c.txt') crashed
    # with AttributeError before the GUI started.
    file_arguments: list[str] | None = None
    candidate_files: list[str] = list(options.files or [])
    if options.single_file is not None:
        candidate_files.append(options.single_file)
    # Drop the empty entries a stray or trailing ';' produces ("a.txt;"),
    # and make every path absolute. The list may be broadcast to an Ex.Co.
    # instance that is already running (see below), and that instance would
    # resolve a relative path against its own working directory, not this
    # process's, and so open the wrong file or none at all.
    candidate_files = [os.path.abspath(f) for f in candidate_files if f.strip() != ""]
    if candidate_files:
        file_arguments = candidate_files

    # Process control. Hand the request to the most recently started running
    # instance (it used to be broadcast, so with two instances running a file
    # opened in both). Only a process that goes on to run as a full instance
    # registers itself in the PID list: this process used to register first,
    # and so was listed while it merely handed a message over and exited.
    if settings.get("open-new-files-in-open-instance"):
        other_instances: list[int] = [
            pid
            for pid in components.processcontroller.get_running_pids()
            if pid != os.getpid()
        ]
        if other_instances:
            _data: dict[str, Any] = (
                {"command": "open", "arguments": file_arguments}
                if file_arguments is not None
                else {"command": "show", "arguments": None}
            )
            try:
                if components.processcontroller.send_to_newest(_data) is not None:
                    return
            except Exception:
                # Falling through starts a second full instance; leave a trace
                # of why the running one could not be reached.
                traceback.print_exc()
    components.processcontroller.check_opened_excos()

    # Create QT application, needed to use QT forms. This has to happen
    # before the first widget or font is created; nothing above needs it.
    _configure_altgr_platform()
    app = qt.QApplication(sys.argv)
    # Save the Qt application to the global reference
    data.application = app
    # Create a proxy style
    data.application.setStyle("Fusion")

    # Imported only now, see the note at the top of the module
    # (aliases: a plain 'import a.b' in here would make 'components' a local
    # name and break the 'components.processcontroller' uses above)
    import components.fonts as exco_fonts
    import components.signaldispatcher as exco_signaldispatcher
    import components.thesquid as exco_thesquid
    import gui.mainwindow as exco_mainwindow

    # Set default application font
    exco_fonts.set_application_font(
        settings.get("current_font_name"),
        settings.get("current_font_size"),
    )
    # Global signal dispatcher
    data.signal_dispatcher = exco_signaldispatcher.GlobalSignalDispatcher()

    # Create the main window, pass the filename that may have been passed as an argument.
    # There is no running application to keep alive yet if this fails, so
    # report it (log + dialog) and exit with an error code, instead of letting
    # the traceback end the process unannounced.
    try:
        main_window = exco_mainwindow.MainWindow(
            new_document=options.new_document,
            logging=data.logging_mode,
            file_arguments=file_arguments,
        )
        exco_thesquid.TheSquid.init_objects(main_window)
        main_window.import_user_functions()
        main_window.show()
    except Exception:
        functions.exception_hook(*sys.exc_info())
        try:
            qt.QMessageBox.critical(
                None,
                "Ex.Co.",
                "Ex.Co. could not start. The error was written to:\n"
                + functions.output_get_file(),
            )
        except Exception:
            pass
        functions.output_backup()
        sys.exit(1)
    result = app.exec()
    functions.output_backup()
    sys.exit(result)


# Check if this is the main executing script
if __name__ == "__main__":
    main()
elif "__main__" in __name__:
    # cx_freeze mangles the __name__ variable,
    # but it still contains '__main__'
    main()
