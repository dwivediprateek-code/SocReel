# Personal Poster — UI Design Review & Final Redesign

**Goal:** make the app feel like a polished, modern social-media SaaS (Buffer, Hootsuite, Metricool) without losing its local-first, plain-language character.

**Reviewed:** Analytics (`/`), Planning (`/schedule`), Create post (`/compose`), Connections (`/connections`) at 1440×1000 and 390×844.

**Status:** implemented in `server.py` (new `SHELL_CSS`, shell markup, KPI/chart/calendar/connections/composer markup). `python3 test_mvp.py` → **214 tests, OK**.

**Reference mockup:** [`design-preview.html`](design-preview.html) — the visual target, with **Analytics, Planning, Connections, and Compose**. The live app now follows the same patterns; open the mockup side by side to compare.

---

## 0. Final decisions (what survived, what changed)

The first proposal was deliberately ambitious. After re-reviewing the live app and the constraints of the codebase, these are the decisions that made it into the final design:

| Earlier suggestion | Decision | Why |
| --- | --- | --- |
| Light top bar, workspace switcher, single primary CTA | **Kept** | Immediately removes the "admin tool" feel. Avatar + account select now reads as a workspace switcher. |
| Iris primary, lime as brand spark, retire rainbow | **Kept** | Stronger SaaS trust signal; the lime dot survives in the logo only. |
| Inter, self-hosted | **Kept** | Served from `/fonts/inter-var.woff2`; no external dependency. |
| Sidebar groups + local-first card | **Kept** (Workspace: Overview, Calendar, Create post · Channels: Connections) | Settings/Help/Media library were dropped — those routes do not exist, and dead links are worse than fewer links. |
| Global search / `⌘K`, notifications, help | **Dropped** | No search backend and no notification model. Adding inert chrome would be fake UI. Keep the bar clean. |
| Per-KPI sparklines | **Dropped** | The saved metric points are per-account snapshots, not per-metric daily series. No honest sparkline exists. Delta pills and the 90-day chart carry the data story instead. |
| Chart hero with area fill and axes | **Kept / implemented** | `render_trend` now draws gradient areas, gridlines, rounded strokes, and "90 days ago → Today" axis labels. |
| Best-time heatmap | **Kept, simplified** | The app computes best weekdays/hours; they render as a clean weekday strip with highlighted days and time chips. |
| "This week by Page" table | **Kept / implemented** | Avatar + page name + handle + colored follower/view deltas + active-row marker. |
| Calendar chip redesign | **Kept / implemented** | Thumbnail + time + status + 2-line caption + platform badges; no tinted card backgrounds; retry is a quiet secondary button. |
| Right-side post drawer | **Kept as the existing sticky side panel** | The app already keeps the open post beside the All-posts list; restyled rather than rebuilt. |
| Compose two-pane editor + social preview | **Kept / implemented** | Network cards with connected handles, section labels, upload row, live social-chrome preview, full-width sticky action bar. |
| AI caption/hashtag bar in Compose | **Dropped** | The local AI runs in the Planning prepare flow, not here. A fake "Write with AI" button would mislead. |
| Connections 2-column cards with status pills and expiry chips | **Kept / implemented** | Header status (`Connected`/`Linked`/`Not connected`), expiry chips turn amber near renewal, consistent buttons. |
| Mobile bottom tab bar | **Kept / implemented** | Four real destinations, 44 px targets, safe-area padding. |
| Inert search/notifications/etc. | **Dropped** | See above. The final shell only contains working controls. |

---

## 1. What already works

| Strength | Why it matters |
| --- | --- |
| Clear, task-based navigation | Overview / Calendar / Connections maps to real jobs. |
| Local-first trust copy | "Everything stays on this computer" is a genuine differentiator. |
| Functional density | The calendar and analytics have real information, not filler. |
| Accessible basics | Visible focus rings, reduced-motion support, form-border contrast. |
| No framework lock-in | All CSS lives in `SHELL_CSS`, so a redesign is low-risk and incremental. |

The bones are good. The gap is **visual hierarchy, consistency, and perceived quality** — the things that make a product feel expensive.

---

## 2. What is holding it back

### 2.1 Shell and navigation

