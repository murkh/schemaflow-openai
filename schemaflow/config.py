from datetime import datetime, timezone
import os
from importlib.metadata import version
from pathlib import Path
import uuid

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

AGENTS_SDK_VERSION = version("openai-agents")


def _clean_openai_api_key(value):
    key = (value or "").strip()
    if not key:
        raise RuntimeError("OPENAI_API_KEY is required")
    return key


os.environ["OPENAI_API_KEY"] = _clean_openai_api_key(os.getenv("OPENAI_API_KEY"))
PG_DSN = os.getenv("SCHEMAFLOW_PG_DSN") or None
DRYRUN_DSN = os.getenv("SCHEMAFLOW_DRYRUN_DSN") or None  # separate from PG_DSN: dry-runs execute DDL, so point this at non-prod
SQL_TEMPLATE_PATH = os.getenv("SCHEMAFLOW_SQL_TEMPLATE_PATH") or None
SQLFLUFF_CONFIG_PATH = Path(__file__).resolve().parent.parent / ".sqlfluff"
SQL_MAX_RETRIES = max(0, int(os.getenv("SCHEMAFLOW_SQL_MAX_RETRIES", "1")))
ENVIRONMENTS = [e.strip() for e in os.getenv("SCHEMAFLOW_ENVIRONMENTS", "dev,staging,prod").split(",") if e.strip()]
ALEMBIC_CONFIG_PATH = os.getenv("SCHEMAFLOW_ALEMBIC_CONFIG") or None
ALEMBIC_SCRIPT_LOCATION = os.getenv("SCHEMAFLOW_ALEMBIC_SCRIPT_LOCATION") or None
OPENLINEAGE_URL = os.getenv("SCHEMAFLOW_OPENLINEAGE_URL") or None
OPENLINEAGE_NAMESPACE = os.getenv("SCHEMAFLOW_OPENLINEAGE_NAMESPACE", "default")
LINEAGE_JSON_PATH = os.getenv("SCHEMAFLOW_LINEAGE_JSON_PATH") or None
OPENLINEAGE_DEPTH = max(1, int(os.getenv("SCHEMAFLOW_OPENLINEAGE_DEPTH", "2")))
APPROVAL_SECRET = os.getenv("SCHEMAFLOW_APPROVAL_SECRET") or None


MODEL = os.getenv("OPENAI_MODEL", "gpt-5.5")
RAG_VECTOR_STORE_ID = os.getenv("SCHEMAFLOW_VECTOR_STORE_ID") or None
PDF_PATH = os.getenv("SCHEMAFLOW_PDF_PATH") or None
RAG_MAX_RESULTS = int(os.getenv("RAG_MAX_RESULTS", "5"))
TRACE_INCLUDE_SENSITIVE_DATA = os.getenv(
    "OPENAI_AGENTS_TRACE_INCLUDE_SENSITIVE_DATA", "false"
).lower() in {"1", "true", "yes", "on"}
DELETE_VECTOR_STORE_AFTER_RUN = os.getenv(
    "SCHEMAFLOW_DELETE_VECTOR_STORE_AFTER_RUN", "false"
).lower() in {"1", "true", "yes", "on"}
os.environ["OPENAI_AGENTS_TRACE_INCLUDE_SENSITIVE_DATA"] = (
    "true" if TRACE_INCLUDE_SENSITIVE_DATA else "false"
)
SCHEMAFLOW_TRACE_GROUP_ID = os.getenv("SCHEMAFLOW_TRACE_GROUP_ID") or (
    "schemaflow-cookbook-"
    + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    + "-"
    + uuid.uuid4().hex[:8]
)
os.environ["SCHEMAFLOW_TRACE_GROUP_ID"] = SCHEMAFLOW_TRACE_GROUP_ID
client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
