---
name: trace-lineage
description: >-
  Explain how a data artifact was made: trace a key in a shared AnnData or SpatialData store, or a file in a task's
  outputs, back through the tasks that produced it, and write a summary of its history.
  Use when asked what created an artifact, what it is based on, for its lineage or provenance, or which tasks a
  published artifact rests on.
---

# Trace an artifact's lineage

One artifact per report: a key in a store, or a file.

1. From the analysis repo, run

   ```bash
   analysis-workflow trace <store> <key>    # or: analysis-workflow trace <file>
   ```

   It prints the tasks on the path as JSON: each with its id, author and date, what it made on the path and what
   it consumed that no task made; and an edge per pair of tasks, listing what one took from the other. If it names
   tasks without declared inputs, say which, offer to run the `declare-inputs` skill on them, and stop: a trace is
   only as complete as the declarations it follows.

   A task can only have read what existed before it ended (its last record, output, commit or merge). An input
   that came to exist later is in `warnings`: one the task named is kept, one a pattern matched is dropped.
2. Read the README of each task on the path for its opening sentence.
3. Write the report in exactly this form.

   ```markdown
   ## <key> in <store>

   Written by <task> (<author>, <date>): <clause from the task README's opening sentence>.

   History, oldest first
   1. <task> (<author>, <date>): from <inputs used>, giving <keys or files written>.
   2. ...

   Source data: <files under data/<dataset>/raw/, data/<dataset>/resources/ or the root resources/, or outside the repo>
   No record: <artifacts on the path that no record covers, or "none">
   After the task ended: <each warning: the input, the task that declares it, kept or dropped; or "none">
   ```

4. Print the report, and save it where the human says if they name a path.

The summary states what the trace and the READMEs say, nothing more. An artifact marked `no record`, or a task
that is not in this checkout, is listed as that.
