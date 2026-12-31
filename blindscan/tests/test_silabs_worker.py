"""Si2166D tuner worker in the Blindscan plugin: hardware table, glue and output."""
import importlib
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))  # the worker files import each other by plain name

package = types.ModuleType("Blindscan")
package.__path__ = [str(SRC)]
sys.modules.setdefault("Blindscan", package)

candidate_scan = importlib.import_module("candidate_scan")
spectrum_assist = importlib.import_module("spectrum_assist")
spectrum_view = importlib.import_module("spectrum_view")
bssilabs = importlib.import_module("Blindscan.bssilabs")
spectrumview = importlib.import_module("Blindscan.spectrumview")
switchroute = importlib.import_module("Blindscan.switchroute")


# --- hardware table ----------------------------------------------------------

def entry(name):
    return next(item for item in candidate_scan.HARDWARE if name in str(item.module))


def test_hardware_table_holds_both_receivers():
    dream, octagon = entry("si2183.ko"), entry("hi-dvb.ko")
    assert dream.buses == (3, 3) and dream.addresses == ((0x64, 0x0a), (0x67, 0x0b)) and dream.banked
    assert octagon.buses == (2, 1) and octagon.addresses == ((0x64, 0x0c), (0x65, 0x0c)) and not octagon.banked
    assert 0x65 in dream.registers and 0x65 not in octagon.registers and 0x2b in octagon.registers
    assert dream.tuner_max == candidate_scan.MAX_IF < octagon.tuner_max
    assert len(dream.shape) == len(octagon.shape) == 13
    for item in candidate_scan.HARDWARE:
        assert all(len(digest) == 64 for digest in item.hashes)


def test_hardware_picks_the_installed_driver(tmp_path, monkeypatch):
    module = tmp_path / "hi-dvb.ko"
    module.write_bytes(b"driver")
    import hashlib
    known = candidate_scan.Hardware(module, frozenset((hashlib.sha256(b"driver").hexdigest(),)),
                                    (2, 1), ((0x64, 0x0c), (0x65, 0x0c)), (0x5f8,), (7,), False, False, 2250000, (0,) * 13)
    missing = candidate_scan.Hardware(tmp_path / "absent.ko", frozenset(), (3, 3), (), (), (), True, True, 2150000, ())
    monkeypatch.setattr(candidate_scan, "HARDWARE", (missing, known))
    assert candidate_scan.hardware() is known
    assert candidate_scan.measured_module()
    module.write_bytes(b"another build")
    assert not candidate_scan.measured_module()
    monkeypatch.setattr(candidate_scan, "HARDWARE", (missing,))
    assert candidate_scan.hardware() is None and not candidate_scan.measured_module()


class TunerLog:
    """A Frontend with the I2C calls recorded instead of sent."""

    def __init__(self, hardware):
        self.frontend = object.__new__(candidate_scan.Frontend)
        self.frontend.hardware = hardware
        self.writes = []
        self.frontend.command = lambda data, length=1: bytes(length)
        self.frontend.tuner_write = lambda reg, value: self.writes.append((reg, value))
        self.frontend.tuner_read = lambda reg: 0x07


def test_rda5815m_tuning_sequence_matches_the_driver(monkeypatch):
    monkeypatch.setattr(candidate_scan.time, "sleep", lambda seconds: None)
    log = TunerLog(entry("hi-dvb.ko"))
    log.frontend.tune(1416403, 5, fine=True)
    pll = (1416403 * 0x12f68 + 500) // 1000
    assert log.writes == [(4, 0xc1), (0x2b, 0x95), *enumerate(pll.to_bytes(4, "big"), 7), (11, 0x45), (4, 0xc3), (0x2b, 0x97)]
    log.writes.clear()
    log.frontend.tune(1416403, 40)  # the firmware sweep steps in whole MHz
    assert log.writes[2:6] == list(enumerate((1416 * 0x12f68).to_bytes(4, "big"), 7))
    assert all(reg != 0x65 for reg, value in log.writes)


