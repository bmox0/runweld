# README images

From the repository root, run the following command to regenerate all eight diagrams and six dashboard views in both themes.

```sh
scripts/docs/render
```

Use Python 3.11+, Node.js 22+, Playwright and a Chromium browser. The bundled [browser driver](../../resources/workflow/browser-test/GUIDE.md) can find Playwright in the npm cache after `npx playwright@latest --version`. Set `TAB_BROWSER` to the browser executable if auto-detection fails. The renderer uses the bundled Vue runtime and dashboard styles locally. Browser version and installed fonts can affect the output. The reference images use Chalkboard SE, Georgia and Helvetica Neue on macOS.

- [sample.mjs](sample.mjs) supplies fictional factories, projects, tasks (covering all seven canonical states), an acceptance guide, a Final Report fixture, and a sample commit patch.
- [gallery.mjs](gallery.mjs) opens the repository’s [dashboard](../../src/runweld/ui/dashboard.html) in isolated browser contexts and intercepts its API requests. No Runweld daemon or personal factory data is needed.
- [diagrams.mjs](diagrams.mjs) draws the factory tree from the same sample projects and defines the workflow diagrams. Each row has a central step and optional left and right branches. A number on a branch gives the relative row it returns to.

The renderer stages PNGs in a temporary directory and copies them into [assets](../../assets/) after the gallery passes its checks. Inspect the rendered [README](../../README.md) in both themes before committing. Check labels, arrows, clipped content and matching alt text.
