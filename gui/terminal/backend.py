"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

##  FILE DESCRIPTION:
##      Pluggable PTY backends for the integrated terminal emulator.
##      Windows uses ConPTY (via pywinpty), Linux uses ptyprocess.

import os
import shlex
import tempfile
from typing import Any, Dict, List, Optional, Tuple, Union

import data
import settings

# Shells recognized as PowerShell (Windows-only naming).
_POWERSHELL_NAMES: Tuple[str, ...] = (
    "powershell.exe",
    "pwsh.exe",
    "powershell",
    "pwsh",
)


# Shells recognized as cmd.exe.
_CMD_NAMES: Tuple[str, ...] = ("cmd.exe", "cmd", "command.com")

# Shell kinds, which decide how a path is quoted for the shell.
SHELL_CMD: str = "cmd"
SHELL_POWERSHELL: str = "powershell"
SHELL_POSIX: str = "posix"

# Characters cmd.exe treats specially outside double quotes. (Quoting does
# not stop an interactive cmd from expanding %NAME% - there is no escape for
# that on its command line - but it keeps the rest of the path one argument.)
_CMD_SPECIAL: str = " \t&()[]{}^=;!'+,`~%<>|"
# The characters PowerShell reads as a single quote: the ASCII one and the
# typographic ones (about_Quoting_Rules). Inside a single-quoted string any
# of them ends the string unless it is doubled.
_POWERSHELL_SINGLE_QUOTES: str = "'\u2018\u2019\u201a\u201b"
# Characters PowerShell may read as syntax in a bare argument, the
# typographic double quotes included.
_POWERSHELL_SPECIAL: str = (
    ' \t&()[]{}$`";,@#<>|' + _POWERSHELL_SINGLE_QUOTES + "\u201c\u201d\u201e"
)


def _powershell_single_quoted(text: str) -> str:
    """*text* as a PowerShell single-quoted string."""
    for quote in _POWERSHELL_SINGLE_QUOTES:
        text = text.replace(quote, quote * 2)
    return "'" + text + "'"


def get_default_shell() -> str:
    return settings.get("terminal-shell")


def terminal_environment(
    base: Optional[Dict[str, str]], on_windows: bool
) -> Dict[str, str]:
    """The environment a shell is spawned with: *base* (or Ex.Co.'s own)
    plus the variables that tell programs what terminal they run in.

    ``TERM`` is set on Linux only. Started from a desktop launcher Ex.Co.
    has none, and without it ``clear`` fails and ``less``/``vim`` fall back
    to a dumb terminal; inherited from another emulator it would describe
    that one. Windows programs do not read ``TERM`` (Windows Terminal sets
    none), and MSYS tools pick their own. ``COLORTERM`` advertises the 24-bit
    colour the screen renders; ``TERM_PROGRAM`` names the emulator.
    """
    environment: Dict[str, str] = dict(os.environ if base is None else base)
    if not on_windows:
        environment["TERM"] = "xterm-256color"
    environment["COLORTERM"] = "truecolor"
    environment["TERM_PROGRAM"] = "ExCo"
    environment["TERM_PROGRAM_VERSION"] = str(data.application_version)
    return environment


def _write_temporary_script(prefix: str, suffix: str, text: str, encoding: str) -> str:
    """Write *text* to a new temporary file and return its path."""
    descriptor: int
    path: str
    descriptor, path = tempfile.mkstemp(prefix=prefix, suffix=suffix)
    with os.fdopen(descriptor, "w", encoding=encoding, newline="") as handle:
        handle.write(text)
    return path


def _remove_file(path: Optional[str]) -> None:
    if path is not None:
        try:
            os.remove(path)
        except OSError:
            pass


