"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.

FILE DESCRIPTION:
    Module that holds functions for various uses
    that uses any library that is needed.
"""

import os
import subprocess

import fpdf

import data
import settings
import functions

# The family name the bundled PDF font is registered under. fpdf can only
# typeset text in fonts registered with 'add_font' from a font *file*; it
# cannot use an installed system font by name.
PDF_FONT_FAMILY: str = "Source Code Pro"


def create_pdf_from_text(output_pdf_path: str, text: str) -> None:
    """
    Write 'text' to a new PDF at 'output_pdf_path', in the bundled monospace
    font at the editor's current font size.
    """
    # Create instance of FPDF class
    pdf = fpdf.FPDF()

    # Add a page
    pdf.add_page()

    # Add the font. The deprecated 'uni=True' argument is gone: fpdf2 has
    # treated every TTF font as Unicode since v2.5.1, warns about the
    # parameter, and will remove it in a future release.
    font_file_path = functions.unixify_join(
        data.fonts_directory, "SourceCodePro/SourceCodePro-Regular.ttf"
    )
    pdf.add_font(PDF_FONT_FAMILY, fname=font_file_path)
    # Set font. Select the family registered just above. This used to select
    # 'current_editor_font_name', so with any editor font other than Source
    # Code Pro fpdf raised "Undefined font" and Print to PDF failed. The
    # editor font size is still honoured.
    font_size = settings.get("current_editor_font_size")
    line_height = font_size / 2
    pdf.set_font(PDF_FONT_FAMILY, size=font_size)

    # Add multi-cell to handle line wrapping
    pdf.multi_cell(0, line_height, text=text)

    # Save the PDF to the given output path
    pdf.output(output_pdf_path)


def open_pdf(path_to_pdf: str) -> None:
    """Open a PDF in the platform's default viewer."""
    if data.platform == "Windows":
        os.startfile(path_to_pdf)  # type: ignore[attr-defined]  # Windows-only
    else:
        # The path is passed as a separate argument, not pasted into a shell
        # command line. The old 'os.system(f"open {path}")' broke on paths
        # containing spaces and let shell metacharacters in a file name run.
        opener = "open" if data.platform == "Darwin" else "xdg-open"
        subprocess.Popen([opener, path_to_pdf])
