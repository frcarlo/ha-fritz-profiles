"""Offline tests for timeout handling, network list caching and failure tolerance."""
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


COMPONENT = Path(__file__).resolve().parents[1] / "custom_components/fritz_profiles"
PACKAGE = "fritz_stability_test"

NETWORK = json.dumps({"data": {"active": [
    {"UID": "landevice1", "name": "iPhone", "mac": "AA:BB:CC:DD:EE:01"}], "passive": []}})
PROFILES_HTML = (
    '<tr><td class="name" title="iPhone"></td>'
    '<select name="profile:landevice1"><option value="filtprof1" selected>Standard</option>'
    '</select></tr>'
)


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, COMPONENT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class FailingResponse:
    def __init__(self, error):
        self.error = error

    async def __aenter__(self):
        raise self.error

    async def __aexit__(self, *args):
        return False


class FailingSession:
    def __init__(self, error):
        self.error = error
        self.calls = 0

    def post(self, *args, **kwargs):
        self.calls += 1
        return FailingResponse(self.error)


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        package = ModuleType(PACKAGE)
        package.__path__ = [str(COMPONENT)]
        cls.modules = patch.dict(sys.modules, {PACKAGE: package})
        cls.modules.start()
        cls.addClassCleanup(cls.modules.stop)
        cls.api = load_module(f"{PACKAGE}.api", "api.py")

    def setUp(self):
        delay = patch.object(self.api, "FETCH_RETRY_DELAY", 0)
        delay.start()
        self.addCleanup(delay.stop)

    def make_api(self, session=None):
        api = self.api.FritzProfilesApi("fritz.box", "user", "secret", session)
        api._sid = "1234567890abcdef"
        return api

    def test_timeout_is_retried_then_reported_as_connection_error(self):
        session = FailingSession(asyncio.TimeoutError())
        api = self.make_api(session)
        with self.assertRaises(self.api.CannotConnectError) as ctx:
            asyncio.run(api._fetch_page("kidLis"))
        self.assertEqual(session.calls, self.api.FETCH_ATTEMPTS)
        self.assertEqual(str(ctx.exception), "TimeoutError")

    def test_single_timeout_recovers_on_retry(self):
        api = self.make_api()
        results = [self.api.CannotConnectError("TimeoutError"), "<html>ok</html>"]

        async def post_page(page, parameters):
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        api._post_page = post_page
        self.assertEqual(asyncio.run(api._fetch_page("kidLis")), "<html>ok</html>")

    def poll(self, api, network_responses):
        """Run one profile poll; netDev answers come from network_responses."""
        calls = []

        async def fetch_page(page, parameters=None):
            calls.append(page)
            if page == "netDev":
                response = network_responses.pop(0)
                if isinstance(response, Exception):
                    raise response
                return response
            return PROFILES_HTML

        api._fetch_page = fetch_page
        data = asyncio.run(api.async_get_profiles())
        return data, calls

    def test_network_list_is_cached_between_polls(self):
        api = self.make_api()
        data, calls = self.poll(api, [NETWORK])
        self.assertEqual(data["devices"][0]["mac"], "aa:bb:cc:dd:ee:01")
        self.assertIn("netDev", calls)
        data, calls = self.poll(api, [])
        self.assertNotIn("netDev", calls)
        self.assertEqual(data["devices"][0]["mac"], "aa:bb:cc:dd:ee:01")

    def test_stale_network_list_is_refreshed(self):
        api = self.make_api()
        self.poll(api, [NETWORK])
        api._network_fetched_at -= self.api.NETWORK_REFRESH_INTERVAL + 1
        _, calls = self.poll(api, [NETWORK])
        self.assertIn("netDev", calls)

    def test_failed_refresh_keeps_cached_mac(self):
        api = self.make_api()
        self.poll(api, [NETWORK])
        api._network_fetched_at -= self.api.NETWORK_REFRESH_INTERVAL + 1
        data, _ = self.poll(api, [self.api.CannotConnectError("TimeoutError")])
        self.assertEqual(data["devices"][0]["mac"], "aa:bb:cc:dd:ee:01")

    def test_first_network_failure_fails_poll(self):
        api = self.make_api()
        with self.assertRaises(self.api.CannotConnectError):
            self.poll(api, [self.api.CannotConnectError("TimeoutError")])

    def test_new_unresolved_uid_triggers_one_refresh(self):
        api = self.make_api()
        self.poll(api, [NETWORK])
        # Two rows with the same name cannot be joined by name, so user7 stays unresolved.
        html = PROFILES_HTML + PROFILES_HTML.replace("landevice1", "user7")

        async def run(responses):
            calls = []

            async def fetch_page(page, parameters=None):
                calls.append(page)
                return responses.pop(0) if page == "netDev" else html

            api._fetch_page = fetch_page
            await api.async_get_profiles()
            return calls

        self.assertIn("netDev", asyncio.run(run([NETWORK])))
        self.assertNotIn("netDev", asyncio.run(run([])))


