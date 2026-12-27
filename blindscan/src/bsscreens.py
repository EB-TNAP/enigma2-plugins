from __future__ import print_function
from . import _
from enigma import RT_HALIGN_CENTER, RT_HALIGN_RIGHT, eTimer, gFont
from Components.ActionMap import ActionMap
from Components.config import ConfigBoolean, getConfigListEntry
from Components.ConfigList import ConfigListScreen
from Components.Label import Label
from Components.ScrollLabel import ScrollLabel
from Components.Sources.CanvasSource import CanvasSource
from Components.Sources.StaticText import StaticText
from Screens.Screen import Screen
from .bsconfig import BOX_NAME
from .bssignalmonitor import DishSignalMonitor, SweepSignalGraph, format_reading_text, reading_display_values, save_sweep_history, restore_sweep_history


class BlindscanState(ConfigListScreen, Screen):
	skin = """
	<screen position="center,center" size="1728,972" title="Satellite Blindscan" backgroundColor="black" flags="wfNoBorder">
		<eLabel position="0,0" size="1728,972" backgroundColor="black" zPosition="-1"/>

		<!-- outer frame: encloses header + body as one panel -->
		<eLabel position="20,22"   size="1688,2"  backgroundColor="white"/>
		<eLabel position="20,852"  size="1688,2"  backgroundColor="white"/>
		<eLabel position="20,22"   size="3,833"   backgroundColor="white"/>
		<eLabel position="1705,22" size="3,833"   backgroundColor="white"/>

		<!-- status / summary text (header band) -->
		<widget name="progress" position="51,37" size="1625,173" font="Regular;24" transparent="1"/>

		<!-- box / model identifier (top-right of header) -->
		<widget source="boxname" render="Label" position="1145,32" size="540,39" font="Regular;28" halign="right" foregroundColor="#00909090" transparent="1"/>

		<!-- header separator (dimmer than the frame) -->
		<eLabel position="23,221" size="1682,1" backgroundColor="#00808080"/>

		<!-- vertical divider: body region only, dimmer than the frame -->
		<eLabel position="900,224" size="3,629" backgroundColor="#00808080"/>

		<!-- left column: config when finished, found while scanning -->
		<widget name="config" position="51,234" size="830,605" font="Regular;22" />
		<widget name="found"  position="51,234" size="830,605" font="Regular;20" foregroundColor="#00ffc000" transparent="1"/>

		<!-- right column: status / instructions -->
		<widget name="post_action" position="925,234" size="760,250" font="Regular;22" halign="center" transparent="1"/>

		<!-- live signal monitor for the tuner the blindscan is running on:
		     one raw S/Q status line plus a sweeping left-to-right graph
		     (green=locked, amber=no lock, cyan tick=Q dB) that wraps back
		     to the left edge, updating continuously (including pre-lock)
		     so dish movement is visible during/after scanning. -->
		<widget name="dishmonitor" position="925,540" size="760,28" font="Console;20" foregroundColor="#0056c856" transparent="1"/>
		<widget source="signalgraph" render="Canvas" position="925,578" size="760,254" transparent="1"/>

		<!-- footer hairline above the key bar -->
		<eLabel position="20,865" size="1688,1" backgroundColor="#00808080"/>

		<!-- color key bar (unchanged) -->
		<ePixmap pixmap="/usr/lib/enigma2/python/Plugins/SystemPlugins/Blindscan/images/red.png"    position="14,940"  size="189,4" alphatest="on"/>
		<ePixmap pixmap="/usr/lib/enigma2/python/Plugins/SystemPlugins/Blindscan/images/green.png"  position="230,940" size="189,4" alphatest="on"/>
		<ePixmap pixmap="/usr/lib/enigma2/python/Plugins/SystemPlugins/Blindscan/images/yellow.png" position="446,940" size="189,4" alphatest="on"/>
		<ePixmap pixmap="/usr/lib/enigma2/python/Plugins/SystemPlugins/Blindscan/images/blue.png"   position="662,940" size="189,4" alphatest="on"/>
		<widget source="key_red"    render="Label" position="14,875"  size="189,65" font="Regular;28" halign="center" transparent="1"/>
		<widget source="key_green"  render="Label" position="230,875" size="189,65" font="Regular;28" halign="center" transparent="1"/>
		<widget source="key_yellow" render="Label" position="446,875" size="189,65" font="Regular;28" halign="center" transparent="1"/>
		<widget source="key_blue"   render="Label" position="662,875" size="189,65" font="Regular;28" halign="center" transparent="1"/>
	</screen>
	"""


	def __init__(self, session, progress, post_action, tp_list, finished=False, tuner_slot=None, spectrum=None):
		Screen.__init__(self, session)
		self.skinName = ["BlindscanStateTNAP"]
		Screen.setTitle(self, _("                                           Blind scan state-" + BOX_NAME))
		self.finished = finished
		self["boxname"] = StaticText(BOX_NAME)
		self["progress"] = Label()
		self["progress"].setText(progress)
		self["post_action"] = Label()
		self["found"] = ScrollLabel("")
		self["key_red"] = StaticText(_("Cancel"))
		self["key_green"] = StaticText("")
		self["key_yellow"] = StaticText("")
		self["key_blue"] = StaticText("")

		# Live raw S/Q readout + sweep graph for the tuner the blindscan
		# was configured for (tuner_slot, passed by the caller from
		# scan_nims). Single-tuner display avoids apparent crossover
		# readings when the other tuner sits locked on a live channel.
		# Purely observational - it opens its own read-only fd and never
		# touches tuning, so it's safe alongside (or after) the scan. Note
		# it's expected to show S:0%/dead once the scan finishes and the
		# engine releases the frontend, since that's what cuts LNB power.
		self.dishMonitor = DishSignalMonitor()
		if tuner_slot is None:
			slots = self.dishMonitor.slots()
			tuner_slot = slots[0] if slots else None
		self.tunerSlot = tuner_slot
		self["dishmonitor"] = Label("")
		self["signalgraph"] = CanvasSource()
		# width/height must match the Canvas widget size= in the skin
		self.signalGraph = SweepSignalGraph(self["signalgraph"], 760, 254)
		self.spectrumShown = False  # the canvas holds a spectrum window of the tuner worker
		# On a tuner whose scan steps are measured first the canvas belongs to
		# those measurements: the signal graph is not drawn. spectrum is None on
		# other tuners, else the segments to show, empty before the first.
		self.spectrumHeld = spectrum is not None
		self.spectrumSegments = spectrum or []
		# resume the trace accumulated by the previous screen (config menu
		# or progress panel) instead of wiping it - notably this is what
		# stops the end-of-scan results screen from abruptly resetting a
		# full band sweep back to an empty graph
		self.onLayoutFinish.append(self._graphRestoreInitial)
		self.dishMonitorTimer = eTimer()
		self.dishMonitorTimer.callback.append(self.updateDishMonitor)
		self.dishMonitorTimer.start(400, False)
		self.onClose.append(self.stopDishMonitor)

		self.configBooleanTpList = []
		self.tp_list = []
		ConfigListScreen.__init__(self, self.tp_list, session=self.session)

		self["actions"] = ActionMap(["SetupActions"],
		{
			"cancel": self.keyCancel,
		}, -2)

		self["actions2"] = ActionMap(["SetupActions", "ColorActions"],
		{
			"ok": self.scan,
			"save": self.scan,
			"green": self.scan,
			"yellow": self.selectAll,
			"blue": self.deselectAll,
		}, -2)

		if finished:
			self["post_action"].setText(_("Select transponders and press green to scan.\nPress yellow to select all transponders and blue to deselect all.\n \n \n"))
			self["key_green"].setText(_("Scan"))
			self["key_yellow"].setText(_("Select all"))
			self["key_blue"].setText(_("Deselect all"))
			self["actions2"].setEnabled(True)
			# Final results use the selectable config list; hide the interim found panel.
			self["found"].hide()
		else:
			self["post_action"].setText(post_action)
			self["actions2"].setEnabled(False)
