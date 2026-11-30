"""Tracing an artifact back through store records and declared inputs."""

import datetime
import os
import shutil
import time

import anndata as ad
import numpy as np
import pandas as pd
import pytest
import yaml
from typer.testing import CliRunner

from analysis_workflow import commit_adata, credit, writes
from analysis_workflow.cli import app
from analysis_workflow.graph import OUTSIDE, dot
from analysis_workflow.trace import changed_since_declared, declared, missing_inputs, trace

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
    return [task.rsplit("/", 1)[1] for task in found.tasks()]


def test_a_file_traces_back_to_the_raw_data(project):
    main, _ = project
    found = trace(main / FIGURE, start=main)
    assert names(found) == ["agent_annot_v1", "agent_build_v1", "human_fig_v1"]
    assert found.undeclared == []
    assert found.nodes[RAW]["status"] == "source"
    assert {(Path_name(e["source"]), Path_name(e["target"]), e["task"].rsplit("/", 1)[1]) for e in found.edges} >= {
        ("labels.parquet", "fig.parquet", "human_fig_v1"),
        ("counts.h5ad", "a.zarr", "agent_build_v1"),
    }
    tree = found.as_tree().splitlines()
    assert tree[0] == "human_fig_v1/outputs/fig.parquet  [human_fig_v1]"
    assert any(line.strip() == "a.zarr: obs/annot  [agent_annot_v1]" for line in tree)


def Path_name(node_id):
    return node_id.split("@")[0].split("#")[0].rsplit("/", 1)[1]


def test_a_key_traces_to_the_block_that_wrote_it(project):
    main, _ = project
    found = trace(main / STORE, "obs/annot", start=main)
    target = found.nodes[found.target]
    assert target["keys"] == ["obs/annot"] and target["task"].endswith("agent_annot_v1")
    assert names(found) == ["agent_annot_v1", "agent_build_v1"]
    # both of its inputs came from the build's one write-back: one node, labelled with the keys reached
    (build,) = [n for n in found.nodes.values() if (n.get("task") or "").endswith("agent_build_v1")]
    assert build["keys"] == ["X", "obs/a"] and build["written"] == 2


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
    assert found.nodes["resources/figure_conventions.yaml"]["status"] == "source"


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
    assert found.nodes[str(tmp_path / "model.pkl")]["status"] == "source"
    assert missing_inputs(tasks["agent_build_v1"]) == []


def test_an_empty_list_is_declared(project):
    main, tasks = project
    (tasks["agent_build_v1"] / "inputs.yaml").write_text("[]\n")
    found = trace(main / STORE, "X", start=main)
    assert found.undeclared == [] and names(found) == ["agent_build_v1"]


def test_a_whole_store_and_a_dated_copy(project):
    """A copy's keys keep their writers; a task that used the whole store rests on every write-back to it."""
    main, tasks = project
    mint = new_task(main / "analysis" / "ds" / "topic" / "human_mint_v1", "000000aa")
    copy = main / "data" / "ds" / "processed" / "working" / "b.zarr"
    with writes(copy, task=mint):
        shutil.copytree(main / STORE, copy)
    declare(mint, [{"path": STORE, "keys": ["*"]}])

    found = trace(copy, "obs/annot", start=main)
    assert found.nodes[found.target]["task"].endswith("agent_annot_v1")  # the record travelled with the copy

    declare(tasks["human_fig_v1"], [{"path": STORE, "keys": ["*"]}])
    whole = trace(main / FIGURE, start=main)
    assert sum(e["target"] == whole.target for e in whole.edges) == 2  # the build's write-back and the annotation's


def test_a_whole_store_means_its_write_backs_up_to_then(project):
    """What was written to the store after a file was made from it cannot have gone into the file."""
    main, tasks = project
    declare(tasks["human_fig_v1"], [{"path": STORE, "keys": ["*"]}])

    def write_backs_behind_the_figure(age):
        os.utime(main / FIGURE, (time.time() - age,) * 2)
        found = trace(main / FIGURE, start=main)
        return sum(edge["target"] == found.target and "@" in edge["source"] for edge in found.edges)

    assert write_backs_behind_the_figure(age=-60) == 2  # the figure is newer than both
    assert write_backs_behind_the_figure(age=3600) == 0  # older than both: the store is a leaf with no record


