import functools
import json
import logging
import re

import sqlfluff
import sqlglot
from agents import guardrail_span, trace
from sqlglot import exp

from .catalog import dry_run
from .config import SCHEMAFLOW_TRACE_GROUP_ID, SQLFLUFF_CONFIG_PATH
from .statements import split_rollback, split_statements, strip_sql_comments, without_concurrently
from .tracing import flush_traces, trace_function_result


# UPDATE [ONLY] table [[AS] alias] SET — table name required, so ON CONFLICT ... DO UPDATE SET never matches.
UPDATE_STMT_RE = r"\bupdate\s+(?:only\s+)?[\w.\"]+(?:\s+(?:as\s+)?(?!set\b)\w+)?\s+set\b"

# (kind, statement regex, change-text intent regex that makes it "requested").
# ponytail: regex over comment-stripped statements (also sees DO bodies / EXECUTE strings, which sqlglot can't).
# Move to a sqlfluff parse-tree walk if regex heuristics outgrow it.
_DESTRUCTIVE = [
    ("drop", r"\bdrop\s+(?:table|column|index|view|materialized\s+view|schema|constraint|sequence)\b", r"\b(?:drop|remove|delete|deprecate|retire)"),
    ("truncate", r"\btruncate\b", r"\b(?:truncate|purge|wipe)"),
    ("delete_without_where", r"\bdelete\s+from\b(?![\s\S]*\bwhere\b)", r"\b(?:delete|purge|wipe|truncate)"),
    ("update_without_where", UPDATE_STMT_RE + r"(?![\s\S]*\bwhere\b)", r"\b(?:backfill|populate|update|source)"),
    ("alter_column_type", r"\balter\s+column\s+[\w\"]+\s+(?:set\s+data\s+)?type\b", r"\b(?:type|convert|migrat|change|cast|widen|narrow)"),
    ("rename", r"\brename\b", r"\brename"),
]


def destructive_policy(change_text, sql_text):
    """Destructive statements in the forward SQL, each marked requested/unrequested by the change text."""
    forward, _ = split_rollback(sql_text or "")
    ops = []
    for raw_stmt in split_statements(forward):
        stmt = strip_sql_comments(raw_stmt)
        for kind, stmt_rx, intent_rx in _DESTRUCTIVE:
            if re.search(stmt_rx, stmt, re.I):
                ops.append({"kind": kind, "statement": " ".join(stmt.split())[:120], "requested": bool(re.search(intent_rx, change_text or "", re.I))})
    return {"destructive_ops": ops, "requires_approval": bool(ops)}


@functools.lru_cache(maxsize=8)
def lint_sql(sql):
    """sqlfluff Postgres lint as (code, line, description) tuples; code PRS = not parseable as Postgres. Cached: guardrails and bundle share one lint."""
    config_path = str(SQLFLUFF_CONFIG_PATH) if SQLFLUFF_CONFIG_PATH.exists() else None
    return tuple((v["code"], v["start_line_no"], v["description"]) for v in sqlfluff.lint(sql, dialect="postgres", config_path=config_path))


def _op_columns(change_json, op_filter=""):
    """Lowercased column names from operation details, optionally only ops whose name contains op_filter."""
    cols = []
    for op in ((change_json.get("operations") if isinstance(change_json, dict) else None) or []):
        if not isinstance(op, dict) or op_filter not in str(op.get("op") or "").lower():
            continue
        details = op.get("details")
        if isinstance(details, dict):
            cols += [v.strip().lower() for k in ("column", "column_name", "name") if isinstance(v := details.get(k), str) and v.strip()]
    return cols


