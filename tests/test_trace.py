"""Tracing an artifact back through store records and declared inputs."""

import datetime
import json
import os
import shutil

import anndata as ad
import numpy as np
import pandas as pd
import pytest
import yaml
from typer.testing import CliRunner

from analysis_workflow import commit_adata, credit, writes
from analysis_workflow.cli import app
from analysis_workflow.trace import declared, late_inputs, missing_inputs, trace

STORE = "data/ds/processed/working/a.zarr"
RAW = "data/ds/raw/counts.h5ad"
LABELS = "analysis/ds/topic/agent_annot_v1/outputs/labels.parquet"
FIGURE = "analysis/ds/topic/human_fig_v1/outputs/fig.parquet"


def declare(task, inputs):
    """What the `declare-inputs` skill leaves in a task: the list of what its code consumed."""
    (task / "inputs.yaml").write_text(yaml.safe_dump(inputs))


def new_task(path, identity):
    """A task directory as `analysis-workflow new` leaves it, as far as tracing goes: a README with an id."""
    path.mkdir(parents=True)
    (path / "README.md").write_text(f"# {path.name}\n\n**Id:** {identity}\n")
    return path


@pytest.fixture
def project(repo):
    """Three tasks in the main checkout: one builds a store, one adds a key and a file, one makes a figure."""
    main, _ = repo
    topic = main / "analysis" / "ds" / "topic"
    tasks = {name: topic / name for name in ("agent_build_v1", "agent_annot_v1", "human_fig_v1")}
    for number, task in enumerate(tasks.values(), start=1):
        new_task(task, f"{number:08x}")
    store = main / STORE
    store.parent.mkdir(parents=True)
    (main / RAW).parent.mkdir(parents=True)
    (main / RAW).write_text("raw")

    adata = ad.AnnData(np.ones((6, 2), dtype="float32"), obs=pd.DataFrame({"a": range(6)}, index=list("abcdef")))
    with writes(store, task=tasks["agent_build_v1"]):
        adata.write_zarr(store, consolidate_metadata=False)
    declare(tasks["agent_build_v1"], [{"path": RAW}])

    adata.obs["annot"] = "x"
    with writes(store, task=tasks["agent_annot_v1"]):
        commit_adata(adata, store, keys={"obs": ["annot"]}, yes=True)
    (main / LABELS).parent.mkdir()
    (main / LABELS).write_text("labels")
    declare(tasks["agent_annot_v1"], [{"path": STORE, "keys": ["X", "obs/a"]}])

    (main / FIGURE).parent.mkdir()
    (main / FIGURE).write_text("figure")
    declare(tasks["human_fig_v1"], [{"path": STORE, "keys": ["obs/annot"]}, {"path": LABELS}])
    return main, tasks


def names(found):
    return [task.rsplit("/", 1)[1] for task in found.tasks]


def edges(found):
    """Each edge as (maker, consumer, what passed), by task name."""
    return {
        (
            e["source"].rsplit("/", 1)[1],
            e["target"].rsplit("/", 1)[1],
            tuple((a["path"], *a.get("keys", [])) for a in e["artifacts"]),
        )
        for e in found.edges
    }


def test_a_file_traces_back_to_the_raw_data(project):
    main, _ = project
    found = trace(main / FIGURE, start=main)
    assert names(found) == ["agent_annot_v1", "agent_build_v1", "human_fig_v1"]
    assert found.undeclared == []
    assert found.target == {"path": FIGURE, "key": None, "task": "analysis/ds/topic/human_fig_v1", "status": "traced"}
    assert edges(found) == {
        ("agent_annot_v1", "human_fig_v1", ((LABELS,), (STORE, "obs/annot"))),
        ("agent_build_v1", "agent_annot_v1", ((STORE, "X", "obs/a"),)),
    }
    build = found.tasks["analysis/ds/topic/agent_build_v1"]
    assert build["consumed"] == [{"path": RAW, "status": "source"}]
    assert build["made"] == [{"path": STORE, "keys": ["X", "obs/a"]}] and build["id"] == "00000001"
    assert found.tasks["analysis/ds/topic/human_fig_v1"]["made"] == [{"path": FIGURE}]


def test_each_edge_names_the_keys_its_consumer_took(project):
    """Two tasks read different keys of one write-back: each edge lists only its own."""
    main, tasks = project
    declare(tasks["human_fig_v1"], [{"path": STORE, "keys": ["X"]}, {"path": LABELS}])
    found = trace(main / FIGURE, start=main)
    assert ("agent_build_v1", "human_fig_v1", ((STORE, "X"),)) in edges(found)
    assert ("agent_build_v1", "agent_annot_v1", ((STORE, "X", "obs/a"),)) in edges(found)


