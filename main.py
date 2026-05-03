#!/usr/bin/env python3
"""
Silver Dome — Portable Drone Early-Warning System
Main orchestrator: starts all sensor threads, fusion engine, gimbal, and display.

Usage:
    python main.py                    # Run with real hardware
    SILVER_DOME_SIMULATE=true python main.py  # Simulation mode (no hardware)
"""
import argparse
import logging
import os
import signal
import sys
import threading
from queue import Queue

import config
from sensors.rf_sensor import RFSensor
from sensors.pir_sensor import PIRSensor
from sensors.visual_sensor import VisualSensor
from sensors.distance_sensor import DistanceSensor
from fusion.engine import FusionEngine
from gimbal.controller import GimbalController
from comms.foundry_client import FoundryClient
from display.indicators import StatusIndicator
from dashboard.server import DashboardServer


def setup_logging():
    log_format = "[%(asctime)s] %(levelname)-7s %(name)-20s %(message)s"
    logging.basicConfig(
        level=getattr(logging, config.LOG_LEVEL),
        format=log_format,
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(config.LOG_FILE),
        ],
    )


def main():
    parser = argparse.ArgumentParser(description="Silver Dome — Drone Early-Warning System")
    parser.add_argument("--simulate", action="store_true", help="Run in simulation mode")
    parser.add_argument("--site-id", default=None, help="Override site ID")
    args = parser.parse_args()

    if args.simulate:
        os.environ["SILVER_DOME_SIMULATE"] = "true"
        config.SIMULATE = True
    if args.site_id:
        config.SITE_ID = args.site_id

    setup_logging()
    log = logging.getLogger("silver-dome")

    log.info("=" * 60)
    log.info("  SILVER DOME — Portable Drone Early-Warning System")
    log.info("  Site: %s | Mode: %s", config.SITE_ID, "SIMULATE" if config.SIMULATE else "LIVE")
    log.info("=" * 60)

    # Shared event queue — all sensors publish here
    event_queue = Queue()

    # --- Initialize components ---
    log.info("Initializing components...")

    gimbal = GimbalController()
    gimbal.home()

    indicators = StatusIndicator()
    indicators.set_all_clear()

    visual = VisualSensor()
    distance = DistanceSensor()
    log.info("Distance sensor: %s", distance.get_type())

    foundry = FoundryClient()

    # --- Dashboard ---
    dashboard = DashboardServer(port=8080)
    dashboard.start()
    log.info("Dashboard: %s", dashboard.url)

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

    # --- Register components for /api/status health endpoint ---
    dashboard.register_component("rf", rf)
    dashboard.register_component("pir", pir)
    dashboard.register_component("visual", visual)
    dashboard.register_component("distance", distance)
    dashboard.register_component("gimbal", gimbal)
    dashboard.register_component("indicators", indicators)
    dashboard.register_component("fusion", fusion)

    # --- Start threads ---
    threads = []

    log.info("Starting RF sensor thread...")
    rf_thread = threading.Thread(target=rf.run, args=(event_queue,), name="rf-sensor", daemon=True)
    rf_thread.start()
    threads.append(("RF Sensor", rf_thread, rf))

    log.info("Starting PIR sensor thread...")
    pir_thread = threading.Thread(target=pir.run, args=(event_queue,), name="pir-sensor", daemon=True)
    pir_thread.start()
    threads.append(("PIR Sensor", pir_thread, pir))

    log.info("Starting Fusion Engine thread...")
    fusion_thread = threading.Thread(target=fusion.run, name="fusion-engine", daemon=True)
    fusion_thread.start()
    threads.append(("Fusion Engine", fusion_thread, fusion))

    log.info("All systems online. Monitoring...")
    log.info("-" * 60)

    # --- Graceful shutdown ---
    shutdown_event = threading.Event()

    def signal_handler(sig, frame):
        log.info("Shutdown signal received. Stopping...")
        shutdown_event.set()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        while not shutdown_event.is_set():
            shutdown_event.wait(1.0)
    except KeyboardInterrupt:
        log.info("KeyboardInterrupt — shutting down...")

    # Stop all components
    log.info("Stopping components...")
    rf.stop()
    pir.stop()
    fusion.stop()
    visual.release()
    distance.cleanup()
    gimbal.stand_down()
    indicators.cleanup()
    gimbal.cleanup()
    dashboard.stop()

    # Wait for threads
    for name, thread, _ in threads:
        thread.join(timeout=3.0)
        if thread.is_alive():
            log.warning("%s thread did not exit cleanly", name)
        else:
            log.info("%s stopped.", name)

    # Flush any queued Foundry writes
    flushed = foundry.flush_queue()
    if flushed > 0:
        log.info("Flushed %d queued threat objects to Foundry", flushed)

    log.info("Silver Dome shut down. All clear.")


if __name__ == "__main__":
    main()
