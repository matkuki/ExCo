"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

import ctypes
import itertools
import json
import locale
import os
import pathlib
import re
import secrets
import stat
import sys
from typing import Any

import constants
import data

# P1-1 fix (Autor: OpenCode / Big Pickle): detect the source encoding before
# decoding so replace-in-files cannot mangle CP1250/UTF-16/legacy byte streams.
#
# Encodings tried, in order, on bytes WITHOUT a NUL byte (8-bit text).
# The previous single list tried "utf-16" right after cp1250. utf-16 decodes
# almost any even-length byte string, so a Western (cp1252) file using a byte
# cp1250 leaves undefined (0x81, 0x83, 0x88, 0x90, 0x98) decoded as UTF-16
# garbage, and find/replace-in-files silently missed its text. Three entries
# were removed because they could never be selected: "ascii" (a subset of
# utf-8, which is tried first), "latin-1" (an alias of iso-8859-1), and
# "gb2312" (after iso-8859-1, which accepts every byte). "cp1252" now covers
# Western files that cp1250 rejects, before the iso-8859-1 catch-all.
TEXT_ENCODINGS: tuple[str, ...] = (
    "utf-8",
    "cp1250",
    "cp1252",
    "iso-8859-1",
)
# Encodings tried first on bytes that DO contain a NUL byte. 8-bit text never
# contains NUL, while BOM-less UTF-16/32 text is full of them, so the UTF-16/32
# codecs are only considered then. utf-32 comes first because it is the
# stricter decoder: UTF-32 text would also "decode" as UTF-16, with NULs.
WIDE_TEXT_ENCODINGS: tuple[str, ...] = (
    "utf-32",
    "utf-16",
)
# P1-1 fix (Autor: OpenCode / Big Pickle): BOMs are explicit byte metadata;
# the leading U+FEFF is removed from decoded text and re-emitted on save.
# (signature, decoding encoding, prepend signature explicitly on write)
BOM_ENCODINGS: tuple[tuple[bytes, str, bool], ...] = (
    (b"\x00\x00\xfe\xff", "utf-32-be", True),
    (b"\xff\xfe\x00\x00", "utf-32-le", True),
    (b"\xef\xbb\xbf", "utf-8-sig", False),
    (b"\xfe\xff", "utf-16-be", True),
    (b"\xff\xfe", "utf-16-le", True),
)
# P1-6 fix (Autor: OpenCode / Big Pickle): the read-only bit is cleared only
# around the atomic rename and restored on the replacement file.
READONLY_ATTRIBUTE: int = 0x1


def _windows_attributes(path: str) -> int | None:
    """Return Windows file attributes, or None off Windows/unavailable.

    P1-6 fix (Autor: OpenCode / Big Pickle): capture attributes before an
    atomic rename so hidden/read-only flags can be restored on the new inode.
    """
    if os.name != "nt":
        return None
    try:
        return int(getattr(os.stat(path), "st_file_attributes"))
    except Exception:
        return None


def _set_windows_attributes(path: str, attributes: int) -> None:
    """Best-effort attribute restore; failures must not fail the save.

    P1-6 fix (Autor: OpenCode / Big Pickle): restore the full Windows attribute
    set after a save so hidden/read-only flags survive the inode change.
    """
    if os.name != "nt":
        return
    windll: Any = getattr(ctypes, "windll", None)
    if windll is None:
        return
    try:
        windll.kernel32.SetFileAttributesW(os.path.abspath(path), attributes)
    except Exception:
        pass


