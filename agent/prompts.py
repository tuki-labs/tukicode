import json
import pathlib
import re
from typing import List, Dict
import sys

def get_base_dir():
    if getattr(sys, 'frozen', False):
        return pathlib.Path(sys._MEIPASS)
    return pathlib.Path(__file__).parent.parent

NATIVE_TOOL_RULES = "When you decide to use a tool, call it through the native tool-calling interface. Do not write tool calls as text."
TEXT_TOOL_RULES = """When you decide to use a tool, provide ONLY a valid JSON object in a markdown code block:
```json
{"tool": "tool_name", "args": {"arg1": "value"}}
```"""

def build_system_prompt(config, tool_registry, native_tools: bool = False) -> str:
    prompt_path = get_base_dir() / "prompts" / "system_prompt.json"
    if not prompt_path.exists():
        return "Eres TukiCode, un agente local."
        
    with open(prompt_path, "r", encoding="utf-8") as f:
        data = json.load(f)
        
    template = data.get("system", "")
    
    # Obtener el esquema de herramientas
    schema = tool_registry.get_schema()
    if native_tools:
        # Full schemas already travel in the request's "tools" field.
        schema_str = ", ".join(t["name"] for t in schema)
    else:
        schema_str = "\n".join(json.dumps(
            {key: t[key] for key in ("name", "description", "parameters", "risk_level")},
            ensure_ascii=False) for t in schema)
    
    # Detección de entorno
    import platform
    home = pathlib.Path.home()
    
    os_name = platform.system()
    if os_name == "Windows":
        shell_name = "CMD (Command Prompt) / PowerShell"
        os_rules = """WINDOWS RULES — CRITICAL:
1. ALWAYS use Windows path format: C:\\Users\\name\\file
2. To chain commands use `&&`.
3. NEVER assume the OS is Linux or macOS.
4. For environment variables use `%VARIABLE%` or `$env:VARIABLE` depending on shell."""
    elif os_name == "Darwin":
        shell_name = "zsh / bash"
        os_rules = """MACOS RULES — CRITICAL:
1. ALWAYS use Unix path format: /Users/name/file
2. You can use standard Unix utilities (ls, cat, grep).
3. NEVER assume the OS is Windows."""
    else:
        shell_name = "bash / sh"
        os_rules = """LINUX RULES — CRITICAL:
1. ALWAYS use Unix path format: /home/name/file
2. You can use standard Unix utilities (ls, cat, grep).
3. NEVER assume the OS is Windows."""

    from tools.workspace import project_tree as build_tree
    project_tree = build_tree(pathlib.Path.cwd(), 3, max_lines=150)

    # Rellenar el template
    values = dict(
        os_name=os_name,
        shell_name=shell_name,
        os_rules=os_rules,
        cwd=pathlib.Path.cwd(),
        home=home,
        autonomy_level=config.agent.autonomy_level,
        project_tree=project_tree,
        tools=schema_str,
        tool_rules=NATIVE_TOOL_RULES if native_tools else TEXT_TOOL_RULES,
    )
    # Replace known placeholders only: the template and values may contain JSON braces.
    full_prompt = re.sub(r"\{(\w+)\}", lambda m: str(values.get(m.group(1), m.group(0))), template)
    
    return full_prompt

def build_compression_prompt(messages: List[Dict], max_chars: int = 48000) -> str:
    prompt_path = get_base_dir() / "prompts" / "compression_prompt.txt"
    template = prompt_path.read_text(encoding="utf-8") if prompt_path.exists() else "Summarise this:\n{history_text}"
    parts = []
    for m in messages:
        text = m.get("content") or ""
        # File contents matter less than what was done with them.
        limit = 1500 if m["role"] == "tool" else 4000
        if len(text) > limit:
            text = f"{text[:limit * 2 // 3]}\n[...]\n{text[-limit // 3:]}"
        for call in m.get("tool_calls") or []:
            function = call.get("function") or {}
            text += f"\nCALL {function.get('name')} {str(function.get('arguments'))[:300]}"
        parts.append(f"[{m['role'].upper()}]: {text.strip()}")
    # Keep the newest messages if everything does not fit.
    kept, size = [], 0
    for part in reversed(parts):
        size += len(part) + 2
        if size > max_chars and kept:
            kept.append("[Older messages omitted]")
            break
        kept.append(part[-max_chars:])
    return template.replace("{history_text}", "\n\n".join(reversed(kept)))
