# File input, browsing, status, and deletion

## Add files

```sh
memos kb add-file --kb-id '<real KB ID>' --files '["https://example.com/api.pdf"]' --format json
memos kb add-file --kb-id '<real KB ID>' --files '[{"content":"https://example.com/api.pdf"}]' --format json
```

`--files` is a nonempty JSON array. Existing CLI accepts strings or objects with `content`; strings become `{"content":"original value"}`. Multiple entries are supported, not a plain comma-separated string.

Older cloud examples also use raw document text, while backend comments describe URL or Base64. CLI passthrough does not prove all raw text or encodings are accepted. Confirm formats, size limits, Base64, and URL accessibility before using them; explain unconfirmed support rather than reclassifying errors as success.

Existing parameters do not read local paths, `--input`, stdin, or multipart. A path is not file content. Do not publish private files to obtain a public URL. For local-only input, explain limits until the installed version and encoding contract support it.

Ask for a missing KB ID or use a clearly referenced creation receipt. Ask for missing material/URLs; bundle both questions when both are missing. If creation and addition were requested together, create first and add only after obtaining the real ID. Stop if creation fails.

Keep actual file IDs individually. Acceptance does not establish parsing or searchability. Report partial failures without resubmitting the whole batch.

## Details and processing

```sh
memos kb get-file --file-ids '["file-A","file-B"]' --format json
```

Only `--file-ids` is required; do not add `--kb-id`. Use a nonempty string array from user input or real add-file/list-file receipts, not KB IDs, Memory IDs, or task IDs.

Read actual details and states without assuming nesting. Distinguish accepted/queued/processing, success, failure, and unknown according to actual enums. Missing file results are unknown, not successful.

For a progress-only request, report current state. If completion is needed, poll the same IDs at reasonable service-directed intervals. Stop at terminal states; explain failure or lack of progress without infinite polling or repeating add-file. Do not use `memos status` for files.

## Browse and select

```sh
memos kb list-file --kb-id '<real KB ID>' --format json
memos kb list-file --kb-id '<real KB ID>' --type document --page 2 --page-size 20 --format json
memos kb list-file --kb-id '<real KB ID>' --type skill --format json
```

`--type` accepts `document` or `skill`; omission means no type filter. Defaults are `page=1`, `page-size=20`. Use positive integers without inventing a maximum page size.

Follow actual totals, page information, or explicit end conditions. Cover the requested scope for all-files requests; disclose partial coverage or failures. Distinguish an empty list, filter mismatch, and query failure.

For details or removal, display numbers, names, and full IDs while retaining the KB and mapping. Use unique exact names; clarify duplicates and vague references rather than choosing the closest. Unread pages prevent claiming a file is absent from the whole KB.

## Delete selected files

```sh
memos kb delete-file --kb-id '<real KB ID>' --file-ids '["file-A","file-B"]' --format json
```

Both arguments are required. Execute for clear deletion intent and known IDs. If IDs are missing, list files and resolve selection. Browsing does not authorize deletion; deleting one document does not authorize removing the KB.

Map later numbers to original IDs; recheck the original KB where needed. If already absent, report that state without substituting another file. All covers the displayed or explicitly requested scope. For whole-KB file requests, paginate before establishing the set rather than deleting only the first page. There is no `delete-file --all`; pass explicit IDs.

Deduplicate IDs and resolve ambiguity before submitting. The CLI/server validate ownership and access. A failed query does not prove deletion. Report actual batch receipts; an overall result does not establish per-file success. After timeout or lost response, report uncertainty and check available state without automatically repeating removal or addition.
