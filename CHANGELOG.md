# Changelog

## bh-0.6

- Each processed dive now gets one folder named for its UTC start date and
  dive name, such as `DORIS/2026-12-09_DorisHawaiiDock3/`. Videos, photos and
  the telemetry CSV sit at its top level, without the `radcam_` prefix. All
  logs go in a `System Logs` folder, split into autopilot, telemetry,
  dive_record, camera, kernel and extension subfolders. Recordings wait in
  `DORIS/Unprocessed/` until processing has verified copies of them.
- Recording and processing work without a flash drive. The same tree is built
  under `userdata/DORIS` on the vehicle, and processing again with a stick
  moves it across. The recorder now checks that the stick's mount point is
  actually mounted, so it no longer writes into a bare `/mnt/usb` folder on
  the SD card. It also refuses to start, or stops cleanly, when the SD card
  falls below 4 GB free. The home screen warns before deploying without a
  flash drive.
- Autopilot logs archived with a dive stop at the dive's end. The dive record
  now saves the autopilot's log number when the dive closes, so reprocessing
  later no longer sweeps in every arm cycle since. Dives closed before this
  change are cut at the first log still being written after the dive ended.
- The hotspot DNS server for `doris.local` is no longer restarted every 30
  seconds. The watchdog's liveness check used `kill -0`, which fails for a
  `pi` user against dnsmasq running as `nobody`, so it always looked dead.
- The time-sync state moved to `configurations/.timesync_state`. As
  `timesync_state.json` it was listed as a deployment configuration and logged
  `Skipping invalid config file` every few seconds. The old file is read once
  and removed.
- The Pi rail alarm fires only on low EXT5V or a current undervolt/throttle
  flag. The flags `vcgencmd get_throttled` latches since boot are logged once
  when they change, instead of an alarm every 30 seconds until reboot.
- Bench mode is removed. Every AGT shutdown request is now honored: BlueOS
  disarms, closes the dive, sends `PWR_ACK` and powers off. The AGT card
  toggle, the `/api/v1/artemis/shutdown-policy` routes and the
  `DORIS_AGT_SHUTDOWN_ENABLED` setting are gone.
- RadCam Spy session logs are downloaded from the extension's
  `/api/logs/<name>/download` route; the bare route only accepts DELETE.

- Recovery remains armed until the AGT finishes its three-minute surface dwell
  and asserts `PWR_SHDN`. This keeps ArduPilot's MCAP and BIN logs open for the
  full dwell. BlueOS then commands and verifies disarm before quiescing the
  dive and syncing storage. It repeats `PWR_ACK` until the AGT publishes
  `PWR_STAGE=2`, then requests host poweroff; a failed or unconfirmed
  acknowledgement leaves payload power on for another retry. AGT firmware
  compatibility remains an early preflight warning but no longer gates a live
  shutdown request when the AGT is publishing a fresh safe-shutdown capability.

- Recovery now uses an explicit terminal keepalive path. A pool dive recorded
  only two `STATE=4` reports before ArduPilot disarmed and its MCAP recorder
  stopped. The AGT now latches the first valid post-dive recovery report to
  start the powered surface dwell, while Lua continues publishing telemetry
  every 500 ms. Terminal actions and `DORIS_START` persistence run once instead
  of on every terminal tick.

- Surface shutdown now has one authority: Lua continuously publishes terminal
  `STATE=4`, the AGT keeps the payload and MCAP logging alive for three minutes,
  then `PWR_SHDN=1` tells BlueOS to quiesce, sync, ACK, and halt. Lua no longer
  closes the dive on its first recovery tick; the shutdown service recovers the
  camera bottom mode from the saved configuration snapshot when it closes the
  dive after the dwell.
- Automatic payload shutdown is now the deployment default and no longer
  requires the release actuator to be wired to the AGT. A persistent **Bench
  mode** toggle on the AGT sensor card still quiesces the dive but withholds
  `PWR_ACK` and host poweroff, leaving the payload powered for testing.

