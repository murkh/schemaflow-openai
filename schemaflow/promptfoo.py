import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from .guardrails import _DTYPE_RE, _TARGET_RE, _required_statements, _run_guardrails, promptfoo_assert_checks

PROMPTFOO_DIR = Path("artifacts/promptfoo")
PROMPTFOO_CONFIG_DIR = PROMPTFOO_DIR / ".promptfoo"
PROMPTFOO_LOG_DIR = PROMPTFOO_CONFIG_DIR / "logs"
PROMPTFOO_CACHE_DIR = PROMPTFOO_CONFIG_DIR / "cache"
PROMPTFOO_RESULTS_DIR = PROMPTFOO_DIR / "results"
NPM_CACHE_DIR = PROMPTFOO_DIR / ".npm-cache"
PROMPTFOO_LATEST_JSON = PROMPTFOO_RESULTS_DIR / "schemaflow_cookbook_eval_latest.json"
PROMPTFOO_LATEST_HTML = PROMPTFOO_RESULTS_DIR / "schemaflow_cookbook_eval_latest.html"
PROMPTFOO_TESTS_FAILED_EXIT = 100  # promptfoo's exit code when the eval ran but some assertions failed

REQUIRED_NODE = "^20.20.0 or >=22.22.0"
RUN_EXTRA_REGRESSION_CASES = os.getenv(
    "SCHEMAFLOW_RUN_EXTRA_REGRESSION_CASES", "false"
).lower() in {"1", "true", "yes", "on"}


def setup_promptfoo_runtime():
    # Keep Promptfoo/npm state under artifacts/promptfoo/ instead of global ~/.promptfoo.
    # Trace group + sensitive-data env vars are already exported by schemaflow.config.
    for path in (PROMPTFOO_CONFIG_DIR, PROMPTFOO_LOG_DIR, PROMPTFOO_CACHE_DIR, PROMPTFOO_RESULTS_DIR, NPM_CACHE_DIR):
        path.mkdir(parents=True, exist_ok=True)
    os.environ["PROMPTFOO_CONFIG_DIR"] = str(PROMPTFOO_CONFIG_DIR.resolve())
    os.environ["PROMPTFOO_LOG_DIR"] = str(PROMPTFOO_LOG_DIR.resolve())
    os.environ["PROMPTFOO_CACHE_PATH"] = str(PROMPTFOO_CACHE_DIR.resolve())
    os.environ["npm_config_cache"] = str(NPM_CACHE_DIR.resolve())
    os.environ["npm_config_update_notifier"] = "false"
    os.environ["npm_config_loglevel"] = "error"
    print("Promptfoo runtime dir:", PROMPTFOO_DIR.resolve())
    print("Promptfoo config dir:", PROMPTFOO_CONFIG_DIR.resolve())
    print("Promptfoo results dir:", PROMPTFOO_RESULTS_DIR.resolve())
    print("Local npm cache:", NPM_CACHE_DIR.resolve())
    print("Promptfoo trace group:", os.environ["SCHEMAFLOW_TRACE_GROUP_ID"])


def _node_is_supported(version_tuple):
    major, minor, _patch = version_tuple
    return (major == 20 and minor >= 20) or (major == 22 and minor >= 22) or major > 22


def ensure_promptfoo_node_runtime():
    node_path = shutil.which("node")
    npm_path = shutil.which("npm")
    raw = subprocess.check_output([node_path, "--version"], text=True).strip() if node_path else None
    match = re.match(r"v?(\d+)\.(\d+)\.(\d+)", raw or "")
    if match and npm_path and _node_is_supported(tuple(int(p) for p in match.groups())):
        print(f"Node OK: {node_path} ({raw})")
        print(f"npm: {npm_path}")
        return
    raise RuntimeError(
        "Promptfoo requires Node.js " + REQUIRED_NODE + " with npm on PATH.\n"
        f"Detected Node: {raw or 'not found'}; npm: {npm_path or 'not found'}.\n\n"
        "Fix the runtime, then rerun:\n"
        "- Windows nvm-windows: `nvm install 22 && nvm use 22`, then reopen the terminal.\n"
        "- macOS/Linux nvm: `nvm install 22 && nvm use 22` in the shell that runs eval.py.\n"
        "- macOS Homebrew: `brew install node`.\n"
        "- Codespaces/Colab: use a runtime image that ships supported Node/npm."
    )


def infer_eval_expectations(change_text):
    # Same regexes/rules as the Stage 3-4 guardrails, so eval expectations match what guardrails check.
    target = _TARGET_RE.search(change_text)
    column = _DTYPE_RE.search(change_text)
    expected_table = target.group(2).upper() if target else None
    added_column = column.group("col").upper() if column else None
    data_type = " ".join(column.group("type").upper().split()) if column else None
    validation_keywords = list(_required_statements(change_text))
    sql_terms = [t for t in (expected_table, added_column, data_type) if t] + validation_keywords
    return {
        "expected_schema": target.group(1).upper() if target else None,
        "expected_table": expected_table,
        "expected_added_column": added_column,
        "expected_data_type": data_type,
        "sql_terms": list(dict.fromkeys(sql_terms)),
        "validation_keywords": validation_keywords,
    }


