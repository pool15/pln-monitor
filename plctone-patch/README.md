# plctone-patch

Lets upstream open-plc-utils `plctone` read a QCA7500 (HomePlug AV2) tone map
correctly. Carried as a **patch over upstream** (ISC licence), applied at build
time, not a fork, so it can be offered upstream.

Base: the open-plc-utils commit named in [`UPSTREAM`](UPSTREAM) (5e029571).

## What `av2-carriers.patch` changes (`plc/ToneMaps2.c`, `plc/plc.h`)

1. **Buffer size.** Upstream sizes the tone-map buffer by `AMP_CARRIERS` (2880)
   and aborts an AV2 reply with *"Too many carriers"*. A QCA7500 slot reply
   carries ~3.2 KB of payload (2,690 carriers = 1,345 bytes of tone map, plus
   further data). Adds `AV2_CARRIERS` (16384) for the `ToneMaps2` buffer.
2. **Reply header.** A QCA7500 `VS_TONE_MAP_CHAR` reply has **22 more header
   bytes** after the classic 24-byte header (46 in total), including the
   tone map's carrier count (`TMCARRIERS`) and byte length (`TMBYTES`).
   Upstream reads those 22 bytes as carrier data. The patch recognises this
   extension **only when it is self-consistent** (`TMCARRIERS` non-zero and
   `TMBYTES == ceil(TMCARRIERS/2)`), skips it, and takes the carrier count from
   it. Replies from older devices are handled exactly as upstream does.

Observed layout (offsets from the start of the Ethernet frame) on firmware
2.2.2.1218 and 2.13.0.53: classic header `0x1A–0x31`; extension `0x32–0x47`
(`TMCARRIERS` at `0x40`, `TMBYTES` at `0x44`); carrier data from `0x48`, two
carriers per byte, low nibble first. The whole 2,690-carrier map fits in the
first of three fragments.

To build the three tools pln-monitor needs (`plcstat`, `plctone`,
`int6ktone`) from that commit with the patch applied:

```sh
plctone-patch/build.sh --install ~/bin
```

It clones the pinned commit into `./open-plc-utils` (or uses `--src DIR`,
which must be at that commit), applies the patch, runs the replay test below,
builds only those three tools and installs them mode 0755, not setuid (they
need root or `CAP_NET_RAW`). Without `--install` it leaves them in
`open-plc-utils/plc/`.

By hand, from a checkout at the pinned commit:

```sh
git apply /path/to/pln-monitor/plctone-patch/av2-carriers.patch && make
```

## Verification: `test/run.sh`

```sh
plctone-patch/test/run.sh /path/to/open-plc-utils   # checkout with the patch applied
```

No hardware needed. It compiles the checkout's own `ToneMaps2.c` into a harness
(`test/replay.c`) whose network calls replay **real reply frames recorded from
QCA7500s on 2.13.0.53 and 2.2.2.1218**, and requires the decoded map to be
**bit-identical, with zero carrier shift**, to the independent receive map
(`int6ktone`, `VS_RX_TONE_MAP_CHAR`) captured alongside it. The comparison
covers carriers 0–1153: `int6ktone` copies only 577 bytes per slot, so its
output above carrier 1154 (~30 MHz) reads beyond its buffer and is not usable.

## Defect history: read this before reusing older captures

**The first version of this patch only enlarged the buffer.** That silenced upstream's "Too many carriers" refusal without fixing
the header, so `plctone` printed confidently wrong maps:

- **every carrier numbered 44 too high** (~1.07 MHz too high in frequency);
- the first 44 printed "carriers" were header bytes (a constant pattern near
  1.8–2.9 MHz) and the top 44 real carriers (~66.4–67.5 MHz) were dropped;
- on 2.2.2.1218 the classic carrier-count field is 0, so the output was
  silently **empty**.

Captures made with that version can be corrected exactly: shift every
carrier down by 44, drop the first 44 entries, and treat the top 44 as
missing. **Analyses built on it** (amateur-band notching, band edges, the
30 MHz ceiling) were wrong; see `docs/qca7500-tone-maps.md`.

Lesson kept in the patch: a parser that cannot account for a reply's layout
should **refuse it**, not print it. The fix only skips the extension when its
own fields prove the layout.

## Not patched: `SignalToNoise2.c` (`plctone -s`)

The first version also enlarged the `plctone -s` buffer. Its framing could not
be validated against a reference, so that change was **withdrawn**: `-s` again
refuses AV2 replies with upstream's "Too many carriers". Re-enabling it needs
one verbose `plctone -s -v` dump checked the same way. Treat
`samples/snr-A001-A002.txt` as unverified. The collector does not use `-s`.
