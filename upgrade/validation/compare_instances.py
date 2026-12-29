#!/usr/bin/env python3
"""Read-only, bounded Bonito CGI regression comparison (Python 3.9+)."""
import argparse
import collections
import datetime as dt
import hashlib
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_BODY = 8 * 1024 * 1024
KINDS = {"wordlist", "concordance", "frequency", "metadata"}
ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*\Z")
CHECKOUT = Path(__file__).resolve().parents[2]


class ValidationError(Exception):
    """Fixed diagnostic codes only; never include response text or query URLs."""


class TransportError(ValidationError):
    pass


def corpus_id(value):
    if not isinstance(value, str) or len(value) > 160 or not ID.fullmatch(value):
        raise ValidationError("invalid_corpus_identifier")
    return value


def endpoint(value):
    try:
        u = urllib.parse.urlsplit(value)
        ip = ipaddress.ip_address(u.hostname or "")
        if (u.scheme != "http" or not ip.is_loopback or not u.port
                or u.username is not None or u.password is not None
                or u.query or u.fragment or u.path.rstrip("/") != "/bonito/run.cgi"):
            raise ValueError()
        host = f"[{ip}]" if ip.version == 6 else str(ip)
        return f"http://{host}:{u.port}/bonito/run.cgi"
    except (ValueError, TypeError):
        raise ValidationError("endpoint_must_be_explicit_loopback_http_cgi") from None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    def __init__(self, base, timeout, delay):
        self.base = endpoint(base)
        self.timeout, self.delay = timeout, delay
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect())
        self.last = None

    def get(self, method, params):
        if method not in ("first", "corp_info", "wordlist", "view", "freqs", "attr_vals"):
            raise ValidationError("unknown_method")
        if self.last is not None:
            time.sleep(max(0, self.delay - (time.monotonic() - self.last)))
        url = self.base + "/" + method + "?" + urllib.parse.urlencode(
            {**params, "format": "json"})
        start = time.monotonic()
        try:
            request = urllib.request.Request(url, headers={"Accept": "application/json"},
                                             method="GET")
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise TransportError("response_too_large")
        except urllib.error.HTTPError as err:
            raise TransportError(f"http_{err.code}") from None
        except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException):
            raise TransportError("network_error_or_timeout") from None
        finally:
            self.last = time.monotonic()
        try:
            data = json.loads(raw, parse_constant=reject_constant, object_pairs_hook=unique_object)
        except (UnicodeError, ValueError, RecursionError):
            raise ValidationError("invalid_json") from None
        if not isinstance(data, dict):
            raise ValidationError("expected_json_object")
        if any(data.get(k) for k in ("error", "Error", "errors", "exception", "error_message")):
            raise ValidationError("api_error")
        if data.get("success") is False:
            raise ValidationError("api_error")
        return data, round((self.last - start) * 1000, 1)


def reject_constant(_):
    raise ValueError("nonfinite JSON value")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def field(obj, key, typ):
    if not isinstance(obj, dict) or key not in obj or not isinstance(obj[key], typ):
        raise ValidationError("missing_or_invalid_" + key)
    return obj[key]


def count(value):
    if isinstance(value, bool):
        raise ValidationError("invalid_count")
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        value = int(value)
    if not isinstance(value, int) or value < 0:
        raise ValidationError("invalid_count")
    return value


def named_list(data, key, name):
    names = [field(row, name, str) for row in field(data, key, list)]
    if not all(names) or len(names) != len(set(names)):
        raise ValidationError("invalid_or_duplicate_" + key)
    return sorted(names)


def first_result(data, corpus):
    ids = [corpus_id(x) for x in named_list(data, "Corplist", "id")]
    globals_ = field(data, "Globals", list)
    actual = [r.get("value") for r in globals_ if isinstance(r, dict)
              and r.get("name") == "corpname"]
    if actual != [corpus] or corpus not in ids:
        raise ValidationError("corpus_identity_not_confirmed")
    attrs = named_list(data, "AttrList", "n")
    if not attrs:
        raise ValidationError("empty_AttrList")
    return {"corpora": ids, "attributes": attrs,
            "structural_attributes": named_list(data, "StructAttrList", "n")}


