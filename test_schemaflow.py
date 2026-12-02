import os

os.environ.setdefault("OPENAI_API_KEY", "dummy")

from schemaflow.serialization import _parse_json_text
from schemaflow.tracing import _trace_metadata

assert _parse_json_text('```json\n{"a": 1}\n```') == {"a": 1}
assert _parse_json_text('noise {"a": 1} noise') == {"a": 1}
assert _trace_metadata({"a": 1, "b": True, "c": None}) == {"a": "1", "b": "true", "c": ""}
from schemaflow.models import ChangeRequestModel

assert ChangeRequestModel().notes == [] and ChangeRequestModel().target_table is None
from schemaflow.file_search import create_pdf_vector_store

for path, exc in [("missing.pdf", FileNotFoundError), ("pyproject.toml", ValueError)]:
    try:
        create_pdf_vector_store(path)
        raise AssertionError(f"{path} should raise {exc.__name__}")
    except exc:
        pass
from schemaflow.guardrails import stages_1_2_checks


def _ok(change, impact):
    return {c["name"]: c["ok"] for c in stages_1_2_checks(change, impact)}


good_change = {"target_schema": "sales", "target_table": "orders", "operations": [{"op": "add_column"}]}
good_impact = {"impacted_objects": [{"type": "table", "name": "SALES.ORDERS", "reason": "altered"}]}
assert all(_ok(good_change, good_impact).values())
assert not _ok({**good_change, "operations": []}, good_impact)["parse_output_well_formed"]
assert not _ok({**good_change, "target_table": None}, good_impact)["parse_output_well_formed"]
assert not _ok(good_change, {"impacted_objects": [{"type": "table", "name": "sales.orders"}]})["impacted_objects_well_formed"]
assert not _ok(good_change, {"impacted_objects": [{"type": "view", "name": None, "reason": "x"}]})["impact_includes_target"]
assert _ok(None, None) == {"parse_output_well_formed": False, "impact_includes_target": False, "impacted_objects_well_formed": True}
print("ok")
