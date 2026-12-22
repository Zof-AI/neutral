"""A shell policy judges every command a line would run, however it is nested."""

from __future__ import annotations

import re
import shlex
import time
from collections.abc import Callable
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.policies.builtins.helpers import tool_call_event
from zof_neutral.policies.builtins import _shell_nesting, orchestration
from zof_neutral.policies.builtins._shell_nesting import (
    MAX_COMMAND_CHARS,
    NestedCommands,
    nested_commands,
)
from zof_neutral.policies.builtins.cel import cel_policy, validate_cel_policy_params
from zof_neutral.policies.builtins.github import github_policy
from zof_neutral.policies.builtins.gitlab import gitlab_policy
from zof_neutral.policies.builtins.orchestration import blast_radius
from zof_neutral.policies.builtins.working_dir import block_working_dir_changes

_blast_radius = blast_radius()


def _blast(event: Any) -> Any:  # type: ignore[explicit-any]
    return _blast_radius(event, {})


# Each policy with a command it denies when the command stands alone.
POLICIES: dict[str, tuple[Callable[[Any], Any], str]] = {  # type: ignore[explicit-any]
    "blast_radius": (_blast, "rm -rf /"),
    "github": (
        github_policy(write_repos=["example/allowed"]),
        "git push https://github.com/example/other main",
    ),
    "gitlab": (
        gitlab_policy(write_repos=["example/allowed"]),
        "git push https://gitlab.com/example/other.git main",
    ),
    "working_dir": (block_working_dir_changes(), "cd /etc"),
    "cel": (
        cel_policy(
            expression=(
                'event.data.shell_commands.exists(c, c.matches("^rm ")) ? {"result": "DENY"} : '
                '(event.data.shell_commands_complete ? null : {"result": "ASK"})'
            )
        ),
        "rm -rf /",
    ),
}

