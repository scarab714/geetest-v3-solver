#!/usr/bin/env python3
"""geetest_v3_solver.py — Autonomous GeeTest v3 (slide) solver — PRODUCTION.

Per-attempt pipeline (fresh session: GeeTest cookies cleared + reload):
  1. page load + widget wait
  2. human-profile wandering + gradual radar click (a bare CDP click poisons the challenge)
  3. slide escalation + settling (~1.3-1.9s: dragging during the animation = forbidden)
  4. gap detection: bg-vs-fullbg column diff (run ~= piece width);
     Canny template-matching fallback when fullbg is absent
  5. biomechanical minimum-jerk drag (correlated brownian y-drift + sag, variable
     9-15ms timings + micro-pauses, overshoot/short-stop + reactive correction)
     IN CLOSED LOOP: hold -> read the piece x0 from the canvas (slice toDataURL;
     knob->piece mapping is 1:1, canvas redrawn during the drag) -> smooth
     micro-adjustment when |x0-gap_left|>1px (max 2) -> release
  6. verdict: ajax.php validate response ("success":1 + score) and/or --success-js
     and/or widget state (113/fail = this attempt failed)

Validated on repeated test chains (13->14/12/2026) against
solvecaptcha.com/demo/geetest: ~70-78% first-pass (7/9 then 7/10, scores
4-7), ~97-99% within 3 attempts with retry. Report the two rates
separately - a recent "perfect" run is the with-retry rate, not first-pass.

Usage:
  python3 geetest_v3_solver.py --url <page-with-geetest-v3-slide-widget> [options]

Options:
  --cdp URL        browser CDP endpoint (default http://127.0.0.1:9222)
  --tries N        max attempts until success (default 3)
  --spacing S      seconds between attempts (default 25)
  --wait S         initial wait after load, seconds (default 7)
  --success-js JS  JS expression evaluated in a loop, true when the page confirms
                   success. Demo example:
                   "document.getElementById('captcha_ok').value==='1'"
  --out FILE       write the full JSON result here
  --keep-open      keep the tab open after the run (default: closed)
  --quiet          log to stdout only (no log file)

Dependencies: playwright (connect_over_cdp — NO browser download), numpy,
opencv (cv2). Run with a Python interpreter that provides them.

Demo example:
  python3 geetest_v3_solver.py --url https://solvecaptcha.com/demo/geetest \
      --success-js "document.getElementById('captcha_ok').value==='1'" --tries 3

Exit code: 0 = solved, 1 = failed after --tries attempts.
"""
import argparse, base64, json, math, os, random, re, statistics, sys, time

import numpy as np
import cv2
from playwright.sync_api import sync_playwright

MOUSE = [0.0, 0.0]
LOGF = None


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    if LOGF:
        with open(LOGF, "a") as f:
            f.write(line + "\n")


def _g(s):
    return random.gauss(0, s)


# ================= Canvas / gap detection =================
def canvas_png(page, sel):
    d = page.evaluate("""(sel)=>{const c=document.querySelector(sel);
        if(!c||!c.getContext)return null; try{return c.toDataURL('image/png');}catch(e){return 'ERR:'+e;}}""", sel)
    if not d or not d.startswith("data:"):
        return None
    return base64.b64decode(d.split(",", 1)[1])


def _decode(b):
    return cv2.imdecode(np.frombuffer(b, np.uint8), cv2.IMREAD_UNCHANGED)


def gap_distance(bg_png, slice_png, fullbg_png=None):
    """Returns (dist, gap_left, piece_left, method) or None."""
    sl = _decode(slice_png)
    ys, xs = np.where(sl[:, :, 3] > 40) if (sl.ndim == 3 and sl.shape[2] == 4) \
        else np.where(cv2.cvtColor(sl, cv2.COLOR_BGR2GRAY) > 18)
    if len(xs) == 0:
        return None
    x0, x1 = int(xs.min()), int(xs.max())
    piece_w = x1 - x0 + 1
    bg = _decode(bg_png)[:, :, :3]
    if fullbg_png is not None:
        full = _decode(fullbg_png)[:, :, :3]
        prof = np.abs(bg.astype(int) - full.astype(int)).sum(2).mean(0)
        mask = prof > prof.max() * 0.30
        runs, i, n = [], 0, len(mask)
        while i < n:
            if mask[i]:
                j = i
                while j < n and mask[j]:
                    j += 1
                runs.append((i, j - 1)); i = j
            else:
                i += 1
        cand = [(a, b) for (a, b) in runs if a > x1 - 2 and (b - a + 1) >= max(12, piece_w * 0.45)]
        if cand:
            a, b = min(cand, key=lambda r: abs((r[1] - r[0] + 1) - piece_w))
            return int(a) - x0, int(a), x0, f"diff(w={b - a + 1})"
    # fallback: Canny template matching
    y0, y1 = int(ys.min()), int(ys.max())
    tmpl = sl[y0:y1 + 1, x0:x1 + 1, :3]
    res = cv2.matchTemplate(cv2.Canny(bg, 100, 200), cv2.Canny(tmpl, 100, 200), cv2.TM_CCOEFF_NORMED)
    _, mx, _, loc = cv2.minMaxLoc(res)
    return int(loc[0]) - x0, int(loc[0]), x0, f"canny(score={mx:.2f})"


