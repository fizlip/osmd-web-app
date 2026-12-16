# Ring Rotator Website

A small web app for the Raspberry Pi that lets a user set a rotation angle in
a browser and relays it to an Arduino over USB serial.

- UI: `index.html` served by `server.py` (Python stdlib HTTP server, no web
  framework) — a real WebGL sphere (Three.js vendored under `libs/`, so no
  internet needed). Drag on the sphere surface to move the target point;
  drag on the background to orbit the camera, pinch/scroll to zoom.
  A Send button commits both angles
- API: `POST /api/rotate` with `{"polar": 30, "azimuth": -45}` writes
  `DET_POL_ABS:30\n` and `DET_AZ_ABS:-45\n` back-to-back so the FreeRTOS
  firmware moves both motors in parallel (either field may be omitted;
  `angle` is a legacy alias for `polar`). The reply is read until each
  command's `<motor> OK` ack (`DET_POL OK`, `DET_AZ OK`) has been seen,
  and the combined text is returned. `light_polar` / `light_azimuth`
  drive the BRDF light source the same way (`LIGHT_POL_ABS`,
  `LIGHT_AZ_ABS`, acked by `LIGHT_POL OK` / `LIGHT_AZ OK`)
- Backlash: detector moves use unidirectional-approach compensation
  (docs/backlash-compensation.md) — a move that reverses the previous
  commanded direction (or the first move after boot, when engagement is
  unknown) first goes `overshoot_deg` past the target on the
  non-approach side, then approaches from `approach_dir` so belt slack
  is always seated the same way. Per-axis settings live on `/configure`
  via `GET`/`POST `/api/backlash` (`{"enabled", "overshoot_deg",
  "approach_dir"}`; the GET also reports the tracked engagement `state`,
  and `{"reprime": true}` re-primes after the arm is disturbed)
- Components: the scene shows the detector (blue marker, inner ring) and
  the light source (orange marker, outer ring). Press a marker to select
  and drag it; the inputs, Sweep, Zero and Send act only on the selected
  component. On desktop, sidebar checkboxes ("Inner ring", "Outer ring",
  "Grating") hide a component, which also excludes it from selection and
  Send. The component tree appears in the left sidebar of every page and
  its checked state persists across pages via localStorage
- Grating: a visual-only component for the grating test — a plane at the
  center emitting `count` rays symmetric about its normal, `spacing`
  degrees apart, out to the sphere surface. Polar tilts the plane about
  the horizontal axis; "fan" rotates the ray fan (and the grating's
  rulings, perpendicular to it) about the normal. Rays that would leave
  at ≥90° are skipped. The grating has no motor, so Send/Sweep are
  hidden while it's selected; it starts hidden and is shown via its
  sidebar checkbox. While the grating is selected, a table lists each
  drawn ray's offset and the detector polar/azimuth needed to catch it;
  tapping a ray's endpoint dot (or clicking its table row) parks the
  detector marker on that hit point — Send then moves it, as usual.
  "set test grating" loads measured offsets from
  `test/grating/test_grating.csv` (one signed angle per row under an
  `offset` header, served as `GET /api/test-grating`); the rays/spacing
  inputs lock while it's active and the button toggles back to uniform
- Telemetry: `GET /api/steps` sends `STEPS DET_POL`, `STEPS DET_AZ`,
  `STEPS LIGHT_POL` and `STEPS LIGHT_AZ` and
  parses each reply's `<steps>,<enc_count>` tuple; the controls page
  shows them (with the steps-encoder delta) after every successful move
- Serial monitor: every page has a collapsible panel at the bottom that
  streams `GET /api/serial-log` (TX commands, RX replies, ERR problems).
  Its Charts tab plots the firmware's streamed per-motor telemetry
  (`<MOTOR> steps=N enc=N` lines, buffered server-side and served as
  `GET /api/telemetry?since=<t>`) as rolling 60 s steps/encoder graphs
- A background reader thread owns the serial read side so telemetry lines
  arriving between commands are captured continuously; command replies are
  routed to a queue that `send()` drains, and the port is reopened
  automatically after a loss
- Position logging: encoder counts are converted to degrees with
  steps-per-degree constants (`DET_POL` 80, `DET_AZ` 9.4 — tunable on
  `/configure` via `POST /api/position-scale`; counts are relative to
  power-on). The angle is drawn on the stream and baked into captured
  images, and every capture appends `file, pol_steps, pol_enc, az_steps,
  az_enc, pol_deg, az_deg, pol_delta, az_delta, last_cmd, blob_x, blob_y`
  (the last serial command sent, e.g. the move that produced this
  position; blob_x/blob_y are the largest blob's centre in centre-origin
  frame pixels — empty when nothing was detected) to that
  day's `log.csv` in `images/<YYYY-MM-DD>/`. `GET /logs` browses the logs
  in the UI (linked from the navbar): each day renders as a table at
  `/logs/<day>` and downloads as CSV via `/logs/<day>?download=1`.
- The serial port is opened once and kept open (opening `/dev/ttyACM0` toggles
  DTR, which resets the Arduino — re-opening per click would reset it every time)
- Camera: `GET /camera` serves a page showing the Pi Camera via an MJPEG
  stream at `GET /api/stream` (uses `picamera2`; in `--simulate` mode it emits
  a generated test pattern). If captures keep failing (e.g. the camera is
  unplugged), the server closes it and retries opening it a few times; open
  streams resume on their own once it is back, and `/api/health` reports
  `"camera": false` while it is down
- Blob detection: `blob_detector.py` (OpenCV) finds saturated spots
  (e.g. a laser spot's white core; coloured speckle is ignored) and draws
  each one's outline, centroid and `(x, y)` pixel coordinates onto the
  `/camera` stream. Detection runs on the camera's raw 10-bit sensor data
  (0-1023, before the ISP's tone curve and 8-bit conversion): a 2x2 Bayer
  cell counts as saturated when all four of its R, G, G, B samples reach
  the threshold. Positions are mapped into the stream's image, which is a
  scaled (and, for a wide sensor, centre-cropped) view of the sensor.
  Works on both Pi 4 and Pi 5 raw formats. (0, 0) is the centre of the
  640x480 frame; x grows to the right, y grows downward.
  The `/camera` page also has auto-exposure and auto-white-balance
  toggles plus exposure-time and gain sliders, sent to
  `POST /api/camera-settings` (useful for making the scene dark while the
  laser spot stays saturated). `GET /api/histogram` returns raw
  R/G/B channel histograms; `GET /api/blob-stats` returns the per-channel
  mean intensity inside the largest blob together with the frame's actual
  exposure/gain — the page plots these as an intensity-vs-exposure scatter
  graph. The detection threshold and minimum blob area can be tuned live
  via `POST /api/blob-settings` (sliders in the calibration panel);
  lowering the threshold makes detection more sensitive — larger blobs,
  and detection at shorter exposures — at the cost of more false blobs. A "capture image" button saves the current
  annotated frame (blob overlay included) to
  `images/<YYYY-MM-DD>/<HH-MM-SS-ms>.jpg` via `POST /api/capture`.
  Without OpenCV installed the stream still works, just without the overlay.
  Tests: `python3 -m unittest test_blob_detector`
- Pulse jog: the arrow pad at the bottom right of the scene view jogs the
  selected ring's motors one step per click via `POST /api/pulse` with
  `{"motor": "DET_POL", "steps": 1}` — up/down move `POL` ±1, left/right
  move `AZ` ±1, and the motor prefix follows the selected ring (`DET_*`
  inner, `LIGHT_*` outer). Each becomes a `PULSE <motor> <steps>` serial
  command; the firmware replies `SUCCESS: PULSE <cmd>` immediately, a
  `steps=<n> enc=<n>` telemetry line when the jog finishes, then a
  `<MOTOR> OK` completion marker. The scene's readouts advance by
  `steps / steps-per-degree` (the scale configured on `/configure`,
  fetched again whenever the window regains focus).
- Motor limits: the "Motor limits" block in the controls page's right
  sidebar sets max speed and max acceleration for the selected ring —
  `DET_POL`/`DET_AZ` for the inner ring, `LIGHT_POL`/`LIGHT_AZ` for the
  outer ring — via `POST /api/configure` with e.g.
  `{"maxv": {"LIGHT_POL": 600}, "maxa": {"DET_AZ": 30}}`. Each filled
  field becomes a `MAXV <motor> <value>` or `MAXA <motor> <value>` serial
  command; the firmware replies `SUCCESS <cmd>` then `OK`, or
  `ERROR <msg>`. The firmware can't report limits back, so the last
  values set per motor are remembered in the browser (`localStorage`).
- Repeatability test: the "Repeatability test" button on the controls page
  sends the detector to random rays of `test/grating/test_grating.csv`
  (never the one it is on; the first move assumes it starts at 0.00),
  waits 2 s, captures, and logs the largest blob, for the iteration count
  set on `/configure`. The browser computes each ray's detector position
  from the grating's current polar/fan (fan ±90 tests the azimuth axis);
  the server runs the loop in a background thread and writes
  `images/<day>/repeatability-<time>.csv`. Manual moves get 409 during a
  run. Details: `docs/repeatability-test.md`.
- Designed to extend to 4 motors later: add more fields to the request and
  more command strings

## Run on the Raspberry Pi

```bash
sudo apt update
sudo apt install -y python3-serial        # or: pip install -r requirements.txt
sudo apt install -y python3-picamera2     # for the /camera page (Pi OS >= Bullseye)
sudo apt install -y python3-opencv        # blob detection overlay on /camera
sudo usermod -aG dialout "$USER"          # then log out and back in
python3 server.py
```

Then browse to `http://<pi-address>:8000` from any machine on the network.

