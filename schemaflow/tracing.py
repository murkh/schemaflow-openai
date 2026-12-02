import json

from agents import RunConfig, function_span
from agents.tracing import get_trace_provider

from .config import SCHEMAFLOW_TRACE_GROUP_ID, TRACE_INCLUDE_SENSITIVE_DATA


def _trace_metadata(metadata: dict | None = None):
    cleaned = {}
    for key, value in (metadata or {}).items():
        if value is None:
            cleaned[str(key)] = ""
        elif isinstance(value, bool):
            cleaned[str(key)] = "true" if value else "false"
        elif isinstance(value, (dict, list, tuple, set)):
            cleaned[str(key)] = json.dumps(value, ensure_ascii=False, default=str)
        else:
            cleaned[str(key)] = str(value)
    return cleaned


def _schemaflow_run_config(workflow_name: str, metadata: dict | None = None):
    return RunConfig(
        workflow_name=workflow_name,
        group_id=SCHEMAFLOW_TRACE_GROUP_ID,
        trace_include_sensitive_data=TRACE_INCLUDE_SENSITIVE_DATA,
        trace_metadata=_trace_metadata(
            {"notebook": "schemaflow_cookbook", **(metadata or {})}
        ),
    )


def trace_function_result(name: str, *, input_obj=None, output_obj=None):
    with function_span(
        name,
        input=json.dumps(input_obj, ensure_ascii=False, default=str)
        if input_obj is not None
        else None,
        output=json.dumps(output_obj, ensure_ascii=False, default=str)
        if output_obj is not None
        else None,
    ):
        pass


def flush_traces():
    get_trace_provider().force_flush()
