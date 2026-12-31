# Security

Hermes Remote hands a phone full control of a Mac: the screen, the pointer and
the keyboard. Treat it as you would a remote-desktop server.

## What it relies on

- **Your tailnet.** The panel binds to loopback and is published only through
  Tailscale Serve, in the foreground, for the life of one session. There is no
  Funnel and no public fallback. Anyone who can join your tailnet as you is
  inside the first boundary.
- **The Hermes gateway.** `/remote` is answered only for an authenticated
  Hermes Mobile operator session arriving through your own Serve route from
  your own online iOS device, or for a real, unforwarded Telegram update from
  the configured home chat. Chat text, a platform label or an ID supplied by a
  model proves nothing and is never used.
- **A one-use invitation.** It lasts at most 90 seconds and redeems once. The
  first bearer to redeem it wins, so anyone who obtains the link before you
  open it gets the session. Do not forward it or screenshot it.
- **A session cookie.** Redemption sets an HttpOnly, SameSite=Strict cookie and
  unpairs the previous browser. The master credential stays on loopback and is
  never sent to a phone, to Telegram or through a proxy.

## What it does not protect against

- This is not end-to-end encryption between the phone and the Mac. Tailscale
  Serve terminates TLS on the Mac.
- It is not a sandbox. Any process running as your macOS user, any other
  screen-recording tool and anyone at the physical Mac can see what is on
  screen.
- A compromised Telegram account, phone, Tailscale account or Mac is outside
  the boundary.
- Masking on the phone does not make the destination field on the Mac secret.
  Check where you are typing.
- A credential field is detected through accessibility. A secret drawn as an
  image is not detected.

## Rules the code keeps

- The takeover link is never printed, logged, passed in argv or committed.
- Secure typing is logged as the fact that something was typed: no text, no
  length.
- Ending a session removes the Serve route and stops the sidecars. A handback
  alone leaves the view open.
- The agent cannot capture the screen or send input while a human holds the
  desktop.
- A macOS permission prompt can be refused from the phone. Granting one is
  never offered remotely for a credential or keychain prompt.
- Failed authentication is throttled per caller, with a separate allowance for
  the local agent so internet traffic cannot lock it out.

The suites in `tests/` cover these. Start with `tests/test_security.py`.

## Before you run it

- Keep `token.txt`, `state.json`, `takeover-url.txt` and the logs out of
  version control and out of chat. They are in `.gitignore`.
- Install `scripts/pre_commit_guard.py` as `.git/hooks/pre-commit` in your
  clone.
- Do not run other desktop automation while you hold the desktop.
- Do not work around a failed check: never click through a certificate
  warning, substitute an IP address, or delete the lock or token to force a
  restart.

## Reporting a problem

Open a private security advisory on this repository (Security → Report a
vulnerability). Please do not include a live link, token or screenshot of one.
