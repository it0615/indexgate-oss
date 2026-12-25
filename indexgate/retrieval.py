"""Build and query content-addressed SQLite FTS5 artifacts."""

from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import unicodedata

from ._data import IndexGateError, canonical_json, read_records, text_digest, validate_text

_TOKENIZER = "unicode61 remove_diacritics 2"
_SCHEMA_VERSION = 1
_TITLE_WEIGHT = 2.0
_TEXT_WEIGHT = 1.0

DEFAULT_ANALYZER = "unicode61"
# Each analyzer has its own full-text table name, so an index file states which
# analyzer built it. v0.1.0 only knows "documents" and refuses any other index.
_TABLES = {"unicode61": "documents", "hangul-bigram": "documents_hangul_bigram"}
ANALYZERS = tuple(_TABLES)
# Change the version suffix whenever _analyze or _match would give other results.
_IDENTITIES = {"unicode61": _TOKENIZER, "hangul-bigram": f"hangul-bigram/1 + {_TOKENIZER}"}
_HANGUL = re.compile("[가-힣]+")


def read_corpus(path: Path) -> list[dict]:
    documents = read_records(path, "corpus", {"id", "title", "text"})
    for document in documents:
        validate_text(document["title"], "document title")
        validate_text(document["text"], "document text")
    return documents


def _checked(analyzer: str) -> str:
    if analyzer not in _TABLES:
        raise IndexGateError("invalid_input", f"analyzer must be one of: {', '.join(ANALYZERS)}")
    return analyzer


def _bigrams(match: re.Match) -> str:
    run = match.group()
    return f" {' '.join(run[i:i + 2] for i in range(len(run) - 1)) or run} "


def _analyze(text: str, analyzer: str) -> str:
    """Prepare document or query text; the SQLite tokenizer then splits the result."""
    if analyzer == "hangul-bigram":
        return _HANGUL.sub(_bigrams, unicodedata.normalize("NFC", text))
    return text


def _match(term: str, analyzer: str) -> str:
    literal = '"' + term.replace('"', '""') + '"'
    # A one-syllable word has no bigram of its own: look for bigrams that start with it.
    if analyzer == "hangul-bigram" and len(term) == 1 and _HANGUL.fullmatch(term):
        return literal + "*"
    return literal


def content_id(documents: list[dict], analyzer: str = DEFAULT_ANALYZER) -> str:
    return text_digest(
        canonical_json(
            {
                "corpus": documents,
                "schema_version": _SCHEMA_VERSION,
                "engine": "sqlite-fts5",
                "engine_version": sqlite3.sqlite_version,
                "tokenizer": _IDENTITIES[_checked(analyzer)],
                "title_weight": _TITLE_WEIGHT,
                "text_weight": _TEXT_WEIGHT,
            }
        )
    )


def write_artifact(
    path: Path, documents: list[dict], analyzer: str = DEFAULT_ANALYZER
) -> None:
    table = _TABLES[_checked(analyzer)]
    with closing(sqlite3.connect(path)) as db, db:
        if analyzer == DEFAULT_ANALYZER:
            db.execute(
                f"CREATE VIRTUAL TABLE {table} USING fts5("
                f"doc_id UNINDEXED, title, text, tokenize='{_TOKENIZER}')"
            )
            db.executemany(
                f"INSERT INTO {table} (doc_id, title, text) VALUES (:id, :title, :text)",
                documents,
            )
            return
        # Keep the original text once and only the postings of the analyzed text.
        db.execute(
            "CREATE TABLE sources (rowid INTEGER PRIMARY KEY, doc_id TEXT, title TEXT, text TEXT)"
        )
        db.execute(
            f"CREATE VIRTUAL TABLE {table} USING fts5("
            f"doc_id UNINDEXED, title, text, content='', tokenize='{_TOKENIZER}')"
        )
        for number, document in enumerate(documents, 1):
            title, text = document["title"], document["text"]
            db.execute("INSERT INTO sources VALUES (?, ?, ?, ?)", (number, document["id"], title, text))
            db.execute(
                f"INSERT INTO {table} (rowid, title, text) VALUES (?, ?, ?)",
                (number, _analyze(title, analyzer), _analyze(text, analyzer)),
            )


def file_digest(path: Path) -> str:
    with path.open("rb") as artifact:
        return hashlib.file_digest(artifact, "sha256").hexdigest()


def publish_artifact(
    path: Path, documents: list[dict], analyzer: str = DEFAULT_ANALYZER
) -> str:
    """Durably move a complete artifact into place before registry commit."""
    with TemporaryDirectory(prefix=".build-", dir=path.parent) as staging:
        temporary = Path(staging) / "index.sqlite"
        write_artifact(temporary, documents, analyzer)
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


class _Artifact(sqlite3.Connection):
    """An open index together with the analyzer that built it."""

    analyzer: str


def _stored_analyzer(db: sqlite3.Connection) -> str:
    tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    found = [analyzer for analyzer, table in _TABLES.items() if table in tables]
    if len(found) != 1:
        raise IndexGateError(
            "integrity_error",
            "Index was built with an analyzer this version does not support; "
            "rebuild it or use a newer IndexGate",
        )
    return found[0]


@contextmanager
def open_artifact(path: Path, expected_digest: str):
    verify_artifact(path, expected_digest)
    try:
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        connection = sqlite3.connect(uri, uri=True, isolation_level=None, factory=_Artifact)
        with closing(connection) as db:
            db.analyzer = _stored_analyzer(db)
            # Use the index's tokenizer for query literals as well. Only TEMP is writable.
            db.execute(
                "CREATE VIRTUAL TABLE temp.query_text USING fts5("
                f"input, tokenize='{_TOKENIZER}')"
            )
            db.execute("CREATE VIRTUAL TABLE temp.query_tokens USING fts5vocab(query_text, row)")
            yield db
    except sqlite3.Error as error:
        raise IndexGateError("integrity_error", "Index artifact could not be read") from error


def rank(db: _Artifact, query: str, k: int) -> list[dict]:
    analyzer = db.analyzer
    db.execute("DELETE FROM temp.query_text")
    db.execute("INSERT INTO temp.query_text (input) VALUES (?)", (_analyze(query, analyzer),))
    # SQLite cuts a very long token at a byte limit, possibly inside a character.
    tokens = db.execute("SELECT CAST(term AS BLOB) FROM temp.query_tokens ORDER BY term")
    try:
        match = " OR ".join(_match(term.decode("utf-8"), analyzer) for (term,) in tokens)
    except UnicodeDecodeError as error:
        raise IndexGateError("invalid_input", "query contains a word that is too long") from error
    if not match:
        return []
    table = _TABLES[analyzer]
    source = table if analyzer == DEFAULT_ANALYZER else "sources"
    rows = db.execute(
        f"""
        SELECT {source}.doc_id, {source}.title, bm25({table}, 0.0, ?, ?) AS score
        FROM {table} {"" if source == table else f"JOIN sources ON sources.rowid = {table}.rowid"}
        WHERE {table} MATCH ?
        ORDER BY score ASC, {source}.doc_id COLLATE BINARY ASC
        LIMIT ?
        """,
        (_TITLE_WEIGHT, _TEXT_WEIGHT, match, min(k, 2**63 - 1)),
    )
    return [{"doc_id": doc_id, "title": title, "score": score} for doc_id, title, score in rows]
