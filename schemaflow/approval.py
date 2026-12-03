"""Local signed/recorded approval gate consuming bundle policy.requires_approval."""
from datetime import datetime, timezone
import hashlib
import hmac
import json
from pathlib import Path


def _canonical_json(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def bundle_digest(bundle) -> str:
    """SHA-256 hex digest over the approval-relevant bundle payload."""
    payload = {
        "change_json": bundle.get("change_json"),
        "sql": bundle.get("sql"),
        "rollback_sql": bundle.get("rollback_sql"),
        "policy": bundle.get("policy"),
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def default_approval_path(artifact_path) -> Path:
    p = Path(artifact_path)
    return p.with_name(p.stem + "_approval.json")


def sign_approval(payload, secret) -> str | None:
    """HMAC-SHA256 signature over core approval fields; None when secret is unset."""
    if not secret:
        return None
    signed_fields = {
        "artifact_digest": payload.get("artifact_digest"),
        "approver": payload.get("approver"),
        "approved_at": payload.get("approved_at"),
        "reason": payload.get("reason"),
    }
    return hmac.new(
        secret.encode("utf-8"),
        _canonical_json(signed_fields).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def grant_approval(artifact_path, approver, reason, *, output_path=None, secret=None, force=False) -> tuple[Path, dict]:
    """Create and persist an approval record for a saved run artifact JSON."""
    approver_clean = (approver or "").strip()
    reason_clean = (reason or "").strip()
    if not approver_clean:
        raise ValueError("approver must be non-empty")
    if not reason_clean:
        raise ValueError("reason must be non-empty")

    src = Path(artifact_path)
    if not src.is_file():
        raise FileNotFoundError(f"Run artifact not found: {artifact_path}")
    try:
        bundle = json.loads(src.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in run artifact {artifact_path}: {exc}") from exc
    if not isinstance(bundle, dict):
        raise ValueError(f"Run artifact must be a JSON object: {artifact_path}")

    if not (bundle.get("validation") or {}).get("valid") and not force:
        raise ValueError("Cannot approve an invalid bundle; fix validation issues or pass --force")

    record = {
        "artifact_path": str(src.resolve()),
        "artifact_digest": bundle_digest(bundle),
        "approver": approver_clean,
        "approved_at": datetime.now(timezone.utc).isoformat(),
        "reason": reason_clean,
        "destructive_ops": (bundle.get("policy") or {}).get("destructive_ops") or [],
        "signature": None,
    }
    record["signature"] = sign_approval(record, secret)
    out_path = Path(output_path) if output_path else default_approval_path(src)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out_path, record


def verify_approval(bundle, approval_path=None, *, secret=None) -> dict:
    """Verify whether a bundle satisfies policy.requires_approval via a recorded approval file."""
    policy = bundle.get("policy") or {}
    if not policy.get("requires_approval"):
        return {
            "name": "approval_gate",
            "ok": True,
            "detail": "no destructive ops; approval not required (skipped)",
        }

    ops = policy.get("destructive_ops") or []
    kinds = ", ".join(sorted({str(o.get("kind") or "unknown") for o in ops if isinstance(o, dict)})) or "destructive"
    if approval_path is None or not Path(approval_path).is_file():
        return {
            "name": "approval_gate",
            "ok": False,
            "detail": (
                f"approval required for [{kinds}]; run "
                "`uv run python approve.py grant <artifact.json> --approver <name> --reason <why>`"
            ),
        }

    try:
        record = json.loads(Path(approval_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"name": "approval_gate", "ok": False, "detail": f"failed to read approval file: {exc}"}

    if not isinstance(record, dict):
        return {"name": "approval_gate", "ok": False, "detail": "approval file must be a JSON object"}

    approver = (record.get("approver") or "").strip() if isinstance(record.get("approver"), str) else ""
    reason = (record.get("reason") or "").strip() if isinstance(record.get("reason"), str) else ""
    if not approver or not reason:
        return {"name": "approval_gate", "ok": False, "detail": "approval record missing approver or reason"}

    if record.get("artifact_digest") != bundle_digest(bundle):
        return {"name": "approval_gate", "ok": False, "detail": "approval digest mismatch (bundle changed after approval)"}

    if secret:
        expected = sign_approval(record, secret)
        sig = record.get("signature")
        if not isinstance(sig, str) or not expected or not hmac.compare_digest(sig, expected):
            return {"name": "approval_gate", "ok": False, "detail": "approval signature missing or invalid"}

    return {
        "name": "approval_gate",
        "ok": True,
        "detail": f"approved by {approver} at {record.get('approved_at')} (digest {record['artifact_digest'][:12]})",
    }
