"""Light installation engine: show player + live commands + web control page."""
import argparse
import asyncio
import importlib
import inspect
import json
import logging
import time
from pathlib import Path

import yaml
from aiohttp import web

import patterns

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger("engine")


# ---------------------------------------------------------------- lights

class Rig:
    """Desired state of the lights, by position 1..n. Sends only changes."""

    def __init__(self, n, out):
        self.n = n
        self.out = out  # out(pos, payload)
        self.state = [dict(on=False, bri=254, color=None) for _ in range(n)]
        self.angles = [i / n for i in range(n)]  # 0..1 clockwise from the top, from the map

    def set(self, pos, on=True, bri=254, color=None, transition=0.0, force=False):
        if not 1 <= pos <= self.n:
            return
        s = self.state[pos - 1]
        bri = int(max(1, min(254, bri)))
        new = dict(on=bool(on), bri=bri if on else s["bri"], color=(color or s["color"]) if on else s["color"])
        if new == s and not force:
            return
        self.state[pos - 1] = new
        payload = {"state": "ON" if on else "OFF", "transition": transition}
        if on:
            payload["brightness"] = bri
            if color:
                payload["color"] = {"hex": color}
        self.out(pos, payload)

    def all(self, on=True, bri=254, color=None, transition=0.0):
        for p in range(1, self.n + 1):
            self.set(p, on, bri=bri, color=color, transition=transition)

    def frame(self, values, color=None, transition=0.0):
        for i, (on, bri) in enumerate(values[: self.n]):
            self.set(i + 1, on, bri=bri, color=color, transition=transition)

    def resync(self, pos=None):
        for p in ([pos] if pos else range(1, self.n + 1)):
            s = self.state[p - 1]
            self.set(p, s["on"], bri=s["bri"], color=s["color"], force=True)

    async def sleep(self, seconds):
        await asyncio.sleep(max(0.0, float(seconds)))


# ---------------------------------------------------------------- engine

