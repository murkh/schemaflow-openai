from datetime import datetime, timezone
from pathlib import Path

from agents import custom_span, trace

from .config import SCHEMAFLOW_TRACE_GROUP_ID, client
from .serialization import _model_dump
from .tracing import flush_traces, trace_function_result


def create_pdf_vector_store(pdf_path):
    pdf_path = Path(pdf_path).expanduser().resolve()
    if not pdf_path.exists():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")
    if pdf_path.suffix.lower() != ".pdf":
        raise ValueError(f"Expected a PDF file, got: {pdf_path}")
    with trace(
        "SchemaFlow PDF Vector Store",
        group_id=SCHEMAFLOW_TRACE_GROUP_ID,
        metadata={"step": "pdf_vector_store", "pdf_path": str(pdf_path)},
    ):
        with custom_span("Create vector store", {"pdf_path": str(pdf_path)}):
            vector_store = client.vector_stores.create(
                name="schemaflow-"
                + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
                expires_after={"anchor": "last_active_at", "days": 1},
            )
        with custom_span(
            "Upload PDF to vector store",
            {"vector_store_id": vector_store.id, "pdf_path": str(pdf_path)},
        ):
            with pdf_path.open("rb") as handle:
                vector_store_file = client.vector_stores.files.upload_and_poll(
                    vector_store_id=vector_store.id, file=handle
                )
        trace_function_result(
            "PDF vector store ready",
            input_obj={"pdf_path": str(pdf_path)},
            output_obj={
                "vector_store_id": vector_store.id,
                "status": vector_store_file.status,
            },
        )
    flush_traces()
    if vector_store_file.status != "completed":
        raise RuntimeError(
            f"PDF indexing failed ({vector_store_file.status}): {vector_store_file.last_error}"
        )
    return vector_store, vector_store_file


def _collect_file_search_results(value):
    results = []
    seen = set()

    def visit(node):
        if node is None or isinstance(node, (str, int, float, bool, bytes)):
            return
        if isinstance(node, type) or callable(node):
            return
        node_id = id(node)
        if node_id in seen:
            return
        seen.add(node_id)
        node = _model_dump(node)
        if node is None or isinstance(node, (str, int, float, bool, bytes)):
            return
        if isinstance(node, type) or callable(node):
            return
        if isinstance(node, dict):
            if node.get("type") == "file_search_call":
                for result in node.get("results", []) or []:
                    result = _model_dump(result)
                    if isinstance(result, dict):
                        text = result.get("text") or result.get("content") or ""
                        if isinstance(text, list):
                            text = "\n".join(str(x) for x in text)
                        results.append(
                            {
                                "file_id": result.get("file_id"),
                                "filename": result.get("filename")
                                or result.get("file_name")
                                or result.get("title"),
                                "score": result.get("score"),
                                "text_preview": str(text)[:1200],
                            }
                        )
            for child in node.values():
                visit(child)
        elif isinstance(node, (list, tuple, set)):
            for child in node:
                visit(child)

    visit(value)
    return results


def agent_file_search_results(run_result):
    return _collect_file_search_results(run_result)
