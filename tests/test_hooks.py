"""The hooks: a JSON payload on stdin in, an exit code out (2 = blocked)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).parents[1] / "hooks"


def result(hook: str, payload: dict) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, HOOKS / hook], input=json.dumps(payload), capture_output=True, text=True)


def run(hook: str, payload: dict) -> int:
    return result(hook, payload).returncode


def write(path: Path, content: str) -> dict:
    return {"tool_name": "Write", "tool_input": {"file_path": str(path), "content": content}}


@pytest.mark.parametrize(
    "content",
    [
        'OUT = "/home/me/repo/.claude/worktrees/wt/analysis/x"',
        'OUT = "/tmp/run1"',
        'OUT = "/scratch/tmp.123/out"',
        'OUT = Path("data/raw/x.zarr")',
        'OUT = Path("figures/fig1.pdf")',
    ],
)
def test_task_paths_blocks(repo, content):
    _, worktree = repo
    assert run("guard_task_paths.py", write(worktree / "analysis" / "t_v1" / "run.py", content)) == 2


def test_task_paths_blocks_absolute_paths_into_this_repo(repo):
    main, worktree = repo
    content = f'OUT = "/anywhere/{main.name}/analysis/x"'
    assert run("guard_task_paths.py", write(worktree / "analysis" / "t_v1" / "run.py", content)) == 2


@pytest.mark.parametrize(
    ("rel", "content"),
    [
        ("analysis/t_v1/run.py", "PATHS = task_paths(__file__)"),
        ("analysis/t_v1/README.md", 'OUT = "/tmp/run1"'),  # prose may quote paths
        ("src/pkg/io.py", 'OUT = "/tmp/run1"'),  # outside analysis/
    ],
)
def test_task_paths_allows(repo, rel, content):
    _, worktree = repo
    assert run("guard_task_paths.py", write(worktree / rel, content)) == 0


@pytest.fixture
def pixi_worktree(repo):
    _, worktree = repo
    (worktree / "pixi.toml").write_text('[pypi-dependencies]\nmyproject = { path = ".", editable = true }\n')
    task = worktree / "analysis" / "bench_v1"
    task.mkdir(parents=True)
    (task / "pixi.toml").write_text("[workspace]\n")
    return worktree


def bash(command: str, cwd: Path) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


@pytest.mark.parametrize(
    "command", ["pixi install", "pixi add numpy", "cd . && pixi lock", "pixi -v install", "pixi run python x.py"]
)
def test_pixi_blocks_root_workspace_of_a_worktree(pixi_worktree, command):
    assert run("guard_worktree_pixi.py", bash(command, pixi_worktree)) == 2


@pytest.mark.parametrize(
    ("command", "where"),
    [
        ("pixi list", "."),
        ("pixi install", "analysis/bench_v1"),  # task-local workspace
        ("cd analysis/bench_v1 && pixi install", "."),
        ('gh pr create --body "run pixi install in main"', "."),  # quoted text
    ],
)
def test_pixi_allows(pixi_worktree, command, where):
    assert run("guard_worktree_pixi.py", bash(command, pixi_worktree / where)) == 0


def test_pixi_allows_running_on_the_main_checkouts_environment_as_is(repo, pixi_worktree):
    main, _ = repo
    command = f"pixi run --manifest-path {main}/pixi.toml --as-is python x.py"
    assert run("guard_worktree_pixi.py", bash(command, pixi_worktree)) == 0
    command = f"pixi run -e gpu --manifest-path {main}/pixi.toml --as-is python x.py"  # an option's value is no task
    assert run("guard_worktree_pixi.py", bash(command, pixi_worktree)) == 0
    lock_checkout = main.parent / f"{main.name}-lock"  # where a task changes the environment
    assert (
        run("guard_worktree_pixi.py", bash(f"pixi lock --manifest-path {lock_checkout}/pixi.toml", pixi_worktree)) == 0
    )


@pytest.mark.parametrize(
    "call",
    [
        "run --manifest-path {main}/pixi.toml python x.py",
        "run --manifest-path {main}/pixi.toml python x.py --as-is",  # after the task, the flag is the task's
        "install --manifest-path {main}/pixi.toml",
        "shell-hook -m {main}",
    ],
)
def test_pixi_blocks_main_checkouts_environment_unless_as_is(repo, pixi_worktree, call):
    main, _ = repo
    assert run("guard_worktree_pixi.py", bash("pixi " + call.format(main=main), pixi_worktree)) == 2


@pytest.mark.parametrize(
    "line",
    [
        "pixi run python scripts/a.py",
        "srun -n1 pixi run python a.py",
        "pixi install",
        "pixi \\\n    run python a.py",  # continued line
        "pixi run --manifest-path ../../../pixi.toml python a.py",  # resolves against the job's directory
        'pixi run python a.py && pixi run --manifest-path "$MAIN/pixi.toml" python b.py',  # each call checked
        "pixi update",
        'ROOT=$(git rev-parse --show-toplevel); pixi run --manifest-path "$ROOT/pixi.toml" python a.py',
        'pixi run python a.py  # TODO: --manifest-path "$MAIN/pixi.toml"',
        'echo "starting # job"; pixi run python a.py',  # a quoted hash is no comment
        'pixi run python a.py --manifest-path "$MAIN/pixi.toml"',  # after the task, the flag is the task's
        'pixi run --manifest-path "$MAIN/pixi.toml" python a.py',  # without --as-is it may install into main
        'pixi run --manifest-path "$MAIN/pixi.toml" python a.py --as-is',  # the task's flag, not pixi's
    ],
)
def test_task_paths_blocks_job_scripts_running_pixi_on_the_worktree(pixi_worktree, line):
    job = pixi_worktree / "analysis" / "t_v1" / "scripts" / "run.sh"
    assert run("guard_task_paths.py", write(job, f"#!/bin/bash\n{line}\n")) == 2


@pytest.mark.parametrize(
    ("rel", "line"),
    [
        ("analysis/t_v1/scripts/run.sh", 'pixi run --manifest-path "$MAIN/pixi.toml" --as-is python scripts/a.py'),
        ("analysis/t_v1/scripts/run.sh", "pixi run --as-is --manifest-path=${MAIN}/pixi.toml python scripts/a.py"),
        ("analysis/t_v1/scripts/run.sh", 'pixi run -e gpu --manifest-path "$MAIN/pixi.toml" --as-is python a.py'),
        ("analysis/t_v1/scripts/run.sh", "# not pixi run python a.py, see the README"),
        ("analysis/bench_v1/run.sh", "pixi run python a.py"),  # task-local workspace
        ("analysis/t_v1/scripts/run.py", 'print("pixi run python a.py")'),  # not a job script
    ],
)
def test_task_paths_allows_job_scripts(pixi_worktree, rel, line):
    assert run("guard_task_paths.py", write(pixi_worktree / rel, f"#!/bin/bash\n{line}\n")) == 0


@pytest.fixture
def pixi_main(repo):
    """The main checkout, with the root manifest and a task-local one."""
    main, _ = repo
    (main / "pixi.toml").write_text('[pypi-dependencies]\nmyproject = { path = ".", editable = true }\n')
    (main / "analysis" / "bench_v1").mkdir()
    (main / "analysis" / "bench_v1" / "pixi.toml").write_text("[workspace]\n")
    return main


@pytest.mark.parametrize(
    ("command", "where"),
    [
        ("pixi install", "."),
        ("pixi install --locked -e gpu", "."),
        ("pixi lock", "."),
        ("pixi run python x.py", "."),  # installs first when the lock is ahead
        ("pixi add numpy", "analysis/topic"),  # the nearest manifest is main's
        ("cd analysis/bench_v1 && cd ../.. && pixi install", "."),
        ('cd "$TASK" && pixi install', "."),  # where it runs is only known at run time
        ("(cd analysis/bench_v1 && pixi install); pixi install", "."),  # the subshell's cd ends with it
    ],
)
def test_pixi_blocks_installing_the_main_checkout_from_it(pixi_main, command, where):
    assert run("guard_worktree_pixi.py", bash(command, pixi_main / where)) == 2


def test_pixi_allows_in_the_main_checkout(pixi_main, unadopted_repo, git):
    assert run("guard_worktree_pixi.py", bash("pixi run --as-is python x.py", pixi_main)) == 0
    assert run("guard_worktree_pixi.py", bash("pixi list", pixi_main)) == 0
    assert run("guard_worktree_pixi.py", bash("pixi install", pixi_main / "analysis" / "bench_v1")) == 0
    assert run("guard_worktree_pixi.py", bash("cd analysis/bench_v1 && pixi install", pixi_main)) == 0
    lock_checkout = pixi_main.parent / f"{pixi_main.name}-lock"  # where a task changes the environment
    git("worktree", "add", "--detach", str(lock_checkout), cwd=pixi_main)
    (lock_checkout / "pixi.toml").write_text((pixi_main / "pixi.toml").read_text())
    assert run("guard_worktree_pixi.py", bash(f"pixi install -m {lock_checkout}/pixi.toml", pixi_main)) == 0
    assert run("guard_worktree_pixi.py", bash("pixi install --frozen", lock_checkout)) == 0
    assert run("guard_worktree_pixi.py", bash(f"cd {lock_checkout} && pixi install --frozen", pixi_main)) == 0
    assert run("guard_worktree_pixi.py", bash("pixi install", unadopted_repo[0])) == 0


TEMPLATE_README = (Path(__file__).parents[1] / "src" / "analysis_workflow" / "task_template" / "README.md").read_text()


def readme(title: str = "demo_v1") -> str:
    return TEMPLATE_README.replace(TEMPLATE_README.splitlines()[0], f"# {title}", 1)


def test_layout_allows_the_template_readme_and_its_files(repo):
    _, worktree = repo
    task = worktree / "analysis" / "topic" / "demo_v1"
    for rel, content in [
        ("README.md", readme()),
        ("inputs.yaml", "[]\n"),  # written by the declare-inputs skill
        ("scripts/01_step.py", "x = 1"),
        ("notebooks/01_step.ipynb", "{}"),
        ("results/a.csv", "a"),
        ("pixi.toml", "[workspace]\n"),  # a task-local environment
        ("outputs/model_v1/config.json", "{}"),  # a versioned folder inside the task
        ("workflow/Snakefile", "rule all:"),  # a workflow engine's files
        ("workflow/profiles/default/config.yaml", "jobs: 1"),
    ]:
        assert run("guard_task_layout.py", write(task / rel, content)) == 0, rel


@pytest.mark.parametrize(
    "content",
    [
        readme("other_v1"),  # title is not the directory's name
        readme().replace("## Jobs", "## Notes"),  # a section renamed
        readme().replace("## Jobs\n", ""),  # a section dropped
        readme() + "\n## Notes\n",  # a section added
        readme().replace("## Write-back\n", "## Write-back\n\n### Working object\n"),  # a subheading
        readme().replace("## Write-back\n", "## Inputs\n\n## Write-back\n"),  # a section the template dropped
    ],
)
def test_layout_blocks_a_readme_off_the_template(repo, content):
    _, worktree = repo
    assert run("guard_task_layout.py", write(worktree / "analysis" / "topic" / "demo_v1" / "README.md", content)) == 2


def test_layout_checks_the_readme_an_edit_would_leave(repo):
    _, worktree = repo
    path = worktree / "analysis" / "topic" / "demo_v1" / "README.md"
    path.write_text(readme())
    edit = {"tool_name": "Edit", "tool_input": {"file_path": str(path), "old_string": "## Jobs", "new_string": ""}}
    assert run("guard_task_layout.py", edit) == 2
    edit["tool_input"] |= {"old_string": "None.", "new_string": "None.", "replace_all": True}
    assert run("guard_task_layout.py", edit) == 0


@pytest.mark.parametrize("rel", ["HANDOFF.md", "plan.md", "slurm/run.sh", "_common.py"])
def test_layout_blocks_files_outside_the_task_layout(repo, rel):
    _, worktree = repo
    assert run("guard_task_layout.py", write(worktree / "analysis" / "topic" / "demo_v1" / rel, "x")) == 2


@pytest.mark.parametrize("rel", ["analysis/topic/README.md", "analysis/topic/notes.ipynb", "analysis/v8/README.md"])
def test_layout_ignores_files_outside_task_directories(repo, rel):
    _, worktree = repo
    assert run("guard_task_layout.py", write(worktree / rel, "# anything\n## Free form\n")) == 0


@pytest.mark.parametrize(("rel", "code"), [("scripts/01_step.py", 0), ("HANDOFF.md", 2)])
def test_layout_passes_over_a_topic_named_like_a_task(repo, rel, code):
    _, worktree = repo
    assert run("guard_task_layout.py", write(worktree / "analysis" / "cohort_v1" / "demo_v1" / rel, "x")) == code


def stop(cwd: Path, active: bool = False) -> int:
    return run("guard_task_layout.py", {"hook_event_name": "Stop", "cwd": str(cwd), "stop_hook_active": active})


def test_layout_at_stop_checks_files_made_from_the_shell(repo):
    _, worktree = repo
    task = worktree / "analysis" / "topic" / "demo_v1"
    assert stop(worktree) == 0  # nothing changed
    (task / "README.md").write_text(readme())
    (task / "scripts").mkdir()
    (task / "scripts" / "01_step.py").write_text("x = 1")
    assert stop(worktree) == 0
    (task / "slurm").mkdir()
    (task / "slurm" / "run.sh").write_text("x")
    assert stop(worktree) == 2
    assert stop(worktree, active=True) == 0  # the agent tried once; let it stop


def test_layout_at_stop_checks_the_readme_of_a_changed_task(repo):
    _, worktree = repo
    (worktree / "analysis" / "topic" / "demo_v1" / "results").mkdir()
    (worktree / "analysis" / "topic" / "demo_v1" / "results" / "a.csv").write_text("a")
    assert stop(worktree) == 2  # the fixture's README is a bare title
    (worktree / "analysis" / "topic" / "demo_v1" / "README.md").write_text(readme())
    assert stop(worktree) == 0


def test_layout_at_stop_checks_what_the_branch_committed(repo, git):
    _, worktree = repo
    task = worktree / "analysis" / "topic" / "demo_v1"
    (task / "README.md").write_text(readme())
    (task / "HANDOFF.md").write_text("x")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "readme", cwd=worktree)
    git("add", ".", cwd=worktree)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "handoff", cwd=worktree)
    assert stop(worktree) == 2
    git("rm", "-q", "analysis/topic/demo_v1/HANDOFF.md", cwd=worktree)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "drop", cwd=worktree)
    assert stop(worktree) == 0


def test_layout_at_stop_notices_a_deleted_readme(repo):
    _, worktree = repo
    (worktree / "analysis" / "topic" / "demo_v1" / "README.md").unlink()
    assert stop(worktree) == 2


def test_layout_at_stop_allows_a_renamed_task(repo, git):
    _, worktree = repo
    git("mv", "analysis/topic/demo_v1", "analysis/topic/renamed_v1", cwd=worktree)
    (worktree / "analysis" / "topic" / "renamed_v1" / "README.md").write_text(readme("renamed_v1"))
    assert stop(worktree) == 0


def test_layout_ignores_an_analysis_dir_above_the_checkout(repo_under_analysis):
    _, worktree = repo_under_analysis
    assert run("guard_task_layout.py", write(worktree / "src" / "package_v1" / "config.json", "{}")) == 0


def test_guards_ignore_repos_that_have_not_adopted_the_plugin(unadopted_repo):
    _, worktree = unadopted_repo
    (worktree / "pixi.toml").write_text('[pypi-dependencies]\nother = { path = ".", editable = true }\n')
    assert run("guard_task_paths.py", write(worktree / "analysis" / "t_v1" / "run.py", 'OUT = "/tmp/run1"')) == 0
    assert run("guard_task_layout.py", write(worktree / "analysis" / "t_v1" / "HANDOFF.md", "x")) == 0
    assert run("guard_worktree_pixi.py", bash("pixi install", worktree)) == 0


def session_start(cwd: Path, session_id: str = "", **env: str) -> str:
    payload = json.dumps({"hook_event_name": "SessionStart", "cwd": str(cwd), "session_id": session_id})
    environ = {k: v for k, v in os.environ.items() if k != "CLAUDE_ENV_FILE"} | env
    return subprocess.run(
        [sys.executable, HOOKS / "session_start.py"],
        input=payload,
        capture_output=True,
        text=True,
        check=True,
        env=environ,
    ).stdout


def test_session_start_prints_the_rules_only_in_an_adopted_repo(repo, unadopted_repo, tmp_path):
    main, worktree = repo
    rules = (HOOKS / "session_context.md").read_text()
    assert session_start(main).startswith(rules)
    assert session_start(worktree / "analysis").startswith(rules)
    assert session_start(unadopted_repo[0]) == session_start(tmp_path) == ""


def test_session_start_lists_the_default_deliverables_when_set(repo):
    main, _ = repo
    line = "Default deliverables, from the plugin settings: a figure."
    assert line in session_start(main, CLAUDE_PLUGIN_OPTION_DELIVERABLES="a figure")
    assert "Default deliverables" not in session_start(main, CLAUDE_PLUGIN_OPTION_DELIVERABLES="")


@pytest.fixture
def fake_pixi(repo, tmp_path):
    """A `pixi` whose `shell-hook --json` activates ``prefix``; the main checkout has a manifest."""
    main, worktree = repo
    (main / "pixi.toml").write_text("[workspace]\n")
    (worktree / "src").mkdir()
    prefix = tmp_path / "env"
    prefix.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    variables = {
        "CONDA_PREFIX": str(prefix),
        "PATH": f"{prefix}/bin:/usr/bin",
        "WITH_QUOTE": "it's",
        "PYTHONPATH": "/act",
    }
    pixi = bin_dir / "pixi"
    pixi.write_text(f"#!{sys.executable}\nprint({json.dumps(json.dumps({'environment_variables': variables}))})\n")
    pixi.chmod(0o755)
    return {"PATH": f"{bin_dir}:{os.environ['PATH']}"}, prefix


def sourced(env_file: Path, name: str) -> str:
    return subprocess.run(
        ["bash", "-c", f'source "{env_file}"; printf %s "${name}"'], capture_output=True, text=True, check=True
    ).stdout


def test_session_start_activates_the_main_environment(repo, fake_pixi, tmp_path):
    main, worktree = repo
    path, prefix = fake_pixi
    env_file = tmp_path / "env.sh"
    env_file.write_text("export OTHER_HOOK=1\n")
    for _ in range(2):  # startup, then resume or compaction
        out = session_start(worktree, CLAUDE_ENV_FILE=str(env_file), **path)
    assert f"runs on `{prefix}`" in out
    text = env_file.read_text()
    assert text.count("OTHER_HOOK") == text.count("analysis-workflow: main environment") == 1
    assert sourced(env_file, "CONDA_PREFIX") == str(prefix)
    assert sourced(env_file, "WITH_QUOTE") == "it's"
    assert sourced(env_file, "PYTHONPATH") == f"{worktree / 'src'}{os.pathsep}/act"  # activation's value kept

    main_env = tmp_path / "main.sh"
    session_start(main, CLAUDE_ENV_FILE=str(main_env), **path)
    assert sourced(main_env, "PYTHONPATH") == "/act"


def test_session_start_without_an_installed_environment(repo, fake_pixi, tmp_path):
    _, worktree = repo
    path, prefix = fake_pixi
    env_file = tmp_path / "env.sh"
    env_file.write_text("export OTHER_HOOK=1\n")
    session_start(worktree, CLAUDE_ENV_FILE=str(env_file), **path)
    prefix.rmdir()  # removed before a resume or compaction reruns the hook
    assert "No environment is active" in session_start(worktree, CLAUDE_ENV_FILE=str(env_file), **path)
    assert env_file.read_text() == "export OTHER_HOOK=1\n"
    fresh = tmp_path / "fresh.sh"
    session_start(worktree, CLAUDE_ENV_FILE=str(fresh), **path)
    assert not fresh.exists()
    assert "No environment is active" in session_start(worktree, **path)  # no CLAUDE_ENV_FILE


@pytest.mark.parametrize(
    "command",
    [
        "cp -a {wt}/analysis/topic/demo_v1/outputs/x.zarr {main}/data/ds/processed/working/x.zarr",
        "cd /tmp && rsync -a outputs/x.zarr {main}/data/ds/processed/",
        "mv -t {main}/data/ds/processed/stores a.zarr b.zarr",
        "rsync -r -t outputs/x.zarr {main}/data/ds/processed/x.zarr",  # to rsync, -t keeps times
        "cp -r outputs/x.zarr data/ds/processed/working/",  # relative to the worktree
    ],
)
def test_shared_writes_blocks_shell_copies_into_processed(repo, command):
    main, worktree = repo
    assert run("guard_shared_writes.py", bash(command.format(main=main, wt=worktree), worktree)) == 2


def test_shared_writes_blocks_a_relative_copy_from_inside_processed(repo):
    main, _ = repo
    inside = main / "data" / "ds" / "processed" / "working"
    inside.mkdir(parents=True)
    assert run("guard_shared_writes.py", bash("cp -r /tmp/result.zarr .", inside)) == 2


@pytest.mark.parametrize(
    "command",
    [
        "cp -a {main}/data/ds/processed/working/x.zarr {main}/analysis/topic/demo_v1/outputs/",  # out of it
        "cp counts.h5ad {main}/data/ds/raw/",  # data from outside the repo
        "cp markers.csv {main}/data/ds/resources/",
        'gh pr create --body "then cp x {main}/data/ds/processed/working/"',  # quoted text
        'cp x.zarr "$DEST/data/ds/processed/"',  # known only at run time
        "ls {main}/data/ds/processed/",
    ],
)
def test_shared_writes_allows(repo, command):
    main, worktree = repo
    assert run("guard_shared_writes.py", bash(command.format(main=main), worktree)) == 0


def test_shared_writes_ignores_repos_that_have_not_adopted_the_plugin(unadopted_repo):
    main, worktree = unadopted_repo
    assert run("guard_shared_writes.py", bash(f"cp x.zarr {main}/data/ds/processed/", worktree)) == 0


@pytest.fixture
def plugin_data(tmp_path, monkeypatch):
    """The plugin's data directory, where the guards lifted for a session are recorded."""
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "plugin-data"))
    return tmp_path / "plugin-data"


