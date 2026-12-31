"""hb_stream_through: Harness-Bench's usage proxy hands a streamed answer to the shell as each upstream chunk arrives.

The usage proxy reads the whole upstream response before it answers. A shell that streams then gets its first event only
when the model has finished, so a first-event or stream-idle watchdog times the whole generation and cuts a long answer
that was arriving token by token (S0 on GLM-5.3: OpenClaw's 120 s deadline, Hermes's 181 s stale detection); connected to
the provider, the shell would have seen the tokens arrive. install() relays a 2xx text/event-stream answer to the shell
chunk by chunk, HTTP/1.1 chunked and the connection closed after it, and gives the proxy the same bytes once the stream
has ended, so its usage, requests.jsonl line and raw response file come out as before. Any other answer takes the
proxy's own path unchanged.

    import hb_stream_through; hb_stream_through.install()   # once harnessbench is importable, before run_task

install() installs hb_client_abort first and wraps it. An answer counts as handed over, and is logged, once the upstream
has sent its terminal event (tap_proxy.body_cut), even when the shell closes on that event before the upstream's last
bytes are read, and also when the stream ends without one while the shell is still connected, as the proxy logged a cut
stream it handed over. A shell that hangs up before either gets the upstream connection shut by the watch, or closed
after the failed write, and the request is not logged, as for any abandoned request. An upstream whose framing shows a
stream broken mid-way (chunked, or a length) ends the shell's connection without the closing chunk; the tap ends every
stream by closing, so behind it a broken stream still reaches the shell as one that ends early. Harness-Bench stays
fetched, not copied: install() changes the loaded module's handler class and its urlopen name, and the proxy's own write
of the answer, which the shell already has, goes to a sink.
"""
import http.client
import select
import socket
import threading

import hb_client_abort
import tap_proxy

# the response headers the proxy leaves out when it answers; the relay frames the body itself
NOT_PASSED = {"content-length", "transfer-encoding", "connection", "content-encoding"}
_request = threading.local()


class _Sink:
    """Takes the proxy's own write of an answer the relay already handed over."""

    def write(self, data):
        return len(data)

    def flush(self):
        pass


def _shell_left(handler):
    """True when the shell has closed its end of the connection: its socket reads end of file, or fails."""
    try:
        return bool(select.select([handler.connection], [], [], 0)[0]) and handler.connection.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


class _Relay:
    """The upstream response as the proxy's forward uses it; read() streams the answer to the shell while it reads."""

    def __init__(self, resp, handler):
        self.resp, self.handler = resp, handler
        self.status, self.headers = resp.status, resp.headers

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.resp.close()

    def read(self):
        handler, resp = self.handler, self.resp
        chunked = handler.request_version != "HTTP/1.0"
        ctype = self.headers.get("Content-Type", "")
        body = bytearray()
        try:
            if chunked:
                handler.protocol_version = "HTTP/1.1"
            handler.send_response(self.status)
            for key, value in self.headers.items():
                if key.lower() not in NOT_PASSED:
                    handler.send_header(key, value)
            if chunked:
                handler.send_header("Transfer-Encoding", "chunked")
            handler.send_header("Connection", "close")
            handler.end_headers()
            # read1 hands over what one upstream chunk holds; read(n) waits for n bytes and would hold tokens back
            read = getattr(resp, "read1", None) or resp.read
            while True:
                try:
                    chunk = read(65536)
                except (OSError, http.client.HTTPException):
                    # a shell that closes on the terminal event can leave, and hb_client_abort's watch shut the upstream
                    # socket, before the upstream's last bytes are read; the answer is whole all the same
                    if tap_proxy.body_cut(bytes(body), True, ctype):
                        raise
                    break
                if not chunk:
                    # the tap ends a stream by closing, and the watch's shutdown reads the same way when the shell leaves
                    if tap_proxy.body_cut(bytes(body), True, ctype) and _shell_left(handler):
                        raise BrokenPipeError("the shell hung up during the stream")
                    break
                body += chunk
                handler.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk) if chunked else chunk)
        except (OSError, http.client.HTTPException):
            resp.close()
            raise
        if chunked:
            try:
                handler.wfile.write(b"0\r\n\r\n")
            except OSError:
                pass  # the shell has every byte of the answer and closed on its last event
        handler.wfile = _Sink()
        return bytes(body)


def install():
    hb_client_abort.install()
    from harnessbench import usage_proxy
    handler = usage_proxy._UsageProxyHandler
    if getattr(handler, "stream_through_installed", False):
        return
    forward, opener = handler._forward, usage_proxy.urlopen

    def urlopen(*args, **kwargs):
        resp = opener(*args, **kwargs)
        shell = getattr(_request, "handler", None)
        if shell is None or not 200 <= resp.status < 300 or "text/event-stream" not in resp.headers.get("Content-Type", "").lower():
            return resp
        return _Relay(resp, shell)

    def _forward(self):
        wfile, _request.handler = self.wfile, self
        try:
            forward(self)
        finally:
            self.wfile, _request.handler = wfile, None

    handler._forward = _forward
    handler.stream_through_installed = True
    usage_proxy.urlopen = urlopen
