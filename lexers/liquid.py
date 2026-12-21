"""
Copyright (c) 2013-present Matic Kukovec.
Released under the GNU GPL3 license.

For more information check the 'LICENSE.txt' file.
For complete license information of the dependencies, check the 'additional_licenses' directory.
"""

##  FILE DESCRIPTION:
##      Lexer for Shopify Liquid templates: Liquid tags/output, a light HTML
##      layer, CSS (<style>, {% style %}, {% stylesheet %}), JavaScript
##      (<script>, {% javascript %}) and {% doc %} comment tags.

from __future__ import annotations

import bisect
import re
from typing import Any

import qt
import lexers
from lexers.baselexer import BaseLexer

# Style indexes (order matches Liquid.styles)
DEFAULT = 0
HTMLCOMMENT = 1
TAG = 2
ATTRIBUTE = 3
DOUBLEQUOTEDSTRING = 4
SINGLEQUOTEDSTRING = 5
DELIMITER = 6
KEYWORD = 7
FILTER = 8
BUILTINVARIABLE = 9
NUMBER = 10
OPERATOR = 11
COMMENT = 12
IDENTIFIER = 13
CLASSSELECTOR = 14
IDSELECTOR = 15
PSEUDOCLASS = 16
CSS1PROPERTY = 17
VALUE = 18
IMPORTANT = 19
ATRULE = 20
DOCTAG = 21
DOCTYPE = 22
DOCPARAM = 23
REGEX = 24
TEMPLATESTRING = 25
FUNCTION = 26

# Tag names and expression keywords/literals
KEYWORDS: frozenset[bytes] = frozenset(
    (
        b"if elsif else endif unless endunless case when endcase for endfor "
        b"break continue assign capture endcapture increment decrement render "
        b"include section sections layout form endform paginate endpaginate "
        b"style endstyle comment endcomment raw endraw liquid echo tablerow "
        b"endtablerow cycle javascript endjavascript stylesheet endstylesheet "
        b"schema endschema doc enddoc content_for in and or contains with as by "
        b"true false nil null empty blank limit offset reversed cols"
    ).split()
)

# Shopify global objects. Some names are also tag names (section, form,
# paginate, comment): in a tag's name position they are keywords, elsewhere
# objects.
OBJECTS: frozenset[bytes] = frozenset(
    (
        b"all_products app article articles blog blogs block blocks canonical_url "
        b"cart checkout closest collection collections comment content_for_header "
        b"content_for_index content_for_layout country_option_tags current_page "
        b"customer form forloop handle images linklists localization metaobjects "
        b"page page_description page_image page_title pages paginate "
        b"predictive_search product recommendations request routes scripts "
        b"search section settings shop tablerowloop template theme"
    ).split()
)

# Tags whose body is not Liquid: name -> style of the body
_RAW_TAGS: dict[bytes, int] = {
    b"comment": COMMENT,
    b"raw": DEFAULT,
    b"schema": DEFAULT,
    b"doc": COMMENT,
}

_JS_KEYWORDS: frozenset[bytes] = frozenset(
    (
        b"break case catch class const continue debugger default delete do else "
        b"export extends finally for function if import in instanceof let new of "
        b"return super switch this throw try typeof var void while with yield "
        b"async await static get set true false null undefined NaN Infinity"
    ).split()
)
_JS_BUILTINS: frozenset[bytes] = frozenset(
    (
        b"console document window Math JSON Object Array String Number Boolean "
        b"Promise Date Error Map Set WeakMap RegExp Symbol fetch localStorage "
        b"sessionStorage navigator location history Shopify customElements Event "
        b"CustomEvent HTMLElement URL URLSearchParams FormData Intl globalThis"
    ).split()
)
# Keywords after which a '/' starts a regex literal rather than a division
_JS_REGEX_AFTER: frozenset[bytes] = frozenset(
    b"return typeof instanceof in of new delete void throw case do else yield await".split()
)

