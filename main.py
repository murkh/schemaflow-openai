import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from agents import FileSearchTool, custom_span, trace

from schemaflow import (
    AGENTS_SDK_VERSION,
    CHANGE_OUTPUT_SCHEMA,
    DELETE_VECTOR_STORE_AFTER_RUN,
    IMPACT_OUTPUT_SCHEMA,
    MODEL,
    PDF_PATH,
    PLAN_OUTPUT_SCHEMA,
    RAG_MAX_RESULTS,
    RAG_VECTOR_STORE_ID,
    SCHEMAFLOW_TRACE_GROUP_ID,
    TRACE_INCLUDE_SENSITIVE_DATA,
    agent_file_search_results,
    client,
    create_pdf_vector_store,
    flush_traces,
    pretty,
    run_post_artifact_guardrails,
    run_pre_promptfoo_guardrails,
    run_schemaflow_json_agent,
    run_schemaflow_text_agent,
    run_stages_1_2_guardrails,
    run_stages_3_4_guardrails,
    trace_function_result,
)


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


def main():
    print("Using model:", MODEL)
    print("OpenAI Agents SDK:", AGENTS_SDK_VERSION)
    print("OpenAI organization:", os.getenv("OPENAI_ORG_ID") or "(default for API key)")
    print("Trace group:", SCHEMAFLOW_TRACE_GROUP_ID)
    print("Trace payloads include prompts/outputs:", TRACE_INCLUDE_SENSITIVE_DATA)

    if len(sys.argv) > 1:
        with open(sys.argv[1], encoding="utf-8") as f:
            change_text = f.read()
    else:
        change_text = sys.stdin.read()
    if not change_text.strip():
        raise SystemExit("Change request text required: pass a file path or pipe via stdin")
    if PDF_PATH and RAG_VECTOR_STORE_ID:
        raise SystemExit("Set only one of SCHEMAFLOW_PDF_PATH or SCHEMAFLOW_VECTOR_STORE_ID")
    created_vector_store = bool(PDF_PATH)
    if PDF_PATH:
        rag_vector_store, rag_vector_store_file = create_pdf_vector_store(PDF_PATH)
        rag_vector_store_id = rag_vector_store.id
        print("Created vector store:", rag_vector_store_id)
        print("Uploaded PDF status:", rag_vector_store_file.status)
    else:
        rag_vector_store_id = RAG_VECTOR_STORE_ID
        if not rag_vector_store_id:
            print("No PDF configured (SCHEMAFLOW_PDF_PATH); running without RAG.")

    try:
        run_pipeline(change_text, rag_vector_store_id)
    finally:
        # Runs on success or failure. Only deletes stores this run created; a user-supplied SCHEMAFLOW_VECTOR_STORE_ID is never touched.
        with trace("SchemaFlow Optional Cleanup", group_id=SCHEMAFLOW_TRACE_GROUP_ID, metadata={"stage": "optional_cleanup", "delete_vector_store_after_run": DELETE_VECTOR_STORE_AFTER_RUN}):
            if created_vector_store and DELETE_VECTOR_STORE_AFTER_RUN:
                with custom_span("Delete vector store", {"vector_store_id": rag_vector_store_id}):
                    client.vector_stores.delete(vector_store_id=rag_vector_store_id)
                print("Deleted vector store:", rag_vector_store_id)
            elif created_vector_store:
                trace_function_result("Vector store retained", output_obj={"vector_store_id": rag_vector_store_id, "expiration": "1 day"})
                print("Vector store retained with one-day expiration:", rag_vector_store_id)
            else:
                trace_function_result("No vector store cleanup", output_obj={"created": False, "vector_store_id": rag_vector_store_id})
                print("No vector store was created.")
        flush_traces()


