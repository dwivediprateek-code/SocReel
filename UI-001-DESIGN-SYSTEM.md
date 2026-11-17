# UI-001 — SocReel design system

**Status:** Implemented as a token layer, dark theme, and reusable component
classes. The existing light theme remains the default; the header toggle switches
to the dark premium theme and stores the choice in a cookie.

## Tokens

`SHELL_CSS` exposes one token set for colour, surfaces, status, radii, elevation,
font, and motion. The dark layer overrides the same names:

- `--bg`, `--card`, `--surface-2`, `--surface-3`
- `--ink`, `--body`, `--muted`, `--line`, `--line-strong`
- `--primary`, `--spark`, status colours
- `--r-*`, `--sh-*`, `--ease`, `--font`

`html[data-theme="dark"]` is applied from the `socreeel_theme` cookie. The header
toggle posts to `/settings/theme`, which sets an HttpOnly/Secure/SameSite cookie
and returns to the current page.

## Reusable classes

- `.ui-card` / `.ui-card-title`
- `.ui-button` / `.ui-button-primary`
- `.ui-badge`
- `.ui-empty`
- `.ui-loading` (with reduced-motion-safe spinner)
- `.ui-modal` / `.ui-modal-card`

Existing panels, forms, status pills, tables, and composer previews continue to
use the same token names, so both themes stay consistent.

## Accessibility

- Visible focus rings already exist and are preserved.
- Reduced-motion rules remain in force.
- Theme toggle has an explicit `aria-label`.
- Dark theme raises contrast for body text, controls, and status surfaces.
- `color-scheme` switches so native controls follow the theme.

## Limits

- Light remains the default until the owner reviews the dark rendering; set
  `SOCREEL_THEME=dark` in `.env` to make dark the default.
- No per-user theme preference beyond the browser cookie.
- The dark layer targets the main surfaces; older one-off widgets may need a
  second contrast pass.
- No component gallery route; the classes are documented here and used by the
  shell.
- No automated visual regression or axe run.

## Tests

- Dark cookie renders `data-theme="dark"` and the Light toggle.
- Default renders `data-theme="light"`.
- Theme POST sets the cookie and redirects.
- Dark tokens and reusable component classes are present.
