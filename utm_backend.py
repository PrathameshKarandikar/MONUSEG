"""
UTM Analytics Backend
=====================
Sits between the drone simulators and the frontend dashboard.

Flow:
  1. On startup → fetch drone IDs from UTM registry (localhost:7000/drones)
  2. Every POLL_INTERVAL seconds → fetch /telemetry from each registered drone
  3. Persist latest state + a short rolling history in memory
  4. Expose REST + WebSocket endpoints for the frontend

Endpoints exposed on port 8000:
  GET  /api/fleet          → latest snapshot of all drones
  GET  /api/drone/{id}     → latest snapshot for one drone
  GET  /api/drone/{id}/history → last N telemetry readings
  GET  /api/analytics      → aggregated stats (conflicts, avg battery, etc.)
  WS   /ws                 → pushed fleet update every POLL_INTERVAL seconds

Install:  pip install aiohttp
Run:      python utm_backend.py   (start drone_simulator.py first)
"""

import asyncio
import json
import logging
import time
from collections import deque
from typing import Optional

from aiohttp import web, ClientSession, ClientConnectorError

# ── Configuration ─────────────────────────────────────────────────────────────
REGISTRY_URL   = "http://localhost:7000/drones"
BACKEND_PORT   = 8000
POLL_INTERVAL  = 2.0      # seconds between telemetry fetches
HISTORY_MAXLEN = 60       # rolling readings kept per drone (~2 min at 2 s)
CONFLICT_DIST  = 0.008    # ~800 m in decimal degrees (rough proximity check)

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)s  %(message)s")
log = logging.getLogger("utm-backend")

CORS = {
    "Access-Control-Allow-Origin":  "*",
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
}