def run_pipeline(change_text, rag_vector_store_id):
    # =============================================================
    # Stage 1 - Parse Change Request
    # =============================================================
    print("=" * 60)
    print("Stage 1 - Parse Change Request")
    print("=" * 60)
    parse_user = "Change Request:\n\n" + change_text
    change_json, parse_agent_result = run_schemaflow_json_agent(name="SchemaFlow Parse Agent", instructions=PARSE_SYSTEM, prompt=parse_user, output_schema=CHANGE_OUTPUT_SCHEMA, workflow_name="SchemaFlow Stage 1 Parse", metadata={"stage": "parse_change_request"})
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
    pretty(change_json)

    # =============================================================
    # Stage 2 - Impact Analysis
    # =============================================================
    print("\n" + "=" * 60)
    print("Stage 2 - Impact Analysis")
    print("=" * 60)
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
    if rag_vector_store_id:
        print("File Search results returned:", len(rag_file_search_results))
        for i, result in enumerate(rag_file_search_results, start=1):
            print(f"{i}. {result.get('filename') or result.get('file_id')} score={result.get('score')}")
    if isinstance(impact_json, dict):
        impact_json.setdefault("impacted_objects", [])
        impact_json.setdefault("risks", [])
        impact_json.setdefault("assumptions", [])
    pretty(impact_json)

    print("\n" + "=" * 60)
    passed_12, checks_12 = run_stages_1_2_guardrails(change_json, impact_json)
    print(f"Stages 1-2 Output Guardrails: {'PASS' if passed_12 else 'FAIL'}")
    for c in checks_12:
        print(f"  [{'OK  ' if c['ok'] else 'FAIL'}] {c['name']:35s} {c['detail']}")

    # =============================================================
    # Stage 3 - Execution Plan
    # =============================================================
    print("\n" + "=" * 60)
    print("Stage 3 - Execution Plan")
    print("=" * 60)
    plan_user = "\n\n".join(["CHANGE_JSON:\n" + json.dumps(change_json, ensure_ascii=False), "IMPACT_JSON:\n" + json.dumps(impact_json, ensure_ascii=False)])
    plan_json, plan_agent_result = run_schemaflow_json_agent(name="SchemaFlow Plan Agent", instructions=PLAN_SYSTEM, prompt=plan_user, output_schema=PLAN_OUTPUT_SCHEMA, workflow_name="SchemaFlow Stage 3 Execution Plan", metadata={"stage": "execution_plan"})
    if isinstance(plan_json, dict):
        plan_json.setdefault("plan_steps", [])
        plan_json.setdefault("prechecks", [])
        plan_json.setdefault("postchecks", [])
        plan_json.setdefault("rollback", [])
    pretty(plan_json)

    # =============================================================
    # Stage 4 - SQL Generation
    # =============================================================
    print("\n" + "=" * 60)
    print("Stage 4 - SQL Generation")
    print("=" * 60)
    sql_user = "\n\n".join(["CHANGE_JSON:\n" + json.dumps(change_json, ensure_ascii=False), "PLAN_JSON:\n" + json.dumps(plan_json, ensure_ascii=False)])
    sql_text, sql_agent_result = run_schemaflow_text_agent(name="SchemaFlow SQL Agent", instructions=SQL_SYSTEM, prompt=sql_user, workflow_name="SchemaFlow Stage 4 SQL Generation", metadata={"stage": "sql_generation"})
    print(sql_text[:5000])

    print("\n" + "=" * 60)
    passed_34, checks_34 = run_stages_3_4_guardrails(change_text, change_json, plan_json, sql_text)
    print(f"Stages 3-4 Output Guardrails: {'PASS' if passed_34 else 'FAIL'}")
    for c in checks_34:
        print(f"  [{'OK  ' if c['ok'] else 'FAIL'}] {c['name']:35s} {c['detail']}")

    # =============================================================
    # Final Bundle
    # =============================================================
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
    with trace("SchemaFlow Save Artifact", group_id=SCHEMAFLOW_TRACE_GROUP_ID, metadata={"stage": "save_artifact"}):
        out_dir = Path("artifacts/runs")
        out_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out_path = out_dir / f"schemaflow_run_{ts}.json"
        out_path.write_text(json.dumps(bundle, indent=2, ensure_ascii=False), encoding="utf-8")
        trace_function_result("Run artifact saved", input_obj={"bundle_keys": sorted(bundle.keys())}, output_obj={"path": str(out_path.resolve()), "bytes": out_path.stat().st_size})
    flush_traces()
    print("Saved artifact:", out_path.resolve())
    passed_pa, checks_pa = run_post_artifact_guardrails(out_path, bundle)
    print(f"Post-Artifact Sanity Check: {'PASS' if passed_pa else 'FAIL'}")
    for c in checks_pa:
        print(f"  [{'OK  ' if c['ok'] else 'FAIL'}] {c['name']:35s} {c['detail']}")
    passed_pp, checks_pp = run_pre_promptfoo_guardrails(change_text, bundle, passed_12, passed_34, passed_pa)
    print(f"Pre-Promptfoo Readiness: {'PASS' if passed_pp else 'FAIL'}")
    for c in checks_pp:
        print(f"  [{'OK  ' if c['ok'] else 'FAIL'}] {c['name']:35s} {c['detail']}")
    if not passed_pp:
        print("\nOne or more readiness checks failed. Promptfoo will likely fail or eval stale state.")
    pretty({"title": change_json.get("title"), "target": ".".join(x for x in [change_json.get("target_schema"), change_json.get("target_table")] if x), "rag_hits": len(rag_file_search_results), "plan_steps": len(plan_json.get("plan_steps", [])), "valid": validation["valid"], "issues": validation["issues"]})


if __name__ == "__main__":
    main()
