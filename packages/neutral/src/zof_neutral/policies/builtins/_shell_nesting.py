"""Find every command a shell command line would run, including nested ones."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field

from zof_neutral.policies.builtins._shell import (
    HEREDOC_DELIMITER,
    SHELL_INTERPRETERS,
    is_unresolved_invocation,
    real_invocation_tokens,
    skip_wrapper_options,
    unwrap_shell_command,
)
from zof_neutral.policies.schema import PolicyResponse

# Past any of these the text counts as unreadable, so it is asked about rather than allowed.
MAX_COMMAND_CHARS = 100_000
# Characters read in total, as text nested in strings is read again.
_MAX_CHARS_READ = 2 * MAX_COMMAND_CHARS
# Characters of nested commands judged, as judging is slower than reading.
_MAX_CHARS_JUDGED = 20_000
MAX_COMMANDS = 256
MAX_NESTING = 8

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ARRAY_START = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\[[^\]]*\])?\+?=")
_APPEND = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+=")
_FILE_DESCRIPTOR = re.compile(r"\d+|\{[A-Za-z_][A-Za-z0-9_]*\}")
_BRACES = re.compile(r"\{[^{}]*\}")
_REDIRECT = re.compile(r"&>>|&>|<<<|<<-?|<>|<&|>>|>&|>\||<|>")
_ANSI_ESCAPE = re.compile(
    r"\\(?:x([0-9a-fA-F]{1,2})|u([0-9a-fA-F]{1,4})|U([0-9a-fA-F]{1,8})|([0-7]{1,3})|(.))",
    re.DOTALL,
)
_ANSI_LETTERS = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "e": "\x1b", "f": "\f"}
# Words that start or end a compound command; the word after one starts a command.
_KEYWORDS = frozenset(
    {"if", "then", "elif", "else", "fi", "while", "until", "do", "done", "{", "}", "!"}
)
# Not "\r", which shells read as text.
_BLANK = " \t"
_END = frozenset(";&|\n()<>" + _BLANK)
_XARGS_VALUE_FLAGS = frozenset(
    {
        "-a",
        "-d",
        "-E",
        "-I",
        "-L",
        "-n",
        "-P",
        "-s",
        "--arg-file",
        "--delimiter",
        "--max-lines",
        "--max-args",
        "--max-procs",
        "--max-chars",
        "--process-slot-var",
    }
)
# What ``find -exec`` and ``xargs -I`` commonly replace with their input.
_PLACEHOLDERS = frozenset({"{}", "%"})
# Zsh ones besides "builtin", as "repeat" is.
_PLAIN_WRAPPERS = frozenset({"builtin", "noglob", "nocorrect"})
# Files that hold what another command writes.
_PIPED_FILES = ("<(", "/dev/stdin", "/dev/fd/", "/proc/self/fd/")
_FIND_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})


@dataclass(frozen=True)
class NestedCommand:
    """
    One command a command line would run, without the wrappers in front of it.

    :param text: Its words as written, e.g. ``'rm -rf "$HOME"'``.
    :param argv: Its words without quotes, e.g. ``["rm", "-rf", "$HOME"]``.
    """

    text: str
    argv: list[str]


@dataclass
class NestedCommands:
    """
    Every command found in a command line.

    :param commands: The commands, in the order they were read.
    :param complete: ``False`` when part of the text could not be read.
    """

    commands: list[NestedCommand] = field(default_factory=list)
    complete: bool = True


class _Unreadable(Exception):
    """The text can't be read any further."""


def nested_commands(command: str) -> NestedCommands:
    """
    List each command in *command*, however it is grouped, substituted or wrapped.

    Quoted text, comments and here-document bodies are not commands. Text only known when the
    shell runs, such as a variable's value, is not looked into.

    :param command: A shell command line, e.g. ``"if true; then (rm x); fi"``.
    :returns: The commands found, e.g. ``true`` and ``rm x``.
    """
    found = NestedCommands()
    # Each lookahead pays for what it reads, so hostile text can't make this quadratic.
    budget = [_MAX_CHARS_READ]
    try:
        _Reader(command, found, budget, 0).read_all()
    except _Unreadable:
        found.complete = False
    if "\r\n" in command:
        # A shell keeps the carriage returns, but what sends the command may drop them.
        unix = NestedCommands(found.commands)
        with suppress(_Unreadable):
            _Reader(command.replace("\r\n", "\n"), unix, budget, 0).read_all()
    return found


