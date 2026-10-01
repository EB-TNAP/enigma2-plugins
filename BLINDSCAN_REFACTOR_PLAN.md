# Blindscan Plugin — Split / Refactor Runbook

**Audience:** Claude Code, operating in the repo where this plugin is edited and built.
**Author:** Claude Chat (supervisor role).
**Subject file:** the single `plugin.py` for the TNAP-MOD Blindscan plugin (~3050 lines).

---

## 0. Prime directives (read fully before touching anything)

1. **Behavior-preserving only.** This is a *structural* split. Do **not** change logic, fix
   bugs, rename public symbols, alter `config.blindscan.*` keys, or "improve" anything while
   moving code. If you spot a bug, write it down in a `FINDINGS.md` and keep moving — it gets
   fixed in a *separate* commit after the split is verified.
2. **One concern per commit, verified before commit.** Each phase below is independently
   committable and leaves a working plugin. Never start phase N+1 until phase N passes its gate.
3. **No new star imports between the new modules.** Use explicit imports (`from .bsconfig import
   BOX_NAME, _blindscans2Nims`). Star imports blind `pyflakes` to undefined-name errors, which
   are the single most likely failure mode of this refactor.
4. **Keep the package importable on the build host even though `enigma` is not.** Verification
   leans on `pyflakes` + `py_compile`, not on importing the plugin. The definitive runtime test
   is loading it on a receiver (see §3).
5. **Frozen / out of scope** (do not touch in this work):
   - The ghost-title / skin issue. That lives in the installed skin, not here.
   - The "store as line frequency instead of Ku-then-convert" idea. Future work.
   - `_displayFrequency` / `_displayPolarisation` / `correctBugsCausedByDriver` *behavior*.
     They move, they don't change.

---

## 1. Target architecture

Decompose the `Blindscan` god-class into **mixins** (plain base classes carrying method groups),
plus relocate the sibling classes. End state — a small package, each file one concern:

| File | Kind | Holds |
|------|------|-------|
| `bsconfig.py`   | module (no class) | top constants, box detection, `defaults` dict, the entire `config.blindscan.*` schema, and the 4 pure helpers: `check_tnap_image`, `root2gold`, `getMisPlsValue`, `getAdapterFrontend` |
| `bscommands.py` | module (1 function) | the per-box scan-command builder lifted out of `prepareScanData` → `build_scan_command(...)` |
| `bsresults.py`  | `BlindscanResultsMixin` | result math + display + persistence |
| `bsengine.py`   | `BlindscanEngineMixin` | frontend/NIM/tuner setup + the scan loop + container callbacks |
| `bsverify.py`   | `BlindscanVerifyMixin` + `OrbitalPositionIdentifier` + `SatVerifyState` | satellite-position verification feature |
| `bsscreens.py`  | `BlindscanState` | the scan-progress panel screen (`BlindscanStateTNAP` skin) |
| `bsui.py`       | `BlindscanUIMixin` | config-list construction, key handlers, help text, signal/rotor display |
| `plugin.py`     | `Blindscan` class + entry points | thin: `__init__` + class composition; `BlindscanMain`, `BlindscanSetup`, `BlindscanCallback`, `scanType`, `Plugins` |
| `filters.py`    | unchanged | `TransponderFiltering` (already a separate file) |

### Dependency direction (must stay acyclic)

```
bsconfig  ───────────────► (leaf; imports only enigma/framework)
   ▲  ▲  ▲  ▲  ▲
   │  │  │  │  └── bsscreens
   │  │  │  └───── bscommands
   │  │  └──────── bsresults
   │  └─────────── bsverify   (defines OrbitalPositionIdentifier, SatVerifyState)
   └────────────── bsengine   (also imports bscommands, bsscreens)
                       ▲
                    bsui
                       ▲
                    plugin.py (imports ALL mixins + screens + config + entry points)
```

If you ever feel the need for `bsconfig` to import from another new module, stop — the seam is
wrong. `bsconfig` imports nothing from siblings.

---

## 2. The mixin rule (MRO — this is where it breaks if you're careless)

Compose the concrete class as:

```python
class Blindscan(BlindscanUIMixin, BlindscanEngineMixin, BlindscanResultsMixin,
                BlindscanVerifyMixin, ConfigListScreen, Screen, TransponderFiltering):
```

Non-negotiable rules:

- **Mixins are plain classes:** `class BlindscanEngineMixin:` (implicitly `object`). They define
  **no `__init__`**, declare **no framework base** (no `Screen`, no `ConfigListScreen`), and hold
  **only methods** that already live on `Blindscan` today.
