"""Build and query content-addressed SQLite FTS5 artifacts."""

from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from ._data import IndexGateError, canonical_json, read_records, text_digest, validate_text

_TOKENIZER = "unicode61 remove_diacritics 2"
_SCHEMA_VERSION = 1
_TITLE_WEIGHT = 2.0
_TEXT_WEIGHT = 1.0


def read_corpus(path: Path) -> list[dict]:
    documents = read_records(path, "corpus", {"id", "title", "text"})
    for document in documents:
        validate_text(document["title"], "document title")
        validate_text(document["text"], "document text")
    return documents


def content_id(documents: list[dict]) -> str:
    return text_digest(
        canonical_json(
            {
                "corpus": documents,
                "schema_version": _SCHEMA_VERSION,
                "engine": "sqlite-fts5",
                "engine_version": sqlite3.sqlite_version,
                "tokenizer": _TOKENIZER,
                "title_weight": _TITLE_WEIGHT,
                "text_weight": _TEXT_WEIGHT,
            }
        )
    )


def write_artifact(path: Path, documents: list[dict]) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE VIRTUAL TABLE documents USING fts5("
            f"doc_id UNINDEXED, title, text, tokenize='{_TOKENIZER}')"
        )
        db.executemany(
            "INSERT INTO documents (doc_id, title, text) VALUES (:id, :title, :text)",
            documents,
        )


def file_digest(path: Path) -> str:
    with path.open("rb") as artifact:
        return hashlib.file_digest(artifact, "sha256").hexdigest()


def publish_artifact(path: Path, documents: list[dict]) -> str:
    """Durably move a complete artifact into place before registry commit."""
    with TemporaryDirectory(prefix=".build-", dir=path.parent) as staging:
        temporary = Path(staging) / "index.sqlite"
        write_artifact(temporary, documents)
        digest = file_digest(temporary)
        with temporary.open("rb") as artifact:
            os.fsync(artifact.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    return digest


def verify_artifact(path: Path, expected_digest: str) -> None:
    try:
        actual_digest = file_digest(path)
    except OSError as error:
        raise IndexGateError("integrity_error", "Index artifact is unavailable") from error
    if actual_digest != expected_digest:
        raise IndexGateError("integrity_error", "Index artifact checksum does not match")


@contextmanager
def open_artifact(path: Path, expected_digest: str):
    verify_artifact(path, expected_digest)
    try:
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
            # Use the index's tokenizer for query literals as well. Only TEMP is writable.
            db.execute(
                "CREATE VIRTUAL TABLE temp.query_text USING fts5("
                f"input, tokenize='{_TOKENIZER}')"
            )
            db.execute("CREATE VIRTUAL TABLE temp.query_tokens USING fts5vocab(query_text, row)")
            yield db
    except sqlite3.Error as error:
        raise IndexGateError("integrity_error", "Index artifact could not be read") from error


def rank(db: sqlite3.Connection, query: str, k: int) -> list[dict]:
    db.execute("DELETE FROM temp.query_text")
    db.execute("INSERT INTO temp.query_text (input) VALUES (?)", (query,))
    tokens = db.execute("SELECT term FROM temp.query_tokens ORDER BY term")
    match = " OR ".join('"' + term.replace('"', '""') + '"' for (term,) in tokens)
    if not match:
        return []
    rows = db.execute(
        """
        SELECT doc_id, title, bm25(documents, 0.0, ?, ?) AS score
        FROM documents
        WHERE documents MATCH ?
        ORDER BY score ASC, doc_id COLLATE BINARY ASC
        LIMIT ?
        """,
        (_TITLE_WEIGHT, _TEXT_WEIGHT, match, min(k, 2**63 - 1)),
    )
    return [{"doc_id": doc_id, "title": title, "score": score} for doc_id, title, score in rows]
