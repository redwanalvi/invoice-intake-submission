# Submission

- Name: Redwan Hasif Alvi
- Submission date (YYYY-MM-DD): 2026-12-09
- Hours actually spent: Approximately 8 hours of active engineering effort (requirements, analysis and prioritization: 1h; solution design and architecture: 1h; implementation and AI-assisted development: 3h; evaluation, debugging, testing and improvements: 2.5h; technical documentation: 0.5h).
- Repository / how to run it: Source code provided as a Git repository link and ZIP with the submission. Copy `.env.example` to `.env` and set `LLM_API_KEY` to a valid Gemini Developer API key with access to the configured models. With Docker and Compose installed, run `docker compose up --build --detach --wait` from the source directory. Open http://127.0.0.1:8000. See `README.md` for setup and usage.

## 1. Understanding the request

The client wants to automate invoice entry into the existing accounting system, reducing manual work, month-end overtime and errors such as duplicate registrations.

Once the invoice data is structured, automating the entry itself is relatively straightforward. My main concern was the accuracy of the extracted information, given the different layouts, scanned documents and handwritten amendments. Using AI introduces another risk: hallucination. Incorrect or invented information could be registered without anyone noticing.

I focused on accurate, automated invoice intake and registration. The accounting staff should ideally only investigate exceptions, rather than check every invoice the AI processes. The challenge is deciding what can safely be automated.

## 2. What you would have asked the client

| What you wanted to ask | The assumption you made | Why |
|---|---|---|
| Is approval required for every invoice? | Automatically register eligible invoices; retain manual mode and exception-based review. | The primary objective is reducing manual work. |
| How are handwritten changes, especially payment details, authorized? | Hold unclear amendments for review; require independent confirmation of payment changes by human. | A handwritten note does not establish authorization. |
| How are corrected invoices and reused invoice numbers handled? | Treat supplier and invoice number as the business identity; hold conflicts. | A revision should not silently create a second registration. |
| What is the invoice volume (daily, weekly, monthly)? | Starting with sequential batch processing. | Current data is insufficient information for concurrent processing. |
| Can invoice data be sent to an external AI provider, and who can approve exceptions? | Yes for the supplied samples, assuming single trusted operator/admin. | Real financial data and approval authority require agreed privacy and access policies. |
| How should invoices from suppliers not listed in the accounting system be handled? | Hold the invoice for clarification. | Automatically substituting a supplier could create an incorrect financial record. |

## 3. Scoping decisions

**What you built**

- Structured extraction of Japanese PDF and JPEG invoices across different layouts.
- Deterministic verification and guarded registration, including duplicate prevention and checks against the accounting master.
- Risk-based visual assessment, human review and source-based corrections for exceptions.
- Model fallback, bounded retries, batch processing and persistent history.

I prioritized extraction and verification, then accounting integration and exception handling. Reliability and usability improvements followed once the core workflow was functional.

**What you left out, and why**

- Independent OCR and cross-model verification of critical fields to detect hallucinations, omissions and transcription errors. These require further experimentation and a reliable way to resolve conflicting readings.
- Image enhancement, layout analysis and region-specific re-extraction, particularly for handwriting and poor-quality scans. I prioritized a general extraction workflow before optimizing difficult cases.
- Calibrated confidence scoring and more comprehensive guardrails. Reliable thresholds require a larger, human-verified dataset to determine when additional verification or human review is necessary.
- Specialized model training or fine-tuning. Given the limited samples, time and resources, using existing multimodal models was more practical for a task of this scope.

## 4. Design and technology choices

`Invoice → Page preparation → AI extraction → Deterministic verification → Visual risk assessment (where required) → Register or hold for review`

Python, FastAPI, Pydantic and SQLite keep the application lightweight, with structured data contracts and persistent history. PyMuPDF and Pillow prepare page images with supplementary PDF text. Docker Compose runs both services without separate host dependencies beyond Docker.

