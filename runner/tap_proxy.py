#!/usr/bin/env python3
"""tap_proxy: sit between an agent harness and a model server, forward everything, log everything,
optionally inject deterministic runtime faults, and optionally recover from failures on the harness's behalf.

    python3 tap_proxy.py --upstream http://127.0.0.1:8080 --port 8787 --trace traces/dev/tap.jsonl
    python3 tap_proxy.py ... --fault-rate 0.2 --fault-seed 7 --fault-types latency,rate_limit,partial,reset
    python3 tap_proxy.py ... --fault-schedule clustered --fault-seed 7 --fault-windows 48 --fault-window-s 1.5 \
        --fault-horizon-s 300 --fault-cluster-size 16 --fault-cluster-gap-s 15 --fault-kinds segment --recovery jittered
    python3 tap_proxy.py --provider zhipu --port 8787 --trace traces/dev/tap.jsonl

Every request and response is appended to the trace as one JSON line:
  {"ts", "n", "method", "path", "status", "ms", "first_byte_ms", "request", "response", "stream", "fault"}
ms covers the whole exchange. first_byte_ms is the wait until the upstream's first body chunk for a stream
(the first token) or until its response headers for a plain body, null when the upstream was never reached.
Credential headers (Authorization, x-api-key, x-goog-api-key) and cookies are never written. Streaming bodies are
relayed as each upstream chunk arrives and the full text is kept for the log. Standard library only.

A client that hangs up takes the upstream connection with it. From the moment a request arrives until its last byte
is relayed, a watch thread waits on the client socket; when the client closes it, the tap shuts the upstream sockets
of that request, so the model server sees the disconnect and stops generating, as it would with the client connected
directly. A request abandoned during an injected latency or a recovery wait is not forwarded again. The trace line of
an abandoned request has status 499 (nginx's code for a request the client closed) and whatever the upstream had sent.

A cloud upstream's API key comes from the macOS Keychain. --provider names an entry in the git-ignored local config
(--local-config, default runner/matrix-local.json):
  {"providers": {"<name>": {"base_url": "https://<host>/<version path>", "model": "<model id>",
                            "key": {"service": "<keychain service>", "account": "<keychain account>"}}}}
The tap forwards to the origin of base_url. Before it binds its port it reads the generic password stored under that
service and account through /usr/bin/security, over a pipe into its own memory; macOS may ask once to allow the read.
Each forwarded request loses the credential the client sent and carries the key in the header the client used for it,
Authorization as a Bearer token when the client sent none. The key never goes through argv or the environment and is
never written to the trace, stdout or stderr. It goes only to its own upstream: the header is not repeated on a
redirect, and a request target that does not start with "/" is refused, because the upstream URL is the origin with
the target appended.

Faults are decided in one of two ways, both deterministic from --fault-seed, and the decision is written into the trace
line as "fault" (null when nothing was injected). GET is never faulted.
  By request number (--fault-rate): sha256 of the seed and the request number n decides whether a POST is faulted and
  which fault it gets, so the same seed reproduces the same fault sequence on any machine.
  By wall clock (--fault-schedule uniform|clustered): the seed fixes --fault-windows fault windows, each
  --fault-window-s long with its own kind, and the arrangement places them within --fault-horizon-s seconds of the
  first POST, which starts the clock, at an offset the seed also fixes. uniform spaces them evenly; clustered puts
  --fault-cluster-size windows back to back in each segment with --fault-cluster-gap-s seconds between segments.
  --fault-anchor-request k starts the clock when the k-th POST arrives instead, counting POSTs in the order the tap
  numbers them, so a retry of the recovery layer, which keeps its request's number, does not count again and a shell's
  own resend does; the offset is then 0, so the first window of either arrangement opens as the k-th POST arrives and
  that POST meets it, and no POST before it gets a fault, on any try. --fault-kinds window (the default) draws
  each window's kind from the seed, the same kinds in the same order for both arrangements. --fault-kinds segment
  spreads the kinds as evenly as the window count allows and keeps that same set in both arrangements: uniform shuffles
  it over the windows, clustered sorts it by kind, cuts it into the segments and shuffles the segments, so every segment
  holds a single kind; a segment size that cannot hold a single kind is refused. Neither arrangement depends on how many
  requests a shell sends once the clock runs. A POST that arrives inside a window gets that window's fault. The schedule
  goes into the trace when the tap starts ({"event": "fault_schedule", ...}, with anchor_request and a clock naming that
  POST under an anchor); when the tap closes it appends {"event": "fault_exposure", ...} listing, per window, the request
  number of every try that arrived inside it (a request retried inside a window appears once per try, a window no
  request reached has an empty list) and how far the clock got. Under an anchor it also holds anchor_request,
  anchor_reached, and the request number (anchor_n) and arrival time (anchor_ts) of the POST that started the clock; a
  run that sent fewer POSTs has anchor_reached false, both null, elapsed_s null and every window empty.
Fault kinds:
  latency     sleep --fault-latency-ms before forwarding, then behave normally
  rate_limit  answer 429 with Retry-After and an OpenAI-style error body, upstream never called
  partial     forward, then deliver only the first --fault-partial-fraction of the body (or of the
              stream's chunks) and close without a terminator
  reset       close the connection with no response at all

Recovery (--recovery passthrough|fast|backoff|patient|jittered) retries a failed POST on the harness's behalf, the same
way for every harness, and only while nothing of the try's answer has reached the harness: when the try returns 429 or
a 5xx, or when its connection drops before anything could be handed over (before the response headers, before a
stream's first chunk, or before a plain body is whole). A 2xx stream reaches the harness as it arrives from its first
chunk on, retries left or not, so the harness's first-event and stream-idle deadlines meet the stream's own gaps. An
answer that then turns out cut still counts as failed in the trace (truncated, or dropped when its connection drops
mid-stream) but reaches the harness as it is and is not retried: a stream whose last event is not a terminal one ([DONE]
of Chat Completions, response.completed, failed or incomplete of the Responses API, message_stop of Anthropic Messages),
or a JSON body that does not parse. An injected partial fault is cut from the whole body, so its try is held and handed
over cut. Until 09-15 every try but the last was held until it was judged, and a cut answer was retried. The layer sees
only the try, never the fault schedule, so an injected latency is not a failure. passthrough never retries; fast
retries four times 0.5 s apart; backoff waits 1, 2, 4, 8 and 16 s; patient waits 31 s and retries once; jittered follows
OpenClaw's transient retry: up to 9 retries, each after 1 s doubling to at most 30 s, times 0.5 to 1.5 drawn from
--fault-seed and the request number, at most 30 s, and never shorter than the failed try's Retry-After. Each retry meets
the schedule again, so a window still open fails it again. The harness gets one try, the first the layer does not
retry; when no retry can follow, a stream goes out from its headers on. The trace line describes that try and carries
"recovery": the strategy, every try (start, wait before it, length, fault, status, outcome, usage, and the body of a
failed status), how many tries the layer retried instead of passing their failure on ("absorbed"), and the milliseconds
those tries and waits added before the delivered one ("extra_ms").
When the tap closes it appends {"event": "recovery_summary", ...} with the run's totals. Recovery cannot run with
--fault-rate: a retry keeps its request number and would draw the same fault.

Decoding (--decoding default|greedy) rewrites the sampling fields of every model request the same way for every
harness. greedy sets do_sample false, temperature 0 and top_p 1 on a POST whose JSON body names a model, whatever the
harness sent or left out; the trace line keeps the request as the harness sent it and carries "decoding": the mode,
the sampling fields as sent ("original", null for one the harness did not send) and the fields the upstream saw
("applied"). When the tap starts under greedy it appends {"event": "decoding", ...} naming the fields. default
forwards the body untouched and writes no decoding field, byte for byte as before the flag existed.

runner/replay.py runs a nominal trace through the same schedule and recovery code without a model.
"""
import argparse
import bisect
import email.utils
import hashlib
import http.client
import json
import math
import os
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

