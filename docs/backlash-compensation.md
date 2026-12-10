# Backlash compensation

## Problem

Commanding the detector `0 -> -90 -> 0` on the azimuth axis leaves the
output at about **-3 degrees** instead of 0 (observed physically on the
arm). This is **backlash** (belt slack between motor and output shaft):
when direction reverses, the motor must take up the mechanical play
before the output shaft actually moves, so the output lags the command
by the slack amount.

Key detail: **the encoder is on the motor shaft, upstream of the belt.**
After the round trip the encoder matches the commanded steps (delta
<= 5 counts) — the rotor genuinely returned home; only the output lagged.
That combination (healthy rotor-side delta + visible output error) is
what identifies the error as downstream backlash rather than lost steps.
It also means `STEPS`-reported positions always describe the *rotor*,
never the true output angle — steps - encoder delta only detects lost
steps, and encoder-based closed-loop correction cannot fix backlash.

At 9.4 steps/degree, 3 degrees of output slack ≈ 28 motor counts the
rotor can travel while the output stays still on `DET_AZ`.

Backlash is per-axis and load-dependent — `DET_POL` may have a different
magnitude, and the slack typically varies across the travel range (often
largest at the ends of travel) and with mechanical wear.

## Strategies

### 1. Unidirectional approach (recommended)

The standard CNC / goniometer technique: **always arrive at the target
from the same direction.** Backlash only introduces error when the
direction reverses; if every final approach is made from the same side,
the mechanical state at the end of every move is identical and
positioning becomes repeatable.

Algorithm (per axis, transparent to the caller):

```
moveTo(target):
    dir_needed = sign(target - current)      # direction the move would go
    if dir_needed != last_commanded_dir      # any reversal of direction
       or dir_needed == -approach_dir
       or engagement unknown:                # first move / bump / failure
        send(ABS: target - approach_dir * overshoot)
        wait for OK                          # pass the target on the
                                             # non-approach side
    send(ABS: target)                        # final approach, always the
                                             # same direction
wait for OK
```

- `approach_dir` is a fixed convention per axis (e.g. azimuth always
  approaches from below, polar always from above).
- `overshoot` must exceed the worst-case backlash; ~5 deg is a safe
  starting estimate given the observed ~3 deg. The axis needs travel
  room on the non-approach side of every target.
- Reversing moves become two commands instead of one; moves continuing
  in the previous direction are unaffected.
- The first move after boot (or after the arm is disturbed) is treated
  as unknown engagement — the software cannot know which side of the
  slack the teeth are seated on, so it primes with the same
  overshoot-then-approach sequence.

**Pros:** simple, robust, repeatable by construction; implemented purely
in `server.py` — no firmware changes.
**Cons:** extra move on reversals; does not *measure* anything, so a
one-sided residual still needs verification (see strategy 3).

### 2. Fixed offset on reversal

CNC-style backlash compensation: when direction flips, add a constant
`B` degrees to the commanded move so the extra travel takes up the slack.

**Pros:** no extra motion.
**Cons:** only as good as the estimate; backlash varies with position,
load, and wear, so a fixed value drifts out of correctness. Open-loop
correction on top of open-loop motion.

### 3. Closed-loop nudge via the encoder

The rig already reports encoder counts (`STEPS <motor>`). After a move:

```
repeat up to N times:
    read STEPS
    error = target_counts - enc_counts
    if |error| <= tolerance: done
    send small corrective move
```

**Pros:** most accurate — does not depend on knowing the backlash
magnitude or it staying constant; self-verifying.
**Cons:** slower (serial round-trips + extra moves per positioning);
can oscillate if corrections reverse direction (each reversal re-
introduces backlash); limited by step resolution (~0.11 deg at
9.4 steps/deg on azimuth).
**And a hard limit for this rig:** the encoder sits on the motor shaft,
upstream of the belt — it cannot see output-side backlash at all, so an
encoder-driven nudge loop would "correct" errors that aren't there.
This strategy only works after an output-side sensor is fitted
(see *Output-side sensing options* below).