def read_piece_x0(page, sel=".geetest_canvas_slice"):
    """Actual x position of the piece on the slice canvas (None if absent)."""
    sl = canvas_png(page, sel)
    if not sl:
        return None
    img = _decode(sl)
    if img is None or img.ndim != 3 or img.shape[2] != 4:
        return None
    ys, xs = np.where(img[:, :, 3] > 40)
    if len(xs) == 0:
        return None
    return int(xs.min())


# ================= Biomechanical trajectory =================
def make_track(distance):
    """Validated minimum-jerk profile (7/9): overshoot/short-stop + reactive
    corrections; brownian y-drift + sag; variable timings + micro-pauses."""
    pts = []
    dts = []
    ys = []
    t = 0.0
    x = 0.0
    y_state = 0.0
    x_state = 0.0

    def emit(xx, yy, tt):
        pts.append([round(xx, 1), round(yy, 1), int(tt)])
        ys.append(yy)

    def y_update(dx):
        nonlocal y_state
        y_state = max(-4.5, min(4.5, y_state * 0.90 + _g(0.35)))
        droop = max(0.0, min(1.3, dx * 0.18))
        return y_state + droop + _g(0.12)

    def step_dt():
        dt = random.uniform(9.0, 15.0) + _g(1.5)
        if random.random() < 0.07:
            dt += random.uniform(18, 45)
        elif random.random() < 0.015:
            dt += random.uniform(50, 110)
        dt = max(4.0, dt)
        dts.append(dt)
        return dt

    # Phase 1: main ballistic movement
    mode = "overshoot" if random.random() < 0.62 else "short-stop"
    if mode == "overshoot":
        target = distance + random.uniform(2.0, 6.0)
    else:
        target = max(0.0, distance - random.uniform(0.8, 3.0))
    T = distance * random.uniform(2.2, 3.0) + random.uniform(60, 130)
    T0 = t
    while True:
        t += step_dt()
        tau = min(1.0, (t - T0) / T)
        s = 10 * tau**3 - 15 * tau**4 + 6 * tau**5
        new_x = target * s
        x_state = max(-1.0, min(1.0, x_state * 0.94 + _g(0.18)))
        dx = new_x - x
        x = new_x
        emit(x + x_state + _g(0.08), y_update(dx), t)
        if tau >= 1.0:
            break

    # Reaction pause
    t += random.uniform(60, 260)
    for _ in range(random.randint(1, 3)):
        t += step_dt()
        emit(x + x_state + _g(0.25), y_update(0), t)

    # Phase 2: reactive corrections
    guard = 0
    while abs(x - distance) > 0.3 and guard < 3:
        guard += 1
        move = (distance - x) * random.uniform(0.6, 1.0)
        Tc = random.uniform(45, 150)
        t0c = t
        x0c = x
        while True:
            t += step_dt()
            tc = min(1.0, (t - t0c) / Tc)
            sc = 10 * tc**3 - 15 * tc**4 + 6 * tc**5
            new_x = x0c + move * sc
            dx = new_x - x
            x = new_x
            emit(x + _g(0.08), y_update(dx * 0.4), t)
            if tc >= 1.0:
                break
        t += random.uniform(25, 110)

    emit(distance, y_update(0), t + random.randint(15, 50))

    params = {
        "mode": mode,
        "target": round(target, 1),
        "overshoot_px": round(target - distance, 1),
        "T_main_ms": round(T),
        "total_ms": int(t),
        "n_events": len(pts),
        "dt_mean": round(statistics.mean(dts), 1) if dts else 0,
        "dt_std": round(statistics.pstdev(dts), 1) if len(dts) > 1 else 0,
        "dt_max": round(max(dts), 1) if dts else 0,
        "y_min": round(min(ys), 1) if ys else 0,
        "y_max": round(max(ys), 1) if ys else 0,
    }
    return pts, params


