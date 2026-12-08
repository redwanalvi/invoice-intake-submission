# Requirements and scope

The client wants to reduce month-end invoice entry and duplicate-payment risk while keeping its existing accounting system. The required deliverables are structured extraction, a meaningful verification step, accounting registration, and a documented single-command startup. The project also implements a lightweight review and correction screen. [Original assignment](<../take-home (1)/TAKE_HOME.md>)

| Need | Delivery behavior |
|---|---|
| Read varied Japanese invoices | Accept text and scanned PDFs and JPEGs. Prepare every page in order and extract structured headers, lines, taxes, totals, and annotations. |
| Verify the extraction | Compare supplier and tax evidence against the accounting master, check invoice identity and dates, and calculate line amounts, grouped tax, and totals independently. Hold unresolved discrepancies. |
| Protect accounting registration | Use the supplied API and enforce current eligibility, duplicate checks, and a durable local business-key claim. Show accounting IDs and reasons for held or uncertain records. |
| Route exceptions to review | Show the original and the immutable model extraction alongside findings. Record evidence-backed corrections and verify revisions locally. Require confirmation or approval where applicable. |
| Run the demo reproducibly | Use Docker Compose to start the application and accounting mock. The browser processes selected files sequentially and displays per-file status and timing. |

## Assumptions and boundaries

- The demo serves one trusted local operator using authorized samples. A wrong posting is more costly than holding an invoice for review. The assignment provides no target error rate or processing SLA.
- The mock accepts existing suppliers and integer JPY only. If currency is genuinely absent, verification can assume JPY while recording that assumption. Unreadable, uncertain, conflicting, explicit-null, or foreign currency evidence stays held.
- Automatic mode is the default and adds visual assessment for otherwise eligible invoices with image-only pages. Manual mode requires explicit approval. A detected bank amendment or confirmed source discrepancy remains blocking.
- Payment execution, bank updates, supplier creation, email intake, durable background processing, and multi-user production deployment are outside scope.

See the [architecture](architecture.md) for rules and the [evaluation](evaluation.md) for observed outcomes.