def sizes_result(data, corpus):
    # Legacy schemas vary. Require a real token count, not just HTTP success.
    if "corpname" in data and data["corpname"] != corpus:
        raise ValidationError("corpus_identity_not_confirmed")
    if "sizes" in data:
        raw = field(data, "sizes", dict)
        sizes = {}
        for k, v in raw.items():
            name = k[:-5] if k.endswith("count") else k
            if name in sizes:
                raise ValidationError("duplicate_size_field")
            sizes[name] = count(v)
        if "token" not in sizes:
            raise ValidationError("missing_token_count")
    elif "size" in data:
        sizes = {"token": count(data["size"])}
    else:
        raise ValidationError("missing_sizes")
    if sizes["token"] == 0:
        raise ValidationError("empty_corpus")
    return {"sizes": sizes}


def canonical_rows(rows):
    # Order-independent, but preserve duplicates; no normalization of spelling or accents.
    return sorted(rows, key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True))


def segments(line, name):
    return "".join(field(seg, "str", str) for seg in field(line, name, list))


def complete(data):
    for k in ("finished", "concfinished"):
        if k in data and data[k] in (False, 0, "0", "false", "False"):
            raise ValidationError("incomplete_concordance")


def project(kind, data, case):
    limit, minimum = case["limit"], case["min_results"]
    if kind == "wordlist":
        items = field(data, "Items", list)
        rows = [[field(x, "str", str), count(field(x, "freq", (int, str)))] for x in items]
        if len(rows) > limit or len(rows) < minimum or any(x[1] == 0 for x in rows):
            raise ValidationError("unexpected_wordlist_size_or_frequency")
        return {"items": canonical_rows(rows)}
    if kind == "concordance":
        complete(data)
        hits = count(field(data, "concsize", (int, str)))
        lines = field(data, "Lines", list)
        if hits < minimum or len(lines) != min(hits, limit):
            raise ValidationError("unexpected_concordance_size")
        rows = [[count(field(x, "toknum", (int, str))), segments(x, "Left"),
                 segments(x, "Kwic"), segments(x, "Right")] for x in lines]
        if any(not x[2] for x in rows):
            raise ValidationError("empty_kwic")
        if case.get("refs"):
            for row, line in zip(rows, lines):
                # Old and new variants use ref / Refs. Compare only explicitly requested references.
                if "ref" not in line and "Refs" not in line:
                    raise ValidationError("missing_concordance_references")
                value = line.get("Refs", line.get("ref"))
                if not isinstance(value, (str, list)) or not value:
                    raise ValidationError("invalid_concordance_references")
                row.append(value)
        return {"hits": hits, "lines": canonical_rows(rows)}
    if kind == "frequency":
        complete(data)
        blocks = field(data, "Blocks", list)
        if not blocks:
            raise ValidationError("empty_frequency_blocks")
        result = []
        for b in blocks:
            rows = [[[field(w, "n", str) for w in field(x, "Word", list)],
                     count(field(x, "freq", (int, str)))] for x in field(b, "Items", list)]
            if len(rows) > limit or len(rows) < minimum or any(not x[0] or x[1] == 0 for x in rows):
                raise ValidationError("unexpected_frequency_size")
            result.append(canonical_rows(rows))
        return {"blocks": result}
    if kind == "metadata":
        values = field(data, "suggestions", list)
        if (len(values) > limit or len(values) < minimum
                or not all(isinstance(x, str) for x in values)):
            raise ValidationError("unexpected_metadata_size")
        result = {"values": canonical_rows(values)}
        if "no_more_values" in data:
            if type(data["no_more_values"]) is not bool:
                raise ValidationError("invalid_no_more_values")
            result["no_more_values"] = data["no_more_values"]
        return result
    raise ValidationError("unknown_case_kind")


