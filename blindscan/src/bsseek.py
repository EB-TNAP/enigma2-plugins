# -*- coding: utf-8 -*-
#
# Driver-based ("hardware") satellite blindscan for receivers that have no
# vendor blindscan binary, only a demod driver with a built-in blind seek
# (AB-COM PULSe 4K / 4K mini, Si2166D). The seek itself runs in
# dmmBlindScan's search engine; the main Blindscan screen hands off to it
# (bsengine.startDriverScan -> dmmBlindScan.DriverScanController).
#
# Background (Pulse 4K test rounds 1-4, Oct 2026):
#  - enigma2 passes a blind tune to the driver as DTV_FREQUENCY = range start,
#    DTV_SYMBOL_RATE = range width in MHz; the driver reports the real carrier.
#  - the driver keeps no seek position between tunes, looks back ~35 MHz, can
#    jump far ahead past carriers, and gives up by itself after ~60 s.
#  - the width does not bound the search, but a narrow width makes the driver
#    give up early, so every seek runs to the end of the band range.

from __future__ import print_function
from Components.config import config, ConfigInteger, ConfigSubsection

from .bsconfig import BOX_MODEL

if not hasattr(config, "misc"):
	config.misc = ConfigSubsection()


def useDriverSeek():
	"""True on receivers whose blindscan is the driver seek planned here."""
	return BOX_MODEL == "abcom"


# Seconds enigma2 waits for one driver-based blindscan seek before treating it as
# "end of range" (read by eDVBFrontend::tune via eConfigManager). Declared here
# so a value in /etc/enigma2/settings is loaded.
if not hasattr(config.misc, "blindscan_tune_timeout"):
	config.misc.blindscan_tune_timeout = ConfigInteger(default=90, limits=(5, 180))

# Hybrid seek (non-Dreambox Si216x drivers, see SeekPlanner): how many extra
# seeks may be spent per band range re-checking stretches the driver jumped
# over. 0 = plain forward seeking (the round-2 method). Test knob for now.
if not hasattr(config.misc, "blindscan_max_gap_seeks"):
	config.misc.blindscan_max_gap_seeks = ConfigInteger(default=8, limits=(0, 50))


