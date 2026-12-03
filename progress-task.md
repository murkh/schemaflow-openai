# SchemaFlow Production Hardening — Progress

Resume file. A fresh session should be able to continue from here without prior chat history.

## Context
SchemaFlow turns a natural-language DB change request into: parsed change JSON → impact analysis (optional PDF RAG) → execution plan → layered Postgres SQL → guardrails → saved run artifact → Promptfoo eval.
Goal: Phase 1 of the "production-grade" wishlist + generated review checklist.

Decisions (made by user, do not re-litigate):
- Scope: **Phase 1 = local-only items**. External integrations deferred (see Phase 2).
- Schema catalog: **live Postgres** via `information_schema` (opt-in `SCHEMAFLOW_PG_DSN`, read-only).
- SQL dialect: **PostgreSQL only** (hardcoded `"postgres"`, no dialect config).
- Migrations: **Alembic** revision files (generated text; no alembic dependency).

Constraints: minimal diffs (ponytail), fail fast (no silent fallbacks), opt-in features follow the RAG pattern (unset env → feature skipped with printed note; set but broken → raise). Checks use the existing `{"name", "ok", "detail"}` shape; skipped checks are `ok=True` with `"(skipped)"` detail.

Full plan: `C:\Users\Admin\.claude\plans\plan-on-adding-all-proud-wreath.md` (may not exist on another machine — this file is authoritative).

## Resume protocol
1. Read this file.
2. `git log --oneline -10` and `git status`.
3. `uv run python test_schemaflow.py` → must print `ok` (tracing 401 warning is harmless). With Docker Postgres up, also run with `SCHEMAFLOW_TEST_PG_DSN=postgresql://postgres:pg@localhost:55432/postgres` to exercise the dry-run tests.
4. Continue with the first unchecked task below. After its "done when" passes: tick it, append a Log line.

## Key files
| File | Owns |
|---|---|
| `main.py` | CLI: runs pipeline, prints stages/checks, saves `artifacts/runs/*.json`, post-artifact + pre-promptfoo checks |
| `eval.py` | Promptfoo provider (`call_api`) + assertion (`get_assert`) entrypoint; CLI to run evals |
| `schemaflow/config.py` | env config, OpenAI client |
| `schemaflow/pipeline.py` | prompts (`PARSE/IMPACT/PLAN/SQL_SYSTEM`), `parse_change`, `run_flow` → bundle |
| `schemaflow/guardrails.py` | all deterministic checks (stages 1-2, 3-4, post-artifact, pre-promptfoo, promptfoo asserts); sqlglot parsing helpers `_column_facts` etc. |
| `schemaflow/promptfoo.py` | eval case inference, preflight, `EXTRA_REGRESSION_CASES`, config writer, runner |
| `schemaflow/runner.py` / `tracing.py` / `file_search.py` / `serialization.py` | agent runners, trace helpers, vector store, pretty-print |
| `test_schemaflow.py` | assert-based checks, no framework; prints `ok` |
| new: `schemaflow/catalog.py` | Postgres catalog lookup (P1) |
| new: `schemaflow/deliverables.py` | Alembic migration, deployment plan, review checklist renderers (P5) |
| new: `fixtures/golden/*.json` | recorded bundles + expected check results (P6) |

`artifacts/` is gitignored (run outputs, promptfoo, migrations).

## Phases

### P0 — Bootstrap
- [x] Fix `main.py` final summary crash (`validation` undefined → `bundle["validation"]`). Done when: line uses `bundle["validation"]`.
- [x] Add deps `psycopg[binary]`, `sqlfluff` (`uv add`). Done when: `uv run python test_schemaflow.py` → `ok`.
- [x] Create this file.