def _write_in_place(data: bytes, file_with_path: str) -> Exception | None:
    """Last-resort write when the directory cannot host a temporary file.

    P1-6 fix (Autor: OpenCode / Big Pickle): allow saves in read-only
    directories while warning loudly that this fallback is not crash-atomic.

    This is not crash-atomic: the existing file is overwritten through `r+b`
    and truncated only after the new bytes are safely on disk. It exists for
    read-only directories where a rename-based save is impossible. The warning
    goes to stderr, which Ex.Co. redirects to its output log.
    """
    print(
        f"ExCo: atomic save unavailable for '{file_with_path}'; writing in place.",
        file=sys.stderr,
    )
    attributes: int | None = _windows_attributes(file_with_path)
    readonly_cleared: bool = False
    try:
        if attributes is not None and attributes & READONLY_ATTRIBUTE:
            _set_windows_attributes(file_with_path, attributes & ~READONLY_ATTRIBUTE)
            readonly_cleared = True
        with open(file_with_path, "r+b") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            file.truncate()
        return None
    except Exception as ex:
        return ex
    finally:
        if readonly_cleared and attributes is not None:
            _set_windows_attributes(file_with_path, attributes)


def _atomic_write_bytes(data: bytes, file_with_path: str) -> Exception | None:
    """Write bytes via a sibling temp file and an atomic rename.

    P1-4 fix (Autor: OpenCode / Big Pickle): centralize atomic byte writes so
    JSON settings, IPC inboxes and PID lists share the same durability rules.

    Returns None on success and the caught exception on failure, so callers can
    keep their existing True/Exception return convention.
    """
    temp_path: str | None = None
    temp_created: bool = False
    readonly_cleared: bool = False
    destination: str = (
        os.path.realpath(file_with_path)
        if os.path.islink(file_with_path)
        else file_with_path
    )
    directory: str = os.path.dirname(os.path.abspath(destination))
    destination_stat: Any = None
    attributes: int | None = None
    try:
        destination_stat = os.stat(destination)
        raw_attributes: Any = getattr(destination_stat, "st_file_attributes", None)
        if raw_attributes is not None:
            attributes = int(raw_attributes)
    except OSError:
        destination_stat = None

    try:
        flags: int = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_BINARY", 0)
        while True:
            temp_path = os.path.join(
                directory, f".exco-write-{secrets.token_hex(8)}.tmp"
            )
            try:
                fd: int = os.open(temp_path, flags, 0o666)
                temp_created = True
                break
            except FileExistsError:
                continue
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        if destination_stat is not None:
            try:
                os.chmod(temp_path, stat.S_IMODE(destination_stat.st_mode))
            except OSError:
                pass
        # P1-6 fix (Autor: OpenCode / Big Pickle): Windows refuses to replace a
        # read-only target. Clear the flag for the rename, then put the complete
        # attribute set back on the new file.
        if attributes is not None and attributes & READONLY_ATTRIBUTE:
            _set_windows_attributes(destination, attributes & ~READONLY_ATTRIBUTE)
            readonly_cleared = True
        os.replace(temp_path, destination)
        temp_path = None
        if attributes is not None:
            _set_windows_attributes(destination, attributes)
        # Persist the directory entry as well; fsyncing only the file's data can
        # leave the rename lost after a power failure. Windows rejects opening
        # directories this way, so this is best-effort.
        try:
            directory_fd: int = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
        return None
    except PermissionError as ex:
        if not temp_created and destination_stat is not None:
            return _write_in_place(data, destination)
        return ex
    except Exception as ex:
        return ex
    finally:
        # `temp_path` is cleared only after a successful rename; while it is
        # still set, any failure left the original destination in place.
        if temp_path is not None:
            if readonly_cleared and attributes is not None:
                _set_windows_attributes(destination, attributes)
            try:
                os.remove(temp_path)
            except OSError:
                pass


def write_json_file(filepath: str, json_data: Any, indent: int = 2) -> None:
    """Write JSON atomically so a crash cannot leave a truncated config.

    P1-4 fix (Autor: OpenCode / Big Pickle): settings/inbox writes no longer
    use a plain `open(..., "w")` that could leave partial JSON after a crash.
    """
    text: str = json.dumps(json_data, indent=indent, ensure_ascii=False)
    error: Exception | None = _atomic_write_bytes(text.encode("utf-8"), filepath)
    if error is not None:
        raise error


