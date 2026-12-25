"""Persist release metadata and apply generation-checked changes atomically."""

from contextlib import ExitStack, closing, contextmanager
from functools import partial
import json
from pathlib import Path
import sqlite3

from . import quality, regression, retrieval
from ._data import IndexGateError, canonical_json, text_digest, validate_text

__all__ = ["IndexGateError", "Store"]

_REGISTRY_VERSION = 1
_SCHEMA = (
    """
    CREATE TABLE artifacts (
        content_id TEXT PRIMARY KEY,
        sha256 TEXT NOT NULL,
        document_count INTEGER NOT NULL CHECK (document_count > 0)
    )
    """,
    """
    CREATE TABLE channel (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        active_id TEXT REFERENCES artifacts(content_id),
        generation INTEGER NOT NULL CHECK (generation >= 0),
        suite_id TEXT NOT NULL,
        suite_payload TEXT NOT NULL,
        policy_id TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE reports (
        report_id TEXT PRIMARY KEY,
        payload TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE events (
        generation INTEGER PRIMARY KEY CHECK (generation > 0),
        from_id TEXT REFERENCES artifacts(content_id),
        to_id TEXT NOT NULL REFERENCES artifacts(content_id),
        action TEXT NOT NULL CHECK (action IN ('promote', 'rollback')),
        report_id TEXT REFERENCES reports(report_id)
    )
    """,
)


