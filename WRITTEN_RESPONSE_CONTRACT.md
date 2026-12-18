# Offline written response contract

`written_response_contract.process_written_response` accepts an existing frozen
`WrittenReservationPlan`, its `Reservation`, and a `WrittenResponseEnvelope`.
It never prepares a provider client, dispatches, changes application routes,
reads credentials, migrates a ledger or retries a request. Actual written
request dispatch remains blocked by the existing gate.

The envelope is supplied exclusively by a trusted server boundary. Its plan
digest, subrequest ID and exact requested model are local correlation labels,
not provider signatures. This helper does **not** authenticate a provider
receipt or establish that a response came from any provider. A real integration
would need independent provenance verification at that boundary. Only fake
fixtures have been exercised; no actual method qualification is implied.

The helper rechecks the sealed plan, budget configuration, reservation identity,
maximum cost, envelope binding and response model. A changed binding fails
without changing accounting state. The shared photo receipt parser checks token
types and totals; the helper rejects nonzero image/audio dimensions. Missing or
unusable receipt data quarantines a dispatched reservation as uncertain. It never
substitutes usage, creates receipt IDs or frees a reservation on a parsing error.

Accountable usage is settled before completion, refusal, JSON and written
semantic checks. An incomplete, refused or semantically invalid output may
therefore have a settled receipt and a real ledger cost while producing no
analysis. Overages retain actual usage and block the job through the existing
guard. Receipt reuse and conflicting replays use the guard's existing checks.
Semantic success is not an assurance that the reported situation is true.

Recovery is explicit and remains reconciliation-only. A caller first uses the
guard's recovery operation, then passes `reconcile=True`; recovered capabilities
require the existing trusted `verify_receipt` callback, including terminal
replays. The callback must independently verify the association and usage; it
must not merely return true in a real integration. This helper neither creates
that authority nor supplies an automatic verifier. Ordinary explicit uncertain
reconciliation follows the existing guard policy.

Tests use temporary, explicitly migrated SQLite ledgers, fake models, a fake
method and synthetic responses. They assert accounting and validation behavior,
not provider interoperability, live pricing or professional validity.

Replay idempotency covers accounting only: the guard binds receipt ID and usage
to the reservation, not output content. Replaying the same ID and usage with
changed valid output can return a different analysis; each output is validated
again. Durable output binding would be required before actual integration and
is deliberately absent from this offline helper.
