"""Trace an artifact back through the tasks that made it.

Two records are followed in turn. A store's own records (`provenance`) say which task wrote a key; a file in a
task's directory belongs to that task by its location. The task's ``inputs.yaml`` then says what its code consumed,
and each of those is traced the same way, down to data that no task made.

The result is a graph of tasks. An edge runs from a task to one that consumed what it made, and lists those
artifacts. What a task consumed that no task made stays with that task, marked with why the trace ends there. An
artifact is written as an entry of ``inputs.yaml`` is: ``{"path": ...}``, with the ``"keys"`` of a store.

An entry names a store or file by its path (a named input) or, as an exception, by a pattern, which stands for each
store or file it matches on disk (a matched input). Each is held to one rule: a task can only have read what existed
before it ended. A key existed from the time its record gives; another task's file at the earliest from the day that
task started. A named input that breaks the rule is kept, a matched one is dropped, each with a warning.
"""

import datetime
import glob
import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

from analysis_workflow.paths import (
    ANALYSIS_DIR,
    INPUTS_FILE,
    NON_TASK_DIRS,
    RESERVED_TASK_SUBDIRS,
    UNTRACKED_TASK_DIRS,
    _checkouts_of,
    task_field,
    task_id,
)
from analysis_workflow.provenance import TIME, keys, records

TASK_DIR = re.compile(r".+_v\d+")

#: Under `data/<dataset>/`, what arrived from outside the repo: no task made it.
SOURCE_DIRS = frozenset({"raw", "resources"})
#: At the repo root, tracked files kept for every task (such as the figure conventions): no task made them either.
ROOT_SOURCE_DIR = "resources"


def declared(task: Path) -> list[dict] | None:
    """The inputs a task's ``inputs.yaml`` lists; None when the task has no such file yet."""
    file = task / INPUTS_FILE
    return [dict(entry) for entry in yaml.safe_load(file.read_text()) or []] if file.exists() else None


def task_dirs(checkout: Path) -> list[Path]:
    """The task directories of a checkout: those named `<name>_vN` that hold a README."""
    found = []
    for directory, subdirs, files in os.walk(checkout / ANALYSIS_DIR):
        is_task = bool(TASK_DIR.fullmatch(Path(directory).name)) and "README.md" in files
        if is_task:
            found.append(Path(directory))
        skip = RESERVED_TASK_SUBDIRS if is_task else set(UNTRACKED_TASK_DIRS)
        subdirs[:] = sorted(d for d in subdirs if d not in skip and d not in NON_TASK_DIRS and not d.startswith("."))
    return found


def owner(rel: Path) -> Path | None:
    """The task directory a repo-relative path under `analysis/` is in: the last `<name>_vN` before its contents."""
    if not rel.parts or rel.parts[0] != ANALYSIS_DIR:
        return None
    task = None
    for i, part in enumerate(rel.parts[1:-1], start=1):
        if task is not None and part in RESERVED_TASK_SUBDIRS:
            break
        if TASK_DIR.fullmatch(part):
            task = i
    return None if task is None else Path(*rel.parts[: task + 1])


#: Why a trace ends at an artifact no task made: data from outside, such as raw data, a resource or a file outside
#: the repo; or something no record credits to a task.
SOURCE, NO_RECORD = "source", "no record"
#: A record names a task that is not in this checkout: a branch that is not merged, or a task that was removed.
ELSEWHERE = "task not in this checkout"


def _utc(at: str) -> datetime.datetime:
    return datetime.datetime.strptime(at, TIME).replace(tzinfo=datetime.UTC)


def _start(task: Path) -> datetime.date | None:
    """The day a task started, from its README's `Date`; None when it gives none."""
    try:
        return datetime.date.fromisoformat((task_field(task, "Date") or "")[:10])
    except ValueError:
        return None


def _after(existed: datetime.date, end: datetime.datetime) -> bool:
    """Whether what existed from ``existed`` came after ``end``; a day only once that day is over."""
    return existed > end if isinstance(existed, datetime.datetime) else existed > end.date()


