# -*- coding: utf-8 -*-
"""
bsdropped.py - TNAP blindscan: human-readable log of carriers the driver dropped.

The patched SF8008 hi-dvb.ko (AVL62X1) no longer reports carriers that fail
blindscan confirmation. For each one it prints, instead:

    bs_drop: <IF kHz> <symbol rate S/s> <standard 0=DVB-S 1=DVB-S2>

and for each carrier it does keep:

    confirmed: <IF kHz> symrate <S/s> ...

The driver cannot know the satellite, polarisation or LNB LOF, so this module
does the rest from the plugin side:

    1. mark_pass()  - just before each octagon-blindscan run, writes a unique
                      marker into the kernel log via /dev/kmsg
    2. collect_pass() - right after the run, reads dmesg from that marker on,
                      converts IF to transponder frequency with the pass's LOF,
                      and drops any "dropped" carrier that the same pass later
                      confirmed anyway (overlapping blindscan windows give a
                      rejected carrier a second chance)
    3. DroppedReport - accumulates passes for one satellite and writes
                      /tmp/blindscan_dropped_<satellite>.txt

No enigma2 imports, so it can be unit-tested off the box.
"""

import os
import re
import time
import subprocess

REPORT_DIR = "/tmp"
_WIDTH = 100

_MARK_RE = re.compile(r"TNAP-BS-MARK (\S+)")
_DROP_RE = re.compile(r"bs_drop: (\d+) (\d+) (\d+)")
_CONF_RE = re.compile(r"confirmed: (\d+) symrate (\d+)")


def _read_dmesg():
	try:
		return subprocess.check_output(["dmesg"]).decode("utf-8", "replace").splitlines()
	except Exception:
		return []


def mark_pass():
	"""Write a unique marker to the kernel log. Returns the marker id
	(pass it to collect_pass), or None if /dev/kmsg is not writable -
	collect_pass then falls back to the whole buffer."""
	tag = "%d-%d" % (os.getpid(), int(time.time() * 1000))
	try:
		with open("/dev/kmsg", "w") as f:
			f.write("TNAP-BS-MARK %s\n" % tag)
		return tag
	except Exception:
		return None


def _if_to_freq(lof_mhz, if_khz, inverted=None):
	"""Same conversion octagon-blindscan applies: Ku = LOF + IF, C = LOF - IF.
	inverted=True/False forces the direction (the engine knows the LNB);
	None guesses from the LOF."""
	lof_khz = int(lof_mhz) * 1000
	if inverted is not None:
		return lof_khz - if_khz if inverted else lof_khz + if_khz
	if lof_khz > 5000000 and lof_khz < 10000000 and lof_khz - if_khz < 5000000:
		return lof_khz - if_khz  # C-band (inverted spectrum)
	return lof_khz + if_khz


