# Substashen panel — design audit

Scope: the app's design only — layout, hierarchy, typography, colour, data-viz, motion, and interaction
design. Code robustness and performance are out of scope. Line references are to `substashen.pyw` (W=1200).

## The design language, stated

The panel is a SCADA-style instrument: neutral graphite at rest, hairlines, square corners, and colour spent
only on attention (amber = near a limit, red = over, green = protected). Values are printed, not hidden behind
hover. Motion is informative (fan speed ∝ rpm, flow dots ∝ current) and never ornamental. The design identity
is coherent and disciplined — most findings below are about tightening it, not changing it.

## Layout & composition

- **Zoning is clear**: header (state + actions) → LINK row (data health + help) → 01 power path (the whole
  story: PSU → bus → cables → GPUs) → 02 trends / 03 energy. One reading direction, left to right, matching
  the physical power flow. This is the panel's best design decision.
- **The power path diagram earns its space**: PSU box (14–196), +12 V bus (232), rail gauge (420–650), two
  6-pin cable fans (292–572), GPU cards (664–840) and readouts (858+). Equipment is laid out as it is wired —
  spatial layout mirrors physical topology, which is why it reads instantly.
- **Right side after the widening** (W 1120→1200, columns 98→122 px): the GPU block now has ~43 px clearance
  per column instead of ~19 px; the 4-cell settings row no longer strains the edge. Good proportion.
- **Margins**: consistent 14 px outer margins; section headers inset 14/36 px (L804-808). Grid is implicit but
  consistent.

## Hierarchy

- **What shouts first**: the header's HIGHEST PIN at 19 px bold mono with its 0–10 A gauge (L1604-1616) — the
  single most safety-critical number gets the most prominent type on the panel. Correct.
- **Second tier**: alarm colours on values (red/amber override the value colour, L795-797). Third tier: plain
  S_VAL readings. The eye lands in the right order at rest and in a fault.
- **Status is unmistakable**: PROTECTED / NOT PROTECTED / WARNING / FAULT as a word + coloured square (L1908),
  with spacing reserved for the longest label so nothing reflows (L1635).
- **Weak spot — the header's right edge is busy**: status, DATA, TEST, RELAUNCH, –, X all compete in one row
  (L1617-1634). TEST and RELAUNCH are utilities with the same visual weight as the always-there controls.
  De-emphasise RELAUNCH (dimmer outline, or move into DATA) so the row reads status → controls → close.

## Typography

- **Two families, clear roles**: IBM Plex Mono for every number and ID (tabular, column-stable), Plex Sans
  Condensed for labels and prose (L766, L782-787), with Consolas/Segoe fallbacks. Correct choice for an
  instrument.
- **Label/value pattern**: 10-11 px uppercase condensed labels above/beside 13-16 px mono values. Consistent
  across PSU box, GPU grid, energy rows.
- **Size scale is wide**: 10, 11, 12, 13, 14, 16, 19 (plus 30/170 on the alarm cover). Each step is doing
  work, but 11/12 and 13/14 are nearly indistinguishable at panel scale — collapsing to 11/13/16/19 would
  sharpen hierarchy without losing anything.
- **11 px floor** (L772) keeps labels legible at zoom 0.8 — good, deliberate.
- **Fixed-width formatting** (L2023) stops trace readouts shifting — invisible craft, correct.

## Colour

- **Disciplined semantics**: OK/WARN/BAD are the only saturated colours; everything else is graphite-scale
  (L761-765). Limit ticks neutral (LIMIT_MARK) so red exclusively means "over now" — this is textbook
  ISA-101 and it works.
- **SCADA conventions observed**: yellow-ish bus (S_BUS), cyan equipment IDs (S_ID), muted card fingers (GOLD,
  L765 — deliberately desaturated so normal hardware never looks like caution).
