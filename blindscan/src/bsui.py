from __future__ import print_function
from . import _
from enigma import eComponentScan, eDVBFrontendParametersSatellite, eDVBSatelliteEquipmentControl, eTimer
from Components.config import config, ConfigInteger, getConfigListEntry, ConfigNothing, ConfigSelection, ConfigYesNo
from Components.ConfigList import ConfigListScreen
from Components.NimManager import getConfigSatlist, nimmanager
from Screens.Console import Console
from Screens.MessageBox import MessageBox
from Screens.ServiceScan import ServiceScan
from time import monotonic, time
import os
from . import bsconfig
from .bsconfig import (BOX_MODEL, BOX_NAME, XML_BLINDSCAN_DIR, _unsupportedNims, Lastrotorposition)
from .bsdriver import supportsLowSymbolRate, hasLowSrLockTimeout, lowSrFloorConfigurable
from .bschips import tunerChipsHelp
from .bsscreens import BlindscanState
from .bsverify import verifyDebug


class BlindscanUIMixin(object):

	def show_warning(self):
		self.session.openWithCallback(
			self.exit_plugin,
			MessageBox,
			_("This plugin is designed specifically for TNAP images and has custom dependencies that may not be available on other image types. Running it on non-TNAP images may cause system instability. Please install the appropriate version for your image type."),
			MessageBox.TYPE_ERROR
		)

	def exit_plugin(self, answer=None):
		# Simply exit the plugin
		from Screens.MessageBox import MessageBox
		self.close()

	# for summary:
	def changedEntry(self):
		for x in self.onChangedEntry:
			x()
		# ConfigListScreen calls this after every key, digits included, so the
		# low symbol rate entries follow "Scan start symbolrate" immediately.
		if hasattr(self, "lowSrRefreshTimer"):
			self.startSymbolChanged()

	def getCurrentEntry(self):
		return self["config"].getCurrent() and self["config"].getCurrent()[0] or ""

	def getCurrentValue(self):
		return self["config"].getCurrent() and str(self["config"].getCurrent()[1].getText()) or ""

	def textHelp(self):
		self["description"].setText(self.getCurrentDescription())
		self.setBlueText()
		self.setSpectrumText()

	def getCurrentDescription(self):
		return self["config"].getCurrent() and len(self["config"].getCurrent()) > 2 and self["config"].getCurrent()[2] or ""

	def createSummary(self):
		from Screens.Setup import SetupSummary
		return SetupSummary

	def createConfig(self):
		self.signaltp4 = 0
		self.feinfo = None
		frontendData = None
		defaultSat = {
			"orbpos": 192,
			"system": eDVBFrontendParametersSatellite.System_DVB_S,
			"frequency": 11836,
			"inversion": eDVBFrontendParametersSatellite.Inversion_Unknown,
			"symbolrate": 27500,
			"polarization": eDVBFrontendParametersSatellite.Polarisation_Horizontal,
			"fec": eDVBFrontendParametersSatellite.FEC_Auto,
			"fec_s2": eDVBFrontendParametersSatellite.FEC_9_10,
			"modulation": eDVBFrontendParametersSatellite.Modulation_QPSK
		}

		self.service = self.session.nav.getCurrentService()
		if self.service is not None:
			self.feinfo = self.service.frontendInfo()
			frontendData = self.feinfo and self.feinfo.getAll(True)
		if frontendData is not None:
			ttype = frontendData.get("tuner_type", "UNKNOWN")
			if ttype == "DVB-S":
				defaultSat["system"] = frontendData.get("system", eDVBFrontendParametersSatellite.System_DVB_S)
				defaultSat["frequency"] = frontendData.get("frequency", 0) / 1000
				defaultSat["inversion"] = frontendData.get("inversion", eDVBFrontendParametersSatellite.Inversion_Unknown)
				defaultSat["symbolrate"] = frontendData.get("symbol_rate", 0) / 1000
				defaultSat["polarization"] = frontendData.get("polarization", eDVBFrontendParametersSatellite.Polarisation_Horizontal)
				if defaultSat["system"] == eDVBFrontendParametersSatellite.System_DVB_S2:
					defaultSat["fec_s2"] = frontendData.get("fec_inner", eDVBFrontendParametersSatellite.FEC_Auto)
					defaultSat["rolloff"] = frontendData.get("rolloff", eDVBFrontendParametersSatellite.RollOff_alpha_0_35)
					defaultSat["pilot"] = frontendData.get("pilot", eDVBFrontendParametersSatellite.Pilot_Unknown)
				else:
					defaultSat["fec"] = frontendData.get("fec_inner", eDVBFrontendParametersSatellite.FEC_Auto)
				defaultSat["modulation"] = frontendData.get("modulation", eDVBFrontendParametersSatellite.Modulation_QPSK)
				defaultSat["orbpos"] = frontendData.get("orbital_position", 0)
			if ttype != "UNKNOWN":
				self.getCurrentTuner = frontendData.get("tuner_number", None)
		del self.feinfo
		del self.service
		del frontendData

		# Persist orbital position for the active tuner so that the next time the plugin
		# is opened on a different tuner, this tuner's satellite dropdown can default to
		# the last satellite that was actually watched on it.
		if self.getCurrentTuner is not None:
			try:
				_nim_cfg = getattr(config.blindscan.last_nim_orbpos,
				                   "nim%d" % self.getCurrentTuner, None)
				if _nim_cfg is not None:
					_nim_cfg.value = defaultSat["orbpos"]
					_nim_cfg.save()
			except Exception as e:
				print("[Blindscan][createConfig] failed to save last nim orbpos: %s" % str(e))

		self.Ku_band_freq_limits = {"low": 10700, "high": 12750}
		self.universal_lo_freq = {"low": 9750, "high": 10600}
		self.c_band_freq_limits = {"low": 3000, "high": 4200, "default_low": 3400, "default_high": 4200}
		self.c_band_5750_freq_limits = {"low": 3600, "high": 4820, "default_low": 3625, "default_high": 4800}
		self.c_band_bandstack_freq_limits = {"low": 3400, "high": 4800, "default_low": 3625, "default_high": 4800}
################
		self.c_band_5750_lo_freq = 5750
		self.c_band_lo_freq = 5150
		self.tunerIfLimits = {"low": 950, "high": 2150}
		self.uni_lnb_cutoff = 11700
		self.last_user_defined_lo_freq = 0 # # Makes values sticky when changing satellite
		self.circular_lnb_lo_freq = 10750

		self.blindscan_Ku_band_start_frequency = ConfigInteger(default=config.blindscan.Ku_band_start_frequency.value, limits=(self.Ku_band_freq_limits["low"], self.Ku_band_freq_limits["high"] - 1))
		self.blindscan_Ku_band_stop_frequency = ConfigInteger(default=config.blindscan.Ku_band_stop_frequency.value, limits=(self.Ku_band_freq_limits["low"] + 1, self.Ku_band_freq_limits["high"]))
		self.blindscan_C_band_start_frequency = ConfigInteger(default=config.blindscan.C_band_start_frequency.value, limits=(self.c_band_freq_limits["low"], self.c_band_freq_limits["high"] - 1))
		self.blindscan_C_band_stop_frequency = ConfigInteger(default=config.blindscan.C_band_stop_frequency.value, limits=(self.c_band_freq_limits["low"] + 1, self.c_band_freq_limits["high"]))
		self.blindscan_C_band_5750_start_frequency = ConfigInteger(default=config.blindscan.C_band_5750_start_frequency.value, limits=(self.c_band_5750_freq_limits["low"], self.c_band_5750_freq_limits["high"] - 1))
		self.blindscan_C_band_5750_stop_frequency = ConfigInteger(default=config.blindscan.C_band_5750_stop_frequency.value, limits=(self.c_band_5750_freq_limits["low"] + 1, self.c_band_5750_freq_limits["high"]))
		self.blindscan_C_band_bandstack_start_frequency = ConfigInteger(default=config.blindscan.C_band_bandstack_start_frequency.value, limits=(self.c_band_bandstack_freq_limits["low"], self.c_band_bandstack_freq_limits["high"] - 1))
		self.blindscan_C_band_bandstack_stop_frequency = ConfigInteger(default=config.blindscan.C_band_bandstack_stop_frequency.value, limits=(self.c_band_bandstack_freq_limits["low"] + 1, self.c_band_bandstack_freq_limits["high"]))