Given the layout variations and handwriting, I preferred multimodal extraction over OCR-first, template-dependent parsing. I compared Gemini 4 Hydrogen and Qwen 3.8-27B via Groq using the same prompt and schema. Gemini produced four valid, page-complete results out of six; Groq produced three valid responses, all with incorrect page counts. Gemini also extracted all 26 lines of a two-page invoice in a follow-up. Despite provider failures and the small sample, these results supported choosing Gemini.

The application uses `gemini-4-hydrogen` with `gemini-3.5-flash-lite` as fallback. Free-tier access was sufficient for development. Hydrogen switches immediately to Flash-Lite on HTTP 429/503. After observing temporary failures during demonstrations, I introduced up to five Flash-Lite attempts with bounded exponential backoff, distinguishing temporary throttling from daily quota exhaustion.

I chose deterministic orchestration over an autonomous agent with accounting write access. AI extracts information; code controls verification and registration. Otherwise eligible scans undergo an additional visual assessment. Material or uncertain findings block registration; a failed assessment requires explicit human review and approval.

## 5. How you used AI, and how you checked it

**What you delegated to AI**

I used AI for requirements analysis, exploring designs and trade-offs, implementation, debugging, testing and documentation. I gave the AI scoped instructions, constraints and acceptance criteria. I made the decisions, challenged recommendations, approved changes and personally tested the application. Ownership and responsibility remain mine.

**How you verified the output**

My approach to hallucinations was to prevent them where possible, detect incorrect outputs and contain their consequences:

- The prompt requires literal source values, page references and explicit missing, unreadable or uncertain states instead of guesses. It prohibits silently correcting printed amounts and treats document contents as data, not instructions.
- The application checks the schema, page coverage, supplier identity, dates, line arithmetic, tax calculations, printed totals and duplicate identities independently of the model. The supplemental visual assessment provides another opportunity to identify missed material evidence.
- AI cannot register invoices directly. Unresolved discrepancies are held, and source-based corrections are recorded separately from the original extraction and verified again before registration.

I reviewed AI-generated code at development checkpoints and tested the workflow against the accounting API. All 12 invoices were exercised live; 167 controlled tests passed, as did an isolated Docker build and startup. Controlled tests establish application behaviour, not model accuracy. Source comparisons were not independently audited. See `docs/evaluation.md`.

**A case where the AI got it wrong** (one example is enough, if you have one)

In an early live run, Flash-Lite missed the handwritten bank-account amendment on invoice 08. The amounts balanced, verification passed and the invoice was incorrectly registered. This was an omission rather than a fabricated value, but it exposed the same weakness: internally consistent AI output does not necessarily reflect the source.

I initially required approval for every scan. With nine of the twelve samples image-based, this undermined automation. I introduced the supplemental visual assessment instead. Later runs held invoice 08, although one missed the amendment again and was blocked on missing tax information. Controlled tests verify the assessment gate; live detection of evidence missed by extraction remains unproven. Both requests can make the same mistake.

## 6. Integrating with the accounting system

The supplied API remains unchanged. Its validation checks accounting consistency, not source accuracy. The application retrieves supplier and tax masters, normalizes dates and integer JPY amounts, and maps tax rates to codes. Tax is calculated per tax-code subtotal, rounded down, then summed. File hashes detect identical uploads; supplier/invoice-number checks detect business duplicates after extraction. Uncertain POST outcomes are reconciled rather than blindly retried.

The following results were observed across live evaluation and acceptance testing. Individual outcomes can vary depending on model accuracy and availability.

| Invoice | Result | How you handled it |
|---|---|---|
| 01–03 | Registered | Verified standard, multi-page and mixed-tax PDFs. |
| 04–06 | Registered | Scans passed verification and visual assessment. |
| 07 | Duplicate | Same supplier and invoice number as 01; no second registration. |
| 08 | Blocked | Missing extracted tax information and detected bank amendment. |
| 09 | Blocked | Printed ¥147,497 versus calculated ¥147,496; retained discrepancy. |
| 10 | Blocked | Supplier not found in master; no substitution. |
| 11–12 | Registered | Normalized Japanese era dates and signed discounts. |