def load_json_file(filepath) -> str:
    with open(filepath, "r", encoding="utf-8", newline="\n") as f:
        json_data = json.load(f)
        f.close()
    return json_data


def are_paths_same(path1, path2) -> bool:
    return pathlib.Path(path1).resolve() == pathlib.Path(path2).resolve()


def is_parent_directory(base_path: str, tested_path: str) -> bool:
    base = pathlib.Path(base_path).resolve()
    tested = pathlib.Path(tested_path).resolve()

    try:
        tested.relative_to(base)
        return base != tested  # Exclude exact match
    except ValueError:
        return False


def get_file_size_Mb(file_with_path):
    """Get the file size in Mb"""
    size_bytes = os.path.getsize(file_with_path)
    # Convert size into megabytes
    size_Mb = size_bytes / (1024 * 1024)
    # return the size in megabyte
    return size_Mb


def replace_text_in_files_enum(
    search_text,
    replace_text,
    search_dir,
    case_sensitive=False,
    search_subdirs=True,
    file_filter=None,
):
    """
    The second version of replace_text_in_files, that goes line-by-line
    and replaces found instances and stores the line numbers,
    at which the replacements were made. Returns -3 if a file could
    not be saved.
    """
    # Check if the directory is valid
    if not os.path.isdir(search_dir):
        return -1
    # Check if searching over multiple lines
    elif "\n" in search_text:
        return -2
    # Get the files with the search string in them
    found_files = find_files_with_text(
        search_text,
        search_dir,
        case_sensitive=case_sensitive,
        search_subdirs=search_subdirs,
        break_on_find=False,
        file_filter=file_filter,
    )
    if found_files is None:
        return {}
    # P0-3 fix (Autor: OpenCode / Big Pickle): the search text is literal, so
    # escape it. Use the same Unicode-aware IGNORECASE matching as the search
    # helpers below; str.lower() and re.IGNORECASE disagree for some characters,
    # which used to mark lines as replaced without changing them.
    flags = 0 if case_sensitive else re.IGNORECASE
    compiled_search_re = re.compile(re.escape(search_text), flags)
    # Loop through the found list and replace the text
    return_files = {}
    for file in found_files:
        # P1-1/P1-2 fix (Autor: OpenCode / Big Pickle): read with the file's own
        # encoding, BOM and line endings; text is normalized to LF internally
        # and all three pieces of metadata are restored by write_to_file.
        file_text, encoding, errors, eol, bom = read_file_with_metadata(file)
        if file_text is None:
            return -3
        file_text_list = file_text.split("\n")
        # Cycle through the lines, replacing text and storing the line numbers of replacements
        for i, line in enumerate(file_text_list):
            if compiled_search_re.search(line):
                return_files.setdefault(file, []).append(i)
                file_text_list[i] = compiled_search_re.sub(
                    lambda _match: replace_text, line
                )
        # P0-3 fix (Autor: OpenCode / Big Pickle): never report a successful
        # replacement when the destination could not be saved.
        replaced_text = "\n".join(file_text_list)
        write_result = write_to_file(
            replaced_text, file, encoding=encoding, errors=errors, eol=eol, bom=bom
        )
        if write_result is not True:
            return -3
    # Return the found files list
    return return_files