def shell_kind_of(shell: Union[str, List[str], None], on_windows: bool) -> str:
    """Which quoting rules *shell* (a command line or argv) follows.

    PowerShell and cmd.exe are recognised by the executable's name; anything
    else is a POSIX shell on Linux and - for want of a better guess -
    cmd-style on Windows, where double quotes are the common denominator.
    """
    tokens: List[str]
    if isinstance(shell, (list, tuple)):
        tokens = [str(part) for part in shell]
    elif isinstance(shell, str):
        tokens = ConPtyBackend._tokenize_windows_command(shell)
    else:
        tokens = []
    name: str = os.path.basename(tokens[0].replace("\\", "/")).lower() if tokens else ""
    if (
        name.endswith(".exe")
        and name not in _POWERSHELL_NAMES
        and name not in _CMD_NAMES
    ):
        # MSYS2/Cygwin builds of zsh, fish, dash, ksh... on Windows.
        name = name[: -len(".exe")]
    if name in _POWERSHELL_NAMES:
        return SHELL_POWERSHELL
    if name in _CMD_NAMES:
        return SHELL_CMD
    if name in ("bash", "bash.exe", "sh", "sh.exe", "zsh", "fish", "dash", "ksh"):
        return SHELL_POSIX
    return SHELL_CMD if on_windows else SHELL_POSIX


def quote_path(path: str, kind: str) -> str:
    """*path* as one argument for a shell of *kind*, quoted only if needed.

    cmd.exe takes double quotes (a Windows path cannot contain one).
    PowerShell and POSIX shells expand ``$`` and backticks inside double
    quotes, so they get single quotes, with an embedded quote doubled
    (PowerShell) or closed, escaped and reopened (POSIX).
    """
    if not path:
        return '""' if kind == SHELL_CMD else "''"
    if kind == SHELL_CMD:
        if any(char in _CMD_SPECIAL for char in path):
            return '"' + path + '"'
        return path
    if kind == SHELL_POWERSHELL:
        if any(char in _POWERSHELL_SPECIAL for char in path):
            return _powershell_single_quoted(path)
        return path
    return shlex.quote(path)


def cd_command(directory: str, kind: str) -> str:
    """The command that changes a shell of *kind* into *directory*.

    cmd.exe needs ``/d`` to change the drive as well, and cannot ``cd`` into
    a UNC path at all - ``pushd`` maps it to a drive letter first;
    PowerShell takes ``-LiteralPath`` so ``[`` and ``]`` in a name are not
    wildcards.
    """
    if kind == SHELL_CMD:
        if directory.startswith(("\\\\", "//")):
            return 'pushd "{}"'.format(directory)
        return 'cd /d "{}"'.format(directory)
    if kind == SHELL_POWERSHELL:
        return "Set-Location -LiteralPath {}".format(
            _powershell_single_quoted(directory)
        )
    return "cd -- {}".format(shlex.quote(directory))


def create_terminal_backend(
    shell: Optional[Union[str, List[str]]] = None,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    dimensions: Tuple[int, int] = (24, 80),
) -> "TerminalBackend":
    """
    Create the appropriate PTY backend for the current platform.

    Arguments:
        shell:      command to run inside the terminal. Defaults to the
                    configured 'terminal-shell' setting.
        cwd:        initial working directory of the spawned process.
        env:        environment dictionary for the spawned process.
        dimensions: (rows, columns) size of the terminal.
    """
    if shell is None:
        shell = get_default_shell()
    if data.on_windows:
        return ConPtyBackend(shell, cwd, env, dimensions)
    else:
        return PtyProcessBackend(shell, cwd, env, dimensions)