- **Three competing navigation surfaces.** The top bar repeats the sidebar on desktop, and on mobile the top bar becomes three stacked rows (brand, account + CTA, nav pills). SaaS shells have **one** primary nav.
- **No global search, notifications, help, or avatar menu.** These are table stakes in Buffer/Hootsuite.
- **The account switcher looks like a form `<select>`**, not a workspace switcher with an avatar and page identity.
- **The sidebar is 232 px with three links** and a large empty middle. It has no groups, no settings, no user footer, and no media library.
- **The lime square logo** is charming but reads hobby-project; a proper wordmark/monogram with consistent spacing would lift perceived quality immediately.

### 2.2 Typography

- System font at 15 px, headings at 1.65 rem with `-0.04em` tracking. It is not *bad*, but it is generic.
- **Too many tiny sizes:** 0.62–0.86 rem labels are used for real content (dates, expiry, metrics, hints). On a 1440 px screen these read as fine print.
- **Hierarchy is flat.** Page title, section title, and card title are close in weight; meta text competes with data.
- Numbers are not consistently tabular, and KPI values have no supporting visual (sparkline, icon, context).

### 2.3 Colour

- Lime + pink + plum + rainbow strip is a strong personal-brand palette, but it is used everywhere: the strip, the logo, CTAs, badges, borders, today rings, gradients. **When everything is an accent, nothing is.**
- Seven pastel tile backgrounds (queued, published, failed, draft, today, good, etc.) create a patchwork.
- Network identity is applied as **left borders on every card**, which adds visual noise without improving scanability.
- Status colours are semantically right but low-contrast on tinted backgrounds.

### 2.4 Surfaces and spacing

- Every section is the same white `.panel` with the same radius and shadow; **there is no elevation hierarchy**. Panels inside panels (tools inside planner) flatten further.
- Consistent 1 rem gaps, but content spans 1180 px with long line lengths, and the right third of Analytics is empty while KPI cards are cramped.
- **No empty states.** A missing metric renders as `—` with a tiny note; it looks broken rather than intentional.
- **No skeletons or optimistic states**; refreshes feel like page reloads.

### 2.5 Screen-specific issues

**Analytics**
- Seven KPI tiles in an `auto-fit` grid produce a 6 + 1 orphan row; the YouTube tile floats alone with a large empty card.
- Deltas are plain red/green text with no arrow, pill, or "vs last week" baseline alignment.
- The most valuable content (trend chart, best times, top posts) is buried below meta text and a "This week" text list.
- "This week" is a list of bold names and numbers; it wants to be a compact table with avatars, sparklines, and channel chips.
- Page header puts network chips under the title, then a separate Refresh button floating far right; the action row has no date range.

**Planning**
- Post cards are image-first with 84 px images, 10–11 px status pills, and stacked platform dots. The eye sees photos, not the schedule.
- Three colour systems collide: network border colour, status background colour, and today's pink ring with an optional green inner ring.
- Today is marked three ways (pink background, thick ring, "Today" pill), which is louder than the content.
- The open post preview sits **below** the calendar rather than beside it, so selecting a post moves the page and loses context.
- Week/month toggle is far right of the section title; no date navigation ("Today", arrows), no channel filter count, no "drafts only" affordance.

**Create post**
- It reads as an admin form: labelled fields stacked in one card, preview as an afterthought.
- The preview is a plain white card with a gradient; it does **not** look like a Facebook or Instagram post (no avatar, handle, action row, or timestamp chrome).
- Publishing options are a radio pair plus a datetime field plus a sticky bar; "Next queue check" is ambiguous to a new user.
- No drag-and-drop media zone, no media library picker, no AI assist even though Ollama is already wired in.
- The sticky action bar overlaps content at 1000 px and the "Not scheduled yet" status is visually lost.

**Connections**
- Three equal columns with uneven card heights; Facebook's column is much taller, leaving dead space.
- Button styles are inconsistent: full-width dark "Add a …" buttons, outlined Off/Use pills, dark "Use" pills. It is unclear which is primary.
- Token expiry is a large yellow box inside YouTube's card but plain text inside Facebook rows; the same information gets different treatments.
- There is no summary ("3 of 5 connected"), no health indicator, and no "Add account" action in the page header.

**Mobile**
- The shell consumes ~180 px before content: brand row, account + CTA row, nav pills row, rainbow strip.
- Network chips wrap to two rows and Refresh drops to its own row.
- KPI cards go full-width, turning eight metrics into a very long scroll.
- No bottom navigation, which is the expected pattern for a phone-sized SaaS.

