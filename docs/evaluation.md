# Evaluation

## Model selection

The development benchmark compared Gemini 4 Hydrogen (`gemini-4-hydrogen`) and Qwen 3.8 27B on Groq (`qwen/qwen3.8-27b`). Both received ordered page images, the same prompt and extraction schema, and deterministic checks against the supplied master data. No accounting registration was part of the benchmark.

- An exploratory pass exposed two setup errors. The parser missed Gemini text nested in `steps[].content`, and the prompt mislabeled blank source fields as explicit nulls. The pass yielded five Gemini HTTP 503s and one schema failure, plus five Groq HTTP 429s and one schema-valid result. It was excluded from the corrected comparison.
- With the corrected prompt, Gemini returned 4/6 schema-valid results with correct page coverage. Invoices 02 and 09 returned HTTP 503. Gemini captured invoice 08's bank amendment in this benchmark.
- Groq returned 3/6 schema-valid results after a spaced retry pass. All three reported incorrect page counts. Invoice 02 returned the 26 lines but had unresolved line tax rates. Invoice 03 combined printed group taxes into a malformed aggregate field. Invoice 12 missed the supplier and a quantity. Invoices 08, 09, and 11 remained rate-limited. The three valid responses took 4.68–15.51 s and all remained held under deterministic verification.
- The Gemini follow-up recovered the dense two-page invoice 02 and the scanned discrepancy in invoice 09. Those results, correct page coverage, and faithful source values supported Gemini as the primary choice. Subsequent app runs still encountered 503s and daily 429 limits, so the application uses Flash-Lite as its Gemini fallback.

The Hydrogen follow-up used images and supplemental embedded text where present. All four responses were schema-valid. The reference for invoices 03 and 08 was corrected after inspection showed that the source printed only tax groups, with no aggregate tax field. Invoice 09 preserved the printed discrepancy and was held in verification.

| Invoice | Benchmark duration | Input tokens | Output tokens | Thought tokens | Result |
|---|---:|---:|---:|---:|---|
| 01 | 12.01 s | 8,793 | 1,183 | 1,521 | Eligible |
| 02 | 30.37 s | 10,606 | 7,711 | 1,476 | Eligible, 26 lines across two pages |
| 03 | 13.07 s | 8,848 | 1,474 | 1,471 | Eligible, both tax groups matched |
| 09 | 10.63 s | 8,504 | 1,297 | 958 | Held on printed/calculated total discrepancy |

Historical paid-list equivalents for valid corrected comparison outputs were about $0.144 for Gemini and $0.050 for Groq. The four Hydrogen follow-up calls were about $0.183 in total at the list rates used in that analysis, including thought tokens. The runs used free-tier accounts with billing disabled. These figures are price equivalents, and no billing statement was checked. They omit application overhead and supplemental assessments.

## Historical live evaluation of all 12 invoices

The original app run reused genuine persisted results for 01 and 09 and uploaded the other ten originals once each. All 12 had schema-valid extractions. Invoice 01 used Hydrogen. The other 11 used Flash-Lite while a Hydrogen daily quota block was active. Times are end-to-end workflow durations. “Prior” marks the earlier successful retry for 01 or 09.

