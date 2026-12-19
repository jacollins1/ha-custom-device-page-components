"""Inovelli mmWave interference area: Generate / Clear from the device page.

Inovelli's mmWave presence switches can scan the room and store whatever is
moving at that moment (HVAC airflow, a fan, curtains) as an interference
area, which they then ignore. This module turns the two safe commands into
the exact Home Assistant action for the open device:

- VZM32-SN (ZHA): manufacturer cluster 0xFC32 (64562), endpoint 1, server
  command 0x00 ``mmwave_control_command`` with ``control_id`` 1 (generate)
  or 3 (clear).
- VZW32-SN (Z-Wave JS): configuration parameter 111 "mmWave Control
  Command", value 1 (generate) or 3 (clear).

On a VZM32-SN the card then reads the result back: ``control_id`` 2
(Obtain_areas) is a read-only query, and the switch answers with three
client commands on the same cluster: 0x02 report_interference_area, 0x03
report_detection_area and 0x04 report_stay_area, each a count plus four
areas (x/y/z min and max). The zha-quirks quirk has no handler for these
reports, so ZHA fires no event; this module listens on the zigpy cluster
itself for the few seconds of the read. That uses ZHA's internal gateway
object, as bindings.py does; if a ZHA update changes it, the read says
"ZHA not available" and Generate / Clear keep working. The VZW32-SN
(Z-Wave) has no such report, so its card only says the command was sent.

Every other value of those commands (factory reset, reset detection area,
clear stay areas) stays blocked: the call is re-checked against
``actions.mmwave_call_allowed`` before it is sent.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import Any

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

from .actions import ActionRefused, mmwave_call_allowed
from .bindings import _app, zha_ieee

_LOGGER = logging.getLogger(__name__)

MANUFACTURER = "Inovelli"
MODEL_ZHA = "VZM32-SN"
MODEL_ZWAVE = "VZW32-SN"
MODELS = {MODEL_ZHA: "zha", MODEL_ZWAVE: "zwave_js"}

COMMANDS = {"generate": 1, "clear": 3, "read": 2}
ZWAVE_COMMANDS = frozenset({"generate", "clear"})  # Z-Wave has no area read

MMWAVE_CLUSTER = 0xFC32  # 64562, InovelliVZM32SNMMWaveCluster
MMWAVE_ENDPOINT = 1
MMWAVE_CONTROL_COMMAND = 0x00  # mmwave_control_command(control_id: enum8)
ZWAVE_PARAMETER = 111  # mmWave Control Command

# Client commands the switch sends in answer to Obtain_areas.
REPORTS = {0x02: "interference", 0x03: "detection", 0x04: "stay"}
AXES = ("x_min", "x_max", "y_min", "y_max", "z_min", "z_max")
READ_TIMEOUT = 10  # seconds the switch has to answer an area read
# Seconds the card waits after a command before it reads the areas back:
# the scan runs about 20 s (the switch answered at once with an empty list
# on 2026-12-19, so the read must come after the scan); a clear is at once.
READ_DELAY = {"generate": 30, "clear": 3}

TEXT_GENERATE = (
    "The switch scans the room for about 20 seconds; its LED bar pulses orange "
    "while it runs. Anything moving in the detection area during the scan — "
    "including a person — is stored as interference and ignored from then on, "
    "so leave the area or keep still and out of view. "
    "Undo: Clear interference area."
)
TEXT_CLEAR = (
    "Removes the stored interference area: everything moving in the detection "
    "area counts as motion again. To store a new one, use Generate interference "
    "area."
)
SENT_TEXT = "Sent — watch for the orange LED (~20 s)"
SENT_TEXT_ZWAVE = (
    "Sent — watch for the orange LED (~20 s). This switch can't report its "
    "stored area back."
)


@dataclass(frozen=True)
class MMWaveCall:
    """One Home Assistant action call."""

    domain: str
    service: str
    data: dict[str, Any]
    target: dict[str, Any] | None


def device_model(device: dr.DeviceEntry) -> str | None:
    """VZM32-SN or VZW32-SN for an Inovelli mmWave switch, else None."""
    if (device.manufacturer or "") != MANUFACTURER:
        return None
    return device.model if device.model in MODELS else None


def is_mmwave_device(device: dr.DeviceEntry) -> bool:
    """True for a device the component shows on."""
    model = device_model(device)
    if model is None:
        return False
    return any(domain == MODELS[model] for domain, _ in device.identifiers)


def build_call(device: dr.DeviceEntry, command: str) -> MMWaveCall:
    """The action for this device and command; raises ActionRefused."""
    if command not in COMMANDS:
        raise ActionRefused("Unknown mmWave command")
    value = COMMANDS[command]
    model = device_model(device)
    if model == MODEL_ZWAVE and command not in ZWAVE_COMMANDS:
        raise ActionRefused("This switch can't report its stored areas")
    if model == MODEL_ZHA:
        ieee = zha_ieee(device)
        if ieee is None:
            raise ActionRefused("This device has no Zigbee IEEE address")
        call = MMWaveCall(
            "zha",
            "issue_zigbee_cluster_command",
            {
                "ieee": ieee,
                "endpoint_id": MMWAVE_ENDPOINT,
                "cluster_id": MMWAVE_CLUSTER,
                "cluster_type": "in",
                "command": MMWAVE_CONTROL_COMMAND,
                "command_type": "server",
                "params": {"control_id": value},
            },
            None,
        )
    elif model == MODEL_ZWAVE:
        if not any(domain == "zwave_js" for domain, _ in device.identifiers):
            raise ActionRefused("This device is not a Z-Wave JS device")
        call = MMWaveCall(
            "zwave_js",
            "set_config_parameter",
            {"parameter": ZWAVE_PARAMETER, "value": value},
            {"device_id": device.id},
        )
    else:
        raise ActionRefused("Only Inovelli VZM32-SN and VZW32-SN switches support this")
    if not mmwave_call_allowed(call.domain, call.service, call.data, call.target, model, device):
        raise ActionRefused("This mmWave command is blocked by Custom Device Page Components")
    return call


async def async_send(
    hass: HomeAssistant, device_id: str, command: str, user_id: str
) -> None:
    """Send Generate / Clear to the switch as the person who pressed it."""
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise ActionRefused("Device not found")
    call = build_call(device, command)
    await _async_call(hass, call, user_id)


async def _async_call(hass: HomeAssistant, call: MMWaveCall, user_id: str) -> None:
    if not hass.services.has_service(call.domain, call.service):
        raise ActionRefused(f"{call.domain}.{call.service} is not available")
    await hass.services.async_call(
        call.domain,
        call.service,
        dict(call.data),
        blocking=True,
        target=call.target,
        context=Context(user_id=user_id),
    )


# --- Reading the stored areas back (VZM32-SN only) -------------------------


def _field(args: Any, name: str, index: int) -> Any:
    """A field of a parsed zigpy command, by name or position."""
    try:
        return getattr(args, name)
    except AttributeError:
        return args[index]


def _is_empty(bounds: dict[str, int]) -> bool:
    """An unused slot: the switch reports it as a box with no width or depth.

    Seen live on 2026-12-19 (VZM32-SN, firmware of that date): every unused
    slot reads width 0 to 0, depth 0 to 0, height -600 to 600, and the
    report's count field was 4 with no area set, so the count is not used.
    """
    return (
        bounds["x_max"] <= bounds["x_min"]
        or bounds["y_max"] <= bounds["y_min"]
        or bounds["z_max"] <= bounds["z_min"]
    )


def parse_area_report(args: Any) -> dict[str, Any]:
    """{count, areas}: the number of real areas and the areas themselves.

    count is the number of areas with a width, depth and height; the
    switch's own count field is not used (see _is_empty).
    """
    areas = []
    for i in range(1, 5):
        area = _field(args, f"area_{i}", i)
        bounds = {axis: int(_field(area, axis, n)) for n, axis in enumerate(AXES)}
        if not _is_empty(bounds):
            areas.append({"slot": i, **bounds})
    return {"count": len(areas), "areas": areas}


class _AreaListener:
    """Collects the three area reports from one Obtain_areas read."""

    def __init__(self) -> None:
        self.reports: dict[str, dict[str, Any]] = {}
        self.done = asyncio.Event()

    def cluster_command(self, tsn: int, command_id: int, args: Any) -> None:
        kind = REPORTS.get(command_id)
        if kind is None:
            return
        try:
            self.reports[kind] = parse_area_report(args)
        except Exception:  # noqa: BLE001 - a layout we don't know
            _LOGGER.debug("Unreadable mmWave %s report: %r", kind, args, exc_info=True)
            return
        if len(self.reports) == len(REPORTS):
            self.done.set()


def _mmwave_cluster(hass: HomeAssistant, ieee: str) -> Any | None:
    """The zigpy 0xFC32 cluster of this switch, or None."""
    app = _app(hass)
    if app is None:
        return None
    try:
        from zigpy.types import EUI64  # noqa: PLC0415

        device = app.get_device(ieee=EUI64.convert(ieee))
        return device.endpoints[MMWAVE_ENDPOINT].in_clusters[MMWAVE_CLUSTER]
    except Exception:  # noqa: BLE001 - unknown device or ZHA internals changed
        return None


async def async_read_areas(
    hass: HomeAssistant,
    device_id: str,
    user_id: str,
    timeout: float = READ_TIMEOUT,
) -> dict[str, Any]:
    """Ask a VZM32-SN for its stored areas and wait for the answer.

    Returns {"interference": {count, areas}, "detection": ..., "stay": ...};
    a report that did not arrive is None. Raises HomeAssistantError when the
    interference report does not arrive in time.
    """
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise ActionRefused("Device not found")
    call = build_call(device, "read")
    cluster = _mmwave_cluster(hass, call.data["ieee"])
    if cluster is None:
        raise HomeAssistantError("ZHA not available: can't read the switch's areas")
    listener = _AreaListener()
    cluster.add_listener(listener)
    try:
        await _async_call(hass, call, user_id)
        try:
            async with asyncio.timeout(timeout):
                await listener.done.wait()
        except TimeoutError:
            pass
    finally:
        cluster.remove_listener(listener)
    if "interference" not in listener.reports:
        raise HomeAssistantError(
            f"The switch did not report its areas within {timeout:g} s"
        )
    return {kind: listener.reports.get(kind) for kind in REPORTS.values()}


def _area_text(area: dict[str, Any]) -> str:
    return (
        f"width {area['x_min']} to {area['x_max']}, depth {area['y_min']} to "
        f"{area['y_max']}, height {area['z_min']} to {area['z_max']} cm"
    )


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def summary_lines(areas: dict[str, Any], after: str | None = None) -> list[str]:
    """What the card shows for a read, after Generate, Clear or on its own."""
    lines: list[str] = []
    inter = areas["interference"]
    n = inter["count"]
    if after == "generate":
        lines.append(
            "Interference area stored: " + _plural(n, "area") + "."
            if n
            else "Interference area: none stored. The switch stores one only "
            "where something moved during the scan."
        )
    elif after == "clear":
        lines.append(
            "Not cleared: the switch still reports " + _plural(n, "interference area") + "."
            if n
            else "Interference area cleared: the switch reports none stored."
        )
    else:
        lines.append(
            "Interference area: " + _plural(n, "area") + " stored."
            if n
            else "Interference area: none stored."
        )
    lines.extend(f"Area {a['slot']}: {_area_text(a)}." for a in inter["areas"])
    detection = areas.get("detection")
    if detection is not None:
        for a in detection["areas"]:
            label = "Detection area" if len(detection["areas"]) == 1 else f"Detection area {a['slot']}"
            lines.append(f"{label}: {_area_text(a)}.")
    stay = areas.get("stay")
    if stay is not None:
        lines.append(
            "Stay areas: " + (str(stay["count"]) if stay["count"] else "none") + "."
        )
    return lines


def component_payload(
    order: int, column: int, device: dr.DeviceEntry | None = None
) -> dict[str, Any]:
    """The card the device page shows."""
    readback = device is not None and device_model(device) == MODEL_ZHA
    return {
        "id": "mmwave",
        "type": "mmwave",
        "title": "mmWave interference area",
        "order": order,
        "column": column,
        "description": (
            "Store what is moving in the room right now (HVAC airflow, fans, "
            "curtains) as interference, so it no longer counts as motion."
        ),
        "buttons": [
            {"command": "generate", "label": "Generate interference area", "confirm_text": TEXT_GENERATE},
            {"command": "clear", "label": "Clear interference area", "confirm_text": TEXT_CLEAR},
        ],
        "sent_text": SENT_TEXT if readback else SENT_TEXT_ZWAVE,
        "readback": readback,
        "read_delay": READ_DELAY,
        "read_label": "Show stored areas",
    }