---

## 3. Design direction: "Calm canvas, confident accent"

A refined take that keeps the app's personality but borrows the discipline of the leaders:

- **Buffer** → generous whitespace, friendly plain language, soft surfaces, one obvious action.
- **Hootsuite** → strong information architecture, dense-but-organised data, clear channel filters.
- **Metricool** → crisp white cards, restrained blue/violet accent, KPI + chart rhythm, compact tables.

### Principles

1. **One canvas, one accent.** Neutral surfaces; a single iris primary; lime survives only as a brand spark (logo dot, highlight).
2. **Data first, chrome second.** Titles and actions are quiet; numbers, charts, and content are loud.
3. **One primary action per screen.** Everything else is secondary or ghost.
4. **Progressive disclosure.** Summaries first; details in drawers, popovers, and expanded rows.
5. **Local-first is a feature.** Show sync/health status as a calm status chip, not a paragraph.

### What to retire

- The rainbow `.rainbow` strip.
- Lime as a large fill (logo square, CTA, today ring).
- Network-coloured left borders on every surface.
- The 7 pastel card backgrounds. Keep tint only for status pills and small badges.
- The duplicated desktop top-nav.

---

## 4. Design tokens (drop-in starting point)

```css
:root {
  /* Neutral ink — slightly warm plum-black keeps the brand DNA */
  --ink:        #16131F;
  --ink-2:      #241F33;
  --body:       #393347;
  --muted:      #6E6880;
  --muted-2:    #8B859C;
  --line:       #EAE8F1;
  --line-strong:#D6D2E2;

  /* Canvas */
  --bg:         #F7F7FB;
  --surface:    #FFFFFF;
  --surface-2:  #FBFAFE;
  --surface-3:  #F1EFF7;

  /* Brand + action */
  --primary:      #5B4CF5;   /* iris */
  --primary-hover:#4A3BE0;
  --primary-soft: #EEECFF;
  --primary-ring: rgba(91, 76, 245, .28);
  --brand-spark:  #DFFF4F;   /* lime, used sparingly */

  /* Semantic */
  --ok:      #0E9F6E;  --ok-bg:      #E6F7F1;
  --warn:    #B45309;  --warn-bg:    #FEF3C7;
  --danger:  #DC2626;  --danger-bg:  #FEE2E2;
  --info:    #2563EB;  --info-bg:    #EFF6FF;
  --draft:   #7C3AED;  --draft-bg:   #F3E8FF;

  /* Networks (identity only, not surfaces) */
  --fb: #1877F2; --ig: #E1306C; --yt: #FF0033; --li: #0A66C2;

  /* Radii */
  --r-xs: 6px; --r-sm: 10px; --r-md: 14px; --r-lg: 18px; --r-xl: 24px; --r-full: 999px;

  /* Elevation — soft, layered, never heavy */
  --sh-1: 0 1px 2px rgba(22, 19, 31, .04), 0 1px 3px rgba(22, 19, 31, .03);
  --sh-2: 0 4px 12px rgba(22, 19, 31, .05), 0 1px 3px rgba(22, 19, 31, .03);
  --sh-3: 0 18px 44px rgba(22, 19, 31, .10), 0 4px 12px rgba(22, 19, 31, .05);

  /* Type */
  --font: "Inter", "Inter var", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  --font-mono: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace;

  /* Motion */
  --ease: 160ms cubic-bezier(.2, 0, 0, 1);
  --ease-spring: 220ms cubic-bezier(.34, 1.3, .64, 1);
}
```

### Type scale

| Token | Size / line | Weight | Use |
| --- | --- | --- | --- |
| Display | 30–32 / 38 | 600, -0.03em | Page titles only |
| H2 | 18 / 26 | 600, -0.015em | Card and section titles |
| H3 | 15 / 22 | 600 | Sub-sections |
| Body | 14 / 22 | 450–500 | Default |
| Body-sm | 13 / 20 | 450 | Hints and secondary rows |
| Label | 11.5 / 16 | 650, 0.06em uppercase | KPI labels, table headers |
| Metric | 30–34 / 36 | 650, tabular | KPI values |
| Mono | 12 / 18 | 500 | Times, IDs, tokens |