def fine_track(err):
    """Smooth micro-adjustment of `err` px (cumulative positions, last point = err)."""
    steps = random.randint(4, 8)
    T = random.uniform(40, 120)
    pts = []
    t = 0.0
    for i in range(1, steps + 1):
        t += (T / steps) * random.uniform(0.7, 1.3)
        tau = min(1.0, t / T)
        s = 10 * tau**3 - 15 * tau**4 + 6 * tau**5
        pts.append((err * s, _g(0.3), t))
    pts[-1] = (err, pts[-1][1], pts[-1][2] + random.randint(10, 40))
    return pts


# ================= Human input =================
def human_wander(page, cx, cy, n=14):
    for _ in range(n):
        x = cx + random.randint(-130, 130)
        y = cy + random.randint(-85, 85)
        page.mouse.move(x, y, steps=random.randint(3, 8))
        MOUSE[0], MOUSE[1] = x, y
        page.wait_for_timeout(random.randint(40, 130))


def click_radar(page, bb):
    tx, ty = bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2
    page.mouse.move(tx + random.randint(-35, 35), ty + random.randint(-25, 25), steps=6)
    MOUSE[0], MOUSE[1] = tx, ty
    page.wait_for_timeout(random.randint(90, 180))
    page.mouse.move(tx + random.randint(-3, 3), ty + random.randint(-2, 2), steps=random.randint(4, 9))
    page.wait_for_timeout(random.randint(110, 260))
    page.mouse.down()
    page.wait_for_timeout(random.randint(50, 110))
    page.mouse.up()


def wait_for_settle(page, max_wait=3.5):
    """The widget animates the appearance (~1.3-1.9s); dragging during it = forbidden."""
    last = None
    t0 = time.time()
    while time.time() - t0 < max_wait:
        knob = page.query_selector(".geetest_slider_button")
        kb = knob.bounding_box() if knob else None
        sl = canvas_png(page, ".geetest_canvas_slice")
        bbox = None
        if sl:
            img = _decode(sl)
            if img is not None and img.ndim == 3 and img.shape[2] == 4:
                ys2, xs2 = np.where(img[:, :, 3] > 40)
                if len(xs2):
                    bbox = (int(xs2.min()), int(xs2.max()), int(ys2.min()), int(ys2.max()))
        cur = (round(kb["x"], 1) if kb else None, round(kb["y"], 1) if kb else None, bbox)
        if last is not None and cur == last:
            page.wait_for_timeout(600)
            log(f"    settling OK in {time.time() - t0:.1f}s")
            return True
        last = cur
        page.wait_for_timeout(300)
    log(f"    settling not confirmed in {max_wait}s")
    return False


def widget_state(page):
    tip = page.evaluate("() => (document.querySelector('.geetest_radar_tip')||{}).innerText||''")
    holder = page.evaluate("() => (document.querySelector('.geetest_holder')||{}).className||''")
    return tip.strip(), holder


