# schemaflow-openai

SchemaFlow turns a plain-English database change request into a reviewed, multi-layer SQL migration. It runs a chain of agents built on the [OpenAI Agents SDK](https://github.com/openai/openai-agents-python). Each stage's output passes through deterministic guardrails, and every run can be scored with a [Promptfoo](https://www.promptfoo.dev/) eval harness.

## What it does

Input is a free-text change request, for example:

```text
Add COLOR_CODE VARCHAR(10) to ODS.ODS_PLIM_STYLE as nullable.
Source it from FLEX.STYLE.COLOR_CODE when available and propagate the field
through staging and mart outputs used by product reporting.
```

The pipeline ([schemaflow/pipeline.py](schemaflow/pipeline.py)) runs four agent stages:

| Stage | Agent | Output |
|-------|-------|--------|
| 1. Parse | `SchemaFlow Parse Agent` | `change_json`: title, domain, target schema/table, scope (`table` or `all_tables`), operations, notes |
| 2. Impact analysis | `SchemaFlow Impact Agent` | `impact_json`: impacted objects, risks, assumptions. Uses File Search over an optional reference PDF (RAG) |
| 3. Execution plan | `SchemaFlow Plan Agent` | `plan`: steps, prechecks, postchecks, rollback |
| 4. SQL generation | `SchemaFlow SQL Agent` | PostgreSQL script with `LANDING (ODS)`, `STAGING (STG)`, `CORE (DIM/FACT/VIEW)`, `MARTS (SERVING)` and `ROLLBACK` sections (with bounded self-repair on guardrail/dry-run failure) |

Guardrails ([schemaflow/guardrails.py](schemaflow/guardrails.py)) then check the results:

- **Stages 1–2:** parse output is well formed, impacted objects are well formed, impact includes the target, and optional live-Postgres catalog checks (`catalog_target_exists`, `catalog_added_columns_absent`) pass.
- **Stages 3–4:** the plan and SQL are consistent with the request, parse as Postgres via `sqlfluff`, satisfy destructive-change policy, include rollback SQL, and optionally execute cleanly inside a rolled-back Postgres dry-run transaction.
- **Post-artifact:** the saved JSON exists on disk and round-trips with the same keys.
- **Pre-Promptfoo readiness:** all earlier guardrails passed and the bundle matches the change text.

Runs are traced to the OpenAI Traces dashboard and grouped under one trace group ID.

## Use cases

- Draft migration SQL for data warehouse changes (ODS → STG → CORE → MARTS) from ticket text.
- Get a first-pass impact and risk analysis grounded in an interface/design document (IFD) PDF.
- Regression-test prompt or model changes with Promptfoo before relying on the output.

> Generated SQL is a draft. Review it before running it against any database.

## Requirements

- Python **3.14+** (see [.python-version](.python-version))
- [uv](https://docs.astral.sh/uv/) (recommended; a `uv.lock` is committed)
- An OpenAI API key with access to the configured model
- For evals only: Node.js `^20.20.0` or `>=22.22.0` with `npx` on `PATH`

## Setup

```bash
git clone <repo-url>
cd schemaflow-openai
uv sync
```

Create a `.env` file in the repo root:

```dotenv
OPENAI_API_KEY=sk-...
# Optional settings below
OPENAI_MODEL=gpt-5.5
SCHEMAFLOW_PDF_PATH=docs/ifd.pdf
```

### Configuration

| Variable | Default | Purpose |
|----------|---------|---------|
| `OPENAI_API_KEY` | — (required) | OpenAI API key |
| `OPENAI_MODEL` | `gpt-5.5` | Model used by all agents |
| `OPENAI_ORG_ID` | API key default | Organization (shown in the run header) |
| `SCHEMAFLOW_PDF_PATH` | unset | Reference PDF to upload into a new vector store for RAG |
| `SCHEMAFLOW_VECTOR_STORE_ID` | unset | Reuse an existing vector store instead of uploading a PDF |
| `RAG_MAX_RESULTS` | `5` | Max File Search results per query |
| `SCHEMAFLOW_DELETE_VECTOR_STORE_AFTER_RUN` | `false` | Delete the vector store this run created (otherwise it expires after 1 day) |
| `OPENAI_AGENTS_TRACE_INCLUDE_SENSITIVE_DATA` | `false` | Include prompts and outputs in trace payloads |
| `SCHEMAFLOW_TRACE_GROUP_ID` | auto-generated | Group all traces of a run under one ID |
| `SCHEMAFLOW_RUN_EXTRA_REGRESSION_CASES` | `false` | Add the built-in regression cases to the Promptfoo eval |
| `SCHEMAFLOW_PG_DSN` | unset | Optional read-only Postgres DSN for live schema catalog lookup (`information_schema`, indexes, views) |
| `SCHEMAFLOW_DRYRUN_DSN` | unset | Optional non-prod Postgres DSN to dry-run forward + rollback SQL in a rolled-back transaction |
| `SCHEMAFLOW_SQL_TEMPLATE_PATH` | unset | Optional path to org SQL conventions appended to the Stage 4 prompt |
| `SCHEMAFLOW_ENVIRONMENTS` | `dev,staging,prod` | Comma-separated rollout environments for the generated deployment plan |
| `SCHEMAFLOW_SQL_MAX_RETRIES` | `1` | Max Stage 4 self-repair retries when deterministic guardrails or Postgres dry-run fail |
| `SCHEMAFLOW_TEST_PG_DSN` | unset | Optional throwaway Postgres DSN to enable DB dry-run checks in `test_schemaflow.py` |
| `SCHEMAFLOW_ALEMBIC_CONFIG` | unset | Optional path to `alembic.ini` to auto-resolve `down_revision` from Alembic heads |
| `SCHEMAFLOW_ALEMBIC_SCRIPT_LOCATION` | unset | Optional path to an Alembic scripts directory (alternative to `SCHEMAFLOW_ALEMBIC_CONFIG`) |
| `SCHEMAFLOW_OPENLINEAGE_URL` | unset | Optional Marquez base URL for OpenLineage upstream/downstream lookup (e.g. `http://localhost:5000`) |
| `SCHEMAFLOW_OPENLINEAGE_NAMESPACE` | `default` | OpenLineage dataset namespace used with `SCHEMAFLOW_OPENLINEAGE_URL` |
| `SCHEMAFLOW_LINEAGE_JSON_PATH` | unset | Optional local OpenLineage RunEvent/Marquez graph JSON file (primary source or fallback if URL fails) |
| `SCHEMAFLOW_OPENLINEAGE_DEPTH` | `2` | Max graph traversal hops for upstream/downstream OpenLineage lookup |
| `SCHEMAFLOW_APPROVAL_SECRET` | unset | Optional HMAC-SHA256 secret for signing and verifying local approval records (`approve.py`) |

Set only one of `SCHEMAFLOW_PDF_PATH` and `SCHEMAFLOW_VECTOR_STORE_ID`. Without either, the pipeline runs without RAG. A vector store you supply through `SCHEMAFLOW_VECTOR_STORE_ID` is never deleted.

## Running

### Pipeline

Pass the change request as a file or on stdin:

```bash
uv run python main.py change_request.txt
# or
echo "Add COLOR_CODE VARCHAR(10) to ODS.ODS_PLIM_STYLE as nullable." | uv run python main.py
```

The output prints each stage, the guardrail results (`PASS`/`FAIL` per check) and a summary. Each run writes:
- Full bundle JSON: `artifacts/runs/schemaflow_run_<UTC timestamp>.json`
- Human review checklist: `artifacts/runs/schemaflow_run_<UTC timestamp>_review.md`
- Alembic migration draft: `artifacts/migrations/<revision>_<slug>.py` (wrapping `CONCURRENTLY` statements in `op.get_context().autocommit_block()`, with `down_revision` auto-resolved if `SCHEMAFLOW_ALEMBIC_CONFIG` or `SCHEMAFLOW_ALEMBIC_SCRIPT_LOCATION` is set)

### Approvals

When destructive SQL is detected (`policy.requires_approval = true`), record and verify a local approval against the saved run bundle:

```bash
uv run python approve.py grant artifacts/runs/schemaflow_run_<ts>.json --approver alice --reason "CHG-123"
uv run python approve.py verify artifacts/runs/schemaflow_run_<ts>.json
uv run python approve.py status artifacts/runs/schemaflow_run_<ts>.json
```

Set `SCHEMAFLOW_APPROVAL_SECRET` to sign and verify approval records with HMAC-SHA256.

### Promptfoo eval

```bash
uv run python eval.py change_request.txt
```

This command:

1. Preflights the input and writes `artifacts/promptfoo/promptfooconfig.yaml` with `parse_only` and `full_flow` test cases.
2. Runs `npx promptfoo@latest eval` (concurrency 1). Promptfoo calls back into `eval.py`: `call_api` is the provider and `get_assert` the assertion.
3. Saves results to `artifacts/promptfoo/results/`, and updates `schemaflow_cookbook_eval_latest.json` and `.html` to point at the latest run.

Promptfoo and npm state is kept under `artifacts/promptfoo/`, not in your home directory. Full-flow evals that use a PDF create a temporary vector store and always delete it afterwards.

### Tests

```bash
uv run python test_schemaflow.py
```

These are plain `assert` checks covering JSON parsing, trace metadata, models, PDF input validation and guardrails. They make no API calls, so a dummy key is enough.

## Project structure

```text
main.py                 CLI: run the pipeline, save artifact + deliverables, run guardrails
eval.py                 CLI + Promptfoo provider/assertion entrypoints
approve.py              CLI: grant, verify, and inspect local approval records
test_schemaflow.py      Offline assert-based tests (plus optional DB dry-run checks)
.sqlfluff               Repo-root Postgres sqlfluff configuration
fixtures/golden/        Recorded run bundles + expected check results
schemaflow/
  config.py             Env loading, model, OpenAI client, trace group
  alembic_heads.py      Alembic head auto-resolution for migration down_revision
  approval.py           Local SHA-256 / HMAC-SHA256 approval gate for destructive changes
  catalog.py            Live Postgres catalog lookup and transactional dry-run
  deliverables.py       Alembic migration, deployment plan, and review checklist renderers
  lineage.py            OpenLineage lineage lookup (Marquez HTTP API + local JSON fallback)
  pipeline.py           Stage prompts, parse_change(), generate_sql_with_repair(), run_flow()
  models.py             Pydantic output schemas for each stage
  runner.py             Agent runners (JSON and text output)
  file_search.py        PDF → vector store upload, File Search result extraction
  guardrails.py         Stage, post-artifact, pre-Promptfoo and eval checks
  statements.py         Tokenizer-based SQL splitting, rollback split, CONCURRENTLY slicing
  promptfoo.py          Promptfoo config generation, runtime setup, result review
  serialization.py      JSON extraction from model output, pretty printing
  tracing.py            Trace metadata, custom spans, flush helper
artifacts/              Run outputs, migrations, and Promptfoo results (git-ignored)
```

## Notes

- `artifacts/` and `.env` are git-ignored. Never commit API keys.
- Vector stores created from a PDF expire 1 day after last use. Set `SCHEMAFLOW_DELETE_VECTOR_STORE_AFTER_RUN=true` to delete them immediately.
