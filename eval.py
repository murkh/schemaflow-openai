import json
import sys

from agents import trace

from schemaflow import (
    PDF_PATH,
    SCHEMAFLOW_TRACE_GROUP_ID,
    client,
    create_pdf_vector_store,
    ensure_promptfoo_node_runtime,
    flush_traces,
    get_assert,  # noqa: F401  Promptfoo assertion entrypoint (config: file://../../eval.py)
    parse_change,
    review_latest_promptfoo_results,
    run_flow,
    run_promptfoo_eval,
    setup_promptfoo_runtime,
    trace_function_result,
    write_promptfoo_config,
)


def _full_flow(change_text, pdf_path):
    if not pdf_path:
        return run_flow(change_text, None)
    vector_store, _ = create_pdf_vector_store(pdf_path)
    try:
        return run_flow(change_text, vector_store.id)
    finally:
        # Eval vector stores are throwaway: always delete.
        client.vector_stores.delete(vector_store_id=vector_store.id)


def call_api(prompt, options, context):
    """Promptfoo Python provider entrypoint (config id: file://../../eval.py)."""
    vars_ = (context or {}).get("vars", {})
    change_text = vars_.get("change_text") or prompt
    eval_mode = vars_.get("eval_mode", "full_flow")
    with trace("SchemaFlow Promptfoo Provider", group_id=SCHEMAFLOW_TRACE_GROUP_ID, metadata={"eval_mode": eval_mode}):
        try:
            if eval_mode == "parse_only":
                bundle = {"change_text": change_text, "change_json": parse_change(change_text), "validation": {"valid": True, "issues": []}}
            elif eval_mode == "full_flow":
                bundle = _full_flow(change_text, vars_.get("pdf_path"))
            else:
                raise ValueError(f"Unsupported eval_mode: {eval_mode}")
            bundle["eval_mode"] = eval_mode
            trace_function_result("Promptfoo provider output", input_obj={"eval_mode": eval_mode, "vars": vars_}, output_obj=bundle)
            return {"output": json.dumps(bundle, ensure_ascii=False)}
        finally:
            flush_traces()


def main():
    if len(sys.argv) > 1:
        with open(sys.argv[1], encoding="utf-8") as f:
            change_text = f.read()
    else:
        change_text = sys.stdin.read()
    if not change_text.strip():
        raise SystemExit("Change request text required: pass a file path or pipe via stdin")
    setup_promptfoo_runtime()
    ensure_promptfoo_node_runtime()
    write_promptfoo_config(change_text, PDF_PATH)
    returncode = run_promptfoo_eval()
    review_latest_promptfoo_results()
    if returncode:
        raise SystemExit(returncode)  # some eval cases failed: keep a non-zero exit for CI after the review is printed


if __name__ == "__main__":
    main()
