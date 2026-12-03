import os

os.environ.setdefault("OPENAI_API_KEY", "dummy")
os.environ.setdefault("OPENAI_AGENTS_DISABLE_TRACING", "1")
from agents import set_tracing_disabled

set_tracing_disabled(True)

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
assert _ok(None, None) == {"parse_output_well_formed": False, "impact_includes_target": False, "impacted_objects_well_formed": True, "catalog_target_exists": True, "catalog_added_columns_absent": True, "lineage_downstream_covered": True}
from schemaflow.guardrails import catalog_checks


def _okcat(change, catalog):
    return {c["name"]: c["ok"] for c in catalog_checks(change, catalog)}


_cat = {"schema": "sales", "table": "orders", "exists": True, "columns": [{"name": "Email"}], "indexes": [], "dependent_views": []}
_add = lambda col: {"operations": [{"op": "add_column", "details": {"column": col}}]}
assert all(_okcat(_add("phone"), _cat).values())
assert not _okcat(_add("email"), _cat)["catalog_added_columns_absent"]  # case-insensitive clash
assert _okcat({"operations": [{"op": "modify_column", "details": {"column": "email"}}]}, _cat)["catalog_added_columns_absent"]  # only ADD ops clash
assert not _okcat(_add("phone"), {**_cat, "exists": False, "columns": []})["catalog_target_exists"]
assert _okcat({"operations": [{"op": "create_table"}]}, {**_cat, "exists": False, "columns": []})["catalog_target_exists"]
assert not _okcat({"operations": [{"op": "create_index"}]}, {**_cat, "exists": False, "columns": []})["catalog_target_exists"]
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
for _neg in ("Add email. No historical backfill is required.", "Add email without backfilling it.", "Add email; backfill is not needed."):
    assert _ok34(_neg, "ALTER TABLE t ADD COLUMN email TEXT;")["sql_has_required_statements"], _neg
assert not _ok34("No index needed. Backfill it from crm.customers.", "ALTER TABLE t ADD COLUMN email TEXT;")["sql_has_required_statements"]  # negation in another sentence doesn't cancel
assert _ok34("x", "CREATE EXTENSION IF NOT EXISTS pgcrypto;\nDO $$ BEGIN ALTER TABLE t ADD COLUMN email TEXT; END $$;")["sql_parses_as_postgres"]
assert not _ok34("x", "ALTER TABLE t MODIFY email VARCHAR(10);")["sql_parses_as_postgres"]  # MySQL syntax
assert not _ok34("x", "ALTER TABLE (( garbage")["sql_parses_as_postgres"]
assert not _ok34("x", "")["sql_parses_as_postgres"]
assert not _ok34("add column email TEXT", "ALTER TABLE t ADD COLUMN email TEXT;\nDROP VIEW IF EXISTS v;")["no_unrequested_destructive_sql"]
assert _ok34("add email; drop the legacy view v", "ALTER TABLE t ADD COLUMN email TEXT;\nDROP VIEW IF EXISTS v;")["no_unrequested_destructive_sql"]
assert _ok34("add column email TEXT", "-- we never DROP anything\nALTER TABLE t ADD COLUMN email TEXT;")["no_unrequested_destructive_sql"]  # comments ignored
assert not _ok34("add column email TEXT", "DO $$ BEGIN EXECUTE 'TRUNCATE t'; END $$;")["no_unrequested_destructive_sql"]  # inside DO body
_rb = "ALTER TABLE t ADD COLUMN email TEXT;\n-- === ROLLBACK ===\nALTER TABLE t DROP COLUMN IF EXISTS email;"
assert _ok34("add column email TEXT", _rb)["no_unrequested_destructive_sql"]  # rollback section exempt
assert _ok34("add column email TEXT", _rb)["rollback_sql_present"]
assert not _ok34("add column email TEXT", _rb.split("ALTER TABLE t DROP")[0] + "-- irreversible")["rollback_sql_present"]
from schemaflow.guardrails import destructive_policy, split_rollback

