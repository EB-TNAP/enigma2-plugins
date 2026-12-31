# -*- coding: utf-8 -*-
#
# Low symbol rate blindscan support: capability probe and parameter applier.
#
# A "Scan start symbolrate" of 0 is what lets the driver's own floor take over
# instead of the plugin clamping at 1 MS/s, and it is the only route to
# carriers below 1 MS/s. It is not universally usable: it needs both a
# blindscan binary that accepts --min=0 and a driver that exposes a symbol
# rate floor to fall back on. On a box without those, offering 0 produces a
# scan that silently finds nothing. Three kinds of evidence count: the AVL
# driver's sysfs floor (Edision), gbbs v4 + patched dvb.ko (GigaBlue PnP NIMs),
# and the kS/s-patched octagon-blindscan (SF8008, see octagonLowSrCapable()).
#
# So the option is gated on CAPABILITY, not on box model. The probe below asks
# the running kernel whether the parameter is actually there. That is a better
# test than a name check in three ways: it works on any box carrying the
# patched driver without adding it to a list, it correctly HIDES the option on
# a box of the right brand that happens to be running a stock driver, and it
# needs no maintenance when a new model appears. A model string tells you what
# the box is called; sysfs tells you what it can do.

import fcntl
import os
import struct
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


# --- GigaBlue gb7252 plug-and-play NIMs (TS3L10 / TS2L08) via gbbs -----------
# Same idea, different evidence. There is no sysfs knob here: gbbs takes the
# floor directly on its command line. What has to be true is
#   1. /usr/bin/gbbs is v4 or later (accepts a decimal Msps floor and runs the
#      separate sub-1 MS/s seek pass - v3 would read "0.35" as 0), and
#   2. the running dvb.ko registers symbol_rate_min below 1 MS/s for the
#      plug-in NIM. The vendor module says 1000000 and dvb-core then rejects
#      every sub-1 MS/s tune ("symbol rate ... out of range"), so a scan
#      would find carriers that can never be tuned. The patched module (see
#      meta-local gigablue-dvb-modules bbappend) lowers it.
# Both are checked on the live box, so a stock driver or an old gbbs simply
# hides the option.
GBBS_BIN = "/usr/bin/gbbs"
GBBS_V4_MARK = b"GBBS_LOWSR"          # env var only gbbs v4+ knows about
_GBBS_NIMS = (b"TS3L10", b"TS2L08")

# struct dvb_frontend_info: char name[128]; u32 type, frequency_min,
# frequency_max, frequency_stepsize, frequency_tolerance, symbol_rate_min,
# symbol_rate_max, symbol_rate_tolerance, notifier_delay, caps  -> 168 bytes
_FE_INFO_SIZE = 168
FE_GET_INFO = (2 << 30) | (_FE_INFO_SIZE << 16) | (ord("o") << 8) | 61

_gbbs_capable = None


def _gbbsIsV4():
	try:
		with open(GBBS_BIN, "rb") as f:
			return GBBS_V4_MARK in f.read()
	except Exception:
		return False


def gbbsNimSymbolRateMin():
	# Lowest symbol_rate_min any TS3L10/TS2L08 frontend reports, or None.
	# Read-only open + FE_GET_INFO is allowed while enigma2 holds the frontend.
	lowest = None
	for path in sorted(glob("/dev/dvb/adapter*/frontend*")):
		try:
			fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
		except Exception:
			continue
		try:
			buf = bytearray(_FE_INFO_SIZE)
			fcntl.ioctl(fd, FE_GET_INFO, buf, True)
			name = bytes(buf[:128]).split(b"\0")[0]
			if any(n in name for n in _GBBS_NIMS):
				srmin = struct.unpack_from("<I", buf, 128 + 20)[0]
				if lowest is None or srmin < lowest:
					lowest = srmin
		except Exception:
			pass
		finally:
			os.close(fd)
	return lowest


def gbbsLowSrCapable():
	# Cached: the answer cannot change without a reboot (new driver / image),
	# and this is asked on every setup-screen refresh.
	global _gbbs_capable
	if _gbbs_capable is None:
		srmin = gbbsNimSymbolRateMin() if _gbbsIsV4() else None
		_gbbs_capable = srmin is not None and srmin < 1000000
		print("[Blindscan][bsdriver] gbbs low symbol rate: %s (gbbs v4: %s, NIM symbol_rate_min: %s)" % (
			_gbbs_capable, _gbbsIsV4(), srmin))
	return _gbbs_capable


