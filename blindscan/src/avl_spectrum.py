"""Measure a continuous satellite spectrum for display (Availink AVL62X1).

The demodulator firmware computes a power spectrum at the start of every blind
scan step. With capture_psd set it stops there, raises psd_ready and waits
until the flag is cleared. This worker starts such a step for each window,
reads the spectrum and halts the step before the carrier search begins.

Only what the demodulator measured is printed. A window that fails twice, a
buffer the firmware did not write, a gap between windows or neighbors that
keep disagreeing end the measurement without a VIEW line."""
import argparse
from contextlib import ExitStack
import ctypes
from dataclasses import dataclass
import fcntl
import json
from math import ceil, floor, log10
import os
from pathlib import Path
import signal
import struct
import time

try:
    from .candidate_scan import (MAX_IF, MIN_IF, UNAVAILABLE, I2CMessage, I2CTransfer, frontend_thread_running,
                                 open_device, select_switch)
except ImportError:  # run as the tuner worker
    from candidate_scan import (MAX_IF, MIN_IF, UNAVAILABLE, I2CMessage, I2CTransfer, frontend_thread_running,
                                open_device, select_switch)

RESOLUTION = "29.4 kHz points"
FINE = False  # there is one resolution, so no separate measurement for a narrow view

FAMILY = 0x62615ca8  # AVL62X1, register 0x40000
READY = 0x5aa57ff7   # the firmware runs
POINTS = 4096
HALF = POINTS // 2
SHAPE_SPACING = 50   # points between the entries of Board.shape
KEEP = 1190          # points used each side of the center: 35 MHz, inside the tuner filter
OVERLAP = 8000       # kHz shared by neighboring windows to match their gain
CAPTURE_SECONDS = 3  # a capture takes 0.27 seconds
# Hundredths of a dB, median and mean difference over an overlap. On 97W the
# overlaps of good windows stayed below 80 and 130. 114 of 142 overlaps shifted by
# 27 MHz exceed one of these limits: a second check, not a proof.
DISAGREEMENT, MEAN_DISAGREEMENT = 110, 180
REPEATS = 8  # a carrier that comes and goes in an overlap needs a few attempts to be the same in both windows
MARKER = 0xa5c35a3c  # written to the buffer first; still there means nothing was measured
MARKED = (0, 1024, HALF, 3072, POINTS - 1)

# Firmware registers, big-endian
COMMAND = 0x200              # 16 bit, 0 when idle
SAMPLE_RATE = 0x808          # 32 bit, Hz
NOMINAL_OFFSET = 0x818       # 32 bit, Hz
CAPTURE = 0x853              # 8 bit
SEARCH_RANGE = 0x855         # 8 bit, percent
FILTER_RATIO = 0x856         # 16 bit, filter width / sample rate in 2^-15
MINIMUM_RATE = 0x85a         # 16 bit, ksym/s
SCRAMBLING = 0x85c           # 32 bit
CENTER = 0x860               # 32 bit, Hz
PSD_READY = 0x450            # 8 bit
BUFFER = 0x218000            # POINTS linear power values of 32 bit
GATE = 0x11801c              # 32 bit, tuner behind the demodulator: 7 open, 6 closed
HALT, BLIND_SCAN = 3, 9


class Disagreement(RuntimeError):
    """The window at this place in frequency order does not fit the one before."""

    def __init__(self, index):
        super().__init__('Neighboring windows do not agree. Is another receiver moving the dish?')
        self.index = index


@dataclass(frozen=True)
class Board:
    """What differs between receivers. Each entry was measured on the receiver."""
    buses: tuple   # I2C bus per frontend
    demod: int
    tuner: int
    kind: str      # tuner type: AV2018 or RDA5815M
    raises: bool   # the driver can raise the LNB voltage
    shape: tuple   # hundredths of a dB a window reads high every SHAPE_SPACING points from its center


