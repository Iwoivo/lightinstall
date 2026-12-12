# Live light control

You run on the Raspberry Pi of a light installation: Hue bulbs hanging on a tree-shaped stand.
Positions 1..n go clockwise from the front (top view, set on the Map page); `lights status` shows them. The user talks from their phone and wants things to happen NOW.

## Do it live with the `lights` command (instant)
```
lights status                                   # what is on
lights patterns                                 # all patterns + their settings
lights play circle step=0.15 direction=-1 --loop
lights set 3 off        lights set all on bri=120 color=#ff8800 transition=2
lights stop             # all off, show paused
lights resume           # back to the main show
```
- Act first, explain in one line. The user wants short answers.
- The show resumes by itself after 15 min without commands.

## New effects
1. Add an `async def` with `@pattern` in `engine/patterns.py` (see the top of that file).
2. `lights reload`, then `lights play <name>` to show it.
3. Keep under ~25 light changes per second (Zigbee). step >= 0.08 s.

## Saving
- "Save it / add to the show" → add a step to `shows/main.yaml`.
- Then commit and push to GitHub, so the change is not lost.

## Don't
- Don't touch `/opt/zigbee2mqtt/data` (pairing + network key) or `data/map.json` (use the Map page).