def find_files_by_name(
    search_filename, search_dir, case_sensitive=False, search_subdirs=True
):
    """
    Find file with search_filename string in its name in the specified directory.
    """
    # Check if the directory is valid
    if not os.path.isdir(search_dir):
        return None
    # Create an empty file list
    found_file_list = []
    # Check if subdirectories should be included
    if search_subdirs:
        walk_tree = os.walk(search_dir)
    else:
        # Only use the first generator value(only the top directory)
        walk_tree = [next(os.walk(search_dir))]
    for root, subFolders, files in walk_tree:
        for file in files:
            # Merge the path and filename
            full_with_path = os.path.join(root, file)
            # Set the comparison according to case sensitivity
            if not case_sensitive:
                compare_actual_filename = file.lower()
                compare_search_filename = search_filename.lower()
            else:
                compare_actual_filename = file
                compare_search_filename = search_filename
            # Test if the name of the file contains the search string
            if compare_search_filename in compare_actual_filename:
                # On windows, the function "os.path.join(root, file)" line gives a combination of "/" and "\\",
                # which looks weird but works. The replace was added to have things consistent in the return file list.
                full_with_path = full_with_path.replace("\\", "/")
                found_file_list.append(full_with_path)
    # Return the generated list
    return found_file_list


def _walk_text_files(
    search_dir, search_subdirs=True, file_filter=None, cancel_flag=None
):
    """Yield text file paths in search_dir matching file_filter."""
    if not os.path.isdir(search_dir):
        return
    walk_tree = os.walk(search_dir) if search_subdirs else [next(os.walk(search_dir))]
    for root, subFolders, files in walk_tree:
        for file in files:
            if cancel_flag and cancel_flag():
                return
            if file_filter is not None:
                _, file_extension = os.path.splitext(file)
                if file_extension.lower() not in file_filter:
                    continue
            full_with_path = os.path.join(root, file)
            if test_text_file(full_with_path) is not None:
                yield full_with_path.replace("\\", "/")


def find_files_with_text(
    search_text,
    search_dir,
    case_sensitive=False,
    search_subdirs=True,
    break_on_find=False,
    file_filter=None,
):
    """
    Search for the specified text in files in the specified directory and return a file list.
    """
    # Check if the directory is valid
    if os.path.isdir(search_dir) == False:
        return None
    # Create an empty file list
    text_file_list = list(_walk_text_files(search_dir, search_subdirs, file_filter))
    # P0-3 fix (Autor: OpenCode / Big Pickle): use one Unicode-aware literal
    # matcher for both finding and replacing; raw patterns changed semantics.
    search_re = (
        None if case_sensitive else re.compile(re.escape(search_text), re.IGNORECASE)
    )
    # Search for the text in found files
    return_file_list = []
    for file in text_file_list:
        try:
            file_text = read_file_to_string(file)
            # Check if file contains the search string
            matched = (
                search_text in file_text
                if search_re is None
                else search_re.search(file_text) is not None
            )
            if matched:
                return_file_list.append(file)
                # Check if break option on first find is true
                if break_on_find == True:
                    break
        except (OSError, UnicodeError, TypeError) as error:
            # P2-4 fix (Autor: OpenCode / Big Pickle): an unreadable/undecodable
            # file used to be skipped without a trace. Keep searching, but make
            # the skip visible in the redirected output log.
            print(
                f"ExCo: skipped unreadable file '{file}' during text search: {error}",
                file=sys.stderr,
            )
            continue
    # Return the generated list
    return return_file_list


def find_files_with_text_enum(
    search_text,
    search_dir,
    case_sensitive=False,
    search_subdirs=True,
    break_on_find=False,
    file_filter=None,
    cancel_flag=lambda: False,
):
    """
    Search for the specified text in files in the specified directory and return a file list and
    lines where the text was found at.
    """
    if os.path.isdir(search_dir) == False:
        return "Invalid directory!"
    elif "\n" in search_text:
        return "Cannot search over multiple lines!"
    elif search_text == "":
        return "Cannot search for empty string!"

    text_file_list = list(
        _walk_text_files(search_dir, search_subdirs, file_filter, cancel_flag)
    )
    # P0-3 fix (Autor: OpenCode / Big Pickle): one escaped, Unicode-aware
    # matcher keeps the reported lines consistent with the text actually found.
    search_re = (
        None if case_sensitive else re.compile(re.escape(search_text), re.IGNORECASE)
    )

    return_file_dict = {}
    for file in text_file_list:
        if cancel_flag():
            return "Search canceled!"
        try:
            file_lines = read_file_to_list(file)

            for i, line in enumerate(file_lines):
                if cancel_flag():
                    return "Search canceled!"
                matched = (
                    search_text in line
                    if search_re is None
                    else search_re.search(line) is not None
                )
                if matched:
                    return_file_dict.setdefault(file, []).append(i)
                    if break_on_find:
                        return return_file_dict
        except (OSError, UnicodeError, TypeError) as error:
            # P2-4 fix (Autor: OpenCode / Big Pickle): report files that cannot
            # be read instead of dropping their matches silently.
            print(
                f"ExCo: skipped unreadable file '{file}' during line search: {error}",
                file=sys.stderr,
            )
            continue

    return return_file_dict