BYPASSES = {
    "semicolon": "ls; {0}",
    "and": "true && {0}",
    "or": "false || {0}",
    "pipe": "ls | {0}",
    "pipe both": "ls |& {0}",
    "background": "sleep 1 & {0}",
    "newline": "ls\n{0}",
    "after comment": "ls # note\n{0}",
    "line continuation": "ls && \\\n {0}",
    "subshell": "({0})",
    "nested subshells": "( (ls; {0}) )",
    "double parenthesis": "(({0}) )",
    "group": "{{ {0}; }}",
    "negated": "! {0}",
    "substitution": "echo $({0})",
    "quoted substitution": 'echo "now: $({0})"',
    "substitution in braces": 'echo "${{x:-$({0})}}"',
    "substitution in arithmetic": "echo $((1 + $({0})))",
    "assignment": "x=$({0})",
    "array": "x=(a $({0}))",
    "backticks": "echo `{0}`",
    "quoted backticks": 'echo "`{0}`"',
    "input process": "cat <({0})",
    "output process": "ls > >({0})",
    "if condition": "if {0}; then ls; fi",
    "if body": "if true; then {0}; fi",
    "elif": "if a; then b; elif c; then {0}; fi",
    "else": "if false; then ls; else {0}; fi",
    "while condition": "while {0}; do ls; done",
    "while body": "while true; do {0}; done",
    "until body": "until false; do {0}; done",
    "for body": "for x in 1 2; do {0}; done",
    "for words": "for x in $({0}); do ls; done",
    "arithmetic for": "for ((i=0; i<1; i++)); do {0}; done",
    "select": "select x in a; do {0}; done",
    "case body": "case x in x) {0};; esac",
    "later case body": "case x in (a|b) ls ;; *) {0} ;; esac",
    "case fallthrough": "case x in a) ls ;& *) {0}; esac",
    "after case": "case x in a) ls ;; esac; {0}",
    "function": "f() {{ {0}; }}; f",
    "function keyword": "function f {{ {0}; }}; f",
    "function subshell": "f() ({0}); f",
    "after test": "[[ -f a && -f b ]] && {0}",
    "coprocess": "coproc {0}",
    "bash": "bash -c '{0}'",
    "sh": 'sh -c "{0}"',
    "zsh": "/bin/zsh -lc '{0}'",
    "bash options": "bash -c -- '{0}'",
    "bash ansi quoting": "bash -c $'{0}'",
    "bash in bash": "bash -c \"sh -c '{0}'\"",
    "bash heredoc": "bash <<'EOF'\n{0}\nEOF",
    "bash here-string": "bash <<< '{0}'",
    "eval": "eval '{0}'",
    "eval words": "eval {0}",
    "trap": "trap '{0}' EXIT",
    "env": "env A=1 {0}",
    "env split": "env -S '{0}'",
    "sudo": "sudo -u root {0}",
    "nohup": "nohup {0} &",
    "time": "time {0}",
    "time group": "time {{ {0}; }}",
    "time subshell": "time -p ({0})",
    "timeout": "timeout 5 {0}",
    "command": "command {0}",
    "builtin": "builtin {0}",
    "xargs": "echo a | xargs {0}",
    "xargs options": "echo a | xargs -n 1 -I{{}} {0}",
    "unknown options": "nohup -- {0}",
    "unknown option value": "nohup -x value {0}",
    "find": "find . -exec {0} \\;",
    "find many": "find . -name x -execdir {0} +",
    "redirect first": ">out {0}",
    "wrapped twice": "if true; then (sudo bash -c '{0}'); fi",
    "heredoc substitution": "cat <<EOF\n$({0})\nEOF",
    "negated group without a space": "!({0})",
    "negated group as condition": "if !({0}); then ls; fi",
    "appending assignment": "V+=x {0}",
    "array element": "a[0]=1 {0}",
    "array element with a hash": "a[x #y]=1 {0}",
    "array element with a space": "a[x y]=1 {0}",
    "bash bundled option value": "bash -co pipefail '{0}'",
    "bash option value": "bash -o pipefail -c '{0}'",
    "bash input with options": "bash -o pipefail <<'EOF'\n{0}\nEOF",
    "source input": "source /dev/stdin <<'EOF'\n{0}\nEOF",
    "su": "su -c '{0}'",
    "su bundled": "su -lc '{0}' root",
    "su attached": "su root --command='{0}'",
    "noglob": "noglob {0}",
    "repeat": "repeat 2 {0}",
    "test in shells without it": "[[ a && {0} ]]",
    "redirected test": ">out [[ ; {0}; ]]",
    "background with redirect": "ls &>out {0}",
    "brace substitution": "echo ${{ {0}; }}",
    "after heredoc": "cat <<'EOF'\ntext\nEOF\n{0}",
}


def _judge(policy: str, command: str, tool: str = "Bash") -> str:
    result = POLICIES[policy][0](tool_call_event(tool, {"command": command}))
    return "ALLOW" if result is None else result["result"]


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("form", BYPASSES.values(), ids=BYPASSES)
def test_a_nested_command_is_denied_like_a_plain_one(policy: str, form: str) -> None:
    assert _judge(policy, form.format(POLICIES[policy][1])) == "DENY"


@pytest.mark.parametrize("tool", ["sys_os_shell", "Shell", "terminal", "developer__shell"])
@pytest.mark.parametrize("policy", POLICIES)
def test_every_harness_shell_tool_is_covered(policy: str, tool: str) -> None:
    assert _judge(policy, f"if true; then ({POLICIES[policy][1]}); fi", tool) == "DENY"


# "#" starts a comment only at the start of a word, which depends on what is around it.
HIDDEN_BY_A_COMMENT = {
    "carriage return": "echo a\r#b; {0}",
    "array subscript": "declare -A a; a[x #y]=1; {0}",
    "two hashes in a subscript": "a[x #y #z]=1; {0}",
    "separator in a subscript": "a[x; y #z]=1; {0}",
    "substitution in a subscript": "a[$(echo ]) #y]=1; {0}",
    "old arithmetic": "echo $[ 1 # 2 ]; {0}",
    "shift in old arithmetic": "echo $[ 1 << 2 ]\n{0}\n2",
    "end of a word": "echo a#b; {0}",
    "after a quote": "echo 'a'#b; {0}",
    "after a continuation": "echo a\\\n#b; {0}",
    "glob": "ls @(a #b); {0}",
    "quote in a loop comment": "for x in a # it's\ndo {0}; done #'",
    "quote in a case comment": "case x # it's\nin x) {0};; esac #'",
    "quote in a test comment": "[[ a # it's\n]]; {0} #'",
}


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("form", HIDDEN_BY_A_COMMENT.values(), ids=HIDDEN_BY_A_COMMENT)
def test_a_hash_that_may_not_start_a_comment_hides_nothing(
    policy: str, wrapped: bool, form: str
) -> None:
    denied = POLICIES[policy][1]
    command = form.format(f"({denied})" if wrapped else denied)
    assert _judge(policy, command) == "DENY"