# Liquid
_LIQUID_OPEN = re.compile(rb"\{\{-?|\{%-?")
_TAG_CLOSE = re.compile(rb"-?%\}")
_OUTPUT_CLOSE = re.compile(rb"-?\}\}")
_TAG_WORD = re.compile(rb"[A-Za-z_]\w*")
_EXPR_TOKEN = re.compile(
    rb"""
      (?P<space>\s+)
    | (?P<dq>"[^"]*"?)
    | (?P<sq>'[^']*'?)
    | (?P<number>-?\d+(?:\.\d+)?)
    | (?P<ident>[A-Za-z_](?:\w|-(?![%}]))*\??)
    | (?P<op>==|!=|<>|<=|>=|[<>=:,.\[\]()|])
    | (?P<other>.)
    """,
    re.VERBOSE | re.DOTALL,
)

# HTML
_HTML_NEXT = re.compile(rb"\{\{|\{%|<!--|<![A-Za-z]|</?[A-Za-z]")
_TAG_NAME = re.compile(rb"</?[A-Za-z][\w:.-]*")
_ATTR_NAME = re.compile(rb"[^\s=>/\"'{<]+")
_UNQUOTED_VALUE = re.compile(rb"(?:[^\s>\"'=<`{]|\{(?![{%]))+")
_SPACE = re.compile(rb"\s+")
_END_STYLE_TAG = re.compile(rb"</style", re.IGNORECASE)
_END_SCRIPT_TAG = re.compile(rb"</script", re.IGNORECASE)

# {% doc %}
_DOC_PARAM = re.compile(
    rb"(?P<tag>@(?:param|property|prop|arg|argument))(?P<s1>[ \t]+)"
    rb"(?:(?P<type>\{[^}\n]*\})(?P<s2>[ \t]*))?"
    rb"(?P<name>\[[^\]\n]*\]|\w[\w.-]*)?"
)
_DOC_TAG = re.compile(rb"@\w+")

# CSS
_END_STYLE = re.compile(rb"\{%-?\s*endstyle\b")
_END_STYLESHEET = re.compile(rb"\{%-?\s*endstylesheet\b")
_CSS_TOKEN = re.compile(
    rb"""
      (?P<space>\s+)
    | (?P<comment>/\*.*?(?:\*/|\Z))
    | (?P<dq>"(?:[^"\\]|\\.)*"?)
    | (?P<sq>'(?:[^'\\]|\\.)*'?)
    | (?P<atrule>@[-\w]+)
    | (?P<important>!\s*important)
    | (?P<hash>\#[-\w]+)
    | (?P<number>[-+]?(?:\d+\.?\d*|\.\d+)[a-zA-Z%]*)
    | (?P<cls>\.[-\w]+)
    | (?P<pseudo>::?[-\w]+)
    | (?P<attrsel>\[[^\]]*\]?)
    | (?P<ident>-{0,2}[A-Za-z_][-\w]*)
    | (?P<punct>[{}();:,>+~*/=!&|])
    | (?P<other>.)
    """,
    re.VERBOSE | re.DOTALL,
)
# Statement terminators, with strings/comments/Liquid openers matched (and
# skipped) so that a '{' or ';' inside them does not count.
_CSS_STMT_SCAN = re.compile(
    rb"""
      "(?:[^"\\]|\\.)*"?
    | '(?:[^'\\]|\\.)*'?
    | /\*.*?(?:\*/|\Z)
    | \{\{ | \{%
    | [;{}]
    """,
    re.VERBOSE | re.DOTALL,
)

