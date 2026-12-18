import concurrent.futures
import datetime
import logging
import os
import re
import threading
from collections.abc import Callable
from functools import partial
from typing import Any
from urllib.parse import quote

import httpx
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
)
from tinydb import Query, TinyDB

from nac_collector.controller.base import CiscoClientController
from nac_collector.resource_manager import ResourceManager

logger = logging.getLogger("main")


class CiscoClientCATALYSTCENTER(CiscoClientController):
    """
    This class inherits from the abstract class CiscoClientController. It's used for authenticating
    with the Cisco Catalyst Center API and retrieving data from various endpoints.
    Authentication is username/password based and a session is created upon successful
    authentication for subsequent requests.
    """

    DNAC_AUTH_ENDPOINT = "/dna/system/api/v1/auth/token"
    SOLUTION = "catalystcenter"
    SKIP_TMPS = os.environ.get("NAC_SKIP_TMP", "").lower()

    # The site list (/dna/intent/api/v2/site) repeats the Global root on every page.
    dedupe_across_pages = True

    global_site_id: str | None = None

    "Used for mapping credentials to the correct endpoint"
    mappings = {
        "credentials_snmpv3": "snmpV3",
        "credentials_snmpv2_read": "snmpV2cRead",
        "credentials_snmpv2_write": "snmpV2cWrite",
        "credentials_cli": "cliCredential",
        "credentials_https_read": "httpsRead",
        "credentials_https_write": "httpsWrite",
        "user": "users",
        "role": "roles",
    }

    # Load ID lookup data using ResourceManager
    # Lookups are essential because some endpoint IDs required in Catalyst Center do not follow simple child URL patterns.
    # Instead, they have a fixed structure that cannot be inferred directly from the provider file.
    # As a result, a lookup file is necessary to retrieve the correct IDs.
    @staticmethod
    def _load_id_lookup() -> dict[str, Any]:
        """Load and convert the YAML list format to dictionary format for internal use."""
        yaml_data = ResourceManager.get_packaged_lookup_content("catalystcenter")
        if not yaml_data or not isinstance(yaml_data, list):
            return {}

        # Convert list format to dictionary format for internal use
        lookup_dict: dict[str, Any] = {}
        for entry in yaml_data:
            if isinstance(entry, dict) and "endpoint" in entry:
                endpoint_key = entry["endpoint"]
                # Create lookup entry without the 'endpoint' key
                lookup_entry = {k: v for k, v in entry.items() if k != "endpoint"}
                lookup_dict[endpoint_key] = lookup_entry

        return lookup_dict

    id_lookup = _load_id_lookup()

    def __init__(
        self,
        username: str,
        password: str,
        base_url: str,
        max_retries: int,
        retry_after: int,
        timeout: int,
        ssl_verify: bool,
    ) -> None:
        self.db = TinyDB("./tmp_db.json")
        self.job = Query()
        self.start_time = datetime.datetime.now().isoformat()
        self.lock = threading.Lock()
        super().__init__(
            username, password, base_url, max_retries, retry_after, timeout, ssl_verify
        )
        with self.lock:
            existing = self.db.get(self.job.url == self.base_url)
        if existing and self.SKIP_TMPS != "true":
            choice = input(
                f"Detected unfinished job for {self.base_url}"
                f"Do you want to (r)esume it or delete it and (s)tart from scratch"
            )
            if choice == "r":
                logger.info("Resuming...")
            else:
                logger.info(
                    "Starting from scratch, removing existing temporary data..."
                )
                self.db.remove(self.job.url == self.base_url)

    def authenticate(self) -> bool:
        """
        Perform token-based authentication.

        Returns:
            bool: True if authentication is successful, False otherwise.
        """

        auth_url = f"{self.base_url}{self.DNAC_AUTH_ENDPOINT}"

        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": "application/json",
        }

        # Create httpx session (retry logic handled by base class)
        session = httpx.Client(
            verify=self.ssl_verify,
            timeout=self.timeout,
        )

        response = session.post(
            auth_url,
            auth=(self.username, self.password),
            headers=headers,
        )

        if response and response.status_code == 200:
            logger.info("Authentication Successful for URL: %s", auth_url)

            token = response.json()["Token"]

            self.client = httpx.Client(
                verify=self.ssl_verify,
                timeout=self.timeout,
            )
            self.client.headers.update(
                {
                    "Content-Type": "application/json",
                    "x-auth-token": token,
                }
            )
            return True

        logger.error(
            "Authentication failed with status code: %s",
            response.status_code,
        )
        return False

    def process_endpoint_data(
        self,
        endpoint: dict[str, Any],
        endpoint_dict: dict[str, Any],
        data: dict[str, Any] | list[Any] | None,
        id_: str | None = None,
    ) -> dict[str, Any]:
        """
        Process the data for a given endpoint and update the endpoint_dict.

        Parameters:
            endpoint (dict): The endpoint configuration.
            endpoint_dict (dict): The dictionary to store processed data.
            data (dict or list): The data fetched from the endpoint.

        Returns:
            dict: The updated endpoint dictionary with processed data.
        """
        first_new_entry = len(endpoint_dict[endpoint["name"]])
        endpoint_key = endpoint.get("endpoint")
        if endpoint_key and endpoint_key in self.id_lookup:
            new_endpoint = self.id_lookup[endpoint_key]["target_endpoint"]
        else:
            new_endpoint = endpoint["endpoint"]

        if data is None:
            endpoint_dict[endpoint["name"]].append(
                {"data": {}, "endpoint": new_endpoint}
            )

        # License API returns a list of dictionaries
        elif isinstance(data, list):
            entry = {"data": data, "endpoint": new_endpoint}
            endpoint_dict[endpoint["name"]].append(entry)
        elif data and isinstance(data.get("response"), dict):
            response_data = data.get("response")
            if response_data:
                for k, v in response_data.items():
                    if (
                        self.mappings.get(endpoint["name"])
                        and self.mappings[endpoint["name"]] == k
                    ):
                        for i in v:
                            child_entry = {
                                "data": i,
                                "endpoint": new_endpoint + "/" + self.get_id_value(i),
                            }
                            endpoint_dict[endpoint["name"]].append(child_entry)
                    else:
                        elem = {"data": v, "endpoint": new_endpoint, "name": k}
                        if id_ is not None:
                            elem["id"] = id_
                        endpoint_dict[endpoint["name"]].append(elem)

        elif isinstance(data, dict) and isinstance(data.get("response"), list):
            response_list = data["response"]
            lookup_config = self.id_lookup.get(endpoint_key, {}) if endpoint_key else {}
            if (
                lookup_config.get("emit_per_item")
                and response_list
                and all(isinstance(i, dict) for i in response_list)
            ):
                for item in response_list:
                    item_id = self.get_id_value(item)
                    item_endpoint = (
                        new_endpoint.replace("%v", item_id) if item_id else new_endpoint
                    )
                    endpoint_dict[endpoint["name"]].append(
                        {
                            "data": item,
                            "endpoint": item_endpoint,
                        }
                    )
            else:
                endpoint_dict[endpoint["name"]].append(
                    {"data": response_list, "endpoint": endpoint["endpoint"]}
                )
        elif data and data.get("response"):
            response_items = data.get("response")
            if response_items:
                for i in response_items:
                    item_entry = {
                        "data": i,
                        "endpoint": new_endpoint + "/" + self.get_id_value(i),
                    }
                    endpoint_dict[endpoint["name"]].append(item_entry)

        for entry in endpoint_dict[endpoint["name"]][first_new_entry:]:
            self.attach_import_id_parts(endpoint, entry, id_)
        return endpoint_dict

    @staticmethod
    def build_terraform_import_ids(
        endpoint: dict[str, Any],
        obj: dict[str, Any],
        parent_id: str | None,
    ) -> list[str] | None:
        """Read ordered provider ID parts from one object and its request context.

        Group expansion and Terraform module keys belong to the import middleware.
        Missing or non-scalar components leave the identity for that middleware.
        """
        recipe = endpoint.get("import_id_attributes")
        if not recipe:
            return None
        parts = []
        for part in recipe:
            value = (
                parent_id
                if part.get("source") == "parent"
                else obj.get(part.get("field"))
            )
            if not isinstance(value, str | int) or isinstance(value, bool):
                return None
            parts.append(CiscoClientCATALYSTCENTER._sanitize_lookup_value(str(value)))
        return parts

    @staticmethod
    def attach_import_id_parts(
        endpoint: dict[str, Any],
        entry: dict[str, Any],
        parent_id: str | None,
    ) -> None:
        """Attach provider IDs beside data without changing its shape.

        Object keys are JSON pointers relative to entry['data']: '' is a single
        object and '/0', '/1', ... identify list members. The recipe identifies
        the provider ID format so middleware can distinguish bulk variants.
        """
        recipe = endpoint.get("import_id_attributes")
        if not recipe:
            return
        data = entry.get("data")
        objects = enumerate(data) if isinstance(data, list) else [(None, data)]
        values = {}
        for index, obj in objects:
            if not isinstance(obj, dict):
                continue
            parts = CiscoClientCATALYSTCENTER.build_terraform_import_ids(
                endpoint, obj, parent_id
            )
            if parts is not None:
                values["" if index is None else f"/{index}"] = parts
        entry["terraform_import_id_parts"] = {"attributes": recipe, "objects": values}

    def fetch_data_alternate(self, endpoint: dict[str, Any]) -> dict[str, Any] | None:
        """
        Retrieve data from an alternate endpoint if defined in id_lookup.
        Parameters:
            endpoint (dict): The endpoint configuration.
        Returns:
            dict: The dictionary containing the data retrieved from the alternate endpoint.
        """

        endpoint_key = endpoint.get("endpoint")
        if not endpoint_key or endpoint_key not in self.id_lookup:
            return None

        source_endpoints = [self.id_lookup[endpoint_key]["source_endpoint"]]
        source_endpoints.extend(
            self.id_lookup[endpoint_key].get("additional_source_endpoints", [])
        )
        look_data: Any = None
        for source_endpoint in source_endpoints:
            id_lookup_data = self.fetch_data_pagination(source_endpoint)
            if not (isinstance(id_lookup_data, dict) and "response" in id_lookup_data):
                continue
            response = id_lookup_data["response"]
            if look_data is None:
                look_data = response
            elif isinstance(look_data, list) and isinstance(response, list):
                look_data.extend(response)
        if look_data is None:
            return None
        if "/template-programmer/template/version" in endpoint.get(
            "endpoint", ""
        ):  # bandaid, this endpoint contains ids deeper than usual
            if isinstance(look_data, list):
                look_data = [
                    tpl
                    for el in look_data
                    for tpl in el.get("templates", [])
                    if isinstance(el, dict)
                ]
        endpoint_key = endpoint.get("endpoint", "")
        lookup_config = self.id_lookup.get(endpoint_key, {})
        nested_key = lookup_config.get("source_nested_key")
        if nested_key and isinstance(look_data, list):
            look_data = [
                instance
                for group in look_data
                if isinstance(group, dict)
                for instance in group.get(nested_key, [])
                if isinstance(instance, dict)
            ]
        source_filter = lookup_config.get("source_filter")
        if source_filter and isinstance(look_data, list):
            look_data = [
                i
                for i in look_data
                if isinstance(i, dict) and self._matches_filter(i, source_filter)
            ]
        membership_filter = lookup_config.get("source_membership_filter")
        if membership_filter and isinstance(look_data, list):
            allowed_values = self._fetch_membership_values(membership_filter)
            if allowed_values is None:
                return None
            source_field = membership_filter["source_field"]
            look_data = [
                i
                for i in look_data
                if isinstance(i, dict) and i.get(source_field) in allowed_values
            ]
        any_filters = lookup_config.get("source_filter_any")
        if any_filters and isinstance(look_data, list):
            matchers = self._build_any_matchers(any_filters)
            look_data = [
                i
                for i in look_data
                if isinstance(i, dict) and any(match(i) for match in matchers)
            ]
        if endpoint_key in self.id_lookup:
            source_key = self.id_lookup[endpoint_key]["source_key"]
            id_list = [
                i.get(source_key)
                for i in look_data
                if isinstance(i, dict) and source_key in i
            ]
        else:
            id_list = []
        data_list = []
        for id_ in id_list:
            # Lookup values may be names (e.g. siteNameHierarchy) whose spaces are
            # significant, so keep them and URL-encode instead of stripping them.
            id_ = self._sanitize_lookup_value(str(id_))
            lookup_endpoint = self.id_lookup[endpoint_key]["target_endpoint"].replace(
                "%v", quote(id_, safe="/")
            )
            data = self.fetch_data_pagination(
                lookup_endpoint, endpoint.get("expected_status_codes", ())
            )
            if isinstance(data, dict) and data.get("response"):
                data = data["response"]
            if (
                lookup_config.get("unwrap_single_response")
                and isinstance(data, list)
                and len(data) == 1
                and isinstance(data[0], dict)
            ):
                data = data[0]
            if isinstance(data, dict):
                data[self.id_lookup[endpoint_key].get("target_key", "id")] = id_
            elif isinstance(data, list):
                data = {
                    self.id_lookup[endpoint_key].get("target_key", "id"): id_,
                    "data": data,
                }
            data_list.append(data)
        data = {"response": data_list}
        return data

    @staticmethod
    def _matches_filter(item: dict[str, Any], source_filter: dict[str, Any]) -> bool:
        """
        Check whether a source item matches every field in a lookup's source_filter.

        Parameters:
            item (dict): A single item from the source endpoint response.
            source_filter (dict): Mapping of field name to an allowed value, or a
                list of allowed values.

        Returns:
            bool: True if every filtered field holds an allowed value.
        """
        for field, allowed in source_filter.items():
            allowed_values = allowed if isinstance(allowed, list) else [allowed]
            if item.get(field) not in allowed_values:
                return False
        return True

    def _build_any_matchers(
        self, any_filters: list[dict[str, Any]]
    ) -> list[Callable[[dict[str, Any]], bool]]:
        """
        Build one predicate per condition in a lookup's source_filter_any.

        Each condition holds either a 'source_filter' or a 'source_membership_filter'.
        A membership condition whose endpoint cannot be fetched matches nothing, so
        the remaining conditions still apply.

        Parameters:
            any_filters (list): The source_filter_any conditions.

        Returns:
            list: Predicates that each take a source item and return a bool.
        """
        matchers: list[Callable[[dict[str, Any]], bool]] = []
        for condition in any_filters:
            if "source_filter" in condition:
                matchers.append(
                    partial(
                        self._matches_filter, source_filter=condition["source_filter"]
                    )
                )
            elif "source_membership_filter" in condition:
                membership = condition["source_membership_filter"]
                allowed = self._fetch_membership_values(membership) or set()
                matchers.append(
                    partial(
                        self._matches_membership,
                        field=membership["source_field"],
                        allowed=allowed,
                    )
                )
        return matchers

    @staticmethod
    def _matches_membership(
        item: dict[str, Any], field: str, allowed: set[Any]
    ) -> bool:
        """
        Check whether a source item's field value is in an allowed set.
        """
        return item.get(field) in allowed

    def _fetch_membership_values(
        self, membership_filter: dict[str, Any]
    ) -> set[Any] | None:
        """
        Collect the values a source item must match to pass a source_membership_filter.

        Parameters:
            membership_filter (dict): The filter config with 'membership_endpoint'
                (queried for the allowed items) and 'membership_key' (the field
                read from them). If 'membership_source_endpoint' and
                'membership_source_key' are set, membership_endpoint contains a
                '%v' placeholder and is queried once per value of
                membership_source_key in the membership_source_endpoint response.

        Returns:
            set or None: The allowed values, or None if the endpoint could not be fetched.
        """
        membership_endpoint = membership_filter["membership_endpoint"]
        membership_source = membership_filter.get("membership_source_endpoint")
        if membership_source:
            source_data = self.fetch_data_pagination(membership_source)
            if not isinstance(source_data, dict) or "response" not in source_data:
                logger.warning(
                    "Could not fetch membership source endpoint: %s",
                    membership_source,
                )
                return None
            source_key = membership_filter["membership_source_key"]
            endpoints = [
                membership_endpoint.replace(
                    "%v", quote(self._sanitize_lookup_value(str(i[source_key])))
                )
                for i in source_data["response"]
                if isinstance(i, dict) and source_key in i
            ]
        else:
            endpoints = [membership_endpoint]

        membership_key = membership_filter["membership_key"]
        values: set[Any] = set()
        fetched_any = False
        for url in endpoints:
            membership_data = self.fetch_data_pagination(url)
            if (
                not isinstance(membership_data, dict)
                or "response" not in membership_data
            ):
                logger.warning("Could not fetch membership filter endpoint: %s", url)
                continue
            fetched_any = True
            values.update(
                i[membership_key]
                for i in membership_data["response"]
                if isinstance(i, dict) and membership_key in i
            )
        if endpoints and not fetched_any:
            return None
        return values

    def get_from_endpoints_data(
        self, endpoints_data: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """
        Retrieve data from a list of endpoint definitions provided as data structure.

        Parameters:
            endpoints_data (list[dict[str, Any]]): List of endpoint definitions with name and endpoint keys.

        Returns:
            dict: The final dictionary containing the data retrieved from the endpoints.
        """
        endpoints = endpoints_data
        # Initialize an empty dictionary
        final_dict = {}

        # Iterate over all endpoints
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=None,
        ) as progress:
            task = progress.add_task("Processing endpoints", total=len(endpoints))
            with concurrent.futures.ThreadPoolExecutor() as executor:
                results = []
                futures = [
                    executor.submit(self.process_endpoint, endpoint)
                    for endpoint in endpoints
                ]
                for future in concurrent.futures.as_completed(futures):
                    results.append(future.result())
                    progress.advance(task)
            for r in results:
                if r is not None:
                    final_dict.update(r)
            return final_dict

    @staticmethod
    def get_id_value(i: dict[str, Any]) -> str | None:
        """
        Attempts to get the 'id' or 'name' value from a dictionary.

        Parameters:
            i (dict): The dictionary to get the 'id', 'name', 'userId' or 'siteId' value from.

        Returns:
            str or None: The 'id', 'name', 'userId' or 'siteId' value if it exists, None otherwise.
        """
        params = ["id", "name", "userId", "siteId"]
        for p in params:
            x = i.get(p)
            if x is not None:
                return CiscoClientCATALYSTCENTER._sanitize_id(str(x))
        return None

    @staticmethod
    def _sanitize_id(value: str) -> str:
        """
        Strip whitespace and non-printable characters from an ID value.
        """
        return re.sub(r"[\x00-\x1f\x7f-\x9f\s]", "", value)

    @staticmethod
    def _sanitize_lookup_value(value: str) -> str:
        """
        Strip non-printable characters and surrounding whitespace from a lookup
        value, preserving internal spaces.
        """
        return re.sub(r"[\x00-\x1f\x7f-\x9f]", "", value).strip()

    def process_endpoint(self, endpoint: dict[str, Any]) -> dict[str, Any] | None:
        with self.lock:
            existing = self.db.get(
                (self.job.url == self.base_url)
                & (self.job.endpoint_name == endpoint["name"])
            )
        if existing and self.SKIP_TMPS != "true":
            logger.info("Got endpoint: %s data from tmp db", endpoint["name"])
            content = existing.get("content")
            if isinstance(content, dict):
                return content
            return None

        logger.info("Processing endpoint: %s", endpoint["name"])

        endpoint_dict = CiscoClientController.create_endpoint_dict(endpoint)
        endpoint_key = endpoint.get("endpoint")
        if endpoint_key and endpoint_key in self.id_lookup:
            logger.info(
                "Alternate endpoint found: %s",
                self.id_lookup[endpoint_key]["source_endpoint"],
            )
            data = self.fetch_data_alternate(endpoint)
            if data is None:
                return None
        else:
            fetched_data = self.fetch_data_pagination(
                endpoint["endpoint"], endpoint.get("expected_status_codes", ())
            )
            if isinstance(fetched_data, dict):
                data = fetched_data
            else:
                data = None

        if (
            endpoint["name"] == "site" and data and "response" in data
        ):  # save global site id for other purposes
            global_sites = [
                x
                for x in data["response"]
                if isinstance(x, dict) and x.get("name") == "Global"
            ]
            if global_sites:
                self.global_site_id = str(global_sites[0].get("id", ""))

        endpoint_dict = self.process_endpoint_data(endpoint, endpoint_dict, data)

        if endpoint.get("children"):
            parent_endpoint_ids = []
            for item in endpoint_dict[endpoint["name"]]:
                try:
                    if isinstance(item["data"], list):
                        parent_endpoint_ids.extend([x["id"] for x in item["data"]])
                    else:
                        parent_endpoint_ids.append(item["data"]["id"])
                except KeyError:
                    continue

            lock = threading.Lock()

            def _process_child(children_endpoint: dict[str, Any]) -> None:
                """
                Process a single children_endpoint for all parent IDs.
                Runs sequentially for the given child, but in parallel
                with other children.
                """
                log_msg = "{}/%v{}".format(
                    endpoint["endpoint"],
                    children_endpoint["endpoint"],
                )
                logger.info("Processing children endpoint: %s", log_msg)

                parent_ids = parent_endpoint_ids
                if (
                    children_endpoint["name"] == "wireless_ssid"
                ):  # bandaid - This child endpoint only has data for global site, so we skip every other site
                    parent_ids = [self.global_site_id]

                for parent_id in parent_ids:
                    sanitized_parent_id = self._sanitize_id(str(parent_id))
                    child_dict = CiscoClientController.create_endpoint_dict(
                        children_endpoint
                    )

                    joined_endpoint = f"{endpoint['endpoint']}/{sanitized_parent_id}{children_endpoint['endpoint']}"
                    data = self.fetch_data_pagination(
                        joined_endpoint,
                        children_endpoint.get("expected_status_codes", ()),
                    )
                    child_dict = self.process_endpoint_data(
                        children_endpoint, child_dict, data, parent_id
                    )
                    if len(child_dict.get(children_endpoint["name"], [])) > 0:
                        child_dict[children_endpoint["name"]][0]["id"] = parent_id
                    with lock:
                        for _idx, entry in enumerate(endpoint_dict[endpoint["name"]]):
                            if isinstance(entry.get("data"), list):
                                for _ in entry["data"]:
                                    current = entry.setdefault("children", {}).get(
                                        children_endpoint["name"]
                                    )
                                    if current is None:
                                        entry["children"][children_endpoint["name"]] = [
                                            child_dict[children_endpoint["name"]]
                                        ]
                                    else:
                                        current.append(
                                            child_dict[children_endpoint["name"]]
                                        )
                                    break

                            else:
                                if entry.get("data", {}).get("id") == parent_id:
                                    entry.setdefault("children", {})[
                                        children_endpoint["name"]
                                    ] = child_dict[children_endpoint["name"]]

            with concurrent.futures.ThreadPoolExecutor() as executor:
                list(executor.map(_process_child, endpoint["children"]))
        with self.lock:
            self.db.upsert(
                {
                    "url": self.base_url,
                    "content": endpoint_dict,
                    "endpoint_name": endpoint["name"],
                    "job_start": self.start_time,
                },
                (self.job.url == self.base_url)
                & (self.job.endpoint_name == endpoint["name"]),
            )

        return endpoint_dict
