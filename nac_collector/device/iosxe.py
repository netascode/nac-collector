from typing import Any

import httpx

from nac_collector.device.base import CiscoClientDevice


class CiscoClientIOSXE(CiscoClientDevice):
    """
    IOSXE device collection via RESTCONF API.
    Supports Catalyst switches and routers running IOSXE.
    """

    SOLUTION = "iosxe"
    DEFAULT_PROTOCOL = "restconf"
    # The whole configuration datastore: Cisco-IOS-XE-native:native and its sibling
    # top-level models, such as the Cisco-IOS-XE-wireless-*-cfg models that hold the
    # Catalyst 9800 wireless configuration. These are the models the SSH command returns.
    CONFIG_ENDPOINT = "/restconf/data?content=config"
    # Used only when a device refuses the whole datastore
    NATIVE_ENDPOINT = "/restconf/data/Cisco-IOS-XE-native:native"
    # RESTCONF wraps the whole datastore in this key (RFC 8040)
    RESTCONF_DATA_KEY = "ietf-restconf:data"
    # Responses to the whole-datastore request that mean the endpoint itself was refused,
    # so collecting native alone is worth trying. Authentication and authorization
    # failures (401, 403) are not retried: a second attempt adds a failed login.
    FALLBACK_STATUS_CODES = frozenset({400, 404, 405, 500, 501})
    # Increased timeout for /restconf/data requests (120 seconds)
    RESTCONF_DATA_TIMEOUT = 120
    # SSH timeout for connection and command execution (60 seconds)
    SSH_TIMEOUT = 60
    # SSH command to get configuration in restconf-json format
    SSH_COMMAND = "show running-config | format restconf-json"

    def authenticate_device(self, device: dict[str, Any]) -> bool:
        """
        Authentication is handled as part of the collection process.
        This method always returns True as there's no separate authentication phase.
        """
        return True

    def collect_via_ssh(self, device: dict[str, Any]) -> dict[str, Any]:
        """
        Collect full configuration from IOSXE device via SSH.
        Executes 'show running-config | format restconf-json' command.
        """
        return self._execute_ssh_command(device, self.SSH_COMMAND, self.SSH_TIMEOUT)

    def _process_ssh_output(self, config_data: dict[str, Any]) -> dict[str, Any]:
        """
        Process IOSXE SSH output by removing the 'data' wrapper if present.
        """
        # Extract only the Cisco-IOS-XE-native:native data, removing the 'data' wrapper
        if isinstance(config_data, dict) and "data" in config_data:
            return config_data["data"]  # type: ignore[no-any-return]
        else:
            return config_data

    def collect_from_device(self, device: dict[str, Any]) -> dict[str, Any]:
        """
        Collect full configuration from IOSXE device via RESTCONF or SSH.
        Uses appropriate method based on the protocol specified in device config.
        """
        protocol = device.get("protocol", self.DEFAULT_PROTOCOL)

        if protocol == "ssh":
            return self.collect_via_ssh(device)
        elif protocol == "restconf":
            return self.collect_via_restconf(device)
        else:
            self.logger.warning(f"Protocol {protocol} not supported, using restconf")
            return self.collect_via_restconf(device)

    def collect_via_restconf(self, device: dict[str, Any]) -> dict[str, Any]:
        """
        Collect full configuration from IOSXE device via RESTCONF.
        Reads the whole configuration datastore, so models outside
        Cisco-IOS-XE-native:native (for example the Catalyst 9800 wireless models)
        are collected too. Falls back to Cisco-IOS-XE-native:native alone if the
        device refuses the whole datastore.
        """
        username, password = self.get_device_credentials(device)
        target = device.get("target")

        if not target:
            return {"error": "No target specified for device"}

        # Construct full URL for configuration endpoint
        # If target doesn't start with http/https, assume it needs https://
        if not target.startswith(("http://", "https://")):
            base_url = f"https://{target}"
        else:
            base_url = target

        try:
            with httpx.Client(
                verify=self.ssl_verify,
                auth=(username, password),
                timeout=self.RESTCONF_DATA_TIMEOUT,
                headers={"Accept": "application/yang-data+json"},
            ) as client:
                self.logger.debug(f"Collecting configuration from {device.get('name')}")
                try:
                    response = client.get(f"{base_url}{self.CONFIG_ENDPOINT}")
                    refused = f"HTTP {response.status_code}"
                except httpx.TimeoutException:
                    response = None
                    refused = f"no answer within {self.RESTCONF_DATA_TIMEOUT} seconds"

                if response is not None and response.status_code == 200:
                    config_data = response.json()
                    # Remove the RESTCONF data wrapper, as the SSH path does
                    if (
                        isinstance(config_data, dict)
                        and self.RESTCONF_DATA_KEY in config_data
                    ):
                        config_data = config_data[self.RESTCONF_DATA_KEY]
                    self.logger.info(
                        f"Successfully collected configuration from {device.get('name')}"
                    )
                    return config_data  # type: ignore[no-any-return]

                if (
                    response is not None
                    and response.status_code not in self.FALLBACK_STATUS_CODES
                ):
                    self.logger.error(
                        f"Failed to collect configuration from {device.get('name')}: "
                        f"HTTP {response.status_code}"
                    )
                    return {
                        "error": f"Failed to collect configuration - HTTP {response.status_code}"
                    }

                self.logger.warning(
                    f"{device.get('name')} did not return the whole configuration "
                    f"datastore ({refused}); collecting "
                    f"Cisco-IOS-XE-native:native only, so models outside it (such as "
                    f"Catalyst 9800 wireless configuration) are not collected"
                )
                response = client.get(f"{base_url}{self.NATIVE_ENDPOINT}")

                if response.status_code == 200:
                    config_data = response.json()
                    self.logger.info(
                        f"Successfully collected configuration from {device.get('name')}"
                    )
                    return config_data  # type: ignore[no-any-return]
                else:
                    self.logger.error(
                        f"Failed to collect configuration from {device.get('name')}: "
                        f"HTTP {response.status_code}"
                    )
                    return {
                        "error": f"Failed to collect configuration - HTTP {response.status_code}"
                    }

        except Exception as e:
            self.logger.error(f"Error collecting from {device.get('name')}: {e}")
            return {"error": f"Collection failed - {str(e)}"}
