"""Octagon SF4008: two Si21662 behind the tnap-tunerbus module."""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))
import candidate_scan  # noqa: E402
import spectrum_assist  # noqa: E402

SF4008 = next(entry for entry in candidate_scan.HARDWARE if entry.name == "Si21662")


def test_only_the_sf4008_differs_from_the_measured_receivers():
    for entry in candidate_scan.HARDWARE:
        if entry is not SF4008:
            assert (entry.name, entry.scan_mode, entry.hold, entry.loose_seek) == ("Si2166D", 0, "", False)
    assert SF4008.scan_mode == SF4008.modes[0] | candidate_scan.INVERT_SPECTRUM
    assert SF4008.hold == "/dev/tnaptuner" and SF4008.loose_seek


class Tuner:
    """A demodulator whose seek gives the right rate at the wrong place."""

    def __init__(self, rate, loose, reported=8000):
        self.hardware = SimpleNamespace(loose_seek=loose)
        self.rate, self.reported, self.seeks = rate, reported, []

    def set_property(self, key, value):
        pass

    def seek(self, low, high, minimum, maximum, deadline, candidate=None, spectrum=None, anywhere=False, peak_tolerance=0):
        self.seeks.append((low, high))
        frequency = 1670000 + self.reported
        if not minimum <= self.rate <= maximum or not (anywhere or low <= frequency <= high):
            return [], []
        return [candidate_scan.Carrier(frequency, self.rate, 9)], []


def quick(monkeypatch, tuner, width=34000):
    asked = []

    def acquire(frontend, peak, rates, low, high, minimum, maximum, quick=False, exact=False):
        asked.append((peak.frequency, tuple(rates)))
        return candidate_scan.Carrier(peak.frequency - 12, rates[0], 9) if rates == [tuner.rate] else None

    monkeypatch.setattr(spectrum_assist, "acquire", acquire)
    peak = SimpleNamespace(frequency=1670000, width=width)
    return spectrum_assist.quick_peak(tuner, peak, 1550000, 2050000, 1000, 45000), asked


def test_loose_seek_takes_the_place_from_the_spectrum(monkeypatch):
    lock, asked = quick(monkeypatch, Tuner(34275, True))
    assert asked == [(1670000, (34275,))]
    assert (lock.frequency, lock.rate) == (1669988, 34275)


def test_the_other_receivers_still_refuse_a_misplaced_lock(monkeypatch):
    lock, asked = quick(monkeypatch, Tuner(34275, False))
    assert lock is None and asked == []


def test_a_rate_that_does_not_fit_the_peak_is_not_tried(monkeypatch):
    lock, asked = quick(monkeypatch, Tuner(12000, True))
    assert lock is None and asked == []


def test_capable_needs_the_module(monkeypatch, tmp_path):
    from test_silabs_worker import bssilabs
    device = tmp_path / "tnaptuner"
    entry = SimpleNamespace(name="Si21662", hold=str(device))
    monkeypatch.setattr(bssilabs, "_measured", None)
    monkeypatch.setattr(bssilabs.candidate_scan, "hardware", lambda: entry)
    monkeypatch.setattr(bssilabs.candidate_scan, "measured_module", lambda: True)
    assert not bssilabs.capable("Si21662")
    device.write_text("")
    assert bssilabs.capable("Si21662") and not bssilabs.capable("Si2166D")


def test_a_found_rate_is_tried_at_the_neighbor_without_a_seek(monkeypatch):
    tuner = Tuner(34275, True)
    asked = []

    def acquire(frontend, peak, rates, *limits, **options):
        asked.append(rates)
        return candidate_scan.Carrier(peak.frequency, rates[0], 9)

    monkeypatch.setattr(spectrum_assist, "acquire", acquire)
    peak = SimpleNamespace(frequency=1630000, width=34500)
    found = [candidate_scan.Carrier(1670000, 34275, 9), candidate_scan.Carrier(1741000, 14995, 9)]
    lock = spectrum_assist.quick_peak(tuner, peak, 1550000, 2050000, 1000, 45000, found)
    assert lock.rate == 34275 and asked == [[34275]] and tuner.seeks == []


def test_shared_rates_fit_the_peak():
    found = [candidate_scan.Carrier(0, rate) for rate in (34275, 34276, 14995, 320, 30000)]
    peak = lambda width: SimpleNamespace(width=width)
    assert spectrum_assist.shared_rates(peak(34500), found) == [34275, 30000]
    assert spectrum_assist.shared_rates(peak(15500), found) == [14995]
    assert spectrum_assist.shared_rates(peak(400), found) == []


@pytest.mark.parametrize("rate,least", [(34275, .7), (4998, .7), (2390, 1.4), (2275, 1.4), (1000, 3.5)])
def test_a_measured_rate_gets_time_to_lock(monkeypatch, rate, least):
    waits = []
    monkeypatch.setattr(spectrum_assist.time, "monotonic", lambda: 100)
    monkeypatch.setattr(spectrum_assist, "confirm_peak", lambda *a, **k: waits.append(a[4] - 100))
    frontend = SimpleNamespace(get_property=lambda key: 0x5f8, set_property=lambda key, value: None)
    spectrum_assist.acquire(frontend, SimpleNamespace(frequency=1, width=rate), [rate], 0, 9, 1, 2, exact=True)
    assert len(waits) == 2 and min(waits) >= least and max(waits) <= 3.8


@pytest.mark.parametrize("loose,turns", [(True, 3), (False, 0)])
def test_missed_narrow_peaks_get_a_second_turn(monkeypatch, loose, turns):
    peaks = [spectrum_assist.Peak(1700000 + 9000 * i, 350, 2000 + 100 * i) for i in range(5)]
    monkeypatch.setattr(spectrum_assist, "capture", lambda *a, **k: SimpleNamespace(profiles=({}, {}), passes=([], [])))
    monkeypatch.setattr(spectrum_assist, "repeatable", lambda *a: peaks)
    monkeypatch.setattr(spectrum_assist, "fine_crest", lambda *a: None)
    monkeypatch.setattr(spectrum_assist, "stitch", lambda *a: {})
    seeks = []

    def recover(target, *args):
        seeks.append(target.frequency - spectrum_assist.FINE_BIAS)
        # the strongest locks only in its second turn
        if target.frequency == peaks[4].frequency + spectrum_assist.FINE_BIAS and len(seeks) > 10:
            return candidate_scan.Carrier(target.frequency, 320, 8)

    frontend = SimpleNamespace(hardware=SimpleNamespace(loose_seek=loose), get_property=lambda key: 0,
                               set_property=lambda key, value: None, command=lambda data: None, recover_narrow=recover)
    locks = []
    spectrum_assist.narrow_search(frontend, 1690000, 1745000, 100, 1000, locks, None, lambda *a: None)
    order = list(dict.fromkeys(seeks[:10]))
    assert order == [peak.frequency for peak in peaks]
    second = list(dict.fromkeys(seeks[10:]))
    assert second == [peak.frequency for peak in peaks[::-1][:turns]]
    assert [lock.rate for lock in locks] == ([320] if loose else [])