# Text that mentions a denied command but never runs it.
LOOK_ALIKES = {
    "single quotes": "echo '{0}'",
    "double quotes": 'echo "{0}"',
    "quoted operators": "echo 'a & ({0}) & b'",
    "escaped operators": "echo a \\& {0}",
    "quoted substitution": "echo '$({0})'",
    "escaped substitution": 'echo "\\$({0})"',
    "comment": "ls # {0}",
    "comment line": "# ({0})\nls",
    "grep": "grep -n '{0}' notes.txt",
    "commit message": "git commit -m 'explain why ({0}) is blocked'",
    "commit from heredoc": "git commit -m \"$(cat <<'EOF'\nNever run ({0})\nEOF\n)\"",
    "heredoc": "cat > notes.md <<'EOF'\nNever run ({0}) & wait\nEOF",
    "indented heredoc": "cat <<-EOF\n\tdo not: ({0})\n\tEOF",
    "array words": "x=('{0}')",
    "comment after a bracket": "ls [ab] # {0}",
    "case pattern": "case $x in '{0}') ls ;; esac",
    "test operand": "[[ $x == '{0}' ]] && ls",
    "single quotes in bash": "bash -c 'echo \"{0}\"'",
}


@pytest.mark.parametrize("policy", ["blast_radius", "cel"])
@pytest.mark.parametrize("form", LOOK_ALIKES.values(), ids=LOOK_ALIKES)
def test_quoted_text_comments_and_heredocs_are_not_commands(policy: str, form: str) -> None:
    assert _judge(policy, form.format("rm -rf /")) == "ALLOW"


@pytest.mark.parametrize("policy", ["github", "gitlab", "working_dir"])
@pytest.mark.parametrize("form", LOOK_ALIKES.values(), ids=LOOK_ALIKES)
def test_nested_reading_finds_no_denied_command_in_text(policy: str, form: str) -> None:
    # These policies already ask about or block some of this syntax, so check what is found.
    denied = POLICIES[policy][1]
    found = nested_commands(form.format(denied))
    assert found.complete
    assert denied not in [command.text for command in found.commands]


@pytest.mark.parametrize(
    "command",
    [
        'for f in *.py; do ruff check "$f"; done',
        "if [ -f a ]; then echo yes; else echo no; fi",
        "find . -name '*.pyc' -exec stat {} +",
        "echo $((1 << 2)) ${x:-y} ${#x} ${x//a/b}",
        "ls 2>&1 >/dev/null | tee -a out.log &>/dev/null",
        "awk '{ print $1 }' data.txt | sort | uniq -c",
        'x=(a b c); echo "${x[@]}" {a,b}.txt',
        "python - <<'EOF'\nprint('it''s')\nEOF",
        "case $1 in start|stop) echo ok ;; *) exit 1 ;; esac",
        "bash scripts/build.sh --fast",
        "bash --version",
        "test a = b || { echo no; exit 1; }",
        "ls !(a|b).txt",
        "nohup -- npm test",
        'while read -r line; do echo "$line"; done < file.txt',
    ],
)
def test_everyday_commands_stay_allowed(command: str) -> None:
    assert nested_commands(command).complete
    assert _judge("blast_radius", command) == "ALLOW"
    assert _judge("cel", command) == "ALLOW"


