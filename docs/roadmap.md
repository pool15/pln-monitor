# Roadmap

Ideas and known gaps, roughly in order of usefulness. None is promised.

## pln-monitor

- **Docker Hub as a second registry**, if people look for the image there:
  one more login and image name in the release workflow.
- **Image signatures with cosign**, if anyone needs to enforce signatures at
  deploy time. Releases already carry a signed build-provenance attestation
  (`docs/releasing.md`).
- **Localisation.** The UI is in English only. Proposed: phrase files per language
  (`web/i18n/<lang>.json`, keyed, falling back to English), a language
  chooser, and numbers formatted per language. Server-generated text (graph
  titles, settings help, status descriptions, errors) needs the same. Daily
  findings are already stored as a message key plus values for this reason.
  Translations would need checking by fluent speakers.
- **Japan regulatory profile**, once its rules can be verified.

## open-plc-utils (upstream contributions)

- **Offer the AV2 tone-map patch upstream** (`plctone-patch/`).
- **Make `plctone` reject replies that aren't its own.** Ignore any confirm
  whose source isn't the addressed device, or whose `MACADDRESS`/`TMSLOT`
  don't match the request, and match follow-on fragments by sender and FMI
  sequence number. Validate with the replay harness by interleaving frames
  from two requests. The same applies to the other tools.
- **AV2 completeness audit.** `psgraph`'s version dispatch predates AV2 and
  misclassifies the PLP1200 PIB (it reads a 1,345-carrier prescaler table that
  only reaches ~34.6 MHz); the bit table for AV2 modulation codes above 8 is
  missing (a few carriers mis-read); and other tools still use AV-era carrier
  constants.
- **Fix `int6ktone`'s buffer overrun** above carrier 1154.
- **A dependable per-interval RX PHY rate.** `VS_LNK_STATS` reports each
  tone-map interval's RX PHY rate in one byte (`RXPHYRATE_MBPS_0` in
  `plc/LinkStatistics.c`), so it saturates at 255 Mbit/s on AV2 links.
  pln-monitor's interval-spread metric and graph are parked until there is a
  better source. Worth checking whether AV2 firmware sends a wider or
  extended field (as it does for tone maps; see
  [qca7500-tone-maps.md](qca7500-tone-maps.md)) that the tools don't decode,
  or another request that carries per-interval rates. If the one-byte field
  is all the firmware offers, the limit is in the adapter, not the tools.
- **Re-enable `plctone -s` for AV2** once one verbose dump has been checked
  against a reference.

## Research

- **The real AV2 TX-amplitude (prescaler) table.** Not reliably locatable in
  the PLP1200's vendor PIB. Pinning it needs ground truth: a before/after PIB
  diff around one known RF setting changed with vendor tooling, or vendor PIB
  documentation. It would give the spectrum view a real transmit-amplitude
  layer.
- **Where regulatory notching is controlled** (see
  [qca7500-tone-maps.md](qca7500-tone-maps.md)).
