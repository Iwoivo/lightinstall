"""Light patterns.

Each pattern is `async def name(rig, **params)`.
Positions are 1..rig.n going around the column (set by the mapping page).

rig.set(pos, on=True, bri=254, color=None, transition=0)   one light
rig.all(on=True, bri=254, color=None, transition=0)        all lights
rig.frame([(on, bri), ...], color=None, transition=0)       all lights at once
rig.angles[p-1]  where light p hangs: 0..1 clockwise from the top (real spacing from the map)
await rig.sleep(seconds)

To add a pattern: write a function below with @pattern, then run `lights reload`.
Keep traffic under ~25 light changes per second (Zigbee limit).
"""
import math
import random

PATTERNS = {}


def pattern(fn):
    PATTERNS[fn.__name__] = fn
    return fn


@pattern
async def wait(rig, seconds=1.0):
    """Do nothing for `seconds`."""
    await rig.sleep(seconds)


@pattern
async def all_on(rig, bri=254, color=None, transition=0.5, hold=0.0):
    """All lights on together."""
    rig.all(True, bri=bri, color=color, transition=transition)
    await rig.sleep(max(transition, 0) + hold)


@pattern
async def all_off(rig, transition=0.5, hold=0.0):
    """All lights off together."""
    rig.all(False, transition=transition)
    await rig.sleep(max(transition, 0) + hold)


@pattern
async def circle(rig, step=0.3, laps=2, direction=1, width=1, bri=254, color=None):
    """One light (or `width` lights) runs around the column.
    step = seconds per move, direction = 1 or -1."""
    n = rig.n
    moves = int(laps * n)
    for i in range(moves):
        head = (i * direction) % n
        lit = {(head - k * direction) % n for k in range(width)}
        rig.frame([(p in lit, bri) for p in range(n)], color=color)
        await rig.sleep(step)


@pattern
async def circle_ramp(rig, start=0.6, end=0.1, laps=4, direction=1, width=1, bri=254, color=None):
    """Circle that speeds up (start > end) or slows down (start < end).
    start/end = seconds per move at the beginning/end."""
    n = rig.n
    moves = max(2, int(laps * n))
    for i in range(moves):
        t = i / (moves - 1)
        step = start + (end - start) * t
        head = (i * direction) % n
        lit = {(head - k * direction) % n for k in range(width)}
        rig.frame([(p in lit, bri) for p in range(n)], color=color)
        await rig.sleep(step)


@pattern
async def fill(rig, step=0.3, direction=1, bri=254, color=None, hold=1.0):
    """Lights turn on one by one around the circle, then off one by one."""
    n = rig.n
    order = [(i * direction) % n + 1 for i in range(n)]
    for p in order:
        rig.set(p, True, bri=bri, color=color)
        await rig.sleep(step)
    await rig.sleep(hold)
    for p in order:
        rig.set(p, False)
        await rig.sleep(step)


@pattern
async def all_then_off(rig, step=0.4, direction=1, bri=254, color=None, hold=1.5):
    """All lights on at once, then off one by one around the circle."""
    n = rig.n
    rig.all(True, bri=bri, color=color)
    await rig.sleep(hold)
    for i in range(n):
        rig.set((i * direction) % n + 1, False)
        await rig.sleep(step)


@pattern
async def pulse(rig, cycles=3, period=3.0, low=10, high=254, color=None):
    """All lights breathe slowly between `low` and `high` brightness."""
    half = period / 2
    for _ in range(int(cycles)):
        rig.all(True, bri=high, color=color, transition=half)
        await rig.sleep(half)
        rig.all(True, bri=low, color=color, transition=half)
        await rig.sleep(half)


@pattern
async def fade(rig, bri=254, seconds=3.0, color=None):
    """All lights fade smoothly to `bri` (0 = off) over `seconds`."""
    if bri <= 0:
        rig.all(False, transition=seconds)
    else:
        rig.all(True, bri=bri, color=color, transition=seconds)
    await rig.sleep(seconds)


def scattered(n):
    """Order 1..n so lamps that follow each other are far apart around the tree."""
    import math
    k = max(1, round(n * 0.382))
    while math.gcd(k, n) != 1:
        k += 1
    return [(i * k) % n + 1 for i in range(n)]


