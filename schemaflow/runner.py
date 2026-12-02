from concurrent.futures import ThreadPoolExecutor

from agents import Agent, Runner

from .config import MODEL
from .serialization import _agent_output_to_json, _agent_output_to_text
from .tracing import _schemaflow_run_config


def _runner_run_sync(
    agent,
    prompt: str,
    *,
    workflow_name: str,
    metadata: dict | None = None,
    max_turns: int = 4,
):
    kwargs = {
        "run_config": _schemaflow_run_config(workflow_name, metadata),
        "max_turns": max_turns,
    }
    try:
        return Runner.run_sync(agent, prompt, **kwargs)
    except RuntimeError as exc:
        if "event loop" not in str(exc).lower():
            raise
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(
                lambda: Runner.run_sync(agent, prompt, **kwargs)
            ).result()


def run_schemaflow_json_agent(
    *,
    name,
    instructions,
    prompt,
    output_schema,
    model=MODEL,
    tools=None,
    workflow_name=None,
    metadata=None,
):
    agent = Agent(
        name=name,
        instructions=instructions,
        model=model,
        output_type=output_schema,
        tools=tools or [],
    )
    result = _runner_run_sync(
        agent,
        prompt,
        workflow_name=workflow_name or name,
        metadata={"agent": name, **(metadata or {})},
    )
    return _agent_output_to_json(result.final_output), result


def run_schemaflow_text_agent(
    *,
    name,
    instructions,
    prompt,
    model=MODEL,
    tools=None,
    workflow_name=None,
    metadata=None,
):
    agent = Agent(name=name, instructions=instructions, model=model, tools=tools or [])
    result = _runner_run_sync(
        agent,
        prompt,
        workflow_name=workflow_name or name,
        metadata={"agent": name, **(metadata or {})},
    )
    return _agent_output_to_text(result.final_output), result
