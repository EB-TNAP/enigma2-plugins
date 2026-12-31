# -*- coding: utf-8 -*-
"""Si2166D inputs scanned by the plugin's own tuner worker (candidate_scan.py).

The worker drives the demodulator and tuner over I2C, so it needs the frontend
closed in enigma2 and selects the LNB input itself. This module holds what the
scan engine and the spectrum screen need to hand a tuner over to it: whether
the receiver qualifies, the LNB supply and switch commands for a satellite,
the worker command line, and its output in the form the engine already reads
from the vendor tools."""
import json
import os
import subprocess
import sys
from dataclasses import dataclass

from . import candidate_scan
from .spectrumview import end_worker
from .switchroute import SwitchRoute, advanced_route, simple_route

POLL_MS = 300

# Si2183 status codes as the worker reports them.
# The DVB-S2X modulations, code rates and roll-off values are named too: Enigma2
# keeps them when it has DVB-S2X as a system, and takes them as automatic when not.
MODULATION = {3: "QPSK", 14: "8PSK", 20: "16APSK", 21: "32APSK", 26: "32APSK",
	23: "8APSK_L", 24: "16APSK_L", 25: "32APSK_L"}
FEC = {1: "FEC_1_2", 2: "FEC_2_3", 3: "FEC_3_4", 4: "FEC_4_5", 5: "FEC_5_6", 7: "FEC_7_8",
	8: "FEC_8_9", 9: "FEC_9_10", 13: "FEC_3_5",
	16: "FEC_13_45", 17: "FEC_9_20", 18: "FEC_8_15", 19: "FEC_11_20", 20: "FEC_5_9", 21: "FEC_26_45",
	22: "FEC_28_45", 23: "FEC_23_36", 24: "FEC_25_36", 25: "FEC_32_45", 26: "FEC_13_18", 27: "FEC_11_15",
	28: "FEC_7_9", 29: "FEC_77_90"}
ROLLOFF = {0: "ROLLOFF_35", 1: "ROLLOFF_25", 2: "ROLLOFF_20", 4: "ROLLOFF_15", 5: "ROLLOFF_10", 6: "ROLLOFF_5"}
PILOT = {0: "PILOT_OFF", 1: "PILOT_ON"}
PLS_GOLD = 1


_measured = None


def capable(tunername):
	"""Whether this receiver's driver is one the worker was measured with."""
	global _measured
	entry = candidate_scan.hardware()
	if entry is None or tunername != entry.name or (entry.hold and not os.path.exists(entry.hold)):
		return False
	if _measured is None:  # hashes the driver file: once per session
		_measured = candidate_scan.measured_module()
	return _measured


@dataclass(frozen=True)
class Route:
	"""How one satellite is reached on one tuner."""
	lnb: tuple        # (low oscillator, high oscillator, switch frequency, tone, voltage), kHz
	switch: SwitchRoute
	command_13v: bool
	c_band_lo: object = None  # {polarisation or None: oscillator MHz} of an inverted LNB

	def tone(self, high_band):
		return self.lnb[3] == "on" or (self.lnb[3] == "band" and high_band)

	def horizontal(self, horizontal):
		return self.lnb[4] == "18V" or (self.lnb[4] == "polarization" and horizontal)

	def steps(self, horizontal, high_band, sec):
		return self.switch.steps(horizontal, high_band, sec, self.command_13v)