@pattern
async def wave(rig, step=0.5, laps=2, direction=1, low=40, high=254, color=None, scatter=True):
    """A soft brightness wave. scatter=True: it jumps around the tree, so neighbouring lamps
    never fade together. low = dimmest level (1..254), lamps never switch off."""
    n = rig.n
    order = scattered(n) if scatter else list(range(1, n + 1))
    step = max(step, 0.4)  # Zigbee needs time to deliver every lamp's change each step
    smooth, rig.smooth = rig.smooth, min(rig.smooth, step)  # fades must finish within a step
    try:
        for i in range(int(laps * n)):
            head = (i * direction) % n
            frame = [None] * n
            for k, p in enumerate(order):
                d = min((k - head) % n, (head - k) % n)
                level = min(1.0, 1.35 * max(0.0, math.cos(math.pi * d / max(2, n / 2))))  # wider bright top
                level = round(level * 4) / 4  # 5 levels: fewer messages, peaks always reach full
                frame[p - 1] = (True, int(low + (high - low) * level))
            rig.frame(frame, color=color, transition=step)
            await rig.sleep(step)
    finally:
        rig.smooth = smooth


@pattern
async def blink(rig, times=3, on_time=0.3, off_time=0.3, bri=254, color=None):
    """All lights flash together."""
    for _ in range(int(times)):
        rig.all(True, bri=bri, color=color)
        await rig.sleep(on_time)
        rig.all(False)
        await rig.sleep(off_time)


@pattern
async def sparkle(rig, count=20, step=0.2, bri=254, color=None):
    """Random single lights flash."""
    for _ in range(int(count)):
        p = random.randint(1, rig.n)
        rig.set(p, True, bri=bri, color=color)
        await rig.sleep(step)
        rig.set(p, False)


@pattern
async def comet(rig, step=0.3, laps=2, direction=1, tail=3, bri=254, color=None):
    """Smooth 'one after another': a bright head with a fading tail runs around.
    Lights fade in/out softly (transition = step)."""
    n = rig.n
    for i in range(int(laps * n)):
        head = (i * direction) % n
        frame = [(False, 1)] * n
        for k in range(tail + 1):
            frame[(head - k * direction) % n] = (True, int(bri * (1 - k / (tail + 1))))
        rig.frame(frame, color=color, transition=step)
        await rig.sleep(step)


@pattern
async def whirl(rig, seconds_per_turn=3.0, turns=3, end_seconds_per_turn=None, direction=1,
                width=0.15, bri=254, color=None, tick=0.2):
    """Whirlwind: a beam sweeps around the tree using the REAL angle of each lamp.
    Speed can change: seconds_per_turn -> end_seconds_per_turn (e.g. 3 -> 0.8 = speeds up).
    width = beam size (0.15 = 15% of the circle)."""
    end = end_seconds_per_turn or seconds_per_turn
    pos, t_turns = 0.0, 0.0
    while t_turns < turns:
        spt = seconds_per_turn + (end - seconds_per_turn) * (t_turns / turns)
        frame = []
        for a in rig.angles:
            d = abs((a - pos + 0.5) % 1.0 - 0.5)
            level = max(0.0, 1 - d / width)
            level = round(level * 4) / 4          # 5 levels -> less Zigbee traffic
            frame.append((level > 0, int(bri * level) or 1))
        rig.frame(frame, color=color, transition=tick)
        await rig.sleep(tick)
        pos = (pos + direction * tick / spt) % 1.0
        t_turns += tick / spt


@pattern
async def drift(rig, fade=3.0, hold=2.0, cycles=20, bri=254, low=0, color=None):
    """All lamps on; one random lamp at a time slowly fades out. As it comes back,
    the next one fades out, so only one is ever dark. low = brightness of the dark lamp (0 = off)."""
    import random
    rig.all(True, bri=bri, color=color, transition=fade)
    prev = None
    for _ in range(int(cycles)):
        p = random.choice([x for x in range(1, rig.n + 1) if x != prev] or [1])
        if prev:
            rig.set(prev, True, bri=bri, color=color, transition=fade)  # back on ...
        if low > 0:                                                    # ... while the next fades
            rig.set(p, True, bri=low, color=color, transition=fade)
        else:
            rig.set(p, False, transition=fade)
        await rig.sleep(fade + hold)
        prev = p
    if prev:
        rig.set(prev, True, bri=bri, color=color, transition=fade)
        await rig.sleep(fade)


