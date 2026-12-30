"""The Signal plugin, offline: a script stands in for `signal-cli jsonRpc` and one for `mote --json`.

It checks what a person would notice: an allowed number gets the answer, anybody else gets nothing, `/new` drops
the session, a message that comes mid-turn reaches that turn, and the JSON-RPC of signal-cli is read correctly.
"""
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugins" / "signal" / "signal.py"

MOTE_STUB = '''#!/usr/bin/env {python}
import json, os, select, sys
resumed = "--session" in sys.argv
log = open(os.path.join(os.environ["MOTE_HOME"], "events.jsonl"), "a")
def emit(event):
    print(json.dumps(event), flush=True)
def read():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    event = json.loads(line)
    log.write(json.dumps(event) + "\\n")
    log.flush()
    return event
emit({{"type": "session", "id": "20261202-120000-abcd"}})
while True:
    event = read()
    if event.get("type") == "message":  # no turn runs: mote leaves it
        emit({{"type": "left", "id": event["id"]}})
        continue
    if event.get("type") != "prompt":
        continue
    said = ("again: " if resumed else "") + "you said " + event["text"]
    emit({{"type": "text", "text": said}})
    emit({{"type": "state", "patch": {{"messages": {{"msg-2": {{"text": said}}}}}}}})
    # A message that reaches a running turn is answered inside it, before the turn goes idle.
    while select.select([sys.stdin], [], [], 1.0)[0]:
        message = read()
        if message.get("type") != "message":
            break
        said = "you said " + message["text"]
        emit({{"type": "taken", "id": message["id"]}})
        emit({{"type": "text", "text": said}})
        emit({{"type": "state", "patch": {{"messages": {{"msg-3": {{"text": said}}}}}}}})
    emit({{"type": "state", "patch": {{"state": "idle", "stop": "end_turn"}}}})
'''

SIGNAL_STUB = '''#!/usr/bin/env {python}
import json, os, sys, threading, time
log = open(os.path.join(os.environ["MOTE_HOME"], "signal-sent.jsonl"), "a")
def emit():
    time.sleep(0.3)
    print(json.dumps({{"jsonrpc": "2.0", "method": "receive", "params": {{"envelope": {{
        "sourceNumber": "+37255555556", "timestamp": 1, "dataMessage": {{"message": "ENVELOPE_TEXT"}}}}}}}}), flush=True)
threading.Thread(target=emit, daemon=True).start()
for line in sys.stdin:
    request = json.loads(line)
    log.write(json.dumps(request) + "\\n")
    log.flush()
    print(json.dumps({{"jsonrpc": "2.0", "id": request["id"], "result": {{"timestamp": 999}}}}), flush=True)
'''


def envelope(number, text, stamp=1, quote=None):
    data = {"message": text}
    if quote:
        data["quote"] = quote
    return {"sourceNumber": number, "timestamp": stamp, "dataMessage": data}


class Recorder:
    def __init__(self):
        self.sent = []

    def say(self, number, text):
        self.sent.append((number, text))


class SignalPluginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self.tmp.name).resolve()
        (self.home / "sessions").mkdir()
        stub = self.home / "mote-stub"
        stub.write_text(textwrap.dedent(MOTE_STUB).format(python=sys.executable))
        stub.chmod(0o755)
        os.environ["MOTE_HOME"] = str(self.home)
        spec = importlib.util.spec_from_file_location("signal_plugin", PLUGIN)
        assert spec and spec.loader
        self.plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.plugin)
        self.bridge = self.plugin.Bridge({"SIGNAL_ACCOUNT": "+37255555555", "SIGNAL_ALLOWED": "+37255555556:emin"},
                                         mote=str(stub))
        self.recorder = Recorder()
        self.bridge.signal = self.recorder

    def tearDown(self):
        for chat in self.bridge.chats.values():
            chat.close()
        os.environ.pop("MOTE_HOME", None)
        self.tmp.cleanup()

    def deliver(self, *envelopes, replies=1):
        before = len(self.recorder.sent)
        for item in envelopes:
            self.bridge.handle(item)
        deadline = time.monotonic() + 10
        while len(self.recorder.sent) < before + replies and time.monotonic() < deadline:
            time.sleep(0.02)
        return self.recorder.sent[before:]

    def test_an_allowed_number_gets_the_answer_and_a_stranger_gets_nothing(self):
        sent = self.deliver(envelope("+37299999999", "let me in"), envelope("+37255555556", "hello"))
        self.assertEqual(sent, [("+37255555556", "you said hello")])
        self.assertEqual(json.loads((self.home / "plugins" / "signal.json").read_text())["sessions"],
                         {"+37255555556": "20261202-120000-abcd"})

    def test_the_name_of_the_allow_list_goes_to_mote_as_the_user(self):
        self.deliver(envelope("+37255555556", "hello"))
        self.assertEqual(self.bridge.chats["+37255555556"].user, "emin")

    def test_new_drops_the_session(self):
        self.deliver(envelope("+37255555556", "hello"))
        (self.home / "sessions" / "20261202-120000-abcd.jsonl").write_text("")
        sent = self.deliver(envelope("+37255555556", "/new", 2))
        self.assertEqual(sent, [("+37255555556", "A new session starts with your next message.")])
        self.assertEqual(self.bridge.state["sessions"], {})
        self.assertEqual(self.deliver(envelope("+37255555556", "hi", 3)), [("+37255555556", "you said hi")])

    def test_a_message_while_a_turn_runs_goes_to_that_turn(self):
        say = self.recorder.say

        def follow_up(number, text):
            if text == "you said first":
                self.bridge.handle(envelope("+37255555556", "second", 2))
            say(number, text)

        self.recorder.say = follow_up
        self.assertEqual(self.deliver(envelope("+37255555556", "first"), replies=2),
                         [("+37255555556", "you said first"), ("+37255555556", "you said second")])
        self.assertEqual(self.bridge.chats["+37255555556"].waiting, {})
        events = [json.loads(line) for line in (self.home / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["type"] for e in events], ["prompt", "message"])  # one turn, not a second prompt

    def test_a_group_message_is_left_alone(self):
        group = envelope("+37255555556", "anyone up for pizza tonight?")
        group["dataMessage"]["groupInfo"] = {"groupId": "abc="}
        self.assertEqual(self.deliver(group, replies=0), [])
        self.assertEqual(self.bridge.chats, {})

    def test_new_does_not_stall_the_signal_reader_thread(self):
        # Regression: report -> Signal.call waits for a response that only the reader thread can read.
        # Handling /new on that thread stalled every envelope for the timeout and sent nothing.
        stub = self.home / "signal-stub"
        stub.write_text(textwrap.dedent(SIGNAL_STUB).format(python=sys.executable).replace("ENVELOPE_TEXT", "/new"))
        stub.chmod(0o755)
        bridge = self.plugin.Bridge({"SIGNAL_ACCOUNT": "+37255555555", "SIGNAL_ALLOWED": "+37255555556:emin",
                                     "SIGNAL_CLI": str(stub)}, mote=str(self.home / "mote-stub"))
        bridge.signal.start()
        sent = self.home / "signal-sent.jsonl"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if sent.exists() and "A new session starts" in sent.read_text():
                break
            time.sleep(0.05)
        bridge.signal.close()
        self.assertTrue(sent.exists(), "no send request reached signal-cli within 15s")
        self.assertIn("A new session starts", sent.read_text())

    def test_an_answer_carries_the_message_that_it_answers(self):
        sent = self.deliver(envelope("+37255555556", "yes", quote={"authorNumber": "+37255555555",
                                                                   "text": "Send the email?"}))
        self.assertEqual(sent, [("+37255555556", "you said yes\n\n(This answers the message of +37255555555: "
                                               "Send the email?)")])

    def test_what_our_own_devices_sent_is_ignored(self):
        self.assertEqual(self.deliver({"sourceNumber": "+37255555556", "syncMessage": {"sentMessage": {}}}, replies=0), [])

    def test_nothing_starts_without_the_list_of_numbers(self):
        run = subprocess.run([sys.executable, str(PLUGIN)], capture_output=True, text=True,
                             env={"MOTE_HOME": str(self.home), "SIGNAL_ACCOUNT": "+37255555555",
                                  "PATH": os.environ["PATH"]})
        self.assertEqual(run.returncode, 1)
        self.assertIn("SIGNAL_ALLOWED", run.stderr)

    def test_the_jsonrpc_of_signal_cli_is_read(self):
        stub = self.home / "signal-stub"
        stub.write_text(textwrap.dedent(SIGNAL_STUB).format(python=sys.executable).replace("ENVELOPE_TEXT",
                                                                                           "hi from the wire"))
        stub.chmod(0o755)
        seen = []
        signal = self.plugin.Signal({"SIGNAL_ACCOUNT": "+37255555555", "SIGNAL_CLI": str(stub)}, seen.append)
        signal.start()
        try:
            self.assertEqual(signal.call("send", timeout=10, recipient=["+37255555556"], message="hi"),
                             {"timestamp": 999})
            deadline = time.monotonic() + 10
            while not seen and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(seen[0]["dataMessage"]["message"], "hi from the wire")
        finally:
            signal.close()


if __name__ == "__main__":
    unittest.main()