def test_text_file(file_with_path):
    """Test if a file is a plain text file and can be read"""
    # Try to read all of the lines in the file, return None if there is an error
    # (using Grace Hopper's/Alex Martelli's forgivness/permission principle)
    try:
        file = open(
            file_with_path, "r", encoding=locale.getpreferredencoding(), errors="strict"
        )
        # Read only a couple of lines in the file
        for line in itertools.islice(file, 10):
            line = line
        file.readlines()
        # Close the file handle
        file.close()
        # Return the systems preferred encoding
        return locale.getpreferredencoding()
    except (OSError, UnicodeError) as error:
        # P2-4 fix (Autor: OpenCode / Big Pickle): a real decode failure is
        # logged before trying fallback encodings. A missing path is a normal
        # probe in the settings loader, so it is deliberately silent.
        if os.path.isfile(file_with_path) or isinstance(error, UnicodeError):
            print(
                f"ExCo: preferred encoding failed for '{file_with_path}': {error}",
                file=sys.stderr,
            )
        test_encodings = ["utf-8", "ascii", "utf-16", "utf-32", "iso-8859-1", "latin-1"]
        for current_encoding in test_encodings:
            try:
                file = open(
                    file_with_path, "r", encoding=current_encoding, errors="strict"
                )
                # Read only a couple of lines in the file
                for line in itertools.islice(file, 10):
                    line = line
                # Close the file handle
                file.close()
                # Return the succeded encoding
                return current_encoding
            except (OSError, UnicodeError):
                # Error occured while reading the file, skip to next iteration
                continue
    # Error, no encoding was correct
    return None


def test_binary_file(file_with_path):
    """Test if a file is in binary format"""
    file = open(file_with_path, "rb")
    # Read only a couple of lines in the file
    binary_text = None
    for line in itertools.islice(file, 20):
        if b"\x00" in line:
            # Return to the beginning of the binary file
            file.seek(0)
            # Read the file in one step
            binary_text = file.read()
            break
    file.close()
    # Return the result
    return binary_text


def get_file_type(file_with_path, check_content=True):
    """Get file extension and return file type as string"""
    # Initialize it as unknown and change it in the if statement
    file_type = "unknown"
    # Split the file and path
    path, file = os.path.split(file_with_path)
    # Split file name and extension
    file_name, file_extension = os.path.splitext(file)
    if file_with_path.lower() == data.config_file.lower() or file.lower() == "exco.ini":
        # First check to see if the user functions file has been opened
        file_type = "python"
    elif file_name.lower() == "makefile":
        file_type = "makefile"
    elif "cmakelists" in file_name.lower():
        file_type = "cmake"
    else:
        for k, v in data.supported_file_extentions.items():
            if file_extension.lower() in v:
                file_type = k
                break
        else:
            if check_content == True:
                # The file extension was not recognized,
                # try the file contents for more information
                file_type = test_file_content_for_type(file_with_path)
                # If the file content did not give any useful information,
                # set the content as text
                if file_type == "unknown":
                    file_type = "text"
            else:
                file_type = "text"
    # Return file type string
    return file_type