# ================= Closed-loop drag =================
def closed_loop_drag(page, knob_el, dist, gap_left):
    box = knob_el.bounding_box()
    kx, ky = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    # Approach to the knob (ease-out + jitter)
    mx, my = MOUSE[0], MOUSE[1]
    d_app = math.hypot(kx - mx, ky - my)
    n_steps = max(6, min(22, int(d_app / 10)))
    for i in range(1, n_steps + 1):
        frac = i / n_steps
        e = 1 - (1 - frac) ** 2
        jit = _g(1.2) if i < n_steps else 0.0
        nx = mx + (kx - mx) * e + jit
        ny = my + (ky - my) * e + (_g(1.2) if i < n_steps else 0.0)
        page.mouse.move(nx, ny)
        MOUSE[0], MOUSE[1] = nx, ny
        page.wait_for_timeout(random.uniform(8, 20))
    page.mouse.move(kx, ky)
    MOUSE[0], MOUSE[1] = kx, ky
    for _ in range(random.randint(2, 5)):
        page.mouse.move(kx + _g(0.6), ky + _g(0.6))
        page.wait_for_timeout(random.uniform(30, 90))
    # Press
    page.mouse.down()
    page.wait_for_timeout(random.uniform(70, 160))
    # Full biomechanical track
    track, params = make_track(dist)
    t_prev = 0
    for x, y, t in track:
        page.mouse.move(kx + x, ky + y)
        time.sleep(max(0.004, (t - t_prev) / 1000.0))
        t_prev = t
    # Closed loop: pause -> read actual position -> adjust if needed
    page.wait_for_timeout(random.uniform(150, 280))
    x0 = read_piece_x0(page)
    log(f"    closed-loop: piece x0={x0} (target {gap_left}, dist {dist})")
    mouse_x = kx + dist
    n_adj = 0
    while x0 is not None and abs(gap_left - x0) > 1 and n_adj < 2:
        err = gap_left - x0
        ft = fine_track(err)
        base = mouse_x
        t_prev2 = 0.0
        for fx, fy, ft_t in ft:
            page.mouse.move(base + fx, ky + fy)
            time.sleep(max(0.004, (ft_t - t_prev2) / 1000.0))
            t_prev2 = ft_t
        mouse_x = base + ft[-1][0]
        n_adj += 1
        page.wait_for_timeout(random.uniform(100, 200))
        x0_new = read_piece_x0(page)
        log(f"    closed-loop adjustment {n_adj}: {err:+.1f}px -> piece x0={x0_new}")
        if x0_new is None:
            break
        x0 = x0_new
    # Final pause + release
    page.wait_for_timeout(random.uniform(80, 150))
    page.mouse.up()
    params["closed_loop_adjustments"] = n_adj
    params["piece_x0_final"] = x0
    return params


# ================= Verdict / network capture =================
def attach_listeners(page, cap):
    def on_response(resp):
        u = resp.url
        if "ajax.php" not in u:
            return
        try:
            body = resp.text()[:600]
        except Exception:
            return
        m = re.search(r'"success":\s*(\d+)', body)
        if m:
            cap["last_validate"] = body
            cap["validate_success"] = (m.group(1) == "1")
            m2 = re.search(r'"score":\s*"?(\d+)"?', body)
            if m2:
                cap["score"] = m2.group(1)
    page.on("response", on_response)


def clear_geetest_cookies(ctx):
    cookies = ctx.cookies()
    gt = [c for c in cookies if "geetest" in c["name"].lower()
          or "geetest" in c.get("domain", "").lower()
          or "geevisit" in c.get("domain", "").lower()]
    for c in gt:
        try:
            ctx.clear_cookies(name=c["name"], domain=c["domain"], path=c["path"])
        except Exception:
            pass
    return len(gt)


# ================= ONE ATTEMPT =================
def run_attempt(page, args, n, cap):
    info = {}
    tip, holder = widget_state(page)
    log(f"attempt{n}: widget tip={tip!r}")
    if not tip:
        return "no_widget", info
    btn = page.query_selector(".geetest_radar_btn")
    bb = btn.bounding_box() if btn else None
    if not bb:
        bb = page.evaluate("""() => { const e=document.querySelector('.geetest_radar_tip')||document.querySelector('.geetest_btn');
            if(!e) return null; const b=e.getBoundingClientRect(); return {x:b.x,y:b.y,width:b.width,height:b.height}; }""")
    if not bb:
        return "no_widget", info
    cx, cy = bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2
    MOUSE[0], MOUSE[1] = cx, cy

    human_wander(page, cx, cy, n=14)
    click_radar(page, bb)

    slide = False
    for i in range(30):
        page.wait_for_timeout(400)
        if page.query_selector(".geetest_slider_button"):
            slide = True
            break
        tip2, holder2 = widget_state(page)
        if "click_ready" in holder2 or "ncomplete" in tip2:
            log(f"attempt{n}: RADAR REJECTED tip={tip2!r}")
            return "rejected", info
    if not slide:
        log(f"attempt{n}: no slide escalation")
        return "no_escalade", info
    log(f"attempt{n}: >>> SLIDE escalated")

    wait_for_settle(page)
    knob = page.query_selector(".geetest_slider_button")
    bg = canvas_png(page, ".geetest_canvas_bg")
    sl = canvas_png(page, ".geetest_canvas_slice")
    full = canvas_png(page, ".geetest_canvas_fullbg")
    if not (knob and bg and sl):
        return "read_fail", info
    g = gap_distance(bg, sl, full)
    if not g:
        return "gap_fail", info
    dist, gap_left, piece_left, method = g
    info.update({"dist": dist, "gap_left": gap_left, "piece_left": piece_left, "gap_method": method})
    log(f"attempt{n}: [{method}] gap_left={gap_left} piece_left={piece_left} -> dist={dist}px")

    params = closed_loop_drag(page, knob, dist, gap_left)
    info.update({"track": params})
    log(f"attempt{n}: drag {dist}px — {json.dumps(params)}")

    verdict = "timeout"
    for i in range(40):
        page.wait_for_timeout(250)
        if args.success_js:
            try:
                if page.evaluate(f"() => ({args.success_js})"):
                    verdict = "success"
                    break
            except Exception:
                pass
        if cap.get("validate_success") is True:
            verdict = "success"
            break
        tip3, holder3 = widget_state(page)
        tl = tip3.lower()
        if "fail" in tl or "113" in tip3 or "network" in tl or "incorrect" in tl:
            verdict = f"widget:{tip3!r}"
            break
        if cap.get("validate_success") is False:
            verdict = "validate_fail"
            break
    info["score"] = cap.get("score")
    info["validate_body"] = (cap.get("last_validate") or "")[:200]
    log(f"attempt{n}: VERDICT {verdict} score={cap.get('score')}")
    return verdict, info