def _add(entries: list[dict], path: Path, key: str | None, **fields) -> None:
    """Add ``path``, with ``key`` for a store, to ``entries``, beside an entry of the same path and fields."""
    entry = next((e for e in entries if e["path"] == str(path) and all(e.get(f) == v for f, v in fields.items())), None)
    if entry is None:
        entry = {"path": str(path), **({"keys": []} if key else {}), **fields}
        entries.append(entry)
    if key and key not in entry["keys"]:
        entry["keys"] = sorted([*entry["keys"], key])


@dataclass
class Trace:
    """What a trace found.

    ``target`` is the artifact asked about, with the task that made it (None when no task did) and its ``status``.
    ``tasks`` are the tasks on its path, by directory: their id, author and date, what they ``made`` on the path and
    what they ``consumed`` that no task made. ``edges`` run from a task to one that consumed what it made, with
    those ``artifacts``. ``undeclared`` are the tasks whose ``inputs.yaml`` lists no inputs yet; the trace stops at
    each. ``warnings`` are the inputs that came to exist after the ``task`` that declares them ended: from when it
    existed (``existed_from``), when the task ended (``task_end``), whether the ``input`` was named or matched by a
    pattern, and the ``action``: a named input is kept, a matched one dropped.
    """

    target: dict = field(default_factory=dict)
    tasks: dict[str, dict] = field(default_factory=dict)
    edges: list[dict] = field(default_factory=list)
    undeclared: list[str] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)

    def as_json(self) -> str:
        """The whole trace."""
        return json.dumps(asdict(self), indent=2)


