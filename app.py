"""开放日报名：访客入口、本地投递入口与值班员查询。

运行::

    python3 app.py --port 8770 --store open-day.sqlite3

可选地把 ``peer.py`` 的资料服务作为上游，持续读取四个来源的观察，
或直接向 ``/observations`` 投递单条观察用于本地演练。
"""
import argparse
import json
import re
import sqlite3
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import parse_qs, urlsplit

from delivery import DeliveryLedger
from identity import VisitorRegistry
from programme import ProgrammeBook
from service import OpenDayService, RequestError
from state import LoginState

ROOT = Path(__file__).resolve().parent
MAX_BODY = 65536
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}\Z")
PEERS = ("spring", "willow")


def start_store(path):
    with closing(sqlite3.connect(path)) as database, database:
        database.execute("""CREATE TABLE IF NOT EXISTS inbox (
            peer TEXT NOT NULL, request_id TEXT NOT NULL, body TEXT NOT NULL,
            PRIMARY KEY (peer, request_id)
        )""")


def store_message(path, peer, request, body):
    """写入一条本地投递报文；同号同内容幂等，同号异内容拒绝。"""
    frozen = json.dumps(body, ensure_ascii=False, sort_keys=True, allow_nan=False)
    with closing(sqlite3.connect(path)) as database, database:
        database.execute("INSERT OR IGNORE INTO inbox VALUES (?, ?, ?)",
                         (peer, request, frozen))
        existing, = database.execute(
            "SELECT body FROM inbox WHERE peer=? AND request_id=?",
            (peer, request)).fetchone()
    return existing == frozen


def load_message(path, peer, request):
    with closing(sqlite3.connect(path)) as database:
        row = database.execute("SELECT body FROM inbox WHERE peer=? AND request_id=?",
                               (peer, request)).fetchone()
    return None if row is None else json.loads(row[0])


class OpenDayApp:
    """把服务状态、本地投递记录和串行访问放在一起。

    ``feeds_dir`` 用于本地演练：启动后按当前时钟重放该目录下的样本
    观察，使登录、投递与暂停窗口的行为可以复现。``peer_url`` 则连接
    ``peer.py`` 提供的资料服务。
    """

    def __init__(self, store, now, peer_url=None, feeds_dir=None):
        self.store = store
        self.lock = Lock()
        self.service = OpenDayService(now, sender=self.deliver)
        self.peer_url = peer_url
        self._cursors = {}
        self._now = now
        self._feeds = {}
        if feeds_dir is not None:
            self._feeds = {file.stem: json.loads(file.read_text(encoding="utf-8"))
                           for file in sorted(Path(feeds_dir).glob("*.json"))}

    def deliver(self, provider, request, payload):
        """本地投递方：先记下请求，再尝试模拟送出。

        ``recorded`` 只表示本地投递入口收下了报文，不表示已经送出；
        返回 ``unconfirmed`` 模拟“可能已送出但页面没有拿到答复”。
        """
        stored = store_message(self.store, provider, request, payload)
        if self.peer_url is not None and not self._forward(provider, request, payload):
            return "unconfirmed"
        return "recorded" if stored else "duplicate"

    def _forward(self, provider, request, payload):
        from urllib.error import HTTPError, URLError
        from urllib.request import Request, urlopen
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            with urlopen(Request(f"{self.peer_url}/inbox/{provider}/{request}", data=data),
                         timeout=2) as response:
                return response.status == 202
        except (HTTPError, URLError, OSError):
            # 页面没有拿到答复：请求可能已经被投递方收下。
            return False

    def call(self, operation, *args, **kwargs):
        with self.lock:
            return operation(*args, **kwargs)

    def sync(self):
        if self.peer_url is not None:
            self.sync_peer()
        elif self._feeds:
            self.sync_local_feeds()

    def sync_local_feeds(self):
        """按当前时钟重放本地样本观察，顺序与 ``seen`` 一致。"""
        through = int(self._now())
        for source, events in self._feeds.items():
            cursor = self._cursors.get(source, 0)
            for event in events:
                if event["cursor"] <= cursor or event["seen"] > through:
                    continue
                try:
                    self.call(self.service.observe, source, event["kind"],
                              event.get("record") or {}, event.get("at", event["seen"]),
                              event["seen"], event["cursor"])
                except ValueError:
                    continue
                self._cursors[source] = event["cursor"]

    def sync_peer(self):
        """从上游资料服务拉取四个来源的新观察并应用。"""
        if not self.peer_url:
            return
        from urllib.request import urlopen
        through = int(self._now())
        for source in ("programme", "registry", "spring", "willow"):
            cursor = self._cursors.get(source, 0)
            try:
                with urlopen(f"{self.peer_url}/feeds/{source}?after={cursor}"
                             f"&through={through}", timeout=3) as response:
                    data = json.load(response)
            except OSError:
                continue
            for event in data.get("records", []):
                try:
                    self.call(self.service.observe, source, event["kind"],
                              event.get("record") or {}, event.get("at", event["seen"]),
                              event["seen"], event.get("cursor"))
                except (KeyError, ValueError):
                    continue
            self._cursors[source] = data.get("cursor", cursor)


