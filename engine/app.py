"""Light installation engine: show player + live commands + web control page."""
import argparse
import asyncio
import importlib
import inspect
import json
import os
import logging
import time
from pathlib import Path

import yaml
from aiohttp import web

import patterns

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger("engine")


# ---------------------------------------------------------------- lights

def kelvin_hex(k):
    """Approximate RGB of a white of k kelvin (for blending and the preview)."""
    import math
    t = k / 100
    r = 255 if t <= 66 else 329.7 * (t - 60) ** -0.1332
    g = 99.47 * math.log(t) - 161.12 if t <= 66 else 288.1 * (t - 60) ** -0.0755
    b = 255 if t >= 66 else (0 if t <= 19 else 138.5 * math.log(t - 10) - 305.04)
    return "#" + "".join(f"{int(max(0, min(255, v))):02x}" for v in (r, g, b))


def mix(a, b, t):
    """Blend two colours, t = 0..1. Colours are '#rrggbb' or 'k2700' (white, kelvin)."""
    if a.startswith("k") and b.startswith("k"):
        return f"k{round(int(a[1:]) + (int(b[1:]) - int(a[1:])) * t)}"
    a = kelvin_hex(int(a[1:])) if a.startswith("k") else a
    b = kelvin_hex(int(b[1:])) if b.startswith("k") else b
    ca = [int(a[i:i + 2], 16) for i in (1, 3, 5)]
    cb = [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(ca, cb))


class Outbox:
    """Messages waiting for Zigbee. A newer command for the same bulb replaces the waiting one,
    and at most `rate` messages per second go out, so effects can never flood the network."""

    def __init__(self, rate=25):
        from collections import OrderedDict
        self.pending = OrderedDict()
        self.ev = asyncio.Event()
        self.gap = 1.0 / rate
        self.n = 0

    def put_nowait(self, item):
        topic, payload = item
        if topic.endswith("/set"):
            self.pending[topic] = payload  # same bulb: keep only the newest
        else:
            self.n += 1
            self.pending[(topic, self.n)] = payload
        self.ev.set()

    async def get(self):
        while not self.pending:
            self.ev.clear()
            await self.ev.wait()
        key, payload = self.pending.popitem(last=False)
        return (key[0] if isinstance(key, tuple) else key), payload

    def clear(self):
        self.pending.clear()


