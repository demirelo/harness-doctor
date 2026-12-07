"""Count user-level configuration and compare anonymous usage labels."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from .adapters.base import config_root, mapping, objects, remote_path
from .adapters.codex import MCP_UNATTRIBUTED
from .models import CollectedData
from .privacy import LocalLabels, mcp_server_label, pseudonymize


TOML_KEY = r"""(?:[A-Za-z0-9_-]+|"(?:(?:\\.)|[^"\\])*"|'[^']*')"""
MCP_HEADER = re.compile(rf"^\s*\[\s*mcp_servers\s*\.\s*({TOML_KEY})(?=\s*[.\]])")
HOOK_HEADER = re.compile(rf"^\s*\[\[\s*hooks\s*\.\s*{TOML_KEY}\s*\.\s*hooks\s*\]\]")
DESCRIPTION = re.compile(r"^description\s*:\s*(.*)$")
NAME = re.compile(r"^name\s*:\s*(.*)$")


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError):
        return None


def _json(path: Path, fallback: Path | None = None) -> dict | None:
    text = _read(path)
    if text is None:
        return None
    if not text.strip():
        return _json(fallback) if fallback is not None else {}
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except (ValueError, RecursionError):
        return None


def _count(count: int | None) -> dict:
    return {"status": "unknown" if count is None else "known", "count": count}


def _command_hook(entry: dict) -> bool:
    # Prompt-type hooks run no shell command, so a dispatcher cannot absorb them.
    return entry.get("type", "command") == "command" or "command" in entry


def _hooks(config: dict) -> int:
    return sum(
        sum(map(_command_hook, objects(group.get("hooks")))) if "hooks" in group else int("command" in group)
        for groups in mapping(config.get("hooks")).values() for group in objects(groups)
    )


def _antigravity_hooks(config: dict) -> int:
    if "hooks" in config:
        return _hooks(config)
    # The dedicated file can hold event lists under a top-level hook group.
    return _hooks({"hooks": config}) + sum(_hooks({"hooks": group}) for group in config.values()
                                          if isinstance(group, dict))


def _description_tokens(path: Path) -> int:
    value = None
    collecting = False
    continuation = []
    with path.open("rb") as stream:
        if stream.readline().strip() != b"---":
            return 0
        for raw in stream:
            if raw.rstrip(b"\r\n") in (b"---", b"..."):
                break
            if value is None and (match := DESCRIPTION.match(raw.decode("utf-8"))):
                value = match[1].strip()
                collecting = True
            elif collecting and (raw[:1].isspace() or not raw.strip()):
                continuation.append(raw.decode("utf-8").strip())
            else:
                collecting = False
        else:
            return 0
    if value is None:
        return 0
    if re.fullmatch(r"[|>](?:[+-]|[1-9]){0,2}(?:\s+#.*)?", value):
        joiner = "\n" if value.startswith("|") else " "
        return len(joiner.join(continuation).strip()) // 4
    value = " ".join([value, *continuation]).strip()
    if value.startswith('"') and value.endswith('"'):
        try:
            value = json.loads(value)
        except ValueError:
            value = value[1:-1]
    elif value.startswith("'") and value.endswith("'"):
        value = value[1:-1].replace("''", "'")
    else:
        value = re.split(r"\s+#", value, maxsplit=1)[0]
    return len(value) // 4


def _frontmatter_name(path: Path) -> str | None:
    with path.open("rb") as stream:
        if stream.readline().strip() != b"---":
            return None
        for raw in stream:
            if raw.rstrip(b"\r\n") in (b"---", b"..."):
                return None
            if match := NAME.match(raw.decode("utf-8")):
                value = re.split(r"\s+#", match[1].strip(), maxsplit=1)[0].strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                return value or None
    return None


def _skill_files(roots: list[Path]):
    for root in roots:
        try:
            for child in root.iterdir():
                yield child / "SKILL.md", child.name
        except FileNotFoundError:
            continue


