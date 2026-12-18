"""Durable, provider-neutral AI usage budget guard.

The guard is deliberately offline.  It contains no endpoint, SDK, credential,
transport, currency price, or provider call.  A future approved adapter may
dispatch only after ``begin_dispatch`` has durably changed a reservation from
``reserved`` to ``dispatched``.  A crash after that transition remains a
potential charge and therefore consumes the full reserved amount until a
usage receipt is reconciled.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time
from typing import Callable, Iterator


KINDS = frozenset({"vision", "transcription", "text"})
UNCERTAIN_REASONS = frozenset({
    "cancellation_after_dispatch",
    "operator_reconciliation_required",
    "provider_receipt_missing",
    "timeout",
    "transport_error",
})
RELEASE_REASONS = frozenset({"cancelled_before_dispatch", "superseded_before_dispatch"})
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_MAX_USAGE_VALUE = 1_000_000_000_000
_MAX_RATE_VALUE = 1_000_000_000_000


class BudgetGuardError(ValueError):
    """Sanitized, stable guard failure."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _fail(code: str, message: str) -> None:
    raise BudgetGuardError(code, message)


def _integer(value: object, *, minimum: int = 0, maximum: int = _MAX_USAGE_VALUE) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        _fail("budget_configuration_invalid", "Configurazione del budget AI non valida.")
    return value


def _identifier(value: object, label: str = "identifier") -> str:
    if not isinstance(value, str) or _ID_RE.fullmatch(value) is None:
        _fail("budget_identifier_invalid", f"{label} non valido.")
    return value


def _digest(value: object) -> str:
    if not isinstance(value, str) or _DIGEST_RE.fullmatch(value) is None:
        _fail("budget_binding_invalid", "Digest della sotto-richiesta non valido.")
    return value


def _canonical_digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _ceil_ratio(value: int, rate: int, denominator: int) -> int:
    if value == 0 or rate == 0:
        return 0
    return (value * rate + denominator - 1) // denominator


@dataclass(frozen=True)
class RateCard:
    """Integer rates in caller-defined micro-units, never a currency claim."""

    input_per_million: int
    output_per_million: int
    image_per_million: int
    audio_per_minute: int
    fixed_per_request: int = 0

    def __post_init__(self) -> None:
        for value in asdict(self).values():
            _integer(value, maximum=_MAX_RATE_VALUE)

    @property
    def fingerprint(self) -> str:
        return _canonical_digest(asdict(self))


@dataclass(frozen=True)
class Usage:
    input_units: int = 0
    output_units: int = 0
    image_units: int = 0
    audio_milliseconds: int = 0

    def __post_init__(self) -> None:
        for value in asdict(self).values():
            _integer(value)

    def cost(self, rates: RateCard) -> int:
        return (
            rates.fixed_per_request
            + _ceil_ratio(self.input_units, rates.input_per_million, 1_000_000)
            + _ceil_ratio(self.output_units, rates.output_per_million, 1_000_000)
            + _ceil_ratio(self.image_units, rates.image_per_million, 1_000_000)
            + _ceil_ratio(self.audio_milliseconds, rates.audio_per_minute, 60_000)
        )

    def within(self, maximum: "Usage") -> bool:
        return all(asdict(self)[key] <= value for key, value in asdict(maximum).items())


@dataclass(frozen=True)
class BudgetProfile:
    name: str
    ceiling: int
    max_subrequests: int
    max_vision: int
    max_transcription: int
    max_text: int = 0

    def __post_init__(self) -> None:
        _identifier(self.name, "profile")
        _integer(self.ceiling, minimum=1, maximum=_MAX_RATE_VALUE)
        _integer(self.max_subrequests, minimum=1, maximum=10_000)
        _integer(self.max_vision, maximum=self.max_subrequests)
        _integer(self.max_transcription, maximum=self.max_subrequests)
        _integer(self.max_text, maximum=self.max_subrequests)
        if self.max_vision + self.max_transcription + self.max_text < self.max_subrequests:
            _fail("budget_configuration_invalid", "Limiti delle sotto-richieste incoerenti.")

    @property
    def fingerprint(self) -> str:
        return _canonical_digest(self.persisted_values())

    def persisted_values(self) -> dict:
        values = asdict(self)
        if self.max_text == 0:
            del values["max_text"]
        return values


