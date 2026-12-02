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
all_change = {"target_schema": None, "target_table": None, "scope": "all_tables", "operations": [{"op": "modify_column"}]}
assert all(_ok(all_change, {"impacted_objects": [{"type": "table", "name": "all tables with int PKs", "reason": "x"}]}).values())
assert not _ok({**all_change, "operations": []}, good_impact)["parse_output_well_formed"]
assert not _ok(all_change, {"impacted_objects": []})["impact_includes_target"]
assert _ok(None, None) == {"parse_output_well_formed": False, "impact_includes_target": False, "impacted_objects_well_formed": True}
from schemaflow.guardrails import stages_3_4_checks


def _ok34(text, sql, cols=("email",), plan=None, table=None):
    change = {"target_table": table, "operations": [{"op": "add_column", "details": {"column": c}} for c in cols]}
    plan = plan if plan is not None else {k: ["x"] for k in ["plan_steps", "prechecks", "postchecks", "rollback"]}
    return {c["name"]: c["ok"] for c in stages_3_4_checks(text, change, plan, sql)}


assert not _ok34("add column qty INT", "ALTER TABLE t ADD CONSTRAINT pk PRIMARY KEY (id);", cols=("qty",))["data_type_propagated_to_sql"]
assert _ok34("add column email VARCHAR (255) nullable", "ALTER TABLE t ADD COLUMN email VARCHAR(255);")["data_type_propagated_to_sql"]
assert not _ok34("add column email TEXT not null", "ALTER TABLE t ADD COLUMN email TEXT;\nSELECT 1 FROM t WHERE email IS NOT NULL;")["nullability_matches_request"]
assert not _ok34("add nullable column", "ALTER TABLE t ADD COLUMN email TEXT;", cols=())["nullability_matches_request"]
assert _ok34("add non-nullable column email TEXT", "ALTER TABLE t ADD COLUMN email TEXT NOT NULL;")["nullability_matches_request"]
assert not _ok34("add column email TEXT nullable", "ALTER TABLE t ADD COLUMN email TEXT NOT NULL;")["nullability_matches_request"]
assert _ok34("add column email TEXT not null", "ALTER TABLE t ADD COLUMN email TEXT\n  NOT NULL;")["nullability_matches_request"]  # split across lines
assert _ok34("add column email TEXT not null", "DO $$ BEGIN ALTER TABLE t ADD COLUMN email TEXT NOT NULL; END $$;")["nullability_matches_request"]
assert _ok34("add column qty INTEGER", "ALTER TABLE t ADD COLUMN qty INT;", cols=("qty",))["data_type_propagated_to_sql"]
assert not _ok34("add column email TEXT not null", "ALTER TABLE (( garbage")["nullability_matches_request"]
assert not _ok34("x", "", plan={"plan_steps": ["a"]})["plan_sections_populated"]
assert not _ok34("add column email TEXT not null", None)["nullability_matches_request"]  # None SQL fails, no crash
assert not _ok34("x", "  ")["sql_not_empty"]
assert not _ok34("add email", "ALTER TABLE t ADD COLUMN email_verified BOOL;")["sql_references_columns"]
assert not _ok34("add email", "ALTER TABLE t ADD COLUMN email TEXT;", table="users")["sql_references_target_table"]
assert _ok34("add email", "ALTER TABLE app.users ADD COLUMN email TEXT;", table="users")["sql_references_target_table"]
assert not _ok34("add email and backfill it", "ALTER TABLE t ADD COLUMN email TEXT;")["sql_has_required_statements"]
assert _ok34("add email and backfill it", "ALTER TABLE t ADD COLUMN email TEXT;\nUPDATE t SET email = 'x';")["sql_has_required_statements"]
assert _ok34("add email with an index", "ALTER\n TABLE t ADD COLUMN email TEXT;\nCREATE\n  INDEX ix ON t (email);")["sql_has_required_statements"]
assert _ok34("update the email column type", "ALTER TABLE t ALTER COLUMN email TYPE TEXT;")["sql_has_required_statements"]  # "update" alone needs no UPDATE
import json
import tempfile
from pathlib import Path

from schemaflow.guardrails import post_artifact_checks


def _okpa(path, bundle):
    return {c["name"]: c["ok"] for c in post_artifact_checks(path, bundle)}


