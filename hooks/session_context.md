This repository follows the analysis-workflow conventions. Load the `analysis-workflow` skill before writing
analysis code, outputs or data. Always:

1. One task = one session = one git worktree = one directory `analysis/<dataset>/<topic>/.../agent_<name>_vN/`
   (a port of older work: the lane the repo's `CONVENTIONS.md` gives it), made with `analysis-workflow new`. A new task directory needs a new session, started with
   `claude --worktree <name>` in the main checkout.
   Analysis only moves forward: earlier task directories are never edited, fixed or updated, but for the
   `declare-inputs` skill writing their `inputs.yaml`.
2. Every output path comes from `task_paths(__file__)` (package `analysis_workflow`); never a bare relative path.
3. Ask the human which working object (and which label keys) is current, never inferring it from a script or the
   newest file name, and set it in the task's `scripts/_common.py`; and agree what the task delivers (a default, if
   set, is listed below), recorded in its README.
4. Shared objects grow by addition only, and every write to shared storage sits in a `writes` block, which records
   in the store which task wrote what; a key changed with the human's approval is named in it
   (`writes(<store>, amends=[<keys>], approved="<who, when, where>")`). Such a write needs the human's sign-off first (for `commit_adata`, on its
   dry run) and never runs from a batch job.
5. A worktree, and every batch job submitted from it, runs on the main checkout's environment. Only the human
   installs it, in the main checkout, or a session the human allowed in its own window
   (`/analysis-workflow:allow pixi`). The line below says whether it is active in every Bash command. Batch jobs
   run `pixi run --manifest-path "$MAIN/pixi.toml" --as-is ...`.

A rule of these conventions is broken only with the human's explicit approval, and the exception is noted as the
repo's `CONVENTIONS.md` says. Only the human lifts a guard hook: pass on the command its refusal names.
