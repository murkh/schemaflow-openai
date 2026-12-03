"""Pure renderers for run deliverables: Alembic migration, deployment plan, human review checklist."""
import re

from .guardrails import UPDATE_STMT_RE
from .statements import concurrent_segments, split_rollback, split_statements, strip_sql_comments

REVIEW_SECTIONS = [
    "Target schema and table",
    "Operations",
    "Data type and nullability",
    "Backfill logic",
    "Index strategy",
    "Downstream propagation assumptions",
    "Prechecks and postchecks",
    "Rollback feasibility",
    "Deployment plan",
    "SQL dialect compatibility",
    "Destructive-change policy",
    "Validation issues",
    "Trace",
    "Saved artifacts",
    "Promptfoo eval results",
]


def _forward_sql(bundle):
    return bundle.get("sql_formatted") or split_rollback(bundle.get("sql") or "")[0]


def _has_rollback(bundle):
    return bool(strip_sql_comments(bundle.get("rollback_sql") or "").strip())


def _execute_body(sql):
    """op.execute() lines in statement order; CONCURRENTLY index statements go in an autocommit block (no transaction allowed)."""
    lines = []
    for chunk, concurrent in concurrent_segments(sql):
        if not strip_sql_comments(chunk).strip():
            continue
        line = f"op.execute({chunk!r})"
        lines.append(f"with op.get_context().autocommit_block():\n        {line}" if concurrent else line)
    return "\n    ".join(lines) or "pass"


def render_alembic_migration(bundle, revision, created, down_revision=None):
    """Alembic revision file text. SQL is embedded with repr() so any quoting/backslashes stay exact."""
    title = " ".join(str((bundle.get("change_json") or {}).get("title") or "SchemaFlow change").split())
    downgrade = (
        _execute_body(bundle["rollback_sql"])
        if _has_rollback(bundle)
        else 'raise NotImplementedError("SchemaFlow produced no rollback SQL; this migration is irreversible")'
    )
    down_rev_block = (
        f"down_revision = {down_revision!r}"
        if down_revision
        else (
            "# ponytail: down_revision unknown outside your Alembic project; set it to `alembic heads`, "
            "or set SCHEMAFLOW_ALEMBIC_CONFIG / SCHEMAFLOW_ALEMBIC_SCRIPT_LOCATION.\n"
            "down_revision = None"
        )
    )
    return f'''"""SchemaFlow generated migration.

Revision ID: {revision}
Revises: {down_revision or ''}
Create Date: {created}
"""
# {title}
from alembic import op

revision = {revision!r}
{down_rev_block}
branch_labels = None
depends_on = None


def upgrade():
    {_execute_body(_forward_sql(bundle))}


def downgrade():
    {downgrade}
'''


def deployment_plan(bundle, envs):
    """Ordered per-environment rollout. The last env is treated as production and carries the approval/maintenance gates."""
    plan = bundle.get("plan") or {}
    ops = (bundle.get("policy") or {}).get("destructive_ops") or []
    reversible = _has_rollback(bundle)
    concurrent = any(c for _, c in concurrent_segments(_forward_sql(bundle)))
    steps = []
    for i, env in enumerate(envs):
        gates = [f"{envs[i - 1]} deployed and postchecks green"] if i else []
        if concurrent:
            gates.append(
                "non-atomic migration: statements before each CONCURRENTLY statement commit first. If one fails, do NOT re-run "
                "`alembic upgrade`: DROP any INVALID index it left, run the remaining statements by hand, then `alembic stamp <revision>`"
            )
        if i == len(envs) - 1:
            if ops:
                gates.append(
                    "approval required: destructive operations "
                    + ", ".join(sorted({o["kind"] for o in ops}))
                    + "; verify with `uv run python approve.py verify <artifact.json>`"
                )
            if any(o["kind"] == "alter_column_type" for o in ops):
                gates.append("maintenance window: ALTER COLUMN TYPE rewrites the table under ACCESS EXCLUSIVE lock")
        if not reversible:
            gates.append("no rollback SQL: take a backup/snapshot before applying")
        steps.append({
            "environment": env,
            "gates": gates,
            "prechecks": plan.get("prechecks", []),
            "apply": "alembic upgrade +1",
            "postchecks": plan.get("postchecks", []),
            "rollback": "alembic downgrade -1" if reversible else "restore from backup/snapshot",
        })
    return steps


def _statements(sql, pattern):
    return [
        " ".join(clean.split())[:200]
        for s in split_statements(sql)
        if (clean := strip_sql_comments(s)) and re.search(pattern, clean, re.I)
    ]


