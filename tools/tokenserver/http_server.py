"""Extracted tokenserver implementation; shared state remains on the service module."""

import sys

ts = (sys.modules[f"{__package__}.tokenserver"] if __package__
      else sys.modules.get("tokenserver", sys.modules["__main__"]))

class BoundedThreadingHTTPServer(ts.ThreadingHTTPServer):
    """Thread-per-request HTTP with a fixed resource ceiling."""
    daemon_threads = True
    block_on_close = False

    def __init__(self, server_address, handler, *, max_workers=ts.HTTP_MAX_WORKERS, allowed_ips=()):
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError('max_workers must be a positive integer')
        self.allowed_ips = frozenset((ts.ipaddress.ip_address(ip) for ip in allowed_ips))
        self.max_workers = max_workers
        self._worker_slots = ts.threading.BoundedSemaphore(max_workers)
        super().__init__(server_address, handler)

    def process_request(self, request, client_address):
        try:
            client_ip = ts.ipaddress.ip_address(client_address[0])
            mapped = getattr(client_ip, 'ipv4_mapped', None)
            if mapped is not None:
                client_ip = mapped
            allowed = client_ip.is_loopback or client_ip in self.allowed_ips
        except ValueError:
            allowed = False
        if not allowed:
            try:
                request.sendall(b'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
            except OSError:
                pass
            self.shutdown_request(request)
            return
        if not self._worker_slots.acquire(blocking=False):
            self._reject_busy(request)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._worker_slots.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._worker_slots.release()

    @staticmethod
    def _reject_busy(request):
        response = b'HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'
        try:
            request.settimeout(0.05)
        except OSError:
            pass
        try:
            received = b''
            while len(received) < 8 * 1024 and b'\r\n\r\n' not in received:
                chunk = request.recv(min(2048, 8 * 1024 - len(received)))
                if not chunk:
                    break
                received += chunk
        except OSError:
            pass
        try:
            request.sendall(response)
        except OSError:
            pass
        try:
            request.shutdown(ts.socket.SHUT_WR)
        except OSError:
            pass


class Handler(ts.BaseHTTPRequestHandler):
    projects_dir = None
    agent_status = None
    max_tracker_store = None
    github_monitor = None
    grok_monitor = None
    lovable_monitor = None
    lovable_browser = None
    plans = {'claude': None, 'codex': None}
    interaction_store = None
    interaction_timeout_s = 120.0
    claude_interactions = False
    codex_interactions = False
    interaction_detail = False
    legacy_claude_panel_v1 = False
    interaction_relay_status = 'off'
    interaction_relay_reason = None
    agent_status_relay_status = 'off'
    agent_status_relay_reason = None
    discovery_status = 'off'
    discovery_reason = None
    panel_poll_lock = ts.threading.Lock()
    panel_poll_candidate_host = None
    panel_poll_candidate_at = None
    panel_poll_candidate_count = 0
    panel_last_seen_at = None
    panel_last_seen_route = None
    panel_last_http_stall_recovery_boot = False
    panel_confirm_window_s = 10.0
    panel_fresh_s = 15.0
    json_body_timeout_s = ts.JSON_BODY_TIMEOUT_S
    request_drain_limit = ts.REQUEST_DRAIN_LIMIT
    request_drain_timeout_s = ts.REQUEST_DRAIN_TIMEOUT_S

    def handle_one_request(self):
        self._request_body_consumed = False
        super().handle_one_request()

    def _advertised_body_length(self):
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except (AttributeError, TypeError, ValueError):
            return 0
        return length if length > 0 else 0

    def _drain_request_body(self):
        """Drain an unread, announced body before the response is sent.

        An early rejection (403 wrong Host/Origin, 415 wrong Content-Type,
        404 disabled route) answers on the headers alone and then closes --
        with the body still unread in the socket. Windows treats a close
        with unread bytes as an abort (WSAECONNABORTED, WinError 10053) and
        discards the response already sent, so a real hook client sees an
        abort where a 403/415/404 was meant.

        The same idea BoundedThreadingHTTPServer._reject_busy uses before
        its 503, but not the same cap: that one drains at most 8 KiB of
        *headers* and stops at the end of the headers, while this drain
        covers the announced body. The deadline (0.05 s) is shared. Two
        caps apply here: at most request_drain_limit bytes AND at most
        request_drain_timeout_s in total (a deadline of its own, not just
        a socket timeout per read -- otherwise a peer dripping one byte at
        a time could hold us forever). A slow or hostile peer therefore
        never costs more than that. The bytes are discarded unopened --
        never parsed, never logged.

        Returns the number of drained bytes (0 when there was nothing to
        do), which only the tests care about.
        """
        if getattr(self, '_request_body_consumed', False):
            return 0
        self._request_body_consumed = True
        remaining = min(self._advertised_body_length(), self.request_drain_limit)
        if remaining <= 0:
            return 0
        try:
            previous_timeout = self.connection.gettimeout()
            self.connection.settimeout(self.request_drain_timeout_s)
        except (AttributeError, OSError):
            return 0
        drained = 0
        deadline = ts.time.monotonic() + self.request_drain_timeout_s
        try:
            while remaining > 0 and ts.time.monotonic() < deadline:
                chunk = self.rfile.read1(min(4096, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                drained += len(chunk)
        except (AttributeError, OSError, ValueError):
            pass
        finally:
            try:
                self.connection.settimeout(previous_timeout)
            except OSError:
                pass
        return drained

    def _send(self, code, payload):
        self._drain_request_body()
        body = ts.json.dumps(payload).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_no_decision(self):
        """200 with an empty body: the documented "hook made no decision".

        This is the single most important response in the whole feature. It is
        what makes Claude Code render its own prompt, so every unknown — a
        payload we cannot display, a timeout, LEAVE IT, a bug in here — lands
        on it and the terminal simply behaves as it always did.
        """
        self._drain_request_body()
        self.send_response(200)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _is_loopback(self):
        """Hooks may only come from this machine.

        Claude Code already refuses to POST a hook to a LAN address, so this
        is defence in depth rather than the only guard — but it is what keeps
        "the hook door" and "the device door" genuinely different doors.
        """
        host = self.client_address[0] if self.client_address else ''
        try:
            address = ts.ipaddress.ip_address(host)
        except ValueError:
            return False
        mapped = getattr(address, 'ipv4_mapped', None)
        return bool(mapped.is_loopback if mapped is not None else address.is_loopback)

    def _record_panel_poll(self):
        """Confirm a live panel without trusting one anonymous LAN request."""
        if not getattr(self, 'client_address', None):
            return
        if self._is_loopback():
            return
        host = self.client_address[0] if self.client_address else None
        if not isinstance(host, str) or not host:
            return
        now = ts.time.monotonic()
        recovery_headers = self._header_values('X-VibePulse-Recovery-Boot')
        recovery_boot = recovery_headers == ['http-stall-v1']
        cls = type(self)
        became_ready = False
        with cls.panel_poll_lock:
            if cls.panel_poll_candidate_host == host and cls.panel_poll_candidate_at is not None and (now - cls.panel_poll_candidate_at <= cls.panel_confirm_window_s):
                cls.panel_poll_candidate_count += 1
            else:
                cls.panel_poll_candidate_host = host
                cls.panel_poll_candidate_count = 1
            cls.panel_poll_candidate_at = now
            if cls.panel_poll_candidate_count >= 2:
                was_fresh = cls.panel_last_seen_at is not None and now - cls.panel_last_seen_at <= cls.panel_fresh_s
                cls.panel_last_seen_at = now
                cls.panel_last_seen_route = self.path
                cls.panel_last_http_stall_recovery_boot = recovery_boot
                became_ready = not was_fresh
        if became_ready:
            ts.log.info('startup-health: panel contact READY via %s', self.path)

    @classmethod
    def _panel_health_snapshot(cls):
        now = ts.time.monotonic()
        with cls.panel_poll_lock:
            seen = cls.panel_last_seen_at
            route = cls.panel_last_seen_route
            recovery_boot = cls.panel_last_http_stall_recovery_boot
        if seen is None:
            return {'status': 'waiting'}
        age_s = max(0, int(now - seen))
        return {'status': 'ready' if age_s <= cls.panel_fresh_s else 'stale', 'ageS': age_s, 'route': route, 'httpStallRecoveryBoot': bool(recovery_boot)}

    def _header_values(self, name):
        headers = getattr(self, 'headers', None)
        get_all = getattr(headers, 'get_all', None)
        if callable(get_all):
            return get_all(name) or []
        if headers is None:
            return []
        value = headers.get(name)
        return [] if value is None else [value]

    def _has_valid_loopback_host(self):
        values = self._header_values('Host')
        if len(values) != 1 or not isinstance(values[0], str):
            return False
        authority = values[0].strip()
        port = None
        if authority.startswith('['):
            match = ts.re.fullmatch('\\[([^\\]]+)\\](?::([0-9]{1,5}))?', authority)
            if match is None:
                return False
            try:
                if ts.ipaddress.ip_address(match.group(1)) != ts.ipaddress.ip_address('::1'):
                    return False
            except ValueError:
                return False
            port = match.group(2)
        else:
            if authority.count(':') > 1:
                return False
            host = authority
            if ':' in authority:
                host, _, port = authority.rpartition(':')
                if not port:
                    return False
            lowered = host.lower()
            if lowered not in ('localhost', 'localhost.'):
                try:
                    address = ts.ipaddress.ip_address(host)
                except ValueError:
                    return False
                if address.version != 4 or not address.is_loopback:
                    return False
        if port is None:
            return True
        try:
            expected_port = int(self.server.server_address[1])
            supplied_port = int(port)
        except (AttributeError, IndexError, TypeError, ValueError):
            return False
        return supplied_port == expected_port

    def _has_json_content_type(self):
        values = self._header_values('Content-Type')
        if len(values) != 1 or not isinstance(values[0], str):
            return False
        return ts.re.fullmatch('application/json(?:\\s*;\\s*charset\\s*=\\s*(?:utf-8|"utf-8"))?', values[0].strip(), flags=ts.re.IGNORECASE) is not None

    def _read_json_body(self, limit=64 * 1024):
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except (TypeError, ValueError):
            return None
        if length <= 0 or length > limit:
            return None
        try:
            previous_timeout = self.connection.gettimeout()
            self.connection.settimeout(self.json_body_timeout_s)
        except (ConnectionError, TimeoutError, OSError):
            return None
        try:
            try:
                raw = self.rfile.read(length)
            except (ConnectionError, TimeoutError, OSError):
                return None
        finally:
            try:
                self.connection.settimeout(previous_timeout)
            except (ConnectionError, TimeoutError, OSError):
                pass
        if len(raw) != length:
            return None
        self._request_body_consumed = True
        try:
            return ts.json.loads(raw)
        except (ts.json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError):
            return None

    def _max_tracker_payload(self):
        quota_snapshot = ts.get_snapshot(self.projects_dir, max_tracker_store=self.max_tracker_store)
        today = ts.datetime.now().astimezone().date().isoformat()
        payload = self.max_tracker_store.snapshot(today, self.plans)
        payload['stale'] = bool(quota_snapshot.get('claudeWeekStale') or quota_snapshot.get('codexWeekStale'))
        return payload
    ACCEPTS_HEADER = 'X-VibePulse-Accepts'
    ACCEPTS_USAGE_TOTALS = 'usage-totals'

    def _accepts_usage_totals(self):
        headers = getattr(self, 'headers', None)
        accepts = (headers.get(self.ACCEPTS_HEADER) if headers else None) or ''
        return self.ACCEPTS_USAGE_TOTALS in accepts.lower()

    class _NotMeasuredYet(Exception):
        """Raised by _tokens_payload for a client that must not see zeros."""

        def __init__(self, totals):
            super().__init__('usage totals not measured yet')
            self.totals = totals

    def _tokens_payload(self):
        payload = ts.get_snapshot(self.projects_dir, max_tracker_store=self.max_tracker_store)
        if ts.usage_totals_are_placeholders(payload) and (not self._accepts_usage_totals()):
            raise self._NotMeasuredYet(payload['usageTotals'])
        return payload

    def _reply(self, produce):
        """Answer 200 with produce(), otherwise 500 {"error": ...} -- the
        screen rejects the error form by contract and keeps its last good
        values. The cause must still always show in the log: a silent 500
        is how the max-tracker bugs stayed invisible.

        The producer and the response write are judged SEPARATELY: a
        ConnectionError/TimeoutError from the producer is a server error
        that must be logged and become a 500 -- only during the write
        itself does it mean the client went away.

        One exception: a placeholder (issue #62) to a client that has not
        said it understands them is not a server error but a 503 in the
        error form, with the usageTotals block beside it so the reader
        knows why."""
        try:
            payload = produce()
        except self._NotMeasuredYet as pending:
            try:
                self._send(503, {'error': 'usage totals not measured yet', 'usageTotals': pending.totals})
            except OSError:
                pass
            return
        except Exception:
            ts.log.exception('500 on %s', self.path)
            try:
                self._send(500, {'error': 'internal server error'})
            except OSError:
                pass
            return
        try:
            self._send(200, payload)
        except (ConnectionError, TimeoutError):
            pass
        except Exception:
            ts.log.exception('500 on %s (response write)', self.path)
            try:
                self._send(500, {'error': 'internal server error'})
            except OSError:
                pass

    def _agent_status_payload(self):
        """Agent status, plus the pending interaction when there is one.

        `pending` is a NEW OPTIONAL ROOT KEY. The shipped firmware validates
        the root's *required* keys and pins `v` to 2, but does not reject
        unknown root keys — so adding it here does not break a panel running
        today's build, and `v` deliberately stays 2.

        The hard part is size, not schema: the device drops the WHOLE body
        past its 4096-byte buffer, which would take the agent list with it.
        So the pending item — the new, optional thing — is what gets dropped
        if the two together would not fit.
        """
        payload = self.agent_status.snapshot()
        if self.interaction_store is None:
            return payload
        pending = self.interaction_store.pending_public()
        if pending is None:
            return payload
        candidate = dict(payload)
        candidate['pending'] = pending
        if not ts.interactions.response_fits(candidate):
            ts.log.warning('the pending entry did not fit in /api/agent-status (%d jobs) — the agent list takes precedence and the entry is left out', len(pending))
            return payload
        return candidate

    def _hook_client_gone(self):
        """Has the held hook's client hung up?

        The request body is fully read before parking, so the socket becoming
        readable can only mean EOF (the client closed) or a pipelined request
        (which Claude Code does not send on hook connections). A dead client
        must free its slot at once: the panel shows the oldest interaction
        first, so a ghost would shadow real prompts for the rest of its
        timeout and, with enough of them, fill the queue entirely.
        """
        try:
            readable, _, _ = ts.select.select([self.connection], [], [], 0)
            if not readable:
                return False
            return self.connection.recv(1, ts.socket.MSG_PEEK) == b''
        except (OSError, ValueError):
            return True

    def _handle_hook(self, kind):
        """Park a hook and hold its connection until a human decides."""
        event = self._read_json_body()
        if not isinstance(event, dict):
            self._send_no_decision()
            return
        park = self.interaction_store.park_legacy if self.legacy_claude_panel_v1 else self.interaction_store.park
        entry = park(kind, event, self.interaction_timeout_s)
        if entry is None:
            self._send_no_decision()
            return
        try:
            body = self.interaction_store.await_verdict(entry, is_alive=lambda: not self._hook_client_gone())
        except Exception:
            ts.log.exception('the interaction crashed — leaving the decision to the terminal')
            body = None
        try:
            if body is None:
                self._send_no_decision()
            else:
                self._send(200, body)
        except (ConnectionError, TimeoutError, OSError):
            pass

    def _send_codex_question_fallback(self, reason):
        self._send(200, {'status': 'computer', 'reason': reason})

    def _handle_codex_question(self):
        """Park a strict flat MCP question and return structured fallback."""
        event = self._read_json_body()
        identity_fields = {'cwd', 'session_id', 'turn_id'}
        question_fields = {'question', 'header', 'options'}
        if not isinstance(event, dict) or not identity_fields.issubset(event) or (not {'question', 'options'}.issubset(event)) or set(event) - identity_fields - question_fields:
            self._send_codex_question_fallback('invalid')
            return
        question = {key: event[key] for key in question_fields if key in event}
        normalized = ts.normalize_codex_question(question, cwd=event['cwd'], session_id=event['session_id'], turn_id=event['turn_id'])
        if normalized is None:
            self._send_codex_question_fallback('invalid')
            return
        if not self.interaction_detail:
            normalized = {**normalized, 'options': [{key: value for key, value in option.items() if key != 'recommended'} for option in normalized['options']], 'recommended_index': None, 'view': {'kind': 'question', 'options_total': len(normalized['options']), 'marked': False, 'can_approve': False}}
        entry = self.interaction_store.park_normalized(normalized, self.interaction_timeout_s)
        if entry is None:
            self._send_codex_question_fallback('unavailable')
            return
        try:
            result = self.interaction_store.await_result(entry, is_alive=lambda: not self._hook_client_gone())
        except Exception:
            ts.log.exception('the Codex question crashed — leaving the decision to the computer')
            result = None
        try:
            if result is None:
                reason = 'disconnected' if self._hook_client_gone() else 'timeout'
                self._send_codex_question_fallback(reason)
            else:
                self._send(200, ts.codex_question_result(result.verdict, normalized))
        except (ConnectionError, TimeoutError, OSError):
            pass

    def _handle_codex_permission(self):
        """Park a Codex hook and return its documented decision or silence."""
        event = self._read_json_body()
        normalized = ts.normalize_codex_permission(event, reveal=self.interaction_detail)
        if normalized is None:
            self._send_no_decision()
            return
        entry = self.interaction_store.park_normalized(normalized, self.interaction_timeout_s)
        if entry is None:
            self._send_no_decision()
            return
        try:
            result = self.interaction_store.await_result(entry, is_alive=lambda: not self._hook_client_gone())
        except Exception:
            ts.log.exception('the Codex permission crashed — leaving the decision to the computer')
            result = None
        try:
            body = ts.codex_permission_response(result.verdict) if result is not None else None
            if body is None:
                self._send_no_decision()
            else:
                self._send(200, body)
        except (ConnectionError, TimeoutError, OSError):
            pass

    def _handle_answer(self, request_id):
        payload = self._read_json_body(limit=4096)
        if not isinstance(payload, dict):
            self._send(400, {'ok': False, 'reason': 'bad request'})
            return
        ok, reason = self.interaction_store.resolve(request_id, payload.get('verdict'), payload.get('ts'), payload.get('hmac'), provider=payload.get('provider'), view_sha256=payload.get('view_sha256'))
        self._send(200 if ok else 409, {'ok': ok, 'reason': reason})

    def _handle_panic(self):
        """Panic stop: deny everything parked. Signed like any other answer.

        It can only ever deny, so the worst a stranger with the key can do is
        stop your agents — which is why this is the safest thing the device
        is allowed to do.
        """
        payload = self._read_json_body(limit=4096)
        if not isinstance(payload, dict):
            self._send(400, {'ok': False, 'reason': 'bad request'})
            return
        accepted, denied = self.interaction_store.panic(payload.get('ts'), payload.get('hmac'))
        if not accepted:
            self._send(409, {'ok': False, 'reason': 'signature rejected'})
            return
        ts.log.warning('panic stop from the device: %d pending decisions denied', denied)
        self._send(200, {'ok': True, 'denied': denied})

    def _lovable_snapshot(self):
        if self.lovable_monitor is None:
            return ts.lovable_disabled_snapshot()
        official = self.lovable_monitor.snapshot()
        return self.lovable_browser.snapshot(official) if self.lovable_browser is not None else official

    def _handle_lovable_browser(self):
        bridge = self.lovable_browser
        if self.lovable_monitor is None or bridge is None or (not bridge.extension_id):
            self._send(404, {'error': 'browser bridge is not enabled'})
            return
        origins = self._header_values('Origin')
        if not self._is_loopback() or not self._has_valid_loopback_host() or self._header_values('X-VibePulse-Browser') != [bridge.extension_id] or (origins not in ([], ['chrome-extension://' + bridge.extension_id])):
            self._send(403, {'error': 'browser ingress rejected'})
            return
        if not self._has_json_content_type():
            self._send(415, {'error': 'application/json required'})
            return
        try:
            bridge.accept(self._read_json_body(limit=2048))
        except (ValueError, TypeError):
            self._send(400, {'error': 'invalid, old or different-workspace snapshot'})
            return
        except OSError:
            self._send(503, {'error': 'could not persist browser snapshot'})
            return
        self._send(200, {'ok': True})

    def _handle_grok_bots(self):
        if self.grok_monitor is None:
            self._send(404, {'error': 'Grok is not enabled'})
            return
        if not self._is_loopback() or not self._has_valid_loopback_host() or self._header_values('Origin'):
            self._send(403, {'error': 'Grok ingress rejected'})
            return
        if not self._has_json_content_type():
            self._send(415, {'error': 'application/json required'})
            return
        try:
            self.grok_monitor.store.accept(self._read_json_body(limit=1024))
        except (ValueError, TypeError):
            self._send(400, {'error': 'invalid bot status'})
            return
        self._send(200, {'ok': True})

    def do_POST(self):
        if self.path == '/api/grok/bots':
            self._handle_grok_bots()
            return
        if self.path == '/api/lovable/browser':
            self._handle_lovable_browser()
            return
        claude_route = self.path in ('/api/hook/question', '/api/hook/permission')
        codex_route = self.path in ('/api/codex/question', '/api/codex/permission')
        answer_route = self.path.startswith('/api/interaction/')
        panic_route = self.path == '/api/panic'
        if claude_route and (self.interaction_store is None or not self.claude_interactions):
            self._send(404, {'error': 'interactions are not enabled'})
            return
        if codex_route and (self.interaction_store is None or not self.codex_interactions):
            self._send(404, {'error': 'interactions are not enabled'})
            return
        if claude_route or codex_route:
            if not self._is_loopback():
                ts.log.warning('hook POST from %s rejected — hooks may only come from this machine', self.address_string())
                self._send(403, {'error': 'hooks must be local'})
                return
            if not self._has_valid_loopback_host() or self._header_values('Origin'):
                self._send(403, {'error': 'hook ingress rejected'})
                return
        if (answer_route or panic_route) and self.interaction_store is None:
            self._send(404, {'error': 'interactions are not enabled'})
            return
        if (claude_route or codex_route or answer_route or panic_route) and (not self._has_json_content_type()):
            self._send(415, {'error': 'application/json required'})
            return
        if claude_route:
            self._handle_hook('question' if self.path.endswith('question') else 'approval')
        elif self.path == '/api/codex/question':
            self._handle_codex_question()
        elif self.path == '/api/codex/permission':
            self._handle_codex_permission()
        elif self.interaction_store is None:
            self._send(404, {'error': 'interactions are not enabled'})
        elif answer_route:
            self._handle_answer(self.path[len('/api/interaction/'):])
        elif panic_route:
            self._handle_panic()
        else:
            self._send(404, {'error': 'not found'})

    def do_GET(self):
        if self.path in ('/api/tokens', '/api/agent-status', '/api/max-tracker', '/api/github', '/api/lovable'):
            self._record_panel_poll()
        if self.path == '/api/tokens':
            self._reply(self._tokens_payload)
        elif self.path == '/api/agent-status':
            self._reply(self._agent_status_payload)
        elif self.path == '/api/max-tracker':
            self._reply(self._max_tracker_payload)
        elif self.path == '/api/github':
            self._reply(lambda: self.github_monitor.snapshot() if self.github_monitor is not None else ts.disabled_snapshot())
        elif self.path == '/api/grok':
            self._reply(lambda: ts.grok_snapshot(self.grok_monitor))
        elif self.path == '/api/lovable':
            self._reply(self._lovable_snapshot)
        elif self.path == '/':
            self._reply(self._root_payload)
        else:
            self._send(404, {'error': 'not found'})

    def _root_payload(self):
        failing_since = ts._compute_failing_since
        save_failing_since = ts._max_tracker_save_failing_since
        endpoints = ['/api/tokens', '/api/agent-status', '/api/max-tracker', '/api/github', '/api/lovable', '/api/grok']
        return {'service': 'torget-tokenserver', 'rev': ts._SERVER_REV, 'srcFingerprint': ts._SERVER_SRC, 'startedAt': ts._SERVER_STARTED, 'endpoint': '/api/tokens', 'endpoints': endpoints, 'github': self.github_monitor.snapshot() if self.github_monitor is not None else ts.disabled_snapshot(), 'lovable': self._lovable_snapshot(), 'grok': self.grok_monitor.summary() if self.grok_monitor is not None else {'enabled': False, 'source': 'none', 'stale': False, 'botCount': 0}, **ts._probe_view(), 'claudeLocalUsage': ts._claude_plan_usage_status, 'claudeStatusline': {**ts._claude_statusline_view, 'bridged': ts._claude_statusline_bridged, 'account': 'assumed-single'}, 'quotaRegressions': ts._quota_regressions_view(), 'usageComputeOk': failing_since is None, 'usageComputeFailingForS': int(ts.time.monotonic() - failing_since) if failing_since is not None else None, 'usageTotals': ts._usage_totals_state(), 'maxTrackerSaveOk': save_failing_since is None, 'maxTrackerSaveFailingForS': int(ts.time.monotonic() - save_failing_since) if save_failing_since is not None else None, 'discovery': {'status': self.discovery_status, **({'reason': self.discovery_reason} if self.discovery_reason is not None else {})}, 'interactions': {'claude': bool(self.claude_interactions), 'codex': bool(self.codex_interactions), 'detail': bool(self.interaction_detail), 'legacyClaudePanelV1': bool(self.legacy_claude_panel_v1), 'relay': {'status': self.interaction_relay_status, **({'reason': self.interaction_relay_reason} if self.interaction_relay_reason is not None else {})}, 'agentStatusRelay': {'status': self.agent_status_relay_status, **({'reason': self.agent_status_relay_reason} if self.agent_status_relay_reason is not None else {})}, 'panel': self._panel_health_snapshot(), 'transport': 'lan+encrypted-relay' if self.interaction_relay_status == 'ready' or self.agent_status_relay_status == 'ready' else 'lan'}}

    def log_message(self, fmt, *args):
        pass

    def log_error(self, fmt, *args):
        ts.log.warning('http %s: %s', self.address_string(), fmt % args)
