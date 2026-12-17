import pytest

from pallas.core.shared.utils.http_msg import (
    http_status_should_skip_backend,
    http_status_should_try_next_param,
    upstream_error_should_skip_backend,
)


def test_upstream_error_should_skip_backend_quota() -> None:
    body = '{"error":{"message":"预扣费","code":"insufficient_user_quota"}}'
    assert upstream_error_should_skip_backend(body)


def test_http_status_should_try_next_param_400() -> None:
    assert http_status_should_try_next_param(400)
    assert http_status_should_try_next_param(422)
    assert not http_status_should_try_next_param(403)
    assert not http_status_should_skip_backend(400)


@pytest.mark.parametrize("status_code", [403, 502])
def test_http_status_should_skip_backend(status_code: int) -> None:
    assert http_status_should_skip_backend(status_code)
