"""Detects turns that repeat themselves without learning or changing anything."""
import hashlib
import json
import re

# Waiting for a long command is normal, however often the output is unchanged.
POLLING_TOOLS = ("get_process_output", "list_processes")
_VOLATILE = re.compile(r"\d+(?:[.,]\d+)?\s*(?:ms|s|sec|secs|seconds|min|minutes)\b|\d{1,2}:\d{2}(?::\d{2})?", re.I)


class ProgressGuard:
    """Judges results after they happen instead of only counting equal calls.

    Running the same tests after each edit is progress, because a file changed.
    Reading the same unchanged file again is not.
    """
    WARN_AT = 3
    STOP_AT = 6
    POLL_HINT_AT = 5

    def __init__(self):
        self.stale = 0
        self._seen = set()
        self._repeats = {}
        self._polls = {}

    @staticmethod
    def _signature(call) -> str:
        return f"{call.tool_name}:{json.dumps(call.args, sort_keys=True, default=str)}"

    @property
    def stalled(self) -> bool:
        return self.stale >= self.STOP_AT

    def blocks(self, call) -> bool:
        """True if repeating this call would only repeat its side effects."""
        return self._repeats.get(self._signature(call), 0) >= 2

    def note_blocked(self):
        self.stale += 1

    def observe(self, call, result) -> str:
        """Record a result; return a warning for the model, or an empty string."""
        signature = self._signature(call)
        text = f"{result.success}\n{result.output}\n{result.error}"
        if call.tool_name in POLLING_TOOLS:
            digest, count = self._polls.get(signature, ("", 0))
            current = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
            count = count + 1 if digest == current else 1
            self._polls[signature] = (current, count)
            if count >= self.POLL_HINT_AT:
                return "NOTE: No new output yet. Use a longer wait_seconds, or finish and tell the user it is still running."
            return ""
        if result.metadata.get("changed"):
            self.stale = 0
            self._seen.clear()
            self._repeats.clear()
            return ""
        if call.tool_name == "run_shell":
            key = signature + _VOLATILE.sub("#", text)
        elif result.success:
            key = signature + text
        else:
            key = call.tool_name + text  # The same failure with slightly different arguments.
        key = hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()
        if key not in self._seen:
            self._seen.add(key)
            self.stale = 0
            self._repeats = {signature: 1}
            return ""
        self._repeats[signature] = self._repeats.get(signature, 0) + 1
        self.stale += 1
        if self.stale >= self.WARN_AT:
            return ("WARNING: You already have this result and nothing has changed since. "
                    "Try a different approach or give your final response.")
        return ""
