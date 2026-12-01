"""FritzBox LUA API client for profile management."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

SID_INVALID = "0000000000000000"

# A page fetch is tried this often before the poll counts as failed.
FETCH_ATTEMPTS = 2
FETCH_RETRY_DELAY = 2.0
# MAC addresses rarely change; the network device list is the slowest page.
NETWORK_REFRESH_INTERVAL = 600.0


def normalize_mac(value: str | None) -> str | None:
    """Normalize valid hardware addresses, excluding placeholder addresses."""
    if not value:
        return None
    compact = re.sub(r"[:.\-]", "", value.strip()).lower()
    if not re.fullmatch(r"[0-9a-f]{12}", compact):
        return None
    if compact in {"000000000000", "ffffffffffff"}:
        return None
    return ":".join(compact[index:index + 2] for index in range(0, 12, 2))


class AuthenticationError(Exception):
    pass


class CannotConnectError(Exception):
    pass


class FritzProfilesApi:
    """Client for the FritzBox internal LUA API."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        session: aiohttp.ClientSession,
    ) -> None:
        self._host = host
        self._username = username
        self._password = password
        self._session = session
        self._sid: str | None = None
        self._base_url = f"http://{host}"
        self._network_devices: list[dict[str, Any]] | None = None
        self._network_fetched_at = 0.0
        self._network_unresolved_uids: set[str] = set()

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    async def async_login(self) -> None:
        """Authenticate with the FritzBox and obtain a SID."""
        try:
            async with self._session.get(
                f"{self._base_url}/login_sid.lua?version=2",
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                resp.raise_for_status()
                text = await resp.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotConnectError(_describe(err)) from err

        challenge = self._parse_xml_value(text, "Challenge")
        if not challenge:
            raise CannotConnectError("No challenge in login response")

        # FritzOS ≥ 7.24: PBKDF2 challenge starts with "2$"
        if challenge.startswith("2$"):
            response = self._pbkdf2_response(challenge, self._password)
        else:
            response = self._md5_response(challenge, self._password)

        try:
            async with self._session.post(
                f"{self._base_url}/login_sid.lua?version=2",
                data={"username": self._username, "response": response},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                resp.raise_for_status()
                text = await resp.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotConnectError(_describe(err)) from err

        sid = self._parse_xml_value(text, "SID")
        if not sid or sid == SID_INVALID:
            raise AuthenticationError("Invalid credentials")

        self._sid = sid
        _LOGGER.debug("FritzBox login successful, SID acquired")

    async def async_logout(self) -> None:
        """Invalidate the current SID."""
        if not self._sid:
            return
        try:
            await self._session.post(
                f"{self._base_url}/login_sid.lua",
                data={"logout": "1", "sid": self._sid},
                timeout=aiohttp.ClientTimeout(total=5),
            )
        except (aiohttp.ClientError, TimeoutError):
            pass
        self._sid = None

    # ------------------------------------------------------------------
    # Profile management
    # ------------------------------------------------------------------

    async def async_get_profiles(self) -> dict[str, Any]:
        """Return all profiles, device assignments, and ticket codes.

        Returns:
            {
              "profiles": {profile_id: profile_name, ...},
              "devices": [{"uid": str, "name": str, "mac": str,
                           "landevice_uid": str, "current_profile": profile_id}, ...],
              "tickets": [{"code": str, "used": bool}, ...]
            }
        """
        await self._ensure_logged_in()

        profiles: dict[str, str] = {}
        devices: list[dict[str, Any]] = []
        tickets: list[dict] = []

        shared_budgets: dict[str, bool] = {}

        for attempt in range(2):
            # Tickets and shared-budget flags come from kidPro page
            pro_resp = await self._fetch_page("kidPro")
            tickets = self._parse_tickets(pro_resp)
            shared_budgets = self._parse_profile_shared_budgets(pro_resp)

            # Profiles and device assignments come from kidLis page
            # (only profiles assignable to devices appear in the dropdowns)
            lis_resp = await self._fetch_page("kidLis")
            profiles = self._parse_profiles_from_options(lis_resp)
            devices = self._parse_devices(lis_resp, profiles)

            if profiles:
                break

            if attempt == 0:
                # Empty profiles usually means the FritzBox returned a login page
                # with a stale SID (200 OK instead of 403). Force re-login and retry.
                _LOGGER.warning(
                    "Got empty profiles on first attempt — forcing re-login (stale SID?)"
                )
                self._sid = None
                await self.async_login()

        await self._async_update_network_devices(devices)
        self._add_network_identity(devices, self._network_devices or [])

        _LOGGER.debug(
            "Loaded %d profiles, %d devices, %d tickets from FritzBox",
            len(profiles),
            len(devices),
            len(tickets),
        )
        return {
            "profiles": profiles,
            "devices": devices,
            "tickets": tickets,
            "profile_shared_budgets": shared_budgets,
        }

    async def async_reset_tickets(self) -> None:
        """Generate a new set of ticket codes (invalidates all existing ones)."""
        await self._ensure_logged_in()
        assert self._sid
        try:
            async with self._session.post(
                f"{self._base_url}/internet/kids_profilelist.lua",
                data={"sid": self._sid, "refresh": ""},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                resp.raise_for_status()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotConnectError(_describe(err)) from err
        _LOGGER.debug("Ticket list reset")
        self._sid = None

    async def async_set_profile(self, device_uid: str, profile_id: str) -> None:
        """Assign a profile to a device via the kidLis form."""
        await self._ensure_logged_in()
        assert self._sid
        payload = {
            "sid": self._sid,
            "apply": "",
            "editProfiles": "true",
            f"profile:{device_uid}": profile_id,
        }
        try:
            async with self._session.post(
                f"{self._base_url}/internet/kids_userlist.lua",
                data=payload,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                resp.raise_for_status()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotConnectError(_describe(err)) from err
        # The FritzBox silently invalidates the SID after processing a profile
        # change. Force re-login on the next coordinator poll to avoid stale-SID
        # failures (UpdateFailed / unavailable entities).
        self._sid = None

    # ------------------------------------------------------------------
    # HTML parsers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_time_remaining(row: str) -> int | None:
        """Parse remaining online-time in minutes from a device row.

        Two formats exist in the time cell:
        1. Normal budget:  <span title="HH:MM von HH:MM Stunden"> (progress bar)
        2. Ticket extension: plain text "verlängert, noch X Min" or "noch H:MM"
        Returns remaining minutes, or None if the device has unlimited time.
        """
        # Format 1: progress bar span with used/total
        m = re.search(r'class="bar time"[^>]*>.*?<span title="(\d+):(\d+) von (\d+):(\d+)', row, re.DOTALL)
        if m:
            used_h, used_m, total_h, total_m = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
            remaining = (total_h * 60 + total_m) - (used_h * 60 + used_m)
            return max(0, remaining)
        # Format 2a: "noch H:MM" (hours:minutes)
        m = re.search(r'class="bar time"[^>]*>.*?noch (\d+):(\d+)', row, re.DOTALL)
        if m:
            return max(0, int(m.group(1)) * 60 + int(m.group(2)))
        # Format 2b: "noch X Min" (minutes only)
        m = re.search(r'class="bar time"[^>]*>.*?noch (\d+) Min', row, re.DOTALL)
        if m:
            return max(0, int(m.group(1)))
        return None

    @staticmethod
    def _parse_profile_shared_budgets(html: str) -> dict[str, bool]:
        """Parse which profiles use a shared (pooled) time budget from kidPro.

        Returns {profile_id: True} for shared-budget profiles (Geteiltes Budget: ja),
        {profile_id: False} for individual-budget profiles (nein).
        Profiles with no budget (—) are omitted.
        """
        budgets: dict[str, bool] = {}
        for row in html.split("<tr"):
            pid_m = re.search(r'name="edit"\s+value="(filtprof\d+)"', row)
            if not pid_m:
                continue
            budget_m = re.search(r'datalabel="Geteiltes Budget">([^<]+)<', row)
            if not budget_m:
                continue
            value = budget_m.group(1).strip()
            if value == "ja":
                budgets[pid_m.group(1)] = True
            elif value == "nein":
                budgets[pid_m.group(1)] = False
        return budgets

    @staticmethod
    def _parse_profiles_from_options(html: str) -> dict[str, str]:
        """Extract assignable {profile_id: profile_name} from any device dropdown in kidLis.

        Only profiles that appear as <option> elements are actually assignable to devices.
        Scans all device <select> elements and merges the results so that a device in a
        non-standard profile (which may appear in a different table section) still
        contributes its profile options.
        """
        profiles: dict[str, str] = {}
        for select in re.finditer(
            r'<select[^>]*name="profile:\w+"[^>]*>(.*?)</select>',
            html,
            re.DOTALL,
        ):
            for opt in re.finditer(
                r'<option([^>]*)>([^<]+)</option>', select.group(1)
            ):
                val_m = re.search(r'value="(filtprof\d+)"', opt.group(1))
                if val_m:
                    profiles[val_m.group(1)] = opt.group(2).strip()
        return profiles

    @staticmethod
    def _parse_tickets(html: str) -> list[dict]:
        """Extract ticket codes from kidPro HTML.

        Ticket objects are embedded as JSON: {"id":"912692","assigned":"0","_node":"ticketN"}
        """
        return [
            {"code": m.group(1), "used": m.group(2) == "1"}
            for m in re.finditer(
                r'\{"id":"(\d{6})","assigned":"([01])","_node":"ticket\d+"',
                html,
            )
        ]

    @classmethod
    def _parse_devices(cls, html: str, profiles: dict[str, str]) -> list[dict[str, Any]]:
        """Extract device list with current profile from kidLis HTML.

        Each device row has a <select name="profile:landeviceXXX" disabled>
        where the <option selected> shows the current profile.  The UID can
        also come from data-uid="landeviceXXX" on the block-toggle link.
        """
        devices: list[dict[str, Any]] = []
        for row in html.split("<tr"):
            name_m = re.search(r'class="name"[^>]*title="([^"]+)"', row)
            if not name_m:
                continue

            # UID: prefer select name, fall back to data-uid on the block link
            # FritzBox uses both landeviceXXX and userXXX as device UIDs
            uid_m = re.search(r'name="profile:(\w+)"', row) or \
                    re.search(r'data-uid="(\w+)"', row)
            if not uid_m:
                continue

            selected_profile: str | None = None
            for opt in re.finditer(r'<option([^>]+)>', row):
                attrs = opt.group(1)
                if re.search(r'\bselected\b', attrs):
                    val_m = re.search(r'value="(filtprof\d+)"', attrs)
                    if val_m:
                        selected_profile = val_m.group(1)
                        break

            if selected_profile:
                device: dict = {
                    "uid": uid_m.group(1),
                    "name": name_m.group(1),
                    "current_profile": selected_profile,
                    "time_remaining": cls._parse_time_remaining(row),
                    "internet_blocked": bool(re.search(r'class="kisi_blocked"', row)),
                }
                devices.append(device)
            else:
                _LOGGER.warning(
                    "No selected profile found for device '%s' (%s) — skipping",
                    name_m.group(1),
                    uid_m.group(1),
                )

        return devices

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _ensure_logged_in(self) -> None:
        if not self._sid:
            await self.async_login()

    async def _fetch_page(self, page: str, parameters: dict[str, str] | None = None) -> str:
        """Fetch a data.lua page, retrying once after a timeout or connection error."""
        for attempt in range(1, FETCH_ATTEMPTS + 1):
            try:
                return await self._post_page(page, parameters)
            except CannotConnectError as err:
                if attempt == FETCH_ATTEMPTS:
                    raise
                _LOGGER.debug(
                    "Fetching page %s failed (%s), retrying in %.0f s",
                    page,
                    err,
                    FETCH_RETRY_DELAY,
                )
                await asyncio.sleep(FETCH_RETRY_DELAY)
        raise AssertionError("unreachable")

    async def _post_page(self, page: str, parameters: dict[str, str] | None) -> str:
        """POST to data.lua once, re-logging in on 403, and return raw HTML."""
        await self._ensure_logged_in()
        try:
            async with self._session.post(
                f"{self._base_url}/data.lua",
                data={"sid": self._sid, "page": page, **(parameters or {})},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status != 403:
                    resp.raise_for_status()
                    return await resp.text()
            _LOGGER.debug("Got 403 on page %s, re-logging in", page)
            self._sid = None
            await self.async_login()
            async with self._session.post(
                f"{self._base_url}/data.lua",
                data={"sid": self._sid, "page": page, **(parameters or {})},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as retry:
                retry.raise_for_status()
                return await retry.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CannotConnectError(_describe(err)) from err

    async def _async_update_network_devices(self, devices: list[dict[str, Any]]) -> None:
        """Refresh the cached network device list when it is stale or incomplete.

        A failed refresh keeps the previous list, so a slow netDev page cannot
        fail the whole poll once MAC addresses are known.
        """
        unresolved = {
            device["uid"]
            for device in devices
            if self._find_network_device(device, devices, self._network_devices or []) is None
        }
        age = time.monotonic() - self._network_fetched_at
        if (
            self._network_devices is not None
            and age < NETWORK_REFRESH_INTERVAL
            and unresolved <= self._network_unresolved_uids
        ):
            return
        try:
            response = await self._fetch_page("netDev", {"xhr": "1", "xhrId": "all"})
            network_devices = self._parse_network_devices(response)
        except CannotConnectError as err:
            if self._network_devices is None:
                raise
            _LOGGER.warning("Network device list unavailable, using cached list: %s", err)
            return
        self._network_devices = network_devices
        self._network_fetched_at = time.monotonic()
        self._network_unresolved_uids = {
            device["uid"]
            for device in devices
            if self._find_network_device(device, devices, network_devices) is None
        }

    @staticmethod
    def _parse_xml_value(text: str, tag: str) -> str | None:
        match = re.search(rf"<{tag}>(.*?)</{tag}>", text)
        return match.group(1) if match else None

    @staticmethod
    def _pbkdf2_response(challenge: str, password: str) -> str:
        """Compute the PBKDF2-SHA256 challenge response (FritzOS ≥ 7.24)."""
        # challenge format: "2$<iter1>$<salt1>$<iter2>$<salt2>"
        parts = challenge.split("$")
        iter1, salt1, iter2, salt2 = int(parts[1]), parts[2], int(parts[3]), parts[4]

        hash1 = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt1), iter1
        )
        hash2 = hashlib.pbkdf2_hmac("sha256", hash1, bytes.fromhex(salt2), iter2)
        return f"{salt2}${hash2.hex()}"

    @staticmethod
    def _md5_response(challenge: str, password: str) -> str:
        """Compute the MD5 challenge response (FritzOS < 7.24)."""
        response_str = f"{challenge}-{password}"
        # FritzBox requires UTF-16LE encoding for MD5
        return f"{challenge}-{hashlib.md5(response_str.encode('utf-16-le')).hexdigest()}"

    @staticmethod
    def _parse_network_devices(response: str) -> list[dict[str, Any]]:
        """Parse the netDev JSON response into a list of network devices."""
        try:
            data = json.loads(response).get("data", {})
        except (ValueError, AttributeError) as err:
            raise CannotConnectError("Invalid network device response") from err
        if not isinstance(data, dict):
            raise CannotConnectError("Network device list is unavailable")
        active = data.get("active", [])
        passive = data.get("passive", [])
        if not isinstance(active, list) or not isinstance(passive, list):
            raise CannotConnectError("Invalid network device lists")
        network_devices = active + passive
        if any(not isinstance(device, dict) for device in network_devices):
            raise CannotConnectError("Invalid network device record")
        return network_devices

    @staticmethod
    def _find_network_device(
        device: dict[str, Any],
        devices: list[dict[str, Any]],
        network_devices: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Match a profile row by UID, or by a name unique on both sides."""
        for network_device in network_devices:
            if network_device.get("UID") and network_device["UID"] == device["uid"]:
                return network_device
        if sum(1 for other in devices if other["name"] == device["name"]) != 1:
            return None
        matches = [nd for nd in network_devices if nd.get("name", "") == device["name"]]
        return matches[0] if len(matches) == 1 else None

    @classmethod
    def _add_network_identity(
        cls, devices: list[dict[str, Any]], network_devices: list[dict[str, Any]]
    ) -> None:
        """Join profile rows to network devices by UID or an unambiguous name."""
        for device in devices:
            network_device = cls._find_network_device(device, devices, network_devices)
            if network_device is None:
                continue
            if network_device.get("UID"):
                device["landevice_uid"] = network_device["UID"]
            mac = normalize_mac(network_device.get("mac", ""))
            if mac:
                device["mac"] = mac


def _describe(err: BaseException) -> str:
    """Return a readable error text; timeouts often have an empty message."""
    return str(err) or type(err).__name__
