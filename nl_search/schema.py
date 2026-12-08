"""Compact tool schemas for the LLM.

The JSON schema pydantic writes for an optional argument wraps it twice: an
``anyOf`` with ``{"type": "null"}`` (from ``X | None``) inside another one (from
``Annotated[...] | None``), with the description repeated and ``"default": null``.
For the tag arguments that wrapping cost more tokens than the label lists. This
module flattens it to the bare type, which keeps every enum, pattern and
``maxItems`` (so llama.cpp's grammar still rules out labels that don't exist) and
leaves the argument optional by not listing it in ``required``. The tools still
validate their input with their own pydantic schemas.

``JobMiddleware`` sends these dicts in place of the tools on every model call;
langchain passes dict tools to ``bind_tools`` as-is and still runs the calls with
the real tools.
"""

from collections.abc import Iterable

from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool

_NULL = {"type": "null"}


def compact_schema(node):
    """Drop titles and null defaults, and unwrap ``anyOf [X, null]`` to ``X``."""
    if isinstance(node, list):
        return [compact_schema(x) for x in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for key, value in node.items():
        if key == "title" or (key == "default" and value is None):
            continue
        if key == "properties":  # keys here are argument names, not keywords
            out[key] = {name: compact_schema(v) for name, v in value.items()}
        else:
            out[key] = compact_schema(value)
    any_of = out.get("anyOf")
    if isinstance(any_of, list):
        rest = [o for o in any_of if o != _NULL]
        if len(rest) == 1 and isinstance(rest[0], dict):
            outer = {k: v for k, v in out.items() if k != "anyOf"}
            inner = {k: v for k, v in rest[0].items() if k != "description"}
            # One level of "or null" stays: without it the model treats every
            # tag argument as one to fill in.
            inner = inner if "anyOf" in inner else {"anyOf": [inner, _NULL]}
            # The outer description is the one written for the argument.
            out = {**inner, **outer}
    return out


def tool_specs(tools: Iterable[BaseTool], drop_args: Iterable[str] = ()) -> list[dict]:
    """OpenAI tool dicts with compact schemas, without the arguments in
    ``drop_args`` (e.g. the /history-only ones in an ordinary job)."""
    drop = set(drop_args)
    specs = []
    for tool in tools:
        spec = convert_to_openai_tool(tool)
        # Docstrings keep their source indentation; it costs tokens.
        desc = spec["function"].get("description")
        if desc:
            spec["function"]["description"] = " ".join(desc.split())
        params = compact_schema(spec["function"].get("parameters") or {})
        props = params.get("properties")
        if props and drop:
            params["properties"] = {k: v for k, v in props.items() if k not in drop}
            if "required" in params:
                params["required"] = [r for r in params["required"] if r not in drop]
        spec["function"]["parameters"] = params
        specs.append(spec)
    return specs
