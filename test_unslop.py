import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import unslop


class AgentProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_claude_is_the_default_provider(self):
        config = unslop.AgentConfig()

        self.assertEqual(config.provider, "claude")
        self.assertEqual(config.executable, "claude")
        self.assertEqual(config.display_name, "Claude Code")

    async def test_unknown_provider_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unsupported agent provider"):
            await unslop.agent("prompt", config=unslop.AgentConfig(provider="other"))

    def test_copilot_progress_events_are_understood(self):
        feed = unslop.LiveAgentFeed(unslop.TerminalUI(), "Working")

        feed.handle(
            {
                "type": "tool.execution_start",
                "data": {
                    "toolName": "view",
                    "arguments": {"path": "analysis.md"},
                },
            }
        )
        self.assertEqual(feed.phase, "reading files")
        self.assertEqual(feed.detail, "analysis.md")

        feed.handle(
            {
                "type": "assistant.message_delta",
                "data": {"deltaContent": "Finished"},
            }
        )
        self.assertEqual(feed.phase, "drafting output")
        self.assertEqual(feed.preview, "Finished")

        feed.handle({"type": "result", "exitCode": 0})
        self.assertEqual(feed.phase, "finishing")


class CacheMetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_analysis_and_skill_are_persisted_from_responses(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            out = Path(temp_dir)
            samples = out / "samples"
            samples.mkdir()
            (samples / "sample_0000.md").write_text("A sample")

            responses = AsyncMock(
                side_effect=["# Analysis\n\nRepeated pattern.", "Unslop profile for notes."]
            )
            with patch("unslop.run_agent_with_updates", new=responses):
                await unslop.step_analyze(
                    out,
                    "notes",
                    "text",
                    1,
                    unslop.AgentConfig(),
                )
                await unslop.step_generate_skill(
                    out,
                    "notes",
                    unslop.AgentConfig(),
                )

            self.assertEqual(
                (out / "analysis.md").read_text(),
                "# Analysis\n\nRepeated pattern.\n",
            )
            self.assertEqual(
                (out / "skill.md").read_text(),
                "Unslop profile for notes.\n",
            )
            self.assertTrue(
                responses.await_args_list[0].kwargs["allow_read_tools"]
            )
            self.assertNotIn(
                "allow_read_tools",
                responses.await_args_list[1].kwargs,
            )

    async def test_prompt_cache_requires_matching_domain_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            out = Path(temp_dir)
            (out / "prompts.json").write_text(json.dumps(["old prompt"]))
            (out / ".unslop-prompts.json").write_text(
                json.dumps({"version": 1, "domain": "old domain", "count": 1})
            )

            with patch(
                "unslop.agent",
                new=AsyncMock(return_value='["new prompt"]'),
            ):
                prompts = await unslop.step_generate_prompts(
                    "new domain",
                    1,
                    out,
                    unslop.AgentConfig(),
                )

            self.assertEqual(prompts, ["new prompt"])
            self.assertEqual(
                json.loads((out / ".unslop-prompts.json").read_text()),
                {"version": 1, "domain": "new domain", "count": 1},
            )

    async def test_sample_cache_is_scoped_to_provider_and_model(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            out = Path(temp_dir)
            samples = out / "samples"
            samples.mkdir()
            screenshots = out / "screenshots"
            screenshots.mkdir()
            before_after = out / "before-after"
            before_after.mkdir()
            prompts = ["Write a note"]
            prompt_digest = hashlib.sha256(
                json.dumps(
                    prompts,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            (samples / "sample_0000.md").write_text("old Claude sample")
            (samples / ".unslop-run.json").write_text(
                json.dumps(
                    {
                        "version": 2,
                        "domain": "notes",
                        "type": "text",
                        "provider": "claude",
                        "requested_model": "sonnet",
                        "resolved_model": "claude-sonnet",
                        "effort": None,
                        "prompts_sha256": prompt_digest,
                    }
                )
            )
            (out / "analysis.md").write_text("old analysis")
            (out / "skill.md").write_text("old skill")
            (screenshots / "sample_0000.png").write_bytes(b"old screenshot")
            (before_after / "before.md").write_text("old comparison")

            async def fake_batch(prompts, concurrency, on_success, **kwargs):
                on_success(0, "new Copilot sample")
                return {0: "new Copilot sample"}

            with patch("unslop.agent_batch", side_effect=fake_batch):
                await unslop.step_run_samples(
                    prompts,
                    "notes",
                    "text",
                    1,
                    out,
                    unslop.AgentConfig(provider="copilot", model="gpt-5.4"),
                    0,
                )

            self.assertEqual(
                (samples / "sample_0000.md").read_text(),
                "new Copilot sample",
            )
            manifest = json.loads((samples / ".unslop-run.json").read_text())
            self.assertEqual(manifest["provider"], "copilot")
            self.assertEqual(manifest["requested_model"], "gpt-5.4")
            self.assertEqual(manifest["resolved_model"], "gpt-5.4")
            self.assertFalse((out / "analysis.md").exists())
            self.assertFalse((out / "skill.md").exists())
            self.assertFalse((screenshots / "sample_0000.png").exists())
            self.assertFalse((before_after / "before.md").exists())

    async def test_cached_default_model_is_pinned_for_the_output(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            out = Path(temp_dir)
            samples = out / "samples"
            samples.mkdir()
            prompts = ["Write a note"]
            prompt_digest = hashlib.sha256(
                json.dumps(
                    prompts,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            (samples / "sample_0000.md").write_text("cached sample")
            (samples / ".unslop-run.json").write_text(
                json.dumps(
                    {
                        "version": 2,
                        "domain": "notes",
                        "type": "text",
                        "provider": "copilot",
                        "requested_model": None,
                        "resolved_model": "gpt-5.6-sol",
                        "effort": None,
                        "prompts_sha256": prompt_digest,
                    }
                )
            )

            with patch("unslop.agent_batch", new=AsyncMock()) as batch:
                effective_config = await unslop.step_run_samples(
                    prompts,
                    "notes",
                    "text",
                    1,
                    out,
                    unslop.AgentConfig(provider="copilot"),
                    0,
                )

            batch.assert_not_awaited()
            self.assertEqual(effective_config.model, "gpt-5.6-sol")

    async def test_model_fallback_cannot_mix_with_cached_samples(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            out = Path(temp_dir)
            samples = out / "samples"
            samples.mkdir()
            prompts = ["First prompt", "Second prompt"]
            prompt_digest = hashlib.sha256(
                json.dumps(
                    prompts,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            (samples / "sample_0000.md").write_text("cached model-a sample")
            (samples / ".unslop-run.json").write_text(
                json.dumps(
                    {
                        "version": 2,
                        "domain": "notes",
                        "type": "text",
                        "provider": "copilot",
                        "requested_model": None,
                        "resolved_model": "model-a",
                        "effort": None,
                        "prompts_sha256": prompt_digest,
                    }
                )
            )

            async def fallback_batch(
                prompts,
                concurrency,
                on_success,
                on_model,
                **kwargs,
            ):
                on_model(0, "model-b")
                on_success(0, "new model-b sample")
                return {0: "new model-b sample"}

            with patch("unslop.agent_batch", side_effect=fallback_batch):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "Provider model changed",
                ):
                    await unslop.step_run_samples(
                        prompts,
                        "notes",
                        "text",
                        1,
                        out,
                        unslop.AgentConfig(provider="copilot"),
                        0,
                    )

            self.assertFalse((samples / "sample_0000.md").exists())
            self.assertFalse((samples / "sample_0001.md").exists())
            self.assertFalse((samples / ".unslop-run.json").exists())


if __name__ == "__main__":
    unittest.main()
