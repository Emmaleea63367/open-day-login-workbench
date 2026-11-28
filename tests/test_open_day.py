"""核对联系方式代次、投递回执归并与登录/报名规则。"""
import json
from pathlib import Path
import tempfile
import unittest

from app import OpenDayApp, create_server, start_store
from delivery import DeliveryLedger
from identity import VisitorRegistry, normalize_address
from service import OpenDayService, RequestError

ROOT = Path(__file__).resolve().parent.parent


def feeds():
    return {file.stem: json.loads((ROOT / "feeds" / f"{file.stem}.json").read_text("utf-8"))
            for file in (ROOT / "feeds").glob("*.json")}


class RegistryTest(unittest.TestCase):
    def test_shared_and_disabled_addresses_do_not_identify_a_visitor(self):
        registry = VisitorRegistry()
        for event in feeds()["registry"]:
            registry.apply(event["record"], event["seen"], event["cursor"])
        self.assertTrue(registry.resolve("river@museum.example").outcome != "unique")
        shared = registry.resolve("shared@museum.example")
        self.assertEqual(shared.outcome, "ambiguous")
        self.assertEqual(shared.visitor, None)
        self.assertEqual(registry.resolve("rain@museum.example").outcome, "disabled")
        self.assertEqual(registry.resolve("nobody@museum.example").outcome, "unknown")

    def test_generation_replaces_older_address_and_keeps_identity(self):
        registry = VisitorRegistry()
        for event in feeds()["registry"]:
            registry.apply(event["record"], event["seen"], event["cursor"])
        current = registry.resolve("new-river@museum.example")
        self.assertTrue(current.usable)
        self.assertEqual((current.visitor.visitor, current.visitor.generation), ("v17", 2))
        # 迟到的旧代次记录不能把已经生效的地址换回去。
        registry.apply({"visitor": "v17", "address": "river@museum.example",
                        "generation": 1, "state": "active"}, 99, 99)
        self.assertEqual(registry.get("v17").address, "new-river@museum.example")

    def test_address_normalization(self):
        self.assertEqual(normalize_address(" River@Museum.Example "),
                         "river@museum.example")
        with self.assertRaises(ValueError):
            normalize_address("not-an-address")


class DeliveryTest(unittest.TestCase):
    def test_acceptance_is_not_delivery_and_late_result_lands_on_original(self):
        ledger = DeliveryLedger()
        for event in feeds()["spring"]:
            ledger.apply("spring", event["kind"], event["record"],
                         event["seen"], event["at"])
        entry = ledger.get("spring", "sp9")
        # queued -> unknown -> sent；最后一条虽然到得晚，仍归到 sp9。
        self.assertEqual(entry.status, "sent")
        self.assertTrue(entry.late)
        self.assertEqual(entry.challenge, "c1")
        self.assertFalse(entry.uncertain)
        self.assertEqual(ledger.get("spring", "sp10").status, "not-sent")

    def test_provider_namespaces_are_independent(self):
        ledger = DeliveryLedger()
        ledger.apply("spring", "cancelled", {"request": "1", "challenge": "c"}, 5)
        ledger.apply("willow", "accepted", {"request": "1", "challenge": "c"}, 5)
        self.assertEqual(ledger.get("spring", "1").status, "not-sent")
        self.assertEqual(ledger.get("willow", "1").status, "accepted")

    def test_willow_acceptance_means_started_not_sent(self):
        ledger = DeliveryLedger()
        for event in feeds()["willow"]:
            ledger.apply("willow", event["kind"], event["record"],
                         event["seen"], event["at"])
        entry = ledger.get("willow", "wl4")
        self.assertEqual(entry.status, "sent")
        self.assertFalse(entry.uncertain)