class TerminalBackend:
    """
    Base class for a PTY backend.

    Subclasses must implement the PTY accessors; the emulator talks only to
    this interface, never to the underlying process library directly.
    """

    shell: Union[str, List[str]]
    cwd: Optional[str]
    env: Optional[Dict[str, str]]
    dimensions: Tuple[int, int]
    process: Any
    # One cell in pixels, for the pixel fields of the PTY window size (Linux
    # TIOCSWINSZ); (0, 0) while unknown. Set by Terminal before setwinsize.
    cell_pixels: Tuple[int, int] = (0, 0)
    # time.monotonic() when the process was first seen to have ended (the
    # terminal's exit watcher sets it); None while it runs.
    exited_at: Optional[float] = None

    def __init__(
        self,
        shell: Union[str, List[str]],
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        dimensions: Tuple[int, int] = (24, 80),
    ) -> None:
        self.shell = shell
        self.cwd = cwd
        self.env = env
        self.dimensions = dimensions
        self.process = None

    def spawn(self) -> None:
        raise NotImplementedError

    def isalive(self) -> bool:
        raise NotImplementedError

    def read(self, size: Optional[int] = None) -> Union[bytes, str]:
        raise NotImplementedError

    def write(self, text: str) -> None:
        raise NotImplementedError

    def setwinsize(self, rows: int, cols: int) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def pid(self) -> Optional[int]:
        return None

    def exit_status(self) -> Optional[int]:
        """The exit code of a process that has ended, None when unknown."""
        try:
            status: Any = self._read_exit_status()
        except Exception:
            return None
        return status if isinstance(status, int) else None

    def _read_exit_status(self) -> Any:
        return None

    def shell_kind(self) -> str:
        """Quoting rules of the spawned shell (see shell_kind_of)."""
        return shell_kind_of(self.shell, data.on_windows)