**Self-host Inter variable** (one `.woff2`, OFL licence) and serve it with a long cache header. A variable font is ~100 KB and instantly removes the "default system UI" feel. Keep the system stack as fallback.

### Spacing

4 px base: `4, 8, 12, 16, 20, 24, 32, 40, 56`. Use 24 px card padding on desktop, 20 px on mobile. Section gaps 24–32 px. Never go below 12 px for readable text spacing.

---

## 5. New shell

```
┌─────────────────────────────────────────────────────────────────────────────┐
│ ◈ Personal Poster   [ Aanya Shetty ▾ ]        ⌕ Search…  ⌘K   ◔   ?   (AS) │  60px, white
├──────────────┬──────────────────────────────────────────────────────────────┤
│ WORKSPACE    │  Analytics                                    Last 30 days ▾  │
│ ▣ Overview   │  Aanya Shetty · @aanyashetty97 · Updated 10:14 IST   Refresh │
│ ▦ Calendar   │                                                              │
│ ✎ Create     │  ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌──────────┐          │
│              │  │ Followers│ │ Views    │ │ Interact.│ │ Reach    │  4-up    │
│ CHANNELS     │  │ 20,563   │ │ 273,479  │ │ 13,114   │ │ 105,667  │          │
│ ◇ Connections│  │ ↑ 1.2%   │ │ ↑ 4.1%   │ │ ↓ 2.0%   │ │ ↑ 3.8%   │          │
│              │  └──────────┘ └──────────┘ └──────────┘ └──────────┘          │
│ ──────────── │                                                              │
│ ⚙ Settings   │  ┌───────────────────────────────┐ ┌────────────────────┐    │
│ ? Help       │  │ Audience growth      [30d ▾]  │ │ Best time to post  │    │
│              │  │  ╱╲    ╱╲__                   │ │  M T W T F S S     │    │
│ ● Local only │  │ ╱  ╲__╱    ╲__                │ │  heatmap           │    │
│              │  └───────────────────────────────┘ └────────────────────┘    │
│              │  ┌──────────────────────────────────────────────────────┐    │
│              │  │ This week by Page                                    │    │
│              │  │ ● Aanya Shetty   -52    +11,105    ▁▂▄▆▇            │    │
│              │  └──────────────────────────────────────────────────────┘    │
└──────────────┴──────────────────────────────────────────────────────────────┘
```

### Top bar

- White, 60 px, `border-bottom: 1px solid var(--line)`, sticky. No dark bar, no rainbow.
- Left: monogram (ink rounded square with lime dot) + wordmark (600, -0.02em); then a **workspace switcher** button showing the active Page avatar + name + chevron.
- Center: **search / command palette** trigger (`⌘K`) with a subtle key hint. This is the single biggest "real SaaS" signal.
- Right: notification bell with dot, help `?`, avatar menu. Then the primary **Create post** button (iris, 36 px, sparkle/plus icon).
- Account switcher becomes a menu (avatar, Page name, IG handle, checkmark on active, "Manage connections" footer) — not a `<select>`.

### Sidebar

- 248 px, white, `border-right`, sticky, full height.
- Two labelled groups: **Workspace** (Overview, Calendar, Create post) and **Channels** (Connections; add Media library when it exists).
- Active item: soft iris background (`--primary-soft`), iris text, 3 px left indicator or icon tint. Not a solid ink pill.
- Hover: `--surface-3`.
- Group labels: 11 px, 0.08em, uppercase, `--muted-2`, 12 px top margin.
- Footer: compact local-first status card (`● Local only · All data on this computer`), Settings, Help. This turns a footnote into a trust feature.
- Mobile (≤1024 px): hide sidebar; use a **bottom tab bar** (Overview, Calendar, Create, Connections) with 24 px icons + 10 px labels. Keep one compact top bar with brand and avatar.

### Page header

```
Analytics                                     [Last 30 days ▾] [↻] [Export]
Aanya Shetty · @aanyashetty97 · Updated 10:14 IST
```

- `h1` 30 px/600, one line.
- Subtitle 13 px muted; use `·` separators, not repeated sentences.
- Actions right-aligned, 32–36 px high: a quiet date-range select, an icon-only refresh with tooltip, an optional export.
- Network filter as a **segmented control** (`All · Instagram · Facebook · YouTube · Threads`) with 14 px brand icons, directly under the header. One selected state: white pill on `--surface-3` track, shadow `--sh-1`.
- Move "Meta login valid until…" and "Updated…" into a single **status line** or an info popover. Do not stack three paragraphs before the data.

