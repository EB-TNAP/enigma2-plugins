# -*- coding: utf-8 -*-
"""The measured spectrum on the scan and result screens of AVL62X1 inputs."""
import importlib
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
STUBS = ("enigma", "Components", "Components.config", "Components.NimManager", "Components.TuneTest", "Components.ActionMap",
	"Components.ConfigList", "Components.Label", "Components.ScrollLabel", "Components.Sources", "Components.Sources.CanvasSource",
	"Components.Sources.StaticText", "Screens", "Screens.MessageBox", "Screens.Screen")
PACKAGE = "BlindscanSpectrumTest"


@pytest.fixture
def modules(monkeypatch):
	for name in STUBS:
		monkeypatch.setitem(sys.modules, name, MagicMock())
	sys.modules["Components.ConfigList"].ConfigListScreen = type("ConfigListScreen", (), {})
	sys.modules["Screens.Screen"].Screen = type("Screen", (), {})
	size = sys.modules["enigma"].getDesktop.return_value.size.return_value
	size.width.return_value, size.height.return_value = 1920, 1080
	parm = sys.modules["enigma"].eDVBFrontendParametersSatellite
	parm.Polarisation_Horizontal, parm.Polarisation_Vertical = 0, 1
	parm.Polarisation_CircularLeft, parm.Polarisation_CircularRight = 2, 3
	package = types.ModuleType(PACKAGE)
	package.__path__ = [str(SRC)]
	package._ = lambda text: text
	monkeypatch.setitem(sys.modules, PACKAGE, package)
	for name in ("bsconfig", "bsdriver", "bschips", "bscommands", "bsverify", "bsseek", "bssignalmonitor", "bsdropped"):
		monkeypatch.setitem(sys.modules, PACKAGE + "." + name, MagicMock())
	engine = importlib.import_module(PACKAGE + ".bsengine")
	screens = importlib.import_module(PACKAGE + ".bsscreens")
	yield SimpleNamespace(engine=engine, screens=screens)
	for name in [name for name in sys.modules if name.startswith(PACKAGE)]:
		del sys.modules[name]


class Canvas:
	def __init__(self):
		self.lines, self.texts, self.fills = [], [], []

	def line(self, *args):
		self.lines.append(args)

	def fill(self, *args):
		self.fills.append(args)

	def writeText(self, *args):
		self.texts.append(args[7])

	def flush(self):
		pass


VIEW = {"first": 1550000.0, "step": 1000.0, "levels": [0] * 100 + [1200] * 30 + [0] * 146}


@pytest.fixture
def scan(modules, monkeypatch):
	engine = modules.engine
	calls = []
	route = SimpleNamespace(lnb=(5750000,) * 3 + ("off", "polarization"), steps=lambda *args: [["quiet", 25]])
	monkeypatch.setattr(engine.avl_spectrum, "capable", lambda name, slot: True)
	monkeypatch.setattr(engine.avl_spectrum, "ignores_raised_voltage", lambda: True)
	monkeypatch.setattr(engine.bssilabs, "find_route", lambda *args: route)

	class Scan(engine.BlindscanEngineMixin):
		def __init__(self):
			self.scan_nims = SimpleNamespace(value="0")
			self.feid, self.orb_position, self.scan_aborted, self.full_data = 0, 2630, False, ""
			self.universal_lo_freq = {"low": 9750, "high": 10600}
			self.session = MagicMock()
			self.session.nav.getRecordings.return_value = []
			self.panel = MagicMock()
			self.silabs_step = ((2630, "97W"), "vertical", "low", False)
			self.frontend = MagicMock()

		def droppedPassLof(self, pol, band):
			return 5750, True

		def droppedPolLetter(self, pol):
			return "H" if pol == "horizontal" else "V"

		def releaseFrontend(self):
			calls.append("release")

		def prepareScanData(self, *step):
			calls.append(step)

		def command(self, pol="vertical"):
			return self.spectrumCommand((2630, "97W"), pol, "low", {"horizontal": 0, "vertical": 1}, {"low": 0, "high": 1}, 1550, 1825)

	scan = Scan()
	scan.calls = calls
	scan.resetSpectrum()
	return scan


def test_each_step_is_measured_once_and_then_searched(scan):
	cmd = scan.command()
	assert cmd[2:4] == ["1550000", "1825000"] and "--spectrum-view" in cmd and "--horizontal" not in cmd
	scan.silabsData(b"SPECTRUM capture 2 5\nVIEW " + json.dumps(VIEW).encode() + b"\n")
	assert scan.step_line == "Measuring spectrum window 2 of 5"
	scan.silabsClosed(0)
	assert scan.calls == ["release", scan.silabs_step]  # the step starts over
	assert scan.command() is None  # now with the vendor tool
	band, lo, inverted, position, locks, title = scan.panel.drawBand.call_args[0]
	assert (band, lo, inverted, position, locks, title) == (VIEW, 5750000, True, None, [], "Spectrum V")
	assert "--horizontal" in scan.command("horizontal")  # the other polarisation has its own


