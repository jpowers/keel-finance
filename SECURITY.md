# Security

Keel holds your financial data, so please report security problems privately.

## Reporting a vulnerability

Use GitHub's **Report a vulnerability** button on this repository's Security tab (private
vulnerability reporting). Please don't open a public issue for security problems. Include what
you found, how to reproduce it, and what an attacker could do with it.

## What the app is designed for

- **One person, on their own computer.** There are no user accounts. By default the server only
  listens on `127.0.0.1`, and requests from this computer are trusted without a passcode.
- **Websites you visit are not trusted.** Requests from this computer must be addressed to
  `localhost`, `127.0.0.1` or `::1` (blocking DNS rebinding), changes coming from another site are
  refused, and pages can't be framed. On macOS and Linux, Keel's data folder is readable only by
  your account.
- **Phone access (`--lan`) is for a trusted home network.** It requires a passcode and refuses to
  start without one, but traffic is plain HTTP, so anyone on the same network can see it. Don't use
  it on public or shared Wi-Fi. For access away from home, use a private network such as Tailscale.
- **Your data stays local** in `~/.keel-finance/` (SQLite). That includes the SimpleFIN access key
  if you use bank sync. Protect it like any file with financial data: disk encryption, backups you
  control, and keep it out of synced or shared folders.
- **Claude features send data to Anthropic** using your own API key, only when you use them. The
  README lists what each feature sends, and the Admin page logs every request. Set
  `KEEL_DISABLE_AI=1` to turn them off.

Issues in those areas (for example, a way for another device on the network to read data without
the passcode, a way for a website to read or change data through your browser, or a way to make
the app send more than it says) are in scope.
