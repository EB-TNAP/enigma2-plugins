"""Measure one continuous satellite spectrum for display (Si2166D)."""
import json
import time
from math import ceil, floor

from candidate_scan import MAX_IF, MIN_IF
from spectrum_assist import (FFT_HALF, FINE_BIAS, FINE_HALF, FINE_SPACING, FINE_SPAN, FINE_TIMING, STEP, STRIDE,
                             fft_timing, fine_scale, stitch, window_starts)


# The demodulator reports logarithmic power. Eleven locked carriers on 101W,
# 447 to 32722 ksym/s with 8.75 to 16.5 dB signal-to-noise ratio, stood 300
# to 416 raw units per dB above their noise floor, median 392. The slope of
# their band edges fits 410 to 540.
UNITS_PER_DB = 400
# Every window reads high towards its edges, by an amount that depends on the
# tuner: Hardware.shape in candidate_scan. Median of 35 to 40 windows of
# receiver noise, in raw units, every 50 bins from the center to 600 bins
# away. The two sides are averaged: joining windows cannot tell a slope across
# the window from a gain step, so a one-sided value would tilt the whole trace.
SHAPE_SPACING = 50
SHAPE = (-1, -65, -42, 4, 57, 118, 220, 309, 311, 378, 502, 724, 1051)  # Dream One
# Windows are 48 MHz apart. 30 MHz each side of the center leaves 12 MHz of
# overlap to match the gain the demodulator chose for each window.
KEEP = 576  # bins each side of the center
OFFSET = FFT_HALF - STRIDE // 2  # first center 24 MHz above the start
# The firmware smooths its spectrum over a fixed number of bins: nothing
# narrower than five or six bins survives. With the 52 kHz bins above, two
# locked 148 ksym/s carriers stood 1 and 4 dB above the floor. With the 32.5
# kHz bins of the low timing setting both stood 10.5 dB above it.
# 81 fine windows 5 MHz apart on 101W, in the same raw units: flat within 50
# units to 400 bins from the center, 2000 high at the edge. Carriers of 1042
# to 3850 ksym/s stood within 0.5 dB of their height in the 52 kHz spectrum.
# 61 fine windows on the SF8008 gave the same shape to within 40 units.
FINE_STEP = FINE_SPACING / 1000  # kHz
FINE_SHAPE = (0, 2, -7, -15, -6, -16, -17, -41, -47, 193, 821, 1492, 1908, 2072)
FINE_KEEP = 400  # bins: 13 MHz each side of the center
FINE_REACH = 13000  # kHz
FINE_STRIDE = 20000  # kHz between centers: 6 MHz of overlap


def shape_at(offset, shape=SHAPE):
    """Raw units the window reads high at this many bins from its center."""
    position = abs(offset) / SHAPE_SPACING
    index = min(len(shape) - 2, int(position))
    return shape[index] + (shape[index + 1] - shape[index]) * (position - index)


def flatten(snapshot, lower=False, upper=False, keep=KEEP, shape=SHAPE):
    """Remove the window shape and keep the part near the tuner center.

    The outermost windows keep their outer side: no other window covers it."""
    raw = snapshot['raw_power']
    spacing = snapshot['bin_spacing_hz']
    center = round((snapshot['center_if_hz'] - snapshot['first_if_hz']) / spacing)
    begin = 0 if lower else max(0, center - keep)
    end = len(raw) if upper else min(len(raw), center + keep + 1)
    levels = [raw[i] - shape_at(i - center, shape) for i in range(begin, end)]
    return dict(snapshot, first_if_hz=snapshot['first_if_hz'] + begin * spacing, raw_power=levels)


def compose(snapshots, low, high, fine=False, shape=SHAPE):
    """Join windows into one trace in hundredths of a dB above its lowest point.

    shape is the receiver's 52 kHz window shape; fine windows have their own."""
    grid, keep, shape = (FINE_STEP, FINE_KEEP, FINE_SHAPE) if fine else (STEP, KEEP, shape)
    order = sorted(snapshots, key=lambda snapshot: snapshot['center_if_hz'])
    band = stitch([flatten(snapshot, snapshot is order[0], snapshot is order[-1], keep, shape) for snapshot in order], grid)
    first, last = ceil(low / grid), floor(high / grid)
    points = [i for i in band if first <= i <= last]
    if not points:
        return None
    first, last = min(points), max(points)
    if any(i not in band for i in range(first, last + 1)):
        return None  # a gap between windows is not filled with invented levels
    levels = [band[i] for i in range(first, last + 1)]
    floor_level = min(levels)
    # Six locked carriers of 148 to 3850 ksym/s read 76 to 101 kHz low in
    # the fine spectrum and two read 1 kHz low and 46 kHz high. Add the
    # allowance the narrow carrier search already uses.
    return dict(first=round(first * grid + FINE_BIAS, 3) if fine else first * grid, step=grid,
                levels=[round((level - floor_level) * 100 / UNITS_PER_DB) for level in levels])


def fine_centers(low, high):
    """Tuner centers whose flat parts cover low to high, spread about the middle."""
    count = max(1, ceil((high - low - 2 * FINE_REACH - 500) / FINE_STRIDE) + 1)  # the kept part is 12 kHz wider
    middle = (low + high) / 2
    centers = (round(middle + (index - (count - 1) / 2) * FINE_STRIDE) for index in range(count))
    return list(dict.fromkeys(max(MIN_IF + FINE_HALF, min(MAX_IF - FINE_SPAN + FINE_HALF, center)) for center in centers))


def sweep(frontend, low, high, fine=False):
    starts = [center - FINE_HALF for center in fine_centers(low, high)] if fine else window_starts(low, high, OFFSET)
    spectra = []
    for index, start in enumerate(starts, 1):
        print('SPECTRUM capture', index, len(starts), flush=True)
        before = len(spectra)
        frontend.seek(start, start + (FINE_SPAN if fine else 80000), 100, 1000, time.monotonic() + 20, spectrum=spectra.append)
        if len(spectra) == before:
            return None
    return [fine_scale(spectrum) for spectrum in spectra] if fine else spectra


def view(frontend, low, high, repeat=False, fine=False):
    """Print one VIEW line per measured trace. Returns the number printed.

    fine measures low to high alone with the 32.5 kHz bins."""
    low, high = max(MIN_IF, low), min(MAX_IF, high)
    count = 0
    shape = getattr(getattr(frontend, 'hardware', None), 'shape', SHAPE)
    with fft_timing(frontend, FINE_TIMING if fine else 20000):
        while True:
            spectra = sweep(frontend, low, high, fine)
            trace = compose(spectra, low, high, fine, shape) if spectra else None
            if trace is None:
                print('SPECTRUM_UNAVAILABLE', low, flush=True)
                return count
            print('VIEW', json.dumps(trace, separators=(',', ':')), flush=True)
            count += 1
            if not repeat:
                return count
