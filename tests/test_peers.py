"""核对资料、接口和收件记录。"""
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from peer import ROOT, create_server, load_feeds


class PeerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "intake.sqlite3"

    def boot(self):
        server = create_server(self.db_path, 0)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        return server, thread

    @staticmethod
    def stop(server, thread):
        server.shutdown()
        thread.join()
        server.server_close()

    @staticmethod
    def call(server, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = Request(f"http://127.0.0.1:{server.server_port}{path}", data=data)
        with urlopen(req, timeout=4) as response:
            return response.status, json.load(response)

    def test_each_feed_is_delivered_in_observation_order(self):
        server, thread = self.boot()
        self.addCleanup(self.stop, server, thread)
        feeds = load_feeds()
        self.assertEqual(self.call(server, "/health")[1]["feeds"], list(feeds))
        for source, events in feeds.items():
            with self.subTest(source=source):
                self.assertTrue(events)
                cutoff = events[0]["seen"]
                head = self.call(server, f"/feeds/{source}?through={cutoff}")[1]
                tail = self.call(server, f"/feeds/{source}?after={head['cursor']}")[1]
                self.assertEqual(head["records"] + tail["records"], events)
                self.assertTrue(all(row["seen"] <= cutoff for row in head["records"]))
                self.assertTrue(all(row["seen"] > cutoff for row in tail["records"]))
                self.assertEqual([row["cursor"] for row in events], list(range(1, len(events) + 1)))
                self.assertEqual([row["seen"] for row in events], sorted(row["seen"] for row in events))
                self.assertTrue(all(row["at"] <= row["seen"] for row in events))
        with self.assertRaises(HTTPError) as failure:
            self.call(server, "/feeds/unknown")
        self.assertEqual(failure.exception.code, 404)

    def test_transport_receipt_is_persistent_and_scoped(self):
        server, thread = self.boot()
        peer = next(iter(sorted(server.inboxes)))
        route = f"/inbox/{peer}/transport-1"
        payload = {"reference": "local-17", "part": 1}
        try:
            status, receipt = self.call(server, route, payload)
            self.assertEqual((status, receipt), (202, {"request": "transport-1", "intake": "recorded"}))
            self.assertEqual(self.call(server, route, dict(reversed(list(payload.items())))), (status, receipt))
            with self.assertRaises(HTTPError) as failure:
                self.call(server, route, {"reference": "different"})
            self.assertEqual(failure.exception.code, 409)
            for other in server.inboxes - {peer}:
                with self.assertRaises(HTTPError) as missing:
                    self.call(server, f"/inbox/{other}/transport-1")
                self.assertEqual(missing.exception.code, 404)
        finally:
            self.stop(server, thread)
        server, thread = self.boot()
        self.addCleanup(self.stop, server, thread)
        self.assertEqual(self.call(server, route)[1]["body"], payload)


    def test_related_observations_are_distinct(self):
        server, thread = self.boot()
        self.addCleanup(self.stop, server, thread)
        observations = (
            ('registry', 'visitor', 28, 'visitor', 'v17'),
            ('spring', 'sent', 36, 'challenge', 'c1'),
        )
        for source, kind, time, field, value in observations:
            with self.subTest(source=source, kind=kind):
                earlier = self.call(server, f"/feeds/{source}?through={time - 1}")[1]
                current = self.call(server, f"/feeds/{source}?after={earlier['cursor']}&through={time}")[1]
                self.assertTrue(any(row["kind"] == kind and row["seen"] == time
                                    and row["record"].get(field) == value
                                    for row in current["records"]))


if __name__ == "__main__":
    unittest.main()