class Engine:
    def __init__(self, settings, dry_run=False):
        self.s = settings
        self.dry = dry_run
        self.base = settings["mqtt"].get("base", "zigbee2mqtt")
        self.map_file = ROOT / "data" / "map.json"
        self.show_file = ROOT / settings.get("show", "shows/main.yaml")
        self.lamps = self.load_map()   # [{name, x, y}] in position order
        self.rig = Rig(max(1, len(self.lamps)), self.send_pos)
        self.rig.angles = [l["angle"] for l in self.lamps]
        self.devices = []  # bulb friendly names from Zigbee2MQTT
        self.zdevices = []  # every paired device (for the Bulbs tab)
        self.join_until = 0.0  # permit join end (unix time)
        self.msg = ""  # last message for the Bulbs tab
        self.touchlink = []  # last touchlink scan result
        self.queue = asyncio.Queue()
        self.connected = False
        self.mode = "show"  # show | manual | mapping
        self.current = None
        self.task = None
        self.last_cmd = 0.0

    # -- map
    @staticmethod
    def order(lamps):
        """Sort lamps clockwise from the top (12 o'clock) and add angle 0..1."""
        import math
        out = []
        for l in lamps:
            if l.get("name"):
                ang = (math.atan2(l["x"], -l["y"]) / (2 * math.pi)) % 1.0
                out.append(dict(name=l["name"], x=round(l["x"], 3), y=round(l["y"], 3), angle=round(ang, 4)))
        return sorted(out, key=lambda l: l["angle"])

    def load_map(self):
        import math
        try:
            data = json.loads(self.map_file.read_text())
        except Exception:
            data = {}
        if "lamps" in data:
            return self.order(data["lamps"])
        # old format / no map: placeholders evenly around a circle
        names = data.get("positions") or [None] * self.s.get("lights", 8)
        n = len(names)
        return [dict(name=nm, x=round(0.8 * math.sin(2 * math.pi * i / n), 3), y=round(-0.8 * math.cos(2 * math.pi * i / n), 3),
                     angle=i / n) for i, nm in enumerate(names)]

    def save_map(self, lamps):
        self.lamps = self.order(lamps)
        self.map_file.parent.mkdir(exist_ok=True)
        self.map_file.write_text(json.dumps({"lamps": self.lamps}, indent=2))
        self.rig = Rig(max(1, len(self.lamps)), self.send_pos)
        self.rig.angles = [l["angle"] for l in self.lamps]

    # -- output
    def send_pos(self, pos, payload):
        name = self.lamps[pos - 1]["name"] if pos <= len(self.lamps) else None
        if name:
            self.send(name, payload)

    def request(self, what, payload):
        """Zigbee2MQTT bridge request (pairing, rename, remove, touchlink)."""
        if self.dry:
            log.info("bridge request %s %s", what, payload)
        elif self.connected:
            self.queue.put_nowait((f"{self.base}/bridge/request/{what}", json.dumps(payload)))
        else:
            self.msg = "Zigbee2MQTT not connected"

    def send(self, name, payload):
        if self.dry:
            log.debug("%s <- %s", name, payload)
        elif self.connected:
            self.queue.put_nowait((f"{self.base}/{name}/set", json.dumps(payload)))

    async def mqtt_loop(self):
        import aiomqtt
        m = self.s["mqtt"]
        while True:
            try:
                async with aiomqtt.Client(m.get("host", "localhost"), m.get("port", 1883)) as c:
                    self.connected = True
                    log.info("MQTT connected")
                    await c.subscribe(f"{self.base}/bridge/devices")
                    await c.subscribe(f"{self.base}/bridge/event")
                    await c.subscribe(f"{self.base}/bridge/info")
                    await c.subscribe(f"{self.base}/bridge/response/#")
                    self.rig.resync()
                    writer = asyncio.create_task(self.writer(c))
                    try:
                        async for msg in c.messages:
                            self.on_message(msg.topic.value, msg.payload)
                    finally:
                        writer.cancel()
            except Exception as e:
                log.warning("MQTT: %s, retrying", e)
            self.connected = False
            while not self.queue.empty():
                self.queue.get_nowait()
            await asyncio.sleep(3)

    async def writer(self, c):
        while True:
            topic, payload = await self.queue.get()
            await c.publish(topic, payload)

    def on_message(self, topic, payload):
        try:
            data = json.loads(payload)
        except Exception:
            return
        if "/bridge/response/" in topic:
            what = topic.split("/bridge/response/")[1]
            if data.get("status") != "ok":
                self.msg = f"{what}: {data.get('error', 'failed')}"
            elif what == "touchlink/scan":
                self.touchlink = data.get("data", {}).get("found", [])
                self.msg = f"Touchlink: found {len(self.touchlink)} bulb(s) nearby"
            elif what == "touchlink/factory_reset":
                self.msg = "Reset sent. Turn the bulb off 5 s, then on, with pairing on."
            elif what == "device/rename":
                self.msg = f"Renamed to {data.get('data', {}).get('to')}"
            elif what == "device/remove":
                self.msg = "Removed"
            return
        if topic.endswith("/bridge/info"):
            end = data.get("permit_join_end")
            self.join_until = end / 1000 if end else (time.time() + 1 if data.get("permit_join") else 0)
            return
        if topic.endswith("/bridge/event") and data.get("type") == "device_joined":
            self.msg = "New bulb joined! Wait ~30 s for it to be ready."
        if topic.endswith("/bridge/devices"):
            self.zdevices = [
                dict(name=d["friendly_name"], ieee=d.get("ieee_address"),
                     model=(d.get("definition") or {}).get("description") or d.get("model_id") or "",
                     ready=bool(d.get("interview_completed")) and bool(d.get("definition")))
                for d in data if d.get("type") != "Coordinator"
            ]
            self.devices = sorted(
                d["friendly_name"] for d in data
                if d.get("type") != "Coordinator" and d.get("definition")
                and any(e.get("type") == "light" for e in d["definition"].get("exposes", []))
            )
        elif topic.endswith("/bridge/event") and data.get("type") == "device_announce":
            # a bulb came back after losing power: send it its current state
            name = data.get("data", {}).get("friendly_name")
            names = [l["name"] for l in self.lamps]
            if name in names:
                self.rig.resync(names.index(name) + 1)

    # -- playing
    def stop_task(self):
        if self.task and not self.task.done():
            self.task.cancel()
        self.task = None

    def start_show(self):
        self.stop_task()
        self.mode = "show"
        self.task = asyncio.create_task(self.run_show())

    async def run_show(self):
        while True:
            try:
                show = yaml.safe_load(self.show_file.read_text()) or {}
            except Exception as e:
                log.error("show file: %s", e)
                await asyncio.sleep(5)
                continue
            self.rig.resync()
            steps = show.get("steps") or []
            if not steps:
                await asyncio.sleep(1)
            for step in steps:
                step = dict(step)
                name = step.pop("pattern", None)
                repeat = int(step.pop("repeat", 1))
                for _ in range(repeat):
                    self.current = name
                    try:
                        await patterns.PATTERNS[name](self.rig, **step)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        log.error("show step %s: %s", name, e)
                        await asyncio.sleep(1)
            if not show.get("loop", True):
                self.current = None
                return

    async def run_manual(self, fn, params, loop):
        try:
            while True:
                await fn(self.rig, **params)
                if not loop:
                    break
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error("pattern: %s", e)
        self.current = None

    async def watchdog(self):
        """Go back to the show if nobody sent a command for a while."""
        minutes = self.s.get("auto_resume_minutes", 15)
        while True:
            await asyncio.sleep(10)
            if self.mode != "show" and minutes and time.time() - self.last_cmd > minutes * 60:
                log.info("auto resume show")
                self.start_show()

    # -- commands (used by web page and `lights` CLI)
    def command(self, c):
        self.last_cmd = time.time()
        cmd = c.get("cmd")
        if cmd == "play":
            name = c.get("pattern")
            fn = patterns.PATTERNS.get(name)
            if not fn:
                return {"error": f"unknown pattern {name}", "patterns": list(patterns.PATTERNS)}
            params = c.get("params") or {}
            try:
                inspect.signature(fn).bind(self.rig, **params)
            except TypeError as e:
                return {"error": f"{name}: {e}"}
            self.stop_task()
            self.mode = "manual"
            self.current = name
            self.task = asyncio.create_task(self.run_manual(fn, params, bool(c.get("loop"))))
        elif cmd == "set":
            self.stop_task()
            self.mode = "manual"
            self.current = None
            pos = c.get("pos", "all")
            targets = range(1, self.rig.n + 1) if pos == "all" else ([pos] if isinstance(pos, int) else pos)
            for p in targets:
                s = self.rig.state[int(p) - 1] if 1 <= int(p) <= self.rig.n else None
                if s is None:
                    return {"error": f"no position {p}"}
                on = c.get("on")
                if on == "toggle" or on is None:
                    on = not s["on"]
                self.rig.set(int(p), on, bri=c.get("bri", s["bri"]), color=c.get("color"),
                             transition=c.get("transition", 0))
        elif cmd == "stop":
            self.stop_task()
            self.mode = "manual"
            self.current = None
            self.rig.all(False, transition=c.get("transition", 0.5))
        elif cmd == "resume":
            self.start_show()
        elif cmd == "reload":
            importlib.reload(patterns)
            if self.mode == "show":
                self.start_show()
        elif cmd == "mapping":
            if c.get("active"):
                self.stop_task()
                self.mode = "mapping"
                self.current = None
                for name in self.devices:
                    self.send(name, {"state": "OFF", "transition": 0})
            else:
                self.start_show()
        elif cmd == "permit_join":
            t = 254 if c.get("on", True) else 0
            self.request("permit_join", {"time": t})
            self.join_until = time.time() + t if t else 0
            if self.dry:
                self.msg = "(dry-run) pairing on" if t else "(dry-run) pairing off"
        elif cmd == "rename":
            old, new = c.get("name"), (c.get("to") or "").strip()
            if not new:
                return {"error": "empty name"}
            self.request("device/rename", {"from": old, "to": new, "homeassistant_rename": False})
            changed = False
            for l in self.lamps:  # keep the map in sync
                if l["name"] == old:
                    l["name"], changed = new, True
            if changed:
                self.save_map(self.lamps)
                if self.mode == "show":
                    self.start_show()
            if self.dry:
                for d in self.zdevices:
                    if d["name"] == old:
                        d["name"] = new
        elif cmd == "remove":
            self.request("device/remove", {"id": c.get("name"), "force": bool(c.get("force"))})
        elif cmd == "touchlink_scan":
            self.touchlink = []
            self.msg = "Scanning… (about 1 minute)"
            self.request("touchlink/scan", {})
        elif cmd == "touchlink_reset":
            body = {k: c[k] for k in ("ieee_address", "channel") if k in c}
            self.request("touchlink/factory_reset", body)
            self.msg = "Resetting…"
        elif cmd == "identify":
            asyncio.create_task(self.identify(c["name"]))
        elif cmd == "save_map":
            self.save_map(c.get("lamps", []))
            self.start_show()
        elif cmd not in (None, "status"):
            return {"error": f"unknown command {cmd}"}
        return self.state()

    async def identify(self, name):
        for _ in range(3):
            self.send(name, {"state": "ON", "brightness": 254, "transition": 0})
            await asyncio.sleep(0.4)
            self.send(name, {"state": "OFF", "transition": 0})
            await asyncio.sleep(0.4)
        self.send(name, {"state": "ON", "brightness": 254, "transition": 0})

    def state(self):
        return {
            "mode": self.mode,
            "current": self.current,
            "mqtt": "dry-run" if self.dry else ("connected" if self.connected else "disconnected"),
            "lights": [dict(pos=i + 1, **self.lamps[i], **self.rig.state[i]) for i in range(min(self.rig.n, len(self.lamps)))],
            "devices": self.devices,
            "zdevices": self.zdevices,
            "join_left": max(0, int(self.join_until - time.time())),
            "msg": self.msg,
            "touchlink": self.touchlink,
            "patterns": {k: (inspect.getdoc(f) or "", str(inspect.signature(f)).replace("(rig, ", "(").replace("(rig)", "()"))
                         for k, f in patterns.PATTERNS.items()},
        }


