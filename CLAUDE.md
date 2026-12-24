# CLAUDE.md

This file provides guidance to Claude Code when working with this repository.

## Web UI static files

The gns3-server and the [GNS3 Web UI](https://github.com/GNS3/gns3-web-ui/) are separate projects with separate pull requests.

- The web UI static files in `gns3server/static/web-ui/` are refreshed with the latest web-ui build only when a new version of gns3-server is released.
- Do not update or commit files under `gns3server/static/web-ui/` in regular pull requests.
- If a server change also needs a web UI change, submit a separate pull request in the gns3-web-ui repository.

## Bundled appliances and symbols

The bundled appliance files in `gns3server/appliances/` and the custom symbols in `gns3server/custom_symbols/` are synced from the [GNS3/gns3-registry](https://github.com/GNS3/gns3-registry/) repository.

- Do not update or commit files under these directories in regular pull requests. `scripts/sync_appliances.sh` replaces both directories wholesale from the registry, so any direct change is lost at the next sync.
- If a server change also needs an appliance or symbol change, submit it in the gns3-registry repository first (updating the registry JSON schema when a new field is introduced), then refresh the bundled copies with `scripts/sync_appliances.sh`.
- The `appliance-registry-guard` CI workflow rejects pull requests that modify these directories unless they carry the maintainer `appliance-bundle` label (registry sync pull requests, or server changes that must update the bundled copies in the same pull request).