class Rig:
    """Lights by position 1..n. Patterns set the 'pattern state'; what is sent to a bulb
    also uses the lamp's own colour/level, the master intensity and the smoothness."""

    def __init__(self, n, out, look=None):
        self.n = n
        self.out = out  # out(pos, payload)
        self.look = look or (lambda pos: (None, 1.0))  # per-lamp (colour, level 0..1)
        self.master = 1.0  # intensity for all, 0..1
        self.smooth = 0.0  # minimum fade time in seconds
        self.state = [dict(on=False, bri=254, color=None) for _ in range(n)]
        self.sent = [None] * n
        self.angles = [i / n for i in range(n)]  # 0..1 clockwise from the top, from the map
        self.group = lambda payload: False  # all bulbs in one message, if available

    def set(self, pos, on=True, bri=254, color=None, transition=0.0, force=False):
        if not 1 <= pos <= self.n:
            return
        s = self.state[pos - 1]
        self.state[pos - 1] = dict(on=bool(on), bri=int(max(1, min(254, bri))) if on else s["bri"],
                                   color=color if on else s["color"])
        self.push(pos, transition, force)

    def effective(self, pos):
        s = self.state[pos - 1]
        lamp_color, level = self.look(pos)
        bri = int(max(1, min(254, s["bri"] * level * self.master)))
        return s["on"] and level > 0 and self.master > 0, bri, s["color"] or lamp_color

    def push(self, pos, transition=0.0, force=False):
        on, bri, color = self.effective(pos)
        key = (on, bri, color) if on else (False,)
        if key == self.sent[pos - 1] and not force:
            return
        self.sent[pos - 1] = key
        payload = {"state": "ON" if on else "OFF", "transition": round(max(transition, self.smooth), 2)}
        if on:
            payload["brightness"] = bri
            if color:
                if color.startswith("k"):  # true white from the bulb's white LEDs
                    payload["color_temp"] = max(153, min(500, round(1e6 / int(color[1:]))))
                else:
                    payload["color"] = {"hex": color}
        self.out(pos, payload)

    def all(self, on=True, bri=254, color=None, transition=0.0):
        for p in range(1, self.n + 1):
            self.set(p, on, bri=bri, color=color, transition=transition)

    def frame(self, values, color=None, transition=0.0):
        for i, (on, bri) in enumerate(values[: self.n]):
            self.set(i + 1, on, bri=bri, color=color, transition=transition)

    def assume(self, on):
        """Lamps were switched together (group); record it without sending."""
        for p in range(1, self.n + 1):
            self.state[p - 1]["on"] = on
            self.sent[p - 1] = None

    def resync(self, pos=None):
        for p in ([pos] if pos else range(1, self.n + 1)):
            self.push(p, force=True)

    def refresh(self, transition=0.4):
        """Re-send lamps whose result changed (after a master / lamp colour change)."""
        for p in range(1, self.n + 1):
            self.push(p, transition)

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
        self.looks_file = ROOT / "data" / "looks.json"
        try:
            self.looks = json.loads(self.looks_file.read_text())
        except Exception:
            self.looks = {}
        self.looks.setdefault("master", 1.0)
        self.looks.setdefault("smooth", 0.4)
        self.looks.setdefault("lamps", {})
        self.looks.setdefault("color_period", 20.0)  # seconds for colour 1 -> 2 -> 1
        self.looks.setdefault("color_spread", True)  # colours travel around the tree
        self.label = "show"  # which preset button is active
        self.last_play = None  # last preset command (to come back after editing)
        self.identifying = None
        self.before_scene = None
        self.update_ready = False
        self.lamps = self.load_map()   # [{name, x, y}] in position order
        self.make_rig()
        self.devices = []  # bulb friendly names from Zigbee2MQTT
        self.zdevices = []  # every paired device (for the Bulbs tab)
        self.join_until = 0.0  # permit join end (unix time)
        self.msg = ""  # last message for the Bulbs tab
        self.touchlink = []  # last touchlink scan result
        self.queue = Outbox(rate=25)
        self.groups = {}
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
        self.ensure_group()
        self.make_rig()

    def make_rig(self):
        self.rig = Rig(max(1, len(self.lamps)), self.send_pos, self.lamp_look)
        self.rig.angles = [l["angle"] for l in self.lamps] or [0.0]
        self.rig.master = self.looks["master"]
        self.rig.group = self.group_send
        self.rig.smooth = self.looks["smooth"]

    def lamp_key(self, pos):
        """Lamp settings are stored by bulb name (or position if not mapped yet)."""
        name = self.lamps[pos - 1]["name"] if pos <= len(self.lamps) else None
        return name or f"pos{pos}"

    def lamp_look(self, pos):
        cfg = self.looks["lamps"].get(self.lamp_key(pos), {})
        c1, c2 = cfg.get("color"), cfg.get("color2")
        if c1 and c2:
            import math
            phase = time.time() / max(1.0, self.looks["color_period"])
            if self.looks["color_spread"] and pos <= len(self.rig.angles):
                phase += self.rig.angles[pos - 1]
            c1 = mix(c1, c2, 0.5 - 0.5 * math.cos(2 * math.pi * phase))
        return c1, cfg.get("level", 1.0)

    async def color_drift(self):
        """Lamps with two colours: send the in-between colour every 2 s; the bulb fades itself."""
        while True:
            await asyncio.sleep(2)
            if any(c.get("color2") for c in self.looks["lamps"].values()):
                self.rig.refresh(transition=2.0)

    def save_looks(self):
        self.looks_file.parent.mkdir(exist_ok=True)
        self.looks_file.write_text(json.dumps(self.looks, indent=2))

    # -- output
    def send_pos(self, pos, payload):
        name = self.lamps[pos - 1]["name"] if pos <= len(self.lamps) else None
        if name:
            self.send(name, payload)

    GROUP = "lights_all"

    def ensure_group(self):
        """Keep a Zigbee group with every mapped bulb: one message switches all (used by strobe)."""
        if self.dry:
            return
        if self.GROUP not in self.groups:
            if not getattr(self, "_group_asked", False):
                self._group_asked = True
                self.request("group/add", {"friendly_name": self.GROUP})
            return
        ieee = {d["name"]: d["ieee"] for d in self.zdevices}
        for l in self.lamps:
            addr = ieee.get(l["name"])
            if addr and addr not in self.groups[self.GROUP]:
                self.request("group/members/add", {"group": self.GROUP, "device": l["name"]})

    def group_send(self, payload):
        """Send to all bulbs at once if the group is ready; returns False if not."""
        members = self.groups.get(self.GROUP) or set()
        if self.dry or len(members) < len([l for l in self.lamps if l["name"]]):
            return False
        self.send(self.GROUP, payload)
        return True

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
                    await c.subscribe(f"{self.base}/bridge/groups")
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
            self.queue.clear()
            await asyncio.sleep(3)

    async def writer(self, c):
        while True:
            topic, payload = await self.queue.get()
            await c.publish(topic, payload)
            await asyncio.sleep(self.queue.gap)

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
        if topic.endswith("/bridge/groups"):
            self.groups = {g["friendly_name"]: {m.get("ieee_address") for m in g.get("members", [])} for g in data}
            self.ensure_group()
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
            self.ensure_group()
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
        self.label = "show"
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

    async def git(self, *args):
        p = await asyncio.create_subprocess_exec("git", "-C", str(ROOT), *args,
                                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await p.communicate()
        return p.returncode, out.decode().strip()

    async def check_updates(self):
        """The update timer only downloads; here we just notice that a new version is waiting."""
        while True:
            try:
                _, here = await self.git("rev-parse", "HEAD")
                ok, there = await self.git("rev-parse", "@{u}")
                self.update_ready = ok == 0 and here != there
            except Exception:
                pass
            await asyncio.sleep(60)

    async def do_update(self):
        try:  # get the newest if online; works offline with what was already downloaded
            await asyncio.wait_for(self.git("fetch", "-q", "origin"), 20)
        except Exception:
            pass
        code, out = await self.git("merge", "--ff-only", "@{u}")
        if code != 0:
            self.msg = "Update failed: " + out[-200:]
            return
        self.save_scene()
        log.info("updated, restarting")
        await asyncio.sleep(0.5)
        os._exit(0)  # systemd starts the new version, which restores the scene

    async def watchdog(self):
        """Leave temporary modes when forgotten; optional auto return to the show."""
        minutes = self.s.get("auto_resume_minutes", 0)
        while True:
            await asyncio.sleep(10)
            idle = time.time() - self.last_cmd
            if self.mode == "mapping" and idle > 600:  # map page left open
                self.restore_scene()
            elif self.mode != "show" and minutes and idle > minutes * 60:
                log.info("auto resume show")
                self.start_show()

    # -- commands (used by web page and `lights` CLI)
    def command(self, c):
        res = self._command(c)
        if c.get("cmd") in ("play", "set", "stop", "resume", "edit", "mapping", "save_map", "rename") and "error" not in res:
            self.save_scene()
        return res

    # -- remember what is running, so a restart / power cut comes back to it
    def scene_now(self, mode=None, last_play=None):
        mode = mode or self.mode
        if mode == "show":
            return {"mode": "show"}
        if mode == "manual" and (last_play or (self.current and self.last_play)):
            return {"mode": "play", "play": last_play or self.last_play}
        return {"mode": "static", "state": [dict(x) for x in self.rig.state], "label": self.label}

    def save_scene(self):
        if self.mode == "mapping":
            return  # temporary: keep the scene from before
        if self.mode == "edit":
            scene = {"mode": "edit", "before": self.before_scene}
        else:
            scene = self.scene_now()
        f = ROOT / "data" / "scene.json"
        f.parent.mkdir(exist_ok=True)
        f.write_text(json.dumps(scene))

    def restore_scene(self):
        try:
            scene = json.loads((ROOT / "data" / "scene.json").read_text())
        except Exception:
            scene = {"mode": "show"}
        self.apply_scene(scene)

    def apply_scene(self, scene):
        if scene.get("mode") == "edit":  # restart while editing: stay calm, keep what to go back to
            self.before_scene = scene.get("before") or {"mode": "show"}
            self.mode, self.current, self.label = "edit", None, None
            self.rig.all(True, bri=254, transition=1.0)
            return
        if scene.get("mode") == "play":
            self._command(scene["play"])
        elif scene.get("mode") == "static" and len(scene.get("state", [])) == self.rig.n:
            self.mode, self.label, self.current = "manual", scene.get("label"), None
            self.stop_task()
            self.rig.state = [dict(x) for x in scene["state"]]
            self.rig.resync()
        else:
            self.start_show()

    def _command(self, c):
        self.last_cmd = time.time()
        cmd = c.get("cmd")
        if cmd == "play":
            self.last_play = dict(c)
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
            self.label = c.get("label") or name
            self.task = asyncio.create_task(self.run_manual(fn, params, bool(c.get("loop"))))
        elif cmd == "set":
            self.stop_task()
            self.mode = "manual"
            self.current = None
            self.label = None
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
            self.label = "off"
            self.rig.all(False, transition=c.get("transition", 0.5))
        elif cmd == "resume":
            self.start_show()
        elif cmd == "reload":
            importlib.reload(patterns)
            if self.mode == "show":
                self.start_show()
        elif cmd == "edit":
            # editing a lamp: pause effects, all lamps steady on in their colours
            if c.get("active"):
                if self.mode != "edit":
                    self.before_scene = self.scene_now()
                self.stop_task()
                self.mode = "edit"
                self.current = None
                self.rig.all(True, bri=254, transition=1.0)
            elif self.mode == "edit":
                self.apply_scene(getattr(self, "before_scene", None) or {"mode": "show"})
        elif cmd == "mapping":
            if c.get("active"):
                self.stop_task()
                self.mode = "mapping"
                self.current = None
                self.label = None
                self.identifying = None
                for name in self.devices:  # calm: everything softly on
                    self.send(name, {"state": "ON", "brightness": 50, "transition": 1.5})
            else:
                self.start_show()
        elif cmd == "update":
            asyncio.create_task(self.do_update())
        elif cmd == "master":
            self.looks["master"] = self.rig.master = max(0.0, min(1.0, float(c.get("value", 1))))
            self.save_looks()
            self.rig.refresh()
        elif cmd == "color_period":
            self.looks["color_period"] = max(2.0, min(600.0, float(c.get("value", 20))))
            self.save_looks()
        elif cmd == "color_spread":
            self.looks["color_spread"] = bool(c.get("value"))
            self.save_looks()
        elif cmd == "smooth":
            self.looks["smooth"] = self.rig.smooth = max(0.0, min(3.0, float(c.get("value", 0))))
            self.save_looks()
        elif cmd == "lamp":
            # remember a lamp's own colour / brightness level (by bulb name)
            name = c.get("name")
            if not name and c.get("pos") and 1 <= int(c["pos"]) <= len(self.lamps):
                name = self.lamp_key(int(c["pos"]))
            if not name:
                return {"error": "which lamp?"}
            cfg = self.looks["lamps"].setdefault(name, {})
            if c.get("all"):  # copy to every lamp
                for p in range(1, len(self.lamps) + 1):
                    self.looks["lamps"][self.lamp_key(p)] = dict(cfg)
                cfg = self.looks["lamps"][name]
            if "color" in c:
                cfg["color"] = c["color"] or None
            if "color2" in c:
                cfg["color2"] = c["color2"] or None
            if "level" in c:
                cfg["level"] = max(0.0, min(1.0, float(c["level"])))
            if c.get("clear"):
                self.looks["lamps"].pop(name, None)
            self.save_looks()
            self.rig.refresh()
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
            if old in self.looks["lamps"]:  # keep remembered colour
                self.looks["lamps"][new] = self.looks["lamps"].pop(old)
                self.save_looks()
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
        elif cmd == "patterns":
            st = self.state()
            st["patterns"] = {k: (inspect.getdoc(f) or "", str(inspect.signature(f)).replace("(rig, ", "(").replace("(rig)", "()"))
                              for k, f in patterns.PATTERNS.items()}
            return st
        elif cmd not in (None, "status"):
            return {"error": f"unknown command {cmd}"}
        return self.state()

    async def identify(self, name):
        """Blink one bulb. While mapping the others stay softly on and it stays bright until the next."""
        mapping = self.mode == "mapping"
        if mapping and self.identifying and self.identifying != name:
            self.send(self.identifying, {"state": "ON", "brightness": 50, "transition": 0.5})
        self.identifying = name
        low = {"state": "ON", "brightness": 5, "transition": 0} if mapping else {"state": "OFF", "transition": 0}
        for _ in range(3):
            self.send(name, {"state": "ON", "brightness": 254, "transition": 0})
            await asyncio.sleep(0.4)
            self.send(name, low)
            await asyncio.sleep(0.4)
        self.send(name, {"state": "ON", "brightness": 254, "transition": 0})

    def light_info(self, pos):
        on, bri, color = self.rig.effective(pos)
        _, level = self.lamp_look(pos)
        cfg = self.looks["lamps"].get(self.lamp_key(pos), {})
        return dict(pos=pos, **self.lamps[pos - 1], on=on, bri=bri, color=color,
                    lamp_color=cfg.get("color"), color2=cfg.get("color2"), level=level)

    def state(self):
        return {
            "mode": self.mode,
            "current": self.current,
            "mqtt": "dry-run" if self.dry else ("connected" if self.connected else "disconnected"),
            "lights": [self.light_info(i + 1) for i in range(min(self.rig.n, len(self.lamps)))],
            "label": self.label,
            "update_ready": self.update_ready,
            "master": self.looks["master"],
            "smooth": self.looks["smooth"],
            "color_period": self.looks["color_period"],
            "color_spread": self.looks["color_spread"],
            "devices": self.devices,
            "zdevices": self.zdevices,
            "join_left": max(0, int(self.join_until - time.time())),
            "msg": self.msg,
            "touchlink": self.touchlink,
        }


# ---------------------------------------------------------------- web

def make_app(engine):
    app = web.Application()
    web_dir = Path(__file__).parent / "web"

    async def index(_):
        # no-cache: the phone always gets the newest page after an update
        return web.FileResponse(web_dir / "index.html", headers={"Cache-Control": "no-cache"})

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
    asyncio.create_task(engine.color_drift())
    asyncio.create_task(engine.check_updates())
    engine.restore_scene()

    w = settings.get("web", {})
    runner = web.AppRunner(make_app(engine), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, w.get("host", "0.0.0.0"), args.port or w.get("port", 80)).start()
    log.info("web on port %s", args.port or w.get("port", 80))
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