LOCAL_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "matrix-local.json")
SECURITY = "/usr/bin/security"
CREDENTIAL_HEADERS = ("authorization", "x-api-key", "x-goog-api-key")
DROP_REQ = {"host", "connection", "content-length", "accept-encoding", "transfer-encoding"}
DROP_LOG = {"cookie", "set-cookie", "proxy-authorization", *CREDENTIAL_HEADERS}
DROP_RESP = {"transfer-encoding", "connection", "content-length", "content-encoding"}
MAX_LOG = 8 * 1024 * 1024
FAULT_TYPES = ("latency", "rate_limit", "partial", "reset")
ARRANGEMENTS = ("uniform", "clustered")
KIND_MODES = ("window", "segment")
CLIENT_CLOSED = 499
INJECTED_RETRY_AFTER_S = 2
# The strategies and their fixed waits; jittered has none, recovery_wait computes each of its waits.
RECOVERY_WAITS_S = {"passthrough": (), "fast": (0.5, 0.5, 0.5, 0.5), "backoff": (1, 2, 4, 8, 16), "patient": (31,),
                    "jittered": None}
JITTERED_RETRIES = 9
# the outcomes of a failed try, and the ones the recovery layer retries: only while nothing of the answer has reached
# the client, so an answer that turns out cut is handed over as it is
RETRYABLE = ("status", "dropped", "truncated")
RETRIED_BEFORE_ANSWER = ("status", "dropped")
STREAM_ENDS = (b"[DONE]", b"response.completed", b"response.failed", b"response.incomplete", b"message_stop")
DECODING_MODES = ("default", "greedy")
# the sampling fields greedy rewrites on a model request, and their greedy values; do_sample false is what Zhipu
# documents for greedy decoding, temperature 0 and top_p 1 say the same to an OpenAI-style server
SAMPLING_FIELDS = ("do_sample", "temperature", "top_p")
GREEDY_FIELDS = {"do_sample": False, "temperature": 0, "top_p": 1}


def apply_decoding(body, mode):
    """The body a model request goes upstream with under this decoding mode, and the trace's decoding field: None
    under default, or when the body is not a JSON object naming a model (a harness's other POSTs pass through)."""
    if mode == "greedy":
        data = parse_body(body)
        if isinstance(data, dict) and "model" in data:
            original = {field: data.get(field) for field in SAMPLING_FIELDS}
            data.update(GREEDY_FIELDS)
            return json.dumps(data, ensure_ascii=False).encode("utf-8"), {
                "mode": mode, "original": original, "applied": dict(GREEDY_FIELDS)}
    return body, None


