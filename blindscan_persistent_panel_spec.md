# Blindscan Plugin — Persistent Status Panel Refactor (Implementation Spec)

**Target file:** `plugin.py` (Blindscan SystemPlugin, TNAP-MOD)
**Goal:** Eliminate the visible screen "movement" between scan steps (e.g. horizontal → vertical, low → high band) by keeping a single status panel alive for the whole multi-step run instead of destroying and recreating it per step. Also retire the 1-second polling timer in favor of event-driven step chaining with a short, deliberate settle delay.

**Non-goals:** No feature is removed. The config screen, Sundtek path, verification flow, results-selection screen, XML output, and ServiceScan handoff all behave exactly as before. This is purely about the lifecycle of the per-step progress panel.

---

## 1. Root cause (for context)

Each scan step currently creates a fresh `BlindscanState` window and destroys it when the step's binary exits:

- `prepareScanData()` opens a new panel at the lines currently reading:
  ```python
  if is_scan:
      self.blindscan_session = self.session.openWithCallback(self.blindscanSessionClose, BlindscanState, tmpmes, tmpmes2, [])
  else:
      self.blindscan_session = self.session.openWithCallback(self.blindscanSessionNone, BlindscanState, tmpmes, tmpmes2, [])
  ```
- `blindscanContainerClose()` ends with `self.blindscan_session.close(True)`, destroying it.
- `doClock()` (1000ms `clockTimer`) then starts the next step, opening another new panel.

Between steps the 1280×900 panel is torn down, the parent config screen / live video is revealed for up to a second, then a new panel is composited on top. That destroy → reveal → rebuild cycle is the visible movement.

The 1-second timer is **poll granularity**, not a settle delay. Gating is done by the `is_runable` flag (set False in `prepareScanData`, set True in `blindscanSessionNone`). The real reset work (CtrlC + frontend release) happens synchronously in `blindscanSessionNone`.

---

## 2. The two `BlindscanState` uses — keep them distinct

There are two different uses of `BlindscanState`, and only the first is being changed:

1. **Per-step progress panel** — opened in `prepareScanData` with `finished=False` and an empty list. **This is the one to make persistent.**
2. **Final results selector** — opened in `scanCompleted()` with `finished=True` and the transponder list. **Leave this exactly as is.** The single transition from the persistent progress panel to the results screen at the very end is expected and fine.

`SatVerifyState` (orbital-position verification) is also unchanged.

---

## 3. Target architecture

Open one `BlindscanState` progress panel at the start of the run, keep a reference on `self`, and across all steps only update its `progress` / `post_action` widgets. Never close it until the run ends. Drive the step loop from the binary's `appClosed` callback (`blindscanContainerClose`) with a short single-shot settle timer, instead of the 1000ms poll.

### 3.1 Add a small settle constant

Near the top of the module (with the other module constants), add:

```python
BLINDSCAN_STEP_SETTLE_MS = 200  # brief LNB voltage / frontend reopen stabilization between steps
```

Rationale: the LNB voltage swing (13V↔18V for H/V) and frontend reopen benefit from a moment to stabilize. 200ms keeps a real buffer while removing the ~0.5–1.0s of polling slack. Tunable if a specific tuner (AVL62X1, Sundtek) needs more.

---

## 4. Method-by-method changes

> Line numbers refer to the current file and will drift as edits are applied; match on method names and the quoted anchor strings rather than absolute line numbers.

### 4.1 `Blindscan.__init__`

Add a persistent-panel reference and a cancel flag alongside the existing `self.blindscan_session = None`:

```python
self.blindscan_session = None        # existing
self.panel = None                    # NEW: persistent per-step progress panel
self.scan_aborted = False            # NEW: set True when user cancels mid-run
self.stepTimer = eTimer()            # NEW: short single-shot settle timer between steps
self.stepTimer.callback.append(self.runNextStep)
```

Keep `self.clockTimer = eTimer()` defined (other code references it defensively), but it will no longer be started for the step loop.

### 4.2 `doRun()` — open the panel once, before the loop

After `self.total_list` is built and `self.max_count` / `self.running_count` are set, open the persistent panel **once** and start the first step. Replace the block that currently sets up `self.clockTimer` and either calls `prepareScanData` (Sundtek) or `self.clockTimer.start(1000)`.

