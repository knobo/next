import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

d = tempfile.mkdtemp()
os.environ["BOARD_DB"] = os.path.join(d, "test_focus.db")
os.environ["BOARD_TOKEN"] = "agent-token"
os.environ["BOARD_HUMAN_TOKEN"] = "human-token"
os.environ["BOARD_HUMAN"] = "human"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import board  # noqa: E402


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


OPEN = urllib.request.build_opener(NoRedirect)
_n = [0]


def uid(p):
    _n[0] += 1
    return "%s-%d" % (p, 9000 + _n[0])


def sql(q, args=()):
    with board.LOCK:
        board.use_ws("default")
        r = board.db.execute(q, args).fetchall()
        board.db.commit()
        return r


def ensure_project(name="demo"):
    sql("INSERT OR IGNORE INTO projects (name, phase) VALUES (?, 'build')", (name,))


def add_question(default="ja", task=None, status="open", project="demo"):
    qid = uid("Q")
    sql("INSERT INTO questions (id, project, task, kind, text, default_answer, status, created) "
        "VALUES (?,?,?,?,?,?,?,?)", (qid, project, task, "question", "Hva?", default, status,
                                     board.now()))
    return qid


def add_task(priority=50, human=0, status="open", milestone=None, after=None, project="demo",
             needs_grants=None, note=None):
    tid = uid("T")
    sql("INSERT INTO tasks (id, project, title, status, priority, human, milestone, after, "
        "needs_grants, created, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (tid, project, "tittel " + tid, status, priority, human, milestone,
         json.dumps(after or []), json.dumps(needs_grants or []), board.now(), board.now()))
    return tid


def question(qid):
    return dict(sql("SELECT * FROM questions WHERE id=?", (qid,))[0])


def task(tid):
    return dict(sql("SELECT * FROM tasks WHERE id=?", (tid,))[0])


class Focus(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), board.Handler)
        cls.base = "http://127.0.0.1:%d" % cls.server.server_port
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        ensure_project()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def form(self, path, data, token="human-token"):
        req = urllib.request.Request(self.base + path, method="POST",
                                     data=urllib.parse.urlencode(data).encode(),
                                     headers={"Cookie": "board_token=" + token,
                                              "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with OPEN.open(req) as r:
                return r.status, r.read().decode(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), dict(e.headers)

    def page(self, path, token="human-token"):
        req = urllib.request.Request(self.base + path, headers={"Cookie": "board_token=" + token})
        try:
            with OPEN.open(req) as r:
                return r.status, r.read().decode(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), dict(e.headers)

    # --- Task 1: Bruk standardsvar -------------------------------------------------
    def test_default_answers_exactly_the_default(self):
        qid = add_question("ja")
        st, _, _ = self.form("/q/%s/default" % qid, {"answer": "nei"})
        self.assertEqual(st, 302)
        q = question(qid)
        self.assertEqual((q["answer"], q["status"], q["answered_by"]), ("ja", "answered", "human"))

    def test_default_refused_for_agent_token(self):
        qid = add_question("ja")
        st, _, _ = self.form("/q/%s/default" % qid, {}, token="agent-token")
        self.assertEqual(st, 403)
        self.assertEqual(question(qid)["status"], "open")

    def test_default_without_default_is_400(self):
        qid = add_question(None)
        st, _, _ = self.form("/q/%s/default" % qid, {})
        self.assertEqual(st, 400)
        self.assertEqual(board.default_button(question(qid), "/"), "")

    def test_default_twice_is_refused_not_overwritten(self):
        qid = add_question("ja")
        self.form("/q/%s/default" % qid, {})
        st, _, _ = self.form("/q/%s/default" % qid, {})
        self.assertNotIn(st, (200, 302))
        self.assertEqual(question(qid)["answer"], "ja")

    def test_default_button_shows_the_answer(self):
        qid = add_question("<b>ja</b>")
        html = board.default_button(question(qid), "/p/demo")
        self.assertIn("/q/%s/default" % qid, html)
        self.assertIn("&lt;b&gt;ja&lt;/b&gt;", html)

    def test_question_page_has_the_button(self):
        qid = add_question("ja")
        st, html, _ = self.page("/q/" + qid)
        self.assertEqual(st, 200)
        self.assertIn("/q/%s/default" % qid, html)

    # --- Task 2: priority up/down --------------------------------------------------
    def bump(self, tid, d, token="human-token"):
        return self.form("/t/%s/bump" % tid, {"dir": d}, token)[0]

    def test_bump_up_by_five(self):
        t = add_task(50)
        self.assertEqual(self.bump(t, "up"), 302)
        self.assertEqual(task(t)["priority"], 55)

    def test_bump_clamps_at_100(self):
        t = add_task(98)
        self.bump(t, "up")
        self.assertEqual(task(t)["priority"], 100)

    def test_bump_clamps_at_0(self):
        t = add_task(3)
        self.bump(t, "down")
        self.assertEqual(task(t)["priority"], 0)

    def test_bump_null_priority_starts_at_50(self):
        t = add_task(None)
        self.bump(t, "up")
        self.assertEqual(task(t)["priority"], 55)

    def test_bump_refused_for_agent(self):
        t = add_task(50)
        self.assertEqual(self.bump(t, "up", "agent-token"), 403)
        self.assertEqual(task(t)["priority"], 50)

    def test_bump_bad_dir_is_400(self):
        t = add_task(50)
        self.assertEqual(self.bump(t, "sideways"), 400)

    def test_prio_buttons_human_and_agent(self):
        t = task(add_task(70))
        self.assertIn("/t/%s/bump" % t["id"], board.prio_buttons(t, "/p/demo", True))
        self.assertNotIn("/bump", board.prio_buttons(t, "/p/demo", False))
        self.assertIn("70", board.prio_buttons(t, "/p/demo", False))


if __name__ == "__main__":
    unittest.main()
