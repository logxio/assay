"""hb_client_abort: Harness-Bench's usage proxy passes a shell's hang-up on to its upstream.

The usage proxy reads the whole upstream response before it answers, and learns that the shell gave up only when it
writes that answer back. Until then the abandoned request keeps generating on the model server, and a local server
with one slot makes the next request wait behind it; connected directly, the server would have seen the disconnect and
stopped. install() wraps the proxy's request handling in the tap's ClientWatch and gives the proxy the tap's upstream
opener, so a shell that closes its connection gets the proxy's upstream connection shut, and the tap behind the proxy
does the same toward the model server.

    import hb_client_abort; hb_client_abort.install()   # once harnessbench is importable, before run_task

Harness-Bench stays fetched, not copied: install() changes the loaded module's handler class and its urlopen name and
leaves the proxy's logging as it is. An abandoned request is not written to the proxy's requests.jsonl, the same as a
shell hanging up after the answer was ready; the tap trace keeps it with status 499.
"""
import http.client
import io

import tap_proxy


def install():
    from harnessbench import usage_proxy
    handler = usage_proxy._UsageProxyHandler
    if getattr(handler, "client_abort_installed", False):
        return
    forward = handler._forward

    def _forward(self):
        # A watch that finds bytes waiting on the shell's socket takes them for the shell still talking and stops
        # watching. The proxy reads the request body inside forward, so a body that reached the socket after the
        # headers could end the watch before the request went upstream, and that shell's hang-up went unnoticed. The
        # body is read here first and handed to forward from memory, as the tap reads its own before watching.
        length = int(self.headers.get("Content-Length") or 0)
        rfile = self.rfile
        self.rfile = io.BytesIO(rfile.read(length) if length > 0 else b"")
        watch = tap_proxy.ClientWatch(self.connection)
        try:
            forward(self)
        except (OSError, http.client.HTTPException):
            # the proxy answers upstream HTTP and URL errors itself; what escapes is a cut upstream read
            if not watch.hung_up():
                raise
        finally:
            watch.stop()
            self.rfile = rfile

    handler._forward = _forward
    handler.client_abort_installed = True
    usage_proxy.urlopen = tap_proxy.open_upstream