def parse_body(raw):
    if not raw:
        return None
    text = raw.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text[:MAX_LOG]


def unit(seed, n, salt):
    """Deterministic number in [0, 1) from the fault seed, the request number and a salt."""
    h = hashlib.sha256(("%d:%d:%s" % (seed, n, salt)).encode()).digest()
    return int.from_bytes(h[:8], "big") / float(1 << 64)


def body_cut(data, stream, ctype):
    """Whether a 2xx body is cut: a stream whose last event is not terminal, or a JSON body that does not parse."""
    if stream:
        body = data.rstrip(b"\r\n")
        last = body[max(body.rfind(b"\n\n"), body.rfind(b"\r\n\r\n")) + 1:]
        return not any(end in last for end in STREAM_ENDS)
    if "json" in ctype.lower():
        try:
            json.loads(data)
        except ValueError:
            return True
    return False


def usage_of(data, stream):
    """The usage an upstream response reports: the JSON body's, or the last one a stream carries."""
    try:
        if not stream:
            obj = json.loads(data)
            return obj.get("usage") if isinstance(obj, dict) else None
        for line in reversed(data.splitlines()):
            if line.startswith(b"data:") and b'"usage"' in line:
                obj = json.loads(line[5:])
                inner = obj.get("response") if isinstance(obj.get("response"), dict) else obj
                return inner.get("usage")
    except (ValueError, AttributeError):
        return None
    return None


def retry_after_s(headers):
    """Seconds a Retry-After header asks for, given as seconds or as an HTTP date; None without a usable one."""
    for name, value in headers:
        if name.lower() != "retry-after":
            continue
        try:
            return max(0.0, float(value))
        except ValueError:
            try:
                return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
            except (TypeError, ValueError):
                return None
    return None


def ordinal(k):
    return "%d%s" % (k, "th" if k % 100 in (11, 12, 13) else {1: "st", 2: "nd", 3: "rd"}.get(k % 10, "th"))


def recovery_retries(strategy):
    return JITTERED_RETRIES if strategy == "jittered" else len(RECOVERY_WAITS_S[strategy])


def recovery_wait(strategy, seed, n, retry, retry_after=None):
    """Seconds to wait before retry number retry (0 for the first) of request n, None when the strategy has no retry
    left. jittered is OpenClaw 2026.9.4's resolveTransientRetryDelayMs with the jitter drawn from the seed."""
    if retry >= recovery_retries(strategy):
        return None
    if strategy != "jittered":
        return RECOVERY_WAITS_S[strategy][retry]
    exponential_ms = min(30000, 1000 * 2 ** retry)
    jittered_ms = min(30000, math.floor(exponential_ms * (0.5 + unit(seed, n, "jitter-%d" % retry)) + 0.5))
    floor_ms = math.ceil(retry_after * 1000) if retry_after else 0
    return max(jittered_ms, floor_ms) / 1000.0


def provider_entry(path, name):
    """Upstream origin, Keychain service and Keychain account of one provider in the local config."""
    try:
        with open(path, encoding="utf-8") as f:
            entry = (json.load(f).get("providers") or {}).get(name) or {}
    except (OSError, ValueError) as e:
        raise SystemExit("tap: cannot read the local config %s: %s" % (path, e))
    parts, key = urlsplit(entry.get("base_url") or ""), entry.get("key") or {}
    if not (parts.scheme and parts.netloc and key.get("service") and key.get("account")):
        raise SystemExit("tap: provider %r in %s needs base_url, key.service and key.account" % (name, path))
    return "%s://%s" % (parts.scheme, parts.netloc), key["service"], key["account"]


def keychain_key(provider, service, account):
    """The generic password under service and account, read through the security tool into this process."""
    sys.stderr.write("tap: reading the %s key from the macOS Keychain, allow it if macOS asks\n" % provider)
    out = subprocess.run([SECURITY, "find-generic-password", "-s", service, "-a", account, "-w"],
                         stdin=subprocess.DEVNULL, capture_output=True)
    key = out.stdout.decode("utf-8", "replace").strip() if out.returncode == 0 else ""
    if not key:
        raise SystemExit("tap: no %s key read from the Keychain (security exit %d: %s)"
                         % (provider, out.returncode, out.stderr.decode("utf-8", "replace").strip()))
    # http.client quotes a header value it rejects in its exception, and the tap logs upstream exceptions
    if not all("!" <= c <= "~" for c in key):
        raise SystemExit("tap: the %s key in the Keychain is not a single-line ASCII token" % provider)
    return key


_request = threading.local()


def _track(sock):
    sockets = getattr(_request, "sockets", None)
    if sockets is not None:
        sockets.append(sock)


class _TrackedHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        _track(self.sock)


class _TrackedHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        _track(self.sock)


class _TrackedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_TrackedHTTPConnection, req)


class _TrackedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_TrackedHTTPSConnection, req, context=self._context)


# urlopen's own handler chain (system proxy, redirects), with connections that hand their sockets to the ClientWatch
# of the thread opening them
open_upstream = urllib.request.build_opener(_TrackedHTTPHandler, _TrackedHTTPSHandler).open