# --- Octagon SF8008 (HiSilicon hi-dvb.ko, Si2166D or AVL62X1) via octagon-blindscan
# Again no sysfs knob: hi-dvb.ko passes whatever minimum symbol rate it is given
# straight to the demod (Si2166D firmware seek or AVL62X1 blindscan engine) and
# has no floor of its own. The limit was the stock octagon-blindscan, which
# reads its symbol rate arguments as whole MS/s and multiplies by 1000, so 1000
# kS/s was the lowest minimum it could ever ask for.
# patch-octagon-blindscan.py changes that: an argument below 100 is still MS/s,
# 100 and above is kS/s - so the stock command line keeps working and "250"
# means 250 kS/s. The patched tool also prints kHz-precise frequencies when the
# driver reports them (hi-dvb-khz.ko). The capability is the patched code
# itself, found by its instruction bytes, so a stock tool hides the option.
OCTAGON_BIN = "/usr/bin/octagon-blindscan"
# bindscan_tune(): mov r2,r3 / cmp r2,#100 / movlt r1,#1000 / mullt r2,r1,r2
_OCTAGON_KSPS_MARK = struct.pack("<4I", 0xE1A02003, 0xE3520064, 0xB3A01FFA, 0xB0020291)
# The SF4008 has a tool of our own with the same meaning of the arguments.
_OCTAGON_SF4008_MARK = b"OCTAGON-BLINDSCAN-KSPS-SF4008"

_octagon_capable = None


def octagonLowSrCapable():
	# Cached for the same reason as gbbsLowSrCapable(): it cannot change
	# without replacing the binary, and it is asked on every list refresh.
	global _octagon_capable
	if _octagon_capable is None:
		try:
			with open(OCTAGON_BIN, "rb") as f:
				tool = f.read()
				_octagon_capable = _OCTAGON_KSPS_MARK in tool or _OCTAGON_SF4008_MARK in tool
		except Exception:
			_octagon_capable = False
		print("[Blindscan][bsdriver] octagon-blindscan kS/s symbol rate patch: %s" % _octagon_capable)
	return _octagon_capable


# --- Vu+ Zero 4K (Si2166 + RT710) via vuplus_si2166_blindscan ---------------
# The stock vendor binary takes the symbol rate floor only in whole MS/s (main
# multiplies the argument by 1,000,000), so 0 - a zero floor, the Si2183
# firmware picks - was the only way under 1 MS/s. patch_vuplus_si2166_blindscan.py
# changes that exactly like the octagon-blindscan patch: below 100 is still
# MS/s, 100 and above is kS/s, so "250" means 250 kS/s and the stock command
# line keeps working. The patched code carries the marker "PANTspsk"; finding
# it is the capability, so a stock binary falls back to start-rate 0 only.
VUPLUS_SI2166_BIN = "/usr/bin/vuplus_si2166_blindscan"
_VUPLUS_KSPS_MARK = b"PANTspsk"
_vuplus_capable = None
_vuplus_ksps = None


def vuplusLowSrCapable():
	"""Vu+ Si2166 present: start symbol rate 0 works even on the stock binary."""
	global _vuplus_capable
	if _vuplus_capable is None:
		try:
			_vuplus_capable = os.path.exists("/proc/stb/info/vumodel") and os.path.exists(VUPLUS_SI2166_BIN)
		except Exception:
			_vuplus_capable = False
		print("[Blindscan][bsdriver] vuplus Si2166 low symbol rate (start-rate 0): %s" % _vuplus_capable)
	return _vuplus_capable


def vuplusKspsCapable():
	"""Patched vuplus_si2166_blindscan: accepts an explicit kS/s floor."""
	global _vuplus_ksps
	if _vuplus_ksps is None:
		_vuplus_ksps = False
		if vuplusLowSrCapable():
			try:
				with open(VUPLUS_SI2166_BIN, "rb") as f:
					_vuplus_ksps = _VUPLUS_KSPS_MARK in f.read()
			except Exception:
				_vuplus_ksps = False
		print("[Blindscan][bsdriver] vuplus_si2166_blindscan kS/s symbol rate patch: %s" % _vuplus_ksps)
	return _vuplus_ksps


def lowSrFloorConfigurable():
	# Hardware that can be told an explicit kS/s floor: an AVL driver parameter,
	# gbbs v4, the kS/s-patched octagon-blindscan, or the kS/s-patched
	# vuplus_si2166_blindscan. A stock Vu+ binary cannot, so its floor menu
	# entry stays hidden and 0 hands the floor to the firmware.
	return paramPath(CAPABILITY_PARAM) is not None or gbbsLowSrCapable() or octagonLowSrCapable() or vuplusKspsCapable()


def supportsLowSymbolRate():
	return lowSrFloorConfigurable() or vuplusLowSrCapable()


def hasLowSrLockTimeout():
	# The lock timeout is a driver parameter (AVL). gbbs has nothing to set it
	# on, so the menu entry is hidden there rather than shown and ignored.
	return paramPath(LOCK_TIMEOUT_PARAM) is not None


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
