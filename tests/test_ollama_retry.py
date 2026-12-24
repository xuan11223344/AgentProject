"""验证 Ollama 加载失败重试，测试不需要连接真实模型。"""

import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from core import llm


class OllamaRetryTests(unittest.TestCase):
    """覆盖本机显存不足时的重试和非本机错误处理。"""

    def test_local_502_uses_cpu_on_retry(self):
        error = HTTPError("http://localhost:11434/api/chat", 502, "Bad Gateway", {}, io.BytesIO())
        response = io.BytesIO((json.dumps({"message": {"content": "你好"}, "done": True}) + "\n").encode())
        model = {"base_url": "http://localhost:11434", "model": "mimo-v2.6:latest"}
        with patch("core.llm.urllib.request.urlopen", side_effect=[error, response]) as open_url, \
             patch("core.llm.time.sleep"):
            self.assertEqual("".join(llm._ollama_stream(model, [])), "你好")
        retry = json.loads(open_url.call_args_list[1].args[0].data)
        self.assertEqual(retry["options"]["num_gpu"], 0)
        self.assertEqual(retry["options"]["num_ctx"], 4096)

    def test_remote_502_is_reported(self):
        error = HTTPError("https://example.com/api/chat", 502, "Bad Gateway", {}, io.BytesIO())
        model = {"base_url": "https://example.com", "model": "test"}
        with patch("core.llm.urllib.request.urlopen", side_effect=error) as open_url:
            with self.assertRaisesRegex(llm.ModelError, "502"):
                list(llm._ollama_stream(model, []))
        self.assertEqual(open_url.call_count, 1)


if __name__ == "__main__":
    unittest.main()
