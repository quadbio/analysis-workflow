#!/usr/bin/env python3
"""Block `pixi` commands that change a git worktree's ROOT workspace, or install into the main checkout's.

An analysis repo's root `pixi.toml` declares its own package as an editable path dependency
(`path = "."`), so installing from a worktree rebases that package, and every path it resolves,
into the worktree. `pixi run` and `pixi shell` install that environment on first use, so they are
blocked too: a worktree runs on the main checkout's environment. Allowed through:

- a task-local manifest (no `path = "."`), which is its own workspace;
- `--manifest-path` pointing outside `.claude/worktrees`, where `path = "."` resolves correctly: a sibling
  checkout used to change the environment, or the main checkout with `--as-is` (`run`, `shell`, `shell-hook`).

On the main checkout's own manifest, from the main checkout too, anything but `--as-is` relocks or installs into
main when its manifest or lock is ahead of its environment; only the human installs it, or a session they allowed.

It acts only in a repo that has adopted the plugin. Any unquoted `pixi` token counts, wherever it
stands; words inside quoted text (a PR body) do not. The guard is against accidents, not obfuscation,
and errs towards blocking.

PreToolUse hook (Bash): exit 2 blocks the call and shows stderr to the agent.
Standard library only: it runs on whatever `python3` is on PATH.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from _repo import (
    PIXI_ENV_COMMANDS,
    adopted,
    as_is,
    changes_environment,
    checkouts,
    how_to_lift,
    is_root_of_worktree,
    lifted,
    manifest_arg,
    nearest_manifest,
    shell_calls,
)


def _calls(command: str, cwd: Path) -> list[tuple[list[str], Path | None]] | None:
    """Each `pixi` call that changes or uses an environment, with where it runs after the `cd`s before it.

    None if the command is unparsable; a directory is None if only known at run time, or when a subshell or a pipe
    may have scoped the `cd`.
    """
    calls = shell_calls(command, frozenset({"pixi", "cd"}))
    if calls is None:
        return None
    found, here, scoped = [], cwd, any(c in command for c in "(|")
    for name, args in calls:
        if name == "pixi":
            found += [(args, here)] if changes_environment(args) else []
            continue
        target = args[0] if args else "~"
        known = here is not None and not scoped and target != "-" and not any(c in target for c in "$`")
        here = (here / Path(target).expanduser()).resolve() if known else None
        here = here if here is not None and here.is_dir() else None
    return found


def _manifest(args: list[str], cwd: Path | None) -> Path | None:
    """The manifest a call acts on; None if it is only known at run time."""
    named = manifest_arg(args)
    if named is None:
        return None if cwd is None else nearest_manifest(cwd)
    if any(c in named for c in "$`"):
        return None  # shell-expanded at run time, so not provably outside a worktree
    path = Path(named)
    if cwd is None and not path.is_absolute():
        return None
    path = (cwd / path).resolve() if not path.is_absolute() else path.resolve()
    return path / "pixi.toml" if path.is_dir() else path


def _in_adopted_repo(directory: Path) -> bool:
    found = checkouts(directory)
    return found is not None and adopted(found[0])


def main() -> int:
    """Read the hook payload from stdin; return the exit code."""
    payload = json.load(sys.stdin)
    command = payload.get("tool_input", {}).get("command", "")
    cwd = Path(payload.get("cwd") or ".").resolve()

    if "pixi" not in command:
        return 0
    calls = _calls(command, cwd)
    on_main = False
    if calls is None:  # unparsable: fall back to the conservative text match
        pattern = rf"\bpixi\b.*\b({'|'.join(PIXI_ENV_COMMANDS)})\b"
        blocked = re.search(pattern, command) and _in_adopted_repo(cwd)
    else:
        manifests = [_manifest(args, where) for args, where in calls]
        blocked = any(_in_adopted_repo(cwd) if m is None else is_root_of_worktree(m) for m in manifests)
        found = checkouts(cwd)
        if found and adopted(found[0]):
            main_manifest = (found[1] / "pixi.toml").resolve()
            on_main = any(
                m is not None and m.resolve() == main_manifest and not as_is(args)
                for (args, _), m in zip(calls, manifests, strict=True)
            )
    if not (on_main or blocked) or "pixi" in lifted(payload):
        return 0
    if not blocked:
        print(
            "Refused: a `pixi` call on the main checkout's environment without `--as-is`.\n"
            "It would relock or install into main whenever main's manifest or lock is ahead of its environment.\n"
            "  - to run something: python <script> (this session runs on the main checkout's environment),\n"
            "    or pixi run --manifest-path <main checkout>/pixi.toml --as-is python <script>\n"
            "  - to change the environment: lock and install it in a temporary checkout beside the main one\n"
            "    (skill, Environments); the main checkout's environment is installed only by the human, or by a\n"
            "    session they allowed (last line).\n"
            f"{how_to_lift('pixi')}",
            file=sys.stderr,
        )
        return 2

    print(
        "Refused: a `pixi` command that builds or changes an environment on a worktree's root workspace.\n"
        "The root manifest's editable self-dependency (`path = \".\"`) would rebase the repo's package,\n"
        "and every path it resolves, into this worktree.\n"
        "  - to run something: python <script> (this session runs on the main checkout's environment),\n"
        "    or pixi run --manifest-path <main checkout>/pixi.toml --as-is python <script>\n"
        "  - to change the environment: lock and install it in a temporary checkout beside the main one\n"
        "    (skill, Environments); the main checkout's environment is installed only by the human, or by a\n"
        "    session they allowed (last line).\n"
        f"{how_to_lift('pixi')}",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