def catalog_checks(change_json, catalog):
    if catalog is None:
        skipped = "no catalog (SCHEMAFLOW_PG_DSN unset or not a single-table request) (skipped)"
        return [{"name": n, "ok": True, "detail": skipped} for n in ("catalog_target_exists", "catalog_added_columns_absent")]
    fqn = f"{catalog['schema']}.{catalog['table']}"
    creates = any(re.fullmatch(r"create(?:_table)?", str(op.get("op") or "").lower()) for op in (change_json.get("operations") or []) if isinstance(op, dict))
    existing = {c["name"].lower() for c in catalog["columns"]}
    clashes = [c for c in _op_columns(change_json, "add") if c in existing]
    return [
        {"name": "catalog_target_exists", "ok": catalog["exists"] or creates, "detail": f"{fqn} exists={catalog['exists']}, create_op={creates}"},
        {"name": "catalog_added_columns_absent", "ok": not clashes, "detail": f"already in {fqn}: {clashes}" if clashes else "no added column already exists"},
    ]


def _dataset_covered(dataset_name, impacted_names):
    ds_l = dataset_name.strip().lower()
    return any(
        imp == ds_l or imp.endswith("." + ds_l) or ds_l.endswith("." + imp)
        for imp in impacted_names
        if imp
    )


def lineage_checks(impact_json, lineage):
    if lineage is None:
        return [{
            "name": "lineage_downstream_covered",
            "ok": True,
            "detail": "no lineage configured (SCHEMAFLOW_OPENLINEAGE_URL / SCHEMAFLOW_LINEAGE_JSON_PATH unset) (skipped)",
        }]
    downstream = [
        n["name"]
        for n in (lineage.get("downstream") or [])
        if isinstance(n, dict) and n.get("type") == "dataset" and n.get("name")
    ]
    if not downstream:
        return [{
            "name": "lineage_downstream_covered",
            "ok": True,
            "detail": "no downstream datasets in lineage graph",
        }]
    impacted = (impact_json.get("impacted_objects") if isinstance(impact_json, dict) else None) or []
    impacted_names = [(o.get("name") or "").strip().lower() for o in impacted if isinstance(o, dict) and o.get("name")]
    missing = [d for d in downstream if not _dataset_covered(d, impacted_names)]
    return [{
        "name": "lineage_downstream_covered",
        "ok": not missing,
        "detail": (
            f"missing downstream dataset(s) in impact_json: {missing[:5]}"
            if missing
            else f"all {len(downstream)} downstream dataset(s) covered"
        ),
    }]


def stages_1_2_checks(change_json, impact_json, catalog=None, lineage=None):
    change = change_json if isinstance(change_json, dict) else {}
    target_schema = (change.get("target_schema") or "").strip()
    target_table = (change.get("target_table") or "").strip()
    ops = change.get("operations")
    all_tables = change.get("scope") == "all_tables"
    impacted = (impact_json.get("impacted_objects") if isinstance(impact_json, dict) else None) or []
    target_fqn = f"{target_schema}.{target_table}".upper() if target_schema and target_table else ""
    names = [(o.get("name") or "").upper() for o in impacted if isinstance(o, dict)]
    # all-tables requests have no single target to match; any impacted object counts.
    target_in_impact = all_tables or any(n == target_fqn or (target_table and target_table.upper() in n) for n in names)
    malformed = [i for i, o in enumerate(impacted) if not (isinstance(o, dict) and o.get("type") and o.get("name") and o.get("reason"))]
    return [
        {
            "name": "parse_output_well_formed",
            "ok": bool((all_tables or (target_schema and target_table)) and isinstance(ops, list) and ops),
            "detail": f"target={'<all tables>' if all_tables else f'{target_schema}.{target_table}'}, ops={len(ops) if isinstance(ops, list) else 0}",
        },
        {
            "name": "impact_includes_target",
            "ok": bool(impacted) and target_in_impact,
            "detail": f"{len(impacted)} impacted object(s), target_match={target_in_impact}",
        },
        {
            "name": "impacted_objects_well_formed",
            "ok": not malformed,
            "detail": "all populated" if not malformed else f"missing fields at indices {malformed[:5]}",
        },
        *catalog_checks(change, catalog),
        *lineage_checks(impact_json, lineage),
    ]


