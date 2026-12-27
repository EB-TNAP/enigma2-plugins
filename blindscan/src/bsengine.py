from __future__ import print_function
from . import _
from enigma import eConsoleAppContainer, eDVBFrontendParametersSatellite, eDVBResourceManager, eDVBSatelliteEquipmentControl, eTimer
from Components.config import config
from Components.NimManager import nimmanager
from Components.TuneTest import Tuner
from Screens.MessageBox import MessageBox
from time import time, strftime
import os
from . import bsconfig
from .bsconfig import GBBS_BIN
from .bsdriver import supportsLowSymbolRate, applyLowSymbolRateSettings, octagonLowSrCapable, lowSrFloorConfigurable
from . import avl_spectrum, bssilabs
from .bschips import tunerChipsLine
from .bsconfig import (BOX_MODEL, BOX_NAME, OCTAGON_DRIVER, BLINDSCAN_STEP_SETTLE_MS, XML_BLINDSCAN_DIR,
                       _supportNimType, _blindscans2Nims, getMisPlsValue, root2gold, isGbbsNim)
from .bscommands import build_scan_command, _HardwareNotSupported, _ToolNotFound
from .bsscreens import BlindscanState
from .bsverify import verifyDebugException
from .bsseek import useDriverSeek
from .spectrumview import HORIZONTAL, VERTICAL, worker_command
from .bssignalmonitor import set_scan_status, clear_scan_status
from . import bsdropped

# Blindscan tool whose driver logs carriers it drops at the confirm stage
# ("bs_drop:" lines from the patched SF8008 hi-dvb.ko). Only passes run with
# this tool get a /tmp/blindscan_dropped_<satellite>.txt report.
DROPPED_REPORT_TOOL = "octagon-blindscan"

# Kernel log line printed by hi-dvb.ko (AVL62X1) at the end of each blindscan
# segment; shown live on the scan panel as the current scan step.
import re as _re
_STEP_RE = _re.compile(r"Scanning (\d+) MHz to (\d+) MHz\.\s+Found (\d+) carriers")

# SF4008: the firmware seek runs on the same Si2166 that enigma2 drives. The
# activation tune queues voltage / 22 kHz / DiSEqC commands and a lock attempt
# (up to 5 s with the patched linuxtv.ko) that enigma2 executes AFTER
# prepareScanData() returns. Any demod command that lands on the chip after
# SCAN_CTRL START stops the firmware scan cold (seek never leaves the start
# frequency, Seek_Next times out after 120 s, nothing found - seen 2026-10-16).
# So the tool starts only once enigma2 is done with the tuner.
#
# "Done" is observable: eDVBFrontend keeps tuner_state at TUNING through the
# whole SEC sequence and lock attempt, and only leaves it on lock, on its own
# tune timeout (startTuneTimeout 6000 in the log) or on FE_TIMEDOUT from the
# driver. The synthetic activation carrier never locks, so in practice that is
# the 6 s timeout - which is why a fixed 6 s worked. Polling the state launches
# as soon as enigma2 lets go, never before, and copes with a slower SEC
# sequence (DiSEqC repeats, rotor) that a fixed delay would cut short.
OCTAGON_POLL_MS = 200            # tuner_state poll interval
OCTAGON_POST_TUNE_GUARD_MS = 300 # after TUNING ends: let the last ioctl return
OCTAGON_LAUNCH_MAX_MS = 9000     # ceiling: launch anyway (old fixed delay was 6000)