### 4. Mechanical preload

Anti-backlash gears, spring-loaded split gears, belt preload, or a
direct-drive stage.

**Pros:** eliminates the error at the source.
**Cons:** requires hardware changes.

## Output-side sensing options

Both sensors below mount on the **output shaft**, which makes backlash
visible (strategy 3 becomes viable) and gives an absolute zero —
positions stop being "counts relative to power-on".

### AS5600 magnetic encoder (recommended)

A diametric magnet on the end of the output shaft plus an AS5600 module
(~$5, I2C to the same Arduino).

- 12-bit resolution = **~0.09 deg/count** — fine enough to verify
  sub-0.1 deg positioning
- Contactless: no wiper wear, no analog noise, no ADC conditioning
- Absolute angle at power-on: doubles as the missing home reference
- Minimal firmware: one I2C read, reportable alongside `STEPS`

### Potentiometer

A quality conductive-plastic pot coupled to the output shaft, read by an
Arduino ADC pin. The classic servo arrangement — works, but coarser:

- 10-bit ADC across ~180-270 deg of travel ≈ **0.2-0.3 deg/count ideal**,
  realistically ~2x worse with noise and supply ripple — good enough to
  detect gross error, marginal for verifying 0.1 deg positioning
- Needs oversampling/averaging, a backlash-free shaft coupling, and a
  pot with specified linearity (not a panel pot)
- Multi-turn travel needs a multi-turn pot or gearing (which can
  reintroduce slack)

Use a pot if one is on hand and +-0.3 deg is acceptable; if ordering
parts, the AS5600 does the same job strictly better.

## Recommended implementation for this rig

**Strategy 1 as the positioning policy, verified from the output side —
implemented in `server.py`:**

1. `_rotate` wraps each detector axis's move with the unidirectional-
   approach logic above. Reversing moves and the first move after boot
   (unknown engagement) become overshoot-then-approach, sent as two
   sequential command batches; the UI and API stay unchanged. Light
   axes are not compensated.
2. `overshoot_deg` and `approach_dir` are per-axis, editable on
   `/configure` via `GET`/`POST /api/backlash` (which also exposes the
   tracked engagement `state`, and `{"reprime": true}` to force
   re-priming after the arm is disturbed). Start with ~5 deg; refine it
   against the measured slack + margin (measurement below).
3. Keep reading `STEPS` after every move (already implemented) — but
   note its role changed: the delta now only catches *lost rotor steps*,
   not output position. It still belongs in `log.csv` as a health check.
4. **Output-side verification:** the encoder cannot certify output
   position, so check the arm physically (pointer/mark) or via the
   camera — the blob's pixel position is an output-side observation, and
   `log.csv`'s `blob_x`/`blob_y` columns already record it per capture.
   Same commanded angle should put the spot at the same pixel after a
   reversal.
5. Optional upgrade: an output-side sensor (AS5600 or pot — see above)
   makes strategy 3 viable and gives true output telemetry plus an
   absolute zero reference.

## Measuring the backlash

Encoder counts cannot measure the slack (they see the rotor, which
traverses the slack freely). Measure at the output instead:

1. Mark a reference on the output arm, or use the camera blob position
   as the output indicator.
2. Approach a reference angle from one direction, note the output
   reading; then overshoot past it, return from the *other* direction,
   note the reading again. The difference = backlash at that position
   (observed ≈ 3 deg on DET_AZ).
3. Repeat at several positions across the travel range and for both
   axes — use the worst case plus margin as `overshoot`.

## Verification

- After compensation, `0 -> -90 -> 0` should land within step resolution
  (~0.1 deg) of 0 **at the output** (physical mark or blob position) —
  the encoder will show ~0 delta either way and proves nothing here.
- `log.csv`'s `pol_delta`/`az_delta` columns (steps − encoder) should
  stay ~0 — they now guard against lost steps, not backlash.
