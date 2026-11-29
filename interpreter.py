"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

##  FILE DESCRIPTION:
##      Python Interactive Interpreter (Read-Eval-Print-Loop) functionality

import code
import os
import re
import subprocess
import sys
import threading
import traceback
from typing import Any

import data
import settings

import constants


class CustomInterpreter(code.InteractiveInterpreter):
    """
    SubClassed InteractiveInterpreter object
    """

    # Class variables (class variables >> this means that these variables are shared accross instances of this class)
    # Modules that will be used by default by the interactive interpreter
    modules = [
        "sys",
        "os",
        "os.path",
        "re",
        "subprocess",
        "threading",
        "functools",
        "itertools",
        "inspect",
        "collections",
        # The PyQt4 modules and 'global_module' that used to be listed here do
        # not exist (PyQt6 is the only supported binding), so every REPL start
        # ran four failing imports and silently discarded the errors.
    ]
    # Not None if an exception occurs during the eval_command function
    eval_error = None
    # Dictionary of constants
    dict_const_references = dict(
        OK=constants.FileStatus.OK,
        MODIFIED=constants.FileStatus.MODIFIED,
        FOUND=constants.SearchResult.FOUND,
        NOT_FOUND=constants.SearchResult.NOT_FOUND,
        CYCLED=constants.SearchResult.CYCLED,
        ONE=constants.WindowMode.ONE,
        THREE=constants.WindowMode.THREE,
        LEFT=constants.MainWindowSide.LEFT,
        RIGHT=constants.MainWindowSide.RIGHT,
    )
    # The escape sequence for built in functions
    re_escape_sequence = "lit#"
    # Dictionary of regular expression sequences for replacing internal keywords with python objects,
    # mostly done for my personal desire to learn and play with regular expressions
    dict_re_references = dict(
        quit=(r"^quit$", r"quit()"),
        exit=(r"^exit$", r"exit()"),
        bye=(r"^bye\(\)$|^bye$", r"exit()"),
        clear_repl_tab=(r"^clear_repl_tab$", r"clear_repl_tab()"),
        new=(r"^new$", r"new()"),
        set_all_text=(
            r"(?<!\.)(?<!{:s})set_all_text".format(re_escape_sequence),
            r"form.get_tab_by_indication().set_all_text",
        ),
        get_lines=(
            r"(?<!\.)(?<!{:s})get_lines".format(re_escape_sequence),
            r"form.get_tab_by_indication().get_lines",
        ),
        line_list=(
            r"(?<!\.)(?<!{:s})line_list".format(re_escape_sequence),
            r"form.get_tab_by_indication().line_list",
        ),
        line_count=(
            r"(?<!\.)(?<!{:s})line_count".format(re_escape_sequence),
            r"form.get_tab_by_indication().line_count",
        ),
        lines=(
            r"(?<![\.|_|\w|\"])(?<!{:s})lines\(\)|(?<![\.|_|\w|\"])(?<!{:s})lines".format(
                re_escape_sequence, re_escape_sequence
            ),
            r"form.get_tab_by_indication().lines()",
        ),
        # Two bugs used to make this shortcut dead:
        #   - '.format(re_escape_sequence)' sat *inside* the raw string, so the
        #     pattern demanded that literal text after the name and never
        #     matched;
        #   - the editor has no 'find_and_highlight' method; 'highlight_text'
        #     (text, case_sensitive, regular_expression) is the one that
        #     highlights every match.
        find_and_highlight=(
            r"(?<!\.)(?<!{:s})find_and_highlight".format(re_escape_sequence),
            r"form.get_tab_by_indication().highlight_text",
        ),
        clear_highlights=(r"^clear_highlights$", r"clear_highlights()"),
        undo=(r"^undo\(\)$|^undo$", r"form.get_tab_by_indication().undo()"),
        redo=(r"^redo\(\)$|^redo$", r"form.get_tab_by_indication().redo()"),
        terminal=(r"^show_terminal$", r"show_terminal()"),
        get_cwd=(r"^get_cwd\(\)$|^get_cwd$", r"get_cwd()"),
        # 'set_cwd' needs a directory ('MainWindow.set_cwd(directory)'). The
        # bare 'set_cwd' / 'set_cwd()' used to be rewritten to 'set_cwd()',
        # which always raised TypeError, so it now prints the usage instead.
        # 'set_cwd("some/dir")' never matches this pattern and works as
        # before. The key stays so the REPL still autocompletes the name.
        set_cwd=(
            r"^set_cwd\(\)$|^set_cwd$",
            r"""echo("Usage: set_cwd('<directory>')")""",
        ),
        update_cwd=(r"^update_cwd\(\)$|^update_cwd$", r"update_cwd()"),
        open_cwd=(r"^open_cwd\(\)$|^open_cwd$", r"open_cwd()"),
        append=(r"^append\(", r"form.get_tab_by_indication().append_to_lines("),
        append_all=(
            r"^append_all\((.*)\)",
            r"form.get_tab_by_indication().append_to_lines(\g<1>, 1,form.get_tab_by_indication().lines())",
        ),
        prepend=(r"^prepend\(", r"form.get_tab_by_indication().prepend_to_lines("),
        prepend_all=(
            r"^prepend_all\((.*)\)",
            r"form.get_tab_by_indication().prepend_to_lines(\g<1>, 1,form.get_tab_by_indication().lines())",
        ),
        close_tab=(
            r"^close_tab\(\)|^close_tab",
            r"form.get_window_by_indication().close_tab()",
        ),
        undo_all=(
            r"^undo_all\(\)$|^undo_all$",
            r"form.get_tab_by_indication().undo_all()",
        ),
        redo_all=(
            r"^redo_all\(\)$|^redo_all$",
            r"form.get_tab_by_indication().redo_all()",
        ),
        # The editor has no 'indent_with_tabs' method, so both shortcuts used
        # to raise AttributeError. QScintilla's 'setIndentationsUseTabs' is
        # what the editor itself uses to switch the indentation character
        # (see CustomEditor).
        indent_with_tabs=(
            r"^indent_with_tabs\(\)$|^indent_with_tabs$",
            r"form.get_tab_by_indication().setIndentationsUseTabs(True)",
        ),
        indent_with_spaces=(
            r"^indent_with_spaces\(\)$|^indent_with_spaces$",
            r"form.get_tab_by_indication().setIndentationsUseTabs(False)",
        ),
        tabs_to_spaces=(
            r"^tabs_to_spaces\(\)$|^tabs_to_spaces$",
            r"form.get_tab_by_indication().tabs_to_spaces()",
        ),
        # The editor methods are 'edge_marker_show' / 'edge_marker_hide'; the
        # 'show_edge_marker()' / 'hide_edge_marker()' these used to call do
        # not exist, so both shortcuts raised AttributeError.
        show_edge_marker=(
            r"^show_edge_marker\(\)$|^show_edge_marker$",
            r"form.get_tab_by_indication().edge_marker_show()",
        ),
        hide_edge_marker=(
            r"^hide_edge_marker\(\)$|^hide_edge_marker$",
            r"form.get_tab_by_indication().edge_marker_hide()",
        ),
        reload_file=(
            r"^reload_file|^reload_file\(\)",
            r"form.get_tab_by_indication().reload_file()",
        ),
        show_node_tree=(
            r"^show_node_tree|^show_node_tree\(\)",
            r"show_node_tree(form.get_tab_by_indication())",
        ),
        for_each_line=(
            r"(?<!\.)(?<!{:s})for_each_line\(".format(re_escape_sequence),
            r"form.get_tab_by_indication().for_each_line(",
        ),
        remove_empty_lines=(
            r"(?<!\.)(?<!{:s})remove_empty_lines\(".format(re_escape_sequence),
            r"form.get_tab_by_indication().remove_empty_lines(",
        ),
    )
    # Keywords that can appear anywhere in the REPL command and need to be replaced
    # The exco standard abbreviation for a function is a character/characters followed by a colon ":". E.G.: "p:('something')" is replaced by "print('something') "
    # "lit#" is an escape sequence for literal printing
    dict_keywords = dict(
        echo=("p:", r"^p:((.*)((?=\n)|(?=$)))", r"echo(\g<1>)"),
        run=(
            "r: ",
            [
                (
                    r"^(r:\s*)((?!\s*\")(.*))((?=\n)|(?=$))",
                    r"run('\g<2>', show_console=False)",
                ),
                (
                    r"^r:(\s*)(\")(.*)(\")((?=\n)|(?=$))",
                    r"run(\g<2>\g<3>\g<4>, show_console=False)",
                ),
            ],
        ),
        run_output=(
            "rco: ",
            [
                (
                    r"^(rco:\s*)((?!\s*\")(.*))((?=\n)|(?=$))",
                    r"run('\g<2>', show_console=False, output_to_repl=True)",
                ),
                (
                    r"^rco:(\s*)(\")(.*)(\")((?=\n)|(?=$))",
                    r"run(\g<2>\g<3>\g<4>, show_console=False, output_to_repl=True)",
                ),
            ],
        ),
        run_console=(
            "rc: ",
            [
                (r"^(rc:\s*)((?!\s*\")(.*))((?=\n)|(?=$))", r"run('\g<2>')"),
                (r"^rc:(\s*)(\")(.*)(\")((?=\n)|(?=$))", r"run(\g<2>\g<3>\g<4>)"),
            ],
        ),
        # The (?=...) regex operator means "stop matching if you get to ..., but ... has to be in the string"
        # The "((.*)(?=\)))" has to be the last expression if using "s:" in a function like "print()" because it captures anything until the closing parenthesis
    )
    r"""
    Example of replacing a function name with a new function name:
        import re
        a = "old(test)"
        a = re.sub(r"(old)(\(.*\))", r"new\g<2>", a)
        print(a_new) >>> "new(test)"
    """

    def __init__(self, initial_references, repl_print):
        """
        Initialize the interactive interpreter
        """
        # Get the default references and add them to the initial_references list
        initial_references.update(self.get_default_references())
        """
        Initialize parent, from which the current class is inherited, 
        THIS MUST BE DONE SO THAT THE SUPERCLASS EXECUTES ITS __init__ !!!!!!
        """
        # the InteractiveInterpreter object takes references as the first argument
        super().__init__(initial_references)
        # Import all the default modules
        for mod in self.modules:
            self.eval_command("import " + mod)
        # Save the REPL print function as a reference
        self.repl_print = repl_print

    def eval_command(self, command, display_action=True):
        """
        This EVAL function executes the command by the interactive interpreter.
        (inputted by the REPL ReplLineEdit and pressing enter)
        """
        try:
            # Reset the error message
            self.eval_error = None
            # Replace certain strings with methods
            filtered_command = self.replace_references(self.dict_re_references, command)
            filtered_command = self.replace_keywords(
                self.dict_keywords, filtered_command
            )
            # Remove the literal sequences from the command
            filtered_command = filtered_command.replace(self.re_escape_sequence, "")
            # Execute the filtered command string with the custom
            # InteractiveInterpreter. First find out whether the command is an
            # expression, by *compiling* it in 'eval' mode: only a
            # SyntaxError means "not an expression, run it as statements".
            #
            # The old code did 'eval(...)' inside a bare 'except:' and fell
            # back to 'exec' on *any* error, including a runtime error raised
            # *by* the expression. An expression with side effects that then
            # failed therefore ran twice (e.g. a user function that edited the
            # document and then raised edited it twice), and the bare except
            # also swallowed KeyboardInterrupt.
            try:
                compiled_expression = compile(filtered_command, "<repl>", "eval")
            except SyntaxError:
                # Statements (assignments, imports, loops, ...): EXECUTE
                self.eval_error = None
                # Execute and return the error message
                return self._custom_runcode(filtered_command)
            # An expression: EVALUATE it exactly once
            try:
                eval_return = eval(compiled_expression, self.locals)
            except SystemExit:
                # 'quit' / 'exit' end the application, as before
                raise
            except Exception:
                # Report the expression's own error (same traceback format
                # as the exec path) instead of executing it a second time
                return self._custom_showtraceback()
            if display_action == True:
                self.repl_print(eval_return)
            return None
        except Exception as ex:
            return "REPL evaluation error!"

    def eval_command_hy(self, command, display_action=True):
        try:
            # Hy is imported on first use: it costs ~30 ms at startup.
            import hy

            eval_return = hy.eval(hy.read_many(command), self.locals)
            if display_action == True and eval_return is not None:
                self.repl_print(eval_return)
            return None
        except SystemExit:
            # Same as the Python path (see '_custom_runcode'): quit/exit end
            # the application. The old bare 'except:' reported them as errors.
            raise
        except Exception:
            return self._custom_showtraceback()

    def _custom_runcode(self, code):
        """
        Custom runcode method
        NOTES:
            This function had to be added for GNU/Linux as of Python3.4,
            because Python3.4's showtraceback function differs the 'write' function
            if the sys.excepthook is not set.
        """
        try:
            exec(code, self.locals)
        except SystemExit:
            raise
        except Exception:
            return self._custom_showtraceback()

    def _custom_showtraceback(self):
        """
        Custom showtraceback function
            NOTES:
                This function had to be added for GNU/Linux as of Python3.4,
                because Python3.4's showtraceback function differs the 'write' function
                if the sys.excepthook is not set.
        """
        try:
            type, value, tb = sys.exc_info()
            sys.last_type = type
            sys.last_value = value
            sys.last_traceback = tb
            tblist = traceback.extract_tb(tb)
            del tblist[:1]
            lines = traceback.format_list(tblist)
            if lines:
                lines.insert(0, "Traceback (most recent call last):\n")
            lines.extend(traceback.format_exception_only(type, value))
        finally:
            tblist = tb = None

        return "".join(lines)

    def replace_references(self, references, command):
        """Replace references with actual forms module methods and attributes"""
        for key in references:
            # Replace keyword with actual function from the forms module MainWindow class
            command = re.sub(references[key][0], references[key][1], command)
        return command

    def replace_keywords(self, keywords, command):
        """Replace keywords with actual forms module methods and attributes"""
        for key in keywords:
            # Replace keyword with actual function from the forms module MainWindow class
            if isinstance(keywords[key][1], str):
                # Do a normal RE replace
                command = re.sub(keywords[key][1], keywords[key][2], command)
            else:
                # Cycle through list and replace
                for sub in keywords[key][1]:
                    search_exp = sub[0]
                    replace_exp = sub[1]
                    command = re.sub(search_exp, replace_exp, command)
        return command

    def update_locals(self, new_locals):
        """
        Add new locals to the existing ones
        """
        for new_local in new_locals:
            # Check if the local is already in the current list of locals
            if new_local not in self.locals:
                # Update the locals dictionary with the new item
                self.locals.update({new_local: new_locals[new_local]})

    def reset_locals(self):
        """
        Clear all custom interpreter references in the locals dictionary
        """
        self.locals = {}

    def _run_commands_in_thread(self, commands: list[str]) -> None:
        """Evaluate generated commands off the GUI thread."""

        def threaded_function(command_list: list[str]) -> None:
            for command in command_list:
                # P0-5 fix (Autor: OpenCode / Big Pickle): do not ask
                # eval_command to write to the REPL widget from this worker;
                # print goes to the locked, redirected output log instead.
                result = self.eval_command(command, display_action=False)
                if result is not None:
                    print(result)
                    return

        thread = threading.Thread(target=threaded_function, args=(commands,))
        thread.start()

    def run_cmd_process(
        self, command: str, show_console: bool = True, output_to_repl: bool = False
    ) -> None:
        """
        Run a command-line process in the background (see
        '_run_commands_in_thread').

        How the user's command reaches the generated code:
            The process is started by small Python source lines that
            'eval_command' runs on a worker thread. The user's 'command' used
            to be pasted *between hand-written quotes* in that source, so a
            quote in the command (e.g. 'r: echo it\'s') broke the generated
            line with a SyntaxError, or ended the string early and ran the
            rest as Python code. Backslashes were also read as escape
            sequences ('dir C:\\temp' contained a TAB). Now every argument
            value (the command string, or the argument list) is built here in
            Python first and embedded with 'repr()', which always yields a
            valid literal of exactly that value. The values themselves are
            the same ones the old templates produced for a command without
            special characters, so the shell and terminal behaviour is
            unchanged. Running the command through a shell is intended: it
            is a shell command the user typed.
        """
        # Check what is the current OS
        if data.platform == "Windows":
            if show_console == True:
                # Double quotes have to be handled differently on Windows:
                # with a quote in the command the whole line goes to 'start'
                # as one string; otherwise as an argument list, so that
                # '& pause' runs inside the new console window.
                if '"' in command:
                    console_command: Any = "start cmd.exe /c {:s} & pause".format(
                        command
                    )
                else:
                    console_command = [
                        "start",
                        "cmd.exe",
                        "/c",
                        "{:s} & pause".format(command),
                    ]
                process_commands = [
                    "subprocess.Popen({!r}, shell=True)".format(console_command),
                ]
            else:
                options = "startupinfo=startupinfo, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, shell=True"
                # Double quotes have to be handled differently on Windows
                # (see the show_console branch above)
                if '"' in command:
                    hidden_command: Any = "start cmd.exe /c {:s}".format(command)
                else:
                    hidden_command = ["start", "cmd.exe", "/c", command]
                sub_call = "subprocess.Popen({!r}, {:s})".format(
                    hidden_command, options
                )
                if output_to_repl == True:
                    process_commands = [
                        "startupinfo = subprocess.STARTUPINFO()",
                        "startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW",
                        "result = " + sub_call,
                        "(output, err) = result.communicate()",
                        "print(output)",
                    ]
                else:
                    """
                    'THE THIRD LINE HAS TO CONTAIN MORE THAN JUST sub_call! Otherwise the python
                    interpreter crashes! Don't know why yet.
                    """
                    process_commands = [
                        "startupinfo = subprocess.STARTUPINFO()",
                        "startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW",
                        "try:\n  {:s}\nexcept Exception as ex:\n  print(ex)".format(
                            sub_call
                        ),
                    ]

                # P0-5 fix (Autor: OpenCode / Big Pickle): run the generated
                # commands in the background with display_action disabled;
                # eval_command must not write to the REPL from a worker thread.
                self._run_commands_in_thread(process_commands)
                return
        else:
            # GNU/Linux (Lubuntu tested)
            if show_console == True:
                end_delimiter_string = "-------------------------"
                end_message_string = "Press ENTER to continue ..."
                terminal: str = settings.get("terminal")
                # The script the terminal runs: the command, a delimiter line,
                # then a Python prompt that keeps the window open.
                terminal_script = "{:s};echo {:s};python3 -c 'input(\"{:s}\")'".format(
                    command, end_delimiter_string, end_message_string
                )
                if terminal == "x-terminal-emulator":
                    # LXTerminal
                    terminal_arguments = [terminal, "-l", "-e", terminal_script]
                else:
                    # Others terminals like XTerm
                    terminal_arguments = [terminal, "-e", terminal_script]
                process_commands = [
                    "subprocess.Popen({!r})".format(terminal_arguments),
                ]
            else:
                options = "stdout=subprocess.PIPE, stderr=subprocess.STDOUT, shell=True"
                sub_call = "subprocess.Popen({!r}, {:s})".format(command, options)
                if output_to_repl == True:
                    process_commands = [
                        "result = " + sub_call,
                        "(output, err) = result.communicate()",
                        "print(output)",
                    ]
                else:
                    process_commands = [
                        "result = " + sub_call,
                        "(output, err) = result.communicate()",
                    ]
        # P1-5 fix (Autor: OpenCode / Big Pickle): match the Windows path on
        # GNU/Linux too: never block the GUI thread waiting for a subprocess,
        # and never let a worker write directly to REPL widgets.
        self._run_commands_in_thread(process_commands)

    def create_terminal(self, dir=None):
        """
        Spawn a new "terminal/command line" window asynchronously (currently works only on win32)
        """
        # Change current working directory if it was supplied as an argument
        if dir != None:
            try:
                os.chdir(dir)
            except Exception:
                # Return an evaluation error if exception occured (it's horribly side-effect-y but simple)
                self.eval_error = 'Invalid directory supplied to "show_terminal()"'
        # Check OS and spawn a terminal accordingly
        if data.platform == "Windows":
            # Remove the PYTHONHOME environment variable that Nuitka creates. It causes problems
            # when running the systems python interpreter!
            os.environ["PYTHONHOME"] = ""
            # Spawn cmd in a fresh console, so a new window appears even when
            # Ex.Co. itself is running from a console (otherwise the child
            # would inherit the parent's console and nothing visible happens)
            creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            subprocess.Popen("cmd.exe", creationflags=creationflags)
        else:
            # GNU/Linux (Lubuntu tested)
            try:
                subprocess.Popen([settings.get("terminal")])
            except Exception as ex:
                self.repl_print(
                    "Error creating a '{}' terminal!".format(settings.get("terminal"))
                    + "To change the terminal application, edit the user settings.",
                    constants.MessageType.ERROR,
                )

    def get_default_references(self):
        """Return the references that will be available in for execution"""
        # Create the initial references dictionary
        reference_list = dict(
            interpreter_run=self.run_cmd_process,
            show_terminal=self.create_terminal,
        )
        # Extend the dictionary with the constants dictionary
        reference_list.update(self.dict_const_references)
        return reference_list
