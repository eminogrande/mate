"""Signal for mote: each allowed number is one mote session.

A plugin, not a part of mote: one file that speaks the protocol of `mote --json` (README, "For a client") and the
JSON-RPC of `signal-cli jsonRpc`, with the standard library only. To load it:

    cp plugins/signal/signal.py ~/.mote/plugins/signal.py     # 1. the file, into the home
    "plugins": ["signal"]                                     # 2. its name, in config.json
    mote signal                                               # run it, and keep it running

It needs one linked signal-cli account and the numbers that may talk to the agent, in `~/.mote/plugins/signal.env`
(or the environment):

    SIGNAL_ACCOUNT=+37255555555          a number already linked or registered with signal-cli
    SIGNAL_ALLOWED=+37255555556:emin     who may talk to the agent; `:name` also names the person, so their
                                         messages go with `"user": "emin"` and the agent reads users/emin.md
    SIGNAL_CLI=/home/you/.local/bin/signal-cli   optional; the binary, when it is not on PATH
    SIGNAL_TLS_PROXY=proxy.example.org   optional; a Signal TLS proxy, for a network that blocks Signal

The agent has a shell with no permission prompts, so the list of numbers is not optional: without it nothing starts.

    mote signal                        answer the numbers, until stopped
    mote signal send <number> <text>   write to a number without being asked ("-" reads the text from stdin)

In a chat: `/new` starts a new session, `/stop` ends the turn that runs. A message that comes while a turn runs goes
to that turn. Text only: attachments, groups and stories are left alone (`--ignore-attachments` and friends).
"""
import json
import os
import pathlib
import queue
import subprocess
import sys
import threading
import time

HOME = pathlib.Path(os.environ.get("MOTE_HOME", "~/.mote")).expanduser().resolve()
STATE = HOME / "plugins" / "signal.json"


def secrets():
    """The environment, then plugins/signal.env of the home."""
    found = {}
    try:
        for line in (HOME / "plugins" / "signal.env").read_text().splitlines():
            name, mark, value = line.strip().partition("=")
            if mark and not name.startswith("#"):
                found[name.strip()] = value.strip().strip("\"'")
    except OSError:
        pass
    return {**found, **{k: v for k, v in os.environ.items() if k.startswith("SIGNAL_")}}


class Signal:
    """One `signal-cli jsonRpc` process: requests out, responses and received envelopes in."""

    def __init__(self, settings, on_envelope):
        self.binary = settings.get("SIGNAL_CLI") or "signal-cli"
        self.account = settings["SIGNAL_ACCOUNT"]
        self.proxy = settings.get("SIGNAL_TLS_PROXY", "")
        self.on_envelope = on_envelope
        self.proc = None
        self.pending = {}  # request id -> the queue its response goes to
        self.lock = threading.Lock()
        self.counter = 0

    def start(self):
        argv = [self.binary, "-a", self.account]
        if self.proxy:
            argv += ["--tls-proxy", self.proxy]
        argv += ["jsonRpc", "--receive-mode", "on-start", "--ignore-attachments", "--ignore-stories",
                 "--ignore-avatars", "--ignore-stickers"]
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
                                     text=True, bufsize=1, cwd="/")
        threading.Thread(target=self.read, daemon=True).start()
        return self

    def read(self):
        for line in self.proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue  # a log line, not an event
            if event.get("method") == "receive":
                params = event.get("params") or {}
                envelope = params.get("envelope") or (params.get("result") or {}).get("envelope")
                if envelope:
                    try:
                        self.on_envelope(envelope)
                    except Exception as error:
                        print(f"signal: an envelope was dropped ({type(error).__name__}: {error})", file=sys.stderr)
            elif "id" in event:
                with self.lock:
                    waiting = self.pending.pop(event["id"], None)
                if waiting:
                    waiting.put(event)
        # The process ended: wake every caller so nobody waits for a response that will never come.
        with self.lock:
            for waiting in self.pending.values():
                waiting.put({"error": {"message": "signal-cli ended"}})
            self.pending.clear()

    def call(self, method, timeout=120, **params):
        with self.lock:
            self.counter += 1
            request_id = self.counter
            waiting = self.pending[request_id] = queue.Queue(1)
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method,
                                          "params": params}) + "\n")
        self.proc.stdin.flush()
        try:
            event = waiting.get(timeout=timeout)
        except queue.Empty:
            with self.lock:
                self.pending.pop(request_id, None)
            raise RuntimeError(f"signal-cli did not answer {method} within {timeout}s") from None
        if "error" in event:
            raise RuntimeError(f"signal-cli refused {method}: {event['error'].get('message')}")
        return event.get("result")

    def say(self, number, text):
        return self.call("send", recipient=[number], message=text)

    def close(self):
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            for pipe in (self.proc.stdin, self.proc.stdout):
                try:
                    pipe.close()
                except (OSError, ValueError, AttributeError):
                    pass
            self.proc = None


