"""Synthetic fixtures and genuine loopback HTTP tests; never contact LNB."""
from contextlib import redirect_stdout, redirect_stderr
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

SCRIPT = Path(__file__).resolve().parents[1] / "validation" / "compare_instances.py"
spec = importlib.util.spec_from_file_location("compare_instances", SCRIPT)
v = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v)


def first(corpus, names=("fixture", "second")):
    return {"Corplist": [{"id": n, "name": n} for n in names],
            "AttrList": [{"n": "word"}, {"n": "lemma"}],
            "StructAttrList": [{"n": "doc.title"}],
            "Globals": [{"name": "corpname", "value": corpus}]}


def concordance():
    return {"concsize": 1, "finished": True, "Lines": [{
        "toknum": 42, "Left": [{"str": "pirms "}],
        "Kwic": [{"str": "Rīga"}], "Right": [{"str": " pēc"}],
        "ref": "private reference"}]}


class Fake:
    def __init__(self, names=("fixture", "second"), changed=False, failure=None):
        self.names, self.changed, self.failure = names, changed, failure
        self.calls = []

    def get(self, method, params):
        self.calls.append((method, params))
        corpus = params["corpname"]
        if self.failure:
            raise self.failure
        if method == "first":
            return first(corpus, self.names), 1
        if method == "corp_info":
            return {"sizes": {"tokencount": 1000, "wordcount": 900}}, 2
        if method == "wordlist":
            return {"Items": [{"str": "private lemma", "freq": 6 if self.changed else 5}]}, 3
        if method == "view":
            return concordance(), 4
        raise AssertionError(method)


def case(kind="wordlist", **kwargs):
    return {"id": "test", "kind": kind, "corpus": "fixture",
            "limit": 2, "min_results": 1, "attribute": "word", "pattern": "un.*", **kwargs}


class ProjectionTests(unittest.TestCase):
    def test_inventory_order_and_labels_ignored(self):
        a = first("fixture")
        b = first("fixture", ("second", "fixture"))
        b["Corplist"][0]["name"] = "changed title"
        self.assertEqual(v.first_result(a, "fixture"), v.first_result(b, "fixture"))

    def test_wrong_corpus_identity(self):
        with self.assertRaises(v.ValidationError):
            v.first_result(first("second"), "fixture")

    def test_missing_and_empty_sizes_rejected(self):
        for d in ({}, {"sizes": {}}, {"size": 0}, {"size": True}, {"size": 0.1}):
            with self.subTest(d=d), self.assertRaises(v.ValidationError):
                v.sizes_result(d, "fixture")

    def test_sizes_normalization(self):
        self.assertEqual(v.sizes_result({"sizes": {"tokencount": "42"}}, "fixture"),
                         v.sizes_result({"size": 42}, "fixture"))

    def test_wordlist_order_and_numeric_strings(self):
        a = {"Items": [{"str": "ā", "freq": 2}, {"str": "a", "freq": 5}]}
        b = {"Items": [{"str": "a", "freq": "5"}, {"str": "ā", "freq": "2"}]}
        self.assertEqual(v.project("wordlist", a, case()), v.project("wordlist", b, case()))
        b["Items"][0]["freq"] = 6
        self.assertNotEqual(v.project("wordlist", a, case()), v.project("wordlist", b, case()))

    def test_empty_positive_and_bool_frequency_rejected(self):
        for d in ({"Items": []}, {}, {"Items": [{"str": "a", "freq": True}]}):
            with self.subTest(d=d), self.assertRaises(v.ValidationError):
                v.project("wordlist", d, case())

    def test_concordance_segment_and_metadata_normalization(self):
        a, b = concordance(), concordance()
        b["Lines"][0]["Kwic"] = [{"str": "Rī", "class": "other"}, {"str": "ga"}]
        b["api_version"] = "new"
        c = case("concordance")
        self.assertEqual(v.project("concordance", a, c), v.project("concordance", b, c))
        b["Lines"][0]["Kwic"] = [{"str": "Riga"}]
        self.assertNotEqual(v.project("concordance", a, c), v.project("concordance", b, c))

    def test_incomplete_or_truncated_concordance(self):
        for changes in ({"finished": False}, {"concsize": 2}, {"Lines": []}):
            with self.subTest(changes=changes), self.assertRaises(v.ValidationError):
                v.project("concordance", {**concordance(), **changes}, case("concordance"))

    def test_zero_allowed_only_explicitly(self):
        self.assertEqual(v.project("concordance", {"concsize": 0, "Lines": []},
                                   case("concordance", min_results=0)), {"hits": 0, "lines": []})

    def test_frequency_and_metadata(self):
        f = {"Blocks": [{"Items": [{"Word": [{"n": "Rīga"}], "freq": "8"}]}]}
        self.assertEqual(v.project("frequency", f, case("frequency")),
                         {"blocks": [[[["Rīga"], 8]]]})
        self.assertEqual(v.project("metadata", {"suggestions": ["B", "A"]}, case("metadata")),
                         {"values": ["A", "B"]})


