# RepoMind Gemini synthesis

## Baseline issue

The baseline synthesizer could truncate the finding set before prompting and accepted syntactically valid output with no insight or recommendation even when findings were supplied. Recommendations were not constrained to a structured evidence-cited schema, and a successful empty response could therefore look like completed synthesis.

## Implemented behavior

- **No findings:** returns `NO_FINDINGS` without a Gemini request, with empty insights, recommendations, and usage metadata. If integrity failures removed all findings, it returns `SYNTHESIS_SKIPPED` and explains why. This avoids turning absence of evidence into an unsupported model conclusion.
- **Structured input:** includes repository and commit, finding/severity summary, stable finding and evidence IDs, bounded excerpts/source snippets, tool execution statuses and failures, test summaries, and bounded discovery data. Raw repository/tool strings are sanitized as untrusted data.
- **Bounded context:** findings are grouped in batches of 15; each prompt is capped at 64 KB. An overall synthesizer deadline defaults to 45 seconds. Each group is independently validated and its insights/recommendations are merged.
- **Grounding:** each insight and recommendation must cite actual `finding_id`/`evidence_id` pairs for its group. Structured recommendations require title, problem, rationale, action, potential consequences, and priority. Across all groups every finding must be covered at least once.
- **Response validation:** malformed JSON, missing required fields, empty output for a nonempty group, unknown citations, and incomplete coverage are explicit errors/statuses. One correction attempt is allowed for schema/citation failures within the remaining total deadline. Existing Gemini connector retry policy continues to handle bounded retryable transport/status failures; no API behavior was broadened here.
- **Persistence:** connector usage metadata (`prompt_token_count`, `candidate_token_count`, `total_token_count`, model version, finish reason) is aggregated across groups and persisted in report JSON/Markdown. The CLI's existing Gemini smoke output remains limited to safe metadata, but no smoke call was run.
- **Degradation:** orchestrator catches synthesis failures, preserves validated Evidence, marks the report with the synthesis failure status and warning, and continues to an evidence-only report where safe. Empty, skipped, invalid, failed, and successful states remain distinguishable.

## Verification

Mock-based tests exercise grouped input, citation validation, empty/invalid output rejection, bounded retry, timeout, output redaction/bounds, usage metadata propagation, and no-findings skip behavior. The synthetic Bandit scenario verifies that all 199 findings (197 LOW and 2 MEDIUM) reach synthesis in groups and that coverage is complete against stable Evidence IDs.

All Gemini clients in the regression suite are fake or use an in-memory/mock HTTP transport. No live Gemini, Gateway, GitHub, or Sprite request was made for this implementation or verification.

## Limits

Model output is still probabilistic. The code ensures output shape and citation membership, not that prose is inherently correct; readers must evaluate each cited source. The total deadline and prompt caps can leave a report marked failed if many groups cannot finish. The 199-finding verification is synthetic and does not demonstrate availability or quality of a live model response.
