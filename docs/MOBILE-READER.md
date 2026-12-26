# Chat: the conversation of a session as a page

Chat is the default mode of a session in the dashboard, on the phone and on the
desktop. Its internal name is `reader`. The other mode, Terminal, shows the
terminal itself.

## Why Chat does not draw the terminal

A terminal program draws its screen for one width. A phone shows approximately
45 columns, and the desktop shows 100 or more. One tmux window cannot have the
two widths at the same time. The transcript file (JSONL) has the source of the
conversation: markdown, tables, code. A page can wrap that source to any width.

The transcript does not have everything. Text that the agent writes now, a
permission question and a menu are only on the screen. The live panel shows them.

## Parts

| Part | Work |
|---|---|
| `lib/reader.py` | Reads one transcript, on this machine or on an agy host. |
| `handle_reader` in `lib/serve.py` | `GET /api/reader/<session>`. |
| `lib/web/reader.js` | The page: feed, live panel, search. |
| `lib/web/highlight.js` | The colours of code, diffs and file paths. |
| `lib/palette.py`, `lib/palette.json` | The colours of an open session, for the page and for the terminal. |
| `/ws/view/<session>` | Brings the screen rows and takes keys and text. |

## Which transcript

- Claude: the dashboard finds the record that Claude wrote for this pane, by pane
  ID. The record names the transcript. There is no search for the newest file. Two
  sessions in one folder thus cannot show the text of each other.
- agy: the state file of the pane names the conversation. The page reads `transcript_full.jsonl`:
  agy cuts each long text in `transcript.jsonl` to about 4 KB.
- No record: the answer is `no-transcript`, and the page shows the screen.

## Requests

| Query | Answer |
|---|---|
| none | The newest page: at most 100 units. |
| `said=1` (and `before`) | What the person wrote, newest first, 40 messages in a page. |
| `offset`, `src`, `st`, `wait` | What is new after `offset`. The server holds the request until the file grows, the status changes, or `wait` ends (maximum 25 s). |
| `before` (and `until`) | The older units that end at byte `before`. |
| `find` | The positions of a text in the whole file. |

Each unit has `at`, the byte offset of its line. `start` of a page is `before` of
the next older page. Thus no unit is lost between two pages.

`error` is `no-transcript`, `ended` or `unreachable`. The page keeps its text and
shows one line with the reason.

## The live panel

- Closed: the status rows of the agent (maximum 3).
- It opens when the session asks. The source is the state that the agent wrote,
  not the layout of the screen. For agy, an unanswered question in the transcript
  also opens it.
- It shows the real rows of the screen, without a parser. Do not add a parser: each
  release of an agent changes its screens.
- Its keys are 1, 2, 3, up, down, Enter and Esc.
  All other keys, and the commands, are in the panel over the message box
  (`docs/WEB-INPUT.md`). A command that opens a menu also opens the live panel.
- A tap opens or closes it at any time.
- A session without a conversation gets the panel at full height.

## Colours

- `lib/palette.json` is the only file with hex colours for an open session. The server writes
  it into the page as CSS variables (`--pal-red`, `--ansi-1`). To copy your own palette into
  it, use `python3 lib/palette.py <file>`. To use another file without a copy, set
  `CLANKER_PALETTE` for the dashboard. The next load of the page has the new colours.
- What the user wrote is bold blue (`--ansi-4`) in each session, as `agy` draws it. Chat: `.r-user` in `app.css`.
  Terminals and tiles: Claude Code draws the message white (231) on dark grey (236), and it uses these two
  colours together for nothing else. `isMine` in `utils.js` finds them for the text view, and `mineInBlue`
  changes the same colours in the bytes that go to xterm.js.
- Chat draws the text plain. `highlight.js` adds the colours when a unit is less than 700 px
  from the screen, in the time that the page has left between its frames. It reads each block one time.
- A colour is a range in a CSS highlight (`::highlight(c-red)`), not an element: the text keeps its
  nodes and the page does no layout. A unit that is far from the screen has no ranges. A browser
  without highlights gets `<span class="c-red">` with the same colours. The rows of a diff are elements.
- The colours do not change the size of a line. Do not give a token a bold font, an italic
  font or a padding.
- The vendored highlighter loads at the first code, not with the page.
- The language comes from the fence, from the file name or from the tool. Without them, only
  text that is certain (JSON, a diff, a script with `#!`) gets colours.
- agy: the call of a tool has the old and the new text, and its result has only a sentence. Both have the
  number of the step (`step`), and `joined()` in `reader.js` puts them together. An edit that failed shows no rows.
- A block of more than 20 000 characters stays plain.
- An Edit, a Write or a Bash command that changed a file shows the first 10 rows of the
  change. A tap shows the other rows (maximum 200).

## Rules

1. **Show every record or say that you do not.** The reader reads a line of any
   length to its end. It replaces a line above 8 MB with a note. Cut text has a
   mark with the two lengths.
2. **Only the person stops the follow mode.** New text, a resize and the phone
   keyboard keep the newest text visible. A scroll up stops it. The "newest" button
   starts it again.
3. **Text of a program is not text of the person.** Task notices, summaries, hook
   text and command output are one grey line each. A tap opens the line.
4. **A message is visible at once.** It has a mark until the transcript has it.
5. **Transcript text is not trusted.** Markdown goes through DOMPurify. Formulas and HTML: `docs/RICH-TEXT.md`. All other
   text goes into text nodes. The page uses no HTML of the highlighter, only the names of the parts.
6. **Chat has no write path of its own.** Text and keys use `/ws/view`.
7. **The page has a limit.** At the end of the feed it keeps at most 1500 units and
   loads older ones again when you scroll.

## Tests

- `tests/test_reader.py`: records, pages, notes, questions, search.
- `tests/test_serve_ws.py`: the requests, for this machine and for an agy host.
- `tests/test_highlight.py`: the languages, hostile text, the palette and its contrast.
- `tests/test_reader_js.py`: the page on a fake DOM. A fake DOM has no layout: do a
  check of the follow mode and of the panel in a real browser, at 390x844 and at
  1440x900.
