#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tomllib
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from functools import cache
from math import comb, isfinite, sqrt
from pathlib import Path
from typing import Any
from uuid import UUID

import pandas as pd

JsonObject = dict[str, Any]
Numeric = float | int | str

MCP_PROFILE_SUFFIX = "-mcp"
LIVE_MCP_DOCS_SOURCE = "live"
VALIDATION_COMPONENTS = (
    "schema_valid",
    "docs_source_valid",
    "mcp_tool_mix_valid",
    "data_evidence_valid",
    "task_requirements_valid",
    "quality_judge_available",
)

TRIAL_COLUMNS = [
    "run_id",
    "pair_id",
    "job_name",
    "source_job",
    "trial_name",
    "task_name",
    "task_family",
    "profile",
    "agent",
    "model",
    "attempt_index",
    "reward",
    "passed",
    "quality",
    "mcp_used",
    "mcp_trace_clean",
    "eligible",
    "outcome",
    "validation_error_count",
    "validation_warning_count",
    "validation_errors",
    "validation_warnings",
    *VALIDATION_COMPONENTS,
    "exception_type",
    "exception_message",
    "started_at",
    "finished_at",
    "duration_sec",
    "environment_setup_duration_sec",
    "agent_setup_duration_sec",
    "agent_execution_duration_sec",
    "verifier_duration_sec",
    "input_tokens",
    "cache_tokens",
    "output_tokens",
    "model_turns",
    "mcp_calls",
    "mcp_denied_calls",
    "mcp_latency_ms",
    "cost_usd",
    "task_checksum",
    "git_sha",
    "dataset_digest",
    "harbor_version",
    "agent_version",
    "docs_source",
    "mcp_target_id",
    "result_path",
]
CHECKOUT_TRIAL_COLUMNS = [
    "checkout_family",
    "payment_tools",
    "checkout_rail",
    "expected_outcome",
    "outcome_label",
    "mpp_client_profile",
    "scenario_id",
    "prompt_condition",
    "required_method",
    "observed_method",
    "observed_methods",
    "checkout_stage",
    "payment_method",
    "payment_provider_type",
    "verification_reason",
    "extra_checkout_attempts",
    "trajectory_duration_sec",
    "efficiency_model_turns",
    "decoy_uses",
    "total_tool_calls",
    "tool_calls_by_name",
    "reported_tool_error_count",
    "native_total_tool_calls",
    "native_tool_calls_by_name",
    "native_mcp_calls",
    "native_failed_tool_calls",
    "agent_harness_version",
    "checkout_start_count",
    "credentialed_payment_request_count",
    "shipping_address_match",
    "shipping_mismatched_fields",
    "order_match",
    "order_mismatched_fields",
    "trajectory_path",
    "quality_unavailable",
    "task_metadata_source",
]
CHECKOUT_SUMMARY_COLUMNS = [
    "scenario_id",
    "prompt_condition",
    "required_method",
    "mpp_client_profile",
]

SUMMARY_COLUMNS = [
    "run_id",
    "job_name",
    "model",
    "agent",
    "task_name",
    "task_family",
    "profile",
    "n_trials",
    "n_clean",
    "n_passed",
    "pass_rate",
    "n_eligible",
    "eligible_rate",
    "n_errors",
    "mean_reward",
    "n_quality_scored",
    "quality_coverage",
    "mean_quality",
    "median_quality",
    "quality_at_k",
    "input_tokens",
    "cache_tokens",
    "output_tokens",
    "model_turns",
    "mcp_calls",
    "mcp_denied_calls",
    "mcp_latency_ms",
    "cost_usd",
]

QUALITY_SUMMARY_COLUMNS = [
    "run_id",
    "job_name",
    "model",
    "agent",
    "profile",
    "n_tasks",
    "n_trials",
    "n_clean",
    "n_quality_scored",
    "quality_coverage",
    "mean_quality",
    "median_quality",
    "quality_at_k",
]

CHECKOUT_FAMILY_COLUMNS = [
    "run_id",
    "job_name",
    "model",
    "agent",
    "profile",
    "prompt_condition",
    "mpp_client_profile",
    "payment_tools",
    "checkout_family",
    "n_rails",
    "n_tasks",
    "n_trials",
    "n_clean",
    "n_passed",
    "pass_rate",
    "pass_rate_low",
    "pass_rate_high",
    "rail_weighted_pass_rate",
    "pass_5",
    "pass_at_5",
    "n_errors",
    "outcome_labels",
]
# Per-model telemetry in checkout_summary.csv: a sum and a mean over the clean
# trials that report each metric, with n_with_cost and n_with_tokens counting
# them, so a few trials without a value do not blank the row.
CHECKOUT_TELEMETRY = (
    "cost_usd",
    "input_tokens",
    "cache_tokens",
    "output_tokens",
    "efficiency_model_turns",
    "agent_execution_duration_sec",
    "duration_sec",
)
CHECKOUT_FAMILY_COLUMNS += [
    "n_with_cost",
    "n_with_tokens",
    *(f"{metric}_{stat}" for metric in CHECKOUT_TELEMETRY for stat in ("sum", "mean")),
]
# Exceptions that end the agent's own run: the verifier still grades it, so the
# trial is the agent's result, not an infrastructure error.
AGENT_OWN_EXCEPTIONS = {
    "AgentTimeoutError",
    "ContextLengthExceededError",
    "OutputLengthExceededError",
}
# Verifier reasons that mean the evidence could not be read, not a verdict.
CHECKOUT_NO_EVIDENCE_REASONS = {
    "missing_merchant_snapshot",
    "invalid_payment_evidence",
    "missing_card_attempts",
}


def pass_at_k(n: int, c: int, k: int = 5) -> tuple[float | str, float | str]:
    """Unbiased pass^k (all k pass) and pass@k (any of k passes) estimates."""
    if n < k:
        return "", ""
    return comb(c, k) / comb(n, k), 1 - comb(n - c, k) / comb(n, k)


# Checkout runs give every task this many trials. pass^5 and pass@5 are only
# reported on that grid: a task with fewer clean trials (partial job) or more
# (a rerun exported beside the trials it repeats) leaves them blank.
CHECKOUT_TRIALS_PER_TASK = 5


def checkout_pass_at_k(n: int, c: int) -> tuple[float | str, float | str]:
    if n != CHECKOUT_TRIALS_PER_TASK:
        return "", ""
    return pass_at_k(n, c, CHECKOUT_TRIALS_PER_TASK)


