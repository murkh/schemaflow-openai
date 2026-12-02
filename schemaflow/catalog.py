import psycopg

DRY_RUN_TIMEOUTS = "SET LOCAL lock_timeout = '5s'; SET LOCAL statement_timeout = '120s'"


def dry_run(dsn, forward_sql, rollback_sql=None):
    """Run forward SQL (then rollback SQL, if given) inside ONE transaction that is always rolled back.
    Returns (forward_error, rollback_error); None = ran clean. Takes real locks while running and
    non-transactional side effects (sequences, CONCURRENTLY errors) still apply: use a non-prod DSN."""
    conn = psycopg.connect(dsn)  # autocommit off: every execute below shares one transaction
    try:
        conn.execute(DRY_RUN_TIMEOUTS)
        for phase, sql in (("forward", forward_sql), ("rollback", rollback_sql)):
            if sql is None:
                continue
            try:
                conn.execute(sql)  # no params -> simple query protocol, multi-statement allowed
            except psycopg.Error as exc:
                error = f"{type(exc).__name__}: {' '.join(str(exc).split())[:300]}"
                return (error, None) if phase == "forward" else (None, error)
        return None, None
    finally:
        conn.rollback()
        conn.close()


def fetch_table_catalog(dsn, schema, table):
    """Live Postgres catalog for one table: columns, indexes, dependent views (exists=False when absent)."""
    with psycopg.connect(dsn) as conn:
        conn.read_only = True
        # Unquoted identifiers fold to lowercase in Postgres; match either the exact or folded spelling.
        params = {"s": schema, "t": table}
        where = "(table_schema = %(s)s OR table_schema = lower(%(s)s)) AND (table_name = %(t)s OR table_name = lower(%(t)s))"
        columns = conn.execute(
            f"SELECT table_schema, table_name, column_name, data_type, is_nullable = 'YES', column_default "
            f"FROM information_schema.columns WHERE {where} ORDER BY ordinal_position",
            params,
        ).fetchall()
        if not columns:
            # Absence is a fact, not an error: CREATE TABLE requests target tables that do not exist yet.
            return {"schema": schema, "table": table, "exists": False, "columns": [], "indexes": [], "dependent_views": []}
        real_schema, real_table = columns[0][0], columns[0][1]
        indexes = conn.execute(
            "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = %s AND tablename = %s ORDER BY indexname",
            (real_schema, real_table),
        ).fetchall()
        views = conn.execute(
            "SELECT DISTINCT view_schema || '.' || view_name FROM information_schema.view_table_usage "
            "WHERE table_schema = %s AND table_name = %s ORDER BY 1",
            (real_schema, real_table),
        ).fetchall()
    return {
        "schema": real_schema,
        "table": real_table,
        "exists": True,
        "columns": [{"name": c[2], "type": c[3], "nullable": c[4], "default": c[5]} for c in columns],
        "indexes": [{"name": i[0], "definition": i[1]} for i in indexes],
        "dependent_views": [v[0] for v in views],
    }
