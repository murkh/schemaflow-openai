"""CLI to grant, verify, and inspect local SchemaFlow approvals."""
import argparse
import json
import os
from pathlib import Path
import sys

from dotenv import load_dotenv

load_dotenv()
if not (os.getenv("OPENAI_API_KEY") or "").strip():
    os.environ["OPENAI_API_KEY"] = "offline-approval-cli"

from schemaflow import APPROVAL_SECRET, default_approval_path, grant_approval, verify_approval


def _load_bundle(artifact_path: str) -> dict:
    p = Path(artifact_path)
    if not p.is_file():
        raise SystemExit(f"Artifact not found: {artifact_path}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SystemExit(f"Invalid artifact JSON {artifact_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"Artifact must be a JSON object: {artifact_path}")
    return data


def _cmd_grant(args) -> int:
    try:
        out_path, record = grant_approval(
            args.artifact,
            args.approver,
            args.reason,
            output_path=args.output,
            secret=APPROVAL_SECRET,
            force=args.force,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    print(f"Approval written: {out_path.resolve()}")
    print(f"Artifact digest:  {record['artifact_digest']}")
    print(f"HMAC signed:      {'yes' if record['signature'] else 'no (SCHEMAFLOW_APPROVAL_SECRET unset)'}")
    return 0


def _cmd_verify(args) -> int:
    bundle = _load_bundle(args.artifact)
    approval_file = Path(args.approval_file) if args.approval_file else default_approval_path(args.artifact)
    res = verify_approval(bundle, approval_file, secret=APPROVAL_SECRET)
    print(f"[{'OK  ' if res['ok'] else 'FAIL'}] {res['name']} {res['detail']}")
    return 0 if res["ok"] else 1


def _cmd_status(args) -> int:
    bundle = _load_bundle(args.artifact)
    policy = bundle.get("policy") or {}
    ops = policy.get("destructive_ops") or []
    kinds = sorted({str(o.get("kind") or "unknown") for o in ops if isinstance(o, dict)})
    approval_file = Path(args.approval_file) if args.approval_file else default_approval_path(args.artifact)
    res = verify_approval(bundle, approval_file, secret=APPROVAL_SECRET)
    print(f"Requires approval: {bool(policy.get('requires_approval'))}")
    print(f"Destructive ops:   {', '.join(kinds) if kinds else 'none'}")
    print(f"Approval file:     {approval_file.resolve()}")
    print(f"[{'OK  ' if res['ok'] else 'FAIL'}] {res['name']} {res['detail']}")
    return 0 if res["ok"] else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="SchemaFlow local approval gate CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_grant = sub.add_parser("grant", help="Record an approval for a saved run artifact")
    p_grant.add_argument("artifact", help="Path to artifacts/runs/schemaflow_run_*.json")
    p_grant.add_argument("--approver", required=True, help="Name or identifier of the approver")
    p_grant.add_argument("--reason", required=True, help="Approval reason or ticket reference")
    p_grant.add_argument("--output", help="Custom path for the approval JSON file")
    p_grant.add_argument("--force", action="store_true", help="Allow approving a bundle with validation.valid=false")
    p_grant.set_defaults(func=_cmd_grant)

    p_verify = sub.add_parser("verify", help="Verify approval for a saved run artifact (exits 0 on pass, 1 on fail)")
    p_verify.add_argument("artifact", help="Path to artifacts/runs/schemaflow_run_*.json")
    p_verify.add_argument("--approval-file", help="Path to approval JSON (defaults to <artifact>_approval.json)")
    p_verify.set_defaults(func=_cmd_verify)

    p_status = sub.add_parser("status", help="Show destructive policy and approval status for a run artifact")
    p_status.add_argument("artifact", help="Path to artifacts/runs/schemaflow_run_*.json")
    p_status.add_argument("--approval-file", help="Path to approval JSON (defaults to <artifact>_approval.json)")
    p_status.set_defaults(func=_cmd_status)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
