#!/usr/bin/env python3
"""
Silver Dome -- Hackathon Demo Controller
=========================================
Scripted 3-minute demo sequence for live judging. Two modes:

  --hardware   (default)  Real sensors; this script provides timing cues.
  --simulate              Injects fake sensor events on a precise timeline.

Usage:
    python demo.py                # hardware mode (timing cues only)
    python demo.py --simulate     # full simulation with injected events
    python demo.py --simulate --site-id FOB-BRAVO
"""

import argparse
import importlib
import logging
import os
import signal
import sys
import threading
import time
from queue import Queue

# ---------------------------------------------------------------------------
# ANSI colours for terminal output
# ---------------------------------------------------------------------------
_RESET  = "\033[0m"
_BOLD   = "\033[1m"
_DIM    = "\033[2m"
_GREEN  = "\033[92m"
_AMBER  = "\033[93m"
_RED    = "\033[91m"
_CYAN   = "\033[96m"
_WHITE  = "\033[97m"
_BG_GREEN  = "\033[42m"
_BG_AMBER  = "\033[43m"
_BG_RED    = "\033[41m"
_BG_CYAN   = "\033[46m"


# ---------------------------------------------------------------------------
# Demo timeline
# ---------------------------------------------------------------------------
# Each stage: (start_sec, label, colour, description, presenter_note)
STAGES = [
    (  0, "SYSTEM BOOT",       _GREEN, "ALL CLEAR",
     "Show judges the green LEDs and dashboard at http://localhost:8080"),
    ( 15, "RF DETECTED",       _AMBER, "Single RF anomaly",
     "Point at dashboard -- low-confidence blip appears"),
    ( 30, "PIR TRIGGERS",      _AMBER, "RF + PIR correlate",
     "Watch for amber LEDs -- fusion confidence rises"),
    ( 45, "VISUAL CONFIRMS",   _RED,   "Camera classifies target",
     "Confidence hits 0.90. Gimbal pans. LASER LOCKS ON. Red LEDs."),
    ( 60, "FOUNDRY WRITE",     _RED,   "ThreatObject written",
     "\"This threat event is now in Palantir Foundry.\""),
    ( 75, "TRACKING",          _RED,   "System holds lock",
     "Distance readings update. Gimbal tracks. Dashboard shows red dot."),
    ( 90, "THREAT CLEARS",     _GREEN, "Target moves away",
     "Events expire. Green LEDs. Dashboard shows ALL CLEAR."),
    (105, "SECOND DETECTION",  _RED,   "New threat, different bearing",
     "Full cycle: RF -> PIR -> Visual -> Lock-on from another angle"),
    (120, "MULTI-SITE",        _CYAN,  "Change SITE_ID",
     "\"Same kit, different FOB.\" Switch site and show dashboard update."),
    (135, "Q&A BUFFER",        _WHITE, "Open floor",
     "Answer judge questions. System keeps running."),
    (165, "CLOSE",             _DIM,   "Demo complete",
     "Thank the judges. System shuts down cleanly."),
]

DEMO_DURATION = 180  # 3 minutes


# ===================================================================
# Terminal display helpers
# ===================================================================

def _clear_line():
    sys.stdout.write("\r\033[K")
    sys.stdout.flush()


def _banner():
    print(f"""
{_BOLD}{_WHITE}{'=' * 64}
   SILVER DOME  --  Live Demo Controller
   3-minute scripted sequence for hackathon judging
{'=' * 64}{_RESET}
""")


def _print_stage(elapsed: float, idx: int, stage: tuple):
    _, label, colour, desc, note = stage
    mins = int(elapsed) // 60
    secs = int(elapsed) % 60
    print()
    print(f"{_BOLD}{colour}[{mins}:{secs:02d}] STAGE {idx + 1}: {label} -- {desc}{_RESET}")
    print(f"  {_DIM}Presenter: {note}{_RESET}")
    print()


