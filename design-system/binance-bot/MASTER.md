# Binance Bot — Design System (`MASTER.md`)

Source of truth for the built-in Control Center WebUI (`webui/css/style.css`, `webui/js/theme-init.js`, `webui/js/modules/theme.js`).

## Direction & Constraints

- **Product posture**: Dense bare-metal crypto trading terminal (`8/10` density). Optimize for scan speed, numeric alignment, keyboard navigation, and unmistakable risk state visibility.
- **Themes**:
  - **Dark (default)** — *Deep Maritime Slate* (`:root, [data-theme="dark"]`, low-glare slate surfaces, cool blue/mint/amber accents).
  - **Light** — *Mineral Clearing Ledger* (`[data-theme="light"]`, soft mineral canvas, crisp white elevated inputs/cards).
- **Persistence**: Stored under `localStorage["bb_theme"]` (`"dark" | "light"`). Applied synchronously before first paint by `webui/js/theme-init.js` via `document.documentElement.dataset.theme`.
- **Offline-first**: Zero external CDN stylesheets or Google Fonts in `webui/index.html`. Font stacks degrade cleanly to OS system sans/monospace fonts.
- **Native widget sync**: `color-scheme: dark | light` is set on each theme root so scrollbars, `<select>` popups, and UA controls match the active theme.

---

## 1. Core Palette (Light & Dark)

| Role | Token | Dark (*Deep Maritime Slate*) | Light (*Mineral Clearing Ledger*) | Legacy Alias(es) |
| --- | --- | --- | --- | --- |
| App canvas | `--bg-canvas` | `#0b0e14` | `#eceff3` | `--bg-primary`, `--bg-body` |
| Sticky chrome (topbar, headers) | `--bg-chrome` | `#0e121a` | `#f3f6f9` | — |
| Card / panel surface | `--bg-surface` | `#121721` | `#f8fafc` | `--bg-panel` |
| Inset / well / table tint | `--bg-well` | `#161d2a` | `#e1e6ed` | `--bg-inset`, `--bg-input` (dark) |
| Elevated surface / control | `--bg-elevated` | `#1c2433` | `#ffffff` | `--bg-input` (light) |
| Hairline border | `--border-hairline` | `#1e2636` | `#cfd8e3` | `--border` |
| Strong border / active divider | `--border-strong` | `#2a3548` | `#b4c2d4` | — |
| Primary text | `--text-primary` | `#e6edf5` | `#131c26` | `--text` |
| Muted / secondary text | `--text-muted` | `#8fa1b5` | `#536273` | `--text-dim` |
| Text on solid buttons | `--text-on-solid` | `#ffffff` | `#ffffff` | — |
| Primary accent / focus / info | `--accent-primary` | `#4c8df6` | `#1a56a8` | `--blue`, `--accent` |
| Focus ring tint | `--focus-ring` | `rgba(76, 141, 246, 0.55)` | `rgba(26, 86, 168, 0.45)` | — |
| Mint operational accent | `--accent-mint` | `#7df2ad` | `#0f766e` | — |
| Mint soft background | `--accent-mint-bg` | `rgba(125, 242, 173, 0.14)` | `rgba(15, 118, 110, 0.12)` | — |
| Amber operational accent | `--accent-amber` | `#fbbf24` | `#b45309` | `--yellow`, `--warn` |
| Amber soft background | `--accent-amber-bg` | `rgba(251, 191, 36, 0.16)` | `rgba(180, 83, 9, 0.12)` | `--yellow-bg` |

Verified surface contrast ratios (WCAG 2.1):

- `--text-primary`: **13.19–16.37:1** (dark) / **13.70–17.19:1** (light) across canvas/surface/well/elevated.
- `--text-muted`: **5.88–7.30:1** (dark) / **4.98–6.25:1** (light) across canvas/surface/well/elevated.

---

## 2. Semantic Trading Colors

