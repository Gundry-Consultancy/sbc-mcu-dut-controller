### 🔆 Brighter camera proof (re-run)

The earlier proof came out very dark. Root cause: the `capture_display` capture
was **6000 µs @ gain 1.0** — far too dim for the self-lit i8080 TFT on an
otherwise dark bench — and the ROI was loose, so the lit panel was a small dim
patch in a mostly-black crop. White-balance was uncontrolled (imx708 green cast).

Tuned on real hardware (csi-rpi-hil006 imx708) by sweeping exposure / autofocus /
white-balance against the live panel:

- **Exposure 32000 µs, gain 3.0** (was 6000 µs / 1.0)
- **Autofocus converged at 1.40 dioptre, then locked to manual** — continuous AF
  drifted during the still grab and blurred the text
- **White-patch white balance** on the crop (off the lit text) — neutralises the
  green cast; the camera-server itself ignores WB query params
- **Tighter ROI** `1270,770,235,135 @2304` (scales to the 4608 full-res frame)

Re-run end-to-end through the HIL pipeline (flash → v2 check-in → inject display
Add + Write → capture):

```
CHECKIN_VERDICT ok=true uid=lilygo-t-display-s321621634 proto=v2
INJECT_VERDICT published=true kind=display_add_i8080 resp={'status': 'OK'}
INJECT_VERDICT published=true kind=raw (display Write) resp={'status': 'OK'}
DISPLAY_CAPTURE_VERDICT saved=... exposure_us=32000 gain=3.0 focus=1.400 wb=yes frame=4608x2592 cropped=yes
```

![LilyGo T-Display-S3 i8080 ST7789 — bright HIL camera proof](https://github.com/tyeth-ai-assisted/adafruit-Adafruit_Wippersnapper_Arduino/releases/download/hil-proof/lilygo-tdisplay-s3-bright.jpg)

The panel clearly shows the status bar + `LilyGo T-Display-S3 / WipperSnapper v2 /
i8080 ST7789 / HIL camera proof OK`. Capture defaults updated in
`.github/scripts/hil_lilygo_display.py` and the controller `capture_display` stage.

> **Caveat (2026-12-10):** these values were tuned before the camera-server
> manual-exposure fix (matrix infra #11). Until then the `?full=1&exposure=…`
> still was grabbed before the manual controls took effect. On the imx519 it
> was always auto-exposed, and the controls only landed on later frames. The
> 6000/1.0 vs 32000/3.0 difference above may partly be AE run-to-run variation
> plus the tighter ROI. Re-verify with one `capture_display` per panel type
> after deploying the fix. The responses now carry `X-Exposure-Us` /
> `X-Analogue-Gain`, so the applied values are visible. Expect a bright TFT to
> need *less* than 32000/3.0 once it is genuinely manual. For the backlit
> character LCD (Metro S2 16x2 on rpi-hil003), the readable AE warm frame ran
> at ~33 ms / gain 6. A frame at 1.5 ms / gain 1 is near-black, and the white
> stills were AE at 250 ms / gain 6.
