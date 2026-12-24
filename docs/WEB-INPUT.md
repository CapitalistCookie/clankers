# The message box, the keys and the commands of the web page

A session in the dashboard takes input from a person in three ways: a message from
the box, a key, and text typed straight into the terminal. Claude Code (cc) and
Antigravity (agy) sessions have the same functions.

## Parts

| Part | Work |
|---|---|
| `lib/promptbox.py` | Reads the prompt box of an agent on its screen, and takes a message back out of it. |
| `lib/webkeys.py` | The keys and commands that the page offers, and the filter for keys. |
| `/ws/view/<session>` in `lib/serve.py` | Takes the frames below. |
| `GET /api/actions/<session>` | The commands and keys of this session. |
| `GET /api/reader/<session>?said=1` | What the person wrote, newest first. `before` gives the page that is older. |
| `lib/web/keys.js` | The panel, the up arrow, the shortcuts, direct typing. |

## Frames from the page

| Frame | Effect |
|---|---|
| `{type: "message", data}` | The server types the text and presses Enter. `now: true`: the agent reads it at once, not after its work. |
| `{type: "key", data}` | One key, or a list of keys that go out in one piece (a chord, maximum 4). |
| `{type: "keys", data}` | Text, as typed. |
| `{type: "take", who, have, draft}` | Give back what is in the prompt or in the queue. `draft: true`: only what is in the prompt. |
| `{type: "cursor", on}` | Screen frames also give the position of the cursor. |

## The screen, to the page

The server sends a screen as `{type: "content", data}`. A page that asks for `?lines=1` gets
`d` in place of `data` when that is shorter: the new screen, made from the screen before it on
this connection. In `d`, a text is a new line, and `[first, n]` are `n` lines of the screen before,
from line `first`. `screen_delta` in `lib/serve.py` makes it and `screenOf` in `lib/web/utils.js`
reads it. The first screen of a connection is always `data`.

## The answers

Each frame with a `seq` gets one `ack`. The `ack` of `take` has `took`:

| `took.from` | Meaning |
|---|---|
| `queue` | `text` has all the messages that waited. The queue is empty. |
| `draft` | `text` was in the prompt. The prompt is empty. |
| `menu` | There is no prompt now. The page sends the arrow key. |
| `kept` | The text cannot be read in full. It stays in the terminal. `why` gives the reason. |
| `none` | There was nothing. The page shows the earlier messages. |

Text that a page took is not in the terminal any more. Thus the server keeps the
last text for 10 minutes. `who` is the page and `have` is the number of the last text
that it received. When `have` is too low, the server sends that text again.

## Rules

1. **A draft in the terminal is never a part of a message.** Esc puts a message that
   has no answer back into the prompt of Claude. Before 2026-12-24 the next message
   from the page became its end. For Claude, the server presses Ctrl+S first: Claude
   keeps the draft and restores it after the message. For agy, the server takes the
   draft out and puts it back.
2. **The queue of Claude comes from the transcript** (`queue-operation`, `popAll`), not
   from the screen. agy writes nothing about its queue, so its text comes from the
   screen. The page uses the text that it sent when the two are equal but for line
   ends.
3. **Claude gets a message in pieces of 300 characters.** Claude marks a larger piece as
   pasted text, which it can treat as text from another person.
4. **A maximum of 50 keys in one `send-keys`.** The agents drop a larger group.
5. **Keys go through `tmux send-keys`, not through the attached terminal.** The tmux
   prefix takes Ctrl+B from an attached terminal.
6. **On a touch keyboard, Enter is a new line.** Only the button of the page sends.
7. **A command that cannot be undone needs two actions.** The list puts it in the box
   (`ASK_FIRST`). Send runs it.

## The list of commands

- Claude: `claude -p` answers the control request `initialize` with the commands,
  models and skills of the folder. There is no model call. The time is 0.3 s to 0.9 s.
- agy: `lib/webkeys.py` has the built-in commands. One ssh call gets the models and the
  skills of the project and of the user.
- The server keeps an answer for 10 minutes for each folder and account.
- When there is no answer, the page has the built-in commands.

## When an agent has a new release

Do these steps on a private tmux server (`tmux -S <socket>`):

1. Put a draft, a long draft, and two waiting messages into the agent. Run
   `python3 lib/promptbox.py <target> <cc|agy>` for each. Compare the text.
2. Open a menu. The answer must be `menu`.
3. Compare the keys in `CC_KEYS` and `AGY_KEYS` with the help of the agent.
4. Update the version numbers at the top of the two modules.
