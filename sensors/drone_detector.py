"""
Silver Dome -- Drone Vision Detector
Continuous webcam-based Shahed drone detection using YOLOv8.
Runs as a thread, pushes SensorEvent objects to the shared queue.
"""
import logging
import os
import random
import threading
import time
from pathlib import Path
from queue import Queue
from typing import Optional

import config
from models import SensorEvent

logger = logging.getLogger("silver_dome.drone_detector")

# Model paths
_MODELS_DIR = Path(__file__).parent.parent / "models"
_SHAHED_MODEL = _MODELS_DIR / "shahed.pt"

# Scan interval
_SCAN_INTERVAL = 0.5  # seconds between inference frames

# Simulated sensor delay range (seconds) after a visual detection
_SIM_DELAY_MIN = 0.05
_SIM_DELAY_MAX = 0.4


class DroneDetector:
    """Continuous webcam drone detector with YOLOv8."""

    def __init__(self):
        self._cap = None
        self._model = None
        self._model_name = "none"
        self._target_classes: list[int] = []
        self._class_names: dict[int, str] = {}
        self._running = False
        self._stop_event = threading.Event()
        self._last_detection_time: float = 0
        self._detection_count: int = 0

        # Shared frame buffer for MJPEG streaming (latest annotated frame as JPEG bytes)
        self._frame_lock = threading.Lock()
        self._latest_jpeg: bytes | None = None

        self._init_camera()
        self._init_model()

    def _init_camera(self):
        try:
            import cv2
            self._cv2 = cv2
            cap = cv2.VideoCapture(config.CAMERA_INDEX)
            if not cap.isOpened():
                raise RuntimeError(f"Camera index {config.CAMERA_INDEX} not available")
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, config.CAMERA_RES_W)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, config.CAMERA_RES_H)
            self._cap = cap
            logger.info("Camera opened: index=%d res=%dx%d",
                        config.CAMERA_INDEX, config.CAMERA_RES_W, config.CAMERA_RES_H)
        except Exception as exc:
            logger.error("Failed to open camera: %s", exc)
            self._cap = None

    def _init_model(self):
        try:
            from ultralytics import YOLO
        except ImportError:
            logger.error("ultralytics not installed -- cannot load YOLO model")
            return

        # Priority 1: Custom Shahed model
        if _SHAHED_MODEL.exists():
            self._model = YOLO(str(_SHAHED_MODEL))
            self._model_name = "shahed-custom"
            self._target_classes = [0]  # class 0 = shahed in custom model
            self._class_names = {0: "shahed-136"}
            logger.info("Loaded custom Shahed model: %s", _SHAHED_MODEL)
            return

        # Priority 2: Roboflow model
        api_key = os.getenv("ROBOFLOW_API_KEY", "")
        if api_key:
            try:
                from roboflow import Roboflow
                rf = Roboflow(api_key=api_key)
                project = rf.workspace("myws-tckfd").project("shahed-136-bvs8o")
                version = project.version(1)
                model_path = version.download("yolov8", location=str(_MODELS_DIR / "roboflow_shahed"))
                self._model = YOLO(str(Path(model_path) / "best.pt"))
                self._model_name = "shahed-roboflow"
                self._target_classes = [0]
                self._class_names = {0: "shahed-136"}
                logger.info("Loaded Roboflow Shahed-136 model")
                return
            except Exception as exc:
                logger.warning("Roboflow model download failed: %s -- falling back", exc)

        # Priority 3: Standard YOLOv8 with airplane class as proxy
        self._model = YOLO("yolov8n.pt")
        self._model_name = "yolov8n-coco"
        # COCO class 4 = airplane, also 0 = person for testing
        self._target_classes = [4]
        self._class_names = {4: "shahed-136"}  # Rename for demo purposes
        logger.info("Loaded YOLOv8n COCO model (airplane class as Shahed proxy)")

    def run(self, event_queue: Queue) -> None:
        """Main loop -- run as thread target."""
        if self._cap is None or self._model is None:
            logger.error("DroneDetector cannot run: camera=%s model=%s",
                         self._cap is not None, self._model is not None)
            return

        self._running = True
        self._stop_event.clear()
        logger.info("DroneDetector started (model=%s, interval=%.2fs)",
                     self._model_name, _SCAN_INTERVAL)

        try:
            while not self._stop_event.is_set():
                try:
                    detection = self._scan_frame()
                    if detection is not None:
                        # Push visual detection
                        event_queue.put(detection)
                        self._detection_count += 1
                        self._last_detection_time = time.time()

                        # Generate simulated RF event (drone emitting RF)
                        self._generate_sim_rf(event_queue, detection)

                        # Generate simulated PIR event (heat signature)
                        self._generate_sim_pir(event_queue)

                except Exception:
                    logger.exception("Error in drone detection scan")

                self._stop_event.wait(timeout=_SCAN_INTERVAL)
        finally:
            self._running = False
            logger.info("DroneDetector stopped (total detections: %d)", self._detection_count)

    def stop(self):
        self._stop_event.set()

    def release(self):
        self.stop()
        if self._cap is not None:
            try:
                self._cap.release()
            except Exception:
                pass
            self._cap = None

    def get_latest_jpeg(self) -> bytes | None:
        """Return the most recent annotated frame as JPEG bytes (for MJPEG streaming)."""
        with self._frame_lock:
            return self._latest_jpeg

    def _scan_frame(self) -> Optional[SensorEvent]:
        """Capture one frame, run YOLO inference, return SensorEvent or None."""
        ret, frame = self._cap.read()
        if not ret or frame is None:
            return None

        cv2 = self._cv2
        frame_h, frame_w = frame.shape[:2]
        frame_center_x = frame_w / 2.0

        results = self._model(frame, conf=config.YOLO_CONFIDENCE, verbose=False)

        best_event = None
        best_conf = 0.0
        detections = []  # all target detections for drawing

        for result in results:
            if result.boxes is None:
                continue
            for box in result.boxes:
                cls_id = int(box.cls[0])
                if cls_id not in self._target_classes:
                    continue

                conf = float(box.conf[0])
                x1, y1, x2, y2 = box.xyxy[0].tolist()
                det_center_x = (x1 + x2) / 2.0
                bbox_w = x2 - x1
                bbox_h = y2 - y1
                cls_name = self._class_names.get(cls_id, result.names.get(cls_id, str(cls_id)))

                detections.append((x1, y1, x2, y2, conf, cls_name))

                if conf <= best_conf:
                    continue

                bearing_offset = (
                    (det_center_x - frame_center_x) / frame_w
                ) * config.CAMERA_FOV_H

                best_conf = conf
                best_event = SensorEvent(
                    sensor_type="visual",
                    timestamp=time.time(),
                    confidence=conf,
                    bearing_hint=round(bearing_offset, 2),
                    metadata={
                        "yolo_class": cls_name,
                        "yolo_class_id": cls_id,
                        "bbox": [round(x1, 1), round(y1, 1), round(bbox_w, 1), round(bbox_h, 1)],
                        "frame_x_center": round(det_center_x, 1),
                        "frame_width": frame_w,
                        "drone_type": "Shahed-136",
                        "model": self._model_name,
                    },
                )

        # Draw bounding boxes and labels on frame
        for (x1, y1, x2, y2, conf, cls_name) in detections:
            color = (0, 0, 255)  # red BGR
            cv2.rectangle(frame, (int(x1), int(y1)), (int(x2), int(y2)), color, 2)
            label = f"SHAHED-136 {conf:.0%}"
            label_size, _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 2)
            cv2.rectangle(frame, (int(x1), int(y1) - label_size[1] - 8),
                          (int(x1) + label_size[0] + 4, int(y1)), color, -1)
            cv2.putText(frame, label, (int(x1) + 2, int(y1) - 4),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)

        # Status overlay (top-left)
        status_text = "SCANNING..." if not detections else f"THREAT DETECTED ({len(detections)})"
        status_color = (0, 180, 0) if not detections else (0, 0, 255)
        cv2.putText(frame, status_text, (10, 25),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, status_color, 2)
        cv2.putText(frame, f"MODEL: {self._model_name}", (10, frame_h - 10),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.4, (128, 128, 128), 1)

        # Encode to JPEG and store for MJPEG streaming
        _, jpeg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 50])
        with self._frame_lock:
            self._latest_jpeg = jpeg.tobytes()

        if best_event:
            logger.info(
                "DRONE DETECTED: %s  conf=%.2f  bearing=%.1f deg  model=%s",
                best_event.metadata.get("yolo_class"),
                best_event.confidence,
                best_event.bearing_hint,
                self._model_name,
            )
        return best_event

    def _generate_sim_rf(self, queue: Queue, visual_event: SensorEvent) -> None:
        """Generate a simulated RF event as if the drone is emitting signals."""
        delay = random.uniform(_SIM_DELAY_MIN, _SIM_DELAY_MAX)
        time.sleep(delay)

        signal_strength = random.uniform(12.0, 25.0)
        freq = random.choice([433.0, 915.0, 2420.0])

        evt = SensorEvent(
            sensor_type="rf",
            timestamp=time.time(),
            confidence=round(random.uniform(0.5, 0.85), 3),
            bearing_hint=visual_event.bearing_hint + random.uniform(-5, 5),
            metadata={
                "signal_strength_db": round(signal_strength, 1),
                "frequency_mhz": freq,
                "simulated": True,
                "source": "drone_rf_emission",
            },
        )
        queue.put(evt)
        logger.debug("Simulated RF event: %.1f dB at %.0f MHz", signal_strength, freq)

    def _generate_sim_pir(self, queue: Queue) -> None:
        """Generate a simulated PIR event (heat signature from drone engine)."""
        delay = random.uniform(_SIM_DELAY_MIN, _SIM_DELAY_MAX)
        time.sleep(delay)

        evt = SensorEvent(
            sensor_type="pir",
            timestamp=time.time(),
            confidence=1.0,
            bearing_hint=-1,
            metadata={
                "pin_state": 1,
                "simulated": True,
                "source": "drone_heat_signature",
            },
        )
        queue.put(evt)
        logger.debug("Simulated PIR event: drone heat signature")

    def status(self) -> dict:
        return {
            "name": "drone_detector",
            "running": self._running,
            "camera": self._cap is not None,
            "model": self._model_name,
            "model_loaded": self._model is not None,
            "detection_count": self._detection_count,
            "last_detection": self._last_detection_time,
        }


if __name__ == "__main__":
    import importlib
    os.environ.setdefault("SILVER_DOME_SIMULATE", "true")
    importlib.reload(config)

    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )

    from queue import Queue
    q = Queue()
    detector = DroneDetector()
    print(f"DroneDetector status: {detector.status()}")
    print("Running for 10 seconds...")

    t = threading.Thread(target=detector.run, args=(q,), daemon=True)
    t.start()

    try:
        end_time = time.time() + 10
        while time.time() < end_time:
            while not q.empty():
                evt = q.get_nowait()
                print(f"  Event: {evt.sensor_type} conf={evt.confidence:.2f} meta={evt.metadata}")
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        detector.release()
        print("Done.")