def build_eval_case(description, change_text, **overrides):
    expectations = infer_eval_expectations(change_text)
    vars_ = {
        "change_text": change_text,
        "sql_terms_json": json.dumps(expectations["sql_terms"], ensure_ascii=False),
        "validation_keywords_json": json.dumps(expectations["validation_keywords"], ensure_ascii=False),
    }
    for key in ["expected_schema", "expected_table", "expected_added_column", "expected_data_type"]:
        if expectations[key]:
            vars_[key] = expectations[key]
    vars_.update({k: v for k, v in overrides.items() if v is not None})
    return {"description": description, "vars": vars_}


def preflight_eval_case(case):
    vars_ = case["vars"]
    errors, warnings = [], []
    if len(vars_.get("change_text", "").strip()) < 20:
        errors.append("change_text is missing or too short")
    if vars_.get("expected_scope") != "all_tables" and (not vars_.get("expected_schema") or not vars_.get("expected_table")):
        errors.append("could not infer target schema/table")
    if not vars_.get("expected_added_column"):
        warnings.append("could not infer added column")
    if not vars_.get("expected_data_type"):
        warnings.append("could not infer added column data type")
    if len(json.loads(vars_.get("sql_terms_json", "[]"))) <= 1:
        warnings.append("few SQL terms inferred")
    if vars_.get("pdf_path"):
        pdf_path = Path(vars_["pdf_path"]).expanduser()
        if not pdf_path.exists():
            errors.append(f"pdf_path does not exist: {pdf_path}")
        elif pdf_path.suffix.lower() != ".pdf":
            errors.append(f"pdf_path is not a PDF: {pdf_path}")
    return {"description": case["description"], "errors": errors, "warnings": warnings}


def as_promptfoo_test(case, eval_mode):
    label = "Parse-only" if eval_mode == "parse_only" else "Full flow"
    return {"description": f"{label}: {case['description']}", "vars": {**case["vars"], "eval_mode": eval_mode}}


EXTRA_REGRESSION_CASES = [
    build_eval_case(
        "Product style color propagation",
        """Add COLOR_CODE VARCHAR(10) to ODS.ODS_PLIM_STYLE as nullable.
Source it from FLEX.STYLE.COLOR_CODE when available and propagate the field through staging and mart outputs used by product reporting.""",
    ),
    build_eval_case(
        "Optional customer note field",
        """Add CUSTOMER_SEGMENT_NOTE VARCHAR(255) to ODS.ODS_CUSTOMER_PROFILE as nullable.
No historical backfill is required. The field is optional metadata for analyst annotations and should not block existing loads.""",
    ),
    build_eval_case(
        "Explicitly requested column drop",
        "Drop the deprecated column LEGACY_FLAG from SALES.ORDERS. It is no longer populated and no downstream mart reads it.",
    ),
    build_eval_case(
        "Index creation",
        "Add column ORDER_CHANNEL VARCHAR(20) to SALES.ORDERS as nullable and create an index on ORDER_CHANNEL for channel reporting queries.",
    ),
    build_eval_case(
        "Backfill from another table",
        "Add column LOYALTY_TIER VARCHAR(16) to CRM.CUSTOMERS as nullable. Backfill it from CRM.LOYALTY_MEMBERSHIP.TIER for existing customers.",
    ),
    build_eval_case(
        "NOT NULL with default",
        "Add column IS_ACTIVE BOOLEAN to CRM.CUSTOMERS as NOT NULL with default true, so existing rows remain valid.",
    ),
    build_eval_case(
        "All-tables audit columns",
        "Add audit columns CREATED_AT TIMESTAMP and UPDATED_AT TIMESTAMP to all tables in the warehouse so every load records row timestamps.",
        expected_scope="all_tables",
    ),
]