# Progress mode: the config list is hidden and unused.
			self["config"].hide()
			# eActionMap dispatches LOWEST prio first; the first handler returning truthy
			# wins. The hidden ConfigList binds up/down/pageUp/pageDown (NavigationActions,
			# prio=1), so it outranks a higher-numbered scroller and moves an invisible
			# selection - which is exactly the "locked" behaviour. Disable that map here,
			# and keep the scroller below prio 1 as a fallback for forks that name it
			# differently.
			if "navigationActions" in self:
				self["navigationActions"].setEnabled(False)
			self["scrollactions"] = ActionMap(["NavigationActions", "DirectionActions"],
			{
				"pageUp": self["found"].pageUp,
				"pageDown": self["found"].pageDown,
				"up": self["found"].pageUp,
				"down": self["found"].pageDown,
			}, -1)

		for t in tp_list:
			cb = ConfigBoolean(default=True, descriptions={False: _("don't scan"), True: _("scan")})
			self.configBooleanTpList.append((cb, t[1]))
			self.tp_list.append(getConfigListEntry(t[0], cb))
		self["config"].list = self.tp_list
		self["config"].l.setList(self.tp_list)

	def selectAll(self):
		if self.finished:
			for i in self.configBooleanTpList:
				i[0].setValue(True)
			self["config"].setList(self["config"].getList())

	def deselectAll(self):
		if self.finished:
			for i in self.configBooleanTpList:
				i[0].setValue(False)
			self["config"].setList(self["config"].getList())

	def scan(self):
		if self.finished:
			scan_list = []
			for i in self.configBooleanTpList:
				if i[0].getValue():
					scan_list.append(i[1])
			if len(scan_list) > 0:
				self.close(True, scan_list)
			else:
				self.close(False)

	def keyCancel(self):
		self.close(False)

	def _graphRestoreInitial(self):
		if self.spectrumHeld:
			if self.spectrumSegments:
				self.drawSegments(self.spectrumSegments)
			else:
				self.drawNoSpectrum(_("The spectrum was not measured.") if self.finished else _("Waiting for the spectrum..."))
			return
		restore_sweep_history(self.tunerSlot, self.signalGraph)

	def updateDishMonitor(self):
		try:
			slot = self.tunerSlot
			if slot is None or slot not in self.dishMonitor.slots():
				self["dishmonitor"].setText(_("Selected tuner not available."))
				self.signalGraph.add_sample(None, False, available=False)
				return
			# read ONCE per tick, feed both the text line and the graph
			reading = self.dishMonitor.read(slot)
			self["dishmonitor"].setText(format_reading_text(slot, reading))
			if self.spectrumHeld:
				return
			paused = bool(reading and reading.get("paused"))
			if self.spectrumShown:
				if paused:
					return  # the spectrum stays until the tuner worker is done
				self.spectrumShown = False
				self.signalGraph.redraw()
			pct, locked, snr_db, _raw_lock = reading_display_values(slot, reading)
			self.signalGraph.add_sample(pct, locked, snr_db, paused=paused)
			# snapshot every tick so the next screen (results panel, or the
			# config menu on return) resumes this trace seamlessly
			save_sweep_history(slot, self.signalGraph)
		except Exception as e:
			print("[BlindscanState][updateDishMonitor] error:", e)

	def drawSpectrum(self, frame, lo, inverted, locks):
		"""Show a spectrum window the tuner worker measured, in place of the
		signal graph the worker has paused. frame is its TRACE line: tuner
		kHz at both ends, levels 0-100 and the peak being checked, if any.
		lo is the oscillator in kHz, locks the (tuner kHz, ksym/s) found."""
		canvas = self["signalgraph"]
		width, height = 760, 254  # the Canvas widget size in the skin
		bg, grid, fg = 0x101c28, 0x374958, 0xe2ebf1
		trace, locked, target = 0x55c8ed, 0x6ee5a1, 0xffeb00
		left, right = frame["left"], frame["right"]
		levels = frame["levels"]
		if right <= left or len(levels) < 2:
			return
		self.spectrumShown = True
		canvas.fill(0, 0, width, height, bg)
		x0, x1 = 10, width - 11
		top, bottom = 34, height - 58
		span = x1 - x0 + 1
		def rf(freq):
			return lo - freq if inverted else lo + freq
		def xpos(freq):
			part = (freq - left) / float(right - left)
			return x0 + int(round((x1 - x0) * (1 - part if inverted else part)))
		def label(x, y, w, value, color=fg, size=18, align=0):
			canvas.writeText(x, y, w, size + 8, color, bg, gFont("Regular", size), value, align)
		focus = frame.get("focus")
		label(x0, 4, span, _("Spectrum") if focus is None else _("Spectrum - peak check"), size=20)
		label(x0, 4, span, _("Relative power"), size=16, align=RT_HALIGN_RIGHT)
		for i in range(5):
			y = top + (bottom - top) * i // 4
			canvas.line(x0, y, x1, y, grid)
		cursor = focus if focus is not None else (left + right) / 2.0
		if left <= cursor <= right:
			canvas.fill(xpos(cursor) - 1, top, 2, bottom - top + 1, target)
		previous = None
		for i, level in enumerate(reversed(levels) if inverted else levels):
			point = (x0 + (x1 - x0) * i // (len(levels) - 1), bottom - (bottom - top) * level // 100)
			if previous is not None:
				canvas.line(previous[0], previous[1], point[0], point[1], trace)
			previous = point
		start, stop = sorted((rf(left), rf(right)))
		label(x0, bottom + 4, span // 3, "%.3f" % (start / 1000.0))
		label(x0 + span // 3, bottom + 4, span // 3, "MHz", size=16, align=RT_HALIGN_CENTER)
		label(x0 + span * 2 // 3, bottom + 4, span - span * 2 // 3, "%.3f" % (stop / 1000.0), align=RT_HALIGN_RIGHT)
		visible = [(freq, rate) for freq, rate in locks if left <= freq <= right]
		for freq, rate in visible:
			x = xpos(freq)
			canvas.line(x, top - 3, x, top + 8, locked)
		caption = _("Checking %.3f MHz") if focus is not None else _("Center %.3f MHz")
		label(x0, bottom + 30, span // 2, caption % (rf(cursor) / 1000.0), target)
		if visible:
			freq, rate = min(visible, key=lambda lock: (abs(lock[0] - cursor), lock))
			label(x0 + span // 2, bottom + 30, span - span // 2, _("Lock %.3f / %d kSym/s") % (rf(freq) / 1000.0, rate), locked, align=RT_HALIGN_RIGHT)
		canvas.flush()

	def drawNoSpectrum(self, text, reason=""):
		"""Say that there is no measurement instead of drawing something else."""
		canvas = self["signalgraph"]
		width, height = 760, 254  # the Canvas widget size in the skin
		canvas.fill(0, 0, width, height, 0x101c28)
		canvas.writeText(10, height // 2 - 14, width - 20, 28, 0xe2ebf1, 0x101c28, gFont("Regular", 20), text, RT_HALIGN_CENTER)
		if reason:
			canvas.writeText(10, height // 2 + 18, width - 20, 50, 0x8fa3b0, 0x101c28, gFont("Regular", 16), reason, RT_HALIGN_CENTER)
		canvas.flush()

	def drawSegments(self, segments):
		"""Show the measured spectrum of a whole scan, one row per polarisation.
		Each segment has the polarisation letter, the worker's VIEW line, the
		oscillator in kHz, whether it inverts, and locks as (tuner kHz, ksym/s).
		The low and high band share a row; each keeps its own power scale."""
		canvas = self["signalgraph"]
		width, height = 760, 254  # the Canvas widget size in the skin
		bg, grid, fg, trace, locked = 0x101c28, 0x374958, 0xe2ebf1, 0x55c8ed, 0x6ee5a1
		canvas.fill(0, 0, width, height, bg)
		x0, x1 = 10, width - 11
		def rf(segment, freq):
			return segment["lo"] - freq if segment["inverted"] else segment["lo"] + freq
		def ends(segment):
			band = segment["band"]
			return sorted((rf(segment, band["first"]), rf(segment, band["first"] + (len(band["levels"]) - 1) * band["step"])))
		rows = []
		for segment in segments:
			if segment["pol"] not in rows:
				rows.append(segment["pol"])
		start = min(ends(segment)[0] for segment in segments)
		stop = max(ends(segment)[1] for segment in segments)
		def xpos(freq):
			return x0 + int(round((x1 - x0) * (freq - start) / float(stop - start)))
		row_height = (height - 26) // len(rows)
		for index, pol in enumerate(rows):
			mine = [segment for segment in segments if segment["pol"] == pol]
			top, bottom = index * row_height + 30, (index + 1) * row_height - 4
			for i in range(3):
				y = top + (bottom - top) * i // 2
				canvas.line(x0, y, x1, y, grid)
			ceilings, found = [], 0
			for segment in mine:
				levels = segment["band"]["levels"]
				if segment["inverted"]:
					levels = levels[::-1]
				ceiling = max(1000, 500 * (max(levels) // 500 + 1))
				ceilings.append("%d" % (ceiling // 100))
				left, right = (xpos(freq) for freq in ends(segment))
				columns = max(2, min(right - left + 1, len(levels)))
				previous = None
				for i in range(columns):
					first = i * len(levels) // columns
					level = max(levels[first:max(first + 1, (i + 1) * len(levels) // columns)])
					point = (left + (right - left) * i // (columns - 1), bottom - (bottom - top) * level // ceiling)
					if previous is not None:
						canvas.line(previous[0], previous[1], point[0], point[1], trace)
					previous = point
				for freq, rate in segment["locks"]:
					canvas.fill(xpos(rf(segment, freq)) - 1, top - 6, 3, 10, locked)
				found += len(segment["locks"])
			y = index * row_height + 2
			canvas.writeText(x0, y, 370, 22, fg, bg, gFont("Regular", 16), _("Spectrum %s, 0 to %s dB relative power") % (pol, " / ".join(ceilings)), 0)
			canvas.writeText(x0 + 370, y, x1 - x0 - 369, 22, locked, bg, gFont("Regular", 16), _("Found here: %d") % found, RT_HALIGN_RIGHT)
		third = (x1 - x0 + 1) // 3
		for i, value, align in ((0, "%d" % round(start / 1000.0), 0), (1, "MHz", RT_HALIGN_CENTER), (2, "%d" % round(stop / 1000.0), RT_HALIGN_RIGHT)):
			canvas.writeText(x0 + i * third, height - 24, third, 22, fg, bg, gFont("Regular", 16), value, align)
		canvas.flush()

	def drawBand(self, band, lo, inverted, position, locks, title=None):
		"""Show the spectrum of the scan step with the place being searched.
		band is the worker's VIEW line (tuner kHz of the first point, kHz per
		point, levels in hundredths of a dB), position the tuner kHz the
		engine is at or None, locks the (tuner kHz, ksym/s) found."""
		canvas = self["signalgraph"]
		width, height = 760, 254  # the Canvas widget size in the skin
		bg, grid, fg = 0x101c28, 0x374958, 0xe2ebf1
		trace, locked, target = 0x55c8ed, 0x6ee5a1, 0xffeb00
		levels = band["levels"]
		left, step = band["first"], band["step"]
		right = left + (len(levels) - 1) * step
		if len(levels) < 2:
			return
		self.spectrumShown = True
		canvas.fill(0, 0, width, height, bg)
		x0, x1 = 10, width - 11
		top, bottom = 34, height - 58
		span = x1 - x0 + 1
		def rf(freq):
			return lo - freq if inverted else lo + freq
		def xpos(freq):
			part = (freq - left) / float(right - left)
			return x0 + int(round((x1 - x0) * (1 - part if inverted else part)))
		def label(x, y, w, value, color=fg, size=18, align=0):
			canvas.writeText(x, y, w, size + 8, color, bg, gFont("Regular", size), value, align)
		ceiling = max(1000, 500 * (max(levels) // 500 + 1))
		label(x0, 4, span, title or _("Spectrum"), size=20)
		label(x0, 4, span, _("0 to %d dB relative power") % (ceiling // 100), size=16, align=RT_HALIGN_RIGHT)
		for i in range(5):
			y = top + (bottom - top) * i // 4
			canvas.line(x0, y, x1, y, grid)
		columns = min(span, len(levels))
		previous = None
		for i in range(columns):
			first = i * len(levels) // columns
			level = max(levels[first:max(first + 1, (i + 1) * len(levels) // columns)])
			column = columns - 1 - i if inverted else i
			point = (x0 + (x1 - x0) * column // max(1, columns - 1), bottom - (bottom - top) * min(level, ceiling) // ceiling)
			if previous is not None:
				canvas.line(previous[0], previous[1], point[0], point[1], trace)
			previous = point
		visible = [(freq, rate) for freq, rate in locks if left <= freq <= right]
		for freq, rate in visible:
			x = xpos(freq)
			canvas.fill(x - 1, top - 6, 3, 10, locked)
		if position is not None and left <= position <= right:
			canvas.fill(xpos(position) - 1, top, 2, bottom - top + 1, target)
		start, stop = sorted((rf(left), rf(right)))
		label(x0, bottom + 4, span // 3, "%d" % round(start / 1000.0))
		label(x0 + span // 3, bottom + 4, span // 3, "MHz", size=16, align=RT_HALIGN_CENTER)
		label(x0 + span * 2 // 3, bottom + 4, span - span * 2 // 3, "%d" % round(stop / 1000.0), align=RT_HALIGN_RIGHT)
		if position is not None:
			label(x0, bottom + 30, span // 2, _("Searching at %d MHz") % (rf(position) // 1000), target)
		label(x0 + span // 2, bottom + 30, span - span // 2, _("Found here: %d") % len(visible), locked, align=RT_HALIGN_RIGHT)
		canvas.flush()

	def stopDishMonitor(self):
		self.dishMonitorTimer.stop()
		if not self.spectrumHeld:
			save_sweep_history(self.tunerSlot, self.signalGraph)
		self.dishMonitor.close()