# ---------------------------------------------------------------- web

def make_app(engine):
    app = web.Application()
    web_dir = Path(__file__).parent / "web"

    async def index(_):
        return web.FileResponse(web_dir / "index.html")

    async def state(_):
        return web.json_response(engine.state())

    async def cmd(req):
        try:
            body = await req.json()
        except Exception:
            return web.json_response({"error": "bad json"}, status=400)
        res = engine.command(body)
        return web.json_response(res, status=400 if "error" in res else 200)

    app.router.add_get("/", index)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/cmd", cmd)
    return app


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "config" / "settings.yaml"))
    ap.add_argument("--dry-run", action="store_true", help="no Zigbee, preview only")
    ap.add_argument("--port", type=int)
    args = ap.parse_args()
    settings = yaml.safe_load(Path(args.config).read_text())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    engine = Engine(settings, dry_run=args.dry_run)
    if args.dry_run:
        engine.devices = [f"bulb_{c}" for c in "ABCDEFGHIJKL"]
        engine.zdevices = [dict(name=n, ieee="0x00", model="Hue white and color", ready=True) for n in engine.devices]
        engine.zdevices.append(dict(name="0x001788010dbc9999", ieee="0x001788010dbc9999", model="Hue white", ready=True))
    else:
        asyncio.create_task(engine.mqtt_loop())
    asyncio.create_task(engine.watchdog())
    engine.start_show()

    w = settings.get("web", {})
    runner = web.AppRunner(make_app(engine), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, w.get("host", "0.0.0.0"), args.port or w.get("port", 80)).start()
    log.info("web on port %s", args.port or w.get("port", 80))
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
