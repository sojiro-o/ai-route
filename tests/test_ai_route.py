import argparse
import copy
import datetime as dt
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import ai_route


NOW = dt.datetime(2026, 12, 19, 12, 0).timestamp()


def window(used, minutes=300, elapsed=0.5):
    remaining = (1 - elapsed) * minutes * 60 * 1000
    return {
        "usedPercent": used,
        "windowMinutes": minutes,
        "resetsAt": NOW * 1000 + remaining,
    }


def limits(used=10):
    return {
        provider: {
            "provider": provider,
            "session": window(used),
            "weekly": window(used, 10080),
            "monthly": window(used, 43200),
            "status": "ok",
        }
        for provider in ("claude", "opencodeGo", "antigravity", "codex")
    }


def run_record(concurrency=1, after=20):
    return {
        "time": "2026-12-19T12:00:00+00:00",
        "agent": "opencode",
        "model": "model-x",
        "size": "s",
        "dir": "/work",
        "seconds": 1,
        "returncode": 0,
        "before": {"session": 10, "weekly": None, "monthly": 4},
        "after": {"session": after, "weekly": None, "monthly": 4},
        "concurrency": concurrency,
    }


class RateTest(unittest.TestCase):
    def test_lead_without_elapsed_floor(self):
        values = ai_route.window_metrics(window(20), NOW)
        self.assertAlmostEqual(values["elapsed"], 0.5)
        self.assertAlmostEqual(values["lead"], -30)

        early = window(4, elapsed=0.01)
        values = ai_route.window_metrics(early, NOW)
        self.assertAlmostEqual(values["elapsed"], 0.01)
        self.assertAlmostEqual(values["lead"], 3)

        fresh = window(4, elapsed=0)
        values = ai_route.window_metrics(fresh, NOW)
        self.assertAlmostEqual(values["elapsed"], 0)
        self.assertAlmostEqual(values["lead"], 4)

    def test_null_window(self):
        self.assertIsNone(ai_route.window_metrics(None, NOW))
        rates = limits()
        rates["codex"]["weekly"] = None
        values = ai_route.metrics(rates, "codex", NOW)
        self.assertIsNone(values["weekly"])
        self.assertIsNotNone(values["session"])


class PickTest(unittest.TestCase):
    def test_expired_and_unhealthy_agents_are_excluded(self):
        rates = limits()
        rates["opencodeGo"]["status"] = "error"
        after_expiry = dt.datetime(2027, 1, 1).timestamp()
        selection = ai_route.choose(rates, "m", after_expiry, {}, {})
        self.assertEqual(selection["agent"], "codex")
        self.assertEqual(set(selection["loads"]), {"codex"})

    def test_unreadable_usage_falls_back_to_the_first_worker(self):
        failure = ai_route.subprocess.CalledProcessError(1, ["orca-ide"])
        with mock.patch.object(ai_route.subprocess, "run", side_effect=failure), \
                mock.patch("sys.stderr", io.StringIO()):
            rates = ai_route.fetch_limits()
        self.assertEqual(rates, {})
        selection = ai_route.choose(rates, "m", 0, {}, {})
        self.assertEqual(selection["agent"], "opencode")
        self.assertEqual(ai_route.usage_snapshot(rates, "opencode")["session"], None)

    def test_expiry_is_inclusive(self):
        rates = limits()
        on_expiry = dt.datetime(2026, 12, 31, 23, 59).timestamp()
        self.assertTrue(ai_route.active("antigravity", rates, on_expiry, {}))

    def test_projection_over_90_is_excluded(self):
        rates = limits()
        rates["opencodeGo"]["session"] = window(87)
        rates["antigravity"]["status"] = "error"
        selection = ai_route.choose(rates, "m", NOW, {}, {})
        self.assertEqual(selection["agent"], "codex")
        self.assertNotIn("opencode", selection["loads"])

    def test_projection_at_90_is_allowed(self):
        rates = limits()
        rates["opencodeGo"]["session"] = window(86)
        rates["opencodeGo"]["weekly"] = window(86, 10080)
        rates["opencodeGo"]["monthly"] = window(86, 43200)
        selection = ai_route.choose(rates, "m", NOW, {}, {})
        self.assertIn("opencode", selection["loads"])

    def test_lowest_maximum_load_wins(self):
        rates = limits()
        rates["opencodeGo"]["session"] = window(30)
        rates["antigravity"]["session"] = window(20)
        rates["codex"]["session"] = window(25)
        selection = ai_route.choose(rates, "s", NOW, {}, {})
        self.assertEqual(selection["agent"], "antigravity")
        self.assertEqual(selection["model"], "gemini-4-neon-xhigh")
        self.assertAlmostEqual(selection["loads"]["opencode"], -19)
        self.assertAlmostEqual(selection["loads"]["antigravity"], -29)
        self.assertAlmostEqual(selection["loads"]["codex"], -24)

    def test_fresh_window_does_not_spike_load(self):
        rates = limits()
        rates["opencodeGo"]["monthly"] = window(4, 43200, elapsed=0.01)
        rates["antigravity"]["session"] = window(60)
        rates["codex"]["session"] = window(70)
        selection = ai_route.choose(rates, "m", NOW, {}, {})
        self.assertEqual(selection["agent"], "opencode")
        self.assertAlmostEqual(selection["loads"]["opencode"], 7)
        self.assertAlmostEqual(selection["loads"]["antigravity"], 14)
        self.assertAlmostEqual(selection["loads"]["codex"], 24)

        rates["opencodeGo"]["monthly"] = window(4, 43200, elapsed=0)
        selection = ai_route.choose(rates, "m", NOW, {}, {})
        self.assertEqual(selection["agent"], "opencode")
        self.assertAlmostEqual(selection["loads"]["opencode"], 8)

    def test_model_override_selects_the_matching_estimate(self):
        rates = limits()
        rates["antigravity"]["status"] = "error"
        rates["opencodeGo"]["session"] = window(0)
        rates["opencodeGo"]["weekly"] = window(0, 10080)
        rates["opencodeGo"]["monthly"] = window(0, 43200)
        estimates = {
            "opencode": {
                "model-y": {
                    "s": {"session": 100, "weekly": 100, "monthly": 100}
                }
            }
        }
        selection = ai_route.choose(
            rates, "s", NOW, {}, estimates, model_override="model-y"
        )
        self.assertEqual(selection["agent"], "codex")
        self.assertEqual(selection["model"], "model-y")