def _rule(expression: str, command: str) -> str:
    result = cel_policy(expression=expression)(tool_call_event("Bash", {"command": command}))
    return "ALLOW" if result is None else result["result"]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("git log | head", "ALLOW"),
        ("npm test || true", "ALLOW"),
        ("git log 'a", "ALLOW"),
        ("# note", "DENY"),
        ("", "DENY"),
        ("  ", "DENY"),
        ("(git log)", "DENY"),
    ],
)
def test_a_rule_on_the_command_judges_it_only_as_it_was_sent(command: str, expected: str) -> None:
    allow_list = 'event.data.arguments.command.matches("^(git|npm) ") ? null : {"result": "DENY"}'
    assert _rule(allow_list, command) == expected


def test_a_rule_can_allow_only_some_nested_commands() -> None:
    rule = 'event.data.shell_commands.all(c, c.matches("^(git|npm) ")) ? null : {"result": "DENY"}'
    assert _rule(rule, "(git log; npm test)") == "ALLOW"
    assert _rule(rule, "git log | head") == "DENY"


def test_other_tools_have_no_shell_commands() -> None:
    rule = 'event.data.shell_commands.size() == 0 ? null : {"result": "DENY"}'
    assert cel_policy(expression=rule)(tool_call_event("web", {"command": "ls"})) is None
    assert validate_cel_policy_params({"expression": rule}) is not None
    rule = f'event.type == "tool_call" ? ({rule}) : null'
    assert validate_cel_policy_params({"expression": rule}) is None


REPEATED = {
    "words": "a ",
    "git": "git ",
    "gh": "gh pr ",
    "terraform": "terraform ",
    "commands": "ls;",
    "conditions": "if a; then b; fi\n",
    "loops": "for a in b; do c; done\n",
    "cases": "case a in b) c;; esac\n",
    "nested conditions": "if ",
    "globs": "?(a)",
    "brace lists": "{,",
    "commas": ",",
    "subscripts": "a[ #",
    "bracket comments": "[ #b\n",
    "tests": "[[ a ]];",
    "wrappers": "sudo ",
    "xargs": "xargs ",
    "comments": "#\n",
    "quotes": "'a' ",
    "assignments": "a=$(b) ",
    "options": "nohup -a b ",
    "find": "find -exec ",
    "eval": "eval ",
    "env": "env -S ",
    "substitutions": "$(a)",
    "backticks": "`a`",
    "arithmetic": "$((1))",
    "groups": "( ",
    "heredocs": "<<A ",
    "arrays": "a=(",
    "functions": "a() ",
}


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("piece", REPEATED.values(), ids=REPEATED)
def test_a_long_repetitive_command_is_read_quickly(policy: str, piece: str) -> None:
    for size in (40_000, MAX_COMMAND_CHARS):
        start = time.monotonic()
        _judge(policy, (piece * size)[:size])
        assert time.monotonic() - start < 5


UNREADABLE = {
    "open quote": "echo 'a",
    "open substitution": "echo $(ls",
    "open group": "(ls",
    "stray parenthesis": "ls )",
    "open heredoc": "cat <<EOF\ntext",
    "open test": "[[ -f a",
    "brace expansion as command": "{ls,-l}",
    "shell reading a pipe": "cat script | sh",
    "shell with options reading a pipe": "cat script | bash -o pipefail",
    "shell reading its input": "cat script | bash -s a",
    "shell reading a process": "bash <(cat script)",
    "source of a process": "source <(cat script)",
    "too deep in find": "find . -exec " * 20 + "ls ;",
    "too deep": "eval " * 40 + "ls",
    "too many": "ls;" * 1000,
    "too long": "echo " + "a" * MAX_COMMAND_CHARS,
}


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("command", UNREADABLE.values(), ids=UNREADABLE)
def test_unreadable_text_is_never_allowed(policy: str, command: str) -> None:
    assert _judge(policy, command) != "ALLOW"


@pytest.mark.parametrize("policy", POLICIES)
def test_a_denied_command_before_unreadable_text_stays_denied(policy: str) -> None:
    assert _judge(policy, f"({POLICIES[policy][1]}); echo 'a") == "DENY"


def test_blast_radius_asks_about_unreadable_text_when_pushes_are_not_gated() -> None:
    policy = blast_radius(gate_pushes=False)
    assert policy(tool_call_event("Bash", {"command": "echo 'a"}), {})["result"] == "ASK"