# JavaScript
_END_JAVASCRIPT = re.compile(rb"\{%-?\s*endjavascript\b")
_JS_TOKEN = re.compile(
    rb"""
      (?P<space>\s+)
    | (?P<linecomment>//[^\n]*)
    | (?P<blockcomment>/\*.*?(?:\*/|\Z))
    | (?P<dq>"(?:[^"\\\n]|\\.)*"?)
    | (?P<sq>'(?:[^'\\\n]|\\.)*'?)
    | (?P<tpl>`(?:[^`\\]|\\.)*`?)
    | (?P<number>0[xX][\da-fA-F_]+n?|0[bB][01_]+n?|0[oO][0-7_]+n?
        |(?:\d[\d_]*\.?[\d_]*|\.\d[\d_]*)(?:[eE][+-]?\d+)?n?)
    | (?P<ident>[A-Za-z_$\#][\w$]*)
    | (?P<op>\.\.\.|=>|\?\?=?|\?\.(?!\d)|[=!]==?|<<=?|>>>?=?|&&=?|\|\|=?
        |\+\+|--|\*\*=?|[-+*/%&|^<>]=?|[{}()\[\];:,.?~!=])
    | (?P<other>.)
    """,
    re.VERBOSE | re.DOTALL,
)
_JS_REGEX = re.compile(rb"/(?:[^/\\\n\[]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/[a-z]*")
_JS_CALL = re.compile(rb"\s*\(")