def find_route(nim_slots, feid, orb_pos, ignore_raised=False):
	"""The Route for a satellite from the tuner configuration, or None when
	the worker cannot reproduce that setup (unicable, raised LNB voltage, an
	LNB with two oscillators the plugin does not know). ignore_raised is for a
	tuner driver that cannot raise the voltage: the setting changes nothing there."""
	from Components.config import ConfigNothing
	nimconfig = nim_slots[feid].config
	if nimconfig.configMode.value == "equal":
		nimconfig = nim_slots[int(nimconfig.connectedTo.value)].config
	mode = nimconfig.configMode.value
	if mode == "advanced":
		sats = nimconfig.advanced.sats.value
		sat = None
		if sats in ("3605", "3606"):
			import ast
			group = nimconfig.advanced.sat[int(sats)]
			if orb_pos in ast.literal_eval(group.userSatellitesList.value):
				sat = group
		if sat is None:
			sat = nimconfig.advanced.sat[orb_pos]
		lnbnum = int(sat.lnb.value)
		if lnbnum == 0 and sats in ("3601", "3602", "3603", "3604"):
			lnbnum = 65 + int(sats) - 3601
		lnb = nimconfig.advanced.lnb[lnbnum]
		if isinstance(lnb, ConfigNothing) or (lnb.increased_voltage.value and not ignore_raised):
			return None
		lof = lnb.lof.value
		c_band_lo = None
		if lof == "universal_lnb":
			oscillators = (9750000, 10600000, 11700000)
		elif lof == "circular_lnb":
			oscillators = (10750000, 10750000, 10750000)
		elif lof == "c_band_bandstack":  # sec.cpp: V on 5150, H on 5750
			oscillators = (5150000, 5750000, 5450000)
			c_band_lo = {"V": 5150, "H": 5750}
		elif lof in ("c_band", "c_band_5750"):
			freq = 5150 if lof == "c_band" else 5750
			oscillators = (freq * 1000,) * 3
			c_band_lo = {None: freq}
		elif lof == "user_defined" and lnb.lofl.value == lnb.lofh.value:
			oscillators = (lnb.lofl.value * 1000, lnb.lofh.value * 1000, lnb.threshold.value * 1000)
			if lnb.lofl.value in (5150, 5750):
				c_band_lo = {None: lnb.lofl.value}
		else:
			return None
		switch = advanced_route(lnb)
		if switch is None:
			return None
		voltage = "polarization" if lof == "c_band_bandstack" else sat.voltage.value
		return Route((*oscillators, sat.tonemode.value, voltage), switch,
			bool(nimconfig.diseqc13V.value and sat.voltage.value == "polarization"), c_band_lo)
	if mode == "simple":
		diseqc = nimconfig.diseqcMode.value
		switch = simple_route(nimconfig, orb_pos)
		if switch is None:
			return None
		circular = diseqc == "single" and orb_pos in (360, 560) and nimconfig.simpleDiSEqCSetCircularLNB.value
		fixed = diseqc in ("diseqc_a_b", "diseqc_a_b_c_d") and not nimconfig.simpleDiSEqCSetVoltageTone.value
		oscillators = (10750000, 10750000, 10750000) if circular else (9750000, 10600000, 11700000)
		return Route((*oscillators, "off" if fixed else "band", "13V" if fixed else "polarization"), switch,
			bool(nimconfig.diseqc13V.value and not fixed))
	return None


def scan_command(feid, low, high, minimum, maximum, tone, horizontal, steps, assist=False, feeds=False):
	"""Worker arguments for one scan step. low and high are tuner kHz, the
	rates ksym/s. None when the range is outside what the worker takes.

	assist tries the unexplained spectrum peaks after the scan. feeds, for a
	scan from 1000 ksym/s without assist, searches at the spectrum peaks only."""
	low, high = max(candidate_scan.MIN_IF, low), min(candidate_scan.MAX_IF, high)
	minimum, maximum = max(100, minimum), min(60000, maximum)
	if low >= high or minimum >= maximum:
		return None
	cmd = [sys.executable or "/usr/bin/python3", candidate_scan.__file__, str(low), str(high), str(minimum), str(maximum),
		"--reserved", "--recover", "--band-trace", "--slot", str(feid)]
	if assist:
		cmd.append("--spectrum-assist")
	elif feeds and minimum >= 1000:
		cmd.append("--feed-search")
	if tone:
		cmd.append("--tone")
	if horizontal:
		cmd.append("--horizontal")
	if steps:
		cmd.extend(("--switch-steps", json.dumps(steps)))
	return cmd


def is_s2x(standard, constellation, code_rate, rolloff):
	return standard == 9 and (16 <= code_rate <= 29 or rolloff in (4, 5, 6) or constellation in (23, 24, 25, 26))


