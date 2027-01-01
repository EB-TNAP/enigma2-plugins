"""Find repeatable satellite spectrum peaks and verify them on the tuner."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from math import ceil, floor
import time

from candidate_scan import Carrier, consistent, DD_MODE, DD_RESTART, forced_mode, DVBS_SYMBOL_RATE, DVBS2_SYMBOL_RATE, MAX_IF, MIN_IF, SCAN_ANALYSIS_BW, remember, stream_table
from candidate_scan import VERY_LOW_LOCK_SECONDS, VERY_LOW_RATE


STEP = 52  # kHz, the Si2183 FFT bin spacing rounded for the common IF grid
STRIDE = 48000  # kHz between overlapping 70 MHz spectra
FFT_HALF = 35200  # measured offset from seek start to the first FFT center, kHz
DVBS_AFC_RANGE, DVBS2_AFC_RANGE = 0x1502, 0x1402
NARROW_WIDTH = 1600  # kHz; narrower peaks get a firmware seek of their own
# Locked 291 and 1000 ksym/s carriers measured 144 and 148 kHz above their
# crests in this spectrum. Wider carriers were 80 kHz above on average.
NARROW_BIAS = 120  # kHz
COVER_BIAS = 100  # kHz
NARROW_PER_REGION = 16
# Seeks at unlockable peaks ended by themselves within 0.3 to 12 seconds.
# Two that ran for 30 seconds did not lock either.
NARROW_SEEK_SECONDS = 10
# The timing setting left by the previous tune changes the firmware analysis.
# From 20 Msym/s an isolated 291 ksym/s carrier locked and a 290 ksym/s
# carrier beside a second signal never did in five seeks. From 300 or 500
# ksym/s the second one locked in four of five seeks, each within 5.1 seconds.
# A seek ends at the first lock on its peak and passes over the carriers
# below it first, at up to 6 seconds each. From 400 kHz below the crest a
# 148 ksym/s carrier locked in 5.3 to 6.0 seconds, alone or beside others,
# and 222, 444 and 447 ksym/s carriers in 2.3 to 3.8 seconds. From 1000 kHz
# below, the 444 ksym/s carrier with two carriers under it never locked in
# 12 seconds.
NARROW_REFERENCES = ((20000, NARROW_SEEK_SECONDS), (300, 7))  # ksym/s, seek seconds
NARROW_SECOND_TURNS = 3  # peaks
NARROW_START = 400  # kHz below the crest, for the low timing setting
NARROW_NEIGHBOR = 200  # kHz; nearest seek start above a locked carrier below the peak
# From a timing setting of 700 ksym/s or less the firmware FFT runs at
# 66.625 MHz: 32.5 kHz bins over 44 MHz. A 148 ksym/s carrier that stood 500
# above the floor in the 52 kHz spectrum stood 4600 above it here, and two
# more 148 ksym/s carriers appeared that the 52 kHz spectrum did not show.
FINE_TIMING = 300  # ksym/s
FINE_SPACING = 66625000 / 2048  # Hz
FINE_STEP = 33  # kHz
FINE_HALF = 22000  # measured offset from seek start to the first FFT center, kHz
FINE_STRIDE = 30000  # kHz between overlapping 44 MHz spectra
FINE_SPAN = 46000  # kHz of seek range that returns one fine spectrum
# Six locked carriers of 148 to 447 ksym/s measured 31 to 64 kHz above
# their crests in the fine spectrum.
FINE_BIAS = 55  # kHz
# Carriers that locked stood 1500 to 5500 above their base. Ripple on the
# top of a wide carrier stayed below 1000.
FINE_PROMINENCE = 1000
# A peak can be two signals side by side. On 97W a 320 ksym/s carrier stands
# 460 kHz above a steady signal that never locks, and the two read as one
# peak 700 kHz wide with its center between them. A seek locks the first
# carrier whose center is above its start: started at the center or above,
# neither that carrier nor a 149 ksym/s one ever locked. Started below both
# signals the firmware often stays on the lower one until the time is up.
# Either way a seek at this peak finds the carrier in about half the tries,
# with nothing in the spectrum to tell a good try from a bad one, and when
# it does the lock comes within 3.2 seconds. Where the highest point of a
# peak is well to one side, a seek that starts just below that point is
# tried first and, if nothing locked, once more at the end.
CREST_ASIDE = 100  # kHz from the center of the peak, or a fifth of its width
CREST_START = 110  # kHz below the carrier center expected at the crest
CREST_SEEK_SECONDS = 7


# A wide carrier with a small roll-off can be left without a usable rate.
# On 93.2W, 4080 V carries 34286 ksym/s 16APSK 5/6 with pilots and roll-off
# 0.05. The sweep reported 22475 and 18407 ksym/s for it, and a normal tune
# locked only at the exact rate: 34000 and 34500 found nothing in 30 seconds.
# Its peak read 35126 kHz wide, 2.4% above the rate. Rate steps from the
# width reach the header lock, and the tune at the rate measured there gets
# the time this carrier needs, 0.6 to 6 seconds against 0.6 for its neighbors.
WIDE_PEAK = 10000   # kHz
WIDE_ROLLOFF = 1.02  # peak width over symbol rate at the smallest roll-off
WIDE_AROUND = 45000  # kHz of spectrum either side of a wide estimate


@dataclass(frozen=True)
class Peak:
    frequency: int
    width: int
    strength: float


@dataclass
class Captured:
    profiles: list  # peaks per pass
    passes: list    # spectra per pass
    checked: list = field(default_factory=list)  # peaks that had a firmware seek
    fine: list = None  # repeatable fine-spectrum peaks, when a fine capture ran


def median(values):
    # The statistics module is not part of every receiver image.
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def window_starts(low, high, offset, half=FFT_HALF, stride=STRIDE, seek_span=80000):
    # Keep both passes staggered, including scans narrower than one FFT.
    # A window may straddle an endpoint, but do not schedule extra centers
    # beyond it. At the physical tuner limits use the nearest available FFT.
    span = high - low
    first = low + min(span, half) * (half - offset) // half
    centers = list(range(first, high + 1, stride))
    if high - centers[-1] > half - 100:  # allow for PLL and FFT bin rounding
        centers.append(high - offset)
    margin = min(100, span // 2)
    starts = (max(low + margin, min(high - margin, center)) - half for center in centers)
    return list(dict.fromkeys(max(MIN_IF, min(MAX_IF - seek_span, start)) for start in starts))


def stitch(snapshots, grid=STEP):
    # Match gain in the overlap before joining windows. Use the reading nearer
    # the PLL center where the filter response is flatter.
    power, distance = {}, {}
    for snap in snapshots:
        first = snap['first_if_hz'] / 1000
        step = snap['bin_spacing_hz'] / 1000
        center = snap['center_if_hz'] / 1000
        raw = snap['raw_power']
        window = {}
        for i in range(round(first / grid) + 1, round((first + (len(raw) - 1) * step) / grid)):
            window[i] = raw[round((i * grid - first) / step)]
        differences = [power[i] - level for i, level in window.items() if i in power]
        offset = median(differences) if differences else 0
        for i, level in window.items():
            delta = abs(i * grid - center)
            if delta < distance.get(i, float('inf')):
                power[i] = level + offset
                distance[i] = delta
    return power


def ridges(profile, prominence, grid=STEP):
    # A rise, a fall and another rise delimit a crest, including shoulders on
    # a shared base. Its half-prominence width gives a first SR hypothesis.
    if len(profile) < 5:
        return []
    first, last = min(profile), max(profile)
    if last - first + 1 != len(profile):
        raise ValueError('Gap between spectrum windows')
    data = [profile[i] for i in range(first, last + 1)]
    smooth = [(a + 2 * b + c) / 4 for a, b, c in zip(data, data[1:], data[2:])]
    floor = top = 0
    rising = False
    turns = []
    for i, value in enumerate(smooth):
        if rising:
            if value > smooth[top]:
                top = i
            elif smooth[top] - value >= prominence:
                turns.append(top)
                floor, rising = i, False
        else:
            if value < smooth[floor]:
                floor = i
            elif value - smooth[floor] >= prominence:
                turns.append(floor)
                top, rising = i, True
    if not rising:
        turns.append(floor)
    peaks = []
    for left, crest, right in zip(turns[0::2], turns[1::2], turns[2::2]):
        baseline = max(smooth[left], smooth[right])
        height = smooth[crest] - baseline
        half = baseline + height / 2
        lo = hi = crest
        while lo > left and smooth[lo - 1] >= half:
            lo -= 1
        while hi < right and smooth[hi + 1] >= half:
            hi += 1
        peaks.append(Peak(round((first + 1 + (lo + hi) / 2) * grid),
                          (hi - lo + 1) * grid, height))
    return peaks


def peaks_for_pass(snapshots):
    profile = stitch(snapshots)
    # The lower threshold separates close SCPC shoulders. A second, higher
    # prominence follows wide plateaux across minor ripples on their tops.
    if not profile:
        return []
    # Smooth about one MHz for wide signals. Ripples across their flat tops
    # can otherwise split the same carrier differently between captures.
    first, last = min(profile), max(profile)
    smoothed = {}
    running = 0
    for i in range(first, last + 1):
        running += profile[i]
        if i >= first + 21:
            running -= profile[i - 21]
        if i >= first + 20:
            smoothed[i - 10] = running / 21
    broad = [p for p in ridges(smoothed, 1500) if p.width >= 3000]
    return ridges(profile, 450) + ridges(profile, 1800) + broad


def compatible(a, b):
    return (abs(a.frequency - b.frequency) <= max(2 * STEP, min(a.width, b.width) // 4)
            and max(a.width, b.width) <= 2 * min(a.width, b.width) + STEP)


def repeatable(first, second, low, high, minimum, maximum):
    peaks = []
    for a in first:
        matches = [b for b in second if compatible(a, b)]
        if not matches:
            continue
        b = min(matches, key=lambda b: abs(b.frequency - a.frequency) + abs(b.width - a.width) / 2)
        peak = Peak((a.frequency + b.frequency) // 2, (a.width + b.width) // 2,
                    min(a.strength, b.strength))
        if (low <= peak.frequency <= high and peak.width * 2 + 2 * STEP >= minimum
                and peak.width <= 2 * maximum + 2 * STEP):
            peaks.append(peak)
    distinct = []
    for peak in sorted(peaks, key=lambda p: p.strength, reverse=True):
        if not any(compatible(peak, p) for p in distinct):
            distinct.append(peak)
    return distinct


def measured_rates(peak, locks, attempts, minimum, maximum, exact=False):
    # Related SCPC encoders often share a clock. Try measured rates and
    # low-order ratios as well as coarse FFT and firmware timing estimates.
    estimate = peak.width / 1.2
    recent = [a.carrier.rate for a in attempts
              if abs(a.carrier.frequency - peak.frequency) <= max(200, peak.width // 4)]
    related = [round(c.rate * ratio) for c in locks if c.rate <= 2000
               for ratio in (.25, 1/3, .5, 2/3, .75, 1, 4/3, 1.5, 2)]
    # Half-prominence understates the occupied bandwidth of a shoulder.
    # These are measured SCPC rates, not satellite positions or services.
    # A trial always needs two data locks at the observed peak.
    if peak.width < 1000:
        target = peak.width * 1.3
        by_distance = lambda r: (abs(r - target), r)
        measured = sorted((148, 296, 444, 447, 593), key=by_distance)
        timing = sorted(set(related), key=by_distance)
        seeds = measured[:2] + sorted(recent, key=by_distance)[:2] + timing[:2] + measured[2:] + timing[2:]
        if peak.width <= 3 * STEP and minimum <= round(peak.width * 1.3):
            # At 100 ksym/s the FFT has only two or three bins across a
            # carrier. Give the scan floor and nearby firmware estimates a
            # trial before nominal rates from other SCPC signals.
            seeds[:0] = sorted(recent, key=by_distance)[:1] + [minimum]
    else:
        quantum = 1000 if estimate >= 8000 else 100
        seeds = [round(estimate / quantum) * quantum]
        seeds.extend(sorted(recent, key=lambda r: abs(r - estimate)))
    if exact:
        # A normal tune locked only within 0.6% of the symbol rate at 291,
        # 1000 and 10589 ksym/s DVB-S and within 0.3% at 2390 ksym/s DVB-S2.
        # After a firmware seek at this peak, keep rates measured on a lock.
        seeds = measured[:2] + timing[:2] + measured[2:] + timing[2:] if peak.width < 1000 else []
    # A narrow user-selected rate interval is also a useful acquisition hint.
    if maximum - minimum < max(20, estimate / 10):
        seeds.insert(0, round((minimum + maximum) / 2))
    if not exact:
        seeds.extend(round(peak.width * scale) for scale in (1/1.2, 1, .67, 1.2, .55))
    trials = []
    for rate in seeds:
        if (minimum <= rate <= maximum and peak.width * .4 - STEP <= rate <= peak.width * 2 + STEP
                and rate not in trials):
            trials.append(rate)
    return trials


def confirm_peak(frontend, peak, rate, standard, deadline, low, high, minimum, maximum, quick=False):
    cutoff = max(5, min(40, round(rate * .000675 + 4)))
    tolerance = max(3 * STEP, min(peak.width // 2, rate // 2))
    frontend.tune(peak.frequency, cutoff, fine=True)
    if standard == 8:
        frontend.set_property(DVBS_SYMBOL_RATE, rate)
    lock = frontend.lock_rate(rate, deadline)
    if not lock or lock.standard != standard or abs(lock.afc) > tolerance:
        return None
    center = peak.frequency + lock.afc
    if not low <= center <= high or not minimum <= lock.rate <= maximum:
        return None
    frontend.tune(center, cutoff, fine=True)
    if standard == 8:
        frontend.set_property(DVBS_SYMBOL_RATE, lock.rate)
    dwell = VERY_LOW_LOCK_SECONDS if lock.rate < VERY_LOW_RATE else max(1.2, min(5, 1300 / lock.rate))
    second = frontend.lock_rate(lock.rate, time.monotonic() + dwell)
    if (not second or (second.standard, second.constellation, second.fec) != (standard, lock.constellation, lock.fec)
            or abs(second.rate - lock.rate) > max(2, rate // 1000)
            or abs(second.afc) > min(tolerance, max(35, rate // 12))):
        return None
    center += second.afc
    if low <= center <= high and abs(center - peak.frequency) <= tolerance and minimum <= second.rate <= maximum:
        streams = (stream_table(frontend, second.multistream, seek_seconds=.8) if quick
                   else stream_table(frontend, second.multistream, second))
        return Carrier(center, second.rate, standard, second.constellation, second.fec, second.pilot, second.rolloff,
                       streams, second.multistream)
    return None


def acquire(frontend, peak, rates, low, high, minimum, maximum, quick=False, exact=False):
    with ExitStack() as restore:
        for key in (DD_MODE, DVBS_SYMBOL_RATE, DVBS_AFC_RANGE, DVBS2_AFC_RANGE):
            restore.callback(frontend.set_property, key, frontend.get_property(key))
        # Limit the AFC search to this peak. The default 4 MHz AFC can take a
        # direct tune to an entirely different SCPC carrier.
        allowance = max(200, min(4000, peak.width // 3))
        for key in (DVBS_AFC_RANGE, DVBS2_AFC_RANGE):
            frontend.set_property(key, allowance)
        mode = frontend.get_property(DD_MODE)
        for standard in ((8, 9) if peak.width < 1600 else (9, 8)):
            frontend.set_property(DD_MODE, forced_mode(mode, standard))
            for index, rate in enumerate(rates[:6]):
                dwell = max(.55, min(3.8, 1050 / rate))
                if exact:
                    # A rate the demodulator has measured is worth the wait.
                    # On the SF4008 2390 and 2275 ksym/s took 0.8 and 1.0
                    # seconds to lock, 4998 ksym/s 0.3.
                    dwell = max(.7, min(3.8, 3600 / rate))
                # Bound the cost of a noise peak. Only the best timing
                # hypothesis per standard gets the full acquisition window.
                # With the correct rate, the AFC limit above and an explicit
                # standard, four 291 ksym/s tunes locked in 1.7 to 1.9 seconds.
                # One ksym/s away none locked in 20 seconds. Scale the measured
                # time with the square of the rate and keep the earlier cap.
                if index == 0 and rate < VERY_LOW_RATE:
                    dwell = min(VERY_LOW_LOCK_SECONDS, max(dwell, 360000 / rate ** 2))
                lock = confirm_peak(frontend, peak, rate, standard, time.monotonic() + dwell,
                                    low, high, minimum, maximum, quick)
                if lock:
                    return lock
    return None


def display_window(snapshot, low, high, focus=None):
    """Clip measured IF samples to the requested span and preserve narrow peaks."""
    first = snapshot['first_if_hz'] / 1000
    step = snapshot['bin_spacing_hz'] / 1000
    raw = snapshot['raw_power']
    begin = max(0, ceil((low - first) / step))
    end = min(len(raw), floor((high - first) / step) + 1)
    count = end - begin
    if count < 2:
        return None
    columns = min(928, count)  # Preserve narrow peaks across the full-HD plot.
    levels = [max(raw[begin + i * count // columns:begin + (i + 1) * count // columns])
              for i in range(columns)]
    bottom, top = min(levels), max(levels)
    levels = ([round(100 * (v - bottom) / (top - bottom)) for v in levels]
              if top > bottom else [50] * columns)
    return dict(left=round(first + begin * step), right=round(first + (end - 1) * step),
                levels=levels, focus=focus)


def fine_scale(snapshot):
    # The demodulator reports the FFT center. The reader assumes the bin
    # spacing of the 106.6 MHz clock, so restate the bins for this clock.
    count = len(snapshot['raw_power'])
    return dict(snapshot, bin_spacing_hz=FINE_SPACING,
                first_if_hz=snapshot['center_if_hz'] - count / 2 * FINE_SPACING)


def capture(frontend, low, high, on_trace=None, unavailable='SPECTRUM_UNAVAILABLE', fine=False):
    if fine:
        passes = [window_starts(low, high, offset, FINE_HALF, FINE_STRIDE, FINE_SPAN) for offset in (19000, 6000)]
    else:
        passes = [window_starts(low, high, offset) for offset in (30000, 10000)]
    total = sum(map(len, passes))
    index = 0
    captured = Captured([], [])
    with fft_timing(frontend, FINE_TIMING if fine else 20000):
        for starts in passes:
            spectra = []
            for start in starts:
                index += 1
                print('SPECTRUM capture', index, total, flush=True)
                before = len(spectra)
                frontend.seek(start, start + (FINE_SPAN if fine else 80000), 100, 1000, time.monotonic() + 20,
                              spectrum=spectra.append)
                if len(spectra) == before:
                    print(unavailable, start, flush=True)
                    return None
                if fine:
                    spectra[-1] = fine_scale(spectra[-1])
                if on_trace:
                    frame = display_window(spectra[-1], low, high)
                    if frame:
                        on_trace(frame)
            captured.profiles.append(ridges(stitch(spectra, FINE_STEP), FINE_PROMINENCE, FINE_STEP) if fine
                                     else peaks_for_pass(spectra))
            captured.passes.append(spectra)
    return captured


def wide_peak_lock(frontend, peak, low, high, minimum, maximum):
    rate = round(peak.width / WIDE_ROLLOFF)
    if peak.width < WIDE_PEAK or not minimum <= rate <= maximum:
        return None
    return frontend.recover_centered_s2(Carrier(peak.frequency, rate), low, high, minimum, maximum)


def wide_search(frontend, low, high, minimum, maximum, locks, estimates, on_lock):
    """Measure the spectrum around wide estimates that did not lock and step the rate at its wide peaks."""
    tried, measured = [], []
    for estimate in estimates:
        if (any(consistent(estimate, lock) for lock in locks)
                or any(abs(estimate.frequency - center) <= WIDE_AROUND // 2 for center in measured)):
            continue
        measured.append(estimate.frequency)
        first, last = max(low, estimate.frequency - WIDE_AROUND), min(high, estimate.frequency + WIDE_AROUND)
        captured = capture(frontend, first, last)
        if captured is None:
            return
        for peak in repeatable(*captured.profiles, first, last, minimum, maximum):
            if (peak.width < WIDE_PEAK or peak.strength < 1100 or covered(peak, locks)
                    or any(compatible(peak, other) for other in tried)):
                continue
            tried.append(peak)
            began = time.monotonic()
            lock = wide_peak_lock(frontend, peak, low, high, minimum, maximum)
            print('Wide peak', peak, lock, 'seconds', round(time.monotonic() - began, 1), flush=True)
            if lock and remember(locks, lock) and on_lock:
                on_lock(lock)


def covered(peak, locks, bias=COVER_BIAS):
    # Crests read 80 to 148 kHz below the locked centers. Without that
    # allowance a locked 291 ksym/s carrier was tested again as a new peak.
    return any(abs(peak.frequency + bias - c.frequency) <= max(120, c.rate * .45) for c in locks)


def at_fine_peak(peak, fine):
    # The same crest reads NARROW_BIAS below its carrier in the 52 kHz
    # spectrum and FINE_BIAS below it in the fine spectrum.
    return any(abs(peak.frequency + NARROW_BIAS - seen.frequency - FINE_BIAS) <= max(3 * STEP, peak.width // 2)
               for seen in fine)


def peak_frame(spectra, peak, low, high):
    snapshot = min(spectra, key=lambda s: abs(s['center_if_hz'] / 1000 - peak.frequency))
    span = max(1500, peak.width)
    return display_window(snapshot, max(low, peak.frequency - span), min(high, peak.frequency + span), peak.frequency)


def fine_crest(profiles, peak):
    """The highest point of a peak in the fine spectra, in kHz, or None.

    profiles are the stitched fine spectra of the two passes. The peak's own
    frequency is the middle of its half-height width."""
    crests = []
    half = peak.width // 2 + FINE_STEP
    for profile in profiles:
        span = [i for i in range((peak.frequency - half) // FINE_STEP, (peak.frequency + half) // FINE_STEP + 1)
                if i - 1 in profile and i in profile and i + 1 in profile]
        if not span:
            return None
        level = {i: profile[i - 1] + 2 * profile[i] + profile[i + 1] for i in span}
        # Equally high points, as on a flat top, count as their middle.
        top = [i for i in span if level[i] == max(level.values())]
        crests.append((top[0] + top[-1]) * FINE_STEP // 2)
    return sum(crests) // len(crests) if crests else None


def narrow_search(frontend, low, high, minimum, maximum, locks, on_lock, on_progress=None, on_trace=None):
    """Run one firmware seek at each narrow peak that both fine captures show.

    The firmware measures the symbol rate, which a normal tune needs to
    within about one part in 300. Returns the fine peaks for Spectrum
    Assist, or None when the tuner supplied no spectrum.
    """
    started = time.monotonic()
    captured = capture(frontend, low, high, on_trace, 'NARROW_UNAVAILABLE', fine=True)
    if captured is None:
        return None
    fine = repeatable(*captured.profiles, low, high, minimum, maximum)  # strongest first
    profiles = [stitch(spectra, FINE_STEP) for spectra in captured.passes]
    queue = []
    counts = {}
    for peak in fine:
        region = (peak.frequency - low) // 40000
        if (peak.width >= NARROW_WIDTH or covered(peak, locks, FINE_BIAS)
                or counts.get(region, 0) >= NARROW_PER_REGION):
            continue
        counts[region] = counts.get(region, 0) + 1
        queue.append(peak)
    added = 0
    checked = []
    loose = getattr(getattr(frontend, 'hardware', None), 'loose_seek', False)

    def rounds():
        yield from sorted(queue, key=lambda p: p.frequency)
        # On the SF4008 the seek leaves a carrier out by chance: 320 ksym/s was
        # missed in one of three scans. The strongest get a second turn.
        if loose:
            yield from sorted(missed, key=lambda p: p.strength, reverse=True)[:NARROW_SECOND_TURNS]

    missed = []
    for index, peak in enumerate(rounds(), 1):
        if added and covered(peak, locks, FINE_BIAS):
            continue
        center = max(MIN_IF, min(MAX_IF, peak.frequency + FINE_BIAS))
        if on_progress:
            on_progress('retry', center, index, max(index, len(queue)))
        if on_trace:
            frame = peak_frame(captured.passes[-1], peak, low, high)
            if frame:
                on_trace(frame)
        candidate = Carrier(center, max(minimum, min(1400, round(peak.width / 1.3))))
        # The crest of a narrow carrier is known to a few bins. Accept a
        # verified lock on this peak and leave a neighbor to its own seek.
        tolerance = max(150, min(400, peak.width // 2 + 100))
        lock = None
        began = time.monotonic()
        crest = fine_crest(profiles, peak)
        references = NARROW_REFERENCES
        if crest is not None and abs(crest - peak.frequency) >= max(CREST_ASIDE, peak.width // 5):
            aimed_seek = (FINE_TIMING, CREST_SEEK_SECONDS, crest + FINE_BIAS)
            references = (aimed_seek,) + references + (aimed_seek,)
        if peak.width < 300 and loose:
            # A 149 ksym/s carrier 5 dB above the floor on the SF4008 took
            # the seek 8.3 to 10.2 seconds in four tries out of four.
            references = references + ((FINE_TIMING, 12),)
        for reference, seconds, *aimed in references:
            target = candidate
            if aimed:
                target = Carrier(max(MIN_IF, min(MAX_IF, aimed[0])), candidate.rate)
            # Start above the neighbors, but below the edge of this carrier.
            below = 1000 if reference >= 1000 else max(NARROW_START, min(1000, peak.width))
            # A 360 ksym/s carrier 453 kHz above a locked 290 was missed from
            # 400 and 300 kHz below: the seek stopped on the 290 again. From
            # the upper edge of the 290 it locked in 3.2 and 3.7 seconds.
            for known in locks:
                edge = known.frequency + known.rate * 27 // 40
                if known.frequency < center and edge > center - below:
                    below = max(NARROW_NEIGHBOR, center - edge)
            if aimed:
                below = CREST_START
            with ExitStack() as restore:
                for key in (DVBS2_SYMBOL_RATE, DVBS_SYMBOL_RATE):
                    restore.callback(frontend.set_property, key, frontend.get_property(key))
                    frontend.set_property(key, reference)
                frontend.command([DD_RESTART])
                lock = frontend.recover_narrow(target, minimum, maximum,
                                               time.monotonic() + seconds + VERY_LOW_LOCK_SECONDS,
                                               tolerance, seconds, below)
            if lock:
                break
        # The trace file keeps these lines for a later look at a missed carrier.
        print('Narrow peak', peak, lock, 'timing', reference if lock else 'none',
              'seconds', round(time.monotonic() - began, 1), 'crest', crest,
              'from crest' if lock and aimed else '', flush=True)
        if peak not in checked:
            checked.append(peak)
            if not lock:
                missed.append(peak)
        if lock and low <= lock.frequency <= high and minimum <= lock.rate <= maximum and remember(locks, lock):
            added += 1
            if on_lock:
                on_lock(lock)
    print('NARROW_RESULT', len(queue), added, round((time.monotonic() - started) * 1000), flush=True)
    # Spectrum Assist takes its own 52 kHz captures. Its wide-carrier
    # measurements were all made on that spectrum.
    return Captured([], [], checked, fine)


def search(frontend, low, high, minimum, maximum, locks, attempts, on_lock, on_trace=None, captured=None):
    started = time.monotonic()
    checked, fine = (captured.checked, captured.fine) if captured else ([], None)
    if captured is None or not captured.passes:
        captured = capture(frontend, low, high, on_trace)
        if captured is None:
            return
    spectra = captured.passes[-1]
    candidates = repeatable(*captured.profiles, low, high, minimum, maximum)
    # Budget acquisition per 40 MHz, keeping separate slots for narrow and
    # broad peaks. A noisy part of the band cannot consume a later region.
    queue = []
    slots = {}
    for peak in candidates:
        if covered(peak, locks):
            continue
        if peak.width > 1500 and peak.strength < 1100:
            continue
        # A narrow crest that the fine spectrum does not show is ripple on
        # a wider signal. No carrier has locked at one.
        if fine is not None and peak.width < 1500 and not at_fine_peak(peak, fine):
            continue
        exact = at_fine_peak(peak, checked)
        rates = measured_rates(peak, locks, attempts, minimum, maximum, exact)
        if rates:
            region = ((peak.frequency - low) // 40000, peak.width < 1500)
            queue.append((region, peak, rates, exact))
            slots[region] = min(slots.get(region, 0) + 1, 5 if region[1] else 3)
    total = sum(slots.values())
    checked = added = 0
    for region, peak, rates, exact in queue:
        if not slots[region]:
            continue
        if added:
            if covered(peak, locks):
                continue
            rates = measured_rates(peak, locks, attempts, minimum, maximum, exact)
            if not rates:
                continue
        slots[region] -= 1
        checked += 1
        print('SPECTRUM verify', checked, total, flush=True)
        if on_trace:
            frame = peak_frame(spectra, peak, low, high)
            if frame:
                on_trace(frame)
        began = time.monotonic()
        lock = acquire(frontend, peak, rates, low, high, minimum, maximum)
        stepped = lock is None and peak.width >= WIDE_PEAK
        if stepped:
            lock = wide_peak_lock(frontend, peak, low, high, minimum, maximum)
        print('Spectrum peak', peak, lock, 'rates', rates[:6], 'after firmware seek' if exact else 'first check',
              *(('rate steps',) if stepped else ()), 'seconds', round(time.monotonic() - began, 1), flush=True)
        if lock and remember(locks, lock):
            added += 1
            if on_lock:
                on_lock(lock)
    print('SPECTRUM_RESULT', checked, added, round((time.monotonic() - started) * 1000), flush=True)


@contextmanager
def fft_timing(frontend, timing=20000):
    # After an SCPC tune the firmware can change its FFT clock. A measured
    # 20 Msym/s timing setting gives the 52 kHz bins and 70 MHz span on
    # both acquisition paths. Restore both properties before verifying peaks.
    with ExitStack() as restore:
        for key in (DVBS2_SYMBOL_RATE, DVBS_SYMBOL_RATE):
            restore.callback(frontend.set_property, key, frontend.get_property(key))
            frontend.set_property(key, timing)
        frontend.command([DD_RESTART])
        yield


def quick_candidates(peaks, low, high, minimum, maximum):
    distinct = []
    counts = {}
    for peak in sorted(peaks, key=lambda p: p.strength, reverse=True):
        if not (low <= peak.frequency <= high and peak.strength >= 1500
                and minimum * .7 - STEP <= peak.width <= maximum * 1.5 + STEP):
            continue
        region = (peak.frequency - low) // 40000
        if counts.get(region, 0) >= 8 or any(compatible(peak, old) for old in distinct):
            continue
        distinct.append(peak)
        counts[region] = counts.get(region, 0) + 1
    return distinct


def seek_rates(frontend, peak, low, high, minimum, maximum, again=False):
    """Symbol rates the firmware locks around a peak, nearest the peak's width first."""
    narrow = peak.width <= 2000
    lower = max(int(minimum * .8) if narrow else minimum, int(peak.width * .55))
    upper = min(maximum, int(peak.width * 1.35))
    if lower >= upper:
        return
    width = max(4000, min(70000, round(peak.width * 1.6 + 1200)))
    # Most narrow peaks that are no carrier end here: one try costs 3.5 seconds.
    # The same window gives a rate at one time and none at another: a 34275
    # ksym/s carrier stayed out in three windows once in four times.
    wide = min(70000, width * 5 // 4)
    aside = min(3000, peak.width // 8)
    if narrow:
        windows = ((width, 0),)
    elif again:
        # Most peaks left by now are no DVB carrier. Two more keep a busy Ku band short.
        windows = ((width, aside), (0, -aside))
    else:
        windows = ((width, 0), (0, 0), (wide, 0))
    for bandwidth, shift in windows:
        frontend.set_property(SCAN_ANALYSIS_BW, (bandwidth + 50) // 100)
        left = max(MIN_IF, peak.frequency + shift - (bandwidth // 2 if bandwidth else max(2000, peak.width * 4 // 5)))
        right = min(MAX_IF, peak.frequency + max(500, peak.width // 6))
        locks, _ = frontend.seek(left, right, lower, upper, time.monotonic() + (3.5 if narrow else 2.1),
                                 spectrum=None, candidate=None, anywhere=True)
        yield from sorted({lock.rate for lock in locks}, key=lambda rate: abs(rate - peak.width))


def shared_rates(peak, locks):
    """Rates of carriers already found that fit a wide peak: neighbors often have the same."""
    rates = {}
    for lock in locks:
        if peak.width > 2000 and peak.width * .75 <= lock.rate <= peak.width * 1.2:
            rates.setdefault(round(lock.rate / 100), lock.rate)
    return sorted(rates.values(), key=lambda rate: abs(rate - peak.width))[:3]


def loose_peak(frontend, peak, low, high, minimum, maximum, locks=(), again=False):
    """Confirm a peak where the seek cannot be trusted with the frequency.

    The spectrum gives the place, the seek the exact symbol rate, and a tune
    of our own the lock and the center. One rate is tried once."""
    tried = set()
    for rate in shared_rates(peak, locks):
        # 12 of 12 such tunes locked, in 0.2 to 0.5 seconds.
        tried.add(rate)
        frontend.set_property(SCAN_ANALYSIS_BW, 0)
        lock = acquire(frontend, peak, [rate], low, high, minimum, maximum, quick=True, exact=True)
        if lock:
            return lock
    try:
        for rate in seek_rates(frontend, peak, low, high, minimum, maximum, again):
            if any(abs(rate - other) <= max(2, rate // 1000) for other in tried):
                continue
            tried.add(rate)
            frontend.set_property(SCAN_ANALYSIS_BW, 0)
            lock = acquire(frontend, peak, [rate], low, high, minimum, maximum, quick=True, exact=True)
            if lock:
                return lock
    except TimeoutError:
        pass  # the seek stood still in this window
    if peak.width <= 1650:
        rates = measured_rates(peak, [], [], minimum, maximum)
        if peak.width * .6 <= minimum <= peak.width * 1.4:
            rates = [minimum] + [rate for rate in rates if rate != minimum]
        if rates:
            return acquire(frontend, peak, rates[:2], low, high, minimum, maximum, quick=True)
    return None


def quick_peak(frontend, peak, low, high, minimum, maximum, locks=()):
    if getattr(getattr(frontend, 'hardware', None), 'loose_seek', False):
        return loose_peak(frontend, peak, low, high, minimum, maximum, locks)
    # Place the first firmware analysis window over the measured crest.
    # The FFT width estimates a search interval. Only the demod supplies SR.
    width = max(4000, min(70000, round(peak.width * 1.6 + 1200)))
    candidate = Carrier(peak.frequency, peak.width)
    tolerance = max(400, peak.width // 6)
    right = min(high, peak.frequency + max(500, peak.width // 6))
    # Give the firmware timing estimator room below a narrow SR floor.
    # Both reported data locks must still meet the user's actual limits.
    narrow = peak.width <= 2000
    lower = max(int(minimum * .8) if narrow else minimum, int(peak.width * .55))
    dwell = 3.5 if narrow else 2.1
    upper = min(maximum, int(peak.width * 1.35))
    first = None
    windows = ((width, 0), (width * 2, 0) if narrow else (width, min(1800, width // 7)))
    for bandwidth, offset in windows:
        frontend.set_property(SCAN_ANALYSIS_BW, (bandwidth + 50) // 100)
        left = max(low, peak.frequency - bandwidth // 2 + offset)
        if left >= right or lower >= upper:
            break
        locks, _ = frontend.seek(left, right, lower, upper, time.monotonic() + dwell,
                                 candidate=candidate, peak_tolerance=tolerance)
        if not locks:
            break
        lock = locks[0]
        if not minimum <= lock.rate <= maximum or abs(lock.frequency - peak.frequency) > max(250, min(900, lock.rate // 6)):
            break
        if first is None:
            first = lock
            continue
        if (lock.standard != first.standard or lock.multistream != first.multistream
                or abs(lock.rate - first.rate) > max(2, first.rate // 1000)
                or abs(lock.frequency - first.frequency) > max(120, min(350, first.rate // 8))):
            break
        if not lock.multistream:
            if (lock.constellation, lock.fec) == (first.constellation, first.fec):
                return lock
            break
        streams = {row[0]: row for row in first.streams + lock.streams}
        if streams:
            return replace(lock, streams=tuple(streams[i] for i in sorted(streams)))
        break
    # A narrow carrier at the user's SR floor can evade firmware blind
    # acquisition. Verify the floor and the nearest measured timing by AFC.
    if peak.width <= 1650:
        rates = measured_rates(peak, [], [], minimum, maximum)
        if peak.width * .6 <= minimum <= peak.width * 1.4:
            rates = [minimum] + [rate for rate in rates if rate != minimum]
        if rates:
            return acquire(frontend, peak, rates[:2], low, high, minimum, maximum, quick=True)
    return None


def quick_search(frontend, low, high, minimum, maximum, on_lock, progress):
    spectra = []
    starts = window_starts(low, high, 30000)
    with fft_timing(frontend):
        for index, start in enumerate(starts, 1):
            progress('capture', start, index, len(starts))
            frontend.seek(start, start + 80000, 100, 1000, time.monotonic() + 10, spectrum=spectra.append)
            if len(spectra) != index:
                print('SPECTRUM_UNAVAILABLE', start, 'resuming regular search', flush=True)
                return None
    peaks = quick_candidates(peaks_for_pass(spectra), low, high, minimum, maximum)
    locks, missed = [], []
    with ExitStack() as restore:
        restore.callback(frontend.set_property, SCAN_ANALYSIS_BW, frontend.get_property(SCAN_ANALYSIS_BW))
        for index, peak in enumerate(peaks, 1):
            progress('retry', peak.frequency, index, len(peaks))
            lock = quick_peak(frontend, peak, low, high, minimum, maximum, locks)
            if lock and remember(locks, lock) and on_lock:
                on_lock(lock)
            elif not lock:
                missed.append(peak)
        if getattr(getattr(frontend, 'hardware', None), 'loose_seek', False):
            # A peak tried before its neighbor gave away the rate they share, or
            # one the seek left out by chance.
            missed = [peak for peak in missed if peak.width > 2000]
            for index, peak in enumerate(missed, 1):
                progress('retry', peak.frequency, index, len(missed))
                lock = loose_peak(frontend, peak, low, high, minimum, maximum, locks, again=True)
                if lock and remember(locks, lock) and on_lock:
                    on_lock(lock)
    return locks