def check_text(value, maxlen=250):
    if not isinstance(value, str) or not value or len(value) > maxlen or any(
            ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValidationError("invalid_case_text")
    return value


def load_cases(path, seed):
    data = json.loads(path.read_text(encoding="utf-8"), parse_constant=reject_constant,
                      object_pairs_hook=unique_object)
    if not isinstance(data, list) or not 1 <= len(data) <= 100:
        raise ValidationError("cases_must_be_nonempty_list_max_100")
    seen, result = set(), []
    extra = {"wordlist": {"attribute", "pattern"}, "concordance": {"cql", "refs"},
             "frequency": {"cql", "criterion"}, "metadata": {"attribute", "pattern"}}
    base = {"id", "kind", "corpus", "limit", "min_results"}
    for case in data:
        if not isinstance(case, dict) or not isinstance(case.get("kind"), str) or case["kind"] not in KINDS:
            raise ValidationError("invalid_case_kind")
        kind = case["kind"]
        if set(case) - (base | extra[kind]):
            raise ValidationError("unknown_case_key")
        ident = check_text(case.get("id"), 80)
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", ident) or ident in seen:
            raise ValidationError("invalid_or_duplicate_case_id")
        seen.add(ident)
        case = dict(case)
        case["corpus"] = corpus_id(seed if case.get("corpus", "$seed") == "$seed" else case["corpus"])
        for key, default, low in (("limit", 5, 1), ("min_results", 1, 0)):
            v = case.setdefault(key, default)
            if type(v) is not int or not low <= v <= 50:
                raise ValidationError("invalid_case_limit")
        if case["min_results"] > case["limit"] and kind != "concordance":
            raise ValidationError("minimum_exceeds_limit")
        for key in extra[kind] - {"refs"}:
            check_text(case.get(key))
        if "refs" in case:
            check_text(case["refs"])
        # CQL is passed as one q expression, never arbitrary CGI filters or actions.
        if "cql" in case and not case["cql"].startswith("["):
            raise ValidationError("cql_must_start_with_token_constraint")
        result.append(case)
    return result


def query(case):
    kind, limit = case["kind"], case["limit"]
    p = {"corpname": case["corpus"]}
    if kind == "wordlist":
        return "wordlist", {**p, "wlattr": case["attribute"], "wlpat": case["pattern"],
                            "wltype": "simple", "wlsort": "frq", "wlmaxitems": limit}
    if kind == "metadata":
        return "attr_vals", {**p, "avattr": case["attribute"], "avpat": case["pattern"],
                             "avmaxitems": limit}
    # Send both legacy and modern synchronous switches. The live versions still need validation.
    p.update(q="q" + case["cql"], **{"async": 0, "asyn": 0})
    if kind == "frequency":
        return "freqs", {**p, "fcrit": case["criterion"], "flimit": 1,
                         "freq_sort": "freq", "fmaxitems": limit}
    p.update(pagesize=limit, fromp=1, attrs="word", ctxattrs="word")
    if case.get("refs"):
        p["refs"] = case["refs"]
    return "view", p


def compare(clients, method, params, projector, name, corpus):
    row = {"check": name, "corpus": corpus, "instances": {}}
    outputs = {}
    aborted = False
    for label, client in clients.items():
        try:
            data, elapsed = client.get(method, params)
            outputs[label] = projector(data)
            row["instances"][label] = {"status": "ok", "elapsed_ms": elapsed}
        except ValidationError as exc:
            row["instances"][label] = {"status": "error", "code": str(exc)}
            if isinstance(exc, TransportError):
                aborted = True
                break
    if len(outputs) != 2:
        row["status"] = "error"
    else:
        a, b = outputs["production"], outputs["candidate"]
        row["differences"] = sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))
        row["status"] = "match" if not row["differences"] else "mismatch"
    return row, outputs, aborted


