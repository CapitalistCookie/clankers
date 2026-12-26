# Formulas and HTML in Chat and in the terminals

`lib/web/rich.js` draws the LaTeX and the HTML of what a session writes. It does this in Chat, in the terminal
(desktop: xterm.js, phone: the text view), in the tiles, and in the screen panel of Chat. It is the same for
Claude Code sessions and for agy sessions.

## What loads, and when

| File | Size (brotli) | When |
| --- | --- | --- |
| `/app/rich.js` | 12 KB | Chat opens, or a row of a terminal looks raw (`RAW` in `utils.js`) |
| `/vendor/katex.min.js`, `.css` | 66 KB | the first message with a formula |
| `KaTeX_*.woff2` | 4 to 28 KB each | the browser loads only the fonts that a formula uses |
| `julia-mono-symbols`, `-math`, `-more` | 19, 60, 178 KB | the first character that JetBrains Mono does not have |

The first page asks for none of these files. If one does not load, the text stays as it is.

## Which text is a formula

`split(text)` takes the formulas out of the markdown before `marked` reads it. Thus `_`, `*`, `|` and `\{` in a
formula are safe. It finds `$..$`, `$$..$$`, `\(..\)`, `\[..\]`, `\begin{..}` and ```` ```math ````.
Code is never a formula. A price (`$5 and $6`) and a shell variable (`$HOME`) are not formulas (`looks`).

HTML goes through DOMPurify. A tag that HTML does not have, for example `<session>`, stays as text.

## The terminals

A terminal has only characters. The transcript of the session (`/api/reader/SESSION`) tells which of them are a
formula and what the source is. A row changes only when its characters agree with the transcript. Thus a
listing with `$PATH` or `<b>` does not change.

1. `pieces(texts)` makes the list of what to look for in the newest 80 messages.
2. `plan(rows, known, width)` finds it on the screen. `norm` removes from the two sides what Claude Code and a
   line break change (spaces, `\`, `*`, `_`, `` ` ``).
3. The text view changes the row itself. xterm.js draws on a canvas, so the changed row lies over it. This row
   goes away when text is selected, and a copy from there is what the program wrote.

| On the screen | Result |
| --- | --- |
| Claude Code: raw LaTeX, HTML tags, `~~`, `[ ]`, `[!NOTE]`, `---` | the formula or the format, in its place |
| agy: a formula in rows of characters (`∑`, `⎛ ⎞`) | the formula (the letters and digits agree for 90 % or more) |
| agy: a formula in a line, changed to other characters | the formula, found by the text on its two sides |
| a table that is wider than the page (phone, tiles) | a table of the page; it scrolls to the side |

If a row looks raw and the transcript does not have it yet, the page asks again: after 3 s, then at longer
intervals, a maximum of 6 times for the same rows.

A copy of a formula from Chat or from the text view gives its LaTeX source.

## Fonts

JetBrains Mono has no Greek letters, box lines or parts of large brackets. Each device used a different font for
them, and the columns moved. JuliaMono has all of them, and each is exactly one cell wide (0.6 em).

## Not drawn

Footnotes and Mermaid diagrams: no message of the last 20 days had one.

## Tests

`tests/test_rich_js.py` uses KaTeX, and screens of Claude Code 2.1.354 in `tests/fixtures/rich/`.
After a change, look at Chat, the terminal and the tiles in a browser, at the size of a phone and of a desktop.
