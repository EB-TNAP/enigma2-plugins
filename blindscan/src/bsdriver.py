# -*- coding: utf-8 -*-
#
# Low symbol rate blindscan support: capability probe and parameter applier.
#
# A "Scan start symbolrate" of 0 is what lets the driver's own floor take over
# instead of the plugin clamping at 1 MS/s, and it is the only route to
# carriers below 1 MS/s. It is not universally usable: it needs both a
# blindscan binary that accepts --min=0 and a driver that exposes a symbol
# rate floor to fall back on. On a box without those, offering 0 produces a
# scan that silently finds nothing.
#
# So the option is gated on CAPABILITY, not on box model. The probe below asks
# the running kernel whether the parameter is actually there. That is a better
# test than a name check in three ways: it works on any box carrying the
# patched driver without adding it to a list, it correctly HIDES the option on
# a box of the right brand that happens to be running a stock driver, and it
# needs no maintenance when a new model appears. A model string tells you what
# the box is called; sysfs tells you what it can do.

import os
from glob import glob

# The parameter whose presence defines the capability. If the driver exposes a
# blindscan symbol rate floor then it is a driver that knows what to do when
# the binary is told --min=0.
CAPABILITY_PARAM = "bs_min_symrate_ksps"

# Written in 10 ms units by the driver, exposed to the user in seconds.
LOCK_TIMEOUT_PARAM = "sub_msps_lock_timeout"

_PARAM_GLOB = "/sys/module/*/parameters/%s"


def paramPath(name):
	# Deliberately not hardcoding a module name: the same driver is packaged
	# as avl6261 on some boxes and avl62x1 on others, and a receiver can have
	# more than one demod module loaded at once.
	try:
		matches = glob(_PARAM_GLOB % name)
	except Exception:
		return None
	for path in sorted(matches):
		if os.access(path, os.W_OK):
			return path
	return matches[0] if matches else None


def supportsLowSymbolRate():
	return paramPath(CAPABILITY_PARAM) is not None


def readParam(name, default=None):
	path = paramPath(name)
	if not path:
		return default
	try:
		with open(path, "r") as f:
			return int(f.read().strip())
	except Exception:
		return default


def writeParam(name, value):
	path = paramPath(name)
	if not path:
		return False
	try:
		with open(path, "w") as f:
			f.write("%d" % int(value))
		return True
	except Exception as e:
		print("[Blindscan][bsdriver] cannot write %s: %s" % (path, str(e)))
		return False


def applyLowSymbolRateSettings(min_symrate_ksps, lock_timeout_seconds):
	# Called immediately before a scan starts. Returns a list of human-readable
	# strings describing what was actually applied, for the debug log.
	#
	# Applied per scan rather than once at boot on purpose: these are the two
	# knobs a user experiments with while chasing a particular carrier, and a
	# setting that only takes effect after a reboot is a setting that gets
	# blamed for not working.
	applied = []
	if writeParam(CAPABILITY_PARAM, min_symrate_ksps):
		applied.append("%s=%d" % (CAPABILITY_PARAM, min_symrate_ksps))
	if writeParam(LOCK_TIMEOUT_PARAM, lock_timeout_seconds * 100):
		applied.append("%s=%d (%ds)" % (LOCK_TIMEOUT_PARAM, lock_timeout_seconds * 100, lock_timeout_seconds))
	return applied
