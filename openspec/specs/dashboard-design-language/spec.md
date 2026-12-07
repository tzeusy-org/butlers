# Dashboard Design Language (Dispatch)

## Purpose

Defines **Dispatch**, the binding visual, interaction, and copywriting language for every
Butlers dashboard surface. The thesis: *a butler announcing, not a chatbot reporting*. When a
question arises that this spec does not cover, ask: would a discreet, competent butler do this?
They wouldn't gradient-mesh anything, they wouldn't exclaim, they wouldn't decorate a quiet day
with an empty-state illustration. They'd stand in the doorway and tell you what's true, in order
of importance, then leave.

This spec is the canonical home of the design language. It is the WHAT layer; the WHY —
principles, settled owner decisions, and drift analysis — is the doctrine document
`about/heart-and-soul/design-language.md`, which explicitly delegates tokens, components, and
pages to capability specs like this one. Two settled doctrine decisions bind this spec's
interpretation: **dark-primary with light fallback** (dark is the designed-first mode; when a
trade-off is forced, the dark experience wins) and the **light-mode WCAG AA accessibility
floor** (AA contrast minimums for the light fallback; AAA is desirable but never at the cost of
dark-mode palette coherence).

Exact token values are implemented in `frontend/src/index.css`, which is normative for values;
the tables below are the reference snapshot and the *roles and usage rules* they carry are
binding. Component primitives (Eyebrow, KpiStrip, AttentionList, Voice, ButlerMark, StateDot,
Section) live under `frontend/src/`. Portable execution material (JSX patterns, page recipes,
paste-ready tokens, review checklist) lives in the `butlers-redesign-prompt` skill's
`references/dispatch-kit/`.

For design review, this spec is the *project design system* in the sense used by the
`th-design` skill's design-bar: where this spec speaks, it overrides generic design biases;
where it is silent, design-bar's defaults apply.

The North Star test for every page: **if the system were a person handing me a sheet of paper,
would I trust the typography of that sheet?** Newspapers from 1965 pass. Bank statements from a
private bank pass. Default Bootstrap dashboards and gradient hero sections do not.

## Requirements

### Requirement: Composure Doctrine
Every dashboard surface SHALL obey five inviolable rules: (1) **Composure is the brand** — the
page reads calm even when the system is broken; color and motion appear only when state demands.
(2) **Type is the system** — hierarchy comes from type and rules, not shadows or fills.
(3) **Surfaces, not cards** — one elevation; structure is rules and rhythm. (4) **Every element
earns its place against state** — if nothing is happening, the section drops its borders or
shows a single serif-italic line; nothing is decorated. (5) **One affordance per signal** —
status is exactly one of: dot, sliver, numeral, color. Never a word like "active"; never two of
the four together.

#### Scenario: Quiet state removes chrome
- **WHEN** a section has no active content (no items, no alerts, no pending work)
- **THEN** the section renders either without borders or as a single serif-italic sentence
- **AND** no illustration, mock content, or decorative filler is added

#### Scenario: Status rendered as a single affordance
- **WHEN** any element communicates status
- **THEN** it uses exactly one of dot, sliver, numeral, or color
- **AND** it does not pair two of those affordances, and does not label the state with a word like "active"

### Requirement: Surface Palette
Surfaces SHALL use only the canonical surface tokens, with dark mode as the canonical theme and
a paper-warm light variant (faint oklch hue-85 cast — paper, not screen; never true neutral):

| Token            | Dark                       | Light                       | Use |
|------------------|----------------------------|-----------------------------|-----|
| `--bg`           | `oklch(0.145 0 0)`         | `oklch(0.985 0.003 85)`     | Page |
| `--bg-elev`      | `oklch(0.205 0 0)`         | `oklch(1 0 0)`              | Code blocks, tooltips |
| `--bg-deep`      | `oklch(0.115 0 0)`         | `oklch(0.965 0.005 85)`     | Sidebar, sticky bars |
| `--fg`           | `oklch(0.985 0 0)`         | `oklch(0.18 0 0)`           | Primary text |
| `--mfg`          | `oklch(0.708 0 0)`         | `oklch(0.46 0 0)`           | Muted text, eyebrows |
| `--dim`          | `oklch(0.55 0 0)`          | `oklch(0.62 0 0)`           | Tertiary text, deltas |
| `--border`       | `oklch(1 0 0 / 0.10)`      | `oklch(0.922 0 0)` (opaque, resolves ≈ 10% black) | Hairline rules |
| `--border-soft`  | `oklch(1 0 0 / 0.06)`      | `oklch(0 0 0 / 0.05)`       | List separators |
| `--border-strong`| `oklch(1 0 0 / 0.18)`      | `oklch(0 0 0 / 0.20)`       | Buttons, link underlines |

#### Scenario: No invented colors
- **WHEN** a diff introduces a color reference (`oklch(`, `#`, `rgb(`, `hsl(`)
- **THEN** the reference resolves to an existing token defined in `frontend/src/index.css`
- **AND** raw color literals appear only in the token definition file itself

### Requirement: State Color Discipline
Exactly three state colors exist — red, amber, green — and they SHALL appear only when state
demands, never as decoration:

| Role     | Dark                       | Light                      | Used for |
|----------|----------------------------|----------------------------|----------|
| `--red`  | `oklch(0.685 0.250 29.2)`  | `oklch(0.627 0.257 29.2)`  | High severity, error, blockers, reauth |
| `--amber`| `oklch(0.810 0.185 84.0)`  | `oklch(0.660 0.189 84.0)`  | Medium severity, degraded |
| `--green`| `oklch(0.790 0.195 148)`   | `oklch(0.50 0.140 152)`    | Healthy, positive delta |