def run(clients, seed, cases, scope, max_corpora):
    rows, aborted, verified, executed = [], False, set(), 0

    def add(method, params, projector, name, corpus):
        nonlocal aborted
        row, outputs, stop = compare(clients, method, params, projector, name, corpus)
        rows.append(row)
        aborted = aborted or stop
        print(f"Check {len(rows)}: {row['status']}", flush=True)
        return outputs

    discovered = add("first", {"corpname": seed}, lambda d: first_result(d, seed),
                     "inventory_and_seed_schema", seed)
    if not aborted and len(discovered) == 2:
        production = discovered["production"]["corpora"]
        candidate = discovered["candidate"]["corpora"]
        universe = sorted(set(production) | set(candidate))
        # Corpus identifiers are operational metadata; this report is private.
        rows[0]["production_only"] = sorted(set(production) - set(candidate))
        rows[0]["candidate_only"] = sorted(set(candidate) - set(production))
        selected = sorted(set(universe if scope == "full" else [seed])
                          | {c["corpus"] for c in cases})
        if len(selected) > max_corpora:
            rows.append({"check": "coverage", "status": "error", "code": "corpus_cap_exceeded"})
            aborted = True
        for corpus in selected if not aborted else []:
            if corpus not in production or corpus not in candidate:
                rows.append({"check": "corpus_presence", "corpus": corpus, "status": "mismatch"})
                continue
            schema = discovered if corpus == seed else add(
                "first", {"corpname": corpus}, lambda d: {
                    k: v for k, v in first_result(d, corpus).items() if k != "corpora"},
                "schema", corpus)
            if aborted:
                break
            if len(schema) != 2:
                continue
            sizes = add("corp_info", {"corpname": corpus}, lambda d: sizes_result(d, corpus),
                        "corpus_sizes", corpus)
            if len(sizes) == 2:
                verified.add(corpus)
            if aborted:
                break
    else:
        # Discovery failure prevents any claim about inventory or coverage.
        aborted = True
    for case in cases if not aborted else []:
        if case["corpus"] not in verified:
            rows.append({"check": case["id"], "corpus": case["corpus"],
                         "status": "error", "code": "corpus_not_verified"})
            continue
        method, params = query(case)
        executed += 1
        add(method, params, lambda d: project(case["kind"], d, case),
            case["id"], case["corpus"])
        if aborted:
            break
    totals = dict(collections.Counter(r["status"] for r in rows))
    return {"schema_version": 1, "scope": scope, "aborted": aborted,
            "totals": totals, "checks": rows, "verified_corpus_count": len(verified),
            "configured_case_count": len(cases), "executed_case_count": executed,
            "case_config_sha256": hashlib.sha256(json.dumps(
                cases, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest(),
            "status": "error" if aborted or totals.get("error", 0) else
                      "mismatch" if totals.get("mismatch", 0) else "match"}


def private_directory(path):
    resolved = path.expanduser().resolve()
    if resolved == CHECKOUT or CHECKOUT in resolved.parents:
        raise ValidationError("output_must_be_outside_repository")
    # Refuse reuse, including preexisting symlink. Resolve only parent (not final component).
    target = path.expanduser().absolute()
    parent = target.parent.resolve(strict=True)
    target = parent / target.name
    target.mkdir(mode=0o700, exist_ok=False)
    return target


def write_report(directory, report):
    path = directory / "report.json"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                   "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return path


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--production", required=True, help="Explicit loopback Bonito CGI base URL")
    p.add_argument("--candidate", required=True, help="Different loopback Bonito CGI base URL")
    p.add_argument("--seed-corpus", required=True)
    p.add_argument("--cases", type=Path, default=Path(__file__).with_name("query_cases.json"))
    p.add_argument("--scope", choices=("smoke", "full"), default="smoke")
    p.add_argument("--max-corpora", type=int, default=100)
    p.add_argument("--timeout", type=float, default=30)
    p.add_argument("--delay", type=float, default=1.0, help="Minimum seconds between calls to each instance")
    p.add_argument("--output-dir", type=Path)
    p.add_argument("--execute", action="store_true", help="Opt in to actual GET requests")
    args = p.parse_args(argv)
    try:
        prod, cand = endpoint(args.production), endpoint(args.candidate)
        # Different ports required even for alternate loopback addresses.
        if urllib.parse.urlsplit(prod).port == urllib.parse.urlsplit(cand).port:
            raise ValidationError("instances_must_use_distinct_ports")
        seed = corpus_id(args.seed_corpus)
        if not (math.isfinite(args.timeout) and 1 <= args.timeout <= 120
                and math.isfinite(args.delay) and 0.5 <= args.delay <= 60
                and 1 <= args.max_corpora <= 300):
            raise ValidationError("invalid_safety_bounds")
        cases = load_cases(args.cases, seed)
        if not args.execute:
            print(f"Plan only: {args.scope}, {len(cases)} configured queries; no HTTP requests.")
            print("Add --execute after verifying both port-to-container mappings.")
            return 0
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        directory = private_directory(args.output_dir or Path.home() / ("noske-validation-" + stamp))
        clients = {"production": Client(prod, args.timeout, args.delay),
                   "candidate": Client(cand, args.timeout, args.delay)}
        report = run(clients, seed, cases, args.scope, args.max_corpora)
        report["started_run_utc"] = stamp
        report["finished_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
        report["endpoint_ports"] = {"production": urllib.parse.urlsplit(prod).port,
                                    "candidate": urllib.parse.urlsplit(cand).port}
        path = write_report(directory, report)
        print(f"{report['status'].upper()}: {report['totals']}; report: {path}")
        return {"match": 0, "mismatch": 1, "error": 2}[report["status"]]
    except (ValidationError, OSError, ValueError) as exc:
        # Do not log paths, URLs or invalid config contents in exceptions.
        print("Validation failed: " + (str(exc) if isinstance(exc, ValidationError)
                                      else "configuration_or_io_error"), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
