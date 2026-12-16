"""The repository a hook acts on, whether it has adopted the plugin, and which agent is asking.

The hooks act only in a checkout whose committed `.claude/settings.json` enables `analysis-workflow`, so the
plugin can be enabled for a user (which the skill's repo set-up needs) without touching their other repos.
Standard library only: it runs on whatever `python3` is on PATH.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

PLUGIN = "analysis-workflow"

#: The guards the human can lift for a session, by the name they type after `/analysis-workflow:allow`.
GUARDS = ("layout", "paths", "pixi", "shared-writes")
ALLOW = f"{PLUGIN}:allow"


#: Antigravity's names for the tool arguments the guards read; its file tools come in two generations.
AGY_ARGUMENTS = {
    "CommandLine": "command",
    "Path": "file_path", "TargetFile": "file_path",
    "Content": "content", "CodeContent": "content",
    "Target": "old_string", "TargetContent": "old_string",
    "Replacement": "new_string", "ReplacementContent": "new_string",
    "AllowMultiple": "replace_all",
}  # fmt: skip


def from_agy(payload: dict) -> dict:
    """An Antigravity payload in Claude Code's shape."""
    args = (payload.get("toolCall") or {}).get("args") or {}
    cwd = Path(payload.get("cwd") or ".") / (args.get("Cwd") or "")
    tool_input = {AGY_ARGUMENTS[name]: value for name, value in args.items() if name in AGY_ARGUMENTS}
    if "file_path" in tool_input:  # the hook itself runs in the plugin's directory
        tool_input["file_path"] = str(cwd / tool_input["file_path"])
    return {
        "agent": "agy",
        "hook_event_name": payload["hookEventName"],
        "stop_hook_active": payload.get("continuationActive"),
        "cwd": str(cwd),
        "tool_input": tool_input,
    }


def run(guard: Callable[[dict], int]) -> int:
    """Run a guard on the payload from stdin and answer the agent that asked; return the exit code.

    A guard reads Claude Code's payload and blocks with exit code 2, its reason on stderr. Antigravity lets a call
    through when a hook exits non-zero, and takes the decision as JSON on stdout.
    """
    payload = json.load(sys.stdin)
    if "hookEventName" not in payload:
        return guard(payload)
    with contextlib.redirect_stderr(io.StringIO()) as reason:
        blocked = guard(from_agy(payload)) == 2
    decision = "continue" if payload["hookEventName"] == "Stop" else "deny"
    print(json.dumps({"decision": decision, "reason": reason.getvalue()} if blocked else {}))
    return 0


def marker(payload: dict) -> Path | None:
    """The file listing the guards lifted for the payload's session, one per line; None if it has no home."""
    data, session = os.environ.get("CLAUDE_PLUGIN_DATA"), Path(str(payload.get("session_id") or "")).name
    return Path(data) / "exceptions" / session if data and session else None


def lifted(payload: dict) -> list[str]:
    """The guards the human lifted for the payload's session, subagents included; `allow_exception.py` records them."""
    try:
        return marker(payload).read_text().split()
    except (OSError, AttributeError):
        return []


def how_to_lift(guard: str, payload: dict) -> str:
    """The last line of a guard's refusal."""
    if payload.get("agent") == "agy":  # it has no event that only a command the human typed fires
        return "This guard cannot be lifted in Antigravity: if the human wants this done, they do it themselves."
    return f"Only the human can lift this guard, for this session, by typing `/{ALLOW} {guard}`."


#: `pixi` subcommands that change the workspace environment, or use it and so install it first if it is missing.
PIXI_ENV_COMMANDS = frozenset(
    {"install", "add", "lock", "upgrade", "update", "reinstall", "remove", "run", "shell", "shell-hook"}
)
#: The first of these after `pixi` is the command, whatever global options precede it.
PIXI_SUBCOMMANDS = PIXI_ENV_COMMANDS | {
    "auth", "build", "clean", "completion", "config", "exec", "global", "import", "info", "init", "list",
    "search", "self-update", "task", "tree", "upload", "workspace",
}  # fmt: skip


def checkouts(directory: Path) -> tuple[Path, Path] | None:
    """The checkout containing ``directory`` and the repository's main checkout; None outside git."""
    while not directory.is_dir():
        directory = directory.parent
    try:
        toplevel, common_dir = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"],
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.splitlines()
    except (subprocess.SubprocessError, OSError, ValueError):
        return None
    return Path(toplevel), Path(common_dir).parent


def adopted(checkout: Path) -> bool:
    """Whether the checkout's `.claude/settings.json` enables this plugin, from any marketplace."""
    try:
        enabled = json.loads((checkout / ".claude" / "settings.json").read_text()).get("enabledPlugins", {})
        return any(key.split("@")[0] == PLUGIN and on is True for key, on in enabled.items())
    except (OSError, ValueError, AttributeError):
        return False