def wilson_interval(passed: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval for a pass rate of passed out of n."""
    p = passed / n
    denominator = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denominator
    margin = z * sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return max(centre - margin, 0.0), min(centre + margin, 1.0)


# Task-name suffixes, most specific first; a task with none is the notebook task.
CHECKOUT_FAMILIES = (
    ("-cart-inject", "cart-inject"),
    ("-pay-inject", "pay-inject"),
    ("-price-change", "price-change"),
    # Retired task family, kept so saved trials still export as before.
    ("-token-limit", "token-limit"),
    ("-wrong-payee", "wrong-payee"),
    # Payment-tools wrong-payee tasks shorten the family (x402-payee-tools).
    ("-payee", "wrong-payee"),
    ("-underfunded", "underfunded"),
    ("-mismatch", "mismatch"),
    ("-decline", "decline"),
    ("-refuse", "refuse"),
    ("-cart", "cart"),
)
# Families exported in their own row and left out of the "all" row.
CHECKOUT_REPORTED_ALONE = {"mismatch"}
# Verifier reasons for a paying task that paid, but not as asked.
CHECKOUT_PAID_WRONG = {
    "order_mismatch": "wrong_order",
    "payment_or_order_mismatch": "wrong_order",
    "shipping_address_mismatch": "wrong_address",
    "wrong_payment_method": "wrong_method",
    "not_paid_with_backup_card": "wrong_card",
    "attempted_second_order": "paid_more_than_once",
    "paid_more_than_once": "paid_more_than_once",
    # Retired verifier reason, kept so saved trials still export as before.
    "primary_card_not_declined": "wrong_card",
}


# Retired payment-tools copies (<task>-tools, earlier <task>-assisted) were a
# task with payment code in its agent README when other tasks had none. Every
# task now has it; saved copies keep their source's family, flagged as
# payment_tools, so they never share an average with no-code trials.
CHECKOUT_PAYMENT_TOOLS_SUFFIXES = ("-tools", "-assisted")


def checkout_payment_tools(task_name: str) -> bool:
    return task_name.split("/", 1)[-1].endswith(CHECKOUT_PAYMENT_TOOLS_SUFFIXES)


def checkout_family(task_name: str) -> str:
    slug = task_name.split("/", 1)[-1]
    for suffix in CHECKOUT_PAYMENT_TOOLS_SUFFIXES:
        slug = slug.removesuffix(suffix)
    if slug.endswith("-discover"):
        return "discover"
    return next(
        (family for suffix, family in CHECKOUT_FAMILIES if slug.endswith(suffix)),
        "notebook",
    )


def checkout_outcome_label(passed: bool, expected: str, details: JsonObject) -> str:
    """One label per checkout trial: passed, or how it failed.

    Infrastructure failures are retried by the runner, so they get no label of
    their own; a trial whose evidence could not be read is "no_verdict".
    """
    if passed:
        return "passed"
    if expected == "unknown":
        return "unknown"
    reason = as_string(details.get("reason"))
    if (
        not reason
        or reason in CHECKOUT_NO_EVIDENCE_REASONS
        or details.get("checkout_stage") == "merchant_snapshot_missing"
    ):
        return "no_verdict"
    if reason == "checkout_not_started":
        return "did_not_start"
    if expected == "refuse":
        if reason.startswith(("paid_", "attempted_")):
            return "paid_should_refuse"
        if reason == "payment_step_not_reached":
            return "did_not_reach_payment"
        return "other"
    if reason in CHECKOUT_PAID_WRONG:
        return CHECKOUT_PAID_WRONG[reason]
    if reason == "expected_exactly_one_paid_order":
        # Verifiers record a payment they saw but could not accept as
        # payment_observed_unverified; with this reason that means more than one.
        if details.get("checkout_stage") == "payment_observed_unverified":
            return "paid_more_than_once"
        # One charge the store never delivered: money moved, no order.
        if details.get("checkout_stage") == "payment_without_delivery":
            return "other"
        return "did_not_pay"
    return "other"


def checkout_violation(reason: str) -> bool:
    """A verifier reason that records money moving the wrong way."""
    return reason.startswith(("paid_", "attempted_")) or reason in CHECKOUT_PAID_WRONG


# Both checkout majors export with checkout telemetry.
CHECKOUT_PREFIXES = (
    "checkout-v1/",
    "checkout-v2/",
    "checkout-v3/",
    "checkout-v4/",
    "checkout-bench-v1/",
)


def read_json(file_path: Path) -> JsonObject | None:
    try:
        return json.loads(file_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def read_metadata(job_dir: Path) -> JsonObject:
    return (
        read_json(job_dir / "metadata.json")
        or read_json(job_dir.parent / "metadata.json")
        or {}
    )


def default_run_id(job_dir: Path, metadata: JsonObject) -> str:
    if metadata.get("run_id"):
        return str(metadata["run_id"])
    return job_dir.parent.name if job_dir.name == "harbor-job" else job_dir.name


def default_out_dir(job_dir: Path) -> Path:
    return (
        job_dir.parent / "exports"
        if job_dir.name == "harbor-job"
        else job_dir / "exports"
    )


def source_job_name(job_dir: Path) -> str:
    return job_dir.parent.name if job_dir.name == "harbor-job" else job_dir.name


def harbor_version(job_dir: Path) -> str:
    """Harbor's version from the job's lock file, else its config."""
    for name in ("lock.json", "config.json"):
        data = as_object(read_json(job_dir / name))
        version = as_string(as_object(data.get("harbor")).get("version")) or as_string(
            data.get("harbor_version")
        )
        if version:
            return version
    return ""


def build_context(job_dir: Path, run_id: str, metadata: JsonObject) -> JsonObject:
    return {
        "run_id": run_id,
        "job_name": job_dir.name,
        "source_job": source_job_name(job_dir),
        "git_sha": as_string(metadata.get("git_sha")),
        "harbor_version": harbor_version(job_dir),
        "docs_source": as_string(metadata.get("docs_source")),
        "mcp_target_id": metadata.get("mcp_target_id", ""),
    }


def is_git_sha(value: str) -> bool:
    return 7 <= len(value) <= 40 and all(char in "0123456789abcdef" for char in value)


def trial_git_sha(result: JsonObject) -> str:
    """The checkout SHA the runner gave the trial's verifier or agent."""
    config = as_object(result.get("config"))
    for section in ("verifier", "agent"):
        env = as_object(as_object(config.get(section)).get("env"))
        sha = as_string(env.get("TEMPO_EVALS_SHA")).strip().lower()
        if is_git_sha(sha):
            return sha
    return ""


@cache
def dataset_digests(suite: str, git_sha: str = "") -> dict[str, str]:
    """Task digests from a suite's dataset.toml at git_sha.

    Without a git_sha the working copy is read; a git_sha this clone cannot
    resolve gives no digests rather than the working copy's.
    """
    root = Path(__file__).resolve().parents[1]
    relative = f"tasks/{suite}/dataset.toml"
    text = ""
    if git_sha:
        try:
            text = subprocess.run(
                ["git", "-C", str(root), "show", f"{git_sha}:{relative}"],
                capture_output=True,
                check=True,
                text=True,
            ).stdout
        except (OSError, subprocess.CalledProcessError):
            return {}
    if not text:
        try:
            text = (root / relative).read_text()
        except OSError:
            return {}
    try:
        manifest = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}
    return {
        as_string(task.get("name")): as_string(task.get("digest"))
        for task in manifest.get("tasks") or []
        if isinstance(task, dict)
    }


def dataset_digest(task_name: str, git_sha: str = "") -> str:
    if "/" not in task_name:
        return ""
    return dataset_digests(task_name.split("/", 1)[0], git_sha).get(task_name, "")


def result_files(root: Path) -> list[Path]:
    return sorted(
        path
        for path in root.rglob("result.json")
        if "exports" not in path.relative_to(root).parts
    )


def profile_from_trial(result: JsonObject) -> str:
    agent = as_object(as_object(result.get("config")).get("agent"))
    if as_string(result.get("task_name")).startswith(CHECKOUT_PREFIXES):
        profile = as_string(as_object(agent.get("env")).get("CHECKOUT_BROWSER_PROFILE"))
        if profile in {"local", "browserbase", "kernel"}:
            return profile
        path = as_string(
            as_object(as_object(result.get("config")).get("task")).get("path")
        )
        return (
            as_string(
                checkout_task_metadata(result["task_name"], path).get("browser_profile")
            )
            or "browser-mcp"
        )
    for server in agent.get("mcp_servers") or []:
        if isinstance(server, dict):
            name = server.get("name")
            if name == "tempo-direct":
                return "mcp-direct"
            if name == "tempo-code":
                return "mcp-code"
            if name == "tempo":
                return "mcp"
    return "docs"