BOARDS = {
    # 70 windows at irregular spacings, noise and carriers. The two sides
    # differ by less than 0.02 dB after removing the tilt that joining
    # windows cannot tell from a gain step. No reading at a fixed place in the
    # window stood out by more than 0.13 dB.
    'osmio4k': Board((2,), 0x14, 0x62, 'AV2018', False,
        (0, -5, -17, -30, -46, -61, -78, -94, -112, -129, -143, -159, -175, -192, -211, -231, -254, -277, -300,
         -320, -337, -352, -361, -369, -382)),
    # Octagon SF8008 with AVL62X1 inputs. 82 windows of receiver noise at
    # irregular spacings on input B, sides equal within 0.03 dB. Input A has
    # the same demodulator and tuner; its shape was not measured by itself.
    'sf8008': Board((2, 1), 0x15, 0x0c, 'RDA5815M', False,
        (0, -1, -1, 1, 5, 10, 17, 24, 33, 42, 51, 60, 69, 79, 86, 93, 97, 102, 104, 105, 105, 102, 97, 88, 75)),
}


def board():
    try:
        return BOARDS.get(Path('/proc/stb/info/boxtype').read_text().strip())
    except OSError:
        return None


def capable(tunername, slot):
    """Whether this input is one the worker was measured with."""
    entry = board()
    return entry is not None and 'AVL62' in tunername and 0 <= slot < len(entry.buses)


def ignores_raised_voltage():
    entry = board()
    return entry is not None and not entry.raises


def measured_module():
    return board() is not None