@pytest.mark.parametrize("output,status", [(b"", 1), (b"", 77), (b"No spectrum at 1600000 kHz\n", 1), (b"VIEW " + json.dumps(VIEW).encode() + b"\n", 1)],
	ids=["silent", "not available", "no window", "died after the trace"])
def test_a_failed_measurement_is_said_and_the_scan_goes_on(scan, output, status):
	scan.command()
	scan.silabsData(output)
	scan.silabsClosed(status)
	assert scan.calls == ["release", scan.silabs_step]
	assert scan.command() is None
	scan.panel.drawBand.assert_not_called()
	scan.panel.drawNoSpectrum.assert_called_once()
	assert scan.panel.drawNoSpectrum.call_args[0][1] == ("No spectrum at 1600000 kHz" if b"No sp" in output else "")
	assert scan.measuredSpectrum([]) == []


def test_a_tuner_that_is_not_handed_over_or_a_recording_does_not_stop_the_scan(scan):
	scan.silabs_cmd = scan.command()
	scan.frontend.closeFrontend.return_value = -1
	scan.silabsLaunch()
	assert scan.calls == ["release", scan.silabs_step]
	scan.session.nav.getRecordings.return_value = [1]
	assert scan.command("horizontal") is None
	assert scan.panel.drawNoSpectrum.called


def test_a_cancelled_scan_does_not_start_again(scan):
	scan.command()
	scan.scan_aborted = True
	scan.silabsClosed(143)
	assert scan.calls == ["release"]


def test_carriers_are_marked_where_the_tuner_found_them(scan):
	scan.command()
	scan.silabsData(b"VIEW " + json.dumps(VIEW).encode() + b"\n")
	scan.silabsClosed(0)
	scan.command()
	tail = " DVB-S2 INVERSION_AUTO PILOT_AUTO FEC_5_6 8PSK ROLLOFF_20\n"
	scan.full_data = "OK VERTICAL 11490904 14999000" + tail + "OK VERTICAL 11300000 34288000 DVB"
	scan.markSpectrum()
	assert scan.spectrum_current["locks"] == [(1740904, 14999)]  # the unfinished line waits
	drawn = scan.panel.drawBand.call_count
	scan.markSpectrum()
	assert scan.panel.drawBand.call_count == drawn


def test_the_result_screen_gets_the_listed_transponders(scan):
	scan.command()
	scan.silabsData(b"VIEW " + json.dumps(VIEW).encode() + b"\n")
	scan.silabsClosed(0)
	def tp(frequency, polarisation):
		return SimpleNamespace(frequency=frequency, symbol_rate=14999000, polarisation=polarisation, Polarisation_Horizontal=0, Polarisation_CircularLeft=2)
	segments = scan.measuredSpectrum([tp(4009096, 1), tp(4009096, 1), tp(4010180, 0), tp(3700000, 1)])
	assert [segment["locks"] for segment in segments] == [[(1740904, 14999)]]
	scan.orb_position = 2590
	assert scan.measuredSpectrum([]) == []
	scan.spectrum_capable = False
	assert scan.measuredSpectrum([]) is None  # other tuners keep their signal graph


def state(modules, **values):
	screen = modules.screens.BlindscanState.__new__(modules.screens.BlindscanState)
	canvas = Canvas()
	type(screen).__getitem__ = lambda self, name: canvas
	screen.__dict__.update(values)
	return screen, canvas


def segment(pol="V", first=1550000.0, lo=5750000, inverted=True, locks=()):
	return dict(pol=pol, band=dict(VIEW, first=first), lo=lo, inverted=inverted, locks=list(locks))


def test_segments_are_drawn_from_the_readings_and_stay_on_the_canvas(modules):
	for segments in ([segment()], [segment(locks=[(1664000, 30000)]), segment("H")],
			[segment(pol, first, lo, False) for pol in "VH" for first, lo in ((1000000.0, 9750000), (1100000.0, 10600000))]):
		screen, canvas = state(modules)
		screen.drawSegments(segments)
		assert all(0 <= x < 760 and 0 <= y < 254 for line in canvas.lines for x, y in (line[:2], line[2:4]))
		assert all(x >= 0 and y >= 0 and x + w <= 760 and y + h <= 254 for x, y, w, h, _color in canvas.fills)
	screen, canvas = state(modules)
	screen.drawSegments([segment(locks=[(1664000, 30000)])])
	trace = [line for line in canvas.lines if line[4] == 0x55c8ed]
	top = min(min(line[1], line[3]) for line in trace)
	high = [line[0] for line in trace if line[1] == top]
	mark = [fill for fill in canvas.fills if fill[4] == 0x6ee5a1][0]
	assert min(high) < mark[0] < max(high)  # the mark stands on the carrier, mirrored alike
	assert canvas.texts[-3:] == ["3925", "MHz", "4200"]


def test_without_a_measurement_nothing_but_text_is_drawn(modules):
	screen, canvas = state(modules, spectrumHeld=True, spectrumSegments=[], finished=True)
	screen._graphRestoreInitial()
	assert canvas.texts == ["The spectrum was not measured."] and not canvas.lines and len(canvas.fills) == 1