@pattern
async def christmas(rig, step=1.2, fade=1.5, cycles=60, bri=254, low=50,
                    colors=("#ff2a1a", "#1fbf3a", "#ffb43c", "k2700")):
    """Christmas: red, green, gold and warm white. Lamps softly twinkle (dim and brighten)
    and slowly swap colours, all with smooth fades."""
    import random
    cur = [random.choice(colors) for _ in range(rig.n)]
    for p in range(1, rig.n + 1):
        rig.set(p, True, bri=bri, color=cur[p - 1], transition=fade)
    await rig.sleep(fade)
    dimmed = None
    for _ in range(int(cycles)):
        if dimmed:  # bring the twinkling lamp back up, often in a new colour
            if random.random() < 0.6:
                cur[dimmed - 1] = random.choice([c for c in colors if c != cur[dimmed - 1]])
            rig.set(dimmed, True, bri=bri, color=cur[dimmed - 1], transition=fade)
        dimmed = random.choice([x for x in range(1, rig.n + 1) if x != dimmed] or [1])
        rig.set(dimmed, True, bri=low, color=cur[dimmed - 1], transition=fade)
        await rig.sleep(step)
    if dimmed:
        rig.set(dimmed, True, bri=bri, color=cur[dimmed - 1], transition=fade)
        await rig.sleep(fade)


@pattern
async def fire(rig, step=0.15, cycles=400, low=60, high=254,
               colors=("k2000", "#ff7a1a", "#ff9a2e", "#ffb347")):
    """Stove / fireplace: warm lamps flicker irregularly like flames."""
    import random
    for p in range(1, rig.n + 1):
        rig.set(p, True, bri=random.randint(low, high), color=random.choice(colors), transition=0.5)
    for _ in range(int(cycles)):
        for p in random.sample(range(1, rig.n + 1), k=min(rig.n, random.randint(1, 3))):
            t = random.uniform(0.1, 0.5)
            rig.set(p, True, bri=random.randint(low, high), color=random.choice(colors), transition=t)
        await rig.sleep(step * random.uniform(0.6, 1.6))


@pattern
async def strobe(rig, flashes=30, on_time=0.1, off_time=0.15, bri=254, color=None):
    """Fast hard flashes of all lamps. Uses one group message per flash (Zigbee-safe)."""
    on = {"state": "ON", "brightness": bri, "transition": 0}
    off = {"state": "OFF", "transition": 0}
    if rig.group(off):
        for _ in range(int(flashes)):
            rig.group(on)
            await rig.sleep(max(0.1, on_time))
            rig.group(off)
            await rig.sleep(max(0.15, off_time))
        rig.assume(False)
        return
    # no group yet: slower per-lamp version
    smooth, rig.smooth = rig.smooth, 0.0
    try:
        for _ in range(int(min(flashes, 10))):
            rig.all(True, bri=bri, color=color)
            await rig.sleep(max(0.4, on_time))
            rig.all(False)
            await rig.sleep(max(0.4, off_time))
    finally:
        rig.smooth = smooth


@pattern
async def whirl_fill(rig, start=0.4, end=0.06, rounds=1, fade=0.8, hold=0.3, direction=1, bri=254, color=None):
    """Whirlwind: all off, then lamps switch on one by one around the trunk, speeding up
    (start -> end seconds between lamps); when all are on they fade out together."""
    n = rig.n
    order = list(range(1, n + 1)) if direction >= 0 else list(range(n, 0, -1))
    smooth = rig.smooth
    try:
        for _ in range(int(rounds)):
            rig.smooth = 0.0
            rig.all(False)
            await rig.sleep(0.2)
            rig.smooth = min(smooth, 0.15)  # crisp switch-on
            for i, p in enumerate(order):
                t = i / max(1, n - 1)
                rig.set(p, True, bri=bri, color=color, transition=0.1)
                await rig.sleep(max(0.05, start + (end - start) * t * t))  # accelerating
            await rig.sleep(hold)
            rig.smooth = smooth
            rig.all(False, transition=fade)
            await rig.sleep(fade)
    finally:
        rig.smooth = smooth
