"""Convert tool failures into a fixed set of labels."""

import json
import re

COMMAND_TOOLS = frozenset({"Bash", "exec", "shell", "exec_command", "run_command"})
WAIT_TOOLS = frozenset({"wait", "wait_agent"})
FRICTION = frozenset({
    "bash_parser_block", "hook_denial", "permission_denied", "edit_conflict",
    "invalid_tool_args",
})
AGENT_OR_ENV = frozenset({"timeout", "file_not_found"})
ERROR_BUCKETS = {
    "harness_friction": FRICTION,
    "agent_or_env": AGENT_OR_ENV,
    "work_or_external": frozenset({"command_exit_nonzero", "network_or_api_error", "other_tool_error"}),
}
RULES = {
    "hook_denial": r"\bhook\s+(?:blocked|denied|prevented)\b|\bdenied by (?:a |the )?hook\b|\bPreToolUse hook error\b",
    "bash_parser_block": r"\b(?:syntax error|unexpected eof|unexpected token|unterminated quot\w+|bad substitution|shell parser)\b|\b(?:ba|z)sh:.*parse error\b|\bcommand substitution.*blocked\b",
    "permission_denied": r"\b(?:permission denied|eacces|eperm|operation not permitted|user rejected|rejected by user|read-only file system)\b|\b(?:approval.*denied|sandbox.*blocked)\b",
    "edit_conflict": r"\b(?:file has not been read|has been modified since read|string to replace not found|multiple occurrences|hunk failed)\b",
    "invalid_tool_args": r"\b(?:InputValidationError|invalid (?:arguments|parameters|input|json)|missing required|schema validation|unknown tool)\b",
    "timeout": r"\b(?:timed out|timeout exceeded|deadline exceeded|etimedout)\b",
    "file_not_found": r"\b(?:no such file or directory|enoent|file does not exist|path not found|cannot find path)\b",
    "network_or_api_error": r"\bHTTP\s+(?:429|502|503|504)\b|\b(?:rate.?limit(?:ed|ing)?|overloaded_error|connection refused|econnrefused|network error|api error|dns lookup failed)\b",
}
PATTERNS = [(name, re.compile(pattern, re.IGNORECASE)) for name, pattern in RULES.items()]
EXIT_CODE = re.compile(
    r"^\s*(?:(?:process|command)\s+)?exit(?:ed)?(?:\s+with)?\s+(?:code|status)\s*[:=]?\s*(-?\d{1,12})\b",
    re.IGNORECASE | re.MULTILINE,
)
FAILURE_HEAD = re.compile(
    r"^(?:error\s*:|script failed\b|failed to\b|command failed\b|InputValidationError\s*:)",
    re.IGNORECASE,
)


def classify_error(text: str, tool: str = "unknown") -> str:
    lines = text.lstrip().splitlines()
    first = lines[0] if lines else ""
    for name, pattern in PATTERNS:
        if pattern.search(first):
            return name
    if tool in COMMAND_TOOLS or EXIT_CODE.search(first) or first.lower().startswith("script failed"):
        return "command_exit_nonzero"
    return "other_tool_error"


def tool_outcome(output: object, text: str, tool: str, *, failed: bool = False) -> str | None:
    """Use explicit result metadata before inspecting a bounded error message."""
    if tool in WAIT_TOOLS and isinstance(output, str) and text.lstrip().startswith("{"):
        try:
            output = json.loads(text)
        except (ValueError, RecursionError):
            pass
    if isinstance(output, dict):
        if output.get("timed_out") is True:
            return "timeout"
        code = output.get("exit_code", output.get("exitCode"))
        if isinstance(code, str) and re.fullmatch(r"-?\d{1,12}", code):
            code = int(code)
        status = output.get("status")
        status = status.upper() if isinstance(status, str) else ""
        error = output.get("error") or output.get("stderr")
        if isinstance(error, dict):
            error = error.get("message") or error.get("type")
        if (failed or output.get("is_error") is True or output.get("error") or
                status in ("ERROR", "FAILED", "FAILURE", "INVALID")):
            return classify_error(error[:4000] if isinstance(error, str) else text, tool)
        success = output.get("is_error") is False or status in ("OK", "SUCCESS", "SUCCEEDED")
        if (type(code) is int and code == 0) or (success and not code):
            return None
        if type(code) is int:
            return classify_error(error[:4000], tool) if isinstance(error, str) else "command_exit_nonzero"

    # Codex includes the actual exit status in the wrapper, before Output:.
    header = re.split(r"^\s*(?:Final output|Output):", text, maxsplit=1, flags=re.MULTILINE)[0]
    match = EXIT_CODE.search(header) if tool in COMMAND_TOOLS else EXIT_CODE.match(header)
    if match and not failed:
        return "command_exit_nonzero" if int(match[1]) else None
    if failed or FAILURE_HEAD.match(text.lstrip()):
        return classify_error(text, tool)
    return None