@pytest.fixture
def refused(repo, pixi_worktree):
    """For each guard, by the name the human types: its hook and a call it refuses."""
    main, worktree = repo
    return {
        "layout": ("guard_task_layout.py", write(worktree / "analysis" / "topic" / "demo_v1" / "HANDOFF.md", "x")),
        "paths": ("guard_task_paths.py", write(worktree / "analysis" / "t_v1" / "run.py", 'OUT = "/tmp/run1"')),
        "pixi": ("guard_worktree_pixi.py", bash("pixi install", worktree)),
        "shared-writes": ("guard_shared_writes.py", bash(f"cp x.zarr {main}/data/ds/processed/", worktree)),
    }


def agy(hook: str, event: str, cwd: Path, name: str = "", **args) -> dict:
    """Antigravity's payload in, its decision out; it ignores a hook that exits non-zero or prints no JSON."""
    payload = {"hookEventName": event, "cwd": str(cwd), "conversationId": "s1"}
    payload |= {"toolCall": {"name": name, "args": args}} if name else {"continuationActive": False}
    done = result(hook, payload)
    assert (done.returncode, done.stderr) == (0, "")
    return json.loads(done.stdout)


@pytest.mark.parametrize("guard", ["layout", "paths", "pixi", "shared-writes"])
def test_agy_is_refused_what_claude_is(refused, plugin_data, repo, guard):
    _, worktree = repo
    hook, call = refused[guard]
    given = call["tool_input"]
    if "command" in given:
        calls = [("run_command", {"CommandLine": given["command"]})]
    else:
        relative = str(Path(given["file_path"]).relative_to(worktree))
        calls = [
            ("write_file", {"Path": given["file_path"], "Content": given["content"]}),
            ("write_file", {"Path": relative, "Content": given["content"]}),
            ("write_to_file", {"TargetFile": given["file_path"], "CodeContent": given["content"]}),
            ("edit_file", {"Path": given["file_path"], "Target": "y", "Replacement": given["content"]}),
        ]
    allow(guard, worktree)  # lifts it for Claude's session only
    for name, args in calls:
        answer = agy(hook, "PreToolUse", worktree, name, **args)
        assert answer["decision"] == "deny", (name, args)
        assert "cannot be lifted in Antigravity" in answer["reason"]