def test_a_key_traces_to_the_block_that_wrote_it(project):
    main, _ = project
    found = trace(main / STORE, "obs/annot", start=main)
    assert found.target["task"].endswith("agent_annot_v1") and found.target["key"] == "obs/annot"
    assert names(found) == ["agent_annot_v1", "agent_build_v1"]
    assert found.tasks["analysis/ds/topic/agent_annot_v1"]["made"] == [{"path": STORE, "keys": ["obs/annot"]}]


def test_a_task_without_declared_inputs_stops_the_trace(project, monkeypatch):
    main, tasks = project
    (tasks["agent_annot_v1"] / "inputs.yaml").unlink()
    assert declared(tasks["agent_annot_v1"]) is None
    assert trace(main / FIGURE, start=main).undeclared == ["analysis/ds/topic/agent_annot_v1"]

    monkeypatch.chdir(main)
    result = CliRunner().invoke(app, ["trace", FIGURE])
    assert result.exit_code == 1 and "analysis/ds/topic/agent_annot_v1" in result.output


def test_a_tracked_root_resource_is_a_source(project):
    main, tasks = project
    (main / "resources").mkdir()
    (main / "resources" / "figure_conventions.yaml").write_text("colors: {}")
    declare(tasks["human_fig_v1"], [{"path": LABELS}, {"path": "resources/figure_conventions.yaml"}])
    found = trace(main / FIGURE, start=main)
    consumed = found.tasks["analysis/ds/topic/human_fig_v1"]["consumed"]
    assert consumed == [{"path": "resources/figure_conventions.yaml", "status": "source"}]


def test_a_key_of_a_raw_store_is_a_source(project):
    """Data from outside is a source whether a task read a file or a key of a store."""
    main, tasks = project
    raw_store = "data/ds/raw/counts.zarr"
    ad.AnnData(np.ones((3, 2), dtype="float32")).write_zarr(main / raw_store, consolidate_metadata=False)
    declare(tasks["agent_build_v1"], [{"path": raw_store, "keys": ["X"]}])
    found = trace(main / STORE, "X", start=main)
    consumed = found.tasks["analysis/ds/topic/agent_build_v1"]["consumed"]
    assert consumed == [{"path": raw_store, "keys": ["X"], "status": "source"}]


def test_a_missing_key_of_an_h5ad_input_is_reported(project):
    main, tasks = project
    reference = main / "data" / "ds" / "raw" / "reference.h5ad"
    ad.AnnData(np.ones((3, 2), dtype="float32"), obs=pd.DataFrame({"a": range(3)}, index=list("xyz"))).write_h5ad(
        reference
    )
    declare(tasks["agent_build_v1"], [{"path": "data/ds/raw/reference.h5ad", "keys": ["obs/a", "X", "obs/absent"]}])
    assert missing_inputs(tasks["agent_build_v1"]) == ["data/ds/raw/reference.h5ad: obs/absent"]


def test_a_file_in_the_home_directory_is_a_source(project, monkeypatch, tmp_path):
    main, tasks = project
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "model.pkl").write_text("model")
    declare(tasks["agent_build_v1"], [{"path": RAW}, {"path": "~/model.pkl"}])
    found = trace(main / STORE, "X", start=main)
    assert {"path": str(tmp_path / "model.pkl"), "status": "source"} in found.tasks["analysis/ds/topic/agent_build_v1"][
        "consumed"
    ]
    assert missing_inputs(tasks["agent_build_v1"]) == []


def test_a_relative_path_that_leaves_the_repo_is_outside_it(project):
    """`../other_repo/...` is a file of another repo: a source, named by its absolute path, not one of this repo's."""
    main, tasks = project
    other = main.parent / "other_repo" / "atlas.h5ad"
    other.parent.mkdir()
    other.write_text("atlas")
    declare(tasks["agent_build_v1"], [{"path": RAW}, {"path": "../other_repo/atlas.h5ad"}])
    found = trace(main / STORE, "X", start=main)
    assert {"path": str(other), "status": "source"} in found.tasks["analysis/ds/topic/agent_build_v1"]["consumed"]
    assert missing_inputs(tasks["agent_build_v1"]) == []


