import asyncio
import logging
from typing import Any
from bleak import BleakClient
from bleak.exc import BleakError

from ..const import WRITE_UUID
from ..base_devices import BluettiDevice
from ..utils.privacy import mac_loggable
from ..safety import UnsafeRequest, check_request, touches_ems_control


class DeviceWriterConfig:
    def __init__(self, timeout: int = 15):
        self.timeout = timeout


class DeviceWriter:
    def __init__(
        self,
        bleak_client: BleakClient,
        bluetti_device: BluettiDevice,
        config: DeviceWriterConfig = DeviceWriterConfig(),
        lock: asyncio.Lock = asyncio.Lock(),
    ):
        self.client = bleak_client
        self.bluetti_device = bluetti_device
        self.config = config
        self.polling_lock = lock

        self.logger = logging.getLogger(
            f"{__name__}.{mac_loggable(bleak_client.address).replace(':', '_')}"
        )

    async def write(self, field: str, value: Any):
        available_fields = [f.name for f in self.bluetti_device.fields]
        if field not in available_fields:
            self.logger.error("Field not supported")
            return

        writeable = [
            f for f in self.bluetti_device.fields if f.name == field and f.is_writeable()
        ]
        if writeable and not writeable[0].allowed_write_type(value):
            self.logger.error("Value not allowed for %s: %r", field, value)
            return

        command = self.bluetti_device.build_write_command(field, value)

        if command is None:
            self.logger.error("Field is not writeable")
            return

        try:
            check_request(command)
        except UnsafeRequest as err:
            self.logger.error("Write refused: %s", err)
            return

        if touches_ems_control(command):
            # This writer cannot read the register first to make sure the
            # cloud is not in charge. DeviceReader.write can, so use that.
            self.logger.error("Register 2241 can only be written with DeviceReader")
            return

        self.logger.debug("Writing to device register")

        async with self.polling_lock:
            try:
                async with asyncio.timeout(self.config.timeout):
                    if not self.client.is_connected:
                        self.logger.debug("Connecting to device")
                        await self.client.connect()

                    self.logger.debug("Connected to device")

                    self.logger.debug("Writing command: %s", command)

                    await self.client.write_gatt_char(
                        WRITE_UUID,
                        bytes(command),
                    )

                    self.logger.debug("Write successful")

            except TimeoutError:
                self.logger.warning("Timeout")
                return None
            except BleakError as err:
                self.logger.warning("Bleak error: %s", err)
                return None
            except BaseException as err:
                self.logger.warning("Unknown error: %s", err)
                return None
            finally:
                await self.client.disconnect()
                self.logger.debug("Disconnected from device")
