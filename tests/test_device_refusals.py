"""What the owner reads in Home Assistant when the device refuses a command.

htMarquee 1.7.1 refuses several commands it used to accept silently, each
with a sentence that says why: LED commands while the LED calibration wizard
is running (409), Spotlight of a movie the device does not have while no TMDB
key is set (503), and it reports an update check that could not reach the
update server (``check_failed``) instead of looking "up to date".

These run the REAL api client, and the real update entity, against a real HTTP
server on localhost that answers exactly as the device does.

    python -m pytest tests/ -q
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("homeassistant", reason="needs `pip install homeassistant`")

from aiohttp import web  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402

from custom_components.htmarquee.api import HtMarqueeApi, HtMarqueeApiError  # noqa: E402
from custom_components.htmarquee.button import (  # noqa: E402
    HtMarqueePlayTrailerButton,
    HtMarqueeTvOffButton,
    HtMarqueeTvOnButton,
)
from custom_components.htmarquee.coordinator import HtMarqueeCoordinator  # noqa: E402
from custom_components.htmarquee.light import HtMarqueeLedLight  # noqa: E402
from custom_components.htmarquee.update import HtMarqueeUpdate  # noqa: E402

CALIBRATING = "LED calibration is in progress. Finish or cancel it, then try again."
NO_TMDB_KEY = ("This movie is not in the library yet, and no TMDB API key is set. "
               "Add a TMDB API key in Settings, then try again.")
NO_TRAILER = "No trailer available for the current movie or not in Showcase mode"
NO_CEC = "CEC controller not available"
CHECK_ERROR = "Cannot reach manifest URL: Name or service not known"


class RefusingDevice:
    """A device in the three states above. The answers are copied from htMarquee 1.7.1."""

    def __init__(self, *, check_failed: bool = True) -> None:
        self.port = 0
        self.installs = 0
        self._check_failed = check_failed
        self._runner: web.AppRunner | None = None

    async def _led_power(self, request: web.Request) -> web.Response:
        return web.json_response({"detail": CALIBRATING}, status=409)

    async def _play_trailer(self, request: web.Request) -> web.Response:
        return web.json_response({"detail": NO_TRAILER}, status=400)

    async def _cec_power(self, request: web.Request) -> web.Response:
        return web.json_response({"detail": NO_CEC}, status=503)

    async def _manual(self, request: web.Request) -> web.Response:
        return web.json_response({"detail": NO_TMDB_KEY}, status=503)

    async def _plain_500(self, request: web.Request) -> web.Response:
        # What an unhandled error on the device looks like: text, not JSON.
        return web.Response(text="Internal Server Error", status=500)

    async def _check(self, request: web.Request) -> web.Response:
        return web.json_response({
            "update_available": None,
            "check_failed": self._check_failed,
            "check_error": CHECK_ERROR if self._check_failed else None,
        })

    async def _install(self, request: web.Request) -> web.Response:
        self.installs += 1
        # With nothing found by the check, the device has nothing to install.
        return web.json_response({"status": "no_update", "message": "No update available"})

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/api/led/power", self._led_power)
        app.router.add_post("/api/control/play-trailer", self._play_trailer)
        app.router.add_post("/api/cec/power", self._cec_power)
        app.router.add_post("/api/control/manual", self._manual)
        app.router.add_post("/api/control/skip", self._plain_500)
        app.router.add_post("/api/system/update/check", self._check)
        app.router.add_post("/api/system/update/install", self._install)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()


async def _with_device(body, **device_state):
    device = RefusingDevice(**device_state)
    await device.start()
    client = HtMarqueeApi("127.0.0.1", device.port, use_ssl=False)
    try:
        return await body(device, client)
    finally:
        await client.close()
        await device.stop()


def test_a_refusal_is_reported_in_the_devices_own_words():
    """Before: 'API error 409: {"detail":"LED calibration is in progress. ..."}' - raw JSON
    in a Home Assistant notification. The device's sentence is the message."""
    async def body(device, client):
        with pytest.raises(HtMarqueeApiError) as caught:
            await client.async_led_power(True)
        return str(caught.value)

    message = asyncio.run(_with_device(body))

    assert message == f"{CALIBRATING} (status 409)"


def test_spotlight_without_a_tmdb_key_says_what_to_do():
    async def body(device, client):
        with pytest.raises(HtMarqueeApiError) as caught:
            await client.async_manual(137106)
        return str(caught.value)

    assert asyncio.run(_with_device(body)) == f"{NO_TMDB_KEY} (status 503)"


def test_an_error_that_is_not_json_is_still_reported_with_its_text():
    async def body(device, client):
        with pytest.raises(HtMarqueeApiError) as caught:
            await client.async_skip()
        return str(caught.value)

    assert asyncio.run(_with_device(body)) == "API error 500: Internal Server Error"


