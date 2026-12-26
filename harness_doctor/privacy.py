"""State and output-label handling for the offline runtime."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import tempfile
from pathlib import Path
from dataclasses import dataclass, field

from . import SCHEMA_VERSION

THRESHOLDS_SCHEMA = "harness-doctor.thresholds/1"
PUBLIC_PLANS = frozenset({"free", "plus", "pro", "max", "team", "enterprise", "edu", "go"})


PUBLIC_MODEL = re.compile(
    r"(?:claude-(?:opus|sonnet|haiku|fable|mythos)-\d{1,2}(?:[.-]\d{1,2})?"
    r"|gpt-\d{1,2}(?:\.\d{1,2})?(?:-(?:astra|sol|luna|terra|codex|mini|nano|turbo|pro|preview)){0,2}"
    r"(?:-(?:high|medium|low))?"
    r"|o[1-4](?:-(?:mini|pro|preview))?(?:-(?:high|medium|low))?"
    r"|gemini-\d{1,2}(?:\.\d{1,2})?(?:-(?:pro|flash|ultra|neon|carbon|hydrogen|lite|preview|exp)){0,2}"
    r"(?:-(?:high|medium|low))?"
    r"|codex-(?:mini|latest|\d{1,2}(?:[.-]\d{1,2})?))(?:-20\d{6})?",
    re.IGNORECASE | re.ASCII,
)
SNAPSHOT_PRIVACY = {
    "mode": "strict",
    "contains_raw_prompts": False,
    "contains_raw_paths": False,
    "contains_raw_commands": False,
    "identifier_scheme": "salted_hmac_sha256",
}
TOOLS = frozenset("""
Bash Read Edit Write MultiEdit Glob Grep WebFetch WebSearch NotebookEdit TodoWrite Task Agent Skill LS
exec shell exec_command apply_patch wait update_plan run_command read_file write_file edit_file
search_web list_resources read_resource ask_question update_steps invoke_subagent send_message
manage_task schedule
ArtifactData js ToolSearch Monitor wait_agent spawn_agent AskUserQuestion ExitPlanMode TaskStop
CronCreate CronDelete CronList EnterPlanMode EnterWorktree ExitWorktree ListMcpResourcesTool
ReadMcpResourceTool NotebookRead TodoRead SendMessage
""".split())
HOOK_EVENTS = frozenset("""
PreToolUse PostToolUse PostToolUseFailure PermissionRequest UserPromptSubmit Notification
Stop SubagentStart SubagentStop SessionStart SessionEnd PreCompact PostCompact Setup
TeammateIdle TaskCompleted ConfigChange WorktreeCreate WorktreeRemove InstructionsLoaded
""".split())


def state_dir() -> Path:
    if home := os.environ.get("HARNESS_DOCTOR_HOME"):
        return Path(home).expanduser()
    if xdg := os.environ.get("XDG_STATE_HOME"):
        return Path(xdg).expanduser() / "harness-doctor"
    return Path.home() / ".local" / "state" / "harness-doctor"


class SaltError(ValueError):
    pass


class SnapshotTargetError(ValueError):
    pass


def _read_salt(path: Path) -> str:
    value = path.read_text(encoding="ascii").strip()
    if re.fullmatch(r"[a-f0-9]{32}", value):
        return value
    raise SaltError("Invalid saved salt.")


def run_salt(*, persist: bool = False) -> str:
    for name in ("HARNESS_DOCTOR_SALT", "HARNESS_TELEMETRY_SALT"):
        value = os.environ.get(name, "").strip()
        if value:
            if len(value) < 16:
                raise SaltError("The salt override must have at least 16 characters.")
            return value
    path = state_dir() / "salt"
    try:
        return _read_salt(path)
    except FileNotFoundError:
        pass
    salt = secrets.token_hex(16)
    if not persist:
        return salt
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.parent / f".salt-{secrets.token_hex(16)}"
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
            stream.write(salt)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        temporary.unlink(missing_ok=True)
    return _read_salt(path)


def pseudonymize(prefix: str, value: object, salt: str, length: int = 8) -> str:
    key = salt.encode("utf-8", errors="surrogatepass")
    message = f"{prefix}:{value}".encode("utf-8", errors="surrogatepass")
    return f"{prefix}_{hmac.new(key, message, hashlib.sha256).hexdigest()[:length]}"


def model_label(value: object, salt: str) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, str) and PUBLIC_MODEL.fullmatch(value) and (not salt or salt.lower() not in value.lower()):
        return value.lower()
    return pseudonymize("model", value, salt)


def plan_label(value: object) -> str | None:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in PUBLIC_PLANS:
            return lowered
    return None


def mcp_server_label(server: str, salt: str) -> str:
    return pseudonymize("mcp_srv", server.lower().replace("-", "_"), salt, 6)


def mcp_server(value: object) -> str | None:
    if isinstance(value, str):
        if value.lower().startswith("mcp__"):
            server, separator, tool = value[5:].partition("__")
        elif value.lower().startswith("mcp_"):
            server, separator, tool = value[4:].partition("_")
        else:
            return None
        if server and separator and tool:
            return server
    return None


def local_path(path: Path, salt: str) -> str | None:
    try:
        text = f"~/{path.relative_to(Path.home()).as_posix()}"
    except ValueError:
        text = path.as_posix()
    if salt and salt in text:
        return None
    return "".join(char if char.isprintable() else "?" for char in text)


@dataclass(slots=True)
class LocalLabels:
    """Display metadata kept outside the exportable snapshot."""
    salt: str
    sessions: dict[str, dict[str, str]] = field(default_factory=dict)
    projects: dict[str, str] = field(default_factory=dict)
    servers: dict[str, str] = field(default_factory=dict)
    inventory: dict[str, dict[str, list[str]]] = field(default_factory=dict)

    def name(self, value: object) -> str | None:
        if (isinstance(value, str) and (not self.salt or self.salt not in value)
                and re.fullmatch(r"[A-Za-z0-9_.:@/+ -]{1,120}", value)):
            return value
        return None

    def server(self, value: str) -> None:
        if name := self.name(value):
            self.servers[mcp_server_label(value, self.salt)] = name


def tool_label(value: object, salt: str) -> str:
    if not value:
        return "unknown"
    if isinstance(value, str):
        if value in TOOLS:
            return value
        if server := mcp_server(value):
            return mcp_server_label(server, salt)
    return pseudonymize("tool", value, salt)


def hook_label(value: object, salt: str) -> str:
    if not value:
        return "unknown"
    if not isinstance(value, str):
        return pseudonymize("hook", value, salt)
    return ":".join(
        part if part in HOOK_EVENTS or part in TOOLS else pseudonymize("hook", part, salt)
        for part in value.split(":", 3)
    )


HTML_REPORT_MARKER = "<!-- harness-doctor-html-report:v1 -->"


def _is_snapshot_file(target: Path) -> bool:
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError):
        return False
    return (
        isinstance(document, dict)
        and document.get("schema_version") in ("0.2", SCHEMA_VERSION)
        and isinstance(privacy := document.get("privacy"), dict)
        and privacy.get("mode") == "strict"
        and privacy.get("identifier_scheme") in ("salted_hmac_sha256", "sha256_prefix_10")
        and not any(privacy.get(key) is not False for key in SNAPSHOT_PRIVACY if key.startswith("contains_"))
        and isinstance(window := document.get("window"), dict)
        and all(isinstance(window.get(key), str) for key in ("since_utc", "until_utc"))
        and isinstance(document.get("overall"), dict)
        and isinstance(document.get("by_provider"), dict)
    )


def _is_html_report_file(target: Path) -> bool:
    try:
        with target.open("rb") as stream:
            head = stream.read(256)
    except OSError:
        return False
    stripped = head.lstrip()
    marker = HTML_REPORT_MARKER.encode("ascii")
    return stripped.startswith(marker) or (
        stripped.lower().startswith(b"<!doctype html>") and marker in stripped
    )


def _is_thresholds_file(target: Path) -> bool:
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError):
        return False
    return isinstance(document, dict) and document.get("schema") == THRESHOLDS_SCHEMA and document.get("mode") == "strict"


def _publish_to_target(temporary: Path, target: Path, validator, refusal_message: str) -> None:
    refusal = SnapshotTargetError(refusal_message)
    try:
        os.link(temporary, target)
        return
    except FileExistsError:
        pass
    except OSError as link_error:
        try:
            target.lstat()
        except OSError:
            raise link_error from None
    try:
        original = target.lstat()
        if not stat.S_ISREG(original.st_mode) or not validator(target):
            raise refusal
        current = target.lstat()
    except OSError:
        raise refusal from None
    if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns) != (
        original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns, original.st_ctime_ns
    ):
        raise refusal
    os.replace(temporary, target)


def _write_private_temp(directory: Path, prefix: str, content: str | dict, publish) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, filename = tempfile.mkstemp(dir=directory, prefix=prefix)
    temporary = Path(filename)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            if isinstance(content, str):
                stream.write(content)
            else:
                # Stream large snapshots into the private staging file, before publication.
                json.dump(content, stream, indent=2, allow_nan=False)
                stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        publish(temporary)
    finally:
        temporary.unlink(missing_ok=True)


def write_snapshot(content: str | dict, target: Path | None, stem: str) -> None:
    """Write a private 0600 JSON snapshot, refusing unrelated existing targets."""
    directory = target.parent if target is not None else state_dir() / "snapshots"

    def publish(temporary: Path) -> None:
        if target is not None:
            _publish_to_target(
                temporary,
                target,
                _is_snapshot_file,
                "Choose a new --save path or a saved Harness Doctor snapshot.",
            )
            return
        # Reserve each candidate with a separate exclusive claim so no empty
        # snapshot is visible and simultaneous saves cannot replace each other.
        while True:
            candidate = directory / f"{stem}-{secrets.token_hex(3)}.json"
            claim = candidate.with_suffix(".claim")
            try:
                claim.mkdir(mode=0o700)
            except FileExistsError:
                continue
            try:
                if not candidate.exists():
                    os.replace(temporary, candidate)
                    return
            finally:
                claim.rmdir()

    _write_private_temp(directory, ".snapshot-", content, publish)


def write_html_report(content: str, target: Path) -> None:
    """Write a private 0600 HTML report, refusing unrelated existing targets."""
    _write_private_temp(
        target.parent,
        ".report-",
        content,
        lambda temporary: _publish_to_target(
            temporary,
            target,
            _is_html_report_file,
            "Choose a new --html path or an existing Harness Doctor HTML report.",
        ),
    )


def write_thresholds(content: str, target: Path) -> None:
    """Write a private 0600 thresholds config file, refusing unrelated existing targets."""
    _write_private_temp(
        target.parent,
        ".thresholds-",
        content,
        lambda temporary: _publish_to_target(
            temporary,
            target,
            _is_thresholds_file,
            "Choose a new --thresholds path or an existing Harness Doctor thresholds file.",
        ),
    )