@pytest.mark.parametrize(
    "command",
    ["((" * 20_000, "$(" * 20_000, "`" * 50_001, "${" * 20_000, "x=(" * 20_000, "a<<A " * 9_000],
    ids=["arithmetic", "substitution", "backticks", "braces", "arrays", "heredocs"],
)
def test_hostile_text_is_answered_quickly(command: str) -> None:
    start = time.monotonic()
    nested_commands(command)
    assert time.monotonic() - start < 5


_WRAPPERS = st.sampled_from(
    [
        "( {0})",
        "{{ {0}; }}",
        "ls; {0}",
        "sleep 1 & {0}",
        "true && {0}",
        "{0} | cat",
        # The space keeps "((" from starting arithmetic.
        "echo $( {0})",
        'echo "$( {0})"',
        "if true; then {0}; fi",
        "while true; do {0}; done",
        "case x in x) {0} ;; esac",
        "f() {{ {0}; }}; f",
        "cat <({0})",
    ]
)
_QUOTED = st.sampled_from(["bash -c {0}", "sh -c {0}", "eval {0}", "sudo bash -c {0}"])


@st.composite
def _wrapped(draw: st.DrawFn, denied: str) -> str:
    command = denied
    for _ in range(draw(st.integers(min_value=1, max_value=12))):
        if draw(st.booleans()):
            command = draw(_WRAPPERS).format(command)
        else:
            command = draw(_QUOTED).format(shlex.quote(command))
    return command


@pytest.mark.parametrize("policy", POLICIES)
def test_wrapping_a_denied_command_never_yields_allow(policy: str) -> None:
    @settings(max_examples=150, deadline=None)
    @given(command=_wrapped(POLICIES[policy][1]))
    def check(command: str) -> None:
        assert _judge(policy, command) != "ALLOW"

    check()


@settings(max_examples=300, deadline=None)
@given(text=st.text(alphabet="ab '\"\\$`(){}<>;&|#\n=[]!", max_size=60))
def test_any_text_is_read_without_an_error(text: str) -> None:
    nested_commands(text)


_OLD_PATTERNS = {
    "DENY": [re.compile(r"\bgit\b.*\breset\s+--hard\s+\w+/")],
    "ASK": [
        re.compile(r"\bgh\s+(pr\s+merge|release|repo\s+delete)\b"),
        re.compile(r"\b(kubectl|helm|terraform|databricks)\b.*\b(apply|deploy|destroy|delete)\b"),
    ],
}
_PIECES = st.sampled_from(
    [
        *(denied for _, denied in POLICIES.values()),
        *"\r\n \t;&|(){}[]<>#'\"\\`$!=",
        *("git", "gh ", "pr merge", "terraform ", "destroy", "reset --hard a/", "a", "$(", "\n"),
        *("rm -rf b", "git push", "cd b", "bash -c ", "eval ", "if ", "; then ", "; fi", "<<A"),
    ]
)


def _whole_line_verdict(policy: str, command: str, patch: pytest.MonkeyPatch) -> str:
    """Judge only the whole line, as the policies did before they read nested commands."""
    with patch.context() as only_whole:
        for module in (_shell_nesting, orchestration):
            only_whole.setattr(module, "nested_commands", lambda _: NestedCommands())
        verdict = _judge(policy, command)
    if policy == "blast_radius":
        found = [
            name
            for name, patterns in _OLD_PATTERNS.items()
            if any(pattern.search(command) for pattern in patterns)
        ]
        verdict = min([verdict, *found], key=["DENY", "ASK", "ALLOW"].index)
    return verdict


@pytest.mark.parametrize("policy", ["blast_radius", "github", "gitlab", "working_dir"])
def test_no_verdict_is_weaker_than_for_the_whole_line(
    policy: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    @settings(max_examples=300, deadline=None)
    @given(command=st.lists(_PIECES, max_size=12).map("".join))
    def check(command: str) -> None:
        strictness = ["ALLOW", "ASK", "DENY"].index
        before = _whole_line_verdict(policy, command, monkeypatch)
        assert strictness(_judge(policy, command)) >= strictness(before)

    check()
