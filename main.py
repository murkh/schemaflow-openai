import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from agents import custom_span, trace

from schemaflow import (
    AGENTS_SDK_VERSION,
    ALEMBIC_CONFIG_PATH,
    ALEMBIC_SCRIPT_LOCATION,
    DELETE_VECTOR_STORE_AFTER_RUN,
    MODEL,
    PDF_PATH,
    PROMPTFOO_LATEST_JSON,
    RAG_VECTOR_STORE_ID,
    SCHEMAFLOW_TRACE_GROUP_ID,
    TRACE_INCLUDE_SENSITIVE_DATA,
    client,
    create_pdf_vector_store,
    flush_traces,
    pretty,
    render_alembic_migration,
    render_review_checklist,
    resolve_alembic_head,
    run_flow,
    run_post_artifact_guardrails,
    run_pre_promptfoo_guardrails,
    trace_function_result,
)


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
    down_revision = resolve_alembic_head(ALEMBIC_CONFIG_PATH, ALEMBIC_SCRIPT_LOCATION)
    print(
        "Alembic down_revision:",
        down_revision or "(none; set SCHEMAFLOW_ALEMBIC_CONFIG or SCHEMAFLOW_ALEMBIC_SCRIPT_LOCATION to auto-resolve)",
    )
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
        run_pipeline(change_text, rag_vector_store_id, down_revision=down_revision)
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


def _print_checks(label, checks):
    passed = all(c["ok"] for c in checks)
    print(f"{label}: {'PASS' if passed else 'FAIL'}")
    for c in checks:
        print(f"  [{'OK  ' if c['ok'] else 'FAIL'}] {c['name']:35s} {c['detail']}")
    return passed


def run_pipeline(change_text, rag_vector_store_id, down_revision=None):
    bundle = run_flow(change_text, rag_vector_store_id)
    change_json, impact_json, plan_json, sql_text = bundle["change_json"], bundle["impact_json"], bundle["plan"], bundle["sql"]
    rag_file_search_results = bundle["rag"]["file_search_results"]
    checks = bundle["validation"]["checks"]

    print("=" * 60)
    print("Stage 1 - Parse Change Request")
    print("=" * 60)
    pretty(change_json)

    print("\n" + "=" * 60)
    print("Stage 2 - Impact Analysis")
    print("=" * 60)
    if rag_vector_store_id:
        print("File Search results returned:", len(rag_file_search_results))
        for i, result in enumerate(rag_file_search_results, start=1):
            print(f"{i}. {result.get('filename') or result.get('file_id')} score={result.get('score')}")
    pretty(impact_json)

    print("\n" + "=" * 60)
    passed_12 = _print_checks("Stages 1-2 Output Guardrails", checks["stages_1_2"])

    print("\n" + "=" * 60)
    print("Stage 3 - Execution Plan")
    print("=" * 60)
    pretty(plan_json)

    print("\n" + "=" * 60)
    print("Stage 4 - SQL Generation")
    print("=" * 60)
    print(sql_text[:5000])

    print("\n" + "=" * 60)
    passed_34 = _print_checks("Stages 3-4 Output Guardrails", checks["stages_3_4"])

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

    revision = uuid.uuid4().hex[:12]
    slug = re.sub(r"[^a-z0-9]+", "_", (change_json.get("title") or "").lower()).strip("_")[:40] or "schemaflow"
    migration_path = Path("artifacts/migrations") / f"{revision}_{slug}.py"
    migration_path.parent.mkdir(parents=True, exist_ok=True)
    migration_path.write_text(render_alembic_migration(bundle, revision, datetime.now(timezone.utc).isoformat(), down_revision=down_revision), encoding="utf-8")
    review_path = out_dir / f"schemaflow_run_{ts}_review.md"
    review_path.write_text(render_review_checklist(bundle, out_path.resolve(), SCHEMAFLOW_TRACE_GROUP_ID, PROMPTFOO_LATEST_JSON.resolve(), migration_path.resolve()), encoding="utf-8")
    print("Alembic migration:", migration_path.resolve())
    print("Review checklist:", review_path.resolve())
    if (bundle.get("policy") or {}).get("requires_approval"):
        print("\n" + "=" * 60)
        print("APPROVAL REQUIRED (destructive operations detected)")
        print("=" * 60)
        print(f'Grant:  uv run python approve.py grant "{out_path.resolve()}" --approver <name> --reason "<reason>"')
        print(f'Verify: uv run python approve.py verify "{out_path.resolve()}"')
    pretty({"title": change_json.get("title"), "target": ".".join(x for x in [change_json.get("target_schema"), change_json.get("target_table")] if x), "rag_hits": len(rag_file_search_results), "plan_steps": len(plan_json.get("plan_steps", [])), "valid": bundle["validation"]["valid"], "issues": bundle["validation"]["issues"]})


if __name__ == "__main__":
    main()