### P1 — Schema catalog lookup
- [x] `config.py`: `PG_DSN = os.getenv("SCHEMAFLOW_PG_DSN") or None`.
- [x] `schemaflow/catalog.py`: `fetch_table_catalog(dsn, schema, table)` → `{schema, table, columns:[{name,type,nullable,default}], indexes:[{name,definition}], dependent_views:[...]}` from `information_schema.columns`, `pg_indexes`, `information_schema.view_table_usage`. Read-only conn. Absent table → `exists: False` (CREATE TABLE requests are legit); `catalog_target_exists` fails unless a create op is present.
- [x] `pipeline.run_flow`: fetch after parse when DSN set and `scope == "table"` with schema+table; add `CATALOG_JSON` to impact/plan/SQL prompts; bundle key `catalog` (None when skipped).
- [x] Guardrails in `stages_1_2_checks`: `catalog_target_exists`, `catalog_added_columns_absent` (skipped when no catalog).
- Done when: unit asserts with a hand-built catalog dict pass; optional local Postgres smoke test.

### P2 — Postgres SQL validation + lint/format
- [x] `sql_parses_as_postgres` check: fails on sqlfluff `PRS` (unparsable for Postgres grammar). sqlglot dropped for this: it falls back to `Command` on valid DDL (CREATE EXTENSION, DO) and accepts MySQL `MODIFY`.
- [x] sqlfluff lint → bundle `sql_lint` (non-blocking list); sqlfluff fix → bundle `sql_formatted`. Raw `sql` untouched.
- Done when: asserts for valid SQL, garbage SQL, DO-block SQL.

### P3 — Destructive-change policy
- [x] Detect DROP TABLE/COLUMN/INDEX/VIEW, TRUNCATE, DELETE/UPDATE without WHERE, ALTER COLUMN TYPE, RENAME (AST + regex inside DO bodies).
- [x] Check `no_unrequested_destructive_sql` (fail if destructive op and change text lacks drop/remove/truncate/rename/delete intent).
- [x] Bundle `policy: {destructive_ops, requires_approval}`.
- Done when: asserts for unrequested DROP (fail), requested DROP (pass), WHERE-less UPDATE flagged.

### P4 — Rollback + org SQL templates
- [x] `SQL_SYSTEM`: 5th section `-- === ROLLBACK ===`; pipeline splits it → bundle `rollback_sql`; check `rollback_sql_present`.
- [x] `SCHEMAFLOW_SQL_TEMPLATE_PATH` (optional) appended to SQL prompt as `ORG_SQL_CONVENTIONS`; set-but-missing → raise.
- Done when: split helper asserted; template loading asserted.

### P5 — Deliverables (`schemaflow/deliverables.py`)
- [x] `render_alembic_migration(bundle, revision)` (`down_revision = None` + `ponytail:` comment; SQL via `repr()`; downgrade raises `NotImplementedError` when no rollback).
- [x] `deployment_plan(bundle, envs)`; `SCHEMAFLOW_ENVIRONMENTS` default `dev,staging,prod`; prod approval gate when `policy.requires_approval`, maintenance window for table rewrites.
- [x] `render_review_checklist(bundle, artifact_path, trace_group_id)` covering: target, operations, data type/nullability, backfill, index strategy, downstream assumptions, pre/postchecks, rollback feasibility, dialect compatibility, validation issues, trace, artifact, Promptfoo results.
- [x] `main.py`: write `artifacts/migrations/<rev>_<slug>.py` + `artifacts/runs/<ts>_review.md`, print paths.
- Done when: migration text `compile()`s; review contains every heading.

### P6 — Golden fixtures + richer evals
- [x] `fixtures/golden/*.json` `{change_text, bundle, expected_checks}`: all-tables UUID run (from `artifacts/runs/schemaflow_run_20261202T102325Z.json`), add-column happy path, unrequested DROP.
- [x] `test_schemaflow.py` loops fixtures.
- [x] `promptfoo.py`: more `EXTRA_REGRESSION_CASES` (explicit drop, index, backfill, NOT NULL w/ default, all_tables); `expected_scope=all_tables` accepted by preflight; asserts `sql_parses_as_postgres`, `no_unrequested_destructive_sql`, `rollback_sql_present`.
- Done when: `test_schemaflow.py` → `ok`.

