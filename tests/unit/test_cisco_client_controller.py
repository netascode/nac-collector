import zipfile
from unittest.mock import MagicMock, patch

import httpx
import pytest
from ruamel.yaml import YAML

from nac_collector.controller.base import CiscoClientController
from nac_collector.controller.catalystcenter import CiscoClientCATALYSTCENTER

pytestmark = pytest.mark.unit


class ConcreteCiscoClient(CiscoClientController):
    """Concrete implementation of CiscoClient for testing purposes."""

    def authenticate(self):
        return True

    def get_from_endpoints_data(self, endpoints_data):
        return {"test": "data"}


@pytest.fixture
def cisco_client():
    return ConcreteCiscoClient(
        username="test_user",
        password="test_password",
        base_url="https://example.com",
        max_retries=3,
        retry_after=1,
        timeout=5,
        ssl_verify=False,
    )


@pytest.fixture
def deduping_client(cisco_client):
    """A client with the cross-page dedup enabled, as Catalyst Center has it."""
    cisco_client.dedupe_across_pages = True
    return cisco_client


@pytest.fixture
def mock_httpx_client():
    return MagicMock(spec=httpx.Client)


class TestCiscoClientInitialization:
    def test_initialization_with_defaults(self):
        client = ConcreteCiscoClient(
            username="user",
            password="pass",
            base_url="https://api.example.com",
            max_retries=3,
            retry_after=2,
            timeout=10,
        )
        assert client.username == "user"
        assert client.password == "pass"
        assert client.base_url == "https://api.example.com"
        assert client.max_retries == 3
        assert client.retry_after == 2
        assert client.timeout == 10
        assert client.ssl_verify is False
        assert client.client is None
        assert isinstance(client.yaml, YAML)

    def test_initialization_with_ssl_verify(self):
        client = ConcreteCiscoClient(
            username="user",
            password="pass",
            base_url="https://api.example.com",
            max_retries=3,
            retry_after=2,
            timeout=10,
            ssl_verify=True,
        )
        assert client.ssl_verify is True

    def test_abstract_methods_raise_not_implemented(self):
        with pytest.raises(TypeError, match="Can't instantiate abstract class"):
            CiscoClientController(  # type: ignore[abstract]
                username="user",
                password="pass",
                base_url="https://api.example.com",
                max_retries=3,
                retry_after=2,
                timeout=10,
            )


