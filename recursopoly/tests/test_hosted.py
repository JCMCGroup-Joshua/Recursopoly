"""Running inside another website: who gets in, and what each host may see."""

import importlib.util
import os
import sys
import tempfile
import unittest
from unittest import mock

from flask import session
from itsdangerous import URLSafeTimedSerializer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from hosted import KEY_HEADER, Host  # noqa: E402

KEY = "k" * 40
DATA = tempfile.TemporaryDirectory()
SETTINGS = {"RECURSOPOLY_LINK_KEY": KEY, "RECURSOPOLY_DATA": DATA.name, "RECURSOPOLY_HTTP": "1",
            "RECURSOPOLY_JOIN_AT": "example.test/join"}
with mock.patch.dict(os.environ, SETTINGS):
    # A second copy of the app, so the ordinary one is left alone.
    spec = importlib.util.spec_from_file_location("app_hosted", os.path.join(ROOT, "app.py"))
    web = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(web)

HOSTS = {}  # id -> rule set ids, or None for all; the website keeps these


def _host():
    held = session.get("host")
    return Host(HOSTS[held["id"]]) if held and held["id"] in HOSTS else None


web.HOSTED.host = _host
web.app.config["SESSION_COOKIE_PATH"] = "/"  # the test browser has no website in front
serial = iter(range(10 ** 6))


def make_pass(key=KEY, **who):
    return URLSafeTimedSerializer(key, salt="table-pass").dumps({"n": next(serial), **who})


