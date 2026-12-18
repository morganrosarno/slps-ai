# Trusted offline reservation recovery

`reserve(job, plan, persist_recovery=True)` stores the raw capability in
`budget_recovery` in the **same SQLite transaction** as the reservation. This is
an explicit private outbox, not encryption. It stores no photo, prompt, response
body, credential or provider configuration. The default remains `False` and
stores only the capability digest. Existing digest-only reservations cannot be
made recoverable after their capability is lost. The additive table does not
change the existing schema-version contract or default settlement API.

`PhotoBudget(..., persist_recovery=True)` opts a trusted Python caller into that
storage before dispatch. The public server is unchanged and stays fail-closed;
there is no new HTTP parameter, endpoint, provider call or configuration secret.
There is no automatic resend, recovery dispatch, receipt lookup, or retry.

## Operator procedure

1. Stop/quiesce every worker using this ledger before recovery. A live worker
   could otherwise already hold dispatch permission and send after recovery.
2. Reopen the same protected database with the same rates/profile. Identify the
   subrequest from private operational records; do not expose its capability.
3. Call `recover_for_reconciliation(subrequest_id)` locally. It returns a private
   `Reservation` whose repr omits the capability. Reserved and dispatched rows
   become uncertain atomically. An unknown outcome keeps its full liability,
   including a crash before dispatch: there is deliberately no inferred refund.
4. Obtain independent, trusted evidence binding the exact subrequest, receipt ID
   and usage. Call `reconcile_uncertain(reservation, receipt_id, usage,
   verify_receipt=verifier)`. The verifier receives those three values and must
   return the literal `True`. It must be fast, pure and local: it runs inside the
   SQLite write transaction; do not perform network I/O or ledger writes there.
   A missing/false/non-boolean/throwing verifier leaves liability unchanged.

The callback is an **application trust boundary**, not independent cryptographic
or provider verification. A callback that always returns True supplies no real
evidence. No verifier/provider adapter is supplied here. Never reconcile an
unknown outcome with invented or zero usage. Receipt validation, exact replay,
ledger-wide duplicate detection, and overage blocking remain in force. The
persisted recovered flag and the quarantine marker on the main reservation
enforce proof even with an original capability, after another restart, or if
only the outbox row is lost before or after reconciliation. The main-row marker
is retained in settled/overage states, including when those states are recovered. With a surviving private
capability, explicit trusted verification can still reconcile that uncertain row. Identical replay uses explicit reconciliation and proof;
a different receipt/usage conflicts. Released rows cannot be recovered.

Recovery can be repeated but cannot authorize dispatch or release. `settle`
cannot settle an uncertain row. The raw capability is retained privately for
explicit reconciliation/replay; no automatic retention deletion is introduced.
Never serialize the Reservation (`asdict` includes private fields), log it with
custom field introspection, or pass it through HTTP.

## Operational limits

The existing protected-path checks apply: private directory mode 0700, database
0600, no symlinks/hardlinks, and device/inode checks while the guard is live.
SQLite transactions are durable within the existing local storage assumptions;
this does not certify physical disk durability or an operational backup plan.
Backups must be coherent and protect the entire ledger and its raw outbox as
sensitive data. A DB copied/restored/rolled back between processes can lose new
reservations or recovered flags; inode guards do not detect historical rollback
at fresh startup. Do not run older application code against a recovered ledger:
it predates the proof requirement. Rollback/backup restoration needs trusted
operator accounting reconciliation before dispatch is enabled again.

Receipt uniqueness and budgets cover one ledger only. Separate/copied ledgers do
not deduplicate receipts or share a ceiling. The operator and any process with
access to the private database remain trusted. Untrusted users must not receive
this local recovery API. No new protection against a malicious database owner,
rollback, credential theft, or concurrent external provider activity is claimed.
The main-row quarantine marker protects selective outbox loss, including final
receipt replay; arbitrary corruption or a complete rollback can remove both records
and is outside this guarantee.