assert split_rollback("a;\n  -- === ROLLBACK (reverse order) ===\nb;") == ("a;\n", "\nb;")
assert split_rollback("a;") == ("a;", "")
_dp = destructive_policy("add email and backfill it", "UPDATE t SET email = 'x';\nUPDATE t SET b = 1 WHERE id = 2;\nINSERT INTO t VALUES (1) ON CONFLICT DO UPDATE SET b = 1;")
assert [(o["kind"], o["requested"]) for o in _dp["destructive_ops"]] == [("update_without_where", True)] and _dp["requires_approval"]
assert [o["kind"] for o in destructive_policy("x", "UPDATE sales.orders o SET a = 1;\nUPDATE ONLY t AS x SET a = 1;\nUPDATE t SET a = 1 FROM s WHERE s.id = t.id;")["destructive_ops"]] == ["update_without_where"] * 2  # aliases
assert destructive_policy("x", "ALTER TABLE t ALTER COLUMN id SET DATA TYPE uuid;")["destructive_ops"][0]["kind"] == "alter_column_type"
assert destructive_policy("x", "ALTER TABLE t ADD COLUMN a INT;") == {"destructive_ops": [], "requires_approval": False}
import tempfile
from pathlib import Path

import schemaflow.pipeline as _pl

assert _pl.org_sql_conventions() == []  # unset
with tempfile.TemporaryDirectory() as _d:
    _tp = Path(_d) / "conventions.md"
    _tp.write_text("Audit columns: created_at, updated_at", encoding="utf-8")
    _pl.SQL_TEMPLATE_PATH = str(_tp)
    assert _pl.org_sql_conventions() == ["ORG_SQL_CONVENTIONS:\nAudit columns: created_at, updated_at"]
    _pl.SQL_TEMPLATE_PATH = str(Path(_d) / "missing.md")
    try:
        _pl.org_sql_conventions()
        raise AssertionError("missing template must raise")
    except FileNotFoundError:
        pass
    _pl.SQL_TEMPLATE_PATH = None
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
_ran = {"stages_3_4": [{"name": n, "ok": True, "detail": "d"} for n in ("sql_parses_as_postgres", "sql_executes_on_postgres", "no_unrequested_destructive_sql", "rollback_sql_present")]}
_fb = {**_pb, "impact_json": {"risks": ["r"]}, "sql": "ALTER TABLE sales.orders ADD email VARCHAR(255)", "validation": {"valid": True, "issues": [], "checks": _ran}}
assert not _okpf({**_fb, "validation": {"valid": True, "issues": []}})["rollback_sql_present"]  # missing check = fail, not silent pass
assert _okpf({**_pb, "change_json": {**_pb["change_json"], "scope": "all_tables"}}, eval_mode="parse_only", expected_scope="all_tables")["scope_matches_expected"]
assert not _okpf(_pb, eval_mode="parse_only", expected_scope="all_tables")["scope_matches_expected"]
assert preflight_eval_case(EXTRA_REGRESSION_CASES[-1])["errors"] == []  # all_tables needs no schema.table
assert all(_okpf(_fb, sql_terms_json='["alter table", "add"]').values())
assert not _okpf(_fb, sql_terms_json='["drop"]')["sql_terms_present"]
assert not _okpf({**_fb, "validation": {"valid": False, "issues": ["x"]}})["validation_passed"]
assert not _okpf({**_fb, "impact_json": {"risks": []}})["impact_risks_present"]

# Golden fixtures: recorded LLM outputs replayed through the deterministic tail (guardrails, policy, lint, deliverables).
import sys
import contextlib
import types

from schemaflow.deliverables import REVIEW_SECTIONS, deployment_plan, render_alembic_migration, render_review_checklist
from schemaflow.pipeline import assemble_bundle

_orig_alembic = sys.modules.get("alembic")
_alembic = types.ModuleType("alembic")
_executed = []
@contextlib.contextmanager
def _autocommit_block():
    _executed.append("BEGIN_AUTOCOMMIT")
    yield
    _executed.append("END_AUTOCOMMIT")