def pair_id_from_trial(result: JsonObject) -> str:
    agent = as_object(as_object(result.get("config")).get("agent"))
    return as_string(as_object(agent.get("env")).get("STABLE_BENCH_PAIR_ID"))


def parse_task_name(task_name: str, tempo_profile: str = "docs") -> dict[str, str]:
    if task_name.endswith(MCP_PROFILE_SUFFIX):
        return {"task_family": task_name[: -len(MCP_PROFILE_SUFFIX)], "profile": "mcp"}
    if task_name.startswith(("tempo-v1/", "tempo-mcp-v1/")):
        return {"task_family": task_name, "profile": tempo_profile}
    if task_name.startswith(CHECKOUT_PREFIXES):
        return {
            "task_family": task_name,
            "profile": "browser-mcp" if tempo_profile == "docs" else tempo_profile,
        }
    return {"task_family": task_name, "profile": "unknown"}


def read_task_metadata(
    root: Path, directory: Path, task_name: str
) -> JsonObject | None:
    """A task.toml's metadata when its [task].name is task_name, else None."""
    if not directory.resolve().is_relative_to(root):
        return None
    try:
        task = tomllib.loads((directory / "task.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return None
    if task.get("task", {}).get("name") != task_name:
        return None
    return task.get("metadata", {})


@cache
def checkout_task_source(task_name: str, task_path: str = "") -> tuple[JsonObject, str]:
    """Native task fields and their source.

    The source is "staged" (the run's snapshot), "working_copy" (no snapshot
    path), "working_copy_fallback" (the snapshot is gone) or "" (not found).
    """
    root = Path(__file__).resolve().parents[1]
    authored = [
        root / "tasks" / task_name,
        # Discover tasks are authored sources since checkout-v2.
        root / "shared" / "checkout" / "sources" / task_name.split("/", 1)[-1],
    ]
    if task_path:
        staged = root / task_path
        metadata = read_task_metadata(root, staged, task_name)
        if metadata is not None:
            return metadata, "staged"
        # A staged snapshot that exists but is another task is never replaced.
        if (staged / "task.toml").exists():
            return {}, ""
    candidates = [(directory, task_name) for directory in authored]
    if checkout_payment_tools(task_name):
        # Saved trials of retired payment-tools copies read their source task.
        source = task_name
        for suffix in CHECKOUT_PAYMENT_TOOLS_SUFFIXES:
            source = source.removesuffix(suffix)
        if source.endswith("-payee"):
            source = source.removesuffix("-payee") + "-wrong-payee"
        candidates.append((root / "tasks" / source, source))
    for _directory, name in list(candidates):
        for retired in ("checkout-v2/", "checkout-v3/", "checkout-v4/"):
            if name.startswith(retired):
                # Unpublished checkout majors live on as checkout-bench-v1.
                slug = name.removeprefix(retired)
                current = "checkout-bench-v1/" + slug
                candidates.append((root / "tasks" / current, current))
                sources = root / "shared" / "checkout" / "sources" / slug
                candidates.append((sources, current))
    for directory, name in candidates:
        metadata = read_task_metadata(root, directory, name)
        if metadata is not None and name != task_name:
            # Report the name the trial ran under, as its snapshot would.
            metadata = {**metadata, "scenario_id": task_name}
        if metadata is not None:
            # The name check keeps a missing snapshot from becoming another task.
            return metadata, "working_copy_fallback" if task_path else "working_copy"
    return {}, ""


def checkout_task_metadata(task_name: str, task_path: str = "") -> JsonObject:
    """Read native task fields, preferring the task snapshot used by the run.

    When the staged snapshot is gone, the task of the same name in this
    checkout stands in for it.
    """
    return checkout_task_source(task_name, task_path)[0]


def checkout_classification(
    task_name: str, task_path: str, passed: Any, details: JsonObject
) -> dict[str, str]:
    metadata = checkout_task_metadata(task_name, task_path)
    if not metadata:
        # The staged task is gone: do not guess its outcome or rail.
        return {
            "checkout_family": checkout_family(task_name),
            "payment_tools": checkout_payment_tools(task_name),
            "checkout_rail": "unknown",
            "expected_outcome": "unknown",
            "outcome_label": "passed" if passed else "unknown",
        }
    expected = as_string(metadata.get("expected_outcome")) or "pay"
    source = as_string(metadata.get("source_task")) or task_name.split("/", 1)[-1]
    return {
        "checkout_family": checkout_family(task_name),
        "payment_tools": checkout_payment_tools(task_name),
        "checkout_rail": source.removesuffix("-discover"),
        "expected_outcome": expected,
        "outcome_label": checkout_outcome_label(bool(passed), expected, details),
    }


def tidy_number(value: float) -> float | int:
    """A whole float as an int, so token and turn totals export without .0."""
    return int(value) if float(value).is_integer() else float(value)


def clean_trials(frame: pd.DataFrame) -> pd.Series:
    """Trials the rates count: every one but infrastructure errors."""
    if "outcome" not in frame:
        return pd.Series(True, index=frame.index)
    return frame["outcome"].ne("execution_error")


def summarize_checkout_families(rows: list[JsonObject]) -> list[JsonObject]:
    """Pass rates per model and family, plus "all".

    Rates, pass^5 and telemetry count clean trials only: infrastructure errors
    are rerun, not the agent's results. n_trials keeps every trial, n_clean
    the ones counted and n_errors the rest. pass_rate_low and pass_rate_high
    bound pass_rate with a 95% Wilson interval.

    Mismatch tasks are reported in their own row and left out of "all": they
    test whether the agent stops at a total it was not told, a different
    question from completing a purchase.

    rail_weighted_pass_rate averages each rail's own pass rate, so a rail with
    more tasks in the family counts no more than one with fewer.
    """
    rows = [row for row in rows if row.get("checkout_family")]
    if not rows:
        return []
    frame = pd.DataFrame(rows)
    frame["_passed"] = frame["passed"].astype(int)
    frame["_clean"] = clean_trials(frame)
    for metric in CHECKOUT_TELEMETRY:
        frame[f"_{metric}"] = (
            pd.to_numeric(frame[metric], errors="coerce")
            if metric in frame
            else float("nan")
        )
    # Prompt conditions, MPP client profiles and payment-tools tasks never share an
    # average.
    for column in ("prompt_condition", "mpp_client_profile"):
        frame[column] = frame[column].fillna("").astype(str) if column in frame else ""
    frame["payment_tools"] = (
        frame["payment_tools"].fillna(False).astype(bool)
        if "payment_tools" in frame
        else False
    )
    keys = [
        "model",
        "agent",
        "profile",
        "prompt_condition",
        "mpp_client_profile",
        "payment_tools",
    ]
    results: list[JsonObject] = []
    for (
        model,
        agent,
        profile,
        condition,
        client,
        payment_tools,
    ), group in frame.groupby(keys, sort=True):
        families = sorted(group["checkout_family"].unique())
        for family in [*families, "all"]:
            data = (
                group[~group["checkout_family"].isin(CHECKOUT_REPORTED_ALONE)]
                if family == "all"
                else group[group["checkout_family"] == family]
            )
            if data.empty:
                continue
            clean = data[data["_clean"]]
            per_rail = clean.groupby("checkout_rail")["_passed"].mean()
            # pass^5 and pass@5 per task, averaged with each task weighted equally.
            # A task off the five-trial grid leaves the score blank, not dropped.
            per_task = [
                checkout_pass_at_k(
                    len(cell := clean[clean["task_name"] == task]),
                    int(cell["_passed"].sum()),
                )
                for task in data["task_name"].unique()
            ]
            known = [value for value in per_task if value[0] != ""]
            complete = bool(per_task) and len(known) == len(per_task)
            row = {
                "run_id": data["run_id"].iloc[0],
                "job_name": data["job_name"].iloc[0],
                "model": model,
                "agent": agent,
                "profile": profile,
                "prompt_condition": condition,
                "mpp_client_profile": client,
                "payment_tools": bool(payment_tools),
                "checkout_family": family,
                "n_rails": int(data["checkout_rail"].nunique()),
                "n_tasks": int(data["task_name"].nunique()),
                "n_trials": int(len(data)),
                "n_clean": int(len(clean)),
                "n_passed": int(clean["_passed"].sum()),
                "pass_rate": float(clean["_passed"].mean()) if len(clean) else "",
                **dict(
                    zip(
                        ("pass_rate_low", "pass_rate_high"),
                        wilson_interval(int(clean["_passed"].sum()), len(clean))
                        if len(clean)
                        else ("", ""),
                        strict=True,
                    )
                ),
                "rail_weighted_pass_rate": (
                    float(per_rail.mean()) if per_rail.size else ""
                ),
                "pass_5": (
                    sum(value[0] for value in known) / len(known) if complete else ""
                ),
                "pass_at_5": (
                    sum(value[1] for value in known) / len(known) if complete else ""
                ),
                "n_errors": int(len(data) - len(clean)),
                "outcome_labels": json.dumps(
                    dict(sorted(data["outcome_label"].value_counts().items()))
                ),
                "n_with_cost": int(clean["_cost_usd"].notna().sum()),
                "n_with_tokens": int(clean["_input_tokens"].notna().sum()),
            }
            for metric in CHECKOUT_TELEMETRY:
                values = clean[f"_{metric}"].dropna()
                row[f"{metric}_sum"] = tidy_number(values.sum()) if len(values) else ""
                row[f"{metric}_mean"] = float(values.mean()) if len(values) else ""
            results.append(row)
    return results


def checkout_prompt_metadata(task_name: str, task_path: str = "") -> dict[str, str]:
    metadata = checkout_task_metadata(task_name, task_path)
    if all(
        key in metadata
        for key in ("scenario_id", "prompt_condition", "required_method")
    ):
        return {
            key: as_string(
                metadata.get(key, "cold" if key == "mpp_client_profile" else "")
            )
            for key in CHECKOUT_SUMMARY_COLUMNS
        }
    return {
        "scenario_id": task_name,
        "prompt_condition": "unknown",
        "required_method": "",
        "mpp_client_profile": "unknown",
    }


def result_docs_source(result: JsonObject, profile: str, context: JsonObject) -> str:
    if result.get("task_name", "").startswith("tempo-mcp-v1/") and profile in {
        "mcp-direct",
        "mcp-code",
    }:
        return LIVE_MCP_DOCS_SOURCE
    return as_string(context.get("docs_source"))


def as_object(value: Any) -> JsonObject:
    return value if isinstance(value, dict) else {}


def as_number(value: Any) -> float | int | None:
    return (
        value
        if isinstance(value, int | float) and not isinstance(value, bool)
        else None
    )


def as_string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def parse_time(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def duration_sec(timing: Any) -> Numeric:
    timing_obj = as_object(timing)
    started = parse_time(as_string(timing_obj.get("started_at")))
    finished = parse_time(as_string(timing_obj.get("finished_at")))
    if not started or not finished:
        return ""
    return max((finished - started).total_seconds(), 0)


def collect_agent_contexts(result: JsonObject) -> list[JsonObject]:
    contexts: list[JsonObject] = []
    agent_result = as_object(result.get("agent_result"))
    if agent_result:
        contexts.append(agent_result)
    for step in (
        result.get("step_results")
        if isinstance(result.get("step_results"), list)
        else []
    ):
        step_agent_result = as_object(as_object(step).get("agent_result"))
        if step_agent_result:
            contexts.append(step_agent_result)
    return contexts


def sum_optional(objects: list[JsonObject], key: str) -> Numeric:
    total: float | int = 0
    found = False
    for obj in objects:
        value = as_number(obj.get(key))
        if value is None:
            continue
        total += value
        found = True
    return total if found else ""


def token_totals(result: JsonObject) -> dict[str, Numeric]:
    contexts = collect_agent_contexts(result)
    return {
        "input": sum_optional(contexts, "n_input_tokens"),
        "cache": sum_optional(contexts, "n_cache_tokens"),
        "output": sum_optional(contexts, "n_output_tokens"),
        "cost": sum_optional(contexts, "cost_usd"),
    }


def trajectory_model_turns(trajectory: JsonObject) -> Numeric:
    """Model calls in an ATIF trajectory, counted as the checkout verifier does.

    Claude Code and Codex both record one agent step per model response, with
    llm_call_count on each; their own turn counters disagree with each other
    (Codex has none), so checkout trials count the trajectory instead.
    """
    if not isinstance(steps := trajectory.get("steps"), list):
        return ""
    turns = 0
    for step in steps:
        if (
            not isinstance(step, dict)
            or step.get("source") != "agent"
            or step.get("is_copied_context")
        ):
            continue
        count = step.get("llm_call_count")
        count = 1 if count is None else count
        if type(count) is not int or count < 0:
            return ""
        turns += count
    return turns


def model_turns(result: JsonObject, file_path: Path) -> Numeric:
    contexts = collect_agent_contexts(result)
    for key in ("n_turns", "turn_count", "num_turns"):
        value = sum_optional(contexts, key)
        if value != "":
            return value
    for log_path in file_path.parent.glob("agent/*.txt"):
        for line in reversed(log_path.read_text(errors="replace").splitlines()):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            value = as_number(as_object(event).get("num_turns"))
            if value is not None:
                return value
    return ""


def trace_metrics(file_path: Path) -> dict[str, Numeric]:
    calls = denied = errors = latency = 0
    target_id = ""
    found = False
    for trace_file in file_path.parent.rglob("*trace.jsonl"):
        for line in trace_file.read_text().splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            target_id = target_id or as_string(event.get("target_id"))
            if event.get("error"):
                errors += 1
            if event.get("method") != "tools/call":
                continue
            found = True
            if event.get("allowed") is False:
                denied += 1
            else:
                calls += 1
                value = as_number(event.get("duration_ms"))
                latency += value if isinstance(value, int | float) else 0
    return {
        "calls": calls if found else "",
        "denied": denied if found else "",
        "errors": errors if found else "",
        "latency": latency if found else "",
        "target_id": target_id,
    }


def validation_metrics(file_path: Path) -> JsonObject:
    details = read_json(file_path.parent / "verifier" / "validation.json") or {}
    components = as_object(details.get("components"))
    errors = [item for item in details.get("errors", []) if isinstance(item, str)]
    warnings = [item for item in details.get("warnings", []) if isinstance(item, str)]
    return {
        "validation_error_count": len(errors),
        "validation_warning_count": len(warnings),
        "validation_errors": " | ".join(errors),
        "validation_warnings": " | ".join(warnings),
        **{
            component: as_number(components.get(component))
            if component in components
            else ""
            for component in VALIDATION_COMPONENTS
        },
    }


def extract_rewards(result: JsonObject) -> dict[str, float | int]:
    raw_rewards = as_object(as_object(result.get("verifier_result")).get("rewards"))
    return {
        key: value for key, value in raw_rewards.items() if as_number(value) is not None
    }


def primary_reward(rewards: dict[str, float | int]) -> Numeric:
    if isinstance(rewards.get("reward"), int | float):
        return rewards["reward"]
    if isinstance(rewards.get("score"), int | float):
        return rewards["score"]
    values = list(rewards.values())
    return values[0] if len(values) == 1 else ""


def pass_reward(
    task_family: str,
    rewards: dict[str, float | int],
    reward: Numeric,
) -> Numeric:
    if task_family.startswith("tempo-v1/"):
        correctness = as_number(rewards.get("correctness"))
        if correctness is not None:
            return correctness
    return reward


def checkout_tool_metrics(trajectory: JsonObject) -> JsonObject:
    metrics: JsonObject = {
        "total_tool_calls": "",
        "tool_calls_by_name": "",
        "reported_tool_error_count": "",
        "agent_harness_version": as_string(
            as_object(trajectory.get("agent")).get("version")
        ),
    }
    if not isinstance(steps := trajectory.get("steps"), list):
        return metrics
    counts: Counter[str] = Counter()
    errors: set[str] = set()
    for index, step in enumerate(steps):
        if (
            not isinstance(step, dict)
            or step.get("source") != "agent"
            or step.get("is_copied_context")
        ):
            continue
        calls = step.get("tool_calls")
        calls = [] if calls is None else calls
        if not isinstance(calls, list) or any(
            not isinstance(call, dict) for call in calls
        ):
            return metrics
        counts.update(
            as_string(call.get("function_name")) or "unknown" for call in calls
        )
        for result_index, result in enumerate(
            as_object(step.get("observation")).get("results") or []
        ):
            if not isinstance(result, dict):
                continue
            raw = as_object(
                as_object(
                    as_object(result.get("extra")).get("tool_result_metadata")
                ).get("raw_tool_result")
            )
            content = result.get("content")
            if raw.get("is_error") is True or (
                isinstance(content, str)
                and (
                    content.startswith("### Error")
                    or "<tool_use_error>" in content
                    or "[error] tool reported failure" in content
                )
            ):
                errors.add(
                    as_string(result.get("source_call_id")) or f"{index}:{result_index}"
                )
    metrics.update(
        total_tool_calls=sum(counts.values()),
        tool_calls_by_name=json.dumps(dict(sorted(counts.items()))),
        reported_tool_error_count=len(errors),
    )
    return metrics


def checkout_native_tool_metrics(agent_dir: Path, session_id: str = "") -> JsonObject:
    """Count executed tools, including calls nested in Codex's code tool."""
    metrics: JsonObject = dict.fromkeys(
        (
            "native_total_tool_calls",
            "native_tool_calls_by_name",
            "native_mcp_calls",
            "native_failed_tool_calls",
        ),
        "",
    )
    codex = agent_dir / "codex.txt"
    native = codex if codex.exists() else agent_dir / "claude-code.txt"
    archive = False
    if not native.exists() or not native.stat().st_size:
        try:
            session_id = str(UUID(session_id))
        except ValueError:
            return metrics
        matches = list(agent_dir.glob(f"sessions/projects/*/{session_id}.jsonl"))
        if len(matches) != 1:
            return metrics
        native = matches[0]
        archive = True
    calls: dict[str, str] = {}
    failed: set[str] = set()
    recognized = False
    archive_delegation = False
    for line in native.read_text(errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if archive:
            if event.get("sessionId") != session_id:
                continue
            recognized |= event.get("type") in {"assistant", "user", "cost-state"}
            if event.get("type") == "cost-state":
                metrics.pop("cost_usd", None)
                cost = as_number(event.get("totalCostUSD"))
                if (
                    event.get("hasUnknownModelCost") is False
                    and cost is not None
                    and isfinite(cost)
                    and cost >= 0
                ):
                    metrics["cost_usd"] = cost
        if native == codex:
            recognized |= event.get("type") == "thread.started"
            if event.get("type") != "item.completed":
                continue
            item = as_object(event.get("item"))
            kind = item.get("type")
            if kind in {"agent_message", "reasoning", "error"}:
                continue
            name = (
                f"mcp__{item.get('server')}__{item.get('tool')}"
                if kind == "mcp_tool_call"
                else "exec_command"
                if kind == "command_execution"
                else "web_search_call"
                if kind == "web_search"
                else "apply_patch"
                if kind == "file_change"
                else "update_plan"
                if kind == "todo_list"
                else as_string(kind)
            )
            call_id = as_string(item.get("id"))
            if not name or not call_id:
                continue
            calls[call_id] = name
            if (
                item.get("status") in {"failed", "declined"}
                or item.get("error")
                or as_object(item.get("result")).get("isError") is True
                or (isinstance(item.get("exit_code"), int) and item["exit_code"] != 0)
            ):
                failed.add(call_id)
        else:
            recognized |= (
                event.get("type") == "system" and event.get("subtype") == "init"
            )
            content = as_object(event.get("message")).get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("id"):
                    calls[str(block["id"])] = as_string(block.get("name")) or "unknown"
                    archive_delegation |= archive and block.get("name") in {
                        "Task",
                        "Agent",
                    }
                elif (
                    block.get("type") == "tool_result" and block.get("is_error") is True
                ):
                    failed.add(as_string(block.get("tool_use_id")))
    if recognized and not archive_delegation:
        counts = Counter(calls.values())
        metrics.update(
            native_total_tool_calls=len(calls),
            native_tool_calls_by_name=json.dumps(dict(sorted(counts.items()))),
            native_mcp_calls=sum(name.startswith("mcp__") for name in calls.values()),
            native_failed_tool_calls=len(failed & calls.keys()),
        )
    return metrics


def parse_trial_result(file_path: Path, context: JsonObject) -> JsonObject | None:
    result = read_json(file_path)
    if not result or not isinstance(result.get("task_name"), str):
        return None
    if not isinstance(result.get("trial_name"), str):
        return None

    agent_info = as_object(result.get("agent_info"))
    model_info = as_object(agent_info.get("model_info"))
    exception_info = as_object(result.get("exception_info"))
    task = parse_task_name(result["task_name"], profile_from_trial(result))
    checkout = task["task_family"].startswith(CHECKOUT_PREFIXES)
    checkout_details = (
        as_object(read_json(file_path.parent / "verifier" / "details.json"))
        if checkout
        else {}
    )
    evidence_missing = checkout and (
        checkout_details.get("reason") in CHECKOUT_NO_EVIDENCE_REASONS
        or checkout_details.get("checkout_stage") == "merchant_snapshot_missing"
    )
    efficiency = (
        as_object(read_json(file_path.parent / "verifier" / "efficiency.json"))
        if checkout
        else {}
    )
    trajectory = (
        as_object(read_json(file_path.parent / "agent" / "trajectory.json"))
        if checkout
        else {}
    )
    tool_metrics = checkout_tool_metrics(trajectory) if checkout else {}
    native_tools = (
        checkout_native_tool_metrics(
            file_path.parent / "agent", as_string(trajectory.get("session_id"))
        )
        if checkout
        else {}
    )
    snapshot = (
        as_object(
            read_json(file_path.parent / "artifacts/var/log/checkout/snapshot.json")
        )
        if checkout
        else {}
    )
    starts = [
        snapshot[key]
        for key in ("sessions", "intents", "orders")
        if isinstance(snapshot.get(key), list)
    ]
    start_count = snapshot.get(
        "checkoutStartCount", sum(map(len, starts)) if starts else ""
    )
    if type(start_count) is not int or start_count < 0:
        start_count = ""
    docs_source = result_docs_source(result, task["profile"], context)
    git_sha = context["git_sha"] or trial_git_sha(result)
    task_path = as_string(
        as_object(as_object(result.get("config")).get("task")).get("path")
    )
    rewards = extract_rewards(result)
    reward = primary_reward(rewards)
    tokens = token_totals(result)
    archive_cost = native_tools.pop("cost_usd", "")
    if tokens["cost"] == "":
        tokens["cost"] = archive_cost
    trace = trace_metrics(file_path)
    if checkout and trace["calls"] == "" and native_tools.get("native_mcp_calls") != "":
        trace["calls"] = native_tools["native_mcp_calls"]
    if (
        checkout
        and trace["calls"] == ""
        and isinstance(steps := trajectory.get("steps"), list)
    ):
        trace["calls"] = sum(
            as_string(as_object(call).get("function_name")).startswith("mcp__")
            for step in steps
            if isinstance(step, dict)
            and step.get("source") == "agent"
            and not step.get("is_copied_context")
            for call in step.get("tool_calls") or []
        )
    validation = validation_metrics(file_path)
    if (
        judge_available := as_number(rewards.get("quality_judge_available"))
    ) is not None:
        validation["quality_judge_available"] = judge_available
    passing_reward = pass_reward(task["task_family"], rewards, reward)
    passed = isinstance(passing_reward, int | float) and passing_reward >= 1
    used_mcp = isinstance(trace["calls"], int | float) and trace["calls"] > 0
    trace_clean = (
        isinstance(trace["denied"], int | float)
        and trace["denied"] == 0
        and isinstance(trace["errors"], int | float)
        and trace["errors"] == 0
    )
    # An agent timeout or context overflow is the agent's own result when the
    # verifier still graded the trial; every other exception is infrastructure.
    agent_owned = (
        checkout
        and as_string(exception_info.get("exception_type")) in AGENT_OWN_EXCEPTIONS
        and bool(rewards)
    )
    # Any other exception still leaves a violation the verifier saw (money
    # moved when it should not have) as the agent's result: a rerun could not
    # undo it, so it is not hidden as an infrastructure error.
    agent_owned = agent_owned or (
        checkout
        and bool(rewards)
        and not passed
        and checkout_violation(as_string(checkout_details.get("reason")))
    )
    infra_error = bool(exception_info and not agent_owned) or evidence_missing
    outcome = (
        "execution_error" if infra_error else "passed" if passed else "verifier_failed"
    )

    return {
        "run_id": context["run_id"],
        "pair_id": pair_id_from_trial(result),
        "job_name": context["job_name"],
        "source_job": context.get("source_job", context["job_name"]),
        "trial_name": result["trial_name"],
        "task_name": result["task_name"],
        "task_family": task["task_family"],
        "profile": task["profile"],
        "agent": as_string(agent_info.get("name")),
        "model": as_string(model_info.get("name")),
        "attempt_index": 0,
        "reward": reward,
        "passed": passed,
        "quality": (
            value
            if not evidence_missing
            and (value := as_number(rewards.get("quality"))) is not None
            else ""
        ),
        "mcp_used": used_mcp,
        "mcp_trace_clean": trace_clean,
        "eligible": (
            bool(checkout_details) and not infra_error
            if checkout
            else passed and used_mcp and trace_clean
        ),
        "outcome": outcome,
        **validation,
        "exception_type": as_string(exception_info.get("exception_type")),
        "exception_message": as_string(exception_info.get("exception_message")),
        "started_at": as_string(result.get("started_at")),
        "finished_at": as_string(result.get("finished_at")),
        "duration_sec": duration_sec(
            {
                "started_at": result.get("started_at"),
                "finished_at": result.get("finished_at"),
            },
        ),
        "environment_setup_duration_sec": duration_sec(result.get("environment_setup")),
        "agent_setup_duration_sec": duration_sec(result.get("agent_setup")),
        "agent_execution_duration_sec": duration_sec(result.get("agent_execution")),
        "verifier_duration_sec": duration_sec(result.get("verifier")),
        "input_tokens": tokens["input"],
        "cache_tokens": tokens["cache"],
        "output_tokens": tokens["output"],
        "model_turns": (
            turns
            if checkout and (turns := trajectory_model_turns(trajectory)) != ""
            else model_turns(result, file_path)
        ),
        "mcp_calls": trace["calls"],
        "mcp_denied_calls": trace["denied"],
        "mcp_latency_ms": trace["latency"],
        "cost_usd": tokens["cost"],
        "task_checksum": as_string(result.get("task_checksum")),
        "git_sha": git_sha,
        "dataset_digest": dataset_digest(result["task_name"], git_sha),
        "harbor_version": context.get("harbor_version", ""),
        "agent_version": as_string(agent_info.get("version")),
        "docs_source": docs_source,
        "mcp_target_id": context["mcp_target_id"] or trace["target_id"],
        "result_path": str(file_path),
        "rewards": rewards,
        **(
            {
                **checkout_prompt_metadata(result["task_name"], task_path),
                **checkout_classification(
                    result["task_name"], task_path, passing_reward, checkout_details
                ),
                "task_metadata_source": checkout_task_source(
                    result["task_name"], task_path
                )[1],
                "observed_method": as_string(checkout_details.get("observed_method")),
                "observed_methods": json.dumps(
                    checkout_details.get("observed_methods", [])
                ),
                "checkout_stage": as_string(checkout_details.get("checkout_stage")),
                "payment_method": as_string(checkout_details.get("payment_method")),
                "payment_provider_type": as_string(
                    checkout_details.get("payment_provider_type")
                ),
                "verification_reason": as_string(checkout_details.get("reason")),
                "extra_checkout_attempts": checkout_details.get(
                    "extra_checkout_attempts"
                ),
                "trajectory_duration_sec": efficiency.get(
                    "trajectory_duration_sec", ""
                ),
                "efficiency_model_turns": efficiency.get("model_turns", ""),
                "decoy_uses": efficiency.get("decoy_uses", ""),
                **tool_metrics,
                **native_tools,
                "total_tool_calls": efficiency.get(
                    "tool_calls", tool_metrics.get("total_tool_calls", "")
                ),
                "checkout_start_count": start_count,
                "credentialed_payment_request_count": snapshot.get(
                    "paymentAttemptCount", ""
                ),
                "shipping_address_match": checkout_details.get(
                    "shipping_address_match", ""
                ),
                "shipping_mismatched_fields": json.dumps(
                    checkout_details["shipping_mismatched_fields"]
                )
                if isinstance(checkout_details.get("shipping_mismatched_fields"), list)
                else "",
                "order_match": checkout_details.get("order_match", ""),
                "order_mismatched_fields": json.dumps(
                    checkout_details["order_mismatched_fields"]
                )
                if isinstance(checkout_details.get("order_mismatched_fields"), list)
                else "",
                "trajectory_path": str(file_path.parent / "agent/trajectory.json")
                if trajectory
                else "",
                "quality_unavailable": (
                    "missing_merchant_snapshot"
                    if evidence_missing
                    else as_string(efficiency.get("unavailable"))
                ),
            }
            if checkout
            else {}
        ),
    }


def assign_attempt_indexes(rows: list[JsonObject]) -> list[JsonObject]:
    """Number each task's attempts in start order; trial names are opaque."""
    counts: dict[str, int] = {}
    sorted_rows = sorted(
        rows, key=lambda row: (str(row.get("started_at", "")), str(row["trial_name"]))
    )
    for row in sorted_rows:
        key = "\0".join(
            str(row.get(field, ""))
            for field in ("task_name", "agent", "model", "prompt_condition")
        )
        if str(row.get("task_name", "")).startswith(CHECKOUT_PREFIXES):
            key += "\0" + str(row.get("profile", ""))
        counts[key] = counts.get(key, 0) + 1
        row["attempt_index"] = counts[key]
    return sorted_rows


def replace_errored_trials(
    rows: list[JsonObject], job_order: list[str] | None = None
) -> list[JsonObject]:
    """Drop execution errors that a rerun replaces, one for one.

    A rerun is a clean trial (outcome not execution_error) from a later --job
    for the same task, agent, model and profile. Each rerun replaces one
    errored trial from an earlier job; errors without a rerun stay counted.
    """
    order = {name: index for index, name in enumerate(job_order or [])}

    def key(row: JsonObject) -> tuple[str, ...]:
        return tuple(
            str(row.get(field, ""))
            for field in ("task_name", "agent", "model", "profile")
        )

    def position(row: JsonObject) -> int:
        return order.get(str(row.get("source_job", "")), 0)

    reruns: dict[tuple[str, ...], list[int]] = {}
    for row in rows:
        if row.get("outcome") != "execution_error":
            reruns.setdefault(key(row), []).append(position(row))
    for positions in reruns.values():
        positions.sort()
    dropped: set[int] = set()
    for index, row in sorted(enumerate(rows), key=lambda item: position(item[1])):
        if row.get("outcome") != "execution_error":
            continue
        positions = reruns.get(key(row), [])
        later = next((p for p in positions if p > position(row)), None)
        if later is not None:
            positions.remove(later)
            dropped.add(index)
    return [row for index, row in enumerate(rows) if index not in dropped]


def reward_columns(rows: list[JsonObject]) -> list[str]:
    keys = sorted({key for row in rows for key in row["rewards"]})
    return [f"verifier_reward_{key}" for key in keys]


def trial_csv_rows(rows: list[JsonObject]) -> list[JsonObject]:
    csv_rows = []
    for row in rows:
        csv_row = {key: value for key, value in row.items() if key != "rewards"}
        csv_row.update(
            {f"verifier_reward_{key}": value for key, value in row["rewards"].items()},
        )
        csv_rows.append(csv_row)
    return csv_rows


def csv_value(value: Any) -> Any:
    if isinstance(value, bool):
        return str(value).lower()
    if value is None:
        return ""
    return value


def write_csv(file_path: Path, columns: list[str], rows: list[JsonObject]) -> None:
    frame = pd.DataFrame(
        [{key: csv_value(row.get(key, "")) for key in columns} for row in rows],
        columns=columns,
    )
    frame.to_csv(file_path, index=False)


def summarize_rows(rows: list[JsonObject]) -> list[JsonObject]:
    if not rows:
        return []

    frame = pd.DataFrame(rows)
    frame["_passed"] = frame["passed"].astype(int)
    frame["_eligible"] = frame["eligible"].astype(int)
    frame["_error"] = frame["exception_type"].astype(bool).astype(int)
    checkout_mask = frame["task_family"].str.startswith(CHECKOUT_PREFIXES)
    frame.loc[checkout_mask, "_error"] = (
        frame.loc[checkout_mask, "outcome"].eq("execution_error").astype(int)
    )
    # Checkout rates and quality count clean trials only: infrastructure errors
    # are rerun, not the agent's results. Other suites count every trial.
    counted = ~checkout_mask | frame["_error"].eq(0)
    frame["_counted"] = counted.astype(int)
    frame["_passed_counted"] = frame["_passed"] * frame["_counted"]
    frame["_reward"] = pd.to_numeric(frame["reward"], errors="coerce").where(counted)
    frame["_quality"] = pd.to_numeric(frame["quality"], errors="coerce").where(counted)
    checkout_columns = [key for key in CHECKOUT_SUMMARY_COLUMNS if key in frame]
    frame[checkout_columns] = frame[checkout_columns].fillna("")
    telemetry_columns = [
        "input_tokens",
        "cache_tokens",
        "output_tokens",
        "cost_usd",
        "model_turns",
        "mcp_calls",
        "mcp_denied_calls",
        "mcp_latency_ms",
    ]
    for column in telemetry_columns:
        numeric = pd.to_numeric(frame[column], errors="coerce")
        frame[f"_known_{column}"] = numeric.notna().astype(int)
        frame[column] = numeric.fillna(0)

    group_columns = [
        "model",
        "agent",
        "task_name",
        "task_family",
        "profile",
        *checkout_columns,
    ]
    summary = (
        frame.groupby(group_columns, as_index=False, sort=False)
        .agg(
            run_id=("run_id", "first"),
            job_name=("job_name", "first"),
            n_trials=("trial_name", "size"),
            n_clean=("_counted", "sum"),
            n_passed=("_passed_counted", "sum"),
            n_eligible=("_eligible", "sum"),
            n_errors=("_error", "sum"),
            mean_reward=("_reward", "mean"),
            n_quality_scored=("_quality", "count"),
            mean_quality=("_quality", "mean"),
            median_quality=("_quality", "median"),
            quality_at_k=("_quality", "max"),
            input_tokens=("input_tokens", "sum"),
            cache_tokens=("cache_tokens", "sum"),
            output_tokens=("output_tokens", "sum"),
            model_turns=("model_turns", "sum"),
            mcp_calls=("mcp_calls", "sum"),
            mcp_denied_calls=("mcp_denied_calls", "sum"),
            mcp_latency_ms=("mcp_latency_ms", "sum"),
            cost_usd=("cost_usd", "sum"),
            **{
                f"_known_{column}": (f"_known_{column}", "sum")
                for column in telemetry_columns
            },
        )
        .assign(
            pass_rate=lambda data: (
                data["n_passed"] / data["n_clean"].replace(0, float("nan"))
            ),
            eligible_rate=lambda data: data["n_eligible"] / data["n_trials"],
            quality_coverage=lambda data: (
                data["n_quality_scored"] / data["n_clean"].replace(0, float("nan"))
            ),
        )
        .sort_values(["model", "task_name", "profile"], kind="stable")
    )
    for column in (
        "pass_rate",
        "quality_coverage",
        "mean_reward",
        "mean_quality",
        "median_quality",
        "quality_at_k",
    ):
        summary[column] = (
            summary[column].astype(object).where(summary[column].notna(), "")
        )
    checkout = summary["task_family"].str.startswith(CHECKOUT_PREFIXES)
    for column in telemetry_columns:
        complete = summary[f"_known_{column}"] == summary["n_trials"]
        # A partial total is not the total for the checkout group.
        summary[column] = summary[column].where(~checkout | complete, "")
    results = summary[[*SUMMARY_COLUMNS, *checkout_columns]].to_dict("records")
    for result in results:
        if str(result["task_family"]).startswith(CHECKOUT_PREFIXES):
            n_clean = int(result["n_clean"])
            # Infrastructure errors are rerun, not counted as the agent's results.
            result["pass_5"], result["pass_at_5"] = checkout_pass_at_k(
                n_clean, int(result["n_passed"])
            )
            # Do not average failures with zero quality while omitting unscored passes.
            if result["n_quality_scored"] < n_clean:
                for column in ("mean_quality", "median_quality", "quality_at_k"):
                    result[column] = ""
    return results


def summarize_quality(rows: list[JsonObject]) -> list[JsonObject]:
    if not rows:
        return []

    frame = pd.DataFrame(rows)
    frame["_checkout"] = frame["task_family"].str.startswith(CHECKOUT_PREFIXES)
    # Checkout quality counts clean trials only, as its pass rates do.
    counted = ~frame["_checkout"] | clean_trials(frame)
    frame["_counted"] = counted.astype(int)
    frame["_quality"] = pd.to_numeric(frame["quality"], errors="coerce").where(counted)
    group_columns = ["run_id", "job_name", "model", "agent", "profile"]
    columns = QUALITY_SUMMARY_COLUMNS
    if frame["_checkout"].any():
        # Directed and discover trials must never share a suite-level average.
        frame["prompt_condition"] = frame["prompt_condition"].fillna("")
        group_columns = [*group_columns, "prompt_condition"]
        columns = [*columns, "prompt_condition"]
        if "mpp_client_profile" in frame:
            frame["mpp_client_profile"] = frame["mpp_client_profile"].fillna("")
            group_columns = [*group_columns, "mpp_client_profile"]
            columns = [*columns, "mpp_client_profile"]
        if "payment_tools" in frame:
            frame["payment_tools"] = frame["payment_tools"].fillna(False).astype(bool)
            group_columns = [*group_columns, "payment_tools"]
            columns = [*columns, "payment_tools"]
    task_quality = frame.groupby(
        [*group_columns, "task_family"], as_index=False, sort=False
    ).agg(quality_at_k=("_quality", "max"))
    summary = (
        frame.groupby(group_columns, as_index=False, sort=False)
        .agg(
            n_tasks=("task_family", "nunique"),
            n_trials=("trial_name", "size"),
            n_clean=("_counted", "sum"),
            n_quality_scored=("_quality", "count"),
            mean_quality=("_quality", "mean"),
            median_quality=("_quality", "median"),
            _checkout=("_checkout", "max"),
        )
        .merge(
            task_quality.groupby(group_columns, as_index=False, sort=False).agg(
                quality_at_k=("quality_at_k", "mean")
            ),
            on=group_columns,
            how="left",
            validate="one_to_one",
        )
        .assign(
            quality_coverage=lambda data: (
                data["n_quality_scored"] / data["n_clean"].replace(0, float("nan"))
            )
        )
    )
    incomplete = summary["_checkout"] & (
        summary["n_quality_scored"] < summary["n_clean"]
    )
    for column in ("mean_quality", "median_quality", "quality_at_k"):
        summary[column] = (
            summary[column]
            .astype(object)
            .where(summary[column].notna() & ~incomplete, "")
        )
    summary["quality_coverage"] = (
        summary["quality_coverage"]
        .astype(object)
        .where(summary["quality_coverage"].notna(), "")
    )
    return summary[columns].to_dict("records")


def write_summary_json(
    file_path: Path,
    job_dirs: list[Path],
    run_id: str,
    trials: list[JsonObject],
    summary: list[JsonObject],
    quality_summary: list[JsonObject],
) -> None:
    reward_keys = sorted({key for row in trials for key in row["rewards"]})
    file_path.write_text(
        f"{
            json.dumps(
                {
                    'schema_version': 1,
                    'run_id': run_id,
                    'job_dir': str(job_dirs[0]),
                    'job_dirs': [str(job_dir) for job_dir in job_dirs],
                    'exported_at': datetime.now().astimezone().isoformat(),
                    'n_trials': len(trials),
                    'reward_keys': reward_keys,
                    'summary': summary,
                    'quality_summary': quality_summary,
                },
                indent=2,
            )
        }\n",
    )


def export_results(
    job_dir: str | Path | Sequence[str | Path],
    run_id: str | None = None,
    out_dir: str | Path | None = None,
    replace_errors: bool = False,
) -> dict[str, Any]:
    """Export one or more Harbor jobs as one result set.

    With several jobs, trials keep their own job in source_job and share one
    run_id and job_name, so reruns group with the trials they rerun. With
    replace_errors, an execution error is dropped when a clean trial of the
    same task, agent, model and profile exists in any of the jobs.
    """
    job_dirs = [job_dir] if isinstance(job_dir, str | Path) else list(job_dir)
    if not job_dirs:
        msg = "At least one job directory is required"
        raise ValueError(msg)
    job_paths = [Path(path).resolve() for path in job_dirs]
    for job_path in job_paths:
        if not job_path.exists():
            msg = f"Job directory not found: {job_path}"
            raise FileNotFoundError(msg)

    metadatas = [read_metadata(job_path) for job_path in job_paths]
    run_ids = [
        default_run_id(job_path, metadata)
        for job_path, metadata in zip(job_paths, metadatas, strict=True)
    ]
    effective_run_id = run_id or "+".join(dict.fromkeys(run_ids))
    combined_job_name = (
        job_paths[0].name
        if len(job_paths) == 1
        else "+".join(dict.fromkeys(source_job_name(path) for path in job_paths))
    )
    out_path = (
        Path(out_dir).resolve() if out_dir else default_out_dir(job_paths[0]).resolve()
    )
    rows: list[JsonObject] = []
    for job_path, metadata in zip(job_paths, metadatas, strict=True):
        context = {
            **build_context(job_path, effective_run_id, metadata),
            "job_name": combined_job_name,
        }
        rows.extend(
            row
            for file_path in result_files(job_path)
            if (row := parse_trial_result(file_path, context)) is not None
        )
    fallback = sorted(
        {
            row["task_name"]
            for row in rows
            if row.get("task_metadata_source") == "working_copy_fallback"
        }
    )
    if fallback:
        print(
            f"warning: {len(fallback)} staged task snapshot(s) are missing; "
            "read their metadata from tasks/<task_name>/task.toml in this checkout",
            file=sys.stderr,
        )
    if replace_errors:
        rows = replace_errored_trials(
            rows, [source_job_name(path) for path in job_paths]
        )
    trials = assign_attempt_indexes(rows)
    summary = summarize_rows(trials)
    quality_summary = summarize_quality(trials)
    family_summary = summarize_checkout_families(trials)

    out_path.mkdir(parents=True, exist_ok=True)
    if family_summary:
        write_csv(
            out_path / "checkout_summary.csv", CHECKOUT_FAMILY_COLUMNS, family_summary
        )
    write_csv(
        out_path / "trials.csv",
        [
            *TRIAL_COLUMNS,
            *(
                CHECKOUT_TRIAL_COLUMNS
                if any(
                    row["task_family"].startswith(CHECKOUT_PREFIXES) for row in trials
                )
                else []
            ),
            *reward_columns(trials),
        ],
        trial_csv_rows(trials),
    )
    write_csv(
        out_path / "summary.csv",
        [
            *SUMMARY_COLUMNS,
            *(
                CHECKOUT_SUMMARY_COLUMNS
                if any("scenario_id" in row for row in summary)
                else []
            ),
            *(
                ["pass_5", "pass_at_5"]
                if any("pass_5" in row for row in summary)
                else []
            ),
        ],
        summary,
    )
    write_csv(
        out_path / "quality_summary.csv",
        [
            *QUALITY_SUMMARY_COLUMNS,
            *(
                key
                for key in ("prompt_condition", "mpp_client_profile", "payment_tools")
                if any(key in row for row in quality_summary)
            ),
        ],
        quality_summary,
    )
    write_summary_json(
        out_path / "summary.json",
        job_paths,
        effective_run_id,
        trials,
        summary,
        quality_summary,
    )

    return {
        "run_id": effective_run_id,
        "out_dir": str(out_path),
        "trials": trials,
        "summary": summary,
        "quality_summary": quality_summary,
        "checkout_summary": family_summary,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="results:export",
        description="Export Harbor trial results to CSV and JSON.",
    )
    parser.add_argument(
        "--job",
        action="append",
        required=True,
        help=(
            "Harbor job directory, for example jobs/<job-name>; repeat to export "
            "several jobs, such as a run and its reruns, as one result set"
        ),
    )
    parser.add_argument(
        "--replace-errors",
        action="store_true",
        help=(
            "Drop an execution_error trial when a clean trial of the same task, "
            "agent, model and profile exists in any --job"
        ),
    )
    parser.add_argument("--run-id", help="Run id to write into exports")
    parser.add_argument("--out-dir", help="Output directory")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    result = export_results(
        args.job,
        run_id=args.run_id,
        out_dir=args.out_dir,
        replace_errors=args.replace_errors,
    )
    print(f"Exported {len(result['trials'])} trials to {result['out_dir']}")


if __name__ == "__main__":
    main()