def _print_countdown(elapsed: float, next_stage_time: float | None):
    mins = int(elapsed) // 60
    secs = int(elapsed) % 60
    if next_stage_time is not None:
        remaining = max(0, next_stage_time - elapsed)
        r_secs = int(remaining)
        tag = f"  next stage in {r_secs}s"
    else:
        tag = "  Q&A / wrapping up"
    _clear_line()
    sys.stdout.write(f"  {_DIM}[{mins}:{secs:02d}]{tag}{_RESET}")
    sys.stdout.flush()


# ===================================================================
# System bootstrap (shared by both modes)
# ===================================================================

def _configure_environment(simulate: bool, site_id: str | None):
    """Configure environment variables before importing config."""
    if simulate:
        os.environ["SILVER_DOME_SIMULATE"] = "true"
    os.environ.setdefault("SILVER_DOME_SIMULATE", "false")


def _load_and_configure_config(simulate: bool, site_id: str | None):
    """Load and configure the config module."""
    import config as _cfg
    importlib.reload(_cfg)
    _cfg.SIMULATE = simulate or _cfg.SIMULATE
    if site_id:
        _cfg.SITE_ID = site_id
    _cfg.CLEAR_TIMEOUT_SEC = 5.0
    return _cfg


def _initialize_components():
    """Initialize all sensor and control components."""
    from sensors.rf_sensor import RFSensor
    from sensors.pir_sensor import PIRSensor
    from sensors.visual_sensor import VisualSensor
    from sensors.distance_sensor import DistanceSensor
    from fusion.engine import FusionEngine
    from gimbal.controller import GimbalController
    from comms.foundry_client import FoundryClient
    from display.indicators import StatusIndicator
    from dashboard.server import DashboardServer

    event_queue = Queue()

    gimbal = GimbalController()
    gimbal.home()

    indicators = StatusIndicator()
    indicators.set_all_clear()

    visual = VisualSensor()
    distance = DistanceSensor()
    foundry = FoundryClient()

    dashboard = DashboardServer(port=8080)
    dashboard.start()

    rf = RFSensor()
    pir = PIRSensor()

    fusion = FusionEngine(
        event_queue=event_queue,
        gimbal_controller=gimbal,
        visual_sensor=visual,
        distance_sensor=distance,
        status_indicator=indicators,
        foundry_client=foundry,
        dashboard=dashboard,
    )

    return {
        "event_queue": event_queue,
        "gimbal": gimbal,
        "indicators": indicators,
        "visual": visual,
        "distance": distance,
        "foundry": foundry,
        "dashboard": dashboard,
        "rf": rf,
        "pir": pir,
        "fusion": fusion,
    }


def _run_preflight_check(components: dict):
    """Run health check on all components."""
    _log = logging.getLogger("silver-dome")
    _log.info("=" * 60)
    _log.info("  PRE-FLIGHT HEALTH CHECK")
    _log.info("=" * 60)
    
    _preflight_components = {
        "rf": components["rf"],
        "pir": components["pir"],
        "visual": components["visual"],
        "distance": components["distance"],
        "gimbal": components["gimbal"],
        "indicators": components["indicators"],
        "foundry": components["foundry"],
    }
    
    for _name, _comp in _preflight_components.items():
        try:
            if hasattr(_comp, "status"):
                _st = _comp.status()
                _sim = _st.get("simulate", _st.get("sim", False))
                _hw = _st.get("hardware", "")
                _log.info("%-15s %-10s %s", _name, "SIM" if _sim else "OK", _hw)
            else:
                _log.info("%-15s %-10s", _name, "NO STATUS")
        except Exception as _e:
            _log.error("%-15s %-10s %s", _name, "FAIL", _e)
    _log.info("=" * 60)


def _register_dashboard_components(dashboard, components: dict):
    """Register all components with the dashboard."""
    component_names = ["rf", "pir", "visual", "distance", "gimbal", "indicators", "foundry", "fusion"]
    for name in component_names:
        dashboard.register_component(name, components[name])