##############

		# collect all nims which are *not* set to "nothing"
		nim_list = []
		for n in nimmanager.nim_slots:
			if not n.isCompatible("DVB-S"):
				continue
			if hasattr(n, 'isFBCLink') and n.isFBCLink():
				continue
			if n.description in _unsupportedNims: # DVB-S NIMs without blindscan hardware or software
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
#		self.scan_nims = ConfigSelection(choices=nim_list)

		_valid_nim_ids = [x[0] for x in nim_list]
		_default_nim = str(self.getCurrentTuner) if (
			self.getCurrentTuner is not None and
			str(self.getCurrentTuner) in _valid_nim_ids
		) else (_valid_nim_ids[0] if _valid_nim_ids else "")
		self.scan_nims = ConfigSelection(choices=nim_list, default=_default_nim)

		self.scan_satselection = []
		for slot in nimmanager.nim_slots:
			if slot.canBeCompatible("DVB-S"):
				default_sat_pos = defaultSat["orbpos"]
				if self.getCurrentTuner is not None and slot.slot != self.getCurrentTuner:
					try:
						_nim_cfg = getattr(config.blindscan.last_nim_orbpos,
						                   "nim%d" % slot.slot, None)
						if _nim_cfg is not None and _nim_cfg.value != 0:
							# Use the last orbital position saved for this specific NIM slot
							default_sat_pos = _nim_cfg.value
						elif len(nimmanager.getRotorSatListForNim(slot.slot)) and Lastrotorposition is not None and config.misc.lastrotorposition.value != 9999:
							# Rotor tuner fallback: use last rotor position
							default_sat_pos = config.misc.lastrotorposition.value
						elif self.satList[slot.slot]:
							# Last resort: use first configured satellite for this slot
							default_sat_pos = self.satList[slot.slot][0][0]
					except Exception as e:
						print("[Blindscan][createConfig] error resolving default sat for slot %d: %s" % (slot.slot, str(e)))
						if len(nimmanager.getRotorSatListForNim(slot.slot)) and Lastrotorposition is not None and config.misc.lastrotorposition.value != 9999:
							default_sat_pos = config.misc.lastrotorposition.value
				self.scan_satselection.append(getConfigSatlist(default_sat_pos, self.satList[slot.slot]))

	def getSelectedSatIndex(self, v):
		index = 0
		none_cnt = 0
		for n in self.satList:
			if self.satList[index] is None:
				none_cnt = none_cnt + 1
			if index == int(v):
				return (index - none_cnt)
			index = index + 1
		return -1

	def createSetup(self, first_start=False):
		self.list = []
		if self.scan_nims == []:
			return
		index_to_scan = int(self.scan_nims.value)
		print("[Blindscan][createSetup] ID: ", index_to_scan)

		warning_text = ""
		nim = nimmanager.nim_slots[index_to_scan]
		nimname = nim.friendly_full_description
		if BOX_MODEL.startswith('xtrend') or BOX_MODEL.startswith('vu'):
			warning_text = _("\nWARNING! Blind scan may make the tuner malfunction on a VU+ and ET receiver. A reboot afterwards may be required to return to proper tuner function.")
			if BOX_MODEL.startswith('vu') and "AVL6222" in nimname:
				warning_text = _("\nSecond slot dual tuner may not be supported blind scan.")

		self.tunerEntry = getConfigListEntry(_("Tuner"), self.scan_nims, (_('Select a tuner that is configured for the satellite you wish to search') + tunerChipsHelp(index_to_scan) + warning_text))
		self.list.append(self.tunerEntry)
		config.blindscan.motor_start = ConfigYesNo(default=False)
		config.blindscan.motor_start.value = False
		self.satelliteEntry = None
		self.onlyUnknownTpsEntry = None
		self.userDefinedLnbInversionEntry = None

		if nim.canBeCompatible("DVB-S"):
			if self.isRotorSatSelected():
				self.satelliteEntry = getConfigListEntry(_('Satellite'), self.scan_satselection[self.getSelectedSatIndex(index_to_scan)], _('Select the satellite you wish to search \n (Start Dish Motor After Changing Satellite)'))
			else:
				self.satelliteEntry = getConfigListEntry(_('Satellite'), self.scan_satselection[self.getSelectedSatIndex(index_to_scan)], _('Select the satellite you wish to search '))
			self.list.append(self.satelliteEntry)

			if not self.SatBandCheck():
				self["config"].list = self.list
				self["config"].l.setList(self.list)
				self["key_green"].setText("")
				self["key_blue"].setText("")
				self["actions2"].setEnabled(False)
				self["introduction"].setText(_("LNB of current satellite not compatible with plugin"))
				return
			else:
				self["introduction"].setText(_("Press Green/OK to start the scan"))

			if self.isRotorSatSelected():
				self.dishMotorEntry = getConfigListEntry(_("Start Dish Motor"), config.blindscan.motor_start, _('Set "Start Dish Motor" to "Yes" if you have changed the satellite position in this menu and wait until motor stops before starting Blindscan. ("Start Dish Motor" defaults to "No" after Dish Move Starts.)'))
				self.list.append(self.dishMotorEntry)                
			self.searchtypeEntry = getConfigListEntry(_("Search type"), config.blindscan.search_type, _('"channel scan" searches for channels and saves them to your receiver; "transponder scan" does a transponder search and displays the results allowing user to select some or all transponder. Both options save the results in satellites.xml format under /tmp'))
			self.list.append(self.searchtypeEntry)
			if self.is_c_band_scan:
				self.list.append(getConfigListEntry(_("Scan start frequency"), self.blindscan_C_band_start_frequency, _('Frequency values must be between %d MHz and %d MHz (C-band)') % (self.c_band_freq_limits["low"], self.c_band_freq_limits["high"] - 1)))
				self.list.append(getConfigListEntry(_("Scan stop frequency"), self.blindscan_C_band_stop_frequency, _('Frequency values must be between %d MHz and %d MHz (C-band)') % (self.c_band_freq_limits["low"] + 1, self.c_band_freq_limits["high"])))
			elif self.is_c_band_5750_scan:
				self.list.append(getConfigListEntry(_("Scan start frequency"), self.blindscan_C_band_5750_start_frequency, _('Frequency values must be between %d MHz and %d MHz (C-band)') % (self.c_band_5750_freq_limits["low"], self.c_band_5750_freq_limits["high"] - 1)))
				self.list.append(getConfigListEntry(_("Scan stop frequency"), self.blindscan_C_band_5750_stop_frequency, _('Frequency values must be between %d MHz and %d MHz (C-band)') % (self.c_band_5750_freq_limits["low"] + 1, self.c_band_5750_freq_limits["high"])))
			elif self.is_c_band_bandstack_scan:
				self.list.append(getConfigListEntry(_("Scan start frequency"), self.blindscan_C_band_bandstack_start_frequency, _('Frequency values must be between %d MHz and %d MHz (C-band)') % (self.c_band_bandstack_freq_limits["low"], self.c_band_bandstack_freq_limits["high"] - 1)))
				self.list.append(getConfigListEntry(_("Scan stop frequency"), self.blindscan_C_band_bandstack_stop_frequency, _('Frequency values must be between %d MHz and %d MHz (C-band)') % (self.c_band_bandstack_freq_limits["low"] + 1, self.c_band_bandstack_freq_limits["high"])))
			elif self.is_Ku_band_scan:
				self.list.append(getConfigListEntry(_("Scan start frequency"), self.blindscan_Ku_band_start_frequency, _('Frequency values must be between %d MHz and %d MHz') % (self.Ku_band_freq_limits["low"], self.Ku_band_freq_limits["high"] - 1)))
				self.list.append(getConfigListEntry(_("Scan stop frequency"), self.blindscan_Ku_band_stop_frequency, _('Frequency values must be between %d MHz and %d MHz') % (self.Ku_band_freq_limits["low"] + 1, self.Ku_band_freq_limits["high"])))
			elif self.user_defined_lnb_scan:
				self.userDefinedLnbInversionEntry = getConfigListEntry(_("LNB inversion"), config.blindscan.user_defined_lnb_inversion, _('CAUTION: Only select "inverted" if you are using an inverted LNB (i.e. an LNB where the local oscillator frequency is greater than the scan frequency). Default is "normal". Only change this if you understand why you are doing it.'))
				self.list.append(self.userDefinedLnbInversionEntry)
				if self.last_user_defined_lo_freq != self.user_defined_lnb_lo_freq: # only recreate user defined config if user defined local oscillator changed frequency when moving to another user defined LNB
					self.last_user_defined_lo_freq = self.user_defined_lnb_lo_freq
					
					# Initialize with saved values if available
					if config.blindscan.user_defined_lnb_inverted_start_freq.value > 0:
						default_inverted_start = config.blindscan.user_defined_lnb_inverted_start_freq.value
					else:
						default_inverted_start = self.user_defined_lnb_lo_freq - self.tunerIfLimits["high"]
					
					if config.blindscan.user_defined_lnb_inverted_stop_freq.value > 0:
						default_inverted_stop = config.blindscan.user_defined_lnb_inverted_stop_freq.value
					else:
						default_inverted_stop = self.user_defined_lnb_lo_freq - self.tunerIfLimits["low"]
					
					if config.blindscan.user_defined_lnb_start_freq.value > 0:
						default_start = config.blindscan.user_defined_lnb_start_freq.value
					else:
						default_start = self.user_defined_lnb_lo_freq + self.tunerIfLimits["low"]
					
					if config.blindscan.user_defined_lnb_stop_freq.value > 0:
						default_stop = config.blindscan.user_defined_lnb_stop_freq.value
					else:
						default_stop = self.user_defined_lnb_lo_freq + self.tunerIfLimits["high"]
					
					self.blindscan_user_defined_lnb_inverted_start_frequency = ConfigInteger(default=default_inverted_start, limits=(self.user_defined_lnb_lo_freq - self.tunerIfLimits["high"], self.user_defined_lnb_lo_freq - self.tunerIfLimits["low"] - 1))
					self.blindscan_user_defined_lnb_inverted_stop_frequency = ConfigInteger(default=default_inverted_stop, limits=(self.user_defined_lnb_lo_freq - self.tunerIfLimits["high"] + 1, self.user_defined_lnb_lo_freq - self.tunerIfLimits["low"]))
					self.blindscan_user_defined_lnb_start_frequency = ConfigInteger(default=default_start, limits=(self.user_defined_lnb_lo_freq + self.tunerIfLimits["low"], self.user_defined_lnb_lo_freq + self.tunerIfLimits["high"] - 1))
					self.blindscan_user_defined_lnb_stop_frequency = ConfigInteger(default=default_stop, limits=(self.user_defined_lnb_lo_freq + self.tunerIfLimits["low"] + 1, self.user_defined_lnb_lo_freq + self.tunerIfLimits["high"]))
					
				if config.blindscan.user_defined_lnb_inversion.value:
					self.list.append(getConfigListEntry(_("Scan start frequency"), self.blindscan_user_defined_lnb_inverted_start_frequency, _('Frequency values must be between %d MHz and %d MHz') % (self.user_defined_lnb_lo_freq - self.tunerIfLimits["high"], self.user_defined_lnb_lo_freq - self.tunerIfLimits["low"] - 1)))
					self.list.append(getConfigListEntry(_("Scan stop frequency"), self.blindscan_user_defined_lnb_inverted_stop_frequency, _('Frequency values must be between %d MHz and %d MHz') % (self.user_defined_lnb_lo_freq - self.tunerIfLimits["high"] + 1, self.user_defined_lnb_lo_freq - self.tunerIfLimits["low"])))
				else: # Normal LNB, not inverted
					self.list.append(getConfigListEntry(_('Scan start frequency'), self.blindscan_user_defined_lnb_start_frequency, _('Frequency values must be between %d MHz and %d MHz') % (self.user_defined_lnb_lo_freq + self.tunerIfLimits["low"], self.user_defined_lnb_lo_freq + self.tunerIfLimits["high"] - 1)))
					self.list.append(getConfigListEntry(_('Scan stop frequency'), self.blindscan_user_defined_lnb_stop_frequency, _('Frequency values must be between %d MHz and %d MHz') % (self.user_defined_lnb_lo_freq + self.tunerIfLimits["low"] + 1, self.user_defined_lnb_lo_freq + self.tunerIfLimits["high"])))

			if nim.description == 'TBS-5925':
				self.list.append(getConfigListEntry(_("Scan Step in MHz(TBS5925)"), config.blindscan.step_mhz_tbs5925, _('Smaller steps takes longer but scan is more thorough')))
			self.list.append(getConfigListEntry(_("Polarisation"), config.blindscan.polarization, _('The suggested polarisation for this satellite is "%s"') % (self.suggestedPolarisation)))
			# TNAP: on hardware that supports it, 0 hands the symbol rate floor to
			# the driver, which is the only way to reach carriers below 1 MS/s.
			# The two entries that follow are meaningless at any other setting, so
			# they only appear when it is selected rather than sitting in the list
			# looking configurable.
			if supportsLowSymbolRate():
				start_symbol_help = _('Symbol rate values are in megasymbols; enter a value between 1 and 44, or 0 to search for low symbol rate carriers below 1 MS/s.')
			else:
				start_symbol_help = _('Symbol rate values are in megasymbols; enter a value between 1 and 44')
			self.startSymbolEntry = getConfigListEntry(_("Scan start symbolrate"), config.blindscan.start_symbol, start_symbol_help)
			self.list.append(self.startSymbolEntry)
			self._lowSrShown = self.lowSrEntriesWanted()
			if self._lowSrShown:
				self.list.append(getConfigListEntry(_("Low symbol rate floor (kS/s)"), config.blindscan.min_symrate_ksps, _('The narrowest carrier the driver will look for. Set this below the narrowest carrier you expect, not just under it: a 360 kS/s carrier can be missed entirely at a floor of 300 and found at 200. Lower values make the scan considerably slower.')))
				if hasLowSrLockTimeout():
					self.list.append(getConfigListEntry(_("Low symbol rate lock timeout (s)"), config.blindscan.low_sr_lock_seconds, _('How long to wait for a carrier below 1 MS/s to lock. These take far longer than normal transponders - 20 seconds is common and a minute happens. Too low and the transponder is found but never scanned; too high and unlockable ghosts slow the whole scan.')))
			self.list.append(getConfigListEntry(_("Scan stop symbolrate"), config.blindscan.stop_symbol, _('Symbol rate values are in megasymbols; enter a value between 2 and 45')))
			if self.silabsCapable(nim.description):
				self.silabsEngineEntry = getConfigListEntry(_("Spectrum scan engine"), config.blindscan.silabs_engine, _('"yes" scans with the TNAP tuner engine: it finds carriers from 100 kS/s upward with exact frequencies and shows the satellite spectrum (MENU key). "no" uses the manufacturer scan tool.'))
				self.list.append(self.silabsEngineEntry)
				if config.blindscan.silabs_engine.value:
					self.spectrumAssistEntry = getConfigListEntry(_("Spectrum assist"), config.blindscan.spectrum_assist, _('After the scan, measure the spectrum and try every peak where no transponder was found. Finds more weak or unusual carriers; the scan takes several minutes longer.'))
					self.list.append(self.spectrumAssistEntry)
					if not config.blindscan.spectrum_assist.value and config.blindscan.start_symbol.value >= 1:
						self.list.append(getConfigListEntry(_("Quick feed search"), config.blindscan.quick_feeds, _('Measure the spectrum first and search only where it shows a signal. Much faster than sweeping the whole range; meant for finding feeds. Applies to scans that start at 1 MS/s or higher.')))
			self.list.append(getConfigListEntry(_("Clear before scan"), config.blindscan.clearallservices, _('If you select "yes" all channels on the satellite being search will be deleted before starting the current search, yes (keep feeds) means the same but hold all feed services/transponders.')))
			self.list.append(getConfigListEntry(_("Only free scan"), config.blindscan.onlyFTA, _('If you select "yes" the scan will only save channels that are not encrypted; "no" will find encrypted and non-encrypted channels.')))
			self.onlyUnknownTpsEntry = getConfigListEntry(_("Only scan unknown transponders"), config.blindscan.dont_scan_known_tps, _('If you select "yes" the scan will only search transponders not listed in satellites.xml'))
			self.list.append(self.onlyUnknownTpsEntry)
			self.list.append(getConfigListEntry(_("Don't scan lamedb transponders"), config.blindscan.lamedb,_('If you select "yes" the scan will only search transponders not listed in lamedb channel file')))
			self.list.append(getConfigListEntry(_("Filter out adjacent satellites"), config.blindscan.filter_off_adjacent_satellites, _('When a neighbouring satellite is very strong this avoids searching transponders known to be coming from the neighbouring satellite.')))
			# TNAP: menu entry disabled, feature forced off via config default (see bsconfig.py). Keep code intact to re-enable later.
			# self.list.append(getConfigListEntry(_("Verify satellite position after scan"), config.blindscan.verify_orbital_position, _('After the blind scan the strongest found transponders are tuned and the NIT broadcast by the satellite is read to confirm the dish really is pointing at the selected satellite. Recommended for motorised dishes, as DiSEqC rotors give no position feedback.')))
			if BOX_MODEL.startswith("edision"):
				self.list.append(getConfigListEntry(_("Scan MIS transponders"), config.blindscan.scan_mis, _('If you select "no" the scan will skip transponders that use Multiple Input Stream technology, which speeds up scanning in regions where these are not used.')))
			self["config"].list = self.list
			self["config"].l.setList(self.list)
			self["key_green"].setText(_("Scan"))
			self["actions2"].setEnabled(True)



	def newConfig(self):
		self.signaltp4 = 0
		cur = self["config"].getCurrent()
		print("[Blindscan][newConfig] cur is", cur)
		if config.blindscan.motor_start.value == True:
			self.createSetup()
			# The user explicitly asked to move the dish. This is the only point
			# (besides starting the scan) where it is acceptable to grab the
			# frontend and stop the running service. startDishMovingIfRotorSat()
			# allocates the tuner, tunes the target sat's reference transponder
			# (which sends the rotor DiSEqC goto) and sets orb_pos/orb_pos_now.
			if not self.startDishMovingIfRotorSat():
				print("[Blindscan][newConfig] startDishMovingIfRotorSat() returned False - no dish move / no tune issued")
		if cur and (cur == self.tunerEntry or cur == self.satelliteEntry or cur == self.onlyUnknownTpsEntry or cur == self.userDefinedLnbInversionEntry or cur == getattr(self, "startSymbolEntry", None) or cur == getattr(self, "silabsEngineEntry", None) or cur == getattr(self, "spectrumAssistEntry", None) or config.blindscan.motor_start.value == True):
			self.createSetup()
		self.setBlueText()
		self.setSpectrumText()
		config.blindscan.motor_start.value = False
		self.getSignalLock()

	# TNAP: "Scan start symbolrate" is a number field, so it is edited with the
	# digit keys, and digit entry never reaches keyLeft()/keyRight() - the only
	# places that rebuilt the list. Typing 0 therefore did not show the "Low
	# symbol rate floor / lock timeout" entries until the screen was reopened.
	# A config notifier catches every change, however it was made, and rebuilds
	# the list only when the low symbol rate entries actually need to appear or
	# disappear. The rebuild is deferred with an eTimer so it runs after the key
	# handler that changed the value has returned, on the enigma2 main thread.

	def lowSrEntriesWanted(self):
		# The floor + timeout entries only mean something on hardware that can be
		# told an explicit kS/s floor. The Vu+ vendor binary cannot (start-rate 0
		# only), so it offers the 0 option without these inert controls.
		return lowSrFloorConfigurable() and config.blindscan.start_symbol.value == 0

	def startSymbolChanged(self, configElement=None):
		if getattr(self, "_lowSrShown", None) is None:
			return  # list not built yet
		if self.lowSrEntriesWanted() != self._lowSrShown:
			self.lowSrRefreshTimer.start(10, True)

	def lowSrRefresh(self):
		if self.lowSrEntriesWanted() == getattr(self, "_lowSrShown", None):
			return
		self.createSetup()
		# keep the cursor on "Scan start symbolrate" so editing can continue
		for index, entry in enumerate(self["config"].list):
			if len(entry) > 1 and entry[1] is config.blindscan.start_symbol:
				try:
					self["config"].setCurrentIndex(index)
				except Exception:
					try:
						self["config"].instance.moveSelectionTo(index)
					except Exception:
						pass
				break
		self.setBlueText()
		self.setSpectrumText()

	def removeStartSymbolNotifier(self):
		try:
			self.lowSrRefreshTimer.stop()
		except Exception:
			pass
		try:
			config.blindscan.start_symbol.removeNotifier(self.startSymbolChanged)
		except Exception:
			pass

	def saveFrequencyValues(self):
		# Save the current frequency values to the config
		config.blindscan.Ku_band_start_frequency.value = self.blindscan_Ku_band_start_frequency.value
		config.blindscan.Ku_band_stop_frequency.value = self.blindscan_Ku_band_stop_frequency.value
		config.blindscan.C_band_start_frequency.value = self.blindscan_C_band_start_frequency.value
		config.blindscan.C_band_stop_frequency.value = self.blindscan_C_band_stop_frequency.value
		config.blindscan.C_band_5750_start_frequency.value = self.blindscan_C_band_5750_start_frequency.value
		config.blindscan.C_band_5750_stop_frequency.value = self.blindscan_C_band_5750_stop_frequency.value
		config.blindscan.C_band_bandstack_start_frequency.value = self.blindscan_C_band_bandstack_start_frequency.value
		config.blindscan.C_band_bandstack_stop_frequency.value = self.blindscan_C_band_bandstack_stop_frequency.value

		# For user defined LNB, check if we need to save those values
		if self.user_defined_lnb_scan:
			if config.blindscan.user_defined_lnb_inversion.value:
				config.blindscan.user_defined_lnb_inverted_start_freq.value = self.blindscan_user_defined_lnb_inverted_start_frequency.value
				config.blindscan.user_defined_lnb_inverted_stop_freq.value = self.blindscan_user_defined_lnb_inverted_stop_frequency.value
			else:
				config.blindscan.user_defined_lnb_start_freq.value = self.blindscan_user_defined_lnb_start_frequency.value
				config.blindscan.user_defined_lnb_stop_freq.value = self.blindscan_user_defined_lnb_stop_frequency.value
		
		# Save all the config changes
		config.blindscan.save()


	# newConfig() used to run on a threading.Timer. That put createSetup(),
	# the dish-move tune and getSignalLock() on a second Python thread: GUI and
	# eDVB calls from outside the main loop, plus one more thread per key press.
	# The 50 ms deferral (let ConfigListScreen finish with the key first) is
	# kept, on the enigma2 main thread.
	def scheduleNewConfig(self):
		if getattr(self, "newConfigTimer", None) is None:
			self.newConfigTimer = eTimer()
			self.newConfigTimer.callback.append(self.newConfig)
		self.newConfigTimer.start(50, True)

	def keyLeft(self):
		ConfigListScreen.keyLeft(self)
		self.scheduleNewConfig()

	def keyRight(self):
		ConfigListScreen.keyRight(self)
		self.scheduleNewConfig()

	def saveConfig(self):
		for x in self["config"].list:
			x[1].save()

	def keyCancel(self):
		self.signaltp4 = 0
		self.stopSignalLock()
		if getattr(self, "newConfigTimer", None) is not None:
			self.newConfigTimer.stop()
		self.saveConfig()
		self.saveFrequencyValues()
		if self.clockTimer:
			self.clockTimer.stop()
		if hasattr(self, 'stepTimer') and self.stepTimer:
			self.stepTimer.stop()
		self.bsTimer.stop()
		self.statusTimer.stop()
		if self.position_identifier is not None:
			self.position_identifier.cancel()
			self.position_identifier = None
		if self.verify_screen is not None:
			screen = self.verify_screen
			self.verify_screen = None
			self.verify_aborted = True
			self.scan_completed_done = True
			try:
				screen.close()
			except Exception:
				pass
		self.releaseFrontend()
		self.session.nav.playService(self.session.postScanService)
		self.close(False)

	def forceMemoryCleanup(self):
		# Force Python garbage collection
		import gc
		import os
		
		# Log memory before cleanup
		try:
			with open('/proc/meminfo', 'r') as f:
				meminfo_before = f.read()
			cached_before = 0
			for line in meminfo_before.split('\n'):
				if line.startswith('Cached:'):
					cached_before = int(line.split()[1])
					break
			
			print("[Blindscan][MemoryCleanup] Before cleanup - Cached: %d kB" % cached_before)
		except:
			print("[Blindscan][MemoryCleanup] Failed to read memory info before cleanup")
		
		# Clear any large lists
		if hasattr(self, 'tmp_tplist'):
			self.tmp_tplist = None
		if hasattr(self, 'total_list'):
			self.total_list = None
		if hasattr(self, 'full_data'):
			self.full_data = ""
		
		# Release frontend explicitly
		self.releaseFrontend()

		# One full collection, after the big lists above are dropped (it used to
		# run before, plus a second one in keyGo(): two full passes over a
		# 100 MB heap on the main thread).
		gc.collect()

		# No sync / drop_caches / sleep(1) here any more. All three ran on the
		# main thread with the spinner up, and dropping the page cache frees
		# nothing a scan needs: Cached is reclaimable already (MemAvailable
		# ~186 MB in e2diag) and the kernel would evict it on demand. What it
		# did do is throw out enigma2's own .so/.pyc pages, so the next
		# minute of UI ran on major page faults from flash.
		return 0

	def keyGo(self):
		if not self.scan_nims.value:
			return
		self.signaltp4 = 1
		self.getSignalLock()
		self.saveConfig()
		print("[Blindscan][keyGo] started")
		self.start_time = time()
		# Force memory cleanup before starting
		self.forceMemoryCleanup()
		# Reinitialize necessary lists
		self.tmp_tplist = []
		self.total_list = []
		self.full_data = ""
		self.ident_note = ""
		self.scan_completed_done = False

		tab_pol = {
			eDVBFrontendParametersSatellite.Polarisation_Horizontal: "horizontal",
			eDVBFrontendParametersSatellite.Polarisation_Vertical: "vertical",
			eDVBFrontendParametersSatellite.Polarisation_CircularLeft: "circular left",
			eDVBFrontendParametersSatellite.Polarisation_CircularRight: "circular right",
			eDVBFrontendParametersSatellite.Polarisation_CircularRight + 1: "horizontal and vertical",
			eDVBFrontendParametersSatellite.Polarisation_CircularRight + 2: "circular left and circular right"
		}

		self.tmp_tplist = []
		tmp_pol = []
		tmp_band = []
		idx_selected_sat = int(self.getSelectedSatIndex(self.scan_nims.value))
		tmp_list = [self.satList[int(self.scan_nims.value)][self.scan_satselection[idx_selected_sat].index]]

		if self.is_Ku_band_scan:
			self.checkStartStopValues(self.blindscan_Ku_band_start_frequency, self.blindscan_Ku_band_stop_frequency)
			self.blindscan_start_frequency = self.blindscan_Ku_band_start_frequency.value
			self.blindscan_stop_frequency = self.blindscan_Ku_band_stop_frequency.value
		elif self.is_c_band_scan:
			self.checkStartStopValues(self.blindscan_C_band_start_frequency, self.blindscan_C_band_stop_frequency)
			self.blindscan_start_frequency = self.blindscan_C_band_start_frequency.value
			self.blindscan_stop_frequency = self.blindscan_C_band_stop_frequency.value
		elif self.is_c_band_5750_scan:
			self.checkStartStopValues(self.blindscan_C_band_5750_start_frequency, self.blindscan_C_band_5750_stop_frequency)
			self.blindscan_start_frequency = self.blindscan_C_band_5750_start_frequency.value
			self.blindscan_stop_frequency = self.blindscan_C_band_5750_stop_frequency.value
		elif self.is_c_band_bandstack_scan:
			self.checkStartStopValues(self.blindscan_C_band_bandstack_start_frequency, self.blindscan_C_band_bandstack_stop_frequency)
			self.blindscan_start_frequency = self.blindscan_C_band_bandstack_start_frequency.value
			self.blindscan_stop_frequency = self.blindscan_C_band_bandstack_stop_frequency.value