- **Mixins come first**, framework bases (`ConfigListScreen, Screen, TransponderFiltering`) come
  **last**, in that order. This preserves the existing `__init__` chain exactly — the same chain
  the current single class already runs.
- After composition, **print and check the MRO**: `python3 -c "..."` can't import enigma, so
  instead assert statically that no mixin subclasses `Screen`/`ConfigListScreen`, and that the
  base order in the `class` statement matches the spec. (A wrong base order here is the same
  failure family as the historical `class BlindscanState(Screen, ConfigListScreen)` LCD-clock
  bug — treat it with the same suspicion.)
- A method's *file* is irrelevant at runtime: cross-calls like `self.doRun()` (engine) →
  `self._formatFoundList()` (results) → `self.finishScan()` (engine) keep working because there
  is still exactly one `self`. Do **not** add delegation shims.

---

## 3. Verification gate (run after EVERY phase, before committing)

```bash
# 1. Byte-compile everything in the package
python3 -m py_compile <package_dir>/*.py

# 2. Static name/import audit — the important one. Zero "undefined name" is required.
python3 -m pyflakes <package_dir>/*.py
#   - "imported but unused" on enigma/framework symbols: acceptable transitional noise; clean up
#     at the END of the phase, not mid-move.
#   - "undefined name 'X'": STOP. You moved a symbol without its import, or created a cycle.

# 3. Straggler check — nothing should still reference the old monolith location
grep -rn "from .plugin import" <package_dir> || true   # expect nothing except entry points

# 4. Cycle check
python3 - <<'PY'
import ast, os, sys
# parse each new module's top-level "from .X import" and assert the graph is acyclic
# (Claude Code: implement a tiny toposort over the .bsxxx relative imports; fail loud on a cycle)
PY
```

If `pyflakes` is unavailable, install it (`pip install pyflakes`) — it's the backbone of this
plan. `py_compile` alone will **not** catch a moved method whose import didn't come with it.

**Runtime gate (end of each phase if a receiver is reachable; mandatory at the very end):**
build/deploy the package and open the plugin on the box. Confirm: plugin opens, config list
renders, a Ku scan runs end-to-end, a C-band 5750 scan shows real C-band freqs in the interim
panel (regression check on the fix just shipped), and position-verification still triggers when
enabled.

---

## 4. Phases

> Line numbers below are from the current snapshot and will drift as you edit — treat them as
> *locators*, confirm by symbol name before each move.

### Phase 0 — Baseline
- Create a branch (e.g. `refactor/blindscan-split`). Confirm working tree clean.
- `wc -l plugin.py`; run the full §3 gate on the untouched file and record the output as the
  "known good" reference (pyflakes on the monolith establishes the pre-existing-warning baseline
  so you can tell *new* warnings from old).
- Create empty `FINDINGS.md`.
- Commit: `chore(blindscan): baseline before split`.

### Phase 1 — `bsconfig.py` (foundation, lowest risk)
- **Move:** lines ~33–34 (`BOX_MODEL`, `BOX_NAME`) and the box-detection block (~35–110); the 4
  helpers `check_tnap_image` (111), `root2gold` (121), `getMisPlsValue` (136), `getAdapterFrontend`
  (145); constants `XML_BLINDSCAN_DIR`, `XML_FILE`, `BLINDSCAN_STEP_SETTLE_MS`, `_supportNimType`,
  `_unsupportedNims`, `_blindscans2Nims` (160–171); the `defaults` dict (173–200) and the **entire**
  `config.blindscan.*` schema (202–~246).
- **`bsconfig.py` imports:** the enigma/framework names those bodies use (`getBoxType`,
  `eDVBFrontendParametersSatellite`, `config`, `ConfigSubsection`, `ConfigInteger`, `ConfigBoolean`,
  `ConfigSelection`, `ConfigYesNo`, `fileExists`, `os`, etc.) and `from . import _`.
