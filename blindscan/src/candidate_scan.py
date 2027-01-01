"""Si2166D satellite seek with bounded failed-lock recovery.

The demodulator and its RDA tuner are driven over I2C from user space while an
idle DVB frontend keeps the LNB supply. Supported: Dream One, Octagon SF8008,
Uclan Ustym 4K Pro with the SF8008 driver, Octagon SF4008 with the
tnap-tunerbus module."""
import argparse
from contextlib import ExitStack, contextmanager
import ctypes
from dataclasses import dataclass, replace
import fcntl
import hashlib
import json
import os
import signal
from pathlib import Path
import subprocess
import sys
import time
from typing import NamedTuple


MIN_IF, MAX_IF = 950000, 2150000


@dataclass(frozen=True)
class Hardware:
    """What differs between receivers. Each entry was measured on the receiver."""
    module: Path       # driver whose register sequences and addresses these are
    hashes: frozenset  # SHA-256 of the driver builds this was measured with
    buses: tuple       # I2C bus per frontend
    addresses: tuple   # (demodulator, tuner) per frontend
    modes: tuple       # DD_MODE values the driver leaves for satellite auto-detection
    registers: tuple   # tuner registers put back after a scan
    banked: bool       # RDA5816SD: register 0x65 selects the oscillator range
    inputs: bool       # nim_sockets names the inputs A1 and A2
    tuner_max: int     # highest tuner frequency in kHz
    shape: tuple       # how high a 52 kHz spectrum window reads away from its center, see spectrum_view
    name: str = 'Si2166D'  # what nim_sockets and enigma2 call the frontend
    scan_mode: int = 0  # DD_MODE to work with, when the driver's own does not have the spectrum sense of the board
    hold: str = ''     # device that keeps the driver's DVB thread off the demodulator
    answer_seconds: float = .1  # longest wait for the demodulator; more where the GUI can keep the worker waiting
    loose_seek: bool = False  # the seek gives exact rates but can be ten MHz off in frequency


HARDWARE = (
    # Dream One: 27 MHz RDA5816SD.
    Hardware(Path('/lib/modules/4.9/extra/nims/si2183/si2183.ko'), frozenset((
        '9a57a9362ea28ddbcf2abc021a7c64bebbb41d1f2f341b2510e79670c9a9260b',
        '8c138fa0e11528391aee49fa731bdf4a5d02b23dd26a98e2d9c16d59d40172eb',
        '499763f42bb064213edb3ea5f02e2eac7916c2bef594be820dba436ca4ce9720',
        '73b267dc40eebd9af09a61866e71f79d74f062e9be1657d6e86cbe067c23dd8f',
        'b85751b9003c8cd647f276cdb4f2045ec15b09a598275231d63d15d92bfecacf',  # tuner programmed in kHz
    )), (3, 3), ((0x64, 0x0a), (0x67, 0x0b)), (0x4f8,), (0x65, 7, 8, 9, 10, 11, 4), True, True, MAX_IF,
        (-1, -65, -42, 4, 57, 118, 220, 309, 311, 378, 502, 724, 1051)),
    # Octagon SF8008 with Si2166D inputs: 27 MHz RDA5815M, RDA5815M_Set in hi-dvb.ko.
    # The Uclan Ustym 4K Pro runs the same module with the same load parameters
    # (hi_vendor=3 hi_device=3) and only its receiver name changed. Its entry
    # is taken from the SF8008 and has not been measured on a Ustym 4K Pro.
    Hardware(Path('/lib/modules/4.4.35/extra/hi-dvb.ko'), frozenset((
        'eceec128b771cb23b3a877125c87ad299a74194308793c04b1451db6dd5c2251',  # TNAP r6
        '5e759c9bf3a4bf2db9d6b2ec6cb7433185e50ccb9c8a6973899d4beaaabbbc33',  # TNAP r6 named ustym4kpro
        'a8f78c65af9438d641a5856fe045946fa5e1114cc9540b7f98f13f6207c8f2d5',  # TNAP r7: tuner programmed in kHz for narrow carriers
        'ba5792f75fae9a4cf654ff1c2ee7b57700016926cad64052135b556aeec55f42',  # TNAP r7 named ustym4kpro (its r4)
    )), (2, 1), ((0x64, 0x0c), (0x65, 0x0c)), (0x5f8,), (7, 8, 9, 10, 11, 0x2b, 4), False, False, 2250000,
        (-3, -11, 5, 135, 193, 284, 387, 482, 530, 541, 801, 1096, 1390)),
    # Octagon SF4008: two Si21662 and 27 MHz RDA5815M on one bus, which the
    # tnap-tunerbus module opens to user space. The driver leaves the swapped I
    # and Q of the board out of DD_MODE: every window came out mirrored about
    # its center and AFC had the wrong sign. Its DVB thread asks an idle
    # demodulator for the status too, one in 400 answers went to the wrong side.
    # The window shape is that of the SF8008, which has the same tuner.
    Hardware(Path('/lib/modules/4.1.37/extra/linuxtv.ko'), frozenset((
        '55e6b3c0127541069c1a9f557f38bf647367880690264944bb9b42348b0395a2',  # TNAP r17.tnap4
        'd458fc0ece3bb5c52d036405f14d5d94e1ad4eca4da3b7d0cd17a9eb3bff87dc',  # TNAP r17.tnap5: tuner programmed in kHz for narrow carriers
    )), (3, 3), ((0x64, 0x0c), (0x67, 0x0e)), (0x4f8,), (7, 8, 9, 10, 11, 0x2b, 4), False, False, 2250000,
        (-3, -11, 5, 135, 193, 284, 387, 482, 530, 541, 801, 1096, 1390), 'Si21662', 0x5f8, '/dev/tnaptuner', .6, True),
)


def hardware():
    """The entry for this receiver: the first whose driver file is installed."""
    return next((entry for entry in HARDWARE if entry.module.exists()), None)


FILTER_KHZ = 40000          # maximum RDA5815M and RDA5816SD filter setting, register 0x0b
UNAVAILABLE = 75  # No firmware sweep started; caller may use the native driver.
MAX_CANDIDATES = 2
SEEK_PROGRESS_GRACE = 90    # seconds after advancing to a new RF window
MAX_SEEK_EXTENSION = 180
WIDE_RETRY_SECONDS = 3
NARROW_RETRY_SECONDS = 8
NARROW_SEEK_SECONDS = 4.5
VERY_LOW_RATE = 350        # ksym/s
VERY_LOW_LOCK_SECONDS = 20  # a live 296 ksym/s DVB-S tune took 15.3 seconds
LOWEST_RATE = 200  # ksym/s; below it a confirming tune is tried several times
LOWEST_SHIFT = 25  # kHz above the center the seek reports
NARROW_CONFIRM_SECONDS = 4.5  # one short confirming tune below LOWEST_RATE
VERY_LOW_ESTIMATE_RATE = 450  # coarse seek estimates can overshoot the locked rate
NARROW_REGION_KHZ = 40000
# With a 100 ksym/s floor the 99.2W vertical firmware sweep stalled for
# minutes on unlockable narrow signals. From 1000 ksym/s it finished in 83
# seconds. Rates below the split are searched at measured spectrum peaks.
NARROW_SPLIT = 1000        # ksym/s
NARROW_SWEEP_MAXIMUM = 1500  # ksym/s, upper limit of a narrow firmware seek
MAX_NARROW_PER_REGION = 10


