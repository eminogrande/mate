# Parked findings

Small findings that are not in the current round. Each carries the proof and the reasoning of the review that
found it, so a later session can pick it up without re-deriving it. When the repository has issues enabled, these
belong in issues of their own.

Found by a clean-context review (glm-5.4, max thinking) of commit `f7d860f`, the first version of the Signal
plugin. The must-haves of that round were fixed in `61e98ee`: the reader-thread deadlock of `/new`, group
messages becoming prompts, and a chat closed on purpose reporting a failed turn.

## Reader thread dies for good on a non-object stdout line

- **Location:** `plugins/signal/signal.py`, the reader loop: `for line in self.proc.stdout` is outside the `try`,
  and `event.get` is called on whatever `json.loads` returned.
- **Proof:** a stub signal-cli that prints `[]` first gives
  `AttributeError: 'list' object has no attribute 'get'` in the reader thread; afterwards no envelope is delivered
  and `call` raises `did not answer send within 2s`. signal-cli itself keeps running, so `run()` never restarts it.
- **CoT:** one malformed line ends receiving permanently while the process stays alive, so the restart loop never
  fires. The guard is an `isinstance(event, dict)` check, and a dead reader should end the process so `run()`
  restarts it. Low likelihood, total failure mode.
- **Severity:** nit.

## MOTE_SESSIONS is ignored when a session is resumed

- **Location:** `plugins/signal/signal.py` hardcodes `HOME/sessions`. Telegram honours `MOTE_SESSIONS`
  (`plugins/telegram/telegram.py:235`); mote reads it in `mote/home.py:18`.
- **Proof:** with `MOTE_SESSIONS=/elsewhere/sessions` and the session file there, the plugin starts mote with
  `['mote-stub', '--json', '--session', 'sess-9']`, and real mote answers `sys.exit("no session sess-9")`
  (`mote/cli.py:271`).
- **CoT:** the plugin would resume a session mote cannot find, or never resume one that exists. The fix is to
  copy telegram's expression. It only bites a host that moves its sessions folder.
- **Severity:** nit.

## Restart backoff never resets

- **Location:** `plugins/signal/signal.py`, `run()`; telegram resets at `plugins/telegram/telegram.py:382`.
- **Proof:** `failures` grows with every restart and is never reset, so after a week of good running one crash
  sleeps `2**n` seconds (capped at 60) where n is the lifetime restart count.
- **CoT:** no correctness impact, only slower recovery over time. The fix is `failures = 0` after a long healthy
  `wait()`.
- **Severity:** nit.

## Concurrent stdin writes can interleave a long JSON line

- **Location:** `plugins/signal/signal.py`, `Signal.call` writes and flushes without a lock.
- **Proof:** a JSON line longer than `PIPE_BUF` (8 KiB) is written in several `write()` calls, so two chats
  answering at the same instant can interleave their bytes on signal-cli's stdin.
- **CoT:** it needs two allowed numbers and long answers at the same instant, and the failure is a corrupted
  request line. One `threading.Lock` around write and flush fixes it.
- **Severity:** nit.

## A stale reader thread can clear the requests of a new signal-cli

- **Location:** `plugins/signal/signal.py`, the end of `read()`: it puts "signal-cli ended" into every pending
  request and clears `pending`.
- **Proof:** if a child of the dead signal-cli holds stdout open, the old reader reaches EOF after `run()` has
  started a new process, and then answers the new requests with an error and clears them.
- **CoT:** only touch `pending` when `self.proc` is still the process this thread read from. Rare, needs a
  leaked child, but it kills live requests.
- **Severity:** nit.
