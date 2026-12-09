# Backlash compensation

## Problem

Commanding the detector `0 -> -90 -> 0` on the azimuth axis leaves it at
about **-3 degrees** instead of 0. The encoder (the measured position)
disagrees with the commanded step count after a direction reversal — the
textbook signature of **backlash** (gear/belt slack): when direction
reverses, the motor must take up the mechanical play before the output
shaft actually moves, so the output lags the command by the slack amount.

At 9.4 steps/degree, 3 degrees ≈ 28 counts of slack on `DET_AZ`.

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
    if dir_needed != approach_dir:
        send(ABS: target + approach_dir * overshoot)
        wait for OK                          # move past the target
    send(ABS: target)                        # final approach, always the
                                             # same direction
wait for OK
```

- `approach_dir` is a fixed convention per axis (e.g. azimuth always
  approaches from below, polar always from above).
- `overshoot` must exceed the worst-case backlash; ~5 deg is a safe
  starting estimate given the observed ~3 deg.
- Reversing moves become two commands instead of one; forward moves are
  unaffected.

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

### 4. Mechanical preload

Anti-backlash gears, spring-loaded split gears, belt preload, or a
direct-drive stage.

**Pros:** eliminates the error at the source.
**Cons:** requires hardware changes.

## Recommended implementation for this rig

**Strategy 1 as the positioning policy, with strategy 3 as verification:**

1. In `server.py`'s rotate handler, wrap each axis's move with the
   unidirectional-approach logic above. Reversing moves become
   overshoot-then-approach; the UI and API stay unchanged.
2. Keep reading `STEPS` after every move (already implemented) — the
   encoder delta verifies the final position and lands in `log.csv`,
   which gives a measurable before/after record of the compensation.
3. Make `overshoot` a per-axis constant, editable on `/configure`
   alongside the steps-per-degree fields. Start with ~5 deg and reduce
   if the encoder shows it consistently overshooting; the constant can
   later be replaced by a measured backlash value + margin.
4. Optional upgrade: if the post-approach encoder residual stays
   nonzero, add the strategy-3 nudge. Corrections after a
   unidirectional approach are always in the same direction, so the
   oscillation failure mode does not apply.

## Measuring the backlash

Using the existing tooling:

1. Move `0 -> -90`, record encoder counts at the stop.
2. Move `-90 -> 0` (reversal), record encoder counts.
3. `|steps - enc|` in counts = slack (observed ≈ 28 counts ≈ 3 deg).
4. Repeat at several positions across the travel range and for both
   axes — use the worst case plus margin as `overshoot`.

## Verification

- After compensation, `0 -> -90 -> 0` should land within step resolution
  (~0.1 deg) of 0 on the encoder, in both directions.
- `log.csv`'s `pol_delta`/`az_delta` columns (steps − encoder) should
  drop to ~0 after moves that end in a reversal.