class ConPtyBackend(TerminalBackend):
    """
    Windows backend using the Windows Pseudo Console (ConPTY).
    """

    # Startup statements written to a temporary script and applied via
    # '-NoExit -File' so they are active before the first prompt renders.
    POWERSHELL_INIT_STATEMENTS: Tuple[str, ...] = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
        "Set-PSReadLineOption -PredictionSource History",
        "Set-PSReadLineOption -PredictionViewStyle ListView",
    )
    # Statements for the legacy typed-injection path only: 'Set-ExecutionPolicy'
    # works when typed between prompts, but its module fails to autoload in a
    # '-File' startup script - there the equivalent is passed as a command
    # line flag instead.
    POWERSHELL_POLICY_STATEMENT: str = (
        "Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force"
    )
    # OSC 133 shell integration. This block is written to the startup script
    # but never echoed into the scrollback: it is a multi-line function, and
    # showing its source above every first prompt would be noise.
    #
    # It runs after the user's profile, so it *wraps* what the profile set up
    # instead of replacing it (as VS Code's integration does): the prompt
    # function in place - the built-in one, the profile's, oh-my-posh's or
    # starship's - still draws the prompt, and any Enter key binding stays
    # bound. The wrapper stamps 'D;<exit-code>' and 'A' before the prompt,
    # the cwd as OSC 9;9 (filesystem locations only), and 'B' after it;
    # $? and $LASTEXITCODE are given back first, because prompt themes read
    # them. 'C' is stamped when PSReadLine returns the accepted line, i.e. at
    # the start of the command's output, so the view can copy the region
    # from C to the next D.
    POWERSHELL_SHELL_INTEGRATION: str = """if (-not (Test-Path variable:global:__ExcoOriginalPrompt)) {
    $global:__ExcoOriginalPrompt = $function:prompt
}
$global:__ExcoLastError = if ($global:Error.Count) { $global:Error[0] } else { $null }
function global:prompt {
    $exitOk = $global:?
    $lastExit = Get-Variable LASTEXITCODE -Scope Global -ValueOnly -ErrorAction Ignore
    $newError = $null
    if ($global:Error.Count) { $newError = $global:Error[0] }
    $exitCode = 0
    if (-not $exitOk) {
        if ($null -ne $newError -and -not [object]::ReferenceEquals($newError, $global:__ExcoLastError)) {
            $exitCode = 1
        } elseif ($lastExit -is [int] -and $lastExit -ne 0) {
            $exitCode = $lastExit
        } else {
            $exitCode = 1
        }
    }
    $global:__ExcoLastError = $newError
    $esc = [char]27
    $marks = "$esc]133;D;$exitCode$esc\\$esc]133;A$esc\\"
    $location = $executionContext.SessionState.Path.CurrentLocation
    if ($location.Provider.Name -eq 'FileSystem') {
        $marks += "$esc]9;9;`"$($location.ProviderPath)`"$esc\\"
    }
    [Console]::Write($marks)
    if ($null -ne $lastExit) {
        $global:LASTEXITCODE = $lastExit
    }
    if (-not $exitOk) {
        Write-Error 'failure' -ErrorAction Ignore
    }
    if ($global:__ExcoOriginalPrompt) {
        $text = (& $global:__ExcoOriginalPrompt) -join ''
    } else {
        $text = "PS $location> "
    }
    "$text$esc]133;B$esc\\"
}
$__excoReadLine = Get-Command PSConsoleHostReadLine -ErrorAction SilentlyContinue
if ($__excoReadLine -is [System.Management.Automation.FunctionInfo]) {
    if (-not (Test-Path variable:global:__ExcoOriginalReadLine)) {
        $global:__ExcoOriginalReadLine = $__excoReadLine.ScriptBlock
    }
    function global:PSConsoleHostReadLine {
        $line = & $global:__ExcoOriginalReadLine
        [Console]::Write("$([char]27)]133;C$([char]27)\\")
        $line
    }
}
Remove-Variable __excoReadLine -ErrorAction Ignore
"""
    # cmd.exe startup, run through '/K' from a generated batch file. Every
    # line is prefixed with '@' instead of 'echo off', which would also hide
    # the interactive prompt afterwards. ConPTY passes the child's raw console
    # output through and pywinpty decodes it as UTF-8, so the codepage is
    # switched to UTF-8 first. PROMPT ($E is ESC) stamps OSC 133 'D' and 'A'
    # and reports the cwd as OSC 9;9 - cmd.exe has no command hook, so the
    # output boundary is inferred from the previous prompt and the exit code
    # is not available. The user's own PROMPT is kept behind the marks.
    CMD_INIT_LINES: Tuple[str, ...] = (
        "chcp 65001 >nul",
        'if not defined PROMPT set "PROMPT=$P$G"',
        'set "PROMPT=$E]133;D$E\\$E]133;A$E\\$E]9;9;$P$E\\%PROMPT%"',
    )

    def __init__(
        self,
        shell: Union[str, List[str]],
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        dimensions: Tuple[int, int] = (24, 80),
    ) -> None:
        super().__init__(shell, cwd, env, dimensions)
        self._startup_baked: bool = False
        self._shell_name: str = ""
        self._init_script_path: Optional[str] = None

    def spawn(self) -> None:
        import winpty

        command: Union[str, List[str]] = self.shell
        tokens: List[str] = (
            [str(part) for part in command]
            if isinstance(command, (list, tuple))
            else self._tokenize_windows_command(command)
        )
        name: str = os.path.basename(tokens[0]).lower() if tokens else ""
        self._shell_name = name
        # PowerShell initialization is applied through a generated startup
        # script (-NoExit -File); typing it into the PTY races shell
        # startup, and '-Command' context discards PSReadLine options.
        #
        # pywinpty is always given an argv list: it looks argv[0] up on PATH
        # and quotes the rest itself (list2cmdline). Given a string it splits
        # it with shlex.split(posix=False), which keeps the quotes, so a quoted
        # executable ("C:\Program Files\...") was never found; and the old
        # space-join of a list split an argument holding a space in two.
        spawn_command: Optional[List[str]] = None
        if name in _POWERSHELL_NAMES:
            spawn_command = self._build_powershell_spawn_string(tokens)
        elif name in _CMD_NAMES:
            spawn_command = self._build_cmd_spawn_string(tokens)
        self._startup_baked = spawn_command is not None
        if spawn_command is None:
            spawn_command = tokens
        try:
            self.process = winpty.PtyProcess.spawn(
                spawn_command,
                cwd=self.cwd,
                env=terminal_environment(self.env, on_windows=True),
                dimensions=(self.dimensions[0], self.dimensions[1]),
                backend=0,
            )
        except BaseException:
            # Nothing will run the startup script; do not leave it behind.
            self._remove_init_script()
            raise
        self._inject_startup_commands()

    @staticmethod
    def _tokenize_windows_command(command: str) -> List[str]:
        """
        Split a Windows command line into tokens on whitespace, honoring
        double quotes (the quotes themselves are dropped).
        """
        tokens: List[str] = []
        current: str = ""
        in_quotes: bool = False
        for char in command:
            if char == '"':
                in_quotes = not in_quotes
            elif char in (" ", "\t") and not in_quotes:
                if current:
                    tokens.append(current)
                    current = ""
            else:
                current += char
        if current:
            tokens.append(current)
        return tokens

    def _build_powershell_spawn_string(self, tokens: List[str]) -> Optional[List[str]]:
        """
        Bake the startup initialization into the spawned command line by
        writing it to a temporary script and launching PowerShell with
        '-NoExit -File'.

        The script-file context matters: options applied via '-Command'
        (or typed into the PTY before the first prompt) are discarded by
        PSReadLine when its first interactive session initializes, while
        options set from a startup *script* - like ones set in a profile -
        persist from the very first prompt. The user may configure
        arbitrary arguments in the 'terminal-shell' setting; flags they
        already supplied (-NoExit, -NoLogo, ...) are honored and never
        duplicated.

        Returns None when the command line cannot be rewritten safely
        ('-Command', '-File' or '-EncodedCommand' already present); the
        caller then falls back to typing the initialization into the PTY.
        """
        executable: str = tokens[0]
        args: List[str] = tokens[1:]
        lowered: List[str] = [arg.lower() for arg in args]
        for arg in lowered:
            if arg in ("-e", "-ec", "-encodedcommand") or arg.startswith(
                ("-command", "-file")
            ):
                return None
        extras: List[str] = []
        if "-nologo" not in lowered:
            extras.append("-NoLogo")
        if "-executionpolicy" not in lowered:
            extras.extend(["-ExecutionPolicy", "Bypass"])
        if "-noexit" not in lowered:
            extras.append("-NoExit")
        # '-File' must be last: anything after the script path would be
        # passed to the script as arguments.
        script_path: str = self._write_powershell_init_script()
        return [executable] + args + extras + ["-File", script_path]

    def _build_cmd_spawn_string(self, tokens: List[str]) -> Optional[List[str]]:
        """Run the cmd.exe initialization (CMD_INIT_LINES) through '/K'.

        Typed into the PTY, the setup raced the shell's startup and showed up
        in the scrollback; '/K' runs it before the first prompt. Returns None
        when the user's arguments already carry '/C' or '/K' (everything
        after either is a command line, so nothing can follow it); the
        setup is then typed in as before.
        """
        args: List[str] = tokens[1:]
        for arg in args:
            if arg.lower().startswith(("/c", "/k", "/r")):
                return None
        lines: List[str] = ["@" + line for line in self.CMD_INIT_LINES]
        path: str = _write_temporary_script(
            "exco-terminal-init-", ".cmd", "\r\n".join(lines) + "\r\n", "ascii"
        )
        self._init_script_path = path
        return tokens + ["/K", path]

    def _write_powershell_init_script(self) -> str:
        """
        Write the startup statements to a temporary .ps1 script and return
        its path. The file is removed again in close().

        Each statement is echoed in dim gray right before it runs, so the
        terminal visibly shows the initialization at the top of the
        scrollback, before the first prompt and any automatic 'cd'.
        """
        descriptor: int
        path: str
        descriptor, path = tempfile.mkstemp(prefix="exco-terminal-init-", suffix=".ps1")
        with os.fdopen(descriptor, "w", encoding="utf-8-sig") as handle:
            for statement in self.POWERSHELL_INIT_STATEMENTS:
                shown: str = statement.replace("'", "''")
                handle.write(f"Write-Host '+ {shown}' -ForegroundColor DarkGray\n")
                if statement.startswith("Set-PSReadLineOption"):
                    # The PSReadLine 2.0 that ships with Windows PowerShell
                    # 5.1 has no prediction options: say what is missing in
                    # one dim line instead of a red parameter error.
                    handle.write(
                        "try { " + statement + " -ErrorAction Stop } catch { "
                        "Write-Host '  (needs PSReadLine 2.2: "
                        "Install-Module PSReadLine -Scope CurrentUser)' "
                        "-ForegroundColor DarkGray }\n"
                    )
                else:
                    handle.write(statement + "\n")
            handle.write(self.POWERSHELL_SHELL_INTEGRATION + "\n")
        self._init_script_path = path
        return path

    def _remove_init_script(self) -> None:
        path: Optional[str] = self._init_script_path
        self._init_script_path = None
        _remove_file(path)

    def _inject_startup_commands(self) -> None:
        """
        Type shell-specific initialization commands into the PTY right
        after spawn.

        This is the fallback path, for when the user's arguments prevent
        baking the setup into the command line (see
        _build_powershell_spawn_string and _build_cmd_spawn_string).

        ConPTY passes the child's raw console output through unchanged, and
        pywinpty decodes it as UTF-8. cmd.exe writes OEM-codepage bytes, so
        non-ASCII text would be garbled unless the console codepage is set to
        UTF-8 first. For PowerShell a Process-scoped execution policy is also
        set so local scripts (e.g. '.venv\\Scripts\\activate') run for this
        session only; the machine/user policy in the registry stays untouched.
        PSReadLine predictive IntelliSense (history source, list view) is
        enabled too; an outdated PSReadLine (the one bundled with Windows
        PowerShell 5.1) prints a visible parameter error here, signaling
        that 'Install-Module PSReadLine' should be run.

        Commands are terminated with a bare carriage return, never CRLF:
        ConPTY turns the CR into Enter, but a following LF reaches the next
        prompt as Ctrl+J, which PSReadLine binds to AddLine - it opens an
        empty '>>' continuation that corrupts the first typed command.
        """
        if self._shell_name in _CMD_NAMES and not self._startup_baked:
            # The CMD_INIT_LINES, typed: '/C' or '/K' in the user's command
            # line left no room for them. Each line is parsed only when it
            # runs, so the last one sees the PROMPT the one before it set.
            for line in self.CMD_INIT_LINES:
                self.write("@" + line + "\r")
        elif self._shell_name in _POWERSHELL_NAMES and not self._startup_baked:
            self.write(self.POWERSHELL_POLICY_STATEMENT + "\r")
            for statement in self.POWERSHELL_INIT_STATEMENTS:
                self.write(statement + "\r")

    def isalive(self) -> bool:
        return self.process.isalive()

    def read(self, size: Optional[int] = None) -> str:
        if size is None:
            size = 4096
        return self.process.read(size)

    def write(self, text: str) -> None:
        self.process.write(text)

    def setwinsize(self, rows: int, cols: int) -> None:
        self.process.setwinsize(rows, cols)

    def close(self) -> None:
        try:
            self.process.terminate(force=True)
        except Exception:
            pass
        self._remove_init_script()

    def pid(self) -> int:
        return self.process.pid

    def _read_exit_status(self) -> Any:
        return self.process.exitstatus


