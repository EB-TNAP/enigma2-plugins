"""Whole-band satellite spectrum display. A tuner worker measures: candidate_scan
for Si2166D inputs, avl_spectrum for Availink AVL62X1 inputs."""
import json
import os
import subprocess
from math import ceil, floor
from time import monotonic, strftime

MIN_IF, MAX_IF = 950000, 2150000  # kHz, the tuner input range
C_BAND = (3400000, 4200000)  # kHz shown for an inverted (C-band) LNB when band_views gets no c_band range
MIN_SPAN = 1000  # kHz, the narrowest view
# The tuner smooths away signals narrower than five or six of its points.
# A view this narrow is measured again by itself with finer points.
FINE_SPAN = 40000  # kHz
FINE_WINDOWS = ((20000, 26000), (FINE_SPAN, 46000))  # widest view, kHz measured: one and two tuner windows
FINE_DELAY_MS = 500  # after the last key, so stepping does not start a measurement per press
COARSE, FINE = "Coarse 52.05 kHz", "Fine 32.5 kHz"
POLL_MS = 300
SETTLE_SECONDS = 15  # longest wait for the positioning tune
SETTLE_SR = 12345000  # the same throwaway tune the blind scan uses
VERTICAL, HORIZONTAL = "V", "H"


def median(values):
	# The statistics module is not part of every receiver image.
	ordered = sorted(values)
	middle = len(ordered) // 2
	return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def band_views(lnb, c_band_lo=None, polarisations=(VERTICAL, HORIZONTAL), c_band=None, limits=None):
	"""List what the selected LNB can show: one entry per polarisation and band.

	lnb is (low oscillator, high oscillator, switch frequency, tone, voltage)
	in kHz as the blind scan keeps it. c_band_lo maps a polarisation (or None
	for both) to the oscillator of an inverted LNB in MHz. c_band is the
	(start, stop) satellite range in kHz to show for an inverted LNB, the blind
	scan's start and stop frequencies (default C_BAND); the oscillator and the
	tuner input range can narrow it further. limits is the (start, stop)
	satellite range in kHz of a non-inverted (Ku-band or user-defined) LNB:
	each band is cut to it and bands outside it are left out. If a range
	leaves nothing to show, the whole bands are shown."""
	if limits or c_band:
		views = _band_views(lnb, c_band_lo, polarisations, c_band, sorted(limits) if limits else None)
		if views:
			return views
	return _band_views(lnb, c_band_lo, polarisations, None, None)


def _band_views(lnb, c_band_lo, polarisations, c_band, limits):
	low_lo, high_lo, threshold = lnb[:3]
	c_start, c_stop = sorted(c_band or C_BAND)  # a start entered above the stop: the same range
	views = []
	for pol in polarisations:
		if c_band_lo:
			lo = c_band_lo.get(pol, c_band_lo.get(None, 5150)) * 1000
			bands = [(None, lo, max(c_start, lo - MAX_IF), min(c_stop, lo - MIN_IF))]
		elif low_lo != high_lo:
			bands = [(False, low_lo, low_lo + MIN_IF, threshold), (True, high_lo, threshold, high_lo + MAX_IF)]
		else:
			bands = [(None, low_lo, low_lo + MIN_IF, low_lo + MAX_IF)]
		for high_band, lo, start, stop in bands:
			if limits and not c_band_lo:  # a non-inverted LNB: only the scan's start-stop range
				start, stop = max(start, limits[0]), min(stop, limits[1])
				if stop - start < 1000:
					continue
			low, high = sorted((abs(start - lo), abs(stop - lo)))
			low, high = max(MIN_IF, low), min(MAX_IF, high)
			if high - low < 1000:
				continue
			views.append(dict(pol=pol, high_band=bool(high_band), split=high_band is not None, lo=lo,
				inverted=stop < lo, start=start, stop=stop, low=low, high=high))
	return views


def first_view_order(view, polarisation, start):
	"""Sort key that puts the scan's polarisation first, then the band holding its start frequency."""
	return view["pol"] != polarisation, not view["start"] <= start < view["stop"]


