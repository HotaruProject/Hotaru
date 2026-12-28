import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hotaru.runtime import Runtime


class InlineInputTest(unittest.IsolatedAsyncioTestCase):
    async def test_comment_transfer(self):
        runtime = Runtime(SimpleNamespace(language="ru"))
        runtime.kernel = SimpleNamespace(owner_id=42)
        handler = AsyncMock()
        runtime._input_requests = {"test": (handler, {}, None, None, "Comment")}
        query = SimpleNamespace(src="mt", query="hotaru-input:test <hello> & мир", from_id=42, answer=AsyncMock())
        await runtime._on_inline_query(query)
        item, = query.answer.await_args.kwargs["results"]
        self.assertEqual(item["send_message"]["message"], "🔄")
        with patch.object(Runtime, "drop_transfer", new_callable=AsyncMock) as cleanup:
            await runtime._on_chosen_input(query)
            await runtime._on_chosen_input(query)
            cleanup.assert_awaited_once()
        handler.assert_awaited_once()
        self.assertEqual(handler.await_args.args[1], "<hello> & мир")
