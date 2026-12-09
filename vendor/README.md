# Vendored repositories

These are git submodules. They are the upstream sources of truth for
the three external pieces the controller integrates with. Source code
in `src/hil_controller/` may *parse* or *invoke* files here but never
edits them in place — fixes go upstream via a normal PR to the
relevant submodule, then this repo bumps the pinned commit.

| Path                            | Origin                                                                                                                                   | Upstream / mirror                                                                                          | Tracked branch        | Role |
|---------------------------------|------------------------------------------------------------------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------|-----------------------|------|
| `vendor/protomq`                | [`adafruit/protomq`](https://github.com/adafruit/protomq)                                                              | fetch from upstream; push only to fork [`tyeth/protomq`](https://github.com/tyeth/protomq)                  | `main`                | ProtoMQ broker + JS frontend + per-board demo scripts in `scripts/*.json`. JSONs are the current source of truth for board↔display wiring; the controller's topology importer reads them. |
| `vendor/usbip-autoattach`       | [`Gundry-Consultancy/sbc-mcu-dut-autoattach`](https://github.com/Gundry-Consultancy/sbc-mcu-dut-autoattach)                                            | —                                                                                                          | `main`                | Server-side udev autobind rule + client-side reconciliation loop that survives device resets without manual reattach. Used by the controller's USB-IP adapter. |
| `vendor/hil-detection`          | [`Gundry-Consultancy/sbc-mcu-dut-detection`](https://github.com/Gundry-Consultancy/sbc-mcu-dut-detection)                                                  | —                                                                                                          | `main`                | The existing HIL bench scripts and pytest suites (`tests/test_circuitpython.py`, `test_micropython.py`, `test_wippersnapper.py`), plus `references/hardware.md` (the hand-maintained topology map) and `usb_hub.py` / `pico_hil_flash.sh`. The conftest's SSH-from-orchestrator-into-HIL-host pattern is the architectural prototype the controller formalises (see `docs/ARCHITECTURE.md` §11.2 and the M3.5/M4 milestones in §16). Password auth in the conftest gets dropped during the M4 cutover — the `RPI_PASSWORD` constant (value not duplicated in this repo's docs) is replaced with a `HIL_BENCH_TOKEN`-driven lookup (OQ8); key-based `pi`-user access is already set up on every HIL host. |
| `vendor/wippersnapper-arduino`  | [`adafruit/Adafruit_Wippersnapper_Arduino`](https://github.com/adafruit/Adafruit_Wippersnapper_Arduino) | fetch from upstream; push only to fork [`tyeth/adafruit-Adafruit_Wippersnapper_Arduino`](https://github.com/tyeth/adafruit-Adafruit_Wippersnapper_Arduino) | `migrate-api-v2`      | Microcontroller-side WS firmware (ESP32/SAMD51/RP2040). The `migrate-api-v2` branch is the active V2-line; `examples/secrets-examples/secrets-wifi.json` was the source for the bench secret template in this repo's `examples/`. |

A fifth submodule for the **Python** Wippersnapper variant (SBC
client, currently private/unreleased) is intentionally absent. The
existing `vendor/protomq/scripts/*.json` carry enough wiring info for
both variants because the per-board demos cover both microcontroller
and Pi targets. When the Python repo opens up, add it here on the
`displays-v2` branch and re-run `git submodule update --init
--recursive` to pull in its protomq + wippersnapper-protobufs
sub-submodules.

## First-time setup

After cloning this repo:

```bash
git submodule update --init --recursive
./scripts/setup-submodules.sh
```

The setup script wires per-submodule remote config that `.gitmodules`
can't express:

- **`vendor/protomq`** — `origin` fetches from `adafruit/protomq` but
  has a single push URL, `tyeth/protomq`. A `git push` from inside the
  submodule lands on the fork only. Upstreaming to `adafruit/protomq` is
  a separate, deliberate PR: `tyeth/protomq` is a fork of
  `AdafruitInternalDev/protomq`, not of `adafruit/protomq`, so that PR's
  branch has to be pushed explicitly (by URL) into `adafruit/protomq`'s
  network.
- **`vendor/wippersnapper-arduino`** — same pattern: `origin` fetches
  from `adafruit/Adafruit_Wippersnapper_Arduino` and pushes only to
  `tyeth/adafruit-Adafruit_Wippersnapper_Arduino`. The script also
  removes the `upstream` remote that older versions added (origin
  already fetches from upstream).

Neither submodule ever pushes straight to an `adafruit/*` repo.

Both configs live in the submodule's local `.git/config` (not
version-controlled), so each fresh clone needs to run the script
once. It's idempotent — safe to re-run.

## hil-detection → controller adapter map (M3.5 / M4)

`vendor/hil-detection/` is a working bench tool in its own right; the
controller's M3.5/M4 adapter chain (`src/hil_controller/adapters/`)
formalises and wraps each piece behind a uniform `FlasherProtocol`
interface so jobs can drive the bench from the controller, not from a
shell on `rpi-displays`. The mapping:

| hil-detection asset                         | Controller adapter (this repo)                                            | Milestone |
|---------------------------------------------|---------------------------------------------------------------------------|-----------|
| `usb_hub.py` (MCP23017 / 0x20)              | `adapters/solenoid_hub.py` — `SolenoidHubAdapter`                          | M3.5      |
| `usb_hub.py` SAMD51 double-tap profile      | `SolenoidHubAdapter.samd51_uf2()`                                          | M3.5      |
| `circuitpython/solenoid_controller.py` HTTP API | reachable through `SolenoidHubAdapter` as an alternative transport on `rpi-displays` (the CircuitPython solenoid web API ships independently of the Python `usb_hub.py` driver) | M3.5      |
| `scripts/pico_hil_flash.sh` step 5 (`picotool load`) | `adapters/flashers/picotool.py` — `PicotoolFlasher`                  | M4        |
| `scripts/pico_hil_flash.sh` steps 3a/3b/3c (BOOTSEL entry chain) | `adapters/reset_strategy.py` — `PicotoolForceReset` + `SerialOneShot1200` + `MachineBootloaderRepl` | M4 |
| (future-target esptool in `scripts/pico_hil_flash.sh` step 4 comment) | `adapters/flashers/esptool.py` — `EsptoolFlasher`               | M3.5      |
| (future-target bossac in `scripts/pico_hil_flash.sh` step 4 comment)  | `adapters/flashers/bossac.py` — `BossacFlasher` (SAMD51/SAMD21) | M4        |
| `scripts/serial_monitor.py`                 | `adapters/serial_capture.py` — `SerialCaptureAdapter`                      | M3.5      |
| `tests/conftest.py` SSH pattern + `RPI_PASSWORD` constant | `hosts/ssh.py` (`SSHTransport`, M3 — key auth only) + OQ8 cleanup PR upstream  | M3 / M4   |

Edits to `hil-detection` itself go upstream via PR against
`Gundry-Consultancy/sbc-mcu-dut-detection` and a pin bump here; this repo never
hot-patches submodule files in place.

## Updating submodule pins

To pull the latest commit on each submodule's tracked branch:

```bash
git submodule update --remote --recursive
git add vendor/
git commit -m "vendor: bump submodule pins"
```

To work on a submodule and push the change:

```bash
cd vendor/protomq
git checkout main                      # submodules are checked out detached by default
# ... make edits, commit ...
git push                                # goes to the tyeth/protomq fork only
cd ../..
git add vendor/protomq                  # bump the pin in this repo
git commit -m "vendor: bump protomq pin"
```