def _start_threads(components: dict, simulate: bool):
    """Start necessary threads based on mode."""
    threads = []
    
    fusion_thread = threading.Thread(
        target=components["fusion"].run,
        name="fusion-engine",
        daemon=True
    )
    fusion_thread.start()
    threads.append(("Fusion Engine", fusion_thread))

    if not simulate:
        rf_thread = threading.Thread(
            target=components["rf"].run,
            args=(components["event_queue"],),
            name="rf-sensor",
            daemon=True
        )
        rf_thread.start()
        threads.append(("RF Sensor", rf_thread))

        pir_thread = threading.Thread(
            target=components["pir"].run,
            args=(components["event_queue"],),
            name="pir-sensor",
            daemon=True
        )
        pir_thread.start()
        threads.append(("PIR Sensor", pir_thread))
    
    return threads


def _bootstrap_system(simulate: bool, site_id: str | None):
    """
    Initialise all Silver Dome components and return them as a dict.
    In simulate mode, sensor threads (rf, pir) are NOT started -- the
    demo script injects events directly into the queue instead.
    """
    _configure_environment(simulate, site_id)
    cfg = _load_and_configure_config(simulate, site_id)
    
    components = _initialize_components()
    _run_preflight_check(components)
    _register_dashboard_components(components["dashboard"], components)
    
    threads = _start_threads(components, simulate)
    
    components["threads"] = threads
    components["config"] = cfg
    
    return components


def _teardown(ctx: dict):
    """Graceful shutdown of all components."""
    ctx["rf"].stop()
    ctx["pir"].stop()
    ctx["fusion"].stop()
    ctx["visual"].release()
    ctx["distance"].cleanup()
    ctx["gimbal"].stand_down()
    ctx["indicators"].cleanup()
    ctx["gimbal"].cleanup()
    ctx["dashboard"].stop()
    ctx["foundry"].flush_queue()

    for name, thread in ctx["threads"]:
        thread.join(timeout=3.0)


# ===================================================================
# Simulate-mode event injection
# ===================================================================

def _inject_rf_event(q: Queue, confidence: float, bearing: float, signal_db: float):
    """Helper to inject an RF sensor event."""
    from models import SensorEvent
    q.put(SensorEvent(
        sensor_type="rf",
        timestamp=time.time(),
        confidence=confidence,
        bearing_hint=bearing,
        metadata={
            "signal_strength_db": signal_db,
            "frequency_mhz": 2420.0,
            "simulated": True,
        },
    ))


def _inject_pir_event(q: Queue):
    """Helper to inject a PIR sensor event."""
    from models import SensorEvent
    q.put(SensorEvent(
        sensor_type="pir",
        timestamp=time.time(),
        confidence=1.0,
        metadata={"pin_state": 1, "simulated": True},
    ))


def _inject_visual_event(q: Queue, confidence: float, bearing_hint: float, 
                         yolo_class: str, bbox: list, frame_x: float):
    """Helper to inject a visual sensor event."""
    from models import SensorEvent
    class_ids = {"person": 0, "cell phone": 67}
    q.put(SensorEvent(
        sensor_type="visual",
        timestamp=time.time(),
        confidence=confidence,
        bearing_hint=bearing_hint,
        metadata={
            "yolo_class": yolo_class,
            "yolo_class_id": class_ids.get(yolo_class, 0),
            "bbox": bbox,
            "frame_x_center": frame_x,
            "frame_width": 640,
            "simulated": True,
        },
    ))


