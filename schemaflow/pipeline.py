import json
from pathlib import Path

import sqlfluff
from agents import FileSearchTool, trace

from .catalog import fetch_table_catalog
from .config import (
    DRYRUN_DSN,
    ENVIRONMENTS,
    LINEAGE_JSON_PATH,
    OPENLINEAGE_DEPTH,
    OPENLINEAGE_NAMESPACE,
    OPENLINEAGE_URL,
    PG_DSN,
    RAG_MAX_RESULTS,
    SCHEMAFLOW_TRACE_GROUP_ID,
    SQL_MAX_RETRIES,
    SQL_TEMPLATE_PATH,
    SQLFLUFF_CONFIG_PATH,
)
from .deliverables import deployment_plan
from .file_search import agent_file_search_results
from .guardrails import (
    destructive_policy,
    dry_run_checks,
    lint_sql,
    run_stages_1_2_guardrails,
    run_stages_3_4_guardrails,
    stages_3_4_checks,
)
from .lineage import resolve_lineage
from .models import CHANGE_OUTPUT_SCHEMA, IMPACT_OUTPUT_SCHEMA, PLAN_OUTPUT_SCHEMA
from .runner import run_schemaflow_json_agent, run_schemaflow_text_agent
from .statements import split_rollback
from .tracing import trace_function_result


PARSE_SYSTEM = """
You are a precise information extraction system for database change requests.
Return STRICT JSON only (no prose, no code fences, no comments).
Required keys:
{
  "title": str,
  "domain": str|null,
  "target_schema": str|null,
  "target_table": str|null,
  "scope": "table"|"all_tables",
  "operations": [{"op": str, "details": object}],
  "notes": []
}
Rules:
- Use lowercase op names.
- If schema/table unknown, set null.
- If the request applies to all tables (not one specific table), set scope "all_tables" and target_schema/target_table null; otherwise scope "table".
- Keep details explicit and typed where possible.
""".strip()

IMPACT_SYSTEM = """
You are a cautious impact analysis assistant.
Inputs:
- change_json: normalized change request.
- optional File Search context from an uploaded IFD/reference PDF.
Task:
Return JSON exactly as:
{
  "impacted_objects": [
    {"type":"table|column|fk|index|view","name":str,"reason":str,"source":"file_search|ifd|inference"}
  ],
  "risks": [str],
  "assumptions": [str]
}
Rules:
- Be conservative when uncertain.
- Call out data quality/backfill risks explicitly.
- If File Search context is available, use it to ground table, column, and downstream-impact claims.
""".strip()

PLAN_SYSTEM = """
You are a senior data engineer creating a safe execution plan.
Inputs:
- change_json
- impact_json
Return JSON:
{
  "plan_steps": [{"id": "str", "description": "str"}],
  "prechecks": [str],
  "postchecks": [str],
  "rollback": [str]
}
Guidance:
- Include practical pre/post checks.
- Keep steps executable and concise.
""".strip()

SQL_SYSTEM = """
You are a senior data engineer producing SQL for multi-layer data stacks.
Output a SINGLE plaintext script with FIVE sections in order:
1) -- === LANDING (ODS) ===
2) -- === STAGING (STG) ===
3) -- === CORE (DIM/FACT/VIEW) ===
4) -- === MARTS (SERVING) ===
5) -- === ROLLBACK ===
Rules:
- PostgreSQL dialect.
- Order statements so every ALTER TABLE ... ADD COLUMN executes before any UPDATE, INSERT, index, or view referencing the new column.
- When the change request asks to backfill or source a new column from another table, include an executable UPDATE on the target table to populate existing rows (not only a downstream view JOIN), ordered after the ALTER TABLE.
- Prefer idempotent DDL where possible.
- Propagate requested changes through downstream layers.
- Include concise assumptions as comments.
- No destructive statements (DROP, TRUNCATE, DELETE, RENAME, column type changes) unless the change request explicitly asks for them; use CREATE OR REPLACE VIEW for view propagation.
- ROLLBACK section: executable SQL that reverses sections 1-4 in reverse order. If a step cannot be reversed, say so in a comment.
- If ORG_SQL_CONVENTIONS are provided, follow them.
""".strip()


