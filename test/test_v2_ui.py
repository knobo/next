import hashlib
import base64
import io
import json
import os
import re
import socket
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_tmp = tempfile.mkdtemp(prefix="board_v2_test_")
os.environ.setdefault("BOARD_DB", os.path.join(_tmp, "test_v2.db"))
os.environ.setdefault("BOARD_TOKEN", "agent-token")
os.environ.setdefault("BOARD_HUMAN_TOKEN", "human-token")
os.environ.setdefault("BOARD_HUMAN", "human")

import board  # noqa: E402

AGENT_TOK = board.TOKEN or "agent-token"
HUMAN_TOK = board.HUMAN_TOKEN or "human-token"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class TestV2ApiAndStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ui_dir = tempfile.mkdtemp(prefix="board_v2_ui_")
        os.makedirs(os.path.join(cls.ui_dir, "_app", "immutable"), exist_ok=True)
        cls.inline_js = "window.__v2_boot = 1;"
        cls.inline_sha = "'sha256-%s'" % base64.b64encode(
            hashlib.sha256(cls.inline_js.encode()).digest()
        ).decode()
        with open(os.path.join(cls.ui_dir, "index.html"), "w") as f:
            f.write(f"<!doctype html><html><body><div id='app'>v2</div><script>{cls.inline_js}</script></body></html>")
        with open(os.path.join(cls.ui_dir, "_app", "immutable", "entry.js"), "w") as f:
            f.write("export const ok = true;\n")

        cls._orig_ui_dir = getattr(board, "UI_DIR", None)
        board.UI_DIR = cls.ui_dir

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), board.Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

        # Seed sample project, agent, task, question
        cls.proj = "v2demo"
        cls._api("POST", "/api/v1/projects", {"project": cls.proj, "phase": "build", "goal": "Test v2"}, HUMAN_TOK)
        _, ag = cls._api("POST", "/api/v1/agents", {
            "harness": "claude-code", "host": "box", "project": cls.proj, "model": "claude-sonnet-4", "session": "s-v2"
        }, AGENT_TOK)
        cls.agent_id = ag["id"]
        _, t = cls._api("POST", "/api/v1/tasks", {
            "project": cls.proj, "title": "Deploy v2 control plane", "spec": "## Spec\n\nTest **markdown**",
            "needs_grants": ["deploy-prod"], "milestone": "m1", "priority": 60, "agent": cls.agent_id
        }, AGENT_TOK)
        cls.task_id = t["id"]
        _, q = cls._api("POST", "/api/v1/questions", {
            "project": cls.proj, "task": cls.task_id, "text": "Should we enable v2?",
            "options": ["Ja", "Nei"], "default_answer": "Ja", "cmds": ["echo hi"], "agent": cls.agent_id
        }, AGENT_TOK)
        cls.q_id = q["id"]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        if cls._orig_ui_dir is not None:
            board.UI_DIR = cls._orig_ui_dir

    @classmethod
    def _api(cls, method, path, data=None, token="human-token"):
        body = json.dumps(data).encode() if data is not None else None
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        req = urllib.request.Request(cls.base + path, data=body, headers=headers, method=method)
        try:
            with OPENER.open(req) as r:
                raw = r.read().decode()
                return r.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try:
                return e.code, json.loads(raw) if raw else {}
            except Exception:
                return e.code, {"raw": raw}

    def _raw(self, path, token="human-token", method="GET"):
        req = urllib.request.Request(
            self.base + path,
            headers={"Authorization": f"Bearer {token}"},
            method=method,
        )
        try:
            with OPENER.open(req) as r:
                return r.status, dict(r.headers), r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode("utf-8", errors="replace")

    def test_me_endpoint_human_and_agent(self):
        st, me = self._api("GET", "/api/v1/me", token=HUMAN_TOK)
        self.assertEqual(st, 200)
        self.assertTrue(me["human"])
        self.assertTrue(me["admin"])
        self.assertEqual(me["actor"], board.HUMAN)
        self.assertEqual(me["workspace"], "default")
        self.assertIn("default", me["workspaces"])
        self.assertIn(self.proj, me["projects"])

        st, ag_me = self._api("GET", "/api/v1/me", token=AGENT_TOK)
        self.assertEqual(st, 200)
        self.assertFalse(ag_me["human"])
        self.assertFalse(ag_me["admin"])
        self.assertEqual(ag_me["workspaces"], ["default"])

    def test_focus_api(self):
        st, data = self._api("GET", f"/api/v1/projects/{self.proj}/focus", token=HUMAN_TOK)
        self.assertEqual(st, 200)
        self.assertEqual(data["project"]["name"], self.proj)
        self.assertIn("blockers", data)
        self.assertIn("agents", data)
        self.assertIn("decisions", data)
        self.assertIn("tasks", data)
        self.assertIn("milestones", data)
        self.assertIn("deploy-prod", data.get("known_grants", []))
        kinds = {b["kind"] for b in data["blockers"]}
        self.assertIn("grant", kinds)

        st_ms, data_ms = self._api("GET", f"/api/v1/projects/{self.proj}/focus?m=m1", token=HUMAN_TOK)
        self.assertEqual(st_ms, 200)
        self.assertEqual(data_ms["project"]["name"], self.proj)

        st_404, _ = self._api("GET", "/api/v1/projects/does-not-exist/focus", token=HUMAN_TOK)
        self.assertEqual(st_404, 404)

    def test_question_detail_and_default_api(self):
        # Create a dedicated question for default-answer testing
        _, q2 = self._api("POST", "/api/v1/questions", {
            "project": self.proj, "task": self.task_id, "text": "Use default?",
            "options": ["Ja", "Nei"], "default_answer": "Ja", "cmds": ["ls -la"], "agent": self.agent_id
        }, AGENT_TOK)
        qid = q2["id"]

        st, detail = self._api("GET", f"/api/v1/questions/{qid}", token=AGENT_TOK)
        self.assertEqual(st, 200)
        self.assertEqual(detail["id"], qid)
        self.assertEqual(detail["default_answer"], "Ja")
        self.assertEqual(detail["options_list"], ["Ja", "Nei"])
        self.assertEqual(detail["cmds_list"], ["ls -la"])

        # Agent token cannot accept default
        st, err = self._api("POST", f"/api/v1/questions/{qid}/default", {}, token=AGENT_TOK)
        self.assertEqual(st, 403)
        self.assertTrue(err.get("needs_human_token"))

        # Human token can accept default
        st, res = self._api("POST", f"/api/v1/questions/{qid}/default", {}, token=HUMAN_TOK)
        self.assertEqual(st, 200)
        self.assertEqual(res["answer"], "Ja")

        # Answered question is still readable via GET /api/v1/questions/<id>
        st, detail2 = self._api("GET", f"/api/v1/questions/{qid}", token=HUMAN_TOK)
        self.assertEqual(st, 200)
        self.assertEqual(detail2["status"], "answered")
        self.assertEqual(detail2["answer"], "Ja")

        # 404 for unknown question
        st, _ = self._api("GET", "/api/v1/questions/Q-999999", token=HUMAN_TOK)
        self.assertEqual(st, 404)

    def test_task_bump_api(self):
        st, err = self._api("POST", f"/api/v1/tasks/{self.task_id}/bump", {"dir": "up"}, token=AGENT_TOK)
        self.assertEqual(st, 403)
        self.assertTrue(err.get("needs_human_token"))

        st, res = self._api("POST", f"/api/v1/tasks/{self.task_id}/bump", {"dir": "up"}, token=HUMAN_TOK)
        self.assertEqual(st, 200)
        self.assertEqual(res["priority"], 65)

    def test_v2_static_serving_spa_fallback_csp_and_traversal(self):
        # /v2 -> 302 /v2/
        st, hdrs, _ = self._raw("/v2", token=HUMAN_TOK)
        self.assertEqual(st, 302)
        self.assertEqual(hdrs.get("Location"), "/v2/")

        # /v2/ serves index.html with no-cache and dedicated v2 CSP
        st, hdrs, body = self._raw("/v2/", token=HUMAN_TOK)
        self.assertEqual(st, 200)
        self.assertIn("text/html", hdrs.get("Content-Type", ""))
        self.assertIn("no-cache", hdrs.get("Cache-Control", ""))
        self.assertIn("id='app'", body)
        csp = hdrs.get("Content-Security-Policy", "")
        self.assertIn("default-src 'self'", csp)
        self.assertIn("connect-src 'self'", csp)
        self.assertIn(self.inline_sha, csp)

        # SPA fallback on /v2/p/nextivo
        st, hdrs, body = self._raw("/v2/p/nextivo", token=HUMAN_TOK)
        self.assertEqual(st, 200)
        self.assertIn("id='app'", body)
        self.assertIn("no-cache", hdrs.get("Cache-Control", ""))

        # Immutable asset caching
        st, hdrs, body = self._raw("/v2/_app/immutable/entry.js", token=HUMAN_TOK)
        self.assertEqual(st, 200)
        self.assertIn("javascript", hdrs.get("Content-Type", ""))
        self.assertIn("immutable", hdrs.get("Cache-Control", ""))

        # Missing _app asset returns 404 (not index.html)
        st, _, _ = self._raw("/v2/_app/immutable/missing.js", token=HUMAN_TOK)
        self.assertEqual(st, 404)

        # Path traversal attempts refused
        for bad in ("/v2/../board.py", "/v2/%2e%2e/board.py", "/v2/..%5cboard.py"):
            st, _, body = self._raw(bad, token=HUMAN_TOK)
            self.assertIn(st, (400, 403, 404), f"expected refusal for {bad}, got {st}")
            self.assertNotIn("def open_db", body)

        # Legacy CSP unchanged
        st, hdrs, body = self._raw(f"/p/{self.proj}", token=HUMAN_TOK)
        self.assertEqual(st, 200)
        legacy_csp = hdrs.get("Content-Security-Policy", "")
        self.assertTrue(legacy_csp.startswith("default-src 'none'; style-src 'self' 'unsafe-inline';"))
        self.assertIn(f"href='/v2/p/{self.proj}'", body)

        st, hdrs, body = self._raw("/status", token=HUMAN_TOK)
        self.assertEqual(st, 200)
        self.assertIn("href='/v2/'", body)

    def test_v2_missing_ui_dir_and_symlink_escape(self):
        orig = board.UI_DIR
        try:
            # 1. Missing BOARD_UI_DIR -> 404
            board.UI_DIR = os.path.join(self.ui_dir, "does-not-exist")
            st, _, _ = self._raw("/v2/", token=HUMAN_TOK)
            self.assertEqual(st, 404)

            # 2. Symlink pointing outside BOARD_UI_DIR -> 403
            with tempfile.TemporaryDirectory(prefix="board_v2_sym_") as tmp_ui:
                with open(os.path.join(tmp_ui, "index.html"), "w") as f:
                    f.write("<!doctype html><html><body>ok</body></html>")
                os.symlink(os.path.join(ROOT, "board.py"), os.path.join(tmp_ui, "escape.py"))
                board.UI_DIR = tmp_ui
                st, _, body = self._raw("/v2/escape.py", token=HUMAN_TOK)
                self.assertEqual(st, 403)
                self.assertNotIn("def open_db", body)
        finally:
            board.UI_DIR = orig

    def test_null_json_body_hardening(self):
        def post_null(path, token):
            req = urllib.request.Request(
                self.base + path,
                data=b"null",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                method="POST",
            )
            try:
                with OPENER.open(req) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code

        self.assertEqual(post_null(f"/api/v1/questions/{self.q_id}/default", AGENT_TOK), 403)
        self.assertIn(post_null(f"/api/v1/questions/{self.q_id}/default", HUMAN_TOK), (400, 403))
        self.assertEqual(post_null(f"/api/v1/tasks/{self.task_id}/bump", AGENT_TOK), 403)
        self.assertIn(post_null(f"/api/v1/tasks/{self.task_id}/bump", HUMAN_TOK), (400, 403))

    def test_k8s_unpack_ui_initcontainer_script(self):
        yaml_path = os.path.join(ROOT, "k8s", "board.yaml")
        with open(yaml_path, "r", encoding="utf-8") as f:
            yaml_txt = f.read()

        m = re.search(
            r"- name:\s*unpack-ui\b[^\n]*\n(?:[ \t]+[^\n]*\n)*?[ \t]+-\s*\|\n((?:[ \t]+[^\n]*\n)+?)(?=[ \t]*securityContext:)",
            yaml_txt,
        )
        self.assertIsNotNone(m, "unpack-ui initContainer script not found in k8s/board.yaml")
        script = textwrap.dedent(m.group(1))
        self.assertIn('filter="data"', script)

        def run_unpack(src_path, dst_path):
            patched = script.replace('"/ui-bundle/ui.tar.gz"', repr(src_path)).replace(
                '"/static/v2"', repr(dst_path)
            )
            return subprocess.run(
                [sys.executable, "-c", patched],
                capture_output=True,
                text=True,
                timeout=20,
            )

        with tempfile.TemporaryDirectory(prefix="board_unpack_test_") as tmp:
            # 1. Missing ConfigMap bundle exits 0 gracefully
            missing_dst = os.path.join(tmp, "missing_dst")
            res = run_unpack(os.path.join(tmp, "absent.tar.gz"), missing_dst)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse(os.path.exists(missing_dst))

            # 2. Valid checked-in board-ui.tar.gz extracts cleanly
            tar_path = os.path.join(ROOT, "board-ui.tar.gz")
            self.assertTrue(os.path.isfile(tar_path), "board-ui.tar.gz missing from repo root")
            ok_dst = os.path.join(tmp, "ok_dst")
            res = run_unpack(tar_path, ok_dst)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue(os.path.isfile(os.path.join(ok_dst, "index.html")))

            # 3. Tar-slip (../evil.txt) is rejected
            slip_tar = os.path.join(tmp, "slip.tar.gz")
            with tarfile.open(slip_tar, "w:gz") as tf:
                ti = tarfile.TarInfo("../evil.txt")
                payload = b"pwned"
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
            slip_dst = os.path.join(tmp, "slip_dst")
            res = run_unpack(slip_tar, slip_dst)
            self.assertNotEqual(res.returncode, 0, "tar-slip archive should be rejected")
            self.assertFalse(os.path.exists(os.path.join(tmp, "evil.txt")))

            # 4. Symlink escape is rejected
            sym_tar = os.path.join(tmp, "sym.tar.gz")
            with tarfile.open(sym_tar, "w:gz") as tf:
                ti = tarfile.TarInfo("escape")
                ti.type = tarfile.SYMTYPE
                ti.linkname = "/etc/passwd"
                tf.addfile(ti)
            sym_dst = os.path.join(tmp, "sym_dst")
            res = run_unpack(sym_tar, sym_dst)
            self.assertNotEqual(res.returncode, 0, "symlink escape archive should be rejected")
            self.assertFalse(os.path.lexists(os.path.join(sym_dst, "escape")))


