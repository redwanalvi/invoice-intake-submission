# Japanese invoice intake

This application reduces manual entry of Japanese supplier invoices and guards against duplicate registration. It accepts PDFs (with embedded text or scanned pages) and JPEGs. Gemini extracts structured invoice data from the pages. Deterministic checks validate supplier identity, dates, taxes, totals, and duplicates before registration through the supplied accounting API. The review screen lets operators inspect the original, correct transcription errors, and approve eligible invoices.

## Prerequisites

- Docker Engine or Docker Desktop with Docker Compose v2 (or a newer compatible release) supporting `docker compose up --wait`. [Docker Compose command reference](https://docs.docker.com/reference/cli/docker/compose/up/)
- Internet access for the initial image build and live Gemini inference.
- A valid Gemini Developer API key with access to both configured models and sufficient quota for live processing. [Google AI Studio API keys](https://aistudio.google.com/apikey)

Docker provides Python and the application dependencies. Host Python is needed only for the local test procedure below.

## Configure and start

From the source directory, copy the configuration example.

```bash
cp .env.example .env
```

In `.env`, set `LLM_API_KEY` to your Gemini Developer API key and keep the file private. `ACCOUNTING_API_KEY` is already set to the public demo credential for the supplied accounting mock. The app starts with an empty Gemini key and shows a configuration error if you try to extract an invoice.

Gemini 4 Hydrogen (`gemini-4-hydrogen`) is the primary model. On HTTP 429 or 503, the app switches immediately to Gemini 3.5 Flash-Lite (`gemini-3.5-flash-lite`). It starts on Flash-Lite when Hydrogen has an active confirmed daily quota block. Flash-Lite can make up to five attempts for temporary HTTP 429 or 503, with waits around 3, 6, 12 and 24 seconds. Longer provider delays are honored within a 90-second cumulative wait budget and a 180-second retry window that includes time spent in requests. This also applies to supplemental visual assessment. [Retry and quota details](docs/architecture.md#gemini-retry-and-quota)

Groq/Qwen was evaluated during development. The runtime requires only Gemini and the accounting mock.

Build and start both services with one command.

```bash
docker compose up --build --detach --wait
```

Open the app at <http://127.0.0.1:8000>. The accounting API is at <http://127.0.0.1:8080>. If either port is occupied, set `INVOICE_APP_PORT` or `INVOICE_ACCOUNTING_PORT` in `.env` to an unused host port. Both ports bind to loopback.

## Process invoices

1. Open the app, select one or more supplied PDFs or JPEGs from `take-home (1)/invoices/`, and choose **Upload and process**.
2. Keep the page open while files process sequentially. Watch the per-file outcome, elapsed time, and batch progress. If interrupted, check the document list before re-uploading.
3. Open registered records to inspect their accounting IDs and read-only details. Choose **Open review** for held records to compare the original with the extracted values and findings.
4. Correct transcription errors using page and source evidence. The app keeps the original extraction and verifies the revised record locally.
5. Confirm a corrected automatic revision or explicitly approve an eligible invoice when prompted. A confirmed source discrepancy or detected bank-account amendment remains blocked.

In default **automatic mode** (`REGISTRATION_MODE=auto`), invoices register after the deterministic and duplicate checks pass. An otherwise eligible invoice with an image-only page also needs a clear supplemental visual assessment of all pages. A material or unreadable finding holds the invoice. An assessment that fails to complete requires source review and explicit approval. In **manual mode** (`REGISTRATION_MODE=manual`), every eligible invoice needs explicit approval with a note. Unresolved blockers prevent posting in either mode.

### Suggested demonstration

Upload `invoice_01.pdf` first and inspect its accounting ID if it registers. Then upload `invoice_07.jpg` to exercise the supplier and invoice-number duplicate check. Use `invoice_09.pdf` for a printed total discrepancy, `invoice_08.jpg` for a handwritten bank-account amendment, and `invoice_10.jpg` for a supplier missing from the accounting master. These are scenarios to inspect against the original pages. Results depend on live extraction and provider availability. [Evaluation results](docs/evaluation.md)

## Useful commands

```bash
docker compose up --build --detach --wait
docker compose ps
curl --fail http://127.0.0.1:8000/health
curl --fail http://127.0.0.1:8080/health
docker compose logs --tail=100 app
docker compose down
```

The app health endpoint reports configuration readiness. The accounting mock stores registrations in memory and clears them on restart. The app persists originals and SQLite history in a named volume that survives `docker compose down`.

For a clean evaluation, pick a new project name and two unused ports. A new project gets its own named volume.

```bash
INVOICE_APP_PORT=18025 INVOICE_ACCOUNTING_PORT=18085 \
  docker compose -p invoice-eval-01 up --build --detach --wait
INVOICE_APP_PORT=18025 INVOICE_ACCOUNTING_PORT=18085 \
  docker compose -p invoice-eval-01 down
```

For the existing automated tests, install Python 3.14 with `venv` and pip support and run the following from the source directory. The suite uses the bundled samples and controlled provider and accounting fixtures. Its mock health test uses loopback port 8080 and starts the supplied mock when the port is free.

```bash
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pytest -q
```

## Known limitations

- Extraction and supplemental visual assessment can miss the same evidence. A valid schema and correct arithmetic establish internal consistency only.
- Supplemental assessment sends the images again, increasing latency, token cost, and quota use. Provider access, capacity, and quotas affect processing.
- The browser manages the batch. Closing it can interrupt pending uploads, and there is no durable background queue.
- The accounting mock has volatile registration state and returns summaries without complete line details, which limits reconciliation.

See the [evaluation](docs/evaluation.md), [requirements](docs/requirements.md), [architecture](docs/architecture.md), and [implementation sequence](docs/implementation-plan.md) for supporting details.