def parse_change(change_text):
    # Stage 1 - Parse Change Request
    parse_user = "Change Request:\n\n" + change_text
    change_json, _ = run_schemaflow_json_agent(name="SchemaFlow Parse Agent", instructions=PARSE_SYSTEM, prompt=parse_user, output_schema=CHANGE_OUTPUT_SCHEMA, workflow_name="SchemaFlow Stage 1 Parse", metadata={"stage": "parse_change_request"})
    if isinstance(change_json, dict):
        change_json.setdefault("title", None)
        change_json.setdefault("domain", None)
        change_json.setdefault("target_schema", None)
        change_json.setdefault("target_table", None)
        change_json.setdefault("scope", "table")
        if not isinstance(change_json.get("operations"), list):
            change_json["operations"] = [change_json.get("operations")] if change_json.get("operations") else []
        if not isinstance(change_json.get("notes"), list):
            change_json["notes"] = []
    return change_json


def org_sql_conventions():
    """SCHEMAFLOW_SQL_TEMPLATE_PATH contents as a prompt part; [] when unset. A set-but-missing path raises."""
    if not SQL_TEMPLATE_PATH:
        return []
    return ["ORG_SQL_CONVENTIONS:\n" + Path(SQL_TEMPLATE_PATH).read_text(encoding="utf-8")]


def fetch_catalog(change_json):
    """Live catalog for single-table requests when SCHEMAFLOW_PG_DSN is set; None otherwise."""
    schema, table = change_json.get("target_schema"), change_json.get("target_table")
    if not PG_DSN or change_json.get("scope") == "all_tables" or not (schema and table):
        print("No catalog lookup (needs SCHEMAFLOW_PG_DSN and a single schema.table target).")
        return None
    with trace("SchemaFlow Catalog Lookup", group_id=SCHEMAFLOW_TRACE_GROUP_ID, metadata={"stage": "catalog_lookup"}):
        catalog = fetch_table_catalog(PG_DSN, schema, table)
        trace_function_result("Catalog fetched", input_obj={"schema": schema, "table": table}, output_obj=catalog)
    return catalog


def fetch_lineage(change_json):
    """OpenLineage graph for single-table requests when URL or JSON path is set; None otherwise."""
    schema, table = change_json.get("target_schema"), change_json.get("target_table")
    if (not OPENLINEAGE_URL and not LINEAGE_JSON_PATH) or change_json.get("scope") == "all_tables" or not (schema and table):
        print("No lineage lookup (needs SCHEMAFLOW_OPENLINEAGE_URL or SCHEMAFLOW_LINEAGE_JSON_PATH and a single schema.table target).")
        return None
    target = f"{schema}.{table}"
    with trace("SchemaFlow Lineage Lookup", group_id=SCHEMAFLOW_TRACE_GROUP_ID, metadata={"stage": "lineage_lookup"}):
        lineage = resolve_lineage(
            target,
            openlineage_url=OPENLINEAGE_URL,
            namespace=OPENLINEAGE_NAMESPACE,
            json_path=LINEAGE_JSON_PATH,
            depth=OPENLINEAGE_DEPTH,
        )
        trace_function_result("Lineage fetched", input_obj={"target": target, "namespace": OPENLINEAGE_NAMESPACE}, output_obj=lineage)
    return lineage


def _sql_repair_failures(change_text, change_json, plan_json, sql_text, dry_run_dsn):
    checks = stages_3_4_checks(change_text, change_json, plan_json, sql_text) + dry_run_checks(dry_run_dsn, sql_text)
    return [f"{c['name']}: {c['detail']}" for c in checks if not c["ok"] and c["name"] != "plan_sections_populated"]