_DTYPE_RE = re.compile(
    r"\b(?:add\s+(?:column\s+)?|column\s+)(?P<col>\w+)\s+"
    r"(?P<type>(?:var)?char\s*\([^)]*\)|text|integer|int|bigint|boolean|date|timestamp"
    r"|numeric\s*\([^)]*\)|decimal\s*\([^)]*\)|float|double)(?!\w)",
    re.I,
)


_TARGET_RE = re.compile(r"\b(?:to|from|in|on)\s+([A-Za-z_][\w$]*)\.([A-Za-z_][\w$]*)", re.I)


# "No (historical) backfill is required", "without backfilling", "backfill is not needed": not a backfill request.
# ponytail: same-clause negation regex; an LLM intent field on change_json if phrasing outgrows it.
_NEGATED_BACKFILL_RE = re.compile(
    r"\b(?:no|not|without|never|skip\w*)\b[^.;\n]*?\bbackfill\w*"
    r"|\bbackfill\w*\b[^.;\n]*?\b(?:not|isn't|no\s+longer)\s+(?:required|needed|necessary)\b",
    re.I,
)


def _required_statements(text):
    """SQL statement kinds the change request demands: {label: regex to find it in SQL}."""
    required = {"ALTER TABLE": r"\balter\s+table\b"}
    if re.search(r"\b(?:backfill|source\s+it\s+from)\b", re.sub(_NEGATED_BACKFILL_RE, "", text), re.I):
        required["UPDATE"] = r"\bupdate\b"
    if re.search(r"\bindex\b", text, re.I):
        required["CREATE INDEX"] = r"\bcreate\s+(?:unique\s+)?index\b"
    return required


logging.getLogger("sqlglot").setLevel(logging.ERROR)  # silence "falling back to Command" warnings for DO blocks


def _column_facts(sql):
    """(column, DataType|None, not_null True/False/None) for every column def / ALTER COLUMN in the Postgres script."""
    stmts = []
    for s in sqlglot.parse(sql, read="postgres"):
        if isinstance(s, exp.Command):
            # DO $$ ... $$ bodies are opaque to sqlglot; parse the table DDL inside them.
            for frag in re.findall(r"(?is)\b(?:alter|create)\s+table\b[^;]*", s.sql(dialect="postgres")):
                stmts += sqlglot.parse(frag, read="postgres")
        elif s is not None:
            stmts.append(s)
    facts = []
    for s in stmts:
        for c in s.find_all(exp.ColumnDef):
            nn = None
            for k in c.args.get("constraints") or []:
                if isinstance(k.kind, exp.NotNullColumnConstraint):
                    nn = not k.kind.args.get("allow_null")
            facts.append((c.name.lower(), c.args.get("kind"), nn))
        for a in s.find_all(exp.AlterColumn):
            allow_null = a.args.get("allow_null")
            facts.append((a.name.lower(), a.args.get("dtype"), None if allow_null is None else not allow_null))
    return facts


