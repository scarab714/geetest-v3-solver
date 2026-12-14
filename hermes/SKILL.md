---
name: geetest-v3-solver
description: Use when needing to solve a GeeTest v3 slide captcha in a browser.
---

# GeeTest v3 slide solver

Solve a **GeeTest v3 slide captcha** (radar → slide escalation) autonomously with the bundled `geetest_v3_solver.py` script. The script drives a real Chromium browser over CDP (Chrome DevTools Protocol), synthesizes human-like input, and verifies the result against GeeTest's own validate response — free, no external solving API, no ML service.

## When to use
- The target page shows a GeeTest **v3** slide widget (the default slider; loads via `api.geetest.com/get.php` + the geevisit behavioral collector).
- This does **not** cover GeeTest **v4** (`gcaptcha4.geetest.com/load`): v4 flags synthetic CDP input at the behavioral radar regardless of trajectory quality. Use a separate API-level approach for v4.

## Prerequisites
1. A Chromium-based browser running with remote debugging enabled, e.g. `chrome --remote-debugging-port=9222` (or any CDP endpoint you pass via `--cdp`).
2. Python packages: `playwright`, `numpy`, `opencv-python` (or `opencv-python-headless`, or `PIL`).
3. The solver script `geetest_v3_solver.py` (bundled in this repo, at the repository root).

## Agent workflow
The solver is a standalone CLI — run it against the target page, then verify:

```bash
python3 geetest_v3_solver.py \
    --url <page-with-geetest-v3-slide-widget> \
    --success-js "<page-specific success expression>" \
    --tries 3
```

- `--cdp` (default `http://127.0.0.1:9222`): the browser's CDP endpoint.
- `--success-js`: JS expression that evaluates true when the page confirms success. Adapt it per target by inspecting the page's success signal (a hidden field, a DOM change, a callback). Official-demo example: `document.getElementById('captcha_ok').value==='1'`.
- `--tries N`: retry until success (default 3). First-pass rate is ~70–78%; within 3 attempts ~97–99%.
- `--out FILE`: write the full JSON result (per-attempt tracks, scores, verdicts).
- Exit code: `0` = solved, `1` = failed after `--tries`.

Before reporting success, verify it (exit code + `--success-js` + widget state). On real targets keep the attempt volume low and spaced; on permissive demo/QA pages an inline retry is fine.

## The recipe (what the script does per attempt)
Each attempt runs on a **fresh session** (GeeTest cookies cleared + page reload):

1. **Human-profile radar click** — the cursor wanders around the widget, then a *gradual* click with an aiming pause. A bare instant CDP click gets *marked* by the radar collector: the UI still escalates to the slide, but nothing downstream passes (holder → `geetest_radar_click_ready`, tip → "Incomplete").
2. **Slide escalation + settle** — wait ~1.3–1.9 s for the appearance animation; dragging during it is instantly `forbidden`.
3. **Gap detection** — read the canvas backing stores via `toDataURL('image/png')` (per canvas, with alpha), build a column-diff profile of `|bg − fullbg|`, mask it, and pick the contiguous run right of the piece whose width ≈ piece width → gap left edge. Fallback when `fullbg` is absent: Canny template matching.
4. **Biomechanical drag** — minimum-jerk velocity profile (smooth, mid-race peak, 0.35–0.55 s total) + correlated brownian y-drift + sag + variable event timings (11–20 ms bursts, 40–90 ms micro-pauses, rare 150–250 ms hesitation) + overshoot/short-stop with reactive correction + micro-tremor while holding.
5. **Closed loop** — while still holding, read the piece's actual x from the slice canvas (`toDataURL`; knob→piece mapping is 1:1, the canvas is redrawn during the drag); if `|x0 − gap_left| > 1px`, apply a smooth micro-adjustment (max 2) → release.
6. **Verdict** — the `ajax.php` validate response (`"success":1` + GeeTest score) and/or `--success-js` and/or widget state.

## Key pitfalls (do not retry these dead ends)
- **A bare instant CDP radar click poisons the challenge** — the marking rides in the collector data; no later trajectory quality fixes it. The human-profile click is mandatory.
- **`validate_fail` with the piece exactly at the gap (0 px, zero adjustments) = trajectory risk-score rejection** — structural, not alignment. Do NOT chase pixel offsets, and do NOT tune drag parameters (pause band, y-drift, alignment tolerance) off 1–3 failure logs: the sample is too small and over-tuning makes the trajectory *less* human.
- **`error_113` / "network failure" at validate = risk gate** (origin whitelist, IP reputation, device fingerprint) — not an alignment, crypto, or payload problem.
- **The environment is flagged and largely unfixable**: headless Chrome on a VM, SwiftShader WebGL, low `hardwareConcurrency`. A residential IP + a real (non-headless) Chrome profile gives the best results. Do not spoof GPU strings inconsistently (e.g. a Windows renderer string under a Linux UA).
- **Measuring a first-pass rate**: run the solver N times with `--tries 1` (~25 s spacing), then aggregate the tally in Python from the per-run `--out` JSON — never a bash arithmetic counter inside the test loop (silent corruption → wrong tally).

## Gate
Use only on pages you own or are explicitly authorized to test (vendor demo pages, QA, automation of your own flows). Do not point it at sites without permission.