# ── In-memory state ───────────────────────────────────────────────────────────
class UTMState:
    def __init__(self):
        # drone_id → {"drone_id": ..., "endpoint": ...}
        self.registry:  dict[str, dict] = {}
        # drone_id → latest telemetry dict
        self.latest:    dict[str, dict] = {}
        # drone_id → deque of telemetry dicts
        self.history:   dict[str, deque] = {}
        # list of active WebSocket connections
        self.ws_clients: list[web.WebSocketResponse] = []
        # active conflict pairs: set of frozenset({id_a, id_b})
        self.conflicts: set = set()

    # ── Registry ──────────────────────────────────────────────────────────────
    async def refresh_registry(self, session: ClientSession):
        """Fetch drone list from UTM registry and update internal map."""
        try:
            async with session.get(REGISTRY_URL, timeout=5) as resp:
                data = await resp.json(content_type=None)
                for entry in data.get("drones", []):
                    did = entry["drone_id"]
                    self.registry[did] = entry
                    if did not in self.history:
                        self.history[did] = deque(maxlen=HISTORY_MAXLEN)
                log.info("Registry: %d drone(s) registered", len(self.registry))
        except Exception as exc:
            log.warning("Registry fetch failed: %s", exc)

    # ── Telemetry poll ────────────────────────────────────────────────────────
    async def poll_drone(self, session: ClientSession, drone_id: str, endpoint: str):
        """Fetch /telemetry from one drone and store the result."""
        url = f"{endpoint}/telemetry"
        try:
            async with session.get(url, timeout=3) as resp:
                data = await resp.json(content_type=None)
                data["fetched_at"] = round(time.time(), 3)
                self.latest[drone_id]  = data
                self.history[drone_id].append(data)
        except ClientConnectorError:
            log.warning("Drone %s unreachable at %s", drone_id, url)
            # Mark as lost-link but keep last known reading
            if drone_id in self.latest:
                self.latest[drone_id]["status"] = "LINK_LOST"
        except Exception as exc:
            log.warning("Poll error for %s: %s", drone_id, exc)

    async def poll_all(self, session: ClientSession):
        """Concurrently poll every registered drone."""
        tasks = [
            self.poll_drone(session, did, entry["endpoint"])
            for did, entry in self.registry.items()
        ]
        await asyncio.gather(*tasks)
        self._detect_conflicts()

    # ── Conflict detection ────────────────────────────────────────────────────
    def _detect_conflicts(self):
        """Flag drone pairs that are within CONFLICT_DIST of each other."""
        self.conflicts.clear()
        ids = list(self.latest.keys())
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                a, b = self.latest[ids[i]], self.latest[ids[j]]
                if abs(a["lat"] - b["lat"]) < CONFLICT_DIST and \
                   abs(a["lon"] - b["lon"]) < CONFLICT_DIST:
                    self.conflicts.add(frozenset({ids[i], ids[j]}))

    # ── Analytics snapshot ────────────────────────────────────────────────────
    def analytics_snapshot(self) -> dict:
        readings = list(self.latest.values())
        if not readings:
            return {"error": "no data yet"}

        batteries = [r["battery_pct"] for r in readings if "battery_pct" in r]
        speeds    = [r["speed_ms"]    for r in readings if "speed_ms"    in r]
        alts      = [r["altitude_m"]  for r in readings if "altitude_m"  in r]

        status_counts: dict[str, int] = {}
        for r in readings:
            s = r.get("status", "UNKNOWN")
            status_counts[s] = status_counts.get(s, 0) + 1

        conflict_list = [list(pair) for pair in self.conflicts]

        return {
            "timestamp":       round(time.time(), 3),
            "active_drones":   len(readings),
            "conflict_count":  len(self.conflicts),
            "conflicts":       conflict_list,
            "avg_battery_pct": round(sum(batteries) / len(batteries), 1) if batteries else None,
            "min_battery_pct": round(min(batteries), 1) if batteries else None,
            "avg_speed_ms":    round(sum(speeds)    / len(speeds),    1) if speeds    else None,
            "avg_altitude_m":  round(sum(alts)      / len(alts),      1) if alts      else None,
            "status_breakdown": status_counts,
        }

    # ── WebSocket broadcast ───────────────────────────────────────────────────
    async def broadcast(self, payload: dict):
        """Send a JSON message to every connected WebSocket client."""
        message = json.dumps(payload)
        dead = []
        for ws in self.ws_clients:
            try:
                await ws.send_str(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.ws_clients.remove(ws)


# ── Background poller ─────────────────────────────────────────────────────────
async def poller_loop(state: UTMState):
    async with ClientSession() as session:
        # Initial registry load
        await state.refresh_registry(session)

        while True:
            start = time.monotonic()

            # Re-sync registry every 10 polls in case drones register late
            if int(start) % (POLL_INTERVAL * 10) < POLL_INTERVAL:
                await state.refresh_registry(session)

            await state.poll_all(session)

            # Push fleet update to WebSocket clients
            if state.latest:
                await state.broadcast({
                    "event":    "fleet_update",
                    "fleet":    list(state.latest.values()),
                    "analytics": state.analytics_snapshot(),
                })

            # Precise interval: subtract time already spent
            elapsed = time.monotonic() - start
            await asyncio.sleep(max(0, POLL_INTERVAL - elapsed))


# ── HTTP handlers ─────────────────────────────────────────────────────────────
def json_response(data, status=200):
    return web.Response(
        text=json.dumps(data, indent=2),
        status=status,
        content_type="application/json",
        headers=CORS,
    )


def make_handlers(state: UTMState):

    async def get_fleet(_req):
        """Latest telemetry for all drones."""
        return json_response({
            "timestamp": round(time.time(), 3),
            "count":     len(state.latest),
            "fleet":     list(state.latest.values()),
        })

    async def get_drone(req):
        """Latest telemetry for a single drone."""
        did = req.match_info["drone_id"]
        data = state.latest.get(did)
        if data is None:
            return json_response({"error": f"drone {did!r} not found"}, status=404)
        return json_response(data)

    async def get_history(req):
        """Rolling telemetry history for a single drone."""
        did = req.match_info["drone_id"]
        hist = state.history.get(did)
        if hist is None:
            return json_response({"error": f"drone {did!r} not found"}, status=404)
        return json_response({
            "drone_id": did,
            "count":    len(hist),
            "readings": list(hist),
        })

    async def get_analytics(_req):
        """Aggregated fleet analytics."""
        return json_response(state.analytics_snapshot())

    async def get_registry(_req):
        """Registered drones as seen by UTM."""
        return json_response({
            "count":  len(state.registry),
            "drones": list(state.registry.values()),
        })

    async def ws_handler(req):
        """WebSocket: client subscribes and receives fleet updates each poll cycle."""
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        state.ws_clients.append(ws)
        log.info("WS client connected (total: %d)", len(state.ws_clients))

        # Send current state immediately on connect
        if state.latest:
            await ws.send_str(json.dumps({
                "event":     "fleet_update",
                "fleet":     list(state.latest.values()),
                "analytics": state.analytics_snapshot(),
            }))

        try:
            async for msg in ws:
                pass   # we only push; ignore inbound messages
        finally:
            if ws in state.ws_clients:
                state.ws_clients.remove(ws)
            log.info("WS client disconnected (total: %d)", len(state.ws_clients))

        return ws

    async def options_handler(_req):
        return web.Response(status=204, headers=CORS)

    return get_fleet, get_drone, get_history, get_analytics, get_registry, ws_handler, options_handler


# ── App factory ───────────────────────────────────────────────────────────────
def build_app(state: UTMState) -> web.Application:
    (get_fleet, get_drone, get_history,
     get_analytics, get_registry, ws_handler, options_handler) = make_handlers(state)

    app = web.Application()
    app.router.add_get ("/api/fleet",                 get_fleet)
    app.router.add_get ("/api/drone/{drone_id}",      get_drone)
    app.router.add_get ("/api/drone/{drone_id}/history", get_history)
    app.router.add_get ("/api/analytics",             get_analytics)
    app.router.add_get ("/api/registry",              get_registry)
    app.router.add_get ("/ws",                        ws_handler)
    app.router.add_route("OPTIONS", "/{path_info:.*}", options_handler)

    async def on_startup(_app):
        _app["poller"] = asyncio.create_task(poller_loop(state))

    async def on_cleanup(_app):
        task = _app.get("poller")
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


# ── Entry point ───────────────────────────────────────────────────────────────
def main():
    state = UTMState()
    app   = build_app(state)

    log.info("UTM Analytics Backend starting on http://0.0.0.0:%d", BACKEND_PORT)
    log.info("Endpoints:")
    log.info("  GET  /api/fleet")
    log.info("  GET  /api/drone/{id}")
    log.info("  GET  /api/drone/{id}/history")
    log.info("  GET  /api/analytics")
    log.info("  GET  /api/registry")
    log.info("  WS   /ws")

    web.run_app(app, host="0.0.0.0", port=BACKEND_PORT, print=None)


if __name__ == "__main__":
    main()
