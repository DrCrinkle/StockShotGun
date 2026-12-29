"""Public order rejections surface Public's reason, not just the status."""
import pytest

from brokers.public import _error_reason


class FakeResponse:
    def __init__(self, body=None, text=""):
        self._body = body
        self.text = text

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


@pytest.mark.parametrize(
    "body, text, expected",
    [
        ({"message": "OTC securities cannot be traded"}, "", "OTC securities cannot be traded"),
        ({"error": "Order value below minimum"}, "", "Order value below minimum"),
        ({"detail": "x"}, "", "x"),
        ({"code": 42}, "", "{'code': 42}"),
        (None, "plain text failure", "plain text failure"),
        (None, "", "no response body"),
    ],
)
def test_error_reason(body, text, expected):
    assert _error_reason(FakeResponse(body, text)) == expected