class TestGetRequest:
    def test_get_request_success(self, cisco_client, mock_httpx_client):
        cisco_client.client = mock_httpx_client
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_httpx_client.get.return_value = mock_response

        result = cisco_client.get_request("https://example.com/api/test")

        assert result == mock_response
        mock_httpx_client.get.assert_called_once_with("https://example.com/api/test")

    def test_get_request_client_not_initialized(self, cisco_client):
        cisco_client.client = None

        result = cisco_client.get_request("https://example.com/api/test")

        assert result is None

    def test_get_request_timeout_exception(self, cisco_client, mock_httpx_client):
        cisco_client.client = mock_httpx_client
        mock_httpx_client.get.side_effect = httpx.TimeoutException("Timeout")

        result = cisco_client.get_request("https://example.com/api/test")

        assert result is None
        assert mock_httpx_client.get.call_count == cisco_client.max_retries

    def test_get_request_connect_error_retries_and_reauthenticates(
        self, cisco_client, mock_httpx_client
    ):
        cisco_client.client = mock_httpx_client
        mock_httpx_client.get.side_effect = httpx.ConnectError(
            "Connection reset by peer"
        )

        with patch.object(cisco_client, "authenticate", return_value=True) as mock_auth:
            with patch("time.sleep") as mock_sleep:
                result = cisco_client.get_request("https://example.com/api/test")

        assert result is None
        assert mock_httpx_client.get.call_count == cisco_client.max_retries
        assert mock_auth.call_count == cisco_client.max_retries
        assert mock_sleep.call_count == cisco_client.max_retries

    def test_get_request_transport_error_auth_also_fails_transport_error(
        self, cisco_client, mock_httpx_client, caplog
    ):
        cisco_client.client = mock_httpx_client
        mock_httpx_client.get.side_effect = httpx.ConnectError(
            "Connection reset by peer"
        )

        import logging

        with patch.object(
            cisco_client, "authenticate", side_effect=httpx.TransportError("auth down")
        ):
            with patch("time.sleep"):
                with caplog.at_level(logging.WARNING):
                    result = cisco_client.get_request("https://example.com/api/test")

        assert result is None
        assert "re-authentication also failed" in caplog.text

    def test_get_request_transport_error_auth_returns_false(
        self, cisco_client, mock_httpx_client, caplog
    ):
        cisco_client.client = mock_httpx_client
        mock_httpx_client.get.side_effect = httpx.ConnectError(
            "Connection reset by peer"
        )

        import logging

        with patch.object(cisco_client, "authenticate", return_value=False):
            with patch("time.sleep"):
                with caplog.at_level(logging.WARNING):
                    result = cisco_client.get_request("https://example.com/api/test")

        assert result is None
        assert "re-authentication failed" in caplog.text

    def test_get_request_protocol_error_retries_and_reauthenticates(
        self, cisco_client, mock_httpx_client
    ):
        """Test that ProtocolError (a TransportError subclass) triggers retry logic."""
        cisco_client.client = mock_httpx_client
        mock_httpx_client.get.side_effect = httpx.RemoteProtocolError(
            "Invalid HTTP response"
        )

        with patch.object(cisco_client, "authenticate", return_value=True) as mock_auth:
            with patch("time.sleep") as mock_sleep:
                result = cisco_client.get_request("https://example.com/api/test")

        assert result is None
        assert mock_httpx_client.get.call_count == cisco_client.max_retries
        assert mock_auth.call_count == cisco_client.max_retries
        assert mock_sleep.call_count == cisco_client.max_retries

    def test_get_request_rate_limited_with_retry_after_header(
        self, cisco_client, mock_httpx_client
    ):
        cisco_client.client = mock_httpx_client
        mock_response_429 = MagicMock()
        mock_response_429.status_code = 429
        mock_response_429.headers = {"Retry-After": "5"}

        mock_response_200 = MagicMock()
        mock_response_200.status_code = 200

        mock_httpx_client.get.side_effect = [mock_response_429, mock_response_200]

        with patch("time.sleep") as mock_sleep:
            result = cisco_client.get_request("https://example.com/api/test")

        assert result == mock_response_200
        assert cisco_client.retry_after == 5
        mock_sleep.assert_called_once_with(5)

    def test_get_request_rate_limited_without_retry_after_header(
        self, cisco_client, mock_httpx_client
    ):
        cisco_client.client = mock_httpx_client
        mock_response_429 = MagicMock()
        mock_response_429.status_code = 429
        mock_response_429.headers = {}

        mock_response_200 = MagicMock()
        mock_response_200.status_code = 200

        mock_httpx_client.get.side_effect = [mock_response_429, mock_response_200]

        with patch("time.sleep") as mock_sleep:
            result = cisco_client.get_request("https://example.com/api/test")

        assert result == mock_response_200
        mock_sleep.assert_called_once_with(1)  # Uses default retry_after

    def test_get_request_unauthorized_calls_authenticate(
        self, cisco_client, mock_httpx_client
    ):
        cisco_client.client = mock_httpx_client
        mock_response_401 = MagicMock()
        mock_response_401.status_code = 401

        mock_response_200 = MagicMock()
        mock_response_200.status_code = 200

        mock_httpx_client.get.side_effect = [mock_response_401, mock_response_200]

        with patch.object(cisco_client, "authenticate") as mock_auth:
            result = cisco_client.get_request("https://example.com/api/test")

        assert result == mock_response_200
        mock_auth.assert_called_once()

    def test_get_request_unexpected_status_code(self, cisco_client, mock_httpx_client):
        cisco_client.client = mock_httpx_client
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_httpx_client.get.return_value = mock_response

        result = cisco_client.get_request("https://example.com/api/test")

        assert result is None

    def test_get_request_max_retries_exceeded(self, cisco_client, mock_httpx_client):
        cisco_client.client = mock_httpx_client
        mock_response = MagicMock()
        mock_response.status_code = 429
        mock_response.headers = {}
        mock_httpx_client.get.return_value = mock_response

        with patch("time.sleep"):
            result = cisco_client.get_request("https://example.com/api/test")

        assert result == mock_response
        assert mock_httpx_client.get.call_count == cisco_client.max_retries

    def test_get_request_404_with_json_body_logs_debug(
        self, cisco_client, mock_httpx_client, caplog
    ):
        cisco_client.client = mock_httpx_client
        mock_response = MagicMock()
        mock_response.status_code = 404
        mock_response.content = b'{"code": "404", "message": "Resource not found."}'
        mock_httpx_client.get.return_value = mock_response

        import logging

        with caplog.at_level(logging.DEBUG):
            result = cisco_client.get_request("https://example.com/api/test")

        assert result is None
        assert "returned 404 — resource not available" in caplog.text
        assert "WARNING" not in caplog.text

    def test_get_request_404_with_empty_body_logs_warning(
        self, cisco_client, mock_httpx_client, caplog
    ):
        cisco_client.client = mock_httpx_client
        mock_response = MagicMock()
        mock_response.status_code = 404
        mock_response.content = b""
        mock_httpx_client.get.return_value = mock_response

        import logging

        with caplog.at_level(logging.WARNING):
            result = cisco_client.get_request("https://example.com/api/test")

        assert result is None
        assert "returned 404 with no body" in caplog.text
        assert "may not be supported on this platform version" in caplog.text

    def test_get_request_expected_status_code_logs_warning(
        self, cisco_client, mock_httpx_client, caplog
    ):
        cisco_client.client = mock_httpx_client
        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_httpx_client.get.return_value = mock_response

        import logging

        with caplog.at_level(logging.WARNING):
            result = cisco_client.get_request(
                "https://example.com/api/test", expected_status_codes=[400]
            )

        assert result is None
        assert mock_httpx_client.get.call_count == 1
        assert "returned expected status code 400" in caplog.text
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_get_request_unlisted_status_code_still_logs_error(
        self, cisco_client, mock_httpx_client, caplog
    ):
        cisco_client.client = mock_httpx_client
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_httpx_client.get.return_value = mock_response

        import logging

        with caplog.at_level(logging.WARNING):
            result = cisco_client.get_request(
                "https://example.com/api/test", expected_status_codes=[400]
            )

        assert result is None
        assert [r for r in caplog.records if r.levelno == logging.ERROR]

    def test_get_request_default_has_no_expected_status_codes(
        self, cisco_client, mock_httpx_client, caplog
    ):
        cisco_client.client = mock_httpx_client
        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_httpx_client.get.return_value = mock_response

        import logging

        with caplog.at_level(logging.WARNING):
            cisco_client.get_request("https://example.com/api/test")

        assert [r for r in caplog.records if r.levelno == logging.ERROR]