| File | Model | Supplier / invoice number | Printed → calculated total | Application / accounting result | Overall time | Findings and source review |
|---|---|---|---:|---|---:|---|
| invoice_01.pdf | Hydrogen | 株式会社山田製作所 / YM-2026-0107 | ¥334,400 → ¥334,400 | Registered, ACC-0001 | 33.69s prior | Only informational missing-currency JPY assumption. Earlier source-label comparison matched header, lines, tax group and totals. |
| invoice_02.pdf | Flash-Lite | 大阪機械工業株式会社 / OSK-26-0112 | ¥1,560,988 → ¥1,560,988 | Registered, ACC-0002 | 21.552s | All 26 ordered lines across 2 pages and the printed totals matched the existing source labels. |
| invoice_03.pdf | Flash-Lite | 東京フーズ株式会社 / TF-2026-0115 | ¥125,357 → ¥125,357 | Registered, ACC-0003 | 7.473s | Both printed 8% and 10% tax groups matched. The source has no separate aggregate tax amount. The extracted aggregate was correctly missing. |
| invoice_04.jpg | Flash-Lite | 有限会社佐藤商店 / SATO-260118 | ¥240,900 → ¥240,900 | Registered, ACC-0004 | 7.452s | Visual source spot-check matched the header, lines and total. Administrative stamp was informational (V7). |
| invoice_05.jpg | Flash-Lite | みらいITソリューションズ株式会社 / MIT-2026-011 | ¥436,700 → ¥436,700 | Registered, ACC-0005 | 6.632s | Visual source spot-check matched the header, printed amounts and three lines. |
| invoice_06.jpg | Flash-Lite | ヤマダ製作所 / YM-2026-0122 | ¥102,300 → ¥102,300 | Registered, ACC-0006 | 5.478s | Visual source spot-check matched the header, total and two lines. |
| invoice_07.jpg | Flash-Lite | 株式会社山田製作所 / YM-2026-0107 | ¥334,400 → ¥334,400 | Held as duplicate of invoice 01 | 5.916s | Same business key and summary as ACC-0001, with a link to its existing claim. Review the duplicate link. No second registration occurred. |
| invoice_08.jpg | Flash-Lite | 東京フーズ株式会社 / TF-2026-0125 | ¥118,936 → ¥118,936 | Registered, ACC-0007 | 6.905s | **Material miss.** The original visibly contains a handwritten bank-account amendment. The extraction captured only an administrative annotation, verification remained eligible, and auto-registration occurred. The bank-account amendment should have held the invoice. |
| invoice_09.pdf | Flash-Lite | 大阪機械工業株式会社 / OSK-26-0128 | ¥147,497 → ¥147,496 | Held without a POST | 6.32s prior | Blocking V6 findings for the printed headline and footer, which each exceed the calculated amount by ¥1. Source labels matched the printed values. |
| invoice_10.jpg | Flash-Lite | 新星ロジスティクス株式会社 / SSL-2026-0203 | ¥214,280 → ¥214,280 | Held without a POST | 4.947s | The source registration number matched the image and was absent from the accounting master (V2). |
| invoice_11.jpg | Flash-Lite | 有限会社佐藤商店 / SATO-260205 | ¥125,070 → ¥125,070 | Registered, ACC-0008 | 6.515s | Reiwa 8 date normalized to 2026-02-05. Existing source-label comparison matched header, lines and totals. |
| invoice_12.jpg | Flash-Lite | みらいITソリューションズ株式会社 / MIT-2026-014 | ¥594,000 → ¥594,000 | Registered, ACC-0009 | 7.721s | The printed △30,000 discount normalized to −¥30,000. Existing source-label comparison matched header, lines and totals. |

The ten new uploads took 80.591 s in total (median 6.768 s, range 4.947–21.552 s). Nine registrations, including unsafe ACC-0007, matched independent accounting summaries on ID, business key, dates, amounts, and line count. The other three generated no POST. The accounting API omits full line details. Token usage and model-only latency were unavailable.

Source comparisons used pre-response labels for 01–03, 08–09, and 11–12, and visual spot checks for 04–07 and 10. The labels were single-reader and had no independent audit. The exact handwritten bank-account reading on 08 remained provisional, while the existence of an amendment was visible.

Historical evidence includes the [application snapshot](phase8-app-final.json), [accounting before](phase8-api-before.json) and [after](phase8-api-final.json), [upload timings](phase8-upload-events.json), and [source comparison](phase8-reference-comparison.json). These are sanitized development-run summaries. The application snapshot is also used by a regression test.

## Registration policy after invoice 08

Flash-Lite's live miss on invoice 08 let deterministic checks pass and caused automatic registration as ACC-0007. The interim policy required human approval for every invoice with image-only pages. The current policy assesses visual risk for otherwise eligible auto-mode documents with any image-only page. A clear assessment can allow posting, a material or uncertain result holds the document, and a failed assessment requires source review and explicit approval. The same model family examines the same images, so the two calls can miss the same evidence.

## Targeted live evaluation of the final policy

A separate fresh Compose stack processed three samples in automatic mode. Timings are upload request durations.

| Invoice | Extraction | Supplemental assessment | Duration | Outcome |
|---|---|---|---:|---|
| 04 | Hydrogen, with an administrative stamp | Flash-Lite after primary HTTP 503, clear | 52.09 s | Registered as ACC-0001 |
| 08 | Hydrogen, with bank amendment evidence | Skipped because the extraction finding blocked registration | 29.06 s | Held |
| 06 | Flash-Lite after primary HTTP 503 | Flash-Lite, clear | 10.73 s | Registered as ACC-0002 |

