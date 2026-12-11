import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from attention import Attention, IDLE, read_attention
from bridge import update_attention


def pending(provider='codex', kind='question'):
    view = dict(provider=provider, kind=kind, request_id='a'*22, hold_ms=10000)
    encoded = json.dumps(view, sort_keys=True, separators=(',',':')).encode()
    return dict(view, view_sha256=hashlib.sha256(encoded).hexdigest(), expires_in_ms=9000)


def source(view, enabled=True):
    return lambda path: {'v':2, 'pending':view} if path!="/" else {
        'service':'torget-tokenserver', 'interactions':{'claude':enabled,'codex':enabled}}


class FakePort:
    supports_attention = True
    supports_knock = True

    def __init__(self):
        self.next_attention_poll = 0
        self.last_attention = self.last_handled_event = None
        self.events = []
        self.provider = 'none'

    def write(self, data):
        args = data.decode().split()
        if args[0]=='ATTENTION':
            self.provider=args[1]
        else:
            self.events.append(args)

    def readline(self):
        return f'WORKROOM attention={self.provider} knock=accepted knocks={len(self.events)}\n'.encode()


class TestKnocks(unittest.TestCase):
    def test_only_v2_consented_intact_live_requests(self):
        view = pending()
        self.assertEqual(read_attention(source(view)).provider,'codex')
        self.assertEqual(read_attention(source(pending(kind='approval'))).provider,'codex')
        for fetch in (source(None), source(view,False), source(dict(view,expires_in_ms=0)),
                      source(dict(view,provider='claude')),source(pending(kind='working'))):
            self.assertEqual(read_attention(fetch), IDLE)

    def test_event_is_silent_after_ack_loss_or_bridge_restart(self):
        with tempfile.TemporaryDirectory() as tmp, patch('bridge.W',Path(tmp)), patch('preview_snapshot.publish_attention'):
            live=read_attention(source(pending()))
            second=Attention('codex',time.monotonic()+10,'e'*32)
            a,b=FakePort(),FakePort()
            for port,event in [(a,live),(a,live),(b,live),(b,second)]:
                port.next_attention_poll=0
                with patch('attention.read_attention',return_value=event):update_attention(port)
            self.assertEqual(a.events,[['KNOCK',live.event_id]])
            self.assertEqual(b.events,[['KNOCK',second.event_id]])

    def test_cancelled_or_claude_request_never_queues_audio(self):
        with tempfile.TemporaryDirectory() as tmp, patch('bridge.W',Path(tmp)), patch('preview_snapshot.publish_attention'):
            port=FakePort()
            with patch('attention.read_attention',side_effect=[read_attention(source(pending())),IDLE]):
                update_attention(port)
            self.assertEqual(port.provider,'none')
            port.next_attention_poll=0
            with patch('attention.read_attention',return_value=read_attention(source(pending('claude')))):
                update_attention(port)
            self.assertEqual(port.events,[])