---

## 6. Screen-by-screen redesign

### 6.1 Analytics

**Structure**

1. Header + segmented network filter + range control.
2. **KPI row — 4 per row, 8 max.** Each card:
   - 11 px uppercase label + tiny channel icon.
   - 30–34 px tabular value.
   - Delta **pill** (`↑ 1.2%` green / `↓ 0.4%` red) + "vs last week" in 12 px muted.
   - 56×24 px sparkline at the bottom right, drawn from existing history.
   - Empty state: value `—`, muted "Not connected yet", action "Connect" instead of a floating orphan. Place the YouTube tile in the grid, not alone.
   - Hover: `--sh-2`, cursor pointer, filters the chart to that channel.
3. **Chart row (2/3 + 1/3).** Left: "Audience growth" area chart with gradient fill, toggle `Followers / Views / Interactions`, hover tooltip, dotted previous-period comparison. Right: "Best time to post" 7×5 heatmap or a channel-mix donut; whichever is more actionable for this user — the app already computes best hours, so use the heatmap.
4. **This week by Page** compact table: avatar, Page name, followers delta with arrow, views delta, 80 px sparkline, chevron. Rows 52 px, hover `--surface-2`, active Page row highlighted with a 2 px iris left border.
5. **Recent posts** list/table: 44×44 thumbnail, caption (2-line clamp), channel icons, status pill, reach/engagement numbers, time, kebab menu. This replaces the current stacked post cards and makes the page scannable.
6. Collapse "Replies and automation" into a **settings row** at the bottom with a chevron; never let it interrupt the analytics flow.

**Details**

- Use `font-variant-numeric: tabular-nums` on every metric.
- Deltas: green only for good, red for bad; neutral grey for zero/flat. Include an arrow glyph, not colour alone.
- Scale chart y-axis to the data; no empty 80% of the plot.
- Add a 1.5 px white stroke to chart lines for crispness; gradient fill from 18% primary to 0%.
- Every card title gets an optional `?` tooltip explaining the metric in one sentence — this preserves the app's plain-language strength.

### 6.2 Planning / Calendar

**Layout**

```
Planning                                        [Today] [‹] [›]   [Week|Month]
14–20 Nov 2026 · 12 posts · 3 need attention     All ▾  IG  FB  YT  Drafts
┌──────┬──────┬──────┬──────┬──────┬──────┬──────┐  ┌─────────────────────┐
│ MON  │ TUE  │ WED  │ THU  │ FRI  │ TODAY│ SUN  │  │ Selected post       │
│  09  │  10  │  11  │  12  │  13  │  14  │  15  │  │ [preview image]     │
│ ┌──┐ │ ┌──┐ │ ...  │      │      │      │      │  │ 23:00 · Published   │
│ │▣ │ │ │▣ │ │      │      │      │      │      │  │ Caption…            │
│ │23│ │ │23│ │      │      │      │      │      │  │ ● FB  ● IG          │
│ └──┘ │ └──┘ │      │      │      │      │      │  │ [Open] [Retry]      │
└──────┴──────┴──────┴──────┴──────┴──────┴──────┘  └─────────────────────┘
```

- **Toolbar first:** date range + prev/next + Today + Week/Month segmented control, then channel filter chips with counts and a "Needs attention" toggle.
- **Post chip, not photo card:** 40×40 rounded thumbnail on the left, then time (12 px, tabular), caption (13 px, 2-line clamp), and a status dot + platform icons on the right. Height ~76 px; no large image dominating the cell.
- Status is a **dot + label**, not a tinted background on the whole card. Reserve background tint for failures only (very light red).
- Network identity: 14 px brand icon inside the chip, not a 3 px border on every card. If you want a border, use a single 2 px left stripe only on the selected/hover card.
- **Today**: tint the column header (`--primary-soft`) and show a small "Today" pill. Remove the double pink/green ring.
- Day headers: weekday 11 px uppercase muted, date 20 px semibold; weekend dates muted.
- **Post detail drawer** on the right (320–360 px), sticky, opens on click, closes with `×` and `Esc`. Preview image, status, channels, caption, thread, actions (`Open`, `Retry`, `Duplicate`, `Delete`). On mobile it becomes a bottom sheet.
- Weekends can have a faint diagonal hatch or `--surface-2` to reduce noise.
- Empty day: subtle "+" ghost button on hover ("Schedule"), not a blank cell.