New behavior:

```python
self.max_count = len(self.total_list)
self.running_count = 0
self.scan_aborted = False
self.start_time = time()

# Open the persistent progress panel once for the whole run.
# tmpmes / tmpmes2 here are just initial placeholder text; prepareScanData
# updates them per step via setText.
tuner = nimmanager.nim_slots[int(self.scan_nims.value)].friendly_full_description
init_progress = _("Preparing blind scan...")
init_action = _("Looking for available transponders.\n \n" + tuner + "\n \n")
self.panel = self.session.openWithCallback(self.panelClosed, BlindscanState, init_progress, init_action, [])
self.blindscan_session = self.panel  # keep existing references working

self.runStep()  # start step 0
```

Remove the old `self.clockTimer = eTimer(); self.clockTimer.callback.append(self.doClock); ...; self.clockTimer.start(1000)` step-loop wiring from `doRun`. (Do not delete `doClock` yet — see 4.9.)

### 4.3 NEW method `runStep()` — prepare the current step

```python
def runStep(self):
    if self.scan_aborted:
        return
    if self.running_count >= self.max_count:
        return
    orb = self.total_list[self.running_count][0]
    pol = self.total_list[self.running_count][1]
    band = self.total_list[self.running_count][2]
    self.running_count += 1
    is_scan = (self.running_count == self.max_count)  # last step
    print("[Blindscan][runStep] %d/%d [%d][%s][%s]" % (self.running_count, self.max_count, orb[0], pol, band))
    self.prepareScanData(orb, pol, band, is_scan)
```

This replaces the body of `doClock` but is called directly (event-driven) rather than polled.

### 4.4 NEW method `runNextStep()` — settle-timer callback

```python
def runNextStep(self):
    self.stepTimer.stop()
    if self.scan_aborted:
        return
    self.runStep()
```

### 4.5 `prepareScanData()` — update the panel instead of opening a new one

Keep the entire tuning / command-building body unchanged. Only change the tail end where it currently opens `BlindscanState`. Replace:

```python
if is_scan:
    self.blindscan_session = self.session.openWithCallback(self.blindscanSessionClose, BlindscanState, tmpmes, tmpmes2, [])
else:
    self.blindscan_session = self.session.openWithCallback(self.blindscanSessionNone, BlindscanState, tmpmes, tmpmes2, [])
```

with:

```python
# Persistent panel: just update text, never open/close per step.
if self.panel:
    self.panel["progress"].setText(tmpmes)
    self.panel["post_action"].setText(tmpmes2)
self.blindscan_session = self.panel
# is_scan is handled at step-completion time in blindscanContainerClose,
# not by choosing a different screen here.
```

Note: `tmpmes` and `tmpmes2` are still computed exactly as before (they carry the polarisation, step count, freq range, tuner name). Nothing about their content changes.

### 4.6 `blindscanContainerAvail()` — unchanged in spirit

It already updates `self.blindscan_session["progress"]` / `["post_action"]`. Since `self.blindscan_session` now points at the persistent `self.panel`, this keeps working. No change needed, but confirm the `if self.blindscan_session:` guard still holds (it does).

### 4.7 `blindscanContainerClose()` — advance instead of closing

This method currently parses results then ends with:

```python
self.blindscan_session.close(True)
self.blindscan_session = None
```

Replace that tail with step-advancement logic. Do **not** close the panel here. Inline the per-step cleanup that used to live in `blindscanSessionNone` (CtrlC + frontend release), then either chain to the next step or finish:

```python
# --- replace the old close(True)/= None tail with: ---

# Per-step teardown (previously done in blindscanSessionNone on window close)
try:
    if self.blindscan_container is not None:
        self.blindscan_container.sendCtrlC()
        self.blindscan_container = None
except Exception:
    pass
self.releaseFrontend()

if self.scan_aborted:
    return

if self.running_count >= self.max_count:
    # Last step finished -> run the post-processing that used to live in
    # blindscanSessionClose, then close the panel and show results.
    self.finishScan()
else:
    # More steps remain: brief settle, then next step. Panel stays up.
    self.stepTimer.start(BLINDSCAN_STEP_SETTLE_MS, True)
```

### 4.8 Split post-processing out of `blindscanSessionClose` into `finishScan()`

