"""SQL statement splitting and rewriting (no validation, no rendering)."""
import re

from sqlglot.dialects.postgres import Postgres
from sqlglot.tokens import TokenType

# Statements Postgres refuses inside a transaction block when they carry CONCURRENTLY:
# CREATE/DROP INDEX, REINDEX, ALTER TABLE ... DETACH PARTITION. (REFRESH MATERIALIZED VIEW CONCURRENTLY is fine in a txn.)
_CONCURRENT_LEADS = {"CREATE", "DROP", "REINDEX", "ALTER"}


def _statements(sql):
    """[(start, end, tokens)] per statement; tokenizer-based so ';' in strings, comments and $$ bodies is not a boundary."""
    out, start, tokens = [], 0, []
    for tok in Postgres().tokenize(sql):
        tokens.append(tok)
        if tok.token_type == TokenType.SEMICOLON:
            out.append((start, tok.end + 1, tokens))
            start, tokens = tok.end + 1, []
    if start < len(sql):
        out.append((start, len(sql), tokens))
    return out


def _concurrently_span(sql, tokens):
    """(start, end) of the CONCURRENTLY keyword when this statement cannot run in a transaction, else None."""
    if not tokens or tokens[0].text.upper() not in _CONCURRENT_LEADS:
        return None
    if tokens[0].token_type == TokenType.COMMAND and len(tokens) > 1:
        # sqlglot keeps commands it does not parse (e.g. REINDEX) as one raw-text STRING token whose offsets are
        # unreliable: search the text between the command word and the statement's ';' instead.
        lo = tokens[0].end + 1
        hi = tokens[-1].start if tokens[-1].token_type == TokenType.SEMICOLON else len(sql)
        m = re.search(r"\bconcurrently\b", sql[lo:hi], re.I)
        return (lo + m.start(), lo + m.end()) if m else None
    tok = next((t for t in tokens if t.text.upper() == "CONCURRENTLY" and t.token_type not in (TokenType.STRING, TokenType.IDENTIFIER)), None)
    return (tok.start, tok.end + 1) if tok else None


def concurrent_segments(sql):
    """Ordered [(chunk, is_concurrent)]; "".join(chunks) == sql. Plain statements merge; each CONCURRENTLY statement
    is alone, since a multi-statement query string runs as one implicit transaction."""
    segments = []
    for start, end, tokens in _statements(sql):
        concurrent = _concurrently_span(sql, tokens) is not None
        if segments and not concurrent and not segments[-1][1]:
            segments[-1] = (segments[-1][0] + sql[start:end], False)
        else:
            segments.append((sql[start:end], concurrent))
    return segments


def without_concurrently(sql):
    """Same SQL with CONCURRENTLY dropped from those statements, so a transactional dry-run can still validate them."""
    cuts = [span for _, _, tokens in _statements(sql) if (span := _concurrently_span(sql, tokens))]
    for start, end in reversed(cuts):
        while end < len(sql) and sql[end] in " \t":
            end += 1
        sql = sql[:start] + sql[end:]
    return sql
