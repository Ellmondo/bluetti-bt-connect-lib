"""Blocked reads, never-write registers and write validation, enforced in code."""

import asyncio
import struct
import unittest

from bluetti_bt_connect_lib.bluetooth import (
    DeviceReader,
    DeviceReaderConfig,
    DeviceWriter,
    WriteOutcome,
)
from bluetti_bt_connect_lib.devices import DEVICES
from bluetti_bt_connect_lib.enums import WorkingMode
from bluetti_bt_connect_lib.fields import FieldName
from bluetti_bt_connect_lib.registers import (
    ReadableRegisters,
    WriteableRegister,
    WriteableRegisters,
)
from bluetti_bt_connect_lib.safety import (
    NEVER_WRITE,
    UnsafeRequest,
    allowed_parts,
    blocked_read_reason,
    blocked_write_reason,
    check_request,
)
from bluetti_bt_connect_lib.utils.bleak_client_mock import ClientMockNoEncryption


class RecordingMock(ClientMockNoEncryption):
    """Answers reads from its register map, echoes writes, records both."""

    def __init__(self, silent_on: set | None = None):
        super().__init__()
        self.sent: list[bytes] = []
        self.silent_on = silent_on or set()

    async def write_gatt_char(self, char_specifier, data, response=None):
        data = bytes(data)
        self.sent.append(data)
        function = data[1]
        address = struct.unpack_from("!H", data, 2)[0]

        if address in self.silent_on:
            return

        if function in (6, 16):
            echo = bytearray(data[:6] + b"\x00\x00")
            struct.pack_into("<H", echo, -2, _crc(echo[:-2]))
            await self._callback(char_specifier, bytes(echo))
            return

        await super().write_gatt_char(char_specifier, data, response)

    def functions(self):
        return [(d[1], struct.unpack_from("!H", d, 2)[0]) for d in self.sent]


def _crc(data):
    import crcmod.predefined

    return crcmod.predefined.mkCrcFun("modbus")(bytes(data))


def ep2000_reader(mock):
    return DeviceReader(
        "00:11:00:11:00:11",
        DEVICES["EP2000"](),
        asyncio.Future,
        DeviceReaderConfig(timeout=30),
        ble_client=mock,
    )


class TestRules(unittest.TestCase):
    def test_wifi_password_never_read(self):
        self.assertIsNone(blocked_read_reason(12002, 16))  # the SSID
        self.assertIsNotNone(blocked_read_reason(12018, 1))
        self.assertIsNotNone(blocked_read_reason(12002, 17))  # runs into it
        self.assertIsNotNone(blocked_read_reason(12161, 32))
        self.assertIsNone(blocked_read_reason(13000, 32))

    def test_passwords_never_read(self):
        self.assertIsNotNone(blocked_read_reason(7, 1))
        self.assertIsNotNone(blocked_read_reason(2190, 12))  # reaches 2200
        self.assertIsNone(blocked_read_reason(2204, 10))

    def test_never_write(self):
        for address in (5, 700, 2006, 2013, 2026, 2028, 2200, 2206, 2227, 2232, 2400, 40006, 40204):
            self.assertIsNotNone(blocked_write_reason(address, [0]), address)
        self.assertIsNone(blocked_write_reason(2005, [1]))
        self.assertIsNone(blocked_write_reason(2030, [0] * 18))  # the schedule
        self.assertIsNotNone(blocked_write_reason(2020, [0] * 8))  # spans 2026

    def test_ems_control_values(self):
        self.assertIsNone(blocked_write_reason(2241, [0]))
        self.assertIsNone(blocked_write_reason(2241, [8]))
        for value in (3, 4, 5, 7, 9, 0x18):
            self.assertIsNotNone(blocked_write_reason(2241, [value]), value)

    def test_check_request(self):
        with self.assertRaises(UnsafeRequest):
            check_request(ReadableRegisters(12018, 1, 0))
        with self.assertRaises(UnsafeRequest):
            check_request(WriteableRegister(2013, 1, 0))
        with self.assertRaises(UnsafeRequest):
            check_request(WriteableRegisters(2200, [1, 2, 3, 4], 0))
        check_request(ReadableRegisters(100, 32))


class TestReadallSkipsSecrets(unittest.TestCase):
    def test_parts(self):
        def spans(address, count):
            return [
                (p.starting_address, p.quantity)
                for p in allowed_parts(ReadableRegisters(address, count))
            ]

        self.assertEqual(spans(100, 10), [(100, 10)])
        self.assertEqual(spans(1, 10), [(1, 6), (8, 3)])
        self.assertEqual(spans(2191, 10), [(2191, 9)])
        self.assertEqual(spans(2201, 10), [(2204, 7)])
        self.assertEqual(spans(12011, 10), [(12011, 7)])
        self.assertEqual(spans(12021, 10), [])

    def test_full_ranges_of_every_model(self):
        from bluetti_bt_connect_lib.base_devices import BaseDeviceV1, BaseDeviceV2

        for device in (BaseDeviceV1(), BaseDeviceV2()):
            for register in device.get_full_registers_range():
                for part in allowed_parts(register):
                    self.assertIsNone(
                        blocked_read_reason(part.starting_address, part.quantity)
                    )


