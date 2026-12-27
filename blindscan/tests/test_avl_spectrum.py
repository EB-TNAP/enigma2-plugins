"""Availink AVL62X1 spectrum worker: only measured readings may reach the screen."""
import importlib
import json
import math
import random
import sys
import types
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
package = types.ModuleType("Blindscan")
package.__path__ = [str(SRC)]
sys.modules.setdefault("Blindscan", package)
avl = importlib.import_module("Blindscan.avl_spectrum")
spectrumview = importlib.import_module("Blindscan.spectrumview")

SPACING = 120600000 / 4096 / 1000


def sky(khz):
	"""True level in dB: noise with one wide and one narrow carrier."""
	return 12 if abs(khz - 1670000) < 17000 else 9 if abs(khz - 1741000) < 500 else 0


class Chip(avl.Frontend):
	"""The registers the worker uses, with the handshake seen on the OS mio 4K."""

	def __init__(self, entry=avl.BOARDS["osmio4k"], broken=()):
		self.board, self.rate, self.spacing = entry, 120600000, SPACING
		self.memory = {avl.MINIMUM_RATE: 750, avl.SEARCH_RANGE: 60}
		self.buffer = [7] * avl.POINTS
		self.waiting = self.running = False
		self.broken = list(broken)
		self.tuned, self.log, self.mistuned = None, [], False
		self.random = random.Random(4)

	def write(self, offset, value, length):
		if avl.BUFFER <= offset < avl.BUFFER + 4 * avl.POINTS:
			self.buffer[(offset - avl.BUFFER) // 4] = value
			return
		self.log.append((offset, value))
		self.memory[offset] = value
		if offset == avl.PSD_READY and value == 0:
			self.waiting = False
		if offset == avl.COMMAND:
			assert not self.waiting, "the firmware takes no command while it waits"
			self.memory[offset] = 0
			self.running = value == avl.BLIND_SCAN
			if self.running and self.memory[avl.CAPTURE]:
				fault = self.broken.pop(0) if self.broken else None
				if fault != "silent":
					self.memory[avl.PSD_READY], self.waiting = 1, True
					if fault != "stale":
						self.measure()

	def measure(self):
		center = self.memory[avl.CENTER] / 1000
		assert self.mistuned or abs(center - self.tuned) < .2, (center, self.tuned)
		center = self.tuned
		gain = self.random.uniform(25, 40)
		for i in range(avl.POINTS):
			offset = i - avl.HALF
			shape = avl.shape_at(offset, self.board.shape) / 100 if abs(offset) <= avl.KEEP else -20
			self.buffer[i] = round(10 ** ((gain + shape + sky(center + offset * SPACING)) / 10))

	def read(self, offset, length):
		if offset >= avl.BUFFER:
			first = (offset - avl.BUFFER) // 4
			return b"".join(value.to_bytes(4, "big") for value in self.buffer[first:first + length // 4])
		return self.memory.get(offset, 0).to_bytes(length, "big")

	def transfer(self, address, data, length=0):
		assert address == self.board.tuner and self.memory[avl.GATE] == 7
		if self.board.kind == "RDA5815M":
			self.registers = dict(getattr(self, "registers", {}))
			self.registers[data[0]] = data[1]
			if data == bytes((4, 0xc3)):
				pll = int.from_bytes(bytes(self.registers[register] for register in (7, 8, 9, 10)), "big")
				self.tuned = pll * 27000 / 2 ** 21
			return b""
		if data[0] == 0 and len(data) == 5:
			fraction = data[2] << 9 | data[3] << 1 | data[4] >> 7
			self.tuned = (data[1] + (fraction - (fraction >> 16 << 17)) / 131072) * 27000
		return b"\x01" * length


@pytest.fixture(autouse=True)
def fast(monkeypatch):
	clock = [0.0]
	monkeypatch.setattr(avl.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
	monkeypatch.setattr(avl.time, "monotonic", lambda: clock[0])


@pytest.mark.parametrize("name", sorted(avl.BOARDS))
def test_the_trace_is_the_sky_and_nothing_else(name, capsys):
	chip = Chip(avl.BOARDS[name])
	assert avl.view(chip, 1550000, 1810000)
	trace = json.loads(capsys.readouterr().out.split("VIEW ")[1])
	assert trace["first"] >= 1550000 and trace["first"] + (len(trace["levels"]) - 1) * trace["step"] <= 1810001
	for index, level in enumerate(trace["levels"]):
		khz = trace["first"] + index * trace["step"]
		if min(abs(abs(khz - 1670000) - 17000), abs(abs(khz - 1741000) - 500)) > 40:
			assert level / 100 == pytest.approx(sky(khz), abs=.35), khz


def test_the_step_is_released_before_the_chip_gets_a_command_and_settings_return():
	chip = Chip()
	before = dict(chip.memory)
	with ExitStack() as stack:
		chip.preserve(stack)
		chip.capture(1200000)
		assert chip.memory[avl.MINIMUM_RATE] == 1000
	assert not chip.waiting and not chip.running and chip.memory[avl.GATE] == 6
	assert chip.memory[avl.CAPTURE] == chip.memory[avl.PSD_READY] == 0
	assert all(chip.memory[key] == value for key, value in before.items())


@pytest.mark.parametrize("fault", ["silent", "stale"])
def test_a_window_without_a_new_measurement_never_gives_a_trace(fault, capsys):
	assert avl.view(Chip(broken=[fault]), 1550000, 1810000)  # measured again
	capsys.readouterr()
	chip = Chip(broken=[None, fault, fault])
	with pytest.raises((RuntimeError, OSError)):
		avl.view(chip, 1550000, 1810000)
	assert "VIEW" not in capsys.readouterr().out
	assert not chip.waiting and not chip.running and chip.memory[avl.CAPTURE] == 0


def test_a_gap_is_not_filled():
	shape = avl.BOARDS["osmio4k"].shape
	flat = [1000] * avl.POINTS
	assert avl.compose([(1000000, flat), (1060000, flat)], 970000, 1090000, SPACING, shape)
	assert avl.compose([(1000000, flat), (1080000, flat)], 970000, 1110000, SPACING, shape) is None
	assert avl.compose([(1000000, flat)], 960000, 1030000, SPACING, shape) is None


@pytest.mark.parametrize("low,high", [(950000, 2150000), (1550000, 1825000), (950000, 1450000), (1000000, 1001000), (1000000, 1070000)])
def test_the_windows_cover_every_range(low, high):
	order = avl.centers(low, high, SPACING)
	trace = avl.compose([(center, [0] * avl.POINTS) for center in order], low, high, SPACING, (0,) * 25)
	assert trace["first"] - low < SPACING and high - trace["first"] - (len(trace["levels"]) - 1) * trace["step"] < SPACING + .1
	assert len(trace["levels"]) == math.floor(high / SPACING) - math.ceil(low / SPACING) + 1


def test_only_measured_receivers_are_offered(monkeypatch):
	for name, slot, expected in (("osmio4k", 0, True), ("osmio4k", 1, False), ("osmio4kplus", 0, False), ("sf8008", 1, True), (None, 0, False)):
		monkeypatch.setattr(avl, "board", lambda: avl.BOARDS.get(name))
		assert avl.capable("Availink AVL6261 - TNAP MOD", slot) is expected
		assert not avl.capable("Availink AVL6762", slot)
	assert all(len(entry.shape) * avl.SHAPE_SPACING > avl.KEEP for entry in avl.BOARDS.values())


def test_the_screen_command_is_understood(monkeypatch):
	view = spectrumview.band_views((5750000,) * 3 + ("off", "polarization"), {None: 5750}, c_band=(3925000, 4200000))[1]
	cmd = spectrumview.worker_command("avl_spectrum.py", view, 0, (0, 0, 0, "off", "polarization"), [["quiet", 25]], True)
	seen = []
	monkeypatch.setattr(sys, "argv", cmd[1:])
	monkeypatch.setattr(avl.signal, "signal", lambda *args: None)
	monkeypatch.setattr(avl, "Frontend", lambda stack, *args: seen.append(args) or SimpleNamespace(preserve=lambda stack: None))
	monkeypatch.setattr(avl, "view", lambda frontend, low, high, repeat: seen.append((low, high, repeat)) or True)
	with pytest.raises(SystemExit) as done:
		avl.main()
	assert done.value.code == 0
	assert seen == [(True, 0, False, [["quiet", 25]]), (1550000, 1825000, True)]


@pytest.mark.parametrize("name", sorted(avl.BOARDS))
def test_the_tuner_reaches_every_frequency(name):
	"""1687.5 MHz is 62.5 reference steps: a window there came out 27 MHz off."""
	chip = Chip(avl.BOARDS[name])
	for center in [1687500, 958500, 2146500] + list(range(950000, 2150001, 1237)):
		chip.tune(center)
		assert chip.tuned == pytest.approx(center, abs=.2)


def test_windows_that_disagree_are_refused():
	flat = (0,) * 25
	def window(center, edge):
		return center, [3000 if center + (i - avl.HALF) * SPACING > edge else 1000 for i in range(avl.POINTS)]
	edge = 1025000  # a carrier begins in the middle of the overlap
	assert avl.compose([window(1000000, edge), window(1050000, edge)], 970000, 1080000, SPACING, flat)
	with pytest.raises(RuntimeError, match="do not agree"):
		avl.compose([window(1000000, edge), window(1050000, edge - 27000)], 970000, 1080000, SPACING, flat)


def test_a_worker_with_a_full_pipe_is_ended_after_its_cleanup(tmp_path):
	"""Leaving during a measurement froze the SF8008: the worker waited for a
	reader of its trace and Enigma2 for the end of the worker. Python 3.15
	writes the rest of an interrupted line at exit; the child does the same."""
	import os
	import subprocess
	import sys
	import threading
	done = tmp_path / "tuner-put-back"
	code = ("import os, signal\n"
		"def stop(*args): raise SystemExit(143)\n"
		"signal.signal(signal.SIGTERM, stop)\n"
		"try:\n    os.write(1, b'ready')\n    os.write(1, b'x' * 1000000)\n"
		f"finally:\n    os.write(1, b'x' * 100000)\n    open({str(done)!r}, 'w').close()\n")
	for _ in range(5):
		process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
		assert process.stdout.read(5) == b"ready"
		os.set_blocking(process.stdout.fileno(), False)
		thread = threading.Thread(target=spectrumview.end_worker, args=(process,), daemon=True)
		thread.start()
		thread.join(10)
		stuck = thread.is_alive()
		process.kill()
		assert not stuck and done.exists()
		done.unlink()


@pytest.mark.parametrize("bursts,shown", [(0, True), (1, True), (5, True), (100, False)])
def test_a_carrier_that_comes_and_goes_is_measured_again(bursts, shown, capsys):
	"""11940 V on 99W: two windows meet on a carrier that is not always there."""
	low, high = 1000000, 1100000
	order = avl.centers(low, high, SPACING)
	assert len(order) == 2
	calls = []
	def capture(center):
		calls.append(center)
		on = center == order[1] and (len(calls) + 1) // 2 <= bursts
		edge = (order[0] + order[1]) / 2
		return [3000 if on and center + (i - avl.HALF) * SPACING > edge else 1000 for i in range(avl.POINTS)]
	frontend = SimpleNamespace(capture=capture, spacing=SPACING, board=SimpleNamespace(shape=(0,) * 25))
	if shown:
		trace = avl.sweep(frontend, low, high)
		assert max(trace["levels"]) == 0  # only the windows that agree
		assert len(calls) == 2 * (bursts + 1)
	else:
		with pytest.raises(RuntimeError, match="do not agree"):
			avl.sweep(frontend, low, high)
		assert len(calls) == 2 * (avl.REPEATS + 1)
	assert capsys.readouterr().out.count("SPECTRUM_REPEAT") == min(bursts, avl.REPEATS)
