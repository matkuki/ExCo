"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

import os
import sys
import shutil
import subprocess

# Check if we are on Windows
if sys.platform != "win32":
    print("We are not on Windows!")
    sys.exit(1)
# Check if Nim is installed. A missing 'nim' executable raises OSError
# (FileNotFoundError) and a failing one CalledProcessError; both used to escape
# as a traceback instead of reaching the friendly message below.
try:
    output = subprocess.check_output(["nim", "--version"]).decode("utf-8")
except (OSError, subprocess.CalledProcessError):
    output = ""
if output.startswith("Nim Compiler Version") == False:
    print("Nim is not installed on the system!")
    sys.exit(1)

# The launcher starts Ex.Co. with the windowless interpreter that belongs to
# the Python running this script (venv or system install), instead of the
# hard-coded "C:/Python313/pythonw.exe", which only existed on one machine.
pythonw_path: str = os.path.join(
    os.path.dirname(sys.executable), "pythonw.exe"
).replace("\\", "/")
if not os.path.isfile(pythonw_path):
    print("Cannot find 'pythonw.exe' next to {}!".format(sys.executable))
    sys.exit(1)

# Copy the icon to this script's location
shutil.copy("../resources/exco-icon-win.ico", "exco-icon-win.ico")

with open("exco.rs", "w+") as f:
    f.write('0 ICON "exco-icon-win.ico"')
    f.close()

# The generated launcher uses 'os.joinPath' / 'os.parentDir'. The old
# 'import ospaths' module was deprecated and then removed from Nim, so the
# generated file no longer compiled. The interpreter path is filled into the
# '{pythonw}' placeholder with str.format; the Nim template contains no other
# curly braces, so nothing else is affected by the formatting.
with open("exco.nim", "w+") as f:
    f.write(
        """
#[
    Compile with:
        nim c --out:ExCo.exe --passL:exco.res exco.nim
]#

import os
import osproc

# Parse the arguments
let arguments = os.commandLineParams()
let main_script_path = os.joinPath(
    os.parentDir(os.getAppFilename()), "exco.py"
)
echo main_script_path
var parameters = @[main_script_path]
for arg in arguments:
    parameters.add(arg)
# Run ExCo process
discard osproc.startProcess(
    command="{pythonw}",
    workingDir="",
    args=parameters,
    env=nil
)
""".format(pythonw=pythonw_path)
    )
    f.close()

# Create the resource file
os.system("windres exco.rs -O coff -o exco.res")
# Compile with Nim and pass the resource file to the underlying C compiler
os.system("nim c --app:gui --out:ExCo.exe --passL:exco.res exco.nim")

# Clean up
os.remove("exco.rs")
os.remove("exco.res")
os.remove("exco.nim")
os.remove("exco-icon-win.ico")
# shutil.rmtree("nimcache/")