class TestDevicesStayWithinTheRules(unittest.TestCase):
    """No model's own reads or writes may hit a blocked register, or a poll
    would fail and a control would be refused."""

    def test_no_poll_read_is_blocked(self):
        for name, Device in DEVICES.items():
            device = Device()
            requests = (
                list(device.get_polling_registers())
                + list(device.get_slow_polling_registers())
                + list(device.get_optional_registers())
                + list(device.get_pack_polling_registers())
            )
            for request in list(requests):
                requests += list(request.members) + list(request.fallback)
            for request in requests:
                self.assertIsNone(
                    blocked_read_reason(request.starting_address, request.quantity),
                    f"{name}: {request}",
                )

    def test_no_field_writes_a_never_write_register(self):
        for name, Device in DEVICES.items():
            for field in Device().fields:
                if not field.is_writeable():
                    continue
                for low, high, _ in NEVER_WRITE:
                    self.assertFalse(
                        low <= field.address <= high, f"{name}: {field.name}"
                    )


class TestReaderEnforcement(unittest.IsolatedAsyncioTestCase):
    async def test_raw_read_of_wifi_password_refused_and_not_sent(self):
        mock = RecordingMock()
        with self.assertRaises(UnsafeRequest):
            await ep2000_reader(mock).read_raw(12018, 16, slave=0)
        self.assertEqual(mock.sent, [])

    async def test_backstop_in_send_command(self):
        reader = ep2000_reader(RecordingMock())
        reader.client = reader.ble_client
        with self.assertRaises(UnsafeRequest):
            await reader._async_send_command(WriteableRegister(2206, 1, 0))
        self.assertEqual(reader.ble_client.sent, [])

    async def test_select_outside_its_options_never_sent(self):
        mock = RecordingMock()
        reader = ep2000_reader(mock)
        for value in (99, 1234, 1, "NOT_A_MODE"):
            result = await reader.write(FieldName.WORKING_MODE.value, value)
            self.assertEqual(result.outcome, WriteOutcome.FAILED, value)
        self.assertEqual(mock.sent, [])

    async def test_select_by_name_or_member(self):
        mock = RecordingMock()
        reader = ep2000_reader(mock)
        result = await reader.write(FieldName.WORKING_MODE.value, "BACKUP")
        self.assertEqual(result.outcome, WriteOutcome.ACCEPTED)
        result = await reader.write(FieldName.WORKING_MODE.value, WorkingMode.CUSTOM)
        self.assertEqual(result.outcome, WriteOutcome.ACCEPTED)
        self.assertEqual(mock.functions(), [(6, 2005), (6, 2005)])

    async def test_switch_needs_a_bool(self):
        mock = RecordingMock()
        result = await ep2000_reader(mock).write(FieldName.CTRL_AC.value, 5)
        self.assertEqual(result.outcome, WriteOutcome.FAILED)
        self.assertEqual(mock.sent, [])


class TestEmsControl(unittest.IsolatedAsyncioTestCase):
    async def _write_ai(self, register_value, silent=False):
        mock = RecordingMock(silent_on={2241} if silent else None)
        mock.add_r_int(2241, register_value)
        result = await ep2000_reader(mock).write(FieldName.EMS_CONTROL.value, False)
        return result, mock

    async def test_refused_under_cloud_control(self):
        for value in (3, 5, 7, 0x17):
            result, mock = await self._write_ai(value)
            self.assertEqual(result.outcome, WriteOutcome.FAILED, value)
            self.assertIn("cloud control", result.detail)
            self.assertEqual(mock.functions(), [(3, 2241)], value)

    async def test_refused_for_unknown_mode(self):
        result, mock = await self._write_ai(9)
        self.assertEqual(result.outcome, WriteOutcome.FAILED)
        self.assertEqual(mock.functions(), [(3, 2241)])

    async def test_written_after_fresh_read_in_local_or_ai_mode(self):
        for value in (0, 4, 8):
            result, mock = await self._write_ai(value)
            self.assertEqual(result.outcome, WriteOutcome.ACCEPTED, value)
            self.assertEqual(mock.functions(), [(3, 2241), (6, 2241)], value)

    async def test_device_writer_never_writes_2241(self):
        mock = RecordingMock()
        mock.is_connected = True
        mock.address = "00:11:00:11:00:11"
        writer = DeviceWriter(mock, DEVICES["EP2000"]())
        await writer.write(FieldName.EMS_CONTROL.value, False)
        await writer.write(FieldName.WORKING_MODE.value, 99)
        self.assertEqual(mock.sent, [])


if __name__ == "__main__":
    unittest.main()
