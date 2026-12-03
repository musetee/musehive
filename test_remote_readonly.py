"""Offline tests for --remote-readonly: auth-free GET, no writes, Host allowlist, fixed port."""
import http.client, json, tempfile, threading, unittest
from pathlib import Path

import hive
import wizard

STEPS = '[[steps]]\nid = "a"\ngroup = "g"\ntitle = "A"\ncheck = "true"\nmanual = "x"\n'


class Base(unittest.TestCase):
    remote = True
    allow = ("MyAlias.Example",)

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        path = Path(cls.tmp.name) / "steps.toml"
        path.write_text(STEPS)
        cls.srv = wizard.serve(path, 0, remote_readonly=cls.remote, allow_hosts=cls.allow,
                              hive=hive.live_cache(demo=True))
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.hive.close(); cls.srv.shutdown(); cls.srv.server_close(); cls.tmp.cleanup()

    def req(self, method, path, host=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest(method, path, skip_host=True)
        c.putheader("Host", host or f"127.0.0.1:{self.port}")
        for k, v in (headers or {}).items():
            c.putheader(k, v)
        c.putheader("Content-Length", "0")
        c.endheaders()
        r = c.getresponse(); body = r.read(); c.close()
        return r.status, body


class RemoteTest(Base):
    def test_get_without_token(self):
        code, body = self.req("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"const REMOTE_READONLY = 'true' === 'true'", body)
        self.assertIn(b"const TOKEN = '';", body)
        for p in ("/api/hive", "/api/roster", "/api/status"):
            self.assertEqual(self.req("GET", p)[0], 200, p)

    def test_writes_refused(self):
        for m, p in (("POST", "/api/run/anything"), ("POST", "/api/shutdown"), ("POST", "/whatever"),
                     ("GET", "/api/hive/plugin/foo")):
            code, body = self.req(m, p, headers={"X-Wizard-Token": self.srv.token})
            self.assertEqual(code, 403, (m, p))
            self.assertEqual(json.loads(body), {"error": "disabled in remote read-only mode"})

    def test_hosts(self):
        for h in (f"127.0.0.1:{self.port}", "localhost:8766", "mybox.tail1234.ts.net:8766",
                  "100.100.1.2:8766", "100.64.0.1", "myalias.example:8766"):
            self.assertEqual(self.req("GET", "/api/roster", host=h)[0], 200, h)
        for h in ("evil.example.com", ".ts.net", ".ts.net:8766", "8.8.8.8:8766", "100.128.0.1"):
            self.assertEqual(self.req("GET", "/api/roster", host=h)[0], 403, h)

    def test_fixed_port_never_drifts(self):
        with self.assertRaises(OSError):
            wizard.serve(Path(self.tmp.name) / "steps.toml", self.port, remote_readonly=True)

    def test_binds_loopback_only(self):
        self.assertEqual(self.srv.server_address[0], "127.0.0.1")


class DefaultTest(Base):
    remote = False
    allow = ("mybox.ts.net",)

    def test_token_and_host_unchanged(self):
        self.assertEqual(self.req("GET", "/")[0], 403)
        code, body = self.req("GET", "/?token=" + self.srv.token)
        self.assertEqual(code, 200)
        self.assertIn(b"'false' === 'true'", body)
        self.assertEqual(self.req("GET", "/api/roster")[0], 403)
        self.assertEqual(self.req("GET", "/api/roster", headers={"X-Wizard-Token": self.srv.token})[0], 200)
        self.assertEqual(self.req("GET", "/api/roster", host="mybox.ts.net",
                                  headers={"X-Wizard-Token": self.srv.token})[0], 403)
        self.assertEqual(self.req("POST", "/api/run/nope")[0], 403)
        self.assertEqual(self.req("POST", "/api/run/nope", headers={"X-Wizard-Token": self.srv.token})[0], 404)

    def test_default_port_falls_back(self):
        other = wizard.serve(Path(self.tmp.name) / "steps.toml", self.port)
        try:
            self.assertNotEqual(other.server_address[1], self.port)
        finally:
            other.server_close()


if __name__ == "__main__":
    unittest.main()
