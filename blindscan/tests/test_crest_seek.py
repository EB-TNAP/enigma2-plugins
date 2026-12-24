"""Blindscan tuner worker: the firmware seek aimed at the highest point of a lopsided peak."""
import importlib
import sys
import types
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))  # the worker files import each other by plain name

package = types.ModuleType("Blindscan")
package.__path__ = [str(SRC)]
sys.modules.setdefault("Blindscan", package)

candidate_scan = importlib.import_module("candidate_scan")
spectrum_assist = importlib.import_module("spectrum_assist")

FLOOR = 55000
LOW, HIGH = 1720000, 1735000


def snapshot(shape, center=1727400):
    """A fine spectrum around center; shape maps a frequency in kHz to a level."""
    spacing = spectrum_assist.FINE_SPACING
    count = 1024
    first = center * 1000 - count / 2 * spacing
    return dict(first_if_hz=first, bin_spacing_hz=spacing, center_if_hz=center * 1000,
                raw_power=[shape((first + i * spacing) / 1000) for i in range(count)])


def two_signals(frequency):
    # 97W as measured: a steady signal that never locks, and 460 kHz above it
    # the stronger 320 ksym/s carrier; the fine spectrum shows one wide peak.
    if 1727050 <= frequency <= 1727400:
        return 60200
    if 1727400 < frequency <= 1727780:
        return 61250 - abs(frequency - 1727600) * 2
    return FLOOR


def one_carrier(frequency):
    return 61000 - abs(frequency - 1727600) * 3 if abs(frequency - 1727600) <= 230 else FLOOR


class Frontend:
    def __init__(self, lock_at=0):
        self.properties = {}
        self.calls = []
        self.lock_at = lock_at

    def get_property(self, key):
        return self.properties.get(key, 0)

    def set_property(self, key, value):
        self.properties[key] = value

    def command(self, data, length=1):
        return bytes(length)

    def recover_narrow(self, candidate, minimum, maximum, deadline, tolerance, seconds, below):
        self.calls.append((candidate.frequency, below, seconds, self.properties[spectrum_assist.DVBS_SYMBOL_RATE]))
        if len(self.calls) == self.lock_at:
            return candidate_scan.Carrier(1727660, 320, 8, 3, 3)
        return None


@pytest.fixture
def search(monkeypatch):
    def run(shape, frontend):
        spectra = [[snapshot(shape)], [snapshot(shape)]]
        profiles = [spectrum_assist.ridges(spectrum_assist.stitch(s, spectrum_assist.FINE_STEP),
                                           spectrum_assist.FINE_PROMINENCE, spectrum_assist.FINE_STEP) for s in spectra]
        monkeypatch.setattr(spectrum_assist, "capture",
                            lambda *args, **kwargs: spectrum_assist.Captured(profiles, spectra))
        locks, found = [], []
        captured = spectrum_assist.narrow_search(frontend, LOW, HIGH, 100, 60000, locks, found.append)
        return profiles[0], locks, found, captured
    return run


