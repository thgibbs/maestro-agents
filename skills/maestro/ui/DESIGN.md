# Maestro Page Design

Maestro's web UI is a calm, dense operator console for monitoring active agents, answering blocking questions, chatting with Trakker, and approving release-train or production-write actions.

## Dials

- **Energy 1 (restrained):** flat bordered cards, quiet neutral surfaces, zero decorative gradients, glassmorphism, or marketing chrome.
- **Rhythm 1 (dense):** high information density sized for scanning many agents, PRs, and messages at once without wasted viewport height.
- **Motion 1 (minimal):** short utility transitions only (mobile drawer slide, succeeded-write fade), all disabled under `prefers-reduced-motion: reduce`.

## Typography

- **UI sans:** `-apple-system, "SF Pro Text", Inter, sans-serif` (`14px / 1.45` base). System UI is intentional for crisp native rendering across macOS and iOS with zero webfont latency.
- **Code & metadata mono:** `ui-monospace, Menlo, monospace` (`11px-12.5px`) for commands, git SHAs, task IDs, and data sources.
- **Section headers:** `11px-12px` uppercase muted labels (`letter-spacing: .05em-.06em`, `font-weight: 600`) separate dense detail blocks without competing with `20px` agent headings.

## Surfaces & Palette

Light and dark themes follow `prefers-color-scheme` automatically (no manual theme toggle).

| Role | Light | Dark | Use |
|---|---|---|---|
| Ground (`--bg`) | `#f6f5f2` | `#161615` | Warm stone viewport ground |
| Panel (`--panel`) | `#fff` | `#1f1f1d` | Cards, top bar, overlays |
| Soft surface (`--soft`) | `#fbfbfa` | `#1a1a19` | Chat log ground, chips, passive cards |
| Primary ink (`--ink`) | `#1d1d1b` | `#ecebe6` | Primary text |
| Muted ink (`--mute`) | `#6b6a65` | `#9d9b93` | Secondary text, timestamps, headers |
| Border (`--line`) | `#e3e1db` | `#33322e` | 1px hairline card and row dividers |
| Accent (`--acc`) | `#3b5bdb` | `#7b93f0` | Links, outlines, active states, focus rings |
| Filled accent (`--accbtn` / `--accbtnink`) | `#3b5bdb` / `#fff` | `#3b5bdb` / `#fff` | Filled primary buttons (`Send`, armed confirm, active tab/filter) |

### Semantic Status & Contrast Contract

- **Semantic colors:** red (`--red`/`--redbg`) = blocked, failed, held, overdue, urgent; amber (`--amb`/`--ambbg`) = waiting, proposed, drift, skipped; green (`--grn`/`--grnbg`) = deployed, finished, recommended; grey (`--gry`/`--grybg`) = dead, inactive.
- **WCAG AA floor:** all text, badges (`--badgeink`), buttons (`--accbtn`/`--accbtnink`), and metadata (`--src`, `--mets`) must stay at or above 4.5:1 contrast in both light and dark modes.

## Hierarchy & Controls

- **Layout:** three-column desktop grid (agents list, Trakker chat, selected detail pane) under a full-width top bar and optional live-drift/release-train strips. Below `600px`, chat fills the viewport while the list becomes a slide-in drawer and details open as a full-screen overlay.
- **Colored left bars:** reserve 3-4px left accent borders for urgent or actionable states (`.q`, `.went`, `.ag.sel`, `.train`, `.live`). Passive detail blocks use quieter framing (2px top rule on `.rpt`, plain card tint on `.enote`).
- **Tabs vs status pills:** navigation tabs (`.tab`) use a segmented `6px` radius so they stay visually distinct from `99px` status pills (`.pill`).
- **Chat and Status:** the chat pane's two tabs sit along its top edge, full width on a phone. The Chat tab shows Trakker's name, with the picture or emoji of a chosen one. The open tab joins the messages below; the other sits behind it. An 8px `--acc` dot marks a tab with messages the owner hasn't seen. It's never red: red means something needs them.
- **Icons:** use 14-16px `1.5px` stroke inline SVGs (`aria-hidden="true"`) rather than platform-dependent color emoji.
- **Touch & keyboard:** interactive controls expose `:hover`, `:active`, `:disabled` (`not-allowed`), and `2px solid var(--acc)` `:focus-visible` states; mobile targets (`<=600px`) meet a `44px` minimum hit area.