def _skills(files, salt: str, excluded: set[Path]) -> tuple[dict, dict[Path, set[str]], set[str]]:
    found = {}
    names = set()
    tokens = 0
    known = readable_descriptions = True
    try:
        for path, name in files:
            try:
                path = path.resolve(strict=True)
                if path in excluded or not path.is_file():
                    continue
            except (FileNotFoundError, NotADirectoryError):
                continue
            except (OSError, RuntimeError):
                known = False
                continue
            names.add(name)
            if path not in found:
                try:
                    tokens += _description_tokens(path)
                except (OSError, UnicodeError):
                    readable_descriptions = False
                found[path] = set()
            found[path].add(pseudonymize("skill", name, salt, 12))
            try:
                alias = _frontmatter_name(path)
            except (OSError, UnicodeError):
                alias = None
            if alias:
                namespace, colon, _ = name.rpartition(":")
                found[path].add(pseudonymize("skill", f"{namespace}{colon}{alias}", salt, 12))
    except OSError:
        known = False
    count = len(found)
    tokens_known = known and readable_descriptions
    return {
        **_count(count if known else None),
        "description_tokens_estimate": tokens if tokens_known else None,
        "avg_description_tokens_estimate": round(tokens / count, 1) if count and tokens_known else None,
    }, found, names


