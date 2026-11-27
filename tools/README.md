# tools

## plp-flash.sh: NOT part of pln-monitor

> **This script writes firmware to your adapter. pln-monitor never does.**
> It is offered here for convenience only, for owners who want to update
> QCA7500 adapters themselves. It is not used, started or required by
> pln-monitor, and pln-monitor's read-only guarantee does not cover it.
>
> A failed or wrong flash can leave an adapter unusable. Cross-flashing
> firmware from another vendor or version may void a warranty, and changing
> an adapter's parameter block can take it out of regulatory compliance. Use
> it entirely at your own risk, on a unit you can afford to lose, and stop
> pln-monitor first.

A guarded firmware and parameter-block (PIB) flasher for Netgear PLP1200 /
QCA7500 adapters, built on open-plc-utils (`plctool`, `modpib`, `chkpib`,
`plclist`). Its guardrails:

- **Dry run by default**; nothing is written without `--commit`.
- Operates on **one locally cabled adapter** you name, checked with `plclist`;
  never broadcast, never across the powerline.
- Reads the current firmware and PIB format and says which upgrade path
  applies before writing anything.
- **Backs up the PIB and firmware image first**; no backup, no flash.
- Validates every PIB with `chkpib` and every image for a plausible size.
- Makes you **re-type the MAC** before each write.
- Never prints the device's keys; working copies of the PIB live in a private
  scratch directory that is scrubbed on exit.
- Waits for the device to come back, then shows the topology.

Modes:

- `--mode direct`: firmware 2.x to 2.x, reusing the device's own backed-up PIB
  (the normal upgrade).
- `--mode bridge`: factory firmware to 2.2.2 (with a donor PIB and the device's
  own identity transplanted in), then to the final image.
- `--with-pib FILE [--with-nvm FILE]`: a single test flash of a given PIB (with
  the device's identity transplanted), optionally with a firmware image.

Firmware images and PIBs are not included. Run `tools/plp-flash.sh --help` for
all options. Requires root or `CAP_NET_RAW`.
