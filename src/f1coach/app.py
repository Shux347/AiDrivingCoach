"""Phase 5 — the application: three threads wired together.

    UDP socket ──▶ [Receiver thread] ──▶ frame_queue
                                            │
                        [Aggregator thread] ┤ drains frames, builds laps
                                            │  on lap complete ──▶ lap_queue
                                            ▼
                          [Coaching thread] ── extract corners, diff vs PB,
                                               apply deterministic rules, speak the radio

Ingestion (receiver + aggregator) is never blocked by the slow work (rule
evaluation + audio playback), which lives entirely on the coaching thread.
"""

from __future__ import annotations

import argparse
import functools
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
import queue
import sys
import threading
import time
from typing import List, Optional

# Allow running as a script (`python src/f1coach/app.py`) as well as a module
# (`python -m f1coach.app`) by ensuring the `src` dir is importable.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from f1coach import config, reference
from f1coach.ai_coach import AICoach
from f1coach.corners import Corner, best_corners, compute_deltas, extract_corners, standardise_corners, worst_corners
from f1coach.receiver import Frame, HeartbeatMonitor, UDPReceiver
from f1coach.telemetry import Lap, LapSample, TelemetryAggregator
from f1coach.tts import Speaker
from f1coach.visualization import LapChartRenderer


class _DashboardHandler(SimpleHTTPRequestHandler):
    """Serve the generated dashboard without logging every polling request."""

    def log_message(self, format: str, *args: object) -> None:
        return

    def copyfile(self, source: object, outputfile: object) -> None:
        try:
            super().copyfile(source, outputfile)  # type: ignore[arg-type]
        except (BrokenPipeError, ConnectionResetError):
            # Browsers can cancel a poll while the response is still streaming.
            return