with tempfile.TemporaryDirectory() as _d:
    _p = Path(_d) / "run.json"
    _b = {"sql": "x", "plan": {}}
    assert _okpa(_p, _b) == {"artifact_file_persisted": False, "artifact_roundtrip_keys_match": False}  # missing
    _p.write_text(json.dumps(_b), encoding="utf-8")
    assert _okpa(_p, _b) == {"artifact_file_persisted": True, "artifact_roundtrip_keys_match": True}
    assert not _okpa(_p, {**_b, "extra": 1})["artifact_roundtrip_keys_match"]
    _p.write_text("{ not json", encoding="utf-8")
    assert _okpa(_p, _b) == {"artifact_file_persisted": True, "artifact_roundtrip_keys_match": False}  # corrupt
    _p.write_text("42", encoding="utf-8")
    assert not _okpa(_p, _b)["artifact_roundtrip_keys_match"]  # non-iterable JSON, no crash
from schemaflow.guardrails import pre_promptfoo_checks


def _okpp(text, target="orders", pa=True):
    bundle = {"change_json": {"target_table": target}, "validation": {"valid": True, "issues": []}}
    return {c["name"]: c["ok"] for c in pre_promptfoo_checks(text, bundle, True, True, pa)}


assert all(_okpp("add column email to sales.orders").values())
assert not _okpp("add column email to sales.users")["change_text_consistent_with_bundle"]
assert _okpp("add email everywhere", target=None)["change_text_consistent_with_bundle"]  # no schema.table, skipped
assert not _okpp("add column to sales.orders", pa=False)["post_artifact_sanity_passed"]

from schemaflow.promptfoo import _node_is_supported

assert [_node_is_supported(v) for v in [(20, 20, 0), (20, 19, 9), (21, 0, 0), (22, 21, 0), (22, 22, 0), (26, 2, 0)]] == [True, False, False, False, True, True]
from schemaflow.promptfoo import EXTRA_REGRESSION_CASES, build_eval_case, infer_eval_expectations, preflight_eval_case

_e = infer_eval_expectations(EXTRA_REGRESSION_CASES[0]["vars"]["change_text"])
assert (_e["expected_schema"], _e["expected_table"], _e["expected_added_column"], _e["expected_data_type"]) == ("ODS", "ODS_PLIM_STYLE", "COLOR_CODE", "VARCHAR(10)")
assert _e["sql_terms"] == ["ODS_PLIM_STYLE", "COLOR_CODE", "VARCHAR(10)", "ALTER TABLE", "UPDATE"]
assert infer_eval_expectations("add column email TEXT to sales.users")["expected_added_column"] == "EMAIL"
assert infer_eval_expectations("update the email column type on sales.users")["validation_keywords"] == ["ALTER TABLE"]
assert all(not preflight_eval_case(c)["errors"] for c in EXTRA_REGRESSION_CASES)
assert preflight_eval_case(build_eval_case("x", "add a column somewhere please"))["errors"] == ["could not infer target schema/table"]
assert preflight_eval_case(build_eval_case("x", "add column email TEXT to sales.users", pdf_path="missing.pdf"))["errors"] == ["pdf_path does not exist: missing.pdf"]

from eval import call_api

try:
    call_api("x", {}, {"vars": {"eval_mode": "bogus"}})
    raise AssertionError("expected ValueError")
except ValueError as exc:
    assert "Unsupported eval_mode" in str(exc)
from schemaflow.guardrails import promptfoo_assert_checks


def _okpf(bundle, **vars_):
    return {c["name"]: c["ok"] for c in promptfoo_assert_checks(bundle, vars_)}


_pb = {"change_json": {"target_schema": "sales", "target_table": '"orders"', "operations": [{"column": "email", "data_type": "varchar", "length": 255}]}}
_pv = {"eval_mode": "parse_only", "expected_schema": "SALES", "expected_table": "ORDERS", "expected_added_column": "email", "expected_data_type": "VARCHAR(255)"}
assert all(_okpf(_pb, **_pv).values())  # structural data type match
assert not _okpf(_pb, **{**_pv, "expected_table": "users"})["target_matches_expected"]
assert not _okpf(_pb, **{**_pv, "expected_data_type": "VARCHAR(100)"})["expected_data_type"]
_fb = {**_pb, "impact_json": {"risks": ["r"]}, "sql": "ALTER TABLE sales.orders ADD email VARCHAR(255)", "validation": {"valid": True, "issues": []}}
assert all(_okpf(_fb, sql_terms_json='["alter table", "add"]').values())
assert not _okpf(_fb, sql_terms_json='["drop"]')["sql_terms_present"]
assert not _okpf({**_fb, "validation": {"valid": False, "issues": ["x"]}})["validation_passed"]
assert not _okpf({**_fb, "impact_json": {"risks": []}})["impact_risks_present"]
print("ok")