class PtyProcessBackend(TerminalBackend):
    """
    Linux/Unix backend using ptyprocess.
    """

    # OSC 133 hooks for bash. PROMPT_COMMAND runs immediately before PS1 is
    # printed, so it stamps the previous command's end (with its exit status)
    # and the new prompt's start at the prompt row. PS0 runs after a command
    # line is read and before it executes, which is where the command/output
    # boundary belongs. Shells other than bash inherit the environment
    # unchanged, and a shell with no OSC 133 at all leaves the marks inert.
    BASH_PROMPT_HOOK: str = (
        "__exco_status=$?; "
        "printf '\\033]133;D;%s\\033\\\\' \"$__exco_status\"; "
        "printf '\\033]133;A\\033\\\\'; "
        "__exco_cwd=${PWD//%/%25}; "
        "__exco_cwd=${__exco_cwd//\\#/%23}; "
        "__exco_cwd=${__exco_cwd//\\?/%3F}; "
        "__exco_cwd=${__exco_cwd// /%20}; "
        'printf \'\\033]7;file://%s%s\\033\\\\\' "$HOSTNAME" "$__exco_cwd"; '
    )
    # Startup file for an interactive, non-login bash ('--rcfile'). It runs
    # the user's ~/.bashrc first (the system bashrc runs before it either
    # way) and then installs the hooks, so a PROMPT_COMMAND or PS0 the
    # bashrc assigns - rather than extends - no longer wipes them out, which
    # is what happened to the environment-only hooks. The prompt hook
    # stamps D (with the exit status, which it hands back so a prompt theme
    # still sees it), A and the cwd as OSC 7 (percent-encoding the
    # characters a URI parser would misread); PS1 ends with B, PS0 stamps C.
    # Unset variables are read with ':-' so a bashrc that runs 'set -u' does
    # not abort the hooks.
    BASH_RCFILE: str = r"""# Ex.Co. terminal shell integration (generated, removed when it closes)
if [ -f ~/.bashrc ]; then . ~/.bashrc; fi
__exco_prompt_hook() {
    local __exco_status=$?
    local __exco_cwd=${PWD//%/%25}
    __exco_cwd=${__exco_cwd//\#/%23}
    __exco_cwd=${__exco_cwd//\?/%3F}
    __exco_cwd=${__exco_cwd// /%20}
    [[ $__exco_cwd == /* ]] || __exco_cwd=/$__exco_cwd
    printf '\033]133;D;%s\033\\\033]133;A\033\\\033]7;file://%s%s\033\\' \
        "$__exco_status" "$HOSTNAME" "$__exco_cwd"
    return $__exco_status
}
if [[ "${PROMPT_COMMAND:-}" != *__exco_prompt_hook* ]]; then
    PROMPT_COMMAND="__exco_prompt_hook${PROMPT_COMMAND:+;$PROMPT_COMMAND}"
fi
PS0="${PS0:-}"$'\e]133;C\e\\'
PS1="${PS1:-}"'\[\e]133;B\e\\\]'
"""

    def __init__(
        self,
        shell: Union[str, List[str]],
        cwd: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        dimensions: Tuple[int, int] = (24, 80),
    ) -> None:
        super().__init__(shell, cwd, env, dimensions)
        self._init_script_path: Optional[str] = None

    @staticmethod
    def _rcfile_applies(argv: List[str]) -> bool:
        """Whether *argv* starts a plain interactive bash, the only kind
        that reads an '--rcfile' (a login shell reads its profile, and '-c'
        or a script argument is not interactive)."""
        if not argv or os.path.basename(argv[0]).lower() not in ("bash", "bash.exe"):
            return False
        return all(arg == "-i" for arg in argv[1:])

    def _spawn_argv_and_environment(
        self, argv: List[str]
    ) -> Tuple[List[str], Dict[str, str]]:
        """The command line and environment to spawn *argv* with."""
        if self._rcfile_applies(argv):
            path: str = _write_temporary_script(
                "exco-terminal-init-", ".bash", self.BASH_RCFILE, "utf-8"
            )
            self._init_script_path = path
            return (
                [argv[0], "--rcfile", path] + argv[1:],
                terminal_environment(self.env, on_windows=False),
            )
        return argv, terminal_environment(
            self._spawn_environment(argv), on_windows=False
        )

    BASH_PS0_HOOK: str = "\x1b]133;B\x1b\\\x1b]133;C\x1b\\"

    def _spawn_environment(self, argv: List[str]) -> Optional[Dict[str, str]]:
        """Return the environment to spawn *argv* with, adding bash hooks."""
        name: str = os.path.basename(argv[0]).lower() if argv else ""
        if name not in ("bash", "bash.exe"):
            return self.env
        environment: Dict[str, str] = dict(
            self.env if self.env is not None else os.environ
        )
        existing_prompt: str = environment.get("PROMPT_COMMAND", "")
        environment["PROMPT_COMMAND"] = self.BASH_PROMPT_HOOK + existing_prompt
        existing_ps0: str = environment.get("PS0", "")
        environment["PS0"] = self.BASH_PS0_HOOK + existing_ps0
        return environment

    def spawn(self) -> None:
        import ptyprocess

        command: Union[str, List[str]] = self.shell
        argv: List[str] = (
            shlex.split(command)
            if isinstance(command, str)
            else [str(part) for part in command]
        )
        spawn_argv: List[str]
        environment: Dict[str, str]
        spawn_argv, environment = self._spawn_argv_and_environment(argv)
        try:
            # The byte-level PtyProcess, not PtyProcessUnicode: that one
            # decodes strictly, so a read holding invalid UTF-8 (cat of a
            # binary file) raised in the reader thread and the whole chunk was
            # lost. Terminal decodes the bytes incrementally with
            # errors="replace" instead.
            self.process = ptyprocess.PtyProcess.spawn(
                spawn_argv,
                cwd=self.cwd,
                env=environment,
                dimensions=(self.dimensions[0], self.dimensions[1]),
            )
        except BaseException:
            _remove_file(self._init_script_path)
            self._init_script_path = None
            raise

    def isalive(self) -> bool:
        return self.process.isalive()

    def read(self, size: Optional[int] = None) -> bytes:
        if size is None:
            size = 4096
        return self.process.read(size)

    def write(self, text: str) -> None:
        self.process.write(text.encode("utf-8", errors="replace"))

    def setwinsize(self, rows: int, cols: int) -> None:
        """Set the PTY size, with the pixel size when the cell size is
        known: image tools (chafa, timg, viu) read it with TIOCGWINSZ, and
        ptyprocess's own setwinsize always reports 0 x 0 pixels."""
        width: int
        height: int
        width, height = self.cell_pixels
        if width > 0 and height > 0:
            try:
                import struct

                # POSIX-only modules: mypy reads them with the stubs of the
                # platform it runs on, where they are empty on Windows.
                fcntl: Any = __import__("fcntl")
                termios: Any = __import__("termios")
                fcntl.ioctl(
                    self.process.fd,
                    termios.TIOCSWINSZ,
                    struct.pack("HHHH", rows, cols, cols * width, rows * height),
                )
                return
            except Exception:
                pass
        self.process.setwinsize(rows, cols)

    def close(self) -> None:
        try:
            self.process.close()
        except Exception:
            pass
        _remove_file(self._init_script_path)
        self._init_script_path = None

    def pid(self) -> int:
        return self.process.pid

    def _read_exit_status(self) -> Any:
        # ptyprocess fills exitstatus only from isalive()/wait(); the reader
        # learns of the exit through an EOF and calls neither, so the status
        # stayed None and every failed shell looked like a clean exit. After
        # the EOF, isalive() reaps the child (a blocking waitpid on a process
        # that is already gone) and records its status. A shell killed by a
        # signal reports 128 + the signal number, as a POSIX shell would.
        process: Any = self.process
        process.isalive()
        if process.exitstatus is None and process.signalstatus is not None:
            return 128 + int(process.signalstatus)
        return process.exitstatus