(Values align with the `--severity-*` scale in `frontend/src/index.css`, which is normative.)

A page may show all three only if all three states are actually present. State colors are never
used as brand accents or hover colors, and never on background fills — foreground or border
only — with **one permitted exception**, the attention tint (settled in doctrine,
`about/heart-and-soul/design-language.md` § Attention-tint exception): a row or panel that
*demands human attention right now* may carry a 4–7% alpha background tint in red (critical) or
4–6% in amber (warning), paired with a 2px left rail in the same color; tint + rail travel
together as a single signal unit, routine states get neither, and a row already carrying a
`Sev` glyph or other affordance does not also receive the tint (one affordance per signal).
Implemented by `.attention-row` with `data-tone`.

#### Scenario: State color on foreground or border only
- **WHEN** a diff tints an element with a state color
- **THEN** the tint applies to text, glyph, or border — never a background fill (no `bg-red-500/10`-style patterns)
- **UNLESS** the element is a demands-attention-now row using the `.attention-row` tint+rail pattern within its alpha bounds

#### Scenario: Attention tint reserved for live attention states
- **WHEN** a row renders the attention tint+rail
- **THEN** the row's state is one that demands a human decision or repair now (open approval, reauth required, model error, spend near ceiling, recent webhook failure)
- **AND** the row carries no second status affordance

#### Scenario: State color only when state is present
- **WHEN** a page renders red, amber, or green
- **THEN** each rendered state color corresponds to a live state of that severity on the page

### Requirement: Butler Category Hues
Each butler SHALL have one assigned identity hue from `--category-1..12` (defined in
`frontend/src/index.css`), and the hue SHALL appear **only on the butler's letter-mark** — the
colored squircle with the butler's initial — never on backgrounds, borders, buttons, headers, or
anywhere else. The mapping is generated from `KNOWN_BUTLERS` in
`frontend/src/components/ui/ButlerMark.tsx` and the private identity token family in
`frontend/src/lib/visual-token-roles.ts`; those executable sources are authoritative, and this
table MUST be regenerated by hand from them whenever the roster or ramp changes. Canonical mapping
(slot 12 is unused headroom for the next butler added to the roster):

| Butler         | Token           |
|----------------|-----------------|
| chronicler     | `--category-1`  |
| education      | `--category-2`  |
| finance        | `--category-3`  |
| general        | `--category-4`  |
| health         | `--category-5`  |
| home           | `--category-6`  |
| lifestyle      | `--category-7`  |
| messenger      | `--category-8`  |
| qa             | `--category-9`  |
| relationship   | `--category-10` |
| travel         | `--category-11` |
| _(unassigned)_ | `--category-12` |

**Amendment (bu-q11586.6).** The `--category-N` tokens above no longer exist as CSS custom
properties. Token N is now slot N of the twelve-slot `BUTLER_HUES` palette, a TypeScript map
private to `ButlerMark.tsx` and applied as an inline `light-dark()` style, with the same oklch
values. The slot numbers, the roster order and the letter-mark-only rule are unchanged, and
`ButlerMark.tsx` (`KNOWN_BUTLERS`, `BUTLER_HUES`) is authoritative for the mapping.

#### Scenario: Category hue confined to letter-marks
- **WHEN** a diff references `var(--category-`
- **THEN** every match is inside a `ButlerMark` component or its style block

#### Scenario: Identity palette is private by construction
- **WHEN** a diff adds or reads a butler identity hue
- **THEN** it is a `BUTLER_HUES` slot inside the `ButlerMark` component
- **AND** no global CSS custom property or exported helper carries the hue

### Requirement: Non-butler Categorical and Decorative Hue Ramp
The dashboard SHALL provide `--categorical-1..12` as a separate, theme-aware
token ramp for discrete local categories and decorative data differentiation.
This ramp is not a Butler identity system and is not an operational state
system.

#### Scenario: Labeled non-status categories
- **WHEN** a surface distinguishes a local taxonomy, syntax value type, or local legend item
- **THEN** it uses the `--categorical-*` ramp rather than a Butler identity hue, `--chart-*`, or state colors
- **AND** the item retains a text label, icon, stable position, or direct data label so color is never the only signal
- **AND** a foreground use clears the WCAG AA text-contrast floor in both supported themes

#### Scenario: Labeled chart series
- **WHEN** a surface distinguishes chart series or chart legend items
- **THEN** it uses the `--chart-*` ramp rather than a Butler identity hue, `--categorical-*`, or state colors
- **AND** each series retains a text label, stable position, direct data label, or legend so color is never the only signal

#### Scenario: Categorical colors do not become chrome
- **WHEN** a diff uses a `--categorical-*` token
- **THEN** it appears only on the category mark, label, border, or data visualization it differentiates
- **AND** it does not become a page background, generic hover color, button treatment, or status indicator

#### Scenario: Filled category and owner labels keep an accessible foreground
- **WHEN** a category or owner-selected label uses its color as a fill
- **THEN** a categorical fill uses `--categorical-fill-foreground`, which clears the WCAG AA normal-text floor against every supported categorical slot in both themes
- **AND** an owner fill accepts only CSS hex `#RGB`, `#RGBA`, `#RRGGBB`, or `#RRGGBBAA`, normalizes it to opaque RGB, and selects the higher-contrast `--label-fill-foreground-on-light` or `--label-fill-foreground-on-dark` foreground; those tokens resolve to exact black and white so every accepted opaque RGB fill has an AA-safe branch
- **AND** unsupported owner input falls back to the local categorical role and its contrast-safe foreground

### Requirement: Semantic Visual Role Matrix
Every visual color request SHALL resolve through exactly one semantic role:

| Role | Resolver | Token family | Required signal |
|------|----------|--------------|-----------------|
| Butler identity | `ButlerMark` (private) | `ButlerMark` palette map (no CSS variable) | letter-mark only |
| Operational state | `StateDot` / `stateColorVar` / `stateTextColorVar` | `--red`, `--red-text`, `--amber`, `--amber-text`, `--green`, `--dim`, `--state-unidentified`, `--muted-foreground` | state affordance |
| Local category | `categoricalHueVar` / `categoricalColor` | `--categorical-1..12` | label, icon, position, or legend |
| Chart series | `chartSeriesColor` / `chartColor` | `--chart-1..5` | series label or legend |
| Owner custom color | `ownerCustomColor` / `labelFillColors` | normalized opaque owner hex | owner label or legend |

Identity resolvers SHALL NOT be exported for general consumers. A local
category, chart series, or state SHALL never request a Butler identity token.
The registry in `frontend/src/lib/visual-token-roles.ts` is the executable
source for this table; the table and registry MUST be checked for parity.

#### Scenario: Every categorical and chart use is labeled
- **WHEN** a surface renders a local category or chart series
- **THEN** it provides a text label, icon, stable position, direct data label, or legend
- **AND** color is not the sole carrier of meaning

### Requirement: Type System
Pages SHALL use only the three type families — no page invents a fourth: **Inter Tight** (everything UI —
display, body, labels, interface numbers), **Source Serif 4** (the system's *voice* — LLM-written
assistant answers and elaborations, empty-state lines, "why this shape" prose), and **JetBrains Mono** (times, IDs,
deltas, KPI numbers, eyebrows, code, file paths). The serif/sans split is meaningful: sans is the
system speaking in data, serif is the system speaking in sentences. Forbidden primary faces:
Inter (non-Tight), Roboto, Arial, Helvetica, Fraunces, `system-ui`.

The three families SHALL be served from licensed, repository-vendored WOFF2 assets. The dashboard
must not depend on a public font host, so an offline or LAN-only instance retains the same type
system as an internet-connected one.

The type scale SHALL be:

| Role        | Family   | Size  | Weight | Tracking | Leading |
|-------------|----------|-------|--------|----------|---------|
| Display     | sans     | 44px  | 500    | -0.025em | 1.08    |
| Title       | sans     | 24px  | 500    | -0.015em | 1.2     |
| Body        | sans     | 14px  | 400    | normal   | 1.5     |
| Body small  | sans     | 13px  | 400    | normal   | 1.5     |
| Voice       | serif    | 16px  | 400    | normal   | 1.6     |
| Eyebrow     | mono     | 10px  | 400    | 0.14em   | 1.0     |
| Mono inline | mono     | 11px  | 400    | normal   | 1.4     |

Display weight is 500, never 700 — bold display is loud; tight tracking does the work weight
would do. An assistant answer uses Voice for narrative prose, Body for interface labels and
structural metadata, and Mono for code, identifiers, timestamps, and tabular numeric cells.

ID: REQ-dashboard-design-language-001
Source: dashboard-design-language § Type System and Voice Surface; dashboard-chat-ui § Message Thread Display; design.md Decision 5
Scope: v1-mandatory

#### Scenario: Display headlines are medium weight
- **WHEN** a diff adds a display headline
- **THEN** it uses weight 500 (no `font-bold` / `font-weight: 700` on display text)

#### Scenario: No fourth family
- **WHEN** a page sets a font family
- **THEN** it resolves to Inter Tight, Source Serif 4, or JetBrains Mono

#### Scenario: Typography remains local
- **WHEN** the dashboard loads without public-internet access
- **THEN** every declared Dispatch face resolves from a repository-vendored WOFF2 asset
- **AND** the application shell requests no remote font stylesheet or font file

#### Scenario: Assistant answer type roles remain semantic

- **WHEN** an assistant answer renders narrative prose, headings or labels, code, timestamps, or numeric table cells
- **THEN** narrative prose uses Voice while headings, labels, controls, and structural metadata use the applicable sans Body or Title role
- **AND** code, identifiers, timestamps, and numeric table cells use Mono
- **AND** numeric cells retain tabular numerals

### Requirement: Tabular Numerals
Every numeric value — costs, counts, deltas, KPI mega-numbers, timestamps, badge digits — SHALL
render with `font-variant-numeric: tabular-nums`. This is what makes lists of numbers scannable
without alignment hacks. Numeric facts (IDs, timestamps, deltas) additionally use the mono family.

#### Scenario: Numbers are tabular
- **WHEN** a component renders a numeric value
- **THEN** the value has `font-variant-numeric: tabular-nums`
- **AND** numeric facts (not measures) use the mono family

### Requirement: Eyebrow Section Titles
Sections SHALL be titled with eyebrows — `10px / mono / uppercase / 0.14em letter-spacing /
muted color` — in lieu of headings. Eyebrows establish rhythm without shouting; section titles do
not use large sans headings.

#### Scenario: Section titled by eyebrow
- **WHEN** a page introduces a titled section
- **THEN** the title renders as a 10px mono uppercase eyebrow with 0.14em tracking in the muted color

### Requirement: Page Shell and Layout
Pages SHALL use the canonical shell: a fixed 56px full-height icon-rail sidebar; a main column
of max-width 1280px centered with `48px 56px` page padding; 56px gutters between major columns.
Pages structured as "what's happening" + "what to look at" use the two-column editorial grid
(`grid-template-columns: 1.4fr 1fr; gap: 56px`) — the left column is the narrative (display
headline, voice paragraph, attention list, KPI strip), the right column the index (quiet lists
with eyebrow titles). Reading widths: display headlines `max-width: 14ch` (forcing the dramatic
line break), voice paragraphs `max-width: 50ch`, lists full column width.

