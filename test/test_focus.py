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

    # --- Task 3: focus_data ----------------------------------------------------------
    def fd(self, project, milestone=None):
        with board.LOCK:
            board.use_ws("default")
            return board.focus_data(project, milestone)

    def proj(self):
        name = uid("p")
        ensure_project(name)
        return name

    def add_agent(self, project, task_id=None):
        aid = uid("claude-code@h")
        sql("INSERT INTO agents (id, harness, host, current_project, last_seen, status, "
            "registered, current_task) VALUES (?,?,?,?,?,?,?,?)",
            (aid, "claude-code", "h", project, board.now(), "alive", board.now(), task_id))
        return aid

    def kinds(self, data):
        return {(b["kind"], b["id"]) for b in data["blockers"]}

    def test_question_on_held_task_blocks(self):
        p = self.proj()
        t = add_task(project=p, status="claimed")
        qid = add_question(task=t, project=p)
        self.assertIn(("question", qid), self.kinds(self.fd(p)))

    def test_missing_grant_blocks(self):
        p = self.proj()
        t = add_task(project=p, status="claimed", needs_grants=["merge"])
        aid = self.add_agent(p, t)
        g = [b for b in self.fd(p)["blockers"] if b["kind"] == "grant"]
        self.assertEqual([(b["agent"], b["grant"]) for b in g], [(aid, "merge")])

    def test_open_task_no_agent_can_take_blocks_on_grant(self):
        p = self.proj()
        t = add_task(project=p, status="open", needs_grants=["merge"])
        aid = self.add_agent(p, None)
        g = [b for b in self.fd(p)["blockers"] if b["kind"] == "grant"]
        self.assertEqual([(b["id"], b["agent"], b["grant"]) for b in g], [(t, aid, "merge")])

    def test_open_task_some_agent_can_take_is_not_a_blocker(self):
        p = self.proj()
        add_task(project=p, status="open", needs_grants=["merge"])
        aid = self.add_agent(p, None)
        sql("INSERT INTO grants (agent, project, grant_name) VALUES (?,?,?)", (aid, p, "merge"))
        self.assertEqual([b for b in self.fd(p)["blockers"] if b["kind"] == "grant"], [])

    def test_human_task_others_wait_on_blocks_with_count(self):
        p = self.proj()
        h = add_task(project=p, human=1)
        add_task(project=p, after=[h])
        add_task(project=p, after=[h])
        b = [b for b in self.fd(p)["blockers"] if b["id"] == h]
        self.assertEqual((b[0]["kind"], b[0]["unblocks"]), ("human_task", 2))

    def test_blocked_needs_human_blocks(self):
        p = self.proj()
        t = add_task(project=p, status="blocked")
        with board.LOCK:
            board.ev(p, "task/" + t, "task.blocked", "x", note="needs human: rotate key")
            board.db.commit()
        self.assertIn(("needs_human", t), self.kinds(self.fd(p)))

    def test_question_without_task_is_a_decision(self):
        p = self.proj()
        qid = add_question(project=p)
        d = self.fd(p)
        self.assertEqual([q["id"] for q in d["decisions"]], [qid])
        self.assertEqual(d["blockers"], [])

    def test_defaulted_question_is_a_decision(self):
        p = self.proj()
        qid = add_question(project=p, status="defaulted")
        self.assertEqual([q["id"] for q in self.fd(p)["decisions"]], [qid])

    def test_human_task_nobody_waits_on_is_a_task(self):
        p = self.proj()
        lo = add_task(project=p, human=1, priority=10)
        hi = add_task(project=p, human=1, priority=90)
        self.assertEqual([t["id"] for t in self.fd(p)["tasks"]], [hi, lo])

    def test_milestone_filter_and_none_sentinel(self):
        p = self.proj()
        a = add_task(project=p, human=1, milestone="kh")
        b = add_task(project=p, human=1)
        self.assertEqual([t["id"] for t in self.fd(p, "kh")["tasks"]], [a])
        self.assertEqual([t["id"] for t in self.fd(p, "-")["tasks"]], [b])

    def test_unknown_milestone_gives_empty_sections(self):
        p = self.proj()
        add_task(project=p, human=1, milestone="kh")
        d = self.fd(p, "finnes-ikke")
        self.assertEqual((d["blockers"], d["decisions"], d["tasks"]), ([], [], []))

    def test_open_decisions_count_per_milestone(self):
        p = self.proj()
        t = add_task(project=p, milestone="kh")
        add_question(task=t, project=p)
        ms = {m["name"]: m["open_decisions"] for m in self.fd(p)["milestones"]}
        self.assertEqual(ms, {"kh": 1})

    def test_agents_listed_with_task(self):
        p = self.proj()
        t = add_task(project=p, status="claimed")
        aid = self.add_agent(p, t)
        a = self.fd(p)["agents"]
        self.assertEqual([(x["id"], x["task"]) for x in a], [(aid, t)])

    # --- Task 4: /p/<project> ---------------------------------------------------------
    def test_focus_page_sections_in_order(self):
        p = self.proj()
        t = add_task(project=p, status="claimed")
        add_question(task=t, project=p)
        add_task(project=p, human=1)
        st, html, _ = self.page("/p/" + p)
        self.assertEqual(st, 200)
        pos = [html.find("id='%s'" % i) for i in ("blockers", "agents", "work", "milestones")]
        self.assertTrue(all(x > 0 for x in pos), pos)
        self.assertEqual(pos, sorted(pos))

    def test_focus_page_agent_token_has_no_forms(self):
        p = self.proj()
        add_question(project=p)
        add_task(project=p, human=1)
        st, html, _ = self.page("/p/" + p, token="agent-token")
        self.assertEqual(st, 200)
        self.assertNotIn("/default'", html)
        self.assertNotIn("/bump'", html)

    def test_focus_unknown_project_404(self):
        st, _, _ = self.page("/p/finnes-ikke-" + uid("x"))
        self.assertEqual(st, 404)

    def test_focus_milestone_param_escaped(self):
        p = self.proj()
        st, html, _ = self.page("/p/%s?m=%s" % (p, urllib.parse.quote("<b>x</b>")))
        self.assertEqual(st, 200)
        self.assertNotIn("<b>x</b>", html)

    def test_focus_has_layout_toggle_and_theme_script(self):
        p = self.proj()
        st, html, hdr = self.page("/p/" + p)
        self.assertIn("data-lay-set='a'", html)
        self.assertIn("data-lay-set='b'", html)
        self.assertIn(board.THEME_SHA, hdr.get("Content-Security-Policy", ""))
        self.assertIn("board:layout", board.THEME_JS)

    def test_status_links_projects_to_focus(self):
        p = self.proj()
        add_task(project=p)
        st, html, _ = self.page("/status")
        self.assertIn("href='/p/%s'" % p, html)

    def test_clip_cuts_at_a_word(self):
        self.assertEqual(board.clip("en to tre fire", 9), "en to \u2026")
        self.assertEqual(board.clip("kort", 9), "kort")

    # --- Task 5: mermaid ------------------------------------------------------------
    def test_mermaid_fence_renders_pre(self):
        h = board.md("```mermaid\nflowchart LR\nA-->B\n```")
        self.assertIn("<pre class='mermaid'>", h)
        self.assertIn("A--&gt;B", h)

    def test_mermaid_source_is_escaped(self):
        h = board.md("```mermaid\nA[<script>alert(1)</script>]\n```")
        self.assertIn("&lt;script&gt;", h)
        self.assertNotIn("<script>alert", h)

    def test_page_with_mermaid_loads_script(self):
        self.assertIn("/static/mermaid.min.js", board.page("x", board.md("```mermaid\nA-->B\n```")))
        self.assertNotIn("/static/mermaid.min.js", board.page("x", "plain"))

    def test_mermaid_url_changes_with_the_file(self):
        # The file is cached for a year, so a new mermaid must get a new URL.
        import hashlib
        try:
            want = hashlib.sha256(open(board.MERMAID_PATH, "rb").read()).hexdigest()[:12]
        except OSError:
            want = "none"
        self.assertIn("/static/mermaid.min.js?v=" + want,
                      board.page("x", board.md("```mermaid\nA-->B\n```")))

    def test_static_mermaid_404_when_missing(self):
        old = board.MERMAID_PATH
        board.MERMAID_PATH = "/nonexistent/mermaid.min.js"
        try:
            self.assertEqual(self.page("/static/mermaid.min.js")[0], 404)
        finally:
            board.MERMAID_PATH = old

    def test_static_mermaid_served_when_present(self):
        f = os.path.join(d, "m.js")
        open(f, "w").write("window.mermaid=1;")
        old = board.MERMAID_PATH
        board.MERMAID_PATH = f
        try:
            st, body, hdr = self.page("/static/mermaid.min.js")
            self.assertEqual((st, body), (200, "window.mermaid=1;"))
            self.assertIn("javascript", hdr.get("Content-Type", ""))
        finally:
            board.MERMAID_PATH = old

    def test_csp_has_self_script(self):
        hdr = self.page("/p/demo")[2]
        csp = hdr.get("Content-Security-Policy", "")
        self.assertIn("'self'; form-action", csp)
        self.assertIn(board.MERMAID_SHA, csp)

    # --- final review fixes ---------------------------------------------------------
    def init_script(self, url, want):
        import re, subprocess, yaml
        docs = list(yaml.safe_load_all(open(os.path.join(os.path.dirname(board.__file__),
                                                         "k8s", "board.yaml"))))
        dep = next(x for x in docs if x and x.get("kind") == "Deployment")
        code = dep["spec"]["template"]["spec"]["initContainers"][0]["command"][2]
        out = tempfile.mkdtemp()
        code = re.sub(r'url = ".*"', 'url = "%s"' % url, code)
        code = re.sub(r'want = ".*"', 'want = "%s"' % want, code).replace("/static/", out + "/")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=30)
        return r.returncode, os.path.exists(os.path.join(out, "mermaid.min.js"))

    def test_init_unreachable_cdn_starts_without_mermaid(self):
        self.assertEqual(self.init_script("http://127.0.0.1:1/x.js", "0" * 64), (0, False))

    def test_init_hash_mismatch_fails(self):
        st, _, _ = self.page("/healthz")
        rc, made = self.init_script(self.base + "/healthz", "0" * 64)
        self.assertNotEqual(rc, 0)
        self.assertFalse(made)

    def test_focus_page_links_to_all_projects(self):
        p = self.proj()
        html = self.page("/p/" + p)[1]
        self.assertIn("<a class='%s' href='/status'>alle prosjekter</a>" % board.LINK, html)


if __name__ == "__main__":
    unittest.main()