- The AGT's serial port is now the extension's responsibility rather than a
  setup step someone has to remember.  The AGT reaches ArduPilot over an
  ordinary MAVLink serial link that `ardupilot-manager` hands to the autopilot
  as port G (SERIAL6, which the frame already configures for MAVLink2 at
  57600).  Because the frame also sets `GPS_TYPE=14`, position arrives as
  `GPS_INPUT` over that same link, so the port carries the AGT's GPS, its
  release named floats and the safe-surface handshake together.
  `ardupilot-manager` records the device by its `/dev/serial/by-path` name,
  which encodes the physical USB socket; a Pi 5 puts its USB-2 and USB-3
  sockets behind different host controllers, so moving the plug renames the
  device, the saved entry points at nothing, and the entry is dropped without
  a word in any log.  One vehicle dived with no AGT telemetry at all and the
  only visible symptom was a blank tile.  Startup now checks that port G
  resolves to the AGT and repairs it when it does not, recording the
  `/dev/serial/by-id` name, which follows the adapter rather than the socket.
  Writing that configuration restarts the autopilot, so it is only written
  when the mapping is genuinely broken: an entry that already resolves to the
  AGT is left alone whatever it is called, and the repair is skipped outright
  while a dive record is open or the vehicle is armed.  Ports other than the
  AGT's are passed through untouched, and a port list that comes back empty is
  refused rather than completed from here, since the Navigator's own UARTs
  cannot be reconstructed from this end.

- A named float's name now ends at its terminator instead of absorbing the
  padding behind it.  The field is a fixed ten characters and a sender is free
  to leave anything in the bytes past the terminator; AGT firmware through
  v0.3.0 left fragments of the adjacent string literals there, sending
  `AGT_CAP\0RE`, `REL_STAT\0P` and `PWR_SHDN\0v`.  Deleting every NUL rather
  than truncating at the first turned those into `AGT_CAPRE`, `REL_STATP` and
  `PWR_SHDNv`, so every message in the safe-surface protocol was dropped as
  unknown: no capability advertisement, no release status, and the AGT release
  path shown as unavailable while the AGT was announcing it once a second.  AGT
  v0.3.1 clears its padding and is the actual fix, but truncating is what the
  wire format means and it cannot be broken by a sender that does not.

- `doris.lua` loads on the vehicle again.  ArduPilot vendors Lua with `MAXVARS`
  lowered from upstream's 200 to 100, so the 107 locals this chunk had grown to
  compiled fine on a desktop Lua and were rejected on the autopilot with
  `doris.lua:894: too many local variables (limit is 100) in main function near
  'ipcam_start'`.  That line is where the count crossed 100, not where anything
  is wrong, which is why the message pointed at unrelated camera code.  The 29
  `DORIS_*` `Parameter` handles now live in one `prm` table instead of a local
  apiece, putting the chunk at 79 of 100.  Parameter names, indices and defaults
  are untouched, so existing parameter files still load.  A test now counts the
  chunk's locals and fails while there are still ten slots left, since the count
  had sat at 99 and the next feature to land was always going to break it.

- Deploying `doris.lua` no longer writes through the live file.  The copy
  truncated the script the autopilot reads and streamed ~75 KB back into it, so
  a script load landing inside that window compiled whatever prefix was on disk
  and failed with a syntax error at an arbitrary line.  A concurrent reader was
  measured observing the destination at zero bytes.  Since the file is only
  rewritten when its hash changes, this could only surface on the first boot
  after an upgrade.  The script is now written beside its destination and renamed
  into place, so a reader sees either the whole old file or the whole new one.
  This was found while chasing the local-variable failure above and is a real
  race, but it was not that failure's cause.

- Surfacing no longer waits on a GPS fix.  `ASCENT` previously ended only when a
  3D fix arrived alongside shallow depth, and measured over four dives that fix
  took 17 s, 6.8 min, 30.4 min, and 38.7 min after the vehicle was already
  floating, with `RECOVERY` following within a second every time.  A fix was the
  sole thing gating the end of the mission.  The fix remains the fast path, but
  depth alone now also qualifies: every sample in a `DORIS_SRF_SEC` window
  (default 30 s) must be shallower than `DORIS_SRF_DPT` (default 1.5 m), and the
  window must span at least 0.02 m so a frozen depth channel — which reads
  shallow and perfectly steady, exactly like floating — cannot qualify.  Across
  146 surface windows the quietest still held 0.070 m of spread.
- Added `DORIS_SRF_DPT` and `DORIS_SRF_SEC` as parameters 39 and 40, and grew
  the `DORIS_` table from 38 to 40 slots.  Existing indices are unchanged, so
  saved parameter files stay valid.
- EKF vertical velocity is deliberately not used for surface detection.  It
  remains the right signal for the sustained-ascent check, but at the surface it
  drifts badly: averaged over 30 s it implied up to 17.3 m of vertical travel
  while depth moved at most 0.36 m.
