from __future__ import print_function
# TNAP: demodulator and RF tuner chip names for the selected NIM, shown in the
# setup help, the scan panel and the saved XML so a scan result says what
# hardware produced it. The detection lives in the TNAP enigma2 image
# (Tools/TunerChips.py, also used by Information > Receiver); on an image
# without it everything here quietly returns nothing.
from . import _
from Components.NimManager import nimmanager

try:
	from Tools.TunerChips import getTunerChips
except ImportError:
	def getTunerChips(slot, nimName):
		return {"demod": None, "tuner": None, "source": "unavailable"}


def tunerChips(slot):
	try:
		nim = nimmanager.nim_slots[int(slot)]
		return getTunerChips(nim.slot, nim.description)
	except Exception as e:
		print("[Blindscan][bschips] %s" % e)
		return {"demod": None, "tuner": None, "source": "error"}


def tunerChipsLine(slot):
	"""'Si2166 (Silicon Labs, Si2183 core) / RT710 (Rafael Micro)' or ''."""
	chips = tunerChips(slot)
	return " / ".join(x for x in (chips["demod"], chips["tuner"]) if x)


def tunerChipsHelp(slot):
	"""Extra lines for the Tuner entry's help text ('' if nothing known)."""
	chips = tunerChips(slot)
	lines = []
	if chips["demod"]:
		lines.append(_("Demodulator: %s") % chips["demod"])
	if chips["tuner"]:
		lines.append(_("Tuner chip: %s") % chips["tuner"])
	return ("\n" + "\n".join(lines)) if lines else ""


def tunerChipsXml(slot):
	"""Comment lines for the blindscan XML header (each tab-indented)."""
	chips = tunerChips(slot)
	out = []
	if chips["demod"]:
		out.append("\t\tDemodulator: %s\n" % chips["demod"])
	if chips["tuner"]:
		out.append("\t\tTuner chip: %s\n" % chips["tuner"])
	return out