class LoginTest(unittest.TestCase):
    def setUp(self):
        self.clock = [0]
        self.sent = []
        self.service = OpenDayService(lambda: self.clock[0], sender=self._sender)

    def _sender(self, provider, request, payload):
        self.sent.append((provider, request, payload))
        return "recorded"

    def load(self, through):
        self.clock[0] = through
        for source, events in feeds().items():
            for event in events:
                if event["seen"] <= through:
                    self.service.observe(source, event["kind"], event["record"],
                                         event["at"], event["seen"], event["cursor"])

    def login(self, terminal, address="river@museum.example"):
        started = self.service.begin(terminal)
        view = self.service.identify(started["login"], terminal, address)
        return started["login"], terminal, view

    def code_for(self, login, terminal):
        session = self.service.state.session_for(login, terminal)
        challenge = self.service.state.challenges[session.challenge]
        return challenge.code

    def test_two_terminals_get_separate_attempts(self):
        self.load(20)
        login_a, term_a, _ = self.login("phone-a")
        login_b, term_b, _ = self.login("phone-b")
        self.assertNotEqual(login_a, login_b)
        self.assertEqual(len(self.sent), 2)
        code_a = self.code_for(login_a, term_a)
        # 不同终端的登录不能互换验证结果。
        with self.assertRaises(RequestError):
            self.service.verify(login_b, term_b, code_a) if False else \
                self.service.verify(login_a, term_b, code_a)
        self.assertEqual(self.service.verify(login_b, term_b,
                                             self.code_for(login_b, term_b))["status"],
                         "verified")
        self.assertEqual(self.service.verify(login_a, term_a, code_a)["status"], "verified")

    def test_same_intent_continues_without_new_send(self):
        self.load(20)
        login, term, _ = self.login("phone-a")
        count = len(self.sent)
        again = self.service.begin(term, login)
        self.assertEqual(again["next"], "continue")
        self.service.identify(login, term, "river@museum.example")
        self.assertEqual(len(self.sent), count)
        self.assertEqual(self.service.resend(login, term)["next"], "verify")
        self.assertEqual(len(self.sent), count)

    def test_unusable_addresses_are_indistinguishable(self):
        self.load(20)
        for address in ("nobody@museum.example", "rain@museum.example",
                        "shared@museum.example"):
            with self.subTest(address=address):
                login, term, view = self.login("phone", address)
                self.assertEqual(view["status"], "accepted")
                self.assertEqual(len(self.sent), 0)
                self.assertIsNone(self.service.state.session_for(login, term).visitor)

    def test_repeated_verification_does_not_create_more_grants(self):
        self.load(20)
        login, term, _ = self.login("phone")
        code = self.code_for(login, term)
        first = self.service.verify(login, term, code)
        second = self.service.verify(login, term, code)
        self.assertEqual(first["grant"], second["grant"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(len([g for g in self.service.state.grants.values()
                              if g.session_id == self.service.state.session_for(
                                  login, term).session_id]), 1)

    def test_guesses_are_limited_and_lock_the_attempt(self):
        self.load(20)
        login, term, _ = self.login("phone")
        code = self.code_for(login, term)
        for _ in range(4):
            self.assertEqual(self.service.verify(login, term, "111111")["reason"],
                             "invalid")
        self.assertEqual(self.service.verify(login, term, "111111")["reason"], "locked")
        self.assertEqual(self.service.verify(login, term, code)["reason"], "locked")

    def test_contact_generation_change_invalidates_delivered_code(self):
        self.load(20)
        login, term, _ = self.login("phone")
        verified = self.service.verify(login, term, self.code_for(login, term))
        self.service.confirm(login, term, verified["grant"])
        # 另一台终端在旧地址上拿到但尚未使用的码。
        late, late_term, _ = self.login("late")
        late_code = self.code_for(late, late_term)
        # 档案中出现第 2 代联系方式后，已投递到旧地址的码不能再产生访问。
        self.load(29)
        self.assertEqual(self.service.verify(late, late_term, late_code)["status"],
                         "rejected")
        # 代次变更不影响原档案已经确认的名额。
        self.load(30)
        view = self.service.booking_status(login, term)
        self.assertEqual((view["status"], view["booking"]), ("confirmed", "b-17"))

    def test_uncertain_delivery_waits_then_switches_provider(self):
        self.load(20)
        login, term, _ = self.login("phone")
        self.assertEqual([p for p, _, _ in self.sent], ["spring"])
        self.service.resend(login, term)
        self.assertEqual(len(self.sent), 1)       # 等待期内不连环发送
        self.load(30)                             # 超过等待期，仍未确定
        self.service.resend(login, term)
        self.assertEqual([p for p, _, _ in self.sent], ["spring", "willow"])

    def test_explicit_not_sent_allows_provider_switch(self):
        self.load(20)
        login, term, _ = self.login("phone")
        _, _, payload = self.sent[-1]
        self.service.observe("spring", "cancelled",
                             {"request": payload["request"],
                              "challenge": payload["challenge"]}, 21, 21, 90)
        self.load(30)
        self.service.resend(login, term)
        self.assertEqual(self.sent[-1][0], "willow")

    def test_quiet_window_sends_nothing_and_keeps_existing_attempt(self):
        self.load(30)
        login, term, _ = self.login("evening", "new-river@museum.example")
        code = self.code_for(login, term)
        self.load(44)
        self.service.resend(login, term)
        count = len(self.sent)
        self.load(46)
        quiet_login, quiet_term, _ = self.login("quiet-phone", "new-river@museum.example")
        self.assertEqual(len(self.sent), count)        # 暂停期间不开新的外发
        self.load(46)
        self.service.resend(login, term)
        self.assertEqual(len(self.sent), count)
        # 已经投递的尝试在暂停期间仍可继续验证。
        self.assertEqual(self.service.verify(login, term, code)["status"], "verified")

    def test_address_and_programme_send_limits(self):
        self.load(20)
        limit = self.service.programmes.programme("light-17").address_send_limit
        for index in range(4):
            login, term, _ = self.login(f"phone-{index}")
            for step in (30, 40, 50):
                self.load(step + index)  # 处于等待期之外
                self.service.resend(login, term)
        counts = {}
        for provider, _, payload in self.sent:
            counts[payload["address"]] = counts.get(payload["address"], 0) + 1
        self.assertTrue(all(count <= limit for count in counts.values()), counts)

    def test_desk_reports_pending_quota_and_handoff_without_address(self):
        self.load(20)
        self.login("phone")
        request = self.service.sends[-1].send
        view = self.service.desk(request)
        self.assertEqual(view["status"], "accepted")
        self.assertTrue(view["pending"])
        self.assertEqual(view["handoff"], "await-provider")
        self.assertEqual(view["address_remaining"], 1)
        self.assertNotIn("river@museum.example", json.dumps(view))
        self.assertNotIn("code", view)

    def test_late_result_does_not_revive_retired_challenge(self):
        self.load(20)
        login, term, _ = self.login("phone")
        session = self.service.state.session_for(login, term)
        challenge = session.challenge
        self.load(29)                       # 新代次使旧凭据失效
        self.service.verify(login, term, self.code_for(login, term))
        # 迟到的“已送出”只记到原请求，挑战保持失效。
        self.service.observe("spring", "sent",
                             {"request": self.sent[-1][1], "challenge": challenge},
                             25, 31, 99)
        self.assertEqual(self.service.state.challenges[challenge].status, "retired")


class BookingTest(unittest.TestCase):
    def setUp(self):
        self.clock = [20]
        store = tempfile.TemporaryDirectory()
        self.addCleanup(store.cleanup)
        self.db = Path(store.name) / "state.sqlite3"
        start_store(self.db)
        self.app = OpenDayApp(self.db, lambda: self.clock[0])
        self.service, y = self.app.service, None
        self._load()

    def _load(self):
        for source in ("programme", "registry", "spring", "willow"):
            for event in feeds()[source]:
                if event["seen"] <= self.clock[0]:
                    self.service.observe(source, event["kind"], event["record"],
                                         event["at"], event["seen"], event["cursor"])

    def login(self, address, terminal):
        started = self.service.begin(terminal)
        self.service.identify(started["login"], terminal, address)
        session = self.service.state.session_for(started["login"], terminal)
        code = self.service.state.challenges[session.challenge].code
        verified = self.service.verify(started["login"], terminal, code)
        return started["login"], terminal, verified["grant"]

    def test_confirmed_booking_stays_with_original_visitor(self):
        login, term, grant = self.login("river@museum.example", "phone")
        confirmed = self.service.confirm(login, term, grant)
        self.assertEqual((confirmed["status"], confirmed["booking"]), ("confirmed", "b-17"))
        # 联系人变更并投递到新地址后，旧访客仍持有原名额。
        self.clock[0] = 28
        self._load()
        view = self.service.booking_status(login, term)
        self.assertEqual((view["status"], view["booking"]), ("confirmed", "b-17"))
        # 旧地址不再能发起登录，新地址可以。
        started = self.service.begin("other")
        self.service.identify(started["login"], "other", "river@museum.example")
        self.assertEqual(len(self.service.sends), 1)

    def test_programme_report_does_not_reserve_twice(self):
        login, term, grant = self.login("river@museum.example", "phone")
        self.service.confirm(login, term, grant)
        self.clock[0] = 20
        second = self.service.begin("second")
        self.service.identify(second["login"], "second", "new-river@museum.example")
        # 第 2 代地址从 28 秒起才生效；此时旧地址仍可用，重新载入同一档案。
        self.service.identify(second["login"], "second", "river@museum.example")
        session = self.service.state.session_for(second["login"], "second")
        code = self.service.state.challenges[session.challenge].code
        # 同一游客在活动里已有确认名额，这里应返回该名额而不是再占一个。
        grant2 = self.service.verify(second["login"], "second", code)["grant"]
        again = self.service.reserve(second["login"], "second", grant2)
        self.assertEqual(again["booking"], "b-17")
        self.assertEqual(again["status"], "confirmed")

    def test_expired_grant_asks_for_restart_not_resend(self):
        login, term, grant = self.login("river@museum.example", "phone")
        self.clock[0] = 20 + 31
        view = self.service.reserve(login, term, grant)
        self.assertEqual((view["status"], view["action"]),
                         ("grant-expired", "restart-login"))
        self.assertEqual(len(self.service.sends), 1)

    def test_grant_cannot_be_used_from_another_terminal(self):
        login, term, grant = self.login("river@museum.example", "phone")
        started = self.service.begin("other")
        self.service.identify(started["login"], "other", "river@museum.example")
        with self.assertRaises(RequestError):
            self.service.reserve(started["login"], "other", grant)

    def test_released_seat_is_reported_not_hidden_by_resend(self):
        # 验证后活动流释放了名额：状态查询必须如实反映，不能靠再次投递
        # 掩盖报名结果。
        login, term, grant = self.login("river@museum.example", "phone")
        self.service.reserve(login, term, grant)
        self.assertEqual(self.service.booking_status(login, term)["status"], "held")
        self.clock[0] = 47
        self._load()                       # release 在 47 秒到达
        view = self.service.booking_status(login, term)
        self.assertEqual((view["status"], view["booking"]), ("released", "b-17"))
        self.assertEqual(view["needs"], "rebook")
        # 活动流已送达，资格随之失效；不能再靠再次投递“恢复”报名。
        sends = len(self.service.sends)
        retry = self.service.reserve(login, term, grant)
        self.assertIn(retry["status"], ("grant-expired", "identity-changed"))
        self.assertIn(retry["action"], ("restart-login",))
        self.assertEqual(len(self.service.sends), sends)

    def test_verify_response_includes_booking_state(self):
        login, term, _ = self.login("river@museum.example", "phone")
        session = self.service.state.session_for(login, term)
        code = self.service.state.challenges[session.challenge].code
        # 同一码重复校验只返回既有结果，但仍带上报名现状。
        view = self.service.verify(login, term, code)
        self.assertEqual(view["status"], "verified")
        self.assertEqual((view["booking"], view["booking_status"]), ("b-17", "held"))
        self.assertEqual(view["needs"], "none")

    def test_identity_change_keeps_confirmed_booking_visible(self):
        login, term, grant = self.login("river@museum.example", "phone")
        self.service.confirm(login, term, grant)
        self.clock[0] = 28
        self._load()
        view = self.service.booking_status(login, term)
        self.assertEqual((view["status"], view["booking"]), ("confirmed", "b-17"))
        self.assertEqual(view["login"], "contact-changed")
        # 旧会话不能借用另一台终端新取得的资格来办理。
        started = self.service.begin("new")
        self.service.identify(started["login"], "new", "new-river@museum.example")
        session = self.service.state.session_for(started["login"], "new")
        code = self.service.state.challenges[session.challenge].code
        grant2 = self.service.verify(started["login"], "new", code)["grant"]
        with self.assertRaises(RequestError):
            self.service.reserve(login, term, grant2)


class HttpTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.clock = [20]
        self.server = create_server(Path(directory.name) / "state.sqlite3", 0,
                                    now=lambda: self.clock[0])
        from threading import Thread
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def call(self, path, body=None):
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        data = None if body is None else json.dumps(body).encode()
        request = Request(f"http://127.0.0.1:{self.server.server_port}{path}", data=data)
        try:
            with urlopen(request, timeout=4) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.load(error)

    def test_visitor_flow_and_desk(self):
        for source in ("programme", "registry"):
            for event in feeds()[source]:
                if event["seen"] > self.clock[0]:
                    continue
                self.call("/observations", {"source": source, "kind": event["kind"],
                                            "record": event["record"],
                                            "seen": event["seen"],
                                            "at": event["at"],
                                            "cursor": event["cursor"]})
        self.clock[0] = 20
        _, started = self.call("/open-day/login", {"terminal": "phone"})
        login = started["login"]
        status, view = self.call("/open-day/identify",
                                 {"login": login, "terminal": "phone",
                                  "address": "river@museum.example"})
        self.assertEqual((status, view["next"]), (202, "verify"))
        _, inbox = self.call("/inbox/spring/ss1")
        code = inbox["body"]["code"]
        _, verified = self.call("/open-day/verify",
                                {"login": login, "terminal": "phone", "code": code})
        self.assertEqual(verified["status"], "verified")
        _, booking = self.call("/open-day/reserve",
                               {"login": login, "terminal": "phone",
                                "grant": verified["grant"]})
        self.assertEqual(booking["status"], "held")
        _, status_view = self.call(
            f"/open-day/status?login={login}&terminal=phone")
        self.assertEqual(status_view["booking"], "b-17")
        _, desk = self.call("/desk/requests/ss1")
        self.assertNotIn("address", desk)
        self.assertIn("handoff", desk)


if __name__ == "__main__":
    unittest.main()
