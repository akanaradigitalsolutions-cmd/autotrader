import json
from unittest.mock import Mock

import pytest

from bot import message_filter


@pytest.mark.parametrize("content,expected", [
    ('{"new_signal":true}', True),
    ('{"new_signal":false}', False),
    ('{"new_signal":"true"}', False),
    ('{"new_signal":true,"price":4000}', False),
    ('not json', False),
])
@pytest.mark.asyncio
async def test_strict_local_classification(monkeypatch, content, expected):
    connection = Mock()
    response = connection.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps({
        "done": True, "message": {"content": content},
    }).encode()
    monkeypatch.setattr(message_filter, "HTTPConnection", connection)
    assert await message_filter.confirms_new_signal("test", "mock") is expected
    connection.assert_called_once_with("127.0.0.1", 11434, timeout=4)
    connection.return_value.close.assert_called_once()
