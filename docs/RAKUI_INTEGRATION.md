# RakUI integration

## Status

**Partial integration; local build and public clean-install path are implemented.** NexusAI uses the real RakUI React components and shipped Fluent/Neumorph tokens/styles. The upstream packages are not available from the public npm registry, so this repository vendors their MIT-licensed built package archives. This is not a source checkout of RakUI, and the package release versions are inconsistent (`@rakui/react` and `@rakui/styles` are `0.0.0`). Treat upgrades as reviewed release updates.

## Source, version, and distribution

- Source repository: <https://github.com/abyse-eclis/RakUI>
- Inspected RakUI commit: `7abbf0247e820aed49920f37ed607ac37eb7e5d5`
- Documentation: <https://rakui.abyse.site>
- Distribution: five built package tarballs under `vendor/rakui/`; no private registry, credential, absolute path, or machine symlink is used.
- Public registry check: package names were unavailable on npm at integration time. Fresh clones install from the checked-in tarballs using the repository pnpm workspace and lockfile.
- License: the included package archives identify each package as MIT and include its license. Preserve those notices. NexusAI remains AGPL-3.0; model licenses remain independent. This is an engineering compatibility record, not legal advice.
- CI: public CI can install from the vendored archives without secrets.

| Package | Version | Use |
| --- | --- | --- |
| `@rakui/core` | 0.1.0 | Theme initialization and shared primitives |
| `@rakui/react` | 0.0.0 | React controls and cards |
| `@rakui/icons` | 0.1.0 | Transitive RakUI icon package |
| `@rakui/styles` | 0.0.0 | RakUI tokens and component styles |
| `@rakui/tokens` | 0.0.0 | Transitive design tokens |

## Verified configuration

The current RakUI documentation and included CSS use these identifiers:

- Style: `fluent`, set on `data-rk-style="fluent"`.
- Theme: `neumorph`, set on `data-rk-theme="neumorph"`.
- Color mode: `data-rk-mode="light"` or `"dark"`; RakUI `theme.setMode('system')` tracks the system preference. NexusAI stores the user preference as `system`, `light`, or `dark` and initializes the effective mode before hydration.
- Density: RakUI does not expose a global density token/configuration in this release. NexusAI retains its application preference (`data-density`) and maps it to its layout spacing. This part is an app-level preference, not RakUI density support.
- Defaults: Fluent, Neumorph, System color mode, Comfortable density, Default text size.

Theme bootstrap runs before hydration. RakUI styles are imported before NexusAI application styles. NexusAI maps its application semantic variables to RakUI CSS tokens; it does not claim those app-level spacing rules are RakUI tokens.

## Component migration

RakUI components now used directly include Button, Badge, Card, EmptyState, Input, Select, and Textarea. Shared metric cards and empty states are composed from RakUI primitives. Existing application forms, benchmark controls, and navigation actions use RakUI controls; business-specific hardware/model/job panels remain NexusAI components.

The application shell, charts, tables, several domain-specific status panels, and the existing navigation layout still use NexusAI markup/CSS. They are not represented as RakUI Sidebar/AppShell or DataTable. Keep these marked as partial until they are migrated or intentionally retained with a documented reason. Native tables are retained for current data views; charting continues to use the existing application visualization.

## Next.js and accessibility notes

The dashboard uses Next.js 15 and React 19. The library's React package declares React 18+ peers and provides standard React exports. The global stylesheet and theme bootstrap are included in the production bundle. Verify hydration and browser behavior after every RakUI package update. RakUI components accept localized child text/labels; NexusAI owns Thai/English message dictionaries.

The Neumorph stylesheet adds soft surface shadows and visible focus styling. Keep semantic success/warning/error colors and explicit focus indicators; avoid using shadows alone to communicate state. Contrast and browser visual checks remain release verification items.

## Known gaps and RakUI follow-up

- Publish immutable, semantically versioned packages for all five package names to a public registry, then migrate away from vendored archives.
- Add a documented global density token/API with Comfortable/Compact/Spacious behavior.
- Confirm an explicit supported Fluent + Neumorph combination matrix and stable theme API in versioned docs.
- Complete application-shell navigation, table, and dialog migration using supported components.
- Capture browser/contrast results for both modes and Thai/English after the migration.
- Package archives came from built artifacts associated with the recorded commit; the source archive could not be independently fetched through the available public archive endpoint. The integration uses actual package exports and CSS, not hand-written CSS pretending to be RakUI.

## Fresh clone and CI

Run `pnpm install --frozen-lockfile` from the repository root, then the dashboard's `pnpm build` / lint / typecheck scripts. The local archives and lockfile make this independent of RakUI credentials. The dashboard package can only be refreshed from upstream after a public, versioned RakUI distribution is available or a separately authorized release archive is supplied.
