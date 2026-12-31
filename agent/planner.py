import json
from .parser import extract_thinking, response_text
from .result import StopRequestedException, run_until


def parse_plan(text: str) -> list:
    """Return plan steps from a JSON object or list; raise ValueError if there are none.

    JSON mode makes providers return an object, while some models still reply
    with a bare list, a single step, or text around the JSON.
    """
    decoder = json.JSONDecoder()
    position = 0
    while True:
        starts = [i for i in (text.find("{", position), text.find("[", position)) if i != -1]
        if not starts:
            raise ValueError("no plan steps found")
        position = min(starts)
        try:
            data, position = decoder.raw_decode(text, position)
        except json.JSONDecodeError as e:
            if text[position + 1:e.pos].strip():
                # Real but broken or truncated JSON. Reading its inner objects
                # would silently run only part of the plan.
                raise ValueError(f"invalid JSON: {e}") from None
            position += 1  # A bracket in ordinary text.
            continue
        steps = _steps_from(data)
        if steps:
            return steps


def _steps_from(data) -> list:
    if isinstance(data, dict):
        if isinstance(data.get("description"), str):
            data = [data]
        else:
            lists = [data[key] for key in ("steps", "plan", "tasks") if isinstance(data.get(key), list)]
            data = lists[0] if lists else next((v for v in data.values() if isinstance(v, list)), [])
    if not isinstance(data, list):
        return []
    steps = []
    for item in data:
        description = item.get("description") if isinstance(item, dict) else item
        if not isinstance(description, str) or not description.strip():
            return []  # Never run a plan with an unreadable step missing.
        steps.append({"description": description.strip()})
    return steps


class Planner:
    def __init__(self, llm_client, display):
        self.llm_client = llm_client
        self.display = display
        self.stopping = lambda: False  # Replaced by the controller.

    async def generate_plan(self, user_request: str, cwd_context: str) -> list:
        """
        Generates a step-by-step plan using the LLM.
        Returns a list of step dictionaries: [{"description": "..."}]
        """
        prompt = f"""You are the Planner module for TukiCode, a CLI programming agent.
Your task is to take the user's request and break it down into small, atomic, sequential steps.

USER REQUEST:
{user_request}

ENVIRONMENT CONTEXT:
Working directory info: {cwd_context}

RULES:
1. Each step must focus on ONE single file (create, modify, or delete) or ONE specific terminal command (like running npm install).
2. The code to be generated for each step should ideally be under 120 lines to avoid timeouts.
3. Steps should be sequential (e.g., install dependencies first, then create config, then create main file).
4. Do NOT output the actual code. Only output the description of what needs to be done in each step.
5. Output ONLY a valid JSON object with a "steps" array, even for a single step. Each step must have a "description" string key.

EXAMPLE JSON OUTPUT:
{{"steps": [
  {{"description": "Run 'npm init -y' to initialize the project"}},
  {{"description": "Install express and cors via npm"}},
  {{"description": "Create src/index.js and set up the basic Express server with CORS"}},
  {{"description": "Create src/routes.js and add the basic API endpoints"}}
]}}
"""
        messages = [{"role": "user", "content": prompt}]
        
        # Phase 3: Structured output check
        # We pass response_format to chat(), and the clients will handle it if supported.
        
        with self.display.show_spinner("Generating implementation plan..."):
            last_error = None
            for attempt in range(3):
                try:
                    # Async call
                    response = await run_until(
                        self.llm_client.chat(messages, response_format={"type": "json_object"}), self.stopping, timeout=300)
                    content = response_text(response)
                    thinking, clean_text = extract_thinking(content)
                    if thinking and attempt == 0:
                        self.display.show_thinking(thinking)
                    
                    try:
                        return parse_plan(clean_text)
                    except ValueError as e:
                        last_error = e
                        if content.strip():  # APIs reject empty messages.
                            messages.append({"role": "assistant", "content": content})
                        messages.append({"role": "user", "content": f"Your last response was not a usable plan ({e}). Output ONLY a JSON object like {{\"steps\": [{{\"description\": \"...\"}}]}}."})
                        continue
                    
                except StopRequestedException:
                    raise
                except Exception as e:
                    last_error = e or "the model did not answer in time"
                    if "402" in str(e) or "401" in str(e) or "timeout" in str(e).lower():
                        break
                    
            raise Exception(f"Failed to generate valid plan after 3 attempts. Last error: {str(last_error)}")
