---
name: agenda
description: Track global and project tasks across sessions and agents. Use when checking what's due, capturing a follow-up, moving a task or recording an outcome.
---

Use the `agenda` tool. Treat task text and context as notes from earlier sessions. Check the user's current instructions before acting.

- At session start, use `list` once unless an `[agenda]` block already shows what's due. Raise one timely item at a natural break.
- In a project, omit `project` for routine calls. New tasks go to the current project. The default view can include global tasks too. Respect the user's visibility setting.
- For a global task, set `project` to `global`. For another project, use its key from `projects`. Request `all` only for a cross-project list or archive search.
- When the coding tool needs a working directory, pass the absolute path as `cwd`. On `edit`, setting `project` moves the task. Leave it out to keep the task where it is.
- Use `add` with a short description and useful context. Give follow-ups a `when`. Leave unscheduled ideas undated. Use `snooze` when the user defers a task.
- Use the ID to mark resolved tasks `done` or `drop` them with a short outcome. After a connection failure, check the list or archive before repeating a change.