class TestV2PlaywrightE2E(unittest.TestCase):
    def test_v2_spa_e2e(self):
        pw_dir = os.path.join(ROOT, "ui", "node_modules")
        if not os.path.isdir(os.path.join(pw_dir, "playwright")):
            self.skipTest("playwright not installed in ui/node_modules")

        build_dir = os.path.join(ROOT, "web", "build")
        tmp_ui_ctx = None
        if not os.path.isfile(os.path.join(build_dir, "index.html")):
            tar_path = os.path.join(ROOT, "board-ui.tar.gz")
            self.assertTrue(
                os.path.isfile(tar_path),
                "neither web/build/index.html nor board-ui.tar.gz is present — run `cd web && ./build.sh`",
            )
            tmp_ui_ctx = tempfile.TemporaryDirectory(prefix="board_v2_unpack_")
            self.addCleanup(tmp_ui_ctx.cleanup)
            with tarfile.open(tar_path, "r:gz") as tf:
                tf.extractall(tmp_ui_ctx.name, filter="data")
            build_dir = tmp_ui_ctx.name
            self.assertTrue(os.path.isfile(os.path.join(build_dir, "index.html")))

        # Pick a free port and boot a clean board.py subprocess with BOARD_UI_DIR=web/build
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        d = tempfile.mkdtemp(prefix="board_v2_e2e_")
        policy_path = os.path.join(d, "policy.json")
        with open(policy_path, "w") as f:
            json.dump({
                "budget": {"*": {"ceilings": {"5h": 85, "7d": 70}}},
                "grants": {"demo": {"claude-code@*": ["merge"]}},
            }, f)

        env = os.environ.copy()
        env.update({
            "BOARD_DB": os.path.join(d, "e2e.db"),
            "BOARD_POLICY": policy_path,
            "BOARD_TOKEN": "e2e-agent",
            "BOARD_HUMAN_TOKEN": "e2e-human",
            "BOARD_HUMAN": "knut",
            "BOARD_PORT": str(port),
            "BOARD_UI_DIR": build_dir,
        })
        proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "board.py")],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        base = f"http://127.0.0.1:{port}"
        try:
            for _ in range(50):
                try:
                    with urllib.request.urlopen(f"{base}/healthz", timeout=1) as r:
                        if r.status == 200:
                            break
                except Exception:
                    time.sleep(0.1)
            else:
                out = proc.stdout.read().decode() if proc.stdout else ""
                self.fail(f"board.py failed to start:\n{out}")

            def api(method, path, payload=None, tok="e2e-agent"):
                req = urllib.request.Request(
                    base + path,
                    data=json.dumps(payload).encode() if payload is not None else None,
                    headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                    method=method,
                )
                with urllib.request.urlopen(req) as r:
                    return json.loads(r.read().decode())

            api("POST", "/api/v1/projects", {"project": "demo", "phase": "build", "goal": "Nextivo demo"}, "e2e-human")
            ag = api("POST", "/api/v1/agents", {
                "project": "demo", "harness": "codex", "host": "remote-1",
                "model": "gpt-5", "session": "e2e-sess"
            })
            aid = ag["id"]
            api("POST", f"/api/v1/agents/{aid}/heartbeat", {
                "ctx_pct": 35, "budget": [{"window": "5h", "used_pct": 42}, {"window": "7d", "used_pct": 28}]
            })
            t = api("POST", "/api/v1/tasks", {
                "project": "demo", "title": "Ship SvelteKit v2 UI",
                "spec": "## Details\n\nZero redirects on `deploy-prod`.",
                "priority": 75, "agent": aid
            })
            tid = t["id"]
            api("POST", f"/api/v1/tasks/{tid}/claim", {"agent": aid})
            api("POST", "/api/v1/tasks", {
                "project": "demo", "title": "Prod rollout task",
                "needs_grants": ["deploy-prod"], "priority": 80, "agent": aid
            })
            q = api("POST", "/api/v1/questions", {
                "project": "demo", "task": tid, "text": "Approve prod rollout?",
                "options": ["Ja, kjør på", "Vent"], "default_answer": "Ja, kjør på",
                "cmds": ["./k8s/deploy.sh"], "agent": aid
            })
            qid = q["id"]

            script = r"""
const [BASE, TOKEN, AID, TID, QID] = process.argv.slice(1);
const { chromium } = require('playwright');
(async () => {
  const browser = await chromium.launch();
  const context = await browser.newContext({
    viewport: { width: 1280, height: 900 },
    extraHTTPHeaders: { Authorization: 'Bearer ' + TOKEN }
  });
  const page = await context.newPage();
  const errors = [];
  page.on('console', m => {
    if (m.type() === 'error' && !/favicon/.test(m.text())) errors.push('console: ' + m.text());
  });
  page.on('pageerror', e => errors.push('pageerror: ' + e.message));

  let navCount = 0;
  page.on('framenavigated', f => { if (f === page.mainFrame()) navCount++; });

  let taskDetailGets = 0;
  let questionDetailGets = 0;
  page.on('request', req => {
    if (req.method() !== 'GET') return;
    let pathname = '';
    try { pathname = new URL(req.url()).pathname; } catch { return; }
    if (pathname === `/api/v1/tasks/${TID}`) taskDetailGets++;
    if (pathname === `/api/v1/questions/${QID}`) questionDetailGets++;
  });

  // 1. Load /v2/p/demo
  await page.goto(BASE + '/v2/p/demo', { waitUntil: 'networkidle' });
  await page.waitForSelector('[data-testid="project-header"]');
  const initialNavs = navCount;

  // 2. Click deploy-prod toggle on agent card — must NOT redirect or reload!
  const toggleSel = `[data-testid="grant-toggle-${AID}-deploy-prod"]`;
  await page.waitForSelector(toggleSel);
  await Promise.all([
    page.waitForResponse(r => r.url().includes('/grants') && r.request().method() === 'POST' && r.status() === 200),
    page.click(toggleSel)
  ]);
  await page.waitForFunction((sel) => {
    const el = document.querySelector(sel);
    return el && el.getAttribute('aria-pressed') === 'true';
  }, toggleSel);

  if (!page.url().endsWith('/v2/p/demo')) {
    throw new Error('URL redirected away from /v2/p/demo: ' + page.url());
  }
  if (navCount !== initialNavs) {
    throw new Error('Unexpected navigation on grant toggle: ' + navCount + ' vs ' + initialNavs);
  }

  // Verify grant persisted via API
  const grantsRes = await page.evaluate(async (aid) => {
    const r = await fetch(`/api/v1/agents/${encodeURIComponent(aid)}/grants?project=demo`);
    return r.json();
  }, AID);
  if (!grantsRes.grants.includes('deploy-prod')) {
    throw new Error('deploy-prod not persisted: ' + JSON.stringify(grantsRes));
  }

  // Revoke deploy-prod inline without redirect
  await Promise.all([
    page.waitForResponse(r => r.url().includes('/grants/revoke') && r.request().method() === 'POST' && r.status() === 200),
    page.click(toggleSel)
  ]);
  await page.waitForFunction((sel) => {
    const el = document.querySelector(sel);
    return el && el.getAttribute('aria-pressed') === 'false';
  }, toggleSel);
  if (navCount !== initialNavs) {
    throw new Error('Unexpected navigation on grant revoke');
  }

  // 3. Answer question inline with default button
  const defSel = `[data-testid="question-default-${QID}"]`;
  await page.waitForSelector(defSel);
  await Promise.all([
    page.waitForResponse(r => r.url().includes(`/questions/${QID}/default`) && r.status() === 200),
    page.click(defSel)
  ]);
  await page.waitForFunction((sel) => !document.querySelector(sel), defSel);

  // 4. Open task detail slide-over drawer — verify no infinite fetch loop and form state is preserved
  taskDetailGets = 0;
  await Promise.all([
    page.waitForResponse(r => r.url().includes(`/api/v1/tasks/${TID}`) && r.status() === 200),
    page.click(`[data-testid="open-task-${TID}"]`)
  ]);
  await page.waitForSelector('[data-testid="task-drawer"]');
  await page.waitForFunction(() => {
    const el = document.querySelector('[data-testid="task-drawer"]');
    return el && el.textContent && el.textContent.includes('Zero redirects on');
  });
  await page.waitForTimeout(800);
  if (taskDetailGets !== 1) {
    throw new Error(`Expected exactly 1 GET /api/v1/tasks/${TID}, got ${taskDetailGets}`);
  }
  const drawer = page.locator('[data-testid="task-drawer"]');
  await drawer.getByRole('button', { name: 'Rediger felt' }).click();
  const prioInput = drawer.getByLabel('Prioritet');
  await prioInput.fill('88');
  await page.waitForTimeout(400);
  const prioVal = await prioInput.inputValue();
  if (prioVal !== '88') {
    throw new Error(`Expected Priority input to stay '88', got '${prioVal}'`);
  }
  if (taskDetailGets !== 1) {
    throw new Error(`Expected GET /api/v1/tasks/${TID} count to remain 1 while editing, got ${taskDetailGets}`);
  }
  await page.click('[data-testid="close-drawer"]');

  // 5. Navigate to /v2/q/<QID> — verify no infinite fetch loop
  questionDetailGets = 0;
  await page.goto(BASE + `/v2/q/${QID}`, { waitUntil: 'networkidle' });
  await page.waitForSelector('.qcard');
  await page.waitForTimeout(800);
  if (questionDetailGets !== 1) {
    throw new Error(`Expected exactly 1 GET /api/v1/questions/${QID}, got ${questionDetailGets}`);
  }

  // 6. Check mobile viewport (390x844) for zero horizontal overflow on key routes
  const mobileCtx = await browser.newContext({
    viewport: { width: 390, height: 844 },
    extraHTTPHeaders: { Authorization: 'Bearer ' + TOKEN }
  });
  const mpage = await mobileCtx.newPage();
  mpage.on('console', m => {
    if (m.type() === 'error' && !/favicon/.test(m.text())) errors.push('mobile console: ' + m.text());
  });
  mpage.on('pageerror', e => errors.push('mobile pageerror: ' + e.message));

  for (const path of ['/v2/', '/v2/p/demo', '/v2/agents']) {
    await mpage.goto(BASE + path, { waitUntil: 'networkidle' });
    const overflow = await mpage.evaluate(() => ({
      sw: document.documentElement.scrollWidth,
      cw: document.documentElement.clientWidth
    }));
    if (overflow.sw > overflow.cw + 1) {
      throw new Error(`Horizontal overflow on ${path}: scrollWidth=${overflow.sw} > clientWidth=${overflow.cw}`);
    }
  }

  await mobileCtx.close();
  await context.close();
  await browser.close();

  if (errors.length) {
    throw new Error('Browser errors:\n' + errors.join('\n'));
  }
  console.log('E2E_OK');
})().catch(e => { console.error(e); process.exit(1); });
"""
            res = subprocess.run(
                ["node", "-e", script, "--", base, "e2e-human", aid, tid, qid],
                env={**os.environ, "NODE_PATH": pw_dir},
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res.returncode, 0, f"Playwright E2E failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
            self.assertIn("E2E_OK", res.stdout)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    unittest.main()
