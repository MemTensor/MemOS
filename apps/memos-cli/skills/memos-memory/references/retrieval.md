# Retrieval and browsing: search / list

## Choose the entry point

| Known information or goal | Operation |
|---|---|
| A question needing relevant history | `search` |
| Browse records in a scope or topic | `list` |
| A Topic or Memory ID needing details | `show`; see [provenance.md](provenance.md) |
| A source conversation ID needing original wording | `messages`; see [provenance.md](provenance.md) |

Identify the information gap. Use injected records if sufficient. An overview alone does not establish specific API agreements or decisions. Similar projects' experience, explicit preferences, and progress records can also help; check their applicability.

## Commands and input

These business arguments exclude identities automatically supplied by the host.

```sh
memos search 'Release retries: which errors are allowed, and what supports that decision?'
memos search --query 'API timeout conventions and applicable versions in this project'
memos list
memos list --topic-id '<Topic ID from results>' --type decision
```

- `search` requires a query. Bound projects search personal memory and project memory from all bound Spaces in one cloud request. Ordinary unbound projects and independent terminals search personal memory only. Sessions that lost their final Space through revocation must stop retrieval, even after a new binding or connection change. Extended project search filters are not implemented; do not invent filter or Space arguments.
- Topic-entry `list` requires both `--topic-id` and `--type` (`decision`, `experience`, `timeline`). The server verifies the Topic belongs to the bindings captured when the request was accepted; missing or unrelated Topics fail without changing scope.
- Without topic arguments, bound projects list topics across all currently bound Spaces, ordered by Space ID and paginated as one list. Each topic retains its `space_id`. The CLI does not scan other account Spaces or accept a Space selector. Ordinary unbound projects and independent terminals retain personal-memory lists.
- Project lists use a binding snapshot. A change to the relevant binding or cloud connection invalidates pending results. Never retry a failed project read as a personal query.
- Project pagination defaults to `page=1`, `size=10`, maximum `size=50`. Use `--page` and `--size` for both topics and entries. Personal-only preference/tool-memory flags are rejected for project lists; personal pagination retains its existing cloud defaults.
- Use `--format json` when passing returned IDs onward. A page is not a full inventory; follow `total`, `current`, `size`, and `pages`. Project errors and expired contexts do not fall back to personal memory.

## Construct queries

Retain distinguishing objects, conditions, versions, times, and negation. Rewrite queries or separate independent gaps when useful without adding unsupported assumptions.

| Situation | Useful query | Avoid |
|---|---|---|
| Why only some errors are retried | Release retry policy: eligible errors, exclusions, decision evidence | An overly broad request for the best retry solution |
| A convention for a specific version | Keep version and environment, then ask the rule | Removing the version and applying old experience directly |
| Only the compatibility rationale is missing | Ask specifically for that rationale | Repeating an entire answered question |

Do not require or prohibit copying user wording verbatim. Express the actual gap. Automatic per-turn retrieval uses the current user input; proactive follow-up queries can target new gaps.

## Read and follow up

1. Distinguish success, empty results, and failure. Failure is not evidence of absent records. Bound-project `data.content` combines nonempty personal and project groups under their original labels. Personal entries retain content and `memory_id`; project entries retain available IDs and source conversations. A personal hit is not automatically a confirmed current-project decision.
2. Check object, environment, and time. Proposals, implementation records, and final decisions may coexist.
3. Preserve original IDs, provenance, and times. Do not generate missing IDs from titles or summaries.
4. Use sufficient snippets directly. Read `show` or `messages` for exact values, complete conditions, quotations, or conflicts.
5. Adjust the query only for a remaining explicit gap; avoid equivalent repeat searches.

## Coverage and stopping

- Top-K search returns relevant candidates, not a complete inventory.
- A first page may suffice for an overview. For all records, follow totals, pages, or cursors through the requested scope; disclose incomplete coverage.
- Preserve each Space's provenance; matching topic names across projects do not identify the same object.
- Stop with sufficient applicable evidence. If results remain insufficient and no useful new query exists, explain the gap instead of inventing conclusions or retrying indefinitely.

## Output and errors

State necessary conditions and provenance for historical conclusions. Lists should retain titles, types, and traceable IDs without dumping all metadata.

- No matching result is different from no historical discussion.
- A page's contents are different from the entire Space's contents.
- Expired context requires fresh host-provided execution context, not restored historical identifiers.
- Report service or permission failure. Configuration troubleshooting belongs to its own domain; do not change bindings yourself.