def _inject_threat_one(q: Queue, stop_event: threading.Event, elapsed_func, wait_until_func):
    """Inject events for the first threat scenario."""
    # 0:15 -- RF anomaly
    if wait_until_func(15):
        return True
    _inject_rf_event(q, 0.55, 45.0, 14.0)

    # Keep RF alive with periodic pings
    for t in (18, 21, 24, 27):
        if wait_until_func(t):
            return True
        _inject_rf_event(q, 0.60 + (t - 15) * 0.02, 45.0 + (t - 15) * 0.3, 14.0 + (t - 15) * 0.5)

    # 0:30 -- PIR triggers
    if wait_until_func(30):
        return True
    _inject_pir_event(q)
    _inject_rf_event(q, 0.72, 47.0, 18.5)

    # Keep both alive
    for t in (33, 36, 39, 42):
        if wait_until_func(t):
            return True
        _inject_rf_event(q, 0.75, 46.0, 19.0)
        _inject_pir_event(q)

    # 0:45 -- Visual confirmation
    if wait_until_func(45):
        return True
    _inject_visual_event(q, 0.88, 7.5, "person", [240.0, 120.0, 160.0, 280.0], 358.7)
    _inject_rf_event(q, 0.80, 46.0, 22.0)
    _inject_pir_event(q)

    # 0:50-1:00 -- Sustained lock
    for t in (50, 53, 56, 59):
        if wait_until_func(t):
            return True
        _inject_rf_event(q, 0.82, 46.5, 22.5)
        _inject_pir_event(q)
        _inject_visual_event(q, 0.90, 6.8, "person", [245.0, 115.0, 155.0, 285.0], 355.0)

    # 1:00-1:15 -- FOUNDRY WRITE window
    for t in (62, 65, 68, 71, 74):
        if wait_until_func(t):
            return True
        _inject_rf_event(q, 0.80, 46.0, 21.0)
        _inject_pir_event(q)

    # 1:15-1:30 -- TRACKING
    for t in (77, 80, 83, 86, 89):
        if wait_until_func(t):
            return True
        _inject_rf_event(q, 0.78, 47.0 + (t - 77) * 0.2, 20.0 - (t - 77) * 0.3)
        _inject_pir_event(q)

    # 1:30-1:45 -- THREAT CLEARS
    if wait_until_func(90):
        return True
    
    return False


def _inject_threat_two(q: Queue, stop_event: threading.Event, elapsed_func, wait_until_func):
    """Inject events for the second threat scenario."""
    # 1:45 -- RF from new bearing
    if wait_until_func(105):
        return True
    _inject_rf_event(q, 0.60, 270.0, 16.0)

    # 1:48 -- PIR
    if wait_until_func(108):
        return True
    _inject_pir_event(q)
    _inject_rf_event(q, 0.70, 272.0, 19.0)

    # 1:51 -- Visual from second bearing
    if wait_until_func(111):
        return True
    _inject_visual_event(q, 0.85, -8.2, "cell phone", [100.0, 180.0, 80.0, 120.0], 236.5)
    _inject_rf_event(q, 0.78, 271.0, 21.0)
    _inject_pir_event(q)

    # Sustain second threat through 2:00
    for t in (114, 117):
        if wait_until_func(t):
            return True
        _inject_rf_event(q, 0.80, 270.5, 20.0)
        _inject_pir_event(q)
        _inject_visual_event(q, 0.87, -7.5, "cell phone", [105.0, 175.0, 82.0, 118.0], 240.0)
    
    return False


def _inject_events(ctx: dict, stop_event: threading.Event):
    """
    Inject precisely-timed fake SensorEvents into the event queue
    to produce a perfect demo without any real hardware.
    """
    q: Queue = ctx["event_queue"]
    cfg = ctx["config"]
    t0 = time.time()

    def elapsed():
        return time.time() - t0

    def wait_until(target_sec: float) -> bool:
        """Sleep until target time. Returns True if stop was requested."""
        remaining = target_sec - elapsed()
        if remaining > 0:
            return stop_event.wait(timeout=remaining)
        return stop_event.is_set()

    # Inject first threat
    if _inject_threat_one(q, stop_event, elapsed, wait_until):
        return

    # Inject second threat
    if _inject_threat_two(q, stop_event, elapsed, wait_until):
        return

    # 2:00-2:15 -- MULTI-SITE: change SITE_ID mid-run
    if wait_until(120):
        return
    original_site = cfg.SITE_ID
    new_site = "FOB-BRAVO" if cfg.SITE_ID != "FOB-BRAVO" else "FOB-CHARLIE"
    cfg.SITE_ID = new_site
    print(f"\n  {_BOLD}{_CYAN}>>> SITE_ID changed: {original_site} -> {new_site}{_RESET}")

    # One more event burst under the new site ID
    if wait_until(123):
        return
    _inject_rf_event(q, 0.65, 180.0, 15.0)

    # Let events drain for the rest of the demo
    wait_until(DEMO_DURATION)


# ===================================================================
# Main demo loop
# ===================================================================