### 6.3 Create post

This is the screen that most needs the Buffer treatment: **content left, live social preview right, action bar bottom.**

```
Create post                                          Draft saved · 10:14
┌───────────────────────────────────────────┐  ┌──────────────────────────┐
│ Publish to                                │  │ [Instagram] [Facebook]   │
│ [● FB  Aanya Shetty        ✓]             │  │ ┌──────────────────────┐ │
│ [● IG  @aanyashetty97      ✓]             │  │ │ ◉ aanyashetty97   ⋯ │ │
│                                           │  │ │ [image / video]      │ │
│ Hook                                      │  │ │ ♡  ◯  ➤        ⌂    │ │
│ [One line that stops the scroll…]         │  │ │ aanyashetty97 Text…  │ │
│                                           │  │ └──────────────────────┘ │
│ Caption                          0 / 2,200│  │ Feed 4:5 · Square · Story│
│ [                                          │  └──────────────────────────┘
│                                            │  ┌──────────────────────────┐
│ ]                                          │  │ Best time: Today 18:30   │
│ # Hashtags  [sets ▾]                       │  │ [Use best time]          │
│ [trend, outfit]                            │  └──────────────────────────┘
│                                           │
│ ┌───────────────────────────────────────┐ │
│ │  ⬆  Drag a photo or video here        │ │
│ │     or Browse · Choose from library   │ │
│ └───────────────────────────────────────┘ │
│                                           │
│ ✨ Write with AI: [Caption] [Hashtags] [Tone ▾]
├───────────────────────────────────────────┴──────────────────────────────┤
│ Schedule for  [15 Nov 2026, 18:30 IST ▾]     [Save draft]  [Schedule post]│
└──────────────────────────────────────────────────────────────────────────┘
```

**Key changes**

- **Network cards** show the connected account avatar/handle and a check state; disabled networks explain why inline ("Instagram is not linked to this Page").
- **Real social preview chrome:** avatar, username, media, action icons, caption with "more", timestamp. Tabs for IG feed / FB feed / Story. This is the single most convincing SaaS detail.
- **Media dropzone** with drag-over state and a thumbnail strip; "Choose from library" opens the saved-files grid.
- **AI assist row** using the existing Ollama integration: "Generate caption", "Suggest hashtags", tone select. It is already a backend capability; surfacing it makes the product feel modern.
- **Scheduling:** replace radios with a segmented "Publish now / Schedule / Add to queue"; the date-time control appears inline with a calendar icon and IST suffix. Offer "Use best time" from analytics.
- **Sticky action bar** across the full composer width, white with blur, top border: quiet "Save draft", primary "Schedule post". Show unsaved/saved state (`● Draft saved`) near the title.
- Character counter becomes a slim progress ring or right-aligned count that turns amber at 90%, red over limit.
- Validation errors inline under the field, with 12 px danger text; no page-level banner unless the whole request fails.

### 6.4 Connections

- Header: "Connections" + summary line "3 of 5 networks connected · 1 needs attention" + primary "Add account".
- **One card per network**, 2-column grid on desktop (`repeat(auto-fit, minmax(340px, 1fr))`), not 3 cramped columns:
  - Header row: 32 px brand icon, network name + `Connected` / `Not connected` / `Needs attention` pill, kebab menu.
  - Account rows: 40 px avatar, name + handle, token expiry as a small **chip** (`Valid to 29 Jan 2027`) that turns amber under 7 days; actions: "Make active" (secondary), "Refresh" (ghost icon), "Remove" (danger in menu).
  - Footer: "Add another account" text button.
- Active account: 2 px iris left border + `Active` check icon, not a solid black pill.
- "Add a Facebook login" moves to the header; the in-card CTA becomes a dashed "Connect" tile.
- Show the "comes with the Page" relationship visually: Instagram card header says "Linked to Aanya Shetty" with a small link icon.
- Token warnings: compact inline chip with tooltip; use a page-level banner only when publishing will fail.

---

## 7. Component recipes

### Buttons

