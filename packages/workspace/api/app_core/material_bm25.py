"""Rank only segments from the caller's current, authorized representations."""
from django.core.exceptions import EmptyResultSet
from django.db import connection

from .material_contract import KnowledgeError
from .material_query_terms import query_terms
from .material_term_index import INDEX_VERSION
from .models import KnowledgeSegment, KnowledgeSegmentTerms


# The API and keyset cursor both use the same integral score. At most 2048
# query bytes keeps even very rare terms within the JSON safe integer range.
SCORE_SCALE = 1_000_000_000
RANK_VERSION = "bm25-1.2-0.75-phrase2-v1"


def ranked_window(representations, query, *, limit, after=None, expected=None):
    """Compute corpus statistics and hits in one statement, including empty pages."""
    try:
        scope, params = representations.order_by().values("representationId", "_source_updated_at").query.sql_with_params()
    except EmptyResultSet:
        scope, params = "SELECT NULL::varchar, NULL::timestamptz WHERE false", ()
    folded = query.casefold()
    terms = query_terms(folded)
    page = ""
    seek = []
    if after:
        score, updated, identity = after
        page = "WHERE (-score, -extract(epoch FROM updated), sid) > (%s, -extract(epoch FROM %s::timestamptz), %s)"
        seek = [-score, updated, identity]
    # Only Django-compiled scope SQL, model identifiers and the constant seek
    # expression enter this template. The query and all terms are parameters.
    segments = connection.ops.quote_name(KnowledgeSegment._meta.db_table)
    index = connection.ops.quote_name(KnowledgeSegmentTerms._meta.db_table)
    # Carry the timestamp through both scores. Joining weights back to the
    # corpus can compare every hit to every segment on a newly populated index.
    sql = f"""
        WITH scope(rid, updated) AS MATERIALIZED ({scope}),
        corpus AS MATERIALIZED (
            SELECT s."segmentId" AS sid, a.updated, t.id AS tid, t.length AS dl
            FROM scope a JOIN {segments} s ON s.representation_id = a.rid
            LEFT JOIN {index} t ON t.segment_id = s."segmentId"
                AND t.version = %s AND t."textSha256" = s."textSha256"
        ), stats AS (
            SELECT count(*) AS n, count(tid) AS indexed, avg(dl)::float8 AS avgdl,
                   sha256(convert_to(coalesce(string_agg(sid || ':' || extract(epoch FROM updated)::text,
                       ',' ORDER BY sid COLLATE "C"), ''), 'UTF8')) AS fingerprint
            FROM corpus
        ), matched AS MATERIALIZED (
            SELECT c.sid, c.updated, c.dl, q.pos, (t.frequencies ->> q.word)::int AS tf
            FROM unnest(%s::text[]) WITH ORDINALITY AS q(word, pos)
            JOIN {index} t ON t.frequencies ? q.word
            JOIN corpus c ON c.tid = t.id
        ), counts AS (
            SELECT *, count(*) OVER (PARTITION BY pos) AS df FROM matched
        ), weights AS (
            SELECT sid, updated, sum(ln(1.0::float8 + (n - df + 0.5::float8) / (df + 0.5::float8))
                   * ((tf * 2.2::float8) / (tf + 1.2::float8 * (0.25 + 0.75::float8 * dl / avgdl)))
                   ORDER BY pos) AS weight
            FROM counts CROSS JOIN stats GROUP BY sid, updated
            UNION ALL
            SELECT c.sid, c.updated, 2.0::float8
            FROM {segments} s JOIN corpus c ON c.sid = s."segmentId"
            WHERE casefold(s."boundedText" COLLATE "pg_unicode_fast") COLLATE "C" LIKE %s
        ), ranked AS (
            SELECT sid, updated, round(sum(weight) * %s)::bigint AS score
            FROM weights GROUP BY sid, updated
        ), hits AS (
            SELECT * FROM ranked {page} ORDER BY score DESC, updated DESC, sid LIMIT %s
        )
        SELECT stats.indexed = stats.n, stats.fingerprint, hits.sid, hits.updated, hits.score
        FROM stats LEFT JOIN hits ON true ORDER BY hits.score DESC, hits.updated DESC, hits.sid
    """
    phrase = "%" + connection.ops.prep_for_like_query(folded) + "%"
    with connection.cursor() as db:
        db.execute(sql, [*params, INDEX_VERSION, terms, phrase, SCORE_SCALE, *seek, limit])
        rows = db.fetchall()
    complete, fingerprint = rows[0][:2]
    if not complete:
        raise KnowledgeError("material_search_index_unavailable")
    revision = f"{RANK_VERSION}:{INDEX_VERSION}:{bytes(fingerprint).hex()}"
    if expected is not None and revision != expected:
        raise KnowledgeError("material_search_refresh_required")
    hits = [(sid, updated, score) for _, _, sid, updated, score in rows if sid is not None]
    return hits, revision


def load_window(representations, query, **options):
    hits, revision = ranked_window(representations, query, **options)
    indexed = KnowledgeSegment.objects.in_bulk([sid for sid, _, _ in hits])
    if len(indexed) != len(hits):
        raise KnowledgeError("material_search_refresh_required")
    window = []
    for sid, updated, score in hits:
        segment = indexed[sid]
        segment._source_updated_at = updated
        segment._score = score
        window.append(segment)
    return window, revision
