#!/usr/bin/env python3
"""Validate shared task conventions across Stable Bench suites."""

from __future__ import annotations

import argparse
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CANARY_PATTERN = re.compile(
    r"<!-- stable-bench-canary: [0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12} -->"
)
SOURCE_IMAGE_PATTERN = re.compile(
    r"^(?P<repository>.+):(?P<role>agent|verifier)-source-"
    r"(?P<hash>[0-9a-f]{64})$"
)

Artifact = str | dict[str, object]


@dataclass(frozen=True)
class Suite:
    path: str
    required_files: tuple[str, ...]
    artifacts: tuple[Artifact, ...]
    verifier_timeout_sec: int
    sidecar_artifacts: tuple[tuple[str, str], ...] = ()
    allow_additional_artifacts: bool = False
    # Every task in the suite carries the same canary, used by no other suite.
    shared_canary: bool = False

    def task_name(self, slug: str) -> str:
        if self.path == "tasks/mpp":
            return f"tempo/mpp-{slug}"
        return f"{Path(self.path).name}/{slug}"


SUITES = (
    Suite(
        "tasks/tempo-v1",
        (
            "README.md",
            "instruction.md",
            "task.toml",
            "environment/Dockerfile",
            "solution/solve.sh",
            "tests/Dockerfile",
            "tests/test.sh",
        ),
        (
            {"source": "/app", "exclude": ["node_modules"]},
            "/logs/agent/trajectory.json",
        ),
        300,
    ),
    Suite(
        "tasks/mpp",
        (
            "README.md",
            "instruction.md",
            "task.toml",
            "environment/Dockerfile",
            "solution/solve.sh",
            "tests/Dockerfile",
            "tests/test.sh",
        ),
        (
            {"source": "/app", "exclude": ["node_modules"]},
            "/logs/agent/trajectory.json",
        ),
        900,
    ),
    Suite(
        "tasks/tempo-mcp-v1",
        (
            "README.md",
            "instruction.md",
            "task.toml",
            "environment/Dockerfile",
            "solution/solve.sh",
            "tests/Dockerfile",
            "tests/test.sh",
            "tests/expected.json",
        ),
        ("/app/answer.json",),
        90,
        (
            ("/var/log/tempo-mcp/direct-trace.jsonl", "tempo-mcp-direct"),
            ("/var/log/tempo-mcp/code-trace.jsonl", "tempo-mcp-code"),
        ),
    ),
    Suite(
        "tasks/checkout-bench-v1",
        (
            "README.md",
            "instruction.md",
            "task.toml",
            "environment/Dockerfile",
            "solution/solve.sh",
            "tests/Dockerfile",
            "tests/test.sh",
        ),
        ("/logs/agent/trajectory.json",),
        900,
        allow_additional_artifacts=True,
        shared_canary=True,
    ),
)


def task_directories(root: Path, suite: Suite) -> list[Path]:
    suite_root = root / suite.path
    return sorted(
        path
        for path in suite_root.iterdir()
        if path.is_dir() and not path.name.startswith(".")
    )


def lint_task(root: Path, suite: Suite, task_dir: Path) -> list[str]:
    errors = []
    for relative_path in suite.required_files:
        if not (task_dir / relative_path).is_file():
            errors.append(f"{task_dir}: missing {relative_path}")

    instruction = task_dir / "instruction.md"
    if instruction.is_file() and not CANARY_PATTERN.search(instruction.read_text()):
        errors.append(f"{instruction}: missing a stable-bench canary comment")

    image_pair = {}
    for role, relative_path in (
        ("agent", "environment/Dockerfile"),
        ("verifier", "tests/Dockerfile"),
    ):
        dockerfile = task_dir / relative_path
        if not dockerfile.is_file():
            continue
        refs = re.findall(r"(?im)^\s*FROM\s+(\S+)", dockerfile.read_text())
        match = SOURCE_IMAGE_PATTERN.fullmatch(refs[-1]) if refs else None
        if not match or match.group("role") != role:
            errors.append(f"{dockerfile}: final FROM must use the {role} source image")
            continue
        image_pair[role] = (match.group("repository"), match.group("hash"))
    if len(image_pair) == 2 and image_pair["agent"] != image_pair["verifier"]:
        errors.append(f"{task_dir}: agent and verifier images must be a source pair")

    metadata_path = task_dir / "task.toml"
    if not metadata_path.is_file():
        return errors
    try:
        metadata = tomllib.loads(metadata_path.read_text())
        actual_name = metadata["task"]["name"]
    except (KeyError, tomllib.TOMLDecodeError) as error:
        errors.append(f"{metadata_path}: invalid task metadata ({error})")
        return errors

    expected_name = suite.task_name(task_dir.name)
    if actual_name != expected_name:
        errors.append(
            f"{metadata_path}: task.name must be {expected_name!r}, got {actual_name!r}"
        )
    expected_artifacts: list[object] = [*suite.artifacts]
    expected_artifacts.extend(
        {"source": source, "service": service}
        for source, service in suite.sidecar_artifacts
    )
    actual_artifacts = metadata.get("artifacts")
    if suite.allow_additional_artifacts:
        valid_artifacts = (
            isinstance(actual_artifacts, list)
            and actual_artifacts[: len(expected_artifacts)] == expected_artifacts
        )
    else:
        valid_artifacts = actual_artifacts == expected_artifacts
    if not valid_artifacts:
        suffix = " start with" if suite.allow_additional_artifacts else " be"
        errors.append(f"{metadata_path}: artifacts must{suffix} {expected_artifacts!r}")
    verifier = metadata.get("verifier")
    if not isinstance(verifier, dict) or verifier.get("environment_mode") != "separate":
        errors.append(f'{metadata_path}: verifier.environment_mode must be "separate"')
    elif verifier.get("timeout_sec") != suite.verifier_timeout_sec:
        errors.append(
            f"{metadata_path}: verifier.timeout_sec must be "
            f"{suite.verifier_timeout_sec}"
        )
    return errors


def lint(root: Path = ROOT) -> list[str]:
    errors = []
    canaries: dict[str, tuple[Suite, Path]] = {}
    suite_canaries: dict[str, tuple[str, Path]] = {}
    for suite in SUITES:
        for task_dir in task_directories(root, suite):
            errors.extend(lint_task(root, suite, task_dir))
            instruction = task_dir / "instruction.md"
            if not instruction.is_file():
                continue
            match = CANARY_PATTERN.search(instruction.read_text())
            if not match:
                continue
            canary = match.group(0)
            previous = canaries.get(canary)
            if not previous:
                canaries[canary] = (suite, instruction)
            elif not (previous[0] is suite and suite.shared_canary):
                errors.append(
                    f"{instruction}: duplicate canary also used by {previous[1]}"
                )
            if suite.shared_canary:
                first = suite_canaries.setdefault(suite.path, (canary, instruction))
                if first[0] != canary:
                    errors.append(
                        f"{instruction}: canary differs from {first[1]}; "
                        "the suite shares one"
                    )
    return errors


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    errors = lint(args.root.resolve())
    if errors:
        print("\n".join(errors))
        raise SystemExit(1)
    print("Task lint passed.")


if __name__ == "__main__":
    main()
