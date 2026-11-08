# DESIGN.md — FS Servicing Showcase UI (`GM3` Light)

## 1. Visual Tier & Overview
- **Tier:** Reusable Showcase Platform (`GM3` Light — Google Cloud / Material 3 Light)
- **Domain:** Retail Banking Multi-Agent Servicing (`Chat` conversational routing + `Services` dynamic JSON Schema form channel + inline High-Risk Approval cards)
- **Portability:** All components consume semantic CSS custom properties (`--surface`, `--surface-container`, `--on-surface`, `--on-surface-variant`, `--outline-variant`, `--primary`, `--on-primary`) mapped to Tailwind / `shadcn` tokens in `ui/src/app/globals.css`. Adapting the UI to an enterprise brand requires editing only `:root` in `ui/src/app/globals.css` and this file.

## 2. Color Palette & Semantic Tokens

| Semantic Token | Hex | Role |
| :--- | :--- | :--- |
| `--surface` (`--background`) | `#f8f9fa` | Page canvas |
| `--surface-container` (`--card`) | `#ffffff` | Elevated cards, forms, navigation bar, approval card |
| `--surface-container-low` (`--muted`) | `#f1f3f4` | Agent chat bubbles, secondary chips, subtle hover fills |
| `--on-surface` (`--foreground`) | `#202124` | Primary ink, headings, active navigation links |
| `--on-surface-variant` (`--muted-foreground`) | `#5f6368` | Secondary labels, helper captions, inactive navigation links |
| `--outline-variant` (`--border` / `--input`) | `#dadce0` | `1px solid` hairline card borders, form inputs, dividers |
| `--primary` | `#1a73e8` | Primary CTA buttons, user chat bubbles, focus rings, brand mark |
| `--on-primary` (`--primary-foreground`) | `#ffffff` | Text/icons on `--primary` surfaces |
| `--status-ok-fg` / `--status-ok-bg` | `#137333` / `#e6f4ea` | Low-risk / completed status indicators |
| `--status-warn-fg` / `--status-warn-bg` | `#b06000` / `#fef7e0` | Pending / awaiting-info indicators |
| `--status-err-fg` / `--status-err-bg` (`--destructive`) | `#c5221f` / `#fce8e6` | High-risk (`Requires Approval`) badges and validation errors |

## 3. Typography & Numeric Discipline
- **Sans Stack (`--font-sans`):** `"Google Sans", "Inter Variable", "Inter", system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif` (100% offline-safe; zero build-time CDN font fetches).
- **Mono Stack (`--font-mono`):** `"Roboto Mono", "JetBrains Mono Variable", "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace`.
- **Tabular Numerals:** `font-variant-numeric: tabular-nums` on account IDs, deposit figures, dates, ZIP codes, and status badges.

## 4. Geometry, Iconography & Calm UX
- **Corner Radius:** `8px` (`--radius: 0.5rem`) across cards, inputs, chat bubbles, and buttons; pill radius on risk/status badges.
- **Tab Favicon (`ui/src/app/icon.svg`):** High-contrast `#1a73e8` rounded square (`rx="7"`) with crisp `#ffffff` bank pediment + A2A routing arrow mark for instant browser tab identification.
- **Schema Form Hygiene:** Internal orchestration fields (`customer_id`, `confirmed`, or any JSON Schema property marked `"x-internal": true`) are never rendered in customer-facing Service Forms or Approval Cards.
- **Motion & Dev Chrome:** Subtle transitions respect `@media (prefers-reduced-motion: reduce)`; Next.js floating dev indicators are disabled (`devIndicators: false`).
