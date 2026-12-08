# Architecture

The demo runs a single FastAPI process with Jinja2 templates and browser JavaScript, plus the supplied accounting API in a separate Compose service. PyMuPDF and Pillow prepare ordered page images. A local SQLite database and the original uploads live in the app's named volume. Both services publish loopback ports and communicate over the Compose network.

| Component | Responsibility |
|---|---|
| `app/main.py`, `templates/`, `static/` | Intake, browser-managed sequential uploads, status, source preview, and review. Page preparation runs on the main thread, while upload and retry network work runs off it. Workflow mutations are serialized. |
| `app/extraction.py`, `app/gemini.py`, `app/models.py` | Prepare bounded page images and available embedded text. Request strictly structured, page-linked extraction and preserve provenance and source uncertainty. |
| `app/validation.py` | Normalize and verify the evidence deterministically, including corrections. |
| `app/accounting.py`, `app/registration.py` | Read current accounting masters, check duplicates, enforce registration policy, post eligible revisions, and reconcile uncertain outcomes. |
| `app/storage.py` | Store immutable originals and extractions separately from visual assessments, revisions, reviewer decisions, business-key claims, and attempt outcomes. |

The Gemini Interactions adapter sends ordered images plus supplementary embedded text for extraction and uses images alone for supplemental assessment. Requests set `store=false`. [Runtime extraction prompt](../benchmarks/extraction_prompt.md)

## Gemini retry and quota

Hydrogen makes one attempt and switches immediately to Flash-Lite on HTTP 429 or 503. If extraction used Flash-Lite, supplemental assessment starts there. The same Flash-Lite policy applies in both paths. Temporary HTTP 429 and 503 responses allow four retries after the initial request, with 3, 6, 12 and 24 second baseline waits and ±10% jitter. The adapter uses the longest valid provider delay from HTTP `Retry-After` (seconds or date), Google RPC `RetryInfo`, and the error message when that delay exceeds the jittered wait.

Each Flash-Lite operation has 90 seconds of cumulative waiting and a 180-second monotonic retry window that includes its requests. The adapter stops if the next delay would consume either remaining budget. A request's HTTPX phase timeouts are capped by the remaining window. HTTPX enforces individual phase timeouts, so an in-flight request can complete after the retry window. Retries and waits run in the existing worker thread. Failed extraction remains available for explicit retry, and a failed visual assessment requires source review and explicit approval.

Daily blocks require a 429 with an explicit daily limit in the provider message or Google RPC quota violation metadata. Generic quota-exhaustion wording and per-minute limits are insufficient. Confirmed daily blocks are persisted and bypassed on later operations until the provider-indicated reset. Where no usable reset is supplied, the block stays active without an automatic expiration. Older entries with explicit daily evidence are still honored, and entries with only generic quota wording are ignored. If both models are blocked, inference stops before a request is sent.

## Verification and registration

1. **Intake and extraction.** Hash the original bytes to recognize exact repeat uploads. Store the source and extract headers, ordered lines, printed amount and tax evidence, and annotations. Treat page content as data and keep the original model output immutable.
2. **Deterministic verification.** Apply the checks below using current supplier and tax masters. Verifiable inputs are normalized into the accounting payload. Unresolved blockers hold the document.
3. **Registration policy.** Automatic mode checks current eligibility and duplicate state before making a supplemental assessment for an otherwise eligible document with any image-only page. A clear all-page assessment can allow posting, including administrative-only marks. A material or uncertain finding holds the document across revisions. Failed or malformed assessments require fresh explicit review and approval. Manual mode always requires explicit approval. Older records retain their recorded mode.
4. **Review.** Compare the original and the model output. A transcription correction records the field, page, and source evidence in a new revision and reruns local checks. A confirmed source discrepancy remains blocking. Allowed supplier and annotation resolutions require evidence. Bank amendments are non-overridable. Changes and resolutions invalidate prior approval. Confirm an eligible revised automatic record or approve the current eligible revision when required.
5. **Post or reconcile.** Refresh masters and invoice summaries, check the current revision, and persist a unique claim and posting intent before sending. The exact business key is the outgoing supplier code plus invoice number. A repeat file returns its existing outcome. A second file with the same key cannot trigger a second automatic POST.

| Check | What it verifies |
|---|---|
| V1 Shape and coverage | Required evidence, typed fields, complete page coverage, and ordered lines. |
| V2 Supplier | Match registration number and name against existing master records. Use unique normalized exact names or aliases when the number is absent. A supplied unknown number cannot silently fall back to a name. |
| V3 Identity | Check local claims and accounting summaries using the exact outgoing supplier and invoice number. Preserve meaningful punctuation, case, and leading zeros. |
| V4 Dates | Normalize supported Gregorian and Japanese era dates and require a due date on or after the issue date. |
| V5 Lines and currency | Check integral JPY values, supported tax codes, and quantity × price when both are present. A genuinely missing currency can use the documented demo assumption. |
| V6 Tax and totals | Group signed amounts by the accounting tax code and floor tax once per group, then compare bases, taxes, and printed subtotals and totals. |
| V7 Amendments | Hold material or unclear changes. Record purely administrative marks as informational. |
| V8 Operational gate | Require current eligible verification, fresh masters and duplicate state, and any required review before POST. |

A valid HTTP 201 response confirms registration. A 409 triggers reconciliation and definitive rejections return to review. An ambiguous response, timeout, or interrupted POST retains the claim for reconciliation. Compare the remote summary to the original claim payload. A matching summary can establish an existing record based on partner, invoice number, dates, amounts, and line count. A conflict stays held. An absent record after an uncertain POST requires operator confirmation that the original request did not register before allowing a single retry. A mock reset does not cause automatic replay of confirmed registrations.

The mock keeps records in memory and its API omits individual lines in summaries. The browser drives the upload batch and has no durable job queue. Extraction and supplemental assessment can make correlated mistakes on the same images. Assessment adds image tokens, quota use, and end-to-end time. [Observed outcomes and limitations](evaluation.md)