- **Small inconsistency**: the comment at L972 advertises "magenta names" but S_NAME (#9aa3ab) is grey. The
  implementation is the calmer choice; fix the comment, not the colour.
- **Night mode** (L1520-1524) fades normal content toward BG while alarms stay full strength — correct
  priority (attention survives dimming), and the only place contrast drops below AA, by design.

## Data-viz

- **Bars with printed values + peak notch + limit tick** (L1755-1765): value, history, and threshold in one
  row. The notch-above-bar max-hold (L1761-1762) is a genuinely good pattern — spikes stay visible after
  passing.
- **Spread band** (low→high with average tick, L1770-1782): shows imbalance as geometry, with the plain-language
  reading in the tooltip ("Narrow is good"). Excellent.
- **Rail gauge with safe band + limit ticks + needle** (L825-835, L1715-1726): the allowed range is drawn as
  structure, not explained in text. Right.
- **Three peak conventions**: pins use notches, GPU block uses "↑NNN" text (L2105-2111), trends use NOW/PEAK
  text (L2025). Each fits its zone, but one convention for "today's max" across the panel would be tighter.
- **Traces auto-scale to round full-scale** with the 8 A limit drawn when in range (L2026-2032) — stable
  baselines, honest scaling.
- **Energy bars** with per-day values and a designed empty state ("MSI Center has recorded only today so
  far", L2067-2068). Placeholder copy is a design strength here.

## Motion

- **Fans spin up/wind down over ~2 s** and stop at 0 (L2160-2166); speed is capped below the aliasing ceiling
  so blades never appear to reverse (L2166, L985-987). Informative motion, physically honest.
- **Flow dots** taper at both ends, sit under half the strand gap, and gate on real current (L2171-2198) —
  motion means "load is flowing", nothing more.
- **Animation halts entirely when idle** (L2205) — calm technology in practice.
- **Alarm flash ~1.1 Hz** (L2392): urgent but under photosensitivity thresholds.

## Alarm design

- Full-screen cover per monitor, flashing frame + band, tripped value at up to 170 px (L2324-2325), Location /
  Limit / Action facts, and the physical checklist ("check the cable is fully seated… look for melted pins",
  L2345-2347). The Action line stays live while programs are being closed (L2387-2391).
- Wide screens (≥1400 px) split into facts-left / all-12-pins-right (L2319-2356) — the fault context and the
  evidence side by side. Strong.
- Snooze is explained on the cover itself ("Alerts pause 60 s… a worse fault still alerts", L2364-2365) —
  expectation set where the decision is made.

## Interaction design

- **Hover help in the fixed LINK row** (L1494-1514): explanations appear in one stable place instead of
  floating tooltips — no flicker, no occlusion. Right call for a glanceable panel.
- **Two view sizes** (standard/full, double-click header or C) match the panel's two audiences: glance vs
  study. Default is "standard" (L1022) — sensible, though it means most users never see 02/03.
- **Grip-drawn corner resize** with cursor hint (L1035, L1089-1091) — the one visible affordance, and it is
  drawn to match.

## Design findings

**Medium**
1. **Header right edge is crowded** — status + 4 buttons + close compete at equal weight; de-emphasise
   RELAUNCH/TEST relative to state controls (L1617-1634).
2. **Toggle states are invisible** — DATA / view / night / opacity have no pressed/active styling (L1097-1118);
   a toggle you can't see the state of is a toggle you'll misremember.
3. **Buttons don't advertise clickability** — hover outline only, no `hand2` cursor (L811-822; the alarm
   cover's button does set it, L2368 — the panel should match its own cover).
4. **Shortcut discoverability** — T/D/M/C/N/O exist only in the logo tooltip (L1600-1601); surface them in the
   DATA view header.

**Low**
5. Three "today's max" conventions (notch / ↑text / NOW-PEAK) — unify if convenient.
6. Type scale has near-duplicate steps (11/12, 13/14) — collapse for sharper hierarchy.
7. Drag-to-move has no affordance (only the grip is signalled) — one README line or a header move-cursor.
8. "Magenta names" comment doesn't match the grey implementation (L972) — fix the comment.

## Keep exactly as designed

The physical-topology layout, colour-for-attention-only, printed values, peak notches, spread bands, rail
gauge, idle-halting informative motion, LINK-row help, and the alarm cover's fact structure. These are the
panel's design identity and each one is working.