def test_a_credited_key_is_traced_at_the_time_it_was_written(project):
    """A store older than its records: `credit` gives a key its task, and its time decides what a whole store held."""
    main, tasks = project
    old = "data/ds/processed/working/old.zarr"
    ad.AnnData(np.ones((3, 2), dtype="float32")).write_zarr(main / old, consolidate_metadata=False)  # outside a block
    bare = trace(main / old, "X", start=main)
    assert bare.nodes[bare.target]["status"] == "no record"

    two_days_ago = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=2)
    credit(main / old, ["X"], task=tasks["agent_build_v1"], at=two_days_ago, yes=True)
    found = trace(main / old, "X", start=main)
    assert names(found) == ["agent_build_v1"] and found.nodes[RAW]["status"] == "source"

    declare(tasks["human_fig_v1"], [{"path": old, "keys": ["*"]}])
    os.utime(main / FIGURE, (time.time() - 86400,) * 2)  # made a day ago: after the credited write, before now
    assert "agent_build_v1" in names(trace(main / FIGURE, start=main))


def test_a_key_without_a_record_and_a_task_that_is_gone(project):
    main, tasks = project
    root = __import__("zarr").open_group(str(main / STORE), mode="a")
    ad.io.write_elem(root["obsm"], "X_stray", np.zeros((6, 2)))
    stray = trace(main / STORE, "obsm/X_stray", start=main)
    assert stray.nodes[stray.target]["status"] == "no record" and stray.tasks() == []

    declare(tasks["human_fig_v1"], [{"path": STORE, "keys": ["*"]}])  # the whole store rests on that key too
    whole = trace(main / FIGURE, start=main)
    assert whole.nodes[f"{STORE}#no record"]["keys"] == ["obsm/X_stray"]
    assert {
        "source": f"{STORE}#no record",
        "target": whole.target,
        "task": str(tasks["human_fig_v1"].relative_to(main)),
    } in whole.edges

    shutil.rmtree(tasks["agent_annot_v1"])
    gone = trace(main / STORE, "obs/annot", start=main)
    status = gone.nodes[gone.target]["status"]
    assert status == "task not in this checkout: analysis/ds/topic/agent_annot_v1 on main"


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
    assert from_main.nodes[from_main.target]["status"].endswith("agent_late_v1 on wt")


def test_trace_command_formats(project, monkeypatch):
    main, _ = project
    monkeypatch.chdir(main)
    tasks = CliRunner().invoke(app, ["trace", FIGURE, "--format", "tasks"])
    assert tasks.exit_code == 0, tasks.output
    assert tasks.output.split() == [
        f"analysis/ds/topic/{n}" for n in ("agent_annot_v1", "agent_build_v1", "human_fig_v1")
    ]
    assert '"target"' in CliRunner().invoke(app, ["trace", STORE, "obs/annot", "--format", "json"]).output
    assert CliRunner().invoke(app, ["trace", FIGURE, "--format", "mermaid"]).exit_code == 1


def test_the_graph_has_a_node_per_task_and_an_arrow_per_pair(project):
    """Each task says what it produced and what it consumed that no task made; the artifact asked about is marked."""
    main, tasks = project
    (tasks["human_fig_v1"] / "README.md").write_text(
        "# human_fig_v1\n\n**Date:** 2026-01-29\n**Author:** A. Human\n**Id:** 00000003\n"
    )
    text = dot(trace(main / FIGURE, start=main), main, today=datetime.date(2026, 2, 1))
    topic = "analysis/ds/topic"
    assert [line.strip() for line in text.splitlines() if "->" in line] == [
        f'"{topic}/agent_annot_v1" -> "{topic}/human_fig_v1";',
        f'"{topic}/agent_build_v1" -> "{topic}/agent_annot_v1";',
    ]
    build, annot, fig = (
        next(line for line in text.splitlines() if line.strip().startswith(f'"{topic}/{name}" ['))
        for name in ("agent_build_v1", "agent_annot_v1", "human_fig_v1")
    )
    assert "raw/counts.h5ad" in build and "a.zarr (2 keys)" in build
    assert "labels.parquet" in annot and "a.zarr: obs/annot" in annot and "raw/" not in annot
    assert "<B>▶ fig.parquet</B>" in fig and "A. Human · 2026-01-29" in fig
    assert "<B>Tracing fig.parquet</B>" in text and "on 2026-02-01 in myproject" in text
    assert "<B>▶" not in build + annot  # only the artifact asked about is highlighted


def test_the_graph_names_and_colours_places_outside_the_repo(project, monkeypatch, tmp_path):
    """A place outside the repo has its own colour, the same whichever artifact is drawn."""
    main, tasks = project
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "model.pkl").write_text("model")
    other = tmp_path / "other_repo"
    (other / ".git").mkdir(parents=True)
    (other / "atlas.h5ad").write_text("atlas")
    declare(tasks["agent_build_v1"], [{"path": RAW}, {"path": "~/cache/model.pkl"}])
    declare(tasks["human_fig_v1"], [{"path": LABELS}, {"path": str(other / "atlas.h5ad")}])

    whole = dot(trace(main / FIGURE, start=main), main)
    home, repo = OUTSIDE[0], OUTSIDE[1]  # by name: "home directory" before "other_repo"
    assert f'<FONT COLOR="{home}">▌</FONT>cache/model.pkl' in whole
    assert f'<FONT COLOR="{repo}">▌</FONT>atlas.h5ad' in whole
    assert f'<FONT COLOR="{home}">▌</FONT>home directory' in whole  # the legend names both places
    assert f'<FONT COLOR="{repo}">▌</FONT>other_repo' in whole

    part = dot(trace(main / STORE, "X", start=main), main)  # a trace that never reaches the other repo
    assert f'<FONT COLOR="{home}">▌</FONT>cache/model.pkl' in part and "other_repo" not in part


