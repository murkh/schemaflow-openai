import json
import logging
import re

import sqlglot
from agents import guardrail_span, trace
from sqlglot import exp

from .config import SCHEMAFLOW_TRACE_GROUP_ID
from .tracing import flush_traces, trace_function_result


def stages_1_2_checks(change_json, impact_json):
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
    ]


_DTYPE_RE = re.compile(
    r"\b(?:add\s+(?:column\s+)?\w+\s+|column\s+\w+\s+)"
    r"((?:var)?char\s*\([^)]*\)|text|integer|int|bigint|boolean|date|timestamp"
    r"|numeric\s*\([^)]*\)|decimal\s*\([^)]*\)|float|double)(?!\w)",
    re.I,
)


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
    sql = sql_text or ""
    checks = []

    def check(name, ok, detail):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    plan = plan_json if isinstance(plan_json, dict) else {}
    missing = [k for k in ["plan_steps", "prechecks", "postchecks", "rollback"] if not plan.get(k)]
    check("plan_sections_populated", not missing, "all four populated" if not missing else f"empty: {missing}")

    cols = []
    for op in ((change_json.get("operations") if isinstance(change_json, dict) else None) or []):
        details = op.get("details") if isinstance(op, dict) else None
        if isinstance(details, dict):
            cols += [v.strip().lower() for k in ("column", "column_name", "name") if isinstance(v := details.get(k), str) and v.strip()]
    try:
        facts = [f for f in _column_facts(sql) if f[0] in cols]
        parse_error = None
    except sqlglot.errors.SqlglotError as e:
        facts, parse_error = [], f"SQL parse error: {str(e)[:200]}"

    m = _DTYPE_RE.search(text)
    if not m:
        check("data_type_propagated_to_sql", True, "no data type referenced in change request (skipped)")
    else:
        dtype = " ".join(m.group(1).upper().split())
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
    table = ((change_json.get("target_table") if isinstance(change_json, dict) else None) or "").strip()
    if not table:
        check("sql_references_target_table", True, "no target table in change request (skipped)")
    else:
        check("sql_references_target_table", in_sql(table), f"expected {table}")
    missing_cols = [c for c in dict.fromkeys(cols) if not in_sql(c)]
    check("sql_references_columns", not missing_cols, f"missing: {missing_cols}" if missing_cols else f"all present: {cols}")
    required = {"ALTER TABLE": r"\balter\s+table\b"}
    if re.search(r"\b(?:backfill|source\s+it\s+from)\b", text, re.I):
        required["UPDATE"] = r"\bupdate\b"
    if re.search(r"\bindex\b", text, re.I):
        required["CREATE INDEX"] = r"\bcreate\s+(?:unique\s+)?index\b"
    missing_kw = [k for k, rx in required.items() if not re.search(rx, sql, re.I)]
    check("sql_has_required_statements", not missing_kw, f"missing: {missing_kw}" if missing_kw else f"all present: {list(required)}")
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


def run_stages_1_2_guardrails(change_json, impact_json):
    return _run_guardrails("Stages 1-2", "stages_1_2_guardrails", stages_1_2_checks(change_json, impact_json))


def run_stages_3_4_guardrails(change_text, change_json, plan_json, sql_text):
    return _run_guardrails("Stages 3-4", "stages_3_4_guardrails", stages_3_4_checks(change_text, change_json, plan_json, sql_text))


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
    m = re.search(r"\b(?:to|from|in|on)\s+([A-Za-z_][\w$]*)\.([A-Za-z_][\w$]*)", change_text or "", re.I)
    if m:
        live = m.group(2).upper()
        bundled = ((bundle.get("change_json") or {}).get("target_table") or "").upper()
        checks.append({"name": "change_text_consistent_with_bundle", "ok": live == bundled, "detail": f"live='{live}', bundle='{bundled}'"})
    else:
        checks.append({"name": "change_text_consistent_with_bundle", "ok": True, "detail": "no extractable target in change text (skipped)"})
    return checks


def run_pre_promptfoo_guardrails(change_text, bundle, stages_1_2_passed, stages_3_4_passed, post_artifact_passed):
    return _run_guardrails("Pre-Promptfoo", "pre_promptfoo_guardrails", pre_promptfoo_checks(change_text, bundle, stages_1_2_passed, stages_3_4_passed, post_artifact_passed))