class LearnTest(unittest.TestCase):
    def test_exponential_moving_average(self):
        estimates = ai_route.learn([run_record(), run_record()])
        values = estimates["opencode"]["model-x"]["s"]
        self.assertAlmostEqual(values["session"], 5.59)
        self.assertAlmostEqual(values["monthly"], 0.49)

    def test_delta_is_divided_by_concurrency(self):
        estimates = ai_route.learn([run_record(concurrency=4, after=30)])
        values = estimates["opencode"]["model-x"]["s"]
        self.assertAlmostEqual(values["session"], 2.2)


class RunTest(unittest.TestCase):
    def test_run_records_before_after_and_updates_estimates(self):
        before = limits()
        after = copy.deepcopy(before)
        after["opencodeGo"]["session"]["usedPercent"] = 14
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prompt = root / "prompt.txt"
            prompt.write_text("調べて", encoding="utf-8")
            args = argparse.Namespace(
                agent="opencode",
                model=None,
                size="s",
                dir=temporary,
                prompt_file=str(prompt),
            )
            with (
                mock.patch.object(ai_route, "STATE_DIR", root / "state"),
                mock.patch.object(ai_route, "CONFIG_PATH", root / "config.json"),
                mock.patch.object(ai_route, "fetch_limits", side_effect=[before, after]),
                mock.patch.object(ai_route, "launch", return_value=7) as launch,
            ):
                result = ai_route.run_task(args, NOW)
                state = ai_route.STATE_DIR / "runs.jsonl"
                record = json.loads(state.read_text(encoding="utf-8"))
                estimates = json.loads(
                    (ai_route.STATE_DIR / "estimates.json").read_text(encoding="utf-8")
                )
                self.assertFalse(list((ai_route.STATE_DIR / "locks").iterdir()))

            self.assertEqual(result, 7)
            self.assertEqual(record["before"]["session"], 10)
            self.assertEqual(record["after"]["session"], 14)
            self.assertEqual(record["concurrency"], 1)
            self.assertEqual(record["returncode"], 7)
            model = ai_route.DEFAULT_MODELS["opencode"]["s"]
            self.assertEqual(record["model"], model)
            self.assertAlmostEqual(estimates["opencode"][model]["s"]["session"], 1.9)
            command = launch.call_args.args[0]
            self.assertEqual(command[-1], "調べて")
            self.assertEqual(launch.call_args.args[1], str(root.resolve()))

    def test_run_passes_model_override_to_codex(self):
        config_data = {}
        command = ai_route.command_for(
            config_data, "codex", "model-y", "直して", "/work", override=True
        )
        self.assertIn("-m", command)
        self.assertEqual(command[-1], "直して")
        default = ai_route.command_for(
            config_data, "codex", None, "直して", "/work"
        )
        self.assertNotIn("-m", default)


class StatusTest(unittest.TestCase):
    def test_table_shows_lead_without_estimate(self):
        rates = limits()
        rates["opencodeGo"]["monthly"] = window(4, 43200, elapsed=0.01)
        with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            ai_route.status(NOW, rates)
        lines = output.getvalue().splitlines()
        self.assertIn("lead", lines[0])
        self.assertNotIn("speed", lines[0])
        monthly = next(
            line for line in lines if line.startswith("opencode") and "monthly" in line
        )
        self.assertEqual(
            monthly.split(), ["opencode", "monthly", "4.0", "0.010", "+3.0"]
        )

    def test_advice_switches_at_the_balance_threshold(self):
        rates = limits()
        rates["claude"]["session"] = window(25)
        with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            ai_route.status(NOW, rates)
        self.assertIn("Claude が先に減っている", output.getvalue())

        rates["claude"]["session"] = window(24)
        with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            ai_route.status(NOW, rates)
        self.assertTrue(output.getvalue().rstrip().endswith("助言: 均衡"))


class InputTest(unittest.TestCase):
    def test_fixed_orca_json(self):
        text = json.dumps({"result": {"rateLimits": limits()}})
        parsed = ai_route.parse_limits(text)
        self.assertEqual(parsed["opencodeGo"]["session"]["usedPercent"], 10)
        self.assertEqual(parsed["codex"]["status"], "ok")


if __name__ == "__main__":
    unittest.main()