| Meaning | Foreground Token | Background Token | Dark Hex / Bg | Light Hex / Bg | Legacy Alias(es) |
| --- | --- | --- | --- | --- | --- |
| **Buy / Long / Healthy / Up** | `--semantic-up` | `--semantic-up-bg` | `#2fa37c` / `rgba(47, 163, 124, 0.14)` | `#146c43` / `rgba(20, 108, 67, 0.12)` | `--green`, `--green-bg`, `--buy` |
| **Sell / Short / Risk Block / Down** | `--semantic-down` | `--semantic-down-bg` | `#e5534b` / `rgba(229, 83, 75, 0.15)` | `#b42318` / `rgba(180, 35, 24, 0.12)` | `--red`, `--red-bg`, `--sell` |
| **Warning / Throttled / Testnet / Stale Guard** | `--semantic-warn` | `--semantic-warn-bg` | `#d99b38` / `rgba(217, 155, 56, 0.16)` | `#9a5b06` / `rgba(154, 91, 6, 0.13)` | — (`--warn` points to `--accent-amber`) |
| **Info / Active Selection / EMA Fast** | `--semantic-info` | `--semantic-info-bg` | `var(--accent-primary)` (`#4c8df6`) / `rgba(76, 141, 246, 0.14)` | `var(--accent-primary)` (`#1a56a8`) / `rgba(26, 86, 168, 0.10)` | `--blue`, `--accent` |
| **Neutral / Idle / Paused / Muted** | `--semantic-neutral` | `--semantic-neutral-bg` | `var(--text-muted)` (`#8fa1b5`) / `rgba(143, 161, 181, 0.14)` | `var(--text-muted)` (`#536273`) / `rgba(83, 98, 115, 0.12)` | `--text-dim` |
| **Highlight / Benchmark / Gold** | `--semantic-gold` | — | `#f0b90b` | `#9a5b06` | — |

### Contrast Notes (Measured)

- Dark `--semantic-up` (`#2fa37c`) vs canvas/surface/well/elevated: **6.12 / 5.68 / 5.35 / 4.93:1**; on tinted surface (`--semantic-up-bg` over `--bg-surface`): **4.69:1**.
- Dark `--semantic-down` (`#e5534b`) vs canvas/surface/well/elevated: **5.22 / 4.85 / 4.56 / 4.20:1**; on tinted surface (`--semantic-down-bg` over `--bg-surface`): **4.13:1** (see follow-ups).
- Dark `--semantic-warn` (`#d99b38`) on tinted surface: **5.71:1**.
- Dark `--semantic-info` (`#4c8df6`) on tinted surface: **4.54:1**.
- Light `--semantic-up` / `--semantic-down` on tinted surfaces: **5.18:1** / **5.15:1**.
- Light `--semantic-warn` (`#9a5b06`) on tinted surface: **4.34:1**; on `--bg-well`: **4.32:1** (see follow-ups).
- White (`#ffffff`) on filled dark-mode `--accent-primary` (**3.26:1**), `--semantic-up` (**3.16:1**), and `--semantic-down` (**3.70:1**) falls below 4.5:1 for normal text (fine only for large/bold or light mode where ratios are **6.45–7.14:1**).

### Chart Palette Sync (`webui/js/modules/theme.js`)

`CHART_PALETTES` mirrors the CSS custom properties verbatim for Lightweight Charts and SVG curves (`chart.js`, `backtest.js`, `tables.js`):

| Key | Dark | Light | CSS Counterpart |
| --- | --- | --- | --- |
| `bg` | `#0B0E14` | `#F8FAFC` | `--bg-canvas` (dark) / `--bg-surface` (light) |
| `text` | `#8FA1B5` | `#536273` | `--text-muted` |
| `grid` | `#1A2230` | `#E1E6ED` | Subtle step between well & hairline (dark) / `--bg-well` (light) |
| `border` | `#1E2636` | `#CFD8E3` | `--border-hairline` |
| `up` | `#2FA37C` | `#146C43` | `--semantic-up` |
| `down` | `#E5534B` | `#B42318` | `--semantic-down` |
| `emaFast` | `#4C8DF6` | `#1A56A8` | `--accent-primary` |
| `emaSlow` | `#D99B38` | `#9A5B06` | `--semantic-warn` |
| `volUp` | `rgba(47, 163, 124, 0.35)` | `rgba(20, 108, 67, 0.28)` | Volume histogram tint |
| `volDown` | `rgba(229, 83, 75, 0.35)` | `rgba(180, 35, 24, 0.28)` | Volume histogram tint |

Update both `webui/css/style.css` and `CHART_PALETTES` in `webui/js/modules/theme.js` together whenever changing palette hex values.

---

## 3. Typography & Tabular Numerals

### Font Families

- **Display (`--font-display`)**: `"Plus Jakarta Sans", "IBM Plex Sans", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif` — used on `h1, h2, h3`.
- **Body / UI (`--font-sans`)**: `"DM Sans", "IBM Plex Sans", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif` — base copy, buttons, labels, nav.
- **Numeric / Code (`--font-mono`)**: `"JetBrains Mono", "IBM Plex Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace` — prices, quantities, PnL, RTT, timestamps, hashes, logs.

### Canonical Scale

| Token | Size | Typical Usage |
| --- | --- | --- |
| `--font-size-2xs` | `10px` | Micro axis ticks, compact status dots/labels |
| `--font-size-xs` | `11px` | Uppercase badges, table headers, eyebrows, metadata |
| `--font-size-sm` | `12px` | Secondary labels, compact buttons (`btn-xs`/`btn-sm`), dense data rows |
| `--font-size-md` | `13px` | Inputs, selects, status banners, standard buttons, nav items |
| `--font-size-base` | `14px` | Document body (`--line-height-base: 1.45`) |
| `--font-size-lg` | `16px` | Brand `h1`, panel/modal titles |
| `--font-size-kpi` | `26px` | Primary KPI hero metrics |