class _Tokenizer:
    """State machine that turns Liquid source bytes into (length, style) runs."""

    def __init__(self, data: bytes) -> None:
        self.data: bytes = data
        self.size: int = len(data)
        self.runs: list[tuple[int, int]] = []

    def emit(self, length: int, style: int) -> None:
        if length <= 0:
            return
        if self.runs and self.runs[-1][1] == style:
            self.runs[-1] = (self.runs[-1][0] + length, style)
        else:
            self.runs.append((length, style))

    def run(self) -> list[tuple[int, int]]:
        i = 0
        while i < self.size:
            match = _HTML_NEXT.search(self.data, i)
            if match is None:
                self.emit(self.size - i, DEFAULT)
                break
            self.emit(match.start() - i, DEFAULT)
            i = match.start()
            token = match.group()
            if token.startswith(b"{"):
                i = self.liquid(i)
            elif token == b"<!--":
                end = self.data.find(b"-->", i + 4)
                end = self.size if end < 0 else end + 3
                self.emit(end - i, HTMLCOMMENT)
                i = end
            elif token.startswith(b"<!"):
                # <!DOCTYPE ...>
                end = self.data.find(b">", i)
                end = self.size if end < 0 else end + 1
                self.emit(end - i, TAG)
                i = end
            else:
                i = self.html_tag(i)
        return self.runs

    # ------------------------------------------------------------------ HTML
    def html_tag(self, i: int) -> int:
        match = _TAG_NAME.match(self.data, i)
        assert match is not None
        self.emit(match.end() - i, TAG)
        tag_name = match.group().lower()
        i = match.end()
        after_equals = False
        while i < self.size:
            char = self.data[i : i + 1]
            if char == b">":
                self.emit(1, TAG)
                if tag_name == b"<style":
                    return self.css(i + 1, _END_STYLE_TAG, True)
                if tag_name == b"<script":
                    return self.js(i + 1, _END_SCRIPT_TAG, True)
                return i + 1
            if self.data.startswith(b"/>", i):
                self.emit(2, TAG)
                return i + 2
            if char.isspace():
                match = _SPACE.match(self.data, i)
                assert match is not None
                self.emit(match.end() - i, DEFAULT)
                i = match.end()
                continue
            if self.data.startswith((b"{{", b"{%"), i):
                i = self.liquid(i)
            elif char in (b'"', b"'"):
                i = self.quoted_attribute(i)
            elif char == b"<":
                # Unterminated tag: let the main loop restart on the new tag
                return i
            elif char == b"=":
                self.emit(1, DEFAULT)
                i += 1
                after_equals = True
                continue
            elif after_equals and (value := _UNQUOTED_VALUE.match(self.data, i)):
                self.emit(value.end() - i, DOUBLEQUOTEDSTRING)
                i = value.end()
            elif char == b"/":
                self.emit(1, DEFAULT)
                i += 1
            else:
                match = _ATTR_NAME.match(self.data, i)
                length = match.end() - i if match else 1
                self.emit(length, ATTRIBUTE)
                i += length
            after_equals = False
        return i

    def quoted_attribute(self, i: int) -> int:
        quote = self.data[i : i + 1]
        style = DOUBLEQUOTEDSTRING if quote == b'"' else SINGLEQUOTEDSTRING
        self.emit(1, style)
        i += 1
        start = i
        while i < self.size:
            if self.data.startswith((b"{{", b"{%"), i):
                self.emit(i - start, style)
                i = self.liquid(i)
                start = i
            elif self.data[i : i + 1] == quote:
                self.emit(i - start + 1, style)
                return i + 1
            else:
                i += 1
        self.emit(i - start, style)
        return i

    # ---------------------------------------------------------------- Liquid
    def liquid(self, i: int) -> int:
        """Style one '{{ ... }}' or '{% ... %}' construct starting at i."""
        match = _LIQUID_OPEN.match(self.data, i)
        assert match is not None
        self.emit(match.end() - i, DELIMITER)
        i = match.end()
        if match.group().startswith(b"{{"):
            return self.expression(i, _OUTPUT_CLOSE, False)
        match = _SPACE.match(self.data, i)
        if match:
            self.emit(match.end() - i, DEFAULT)
            i = match.end()
        if self.data[i : i + 1] == b"#":
            # Inline comment: {% # ... %}
            close = _TAG_CLOSE.search(self.data, i)
            end = close.start() if close else self.size
            self.emit(end - i, COMMENT)
            if close is None:
                return end
            self.emit(close.end() - end, DELIMITER)
            return close.end()
        name_match = _TAG_WORD.match(self.data, i)
        name = name_match.group() if name_match else b""
        i = self.expression(i, _TAG_CLOSE, True, name == b"liquid")
        if name == b"stylesheet":
            i = self.css(i, _END_STYLESHEET, False)
        elif name == b"style":
            i = self.css(i, _END_STYLE, True)
        elif name == b"javascript":
            i = self.js(i, _END_JAVASCRIPT, False)
        elif name in _RAW_TAGS:
            i = self.raw_body(i, name)
        return i

    def expression(
        self,
        i: int,
        closer: re.Pattern[bytes],
        is_tag: bool,
        liquid_tag: bool = False,
    ) -> int:
        """Style tokens up to and including the closing delimiter."""
        after_pipe = False
        after_dot = False
        # The first word of a tag (and of every line of {% liquid %}) is a tag name
        name_position = is_tag
        at_line_start = False
        while i < self.size:
            close = closer.match(self.data, i)
            if close:
                self.emit(close.end() - i, DELIMITER)
                return close.end()
            if at_line_start and self.data[i : i + 1] == b"#":
                # {% liquid %} comment line
                line_end = self.data.find(b"\n", i)
                line_end = self.size if line_end < 0 else line_end
                close = closer.search(self.data, i, line_end)
                end = close.start() if close else line_end
                self.emit(end - i, COMMENT)
                i = end
                at_line_start = False
                continue
            match = _EXPR_TOKEN.match(self.data, i)
            if match is None:
                break
            kind = match.lastgroup
            text = match.group()
            length = match.end() - i
            if kind == "space":
                self.emit(length, DEFAULT)
                if liquid_tag and b"\n" in text:
                    at_line_start = True
                    name_position = True
                i = match.end()
                continue
            at_line_start = False
            style = DEFAULT
            if kind == "dq":
                style = DOUBLEQUOTEDSTRING
            elif kind == "sq":
                style = SINGLEQUOTEDSTRING
            elif kind == "number":
                style = NUMBER
            elif kind == "ident":
                if name_position and text in KEYWORDS:
                    style = KEYWORD
                elif after_pipe:
                    style = FILTER
                elif after_dot:
                    style = IDENTIFIER
                elif text in OBJECTS:
                    style = BUILTINVARIABLE
                elif text in KEYWORDS:
                    style = KEYWORD
                else:
                    style = IDENTIFIER
            elif kind == "op":
                style = OPERATOR
            self.emit(length, style)
            name_position = False
            after_pipe = kind == "op" and text == b"|"
            after_dot = kind == "op" and text == b"."
            i = match.end()
        return i

    def raw_body(self, i: int, name: bytes) -> int:
        """Style the body of comment/raw/schema/doc up to its end tag."""
        pattern = re.compile(rb"\{%-?\s*(end)?" + name + rb"\b[^%]*?-?%\}")
        depth = 1
        pos = i
        end = self.size
        while True:
            match = pattern.search(self.data, pos)
            if match is None:
                break
            if match.group(1):
                depth -= 1
                if depth == 0 or name != b"comment":
                    end = match.start()
                    break
            elif name == b"comment":
                # Liquid comments nest
                depth += 1
            pos = match.end()
        if name == b"doc":
            self.doc(i, end)
        else:
            self.emit(end - i, _RAW_TAGS[name])
        return end

    def doc(self, i: int, end: int) -> None:
        """Style a {% doc %} body: comment text with @param {type} [name] tags."""
        while i < end:
            line_end = self.data.find(b"\n", i, end)
            line_end = end if line_end < 0 else line_end + 1
            line = self.data[i:line_end]
            lead = len(line) - len(line.lstrip())
            tag_pos = i + lead
            match = _DOC_PARAM.match(self.data, tag_pos, line_end)
            if match:
                self.emit(lead, COMMENT)
                self.emit(len(match.group("tag")), DOCTAG)
                self.emit(len(match.group("s1")), COMMENT)
                if match.group("type"):
                    self.emit(len(match.group("type")), DOCTYPE)
                    self.emit(len(match.group("s2")), COMMENT)
                if match.group("name"):
                    self.emit(len(match.group("name")), DOCPARAM)
                self.emit(line_end - match.end(), COMMENT)
            else:
                match = _DOC_TAG.match(self.data, tag_pos, line_end)
                if match:
                    self.emit(lead, COMMENT)
                    self.emit(len(match.group()), DOCTAG)
                    self.emit(line_end - match.end(), COMMENT)
                else:
                    self.emit(line_end - i, COMMENT)
            i = line_end

    # ------------------------------------------------------------------- CSS
    def css_statement_is_rule(self, i: int, end: int) -> bool:
        """True when the statement at i reaches '{' before ';' or '}' (a rule)."""
        for match in _CSS_STMT_SCAN.finditer(self.data, i, end):
            token = match.group()
            if token in (b";", b"}"):
                return False
            if token == b"{":
                return True
        return False

    def css(self, i: int, end_pattern: re.Pattern[bytes], allow_liquid: bool) -> int:
        """Style CSS from i up to (not including) the end_pattern match."""
        end_match = end_pattern.search(self.data, i)
        end = end_match.start() if end_match else self.size
        # Outside any block every statement is a rule; inside a block a
        # statement is a declaration unless it reaches '{' first (a nested
        # rule, '@media' block, keyframe selector, ...).
        depth = 0
        prelude_at: bytes | None = None
        value_mode = False
        stmt_start = True
        nested_rule = False
        while i < end:
            if allow_liquid and self.data.startswith((b"{{", b"{%"), i):
                i = self.liquid(i)
                continue
            match = _CSS_TOKEN.match(self.data, i, end)
            if match is None:
                break
            kind = match.lastgroup
            text = match.group()
            length = match.end() - i
            if stmt_start and kind not in ("space", "comment"):
                stmt_start = False
                nested_rule = depth > 0 and self.css_statement_is_rule(i, end)
            in_decl = depth > 0 and not nested_rule
            style = DEFAULT
            if kind == "comment":
                style = COMMENT
            elif kind == "dq":
                style = DOUBLEQUOTEDSTRING
            elif kind == "sq":
                style = SINGLEQUOTEDSTRING
            elif kind == "atrule":
                style = ATRULE
                prelude_at = text[1:].lower()
            elif kind == "important":
                style = IMPORTANT
            elif kind == "hash":
                style = NUMBER if in_decl else IDSELECTOR
            elif kind == "number":
                style = NUMBER
            elif kind == "cls":
                style = OPERATOR if in_decl else CLASSSELECTOR
            elif kind == "pseudo":
                if prelude_at is not None or in_decl:
                    # '(min-width:600px)' / 'color:red': only the colon is syntax
                    length = 1
                    style = OPERATOR
                    if prelude_at is None:
                        value_mode = True
                else:
                    style = PSEUDOCLASS
            elif kind == "attrsel":
                style = DEFAULT if in_decl else ATTRIBUTE
            elif kind == "ident":
                if prelude_at is not None:
                    style = VALUE
                elif in_decl:
                    style = VALUE if value_mode else CSS1PROPERTY
                else:
                    style = TAG
            elif kind == "punct":
                style = OPERATOR
                if text in (b"{", b"}", b";"):
                    if text == b"{":
                        depth += 1
                    elif text == b"}":
                        depth = max(0, depth - 1)
                    prelude_at = None
                    value_mode = False
                    nested_rule = False
                    stmt_start = True
                elif text == b":" and in_decl and prelude_at is None:
                    value_mode = True
            self.emit(length, style)
            i += length
        return i

    # ------------------------------------------------------------ JavaScript
    def js(self, i: int, end_pattern: re.Pattern[bytes], allow_liquid: bool) -> int:
        """Style JavaScript from i up to (not including) the end_pattern match."""
        end_match = end_pattern.search(self.data, i)
        end = end_match.start() if end_match else self.size
        regex_allowed = True
        after_dot = False
        after_function_kw = False
        while i < end:
            if allow_liquid and self.data.startswith((b"{{", b"{%"), i):
                is_output = self.data.startswith(b"{{", i)
                i = self.liquid(i)
                if is_output:
                    # '{{ x }}' is a value: a following '/' divides
                    regex_allowed = False
                    after_dot = False
                    after_function_kw = False
                continue
            if (
                regex_allowed
                and self.data[i : i + 1] == b"/"
                and self.data[i + 1 : i + 2] not in (b"/", b"*")
            ):
                rx = _JS_REGEX.match(self.data, i, end)
                if rx:
                    self.emit(rx.end() - i, REGEX)
                    i = rx.end()
                    regex_allowed = False
                    after_dot = False
                    after_function_kw = False
                    continue
            match = _JS_TOKEN.match(self.data, i, end)
            if match is None:
                break
            kind = match.lastgroup
            text = match.group()
            length = match.end() - i
            if kind == "space":
                self.emit(length, DEFAULT)
                i = match.end()
                continue
            if kind in ("linecomment", "blockcomment"):
                self.emit(length, COMMENT)
                i = match.end()
                continue
            style = DEFAULT
            if kind == "dq":
                style = DOUBLEQUOTEDSTRING
            elif kind == "sq":
                style = SINGLEQUOTEDSTRING
            elif kind == "tpl":
                style = TEMPLATESTRING
            elif kind == "number":
                style = NUMBER
            elif kind == "ident":
                called = _JS_CALL.match(self.data, match.end(), end) is not None
                if after_dot:
                    style = FUNCTION if called else IDENTIFIER
                elif after_function_kw:
                    style = FUNCTION
                elif text in _JS_KEYWORDS:
                    style = KEYWORD
                elif text in _JS_BUILTINS:
                    style = BUILTINVARIABLE
                elif called:
                    style = FUNCTION
                else:
                    style = IDENTIFIER
            elif kind == "op":
                style = OPERATOR
            self.emit(length, style)
            if kind == "ident":
                regex_allowed = not after_dot and text in _JS_REGEX_AFTER
                after_function_kw = not after_dot and text in (b"function", b"class")
            elif kind == "op":
                regex_allowed = text not in (b")", b"]", b"++", b"--")
                after_function_kw = False
            else:
                regex_allowed = kind == "other"
                after_function_kw = False
            after_dot = kind == "op" and text in (b".", b"?.")
            i = match.end()
        return i


