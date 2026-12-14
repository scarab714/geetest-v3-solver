# GeeTest v3 Slide Solver

Autonomous solver for the **GeeTest v3 slide captcha** (radar → slide escalation), driving a real browser over CDP. Free, no external solving API, no ML service — pure in-browser computer vision + biomechanical input synthesis.

Validated on the official demo page ([solvecaptcha.com/demo/geetest](https://solvecaptcha.com/demo/geetest)): **~70–78% first-pass** success (repeated measurements: 7/9 then 7/10, GeeTest risk scores 4–7 — stable range), **~97–99% within 3 attempts** with retry. Report the two rates separately — the impression of a "flawless" solver comes from the with-retry rate, not the first-pass rate.

## How it works

Each attempt runs on a **fresh session** (GeeTest cookies cleared + page reload):

1. **Human-profile approach** — the cursor wanders around the widget, then a gradual radar click. A bare synthetic click gets the challenge *marked* by the radar collector: the UI still escalates to the slide, but nothing downstream passes.
2. **Slide escalation + settle** — the widget animates its appearance (~1.3–1.9 s). Dragging during the animation is instantly `forbidden`. The solver waits until the knob and piece positions stop changing.
3. **Gap detection** — reads the canvas backing stores via `toDataURL('image/png')` (per canvas, *with* alpha; element screenshots composite the stacked canvases and are useless). Builds a column-diff profile of `|bg − fullbg|`, masks it, and picks the contiguous run right of the piece whose width ≈ piece width → gap left edge. Fallback when `fullbg` is absent: Canny template matching.
4. **Biomechanical drag** — minimum-jerk profile with overshoot/short-stop, correlated brownian y-drift + sag, variable 9–15 ms event spacing, micro-pauses, and reactive corrections. Then a **closed loop**: while still holding the button, the solver reads the piece's actual x position from the slice canvas (knob → piece mapping is 1:1) and applies a smooth micro-adjustment if it is more than 1 px off the gap.
5. **Verdict** — polls the `ajax.php` validate response (`"success":1` + GeeTest score) captured from the network, plus an optional page-level success expression (`--success-js`).

## Why the naive approaches fail

- **Instant CDP click** → the radar marks the click; the challenge is poisoned via collector data even if the drag is pixel-perfect afterwards.
- **Dragging during the appearance animation** → instant `forbidden`.
- **`error_113` / "network failure" at validate** is a *risk gate* (origin whitelist, IP reputation, device fingerprint) — **not** an alignment problem. The server oracle is unambiguous: wrong distance → `{"message":"fail"}` (it decrypted and checked the answer); correct distance + rejection → gate.
- The "accumulated state, a reload fixes it" theory is **false**: a fresh page + cleared cookies still hits the gate on the first validate when the attempt profile is marked. The working protocol is **one attempt per fresh session**, with delayed retries between attempts.

## Usage

```bash
python3 geetest_v3_solver.py \
    --url https://solvecaptcha.com/demo/geetest \
    --success-js "document.getElementById('captcha_ok').value==='1'" \
    --tries 3
```

| Option | Description |
|---|---|
| `--url` | page URL hosting the GeeTest v3 slide widget (required) |
| `--cdp` | browser CDP endpoint (default `http://127.0.0.1:9222`) |
| `--tries` | max attempts until success (default 3) |
| `--spacing` | seconds between attempts (default 25) |
| `--wait` | initial wait after page load, seconds (default 7) |
| `--success-js` | JS expression evaluated in a loop; true when the page confirms success |
| `--out` | write the full JSON result (per-attempt tracks, scores, verdicts) to a file |
| `--keep-open` | keep the tab open after the run (default: closed) |
| `--quiet` | log to stdout only |

Exit code: `0` = solved, `1` = failed after `--tries` attempts.

## Requirements

- A Chromium-based browser running with remote debugging enabled (e.g. `chrome --remote-debugging-port=9222`). The solver connects to it with Playwright's `connect_over_cdp` — **no browser download**.
- Python packages: `playwright`, `numpy`, `opencv-python`.

## Using it with Hermes (agent option)

The solver is designed to be driven by an agent. This repo bundles a **Hermes skill** — [`hermes/SKILL.md`](hermes/SKILL.md) — that teaches a [Hermes](https://hermes-agent.nousresearch.com/docs) agent (or any CDP-capable agent) to solve the widget end-to-end: attach to your Chrome over CDP, run the solver against the target page, retry, and verify the result before reporting it.

To use it with Hermes:

1. Create a skill folder (e.g. `~/.hermes/skills/geetest-v3-solver/`) containing `SKILL.md` (from `hermes/`) and `geetest_v3_solver.py` (from the repo root) — the skill references the script by name.
2. Make sure Chrome is running with `--remote-debugging-port=9222` and the Python deps above are installed.
3. Ask the agent to *"solve the GeeTest v3 on `<page>`"* — it invokes the solver, retries within `--tries`, and reports success only after verification.

The skill carries the full recipe (human-profile radar click, biomechanical drag, closed loop), the pitfalls, and the verification/ethics gate, so the agent doesn't have to rediscover them. The standalone CLI above works without Hermes — the skill is optional convenience, not a requirement.

## Scope & ethics

Built and validated against the vendor's own public demo page, which exists precisely for integration testing. Use it only on pages you own or are explicitly authorized to test (security research, QA, automation of your own flows). Do not point it at sites without permission.