- Dark mode applies `letter-spacing: 0.008em` on `body` to soften crisp light-on-dark stroke density.

### Tabular Numerals Rule

Every changing numeric value (KPI figures, orderbook price/size/depth, data tables, latency pills, readiness metrics, SVG readouts) **must** use tabular numerals to prevent horizontal jitter on WebSocket ticks:

- Use `.num` (`font-family: var(--font-mono); font-variant-numeric: tabular-nums lining-nums;`).
- Component containers (`.kpi-value`, `.data-table`, `.ob-row`, `.readiness-card-detail`) enforce `font-variant-numeric: tabular-nums`.

---

## 4. Spacing Scale

4px base grid optimized for dense desktop and compact mobile layouts:

| Token | Value | Typical Usage |
| --- | --- | --- |
| `--space-1` | `4px` | Micro-gaps inside badges, stacked KPI label-to-value |
| `--space-2` | `8px` | Control groups, compact card padding, button gaps |
| `--space-3` | `12px` | Table cells, compact panel padding, toolbar spacing |
| `--space-4` | `16px` | Topbar horizontal padding, panel headers, section gaps |
| `--space-5` | `20px` | Modal body padding, drawer gutters |
| `--space-6` | `24px` | Major section separation / empty-state padding |

Use `2px` only for hairline bar offsets and pill micro-padding.

---

## 5. Radii

| Token | Value | Typical Usage |
| --- | --- | --- |
| `--radius-xs` | `2px` | Depth bars, progress tracks, sparkline rects |
| `--radius-sm` | `4px` | Status badges, micro tags, inline code |
| `--radius-md` (`--radius`) | `6px` | Buttons, inputs, selects, inner cards |
| `--radius-lg` | `10px` | Primary panels, modals, popovers |
| `--radius-pill` | `999px` | Telemetry pill, chip counters, toggle capsules |

Use `50%` for circular indicators (`.brand-dot`, `.ws-rtt-dot`) and `0` for edge-docked slide-over drawers (`.config-drawer`).

---

## 6. Elevation & Scrims

Use borders (`--border-hairline` / `--border-strong`) for flat in-page hierarchy. Reserve shadows strictly for floating layers above the canvas:

| Token | Dark | Light | Layer |
| --- | --- | --- | --- |
| `--shadow-popover` | `0 10px 24px rgba(0, 0, 0, 0.28)` | `0 10px 24px rgba(19, 28, 38, 0.12)` | Latency popover, token hint tooltip |
| `--shadow-toast` | `0 8px 24px rgba(0, 0, 0, 0.45)` | `0 8px 24px rgba(19, 28, 38, 0.16)` | Floating toast notifications |
| `--shadow-drawer` | `-12px 0 36px rgba(0, 0, 0, 0.55)` | `-12px 0 36px rgba(19, 28, 38, 0.16)` | Slide-over config drawer |
| `--shadow-modal` | `0 16px 40px rgba(0, 0, 0, 0.6)` | `0 16px 40px rgba(19, 28, 38, 0.2)` | Stops & setup modals |
| `--scrim-backdrop` | `rgba(6, 9, 14, 0.65)` | `rgba(19, 28, 38, 0.35)` | Drawer & modal backdrops |

Focus indicator: `:focus-visible { outline: 2px solid var(--accent-primary); outline-offset: 2px; }`. Confirming destructive actions use an amber ring (`rgba(251, 191, 36, 0.75)`).

---

## 7. Z-Index Ladder

| Token | Value | Element(s) | Notes |
| --- | --- | --- | --- |
| `--z-base` | `0` | `.ob-depth-bar` | Background bar behind row text |
| `--z-raised` | `1` | `.ob-row > span` | Foreground orderbook numbers |
| `--z-local-overlay` | `5` | `.setup-restart-overlay` | Scoped inside `.setup-modal` |
| `--z-popover` | `45` | `.ws-latency-popover` | Nested inside `.topbar` stacking context |
| `--z-topbar` | `48` | `.topbar` | Sticky 56px desktop navigation bar |
| `--z-nav-backdrop` | `52` | `.nav-rail-backdrop` | Mobile nav scrim |
| `--z-nav-rail` | `54` | `.nav-rail` | Mobile slide-in navigation drawer |
| `--z-tooltip` | `55` | `.token-help-hint` | Inline contextual help popover |
| `--z-drawer-backdrop` | `60` | `.drawer-backdrop` | Config drawer scrim |
| `--z-drawer` | `62` | `.config-drawer` | **E2E invariant**: must stay strictly `> .topbar` (`48`) |
| `--z-modal` | `65` | `.stops-modal` | Secondary action modal |
| `--z-setup-backdrop` | `70` | `.setup-backdrop` | Setup wizard scrim |
| `--z-setup-modal` | `72` | `.setup-modal` | Setup wizard modal |
| `--z-toast` | `90` | `.toast-stack` | Always-on-top transient alerts |