def render_review_checklist(bundle, artifact_path, trace_group_id, promptfoo_results_path, migration_path=None):
    change = bundle.get("change_json") or {}
    impact = bundle.get("impact_json") or {}
    plan = bundle.get("plan") or {}
    validation = bundle.get("validation") or {}
    checks = {c["name"]: c for group in (validation.get("checks") or {}).values() for c in group}
    forward = _forward_sql(bundle)
    policy = bundle.get("policy") or {}

    def check(name):
        c = checks.get(name)
        return f"- [ ] `{name}`: {'OK' if c['ok'] else 'FAIL'} — {c['detail']}" if c else f"- [ ] `{name}`: not run"

    def items(values, empty):
        return [f"- [ ] {v}" for v in values] or [f"- [ ] {empty}"]

    def code(values, empty):
        return [f"- [ ] `{v}`" for v in values] or [f"- [ ] {empty}"]

    sql_repair = bundle.get("sql_repair") or {}
    validation_issues = items(validation.get("issues") or [], "none")
    if sql_repair.get("retried"):
        validation_issues.append(f"- [ ] SQL self-repair ran {sql_repair.get('attempts', 0)} retry attempt(s)")

    lineage = bundle.get("lineage") or {}
    lineage_lines = [check("lineage_downstream_covered")]
    if lineage:
        for direction in ("upstream", "downstream"):
            nodes = lineage.get(direction) or []
            if nodes:
                desc = ", ".join(f"{n.get('name')} ({n.get('type')})" for n in nodes)
                lineage_lines.append(f"- [ ] lineage {direction} ({lineage.get('source')}): {desc}")
    approval_lines = []
    if policy.get("requires_approval"):
        approval_lines = [
            f'- [ ] Grant approval: `uv run python approve.py grant {artifact_path} --approver <name> --reason "<reason>"`',
            f"- [ ] Verify approval: `uv run python approve.py verify {artifact_path}`",
        ]

    target = "<all tables>" if change.get("scope") == "all_tables" else ".".join(x for x in [change.get("target_schema"), change.get("target_table")] if x) or "<none parsed>"
    body = {
        "Target schema and table": [f"- [ ] Parsed target: `{target}` (scope `{change.get('scope')}`)", check("parse_output_well_formed"), check("catalog_target_exists")],
        "Operations": [f"- [ ] `{op.get('op')}` {op.get('details') or ''}" for op in change.get("operations") or [] if isinstance(op, dict)] or ["- [ ] no operations parsed"],
        "Data type and nullability": [check("data_type_propagated_to_sql"), check("nullability_matches_request"), check("catalog_added_columns_absent")],
        "Backfill logic": code(_statements(forward, UPDATE_STMT_RE + r"|\binsert\s+into\b"), "no backfill statements (confirm none needed)"),
        "Index strategy": code(_statements(forward, r"\bcreate\s+(?:unique\s+)?index\b"), "no index statements (confirm none needed)"),
        "Downstream propagation assumptions": lineage_lines
        + items(impact.get("assumptions") or [], "no assumptions recorded")
        + [f"- [ ] impacted `{o.get('name')}` ({o.get('type')}): {o.get('reason')}" for o in impact.get("impacted_objects") or [] if isinstance(o, dict)],
        "Prechecks and postchecks": items([f"pre: {p}" for p in plan.get("prechecks") or []] + [f"post: {p}" for p in plan.get("postchecks") or []], "no pre/postchecks in plan"),
        "Rollback feasibility": [check("rollback_sql_present"), check("rollback_executes_on_postgres")] + items([f"plan: {r}" for r in plan.get("rollback") or []], "no rollback steps in plan"),
        "Deployment plan": [f"- [ ] {d['environment']}: gates {d['gates'] or ['none']}; apply `{d['apply']}`; rollback `{d['rollback']}`" for d in bundle.get("deployment_plan") or []] or ["- [ ] no deployment plan"],
        "SQL dialect compatibility": [check("sql_parses_as_postgres"), check("sql_executes_on_postgres"), f"- [ ] sqlfluff lint findings: {len(bundle.get('sql_lint') or [])} (style; see run JSON `sql_lint`)"],
        "Destructive-change policy": [check("no_unrequested_destructive_sql"), f"- [ ] requires approval: {bool(policy.get('requires_approval'))}"]
        + [f"- [ ] {o['kind']} ({'requested' if o['requested'] else 'UNREQUESTED'}): `{o['statement']}`" for o in policy.get("destructive_ops") or []]
        + approval_lines,
        "Validation issues": validation_issues,
        "Trace": [f"- [ ] Trace group `{trace_group_id}` — https://platform.openai.com/traces"],
        "Saved artifacts": [f"- [ ] Run JSON: `{artifact_path}`"] + ([f"- [ ] Alembic migration: `{migration_path}`"] if migration_path else []),
        "Promptfoo eval results": [f"- [ ] `{promptfoo_results_path}` (run `uv run python eval.py <change.txt>` if missing or stale)"],
    }
    lines = [f"# Review: {change.get('title') or 'SchemaFlow change'}", "", f"Overall validation: **{'PASS' if validation.get('valid') else 'FAIL'}**"]
    for section in REVIEW_SECTIONS:
        lines += ["", f"## {section}", *body[section]]
    return "\n".join(lines) + "\n"
