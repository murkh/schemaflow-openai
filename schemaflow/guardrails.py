from agents import guardrail_span, trace

from .config import SCHEMAFLOW_TRACE_GROUP_ID
from .tracing import flush_traces, trace_function_result


def stages_1_2_checks(change_json, impact_json):
    change = change_json if isinstance(change_json, dict) else {}
    target_schema = (change.get("target_schema") or "").strip()
    target_table = (change.get("target_table") or "").strip()
    ops = change.get("operations")
    impacted = (impact_json.get("impacted_objects") if isinstance(impact_json, dict) else None) or []
    target_fqn = f"{target_schema}.{target_table}".upper() if target_schema and target_table else ""
    names = [(o.get("name") or "").upper() for o in impacted if isinstance(o, dict)]
    target_in_impact = any(n == target_fqn or (target_table and target_table.upper() in n) for n in names)
    malformed = [i for i, o in enumerate(impacted) if not (isinstance(o, dict) and o.get("type") and o.get("name") and o.get("reason"))]
    return [
        {
            "name": "parse_output_well_formed",
            "ok": bool(target_schema and target_table and isinstance(ops, list) and ops),
            "detail": f"target={target_schema}.{target_table}, ops={len(ops) if isinstance(ops, list) else 0}",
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


def run_stages_1_2_guardrails(change_json, impact_json):
    with trace("SchemaFlow Stages 1-2 Guardrails", group_id=SCHEMAFLOW_TRACE_GROUP_ID, metadata={"stage": "stages_1_2_guardrails"}):
        checks = stages_1_2_checks(change_json, impact_json)
        for c in checks:
            with guardrail_span(c["name"], triggered=not c["ok"]):
                trace_function_result(c["name"] + " detail", output_obj={"ok": c["ok"], "detail": c["detail"]})
        passed = all(c["ok"] for c in checks)
        trace_function_result("Stages 1-2 guardrails summary", output_obj={"passed": passed, "checks": checks})
    flush_traces()
    return passed, checks
