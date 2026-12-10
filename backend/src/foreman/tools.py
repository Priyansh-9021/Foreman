"""Build the catalog of LangChain tools available to Foreman workers."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from langchain_core.tools import BaseTool


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """A registered tool and the approval requirement for invoking it."""

    tool: BaseTool
    requires_approval: bool = True


def tool_registry(tools: Iterable[ToolSpec] = ()) -> Mapping[str, ToolSpec]:
    """Return a read-only index of explicitly registered tools by name."""
    registry: dict[str, ToolSpec] = {}
    for spec in tools:
        if not isinstance(spec, ToolSpec) or not isinstance(spec.tool, BaseTool):
            raise TypeError("Each registry entry must be a ToolSpec containing a LangChain tool.")
        if not isinstance(spec.requires_approval, bool):
            raise TypeError("requires_approval must be a boolean.")

        name = spec.tool.name
        if not isinstance(name, str) or not name or name != name.strip():
            raise ValueError(f"Tool name {name!r} must be nonempty with no surrounding whitespace.")
        if name in registry:
            raise ValueError(f"Tool name {name!r} is already registered.")
        registry[name] = spec

    return MappingProxyType(registry)