### P7 — End-to-end verification
- [x] `uv run python main.py <change.txt>` (no DSN) → migration + review written, checks printed.
- [x] With local Postgres DSN → catalog checks behave.
- [x] `SCHEMAFLOW_RUN_EXTRA_REGRESSION_CASES=true uv run python eval.py <change.txt>` → Promptfoo runs.

### P7 follow-ups (found during E2E, awaiting user decision)
- [x] Real-DB dry-run check: generated SQL for "add phone + backfill + index" passed every static check but failed on Postgres (`column o.phone does not exist`: staging INSERT referenced the column before the ALTER). Done: `sql_executes_on_postgres` + `rollback_executes_on_postgres` via `SCHEMAFLOW_DRYRUN_DSN` (separate from the catalog DSN because it executes DDL; use non-prod).
- [x] `CREATE INDEX CONCURRENTLY` in generated SQL cannot run inside Alembic's transactional migration. Option: flag it (check or deployment-plan gate) and/or render `with op.get_context().autocommit_block():` for those statements.

### P8 — Phase 1 polish + SQL self-repair
- [x] `SQL_SYSTEM` sourcing & statement-ordering rules (`schemaflow/pipeline.py`): enforce `ALTER TABLE ... ADD COLUMN` before dependent statements and require an `UPDATE` backfill when sourcing a column from another table.
- [x] Consolidate SQL helpers (`split_rollback`, `strip_sql_comments`, `split_statements`) into `schemaflow/statements.py` with tokenizer-based splitting and `TokenError` fallback; update `guardrails.py`, `deliverables.py`, `pipeline.py`, `__init__.py`.
- [x] Add repo-root `.sqlfluff` config and pass `config_path` explicitly in `lint_sql` and `sqlfluff.fix` (`SQLFLUFF_CONFIG_PATH`).
- [x] Silence tracing retries in offline `test_schemaflow.py`.
- [x] Bounded Stage 4 SQL self-repair loop (`SCHEMAFLOW_SQL_MAX_RETRIES`, default `1`): `generate_sql_with_repair` in `schemaflow/pipeline.py`, `sql_repair` metadata in bundle + review checklist, stubbed unit tests.
- [x] Sync `README.md` with Phase 1 + P8 env vars, deliverables, and project layout.

## Phase 2
- [x] Alembic head auto-resolution (`schemaflow/alembic_heads.py`, `alembic` dependency, `SCHEMAFLOW_ALEMBIC_CONFIG` / `SCHEMAFLOW_ALEMBIC_SCRIPT_LOCATION`, wired into `main.py` + `render_alembic_migration`).
- [x] OpenLineage lineage graph integration (`schemaflow/lineage.py`, Marquez HTTP API + local OpenLineage JSON fallback, `lineage_downstream_covered` guardrail, Stage 2/3 prompt grounding, review checklist).
- [x] Local signed/recorded approval gate (`schemaflow/approval.py` + `approve.py` CLI consuming `policy.requires_approval` with SHA-256 bundle digest and optional `SCHEMAFLOW_APPROVAL_SECRET` HMAC-SHA256 signing).
- [ ] PR creation (GitHub `gh` / GitLab `glab` — deferred by user).
- ~~transactional dry-run~~ (done in P7).