def generate_sql_with_repair(
    change_text,
    change_json,
    plan_json,
    sql_user,
    *,
    sql_agent=None,
    dry_run_dsn=DRYRUN_DSN,
    max_retries=None,
):
    """Run Stage 4 SQL generation with a bounded self-repair retry loop on deterministic/dry-run failures."""
    retries = SQL_MAX_RETRIES if max_retries is None else max(0, max_retries)
    if sql_agent is None:
        def sql_agent(prompt, attempt):
            workflow = "SchemaFlow Stage 4 SQL Generation" if attempt == 0 else "SchemaFlow Stage 4 SQL Repair"
            metadata = {"stage": "sql_generation"} if attempt == 0 else {"stage": "sql_repair", "attempt": attempt}
            text, _ = run_schemaflow_text_agent(
                name="SchemaFlow SQL Agent",
                instructions=SQL_SYSTEM,
                prompt=prompt,
                workflow_name=workflow,
                metadata=metadata,
            )
            return text

    repair_history = []
    sql_text = sql_agent(sql_user, 0)
    for attempt in range(1, retries + 1):
        failures = _sql_repair_failures(change_text, change_json, plan_json, sql_text, dry_run_dsn)
        if not failures:
            break
        repair_history.append({"attempt": attempt - 1, "issues": failures})
        repair_prompt = "\n\n".join([
            sql_user,
            "PREVIOUS_SQL_DRAFT:\n" + (sql_text or ""),
            "VALIDATION_FAILURES_TO_FIX:\n" + "\n".join(f"- {f}" for f in failures),
            "Return the complete corrected 5-section Postgres SQL script fixing every listed failure.",
        ])
        sql_text = sql_agent(repair_prompt, attempt)
    return sql_text, repair_history


def run_flow(change_text, rag_vector_store_id):
    """Stages 1-4 + stage guardrails; returns the final bundle."""
    org_part = org_sql_conventions()  # read first: a bad template path fails before any LLM spend
    change_json = parse_change(change_text)
    catalog = fetch_catalog(change_json)
    catalog_part = ["CATALOG_JSON (live Postgres catalog; authoritative for existing columns, types, indexes, dependent views):\n" + json.dumps(catalog, ensure_ascii=False)] if catalog else []
    lineage = fetch_lineage(change_json)
    lineage_part = ["LINEAGE_JSON (OpenLineage upstream/downstream dependencies for target):\n" + json.dumps(lineage, ensure_ascii=False)] if lineage else []

    # Stage 2 - Impact Analysis
    impact_user_parts = ["CHANGE_JSON:\n" + json.dumps(change_json, ensure_ascii=False), *catalog_part, *lineage_part]
    impact_tools = []
    if rag_vector_store_id:
        impact_tools.append(FileSearchTool(vector_store_ids=[rag_vector_store_id], max_num_results=RAG_MAX_RESULTS, include_search_results=True))
        impact_user_parts.append("Use the file_search tool against the uploaded PDF to look for relevant IFD, schema, table, column, lineage, and downstream dependency context before returning JSON.")
    impact_json, impact_agent_result = run_schemaflow_json_agent(name="SchemaFlow Impact Agent", instructions=IMPACT_SYSTEM, prompt="\n\n".join(impact_user_parts), output_schema=IMPACT_OUTPUT_SCHEMA, tools=impact_tools, workflow_name="SchemaFlow Stage 2 Impact Analysis", metadata={"stage": "impact_analysis", "rag_enabled": bool(rag_vector_store_id)})
    try:
        rag_file_search_results = agent_file_search_results(impact_agent_result)
    except Exception as exc:
        rag_file_search_results = []
        print(f"File Search result summary skipped: {type(exc).__name__}: {exc}")
    if isinstance(impact_json, dict):
        impact_json.setdefault("impacted_objects", [])
        impact_json.setdefault("risks", [])
        impact_json.setdefault("assumptions", [])

    # Stage 3 - Execution Plan
    plan_user = "\n\n".join(["CHANGE_JSON:\n" + json.dumps(change_json, ensure_ascii=False), "IMPACT_JSON:\n" + json.dumps(impact_json, ensure_ascii=False), *catalog_part, *lineage_part])
    plan_json, _ = run_schemaflow_json_agent(name="SchemaFlow Plan Agent", instructions=PLAN_SYSTEM, prompt=plan_user, output_schema=PLAN_OUTPUT_SCHEMA, workflow_name="SchemaFlow Stage 3 Execution Plan", metadata={"stage": "execution_plan"})
    if isinstance(plan_json, dict):
        plan_json.setdefault("plan_steps", [])
        plan_json.setdefault("prechecks", [])
        plan_json.setdefault("postchecks", [])
        plan_json.setdefault("rollback", [])

    # Stage 4 - SQL Generation (with bounded self-repair)
    sql_user = "\n\n".join(["CHANGE_JSON:\n" + json.dumps(change_json, ensure_ascii=False), "PLAN_JSON:\n" + json.dumps(plan_json, ensure_ascii=False), *catalog_part, *org_part])
    sql_text, repair_history = generate_sql_with_repair(change_text, change_json, plan_json, sql_user)
    return assemble_bundle(change_text, change_json, impact_json, plan_json, sql_text, catalog, rag_vector_store_id, rag_file_search_results, sql_repair=repair_history, lineage=lineage)


