import os

from schemaflow import (
    AGENTS_SDK_VERSION,
    MODEL,
    SCHEMAFLOW_TRACE_GROUP_ID,
    TRACE_INCLUDE_SENSITIVE_DATA,
)


if __name__ == "__main__":
    print("Using model:", MODEL)
    print("OpenAI Agents SDK:", AGENTS_SDK_VERSION)
    print("OpenAI organization:", os.getenv("OPENAI_ORG_ID") or "(default for API key)")
    print("Trace group:", SCHEMAFLOW_TRACE_GROUP_ID)
    print("Trace payloads include prompts/outputs:", TRACE_INCLUDE_SENSITIVE_DATA)
