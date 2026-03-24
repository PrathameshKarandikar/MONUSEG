"""
UAV Telemetry Simulator
=======================
Simulates K drones (K <= 6) flying over Mumbai.
Each drone exposes its own lightweight HTTP server.
A central UTM registry lists all registered drone IDs + endpoints.

Ports:
  7000  →  UTM registry   GET /drones
  7001  →  UAV-001        GET /telemetry
  7002  →  UAV-002        GET /telemetry
  ...

Install:  pip install aiohttp
Run:      python drone_simulator.py
"""

import asyncio
import json
import math
import random
import time
from aiohttp import web

# ── Configuration ─────────────────────────────────────────────────────────────
K = 6                    # number of drones  (1 ≤ K ≤ 6)
REGISTRY_PORT  = 7000
BASE_DRONE_PORT = 7001

# Mumbai bounding box
LAT_MIN, LAT_MAX = 18.87, 19.25
LON_MIN, LON_MAX = 72.77, 73.05

STATUSES   = ["ACTIVE", "ACTIVE", "ACTIVE", "HOVERING", "RETURNING", "ACTIVE"]
ZONE_NAMES = ["Low-Alt Zone", "Restricted", "No-Fly", None, None, None]


# ── Drone agent ───────────────────────────────────────────────────────────────
class DroneAgent:
    def __init__(self, drone_id: str, port: int):
        self.drone_id  = drone_id
        self.port      = port
        self.lat       = random.uniform(LAT_MIN + 0.05, LAT_MAX - 0.05)
        self.lon       = random.uniform(LON_MIN + 0.05, LON_MAX - 0.05)
        self.altitude  = random.uniform(50.0, 180.0)
        self.speed     = random.uniform(8.0, 22.0)
        self.heading   = random.uniform(0.0, 360.0)
        self.battery   = random.uniform(60.0, 98.0)
        self.signal    = random.uniform(65.0, 99.0)
        self.status    = STATUSES[port - BASE_DRONE_PORT]
        self.zone      = ZONE_NAMES[port - BASE_DRONE_PORT]

    # ── Physics tick ──────────────────────────────────────────────────────────
    def tick(self):
        """Advance drone position and degrade consumables by one second."""
        # Convert speed + heading to lat/lon displacement
        # 1 degree lat ≈ 111 000 m  →  1 m ≈ 9e-6 degrees
        d_lat = math.cos(math.radians(self.heading)) * self.speed * 9e-6
        d_lon = math.sin(math.radians(self.heading)) * self.speed * 9e-6

        self.lat = max(LAT_MIN, min(LAT_MAX, self.lat + d_lat))
        self.lon = max(LON_MIN, min(LON_MAX, self.lon + d_lon))

        # Meander & bounce off bounding box walls
        self.heading = (self.heading + random.uniform(-6, 6)) % 360
        if self.lat in (LAT_MIN, LAT_MAX):
            self.heading = (180 - self.heading) % 360
        if self.lon in (LON_MIN, LON_MAX):
            self.heading = (360 - self.heading) % 360

        self.altitude = max(30.0,  min(200.0, self.altitude + random.uniform(-1.5, 1.5)))
        self.speed    = max(5.0,   min(25.0,  self.speed    + random.uniform(-0.5, 0.5)))
        self.battery  = max(0.0,   self.battery - random.uniform(0.02, 0.06))
        self.signal   = max(40.0,  min(99.0,  self.signal   + random.uniform(-0.8, 0.8)))

    # ── Serialise ─────────────────────────────────────────────────────────────
    def snapshot(self) -> dict:
        return {
            "drone_id":    self.drone_id,
            "timestamp":   round(time.time(), 3),
            "lat":         round(self.lat,       6),
            "lon":         round(self.lon,       6),
            "altitude_m":  round(self.altitude,  1),
            "speed_ms":    round(self.speed,     1),
            "heading_deg": round(self.heading,   1),
            "battery_pct": round(self.battery,   1),
            "signal_pct":  round(self.signal,    1),
            "status":      self.status,
            "zone":        self.zone,
        }

    # ── HTTP handlers ─────────────────────────────────────────────────────────
    async def handle_telemetry(self, _request):
        self.tick()
        return web.Response(
            text=json.dumps(self.snapshot(), indent=2),
            content_type="application/json",
            headers={"Access-Control-Allow-Origin": "*"},
        )

    async def handle_health(self, _request):
        return web.Response(
            text=json.dumps({"ok": True, "drone_id": self.drone_id}),
            content_type="application/json",
            headers={"Access-Control-Allow-Origin": "*"},
        )

    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/telemetry", self.handle_telemetry)
        app.router.add_get("/health",    self.handle_health)
        return app


# ── UTM registry ──────────────────────────────────────────────────────────────
def build_registry_app(drones: list) -> web.Application:
    """Exposes GET /drones → list of {drone_id, endpoint} objects."""

    async def handle_drones(_request):
        payload = {
            "utm_server": "Mumbai ATC Zone 7",
            "timestamp":  round(time.time(), 3),
            "count":      len(drones),
            "drones": [
                {
                    "drone_id": d.drone_id,
                    "endpoint": f"http://localhost:{d.port}",
                }
                for d in drones
            ],
        }
        return web.Response(
            text=json.dumps(payload, indent=2),
            content_type="application/json",
            headers={"Access-Control-Allow-Origin": "*"},
        )

    app = web.Application()
    app.router.add_get("/drones", handle_drones)
    return app


# ── Bootstrap ─────────────────────────────────────────────────────────────────
async def main():
    drones = [
        DroneAgent(drone_id=f"UAV-{i+1:03d}", port=BASE_DRONE_PORT + i)
        for i in range(K)
    ]

    runners = []

    # Start UTM registry
    reg_runner = web.AppRunner(build_registry_app(drones))
    await reg_runner.setup()
    await web.TCPSite(reg_runner, "0.0.0.0", REGISTRY_PORT).start()
    runners.append(reg_runner)
    print(f"[UTM Registry]  http://localhost:{REGISTRY_PORT}/drones")

    # Start one HTTP server per drone
    for drone in drones:
        runner = web.AppRunner(drone.build_app())
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", drone.port).start()
        runners.append(runner)
        print(f"  [{drone.drone_id}]  http://localhost:{drone.port}/telemetry")

    print(f"\nSimulating {K} drones. Press Ctrl+C to stop.\n")

    try:
        await asyncio.Event().wait()   # run forever
    except asyncio.CancelledError:
        pass
    finally:
        for r in runners:
            await r.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
