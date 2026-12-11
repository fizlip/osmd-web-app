# Repeatability test

## Goal

Measure how repeatably the detector returns to the same grating ray. A
"Repeatability test" button on the controls page sends the detector to a
random ray from `test/grating/test_grating.csv`, waits 2 s, captures a frame,
records the largest blob's position, then jumps to another random ray
(never the one it is on), for N iterations set on the configure page.

## Decisions

| Topic | Decision |
| --- | --- |
| Where the loop runs | Server, in a background thread (survives the tablet sleeping / tab closing) |
| Target positions | Computed in the browser from the grating's current polar/fan and sent with the start request |
| Blob | Largest blob; if none is detected, log empty cells and continue |
| Settle time | Fixed 2 s after each move's OK |
| Start position | Assumed to be offset 0.00; the first target excludes that index |
| Iteration count | Set on the configure page, stored server-side |

## Target positions

The browser already converts each ray offset into the detector polar/azimuth
that catches it (`syncComp` -> `grating.hits`, via `rayDir`), taking the
grating's polar tilt and fan roll into account. That drives the ray table.
The start request sends these computed positions, so the server never
duplicates the 3D math:

- untilted grating (polar 0, fan 0): offset `a` -> polar `a`, azimuth 0
  (tests the polar axis)
- fan ±90°: offset `a` -> polar 0, azimuth ∓`a` (tests the azimuth axis;
  fan +90 gives azimuth `-a`, fan -90 gives `+a`)
- any other fan, e.g. 30°: both axes move, with the values from the ray table

Before starting, the browser fetches `/api/test-grating` and computes the
hits with `rayDir(comps.grating, a)` for every offset. This uses the grating's
current polar/fan even if the test grating isn't loaded into the 3D view.
Rays at ≥90° are dropped, as in `buildRays`.

## Server

### Settings

```python
REPEATABILITY = {"iterations": 20, "settle_s": 2.0}
```

- `GET /api/repeatability` -> `{"iterations", "settle_s", "status": {...}}`
- `POST /api/repeatability {"iterations": 50}` -> saves the setting (integer
  ≥ 1)

### Refactor

Move the bodies of `_rotate` and `_capture` out of the request handlers into
plain functions so the HTTP endpoints and the test thread run the same code:

- `move(manager, camera, polar=..., azimuth=...)` -> `(ok, text)`: backlash
  planning, the two command batches, motion-state update, position refresh
- `capture(manager, camera, extra_log=None)` -> `(path, blobs)`: position
  refresh, next frame, `save_capture`

`_rotate` / `_capture` become thin wrappers. Their behaviour and responses
stay the same.

### Run control

- `POST /api/repeatability/start`
  `{"targets": [{"index": 0, "offset": 40.34, "polar": 40.34, "azimuth": 0}, ...],
    "start_offset": 0.0}`
  - 409 if a run is already active; 400 if there are fewer than 2 targets or
    positions aren't finite
  - the starting index is the target whose offset equals `start_offset`
    (0.00); if there isn't one, the first pick is unrestricted
- `POST /api/repeatability/stop` -> sets a stop flag; the thread exits after
  the current step
- `GET /api/repeatability/status` ->
  `{"running", "iteration", "iterations", "current": {index, offset, polar, azimuth},
    "last_blob": [x, y] | null, "error": str | null, "log": "images/<day>/repeatability-<time>.csv"}`

### Loop (thread)

```
current = start index
for i in 1..iterations:
    if stop requested: break
    nxt = random.choice([t for t in targets if t.index != current])
    ok, text = move(polar=nxt.polar, azimuth=nxt.azimuth)
    if not ok: status.error = text; break      # motor failure stops the run
    sleep(settle_s)
    path, blobs = capture()
    append row to run CSV (blob cells empty if no blob)
    current = nxt.index
running = False
```

Only one run at a time. `/api/rotate` returns 409 while a run is active,
and the controls page also disables Send/Sweep.

### Logging

- Every capture still goes to `images/<day>/` and gets a row in that day's
  `log.csv`, as manual captures do (`last_cmd` shows the move).
- Each run also writes `images/<day>/repeatability-<HH-MM-SS>.csv`:

```
iter,index,offset,target_polar,target_azimuth,pol_deg,az_deg,blob_x,blob_y,file
1,3,-17.0,-17.0,0.0,-16.98,0.00,3.2,-1.8,14-02-11-532.jpg
2,0,40.34,40.34,0.0,40.31,0.00,,,14-02-14-901.jpg
```

`pol_deg`/`az_deg` come from the encoder counts. `blob_x`/`blob_y` use the
same centre-origin pixel units as `log.csv`.

## Configure page

Add a "repeatability iterations" number input (step 1, min 1). It loads from
`GET /api/repeatability` and saves on change with `POST /api/repeatability`,
like the backlash fields.

## Controls page

- A "Repeatability test" button in the bottom button row (next to
  Send/Zero), always visible.
- Click -> fetch offsets, compute targets from the current grating pose,
  `POST /api/repeatability/start`. The button becomes "Stop" and calls
  `/stop` when clicked.
- While running, poll `GET /api/repeatability/status` (~1 s) and show
  `12/50 · offset -17° · blob (3.2, -1.8)` in `#status` (or `no blob`).
  Move the detector marker to the current target and refresh telemetry.
- On load, check status so a run in progress shows up after a reload.
- Disable Send and Sweep while a run is active.

## Tests (`test_server.py`, `--simulate`)

- settings GET/POST round-trip; rejects non-integer / < 1
- start validation: < 2 targets, non-finite positions, a second start -> 409
- a run with 3 targets and 10 iterations finishes; the run CSV has 10 rows,
  no consecutive rows share an index, and row 1 isn't the 0.00 index
- stop ends the run early
- a no-blob capture writes empty `blob_x`/`blob_y` and the run continues
- `/api/rotate` and `/api/capture` still respond as before after the refactor

## Out of scope

- Statistics/plots of the results (the run CSV is meant for offline
  analysis)
- Light-source axes
