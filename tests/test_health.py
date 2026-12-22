import httpx
import pytest
import respx

from withings_scale_sync import health

URL = "https://hc.example.test/ping/1b2c3d4e-secret-uuid"


def test_success_requests_the_url_itself(respx_mock: respx.MockRouter) -> None:
    route = respx_mock.get(URL).respond(200)

    assert health.ping(URL, 0) is True
    assert route.call_count == 1


@pytest.mark.parametrize("url", [URL, URL + "/"])
def test_failure_posts_the_exit_code_to_the_fail_address(
    respx_mock: respx.MockRouter, url: str
) -> None:
    route = respx_mock.post(URL + "/fail").respond(200)

    assert health.ping(url, 21) is True
    assert route.calls.last.request.content == b"withings-scale-sync exit code 21"


def test_network_error_is_retried_once(respx_mock: respx.MockRouter) -> None:
    route = respx_mock.get(URL).mock(
        side_effect=[httpx.ConnectError("no route"), httpx.Response(200)]
    )

    assert health.ping(URL, 0) is True
    assert route.call_count == 2


def test_a_ping_that_keeps_failing_returns_false_and_never_logs_the_url(
    respx_mock: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    route = respx_mock.get(URL).mock(side_effect=httpx.ConnectError(f"cannot reach {URL}"))

    assert health.ping(URL, 0) is False
    assert route.call_count == health.ATTEMPTS
    assert [r.message for r in caplog.records] == ["healthcheck.ping.failed"] * 2
    assert "secret-uuid" not in caplog.text
    assert all("secret-uuid" not in str(r.__dict__) for r in caplog.records)


def test_an_error_status_counts_as_a_failed_ping(
    respx_mock: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    respx_mock.get(URL).respond(503)

    assert health.ping(URL, 0) is False
    assert caplog.records[0].__dict__["http_status"] == 503


def test_a_supplied_client_is_used_and_left_open(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(URL).respond(200)

    with httpx.Client() as client:
        assert health.ping(URL, 0, http=client) is True
        assert not client.is_closed