def stages_3_4_checks(change_text, change_json, plan_json, sql_text):
    text = change_text or ""
    sql, rollback_sql = split_rollback(sql_text or "")  # forward checks must not see the (intentionally destructive) rollback
    checks = []

    def check(name, ok, detail):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    plan = plan_json if isinstance(plan_json, dict) else {}
    missing = [k for k in ["plan_steps", "prechecks", "postchecks", "rollback"] if not plan.get(k)]
    check("plan_sections_populated", not missing, "all four populated" if not missing else f"empty: {missing}")

    cols = _op_columns(change_json)
    try:
        facts = [f for f in _column_facts(sql) if f[0] in cols]
        parse_error = None
    except sqlglot.errors.SqlglotError as e:
        facts, parse_error = [], f"SQL parse error: {str(e)[:200]}"

    m = _DTYPE_RE.search(text)
    if not m:
        check("data_type_propagated_to_sql", True, "no data type referenced in change request (skipped)")
    else:
        dtype = " ".join(m.group("type").upper().split())
        wanted = exp.DataType.build(dtype, dialect="postgres")
        ok = any(kind == wanted for _, kind, _ in facts)
        check("data_type_propagated_to_sql", ok, parse_error or f"expected {wanted.sql('postgres')} on columns {cols}")

    not_null = [f for f in facts if f[2] is True]
    nullable = [f for f in facts if f[2] is False]
    if re.search(r"\bnot\s+null(?:able)?\b|\bnon-?nullable\b", text, re.I):
        ok = bool(not_null) and not nullable
        check("nullability_matches_request", ok, parse_error or f"request: NOT NULL; {len(not_null)} NOT NULL / {len(nullable)} NULL def(s) for {cols}")
    elif re.search(r"\bnullable\b", text, re.I):
        ok = bool(facts) and not not_null
        check("nullability_matches_request", ok, parse_error or f"request: nullable; {len(facts)} def(s), {len(not_null)} NOT NULL for {cols}")
    else:
        check("nullability_matches_request", True, "no explicit nullability requested (skipped)")

    def in_sql(name):
        return re.search(rf"(?<!\w){re.escape(name)}(?!\w)", sql, re.I)

    check("sql_not_empty", sql.strip(), f"{len(sql.strip())} chars")
    prs = [f"L{line}: {desc[:120]}" for code, line, desc in lint_sql(sql) if code == "PRS"] if sql.strip() else []
    check("sql_parses_as_postgres", sql.strip() and not prs, f"unparsable: {prs[:3]}" if prs else "sqlfluff postgres grammar parsed every statement")
    table = ((change_json.get("target_table") if isinstance(change_json, dict) else None) or "").strip()
    if not table:
        check("sql_references_target_table", True, "no target table in change request (skipped)")
    else:
        check("sql_references_target_table", in_sql(table), f"expected {table}")
    missing_cols = [c for c in dict.fromkeys(cols) if not in_sql(c)]
    check("sql_references_columns", not missing_cols, f"missing: {missing_cols}" if missing_cols else f"all present: {cols}")
    required = _required_statements(text)
    missing_kw = [k for k, rx in required.items() if not re.search(rx, sql, re.I)]
    check("sql_has_required_statements", not missing_kw, f"missing: {missing_kw}" if missing_kw else f"all present: {list(required)}")
    ops = destructive_policy(text, sql)["destructive_ops"]
    unrequested = [f"{o['kind']}: {o['statement']}" for o in ops if not o["requested"]]
    check("no_unrequested_destructive_sql", not unrequested, f"unrequested: {unrequested[:3]}" if unrequested else f"{len(ops)} destructive op(s), all requested")
    rollback_body = strip_sql_comments(rollback_sql).strip()
    check("rollback_sql_present", rollback_body, f"{len(rollback_body)} chars of ROLLBACK SQL" if rollback_body else "no SQL in -- === ROLLBACK === section")
    return checks


def _run_guardrails(label, stage, checks):
    with trace(f"SchemaFlow {label} Guardrails", group_id=SCHEMAFLOW_TRACE_GROUP_ID, metadata={"stage": stage}):
        for c in checks:
            with guardrail_span(c["name"], triggered=not c["ok"]):
                trace_function_result(c["name"] + " detail", output_obj={"ok": c["ok"], "detail": c["detail"]})
        passed = all(c["ok"] for c in checks)
        trace_function_result(f"{label} guardrails summary", output_obj={"passed": passed, "checks": checks})
    flush_traces()
    return passed, checks


def run_stages_1_2_guardrails(change_json, impact_json, catalog=None, lineage=None):
    return _run_guardrails("Stages 1-2", "stages_1_2_guardrails", stages_1_2_checks(change_json, impact_json, catalog, lineage))


def _concurrently_note(sql):
    if without_concurrently(sql) == sql:
        return ""
    return "; CONCURRENTLY statements checked as plain transactional builds only, real run is non-atomic (see deployment plan)"


