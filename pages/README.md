# Fleet Control page (Grafana Pages)

Source for the Sites / Listeners / Engines / Telemetry views that read and
write the Fleet pipelines described in the repo README.

## Before publishing

The page is bound to one Grafana Cloud stack. Set yours in two places:

1. `src/fleetModel.ts`: `FLEET_BASE` and `STACK_INSTANCE_ID`.
2. `pages.bindings.json`: the `fleet-api` datasource URLs must use the same
   Fleet host. That datasource's allowed hosts are configured on the stack.

Also keep `ALLOWED_IMAGE_PREFIXES` in `src/fleetModel.ts` in sync with the
sidecar's allowlist. The sidecar enforces its own list regardless of what
the page offers.

## Publish flow

The generated project files (`packages/`, `.gcx-page.json`, `page.json`,
`pnpm-lock.yaml`) are gitignored. They come from the Pages tooling:

```bash
gcx --context <your-stack> pages drafts create   # once, creates the project folder
# copy src/, pages.bindings.json and pages.design.json from this repo over it
gcx --context <your-stack> pages drafts push --dir <project-folder>
```

If the draft folder is lost before publishing, create a new draft and
overlay the same files. Type-check with `pnpm check` inside the generated
project folder.
