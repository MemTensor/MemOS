# Assistance: rerank / chat

| Goal | Operation |
|---|---|
| Reorder existing candidate text for a question | `rerank` |
| Explicitly request MemOS memory Q&A | `chat` |
| Find historical facts, entries, or quotations | `search/list/show/messages`, without default delegation to chat |

Answer directly when evidence suffices. Another model's answer does not replace original-source verification.

## rerank

```sh
memos rerank 'Which checks precede production releases?' 'Candidate A: verify migrations and rollback steps.' 'Candidate B: local editor colors.'
```

A query and at least one candidate are required. The plugin fixes the agreed reranker model; do not select or switch it.

1. Preserve candidate-to-ID and provenance mappings. Returned positions and scores are not Memory IDs.
2. Use only candidates within the valid task scope.
3. Interpret actual response ordering without guessing index fields; disclose lost mappings.
4. Ranking measures relevance to this query, not truth, freshness, or applicability.

Reranking expands no retrieval scope and does not save or delete records. If the service fails, reasoning from existing candidates may continue without claiming a completed service rerank.

## chat

```sh
memos chat 'Using available records, summarize unresolved questions in the release process.'
memos chat --query 'Why was this approach previously chosen?'
```

The plugin supplies session context. The integration design defaults to 9 memory and 9 preference hits; this does not cover every record.

Check that the version supports the requested scope. Project Space filtering for chat is not settled; a bound project does not establish that chat uses only those Spaces. If the requested scope cannot be guaranteed, use supported scope-validated retrieval or report the limit without expanding to personal or other Spaces.

The response is generated text, not a quotation or proof. Keep actual provenance and verify key claims through [provenance.md](provenance.md). Without sources, do not claim original-text verification.

Do not automatically add chat output as confirmed fact. Conversation side effects and other behavior follow the interface contract; do not promise unspecified read-only behavior.

Deliver candidate order for rerank, or relevant answers, actual sources, and uncertainties for chat. Do not present generated synthesis as service-verified current facts.
