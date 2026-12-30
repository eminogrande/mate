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
import json, sys
resumed = "--session" in sys.argv
print(json.dumps({{"type": "session", "id": "20261202-120000-abcd"}}), flush=True)
for line in sys.stdin:
    event = json.loads(line)
    if event.get("type") == "message":
        print(json.dumps({{"type": "left", "id": event["id"]}}), flush=True)
        continue
    if event.get("type") != "prompt":
        continue
    said = ("again: " if resumed else "") + "you said " + event["text"]
    print(json.dumps({{"type": "text", "text": said}}), flush=True)
    print(json.dumps({{"type": "state", "patch": {{"messages": {{"msg-2": {{"text": said}}}}}}}}), flush=True)
    print(json.dumps({{"type": "state", "patch": {{"state": "idle", "stop": "end_turn"}}}}), flush=True)
'''

SIGNAL_STUB = '''#!/usr/bin/env {python}
import json, sys
print(json.dumps({{"jsonrpc": "2.0", "method": "receive", "params": {{"envelope": {{
    "sourceNumber": "+37255555556", "timestamp": 1, "dataMessage": {{"message": "hi from the wire"}}}}}}}}), flush=True)
for line in sys.stdin:
    request = json.loads(line)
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
        stub.write_text(textwrap.dedent(SIGNAL_STUB).format(python=sys.executable))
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