- Mirrored the drop-weight release to both controllers.  Lua remains the
  mission-policy owner: it drives the Navigator relay on `DORIS_RELAY_CH` and
  publishes the requested state as MAVLink `NAMED_VALUE_FLOAT RELAY` every
  500 ms, which AGT firmware v0.3.0 or newer uses to drive its own output.  The
  same software therefore runs on legacy Navigator-wired systems and on
  AGT-wired systems.
- Added AGT capability, physical release state, and mismatch status to the
  backend, and replaced the mission-start gate with a two-path check: a mission
  is blocked only when neither release path is usable, and a single degraded
  path is reported as a warning.
- Added a source-validated AGT shutdown handshake. Host shutdown is enabled by
  default for deployments and can be persistently disabled with the AGT-card
  Bench mode toggle. Release-path readiness is evaluated separately.
- Kept the DORIS frame at profile v6 (`RELAY1_FUNCTION=1`, `RELAY1_PIN=14`,
  `SERVO14_FUNCTION=-1`), so upgrading does not change autopilot parameters or
  disturb an existing installation.
- Fixed frame re-application so a future frame version bump is applied to
  systems that already have an older profile recorded.
- Deferred all post-dive processing behind a **Process Dive** button on the
  Previous Dives page.  Reaching the surface now only quiesces the dive: the
  recorder is stopped so the last video segment closes cleanly, the dive stamp
  and bottom mode are recorded, and the dive is closed and marked pending.  That
  runs in seconds instead of minutes, which matters because the AGT holds
  payload power up until it completes.  Video building, USB copies, and
  telemetry parsing now happen on deck, when an operator asks for them.
- The processing job reports each step separately so a run is visible while it
  happens, copies the telemetry `.mcap`, autopilot BIN logs, videos, photos,
  extension logs, RadCam Spy session logs, and the dive record to the USB stick,
  verifies every copy, and only then declares the stick safe to remove.  Steps
  that need a USB stick are skipped rather than failed, so processing without
  one still builds videos and enriches the dive record.
- Raw `.ts` video segments now survive until the MP4s built from them have been
  verified, instead of being deleted as soon as ffmpeg reported success.
- Fixed dives being recorded as **cancelled** after a successful mission.
  Closing a dive previously happened only inside the `/dive/status` poll, which
  requires a browser to be open and which sees neither an active nor a completed
  mission once the AGT has cut power and the operator has power cycled on deck.
  Recovery is now witnessed by the backend, both when Lua reports it and from
  the MAVLink stream, and the dive record is closed at that point.
- Dive records and mission state are written atomically, so a power cut cannot
  leave a truncated file that is unreadable on the next boot.
- USB verification now compares each copy against its source size instead of
  rejecting anything empty.  A log that the source system left empty is not a
  failed copy, and treating it as one failed the whole run at the last step
  after every file had already been written.  Truncated copies are still caught.
- RadCam Spy collection skips sessions that were opened but never written, and
  matches session filenames exactly rather than looking for any date-like run of
  digits in the name.
- `.ndjson` counts as a data file, so collected RadCam Spy logs appear in the
  Data tab rather than sitting unlisted on the stick.

### RadCam Spy logs

Collecting RadCam Spy session logs prefers a read-only bind mount and falls back
to that extension's HTTP API when the mount is absent.  To enable the mount, add
this to the Doris extension's Custom Settings under `HostConfig.Binds`:

```
"/usr/blueos/extensions/radcam-spy:/tmp/storage/radcam_spy:ro"
```

Without it, the logs are still collected whenever RadCam Spy is running; if it
is stopped and unmounted, that step reports skipped and the rest of the job
proceeds.

### Wiring compatibility

Both controllers command the release, but only one may be wired to the
actuator.  Never connect the release actuator to both Navigator SERVO14 and AGT
Relay 2: two independent outputs driving one relay input is not a supported
electrical configuration.

- Legacy systems: leave the actuator on Navigator SERVO14 and keep
  `DORIS_RELAY_CH=0`.  The AGT release request is harmless because its output
  is unwired, and older AGT firmware simply ignores the `RELAY` message.
- AGT-wired systems: move the actuator to AGT Relay 2, flash AGT firmware
  v0.3.0 or newer, and set `DORIS_RELAY_CH=-1` to leave the Navigator output
  idle.  Only this configuration may enable `DORIS_AGT_SHUTDOWN_ENABLED`.

The two paths do not release on identical timing.  Lua de-energizes the
Navigator relay as soon as it confirms a sustained ascent, while the AGT holds
its output until the release minimum hold time has elapsed and it has
independently qualified the surface.