@dataclass(frozen=True)
class SubrequestPlan:
    kind: str
    ordinal: int
    binding_digest: str = field(repr=False)
    maximum_usage: Usage

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            _fail("budget_kind_invalid", "Tipo di sotto-richiesta non valido.")
        _integer(self.ordinal, minimum=1, maximum=10_000)
        _digest(self.binding_digest)
        if not isinstance(self.maximum_usage, Usage):
            _fail("budget_configuration_invalid", "Uso massimo non valido.")
        if self.kind == "text" and (self.maximum_usage.image_units or self.maximum_usage.audio_milliseconds):
            _fail("budget_configuration_invalid", "Uso testuale non valido.")

    def stable_id(self, job_id: str) -> str:
        _identifier(job_id, "job")
        value = {"binding": self.binding_digest, "job": job_id, "kind": self.kind, "ordinal": self.ordinal}
        return "srq_" + _canonical_digest(value)[:40]


@dataclass(frozen=True)
class Reservation:
    job_id: str
    subrequest_id: str
    kind: str
    ordinal: int
    reserved_cost: int
    capability: str = field(repr=False)


@dataclass(frozen=True)
class JobSnapshot:
    job_id: str
    status: str
    ceiling: int
    liability: int
    remaining: int
    subrequests: int
    vision: int
    transcription: int
    unresolved: int


@dataclass(frozen=True)
class TextJobSnapshot(JobSnapshot):
    """Schema 3 counters; legacy snapshot shape remains unchanged."""

    text: int = 0


@dataclass(frozen=True)
class ReceiptMetadata:
    """Sanitized durable outcome; raw receipt IDs and detailed usage stay private."""

    subrequest_id: str
    state: str
    receipt_id_digest: str
    receipt_digest: str
    actual_cost: int


