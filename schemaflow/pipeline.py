import json

from agents import FileSearchTool, trace

from .config import RAG_MAX_RESULTS, SCHEMAFLOW_TRACE_GROUP_ID
from .file_search import agent_file_search_results
from .guardrails import run_stages_1_2_guardrails, run_stages_3_4_guardrails
from .models import CHANGE_OUTPUT_SCHEMA, IMPACT_OUTPUT_SCHEMA, PLAN_OUTPUT_SCHEMA
from .runner import run_schemaflow_json_agent, run_schemaflow_text_agent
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
Output a SINGLE plaintext script with FOUR sections in order:
1) -- === LANDING (ODS) ===
2) -- === STAGING (STG) ===
3) -- === CORE (DIM/FACT/VIEW) ===
4) -- === MARTS (SERVING) ===
Rules:
- PostgreSQL dialect.
- Prefer idempotent DDL where possible.
- Propagate requested changes through downstream layers.
- Include concise assumptions as comments.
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


def run_flow(change_text, rag_vector_store_id):
    """Stages 1-4 + stage guardrails; returns the final bundle."""
    change_json = parse_change(change_text)

    # Stage 2 - Impact Analysis
    impact_user_parts = ["CHANGE_JSON:\n" + json.dumps(change_json, ensure_ascii=False)]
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
    passed_12, checks_12 = run_stages_1_2_guardrails(change_json, impact_json)

    # Stage 3 - Execution Plan
    plan_user = "\n\n".join(["CHANGE_JSON:\n" + json.dumps(change_json, ensure_ascii=False), "IMPACT_JSON:\n" + json.dumps(impact_json, ensure_ascii=False)])
    plan_json, _ = run_schemaflow_json_agent(name="SchemaFlow Plan Agent", instructions=PLAN_SYSTEM, prompt=plan_user, output_schema=PLAN_OUTPUT_SCHEMA, workflow_name="SchemaFlow Stage 3 Execution Plan", metadata={"stage": "execution_plan"})
    if isinstance(plan_json, dict):
        plan_json.setdefault("plan_steps", [])
        plan_json.setdefault("prechecks", [])
        plan_json.setdefault("postchecks", [])
        plan_json.setdefault("rollback", [])

    # Stage 4 - SQL Generation
    sql_user = "\n\n".join(["CHANGE_JSON:\n" + json.dumps(change_json, ensure_ascii=False), "PLAN_JSON:\n" + json.dumps(plan_json, ensure_ascii=False)])
    sql_text, _ = run_schemaflow_text_agent(name="SchemaFlow SQL Agent", instructions=SQL_SYSTEM, prompt=sql_user, workflow_name="SchemaFlow Stage 4 SQL Generation", metadata={"stage": "sql_generation"})
    passed_34, checks_34 = run_stages_3_4_guardrails(change_text, change_json, plan_json, sql_text)

    validation = {
        "valid": passed_12 and passed_34,
        "issues": [f"{c['name']}: {c['detail']}" for c in checks_12 + checks_34 if not c["ok"]],
        "checks": {"stages_1_2": checks_12, "stages_3_4": checks_34},
    }
    with trace("SchemaFlow Final Bundle", group_id=SCHEMAFLOW_TRACE_GROUP_ID, metadata={"stage": "final_bundle"}):
        bundle = {
            "summary": {"impact_risks": impact_json.get("risks", []), "rag_hits": len(rag_file_search_results)},
            "rag": {"vector_store_id": rag_vector_store_id, "file_search_results": rag_file_search_results},
            "change_json": change_json,
            "impact_json": impact_json,
            "plan": plan_json,
            "sql": sql_text,
            "validation": validation,
        }
        trace_function_result("Final bundle assembled", output_obj=bundle)
    return bundle