def test_file_content_for_type(file_with_path):
    """Test the first line of a file for relevant file type data"""
    file_type = "unknown"
    try:
        first_line = ""
        # Read the first non-empty line in the file
        with open(file_with_path, "r") as file:
            lines = file.readlines()
            for line in lines:
                if line.strip() == "":
                    continue
                else:
                    first_line = line
                    break
        # Prepare the line
        first_line = first_line.lower().strip()
        # Check the line content
        if "<?xml" in first_line:
            file_type = "xml"
        elif "<?php" in first_line:
            file_type = "php"
        elif "#!" in first_line and "python" in first_line:
            file_type = "python"
        elif "#!" in first_line and "perl" in first_line:
            file_type = "perl"
        elif "#!" in first_line and "ruby" in first_line:
            file_type = "ruby"
        elif (
            ("#!" in first_line and "bash" in first_line)
            or ("#!" in first_line and "dash" in first_line)
            or ("#!" in first_line and "sh" in first_line)
        ):
            file_type = "bash"
        # Return the file type
        return file_type
    except (OSError, UnicodeError) as error:
        # P2-4 fix (Autor: OpenCode / Big Pickle): unreadable files now leave a
        # diagnostic in the output log instead of looking like "unknown" data.
        print(
            f"ExCo: cannot inspect file type of '{file_with_path}': {error}",
            file=sys.stderr,
        )
        return file_type


def _dominant_eol(text: str) -> str | None:
    """Return the most common line ending in already-decoded text."""
    crlf_count: int = text.count("\r\n")
    lf_count: int = text.count("\n") - crlf_count
    cr_count: int = text.count("\r") - crlf_count
    if crlf_count > 0 and crlf_count >= lf_count and crlf_count >= cr_count:
        return "\r\n"
    if lf_count > 0 and lf_count >= cr_count:
        return "\n"
    if cr_count > 0:
        return "\r"
    return None


def _detect_text_encoding(raw: bytes) -> tuple[str, str]:
    """Return the encoding and error policy that best decodes raw bytes."""
    for bom, encoding, _prepend in BOM_ENCODINGS:
        if raw.startswith(bom):
            return encoding, "strict"
    # BOM-less UTF-16/32 only when NUL bytes are present (see
    # WIDE_TEXT_ENCODINGS); otherwise straight to the 8-bit encodings.
    candidates: tuple[str, ...] = TEXT_ENCODINGS
    if b"\x00" in raw:
        candidates = WIDE_TEXT_ENCODINGS + TEXT_ENCODINGS
    for encoding in candidates:
        try:
            raw.decode(encoding, errors="strict")
            return encoding, "strict"
        except UnicodeDecodeError:
            continue
    # No declared/declareable encoding: keep undecodable bytes recoverable.
    return "utf-8", "surrogateescape"


def read_file_with_metadata(
    file_with_path: str,
) -> tuple[str | None, str, str, str | None, bytes]:
    """Read a text file and return (text, encoding, errors, eol, bom).

    P1-1/P1-2 fix (Autor: OpenCode / Big Pickle): return the metadata needed to
    round-trip the original bytes after a text replacement.

    Newlines in the returned text are normalized to LF and a byte-order mark
    is removed from the text; `eol` and `bom` let a caller restore both exactly.
    """
    try:
        with open(file_with_path, "rb") as file:
            raw: bytes = file.read()
    except OSError as error:
        # P2-4 fix (Autor: OpenCode / Big Pickle): only I/O failures mean "no
        # metadata"; other exceptions must not be swallowed here.
        print(
            f"ExCo: cannot read metadata for '{file_with_path}': {error}",
            file=sys.stderr,
        )
        return None, "utf-8", "strict", None, b""

    signature: tuple[bytes, str, bool] | None = next(
        (entry for entry in BOM_ENCODINGS if raw.startswith(entry[0])), None
    )
    if signature is not None:
        encoding, errors = signature[1], "strict"
    elif b"\x00" in raw:
        encoding, errors = "utf-8", "replace"
    else:
        encoding, errors = _detect_text_encoding(raw)

    try:
        text: str = raw.decode(encoding, errors=errors)
    except (UnicodeError, LookupError) as error:
        # P2-4 fix (Autor: OpenCode / Big Pickle): an unknown codec or a failed
        # decode is reported instead of being hidden as a generic read failure.
        print(
            f"ExCo: cannot decode '{file_with_path}' as {encoding}: {error}",
            file=sys.stderr,
        )
        return None, encoding, errors, None, b""

    bom: bytes = b""
    if signature is not None:
        if text.startswith("\ufeff"):
            text = text[1:]
        if signature[2]:
            bom = signature[0]
    eol: str | None = _dominant_eol(text)
    if eol is not None and eol != "\n":
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text, encoding, errors, eol, bom


