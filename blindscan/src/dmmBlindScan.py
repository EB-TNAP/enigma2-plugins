from time import strftime, time

from Components.About import about
from Components.ActionMap import ActionMap, NumberActionMap
from Components.config import ConfigInteger, ConfigNothing, ConfigSelection, ConfigSubsection, ConfigYesNo, config, getConfigListEntry
from Components.ConfigList import ConfigListScreen
from Components.Label import Label
from Components.NimManager import getConfigSatlist, nimmanager
from Components.Sources.CanvasSource import CanvasSource
from Components.Sources.List import List
from Components.Sources.StaticText import StaticText
from enigma import eComponentScan, eDVBFrontendParameters, eDVBFrontendParametersSatellite, eDVBResourceManager, eDVBSatelliteEquipmentControl, eTimer, getBoxType, getDesktop
from Screens.MessageBox import MessageBox
from Screens.Screen import Screen
from Screens.ServiceScan import ServiceScan
from Tools.Directories import fileExists
from Tools.Transponder import ConvertToHumanReadable

from . import _
from .filters import TransponderFiltering
from .bsconfig import BOX_MODEL

XML_BLINDSCAN_DIR = "/tmp"

from .bsseek import SeekPlanner, isRelock  # noqa: F401  (also declares config.misc.blindscan_* settings)