def _claude_plugins(root: Path, settings: dict | None = None) -> tuple[list[tuple[Path, str]], set[str] | None, bool]:
    registry = _json(root / "installed_plugins.json")
    installs = mapping((registry or {}).get("plugins"))
    enabled = settings.get("enabledPlugins") if isinstance(settings, dict) else None
    active_only = isinstance(enabled, dict) and bool(installs)
    roots = {}
    for identity, entries in installs.items():
        if active_only and enabled.get(identity) is not True:
            continue
        for entry in objects(entries):
            path = entry.get("installPath")
            if isinstance(path, str) and not remote_path(path) and Path(path).is_absolute():
                roots[Path(path)] = identity.partition("@")[0]
    # The registry identifies installed copies when the cache has several versions.
    if not roots and not active_only:
        roots[root] = ""
    skill_files = []
    servers = set()
    servers_known = registry is not None

    def check_directory(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            raise error

    try:
        for base, namespace in sorted(roots.items()):
            for directory, _, filenames in os.walk(base, onerror=check_directory):
                path = Path(directory)
                if "SKILL.md" in filenames and ("skills" in path.relative_to(base).parts or base.name == "skills"):
                    prefix = f"{namespace}:" if namespace else ""
                    skill_files.append((path / "SKILL.md", f"{prefix}{path.name}"))
                if ".mcp.json" in filenames:
                    config = _json(path / ".mcp.json")
                    if config is None:
                        servers_known = False
                    else:
                        servers.update(mapping(config.get("mcpServers", config)))
    except OSError:
        return skill_files, None, False
    return skill_files, servers if servers_known else None, True


def _claude_servers(configs: tuple, projects: set[Path], plugin_servers: set[str] | None) -> set[str] | None:
    if plugin_servers is None or any(config is None for config in configs):
        return None
    settings, user_config = configs
    servers = mapping(settings.get("mcpServers")).keys() | mapping(user_config.get("mcpServers")).keys() | plugin_servers
    registered = mapping(user_config.get("projects"))
    for path in sorted(projects):
        if remote_path(path):
            continue
        config = _json(path / ".mcp.json")
        if config is None:
            return None
        servers.update(mapping(config.get("mcpServers")))
        servers.update(mapping(mapping(registered.get(str(path))).get("mcpServers")))
    return servers


def _no_calls(labels: list[set[str]] | None, seen: set[str] | None) -> dict:
    if labels is None or seen is None:
        return {"status": "unknown", "count": None}
    return {"status": "no_calls_observed", "count": sum(not (aliases & seen) for aliases in labels)}


def _rules(path: Path, max_rule_lines: int) -> dict:
    text = _read(path)
    if text is None:
        return {**_count(None), "lines": None, "tokens_estimate": None, "lines_over_budget": None}
    lines = len(text.splitlines())
    return {**_count(int(bool(text) or path.is_file())), "lines": lines,
            "tokens_estimate": (len(text) + 3) // 4, "lines_over_budget": max(0, lines - max_rule_lines)}


def _calls(data: CollectedData, provider: str) -> set[str] | None:
    coverage = data.coverage[provider]
    if (coverage.status != "observed" or not coverage.files_scanned or
            coverage.unreadable_files or coverage.parse_warnings or coverage.invalid_timestamps):
        return None
    return {event.label for (name, _), session in data.sessions.items()
            if name == provider for event in session.usage}


def cold_start_inventory(
    providers: list[str], max_rule_lines: int, data: CollectedData, salt: str,
    *, duration_hours: float = 168, cold_p50: dict | None = None, labels: LocalLabels | None = None,
) -> dict:
    home = Path.home()
    shared, shared_paths, shared_names = _skills(_skill_files([home / ".agents" / "skills"]), salt, set())
    claude = config_root("CLAUDE_CONFIG_DIR", "~/.claude")
    codex = config_root("CODEX_HOME", "~/.codex")
    gemini = home / ".gemini"
    results = {}
    for provider in providers:
        if provider == "claude-code":
            settings = _json(claude / "settings.json")
            user_config = _json(claude / ".claude.json" if claude != home / ".claude" else home / ".claude.json")
            projects = {session.project_path for (name, _), session in data.sessions.items()
                        if name == provider and session.project_path is not None}
            plugin_files, plugin_servers, plugin_known = _claude_plugins(claude / "plugins", settings)
            servers = _claude_servers((settings, user_config), projects, plugin_servers)
            hooks = _hooks(settings) if settings is not None else None
            skill_roots, rules_path = [claude / "skills"], claude / "CLAUDE.md"
        elif provider == "codex":
            config = _read(codex / "config.toml")
            lines = config.splitlines() if config is not None else []
            servers = None if config is None else {
                match[1].strip("\"'") for line in lines if (match := MCP_HEADER.match(line))
            }
            hook_config = _json(codex / "hooks.json")
            hooks = None if hook_config is None or config is None else (
                _hooks(hook_config) + sum(bool(HOOK_HEADER.match(line)) for line in lines)
            )
            skill_roots, rules_path = [codex / "skills"], codex / "AGENTS.md"
        else:
            legacy = gemini / "settings.json"
            settings = _json(gemini / "antigravity" / "mcp_config.json", legacy)
            servers = None if settings is None else mapping(settings.get("mcpServers")).keys()
            hook_config = _json(gemini / "config" / "hooks.json", legacy)
            hooks = _antigravity_hooks(hook_config) if hook_config is not None else None
            skill_roots, rules_path = [gemini / "skills", gemini / "config" / "skills"], gemini / "GEMINI.md"
        seen = _calls(data, provider)
        configured = {mcp_server_label(name, salt) for name in servers} if servers is not None else None
        observed = {event.label for (name, _), session in data.sessions.items() if name == provider
                    for event in session.usage if event.label.startswith("mcp_srv_")}
        mcp = _count(len(servers) if servers is not None else None)
        mcp_seen = seen if seen is not None and MCP_UNATTRIBUTED not in seen else None
        unambiguous = configured is not None and len(configured) == len(servers)
        mcp["usage"] = _no_calls([{label} for label in configured] if unambiguous else None, mcp_seen)
        mcp["observed_in_window"] = _count(len(observed) if observed or mcp_seen is not None else None)

        skills, paths, names = _skills(_skill_files(skill_roots), salt, set(shared_paths))
        skill_calls = seen if provider == "claude-code" and seen is not None and "skill_unknown" not in seen else None
        results[provider] = {"rules": _rules(rules_path, max_rule_lines), "mcp": mcp,
                             "skills": skills, "hooks": _count(hooks)}
        skill_sets = [(skills, paths)]
        plugin_names = set()
        if provider == "claude-code":
            plugins, plugin_paths, plugin_names = _skills(plugin_files, salt, set(shared_paths) | set(paths))
            if not plugin_known:
                plugins.update(_count(None), description_tokens_estimate=None, avg_description_tokens_estimate=None)
            results[provider]["plugin_skills"] = plugins
            skill_sets.append((plugins, plugin_paths))
        description_tokens = (shared["description_tokens_estimate"] or 0) + sum(
            group["description_tokens_estimate"] or 0 for group, _ in skill_sets
        )
        median = (cold_p50 or {}).get(provider)
        show_skill_usage = duration_hours >= 168 or bool(median and description_tokens > median * .10)
        for group, aliases in skill_sets:
            usage = _no_calls(list(aliases.values()) if group["status"] == "known" else None, skill_calls)
            group["usage"] = usage if show_skill_usage or usage["status"] == "unknown" else {
                "status": "short_window", "count": None,
            }
        if labels is not None:
            label_groups = {"skills": names, "plugin_skills": plugin_names, "mcp": servers or ()}
            labels.inventory[provider] = {
                key: sorted({safe for name in names if (safe := labels.name(name))})
                for key, names in label_groups.items()
            }
            labels.inventory[provider]["observed_in_window"] = sorted(
                labels.servers[name] for name in observed if name in labels.servers
            )
    shared["usage"] = _no_calls(None, None)
    if labels is not None:
        labels.inventory["shared"] = {"skills": sorted({safe for name in shared_names if (safe := labels.name(name))})}
    scope = "user + plugins" if "claude-code" in providers else "user-level only"
    return {"scope": scope, "max_rule_lines": max_rule_lines, "shared_skills": shared, "by_provider": results}