def assemble_bundle(change_text, change_json, impact_json, plan_json, sql_text, catalog=None, rag_vector_store_id=None, rag_file_search_results=(), sql_repair=(), lineage=None):
    """Deterministic tail of the flow (guardrails, lint/format, policy, deployment plan). Golden fixtures replay recorded LLM outputs through it."""
    rag_file_search_results = list(rag_file_search_results)
    repair_history = list(sql_repair)
    passed_12, checks_12 = run_stages_1_2_guardrails(change_json, impact_json, catalog, lineage)
    passed_34, checks_34 = run_stages_3_4_guardrails(change_text, change_json, plan_json, sql_text, DRYRUN_DSN)
    forward_sql, rollback_sql = split_rollback(sql_text or "")
    sqlfluff_config = str(SQLFLUFF_CONFIG_PATH) if SQLFLUFF_CONFIG_PATH.exists() else None

    validation = {
        "valid": passed_12 and passed_34,
        "issues": [f"{c['name']}: {c['detail']}" for c in checks_12 + checks_34 if not c["ok"]],
        "checks": {"stages_1_2": checks_12, "stages_3_4": checks_34},
    }
    with trace("SchemaFlow Final Bundle", group_id=SCHEMAFLOW_TRACE_GROUP_ID, metadata={"stage": "final_bundle"}):
        bundle = {
            "summary": {"impact_risks": impact_json.get("risks", []), "rag_hits": len(rag_file_search_results)},
            "rag": {"vector_store_id": rag_vector_store_id, "file_search_results": rag_file_search_results},
            "catalog": catalog,
            "lineage": lineage,
            "change_json": change_json,
            "impact_json": impact_json,
            "plan": plan_json,
            "sql": sql_text,
            "sql_formatted": sqlfluff.fix(forward_sql, dialect="postgres", config_path=sqlfluff_config),
            "rollback_sql": rollback_sql,
            "sql_lint": [f"{code} L{line}: {desc}" for code, line, desc in lint_sql(forward_sql)],
            "sql_repair": {"attempts": len(repair_history), "retried": bool(repair_history), "history": repair_history},
            "policy": destructive_policy(change_text, sql_text),
            "validation": validation,
        }
        bundle["deployment_plan"] = deployment_plan(bundle, ENVIRONMENTS)
        trace_function_result("Final bundle assembled", output_obj=bundle)
    return bundle