Options:

```
--port /dev/ttyACM0   serial device (default)
--baud 38400          must match the Arduino's Serial.begin() rate
--http-port 8000      HTTP listen port
--bind 0.0.0.0        HTTP listen address
--simulate            run with no hardware; returns fake "OK" replies
--blob-threshold 1000 raw sensor level (0-1023 at 10 bits) all four samples
                      of a Bayer cell must reach to count as saturated
--blob-min-area 100   ignore bright regions smaller than this many stream pixels
```

## Things to check on the Arduino side

- **Baud rate**: `--baud` must equal the `Serial.begin(...)` in the sketch
- **Line ending**: the server sends the command followed by `\n`. If the sketch
  expects `\r\n`, change `b"\n"` to `b"\r\n"` in `server.py`
- **Completion acks**: each command is acknowledged with a `<motor> OK`
  line (`DET_POL OK`, `DET_AZ OK`); the server waits for every command it
  sent, in any order. The expected name is derived by stripping `_ABS`
  from the command head

## Run it at boot (systemd)

Create `/etc/systemd/system/ring-rotator.service`:

```ini
[Unit]
Description=Ring rotator web server
After=dev-ttyACM0.device

[Service]
ExecStart=/usr/bin/python3 /home/pi/website/server.py
Restart=on-failure
User=pi

[Install]
WantedBy=multi-user.target
```

Then:

```bash
sudo systemctl enable --now ring-rotator
```

## Test without hardware

On any machine (e.g. your Mac):

```bash
python3 server.py --simulate
curl -X POST localhost:8000/api/rotate -H 'Content-Type: application/json' -d '{"polar": 90, "azimuth": -45}'
```