def test_crest_of_a_lopsided_peak_is_on_its_strong_side():
    spectra = [[snapshot(two_signals)], [snapshot(two_signals)]]
    profiles = [spectrum_assist.stitch(s, spectrum_assist.FINE_STEP) for s in spectra]
    peak = spectrum_assist.ridges(profiles[0], spectrum_assist.FINE_PROMINENCE, spectrum_assist.FINE_STEP)[0]
    assert peak.width > 600 and 1727350 <= peak.frequency <= 1727480   # one peak, centered between the two
    crest = spectrum_assist.fine_crest(profiles, peak)
    assert abs(crest - 1727600) <= 2 * spectrum_assist.FINE_STEP
    assert crest - peak.frequency >= max(spectrum_assist.CREST_ASIDE, peak.width // 5)


def test_crest_of_a_single_carrier_is_at_its_center():
    spectra = [[snapshot(one_carrier)], [snapshot(one_carrier)]]
    profiles = [spectrum_assist.stitch(s, spectrum_assist.FINE_STEP) for s in spectra]
    peak = spectrum_assist.ridges(profiles[0], spectrum_assist.FINE_PROMINENCE, spectrum_assist.FINE_STEP)[0]
    assert abs(spectrum_assist.fine_crest(profiles, peak) - peak.frequency) < spectrum_assist.CREST_ASIDE


def test_no_crest_without_the_spectrum_under_the_peak():
    peak = spectrum_assist.Peak(1727400, 700, 5000)
    assert spectrum_assist.fine_crest([{}], peak) is None
    assert spectrum_assist.fine_crest([], peak) is None


def test_lopsided_peak_gets_an_aimed_seek_first_and_one_more_at_the_end(search):
    frontend = Frontend()
    peaks, locks, found, captured = search(two_signals, frontend)
    peak = peaks[0]
    aimed, wide, narrow, again = frontend.calls
    crest_target = aimed[0]
    assert abs(crest_target - (1727600 + spectrum_assist.FINE_BIAS)) <= 2 * spectrum_assist.FINE_STEP
    assert aimed[1:] == (spectrum_assist.CREST_START, spectrum_assist.CREST_SEEK_SECONDS, spectrum_assist.FINE_TIMING)
    assert again == aimed
    # The two seeks from below the peak are as they were.
    assert wide[0] == narrow[0] == peak.frequency + spectrum_assist.FINE_BIAS
    assert (wide[2], wide[3]) == spectrum_assist.NARROW_REFERENCES[0][::-1]
    assert (narrow[2], narrow[3]) == spectrum_assist.NARROW_REFERENCES[1][::-1]
    assert not locks and not found and captured.checked == [peak]


def test_aimed_seek_starts_below_the_carrier_center():
    # A seek never locked a carrier whose center was at or below its start.
    assert 31 <= spectrum_assist.FINE_BIAS <= 64            # carrier centers measured above their crests
    assert spectrum_assist.CREST_START > spectrum_assist.FINE_BIAS + spectrum_assist.FINE_STEP


def test_lock_from_the_aimed_seek_ends_the_search_of_that_peak(search):
    frontend = Frontend(lock_at=1)
    _, locks, found, _ = search(two_signals, frontend)
    assert len(frontend.calls) == 1
    assert [(c.frequency, c.rate) for c in locks] == [(1727660, 320)] and found == locks


def test_lock_from_the_last_aimed_seek_is_kept(search):
    frontend = Frontend(lock_at=4)
    _, locks, found, _ = search(two_signals, frontend)
    assert len(frontend.calls) == 4 and [(c.frequency, c.rate) for c in locks] == [(1727660, 320)]


def test_single_carrier_keeps_its_two_seeks(search):
    frontend = Frontend()
    peaks, _, _, _ = search(one_carrier, frontend)
    assert len(frontend.calls) == 2
    assert [(call[2], call[3]) for call in frontend.calls] == [r[::-1] for r in spectrum_assist.NARROW_REFERENCES]
    assert all(call[0] == peaks[0].frequency + spectrum_assist.FINE_BIAS for call in frontend.calls)


def test_timing_settings_are_put_back_after_each_seek(search):
    frontend = Frontend()
    frontend.properties = {spectrum_assist.DVBS_SYMBOL_RATE: 27500, spectrum_assist.DVBS2_SYMBOL_RATE: 27500}
    search(two_signals, frontend)
    assert frontend.properties == {spectrum_assist.DVBS_SYMBOL_RATE: 27500, spectrum_assist.DVBS2_SYMBOL_RATE: 27500}


def flat_top(frequency):
    return 61000 if abs(frequency - 1727600) <= 270 else FLOOR


def test_flat_topped_carrier_is_not_taken_for_a_lopsided_peak(search):
    # Equally high points across the top count as their middle.
    frontend = Frontend()
    peaks, _, _, _ = search(flat_top, frontend)
    spectra = [[snapshot(flat_top)], [snapshot(flat_top)]]
    profiles = [spectrum_assist.stitch(s, spectrum_assist.FINE_STEP) for s in spectra]
    assert abs(spectrum_assist.fine_crest(profiles, peaks[0]) - peaks[0].frequency) <= spectrum_assist.FINE_STEP
    assert len(frontend.calls) == 2