class RunnerTests(unittest.TestCase):
    def run_pair(self, a, b, scope="smoke", max_corpora=100, cases=None):
        with redirect_stdout(io.StringIO()):
            return v.run({"production": a, "candidate": b}, "fixture",
                         [case()] if cases is None else cases, scope, max_corpora)

    def test_smoke_match_and_no_corpus_text_in_report(self):
        a, b = Fake(), Fake()
        report = self.run_pair(a, b)
        self.assertEqual(report["status"], "match")
        self.assertEqual(report["verified_corpus_count"], 1)
        self.assertEqual(len(a.calls), 3)
        self.assertNotIn("private lemma", json.dumps(report))

    def test_full_opens_every_listed_corpus(self):
        a, b = Fake(), Fake()
        report = self.run_pair(a, b, "full")
        self.assertEqual(report["verified_corpus_count"], 2)
        self.assertIn(("corp_info", {"corpname": "second"}), b.calls)

    def test_mismatch_and_inventory_differences(self):
        report = self.run_pair(Fake(), Fake(("fixture", "extra"), changed=True), "full")
        self.assertEqual(report["status"], "mismatch")
        self.assertEqual(report["checks"][0]["production_only"], ["second"])
        self.assertEqual(report["checks"][0]["candidate_only"], ["extra"])

    def test_transport_aborts_and_does_not_contact_other(self):
        a, b = Fake(failure=v.TransportError("http_503")), Fake()
        report = self.run_pair(a, b)
        self.assertTrue(report["aborted"])
        self.assertEqual(report["status"], "error")
        self.assertEqual(b.calls, [])

    def test_schema_failure_not_a_pass(self):
        report = self.run_pair(Fake(failure=v.ValidationError("invalid_json")), Fake())
        self.assertTrue(report["aborted"])
        self.assertEqual(report["status"], "error")

    def test_cap(self):
        report = self.run_pair(Fake(), Fake(), "full", 1)
        self.assertTrue(report["aborted"])
        self.assertEqual(report["status"], "error")

    def test_unavailable_explicit_corpus_never_queried(self):
        a, b = Fake(), Fake()
        report = self.run_pair(a, b, cases=[case(corpus="other")])
        self.assertEqual(report["status"], "error")
        self.assertFalse(any(p["corpname"] == "other" for _, p in a.calls))