def test_an_empty_list_is_declared(project):
    main, tasks = project
    (tasks["agent_build_v1"] / "inputs.yaml").write_text("[]\n")
    found = trace(main / STORE, "X", start=main)
    assert found.undeclared == [] and names(found) == ["agent_build_v1"]


def test_a_whole_store_is_not_an_input(project, monkeypatch):
    """What a task used is the keys it read: `*` is refused, by the trace and by the check."""
    main, tasks = project
    declare(tasks["human_fig_v1"], [{"path": STORE, "keys": ["*"]}])
    with pytest.raises(ValueError, match="list the keys the code used"):
        trace(main / FIGURE, start=main)
    with pytest.raises(ValueError, match="name the key"):
        trace(main / STORE, "*", start=main)
    assert missing_inputs(tasks["human_fig_v1"]) == [f"{STORE}: `*`, all of it; list the keys the code used instead."]


def test_a_copied_key_traces_to_the_task_that_wrote_it(project):
    """A record travels with a copy of the store: the copying task made none of the keys it carried over."""
    main, tasks = project
    copy = main / "data" / "ds" / "processed" / "working" / "b.zarr"
    with writes(copy, task=tasks["human_fig_v1"], copy_of=main / STORE):
        shutil.copytree(main / STORE, copy)
    assert trace(copy, "obs/annot", start=main).target["task"].endswith("agent_annot_v1")


def test_a_credited_key_is_traced_to_its_task(project):
    """A store older than its records: `credit` gives a key its task."""
    main, tasks = project
    old = "data/ds/processed/working/old.zarr"
    ad.AnnData(np.ones((3, 2), dtype="float32")).write_zarr(main / old, consolidate_metadata=False)  # outside a block
    assert trace(main / old, "X", start=main).target["status"] == "no record"

    credit(main / old, ["X"], task=tasks["agent_build_v1"], at=datetime.datetime(2026, 1, 1), yes=True)
    found = trace(main / old, "X", start=main)
    assert names(found) == ["agent_build_v1"]
    assert found.tasks["analysis/ds/topic/agent_build_v1"]["consumed"] == [{"path": RAW, "status": "source"}]


def test_a_key_without_a_record_and_a_task_that_is_gone(project):
    main, tasks = project
    root = __import__("zarr").open_group(str(main / STORE), mode="a")
    ad.io.write_elem(root["obsm"], "X_stray", np.zeros((6, 2)))
    stray = trace(main / STORE, "obsm/X_stray", start=main)
    assert stray.target["status"] == "no record" and stray.tasks == {}

    declare(tasks["human_fig_v1"], [{"path": STORE, "keys": ["obs/annot", "obsm/X_stray"]}])
    found = trace(main / FIGURE, start=main)
    consumed = found.tasks["analysis/ds/topic/human_fig_v1"]["consumed"]
    assert consumed == [{"path": STORE, "keys": ["obsm/X_stray"], "status": "no record"}]

    shutil.rmtree(tasks["agent_annot_v1"])
    gone = trace(main / STORE, "obs/annot", start=main)
    assert gone.target["status"] == "task not in this checkout: analysis/ds/topic/agent_annot_v1 on main"
    elsewhere = trace(main / FIGURE, start=main).tasks["analysis/ds/topic/human_fig_v1"]["consumed"]
    assert {
        "path": STORE,
        "keys": ["obs/annot"],
        "status": "task not in this checkout: analysis/ds/topic/agent_annot_v1 on main",
    } in elsewhere


def test_a_copied_task_directory_is_caught(project):
    main, tasks = project
    shutil.copytree(tasks["agent_annot_v1"], tasks["agent_annot_v1"].with_name("agent_annot_v2"))
    with pytest.raises(ValueError, match="a copied task directory"):
        trace(main / FIGURE, start=main)


def test_an_unmerged_task_is_found_from_its_worktree(project, repo):
    main, worktree = repo
    task = new_task(worktree / "analysis" / "ds" / "topic" / "agent_late_v1", "000000bb")
    adata = ad.AnnData(obs=pd.DataFrame({"late": 1}, index=list("abcdef")))
    with writes(main / STORE, task=task):
        commit_adata(adata, main / STORE, keys={"obs": ["late"]}, yes=True)
    declare(task, [{"path": STORE, "keys": ["obs/annot"]}])

    from_worktree = trace(main / STORE, "obs/late", start=worktree)
    assert names(from_worktree) == ["agent_annot_v1", "agent_build_v1", "agent_late_v1"]
    from_main = trace(main / STORE, "obs/late", start=main)
    assert from_main.target["status"].endswith("agent_late_v1 on wt") and from_main.tasks == {}