###################

		elif self.user_defined_lnb_scan:
			if config.blindscan.user_defined_lnb_inversion.value:
				self.checkStartStopValues(self.blindscan_user_defined_lnb_inverted_start_frequency, self.blindscan_user_defined_lnb_inverted_stop_frequency)
				self.blindscan_start_frequency = abs((self.blindscan_user_defined_lnb_inverted_stop_frequency.value - self.user_defined_lnb_lo_freq) * 2) + self.blindscan_user_defined_lnb_inverted_stop_frequency.value - (self.user_defined_lnb_lo_freq - self.universal_lo_freq["low"])
				self.blindscan_stop_frequency = abs((self.blindscan_user_defined_lnb_inverted_start_frequency.value - self.user_defined_lnb_lo_freq) * 2) + self.blindscan_user_defined_lnb_inverted_start_frequency.value - (self.user_defined_lnb_lo_freq - self.universal_lo_freq["low"])
			else:
				self.checkStartStopValues(self.blindscan_user_defined_lnb_start_frequency, self.blindscan_user_defined_lnb_stop_frequency)
				self.blindscan_start_frequency = self.blindscan_user_defined_lnb_start_frequency.value - (self.user_defined_lnb_lo_freq - self.universal_lo_freq["low"])
				self.blindscan_stop_frequency = self.blindscan_user_defined_lnb_stop_frequency.value - (self.user_defined_lnb_lo_freq - self.universal_lo_freq["low"])
		else:
			return

		self.checkStartStopValues(config.blindscan.start_symbol, config.blindscan.stop_symbol)

		if self.user_defined_lnb_scan:
			uni_lnb_cutoff = self.blindscan_stop_frequency
		else:
			uni_lnb_cutoff = self.uni_lnb_cutoff

		if self.blindscan_start_frequency < uni_lnb_cutoff and self.blindscan_stop_frequency > uni_lnb_cutoff:
			tmp_band = ["low", "high"]
		elif self.blindscan_start_frequency < uni_lnb_cutoff:
			tmp_band = ["low"]
		else:
			tmp_band = ["high"]

		if int(config.blindscan.polarization.value) > eDVBFrontendParametersSatellite.Polarisation_CircularRight: # must be searching both polarisations, either V and H, or R and L
			tmp_pol = ["vertical", "horizontal"]
		elif int(config.blindscan.polarization.value) == eDVBFrontendParametersSatellite.Polarisation_CircularRight:
			tmp_pol = ["vertical"]
		elif int(config.blindscan.polarization.value) == eDVBFrontendParametersSatellite.Polarisation_CircularLeft:
			tmp_pol = ["horizontal"]
		else:
			tmp_pol = [tab_pol[int(config.blindscan.polarization.value)]]

		self.doRun(tmp_list, tmp_pol, tmp_band)

	def checkStartStopValues(self, start, stop):
		# swap start and stop values if entered the wrong way round
		if start.value > stop.value:
			start.value, stop.value = (stop.value, start.value)

	def scanCompleted(self):
		# Guard against double invocation from error-recovery paths.
		if self.scan_completed_done:
			verifyDebug("scanCompleted called twice, ignoring")
			return
		self.scan_completed_done = True
		self.releaseFrontend()
		blindscanStateList = []
		for p in self.tmp_tplist:
			print("[Blindscan][scanCompleted] data: [%d][%d][%d][%d][%d][%d][%d][%d][%d][%d]" % (p.orbital_position, p.polarisation, p.frequency, p.symbol_rate, p.system, p.inversion, p.pilot, p.fec, p.modulation, p.modulation))

			pol = {p.Polarisation_Horizontal: "H",
				p.Polarisation_CircularRight: "R",
				p.Polarisation_CircularLeft: "L",
				p.Polarisation_Vertical: "V"}
			fec = {p.FEC_Auto: "Auto",
				p.FEC_1_2: "1/2",
				p.FEC_2_3: "2/3",
				p.FEC_3_4: "3/4",
				p.FEC_4_5: "4/5",
				p.FEC_5_6: "5/6",
				p.FEC_7_8: "7/8",
				p.FEC_8_9: "8/9",
				p.FEC_3_5: "3/5",
				p.FEC_9_10: "9/10",
				p.FEC_None: "None"}
			sys = {p.System_DVB_S: "DVB-S",
				p.System_DVB_S2: "DVB-S2"}
			qam = {p.Modulation_QPSK: "QPSK",
				p.Modulation_8PSK: "8PSK",
				p.Modulation_16APSK: "16APSK",
				p.Modulation_32APSK: "32APSK"}
			s2x_system, s2x_fec, s2x_modulation = bsconfig.s2xNames(p)
			sys.update(s2x_system)
			fec.update(s2x_fec)
			qam.update(s2x_modulation)
			sysname = "DVB-S2X" if self.isS2X(p) else sys.get(p.system, "")
			tp_str = "%s%s %d FEC %s %s %s" % (bsconfig.freqMHz(p.frequency), pol.get(p.polarisation, ""), p.symbol_rate // 1000, fec.get(p.fec, ""), sysname, qam.get(p.modulation, ""))
			if p.is_id > eDVBFrontendParametersSatellite.No_Stream_Id_Filter:
				tp_str += " MIS %d" % p.is_id
			if p.pls_code > 0:
				tp_str += " PLS Gold %d" % p.pls_code
			if hasattr(p, "t2mi_plp_id") and p.t2mi_plp_id > eDVBFrontendParametersSatellite.No_T2MI_PLP_Id:
				tp_str += " T2MI %d" % p.t2mi_plp_id
			if hasattr(p, "t2mi_pid") and hasattr(p, "t2mi_plp_id") and p.t2mi_plp_id > eDVBFrontendParametersSatellite.No_T2MI_PLP_Id:
				tp_str += " PID %d" % p.t2mi_pid
			blindscanStateList.append((tp_str, p))

		global start_time1
		global runtime
		start_time1 = self.start_time
		runtime = int(time() - self.start_time)
		self.runtime = runtime
		self.finished = monotonic()  # ServiceScan reports the time until it starts as idle
		xml_location = self.createSatellitesXMLfile(self.tmp_tplist, XML_BLINDSCAN_DIR)
		if config.blindscan.search_type.value == "services": # Do a service scan
			self.startScan(True, self.tmp_tplist)
		else: # Display results
			# tuner_slot: keep the results screen's signal monitor/graph on the
			# tuner that ran the scan (self.feid, set in prepareScanData()).
			self.session.openWithCallback(self.startScan, BlindscanState, _("Search completed\n%d transponders found in %d:%02d minutes.\nDetails saved in: %s") % (len(self.tmp_tplist), self.runtime / 60, self.runtime % 60, xml_location) + self.ident_note, "", blindscanStateList, True, tuner_slot=self.feid, spectrum=self.measuredSpectrum(self.tmp_tplist))

	def startScan(self, *retval):
		if retval[0] == False:
			return
		tuner = nimmanager.nim_slots[self.feid].friendly_full_description
		tlist = retval[1]
		networkid = 0
		flags = 0
		tmp = config.blindscan.clearallservices.value
		if tmp == "no":
			flags |= eComponentScan.scanDontRemoveUnscanned
		elif tmp == "yes":
			flags |= eComponentScan.scanRemoveServices
		elif tmp == "yes_hold_feeds":
			flags |= eComponentScan.scanRemoveServices
			flags |= eComponentScan.scanDontRemoveFeeds
		if config.blindscan.onlyFTA.value:
			flags |= eComponentScan.scanOnlyFree
		if config.blindscan.search_type.value == "transponders":
			self.session.openWithCallback(self.startScanCallback, ServiceScan, [{"transponders": tlist, "feid": self.feid, "flags": flags, "networkid": networkid, "name": BOX_NAME, "blindscan_seconds": self.runtime, "blindscan_finished": self.finished, "tuner": tuner,"freq1": self.start_freq,  "freq2": self.end_freq,  "symbol1": config.blindscan.start_symbol.value,  "symbol2": config.blindscan.stop_symbol.value,"free": config.blindscan.onlyFTA.value }])
		if config.blindscan.search_type.value == "services":
			self.session.openWithCallback(self.startScanCallback, ServiceScan, [{"transponders": tlist, "feid": self.feid, "flags": flags, "networkid": networkid, "name": BOX_NAME, "blindscan_seconds": self.runtime, "blindscan_finished": self.finished, "start1": start_time1, "tuner": tuner,"freq1": self.start_freq,  "freq2": self.end_freq,  "symbol1": config.blindscan.start_symbol.value,  "symbol2": config.blindscan.stop_symbol.value, "free": config.blindscan.onlyFTA.value}])
#self.session.openWithCallback(self.startScanCallback, ServiceScan, 

	# --- Tuner workers: satellite spectrum screen (MENU key) ------------------

	def silabsCapable(self, tunername):
		try:
			from . import bssilabs
			return bssilabs.capable(tunername)
		except Exception as e:
			print("[Blindscan][silabs] tuner worker not usable: %s" % str(e))
			return False

	def spectrumDevice(self, feid):
		"""The worker module that measures the spectrum on this tuner, or None."""
		name = nimmanager.nim_slots[feid].description
		if self.silabsCapable(name):
			from . import candidate_scan
			return candidate_scan
		from . import avl_spectrum
		return avl_spectrum if avl_spectrum.capable(name, feid) else None

	def spectrumTarget(self):
		"""(route, tuner slot, (orbital position, name)) of the selected tuner
		and satellite when the spectrum screen can measure it, else None."""
		try:
			if not self.scan_nims.value or not self.SatBandCheck():
				return None
			feid = int(self.scan_nims.value)
			device = self.spectrumDevice(feid)
			if device is None:
				return None
			from . import bssilabs
			sat = self.satList[feid][self.scan_satselection[int(self.getSelectedSatIndex(feid))].index]
			ignores = getattr(device, "ignores_raised_voltage", None)
			route = bssilabs.find_route(nimmanager.nim_slots, feid, sat[0], bool(ignores and ignores()))
			return (route, feid, sat) if route else None
		except Exception as e:
			print("[Blindscan][silabs] no spectrum for this selection: %s" % str(e))
			return None

	def setSpectrumText(self):
		self["key_menu"].setText(_("MENU: Spectrum") if self.spectrumTarget() else "")

	def spectrumCBandRange(self):
		"""The scan's C-band start and stop frequencies in kHz, which the spectrum
		shows, or None (spectrumview's default range) for other LNBs. The flags are
		those of the SatBandCheck() that spectrumTarget() just ran."""
		for scan, start, stop in (
				(self.is_c_band_scan, self.blindscan_C_band_start_frequency, self.blindscan_C_band_stop_frequency),
				(self.is_c_band_5750_scan, self.blindscan_C_band_5750_start_frequency, self.blindscan_C_band_5750_stop_frequency),
				(self.is_c_band_bandstack_scan, self.blindscan_C_band_bandstack_start_frequency, self.blindscan_C_band_bandstack_stop_frequency)):
			if scan:
				return start.value * 1000, stop.value * 1000
		return None

	def spectrumScanRange(self, route):
		"""(c_band, limits) for band_views(): the scan's start and stop frequencies
		in kHz, as set on this screen for the LNB type SatBandCheck() found.
		c_band is for an inverted LNB, limits for a non-inverted one; None leaves
		spectrumview's default range."""
		def khz(start, stop):
			return start.value * 1000, stop.value * 1000
		inverted = config.blindscan.user_defined_lnb_inversion.value
		if route.c_band_lo:
			c_band = self.spectrumCBandRange()
			if c_band is None and self.user_defined_lnb_scan and inverted and hasattr(self, "blindscan_user_defined_lnb_inverted_start_frequency"):
				c_band = khz(self.blindscan_user_defined_lnb_inverted_start_frequency, self.blindscan_user_defined_lnb_inverted_stop_frequency)
			return c_band, None
		if self.is_Ku_band_scan:
			return None, khz(self.blindscan_Ku_band_start_frequency, self.blindscan_Ku_band_stop_frequency)
		if self.user_defined_lnb_scan and not inverted and hasattr(self, "blindscan_user_defined_lnb_start_frequency"):
			return None, khz(self.blindscan_user_defined_lnb_start_frequency, self.blindscan_user_defined_lnb_stop_frequency)
		return None, None

	def keySpectrum(self):
		target = self.spectrumTarget()
		if not target:
			return
		route, feid, sat = target
		from .spectrumview import SpectrumView, band_views, first_view_order, HORIZONTAL, VERTICAL
		c_band, limits = self.spectrumScanRange(route)
		views = band_views(route.lnb, route.c_band_lo, c_band=c_band, limits=limits)
		if not views:
			return
		# Start on the polarisation and band selected for the scan.
		horizontal = config.blindscan.polarization.value == str(eDVBFrontendParametersSatellite.Polarisation_Horizontal)
		start = min(limits) if limits else 0
		views.sort(key=lambda view: first_view_order(view, HORIZONTAL if horizontal else VERTICAL, start))
		self.feid = feid
		self.session.open(SpectrumView, self, views, sat[1], route, feid, sat[0], self.spectrumDevice(feid))

	def keyYellow(self):
		if bsconfig.XML_FILE and os.path.exists(bsconfig.XML_FILE):
			self.session.open(Console, _(bsconfig.XML_FILE), ["cat %s" % bsconfig.XML_FILE])

	def resetDefaults(self):
		# Reset the simple configuration values directly
		config.blindscan.search_type.value = "transponders"
		config.blindscan.user_defined_lnb_inversion.value = False
		config.blindscan.step_mhz_tbs5925.value = 10
		config.blindscan.polarization.value = str(eDVBFrontendParametersSatellite.Polarisation_CircularRight + 1)
		config.blindscan.start_symbol.value = 1
		config.blindscan.stop_symbol.value = 60
		config.blindscan.clearallservices.value = "no"
		config.blindscan.onlyFTA.value = False
		config.blindscan.lamedb.value = False
		config.blindscan.dont_scan_known_tps.value = False
		config.blindscan.filter_off_adjacent_satellites.value = "0"
		config.blindscan.verify_orbital_position.value = False  # TNAP: feature disabled, see bsconfig.py
		
		# Reset frequency values based on the current scan type
		if self.is_Ku_band_scan:
			self.blindscan_Ku_band_start_frequency.value = self.Ku_band_freq_limits["low"]
			self.blindscan_Ku_band_stop_frequency.value = self.Ku_band_freq_limits["high"]
		elif self.is_c_band_scan:
			self.blindscan_C_band_start_frequency.value = self.c_band_freq_limits["default_low"]
			self.blindscan_C_band_stop_frequency.value = self.c_band_freq_limits["default_high"]
		elif self.is_c_band_5750_scan:
			self.blindscan_C_band_5750_start_frequency.value = self.c_band_5750_freq_limits["default_low"]
			self.blindscan_C_band_5750_stop_frequency.value = self.c_band_5750_freq_limits["default_high"]
		elif self.is_c_band_bandstack_scan:
			self.blindscan_C_band_bandstack_start_frequency.value = self.c_band_5750_freq_limits["default_low"]
			self.blindscan_C_band_bandstack_stop_frequency.value = self.c_band_5750_freq_limits["default_high"]
		
		# Save all configuration settings
		config.blindscan.save()
		
		# Refresh the UI
		self.createSetup()


	def setBlueText(self):
		if not self.SatBandCheck():
			self["key_blue"].setText("")
			return
		
		# Always set blue button text if the satellite band is supported
		self["key_blue"].setText(_("Reset defaults"))
		
		# The logic below is kept for reference but won't affect the button text anymore
		try:
			if self.blindscan_Ku_band_start_frequency.value != self.Ku_band_freq_limits["low"] or \
				self.blindscan_Ku_band_stop_frequency.value != self.Ku_band_freq_limits["high"] or \
				self.blindscan_C_band_start_frequency.value != self.c_band_freq_limits["default_low"] or \
				self.blindscan_C_band_stop_frequency.value != self.c_band_freq_limits["default_high"] or \
				self.blindscan_C_band_5750_start_frequency.value != self.c_band_5750_freq_limits["default_low"] or \
				self.blindscan_C_band_5750_stop_frequency.value != self.c_band_5750_freq_limits["default_high"] or \
				self.blindscan_C_band_bandstack_start_frequency.value != self.c_band_bandstack_freq_limits["default_low"] or \
				self.blindscan_C_band_bandstack_stop_frequency.value != self.c_band_bandstack_freq_limits["default_high"] or \
				self.user_defined_lnb_scan and self.blindscan_user_defined_lnb_start_frequency.value != self.user_defined_lnb_lo_freq + self.tunerIfLimits["low"] or \
				self.user_defined_lnb_scan and self.blindscan_user_defined_lnb_stop_frequency.value != self.user_defined_lnb_lo_freq + self.tunerIfLimits["high"] or \
				self.user_defined_lnb_scan and self.blindscan_user_defined_lnb_inverted_start_frequency.value != self.user_defined_lnb_lo_freq - self.tunerIfLimits["high"] or \
				self.user_defined_lnb_scan and self.blindscan_user_defined_lnb_inverted_stop_frequency.value != self.user_defined_lnb_lo_freq - self.tunerIfLimits["low"]:
				# We're now always showing the Reset defaults text regardless of this check
				pass
		except:
			pass  # Keep the default text even if there's an error

	def SatBandCheck(self):
		# search for LNB type in Universal, C band, or user defined.
		if not self.scan_nims.value:
			# No usable DVB-S tuner (none configured, or all set to "nothing"):
			# the Tuner entry is empty and int('') would raise ValueError.
			return False
		cur_orb_pos = self.getOrbPos()
		self.is_c_band_scan = False
		self.is_c_band_5750_scan = False
		self.is_c_band_bandstack_scan = False
		self.is_Ku_band_scan = False
		self.user_defined_lnb_scan = False
		self.user_defined_lnb_lo_freq = 0
		self.suggestedPolarisation = _("vertical and horizontal")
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
			print("[Blindscan][isLNB] LNB type: ", lof)
			if lof == "universal_lnb":
				self.is_Ku_band_scan = True
				return True
			elif lof == "c_band":
				self.is_c_band_scan = True
				return True
			elif lof == "c_band_5750":
				self.is_c_band_5750_scan = True
				return True
			elif lof == "c_band_bandstack":
				self.is_c_band_bandstack_scan = True
				return True
			elif lof == "user_defined" and currLnb.lofl.value == currLnb.lofh.value and currLnb.lofl.value > 5000 and currLnb.lofl.value < 30000:
				if currLnb.lofl.value == self.circular_lnb_lo_freq and currLnb.lofh.value == self.circular_lnb_lo_freq and cur_orb_pos in (360, 560): # "circular_lnb" legacy support hack. For people using a "circular" LNB but that have their tuner set up as "user defined".
					self.user_defined_lnb_lo_freq = self.circular_lnb_lo_freq
					self.suggestedPolarisation = _("circular left/right")
				else: # normal "user_defined"
					self.user_defined_lnb_lo_freq = currLnb.lofl.value
				self.user_defined_lnb_scan = True
				print("[Blindscan][SatBandCheck] user defined local oscillator frequency: %d" % self.user_defined_lnb_lo_freq)
				return True
			elif lof == "circular_lnb": # lnb for use at positions 360 and 560
				self.user_defined_lnb_lo_freq = self.circular_lnb_lo_freq
				self.user_defined_lnb_scan = True
				self.suggestedPolarisation = _("vertical and horizontal")
				return True
			return False # LNB type not supported by this plugin
		elif nimconfig.configMode.getValue() == "simple" and nimconfig.diseqcMode.value == "single" and cur_orb_pos in (360, 560) and nimconfig.simpleDiSEqCSetCircularLNB.value:
			self.user_defined_lnb_lo_freq = self.circular_lnb_lo_freq
			self.user_defined_lnb_scan = True
			self.suggestedPolarisation = _("circular left/right")
			return True
		elif nimconfig.configMode.getValue() == "simple":
			self.is_Ku_band_scan = True
			return True
		return False # LNB type not supported by this plugin

	def getOrbPos(self):
		orb = 0
		try:
			idx_selected_sat = int(self.getSelectedSatIndex(self.scan_nims.value))
			tmp_list = [self.satList[int(self.scan_nims.value)][self.scan_satselection[idx_selected_sat].index]]
			orb = tmp_list[0][0]
		except:
			orb = -9999
			print("[Blind scan][getOrbPos] error parsing orb")
		return orb

	def startScanCallback(self, answer=True):
		self.releaseFrontend()
		self.saveFrequencyValues()  
		if answer:
			print("######---1903--Blindscan--startScanCallback -- Answered")
			self.session.nav.playService(self.session.postScanService)
			self.close(True)


	def isRotorSatSelected(self):
		# Pure predicate: report whether the currently selected satellite is a
		# rotor (motorized) satellite with usable transponders, WITHOUT touching
		# the frontend. Used by createSetup() to decide which config entries to
		# show. It must not allocate the tuner, stop the running service, or move
		# the dish - those side effects only belong to an explicit, user-initiated
		# dish move (see startDishMovingIfRotorSat / newConfig).
		try:
			orb_pos = self.getOrbPos()
			feid = int(self.scan_nims.value)
			rotorSatsForNim = nimmanager.getRotorSatListForNim(feid)
			if len(rotorSatsForNim) < 1:
				return False
			if not any(sat[0] == orb_pos for sat in rotorSatsForNim):
				return False
			# NOTE: deliberately no "does satellites.xml list a transponder for
			# this position" check here. The dish move uses a synthetic
			# activation carrier (see buildActivationTransponder), so an empty
			# or wrong-band <sat> entry must not hide the "Start Dish Motor"
			# entry - that is precisely the case where the user needs it.
			return True
		except Exception as e:
			print("[Blindscan][isRotorSatSelected] error: %s" % str(e))
			return False

	def startDishMovingIfRotorSat(self):
		orb_pos = self.getOrbPos()
		self.orb_pos = 0
		self.feid = int(self.scan_nims.value)
		rotorSatsForNim = nimmanager.getRotorSatListForNim(self.feid)
		if len(rotorSatsForNim) < 1:
			self.releaseFrontend() # stop dish if moving due to previous call
			return False
		rotorSat = False
		for sat in rotorSatsForNim:
			if sat[0] == orb_pos:
				rotorSat = True
				break
		if not rotorSat:
			self.releaseFrontend() # stop dish if moving due to previous call
			return False
		# Previously this tuned nimmanager.getTransponders(orb_pos)[0] and bailed
		# out entirely when satellites.xml had no transponders for the position.
		# Both behaviours stopped the dish from moving:
		#   - empty <sat> entry      -> returned False, no tune, no DiSEqC
		#   - Ku entry, C-band LNB   -> canTune() in sec.cpp scored the LNB 0
		#                               (IF out of fe_info.frequency_min/max),
		#                               prepare() returned -1, tune() aborted
		#                               before emitting any DiSEqC bytes
		# Use the same synthetic, band-correct activation carrier the scan
		# itself uses in prepareScanData(). SatBandCheck() resolves the LNB
		# type from the tuner config, so this is always in range and the move
		# no longer depends on satellites.xml content at all.
		self.SatBandCheck()
		transponder = self.buildActivationTransponder(orb_pos)
		if not self.prepareFrontend():
			print("[Blindscan][startDishMovingIfRotorSat] self.prepareFrontend() failed")
			return False
		self.orb_pos = orb_pos
		# Issue the reference-transponder tune HERE, immediately after the
		# frontend was prepared - this is what actually starts the rotor
		# move (eDVBFrontend's SEC sequence sends the DiSEqC goto) and
		# parks the demod searching the target sat's first TP. This tune
		# used to live in newConfig() while this function built the same
		# transponder and never used it; consolidated so there is exactly
		# ONE dish-move tune path, fully instrumented for the "no carrier
		# search after a completed scan" investigation.
		idx_selected_sat = int(self.getSelectedSatIndex(self.scan_nims.value))
		tmp_list = [self.satList[int(self.scan_nims.value)][self.scan_satselection[idx_selected_sat].index]]
		self.orb_pos_now = (3600 - tmp_list[0][0]) / 10
		print("[Blindscan][startDishMovingIfRotorSat] frontend=%r tuner=%r feid=%d" % (self.frontend, self.tuner, self.feid))
		print("[Blindscan][startDishMovingIfRotorSat] tuning ref TP freq=%d sr=%d pol=%d orb_pos=%d" % (transponder[0], transponder[1], transponder[2], orb_pos))
		self.tuner.tune(transponder)
		print("[Blindscan][startDishMovingIfRotorSat] tune() issued, rotor moving=%s" % self.getRotorMovingState())
		if Lastrotorposition is not None and config.misc.lastrotorposition.value != 9999:
			self.statusTimer.stop()
			self.startStatusTimer()
		return True

	# getSignalLock() was "while self.signaltp4 == 0:" with no sleep. After a
	# dish move orb_pos_now == orb_pos, so nothing broke the loop until keyGo()
	# set signaltp4 = 1: one thread at 100% CPU per left/right key press
	# (Thread-3 in e2diag, 2026-10-20), fighting the main thread for the GIL -
	# the brief menu freezes after "Start Dish Motor" - and still spinning
	# after the screen closed (keyCancel sets signaltp4 = 0, not 1). Same body,
	# now one tick every 500 ms on the main thread, stopped by the same
	# conditions that used to break the loop, and by keyCancel().
	ROTOR_STATUS_TICK_MS = 500

	def getSignalLock(self):
		self.signaltp1 = 0
		self.signaltp2 = 0
		if getattr(self, "rotorStatusTimer", None) is None:
			self.rotorStatusTimer = eTimer()
			self.rotorStatusTimer.callback.append(self.rotorStatusTick)
		self.rotorStatusTimer.stop()
		if self.signaltp4 == 0:
			self.rotorStatusTick()

	def stopSignalLock(self):
		if getattr(self, "rotorStatusTimer", None) is not None:
			self.rotorStatusTimer.stop()

	def rotorStatusTick(self):
		if self.signaltp4 != 0:
			return
		if self._rotorStatusStep():
			self.rotorStatusTimer.start(self.ROTOR_STATUS_TICK_MS, True)

	def _rotorStatusStep(self):
		"""One pass of the old getSignalLock() loop body. True = keep ticking."""
		idx_selected_sat = int(self.getSelectedSatIndex(self.scan_nims.value))
		tmp_list = [self.satList[int(self.scan_nims.value)][self.scan_satselection[idx_selected_sat].index]]
		orb = tmp_list[0][0] #2607
		orb = 3600 - orb #993
		orb = orb /10 # 99.3
		orb_pos = self.getOrbPos()
		orb_pos = 3600 - orb_pos
		orb_pos = orb_pos /10
		if self.orb_pos != 0 and self.orb_pos != config.misc.lastrotorposition.value:
			config.misc.lastrotorposition.value = self.orb_pos
			config.misc.lastrotorposition.save()
		if self.orb_pos_now != orb_pos or self.signaltp4 == 1:
			print("########1964-Blindscan---rotorstatus = None! (Break), self.orb_pos_now, orb_pos, self.signaltp4", self.orb_pos_now, orb_pos, self.signaltp4)
			return False
		try:
			if self.orb_pos_now == orb_pos:
				# Orbital position here was never reliably accurate (it's
				# derived from the same rotor-timing math the position
				# verification screen exists to double-check), so this no
				# longer tries to display it. Signal strength (S) for the
				# tuner actually driving this move is real, always
				# available, and is what tells you the dish is doing
				# something - which is what this line is actually for.
				letter = chr(65 + self.feid) if isinstance(self.feid, int) and 0 <= self.feid < 8 else str(self.feid)
				reading = self.dishMonitor.read(self.feid) if hasattr(self, "dishMonitor") else None
				if reading and reading.get("available"):
					sig = reading.get("signal")
					sig_pct = (sig / 65535.0 * 100.0) if sig is not None else 0.0
					text = _("Tuner %s  S: %d%%") % (letter, sig_pct)
				else:
					text = _("Tuner %s  S: --") % letter
				self["rotorstatus"].setText(text)
			else:
				self["rotorstatus"].setText("")
		except:
			pass
		return True

	def OrbToStr(self, orbpos):
		if orbpos > 1800:
			orbpos = 3600 - orbpos
			# \xc2\xb0 is the UTF-8 *byte pair* for U+00B0 and was correct under
			# Python 2. In a Python 3 str it is two characters and renders as
			# "A°". PositionerSetup's OrbToStr has the correct single \xb0.
			return "%d.%d\xb0 W" % (orbpos / 10, orbpos % 10)
		return "%d.%d\xb0 E" % (orbpos / 10, orbpos % 10)

	def setDishOrbosValue(self):
		if self.getRotorMovingState():
			if self.orb_pos != 0 and self.orb_pos != config.misc.lastrotorposition.value:
				config.misc.lastrotorposition.value = self.orb_pos
				config.misc.lastrotorposition.save()

	def startStatusTimer(self):
		self.statusTimer.start(1000, True)

	def getRotorMovingState(self): #Sort of useless as this seems to only follow rotor timeout time.
		return eDVBSatelliteEquipmentControl.getInstance().isRotorMoving()