- **`XML_FILE` is reassigned at runtime** (it's a mutable module global). Keep it in `bsconfig`
  and have readers/writers use it as `bsconfig.XML_FILE` (qualified) OR expose explicit
  accessors. Pick one and apply consistently — a bare `from .bsconfig import XML_FILE` will
  capture only the initial `None` and silently break the "Open xml file" path. **This is the one
  genuine gotcha in Phase 1.**
- **`plugin.py`:** add `from .bsconfig import (...)` for everything still referenced; for
  `XML_FILE`, switch to qualified access (`import . as ...` won't work for packages — use
  `from . import bsconfig` and reference `bsconfig.XML_FILE`).
- Gate (§3). Commit: `refactor(blindscan): extract config schema and helpers to bsconfig`.

### Phase 2 — `bscommands.py` (highest editability payoff)
- Inside `prepareScanData` (1661–1953) is a long `if BOX_MODEL == "vuplus" … elif
  BOX_NAME.startswith("sf8008") … else …` chain that builds `cmd`. **Extract that chain** into a
  free function in `bscommands.py`:
  ```python
  def build_scan_command(*, box_model, box_name, bin_name, temp_start_int_freq,
                         temp_end_int_freq, pol, band, feid, nim_socket,
                         is_c_band_scan, orb, tab_pol, tab_hilow, config, ...):
      "Return (cmd, self_cmd, adjust_freq_override) or raise/ signal not-supported."
  ```
  Pass in everything it reads; **return** the command string(s) and any flags it currently sets
  on `self` (`self.cmd`, `self.adjust_freq` for ustym/gbtrio4k). `prepareScanData` keeps the
  `self.tuner.tune(...)`, the IF-frequency math, the MessageBox error UI, and assigning the
  returned values back onto `self`. Do **not** move the tune/IF math — only the command-string
  construction.
- This is the surface edited most when adding hardware, so prioritize a clean signature over
  minimal diff. Keep the per-box branches verbatim inside the function.
- `bscommands.py` imports only `bsconfig` names + `os`. No framework UI imports (the MessageBox
  stays in `prepareScanData`; the function signals "unsupported" via return value/exception).
- Gate (§3) + a careful manual diff of each per-box branch against the original. Commit:
  `refactor(blindscan): lift per-box scan-command builder into bscommands`.

### Phase 3 — `bsresults.py` (`BlindscanResultsMixin`)
- **Move these methods** out of `Blindscan` into the mixin: `_displayFrequency` (2045),
  `_displayPolarisation` (2079), `_formatFoundList` (2095), `correctBugsCausedByDriver` (2551),
  `dataIsGood` (2599), `createSatellitesXMLfile` (2636), `getLamedbTransponders` (2503).
- Mixin imports: `eDVBFrontendParametersSatellite`, `config`, `from . import bsconfig`
  (`XML_FILE`/`XML_BLINDSCAN_DIR`), `os`, `from . import _`, time helpers as used.
- `plugin.py`: add `BlindscanResultsMixin` to the base list (per §2 ordering). Nothing else changes.
- Gate (§3). Commit: `refactor(blindscan): move result/display math into BlindscanResultsMixin`.

### Phase 4 — `bsverify.py` (`BlindscanVerifyMixin` + verification classes)
- **Move the classes** `OrbitalPositionIdentifier` (497) and `SatVerifyState` (470), plus the
  verification-support functions near them — `verifyDebug`, `verifyDebugException`, `bcdToInt`,
  `parseSatelliteDeliveryDescriptor`, `parseNITSection` (396–432). **Confirm their actual scope
  first** (module-level vs nested) and move them whole.
- **Move these `Blindscan` methods** into `BlindscanVerifyMixin`: `selectVerificationCandidates`
  (2345, incl. nested `quality`), `startPositionVerification` (2370), `abortPositionVerification`
  (2390), `positionVerificationDone` (2394), `verifyScreenClosed` (2413),
  `processVerificationResult` (2421), `verificationInfoClosed` (2457), `verificationMismatchChoice`
  (2460), `getSatNameForPosition` (2335), `formatOrbPos` (2330).
- `Dvbcsva` / `Dvbcsvb` imports (lines 29–30) are used by the verification section parsing — move
  them to `bsverify.py` if and only if that's their only consumer (grep to confirm).
- `bsverify.py` imports `bsconfig` names, the enigma section/tuner symbols it uses, `ChoiceBox`,
  `Screen`, `from . import _`. `SatVerifyState(Screen)` stays a real screen here.
- `plugin.py`: add `BlindscanVerifyMixin` to the base list; import the two classes if `plugin.py`
  still references them directly (likely only the mixin methods do — grep).
- Gate (§3). Commit: `refactor(blindscan): isolate position-verification into bsverify`.

### Phase 5 — `bsscreens.py` (`BlindscanState`)
- **Move** `BlindscanState` (251–~389) whole, with its embedded `BlindscanStateTNAP` skin string.
- Imports: `ConfigListScreen`, `Screen`, `Label`, `ScrollLabel`, `StaticText`, `ActionMap`,
  `eDVBFrontendParametersSatellite`, `from .bsconfig import BOX_NAME`, `from . import _`.
- **Consumers:** `bsengine` (`doRun` opens `BlindscanState`) and possibly `plugin.py`. Have them
  `from .bsscreens import BlindscanState`. `bsscreens` depends only on `bsconfig` → no cycle with
  `bsengine`.
- Gate (§3). Commit: `refactor(blindscan): move BlindscanState panel into bsscreens`.

### Phase 6 — `bsengine.py` (`BlindscanEngineMixin`)
- **Move these methods** into the mixin: `ScanNimsocket` (954), `makeNimSocket` (994),
  `getNimSocket` (1027), `callbackNone` (1030), `openFrontend` (1033), `prepareFrontend` (1049),
  `prepareFrontendErrorCallback` (1086), `releaseFrontend` (2988), `doRun` (1606, incl. nested
  `GetCommand`), `prepareScanData` (1661, now slimmer after Phase 2), `blindscanContainerClose`
  (1954), `blindscanContainerAvail` (2123), `runStep` (2128), `runNextStep` (2141), `updateElapsed`
  (2147), `panelClosed` (2166), `finishScan` (2193), `_postScanDialogs` (2240), `asyncBlindScan`
  (2265).
- Imports: `eConsoleAppContainer`, `eDVBResourceManager`, `eTimer`, `eDVBFrontendParametersSatellite`,
  `Tuner`, `nimmanager`, `MessageBox`, `from .bscommands import build_scan_command`,
  `from .bsscreens import BlindscanState`, `from . import bsconfig` + named constants, `time`/`strftime`.
- `plugin.py`: add `BlindscanEngineMixin` to the base list (per §2 order).
- This is the largest move — go method-by-method, running `pyflakes` after each small batch, not
  all 19 at once.
- Gate (§3) + **runtime scan test on a box strongly recommended here**. Commit:
  `refactor(blindscan): move scan engine into BlindscanEngineMixin`.

### Phase 7 — `bsui.py` (`BlindscanUIMixin`) — optional final tidy
- **Move** the remaining non-`__init__` UI/config methods: `show_warning`, `exit_plugin`,
  `changedEntry`, `getCurrentEntry`, `getCurrentValue`, `textHelp`, `getCurrentDescription`,
  `createSummary`, `createConfig`, `getSelectedSatIndex`, `createSetup`, `newConfig`,
  `saveFrequencyValues`, `keyLeft`, `keyRight`, `saveConfig`, `keyCancel`, `forceMemoryCleanup`,
  `keyGo`, `checkStartStopValues`, `scanCompleted`, `startScan`, `keyYellow`, `resetDefaults`,
  `setBlueText`, `SatBandCheck`, `getOrbPos`, `startScanCallback`, `isRotorSatSelected`,
  `startDishMovingIfRotorSat`, `getSignalLock`, `getSignalStats`, `OrbToStr`, `setDishOrbosValue`,
  `startStatusTimer`, `getRotorMovingState`.
- Decide `startScan`'s home: it kicks off `ServiceScan` (UI-ish) but consumes corrected results.
  Put it wherever its dependencies are lightest after Phases 3/6; default to `bsui`.
- **`Blindscan.__init__` stays in `plugin.py`** — it wires widgets, timers, action maps, and calls
  into all mixins. Leave it on the concrete class.
- Final `plugin.py` should be: imports + `class Blindscan(...): def __init__...` + the entry-point
  functions (`BlindscanCallback` 2999, `BlindscanMain` 3004, `scanType` 3031, `BlindscanSetup`
  3043, `Plugins` 3050).
- Gate (§3) + **full runtime test (mandatory)**: open plugin, Ku scan, C-band 5750 scan
  (verify real C-band freqs in interim panel), position verification, "Open xml file", reset
  defaults. Commit: `refactor(blindscan): move config/UI into BlindscanUIMixin; plugin.py is now thin`.

---

## 5. Stop / rollback

- You may stop cleanly after **any** phase — each ends on a working, committed plugin.
- If a phase's gate fails and the cause isn't obvious within a couple of attempts, `git reset
  --hard` to the last good commit and re-attempt that phase in smaller method batches.
- Never combine "move" and "fix" in one commit. Anything that looks like a latent bug goes to
  `FINDINGS.md` for a follow-up.

## 6. Definition of done
- `plugin.py` is a thin composition + entry points; each `bs*.py` is one concern, all < ~600 lines.
- `pyflakes` reports **no new undefined names** vs the Phase-0 baseline.
- Import graph is acyclic; `bsconfig` imports no sibling.
- On-box: plugin opens; Ku and C-band(5750) scans complete; interim panel shows real C-band
  frequencies; position verification works; xml open + reset defaults work.
- `git log` shows one focused commit per phase.