def result_lines(carrier, polarisation, base):
	"""One worker carrier as the 'OK ...' lines the vendor tools print.

	polarisation is the tool token (HORIZONTAL or VERTICAL) and base the
	oscillator in kHz that the engine assumes for this step. A multistream
	carrier gives one line per input stream."""
	lines = []
	streams = carrier.get("streams") or [(None, carrier["constellation"], carrier["fec"])]
	for isi, constellation, code_rate in streams:
		if carrier["standard"] != 9:
			system = "DVB-S"
		else:
			system = "DVB-S2X" if is_s2x(9, constellation, code_rate, carrier["rolloff"]) else "DVB-S2"
		fields = ["OK", polarisation, str(base + carrier["frequency"]), str(carrier["rate"] * 1000), system,
			"INVERSION_AUTO", "PILOT_AUTO" if isi is not None else PILOT.get(carrier["pilot"], "PILOT_AUTO"),
			FEC.get(code_rate, "FEC_AUTO"), MODULATION.get(constellation, "AUTO"),
			ROLLOFF.get(carrier["rolloff"], "ROLLOFF_AUTO")]
		if isi is not None:
			fields.extend((str(PLS_GOLD), str(isi), "0"))
		lines.append(" ".join(fields))
	return lines


class Output:
	"""Turns the worker's output for one scan step into engine lines.

	feed() takes what arrived and returns (result lines, progress). Each
	carrier is given once, although the worker repeats them all in its last
	line. progress is the newest (phase, tuner kHz, current, total) or None.
	trace holds the newest measured spectrum window until take_trace(), band
	the spectrum of the whole step measured before the search: tuner kHz of
	the first point, kHz per point and levels in hundredths of a dB."""

	def __init__(self, polarisation, base):
		self.polarisation = polarisation
		self.base = base
		self.partial = b""
		self.seen = set()
		self.message = ""
		self.trace = None
		self.band = None

	def take_trace(self):
		trace, self.trace = self.trace, None
		return trace

	def carrier(self, carrier):
		key = (carrier["frequency"], carrier["rate"])
		if key in self.seen:
			return []
		self.seen.add(key)
		return result_lines(carrier, self.polarisation, self.base)

	def feed(self, data):
		lines = (self.partial + data).split(b"\n")
		self.partial = lines.pop()
		results, progress = [], None
		for line in lines:
			try:
				if line.startswith(b"LOCK "):
					results.extend(self.carrier(json.loads(line[5:])))
				elif line.startswith(b"["):
					for carrier in json.loads(line):
						results.extend(self.carrier(carrier))
				elif line.startswith(b"PROGRESS "):
					phase, frequency, current, total = line.split()[1:5]
					progress = (phase.decode("ascii"), int(frequency), int(current), int(total))
				elif line.startswith(b"SPECTRUM "):
					phase, current, total = line.split()[1:4]
					progress = (phase.decode("ascii"), 0, int(current), int(total))
				elif line.startswith(b"TRACE "):
					self.trace = json.loads(line[6:])
				elif line.startswith(b"VIEW "):
					self.band = json.loads(line[5:])
				elif not line.startswith((b"ESTIMATE ", b"UNVERIFIED ", b"SPECTRUM_")) and line.strip():
					self.message = line.decode("utf-8", "replace").strip()
			except (ValueError, KeyError, TypeError):
				continue
		return results, progress


class Worker:
	"""A running tuner worker, used by the engine in place of its console
	container: on_data(bytes) as output arrives, on_close(exit status) once."""

	def __init__(self, cmd, on_data, on_close, on_tick=None):
		from enigma import eTimer
		self.on_data, self.on_close, self.on_tick = on_data, on_close, on_tick
		self.process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
		os.set_blocking(self.process.stdout.fileno(), False)
		self.timer = eTimer()
		self.timer.callback.append(self.poll)
		self.timer.start(POLL_MS, True)

	def read(self):
		chunks = []
		while True:
			try:
				chunk = os.read(self.process.stdout.fileno(), 65536)
			except BlockingIOError:
				break
			if not chunk:
				break
			chunks.append(chunk)
		return b"".join(chunks)

	def poll(self):
		if self.process is None:
			return
		status = self.process.poll()
		data = self.read()
		if data:
			self.on_data(data)
		if self.process is None:  # stopped from the callback
			return
		if status is None:
			if self.on_tick:
				self.on_tick()
			self.timer.start(POLL_MS, True)
			return
		self.process.stdout.close()
		self.process = None
		self.on_close(status)

	def stop(self):
		"""End the worker and wait until it has put the tuner back."""
		self.timer.stop()
		process, self.process = self.process, None
		if process is not None:
			end_worker(process)

	sendCtrlC = stop  # the engine's name for it
