"""Registers this library never reads or writes, enforced in code.

Every request the library sends passes check_request() first, whatever path
it takes: polling, probe registers, raw reads, writes, schedule writes and
the legacy DeviceWriter. A request that touches a blocked address is never
sent.

The lists come from hardware investigation of the EP2000 + EBOX and from
BLUETTI's app. They apply to every device model and every slave address: no
model's own fields use any of these addresses, which a test checks.
"""

from __future__ import annotations

from .registers import (
    DeviceRegister,
    ReadableRegisters,
    WriteableRegister,
    WriteableRegisters,
)


class UnsafeRequest(ValueError):
    """A request that would read a secret or write a forbidden register."""


BLOCKED_READS: tuple[tuple[int, int, str], ...] = (
    (7, 7, "the Bluetooth password"),
    (2200, 2203, "the advanced settings password"),
    (12018, 12999, "the WiFi password and the IoT network and Bluetooth settings"),
)
"""Inclusive address ranges never read. The WiFi SSID ends at 12017 and the
password starts at 12018; the rest of the 12000 block holds further network
and Bluetooth settings, so the whole remainder is blocked."""


NEVER_WRITE: tuple[tuple[int, int, str], ...] = (
    (5, 5, "a protected system register"),
    (7, 7, "the Bluetooth password"),
    (700, 700, "a protected system register"),
    (2006, 2006, "a system command register"),
    (2013, 2013, "system power off"),
    (2026, 2028, "the schedule selectors"),
    (2200, 2203, "the advanced settings password"),
    (2206, 2206, "factory reset"),
    (2227, 2228, "a protected grid setting"),
    (2232, 2232, "a protected grid setting"),
    (2400, 2439, "grid protection parameters"),
    (40006, 40037, "grid code parameters"),
    (40187, 40204, "grid code parameters"),
)
"""Inclusive address ranges never written."""


EMS_CONTROL_ADDRESS = 2241
EMS_CONTROL_WRITE_VALUES = (0, 8)
"""2241 may only be written as 0 (AI off) or 8 (AI on)."""

EMS_CLOUD_MODES = (3, 5, 7)
"""Low-nibble values of 2241 while the cloud (VPP, dynamic pricing) is in
charge. 2241 is never written while it reads one of these."""


def _overlap(start: int, end: int, ranges) -> tuple[str, str] | None:
    for low, high, what in ranges:
        if start <= high and end >= low:
            return f"{low}" if low == high else f"{low}-{high}", what
    return None


def blocked_read_reason(address: int, count: int = 1) -> str | None:
    """Why a read of address..address+count-1 is refused, or None if allowed."""
    hit = _overlap(address, address + count - 1, BLOCKED_READS)
    if hit is None:
        return None
    where, what = hit
    if "-" in where:
        return f"registers {where} hold {what} and are never read"
    return f"register {where} holds {what} and is never read"


def blocked_write_reason(address: int, values: list[int]) -> str | None:
    """Why a write of values from address is refused, or None if allowed."""
    end = address + max(len(values), 1) - 1
    hit = _overlap(address, end, NEVER_WRITE)
    if hit is not None:
        where, what = hit
        return f"register {where} ({what}) is never written"

    if address <= EMS_CONTROL_ADDRESS <= end:
        value = values[EMS_CONTROL_ADDRESS - address]
        if value not in EMS_CONTROL_WRITE_VALUES:
            return f"register 2241 may only be written as 0 or 8, not {value}"

    return None


def touches_ems_control(register: DeviceRegister) -> bool:
    """Whether a write includes register 2241."""
    if isinstance(register, WriteableRegister):
        return register.address == EMS_CONTROL_ADDRESS
    if isinstance(register, WriteableRegisters):
        return (
            register.address
            <= EMS_CONTROL_ADDRESS
            < register.address + len(register.values)
        )
    return False


def allowed_parts(register: ReadableRegisters) -> list[ReadableRegisters]:
    """The parts of a read that avoid every blocked range, as separate reads.

    For tools that sweep address ranges (bluetti-readall): the sweep goes on
    around the blocked registers instead of either reading them or failing.
    """
    parts: list[ReadableRegisters] = []
    start = register.starting_address
    end = register.starting_address + register.quantity - 1

    while start <= end:
        hit = next(
            ((low, high) for low, high, _ in BLOCKED_READS if low <= end and high >= start),
            None,
        )
        if hit is None:
            parts.append(ReadableRegisters(start, end - start + 1, register.slave))
            break
        low, high = hit
        if low > start:
            parts.append(ReadableRegisters(start, low - start, register.slave))
        start = high + 1

    return parts


def check_request(register: DeviceRegister) -> None:
    """Raise UnsafeRequest if this request must not be sent."""
    reason = None

    if isinstance(register, ReadableRegisters):
        reason = blocked_read_reason(register.starting_address, register.quantity)
    elif isinstance(register, WriteableRegister):
        reason = blocked_write_reason(register.address, [register.value])
    elif isinstance(register, WriteableRegisters):
        reason = blocked_write_reason(register.address, list(register.values))
    else:
        reason = f"unknown request type {type(register).__name__}"

    if reason is not None:
        raise UnsafeRequest(reason)