def _entity(entity_class, client: HtMarqueeApi):
    """A real entity on a real coordinator that talks to the stand-in device."""
    coordinator = object.__new__(HtMarqueeCoordinator)  # __init__ only wires polling, which needs a hass
    coordinator.api = client
    coordinator.version = {"version": "1.7.0", "state": "idle", "update_available": {"version": "1.7.1"}}
    coordinator.device_sw_version = "1.7.0"
    coordinator.data = {}
    coordinator.hardware = {}
    coordinator.last_update_success = True

    async def _no_refresh() -> None:
        return None

    coordinator.async_refresh_hardware = _no_refresh  # type: ignore[method-assign]

    class Entry:
        entry_id = "test_entry"

    return entity_class(coordinator, Entry())


def _update_entity(client: HtMarqueeApi) -> HtMarqueeUpdate:
    return _entity(HtMarqueeUpdate, client)


def test_install_stops_when_the_device_could_not_check_for_updates():
    """Home Assistant offered 1.7.1 from an earlier poll; at install time the device cannot
    reach the update server. Before, the integration went on to call install, which
    answered "no update", and Home Assistant reported the install as done."""
    async def body(device, client):
        with pytest.raises(HomeAssistantError) as caught:
            await _update_entity(client).async_install(version=None, backup=False)
        return str(caught.value), device.installs

    message, installs = asyncio.run(_with_device(body))

    assert CHECK_ERROR in message
    assert "could not check for updates" in message
    assert installs == 0


def test_install_that_finds_nothing_to_install_is_not_reported_as_done():
    """The check works, but the update Home Assistant offered is gone (already installed
    from the web UI, or withdrawn): the device answers "no_update". That is not a success."""
    async def body(device, client):
        with pytest.raises(HomeAssistantError) as caught:
            await _update_entity(client).async_install(version=None, backup=False)
        return str(caught.value), device.installs

    message, installs = asyncio.run(_with_device(body, check_failed=False))

    assert "No update available" in message
    assert installs == 1


@pytest.mark.parametrize(
    ("entity_class", "method", "reason"),
    [
        (HtMarqueeLedLight, "async_turn_on", CALIBRATING),
        (HtMarqueeLedLight, "async_turn_off", CALIBRATING),
        (HtMarqueePlayTrailerButton, "async_press", NO_TRAILER),
        (HtMarqueeTvOnButton, "async_press", NO_CEC),
        (HtMarqueeTvOffButton, "async_press", NO_CEC),
    ],
)
def test_every_control_shows_the_devices_reason(entity_class, method, reason):
    """Switching the LED strip OFF, Play Trailer and the TV buttons only expected the
    "needs Premiere" refusal. Any other one left them as an HtMarqueeApiError, which Home
    Assistant does not know: a traceback in the log and "Unknown error" for the owner,
    while switching the strip ON during the same calibration explained itself."""
    async def body(device, client):
        with pytest.raises(HomeAssistantError) as caught:
            await getattr(_entity(entity_class, client), method)()
        return str(caught.value)

    assert reason in asyncio.run(_with_device(body))


# ── A device that has not been updated yet ────────────────────────────────


class OlderDevice:
    """htMarquee 1.6.x, before any of the above: the answers are what that version sends.

    The integration and the device are updated separately (HACS on one side, the
    device's own updater on the other), in either order. So this version of the
    integration must work unchanged with a device that knows none of the new fields.
    """

    def __init__(self) -> None:
        self.port = 0
        self.installs = 0
        self._runner: web.AppRunner | None = None

    async def _check(self, request: web.Request) -> web.Response:
        # No check_failed, no check_error: 1.6.x does not have them.
        return web.json_response({"update_available": {"version": "1.7.1"}})

    async def _install(self, request: web.Request) -> web.Response:
        self.installs += 1
        return web.json_response({"status": "installing", "message": "Update started"})

    async def _led_power(self, request: web.Request) -> web.Response:
        # 1.6.x accepts LED commands at any time and answers ok.
        return web.json_response({"status": "ok", "power": True})

    async def _status(self, request: web.Request) -> web.Response:
        # The hardware block with its hard-coded zeros.
        return web.json_response({"state": "IDLE", "hardware": {
            "cpu_temp": 0.0, "cpu_usage": 0.0, "memory_usage": 0.0, "disk_free": 21.4}})

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/api/system/update/check", self._check)
        app.router.add_post("/api/system/update/install", self._install)
        app.router.add_post("/api/led/power", self._led_power)
        app.router.add_get("/api/status", self._status)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()


def test_this_integration_still_works_with_a_device_that_was_not_updated():
    async def body():
        device = OlderDevice()
        await device.start()
        client = HtMarqueeApi("127.0.0.1", device.port, use_ssl=False)
        try:
            # Install: the check answer has no check_failed field, and the install goes ahead.
            await _update_entity(client).async_install(version=None, backup=False)
            led = await client.async_led_power(True)
            status = await client.async_get_status()
            return device.installs, led, status
        finally:
            await client.close()
            await device.stop()

    installs, led, status = asyncio.run(body())

    assert installs == 1
    assert led == {"status": "ok", "power": True}
    assert status["hardware"]["disk_free"] == 21.4