def read_file_to_string(file_with_path: str) -> str | None:
    """Read contents of a text file to a single string (LF-normalized).

    P1-1/P1-2 fix (Autor: OpenCode / Big Pickle): all readers now share the
    metadata-aware decoder so encoding, BOM and EOL handling cannot diverge.
    """
    text, _encoding, _errors, _eol, _bom = read_file_with_metadata(file_with_path)
    return text


def detect_file_eol(file_with_path: str) -> str | None:
    """Detect the dominant line ending of a file by reading raw bytes,
    so the result is not affected by universal-newline translation.
    Returns None when the file contains no line ends at all.

    P1-2 fix (Autor: OpenCode / Big Pickle): share the metadata decoder's EOL
    detection so replacement and detection agree on CRLF/LF/CR files.
    """
    try:
        with open(file_with_path, "rb") as file:
            chunk: bytes = file.read(1024 * 1024)
    except OSError as error:
        # P2-4 fix (Autor: OpenCode / Big Pickle): distinguish an unreadable
        # file from a file with no line endings.
        print(
            f"ExCo: cannot detect EOL of '{file_with_path}': {error}", file=sys.stderr
        )
        return None
    # Latin-1 maps bytes to code points one-to-one, so CR/LF counts are exact.
    return _dominant_eol(chunk.decode("latin-1"))


def read_binary_file_as_generator(file_object, chunk_size=1024):
    """
    Lazy function (generator) to read a file piece by piece.
    Default chunk size: 1k.
    """
    while True:
        data = file_object.read(chunk_size)
        if not data:
            break
        yield data


def read_file_to_list(file_with_path):
    """Read contents of a text file to a list"""
    text = read_file_to_string(file_with_path)
    if text != None:
        return text.split("\n")
    else:
        return None


def write_to_file(
    text: str,
    file_with_path: str,
    encoding: str = "utf-8",
    errors: str | None = None,
    eol: str | None = None,
    bom: bytes = b"",
) -> bool | Exception:
    """Write text atomically, preserving the requested encoding, EOL and BOM.

    P0-2 fix (Autor: OpenCode / Big Pickle): the sibling temp file, fsync and
    `os.replace` keep the original intact when a write fails.
    P1-1/P1-2 fix (Autor: OpenCode / Big Pickle): encoding, BOM and EOL are
    caller-controlled so replaced files round-trip byte-for-byte.

    `errors` is passed straight to `str.encode`; when omitted, UTF-8 keeps
    surrogate escapes recoverable and legacy encodings keep their old
    replace-unrepresentable-characters behaviour. `eol` converts internal LF
    text to the file's original line ending, and `bom` restores a signature
    that the encoding itself does not emit.
    """
    if errors is None:
        errors = "surrogateescape" if encoding in ("utf-8", "utf-8-sig") else "replace"
    if eol is not None and eol != "\n":
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", eol)
    try:
        data: bytes = bom + text.encode(encoding, errors=errors)
    except Exception as ex:
        return ex
    error: Exception | None = _atomic_write_bytes(data, file_with_path)
    return True if error is None else error