class UpdateFailed(Exception):
    pass


class DataUpdateCoordinator:
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, hass, logger, name, update_interval):
        self.data = None


class CoordinatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        package = ModuleType(PACKAGE + "_coord")
        package.__path__ = [str(COMPONENT)]
        name = PACKAGE + "_coord"
        stubs = {
            name: package,
            "homeassistant": ModuleType("homeassistant"),
            "homeassistant.config_entries": SimpleNamespace(ConfigEntry=object),
            "homeassistant.const": SimpleNamespace(
                CONF_HOST="host", CONF_PASSWORD="password", CONF_USERNAME="username",
                Platform=SimpleNamespace(SELECT="select", SWITCH="switch", SENSOR="sensor",
                                         BUTTON="button", BINARY_SENSOR="binary_sensor")),
            "homeassistant.core": SimpleNamespace(HomeAssistant=object),
            "homeassistant.helpers": ModuleType("homeassistant.helpers"),
            "homeassistant.helpers.aiohttp_client": SimpleNamespace(
                async_get_clientsession=lambda hass, verify_ssl: None),
            "homeassistant.helpers.update_coordinator": SimpleNamespace(
                DataUpdateCoordinator=DataUpdateCoordinator, UpdateFailed=UpdateFailed),
        }
        cls.modules = patch.dict(sys.modules, stubs)
        cls.modules.start()
        cls.addClassCleanup(cls.modules.stop)
        cls.api = load_module(f"{name}.api", "api.py")
        cls.const = load_module(f"{name}.const", "const.py")
        cls.coordinator = load_module(f"{name}.coordinator", "coordinator.py")

    def make_coordinator(self, results):
        entry = SimpleNamespace(data={"host": "h", "username": "u", "password": "p"}, options={})
        coordinator = self.coordinator.FritzProfilesCoordinator(None, entry)

        async def get_profiles():
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        coordinator.api = SimpleNamespace(async_get_profiles=get_profiles)
        return coordinator

    def update(self, coordinator):
        coordinator.data = asyncio.run(coordinator._async_update_data())
        return coordinator.data

    def test_short_outage_keeps_last_data(self):
        good = {"devices": [1]}
        limit = self.const.MAX_TOLERATED_FAILURES
        failure = self.api.CannotConnectError("TimeoutError")
        coordinator = self.make_coordinator([good] + [failure] * limit + [failure])
        self.update(coordinator)
        for _ in range(limit):
            self.assertIs(self.update(coordinator), good)
        with self.assertRaises(UpdateFailed):
            self.update(coordinator)

    def test_success_resets_failure_count(self):
        good = {"devices": [1]}
        limit = self.const.MAX_TOLERATED_FAILURES
        failure = TimeoutError()
        coordinator = self.make_coordinator([good] + [failure] * limit + [good] + [failure] * limit)
        for _ in range(2 * limit + 2):
            self.assertIs(self.update(coordinator), good)

    def test_first_refresh_failure_is_not_hidden(self):
        coordinator = self.make_coordinator([self.api.CannotConnectError("down")])
        with self.assertRaises(UpdateFailed):
            self.update(coordinator)


if __name__ == "__main__":
    unittest.main()