def dry_run_checks(dsn, sql_text):
    """Execute forward + rollback SQL against a real Postgres in a rolled-back transaction; skipped without a DSN."""
    names = ("sql_executes_on_postgres", "rollback_executes_on_postgres")
    if not dsn:
        return [{"name": n, "ok": True, "detail": "SCHEMAFLOW_DRYRUN_DSN unset (skipped)"} for n in names]
    forward, rollback = split_rollback(sql_text or "")
    has_rollback = bool(strip_sql_comments(rollback).strip())
    forward_error, rollback_error = dry_run(dsn, without_concurrently(forward), without_concurrently(rollback) if has_rollback else None)
    if not has_rollback:
        rollback_check = (True, "no rollback SQL to run (rollback_sql_present covers it) (skipped)")
    elif forward_error:
        rollback_check = (False, "not run: forward SQL failed")
    else:
        rollback_check = (rollback_error is None, rollback_error or "rollback SQL ran after forward SQL" + _concurrently_note(rollback))
    return [
        {"name": names[0], "ok": forward_error is None, "detail": forward_error or "forward SQL ran in a rolled-back transaction" + _concurrently_note(forward)},
        {"name": names[1], "ok": rollback_check[0], "detail": rollback_check[1]},
    ]


def run_stages_3_4_guardrails(change_text, change_json, plan_json, sql_text, dry_run_dsn=None):
    checks = stages_3_4_checks(change_text, change_json, plan_json, sql_text) + dry_run_checks(dry_run_dsn, sql_text)
    return _run_guardrails("Stages 3-4", "stages_3_4_guardrails", checks)


def post_artifact_checks(out_path, bundle):
    size = out_path.stat().st_size if out_path.exists() else 0
    checks = [{"name": "artifact_file_persisted", "ok": size > 0, "detail": f"{size} bytes"}]
    try:
        disk_keys = set(json.loads(out_path.read_text(encoding="utf-8")))
        ok, detail = disk_keys == set(bundle), f"disk_keys={sorted(disk_keys)}"
    except (OSError, ValueError, TypeError) as exc:
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    checks.append({"name": "artifact_roundtrip_keys_match", "ok": ok, "detail": detail})
    return checks


def run_post_artifact_guardrails(out_path, bundle):
    return _run_guardrails("Post-Artifact", "post_artifact_guardrails", post_artifact_checks(out_path, bundle))


def pre_promptfoo_checks(change_text, bundle, stages_1_2_passed, stages_3_4_passed, post_artifact_passed):
    validation = bundle.get("validation") or {}
    checks = [
        {"name": "stage5_validation_passed", "ok": bool(validation.get("valid")), "detail": f"{len(validation.get('issues', []))} issue(s) recorded"},
        {"name": "stages_1_2_guardrails_passed", "ok": bool(stages_1_2_passed), "detail": "from Stages 1-2 Output Guardrails"},
        {"name": "stages_3_4_guardrails_passed", "ok": bool(stages_3_4_passed), "detail": "from Stages 3-4 Output Guardrails"},
        {"name": "post_artifact_sanity_passed", "ok": bool(post_artifact_passed), "detail": "from Post-Artifact Sanity Check"},
    ]
    m = _TARGET_RE.search(change_text or "")
    if m:
        live = m.group(2).upper()
        bundled = ((bundle.get("change_json") or {}).get("target_table") or "").upper()
        checks.append({"name": "change_text_consistent_with_bundle", "ok": live == bundled, "detail": f"live='{live}', bundle='{bundled}'"})
    else:
        checks.append({"name": "change_text_consistent_with_bundle", "ok": True, "detail": "no extractable target in change text (skipped)"})
    return checks


def run_pre_promptfoo_guardrails(change_text, bundle, stages_1_2_passed, stages_3_4_passed, post_artifact_passed):
    return _run_guardrails("Pre-Promptfoo", "pre_promptfoo_guardrails", pre_promptfoo_checks(change_text, bundle, stages_1_2_passed, stages_3_4_passed, post_artifact_passed))