class SeekPlanner:
	"""
	Plans driver-based blindscan seeks for drivers that do not keep a seek
	position between tunes (AB-COM Pulse 4K Si2166D). Measured behaviour:
	  - the width passed in the symbol_rate field does NOT bound the search
	    (a 10 MHz seek locked a carrier 274 MHz away), but a narrow width makes
	    the driver give up early: from IF 1173 a 976 MHz seek found 11786V every
	    time, a 77 MHz seek timed out in 1.6 s. So every seek is WIDE: it always
	    runs from its start to the end of the band range.
	  - a seek may lock up to ~35 MHz below its start, or jump far ahead
	    (1189 -> 1446 MHz IF), passing carriers it never reports.
	  - an unproductive seek can take the driver's own ~60 s to give up.

	Phase 1, forward (identical to the round-2 method): seek from the start,
	after each lock continue just above the higher of (lock, start). Every
	stretch the driver jumped over on the way is remembered as a gap.
	Phase 2, gaps: re-seek each remembered gap from its own start (still wide),
	at most max_gap_seeks times per range. Stretches already covered by a
	carrier found in the meantime are carved out first, so no seek is spent
	on a gap that has been filled.

	Works in "seek coordinates" so C-band (RF seek runs downwards) uses the
	same code: x = f for Ku, x = -f for C-band. All values in kHz.
	"""
	MIN_GAP = 4000		# smallest skipped stretch worth a seek of its own
	GUARD = 2000		# beyond half the occupied bandwidth (round-2 value)
	NUDGE = 3000		# gap seek stuck on a carrier behind its start
	MAX_NUDGES = 3
	MAX_FORWARD = 60	# safety net per range
	FORWARD_RETRIES = 1	# a forward seek that gives up with band left is retried once (the driver is not deterministic)

	def __init__(self, start, stop, downward, max_gap_seeks):
		self.sign = -1 if downward else 1
		lo, hi = sorted((self.sign * start, self.sign * stop))
		self.end = hi
		self.fwd = lo			# next forward seek start (None when phase 1 is over)
		self.gaps = []			# (a, b, tries)
		self.found = []			# (x, half) of every lock seen in this range
		self.current = None		# ("fwd", a) or ("gap", a, b, tries)
		self.forward_seeks = 0
		self.gap_seeks = 0
		self.max_gap_seeks = max_gap_seeks
		self.forward_retries = self.FORWARD_RETRIES if max_gap_seeks else 0	# 0 gap seeks = exact round-2 behaviour
		self.seeks = 0

	def _f(self, x):
		return self.sign * x

	def _half(self, sr):
		return 135 * ((sr + 999) // 1000) // 200	# half occupied bw at rolloff 0.35

	def _carve(self, a, b):
		"""Split [a, b] around carriers already found; return pieces >= MIN_GAP."""
		pieces = [(a, b)]
		for x, half in self.found:
			out = []
			for pa, pb in pieces:
				if x + half <= pa or x - half >= pb:
					out.append((pa, pb))
				else:
					out.append((pa, x - half))
					out.append((x + half, pb))
			pieces = out
		return [(pa, pb) for pa, pb in pieces if pb - pa >= self.MIN_GAP]

	def next(self):
		"""Return (seek_start_frequency_khz, width_mhz) or None when the range is done."""
		if self.fwd is not None and self.fwd < self.end - self.MIN_GAP and self.forward_seeks < self.MAX_FORWARD:
			self.current = ("fwd", self.fwd)
			self.forward_seeks += 1
			a = self.fwd
			print("[Blindscan][hybrid] forward seek %d from %d kHz" % (self.forward_seeks, self._f(a)))
		else:
			if self.fwd is not None:
				self.fwd = None
				print("[Blindscan][hybrid] forward pass done, %d gap(s) recorded" % len(self.gaps))
			while True:
				if not self.gaps or self.gap_seeks >= self.max_gap_seeks:
					if self.gaps:
						print("[Blindscan][hybrid] gap seek limit reached, %d gap(s) left" % len(self.gaps))
					self.gaps = []
					self.current = None
					return None
				self.gaps.sort(key=lambda g: g[0])
				ga, gb, tries = self.gaps.pop(0)
				pieces = self._carve(ga, gb)
				if not pieces:
					print("[Blindscan][hybrid] gap %d-%d already covered by found carriers" % (self._f(ga), self._f(gb)))
					continue
				# seek the first piece now, keep the rest
				a, b = pieces[0]
				for pa, pb in pieces[1:]:
					self.gaps.append((pa, pb, tries))
				break
			self.current = ("gap", a, b, tries)
			self.gap_seeks += 1
			print("[Blindscan][hybrid] gap seek %d: %d-%d kHz (try %d)" % (self.gap_seeks, self._f(a), self._f(b), tries))
		self.seeks += 1
		return self._f(a), max(1, (self.end - a) // 1000)	# always wide: to the end of the range

	def remaining(self):
		left = sum(b - a for a, b, t in self.gaps)
		if self.fwd is not None:
			left += max(0, self.end - self.fwd)
		return left

	def onLock(self, f, sr):
		if not self.current:
			return
		x = self._f(f)
		half = self._half(sr)
		self.found.append((x, half))
		kind = self.current[0]
		if kind == "fwd":
			a = self.current[1]
			if x - half > a + self.MIN_GAP:
				self.gaps.append((a, x - half, 0))
				print("[Blindscan][hybrid]   driver jumped %d kHz: gap %d-%d recorded" % (x - a, self._f(a), self._f(x - half)))
			self.fwd = max(x, a) + half + self.GUARD	# round-2 rule
		else:
			a, b, tries = self.current[1:]
			if x > b:
				print("[Blindscan][hybrid]   lock %d is past the gap: gap closed" % f)
			elif x + half <= a + 1000:
				if tries < self.MAX_NUDGES:
					self.gaps.append((a + self.NUDGE * (tries + 1), b, tries + 1))
					print("[Blindscan][hybrid]   lock %d behind the gap start: nudging" % f)
			else:
				if x - half > a + self.MIN_GAP:
					self.gaps.append((a, x - half, 0))
				if b - (x + half) >= self.MIN_GAP:
					self.gaps.append((x + half, b, 0))
		self.current = None

	def onFail(self):
		if self.current:
			if self.current[0] == "fwd":
				if self.forward_retries > 0 and self.end - self.current[1] > 50000:
					self.forward_retries -= 1
					self.fwd = self.current[1] + self.MIN_GAP
					print("[Blindscan][hybrid]   forward seek ended without lock, %d MHz of band left: retrying once" % ((self.end - self.current[1]) // 1000))
				else:
					print("[Blindscan][hybrid]   forward seek ended without lock")
					self.fwd = None
					print("[Blindscan][hybrid] forward pass done, %d gap(s) recorded" % len(self.gaps))
			else:
				print("[Blindscan][hybrid]   gap %d-%d: no lock, closed" % (self._f(self.current[1]), self._f(self.current[2])))
		self.current = None


def isRelock(tp, found):
	"""True if tp is a carrier already in found (a planner re-seek locked it again).

	Wide carriers report a centre that wanders by several MHz between locks
	(12142-12148 for a 30 MS/s carrier), so the frequency tolerance scales with
	symbol rate: 20% of SR, at least 2 MHz. SR must agree within 0.2% (at least
	5 kS/s), and stream id / PLS must match, so genuinely different streams on one
	frequency are kept. Applied regardless of the "remove duplicates" setting:
	these repeats are produced by the planner, not by the satellite.
	"""
	for k in found:
		if (k.polarisation % 2) != (tp.polarisation % 2):
			continue
		if abs(k.symbol_rate - tp.symbol_rate) > max(5000, tp.symbol_rate // 500):
			continue
		if abs(k.frequency - tp.frequency) > max(2000, tp.symbol_rate // 5000):
			continue
		if getattr(k, "is_id", None) != getattr(tp, "is_id", None) or getattr(k, "pls_code", None) != getattr(tp, "pls_code", None):
			continue
		return True
	return False
