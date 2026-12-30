# Signal

Talk to your mote from Signal. Each allowed number is one session, and the agent keeps the session between messages.

## Set up

1. Link or register a number with [signal-cli](https://github.com/AsamK/signal-cli), once, outside the plugin:

   ```
   signal-cli -u +37255555555 link       # the number already has Signal: scan the QR code
   signal-cli -u +37255555555 register   # the number is new to Signal: enter the SMS code
   ```

2. Load the plugin:

   ```
   cp plugins/signal/signal.py ~/.mote/plugins/signal.py
   ```

   and in `~/.mote/config.json`:

   ```json
   "plugins": ["signal"]
   ```

3. Put the account and the allow list in `~/.mote/plugins/signal.env`:

   ```
   SIGNAL_ACCOUNT=+37255555555
   SIGNAL_ALLOWED=+37255555556:emin
   SIGNAL_CLI=/home/you/.local/bin/signal-cli
   ```

4. Run it, and keep it running (systemd, a terminal): `mote signal`

## What it does

- A message from a number in `SIGNAL_ALLOWED` is a prompt. Everybody else gets no answer. The agent has a shell and
  asks no permission, so the plugin does not start without this list. `:name` also names the person: their messages
  go with `"user": "name"`, so the agent reads `users/name.md` of the home.
- Each message that the agent writes in a turn arrives as it is finished, not only the last one.
- A message that you send while a turn runs goes to that turn. `/stop` ends the turn. `/new` starts a new session.
- An answer to an earlier message carries the text of that message and its writer.
- `mote signal send <number> <text>` writes to a number without being asked, for a calendar event or a script. `-` in
  place of the text reads it from stdin.
- The plugin keeps the session of each number in `plugins/signal.json`.
- Text only. Attachments, groups and stories are ignored.

One `signal-cli jsonRpc` process holds the connection; the plugin restarts it when it ends. Only one program can use
an account's messages at a time: stop other `signal-cli` receivers before starting this one.

## A network that blocks Signal

Some networks drop the connection to `chat.signal.org` silently. `signal-cli` then reports
`Error while checking account ...: Closed unexpectedly`. Check with:

```
curl -m 10 -o /dev/null -w '%{http_code}\n' https://chat.signal.org/   # 404 is normal; a timeout is the block
```

The way through is a [Signal TLS proxy](https://github.com/signalapp/Signal-TLS-Proxy) on a machine outside that
network, named in `signal.env`:

```
SIGNAL_TLS_PROXY=proxy.example.org
```

A full-tunnel VPN (a Tailscale exit node, WireGuard) on the machine that runs the plugin works too, and needs no
setting here.