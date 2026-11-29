"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

import itertools
import os
import re
from typing import Any

import components.actionfilter
import constants
import data
import interpreter
import qt
import settings

"""
-----------------------------
Python REPL widget
-----------------------------
"""


class ReplLineEdit(qt.QLineEdit):
    """
    Custom QLineEdit used for the REPL functionality
    """

    # Class variables  (class variables >> this means that these variables are shared accross instances of this class, until you assign a new value to them, then they become instance variables)
    __interpreter: Any = None  # Custom interpreter used with the REPL
    __language: constants.ReplLanguage = (
        constants.ReplLanguage.Python
    )  # Language used by the interpreter
    # List of characters to use for splitting the compare string for sequences. Minus (-) was taken out because it can appear in path names
    _comparison_list: list[str] = [".", "(", " ", "+", "-", "*", "%", ",", '"', "'"]
    _reduced_comparison_list: list[str] = ["(", " ", "+", "-", "*", "%", ",", '"', "'"]
    # Lists of autocompletions grouped by levels
    _list_first_level_completions: list[str] | None = None
    _list_second_level_completions: list[str] | None = None
    # Generator used to cycle through autocompletions
    _ac_cycler: Any = None
    # Dictionary that holds the current buffer position, the whole buffer list and the currently typed input
    _input_buffer: dict[str, Any] = {"count": 0, "list": [], "current_input": ""}
    # Flag that when set, make the next REPL evaluation not focus back on the REPL
    _repl_focus_flag: bool = False

    # File for history persistence (using a .txt extension now for clarity)
    _history_file_path: str | None = None
    # Max lines to keep in memory for performance
    _MAX_HISTORY_LINES: int = 2000

    """
    Built-in and private functions
    """

    def __init__(
        self,
        parent: Any,
        main_form: Any,
        interpreter_references: Any = None,
    ) -> None:
        """Initialization"""
        # Initialize superclass class, from which the current class is inherited, THIS MUST BE DONE SO THAT THE SUPERCLASS EXECUTES ITS __init__ !!!!!!
        super().__init__(parent)
        # Initialize the parent references and update the autocompletion lists
        self.main_form = main_form
        # Set default font
        font = qt.QFont(
            settings.get("current_font_name"),
            settings.get("current_font_size") + 2,
            qt.QFont.Weight.Bold,
        )
        self.setFont(font)
        # Set initial interpreter language
        self.set_language(constants.ReplLanguage.Python)
        # Initialize the interpreter
        self.__interpreter = interpreter.CustomInterpreter(
            interpreter_references, main_form.display.repl_display_message
        )
        # Initialize interpreter reference list that will be used for autocompletions
        self._list_repl_references = [str_ref for str_ref in interpreter_references]
        # Initialize style
        self.update_style()
        # Load history from the file
        self._history_file_path = settings.get("repl_history_filename_with_path")
        self._input_buffer_load()

    def _input_buffer_load(self) -> None:
        """Load the input buffer list from the static history text file."""
        if self._history_file_path is None or not os.path.exists(
            self._history_file_path
        ):
            return

        try:
            with open(self._history_file_path, "r", encoding="utf-8") as f:
                # Read all lines, strip leading/trailing whitespace/newlines
                history_list = [line.strip() for line in f if line.strip()]

                # Only keep the N most recent lines in memory for performance
                if len(history_list) > self._MAX_HISTORY_LINES:
                    history_list = history_list[-self._MAX_HISTORY_LINES :]

                self._input_buffer["list"] = history_list
                self.main_form.display.write_to_statusbar(
                    f"REPL history loaded from {self._history_file_path}", 1000
                )
        except IOError as e:
            # Handle file read errors gracefully
            self.main_form.display.repl_display_error(
                f"Error loading REPL history from file: {e}"
            )

    def update_style(self) -> None:
        # REPL and REPL helper have to be set directly
        self.setStyleSheet(
            """
QLineEdit[indicated=false] {{
    color: {};
    background-color: {};
}}
QLineEdit[indicated=true] {{
    color: {};
    background-color: {};
}}
        """.format(
                settings.get_theme()["fonts"]["default"]["color"],
                settings.get_theme()["indication"]["passivebackground"],
                settings.get_theme()["fonts"]["default"]["color"],
                settings.get_theme()["indication"]["activebackground"],
            )
        )

    def indication_set(self) -> None:
        self.setProperty("indicated", True)
        style = self.style()
        assert style is not None
        style.unpolish(self)
        style.polish(self)

    def indication_reset(self) -> None:
        self.setProperty("indicated", False)
        style = self.style()
        assert style is not None
        style.unpolish(self)
        style.polish(self)

    def set_language(self, language: constants.ReplLanguage) -> None:
        self.__language = language

    def get_language(self) -> constants.ReplLanguage:
        return self.__language

    def get_interpreter(self) -> interpreter.CustomInterpreter:
        return self.__interpreter

    def _get_path_list(self, path_string: str) -> list[str]:
        """
        Return a list of all directories and files if the path string is valid
        """
        path_list: list[str] = []
        # Strip the path to the last forwardslash character
        base_path = path_string[: path_string.rfind("/") + 1]
        # Check if the base path string is a valid path
        if os.path.isdir(base_path) == False:
            return path_list
        # Add items of directory to list
        for item in os.listdir(base_path):
            path_list.append(os.path.join(base_path, item))
        # Return the path item list
        return path_list

    def _filter_keypress(self, key_event: qt.QKeyEvent | None) -> None:
        """
        Filter keypress for appropriate action
        """
        if key_event is None:
            return
        pressed_key = key_event.key()
        # Reset the autocompletion cycler
        self._ac_cycler = None
        # Get valid sequances used for autocompletion
        current_sequences_list = self._get_valid_sequence_list(self.text())
        # Check and display autocompletions if any are valid
        autocompletion_list = self._find_autocompletions(current_sequences_list)
        if (
            pressed_key >= 48
            and pressed_key <= 57
            or pressed_key >= 65
            and pressed_key <= 90
            or pressed_key == 95
        ):
            # Return if there are no characters in the current sequence
            if len(current_sequences_list[0]) == 0:
                return
            # A letter or number has been pressed
            self._display_autocompletion(autocompletion_list)
            # Create the cycler that will cycle through the autocompletions
            self._create_ac_cycler(autocompletion_list)
            # A new character has been type, reset the input buffer counter
            self._input_buffer["count"] = 0
        elif pressed_key == 16777235:
            # Cycle input buffer up
            self._input_buffer_cycle(1)
        elif pressed_key == 16777237:
            # Cycle input buffer down
            self._input_buffer_cycle(0)
        elif pressed_key == 16777219:
            # A new character has been typed, reset the input buffer counter
            self._input_buffer["count"] = 0
        elif pressed_key == qt.Qt.Key.Key_Enter or pressed_key == qt.Qt.Key.Key_Return:
            if self.selectedText() != "":
                self.setCursorPosition(len(self.text()))
            else:
                # Detected ENTER key press, evaluate REPL text
                self._repl_eval()

    def _repl_eval(
        self, external_string: str | None = None, display_action: bool = True
    ) -> Any:
        """
        Evaluate string entered into the REPL widget
        """
        # Check if an external evaluation string was specified
        if external_string == None:
            # No external evaluation string, evaluate the REPL text
            current_command = self.text()
        else:
            current_command = external_string
        # Display evaluated command if specified
        current_rm_index = None
        if display_action == True:
            repl_messages = self.main_form.display.find_repl_messages_tab()
            if repl_messages != None:
                if repl_messages.parent().count() > 1:
                    current_rm_index = repl_messages.parent().currentIndex()
            # Display the evaluated command (this sets the focus to the REPL messages tab)
            split_command = current_command.split("\n")
            for i, command in enumerate(split_command):
                if i != 0:
                    self.main_form.display.repl_display_message("... " + command)
                else:
                    self.main_form.display.repl_display_message(">>> " + command)
            if current_rm_index != None:
                # Revert the focus of the TabWidget that hold the REPL messages tab to
                # whichever widget was focused before
                repl_messages.parent().setCurrentIndex(current_rm_index)
        # Evaluate the REPL text and store the result
        if self.__language == constants.ReplLanguage.Python:
            eval_return = self.__interpreter.eval_command(
                current_command, display_action
            )
        elif self.__language == constants.ReplLanguage.Hy:
            eval_return = self.__interpreter.eval_command_hy(
                current_command, display_action
            )
        else:
            raise Exception(
                "Unsupported interpreter language: {}".format(self.__language)
            )
        # Save text into the input buffer
        self._input_buffer_add(self.text())
        # Clear the REPL text
        self.setText("")
        # Check if the REPL focus flag is set
        if self._repl_focus_flag == True:
            # Skip setting focus back to the REPL and reset the skip focus flag
            self._repl_focus_flag = False
        else:
            # Set focus back to the REPL
            self.setFocus()
        # Check evaluation return message and display it in the "REPL Messages" tab
        if eval_return is not None:
            if display_action == True:
                self.main_form.display.repl_display_message(
                    eval_return, message_type=constants.MessageType.ERROR
                )
            else:
                return eval_return
        return None

    """
    REPL autocompletion functions
    """

    def _display_autocompletion(self, ac_list: list[str]) -> None:
        """Show the autocompletion in the REPL"""
        # Check if there are no autocompletions and that there is no text after the cursor position
        if len(ac_list) > 0 and self.cursorPosition() == len(self.text()):
            start_pos = self.cursorPosition()
            self.setText(self.text() + ac_list[0])
            end_pos = self.cursorPosition()
            # Select the added autocompletion text
            self.setSelection(start_pos, end_pos)

    def _create_ac_cycler(self, autocompletion_list: list[str]) -> None:
        """Create a autocompletion cycler to cycle through all of the autocompletions"""
        if len(autocompletion_list) > 0:
            self._ac_cycler = itertools.cycle(autocompletion_list)
            # Cycle one autocompletion forward, because the first autocompletion is already shown
            next(self._ac_cycler)
        else:
            self._ac_cycler = None

    def _cycle_autocompletion(self) -> None:
        """Cycle through autocompletion list"""
        # Return if there are no autocompletions
        if self._ac_cycler == None:
            return
        if self.selectedText() == "":
            # Current autocompletion is already shown without a selection area
            ac_start = len(self.text())
            self.setText(self.text() + next(self._ac_cycler))
            end_pos = self.cursorPosition()
            self.setSelection(ac_start, end_pos)
        else:
            # Current autocompletion has a selection area
            ac_start = self.selectionStart()
            self.setText(self.text()[:ac_start] + next(self._ac_cycler))
            end_pos = self.cursorPosition()
            self.setSelection(ac_start, end_pos)

    def _input_buffer_cycle(self, direction: int = 0) -> None:
        """Cycle the input buffer into the selected direction"""
        # Check if the input buffer is empty
        if len(self._input_buffer["list"]) == 0:
            return
        # Save currently typed text
        if self._input_buffer["count"] == 0:
            self._input_buffer["current_input"] = self.text()
        # Check what is the current buffer position, change it and put it into the REPL
        if direction == 1:
            if self._input_buffer["count"] > -(len(self._input_buffer["list"])):
                self._input_buffer["count"] -= 1
            self.setText(self._input_buffer["list"][self._input_buffer["count"]])
        else:
            if self._input_buffer["count"] < -1:
                self._input_buffer["count"] += 1
                self.setText(self._input_buffer["list"][self._input_buffer["count"]])
            else:
                # Show currently saved input text (the text that the user typed before pressing up)
                self._input_buffer["count"] = 0
                self.setText(self._input_buffer["current_input"])

    def _input_buffer_add(self, entry: str) -> None:
        """Add a single value to the input buffer and append it to the history file."""

        # Check if there is any input text
        if entry == "":
            return

        # Check if the last saved input is the same as the current input,
        # otherwise add it to the input buffer
        if len(self._input_buffer["list"]) > 0:
            if entry != self._input_buffer["list"][-1]:
                self._input_buffer["list"].append(entry)
                self.__input_buffer_append_file(entry)  # ADDED: Append to file
        else:
            # Add the text into the buffer when it's empty
            self._input_buffer["list"].append(entry)
            self.__input_buffer_append_file(entry)  # ADDED: Append to file

        # Keep the in-memory buffer size limited
        if len(self._input_buffer["list"]) > self._MAX_HISTORY_LINES:
            del self._input_buffer["list"][0]

        # Reset the item counter and current input text
        self._input_buffer["count"] = 0
        self._input_buffer["current_input"] = ""

    def __input_buffer_append_file(self, entry: str) -> None:
        """Append a single entry to the history file for fast persistence."""
        try:
            # Open file in append mode ('a')
            assert self._history_file_path is not None
            with open(self._history_file_path, "a", encoding="utf-8") as f:
                f.write(entry + "\n")
        except IOError as e:
            # Handle file write errors gracefully
            self.main_form.display.repl_display_error(
                f"Error appending REPL history to file: {e}"
            )

    def input_buffer_clear(self) -> None:
        """Clear the input buffer, counter and current saved input"""
        self._input_buffer = {"count": 0, "list": [], "current_input": ""}

    def _get_valid_sequence_list(self, string: str) -> list[str]:
        """
        Get the last one or two valid sequence, which will be compared to autocompletion list
        E.G. 1: "print(main.se" returns >> first = "se", second = "main"
        E.G. 2: "print_log(nek" returns >> first = "nek", second = ""
        """
        raw_text = string
        current_sequence = ""
        previous_sequence = ""
        # List the separators as they appear in the raw string
        separator_list = []
        for ch in raw_text:
            if ch in self._comparison_list:
                separator_list.append(ch)
        # Do the standard autocompletion parse
        for i, ch_1 in reversed(list(enumerate(raw_text))):
            # Get the last valid separation character
            if ch_1 in self._comparison_list:
                current_sequence = raw_text[(i + 1) :]
                # If the character is a dot, return the previous sequence also
                if ch_1 == ".":
                    # The separator is a dot, get the previous sequence in case it's a class
                    for j, ch_2 in reversed(list(enumerate(raw_text[:i]))):
                        if ch_2 in self._reduced_comparison_list:
                            # Found a character from the reduced comparison list
                            previous_sequence = raw_text[(j + 1) : i]
                            break
                        elif j == 0:
                            # Did not find a character from the reduced comparison list and reached the beggining of text
                            previous_sequence = raw_text[j:i]
                            break
                break
        if not [x for x in raw_text if x in self._comparison_list]:
            # None of the separator characters were found in current text
            current_sequence = self.text()
        return [current_sequence, previous_sequence]

    def _find_autocompletions(self, current_sequences_list: list[str]) -> list[str]:
        """Check and display the current autocompletions, if there are any"""
        current_sequence = current_sequences_list[0]
        previous_sequence = current_sequences_list[1]
        found_list: list[str] = []
        if previous_sequence != "":
            for ref in self._list_second_level_completions or []:
                if ref.startswith(previous_sequence + "." + current_sequence):
                    # Autocompletion found, delete the part of the autocompletion that is already written
                    found_list.append(
                        ref.replace(previous_sequence + "." + current_sequence, "")
                    )
        else:
            # Test if autocompletion is a path or an object
            if "/" in current_sequence or "\\" in current_sequence:
                # Replace the windows path backslashes to forwardslashes
                if "\\" in current_sequence:
                    current_sequence = current_sequence.replace("\\", "/")
                # Path (all path searches are done case sensetively)
                path_items = self._get_path_list(current_sequence)
                for item in path_items:
                    if item.startswith(current_sequence):
                        match = re.search(current_sequence, item)
                        assert match is not None
                        diff_index = match.end()
                        # Autocompletion found, delete the part of the autocompletion that is already written
                        found_list.append(item[diff_index:])
            else:
                # Object
                for ref in self._list_first_level_completions or []:
                    if ref.startswith(current_sequence):
                        # Autocompletion found, delete the part of the autocompletion that is already written.
                        # ONLY THE FIRST INSTANCE OF THE ALREADY WRITTEN PART HAS TO BE REPLACED,
                        # ELSE YOU GET:
                        #   "line_list" autocompletion, input_text = "li" >>> output of "ref.replace(current_sequence, "")"
                        #   is "ne_st" instead of "ne_list"
                        found_list.append(ref.replace(current_sequence, "", 1))
        return found_list

    """
    Qt QLineEdit functions
    """

    def event(self, event: qt.QEvent | None) -> bool:
        """Rereferenced/overloaded main QWidget event, that is executed before all other events of the widget"""
        if (
            event is not None
            and event.type() == qt.QEvent.Type.KeyPress
            and isinstance(event, qt.QKeyEvent)
            and event.key() == qt.Qt.Key.Key_Tab
        ):
            self._cycle_autocompletion()
            return True
        return qt.QLineEdit.event(self, event)

    def _keypress_decorator(func: Any) -> Any:
        """A decorator for the QScintila KeypressEvent, to catch which key was pressed"""

        def key_press(self: Any, *args: Any, **kwargs: Any) -> None:
            func(self, *args, **kwargs)
            self._filter_keypress(args[0])

        return key_press

    @_keypress_decorator  # Add decorator to the keypress event
    def keyPressEvent(self, event: qt.QKeyEvent | None) -> None:
        """QScintila keyPressEvent, to catch which key was pressed"""
        # Return the key event
        return qt.QLineEdit.keyPressEvent(self, event)

    def mousePressEvent(self, event: qt.QMouseEvent | None) -> None:
        super().mousePressEvent(event)
        # Reset the click&drag context menu action
        components.actionfilter.ActionFilter.clear_action()

    def contextMenuEvent(self, event: qt.QContextMenuEvent | None) -> None:
        if event is not None:
            event.accept()

    def focusInEvent(self, event: qt.QFocusEvent | None) -> None:
        """
        Event that fires when the REPL gets focus
        """
        self.main_form.key_events_lock()
        # Set the focus to the REPL
        self.setFocus()
        # Clear the cursor position from the statusbar
        self.main_form.display.update_cursor_position()
        # Reset the main forms last focused widget
        self.main_form.last_focused_widget = None
        # Hide the function wheel if it is shown
        self.main_form.view.hide_all_overlay_widgets()
        # Ignore the event
        if event is not None:
            event.ignore()
        # Return the focus event
        qt.QLineEdit.focusInEvent(self, event)

    def setFocus(
        self, reason: qt.Qt.FocusReason = qt.Qt.FocusReason.OtherFocusReason
    ) -> None:
        """Overridden focus event"""
        # Execute the supeclass focus function
        super().setFocus(reason)
        # Check indication
        self.main_form.view.indication_check()

    def focusOutEvent(self, event: qt.QFocusEvent | None) -> None:
        """Event that fires when the REPL loses focus"""
        self.main_form.key_events_unlock()
        # Ignore the event
        if event is not None:
            event.ignore()
        # Return the focus event
        qt.QLineEdit.focusOutEvent(self, event)

    def wheelEvent(self, wheel_event: qt.QWheelEvent | None) -> None:
        """Overridden mouse wheel rotate event"""
        if wheel_event is None:
            return
        key_modifiers = qt.QApplication.keyboardModifiers()
        delta = wheel_event.angleDelta().y()
        if delta < 0:
            if key_modifiers == qt.Qt.KeyboardModifier.ControlModifier:
                # Zoom out the scintilla tab view
                self.decrease_text_size()
        else:
            if key_modifiers == qt.Qt.KeyboardModifier.ControlModifier:
                # Zoom in the scintilla tab view
                self.increase_text_size()
        # Handle the event
        if key_modifiers == qt.Qt.KeyboardModifier.ControlModifier:
            # Accept the event, the event will not be propageted(sent forward) to the parent
            wheel_event.accept()
        else:
            # Propagate(send forward) the wheel event to the parent
            wheel_event.ignore()

    def increase_text_size(self) -> None:
        """Increase size of the REPL text"""
        new_font = self.font()
        if new_font.pointSize() > 32:
            return
        new_font.setPointSize(new_font.pointSize() + 1)
        self.setFont(new_font)
        # Let the editor/REPL splitter re-fit the REPL pane to the new font
        # height. This used to also write 'view.main_relation', a value
        # nothing ever read, and then call a 'refresh_main_splitter' that did
        # not exist, so the zoom raised AttributeError (see
        # View.refresh_main_splitter).
        self.main_form.view.refresh_main_splitter()

    def decrease_text_size(self) -> None:
        """Decrease size of the REPL text"""
        new_font = self.font()
        if new_font.pointSize() < 12:
            return
        new_font.setPointSize(new_font.pointSize() - 1)
        self.setFont(new_font)
        # Re-fit the REPL pane to the new font height (see increase_text_size).
        self.main_form.view.refresh_main_splitter()

    """
    REPL interactive interpreter functions
    """

    def interpreter_update_references(
        self,
        new_references: dict[str, Any],
        first_level_list: list[str],
        second_level_list: list[str],
    ) -> None:
        """Update the references that can be accessed by the interactive interpreter"""
        # Update the interpreter with the new locals
        self.__interpreter.update_locals(new_references)
        self._list_first_level_completions = first_level_list
        self._list_second_level_completions = second_level_list
        # Extend the primary autocompletion with the useful custom interpreter methods
        self._list_first_level_completions.extend(
            self.__interpreter.get_default_references()
        )
        # Extend the primary autocompletion with the regular expression dictionary of the REPL CustomInterpreter
        self._list_first_level_completions.extend(self.__interpreter.dict_re_references)
        # The keyword dictionary is different from the references, look in the interpreter module
        ext_first_level = [
            self.__interpreter.dict_keywords[keyword][0]
            for keyword in self.__interpreter.dict_keywords
        ]
        self._list_first_level_completions.extend(ext_first_level)
        # Convert lists to sets and back to remove duplicates
        self._list_first_level_completions = list(
            set(self._list_first_level_completions)
        )
        self._list_second_level_completions = list(
            set(self._list_second_level_completions)
        )
        # Sort the new lists alphabetically
        self._list_first_level_completions.sort()
        self._list_second_level_completions.sort()

    def interpreter_add_references(self, new_references: list[str]) -> None:
        """Append new references to the existing REPL interpreter references"""
        self._list_first_level_completions = list(
            self._list_first_level_completions or []
        )
        # Extend the primary autocompletions
        self._list_first_level_completions.extend(new_references)
        # Convert list to set and back to remove duplicates
        self._list_first_level_completions = list(
            set(self._list_first_level_completions)
        )
        # Sort the new lists alphabetically
        self._list_first_level_completions.sort()

    def interpreter_reset_references(
        self,
        new_references: dict[str, Any],
        first_level_list: list[str],
        second_level_list: list[str],
    ) -> None:
        """Clear all of the interpreter references and update them with the new ones"""
        # Clear the references
        self.__interpreter.reset_locals()
        # Update the references
        self.interpreter_update_references(
            new_references, first_level_list, second_level_list
        )

    def interpreter_update_windows(self, main: Any, upper: Any, lower: Any) -> None:
        """Update the Main, Upper and Lower window references of the interpreter"""
        self.__interpreter.locals["main"] = main
        self.__interpreter.locals["upper"] = upper
        self.__interpreter.locals["lower"] = lower

    """
    Various ReplLineEdit functions
    """

    def skip_next_repl_focus(self) -> None:
        """
        Function that sets the flag that makes the next REPL evaluation
        skip setting focus back to the ReplLineEdit
        """
        # Set the skip focus flag
        self._repl_focus_flag = True

    def get_repl_references(self) -> dict[str, Any]:
        """Create and return a dictionary that holds all the REPL references that will be used in the interpreter module"""
        return dict(
            repl=self,
            interpreter=self.__interpreter,
        )

    def repeat_last_repl_eval(self) -> None:
        """Repeat the last command that was evaluated by the REPL if any"""
        # Check the input buffer
        if len(self._input_buffer["list"]) > 0:
            # Set REPL text to the last item in REPL input list by cycling the buffer list up
            self._input_buffer_cycle(1)
            # Evaluate REPL text
            self._repl_eval()
        else:
            self.main_form.display.write_to_statusbar(
                "No commands in REPL input buffer!", 1000
            )

    def external_eval_request(self, eval_string: str, calling_widget: Any) -> None:
        """An external evaluation request from the ReplHelper or another widget"""
        # Evaluate the external string
        self._repl_eval(eval_string)
        # Set focus back to the calling widget
        calling_widget.setFocus()