class ClientWatch:
    """Watches a client socket while its request is being served. When the client hangs up, the upstream sockets opened
    through open_upstream on the creating thread are shut down, so the upstream sees the disconnect too."""

    def __init__(self, conn):
        self.conn = conn
        self.sockets = []
        self.closed = threading.Event()
        self._done = threading.Event()
        _request.sockets = self.sockets
        threading.Thread(target=self._watch, daemon=True).start()

    def _probe(self, wait):
        """True once the client has hung up, False while it is still connected, None when it sent more bytes instead
        or the request is already over."""
        try:
            if not select.select([self.conn], [], [], wait)[0]:
                return False
            if self.conn.recv(1, socket.MSG_PEEK):
                return None
        except (OSError, ValueError):
            if self._done.is_set():
                return None
        self.closed.set()
        for sock in list(self.sockets):
            try:
                # the base method: an SSL socket keeps its state for the thread reading from it
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass
        return True

    def _watch(self):
        while not self._done.is_set() and self._probe(0.25) is False:
            pass

    def hung_up(self):
        """Checks now, for a write to the client that failed before the watch thread looked."""
        return self.closed.is_set() or self._probe(0) is True

    def stop(self):
        self._done.set()
        _request.sockets = None


class Faults:
    """Decides, per request number, whether to inject a fault and which one."""

    def __init__(self, rate=0.0, seed=0, types=FAULT_TYPES, latency_ms=3000, partial_fraction=0.5):
        self.rate = rate
        self.seed = seed
        self.types = tuple(t for t in types if t in FAULT_TYPES) or FAULT_TYPES
        self.latency_ms = latency_ms
        self.partial_fraction = partial_fraction

    def decide(self, n, t):
        if self.rate <= 0:
            return None
        u = unit(self.seed, n, "gate")
        if u >= self.rate:
            return None
        kind = self.types[int(unit(self.seed, n, "kind") * len(self.types))]
        f = {"n": n, "seed": self.seed, "rate": self.rate, "u": round(u, 6), "kind": kind}
        if kind == "latency":
            f["latency_ms"] = self.latency_ms
        elif kind == "partial":
            f["fraction"] = self.partial_fraction
        return f


