import http.server
import io
import os
import tempfile
import threading
import unittest
from unittest import mock

from mapdata import MapdataError, fetch

BODY = b"x" * fetch.MINIMUM_SIZE


class FetchTest(unittest.TestCase):
    """Runs against a local server that plays back `responses`: (status, headers, body)."""

    def setUp(self):
        test = self
        self.responses = []
        self.requests = 0

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                test.requests += 1
                status, headers, body = test.responses.pop(0)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        self.cache_dir = cache.name

        self.sleep = mock.Mock()
        for patch in (mock.patch.object(fetch, "GEOFABRIK_URL", f"http://127.0.0.1:{server.server_port}/{{region}}"),
                      mock.patch.object(fetch.time, "sleep", self.sleep),
                      mock.patch("sys.stdout", io.StringIO())):
            patch.start()
            self.addCleanup(patch.stop)

    def download(self):
        fetch.fetch(["shikoku"], self.cache_dir, "test", force=False)

    def cached(self):
        return [name for name in sorted(os.listdir(self.cache_dir)) if name != fetch.SOURCES_FILE]

    def test_retries_a_truncated_download(self):
        length = {"Content-Length": str(len(BODY) + 1)}
        self.responses = [(200, length, BODY), (200, {"Content-Length": str(len(BODY))}, BODY)]
        self.download()
        self.assertEqual(self.requests, 2)
        self.assertEqual(self.cached(), ["shikoku-latest.osm.pbf"])
        self.assertEqual(fetch.load_sources(self.cache_dir)["shikoku"]["bytes"], len(BODY))

    def test_leaves_nothing_behind_when_every_attempt_is_truncated(self):
        self.responses = [(200, {"Content-Length": str(len(BODY) + 1)}, BODY)] * fetch.ATTEMPTS
        with self.assertRaisesRegex(MapdataError, "connection closed"):
            self.download()
        self.assertEqual(self.cached(), [])

    def test_does_not_retry_client_errors(self):
        self.responses = [(404, {}, b"")]
        with self.assertRaisesRegex(MapdataError, "404"):
            self.download()
        self.assertEqual(self.requests, 1)

    def test_waits_as_long_as_the_server_asks(self):
        self.responses = [(429, {"Retry-After": "42"}, b""), (503, {}, b""), (200, {}, BODY)]
        self.download()
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [42.0, fetch.RETRY_WAIT_S])

    def test_gives_up_when_the_server_asks_for_a_long_wait(self):
        self.responses = [(503, {"Retry-After": "86400"}, b"")]
        with self.assertRaisesRegex(MapdataError, "86400"):
            self.download()
        self.sleep.assert_not_called()

    def test_rejects_an_error_page_with_status_200(self):
        self.responses = [(200, {}, b"<html>maintenance</html>")]
        with self.assertRaisesRegex(MapdataError, "error page"):
            self.download()
        self.assertEqual(self.cached(), [])