def test_agy_is_allowed_what_claude_is(repo, pixi_worktree):
    _, worktree = repo
    script = worktree / "analysis" / "topic" / "demo_v1" / "scripts" / "01_step.py"
    for hook in ("guard_task_layout.py", "guard_task_paths.py"):
        assert agy(hook, "PreToolUse", worktree, "write_file", Path=str(script), Content="x = 1") == {}
    for hook in ("guard_worktree_pixi.py", "guard_shared_writes.py"):
        assert agy(hook, "PreToolUse", worktree, "run_command", CommandLine="cp a b; pixi list") == {}


def test_agy_command_runs_in_its_own_directory(pixi_worktree):
    call = {"name": "run_command", "CommandLine": "pixi install"}
    assert agy("guard_worktree_pixi.py", "PreToolUse", pixi_worktree, **call)["decision"] == "deny"
    assert agy("guard_worktree_pixi.py", "PreToolUse", pixi_worktree, Cwd="analysis/bench_v1", **call) == {}
    elsewhere = pixi_worktree.parents[3]
    assert agy("guard_worktree_pixi.py", "PreToolUse", elsewhere, Cwd=str(pixi_worktree), **call)["decision"] == "deny"


def test_agy_layout_checks_the_readme_an_edit_would_leave(repo):
    _, worktree = repo
    path = worktree / "analysis" / "topic" / "demo_v1" / "README.md"
    path.write_text(readme())
    edit = {"name": "edit_file", "Path": str(path)}
    layout = "guard_task_layout.py"
    assert agy(layout, "PreToolUse", worktree, Target="## Jobs", Replacement="", **edit)["decision"] == "deny"
    assert agy(layout, "PreToolUse", worktree, Target="None.", Replacement="None.", **edit) == {}