class TestPostRequest:
    def test_post_request_success(self, cisco_client, mock_httpx_client):
        cisco_client.client = mock_httpx_client
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_httpx_client.post.return_value = mock_response

        data = {"key": "value"}
        result = cisco_client.post_request("https://example.com/api/test", data)

        assert result == mock_response
        mock_httpx_client.post.assert_called_once_with(
            "https://example.com/api/test", data=data
        )

    def test_post_request_client_not_initialized(self, cisco_client):
        cisco_client.client = None

        result = cisco_client.post_request("https://example.com/api/test", {})

        assert result is None

    def test_post_request_timeout_exception(self, cisco_client, mock_httpx_client):
        cisco_client.client = mock_httpx_client
        mock_httpx_client.post.side_effect = httpx.TimeoutException("Timeout")

        result = cisco_client.post_request("https://example.com/api/test", {})

        assert result is None
        assert mock_httpx_client.post.call_count == cisco_client.max_retries

    def test_post_request_connect_error_retries_and_reauthenticates(
        self, cisco_client, mock_httpx_client
    ):
        cisco_client.client = mock_httpx_client
        mock_httpx_client.post.side_effect = httpx.ConnectError(
            "Connection reset by peer"
        )

        with patch.object(cisco_client, "authenticate", return_value=True) as mock_auth:
            with patch("time.sleep") as mock_sleep:
                result = cisco_client.post_request("https://example.com/api/test", {})

        assert result is None
        assert mock_httpx_client.post.call_count == cisco_client.max_retries
        assert mock_auth.call_count == cisco_client.max_retries
        assert mock_sleep.call_count == cisco_client.max_retries

    def test_post_request_transport_error_auth_also_fails_transport_error(
        self, cisco_client, mock_httpx_client, caplog
    ):
        cisco_client.client = mock_httpx_client
        mock_httpx_client.post.side_effect = httpx.ConnectError(
            "Connection reset by peer"
        )

        import logging

        with patch.object(
            cisco_client, "authenticate", side_effect=httpx.TransportError("auth down")
        ):
            with patch("time.sleep"):
                with caplog.at_level(logging.WARNING):
                    result = cisco_client.post_request(
                        "https://example.com/api/test", {}
                    )

        assert result is None
        assert "re-authentication also failed" in caplog.text

    def test_post_request_protocol_error_retries_and_reauthenticates(
        self, cisco_client, mock_httpx_client
    ):
        """Test that ProtocolError (a TransportError subclass) triggers retry logic."""
        cisco_client.client = mock_httpx_client
        mock_httpx_client.post.side_effect = httpx.RemoteProtocolError(
            "Invalid HTTP response"
        )

        with patch.object(cisco_client, "authenticate", return_value=True) as mock_auth:
            with patch("time.sleep") as mock_sleep:
                result = cisco_client.post_request("https://example.com/api/test", {})

        assert result is None
        assert mock_httpx_client.post.call_count == cisco_client.max_retries
        assert mock_auth.call_count == cisco_client.max_retries
        assert mock_sleep.call_count == cisco_client.max_retries

    def test_post_request_rate_limited(self, cisco_client, mock_httpx_client):
        cisco_client.client = mock_httpx_client
        mock_response_429 = MagicMock()
        mock_response_429.status_code = 429
        mock_response_429.headers = {"Retry-After": "3"}

        mock_response_200 = MagicMock()
        mock_response_200.status_code = 200

        mock_httpx_client.post.side_effect = [mock_response_429, mock_response_200]

        with patch("time.sleep") as mock_sleep:
            result = cisco_client.post_request("https://example.com/api/test", {})

        assert result == mock_response_200
        mock_sleep.assert_called_once_with(3)

    def test_post_request_2xx_success(self, cisco_client, mock_httpx_client):
        cisco_client.client = mock_httpx_client

        for status_code in [200, 201, 202, 204]:
            mock_response = MagicMock()
            mock_response.status_code = status_code
            mock_httpx_client.post.return_value = mock_response

            result = cisco_client.post_request("https://example.com/api/test", {})

            assert result == mock_response

    def test_post_request_unexpected_status_code(self, cisco_client, mock_httpx_client):
        cisco_client.client = mock_httpx_client
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_httpx_client.post.return_value = mock_response

        result = cisco_client.post_request("https://example.com/api/test", {})

        assert result == mock_response