class Coach:
    """Owns the threads and the shared state (reference lap)."""

    def __init__(self, track: str | None, coach_invalid: bool = config.COACH_ON_INVALID_LAPS, reset_reference: bool = False) -> None:
        if track is None:
            raise ValueError(
                "Track is required. Choose one of: "
                + ", ".join(sorted(config.VALID_TRACKS))
            )
        self.track = config.resolve_track_name(track)
        self.coach_invalid = coach_invalid
        
        if reset_reference:
            if reference.reset_reference(self.track):
                print(f"Reset reference lap for '{self.track}'.")
            else:
                print(f"No existing reference lap found to reset for '{self.track}'.")

        self.frame_queue: "queue.Queue[Frame]" = queue.Queue(maxsize=10000)
        self.lap_queue: "queue.Queue[Lap]" = queue.Queue()
        self.receiver = UDPReceiver(self.frame_queue)
        self.aggregator = TelemetryAggregator(on_lap_complete=self._on_lap_complete)
        self.ai = AICoach()
        self.speaker = Speaker()
        chart_dir = config.LAP_CHART_DIR or os.path.join(config.REFERENCE_LAP_DIR, "charts")
        self.chart_dir = chart_dir
        self.chart_renderer = LapChartRenderer(self.track, chart_dir)
        self.heartbeat = HeartbeatMonitor(self.receiver) if config.HEARTBEAT_ENABLED else None
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._dashboard_server: ThreadingHTTPServer | None = None
        self._dashboard_thread: threading.Thread | None = None

        loaded = reference.load_reference(self.track)
        self.ref_corners: Optional[List[Corner]] = loaded[0] if loaded else None
        self.ref_lap_time_ms: int = loaded[1] if loaded else 0
        self.ref_samples: Optional[List[LapSample]] = reference.load_reference_samples(self.track)
        if loaded:
            turn_count = len(self.ref_corners) if self.ref_corners is not None else 0
            print(f"Loaded reference lap for '{self.track}': "
                  f"{self.ref_lap_time_ms/1000:.3f}s, {turn_count} track turns.")
        else:
            print(f"No reference lap for '{self.track}' yet — your first clean lap becomes the benchmark.")

    # -- lap completion (called on the aggregator thread; must be fast) ----
    def _on_lap_complete(self, lap: Lap) -> None:
        self.lap_queue.put(lap)

    # -- thread bodies -----------------------------------------------------
    def _aggregator_loop(self) -> None:
        while not self._stop.is_set():
            try:
                frame = self.frame_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.aggregator.consume(frame)
            except Exception as exc:  # never let one frame kill ingestion
                print(f"[aggregator] error processing frame: {exc}")

    def _coaching_loop(self) -> None:
        while not self._stop.is_set():
            try:
                lap = self.lap_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._handle_completed_lap(lap)
            except Exception as exc:  # never let one lap kill coaching
                print(f"[coaching] error handling lap {lap.lap_number}: {exc}")

    def _handle_completed_lap(self, lap: Lap) -> None:
        chart_path = self.chart_renderer.render(
            lap,
            reference_samples=self.ref_samples,
            reference_corners=self.ref_corners,
            reference_lap_time_ms=self.ref_lap_time_ms,
        )
        corners = extract_corners(lap)
        corners = standardise_corners(corners, self.ref_corners, track_name=self.track)
        lap_time = f"{lap.lap_time_ms/1000:.3f}s" if lap.lap_time_ms else "n/a"
        tag = " (INVALID)" if lap.invalid else ""
        print(f"\n=== Lap {lap.lap_number} complete{tag}: {lap_time} | comparing against track turns ===")
        print(f"Live chart updated: {chart_path}")

        if lap.invalid and not self.coach_invalid:
            print("Lap invalidated — skipping coaching. Set F1COACH_COACH_INVALID=1 to override.")
            self._maybe_update_reference(lap, corners, allow_invalid=False)
            return

        if self.ref_corners is None:
            print("No reference yet — banking this lap as the benchmark.")
            updated = self._maybe_update_reference(lap, corners, allow_invalid=False, force=True)
            if updated:
                self.chart_renderer.render(
                    lap,
                    reference_samples=self.ref_samples,
                    reference_corners=self.ref_corners,
                    reference_lap_time_ms=self.ref_lap_time_ms,
                )
            return

        deltas = compute_deltas(corners, self.ref_corners)
        worst = worst_corners(deltas)
        best = best_corners(deltas)
        advice = self.ai.coach(worst, best)
        self.speaker.say(advice)
        updated = self._maybe_update_reference(lap, corners, allow_invalid=False)
        if updated:
            self.chart_renderer.render(
                lap,
                reference_samples=self.ref_samples,
                reference_corners=self.ref_corners,
                reference_lap_time_ms=self.ref_lap_time_ms,
            )

    def _maybe_update_reference(self, lap: Lap, corners: List[Corner],
                                allow_invalid: bool, force: bool = False) -> bool:
        if lap.invalid and not allow_invalid:
            return False
        if not corners:
            return False
        beats_pb = self.ref_corners is None or (
            lap.lap_time_ms > 0 and lap.lap_time_ms < self.ref_lap_time_ms
        )
        if force or beats_pb:
            self.ref_corners = standardise_corners(corners, self.ref_corners, track_name=self.track)
            self.ref_lap_time_ms = lap.lap_time_ms or self.ref_lap_time_ms
            reference.save_reference(
                self.track,
                self.ref_corners,
                self.ref_lap_time_ms,
                samples=lap.samples,
            )
            self.ref_samples = list(lap.samples)
            print(f"⭐ New reference lap saved ({self.ref_lap_time_ms/1000:.3f}s).")
            return True
        return False

    # -- lifecycle ---------------------------------------------------------
    def _start_dashboard_server(self) -> None:
        handler = functools.partial(_DashboardHandler, directory=self.chart_dir)
        try:
            server = ThreadingHTTPServer(("127.0.0.1", config.DASHBOARD_PORT), handler)
        except OSError:
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            print(f"Dashboard port {config.DASHBOARD_PORT} is busy; using port {server.server_port}.")
        self._dashboard_server = server
        self._dashboard_thread = threading.Thread(
            target=server.serve_forever,
            name="dashboard-server",
            daemon=True,
        )
        self._dashboard_thread.start()
        print(f"Dashboard: http://127.0.0.1:{server.server_port}/live_dashboard.html")

    def start(self) -> None:
        self._start_dashboard_server()
        self.receiver.start()
        if self.heartbeat is not None:
            self.heartbeat.start()
        for name, target in (("aggregator", self._aggregator_loop),
                             ("coaching", self._coaching_loop)):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)
        print(f"F1 Driving Coach running. Listening on "
              f"{config.UDP_BIND_IP}:{config.UDP_PORT}. Ctrl-C to stop.")
        print(f"Coaching: deterministic rules | TTS: {config.TTS_ENGINE if config.TTS_ENABLED else 'disabled'}")
        if self.heartbeat is not None:
            print("Heartbeat on — a [hb] status line prints every "
                  f"{config.HEARTBEAT_INTERVAL:.0f}s so you can confirm packets are arriving "
                  "(F1COACH_HEARTBEAT=0 to silence).")

    def stop(self) -> None:
        self._stop.set()
        if self._dashboard_server is not None:
            self._dashboard_server.shutdown()
            self._dashboard_server.server_close()
            if self._dashboard_thread is not None:
                self._dashboard_thread.join(timeout=2.0)
        if self.heartbeat is not None:
            self.heartbeat.stop()
        self.receiver.stop()
        for t in self._threads:
            t.join(timeout=2.0)
        # Best-effort: process any laps still queued so a final PB isn't lost.
        # Threads have been asked to stop; drain on the main thread.
        while True:
            try:
                lap = self.lap_queue.get_nowait()
            except queue.Empty:
                break
            try:
                self._handle_completed_lap(lap)
            except Exception as exc:
                print(f"[coaching] error draining lap {lap.lap_number}: {exc}")

    def run_forever(self) -> None:
        self.start()
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            print("\nShutting down…")
        finally:
            self.stop()


def main() -> None:
    ap = argparse.ArgumentParser(
        description="F1 25 AI Driving Coach",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument(
        "--track",
        required=True,
        metavar="TRACK",
        help="F1 25 circuit name (required). Valid tracks: "
        + ", ".join(sorted(config.VALID_TRACKS)),
    )
    ap.add_argument("--coach-invalid", action="store_true", help="coach even on invalidated laps")
    ap.add_argument("--reset-reference", action="store_true", help="reset/delete the stored reference lap for this track")
    args = ap.parse_args()

    try:
        resolved_track = config.resolve_track_name(args.track)
    except ValueError as exc:
        ap.error(str(exc))

    Coach(track=resolved_track, coach_invalid=args.coach_invalid, reset_reference=args.reset_reference).run_forever()


if __name__ == "__main__":
    main()
