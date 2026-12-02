import os

os.environ.setdefault("OPENAI_API_KEY", "dummy")

from schemaflow.serialization import _parse_json_text
from schemaflow.tracing import _trace_metadata

assert _parse_json_text('```json\n{"a": 1}\n```') == {"a": 1}
assert _parse_json_text('noise {"a": 1} noise') == {"a": 1}
assert _trace_metadata({"a": 1, "b": True, "c": None}) == {"a": "1", "b": "true", "c": ""}
from schemaflow.models import ChangeRequestModel

assert ChangeRequestModel().notes == [] and ChangeRequestModel().target_table is None
print("ok")
