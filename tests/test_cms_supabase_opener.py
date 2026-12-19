"""The Supabase opener never follows a redirect: urllib would send the service key to wherever it points."""

import http.server
import threading

from mas import cms_supabase


def test_a_redirect_is_not_followed_with_the_key():
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append((self.path, self.headers.get("apikey")))
            if self.path == "/rest/v1/x":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{srv.server_address[1]}/elsewhere")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"[]")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        status, _ = cms_supabase._urllib_opener("GET", f"http://127.0.0.1:{srv.server_address[1]}/rest/v1/x",
                                                {"apikey": "service-key"}, None)
    finally:
        srv.shutdown()
    assert status == 302
    assert seen == [("/rest/v1/x", "service-key")]
