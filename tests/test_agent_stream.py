"""验证模型长度结束、续写和断流处理，无需连接 Ollama。"""

import io
import json
import unittest
from unittest.mock import patch

from core import llm


def response(*items):
    """构造与 Ollama 相同的逐行 JSON 响应。"""
    return io.BytesIO("".join(json.dumps(item) + "\n" for item in items).encode())


class AgentStreamTests(unittest.TestCase):
    """检查 Agent 接收完整正文时的结束状态。"""

    model = {"base_url": "http://localhost:11434", "model": "test"}

    def test_length_continues_with_previous_text(self):
        first = response({"message": {"content": "前半"}, "done": True, "done_reason": "length"})
        second = response({"message": {"content": "后半"}, "done": True, "done_reason": "stop"})
        with patch("core.llm.urllib.request.urlopen", side_effect=[first, second]) as request:
            output = "".join(llm._ollama_stream(self.model, [{"role": "user", "content": "讲故事"}], True))
        self.assertEqual(output, "前半后半")
        messages = json.loads(request.call_args_list[1].args[0].data)["messages"]
        self.assertEqual(messages[-2], {"role": "assistant", "content": "前半"})

    def test_early_eof_is_reported(self):
        partial = response({"message": {"content": "未完成"}})
        with patch("core.llm.urllib.request.urlopen", return_value=partial):
            with self.assertRaisesRegex(llm.ModelError, "提前断开"):
                list(llm._ollama_stream(self.model, [], True))

    def test_continuation_is_bounded(self):
        replies = [response({"message": {"content": "片段"}, "done": True, "done_reason": "length"})
                   for _ in range(3)]
        with patch("core.llm.urllib.request.urlopen", side_effect=replies) as request:
            with self.assertRaisesRegex(llm.ModelError, "长度上限"):
                list(llm._ollama_stream(self.model, [], True))
        self.assertEqual(request.call_count, 3)


if __name__ == "__main__":
    unittest.main()