class AIBudgetGuard:
    """SQLite-backed reserve/dispatch/reconcile state machine."""

    def __init__(self, database_path: str | Path, *, rates: RateCard,
                 profile: BudgetProfile, clock: Callable[[], float] = time.time):
        if not isinstance(rates, RateCard) or not isinstance(profile, BudgetProfile) or not callable(clock):
            _fail("budget_configuration_invalid", "Configurazione del budget AI non valida.")
        path = Path(database_path)
        if not path.is_absolute() or path.name in {"", ".", ".."}:
            _fail("budget_configuration_invalid", "Percorso del registro budget non valido.")
        path = Path(os.path.abspath(os.fspath(path)))
        self.path, self.rates, self.profile, self.clock = path, rates, profile, clock
        self._file_identity: tuple[int, int] | None = None
        self._ancestor_identities: tuple[tuple[Path, int, int], ...] = ()
        self._prepare_storage()
        self._initialize()

    @staticmethod
    def _storage_unavailable() -> None:
        raise BudgetGuardError(
            "budget_storage_unavailable", "Registro budget non disponibile."
        ) from None

    @staticmethod
    def _path_components(path: Path) -> tuple[Path, ...]:
        current = Path(path.anchor)
        components = [current]
        for part in path.parts[1:]:
            current = current / part
            components.append(current)
        return tuple(components)

    def _prepare_storage(self) -> None:
        descriptor: int | None = None
        try:
            components = self._path_components(self.path.parent)
            for component in components:
                try:
                    details = os.lstat(component)
                except FileNotFoundError:
                    os.mkdir(component, 0o700)
                    details = os.lstat(component)
                if stat.S_ISLNK(details.st_mode) or not stat.S_ISDIR(details.st_mode):
                    raise OSError
            parent = os.lstat(self.path.parent)
            if stat.S_IMODE(parent.st_mode) != 0o700:
                raise OSError

            try:
                details = os.lstat(self.path)
            except FileNotFoundError:
                flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
                if hasattr(os, "O_NOFOLLOW"):
                    flags |= os.O_NOFOLLOW
                descriptor = os.open(self.path, flags, 0o600)
                os.fchmod(descriptor, 0o600)
                os.fsync(descriptor)
                details = os.fstat(descriptor)
                os.close(descriptor)
                descriptor = None
                directory_flags = os.O_RDONLY
                if hasattr(os, "O_DIRECTORY"):
                    directory_flags |= os.O_DIRECTORY
                if hasattr(os, "O_NOFOLLOW"):
                    directory_flags |= os.O_NOFOLLOW
                parent_descriptor = os.open(self.path.parent, directory_flags)
                try:
                    os.fsync(parent_descriptor)
                finally:
                    os.close(parent_descriptor)
            self._assert_safe_file_details(details)
            self._file_identity = (details.st_dev, details.st_ino)
            self._ancestor_identities = tuple(
                (component, item.st_dev, item.st_ino)
                for component in components
                for item in (os.lstat(component),)
            )
            self._assert_storage_identity()
        except (OSError, ValueError):
            self._storage_unavailable()
        finally:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass

    @staticmethod
    def _assert_safe_file_details(details: os.stat_result) -> None:
        if (stat.S_ISLNK(details.st_mode) or not stat.S_ISREG(details.st_mode)
                or details.st_nlink != 1 or stat.S_IMODE(details.st_mode) != 0o600):
            raise OSError

    def _assert_storage_identity(self) -> None:
        if self._file_identity is None or not self._ancestor_identities:
            raise OSError
        for component, device, inode in self._ancestor_identities:
            details = os.lstat(component)
            if (stat.S_ISLNK(details.st_mode) or not stat.S_ISDIR(details.st_mode)
                    or (details.st_dev, details.st_ino) != (device, inode)):
                raise OSError
        parent = os.lstat(self.path.parent)
        if stat.S_IMODE(parent.st_mode) != 0o700:
            raise OSError
        details = os.lstat(self.path)
        self._assert_safe_file_details(details)
        if (details.st_dev, details.st_ino) != self._file_identity:
            raise OSError

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection: sqlite3.Connection | None = None
        try:
            self._assert_storage_identity()
            connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            self._assert_storage_identity()
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name='budget_meta'").fetchone():
                self._schema_version(connection)
            yield connection
            self._assert_storage_identity()
        except BudgetGuardError:
            raise
        except (OSError, sqlite3.Error):
            self._storage_unavailable()
        finally:
            if connection is not None:
                try:
                    connection.close()
                    self._assert_storage_identity()
                except (OSError, sqlite3.Error):
                    self._storage_unavailable()

    @contextmanager
    def _transaction(self, *, exclusive: bool = False) -> Iterator[sqlite3.Connection]:
        with self._connection() as connection:
            try:
                connection.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN IMMEDIATE")
                yield connection
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def _initialize(self) -> None:
        with self._transaction() as connection:
            schema = """
                CREATE TABLE IF NOT EXISTS budget_meta (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    schema_version INTEGER NOT NULL,
                    rate_fingerprint TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS budget_jobs (
                    job_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL CHECK (status IN ('open', 'blocked')),
                    profile_fingerprint TEXT NOT NULL,
                    profile_json TEXT NOT NULL,
                    ceiling INTEGER NOT NULL,
                    max_subrequests INTEGER NOT NULL,
                    max_vision INTEGER NOT NULL,
                    max_transcription INTEGER NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS budget_subrequests (
                    subrequest_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL REFERENCES budget_jobs(job_id),
                    kind TEXT NOT NULL CHECK (kind IN ('vision', 'transcription')),
                    ordinal INTEGER NOT NULL,
                    binding_digest TEXT NOT NULL,
                    maximum_usage_json TEXT NOT NULL,
                    reserved_cost INTEGER NOT NULL,
                    actual_usage_json TEXT,
                    actual_cost INTEGER,
                    receipt_id_digest TEXT,
                    receipt_digest TEXT,
                    state TEXT NOT NULL CHECK (state IN
                        ('reserved', 'dispatched', 'uncertain', 'settled', 'released', 'overage')),
                    capability_digest TEXT NOT NULL,
                    reason_code TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    CHECK ((receipt_id_digest IS NULL) = (receipt_digest IS NULL)),
                    CHECK ((state IN ('settled', 'overage')) = (receipt_digest IS NOT NULL)),
                    CHECK ((state IN ('settled', 'overage')) = (actual_cost IS NOT NULL)),
                    CHECK ((state IN ('settled', 'overage')) = (actual_usage_json IS NOT NULL)),
                    UNIQUE(job_id, kind, ordinal)
                );
                CREATE INDEX IF NOT EXISTS budget_subrequests_job ON budget_subrequests(job_id);
                CREATE TABLE IF NOT EXISTS budget_recovery (
                    subrequest_id TEXT PRIMARY KEY REFERENCES budget_subrequests(subrequest_id),
                    capability TEXT NOT NULL,
                    recovered INTEGER NOT NULL DEFAULT 0 CHECK (recovered IN (0, 1))
                );
            """
            self._legacy_schema = schema
            for statement in schema.split(";"):
                if statement.strip():
                    connection.execute(statement)
            row = connection.execute("SELECT * FROM budget_meta WHERE singleton = 1").fetchone()
            expected = (2, self.rates.fingerprint)
            if row is None:
                connection.execute(
                    "INSERT INTO budget_meta(singleton, schema_version, rate_fingerprint) VALUES(1, ?, ?)",
                    expected,
                )
            elif row["schema_version"] not in {2, 3} or row["rate_fingerprint"] != self.rates.fingerprint:
                _fail("budget_configuration_conflict", "Configurazione diversa dal registro budget esistente.")

    def _schema_version(self, connection: sqlite3.Connection) -> int:
        row = connection.execute("SELECT * FROM budget_meta WHERE singleton=1").fetchone()
        if row is None or row["schema_version"] not in {2, 3} or row["rate_fingerprint"] != self.rates.fingerprint:
            _fail("budget_configuration_conflict", "Configurazione diversa dal registro budget esistente.")
        return row["schema_version"]

    def migrate_text_schema(self, *, workers_quiescent: bool = False) -> None:
        """Trusted offline maintenance; caller must stop ALL workers first.

        Strict True attests quiescence; it does not detect running workers.
        SQLite EXCLUSIVE serializes the atomic rebuild. No dispatch is enabled.
        """
        if workers_quiescent is not True:
            _fail("budget_migration_quiescence_required", "Arrestare i worker prima della migrazione.")
        with self._transaction(exclusive=True) as connection:
            version = self._schema_version(connection)
            self._validate_migration(connection)
            if version == 3:
                return
            # Refuse extensions rather than silently discarding their semantics.
            with sqlite3.connect(":memory:") as reference:
                for statement in self._legacy_schema.split(";"):
                    if statement.strip():
                        reference.execute(statement)
                def schema_rows(db):
                    return [(r[0], r[1], " ".join(r[2].split())) for r in db.execute(
                        "SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type,name"
                    )]
                if schema_rows(connection) != schema_rows(reference):
                    _fail("budget_migration_invalid", "Schema del registro non supportato per la migrazione.")
                # Build from the canonical reference, never the accepted legacy
                # spelling: normalized comparison permits harmless whitespace.
                source_sql = reference.execute(
                    "SELECT sql FROM sqlite_master WHERE name='budget_subrequests'"
                ).fetchone()[0]
            replacement = source_sql.replace("CREATE TABLE budget_subrequests", "CREATE TABLE budget_subrequests_v3", 1)
            kind_check = "CHECK (kind IN ('vision', 'transcription', 'text'))"
            replacement = replacement.replace("CHECK (kind IN ('vision', 'transcription'))", kind_check, 1)
            connection.execute(replacement)
            connection.execute("INSERT INTO budget_subrequests_v3 SELECT * FROM budget_subrequests")
            connection.execute("""CREATE TABLE budget_recovery_v3 (
                subrequest_id TEXT PRIMARY KEY REFERENCES budget_subrequests_v3(subrequest_id),
                capability TEXT NOT NULL,
                recovered INTEGER NOT NULL DEFAULT 0 CHECK (recovered IN (0, 1)))""")
            connection.execute("INSERT INTO budget_recovery_v3 SELECT * FROM budget_recovery")
            connection.execute("DROP TABLE budget_recovery")
            connection.execute("DROP TABLE budget_subrequests")
            connection.execute("ALTER TABLE budget_subrequests_v3 RENAME TO budget_subrequests")
            connection.execute("ALTER TABLE budget_recovery_v3 RENAME TO budget_recovery")
            resulting_sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE name='budget_subrequests'"
            ).fetchone()[0]
            if kind_check not in resulting_sql:
                _fail("budget_migration_invalid", "CHECK del registro migrato non valido.")
            connection.execute("CREATE INDEX budget_subrequests_job ON budget_subrequests(job_id)")
            connection.execute("ALTER TABLE budget_jobs ADD COLUMN max_text INTEGER NOT NULL DEFAULT 0 CHECK (max_text >= 0 AND max_text <= max_subrequests)")
            connection.execute("UPDATE budget_meta SET schema_version=3 WHERE singleton=1")
            self._validate_migration(connection)

    def _validate_migration(self, connection: sqlite3.Connection) -> None:
        """Reject corrupt input before DDL; check copied accounting before commit."""
        def invalid():
            _fail("budget_migration_invalid", "Invarianti del registro non valide per la migrazione.")
        try:
            if [tuple(r) for r in connection.execute("PRAGMA integrity_check")] != [("ok",)]:
                invalid()
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                invalid()
            if connection.execute("SELECT 1 FROM budget_subrequests WHERE receipt_id_digest IS NOT NULL GROUP BY receipt_id_digest HAVING COUNT(*)>1").fetchone():
                invalid()
            version = self._schema_version(connection)
            for job in connection.execute("SELECT * FROM budget_jobs"):
                values = json.loads(job["profile_json"])
                profile = BudgetProfile(**values)
                if (profile.fingerprint != job["profile_fingerprint"]
                        or any(job[key] != getattr(profile, key) for key in
                               ("ceiling", "max_subrequests", "max_vision", "max_transcription"))
                        or (version == 3 and job["max_text"] != profile.max_text)
                        or (version == 2 and profile.max_text)):
                    invalid()
                counts = dict(connection.execute("SELECT kind,COUNT(*) FROM budget_subrequests WHERE job_id=? GROUP BY kind", (job["job_id"],)).fetchall())
                if sum(counts.values()) > profile.max_subrequests or any(
                        kind not in KINDS or count > getattr(profile, "max_" + kind)
                        for kind, count in counts.items()):
                    invalid()
                if connection.execute("SELECT 1 FROM budget_subrequests WHERE job_id=? AND state='overage'", (job["job_id"],)).fetchone() and job["status"] != "blocked":
                    invalid()
                liability = connection.execute("SELECT COALESCE(SUM(CASE WHEN state IN ('reserved','dispatched','uncertain') THEN reserved_cost WHEN state IN ('settled','overage') THEN actual_cost ELSE 0 END),0) FROM budget_subrequests WHERE job_id=?", (job["job_id"],)).fetchone()[0]
                if liability > job["ceiling"] and job["status"] != "blocked":
                    invalid()
            for row in connection.execute("SELECT * FROM budget_subrequests"):
                maximum = Usage(**json.loads(row["maximum_usage_json"]))
                plan = SubrequestPlan(row["kind"], row["ordinal"], row["binding_digest"], maximum)
                if (plan.stable_id(row["job_id"]) != row["subrequest_id"]
                        or maximum.cost(self.rates) != row["reserved_cost"]
                        or row["reserved_cost"] <= 0):
                    invalid()
                _digest(row["capability_digest"])
                if row["actual_usage_json"] is not None:
                    actual = Usage(**json.loads(row["actual_usage_json"]))
                    _digest(row["receipt_digest"])
                    _digest(row["receipt_id_digest"])
                    over = not actual.within(maximum) or actual.cost(self.rates) > row["reserved_cost"]
                    if row["actual_cost"] != actual.cost(self.rates) or (row["state"] == "overage") != over:
                        invalid()
            for row in connection.execute("SELECT s.*,r.capability,r.recovered FROM budget_recovery r JOIN budget_subrequests s ON s.subrequest_id=r.subrequest_id"):
                if hashlib.sha256(row["capability"].encode()).hexdigest() != row["capability_digest"]:
                    invalid()
                if row["recovered"] and (row["state"] in {"reserved", "dispatched", "released"} or row["reason_code"] != "operator_reconciliation_required"):
                    invalid()
        except (TypeError, KeyError, AttributeError, json.JSONDecodeError, BudgetGuardError):
            invalid()

    def start_job(self, job_id: str, *, profile: BudgetProfile | None = None) -> JobSnapshot:
        job_id = _identifier(job_id, "job")
        selected = self.profile if profile is None else profile
        if not isinstance(selected, BudgetProfile):
            _fail("budget_configuration_invalid", "Profilo del lavoro non valido.")
        with self._transaction() as connection:
            version = self._schema_version(connection)
            if selected.max_text and version != 3:
                _fail("budget_text_schema_required", "Migrazione esplicita del registro richiesta.")
            inserted = connection.execute(
                """INSERT OR IGNORE INTO budget_jobs(
                    job_id, status, profile_fingerprint, profile_json, ceiling,
                    max_subrequests, max_vision, max_transcription, created_at
                ) VALUES(?, 'open', ?, ?, ?, ?, ?, ?, ?)""",
                (job_id, selected.fingerprint,
                 json.dumps(selected.persisted_values(), sort_keys=True, separators=(",", ":")),
                 selected.ceiling, selected.max_subrequests, selected.max_vision,
                 selected.max_transcription, self._now()),
            )
            if version == 3 and inserted.rowcount == 1:
                connection.execute("UPDATE budget_jobs SET max_text=? WHERE job_id=?", (selected.max_text, job_id))
            row = connection.execute("SELECT profile_fingerprint FROM budget_jobs WHERE job_id=?", (job_id,)).fetchone()
            if row["profile_fingerprint"] != selected.fingerprint:
                _fail("budget_profile_conflict", "Profilo diverso dal lavoro budget esistente.")
            return self._snapshot(connection, job_id)

    def reserve(self, job_id: str, plan: SubrequestPlan, *,
                persist_recovery: bool = False) -> Reservation:
        if type(persist_recovery) is not bool:
            _fail("budget_configuration_invalid", "Opzione di recupero non valida.")
        job_id = _identifier(job_id, "job")
        if not isinstance(plan, SubrequestPlan):
            _fail("budget_configuration_invalid", "Piano della sotto-richiesta non valido.")
        subrequest_id = plan.stable_id(job_id)
        reserved_cost = plan.maximum_usage.cost(self.rates)
        if reserved_cost <= 0:
            _fail("budget_reservation_invalid", "La riserva deve essere positiva.")
        capability = secrets.token_urlsafe(32)
        capability_digest = hashlib.sha256(capability.encode()).hexdigest()
        now = self._now()
        with self._transaction() as connection:
            job = connection.execute("SELECT * FROM budget_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if job is None:
                _fail("budget_job_missing", "Lavoro budget non inizializzato.")
            if job["status"] != "open":
                _fail("budget_job_blocked", "Lavoro budget bloccato.")
            if connection.execute("SELECT 1 FROM budget_subrequests WHERE subrequest_id = ?", (subrequest_id,)).fetchone():
                _fail("budget_subrequest_already_recorded", "Sotto-richiesta già registrata; riconciliare prima di ritentare.")
            snapshot = self._snapshot(connection, job_id)
            if plan.kind == "text" and self._schema_version(connection) != 3:
                _fail("budget_text_schema_required", "Migrazione esplicita del registro richiesta.")
            kind_count = connection.execute(
                "SELECT COUNT(*) FROM budget_subrequests WHERE job_id=? AND kind=?",
                (job_id, plan.kind),
            ).fetchone()[0]
            kind_limit = job["max_" + plan.kind]
            if snapshot.subrequests >= job["max_subrequests"] or kind_count >= kind_limit:
                _fail("budget_call_limit_reached", "Limite delle sotto-richieste raggiunto.")
            if snapshot.liability + reserved_cost > job["ceiling"]:
                _fail("budget_ceiling_exceeded", "Budget residuo insufficiente per la sotto-richiesta.")
            try:
                connection.execute("""
                    INSERT INTO budget_subrequests(
                        subrequest_id, job_id, kind, ordinal, binding_digest, maximum_usage_json,
                        reserved_cost, state, capability_digest, created_at, updated_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?, ?)
                """, (subrequest_id, job_id, plan.kind, plan.ordinal, plan.binding_digest,
                      self._usage_json(plan.maximum_usage), reserved_cost, capability_digest, now, now))
            except sqlite3.IntegrityError:
                _fail("budget_ordinal_conflict", "Ordinale della sotto-richiesta già utilizzato.")
            if persist_recovery:
                connection.execute(
                    "INSERT INTO budget_recovery(subrequest_id, capability) VALUES(?, ?)",
                    (subrequest_id, capability),
                )
        return Reservation(job_id, subrequest_id, plan.kind, plan.ordinal, reserved_cost, capability)

    def recover_for_reconciliation(self, subrequest_id: str) -> Reservation:
        """Trusted local recovery only; quarantine even pre-dispatch crash gaps.

        No dispatch/release is permitted after recovery. This returns a private
        capability, never an HTTP value. Missing opt-in records cannot recover.
        """
        if (not isinstance(subrequest_id, str) or len(subrequest_id) != 44
                or not subrequest_id.startswith("srq_")):
            _fail("budget_identifier_invalid", "Identificativo sotto-richiesta non valido.")
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT s.*, r.capability FROM budget_subrequests s JOIN budget_recovery r "
                "ON r.subrequest_id=s.subrequest_id WHERE s.subrequest_id=?",
                (subrequest_id,),
            ).fetchone()
            if row is None:
                _fail("budget_recovery_unavailable", "Recupero della riserva non disponibile.")
            reservation = Reservation(row["job_id"], row["subrequest_id"], row["kind"],
                                      row["ordinal"], row["reserved_cost"], row["capability"])
            self._authorized_row(connection, reservation)
            if row["state"] not in {"reserved", "dispatched", "uncertain", "settled", "overage"}:
                _fail("budget_state_conflict", "Stato della sotto-richiesta non recuperabile.")
            connection.execute("UPDATE budget_recovery SET recovered=1 WHERE subrequest_id=?", (subrequest_id,))
            if row["state"] in {"reserved", "dispatched", "uncertain", "settled", "overage"}:
                connection.execute(
                    "UPDATE budget_subrequests SET state=CASE WHEN state IN ('reserved','dispatched') "
                    "THEN 'uncertain' ELSE state END, "
                    "reason_code='operator_reconciliation_required', updated_at=? WHERE subrequest_id=?",
                    (self._now(), subrequest_id),
                )
            return reservation

    def begin_dispatch(self, reservation: Reservation) -> None:
        self._transition(reservation, "reserved", "dispatched")

    def release_before_dispatch(self, reservation: Reservation, reason_code: str) -> None:
        if reason_code not in RELEASE_REASONS:
            _fail("budget_reason_invalid", "Motivo di rilascio non valido.")
        self._transition(reservation, "reserved", "released", reason_code=reason_code)

    def mark_uncertain(self, reservation: Reservation, reason_code: str) -> None:
        if reason_code not in UNCERTAIN_REASONS:
            _fail("budget_reason_invalid", "Motivo dell'esito incerto non valido.")
        self._transition(reservation, "dispatched", "uncertain", reason_code=reason_code)

    def settle(self, reservation: Reservation, receipt_id: str, usage: Usage) -> ReceiptMetadata:
        return self._settle(reservation, receipt_id, usage, expected_states=("dispatched",))

    def reconcile_uncertain(self, reservation: Reservation, receipt_id: str,
                            usage: Usage, *,
                            verify_receipt: Callable[[str, str, Usage], bool] | None = None) -> ReceiptMetadata:
        return self._settle(reservation, receipt_id, usage, expected_states=("uncertain",),
                            verify_receipt=verify_receipt)

    def snapshot(self, job_id: str) -> JobSnapshot:
        job_id = _identifier(job_id, "job")
        with self._connection() as connection:
            return self._snapshot(connection, job_id)

    def subrequest_state(self, subrequest_id: str) -> str:
        if not isinstance(subrequest_id, str) or not subrequest_id.startswith("srq_"):
            _fail("budget_identifier_invalid", "Identificativo sotto-richiesta non valido.")
        with self._connection() as connection:
            row = connection.execute("SELECT state FROM budget_subrequests WHERE subrequest_id = ?", (subrequest_id,)).fetchone()
        if row is None:
            _fail("budget_subrequest_missing", "Sotto-richiesta non trovata.")
        return row["state"]

    def receipt(self, subrequest_id: str) -> ReceiptMetadata:
        if (not isinstance(subrequest_id, str) or not subrequest_id.startswith("srq_")
                or len(subrequest_id) != 44):
            _fail("budget_identifier_invalid", "Identificativo sotto-richiesta non valido.")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM budget_subrequests WHERE subrequest_id=?", (subrequest_id,)
            ).fetchone()
            if row is None or row["receipt_digest"] is None:
                _fail("budget_receipt_missing", "Ricevuta di utilizzo non trovata.")
            return self._receipt_metadata(row)

    def _settle(self, reservation: Reservation, receipt_id: str, usage: Usage, *,
                expected_states: tuple[str, ...],
                verify_receipt: Callable[[str, str, Usage], bool] | None = None,
                _bind_result=None) -> ReceiptMetadata:
        if not isinstance(usage, Usage):
            _fail("budget_usage_invalid", "Ricevuta di utilizzo non valida.")
        receipt_id = _identifier(receipt_id, "receipt")
        receipt_id_digest = _canonical_digest({"receipt_id": receipt_id})
        receipt_digest = _canonical_digest({
            "receipt_id": receipt_id,
            "subrequest_id": reservation.subrequest_id if isinstance(reservation, Reservation) else None,
            "usage": asdict(usage),
        })
        with self._transaction() as connection:
            row = self._authorized_row(connection, reservation)
            recovery = connection.execute(
                "SELECT recovered FROM budget_recovery WHERE subrequest_id=?",
                (row["subrequest_id"],),
            ).fetchone()
            if (row["reason_code"] == "operator_reconciliation_required"
                    or (recovery is not None and recovery["recovered"])):
                # Enforced from durable state, including holders of old capabilities.
                # The callback is trusted local verification, not a provider oracle.
                try:
                    verified = (callable(verify_receipt) and
                                verify_receipt(row["subrequest_id"], receipt_id, usage) is True)
                except Exception:
                    verified = False
                if not verified:
                    _fail("budget_receipt_unverified", "Ricevuta non verificata per la riconciliazione.")
            # BEGIN IMMEDIATE serializes this ledger-wide claim with settlement.
            # Check before replay too: older ledgers may already contain reuse.
            if connection.execute(
                "SELECT 1 FROM budget_subrequests WHERE receipt_id_digest=? AND subrequest_id<>? LIMIT 1",
                (receipt_id_digest, row["subrequest_id"]),
            ).fetchone() is not None:
                _fail("budget_receipt_conflict", "Ricevuta già associata a un'altra sotto-richiesta.")
            if row["state"] in {"settled", "overage"}:
                if (secrets.compare_digest(row["receipt_id_digest"], receipt_id_digest)
                        and secrets.compare_digest(row["receipt_digest"], receipt_digest)):
                    if _bind_result is not None:
                        _bind_result(connection, row, True, bool(recovery and recovery["recovered"]))
                    return self._receipt_metadata(row)
                _fail("budget_receipt_conflict", "Ricevuta diversa per la sotto-richiesta già riconciliata.")
            if row["state"] not in expected_states:
                _fail("budget_state_conflict", "Stato della sotto-richiesta non riconciliabile.")
            maximum = Usage(**json.loads(row["maximum_usage_json"]))
            actual_cost = usage.cost(self.rates)
            now = self._now()
            if not usage.within(maximum) or actual_cost > row["reserved_cost"]:
                connection.execute(
                    "UPDATE budget_subrequests SET state='overage', actual_usage_json=?, actual_cost=?, receipt_id_digest=?, receipt_digest=?, reason_code=CASE WHEN reason_code='operator_reconciliation_required' THEN reason_code ELSE 'usage_exceeds_reservation' END, updated_at=? WHERE subrequest_id=?",
                    (self._usage_json(usage), actual_cost, receipt_id_digest, receipt_digest,
                     now, reservation.subrequest_id),
                )
                connection.execute("UPDATE budget_jobs SET status='blocked' WHERE job_id=?", (reservation.job_id,))
            else:
                connection.execute(
                    "UPDATE budget_subrequests SET state='settled', actual_usage_json=?, actual_cost=?, receipt_id_digest=?, receipt_digest=?, reason_code=CASE WHEN reason_code='operator_reconciliation_required' THEN reason_code ELSE NULL END, updated_at=? WHERE subrequest_id=?",
                    (self._usage_json(usage), actual_cost, receipt_id_digest, receipt_digest,
                     now, reservation.subrequest_id),
                )
            persisted = connection.execute(
                "SELECT * FROM budget_subrequests WHERE subrequest_id=?",
                (reservation.subrequest_id,),
            ).fetchone()
            if _bind_result is not None:
                _bind_result(connection, persisted, False, bool(recovery and recovery["recovered"]))
            return self._receipt_metadata(persisted)

    def _transition(self, reservation: Reservation, expected: str, target: str, *, reason_code: str | None = None) -> None:
        with self._transaction() as connection:
            row = self._authorized_row(connection, reservation)
            if row["state"] != expected:
                _fail("budget_state_conflict", "Transizione della sotto-richiesta non valida.")
            connection.execute(
                "UPDATE budget_subrequests SET state=?, reason_code=?, updated_at=? WHERE subrequest_id=?",
                (target, reason_code, self._now(), reservation.subrequest_id),
            )

    def _authorized_row(self, connection: sqlite3.Connection, reservation: Reservation) -> sqlite3.Row:
        if not isinstance(reservation, Reservation) or not isinstance(reservation.capability, str):
            _fail("budget_capability_invalid", "Capacità della riserva non valida.")
        row = connection.execute(
            "SELECT * FROM budget_subrequests WHERE subrequest_id=? AND job_id=?",
            (reservation.subrequest_id, reservation.job_id),
        ).fetchone()
        digest = hashlib.sha256(reservation.capability.encode()).hexdigest()
        if row is None or not secrets.compare_digest(row["capability_digest"], digest):
            _fail("budget_capability_invalid", "Capacità della riserva non valida.")
        if row["kind"] != reservation.kind or row["ordinal"] != reservation.ordinal or row["reserved_cost"] != reservation.reserved_cost:
            _fail("budget_capability_invalid", "Capacità della riserva non valida.")
        return row

    def _snapshot(self, connection: sqlite3.Connection, job_id: str) -> JobSnapshot:
        job = connection.execute("SELECT * FROM budget_jobs WHERE job_id=?", (job_id,)).fetchone()
        if job is None:
            _fail("budget_job_missing", "Lavoro budget non inizializzato.")
        row = connection.execute("""
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN kind='text' THEN 1 ELSE 0 END) AS text,
                   SUM(CASE WHEN kind='vision' THEN 1 ELSE 0 END) AS vision,
                   SUM(CASE WHEN kind='transcription' THEN 1 ELSE 0 END) AS transcription,
                   SUM(CASE WHEN state IN ('reserved','dispatched','uncertain') THEN reserved_cost
                            WHEN state IN ('settled','overage') THEN actual_cost ELSE 0 END) AS liability,
                   SUM(CASE WHEN state IN ('dispatched','uncertain','overage') THEN 1 ELSE 0 END) AS unresolved
              FROM budget_subrequests WHERE job_id=?
        """, (job_id,)).fetchone()
        liability = int(row["liability"] or 0)
        snapshot_type = TextJobSnapshot if self._schema_version(connection) == 3 else JobSnapshot
        extra = {"text": int(row["text"] or 0)} if snapshot_type is TextJobSnapshot else {}
        return snapshot_type(job_id, job["status"], job["ceiling"], liability,
                           max(0, job["ceiling"] - liability), int(row["total"] or 0),
                           int(row["vision"] or 0), int(row["transcription"] or 0),
                           int(row["unresolved"] or 0), **extra)

    @staticmethod
    def _receipt_metadata(row: sqlite3.Row) -> ReceiptMetadata:
        return ReceiptMetadata(
            subrequest_id=row["subrequest_id"],
            state=row["state"],
            receipt_id_digest=row["receipt_id_digest"],
            receipt_digest=row["receipt_digest"],
            actual_cost=int(row["actual_cost"]),
        )

    def _now(self) -> float:
        try:
            value = self.clock()
        except Exception:
            _fail("budget_clock_invalid", "Orologio del budget non disponibile.")
        if type(value) not in {int, float} or not math.isfinite(value) or value < 0:
            _fail("budget_clock_invalid", "Orologio del budget non valido.")
        return float(value)

    @staticmethod
    def _usage_json(usage: Usage) -> str:
        return json.dumps(asdict(usage), sort_keys=True, separators=(",", ":"))
