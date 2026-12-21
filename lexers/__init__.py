"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

##  FILE DESCRIPTION:
##      'lexer' package initialization

# Try importing the Cython module
cython_lexers_found: bool
try:
    import cython_lexers

    cython_lexers_found = True
except Exception as ex:
    cython_lexers_found = False
# Try importing the Nim module
nim_lexers_found: bool
try:
    import nim_lexers

    nim_lexers_found = True
except Exception as ex:
    nim_lexers_found = False

from lexers.ada import *
from lexers.awk import *
from lexers.builtin import *
from lexers.cicode import *
from lexers.cython import *
from lexers.functions import *
from lexers.go import *
from lexers.liquid import *
from lexers.nim import *
from lexers.oberon import *
from lexers.php import *
from lexers.python import *
from lexers.routeros import *
from lexers.rust import *
from lexers.skill import *
from lexers.smallbasic import *
from lexers.spice import *
from lexers.text import *
from lexers.zig import *


def generate_builtin_lexers() -> None:
    """
    Set colors for all other lexers by dynamically creating
    derived classes and adding styles to them.

    NOTE: nothing in Ex.Co. calls this; it is a development tool. Its output
    was saved as 'lexers/builtin.py', which has since been edited by hand
    (e.g. Markdown), so do not regenerate that file blindly.
    """
    # Lexers that were manually defined above
    predefined_lexers: list[str] = [
        "QsciLexerPython",
    ]
    # Themes that are missing when upgrading QScintilla
    missing_themes: dict[str, list[str]] = {}
    # Loop through the Qsci module lexers and adjust them
    lexer_strings: list[str] = []
    for i in data.__dict__.keys():
        if i.startswith("QsciLexer") and len(i) > len("QsciLexer"):
            if not (i in predefined_lexers):
                lexer_name = i.replace("QsciLexer", "")
                styles: dict[str, int] = {}
                cls = getattr(data, i)
                for j in dir(cls):
                    att_value = getattr(cls, j)
                    if j[0].isupper() == True and isinstance(att_value, int):
                        styles[j] = att_value
                cls_text = "class {0}(data.{1}):\n".format(lexer_name, i)
                cls_text += "    styles = {\n"
                for style in styles:
                    cls_text += '        "{0}" : {1},\n'.format(style, styles[style])
                cls_text += "    }\n"
                cls_text += "    \n"
                cls_text += "    def __init__(self, parent=None):\n"
                cls_text += "        super().__init__()\n"
                # 'set_theme' takes the theme *data*, not its name; this used
                # to emit 'settings.get("theme")' (the name), while
                # lexers/builtin.py uses 'settings.get_theme()'.
                cls_text += "        self.set_theme(settings.get_theme())\n"
                cls_text += "    \n"
                cls_text += "    def set_theme(self, theme):\n"
                cls_text += '        self.setDefaultColor(qt.QColor(settings.get_theme()["fonts"]["default"]["color"]))\n'
                cls_text += '        self.setDefaultPaper(qt.QColor(settings.get_theme()["fonts"]["default"]["background"]))\n'
                cls_text += "        self.setDefaultFont(settings.get_editor_font())\n"
                cls_text += "        missing_themes['{}'] = []\n".format(lexer_name)
                # Emit the per-style loop ONCE. It used to be wrapped in a
                # 'for style in styles:' loop, so every generated 'set_theme'
                # repeated the whole style loop once per style (quadratic:
                # 989 copies in lexers/builtin.py, about 12,000 Qt calls per
                # HTML 'set_theme').
                cls_text += "        for style in self.styles.keys():\n"
                cls_text += "            try:\n"
                cls_text += "                self.setPaper(\n"
                cls_text += '                    qt.QColor(settings.get_theme()["fonts"][style.lower()]["background"]),\n'
                cls_text += "                    self.styles[style]\n"
                cls_text += "                )\n"
                cls_text += '                lexers.set_font(self, style, theme["fonts"][style.lower()])\n'
                cls_text += "            except:\n"
                cls_text += (
                    "               if not(style in missing_themes['{}']):\n".format(
                        lexer_name
                    )
                )
                cls_text += (
                    "                   missing_themes['{}'].append(style)\n".format(
                        lexer_name
                    )
                )
                cls_text += "        if len(missing_themes['{}']) != 0:\n".format(
                    lexer_name
                )
                cls_text += (
                    "            print(\"Lexer '{}' missing themes:\")\n".format(
                        lexer_name
                    )
                )
                cls_text += "            for mt in missing_themes['{}']:\n".format(
                    lexer_name
                )
                cls_text += "                print('    - ' + mt)\n"
                cls_text += "            raise Exception(\"Lexer '{}' has missing themes!\")\n".format(
                    lexer_name
                )
                lexer_strings.append(cls_text)
    exec("\n".join(lexer_strings))