class BlindscanEngineMixin(object):

	def ScanNimsocket(self, filepath='/proc/bus/nim_sockets'):
		_nimSocket = {}
		try:
			fp = open(filepath)
		except:
			return _nimSocket
		sNo, sName, sI2C = -1, "", -1
		for line in fp:
			line = line.strip()
			if line.startswith('NIM Socket'):
				sNo, sName, sI2C = -1, '', -1
				try:
					sNo = line.split()[2][:-1]
				except:
					sNo = -1
			elif line.startswith('I2C_Device:'):
				try:
					sI2C = line.split()[1]
				except:
					sI2C = -1
			elif line.startswith('Name:'):
				splitLines = line.split()
				try:
					if splitLines[1].startswith('BCM'):
						sName = splitLines[1]
					else:
						sName = splitLines[3][4:-1]
				except:
					sName = ""
			if sNo != -1 and sName != "":
				if sName.startswith('BCM'):
					sI2C = sNo
				if sI2C != -1:
					_nimSocket[sNo] = [sName, sI2C]
				else:
					_nimSocket[sNo] = [sName]
		fp.close()
		print("[Blindscan][ScanNimsocket] parsed nimsocket:", _nimSocket)
		return _nimSocket

	def readNimI2cTable(self, filepath='/proc/bus/nim_sockets'):
		"""{socket number: I2C_Device} for the DVB-S sockets in nim_sockets,
		read without looking at the Name: line.

		ScanNimsocket() only understands Vu+ style names ("Vu+ DVB-S2
		NIM(SI2166)", "BCM4506 (internal)"). The SF4008 reports a bare
		"Name: Si21662", splitLines[3] raises, the name comes out empty and the
		socket is dropped, so makeNimSocket() fell back to its Vu+ default
		{0: 2, 1: 3}. octagon-blindscan then got tuner 2 or 3 on a two-tuner
		box and linuxtv.ko oopsed on its first ioctl (NULL tuner context in
		dvb_si21662_blindscan_fops_kernel_ioctl), leaving the tool stuck in D
		state and enigma2 frozen in waitpid() - seen 2026-10-20."""
		table = {}
		try:
			with open(filepath) as fp:
				sock, stype = None, ""
				for line in fp:
					line = line.strip()
					if line.startswith('NIM Socket'):
						try:
							sock = int(line.split()[2].rstrip(':'))
						except (IndexError, ValueError):
							sock = None
						stype = ""
					elif line.startswith('Type:'):
						stype = line.split(':', 1)[1].strip()
					elif line.startswith('I2C_Device:') and sock is not None and stype.startswith('DVB-S'):
						try:
							table[sock] = int(line.split()[1])
						except (IndexError, ValueError):
							pass
		except (IOError, OSError) as e:
			print("[Blindscan][readNimI2cTable] cannot read %s: %s" % (filepath, e))
		return table

	def makeNimSocket(self, nimname=""):
		is_exist_i2c = False
		if BOX_NAME == "sf4008":
			# Never fall back to the Vu+ default table here: a tuner index the
			# driver does not have is a kernel oops and a reboot, not an error
			# code. An empty table makes getNimSocket() return -1 and
			# prepareScanData() refuses to start the tool.
			self.i2c_mapping_table = self.readNimI2cTable()
			print("[Blindscan][makeNimSocket] sf4008 i2c_mapping_table from nim_sockets:", self.i2c_mapping_table)
			return
		self.i2c_mapping_table = {0: 2, 1: 3, 2: 1, 3: 0}
		if self.nimSockets is not None:
			for XX in self.nimSockets.keys():
				nimsocket = self.nimSockets[XX]
				if len(nimsocket) > 1:
					try:
						self.i2c_mapping_table[int(XX)] = int(nimsocket[1])
					except:
						continue
					is_exist_i2c = True
		print("[Blindscan][makeNimSocket] i2c_mapping_table:", self.i2c_mapping_table, ", is_exist_i2c:", is_exist_i2c)
		if is_exist_i2c:
			return

		if nimname == "AVL6222":
			if BOX_NAME == "uno":
				self.i2c_mapping_table = {0: 3, 1: 3, 2: 1, 3: 0}
			elif BOX_NAME == "duo2":
				nimdata = self.nimSockets['0']
				try:
					if nimdata[0] == "AVL6222":
						self.i2c_mapping_table = {0: 2, 1: 2, 2: 4, 3: 4}
					else:
						self.i2c_mapping_table = {0: 2, 1: 4, 2: 4, 3: 0}
				except:
					self.i2c_mapping_table = {0: 2, 1: 4, 2: 4, 3: 0}
			else:
				self.i2c_mapping_table = {0: 2, 1: 4, 2: 0, 3: 0}
		else:
			self.i2c_mapping_table = {0: 2, 1: 3, 2: 1, 3: 0}

	def getNimSocket(self, slot_number):
		return self.i2c_mapping_table.get(slot_number, -1)

	def callbackNone(self, *retval):
		None

	def openFrontend(self):
		res_mgr = eDVBResourceManager.getInstance()
		if res_mgr:
			self.raw_channel = res_mgr.allocateRawChannel(self.feid)
			if self.raw_channel:
				self.frontend = self.raw_channel.getFrontend()
				if self.frontend:
					print("[Blindscan][openFrontend] allocated raw channel on feid %d, frontend=%r" % (self.feid, self.frontend))
					return True
				else:
					print("[Blindscan][openFrontend] getFrontend failed")
			else:
				print("[Blindscan][openFrontend] getRawChannel failed")
		else:
			print("[Blindscan][openFrontend] getResourceManager instance failed")
		return False

	def prepareFrontend(self):
		self.releaseFrontend()
		if not self.openFrontend():
			oldref = self.session.nav.getCurrentlyPlayingServiceReference()
			stop_current_service = True
			if oldref and self.getCurrentTuner is not None:
				if self.feid != self.getCurrentTuner:
					stop_current_service = False
			if stop_current_service:
				self.session.nav.stopService()
				self.getCurrentTuner = None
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
		print('[Blindscan] self.frontend:', self.frontend)
		if self.frontend is None:
			text = _("Sorry, this tuner is in use.")
			if self.session.nav.getRecordings():
				text += "\n"
				text += _("Maybe the reason that recording is currently running.")
			# FIXED: Use openWithCallback instead of open to prevent modal dialog crash
			# when called from non-modal context (e.g., during initialization)
			self.session.openWithCallback(self.prepareFrontendErrorCallback, MessageBox, text, MessageBox.TYPE_ERROR, timeout=5)
			return False
		self.tuner = Tuner(self.frontend)
		return True

	def prepareFrontendErrorCallback(self, answer=None):
		"""Callback for prepareFrontend error message - does nothing, just prevents crash"""
		# This callback is needed because openWithCallback requires a callback function
		# We don't need to do anything here as prepareFrontend already returns False
		pass

	def doRun(self, tmp_list, tmp_pol, tmp_band):
		cur_orb_pos = self.getOrbPos()
		if cur_orb_pos == 2571:
			self.session.open(MessageBox, _("Blindscan is not supported for this satellite "))
			print('----781 blindscan orbit = 2571----Scan Aborted!')
			return
		print("[Blindscan][doRun] started")

		def GetCommand(nimIdx):
			_nimSocket = self.nimSockets
			try:
				sName = _nimSocket[str(nimIdx)][0]
				sType = _supportNimType[sName]
				return "vuplus_%(TYPE)sblindscan" % {'TYPE': sType}, sName
			except:
				pass
			return "vuplus_blindscan", ""
		if BOX_MODEL == "vuplus":
			self.binName, nimName = GetCommand(self.scan_nims.value)

			self.makeNimSocket(nimName)
			if self.binName is None:
				self.session.open(MessageBox, _("Blindscan is not supported in ") + nimName + _(" tuner."), MessageBox.TYPE_ERROR)
				print("[Blindscan][doRun] " + nimName + " does not support blindscan.")
				return

		if useDriverSeek():
			self.startDriverScan(tmp_list[0], tmp_pol)
			return

		self.full_data = ""
		self.resetGbbsState()
		self.resetDroppedState()
		self.stopStepMonitor()
		self.step_start_symbol = None
		self.dual_pass_of = {}	# id(parm) -> (parm, start symbol rate of its pass)
		self.total_list = []
		for x in tmp_list:
			for y in tmp_pol:
				for z in tmp_band:
					if self.useDualSrPass():
						# SF8008 AVL62X1 low symbol rate: the same window twice,
						# once at 1 MS/s and up, once in low symbol rate mode.
						# Duplicates are merged by removeDuplicateTransponders().
						self.total_list.append([x, y, z, 1])
						self.total_list.append([x, y, z, 0])
					else:
						self.total_list.append([x, y, z])
					print("[Blindscan][doRun] add scan item: ", x, ", ", y, ", ", z)

		self.max_count = len(self.total_list)
		self.running_count = 0
		self.scan_aborted = False
		self.start_time = time()

		tuner = nimmanager.nim_slots[int(self.scan_nims.value)].friendly_full_description
		chips = tunerChipsLine(self.scan_nims.value)
		init_progress = _("Preparing blind scan...")
		init_action = _("Looking for available transponders.\n \n" + tuner + "\n" + (chips or " ") + "\n")
		self.progress_base = init_progress
		# tuner_slot pins the panel's live signal monitor/graph to the tuner
		# actually being blindscanned (same source of truth as self.feid,
		# which prepareScanData() hasn't set yet at this point).
		self.resetSpectrum()
		self.panel = self.session.openWithCallback(self.panelClosed, BlindscanState, init_progress, init_action, [], tuner_slot=int(self.scan_nims.value),
			spectrum=[] if self.spectrum_capable else None)
		self.blindscan_session = self.panel
		# The scan panel fully covers this config screen for the whole multi-step scan.
		# Hide it so the compositor stops blending a screen nobody can see. panelClosed()
		# shows it again when control returns. Purely a resource optimization - no visible
		# change, since the panel's opaque background already covers this screen's area.
		self.hide()
		# Live elapsed-time stopwatch on the progress line, updated once per second.
		self.elapsedTimer.start(1000)

		# Hold off the first step until the dish should have arrived. Later
		# steps are all on the same satellite, so only step 1 can race the
		# rotor. Without this the binary starts sweeping mid-swing and returns
		# carriers from whatever the dish passed over.
		settle_ms = self.getRotorSettleMs(cur_orb_pos)
		if settle_ms > 0:
			self.progress_base = _("Waiting for dish to reach position...")
			self.stepTimer.start(settle_ms, True)
		else:
			self.runStep()

	def getActivationFrequency(self, high_band=False):
		"""Synthetic frequency guaranteed to fall inside the tuner IF window
		for whichever LNB type is configured for the selected satellite.

		SatBandCheck() has already resolved the LNB type from the *tuner
		configuration* (currLnb.lof), so this never depends on satellites.xml
		containing a transponder for the target position, and never risks
		handing canTune() a frequency the configured LNB cannot reach.

		This matters because eDVBSatelliteEquipmentControl::canTune()
		(lib/dvb/sec.cpp) computes |frequency - LOF| and zeroes the LNB score
		when the result falls outside fe_info.frequency_min/max. A zero score
		makes prepare() return -1, eDVBFrontend::tune() aborts, and NO DiSEqC
		bytes are ever emitted - so the rotor does not move at all. Handing it
		a Ku frequency under a C-band LNB (or vice versa) is exactly that case.
		"""
		random_ku_band_low_tunable_freq = 11015  # used to activate the tuner
		random_c_band_tunable_freq = 3400        # used to activate the tuner
		random_c_band_5750_tunable_freq = 3600

		if self.is_c_band_scan:
			return random_c_band_tunable_freq
		if self.is_c_band_5750_scan or self.is_c_band_bandstack_scan:
			return random_c_band_5750_tunable_freq
		if self.user_defined_lnb_scan:
			return random_ku_band_low_tunable_freq + (self.user_defined_lnb_lo_freq - self.universal_lo_freq["low"])
		if high_band:
			return random_ku_band_low_tunable_freq + (self.universal_lo_freq["high"] - self.universal_lo_freq["low"])  # used to be 12515
		return random_ku_band_low_tunable_freq

	def getActivationPolarisation(self):
		"""Polarisation for a dish-move-only tune.

		Only the band-stacked C-band LNB cares: sec.cpp picks lof_lo (5150) on
		V and lof_hi (5750) on H, so V keeps the synthetic 3600 MHz carrier at
		a comfortable 1550 MHz IF instead of sitting exactly on the 2150 MHz
		ceiling. Everywhere else polarisation only selects 13/18V, which is
		irrelevant to a rotor goto.
		"""
		if self.is_c_band_bandstack_scan:
			return eDVBFrontendParametersSatellite.Polarisation_Vertical
		return eDVBFrontendParametersSatellite.Polarisation_Horizontal

	def buildActivationTransponder(self, orb_pos, pol=None, high_band=False):
		"""Tuner.tune() tuple that will move a rotor to orb_pos regardless of
		what (if anything) satellites.xml lists for that position."""
		if pol is None:
			pol = self.getActivationPolarisation()
		return (
			self.getActivationFrequency(high_band=high_band),
			0,  # symbolrate
			pol,
			eDVBFrontendParametersSatellite.FEC_Auto,
			eDVBFrontendParametersSatellite.Inversion_Off,
			orb_pos,
			eDVBFrontendParametersSatellite.System_DVB_S,
			eDVBFrontendParametersSatellite.Modulation_Auto,
			eDVBFrontendParametersSatellite.RollOff_alpha_0_35,
			eDVBFrontendParametersSatellite.Pilot_Off,
			eDVBFrontendParametersSatellite.No_Stream_Id_Filter,
			eDVBFrontendParametersSatellite.PLS_Gold,
			eDVBFrontendParametersSatellite.PLS_Default_Gold_Code,
			eDVBFrontendParametersSatellite.No_T2MI_PLP_Id,
			eDVBFrontendParametersSatellite.T2MI_Default_Pid)

	# --- AB-COM Pulse 4K: driver seek instead of a vendor binary -------------
	# No blindscan binary exists for this receiver; the Si2166D driver does a
	# blind seek itself. The settings come from this screen as usual; the
	# search runs in dmmBlindScan's engine and live screen (found carriers and
	# constellation shown as they lock), and the found list comes back here for
	# the normal filters, results list, XML and service scan.

	def driverScanRange(self):
		"""Real RF range (MHz) of this scan and whether the seek runs downwards."""
		if self.user_defined_lnb_scan:
			if config.blindscan.user_defined_lnb_inversion.value:
				return (self.blindscan_user_defined_lnb_inverted_start_frequency.value,
					self.blindscan_user_defined_lnb_inverted_stop_frequency.value, True)
			return (self.blindscan_user_defined_lnb_start_frequency.value,
				self.blindscan_user_defined_lnb_stop_frequency.value, False)
		downward = bool(self.is_c_band_scan or self.is_c_band_5750_scan or self.is_c_band_bandstack_scan)
		return (self.blindscan_start_frequency, self.blindscan_stop_frequency, downward)

	def startDriverScan(self, orb, tmp_pol):
		from .dmmBlindScan import DriverScanController
		self.orb_position = orb[0]
		self.sat_name = orb[1]
		self.feid = int(self.scan_nims.value)
		self.adjust_freq = False	# the driver reports real RF, nothing to convert
		self.resetDroppedState()	# no dropped-carrier report on this path
		self.panel = None
		self.scan_aborted = False
		rf_start, rf_stop, downward = self.driverScanRange()
		self.start_freq = min(rf_start, rf_stop)	# Start/Stop freq. keys for ServiceScan
		self.end_freq = max(rf_start, rf_stop)
		self.releaseFrontend()	# the search engine allocates its own
		self.driverScan = DriverScanController(self.session, self.feid, orb[0], rf_start, rf_stop, downward, tmp_pol,
			config.blindscan.start_symbol.value, config.blindscan.stop_symbol.value, bool(self.is_Ku_band_scan),
			self.driverScanFinished)
		settle_ms = self.getRotorSettleMs(orb[0])
		if settle_ms > 0:
			# let the dish arrive before the first seek (same reason as doRun)
			self.session.openWithCallback(self.driverScanSettled, MessageBox, _("Waiting for dish to reach position..."),
				MessageBox.TYPE_INFO, timeout=max(1, (settle_ms + 999) // 1000))
		else:
			self.driverScan.start()

	def driverScanSettled(self, *args):
		if self.driverScan:
			self.driverScan.start()

	def driverScanFinished(self, tlist, user_aborted):
		self.driverScan = None
		if user_aborted:
			self.scan_aborted = True
			self.tmp_tplist = []
			self.session.openWithCallback(self.callbackNone, MessageBox, _("The blindscan run was cancelled by the user."), MessageBox.TYPE_INFO, timeout=10)
			return
		for tp in tlist:
			# A plain (non-MIS) carrier can read back stream id 0 with no PLS. Treat
			# that as "no stream filter", the same rule the binary parser applies to
			# 0,0,0, so the MIS filter and the service scan see an ordinary carrier.
			if getattr(tp, "is_id", -1) == 0 and getattr(tp, "pls_code", 0) == 0:
				tp.is_id = eDVBFrontendParametersSatellite.No_Stream_Id_Filter
				tp.pls_mode = eDVBFrontendParametersSatellite.PLS_Gold
		self.tmp_tplist = tlist
		self.finishScan()

	def prepareScanData(self, orb, pol, band, is_scan):
		print("[Blindscan][prepareScanData] started")
		self.silabs_step = (orb, pol, band, is_scan)
		self.is_runable = False
		self.adjust_freq = True
		self.orb_position = orb[0]
		self.sat_name = orb[1]
		self.feid = int(self.scan_nims.value)
		tab_hilow = {"high": 1, "low": 0}
		tab_pol = {
			"horizontal": eDVBFrontendParametersSatellite.Polarisation_Horizontal,
			"vertical": eDVBFrontendParametersSatellite.Polarisation_Vertical,
			"circular left": eDVBFrontendParametersSatellite.Polarisation_CircularLeft,
			"circular right": eDVBFrontendParametersSatellite.Polarisation_CircularRight
		}
		uni_lnb_cutoff = self.uni_lnb_cutoff

		if not self.prepareFrontend():
			print("[Blindscan][prepareScanData] self.prepareFrontend() failed (in prepareScanData)")
			return False

		tuning_frequency = self.getActivationFrequency(high_band=bool(tab_hilow[band]))

		print("[Blindscan][prepareScanData] activation tune: freq=%d pol=%s orb=%s frontend=%r rotor_moving=%s" % (tuning_frequency, tab_pol[pol], str(orb[0]), self.frontend, eDVBSatelliteEquipmentControl.getInstance().isRotorMoving()))
		# SF4008: a symbol rate 0 tune leaves the Si2166 with a zero DVB-S symbol
		# rate property, and the firmware seek started afterwards never runs
		# (stuck at the start frequency until its 120 s timeout; command-line
		# scans after a normal channel tune work). Give it a valid rate.
		activation_sr = 27500 if BOX_NAME == "sf4008" else 0
		self.tuner.tune(
			(tuning_frequency,
			activation_sr, # symbolrate
			tab_pol[pol],
			eDVBFrontendParametersSatellite.FEC_Auto,
			eDVBFrontendParametersSatellite.Inversion_Off,
			orb[0],
			eDVBFrontendParametersSatellite.System_DVB_S,
			eDVBFrontendParametersSatellite.Modulation_Auto,
			eDVBFrontendParametersSatellite.RollOff_alpha_0_35,
			eDVBFrontendParametersSatellite.Pilot_Off,
			eDVBFrontendParametersSatellite.No_Stream_Id_Filter,
			eDVBFrontendParametersSatellite.PLS_Gold,
			eDVBFrontendParametersSatellite.PLS_Default_Gold_Code,
			eDVBFrontendParametersSatellite.No_T2MI_PLP_Id,
			eDVBFrontendParametersSatellite.T2MI_Default_Pid)
		)

		nim = nimmanager.nim_slots[self.feid]
		tunername = nim.description
		# gbbs needs no i2c bus number, and ScanNimsocket() cannot parse
		# "GIGA DVB-S2X NIM (TS3L10)" anyway (it yields an empty name, so the
		# socket never gets an i2c entry and the scan would stop right here).
		self.gbbs_scan = isGbbsNim(tunername)
		self.gbbs_partial = ""
		# SF4008: octagon-blindscan v2 streams each carrier and PROGRESS lines
		# while the firmware seek runs (patched linuxtv.ko), so parse output live
		# like gbbs instead of only when the tool exits.
		self.octagon_live = BOX_NAME == "sf4008"
		if tunername not in _blindscans2Nims and not self.gbbs_scan and self.getNimSocket(self.feid) < 0:
			print("[Blindscan][prepareScanData] can't find i2c number!!")
			# Used to return silently here, leaving the scan panel stuck on
			# "Preparing" with the tuner allocated.
			self.abortScanWithError(_("Blindscan cannot start: no I2C bus number is known for tuner %s.\nCheck /proc/bus/nim_sockets.") % chr(65 + self.feid))
			return

		if self.is_c_band_scan:
			temp_start_int_freq = self.c_band_lo_freq - self.blindscan_stop_frequency
			temp_end_int_freq = self.c_band_lo_freq - self.blindscan_start_frequency
			status_box_start_freq = self.c_band_lo_freq - temp_end_int_freq
			status_box_end_freq = self.c_band_lo_freq - temp_start_int_freq
		elif self.is_c_band_5750_scan:
			temp_start_int_freq = self.c_band_5750_lo_freq - self.blindscan_stop_frequency
			temp_end_int_freq = self.c_band_5750_lo_freq - self.blindscan_start_frequency
			status_box_start_freq = self.c_band_5750_lo_freq - temp_end_int_freq
			status_box_end_freq = self.c_band_5750_lo_freq - temp_start_int_freq
		elif self.is_c_band_bandstack_scan:
			# For C-band bandstacked LNB, polarization determines which LO to use
			if pol == "vertical":
				# Use c_band_lo_freq (5150 MHz) for vertical polarization
				temp_start_int_freq = self.c_band_lo_freq - self.blindscan_stop_frequency
				temp_end_int_freq = self.c_band_lo_freq - self.blindscan_start_frequency
				status_box_start_freq = self.c_band_lo_freq - temp_end_int_freq
				status_box_end_freq = self.c_band_lo_freq - temp_start_int_freq
			else:
				# Use c_band_5750_lo_freq (5750 MHz) for horizontal polarization
				temp_start_int_freq = self.c_band_5750_lo_freq - self.blindscan_stop_frequency
				temp_end_int_freq = self.c_band_5750_lo_freq - self.blindscan_start_frequency
				status_box_start_freq = self.c_band_5750_lo_freq - temp_end_int_freq
				status_box_end_freq = self.c_band_5750_lo_freq - temp_start_int_freq

##################

		elif self.user_defined_lnb_scan:
			temp_start_int_freq = self.blindscan_start_frequency - self.universal_lo_freq["low"]
			temp_end_int_freq = self.blindscan_stop_frequency - self.universal_lo_freq["low"]
			if config.blindscan.user_defined_lnb_inversion.value:
				status_box_start_freq = self.user_defined_lnb_lo_freq - temp_end_int_freq
				status_box_end_freq = self.user_defined_lnb_lo_freq - temp_start_int_freq
			else:
				status_box_start_freq = self.blindscan_start_frequency + (self.user_defined_lnb_lo_freq - self.universal_lo_freq["low"])
				status_box_end_freq = self.blindscan_stop_frequency + (self.user_defined_lnb_lo_freq - self.universal_lo_freq["low"])
		else:
			if tab_hilow[band]:
				if self.blindscan_start_frequency < uni_lnb_cutoff:
					temp_start_int_freq = uni_lnb_cutoff - self.universal_lo_freq[band]
				else:
					temp_start_int_freq = self.blindscan_start_frequency - self.universal_lo_freq[band]
				temp_end_int_freq = self.blindscan_stop_frequency - self.universal_lo_freq[band]
			else:
				if self.blindscan_stop_frequency > uni_lnb_cutoff:
					temp_end_int_freq = uni_lnb_cutoff - self.universal_lo_freq[band]
				else:
					temp_end_int_freq = self.blindscan_stop_frequency - self.universal_lo_freq[band]
				temp_start_int_freq = self.blindscan_start_frequency - self.universal_lo_freq[band]
			status_box_start_freq = temp_start_int_freq + self.universal_lo_freq[band]
			status_box_end_freq = temp_end_int_freq + self.universal_lo_freq[band]
		if self.user_defined_lnb_scan:
			self.start_freq = status_box_start_freq  # Start Freq. key for ServiceScan
			self.end_freq = status_box_end_freq  # End Freq. key for ServiceScan

		cmd = ""
		self.cmd = ""
		self.tmpstr = ""

		not_support_text = _("It seems manufacturer does not support blind scan for this tuner.")
		bin_name = getattr(self, 'binName', "")
		# TNAP: push the low symbol rate knobs into the driver right before the
		# scan runs. Applied per scan rather than at boot because these are the
		# two values a user experiments with while chasing a particular carrier,
		# and a setting that only takes effect after a reboot gets blamed for not
		# working. No-op on hardware without the parameters.
		# Only hardware with a real floor knob (AVL param / gbbs / octagon) is
		# written here; the Vu+ vendor binary has none (start-rate 0 passes a 0
		# floor on its command line and the Si2183 firmware picks the floor).
		if lowSrFloorConfigurable() and config.blindscan.start_symbol.value == 0:
			applied = applyLowSymbolRateSettings(config.blindscan.min_symrate_ksps.value, config.blindscan.low_sr_lock_seconds.value)
			print("[Blindscan][engine] low symbol rate mode: %s" % (", ".join(applied) if applied else "no driver parameters written"))

		# Si2166D with a measured driver: the plugin's own tuner worker runs
		# the step. It needs the frontend closed, so it is launched like the
		# SF4008 tool, once the activation tune and the dish have settled.
		self.silabs_cmd = self.silabsCommand(tunername, orb, pol, band, tab_pol, tab_hilow, temp_start_int_freq, temp_end_int_freq)
		if not self.silabs_cmd:
			# AVL62X1: the same way, the step's spectrum before the vendor tool.
			self.silabs_cmd = self.spectrumCommand(orb, pol, band, tab_pol, tab_hilow, temp_start_int_freq, temp_end_int_freq)
		try:
			cmd, async_cmd, adjust_freq_override = (" ".join(self.silabs_cmd), "", None) if self.silabs_cmd else build_scan_command(
				tunername=tunername,
				bin_name=bin_name,
				temp_start_int_freq=temp_start_int_freq,
				temp_end_int_freq=temp_end_int_freq,
				pol=pol, band=band, tab_pol=tab_pol, tab_hilow=tab_hilow,
				feid=self.feid, nim_socket=self.getNimSocket(self.feid),
				is_c_band_scan=self.is_c_band_scan,
				c_band_lo_freq=self.c_band_lo_freq,
				universal_lo_freq=self.universal_lo_freq,
				orb=orb[0],
				start_symbol=self.stepStartSymbol(),
				stop_symbol=config.blindscan.stop_symbol.value,
				step_mhz_tbs5925=config.blindscan.step_mhz_tbs5925.value,
				min_symrate_ksps=config.blindscan.min_symrate_ksps.value,
			)
		except _HardwareNotSupported:
			self.session.open(MessageBox, not_support_text, MessageBox.TYPE_WARNING)
			return
		except _ToolNotFound as e:
			self.session.open(MessageBox, _("Not found blind scan utility '%s'!") % e.tool, MessageBox.TYPE_ERROR)
			if e.abort:
				return
		else:
			if adjust_freq_override is not None:
				self.adjust_freq = adjust_freq_override
			if async_cmd:
				self.cmd = async_cmd
				self.bsTimer.stop()
				self.bsTimer.start(6000, True)
		print("[Blindscan][prepareScanData] prepared command: [%s]" % (cmd))

		self.thisRun = [] # used to check result corresponds with values used above
		self.thisRun.append(int(temp_start_int_freq))
		self.thisRun.append(int(temp_end_int_freq))
		self.thisRun.append(int(tab_hilow[band]))

		# Dropped-carrier report: remember how to turn this pass's IF readings
		# back into transponder frequencies. The kernel-log marker itself is
		# written at the moment the tool is launched (here, or asyncBlindScan).
		self.prepareDroppedPass(orb, pol, band, self.cmd or cmd)

		if not self.cmd and (self.octagon_live or self.silabs_cmd):
			self.octagon_cmd = cmd
			if getattr(self, "octagonTimer", None) is None:
				self.octagonTimer = eTimer()
				self.octagonTimer.callback.append(self.octagonWaitTick)
			self.octagon_wait_start = time()
			self.octagon_idle_since = None
			self.octagonTimer.start(OCTAGON_POLL_MS, True)
			set_scan_status(self.feid, _("waiting for the activation tune to finish"))
		elif not self.cmd:
			self.markDroppedPass()
			self.blindscan_container = eConsoleAppContainer()
			self.blindscan_container.appClosed.append(self.blindscanContainerClose)
			self.blindscan_container.dataAvail.append(self.blindscanContainerAvail)
			self.blindscan_container.execute(cmd)

		display_pol = pol # Display the correct polarisation in the MessageBox below
		if int(config.blindscan.polarization.value) == eDVBFrontendParametersSatellite.Polarisation_CircularRight:
			display_pol = _("circular right")
		elif int(config.blindscan.polarization.value) == eDVBFrontendParametersSatellite.Polarisation_CircularLeft:
			display_pol = _("circular left")
		elif int(config.blindscan.polarization.value) == eDVBFrontendParametersSatellite.Polarisation_CircularRight + 2:
			if pol == "horizontal":
				display_pol = _("circular left")
			else:
				display_pol = _("circular right")
		if display_pol == "horizontal":
			display_pol = _("horizontal")
		if display_pol == "vertical":
			display_pol = _("vertical")

		tmpmes = _("Tp count = (%d)   Scan Steps = %d of %d --%s\nSatellite: %s\nSearching: %d - %d MHz (%d - %d SR) ") %(len(self.tmp_tplist), self.running_count, self.max_count, display_pol, orb[1], status_box_start_freq, status_box_end_freq, self.stepStartSymbol(), config.blindscan.stop_symbol.value)
		if not self.user_defined_lnb_scan:
			self.start_freq = self.blindscan_start_frequency # Start Freq. key for ServiceScan
			self.end_freq = self.blindscan_stop_frequency # Stop freq. key for ServiceScan
		tuner = nimmanager.nim_slots[self.feid].friendly_full_description
		chips = tunerChipsLine(self.feid)
		tmpmes2 = _("Looking for available transponders.\n \n" + tuner + "\n" + (chips or " ") + "\n")
		self.progress_base = tmpmes
		if self.panel:
			self.panel["post_action"].setText(tmpmes2)
			self.updateElapsed()  # renders progress line + live stopwatch
		self.blindscan_session = self.panel

	def activationTuneState(self):
		"""eDVBFrontend tuner_state of the scan tuner ("TUNING", "LOCKED",
		"FAILED", "LOSTLOCK", "IDLE"), or None if it cannot be read."""
		fe = getattr(self, "frontend", None)
		if fe is None:
			return None
		try:
			status = {}
			fe.getFrontendStatus(status)
			return status.get("tuner_state")
		except Exception as e:
			print("[Blindscan][activationTuneState] %s" % e)
			return None

	def octagonWaitTick(self):
		"""Single-shot poll: launch octagon-blindscan once enigma2's activation
		tune has finished and the rotor is not moving, or at the ceiling."""
		if self.scan_aborted or not getattr(self, "octagon_cmd", ""):
			return
		now = time()
		waited_ms = int((now - self.octagon_wait_start) * 1000)
		state = self.activationTuneState()
		busy = state in (None, "TUNING") or eDVBSatelliteEquipmentControl.getInstance().isRotorMoving()
		if busy:
			self.octagon_idle_since = None
		elif self.octagon_idle_since is None:
			self.octagon_idle_since = now
		idle_ms = 0 if self.octagon_idle_since is None else int((now - self.octagon_idle_since) * 1000)
		if idle_ms >= OCTAGON_POST_TUNE_GUARD_MS or waited_ms >= OCTAGON_LAUNCH_MAX_MS:
			print("[Blindscan][octagonWait] launching after %d ms (tuner_state=%s%s)" % (waited_ms, state,
				", ceiling reached" if waited_ms >= OCTAGON_LAUNCH_MAX_MS and idle_ms < OCTAGON_POST_TUNE_GUARD_MS else ""))
			self.octagonLaunch()
			return
		self.octagonTimer.start(OCTAGON_POLL_MS, True)

	def octagonLaunch(self):
		if self.scan_aborted or not getattr(self, "octagon_cmd", ""):
			return
		print("[Blindscan][octagonLaunch] %s" % self.octagon_cmd)
		if self.silabs_cmd:
			self.silabsLaunch()
			return
		self.markDroppedPass()
		self.blindscan_container = eConsoleAppContainer()
		self.blindscan_container.appClosed.append(self.blindscanContainerClose)
		self.blindscan_container.dataAvail.append(self.blindscanContainerAvail)
		self.blindscan_container.execute(self.octagon_cmd)
		set_scan_status(self.feid, _("blindscan seek starting"))

	# --- Si2166D tuner worker (bssilabs) --------------------------------------

	def silabsCommand(self, tunername, orb, pol, band, tab_pol, tab_hilow, start_if, end_if):
		"""Worker command for this step, or None when the vendor tool runs it."""
		self.silabs_output = None
		if not config.blindscan.silabs_engine.value or self.session.nav.getRecordings() or getattr(self, "silabs_unavailable", False):
			return None
		try:
			if not bssilabs.capable(tunername):
				return None
			route = bssilabs.find_route(nimmanager.nim_slots, self.feid, orb[0])
		except Exception as e:
			print("[Blindscan][silabs] no route for the tuner worker: %s" % str(e))
			return None
		if route is None:
			return None
		horizontal = tab_pol[pol] in (eDVBFrontendParametersSatellite.Polarisation_Horizontal, eDVBFrontendParametersSatellite.Polarisation_CircularLeft)
		high_band = bool(tab_hilow[band])
		start_symbol = self.stepStartSymbol()
		minimum = config.blindscan.min_symrate_ksps.value if start_symbol == 0 else start_symbol * 1000
		cmd = bssilabs.scan_command(self.feid, int(start_if) * 1000, int(end_if) * 1000, minimum,
			config.blindscan.stop_symbol.value * 1000, route.tone(high_band), route.horizontal(horizontal),
			route.steps(horizontal, high_band, config.sec), config.blindscan.spectrum_assist.value,
			config.blindscan.quick_feeds.value)
		if cmd:
			# Results go to the engine as the vendor tools give them: tuner
			# frequency plus the universal oscillator of the band.
			self.silabs_output = bssilabs.Output("HORIZONTAL" if horizontal else "VERTICAL", self.universal_lo_freq[band] * 1000)
			self.silabs_lof = self.droppedPassLof(pol, band)
			self.silabs_position = None
			self.silabs_status = _("blindscan seek starting")
		return cmd

	# --- AVL62X1: measured spectrum of each scan step (avl_spectrum) ----------
	# The worker measures the step's range, then the step starts over with the
	# vendor tool. The measurement stays on the panel during the search and on
	# the result screen. Without one the panel says so and the scan goes on.

	def resetSpectrum(self):
		self.spectrum_segments = {}   # (orbital position, pol, band) -> segment, or None when it failed
		self.spectrum_running = None  # key of the segment being measured
		self.spectrum_current = None  # segment of the running step
		self.spectrum_reason = ""     # why the last measurement failed
		slot = int(self.scan_nims.value)
		self.spectrum_capable = avl_spectrum.capable(nimmanager.nim_slots[slot].description, slot)

	def spectrumCommand(self, orb, pol, band, tab_pol, tab_hilow, start_if, end_if):
		"""Worker command that measures this step, or None when there is
		nothing (more) to measure and the vendor tool can start."""
		self.spectrum_running = self.spectrum_current = None
		if not getattr(self, "spectrum_capable", False):
			return None
		key = (orb[0], pol, band)
		if key in self.spectrum_segments:
			self.spectrum_current = self.spectrum_segments[key]
			self.showSpectrum()
			return None
		self.spectrum_segments[key] = None
		self.spectrum_reason = _("The tuner is needed for a recording.") if self.session.nav.getRecordings() else ""
		try:
			route = None if self.spectrum_reason else bssilabs.find_route(nimmanager.nim_slots, self.feid, orb[0], avl_spectrum.ignores_raised_voltage())
			low, high = max(avl_spectrum.MIN_IF, int(start_if) * 1000), min(avl_spectrum.MAX_IF, int(end_if) * 1000)
			if route is None or low >= high:
				self.showSpectrum()
				return None
			horizontal = tab_pol[pol] in (eDVBFrontendParametersSatellite.Polarisation_Horizontal, eDVBFrontendParametersSatellite.Polarisation_CircularLeft)
			high_band = bool(tab_hilow[band])
			cmd = worker_command(avl_spectrum.__file__, dict(low=low, high=high, high_band=high_band, pol=HORIZONTAL if horizontal else VERTICAL),
				self.feid, route.lnb, route.steps(horizontal, high_band, config.sec))
		except Exception as e:
			print("[Blindscan][spectrum] no measurement for this step: %s" % str(e))
			self.spectrum_reason = str(e)
			self.showSpectrum()
			return None
		lof, inverted = self.droppedPassLof(pol, band)
		self.spectrum_current = dict(pol=self.droppedPolLetter(pol), horizontal=horizontal, band=None, lo=lof * 1000,
			inverted=inverted, base=self.universal_lo_freq[band] * 1000, locks=[])
		self.spectrum_running = key
		self.silabs_output = bssilabs.Output("", 0)
		self.silabs_status = _("measuring the spectrum")
		return cmd

	def spectrumData(self, data):
		_results, progress = self.silabs_output.feed(data)
		if progress:
			self.step_line = _("Measuring spectrum window %d of %d") % progress[2:]
			self.silabs_status = _("spectrum window %d of %d") % progress[2:]
			set_scan_status(self.feid, self.silabs_status)

	def spectrumClosed(self, status):
		"""The worker has put the tuner back: run the step with the vendor tool."""
		key, self.spectrum_running = self.spectrum_running, None
		if status == 0 and self.silabs_output.band:
			self.spectrum_current["band"] = self.silabs_output.band
			self.spectrum_segments[key] = self.spectrum_current
		else:
			self.spectrum_reason = self.silabs_output.message
			print("[Blindscan][spectrum] not measured, status %s: %s" % (status, self.silabs_output.message))
		self.step_line = ""
		self.blindscan_container = None
		self.releaseFrontend()
		clear_scan_status(self.feid)
		if not self.scan_aborted:
			self.prepareScanData(*self.silabs_step)

	def showSpectrum(self, position=None):
		if not self.panel or not getattr(self, "spectrum_capable", False):
			return
		segment = self.spectrum_current
		if segment is None:
			self.panel.drawNoSpectrum(_("The spectrum of this step could not be measured."), getattr(self, "spectrum_reason", ""))
		elif segment["band"]:
			self.panel.drawBand(segment["band"], segment["lo"], segment["inverted"], position, segment["locks"], _("Spectrum %s") % segment["pol"])

	def markSpectrum(self):
		"""Mark the carriers the vendor tool has printed so far in this step."""
		segment = getattr(self, "spectrum_current", None)
		if not segment:
			return
		added = False
		for line in self.full_data.split("\n")[:-1]:
			data = line.split()
			if len(data) >= 10 and data[0] == "OK" and data[2].isdigit() and data[3].isdigit():
				lock = (int(data[2]) - segment["base"], int(data[3]) // 1000)
				if not avl_spectrum.MIN_IF <= lock[0] <= avl_spectrum.MAX_IF:  # printed as satellite frequency
					lock = (abs(int(data[2]) - segment["lo"]), lock[1])
				if lock not in segment["locks"]:
					segment["locks"].append(lock)
					added = True
		if added:
			self.showSpectrum()

	def measuredSpectrum(self, tplist):
		"""Segments for the result screen with the listed transponders as
		marks, or None when this tuner has no spectrum."""
		if not getattr(self, "spectrum_capable", False):
			return None
		segments = []
		for key, segment in self.spectrum_segments.items():
			if segment is None or key[0] != self.orb_position:
				continue
			band = segment["band"]
			last = band["first"] + (len(band["levels"]) - 1) * band["step"]
			locks = []
			for tp in tplist:
				tuner = segment["lo"] - tp.frequency if segment["inverted"] else tp.frequency - segment["lo"]
				lock = (tuner, tp.symbol_rate // 1000)
				if (tp.polarisation in (tp.Polarisation_Horizontal, tp.Polarisation_CircularLeft)) == segment["horizontal"] and band["first"] <= tuner <= last and lock not in locks:
					locks.append(lock)
			segments.append(dict(segment, locks=locks))
		return segments

	def silabsLaunch(self):
		if not self.frontend or self.frontend.closeFrontend() != 0:
			if getattr(self, "spectrum_running", None):
				self.spectrumClosed(-1)
				return
			self.abortScanWithError(_("Blindscan cannot start: tuner %s could not be handed to the scan engine.") % chr(65 + self.feid))
			return
		set_scan_status(self.feid, self.silabs_status)
		try:
			self.blindscan_container = bssilabs.Worker(self.silabs_cmd, self.silabsData, self.silabsClosed, self.silabsTick)
		except OSError as e:
			self.abortScanWithError(_("Blindscan cannot start: %s") % str(e))

	def silabsTick(self):
		# Keeps the signal monitor off the demodulator while the worker has it.
		set_scan_status(self.feid, self.silabs_status)

	def silabsData(self, data):
		if getattr(self, "spectrum_running", None):
			self.spectrumData(data)
			return
		had_band = self.silabs_output.band is not None
		results, progress = self.silabs_output.feed(data)
		band = self.silabs_output.band
		if band and self.panel and (progress or results or not had_band) and not self.silabs_output.trace:
			# The spectrum of the step stays up during the search, with the
			# place the engine is working at and the carriers found so far.
			lof, inverted = self.silabs_lof
			position = progress[1] if progress and progress[0] not in ("capture", "verify") else getattr(self, "silabs_position", None)
			self.silabs_position = position
			self.panel.drawBand(band, lof * 1000, inverted, position, self.silabs_output.seen)
		if progress:
			phase, frequency, current, total = progress
			lof, inverted = self.silabs_lof
			mhz = (lof - frequency // 1000) if inverted else (lof + frequency // 1000)
			found = len(self.silabs_output.seen)
			# step_line is the panel's progress line, silabs_status the short
			# text beside the signal graph.
			if phase == "sweep":
				percent = 100 * current // max(1, total)
				self.step_line = _("Seek position: %d MHz   %d%%   (found %d)") % (mhz, percent, found)
				self.silabs_status = _("seek at %d MHz  %d%%  found %d") % (mhz, percent, found)
			elif phase == "capture":
				self.step_line = _("Measuring spectrum window %d of %d   (found %d)") % (current, total, found)
				self.silabs_status = _("spectrum window %d of %d") % (current, total)
			elif phase == "verify":
				self.step_line = _("Checking spectrum peak %d of %d   (found %d)") % (current, total, found)
				self.silabs_status = _("spectrum peak %d of %d") % (current, total)
			else:
				self.step_line = _("Checking candidate %d of %d at %d MHz   (found %d)") % (current, total, mhz, found)
				self.silabs_status = _("candidate %d of %d  found %d") % (current, total, found)
			set_scan_status(self.feid, self.silabs_status)
		frame = self.silabs_output.take_trace()
		if frame and self.panel:
			lof, inverted = self.silabs_lof
			self.panel.drawSpectrum(frame, lof * 1000, inverted, self.silabs_output.seen)
		if results:
			text = "\n".join(results) + "\n"
			print("[Blindscan][silabs] %s" % text.strip())
			self.full_data += text
			self.gbbsLiveUpdate(text)

	def silabsClosed(self, status):
		if getattr(self, "spectrum_running", None):
			self.spectrumClosed(status)
			return
		self.step_line = ""
		if status and not self.scan_aborted:
			message = self.silabs_output.message or str(status)
			print("[Blindscan][silabs] tuner worker ended with status %d: %s" % (status, message))
			if status == bssilabs.candidate_scan.UNAVAILABLE:
				# The worker could not take this tuner and has not touched it.
				# Run this step, and the rest of this session's scans, with the vendor tool.
				self.silabs_unavailable = True
				self.blindscan_container = None
				self.releaseFrontend()
				clear_scan_status(self.feid)
				self.prepareScanData(*self.silabs_step)
				return
			if not self.silabs_output.seen:
				self.blindscan_container = None
				self.abortScanWithError(_("The tuner scan stopped: %s") % message)
				return
		self.blindscanContainerClose(status)

	def blindscanContainerClose(self, retval):
		clear_scan_status(getattr(self, "feid", None))
		if self.scan_aborted:
			return
		lines = self.full_data.split('\n')
		self.full_data = "" # Clear this string so we don't get duplicates on subsequent runs
		# The live (per-hit) gbbs entries were display-only; the authoritative
		# parse of the whole step happens below.
		self.dropGbbsPending()
		for line in lines:
			data = line.split()
			print("[Blindscan][blindscanContainerClose] cnt:", len(data), ", data:", data)
			parm = self._parseResultLine(data)
			if parm is not None:
				self.tmp_tplist.append(parm)
				if getattr(self, "step_start_symbol", None) is not None:
					self.dual_pass_of[id(parm)] = (parm, self.step_start_symbol)
				if self.gbbs_scan:
					self.logGbbsTransponder(parm, data)
		self.collectDroppedPass()
		self.tmp_tplist = self.mergeDualPassDuplicates(self.tmp_tplist)
		# Interim found-transponder list, refreshed after each step completes.
		# Shown in amber to signal the scan is still running (not the final result).
		if self.panel:
			self.panel["found"].setText(self._formatFoundList())
		try:
			if self.blindscan_container is not None:
				self.blindscan_container.sendCtrlC()
				self.blindscan_container = None
		except Exception:
			pass
		self.gbbsReset()
		self.releaseFrontend()

		if self.scan_aborted:
			return

		if self.running_count >= self.max_count:
			self.finishScan()
		else:
			self.stepTimer.start(BLINDSCAN_STEP_SETTLE_MS, True)

	def blindscanContainerAvail(self, data_str):
		data_str = data_str.decode()
		print("[Blindscan][blindscanContainerAvail]", data_str)
		self.full_data = self.full_data + data_str
		self.markSpectrum()
		if getattr(self, "gbbs_scan", False) or getattr(self, "octagon_live", False):
			self.gbbsLiveUpdate(data_str)

	def _parseResultLine(self, data):
		"""One 'OK ...' line from a blindscan binary -> transponder, or None.
		A carrier reported as DVB-S2X gets that system and its own code
		rate, modulation and roll-off when this Enigma2 has them. On an
		Enigma2 without DVB-S2X it is tuned as DVB-S2 with automatic values
		and only remembered in self.gbbs_s2x, so the lists still name it."""
		if len(data) < 10 or data[0] != 'OK': # and self.dataIsGood(data):
			return None
		parm = eDVBFrontendParametersSatellite()
		sys = {"DVB-S": parm.System_DVB_S,
			"DVB-S2": parm.System_DVB_S2,
			"DVB-S2X": getattr(parm, "System_DVB_S2X", parm.System_DVB_S2)}
		qam = {"QPSK": parm.Modulation_QPSK,
			"8PSK": parm.Modulation_8PSK,
			"16APSK": parm.Modulation_16APSK,
			"32APSK": parm.Modulation_32APSK,
			"8APSK_L": getattr(parm, "Modulation_8APSK_L", parm.Modulation_Auto),
			"16APSK_L": getattr(parm, "Modulation_16APSK_L", parm.Modulation_Auto),
			"32APSK_L": getattr(parm, "Modulation_32APSK_L", parm.Modulation_Auto),
			"AUTO": parm.Modulation_Auto}  # SF4008 octagon-blindscan: the kernel thread drops the constellation
		inv = {"INVERSION_OFF": parm.Inversion_Off,
			"INVERSION_ON": parm.Inversion_On,
			"INVERSION_AUTO": parm.Inversion_Unknown}
		fec = {"FEC_AUTO": parm.FEC_Auto,
			"FEC_1_2": parm.FEC_1_2,
			"FEC_2_3": parm.FEC_2_3,
			"FEC_3_4": parm.FEC_3_4,
			"FEC_4_5": parm.FEC_4_5,
			"FEC_5_6": parm.FEC_5_6,
			"FEC_7_8": parm.FEC_7_8,
			"FEC_8_9": parm.FEC_8_9,
			"FEC_3_5": parm.FEC_3_5,
			"FEC_9_10": parm.FEC_9_10,
			"FEC_NONE": parm.FEC_None}
		for name in bsconfig.S2X_FEC:  # "13/45" -> FEC_13_45, where this Enigma2 has it
			name = "FEC_" + name.replace("/", "_")
			if hasattr(parm, name):
				fec[name] = getattr(parm, name)
		roll = {"ROLLOFF_20": parm.RollOff_alpha_0_20,
			"ROLLOFF_25": parm.RollOff_alpha_0_25,
			"ROLLOFF_35": parm.RollOff_alpha_0_35,
			"ROLLOFF_15": getattr(parm, "RollOff_alpha_0_15", parm.RollOff_auto),
			"ROLLOFF_10": getattr(parm, "RollOff_alpha_0_10", parm.RollOff_auto),
			"ROLLOFF_5": getattr(parm, "RollOff_alpha_0_05", parm.RollOff_auto),
			"ROLLOFF_AUTO": parm.RollOff_auto}
		pilot = {"PILOT_ON": parm.Pilot_On,
			"PILOT_OFF": parm.Pilot_Off,
			"PILOT_AUTO": parm.Pilot_Unknown}
		pol = {"HORIZONTAL": parm.Polarisation_Horizontal,
			"CIRCULARRIGHT": parm.Polarisation_CircularRight,
			"CIRCULARLEFT": parm.Polarisation_CircularLeft,
			"VERTICAL": parm.Polarisation_Vertical}
		try:
			parm.orbital_position = self.orb_position
			parm.polarisation = pol[data[1]]
			parm.frequency = int(data[2])
			parm.symbol_rate = int(data[3])
			parm.system = sys[data[4]]
			parm.inversion = inv[data[5]]
			parm.pilot = pilot[data[6]]
			parm.fec = fec.get(data[7], eDVBFrontendParametersSatellite.FEC_Auto)
			parm.modulation = qam[data[8]]
			parm.rolloff = roll[data[9]]
		except (KeyError, ValueError) as e:
			print("[Blindscan][_parseResultLine] unparsable line %s: %s" % (data, str(e)))
			return None
		if parm.system == parm.System_DVB_S:
			data = data[:10] # "DVB-S" does not support MIS/PLS or T2MI so remove any values from the output of the binary file
		parm.pls_mode = getMisPlsValue(data, 10, eDVBFrontendParametersSatellite.PLS_Gold)
		parm.is_id = getMisPlsValue(data, 11, eDVBFrontendParametersSatellite.No_Stream_Id_Filter)
		parm.pls_code = getMisPlsValue(data, 12, 0)
		if hasattr(parm, "t2mi_plp_id"):
			parm.t2mi_plp_id = getMisPlsValue(data, 13, eDVBFrontendParametersSatellite.No_T2MI_PLP_Id)
		if hasattr(parm, "t2mi_pid"):
			parm.t2mi_pid = getMisPlsValue(data, 14, eDVBFrontendParametersSatellite.T2MI_Default_Pid)
		# when blindscan returns 0,0,0 then use defaults...
		if parm.pls_mode == parm.is_id == parm.pls_code == 0:
			parm.pls_mode = eDVBFrontendParametersSatellite.PLS_Gold
			parm.is_id = eDVBFrontendParametersSatellite.No_Stream_Id_Filter
		# when blindscan returns root then switch to gold
		if parm.pls_mode == eDVBFrontendParametersSatellite.PLS_Root:
			parm.pls_mode = eDVBFrontendParametersSatellite.PLS_Gold
			parm.pls_code = root2gold(parm.pls_code)
		if data[4] == "DVB-S2X":
			if not hasattr(self, "gbbs_s2x"):
				self.gbbs_s2x = {}
			self.gbbs_s2x[id(parm)] = parm  # value keeps the object alive so its id() is never reused
		return parm

	# --- GigaBlue plug-and-play tuners (gbbs) --------------------------------
	# gbbs reports each carrier the moment the SiLabs seek locks it, so the
	# "found so far" panel is refreshed per hit instead of per scan step, and
	# every carrier (with its DVB-S2X identity) is written to a /tmp file.

	def resetGbbsState(self):
		self.gbbs_scan = False
		self.gbbs_partial = ""
		self.gbbs_pending = []   # live, display-only parms for the running step
		self.gbbs_s2x = {}       # id(parm) -> parm, for carriers reported as DVB-S2X
		self.gbbs_log = []       # every carrier gbbs reported, before any filtering
		self.gbbs_log_file = None

	def isS2X(self, parm):
		s2x = getattr(eDVBFrontendParametersSatellite, "System_DVB_S2X", None)
		return (s2x is not None and parm.system == s2x) or id(parm) in getattr(self, "gbbs_s2x", {})

	def dropGbbsPending(self):
		for p in getattr(self, "gbbs_pending", []):
			getattr(self, "gbbs_s2x", {}).pop(id(p), None)
		self.gbbs_pending = []
		self.gbbs_partial = ""

	def gbbsReset(self):
		# Dropping the container SIGKILLs gbbs (eConsoleAppContainer::kill),
		# so a cancelled scan never reaches its own SEEK_STOP and the driver's
		# seek thread keeps the tuner: no signal until reboot. "gbbs reset"
		# stops it. Harmless after a normal finish (the seek is already idle).
		if not getattr(self, "gbbs_scan", False) or not os.path.exists(GBBS_BIN):
			return
		try:
			os.system("%s reset %d >/dev/null 2>&1" % (GBBS_BIN, self.feid))
		except Exception as e:
			print("[Blindscan][gbbs] reset failed: %s" % e)

	def gbbsLiveUpdate(self, text):
		lines = (self.gbbs_partial + text).split('\n')
		self.gbbs_partial = lines.pop()  # keep an unterminated line for the next chunk
		added = False
		for line in lines:
			if line.startswith("PROGRESS "):
				self.octagonProgress(line.split())
				continue
			parm = self._parseResultLine(line.split())
			if parm is not None:
				self.gbbs_pending.append(parm)
				added = True
		if added and self.panel:
			try:
				self.panel["found"].setText(self._formatFoundList(self.gbbs_pending))
			except Exception as e:
				print("[Blindscan][gbbsLiveUpdate] %s" % str(e))

	def octagonProgress(self, parts):
		"""'PROGRESS <if_MHz> <rf_MHz> <percent> <found>' from octagon-blindscan
		v2: shown as the scan step line on the panel and, in place of the
		signal reading the driver cannot give during a seek, on the monitor."""
		try:
			if_mhz, pct, found = int(parts[1]), int(parts[3]), int(parts[4])
		except (IndexError, ValueError):
			return
		lof, inverted = getattr(self, "step_lof", (None, False))
		if lof is None:
			freq = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else if_mhz
		else:
			freq = lof - if_mhz if inverted else lof + if_mhz
		self.step_line = _("Seek position: %d MHz   %d%%   (found %d)") % (freq, pct, found)
		set_scan_status(getattr(self, "feid", None), _("seek at %d MHz  %d%%  found %d") % (freq, pct, found))

	def logGbbsTransponder(self, parm, data):
		# Captured at parse time, i.e. before the known/duplicate/adjacent filters,
		# with the same display conversion (C-band / user LNB / circular) as the panel.
		fec = data[7][4:].replace("_", "/") if data[7].startswith("FEC_") else data[7]
		isi = ""
		if parm.is_id > eDVBFrontendParametersSatellite.No_Stream_Id_Filter:
			isi = "%d" % parm.is_id
		polmap = {eDVBFrontendParametersSatellite.Polarisation_Horizontal: "H",
			eDVBFrontendParametersSatellite.Polarisation_Vertical: "V",
			eDVBFrontendParametersSatellite.Polarisation_CircularLeft: "L",
			eDVBFrontendParametersSatellite.Polarisation_CircularRight: "R"}
		self.gbbs_log.append((self._displayFrequency(parm), polmap.get(self._displayPolarisation(parm), "?"),
			parm.symbol_rate, data[4], data[8], fec, isi))

	def writeGbbsLog(self):
		if not getattr(self, "gbbs_log", None):
			return None
		pos = self.orb_position
		if pos > 1800:
			pos -= 3600
		pos_name = "%.1f%s" % (abs(pos) / 10.0, "W" if pos < 0 else "E")
		location = "%s/gbbs_%s_%s.txt" % (XML_BLINDSCAN_DIR, pos_name, strftime("%d-%m-%Y_%H-%M-%S"))
		tuner = nimmanager.nim_slots[self.feid].friendly_full_description
		n_s2x = len([x for x in self.gbbs_log if x[3] == "DVB-S2X"])
		out = []
		out.append("# GigaBlue plug-and-play tuner blindscan (gbbs / SiLabs firmware seek)\n")
		out.append("# %s\n" % strftime("%A, %d %B %Y, %H:%M:%S"))
		out.append("# Box: %s   Tuner: %s\n" % (BOX_NAME, tuner))
		out.append("# Satellite: %s (%s)\n" % (self.sat_name, pos_name))
		if config.blindscan.start_symbol.value == 0 and supportsLowSymbolRate():
			sr_from = "%g" % (config.blindscan.min_symrate_ksps.value / 1000.0)
		else:
			sr_from = "%d" % max(1, config.blindscan.start_symbol.value)
		out.append("# Range: %d - %d MHz   Symbol rate: %s - %d MS/s   Scan time: %d:%02d\n" % (
			self.start_freq, self.end_freq, sr_from, config.blindscan.stop_symbol.value,
			int(time() - self.start_time) // 60, int(time() - self.start_time) % 60))
		out.append("# %d carriers found, %d of them DVB-S2X. Every carrier the tuner locked is listed,\n" % (len(self.gbbs_log), n_s2x))
		precise = any(x[0] % 1000 for x in self.gbbs_log)
		out.append("# before the known/duplicate/adjacent-satellite filters. Frequencies are %s.\n" % (
			"in kHz (patched dvb.ko)" if precise else "to the nearest MHz"))
		if not hasattr(eDVBFrontendParametersSatellite, "System_DVB_S2X"):
			out.append("# DVB-S2X carriers are tuned and scanned as DVB-S2 by enigma2.\n")
		out.append("#\n")
		out.append("# %-10s %-3s %-9s %-8s %-7s %-5s %s\n" % ("Freq(MHz)", "Pol", "SR(kS/s)", "System", "Mod", "FEC", "ISI"))
		for f, p, sr, sysname, mod, fec, isi in sorted(self.gbbs_log, key=lambda x: (x[0], x[1], x[6])):
			out.append("  %-10s %-3s %-9d %-8s %-7s %-5s %s\n" % (bsconfig.freqMHz(f), p, sr // 1000, sysname, mod, fec, isi))
		try:
			with open(location, "w") as fd:
				fd.writelines(out)
		except Exception as e:
			print("[Blindscan][writeGbbsLog] cannot write %s: %s" % (location, str(e)))
			return None
		print("[Blindscan][writeGbbsLog] %d carriers written to %s" % (len(self.gbbs_log), location))
		return location

	# --- carriers dropped by the driver (SF8008 AVL62X1) ----------------------
	# The patched hi-dvb.ko leaves carriers that fail blindscan confirmation out
	# of its results and logs each one as "bs_drop: <IF kHz> <SR> <0=S 1=S2>".
	# The driver knows nothing of satellite, polarisation or LOF, so each pass
	# drops a marker into the kernel log when the tool starts, collects the
	# lines after it when the tool exits, and finishScan() writes one
	# human-readable /tmp/blindscan_dropped_<satellite>.txt per satellite.

	def resetDroppedState(self):
		self.dropped_reports = {}   # orbital position -> bsdropped.DroppedReport
		self.dropped_pass = None    # (pol letter, band, lof MHz, inverted) of the running pass
		self.dropped_tag = None     # kernel-log marker of the running pass
		self.dropped_files = []     # [(path, count)] written by finishScan()

	def droppedPassLof(self, pol, band):
		"""LOF (MHz) and spectrum inversion for this pass, by the same LNB rules
		prepareScanData() uses to build the IF range."""
		if self.is_c_band_scan:
			return self.c_band_lo_freq, True
		if self.is_c_band_5750_scan:
			return self.c_band_5750_lo_freq, True
		if self.is_c_band_bandstack_scan:
			return (self.c_band_lo_freq if pol == "vertical" else self.c_band_5750_lo_freq), True
		if self.user_defined_lnb_scan:
			return self.user_defined_lnb_lo_freq, bool(config.blindscan.user_defined_lnb_inversion.value)
		return self.universal_lo_freq[band], False

	def droppedPolLetter(self, pol):
		"""H/V, or L/R when the user scans a circular LNB (same mapping as the
		status box in prepareScanData)."""
		setting = int(config.blindscan.polarization.value)
		if setting == eDVBFrontendParametersSatellite.Polarisation_CircularRight:
			return "R"
		if setting == eDVBFrontendParametersSatellite.Polarisation_CircularLeft:
			return "L"
		if setting == eDVBFrontendParametersSatellite.Polarisation_CircularRight + 2:
			return "L" if pol == "horizontal" else "R"
		return "H" if pol == "horizontal" else "V"

	def prepareDroppedPass(self, orb, pol, band, cmd):
		self.dropped_pass = None
		self.dropped_tag = None
		if not hasattr(self, "dropped_reports"):
			self.resetDroppedState()
		if DROPPED_REPORT_TOOL not in (cmd or ""):
			return
		try:
			lof, inverted = self.droppedPassLof(pol, band)
			self.dropped_pass = (self.droppedPolLetter(pol), band, lof, inverted)
			if orb[0] not in self.dropped_reports:
				tuner = nimmanager.nim_slots[self.feid].friendly_full_description
				self.dropped_reports[orb[0]] = bsdropped.DroppedReport(orb[1], tuner=tuner, orbpos=orb[0])
		except Exception as e:
			print("[Blindscan][dropped] cannot prepare pass: %s" % str(e))
			self.dropped_pass = None

	def markDroppedPass(self):
		info = getattr(self, "dropped_pass", None)
		if info:
			self.dropped_tag = bsdropped.mark_pass()
			self.startStepMonitor(info[2], info[3])

	def collectDroppedPass(self):
		self.stopStepMonitor()
		info = getattr(self, "dropped_pass", None)
		self.dropped_pass = None
		if not info:
			return
		rep = self.dropped_reports.get(self.orb_position)
		if rep is None:
			return
		pol, band, lof, inverted = info
		try:
			drops = rep.add_pass(pol, band, lof, self.dropped_tag, inverted=inverted)
			print("[Blindscan][dropped] %s %s pass: %d carrier(s) dropped by the driver" % (pol, band, len(drops)))
		except Exception as e:
			print("[Blindscan][dropped] cannot collect pass: %s" % str(e))

	def writeDroppedReports(self):
		files = []
		for rep in getattr(self, "dropped_reports", {}).values():
			if not rep.passes:
				continue
			path = rep.write()
			if path:
				count = rep.droppedCount()
				print("[Blindscan][dropped] %d dropped carrier(s) written to %s" % (count, path))
				files.append((path, count))
		return files

	def droppedNote(self):
		note = ""
		for path, count in getattr(self, "dropped_files", []):
			if count:
				note += _("\n\n%d detected carrier(s) failed confirmation and were dropped:\n%s") % (count, path)
		return note

	# --- SF8008 AVL62X1: dual symbol rate pass --------------------------------
	# In low symbol rate mode (start symbol rate 0) the AVL62X1 blindscan engine
	# searches every segment far more finely, and carriers it found reliably at
	# a 1 MS/s floor go missing - on 101W the 3.2 and 4.8 MS/s pair at
	# 11804H/11810H, consistently. Edision's AVL driver showed the same loss
	# for the same pair. So with start symbol rate 0 each pol/band window is
	# scanned twice, 1 MS/s and up first, then low symbol rate, and the two
	# result sets are merged by the normal duplicate filter. The 1 MS/s pass is
	# short (about a minute and a half for the whole Ku band on 101W).

	def useDualSrPass(self):
		if config.blindscan.start_symbol.value != 0 or not OCTAGON_DRIVER:
			return False
		if not octagonLowSrCapable():
			return False
		try:
			nim = nimmanager.nim_slots[int(self.scan_nims.value)]
			return "AVL62X1" in (nim.description or "").upper()
		except Exception:
			return False

	def mergeDualPassDuplicates(self, tplist):
		"""Collapse carriers both passes of a dual symbol rate scan reported.

		Runs regardless of the 'remove duplicate transponders' setting, which is
		off by default: that setting is about carriers from one scan, and these
		are the same carrier measured twice. Only pairs from DIFFERENT passes
		are compared - each pass is already de-duplicated by the driver - so
		two real neighbouring carriers from one pass are never merged.

		Match: same polarisation, symbol rate within 1% (min 5 kS/s), frequency
		within half the symbol rate (min 1 MHz, max 5 MHz). The 1 MHz floor is
		needed: on 101W the 1 MS/s pass reported 12163707 and the low pass
		12163006 for the same 1250 kS/s carrier. The low symbol rate pass's
		entry is kept; its frequencies are the ones that tune."""
		tags = getattr(self, "dual_pass_of", None)
		if not tags:
			return tplist
		low = [t for t in tplist if tags.get(id(t), (None, None))[1] == 0]
		if not low:
			return tplist
		out = []
		for t in tplist:
			if tags.get(id(t), (None, None))[1] == 1:
				dup = False
				for k in low:
					sr_tol = max(5000, max(t.symbol_rate, k.symbol_rate) // 100)
					f_win = min(5000, max(1000, max(t.symbol_rate, k.symbol_rate) // 2000))
					if t.polarisation == k.polarisation and \
						abs(t.symbol_rate - k.symbol_rate) <= sr_tol and \
						abs(t.frequency - k.frequency) <= f_win:
						dup = True
						break
				if dup:
					print("[Blindscan][dual] %d/%d (1 MS/s pass) merged into the low symbol rate pass" % (t.frequency, t.symbol_rate))
					tags.pop(id(t), None)
					continue
			out.append(t)
		return out

	def stepStartSymbol(self):
		"""Start symbol rate for the running step: the per-step value of a dual
		pass (1, then 0), otherwise the configured one."""
		sr = getattr(self, "step_start_symbol", None)
		return config.blindscan.start_symbol.value if sr is None else sr

	# --- live scan step on the panel (SF8008 AVL62X1) --------------------------
	# hi-dvb.ko prints "Scanning <IF> MHz to <IF> MHz.  Found <n> carriers." to
	# the kernel log as each blindscan segment completes. A private /dev/kmsg
	# reader (its own file position, so dmesg and other readers are unaffected)
	# is drained once a second from updateElapsed() and the newest segment is
	# shown, converted to transponder frequencies with the pass's LOF.

	def startStepMonitor(self, lof, inverted):
		self.stopStepMonitor()
		self.step_lof = (lof, inverted)
		self.step_line = ""
		try:
			fd = os.open("/dev/kmsg", os.O_RDONLY | os.O_NONBLOCK)
			os.lseek(fd, 0, os.SEEK_END)
			self.step_fd = fd
		except Exception as e:
			print("[Blindscan][step] cannot open /dev/kmsg: %s" % str(e))

	def stopStepMonitor(self):
		fd = getattr(self, "step_fd", None)
		self.step_fd = None
		self.step_line = ""
		if fd is not None:
			try:
				os.close(fd)
			except Exception:
				pass

	def pollStepMonitor(self):
		fd = getattr(self, "step_fd", None)
		if fd is None:
			return
		latest = None
		for i in range(200):  # bounded: at most a burst of records per second
			try:
				rec = os.read(fd, 8192)
			except OSError as e:
				if e.errno == 32:  # EPIPE: records overwritten, just carry on
					continue
				break  # EAGAIN: nothing more for now
			if not rec:
				break
			for m in _STEP_RE.finditer(rec.decode("utf-8", "replace")):
				latest = m
		if latest is None:
			return
		lof, inverted = self.step_lof
		a, b = int(latest.group(1)), int(latest.group(2))
		if inverted:
			lo, hi = lof - b, lof - a
		else:
			lo, hi = lof + a, lof + b
		self.step_line = _("Scan step: %d - %d MHz   (found %s)") % (lo, hi, latest.group(3))
		self.showSpectrum(b * 1000)

	# --- rotor settle timing, borrowed from PositionerSetup (ui.py) ---------
	# PositionerSetup does not trust isRotorMoving() either; it estimates the
	# travel time from the LNB's configured turning speed and waits that long
	# (see gotoXcalibration.move(): abs(delta)/turningspeed + 2*START_STOP_DELAY).
	# Same numbers, same fallbacks, reused here so the scan binary is not
	# launched while the dish is still swinging.
	TURNING_START_STOP_DELAY = 1.600      # seconds, per rotor start and stop
	DEFAULT_TURNINGSPEED_H = 2.3          # degrees/sec, PositionerSetup fallback
	DEFAULT_TURNINGSPEED_V = 1.7          # degrees/sec, PositionerSetup fallback
	MAX_ROTOR_SETTLE_MS = 120000          # hard ceiling, 2 minutes

	def getTurningspeed(self, vertical=False):
		"""Rotor turning speed in degrees/sec for the selected tuner's LNB."""
		try:
			nim = nimmanager.nim_slots[int(self.scan_nims.value)]
			nimconfig = nim.config
			if nimconfig.configMode.getValue() == "equal":
				nimconfig = nimmanager.nim_slots[int(nimconfig.connectedTo.value)].config
			if nimconfig.configMode.getValue() == "advanced":
				lnbnum = int(nimconfig.advanced.sat[self.getOrbPos()].lnb.getValue())
				if not lnbnum:
					for allsats in range(3601, 3607):
						lnbnum = int(nimconfig.advanced.sat[allsats].lnb.getValue())
						if lnbnum:
							break
				src = nimconfig.advanced.lnb[lnbnum]
			else:
				src = nimconfig
			speed = src.turningspeedV.float if vertical else src.turningspeedH.float
		except Exception as e:
			print("[Blindscan][getTurningspeed] falling back to defaults: %s" % str(e))
			speed = self.DEFAULT_TURNINGSPEED_V if vertical else self.DEFAULT_TURNINGSPEED_H
		return max(speed, 0.1)

	def getRotorSettleMs(self, target_orb_pos):
		"""Milliseconds to allow for the rotor to reach target_orb_pos.

		Returns 0 when the tuner has no rotor, or when the last known position
		already matches the target (nothing to wait for). positionDiff() comes
		from TransponderFiltering and handles the 0/3600 wrap.
		"""
		try:
			if len(nimmanager.getRotorSatListForNim(int(self.scan_nims.value))) < 1:
				return 0
			last = config.misc.lastrotorposition.value
			if last == 9999 or last == target_orb_pos:
				return 0
			degrees = self.positionDiff(target_orb_pos, last) / 10.0
			seconds = degrees / self.getTurningspeed() + 2 * self.TURNING_START_STOP_DELAY
			settle = min(int(seconds * 1000), self.MAX_ROTOR_SETTLE_MS)
			print("[Blindscan][getRotorSettleMs] %.1f degrees to travel, waiting %d ms" % (degrees, settle))
			return settle
		except Exception as e:
			print("[Blindscan][getRotorSettleMs] error: %s" % str(e))
			return 0

	def runStep(self):
		if self.scan_aborted:
			return
		if self.running_count >= self.max_count:
			return
		orb = self.total_list[self.running_count][0]
		pol = self.total_list[self.running_count][1]
		band = self.total_list[self.running_count][2]
		step = self.total_list[self.running_count]
		self.step_start_symbol = step[3] if len(step) > 3 else None
		self.running_count += 1
		is_scan = (self.running_count == self.max_count)
		print("[Blindscan][runStep] %d/%d [%d][%s][%s]" % (self.running_count, self.max_count, orb[0], pol, band))
		self.prepareScanData(orb, pol, band, is_scan)

	def runNextStep(self):
		self.stepTimer.stop()
		if self.scan_aborted:
			return
		self.runStep()

	def updateElapsed(self):
		# Live stopwatch appended to the end of the first progress line. Shows total
		# elapsed blindscan time (mm:ss), independent of the current step. Driven by a
		# 1s repeating timer started in doRun() and stopped in panelClosed().
		if not self.panel:
			return
		elapsed = int(time() - self.start_time)
		timestr = _("   Elapsed %d:%02d") % (elapsed // 60, elapsed % 60)
		base = self.progress_base
		if "\n" in base:
			first, rest = base.split("\n", 1)
			text = first + timestr + "\n" + rest
		else:
			text = base + timestr
		self.pollStepMonitor()
		step = getattr(self, "step_line", "")
		if step:
			text = text.rstrip() + "\n" + step
		try:
			self.panel["progress"].setText(text)
		except Exception:
			pass

	def panelClosed(self, *args):
		# Restore the config screen hidden in doRun(). Runs synchronously before any
		# follow-on panel (results) is opened, so no flash of the config screen occurs.
		self.show()
		self.elapsedTimer.stop()
		user_cancelled = bool(args) and args[0] == False
		self.panel = None
		self.blindscan_session = None
		if user_cancelled:
			self.scan_aborted = True
			self.stepTimer.stop()
			self.stopStepMonitor()
			clear_scan_status(getattr(self, "feid", None))
			if getattr(self, "octagonTimer", None) is not None:
				self.octagonTimer.stop()
			error_text = getattr(self, "scan_error_text", None)
			self.scan_error_text = None
			try:
				if self.blindscan_container is not None:
					self.blindscan_container.sendCtrlC()
					self.blindscan_container = None
			except Exception:
				pass
			self.gbbsReset()
			self.releaseFrontend()
			self.tmp_tplist = []
			import gc
			gc.collect()
			if error_text:
				self.session.openWithCallback(self.callbackNone, MessageBox, error_text, MessageBox.TYPE_ERROR, timeout=30)
			else:
				self.session.openWithCallback(self.callbackNone, MessageBox, _("The blindscan run was cancelled by the user."), MessageBox.TYPE_INFO, timeout=10)
			return
		# Programmatic close from finishScan(). Data processing is already done;
		# open modal dialogs from here, inside the enigma2 session callback context.
		self._postScanDialogs()

	def abortScanWithError(self, text):
		"""Stop the scan before the tool runs and tell the user why. Goes through
		the panel's cancel path (panelClosed(False)) so timers, the scan status
		and the frontend are released in one place."""
		self.scan_error_text = text
		if self.panel:
			self.panel.close(False)
		else:
			self.panelClosed(False)

	def finishScan(self):
		self.signaltp4 = 0
		self["key_yellow"].setText("")
		bsconfig.XML_FILE = None
		self["actions3"].setEnabled(False)

		# Record whether the binary produced any raw results before filtering.
		self._had_raw_results = bool(self.tmp_tplist)

		# GigaBlue plug-and-play tuners: keep every carrier gbbs found, with its
		# DVB-S2X identity, in /tmp before the filters below thin the list.
		if getattr(self, "gbbs_log", None):
			self.gbbs_log_file = self.writeGbbsLog()
			if self.gbbs_log_file:
				self.ident_note += _("\nAll carriers incl. DVB-S2X: %s") % self.gbbs_log_file

		# Carriers the driver dropped at the confirm stage, one /tmp file per
		# satellite. Written before the filters below, which never see them.
		self.dropped_files = self.writeDroppedReports()
		if self.dropped_files:
			try:
				self.ident_note += self.droppedNote()
			except Exception:
				pass

		if self._had_raw_results:
			self.tmp_tplist = self.correctBugsCausedByDriver(self.tmp_tplist)

			if config.blindscan.lamedb.value == True:
				self.known_transponders = self.getLamedbTransponders(self.orb_position)
				self.tmp_tplist = self.removeKnownTransponders(self.tmp_tplist, self.known_transponders)
			self.known_transponders = self.getKnownTransponders(self.orb_position)
			if config.blindscan.dont_scan_known_tps.value:
				self.tmp_tplist = self.removeKnownTransponders(self.tmp_tplist, self.known_transponders)
			elif not config.blindscan.disable_sync_with_known_tps.value:
				self.tmp_tplist = self.syncWithKnownTransponders(self.tmp_tplist, self.known_transponders)

			if not config.blindscan.disable_remove_duplicate_tps.value:
				self.tmp_tplist = self.removeDuplicateTransponders(self.tmp_tplist)

			if int(config.blindscan.filter_off_adjacent_satellites.value):
				self.tmp_tplist = self.filterOffAdjacentSatellites(self.tmp_tplist, self.orb_position, int(config.blindscan.filter_off_adjacent_satellites.value))

			if not config.blindscan.scan_mis.value:
				self.tmp_tplist = [tp for tp in self.tmp_tplist if tp.is_id <= eDVBFrontendParametersSatellite.No_Stream_Id_Filter]

			if self.tmp_tplist:
				if hasattr(eDVBFrontendParametersSatellite, "No_T2MI_PLP_Id"):
					self.tmp_tplist = sorted(self.tmp_tplist, key=lambda tp: (tp.frequency, tp.is_id, tp.pls_mode, tp.pls_code, tp.t2mi_plp_id))
				else:
					self.tmp_tplist = sorted(self.tmp_tplist, key=lambda tp: (tp.frequency, tp.is_id, tp.pls_mode, tp.pls_code))

		import gc
		gc.collect()

		# Close the panel. panelClosed() fires in the enigma2 session callback
		# context and calls _postScanDialogs() to handle modal screen opens.
		if self.panel:
			self.panel.close()
		else:
			self._postScanDialogs()

	def _postScanDialogs(self):
		"""Open verify/results/message dialog. Must run inside the enigma2 session
		callback context (called from panelClosed) so that modal opens are allowed."""
		if self.tmp_tplist:
			if config.blindscan.verify_orbital_position.value:
				try:
					self.startPositionVerification()
				except Exception:
					verifyDebugException("startPositionVerification raised:")
					self.releaseFrontend()
					self.scanCompleted()
			else:
				self.scanCompleted()
		elif getattr(self, '_had_raw_results', False):
			msg = ""
			if config.blindscan.dont_scan_known_tps.value:
				msg = _("No new transponders found! \n\nOnly transponders already listed in satellites.xml \nhave been found for those search parameters!")
			if config.blindscan.lamedb.value:
				msg = _("No new transponders found! \n\nOnly transponders already listed in lamedb channel file \nhave been found for those search parameters!")
			if getattr(self, "gbbs_log_file", None):
				msg += _("\n\nAll carriers found (incl. DVB-S2X) are listed in %s") % self.gbbs_log_file
			msg += self.droppedNote()
			self.session.openWithCallback(self.callbackNone, MessageBox, msg, MessageBox.TYPE_INFO, timeout=60)
		else:
			msg = _("No transponders were found for those search parameters!")
			# Every detection may have failed confirmation - point at the list.
			msg += self.droppedNote()
			self.session.openWithCallback(self.callbackNone, MessageBox, msg, MessageBox.TYPE_INFO, timeout=60)
			self.tmp_tplist = []

	def asyncBlindScan(self):
		self.bsTimer.stop()
		if not self.frontend:
			return
		print("[Blindscan][asyncBlindScan] closing frontend and starting blindscan")
		self.frontend.closeFrontend() # close because blindscan-s2 does not like to be open
		self.markDroppedPass()
		self.blindscan_container = eConsoleAppContainer()
		self.blindscan_container.appClosed.append(self.blindscanContainerClose)
		self.blindscan_container.dataAvail.append(self.blindscanContainerAvail)
		self.blindscan_container.execute(self.cmd)

	def releaseFrontend(self):
		if hasattr(self, 'tuner'):
			self.tuner = None
		if hasattr(self, 'frontend'):
			del self.frontend
			self.frontend = None
		if hasattr(self, 'raw_channel'):
			del self.raw_channel
			self.raw_channel = None
