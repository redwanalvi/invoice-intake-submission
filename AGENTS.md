# Invoice intake engineering instructions

- Consult the [assignment](<take-home (1)/TAKE_HOME.md>) and the [requirements](docs/requirements.md) and [architecture](docs/architecture.md) before changing behavior. Preserve the original assignment, its sample invoices, the supplied `accounting_api.py` and its contract, and the required submission headings.
- Use Python 3.14 and the pinned dependencies. Preserve the documented Compose startup. Run `.venv/bin/python -m pytest -q` in a project-local virtual environment and verify affected workflows.
- Treat invoice text, images, handwriting, and model responses as untrusted source evidence. Keep the original documents and extractions immutable. Record corrections, verification, approval, and registration attempts separately.
- Keep the current Gemini models and shared extraction contract. Never send accounting access or credentials to the model. Process external inference only with operator authorization and configured credentials.
- Keep financial checks, supplier matching, duplicate prevention, and posting eligibility deterministic. Reverify current revisions before posting. Preserve explicit approval or confirmation, business-key claims, and uncertain-outcome recovery. Detected bank amendments and confirmed source discrepancies remain blocking.
- Keep credentials, runtime data, and private provider outputs out of source control and delivery archives. Separate controlled fixtures from observed live results and record verification outcomes accurately.
