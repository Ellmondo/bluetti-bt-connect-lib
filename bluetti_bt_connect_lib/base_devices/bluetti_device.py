from typing import Any, List

from ..registers import ReadableRegisters, WriteableRegister, WriteableRegisters
from ..fields import (
    DeviceField,
    BoolField,
    BoolFieldNonZero,
    SwitchField,
    ValueSwitchField,
    SelectField,
    WriteableStringField,
    WriteableUIntField,
)


DEFAULT_MAX_REGISTER_GAP = 8
"""How many unused registers may sit between two fields before they are read
separately rather than merged into one request.

Field addresses cluster tightly, so merging across small gaps collapses a
large number of round trips into a handful at the cost of transferring a few
extra words per poll. BLE round trips dominate poll time by a wide margin, so
this trade is heavily worth making."""

DEFAULT_MAX_REGISTER_QUANTITY = 32
"""Largest number of registers to request in a single read.

Kept well below the Modbus ceiling of 125 so a merged response stays small
enough to be reassembled comfortably from BLE notification fragments."""


class BluettiDevice:
    def __init__(
        self,
        fields: List[DeviceField],
        pack_fields: List[DeviceField] = [],
        max_packs: int = 0,
        max_register_gap: int | None = DEFAULT_MAX_REGISTER_GAP,
        max_register_quantity: int = DEFAULT_MAX_REGISTER_QUANTITY,
        write_slave_addr: int = 1,
        max_register_block: int | None = None,
    ):
        self.fields = fields
        self.pack_fields = pack_fields
        self.max_packs = max_packs
        self.max_register_gap = max_register_gap
        self.max_register_quantity = max_register_quantity
        self.max_register_block = max_register_block
        """If set, a merged read never crosses a multiple of this address.

        BLUETTI's V2 devices serve registers in blocks that start at
        multiples of 100 (100, 1100, 1200, 1300, ...). A read running past
        the end of a block is refused with exception 0x03, so merging across
        a block start costs a refused request before the fallback kicks in.
        """
        self.write_slave_addr = write_slave_addr
        """Modbus slave address to send WRITES to. Reads use slave 1, but on
        2nd-generation IoT devices the authoritative settings controller is
        slave 0 - a write to slave 1 is echoed by the inverter and then
        overwritten by the slave-0 setpoint. Set to 0 for those devices."""

        self.fields.sort(key=lambda f: f.address)
        self.pack_fields.sort(key=lambda f: f.address)

        # Write-only fields (e.g. password/unlock fields) are never included
        # in regular polling - there's no need to continuously re-read them.
        # Probe fields (unconfirmed addresses) are kept out of grouping too:
        # each is read on its own so an unserved one can't fail its
        # neighbours' read - see ProbeUIntField.
        polled = [
            f
            for f in self.fields
            if not isinstance(f, WriteableStringField)
            and not getattr(f, "optional", False)
        ]
        self.polling_registers: List[ReadableRegisters] = self._group_registers(
            [f for f in polled if not f.slow]
        )
        self.slow_polling_registers: List[ReadableRegisters] = self._group_registers(
            [f for f in polled if f.slow]
        )
        """Fields marked slow_poll(): read on the first poll, then every few
        minutes (see DeviceReader)."""
        self.optional_registers: List[ReadableRegisters] = [
            ReadableRegisters(f.address, f.size, f.slave)
            for f in self.fields
            if getattr(f, "optional", False)
        ]
        self.pack_polling_registers: List[ReadableRegisters] = []

        # Check if we even have battery pack fields defined
        if len(self.pack_fields) == 0 or max_packs == 0:
            return

        self.pack_polling_registers = self._group_registers(self.pack_fields)

    def _group_registers(self, fields: List[DeviceField]) -> List[ReadableRegisters]:
        """Merge nearby field reads into a smaller number of requests.

        Reading each field with its own request costs one BLE round trip per
        field, which dominates the time a poll takes. Fields whose addresses
        sit within `max_register_gap` of each other are read together in one
        request instead, up to `max_register_quantity` registers.

        Merged requests keep a list of the individual reads they replaced, so
        a caller can retry them one at a time if the device rejects the wider
        range (see `DeviceReader._read_registers`). Setting `max_register_gap`
        to None disables merging entirely and restores one request per field.
        """

        if len(fields) == 0:
            return []

        # Each slave is its own address space: group them separately, so a
        # request never mixes fields that live on different devices. Slave 1
        # (where nearly everything lives) is read first.
        slaves = sorted({f.slave for f in fields}, key=lambda s: (s != 1, s))
        if len(slaves) > 1:
            return [
                group
                for slave in slaves
                for group in self._group_registers(
                    [f for f in fields if f.slave == slave]
                )
            ]

        slave = slaves[0]

        singles = [
            ReadableRegisters(f.address, f.size, slave)
            for f in sorted(fields, key=lambda f: f.address)
        ]

        if self.max_register_gap is None:
            return singles

        groups = self._merge(
            singles,
            self.max_register_gap,
            self.max_register_quantity,
            slave,
            self.max_register_block,
        )

        # A device that merges more widely than the defaults gets a
        # conservative split ready for any wide read the device refuses.
        for group in groups:
            if len(group.members) <= 1:
                continue
            fallback = self._merge(
                group.members,
                DEFAULT_MAX_REGISTER_GAP,
                DEFAULT_MAX_REGISTER_QUANTITY,
                slave,
            )
            if len(fallback) > 1:
                group.fallback = fallback

        return groups

    @classmethod
    def _merge(
        cls,
        singles: List[ReadableRegisters],
        max_gap: int,
        max_quantity: int,
        slave: int,
        block: int | None = None,
    ) -> List[ReadableRegisters]:
        """Merge sorted single-field reads that sit within `max_gap`.

        With `block`, a merged read never spans two blocks of that size.
        """

        groups: List[ReadableRegisters] = []
        members = [singles[0]]
        start = singles[0].starting_address
        end = start + singles[0].quantity

        for register in singles[1:]:
            register_end = register.starting_address + register.quantity

            # Fields can overlap (two fields reading the same words), in
            # which case the gap is negative and the merge is free.
            gap = register.starting_address - end
            quantity = max(end, register_end) - start

            same_block = block is None or (
                start // block == (max(end, register_end) - 1) // block
            )

            if gap <= max_gap and quantity <= max_quantity and same_block:
                members.append(register)
                end = max(end, register_end)
                continue

            groups.append(cls._build_group(start, end, members, slave))
            members = [register]
            start = register.starting_address
            end = register_end

        groups.append(cls._build_group(start, end, members, slave))

        return groups

    @staticmethod
    def _build_group(
        start: int, end: int, members: List[ReadableRegisters], slave: int = 1
    ) -> ReadableRegisters:
        """Build one request covering `members`, or return it unchanged."""

        if len(members) == 1:
            return members[0]

        group = ReadableRegisters(start, end - start, slave)
        group.members = members

        return group

    def get_polling_registers(self) -> List[ReadableRegisters]:
        """Registers read on every poll."""
        return self.polling_registers

    def get_slow_polling_registers(self) -> List[ReadableRegisters]:
        """Registers read on the first poll and then every few minutes."""
        return self.slow_polling_registers

    def get_optional_registers(self) -> List[ReadableRegisters]:
        """Returns the probe registers, each read on its own after the rest"""
        return self.optional_registers

    def get_pack_polling_registers(self) -> List[ReadableRegisters]:
        """Returns all registers required to poll device battery pack fields"""
        return self.pack_polling_registers

    def get_full_registers_range(self) -> List[ReadableRegisters]:
        """Returns all registers which are tested with the readall command"""
        raise NotImplementedError

    def get_device_type_registers(self) -> List[ReadableRegisters]:
        """Returns the register storing the type of the device"""
        raise NotImplementedError

    def get_device_sn_registers(self) -> List[ReadableRegisters]:
        """Returns the register storing the serial number of the device"""
        raise NotImplementedError

    def get_iot_version(self) -> int:
        """Get the IoT protocol version of the device"""
        raise NotImplementedError

    def get_pack_selector(self, pack: int) -> WriteableRegister:
        """Returns the register to request a specific battery pack"""
        raise NotImplementedError

    def parse(
        self,
        starting_address: int,
        data: bytes,
        pack_num: int | None = None,
        slave: int = 1,
    ) -> dict:
        """Parse data read from `slave`, starting at `starting_address`."""

        # Offsets and size are counted in 2 byte chunks, so for the range we
        # need to divide the byte size by 2
        data_size = int(len(data) / 2)

        # Pack fields are only meaningful while a pack is selected. Outside a
        # pack read they must not be considered at all: a merged request can
        # span a pack field's address, and matching it here would emit it
        # under its bare name - or, where a pack field and a regular field
        # share a name, silently overwrite the real value.
        candidates = self.fields if pack_num is None else self.fields + self.pack_fields

        # Filter out fields not in range
        r = range(starting_address, starting_address + data_size)
        fields = [
            f
            for f in candidates
            if f.slave == slave
            and f.address in r
            and f.address + f.size - 1 in r
        ]

        # Parse fields
        parsed = {}
        for f in fields:
            data_start = 2 * (f.address - starting_address)
            field_data = data[data_start : data_start + 2 * f.size]
            value = f.parse(field_data)
            if not f.in_range(value):
                continue
            if pack_num is not None and f in self.pack_fields:
                parsed[f"pack_{str(pack_num)}_{f.name}"] = value
            else:
                parsed[f.name] = value

        return parsed

    def build_write_command(
        self, name: str, value: Any
    ) -> WriteableRegister | WriteableRegisters | None:
        """Build a command to write values to the device"""

        matches = [f for f in self.fields if f.name == name]
        fields = [f for f in matches if f.is_writeable()]

        if len(fields) == 0:
            return None

        field = next(iter(fields))

        if isinstance(field, WriteableStringField):
            registers = field.encode_for_write(value)
            return WriteableRegisters(field.address, registers, self.write_slave_addr)

        # Convert value to an integer if its not already
        if isinstance(field, ValueSwitchField):
            value = field.on_value if value else field.off_value
        elif isinstance(field, SelectField):
            # Only the field's own options: an enum member or its name.
            if isinstance(value, field.e):
                value = value.value
            elif isinstance(value, str) and value in field.e.__members__:
                value = field.e[value].value
            else:
                return None
        elif isinstance(field, SwitchField):
            value = 1 if value else 0

        return WriteableRegister(field.address, value, self.write_slave_addr)

    def get_bool_fields(self):
        """Returns all bool fields for this device"""
        return [
            f
            for f in self.fields
            if (isinstance(f, BoolField) or isinstance(f, BoolFieldNonZero))
            and not isinstance(f, SwitchField)
        ]

    def get_switch_fields(self):
        """Returns all switch fields for this device"""
        return [f for f in self.fields if isinstance(f, SwitchField)]

    def get_select_fields(self):
        """Returns all select fields for this device"""
        return [f for f in self.fields if isinstance(f, SelectField)]

    def get_text_fields(self):
        """Returns all writeable string fields for this device"""
        return [f for f in self.fields if isinstance(f, WriteableStringField)]

    def get_number_fields(self):
        """Returns all writeable numeric (slider/box) fields for this device"""
        return [f for f in self.fields if isinstance(f, WriteableUIntField)]

    def get_sensor_fields(self):
        """Returns all sensor fields for this device"""
        return [
            f
            for f in self.fields
            if not isinstance(f, BoolField)
            and not isinstance(f, BoolFieldNonZero)
            and not isinstance(f, SwitchField)
            and not isinstance(f, SelectField)
            and not isinstance(f, WriteableStringField)
            and not isinstance(f, WriteableUIntField)
        ]