_alembic.op = types.SimpleNamespace(execute=_executed.append, get_context=lambda: types.SimpleNamespace(autocommit_block=_autocommit_block))
sys.modules["alembic"] = _alembic  # stub: lets the rendered migration run without the alembic package
_fixtures = sorted(Path("fixtures/golden").glob("*.json"))
assert len(_fixtures) >= 3
for _fx_path in _fixtures:
    _fx = json.loads(_fx_path.read_text(encoding="utf-8"))
    _r = _fx["recorded"]
    _b = assemble_bundle(_fx["change_text"], _r["change_json"], _r["impact_json"], _r["plan"], _r["sql"], _r["catalog"])
    _got = {c["name"]: c["ok"] for g in _b["validation"]["checks"].values() for c in g}
    assert _got == _fx["expected_checks"], (_fx_path.name, {k: v for k, v in _got.items() if _fx["expected_checks"].get(k) != v})
    assert sorted({o["kind"] for o in _b["policy"]["destructive_ops"]}) == _fx["expected_destructive_kinds"], _fx_path.name
    _ns = {}
    exec(compile(render_alembic_migration(_b, "abc123def456", "2026-12-02T00:00:00+00:00"), _fx_path.name, "exec"), _ns)
    _executed.clear()
    _ns["upgrade"]()
    assert _executed == [_b["sql_formatted"]], _fx_path.name  # repr() round-trips the SQL exactly
    if _got["rollback_sql_present"]:
        _ns["downgrade"]()
        assert _executed[-1] == _b["rollback_sql"]
    else:
        try:
            _ns["downgrade"]()
            raise AssertionError("irreversible migration must refuse downgrade")
        except NotImplementedError:
            pass
    _review = render_review_checklist(_b, "run.json", "group-1", "pf.json", "mig.py")
    assert all(f"\n## {s}\n" in _review for s in REVIEW_SECTIONS), _fx_path.name
    assert ("UNREQUESTED" in _review) == (not _got["no_unrequested_destructive_sql"])

from schemaflow.statements import concurrent_segments, without_concurrently


def _flags(sql):
    segs = concurrent_segments(sql)
    assert "".join(c for c, _ in segs) == sql
    return [c for _, c in segs]


_cfwd = "ALTER TABLE s.t ADD COLUMN email TEXT;\nCREATE UNIQUE INDEX CONCURRENTLY ix_e ON s.t (email);\n-- note\nCOMMENT ON COLUMN s.t.email IS 'x';\n"
_crb = "DROP INDEX CONCURRENTLY IF EXISTS s.ix_e;\nALTER TABLE s.t DROP COLUMN email;\n"
assert _flags(_cfwd) == [False, True, False]
assert concurrent_segments("SELECT 1;") == [("SELECT 1;", False)] and without_concurrently("SELECT 1;") == "SELECT 1;"
assert "CONCURRENTLY" not in without_concurrently(_cfwd + _crb) and "CREATE UNIQUE INDEX ix_e" in without_concurrently(_cfwd)
assert _flags("ALTER TABLE a ADD COLUMN b int; CREATE INDEX CONCURRENTLY i ON a (b);") == [False, True]  # same line
assert _flags("REINDEX INDEX CONCURRENTLY ix_e;\r\nALTER TABLE p DETACH PARTITION p1 CONCURRENTLY;\r\n") == [True, True, False]  # CRLF tail kept
assert without_concurrently("REINDEX INDEX CONCURRENTLY ix_e;") == "REINDEX INDEX ix_e;"  # sqlglot keeps REINDEX as raw command text
assert _flags("CREATE INDEX CONCURRENTLY i ON a (b) WHERE c = ';';") == [True]  # ';' in a string is not a boundary
_not_conc = (
    "REFRESH MATERIALIZED VIEW CONCURRENTLY mv;\n/* CREATE INDEX CONCURRENTLY x ON y (z); */\n"
    "COMMENT ON TABLE a IS 'CONCURRENTLY';\nDO $$ BEGIN EXECUTE 'CREATE INDEX CONCURRENTLY q ON r (s)'; END $$;\n"
)
assert _flags(_not_conc) == [False] and without_concurrently(_not_conc) == _not_conc
_cb = {"change_json": {"title": "t"}, "sql_formatted": _cfwd, "rollback_sql": _crb, "plan": {}, "policy": {}}
_ns = {}
exec(compile(render_alembic_migration(_cb, "abc", "now"), "concurrent_mig", "exec"), _ns)
_executed.clear()
_ns["upgrade"]()
assert _executed == ["ALTER TABLE s.t ADD COLUMN email TEXT;", "BEGIN_AUTOCOMMIT", "\nCREATE UNIQUE INDEX CONCURRENTLY ix_e ON s.t (email);", "END_AUTOCOMMIT", "\n-- note\nCOMMENT ON COLUMN s.t.email IS 'x';\n"], _executed
_executed.clear()
_ns["downgrade"]()
assert _executed == ["BEGIN_AUTOCOMMIT", "DROP INDEX CONCURRENTLY IF EXISTS s.ix_e;", "END_AUTOCOMMIT", "\nALTER TABLE s.t DROP COLUMN email;\n"], _executed
assert all(any("alembic stamp" in g for g in s["gates"]) for s in deployment_plan(_cb, ["dev", "prod"]))
_ns = {}
exec(compile(render_alembic_migration({**_cb, "sql_formatted": "-- nothing to do\n"}, "abc", "now"), "empty_mig", "exec"), _ns)
_executed.clear()
_ns["upgrade"]()
assert _executed == []  # comment-only forward SQL renders `pass`, still compiles
if _orig_alembic is None:
    sys.modules.pop("alembic", None)