class Chat:
    """One number: one `mote --json` process, one session, one turn at a time."""

    def __init__(self, bridge, number):
        self.bridge, self.number = bridge, number
        self.proc = None
        self.busy = False
        self.dropped = False  # closed on purpose (/new), so a turn that dies with it says nothing
        self.user = ""
        self.handoff = threading.Lock()
        self.waiting = {}
        self.inbox = queue.Queue()
        threading.Thread(target=self.work, daemon=True).start()

    def write(self, event):
        self.proc.stdin.write(json.dumps(event) + "\n")
        self.proc.stdin.flush()

    def take(self, text, message_id):
        with self.handoff:
            if self.busy:
                try:
                    self.waiting[str(message_id)] = text
                    return self.write({"type": "message", "id": str(message_id), "text": text})
                except (OSError, AttributeError, ValueError):
                    self.waiting.pop(str(message_id), None)
        self.inbox.put(text)

    def stop(self):
        if self.busy:
            try:
                self.write({"type": "stop"})
            except (OSError, AttributeError, ValueError):
                pass

    def close(self):
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            for pipe in (self.proc.stdin, self.proc.stdout):
                try:
                    pipe.close()
                except (OSError, ValueError, AttributeError):
                    pass
            self.proc = None

    def drop(self):
        """Close on purpose: the turn that dies with it must not report a failure."""
        self.dropped = True
        self.close()

    def work(self):
        while True:
            text = self.inbox.get()
            self.dropped = False
            try:
                self.turn(text)
            except Exception as error:
                self.close()
                if not self.dropped:
                    self.bridge.report(self.number, f"mote did not finish this turn: {error}")

    def turn(self, text):
        if not self.proc or self.proc.poll() is not None:
            session = self.bridge.state["sessions"].get(self.number)
            known = session and (HOME / "sessions" / f"{session}.jsonl").exists()
            self.proc = subprocess.Popen([self.bridge.mote, "--json", *(["--session", session] if known else [])],
                                         cwd=HOME, env=dict(os.environ, MOTE_HOME=str(HOME)), stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, text=True, bufsize=1)
        idle = False
        self.busy = True
        try:
            self.write({"type": "prompt", "text": text, **({"user": self.user} if self.user else {})})
            sent = set()
            for line in self.proc.stdout:
                event = json.loads(line)
                kind, patch = event.get("type"), event.get("patch") or {}
                if kind == "session":
                    self.bridge.state["sessions"][self.number] = event["id"]
                    self.bridge.save()
                elif kind == "error":
                    raise RuntimeError(event.get("message") or "an error")
                elif kind == "taken":
                    self.waiting.pop(event.get("id"), None)
                elif kind == "left" and event.get("id") in self.waiting:
                    self.inbox.put(self.waiting.pop(event["id"]))
                for key, message in (patch.get("messages") or {}).items() if kind == "state" else ():
                    said = (message or {}).get("text", "").strip()
                    if key not in sent and said and said != "[SILENT]":
                        sent.add(key)
                        self.bridge.signal.say(self.number, said)
                if kind == "state" and patch.get("state") == "idle":
                    idle = True
                    return
            raise RuntimeError("mote ended before the turn did")
        finally:
            with self.handoff:
                self.busy = False
                if idle:
                    for pending in self.waiting.values():
                        self.inbox.put(pending)
                self.waiting.clear()