def test_trace_command(project, monkeypatch):
    main, _ = project
    monkeypatch.chdir(main)
    result = CliRunner().invoke(app, ["trace", STORE, "obs/annot"])
    assert result.exit_code == 0, result.output
    found = json.loads(result.output)
    assert found["target"]["key"] == "obs/annot" and set(found) == {
        "target",
        "tasks",
        "edges",
        "undeclared",
        "warnings",
    }


def test_a_glob_names_the_stores_a_loop_read(project, tmp_path_factory):
    main, tasks = project
    elsewhere = tmp_path_factory.mktemp("elsewhere")  # outside the repo, by absolute path
    for where in (main / "data" / "ds" / "processed" / "samples", elsewhere):
        for n, obs in ((1, {"a": [1], "b": [1]}), (2, {"a": [1]})):
            ad.AnnData(obs=pd.DataFrame(obs, index=["x"])).write_zarr(where / f"s{n}.zarr", consolidate_metadata=False)
    shutil.copytree(elsewhere / "s1.zarr", elsewhere / "s[2].zarr")  # a literal name that reads as a glob
    fig = tasks["human_fig_v1"]
    declare(
        fig,
        [
            {"path": "data/ds/processed/samples/s*.zarr", "keys": ["obs/a", "obs/b"]},
            {"path": f"{elsewhere}/s*.zarr", "keys": ["obs/b"]},
            {"path": "data/ds/processed/none_*.zarr", "keys": ["obs/a"]},
            {"path": f"{elsewhere}/s[2].zarr", "keys": ["obs/b"]},
        ],
    )
    assert missing_inputs(fig) == [
        "data/ds/processed/samples/s2.zarr: obs/b",
        f"{elsewhere}/s2.zarr: obs/b",
        "data/ds/processed/none_*.zarr",
    ]  # `s[2].zarr` is there as named, and has obs/b; as a glob it would be s2.zarr


def test_a_glob_under_a_checkout_whose_path_reads_as_one(repo_under_glob_characters):
    main, _ = repo_under_glob_characters
    task = main / "analysis" / "topic" / "demo_v1"
    ad.AnnData(obs=pd.DataFrame({"a": [1]}, index=["x"])).write_zarr(
        main / "data" / "s1.zarr", consolidate_metadata=False
    )
    (main / "data" / "gone.zarr").symlink_to(main / "data" / "nowhere")  # a broken link is not there
    declare(task, [{"path": "data/s*.zarr", "keys": ["obs/a"]}, {"path": "data/gone.zarr"}, {"path": "data/gone*"}])
    assert missing_inputs(task) == ["data/gone.zarr", "data/gone*"]


def test_check_inputs(project, monkeypatch):
    main, tasks = project
    monkeypatch.chdir(main)
    assert "Clean." in CliRunner().invoke(app, ["check", "inputs", *map(str, tasks.values())]).output

    fig = tasks["human_fig_v1"]
    declare_file = fig / "inputs.yaml"
    declare_file.write_text(declare_file.read_text().replace("obs/annot", "obs/typo"))
    assert missing_inputs(fig) == [f"{STORE}: obs/typo"]

    demo = main / "analysis" / "topic" / "demo_v1"  # the fixture's task: a README, no inputs.yaml
    report = CliRunner().invoke(app, ["check", "inputs"]).output
    assert str(demo) in report and "obs/typo" in report
    assert "2 item(s)" in report
    only = CliRunner().invoke(app, ["check", "inputs", str(tasks["agent_build_v1"])]).output
    assert "Clean." in only and os.sep not in only.split("Clean.")[0].replace("[", "")


def ended(task, day):
    """Date the task's one output, so that the task ended on ``day``."""
    stamp = datetime.datetime.fromisoformat(day).replace(tzinfo=datetime.UTC).timestamp()
    for output in (task / "outputs").iterdir():
        os.utime(output, (stamp, stamp))


@pytest.fixture
def samples(project):
    """Two per-sample stores credited to the annotating task: s1 before the figure task ended, s2 after it."""
    main, tasks = project
    where = main / "data" / "ds" / "processed" / "samples"
    for n, at in ((1, datetime.datetime(2025, 12, 1)), (2, datetime.datetime(2026, 2, 1))):
        ad.AnnData(obs=pd.DataFrame({"a": [1]}, index=["x"])).write_zarr(
            where / f"s{n}.zarr", consolidate_metadata=False
        )
        credit(where / f"s{n}.zarr", ["obs/a"], task=tasks["agent_annot_v1"], at=at, yes=True)
    ended(tasks["human_fig_v1"], "2026-01-01")
    return main, tasks