def run_demo(mode: str, site_id: str | None):
    """Run the full 3-minute demo sequence."""
    simulate = mode == "simulate"

    _banner()
    print(f"  Mode    : {_BOLD}{'SIMULATE (injected events)' if simulate else 'HARDWARE (real sensors)'}{_RESET}")
    print(f"  Site    : {_BOLD}{site_id or 'FOB-ALPHA (default)'}{_RESET}")
    print(f"  Duration: {_BOLD}{DEMO_DURATION}s (3 minutes){_RESET}")
    print()

    # --- Suppress noisy library logs; keep fusion visible ---
    logging.basicConfig(
        level=logging.INFO,
        format=f"{_DIM}[%(name)-20s] %(message)s{_RESET}",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler("silver_dome_demo.log"),
        ],
    )
    # Quiet down chatty loggers
    for name in ("werkzeug", "engineio", "socketio",
                 "silver_dome.rf_sensor", "silver_dome.pir_sensor"):
        logging.getLogger(name).setLevel(logging.WARNING)

    # --- Bootstrap ---
    print(f"  {_DIM}Initializing system...{_RESET}")
    ctx = _bootstrap_system(simulate=simulate, site_id=site_id)
    print(f"  {_GREEN}System online.{_RESET}  Dashboard: {_BOLD}http://localhost:8080{_RESET}")
    print()
    time.sleep(1)

    # --- Shutdown signal ---
    stop_event = threading.Event()

    def handle_signal(sig, frame):
        print(f"\n\n  {_RED}Demo aborted (Ctrl+C).{_RESET}")
        stop_event.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    # --- Start simulate injection thread ---
    inject_thread = None
    if simulate:
        inject_thread = threading.Thread(
            target=_inject_events, args=(ctx, stop_event),
            name="demo-inject", daemon=True,
        )
        inject_thread.start()

    # --- Main timeline loop ---
    t0 = time.time()
    stage_idx = 0
    last_stage_printed = -1

    try:
        while not stop_event.is_set():
            elapsed = time.time() - t0

            if elapsed >= DEMO_DURATION:
                break

            # Check if we've reached the next stage
            if stage_idx < len(STAGES):
                stage_time = STAGES[stage_idx][0]
                if elapsed >= stage_time and stage_idx != last_stage_printed:
                    _print_stage(elapsed, stage_idx, STAGES[stage_idx])
                    last_stage_printed = stage_idx
                    stage_idx += 1

            # Countdown ticker (update every second)
            next_time = STAGES[stage_idx][0] if stage_idx < len(STAGES) else None
            _print_countdown(elapsed, next_time)

            # Sleep in short increments so Ctrl+C is responsive
            stop_event.wait(timeout=0.5)

    except KeyboardInterrupt:
        pass

    # --- Wrap up ---
    _clear_line()
    elapsed = time.time() - t0
    mins = int(elapsed) // 60
    secs = int(elapsed) % 60
    print(f"\n\n{_BOLD}{_GREEN}[{mins}:{secs:02d}] Demo complete.{_RESET}")
    print(f"  {_DIM}Shutting down gracefully...{_RESET}")

    stop_event.set()
    if inject_thread and inject_thread.is_alive():
        inject_thread.join(timeout=5)

    _teardown(ctx)
    print(f"  {_GREEN}All systems shut down. Clean exit.{_RESET}\n")


# ===================================================================
# CLI
# ===================================================================

def main():
    parser = argparse.ArgumentParser(
        description="Silver Dome -- Hackathon Demo Controller",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python demo.py --hardware          Real sensors, timing cues on screen
  python demo.py --simulate          Injected events, no hardware needed
  python demo.py --simulate --site-id FOB-BRAVO
        """,
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--hardware", action="store_const", const="hardware", dest="mode",
        help="Use real sensors; display timing cues for presenter (default)",
    )
    group.add_argument(
        "--simulate", action="store_const", const="simulate", dest="mode",
        help="Inject fake sensor events on a scripted timeline",
    )
    parser.add_argument(
        "--site-id", default=None,
        help="Override SITE_ID (default: FOB-ALPHA)",
    )
    parser.set_defaults(mode="hardware")

    args = parser.parse_args()
    run_demo(mode=args.mode, site_id=args.site_id)


if __name__ == "__main__":
    main()