def strictest_verdict(
    command: str,
    judge: Callable[[str], PolicyResponse | None],
    unreadable: PolicyResponse,
) -> PolicyResponse | None:
    """
    Judge a command line and every command nested in it; the strictest verdict wins.

    The whole line is always judged as it was sent, so reading what is nested in it can
    only make the verdict stricter.

    :param command: The whole command line.
    :param judge: Judges one text.
    :param unreadable: The answer in place of an allow when part of the text can't be read.
    :returns: The strictest verdict; the whole line's own on a tie.
    """
    worst = judge(command)
    if worst is not None and worst["result"] == "DENY":
        return worst
    found = nested_commands(command)
    complete = found.complete
    remaining = _MAX_CHARS_JUDGED
    for text in dict.fromkeys(nested.text for nested in found.commands):
        if text == command:
            continue
        if len(text) > remaining:
            complete = False
            continue
        remaining -= len(text)
        worst = stricter(worst, judge(text))
    return worst if complete else stricter(worst, unreadable)


def stricter(
    current: PolicyResponse | None, candidate: PolicyResponse | None
) -> PolicyResponse | None:
    """Return the stricter verdict (DENY, ASK, then ALLOW or none); *current* on a tie."""
    rank = {"DENY": 2, "ASK": 1}
    current_rank = rank.get(current["result"], 0) if current else 0
    candidate_rank = rank.get(candidate["result"], 0) if candidate else 0
    return candidate if candidate_rank > current_rank else current


@dataclass
class _Word:
    source: str
    value: str
    # The source with quoted parts blanked, to tell syntax from text.
    bare: str


@dataclass
class _Simple:
    """A simple command being read, with any script it feeds to its own input."""

    words: list[_Word] = field(default_factory=list)
    scripts: list[str] = field(default_factory=list)
    redirected: bool = False


@dataclass
class _Heredoc:
    delimiter: str
    strip_tabs: bool
    literal: bool
    certain: bool
    owner: _Simple