---

## 8. Motion & Reduced Motion

| Token | Value | Usage |
| --- | --- | --- |
| `--duration-fast` | `140ms` | Hover border/color, orderbook depth bar scale, toast fade-in |
| `--duration-normal` | `180ms` | Tab panel transition, config drawer slide-in, mobile nav rail |
| `--duration-slow` | `250ms` | Progress bars and width fills |
| `--ease-standard` | `ease` | Color, background, border, and opacity transitions |
| `--ease-emphasized` | `cubic-bezier(0.16, 1, 0.3, 1)` | `panel-fade-in`, `drawer-slide-in` |
| `--ease-snap` | `cubic-bezier(0.22, 1, 0.36, 1)` | Depth bars and tick-reactive transforms |

- Keep animations strictly on `transform` and `opacity` (plus lightweight `width` for static bars). Never animate layout geometry on WebSocket tick updates.
- `@media (prefers-reduced-motion: reduce)` disables transitions and animations for `.ob-depth-bar`, `.kpi-value`, `.tab-panel.active`, `.config-drawer`, and `.toast-item`.

---

## 9. Responsive Breakpoints

Breakpoints defined in `webui/css/style.css`: `1180px`, `1024px`, `780px`, `680px`, `480px`.

- Desktop (`> 1024px`): sticky 56px topbar + persistent left nav rail + multi-column workspace.
- Mobile / narrow (`<= 680px`): off-canvas `.nav-rail` (`inert` + `visibility: hidden` when closed, verified by E2E), wrapped auth/controls, 2-column KPI/indicator grids.
- Zero horizontal document overflow on `390×844` mobile viewports (including open tooltips/popovers).

---

## 10. Anti-Patterns (Do Not)

- **Do not** add blocking external font/icon CDNs (`fonts.googleapis.com`, etc.) — WebUI must run offline and bare-metal.
- **Do not** render live prices, PnL, balances, quantities, or latency without `tabular-nums` (`.num`).
- **Do not** swap or repurpose buy/sell colors (`--semantic-up` vs `--semantic-down`), or rely on color alone for critical risk states (always pair with text badge/label like `LIVE`, `BLOCK`, `WARN`, `STALE`).
- **Do not** rename or remove legacy alias variables (`--bg-panel`, `--green`, `--buy`, `--red`, `--sell`, `--yellow`, `--warn`, `--blue`, `--accent`, `--text`, `--text-dim`, `--border`, `--radius`).
- **Do not** use drop shadows on flat cards inside the page grid — reserve elevation for floating layers.
- **Do not** introduce `z-index` values lower than `48` for modals/drawers or arbitrary magic numbers outside the Z-Index Ladder.
- **Do not** use slow (> 300ms) or bouncy transitions on tick-updated orderbook/KPI elements.
- **Do not** use emoji characters as UI icons; use crisp inline SVGs (`stroke="currentColor"`).
- **Do not** let `webui/js/modules/theme.js` `CHART_PALETTES` diverge from `webui/css/style.css` palette tokens.

---

## 11. Recommended Follow-Ups (Outside Token-Only Scope)

1. **Solid dark-mode button ink**: White text on dark `#4c8df6` (3.26:1), `#2fa37c` (3.16:1), and `#e5534b` (3.70:1) is below 4.5:1; consider dark ink (`#0b0e14`) or slightly deeper solid fills (`--btn-primary-bg`, etc.) in a follow-up UI pass.
2. **Borderline tinted contrast**: Nudge dark `--semantic-down` slightly brighter (e.g., `#ee6b63`) or lower `--semantic-down-bg` alpha, and darken light `--semantic-warn` slightly (e.g., `#8a5005`) so tinted warning/error pills clear 4.5:1 on every surface — update `CHART_PALETTES` in lockstep.
3. **Consume new semantic/scale tokens in feature rules**: Replace hardcoded `rgba(...)`, shadows, z-index integers, and fractional font sizes (`9px`, `10.5px`, `11.5px`, `12.5px`, `15px`) in `webui/css/style.css` incrementally.
4. **Broaden `prefers-reduced-motion`**: Include `.nav-rail` and hover/transition controls in the reduced-motion block.
5. **Deduplicate `.badge-muted`**: `webui/css/style.css` defines `.badge-muted` twice in the badge section (lines 291 and 343).
