from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx

from withings_scale_sync.withings.client import MEASURE_URL, WithingsClient, new_http_client
from withings_scale_sync.withings.errors import (
    WithingsApiError,
    WithingsAuthError,
    WithingsDataError,
    WithingsUnavailableError,
)
from withings_scale_sync.withings.mapping import map_groups

from .helpers import fixture, form


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def client(sleeps: list[float]) -> Iterator[WithingsClient]:
    with httpx.Client() as http:
        yield WithingsClient(http, "the-access-token", sleep=sleeps.append)


def ok(name: str) -> httpx.Response:
    return httpx.Response(200, json=fixture(name))


def test_http_client_timeouts() -> None:
    with new_http_client() as http:
        assert http.timeout.connect == 10.0
        assert http.timeout.read == 30.0


def test_getmeas_request(client: WithingsClient, respx_mock: respx.MockRouter) -> None:
    route = respx_mock.post(MEASURE_URL).mock(return_value=ok("getmeas_single_page.json"))

    groups = client.get_measure_groups(lastupdate=1782000000)

    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer the-access-token"
    assert form(request) == {
        "action": "getmeas",
        "category": "1",
        "meastypes": "1,5,6,8,76,77,88,170",
        "lastupdate": "1782000000",
    }
    assert len(groups) == 6


def test_backfill_window_uses_startdate_and_enddate(
    client: WithingsClient, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.post(MEASURE_URL).mock(return_value=ok("getmeas_empty.json"))

    assert client.get_measure_groups(startdate=1782000000, enddate=1783000000) == []

    sent = form(route.calls.last.request)
    assert (sent["startdate"], sent["enddate"]) == ("1782000000", "1783000000")
    assert "lastupdate" not in sent


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"lastupdate": 1, "startdate": 1, "enddate": 2},
        {"startdate": 1},
        {"enddate": 2},
    ],
)
def test_window_arguments_are_validated(client: WithingsClient, kwargs: dict[str, int]) -> None:
    with pytest.raises(ValueError, match=r"lastupdate|together"):
        client.get_measure_groups(**kwargs)


def test_pagination_follows_offset(client: WithingsClient, respx_mock: respx.MockRouter) -> None:
    route = respx_mock.post(MEASURE_URL).mock(
        side_effect=[ok("getmeas_page_1.json"), ok("getmeas_page_2.json")]
    )

    groups = client.get_measure_groups(lastupdate=1782000000)

    first, second = (form(call.request) for call in route.calls)
    assert "offset" not in first
    assert second["offset"] == "2"
    assert second["lastupdate"] == "1782000000"
    assert [item.grpid for item in map_groups(groups)] == [5000000001, 5000000002, 5000000003]


def test_pagination_that_does_not_advance_is_an_error(
    client: WithingsClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(MEASURE_URL).mock(return_value=ok("getmeas_page_1.json"))

    with pytest.raises(WithingsDataError, match="did not advance"):
        client.get_measure_groups(lastupdate=1)


def test_response_without_groups_is_an_error(
    client: WithingsClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(MEASURE_URL).respond(json={"status": 0, "body": {}})

    with pytest.raises(WithingsDataError):
        client.get_measure_groups(lastupdate=1)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"status": 401, "body": {}, "error": "invalid_token"}),
        httpx.Response(200, json={"status": 101, "body": {}}),
        httpx.Response(200, json={"status": 214, "body": {}}),
        httpx.Response(401),
    ],
)
def test_auth_errors_are_not_retried(
    client: WithingsClient, respx_mock: respx.MockRouter, response: httpx.Response
) -> None:
    route = respx_mock.post(MEASURE_URL).mock(return_value=response)

    with pytest.raises(WithingsAuthError):
        client.get_measure_groups(lastupdate=1)

    assert route.call_count == 1


def test_other_error_status_is_an_api_error_with_the_status(
    client: WithingsClient, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.post(MEASURE_URL).respond(
        json={"status": 503, "body": {}, "error": "Invalid Params"}
    )

    with pytest.raises(WithingsApiError, match="status 503: Invalid Params") as excinfo:
        client.get_measure_groups(lastupdate=1)

    assert excinfo.value.status == 503
    assert not isinstance(excinfo.value, WithingsUnavailableError)
    assert route.call_count == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>oops</html>"),
        httpx.Response(200, json=[1]),
        httpx.Response(404),
    ],
)
def test_unintelligible_response_is_an_api_error(
    client: WithingsClient, respx_mock: respx.MockRouter, response: httpx.Response
) -> None:
    respx_mock.post(MEASURE_URL).mock(return_value=response)

    with pytest.raises(WithingsApiError):
        client.get_measure_groups(lastupdate=1)


TRANSIENT: list[Any] = [
    httpx.ConnectError("no route"),
    httpx.ReadTimeout("timed out"),
    httpx.Response(502),
    httpx.Response(200, json={"status": 601, "body": {}, "error": "Too Many Request"}),
    httpx.Response(200, json={"status": 522, "body": {}}),
]


@pytest.mark.parametrize("failure", TRANSIENT)
def test_transient_failure_is_retried_with_backoff(
    client: WithingsClient, respx_mock: respx.MockRouter, sleeps: list[float], failure: Any
) -> None:
    route = respx_mock.post(MEASURE_URL).mock(
        side_effect=[failure, failure, ok("getmeas_single_page.json")]
    )

    assert len(client.get_measure_groups(lastupdate=1)) == 6

    assert route.call_count == 3
    assert len(sleeps) == 2
    assert sleeps[1] > sleeps[0] > 0


@pytest.mark.parametrize("failure", TRANSIENT)
def test_gives_up_after_three_attempts(
    client: WithingsClient, respx_mock: respx.MockRouter, failure: Any
) -> None:
    route = respx_mock.post(MEASURE_URL).mock(side_effect=[failure] * 3)

    with pytest.raises(WithingsUnavailableError):
        client.get_measure_groups(lastupdate=1)

    assert route.call_count == 3


def test_repr_does_not_expose_the_token(client: WithingsClient) -> None:
    assert "the-access-token" not in repr(client)
