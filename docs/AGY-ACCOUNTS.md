# agy accounts and devices

Status 2026-12-23: landed. It has no effect until a host in the registry has an `account` key (section 4). Tested on two
containers with a fake agy. Not tested with the real agy, on ARM, or on a Mac.

## 1. Risk

**CAUTION: A SWITCH BETWEEN TWO ACCOUNTS CAN CAUSE THE LOSS OF ACCESS TO ANTIGRAVITY.**

Users report suspensions after a manual switch between their own accounts in the official client
(https://discuss.ai.google.dev/t/214981, read 2026-12-20). The cause is not known. The Antigravity terms do not mention
one person with two accounts. A separate public address and separate conversations do not remove this risk.

Clanker does not change or hide what agy reports to Google.

## 2. Terms

| Term | Meaning |
|------|---------|
| Account | One agy login. The word for it is `g1`, `g2`, and so on. One host has one account. |
| Work machine | The host that has the projects. Commands run there. |
| Device | A host that has an account but no projects. It uses the files of a work machine. |
| Tunnel | The connection between a device and its work machine. It goes through the clanker box. |
| Handoff | A file that tells an account what the other account did. |

## 3. Commands

| Command | Result |
|---------|--------|
| `clanker new agy <project> g2` | Starts a session on account `g2`. |
| `clanker open <session> g2` | Asks, then moves the session to `g2`. A script must add `-y`. |
| `clanker open <session>` | Opens the session on its current account. |
| `clanker ls agy` | Shows each session, its account, and the quota of each account. |

The user always selects the account. Clanker never selects or changes an account.

## 4. Registry

```yaml
hosts:
  workbox: {address: 192.0.2.10, user: dev, agent: agy, account: g1}
  macvm:   {address: 192.0.2.20, user: dev, agent: agy, account: g2, works_on: workbox}
```

`works_on` makes a host a device. To add a device, add one entry and sign in to agy on that device.
If no host has an `account` key, clanker operates as before.

## 5. How a device operates

The device runs the real agy program, without changes, in a bubblewrap namespace (`scripts/agy-device.py`).

| Item | Location |
|------|----------|
| agy, its login, installation ID, settings, and conversations | Device |
| Connections from agy to Google | Device network |
| Project files, `/tmp`, and other data directories | Work machine (sshfs, same paths) |
| Shell commands, `git`, `rg`, `gh` | Work machine |
| Transcripts and notes (`brain/`) | Work machine |
| Host name that agy sees | Name of the work machine |

**Commands.** In the namespace, `bash` is a forwarder (`scripts/agy-device-shim.py`). It sends each command to the runner
on the work machine (`scripts/agy-ct-runner.py`). If there is no tunnel, the command fails with exit code 255. The command
never runs on the device. If the network stops during a command, the command continues on the work machine. The forwarder
connects again and gets the remaining output.

**Tunnel.** `clanker agy-tunnel <device>` starts and monitors two ssh connections (`lib/agy_tunnel.py`). The clanker box
opens both connections. The device and the work machine do not have a key to each other.

**Access.** While the tunnel is open, the device can run commands on the work machine as its user.

## 6. How a session moves

Each account keeps its own conversation. Clanker does not copy a conversation between accounts.

1. Clanker does the checks in section 7.
2. agy stops on the first account.
3. Clanker writes the handoff on the work machine, in `~/.cache/clanker-agy/handoff/`.
4. agy starts on the second account, in a session with the same name and directory.
5. The first message tells agy to read the handoff.

If the last request was not complete, the message tells agy to continue it. If it was complete, agy gives a short status and
waits.

When the session goes back, the first account opens its own conversation again. Its handoff contains only the new entries.

**Contents of a handoff.** It contains the requests, the answers, and one line for each tool call. It does not contain tool
results. The limit is 60,000 characters. When there is more, clanker keeps the newest entries and adds the last summary that
agy wrote. The handoff gives the paths of the full transcripts.

Each move uses some quota on the second account, because agy reads the handoff.

## 7. Checks and failures

| Condition | Result |
|-----------|--------|
| agy works, or other programs run in the session | The move is refused. |
| The device and the work machine have the same public address | The start is refused. |
| A public address cannot be read | The start is refused. |
| The device has the installation ID of the work machine | The start is refused. |
| No login on the device | A move is refused. A new session starts, and agy asks for the login. |
| agy does not start on the second account | agy starts again on the first account. |
| The device does not answer | `ls` shows its sessions as `away`. A different account can continue from the transcript. |
| The device answers again after that | Its old session gets a new name, for example `demo-g2-agy`. |
| The public address of the device changes later | The tunnel log shows a warning, and clanker makes an alert. The check runs every 5 minutes. |

Clanker reads the public addresses from `https://checkip.amazonaws.com`. `CLANKER_IP_ECHO` sets a different service.

## 8. Known limits

- A command that starts `agy` by name is blocked. A command that uses the full path of agy on the work machine is not
  blocked. It uses the account of the work machine.
- Command output goes to the model. It shows the work machine, not the device.
- agy does not update itself on a device.

## 9. Not built

- The switch control and account labels in the dashboard.
- The setup of a Linux VM on a Mac.
- The systemd unit for `clanker agy-tunnel`.
- The tmux link setting on the device. Copy the block "1b. Clickable links" from `~/.tmux.conf` on the clanker box.

## 10. Tests

| Command | Contents |
|---------|----------|
| `python3 -m pytest tests/test_agy_accounts.py` | Registry words, handoff, records, forwarder |
| `python3 -u tests/standin/walk.py` | The full sequence on two containers. Docker is necessary. |