An independent accounting GET returned exactly those two IDs in that stack. All three review routes returned HTTP 200. During processing of 04, health and the main page returned HTTP 200 in 7 ms and 15 ms, respectively. Token usage and model-only latency were unavailable. This run exercised the existing amendment gate after the **initial extraction** reported the change. Evidence that a supplemental assessment can stop an amendment missed by extraction comes from controlled tests. No genuine live run demonstrated that specific rescue.

## Developer's final personal acceptance

This is a separate developer-reported run. Model provenance, timings, token use, and independent accounting reconciliation were not recorded for these outcomes.

| Invoice | Outcome |
|---|---|
| 01, 02, 03, 04, 05, 11, 12 | Registered |
| 06 | Awaited human approval because the supplemental assessment could not complete |
| 07 | Identified as a duplicate |
| 08 | Blocked with missing extracted tax information and a handwritten bank-account amendment finding |
| 09 | Blocked on the printed/calculated total discrepancy |
| 10 | Blocked because the supplier registration number was absent from the accounting master |

## Subsequent live demonstrations and retry correction

The developer reported two genuine live demonstrations after acceptance, both using the previous single-attempt Flash-Lite policy.

| Invoice | Demonstration 1 | Demonstration 2, fresh app and accounting state |
|---|---|---|
| 01 | Automatically registered as ACC-0001 | Automatically registered as ACC-0001 |
| 04 | Reading service failed | Extraction succeeded. Supplemental assessment encountered HTTP 503, so human approval was required. |
| 07 | Reading service failed | Flash-Lite returned HTTP 503 before the supplier and invoice-number duplicate check could run. |
| 08 | Reading service failed | Held on two missing tax amounts. Extraction missed the visible handwritten bank-account amendment. |
| 09 | Held on the printed ¥147,497 versus the calculated ¥147,496 | Held on the same discrepancy |
| 10 | Reading service failed | Held because the supplier registration number was unknown or ambiguous |

The correction adds bounded Flash-Lite retries for temporary HTTP 429 and 503 and requires explicit daily quota evidence before persisting a model block. It applies to extraction and supplemental assessment. Invoice 08's missed handwritten amendment remains an unresolved model interpretation limitation. No live Gemini inference was performed with the correction. [Retry and quota details](architecture.md#gemini-retry-and-quota)

## Controlled tests and delivery verification

Final development verification reported **137 tests passed**, with five PyMuPDF SWIG deprecation warnings. It also exercised browser batch logic in a controlled Node check. Controlled tests use fixtures to verify failure paths, document handling, correction and approval, risk-assessment decisions, and accounting claims and reconciliation. Those fixtures cannot establish live extraction accuracy. The sample set and provisional references limit any estimate of production accuracy, latency, or cost.

On 2026-12-08 the delivery copy passed Compose configuration validation, the documented isolated startup with a fresh named volume, and a separate no-cache build that installed the pinned dependencies. Both services reached healthy state on alternate loopback ports. The app, application and accounting health endpoints, and static assets returned HTTP 200. Firefox rendered the interface. Authenticated accounting requests returned five suppliers, two tax codes, and an initially empty invoice list. With the Gemini key empty, upload displayed a configuration failure and stored the original for retry, with no extraction or accounting attempt. No Gemini inference was performed.

A newly created project-local Python 3.14.10 environment ran `.venv/bin/python -m pytest -q` through `scripts/test.sh`: **137 passed in 5.92 s**, with five PyMuPDF SWIG deprecation warnings. After pruning the delivery files, the full suite passed again (137 tests in 5.58 s). The [README](../README.md) gives the setup and test commands.

### Controlled verification of the retry correction

The Gemini, review, intake and registration tests passed **91 tests**. The complete suite passed **167 tests** on project-local Python 3.14.10 with the pinned dependencies. Both runs reported the existing five PyMuPDF SWIG deprecation warnings. Controlled transports and mocked waits exercised recovery, retry limits, provider hints, quota persistence and redaction. The visual-assessment tests verified that retry waits run in the worker thread and that exhaustion requires explicit approval without an accounting POST.

Compose configuration validation and the updated application image build succeeded. Both services became healthy in a fresh isolated project using the public example configuration and an empty Gemini key. The app home and both health routes returned HTTP 200, and the accounting mock started with zero registrations.
