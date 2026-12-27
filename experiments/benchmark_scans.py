"""Compare trusted local checkouts with identical, synthetic, isolated CLI inputs."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time


END = 1_767_225_600  # 2026-01-01 UTC
COMMON = ["--window", "7d", "--until", "2026-01-01T00:00:00Z", "--json"]
COMMANDS = {
    "doctor": ["doctor", "--errors"],
    "sessions": ["sessions", "--sort", "context_share", "--limit", "10"],
    "save": ["doctor", "--errors", "--save", "synthetic.snapshot.json"],
}
# Counts of Claude, Codex and Antigravity files, then responses per file.
CASES = {
    "small": (2, 2, 1, 6),
    "mixed": (214, 138, 3, (17, 47, 46)),
    "short": (1800, 1140, 60, 3),
    "long": (0, 1, 0, 6000),
    "delayed": (0, 1, 0, 6000),
    "primary": (0, 1, 0, 6000),
    "grouped": (0, 1, 0, 6000),
    "repeated": (0, 1, 0, 6000),
}


def records(provider, session, project, count, case):
    """One completed tool per response. Mix successes, failures, subagents and quota."""
    start = END - (session % 7 + 1) * 86400 + 300
    sub = session % 5 == 1
    if provider == "codex":
        yield {"timestamp": start, "type": "session_meta", "payload": {
            "id": str(session), "cwd": project, "model": "gpt-5", "is_root": not sub}}
    delayed = []
    total = 0
    for n in range(count):
        ts = start + n * 5 + 1
        cid = f"synthetic-{session}-{n}"
        tokens = 5000 + session * 31 + n * 13
        failed = (n + session) % 29 == 0
        output = "Permission denied" if failed else "synthetic line of tool output\n" * 16
        if provider == "claude":
            yield {"timestamp": ts, "type": "assistant", "sessionId": str(session), "cwd": project,
                   "isSidechain": sub, "message": {
                       "id": cid, "model": "claude-opus-4-6",
                       "usage": {"input_tokens": 100, "cache_read_input_tokens": tokens, "output_tokens": 73},
                       "content": [{"type": "tool_use", "name": "Bash", "id": cid,
                                    "input": {"command": "git status"}}]}}
            yield {"timestamp": ts + .1, "type": "user", "isSidechain": sub, "message": {"content": [
                {"type": "tool_result", "tool_use_id": cid, "content": output, "is_error": failed}]}}
        elif provider == "codex":
            yield {"timestamp": ts, "type": "response_item", "payload": {
                "type": "function_call", "call_id": cid, "name": "exec_command",
                "arguments": '{"cmd":"git status"}'}}
            yield {"timestamp": ts + .2, "type": "response_item", "payload": {
                "type": "function_call_output", "call_id": cid,
                "output": f"Process exited with code {int(failed)}\nOutput:\n{output}"}}
            turn = "loop" if case in ("long", "delayed", "repeated") else f"turn-{n // 5}"
            if case == "primary":
                turn = f"turn-{n}"
            elif case == "repeated":
                tokens = 50_000
            usage = {"input_tokens": tokens, "cached_input_tokens": tokens - 100, "output_tokens": 73}
            total += tokens + 73
            yield {"timestamp": ts + .3, "type": "token_usage_record", "payload": {
                "turn_id": turn, "response_id": cid, "usage": usage,
                "thread_token_usage": {"total_tokens": total}}}
            if case in ("primary", "grouped"):
                continue
            fallback = {"timestamp": ts + .4, "type": "event_msg", "payload": {
                "type": "token_count", "turn_id": turn,
                "info": {"last_token_usage": usage, "total_token_usage": {"total_tokens": total}},
                "rate_limits": {"primary": {"used_percent": n % 90, "window_minutes": 300}}}}
            if case in ("delayed", "repeated"):
                fallback["timestamp"] += count * 5
                delayed.append(fallback)
            else:
                yield fallback
        else:
            yield {"created_at": ts, "type": "PLANNER_RESPONSE", "model": "gemini-3-pro",
                   "input_tokens": tokens, "output_tokens": 73, "tool_calls": [{"name": "run_command"}]}
            yield {"created_at": ts + .3, "type": "TOOL_RESULT", "status": "FAILED" if failed else "OK",
                   "content": output}
    yield from delayed


def fixture(home, case):
    claude, codex, gemini, counts = CASES[case]
    counts = (counts,) * 3 if isinstance(counts, int) else counts
    size = responses = 0
    for provider, files, count in zip(("claude", "codex", "gemini"), (claude, codex, gemini), counts):
        responses += files * count
        for session in range(files):
            path = {"claude": home / ".claude/projects" / f"{session}.jsonl",
                    "codex": home / ".codex/sessions" / f"{session}.jsonl",
                    "gemini": home / ".gemini" / str(session) / "transcript.jsonl"}[provider]
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8") as stream:
                for record in records(provider, session, str(home / "synthetic-project"), count, case):
                    stream.write(json.dumps(record) + "\n")
            os.utime(path, (END, END))
            size += path.stat().st_size
    print(f"{case}  files={claude + codex + gemini}  responses={responses}  bytes={size}")
    return responses


def run(repo, home, case, command, responses):
    env = {"HOME": str(home), "USERPROFILE": str(home), "PATH": os.environ["PATH"],
           "HARNESS_DOCTOR_SALT": "synthetic-benchmark-only", "PYTHONHASHSEED": "0"}
    args = [sys.executable, str(repo / "scripts/harness-doctor"), *COMMANDS[command], *COMMON]
    if case in ("long", "delayed", "primary", "grouped", "repeated"):
        args.extend(["--providers", "codex"])
    snapshot = home / "synthetic.snapshot.json"
    with tempfile.TemporaryFile() as output:
        start = time.perf_counter()
        with subprocess.Popen(args, env=env, cwd=home, stdout=output) as process:
            _, status, usage = os.wait4(process.pid, 0)
            process.returncode = os.waitstatus_to_exitcode(status)
        elapsed = time.perf_counter() - start
        if process.returncode:
            raise RuntimeError(f"CLI returned {process.returncode}")
        output.seek(0)
        raw = output.read()
    report = json.loads(raw)
    if report["coverage_status"] != "observed":
        raise RuntimeError("incomplete synthetic input")
    if command != "sessions" and len(raw) >= 8000:
        raise RuntimeError("compact budget exceeded")
    if command != "sessions" and report["headline"]["completed_tool_calls"] != responses:
        raise RuntimeError("unexpected call count")
    if command == "sessions" and len(report["sessions"]) != min(sum(CASES[case][:3]), 10):
        raise RuntimeError("unexpected session count")
    digest = hashlib.sha256(raw)
    if command == "save":
        with snapshot.open("rb") as stream:
            for line in stream:
                if not line.startswith(b'  "generated_at":'):
                    digest.update(line)
        snapshot.unlink()
    mib = usage.ru_maxrss / (1024 ** 2 if sys.platform == "darwin" else 1024)
    return elapsed, mib, len(raw), digest.hexdigest(), usage.ru_utime + usage.ru_stime


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", nargs="+", type=Path)
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument("--command", choices=COMMANDS, action="append")
    parser.add_argument("--runs", type=int, default=3, choices=range(1, 11))
    args = parser.parse_args()
    if not hasattr(os, "wait4"):
        parser.error("peak RSS measurement needs a POSIX host with wait4")
    repos = [path.resolve() for path in args.checkout]
    if len(set(repos)) != len(repos):
        parser.error("provide each checkout only once")
    for case in args.case or CASES:
        with tempfile.TemporaryDirectory(prefix="doctor-bench-") as directory:
            home = Path(directory)
            responses = fixture(home, case)
            for command in args.command or ["doctor", "sessions"]:
                samples = {repo: [] for repo in repos}
                for n in range(args.runs):
                    for repo in (repos[n % len(repos):] + repos[:n % len(repos)]):
                        samples[repo].append(run(repo, home, case, command, responses))
                if len({row[3] for rows in samples.values() for row in rows}) != 1:
                    raise RuntimeError(f"output mismatch for {case} {command}")
                for repo, rows in samples.items():
                    wall, rss, sizes, _, cpu = zip(*rows)
                    print(f"  {command:8} {repo.name:18} {statistics.median(wall):.3f}s  "
                          f"{statistics.median(cpu):.3f}s CPU  {statistics.median(rss):.1f} MiB  stdout={sizes[0]} B  "
                          f"times={[round(t, 3) for t in wall]}", flush=True)


if __name__ == "__main__":
    main()
