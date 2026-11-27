"""提供本地合成业务记录与报文收件箱。"""
import argparse
import json
import re
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
MAX_BODY = 65536
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}\Z")


def load_feeds(root=ROOT):
    return {file.stem: json.loads(file.read_text(encoding="utf-8"))
            for file in sorted((root / "feeds").glob("*.json"))}


def start_store(path):
    with closing(sqlite3.connect(path)) as database, database:
        database.execute("""CREATE TABLE IF NOT EXISTS inbox (
            peer TEXT NOT NULL, request_id TEXT NOT NULL, body TEXT NOT NULL,
            PRIMARY KEY (peer, request_id)
        )""")


class PeerHTTP(BaseHTTPRequestHandler):
    def log_message(self, pattern, *args):
        # 合成业务报文字段不进入 HTTP 访问日志。
        return

    def send_json(self, status, data):
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        url = urlsplit(self.path)
        parts = url.path.strip("/").split("/")
        if parts == ["health"]:
            self.send_json(200, {"status": "ready", "feeds": list(self.server.feeds)})
        elif len(parts) == 2 and parts[0] == "feeds" and parts[1] in self.server.feeds:
            self.read_feed(parts[1], url.query)
        elif len(parts) == 3 and parts[0] == "inbox" and parts[1] in self.server.inboxes:
            with closing(sqlite3.connect(self.server.database)) as database:
                row = database.execute("SELECT body FROM inbox WHERE peer=? AND request_id=?",
                                       (parts[1], parts[2])).fetchone()
            if row is None:
                self.send_json(404, {"error": "未收到该报文"})
            else:
                self.send_json(200, {"request": parts[2], "intake": "recorded",
                                     "body": json.loads(row[0])})
        else:
            self.send_json(404, {"error": "未知入口"})

    def read_feed(self, source, query):
        args = parse_qs(query, keep_blank_values=True)
        try:
            if any(key not in ("after", "through") or len(values) != 1
                   for key, values in args.items()):
                raise ValueError
            after = int(args.get("after", ["0"])[0])
            through = int(args["through"][0]) if "through" in args else None
            if after < 0:
                raise ValueError
        except ValueError:
            self.send_json(400, {"error": "游标或观察时刻无效"})
            return
        records = [event for event in self.server.feeds[source]
                   if event["cursor"] > after and (through is None or event["seen"] <= through)]
        self.send_json(200, {"source": source, "records": records,
                             "cursor": records[-1]["cursor"] if records else after})

    def do_POST(self):
        url = urlsplit(self.path)
        parts = url.path.strip("/").split("/")
        if (url.query or len(parts) != 3 or parts[0] != "inbox" or parts[1] not in self.server.inboxes
                or not IDENTIFIER.fullmatch(parts[2])):
            self.send_json(404, {"error": "未知收件入口"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                raise ValueError
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError
            frozen = json.dumps(body, ensure_ascii=False, sort_keys=True, allow_nan=False)
        except (ValueError, RecursionError):
            self.send_json(400, {"error": "报文应为有效的 UTF-8 JSON 对象"})
            return
        peer, request = parts[1], parts[2]
        with closing(sqlite3.connect(self.server.database)) as database, database:
            database.execute("INSERT OR IGNORE INTO inbox VALUES (?, ?, ?)",
                             (peer, request, frozen))
            existing, = database.execute("SELECT body FROM inbox WHERE peer=? AND request_id=?",
                                         (peer, request)).fetchone()
        if existing != frozen:
            self.send_json(409, {"error": "已有同号报文，内容不同"})
        else:
            self.send_json(202, {"request": request, "intake": "recorded"})


def create_server(path, port, host="127.0.0.1"):
    start_store(path)
    server = ThreadingHTTPServer((host, port), PeerHTTP)
    server.database = path
    server.feeds = load_feeds()
    server.inboxes = set(json.loads((ROOT / "partners.json").read_text(encoding="utf-8")))
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="监听地址")
    parser.add_argument("--port", type=int, default=8765, help="本地监听端口")
    parser.add_argument("--store", type=Path, default=Path("intake.sqlite3"), help="本地收件记录")
    args = parser.parse_args()
    with create_server(args.store, args.port, args.host) as server:
        print(f"本地资料服务 http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    main()
