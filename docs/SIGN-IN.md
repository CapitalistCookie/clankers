# Sign in and sign out

Code: `lib/signin.py` (the cookie), `/auth/` in `lib/serve.py`, `lib/vhost_proxy.py` (the sites behind the proxy), `lib/web/foreign.js`.

## Sign in

You sign in with a name, a password and a code of the authenticator. The sign-in is good for 7 days in that browser.

Select **This is not my device** on a device that you do not trust. Then:

- The sign-in ends after 10 minutes without use, and after 1 hour at most. The **Sign out** button shows the minutes that are left.
- The page keeps nothing in the browser: no drafts, no sent texts, no settings, no copy of its files.
- The name of a session does not go into the address, and so not into the history.
- The browser does not offer to save the password. In a browser that cannot mask a text field, it can still offer that.
- The cookie goes when the browser window closes.

Each new sign-in sends a ping to your phone (`docs/NOTIFY.md`). If it was not you, tap the ping, select
**Sign out all other devices**, and set a new password with `clanker serve-user passwd NAME`.

## Sign out

The button **Sign out** is at the top of the page. It opens three choices:

| Choice | What it does |
|---|---|
| Sign out | Ends this sign-in. Drafts and settings stay in the browser. |
| Sign out and erase | Ends this sign-in. Then the browser deletes its cookies, stored data and cached files for the dashboard and for each site that you opened from it (for example Open WebUI). |
| Sign out all other devices | Ends each other sign-in of your account. You stay signed in here. |

On a device that is not yours, each sign-out erases.

The server keeps the sign-outs in `$CLANKER_DATA/.signed-out.json`. A copy of the cookie is dead from that moment, also after a restart. Open terminals and proxied sites of that sign-in close immediately.

## What a web page cannot do

- It cannot delete the history of the browser. Use a private window, and close it at the end.
- It cannot find or stop a program that records the keyboard or the screen, or a bad browser extension.
- It cannot hide the name of the site from the network or from the owner of the device.
- It cannot take back a file that you downloaded or a text that you copied.
