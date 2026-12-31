# Knowledge-base lifecycle: creation and removal

## Create

```sh
memos kb create --name 'API documentation' --description 'Published API documents' --format json
```

`--name` is required; `--description` is optional. Ask for a missing name without also requiring a description or guessing from the project directory. A missing description alone must not delay execution. A reply supplying only the name continues the original request without another confirmation.

Keep the actual returned KB ID for later file operations. Older cloud Skills use `knowledgebase_id`; follow the real response nesting. If success lacks a usable ID, report that it is unconfirmed without guessing or creating again. Matching names do not prove the same KB.

If the user creates a named KB and then asks to add a document to it, reuse its trusted receipt ID when the reference is clear rather than asking them to retype it.

## Remove an entire KB

```sh
memos kb remove '<real KB ID>' --format json
```

KB ID is positional, not `--kb-id`. This targets the entire KB and its files. Use delete-file for a request to remove only a file; do not broaden it to whole-KB removal.

- Execute an explicit request to delete a known KB without repeating confirmation.
- Clarify vague cleanup requests and establish the specific KB and whole-KB scope; do not guess from names or project bindings.
- Without a trusted name-to-ID mapping, request the KB ID. list-file itself requires one and cannot discover unknown KBs.
- Do not claim KB removal unbinds Spaces, uninstalls Agents, or clears project memory.

## Results and errors

Report actual operations and IDs. Sending an HTTP request does not prove deletion. Exact response fields, completion timing, and cascading behavior need integration confirmation; do not invent status enums.

Explain authentication, permission, or input failures without switching accounts/default KBs or creating substitutes. Preserve receipts and unknown outcomes after timeouts or lost connections; do not resend automatically. These six commands provide no KB creation/removal recovery-query command, so do not invent polling routes.