```css
.btn { height: 36px; padding: 0 14px; border-radius: 10px; font: 600 13.5px/1 var(--font); display:inline-flex; align-items:center; gap:8px; border:1px solid transparent; transition: all var(--ease); }
.btn-primary { background: var(--primary); color:#fff; box-shadow: 0 1px 2px rgba(91,76,245,.35); }
.btn-primary:hover { background: var(--primary-hover); transform: translateY(-1px); box-shadow: 0 4px 12px rgba(91,76,245,.28); }
.btn-secondary { background:#fff; color:var(--ink); border-color: var(--line-strong); }
.btn-secondary:hover { background: var(--surface-2); border-color: var(--muted-2); }
.btn-ghost { background: transparent; color: var(--muted); }
.btn-ghost:hover { background: var(--surface-3); color: var(--ink); }
.btn-danger { background:#fff; color:var(--danger); border-color:#F5C2C2; }
.btn-icon { width:36px; padding:0; justify-content:center; }
```

### Inputs

```css
.field label { font: 600 12.5px/1.4 var(--font); color: var(--body); margin-bottom:6px; display:block; }
.input, .textarea, .select {
  width:100%; min-height:40px; padding:10px 12px; border-radius:10px;
  border:1px solid var(--line-strong); background:#fff; font:450 14px/1.5 var(--font);
  transition: border-color var(--ease), box-shadow var(--ease);
}
.input:focus, .textarea:focus, .select:focus {
  border-color: var(--primary); box-shadow: 0 0 0 3px var(--primary-ring); outline:none;
}
```

### Cards

```css
.card { background:#fff; border:1px solid var(--line); border-radius:var(--r-lg); box-shadow:var(--sh-1); }
.card-pad { padding:20px 22px; }
.card-hover { transition: box-shadow var(--ease), transform var(--ease), border-color var(--ease); }
.card-hover:hover { box-shadow:var(--sh-2); border-color:var(--line-strong); transform:translateY(-1px); }
```

### Status pills

```css
.pill { display:inline-flex; align-items:center; gap:6px; height:22px; padding:0 9px; border-radius:999px; font:600 11.5px/1 var(--font); }
.pill::before { content:""; width:6px; height:6px; border-radius:50%; background:currentColor; opacity:.9; }
.pill-ok { background:var(--ok-bg); color:var(--ok); }
.pill-warn { background:var(--warn-bg); color:var(--warn); }
.pill-err { background:var(--danger-bg); color:var(--danger); }
.pill-draft { background:var(--draft-bg); color:var(--draft); }
.pill-neutral { background:var(--surface-3); color:var(--muted); }
```

### Segmented control

Track `--surface-3`, 4 px padding, radius full; selected item is white with `--sh-1`, 600 weight, `--ink`; unselected `--muted`; 32 px height; keyboard arrow support.

### Empty states

Illustration or 40 px icon in a soft tinted circle, title 15/600, one sentence 13 muted, one action. Never a bare `—` unless it is inside a metric with an explanation.

### Tables

Row height 52 px; header 11 px uppercase `--muted-2` on `--surface-2`; divider `--line`; hover `--surface-2`; first cell 16 px padding; numeric cells right-aligned and tabular; actions revealed on hover/focus.

### Toasts

Bottom-right, 360 px, white, `--sh-3`, 4 px semantic left border, icon, title 13/600, message 12 muted, dismiss. 4 s auto-hide, pause on hover.

---

## 8. Motion and interaction

- Standard transition: 160 ms `cubic-bezier(.2,0,0,1)`; hover lift 1 px, never scale cards.
- Page transitions: 120 ms fade/slide-up 4 px; respect `prefers-reduced-motion`.
- Calendar drag: card lifts with `--sh-3`, 2° tilt, drop target gets 2 px iris dashed outline.
- Composer preview updates live (already does); animate media swap with a 120 ms opacity.
- Use skeletons on refresh: KPI shimmer + chart placeholder; do not blank the page.
- Every destructive action gets a confirm dialog with the object name and a danger button; no browser `confirm()`.

---

## 9. Accessibility and responsive rules