def test_the_graph_counts_what_it_does_not_name(project):
    main, tasks = project
    raw = [f"data/ds/raw/run{i}/counts.h5ad" for i in range(5)]
    for path in raw:
        (main / path).parent.mkdir(parents=True)
        (main / path).write_text("raw")
    declare(tasks["agent_build_v1"], [{"path": path} for path in raw])
    text = dot(trace(main / STORE, "X", start=main), main)
    assert "raw/run0/counts.h5ad · raw/run1/counts.h5ad · " in text and "raw/run2/counts.h5ad +2" in text
    assert "run3" not in text


def test_no_graph_of_what_no_task_made(project, monkeypatch):
    main, _ = project
    with pytest.raises(ValueError, match="No task made"):
        dot(trace(main / RAW, start=main), main)
    monkeypatch.chdir(main)
    result = CliRunner().invoke(app, ["trace", RAW, "--format", "dot"])
    assert result.exit_code == 1 and "No task made" in result.output


def test_the_graph_from_the_command(project, monkeypatch, tmp_path):
    main, _ = project
    monkeypatch.chdir(main)
    text = CliRunner().invoke(app, ["trace", FIGURE, "--format", "dot"])
    assert text.exit_code == 0 and text.output.startswith("digraph trace {")
    needs_output = CliRunner().invoke(app, ["trace", FIGURE, "--format", "pdf"])
    assert needs_output.exit_code == 1 and "--output" in needs_output.output

    out = tmp_path / "graph.pdf"
    drawn = CliRunner().invoke(app, ["trace", FIGURE, "--format", "pdf", "--output", str(out)])
    if shutil.which("dot"):
        assert drawn.exit_code == 0 and out.read_bytes().startswith(b"%PDF")
    else:
        assert drawn.exit_code == 1 and "pixi add graphviz" in drawn.output and not out.exists()


def test_code_committed_after_the_declaration_is_noticed(project, git):
    """By commit history, not by time: the two commits here fall within the same second."""
    main, tasks = project
    commit = ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m")
    git("add", "-A", cwd=main)
    git(*commit, "tasks", cwd=main)
    build = tasks["agent_build_v1"]
    assert not changed_since_declared(build)

    (build / "scripts").mkdir()
    (build / "scripts" / "02_more.py").write_text("x = 1\n")
    git("add", "-A", cwd=main)
    git(*commit, "more code", cwd=main)
    assert changed_since_declared(build)

    declare_file = build / "inputs.yaml"  # declared again, committed with or after the code
    declare_file.write_text(declare_file.read_text() + "# again\n")
    assert not changed_since_declared(build)
    git("add", "-A", cwd=main)
    git(*commit, "declared again", cwd=main)
    assert not changed_since_declared(build)

    (build / "workflow").mkdir()  # a workflow engine's files are code too
    (build / "workflow" / "Snakefile").write_text("rule all:\n")
    assert changed_since_declared(build)


def test_check_inputs(project, git, monkeypatch):
    main, tasks = project
    monkeypatch.chdir(main)
    git("add", "-A", cwd=main)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "tasks", cwd=main)
    assert "Clean." in CliRunner().invoke(app, ["check", "inputs", *map(str, tasks.values())]).output

    fig = tasks["human_fig_v1"]
    declare_file = fig / "inputs.yaml"
    declare_file.write_text(declare_file.read_text().replace("obs/annot", "obs/typo"))
    assert missing_inputs(fig) == [f"{STORE}: obs/typo"]

    annot = tasks["agent_annot_v1"]
    (annot / "scripts").mkdir()
    (annot / "scripts" / "01_new.py").write_text("x = 1\n")
    assert changed_since_declared(annot) and not changed_since_declared(tasks["agent_build_v1"])

    demo = main / "analysis" / "topic" / "demo_v1"  # the fixture's task: a README, no inputs.yaml
    report = CliRunner().invoke(app, ["check", "inputs"]).output
    assert str(demo) in report and "obs/typo" in report and str(annot) in report
    assert "3 item(s)" in report
    only = CliRunner().invoke(app, ["check", "inputs", str(tasks["agent_build_v1"])]).output
    assert "Clean." in only and os.sep not in only.split("Clean.")[0].replace("[", "")