def tokenize(data: bytes) -> list[tuple[int, int]]:
    """Return (byte length, style index) runs covering all of 'data'."""
    return _Tokenizer(data).run()


def run_starts(runs: list[tuple[int, int]]) -> list[int]:
    """Byte offset at which each run starts."""
    starts: list[int] = []
    position = 0
    for length, _style in runs:
        starts.append(position)
        position += length
    return starts


def slice_runs(
    runs: list[tuple[int, int]], starts: list[int], start: int, end: int
) -> list[tuple[int, int]]:
    """The (length, style) runs clipped to the byte range [start, end)."""
    result: list[tuple[int, int]] = []
    index = max(0, bisect.bisect_right(starts, start) - 1)
    while index < len(runs) and starts[index] < end:
        length, style = runs[index]
        low = max(starts[index], start)
        high = min(starts[index] + length, end)
        if high > low:
            result.append((high - low, style))
        index += 1
    return result


class Liquid(BaseLexer):
    """Lexer for Shopify Liquid templates"""

    name: str = "Liquid"

    styles: dict[str, int] = {
        "default": DEFAULT,
        "htmlcomment": HTMLCOMMENT,
        "tag": TAG,
        "attribute": ATTRIBUTE,
        "doublequotedstring": DOUBLEQUOTEDSTRING,
        "singlequotedstring": SINGLEQUOTEDSTRING,
        # "delimiter" has the default text colour in every bundled theme, so the
        # Liquid markers use the (distinct) "preprocessor" theme font.
        "preprocessor": DELIMITER,
        "keyword": KEYWORD,
        "filter": FILTER,
        "builtinvariable": BUILTINVARIABLE,
        "number": NUMBER,
        "operator": OPERATOR,
        "comment": COMMENT,
        "identifier": IDENTIFIER,
        # CSS (inside <style>, {% style %} and {% stylesheet %})
        "classselector": CLASSSELECTOR,
        "idselector": IDSELECTOR,
        "pseudoclass": PSEUDOCLASS,
        "css1property": CSS1PROPERTY,
        "value": VALUE,
        "important": IMPORTANT,
        "atrule": ATRULE,
        # {% doc %} comments
        "commentdockeyword": DOCTAG,
        "type": DOCTYPE,
        "parameter": DOCPARAM,
        # JavaScript (inside <script>, {% javascript %})
        "regex": REGEX,
        "backquotestring": TEMPLATESTRING,
        "function": FUNCTION,
    }

    def __init__(self, parent: Any = None) -> None:
        # Tokenization of the last styled document (see styleText)
        self._cached_data: bytes | None = None
        self._cached_runs: list[tuple[int, int]] = []
        self._cached_starts: list[int] = []
        super().__init__(parent)

    def language(self) -> str:
        return "Liquid"

    def description(self, style: int) -> str:
        for name, index in self.styles.items():
            if index == style:
                return name
        return ""

    def set_theme(self, theme: dict[str, Any]) -> None:
        fonts = theme["fonts"]
        for style in self.styles:
            options = fonts.get(style, fonts["default"])
            self.setPaper(qt.QColor(options["background"]), self.styles[style])
            lexers.set_font(self, style, options)

    def styleText(self, start: int, end: int) -> None:
        editor = self.editor()
        if editor is None:
            return
        # Scintilla positions are byte offsets. The whole document is
        # tokenized so that multi-line constructs (comment/raw/doc/CSS/JS)
        # keep their state even when only a later range is restyled; the
        # result is reused while the text is unchanged (scrolling).
        data = editor.text().encode("utf-8")
        if data != self._cached_data:
            self._cached_runs = tokenize(data)
            self._cached_starts = run_starts(self._cached_runs)
            self._cached_data = data
        self.startStyling(start)
        for length, style in slice_runs(
            self._cached_runs, self._cached_starts, start, end
        ):
            self.setStyling(length, style)