class TestLogResponse:
    def test_log_response_success(self, cisco_client, caplog):
        with caplog.at_level("INFO"):
            mock_response = MagicMock()
            mock_response.status_code = 200

            cisco_client.log_response("/api/test", mock_response)

            assert "GET /api/test succeeded with status code 200" in caplog.text

    def test_log_response_failure(self, cisco_client, caplog):
        with caplog.at_level("ERROR"):
            mock_response = MagicMock()
            mock_response.status_code = 404

            cisco_client.log_response("/api/test", mock_response)

            assert "GET /api/test failed with status code 404" in caplog.text


class TestFetchData:
    def test_fetch_data_success(self, cisco_client):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"key": "value"}

        with patch.object(cisco_client, "get_request", return_value=mock_response):
            result = cisco_client.fetch_data("/api/test")

        assert result == {"key": "value"}

    def test_fetch_data_list_response(self, cisco_client):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = ["item1", "item2"]

        with patch.object(cisco_client, "get_request", return_value=mock_response):
            result = cisco_client.fetch_data("/api/test")

        assert result == ["item1", "item2"]

    def test_fetch_data_no_response(self, cisco_client):
        with patch.object(cisco_client, "get_request", return_value=None):
            result = cisco_client.fetch_data("/api/test")

        assert result is None

    def test_fetch_data_json_decode_error(self, cisco_client):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.side_effect = ValueError("Invalid JSON")

        with patch.object(cisco_client, "get_request", return_value=mock_response):
            result = cisco_client.fetch_data("/api/test")

        assert result is None

    def test_fetch_data_unknown_type_response(self, cisco_client):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = "bar"

        with patch.object(cisco_client, "get_request", return_value=mock_response):
            result = cisco_client.fetch_data("/api/test")

        assert result is None