class AppHTTP(BaseHTTPRequestHandler):
    @property
    def app(self):
        return self.server.app

    def log_message(self, pattern, *args):
        return

    def send_json(self, status, data):
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def read_body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= MAX_BODY:
            raise RequestError(400, "报文应为有效的 UTF-8 JSON 对象")
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            raise RequestError(400, "报文应为有效的 UTF-8 JSON 对象")
        if not isinstance(body, dict):
            raise RequestError(400, "报文应为有效的 UTF-8 JSON 对象")
        return body

    def do_GET(self):
        url = urlsplit(self.path)
        parts = url.path.strip("/").split("/")
        try:
            self.app.sync()
            if parts == ["health"]:
                self.send_json(200, {"status": "ready", "peers": list(PEERS)})
            elif len(parts) == 3 and parts[0] == "inbox" and parts[1] in PEERS:
                body = load_message(self.app.store, parts[1], parts[2])
                if body is None:
                    self.send_json(404, {"error": "未收到该报文"})
                else:
                    self.send_json(200, {"request": parts[2], "intake": "recorded",
                                         "body": body})
            elif len(parts) == 3 and parts[0] == "desk" and parts[1] == "requests":
                view = self.app.call(self.app.service.desk, parts[2])
                self.send_json(200, view)
            elif parts == ["open-day", "status"]:
                args = parse_qs(url.query, keep_blank_values=True)
                login = self.require(args, "login")
                terminal = self.require(args, "terminal")
                view = self.app.call(self.app.service.booking_status, login, terminal)
                self.send_json(200, view)
            else:
                self.send_json(404, {"error": "未知入口"})
        except RequestError as error:
            self.send_json(error.status, {"error": error.message})
        except ValueError as error:
            self.send_json(400, {"error": str(error)})

    @staticmethod
    def require(args, name):
        values = args.get(name)
        if not values or len(values) != 1 or not values[0]:
            raise RequestError(400, f"缺少{name}")
        return values[0]

    def do_POST(self):
        url = urlsplit(self.path)
        parts = url.path.strip("/").split("/")
        try:
            body = self.read_body()
            self.app.sync()
            if len(parts) == 3 and parts[0] == "inbox" and parts[1] in PEERS:
                if not IDENTIFIER.fullmatch(parts[2]):
                    raise RequestError(404, "未知收件入口")
                if not store_message(self.app.store, parts[1], parts[2], body):
                    self.send_json(409, {"error": "已有同号报文，内容不同"})
                else:
                    self.send_json(202, {"request": parts[2], "intake": "recorded"})
            elif parts == ["observations"]:
                source = body.pop("source", None)
                kind = body.pop("kind", None)
                seen = body.pop("seen", None)
                at = body.pop("at", seen)
                record = body.pop("record", None)
                cursor = body.pop("cursor", None)
                if not isinstance(source, str) or not isinstance(kind, str) \
                        or not isinstance(seen, int) or not isinstance(record, dict):
                    raise RequestError(400, "观察记录不完整")
                result = self.app.call(self.app.service.observe, source, kind,
                                       record, at, seen, cursor)
                self.send_json(202, {"observation": "applied"})
            elif parts == ["open-day", "login"]:
                view = self.app.call(self.app.service.begin,
                                     body.get("terminal"), body.get("login"))
                self.send_json(200, view)
            elif parts == ["open-day", "identify"]:
                view = self.app.call(self.app.service.identify,
                                     self.need(body, "login"), self.need(body, "terminal"),
                                     body.get("address"), body.get("programme"))
                self.send_json(202, view)
            elif parts == ["open-day", "resend"]:
                view = self.app.call(self.app.service.resend,
                                     self.need(body, "login"), self.need(body, "terminal"))
                self.send_json(202, view)
            elif parts == ["open-day", "verify"]:
                view = self.app.call(self.app.service.verify,
                                     self.need(body, "login"), self.need(body, "terminal"),
                                     body.get("code"))
                self.send_json(200, view)
            elif parts == ["open-day", "reserve"]:
                view = self.app.call(self.app.service.reserve,
                                     self.need(body, "login"), self.need(body, "terminal"),
                                     self.need(body, "grant"), body.get("programme"))
                self.send_json(200, view)
            elif parts == ["open-day", "confirm"]:
                view = self.app.call(self.app.service.confirm,
                                     self.need(body, "login"), self.need(body, "terminal"),
                                     self.need(body, "grant"), body.get("programme"))
                self.send_json(200, view)
            else:
                self.send_json(404, {"error": "未知入口"})
        except RequestError as error:
            self.send_json(error.status, {"error": error.message})
        except ValueError as error:
            self.send_json(400, {"error": str(error)})

    @staticmethod
    def need(body, name):
        value = body.get(name)
        if not isinstance(value, str) or not value:
            raise RequestError(400, f"缺少{name}")
        return value


def create_server(path, port, host="127.0.0.1", now=None, peer_url=None, feeds_dir=None):
    start_store(path)
    app = OpenDayApp(path, now or (lambda: int(time.monotonic())),
                     peer_url=peer_url, feeds_dir=feeds_dir)
    server = ThreadingHTTPServer((host, port), AppHTTP)
    server.app = app
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="监听地址")
    parser.add_argument("--port", type=int, default=8770, help="本地监听端口")
    parser.add_argument("--store", type=Path, default=Path("open-day.sqlite3"),
                        help="本地投递与报名记录")
    parser.add_argument("--peer", default=None,
                        help="可选的上游资料服务地址，例如 http://127.0.0.1:8765")
    parser.add_argument("--feeds", type=Path, default=None,
                        help="本地演练时重放该目录下的样本观察，例如 feeds")
    args = parser.parse_args()
    started = time.monotonic()
    with create_server(args.store, args.port, args.host,
                       now=lambda: int(time.monotonic() - started),
                       peer_url=args.peer, feeds_dir=args.feeds) as server:
        print(f"开放日报名 http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    main()