def _is_digest(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _payload(raw: str, digest: str, kind: str):
    if not isinstance(raw, str) or text_digest(raw) != digest:
        raise IndexGateError("integrity_error", f"Stored {kind} checksum does not match")
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise IndexGateError("integrity_error", f"Stored {kind} is invalid") from error


def _status(channel: sqlite3.Row) -> dict:
    return {
        key: channel[key] for key in ("active_id", "generation", "suite_id", "policy_id")
    }


def _event(row: sqlite3.Row) -> dict:
    return {"active_id": row["to_id"], **dict(row)}


def _rank_ids(db: sqlite3.Connection, query: str) -> list[str]:
    return [row["doc_id"] for row in retrieval.rank(db, query, quality.K)]


class Store:
    """A single local release channel with a fixed evaluation suite."""

    def __init__(self, state: Path):
        self.state = Path(state).resolve()
        self.registry = self.state / "registry.sqlite"
        self.artifacts = self.state / "artifacts"

    @contextmanager
    def _transaction(self, *, write: bool = False, initialize: bool = False):
        try:
            if initialize:
                self.state.mkdir(parents=True, exist_ok=True)
            elif not self.registry.exists():
                raise IndexGateError("not_initialized", "Initialize the release channel first")
            mode = "rwc" if initialize else "rw" if write else "ro"
            uri = self.registry.as_uri() + f"?mode={mode}"
            with closing(sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys = ON")
                with db:
                    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    (version,) = db.execute("PRAGMA user_version").fetchone()
                    if version == 0:
                        if not initialize:
                            raise IndexGateError(
                                "not_initialized", "Initialize the release channel first"
                            )
                        for statement in _SCHEMA:
                            db.execute(statement)
                        db.execute(f"PRAGMA user_version = {_REGISTRY_VERSION}")
                    elif version != _REGISTRY_VERSION:
                        raise IndexGateError("integrity_error", "Registry schema is unsupported")
                    yield db
        except sqlite3.Error as error:
            code = getattr(error, "sqlite_errorcode", 0) & 0xFF
            if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                raise IndexGateError(
                    "integrity_error", "Registry or index data are invalid"
                ) from error
            raise IndexGateError("storage_error", "Release state operation failed") from error
        except OSError as error:
            raise IndexGateError("storage_error", "Release state is unavailable") from error

    @staticmethod
    def _channel(db: sqlite3.Connection) -> sqlite3.Row:
        channel = db.execute("SELECT * FROM channel WHERE singleton = 1").fetchone()
        if channel is None or channel["policy_id"] != quality.POLICY_ID:
            raise IndexGateError("integrity_error", "Release channel metadata is invalid")
        return channel

    @staticmethod
    def _artifact(
        db: sqlite3.Connection, content_id: str, *, required: bool = False
    ) -> sqlite3.Row:
        artifact = db.execute(
            "SELECT * FROM artifacts WHERE content_id = ?", (content_id,)
        ).fetchone()
        if artifact is None:
            if required:
                raise IndexGateError("integrity_error", "Registered index artifact is missing")
            raise IndexGateError("not_found", "Index version was not found")
        if not _is_digest(artifact["content_id"]) or not _is_digest(artifact["sha256"]):
            raise IndexGateError("integrity_error", "Index artifact metadata is invalid")
        return artifact

    def _artifact_path(self, artifact: sqlite3.Row) -> Path:
        return self.artifacts / f"{artifact['content_id']}.sqlite"

    def _verify_artifact(self, artifact: sqlite3.Row) -> None:
        retrieval.verify_artifact(self._artifact_path(artifact), artifact["sha256"])

    def init(self, suite: Path) -> dict:
        suite_payload = canonical_json(quality.read_suite(suite))
        suite_id = text_digest(suite_payload)
        with self._transaction(write=True, initialize=True) as db:
            db.execute(
                """
                INSERT INTO channel
                    (singleton, active_id, generation, suite_id, suite_payload, policy_id)
                VALUES (1, NULL, 0, ?, ?, ?)
                ON CONFLICT(singleton) DO NOTHING
                """,
                (suite_id, suite_payload, quality.POLICY_ID),
            )
            channel = self._channel(db)
            _payload(channel["suite_payload"], channel["suite_id"], "suite")
            if channel["suite_id"] != suite_id:
                raise IndexGateError("conflict", "The release channel already has a fixed suite")
            return _status(channel)

    def build(self, corpus: Path, analyzer: str = retrieval.DEFAULT_ANALYZER) -> dict:
        documents = retrieval.read_corpus(corpus)
        content_id = retrieval.content_id(documents, analyzer)
        with self._transaction(write=True) as db:
            self._channel(db)
            existing = db.execute(
                "SELECT * FROM artifacts WHERE content_id = ?", (content_id,)
            ).fetchone()
            if existing is not None:
                self._verify_artifact(existing)
            else:
                self.artifacts.mkdir(exist_ok=True)
                path = self.artifacts / f"{content_id}.sqlite"
                digest = retrieval.publish_artifact(path, documents, analyzer)
                db.execute(
                    "INSERT INTO artifacts VALUES (?, ?, ?)",
                    (content_id, digest, len(documents)),
                )
        return {"content_id": content_id, "document_count": len(documents), "analyzer": analyzer}

    def evaluate(self, candidate: str) -> dict:
        validate_text(candidate, "candidate ID")
        with self._transaction() as db:
            channel = self._channel(db)
            candidate_artifact = self._artifact(db, candidate)
            baseline_id = channel["active_id"]
            baseline_artifact = (
                self._artifact(db, baseline_id, required=True)
                if baseline_id is not None else None
            )
            suite = _payload(channel["suite_payload"], channel["suite_id"], "suite")

        # A long evaluation does not hold a registry lock. Its immutable indexes
        # and baseline identity come from the same registry snapshot.
        with ExitStack() as stack:
            candidate_db = stack.enter_context(
                retrieval.open_artifact(
                    self._artifact_path(candidate_artifact), candidate_artifact["sha256"]
                )
            )
            rank_candidate = partial(_rank_ids, candidate_db)
            rank_baseline = None
            if baseline_artifact is not None:
                baseline_db = stack.enter_context(
                    retrieval.open_artifact(
                        self._artifact_path(baseline_artifact), baseline_artifact["sha256"]
                    )
                )

                rank_baseline = partial(_rank_ids, baseline_db)

            result = quality.evaluate(suite, rank_candidate, rank_baseline)
        report = {
            **result,
            "candidate_id": candidate,
            "baseline_id": baseline_id,
            "baseline_generation": channel["generation"],
            "suite_id": channel["suite_id"],
            "policy_id": channel["policy_id"],
        }
        serialized = canonical_json(report)
        report_id = text_digest(serialized)
        with self._transaction(write=True) as db:
            db.execute(
                "INSERT INTO reports VALUES (?, ?) ON CONFLICT(report_id) DO NOTHING",
                (report_id, serialized),
            )
            stored = db.execute(
                "SELECT payload FROM reports WHERE report_id = ?", (report_id,)
            ).fetchone()
            if stored["payload"] != serialized:
                raise IndexGateError("integrity_error", "Stored report checksum does not match")
        return {"report_id": report_id, **report}

    @staticmethod
    def _report(db: sqlite3.Connection, report: str) -> dict:
        stored = db.execute(
            "SELECT payload FROM reports WHERE report_id = ?", (report,)
        ).fetchone()
        if stored is None:
            raise IndexGateError("not_found", "Evaluation report was not found")
        return _payload(stored["payload"], report, "report")

    def compare(self, report: str, seed: int = 0, resamples: int = 10_000) -> dict:
        """Explain a stored report query by query. This does not affect the gate."""
        validate_text(report, "report ID")
        with self._transaction() as db:
            payload = self._report(db, report)
            if payload["baseline_id"] is None:
                raise IndexGateError(
                    "conflict", "The report has no baseline; evaluate against an active index"
                )
            artifacts = {
                side: self._artifact(db, payload[f"{side}_id"], required=True)
                for side in ("baseline", "candidate")
            }
        versions = {}
        for side, artifact in artifacts.items():
            with retrieval.open_artifact(self._artifact_path(artifact), artifact["sha256"]) as db:
                versions[side] = {"content_id": artifact["content_id"], "analyzer": db.analyzer}
        return {
            "report_id": report,
            **versions,
            **regression.compare(payload["queries"], seed=seed, resamples=resamples),
        }

    @staticmethod
    def _check_generation(channel: sqlite3.Row, expected: int) -> None:
        if type(expected) is not int or expected < 0:
            raise IndexGateError(
                "invalid_input", "Expected generation must be a nonnegative integer"
            )
        if channel["generation"] != expected:
            raise IndexGateError(
                "conflict", "Expected generation does not match the active generation"
            )

    @staticmethod
    def _transition(
        db: sqlite3.Connection,
        channel: sqlite3.Row,
        target: str,
        action: str,
        report_id: str | None,
    ) -> dict:
        generation = channel["generation"] + 1
        origin = channel["active_id"]
        db.execute(
            "UPDATE channel SET active_id = ?, generation = ? WHERE singleton = 1",
            (target, generation),
        )
        db.execute(
            "INSERT INTO events (generation, from_id, to_id, action, report_id) VALUES (?, ?, ?, ?, ?)",
            (generation, origin, target, action, report_id),
        )
        return {
            "generation": generation,
            "active_id": target,
            "from_id": origin,
            "to_id": target,
            "action": action,
            "report_id": report_id,
        }

    def promote(self, report: str, expect_generation: int) -> dict:
        validate_text(report, "report ID")
        with self._transaction(write=True) as db:
            channel = self._channel(db)
            self._check_generation(channel, expect_generation)
            payload = self._report(db, report)
            self._check_report(payload, channel)
            candidate = payload["candidate_id"]
            if candidate == channel["active_id"]:
                raise IndexGateError("conflict", "The candidate is already active")
            artifact = self._artifact(db, candidate, required=True)
            self._verify_artifact(artifact)
            if channel["active_id"] is not None:
                baseline = self._artifact(db, channel["active_id"], required=True)
                self._verify_artifact(baseline)
            return self._transition(db, channel, candidate, "promote", report)

    @staticmethod
    def _check_report(payload: dict, channel: sqlite3.Row) -> None:
        if not isinstance(payload, dict):
            raise IndexGateError("integrity_error", "Stored evaluation report is invalid")
        if (
            payload.get("baseline_generation") != channel["generation"]
            or payload.get("baseline_id") != channel["active_id"]
            or payload.get("suite_id") != channel["suite_id"]
            or payload.get("policy_id") != channel["policy_id"]
        ):
            raise IndexGateError("conflict", "Evaluation report does not match the active channel")
        _payload(channel["suite_payload"], channel["suite_id"], "suite")
        if not _is_digest(payload.get("candidate_id")):
            raise IndexGateError("integrity_error", "Stored evaluation candidate is invalid")
        try:
            verdict = quality.assess(payload["candidate"], payload["baseline"])
        except (KeyError, TypeError) as error:
            raise IndexGateError("integrity_error", "Stored evaluation metrics are invalid") from error
        if any(payload.get(key) != value for key, value in verdict.items()):
            raise IndexGateError("integrity_error", "Stored evaluation decision is inconsistent")
        if not verdict["passed"]:
            raise IndexGateError("quality_gate_failed", "Candidate did not pass the quality gate")

    def rollback(self, expect_generation: int) -> dict:
        with self._transaction(write=True) as db:
            channel = self._channel(db)
            self._check_generation(channel, expect_generation)
            if channel["generation"] == 0:
                raise IndexGateError("conflict", "There is no prior active index")
            last = db.execute(
                "SELECT from_id, to_id FROM events WHERE generation = ?", (channel["generation"],)
            ).fetchone()
            if last is None or last["to_id"] != channel["active_id"]:
                raise IndexGateError(
                    "integrity_error", "Current release event does not match the channel"
                )
            target = last["from_id"]
            if target is None:
                raise IndexGateError("conflict", "There is no prior active index")
            if target == channel["active_id"]:
                raise IndexGateError("conflict", "The rollback target is already active")
            artifact = self._artifact(db, target, required=True)
            self._verify_artifact(artifact)
            return self._transition(db, channel, target, "rollback", None)

    def status(self) -> dict:
        with self._transaction() as db:
            return _status(self._channel(db))

    def history(self) -> dict:
        with self._transaction() as db:
            self._channel(db)
            rows = db.execute("SELECT * FROM events ORDER BY generation")
            return {"events": [_event(row) for row in rows]}

    def _active_snapshot(self) -> tuple[dict, sqlite3.Row]:
        with self._transaction() as db:
            channel = self._channel(db)
            active = channel["active_id"]
            if active is None:
                raise IndexGateError("not_ready", "There is no active index")
            snapshot = {"active_id": active, "generation": channel["generation"]}
            return snapshot, self._artifact(db, active, required=True)

    def ready(self) -> dict:
        state, artifact = self._active_snapshot()
        self._verify_artifact(artifact)
        return state

    def search(self, query: str, k: int = 5) -> dict:
        validate_text(query, "query")
        if type(k) is not int or k < 1:
            raise IndexGateError("invalid_input", "k must be a positive integer")
        state, artifact = self._active_snapshot()
        with retrieval.open_artifact(self._artifact_path(artifact), artifact["sha256"]) as db:
            return {**state, "results": retrieval.rank(db, query, k)}