def view_label(view):
	band = "" if not view["split"] else (" high band" if view["high_band"] else " low band")
	return "%s%s %d-%d MHz" % (view["pol"], band, view["start"] // 1000, view["stop"] // 1000)


def worker_command(script, view, slot, lnb, steps=None, repeat=False, fine=None):
	"""Arguments for the tuner worker, with the LNB supply the blind scan would use.

	fine is the (low, high) part of the tuner range to measure alone with the finer points."""
	tone, voltage = lnb[3:5]
	low, high = fine or (view["low"], view["high"])
	cmd = ["/usr/bin/python3", script, str(low), str(high), "100", "1000",
		"--reserved", "--slot", str(slot), "--spectrum-view"]
	if fine:
		cmd.append("--fine")
	if repeat:
		cmd.append("--repeat")
	if tone == "on" or (tone == "band" and view["high_band"]):
		cmd.append("--tone")
	if voltage == "18V" or (voltage == "polarization" and view["pol"] == HORIZONTAL):
		cmd.append("--horizontal")
	if steps:
		cmd.extend(("--switch-steps", json.dumps(steps)))
	return cmd


def to_rf(view, data):
	"""Worker trace (tuner IF, kHz) as (first satellite kHz, step, levels) rising in frequency."""
	levels = data["levels"]
	if view["inverted"]:
		last = data["first"] + (len(levels) - 1) * data["step"]
		return view["lo"] - last, data["step"], levels[::-1]
	return view["lo"] + data["first"], data["step"], levels


def to_if(view, low, high):
	"""Satellite kHz range as the tuner range that holds it."""
	low, high = sorted((abs(low - view["lo"]), abs(high - view["lo"])))
	return max(MIN_IF, round(low)), min(MAX_IF, round(high))


def extent(trace):
	"""First and last frequency of a (first, step, levels, ...) trace."""
	return trace[0], trace[0] + (len(trace[2]) - 1) * trace[1]


def covers(trace, low, high, slack=100):
	"""Whether the trace holds the view low..high, to within slack kHz at each end."""
	first, last = extent(trace)
	return first - slack <= low and high <= last + slack


def fine_range(center, span, low, high):
	"""The part of the band low..high to measure for a fine view of span around center."""
	width = next(measured for widest, measured in FINE_WINDOWS if span <= widest)
	start = round(max(low, min(high - width, center - width / 2)))
	return start, round(min(high, start + width))


def anchor(levels, first, step, reference):
	"""Fine levels moved onto the scale of the whole-band trace.

	Each trace counts from its own lowest point. The median difference over
	the shared range leaves noise and wide carriers where they were."""
	if reference is None:
		return list(levels)
	base, base_step, base_levels = reference[:3]
	differences = []
	for index, level in enumerate(levels):
		point = round((first + index * step - base) / base_step)
		if 0 <= point < len(base_levels):
			differences.append(base_levels[point] - level)
	if not differences:
		return list(levels)
	offset = round(median(differences))
	return [level + offset for level in levels]


def merge_hold(hold, levels):
	if hold is None or len(hold) != len(levels):
		return list(levels)
	return [max(pair) for pair in zip(hold, levels)]


def viewport(low, high, center, span):
	"""Clamp a view of span kHz around center to the measured band low..high."""
	total = high - low
	span = max(min(MIN_SPAN, total), min(total, span))
	center = max(low + span / 2, min(high - span / 2, center))
	return center, span


def follow(center, span, marker):
	"""Move the view just far enough to keep the marker inside it."""
	return max(marker - span / 2 + 1, min(marker + span / 2 - 1, center))


def columns(levels, begin, end, count):
	"""Highest level in each of count screen columns between two points."""
	size = end - begin
	result = []
	for column in range(count):
		first = begin + column * size // count
		last = max(first + 1, begin + (column + 1) * size // count)
		result.append(max(levels[first:last]))
	return result


def axis_step(span, target=8, steps=(1, 2, 5)):
	"""A round tick spacing that gives about target ticks across span."""
	scale = 1
	while True:
		for step in steps:
			if span / (step * scale) <= target:
				return step * scale
		scale *= 10


def top_level(*series):
	"""Top of the level scale in dB: the next 5 dB line above the highest point."""
	highest = max(max(levels) for levels in series if levels) / 100
	return max(10, 5 * (int(highest / 5) + 1))


def end_worker(process):
	"""Stop a tuner worker and wait until it has put the tuner back.

	Its pipe must be non-blocking and is read meanwhile. Python 3.15 finishes an
	interrupted write when it exits: a trace larger than the pipe then waits for
	a reader, and a receiver that only waited for the worker froze."""
	if process.poll() is None:
		process.terminate()
	while True:
		try:
			process.wait(.02)
			break
		except subprocess.TimeoutExpired:
			read_lines(process.stdout.fileno(), b"")
	process.stdout.close()


def read_lines(pipe, pending):
	"""Complete lines available on a non-blocking pipe, and the unfinished rest."""
	while True:
		try:
			chunk = os.read(pipe, 1 << 20)
		except BlockingIOError:
			break
		if not chunk:
			break
		pending += chunk
	end = pending.rfind(b"\n") + 1
	return pending[:end].splitlines(), pending[end:]


try:
	from Components.ActionMap import ActionMap, NumberActionMap
	from Components.Label import Label
	from Components.Sources.CanvasSource import CanvasSource
	from Components.Sources.StaticText import StaticText
	from Components.config import config
	from enigma import RT_HALIGN_CENTER, RT_HALIGN_RIGHT, eDVBFrontendParameters, eDVBFrontendParametersSatellite, eDVBSatelliteEquipmentControl, eTimer, gFont, getDesktop
	from Screens.Screen import Screen
except ImportError:  # the functions above are also used without Enigma2
	Screen = None

if Screen is not None:
	from . import _

	def scaled(xml, values):
		desktop = getDesktop(0).size()
		scale = min(desktop.width() / 1280, desktop.height() / 720)
		return xml % tuple(round(value * scale) for value in values)

	class SpectrumView(Screen):
		skin = scaled("""
		<screen position="center,center" size="%d,%d" title="Satellite spectrum">
			<widget name="status" position="%d,%d" size="%d,%d" font="Regular;%d" />
			<widget source="spectrum" render="Canvas" position="%d,%d" size="%d,%d" />
			<eLabel position="%d,%d" size="%d,%d" backgroundColor="grey"/>
			<widget source="key_red" render="Label" position="%d,e-%d" size="%d,%d" backgroundColor="#0x009f1313" font="Regular;%d" foregroundColor="#0x00ffffff" halign="center" valign="center" />
			<widget source="key_green" render="Label" position="%d,e-%d" size="%d,%d" backgroundColor="#0x001f771f" font="Regular;%d" foregroundColor="#0x00ffffff" halign="center" valign="center" />
			<widget source="key_yellow" render="Label" position="%d,e-%d" size="%d,%d" backgroundColor="#0x00977d00" font="Regular;%d" foregroundColor="#0x00ffffff" halign="center" valign="center" />
			<widget source="key_blue" render="Label" position="%d,e-%d" size="%d,%d" backgroundColor="#0x0018188b" font="Regular;%d" foregroundColor="#0x00ffffff" halign="center" valign="center" />
			<widget name="help" position="%d,e-%d" size="%d,%d" font="Regular;%d" halign="right" valign="center" />
		</screen>
		""", [
			1248, 660,  # screen
			14, 8, 1220, 28, 20,  # status
			14, 42, 1220, 552,  # spectrum
			14, 600, 1220, 1,  # eLabel
			15, 50, 180, 40, 20,  # key_red
			210, 50, 180, 40, 20,  # key_green
			405, 50, 180, 40, 20,  # key_yellow
			600, 50, 180, 40, 20,  # key_blue
			795, 52, 439, 44, 15,  # help
		])

		def __init__(self, session, owner, views, satellite, route, feid, orb_pos, device=None):
			"""owner gives frontend, prepareFrontend() and releaseFrontend();
			route is the bssilabs.Route for the satellite on tuner feid;
			device is the worker module, candidate_scan when not given."""
			if device is None:
				from . import candidate_scan as device
			self.device = device
			self.coarse = getattr(device, "RESOLUTION", COARSE)
			Screen.__init__(self, session)
			self.setTitle("%s - %s" % (_("Satellite spectrum"), satellite))
			self.owner = owner
			self.views = views
			self.route = route
			self.feid = feid
			self.orb_pos = orb_pos
			self.index = 0
			self.traces = {}  # view index: (first kHz, step kHz, levels, hold, sweeps, time) of the whole band
			self.fine = {}  # the same for the part of it last measured with the finer points
			self.center = self.span = self.marker = None  # kHz
			self.step = 0  # kHz between the points on screen
			self.job = None  # what the worker measures: None the whole band, else the fine (low, high) in kHz
			self.done = None  # (view index, job) of the fine measurement that last finished
			self.repeat = False
			self.worker = None
			self.pending = b""
			self.settling = None
			self.positioned = None  # view the dish, switch and polarisation were last set for
			self.message = ""
			self["status"] = Label()
			self["help"] = Label(_("Left/Right: marker   Up/Down: zoom\nOK: strongest signal   0: whole band"))
			self["spectrum"] = CanvasSource()
			self["key_red"] = StaticText(_("Exit"))
			self["key_green"] = StaticText(_("Measure"))
			self["key_yellow"] = StaticText(_("Repeat: off"))
			self["key_blue"] = StaticText(_("Next band") if len(views) > 1 else "")
			self["actions"] = NumberActionMap(["OkCancelActions", "ColorActions", "DirectionActions", "NumberActions"],
			{
				"ok": self.keyPeak,
				"cancel": self.keyExit,
				"red": self.keyExit,
				"green": self.keyMeasure,
				"yellow": self.keyRepeat,
				"blue": self.keyNext,
				"left": lambda: self.move(-1),
				"right": lambda: self.move(1),
				"up": lambda: self.zoom(0.5),
				"down": lambda: self.zoom(2),
				"0": self.keyWhole,
			}, -2)
			self.timer = eTimer()
			self.timer.callback.append(self.poll)
			self.fine_timer = eTimer()
			self.fine_timer.callback.append(self.fineDue)
			self.onLayoutFinish.append(self.keyMeasure)

		# measuring

		def keyMeasure(self):
			self.stopWorker()
			self.startMeasurement(clear_hold=True)

		def keyRepeat(self):
			self.repeat = not self.repeat
			self["key_yellow"].setText(_("Repeat: on") if self.repeat else _("Repeat: off"))
			self.stopWorker()
			if self.repeat:
				self.startMeasurement(clear_hold=True)
			else:
				self.draw()

		def keyNext(self):
			if len(self.views) < 2:
				return
			self.stopWorker()
			self.index = (self.index + 1) % len(self.views)
			self.center = self.span = self.marker = None
			if self.repeat or self.index not in self.traces:
				self.startMeasurement(clear_hold=True)
			else:
				self.draw()

		def fineJob(self):
			"""The range a fine measurement for the present view covers. None for a wider view."""
			trace = self.traces.get(self.index)
			if not getattr(self.device, "FINE", True):
				return None
			if trace is None or self.span is None or self.span > FINE_SPAN:
				return None
			return fine_range(self.center, self.span, *extent(trace))

		def refine(self):
			"""Start the measurement the present view needs, unless it is running or on screen."""
			job = self.fineJob()
			busy = self.worker is not None or self.settling is not None
			if job is None:
				self.fine_timer.stop()
				if busy and self.job:
					self.stopWorker()
					busy = False
				if self.repeat and not busy:
					self.startMeasurement()
				return
			low, high = self.center - self.span / 2, self.center + self.span / 2
			if busy and self.job and self.job[0] <= low and high <= self.job[1]:
				return
			fine = self.fine.get(self.index)
			if not self.repeat and fine is not None and (covers(fine, low, high) or self.done == (self.index, job)):
				return
			self.fine_timer.start(FINE_DELAY_MS, True)

		def fineDue(self):
			if self.fineJob() is not None:
				self.stopWorker()
				self.startMeasurement(clear_hold=True)

		def startMeasurement(self, clear_hold=False):
			owner = self.owner
			self.message = ""
			self.fine_timer.stop()
			self.job = self.fineJob()
			self.done = None
			if self.index not in self.traces:
				# A new canvas still holds the picture of the previous screen.
				self.draw()
			store = self.fine if self.job else self.traces
			if clear_hold and self.index in store:
				first, step, levels, hold, sweeps, stamp = store[self.index]
				store[self.index] = (first, step, levels, None, 0, stamp)
			if self.session.nav.getRecordings():
				return self.fail(_("A recording is in progress."))
			if not self.device.measured_module():
				return self.fail(_("The installed tuner driver is not the measured build."))
			if not getattr(owner, "frontend", None) and not owner.prepareFrontend():
				return self.fail(_("Sorry, this tuner is in use."))
			view = self.views[self.index]
			if self.positioned == self.index:
				# Nothing moved since the last sweep of this band.
				self["status"].setText("%s   %s" % (view_label(view), _("Starting the measurement...")))
				return self.startWorker()
			parm = eDVBFrontendParametersSatellite()
			parm.frequency = (view["start"] + view["stop"]) // 2
			parm.symbol_rate = SETTLE_SR
			parm.polarisation = (eDVBFrontendParametersSatellite.Polarisation_Horizontal if view["pol"] == HORIZONTAL
				else eDVBFrontendParametersSatellite.Polarisation_Vertical)
			parm.orbital_position = self.orb_pos
			parm.system = eDVBFrontendParametersSatellite.System_DVB_S
			parm.modulation = eDVBFrontendParametersSatellite.Modulation_QPSK
			parm.fec = eDVBFrontendParametersSatellite.FEC_Auto
			parm.inversion = eDVBFrontendParametersSatellite.Inversion_Unknown
			tparm = eDVBFrontendParameters()
			tparm.setDVBS(parm, False)
			owner.frontend.tune(tparm, True)
			self.settling = monotonic()
			self["status"].setText("%s   %s" % (view_label(view), _("Selecting the LNB and polarisation...")))
			self.timer.start(POLL_MS, True)

		def poll(self):
			if self.settling is not None:
				status = {}
				self.owner.frontend.getFrontendStatus(status)
				waited = monotonic() - self.settling
				settled = status.get("tuner_state") in ("LOCKED", "FAILED", "LOSTLOCK") or waited > SETTLE_SECONDS
				if not settled or eDVBSatelliteEquipmentControl.getInstance().isRotorMoving():
					self.timer.start(POLL_MS, True)
					return
				self.settling = None
				self.positioned = self.index
				self.startWorker()
				return
			if self.worker is None:
				return
			self.guard()
			lines, self.pending = read_lines(self.worker.stdout.fileno(), self.pending)
			view = self.views[self.index]
			store = self.fine if self.job else self.traces
			for line in lines:
				if line.startswith(b"VIEW "):
					first, step, levels = to_rf(view, json.loads(line[5:]))
					if self.job:
						levels = anchor(levels, first, step, self.traces.get(self.index))
					old = store.get(self.index)
					# A fine trace of another part of the band is not the same sweep.
					same = old is not None and len(old[2]) == len(levels) and abs(old[0] - first) < step / 2
					hold, sweeps = old[3:5] if same else (None, 0)
					hold = merge_hold(hold, levels) if self.repeat else None
					store[self.index] = (first, step, levels, hold, (sweeps or 0) + 1, strftime("%H:%M:%S"))
					self.message = ""
					self.draw()
				elif line.startswith(b"SPECTRUM capture "):
					current, total = line.split()[2:4]
					self["status"].setText("%s   %s   %s" % (view_label(view), FINE if self.job else self.coarse,
						_("Measuring window %d of %d") % (int(current), int(total))))
				elif line.strip():
					self.message = line.decode("utf-8", "replace").strip()
			status = self.worker.poll()
			if status is None:
				self.timer.start(POLL_MS, True)
				return
			self.closeWorker()
			if status:
				self.fail(_("The tuner did not return a spectrum.") + " " + self.message)
			else:
				if self.job:
					self.done = (self.index, self.job)
				self.draw()
				self.refine()

		def startWorker(self):
			owner = self.owner
			view = self.views[self.index]
			cmd = worker_command(self.device.__file__, view, self.feid, self.route.lnb,
				self.route.steps(view["pol"] == HORIZONTAL, view["high_band"], config.sec),
				self.repeat, to_if(view, *self.job) if self.job else None)
			if owner.frontend.closeFrontend() != 0:
				return self.fail(_("Sorry, this tuner is in use."))
			self.guard()
			try:
				self.worker = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
			except OSError as error:
				owner.frontend.reopenFrontend()
				return self.fail(str(error))
			os.set_blocking(self.worker.stdout.fileno(), False)
			self.pending = b""
			print("[SpectrumView]", " ".join(cmd))
			self.timer.start(POLL_MS, True)

		def guard(self):
			# Keeps the plugin's signal monitor off the demodulator while the worker has it.
			from .bssignalmonitor import set_scan_status
			set_scan_status(self.feid, _("measuring the spectrum"))

		def closeWorker(self):
			from .bssignalmonitor import clear_scan_status
			self.worker.stdout.close()
			self.worker = None
			self.owner.frontend.reopenFrontend()
			clear_scan_status(self.feid)

		def stopWorker(self):
			self.timer.stop()
			self.fine_timer.stop()
			self.settling = None
			if self.worker is not None:
				end_worker(self.worker)
				self.closeWorker()

		def fail(self, text):
			self.positioned = None
			self.message = text
			self.draw()

		def keyExit(self):
			self.stopWorker()
			self.owner.releaseFrontend()
			self.close()

		# viewing

		def traceInView(self):
			"""The trace for the present view and the name of its resolution."""
			fine = self.fine.get(self.index)
			if (fine is not None and self.span is not None and self.span <= FINE_SPAN
					and covers(fine, self.center - self.span / 2, self.center + self.span / 2)):
				return fine, FINE
			return self.traces.get(self.index), self.coarse

		def keyWhole(self, number=0):
			self.center = self.span = None
			self.draw()
			self.refine()

		def move(self, direction):
			if self.index in self.traces and self.span:
				self.marker += direction * max(self.step, self.span / 40)
				self.draw()
				self.refine()

		def zoom(self, factor):
			if self.index in self.traces and self.span:
				self.span *= factor
				self.center = self.marker
				self.draw()
				self.refine()

		def keyPeak(self):
			trace = self.traceInView()[0]
			if trace is None or not self.span:
				return
			first, step, levels = trace[:3]
			begin = max(0, ceil((self.center - self.span / 2 - first) / step))
			window = levels[begin:max(begin + 1, floor((self.center + self.span / 2 - first) / step) + 1)]
			self.marker = first + (begin + window.index(max(window))) * step
			self.draw()

		def draw(self):
			canvas = self["spectrum"]
			renderer = canvas.master
			if renderer is None or renderer.instance is None:
				return
			size = renderer.instance.size()
			width, height = size.width(), size.height()
			scale = getDesktop(0).size().height() / 720
			def px(value):
				return round(value * scale)
			bg, grid, fg = 0x101c28, 0x374958, 0xe2ebf1
			live, held, marker = 0x55c8ed, 0xd98a3a, 0xffeb00
			def text(x, y, span, value, color=fg, size=15, align=0):
				canvas.writeText(x, y, span, px(size + 8), color, bg, gFont("Regular", px(size)), value, align)
			canvas.clear()
			canvas.fill(0, 0, width, height, bg)
			view = self.views[self.index]
			label = view_label(view)
			whole = self.traces.get(self.index)
			if whole is None:
				self["status"].setText("%s   %s" % (label, self.message or _("No measurement yet. Press green.")))
				canvas.flush()
				return
			low, high = extent(whole)
			if self.span is None:
				self.center, self.span = (low + high) / 2, high - low
			if self.marker is None:
				self.marker = (low + high) / 2
			self.marker = max(low, min(high, self.marker))
			self.center, self.span = viewport(low, high, self.center, self.span)
			self.center, self.span = viewport(low, high, follow(self.center, self.span, self.marker), self.span)
			left, right = self.center - self.span / 2, self.center + self.span / 2
			trace, resolution = self.traceInView()
			first, step, levels, hold, sweeps, stamp = trace
			self.step = step
			begin = max(0, ceil((left - first) / step))
			end = max(begin + 1, min(len(levels), floor((right - first) / step) + 1))
			x0, x1 = px(52), width - px(12) - 1
			top, bottom = px(34), height - px(34)
			count = min(x1 - x0 + 1, end - begin)
			# One scale for both resolutions, so a level reads the same in each.
			ceiling = top_level(whole[2], whole[3], levels, hold)
			def ypos(level):
				return bottom - round((bottom - top) * max(0, min(level, ceiling * 100)) / (ceiling * 100))
			def xpos(khz):
				return x0 + round((x1 - x0) * max(0, min(1, (khz - left) / (right - left))))
			db_step = 5 if ceiling <= 40 else 10
			for db in range(0, ceiling + 1, db_step):
				y = ypos(db * 100)
				canvas.line(x0, y, x1, y, grid)
				text(0, y - px(11), x0 - px(6), "%d" % db, size=14, align=RT_HALIGN_RIGHT)
			text(0, px(4), x0 - px(6), "dB", size=14, align=RT_HALIGN_RIGHT)
			tick = axis_step((right - left) / 1000 * 100) / 100  # MHz, down to 0.01
			mhz = int(left / 1000 / tick) * tick
			while mhz <= right / 1000:
				if mhz >= left / 1000:
					x = xpos(mhz * 1000)
					canvas.line(x, top, x, bottom, grid)
					text(x - px(50), bottom + px(5), px(100), ("%.2f" if tick < 1 else "%d") % mhz, size=14, align=RT_HALIGN_CENTER)
				mhz = round(mhz + tick, 2)
			for series, color in ((hold, held), (levels, live)):
				if not series:
					continue
				previous = None
				for i, level in enumerate(columns(series, begin, end, count)):
					middle = begin + (i + 0.5) * (end - begin) / count - 0.5
					point = (xpos(first + middle * step), ypos(level))
					if previous is not None:
						canvas.line(*previous, *point, color)
					previous = point
			at = max(begin, min(end - 1, round((self.marker - first) / step)))
			x = xpos(first + at * step)
			canvas.fill(x, top, max(1, px(1)), bottom - top + 1, marker)
			strongest = max(range(begin, end), key=levels.__getitem__)
			third = (x1 - x0) // 3
			text(x0, px(4), third + px(40), _("Marker %.3f MHz   %.1f dB relative power") % ((first + at * step) / 1000, levels[at] / 100), marker, 17)
			text(x0 + third + px(40), px(4), third - px(80), resolution, live if resolution == FINE else fg, 17, RT_HALIGN_CENTER)
			text(x1 - third - px(40), px(4), third + px(40), _("Strongest in view %.3f MHz   %.1f dB") % (
				(first + strongest * step) / 1000, levels[strongest] / 100), size=17, align=RT_HALIGN_RIGHT)
			canvas.flush()
			if self.message:
				state = self.message
			elif self.repeat and hold:
				state = _("Measured %s   orange: highest of %d sweeps") % (stamp, sweeps)
			else:
				state = _("Measured %s") % stamp
			self["status"].setText("%s   %s   %s" % (label, _("Relative power in dB above the lowest level (not SNR)"), state))
