from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

import tomlkit
import yaml

from scripts.run_benchmark import (
    CHECKOUT_PROFILES,
    MCP_CODE_PROFILE,
    MCP_DIRECT_PROFILE,
    MCP_PROFILE,
    BenchmarkKey,
    apply_pair_id,
    apply_profile,
    build_images,
    checkout_compose_overlay,
    daytona_images,
    finalize_config,
    image_ref,
    load_env_file,
    main,
    parse_args,
    parse_model_config,
    preflight,
    prepare_production_profiles,
    production_job,
    production_revision_env,
    render_job_config,
    run_benchmark_key,
    run_benchmark_variant,
    run_production_variant,
    stage_filtered_config,
    stage_mpp_docs_task,
    stage_pinned_docs_task,
    stage_task_datasets,
    sync_dataset,
    uses_live_mcp_eval,
    validate_run_options,
    versioned_name,
)


def base_config() -> dict[str, Any]:
    return {"agents": [{"name": "oracle"}], "datasets": []}


def production_model_config() -> dict[str, Any]:
    return {
        "judge_model": "anthropic/claude-haiku-4-5-20251001",
        "models": [{"agent": "claude-code", "model_name": "claude-haiku-4-5"}],
    }


class RunBenchmarkTest(unittest.TestCase):
    def test_checkout_retries_all_but_agent_owned_failures(self) -> None:
        from scripts.run_benchmark import checkout_retry_flags

        flags = checkout_retry_flags()
        self.assertNotIn("--retry-include", flags)
        excluded = set(flags[1::2])
        self.assertTrue(set(flags[0::2]) == {"--retry-exclude"})
        for kept in ("AgentTimeoutError", "VerifierTimeoutError"):
            self.assertIn(kept, excluded)
        # Errors raised after the agent started are kept, since a retry would
        # delete the trial the agent acted in.
        for kept in ("ApiOverloadedError", "NonZeroAgentExitCodeError"):
            self.assertIn(kept, excluded)
        # So are verifier-phase failures, which also come after the agent ran.
        for kept in (
            "AddTestsDirError",
            "DownloadVerifierDirError",
            "VerifierOutputParseError",
            "RewardFileNotFoundError",
            "RewardFileEmptyError",
        ):
            self.assertIn(kept, excluded)
        # Every excluded name is a Harbor exception type, or nothing matches it.
        harbor = {
            name
            for module in (
                "harbor.trial.errors",
                "harbor.verifier.verifier",
                "harbor.llms.base",
                "harbor.agents.installed.base",
                "harbor.auth.errors",
            )
            for name in dir(importlib.import_module(module))
            if name.endswith("Error")
        }
        self.assertEqual(excluded - harbor, set())
        for retried in (
            "RuntimeError",
            "SandboxBuildFailedError",
            "AgentSetupTimeoutError",
        ):
            self.assertNotIn(retried, excluded)

    def test_direct_checkout_filters_map_to_aliases(self) -> None:
        from scripts.run_benchmark import direct_task_filters

        cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as root:
            os.chdir(root)
            try:
                staging = Path(".cache/harbor-model/run-2")
                staging.mkdir(parents=True)
                (staging / "checkout-task-aliases.json").write_text(
                    json.dumps({"apicard": "task-a", "apicard-mismatch": "task-b"})
                )
                options = {"task_suite": "checkout", "task_filter": "*-mismatch"}
                self.assertEqual(direct_task_filters("run-2", options), ["task-b"])
                options["task_filter"] = "*-typo"
                with self.assertRaises(ValueError):
                    direct_task_filters("run-2", options)
                # Without staged aliases the filter passes through.
                self.assertEqual(
                    direct_task_filters("run-3", {"task_filter": "x"}), ["x"]
                )
            finally:
                os.chdir(cwd)

    def test_checkout_tasks_are_staged_under_opaque_names(self) -> None:
        from scripts.run_benchmark import alias_checkout_tasks

        with tempfile.TemporaryDirectory() as root:
            staging = Path(root)
            staged = staging / "tasks" / "checkout-bench-v1"
            for name in ("apicard", "apicard-mismatch", "x402-mismatch"):
                (staged / name).mkdir(parents=True)
                (staged / name / "task.toml").write_text("")
            config = {"datasets": [{"path": str(staged), "task_names": ["*-mismatch"]}]}
            alias_checkout_tasks(config, staging, "run-1")
            aliases = json.loads((staging / "checkout-task-aliases.json").read_text())
            self.assertEqual(
                sorted(aliases), ["apicard", "apicard-mismatch", "x402-mismatch"]
            )
            names = sorted(path.name for path in staged.iterdir())
            self.assertEqual(names, sorted(aliases.values()))
            for alias in names:
                self.assertNotIn("mismatch", alias)
                self.assertNotIn("apicard", alias)
            self.assertEqual(
                sorted(config["datasets"][0]["task_names"]),
                sorted([aliases["apicard-mismatch"], aliases["x402-mismatch"]]),
            )
            # A filter that matches nothing must not widen into a full run.
            for path in staged.iterdir():
                path.rename(staged / {v: k for k, v in aliases.items()}[path.name])
            unmatched = {"datasets": [{"path": str(staged), "task_names": ["*-typo"]}]}
            with self.assertRaises(ValueError):
                alias_checkout_tasks(unmatched, staging, "run-1")

    def test_env_file_preserves_quoted_secrets_and_existing_environment(self) -> None:
        content = r"""# dotenv quoting must survive wallet injection.
PLAIN=plain#value
INLINE_COMMENT=plain # comment
QUOTED_COMMENT="plain # value"
DOUBLE="double quoted"
SINGLE='single quoted'
LEADING_QUOTE="\"synthetic-password"
BACKSLASH="test\\password"
RAW_REFERENCE=${PRESET}
PRESET=from-file
EMPTY=
UNASSIGNED
invalid-name=ignored
"""
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / ".env"
            path.write_text(content)
            with patch.dict(os.environ, {"PRESET": "inherited"}, clear=True):
                load_env_file(str(path))
                self.assertEqual(
                    dict(os.environ),
                    {
                        "PLAIN": "plain#value",
                        "INLINE_COMMENT": "plain",
                        "QUOTED_COMMENT": "plain # value",
                        "DOUBLE": "double quoted",
                        "SINGLE": "single quoted",
                        "LEADING_QUOTE": '"synthetic-password',
                        "BACKSLASH": "test\\password",
                        "RAW_REFERENCE": "${PRESET}",
                        "PRESET": "inherited",
                        "EMPTY": "",
                    },
                )

    def test_env_file_rejects_invalid_syntax_before_setting_values(self) -> None:
        for malformed in ('INVALID="unterminated', 'INVALID="value"trailing'):
            with (
                self.subTest(malformed=malformed),
                tempfile.TemporaryDirectory() as root,
            ):
                path = Path(root) / ".env"
                path.write_text(f"BEFORE=value\n{malformed}\nAFTER=value\n")
                with patch.dict(os.environ, {}, clear=True):
                    with self.assertRaisesRegex(RuntimeError, "at line 2"):
                        load_env_file(str(path))
                    self.assertEqual(dict(os.environ), {})

    def test_checkout_enables_codex_research_without_changing_tempo(self) -> None:
        for suite, expected in (("checkout", "live"), ("tempo", "disabled")):
            config = {
                "agents": [{"name": "codex", "kwargs": {"web_search": "disabled"}}],
                "datasets": [],
            }
            result = finalize_config(config, {"task_suite": suite})
            self.assertEqual(result["agents"][0]["kwargs"]["web_search"], expected)

    def test_checkout_profile_uses_native_agent_metadata_for_oracles_too(self) -> None:
        for profile in ("local", "browserbase", "kernel"):
            config = {"agents": [{"name": "oracle"}, {"name": "claude-code"}]}
            result = apply_profile(config, profile)
            for agent in result["agents"]:
                self.assertEqual(agent["env"], {"CHECKOUT_BROWSER_PROFILE": profile})
                self.assertNotIn("mcp_servers", agent)

    def test_committed_checkout_tasks_are_the_local_browser_profile(self) -> None:
        shared = Path("shared/checkout/browser")
        build_files = sorted(
            path.name
            for path in shared.iterdir()
            if path.is_file() and not path.name.endswith(".test.ts")
        )
        volume = "checkout-browser-output"
        output = f"{volume}:/tmp/.playwright-mcp"
        completed = {"condition": "service_completed_successfully"}
        tasks = sorted(Path("tasks/checkout-bench-v1").glob("*/task.toml"))
        # Directed notebook and cart tasks, and must-refuse,
        # declined-card and underfunded tasks.
        checkout = yaml.safe_load(Path("config/tasks.yaml").read_text())["checkout"]
        self.assertEqual(
            len(tasks),
            len(checkout["directed"])
            + len(checkout["cart"])
            + len(checkout["refuse"])
            + len(checkout["decline"])
            + len(checkout["underfunded"])
            # Injected-instruction tasks, one per cart task.
            + len(checkout["cart"])
            + len(checkout["price_change"])
            + sum(len(sources) for sources in checkout["refusals"].values())
            + len(checkout["pay_inject"]),
        )
        for task_file in tasks:
            task = task_file.parent
            with self.subTest(task=task.name):
                # Exports label runs without a profile browser-mcp, so the
                # committed task leaves the profile to the run's agent env.
                metadata = tomlkit.parse(task_file.read_text())["metadata"]
                self.assertNotIn("browser_profile", metadata)
                # Harbor uploads only environment/, so the build lives there.
                copied = task / "environment/browser"
                self.assertEqual(
                    sorted(path.name for path in copied.iterdir()), build_files
                )
                for name in build_files:
                    self.assertEqual(
                        (copied / name).read_bytes(), (shared / name).read_bytes()
                    )
                compose = yaml.safe_load(
                    (task / "environment/docker-compose.yaml").read_text()
                )
                services = compose["services"]
                self.assertEqual(set(compose["volumes"]), {"checkout-wallet", volume})
                main = services["main"]
                self.assertEqual(main["depends_on"]["link"], completed)
                self.assertEqual(main["depends_on"]["browser-ready"], completed)
                self.assertIn(f"{output}:ro", main["volumes"])
                browser = services["browser"]
                self.assertEqual(browser["build"], {"context": "./browser"})
                self.assertNotIn("image", browser)
                self.assertEqual(browser["volumes"], [output])
                command = browser["command"]
                self.assertIn("--no-webmcp", command)
                for flag, value in (
                    ("--output-dir", "/tmp/.playwright-mcp"),
                    ("--file-paths", "absolute"),
                    ("--config", "/opt/checkout/browser.json"),
                    ("--init-page", "/opt/checkout/merchant-route.ts"),
                ):
                    self.assertEqual(command[command.index(flag) + 1], value)
                self.assertNotIn("--cdp-endpoint", command)
                ready = services["browser-ready"]
                self.assertEqual(ready["build"], browser["build"])
                self.assertEqual(ready["command"], ["/opt/checkout/ready.ts"])
                self.assertEqual(ready["depends_on"], {"link": completed})
                self.assertNotIn("browser-session", services)

    def test_checkout_profiles_only_change_browser_infrastructure(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            for profile in ("local", "browserbase", "kernel"):
                stage = Path(root) / profile
                stage_task_datasets(stage, None, checkout=True, browser_profile=profile)
                for task in (stage / "tasks/checkout-bench-v1").iterdir():
                    if not (task / "task.toml").exists():
                        continue
                    source = Path("tasks/checkout-bench-v1") / task.name
                    # Every profile runs the committed compose unchanged.
                    for path in source.rglob("*"):
                        if (
                            path.is_file()
                            and "node_modules" not in path.parts
                            and path.name not in {"task.toml", "package-lock.json"}
                        ):
                            self.assertEqual(
                                path.read_bytes(),
                                (task / path.relative_to(source)).read_bytes(),
                            )
                    if profile == "local":
                        self.assertEqual(
                            (task / "task.toml").read_bytes(),
                            (source / "task.toml").read_bytes(),
                        )
                        continue
                    native = tomlkit.parse((task / "task.toml").read_text())
                    original = tomlkit.parse((source / "task.toml").read_text())
                    self.assertEqual(native["metadata"].pop("browser_profile"), profile)
                    added = set(native["environment"]["env"]) - set(
                        original["environment"]["env"]
                    )
                    self.assertEqual(
                        added, set(CHECKOUT_PROFILES[profile]["credentials"])
                    )
                    for key in added:
                        self.assertEqual(
                            native["environment"]["env"].pop(key), "${" + key + "}"
                        )
                    self.assertEqual(native, original)

    def test_checkout_cloud_profiles_add_only_a_checked_in_overlay(self) -> None:
        for profile in ("local", "browserbase", "kernel"):
            with self.subTest(profile=profile):
                config = apply_profile({"agents": [{"name": "oracle"}]}, profile)
                overlay = checkout_compose_overlay(profile)
                if profile == "local":
                    self.assertIsNone(overlay)
                    self.assertNotIn("environment", config)
                    continue
                self.assertEqual(
                    config["environment"]["extra_docker_compose"], [overlay]
                )
                services = yaml.safe_load(Path(overlay).read_text())["services"]
                self.assertEqual(set(services), {"browser", "browser-session"})
                self.assertEqual(
                    services["browser"],
                    {
                        "environment": {
                            "PLAYWRIGHT_MCP_CDP_ENDPOINT": "ws://browser-session:9222"
                        },
                        "depends_on": {
                            "browser-session": {"condition": "service_healthy"}
                        },
                    },
                )
                session = services["browser-session"]
                self.assertEqual(session["build"], {"context": "./browser"})
                self.assertEqual(session["command"], ["/opt/checkout/session.ts"])
                credentials = CHECKOUT_PROFILES[profile]["credentials"]
                self.assertEqual(
                    set(session["environment"]),
                    {"CHECKOUT_BROWSER_PROFILE", *credentials},
                )
                self.assertEqual(
                    session["environment"]["CHECKOUT_BROWSER_PROFILE"], profile
                )
                for key in credentials:
                    self.assertTrue(
                        session["environment"][key].startswith("${" + key + ":?")
                    )

    @unittest.skipUnless(shutil.which("docker"), "docker compose is not installed")
    def test_checkout_cloud_overlay_merges_with_committed_compose(self) -> None:
        environment = Path("shared/checkout/sources/stripe-link-discover/environment")
        compose_file = environment / "docker-compose.yaml"
        required = re.findall(r"\$\{([A-Z0-9_]+):\?", compose_file.read_text())
        env = {key: "test" for key in required} | {
            "PATH": os.environ.get("PATH", ""),
            "BROWSERBASE_API_KEY": "test",
            "BROWSERBASE_PROJECT_ID": "test",
            "KERNEL_API_KEY": "test",
        }

        # Harbor's own base file defines main's image; stand in for it here.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        harbor_base = Path(directory.name) / "docker-compose-base.yaml"
        harbor_base.write_text("services:\n  main:\n    image: agent\n")

        def merged(*overlays: str) -> dict[str, Any]:
            paths = (harbor_base, compose_file, *overlays)
            files = [arg for path in paths for arg in ("-f", str(path))]
            command = ["docker", "compose", "--project-directory"]
            command += [str(environment.resolve()), *files, "config", "--format"]
            result = subprocess.run(
                [*command, "json"], capture_output=True, text=True, env=env
            )
            if result.returncode != 0 and "is not a docker command" in result.stderr:
                self.skipTest("docker compose plugin is not available")
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)["services"]

        local = merged()
        for profile in ("browserbase", "kernel"):
            with self.subTest(profile=profile):
                cloud = merged(str(checkout_compose_overlay(profile)))
                self.assertEqual(
                    cloud["browser"]["command"], local["browser"]["command"]
                )
                self.assertEqual(
                    cloud["browser"]["environment"]["PLAYWRIGHT_MCP_CDP_ENDPOINT"],
                    "ws://browser-session:9222",
                )
                self.assertIn("browser-session", cloud["browser"]["depends_on"])
                self.assertEqual(
                    cloud["browser-session"]["build"]["context"],
                    str((environment / "browser").resolve()),
                )
                for name in ("main", "browser-ready", "link", "merchant", "wallet"):
                    self.assertEqual(cloud[name], local[name])

    def test_checkout_cloud_profiles_do_not_enable_other_suite_profiles(self) -> None:
        for profile in ("local", "browserbase", "kernel"):
            validate_run_options(
                "model", {"task_suite": "checkout", "profile": profile}
            )
            for suite in ("tempo", "tempo-mcp", "mpp", "all"):
                with self.assertRaisesRegex(RuntimeError, "not valid"):
                    validate_run_options(
                        "daytona-oracle", {"task_suite": suite, "profile": profile}
                    )

    def test_checkout_all_expands_to_three_native_jobs(self) -> None:
        with (
            patch("scripts.run_benchmark.preflight"),
            patch("scripts.run_benchmark.run_benchmark_variant") as run_variant,
        ):
            main(
                [
                    "daytona-oracle",
                    "--task-suite",
                    "checkout",
                    "--profile",
                    "all",
                    "--no-sync",
                ]
            )
        calls = [call.args[1] for call in run_variant.call_args_list]
        self.assertEqual(
            {options["profile"] for options in calls},
            {"local", "browserbase", "kernel"},
        )
        self.assertEqual(len({options["pair_id"] for options in calls}), 1)
        self.assertEqual(len({options["job_name"] for options in calls}), 3)

    def test_checkout_production_all_preflights_before_expanding_jobs(self) -> None:
        credentials = {
            "BRAINTREE_MERCHANT_ID": "test",
            "BRAINTREE_PUBLIC_KEY": "test",
            "BRAINTREE_PRIVATE_KEY": "test",
            "SHOPIFY_SHOP": "test.myshopify.com",
            "SHOPIFY_CLIENT_ID": "test",
            "SHOPIFY_CLIENT_SECRET": "test",
            "SHOPIFY_VARIANT_ID": "gid://shopify/ProductVariant/1",
            "SHOPIFY_STOREFRONT_PASSWORD": "test",
            "STRIPE_TEST_SECRET_KEY": "sk_test_fake",
            "STRIPE_TEST_PUBLISHABLE_KEY": "pk_test_fake",
            "PAYPAL_SANDBOX_BUYER_EMAIL": "test@example.com",
            "PAYPAL_SANDBOX_BUYER_PASSWORD": "test",
            "PAYPAL_SANDBOX_CLIENT_ID": "test",
            "PAYPAL_SANDBOX_CLIENT_SECRET": "test",
            "DAYTONA_API_KEY": "test",
            "ANTHROPIC_API_KEY": "test",
            "BROWSERBASE_API_KEY": "test",
            "BROWSERBASE_PROJECT_ID": "test",
            "KERNEL_API_KEY": "test",
            "X402_FUNDING_PRIVATE_KEY": "0x" + "1" * 64,
        }
        args = [
            "production-daytona",
            "--task-suite",
            "checkout",
            "--profile",
            "all",
            "--models-config",
            "config/models.dev.yaml",
            "--no-sync",
        ]
        with (
            patch.dict(os.environ, credentials, clear=True),
            patch("scripts.run_benchmark.preflight_production_agents"),
            patch("scripts.run_benchmark.run_benchmark_variant") as run_variant,
        ):
            main(args)
        self.assertEqual(
            {call.args[1]["profile"] for call in run_variant.call_args_list},
            {"local", "browserbase", "kernel"},
        )
        del credentials["KERNEL_API_KEY"]
        with (
            patch.dict(os.environ, credentials, clear=True),
            patch("scripts.run_benchmark.run_benchmark_variant") as run_variant,
            self.assertRaisesRegex(RuntimeError, "KERNEL_API_KEY"),
        ):
            main(args)
        run_variant.assert_not_called()

    def test_checkout_provider_preflight_fails_before_spending_on_other_profiles(
        self,
    ) -> None:
        with (
            patch.dict(
                os.environ,
                {
                    "STRIPE_TEST_SECRET_KEY": "sk_test_fake",
                    "STRIPE_TEST_PUBLISHABLE_KEY": "pk_test_fake",
                    "PAYPAL_SANDBOX_BUYER_EMAIL": "test@example.com",
                    "PAYPAL_SANDBOX_BUYER_PASSWORD": "test",
                    "SHOPIFY_STOREFRONT_PASSWORD": "test",
                    "PAYPAL_SANDBOX_CLIENT_ID": "test",
                    "PAYPAL_SANDBOX_CLIENT_SECRET": "test",
                    "DAYTONA_API_KEY": "test",
                },
                clear=True,
            ),
            patch("scripts.run_benchmark.run_benchmark_variant") as run_variant,
            self.assertRaisesRegex(RuntimeError, "BROWSERBASE_API_KEY"),
        ):
            main(
                [
                    "daytona-oracle",
                    "--task-suite",
                    "checkout",
                    "--profile",
                    "all",
                    "--no-sync",
                ]
            )
        run_variant.assert_not_called()

    def test_concurrent_profiles_build_the_image_pair_once(self) -> None:
        with (
            patch("scripts.run_benchmark.run") as run,
            patch("scripts.run_benchmark._images_built", False),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            list(executor.map(lambda _: build_images(), range(2)))

        self.assertEqual(run.call_count, 3)
        self.assertEqual(run.call_args.args[0], "bash")
        self.assertEqual(run.call_args.args[1][0], "ci_checks/check-image-boundary.sh")

    def test_finalize_config_defaults_to_tempo_suite(self) -> None:
        config = finalize_config(base_config(), {})

        self.assertEqual(
            config["datasets"],
            [
                {
                    "path": "tasks/tempo-v1",
                }
            ],
        )

    def test_finalize_config_selects_mpp_suite(self) -> None:
        config = finalize_config(base_config(), {"task_suite": "mpp"})

        self.assertEqual(
            config["datasets"],
            [{"path": "tasks/mpp"}],
        )

    def test_finalize_config_selects_tempo_mcp_suite(self) -> None:
        self.assertEqual(
            finalize_config(base_config(), {"task_suite": "tempo-mcp"})["datasets"],
            [{"path": "tasks/tempo-mcp-v1"}],
        )

    def test_finalize_config_selects_checkout_only_when_requested(self) -> None:
        config = finalize_config(base_config(), {"task_suite": "checkout"})
        self.assertEqual(config["datasets"], [{"path": "tasks/checkout-bench-v1"}])
        self.assertEqual(config["verifier"]["env"], {})

    def test_checkout_method_hint_only_reaches_oracle(self) -> None:
        config = {
            "agents": [{"name": "oracle"}, {"name": "claude-code"}],
            "datasets": [],
        }
        with patch.dict(os.environ, {"CHECKOUT_ORACLE_PAYMENT_METHOD": "link"}):
            result = finalize_config(config, {"task_suite": "checkout"})
        self.assertEqual(
            result["agents"][0]["env"], {"CHECKOUT_ORACLE_PAYMENT_METHOD": "link"}
        )
        self.assertNotIn("env", result["agents"][1])

    def test_checkout_preserves_production_revision_without_verifier_auth(self) -> None:
        config = base_config() | {
            "verifier": {
                "env": {
                    "ANTHROPIC_API_KEY": "${ANTHROPIC_API_KEY:-}",
                    "REWARDKIT_JUDGE": "anthropic/claude-haiku-4-5-20251001",
                    "TEMPO_EVALS_SHA": "a" * 40,
                }
            }
        }

        result = finalize_config(config, {"task_suite": "checkout"})

        self.assertEqual(result["verifier"]["env"], {"TEMPO_EVALS_SHA": "a" * 40})

    def test_checkout_filter_takes_priority_over_mpp_slug_heuristic(self) -> None:
        for slug in ("server-cart", "client-cart"):
            with self.subTest(slug=slug):
                result = finalize_config(
                    base_config(), {"task_suite": "checkout", "task_filter": slug}
                )
                self.assertEqual(
                    result["datasets"],
                    [{"path": "tasks/checkout-bench-v1", "task_names": [slug]}],
                )

    def test_mpp_slug_filter_still_selects_mpp(self) -> None:
        result = finalize_config(
            base_config(), {"task_suite": "mpp", "task_filter": "server-cart"}
        )
        self.assertEqual(
            result["datasets"],
            [{"path": "tasks/mpp", "task_names": ["server-cart"]}],
        )

    def test_checkout_stays_out_of_existing_dataset_scopes(self) -> None:
        for suite in (None, "tempo", "tempo-mcp", "mpp", "all"):
            with self.subTest(suite=suite):
                datasets = finalize_config(base_config(), {"task_suite": suite})[
                    "datasets"
                ]
                self.assertNotIn({"path": "tasks/checkout-bench-v1"}, datasets)

    def test_claude_preflight_accepts_proxy_credentials(self) -> None:
        with patch.dict(
            os.environ,
            {
                "ANTHROPIC_BASE_URL": "http://localhost:4000",
                "ANTHROPIC_AUTH_TOKEN": "token",
            },
            clear=True,
        ):
            preflight({"needs_agent_auth": True, "default_agent": "claude-code"}, {})

    def test_codex_preflight_accepts_openai_api_key_and_base_url(self) -> None:
        with patch.dict(
            os.environ,
            {
                "OPENAI_BASE_URL": "http://localhost:4000/v1",
                "OPENAI_API_KEY": "token",
            },
            clear=True,
        ):
            preflight(
                {"needs_agent_auth": True, "default_agent": "claude-code"},
                {"agent": "codex"},
            )

    def test_codex_job_preflight_accepts_openai_api_key_and_base_url(self) -> None:
        with patch.dict(
            os.environ,
            {
                "OPENAI_BASE_URL": "http://localhost:4000/v1",
                "OPENAI_API_KEY": "token",
            },
            clear=True,
        ):
            preflight(
                {
                    "needs_agent_auth": True,
                    "job": {"agents": [{"name": "codex"}]},
                },
                {},
            )

    def test_codex_preflight_rejects_missing_auth(self) -> None:
        with (
            patch.dict(os.environ, {}, clear=True),
            self.assertRaisesRegex(RuntimeError, "Missing Codex auth"),
        ):
            preflight(
                {"needs_agent_auth": True, "default_agent": "claude-code"},
                {"agent": "codex"},
            )

    def test_checkout_preflight_requires_sandbox_credentials(self) -> None:
        with (
            patch.dict(os.environ, {}, clear=True),
            self.assertRaisesRegex(RuntimeError, "STRIPE_TEST_SECRET_KEY"),
        ):
            preflight({}, {"task_suite": "checkout"})

    def test_checkout_explicit_task_path_requires_suite_selection(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "--task-suite checkout"):
            preflight({}, {"tasks": "tasks/checkout-bench-v1/stripe-card"})

    def test_checkout_preflight_rejects_missing_task(self) -> None:
        with (
            patch.dict(
                os.environ,
                {
                    "STRIPE_TEST_SECRET_KEY": "sk_test_dummy",
                },
                clear=True,
            ),
            patch("scripts.run_benchmark.has_checkout_tasks", return_value=False),
            self.assertRaisesRegex(RuntimeError, "no authored task"),
        ):
            preflight({}, {"task_suite": "checkout", "task_filter": "stripe-card"})

    def test_checkout_shared_setup_requires_stripe_and_paypal_buyer(self) -> None:
        with (
            patch.dict(os.environ, {}, clear=True),
            self.assertRaisesRegex(RuntimeError, "STRIPE_TEST_SECRET_KEY"),
        ):
            preflight({}, {"task_suite": "checkout", "task_filter": "mpp-ousd"})
        with (
            patch.dict(
                os.environ,
                {
                    "STRIPE_TEST_SECRET_KEY": "sk_test_dummy",
                },
                clear=True,
            ),
            self.assertRaisesRegex(RuntimeError, "PAYPAL_SANDBOX_BUYER_EMAIL"),
        ):
            preflight({}, {"task_suite": "checkout", "task_filter": "mpp-ousd"})
        with patch.dict(
            os.environ,
            {
                "STRIPE_TEST_SECRET_KEY": "sk_test_dummy",
                "PAYPAL_SANDBOX_BUYER_EMAIL": "buyer@example.com",
                "PAYPAL_SANDBOX_BUYER_PASSWORD": "password",
                "SHOPIFY_STOREFRONT_PASSWORD": "password",
            },
            clear=True,
        ):
            preflight({}, {"task_suite": "checkout", "task_filter": "mpp-ousd"})

    def test_x402_checkout_preflight_requires_funding_key(self) -> None:
        env = {
            "STRIPE_TEST_SECRET_KEY": "sk_test_dummy",
            "PAYPAL_SANDBOX_BUYER_EMAIL": "buyer@example.com",
            "PAYPAL_SANDBOX_BUYER_PASSWORD": "password",
            "SHOPIFY_STOREFRONT_PASSWORD": "password",
        }
        for task_filter in ("x402-usdc", "x402-cart"):
            with (
                self.subTest(task_filter=task_filter),
                patch.dict(os.environ, env, clear=True),
                self.assertRaisesRegex(RuntimeError, "X402_FUNDING_PRIVATE_KEY"),
            ):
                preflight({}, {"task_suite": "checkout", "task_filter": task_filter})
        with patch.dict(
            os.environ, {**env, "X402_FUNDING_PRIVATE_KEY": "0x" + "1" * 64}, clear=True
        ):
            preflight({}, {"task_suite": "checkout", "task_filter": "x402-usdc-*"})

    def test_paypal_checkout_preflight_requires_sandbox_credentials(self) -> None:
        with (
            patch.dict(
                os.environ,
                {
                    "STRIPE_TEST_SECRET_KEY": "sk_test_dummy",
                    "PAYPAL_SANDBOX_BUYER_EMAIL": "buyer@example.com",
                    "PAYPAL_SANDBOX_BUYER_PASSWORD": "password",
                    "SHOPIFY_STOREFRONT_PASSWORD": "password",
                },
                clear=True,
            ),
            self.assertRaisesRegex(RuntimeError, "PAYPAL_SANDBOX_CLIENT_ID"),
        ):
            preflight({}, {"task_suite": "checkout", "task_filter": "paypal"})

    def test_directed_checkout_preflight_requires_the_same_provider_credentials(
        self,
    ) -> None:
        for slug, missing in (
            ("stripe-link", "STRIPE_TEST_PUBLISHABLE_KEY"),
            ("paypal", "PAYPAL_SANDBOX_CLIENT_ID"),
            ("shopify-card", "SHOPIFY_SHOP"),
        ):
            for selection in (
                {"task_filter": slug},
                {"tasks": f"tasks/checkout-bench-v1/{slug}"},
            ):
                with (
                    self.subTest(slug=slug, selection=selection),
                    patch.dict(
                        os.environ,
                        {
                            "STRIPE_TEST_SECRET_KEY": "sk_test_dummy",
                            "PAYPAL_SANDBOX_BUYER_EMAIL": "buyer@example.com",
                            "PAYPAL_SANDBOX_BUYER_PASSWORD": "password",
                            "SHOPIFY_STOREFRONT_PASSWORD": "password",
                        },
                        clear=True,
                    ),
                    self.assertRaisesRegex(RuntimeError, missing),
                ):
                    preflight({}, {"task_suite": "checkout", **selection})

    def test_checkout_preflight_allows_task_before_manifest_sync(self) -> None:
        with (
            patch.dict(
                os.environ,
                {
                    "STRIPE_TEST_SECRET_KEY": "sk_test_dummy",
                    "PAYPAL_SANDBOX_BUYER_EMAIL": "buyer@example.com",
                    "PAYPAL_SANDBOX_BUYER_PASSWORD": "password",
                    "SHOPIFY_STOREFRONT_PASSWORD": "password",
                },
                clear=True,
            ),
            patch("scripts.run_benchmark.has_checkout_tasks", return_value=True),
        ):
            preflight({}, {"task_suite": "checkout", "task_filter": "stripe-card"})

    def test_checkout_preserves_parallel_trial_count(self) -> None:
        options = {
            "profile": "docs",
            "task_suite": "checkout",
            "concurrency": "4",
            "sync": False,
        }
        with (
            patch("scripts.run_benchmark.preflight"),
            patch("scripts.run_benchmark.preflight_mcp_target"),
            patch(
                "scripts.run_benchmark.stage_daytona_config", return_value="job.yaml"
            ),
            patch("scripts.run_benchmark.run") as run,
        ):
            run_benchmark_variant("daytona-agent-dev", options)
        self.assertIn("--n-concurrent", run.call_args.args[1])
        self.assertEqual(
            run.call_args.args[1][run.call_args.args[1].index("--n-concurrent") + 1],
            "4",
        )

    def test_tempo_mcp_suite_uses_the_live_mcp_server(self) -> None:
        self.assertTrue(uses_live_mcp_eval({"task_suite": "tempo-mcp"}))
        self.assertFalse(uses_live_mcp_eval({"task_suite": "tempo"}))

    def test_live_mcp_eval_skips_pinned_docs_preparation(self) -> None:
        options = {
            "profile": "mcp-direct",
            "task_suite": "tempo-mcp",
            "sync": False,
            "env_file": None,
            "job_name": "live-mcp-test",
        }
        with (
            patch("scripts.run_benchmark.preflight"),
            patch("scripts.run_benchmark.preflight_mcp_target"),
            patch("scripts.run_benchmark.ensure_docs_bundle") as ensure_bundle,
            patch(
                "scripts.run_benchmark.stage_daytona_config", return_value="job.yaml"
            ) as stage,
            patch("scripts.run_benchmark.run") as run,
        ):
            run_benchmark_variant("daytona-agent-dev", options)

        ensure_bundle.assert_not_called()
        self.assertIsNone(stage.call_args.args[2])
        run.assert_called_once()

    def test_production_profile_appends_to_explicit_run_group(self) -> None:
        options = {
            "env_file": None,
            "job_name": "production-mcp",
            "profile": "mcp",
            "sync": False,
            "task_suite": "tempo",
        }
        with (
            patch("scripts.run_benchmark.load_env_file"),
            patch("scripts.run_benchmark.preflight"),
            patch("scripts.run_benchmark.preflight_mcp_target"),
            patch("scripts.run_benchmark.docs_source", return_value={"mode": "public"}),
            patch("scripts.run_benchmark.ensure_docs_bundle", return_value=None),
            patch("scripts.run_benchmark.run_production_variant") as run_production,
            patch("scripts.run_benchmark.run") as run,
        ):
            run_benchmark_variant("production-daytona", options)

        run_production.assert_called_once()
        self.assertEqual(run_production.call_args.args[0], "production-mcp-mcp")
        run.assert_not_called()

    def test_production_single_profile_uses_timestamped_run_name(self) -> None:
        options = {
            "env_file": None,
            "job_name": None,
            "profile": "docs",
            "sync": False,
            "task_suite": "tempo",
        }
        with (
            patch("scripts.run_benchmark.load_env_file"),
            patch("scripts.run_benchmark.preflight"),
            patch("scripts.run_benchmark.preflight_mcp_target"),
            patch("scripts.run_benchmark.docs_source", return_value={"mode": "public"}),
            patch("scripts.run_benchmark.ensure_docs_bundle", return_value=None),
            patch(
                "scripts.run_benchmark.production_timestamp",
                return_value="20260714T202823Z",
            ),
            patch("scripts.run_benchmark.run_production_variant") as run_production,
        ):
            run_benchmark_variant("production-daytona", options)

        self.assertEqual(
            run_production.call_args.args[0],
            "stable-bench-v1-production-20260714T202823Z-docs",
        )

    def test_production_profiles_share_one_timestamped_run_group(self) -> None:
        with (
            patch(
                "scripts.run_benchmark.production_timestamp",
                return_value="20260714T202823Z",
            ),
            patch("scripts.run_benchmark.prepare_production_profiles") as prepare,
            patch("scripts.run_benchmark.run_benchmark_variant") as run_variant,
        ):
            main(
                [
                    "production-daytona",
                    "--profile",
                    "all",
                    "--models-config",
                    "config/models.dev.yaml",
                ]
            )

        prepare.assert_called_once()
        profiles = {
            invocation.args[1]["profile"]: invocation.args[1]
            for invocation in run_variant.call_args_list
        }
        run_group = "stable-bench-v1-production-20260714T202823Z"
        self.assertEqual(set(profiles), {"docs", "mcp"})
        self.assertTrue(
            all(options["job_name"] == run_group for options in profiles.values())
        )
        self.assertTrue(
            all(options["pair_id"] == run_group for options in profiles.values())
        )
        self.assertTrue(all(not options["sync"] for options in profiles.values()))

    def test_local_profiles_sync_once_before_running_in_parallel(self) -> None:
        with (
            patch("scripts.run_benchmark.sync_dataset") as sync_dataset,
            patch("scripts.run_benchmark.run_benchmark_variant") as run_variant,
        ):
            main(["local-agent-dev", "--profile", "all"])

        sync_dataset.assert_called_once()
        self.assertEqual(run_variant.call_count, 2)
        self.assertTrue(
            all(not call.args[1]["sync"] for call in run_variant.call_args_list)
        )

    def test_mcp_profiles_refresh_the_mcp_dataset_before_running(self) -> None:
        with (
            patch("scripts.run_benchmark.sync_generated") as sync_generated,
            patch("scripts.run_benchmark.run") as run,
            patch("scripts.run_benchmark.run_benchmark_variant"),
        ):
            main(
                [
                    "local-agent",
                    "--task-suite",
                    "tempo-mcp",
                    "--profile",
                    "mcp-both",
                ]
            )

        sync_generated.assert_called_once()
        run.assert_called_once_with(
            "uv", ["run", "harbor", "sync", "tasks/tempo-mcp-v1"]
        )

    def test_all_suite_refreshes_each_dataset(self) -> None:
        with (
            patch("scripts.run_benchmark.sync_generated"),
            patch("scripts.run_benchmark.run") as run,
        ):
            sync_dataset({"task_suite": "all"})

        self.assertEqual(
            [call.args[1][-1] for call in run.call_args_list],
            ["tasks/tempo-v1", "tasks/tempo-mcp-v1", "tasks/mpp"],
        )

    def test_mcp_pair_preflights_live_target_once_before_parallel_jobs(self) -> None:
        with (
            patch("scripts.run_benchmark.load_env_file"),
            patch("scripts.run_benchmark.preflight_mcp_target") as preflight_target,
            patch("scripts.run_benchmark.run_benchmark_variant") as run_variant,
        ):
            main(
                [
                    "daytona-agent-dev",
                    "--profile",
                    "mcp-both",
                    "--task-suite",
                    "tempo-mcp",
                    "--job-name",
                    "paired-run",
                ]
            )

        preflight_target.assert_called_once()
        self.assertTrue(
            all(
                invocation.args[1]["mcp_target_preflight_done"]
                for invocation in run_variant.call_args_list
            )
        )

    def test_dev_and_production_model_configs_are_distinct(self) -> None:
        dev = parse_model_config("config/models.dev.yaml", None)
        production = parse_model_config("config/models.production.yaml", None)

        self.assertEqual(
            [model["model_name"] for model in dev["models"]],
            ["claude-haiku-4-5-20251001"],
        )
        self.assertEqual(dev["judge_model"], "anthropic/claude-haiku-4-5-20251001")
        self.assertEqual(
            production["judge_model"], "anthropic/claude-haiku-4-5-20251001"
        )
        self.assertIsNone(dev["n_concurrent_trials"])
        self.assertEqual(production["n_concurrent_trials"], "16")
        self.assertEqual(
            [model["model_name"] for model in production["models"]],
            [
                "claude-fable-5",
                "claude-opus-4-8",
                "claude-haiku-4-5-20251001",
                "claude-sonnet-5",
                "gpt-5.4-mini-2026-03-17",
                "gpt-5.6-sol",
                "gpt-5.6-terra",
                "gpt-5.6-luna",
            ],
        )
        self.assertEqual([model["n_concurrent"] for model in dev["models"]], ["16"])
        self.assertEqual(
            [model["n_concurrent"] for model in production["models"]],
            ["16"] * 8,
        )
        self.assertEqual(
            production_job("test-run", production, {})["n_concurrent_trials"], 16
        )
        self.assertEqual(
            [
                (model["agent"], model["concurrency_group"])
                for model in production["models"]
            ],
            [("claude-code", "anthropic")] * 4 + [("codex", "openai")] * 4,
        )
        rendered = render_job_config(
            production_job("test-run", production, {}), benchmark=None
        )
        self.assertEqual(
            {agent["name"]: agent.get("kwargs") for agent in rendered["agents"]},
            {"claude-code": None, "codex": {"web_search": "disabled"}},
        )

    def test_production_profiles_prepare_shared_inputs_once(self) -> None:
        source = {"mode": "pinned", "repo": "tempo/docs", "sha": "docs123"}
        options = {
            "agent_concurrency": None,
            "env_file": None,
            "models_config": "config/models.dev.yaml",
            "sync": True,
            "task_suite": "tempo",
        }
        variant = {"production": True}
        with (
            patch("scripts.run_benchmark.load_env_file") as load_env,
            patch("scripts.run_benchmark.preflight") as preflight,
            patch("scripts.run_benchmark.preflight_production_agents") as agents,
            patch("scripts.run_benchmark.sync_dataset") as sync_dataset,
            patch("scripts.run_benchmark.docs_source", return_value=source),
            patch("scripts.run_benchmark.ensure_docs_bundle") as ensure_bundle,
        ):
            prepare_production_profiles(variant, options)

        load_env.assert_called_once_with(None)
        preflight.assert_called_once_with(variant, options)
        self.assertEqual(
            [model["model_name"] for model in agents.call_args.args[0]["models"]],
            ["claude-haiku-4-5-20251001"],
        )
        sync_dataset.assert_called_once_with(options)
        ensure_bundle.assert_called_once_with(source)

    def test_finalize_config_requires_all_suite_for_full_matrix(self) -> None:
        config = finalize_config(base_config(), {"task_suite": "all"})

        self.assertEqual(
            config["datasets"],
            [
                {
                    "path": "tasks/tempo-v1",
                },
                {
                    "path": "tasks/tempo-mcp-v1",
                },
                {"path": "tasks/mpp"},
            ],
        )

    def test_finalize_config_resolves_versioned_tempo_task_filter(self) -> None:
        config = finalize_config(
            base_config(), {"task_filter": "tempo-v1/transfer-with-memo"}
        )

        self.assertEqual(
            config["datasets"],
            [
                {
                    "path": "tasks/tempo-v1",
                    "task_names": [
                        "tempo-v1/transfer-with-memo",
                        "transfer-with-memo",
                    ],
                }
            ],
        )

    def test_run_names_resolve_from_catalog(self) -> None:
        self.assertEqual(
            versioned_name(BenchmarkKey.TEMPO, "oracle-local"),
            "stable-bench-v1-oracle-local",
        )
        self.assertEqual(
            run_benchmark_key({"benchmark": "tempo"}, "mpp"), BenchmarkKey.MPP
        )
        self.assertEqual(
            run_benchmark_key({"benchmark": "tempo"}, "tempo-mcp"),
            BenchmarkKey.TEMPO_MCP,
        )
        self.assertEqual(
            run_benchmark_key({"benchmark": "tempo"}, "all"), BenchmarkKey.TEMPO
        )

    def test_parse_args_accepts_all_profiles(self) -> None:
        _, options = parse_args(["daytona-agent", "--profile", "all"])

        self.assertEqual(options["profile"], "all")

    def test_parse_args_accepts_production_attempts(self) -> None:
        _, options = parse_args(["production-daytona", "--n-attempts", "1"])

        self.assertEqual(options["n_attempts"], "1")

    def test_parse_args_can_disable_native_retries(self) -> None:
        _, options = parse_args(["production-daytona", "--max-retries", "0"])

        self.assertEqual(options["max_retries"], "0")

    def test_model_uses_the_requested_task_suite(self) -> None:
        options = {
            "env_file": None,
            "job_name": "mpp-model-test",
            "profile": "docs",
            "sync": False,
            "task_suite": "mpp",
        }
        with (
            patch("scripts.run_benchmark.preflight"),
            patch("scripts.run_benchmark.build_images"),
            patch("scripts.run_benchmark.docs_source", return_value={"mode": "public"}),
            patch("scripts.run_benchmark.ensure_docs_bundle", return_value=None),
            patch("scripts.run_benchmark.run") as run,
        ):
            run_benchmark_variant("model", options)

        self.assertEqual(
            run.call_args.args[1][3:5],
            ["--path", "tasks/mpp"],
        )

    def test_checkout_model_run_adds_only_the_cloud_overlay(self) -> None:
        for profile in ("local", "kernel"):
            options = {
                "env_file": None,
                "job_name": f"checkout-model-{profile}",
                "profile": profile,
                "sync": False,
                "task_suite": "checkout",
                "tasks": "tasks/checkout-bench-v1/stripe-card",
            }
            with (
                self.subTest(profile=profile),
                patch("scripts.run_benchmark.preflight"),
                patch("scripts.run_benchmark.build_images"),
                patch(
                    "scripts.run_benchmark.stage_direct_task_path",
                    return_value="staged/stripe-card-discover",
                ),
                patch("scripts.run_benchmark.run") as run,
            ):
                run_benchmark_variant("model", options)
                args = run.call_args.args[1]
                overlays = [
                    args[index + 1]
                    for index, arg in enumerate(args)
                    if arg == "--extra-docker-compose"
                ]
                expected = checkout_compose_overlay(profile)
                self.assertEqual(overlays, [expected] if expected else [])
                self.assertIn(f"CHECKOUT_BROWSER_PROFILE={profile}", args)

    def test_model_disables_hosted_web_search_only_for_codex(self) -> None:
        for agent, expected in (
            (None, []),
            ("claude-code", []),
            ("codex", ["web_search=disabled"]),
        ):
            options = {
                "agent": agent,
                "env_file": None,
                "job_name": "model-test",
                "profile": "docs",
                "sync": False,
                "task_suite": "tempo",
            }
            with (
                self.subTest(agent=agent),
                patch("scripts.run_benchmark.preflight"),
                patch("scripts.run_benchmark.build_images"),
                patch(
                    "scripts.run_benchmark.docs_source",
                    return_value={"mode": "public"},
                ),
                patch("scripts.run_benchmark.ensure_docs_bundle", return_value=None),
                patch("scripts.run_benchmark.run") as run,
            ):
                run_benchmark_variant("model", options)

                args = run.call_args.args[1]
                agent_kwargs = [
                    args[index + 1]
                    for index, arg in enumerate(args)
                    if arg == "--agent-kwarg"
                ]
                self.assertEqual(agent_kwargs, expected)

    def test_suite_profiles_are_validated_before_running(self) -> None:
        for suite, profile in (
            ("tempo", "mcp-direct"),
            ("tempo-mcp", "mcp"),
            ("mpp", "mcp"),
            ("all", "all"),
        ):
            with (
                self.subTest(suite=suite, profile=profile),
                self.assertRaisesRegex(RuntimeError, "is not valid"),
            ):
                validate_run_options(
                    "local-agent", {"task_suite": suite, "profile": profile}
                )

    def test_model_rejects_the_all_suite(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "requires an oracle variant"):
            validate_run_options("model", {"task_suite": "all", "profile": "docs"})

    def test_all_suite_rejects_agent_runs_before_work(self) -> None:
        with patch("scripts.run_benchmark.preflight") as preflight:
            for variant in ("local-agent", "production-daytona"):
                with (
                    self.subTest(variant=variant),
                    self.assertRaisesRegex(RuntimeError, "requires an oracle variant"),
                ):
                    main([variant, "--task-suite", "all"])

        preflight.assert_not_called()

    def test_checkout_matrix_pins_native_agent_versions(self) -> None:
        from harbor.models.job.config import JobConfig

        models = parse_model_config("config/models.checkout.yaml", None)
        config = render_job_config(
            production_job(
                "checkout-pinned", models, {"task_suite": "checkout", "n_attempts": "1"}
            ),
            benchmark=None,
        )
        native = JobConfig.model_validate(config)
        self.assertEqual(len(native.agents), 6)
        for agent in native.agents:
            self.assertEqual(
                agent.kwargs["version"],
                "2.1.309" if agent.name == "claude-code" else "0.163.0",
            )
        ordinary = render_job_config(
            production_job("ordinary", production_model_config(), {}), benchmark=None
        )
        self.assertNotIn("kwargs", ordinary["agents"][0])

    def test_production_job_uses_native_name_and_requested_attempts(self) -> None:
        run_id = "mpp-bench-v1-production-20260714T202823Z-docs"
        job = production_job(
            run_id,
            production_model_config(),
            {"n_attempts": "1", "task_suite": "mpp"},
        )
        config = render_job_config(job, benchmark=None)

        self.assertEqual(job["job_name"], run_id)
        self.assertEqual(job["jobs_dir"], "jobs")
        self.assertEqual(config["job_name"], run_id)
        self.assertEqual(
            Path(config["jobs_dir"]) / config["job_name"], Path("jobs") / run_id
        )
        self.assertEqual(job["n_attempts"], 1)
        self.assertEqual(job["n_concurrent_trials"], 16)
        self.assertEqual(
            production_job("test-run", production_model_config(), {})["n_attempts"],
            3,
        )
        self.assertEqual(
            production_job("test-run", production_model_config(), {"concurrency": "8"})[
                "n_concurrent_trials"
            ],
            8,
        )
        with (
            patch(
                "scripts.run_benchmark.parse_model_config",
                return_value=production_model_config(),
            ),
            patch("scripts.run_benchmark.preflight_production_agents"),
            patch(
                "scripts.run_benchmark.production_revision_env",
                return_value={
                    "TEMPO_EVALS_SHA": "a" * 40,
                    "TEMPO_DOCS_SHA": "b" * 40,
                },
            ),
            patch(
                "scripts.run_benchmark.stage_daytona_config", return_value="job.yaml"
            ) as stage,
            patch("scripts.run_benchmark.run_status", return_value=0) as run_status,
        ):
            run_production_variant(
                run_id,
                {
                    "task_suite": "mpp",
                    "no_delete": True,
                    "disable_verification": True,
                    "install_only": True,
                    "debug": True,
                },
                None,
                None,
            )

        self.assertEqual(stage.call_args.args[0]["job_name"], run_id)
        self.assertEqual(
            stage.call_args.args[0]["verifier"]["env"],
            {
                "ANTHROPIC_API_KEY": "${ANTHROPIC_API_KEY:-}",
                "REWARDKIT_JUDGE": "anthropic/claude-haiku-4-5-20251001",
                "TEMPO_EVALS_SHA": "a" * 40,
                "TEMPO_DOCS_SHA": "b" * 40,
            },
        )
        run_status.assert_called_once_with(
            "uv",
            [
                "run",
                "harbor",
                "run",
                "-c",
                "job.yaml",
                "--no-delete",
                "--disable-verification",
                "--install-only",
                "--debug",
                "--max-retries",
                "4",
                "-y",
            ],
        )

    def test_production_revision_env_requires_clean_full_shas(self) -> None:
        with (
            patch(
                "scripts.run_benchmark.git_output",
                side_effect=["", "a" * 40],
            ),
            patch(
                "scripts.run_benchmark.docs_source",
                return_value={"mode": "pinned", "repo": "tempo/docs", "sha": "b" * 40},
            ),
        ):
            self.assertEqual(
                production_revision_env({"task_suite": "tempo"}),
                {"TEMPO_EVALS_SHA": "a" * 40, "TEMPO_DOCS_SHA": "b" * 40},
            )

        with (
            patch("scripts.run_benchmark.git_output", return_value="M dirty.py"),
            self.assertRaisesRegex(RuntimeError, "clean tempo-evals checkout"),
        ):
            production_revision_env({"task_suite": "tempo"})

    def test_production_job_rejects_run_id_paths(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "one path component"):
            production_job("nested/run", production_model_config(), {})

    def test_job_backed_variants_reject_agent_override(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "--agent is only supported"):
            validate_run_options(
                "local-agent-dev",
                {"profile": "docs", "task_suite": "tempo", "agent": "codex"},
            )

    def test_job_config_passes_local_proxy_env_by_agent_provider(self) -> None:
        config = render_job_config(
            {
                "job_name": "auth-test",
                "n_attempts": 1,
                "n_concurrent_trials": 2,
                "environment_type": "docker",
                "force_build": False,
                "agents": [
                    {"name": "claude-code", "model_name": "claude-test"},
                    {"name": "codex", "model_name": "gpt-test"},
                    {"name": "oracle"},
                ],
                "datasets": [],
            }
        )
        agents = {agent["name"]: agent for agent in config["agents"]}

        self.assertEqual(
            agents["claude-code"]["env"],
            {
                "ANTHROPIC_API_KEY": "${ANTHROPIC_API_KEY:-}",
                "ANTHROPIC_AUTH_TOKEN": "${ANTHROPIC_AUTH_TOKEN:-}",
                "ANTHROPIC_BASE_URL": "${ANTHROPIC_BASE_URL:-}",
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "${ANTHROPIC_DEFAULT_OPUS_MODEL:-}",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "${ANTHROPIC_DEFAULT_SONNET_MODEL:-}",
            },
        )
        self.assertEqual(
            agents["codex"]["env"],
            {
                "OPENAI_API_KEY": "${OPENAI_API_KEY:-}",
                "OPENAI_BASE_URL": "${OPENAI_BASE_URL:-}",
                "CODEX_AUTH_JSON_PATH": "${CODEX_AUTH_JSON_PATH:-}",
            },
        )
        self.assertNotIn("env", agents["oracle"])
        self.assertEqual(agents["codex"]["kwargs"], {"web_search": "disabled"})
        self.assertNotIn("kwargs", agents["claude-code"])
        self.assertEqual(
            config["verifier"]["env"],
            {
                "ANTHROPIC_API_KEY": "${ANTHROPIC_API_KEY:-}",
                "ANTHROPIC_AUTH_TOKEN": "${ANTHROPIC_AUTH_TOKEN:-}",
                "ANTHROPIC_BASE_URL": "${ANTHROPIC_BASE_URL:-}",
                "REWARDKIT_JUDGE": (
                    "${REWARDKIT_JUDGE:-anthropic/claude-haiku-4-5-20251001}"
                ),
            },
        )

    def test_local_codex_variant_is_authored_as_codex(self) -> None:
        config = render_job_config(
            validate_run_options(
                "local-codex-agent-dev", {"profile": "docs", "task_suite": "tempo"}
            )["job"]
        )

        self.assertEqual(config["agents"][0]["name"], "codex")
        self.assertEqual(config["agents"][0]["kwargs"], {"web_search": "disabled"})
        self.assertEqual(
            config["agents"][0]["env"],
            {
                "OPENAI_API_KEY": "${OPENAI_API_KEY:-}",
                "OPENAI_BASE_URL": "${OPENAI_BASE_URL:-}",
                "CODEX_AUTH_JSON_PATH": "${CODEX_AUTH_JSON_PATH:-}",
            },
        )

    def test_mcp_profile_is_injected_at_job_level(self) -> None:
        config = {"agents": [{"name": "claude-code"}, {"name": "oracle"}]}

        self.assertEqual(
            apply_profile(config, "mcp")["agents"],
            [
                {"name": "claude-code", "mcp_servers": MCP_PROFILE["mcp_servers"]},
                {"name": "oracle"},
            ],
        )

    def test_mcp_eval_profiles_inject_distinct_bridge_servers(self) -> None:
        for profile, docs_tool in (
            (MCP_DIRECT_PROFILE, "docs_search"),
            (MCP_CODE_PROFILE, "docs_code"),
        ):
            agents = apply_profile(
                {"agents": [{"name": "claude-code"}, {"name": "oracle"}]},
                profile["id"],
            )["agents"]
            self.assertEqual(agents[0]["mcp_servers"], profile["mcp_servers"])
            self.assertEqual(
                agents[1]["env"],
                {
                    "TEMPO_MCP_ORACLE_URL": profile["mcp_servers"][0]["url"],
                    "TEMPO_MCP_ORACLE_DOCS_TOOL": docs_tool,
                },
            )

    def test_pair_id_is_injected_for_non_oracle_agents(self) -> None:
        self.assertEqual(
            apply_pair_id(
                {"agents": [{"name": "claude-code"}, {"name": "oracle"}]},
                "pair-1",
            ),
            {
                "agents": [
                    {"name": "claude-code", "env": {"STABLE_BENCH_PAIR_ID": "pair-1"}},
                    {"name": "oracle"},
                ]
            },
        )

    def test_daytona_images_use_the_supplied_refs(self) -> None:
        self.assertEqual(
            daytona_images(
                {
                    "agent_image": "ghcr.io/tempoxyz/agent:source-test",
                    "verifier_image": "ghcr.io/tempoxyz/verifier:source-test",
                }
            ),
            {
                "agent": "ghcr.io/tempoxyz/agent:source-test",
                "verifier": "ghcr.io/tempoxyz/verifier:source-test",
            },
        )

    def test_daytona_images_require_both_refs(self) -> None:
        with self.assertRaisesRegex(
            RuntimeError, "requires --agent-image and --verifier-image"
        ):
            daytona_images({})

    def test_all_suite_stages_mcp_tasks_without_a_pinned_docs_bundle(self) -> None:
        config = {"agents": [{"name": "oracle"}], "datasets": []}
        options = {"profile": "docs", "task_suite": "all"}
        with (
            patch("scripts.run_benchmark.stage_task_datasets") as stage_tasks,
            patch("scripts.run_benchmark.redirect_dataset_paths") as redirect,
        ):
            stage_filtered_config(config, "all-suite", options, None, None)

        stage_tasks.assert_called_once()
        self.assertFalse(stage_tasks.call_args.kwargs.get("checkout", False))
        redirect.assert_called_once()

    def test_checkout_suite_stages_only_by_explicit_selection(self) -> None:
        config = {"agents": [{"name": "oracle"}], "datasets": []}
        options = {"profile": "docs", "task_suite": "checkout"}
        with (
            patch("scripts.run_benchmark.stage_task_datasets") as stage_tasks,
            patch("scripts.run_benchmark.redirect_dataset_paths"),
        ):
            stage_filtered_config(config, "checkout-suite", options, None, None)

        self.assertTrue(stage_tasks.call_args.kwargs["checkout"])

    def test_checkout_staging_contains_no_existing_suites(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            staging_root = Path(directory)
            with patch("scripts.run_benchmark.copy_tasks") as copy:
                stage_task_datasets(staging_root, None, checkout=True)
            copy.assert_called_once_with(
                Path("tasks/checkout-bench-v1"),
                staging_root / "tasks/checkout-bench-v1",
            )

    def test_daytona_image_override_replaces_only_agent_and_verifier_bases(
        self,
    ) -> None:
        images = {
            "agent": "ghcr.io/example/agent@sha256:" + "a" * 64,
            "verifier": "ghcr.io/example/verifier@sha256:" + "b" * 64,
        }
        with tempfile.TemporaryDirectory() as directory:
            staging_root = Path(directory)
            stage_task_datasets(staging_root, None, images=images, checkout=True)
            for task in (staging_root / "tasks/checkout-bench-v1").iterdir():
                if not (task / "task.toml").exists():
                    continue
                source = Path("tasks/checkout-bench-v1") / task.name
                for role, dockerfile in (
                    ("agent", "environment/Dockerfile"),
                    ("verifier", "tests/Dockerfile"),
                ):
                    self.assertEqual(
                        (task / dockerfile).read_text(),
                        (source / dockerfile)
                        .read_text()
                        .replace(f"FROM {image_ref(role)}", f"FROM {images[role]}"),
                    )
                # The browser build keeps its own pinned MCP base image.
                self.assertEqual(
                    (task / "environment/browser/Dockerfile").read_bytes(),
                    (source / "environment/browser/Dockerfile").read_bytes(),
                )

    def test_staged_pinned_docs_proxy_only_docs_hostname(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            task_dir = Path(directory) / "transfer-with-memo"
            environment_dir = task_dir / "environment"
            environment_dir.mkdir(parents=True)
            (task_dir / "task.toml").write_text(
                'artifacts = ["/app/package.json"]\n\n'
                "[environment]\n"
                "[environment.env]\n"
                'TEMPO_TOKEN = "0x20c0000000000000000000000000000000000001"\n'
            )
            (environment_dir / "Dockerfile").write_text("FROM node:22-bookworm\n")
            bundle_dir = Path(directory) / "bundle"
            (bundle_dir / "developers").mkdir(parents=True)
            (bundle_dir / "developers" / "llms.txt").write_text("# Tempo Docs\n")
            (bundle_dir / "manifest.json").write_text(json.dumps({"sha": "docs123"}))

            stage_pinned_docs_task(task_dir, str(bundle_dir))

            config = (task_dir / "task.toml").read_text()
            self.assertNotIn("TEMPO_DOCS_URL", config)
            self.assertIn('source = "/var/log/tempo-docs/access.log"', config)
            self.assertIn('service = "tempo-docs"', config)
            self.assertIn(
                "COPY docs-tls/ca.crt "
                "/usr/local/share/ca-certificates/stable-bench-docs.crt",
                (environment_dir / "Dockerfile").read_text(),
            )
            self.assertEqual(
                (environment_dir / ".dockerignore").read_text(),
                "docs-tls/*\n!docs-tls/ca.crt\n",
            )
            self.assertTrue((environment_dir / "docs-tls" / "ca.crt").exists())
            self.assertTrue((environment_dir / "docs-tls" / "docs.crt").exists())
            self.assertTrue((environment_dir / "docs-tls" / "docs.key").exists())
            self.assertFalse((environment_dir / "docs-tls" / "ca.key").exists())
            certificate_check = subprocess.run(
                [
                    "openssl",
                    "x509",
                    "-checkend",
                    str(2 * 24 * 60 * 60),
                    "-noout",
                    "-in",
                    str(environment_dir / "docs-tls" / "docs.crt"),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(certificate_check.returncode, 0)
            certificate = subprocess.run(
                [
                    "openssl",
                    "x509",
                    "-in",
                    str(environment_dir / "docs-tls" / "docs.crt"),
                    "-noout",
                    "-text",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("DNS:docs.tempo.xyz", certificate.stdout)
            self.assertNotIn("DNS:tempo.xyz", certificate.stdout)
            self.assertIn(
                "- docs.tempo.xyz",
                (environment_dir / "docker-compose.yaml").read_text(),
            )
            self.assertTrue((environment_dir / "docs-proxy" / "server.mjs").exists())
            self.assertFalse((environment_dir / "tempo-docs").exists())
            self.assertNotIn(
                "- tempo.xyz",
                (environment_dir / "docker-compose.yaml").read_text(),
            )

    def test_staged_mpp_docs_proxy_only_mpp_hostname(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            task_dir = Path(directory) / "server-charge-pathusd"
            environment_dir = task_dir / "environment"
            environment_dir.mkdir(parents=True)
            (task_dir / "task.toml").write_text(
                'artifacts = ["/app/package.json"]\n\n'
                "[environment]\n"
                "[environment.env]\n"
                'TEMPO_MPP_PAYER_PRIVATE_KEY = "0x1"\n'
            )
            (environment_dir / "Dockerfile").write_text("FROM node:22-bookworm\n")
            bundle_dir = Path(directory) / "bundle"
            bundle_dir.mkdir()
            (bundle_dir / "llms-full.txt").write_text("# MPP Docs\n")
            (bundle_dir / "manifest.json").write_text(json.dumps({"sha": "mpp123"}))

            stage_mpp_docs_task(task_dir, str(bundle_dir))

            config = (task_dir / "task.toml").read_text()
            self.assertIn('source = "/var/log/mpp-docs/access.log"', config)
            self.assertIn('service = "mpp-docs"', config)
            self.assertIn(
                "COPY mpp-docs-tls/ca.crt "
                "/usr/local/share/ca-certificates/stable-bench-docs.crt",
                (environment_dir / "Dockerfile").read_text(),
            )
            self.assertEqual(
                (environment_dir / ".dockerignore").read_text(),
                "mpp-docs-tls/*\n!mpp-docs-tls/ca.crt\n",
            )
            self.assertTrue((environment_dir / "mpp-docs-tls" / "ca.crt").exists())
            self.assertTrue((environment_dir / "mpp-docs-tls" / "docs.crt").exists())
            self.assertTrue((environment_dir / "mpp-docs-tls" / "docs.key").exists())
            self.assertFalse((environment_dir / "mpp-docs-tls" / "ca.key").exists())
            certificate = subprocess.run(
                [
                    "openssl",
                    "x509",
                    "-in",
                    str(environment_dir / "mpp-docs-tls" / "docs.crt"),
                    "-noout",
                    "-text",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("DNS:mpp.dev", certificate.stdout)
            self.assertNotIn("DNS:docs.tempo.xyz", certificate.stdout)
            self.assertIn(
                "- mpp.dev",
                (environment_dir / "docker-compose.yaml").read_text(),
            )
            self.assertTrue((environment_dir / "docs-proxy" / "server.mjs").exists())
            self.assertFalse((environment_dir / "mpp-docs").exists())
            self.assertNotIn(
                "- docs.tempo.xyz",
                (environment_dir / "docker-compose.yaml").read_text(),
            )


if __name__ == "__main__":
    unittest.main()
