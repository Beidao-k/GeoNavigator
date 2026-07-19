import unittest
from types import SimpleNamespace

from agent import GeoNavigator, extract_reasoning_content, reasoning_request_kwargs


class DumpableReasoning:
    def model_dump(self):
        return {"text": "structured reasoning"}


class MessageWithExtra:
    reasoning_content = None
    model_extra = {"reasoning_content": "reasoning from model_extra"}


class ReasoningContentTests(unittest.TestCase):
    def test_extracts_direct_reasoning_content(self):
        message = SimpleNamespace(reasoning_content="provider reasoning")
        self.assertEqual(extract_reasoning_content(message), "provider reasoning")

    def test_extracts_reasoning_from_model_extra(self):
        self.assertEqual(
            extract_reasoning_content(MessageWithExtra()),
            "reasoning from model_extra",
        )

    def test_extracts_structured_reasoning_items(self):
        message = {"reasoning": [DumpableReasoning(), {"text": "next step"}]}
        self.assertEqual(
            extract_reasoning_content(message),
            "structured reasoning\nnext step",
        )

    def test_ignores_ordinary_answer_content(self):
        self.assertEqual(extract_reasoning_content({"content": "final answer"}), "")

    def test_enables_thinking_only_for_doubao_seed_2(self):
        doubao = SimpleNamespace(provider="doubao", model="doubao-seed-2-0-pro-260215")
        deepseek = SimpleNamespace(provider="deepseek", model="deepseek-chat")
        self.assertEqual(
            reasoning_request_kwargs(doubao),
            {"extra_body": {"thinking": {"type": "enabled"}}},
        )
        self.assertEqual(reasoning_request_kwargs(deepseek), {})

    def test_reasoning_trace_is_bounded_and_not_a_chat_message(self):
        agent = GeoNavigator.__new__(GeoNavigator)
        agent.config = SimpleNamespace(provider="doubao", model="doubao-seed-2-0-pro-260215")
        agent.reasoning_trace = []
        agent.messages = []
        for index in range(205):
            agent._record_reasoning(f"step {index}")
        self.assertEqual(len(agent.reasoning_trace), 200)
        self.assertEqual(agent.reasoning_trace[0]["content"], "step 5")
        self.assertEqual(agent.messages, [])


if __name__ == "__main__":
    unittest.main()