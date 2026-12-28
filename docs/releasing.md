# Releasing

Releases are container images at `ghcr.io/pool15/pln-monitor`, built and
published by GitHub Actions from version tags. This page is for maintainers.

## Versions

Releases are numbered `MAJOR.MINOR.PATCH` and tagged `vMAJOR.MINOR.PATCH`.
Each release publishes one image for linux/amd64 and linux/arm64 under:

- `MAJOR.MINOR.PATCH` (for example `0.1.0`), which never changes once
  published;
- `MAJOR.MINOR` (for example `0.1`), which follows the newest release in that
  range, including base-image refreshes;
- `latest`, which follows the newest release overall.

The image knows its own version: the release workflow passes the tag to the
build, and the collector shows it on the Status page and in
`plc_collector_info`. Run from a checkout, the version comes from
`git describe` (for example `0.1.0-3-gabc1234`), or is `dev` without tags.

## Workflows

| Workflow | Runs on | Does |
| --- | --- | --- |
| `ci.yml` | every push to `main`, every pull request | The patch's replay test and `tests/run.sh`; the image built natively on amd64 and arm64 and checked with `tests/container.sh`. Publishes nothing. |
| `release.yml` | a pushed tag `vX.Y.Z` | The same tests on the tagged commit; each architecture built from scratch (no cache, current base image), checked, and pushed by digest; one multi-architecture image with its tags; a signed build-provenance attestation; the GitHub Release. |
| `rebuild.yml` | monthly, or by hand | A base-image refresh (below). |

Dependabot opens weekly pull requests when the actions the workflows use have
new versions.

## Making a release

1. **For a new minor version**, change the image tag (`0.1` → `0.2`) in
   `deploy/docker-compose.yml`, `deploy/portainer-stack.yml`, `deploy/README.md`,
   the main README and `.github/ISSUE_TEMPLATE/hardware-report.yml`.
2. Make sure CI passes on the commit to release.
3. **Check it on real hardware.** CI can't reach an adapter. Build the commit
   on a host with an adapter (see `deploy/README.md`, "Building from a
   checkout") and check the web UI (network map, spectrum, waterfall), the
   decoder cross-check on the Status page, and `/metrics`.
4. Tag and push the tag:

   ```sh
   git tag -a v0.2.0 -m "v0.2.0"
   git push origin v0.2.0
   ```

5. Watch the Release workflow. When it finishes, the image and the GitHub
   Release are published. The release notes are generated from the commits; edit
   the release on GitHub to say what changed for users.

**First release only:** check the container package's visibility (the
repository's Packages list, then the package's settings). A package created by
a workflow in a public repository may already be public; if it is private,
change it to public. The image's `org.opencontainers.image.source` label links
the package to the repository.

**Dashboard changes:** if `grafana/pln-monitor.json` changed in this release,
upload `grafana/pln-monitor.grafana-com.json` as a new revision of the
dashboard on grafana.com.

## Base-image refreshes

Debian publishes security fixes between pln-monitor releases. Once a month,
`rebuild.yml` rebuilds the newest release's commit on the current Debian base
image and packages, and compares the installed packages with the published
image's. If any changed, it tags the same commit as the next patch version (for
example `v0.2.0` → `v0.2.1`) and publishes it through `release.yml`, with
release notes listing the updated packages and saying there are no application
changes. If nothing changed, it does nothing.

A refresh is an ordinary patch release: `0.2` and `latest` move to it, while
`0.2.0` stays as it was. It only refreshes the newest release; older release
lines are not maintained.

The base image is referred to by tag (`debian:trixie-slim`), not by digest, so
each release and refresh starts from the current one; the provenance
attestation records exactly which base was used.

## Verifying an image

Each release's image carries a signed build-provenance attestation, made by
GitHub with Sigstore (no keys to manage). To check that an image was built by
this repository's release workflow:

```sh
gh attestation verify oci://ghcr.io/pool15/pln-monitor:0.2.0 --owner pool15
```

The image also carries an SBOM (a list of its packages) and buildx provenance,
which `docker buildx imagetools inspect` shows.
