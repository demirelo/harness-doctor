"""Convert tool failures into a fixed set of labels."""

import json
import re

COMMAND_TOOLS = frozenset({"Bash", "exec", "shell", "exec_command", "run_command"})
WAIT_TOOLS = frozenset({"wait", "wait_agent"})
FAILURE_STATUSES = frozenset({"ERROR", "FAILED", "FAILURE", "INVALID"})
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
BLOCK_PATTERNS = {
    "hook_denial": {
        "pretooluse_hook_block": (
            r"\b(?:PreToolUse|PostToolUse)(?::[A-Za-z0-9_.-]+)?\s+hook\s+error\b"
            r"|\bhook\s+(?:blocked|denied|prevented)\b|\bdenied by (?:a |the )?hook\b"
        ),
    },
    "bash_parser_block": {
        "bash_var_uncheckable": r"A variable (?:set )?in this command can['’]t be checked",
        "bash_cd_before_vcs": r"changes directory before (?:running )?a version-control command",
        "bash_redirect_unanalyzable": r"\bredirect target\b[^\n]{0,120}\bunanalyzable\b",
        "blocked_guard": r"\bcommand substitution.*blocked\b|\bBlocked:\s*(?:sleep|hard delete)\b",
        "shell_syntax_block": (
            r"\b(?:syntax error|unexpected eof|unexpected token|unterminated quot\w+|bad substitution|shell parser)\b"
            r"|\b(?:ba|z)sh:.*parse error\b"
        ),
    },
    "permission_denied": {
        "auto_mode_denial": r"denied by (?:the )?(?:Claude Code )?auto.?mode|auto.?mode cannot determine",
        "approval_required": r"\b(?:requires?|needs?) approval\b",
        "permission_denied": (
            r"Permission for this action was denied"
            r"|\b(?:permission denied|eacces|eperm|operation not permitted|user rejected|rejected by user|"
            r"read-only file system|approval.*denied|sandbox.*blocked)\b"
        ),
    },
    "edit_conflict": {
        "edit_unread_file": r"\bfile has not been read\b",
        "edit_stale_file": r"\bhas been modified since read\b",
        "edit_match_failed": r"\b(?:string to replace not found|multiple occurrences|hunk failed)\b",
    },
    "invalid_tool_args": {
        "invalid_tool_args": r"\b(?:InputValidationError|invalid (?:arguments|parameters|input|json)|missing required|schema validation|unknown tool)\b",
    },
}
BLOCK_PATTERNS = {
    category: {reason: re.compile(pattern, re.IGNORECASE) for reason, pattern in patterns.items()}
    for category, patterns in BLOCK_PATTERNS.items()
}
OTHER_PATTERNS = {
    "timeout": r"\b(?:timed out|timeout exceeded|deadline exceeded|etimedout)\b",
    "file_not_found": r"\b(?:no such file or directory|enoent|file does not exist|path not found|cannot find path)\b",
    "network_or_api_error": r"\bHTTP\s+(?:429|502|503|504)\b|\b(?:rate.?limit(?:ed|ing)?|overloaded_error|connection refused|econnrefused|network error|api error|dns lookup failed)\b",
}
OTHER_PATTERNS = {key: re.compile(pattern, re.IGNORECASE) for key, pattern in OTHER_PATTERNS.items()}
EXIT_CODE = re.compile(
    r"^\s*(?:(?:process|command)\s+)?exit(?:ed)?(?:\s+with)?\s+(?:code|status)\s*[:=]?\s*(-?\d{1,12})\b",
    re.IGNORECASE | re.MULTILINE,
)
FAILURE_HEAD = re.compile(
    r"^(?:error\s*:|script failed\b|failed to\b|command failed\b|InputValidationError\s*:)",
    re.IGNORECASE,
)
OVERSIZED_RESULT = re.compile(r"^Error:\s*result\b[^\n]*\bexceeds\b", re.IGNORECASE)
XML_WRAPPERS = re.compile(r"^\s*(?:</?[\w.-]+(?:\s+[^<>]*)?>\s*)+")
WRAPPED_FAILURE = re.compile(r"^\s*<tool_use_error(?:[>\s])", re.IGNORECASE)
POLL_TIMEOUT = re.compile(r"\b(?:timed?[_ -]?out|timeout|deadline exceeded)\b", re.IGNORECASE)
CODE_MODE_HEADER = re.compile(
    r"Script (?:completed|failed|running with cell ID [^\r\n]+)\r?\n"
    r"Wall time [0-9.]+ seconds\r?\nOutput:\s*"
)
TRUNCATED_PREFIX = re.compile(
    r"^\s*Warning:\s*truncated\s+output[^\r\n]*(?:\r?\nTotal output lines:\s*\d+)?\s*",
    re.IGNORECASE,
)