def test_rda5816sd_tuning_keeps_its_range_register(monkeypatch):
    monkeypatch.setattr(candidate_scan.time, "sleep", lambda seconds: None)
    log = TunerLog(entry("si2183.ko"))
    log.frontend.tune(1000000, 40)
    assert log.writes[0] == (4, 0xc1) and log.writes[1] == (0x65, 0x0f)  # low range, PLL value doubled
    assert log.writes[2:6] == list(enumerate((1000 * 0x12f68 * 2).to_bytes(4, "big"), 7))
    assert all(reg != 0x2b for reg, value in log.writes)
    log.writes.clear()
    log.frontend.tune(1500000, 40)
    assert log.writes[1] == (0x65, 0x17)


def test_tuner_range_follows_the_hardware(monkeypatch):
    monkeypatch.setattr(candidate_scan.time, "sleep", lambda seconds: None)
    TunerLog(entry("hi-dvb.ko")).frontend.tune(2200000, 40)
    with pytest.raises(ValueError):
        TunerLog(entry("si2183.ko")).frontend.tune(2200000, 40)
    with pytest.raises(ValueError):
        TunerLog(entry("hi-dvb.ko")).frontend.tune(2300000, 40)


def test_forced_modes_keep_the_spectrum_sense_of_the_driver():
    assert candidate_scan.forced_mode(0x4f8, 9) == 0x98 and candidate_scan.forced_mode(0x4f8, 8) == 0x88
    assert candidate_scan.forced_mode(0x5f8, 9) == 0x198 and candidate_scan.forced_mode(0x5f8, 8) == 0x188
    for name in ("candidate_scan.py", "spectrum_assist.py"):
        source = (SRC / name).read_text()
        assert "DD_MODE, 0x98" not in source and "DD_MODE, 0x88" not in source and "(standard << 4) | 8)" not in source


class WideCarrier:
    """A Frontend whose demodulator header-locks within one step of a true rate."""

    def __init__(self, true_rate, offset, data_lock_reads):
        self.frontend = frontend = object.__new__(candidate_scan.Frontend)
        frontend.hardware = entry("hi-dvb.ko")
        self.properties = {candidate_scan.DD_MODE: 0x5f8, 0x1402: 4000}
        self.modes = []
        self.reads = iter(data_lock_reads)
        self.trials = []
        frontend.get_property = lambda key: self.properties[key]
        frontend.tune = lambda *args, **kwargs: None
        self.multistream = True

        def lock_rate(rate, deadline):
            self.properties[candidate_scan.DVBS2_SYMBOL_RATE] = rate
            return candidate_scan.Lock(rate, offset, 3, 13, 0, 6, 9, self.multistream)
        frontend.lock_rate = lock_rate

        def set_property(key, value):
            self.properties[key] = value
            if key == candidate_scan.DD_MODE:
                self.modes.append(value)
            elif key == candidate_scan.DVBS2_SYMBOL_RATE:
                self.trials.append(value)
        frontend.set_property = set_property

        def command(data, length=1):
            reply = bytearray(length)
            if data[0] == candidate_scan.DVBS2_STATUS:
                rate = self.properties[candidate_scan.DVBS2_SYMBOL_RATE]
                confirming = rate == true_rate
                if abs(rate - true_rate) <= 48:
                    reply[2] = (next(self.reads, 0x0e) if confirming else 0x02)
                    reply[6:8] = round((rate / true_rate - 1) * 1000000).to_bytes(2, "little", signed=True)
                reply[4:6] = offset.to_bytes(2, "little", signed=True)
                reply[8], reply[9], reply[10], reply[11] = 3, 13, 6, 0
            return bytes(reply)
        frontend.command = command


