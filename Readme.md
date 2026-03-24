**Prerequisite**: pip install aiohttp





**How to run:**



\# Terminal 1

python drone\_simulator.py



\# Terminal 2

python utm\_backend.py



\# Browser — open dashboard.html



....................................................................................................................................................................................





Here's a walkthrough of all three files and how they connect.



**drone\_simulator.py — The fake drone network**



The goal of this file is to pretend to be a fleet of real drones, each sitting on the network at its own address.

DroneAgent class is the core. Each drone instance holds its own physical state — latitude, longitude, altitude, speed, heading, battery, and signal strength. When the backend calls /telemetry, the tick() method runs first: it moves the drone one step forward using basic trigonometry (heading angle → lat/lon displacement), slightly randomises the heading so drones meander rather than fly in straight lines, bounces off the Mumbai bounding box edges, and degrades battery and signal. The result gets serialised as a JSON dict and returned.

build\_registry\_app() creates a separate tiny server on port 7000. Its only job is GET /drones, which returns a list of every drone's ID and its http://localhost:700X address. This is the UTM registry — the backend's single source of truth for "which drones exist and where do I reach them."

main() spins up K+1 independent aiohttp servers — one registry and one per drone — all running concurrently inside a single asyncio event loop. Each drone gets port 7001 + index. Everything runs until Ctrl+C.



....................................................................................................................................................................................



**utm\_backend.py — The pipeline / analytics server**



This is the central brain. It knows about drones by asking the registry, polls each one, and serves the results to the frontend.

UTMState is a plain Python object that holds all in-memory data: registry (drone ID → endpoint), latest (drone ID → most recent telemetry), history (drone ID → a rolling deque of the last 60 readings), conflicts (active proximity pairs), and ws\_clients (open WebSocket connections).

poller\_loop() is the heartbeat. It runs as a background asyncio task and repeats every 2 seconds. Each cycle it calls poll\_all(), which fires off a concurrent aiohttp GET to every registered drone's /telemetry endpoint simultaneously using asyncio.gather(). The results land in state.latest and state.history. After polling, it calls \_detect\_conflicts() — a simple O(n²) pairwise loop that flags any two drones within \~800 m of each other. Then it calls broadcast() to push the updated fleet state to every connected WebSocket client.

The REST handlers are thin wrappers around UTMState. /api/fleet reads state.latest, /api/analytics calls analytics\_snapshot() which computes averages and counts on the fly, /api/drone/:id/history returns the deque for one drone. All responses include CORS headers so the HTML file can fetch from a different origin.

The WebSocket handler adds the incoming connection to state.ws\_clients and then just waits — it doesn't do anything on receiving messages. The poller\_loop is the one that pushes updates. On first connect, the handler immediately sends the current state so the dashboard doesn't wait up to 2 seconds for the first frame.



....................................................................................................................................................................................



**dashboard.html — The frontend**



A single self-contained HTML file. No build step, no framework.

Boot sequence — on load it immediately calls GET /api/fleet over REST to get the current drone positions (so the map isn't blank while WebSocket is connecting), then opens a WebSocket to /ws. From that point on, every fleet\_update event received over the socket calls ingestFleetUpdate(), which updates the fleet and trailStore objects, then re-renders the analytics, the fleet list panel, and the canvas map.

The canvas map redraws at \~30 fps via setInterval(drawMap, 33). latLonToXY() is a simple linear projection that maps the Mumbai lat/lon bounding box to canvas pixel coordinates. For each drone it draws a flight trail (faded coloured polyline of past positions stored in trailStore), a heading vector (short line pointing in the drone's current direction), and a cross-shaped drone icon with a glow effect. Zones (Low-Alt, Restricted, No-Fly) are static coloured rectangles drawn on every frame.

trailStore keeps the last 25 positions per drone. Each ingestFleetUpdate() call appends the new lat/lon and shifts off the oldest if the array exceeds 25 entries — giving the trailing-path effect.

Selection works by clicking on the canvas: the click handler measures pixel distance from the click point to each drone's canvas position, picks the nearest one within 20px, and sets selectedId. The fleet panel highlights the matching card and the telemetry detail panel at the bottom shows that drone's full data.



....................................................................................................................................................................................





How the three files connect



drone\_simulator.py          utm\_backend.py             dashboard.html

──────────────────          ──────────────             ──────────────

port 7000  /drones    ←──── GET /drones (startup)

port 7001  /telemetry ←──── GET /telemetry (every 2s) ──→ GET /api/fleet  (boot)

port 7002  /telemetry ←────                            ──→ WS  /ws        (live)

...



The simulator never talks to the backend — it just answers questions. The backend is the only active poller; the frontend is purely reactive, receiving whatever the backend pushes over WebSocket.

