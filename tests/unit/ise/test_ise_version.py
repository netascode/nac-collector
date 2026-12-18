from pathlib import Path

import pytest
from ruamel.yaml import YAML

from nac_collector.controller.ise import CiscoClientISE
from nac_collector.endpoint_resolver import EndpointResolver

pytestmark = pytest.mark.unit

ISE_ENDPOINTS = (
    Path(__file__).parents[3] / "nac_collector" / "resources" / "endpoints" / "ise.yaml"
)

VERSION_ENDPOINT = {"name": "ise_version", "endpoint": "/api/v1/patch"}
OTHER_ENDPOINT = {"name": "other_endpoint", "endpoint": "/api/v1/other"}


@pytest.fixture
def cisco_client():
    return CiscoClientISE(
        username="test_user",
        password="test_password",
        base_url="https://example.com",
        max_retries=3,
        retry_after=1,
        timeout=5,
        ssl_verify=False,
    )


def _process(client, data, endpoint=VERSION_ENDPOINT):
    endpoint_dict = {endpoint["name"]: []}
    return client.process_endpoint_data(endpoint, endpoint_dict, data)


def test_version_response_with_patches_is_recorded(cisco_client):
    # /api/v1/patch returns a plain dict (no "response" or "SearchResult" wrapper).
    # process_endpoint_data must keep it as a single item instead of dropping it.
    data = {
        "iseVersion": "3.5.0.527",
        "patchVersion": [{"patchNumber": 4, "installDate": "Tue Oct 06 22:08:46 2026"}],
    }

    result = _process(cisco_client, data)

    assert result["ise_version"] == [{"data": data, "endpoint": "/api/v1/patch"}]


def test_version_response_with_no_patches_is_recorded(cisco_client):
    # A node with no patches returns an empty patchVersion list. The version is
    # still known, so the record must be kept.
    data = {"iseVersion": "3.3.0.430", "patchVersion": []}

    result = _process(cisco_client, data)

    assert result["ise_version"] == [{"data": data, "endpoint": "/api/v1/patch"}]


def test_version_unavailable_is_recorded_as_empty(cisco_client):
    # A failed fetch (None) keeps the existing contract: an empty data dict.
    result = _process(cisco_client, None)

    assert result["ise_version"] == [{"data": {}, "endpoint": "/api/v1/patch"}]


def test_wrapped_response_without_version_keys_is_unchanged(cisco_client):
    # Dicts that carry a "response" wrapper keep their existing handling.
    data = {"response": {"matrixMode": "SINGLE_MATRIX"}}

    result = _process(cisco_client, data)

    assert result["ise_version"] == [
        {"data": {"matrixMode": "SINGLE_MATRIX"}, "endpoint": "/api/v1/patch"}
    ]


@pytest.mark.parametrize(
    "data",
    [
        {"someKey": "value"},
        {"patchVersion": []},
        {},
    ],
    ids=["unrelated-plain-dict", "patch-list-without-iseVersion", "empty-dict"],
)
def test_plain_dict_without_known_keys_is_still_skipped(cisco_client, data):
    # The iseVersion branch must stay narrow: a plain dict with no "response",
    # "SearchResult" or "iseVersion" key is dropped exactly as before, so other
    # endpoints are unaffected. "patchVersion" alone is the closest near-miss.
    result = _process(cisco_client, data, endpoint=OTHER_ENDPOINT)

    assert result["other_endpoint"] == []


def test_search_result_still_uses_ers_handling(mocker, cisco_client):
    # The iseVersion branch sits before the SearchResult branch. A SearchResult
    # response must still reach the ERS handling, not be stored as one item.
    item = {"id": "1", "name": "name-1"}
    mocker.patch.object(cisco_client, "process_ers_api_results", return_value=[item])
    data = {"SearchResult": {"resources": []}}

    result = _process(cisco_client, data, endpoint=OTHER_ENDPOINT)

    assert result["other_endpoint"] == [{"data": item, "endpoint": "/api/v1/other/1"}]


def test_documented_exclude_endpoint_removes_ise_version():
    # The README tells users to run `--exclude-endpoint ise_version`. Pin that
    # exact name against the packaged ISE definitions, so a regeneration that
    # drops or renames the entry fails here instead of breaking the command.
    endpoints = YAML(typ="safe", pure=True).load(
        ISE_ENDPOINTS.read_text(encoding="utf-8")
    )
    assert "ise_version" in [e["name"] for e in endpoints]

    result = EndpointResolver.exclude_endpoints(endpoints, ["ise_version"])

    assert "ise_version" not in [e["name"] for e in result]
    assert len(result) == len(endpoints) - 1


def test_version_is_collected_through_endpoint_loop(mocker, cisco_client):
    # End to end through get_from_endpoints_data with fetch_data mocked.
    data = {"iseVersion": "3.3.0.430", "patchVersion": []}
    mocker.patch.object(cisco_client, "fetch_data", return_value=data)

    result = cisco_client.get_from_endpoints_data([VERSION_ENDPOINT])

    assert result["ise_version"] == [{"data": data, "endpoint": "/api/v1/patch"}]