def collect_pass(tag, lof_mhz, lines=None, inverted=None, confirmed_out=None):
	"""Dropped carriers for one octagon-blindscan pass.

	Returns a list of dicts: freq_khz (transponder), if_khz, sr (S/s), std
	('DVB-S'/'DVB-S2'/'?'). Carriers later confirmed in the same pass are
	removed."""
	if lines is None:
		lines = _read_dmesg()
	start = 0
	if tag:
		for i, l in enumerate(lines):
			m = _MARK_RE.search(l)
			if m and m.group(1) == tag:
				start = i + 1
	drops, confirmed = [], []
	for l in lines[start:]:
		m = _DROP_RE.search(l)
		if m:
			drops.append((int(m.group(1)), int(m.group(2)), int(m.group(3))))
			continue
		m = _CONF_RE.search(l)
		if m:
			confirmed.append((int(m.group(1)), int(m.group(2))))
	if confirmed_out is not None:
		confirmed_out.extend(confirmed)

	out, seen = [], []
	for if_khz, sr, std in drops:
		# rescued by a later confirmation of the same carrier?
		rescued = False
		for c_if, c_sr in confirmed:
			win = max(150, min(sr, c_sr) // 2000)  # half the smaller SR, in kHz
			if abs(c_if - if_khz) <= win and abs(c_sr - sr) <= max(sr, c_sr) // 10:
				rescued = True
				break
		if rescued:
			continue
		# same carrier dropped twice (overlapping windows): list once
		dup = False
		for s_if, s_sr in seen:
			if abs(s_if - if_khz) <= max(150, sr // 2000) and abs(s_sr - sr) <= max(sr, s_sr) // 10:
				dup = True
				break
		if dup:
			continue
		seen.append((if_khz, sr))
		out.append({
			"if_khz": if_khz,
			"freq_khz": _if_to_freq(lof_mhz, if_khz, inverted),
			"sr": sr,
			"std": {0: "DVB-S", 1: "DVB-S2"}.get(std, "?"),
		})
	return out


def _safe_name(s):
	s = re.sub(r"[^A-Za-z0-9.+-]+", "_", s).strip("_")
	return s or "satellite"


class DroppedReport(object):
	"""One satellite's dropped-carrier report.

	    rep = DroppedReport("101.0W Ku-band T9S/T16 & SES 1", tuner="Tuner B: AVL62X1")
	    tag = mark_pass()
	    ... run octagon-blindscan for V / high band ...
	    rep.add_pass("V", "high", lof_mhz=10600, tag=tag)
	    ...
	    path = rep.write()
	"""

	def __init__(self, satellite, tuner="", orbpos=None):
		self.satellite = satellite
		self.tuner = tuner
		self.orbpos = orbpos  # enables the machine-readable copy for Satfinder
		self.started = time.localtime()
		self.passes = []  # (pol, band, lof, [drops])
		self.confirmed = {}  # (pol, band) -> [(if_khz, sr)] confirmed in any pass

	def add_pass(self, pol, band, lof_mhz, tag, lines=None, inverted=None):
		conf = self.confirmed.setdefault((pol, band), [])
		drops = collect_pass(tag, lof_mhz, lines, inverted, conf)
		self.passes.append((pol, band, lof_mhz, drops))
		return drops

	def _confirmedElsewhere(self, pol, band, d):
		# Dual symbol rate scans run each window twice; a carrier dropped in
		# one pass but confirmed in the other was not lost, so leave it out.
		for c_if, c_sr in self.confirmed.get((pol, band), []):
			win = max(150, min(d["sr"], c_sr) // 2000)
			if abs(c_if - d["if_khz"]) <= win and abs(c_sr - d["sr"]) <= max(d["sr"], c_sr) // 10:
				return True
		return False

	def droppedCount(self):
		return len(self._rows())

	def _rows(self):
		rows, seen = [], []
		for pol, band, lof, drops in self.passes:
			for d in drops:
				if self._confirmedElsewhere(pol, band, d):
					continue
				key = (pol, band)
				if any(k == key and abs(f - d["if_khz"]) <= max(150, d["sr"] // 2000) for k, f in seen):
					continue  # same carrier dropped by both passes
				seen.append((key, d["if_khz"]))
				rows.append((d["freq_khz"], pol, d, band, lof))
		rows.sort(key=lambda r: (r[0], r[1]))
		return rows

	def path(self):
		return os.path.join(REPORT_DIR, "blindscan_dropped_%s.txt" % _safe_name(self.satellite))

	def render(self):
		rows = self._rows()

		L = []
		L.append("=" * _WIDTH)
		L.append("TNAP  BLINDSCAN  -  DROPPED  CARRIERS".center(_WIDTH))
		L.append("=" * _WIDTH)
		L.append("  Created ................ %s" % time.strftime("%A, %B %d, %Y at %H:%M:%S", self.started))
		L.append("  Satellite .............. %s" % self.satellite)
		if self.tuner:
			L.append("  Tuner .................. %s" % self.tuner)
		L.append("  Passes ................. %d" % len(self.passes))
		L.append("  Dropped carriers ....... %d" % len(rows))
		L.append("=" * _WIDTH)
		L.append("")
		L.append("  These carriers were detected by the blindscan spectrum search but did not")
		L.append("  confirm (the demodulator could not lock them within the confirm window), so")
		L.append("  they were left out of the scan results. Many are noise or occasional feeds")
		L.append("  that were off; some may be real carriers worth a manual tune.")
		L.append("")
		L.append("  %-4s %-14s %-5s %-12s %-8s %-6s %s" % ("#", "Frequency MHz", "Pol", "SR kS/s", "System", "Band", "LNB IF MHz"))
		L.append("  " + "-" * (_WIDTH - 4))
		for n, (f, pol, d, band, lof) in enumerate(rows, 1):
			L.append("  %-4d %-14s %-5s %-12s %-8s %-6s %s" % (
				n, "%.3f" % (f / 1000.0), pol, "%.3f" % (d["sr"] / 1000.0),
				d["std"], band, "%.3f" % (d["if_khz"] / 1000.0)))
		if not rows:
			L.append("  (none - every detected carrier confirmed)")
		L.append("")
		L.append("=" * _WIDTH)
		return "\n".join(L) + "\n"

	def xmlPath(self):
		# Deliberately NOT "blindscan_*.xml": Satfinder's blue key loads every
		# /tmp/blindscan_*.xml as a scan result, and these are not results.
		return os.path.join(REPORT_DIR, "bsdropped_%s.xml" % _safe_name(self.satellite))

	def renderXml(self):
		"""Same schema as the blindscan XML, so Satfinder can tune from it.
		Modulation and FEC were never decoded (the carrier did not confirm), so
		they are written as QPSK / Auto - the AVL62X1 tune path ignores both."""
		pol_num = {"H": 0, "V": 1, "L": 2, "R": 3}
		esc = lambda t: t.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
		L = ['<?xml version="1.0" encoding="iso-8859-1"?>',
			"<!-- TNAP blindscan: carriers detected but dropped at confirmation, %s -->" % time.strftime("%Y-%m-%d %H:%M:%S", self.started),
			"<satellites>",
			'\t<sat name="%s" flags="0" position="%d">' % (esc(self.satellite), int(self.orbpos))]
		for f, pol, d, band, lof in self._rows():
			sr = (d["sr"] + 500) // 1000 * 1000
			system = 1 if d["std"] == "DVB-S2" else 0
			L.append('\t\t<transponder frequency="%d" symbol_rate="%d" polarization="%d" fec_inner="0" system="%d" modulation="1" />'
				% (f, sr, pol_num.get(pol, 0), system))
		L += ["\t</sat>", "</satellites>", ""]
		return "\n".join(L)

	def write(self):
		p = self.path()
		try:
			with open(p, "w") as f:
				f.write(self.render())
		except Exception:
			return None
		if self.orbpos is not None:
			x = self.xmlPath()
			try:
				if self._rows():
					with open(x, "w") as f:
						f.write(self.renderXml())
				elif os.path.exists(x):
					os.remove(x)  # nothing dropped this time: no stale list for Satfinder
			except Exception:
				pass
		return p