def insertValues(xml, values):
	# The skin template is designed for an HD screen so the scaling factor is 720.
	# double negative to round up not round down
	return xml % tuple([int(-(x * getDesktop(0).size().height() // (-720))) for x in values])


class DmmBlindscanState(Screen):
	skin = insertValues("""
	<screen position="center,center" size="%d,%d" title="Satellite Blindscan">
		<widget name="text" position="%d,%d" size="%d,%d" font="Regular;%d" />
		<widget name="progress" position="%d,%d" size="%d,%d" font="Regular;%d" />
		<eLabel	position="%d,%d" size="%d,%d" backgroundColor="grey"/>
		<widget source="list" render="Listbox" position="%d,%d" size="%d,%d" scrollbarMode="showAlways" >
			<convert type="TemplatedMultiContent">
				{"template": [ MultiContentEntryText(pos = (%d, %d), size = (%d, %d), flags = RT_HALIGN_LEFT, text = %d) ],
				 "fonts": [gFont("Regular", %d)],
				 "itemHeight": %d
				}
			</convert>
		</widget>
		<eLabel	position="%d,%d" size="%d,%d" backgroundColor="grey"/>
		<widget name="post_action" position="%d,%d" size="%d,%d" font="Regular;%d" halign="center"/>
		<widget source="constellation" render="Canvas" position="%d-128,%d-128" size="256,256" correct_aspect="width" />
		<eLabel	position="%d,%d" size="%d,%d" backgroundColor="grey"/>
		<widget source="key_red" render="Label" position="%d,e-%d" size="%d,%d" backgroundColor="#0x009f1313" font="Regular;%d" foregroundColor="#0x00ffffff" halign="center" valign="center" />
		<widget source="key_green" render="Label" position="%d,e-%d" size="%d,%d" backgroundColor="#0x001f771f" font="Regular;%d" foregroundColor="#0x00ffffff" halign="center" valign="center" />
	</screen>
	""", [
		820, 580, # screen
		10, 10, 800, 25, 20, # text
		10, 40, 800, 25, 20, # progress
		10, 70, 800, 1, # eLabel
		10, 82, 524, 425, # list
		5, 2, 514, 22, 0, # template
		19, # fonts
		25, # itemHeight
		544, 70, 1, 449, # eLabel
		554, 90, 256, 140, 19, # post_action
		682, 382, # constellation, 554 + 128 = 682, 254 + 128 = 382
		10, 519, 800, 1, # eLabel
		15, 50, 180, 40, 20, # key_red
		210, 50, 180, 40, 20 # key_green
		])

	def __init__(self, session, fe_num, text):
		Screen.__init__(self, session)
		Screen.setTitle(self, _("Blind scan state"))
		self.skinName = ["DmmBlindscanState", "SatBlindscanState2"]
		self["list"] = List()
		self["text"] = Label()
		self["text"].setText(text)
		self["post_action"] = Label()
		self["progress"] = Label()
		self["key_red"] = StaticText(_("Cancel"))
		self["key_green"] = StaticText(_("Auto / Manual"))
		self["actions"] = ActionMap(["OkCancelActions", "ColorActions"],
		{
			"ok": self.keyOk,
			"cancel": self.keyCancel,
			"red": self.keyCancel,
			"green": self.keyGreen,
		}, -2)
		self.fe_num = fe_num
		self["constellation"] = CanvasSource()
		self.onLayoutFinish.append(self.updateConstellation)
		self.tmr = eTimer()
		self.tmr.callback.append(self.updateConstellation)
		self.constellation_supported = None
		if fe_num != -1:
			self.post_action = 1
			self.finished = 0
			self.keyGreen()
		else:
			self.post_action = -1

	def keyGreen(self):
		if self.finished:
			self.close(True)
		elif self.post_action != -1:
			self.post_action ^= 1
			if self.post_action:
				self["post_action"].setText(_("Service searching to be started MANUALLY by the user. To change this press green."))
			else:
				self["post_action"].setText(_("Service searching will start AUTOMATICALLY. To change this press green."))

	def setFinished(self):
		if self.post_action:
			self.finished = 1
			self["text"].setText(_("Transponder searching finished!"))
			self["post_action"].setText(_("Press green to start service searching."))
		else:
			self.close(True)

	def getConstellationBitmap(self, cnt=1):
		ret = []
		path = "/proc/stb/frontend/%d/constellation_bitmap" % self.fe_num
		if self.constellation_supported is None:
			s = fileExists(path)
			self.constellation_supported = s
			if not s:
				self["constellation"].fill(0, 0, 256, 256, 0x25101010)
				self["constellation"].flush()

		if self.constellation_supported:
			while cnt > 0:
				f = open(path, "r")
				ret.append(f.readline())
				cnt -= 1
				f.close()
		return ret

	def updateConstellation(self, constellation_bitmap_list=None):
		if not (self.constellation_supported or self.constellation_supported is None):
			return
		self["constellation"].fill(0, 0, 256, 256, 0x25101010)
		if constellation_bitmap_list:
			bitmap_list = constellation_bitmap_list
		else:
			bitmap_list = self.getConstellationBitmap()
		for bitmap in bitmap_list:
			Q = []
			I = []
			for pos in range(0, 30, 2):
				try:
					val = int(bitmap[pos:pos + 2], 16)
					val = 128 + (val - 256 if val > 127 else val)
					#val = (int(bitmap[pos:pos+2], 16) + 128) & 0xff
				except ValueError:
					print("[dmmBlindscan][updateConstellation] I constellation data broken at pos", pos)
					val = 0
				I.append(val)
			for pos in range(30, 60, 2):
				try:
					val = int(bitmap[pos:pos + 2], 16)
					val = 128 + (val - 256 if val > 127 else val)
					#val = (int(bitmap[pos:pos+2], 16) + 128) & 0xff
				except ValueError:
					print("[dmmBlindscan][updateConstellation] Q constellation data broken at pos", pos)
					val = 0
				Q.append(val)
			for i in range(15):
				self["constellation"].fill(I[i], Q[i], 1, 1, 0x25ffffff)
		self["constellation"].flush()
		if constellation_bitmap_list:
			self.tmr.start(3000, True)
		else:
			self.tmr.start(50, True)

	def keyOk(self):
		cur_sel = self["list"].current
		if cur_sel:
			self.updateConstellation(cur_sel[1])

	def keyCancel(self):
		self.tmr.stop()
		self.close(False)


def freq_round(freq, val):
	# Same rounding as Dreambox ScanSetup: nearest multiple of val.
	mod = freq % val
	if mod >= val // 2:
		return freq - mod + val
	return freq - mod


POL_CHAR = {
	eDVBFrontendParametersSatellite.Polarisation_Horizontal: "H",
	eDVBFrontendParametersSatellite.Polarisation_Vertical: "V",
	eDVBFrontendParametersSatellite.Polarisation_CircularLeft: "L",
	eDVBFrontendParametersSatellite.Polarisation_CircularRight: "R"}

# Symbol rate of the throw-away tune that makes the driver drop a finished or
# running blindscan (same trick as Dreambox ScanSetup, see driver_wa below).
DRIVER_WA_SYMBOL_RATE = 12345000

# A range that ends in "FAILED" further than this from its end, while the
# driver was still moving through the band, is treated as the enigma2 20 s
# blindscan tune timeout firing in an empty stretch, not as the driver
# finishing, and is continued (at most MAX_STALL_RETRIES times in a row).
STALL_MARGIN_KHZ = 20000
MAX_STALL_RETRIES = 5


class SatelliteTransponderSearchSupport:
	stateScreen = None	# DmmBlindscanState unless the host overrides it (set below)

	# Port of the satellite blindscan in Dreambox Screens/ScanSetup.py
	# (SatelliteTransponderSearchSupport) to TNAP/OpenPLi enigma2.
	#
	# Driver based blindscan ("Supports_Blind_Scan: yes" in /proc/bus/nim_sockets,
	# Si216x, ...), same protocol as eDVBScan::scanBlindSearch in lib/dvb/scan.cpp:
	#   - tune(parm, blindscan=True) with frequency = start of the range and
	#     symbol_rate = width of the range in MHz
	#   - each LOCK is a new transponder; tuning the SAME parameters again makes
	#     the driver continue from where it stopped
	#   - a tune failure means the range has been completed
	# Because the driver continues whenever it sees the same parameters, a new
	# range (or a new scan) that happens to use the same frequency and width as
	# the previous one would be taken for a continuation of a completed run and
	# fail at once - e.g. the vertical pass after the horizontal one. Dreambox
	# prevents that with a throw-away tune at SR 12345000 first (driver_wa); the
	# previous port replaced it with an extra 5 MHz horizontal "hack" range.
	#
	# Differences to the Dreambox original, all forced by TNAP/OpenPLi enigma2:
	#   - the frontend state change signal is not exposed to Python here, so the
	#     frontend is polled; tune() switches the state to TUNING synchronously,
	#     which makes a level-triggered poll safe
	#   - tuner_state is a string ("LOCKED", "FAILED", "LOSTLOCK", "TUNING")
	#   - tune() takes the blindscan flag (it selects the 20 s blindscan timeout)
	#
	# C-band: enigma2 reports frequency = driver IF + (tuned frequency - tuned IF).
	# That is right for a normal LNB but wrong for an inverted one (LO above the
	# signal), so found frequencies are converted back with the LO of the range.
	# Dreambox did this for a 5150 MHz LO only ("Hack for C-Band"); here it is
	# done for any inverted LO: C-band 5150, C-band 5750 and the band-stacked
	# 5150/5750 LNB (vertical on 5150, horizontal on 5750).

	def satelliteTransponderSearchSessionClosed(self, *val):
		user_aborted_scan = False
		self.timer.stop()
		self.releaseFrontend()
		print("[dmmBlindscan][satelliteTransponderSearchSessionClosed] val", val)
		if val and len(val):
			if val[0]:
				self.tlist = self.__tlist
			else:
				self.tlist = None
				user_aborted_scan = True
		self.satellite_search_session = None
		self.__tlist = None
		self.TransponderSearchFinished(user_aborted_scan)

	def updateStateSat(self):
		self.frontendStateChanged()

	# --- frequency helpers -----------------------------------------------------

	def isInvertedRange(self, bs_range):
		return bs_range[3] > bs_range[1]  # LO above the band

	def realFrequency(self, reported, base_freq, lo):
		# reported = IF_found + (base_freq - IF_base), IF_base = |base_freq - lo|
		if lo <= base_freq:
			return reported  # normal LNB: enigma2 already reports the real frequency
		if_base = abs(base_freq - lo)
		if_found = reported - (base_freq - if_base)
		return lo - if_found

	def currentRange(self):
		if self.current_range is None or self.current_range >= len(self.range_list):
			return None
		return self.range_list[self.current_range]

	# --- state machine ---------------------------------------------------------

	def frontendStateChanged(self):
		if self.frontend is None or self.parm is None:
			return
		x = {}
		self.frontend.getFrontendStatus(x)
		if not x:
			print("[dmmBlindscan][frontendStateChanged] getFrontendStatus failed")
			self.timer.start(1000, True)
			return
		tuner_state = x.get("tuner_state")
		state = self.satellite_search_session

		# throw-away tune done (locked or not): start the real blindscan range
		if self.driver_wa and tuner_state in ("LOCKED", "FAILED", "LOSTLOCK"):
			self.parm.symbol_rate = self.driver_wa
			self.driver_wa = False
			self.tuneNext()
			self.timer.start(self.poll_ms, True)
			return

		if tuner_state not in ("LOCKED", "FAILED", "LOSTLOCK", "TUNING"):
			print("[dmmBlindscan][frontendStateChanged] unhandled tuner state", tuner_state)
			self.timer.start(self.poll_ms, True)
			return

		bs_range = self.currentRange()
		lo = bs_range[3]
		band_base_freq = self.parm.frequency

		d = {}
		self.frontend.getTransponderData(d, False)
		d["tuner_type"] = 'DVB-S'
		reported = d.get("frequency", 0) or 0
		cur_freq = self.realFrequency(reported, band_base_freq, lo) if reported else None

		if tuner_state == "TUNING":
			if self.driver_wa:
				self.timer.start(self.poll_ms, True)
				return
			if self.auto_scan and cur_freq and bs_range[0] - 60000 <= cur_freq <= bs_range[1] + 60000:
				self.updateProgress(state, cur_freq)
			self.timer.start(self.poll_ms, True)
			return

		if tuner_state == "LOCKED":
			self.transponderLocked(state, d, cur_freq)
			if self.auto_scan:
				if self.parm is None:  # the planner ran out of intervals in the last range
					self.scanFinished(state)
					return
				self.stall_retries = 0
				self.last_fail_freq = None
				self.updateProgress(state, cur_freq)
				self.tuneNext()  # same parameters: the driver continues the range
				self.timer.start(self.poll_ms, True)
				return
		elif tuner_state == "LOSTLOCK" and self.auto_scan:
			# lock was lost again before it could be read; carry on with the range
			print("[dmmBlindscan][frontendStateChanged] LOSTLOCK, continuing range")
			self.tuneNext()
			self.timer.start(self.poll_ms, True)
			return
		elif self.auto_scan and self.planner:  # FAILED: this planned seek found nothing more
			self.planner.onFail()
			self.seekNextInterval()
			if self.parm is None:
				self.scanFinished(state)
				return
			self.updateProgress(state, None)
			self.tuneNext()
			self.timer.start(self.poll_ms, True)
			return
		elif self.auto_scan:  # FAILED
			if self.rangeStalled(bs_range, cur_freq, band_base_freq):
				self.stall_retries += 1
				print("[dmmBlindscan][frontendStateChanged] FAILED at %s, %d kHz before end of range, continuing (%d/%d)" % (
					cur_freq, self.remainingKhz(bs_range, cur_freq), self.stall_retries, MAX_STALL_RETRIES))
				self.tuneNext()
				self.timer.start(self.poll_ms, True)
				return
			print("[dmmBlindscan][frontendStateChanged] range %s completed" % str(bs_range[:3]))
			self.stall_retries = 0
			self.last_fail_freq = None
			self.parm = self.setNextRange()
			if self.parm is None:
				self.scanFinished(state)
				return
			self.startRange()
			self.updateProgress(state, None)
			self.timer.start(self.poll_ms, True)
			return

		# manual (stepping) mode: LOCKED already advanced self.parm; FAILED/LOSTLOCK step on
		if tuner_state != "LOCKED":
			self.parm.frequency += self.parm.symbol_rate
		print("[dmmBlindscan][frontendStateChanged] NEXT freq", self.parm.frequency)
		if self.parm.frequency > self.range_list[self.current_range][1]:
			self.parm = self.setNextRange()
			if self.parm is None:
				self.scanFinished(state)
				return
		self.updateProgress(state, None)
		self.tuneNext()
		self.timer.start(self.poll_ms, True)

	def transponderLocked(self, state, d, freq):
		r = ConvertToHumanReadable(d)
		sr = d.get("symbol_rate", -1)
		if freq is None or sr is None or sr < 0:
			print("[dmmBlindscan][transponderLocked] WARNING blind SR is < 0... skip")
			if not self.auto_scan:
				self.parm.frequency += self.parm.symbol_rate
			else:
				self.seekAfterLock(freq, 0)
			return
		parm = eDVBFrontendParametersSatellite()
		parm.frequency = freq_round(freq, 250)
		parm.symbol_rate = min(freq_round(sr, 500), 45000000)
		parm.fec = d.get("fec_inner", eDVBFrontendParametersSatellite.FEC_Auto)
		fec_inner = r.get("fec_inner", "Auto")
		if parm.fec == eDVBFrontendParametersSatellite.FEC_None:
			parm.fec = eDVBFrontendParametersSatellite.FEC_Auto
			fec_inner = "Auto"
		parm.inversion = eDVBFrontendParametersSatellite.Inversion_Unknown
		parm.polarisation = d.get("polarization", self.parm.polarisation)
		parm.orbital_position = d.get("orbital_position", self.orb_pos)
		parm.system = d.get("system", eDVBFrontendParametersSatellite.System_DVB_S)
		parm.modulation = d.get("modulation", eDVBFrontendParametersSatellite.Modulation_QPSK)
		if parm.system == eDVBFrontendParametersSatellite.System_DVB_S2:
			parm.rolloff = d.get("rolloff", eDVBFrontendParametersSatellite.RollOff_alpha_0_35)
			parm.pilot = d.get("pilot", eDVBFrontendParametersSatellite.Pilot_Unknown)
		if hasattr(parm, "is_id"):
			parm.is_id = d.get("is_id", eDVBFrontendParametersSatellite.No_Stream_Id_Filter)
		if hasattr(parm, "pls_mode"):
			parm.pls_mode = d.get("pls_mode", eDVBFrontendParametersSatellite.PLS_Gold)
		if hasattr(parm, "pls_code"):
			parm.pls_code = d.get("pls_code", eDVBFrontendParametersSatellite.PLS_Default_Gold_Code)
		if hasattr(parm, "t2mi_plp_id"):
			parm.t2mi_plp_id = d.get("t2mi_plp_id", eDVBFrontendParametersSatellite.No_T2MI_PLP_Id)
		if hasattr(parm, "t2mi_pid"):
			parm.t2mi_pid = d.get("t2mi_pid", eDVBFrontendParametersSatellite.T2MI_Default_Pid)

		fstr = "%s %s %s %s %s %s" % (
			str(parm.frequency // 1000),
			POL_CHAR.get(parm.polarisation, ""),
			str(parm.symbol_rate // 1000),
			fec_inner,
			r.get("system", ""),
			r.get("modulation", ""))

		if self.auto_scan:
			print("[dmmBlindscan][transponderLocked] LOCKED at", freq, POL_CHAR.get(parm.polarisation, ""), "reported", d.get("frequency"))
		else:
			print("[dmmBlindscan][transponderLocked] LOCKED at", freq, "SEARCHED at", self.parm.frequency, "half bw", (135 * ((sr + 1000) // 1000) // 200), "half search range", (self.parm.symbol_rate // 2))
			self.parm.frequency = freq
			self.parm.frequency += (135 * ((sr + 999) // 1000) // 200)
			self.parm.frequency += self.parm.symbol_rate // 2

		parm_list = self.runFilters([parm], self.__tlist)  # at most one transponder in, at most one out
		if parm_list and self.planner and self.isRelock(parm_list[0]):
			# The hybrid planner seeks some spectrum more than once (retry, gap seeks,
			# the driver's ~35 MHz look-back), so the driver can lock the same carrier
			# again. That repeat is an artefact of the planner, not a second transponder,
			# so it is dropped here whatever "Disable remove duplicates" is set to.
			print("[dmmBlindscan][hybrid] re-lock of %d %d kS/s, not added again" % (parm_list[0].frequency // 1000, parm_list[0].symbol_rate // 1000))
			parm_list = []
		if parm_list:
			self.__tlist.append(parm_list[0])
			bm = state.getConstellationBitmap(5)
			self.tp_found.append((fstr, bm))
			state.updateConstellation(bm)
			if len(self.tp_found) > 1:
				state["list"].updateList(self.tp_found)
			else:
				state["list"].setList(self.tp_found)
				state["list"].setIndex(0)
		else:
			print("[dmmBlindscan][transponderLocked] transponder removed by filters, %s" % fstr)
		if self.auto_scan:
			self.seekAfterLock(freq, parm.symbol_rate)

	def remainingKhz(self, bs_range, freq):
		if freq is None:
			return bs_range[1] - bs_range[0]
		if self.isInvertedRange(bs_range):
			return max(0, freq - bs_range[0])  # inverted: the scan runs downwards in frequency
		return max(0, bs_range[1] - freq)

	def rangeStalled(self, bs_range, freq, base_freq):
		# FAILED can also be enigma2's 20 s blindscan tune timeout firing while the
		# driver is still crossing an empty stretch of band. Carry on in that case,
		# but only when the driver reports its search position (otherwise there is
		# no way to tell a timeout from the real end) and keeps making progress.
		if freq is None or self.stall_retries >= MAX_STALL_RETRIES:
			return False
		if abs(freq - base_freq) <= 1000:
			return False  # driver does not report its position
		if self.remainingKhz(bs_range, freq) <= STALL_MARGIN_KHZ:
			return False
		moved = self.last_fail_freq is None or abs(freq - self.last_fail_freq) > 1000
		self.last_fail_freq = freq
		return moved

	def updateProgress(self, state, freq):
		if state is None:
			return
		mhz_complete, mhz_done = self.stats(freq)
		if freq is None:
			freq = self.parm.frequency
		seconds_done = int(time() - self.start_time)
		tmpstr = "%d%s, %d/%dMHz, " % ((freq + 500) // 1000, POL_CHAR.get(self.parm.polarisation, ""), mhz_done, mhz_complete)
		tmpstr += _("%d transponder(s) found") % len(self.tp_found)
		seconds_complete = (seconds_done * mhz_complete) // max(mhz_done, 1)
		tmpstr += ', ' + _("%d:%02d/%d:%02dmin") % (seconds_done // 60, seconds_done % 60, seconds_complete // 60, seconds_complete % 60)
		state["progress"].setText(tmpstr)

	def scanFinished(self, state):
		mhz_complete, mhz_done = self.stats(None)
		seconds_done = int(time() - self.start_time)
		tmpstr = _("%dMHz scanned") % mhz_complete
		tmpstr += ', '
		tmpstr += _("%d transponders found at %d:%02d min") % (len(self.tp_found), seconds_done // 60, seconds_done % 60)
		print("[dmmBlindscan][scanFinished] %s" % tmpstr)
		self.timer.stop()
		if state is not None:
			state["progress"].setText(tmpstr)
			state.setFinished()
		self.releaseFrontend()

	def isRelock(self, tp):
		return isRelock(tp, self.__tlist)

	def seekAfterLock(self, locked_freq, sr):
		# Dreambox drivers keep their own seek position, so re-tuning the same
		# request continues the seek. Elsewhere the SeekPlanner decides.
		if not self.planner:
			return
		self.planner.onLock(locked_freq, sr)
		self.seekNextInterval()

	def seekNextInterval(self):
		nxt = self.planner.next() if self.planner else None
		if nxt is None:
			self.parm = self.setNextRange()
			return
		self.parm.frequency, self.parm.symbol_rate = nxt

	def tuneNext(self):
		if self.parm is not None and self.frontend is not None:
			print("[dmmBlindscan][tuneNext] pos %d, freq %d, sr %d, pol %d, sys %d" % (self.parm.orbital_position, self.parm.frequency, self.parm.symbol_rate, self.parm.polarisation, self.parm.system))
			tparm = eDVBFrontendParameters()
			tparm.setDVBS(self.parm, False)
			self.frontend.tune(tparm, bool(self.auto_scan and not self.driver_wa))

	def startRange(self):
		# Driver based scan: always start a range with the throw-away tune, so the
		# driver never mistakes it for the continuation of the previous range (or of
		# an earlier scan with the same parameters). The throw-away tune is a normal
		# tune, so it also sets the new polarisation/band on the LNB beforehand.
		if self.auto_scan:
			self.driver_wa = self.parm.symbol_rate
			self.parm.symbol_rate = DRIVER_WA_SYMBOL_RATE
			if hasattr(self.parm, "is_id"):
				self.parm.is_id = eDVBFrontendParametersSatellite.No_Stream_Id_Filter
		self.tuneNext()

	def setNextRange(self):
		if self.current_range is None:
			self.current_range = 0
		else:
			self.current_range += 1
		print("[dmmBlindscan][setNextRange] self.current_range", self.current_range)
		if len(self.range_list) > self.current_range:
			bs_range = self.range_list[self.current_range]
			print("[dmmBlindscan][setNextRange] Sat Blindscan current range", bs_range)
			parm = eDVBFrontendParametersSatellite()
			# inverted (C-band) LNB: the lowest IF is at the TOP of the band, so a
			# driver scan (which runs upwards in IF) starts at the range stop
			if self.auto_scan and self.isInvertedRange(bs_range):
				parm.frequency = bs_range[1]
			else:
				parm.frequency = bs_range[0]
			if self.nim.isCompatible("DVB-S2"):
				steps = {5: 2000, 4: 4000, 3: 6000, 2: 8000, 1: 10000}[self.dmmBlindscan.accuracy.value]
				parm.system = self.dmmBlindscan.system.value
				parm.pilot = eDVBFrontendParametersSatellite.Pilot_Unknown
				parm.rolloff = eDVBFrontendParametersSatellite.RollOff_alpha_0_35
				parm.pls_mode = eDVBFrontendParametersSatellite.PLS_Gold
				parm.is_id = eDVBFrontendParametersSatellite.No_Stream_Id_Filter
				parm.pls_code = eDVBFrontendParametersSatellite.PLS_Default_Gold_Code
				if hasattr(parm, "t2mi_plp_id"):
					parm.t2mi_plp_id = eDVBFrontendParametersSatellite.No_T2MI_PLP_Id
				if hasattr(parm, "t2mi_pid"):
					parm.t2mi_pid = eDVBFrontendParametersSatellite.T2MI_Default_Pid
			else:
				steps = 4000
				parm.system = eDVBFrontendParametersSatellite.System_DVB_S
			if self.auto_scan:
				parm.symbol_rate = (bs_range[1] - bs_range[0]) // 1000  # search width in MHz
			else:
				parm.symbol_rate = steps
			self.planner = None
			if self.auto_scan and self.seek_restart:
				self.planner = SeekPlanner(bs_range[0], bs_range[1], self.is_c_band_scan, config.misc.blindscan_max_gap_seeks.value)
				nxt = self.planner.next()
				if nxt:
					parm.frequency, parm.symbol_rate = nxt
			parm.fec = eDVBFrontendParametersSatellite.FEC_Auto
			parm.inversion = eDVBFrontendParametersSatellite.Inversion_Unknown
			parm.polarisation = bs_range[2]
			parm.orbital_position = self.orb_pos
			parm.modulation = eDVBFrontendParametersSatellite.Modulation_QPSK
			return parm
		return None

	def stats(self, freq=None):
		if freq is None:
			freq = self.parm.frequency if self.parm is not None else None
		mhz_complete = 0
		mhz_done = 0
		for cnt, bs_range in enumerate(self.range_list):
			mhz = (bs_range[1] - bs_range[0]) // 1000
			mhz_complete += mhz
			if self.current_range is None or cnt > self.current_range:
				continue
			if cnt < self.current_range or freq is None:
				mhz_done += mhz if cnt < self.current_range else 0
				continue
			if self.planner:
				done = mhz - self.planner.remaining() // 1000
			elif self.auto_scan and self.isInvertedRange(bs_range):
				done = (bs_range[1] - freq) // 1000
			else:
				done = (freq - bs_range[0]) // 1000
			mhz_done += max(0, min(mhz, done))
		return mhz_complete, mhz_done

	def openFrontend(self):
		res_mgr = eDVBResourceManager.getInstance()
		if res_mgr:
			self.raw_channel = res_mgr.allocateRawChannel(self.feid)
			if self.raw_channel:
				self.frontend = self.raw_channel.getFrontend()
				if self.frontend:
					return True
				else:
					print("[dmmBlindscan][openFrontend] getFrontend failed")
			else:
				print("[dmmBlindscan][openFrontend] getRawChannel failed")
		else:
			print("[dmmBlindscan][openFrontend] getResourceManager instance failed")
		return False

	def prepareFrontend(self):
		self.releaseFrontend()
		if not self.openFrontend():
			self.session.nav.stopService()
			if not self.openFrontend():
				if self.session.pipshown:
					if hasattr(self.session, 'infobar'):
						try:
							slist = self.session.infobar.servicelist
							if slist and slist.dopipzap:
								slist.togglePipzap()
						except:
							pass
					self.session.pipshown = False
					if hasattr(self.session, 'pip'):
						del self.session.pip
				self.openFrontend()
		return self.frontend and True or False

	def releaseFrontend(self):
		if hasattr(self, 'frontend'):
			del self.frontend
		if hasattr(self, 'raw_channel'):
			del self.raw_channel
		self.frontend = None
		self.raw_channel = None

	def getBandCutoff(self):
		# Universal LNB: 11700000. C-band LNBs report their LO/threshold, which is
		# above the band and therefore never splits a range.
		try:
			cutoffs = eDVBSatelliteEquipmentControl.getInstance().getBandCutOffFrequency(self.feid, self.orb_pos)
			if cutoffs:
				return int(cutoffs[0])
		except Exception as e:
			print("[dmmBlindscan][getBandCutoff] %s" % str(e))
		return 11700000 if self.is_Ku_band_scan else 0

	def startSatelliteTransponderSearch(self):
		self.releaseFrontend()
		self.nim = nimmanager.nim_slots[self.feid]
		tunername = nimmanager.getNimName(self.feid)
		self.__tlist = []
		self.tp_found = []
		self.current_range = None
		self.range_list = []  # tuples (start kHz, stop kHz, polarisation, LO kHz)
		self.parm = None
		self.driver_wa = False
		self.stall_retries = 0
		self.last_fail_freq = None
		self.poll_ms = 500
		tuner_no = -1

		print("[dmmBlindscan][startSatelliteTransponderSearch] tunername", tunername)
		self.auto_scan = nimmanager.nim_slots[self.feid].supportsBlindScan() or tunername.startswith('Si216')
		# Dreambox drivers keep their own seek position; everything else gets
		# their seeks planned explicitly (see SeekPlanner).
		self.seek_restart = self.auto_scan and BOX_MODEL != "dreambox"
		self.planner = None
		if self.auto_scan or tunername == "Alps BSBE1 C01A/D01A." or (tunername != "BCM4501" and "BCM45" in tunername):
			if not self.prepareFrontend():
				print("[dmmBlindscan][startSatelliteTransponderSearch] couldn't allocate tuner %d for blindscan!" % self.feid)
				text = _("Sorry, this tuner is in use.")
				if self.session.nav.getRecordings():
					text += _("\nA recording is in progress.")
				self.session.open(MessageBox, text, MessageBox.TYPE_ERROR)
				return

			band_cutoff_frequency = self.getBandCutoff()

			s1 = self.dmmBlindscan.freq_start.value * 1000
			s2 = self.dmmBlindscan.freq_stop.value * 1000
			user_start = self.min_freq = min(s1, s2)
			user_stop = self.max_freq = max(s1, s2)

			pols = {eDVBFrontendParametersSatellite.Polarisation_Horizontal: "horizontal", eDVBFrontendParametersSatellite.Polarisation_Vertical: "vertical"}
			for pol in (eDVBFrontendParametersSatellite.Polarisation_Horizontal, eDVBFrontendParametersSatellite.Polarisation_Vertical):
				if pols[pol] not in self.dmmBlindscan.polarization.value:
					continue
				lo = self.loForPolarisation(pol)
				pol_limits = [x * 1000 for x in self.polarisationFreqLimits(pol)]
				start = max(user_start, pol_limits[0])
				stop = min(user_stop, pol_limits[1])
				if start >= stop:
					print("[dmmBlindscan][startSatelliteTransponderSearch] %s: %d-%d kHz is outside what this LNB receives on that polarisation (%d-%d kHz), skipped" % (pols[pol], user_start, user_stop, pol_limits[0], pol_limits[1]))
					continue
				if self.auto_scan:  # hack for driver based blindscan... extend search range +/- 50MHz
					start = max(start - 50000, pol_limits[0])
					stop = min(stop + 50000, pol_limits[1])
				if self.auto_scan and band_cutoff_frequency and start < band_cutoff_frequency < stop:
					self.range_list.append((start, band_cutoff_frequency, pol, self.loForFrequency(pol, start)))
					self.range_list.append((band_cutoff_frequency, stop, pol, self.loForFrequency(pol, stop)))
				else:
					self.range_list.append((start, stop, pol, lo if lo else self.loForFrequency(pol, start)))

			print("[dmmBlindscan][startSatelliteTransponderSearch] self.range_list", self.range_list)

			self.start_time = time()
			self.parm = self.setNextRange()
			if self.parm is not None:
				self.startRange()
				tmpstr = _("Searching for active satellite transponders...")
			else:
				tmpstr = _("Nothing to scan! Press Exit!")
			x = {}
			self.frontend.getFrontendData(x)
			tuner_no = x.get("tuner_number", self.feid)
		else:
			if "Sundtek DVB-S" in tunername:
				tmpstr = _("Use Sundtek full hardware blind scan!")
			else:
				tmpstr = _("Hardware blind scan is not supported by this tuner (%s)!") % tunername
			self.session.open(MessageBox, tmpstr, MessageBox.TYPE_ERROR)
			return
		self.satellite_search_session = self.session.openWithCallback(self.satelliteTransponderSearchSessionClosed, self.stateScreen or DmmBlindscanState, tuner_no, tmpstr)
		self.timer = eTimer()
		self.timer.callback.append(self.updateStateSat)
		self.timer.start(self.poll_ms, True)


class DmmBlindscan(ConfigListScreen, Screen, SatelliteTransponderSearchSupport, TransponderFiltering):
	def __init__(self, session):
		Screen.__init__(self, session)
		self.skinName = ["DmmBlindscanScreen", "Blindscan", "Setup"]
		Screen.setTitle(self, _("Blind scan for DVB-S2 tuners"))
		self.updateSatList()
		self.service = session.nav.getCurrentService()
		self.feinfo = None
		self.is_c_band_scan = False
		self.c_band_lnb_type = None
		self.is_Ku_band_scan = False
		self.user_defined_lnb_scan = False
		self.user_defined_lnb_lo_freq = 0
		frontendData = None

		if self.service is not None:
			self.feinfo = self.service.frontendInfo()
			frontendData = self.feinfo and self.feinfo.getAll(True)
		self.createConfig(frontendData)
		del self.feinfo
		del self.service
		self.session.postScanService = self.session.nav.getCurrentlyPlayingServiceOrGroup()

		self["actions"] = NumberActionMap(["SetupActions"],
		{
			"cancel": self.keyCancel,
		}, -2)

		self["actions2"] = NumberActionMap(["SetupActions"],
		{
			"ok": self.keyGo,
			"save": self.keyGo,
		}, -2)
		self["actions2"].setEnabled(False)

		self["key_red"] = StaticText(_("Exit"))
		self["key_green"] = StaticText("")
		self["description"] = Label("")

		self.list = []
		ConfigListScreen.__init__(self, self.list)
		if self.scan_nims.value == "": # no usable nims were found (handled in createConfig())
			self["introduction"] = Label(_("Please setup your tuner configuration."))
		else:
			self["introduction"] = Label("")
			self.createSetup()

		if not self.selectionChanged in self["config"].onSelectionChanged:
			self["config"].onSelectionChanged.append(self.selectionChanged)
		self.selectionChanged()

	def selectionChanged(self):
		self["description"].setText(self["config"].getCurrent() and len(self["config"].getCurrent()) > 2 and self["config"].getCurrent()[2] or "")

	# for summary:
	def changedEntry(self):
		for x in self.onChangedEntry:
			x()

	def getCurrentEntry(self):
		return self["config"].getCurrent() and self["config"].getCurrent()[0] or ""

	def getCurrentValue(self):
		return self["config"].getCurrent() and str(self["config"].getCurrent()[1].getText()) or ""

	def updateSatList(self):
		self.satList = []
		for slot in nimmanager.nim_slots:
			if slot.isCompatible("DVB-S"):
				self.satList.append(nimmanager.getSatListForNim(slot.slot))
			else:
				self.satList.append(None)

	def createSetup(self):
		if self.scan_nims == []:
			return
		self.list = []
		index_to_scan = int(self.scan_nims.value)
		print("[dmmBlindscan][createSetup] ID: ", index_to_scan)

		self.tunerEntry = getConfigListEntry(_("Tuner"), self.scan_nims, _("Select a tuner that is configured for the satellite you wish to search"))
		self.list.append(self.tunerEntry)

		nim = nimmanager.nim_slots[index_to_scan]

		tunername = nimmanager.getNimName(index_to_scan)

		self.updateSatList()
#			selected_sat_pos = self.scan_satselection[index_to_scan].value
		self.satelliteEntry = getConfigListEntry(_("Satellite"), self.scan_satselection[index_to_scan], _("Select the satellite you wish to search"))
		self.list.append(self.satelliteEntry)

		if not self.SatBandCheck():
			self["config"].list = self.list
			self["config"].l.setList(self.list)
			self["actions2"].setEnabled(False)
			self["key_green"].setText("")
			self["introduction"].setText(_("LNB of current satellite not compatible with plugin"))
			return
		else:
			self["introduction"].setText(_("Press OK to start the scan."))
			self.updateFreqLimits()

		self.searchtypeEntry = getConfigListEntry(_("Search type"), self.search_type, _('"scan for channels" searches for channels and saves them to your receiver; "Save to XML" does a transponder search and saves the results in satellites.xml format and stores it in /tmp'))
		self.list.append(self.searchtypeEntry)
		freq_help = _("Frequency values must be between %d MHz and %d MHz") % (self.freq_limits[0], self.freq_limits[1] - 1)
		if self.c_band_lnb_type == "c_band_bandstack":
			freq_help += _(" (%s LNB: vertical is searched on 3000-4200 MHz, horizontal on 3600-4800 MHz)") % self.cBandLnb()["name"]
		elif self.cBandLnb():
			freq_help += _(" (%s LNB)") % self.cBandLnb()["name"]
		self.list.append(getConfigListEntry(_("Scan start frequency"), self.dmmBlindscan.freq_start, freq_help))
		self.list.append(getConfigListEntry(_("Scan stop frequency"), self.dmmBlindscan.freq_stop, _("Frequency values must be between %d MHz and %d MHz") % (self.freq_limits[0] + 1, self.freq_limits[1])))
		self.list.append(getConfigListEntry(_("Polarisation"), self.dmmBlindscan.polarization, _("Polarisation, select horizontal, vertical or both.")))
		self.list.append(getConfigListEntry(_("Scan start symbolrate"), self.dmmBlindscan.sr_start, _("Symbol rate values are in megasymbols; enter a value between %d and %d") % (self.sr_limits[0], self.sr_limits[1] - 1)))
		self.list.append(getConfigListEntry(_("Scan stop symbolrate"), self.dmmBlindscan.sr_stop, _("Symbol rate values are in megasymbols; enter a value between %d and %d") % (self.sr_limits[0] + 1, self.sr_limits[1])))
		if nim.isCompatible("DVB-S2") and not (nimmanager.nim_slots[index_to_scan].supportsBlindScan() or tunername in ("Si2166B", "Si2169C")):
			self.list.append(getConfigListEntry(_("Accuracy (higher is better)"), self.dmmBlindscan.accuracy, _("Select between 1 and 5. Higher numbers give more accurat search results.")))
		if self.search_type.value == "services":
			self.list.append(getConfigListEntry(_("Clear before scan"), self.dmmBlindscan.scan_clearallservices, _('If you select "yes" all channels on the satellite being search will be deleted before starting the current search, yes (keep feeds) means the same but hold all feed services/transponders.')))
			self.list.append(getConfigListEntry(_("Only free scan"), self.dmmBlindscan.scan_onlyfree, _('If you select "yes" the scan will only save channels that are not encrypted; "no" will find encrypted and non-encrypted channels.')))
			self.onlyUnknownTpsEntry = getConfigListEntry(_("Only scan unknown transponders"), self.dmmBlindscan.dont_scan_known_tps, _('If you select "yes" the scan will only search transponders not listed in satellites.xml'))
			self.list.append(self.onlyUnknownTpsEntry)
			if not self.dmmBlindscan.dont_scan_known_tps.value:
				self.list.append(getConfigListEntry(_("Disable sync with known transponders"), self.dmmBlindscan.disable_sync_with_known_tps, _('CAUTION: If you select "yes" the scan will not sync with transponders listed in satellites.xml. Default is "no". Only change this if you understand why you are doing it.')))
			self.list.append(getConfigListEntry(_("Disable remove duplicates"), self.dmmBlindscan.disable_remove_duplicate_tps, _('CAUTION: If you select "yes" the scan will not remove "duplicated" transponders from the list. Default is "no". Only change this if you understand why you are doing it.')))
			self.list.append(getConfigListEntry(_("Filter out adjacent satellites"), self.dmmBlindscan.filter_off_adjacent_satellites, _('When a neighbouring satellite is very strong this avoids searching transponders known to be coming from the neighbouring satellite.')))
#		self.list.append(getConfigListEntry(_("Scan multiple times"), self.dmmBlindscan.multiple_scan,_('Scan all frequencies multiple times to capture transponders missed on the first attempt.')))

		self["config"].list = self.list
		self["config"].l.setList(self.list)

		self["key_green"].setText(_("Scan"))
		self["actions2"].setEnabled(True)

	def Satexists(self, tlist, pos):
		for x in tlist:
			if x == pos:
				return 1
		return 0

	def newConfig(self):
		cur = self["config"].getCurrent()
		if cur in (self.tunerEntry, self.satelliteEntry, self.searchtypeEntry, self.onlyUnknownTpsEntry):
			self.createSetup()

	def createConfig(self, frontendData):
		self.tunerEntry = None
		self.satelliteEntry = None
		self.searchtypeEntry = None
		self.onlyUnknownTpsEntry = None

		defaultSat = {
			"orbpos": 192,
			"system": eDVBFrontendParametersSatellite.System_DVB_S,
			"frequency": 11836,
			"inversion": eDVBFrontendParametersSatellite.Inversion_Unknown,
			"symbolrate": 27500,
			"polarization": eDVBFrontendParametersSatellite.Polarisation_Horizontal,
			"fec": eDVBFrontendParametersSatellite.FEC_Auto,
			"fec_s2": eDVBFrontendParametersSatellite.FEC_9_10,
			"modulation": eDVBFrontendParametersSatellite.Modulation_QPSK}

		if frontendData is not None:
			ttype = frontendData.get("tuner_type", "UNKNOWN")
			if ttype == "DVB-S":
				defaultSat["system"] = frontendData.get("system", eDVBFrontendParametersSatellite.System_DVB_S)
				defaultSat["frequency"] = frontendData.get("frequency", 0) // 1000
				defaultSat["inversion"] = frontendData.get("inversion", eDVBFrontendParametersSatellite.Inversion_Unknown)
				defaultSat["symbolrate"] = frontendData.get("symbol_rate", 0) // 1000
				defaultSat["polarization"] = frontendData.get("polarization", eDVBFrontendParametersSatellite.Polarisation_Horizontal)
				defaultSat["modulation"] = frontendData.get("modulation", eDVBFrontendParametersSatellite.Modulation_QPSK)
				if defaultSat["system"] == eDVBFrontendParametersSatellite.System_DVB_S2:
					defaultSat["fec_s2"] = frontendData.get("fec_inner", eDVBFrontendParametersSatellite.FEC_Auto)
					defaultSat["rolloff"] = frontendData.get("rolloff", eDVBFrontendParametersSatellite.RollOff_alpha_0_35)
					defaultSat["pilot"] = frontendData.get("pilot", eDVBFrontendParametersSatellite.Pilot_Unknown)
				else:
					defaultSat["fec"] = frontendData.get("fec_inner", eDVBFrontendParametersSatellite.FEC_Auto)
				defaultSat["orbpos"] = frontendData.get("orbital_position", 0)

		self.dmmBlindscan = ConfigSubsection()
		self.dmmBlindscan.scan_clearallservices = ConfigSelection(default="no", choices=[("no", _("no")), ("yes", _("yes")), ("yes_hold_feeds", _("yes (keep feeds)"))])
		self.dmmBlindscan.scan_onlyfree = ConfigYesNo(default=False)

		self.sr_limits = (1, 60)
		sr_defaults = (2, 45)
		self.dmmBlindscan.sr_start = ConfigInteger(default=sr_defaults[0], limits=(self.sr_limits[0], self.sr_limits[1] - 1))
		self.dmmBlindscan.sr_stop = ConfigInteger(default=sr_defaults[1], limits=(self.sr_limits[0] + 1, self.sr_limits[1]))

		self.dmmBlindscan.dont_scan_known_tps = ConfigYesNo(default=False)
		self.dmmBlindscan.disable_sync_with_known_tps = ConfigYesNo(default=False)
		self.dmmBlindscan.disable_remove_duplicate_tps = ConfigYesNo(default=False)
		self.dmmBlindscan.filter_off_adjacent_satellites = ConfigSelection(default="1", choices=[
			("0", _("no")),
			("1", _("up to 1 degree")),
			("2", _("up to 2 degrees")),
			("3", _("up to 3 degrees"))])

		nim_list = []
		for n in nimmanager.nim_slots:
			if not n.isCompatible("DVB-S"):
				continue
			if hasattr(n, 'isFBCLink') and n.isFBCLink():
				continue
			if n.config_mode == "nothing":
				continue
			try:
				if n.config_mode == "advanced" and int(n.config.advanced.sat[3607].lnb.value) != 0:
					continue
			except:
				pass
			if len(nimmanager.getSatListForNim(n.slot)) < 1:
				if n.config_mode in ("advanced", "simple"):
					config.Nims[n.slot].configMode.value = "nothing"
					config.Nims[n.slot].configMode.save()
				continue
			if n.config_mode in ("loopthrough", "satposdepends"):
				root_id = nimmanager.sec.getRoot(n.slot_id, int(n.config.connectedTo.value))
				if n.type == nimmanager.nim_slots[root_id].type: # check if connected from a DVB-S to DVB-S2 Nim or vice versa
					continue
			nim_list.append((str(n.slot), n.friendly_full_description))
		self.scan_nims = ConfigSelection(choices=nim_list)

		# this is not currently a user option
		self.dmmBlindscan.system = ConfigSelection(default=eDVBFrontendParametersSatellite.System_DVB_S2,
			choices=[(eDVBFrontendParametersSatellite.System_DVB_S2, _("DVB-S + DVB-S2")),
				(eDVBFrontendParametersSatellite.System_DVB_S, _("DVB-S only"))])

		self.dmmBlindscan.accuracy = ConfigSelection(default=2, choices=[(1, "1"), (2, "2"), (3, "3"), (4, "4"), (5, "5")])
#		self.dmmBlindscan.multiple_scan = ConfigSelection(default = 1, choices = [(1, "only scan once"), (2, "scan twice"), (3, "scan three times")])
		self.search_type = ConfigSelection(default="services", choices=[
			("services", _("scan for channels")),
			("xml", _("save to XML file"))])

		self.dmmBlindscan.polarization = ConfigSelection(default="vertical and horizontal", choices=[
			("vertical and horizontal", _("vertical and horizontal")),
			("vertical", _("vertical")),
			("horizontal", _("horizontal"))])
		self.nim_sat_frequency_range = []
		self.nim_sat_band_cutoff_frequency = []
		self.scan_satselection = []
		for slot in nimmanager.nim_slots:
			slot_id = slot.slot
			if slot.isCompatible("DVB-S"):
				satlist_for_slot = self.satList[slot_id]
				self.scan_satselection.append(getConfigSatlist(defaultSat["orbpos"], satlist_for_slot))
				sat_freq_range = {(10700000, 12750000)}
				sat_band_cutoff = {11700000}
				for sat in satlist_for_slot:
					orbpos = sat[0]
				self.nim_sat_frequency_range.append(sat_freq_range)
				self.nim_sat_band_cutoff_frequency.append(sat_band_cutoff)
			else:
				self.nim_sat_frequency_range.append(None)
				self.nim_sat_band_cutoff_frequency.append(None)
				self.scan_satselection.append(None)

		self.updateFreqLimits()

	# C-band LNBs (all inverted: LO above the signal). The band each one can
	# deliver to a 950-2150 MHz tuner is LO-2150 .. LO-950 MHz.
	#   c_band            5150 MHz                        3000-4200 MHz
	#   c_band_5750       5750 MHz                        3600-4800 MHz
	#   c_band_bandstack  V on 5150 MHz, H on 5750 MHz    V 3000-4200, H 3600-4800
	C_BAND_LNBS = {
		"c_band": {"lo_v": 5150, "lo_h": 5150, "default": (3400, 4200), "name": "C-band 5150"},
		"c_band_5750": {"lo_v": 5750, "lo_h": 5750, "default": (3625, 4800), "name": "C-band 5750"},
		"c_band_bandstack": {"lo_v": 5150, "lo_h": 5750, "default": (3400, 4800), "name": "C-band bandstack 5150/5750"},
	}

	def cBandLnb(self):
		return self.C_BAND_LNBS.get(self.c_band_lnb_type)

	def loForFrequency(self, pol, freq_khz=None):
		"""LO in kHz the LNB uses for this polarisation (and, for a universal LNB, band)."""
		cb = self.cBandLnb()
		if cb:
			return (cb["lo_v"] if pol == eDVBFrontendParametersSatellite.Polarisation_Vertical else cb["lo_h"]) * 1000
		if self.user_defined_lnb_scan:
			return self.user_defined_lnb_lo_freq * 1000
		if freq_khz is not None and freq_khz >= 11700000:
			return self.universal_lo_freq["high"] * 1000
		return self.universal_lo_freq["low"] * 1000

	def loForPolarisation(self, pol):
		cb = self.cBandLnb()
		if cb:
			return self.loForFrequency(pol)
		return 0  # not fixed per polarisation (universal LNB depends on the band)

	def polarisationFreqLimits(self, pol):
		"""Frequencies in MHz this LNB can deliver on this polarisation."""
		cb = self.cBandLnb()
		if cb:
			lo = self.loForFrequency(pol) // 1000
			return (lo - self.tunerIfLimits["high"], lo - self.tunerIfLimits["low"])
		return self.freq_limits

	def updateFreqLimits(self):
		self.Ku_band_freq_limits = {"low": 10700, "high": 12750}
		self.universal_lo_freq = {"low": 9750, "high": 10600}
		self.tunerIfLimits = {"low": 950, "high": 2150}
		self.circular_lnb_lo_freq = 10750
		self.SatBandCheck()
		self.freq_limits = (10700, 12750)
		default = None
		cb = self.cBandLnb()
		if cb:
			los = (cb["lo_v"], cb["lo_h"])
			self.freq_limits = (min(los) - self.tunerIfLimits["high"], max(los) - self.tunerIfLimits["low"])
			default = cb["default"]
		elif self.is_Ku_band_scan:
			self.freq_limits = (self.Ku_band_freq_limits["low"], self.Ku_band_freq_limits["high"])
		elif self.user_defined_lnb_scan:
			self.freq_limits = (self.user_defined_lnb_lo_freq + self.tunerIfLimits["low"], self.user_defined_lnb_lo_freq + self.tunerIfLimits["high"])
		if default is None:
			default = self.freq_limits

		# keep what the user typed when the limits allow it (e.g. rebuilding the
		# list for another setting on the same satellite)
		old = (getattr(self.dmmBlindscan, "freq_start", None), getattr(self.dmmBlindscan, "freq_stop", None))
		start_val, stop_val = default
		if old[0] is not None and old[1] is not None and getattr(self, "_freq_limits_used", None) == self.freq_limits:
			start_val, stop_val = old[0].value, old[1].value
		self._freq_limits_used = self.freq_limits
		self.dmmBlindscan.freq_start = ConfigInteger(default=start_val, limits=(self.freq_limits[0], self.freq_limits[1]))
		self.dmmBlindscan.freq_stop = ConfigInteger(default=stop_val, limits=(self.freq_limits[0], self.freq_limits[1]))

	def keyLeft(self):
		ConfigListScreen.keyLeft(self)
		self.newConfig()

	def keyRight(self):
		ConfigListScreen.keyRight(self)
		self.newConfig()

	def keyGo(self):
		self.feid = int(self.scan_nims.value)

		self.checkStartStopValues(self.dmmBlindscan.freq_start, self.dmmBlindscan.freq_stop)
		self.checkStartStopValues(self.dmmBlindscan.sr_start, self.dmmBlindscan.sr_stop)

		self.tlist = []
		sat = self.satList[self.feid][self.scan_satselection[self.feid].index]
		self.orb_pos = sat[0]
		self.sat_name = sat[1]
		self.known_transponders = self.getKnownTransponders(self.orb_pos) # put this here so it runs just once per search
		self.startSatelliteTransponderSearch()

	def checkStartStopValues(self, start, stop):
		# swap start and stop values if entered the wrong way round
		if start.value > stop.value:
			start.value, stop.value = (stop.value, start.value)

	def TransponderSearchFinished(self, user_aborted_scan=False):
		if self.tlist is None:
			self.tlist = []
		if self.tlist:
			self.tlist = sorted(self.tlist, key=lambda tp: (tp.frequency, tp.polarisation))
			xml_location = self.createSatellitesXMLfile()
			if self.search_type.value == "services":
				self.startScan()
			else:
				msg = _("Search completed. %d transponders found.\n\nDetails saved in:\n%s") % (len(self.tlist), xml_location)
				self.session.openWithCallback(self.callbackNone, MessageBox, msg, MessageBox.TYPE_INFO, timeout=300)
		else:
			if user_aborted_scan:
				msg = _("The blindscan run was cancelled by the user.")
			else:
				msg = _("No transponders were found for those search parameters!")
			self.session.openWithCallback(self.callbackNone, MessageBox, msg, MessageBox.TYPE_INFO, timeout=60)

	def callbackNone(self, *retval):
		None

	def runFilters(self, tplist, orig_tplist=None):
		# tplist should only contain one tp

		# Sync with or remove transponders that exist in satellites.xml
		if self.dmmBlindscan.dont_scan_known_tps.value:
			tplist = self.removeKnownTransponders(tplist, self.known_transponders)
		elif not self.dmmBlindscan.disable_sync_with_known_tps.value:
			tplist = self.syncWithKnownTransponders(tplist, self.known_transponders)

		# Remove any duplicate transponders. This checks tps in tplist do not exist in self.__tlist. If they exist they will be removed from tplist.
		if orig_tplist and not self.dmmBlindscan.disable_remove_duplicate_tps.value:
			for i in reversed(range(len(tplist))): # i is the current index in tplist and iterated in reverse to allow deleting from the end of tplist without losing index corelation
				if len(orig_tplist) == len(self.removeDuplicateTransponders(orig_tplist + [tplist[i]])):
					del tplist[i]

		# Filter off transponders on neighbouring satellites
		if int(self.dmmBlindscan.filter_off_adjacent_satellites.value):
			tplist = self.filterOffAdjacentSatellites(tplist, self.orb_pos, int(self.dmmBlindscan.filter_off_adjacent_satellites.value))

		tplist = self.checkFrequencyAndSymbol(tplist)

		return tplist

	def checkFrequencyAndSymbol(self, tplist):
		# this checks frequency and symbol rate are within the limits set b the user
		new_tplist = []
		lower_freq = self.dmmBlindscan.freq_start.value * 1000
		upper_freq = self.dmmBlindscan.freq_stop.value * 1000
		lower_symbol = self.dmmBlindscan.sr_start.value * 1000000
		upper_symbol = self.dmmBlindscan.sr_stop.value * 1000000
		for tp in tplist:
			if lower_freq <= tp.frequency <= upper_freq and lower_symbol <= tp.symbol_rate <= upper_symbol:
				new_tplist.append(tp)
		return new_tplist

	def startScan(self):
		networkid = 0
		flags = 0
		tmp = self.dmmBlindscan.scan_clearallservices.value
		if tmp == "no":
			flags |= eComponentScan.scanDontRemoveUnscanned
		elif tmp == "yes":
			flags |= eComponentScan.scanRemoveServices
		elif tmp == "yes_hold_feeds":
			flags |= eComponentScan.scanRemoveServices
			flags |= eComponentScan.scanDontRemoveFeeds
		if self.dmmBlindscan.scan_onlyfree.value:
			flags |= eComponentScan.scanOnlyFree

		self.session.openWithCallback(self.startScanCallback, ServiceScan, [{"transponders": self.tlist, "feid": self.feid, "flags": flags, "networkid": networkid}])

	def keyCancel(self):
		self.releaseFrontend()
		self.session.nav.playService(self.session.postScanService)
		for x in self["config"].list:
			x[1].cancel()
		self.close(False)

	def SatBandCheck(self):
		# search for LNB type in Universal, C band, or user defined.
		try:
			cur_orb_pos = int(self.scan_satselection[int(self.scan_nims.value)].value)
		except:
			cur_orb_pos = -9999
		print("[dmmBlindscan] cur_orb_pos : ", cur_orb_pos)
		self.is_c_band_scan = False
		self.c_band_lnb_type = None  # "c_band", "c_band_5750" or "c_band_bandstack", see C_BAND_LNBS
		self.is_Ku_band_scan = False
		self.user_defined_lnb_scan = False
		self.user_defined_lnb_lo_freq = 0
		if cur_orb_pos == -9999:
			return False
		nim = nimmanager.nim_slots[int(self.scan_nims.value)]
		nimconfig = nim.config
		if nimconfig.configMode.getValue() == "equal":
			slotid = int(nimconfig.connectedTo.value)
			nim = nimmanager.nim_slots[slotid]
			nimconfig = nim.config
		if nimconfig.configMode.getValue() == "advanced":
			if nimconfig.advanced.sats.value in ("3605", "3606"):
				currSat = nimconfig.advanced.sat[int(nimconfig.advanced.sats.value)]
				import ast
				userSatellitesList = ast.literal_eval(currSat.userSatellitesList.getValue())
				if not cur_orb_pos in userSatellitesList:
					currSat = nimconfig.advanced.sat[cur_orb_pos]
			else:
				currSat = nimconfig.advanced.sat[cur_orb_pos]
			lnbnum = int(currSat.lnb.getValue())
			if lnbnum == 0 and nimconfig.advanced.sats.value in ("3601", "3602", "3603", "3604"):
				lnbnum = 65 + int(nimconfig.advanced.sats.value) - 3601
			currLnb = nimconfig.advanced.lnb[lnbnum]
			if isinstance(currLnb, ConfigNothing):
				return False
			lof = currLnb.lof.getValue()
			print("[dmmBlindscan][isLNB] LNB type: ", lof)
			if lof == "universal_lnb":
				self.is_Ku_band_scan = True
				return True
			elif lof in self.C_BAND_LNBS:  # c_band (5150), c_band_5750, c_band_bandstack (5150/5750)
				self.is_c_band_scan = True
				self.c_band_lnb_type = lof
				return True
			elif lof == "user_defined" and currLnb.lofl.value == currLnb.lofh.value and currLnb.lofl.value in (5150, 5750):
				# a C-band LNB entered as "user defined": it is inverted, so treat it as one
				self.is_c_band_scan = True
				self.c_band_lnb_type = "c_band" if currLnb.lofl.value == 5150 else "c_band_5750"
				print("[dmmBlindscan][SatBandCheck] user defined LNB %d MHz handled as %s" % (currLnb.lofl.value, self.c_band_lnb_type))
				return True
			elif lof == "user_defined" and currLnb.lofl.value == currLnb.lofh.value and currLnb.lofl.value > 5000 and currLnb.lofl.value < 30000:
				if currLnb.lofl.value == self.circular_lnb_lo_freq and currLnb.lofh.value == self.circular_lnb_lo_freq and cur_orb_pos in (360, 560): # "circular_lnb" legacy support hack. For people using a "circular" LNB but that have their tuner set up as "user defined".
					self.user_defined_lnb_lo_freq = self.circular_lnb_lo_freq
				else: # normal "user_defined"
					self.user_defined_lnb_lo_freq = currLnb.lofl.value
				self.user_defined_lnb_scan = True
				print("[dmmBlindscan][SatBandCheck] user defined local oscillator frequency: %d" % self.user_defined_lnb_lo_freq)
				return True
			elif lof == "circular_lnb": # lnb for use at positions 360 and 560
				self.user_defined_lnb_lo_freq = self.circular_lnb_lo_freq
				self.user_defined_lnb_scan = True
				return True
			return False # LNB type not supported by this plugin
		elif nimconfig.configMode.getValue() == "simple" and nimconfig.diseqcMode.value == "single" and cur_orb_pos in (360, 560) and nimconfig.simpleDiSEqCSetCircularLNB.value:
			self.user_defined_lnb_lo_freq = self.circular_lnb_lo_freq
			self.user_defined_lnb_scan = True
			return True
		elif nimconfig.configMode.getValue() == "simple":
			self.is_Ku_band_scan = True
			return True
		return False # LNB type not supported by this plugin

	def startScanCallback(self, answer=True):
		if answer:
			self.releaseFrontend()
			self.session.nav.playService(self.session.postScanService)
			self.close(True)

	def createSatellitesXMLfile(self):
		pos = self.orb_pos
		if pos > 1800:
			pos -= 3600
		if pos < 0:
			pos_name = '%dW' % (abs(int(pos)) // 10)
		else:
			pos_name = '%dE' % (abs(int(pos)) // 10)
		location = '%s/dmm_blindscan_%s_%s.xml' % (XML_BLINDSCAN_DIR, pos_name, strftime("%d-%m-%Y_%H-%M-%S"))
		tuner = nimmanager.nim_slots[self.feid].friendly_full_description
		xml = ['<?xml version="1.0" encoding="iso-8859-1"?>\n\n']
		xml.append('<!--\n')
		xml.append('	File created on %s\n' % (strftime("%A, %d of %B %Y, %H:%M:%S")))
		try:
			xml.append('	using %s receiver running Enigma2 image, version %s,\n' % (getBoxType(), about.getEnigmaVersionString()))
			xml.append('	image %s, with the Blind scan plugin\n\n' % (about.getImageTypeString()))
		except:
			xml.append('	using %s receiver running Enigma2 image (%s), with the blind scan plugin\n\n' % (getBoxType(), tuner))
		xml.append('-->\n\n')
		xml.append('<satellites>\n')
		xml.append('	<sat name="%s" flags="0" position="%s">\n' % (self.sat_name.replace('&', '&amp;'), self.orb_pos))
		for tp in self.tlist:
			xml.append('		<transponder frequency="%d" symbol_rate="%d" polarization="%d" fec_inner="%d" system="%d" modulation="%d"/>\n' % (tp.frequency, tp.symbol_rate, tp.polarisation, tp.fec, tp.system, tp.modulation))
		xml.append('	</sat>\n')
		xml.append('</satellites>')
		f = open(location, "w")
		f.writelines(xml)
		f.close()
		return location


# ---------------------------------------------------------------------------
# Main-screen hand-off (AB-COM Pulse 4K). The main Blindscan menu collects the
# settings; when Scan is pressed it hands off to this engine and its live
# screen (found transponders and constellation as they lock), and gets the
# found list back for its normal results / XML / service-scan flow.
# ---------------------------------------------------------------------------

class _Value(object):
	def __init__(self, value):
		self.value = value


class DriverScanState(DmmBlindscanState):
	"""The live search screen, closing by itself when the search is done so the
	main screen's results list takes over. Red/Exit still cancels."""

	def __init__(self, session, fe_num, text):
		DmmBlindscanState.__init__(self, session, fe_num, text)
		self.skinName = ["DmmBlindscanState", "SatBlindscanState2"]
		self.post_action = 0	# close automatically when finished
		self["key_green"].setText("")
		self["post_action"].setText(_("The results list opens when the search is finished."))

	def keyGreen(self):
		pass


class DriverScanController(SatelliteTransponderSearchSupport, TransponderFiltering):
	stateScreen = DriverScanState

	def __init__(self, session, feid, orb_pos, rf_start_mhz, rf_stop_mhz, downward, polarisations,
			sr_min_msps, sr_max_msps, ku_band, on_finished):
		self.session = session
		self.feid = feid
		self.orb_pos = orb_pos
		self.is_c_band_scan = downward		# seek runs downwards in RF (inverting LNB)
		self.is_Ku_band_scan = bool(ku_band)
		self.rf_start = int(min(rf_start_mhz, rf_stop_mhz))
		self.rf_stop = int(max(rf_start_mhz, rf_stop_mhz))
		# The engine widens a driver range by 50 MHz inside these limits.
		self.freq_limits = (10700, 12750) if ku_band else (self.rf_start, self.rf_stop)
		self.sr_min = int(sr_min_msps or 0) * 1000000
		self.sr_max = int(sr_max_msps or 0) * 1000000
		self.on_finished = on_finished
		self.known_transponders = []
		self.dmmBlindscan = type("DriverScanConfig", (object,), {})()
		self.dmmBlindscan.freq_start = _Value(self.rf_start)
		self.dmmBlindscan.freq_stop = _Value(self.rf_stop)
		self.dmmBlindscan.polarization = _Value(" and ".join(polarisations))	# engine matches "horizontal"/"vertical"
		self.dmmBlindscan.system = _Value(eDVBFrontendParametersSatellite.System_DVB_S2)	# S2 requests lock DVB-S carriers too
		self.dmmBlindscan.accuracy = _Value(2)

	# The driver reports real RF, so no LO conversion applies: a LO of 0 keeps
	# every range "normal" (see realFrequency/isInvertedRange). The scan
	# direction for an inverting LNB is carried by is_c_band_scan (SeekPlanner).
	def loForFrequency(self, pol, freq_khz=None):
		return 0

	def loForPolarisation(self, pol):
		return 0

	def polarisationFreqLimits(self, pol):
		return self.freq_limits

	def start(self):
		print("[dmmBlindscan][DriverScanController] orb %d, %d-%d MHz, pol '%s', SR %d-%d, downward %s" % (
			self.orb_pos, self.rf_start, self.rf_stop, self.dmmBlindscan.polarization.value, self.sr_min, self.sr_max, self.is_c_band_scan))
		self.startSatelliteTransponderSearch()

	def runFilters(self, tplist, orig_tplist=None):
		# Only the user's frequency and symbol rate window here; the main screen
		# applies its own known-TP, duplicate, adjacent-satellite and MIS filters
		# to the final list, exactly as for a binary scan.
		out = []
		for tp in tplist:
			if not (self.rf_start * 1000 <= tp.frequency <= self.rf_stop * 1000):
				continue
			if (self.sr_min and tp.symbol_rate < self.sr_min) or (self.sr_max and tp.symbol_rate > self.sr_max):
				continue
			out.append(tp)
		return out

	def TransponderSearchFinished(self, user_aborted_scan=False):
		tlist = list(self.tlist or [])
		self.tlist = None
		self.on_finished(tlist, user_aborted_scan)