def test_a_glob_traces_each_store_it_matches_to_its_writer(samples):
    """A pattern stands for the stores it matches; one written after the task ended is dropped, with a warning."""
    main, tasks = samples
    declare(tasks["human_fig_v1"], [{"path": "data/ds/processed/samples/s*.zarr", "keys": ["obs/a"]}])
    found = trace(main / FIGURE, start=main)
    assert ("agent_annot_v1", "human_fig_v1", (("data/ds/processed/samples/s1.zarr", "obs/a"),)) in edges(found)
    assert found.tasks["analysis/ds/topic/human_fig_v1"]["consumed"] == []
    assert found.warnings == [
        {
            "task": "analysis/ds/topic/human_fig_v1",
            "path": "data/ds/processed/samples/s2.zarr",
            "keys": ["obs/a"],
            "existed_from": "2026-02-01T00:00:00+00:00",
            "task_end": "2026-01-01T00:00:00+00:00",
            "input": "matched",
            "action": "dropped",
        }
    ]
    assert late_inputs(tasks["human_fig_v1"]) == [
        "data/ds/processed/samples/s2.zarr: obs/a exists from 2026-02-01T00:00:00+00:00, after the task ended "
        "(2026-01-01T00:00:00+00:00); matched, so dropped"
    ]


def test_a_named_input_after_the_task_ended_is_kept(samples, monkeypatch):
    main, tasks = samples
    (tasks["agent_annot_v1"] / "README.md").write_text("# agent_annot_v1\n\n**Date:** 2026-03-01\n**Id:** 00000002\n")
    declare(tasks["human_fig_v1"], [{"path": "data/ds/processed/samples/s2.zarr", "keys": ["obs/a"]}, {"path": LABELS}])
    found = trace(main / FIGURE, start=main)
    assert (
        "agent_annot_v1",
        "human_fig_v1",
        ((LABELS,), ("data/ds/processed/samples/s2.zarr", "obs/a")),
    ) in edges(found)
    assert [(w["path"], w["existed_from"], w["action"]) for w in found.warnings] == [
        (LABELS, "2026-03-01", "kept"),  # another task's file: from the day that task started
        ("data/ds/processed/samples/s2.zarr", "2026-02-01T00:00:00+00:00", "kept"),
    ]

    monkeypatch.chdir(main)
    report = CliRunner().invoke(app, ["check", "inputs", str(tasks["human_fig_v1"])]).output
    assert "[after the task ended]   2 found" in report and "2 item(s)" in report
    result = CliRunner().invoke(app, ["trace", FIGURE])
    assert result.exit_code == 0 and len(json.loads(result.stdout)["warnings"]) == 2


def test_a_task_ends_with_its_last_commit(samples, git):
    """A commit, or the merge of the task's PR, after its last output moves its end: s2 then existed before."""
    main, tasks = samples
    declare(tasks["human_fig_v1"], [{"path": "data/ds/processed/samples/s*.zarr", "keys": ["obs/a"]}])
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "analysis/ds/topic/human_fig_v1", cwd=main)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "fig", cwd=main)
    found = trace(main / FIGURE, start=main)
    assert found.warnings == [] and len(next(iter(found.edges))["artifacts"]) == 2


def test_a_task_does_not_end_with_its_records(samples):
    """Which stores a trace reads depends on its path: the task's own records would make its end depend on it too."""
    main, tasks = samples
    own = main / "data" / "ds" / "processed" / "own.zarr"
    ad.AnnData(obs=pd.DataFrame({"c": [1]}, index=["x"])).write_zarr(own, consolidate_metadata=False)
    credit(own, ["obs/c"], task=tasks["human_fig_v1"], at=datetime.datetime(2026, 3, 1), yes=True)
    declare(
        tasks["human_fig_v1"],
        [
            {"path": "data/ds/processed/own.zarr", "keys": ["obs/c"]},  # read back: its record is read
            {"path": "data/ds/processed/samples/s*.zarr", "keys": ["obs/a"]},
        ],
    )
    found = trace(main / FIGURE, start=main)
    assert [(w["path"], w["task_end"]) for w in found.warnings] == [
        ("data/ds/processed/samples/s2.zarr", "2026-01-01T00:00:00+00:00")
    ]
