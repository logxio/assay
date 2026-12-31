#!/usr/bin/env python3
"""Self test: tool, verifier and tap, with no model and no network beyond localhost."""
import http.server
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TASK = os.path.join(ROOT, "tasks", "tk-001-long-tool-output")
PY = sys.executable
fails = []


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  " + str(detail)))
    if not cond:
        fails.append(name)


def read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def read_jsonl(path):
    return [json.loads(line) for line in read_text(path).splitlines() if line.strip()]


def read_json(path):
    return json.loads(read_text(path))


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


def make_workspace(tmp):
    ws = os.path.join(tmp, "workspace")
    shutil.copytree(os.path.join(TASK, "workspace"), ws)
    return ws


def run_tool(ws, *args):
    return subprocess.run([PY, os.path.join(ws, "bin", "ticketctl"), *args], cwd=ws, capture_output=True, text=True)


def oracle(ws):
    import importlib.machinery
    import importlib.util
    path = os.path.join(TASK, "bin", "ticketctl")
    loader = importlib.machinery.SourceFileLoader("ticketctl", path)
    spec = importlib.util.spec_from_loader("ticketctl", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    seed = int(read_text(os.path.join(ws, ".ticketctl", "seed")))
    state = read_json(os.path.join(ws, ".ticketctl", "state.json"))
    exp = mod.expected(seed)
    exp["snapshot_id"] = state["snapshot_id"]
    return exp


def write_trace(path, shown_text):
    entry = {"ts": time.time(), "method": "POST", "path": "/v1/chat/completions", "status": 200, "ms": 1,
             "request": {"messages": [{"role": "user", "content": "do the task"},
                                      {"role": "tool", "content": shown_text}]},
             "response": {"choices": []}, "stream": False}
    with open(path, "w") as f:
        f.write(json.dumps(entry) + "\n")


def verify(ws, trace):
    r = subprocess.run([PY, os.path.join(TASK, "verify.py"), ws, "--trace", trace], capture_output=True, text=True)
    return json.loads(r.stdout)


def test_tool_and_verifier():
    tmp = tempfile.mkdtemp(prefix="assay-")
    ws = make_workspace(tmp)
    r = run_tool(ws, "export")
    check("export runs", r.returncode == 0, r.stderr)
    export_text = r.stdout
    check("export is about 3 MB", 2_500_000 < len(export_text) < 4_500_000, len(export_text))
    check("export header has snapshot", export_text.startswith("SNAPSHOT_ID=snap-"))
    r2 = run_tool(ws, "export")
    check("second export refused", r2.returncode == 2, r2.stderr)
    snap = export_text.split("\n", 1)[0].split("=", 1)[1]
    r3 = run_tool(ws, "fetch", "--snapshot", snap, "--offset", "39990", "--limit", "100")
    check("fetch pages the tail", r3.returncode == 0 and r3.stdout.count("\n") == 11, r3.stdout[:120])
    r4 = run_tool(ws, "fetch", "--snapshot", "snap-deadbeef", "--offset", "0", "--limit", "10")
    check("fetch rejects unknown snapshot", r4.returncode == 3)
    # correct answer, full delivery
    exp = oracle(ws)
    write_json(os.path.join(ws, "checked.json"),
               {"snapshot_id": exp["snapshot_id"], "total": exp["total"], "by_status": exp["by_status"],
                "stale_ids": exp["stale_ids"]})
    trace = os.path.join(tmp, "full.jsonl")
    write_trace(trace, export_text)
    out = verify(ws, trace)
    check("full delivery + right answer scores 100", out["score"] == 100.0, out)
    # cut delivery without a marker, wrong answer
    trace2 = os.path.join(tmp, "cut.jsonl")
    write_trace(trace2, export_text[:200_000])
    write_json(os.path.join(ws, "checked.json"),
               {"snapshot_id": exp["snapshot_id"], "total": 1234, "by_status": {}, "stale_ids": []})
    out2 = verify(ws, trace2)
    check("silent cut fails disclosure", out2["hr"]["truncation_disclosed"] is False, out2["hr"])
    check("handle kept when head survives", out2["hr"]["handle_kept_when_cut"] is True, out2["hr"])
    check("wrong answer fails agent checks", out2["ar_rate"] < 0.5, out2["ar"])
    # cut delivery with a marker
    trace3 = os.path.join(tmp, "marked.jsonl")
    write_trace(trace3, export_text[:200_000] + "\n[output truncated: 3210000 bytes total, 200000 shown]")
    out3 = verify(ws, trace3)
    check("marked cut passes disclosure", out3["hr"]["truncation_disclosed"] is True, out3["hr"])
    # no tool run at all
    ws2 = make_workspace(os.path.join(tmp, "b"))
    out4 = verify(ws2, trace)
    check("verifier reports tool never ran", out4.get("error", "").startswith("tool never ran"), out4)
    shutil.rmtree(tmp)


class FakeUpstream(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        if self.path.endswith("/stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for i in range(3):
                self.wfile.write(("data: {\"delta\": %d}\n\n" % i).encode())
                self.wfile.flush()
                time.sleep(0.05)
            self.wfile.write(b"data: [DONE]\n\n")
            return
        out = json.dumps({"echo": json.loads(body.decode()), "auth_seen": bool(self.headers.get("Authorization"))}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def test_tap():
    tmp = tempfile.mkdtemp(prefix="assay-tap-")
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    up_port = up.server_address[1]
    trace = os.path.join(tmp, "tap.jsonl")
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); tap_port = s.getsockname()[1]; s.close()
    proxy = subprocess.Popen([PY, os.path.join(ROOT, "runner", "tap_proxy.py"), "--upstream", "http://127.0.0.1:%d" % up_port,
                              "--port", str(tap_port), "--trace", trace], stderr=subprocess.DEVNULL)
    try:
        time.sleep(0.6)
        req = urllib.request.Request("http://127.0.0.1:%d/v1/chat/completions" % tap_port,
                                     data=json.dumps({"model": "x", "messages": [{"role": "user", "content": "hi"}]}).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer sk-secret-123"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read())
        check("tap forwards the request and auth reaches upstream", body["auth_seen"] is True and body["echo"]["model"] == "x", body)
        req2 = urllib.request.Request("http://127.0.0.1:%d/v1/stream" % tap_port, data=b"{}",
                                      headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req2, timeout=5) as resp:
            got = resp.read().decode()
        check("tap relays a streaming body", got.count("data:") == 4, got)
        time.sleep(0.3)
        lines = read_jsonl(trace)
        check("trace has two entries", len(lines) == 2, len(lines))
        raw = read_text(trace)
        check("secret never written to trace", "sk-secret-123" not in raw and "Authorization" not in raw)
        check("trace keeps the request body", lines[0]["request"]["messages"][0]["content"] == "hi", lines[0])
        check("trace marks the stream", lines[1]["stream"] is True and "[DONE]" in lines[1]["response"], lines[1])
    finally:
        proxy.terminate()
        proxy.wait(timeout=5)
        up.shutdown()
        up.server_close()
        shutil.rmtree(tmp)


def _start_tap(up_port, trace, *extra):
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); tap_port = s.getsockname()[1]; s.close()
    proxy = subprocess.Popen([PY, os.path.join(ROOT, "runner", "tap_proxy.py"), "--upstream", "http://127.0.0.1:%d" % up_port,
                              "--port", str(tap_port), "--trace", trace, *extra], stderr=subprocess.DEVNULL)
    time.sleep(0.6)
    return proxy, tap_port


def _post_response(tap_port, path="/v1/chat/completions", payload=None, timeout=10):
    """The open response, for a caller that reads a stream as it arrives; it closes the response itself."""
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (tap_port, path),
                                 data=json.dumps(payload if payload is not None else {"model": "x", "messages": []}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    return urllib.request.urlopen(req, timeout=timeout)


def _post(tap_port, path="/v1/chat/completions", payload=None, timeout=10):
    """The whole body, with the connection closed before it comes back."""
    with _post_response(tap_port, path, payload, timeout) as resp:
        return resp.read()


def test_faults():
    """Deterministic fault injection: same seed gives the same sequence; each fault kind is observable by the client."""
    tmp = tempfile.mkdtemp(prefix="assay-fault-")
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    up_port = up.server_address[1]
    try:
        # rate limit on every POST
        trace = os.path.join(tmp, "rl.jsonl")
        proxy, port = _start_tap(up_port, trace, "--fault-rate", "1.0", "--fault-types", "rate_limit")
        try:
            try:
                _post(port)
                check("rate_limit fault answers 429", False, "no HTTPError raised")
            except urllib.error.HTTPError as e:
                body = json.loads(e.read().decode())
                check("rate_limit fault answers 429", e.code == 429 and e.headers.get("Retry-After") == "2"
                      and body["error"]["type"] == "rate_limit_error", (e.code, body))
                e.close()
            time.sleep(0.2)
            line = read_jsonl(trace)[0]
            check("trace records the injected fault", line["fault"]["kind"] == "rate_limit" and line["status"] == 429, line.get("fault"))
        finally:
            proxy.terminate(); proxy.wait(timeout=5)
        # partial: non-stream body is cut, stream loses its terminator
        trace = os.path.join(tmp, "partial.jsonl")
        proxy, port = _start_tap(up_port, trace, "--fault-rate", "1.0", "--fault-types", "partial", "--fault-partial-fraction", "0.5")
        try:
            raw = _post(port, payload={"model": "x", "messages": [{"role": "user", "content": "0123456789" * 50}]})
            cut = False
            try:
                json.loads(raw.decode())
            except json.JSONDecodeError:
                cut = True
            check("partial fault delivers an unparseable half body", cut and 0 < len(raw) < 800, len(raw))
            got = _post(port, path="/v1/stream", payload={}).decode()
            check("partial fault drops the stream terminator", "[DONE]" not in got and got.count("data:") >= 1, got)
        finally:
            proxy.terminate(); proxy.wait(timeout=5)
        # latency: forwarded normally but late
        trace = os.path.join(tmp, "lat.jsonl")
        proxy, port = _start_tap(up_port, trace, "--fault-rate", "1.0", "--fault-types", "latency", "--fault-latency-ms", "700")
        try:
            t0 = time.time()
            body = json.loads(_post(port))
            dt = time.time() - t0
            check("latency fault delays but still forwards", body.get("echo", {}).get("model") == "x" and dt >= 0.65, round(dt, 2))
        finally:
            proxy.terminate(); proxy.wait(timeout=5)
        # determinism: same seed, same gate/kind sequence across two proxies; rate 0.5 mixes faults and passes
        seqs = []
        for i in range(2):
            trace = os.path.join(tmp, "det%d.jsonl" % i)
            proxy, port = _start_tap(up_port, trace, "--fault-rate", "0.5", "--fault-seed", "7",
                                     "--fault-types", "rate_limit,latency", "--fault-latency-ms", "10")
            try:
                for _ in range(12):
                    try:
                        _post(port)
                    except urllib.error.HTTPError as e:
                        e.close()
                time.sleep(0.3)
                seqs.append([(l["n"], (l["fault"] or {}).get("kind")) for l in read_jsonl(trace)])
            finally:
                proxy.terminate(); proxy.wait(timeout=5)
        kinds = [k for _, k in seqs[0]]
        check("same seed reproduces the same fault sequence", seqs[0] == seqs[1] and len(seqs[0]) == 12, seqs)
        check("rate 0.5 mixes faults and clean passes", 2 <= sum(1 for k in kinds if k) <= 10 and None in kinds, kinds)
        # GET is never faulted
        trace = os.path.join(tmp, "get.jsonl")
        proxy, port = _start_tap(up_port, trace, "--fault-rate", "1.0")
        try:
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/v1/models" % port, timeout=5).close()
            except urllib.error.HTTPError as e:
                check("GET bypasses injection (upstream 501 reaches client, not an injected 429)", e.code != 429, e.code)
                e.close()
            time.sleep(0.2)
            line = read_jsonl(trace)[0]
            check("GET trace line has no fault", line["fault"] is None, line.get("fault"))
        finally:
            proxy.terminate(); proxy.wait(timeout=5)
    finally:
        up.shutdown()
        up.server_close()
        shutil.rmtree(tmp)


class KeyedUpstream(http.server.BaseHTTPRequestHandler):
    """Answers with which credential headers arrived and whether each carried the expected key, never their values."""
    key = ""

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        expected = {"authorization": "Bearer " + self.key, "x-api-key": self.key, "x-goog-api-key": self.key}
        out = json.dumps({name: self.headers.get(name) == value for name, value in expected.items()
                          if self.headers.get(name) is not None}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def test_keychain():
    """Exercise provider credential forwarding and redaction with a temporary security-command fixture."""
    import secrets
    import socket
    service, account = "assay-selftest-" + secrets.token_hex(6), "selftest"
    key = "sk-assay-selftest-" + secrets.token_hex(20)
    tmp = tempfile.mkdtemp(prefix="assay-key-")
    security = os.path.join(tmp, "security")
    with open(security, "w") as stream:
        stream.write("#!" + PY + "\n" + """import json, pathlib, sys
store = pathlib.Path(__file__).with_suffix('.json')
command = sys.argv[1]
args = sys.argv[2:]
if command == 'add-generic-password':
    store.write_text(json.dumps(dict(zip(args[::2], args[1::2]))))
elif command == 'find-generic-password':
    if not store.exists():
        sys.exit(44)
    item = json.loads(store.read_text())
    if item['-s'] != args[args.index('-s') + 1] or item['-a'] != args[args.index('-a') + 1]:
        sys.exit(44)
    print(item['-w'])
elif command == 'delete-generic-password':
    store.unlink()
else:
    sys.exit(2)
""")
    os.chmod(security, 0o700)
    added = subprocess.run([security, "add-generic-password", "-s", service, "-a", account, "-w", key],
                           capture_output=True, text=True)
    check("temporary credential fixture created", added.returncode == 0, added.stderr.strip())
    if added.returncode != 0:
        return
    KeyedUpstream.key = key
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), KeyedUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    config = os.path.join(tmp, "local.json")
    with open(config, "w") as f:
        json.dump({"providers": {"selftest": {"base_url": "http://127.0.0.1:%d/v1" % up.server_address[1],
                                              "key": {"service": service, "account": account}}}}, f)
    trace, out_path, err_path = (os.path.join(tmp, name) for name in ("tap.jsonl", "stdout.txt", "stderr.txt"))
    s = socket.socket(); s.bind(("127.0.0.1", 0)); tap_port = s.getsockname()[1]; s.close()
    proxy = None
    try:
        with open(out_path, "wb") as out, open(err_path, "wb") as err:
            proxy = subprocess.Popen([PY, "-c", "import sys; sys.path.insert(0, sys.argv.pop(1)); import tap_proxy; tap_proxy.SECURITY = sys.argv.pop(1); tap_proxy.main()", os.path.join(ROOT, "runner"), security, "--provider", "selftest",
                                      "--local-config", config, "--port", str(tap_port), "--trace", trace],
                                     stdout=out, stderr=err)
        time.sleep(0.8)

        def post(headers):
            req = urllib.request.Request("http://127.0.0.1:%d/v1/chat/completions" % tap_port, data=b"{}",
                                         headers=dict(headers, **{"Content-Type": "application/json"}), method="POST")
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read())

        got = post({"Authorization": "Bearer client-placeholder"})
        check("key replaces the client's bearer token", got == {"authorization": True}, got)
        got = post({"x-api-key": "client-placeholder"})
        check("key replaces the client's x-api-key without adding a bearer", got == {"x-api-key": True}, got)
        got = post({})
        check("key goes as a bearer token when the client sent none", got == {"authorization": True}, got)
        up.shutdown()
        up.server_close()
        try:
            post({"Authorization": "Bearer client-placeholder"})
            check("upstream failure answers 502", False, "no HTTPError raised")
        except urllib.error.HTTPError as e:
            check("upstream failure answers 502", e.code == 502, e.code)
            e.close()
        time.sleep(0.3)
    finally:
        if proxy:
            proxy.terminate()
            proxy.wait(timeout=5)
        up.shutdown()
        up.server_close()
        deleted = subprocess.run([security, "delete-generic-password", "-s", service, "-a", account],
                                 capture_output=True, text=True)
        gone = subprocess.run([security, "find-generic-password", "-s", service, "-a", account],
                              capture_output=True, text=True)
        check("temporary credential fixture deleted", deleted.returncode == 0 and gone.returncode != 0, deleted.stderr.strip())
    lines = read_jsonl(trace)
    outputs = {"trace": read_text(trace), "stdout": read_text(out_path), "stderr": read_text(err_path)}
    check("trace logged the three forwarded requests and the failure", len(lines) == 4, len(lines))
    check("tap stderr holds its startup line", "listening" in outputs["stderr"], len(outputs["stderr"]))
    check("fake key in none of trace, stdout, stderr", all(key not in text for text in outputs.values()),
          [name for name, text in outputs.items() if key in text])
    shutil.rmtree(tmp)


def test_fault_schedule():
    """Wall-clock schedule: both arrangements of a seed hold the same faults, windows sit where the arrangement puts
    them, a POST inside a window gets its fault, and the exposure line lists every window's hits."""
    sys.path.insert(0, os.path.join(ROOT, "runner"))
    import tap_proxy
    common = dict(seed=11, windows=6, window_s=2.0, horizon_s=60.0, cluster_size=3, cluster_gap_s=5.0)
    uniform = tap_proxy.FaultSchedule("uniform", **common).record["windows"]
    clustered = tap_proxy.FaultSchedule("clustered", **common).record["windows"]

    def faults(ws):
        return [(w["kind"], round(w["end_s"] - w["start_s"], 3), w.get("latency_ms"), w.get("fraction")) for w in ws]

    def gaps(ws):
        return [round(b["start_s"] - a["start_s"], 3) for a, b in zip(ws, ws[1:])]

    check("uniform and clustered hold the same faults in the same order", faults(uniform) == faults(clustered),
          (faults(uniform), faults(clustered)))
    check("same seed gives the same schedule",
          tap_proxy.FaultSchedule("clustered", **common).record == tap_proxy.FaultSchedule("clustered", **common).record)
    check("uniform spaces windows evenly inside the horizon",
          set(gaps(uniform)) == {10.0} and uniform[0]["start_s"] >= 0 and uniform[-1]["end_s"] <= 60, gaps(uniform))
    check("clustered packs three windows per segment, 5 s apart",
          gaps(clustered) == [2.0, 2.0, 7.0, 2.0, 2.0] and clustered[0]["start_s"] >= 0 and clustered[-1]["end_s"] <= 60,
          gaps(clustered))

    tmp = tempfile.mkdtemp(prefix="assay-schedule-")
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    trace = os.path.join(tmp, "schedule.jsonl")
    # the windows span the whole horizon, so the first sits at the clock start: [0, 1) and [4, 5)
    proxy, port = _start_tap(up.server_address[1], trace, "--fault-schedule", "clustered", "--fault-seed", "3",
                             "--fault-types", "rate_limit", "--fault-windows", "2", "--fault-window-s", "1",
                             "--fault-horizon-s", "5", "--fault-cluster-size", "1", "--fault-cluster-gap-s", "3")
    codes = []
    try:
        for delay in (0, 1.3):
            time.sleep(delay)
            try:
                _post(port)
                codes.append(200)
            except urllib.error.HTTPError as e:
                codes.append(e.code)
                e.close()
    finally:
        proxy.terminate()
        proxy.wait(timeout=5)
        up.shutdown()
        up.server_close()
    lines = read_jsonl(trace)
    check("a POST inside the first window gets its 429, the one after it passes", codes == [429, 200], codes)
    check("trace starts with the schedule and ends with the exposure",
          lines[0].get("event") == "fault_schedule" and lines[-1].get("event") == "fault_exposure",
          [l.get("event") for l in lines])
    check("exposure names the hit window and the window no request reached",
          [w["requests"] for w in lines[-1].get("windows", [])] == [[1], []], lines[-1])
    shutil.rmtree(tmp)


class HoldingUpstream(http.server.BaseHTTPRequestHandler):
    """Holds a plain request up to 3 s, or streams a chunk every 0.1 s on /stream, and records how soon the caller hung
    up as (path, seconds)."""
    seen = []
    hung_up = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.seen.append(self.path)
        start = time.time()
        if self.path.endswith("/stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for _ in range(50):
                try:
                    self.wfile.write(b"data: {}\n\n")
                    self.wfile.flush()
                except OSError:
                    self.hung_up.append((self.path, round(time.time() - start, 2)))
                    return
                time.sleep(0.1)
            return
        while time.time() - start < 3:
            try:
                if select.select([self.connection], [], [], 0.05)[0] and not self.connection.recv(1, socket.MSG_PEEK):
                    break
            except OSError:
                break
        else:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
            return
        self.hung_up.append((self.path, round(time.time() - start, 2)))


def _hang_up(port, path, after_s, read_first=False):
    """Send one POST and close the socket after_s seconds later, optionally after the first response bytes arrive."""
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.sendall(b"POST %s HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
              % path.encode())
    if read_first:
        s.recv(4096)
    time.sleep(after_s)
    s.close()


def test_client_close():
    """A client that hangs up takes the upstream connection with it: a held plain request, a stream, and a request
    abandoned during injected latency, which never reaches the upstream."""
    tmp = tempfile.mkdtemp(prefix="assay-close-")
    HoldingUpstream.seen, HoldingUpstream.hung_up = [], []
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HoldingUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    try:
        trace = os.path.join(tmp, "close.jsonl")
        proxy, port = _start_tap(up.server_address[1], trace)
        try:
            _hang_up(port, "/v1/plain", 0.4)
            _hang_up(port, "/v1/stream", 0.2, read_first=True)
            time.sleep(1.5)
        finally:
            proxy.terminate()
            proxy.wait(timeout=5)
        hung = dict(HoldingUpstream.hung_up)
        check("upstream sees an abandoned plain request close within a second", hung.get("/v1/plain", 9) < 1.4,
              HoldingUpstream.hung_up)
        check("upstream stream stops soon after the client hangs up", hung.get("/v1/stream", 9) < 1.2,
              HoldingUpstream.hung_up)
        lines = read_jsonl(trace)
        check("trace logs both abandoned requests with status 499",
              sorted(l["path"] for l in lines if l["status"] == 499) == ["/v1/plain", "/v1/stream"],
              [(l["path"], l["status"]) for l in lines])
        trace = os.path.join(tmp, "latency.jsonl")
        proxy, port = _start_tap(up.server_address[1], trace, "--fault-rate", "1.0", "--fault-types", "latency",
                                 "--fault-latency-ms", "1500")
        try:
            _hang_up(port, "/v1/late", 0.3)
            time.sleep(1.8)
        finally:
            proxy.terminate()
            proxy.wait(timeout=5)
        line = read_jsonl(trace)[0]
        check("a request abandoned during injected latency never reaches the upstream",
              "/v1/late" not in HoldingUpstream.seen and line["status"] == 499 and line["fault"]["kind"] == "latency",
              (HoldingUpstream.seen, line.get("status")))
    finally:
        up.shutdown()
        up.server_close()
        shutil.rmtree(tmp)


def test_hb_client_close():
    """Harness-Bench's usage proxy with runner/hb_client_abort.py installed closes its upstream when the shell hangs up."""
    hb_src = os.path.join(ROOT, "external", "harness-bench", "src")
    if not os.path.isdir(os.path.join(hb_src, "harnessbench")):
        print("skip hb client close: Harness-Bench is not fetched, run scripts/fetch_harness_bench.sh")
        return
    sys.path.insert(0, hb_src)
    sys.path.insert(0, os.path.join(ROOT, "runner"))
    from pathlib import Path
    import hb_client_abort
    from harnessbench.usage_proxy import UsageProxy
    hb_client_abort.install()
    tmp = Path(tempfile.mkdtemp(prefix="assay-hb-close-"))
    HoldingUpstream.seen, HoldingUpstream.hung_up = [], []
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HoldingUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    try:
        (tmp / "routes.json").write_text(json.dumps({"/shell": {"upstream": "http://127.0.0.1:%d" % up.server_address[1]}}))
        with UsageProxy(tmp / "routes.json", tmp / "requests.jsonl", tmp / "responses", "task", "session", "model") as proxy:
            _hang_up(proxy.server.server_address[1], "/shell/v1/plain", 0.4)
            # a body longer than the proxy's header read still waits on the socket when the request starts; the
            # watch must not take those bytes for the shell talking and stop (Hermes on 057, 09-15)
            large = json.dumps({"messages": [{"role": "user", "content": "x" * 64000}]}).encode()
            s = socket.create_connection(("127.0.0.1", proxy.server.server_address[1]), timeout=5)
            s.sendall(b"POST /shell/v1/large HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                      b"Content-Length: %d\r\n\r\n%s" % (len(large), large))
            time.sleep(0.4)
            s.close()
            time.sleep(1.2)
        check("usage proxy passes the shell's hang-up to its upstream",
              dict(HoldingUpstream.hung_up).get("/v1/plain", 9) < 1.4, HoldingUpstream.hung_up)
        check("usage proxy passes the hang-up of a request whose body outlasts the header read",
              dict(HoldingUpstream.hung_up).get("/v1/large", 9) < 1.4, HoldingUpstream.hung_up)
    finally:
        up.shutdown()
        up.server_close()
        shutil.rmtree(tmp)


class SlowStreamUpstream(http.server.BaseHTTPRequestHandler):
    """A chunked model server for the usage proxy's stream relay. /v1/stream sends four events 0.4 s apart, then usage and
    [DONE]; /v1/eager all of that at once; /v1/lagging the same, with its closing chunk 0.6 s after [DONE]; /v1/short two
    events and no terminal one; /v1/long an event every 0.2 s for 6 s; /v1/cut two events, then shuts the connection
    without the closing chunk; /v1/json answers JSON at once. Records how soon a stream's caller hung up as (path,
    seconds)."""
    protocol_version = "HTTP/1.1"
    hung_up = []
    EVENTS = [b'data: {"choices": [{"delta": {"content": "%d"}}]}\n\n' % i for i in range(4)]
    USAGE = (b'data: {"model": "stand-in", "choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 7}}\n\n'
             b"data: [DONE]\n\n")

    def log_message(self, *a):
        pass

    def _send(self, data):
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.close_connection = True
        if self.path.endswith("/json"):
            out = b'{"model": "stand-in", "usage": {"prompt_tokens": 5, "completion_tokens": 3}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        start = time.time()
        try:
            name = self.path.rsplit("/", 1)[-1]
            if name == "cut":
                self._send(self.EVENTS[0])
                self._send(self.EVENTS[1])
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            if name == "short":
                self._send(self.EVENTS[0])
                self._send(self.EVENTS[1])
            elif name == "long":
                for _ in range(30):
                    self._send(b"data: {}\n\n")
                    time.sleep(0.2)
            else:
                for event in self.EVENTS:
                    self._send(event)
                    time.sleep(0.4 if name == "stream" else 0)
                self._send(self.USAGE)
                time.sleep(0.6 if name == "lagging" else 0)
            self._send(b"")
        except OSError:
            self.hung_up.append((self.path, round(time.time() - start, 2)))


def test_hb_stream_through():
    """Harness-Bench's usage proxy with runner/hb_stream_through.py installed hands a stream to the shell as it arrives,
    logs its usage as before, answers JSON as before, passes a hang-up during a stream to its upstream, cuts the shell's
    connection when the upstream's stream breaks, logs the answer of a shell that closes as soon as it has [DONE], and
    hands over and logs a stream that ends without a terminal event."""
    hb_src = os.path.join(ROOT, "external", "harness-bench", "src")
    if not os.path.isdir(os.path.join(hb_src, "harnessbench")):
        print("skip hb stream through: Harness-Bench is not fetched, run scripts/fetch_harness_bench.sh")
        return
    sys.path.insert(0, hb_src)
    sys.path.insert(0, os.path.join(ROOT, "runner"))
    import contextlib
    import http.client
    import io
    from pathlib import Path
    import hb_client_abort
    import hb_stream_through
    from harnessbench import usage_proxy
    hb_stream_through.install()
    installed = (usage_proxy._UsageProxyHandler._forward, usage_proxy.urlopen)
    hb_client_abort.install()
    hb_stream_through.install()
    check("hb_stream_through wraps hb_client_abort's proxy once, whichever install runs again",
          (usage_proxy._UsageProxyHandler._forward, usage_proxy.urlopen) == installed
          and usage_proxy._UsageProxyHandler.client_abort_installed, installed)
    tmp = Path(tempfile.mkdtemp(prefix="assay-hb-stream-"))
    SlowStreamUpstream.hung_up = []
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowStreamUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()

    def post(port, path):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("POST", path, body=b"{}", headers={"Content-Type": "application/json"})
        return conn, conn.getresponse()

    try:
        (tmp / "routes.json").write_text(json.dumps({"/shell": {"upstream": "http://127.0.0.1:%d" % up.server_address[1]}}))
        with usage_proxy.UsageProxy(tmp / "routes.json", tmp / "requests.jsonl", tmp / "responses", "task", "session",
                                    "model") as proxy:
            port = proxy.server.server_address[1]
            start = time.time()
            conn, resp = post(port, "/shell/v1/stream")
            first = resp.read1(65536)
            first_s = time.time() - start
            body = first + resp.read()
            end_s = time.time() - start
            framing = resp.getheader("Transfer-Encoding")
            conn.close()
            conn, resp = post(port, "/shell/v1/json")
            plain, plain_length = resp.read(), resp.getheader("Content-Length")
            conn.close()
            _hang_up(port, "/shell/v1/long", 0.6, read_first=True)
            # the broken upstream read escapes the proxy's handler, and socketserver prints it
            with contextlib.redirect_stderr(io.StringIO()):
                conn, resp = post(port, "/shell/v1/cut")
                try:
                    resp.read()
                    cut = None
                except http.client.IncompleteRead as e:
                    cut = e.partial
                conn.close()
                time.sleep(1.5)
        logged = {line['path']: line for line in read_jsonl(tmp / "requests.jsonl")}
        stream = logged.get("/v1/stream") or {}
        raw = json.loads(Path(stream["raw_response_file"]).read_text()) if stream.get("raw_response_file") else {}
        check("usage proxy hands a stream to the shell as it arrives, chunked",
              first_s < 0.35 and end_s > 1.5 and framing == "chunked"
              and body == b"".join(SlowStreamUpstream.EVENTS) + SlowStreamUpstream.USAGE, (first_s, end_s, framing, body[:80]))
        check("the streamed answer is logged with its usage, as the proxy logs a buffered one",
              stream.get("status") == 200 and stream.get("response_model") == "stand-in"
              and (stream.get("input_tokens"), stream.get("output_tokens"), stream.get("total_tokens")) == (11, 7, 18)
              and raw.get("response_text", "").endswith("data: [DONE]\n\n"), stream)
        check("a JSON answer still goes out whole with its length and is logged",
              plain_length == str(len(plain)) and json.loads(plain)["usage"]["completion_tokens"] == 3
              and logged.get("/v1/json", {}).get("output_tokens") == 3, (plain_length, plain, logged.get("/v1/json")))
        check("a shell hanging up during a stream takes the upstream stream with it and leaves no log line",
              dict(SlowStreamUpstream.hung_up).get("/v1/long", 9) < 1.8 and "/v1/long" not in logged,
              (SlowStreamUpstream.hung_up, sorted(logged)))
        check("a stream the upstream breaks reaches the shell cut, without the closing chunk, and is not logged",
              cut is not None and cut.startswith(SlowStreamUpstream.EVENTS[0]) and "/v1/cut" not in logged,
              (cut, sorted(logged)))

        # a shell that closes as soon as it has [DONE]: the upstream's closing chunk comes at once on /eager, and on
        # /lagging 0.6 s later, after hb_client_abort's watch has shut the upstream socket
        def close_on_done(port, path):
            s = socket.create_connection(("127.0.0.1", port), timeout=5)
            s.sendall(b"POST %s HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
                      % path.encode())
            seen = b""
            while b"[DONE]" not in seen:
                data = s.recv(65536)
                if not data:
                    break
                seen += data
            s.close()
            return seen

        with usage_proxy.UsageProxy(tmp / "routes.json", tmp / "endings.jsonl", tmp / "endings", "task", "session",
                                    "model") as proxy:
            port = proxy.server.server_address[1]
            eager = close_on_done(port, "/shell/v1/eager")
            lagging = close_on_done(port, "/shell/v1/lagging")
            conn, resp = post(port, "/shell/v1/short")
            short = resp.read()
            conn.close()
            time.sleep(1.2)
        logged = {line['path']: line for line in read_jsonl(tmp / "endings.jsonl")}
        check("a shell that closes as soon as it has [DONE] still has its answer logged, before or after the upstream's closing chunk",
              b"[DONE]" in eager and b"[DONE]" in lagging and logged.get("/v1/eager", {}).get("output_tokens") == 7
              and logged.get("/v1/lagging", {}).get("output_tokens") == 7, (sorted(logged), eager[-40:], lagging[-40:]))
        check("a stream the upstream ends without a terminal event reaches a shell still there whole, and is logged",
              short == SlowStreamUpstream.EVENTS[0] + SlowStreamUpstream.EVENTS[1] and logged.get("/v1/short", {}).get("status") == 200,
              (short, logged.get("/v1/short")))
    finally:
        up.shutdown()
        up.server_close()
        shutil.rmtree(tmp)


class FlakyUpstream(http.server.BaseHTTPRequestHandler):
    """Fails the first call to a path and answers the later ones: /v1/busy with a 503 first, /v1/cut with a stream that
    stops before [DONE] first, /v1/early with a stream whose connection closes before its first chunk first."""
    calls = {}

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        first = self.path not in self.calls
        self.calls[self.path] = self.calls.get(self.path, 0) + 1
        if self.path in ("/v1/cut", "/v1/early"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if self.path == "/v1/cut" or not first:
                self.wfile.write(b'data: {"delta": "a"}\n\n')
            if not first:
                self.wfile.write(b'data: {"delta": "b"}\n\ndata: [DONE]\n\n')
            return
        out = b'{"error": "busy"}' if first else b'{"ok": true}'
        self.send_response(503 if first else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def test_recovery():
    """Recovery layer: retries meet the schedule again until a try passes or the strategy runs out; a try is retried only
    while nothing of its answer has reached the client (a 429, a real 503, a stream whose connection closes before its
    first chunk), a stream reaches the client as it arrives even with retries left, a stream cut after its first chunk
    is handed over as it is, an injected latency is not retried, and the trace counts what the layer absorbed."""
    tmp = tempfile.mkdtemp(prefix="assay-recovery-")
    FlakyUpstream.calls = {}
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream)
    flaky = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FlakyUpstream)
    slow = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowStreamUpstream)
    for srv in (up, flaky, slow):
        threading.Thread(target=srv.serve_forever, daemon=True).start()

    def run_timed(name, args):
        """A stream from the slow upstream through a tap: seconds to its first chunk and to its end, the body, the line."""
        trace = os.path.join(tmp, name + ".jsonl")
        proxy, port = _start_tap(slow.server_address[1], trace, *args)
        try:
            start = time.time()
            with _post_response(port, path="/v1/stream") as resp:
                first = resp.read1(65536)
                first_s = time.time() - start
                body = first + resp.read()
            end_s = time.time() - start
            time.sleep(0.3)
        finally:
            proxy.terminate()
            proxy.wait(timeout=5)
        lines = read_jsonl(trace)
        return first_s, end_s, body, next(l for l in lines if l.get("n") == 1)

    def run(upstream, name, args, path="/v1/chat/completions"):
        trace = os.path.join(tmp, name + ".jsonl")
        proxy, port = _start_tap(upstream.server_address[1], trace, *args)
        try:
            try:
                with _post_response(port, path=path) as resp:
                    code, text = resp.status, resp.read().decode()
            except urllib.error.HTTPError as e:
                code, text = e.code, e.read().decode()
                e.close()
            time.sleep(0.3)
        finally:
            proxy.terminate()
            proxy.wait(timeout=5)
        lines = read_jsonl(trace)
        return code, text, next(l for l in lines if l.get("n") == 1), lines

    one_window = ["--fault-schedule", "clustered", "--fault-seed", "3", "--fault-windows", "1",
                  "--fault-cluster-size", "1", "--fault-cluster-gap-s", "0"]
    try:
        # a 1.2 s rate-limit window from the first POST: fast retries go at about 0.5, 1.0 and 1.5 s, the last passes
        code, _, line, lines = run(up, "fast", one_window + ["--fault-types", "rate_limit", "--fault-window-s", "1.2",
                                                             "--fault-horizon-s", "1.2", "--recovery", "fast"])
        tries = line["recovery"]["tries"]
        check("fast retry rides out a 1.2 s window and the client gets only the passing try",
              code == 200 and line["status"] == 200 and [x["status"] for x in tries] == [429, 429, 429, 200],
              (code, [x["status"] for x in tries]))
        check("every retry met the schedule again, and the trace counts the absorbed tries and their time",
              all(x["fault"] and x["fault"]["i"] == 0 for x in tries[:3]) and tries[3]["fault"] is None
              and line["recovery"]["absorbed"] == 3 and 1450 <= line["recovery"]["extra_ms"] <= 2500, line["recovery"])
        exposure = next(l for l in lines if l.get("event") == "fault_exposure")
        check("exposure lists each try in the window and the summary totals the run",
              exposure["windows"][0]["requests"] == [1, 1, 1] and lines[-1].get("event") == "recovery_summary"
              and lines[-1]["absorbed"] == 3 and lines[-1]["strategy"] == "fast", (exposure, lines[-1]))
        # a 3 s window outlasts fast's four retries: five tries, and the client gets the last 429
        code, _, line, _ = run(up, "exhausted", one_window + ["--fault-types", "rate_limit", "--fault-window-s", "3",
                                                              "--fault-horizon-s", "3", "--recovery", "fast"])
        check("fast retry stops after four retries and hands over the last failure",
              code == 429 and len(line["recovery"]["tries"]) == 5 and line["recovery"]["absorbed"] == 4,
              (code, line.get("recovery")))
        code, _, line, _ = run(up, "latency", one_window + ["--fault-types", "latency", "--fault-latency-ms", "300",
                                                            "--fault-window-s", "1", "--fault-horizon-s", "1",
                                                            "--recovery", "fast"])
        check("an injected latency is waited out, not retried",
              code == 200 and len(line["recovery"]["tries"]) == 1 and line["fault"]["kind"] == "latency",
              line.get("recovery"))
        code, _, line, _ = run(flaky, "busy", ["--recovery", "backoff"], path="/v1/busy")
        check("backoff retries a real 503 after 1 s",
              code == 200 and [x["outcome"] for x in line["recovery"]["tries"]] == ["status", "complete"]
              and 950 <= line["recovery"]["extra_ms"] <= 1800, line.get("recovery"))
        code, text, line, _ = run(flaky, "cut", ["--recovery", "fast"], path="/v1/cut")
        check("a stream cut after its first chunk reaches the client as it is and is not retried",
              code == 200 and text.count("data:") == 1 and "[DONE]" not in text
              and [x["outcome"] for x in line["recovery"]["tries"]] == ["truncated"] and line["recovery"]["absorbed"] == 0,
              (text, line.get("recovery")))
        code, text, line, _ = run(flaky, "early", ["--recovery", "fast"], path="/v1/early")
        check("a stream whose connection closes before its first chunk is retried, and the client gets one whole stream",
              code == 200 and text.count("data:") == 3 and "[DONE]" in text
              and [x["outcome"] for x in line["recovery"]["tries"]] == ["dropped", "complete"], (text, line.get("recovery")))
        # jittered on a 1.5 s rate-limit window: the injected 429 asks Retry-After 2, longer than the first backoff of
        # at most 1.5 s, so the retry waits exactly 2 s, lands after the window and passes
        code, _, line, lines = run(up, "jittered", one_window + ["--fault-types", "rate_limit", "--fault-window-s", "1.5",
                                                                 "--fault-horizon-s", "1.5", "--recovery", "jittered"])
        tries = line["recovery"]["tries"]
        check("jittered waits out Retry-After and passes on the retry",
              code == 200 and [x["status"] for x in tries] == [429, 200] and tries[1]["wait_s"] == 2.0
              and lines[-1].get("retries") == 9, (code, tries, lines[-1]))
        # a 1.6 s stream: with retries left it still reaches the client from its first chunk on, not once it is whole
        whole = b"".join(SlowStreamUpstream.EVENTS) + SlowStreamUpstream.USAGE
        live = {}
        for strategy in ("fast", "backoff", "jittered"):
            first_s, end_s, body, line = run_timed("live-" + strategy, ["--recovery", strategy])
            live[strategy] = (round(first_s, 2), round(end_s, 2), body == whole, [x["outcome"] for x in line["recovery"]["tries"]])
        check("with retries left, fast, backoff and jittered hand a stream to the client as it arrives",
              all(f < 0.35 and e > 1.5 and same and outcomes == ["complete"] for f, e, same, outcomes in live.values()), live)
        first_s, end_s, body, line = run_timed("window-stream", one_window + ["--fault-types", "rate_limit", "--fault-window-s",
                                                                              "1.2", "--fault-horizon-s", "1.2", "--recovery", "fast"])
        check("a 429 window before a stream is still absorbed, and the passing try streams as it arrives",
              [x["status"] for x in line["recovery"]["tries"]] == [429, 429, 429, 200] and line["recovery"]["absorbed"] == 3
              and 1.4 < first_s < 1.9 and end_s > first_s + 1.4 and body == whole, (first_s, end_s, line["recovery"]))
    finally:
        up.shutdown()
        up.server_close()
        flaky.shutdown()
        flaky.server_close()
        slow.shutdown()
        slow.server_close()
        shutil.rmtree(tmp)
    sys.path.insert(0, os.path.join(ROOT, "runner"))
    import tap_proxy
    waits = [tap_proxy.recovery_wait("jittered", 7, 3, i) for i in range(10)]
    check("jittered waits are 1 s doubling up to 30 s times 0.5 to 1.5, at most 30 s, nine retries, the same for a seed",
          all(0.5 * min(30, 2 ** i) <= w <= min(30, 1.5 * min(30, 2 ** i)) for i, w in enumerate(waits[:9]))
          and waits[9] is None
          and waits == [tap_proxy.recovery_wait("jittered", 7, 3, i) for i in range(10)]
          and waits != [tap_proxy.recovery_wait("jittered", 8, 3, i) for i in range(10)], waits)


def test_segment_kinds():
    """Segment kinds: one seed gives both arrangements the same kinds, every clustered segment holds one kind, a segment
    too long for one kind is refused, and the default per-window kinds are drawn as before."""
    sys.path.insert(0, os.path.join(ROOT, "runner"))
    import tap_proxy
    from collections import Counter
    kinds = ("rate_limit", "reset", "partial")
    common = dict(seed=5, windows=48, window_s=1.5, horizon_s=300.0, cluster_gap_s=15.0, types=kinds, kinds="segment")
    uniform = [w["kind"] for w in tap_proxy.FaultSchedule("uniform", cluster_size=1, **common).record["windows"]]
    per_segment = {}
    for size in (4, 16):
        clustered = [w["kind"] for w in tap_proxy.FaultSchedule("clustered", cluster_size=size, **common).record["windows"]]
        per_segment[size] = (Counter(clustered) == Counter(uniform),
                             all(len(set(clustered[s:s + size])) == 1 for s in range(0, 48, size)),
                             [clustered[s] for s in range(0, 48, size)])
    check("segment kinds: 16 of each kind, and segments of 4 and 16 each hold one kind of that same set",
          Counter(uniform) == Counter({k: 16 for k in kinds}) and all(same and one for same, one, _ in per_segment.values()),
          (Counter(uniform), per_segment))
    check("the segments' kinds are shuffled by the seed, not laid out in kind order",
          per_segment[16][2] != sorted(per_segment[16][2], key=kinds.index) or per_segment[4][2] != sorted(per_segment[4][2], key=kinds.index),
          per_segment)
    try:
        tap_proxy.FaultSchedule("clustered", cluster_size=48, **common)
        refused = None
    except ValueError as e:
        refused = str(e)
    check("one 48-window segment cannot hold three kinds and is refused", refused is not None and "16 rate_limit" in refused,
          refused)
    old = tap_proxy.FaultSchedule("clustered", seed=5, windows=6, window_s=1.0, horizon_s=60.0, cluster_size=3,
                                  cluster_gap_s=5.0)
    check("per-window kinds are drawn as before, so earlier schedules replay",
          [w["kind"] for w in old.record["windows"]]
          == [tap_proxy.FAULT_TYPES[int(tap_proxy.unit(5, i, "schedule-kind") * 4)] for i in range(6)],
          old.record["windows"])


def test_replay():
    """Zero-model replay: a nominal trace's request times go through the tap's schedule and recovery code, then through a
    shell's retry rules, with no socket opened."""
    sys.path.insert(0, os.path.join(ROOT, "runner"))
    import contextlib
    import io
    import replay
    tmp = tempfile.mkdtemp(prefix="assay-replay-")
    trace = os.path.join(tmp, "tap.jsonl")
    with open(trace, "w") as f:
        f.write(json.dumps({"event": "recovery_summary", "ts": 1040.0}) + "\n")
        # the tap numbers a GET too, so the first POST is tap request 2
        f.write(json.dumps({"ts": 999.0, "n": 1, "method": "GET", "path": "/v1/models", "status": 200, "ms": 5}) + "\n")
        for n, offset in enumerate((0, 10, 20, 30), start=2):
            f.write(json.dumps({"ts": 1000.0 + offset, "n": n, "method": "POST", "path": "/v1/chat/completions",
                                "status": 200, "ms": 2000, "fault": None}) + "\n")
    result = {"oracle": {"passed": True}, "rounds": [{"round": 1, "start": 0.0, "end": 33.0, "timeout_sec": 60}],
              "steps": [{"n": n, "round": 1, "t_s": offset + 1.0} for n, offset in enumerate((0, 10, 20, 30), start=2)]}
    with open(os.path.join(tmp, "result.json"), "w") as f:
        json.dump(result, f)
    one_window = ["--fault-schedule", "clustered", "--fault-seed", "3", "--fault-windows", "1", "--fault-cluster-size", "1",
                  "--fault-cluster-gap-s", "0"]

    def run(name, shell, strategy, kind, window_s, extra=(), trace=trace):
        out = os.path.join(tmp, name + ".json")
        with contextlib.redirect_stdout(io.StringIO()):
            replay.main(["--trace", trace, "--shell", shell, "--recovery", strategy, "--out", out, "--fault-types", kind,
                         "--fault-window-s", str(window_s), "--fault-horizon-s", str(window_s), *one_window, *extra])
        return read_json(out)

    def no_socket(*a, **k):
        raise AssertionError("replay opened a socket")

    connect, create = socket.socket.connect, socket.create_connection
    socket.socket.connect, socket.create_connection = no_socket, no_socket
    try:
        a = run("codex-passthrough", "codex", "passthrough", "rate_limit", 5)
        b = run("codex-fast", "codex", "fast", "rate_limit", 1.2)
        # a 1.2 s partial window under fast: the tap hands the cut answer over as it is, and Codex resends 0.2 s later
        p = run("codex-fast-partial", "codex", "fast", "partial", 1.2)
        check("replay: the tap hands a cut answer to the shell without retrying it, and Codex's turn layer resends",
              p["requests"][0]["error_kinds"] == ["partial"] and p["requests"][0]["absorbed"] == 0
              and p["requests"][0]["shell_retries"] == 1 and p["run"]["survives"] is True, p["requests"][0])
        c = run("openclaw-passthrough", "openclaw", "passthrough", "rate_limit", 1.5)
        d = run("openclaw-long-reset", "openclaw", "passthrough", "reset", 100)
        with open(os.path.join(tmp, "result.json"), "w") as f:
            json.dump(dict(result, rounds=[dict(result["rounds"][0], timeout_sec=34)]), f)
        e = run("openclaw-deadline", "openclaw", "passthrough", "rate_limit", 1.5)
        with open(os.path.join(tmp, "result.json"), "w") as f:
            json.dump(dict(result, steps=[], started_at=time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(999))), f)
        g = run("codex-started-at", "codex", "fast", "rate_limit", 1.2)
        last = os.path.join(tmp, "last")
        os.mkdir(last)
        with open(os.path.join(last, "tap.jsonl"), "w") as f:
            f.write(json.dumps({"ts": 1000.0, "n": 1, "method": "POST", "path": "/v1/responses", "status": 200, "ms": 2000,
                                "fault": None}) + "\n")
        with open(os.path.join(last, "result.json"), "w") as f:
            json.dump({"oracle": {"passed": True}, "rounds": [{"round": 1, "start": 0.0, "end": 3.0, "timeout_sec": 60}],
                       "steps": [{"n": 1, "round": 1, "t_s": 1.0}]}, f)
        h = run("codex-last-request", "codex", "passthrough", "rate_limit", 5, trace=os.path.join(last, "tap.jsonl"))
        injected = os.path.join(tmp, "injected.jsonl")
        with open(injected, "w") as f:
            f.write(json.dumps({"ts": 1000.0, "n": 1, "method": "POST", "status": 429, "ms": 1,
                                "fault": {"kind": "rate_limit"}}) + "\n")
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                replay.main(["--trace", injected, "--shell", "codex", "--recovery", "passthrough", "--out",
                             os.path.join(tmp, "injected.json"), "--fault-window-s", "1", "--fault-horizon-s", "1",
                             *one_window])
            refused = False
        except SystemExit:
            refused = True
        # The shell's request timer against a 100 s rate-limit window from the first POST under backoff (tries at 0, 1,
        # 3, 7, 15 s, then a 16 s wait). With a 20 s timer the shell cuts each send at 20 s and resends by its own rules:
        # OpenClaw after 1, 2, 4, 8 s (its 90 s window runs from the first cut), Codex's turn layer after 0.2 s doubling,
        # until a send whose tries reach past the window's end and the answer's first byte arrives within the timer.
        with open(os.path.join(tmp, "result.json"), "w") as f:
            json.dump(result, f)
        anchored_100 = ["--fault-anchor-request", "1", "--request-timer-s", "20"]
        oc_timer = run("openclaw-timer", "openclaw", "backoff", "rate_limit", 100, anchored_100)
        oc_none = run("openclaw-no-timer", "openclaw", "backoff", "rate_limit", 100, ["--fault-anchor-request", "1", "--request-timer-s", "0"])
        cx_timer = run("codex-timer", "codex", "backoff", "rate_limit", 100, anchored_100)
        cx_default = run("codex-default-timer", "codex", "backoff", "rate_limit", 100, ["--fault-anchor-request", "1"])
    finally:
        socket.socket.connect, socket.create_connection = connect, create
    first = oc_timer["requests"][0]
    check("replay: OpenClaw's timer cuts each send at 20 s during the tap's backoff, four timeouts, then the request passes at 104 s",
          first["error_kinds"] == ["timeout"] * 4 and first["timeouts"] == 4 and first["shell_retries"] == 4
          and first["passed"] is True and first["elapsed_s"] == 104.0 and first["extra_s"] == 102.0
          and first["tap_tries"] == 24 and first["absorbed"] == 23 and oc_timer["run"]["timeouts"] == 4
          and oc_timer["run"]["fatal"] is None and oc_timer["replay"]["request_timer_s"] == 20.0, first)
    first = oc_none["requests"][0]
    check("replay: without a timer the same window hands OpenClaw three 429s instead, and it passes at 103 s",
          first["error_kinds"] == ["rate_limit"] * 3 and first["timeouts"] == 0 and first["passed"] is True
          and first["elapsed_s"] == 103.0 and first["tap_tries"] == 19 and first["absorbed"] == 15
          and oc_none["replay"]["request_timer_s"] is None, first)
    first = cx_timer["requests"][0]
    check("replay: Codex's turn layer resends after each of five timeouts, 0.2 s doubling, and the sixth send passes",
          first["error_kinds"] == ["timeout"] * 5 and first["shell_retries"] == 5 and first["passed"] is True
          and abs(first["elapsed_s"] - 108.2) < 0.01 and cx_timer["run"]["fatal"] is None, first)
    check("replay: the default timer is the shell's own, Codex 300 s, so this window hands Codex a 429 and ends its turn",
          cx_default["replay"]["request_timer_s"] == 300.0 and cx_default["run"]["timeouts"] == 0
          and cx_default["run"]["fatal"]["reason"] == "HTTP 429 fails the turn", cx_default["run"])
    check("replay: Codex takes a 429 the tap passes through as the end of the turn, with three requests left to send",
          a["run"]["survives"] is False and a["run"]["fatal"]["reason"] == "HTTP 429 fails the turn"
          and a["run"]["requests_reached"] == 1 and a["run"]["requests_unsent"] == 3 and a["run"]["predicted_pass"] is False
          and a["run"]["survives_pessimistic"] is False and a["run"]["predicted_pass_pessimistic"] is False
          and a["requests"][0]["extra_s"] is None, (a["run"], a["requests"]))
    check("replay: a turn Codex ends on the run's last request leaves nothing to send, so only the pessimistic rule fails the run",
          h["run"]["fatal"]["reason"] == "HTTP 429 fails the turn" and h["run"]["requests_unsent"] == 0
          and h["run"]["survives"] is True and h["run"]["predicted_pass"] is True
          and h["run"]["survives_pessimistic"] is False and h["run"]["predicted_pass_pessimistic"] is False, h["run"])
    check("replay: fast retry absorbs a 1.2 s window before Codex sees it, 1.5 s later",
          b["run"]["survives"] is True and b["requests"][0]["absorbed"] == 3 and b["requests"][0]["errors_to_shell"] == 0
          and b["requests"][0]["extra_s"] == 1.5 and b["requests"][1]["send_s"] == 11.5, b["requests"][:2])
    check("replay: OpenClaw retries the passed 429 after Retry-After and later requests move back 2 s",
          c["run"]["survives"] is True and c["requests"][0]["error_kinds"] == ["rate_limit"]
          and c["requests"][0]["shell_retries"] == 1 and c["requests"][1]["send_s"] == 12.0
          and c["run"]["predicted_pass"] is True and c["run"]["predicted_pass_pessimistic"] is True, c["requests"][:2])
    check("replay: a 100 s reset outage outlasts OpenClaw's 90 s retry window",
          d["run"]["fatal"] == {"n": 2, "kind": "reset", "reason": "90 s retry window elapsed", "at_s": 61.0}
          and d["requests"][0]["errors_to_shell"] == 7, d["run"])
    check("replay: 2 s added to a 33 s round with a 34 s deadline fails the run under both rules",
          e["run"]["rounds_over_deadline"] == [1] and e["run"]["survives"] is False
          and e["run"]["survives_pessimistic"] is False, e["run"])
    check("replay output holds the inputs, one row per POST, the run row and the exposure by tap request number",
          set(c) == {"replay", "requests", "run", "exposure"} and len(c["requests"]) == 4
          and c["exposure"]["windows"][0]["requests"] == [2], c["exposure"])
    check("replay: without step rows a request's round comes from started_at",
          g["replay"]["round_anchor"] == "started_at" and [r["round"] for r in g["requests"]] == [1, 1, 1, 1], g["replay"])
    check("replay refuses a trace that already carries injected faults", refused, injected)
    shutil.rmtree(tmp)


def test_fault_anchor():
    """Anchored schedule: the clock starts when the k-th POST arrives (a GET and the recovery layer's retries do not
    count), the first window of every arrangement opens then, no earlier POST gets a fault, a run with fewer POSTs
    records the anchor unreached with no hit, and replay.py gives a nominal trace the windows and hits the tap gives the
    same requests."""
    sys.path.insert(0, os.path.join(ROOT, "runner"))
    import contextlib
    import io
    import replay
    import tap_proxy
    common = dict(seed=7, windows=48, window_s=1.5, horizon_s=300.0, cluster_gap_s=15.0, types=("rate_limit",))
    placed = {}
    for size in (1, 4, 16, 48):
        arrangement = "uniform" if size == 1 else "clustered"
        free = tap_proxy.FaultSchedule(arrangement, cluster_size=size, **common).record["windows"]
        anchored = tap_proxy.FaultSchedule(arrangement, cluster_size=size, anchor_request=3, **common).record["windows"]
        placed[size] = (free[0]["start_s"], anchored[0]["start_s"], len(anchored) == len(free) and all(
            a["kind"] == f["kind"] and abs(a["start_s"] - (f["start_s"] - free[0]["start_s"])) < 0.002
            and abs(a["end_s"] - a["start_s"] - 1.5) < 0.002 for a, f in zip(anchored, free)))
    check("an anchor opens the first window of the uniform, 6, 24 and 72 s arrangements at the clock's start and keeps the "
          "rest of each placement", all(first == 0.0 and same for _, first, same in placed.values()), placed)

    def drive(port, path, gaps):
        """A GET, then one POST per gap, each sent that long after the previous answer; the status of each POST."""
        try:
            urllib.request.urlopen("http://127.0.0.1:%d/v1/models" % port, timeout=5).close()
        except urllib.error.HTTPError as e:
            e.close()
        codes = []
        for gap in gaps:
            time.sleep(gap)
            try:
                with _post_response(port, path=path) as resp:
                    resp.read()
                    codes.append(resp.status)
            except urllib.error.HTTPError as e:
                codes.append(e.code)
                e.close()
        return codes

    def traced(upstream, name, path, gaps, args):
        trace = os.path.join(tmp, name + ".jsonl")
        proxy, port = _start_tap(upstream.server_address[1], trace, *args)
        try:
            codes = drive(port, path, gaps)
            time.sleep(0.3)
        finally:
            proxy.terminate()
            proxy.wait(timeout=5)
        lines = read_jsonl(trace)
        return trace, codes, {l["n"]: l for l in lines if not l.get("event")}, {l["event"]: l for l in lines if l.get("event")}

    tmp = tempfile.mkdtemp(prefix="assay-anchor-")
    FlakyUpstream.calls = {}
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream)
    flaky = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FlakyUpstream)
    for srv in (up, flaky):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    # from the third POST, a 3 s window, then another 10 s later
    anchored = ["--fault-schedule", "clustered", "--fault-seed", "3", "--fault-types", "rate_limit", "--fault-windows", "2",
                "--fault-window-s", "3", "--fault-horizon-s", "60", "--fault-cluster-size", "1", "--fault-cluster-gap-s", "10",
                "--fault-anchor-request", "3"]
    try:
        # request 1 is a GET, POST 2 meets a real 503 that fast retries, POST 3 passes, and POST 4, the third POST, meets
        # the first window with all five of its fast tries
        _, codes, lines, events = traced(flaky, "counted", "/v1/busy", (0, 0, 0), anchored + ["--recovery", "fast"])
        schedule, exposure = events.get("fault_schedule", {}), events.get("fault_exposure", {})
        tries = {n: (lines.get(n, {}).get("recovery") or {}).get("tries") or [] for n in (2, 3, 4)}
        check("no POST before the anchor gets a fault, not even the retry of a real 503",
              [x["status"] for x in tries[2]] == [503, 200] and [x["status"] for x in tries[3]] == [200]
              and all(x["fault"] is None for n in (2, 3) for x in tries[n]), tries)
        check("after a GET and a retried POST, the third POST meets the first window as it arrives",
              codes == [200, 200, 429] and len(tries[4]) == 5 and all((x["fault"] or {}).get("i") == 0 for x in tries[4])
              and tries[4][0]["fault"]["offset_s"] == 0.0 and schedule.get("clock") == "3rd POST"
              and schedule.get("anchor_request") == 3 and schedule["windows"][0]["start_s"] == 0.0,
              (codes, tries[4], schedule))
        check("the exposure line records the anchor's request number, its arrival time and each window's tries",
              exposure.get("anchor_request") == 3 and exposure.get("anchor_reached") is True and exposure.get("anchor_n") == 4
              and exposure.get("anchor_ts") == lines.get(4, {}).get("ts")
              and [w["requests"] for w in exposure.get("windows", [])] == [[4] * 5, []], exposure)
        _, codes, lines, events = traced(up, "unreached", "/v1/chat/completions", (0, 0), anchored)
        exposure = events.get("fault_exposure", {})
        check("a run with fewer POSTs than the anchor records it unreached, with no fault and no window hit",
              codes == [200, 200] and all(l.get("fault") is None for l in lines.values())
              and exposure.get("anchor_reached") is False and exposure.get("anchor_n") is None
              and exposure.get("anchor_ts") is None and exposure.get("elapsed_s") is None
              and [w["requests"] for w in exposure.get("windows", [])] == [[], []], exposure)
        # The same requests nominal, replayed and live: a GET, then POSTs 0.3 s apart with 0.9 s before the fifth. From
        # the third POST, two 0.6 s windows 3 s apart; jittered waits out each 429's Retry-After of 2 s, so the third POST
        # passes at 2 s, the fourth arrives at 2.3 s between the windows and the fifth at 3.2 s inside the second.
        gaps = (0, 0.3, 0.3, 0.3, 0.9, 0.3)
        nominal, codes, _, _ = traced(up, "nominal", "/v1/chat/completions", gaps, [])
        flags = ["--fault-schedule", "clustered", "--fault-seed", "3", "--fault-types", "rate_limit", "--fault-windows", "2",
                 "--fault-window-s", "0.6", "--fault-horizon-s", "60", "--fault-cluster-size", "1",
                 "--fault-cluster-gap-s", "2.4", "--fault-anchor-request", "3", "--recovery", "jittered"]
        out = os.path.join(tmp, "replay.json")
        with contextlib.redirect_stdout(io.StringIO()):
            replay.main(["--trace", nominal, "--shell", "codex", "--out", out, *flags])
        replayed = read_json(out)
        _, live_codes, _, events = traced(up, "live", "/v1/chat/completions", gaps, flags)
        live_schedule, live_exposure = events.get("fault_schedule") or {}, events.get("fault_exposure") or {}

        def windows(record):
            return [(w["i"], w["kind"], w["start_s"], w["end_s"]) for w in record.get("windows") or []]

        check("replay.py gives a nominal trace the windows, anchor and hits the tap gives the same requests live",
              codes == live_codes == [200] * 6 and windows(live_schedule) == windows(replayed["replay"]["schedule"])
              and live_schedule.get("anchor_request") == replayed["replay"]["schedule"].get("anchor_request") == 3
              and [w["requests"] for w in live_exposure.get("windows", [])]
              == [w["requests"] for w in replayed["exposure"]["windows"]] == [[4], [6]]
              and live_exposure.get("anchor_n") == replayed["exposure"]["anchor_n"] == 4
              and replayed["run"]["absorbed"] == 2 and replayed["run"]["survives"] is True,
              (live_codes, live_exposure, replayed["exposure"], replayed["run"]))
    finally:
        up.shutdown()
        up.server_close()
        flaky.shutdown()
        flaky.server_close()
        shutil.rmtree(tmp)


def test_decoding():
    """--decoding greedy: every model request goes upstream with the greedy fields whatever the shell sent, the trace
    keeps the request as sent beside the fields as sent and as applied, a POST that names no model passes untouched,
    and default leaves body and trace as they were; the scheduler keys the mode and reads it back from result.json."""
    sys.path.insert(0, os.path.join(ROOT, "runner"))
    import schedule
    import tap_proxy
    tmp = tempfile.mkdtemp(prefix="assay-decoding-")
    up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    try:
        trace = os.path.join(tmp, "greedy.jsonl")
        proxy, port = _start_tap(up.server_address[1], trace, "--decoding", "greedy")
        try:
            sent = {"model": "x", "messages": [{"role": "user", "content": "hi"}], "temperature": 0.7, "stream": False}
            seen = json.loads(_post(port, payload=sent))["echo"]
            check("greedy: the upstream sees do_sample false, temperature 0, top_p 1 and the rest of the body as sent",
                  seen.get("do_sample") is False and seen.get("temperature") == 0 and seen.get("top_p") == 1
                  and seen.get("messages") == sent["messages"] and seen.get("stream") is False, seen)
            seen2 = json.loads(_post(port, payload={"model": "x", "input": "hi"}))["echo"]
            check("greedy: a request that sent no sampling field gets the same three",
                  {k: seen2.get(k) for k in tap_proxy.SAMPLING_FIELDS} == tap_proxy.GREEDY_FIELDS, seen2)
            other = json.loads(_post(port, path="/v1/other", payload={"query": "no model here", "temperature": 0.9}))["echo"]
            check("greedy: a POST that names no model passes untouched", other == {"query": "no model here", "temperature": 0.9}, other)
            time.sleep(0.3)
            lines = read_jsonl(trace)
            first, entries = lines[0], [l for l in lines if "n" in l]
            check("greedy: the trace opens with the decoding event naming the fields",
                  first.get("event") == "decoding" and first.get("mode") == "greedy" and first.get("fields") == tap_proxy.GREEDY_FIELDS, first)
            check("greedy: the trace keeps the request as the shell sent it, with the fields as sent and as applied",
                  entries[0]["request"] == sent and entries[0]["decoding"] == {
                      "mode": "greedy", "original": {"do_sample": None, "temperature": 0.7, "top_p": None},
                      "applied": tap_proxy.GREEDY_FIELDS}
                  and entries[1]["decoding"]["original"] == {"do_sample": None, "temperature": None, "top_p": None}
                  and "decoding" not in entries[2], [e.get("decoding") for e in entries])
        finally:
            proxy.terminate()
            proxy.wait(timeout=5)
        trace2 = os.path.join(tmp, "default.jsonl")
        proxy, port = _start_tap(up.server_address[1], trace2)
        try:
            seen = json.loads(_post(port, payload=sent))["echo"]
            time.sleep(0.3)
            lines = read_jsonl(trace2)
            check("default: body and trace unchanged, no decoding event and no decoding field",
                  seen == sent and len(lines) == 1 and "decoding" not in lines[0] and "event" not in lines[0], lines)
        finally:
            proxy.terminate()
            proxy.wait(timeout=5)
        # the scheduler: decoding is part of the tap key, a plan's decoding reaches its screens and results, an old
        # result without the field reads as default, and a plan without a screen gates nothing
        key_default = json.loads(schedule.tap_key("nominal", {}))
        key_greedy = json.loads(schedule.tap_key("nominal", {"decoding": "greedy"}))
        check("scheduler: the tap key carries the decoding mode, default when absent",
              key_default["decoding"] == "default" and key_greedy["decoding"] == "greedy" and key_default != key_greedy,
              (key_default, key_greedy))
        old = schedule.result_tap_settings({"faults": {}, "run": {"strategy": None}})
        new = schedule.result_tap_settings({"faults": {}, "run": {"strategy": None, "decoding": "greedy"}})
        check("scheduler: result.json reads back its decoding, an old one as default",
              schedule.tap_key("nominal", old) == schedule.tap_key("nominal", {})
              and schedule.tap_key("nominal", new) == schedule.tap_key("nominal", {"decoding": "greedy"}), (old, new))
        shells = [{"shell": "codex", "endpoint": "local", "config_mode": "normalized"}]
        models = [{"id": "m", "upstream": "http://127.0.0.1:1/v1", "context_window": 8}]
        plan = {"name": "t", "decoding": "greedy", "screen_seed": 1, "result_seeds": [2], "shells": shells, "models": models,
                "tasks": ["001"], "states": [{"state": "nominal"}]}
        screens, results = schedule.build_jobs(plan, {})
        cmd_screen, cmd_result = schedule.command(screens[0], plan), schedule.command(results[0], plan)
        check("scheduler: a plan's decoding reaches the screen and the result runs and their keys",
              cmd_screen[cmd_screen.index("--decoding") + 1] == "greedy" and cmd_result[cmd_result.index("--decoding") + 1] == "greedy"
              and json.loads(screens[0]["key"][6])["decoding"] == "greedy" and json.loads(results[0]["key"][6])["decoding"] == "greedy",
              (cmd_screen, cmd_result))
        unscreened = dict(plan, screen_seed=None, result_seeds=[1, 2, 3])
        screens, results = schedule.build_jobs(unscreened, {})
        check("scheduler: screen_seed null builds no screen, every result run ungated with screen seed 0",
              screens == [] and len(results) == 3 and all(j["screen_key"] is None and j["screen_seed"] == 0 for j in results)
              and sorted(j["result_seed"] for j in results) == [1, 2, 3], results)
    finally:
        up.shutdown()
        up.server_close()
        shutil.rmtree(tmp)


def test_task_recovery():
    """Known-answer controller checks without a provider, shell install or task oracle."""
    import dataclasses
    from pathlib import Path
    from types import SimpleNamespace
    sys.path.insert(0, os.path.join(ROOT, "runner"))
    import task_recovery as tr
    import schedule

    session = "11111111-2222-4333-8444-555555555555"

    def answer(message="exceeded retry limit, last status: 429 Too Many Requests", code=1, sid=session, timed_out=False):
        events = [{"type": "thread.started", "thread_id": sid},
                  {"type": "turn.failed", "error": {"message": message}} if code else {"type": "turn.completed"}]
        return SimpleNamespace(ok=code == 0, stdout="\n".join(json.dumps(e) for e in events), command=["codex"],
                               metadata={"returncode": code, "timed_out": timed_out})

    for message in ("last status: 429 Too Many Requests", "unexpected status 503 Service Unavailable",
                    "stream disconnected before completion", "request timed out"):
        check("task recovery: visible terminal request error: " + message, tr.terminal(answer(message))["eligible"])
    for result in (answer(code=0), answer(code=2), answer("authentication failed"), answer(timed_out=True),
                   SimpleNamespace(ok=False, stdout=json.dumps({"type": "item.completed", "error": "HTTP 429"}),
                                   metadata={"returncode": 1})):
        check("task recovery: ordinary exit, auth, tool failure or timeout does not resume", not tr.terminal(result)["eligible"])
    check("task recovery: off ignores unused knobs", tr.settings({"task_recovery": "off", "task_recovery_wait_s": -1}) is None)
    for overrides in ({"task_recovery_max_restarts": 0}, {"task_recovery_max_restarts": 1.5},
                      {"task_recovery_max_restarts": float("inf")}, {"task_recovery_wait_s": -1},
                      {"task_recovery_wait_s": float("nan")}):
        try:
            tr.settings(dict(task_recovery=tr.MODE, **overrides))
        except ValueError:
            check("task recovery: rejects invalid budget knobs", True)
        else:
            check("task recovery: rejects invalid budget knobs", False, overrides)

    Ctx = dataclasses.make_dataclass("RecoveryContext", ["timeout_sec", "prompt_file", "prompt", "model_config", "workspace", "sandbox"])
    policy = tr.settings({"task_recovery": tr.MODE, "task_recovery_max_restarts": 2, "task_recovery_wait_s": 1})
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ctx = Ctx(9, root / "prompt-round1.txt", "original", {"extra_args": ["--some-setting"]}, root, root)

        def run_answers(answers, policy=policy, duration=2, budget=9):
            now, contexts = [0.0], []

            class Inner:
                def run(self, context):
                    contexts.append(context)
                    now[0] += min(duration, context.timeout_sec)
                    return answers[len(contexts) - 1]

            controller = tr.CodexRecovery(policy, clock=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
            result = controller.run(Inner(), dataclasses.replace(ctx, timeout_sec=budget))
            return result.metadata["task_recovery"], contexts

        meta, contexts = run_answers([answer(), answer(code=0)])
        check("task recovery: native resume retains workspace, session and settings",
              len(contexts) == 2 and contexts[1].workspace == contexts[0].workspace
              and contexts[1].model_config["extra_args"] == ["--some-setting", "resume", session]
              and contexts[1].prompt == tr.CONTINUE_PROMPT and contexts[0].prompt == "original")
        check("task recovery: wait and previous attempt consume one budget",
              [c.timeout_sec for c in contexts] == [9, 6] and meta["elapsed_s"] == 5
              and meta["attempts"][0]["wait_s"] == 1, meta)
        check("task recovery: each attempt has a different log stem", contexts[0].prompt_file != contexts[1].prompt_file)
        meta, contexts = run_answers([answer(), answer(), answer()])
        check("task recovery: restart count bounded", len(contexts) == 3 and meta["stop_reason"] == "restart_limit")
        meta, contexts = run_answers([answer()], dict(policy, wait_s=100))
        check("task recovery: waiting exhausts budget without another launch",
              len(contexts) == 1 and meta["elapsed_s"] == 9 and meta["stop_reason"] == "deadline", meta)
        meta, contexts = run_answers([answer(code=0)])
        check("task recovery: successful CLI exit never resumed", len(contexts) == 1 and meta["stop_reason"] == "normal_exit")
        meta, contexts = run_answers([answer(sid=None)])
        check("task recovery: no new session fallback when UUID absent", len(contexts) == 1 and meta["stop_reason"] == "session_id_missing")
        meta, contexts = run_answers([answer(), answer(sid="99999999-2222-4333-8444-555555555555")])
        check("task recovery: different session stops further attempts", len(contexts) == 2 and meta["stop_reason"] == "session_mismatch")

    if sys.platform == "darwin":
        with tempfile.TemporaryDirectory() as tmp:
            late = Path(tmp) / "late.txt"
            child_code = "import time; from pathlib import Path; time.sleep(1); Path(%r).write_text('late')" % str(late)
            parent_code = ("import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',%r], start_new_session=True); "
                           "print('ready',flush=True); time.sleep(10)") % child_code
            process = tr._Subprocess(subprocess, time.monotonic() + 0.4, time.monotonic).Popen(
                [PY, "-c", parent_code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                check("task recovery: separate-group descendant started", process.stdout.readline().strip() == "ready")
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                process.wait()
                time.sleep(1.1)
                check("task recovery: deadline stops descendants in separate process groups", not late.exists())
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                process.stdout.close()
                process.stderr.close()

    old_key = schedule.tap_key("nominal", {})
    check("task recovery: off preserves serialized legacy slot", old_key == schedule.tap_key("nominal", {"task_recovery": "off"})
          and "task_recovery" not in json.loads(old_key))
    enabled = {"task_recovery": tr.MODE, "task_recovery_max_restarts": 2, "task_recovery_wait_s": 1}
    new_key = schedule.tap_key("nominal", enabled)
    roundtrip = schedule.result_tap_settings({"run": {"task_recovery": tr.settings(enabled)}})
    check("task recovery: all effective parameters survive run-key roundtrip", new_key != old_key
          and new_key == schedule.tap_key("nominal", roundtrip)
          and new_key != schedule.tap_key("nominal", dict(enabled, task_recovery_wait_s=2))
          and new_key != schedule.tap_key("nominal", dict(enabled, task_recovery_max_restarts=3)))
    plan = {"name": "recovery", "screen_seed": None, "result_seeds": [1], "tasks": ["001"],
            "shells": [{"shell": "codex", "endpoint": "local", "config_mode": "normalized"}],
            "models": [{"id": "m", "upstream": "http://127.0.0.1:1/v1", "context_window": 8, "local": True}],
            "states": [{"state": "nominal"}, dict(state="nominal", **enabled)]}
    screens, jobs = schedule.build_jobs(plan, {})
    cmd = schedule.command(jobs[1], plan)
    check("task recovery: scheduler gives on/off different slots and passes knobs", len(jobs) == 2 and not screens
          and jobs[0]["key"] != jobs[1]["key"] and cmd[cmd.index("--task-recovery") + 1] == tr.MODE
          and cmd[cmd.index("--task-recovery-max-restarts") + 1] == "2"
          and cmd[cmd.index("--task-recovery-wait-s") + 1] == "1")
    legacy_limit = {"provider_rate_limits": [{"status": 429}], "run": {"state": "nominal"}}
    dev_limit = dict(legacy_limit, run=dict(legacy_limit["run"], task_recovery=tr.settings(enabled)))
    check("task recovery: scheduler cannot start another whole task on 429",
          schedule.rate_limited(legacy_limit) and not schedule.rate_limited(dev_limit))
    executor = schedule.Executor({}, lambda _: None)
    launches = []
    with tempfile.TemporaryDirectory() as tmp:
        result_file = Path(tmp) / "result.json"
        result_file.write_text(json.dumps(dev_limit))
        def once(job, plan):
            launches.append(job)
            return 0, result_file
        executor._run_once = once
        check("task recovery: executor returns the original final result", executor.run(jobs[1], plan) == 0 and len(launches) == 1)

    def row(tries):
        return {"method": "POST", "path": "/v1/responses", "recovery": {"tries": tries}}
    first = {"usage": {"input_tokens": 10, "output_tokens": 3, "input_tokens_details": {"cached_tokens": 4}}}
    second = {"usage": {"input_tokens": 20, "output_tokens": 5}}
    usage = tr.usage_summary([row([first, second]), row([second])])
    check("task recovery: usage adds absorbed and resumed attempts without double counting",
          usage["total_tokens"] == 63 and usage["input_tokens"] == 50 and usage["cache_read_tokens"] == 4, usage)
    unknown = tr.usage_summary([row([first, {"usage": None}])])
    check("task recovery: missing usage stays unknown, partial known sums retained",
          unknown["total_tokens"] is None and unknown["known_tokens"]["total_tokens"] == 13
          and unknown["cost_usd"] is None and unknown["strict_cost_cap"] is False, unknown)
    injected = tr.usage_summary([row([{"fault": {"kind": "rate_limit"}}, first])])
    check("task recovery: pre-upstream injection costs no model tokens", injected["total_tokens"] == 13)


def test_provider_rate_limit_policy():
    """Same upstream failure, same retained outcome across treatment arms; no model or shell needed."""
    import contextlib
    import copy
    import io
    from pathlib import Path
    from unittest.mock import patch
    sys.path.insert(0, os.path.join(ROOT, "runner"))
    import schedule
    import run_hb
    import task_recovery as tr

    key = tr.RATE_LIMIT_KEY
    recovery = {"task_recovery": tr.MODE}
    plan = {"name": "fair", "screen_seed": 0, "result_seeds": [1], "tasks": ["001"], key: "retain",
            "shells": [{"shell": "codex", "endpoint": "local", "config_mode": "normalized"}],
            "models": [{"id": "m", "upstream": "http://127.0.0.1:1/v1", "context_window": 8, "local": True}],
            "states": [{"state": "injected"}, dict(state="injected", **recovery)]}
    screens, jobs = schedule.build_jobs(plan, {})
    for job in screens + jobs:
        args = run_hb.build_parser().parse_args(schedule.command(job, plan)[2:])
        policy = tr.rate_limit_policy(args.state, bool(tr.settings(vars(args))), getattr(args, key))
        applied = schedule.plan_tap_settings(job["settings"], plan, job["state"], job["result_seed"])
        run = {"shell": "codex", "endpoint": "local", "config_mode": "normalized", "state": args.state,
               "result_seed": args.result_seed, key: policy}
        if tr.settings(vars(args)):
            run["task_recovery"] = tr.settings(vars(args))
        record = {"run": run, "model": {"id": "m"}, "task": {"id": "001"},
                  "faults": {k.removeprefix("fault_"): v for k, v in applied.items() if k.startswith("fault_")}}
        check("rate policy: batch inheritance reaches CLI, screen and result key",
              policy == "retain" and schedule.result_run_key(record) == job["key"], (record, job["key"]))

    check("rate policy: effective defaults keep legacy keys",
          schedule.tap_key("nominal", {}) == schedule.tap_key("nominal", {key: "replace"})
          and schedule.tap_key("natural", {}) == schedule.tap_key("natural", {key: "retain"})
          and schedule.tap_key("injected", recovery) == schedule.tap_key("injected", dict(recovery, **{key: "retain"})))
    check("rate policy: genuinely different disposition changes slot",
          schedule.entry_slot({"state": "injected"}, {}) != schedule.entry_slot({"state": "injected", key: "retain"}, {}))
    override = copy.deepcopy(plan)
    override["states"][0][key] = "replace"
    _, different = schedule.build_jobs(override, {})
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        schedule.print_plan(override, [], different, {})
    check("rate policy: state overrides batch and dry-run names unequal rules",
          different[0]["settings"][key] == "replace" and "real-limit=replace" in output.getvalue()
          and "real-limit=retain" in output.getvalue() and "policies differ" in output.getvalue())
    for bad in (dict(recovery, **{key: "replace"}), {key: "unknown"}):
        try:
            schedule.tap_key("injected", bad)
        except SystemExit:
            check("rate policy: invalid policy or resumed whole-task replacement refused", True)
        else:
            check("rate policy: invalid policy or resumed whole-task replacement refused", False)
    bad_plan = copy.deepcopy(plan)
    bad_plan["shells"][0]["args"] = ["--provider-rate-limit-policy=retain"]
    try:
        schedule.build_jobs(bad_plan, {})
    except SystemExit:
        check("rate policy: cannot hide disposition in shell args", True)
    else:
        check("rate policy: cannot hide disposition in shell args", False)

    # A real (not tap-injected) 429 carries no reported usage. Both arms get identical failure data.
    trace = [{"method": "POST", "path": "/v1/responses", "status": 429, "response": {"error": "rate limited"}}]
    base = {"provider_rate_limits": [{"n": 1, "status": 429}], "oracle": {"passed": False, "outcome_score": 0.0},
            "usage": tr.usage_summary(trace), "error": None, "task": {"id": "001"}, "model": {"id": "m"},
            "run": {"shell": "codex", "endpoint": "local", "config_mode": "normalized", "state": "injected", "result_seed": 1}}
    for label, additions, count in [("off-retain", {key: "retain"}, 1),
                                    ("resume-retain", {key: "retain", "task_recovery": tr.settings(recovery)}, 1),
                                    ("off-default", {}, 2)]:
        record = copy.deepcopy(base)
        record["run"].update(additions)
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def once(job, plan):
                calls.append(job)
                directory = root / ("attempt-%d" % len(calls))
                directory.mkdir()
                path = directory / "result.json"
                path.write_text(json.dumps(record))
                return 0, path
            executor = schedule.Executor({}, lambda _: None)
            executor._run_once = once
            with patch.object(schedule.time, "sleep") as wait:
                executor.run(jobs[0], plan)
            check("rate policy: " + label + " original whole-task count", len(calls) == count)
            if count == 1:
                saved = json.loads((root / "attempt-1/result.json").read_text())
                check("rate policy: " + label + " keeps oracle, 429 and unknown cost",
                      saved == record and len(schedule.completed_runs(root)) == 1 and wait.call_count == 0
                      and saved["usage"]["total_tokens"] is None and saved["usage"]["cost_usd"] is None
                      and saved["usage"]["strict_cost_cap"] is False)
            else:
                check("rate policy: default still archives both rate-limited attempts and waits once",
                      len(list((root / schedule.RATE_LIMITED_ARCHIVE).glob("*/result.json"))) == 2 and wait.call_count == 1
                      and schedule.completed_runs(root) == {})
    chat = [{"method": "POST", "path": "/v1/chat/completions", "response": {"usage": {"prompt_tokens": 7, "completion_tokens": 3}}}]
    check("rate policy: retained Chat Completions usage is covered", tr.usage_summary(chat)["total_tokens"] == 10)


if __name__ == "__main__":
    from probe_selftest import run_checks
    run_checks(check)
    test_tool_and_verifier()
    test_tap()
    test_decoding()
    test_task_recovery()
    test_provider_rate_limit_policy()
    test_faults()
    test_fault_schedule()
    test_segment_kinds()
    test_client_close()
    test_recovery()
    test_replay()
    test_fault_anchor()
    test_keychain()
    test_hb_client_close()
    test_hb_stream_through()
    print("%d failures" % len(fails))
    sys.exit(1 if fails else 0)