class TestFetchDataPagination:
    def test_fetch_data_pagination_passes_expected_status_codes(self, cisco_client):
        with patch.object(cisco_client, "get_request", return_value=None) as mock_get:
            result = cisco_client.fetch_data_pagination("/api/test", [400])

        assert result is None
        mock_get.assert_called_once_with("https://example.com/api/test?offset=1", [400])

    def test_fetch_data_pagination_single_page(self, cisco_client):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"response": [{"id": 1}, {"id": 2}]}

        with patch.object(cisco_client, "get_request", return_value=mock_response):
            result = cisco_client.fetch_data_pagination("/api/test")

        assert result == {"response": [{"id": 1}, {"id": 2}]}

    def test_fetch_data_pagination_multiple_pages(self, cisco_client):
        mock_response_1 = MagicMock()
        mock_response_1.status_code = 200
        mock_response_1.json.return_value = {
            "response": [{"id": i} for i in range(500)]
        }

        mock_response_2 = MagicMock()
        mock_response_2.status_code = 200
        mock_response_2.json.return_value = {
            "response": [{"id": i} for i in range(500, 600)]
        }

        with patch.object(
            cisco_client, "get_request", side_effect=[mock_response_1, mock_response_2]
        ):
            result = cisco_client.fetch_data_pagination("/api/test")

        assert isinstance(result, dict)
        assert "response" in result
        assert isinstance(result["response"], list)
        assert len(result["response"]) == 600
        assert result["response"][0]["id"] == 0
        assert result["response"][-1]["id"] == 599

    @staticmethod
    def _pages_with_repeated_record(sites, repeated):
        """Build a get_request replacement that returns 500 sites and `repeated` per page."""

        def get_request(url, expected_status_codes=()):
            offset = int(url.rsplit("offset=", 1)[1])
            page = sites[offset - 1 : offset - 1 + 500]
            response = MagicMock()
            response.status_code = 200
            response.json.return_value = {"response": page + [repeated] if page else []}
            return response

        return get_request

    def test_fetch_data_pagination_drops_record_repeated_on_every_page(
        self, deduping_client
    ):
        root = {"id": "root", "name": "Global"}
        sites = [{"id": f"site-{i}", "name": f"Site{i}"} for i in range(1161)]
        get_request = self._pages_with_repeated_record(sites, root)

        with patch.object(deduping_client, "get_request", side_effect=get_request):
            result = deduping_client.fetch_data_pagination("/api/sites")

        records = result["response"]
        assert len(records) == 1162
        assert [record["id"] for record in records].count("root") == 1
        # The root stays where the first page returned it, and no other record moved.
        assert records[500] == root
        assert records[:500] == sites[:500]
        assert records[501:] == sites[500:]

    def test_fetch_data_pagination_keeps_paging_when_a_full_page_loses_a_record(
        self, deduping_client
    ):
        root = {"id": "root"}
        sites = [{"id": f"site-{i}"} for i in range(1000)]
        get_request = self._pages_with_repeated_record(sites, root)

        with patch.object(
            deduping_client, "get_request", side_effect=get_request
        ) as mock_get:
            result = deduping_client.fetch_data_pagination("/api/sites")

        # The second page has 501 items as received and 500 after the repeat is dropped.
        # Both are no shorter than a full page, so the third request must still be made.
        urls = [call.args[0] for call in mock_get.call_args_list]
        assert urls[-1].endswith("offset=1001")
        assert len(result["response"]) == 1001

    def test_fetch_data_pagination_keeps_identical_records_within_a_page(
        self, deduping_client
    ):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"response": [{"id": 1}, {"id": 1}]}

        with patch.object(deduping_client, "get_request", return_value=mock_response):
            result = deduping_client.fetch_data_pagination("/api/test")

        assert result == {"response": [{"id": 1}, {"id": 1}]}

    def test_fetch_data_pagination_keeps_repeated_values_that_are_not_objects(
        self, deduping_client
    ):
        first = MagicMock()
        first.status_code = 200
        first.json.return_value = ["shared"] + [f"a{i}" for i in range(499)]
        second = MagicMock()
        second.status_code = 200
        second.json.return_value = ["shared", "b"]

        with patch.object(deduping_client, "get_request", side_effect=[first, second]):
            result = deduping_client.fetch_data_pagination("/api/test")

        assert result.count("shared") == 2

    def test_fetch_data_pagination_ignores_key_order_when_comparing_records(
        self, deduping_client
    ):
        first = MagicMock()
        first.status_code = 200
        first.json.return_value = {
            "response": [{"id": 1, "name": "a"}] + [{"id": i} for i in range(2, 501)]
        }
        second = MagicMock()
        second.status_code = 200
        second.json.return_value = {"response": [{"name": "a", "id": 1}, {"id": 600}]}

        with patch.object(deduping_client, "get_request", side_effect=[first, second]):
            result = deduping_client.fetch_data_pagination("/api/test")

        assert [record["id"] for record in result["response"]].count(1) == 1
        assert result["response"][-1] == {"id": 600}

    def test_fetch_data_pagination_keeps_records_repeated_across_pages_by_default(
        self, cisco_client
    ):
        assert cisco_client.dedupe_across_pages is False
        root = {"id": "root"}
        sites = [{"id": f"site-{i}"} for i in range(600)]
        get_request = self._pages_with_repeated_record(sites, root)

        with patch.object(cisco_client, "get_request", side_effect=get_request):
            result = cisco_client.fetch_data_pagination("/api/sites")

        records = result["response"]
        assert len(records) == 602
        assert [record["id"] for record in records].count("root") == 2

    def test_catalystcenter_enables_dedupe_across_pages(self):
        assert CiscoClientCATALYSTCENTER.dedupe_across_pages is True

    def test_fetch_data_pagination_no_response_wrapper(self, cisco_client):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = [{"id": 1}, {"id": 2}]

        with patch.object(cisco_client, "get_request", return_value=mock_response):
            result = cisco_client.fetch_data_pagination("/api/test")

        assert result == [{"id": 1}, {"id": 2}]

    def test_fetch_data_pagination_single_item_response(self, cisco_client):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"response": {"id": 1, "name": "test"}}

        with patch.object(cisco_client, "get_request", return_value=mock_response):
            result = cisco_client.fetch_data_pagination("/api/test")

        assert result == {"response": [{"id": 1, "name": "test"}]}

    def test_fetch_data_pagination_no_response(self, cisco_client):
        with patch.object(cisco_client, "get_request", return_value=None):
            result = cisco_client.fetch_data_pagination("/api/test")

        assert result is None

    def test_fetch_data_pagination_json_decode_error(self, cisco_client):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.side_effect = ValueError("Invalid JSON")

        with patch.object(cisco_client, "get_request", return_value=mock_response):
            result = cisco_client.fetch_data_pagination("/api/test")

        assert result is None