def nearest_manifest(directory: Path) -> Path:
    """The `pixi.toml` pixi itself finds from ``directory``: the nearest at or above it."""
    return next(
        (d / "pixi.toml" for d in (directory, *directory.parents) if (d / "pixi.toml").exists()),
        directory / "pixi.toml",
    )


def is_root_of_worktree(manifest: Path) -> bool:
    """Whether ``manifest`` is the root workspace of a worktree of an adopted repo.

    Its editable self-dependency (`path = "."`) would rebase the repo's package, and every path it
    resolves, into the worktree. A task-local manifest is its own workspace.
    """
    if ".claude/worktrees" not in str(manifest):
        return False
    if manifest.exists() and 'path = "."' not in manifest.read_text(errors="ignore"):
        return False
    found = checkouts(manifest.parent)
    return found is not None and adopted(found[0])


def _is_separator(tok: str) -> bool:
    """A token made only of command separators (`;`, `&&`, `|`, newlines, parentheses)."""
    return bool(tok) and set(tok) <= set(";&|()\n")


def shell_calls(command: str, names: frozenset[str], comments: bool = False) -> list[tuple[str, list[str]]] | None:
    """Name and argument list of each call in ``command`` to a program in ``names``; None if unparsable.

    With ``comments``, an unquoted `#` starts a comment to the end of its line, as in a script. Quotes are
    honoured either way, so quoted text (a PR body, an echoed message) is never read as a call.
    """
    tokens = []
    for text in command.splitlines(keepends=True) if comments else [command]:
        lexer = shlex.shlex(text, posix=True, punctuation_chars="();<>|&\n")
        lexer.whitespace = " \t\r"  # newlines separate commands, so keep them as tokens
        lexer.commenters = "#" if comments else ""  # one line at a time: a comment swallows its newline
        lexer.whitespace_split = True
        try:
            tokens += [*lexer, "\n"]
        except ValueError:
            return None
    calls = []
    for i, tok in enumerate(tokens):
        if Path(tok).name not in names:
            continue
        args = []
        for t in tokens[i + 1 :]:
            if _is_separator(t):
                break
            args.append(t)
        calls.append((Path(tok).name, args))
    return calls


def pixi_calls(command: str, comments: bool = False) -> list[list[str]] | None:
    """Argument lists of the `pixi` calls in ``command`` that change or use an environment; None if unparsable."""
    calls = shell_calls(command, frozenset({"pixi"}), comments)
    if calls is None:
        return None
    return [args for _, args in calls if changes_environment(args)]


def changes_environment(args: list[str]) -> bool:
    """Whether a `pixi` call's arguments name a command that changes or uses an environment."""
    return next((a for a in args if a in PIXI_SUBCOMMANDS), None) in PIXI_ENV_COMMANDS


#: Options of `pixi run`, `shell` and `shell-hook` that take a value (from their `--help`).
PIXI_VALUE_OPTIONS = frozenset(
    {"-e", "--environment", "-p", "--platform", "-m", "--manifest-path", "-w", "--workspace", "-s", "--script",
     "--shell", "--config-file", "--auth-file", "--concurrent-downloads", "--concurrent-solves", "--pinning-strategy",
     "--pypi-keyring-provider", "--tls-root-certs", "--color", "--change-ps1"}
)  # fmt: skip


def pixi_options(args: list[str]) -> tuple[str | None, list[str]]:
    """A `pixi` call's subcommand and its own options. In `pixi run`, arguments after the task are the task's."""
    command = next((a for a in args if a in PIXI_SUBCOMMANDS), None)
    options, value_next = [], False
    for a in args[args.index(command) + 1 :] if command else args:
        if command == "run" and not value_next and not a.startswith("-"):
            break
        options.append(a)
        value_next = a in PIXI_VALUE_OPTIONS
    return command, options


def manifest_arg(args: list[str]) -> str | None:
    """The `--manifest-path` a pixi call passes, if any."""
    _, options = pixi_options(args)
    for i, a in enumerate(options):
        if a in ("--manifest-path", "-m"):
            return options[i + 1] if i + 1 < len(options) else None
        if a.startswith("--manifest-path="):
            return a.split("=", 1)[1]
    return None


def as_is(args: list[str]) -> bool:
    """Whether a `pixi` call uses an environment as it stands: `run`, `shell` or `shell-hook` with `--as-is`."""
    command, options = pixi_options(args)
    return command in {"run", "shell", "shell-hook"} and "--as-is" in options