class Bridge:
    def __init__(self, settings, mote=None):
        self.settings = settings
        self.allowed = {}
        for user in settings.get("SIGNAL_ALLOWED", "").split(","):
            number, _, name = user.strip().partition(":")
            if number.strip():
                self.allowed[number.strip()] = name.strip()
        self.mote = mote or os.environ.get("MOTE_BIN", "mote")
        self.chats = {}
        self.signal = Signal(settings, self.handle)
        try:
            self.state = json.loads(STATE.read_text())
        except (OSError, ValueError):
            self.state = {}
        self.state.setdefault("sessions", {})

    def save(self):
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(self.state, indent=1) + "\n")

    def report(self, number, text):
        try:
            self.signal.say(number, text)
        except (RuntimeError, OSError, AttributeError) as error:
            print(f"signal: {error}", file=sys.stderr)

    def handle(self, envelope):
        if envelope.get("syncMessage"):
            return  # what our own other devices sent
        number = envelope.get("sourceNumber") or envelope.get("source") or ""
        if number not in self.allowed:
            return
        data = envelope.get("dataMessage") or {}
        if data.get("groupInfo"):
            return  # groups are left alone: an answer would go to the sender, not the group
        text = (data.get("message") or "").strip()
        stamp = envelope.get("timestamp", 0)
        command = text.split()[0] if text else ""
        if command in ("/new", "/stop"):
            known = self.chats.get(number)
            if known:
                known.stop()
            if command == "/new":
                if known:
                    known.drop()
                self.state["sessions"].pop(number, None)
                self.save()
                # Off the reader thread: report -> Signal.call waits for a response that only this
                # thread can read. Waiting here would stall every envelope for the timeout.
                threading.Thread(target=self.report, args=(number, "A new session starts with your next message."),
                                 daemon=True).start()
            return
        if not text:
            return
        quote = data.get("quote") or {}
        if quote.get("text"):
            text = f"{text}\n\n(This answers the message of {quote.get('authorNumber') or 'somebody'}: {quote['text']})"
        if number not in self.chats:
            self.chats[number] = Chat(self, number)
        self.chats[number].user = self.allowed[number]
        self.chats[number].take(text, stamp)

    def run(self):
        print(f"signal: {self.signal.account} answers {len(self.allowed)} number(s) with the home {HOME}",
              file=sys.stderr)
        failures = 0
        while True:
            try:
                self.signal.start()
                self.signal.proc.wait()
                failures += 1
            except (OSError, RuntimeError) as error:
                failures += 1
                print(f"signal: {error}", file=sys.stderr)
            for chat in self.chats.values():
                chat.close()  # a turn that ran on a dead signal-cli cannot deliver its answer
            time.sleep(min(60, 2 ** failures))


def main(argv):
    settings = secrets()
    if not settings.get("SIGNAL_ACCOUNT") or not settings.get("SIGNAL_ALLOWED"):
        sys.exit("signal: set SIGNAL_ACCOUNT and SIGNAL_ALLOWED in plugins/signal.env of the home.")
    bridge = Bridge(settings)
    if argv[:1] == ["send"] and len(argv) >= 3:
        text = sys.stdin.read() if argv[2:] == ["-"] else " ".join(argv[2:])
        bridge.signal.start()
        bridge.signal.say(argv[1], text)
        bridge.signal.close()
        return
    if argv:
        sys.exit((__doc__ or "").strip())
    try:
        bridge.run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main(sys.argv[1:])