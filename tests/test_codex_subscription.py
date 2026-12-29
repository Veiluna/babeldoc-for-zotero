import json
import os
import sys
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from addon.content.python import ztf_codex_subscription as c
from addon.content.python import ztf_babeldoc_runner as runner


def run(stdout, code=0):
    return SimpleNamespace(stdout=stdout, stderr="", returncode=code)


class Subscription(unittest.TestCase):
    def test_subscription_never_calls_the_http_client(self):
        class Forbidden:
            @property
            def chat(self):
                raise AssertionError("HTTP client used")
        client = c.Client("codex.exe")
        state = {"subscription":client, "subscription_model":c.MODEL}
        with patch.object(client, "create", side_effect=c.SubscriptionError("quota")) as call:
            with self.assertRaises(c.SubscriptionError):
                runner.create_completion_adapting(Forbidden(), state, 50, messages=[])
            self.assertEqual(call.call_count, 1)

    def test_conflicting_settings_fail_before_transport(self):
        for key, endpoint in [("secret","https://subscription.invalid/v1"), ("","https://example.invalid")]:
            with patch.dict(os.environ, ZTF_TRANSLATION_ENGINE="codex", ZTF_OPENAI_API_KEY=key), \
                    patch.object(sys, "argv", ["runner", "--openai-model", "codex-subscription",
                                               "--openai-base-url", endpoint]), patch.object(runner,"_emit") as emit:
                self.assertEqual(runner.main(), 2)
                self.assertNotIn("secret", str(emit.call_args))

    def test_no_key_or_endpoint(self):
        env = c.clean_env({"OPENAI_API_KEY":"x", "OPENAI_BASE_URL":"x", "CODEX_API_KEY":"x",
                           "ZTF_OPENAI_API_KEY":"x", "CODEX_HOME":"home", "CODEX_THREAD_ID":"x"})
        self.assertEqual(env, {"CODEX_HOME":"home"})

    @patch.object(c, "execute")
    def test_wrong_auth_never_sends(self, invoke):
        invoke.return_value = run("Logged in using an API key")
        with self.assertRaises(c.SubscriptionError):
            c.Client("codex.exe").create(messages=[{"content":"private"}])
        self.assertEqual(invoke.call_count, 1)
        self.assertNotIn("private", repr(invoke.call_args))

    @patch.object(c, "execute")
    def test_stdin_and_usage(self, invoke):
        result = "\n".join(json.dumps(r) for r in [
            {"type":"item.completed","item":{"type":"agent_message","text":"结果"}},
            {"type":"turn.completed","usage":{"input_tokens":51,"cached_input_tokens":21,"output_tokens":8}}])
        invoke.side_effect = [run("Logged in using ChatGPT"), run(result)]
        client = c.Client("codex.exe")
        answer = client.create(messages=[{"content":"private"}])
        args, prompt = invoke.call_args.args
        self.assertIn("private", prompt)
        self.assertNotIn("private", str(args))
        for opt in ["--ephemeral","--ignore-user-config","read-only",'forced_login_method="chatgpt"',
                    "features.shell_tool=false","features.apps=false","features.plugins=false"]:
            self.assertIn(opt, args)
        self.assertEqual(answer.choices[0].message.content, "结果")
        self.assertEqual(answer.usage.total_tokens, 59)
        self.assertEqual(answer.usage.prompt_cache_hit_tokens, 21)
        self.assertEqual(client.usage, {"input":51,"output":8,"cached":21})

    @patch.object(c, "execute")
    def test_missing_counts_not_zero(self, invoke):
        def turn(usage):
            return run(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"hi"}})
                       + "\n" + json.dumps({"type":"turn.completed","usage":usage}))
        login = run("Logged in using ChatGPT")
        invoke.side_effect = [login,turn({"input_tokens":6,"output_tokens":3}),
                              login,turn({"input_tokens":8,"output_tokens":2,"cached_input_tokens":4})]
        client = c.Client("codex.exe")
        for _ in range(2):
            client.create(messages=[{"content":"private"}])
        self.assertEqual(client.usage, {"input":14,"output":5,"cached":None})

    def test_never_accept_partial_or_tools(self):
        for bad in ['{}', '{"type":"turn.failed"}', '{"type":"turn.completed"}',
                    '{"type":"item.completed","item":{"type":"command_execution"}}',
                    '{"type":"item.completed","item":{"type":"agent_message","text":"partial"}}']:
            with self.assertRaises(c.SubscriptionError):
                c.parse_output(bad)

    @patch.object(c, "execute")
    def test_failure_stops_and_doesnt_echo(self, invoke):
        invoke.side_effect = [run("Logged in using ChatGPT"),run("SECRET limit reached",1)]
        client = c.Client("codex.exe")
        for _ in range(2):
            with self.assertRaises(c.SubscriptionError) as error:
                client.create(messages=[{"content":"test"}])
            self.assertNotIn("SECRET", str(error.exception))
        self.assertEqual(invoke.call_count, 2)