#### Scenario: New page adopts the shell
- **WHEN** a new dashboard page is added
- **THEN** it uses the two-column editorial shell or a single 1280px-max readable column with the same gutter

### Requirement: Density and Spacing
Surfaces SHALL be information-dense without claustrophobia: rule-separated rows (CSS grid of
`time / mark / content / meta` split by hairlines), never cards. Vertical row padding is 8–18px
scaled to importance — attention rows 18px (read), index rows 10px (scanned); `padding: 24px` on
a list item is card thinking and forbidden. All spacing uses multiples of 4px exclusively
(common: 4, 8, 12, 14, 16, 18, 24, 32, 36, 48, 56); no magic numbers.

#### Scenario: Spacing on the 4px scale
- **WHEN** a diff introduces padding, margin, or gap values
- **THEN** every value is a multiple of 4px

### Requirement: List Primitive
Lists SHALL use the rule-separated grid row as the canonical primitive:

```
display: grid;
grid-template-columns: <mark> 1fr <meta>;
gap: 10–18px;
padding: <vertical> 0;
border-bottom: 1px solid var(--border);
```

Canonical variants: **Attention list** (24px sev-glyph / 1fr title+serif-detail / auto action),
**Butler index** (8px status-dot / 1fr name / auto sessions / auto cost), **Next list** (50px
mono-time / 1fr label / auto kind tag), **Sidebar item** (20px icon / 1fr label / auto badge).

#### Scenario: Multi-item lists are rule-separated grids
- **WHEN** a page renders a list of more than one item
- **THEN** rows are separated by hairline rules (not wrapped in cards) using the grid primitive

### Requirement: KPI Strip
KPI strips SHALL be a four-column grid divided by hairline borders, each cell stacking
mono-eyebrow (10px, muted, uppercase), mega-number (32px, sans 500, tracking -0.03em,
tabular-nums), and mono-delta (10px, muted). No background fills, no card chrome.

#### Scenario: KPI cell anatomy
- **WHEN** a KPI strip renders
- **THEN** each cell is eyebrow + mega-number + delta with hairline dividers and no background fill

### Requirement: Button Forms
Buttons SHALL take one of exactly three forms: (1) **Action arrow `→`** in a list row — an underlined word
ending in →, no button chrome — the universal "go look at this" signal; (2) **Pill button** —
`4px 10px / 1px border / 3px radius / mono 11px`, used for filters, scenario picks, theme
toggles; active state is inverted bg/fg, never colored; (3) **Commit button** — same shape as
the pill with `--fg` background and `--bg` text, reserved for committing actions (`Approve`,
`Re-authorize`, `Send`) and used **at most once per surface**. The system has no rounded
gradient CTA anywhere.

#### Scenario: One commit button per surface
- **WHEN** a surface offers committing actions
- **THEN** at most one commit-style button renders on that surface

### Requirement: Kind Tags
Tags and chips SHALL be mono uppercase in the muted color with no background — they label a
kind, they do not celebrate one.

#### Scenario: Tag renders without chrome
- **WHEN** a kind tag renders (e.g. `approval`)
- **THEN** it is mono, uppercase, muted, and has no background fill or border pill

### Requirement: Status Indicators
Status SHALL render through the `StateDot` component (6px circle by default): `ok` → green,
`degraded` → amber, `error` → red, `waiting` → muted neutral. The `Sev` glyph is the same idea
as a 6px square, used inside attention rows where a dot would collide with bullets above.

#### Scenario: Status dot states
- **WHEN** a component reports operational status
- **THEN** it uses StateDot (or Sev in attention rows) with the four canonical states only

### Requirement: Butler Letter-Mark
The `ButlerMark` SHALL be the butler's visual identity and the **only** place butler hues
exist: a 16px square, 4px radius, butler hue, initial at weight 600 sized to 60% of the square. Two
tones: `fill` (solid hue background, white initial — active state) and `neutral` (transparent
background, hue initial, hairline border — default state).

#### Scenario: Letter-mark instead of butler icons
- **WHEN** a butler area would otherwise call for an icon
- **THEN** the letter-mark in the butler hue is used instead