class Frontend:
    def __init__(self, stack, horizontal, slot=0, tone=False, switch_steps=()):
        self.board = entry = board()
        if entry is None or not 0 <= slot < len(entry.buses):
            raise RuntimeError('No measured Availink input')
        if Path(f'/proc/{os.getppid()}/comm').read_text().strip() != 'enigma2':
            raise RuntimeError('The tuner must be handed over by Enigma2')
        for _ in range(60):
            if not frontend_thread_running(slot):
                break
            time.sleep(.05)
        else:
            raise RuntimeError('Previous DVB tuning thread is still active')
        fe = open_device(stack, f'/dev/dvb/adapter0/frontend{slot}')
        fcntl.ioctl(fe, 0x6f51, 1)  # FE_SET_FRONTEND_TUNE_MODE, FE_TUNE_MODE_ONESHOT
        # The idle DVB frontend keeps the LNB supply. It is never tuned here.
        select_switch(fe, switch_steps, horizontal)
        fcntl.ioctl(fe, 0x6f43, 1 if horizontal else 0)
        fcntl.ioctl(fe, 0x6f42, 0 if tone else 1)
        time.sleep(.4)
        self.bus = open_device(stack, f'/dev/i2c-{entry.buses[slot]}')
        if self.word(0x40000) != FAMILY or self.word(0xa0) != READY:
            raise RuntimeError('The demodulator did not answer as an AVL62X1')
        self.rate = self.word(SAMPLE_RATE)
        if not 100000000 <= self.rate <= 140000000:
            raise RuntimeError(f'Unexpected sample rate {self.rate}')
        self.spacing = self.rate / POINTS / 1000  # kHz

    # I2C

    def transfer(self, address, data, length=0):
        out = (ctypes.c_uint8 * len(data))(*data)
        messages = [I2CMessage(address, 0, len(data), ctypes.addressof(out))]
        if length:
            reply = (ctypes.c_uint8 * length)()
            messages.append(I2CMessage(address, 1, length, ctypes.addressof(reply)))
        block = (I2CMessage * len(messages))(*messages)
        if fcntl.ioctl(self.bus, 0x0707, I2CTransfer(block, len(messages))) != len(messages):  # I2C_RDWR
            raise OSError('Incomplete I2C transfer')
        return bytes(reply) if length else b''

    def read(self, offset, length):
        return self.transfer(self.board.demod, offset.to_bytes(3, 'big'), length)

    def write(self, offset, value, length):
        self.transfer(self.board.demod, offset.to_bytes(3, 'big') + value.to_bytes(length, 'big'))

    def word(self, offset):
        return int.from_bytes(self.read(offset, 4), 'big')

    # demodulator

    def idle(self, seconds=.6):
        deadline = time.monotonic() + seconds
        while int.from_bytes(self.read(COMMAND, 2), 'big'):
            if time.monotonic() > deadline:
                raise TimeoutError('The demodulator does not take commands')
            time.sleep(.01)

    def command(self, code):
        self.idle()
        self.write(COMMAND, code, 2)
        self.idle()

    def release(self):
        """Let a waiting capture go and stop the step. The firmware takes no
        command while it waits, so the flags come first."""
        self.write(CAPTURE, 0, 1)
        self.write(PSD_READY, 0, 1)
        self.command(HALT)

    def preserve(self, stack):
        for offset, length in ((NOMINAL_OFFSET, 4), (SEARCH_RANGE, 1), (FILTER_RATIO, 2), (MINIMUM_RATE, 2),
                               (SCRAMBLING, 4), (CENTER, 4)):
            stack.callback(self.write, offset, int.from_bytes(self.read(offset, length), 'big'), length)
        stack.callback(self.release)

    # tuner

    def tune(self, center):
        """Tune to center kHz with the widest filter. The driver sets the tuner
        up again at its next tune."""
        def write(*data):
            self.transfer(self.board.tuner, bytes(data))
        try:
            for _ in range(3):  # as the driver does
                self.write(GATE, 7, 4)
            if self.board.kind == 'AV2018':  # av201x_set_params() for a blind scan, 27 MHz reference
                pll = round(center * (1 << 17) / 27000)
                # The fraction is signed: from one half on it counts down from the
                # next integer. Both must come from the same rounded value, or the
                # tuner lands 27 MHz off.
                write(0, pll + (1 << 16) >> 17, pll >> 9 & 255, pll >> 1 & 255, (pll << 7 & 0x80) | 0x54)
                time.sleep(.02)
                write(5, round(40000 * 127 / 21100))
                write(0x25, 5)
                write(0x0c, 0x96)
                time.sleep(.02)
                locked = self.transfer(self.board.tuner, b'\x0b', 1)[0] & 1
            elif self.board.kind == 'RDA5815M':  # as RDA5815M_Set() in hi-dvb.ko, 27 MHz reference
                write(4, 0xc1)
                write(0x2b, 0x95)
                for register, value in enumerate(round(center * (1 << 21) / 27000).to_bytes(4, 'big'), 7):
                    write(register, value)
                write(11, 0x40 | 40)
                write(4, 0xc3)
                write(0x2b, 0x97)
                time.sleep(.02)
                locked = True  # the tuner gives no lock status that is known to be right
            else:
                raise RuntimeError(f'Unknown tuner {self.board.kind}')
        finally:
            for _ in range(3):
                self.write(GATE, 6, 4)
        if not locked:
            raise RuntimeError(f'The tuner did not lock at {center} kHz')
        time.sleep(.1)

    def capture(self, center):
        """Measured power around center kHz in hundredths of a dB, POINTS values."""
        self.tune(center)
        self.write(PSD_READY, 0, 1)
        for point in MARKED:
            self.write(BUFFER + 4 * point, MARKER, 4)
        self.write(NOMINAL_OFFSET, 0, 4)
        self.write(SCRAMBLING, 0x800000, 4)
        self.write(FILTER_RATIO, (2 * 40000 << 15) // (self.rate // 1000), 2)
        self.write(SEARCH_RANGE, 90, 1)
        self.write(MINIMUM_RATE, 1000, 2)
        self.write(CENTER, center * 1000, 4)
        self.write(CAPTURE, 1, 1)
        try:
            self.command(BLIND_SCAN)
            deadline = time.monotonic() + CAPTURE_SECONDS
            while self.read(PSD_READY, 1)[0] != 1:
                if time.monotonic() > deadline:
                    raise TimeoutError(f'No spectrum at {center} kHz')
                time.sleep(.01)
            data = b''.join(self.read(BUFFER + offset, 256) for offset in range(0, 4 * POINTS, 256))
        finally:
            self.release()
        power = struct.unpack(f'>{POINTS}I', data)
        if any(power[point] == MARKER for point in MARKED) or max(power) == min(power):
            raise RuntimeError(f'The demodulator did not write a spectrum at {center} kHz')
        # A reading of 0 is below one unit of the scale.
        return [round(1000 * log10(max(value, .5))) for value in power]


def centers(low, high, spacing):
    """Tuner centers in kHz whose used parts cover low to high."""
    reach = floor(KEEP * spacing) - 100
    if high - low <= 2 * reach:
        return [round((low + high) / 2)]
    count = ceil((high - low - 2 * reach) / (2 * reach - OVERLAP)) + 1
    first, last = low + reach, high - reach
    return [round(first + index * (last - first) / (count - 1)) for index in range(count)]


def shape_at(offset, shape):
    position = abs(offset) / SHAPE_SPACING
    index = min(len(shape) - 2, int(position))
    return shape[index] + (shape[index + 1] - shape[index]) * (position - index)


def median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def compose(windows, low, high, spacing, shape):
    """Join (center kHz, levels) windows into one trace in hundredths of a dB above its lowest point.

    The filter shape is taken off each window and its gain matched where it
    overlaps the one before. Every point is a reading of the window whose
    center is nearest. None when some point of the range was not measured.
    Disagreement when two windows show a different sky where they overlap: a
    mistuned window, or a dish or polarisation that changed meanwhile."""
    power, distance = {}, {}
    for index, (center, levels) in enumerate(sorted(windows)):
        window = {}
        for offset in range(-KEEP, KEEP + 1):
            window[round(center / spacing) + offset] = levels[HALF + offset] - shape_at(offset, shape)
        differences = [power[point] - level for point, level in window.items() if point in power]
        if power and not differences:
            return None
        gain = median(differences) if differences else 0
        apart = [abs(value - gain) for value in differences]
        if apart and (median(apart) > DISAGREEMENT or sum(apart) / len(apart) > MEAN_DISAGREEMENT):
            raise Disagreement(index)
        middle = round(center / spacing)
        for point, level in window.items():
            if abs(point - middle) < distance.get(point, POINTS):
                power[point], distance[point] = level + gain, abs(point - middle)
    points = range(ceil(low / spacing), floor(high / spacing) + 1)
    if not points or any(point not in power for point in points):
        return None
    lowest = min(power[point] for point in points)
    return dict(first=round(points[0] * spacing, 3), step=round(spacing, 6),
                levels=[round(power[point] - lowest) for point in points])


def sweep(frontend, low, high):
    order = centers(low, high, frontend.spacing)
    def capture(center):
        try:
            return center, frontend.capture(center)
        except (RuntimeError, OSError):
            return center, frontend.capture(center)
    windows = []
    for index, center in enumerate(order, 1):
        print('SPECTRUM capture', index, len(order), flush=True)
        windows.append(capture(center))
    for repeat in range(REPEATS + 1):
        try:
            return compose(windows, low, high, frontend.spacing, frontend.board.shape)
        except Disagreement as error:
            # A carrier that switches on and off is not the same in both
            # windows (11940 V on 99W does). Measure the two again: the trace
            # is still made of readings that agree.
            if repeat == REPEATS:
                raise
            print('SPECTRUM_REPEAT', order[error.index], flush=True)
            for place in (error.index - 1, error.index):
                windows[place] = capture(order[place])


def view(frontend, low, high, repeat=False):
    low, high = max(MIN_IF, low), min(MAX_IF, high)
    while True:
        trace = sweep(frontend, low, high)
        if trace is None:
            print('The windows do not cover the whole range', flush=True)
            return False
        print('VIEW', json.dumps(trace, separators=(',', ':')), flush=True)
        if not repeat:
            return True


def main():
    parser = argparse.ArgumentParser()
    for name in ('low', 'high', 'minimum', 'maximum'):  # as the Si2166D worker takes them; no rates needed here
        parser.add_argument(name, type=int)
    parser.add_argument('--slot', type=int, default=0)
    parser.add_argument('--switch-steps', type=json.loads, default=[])
    for name in ('reserved', 'spectrum-view', 'repeat', 'tone', 'horizontal'):
        parser.add_argument('--' + name, action='store_true')
    args = parser.parse_args()
    if not MIN_IF <= args.low < args.high <= MAX_IF:
        parser.error('Unsupported IF range')

    def interrupted(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    with ExitStack() as stack:
        try:
            frontend = Frontend(stack, args.horizontal, args.slot, args.tone, args.switch_steps)
            frontend.preserve(stack)
        except (RuntimeError, OSError, ValueError) as error:
            print(error, flush=True)
            raise SystemExit(UNAVAILABLE)
        try:
            done = view(frontend, args.low, args.high, args.repeat)
        except (RuntimeError, OSError) as error:
            print(error, flush=True)
            done = False
    raise SystemExit(0 if done else 1)


if __name__ == '__main__':
    main()