`blindscanSessionClose` currently does two jobs: (a) per-window teardown via `blindscanSessionNone`, and (b) all the post-scan transponder processing (driver-bug correction, lamedb sync, dedupe, adjacent-sat filter, MIS filter, sort, verification/scanCompleted). With the persistent panel, (a) is no longer triggered by a window close, so move (b) into a dedicated method.

Create `finishScan()` containing everything in the current `blindscanSessionClose` **from** `if self.tmp_tplist is not None and self.tmp_tplist != []:` onward, with these adjustments:

- It is called with the run having completed normally (not cancelled), so treat it as the `val[0] == True` case. The "cancelled by user" message path moves to the cancel handler (see 4.10).
- Where the old code showed "No transponders found" via `MessageBox` and left the panel to close on its own, now the panel is still open. Before showing any terminal MessageBox or opening the results screen, **close the persistent panel**:

```python
def finishScan(self):
    self.signaltp4 = 0
    global XML_FILE
    self["key_yellow"].setText("")
    XML_FILE = None
    self["actions3"].setEnabled(False)

    # Close the persistent progress panel now that all steps are done.
    if self.panel:
        self.panel.close()   # callback panelClosed() fires; see 4.11
        self.panel = None
        self.blindscan_session = None

    if self.tmp_tplist:
        if not self.SundtekScan:
            self.tmp_tplist = self.correctBugsCausedByDriver(self.tmp_tplist)
        # ... (identical body to current blindscanSessionClose: lamedb sync,
        #      known-tp handling, dedupe, adjacent filter, MIS filter, sort,
        #      verify_orbital_position -> startPositionVerification / scanCompleted) ...
    else:
        msg = _("No transponders were found for those search parameters!")
        self.session.openWithCallback(self.callbackNone, MessageBox, msg, MessageBox.TYPE_INFO, timeout=60)
        self.tmp_tplist = []
    import gc
    gc.collect()
```

Copy the existing branch bodies verbatim; only the framing (panel close + dropping the `val[0]` cancel branch) changes.

`blindscanSessionClose` can be deleted, or kept as a thin no-op shim if anything else references it (grep first — currently only `prepareScanData` referenced it, and that reference is being removed).

### 4.9 `doClock()` — retire

`doClock` is no longer started. Either delete it, or leave it in place unused (harmless). Prefer deleting to avoid confusion, after confirming nothing else calls it (grep: only `clockTimer.callback.append(self.doClock)` in the old `doRun`, which is being removed).

### 4.10 Cancel path — the part to get right

Today, Cancel works because the per-step window's `keyCancel` closes it, firing `blindscanSessionNone` with `val[0] == False`, which sets `running_count = max_count` and re-enables `is_runable`. With one persistent panel, the panel's Cancel must explicitly abort the parent loop.

`BlindscanState.keyCancel` already calls `self.close(False)`. So the parent's panel-close callback must distinguish a user cancel from the programmatic close in `finishScan`. Implement via the callback `panelClosed`:

```python
def panelClosed(self, *args):
    # Called whenever the persistent panel closes.
    # args[0] is False if the user pressed Cancel (BlindscanState.keyCancel -> close(False)).
    user_cancelled = bool(args) and args[0] == False
    self.panel = None
    self.blindscan_session = None
    if not user_cancelled:
        return  # programmatic close from finishScan(); nothing else to do
    # User cancel mid-run:
    self.scan_aborted = True
    self.stepTimer.stop()
    try:
        if self.blindscan_container is not None:
            self.blindscan_container.sendCtrlC()
            self.blindscan_container = None
    except Exception:
        pass
    self.releaseFrontend()
    self.tmp_tplist = []
    import gc
    gc.collect()
    self.session.openWithCallback(self.callbackNone, MessageBox, _("The blindscan run was cancelled by the user."), MessageBox.TYPE_INFO, timeout=10)
```

Important ordering note: if the user cancels **while a binary is mid-run**, the container's `appClosed` (`blindscanContainerClose`) may still fire after the CtrlC. The `self.scan_aborted` guard at the top of `blindscanContainerClose`'s advancement tail (added in 4.7) prevents it from starting another step or calling `finishScan`. Add an early guard at the very top of `blindscanContainerClose` as well:

```python
def blindscanContainerClose(self, retval):
    if self.scan_aborted:
        return
    ...
```

This avoids parsing/advancing after an abort.

### 4.11 Sundtek path

In the current code, the Sundtek branch in `doRun` deletes `clockTimer` and calls `prepareScanData` directly for a single combined run; `blindscanContainerAvail` updates the panel live, and `blindscanContainerClose` finalizes. Under the new model:

- `doRun` opens the persistent panel (4.2) then calls `self.runStep()`. For Sundtek, `self.total_list` typically has one entry, so `runStep` runs it once with `is_scan=True`, and `blindscanContainerClose` routes to `finishScan`. No special-casing of `clockTimer` is needed anymore — just don't start any step timer when `running_count >= max_count`.
- Keep the Sundtek-specific data handling in `blindscanContainerClose` / `dataSundtekIsGood` unchanged.

---

## 5. Reference-integrity checklist (grep before finishing)

- [ ] No remaining `self.session.openWithCallback(self.blindscanSessionClose, BlindscanState, ...)` or `self.blindscanSessionNone, BlindscanState` calls.
- [ ] `self.blindscan_session.close(` no longer appears in `blindscanContainerClose`.
- [ ] `clockTimer.start(` is gone from the step loop (any other defensive `clockTimer.stop()` calls can stay).
- [ ] `blindscanSessionNone` either removed or no longer referenced (its teardown logic now lives in `blindscanContainerClose` and `panelClosed`).
- [ ] `blindscanSessionClose` either removed or shimmed; post-processing now in `finishScan`.
- [ ] `self.panel` is set to `None` in exactly: `__init__`, `panelClosed`, and `finishScan`.
- [ ] `scan_aborted` guard present at top of `blindscanContainerClose` and checked in `runStep` / `runNextStep`.
- [ ] Final results screen in `scanCompleted()` (`BlindscanState`, finished=True) is unchanged.

---

## 6. Hardware test checklist (osmio4k first)

1. **Single pol, single band** (e.g. Horizontal / low only): panel opens once, scans, transitions straight to results. No flicker (trivially, one step).
2. **Both pols, single band** (H + V): the H→V transition shows the panel staying put, only the "Searching ... horizontal/vertical" line and progress changing. **This is the primary visual test** — confirm no window flash, no parent screen bleed-through.
3. **Both pols, both bands** (H/V × low/high = 4 steps): all three transitions smooth; step counter reads 1..4 of 4.
4. **Cancel mid-run**: press Cancel during step 2 of 4. Confirm: scan stops, frontend released (dish/voltage settles), "cancelled by user" message shown, no orphaned binary (`ps | grep blindscan`), no crash, returning to config screen works.
5. **Cancel during the very last step**: confirm `finishScan` is not also triggered (no double results screen / double MessageBox).
6. **No transponders found**: panel closes, "No transponders found" message shows once.
7. **Verification enabled** (`verify_orbital_position`): confirm the verify screen still opens after the last step and results flow through.
8. **Sundtek path** (if a Sundtek tuner is available): single combined run still completes and finalizes.
9. **Settle timing**: confirm 200ms feels right; if any tuner shows lock/voltage instability on the first transponder after a transition, bump `BLINDSCAN_STEP_SETTLE_MS`.
10. **Memory**: run several full H/V×low/high scans back to back; confirm no growth from leaked panel instances (only one `BlindscanState` progress instance should ever exist at a time now, vs. up to 4 created+destroyed per scan before).

---

## 7. Why this is also more efficient

- Up to 4 full `ConfigListScreen`/`Screen` construct+destroy cycles per scan collapse to one. That construction path is also where the earlier `BlindscanState` MRO/base-class crash lived, so the risk surface shrinks.
- The ~0.5–1.0s of per-transition polling slack is replaced by a deliberate 200ms settle, while preserving the genuine frontend-release/reopen reset that actually matters.

## 8. Out of scope for this change (note for later, do not do now)

- `self.full_data = self.full_data + str` in `blindscanContainerAvail` (O(n²) buffer growth) — switch to list-append + join later.
- Hardcoded skin geometry (1280×900 / 640×565) — make resolution-relative later.
- Title space-padding hack in `BlindscanState.__init__` — cosmetic.
- Scattered `gc.collect()` — leave unless profiling says otherwise.