class _Walk:
    def __init__(self, start: Path):
        checkout, main = _checkouts_of(start)
        self.roots = list(dict.fromkeys([checkout, main]))
        self.tasks: dict[str, Path] = {}  # id -> directory relative to the repo
        for root in self.roots:
            for task in task_dirs(root):
                rel = task.relative_to(root)
                found = task_id(task)
                if found and self.tasks.setdefault(found, rel) != rel:
                    raise ValueError(
                        f"Task id {found} is in both {self.tasks[found]} and {rel}: a copied task directory? "
                        "`analysis-workflow new` gives each task its own."
                    )
        self.trace = Trace()
        self._records: dict[Path, list[dict]] = {}

    def relative(self, path: str | Path) -> Path:
        """``path`` relative to the repo when it is inside one of its checkouts; else absolute.

        A relative path is relative to the repo's root; one that starts by leaving it (``../other_repo/...``) is
        outside.
        """
        path = Path(path).expanduser()  # `~/...` names a per-user cache, such as a downloaded model
        if not path.is_absolute():
            up = next((i for i, part in enumerate(path.parts) if part != ".."), len(path.parts))
            if not up:
                return path
            # Only the leading `..` are taken off, from the root git gives, which is a real directory; a later
            # `..` may follow a symlink, so it is left to the filesystem.
            path = self.roots[-1].parents[up - 1].joinpath(*path.parts[up:])
        for root in self.roots:
            if path.is_relative_to(root):
                return path.relative_to(root)
        return path

    def on_disk(self, rel: Path) -> Path:
        """Where ``rel`` is: tracked files in this checkout, shared data and untracked outputs in the main one."""
        return next((root / rel for root in self.roots if (root / rel).exists()), self.roots[-1] / rel)

    def matches(self, rel: Path) -> list[Path]:
        """What ``rel`` names on disk: itself if it is there, else each path it matches as a glob; maybe none."""
        if (path := self.on_disk(rel)).exists():
            return [path]
        return next(
            (
                found
                for root in self.roots
                if (found := sorted(m for p in glob.glob(str(rel), root_dir=root) if (m := root / p).exists()))
            ),
            [],
        )

    def record(self, rel: Path, key: str) -> dict | None:
        """The record of the store ``rel`` that covers ``key``; None if none does. Each store is read once."""
        path = self.on_disk(rel)
        if path not in self._records:
            self._records[path] = records(path)
        return next((record for record in reversed(self._records[path]) if key in record["keys"]), None)

    def maker(self, rel: Path, key: str | None) -> tuple[Path | None, str]:
        """The task that made ``rel``, or the key ``key`` of the store ``rel``; else None and why no task did."""
        outside = (
            rel.is_absolute()
            or rel.parts[:1] == (ROOT_SOURCE_DIR,)
            or (rel.parts[:1] == ("data",) and bool(SOURCE_DIRS & set(rel.parts[2:3])))
        )
        if key is None and (task := owner(rel)) is not None:
            return task, "traced"
        if (record := key and self.record(rel, key)) is None:
            return None, SOURCE if outside else NO_RECORD
        task = self.tasks.get(record["task"])
        return (task, "traced") if task else (None, f"{ELSEWHERE}: {record['path']} on {record['branch']}")

    def existed(self, task: Path, rel: Path, key: str | None) -> datetime.date | None:
        """From when the input ``rel`` of ``task``, or its key ``key``, existed; None if unknown or ``task`` made it.

        A key from its record's time; another task's file from the day that task started, as it may have been
        rewritten since.
        """
        if key is not None:
            record = self.record(rel, key)
            return None if record is None or record["task"] == task_id(self.on_disk(task)) else _utc(record["at"])
        maker = owner(rel)
        return None if maker is None or maker == task else _start(self.on_disk(maker))

    def end(self, task: Path) -> datetime.datetime | None:
        """When ``task`` ended, by the last trace of its work; None if it left none.

        The latest of: its newest record in the stores this walk has read; the last change to a file in its
        `outputs/` or `figures/`; its last commit; and its directory's last change on the main branch, its last merge.
        """
        identity = task_id(self.on_disk(task))
        times = [_utc(r["at"]) for found in self._records.values() for r in found if r["task"] == identity]
        for root in self.roots:
            for name in ("outputs", "figures"):
                for directory, _, files in os.walk(root / task / name):
                    times += [
                        datetime.datetime.fromtimestamp(os.lstat(Path(directory, f)).st_mtime, datetime.UTC)
                        for f in files
                    ]
            for first_parent in ([], ["--first-parent"]):
                log = ["git", "-C", str(root), "log", "-1", *first_parent, "--format=%ct", "--", str(task)]
                if at := subprocess.run(log, capture_output=True, text=True).stdout.strip():
                    times.append(datetime.datetime.fromtimestamp(int(at), datetime.UTC))
        return max(times, default=None)

    def read(self, task: Path, inputs: list[dict]) -> list[tuple[Path, list[str | None]]]:
        """What ``task`` read, by its declared ``inputs``: each store or file, with the keys read from it.

        A pattern stands for each store or file it matches. What came to exist after the task ended gets a warning:
        a named input is kept, a matched one dropped.
        """
        found = []
        for entry in inputs:
            rel = self.relative(entry["path"])
            wanted = [k for k in entry.get("keys") or [None] if k != "*"]
            matched = [] if self.on_disk(rel).exists() else [self.relative(m) for m in self.matches(rel)]
            for path in matched or [rel]:
                found.append((path, wanted, bool(matched), {k: self.existed(task, path, k) for k in wanted}))
        end = self.end(task)  # once the stores it read are, for its own records among theirs
        kept = []
        for path, wanted, matched, existed in found:
            late = {k: t for k, t in existed.items() if t is not None and end is not None and _after(t, end)}
            if late:
                self.trace.warnings.append(
                    {
                        "task": str(task),
                        "path": str(path),
                        **({"keys": sorted(late)} if None not in late else {}),
                        "existed_from": max(late.values()).isoformat(),
                        "task_end": end.isoformat(),
                        "input": "matched" if matched else "named",
                        "action": "dropped" if matched else "kept",
                    }
                )
            if not (late and matched):
                kept.append((path, wanted))
        return kept

    def node(self, task: Path) -> dict:
        where = self.on_disk(task)
        return self.trace.tasks.setdefault(
            str(task),
            {
                "id": task_id(where),
                "author": task_field(where, "Author"),
                "date": task_field(where, "Date"),
                "made": [],
                "consumed": [],
            },
        )

    def expand(self, first: Path) -> None:
        """Follow the inputs of ``first`` and of every task they lead to."""
        queue, seen = [first], set()
        while queue:
            task = queue.pop()
            if task in seen:
                continue
            seen.add(task)
            node = self.node(task)
            inputs = declared(self.on_disk(task))
            if inputs is None:
                self.trace.undeclared.append(str(task))
                continue
            if whole := next((e for e in inputs if "*" in (e.get("keys") or ())), None):
                raise ValueError(f"{task / INPUTS_FILE} declares all of {whole['path']} (`*`): {WHOLE}")
            for rel, wanted in self.read(task, inputs):
                for key in wanted:
                    maker, status = self.maker(rel, key)
                    if maker == task:
                        continue  # what the task wrote and read back
                    if maker is None:
                        _add(node["consumed"], rel, key, status=status)
                        continue
                    _add(self.node(maker)["made"], rel, key)
                    edge = next(
                        (e for e in self.trace.edges if (e["source"], e["target"]) == (str(maker), str(task))), None
                    )
                    if edge is None:
                        edge = {"source": str(maker), "target": str(task), "artifacts": []}
                        self.trace.edges.append(edge)
                    _add(edge["artifacts"], rel, key)
                    queue.append(maker)

    def sort(self) -> None:
        for node in self.trace.tasks.values():
            for entries in (node["made"], node["consumed"]):
                entries.sort(key=lambda e: (e["path"], e.get("status", "")))
        for edge in self.trace.edges:
            edge["artifacts"].sort(key=lambda e: e["path"])
        self.trace.tasks = dict(sorted(self.trace.tasks.items()))
        self.trace.edges.sort(key=lambda e: (e["source"], e["target"]))
        self.trace.undeclared.sort()
        self.trace.warnings.sort(key=lambda w: (w["task"], w["path"]))