class FaultSchedule:
    """Fault windows on the wall clock, fixed by the seed before the first request; see the module docstring."""

    def __init__(self, arrangement, seed, windows, window_s, horizon_s, cluster_size=None, cluster_gap_s=None,
                 types=FAULT_TYPES, latency_ms=3000, partial_fraction=0.5, kinds="window", anchor_request=None):
        types = tuple(t for t in types if t in FAULT_TYPES) or FAULT_TYPES
        clustered = arrangement == "clustered"
        if windows < 1 or window_s <= 0 or (clustered and (cluster_size < 1 or cluster_gap_s < 0)):
            raise ValueError("a schedule needs at least one window, a positive window length, and for clustered a "
                             "segment size of at least one and a gap of zero or more")
        if anchor_request is not None and anchor_request < 1:
            raise ValueError("--fault-anchor-request counts POSTs from 1")
        phase = unit(seed, 0, "schedule-phase") if anchor_request is None else 0.0
        if clustered:
            span = windows * window_s + (math.ceil(windows / cluster_size) - 1) * cluster_gap_s
            if span > horizon_s:
                raise ValueError("clustered windows span %g s, more than the %g s horizon" % (span, horizon_s))
            starts = [phase * (horizon_s - span) + i * window_s + (i // cluster_size) * cluster_gap_s
                      for i in range(windows)]
        else:
            slot = horizon_s / windows
            if window_s > slot:
                raise ValueError("%d windows of %g s do not fit evenly into %g s" % (windows, window_s, horizon_s))
            starts = [phase * (slot - window_s) + i * slot for i in range(windows)]
        clock = ({"clock": "first POST"} if anchor_request is None
                 else {"clock": ordinal(anchor_request) + " POST", "anchor_request": anchor_request})
        self.record = dict({"event": "fault_schedule", "arrangement": arrangement, "seed": seed, "window_s": window_s,
                            "horizon_s": horizon_s, "cluster_size": cluster_size, "cluster_gap_s": cluster_gap_s,
                            "kinds": kinds}, **clock, windows=[])
        for i, (start, kind) in enumerate(zip(starts, self._kinds(kinds, clustered, seed, windows, types, cluster_size))):
            w = {"i": i, "kind": kind, "start_s": round(start, 3), "end_s": round(start + window_s, 3)}
            if kind == "latency":
                w["latency_ms"] = latency_ms
            elif kind == "partial":
                w["fraction"] = partial_fraction
            self.record["windows"].append(w)
        self.starts = [w["start_s"] for w in self.record["windows"]]
        self.hits = [[] for _ in starts]
        self.t0 = None
        # under an anchor: the request numbers of the POSTs before it, and the number of the one that started the clock
        self.anchor_request, self.before, self.anchor_n = anchor_request, set(), None

    @staticmethod
    def _kinds(mode, clustered, seed, windows, types, cluster_size):
        """The kind of each window in placement order; see --fault-kinds in the module docstring."""
        if mode == "window":
            return [types[int(unit(seed, i, "schedule-kind") * len(types))] for i in range(windows)]
        extra = set(sorted(range(len(types)), key=lambda k: unit(seed, k, "kind-extra"))[:windows % len(types)])
        pool = [kind for k, kind in enumerate(types) for _ in range(windows // len(types) + (k in extra))]
        if not clustered:
            return [pool[j] for j in sorted(range(windows), key=lambda j: unit(seed, j, "kind-order"))]
        segments = [pool[s:s + cluster_size] for s in range(0, windows, cluster_size)]
        if any(len(set(segment)) > 1 for segment in segments):
            counts = ", ".join("%d %s" % (pool.count(kind), kind) for kind in types)
            raise ValueError("%s do not split into segments of %d with one kind each; give --fault-types a single kind "
                             "or a segment size that divides every count" % (counts, cluster_size))
        full = [segment for segment in segments if len(segment) == cluster_size]
        order = sorted(range(len(full)), key=lambda j: unit(seed, j, "segment-order"))
        # a shorter last segment keeps its place, so placement still puts cluster_size windows in each earlier segment
        return [kind for j in order for kind in full[j]] + [kind for segment in segments[len(full):] for kind in segment]

    def arrive(self, n, t):
        """POST number n arrives at t, the moment an anchor counts: the anchor_request-th POST starts the clock."""
        if self.anchor_request is None or self.t0 is not None:
            return
        if len(self.before) + 1 < self.anchor_request:
            self.before.add(n)
        else:
            self.t0, self.anchor_n = t, n

    def decide(self, n, t):
        if self.anchor_request is not None:
            if self.t0 is None or n in self.before:
                return None
        elif self.t0 is None:
            self.t0 = t
        offset = t - self.t0
        i = bisect.bisect_right(self.starts, offset) - 1
        if i < 0 or offset >= self.record["windows"][i]["end_s"]:
            return None
        self.hits[i].append(n)
        return dict(self.record["windows"][i], n=n, offset_s=round(offset, 3), arrangement=self.record["arrangement"])

    def exposure(self, t):
        anchor = ({} if self.anchor_request is None else
                  {"anchor_request": self.anchor_request, "anchor_reached": self.t0 is not None,
                   "anchor_n": self.anchor_n, "anchor_ts": self.t0})
        return dict({"event": "fault_exposure", "ts": t,
                     "elapsed_s": round(t - self.t0, 3) if self.t0 is not None else None},
                    **anchor, windows=[{"i": i, "requests": hits} for i, hits in enumerate(self.hits)])


class Tap(BaseHTTPRequestHandler):
    """build_server binds a subclass per server with its own upstream, key, trace, faults, recovery strategy, totals
    and request counter."""
    upstream = ""
    api_key = None
    trace_path = ""
    faults = Faults()
    recovery = None
    recovery_seed = 0
    recovery_totals = None
    decoding = "default"
    lock = threading.Lock()
    counter = [0]
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("tap %s %s\n" % (self.command, fmt % args))

    @classmethod
    def write_trace(cls, entry):
        with cls.lock:
            os.makedirs(os.path.dirname(cls.trace_path) or ".", exist_ok=True)
            with open(cls.trace_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _number(self, t):
        """The request's number; a POST also arrives at a fault schedule, whose anchor counts POSTs in this order."""
        with self.lock:
            self.counter[0] += 1
            if self.command == "POST" and isinstance(self.faults, FaultSchedule):
                self.faults.arrive(self.counter[0], t)
            return self.counter[0]

    def _logged_request_headers(self):
        keep = ("content-type", "user-agent", "anthropic-version", "x-stainless-lang")
        return {k: v for k, v in self.headers.items() if k.lower() not in DROP_LOG and k.lower() in keep}

    def _send_json(self, status, obj, extra=None):
        msg = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(msg)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(msg)
        self.wfile.flush()

    def _forward(self):
        t0 = time.time()
        if not self.path.startswith("/"):
            # the upstream URL is the origin with the target appended, so "@host/..." or ".host/..." would move the
            # request, and the key with it, to another host
            self._send_json(400, {"error": "tap forwards only request targets that start with /"})
            return
        n = self._number(t0)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        base = {"ts": t0, "n": n, "method": self.command, "path": self.path,
                "request_headers": self._logged_request_headers(), "request": parse_body(body)}
        if self.command == "POST":
            body, decoding = apply_decoding(body, self.decoding)
            if decoding:
                base["decoding"] = decoding
        watch = ClientWatch(self.connection)
        try:
            self._serve(t0, n, body, base, watch)
        finally:
            watch.stop()

    def _serve(self, t0, n, body, base, watch):
        """Tries the request until a try needs no retry, has started reaching the client, or the recovery strategy has
        none left, hands that try to the client and traces the request."""
        post = self.command == "POST"
        retries = recovery_retries(self.recovery) if post and self.recovery else 0
        tries, waits, t = [], [0], t0
        while True:
            with self.lock:
                fault = self.faults.decide(n, t) if post else None
            last = len(tries) == retries
            tried = self._try(t, body, fault, watch, live=last)
            tries.append(tried)
            if tried["outcome"] == "abandoned":
                return self._trace(t0, base, tries, waits, abandoned=True)
            if last or tried["delivered"] or tried["outcome"] not in RETRIED_BEFORE_ANSWER:
                break
            wait = recovery_wait(self.recovery, self.recovery_seed, n, len(tries) - 1, retry_after_s(tried["headers"]))
            waits.append(wait)
            if watch.closed.wait(wait):
                return self._trace(t0, base, tries, waits, abandoned=True, between_tries=True)
            t = time.time()
        delivered = tried["delivered"] or self._deliver(tried, watch)
        self._trace(t0, base, tries, waits, abandoned=not delivered)

    def _upstream_request(self, body):
        headers = {k: v for k, v in self.headers.items() if k.lower() not in DROP_REQ}
        headers["Accept-Encoding"] = "identity"
        keyed = {}
        if self.api_key is not None:
            # the key replaces whatever credential the client sent, in the header the client used for it
            sent = {k.lower() for k in headers if k.lower() in CREDENTIAL_HEADERS} or {"authorization"}
            headers = {k: v for k, v in headers.items() if k.lower() not in CREDENTIAL_HEADERS}
            keyed = {name: "Bearer " + self.api_key if name == "authorization" else self.api_key for name in sent}
        req = urllib.request.Request(self.upstream.rstrip("/") + self.path, data=body if body else None,
                                     method=self.command, headers=headers)
        for name, value in keyed.items():
            req.add_unredirected_header(name, value)  # not repeated on a redirect to another host
        return req

    def _try(self, t, body, fault, watch, live):
        """One try: an injected fault the tap answers itself, or a forward to the upstream after any injected latency.
        A stream reaches the client as it arrives, a 2xx stream from its first chunk on and any stream from its headers
        on when live is set because no retry can follow; nothing else reaches the client from here. A try that has
        started reaching the client comes back delivered, so it is not retried. A partial fault's body is held to be cut."""
        kind = fault["kind"] if fault else None
        tried = {"t": t, "fault": fault, "status": None, "headers": [], "stream": False, "data": b"", "full": b"",
                 "logged": None, "first_byte": None, "delivered": False, "error": None}

        def end(outcome, **fields):
            tried.update(fields, outcome=outcome, ms=round((time.time() - t) * 1000))
            return tried

        if kind == "rate_limit":
            error = {"error": {"message": "rate limited (injected by tap)", "type": "rate_limit_error",
                               "code": "rate_limit_exceeded"}}
            return end("status", status=429, data=json.dumps(error).encode(), logged={"injected": "rate_limit"},
                       headers=[("Content-Type", "application/json"), ("Retry-After", str(INJECTED_RETRY_AFTER_S))])
        if kind == "reset":
            return end("dropped", status=0, logged={"injected": "reset"})
        if kind == "latency" and watch.closed.wait(fault["latency_ms"] / 1000.0):
            return end("abandoned", status=CLIENT_CLOSED)
        try:
            resp = open_upstream(self._upstream_request(body), timeout=600)
        except urllib.error.HTTPError as e:
            resp = e
        except Exception as e:
            if watch.hung_up():
                return end("abandoned", status=CLIENT_CLOSED)
            return end("dropped", status=502, headers=[("Content-Type", "application/json")],
                       data=json.dumps({"error": "tap upstream failure", "detail": str(e)}).encode(),
                       logged={"error": str(e)}, error=str(e))
        status = resp.status if hasattr(resp, "status") else resp.code
        ctype = resp.headers.get("Content-Type", "")
        stream = "text/event-stream" in ctype
        partial = fault["fraction"] if kind == "partial" else None
        tried.update(status=status, headers=list(resp.headers.items()), stream=stream,
                     first_byte=None if stream else time.time())
        # a stream reaches the client as it arrives: from its headers on when no retry can follow, and otherwise from its
        # first chunk on, so a connection that drops before that chunk has sent the client nothing and the try can go
        # again; a try that has started reaching the client is delivered and is not retried
        relay = stream and partial is None and (live or 200 <= status < 300)
        if relay and live:
            if not self._send_head(tried, watch):
                resp.close()
                return end("abandoned", status=CLIENT_CLOSED)
            tried["delivered"] = True
        # read1 hands over what one upstream chunk holds; read(n) waits for n bytes and would hold tokens back
        read = getattr(resp, "read1", None) or resp.read
        collected = bytearray()
        while True:
            try:
                chunk = read(4096) if stream else resp.read()
            except Exception as e:
                if watch.hung_up():
                    resp.close()
                    return end("abandoned", status=CLIENT_CLOSED, full=bytes(collected),
                               logged=self._logged(collected, stream))
                tried["error"] = str(e)
                break
            if not chunk:
                break
            if tried["first_byte"] is None:
                tried["first_byte"] = time.time()
            collected.extend(chunk)
            if relay:
                if not ((tried["delivered"] or self._send_head(tried, watch)) and self._send(chunk, watch)):
                    resp.close()
                    return end("abandoned", status=CLIENT_CLOSED, full=bytes(collected),
                               logged=self._logged(collected, stream))
                tried["delivered"] = True
            if not stream:
                break
        resp.close()
        if watch.closed.is_set():
            # the watch shut the upstream because the client left; a shut socket reads as a clean end, not an error
            return end("abandoned", status=CLIENT_CLOSED, full=bytes(collected), logged=self._logged(collected, stream))
        full = bytes(collected)
        # a partial fault cuts by bytes, not by chunks: a dropped connection ends mid-event, and a single read can
        # hold the whole stream when the upstream is fast
        data = full if partial is None else full[:max(1, int(len(full) * partial))]
        if tried["error"] is not None or (relay and not tried["delivered"]):
            # a read that failed, or a stream that ended before its first chunk reached the client
            outcome = "dropped"
            if tried["delivered"]:
                self.close_connection = True  # the client saw the stream stop where the upstream's did
        elif status == 429 or status >= 500:
            outcome = "status"
        elif 200 <= status < 300 and body_cut(data, stream, ctype):
            outcome = "truncated"
        else:
            outcome = "complete"
        return end(outcome, data=data, full=full, logged=self._logged(collected, stream))

    @staticmethod
    def _logged(collected, stream):
        return bytes(collected).decode("utf-8", "replace")[:MAX_LOG] if stream else parse_body(bytes(collected))

    def _send_head(self, tried, watch):
        """Status line and headers of a try to the client; False when the client is gone."""
        try:
            self.send_response(tried["status"])
            for k, v in tried["headers"]:
                if k.lower() not in DROP_RESP:
                    self.send_header(k, v)
            self.send_header("Connection", "close")
            if not tried["stream"]:
                self.send_header("Content-Length", str(len(tried["data"])))
            self.end_headers()
            return True
        except OSError:
            if watch.hung_up():
                return False
            raise

    def _send(self, data, watch):
        try:
            self.wfile.write(data)
            self.wfile.flush()
            return True
        except OSError:
            if watch.hung_up():
                return False
            raise

    def _deliver(self, tried, watch):
        """Hands a held try to the client; False when the client is gone."""
        if tried["status"] == 0:
            self.close_connection = True
            try:
                self.connection.shutdown(1)
            except OSError:
                pass
            return True
        return self._send_head(tried, watch) and self._send(tried["data"], watch)

    def _trace(self, t0, base, tries, waits, abandoned, between_tries=False):
        last = tries[-1]
        seen = None if between_tries else last
        entry = dict(base, status=CLIENT_CLOSED if abandoned else last["status"], ms=round((time.time() - t0) * 1000),
                     first_byte_ms=round((seen["first_byte"] - t0) * 1000) if seen and seen["first_byte"] else None,
                     response=seen["logged"] if seen else None, stream=last["stream"],
                     fault=seen["fault"] if seen else None)
        if abandoned:
            self.close_connection = True
        if self.recovery and self.command == "POST":
            absorbed = len(tries) - (0 if between_tries else 1)
            extra_ms = entry["ms"] if between_tries else round((last["t"] - t0) * 1000)
            entry["recovery"] = {
                "strategy": self.recovery, "absorbed": absorbed, "extra_ms": extra_ms,
                "tries": [{"try": i, "start_ms": round((x["t"] - t0) * 1000), "wait_s": waits[i], "ms": x["ms"],
                           "fault": x["fault"], "status": x["status"], "outcome": x["outcome"],
                           "usage": usage_of(x["full"], x["stream"]), "error": x["error"],
                           "response": x["logged"] if x["outcome"] == "status" else None}
                          for i, x in enumerate(tries)]}
            with self.lock:
                totals = self.recovery_totals
                totals["requests"] += 1
                totals["retried"] += len(tries) > 1
                totals["absorbed"] += absorbed
                totals["extra_ms"] += extra_ms
        self.write_trace(entry)

    def do_GET(self):
        self._forward()

    def do_POST(self):
        self._forward()

    def do_PUT(self):
        self._forward()

    def do_DELETE(self):
        self._forward()


class TapServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_close(self):
        super().server_close()
        handler = self.RequestHandlerClass
        now = time.time()
        if isinstance(handler.faults, FaultSchedule):
            handler.write_trace(handler.faults.exposure(now))
        if handler.recovery:
            waits = RECOVERY_WAITS_S[handler.recovery]
            handler.write_trace(dict(handler.recovery_totals, event="recovery_summary", ts=now,
                                     strategy=handler.recovery, retries=recovery_retries(handler.recovery),
                                     waits_s=list(waits) if waits is not None else None, seed=handler.recovery_seed))


def add_fault_arguments(ap):
    """The fault and recovery flags, shared by the tap and runner/replay.py."""
    ap.add_argument("--fault-rate", type=float, default=0.0, help="share of POSTs that get a fault, 0 disables injection")
    ap.add_argument("--fault-seed", type=int, default=0,
                    help="seed for the deterministic faults and for the jitter of the jittered recovery")
    ap.add_argument("--fault-types", default=",".join(FAULT_TYPES), help="comma list from: " + ",".join(FAULT_TYPES))
    ap.add_argument("--fault-latency-ms", type=int, default=3000)
    ap.add_argument("--fault-partial-fraction", type=float, default=0.5)
    ap.add_argument("--fault-schedule", choices=ARRANGEMENTS, default=None,
                    help="decide faults by wall-clock windows arranged this way, instead of --fault-rate")
    ap.add_argument("--fault-windows", type=int, default=None, help="schedule: number of fault windows")
    ap.add_argument("--fault-window-s", type=float, default=None, help="schedule: length of each window in seconds")
    ap.add_argument("--fault-horizon-s", type=float, default=None,
                    help="schedule: the windows fall within this many seconds of the first POST")
    ap.add_argument("--fault-anchor-request", type=int, default=None,
                    help="schedule: start the clock when the k-th POST arrives, with the first window opening then; "
                         "no earlier POST gets a fault")
    ap.add_argument("--fault-cluster-size", type=int, default=None, help="clustered: windows per segment")
    ap.add_argument("--fault-cluster-gap-s", type=float, default=None, help="clustered: seconds between segments")
    ap.add_argument("--fault-kinds", choices=KIND_MODES, default="window",
                    help="schedule: window draws a kind per window; segment keeps the kinds even and one kind per "
                         "clustered segment")
    ap.add_argument("--recovery", choices=tuple(RECOVERY_WAITS_S), default=None,
                    help="retry failed POSTs for the harness: passthrough, fast (4 x 0.5 s), backoff (1, 2, 4, 8, 16 s), "
                         "patient (31 s, once) or jittered (OpenClaw's transient retry, up to 9)")


def faults_from_args(ap, args):
    """The fault decider the flags describe; flags that contradict each other are an argparse error."""
    if args.recovery and args.fault_rate > 0:
        ap.error("--recovery cannot run with --fault-rate: a retry keeps its request number and would draw the same "
                 "fault; use --fault-schedule")
    types = [t.strip() for t in args.fault_types.split(",") if t.strip()]
    if not args.fault_schedule:
        if args.fault_anchor_request is not None:
            ap.error("--fault-anchor-request starts the clock of a --fault-schedule, and none is given")
        return Faults(rate=args.fault_rate, seed=args.fault_seed, types=types,
                      latency_ms=args.fault_latency_ms, partial_fraction=args.fault_partial_fraction)
    if args.fault_rate > 0:
        ap.error("--fault-schedule and --fault-rate are two ways to decide faults, give one")
    needed = ["fault_windows", "fault_window_s", "fault_horizon_s"]
    if args.fault_schedule == "clustered":
        needed += ["fault_cluster_size", "fault_cluster_gap_s"]
    missing = ["--" + name.replace("_", "-") for name in needed if getattr(args, name) is None]
    if missing:
        ap.error("--fault-schedule %s needs %s" % (args.fault_schedule, " ".join(missing)))
    try:
        return FaultSchedule(args.fault_schedule, args.fault_seed, args.fault_windows, args.fault_window_s,
                             args.fault_horizon_s, args.fault_cluster_size, args.fault_cluster_gap_s, types,
                             args.fault_latency_ms, args.fault_partial_fraction, kinds=args.fault_kinds,
                             anchor_request=args.fault_anchor_request)
    except ValueError as e:
        ap.error(str(e))


def build_server(argv=None):
    """Parse the tap arguments and return (server, args). Port 0 binds a free port; read it from server_address.
    With --provider, args.upstream is set to the provider's origin and its key is read before the port is bound."""
    ap = argparse.ArgumentParser(prog="tap_proxy")
    target = ap.add_mutually_exclusive_group(required=True)
    target.add_argument("--upstream", help="model server base URL, e.g. http://127.0.0.1:8080")
    target.add_argument("--provider", help="provider in --local-config: forward to the origin of its base_url with its "
                                           "API key from the macOS Keychain")
    ap.add_argument("--local-config", default=LOCAL_CONFIG, help="git-ignored provider table that --provider reads")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--trace", required=True, help="JSONL file to append every exchange to")
    ap.add_argument("--decoding", choices=DECODING_MODES, default="default",
                    help="greedy rewrites every model request's sampling fields to do_sample false, temperature 0, "
                         "top_p 1 and records the fields as sent; default forwards them untouched")
    add_fault_arguments(ap)
    args = ap.parse_args(argv)
    api_key = None
    if args.provider:
        args.upstream, service, account = provider_entry(args.local_config, args.provider)
        api_key = keychain_key(args.provider, service, account)
    faults = faults_from_args(ap, args)
    handler = type("Tap", (Tap,), {"upstream": args.upstream, "api_key": api_key, "trace_path": args.trace,
                                   "faults": faults, "recovery": args.recovery, "recovery_seed": args.fault_seed,
                                   "decoding": args.decoding, "counter": [0],
                                   "recovery_totals": {"requests": 0, "retried": 0, "absorbed": 0, "extra_ms": 0}})
    srv = TapServer((args.host, args.port), handler)
    if isinstance(faults, FaultSchedule):
        handler.write_trace(dict(faults.record, ts=time.time()))
    if args.decoding != "default":
        handler.write_trace({"event": "decoding", "mode": args.decoding, "fields": dict(GREEDY_FIELDS), "ts": time.time()})
    return srv, args


def main(argv=None):
    srv, args = build_server(argv)
    keyed = ", %s key from the Keychain" % args.provider if args.provider else ""
    anchor = (" from the %s POST" % ordinal(args.fault_anchor_request)) if args.fault_anchor_request else ""
    faults = ("fault schedule %s seed %d%s" % (args.fault_schedule, args.fault_seed, anchor) if args.fault_schedule
              else "fault rate %.2f seed %d" % (args.fault_rate, args.fault_seed))
    recovery = ", recovery %s" % args.recovery if args.recovery else ""
    decoding = ", decoding %s" % args.decoding if args.decoding != "default" else ""
    sys.stderr.write("tap listening on http://%s:%d -> %s%s, trace %s, %s%s%s\n"
                     % (args.host, srv.server_address[1], args.upstream, keyed, args.trace, faults, recovery, decoding))
    # SIGTERM ends the process through server_close, so the exposure and recovery summary lines are written
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