class SafetyTests(unittest.TestCase):
    def test_reject_remote_credentials_query_and_wrong_path(self):
        for url in ("http://example.org:8080/bonito/run.cgi",
                    "http://localhost:8080/bonito/run.cgi",
                    "https://127.0.0.1:8080/bonito/run.cgi",
                    "http://user:pass@127.0.0.1:8080/bonito/run.cgi",
                    "http://127.0.0.1:8080/bonito/run.cgi?x=1",
                    "http://127.0.0.1:8080/admin",
                    "http://127.0.0.1/bonito/run.cgi"):
            with self.subTest(url=url), self.assertRaises(v.ValidationError):
                v.endpoint(url)

    def test_invalid_config_and_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cases.json"
            path.write_text(json.dumps([case(extra="forbidden")]))
            with self.assertRaises(v.ValidationError):
                v.load_cases(path, "fixture")
            output = Path(tmp) / "report"
            args = ["--production", "http://127.0.0.1:10070/bonito/run.cgi",
                    "--candidate", "http://127.0.0.1:11070/bonito/run.cgi",
                    "--seed-corpus", "fixture", "--output-dir", str(output)]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(v.main(args), 0)
            self.assertFalse(output.exists())

    def test_private_modes_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = v.private_directory(Path(tmp) / "new")
            report = v.write_report(path, {"status": "match"})
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            self.assertEqual(report.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                v.private_directory(path)
            with self.assertRaises(FileExistsError):
                v.write_report(path, {})
        with self.assertRaises(v.ValidationError):
            v.private_directory(v.CHECKOUT / "unsafe")


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        calls = self.requests

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                u = urlsplit(self.path)
                calls.append((u.path, parse_qs(u.query)))
                method = u.path.rsplit("/", 1)[-1]
                if method == "view":
                    self.send_response(302)
                    self.send_header("Location", "/redirect-target")
                    self.end_headers()
                else:
                    raw = b'{"Items":[{"str":"fixture","freq":1}]}'
                    if method == "first":
                        raw = b'{"error":"private error"}'
                    elif method == "corp_info":
                        raw = b'<html>login</html>'
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client = v.Client(f"http://127.0.0.1:{self.server.server_port}/bonito/run.cgi", 2, 0)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def test_get_encoding(self):
        d, ms = self.client.get("wordlist", {"corpname": "fixture", "wlpat": "Rīga &+"})
        self.assertEqual(d["Items"][0]["freq"], 1)
        self.assertGreaterEqual(ms, 0)
        self.assertEqual(self.requests[0][1]["wlpat"], ["Rīga &+"])
        self.assertEqual(self.requests[0][1]["format"], ["json"])

    def test_redirect_is_not_followed(self):
        with self.assertRaisesRegex(v.TransportError, "http_302"):
            self.client.get("view", {})
        self.assertEqual(len(self.requests), 1)

    def test_http_success_with_api_error_or_html_rejected(self):
        with self.assertRaisesRegex(v.ValidationError, "^api_error$"):
            self.client.get("first", {})
        with self.assertRaisesRegex(v.ValidationError, "^invalid_json$"):
            self.client.get("corp_info", {})


class CliIntegrationTests(unittest.TestCase):
    def test_paired_http_full_cli_writes_private_report(self):
        requests = []
        servers, threads = [], []

        def handler(label):
            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *_):
                    pass

                def do_GET(self):
                    u = urlsplit(self.path)
                    params = parse_qs(u.query)
                    corpus = params["corpname"][0]
                    method = u.path.rsplit("/", 1)[-1]
                    requests.append((label, method, corpus))
                    if method == "first":
                        result = first(corpus)
                    elif method == "corp_info":
                        result = {"sizes": {"tokencount": 1000}}
                    elif method == "wordlist":
                        result = {"Items": [{"str": "private text", "freq": 5}]}
                    else:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps(result).encode())
            return Handler

        try:
            for label in ("production", "candidate"):
                server = ThreadingHTTPServer(("127.0.0.1", 0), handler(label))
                servers.append(server)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                threads.append(thread)
                thread.start()
            with tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                config = folder / "cases.json"
                config.write_text(json.dumps([case()]))
                dest = folder / "report"
                urls = [f"http://127.0.0.1:{s.server_port}/bonito/run.cgi" for s in servers]
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    code = v.main(["--production", urls[0], "--candidate", urls[1],
                                   "--seed-corpus", "fixture", "--scope", "full",
                                   "--delay", "0.5", "--cases", str(config),
                                   "--output-dir", str(dest), "--execute"])
                self.assertEqual(code, 0)
                raw = (dest / "report.json").read_text()
                report = json.loads(raw)
                self.assertEqual(report["status"], "match")
                self.assertEqual(report["verified_corpus_count"], 2)
                self.assertEqual(report["executed_case_count"], 1)
                self.assertEqual(len(requests), 10)
                self.assertNotIn("private text", raw)
        finally:
            for s in servers:
                s.shutdown()
                s.server_close()
            for t in threads:
                t.join()