## Log
- 2026-12-02 — P0: fixed `main.py` summary crash; added `psycopg[binary]>=3.3.9`, `sqlfluff>=4.5.0`; created this file. `test_schemaflow.py` → ok.
- 2026-12-02 — P1: `schemaflow/catalog.py`, `fetch_catalog` in pipeline (CATALOG_JSON to impact/plan/SQL prompts, bundle `catalog`), `catalog_checks` in stages 1-2, `_op_columns` helper (also reused by stages 3-4). Smoke-tested vs Docker `postgres:17` (container `schemaflow-pg`, port 55432, DSN `postgresql://postgres:pg@localhost:55432/postgres`, seeded `sales.orders` + view). Tests ok.
- 2026-12-02 — P2: `lint_sql` (lru_cached sqlfluff lint) → check `sql_parses_as_postgres` + bundle `sql_lint`; bundle `sql_formatted` = `sqlfluff.fix` (returns input unchanged when unparsable). Lint ~1s, fix ~4.5s on 12KB SQL. Default sqlfluff rules are noisy (LT02/LT05); add a `.sqlfluff` config at repo root to tune. Tests ok.
- 2026-12-02 — P3: `destructive_policy` (regex over comment-stripped statements incl. DO bodies; kinds drop/truncate/delete_without_where/update_without_where/alter_column_type/rename, each with a change-text intent regex) → check `no_unrequested_destructive_sql` + bundle `policy`. SQL_SYSTEM now forbids unrequested destructive SQL. Tests ok.
- 2026-12-02 — P4: `split_rollback` at `-- === ROLLBACK ===`; stages 3-4 checks run on forward SQL only; check `rollback_sql_present` (comments-only rollback fails); bundle `rollback_sql`, `sql_formatted`/`sql_lint` now from forward SQL. `org_sql_conventions()` reads `SCHEMAFLOW_SQL_TEMPLATE_PATH` at start of `run_flow` (fail before LLM spend). Config also has `ENVIRONMENTS` (for P5). Tests ok.
- 2026-12-02 — P5: `schemaflow/deliverables.py` (`render_alembic_migration(bundle, revision, created)`, `deployment_plan`, `render_review_checklist` + `REVIEW_SECTIONS`, incl. a "Deployment plan" section). `run_flow` tail extracted to `pipeline.assemble_bundle(...)` (pure-ish: guardrails + lint/format + policy + deployment plan); stage 1-2 guardrails now run there too. Bundle gains `deployment_plan`. `main.py` writes `artifacts/migrations/<rev>_<slug>.py` and `artifacts/runs/schemaflow_run_<ts>_review.md`. Fixed: `create_index` was counted as create-table in `catalog_target_exists` (now `create`/`create_table` only).
- 2026-12-02 — P6: 3 golden fixtures (uuid_all_tables = recorded run; flags dynamic `RENAME COLUMN id TO legacy_id` as unrequested + no rollback section, both expected FAILs; add_email_happy_path all OK; unrequested_drop_view). Test replays via `assemble_bundle`, execs rendered migration against a stub `alembic.op`, asserts exact SQL round-trip + downgrade behaviour + review headings. Promptfoo: 5 new regression cases, `expected_scope` var (preflight + `scope_matches_expected`), full-flow asserts `sql_parses_as_postgres`/`no_unrequested_destructive_sql`/`rollback_sql_present` (missing = fail). Test suite ~10s. Known pre-existing quirk: "No historical backfill is required" still makes `_required_statements` demand UPDATE (regex sees "backfill").
- 2026-12-02 — P7: `main.py` E2E with DSN (change: add phone VARCHAR(32) to sales.orders + backfill + index) → all guardrails PASS, catalog grounded prompts, migration + review written. Executing the migration against Docker Postgres FAILED (LLM SQL ordering bug) → follow-ups above. Fixed: `UPDATE t alias SET` missed by policy/backfill regex (shared `UPDATE_STMT_RE`). Promptfoo eval run (`eval.py`, ~35 LLM calls) not yet run.
- 2026-12-02 — P7: dry-run check. `catalog.dry_run(dsn, forward, rollback)` runs both in ONE transaction that is always rolled back (lock_timeout 5s, statement_timeout 120s); `guardrails.dry_run_checks` → `sql_executes_on_postgres`, `rollback_executes_on_postgres` (skipped without `SCHEMAFLOW_DRYRUN_DSN`); wired via `run_stages_3_4_guardrails(..., dry_run_dsn)`; shown in review checklist + Promptfoo asserts. Replaying the failing E2E run's SQL → FAIL `UndefinedColumn: column o.phone does not exist` (caught). DB tests gated on `SCHEMAFLOW_TEST_PG_DSN`; both modes ok. `CREATE INDEX CONCURRENTLY` now fails the dry-run too (cannot run in a transaction) — remaining follow-up is only whether to render it in an Alembic `autocommit_block`.
- 2026-12-02 — P7 follow-up: CONCURRENTLY. `guardrails.concurrent_segments(sql)` (ordered `(chunk, is_concurrent)` slices; line-start regex for `CREATE [UNIQUE] INDEX` / `DROP INDEX ... CONCURRENTLY`) + `without_concurrently(sql)`. Migration upgrade/downgrade render those statements in `with op.get_context().autocommit_block():`, order preserved; no CONCURRENTLY → output unchanged. Dry-run strips the keyword so the build is still validated in the rolled-back txn (detail notes it). `deployment_plan` adds a non-atomic/INVALID-index gate on every env. Tests ok (with and without DB).
- 2026-12-02 — /code-review fixes on CONCURRENTLY: helpers moved to new `schemaflow/statements.py` (SoC) and rewritten on the sqlglot Postgres tokenizer (statement boundaries ignore ';' in strings/comments/$$; same-line statements split; covers CREATE/DROP INDEX, REINDEX (raw COMMAND token), DETACH PARTITION; REFRESH MATERIALIZED VIEW excluded). Each CONCURRENTLY statement is its own `op.execute` chunk. Empty/comment-only migration body renders `pass`. Gate runbook corrected (no re-run of `alembic upgrade`; drop INVALID index, finish by hand, `alembic stamp`). Dry-run detail states the CONCURRENTLY check is weaker. Follow-up (not done): move `split_rollback`/`strip_sql_comments` into `statements.py` too.
- 2026-12-02 — P7: Promptfoo eval run (16 cases, no catalog/dry-run DSNs since most regression tables are absent from the Docker DB): 14 PASS, 2 FAIL, both `sql_has_required_statements: missing UPDATE`. (a) "Optional customer note field": guardrail false positive on "No historical backfill is required" → fixed with `_NEGATED_BACKFILL_RE` (same-clause negation before/after "backfill"). (b) "Product style color propagation": model sourced FLEX.STYLE.COLOR_CODE via a view (`LEFT JOIN flex.style`) instead of an UPDATE backfill; open question whether a view satisfies "source it from" (undecided). Harness: promptfoo exit 100 (= some tests failed) no longer crashes `eval.py`; results are copied + reviewed, then `eval.py` exits with that code.
- 2026-12-03 — P8: `SQL_SYSTEM` enforces `ADD COLUMN` ordering + `UPDATE` backfill when sourcing from another table; consolidated `split_rollback`/`strip_sql_comments`/`split_statements` into `schemaflow/statements.py` (with `TokenError` fallback); added repo-root `.sqlfluff` wired via `SQLFLUFF_CONFIG_PATH`; disabled tracing in `test_schemaflow.py`; added bounded Stage 4 `generate_sql_with_repair` (`SCHEMAFLOW_SQL_MAX_RETRIES=1`, bundle `sql_repair` + review checklist note); synced `README.md`. `test_schemaflow.py` → ok.
- 2026-12-03 — Phase 2: added `alembic` dependency and `schemaflow/alembic_heads.py` (`resolve_alembic_head` supporting `SCHEMAFLOW_ALEMBIC_CONFIG` / `SCHEMAFLOW_ALEMBIC_SCRIPT_LOCATION`); added `schemaflow/lineage.py` (Marquez HTTP API + local OpenLineage RunEvent/graph JSON fallback, `lineage_downstream_covered` guardrail, Stage 2/3 prompts, review checklist); added `schemaflow/approval.py` and `approve.py` CLI (`grant`/`verify`/`status` with bundle SHA-256 digest and optional `SCHEMAFLOW_APPROVAL_SECRET` HMAC-SHA256 signing). PR creation remains deferred. `test_schemaflow.py` → ok.
