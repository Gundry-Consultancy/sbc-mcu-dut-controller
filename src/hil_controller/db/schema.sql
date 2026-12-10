PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS jobs (
    id              TEXT PRIMARY KEY,
    submitted_by    TEXT NOT NULL DEFAULT '',
    repo            TEXT NOT NULL DEFAULT '',
    request_json    TEXT NOT NULL,
    secrets_profile TEXT NOT NULL DEFAULT 'bench-protomq',
    exclusive_host  INTEGER NOT NULL DEFAULT 0,
    state           TEXT NOT NULL DEFAULT 'queued',
    assigned_host   TEXT,
    assigned_device TEXT,
    result          TEXT,
    summary         TEXT,
    created_at      TEXT NOT NULL,
    started_at      TEXT,
    finished_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL REFERENCES jobs(id),
    seq         INTEGER NOT NULL,
    at          TEXT NOT NULL,
    kind        TEXT NOT NULL,  -- state | log | metric | artifact
    payload_json TEXT NOT NULL,
    UNIQUE(job_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_events_job_seq ON events(job_id, seq);

CREATE TABLE IF NOT EXISTS tokens (
    id               TEXT PRIMARY KEY,
    label            TEXT NOT NULL,
    repo             TEXT NOT NULL DEFAULT '',
    pool             TEXT NOT NULL DEFAULT 'public',
    hash             TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    revoked_at       TEXT,
    last_used_at     TEXT,
    allowed_pools    TEXT NOT NULL DEFAULT '[]',
    allowed_profiles TEXT NOT NULL DEFAULT '[]',
    default_profile  TEXT NOT NULL DEFAULT 'bench-protomq',
    capabilities     TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS hosts (
    id                  TEXT PRIMARY KEY,
    role                TEXT NOT NULL DEFAULT '',
    addr                TEXT NOT NULL DEFAULT '',
    transport           TEXT NOT NULL DEFAULT 'ssh',  -- ssh | local | none | esp-usbip-bridge
    ssh_user            TEXT NOT NULL DEFAULT 'pi',
    ssh_key_path        TEXT,
    max_concurrent_jobs INTEGER,
    capabilities_json   TEXT NOT NULL DEFAULT '[]',
    status              TEXT NOT NULL DEFAULT 'available',
    last_seen_at        TEXT,
    -- Host hardware (auto-detected over the transport, see host_hardware.py).
    -- detected = last probe; override = operator pins (override wins on read).
    hw_detected_json    TEXT,                    -- {model,cpu_model,cpu_cores,cpu_mhz,mem_total_kb,storage_total_kb}
    hw_override_json    TEXT,                    -- operator overrides, same shape, only set keys
    load_json           TEXT,                    -- {load1,load5,load15,temp_c,updated_at}
    speed_score         REAL,                    -- work-speed multiplier vs idle Pi Zero W (=1.0)
    speed_score_at      TEXT,                    -- ISO8601 of last benchmark run
    specs_detected_at   TEXT,                    -- ISO8601 of last static-spec probe
    -- esp-usbip-bridge hosts (see hosts/esp_bridge.py): HTTP API base URL
    -- (default http://<addr>) and the NAME of the env var holding its bearer
    -- token. The token value itself is never stored.
    api_url             TEXT,
    token_env           TEXT,
    -- USB power layout (see host_recovery.py "Hub-feed channels"). JSON list of
    -- solenoid channels that power a whole downstream hub, not one DUT: the
    -- controller never switches them (reboot, bring-up, probe, job power).
    hub_feed_channels_json TEXT NOT NULL DEFAULT '[]',
    -- JSON object: how to bring the host's USB tree up after a reboot
    -- ({"mode": "sequential"|"cascade", ...}); NULL = sequential.
    power_up_json       TEXT,
    -- JSON list of USB busids (e.g. ["1-1.1.1.1"], a smart hub's own
    -- controller) that no stage, route or recovery step may reset, flash, open
    -- or power-switch (see usb_protection.py).
    protected_usb_paths_json TEXT NOT NULL DEFAULT '[]',
    -- JSON object: solenoid press timings for this host's hub buttons
    -- ({"off_hold_s": 3.0, "normalise_presses": 2, "normalise_gap_s": 3.0,
    --   "pre_off_wait_s": 3.0, "on_press_s": 0.2}, any subset); NULL = defaults.
    -- See adapters/solenoid_hub.py SolenoidTiming.
    solenoid_timing_json TEXT
);

CREATE TABLE IF NOT EXISTS devices (
    id                  TEXT PRIMARY KEY,
    host_id             TEXT NOT NULL,
    kind                TEXT NOT NULL,
    model               TEXT NOT NULL DEFAULT '',
    capabilities_json   TEXT NOT NULL DEFAULT '[]',
    usb_json            TEXT,
    pool                TEXT NOT NULL DEFAULT 'public',
    status              TEXT NOT NULL DEFAULT 'available',
    serial_port         TEXT,
    flasher             TEXT,
    hub_host_id         TEXT,                    -- usbip server owning the hub (defaults to host_id)
    hub_port_path       TEXT,                    -- "1-1.1.3" sysfs/usbip bus-id
    solenoid_channel    INTEGER,                 -- MCP23017 channel for power control
    usb_serial          TEXT,                    -- iSerial default for matching across re-enums
    -- Device availability & self-rectification (see docs/device-availability.md).
    unavailable_kind    TEXT,                    -- temporary | permanent (NULL when available)
    unavailable_reason  TEXT,                    -- human string, e.g. "USB enumeration wedged"
    unavailable_since   TEXT,                    -- ISO8601 when it went unavailable
    retry_attempts      INTEGER NOT NULL DEFAULT 0,  -- self-rectify attempts on current outage
    retry_after         TEXT,                    -- ISO8601 earliest next rectification (NULL = now)
    last_checked_at     TEXT,                    -- ISO8601 of last presence/recovery probe
    build_target        TEXT,                    -- arduino-cli build-target name (e.g. "qtpy_esp32s3_n4r2")
    -- Power backend. NULL = legacy (solenoid_channel if set, else esptool reset);
    -- 'bridge-port' / 'bridge-port:force' = the esp-usbip-bridge hub port at
    -- hub_port_path on hub_host_id (see adapters/esp_usbip_bridge.py);
    -- 'um-hub' = an Unexpected Maker Smart USB Hub port (power_hub_json).
    power_control       TEXT,
    -- 1 = the availability reconciler skips its passive presence pre-check and
    -- always runs the active power probe (a presence check that can lie). See
    -- docs/device-availability.md "Presence probe".
    force_power_probe   INTEGER NOT NULL DEFAULT 0,
    -- 1 = the reconciler's power probe may switch this device's solenoid
    -- channel even when other device records share it (it power-cycles them
    -- too). Independent of force_power_probe.
    allow_shared_channel_probe INTEGER NOT NULL DEFAULT 0,
    -- power_control 'um-hub': {"url": "http://<hub>", "port": n} where n is the
    -- Unexpected Maker Smart USB Hub API port 1..6 (= USB port n+1). See
    -- adapters/um_smart_hub.py.
    power_hub_json      TEXT,
    -- Board identity read by esptool before any erase/flash/secrets write (see
    -- adapters/board_identity.py): factory MAC "aa:bb:cc:dd:ee:ff" and the
    -- esptool --chip family ("esp32s3"). NULL = not recorded (identity check
    -- off by default); a mismatch aborts the job before writing.
    mac                 TEXT,
    chip                TEXT,
    -- WipperSnapper ``Board ID`` the DUT reports in wipper_boot_out.txt and its
    -- check-in ("metroesp32s2"); verify_checkin only accepts that board's uid.
    -- NULL = learned from the job's own boot_out read.
    ws_board_id         TEXT,
    -- 0 = a power-OFF that leaves this device enumerated is only logged (a board
    -- powered from elsewhere); NULL/1 = it fails as power_control_ineffective.
    -- A stage's require_power_drop overrides it. See adapters/power_verify.py.
    require_power_drop  INTEGER,
    -- LEARNED (never seeded from or exported to the topology): did this
    -- device's last presence-checked power-OFF drop it? NULL = unknown, 1 = a
    -- verified drop, 0 = it stayed enumerated. Written by job stages, teardown,
    -- the reconciler's probe and manual power. See power_learning.py.
    power_control_effective  INTEGER,
    power_control_checked_at TEXT,
    power_control_reason     TEXT
);

-- Multi-VID/PID per device (bootloader, runtime, dfu, msc, ...).
-- Surrogate PK; uq_device_usb_ids_combo enforces dedup including NULL iserials
-- via COALESCE (SQLite UNIQUE constraints treat NULLs as distinct, which we don't want).
CREATE TABLE IF NOT EXISTS device_usb_ids (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id        TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    vid              TEXT NOT NULL,
    pid              TEXT NOT NULL,
    role             TEXT NOT NULL DEFAULT 'unknown',   -- runtime|bootloader|dfu|msc|cdc|unknown
    bcd_device       TEXT,
    description      TEXT,
    iserial          TEXT,
    first_seen_at    TEXT NOT NULL,
    last_seen_at     TEXT NOT NULL,
    learned_from_job TEXT,
    source           TEXT NOT NULL DEFAULT 'manual'     -- manual|seeder|learn-job|passive|migration
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_device_usb_ids_combo
    ON device_usb_ids(device_id, vid, pid, COALESCE(iserial, ''));
CREATE INDEX IF NOT EXISTS idx_device_usb_ids_lookup ON device_usb_ids(vid, pid);
CREATE INDEX IF NOT EXISTS idx_device_usb_ids_device ON device_usb_ids(device_id);

-- Exclusivity leases on devices / hubs. Acquired by jobs and learn-mode runs.
CREATE TABLE IF NOT EXISTS device_leases (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id     TEXT REFERENCES devices(id) ON DELETE CASCADE,
    hub_host_id   TEXT,
    job_id        TEXT,
    kind          TEXT NOT NULL,    -- exclusive_device | exclusive_hub
    acquired_at   TEXT NOT NULL,
    expires_at    TEXT,
    released_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_device_leases_active_dev
    ON device_leases(device_id) WHERE released_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_device_leases_active_hub
    ON device_leases(hub_host_id) WHERE released_at IS NULL;

CREATE TABLE IF NOT EXISTS auxes (
    id                  TEXT PRIMARY KEY,
    kind                TEXT NOT NULL DEFAULT '',
    model               TEXT NOT NULL DEFAULT '',
    capabilities_json   TEXT NOT NULL DEFAULT '[]',
    interface           TEXT NOT NULL DEFAULT '',
    observability       TEXT NOT NULL DEFAULT 'none',
    pool                TEXT NOT NULL DEFAULT 'public',
    status              TEXT NOT NULL DEFAULT 'available'
);

CREATE TABLE IF NOT EXISTS connections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    aux_id      TEXT NOT NULL,
    device_id   TEXT,
    mux_id      TEXT,
    mux_channel TEXT
);

CREATE TABLE IF NOT EXISTS cameras (
    id           TEXT PRIMARY KEY,
    host_id      TEXT,                          -- NULL for HTTP cameras; FK to hosts.id
    source       TEXT NOT NULL DEFAULT '',      -- "v4l2:0" or primary HTTP URL
    kind         TEXT,                          -- focus driver: 'pi-camera-server' | 'ip-webcam' | NULL=auto-detect from source
    model        TEXT NOT NULL DEFAULT '',
    resolution_w INTEGER,
    resolution_h INTEGER,
    fps          REAL,
    pool         TEXT NOT NULL DEFAULT 'public',
    status       TEXT NOT NULL DEFAULT 'available',
    notes        TEXT,
    streams_json TEXT                           -- [{url, type}, ...] for multi-stream
);

-- Per-device ROI in camera pixel space; admin-editable without a git commit.
-- The ROI is FRAME-RELATIVE: x/y/w/h are pixels in a frame of size
-- (roi_frame_width x roi_frame_height) — the exact image the ROI was drawn on.
-- Consumers scale by target_dims / roi_frame_dims, so the same ROI works against
-- any capture resolution (warm vs sensor-native full-res) or re-FOV'd camera.
CREATE TABLE IF NOT EXISTS camera_rois (
    device_id        TEXT PRIMARY KEY,
    camera_id        TEXT NOT NULL REFERENCES cameras(id),
    x                INTEGER NOT NULL,
    y                INTEGER NOT NULL,
    w                INTEGER NOT NULL,
    h                INTEGER NOT NULL,
    roi_frame_width  INTEGER,                       -- frame W the ROI was calibrated against
    roi_frame_height INTEGER,                       -- frame H the ROI was calibrated against
    source           TEXT NOT NULL DEFAULT 'manual', -- 'qr_auto' | 'yellow_box' | 'manual'
    confidence       REAL,
    updated_at       TEXT NOT NULL
);

-- Physical peripheral hardware attached to DUTs (displays, sensors, etc.)
CREATE TABLE IF NOT EXISTS peripherals (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL DEFAULT 'display',   -- display | sensor | actuator | ...
    model       TEXT NOT NULL DEFAULT '',
    product_url TEXT,                              -- e.g. https://adafru.it/5483
    specs_json  TEXT,                              -- {"resolution": "240x135", ...}
    notes       TEXT
);

-- Many-to-many: which peripherals are attached to which DUT
CREATE TABLE IF NOT EXISTS device_peripherals (
    device_id     TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    peripheral_id TEXT NOT NULL REFERENCES peripherals(id) ON DELETE CASCADE,
    PRIMARY KEY (device_id, peripheral_id)
);

CREATE TABLE IF NOT EXISTS assets (
    id          TEXT PRIMARY KEY,
    filename    TEXT NOT NULL,
    path        TEXT NOT NULL DEFAULT '',
    url         TEXT,
    size_bytes  INTEGER NOT NULL DEFAULT 0,
    kind        TEXT NOT NULL DEFAULT 'firmware',  -- firmware | log | artifact
    job_id      TEXT,
    created_at  TEXT NOT NULL,
    purge_at    TEXT,
    purged_at   TEXT
);

CREATE INDEX IF NOT EXISTS idx_assets_job ON assets(job_id);
CREATE INDEX IF NOT EXISTS idx_assets_kind ON assets(kind);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    event       TEXT NOT NULL,
    subject     TEXT NOT NULL DEFAULT '',
    repo        TEXT NOT NULL DEFAULT '',
    entity_id   TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}'
);
