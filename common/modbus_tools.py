from __future__ import annotations

import dataclasses
import math
import queue
import threading
import time
from typing import Callable

import serial
import serial.tools.list_ports


DEFAULT_BAUDRATES = [1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200]
DEFAULT_PARITIES = ["N", "E", "O"]
DEFAULT_STOPBITS = [1, 2]
DEFAULT_FUNCTIONS = [1, 2, 3, 4]


def list_serial_ports() -> list[str]:
    return [port.device for port in serial_ports()]


def serial_ports():
    def key(port):
        description = ' '.join(str(getattr(port, name, '') or '') for name in ('description', 'manufacturer', 'hwid')).upper()
        return (not any(marker in description for marker in ('MOXA', 'UPORT', 'VID:PID=110A:')), port.device)
    return sorted(serial.tools.list_ports.comports(), key=key)


def calculate_crc(data: bytes | bytearray) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc


def add_crc(frame: bytearray) -> bytearray:
    crc = calculate_crc(frame)
    frame.extend([crc & 0xFF, (crc >> 8) & 0xFF])
    return frame


def valid_crc(frame: bytes) -> bool:
    if len(frame) < 4:
        return False
    received = frame[-2] | (frame[-1] << 8)
    return calculate_crc(frame[:-2]) == received


def build_read_request(address: int, function_code: int, register: int, count: int) -> bytes:
    return bytes(
        add_crc(
            bytearray(
                [
                    address,
                    function_code,
                    (register >> 8) & 0xFF,
                    register & 0xFF,
                    (count >> 8) & 0xFF,
                    count & 0xFF,
                ]
            )
        )
    )


def expected_response_size(header: bytes) -> int:
    if len(header) < 2:
        return 0
    if header[1] & 0x80:
        return 5
    if len(header) < 3:
        return 0
    return 3 + header[2] + 2


def read_response(ser: serial.Serial) -> bytes:
    header = ser.read(3)
    if not header:
        return b""
    size = expected_response_size(header)
    if size <= len(header):
        return bytes(header)
    return bytes(header + ser.read(size - len(header)))


def parse_number_list(value: str) -> list[int]:
    numbers: list[int] = []
    for part in value.split(","):
        item = part.strip()
        if not item:
            continue
        if "-" in item:
            start_text, end_text = item.split("-", 1)
            start = int(start_text, 0)
            end = int(end_text, 0)
            step = 1 if end >= start else -1
            if not (0 <= start <= 65535 and 0 <= end <= 65535):
                raise ValueError('Регистры должны быть в диапазоне 0..65535.')
            numbers.extend(range(start, end + step, step))
        else:
            number = int(item, 0)
            if not 0 <= number <= 65535:
                raise ValueError('Регистры должны быть в диапазоне 0..65535.')
            numbers.append(number)
    return sorted(set(numbers))


@dataclasses.dataclass(slots=True)
class ScanHit:
    baudrate: int
    parity: str
    stopbits: int
    address: int
    function_code: int
    register: int
    response_hex: str
    is_exception: bool

    @property
    def value(self) -> int:
        frame = bytes.fromhex(self.response_hex)
        if self.is_exception:
            return frame[2]
        if self.function_code in (1, 2):
            return frame[3] & 1
        return int.from_bytes(frame[3:5], 'big')


@dataclasses.dataclass(slots=True)
class ScanConfig:
    port: str
    baudrates: list[int]
    parities: list[str]
    stopbits: list[int]
    addresses: list[int]
    registers: list[int]
    functions: list[int]
    timeout: float
    request_pause: float = 0.002
    discovery: bool = False
    stop_on_first: bool = False


def validate_config(config: ScanConfig) -> None:
    if not config.port or not all((config.baudrates, config.parities, config.stopbits, config.addresses, config.registers, config.functions)):
        raise ValueError("Не все параметры сканирования заданы.")
    if not math.isfinite(config.timeout) or not 0.01 <= config.timeout <= 5:
        raise ValueError("Timeout должен быть от 0.01 до 5 с.")
    if not all(rate > 0 for rate in config.baudrates):
        raise ValueError("Некорректная скорость.")
    if not set(config.parities) <= set(DEFAULT_PARITIES) or not set(config.stopbits) <= set(DEFAULT_STOPBITS):
        raise ValueError("Некорректный формат UART.")
    if not all(1 <= addr <= 247 for addr in config.addresses):
        raise ValueError("Адрес устройства: 1..247.")
    if not all(0 <= reg <= 65535 for reg in config.registers) or not set(config.functions) <= set(DEFAULT_FUNCTIONS):
        raise ValueError("Некорректная функция или регистр.")


