import httpx
import pytest

from judgebot.llm import LLMError
from test_lambda_backend import make_backend


def test_lambda_backend_surfaces_function_execution_errors():
    response = httpx.Response(
        200,
        headers={"x-amz-function-error": "Unhandled"},
        json={"errorMessage": "handler crashed"},
    )
    backend, _seen = make_backend(response)
    with pytest.raises(LLMError, match="handler crashed"):
        backend.complete("s", [{"role": "user", "content": "x"}])
