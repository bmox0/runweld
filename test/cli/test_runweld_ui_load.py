from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from http.client import HTTPConnection
from threading import Event, Thread
import unittest
from unittest.mock import patch

from runweld.ui.server import create_ui_server


class UiLoadTests(unittest.TestCase):
    def test_ui_load_and_stale_fallback(self):
        started = Event()
        release = Event()
        builds = []
        failed = False

        def build():
            builds.append(len(builds) + 1)
            started.set()
            assert release.wait(5)
            if failed:
                raise OSError("private snapshot location")
            return {"read_only": True}, "fixture"

        with patch("runweld.ui.server.build_global_snapshot", build), create_ui_server(port=0) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def get(path="/api/state", headers=None, disconnect=False):
                client = HTTPConnection(*server.server_address, timeout=3)
                try:
                    client.request("GET", path, headers=headers or {})
                    if disconnect:
                        return
                    response = client.getresponse()
                    return response.status, response.headers, response.read()
                finally:
                    client.close()

            try:
                with ThreadPoolExecutor(max_workers=16) as pool:
                    first = pool.submit(get)
                    assert started.wait(2)
                    concurrent = [pool.submit(get) for _ in range(9)]
                    pool.submit(get, disconnect=True).result(timeout=2)
                    assert get("/healthz")[0] == 200, "health should stay responsive during saturated state reads"
                    done, _ = wait(concurrent, timeout=2, return_when=FIRST_COMPLETED)
                    assert any(job.result()[0] == 503 for job in done), "admission rejects excess work before the build finishes"
                    assert builds == [1], "ui#bounded-observation shares one build while requests overlap"
                    release.set()
                    status, headers, body = first.result()
                    assert status == 200
                    assert all(job.result()[0] in (200, 503) for job in concurrent)
                assert get()[2] == body
                assert get(headers={"If-None-Match": headers["ETag"]})[0] == 304
                assert builds == [1], "ui#bounded-observation shares the same two-second refresh window"
                with patch("runweld.ui.server.monotonic", return_value=1e12), patch("runweld.ui.server.SNAPSHOT_REUSE_SECONDS", 0):
                    failed = True
                    stale, stale_headers, stale_body = get()
                    assert stale == 200 and stale_body == body
                    assert stale_headers["X-Runweld-Snapshot-Stale"] == "true"
                    assert stale_headers["X-Runweld-Snapshot-At"] == headers["X-Runweld-Snapshot-At"]
                    assert get(headers={"If-None-Match": headers["ETag"]})[1]["X-Runweld-Snapshot-Stale"] == "true"
                    failed = False
                    fresh, fresh_headers, _ = get()
                    assert fresh == 200 and fresh_headers["X-Runweld-Snapshot-Stale"] is None
            finally:
                release.set()
                server.shutdown()
                thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
