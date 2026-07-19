import json
import unittest

from agent import GeoNavigator
from browser_manager import BrowserManager


class FakeToolExecutor:
    def __init__(self):
        self.calls = []

    async def execute_tool(self, tool_name, arguments):
        self.calls.append((tool_name, arguments))
        if arguments.get("action") == "back":
            return json.dumps({
                "success": True,
                "url": "https://portal.example.com/data",
            })
        if arguments.get("action") == "snapshot":
            return json.dumps({
                "success": True,
                "url": "https://portal.example.com/data",
                "title": "Data portal",
                "elements": {
                    "e1": {"role": "button", "name": "Download"},
                },
                "total_count": 1,
                "state_signature": "fresh-state",
                "state_changed": False,
            })
        raise AssertionError(arguments)


def make_agent():
    agent = GeoNavigator.__new__(GeoNavigator)
    agent._idle_rounds = 0
    agent._last_browser_url = ""
    agent._first_download_time = None
    agent._task_start_time = None
    agent._recovery_counts = {}
    agent._trusted_domains = {"example.com", "nasa.gov"}
    agent.stats = {
        "tool_calls": 0,
        "tokens_used": 0,
        "downloads": 0,
        "recovery_events": 0,
    }
    agent.tool_executor = FakeToolExecutor()
    agent._mark_matched_sop_failed = lambda reason: None
    return agent


class BrowserStateSignatureTests(unittest.TestCase):
    def test_signature_is_order_independent(self):
        first = {
            "e1": {"role": "button", "name": "Search"},
            "e2": {"role": "input", "name": "Keyword", "value": "A"},
        }
        second = {
            "x9": {"role": "input", "name": "Keyword", "value": "A"},
            "x2": {"role": "button", "name": "Search"},
        }
        self.assertEqual(
            BrowserManager._build_state_signature("https://x.test", "X", first),
            BrowserManager._build_state_signature("https://x.test", "X", second),
        )

    def test_signature_changes_with_control_value(self):
        before = [{"role": "input", "name": "Keyword", "value": ""}]
        after = [{"role": "input", "name": "Keyword", "value": "AIRS"}]
        self.assertNotEqual(
            BrowserManager._build_state_signature("https://x.test", "X", before),
            BrowserManager._build_state_signature("https://x.test", "X", after),
        )


class ProgressMonitorTests(unittest.TestCase):
    def test_success_without_state_change_is_not_progress(self):
        agent = make_agent()
        result = json.dumps({
            "success": True,
            "state_changed": False,
            "navigated": False,
            "url_changed": False,
        })
        agent._check_progress(
            "browser", result, {"action": "act", "action_type": "click"}
        )
        self.assertEqual(agent._idle_rounds, 1)

    def test_verified_input_is_progress(self):
        agent = make_agent()
        agent._idle_rounds = 3
        result = json.dumps({
            "success": True,
            "state_changed": False,
            "value_verified": True,
        })
        agent._check_progress(
            "browser", result, {"action": "act", "action_type": "fill"}
        )
        self.assertEqual(agent._idle_rounds, 0)

    def test_repeated_snapshot_is_not_progress(self):
        agent = make_agent()
        agent._check_progress(
            "browser",
            json.dumps({"success": True, "state_changed": False}),
            {"action": "snapshot"},
        )
        self.assertEqual(agent._idle_rounds, 1)


class RecoveryPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_ref_captures_fresh_snapshot(self):
        agent = make_agent()
        result = await agent._monitor_and_recover(
            "browser",
            {"action": "act", "ref": "e5", "action_type": "click"},
            json.dumps({
                "success": False,
                "error": "Ref 'e5' 已过期。请重新 snapshot。",
            }, ensure_ascii=False),
        )
        data = json.loads(result)
        self.assertIn(
            "STALE_REF",
            {item["code"] for item in data["diagnostics"]},
        )
        self.assertEqual(data["recovery"]["status"], "fresh_snapshot_captured")
        self.assertIn("e1", data["elements"])
        self.assertEqual(
            agent.tool_executor.calls,
            [("browser", {"action": "snapshot"})],
        )

    async def test_no_state_change_preserves_action_verdict(self):
        agent = make_agent()
        result = await agent._monitor_and_recover(
            "browser",
            {"action": "act", "ref": "e2", "action_type": "click"},
            json.dumps({
                "success": True,
                "state_changed": False,
                "diagnostics": [{
                    "code": "NO_STATE_CHANGE",
                    "message": "No change",
                    "recoverable": True,
                }],
            }),
        )
        data = json.loads(result)
        self.assertIs(data["state_changed"], False)
        self.assertEqual(
            data["recovery"]["snapshot_state_signature"], "fresh-state"
        )

    async def test_external_cross_domain_navigation_returns_to_previous_page(self):
        agent = make_agent()
        result = await agent._monitor_and_recover(
            "browser",
            {"action": "act", "ref": "e3", "action_type": "click"},
            json.dumps({
                "success": True,
                "url": "https://outside.invalid/page",
                "cross_domain_navigation": True,
                "to_domain": "outside.invalid",
                "external_link": True,
            }),
        )
        data = json.loads(result)
        self.assertTrue(data["recovered_to_safe_state"])
        self.assertEqual(
            [call[1]["action"] for call in agent.tool_executor.calls],
            ["back", "snapshot"],
        )

    async def test_recovery_is_bounded_per_diagnostic(self):
        agent = make_agent()
        payload = json.dumps({
            "success": True,
            "state_changed": False,
            "diagnostics": [{
                "code": "NO_STATE_CHANGE",
                "message": "No change",
                "recoverable": True,
            }],
        })
        for _ in range(2):
            await agent._monitor_and_recover(
                "browser",
                {"action": "act", "ref": "e2", "action_type": "click"},
                payload,
            )
        third = await agent._monitor_and_recover(
            "browser",
            {"action": "act", "ref": "e2", "action_type": "click"},
            payload,
        )
        data = json.loads(third)
        self.assertEqual(data["recovery"]["status"], "exhausted")
        self.assertEqual(len(agent.tool_executor.calls), 2)

    async def test_known_auth_domain_is_allowed(self):
        agent = make_agent()
        result = await agent._monitor_and_recover(
            "browser",
            {"action": "act", "ref": "e4", "action_type": "click"},
            json.dumps({
                "success": True,
                "cross_domain_navigation": True,
                "to_domain": "urs.earthdata.nasa.gov",
            }),
        )
        data = json.loads(result)
        self.assertNotIn("diagnostics", data)
        self.assertEqual(agent.tool_executor.calls, [])


if __name__ == "__main__":
    unittest.main()