class _Reader:
    """Reads one script; nested scripts share its result, budget and depth limit."""

    def __init__(
        self,
        text: str,
        found: NestedCommands,
        budget: list[int],
        depth: int,
        *,
        hash_is_text: bool = False,
    ) -> None:
        self.text = text
        self.found = found
        self.budget = budget
        self.depth = depth
        self.heredocs: list[_Heredoc] = []
        # Commands wait for their here-documents, which follow on later lines.
        self.pending: list[_Simple] = []
        # Unclosed "[": inside one, a shell may read "#" as text instead of a comment.
        self.brackets = 0
        self.hash_is_text = hash_is_text

    def _comment(self, i: int, *, certain: bool = True) -> int:
        """Skip a comment, but still read its text when it may not be one."""
        end = self._line_end(i)
        if self.brackets or not certain:
            self._nested(self.text[i + 1 : end], hash_is_text=True)
        return end

    def read_all(self) -> None:
        depth = self.depth
        self._charge(len(self.text))
        if len(self.text) > MAX_COMMAND_CHARS or self.depth > MAX_NESTING:
            raise _Unreadable
        try:
            self._commands(0, closes=False)
            if self.heredocs:
                raise _Unreadable
        finally:
            # What was read before an unreadable part still counts.
            self.depth = depth
            self._resolve_all()

    def _charge(self, amount: int) -> None:
        self.budget[0] -= amount
        if self.budget[0] < 0:
            raise _Unreadable

    def _nested(self, script: str, *, hash_is_text: bool = False) -> None:
        """Read a script held in a string, keeping what surrounds it if it is unreadable."""
        try:
            _Reader(
                script, self.found, self.budget, self.depth + 1, hash_is_text=hash_is_text
            ).read_all()
        except _Unreadable:
            self.found.complete = False

    def _at(self, i: int) -> str:
        return self.text[i : i + 1]

    # ── Commands ──────────────────────────────────────────────────────

    def _commands(self, i: int, *, closes: bool) -> int:
        """
        Read commands from *i* to the end, or past the ``)`` that ends a substitution.

        :param i: Where to start.
        :param closes: Whether an unmatched ``)`` ends the text to read.
        :returns: The index after the last character read.
        """
        text = self.text
        # Open "(" groups, and "case" statements whose next text is a body.
        groups: list[str] = []
        while i < len(text):
            char = text[i]
            if char == "\n":
                i = self._heredoc_bodies(i + 1)
            elif char in _BLANK:
                i += 1
            elif text.startswith("\\\n", i):
                i += 2
            elif char == "#" and not self.hash_is_text:
                i = self._comment(i)
            elif text.startswith(";;", i) or text.startswith(";&", i):
                if not groups or groups[-1] != "case":
                    raise _Unreadable
                i += 3 if text.startswith(";;&", i) else 2
                i = self._case_pattern(i, groups)
            elif char in ";|" or (char == "&" and self._at(i + 1) != ">"):
                i += 1
            elif char == "(":
                end = self._arithmetic(i) if self._at(i + 1) == "(" else None
                if end is None:
                    groups.append("(")
                    i += 1
                else:
                    # Some shells read "((" as two groups instead.
                    self._nested_quietly(text[i + 2 : end - 2])
                    i = end
            elif char == ")":
                if not groups and closes:
                    return i + 1
                if not groups or groups.pop() != "(":
                    raise _Unreadable
                i += 1
            else:
                i = self._command(i, groups)
        if groups or closes:
            raise _Unreadable
        return i

    def _nested_quietly(self, script: str) -> None:
        complete = self.found.complete
        self._nested(script)
        self.found.complete = complete

    def _command(self, i: int, groups: list[str]) -> int:
        """Read one keyword, or one command up to the operator that ends it."""
        text = self.text
        simple = _Simple()
        self.pending.append(simple)
        # In some shells "&>" ends a command, and the words after its file are another.
        split: int | None = None
        while i < len(text):
            char = text[i]
            if char in _BLANK:
                i += 1
                continue
            if text.startswith("\\\n", i):
                i += 2
                continue
            if char == "#" and not self.hash_is_text:
                i = self._comment(i)
                break
            if text.startswith("!(", i) and not simple.words and not simple.redirected:
                # Unless extended globs are on, this negates a group.
                self.pending.pop()
                return i + 1
            if text.startswith(("<(", ">("), i):
                pass
            elif (redirect := _REDIRECT.match(text, i)) is not None:
                simple.redirected = True
                if split is None and redirect[0].startswith("&>"):
                    split = len(simple.words)
                i = self._redirect(redirect, simple)
                continue
            elif char == "(":
                if len(simple.words) == 1:
                    end = self._skip_blanks(i + 1)
                    if self._at(end) == ")":
                        simple.words.clear()
                        return end + 1
                raise _Unreadable
            elif char in _END:
                break
            word, end = self._word(i)
            if _FILE_DESCRIPTOR.fullmatch(word.bare) and self._at(end) in tuple("<>"):
                i = end
                continue
            if not simple.words and not simple.redirected and word.source == word.bare:
                self.pending.pop()
                after = self._keyword(word.source, end, groups)
                if after is not None:
                    return after
                self.pending.append(simple)
            simple.words.append(word)
            i = end
        if split is not None:
            self.pending.append(_Simple(simple.words[split:]))
        return i

    def _keyword(self, word: str, end: int, groups: list[str]) -> int | None:
        """Read past a word that is shell grammar, or return ``None`` for any other word."""
        if word in _KEYWORDS:
            return end
        if word == "esac" and groups and groups[-1] == "case":
            groups.pop()
            return end
        if word == "[[":
            return self._test(end)
        if word in ("for", "select"):
            return self._loop_header(end)
        if word == "case":
            _, i = self._word(self._skip_space(end))
            i = self._skip_space(i)
            keyword, i = self._word(i)
            if keyword.source != "in":
                raise _Unreadable
            groups.append("case")
            return self._case_pattern(i, groups)
        if word == "function":
            _, i = self._word(self._skip_blanks(end))
            i = self._skip_blanks(i)
            if self._at(i) == "(":
                i = self._skip_blanks(i + 1)
                if self._at(i) != ")":
                    raise _Unreadable
                i += 1
            return i
        if word == "time":
            # Bash can time a whole group; the ``time`` program and its options can't.
            i = self._skip_blanks(end)
            options = re.compile(r"-p(?=[ \t])").match(self.text, i)
            i = self._skip_blanks(options.end()) if options is not None else i
            return end if self._at(i) == "-" else i
        if word == "coproc":
            i = self._skip_blanks(end)
            name = _NAME.match(self.text, i)
            if name is not None:
                after = self._skip_blanks(name.end())
                if after > name.end() and self._at(after) in ("{", "("):
                    return after
            return end
        return None

    def _loop_header(self, i: int) -> int:
        """Read ``NAME in WORDS`` or ``((...))``, up to the separator or ``do``."""
        i = self._skip_blanks(i)
        if self.text.startswith("((", i):
            end = self._arithmetic(i)
            if end is None:
                raise _Unreadable
            return end
        _, i = self._word(i)
        first = True
        while True:
            i = self._skip_blanks(i)
            if self._at(i) in ("", ";", "\n"):
                return i
            if self._at(i) == "#" and not self.hash_is_text:
                return self._comment(i)
            word, end = self._word(i)
            if first and word.source == "do":
                return i
            first = False
            i = end

    def _case_pattern(self, i: int, groups: list[str]) -> int:
        """Read a ``case`` pattern through its ``)``, or the ``esac`` that ends it."""
        i = self._skip_space(i)
        if self._at(i) == "(":
            i = self._skip_blanks(i + 1)
        else:
            closing = re.compile(r"esac(?![\w-])").match(self.text, i)
            if closing is not None:
                groups.pop()
                return closing.end()
        while True:
            i = self._skip_blanks(i)
            if self._at(i) == ")":
                return i + 1
            if self._at(i) == "|":
                i += 1
                continue
            _, i = self._word(i)

    def _test(self, i: int) -> int:
        """Read ``[[ ... ]]``, whose operators don't separate commands."""
        start = i
        while i < len(self.text):
            i = self._skip_space(i)
            if self._at(i) in tuple("()<>&|;") and not self.text.startswith(("<(", ">("), i):
                i += 1
                continue
            word, i = self._word(i)
            if word.source == "]]":
                # Shells without "[[" run what follows "&&" or ";" in it.
                self._nested_quietly(self.text[start : i - 2])
                return i
        raise _Unreadable

    def _redirect(self, match: re.Match[str], simple: _Simple) -> int:
        operator = match[0]
        if operator in ("<<", "<<-"):
            heredoc = HEREDOC_DELIMITER.match(self.text, match.start())
            if heredoc is None and self.brackets:
                self.found.complete = False
                return match.end()
            if heredoc is None or self._at(heredoc.end()) not in _END | {""}:
                raise _Unreadable
            delimiter = heredoc["delimiter"]
            literal = delimiter[0] in "'\""
            self.heredocs.append(
                _Heredoc(
                    delimiter=delimiter[1:-1] if literal else delimiter,
                    strip_tabs=bool(heredoc["tabs"]),
                    literal=literal,
                    # "<<" shifts bits inside "[", so the lines below may be commands.
                    certain=not self.brackets,
                    owner=simple,
                )
            )
            return heredoc.end()
        i = self._skip_blanks(match.end())
        if self._at(i) in _END and not self.text.startswith(("<(", ">("), i):
            raise _Unreadable
        word, i = self._word(i)
        if operator == "<<<":
            simple.scripts.append(word.value)
        return i

    def _heredoc_bodies(self, i: int) -> int:
        """Read the bodies that start at the line at *i*, which are data, not commands."""
        heredocs, self.heredocs = self.heredocs, []
        for heredoc in heredocs:
            body: list[str] = []
            while True:
                if i >= len(self.text):
                    raise _Unreadable
                end = self._line_end(i)
                line = self.text[i:end]
                i = end + 1
                if (line.lstrip("\t") if heredoc.strip_tabs else line) == heredoc.delimiter:
                    break
                body.append(line)
            script = "\n".join(body)
            heredoc.owner.scripts.append(script)
            if not heredoc.certain:
                self._nested(script)
            elif not heredoc.literal:
                self._expansions(script)
        return min(i, len(self.text))

    # ── Words ─────────────────────────────────────────────────────────

    def _word(self, i: int, *, glob: bool = False) -> tuple[_Word, int]:
        """Read one word at *i*, and the commands substituted inside it."""
        text = self.text
        if self._at(i) == "#" and not (self.hash_is_text or glob):
            raise _Unreadable
        start = i
        source: list[str] = []
        value: list[str] = []
        bare: list[str] = []

        def add(raw: str, plain: str, *, quoted: bool) -> None:
            source.append(raw)
            value.append(plain)
            bare.append("\x00" if quoted else raw)

        while i < len(text):
            char = text[i]
            if text.startswith("\\\n", i):
                i += 2
            elif char == "\\":
                if i + 1 >= len(text):
                    raise _Unreadable
                add(text[i : i + 2], text[i + 1], quoted=True)
                i += 2
            elif char == "'":
                end = text.find("'", i + 1)
                if end < 0:
                    raise _Unreadable
                add(text[i : end + 1], text[i + 1 : end], quoted=True)
                i = end + 1
            elif text.startswith("$'", i):
                end = self._closing(i + 2, "'")
                if "\\'" in text[i:end]:
                    # Shells without "$'" end the quote at that "'".
                    self.found.complete = False
                add(text[i:end], _ansi_text(text[i + 2 : end - 1]), quoted=True)
                i = end
            elif char == '"' or text.startswith('$"', i):
                opening = i + (2 if char == "$" else 1)
                plain, end = self._double_quoted(opening)
                add(text[i:end], plain, quoted=True)
                i = end
            elif text.startswith(("<(", ">("), i):
                end = self._substitution(i + 2)
                add(text[i:end], text[i:end], quoted=True)
                i = end
            elif (end := self._expansion(i, in_quotes=False)) is not None:
                add(text[i:end], text[i:end], quoted=True)
                i = end
            elif char == "(" and i > start:
                glob = text[i - 1] in "?*+@!"
                if glob or _ARRAY_START.fullmatch(text, start, i):
                    end = self._group(i + 1, glob=glob)
                    add(text[i:end], text[i:end], quoted=True)
                    i = end
                else:
                    break
            elif char in _END:
                break
            else:
                if char == "[":
                    self.brackets += 1
                elif char == "]" and self.brackets:
                    self.brackets -= 1
                add(char, char, quoted=False)
                i += 1
        if i == start:
            raise _Unreadable
        if self.heredocs and "\n" in text[start:i]:
            # Which line the here-document starts on is no longer clear.
            raise _Unreadable
        return _Word("".join(source), "".join(value), "".join(bare)), i

    def _double_quoted(self, i: int) -> tuple[str, int]:
        """Read to the closing quote; return the text without its escapes, and the end."""
        text = self.text
        plain: list[str] = []
        while i < len(text):
            char = text[i]
            if char == '"':
                return "".join(plain), i + 1
            if char == "\\" and i + 1 < len(text):
                escaped = text[i + 1]
                if escaped in '$`"\\':
                    plain.append(escaped)
                elif escaped != "\n":
                    plain.append(char + escaped)
                i += 2
            elif (end := self._expansion(i, in_quotes=True)) is not None:
                plain.append(text[i:end])
                i = end
            else:
                plain.append(char)
                i += 1
        raise _Unreadable

    def _expansion(self, i: int, *, in_quotes: bool) -> int | None:
        """Read a ``$(...)``, backtick or ``${...}`` at *i*; ``None`` when there is none."""
        text = self.text
        if text.startswith("$((", i):
            end = self._arithmetic(i + 1)
            if end is not None:
                return end
        if text.startswith("$(", i):
            return self._substitution(i + 2)
        if text.startswith("${", i):
            return self._braced(i + 2, in_quotes=in_quotes)
        if text[i] == "`":
            end = self._closing(i + 1, "`")
            escapes = r"\\([$`\\\"])" if in_quotes else r"\\([$`\\])"
            self._nested(re.sub(escapes, r"\1", text[i + 1 : end - 1]))
            return end
        return None

    def _substitution(self, i: int) -> int:
        """Read the commands of ``$(`` or ``<(`` in place, so their quotes stay their own."""
        self.depth += 1
        if self.depth > MAX_NESTING:
            raise _Unreadable
        outer, self.heredocs = self.heredocs, []
        brackets = self.brackets
        end = self._commands(i, closes=True)
        self.brackets = brackets
        if self.heredocs:
            raise _Unreadable
        self.heredocs = outer
        self.depth -= 1
        return end

    def _braced(self, i: int, *, in_quotes: bool) -> int:
        """Read ``${...}`` to its closing brace."""
        self.depth += 1
        if self.depth > MAX_NESTING:
            raise _Unreadable
        text = self.text
        start = i
        # Recent shells run the commands in "${ ...; }" and "${| ...; }".
        runs = self._at(i) in tuple(" \t\n|(")
        while i < len(text):
            char = text[i]
            if char == "}":
                self.depth -= 1
                if runs:
                    self._nested(text[start:i].removeprefix("|"))
                    self.found.complete = False
                return i + 1
            if char == "\\":
                i += 2
            elif text.startswith("$'", i) and not in_quotes:
                i = self._closing(i + 2, "'")
            elif char == "'" and in_quotes:
                # Whether this quotes text depends on the shell and the expansion.
                end = text.find("'", i + 1)
                if end < 0 or any(syntax in text[i:end] for syntax in '}"$`\\'):
                    self.found.complete = False
                i += 1
            elif char == "'":
                i = text.find("'", i + 1) + 1
                if i == 0:
                    raise _Unreadable
            elif char == '"':
                _, i = self._double_quoted(i + 1)
            else:
                i = self._expansion(i, in_quotes=in_quotes) or i + 1
        raise _Unreadable

    def _group(self, i: int, *, glob: bool) -> int:
        """Read an array's words or a glob's alternatives to the closing ``)``."""
        self.depth += 1
        if self.depth > MAX_NESTING:
            raise _Unreadable
        text = self.text
        while i < len(text):
            char = text[i]
            if char == ")":
                self.depth -= 1
                return i + 1
            if char == "|":
                i += 1
            elif char in " \t\n" or text.startswith("\\\n", i):
                i = self._skip_space(i, comments=not glob)
            else:
                _, i = self._word(i, glob=glob)
        raise _Unreadable

    def _arithmetic(self, i: int) -> int | None:
        """Read ``((...))`` at *i*; ``None`` when its parentheses are groups instead."""
        text = self.text
        nesting = 0
        for end in range(i + 2, len(text)):
            if text[end] == "(":
                nesting += 1
            elif text[end] == ")":
                if nesting == 0:
                    self._charge(end - i)
                    if self._at(end + 1) != ")":
                        return None
                    self._expansions(text[i + 2 : end])
                    return end + 2
                nesting -= 1
        self._charge(len(text) - i)
        return None

    def _expansions(self, text: str) -> None:
        """Read the substitutions in text whose quotes mean nothing, such as a here-document."""
        self._charge(len(text))
        depth = self.depth + 1
        reader = _Reader(text, self.found, self.budget, depth)
        if reader.depth > MAX_NESTING:
            raise _Unreadable
        i = 0
        try:
            while i < len(text):
                if text[i] == "\\":
                    i += 2
                else:
                    i = reader._expansion(i, in_quotes=True) or i + 1
        finally:
            reader.depth = depth
            reader._resolve_all()

    def _closing(self, i: int, delimiter: str) -> int:
        """Return the index after the next unescaped *delimiter*."""
        while i < len(self.text):
            if self.text[i] == "\\":
                i += 2
            elif self.text[i] == delimiter:
                return i + 1
            else:
                i += 1
        raise _Unreadable

    def _line_end(self, i: int) -> int:
        end = self.text.find("\n", i)
        return len(self.text) if end < 0 else end

    def _skip_blanks(self, i: int) -> int:
        while self._at(i) in tuple(_BLANK) or self.text.startswith("\\\n", i):
            i += 2 if self._at(i) == "\\" else 1
        return i

    def _skip_space(self, i: int, *, comments: bool = True) -> int:
        """Skip blanks, new lines and comments, where no command can start."""
        while True:
            i = self._skip_blanks(i)
            if self._at(i) == "\n":
                if self.heredocs:
                    raise _Unreadable
                i += 1
            elif self._at(i) == "#" and comments and not self.hash_is_text:
                # Shells differ on comments here.
                i = self._comment(i, certain=False)
            else:
                return i

    # ── What a command runs ───────────────────────────────────────────

    def _resolve_all(self) -> None:
        for simple in self.pending:
            self._resolve_nested(simple)

    def _resolve_nested(self, simple: _Simple) -> None:
        self.depth += 1
        try:
            self._charge(len(simple.words))
            if self.depth > MAX_NESTING + 1:
                raise _Unreadable
            self._resolve(simple)
        except _Unreadable:
            self.found.complete = False
        finally:
            self.depth -= 1

    def _after_unknown_options(self, words: Sequence[_Word]) -> None:
        """Read each word that may start the command after a wrapper's unknown options."""
        i = 0
        while i < len(words) and words[i].value.startswith("-"):
            last = words[i].value == "--"
            i += 1
            if last or (i < len(words) and not words[i].value.startswith("-")):
                self._resolve_nested(_Simple(list(words[i:])))
                if last:
                    return
                # The word may be the option's value instead.
                i += 1
        if 1 < i < len(words):
            self._resolve_nested(_Simple(list(words[i:])))

    def _resolve(self, simple: _Simple) -> None:
        """Record a command, and any command it is given to run."""
        words = simple.words
        for index, word in enumerate(words):
            if "]=" in word.bare or "]+=" in word.bare:
                # The words before may belong to an assignment such as "a[x y]=1".
                self._resolve_nested(_Simple(words[index + 1 :]))
                break
        after_env = from_input = False
        while words:
            self._charge(len(words))
            # ``env`` takes any word with "=" as a variable, whatever its name.
            if _APPEND.match(words[0].bare) or (after_env and "=" in words[0].value):
                words = words[1:]
                continue
            values = [word.value for word in words]
            rest = real_invocation_tokens(values)
            skipped = values[: len(values) - len(rest)]
            after_env = after_env or any(word.rsplit("/", 1)[-1] == "env" for word in skipped)
            words = words[len(skipped) :]
            if not words:
                if from_input:
                    self.found.complete = False
                return
            if after_env and "=" in rest[0]:
                continue
            if is_unresolved_invocation(rest):
                self._after_unknown_options(words)
                return
            if any("," in braces or ".." in braces for braces in _BRACES.findall(words[0].bare)):
                self.found.complete = False
            head = rest[0].rsplit("/", 1)[-1]
            self._record(head, words, rest)
            if head in _PLACEHOLDERS:
                self.found.complete = False
            if head in SHELL_INTERPRETERS:
                self._shell(rest, simple.scripts)
                return
            if head in ("source", "."):
                self._script_file(rest[1:2], simple.scripts)
                return
            if head in ("env", "eval"):
                inner = unwrap_shell_command(["eval", *rest[1:]] if head == "eval" else rest)
                if inner is not None:
                    self._nested(inner.removeprefix("-- "))
                return
            if head == "trap" and len(rest) > 2:
                self._nested(rest[2] if rest[1] == "--" else rest[1])
                return
            if head in ("su", "runuser"):
                for script in _su_commands(rest):
                    self._nested(script)
                return
            if head == "find":
                self._find(words)
                return
            if head in _PLAIN_WRAPPERS:
                words = words[1:]
            elif head == "repeat":
                words = words[2:]
            elif head == "xargs":
                words = words[skip_wrapper_options(rest, 1, _XARGS_VALUE_FLAGS) :]
                # With no command left after a wrapper, its input names the command.
                from_input = bool(words)
            else:
                return

    def _shell(self, argv: Sequence[str], scripts: Sequence[str]) -> None:
        """Read what a shell runs: a ``-c`` string, a file or its input."""
        flags = ""
        i = 1
        while i < len(argv) and argv[i][:1] in ("-", "+"):
            option = argv[i]
            i += 1
            if option in ("-", "--"):
                break
            if option.startswith("--"):
                if option in ("--version", "--help"):
                    return
                i += option in ("--rcfile", "--init-file")
                continue
            if option[0] == "-":
                flags += option[1:]
            # Each of these takes the next word.
            i += option.count("o") + option.count("O")
        if "c" in flags:
            if i >= len(argv):
                # What runs it, such as ``xargs``, may add the script.
                self.found.complete = False
            for script in argv[i : i + 1]:
                self._nested(script)
        else:
            self._script_file([] if "s" in flags else argv[i : i + 1], scripts)

    def _script_file(self, file: Sequence[str], scripts: Sequence[str]) -> None:
        """Read a script given on standard input; a file on disk isn't looked into."""
        if file and not file[0].startswith(_PIPED_FILES):
            return
        for script in scripts:
            self._nested(script)
        if not scripts or (file and file[0].startswith("<(")):
            self.found.complete = False

    def _find(self, words: Sequence[_Word]) -> None:
        start: int | None = None
        for index, word in enumerate(words):
            if start is None and word.value in _FIND_EXEC:
                start = index + 1
            elif start is not None and word.value in (";", "+"):
                self._resolve_nested(_Simple(list(words[start:index])))
                start = None
        if start is not None:
            self.found.complete = False

    def _record(self, head: str, words: Sequence[_Word], values: Sequence[str]) -> None:
        if len(self.found.commands) >= MAX_COMMANDS:
            raise _Unreadable
        text = " ".join([head, *(word.source for word in words[1:])])
        self.found.commands.append(NestedCommand(text=text, argv=[head, *values[1:]]))


def _su_commands(argv: Sequence[str]) -> list[str]:
    """Return the scripts ``su`` runs, given as ``-c x``, ``-lc x``, ``-cx`` or ``--command=x``."""
    scripts: list[str] = []
    for index, word in enumerate(argv):
        name, equals, attached = word.partition("=")
        bundle = re.fullmatch(r"-([A-Zabd-fh-rt-vx-z]*)c(.*)", word, re.DOTALL)
        if name == "--command":
            scripts += [attached] if equals else argv[index + 1 : index + 2]
        elif bundle is not None:
            scripts += [bundle[2]] if bundle[2] else argv[index + 1 : index + 2]
    return scripts


def _ansi_text(text: str) -> str:
    """Decode the escapes of ``$'...'``."""

    def decoded(match: re.Match[str]) -> str:
        for group, base in ((1, 16), (2, 16), (3, 16), (4, 8)):
            if match[group]:
                code = int(match[group], base)
                return chr(code) if code < 0x110000 else match[0]
        return _ANSI_LETTERS.get(match[5], match[5])

    return _ANSI_ESCAPE.sub(decoded, text)