def write_promptfoo_config(change_text, pdf_path=None):
    # Deterministic input preflight first, so malformed inputs fail here instead of as confusing Promptfoo failures.
    current = build_eval_case(
        "Current notebook change request",
        change_text,
        pdf_path=str(Path(pdf_path).expanduser().resolve()) if pdf_path else None,
    )
    cases = [current, *(EXTRA_REGRESSION_CASES if RUN_EXTRA_REGRESSION_CASES else [])]
    results = [preflight_eval_case(case) for case in cases]
    print("Input preflight:")
    for result in results:
        print(f"- {'FAIL' if result['errors'] else 'PASS'}: {result['description']}")
        for warning in result["warnings"]:
            print(f"  warning: {warning}")
        for error in result["errors"]:
            print(f"  error: {error}")
    errors = [f"{r['description']}: {e}" for r in results for e in r["errors"]]
    if errors:
        raise ValueError("Input preflight failed:\n" + "\n".join(errors))

    tests = [as_promptfoo_test(case, mode) for mode in ("parse_only", "full_flow") for case in cases]
    config = {
        "description": "SchemaFlow cookbook evals",
        "prompts": ["{{change_text}}"],
        "providers": [{
            # Provider is tracked repo-root eval.py (artifacts/ is gitignored); its dir lands on sys.path so `import schemaflow` works.
            "id": "file://../../eval.py",
            "config": {"pythonExecutable": sys.executable},
        }],
        "defaultTest": {"assert": [{"type": "python", "value": "file://../../eval.py"}]},
        "tests": tests,
    }
    config_path = PROMPTFOO_DIR / "promptfooconfig.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    # JSON is valid YAML; no YAML dependency needed.
    config_path.write_text(
        "# yaml-language-server: $schema=https://promptfoo.dev/config-schema.json\n"
        + json.dumps(config, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    print("Promptfoo config:", config_path.resolve())
    print("Promptfoo Python executable:", sys.executable)
    print("Promptfoo eval cases:", len(tests))
    for test in tests:
        target = ".".join(p for p in [test["vars"].get("expected_schema"), test["vars"].get("expected_table")] if p)
        print("-", test["description"], "->", target or "target not inferred")
    return config_path


def run_promptfoo_eval():
    # Non-interactive eval from artifacts/promptfoo/; env comes from setup_promptfoo_runtime().
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    result_json = PROMPTFOO_RESULTS_DIR / f"schemaflow_cookbook_eval_{run_id}.json"
    result_html = PROMPTFOO_RESULTS_DIR / f"schemaflow_cookbook_eval_{run_id}.html"
    proc = subprocess.run(
        [
            shutil.which("npx"), "--yes", "promptfoo@latest", "eval",
            "-c", "promptfooconfig.yaml",
            "--max-concurrency", "1",
            "--no-progress-bar",
            "--description", f"SchemaFlow cookbook eval {run_id}",
            "-o", result_json.relative_to(PROMPTFOO_DIR).as_posix(), result_html.relative_to(PROMPTFOO_DIR).as_posix(),
        ],
        cwd=PROMPTFOO_DIR,
    )
    # Promptfoo exits 100 when the run completed but some test cases failed; results are still written.
    if proc.returncode not in (0, PROMPTFOO_TESTS_FAILED_EXIT):
        raise subprocess.CalledProcessError(proc.returncode, proc.args)
    shutil.copyfile(result_json, PROMPTFOO_LATEST_JSON)
    shutil.copyfile(result_html, PROMPTFOO_LATEST_HTML)
    print(f"\nSaved Promptfoo results:\n  {result_json}\n  {result_html}")
    print(f"Latest aliases:\n  {PROMPTFOO_LATEST_JSON}\n  {PROMPTFOO_LATEST_HTML}")
    print(f"Trace group:\n  {os.environ['SCHEMAFLOW_TRACE_GROUP_ID']}")
    return proc.returncode


def review_latest_promptfoo_results():
    for path in (PROMPTFOO_LATEST_JSON, PROMPTFOO_LATEST_HTML):
        if path.exists():
            print(f"{path.name}: {path.resolve()} ({path.stat().st_size:,} bytes)")
        else:
            print(f"Missing expected Promptfoo result: {path.resolve()}")
    if PROMPTFOO_LATEST_JSON.exists():
        data = json.loads(PROMPTFOO_LATEST_JSON.read_text(encoding="utf-8"))
        eval_id = data.get("evalId")
        results = data.get("results", {})
        stats = results.get("stats", {}) if isinstance(results, dict) else {}
        if eval_id:
            print("Eval ID:", eval_id)
        if stats:
            print("Stats:", stats)


def get_assert(output, context):
    # Promptfoo Python assertion entrypoint, re-exported by repo-root eval.py (config: file://../../eval.py).
    vars_ = (context or {}).get("vars", {})
    try:
        bundle = json.loads(output)
    except (TypeError, ValueError) as exc:
        reason = f"Provider output was not JSON: {exc}"
        _run_guardrails("Promptfoo Assertion", "promptfoo_assertion", [{"name": "provider_output_json", "ok": False, "detail": reason}])
        return {"pass": False, "score": 0, "reason": reason}
    _, checks = _run_guardrails("Promptfoo Assertion", "promptfoo_assertion", promptfoo_assert_checks(bundle, vars_))
    failures = [c["detail"] for c in checks if not c["ok"]]
    score = (len(checks) - len(failures)) / len(checks)
    return {"pass": not failures, "score": score, "reason": "; ".join(failures) or "All checks passed"}