class TestWriteToArchive:
    def test_write_to_archive(self, cisco_client):
        test_data = {"key": "value", "number": 42}

        with patch("zipfile.ZipFile") as mock_zipfile:
            mock_zip_instance = mock_zipfile.return_value.__enter__.return_value
            cisco_client.write_to_archive(test_data, "test_output.zip", "test_tech")

        mock_zipfile.assert_called_once_with(
            "test_output.zip", "w", zipfile.ZIP_DEFLATED
        )
        mock_zip_instance.writestr.assert_called_once()

        # Verify the JSON file name and content
        call_args = mock_zip_instance.writestr.call_args
        filename, content = call_args[0]
        assert filename == "test_tech.json"
        assert "key" in content
        assert "value" in content


class TestCreateEndpointDict:
    def test_create_endpoint_dict(self):
        endpoint = {"name": "test_endpoint", "endpoint": "/api/test"}

        result = CiscoClientController.create_endpoint_dict(endpoint)

        assert result == {"test_endpoint": []}

    def test_create_endpoint_dict_different_names(self):
        endpoints = [
            {"name": "users", "endpoint": "/api/users"},
            {"name": "devices", "endpoint": "/api/devices"},
        ]

        for endpoint in endpoints:
            result = CiscoClientController.create_endpoint_dict(endpoint)
            assert result == {endpoint["name"]: []}