# ================= MAIN =================
def main():
    ap = argparse.ArgumentParser(
        description="Autonomous GeeTest v3 slide solver (closed-loop biomechanical drag + retry).",
        epilog="Demo example: python3 geetest_v3_solver.py --url https://solvecaptcha.com/demo/geetest "
               "--success-js \"document.getElementById('captcha_ok').value==='1'\" --tries 3")
    ap.add_argument("--url", required=True, help="URL of the page with the GeeTest v3 slide widget")
    ap.add_argument("--cdp", default="http://127.0.0.1:9222", help="CDP endpoint (default 9222)")
    ap.add_argument("--tries", type=int, default=3, help="max attempts (default 3)")
    ap.add_argument("--spacing", type=int, default=25, help="seconds between attempts (default 25)")
    ap.add_argument("--wait", type=int, default=7, help="initial wait after load, s (default 7)")
    ap.add_argument("--success-js", default=None, help="JS expression that is true on page success")
    ap.add_argument("--out", default=None, help="JSON output file")
    ap.add_argument("--keep-open", action="store_true", help="keep the tab open after the run")
    ap.add_argument("--quiet", action="store_true", help="stdout-only logs")
    args = ap.parse_args()

    global LOGF
    if not args.quiet:
        LOGF = os.path.join(os.path.dirname(os.path.abspath(args.out)) if args.out else ".",
                            "geetest_v3_solver_log.txt")
    random.seed()

    results = []
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(args.cdp)
        ctx = browser.contexts[0]
        page = ctx.new_page()
        page.bring_to_front()
        cap = {"last_validate": "", "validate_success": None, "score": None}
        attach_listeners(page, cap)

        solved = False
        for n in range(1, args.tries + 1):
            log(f"===== ATTEMPT {n}/{args.tries} =====")
            n_ck = clear_geetest_cookies(ctx)
            cap["last_validate"] = ""
            cap["validate_success"] = None
            cap["score"] = None
            page.goto(args.url, wait_until="domcontentloaded", timeout=40000)
            page.wait_for_timeout(args.wait * 1000)
            v, info = run_attempt(page, args, n, cap)
            info["try"] = n
            info["cookies_cleared"] = n_ck
            results.append(info)
            if v == "success":
                solved = True
                log("*** SUCCESS — GeeTest v3 solved ***")
                break
            log(f"attempt {n} failed ({v})")
            if n < args.tries:
                log(f"retry in {args.spacing}s")
                page.wait_for_timeout(args.spacing * 1000)

        out = {"url": args.url, "solved": solved, "tries_used": len(results),
               "results": results, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
        if args.out:
            with open(args.out, "w") as f:
                json.dump(out, f, indent=2, ensure_ascii=False)
            log(f"JSON result written: {args.out}")
        log(f"=== {'SOLVED' if solved else 'FAILED'} after {len(results)} attempt(s) ===")
        if args.keep_open:
            log("tab left open (--keep-open)")
        else:
            try:
                page.close()
                log("tab closed")
            except Exception:
                pass
    sys.exit(0 if solved else 1)


if __name__ == "__main__":
    main()