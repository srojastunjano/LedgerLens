# Layout

The page works at a laptop width and on a phone width, in the light and the dark setting of the browser: nothing overflows the window, the table keeps its `Delete` buttons visible, the columns shown fit the width and the confirmation dialog stays inside the window.

## Sub-features

- `lay-scroll` the page does not scroll sideways (width 1280 and 375).
- `lay-form` the ticker field, the exchange list and `Add company` stay inside the window.
- `lay-theme` the background follows the browser's light or dark setting.
- `lay-table` the table fits its box without sideways scrolling, and every `Delete` button is inside the box.
- `lay-columns` at 1280 px the columns are Ticker, Company, Documents, Still loading, Newest filing and the button column; at 375 px `Still loading` and `Newest filing` are hidden.
- `lay-dialog` the delete dialog fits in the window and keeps 16 px from both edges.

## How to get to it (user POV)

- Open `http://127.0.0.1:8082` on a laptop screen or a phone, with the system set to light or dark, and press `Delete` on a row.

## Driving it with web_check

Preconditions:

- SKILL.md Launch done, both doctors pass, and the run database has at least one company (after `add`; with 25 companies, after `limit`, the check covers all 25 buttons).
- No SEC request is made; the journey only opens the page and the dialog (it cancels it).

- **Four settings.** Run `wb --run <id> journey layout`. It opens the page in Chromium at width 1280 and 375 (height 900), each with the browser's color scheme `light` and `dark`, so tags `1280-light`, `1280-dark`, `375-light`, `375-dark`. Per tag: `PASS  <tag>: the table has rows`; `PASS  <tag>: no horizontal scroll of the page  [content <w> px, window <w> px]`; `PASS  <tag>: the form's fields and button are inside the window`; `PASS  <tag>: the background follows the light setting  [brightness <n>]` (the line says `light` or `dark`; mean brightness above 200 for light, below 60 for dark); `PASS  <tag>: the table does not scroll sideways in its box`; `PASS  <tag>: every Delete button is visible inside the table's box  [<n> of <n>]`; `PASS  <tag>: the columns shown fit the width  [[...]]`.
- **The dialog.** Per tag, it presses the `Delete` button of the first company in the list and checks `PASS  <tag>: the dialog fits in the window  [dialog <w>x<h> at <x>,<y> in <W>x<H>]` and `PASS  <tag>: the dialog keeps 16 px from both edges  [left <n> px, right <n> px]`, then presses `Cancel`. For example, at 1280 px the dialog was 440 px wide and centred; at 375 px it was 343 px wide with 16 px each side. Last per tag: `PASS  no unexpected console or page errors: <tag>`.
- **Proof.** `data/verify-evidence/<id>/web/layout/`: `page-<tag>` and `dialog-<tag>` pairs (`.txt` ARIA snapshot, `.png` full-page screenshot). Open the `.png` files and look: the checks are measurements, the screenshot shows what the person sees.

## Gotchas

- The journey needs the table to have rows; without a company it fails its precondition (`the run database has a company`).
- The column check expects six headers at width 600 and above, four below (`Ticker`, `Company`, `Documents`, empty); the 375 px layout hides `Still loading` and `Newest filing` by design.
- Widths other than 1280 and 375, heights, zoom, and browsers other than Chromium are not checked.
- Running the journey again adds a second set of numbered files to `layout/`; read the highest numbers for the latest run.