Eight registered automatically, and four were prevented from registering. This is not a production accuracy rate.

## 7. Cost, limits, and risk in production

- **Cost per invoice** (and what makes it up): I used free-tier inference for the assignment. Using standard paid rates as the basis for estimation:

  | | Gemini 4 Hydrogen | Gemini 3.5 Flash-Lite |
  |---|---:|---:|
  | Input price per million tokens | $1.50 | $0.30 |
  | Output price per million tokens | $7.50 | $2.50 |
  | Estimated extraction cost | $0.046 | $0.013 |
  | Estimated additional visual assessment | $0.016 | $0.004 |
  | Average cost per invoice | $0.054 | $0.015 |

  Four Hydrogen benchmark requests averaged 9,200 input and 4,300 output tokens, including reasoning. I assumed half the invoices require another assessment using 8,000 input and 500 output tokens. Flash-Lite consumption and assessment usage are estimates.

- **Monthly cost at 1,000 invoices per month**: Approximately $54 using Hydrogen, $15 using Flash-Lite or $34–35 with an equal model mix, excluding retries, hosting, storage, backups and staff time. Actual costs depend on model routing, document complexity and review rates.

  At 1,000 invoices per month, assuming half require an additional visual assessment, approximately 1,500 successful inference requests would be needed, excluding retries. The free-tier account used during development had daily allowances of 20 Hydrogen and 500 Flash-Lite requests. These limits vary by account and usage tier, so production capacity would need to be planned accordingly.

- **Processing time per invoice**: Live testing took between 11 and 52 seconds per invoice. At an assumed 20 seconds per invoice, 1,000 sequential invoices take 5.6 hours, excluding human review. Retries can considerably increase this.

- **Where this breaks first**: With the current prototype, the immediate limitations are model availability and extraction accuracy. We encountered both during testing. While fallback and retry mechanisms help with availability, hallucinations, misinterpretations and missed information remain difficult to eliminate entirely.

In actual production, I would expect the challenges to become more apparent as the volume and variety of invoices increase. A large number of invoices arriving towards month-end could create a processing backlog, particularly with sequential processing and multiple AI requests per invoice. Poor-quality scans, unfamiliar layouts and handwritten amendments could also increase the number of cases requiring human intervention, reducing the benefits of automation.

My biggest concern, however, would be maintaining accuracy at scale. Even a small percentage of undetected hallucinations could result in incorrect financial records. Increasing the number of automatically registered invoices means very little if the accounting team ultimately has to cross-check them all. Provider dependency, concurrent registrations, recovery from interrupted processing and the confidentiality of financial information would also need to be addressed before deploying this solution in production.

- **How you would find out if something was registered incorrectly**: The retained originals, extractions, findings, corrections and registration history allow entries to be traced back to their source. In production, I would add automated reconciliation, alerts, periodic human sampling of automatic registrations and a controlled correction process. Reconciliation alone cannot detect a hallucination if the API accepted the incorrect information.

## 8. What you would do with another 8 hours

1. **Improve extraction and material-risk detection (3h).** Establish human-verified field-level references, focusing on handwriting, payment changes and difficult scans. Experiment with image enhancement, independent OCR and targeted inspection of regions such as payment details. First establish which techniques actually reduce hallucinations and omissions.
2. **Strengthen hallucination handling and registration guardrails (3h).** Compare critical fields against independent evidence; selectively use another model or targeted re-extraction when readings conflict. Base escalation on evidence, not the model's own confidence. Measure incorrect registrations and unnecessary referrals together. I would aim for high automation coverage (for example, 80%) only if testing supports sufficiently reliable automatic registration.
3. **Improve exception recovery and validate the workflow (2h).** Help reviewers resolve incomplete or conflicting evidence without re-entering invoices, including identifying additional risks in already-held documents. Re-test the workflow. If time permits, explore read-only MCP tools for reusable supplier, tax and accounting lookups, keeping writes under deterministic control. MCP would improve integration, not resolve hallucinations.