class HostedTests(unittest.TestCase):
    def setUp(self):
        HOSTS.clear()
        HOSTS.update(all=None, some=["classic", "recursopoly"])
        web.games.clear()
        self.addCleanup(web.games.clear)

    def browser(self, **who):
        client = web.app.test_client()
        if who:
            reply = client.get("/enter?pass=" + make_pass(**who))
            self.assertEqual(reply.status_code, 302, reply.data)
        return client

    def host(self, id="all"):
        return self.browser(**{"as": "host"}, id=id, stamp="1")

    def player(self, code, name="Bob"):
        return self.browser(**{"as": "player"}, code=code, name=name)

    def socket(self, client):
        sock = web.socketio.test_client(web.app, flask_test_client=client)
        self.addCleanup(lambda: sock.is_connected() and sock.disconnect())
        return sock

    @staticmethod
    def events(sock):
        return {e["name"]: e["args"][0] if e["args"] else None for e in sock.get_received()}

    def create(self, ruleset="classic", id="all"):
        sock = self.socket(self.host(id))
        sock.emit("create_game", {"name": "Alice", "ruleset": ruleset})
        return sock, self.events(sock)

    # -- the front door

    def test_nothing_is_found_without_a_pass(self):
        anyone = self.browser()
        for path in ("/", "/settings", "/leaderboard", "/history", "/lobby/123456", "/static/js/recursopoly.js",
                     "/socket.io/?EIO=4&transport=polling", "/inside/game/123456", "/left", "/enter?pass=nonsense"):
            reply = anyone.get(path)
            self.assertEqual((reply.status_code, reply.data, reply.mimetype), (404, b"Not Found", "text/plain"), path)
        self.assertEqual(anyone.post("/settings/unlock", json={}).status_code, 404)

    def test_a_pass_must_be_ours_and_works_once(self):
        anyone = self.browser()
        forged = make_pass(key="x" * 40, **{"as": "host"}, id="all", stamp="1")
        self.assertEqual(anyone.get("/enter?pass=" + forged).status_code, 404)
        good = make_pass(**{"as": "host"}, id="all", stamp="1")
        self.assertEqual(anyone.get("/enter?pass=" + good).status_code, 302)
        self.assertEqual(self.browser().get("/enter?pass=" + good).status_code, 404)

    def test_the_website_can_ask_about_codes_only_with_the_key(self):
        _, events = self.create()
        code = events["joined"]["join_code"]
        self.assertRegex(code, r"^[1-9]\d{5}$")
        ask = lambda c: self.browser().get(f"/inside/game/{c}", headers={KEY_HEADER: KEY}).get_json()
        self.assertEqual((ask(code), ask("000000")), ({"open": True}, {"open": False}))
        web.games[code].players[0].connected = False
        web.games[code].players[0].disconnected_since = 1
        self.assertEqual(ask(code), {"open": False})

    # -- players

    def test_a_player_gets_only_their_game(self):
        _, events = self.create()
        code = events["joined"]["join_code"]
        _, other = self.create()
        bob = self.player(code)
        self.assertEqual(bob.get("/lobby/" + code).status_code, 200)
        self.assertNotIn(b"save-ruleset-form", bob.get("/lobby/" + code).data)
        for path in ("/settings", "/leaderboard", "/history", "/watch/" + code, "/api/game/" + code,
                     "/lobby/" + other["joined"]["join_code"]):
            self.assertEqual(bob.get(path).status_code, 404, path)
        self.assertIn("/left", bob.get("/").location)
        self.assertEqual(bob.post("/settings/unlock", json={}).get_json()["ok"], False)
        sock = self.socket(bob)
        for event, data in (("create_game", {"name": "Bob"}), ("spectate", {"code": code}),
                            ("join_game", {"code": other["joined"]["join_code"], "name": "Bob"})):
            sock.emit(event, data)
            self.assertEqual(list(self.events(sock)), ["error_message"], event)
        sock.emit("join_game", {"code": code, "name": "Bob"})
        self.assertIn("joined", self.events(sock))
        sock.emit("save_ruleset", {"id": "mine", "name": "Mine"})
        self.assertEqual(self.events(sock)["error_message"]["code"], "not_host")

    # -- each password's rule sets

    def test_a_password_only_opens_its_rule_sets(self):
        page = self.host("some").get("/").data
        self.assertIn(b"Classic", page)
        self.assertNotIn(b"AMST", page)
        self.assertIn(b"AMST", self.host("all").get("/").data)
        _, events = self.create("amst", id="some")
        self.assertEqual(events["error_message"]["code"], "bad_ruleset")
        _, events = self.create("amst", id="all")
        code = events["joined"]["join_code"]
        some = self.host("some")
        self.assertNotIn(code.encode(), some.get("/").data)
        for path in ("/lobby/", "/watch/", "/api/game/"):
            self.assertEqual(some.get(path + code).status_code, 404)
        sock = self.socket(some)
        sock.emit("join_game", {"code": code, "name": "Eve"})
        self.assertEqual(self.events(sock)["error_message"]["code"], "bad_code")

    def test_saving_needs_no_password_but_keeps_to_the_rule_sets(self):
        some, everything = self.host("some"), self.host("all")
        seen = some.post("/settings/unlock", json={}).get_json()
        self.assertEqual({r["id"] for r in seen["rulesets"]}, {"classic", "recursopoly"})
        self.assertEqual((seen["server_fields"], seen["server_values"]), ([], {}))
        save = lambda who, **d: who.post("/settings/ruleset", json={"name": "N", "values": {}, **d}).get_json()
        self.assertTrue(save(some, id="house", source="classic")["ok"])
        self.assertIn("house", web.RULESETS)
        self.assertTrue(os.path.exists(os.path.join(DATA.name, "rulesets", "house.json")))
        self.assertFalse(os.path.exists(os.path.join(ROOT, "rulesets", "house.json")))
        self.assertIn(b'value="house"', some.get("/").data)
        # A copy of a hidden one is hidden too, still needs the host's yes, and can't replace an open one.
        self.assertTrue(save(everything, id="late", source="amst")["ok"])
        self.assertTrue(web.RULESETS["late"].host_approval)
        self.assertNotIn(b'value="late"', some.get("/").data)
        for wrong in ({"id": "x", "source": "amst"}, {"id": "late", "source": "classic"}):
            self.assertFalse(save(some, **wrong)["ok"])
        self.assertFalse(save(everything, id="classic", source="amst")["ok"])
        self.assertFalse(some.post("/settings/server", json={"values": {"turn_timer_seconds": 9}}).get_json()["ok"])
        self.assertTrue(everything.post("/settings/server", json={"values": {"turn_timer_seconds": 9}}).get_json()["ok"])
        self.assertFalse(everything.post("/settings/server", json={"values": {"host": "0.0.0.0"}}).get_json()["ok"])

    def test_history_leaves_out_hidden_games(self):
        for ruleset in ("classic", "amst"):
            sock, events = self.create(ruleset)
            code = events["joined"]["join_code"]
            web.games[code].add_player("Zed" if ruleset == "amst" else "Yan")
            sock.emit("start_game")
            sock.emit("end_game")
        everything, some = (self.host(i).get("/history").data for i in ("all", "some"))
        self.assertTrue(b"Zed" in everything and b"Yan" in everything)
        self.assertTrue(b"Zed" not in some and b"Yan" in some)
        self.assertEqual(self.host("some").get("/history/" + code).status_code, 302)
        self.assertNotIn(b"Zed", self.host("some").get("/leaderboard").data)

    def test_clearing_the_history_keeps_games_being_played(self):
        def play(name):
            sock, events = self.create()
            web.games[events["joined"]["join_code"]].add_player(name)
            sock.emit("start_game")
            return sock
        play("Quinn").emit("end_game")
        playing = play("Rosa")
        everything, some = self.host(), self.host("some")
        code = web.stats.games(web.score_logger.read_rows())[0]["join_code"]
        self.assertNotIn(b"Yes, clear", some.get("/history").data)
        for wrong in (some, self.player(code), self.browser()):
            self.assertEqual(wrong.post("/history/clear").status_code, 404)
        self.assertEqual(everything.get("/history/clear").status_code, 302)  # only looks for a game called CLEAR
        for page in ("/history", "/leaderboard"):
            html = everything.get(page).data
            self.assertTrue(b"Yes, clear" in html and b"Quinn" in html)
        self.assertEqual(everything.post("/history/clear").location, "/table/history?cleared=1")
        self.assertIn(b"have been cleared", everything.get("/history?cleared=1").data)
        for page in ("/history", "/leaderboard"):
            html = everything.get(page).data
            self.assertTrue(b"Quinn" not in html and b"Rosa" in html)
        playing.emit("end_game")
        self.assertIn(b"Alice", everything.get("/leaderboard").data)
        everything.post("/history/clear")
        for page in ("/history", "/leaderboard"):
            self.assertIn(b"No games have been played yet", everything.get(page).data)

    def test_a_changed_password_shuts_the_host_out(self):
        client = self.host()
        self.assertEqual(client.get("/settings").status_code, 200)
        HOSTS.clear()
        self.assertEqual(client.get("/settings").status_code, 404)
        self.assertIn("/left", client.get("/").location)

    def test_closing_ends_hosting(self):
        client = self.host()
        client.get("/close")
        self.assertEqual(client.get("/settings").status_code, 404)

    # -- the host lets each player in

    def ask_to_join(self):
        host, events = self.create("amst")
        code = events["joined"]["join_code"]
        bob = self.socket(self.player(code))
        bob.emit("join_game", {"code": code, "name": "Bob"})
        return host, bob, code

    def test_host_lets_a_player_in(self):
        host, bob, code = self.ask_to_join()
        got = self.events(bob)
        self.assertEqual(list(got), ["waiting"])  # nothing about the game itself
        self.assertEqual(len(web.games[code].players), 1)
        person = self.events(host)["waiting_list"][0]
        self.assertEqual(person["name"], "Bob")
        host.emit("let_in", {"id": person["id"], "yes": True})
        self.assertEqual(self.events(host)["waiting_list"], [])
        ticket = self.events(bob)["let_in"]["ticket"]
        bob.emit("join_game", {"code": code, "name": "Mallory", "ticket": ticket})  # for Bob only
        self.assertEqual(list(self.events(bob)), ["waiting"])
        bob.emit("join_game", {"code": code, "name": "Bob", "ticket": ticket})
        token = self.events(bob)["joined"]["token"]
        # Bob's page changes reclaim the seat, but nobody else can take it while Bob is away.
        bob.disconnect()
        eve = self.socket(self.player(code, "Bob"))
        eve.emit("rejoin", {"code": code, "name": "Bob"})
        self.assertEqual(list(self.events(eve)), ["error_message"])
        eve.emit("join_game", {"code": code, "name": "Bob"})
        self.assertEqual(list(self.events(eve)), ["waiting"])
        back = self.socket(self.player(code, "Bob"))
        back.emit("rejoin", {"code": code, "name": "Bob", "token": token})
        self.assertIn("joined", self.events(back))

    def test_host_says_no(self):
        host, bob, code = self.ask_to_join()
        self.events(bob)
        person = self.events(host)["waiting_list"][0]
        bob.emit("let_in", {"id": person["id"], "yes": True})
        self.assertEqual(list(self.events(bob)), ["error_message"])
        host.emit("let_in", {"id": person["id"], "yes": False})
        self.assertIsNone(self.events(bob)["let_in"]["ticket"])
        self.assertEqual(len(web.games[code].players), 1)

    def test_someone_who_gives_up_leaves_the_list(self):
        host, bob, _ = self.ask_to_join()
        self.events(host)
        bob.disconnect()
        self.assertEqual(self.events(host)["waiting_list"], [])

    def test_ordinary_rule_sets_let_anyone_with_the_code_in(self):
        _, events = self.create("recursopoly")
        code = events["joined"]["join_code"]
        bob = self.socket(self.player(code))
        bob.emit("join_game", {"code": code, "name": "Bob"})
        self.assertIn("joined", self.events(bob))


if __name__ == "__main__":
    unittest.main()