# Si2183 firmware commands and satellite properties used by the stock seek path.
DD_RESTART = 0x85
DD_STATUS = 0x87
SCAN_STATUS = 0x30
SCAN_CTRL = 0x31
DD_MODE = 0x100a
TUNER_HOLD = 0x5460  # ioctl of Hardware.hold, argument frontend; released when the device is closed
INVERT_SPECTRUM = 0x100  # DD_MODE bit the driver sets where the board swaps I and Q


def forced_mode(mode, standard):
    """DD_MODE for one standard (8 DVB-S, 9 DVB-S2) alone, with the driver's
    spectrum sense. Without it the SF8008 reports AFC with the wrong sign: a
    carrier 2,026 kHz above the tuner read 2,032 kHz below it."""
    return mode & INVERT_SPECTRUM | standard << 4 | 8
DVBS2_STREAM_INFO = 0x72
DVBS2_STATUS = 0x70
DVBS2_SYMBOL_RATE = 0x1401
DVBS_SYMBOL_RATE = 0x1501
SAT_SCAN_CONFIG = 0x302
SCAN_FMIN, SCAN_FMAX = 0x303, 0x304
SCAN_MIN_RATE, SCAN_MAX_RATE = 0x305, 0x306
SCAN_INT_SENSE, SCAN_IEN = 0x307, 0x308
SCAN_ANALYSIS_BW = 0x309


@dataclass(frozen=True)
class Carrier:
    frequency: int  # IF kHz
    rate: int       # ksym/s
    standard: int = 9
    constellation: int = 0
    fec: int = 0
    pilot: int = 2
    rolloff: int = 3
    streams: tuple = ()  # (ISI, constellation, code rate) per firmware table row
    multistream: bool = False


@dataclass(frozen=True)
class Attempt:
    carrier: Carrier
    tuner: int


class PrimarySeekTimeout(TimeoutError):
    def __init__(self, low, high, position, locks, attempts):
        super().__init__(f'Primary seek incomplete at IF {position} kHz (range {low}..{high})')
        self.position = position
        self.locks = locks
        self.attempts = attempts


class Lock(NamedTuple):
    rate: int
    afc: int
    constellation: int
    fec: int
    pilot: int = 2
    rolloff: int = 3
    standard: int = 9
    multistream: bool = False


