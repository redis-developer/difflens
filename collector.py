"""Run registered Guardrails from an explicit policy checkout and combine their results."""

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MAX_REPORT_BYTES = 1024 * 1024
TIMEOUT_SECONDS = 300


def _unique_object(pairs):
    """Reject duplicate keys instead of silently replacing earlier values."""
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON key")
        obj[key] = value
    return obj


def _finite_number(raw):
    """Reject non-finite JSON numbers, including overflowing exponents."""
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("Expected a finite JSON number")
    return value


def parse_json(data):
    """Decode local and downloaded JSON with the same unambiguous rules."""
    if isinstance(data, bytes):
        data = data.decode("utf-8")
    return json.loads(
        data,
        object_pairs_hook=_unique_object,
        parse_float=_finite_number,
        parse_constant=_finite_number,
    )


def read_json(path):
    """Read a bounded UTF-8 JSON document with unique object keys."""
    path = Path(path)
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"Expected a regular file at {path.name}")
    with path.open("rb") as stream:
        data = stream.read(MAX_REPORT_BYTES + 1)
    if len(data) > MAX_REPORT_BYTES:
        raise ValueError(f"{path.name} exceeds the report size limit")
    return parse_json(data)


def load_registry(base):
    """Read the registration mapping from the selected policy revision."""
    base = Path(base).resolve()
    registry_path = base / ".github/guardrails.json"
    if registry_path.resolve() != registry_path:
        raise ValueError("Registry cannot be a symlink")
    registry = read_json(registry_path)
    if not isinstance(registry, dict) or not 1 <= len(registry) <= 32:
        raise ValueError("Register between one and 32 Guardrails")
    for name, command in registry.items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name):
            raise ValueError("Invalid registered Guardrail name")
        if not isinstance(command, str) or not command.strip():
            raise ValueError(f"Missing command for {name}")
        path = Path(command)
        target = base / path
        if (
            path.as_posix() != command
            or path.is_absolute()
            or ".." in path.parts
            or ".git" in path.parts
            or target.resolve() != target
            or not target.is_file()
            or not os.access(target, os.X_OK)
        ):
            raise ValueError(f"{name}: expected a regular executable within the policy checkout")
    return registry


def _validate_row(row):
    """Check result consistency and require one transition per entity and identity."""
    if not isinstance(row, dict) or set(row) != {"name", "result", "diff"}:
        raise ValueError("Invalid Guardrail result fields")
    name, result, diff = row["name"], row["result"], row["diff"]
    if not isinstance(name, str) or not isinstance(diff, list):
        raise ValueError("A result requires a name and a findings array")
    if result != ("needs_review" if diff else "pass"):
        raise ValueError(f"Collection failed or inconsistent result for {name}")

    findings = {}
    for change in diff:
        if not isinstance(change, dict) or set(change) != {
            "entity",
            "identity",
            "action",
            "before",
            "after",
        }:
            raise ValueError(f"Invalid finding fields for {name}")
        entity, identity, action = change["entity"], change["identity"], change["action"]
        if any(not isinstance(key, str) or not key.strip() for key in (entity, identity)):
            raise ValueError(f"Empty finding identity for {name}")
        before, after = change["before"], change["after"]
        valid = (
            (action == "add" and before is None and after is not None)
            or (action == "remove" and before is not None and after is None)
            or (
                action == "modify"
                and before is not None
                and after is not None
                and json.dumps(before, sort_keys=True) != json.dumps(after, sort_keys=True)
            )
        )
        if not valid or (entity, identity) in findings:
            raise ValueError(f"Invalid or duplicate {name} finding")
        findings[entity, identity] = change
    return {**row, "diff": [findings[key] for key in sorted(findings)]}


def validate_report(report, registry):
    """Verify every expected check succeeded exactly once; return canonical rows."""
    if (
        not isinstance(report, dict)
        or set(report) != {"checks"}
        or not isinstance(report["checks"], list)
    ):
        raise ValueError("Expected a report with one checks array")
    if len(json.dumps(report, allow_nan=False, separators=(",", ":")).encode()) > MAX_REPORT_BYTES:
        raise ValueError("Combined report exceeds the size limit")
    rows = {}
    for item in report["checks"]:
        row = _validate_row(item)
        name = row["name"]
        if name not in registry or name in rows:
            raise ValueError(f"Unexpected or duplicate Guardrail: {name}")
        rows[name] = row
    if not registry or rows.keys() != set(registry):
        raise ValueError("Missing registered Guardrail results")
    return {"checks": [rows[name] for name in sorted(rows)]}