def test_wide_recovery_reaches_a_rate_estimated_nine_percent_low(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(candidate_scan.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(candidate_scan.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    # The data lock flag is clear on the first reads after lock, as measured.
    carrier = WideCarrier(34287, 2032, [0x0a, 0x08, 0x0a])
    found = carrier.frontend.recover_centered_s2(candidate_scan.Carrier(1557936, 31288), 1100000, 1650000, 200, 60000)
    assert (found.frequency, found.rate) == (1559968, 34287)
    assert carrier.modes == [0x198, 0x5f8]  # forced with the driver's spectrum sense, then put back
    assert 31288 + 61 * 48 in carrier.trials and 31288 + 62 * 48 in carrier.trials  # every step, not every other


def test_wide_recovery_requires_data_lock_on_a_single_stream(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(candidate_scan.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(candidate_scan.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    carrier = WideCarrier(30000, 100, [0x0a] * 20)
    carrier.multistream = False
    assert carrier.frontend.recover_centered_s2(candidate_scan.Carrier(1500000, 30000), 1100000, 1650000, 200, 60000) is None


def test_median_without_the_statistics_module():
    for module in (spectrum_assist, spectrumview):
        assert module.median([3, 1, 2]) == 2
        assert module.median([4, 1, 2, 3]) == 2.5
    for name in ("candidate_scan.py", "spectrum_assist.py", "spectrum_view.py", "spectrumview.py", "bssilabs.py"):
        assert "statistics" not in [word for line in (SRC / name).read_text().splitlines()
                                    if line.startswith(("import ", "from ")) for word in line.split()]


def test_view_uses_the_window_shape_of_the_receiver():
    spacing = 106600000 / 2048
    def window(center):
        return dict(first_if_hz=center * 1000 - 677 * spacing, bin_spacing_hz=spacing, center_if_hz=center * 1000,
                    raw_power=[50000 + spectrum_view.shape_at(i - 677, entry("hi-dvb.ko").shape) for i in range(1354)])
    windows = [window(1200000), window(1248000)]
    flat = spectrum_view.compose(windows, 1180000, 1270000, shape=entry("hi-dvb.ko").shape)
    tilted = spectrum_view.compose(windows, 1180000, 1270000)
    assert max(flat["levels"]) - min(flat["levels"]) <= 2          # hundredths of a dB
    assert max(tilted["levels"]) - min(tilted["levels"]) > 30


# --- glue ---------------------------------------------------------------------

def carrier(**changes):
    base = dict(frequency=1421803, rate=2275, standard=9, constellation=3, fec=3, pilot=0, rolloff=2,
                streams=[], multistream=False)
    base.update(changes)
    return base


def test_result_line_formats():
    line, = bssilabs.result_lines(carrier(), "VERTICAL", 10600000)
    assert line == "OK VERTICAL 12021803 2275000 DVB-S2 INVERSION_AUTO PILOT_OFF FEC_3_4 QPSK ROLLOFF_20"
    line, = bssilabs.result_lines(carrier(frequency=1416403, rate=291, standard=8, fec=2, pilot=2, rolloff=3), "VERTICAL", 10600000)
    assert line == "OK VERTICAL 12016403 291000 DVB-S INVERSION_AUTO PILOT_AUTO FEC_2_3 QPSK ROLLOFF_AUTO"
    line, = bssilabs.result_lines(carrier(constellation=14, fec=5, pilot=1), "HORIZONTAL", 9750000)
    assert line.split()[1:3] == ["HORIZONTAL", "11171803"] and line.split()[6:9] == ["PILOT_ON", "FEC_5_6", "8PSK"]


def test_result_lines_for_s2x_and_multistream():
    line, = bssilabs.result_lines(carrier(constellation=24, fec=20, rolloff=5), "VERTICAL", 10600000)
    fields = line.split()
    # the DVB-S2X code rate, modulation and roll-off are named, not left automatic
    assert fields[4] == "DVB-S2X" and fields[7:10] == ["FEC_5_9", "16APSK_L", "ROLLOFF_10"]
    line, = bssilabs.result_lines(carrier(constellation=20, fec=24, rolloff=6), "VERTICAL", 10600000)
    assert line.split()[4] == "DVB-S2X" and line.split()[7:10] == ["FEC_25_36", "16APSK", "ROLLOFF_5"]
    lines = bssilabs.result_lines(carrier(rate=34286, constellation=20, fec=9, rolloff=6, multistream=True,
                                          streams=[[0, 20, 9], [5, 3, 13]]), "VERTICAL", 10600000)
    assert [line.split()[10:] for line in lines] == [["1", "0", "0"], ["1", "5", "0"]]
    assert [line.split()[6:9] for line in lines] == [["PILOT_AUTO", "FEC_9_10", "16APSK"], ["PILOT_AUTO", "FEC_3_5", "QPSK"]]
    assert all(line.split()[4] == "DVB-S2X" for line in lines)  # 5 % rolloff


def test_output_gives_each_carrier_once_and_follows_progress():
    output = bssilabs.Output("VERTICAL", 10600000)
    first = b"PROGRESS sweep 1300000 200000 550000\nLOCK " + json.dumps(carrier()).encode()
    results, progress = output.feed(first[:40])
    assert results == [] and progress == ("sweep", 1300000, 200000, 550000)
    results, progress = output.feed(first[40:] + b"\nTRACE {\"levels\":[1,2]}\nSPECTRUM capture 3 24\n")
    assert len(results) == 1 and progress == ("capture", 0, 3, 24)
    assert output.take_trace() == {"levels": [1, 2]} and output.take_trace() is None
    assert output.band is None
    output.feed(b'VIEW {"first":1100028,"step":52,"levels":[0,5,900]}\n')
    assert output.band == {"first": 1100028, "step": 52, "levels": [0, 5, 900]}
    final = json.dumps([carrier(), carrier(frequency=1500000)]).encode() + b"\n"
    results, progress = output.feed(b"Final [Carrier(...)] total seconds 10\n" + final)
    assert [line.split()[2] for line in results] == ["12100000"] and progress is None
    assert len(output.seen) == 2


def test_output_keeps_the_last_message_for_errors():
    output = bssilabs.Output("VERTICAL", 10600000)
    output.feed(b"SPECTRUM_RESULT 11 0 172708\nLOCK not json\nPrevious DVB tuning thread is still active\n")
    assert output.message == "Previous DVB tuning thread is still active"


def test_scan_command(monkeypatch):
    cmd = bssilabs.scan_command(1, 1100000, 1650000, 200, 60000, True, False, [["quiet", 25]], assist=True)
    assert cmd[1].endswith("candidate_scan.py")
    assert cmd[2:6] == ["1100000", "1650000", "200", "60000"]
    assert cmd[6:11] == ["--reserved", "--recover", "--band-trace", "--slot", "1"]
    assert "--spectrum-assist" in cmd and "--tone" in cmd and "--horizontal" not in cmd
    assert json.loads(cmd[cmd.index("--switch-steps") + 1]) == [["quiet", 25]]
    cmd = bssilabs.scan_command(0, 900000, 2300000, 50, 70000, False, True, [])
    assert cmd[2:6] == ["950000", "2150000", "100", "60000"] and "--horizontal" in cmd and "--switch-steps" not in cmd
    assert bssilabs.scan_command(0, 2200000, 2300000, 1000, 45000, False, False, []) is None
    assert "--feed-search" in bssilabs.scan_command(0, 1100000, 1650000, 1000, 45000, False, False, [], feeds=True)
    assert "--feed-search" not in bssilabs.scan_command(0, 1100000, 1650000, 200, 45000, False, False, [], feeds=True)
    assist = bssilabs.scan_command(0, 1100000, 1650000, 1000, 45000, False, False, [], assist=True, feeds=True)
    assert "--spectrum-assist" in assist and "--feed-search" not in assist
    assert bssilabs.scan_command(0, 1100000, 1650000, 45000, 45000, False, False, []) is None


def test_capable_checks_the_driver_once(monkeypatch):
    calls = []
    monkeypatch.setattr(bssilabs, "_measured", None)
    monkeypatch.setattr(bssilabs.candidate_scan, "measured_module", lambda: calls.append(1) or True)
    monkeypatch.setattr(bssilabs.candidate_scan, "hardware", lambda: bssilabs.candidate_scan.HARDWARE[1])
    assert not bssilabs.capable("AVL62X1") and calls == []
    assert bssilabs.capable("Si2166D") and bssilabs.capable("Si2166D") and calls == [1]


def value(item):
    return SimpleNamespace(value=item)


SEC = SimpleNamespace(**{name: value(number) for name, number in dict(
    delay_after_continuous_tone_disable_before_diseqc=25, delay_after_change_voltage_before_switch_command=20,
    delay_after_enable_voltage_before_switch_command=200, delay_after_toneburst=50, delay_between_diseqc_repeats=120,
    delay_after_last_diseqc_command=100, delay_before_sequence_repeat=70).items()})


def advanced_nim(lof="universal_lnb", sats="2608", **lnb):
    settings = dict(lof=lof, lofl=10750, lofh=10750, threshold=10750, increased_voltage=False, diseqcMode="1_2",
                    commitedDiseqcCommand="BB", uncommittedDiseqcCommand="0", toneburst="none", commandOrder="ct",
                    commandOrder1_0="ct", diseqcRepeats="none", sequenceRepeat=False)
    settings.update(lnb)
    lnb_config = SimpleNamespace(**{name: value(item) for name, item in settings.items()})
    sat = SimpleNamespace(lnb=value("3"), voltage=value("polarization"), tonemode=value("band"))
    advanced = SimpleNamespace(sats=value(sats), sat={2608: sat}, lnb={3: lnb_config})
    return SimpleNamespace(config=SimpleNamespace(configMode=value("advanced"), advanced=advanced, diseqc13V=value(False)))


@pytest.fixture
def config_stub(monkeypatch):
    components = types.ModuleType("Components")
    config = types.ModuleType("Components.config")
    config.ConfigNothing = type("ConfigNothing", (), {})
    monkeypatch.setitem(sys.modules, "Components", components)
    monkeypatch.setitem(sys.modules, "Components.config", config)
    return config


def test_route_for_a_universal_lnb_behind_a_switch(config_stub):
    route = bssilabs.find_route([None, advanced_nim()], 1, 2608)
    assert route.lnb == (9750000, 10600000, 11700000, "band", "polarization") and route.c_band_lo is None
    assert route.tone(True) and not route.tone(False)
    assert route.horizontal(True) and not route.horizontal(False)
    steps = route.steps(False, True, SEC)
    assert ("committed", 0xf0 | 3 << 2 | 1) in steps and steps[0] == ("quiet", 25) and steps[1] == ("power", 200)


def test_route_for_c_band_and_user_defined_lnbs(config_stub):
    route = bssilabs.find_route([advanced_nim(lof="c_band", commitedDiseqcCommand="none")], 0, 2608)
    assert route.lnb[:3] == (5150000,) * 3 and route.c_band_lo == {None: 5150} and route.steps(True, False, SEC) == []
    route = bssilabs.find_route([advanced_nim(lof="c_band_bandstack")], 0, 2608)
    assert route.c_band_lo == {"V": 5150, "H": 5750} and route.lnb[4] == "polarization"
    route = bssilabs.find_route([advanced_nim(lof="user_defined", lofl=5750, lofh=5750, threshold=5750)], 0, 2608)
    assert route.lnb[:3] == (5750000,) * 3 and route.c_band_lo == {None: 5750}
    route = bssilabs.find_route([advanced_nim(lof="user_defined")], 0, 2608)
    assert route.lnb[:3] == (10750000,) * 3 and route.c_band_lo is None


def test_no_route_for_setups_the_worker_cannot_reproduce(config_stub):
    assert bssilabs.find_route([advanced_nim(increased_voltage=True)], 0, 2608) is None
    assert bssilabs.find_route([advanced_nim(increased_voltage=True)], 0, 2608, True) == bssilabs.find_route([advanced_nim()], 0, 2608)
    assert bssilabs.find_route([advanced_nim(lof="user_defined", lofl=9750, lofh=10600)], 0, 2608) is None
    assert bssilabs.find_route([advanced_nim(lof="unicable")], 0, 2608) is None
    assert bssilabs.find_route([advanced_nim(diseqcMode="unicable_user")], 0, 2608) is None
    nim = advanced_nim()
    nim.config.advanced.lnb[3] = config_stub.ConfigNothing()
    assert bssilabs.find_route([nim], 0, 2608) is None
    assert bssilabs.find_route([SimpleNamespace(config=SimpleNamespace(configMode=value("nothing")))], 0, 2608) is None


def test_route_follows_a_tuner_set_equal_to_another(config_stub):
    linked = SimpleNamespace(config=SimpleNamespace(configMode=value("equal"), connectedTo=value("1")))
    assert bssilabs.find_route([linked, advanced_nim()], 0, 2608).lnb[0] == 9750000


def test_simple_route(config_stub):
    port = lambda position: SimpleNamespace(orbital_position=position)
    simple = SimpleNamespace(configMode=value("simple"), diseqcMode=value("diseqc_a_b"), diseqcA=port(2590),
                             diseqcB=port(2608), simpleDiSEqCSetVoltageTone=value(True),
                             simpleDiSEqCSetCircularLNB=value(False), diseqc13V=value(False))
    route = bssilabs.find_route([SimpleNamespace(config=simple)], 0, 2608)
    assert route.switch.committed == 1 and route.lnb == (9750000, 10600000, 11700000, "band", "polarization")
    assert bssilabs.find_route([SimpleNamespace(config=simple)], 0, 1234) is None


# --- spectrum screen helpers ----------------------------------------------------

def test_spectrum_views_and_worker_command():
    lnb = (9750000, 10600000, 11700000, "band", "polarization")
    views = spectrumview.band_views(lnb)
    assert [(view["pol"], view["high_band"], view["low"], view["high"]) for view in views] == [
        ("V", False, 950000, 1950000), ("V", True, 1100000, 2150000),
        ("H", False, 950000, 1950000), ("H", True, 1100000, 2150000)]
    views.sort(key=lambda view: spectrumview.first_view_order(view, "H", 11700000))
    assert (views[0]["pol"], views[0]["high_band"]) == ("H", True)
    cmd = spectrumview.worker_command("/x/candidate_scan.py", views[0], 1, lnb, [["quiet", 25]], fine=(1405000, 1431000))
    assert cmd[2:4] == ["1405000", "1431000"] and "--fine" in cmd and "--tone" in cmd and "--horizontal" in cmd
    c_band = spectrumview.band_views((5150000,) * 3 + ("off", "polarization"), {None: 5150})
    assert c_band[0]["inverted"] and (c_band[0]["start"], c_band[0]["stop"]) == (3400000, 4200000)


def shown(views):
    return [(view["pol"], view["high_band"], view["start"] // 1000, view["stop"] // 1000) for view in views]


def test_spectrum_views_follow_the_scan_range():
    universal = (9750000, 10600000, 11700000, "band", "polarization")
    whole = shown(spectrumview.band_views(universal))
    # The full Ku range changes nothing; a high-band range drops the low band.
    assert shown(spectrumview.band_views(universal, limits=(10700000, 12750000))) == whole
    high = [("V", True, 11700, 12200), ("H", True, 11700, 12200)]
    assert shown(spectrumview.band_views(universal, limits=(11700000, 12200000))) == high
    assert shown(spectrumview.band_views(universal, limits=(12200000, 11700000))) == high  # start above stop
    assert shown(spectrumview.band_views(universal, limits=(11000000, 12000000))) == [
        ("V", False, 11000, 11700), ("V", True, 11700, 12000), ("H", False, 11000, 11700), ("H", True, 11700, 12000)]
    # A range the LNB cannot receive, or an empty one, still opens the whole bands.
    assert shown(spectrumview.band_views(universal, limits=(3400000, 4200000))) == whole
    assert shown(spectrumview.band_views(universal, limits=(11700000, 11700000))) == whole
    single = (10750000,) * 3 + ("off", "polarization")
    views = spectrumview.band_views(single, limits=(11700000, 12200000))
    assert shown(views) == [("V", False, 11700, 12200), ("H", False, 11700, 12200)]
    assert (views[0]["low"], views[0]["high"]) == (950000, 1450000)


def test_spectrum_c_band_views_follow_the_scan_range():
    lnb = (5150000,) * 3 + ("off", "polarization")
    views = spectrumview.band_views(lnb, {None: 5150}, c_band=(3700000, 4000000))
    assert shown(views) == [("V", False, 3700, 4000), ("H", False, 3700, 4000)]
    assert views[0]["inverted"] and (views[0]["low"], views[0]["high"]) == (1150000, 1450000)
    assert shown(spectrumview.band_views(lnb, {None: 5150}, c_band=(4000000, 3700000))) == shown(views)
    # 5750 oscillator: the tuner reaches 3600-4800 MHz, beyond the default 4200.
    assert shown(spectrumview.band_views(lnb, {None: 5750}))[0] == ("V", False, 3600, 4200)
    assert shown(spectrumview.band_views(lnb, {None: 5750}, c_band=(3625000, 4800000)))[0] == ("V", False, 3625, 4800)
    # Band-stacked: each polarisation is cut to what its own oscillator reaches.
    stack = {"V": 5150, "H": 5750}
    assert shown(spectrumview.band_views(lnb, stack, c_band=(3625000, 4800000))) == [
        ("V", False, 3625, 4200), ("H", False, 3625, 4800)]
    assert shown(spectrumview.band_views(lnb, stack, c_band=(4300000, 4800000))) == [("H", False, 4300, 4800)]
    # An empty or unreachable range still opens the default band.
    default = shown(spectrumview.band_views(lnb, {None: 5150}))
    assert shown(spectrumview.band_views(lnb, {None: 5150}, c_band=(3700000, 3700000))) == default
    assert shown(spectrumview.band_views(lnb, {None: 5150}, c_band=(4500000, 4800000))) == default


def test_plugin_wiring():
    engine = (SRC / "bsengine.py").read_text()
    assert "self.silabs_cmd = self.silabsCommand(" in engine
    assert "if not self.cmd and (self.octagon_live or self.silabs_cmd):" in engine
    assert "bssilabs.Worker(self.silabs_cmd, self.silabsData, self.silabsClosed, self.silabsTick)" in engine
    assert "self.frontend.closeFrontend() != 0" in engine
    config = (SRC / "bsconfig.py").read_text()
    assert "config.blindscan.silabs_engine = ConfigYesNo(default=True)" in config
    assert "config.blindscan.spectrum_assist = ConfigYesNo(default=False)" in config
    assert "config.blindscan.quick_feeds = ConfigYesNo(default=True)" in config
    assert "self.panel.drawSpectrum(frame, lof * 1000, inverted, self.silabs_output.seen)" in engine
    assert "self.panel.drawBand(band, lof * 1000, inverted, position, self.silabs_output.seen)" in engine
    worker = (SRC / "candidate_scan.py").read_text()
    assert "if args.band_trace:" in worker and worker.index("if args.band_trace:") < worker.index("locks = run(frontend")
    screens = (SRC / "bsscreens.py").read_text()
    assert "def drawBand(self, band, lo, inverted, position, locks, title=None):" in screens
    assert "def drawSpectrum(self, frame, lo, inverted, locks):" in screens and "self.spectrumShown" in screens
    plugin = (SRC / "plugin.py").read_text()
    assert '"menu": self.keySpectrum' in plugin and 'name="key_menu"' in plugin
    screen = (SRC / "spectrumview.py").read_text()
    assert "set_scan_status(self.feid" in screen and "clear_scan_status(self.feid)" in screen
    assert "def shown" not in screen  # Screen keeps a bool of that name


def test_ustym4kpro_scans_the_octagon_way_under_its_own_name():
    config = (SRC / "bsconfig.py").read_text()
    assert 'OCTAGON_DRIVER = BOX_NAME.startswith("sf8008") or (BOX_NAME == "ustym4kpro" and fileExists("/usr/bin/octagon-blindscan"))' in config
    first_branch = config[config.index('elif fileExists("/proc/stb/info/boxtype") and not fileExists("/proc/stb/info/hwmodel")'):config.index('elif fileExists("/proc/stb/info/model")')]
    assert 'elif BOX_NAME == "ustym4kpro":\n\t\t\tBOX_MODEL = "uclan"' in first_branch
    commands = (SRC / "bscommands.py").read_text()
    assert 'elif BOX_NAME.startswith("ustym") and not OCTAGON_DRIVER:' in commands
    assert 'elif OCTAGON_DRIVER or BOX_NAME == "sf4008":' in commands
    assert commands.index('and not OCTAGON_DRIVER') < commands.index('elif OCTAGON_DRIVER or')
    assert "not OCTAGON_DRIVER:" in (SRC / "bsengine.py").read_text()
    # No "manufacturer or hardware" choice in front of the screen, as on the SF8008.
    assert 'if BOX_MODEL not in ("octagon", "abcom") and not OCTAGON_DRIVER and have_Support_Blindscan' in (SRC / "plugin.py").read_text()


def test_ustym4kpro_module_uses_the_sf8008_hardware_entry():
    octagon = entry("hi-dvb.ko")
    assert "5e759c9bf3a4bf2db9d6b2ec6cb7433185e50ccb9c8a6973899d4beaaabbbc33" in octagon.hashes
    # The driver with the kHz tuner PLL for narrow carriers, under both names.
    assert "a8f78c65af9438d641a5856fe045946fa5e1114cc9540b7f98f13f6207c8f2d5" in octagon.hashes
    assert "ba5792f75fae9a4cf654ff1c2ee7b57700016926cad64052135b556aeec55f42" in octagon.hashes
    engine = (SRC / "bsengine.py").read_text()
    assert "if status == bssilabs.candidate_scan.UNAVAILABLE:" in engine
    assert "self.prepareScanData(*self.silabs_step)" in engine
    assert 'getattr(self, "silabs_unavailable", False)' in engine