def stream_table(frontend, multistream, locked=None, initial=(), seek_seconds=45):
    if not multistream:
        return ()
    # Some low-duty streams appear several seconds after first data lock.
    # Read the firmware's indexed table without switching the selected ISI.
    # A dropout can leave stale fields or ff ff ae in an otherwise valid reply.
    confirmed = {entry[0]: entry for entry in initial}
    start = last_new = time.monotonic()
    # Only restart a normal tune. During a firmware seek, DD_RESTART would
    # abort the sweep. Each retry keeps the same PLL and symbol rate.
    retries = iter((12, 26, 42) if locked is not None else ())
    retry_at = next(retries, None)
    verify_lock = False
    deadline = start + (60 if locked is not None else seek_seconds)
    try:
        while time.monotonic() < deadline:
            if len(confirmed) < 2 and retry_at is not None and time.monotonic() - start >= retry_at:
                frontend.command([DD_RESTART])
                verify_lock = True
                retry_at = next(retries, None)
                time.sleep(.05)
            status = frontend.command([DVBS2_STATUS, 0], 13)
            # Entry to this function requires a data lock. The physical lock
            # and stream table can remain valid between decodable BBFRAMEs.
            if verify_lock and status[2] & 4 and not status[10] & 0x10:
                afc = int.from_bytes(status[4:6], 'little', signed=True)
                if abs(afc - locked.afc) <= max(5, min(100, locked.rate // 8)):
                    verify_lock = False
            if not verify_lock and status[2] & 6 and not status[10] & 0x10:
                for index in range(status[11]):
                    row = frontend.command([DVBS2_STREAM_INFO, index], 4)
                    entry = (row[1], row[2] & 63, row[3] & 31)
                    if entry[1] in (0, 63) or entry[2] in (0, 31) or confirmed.get(entry[0]) == entry:
                        continue
                    # Read the same slot again while this table is available.
                    if frontend.command([DVBS2_STREAM_INFO, index], 4)[1:] == row[1:]:
                        if entry[0] not in confirmed:
                            last_new = time.monotonic()
                        confirmed[entry[0]] = entry
            now = time.monotonic()
            if len(confirmed) > 1 and now - start >= 18 and now - last_new >= 5:
                break
            time.sleep(.05)
    except (OSError, RuntimeError) as error:
        print('Stream table unavailable:', error, flush=True)
    return tuple(confirmed[key] for key in sorted(confirmed))


def same_carrier(first, second):
    rate = min(first.rate, second.rate)
    return (abs(first.frequency - second.frequency) <= max(50, rate // 4)
            and abs(first.rate - second.rate) <= max(2, rate // 100))


def consistent(estimate, lock):
    # Coarse TRYLOCK estimates can be several MHz off on wide transponders.
    return (abs(estimate.frequency - lock.frequency) <= max(50, min(estimate.rate, lock.rate) // 4)
            and abs(estimate.rate - lock.rate) <= max(100, lock.rate // 5))


def retry_candidates(attempts, found, low, high, minimum, maximum):
    candidates = []
    for attempt in attempts:
        carrier = attempt.carrier
        if not low <= carrier.frequency <= high or not minimum <= carrier.rate <= maximum:
            continue
        if any(consistent(carrier, lock) for lock in found):
            continue
        # Prioritize broad candidates whose estimated occupied bandwidth approaches
        # the edge of the current tuner filter. The estimate assumes 0.35 rolloff.
        offset = abs(carrier.frequency - attempt.tuner)
        half_width = carrier.rate * 675 // 1000
        if offset > FILTER_KHZ or (carrier.rate >= 1000 and offset + half_width < FILTER_KHZ * 9 // 10):
            continue
        candidates.append(carrier)
    wide, narrow = [], []
    for candidate in sorted(candidates, key=lambda c: c.rate, reverse=True):
        group = narrow if candidate.rate < 1000 else wide
        if not any(consistent(candidate, old) for old in group):
            group.append(candidate)

    # A neighboring narrow lock or a second distinct peak is stronger evidence
    # than an isolated TRYLOCK. Keep both members even in a mixed-rate scan.
    def neighbors(first, second):
        distance = abs(first.frequency - second.frequency)
        return second.rate < 1000 and (first.rate + second.rate) * 2 // 5 <= distance <= 1000

    narrow_peaks = tuple(narrow)
    narrow.sort(key=lambda c: (not any(neighbors(c, lock) for lock in found),
                               not any(neighbors(c, other) for other in narrow_peaks),
                               c.frequency))
    # A full Ku sweep spans many tuner settings. Give each part of the
    # requested band the same opportunity as a short low-rate scan.
    selected = wide[:MAX_CANDIDATES]
    counts = {}
    for carrier in narrow:
        region = (carrier.frequency - low) // NARROW_REGION_KHZ
        used = counts.get(region, 0)
        if used < MAX_NARROW_PER_REGION:
            selected.append(carrier)
            counts[region] = used + 1
    return selected


def centered_wide_candidates(attempts, locks, low, high, minimum, maximum):
    # A Si2183 TRYLOCK near the PLL center can have good frequency and coarse
    # timing even when the firmware fails to acquire the DVB-S2 data stream.
    groups = []
    for attempt in attempts:
        c = attempt.carrier
        if not (low <= c.frequency <= high and max(10000, minimum) <= c.rate <= maximum):
            continue
        # A wide signal can sit off-center yet fit entirely inside the RF
        # filter. Keep its estimate for a verified tune at its own center.
        offset = abs(c.frequency - attempt.tuner)
        # The firmware does not know the rolloff at TRYLOCK. A 0.15-rolloff
        # signal fits closer to the filter edge than the 0.35 estimate.
        half_width = c.rate * 575 // 1000
        if offset > c.rate // 4 and offset + half_width > FILTER_KHZ:
            continue
        if any(consistent(c, lock) for lock in locks):
            continue
        for group in groups:
            if consistent(c, group[0]):
                group.append(c)
                break
        else:
            groups.append([c])
    groups.sort(key=lambda group: (len(group), max(c.rate for c in group)), reverse=True)
    return [sorted(group, key=lambda c: c.rate)[(len(group) - 1) // 2]
            for group in groups[:MAX_CANDIDATES]]


def trial_rates(estimate, minimum, maximum):
    # The satellite spectrum bin is 106.6 MHz / 2048. Probe on both sides
    # within ten two-bin intervals, with smaller steps for narrow signals.
    step = min(104, max(1, estimate // 300))
    for distance in range(11):
        for offset in ((0,) if distance == 0 else (-distance, distance)):
            trial = estimate + offset * step
            if minimum <= trial <= maximum:
                yield trial


def remember(locks, carrier):
    if not any(same_carrier(carrier, old) for old in locks):
        locks.append(carrier)
        return True
    return False


def open_device(stack, path):
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    stack.callback(os.close, fd)
    return fd


def frontend_thread_running(slot=0):
    for process in Path('/proc').glob('[0-9]*/comm'):
        try:
            if process.read_text().strip() == f'kdvb-ad-0-fe-{slot}':
                return True
        except (FileNotFoundError, ProcessLookupError):
            continue
    return False


def measured_module():
    entry = hardware()
    try:
        return entry is not None and hashlib.sha256(entry.module.read_bytes()).hexdigest() in entry.hashes
    except OSError:
        return False


class I2CMessage(ctypes.Structure):
    _fields_ = [('address', ctypes.c_uint16), ('flags', ctypes.c_uint16),
                ('length', ctypes.c_uint16), ('data', ctypes.c_void_p)]


class I2CTransfer(ctypes.Structure):
    _fields_ = [('messages', ctypes.POINTER(I2CMessage)), ('count', ctypes.c_uint32)]


def select_switch(fe, steps, horizontal):
    # Linux DVB satellite equipment control. Only switch-addressed write-port
    # commands are issued here. Enigma2 handles rotor movement before handoff.
    masters = {"committed": (0xe0, 0x38), "uncommitted": (0xe0, 0x39),
               "repeat_committed": (0xe1, 0x38), "repeat_uncommitted": (0xe1, 0x39)}
    for operation, value in steps:
        if operation in masters and 0xf0 <= value <= 0xff:
            frame, command = masters[operation]
            fcntl.ioctl(fe, 0x40076f3f, bytes((frame, 0x10, command, value, 0, 0, 4)))
        elif operation == "burst" and value in (0, 1):
            fcntl.ioctl(fe, 0x6f41, value)
        elif operation in ("quiet", "power", "power13", "wait") and 0 <= value <= 9999:
            if operation == "quiet":
                fcntl.ioctl(fe, 0x6f42, 1)
            elif operation in ("power", "power13"):
                fcntl.ioctl(fe, 0x6f43, int(horizontal and operation == "power"))
            time.sleep(value / 1000)
        else:
            raise ValueError("Invalid satellite switch operation")


class Frontend:
    def __init__(self, stack, horizontal, reserved=False, slot=0, tone=False, switch_steps=()):
        self.hardware = entry = hardware()
        if not measured_module():
            raise RuntimeError('The installed tuner module differs from the measured build')
        if reserved:
            if Path(f'/proc/{os.getppid()}/comm').read_text().strip() != 'enigma2':
                raise RuntimeError('Reserved frontend requires an Enigma2 parent')
        elif subprocess.run(['pidof', 'enigma2'], stdout=subprocess.DEVNULL).returncode == 0:
            raise RuntimeError('Enigma2 owns the frontend')
        sockets = Path('/proc/bus/nim_sockets').read_text().split('NIM Socket ')
        section = next((item.splitlines()[1:] for item in sockets if item.startswith(f'{slot}:')), [])
        fields = dict(line.strip().split(': ', 1) for line in section if ': ' in line)
        if (slot not in (0, 1) or fields.get('Frontend_Device') != str(slot)
                or fields.get('Name') != entry.name
                or (entry.inputs and fields.get('Input_Name') != f'A{slot + 1}')):
            raise RuntimeError('Unexpected frontend mapping')
        if reserved:
            # closeFrontend can return before the previous DVB tuning thread exits.
            # Reopening too soon reuses that thread with its previous tune active.
            for _ in range(60):
                if not frontend_thread_running(slot):
                    break
                time.sleep(.05)
            else:
                raise RuntimeError('Previous DVB tuning thread is still active')
        fe = open_device(stack, f'/dev/dvb/adapter0/frontend{slot}')
        fcntl.ioctl(fe, 0x6f51, 1)  # FE_SET_FRONTEND_TUNE_MODE, FE_TUNE_MODE_ONESHOT
        # An idle DVB frontend reserves A1 and controls the LNB. No FE_SET_FRONTEND
        # or DTV_TUNE is issued while this process owns the demodulator protocol.
        select_switch(fe, switch_steps, horizontal)
        fcntl.ioctl(fe, 0x6f43, 1 if horizontal else 0)
        fcntl.ioctl(fe, 0x6f42, 0 if tone else 1)
        time.sleep(.4)
        if entry.hold:
            # After the LNB commands: the driver takes the same lock for them.
            fcntl.ioctl(open_device(stack, entry.hold), TUNER_HOLD, slot)
        self.demod = open_device(stack, f'/dev/i2c-{entry.buses[slot]}')
        self.tuner = open_device(stack, f'/dev/i2c-{entry.buses[slot]}')
        fcntl.ioctl(self.demod, 0x0703, entry.addresses[slot][0])
        self.tuner_address = entry.addresses[slot][1]
        fcntl.ioctl(self.tuner, 0x0703, self.tuner_address)
        if entry.scan_mode:
            # A killed scan leaves these behind: the driver does not write them again.
            if self.get_property(DD_MODE) == entry.scan_mode:
                self.set_property(DD_MODE, entry.modes[0])
            self.set_property(SCAN_ANALYSIS_BW, 0)
        if self.get_property(0x100a) not in entry.modes or self.get_property(0x309) != 0:
            raise RuntimeError('Expected normal satellite auto-detection and default analysis bandwidth')
        if entry.scan_mode:
            stack.callback(self.set_property, DD_MODE, self.get_property(DD_MODE))
            self.set_property(DD_MODE, entry.scan_mode)

    def command(self, data, length=1):
        os.write(self.demod, bytes(data))
        deadline = time.monotonic() + self.hardware.answer_seconds
        failed = None
        while time.monotonic() < deadline:
            reply = os.read(self.demod, length)
            # An all-ones status byte is an idle bus, not a demodulator
            # answer. Read again before treating it as a command error.
            if reply[0] == 0xff:
                failed = reply
                time.sleep(.002)
                continue
            if reply[0] & 0x80:
                if reply[0] & 0x40:
                    raise RuntimeError(f'Command {bytes(data).hex()} returned {reply.hex()}')
                return reply
            time.sleep(.0004)
        if failed:
            raise RuntimeError(f'Command {bytes(data).hex()} returned {failed.hex()}')
        raise TimeoutError(bytes(data).hex())

    def get_property(self, key):
        return int.from_bytes(self.command([0x15, 0, key & 255, key >> 8], 4)[2:], 'little')

    def set_property(self, key, value):
        self.command([0x14, 0, key & 255, key >> 8, value & 255, value >> 8], 4)
        if self.get_property(key) != value:
            raise RuntimeError(f'Unconfirmed property {key:#x}')

    def control(self, action, frequency):
        self.command(bytes([SCAN_CTRL, action, 0, 0]) + frequency.to_bytes(4, 'little'))

    def register(self, offset):
        return int.from_bytes(self.command([0x8f, 31, offset, 11], 5)[1:], 'little')

    @contextmanager
    def tuner_access(self):
        self.command([0xc0, 13, 1])
        try:
            yield
        finally:
            self.command([0xc0, 13, 0])

    def tuner_read(self, reg):
        # A STOP between the register index and read can return 0xff on the RDA tuner.
        index = ctypes.c_uint8(reg)
        value = ctypes.c_uint8()
        messages = (I2CMessage * 2)(
            I2CMessage(self.tuner_address, 0, 1, ctypes.addressof(index)),
            I2CMessage(self.tuner_address, 1, 1, ctypes.addressof(value)),
        )
        if fcntl.ioctl(self.tuner, 0x0707, I2CTransfer(messages, 2)) != 2:  # I2C_RDWR
            raise OSError(f'Incomplete tuner register read at {reg:#x}')
        return value.value

    def tuner_write(self, reg, value):
        os.write(self.tuner, bytes([reg, value]))

    @contextmanager
    def preserve(self):
        keys = (SAT_SCAN_CONFIG, SCAN_FMIN, SCAN_FMAX, SCAN_MIN_RATE, SCAN_MAX_RATE,
                SCAN_INT_SENSE, SCAN_IEN, DVBS2_SYMBOL_RATE)
        settings = {key: self.get_property(key) for key in keys}
        with self.tuner_access():
            if self.tuner_read(0) in (0, 0xff):
                raise RuntimeError('Tuner identification failed before saving registers')
            registers = {reg: self.tuner_read(reg) for reg in self.hardware.registers}
        try:
            yield
        finally:
            with ExitStack() as restore:
                restore.callback(self.command, [DD_RESTART])
                for key, value in settings.items():
                    restore.callback(self.set_property, key, value)
                with self.tuner_access():
                    self.tuner_write(4, 0xc1)
                    for reg, value in registers.items():
                        self.tuner_write(reg, value)
                    if any(self.tuner_read(reg) != value for reg, value in registers.items()):
                        raise RuntimeError('Tuner rollback readback failed')

    def tune(self, frequency, cutoff=40, fine=False):
        mhz = (frequency + 500) // 1000
        if not MIN_IF <= mhz * 1000 <= self.hardware.tuner_max:
            raise ValueError(f'Unsupported tuner IF {frequency}')
        banked = self.hardware.banked
        with self.tuner_access():
            self.tuner_write(4, 0xc1)
            low_bank = banked and mhz < 1076
            if banked:
                self.tuner_write(0x65, (self.tuner_read(0x65) & ~0x18) | (8 if low_bank else 16))
            else:
                self.tuner_write(0x2b, 0x95)
            center = frequency if fine else mhz * 1000
            # 27 MHz reference: 2^21 / 27 per MHz.
            pll = (center * 0x12f68 * (2 if low_bank else 1) + 500) // 1000
            for reg, value in enumerate(pll.to_bytes(4, 'big'), 7):
                self.tuner_write(reg, value)
            self.tuner_write(11, 0x40 | cutoff)
            self.tuner_write(4, 0xc3)
            if not banked:
                self.tuner_write(0x2b, 0x97)
            time.sleep(.005 if banked else .01)

    def measure_center(self, carrier, low, high):
        # SCAN_STATUS supplies a seek estimate. Its satellite status AFC can
        # still belong to the preceding carrier. Measure AFC on a normal tune
        # with a known PLL center, then relock at the measured frequency.
        # At 7200 ksym/s the seek result was up to 2449 kHz off. For these
        # smaller carriers try a single direct tune and confirm the same
        # waveform within half a symbol rate of the original estimate.
        midrate = carrier.rate < 10000
        # Wide firmware locks can be reported on the shoulder of the signal.
        # On 93W the verified center was 8605 kHz from a 34288 ksym/s
        # estimate. Search within half a symbol rate, capped at 20 MHz;
        # both the waveform checks and the independent center relock apply.
        limit = min(FILTER_KHZ // 2, carrier.rate // 2)
        distances = [] if midrate else list(range(4000, limit, 4000)) + [limit]
        offsets = [0] + [offset for distance in distances for offset in (distance, -distance)]

        def matching_lock(center):
            self.tune(center, 40, fine=True)
            lock = self.lock_rate(carrier.rate, time.monotonic() + (3 if carrier.multistream else .55))
            if lock is None or lock.standard != carrier.standard or abs(lock.rate - carrier.rate) > max(5, carrier.rate // 1000):
                return None
            # Different input streams on a VCM carrier can use different
            # modulation, FEC and pilots between the two center checks.
            if carrier.multistream:
                return lock if lock.multistream and lock.rolloff == carrier.rolloff else None
            if (lock.constellation == carrier.constellation and lock.fec == carrier.fec
                    and (not midrate or (lock.pilot, lock.rolloff) == (carrier.pilot, carrier.rolloff))):
                return lock
            return None

        for offset in offsets:
            center = carrier.frequency + offset
            if not low <= center <= high:
                continue
            lock = matching_lock(center)
            if lock is None:
                continue
            measured = center + lock.afc
            if not low <= measured <= high or abs(measured - carrier.frequency) > limit:
                continue
            confirm = matching_lock(measured)
            if (confirm and abs(confirm.afc) <= 100 and low <= measured + confirm.afc <= high
                    and abs(measured + confirm.afc - carrier.frequency) <= limit):
                return replace(carrier, frequency=measured + confirm.afc,
                               streams=stream_table(self, confirm.multistream, confirm, carrier.streams) or carrier.streams)
        return None

    def recover(self, candidate, minimum, maximum, deadline):
        # Narrow the RF filter for a centered acquisition using the vendor
        # L2 normal-tune LPF calculation and the configured S2 AFC allowance.
        cutoff = (candidate.rate * 675 // 1000 + self.get_property(0x1402) + 500) // 1000
        cutoff = max(4, min(40, cutoff))
        if candidate.rate < 1000:
            return self.recover_narrow(candidate, minimum, maximum, deadline)
        self.tune(candidate.frequency, cutoff)
        center = (candidate.frequency + 500) // 1000 * 1000
        dwell = min(1.0, max(.13, 4000 / candidate.rate))
        for rate in trial_rates(candidate.rate, minimum, maximum):
            if time.monotonic() >= deadline:
                break
            actual = self.lock_rate(rate, min(deadline, time.monotonic() + dwell))
            if actual is None or not minimum <= actual.rate <= maximum:
                continue
            # Independently restart at the measured rate and require agreement.
            if time.monotonic() >= deadline:
                break
            measured_if = center + actual.afc
            if not MIN_IF <= measured_if <= MAX_IF or not consistent(candidate, Carrier(measured_if, actual.rate)):
                continue
            self.tune(measured_if, cutoff)
            confirm_center = (measured_if + 500) // 1000 * 1000
            confirm = self.lock_rate(actual.rate, min(deadline, time.monotonic() + max(.3, dwell)))
            if (confirm and confirm.standard == actual.standard and confirm.constellation == actual.constellation and confirm.fec == actual.fec
                    and abs(confirm.rate - actual.rate) <= max(2, actual.rate // 1000)
                    and abs(confirm_center + confirm.afc - measured_if) <= min(100, max(5, actual.rate // 8))):
                print('Confirmed satellite constellation, FEC, timing-derived ksym/s:',
                      confirm.constellation, confirm.fec, confirm.rate, flush=True)
                return Carrier(measured_if, confirm.rate, confirm.standard, confirm.constellation,
                               confirm.fec, confirm.pilot, confirm.rolloff, stream_table(self, confirm.multistream, confirm))
            self.tune(candidate.frequency, cutoff)
        return None

    def recover_centered_s2(self, candidate, low, high, minimum, maximum):
        # At first physical-layer lock the timing offset still refers to the
        # trial symbol rate. After the timing loop settles it approaches zero.
        # Only use this early estimate to start a normal tune.
        mode = self.get_property(DD_MODE)
        try:
            self.set_property(DD_MODE, forced_mode(mode, 9))  # DVB-S2 for this retry only
            self.tune(candidate.frequency, 40, fine=True)
            step = min(52, max(1, candidate.rate // 650))
            # Use fine spacing near the estimate. A live 35,981 ksym/s
            # estimate required a trial 1,664 ksym/s below it for header lock.
            # On 99.2W a 34,287 ksym/s carrier was estimated at 31,288: 62
            # steps low. A tune 1,079 ksym/s off did not lock in four seconds.
            # Header lock came within 0.22 s up to one step from the true
            # rate and never two steps from it, so every step is tried.
            offsets = [0]
            for distance in range(1, 71):
                offsets.extend((-distance * step, distance * step))
            for offset in offsets:
                rate = candidate.rate + offset
                if not minimum <= rate <= maximum:
                    continue
                self.set_property(DVBS2_SYMBOL_RATE, rate)
                self.command([DD_RESTART])
                until = time.monotonic() + .25
                while time.monotonic() < until:
                    time.sleep(.01)
                    status = self.command([DVBS2_STATUS, 0], 13)
                    if not status[2] & 2:  # physical-layer lock
                        continue
                    ppm = int.from_bytes(status[6:8], 'little', signed=True)
                    measured = round(rate * 1000000 / (1000000 + ppm))
                    if minimum <= measured <= maximum and abs(measured - rate) <= 2 * step:
                        return self.confirm_centered_s2(candidate, measured, low, high, minimum, maximum)
                    break
        finally:
            self.set_property(DD_MODE, mode)
        return None

    def confirm_centered_s2(self, candidate, rate, low, high, minimum, maximum):
        cutoff = min(40, (rate * 675 // 1000 + self.get_property(0x1402) + 500) // 1000)
        self.tune(candidate.frequency, cutoff, fine=True)
        lock = self.lock_rate(rate, time.monotonic() + 20)
        if lock is None or lock.standard != 9:
            return None
        # Read AFC only on a normal data lock at a known PLL center. Check that
        # data lock, modulation, FEC and center persist before publishing it.
        # A multistream carrier drops the data lock flag between the frames of
        # the selected stream: on 99.2W it stayed clear for more than 0.6 s
        # after three of six locks, with the physical layer still locked.
        held = 6 if lock.multistream else 4
        for _ in range(8):
            time.sleep(.08)
            status = self.command([DVBS2_STATUS, 0], 13)
            if status[2] & held:
                break
        afc = int.from_bytes(status[4:6], 'little', signed=True)
        frequency = candidate.frequency + afc
        if (status[2] & held and status[8] & 63 == lock.constellation
                and status[9] & 31 == lock.fec and abs(afc - lock.afc) <= 100
                and low <= frequency <= high and minimum <= lock.rate <= maximum
                and consistent(candidate, Carrier(frequency, lock.rate))):
            return Carrier(frequency, lock.rate, 9, lock.constellation, lock.fec, lock.pilot, lock.rolloff,
                           stream_table(self, lock.multistream, lock))
        return None

    def recover_wide_seek(self, candidate, low, high, minimum, maximum):
        # A coarse TRYLOCK can underestimate a wide carrier by several Msym/s.
        # Let the firmware measure its rate again with a different tuner window.
        radius = min(FILTER_KHZ, candidate.rate)
        lower = max(low, candidate.frequency - radius)
        upper = min(high, candidate.frequency + radius)
        locks, _ = self.seek(lower, upper, max(minimum, candidate.rate * 3 // 4),
                             min(maximum, candidate.rate * 5 // 4), time.monotonic() + 10, candidate)
        for lock in locks:
            if lock.standard == 9:
                measured = self.measure_center(lock, low, high)
                if measured is not None:
                    return measured
        return None

    def recover_narrow(self, candidate, minimum, maximum, deadline, tolerance=0, seek_seconds=None, below=1000):
        # Let firmware refine the coarse rate in one 4 MHz analysis window
        # before spending the remaining time on a normal data lock. A caller
        # with a measured spectrum peak supplies its own frequency tolerance
        # and may start the seek nearer the peak.
        low = max(MIN_IF, candidate.frequency - below)
        high = min(MAX_IF, candidate.frequency + 1200)
        previous = self.get_property(SCAN_ANALYSIS_BW)
        try:
            self.set_property(SCAN_ANALYSIS_BW, 40)  # units of 100 kHz
            if seek_seconds is None:
                seek_seconds = NARROW_RETRY_SECONDS if candidate.rate < VERY_LOW_ESTIMATE_RATE else NARROW_SEEK_SECONDS
            locks, _ = self.seek(low, high, minimum, min(maximum, NARROW_SWEEP_MAXIMUM),
                                 min(deadline, time.monotonic() + seek_seconds), candidate,
                                 **({'tolerance': tolerance} if tolerance else {}))
        finally:
            self.set_property(SCAN_ANALYSIS_BW, previous)
        for lock in locks:
            # At 148 ksym/s the seek reported one carrier at its center and
            # another 44 to 70 kHz below it, and sometimes gave the rate as
            # 147, which never locks. A tune within 50 kHz at the right rate
            # locked within 3.4 seconds in 26 of 40 tries and otherwise not
            # at all. Below 200 ksym/s make short tries 25 kHz above the
            # reported center, at the reported and the next rate.
            tries = [(lock.frequency, lock.rate)]
            if tolerance and lock.rate < LOWEST_RATE:
                center = lock.frequency + LOWEST_SHIFT
                tries = [(center, lock.rate), (center, lock.rate + 1)] * 3
            for number, (center, rate) in enumerate(tries, 1):
                self.tune(center, 5, fine=True)
                # At 447 ksym/s auto-detection can miss a second data lock even
                # when tuned to the measured center. The seek identified the system.
                with ExitStack() as restore:
                    mode = self.get_property(DD_MODE)
                    restore.callback(self.set_property, DD_MODE, mode)
                    self.set_property(DD_MODE, forced_mode(mode, lock.standard))
                    if lock.standard == 8:
                        previous_rate = self.get_property(DVBS_SYMBOL_RATE)
                        restore.callback(self.set_property, DVBS_SYMBOL_RATE, previous_rate)
                        self.set_property(DVBS_SYMBOL_RATE, rate)
                    limit = deadline if number == len(tries) else min(deadline, time.monotonic() + NARROW_CONFIRM_SECONDS)
                    confirm = self.lock_rate(rate, limit)
                if confirm is not None or time.monotonic() >= deadline:
                    break
            if confirm is None or confirm.standard != lock.standard or confirm.fec != lock.fec:
                continue
            measured = center + confirm.afc
            if (confirm.constellation == lock.constellation and minimum <= confirm.rate <= maximum
                    and abs(confirm.rate - lock.rate) <= max(2, lock.rate // 100)
                    and abs(confirm.afc) <= max(50, lock.rate // 4)
                    and abs(measured - candidate.frequency) <= (tolerance or max(65, min(160, lock.rate // 2)))):
                return Carrier(measured, confirm.rate, confirm.standard, confirm.constellation,
                               confirm.fec, confirm.pilot, confirm.rolloff, stream_table(self, confirm.multistream, confirm))
        return None

    def lock_rate(self, rate, deadline):
        self.set_property(DVBS2_SYMBOL_RATE, rate)
        self.command([DD_RESTART])
        while time.monotonic() < deadline:
            time.sleep(.02)
            state = self.command([DD_STATUS, 0], 8)
            standard = state[3] & 15
            if state[2] & 4 and standard in (8, 9):
                status = self.command([DVBS2_STATUS, 0], 13) if standard == 9 else self.command([0x60, 0], 10)
                if status[2] & 4:
                    ppm = int.from_bytes(status[6:8], 'little', signed=True)
                    afc = int.from_bytes(status[4:6], 'little', signed=True)
                    fec = status[9] & (31 if standard == 9 else 15)
                    return Lock(round(rate * 1000000 / (1000000 + ppm)), afc, status[8] & 63,
                                fec, status[8] >> 7 if standard == 9 else 2,
                                status[10] & 7 if standard == 9 else 3, standard,
                                standard == 9 and not status[10] & 0x10)
        return None

    def read_spectrum(self):
        # Si2183_plot reads the debug spectrum while the firmware is waiting
        # for RESUME. The DSP must also resume on a bad header or failed read.
        def read(bits, offset):
            reply = self.command([0x8f, bits, offset, 11], 5)
            return int.from_bytes(reply[1:], 'little')

        def write(bits, offset, value):
            self.command(bytes([0x8e, bits, offset, 11]) + value.to_bytes(4, 'little'))

        previous_reset = read(0, 8)
        try:
            write(0, 8, 0)
            write(31, 16, 0xc0000000)
            write(31, 20, 0x90000000)
            write(31, 24, 0x4f0)
            count = read(15, 80)
            address = read(31, 68)
            center_hz = read(31, 76) * 1024
            # Center is quantized in 1024 Hz units.
            if not (1 <= count <= 2048 and MIN_IF * 1000 - 1024 <= center_hz <= MAX_IF * 1000 + 1024):
                raise ValueError(f'Invalid spectrum header: {count} words, center {center_hz} Hz')
            write(31, 16, 0x80000000 | (count - 1))
            write(31, 20, address)
            samples = []
            for _ in range(count):
                word = read(31, 64)
                samples.extend((word >> 16, word & 0xffff))
                write(0, 63, 1)
        finally:
            write(31, 16, 0xc0000000)
            write(31, 20, 0x90000000)
            write(31, 24, 0)
            write(0, 8, previous_reset)
        spacing = 106600000 / 2048
        return dict(first_if_hz=center_hz - count * spacing, bin_spacing_hz=spacing,
                    center_if_hz=center_hz, raw_power=samples)

    def seek(self, low, high, minimum, maximum, deadline, candidate=None, on_lock=None, spectrum=None, on_position=None, recovery_window=False, peak_tolerance=0, tolerance=0, fine=False, anywhere=False):
        locks, attempts = [], []
        wide_retry = candidate is not None and (candidate.rate >= 10000 or peak_tolerance > 0)
        center = low
        furthest = low
        hard_deadline = deadline + MAX_SEEK_EXTENSION
        primary = candidate is None and spectrum is None and not anywhere
        seen_estimates = set()

        def progress_deadline():
            return max(deadline, min(hard_deadline, time.monotonic() + SEEK_PROGRESS_GRACE))

        if primary:
            # Re-window a stalled primary search even when a long band has
            # several minutes of total search time left.
            deadline = min(deadline, time.monotonic() + SEEK_PROGRESS_GRACE)
        settings = {SCAN_FMIN: low * 1000 // 65536, SCAN_FMAX: high * 1000 // 65536,
                    SCAN_MIN_RATE: minimum, SCAN_MAX_RATE: maximum,
                    SCAN_INT_SENSE: 0x201, SCAN_IEN: 3, SAT_SCAN_CONFIG: 0x6300}
        self.control(3, 0)
        try:
            for key, value in settings.items():
                self.set_property(key, value)
            self.command([DD_RESTART])
            time.sleep(.02)
            self.control(1, low)
            if on_position:
                on_position(low)
            while time.monotonic() < deadline:
                time.sleep(.02)
                reply = self.command([SCAN_STATUS, 1], 11)
                code = reply[3] & 63
                if code == 2:
                    break
                if code == 3:
                    raise RuntimeError(f'Firmware seek error {reply.hex()}')
                if reply[2] & 3 != 2:
                    continue
                frequency = int.from_bytes(reply[4:8], 'little')
                rate = int.from_bytes(reply[8:10], 'little')
                if code == 4:
                    if not MIN_IF <= frequency <= self.hardware.tuner_max:
                        raise RuntimeError(f'Primary seek requested unsupported tuner IF {frequency}')
                    if candidate and not wide_retry and abs(frequency - candidate.frequency) > 2500:
                        break
                    if primary and frequency > furthest:
                        furthest = frequency
                        deadline = progress_deadline()
                    changed = center != frequency
                    center = frequency
                    self.tune(center, 5 if candidate and not wide_retry else 40, fine=fine or minimum < 1000 or peak_tolerance > 0)
                    if changed and on_position:
                        on_position(center)
                elif code == 63 and rate == 4 and spectrum is not None:
                    spectrum(self.read_spectrum())
                    break
                elif code == 63 and rate == 9 and candidate is None:
                    # Read both estimates while the firmware is waiting for RESUME.
                    carrier = Carrier(self.register(76) * 1024 // 1000, self.register(68) * 1024 // 1000)
                    attempts.append(Attempt(carrier, center))
                    # The firmware can test multiple signals for minutes at one
                    # PLL setting. A new in-band hypothesis is also progress.
                    if (recovery_window and low <= carrier.frequency <= high and minimum <= carrier.rate <= maximum
                            and abs(carrier.frequency - center) <= FILTER_KHZ and carrier not in seen_estimates):
                        seen_estimates.add(carrier)
                        deadline = progress_deadline()
                elif code == 5:
                    standard = reply[10] & 15
                    if standard in (8, 9) and (anywhere or low <= frequency <= high) and minimum <= rate <= maximum:
                        if standard == 9:
                            status = self.command([DVBS2_STATUS, 0], 13)
                            carrier = Carrier(frequency, rate, 9, status[8] & 63, status[9] & 31,
                                              status[8] >> 7, status[10] & 7)
                            if (candidate is None or wide_retry) and status[2] & 6 and not status[10] & 0x10:
                                # Wide locks get a second observation at their measured center.
                                streams = stream_table(self, True, seek_seconds=.8 if rate >= 1000 else 45)
                                carrier = replace(carrier, multistream=True, streams=streams)
                        else:
                            status = self.command([0x60, 0], 10)
                            carrier = Carrier(frequency, rate, 8, 3, status[9] & 15)
                        if (candidate is None or (peak_tolerance and abs(frequency - candidate.frequency) <= peak_tolerance)
                                or (not peak_tolerance and wide_retry and consistent(candidate, carrier))
                                or (not wide_retry and abs(frequency - candidate.frequency) <= (tolerance or max(65, min(160, rate // 2))))):
                            if remember(locks, carrier) and on_lock is not None and candidate is None:
                                on_lock(carrier)
                            if candidate:
                                break
                    self.command([SCAN_STATUS, 1], 11)
                    time.sleep(.1)
                elif code not in (6, 63):
                    raise RuntimeError(f'Unexpected firmware status {reply.hex()}')
                self.control(2, center)
            else:
                if primary:
                    raise PrimarySeekTimeout(low, high, center, locks, attempts)
        finally:
            self.control(3, 0)
        return locks, attempts


def primary_sweep(frontend, low, high, minimum, maximum, start, on_lock, on_position, fine=False):
    # A whole-MHz PLL step moved reported centers by up to 459 kHz when the
    # sweep floor was 1000 ksym/s. The split sweep keeps the fractional step
    # that a low-rate sweep has always used.
    options = {'fine': True} if fine else {}
    try:
        return frontend.seek(low, high, minimum, maximum, start + max(180, (high - low) / 2000),
                             on_lock=on_lock, on_position=on_position, **options)
    except PrimarySeekTimeout as error:
        print(error, flush=True)
        locks, attempts, stalled = error.locks, error.attempts, error.position

    # A single bad tuner window must not strand the rest of the polarisation.
    # Retry the entire requested span, with different starting centres. Give
    # a carrier on a boundary room for half its 35%-rolloff bandwidth.
    span = 3 * FILTER_KHZ
    overlap = (maximum * 135 + 199) // 200
    windows = [(max(low, left - overlap), min(high, left + span + overlap))
               for left in range(low, high, span)]
    windows.sort(key=lambda window: window[0] <= stalled <= window[1])
    for left, right in windows:
        print(f'Retrying primary IF {left}..{right} kHz', flush=True)
        try:
            # Visit the rest of the band promptly on the first pass. On a
            # retry, allow two progress intervals per 40 MHz of requested IF.
            # The inactivity watchdog still applies between new observations.
            budget = max(SEEK_PROGRESS_GRACE, (right - left) * 2 * SEEK_PROGRESS_GRACE / FILTER_KHZ)
            found, estimates = frontend.seek(left, right, minimum, maximum, time.monotonic() + budget,
                                             on_lock=on_lock, on_position=on_position, recovery_window=True, **options)
        except PrimarySeekTimeout as error:
            print(f'INCOMPLETE {left} {right}', flush=True)
            found, estimates = error.locks, error.attempts
        for carrier in found:
            remember(locks, carrier)
        attempts.extend(estimates)
    return locks, list(dict.fromkeys(attempts))


def run(frontend, low, high, minimum, maximum, recover, start, on_lock=None, on_estimate=None, on_unverified=None, assist=None, on_progress=None, narrow=None, wide=None):
    with frontend.preserve():
        def needs_measurement(carrier):
            return carrier.standard == 9 and carrier.rate >= 1000

        def notify_seek(carrier):
            notify = on_estimate if needs_measurement(carrier) else on_lock
            if notify:
                notify(carrier)

        def sweep_position(frequency):
            on_progress('sweep', frequency, max(0, min(frequency, high) - low), high - low)

        def check_items(phase, carriers):
            for index, carrier in enumerate(carriers, 1):
                if on_progress:
                    on_progress(phase, carrier.frequency, index, len(carriers))
                yield carrier

        # The narrow search covers rates below the split at spectrum peaks.
        # Without it, or for a scan that ends below the split, the firmware
        # sweep keeps the requested floor.
        split = narrow is not None and minimum < NARROW_SPLIT < maximum
        primary, attempts = primary_sweep(frontend, low, high, NARROW_SPLIT if split else minimum, maximum, start,
                                          notify_seek, sweep_position if on_progress else None, fine=split)
        native_end = time.monotonic()
        print('Primary', primary, 'seconds', round(native_end - start, 2), flush=True)
        locks = []
        unverified = []
        total_centers = sum(needs_measurement(carrier) for carrier in primary)
        center_index = 0
        for carrier in primary:
            if not needs_measurement(carrier):
                remember(locks, carrier)
                continue
            center_index += 1
            if on_progress:
                on_progress('center', carrier.frequency, center_index, total_centers)
            measured = frontend.measure_center(carrier, low, high)
            print('Center check', carrier, measured, flush=True)
            if measured is None and carrier.rate < 10000:
                # A failed optional refinement must preserve the firmware lock.
                measured = carrier
            if measured is None:
                unverified.append(carrier)
            elif remember(locks, measured) and on_lock:
                on_lock(measured)
        def retry(estimates):
            candidates = retry_candidates(estimates, locks, low, high, minimum, maximum)
            print('Eligible', candidates, flush=True)
            for candidate in check_items('retry', candidates if recover else ()):
                # The capped shortlist bounds the sweep. Give each peak its own
                # acquisition time, even when earlier candidates time out.
                if candidate.rate < VERY_LOW_ESTIMATE_RATE:
                    seconds = NARROW_RETRY_SECONDS + VERY_LOW_LOCK_SECONDS
                else:
                    seconds = NARROW_RETRY_SECONDS if candidate.rate < 1000 else WIDE_RETRY_SECONDS
                deadline = time.monotonic() + seconds
                recovered = frontend.recover(candidate, minimum, maximum, deadline)
                print('Retry', candidate, recovered, flush=True)
                if recovered and low <= recovered.frequency <= high and minimum <= recovered.rate <= maximum:
                    if remember(locks, recovered) and on_lock is not None:
                        on_lock(recovered)
            return candidates

        candidates = retry(attempts)
        if recover:
            for candidate in check_items('wide', centered_wide_candidates(attempts, locks, low, high, minimum, maximum)):
                measured = frontend.recover_centered_s2(candidate, low, high, minimum, maximum)
                if measured and remember(locks, measured) and on_lock:
                    on_lock(measured)
            for candidate in check_items('wide', [c for c in candidates if c.rate >= 10000
                    and not any(consistent(c, lock) for lock in locks)]):
                measured = frontend.recover_wide_seek(candidate, low, high, minimum, maximum)
                if measured and remember(locks, measured) and on_lock:
                    on_lock(measured)
            # A carrier the firmware locked in the sweep is not given up when
            # the short center check failed. On 93.2W the 34286 ksym/s 16APSK
            # carrier at 4080 V took up to 6 seconds on a normal tune.
            for carrier in check_items('wide', [c for c in unverified if c.rate >= 10000
                    and not any(consistent(c, lock) for lock in locks)]):
                measured = frontend.recover_centered_s2(carrier, low, high, minimum, maximum)
                print('Slow center check', carrier, measured, flush=True)
                if measured and remember(locks, measured) and on_lock:
                    on_lock(measured)
            # The spectrum assist steps the rate at wide peaks itself.
            if wide and not assist:
                wide(frontend, low, high, minimum, maximum, locks,
                     [a.carrier for a in attempts if low <= a.carrier.frequency <= high
                      and max(10000, minimum) <= a.carrier.rate <= maximum], on_lock)
        captured = None
        if narrow is not None and minimum < NARROW_SPLIT:
            captured = narrow(frontend, low, high, minimum, maximum, locks, on_lock, on_progress)
            if captured is None and split:
                # No spectrum was available. Sweep the rates that the
                # primary search left out, as earlier releases did.
                print('Narrow spectrum search unavailable; sweeping low rates', flush=True)
                found, estimates = primary_sweep(frontend, low, high, minimum, min(maximum, NARROW_SWEEP_MAXIMUM),
                                                 time.monotonic(), None, sweep_position if on_progress else None)
                for carrier in found:
                    if remember(locks, carrier) and on_lock:
                        on_lock(carrier)
                retry(estimates)
                attempts = attempts + estimates
        if assist:
            assist(frontend, low, high, minimum, maximum, locks, attempts, on_lock,
                   **({'captured': captured} if captured is not None else {}))
        if on_unverified:
            for carrier in unverified:
                if not any(consistent(carrier, lock) for lock in locks):
                    on_unverified(carrier)
    print('Final', locks, 'total seconds', round(time.monotonic() - start, 2), flush=True)
    return locks


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('low', type=int, help='first IF in kHz')
    parser.add_argument('high', type=int, help='last IF in kHz')
    parser.add_argument('minimum', type=int, help='minimum ksym/s')
    parser.add_argument('maximum', type=int, help='maximum ksym/s')
    parser.add_argument('--horizontal', action='store_true')
    parser.add_argument('--recover', action='store_true')
    parser.add_argument('--feed-search', action='store_true', help='verify measured spectrum peaks for live feeds')
    parser.add_argument('--spectrum-assist', action='store_true')
    parser.add_argument('--spectrum-only', action='store_true', help='native driver already swept this range')
    parser.add_argument('--streams-only', action='store_true', help='check native DVB-S2 locks for input streams')
    parser.add_argument('--spectrum-view', action='store_true', help='measure the spectrum for display, no carrier search')
    parser.add_argument('--repeat', action='store_true', help='with --spectrum-view: measure until stopped')
    parser.add_argument('--fine', action='store_true', help='with --spectrum-view: 32.5 kHz bins over the given range alone')
    parser.add_argument('--band-trace', action='store_true', help='measure the spectrum of the range once before searching it')
    parser.add_argument('--probe-carrier', nargs=2, type=int, action='append', default=[], metavar=('IF', 'RATE'))
    parser.add_argument('--known-carrier', nargs=2, type=int, action='append', default=[], metavar=('IF', 'RATE'))
    parser.add_argument('--slot', type=int, choices=(0, 1), default=0)
    parser.add_argument('--switch-steps', type=json.loads, default=[])
    parser.add_argument('--tone', action='store_true')
    parser.add_argument('--reserved', action='store_true')
    args = parser.parse_args()
    if not MIN_IF <= args.low < args.high <= MAX_IF or not 100 <= args.minimum < args.maximum <= 60000:
        parser.error('Unsupported IF or symbol rate range')
    def interrupted(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    start = time.monotonic()
    with ExitStack() as stack:
        try:
            frontend = Frontend(stack, args.horizontal, args.reserved, args.slot, args.tone, args.switch_steps)
        except (RuntimeError, OSError, ValueError) as error:
            print(error, file=sys.stderr)
            raise SystemExit(UNAVAILABLE)
        def report(kind):
            return (lambda carrier: print(kind, json.dumps(vars(carrier)), flush=True)) if args.reserved else None

        assist = narrow = None
        def report_trace(frame):
            print("TRACE", json.dumps(frame, separators=(',', ':')), flush=True)
        if args.spectrum_assist or args.spectrum_only:
            from spectrum_assist import search
            from functools import partial
            assist = partial(search, on_trace=report_trace if args.reserved else None)
        if args.minimum < NARROW_SPLIT and not args.streams_only:
            from spectrum_assist import narrow_search
            from functools import partial
            narrow = partial(narrow_search, on_trace=report_trace if args.reserved else None)
        wide = None
        if args.recover:
            from spectrum_assist import wide_search as wide
        def progress(phase, frequency, current, total):
            print("PROGRESS", phase, frequency, current, total, flush=True)

        if args.spectrum_view:
            from spectrum_view import view
            with frontend.preserve():
                raise SystemExit(0 if view(frontend, args.low, args.high, args.repeat, args.fine) else 1)
        if args.band_trace:
            # One VIEW line for the caller to show while the search runs.
            from spectrum_view import view
            with frontend.preserve():
                view(frontend, args.low, args.high)
        locks = None
        if args.spectrum_only or args.streams_only:
            locks = [Carrier(frequency, rate) for frequency, rate in args.known_carrier]
            with frontend.preserve():
                enriched = []
                for index, (frequency, rate) in enumerate(args.probe_carrier, 1):
                    if not args.low <= frequency <= args.high or not args.minimum <= rate <= args.maximum:
                        continue
                    progress("streams", frequency, index, len(args.probe_carrier))
                    frontend.tune(frequency, 40, fine=True)
                    lock = frontend.lock_rate(rate, time.monotonic() + (VERY_LOW_LOCK_SECONDS if rate < VERY_LOW_RATE else 2))
                    if (lock is None or not lock.multistream or abs(lock.rate - rate) > max(3, rate // 100)
                            or abs(lock.afc) > max(80, rate // 4)):
                        continue
                    streams = stream_table(frontend, True, lock)
                    if streams:
                        carrier = Carrier(frequency, rate, 9, lock.constellation, lock.fec,
                                          lock.pilot, lock.rolloff, streams)
                        enriched.append(carrier)
                        if args.reserved:
                            report("LOCK")(carrier)
                captured = None
                if narrow and args.spectrum_only:
                    captured = narrow(frontend, args.low, args.high, args.minimum, args.maximum, locks,
                                      report("LOCK"), progress)
                if assist:
                    assist(frontend, args.low, args.high, args.minimum, args.maximum, locks, [], report("LOCK"),
                           **({'captured': captured} if captured is not None else {}))
            locks = enriched + locks[len(args.known_carrier):]
        elif args.feed_search and args.minimum >= 1000 and not assist:
            from spectrum_assist import quick_search
            with frontend.preserve():
                locks = quick_search(frontend, args.low, args.high, args.minimum, args.maximum, report("LOCK"), progress)
        if locks is None:
            locks = run(frontend, args.low, args.high, args.minimum, args.maximum, args.recover, start,
                        report("LOCK"), report("ESTIMATE"), report("UNVERIFIED"), assist, progress if args.reserved else None,
                        narrow, wide)
    if args.reserved:
        print(json.dumps([vars(lock) for lock in locks]), flush=True)