def _copy_input(source, destination):
    """Keep repository links local to each adapter's private copy."""
    shutil.copytree(source, destination, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    for path in destination.rglob("*"):
        if path.is_symlink() and not path.resolve().is_relative_to(destination):
            raise ValueError("Symlink leaves its checkout")


def _self_tests(work, name, command, env):
    """Run client-provided tests only in the separate installation job."""
    test = (work / command).parent / "test"
    if Path(command).name == "run" and test.is_file():
        subprocess.run([test], cwd=work, env=env, check=True, timeout=TIMEOUT_SECONDS)
    legacy = work / "tests" / f"test_{name.replace('-', '_')}.py"
    if legacy.is_file():
        unittest = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", legacy.name]
        subprocess.run(unittest, cwd=work, env=env, check=True, timeout=TIMEOUT_SECONDS)


def _run_adapter(name, command, base, candidate, policy, *, preflight):
    """Provide private copies of all three inputs; this is not an OS sandbox."""
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        for source, dest in ((base, "base"), (candidate, "candidate"), (policy, "policy")):
            _copy_input(source, root / dest)
        work = root / "policy"
        output = root / "diff.json"
        env = {"PATH": os.environ["PATH"], "TMPDIR": temporary, "HOME": temporary}
        subprocess.run(
            [work / command, root / "base", root / "candidate", output],
            cwd=work,
            env=env,
            check=True,
            timeout=TIMEOUT_SECONDS,
        )
        row = read_json(output)
        if not isinstance(row, dict) or row.get("name") != name:
            raise ValueError(f"Expected {name}'s result file")
        if preflight:
            _self_tests(work, name, command, env)
        return row


def _git(tree, *args):
    """Inspect local checkouts without contacting a remote."""
    return subprocess.check_output(["git", "-C", tree, *args], text=True).rstrip("\n")


def _runtime(adapter):
    """Identify the direct interpreter without probing code supplied by a checkout."""
    with adapter.open("rb") as stream:
        line = stream.readline(256)
    if not line.startswith(b"#!"):
        return "native"
    parts = line[2:].decode().split()
    if parts[:1] == ["/usr/bin/env"]:
        parts = parts[1:]
    path = shutil.which(parts[0]) if parts else None
    if not path or parts[0].startswith("-"):
        raise ValueError(f"Unsupported or missing runtime for {adapter.name}")
    if Path(path).samefile(sys.executable):
        return "python-" + sys.version.split()[0]
    with open(path, "rb") as stream:
        return Path(path).name + "-" + hashlib.file_digest(stream, "sha256").hexdigest()


def capture_candidate(base, candidate, policy, toolchains):
    """Match the two checkouts to the live event, independently of policy provenance."""
    event = parse_json(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    pr = event["pull_request"]
    b, h, m = pr["base"]["sha"], pr["head"]["sha"], os.environ["GITHUB_SHA"]
    if (
        _git(base, "rev-parse", "HEAD") != b
        or _git(candidate, "rev-parse", "HEAD") != m
        or _git(candidate, "show", "-s", "--format=%P", "HEAD").split() != [b, h]
    ):
        raise ValueError("Both merge parents and checkouts must match the event")
    if any(_git(tree, "status", "--porcelain") for tree in (base, candidate, policy)):
        raise ValueError("Expected clean inputs")
    return {
        "repo": os.environ["GITHUB_REPOSITORY"],
        "pr": pr["number"],
        "run": int(os.environ["GITHUB_RUN_ID"]),
        "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
        "previous_head": event.get("before") if event["action"] == "synchronize" else None,
        "base_ref": pr["base"]["ref"],
        "policy": _git(policy, "rev-parse", "HEAD"),
        "base": b,
        "head": h,
        "merge": m,
        "toolchains": toolchains,
    }


def _needs_preflight(candidate, registry):
    """Only schedule the separate, untrusted installation job for changes to guardrails."""
    paths = {".github/guardrails.json", "guardrails", *registry.values()}
    for name, cmd in registry.items():
        paths.add(f"tests/test_{name.replace('-', '_')}.py")
        if Path(cmd).name == "run":
            paths.add(str(Path(cmd).parent))
    return bool(_git(candidate, "diff", "--name-only", "HEAD^1", "HEAD", "--", *sorted(paths)))


def collect(base, candidate, output, policy=None, *, preflight=False, capture=False):
    """Only commands from the trusted policy contribute to the report."""
    policy = candidate if preflight else policy or base
    destination = output / "report.json"
    if not preflight:
        output.mkdir(parents=True, exist_ok=True)
        destination.unlink(missing_ok=True)
        (output / "candidate.json").unlink(missing_ok=True)
    registry = load_registry(policy)
    # A proposed adapter must be collectable with the same runtime metadata as in CI.
    toolchains = {name: _runtime(policy / cmd) for name, cmd in registry.items()}
    if capture:
        manifest = capture_candidate(base, candidate, policy, toolchains)
    rows = [
        _run_adapter(name, command, base, candidate, policy, preflight=preflight)
        for name, command in sorted(registry.items())
    ]
    report = validate_report({"checks": rows}, registry)
    if not preflight:
        destination.write_text(json.dumps(report, sort_keys=True, separators=(",", ":")))
    if capture:
        (output / "candidate.json").write_text(json.dumps(manifest))
        preflight_needed = _needs_preflight(candidate, registry)
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            print(f"preflight={str(preflight_needed).lower()}", file=out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("base", "candidate", "output"):
        parser.add_argument(arg, type=lambda s: Path(s).resolve())
    parser.add_argument("--policy", type=lambda s: Path(s).resolve())
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preflight", action="store_true")
    mode.add_argument("--capture", action="store_true")
    args = parser.parse_args()
    if args.capture and not args.policy:
        parser.error("--capture requires an explicit --policy checkout")
    try:
        collect(
            args.base,
            args.candidate,
            args.output,
            args.policy,
            preflight=args.preflight,
            capture=args.capture,
        )
    except (OSError, ValueError, subprocess.SubprocessError, RecursionError) as error:
        sys.exit(f"Guardrail collection failed: {error}")
