# QCA7500 tone maps: decoding and regulatory notching

Findings from building pln-monitor against Netgear PLP1200 adapters (QCA7500,
HomePlug AV2) on firmware 2.11.0.43, 2.13.0.53 and 2.2.2.1218. They explain the
plctone patch, the decoder cross-check and the regulatory profiles.

## Reading tone maps: what each tool reports

| Tool / message | Reports | Valid range |
| --- | --- | --- |
| `plctone -i IF X Y` (`VS_TONE_MAP_CHAR`, patched) | **X's transmit map toward Y** (X→Y) | all 2,690 carriers, ~1.8–67.5 MHz |
| `int6ktone -i IF X Y` (`VS_RX_TONE_MAP_CHAR`, upstream) | X's **receive** map from Y (Y→X) | carriers 0–1153 only (~1.8–30 MHz) |

- Frequency mapping for both: `freq (MHz) = (carrier + 74) / 40.96`.
- `int6ktone` copies only 577 bytes per slot, then prints as many carriers as
  the device reports, so its output above carrier 1154 is read from beyond its
  buffer and is meaningless. That is an upstream bug.
- The two readers on the same direction (`plctone X Y` and `int6ktone Y X`) are
  **bit-identical** below 30 MHz with the patch: 0 of 6,924 carrier-slot cells
  differ. pln-monitor uses this as a standing cross-check.
- Tone-map granularity is 4 carriers (~98 kHz).

## The AV2 reply header, and a decoder defect

A QCA7500 `VS_TONE_MAP_CHAR` reply has a **46-byte header**; upstream
open-plc-utils assumes the classic 24 bytes, and rejects the reply ("Too many
carriers") because its buffer is sized for AV-era maps.

A first version of the patch only enlarged the buffer. That let the parser run,
but it read the 22 extra header bytes as carriers:

- every carrier was numbered 44 too high (~1.07 MHz);
- the first 44 "carriers" were header bytes (a constant pattern near
  1.8–2.9 MHz), and the top 44 real carriers were dropped;
- on firmware 2.2.2, where the classic carrier-count field is 0, the output was
  silently empty.

Analyses built on that output were wrong in a convincing way: each narrow
amateur band moved onto busy neighbouring spectrum, so the adapters appeared
not to notch them. The fixed patch recognises the extension only when its own
fields are self-consistent (`TMCARRIERS` non-zero and
`TMBYTES == ceil(TMCARRIERS/2)`), skips it, and takes the carrier count from
it. `plctone-patch/test/run.sh` replays recorded replies from both firmware
versions through the real C code and requires bit-identical agreement with
`int6ktone`.

Lessons kept: **validate a decoder against an independent reader before
building conclusions on it**, and a parser that can't account for a reply's
layout should refuse it, not print it.

## Concurrent requests mix replies

open-plc-utils on Linux reads **every** HomePlug frame on the interface and
accepts a reply on message type alone. It never checks which device sent it,
or which peer and slot it describes. Two requests of the same kind in flight at
once (two `plctone`s, two `plcstat -t`s) can take each other's replies and
silently mix data. A first live cross-check scored 73% agreement for exactly
this reason: it ran at the same moment as scheduled captures.

pln-monitor runs one command per family at a time, but it can't see commands
run by hand: don't run the tools by hand while it is running. The proper fix
belongs in open-plc-utils (see the roadmap).

## Regulatory notching

EN 50561-1 requires in-home powerline equipment to keep out of the amateur HF
bands and the aeronautical mobile (R) bands, and to exclude received broadcast
stations dynamically. With the decoder fixed, on firmware 2.13.0.53 and
2.2.2.1218:

- **The amateur bands are notched.** On most links all ten amateur bands carry
  no bits while ~60–70% of carriers outside them are active.
- **On a very strong link a sliver of loading remains** in some bands,
  consistent with a notch of finite depth: about 8% of neighbouring loading at
  60 m, 15% at 40 m and 38% at 20 m. Tone maps are a proxy; this can't measure
  radiated power.
- **The permanent gaps are the EN 50561-1 exclusion list.** The aeronautical
  mobile (R) bands are 100% dead on every link tested (shifted control bands
  17–27%), alongside the amateur bands, plus a hard notch at 26.96–27.41 MHz
  (CB; UK FM CB at 27.60–27.99 MHz stays loaded). Each notch has a sharp edge
  and ~100–150 kHz of margin either side, identical on every link and at every
  hour, so it is applied at the transmitter. The 6 m band is reduced (about 60%
  of neighbouring loading) rather than notched. Broadcast, maritime, ISM,
  time-signal, radio-astronomy and model-control bands show no excess.
- **Dynamic exclusion is visible.** A 24-hour series on one link showed
  sharp-edged, time-limited switch-offs confined to shortwave broadcast bands,
  following propagation (49 m off overnight; 19 m and 25 m cut in daytime). 25%
  of carriers inside the broadcast bands switched off at some point, against
  2.5% in shifted control bands and 0.5% outside broadcast bands. Tone maps
  can't tell a deliberate power cut from receiver noise raised by a strong
  station; simultaneous captures in both directions would.
- **Firmware 2.2.2 with an EN 50561-1 PIB** notched slightly less well than 2.13
  (faint leakage at 60 m, 40 m and 20 m).

The daily analysis scores each regulatory profile against what the adapters
do; on the network these findings came from, `uk-eu` scored 0.80 against about
0.51 for the others.

## Where the notching is controlled

Not found. Every configuration measured notches the amateur bands, so there is
no contrast to localise the control. It wasn't found in the PIB in any form
tested, but a single region selector, with the mask itself in firmware, would
be invisible to pattern scans. Finding it would need contrast experiments:
changing one candidate field at a time on a spare unit. Weakening notches
would make a unit non-compliant with EN 50561-1, so any such test should be
brief, on one unit, and reverted. pln-monitor doesn't attempt this: it is
read-only.

## open-plc-utils notes (verified against source)

- `plctool`: `-I` identity, `-r` revision, `-p`/`-n` read PIB/NVM, `-P`/`-N`
  write PIB/NVM, `-R` reset.
- `modpib`: `-D` DAK, `-N` NMK, `-M` MAC, `-S`/`-T`/`-U` strings; `-v` is
  verbose, not verify (use `chkpib`).
- `plclist` lists **locally cabled** devices only.
- On the 2.11 "Ex" firmware, `plctool -n` (firmware image readback) and
  `plcrule -r` (read classifier rules) are refused; the read paths pln-monitor
  uses all work.
- The PLP1200 PIB layout differs from the generic `piboffset.xml`: identity
  block at `0x0300–0x0500`, per-device calibration around `0x1400–0x2000`.
- `plctone -s` (SNR) framing for AV2 is unverified, so the patch doesn't touch
  it and pln-monitor doesn't use it.