def test_agy_is_kept_working_at_stop_once(repo):
    _, worktree = repo
    assert agy("guard_task_layout.py", "Stop", worktree) == {}
    (worktree / "analysis" / "topic" / "demo_v1" / "HANDOFF.md").write_text("x")
    answer = agy("guard_task_layout.py", "Stop", worktree)
    assert answer["decision"] == "continue" and "HANDOFF.md" in answer["reason"]
    again = {"hookEventName": "Stop", "cwd": str(worktree), "continuationActive": True}
    assert json.loads(result("guard_task_layout.py", again).stdout) == {}


def allow(guard: str, cwd: Path, command: str = "analysis-workflow:allow") -> subprocess.CompletedProcess:
    """The human types `/<command> <guard>` in session `s1`."""
    payload = {"hook_event_name": "UserPromptExpansion", "command_name": command, "command_args": guard}
    return result("allow_exception.py", payload | {"cwd": str(cwd), "session_id": "s1"})


@pytest.mark.parametrize("guard", ["layout", "paths", "pixi", "shared-writes"])
def test_a_guard_is_lifted_only_by_name_and_only_for_the_session(repo, refused, plugin_data, guard):
    _, worktree = repo
    hook, call = refused[guard]
    blocked = result(hook, call | {"session_id": "s1"})
    assert blocked.returncode == 2
    assert f"`/analysis-workflow:allow {guard}`" in blocked.stderr

    allow(next(name for name in refused if name != guard), worktree)
    assert run(hook, call | {"session_id": "s1"}) == 2  # another guard was lifted

    assert f"`{guard}` guard" in allow(guard, worktree).stdout
    assert run(hook, call | {"session_id": "s1"}) == 0
    assert run(hook, call | {"session_id": "s2"}) == 2  # another session
    assert run(hook, call) == 2