#: Why a whole store is not an input: what a task used is the keys it read.
WHOLE = "list the keys the code used instead."


def trace(artifact: str | Path, key: str | None = None, *, start: str | Path = ".") -> Trace:
    """Trace one artifact back to the data no task made.

    Parameters
    ----------
    artifact
        A store in shared storage, with ``key``; or a file, such as one in a task's ``outputs/``.
    key
        The key in the store, as its records name it: ``obs/leiden``, ``X``, ``shapes/cells``,
        ``tables/table/obs/leiden``.
    start
        Any path in the checkout to trace from; its tasks are read first, then the main checkout's.

    Returns
    -------
    The graph of the tasks the artifact rests on.

    Raises
    ------
    ValueError
        If a task directory was copied, so two share an id; or ``key`` or an input of a task on the path names a
        whole store (``*``).
    """
    if key == "*":
        raise ValueError("A trace starts from one key of a store, not all of it (`*`): name the key.")
    walk = _Walk(Path(start).resolve())
    rel = walk.relative(Path(artifact).resolve())
    maker, status = walk.maker(rel, key)
    walk.trace.target = {"path": str(rel), "key": key, "task": maker and str(maker), "status": status}
    if maker is not None:
        _add(walk.node(maker)["made"], rel, key)
        walk.expand(maker)
    walk.sort()
    return walk.trace


def missing_inputs(task: Path) -> list[str]:
    """The declared inputs of ``task`` that are not there: a path or glob with nothing on disk, a key a store lacks."""
    walk = _Walk(task)
    missing = []
    for entry in declared(task) or []:
        rel = walk.relative(entry["path"])
        if not (found := walk.matches(rel)):
            missing.append(str(entry["path"]))
        elif wanted := set(entry.get("keys") or ()):
            literal = walk.on_disk(rel).exists()
            for path in found:  # a glob names the stores a loop read, each holding the keys
                name = entry["path"] if literal else walk.relative(path)
                missing += [f"{name}: {k}" for k in sorted(wanted - keys(path) - {"*"})]
            missing += [f"{entry['path']}: `*`, all of it; {WHOLE}"] if "*" in wanted else []
    return missing


def late_inputs(task: Path) -> list[str]:
    """The declared inputs of ``task`` that came to exist after it ended, each with what the trace does with it."""
    walk = _Walk(task)
    walk.read(walk.relative(task), declared(task) or [])
    return [said(w) for w in walk.trace.warnings]


def said(warning: dict) -> str:
    """A warning of a trace, in a line."""
    keys = f": {', '.join(warning['keys'])}" if "keys" in warning else ""
    return (
        f"{warning['path']}{keys} exists from {warning['existed_from']}, after the task ended ({warning['task_end']}); "
        f"{warning['input']}, so {warning['action']}"
    )
