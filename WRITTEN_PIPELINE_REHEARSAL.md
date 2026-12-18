# Offline written pipeline rehearsal

`tests/test_written_pipeline_rehearsal.py` composes existing preparation, accounting and durable response APIs with a test-only fixed fixture delivery object. It adds no production transport, callback, orchestrator, route or dispatch entry point. Production written dispatch remains unconditionally blocked by `require_text_budget_support` with `budget_text_unsupported`.

Each dispatched fixture follows the same finite sequence: build an immutable request using mocked master and source registry; select explicit synthetic text-only rates/profile; migrate a new temporary private SQLite ledger to schema 3; prepare its output binding table with explicit quiescence attestation; reserve with private recovery enabled; begin dispatch; deliver the fixed fixture exactly once; process only through `process_durable_written_response`. Recovery calls the durable processor with the original in-memory response and an explicit local test verifier; it never invokes delivery again. The fake rejects a second delivery. No real provider receipt authenticity is inferred from that verifier.

The fixture uses model `fixture-model`, input `Descrizione ambigua: verificare il dato`, maximum usage 100 input/100 output units, output cap 100, fixed ledger clock 1000.0, ceiling 500 and one permitted text subrequest. Synthetic rates are 1,000,000 units per million input/output tokens and zero image/audio rates: the reservation is 200 accounting units; the synthetic receipt is 10 input/20 output/30 total tokens and settles at 30 accounting units. These units do not establish a real price or bill. Tests check request/binding correlation, timestamps, maximum/actual usage, receipt/binding linkage, liability, output rows and visible fake call count.

| Integration outcome | Fake deliveries | Durable accounting | Output binding |
| --- | ---: | --- | --- |
| Ambiguous input with valid fixture | 1 | Settled, liability 30 | Validated analysis retains clarification; matching restart replay |
| Missing, blank or invalid input | 0 per case | No reservation/dispatch reached | None |
| Malformed/missing output or semantic rejection | 1 per case | Settled, liability 30 | Error code and null analysis; replacement cannot invent success |
| Missing ID/usage, invalid totals or model mismatch | 1 per case | Uncertain, liability 200 | None; restart cannot reconstruct |
| Timeout | 1 | Uncertain, liability 200 | None; no returned response |
| Changed valid replay after restart | 1 | Existing settlement remains 30 | Original pin unchanged; changed output refused |
| Failure after both writes, before commit | 1 | Transaction rolled back; 200 retained; recovery uncertain | None; receipt proof cannot rebuild missing output |
| Lost return after commit | 1 | Settled, liability 30 | Original persisted result recovered with matching proof |

The suite contains eight independent integration test methods, using the existing `sample()` fixture and validators by composition. It does not inherit older test classes. Parameterized variations are subtests rather than additional inherited test counts. SDK construction, photo dispatch, the legacy response processor, provider environment lookup and socket connection helper are blocked; the external offline runner additionally prohibits network socket audit events. No provider client, credentials or HTTP is used. Actual API calls: zero.

No automatic refund, release, redispatch or retry is performed. Each dispatched scenario explicitly verifies that dispatch, duplicate reservation and pre-dispatch release are refused, with unchanged stored rows; attempting fake resend also leaves its call count at one. The preparation flag is a caller attestation about worker quiescence, not system fencing. These tests concern local SQLite and injected exceptions, not a real process kill, power failure, disk exhaustion, backup recovery or distributed operation.

Before a real staging pilot, the remaining prerequisites are concrete operational and integration work:

1. Approve a production text dispatch design that deliberately replaces the unconditional gate only after independent review, with immutable request/model/rate/profile binding and text-specific token estimation calibrated to the intended real model.
2. Provide a controlled staging account, approved exact model, authoritative prices, hard budget controls, credential handling and a finite authorized live-call plan. Nothing in this rehearsal proves provider billing limits or actual charges.
3. Implement a reviewed transport and error boundary that dispatches once, authenticates and correlates real receipts, handles timeout uncertainty, and supplies trusted reconciliation evidence without automatic retry or refund.
4. Establish genuine worker fencing and code-version compatibility for migration, identify the actual private ledger path/permissions, and plan schema/binding preparation without older workers settling unbound results.
5. Integrate ledger backup/restore and retention/access controls, then validate restart and recovery on the staging storage under realistic interruption and storage failure conditions. Local transaction injection does not certify infrastructure durability.
6. Validate real method/source authenticity and written semantic quality using an approved evaluation set and human acceptance criteria. Fixed software fixtures establish contracts, not SLPS analysis quality.

This bounded rehearsal is complete when its eight tests and the existing offline regressions pass. Additional synthetic unit queues do not substitute for the staging prerequisites above.