else:
    sys.modules["alembic"] = _orig_alembic

from schemaflow.guardrails import dry_run_checks

assert all(c["ok"] and "(skipped)" in c["detail"] for c in dry_run_checks(None, "ALTER TABLE x"))
_test_dsn = os.getenv("SCHEMAFLOW_TEST_PG_DSN")  # opt-in: a throwaway Postgres, e.g. docker postgres:17
if _test_dsn:
    import psycopg

    def _okdr(sql):
        return {c["name"]: c["ok"] for c in dry_run_checks(_test_dsn, sql)}

    with psycopg.connect(_test_dsn, autocommit=True) as _c:
        _c.execute("DROP TABLE IF EXISTS public.sf_dryrun_t; CREATE TABLE public.sf_dryrun_t (id int)")
    _fwd = "ALTER TABLE public.sf_dryrun_t ADD COLUMN email TEXT;\nCREATE TABLE public.sf_dryrun_new (id int);\n"
    assert _okdr(_fwd + "-- === ROLLBACK ===\nDROP TABLE public.sf_dryrun_new;\nALTER TABLE public.sf_dryrun_t DROP COLUMN email;") == {"sql_executes_on_postgres": True, "rollback_executes_on_postgres": True}
    assert _okdr(_fwd + "-- === ROLLBACK ===\nALTER TABLE public.sf_dryrun_t DROP COLUMN nope;") == {"sql_executes_on_postgres": True, "rollback_executes_on_postgres": False}
    assert _okdr("INSERT INTO public.sf_dryrun_t SELECT id FROM public.sf_dryrun_t WHERE email IS NULL;\nALTER TABLE public.sf_dryrun_t ADD COLUMN email TEXT;") == {"sql_executes_on_postgres": False, "rollback_executes_on_postgres": True}  # column used before ALTER
    assert _okdr("CREATE INDEX CONCURRENTLY ix_sf ON public.sf_dryrun_t (id);")["sql_executes_on_postgres"]  # validated as a plain build inside the rolled-back txn
    assert not _okdr("CREATE INDEX CONCURRENTLY ix_sf ON public.sf_dryrun_t (nope);")["sql_executes_on_postgres"]
    with psycopg.connect(_test_dsn, autocommit=True) as _c:  # nothing committed
        assert [r[0] for r in _c.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'sf_dryrun_t'")] == ["id"]
        assert _c.execute("SELECT to_regclass('public.sf_dryrun_new'), to_regclass('public.ix_sf')").fetchone() == (None, None)
        _c.execute("DROP TABLE public.sf_dryrun_t")

_dp = deployment_plan({"plan": {}, "policy": {"destructive_ops": [{"kind": "alter_column_type"}]}, "rollback_sql": "-- none"}, ["dev", "prod"])
assert _dp[0]["gates"] == ["no rollback SQL: take a backup/snapshot before applying"]
assert [g.split(":")[0] for g in _dp[1]["gates"]] == ["dev deployed and postchecks green", "approval required", "maintenance window", "no rollback SQL"]
assert _dp[1]["rollback"] == "restore from backup/snapshot"

# P8: split_statements, .sqlfluff config, and bounded SQL self-repair
from schemaflow.statements import split_statements
from schemaflow.guardrails import lint_sql
from schemaflow.pipeline import generate_sql_with_repair

assert destructive_policy("x", "UPDATE t SET note = 'a;b' WHERE id = 1;") == {"destructive_ops": [], "requires_approval": False}
assert destructive_policy("x", "DO $$ BEGIN EXECUTE 'TRUNCATE t'; END $$;")["destructive_ops"][0]["kind"] == "truncate"
assert split_statements("SELECT 'unclosed; SELECT 2;") == ["SELECT 'unclosed", " SELECT 2", ""]
assert destructive_policy("x", "UPDATE t SET note = 'unclosed")["destructive_ops"][0]["kind"] == "update_without_where"

_indented_long_sql = "  ALTER TABLE sales.orders\n    ADD COLUMN very_long_descriptive_column_name VARCHAR(255) DEFAULT 'some_very_long_default_string_that_stays_under_120_chars';\n"
_lint_codes = {code for code, _, _ in lint_sql(_indented_long_sql)}
assert not (_lint_codes & {"LT02", "LT05"}), _lint_codes
assert any(code == "PRS" for code, _, _ in lint_sql("ALTER TABLE (( garbage"))

_repair_change_text = "Add column email TEXT to sales.orders."
_repair_change_json = {"target_schema": "sales", "target_table": "orders", "operations": [{"op": "add_column", "details": {"column": "email"}}]}
_repair_plan = {k: ["x"] for k in ("plan_steps", "prechecks", "postchecks", "rollback")}
_good_sql = "ALTER TABLE sales.orders ADD COLUMN email TEXT;\n-- === ROLLBACK ===\nALTER TABLE sales.orders DROP COLUMN IF EXISTS email;"
_bad_sql = "ALTER TABLE sales.orders ADD COLUMN email TEXT;"

_calls = []
def _clean_agent(prompt, attempt):
    _calls.append((attempt, prompt))
    return _good_sql

_sql_out, _hist = generate_sql_with_repair(_repair_change_text, _repair_change_json, _repair_plan, "BASE_PROMPT", sql_agent=_clean_agent, dry_run_dsn=None, max_retries=1)
assert _sql_out == _good_sql and _hist == [] and len(_calls) == 1

_calls.clear()
def _fix_on_retry_agent(prompt, attempt):
    _calls.append((attempt, prompt))
    return _bad_sql if attempt == 0 else _good_sql

_sql_out, _hist = generate_sql_with_repair(_repair_change_text, _repair_change_json, _repair_plan, "BASE_PROMPT", sql_agent=_fix_on_retry_agent, dry_run_dsn=None, max_retries=1)
assert _sql_out == _good_sql and len(_hist) == 1 and len(_calls) == 2
assert "PREVIOUS_SQL_DRAFT:\n" + _bad_sql in _calls[1][1]
assert "rollback_sql_present" in _calls[1][1]

_calls.clear()
def _always_bad_agent(prompt, attempt):
    _calls.append((attempt, prompt))
    return _bad_sql

_sql_out, _hist = generate_sql_with_repair(_repair_change_text, _repair_change_json, _repair_plan, "BASE_PROMPT", sql_agent=_always_bad_agent, dry_run_dsn=None, max_retries=1)
assert _sql_out == _bad_sql and len(_hist) == 1 and len(_calls) == 2

_calls.clear()
_sql_out, _hist = generate_sql_with_repair(_repair_change_text, _repair_change_json, _repair_plan, "BASE_PROMPT", sql_agent=_always_bad_agent, dry_run_dsn=None, max_retries=0)
assert _sql_out == _bad_sql and _hist == [] and len(_calls) == 1

_repaired_review = render_review_checklist({**_cb, "sql_repair": {"attempts": 1, "retried": True, "history": _hist}}, "run.json", "group-1", "pf.json", "mig.py")
assert "SQL self-repair ran 1 retry attempt(s)" in _repaired_review

# Phase 2: Alembic head auto-resolution
from schemaflow.alembic_heads import resolve_alembic_head

assert resolve_alembic_head() is None
for _args, _exc in [
    (("a.ini", "dirs"), ValueError),
    (("missing_alembic.ini", None), FileNotFoundError),
    ((None, "missing_script_dir"), FileNotFoundError),
]:
    try:
        resolve_alembic_head(*_args)
        raise AssertionError(f"resolve_alembic_head{_args} should raise {_exc.__name__}")
    except _exc:
        pass

with tempfile.TemporaryDirectory() as _d:
    _root = Path(_d)
    _mig_dir = _root / "migrations"
    _ver_dir = _mig_dir / "versions"
    _ver_dir.mkdir(parents=True)
    assert resolve_alembic_head(script_location=str(_mig_dir)) is None

    (_ver_dir / "rev1.py").write_text(
        'revision = "rev1"\ndown_revision = None\ndef upgrade(): pass\ndef downgrade(): pass\n',
        encoding="utf-8",
    )
    (_ver_dir / "rev2.py").write_text(
        'revision = "rev2"\ndown_revision = "rev1"\ndef upgrade(): pass\ndef downgrade(): pass\n',
        encoding="utf-8",
    )
    assert resolve_alembic_head(script_location=str(_mig_dir)) == "rev2"

    _ini = _root / "alembic.ini"
    _ini.write_text("[alembic]\nscript_location = migrations\n", encoding="utf-8")
    assert resolve_alembic_head(config_path=str(_ini)) == "rev2"

    (_ver_dir / "rev2b.py").write_text(
        'revision = "rev2b"\ndown_revision = "rev1"\ndef upgrade(): pass\ndef downgrade(): pass\n',
        encoding="utf-8",
    )
    try:
        resolve_alembic_head(script_location=str(_mig_dir))
        raise AssertionError("multiple heads must raise RuntimeError")
    except RuntimeError as _exc:
        assert "Multiple Alembic heads" in str(_exc)

_mig_with_head = render_alembic_migration(_cb, "newrev123", "2026-12-03T00:00:00+00:00", down_revision="rev2")
assert "Revises: rev2" in _mig_with_head and "down_revision = 'rev2'" in _mig_with_head and "ponytail:" not in _mig_with_head

# Phase 2: OpenLineage lineage graph + guardrails
from schemaflow.guardrails import lineage_checks
from schemaflow.lineage import load_openlineage_json, resolve_lineage

with tempfile.TemporaryDirectory() as _d:
    _ol_events = Path(_d) / "events.json"
    _ol_events.write_text(
        json.dumps([
            {
                "eventType": "COMPLETE",
                "job": {"namespace": "etl", "name": "ingest_orders"},
                "inputs": [{"namespace": "pg", "name": "raw.orders"}],
                "outputs": [{"namespace": "pg", "name": "sales.orders"}],
            },
            {
                "eventType": "COMPLETE",
                "job": {"namespace": "etl", "name": "build_mart"},
                "inputs": [{"namespace": "pg", "name": "sales.orders"}],
                "outputs": [{"namespace": "pg", "name": "mart.v_orders"}],
            },
        ]),
        encoding="utf-8",
    )
    _lin = load_openlineage_json(str(_ol_events), "sales.orders", depth=2)
    assert _lin["source"] == "openlineage_json"
    assert any(n["name"] == "raw.orders" and n["type"] == "dataset" for n in _lin["upstream"])
    assert any(n["name"] == "mart.v_orders" and n["type"] == "dataset" for n in _lin["downstream"])
    assert {"source": "sales.orders", "target": "ingest_orders"} not in _lin["edges"]
    assert {"source": "sales.orders", "target": "build_mart"} in _lin["edges"]

    _mq_file = Path(_d) / "marquez.json"
    _mq_file.write_text(
        json.dumps({
            "graph": [
                {
                    "id": "dataset:default:sales.orders",
                    "type": "DATASET",
                    "data": {"name": "sales.orders", "namespace": "default"},
                    "outEdges": [{"origin": "dataset:default:sales.orders", "destination": "job:default:build_mart"}],
                },
                {
                    "id": "job:default:build_mart",
                    "type": "JOB",
                    "data": {"name": "build_mart", "namespace": "default"},
                    "outEdges": [{"origin": "job:default:build_mart", "destination": "dataset:default:mart.v_orders"}],
                },
                {
                    "id": "dataset:default:mart.v_orders",
                    "type": "DATASET",
                    "data": {"name": "mart.v_orders", "namespace": "default"},
                    "inEdges": [{"origin": "job:default:build_mart", "destination": "dataset:default:mart.v_orders"}],
                },
            ]
        }),
        encoding="utf-8",
    )
    _mq_lin = load_openlineage_json(str(_mq_file), "sales.orders", depth=2)
    assert any(n["name"] == "mart.v_orders" for n in _mq_lin["downstream"])

    _fb_lin = resolve_lineage("sales.orders", openlineage_url="http://127.0.0.1:1", json_path=str(_ol_events), depth=2)
    assert _fb_lin["source"] == "openlineage_json"

    try:
        resolve_lineage("sales.orders", openlineage_url="http://127.0.0.1:1")
        raise AssertionError("unreachable Marquez without fallback must raise RuntimeError")
    except RuntimeError:
        pass

assert lineage_checks({}, None)[0]["ok"] and "(skipped)" in lineage_checks({}, None)[0]["detail"]
assert lineage_checks({"impacted_objects": [{"type": "view", "name": "mart.v_orders", "reason": "x"}]}, _lin)[0]["ok"]
assert not lineage_checks({"impacted_objects": [{"type": "table", "name": "sales.orders", "reason": "x"}]}, _lin)[0]["ok"]
_lin_review = render_review_checklist({**_cb, "lineage": _lin}, "run.json", "group-1", "pf.json", "mig.py")
assert "lineage_downstream_covered" in _lin_review and "mart.v_orders" in _lin_review

# Phase 2: Local approval gate + approve.py CLI
import subprocess
from schemaflow.approval import bundle_digest, default_approval_path, grant_approval, verify_approval

_safe_bundle = {
    "change_json": {"title": "safe"},
    "sql": "ALTER TABLE sales.orders ADD COLUMN note TEXT;",
    "rollback_sql": "ALTER TABLE sales.orders DROP COLUMN note;",
    "policy": {"destructive_ops": [], "requires_approval": False},
    "validation": {"valid": True, "issues": []},
}
assert verify_approval(_safe_bundle)["ok"] and "(skipped)" in verify_approval(_safe_bundle)["detail"]

_destr_bundle = {
    "change_json": {"title": "drop old view"},
    "sql": "DROP VIEW IF EXISTS mart.v_old;\n-- === ROLLBACK ===\n-- none",
    "rollback_sql": "-- none",
    "policy": {"destructive_ops": [{"kind": "drop", "statement": "DROP VIEW IF EXISTS mart.v_old", "requested": True}], "requires_approval": True},
    "validation": {"valid": True, "issues": []},
}
assert not verify_approval(_destr_bundle)["ok"]

with tempfile.TemporaryDirectory() as _d:
    _art = Path(_d) / "run.json"
    _art.write_text(json.dumps({**_destr_bundle, "validation": {"valid": False, "issues": ["bad"]}}), encoding="utf-8")
    try:
        grant_approval(_art, "alice", "CHG-101")
        raise AssertionError("invalid bundle must refuse approval without force=True")
    except ValueError:
        pass

    _art.write_text(json.dumps(_destr_bundle), encoding="utf-8")
    _ap_path, _rec = grant_approval(_art, "alice", "CHG-101", secret="topsecret")
    assert _ap_path == default_approval_path(_art) and _rec["signature"]
    assert verify_approval(_destr_bundle, _ap_path, secret="topsecret")["ok"]
    assert not verify_approval(_destr_bundle, _ap_path, secret="wrong")["ok"]
    assert not verify_approval({**_destr_bundle, "sql": "TRUNCATE sales.orders;"}, _ap_path, secret="topsecret")["ok"]

    _cli_env = {**os.environ, "SCHEMAFLOW_APPROVAL_SECRET": "cli-secret"}
    _v_fail = subprocess.run([sys.executable, "approve.py", "verify", str(_art)], env=_cli_env, capture_output=True, text=True)
    assert _v_fail.returncode == 1
    _g_ok = subprocess.run([sys.executable, "approve.py", "grant", str(_art), "--approver", "bob", "--reason", "CHG-202"], env=_cli_env, capture_output=True, text=True)
    assert _g_ok.returncode == 0, _g_ok.stderr
    _v_ok = subprocess.run([sys.executable, "approve.py", "verify", str(_art)], env=_cli_env, capture_output=True, text=True)
    assert _v_ok.returncode == 0, _v_ok.stdout
    _s_ok = subprocess.run([sys.executable, "approve.py", "status", str(_art)], env=_cli_env, capture_output=True, text=True)
    assert _s_ok.returncode == 0 and "Requires approval: True" in _s_ok.stdout

_destr_review = render_review_checklist({**_cb, **_destr_bundle}, "run.json", "group-1", "pf.json", "mig.py")
assert "approve.py grant run.json" in _destr_review and "approve.py verify run.json" in _destr_review
assert any("approve.py verify" in g for g in deployment_plan(_destr_bundle, ["dev", "prod"])[1]["gates"])
print("ok")