### Requirement: Voice Surface
The **Voice** — a headline plus serif paragraph, or assistant-answer narrative prose — SHALL be a distinct surface type reserved for places
the system is literally speaking in sentences: assistant answers, the Overview briefing, empty states ("Nothing
waiting."), and "why this shape" glosses. Voice is serif italic for empty states and serif roman
for briefings and assistant-answer prose. It is never decorative: adding a serif paragraph because a page feels empty is a
violation. Controls, citations, attribution, timestamps, status, and other interface metadata remain in their applicable Body or Mono role.

ID: REQ-dashboard-design-language-002
Source: dashboard-design-language § Voice Surface; dashboard-chat-ui § Message Thread Display; design.md Decision 5
Scope: v1-mandatory

#### Scenario: Voice reserved for sentences
- **WHEN** a serif paragraph appears on a surface
- **THEN** it is assistant-answer narrative, a briefing, an empty state, or an explanatory gloss — not filler for visual balance
- **AND** interactive controls, citation labels, attribution, and operational metadata do not inherit Voice styling merely because they are adjacent to narrative prose

### Requirement: Process Status Pill
The system SHALL report on its own process (briefing source, cache age, last sync, model
version) via the tiny 9px mono status pill: dot + label + ↻, with exactly three
states — `composing…` (amber), `llm · cached 5m` (green), `templated` (dim) — clickable to
refresh, and always honest about what is rendering.

#### Scenario: Briefing source is honest
- **WHEN** an LLM-composed surface renders from cache or a template fallback
- **THEN** the status pill states the actual source and age; a templated render is never presented as live LLM output

### Requirement: Iconography
Icons SHALL be stroke-only at a single 1.25–1.5px weight, 16×16 viewBox, round caps and joins,
one color (`currentColor`). No fills, no two-tone, no gradients, no soft shadows. **No emoji,
ever** — including empty states.

#### Scenario: Icon conformance
- **WHEN** a diff adds an icon
- **THEN** it is stroke-only, single-weight, `currentColor`, 16×16 — and not an emoji

### Requirement: Motion Vocabulary
Motion SHALL convey state change only and stay almost none. Transitions SHALL use the doctrine
duration tiers — `--duration-fast` (150ms), `--duration-base` (200ms), `--duration-slow` (250ms),
defined in `frontend/src/index.css` — and no other raw duration. Easing for state changes is owned
by doctrine (`about/heart-and-soul/design-language.md` § Motion: `--ease-out-quart`, no bounce, no
elastic, no ease-in-out) and is not guarded by this requirement.

Allowed transition properties are colour (`color`, `background-color`, `border-color`, `fill`,
`stroke`), `opacity`, border, `box-shadow`, and `transform` limited to rotate and translate.
Layout-affecting properties (`width`, `height`, `max-height`, position offsets, `margin`,
`padding`) are forbidden, per doctrine.

Named exceptions, exhaustive:

| Exception                                   | Detail                                        |
|---------------------------------------------|-----------------------------------------------|
| Sidebar chevron rotation                    | 120ms, linear (the one off-tier duration)     |
| Radix primitive enter/exit (`animate-in`, `animate-out`) | Radix-owned; tokens govern the rest |
| Spinners (`animate-spin`)                   | Loading indicator only                        |

Forbidden: `transition-all` (and bare `transition`, which expands to a property list including
layout-adjacent properties), `animate-bounce`, `animate-pulse`, spring physics, parallax, scale-in,
scale-on-hover, shimmer, skeleton-pulse, count-up animations, layout-property transitions
(including `max-height` reveals), the `transition-fast`, `transition-base` and `transition-slow`
utilities (they expand to `transition: all` and SHALL be deleted from `frontend/src/index.css`),
and "delight" of any kind. Calm is the feature. A height-reveal exception would require a separate
doctrine amendment.

#### Scenario: No decorative motion
- **WHEN** a diff introduces an animation or transition
- **THEN** it communicates a state change, uses only allowed properties and the duration tiers,
  and is not on the forbidden list — or it is one of the named exceptions

#### Scenario: ESLint guard enforces the vocabulary
- **WHEN** frontend lint runs
- **THEN** `frontend/eslint.config.js` bans, via `no-restricted-syntax` selectors over both string
  `Literal` and `TemplateElement` nodes (the pattern of the existing `animate-pulse` guard):
  `transition-all`, bare `transition` as a class token, `animate-bounce`, `transition-fast|base|slow`,
  and `transition-[...]` arbitrary values naming a layout property (`width`, `height`,
  `max-height`, `margin`, `padding`, `top`, `left`, `right`, `bottom`, `inset`)
- **AND** the guard flags arbitrary `duration-[Nms]` values outside the tiers, with the sidebar
  chevron's 120ms as the sole allowlisted exception
- **AND** easing is not guarded
- **AND** the exceptions above are not flagged; any other exemption is a line-level
  `eslint-disable-next-line` with a one-line reason

### Requirement: Interaction Affordances
Links SHALL be underlined with `text-underline-offset: 4px` and `text-decoration-color:
var(--border-strong)` — visible but not loud. Hover on list rows is a 6% white tint on dark / 5%
black tint on light, with no transform. Focus is visible — 2px outline of `--focus` at 2px offset —
via `:focus-visible` only. `--focus` is the sole focus-color token and SHALL maintain at least
3:1 contrast against every component surface in both light and dark themes, per WCAG 1.4.11.
The global outline is a non-overridable floor: component utilities may add an affordance but MUST
NOT suppress or recolor it. Disabled state is opacity 0.4 with no pointer events; never grey out by
changing color.

#### Scenario: Keyboard focus visible
- **WHEN** a user tabs to an interactive element
- **THEN** a 2px `--focus` outline at 2px offset renders via `:focus-visible`
- **AND** the outline has at least 3:1 contrast against the element's surface in either theme
- **AND** component-level outline or ring utilities cannot suppress the global outline

### Requirement: Interface Copy
Interface copy SHALL follow the settled voice doctrine
(`about/heart-and-soul/design-language.md` § Voice and Copy): register is technical, terse,
slightly formal, owner-direct. Past tense for events, present for state (no future tense); no
exclamation marks anywhere; no em-dashes in prose (use a comma, colon, or parentheses instead;
doctrine non-negotiable #6), the sole exception being a bare `"—"` null-display placeholder; no
first person (the system is a third party); "the" over "your"
where it works ("The calendar is paused"; "your" stays only when contrast matters); no hedging
adverbs (currently, presently, just, simply, basically); no celebration (no "Nice work!", no
green-check moments — quiet success is the success state); no filler ("Welcome back, Tze!" is
filler); numbers exact ("2 things need you", never "a few things") without false precision
(never "2.000"). Capitalization is sentence case everywhere except proper nouns ("Sync now",
not "Sync Now"). Button labels are active verbs with no marketing language and no punctuation
("Run patrol", not "Force Patrol Now!"). Empty states follow a two-tier model
(`about/heart-and-soul/design-language.md` § Empty states): a **page-level empty state** (an
ordinary page, panel, or table with nothing to show) uses a `{Noun} + verb phrase` title, one
short visible sentence of context if needed, and a single action button. A
**Voice-surface-inline empty state** (the briefing column, the attention list when nothing needs
attention, the Next list when nothing is upcoming — the surfaces where the system is literally
speaking in sentences) is held to the stricter rule: one serif-italic sentence with no trailing
explanation and no action button, e.g. *"Nothing waiting."*

#### Scenario: Page-level empty state copy
- **WHEN** an ordinary page, panel, or table has nothing to show
- **THEN** it renders a title plus, when needed, one short visible sentence of context and at
  most one action button, with no illustration

#### Scenario: Voice-surface-inline empty state copy
- **WHEN** a Voice surface (the briefing column, the attention list, the Next list) has nothing
  to show
- **THEN** it renders a single serif-italic sentence with no explanatory paragraph, no action
  button, and no illustration

#### Scenario: No celebration
- **WHEN** the system completes work or reports a healthy state
- **THEN** the copy states the fact without exclamation, emoji, or congratulation

### Requirement: Anti-Pattern Prohibitions
The following SHALL NOT appear on any dashboard surface: purple/pink gradients; glassmorphism
(except the sticky scenario bar, sparingly); drop shadows on cards (there are no cards); nested
cards; italic-serif headlines as a brand move; "Pro"/"New" badges or version stickers;
left-border accent stripes; icon-and-label chips floating in space; drawn SVG imagery (use
placeholders, ask for real materials); animating numbers from zero on load; sparkles, confetti,
success particles, micro-interactions for joy's sake; onboarding overlays or tour tooltips on a
familiar page; generic font stacks; emoji in interface chrome; multi-color gradients on text;
mock content filling a quiet day because the screen looks empty.

#### Scenario: Review rejects anti-patterns
- **WHEN** a change introduces any item on the prohibition list
- **THEN** design review rejects the change, citing this requirement

### Requirement: Page Conformance
A new or redesigned page SHALL be considered in the language only when all of the following hold: (1) it uses the
two-column editorial shell or a single 1280px-max column with the same gutter; (2) hierarchy is
type and rule, not card and shadow; (3) it uses the established palette with no new colors;
(4) numbers are tabular and mono; (5) butler hues appear only on letter-marks; (6) state color
appears only when state demands; (7) at most one commit button per surface; (8) every empty
state matches its tier — page-level empty states use a title plus at most one short visible
sentence of context, Voice-surface-inline empty states (briefing column, attention list, Next
list) are one serif-italic sentence — and neither tier renders an illustration; (9) headlines
are sans 500, not bold; (10) the page reads calm at 3am during an outage. When a page cannot be
made to look like the Overview, either the language is wrong or the page is — both are worth
investigating before shipping.

#### Scenario: Conformance gate before merge
- **WHEN** a dashboard page is added or redesigned
- **THEN** the change passes all ten conformance checks (the dispatch-kit review checklist operationalizes them) before merge

### Requirement: Token Source and Theme Mapping
Every design token SHALL be defined only in `frontend/src/index.css`: light values under `:root`, dark overrides under `.dark`, and the Tailwind utility mapping in a single `@theme inline` block. Component code consumes tokens through utilities or `var()` and introduces no custom property of its own.

The generic component-library aliases (`--background`, `--foreground`, `--muted-foreground`, `--border`, `--ring`, and their kin) resolve to the Dispatch surface and state tokens rather than carrying independent values. Corner radii derive from one `--radius` base (`0.625rem`), with the `sm` through `4xl` steps computed from it. Beyond the surface, state, butler-identity, categorical, and chart ramps, the token file carries two domain ramps: `--severity-low|medium|high` for health severity bands and `--tier-1..6` for the six Dunbar relationship layers (5/15/50/150/500/1500), each always shown with its label. The document root sets the sans family token as the body font at line height 1.5 and weight 400, with font smoothing on and font synthesis off.

#### Scenario: No token defined outside the token file
- **WHEN** a diff declares a CSS custom property or a raw color literal
- **THEN** the declaration is in `frontend/src/index.css`
- **AND** component code references it by token name

#### Scenario: Theme switch re-resolves every alias
- **WHEN** the `.dark` class is toggled on the document root
- **THEN** every generic alias and Dispatch token resolves to its dark value from the same file, with no per-component theme branch

#### Scenario: Radius steps derive from the base
- **WHEN** a component uses a rounded-corner utility
- **THEN** its radius is computed from the single `--radius` base

### Requirement: Primitive Component Library
The dashboard's generic primitives (button, badge, card, dialog, sheet, table, form controls, tabs, tooltip, dropdown menu) SHALL be local component files backed by Radix UI headless primitives, with variants declared through class-variance-authority and styled only with design tokens, so every primitive inherits the Dispatch forms rather than a vendor default.

Primitives carry the forms this spec defines — Button Forms, Kind Tags, Status Indicators, List Primitive, KPI Strip — and a destructive variant uses the red state token. Overlay primitives (dialog, sheet, dropdown menu) own focus while open and close on Escape.

#### Scenario: Primitive variant resolves to a token
- **WHEN** a primitive renders any of its variants
- **THEN** every color, border, and radius in that variant resolves to a design token

#### Scenario: Overlay primitive owns focus
- **WHEN** a dialog or sheet is open
- **THEN** keyboard focus stays within it until it closes, and Escape closes it

### Requirement: Ruled Panel Grid
Dense multi-panel bodies (the butler detail tabs and the Settings console) SHALL compose as a ruled panel grid: a multi-column grid at wide viewports (four columns on the butler detail tabs), collapsing to fewer columns on narrow viewports, whose frame carries the top and left hairline and whose panels each carry the right and bottom hairline, so interior edges are never doubled.

A panel spans one or more columns, is titled by an eyebrow (Requirement: Eyebrow Section Titles) with an optional muted sub-label, sizes to its content unless it declares a fixed-height scroll body, and has no background fill. When a panel grid opens with KPI cells, a cell's value takes a state color only when its metric signals a degraded or notable state; neutral values stay in the foreground color, and butler hues never appear.

#### Scenario: Continuous ruled grid
- **WHEN** a panel grid renders
- **THEN** the frame has top and left hairlines, each panel has right and bottom hairlines, and no interior edge is doubled

#### Scenario: Panel scroll body
- **WHEN** a panel declares a fixed-height scroll body
- **THEN** its height is constrained and overflowing content is reachable by scrolling within the panel

#### Scenario: KPI value tone follows state
- **WHEN** a KPI cell's metric indicates a degraded state (for example an error count above zero)
- **THEN** the value renders in the matching state token
- **AND** a neutral value renders without a tone

### Requirement: Time Range Toggle
A surface that aggregates data over a selectable time range SHALL expose one shared range toggle offering exactly `24h`, `7d`, and `30d`, defaulting to `24h`; a surface with no time dimension renders none.

The toggle is a labeled group (`Time range`) of mono uppercase options. The selected option is marked with `aria-pressed` and rendered in the inverted foreground/background form (Requirement: Button Forms), never with a state color. One toggle governs the whole surface body; panels that do not use the range ignore it.

#### Scenario: Range toggle default
- **WHEN** a range-aware surface first mounts
- **THEN** the toggle selects `24h` and the selected option is visually inverted and announced as pressed

#### Scenario: Range toggle absent without a time dimension
- **WHEN** a surface has no time-ranged data
- **THEN** no range toggle renders on it

### Requirement: Time-True Trend Grammar
A dashboard trend chart (line or area over observations) SHALL be rendered by the shared `TimeSeriesChart` primitive (`frontend/src/components/ui/TimeSeriesChart.tsx`), whose x axis is proportional to time and ends at the series window end (normally now), not a category axis of evenly spaced labels.

The chart SHALL draw a mark on every observation when there are 40 or fewer, SHALL join observations with linear or step segments and never a smoothed curve, and SHALL break the line where the silence between two readings exceeds a maximum gap declared by the caller. When the newest reading is at least one day older than the axis end, the chart SHALL shade the tail from that reading to the axis end and label it `last reading Nd ago`. Axis ticks render in the owner timezone. Readings outside the window are excluded, and a reading without a value is never drawn as zero. Lint rejects smoothed curve types and raw recharts `LineChart`/`AreaChart` imports outside `components/ui/`.

#### Scenario: Irregular readings keep their real spacing
- **WHEN** readings exist on Jan 1, Mar 1, and Mar 2
- **THEN** the two-month gap renders about sixty times wider than the one-day gap, with the line broken across it and a mark on each reading

#### Scenario: Stale series declares its age
- **WHEN** the newest reading is eight days older than the axis end
- **THEN** the tail is shaded and labelled `last reading 8d ago`

### Requirement: Page Primitive and Archetypes
Every dashboard page SHALL render inside the shared `<Page>` primitive (`frontend/src/components/ui/page.tsx`) with a declared archetype — `overview`, `list`, `detail`, `workspace`, `editor`, `editorial`, or `status-board` — and SHALL NOT reimplement chrome the primitive owns.

`<Page>` owns the page title (and the document title), breadcrumbs, header actions, and page-level status, and resolves page state in the order loading, error, empty, content, rendering an archetype-matched skeleton while loading. The archetype sets the width frame: `detail` 1024px max, `editor` 672px max, `editorial` the 1280px readable column, and `status-board` a consumer-owned header and footer slot. A `list` page handles its empty state inside its own body rather than through the page-level empty state.

#### Scenario: Page uses the shared primitive
- **WHEN** a dashboard page renders
- **THEN** its outermost container is `<Page>` with a declared archetype
- **AND** its content is passed as children rather than wrapped in a second page-level layout container

#### Scenario: Page state priority
- **WHEN** a page's primary read is loading, has failed, or is empty
- **THEN** `<Page>` renders the archetype skeleton, the error state, or the empty state in that priority, and never the empty state for a failed read

### Requirement: Viewport and Modality Contract
Every dashboard surface SHALL be designed against exactly three device bands — **desktop**
(≥1024px, fine pointer, hover available), **tablet** (768–1023px, mixed pointer), and **phone**
(<768px, coarse pointer assumed) — aligned to the `lg`/`md` breakpoints already in use across the
frontend. Pages and components branch viewport-dependent behavior on these bands rather than an
ad hoc breakpoint.

On any surface reachable under `(pointer: coarse)` or the phone band, every interactive target
(button, pill, action-arrow list row, tap target) SHALL have a minimum hit area of 44×44px, even
when its visual glyph is smaller — via padding or an invisible hit-area expansion, never by
inflating the visual element itself.

No fact essential to understanding a surface's current state SHALL be conveyed only via `:hover`
(a tooltip-only label, a hover-reveal delta, hover-only truncation reveal), since hover does not
exist on a coarse pointer. Any fact exposed on hover on desktop MUST also be reachable without
hover — visible by default, tap-to-reveal, or included in the base layout — on tablet and phone.

#### Scenario: Device band is one of the three canonical bands
- **WHEN** a page or component branches behavior by viewport width or pointer type
- **THEN** it resolves to desktop (≥1024px), tablet (768–1023px), or phone (<768px)
- **AND** it does not introduce a fourth ad hoc breakpoint

#### Scenario: Coarse-pointer touch-target floor
- **WHEN** a surface renders under `(pointer: coarse)` or below the phone breakpoint
- **THEN** every interactive target has a minimum 44×44px hit area
- **AND** a smaller visual glyph is centered inside the expanded hit area rather than being
  enlarged itself

#### Scenario: No hover-only facts
- **WHEN** a fact needed to understand a surface's current state is exposed via `:hover` on
  desktop
- **THEN** the same fact is also reachable without hover — visible, tap-revealed, or in the base
  layout — on tablet and phone

### Requirement: Count-Bucket Truth

Every count strip (activity stripes, daily bars, connector sparklines and histograms) SHALL place each bucket by its bucket-start instant, never by array position. A bucket that no successful source read reported SHALL render as not reported, distinct in shape from a measured zero, and SHALL be left out of the strip's totals and peak. A positional series on the wire SHALL declare the bucket start of each slot (the connector roster's `hourly_bucket_starts`) so the client can key it by time. A failed source read SHALL report no buckets, and no total, rather than a row of zeros. Frontend source SHALL NOT build a chart series from a zero-filled array; the `count-bucket/no-zero-fill` lint rule enforces this, and a genuine non-chart numeric table takes a line-level disable with a reason.

ID: REQ-dashboard-design-language-007
Source: bu-s11n0s.5.1 (JARVIS pursuit run 16, slice S3)
Scope: v1-mandatory

#### Scenario: Activity stripe keys hours by start

- **WHEN** the hourly-activity response holds buckets for three hours, in any order and with any `hour_index`
- **THEN** the 24h activity stripe SHALL draw each at the slot of its `hour_start`
- **AND** the other 21 slots SHALL render as not reported, and the stripe's accessible label SHALL name them

#### Scenario: A failed board stripe is unreported

- **WHEN** a butler's hourly-activity query fails while the fleet board is built
- **THEN** that row's `hourly_buckets` SHALL be empty and its `hourly_total` null
- **AND** the overview stripe SHALL render 24 not-reported slots, not 24 zero cells

#### Scenario: A failed roster count read is unreported

- **WHEN** the connector summaries' hourly count query fails
- **THEN** every connector's `hourly_events` and `hourly_filtered_events` SHALL be empty and `today.messages_ingested` null
- **AND** each roster sparkline SHALL read "not reported" and the 24h event figures SHALL show a dash, not 0

#### Scenario: Zero-filled chart arrays are rejected

- **WHEN** frontend source outside a test builds an array with `.fill(0)` or `Array.from({ length }, () => 0)`
- **THEN** lint SHALL fail with a message pointing at `buildBucketSeries`

### Requirement: Dispatch Surface Primitives

Dashboard surfaces SHALL use the semantic `Section` primitive as the default container. Section
uses semantic section markup, titles the region with the canonical Eyebrow treatment, and keeps
hierarchy in type and rules rather than card chrome. A quiet section with no active content SHALL
remove its chrome or render one calm serif-italic sentence, with no illustration or mock filler.

`Tile` SHALL be used only for a module in a dense status grid that can load or degrade
independently from its neighboring modules. A Tile exposes that module boundary without changing
the consumer's existing loading, error, empty, or retry semantics. Ordinary page composition and
single-surface content use Section.

The retired `ui/card` module SHALL have no production imports, re-export, compatibility alias, or
path shim. New code SHALL use Section or the narrow Tile role directly.

#### Scenario: Section is the default semantic surface

- **WHEN** a dashboard page composes an ordinary titled region
- **THEN** it uses Section with semantic section markup and an Eyebrow title
- **AND** the region has no elevated Card shell or nested Card chrome

#### Scenario: Quiet Section removes decoration

- **WHEN** a Section has no active content
- **THEN** it renders without chrome or as one calm serif-italic sentence
- **AND** it adds no illustration, mock content, or decorative filler

#### Scenario: Tile isolates dense-grid module state

- **WHEN** a dense status-grid module can load or degrade independently
- **THEN** it uses Tile and marks its own loading or degraded boundary
- **AND** a sibling module remains renderable when that Tile fails

#### Scenario: Card primitive is retired without an alias

- **WHEN** production frontend code imports or composes a dashboard container
- **THEN** it has no `ui/card` import or Card compatibility alias
- **AND** the canonical Section or narrow Tile primitive is used directly

#### Scenario: Operational state uses one semantic resolver

- **WHEN** a connector, Google Health account, or topology node renders operational state
- **THEN** its state mark uses StateDot, Sev, or `stateColorVar`, and operational state text uses `stateTextColorVar`
- **AND** both resolvers read the Operational state mappings in `VISUAL_TOKEN_ROLE_REGISTRY.state`
- **AND** degraded and error text resolve to the AA-safe `--amber-text` and `--red-text` tokens rather than the base fill tokens
- **AND** the consumer does not define a duplicate state-to-token map or a second visible status affordance

#### Scenario: Migrated state copy remains readable without repeating the mark

- **WHEN** a connector or Google Health surface renders identity, timing, health guidance, or recovery copy beside its state mark
- **THEN** supporting copy is neutral and clears normal-text AA contrast against its actual surface in both themes, including opacity
- **AND** the state mark remains present, with a meaningful accessible name
- **AND** independent authorization failures retain their own recovery actions and semantics

#### Scenario: Topology state is perceivable without hue

- **WHEN** a topology node renders a state border
- **THEN** the border pattern distinguishes the operational state without relying on hue
- **AND** the accessible node name includes identity and the effective state, preserving canonical tone precedence
- **AND** node labels gain no visible state words, and keyboard activation reaches the same destination as pointer activation
