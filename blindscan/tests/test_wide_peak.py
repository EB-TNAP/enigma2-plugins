"""Blindscan tuner worker: a wide carrier for which the firmware sweep gives no usable symbol rate."""
import importlib
import sys
import types
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))  # the worker files import each other by plain name

package = types.ModuleType("Blindscan")
package.__path__ = [str(SRC)]
sys.modules.setdefault("Blindscan", package)

scan = importlib.import_module("candidate_scan")
assist = importlib.import_module("spectrum_assist")
Carrier, Attempt = scan.Carrier, scan.Attempt

LOW, HIGH, MINIMUM, MAXIMUM = 1545000, 1775000, 1000, 46000
# 93.2W 4080 V on the Dream One: 34286 ksym/s 16APSK 5/6, pilots, roll-off 0.05.
PEAK = assist.Peak(1669889, 35126, 6001.0)
FOUND = Carrier(1670015, 34287, 9, 20, 5, 1, 6)


def wide_frontend(steps, found=None):
    def seek(*args, spectrum):
        spectrum({})

    def recover_centered_s2(estimate, low, high, minimum, maximum):
        steps.append(estimate)
        return found

    return SimpleNamespace(get_property=lambda key: 20000, set_property=lambda *args: None,
                           command=lambda cmd: None, seek=seek, recover_centered_s2=recover_centered_s2)


def test_spectrum_assist_steps_the_rate_at_a_wide_peak_that_did_not_lock(monkeypatch, capsys):
    narrow = assist.Peak(1757925, 910, 3033.5)
    monkeypatch.setattr(assist, "peaks_for_pass", lambda spectra: [PEAK, narrow])
    monkeypatch.setattr(assist, "acquire", lambda *args: None)
    steps, locks, published = [], [], []
    assist.search(wide_frontend(steps, FOUND), LOW, HIGH, MINIMUM, MAXIMUM, locks, [], published.append)
    # Only the wide peak is stepped, from the rate of a carrier that fills it.
    assert steps == [Carrier(1669889, 34437)]
    assert abs(steps[0].rate - 34286) <= 2080  # the reach of the rate steps
    assert published == locks == [FOUND]
    output = capsys.readouterr().out
    assert output.count("rate steps") == 1 and "SPECTRUM_RESULT 2 1 " in output


def test_wide_peak_outside_the_rate_range_is_not_stepped():
    steps = []
    frontend = wide_frontend(steps)
    assert assist.wide_peak_lock(frontend, PEAK, LOW, HIGH, MINIMUM, 30000) is None
    assert assist.wide_peak_lock(frontend, assist.Peak(1669889, 9000, 6000), LOW, HIGH, MINIMUM, MAXIMUM) is None
    assert steps == []


def test_wide_search_measures_only_around_unlocked_wide_estimates(monkeypatch, capsys):
    locked = Carrier(1630007, 30002, 9, 3, 3)
    peaks = [PEAK,                                 # the carrier the sweep misjudged
             assist.Peak(1629900, 33000, 6200.0),  # locked in the sweep
             assist.Peak(1700000, 12000, 800.0),   # too weak for a wide signal
             assist.Peak(1650000, 4000, 5000.0)]   # not wide
    windows = []

    def capture(frontend, low, high):
        windows.append((low, high))
        return assist.Captured([peaks, peaks], [[{}], [{}]])

    monkeypatch.setattr(assist, "capture", capture)
    steps, locks, published = [], [locked], []
    # The firmware gave 22475 ksym/s, 6.5 MHz below the center. An estimate
    # of the locked carrier and a second one in the same window cost nothing.
    estimates = [Carrier(1630470, 30002), Carrier(1663448, 22475), Carrier(1661727, 18407)]
    assist.wide_search(wide_frontend(steps, FOUND), LOW, HIGH, MINIMUM, MAXIMUM, locks, estimates, published.append)
    assert windows == [(1663448 - assist.WIDE_AROUND, 1663448 + assist.WIDE_AROUND)]
    assert steps == [Carrier(1669889, 34437)]
    assert published == [FOUND] and locks == [locked, FOUND]
    assert "Wide peak Peak(frequency=1669889" in capsys.readouterr().out


def test_wide_search_without_spectrum_changes_nothing(monkeypatch):
    monkeypatch.setattr(assist, "capture", lambda *args: None)
    steps, locks = [], []
    assist.wide_search(wide_frontend(steps), LOW, HIGH, MINIMUM, MAXIMUM, locks, [Carrier(1663448, 22475)], None)
    assert steps == locks == []


def receiver(calls, primary, estimates, centered):
    class Receiver:
        def preserve(self):
            return nullcontext()

        def seek(self, low, high, minimum, maximum, deadline, on_lock, on_position=None):
            for carrier in primary:
                on_lock(carrier)
            return list(primary), [Attempt(estimate, estimate.frequency + 19000) for estimate in estimates]

        def measure_center(self, candidate, low, high):
            calls.append(("center", candidate))

        def recover(self, candidate, minimum, maximum, deadline):
            calls.append(("recover", candidate))

        def recover_centered_s2(self, candidate, low, high, minimum, maximum):
            calls.append(("rate steps", candidate))
            return centered.get(candidate)

        def recover_wide_seek(self, candidate, low, high, minimum, maximum):
            calls.append(("wide seek", candidate))

    return Receiver()


def test_firmware_lock_with_a_slow_center_check_is_kept():
    # The sweep locked the carrier on a shoulder and the short center check failed.
    seen = Carrier(1665990, 34288, 9, 20, 5, 1, 6)
    centered = Carrier(1670018, 34288, 9, 20, 5, 1, 6)
    calls, results, failed = [], [], []
    locks = scan.run(receiver(calls, [seen], [], {seen: centered}), LOW, HIGH, MINIMUM, MAXIMUM, True,
                     scan.time.monotonic(), results.append, None, failed.append)
    assert locks == results == [centered] and failed == []
    assert calls == [("center", seen), ("rate steps", seen)]
    # Without recovery the carrier is reported as before.
    calls, failed = [], []
    assert scan.run(receiver(calls, [seen], [], {}), LOW, HIGH, MINIMUM, MAXIMUM, False,
                    scan.time.monotonic(), None, None, failed.append) == []
    assert calls == [("center", seen)] and failed == [seen]


def test_wide_estimates_without_a_lock_go_to_the_wide_peak_search():
    estimate, narrow = Carrier(1663448, 22475), Carrier(1719244, 7300)
    handed = []

    def wide(frontend, low, high, minimum, maximum, locks, estimates, on_lock):
        handed.append((low, high, minimum, maximum, list(estimates)))
        locks.append(FOUND)
        on_lock(FOUND)

    results = []
    locks = scan.run(receiver([], [], [estimate, narrow], {}), LOW, HIGH, MINIMUM, MAXIMUM, True,
                     scan.time.monotonic(), results.append, wide=wide)
    assert locks == results == [FOUND]
    # The estimate below 10000 ksym/s is not a wide one.
    assert handed == [(LOW, HIGH, MINIMUM, MAXIMUM, [estimate])]
    # The spectrum assist steps the rate at wide peaks itself.
    handed.clear()
    assisted = []
    scan.run(receiver([], [], [estimate], {}), LOW, HIGH, MINIMUM, MAXIMUM, True, scan.time.monotonic(),
             assist=lambda *args, **kwargs: assisted.append(args[1:5]), wide=wide)
    assert handed == [] and assisted == [(LOW, HIGH, MINIMUM, MAXIMUM)]
