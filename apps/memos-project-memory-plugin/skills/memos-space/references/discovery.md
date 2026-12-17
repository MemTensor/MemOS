# Space query scope: space list

```sh
memos space list --scope account
memos space list --scope project
```

`--scope` is the only business option, accepting `account` or `project`; default is `account`.

- `account`: discover cloud Spaces for the configured key, including candidates for new bindings. The server calls `/list/space`; project identity is not required.
- `project`: inspect this directory's bindings, memory location, or unbind candidates. The server resolves the project from host-provided identity and reads local SQLite only. Results combine Agents for the directory, deduplicate Space IDs, and prefer existing nonempty cached names.

Do not supply project paths, Agent IDs, or context, or read the database/key. A tool's temporary cwd change does not change the host project. Invalid identity or unresolved project returns `CONTEXT_MISSING`; do not guess from the latest session or switch query scope.

## Results

Top-level `scope` identifies the actual source.

Account queries preserve raw cloud responses in `data`. Show real names, full IDs, pagination, and coverage. A successful complete account query refreshes names and access for the current connection. Spaces missing from this complete list or explicitly marked `access_status=denied` lose their local bindings across all projects and Agents on that connection. A failed or incomplete query preserves bindings. Restoring access does not restore a previous binding automatically.

Project `data` has `root` and `spaces`, each with `spaceId` and cached `name`. `FOUND` means bindings exist; `EMPTY` means none for this directory. For an empty name, show that it is not cached alongside the full ID rather than guessing from an account name. Project queries do not contact the cloud.

Invalid scope returns `INVALID_INPUT`. Treat service, network, and authentication failures as errors without switching sources or reporting empty bindings.

## Selection

For a missing bind target, query account scope and let the user select among accessible Spaces. Exclude explicitly denied entries. Use an already supplied full ID directly.

For a missing unbind target, query project scope. Stop for no bindings, use a sole binding directly, or show multiple candidates for selection. Account results are not unbind candidates.

Map replies to the previously displayed IDs. On a new turn, recheck root and targets with project scope. Reordering does not change old numbering; “all” covers only verified, displayed bindings. Clarify again if the directory changed or the mapping was lost.

Queries, display, and selection alone do not bind, unbind, or upload anything.