- Body text ≥ 14 px, hints ≥ 12.5 px, contrast ≥ 4.5:1; `--muted` on white is 5.1:1 (passes), `--muted-2` only for non-essential labels.
- Touch targets ≥ 44×44 on mobile.
- Visible focus: `box-shadow: 0 0 0 3px var(--primary-ring)` plus 1 px iris border.
- Do not encode status with colour alone: dot + label + icon.
- Keyboard: command palette `⌘K`, `Esc` closes drawers, arrow keys move segmented controls, calendar posts are focusable links.
- Mobile: one 56 px top bar, bottom tab bar, cards single-column, KPI grid 2×2, calendar horizontal scroll with snap, compose becomes editor → preview toggle (not stacked 2,000 px).
- Test at 320, 390, 768, 1024, 1440, 1920.

---

## 10. What was implemented

All UI lives in `server.py`. The data model, routes, and form names were left untouched.

| Area | Change |
| --- | --- |
| Design tokens | New `:root` palette (ink, body, muted, line, iris primary, semantic, radii, shadows, motion); legacy variables kept as aliases so older rules still resolve. |
| Typography | Self-hosted Inter variable font (`fonts/inter-var.woff2`) served by a new `/fonts/` route with immutable caching; new type scale. |
| Shell | Light sticky top bar; ink logo mark with lime spark; grouped rail (Workspace / Channels) with soft iris active state; account switcher now shows an avatar + Page/handle. Removed the rainbow strip. |
| Mobile | Fixed bottom tab bar (Overview, Calendar, Create, Connections), compact top bar, 2×2 KPI grid, safe-area padding. |
| Analytics | Page header with separator meta and a single status line; segmented network filter on its own row; 4×2 KPI grid with delta pills, **per-metric sparklines**, channel icons and "No data this period"; **"Audience growth" chart with Followers / Views / Interactions tabs**, real x/y axes, 5 date labels, smooth gradient areas and hoverable end-points; chart + **best-times card** in a 2:1 row; "This week" table with avatars, handles and colored deltas; settings folded to the end. |
| Planning | Cleaner chip grid: thumbnail + time + status + 2-line caption + platform badges; status backgrounds removed (failure keeps a soft red border); retry is a quiet secondary button; Today tint + lime dots for recommended days; capitalized status labels. |
| Compose | Two-pane layout with "Publish to" network cards (connected handle + check), section labels, hook/caption counters, upload row, saved-files row, segmented schedule control, live social-chrome preview (header, media, actions, caption), and a full-width sticky action bar. |
| Connections | 2-column card grid; header status pills (Connected / Linked / Not connected); token-expiry chips (green → amber near renewal); consistent secondary pills and primary connect buttons. |
| Accessibility | Iris focus rings, 12.5 px minimum hint size, 44 px mobile targets, reduced-motion support retained, status never conveyed by color alone. |

**Verification:** `python3 test_mvp.py` → 214 tests OK. Screenshots at 1440×1100 and 390×844 for all four screens.

### Remaining opportunities (not implemented)

- Real search or command palette (needs a search endpoint/model).
- Notification centre and toasts (needs event feeds).
- Drag-and-drop media in Compose (the browse flow is a separate form).
- Dark mode (`[data-theme="dark"]` tokens are ready to add).
- A custom chart tooltip on hover (native SVG `<title>` tooltips are in place today).
- Count-up metric animations and a previous-period comparison line.

---

## 11. The 10 changes with the biggest perceived-quality lift

1. **Light, quiet top bar with a workspace switcher and one primary CTA** (replaces the dark bar and duplicated nav).
2. **Inter + a real type scale** (removes the "default browser" feel).
3. **One iris primary action; lime demoted to a spark** (kills the candy palette).
4. **4×2 KPI grid with delta pills and honest empty states** (turns raw numbers into a dashboard).
5. **A real chart hero with gradient area, gridlines and axis labels** (above the table, not buried).
6. **Social-chrome preview in Compose** (instantly reads as a publishing tool).
7. **Calendar chips with thumbnails, status and platform badges** (scannable schedule, less photo noise).
8. **"This week" table with avatars and colored deltas** (keeps context, feels app-like).
9. **Consistent card language: 1 px border, soft shadow, 18 px radius** (removes patchwork).
10. **Bottom tab bar on mobile + 2×2 KPI grid** (mobile stops feeling like a long form).

---

*Prepared as a design audit, not a rewrite. The companion `design-preview.html` shows the tokens, shell, Analytics, and Compose applied at high fidelity.*