def _norm(value):
    return " ".join(str(value or "").upper().replace('"', "").replace("'", "").split())


def _json_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(value)
    except ValueError:
        return [value]
    return parsed if isinstance(parsed, list) else [parsed]


def _data_type_matches(ops_text, expected):
    compact_ops, compact_exp = re.sub(r"\s+", "", ops_text), re.sub(r"\s+", "", _norm(expected))
    if compact_exp in compact_ops:
        return True, "data type matched"
    m = re.match(r"([A-Z]+)\(?([0-9,]*)\)?", compact_exp)
    if not m:
        return False, f"expected parsed data type {expected} in operations"
    base, size = m.groups()
    if base not in compact_ops:
        return False, f"expected parsed data type base {base} in operations"
    if any(p and p not in compact_ops for p in size.split(",")):
        return False, f"expected parsed data type size {size} in operations"
    return True, "data type matched structurally"


def promptfoo_assert_checks(bundle, vars_):
    change = bundle.get("change_json") or {}
    operations = change.get("operations") or []
    ops_text = _norm(json.dumps(operations, ensure_ascii=False))
    exp_schema, exp_table = vars_.get("expected_schema"), vars_.get("expected_table")
    if exp_schema and exp_table:
        actual, expected = f"{_norm(change.get('target_schema'))}.{_norm(change.get('target_table'))}", f"{_norm(exp_schema)}.{_norm(exp_table)}"
        target = (actual == expected, f"expected target {expected}, got {actual}")
    else:
        target = (True, "target expectation not configured")
    exp_scope = vars_.get("expected_scope")
    checks = [
        {"name": "target_matches_expected", "ok": target[0], "detail": target[1]},
        {"name": "scope_matches_expected", "ok": not exp_scope or change.get("scope") == exp_scope, "detail": f"expected scope {exp_scope}, got {change.get('scope')}" if exp_scope else "scope expectation not configured"},
        {"name": "parsed_operation_present", "ok": isinstance(operations, list) and len(operations) > 0, "detail": "expected at least one parsed operation"},
    ]
    if vars_.get("eval_mode", "full_flow") == "parse_only":
        col = vars_.get("expected_added_column")
        ok, detail = (_norm(col) in ops_text, f"expected parsed added column {_norm(col)} in operations") if col else (True, "added column expectation not configured")
        checks.append({"name": "expected_added_column", "ok": ok, "detail": detail})
        dtype = vars_.get("expected_data_type")
        ok, detail = _data_type_matches(ops_text, dtype) if dtype else (True, "data type expectation not configured")
        checks.append({"name": "expected_data_type", "ok": ok, "detail": detail})
    else:
        risks = (bundle.get("impact_json") or {}).get("risks") or []
        sql = (bundle.get("sql") or bundle.get("sql_text") or "").lower()
        missing = [t for t in _json_list(vars_.get("sql_terms_json")) if str(t).lower() not in sql]
        validation = bundle.get("validation") or {}
        checks += [
            {"name": "impact_risks_present", "ok": isinstance(risks, list) and len(risks) > 0, "detail": "expected at least one impact risk"},
            {"name": "sql_terms_present", "ok": not missing, "detail": "missing SQL terms: " + ", ".join(map(str, missing))},
            {"name": "validation_passed", "ok": bool(validation.get("valid")), "detail": "validation issues: " + "; ".join(map(str, validation.get("issues") or []))},
        ]
        # Surface the production-safety checks as their own Promptfoo rows (validation_passed alone hides which failed).
        ran = {c["name"]: c for group in (validation.get("checks") or {}).values() for c in group}
        for name in ("sql_parses_as_postgres", "sql_executes_on_postgres", "no_unrequested_destructive_sql", "rollback_sql_present"):
            c = ran.get(name)
            checks.append({"name": name, "ok": bool(c and c["ok"]), "detail": c["detail"] if c else "check not run"})
    return checks
