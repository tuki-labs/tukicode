import inspect
import json
import types
import typing
from typing import Any, Dict, List

from .base import BaseTool, RiskLevel, ToolResult

JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", list: "array", dict: "object"}


class ToolPermissionError(Exception):
    pass


class ArgumentError(Exception):
    """The model sent unusable arguments. Nothing was executed."""


def _python_type(annotation):
    """The basic type of a parameter; for a union, its first member."""
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        annotation = next((a for a in typing.get_args(annotation) if a is not type(None)), str)
        origin = typing.get_origin(annotation)
    annotation = origin or annotation
    return annotation if annotation in JSON_TYPES else None


def _convert(value, wanted):
    """Accept only conversions that cannot change the meaning."""
    if isinstance(value, bool) and wanted in (int, float, str):
        raise ValueError
    if wanted is None or isinstance(value, wanted):
        return value
    if isinstance(value, str):
        text = value.strip()
        if wanted is bool and text.lower() in ("true", "false"):
            return text.lower() == "true"
        if wanted in (int, float):
            return wanted(text)
        if wanted in (list, dict) and text[:1] in ("[", "{"):
            decoded = json.loads(text)
            if isinstance(decoded, wanted):
                return decoded
        elif wanted is list:
            return [part.strip() for part in text.split(",") if part.strip()]
    if wanted is float and isinstance(value, int):
        return float(value)
    if wanted is int and isinstance(value, float) and value.is_integer():
        return int(value)
    raise ValueError


class ToolRegistry:
    def __init__(self):
        self._tools: Dict[str, Any] = {}

    def register(self, tool_obj: Any):
        """Register a BaseTool instance or a function decorated with @tool."""
        if isinstance(tool_obj, BaseTool):
            self._tools[tool_obj.name] = tool_obj
        elif callable(tool_obj) and hasattr(tool_obj, "__tool_name__"):
            self._tools[tool_obj.__tool_name__] = tool_obj
        else:
            raise ValueError(f"Not a valid tool: {tool_obj}")

    def risk(self, tool_name: str) -> RiskLevel:
        item = self._tools[tool_name]
        return item.risk_level if isinstance(item, BaseTool) else item.__tool_risk__

    def _parameters(self, tool_name: str) -> dict:
        item = self._tools[tool_name]
        function = item.execute if isinstance(item, BaseTool) else item
        # BaseTool.execute(args) receives one dictionary, so it has nothing to describe.
        return {name: p for name, p in inspect.signature(function, eval_str=True).parameters.items()
                if name not in ("self", "args")}

    def coerce(self, tool_name: str, args: dict) -> dict:
        """Check arguments against the tool's signature; raise ArgumentError with a useful message."""
        parameters = self._parameters(tool_name)
        if not parameters:
            return args
        problems, checked = [], {}
        for name, value in args.items():
            if name not in parameters:
                problems.append(f"unknown argument '{name}'")
                continue
            parameter = parameters[name]
            if value is None and parameter.default is not inspect.Parameter.empty:
                continue  # Use the default.
            wanted = _python_type(parameter.annotation)
            try:
                checked[name] = _convert(value, wanted)
            except ValueError:
                problems.append(f"'{name}' must be of type {JSON_TYPES[wanted]}")
        problems += [f"missing argument '{name}'" for name, p in parameters.items()
                     if p.default is inspect.Parameter.empty and name not in args]
        if problems:
            expected = ", ".join(f"{name}: {JSON_TYPES.get(_python_type(p.annotation), 'any')}"
                                 f"{'' if p.default is inspect.Parameter.empty else ' (optional)'}"
                                 for name, p in parameters.items())
            raise ArgumentError(f"Invalid arguments for {tool_name}: {'; '.join(problems)}. "
                                f"Nothing was executed. Expected: {expected}.")
        return checked

    def execute(self, tool_name: str, args: dict, risk_level_str: str) -> ToolResult:
        """Run a tool after checking its risk and arguments."""
        if tool_name not in self._tools:
            return ToolResult(False, "", f"Tool '{tool_name}' was not found.")
        risk, limit = self.risk(tool_name), RiskLevel.from_string(risk_level_str)
        if risk.value > limit.value:
            raise ToolPermissionError(f"Permission denied: '{tool_name}' requires risk {risk.name}, "
                                      f"current limit is {limit.name}.")
        item = self._tools[tool_name]
        try:
            args = self.coerce(tool_name, args)
            return item.execute(args) if isinstance(item, BaseTool) else item(**args)
        except ArgumentError as e:
            return ToolResult(False, "", str(e))
        except Exception as e:
            return ToolResult(False, "", f"Error running {tool_name}: {type(e).__name__}: {e}")

    def get_schema(self) -> List[dict]:
        """Describe every tool for the prompt and for native tool calling."""
        schema = []
        for name, item in self._tools.items():
            properties, required = {}, []
            for parameter_name, parameter in self._parameters(name).items():
                kind = JSON_TYPES.get(_python_type(parameter.annotation), "string")
                properties[parameter_name] = {"type": kind}
                if kind == "array":
                    properties[parameter_name]["items"] = {"type": "string"}
                if parameter.default is inspect.Parameter.empty:
                    required.append(parameter_name)
            schema.append({
                "name": name,
                "description": item.description if isinstance(item, BaseTool) else item.__tool_description__,
                "risk_level": self.risk(name).name,
                "parameters": {"type": "object", "properties": properties, "required": required},
            })
        return schema


registry = ToolRegistry()

# Importing these modules registers their tools.
from . import file_tools, search_tools, shell_tools  # noqa: E402,F401
