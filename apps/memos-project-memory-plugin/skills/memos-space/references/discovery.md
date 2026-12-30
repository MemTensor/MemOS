# Find and preview Spaces

```sh
memos space list --scope account
memos space list --scope project
```

`--scope` is the only business option, accepting `account` or `project`; default is `account`.

- `account`: discover cloud Spaces for the configured key, including candidates for new bindings. The server calls `/list/space`; project identity is not required.
- `project`: inspect this directory's bindings, memory location, or unbind candidates. The server resolves the project from host-provided identity and reads local SQLite only. ChatGPT results cover only the current sidebar project. Other results combine Agents sharing a directory. Space IDs are deduplicated and existing nonempty cached names take precedence.

Do not supply project paths, Agent IDs, or context, or read the database/key. A tool's temporary cwd change does not change the host project. Invalid identity or unresolved project returns `CONTEXT_MISSING`; do not guess from the latest session or switch query scope.

## Results

Top-level `scope` identifies the actual source.

Account queries preserve raw cloud responses in `data`. Show real names, full IDs, pagination, and coverage. A successful complete account query refreshes names and access for the current connection. Spaces missing from this complete list or explicitly marked `access_status=denied` lose their local bindings across all projects and Agents on that connection. A failed or incomplete query preserves bindings. Restoring access does not restore a previous binding automatically.

Project `data` has `root` and `spaces`, each with `spaceId` and cached `name`. `FOUND` means bindings exist; `EMPTY` means none for this directory. For an empty name, show that it is not cached alongside the full ID rather than guessing from an account name. Project queries do not contact the cloud. Report any notice about conflicting legacy associations before offering changes. Resolve the concrete project directory from the host, whether it calls it a project, workspace, or folder.

Invalid scope returns `INVALID_INPUT`. Treat service, network, and authentication failures as errors without switching sources or reporting empty bindings.

## Preview a Space

```sh
memos space show '<Space ID or exact name>'
```

The query uses the configured Key and works before a Space is bound. A full ID takes precedence over an exact name. `AMBIGUOUS` returns candidates with names and full IDs. Use `space show` with a candidate's ID to compare its background, Topic titles, and update times when names alone are insufficient. Let the user select a target before binding.

`FOUND` includes the Space's background and instructions, Topic count, a preview of up to ten Topics, and whether it is bound on this device or in the current project. The current-project result is unknown outside an Agent project context. `observedUserIds` contains only writer IDs visible in the preview. Use those IDs as reported. An empty list gives no evidence about who wrote the project's memory. Use the Space's background and Topic text to describe the candidate.

A failed read is distinct from an empty Space. Report `NOT_FOUND`, access failures, or incomplete data as returned. Previewing a Space leaves the current bindings intact.

## Selection

For a missing bind target, query account scope or look up a known exact name. Preview candidate Spaces if it helps the user identify the intended one. Exclude explicitly denied entries. Use an already supplied full ID directly for an explicit bind request.

For a missing unbind target, query project scope. Stop for no bindings, use a sole binding directly, or show multiple candidates for selection. Account results are not unbind candidates.

Map replies to the previously displayed IDs. On a new turn, recheck root and targets with project scope. Reordering does not change old numbering; “all” covers only verified, displayed bindings. Clarify again if the directory changed or the mapping was lost.

Queries, display, and selection alone do not bind, unbind, or upload anything.
