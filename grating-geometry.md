# Grating geometry: fan angle -> detector polar/azimuth

How `index.html` converts a grating ray's offset angle into the polar/azimuth
angles the detector ring needs to catch it. All state angles are in degrees;
`RAD = PI / 180` converts to radians for the math.

## The model

The scene is a unit sphere. The detector marker rides its surface; the grating
sits at the center emitting a fan of rays. A ray's tip is a **unit vector**, so
it lands on the sphere by construction — the problem is only to express that
tip in the detector's (polar, azimuth) convention.

Grating state:

- `polar` — tilt of the whole grating about the z axis
- `roll` ("fan") — rotation of the fan about the grating normal (+x)
- `count`, `spacing` — number of rays and degrees between them
- ray `k` has offset `a = (k - (count-1)/2) * spacing` from the normal,
  symmetric about 0. Rays with `|a| >= 90` are skipped (`buildRays`).

Local geometry (grating frame, before any tilt):

- the grating plane is the local y-z plane; its normal is +x
- the rulings run along z; the fan spreads in the local x-y plane
- ray at offset `a` has tip `v = (cos a, sin a, 0)`

## Forward: ray offset -> world direction

`rayDir(g, a)` applies the same two rotations the scene graph applies to the
nested groups (`rollGroup` inside `group`), innermost first:

```
d = Rz(polar) . Rx(roll) . (cos a, sin a, 0)
```

Expanded:

```
after Rx(roll):   (cos a,  sin a * cos roll,  sin a * sin roll)
after Rz(polar):  d.x = cos a * cos p - sin a * cos r * sin p
                  d.y = cos a * sin p + sin a * cos r * cos p
                  d.z = sin a * sin r
```

(with `p = polar`, `r = roll`; Rz rotates x toward y, Rx rotates y toward z.)

Both are pure rotations, so `|d| = 1` and the tip stays glued to the sphere at
any tilt — no re-projection needed.

## Detector angle convention

`pt(el, az)` maps detector angles to the unit sphere:

```
x = cos(el) * sin(az + 90)  =  cos(el) * cos(az)
y = sin(el)
z = cos(el) * cos(az + 90)  = -cos(el) * sin(az)
```

So polar is elevation off the equator, and azimuth 0 is +x (the "right limb",
where the zero mark sits), increasing toward -z.

## Inverse: world direction -> detector polar/azimuth

Inverting the convention above (`syncComp` -> `c.hits`, and `setFromPoint`
when a dot/row is clicked):

```
polar   = asin(clamp(d.y, -1, 1))                      -> degrees
azimuth = normalize(atan2(d.x, d.z) / RAD - 90)
        = normalize(atan2(-d.z, d.x) / RAD)            (equivalent form)
```

`normalize` wraps to (-180, 180]. `clamp` guards the asin against float error.

## Sanity checks

- **Untilted** (polar = roll = 0): `d = (cos a, sin a, 0)` -> polar = a,
  azimuth = 0. The fan sweeps along the front meridian; offset angle *is*
  the elevation.
- **Roll = 90** (polar = 0): `d = (cos a, 0, sin a)` -> polar = 0,
  azimuth = -a. The fan now lies along the equator — roll rotates the fan
  plane about the normal exactly as drawn.
- **Polar = 90** (roll = 0): `d = (-sin a, cos a, 0)` -> polar = 90 - |a|...
  i.e. every ray hits near the north pole; the fan converges at the pole the
  grating was tilted toward.

## Where the conversion is used

- `syncComp` builds `c.hits` — the ray table's polar/azimuth columns.
- Clicking a ray's dot (or its table row) calls
  `setFromPoint(comps.detector, rayDir(g, a))`, which runs the same inverse on
  the normalized direction and sets the detector's angles. `Send` then posts
  them to `/api/rotate` as `polar` / `azimuth` (`DET_POL_ABS` / `DET_AZ_ABS`).

## Key code

- `pt()` — angle -> unit-vector convention: index.html ~line 216
- `makeGrating()` — group hierarchy (rotation.z = polar, rotation.x = roll):
  ~line 337
- `buildRays()` — per-ray offset, tip vector, sphere dot: ~line 376
- `rayDir()` — analytic world direction: ~line 407
- `syncComp()` / `c.hits` — inverse to polar/azimuth for the table: ~line 435
- `setFromPoint()` — same inverse for click-to-aim: ~line 573