def _process_exit_counts(value: object) -> tuple[int, int]:
    if not isinstance(value, str):
        return 0, 0
    raw = TRUNCATED_PREFIX.sub("", value, count=1).lstrip()
    if not raw.startswith(("{", "[")):
        return 0, 0
    try:
        pending = [json.loads(raw)]
    except (ValueError, RecursionError):
        pending = []
        decoder = json.JSONDecoder()
        idx = 0
        length = len(raw)
        while idx < length:
            while idx < length and raw[idx] in " \t\r\n,":
                idx += 1
            if idx >= length:
                break
            if raw[idx] in "[]":
                if raw[idx] == "[":
                    try:
                        item, idx = decoder.raw_decode(raw, idx)
                        pending.append(item)
                        continue
                    except (ValueError, RecursionError):
                        pass
                idx += 1
                continue
            if raw[idx] != "{":
                break
            try:
                item, idx = decoder.raw_decode(raw, idx)
            except (ValueError, RecursionError):
                break
            pending.append(item)
    count, nonzero = 0, 0
    while pending:
        receipt = pending.pop()
        if (isinstance(receipt, dict) and type(receipt.get("exit_code")) is int
                and isinstance(receipt.get("chunk_id"), str)
                and type(receipt.get("wall_time_seconds")) in (int, float)
                and type(receipt.get("original_token_count")) is int
                and isinstance(receipt.get("output"), str)):
            count += 1
            nonzero += receipt["exit_code"] != 0
        elif isinstance(receipt, list):
            pending.extend(receipt)
        elif isinstance(receipt, dict):
            pending.extend(receipt.values())
    return count, nonzero


def code_mode_receipts(output: object) -> tuple[int, list] | None:
    """Separate Codex code-mode process receipts from wrapper diagnostics."""
    if not isinstance(output, list) or not output or not isinstance(output[0], dict):
        return None
    header = output[0].get("text")
    if not isinstance(header, str) or not CODE_MODE_HEADER.fullmatch(header):
        return None
    nonzero = 0
    diagnostics = [output[0]]
    for block in output[1:]:
        if isinstance(block, dict) and block.get("type") in ("input_text", "output_text", "text"):
            count, exits = _process_exit_counts(block.get("text"))
            if count:
                nonzero += exits
                continue
        diagnostics.append(block)
    return nonzero, diagnostics


def _diagnostic(text: str) -> str:
    lines = (XML_WRAPPERS.sub("", line).strip() for line in text[:4000].splitlines())
    return "\n".join([line for line in lines if line][:12])


def _block_reason(diagnostic: str, category: str) -> str | None:
    return next((reason for reason, pattern in BLOCK_PATTERNS.get(category, {}).items()
                 if pattern.search(diagnostic)), None)


def block_reason(text: str, category: str | None) -> str | None:
    return _block_reason(_diagnostic(text), category) if category in FRICTION else None


def classify_error(text: str, tool: str = "unknown") -> str:
    diagnostic = _diagnostic(text)
    for category in BLOCK_PATTERNS:
        if _block_reason(diagnostic, category):
            return category
    for category, pattern in OTHER_PATTERNS.items():
        if pattern.search(diagnostic):
            return category
    if tool in COMMAND_TOOLS or EXIT_CODE.search(diagnostic) or diagnostic.lower().startswith("script failed"):
        return "command_exit_nonzero"
    return "other_tool_error"


def tool_outcome(output: object, text: str, tool: str, *, failed: bool = False) -> str | None:
    """Use explicit result metadata before inspecting a bounded error message."""
    text = text[:4000]
    if tool in WAIT_TOOLS and isinstance(output, str) and text.lstrip().startswith("{"):
        try:
            output = json.loads(text)
        except (ValueError, RecursionError):
            pass
    if isinstance(output, dict):
        code = output.get("exit_code", output.get("exitCode"))
        if isinstance(code, str) and re.fullmatch(r"-?\d{1,12}", code):
            code = int(code)
        status = output.get("status")
        status = status.upper() if isinstance(status, str) else ""
        error = output.get("error") or output.get("stderr")
        if isinstance(error, dict):
            error = error.get("message") or error.get("type")
        detail = error if isinstance(error, str) else output.get("message")
        message = detail if isinstance(detail, str) else text
        hard_failure = (
            failed or output.get("is_error") is True or output.get("failed") is True
            or type(code) is int and code != 0
        )
        failure_status = status in FAILURE_STATUSES
        timed_out = output.get("timed_out") is True or bool(POLL_TIMEOUT.search(status))
        if tool in WAIT_TOOLS and not hard_failure:
            if isinstance(detail, str) and detail and (error or timed_out or failure_status):
                category = classify_error(detail, tool)
                if category in FRICTION or not POLL_TIMEOUT.search(detail[:4000]):
                    return category
                return None
            if timed_out:
                return None
        if hard_failure or timed_out or failure_status or output.get("error"):
            category = classify_error(message, tool)
            if timed_out and category not in FRICTION:
                return "timeout"
            if category == "other_tool_error":
                if tool in WAIT_TOOLS and POLL_TIMEOUT.search(message[:4000]):
                    return "timeout"
                if type(code) is int and code:
                    return "command_exit_nonzero"
            return category
        success = output.get("is_error") is False or status in ("OK", "SUCCESS", "SUCCEEDED")
        if (type(code) is int and code == 0) or success or tool in WAIT_TOOLS:
            return None
        if output.get("type") == "tool_result" and OVERSIZED_RESULT.match(_diagnostic(text)):
            return None

    # Codex includes the actual exit status in the wrapper, before Output:.
    header = re.split(r"^\s*(?:Final output|Output):", text, maxsplit=1, flags=re.MULTILINE)[0]
    match = EXIT_CODE.search(header) if tool in COMMAND_TOOLS else EXIT_CODE.match(header)
    if match and not failed and not int(match[1]):
        return None
    if match or failed or WRAPPED_FAILURE.match(text) or FAILURE_HEAD.match(_diagnostic(text)):
        return classify_error(text, tool)
    return None