def find_response(data: bytes, request: bytes) -> bytes:
    address, function = request[:2]
    count = int.from_bytes(request[4:6], "big")
    payload_size = (count + 7) // 8 if function in (1, 2) else count * 2
    pos = 0
    while pos < len(data):
        if data[pos:pos + len(request)] == request:
            pos += len(request)
            continue
        if data[pos:pos + 2] == bytes((address, function | 0x80)):
            candidate = data[pos:pos + 5]
            if len(candidate) == 5 and valid_crc(candidate):
                return candidate
        if data[pos:pos + 3] == bytes((address, function, payload_size)):
            candidate = data[pos:pos + payload_size + 5]
            if len(candidate) == payload_size + 5 and valid_crc(candidate):
                return candidate
        pos += 1
    return b""


def exchange(ser, request: bytes, timeout: float, stop_event: threading.Event) -> tuple[bytes, bytes]:
    ser.reset_input_buffer()
    if ser.write(request) != len(request):
        raise serial.SerialException("Неполная отправка запроса")
    ser.flush()
    deadline = time.monotonic() + timeout
    data = bytearray()
    while not stop_event.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        ser.timeout = min(remaining, 0.02)
        chunk = ser.read(min(256, max(1, ser.in_waiting)))
        if chunk:
            data.extend(chunk)
            response = find_response(data, request)
            if response:
                return response, bytes(data)
            if len(data) > 1024:
                del data[:-256]
    return b"", bytes(data)


def scan_modbus(
    config: ScanConfig,
    stop_event: threading.Event,
    log: Callable[[str], None],
    on_hit: Callable[[ScanHit], None],
    on_progress: Callable[[int, int], None] | None = None,
) -> None:
    validate_config(config)
    probes = [(function, register) for register in config.registers for function in config.functions]
    per_profile = len(config.addresses) * len(probes)
    total = len(config.baudrates) * len(config.parities) * len(config.stopbits) * per_profile
    done = tx = silent = invalid = valid = port_errors = 0

    def progress():
        if on_progress:
            on_progress(done, total)

    try:
        for baudrate in config.baudrates:
            for parity in config.parities:
                for stopbits in config.stopbits:
                    if stop_event.is_set():
                        return
                    bits = 1 + 8 + (parity != "N") + stopbits
                    gap = max(config.request_pause, 0.00175 if baudrate > 19200 else 3.5 * bits / baudrate)
                    log(f"{config.port}: {baudrate} / 8{parity}{stopbits}")
                    profile_start = done
                    try:
                        with serial.Serial(
                            port=config.port, baudrate=baudrate, bytesize=8,
                            parity=parity, stopbits=stopbits, timeout=config.timeout,
                            write_timeout=config.timeout, xonxoff=False, rtscts=False, dsrdtr=False,
                        ) as ser:
                            for address in config.addresses:
                                for index, (function, register) in enumerate(probes):
                                    if stop_event.wait(gap):
                                        return
                                    request = build_read_request(address, function, register, 1)
                                    response, raw = exchange(ser, request, config.timeout, stop_event)
                                    if stop_event.is_set():
                                        return
                                    tx += 1
                                    done += 1
                                    if response:
                                        valid += 1
                                        hit = ScanHit(baudrate, parity, stopbits, address, function, register,
                                                      response.hex(" ").upper(), bool(response[1] & 0x80))
                                        on_hit(hit)
                                        if config.stop_on_first:
                                            progress()
                                            return
                                        if config.discovery:
                                            done += len(probes) - index - 1
                                            progress()
                                            break
                                    elif raw:
                                        invalid += 1
                                        if invalid <= 10:
                                            log(f"Некорректный RX: TX={request.hex(' ')} RX={raw.hex(' ')}")
                                    else:
                                        silent += 1
                                    progress()
                    except (serial.SerialException, OSError, ValueError) as exc:
                        port_errors += 1
                        log(f"Ошибка COM: {exc}")
                        done = profile_start + per_profile
                        progress()
                        if tx == 0:
                            raise
    finally:
        log(f"Итог: TX={tx}; корректных RX={valid}; без ответа={silent}; некорректных RX={invalid}; ошибок COM={port_errors}.")
        if stop_event.is_set():
            log("Сканирование остановлено.")
        elif not valid:
            log("Проверьте RS-485 2W в драйвере Moxa, полярность Data+/Data-, питание и параметры UART. Отсутствие ответа не доказывает отсутствие платы.")


class LogBus:
    def __init__(self) -> None:
        self.queue: queue.Queue[str] = queue.Queue()

    def write(self, message: str) -> None:
        self.queue.put(message)