def test_installing_the_main_checkout_is_allowed_only_for_a_session_the_human_allowed(pixi_main, plugin_data):
    call = bash("pixi install", pixi_main) | {"session_id": "s1"}
    blocked = result("guard_worktree_pixi.py", call)
    assert blocked.returncode == 2 and "`/analysis-workflow:allow pixi`" in blocked.stderr
    allow("pixi", pixi_main)
    assert run("guard_worktree_pixi.py", call) == 0
    assert run("guard_worktree_pixi.py", call | {"session_id": "s2"}) == 2


def test_layout_at_stop_is_lifted_with_the_guard(repo, plugin_data):
    _, worktree = repo
    (worktree / "analysis" / "topic" / "demo_v1" / "HANDOFF.md").write_text("x")
    at_stop = {"hook_event_name": "Stop", "cwd": str(worktree), "session_id": "s1"}
    assert run("guard_task_layout.py", at_stop) == 2
    allow("layout", worktree)
    assert run("guard_task_layout.py", at_stop) == 0


def test_allow_takes_a_known_guard_from_its_own_command_in_an_adopted_repo(repo, unadopted_repo, refused, plugin_data):
    _, worktree = repo
    reason = f"analysis-workflow: no guard named `nonsense`; one of {', '.join(refused)}."
    assert json.loads(allow("nonsense", worktree).stdout) == {"decision": "block", "reason": reason}
    assert allow("1m /analysis-workflow:allow layout", worktree, command="loop").stdout == ""
    assert allow("layout", unadopted_repo[1]).stdout == ""
    assert not plugin_data.exists()

    for guard in ("layout", "pixi", "layout"):
        allow(guard, worktree)
    assert (plugin_data / "exceptions" / "s1").read_text() == "layout\npixi\n"


def test_allow_refuses_when_it_cannot_record_the_guard(repo, monkeypatch):
    monkeypatch.delenv("CLAUDE_PLUGIN_DATA", raising=False)
    assert json.loads(allow("layout", repo[1]).stdout)["decision"] == "block"


def test_session_start_lists_the_guards_lifted_for_the_session(repo, plugin_data):
    _, worktree = repo
    line = "Lifted by the human for this session: the guard(s) layout."
    assert line not in session_start(worktree, session_id="s1")
    allow("layout", worktree)
    assert line in session_start(worktree, session_id="s1")
    assert line not in session_start(worktree, session_id="s2")
