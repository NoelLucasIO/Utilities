#!/usr/bin/env python3
"""
hcp-mqe-search: search Hitachi Content Platform (HCP) namespaces with the Metadata Query API.

Commands:
  objects     find current objects by name, path, size, ingest time or custom metadata
  operations  list create, delete, purge and prune records (includes deleted objects)
  report      one-pass summary of a namespace: counts and bytes by size, age and file extension

Talks to https://<tenant>.<hcp-domain>/query with POST requests and HCP authentication, as described
in the HCP Metadata Query API Reference. Python 3.8+ standard library only.

MIT License
Copyright (c) 2026 Noel Lucas noel@noellucas.io
"""

import argparse
import base64
import csv
import getpass
import hashlib
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

VERSION = "2.0.0"
MAX_PAGE = 10000
DEFAULT_ENV = os.path.expanduser("~/.config/hcp-mqe/hcp.env")


class HCPError(Exception):
    pass


# --- Settings ------------------------------------------------------------------------------------

def read_env_file(path):
    """Reads NAME=value lines. Quotes around a value are removed; nothing is expanded."""
    values = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[name.strip()] = value
    return values


def settings(args):
    """Command line beats environment variables, which beat the env file."""
    path = args.env_file or (DEFAULT_ENV if os.path.exists(DEFAULT_ENV) else None)
    found = read_env_file(path) if path else {}
    if path:
        mode = os.stat(path).st_mode
        if mode & 0o077:
            print(f"warning: {path} is readable by other users; run: chmod 600 {path}", file=sys.stderr)
    found.update({k: v for k, v in os.environ.items() if k.startswith("HCP_")})

    def pick(arg, name, default=None):
        return arg if arg is not None else found.get(name, default)

    s = {
        "domain": pick(args.domain, "HCP_DOMAIN"),
        "tenant": pick(args.tenant, "HCP_TENANT"),
        "namespace": pick(args.namespace, "HCP_NAMESPACE"),
        "user": pick(args.user, "HCP_USER"),
        "password": found.get("HCP_PASSWORD"),
        "hash": pick(args.hash, "HCP_HASH", "md5").lower(),
        "ca_file": pick(args.ca_file, "HCP_CA_FILE"),
    }
    missing = [n for n in ("domain", "tenant", "user") if not s[n]]
    if missing:
        raise SystemExit("missing settings: " + ", ".join(missing) +
                         " (set them in the env file, as HCP_* environment variables, or with options)")
    if s["hash"] not in ("md5", "sha256"):
        raise SystemExit("--hash must be md5 or sha256")
    if not s["password"]:
        if not sys.stdin.isatty():
            raise SystemExit("no password: set HCP_PASSWORD in the env file or environment")
        s["password"] = getpass.getpass(f"HCP password for {s['user']}: ")
    return s


# --- Client --------------------------------------------------------------------------------------

class MQEClient:
    def __init__(self, s, insecure=False, timeout=300, verbose=False):
        digest = hashlib.sha256 if s["hash"] == "sha256" else hashlib.md5
        self.auth = "HCP " + base64.b64encode(s["user"].encode()).decode() + ":" + \
            digest(s["password"].encode()).hexdigest()
        self.url = f"https://{s['tenant']}.{s['domain']}/query"
        self.namespace = f"{s['namespace']}.{s['tenant']}" if s["namespace"] else None
        self.timeout = timeout
        self.verbose = verbose
        if insecure:
            self.ctx = ssl._create_unverified_context()
        else:
            self.ctx = ssl.create_default_context(cafile=s["ca_file"] or None)

    def post(self, body):
        data = json.dumps(body).encode()
        if self.verbose:
            print(f"POST {self.url} {data.decode()}", file=sys.stderr)
        req = urllib.request.Request(self.url, data=data, method="POST", headers={
            "Authorization": self.auth, "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as r:
                return json.load(r)["queryResult"]
        except urllib.error.HTTPError as e:
            msg = e.headers.get("X-HCP-ErrorMessage") or e.reason
            hint = ""
            if e.code in (401, 403):
                hint = (" (check the user, password and --hash; after 5 failed logins HCP disables the "
                        "account, so stop and check before retrying)")
            raise HCPError(f"HTTP {e.code}: {msg}{hint}") from None
        except urllib.error.URLError as e:
            raise HCPError(f"cannot reach {self.url}: {e.reason}") from None

    def objects(self, query, properties=None, page=1000, limit=None, sort=None):
        """Yields matching objects. Pages with offset until HCP reports COMPLETE."""
        offset, sent = 0, 0
        while True:
            want = page if limit is None else min(page, limit - sent)
            body = {"object": {"query": query, "count": want, "offset": offset, "verbose": "true"}}
            if properties:
                body["object"]["objectProperties"] = properties
            if sort:
                body["object"]["sort"] = sort
            result = self.post(body)
            rows = result.get("resultSet", [])
            for row in rows:
                yield row
            sent += len(rows)
            offset += len(rows)
            status = result.get("status", {}).get("code")
            if status == "COMPLETE" or not rows or (limit is not None and sent >= limit):
                return

    def count(self, query):
        result = self.post({"object": {"query": query, "count": 0}})
        return int(result.get("status", {}).get("totalResults", 0))

    def operations(self, transactions=None, start_ms=None, end_ms=None, directories=None,
                   page=1000, limit=None):
        """Yields operation records. Pages with lastResult until HCP reports COMPLETE."""
        meta = {}
        if self.namespace:
            meta["namespaces"] = {"namespace": [self.namespace]}
        if transactions:
            meta["transactions"] = {"transaction": transactions}
        if directories:
            meta["directories"] = {"directory": directories}
        if start_ms is not None or end_ms is not None:
            meta["changeTime"] = {}
            if start_ms is not None:
                meta["changeTime"]["start"] = start_ms
            if end_ms is not None:
                meta["changeTime"]["end"] = end_ms
        last, sent = None, 0
        while True:
            want = page if limit is None else min(page, limit - sent)
            body = {"operation": {"count": want, "verbose": "true", "systemMetadata": meta}}
            if last:
                body["operation"]["lastResult"] = last
            result = self.post(body)
            rows = result.get("resultSet", [])
            for row in rows:
                yield row
            sent += len(rows)
            if result.get("status", {}).get("code") == "COMPLETE" or not rows or \
                    (limit is not None and sent >= limit):
                return
            tail = rows[-1]
            last = {"urlName": tail.get("urlName"),
                    "changeTimeMilliseconds": tail.get("changeTimeMilliseconds"),
                    "version": tail.get("version")}


# --- Query building ------------------------------------------------------------------------------

SIZE_UNITS = {"": 1, "B": 1, "K": 1024, "KB": 1024, "M": 1024**2, "MB": 1024**2,
              "G": 1024**3, "GB": 1024**3, "T": 1024**4, "TB": 1024**4}


def parse_size(text):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([A-Za-z]*)\s*", text)
    if not m or m.group(2).upper() not in SIZE_UNITS:
        raise argparse.ArgumentTypeError(f"not a size: {text} (examples: 500, 10K, 100MB, 1.5G)")
    return int(float(m.group(1)) * SIZE_UNITS[m.group(2).upper()])


def parse_time(text):
    """Accepts 2026-12-01, 2026-12-01T08:00:00, with an optional offset, or a relative 7d / 12h / 30m."""
    m = re.fullmatch(r"(\d+)([dhm])", text.strip())
    if m:
        unit = {"d": "days", "h": "hours", "m": "minutes"}[m.group(2)]
        return datetime.now(timezone.utc) - timedelta(**{unit: int(m.group(1))})
    try:
        t = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a date: {text} (examples: 2026-12-01, 2026-12-01T08:00:00Z, 7d)")
    return t if t.tzinfo else t.astimezone()


def quoted(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_query(namespace, args):
    terms = []
    if namespace:
        terms.append(f"+namespace:{quoted(namespace)}")
    if args.name:
        # utf8Name rejects a leading wildcard ("*.pdf"); matching on the end of objectPath doesn't.
        terms.append(f"+objectPath:{quoted('*/' + args.name.lstrip('/'))}")
    if args.path:
        path = args.path if args.path.startswith("/") else "/" + args.path
        terms.append(f"+objectPath:{quoted(path.rstrip('/') + '/*')}")
    if args.size_min is not None or args.size_max is not None:
        lo = args.size_min if args.size_min is not None else "*"
        hi = args.size_max if args.size_max is not None else "*"
        terms.append(f"+size:[{lo} TO {hi}]")
    if args.ingested_after or args.ingested_before:
        lo = int(args.ingested_after.timestamp()) if args.ingested_after else "*"
        hi = int(args.ingested_before.timestamp()) if args.ingested_before else "*"
        terms.append(f"+ingestTime:[{lo} TO {hi}]")
    if args.custom_metadata:
        # Words or a phrase anywhere in the custom metadata (values and element names).
        terms.append(f"+customMetadataContent:{quoted(args.custom_metadata)}")
    if args.custom_metadata_element:
        # HCP indexes <department>finance</department> as "department.finance.department". Tested
        # reliable for single-word values only: values with hyphens or spaces are split differently.
        element, sep, value = args.custom_metadata_element.partition("=")
        if not sep or not element or not value:
            raise SystemExit("--custom-metadata-element takes ELEMENT=VALUE, e.g. department=finance")
        if re.search(r"[^\w]", value):
            print("warning: values with spaces or punctuation often don't match by element; "
                  "try --custom-metadata with just the value", file=sys.stderr)
        terms.append(f"+customMetadataContent:{quoted(f'{element}.{value}.{element}')}")
    if args.query:
        if re.search(r"\s(AND|OR)\s", args.query):
            print("warning: MQE has no AND/OR keywords; mark each required criterion with + "
                  "(e.g. '+hold:true +size:[0 TO 1000]')", file=sys.stderr)
        terms.append(f"+({args.query})")
    return " ".join(terms) if terms else "*"


# --- Output --------------------------------------------------------------------------------------

def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(n) < 1024 or unit == "PB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:,.2f} {unit}"
        n /= 1024
    return str(n)


def when(seconds):
    try:
        return datetime.fromtimestamp(int(seconds)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return ""


def write_rows(rows, fmt, out, columns):
    """Streams rows: nothing is held in memory except for the table's column widths."""
    if fmt == "ndjson":
        n = 0
        for row in rows:
            out.write(json.dumps(row) + "\n")
            n += 1
        return n
    if fmt == "json":
        out.write("[")
        n = 0
        for row in rows:
            out.write(("," if n else "") + "\n  " + json.dumps(row))
            n += 1
        out.write("\n]\n")
        return n
    if fmt == "csv":
        writer = None
        n = 0
        for row in rows:
            if writer is None:
                writer = csv.DictWriter(out, fieldnames=list(row.keys()), extrasaction="ignore")
                writer.writeheader()
            writer.writerow(row)
            n += 1
        return n
    n = 0
    for row in rows:
        out.write("  ".join(str(f(row)).ljust(w) for _, w, f in columns).rstrip() + "\n")
        n += 1
    return n


OBJECT_COLUMNS = [
    ("ingested", 19, lambda r: when(r.get("ingestTime"))),
    ("size", 12, lambda r: human(r.get("size", 0)).rjust(12)),
    ("path", 0, lambda r: r.get("objectPath") or r.get("urlName", "")),
]

OPERATION_COLUMNS = [
    ("changed", 19, lambda r: when(int(r.get("changeTimeMilliseconds", "0").split(".")[0]) // 1000)),
    ("operation", 12, lambda r: r.get("operation", "")),
    ("size", 12, lambda r: human(r.get("size", 0)).rjust(12) if r.get("size") else "".rjust(12)),
    ("path", 0, lambda r: r.get("objectPath") or r.get("urlName", "")),
]


# --- Commands ------------------------------------------------------------------------------------

def cmd_objects(client, args):
    query = build_query(client.namespace, args)
    print(f"query: {query}", file=sys.stderr)
    if args.count:
        print(client.count(query))
        return 0
    rows = client.objects(query, page=args.page_size, limit=args.max,
                          sort=f"{args.sort}+{args.order}" if args.sort else None)
    out = open(args.output, "w", newline="", encoding="utf-8") if args.output else sys.stdout
    try:
        if args.format == "table":
            out.write("  ".join(n.ljust(w) for n, w, _ in OBJECT_COLUMNS).rstrip() + "\n")
        n = write_rows(rows, args.format, out, OBJECT_COLUMNS)
    finally:
        if args.output:
            out.close()
    print(f"{n:,} object(s)" + (f" written to {args.output}" if args.output else ""), file=sys.stderr)
    return 0


# HCP 10.1 rejects "disposition" as a transaction type (HTTP 400), so it is not offered.
TRANSACTIONS = ("create", "delete", "purge", "prune")


def cmd_operations(client, args):
    start = int(args.since.timestamp() * 1000) if args.since else None
    end = int(args.until.timestamp() * 1000) if args.until else None
    rows = client.operations(transactions=args.type, start_ms=start, end_ms=end,
                             directories=args.path, page=args.page_size, limit=args.max)
    out = open(args.output, "w", newline="", encoding="utf-8") if args.output else sys.stdout
    try:
        if args.format == "table":
            out.write("  ".join(n.ljust(w) for n, w, _ in OPERATION_COLUMNS).rstrip() + "\n")
        n = write_rows(rows, args.format, out, OPERATION_COLUMNS)
    finally:
        if args.output:
            out.close()
    print(f"{n:,} record(s)" + (f" written to {args.output}" if args.output else "") +
          ". HCP leaves out roughly the last two minutes of changes.", file=sys.stderr)
    return 0


SIZE_BUCKETS = [("under 1 MB", 0, 1024**2), ("1 MB - 10 MB", 1024**2, 10 * 1024**2),
                ("10 MB - 100 MB", 10 * 1024**2, 100 * 1024**2), ("100 MB - 1 GB", 100 * 1024**2, 1024**3),
                ("1 GB and over", 1024**3, None)]
AGE_BUCKETS = [("last 24 hours", 1), ("last 7 days", 7), ("last 30 days", 30), ("last 90 days", 90),
               ("last 365 days", 365), ("older", None)]


def cmd_report(client, args):
    """One pass over the namespace, keeping only running totals, so memory use stays flat."""
    query = build_query(client.namespace, args)
    print(f"query: {query}", file=sys.stderr)
    now = time.time()
    sizes = {name: [0, 0] for name, _, _ in SIZE_BUCKETS}
    ages = {name: [0, 0] for name, _ in AGE_BUCKETS}
    exts = {}
    total = [0, 0]
    for i, row in enumerate(client.objects(query, page=args.page_size, limit=args.max), 1):
        size = int(row.get("size", 0) or 0)
        total[0] += 1
        total[1] += size
        for name, lo, hi in SIZE_BUCKETS:
            if size >= lo and (hi is None or size < hi):
                sizes[name][0] += 1
                sizes[name][1] += size
                break
        age_days = (now - int(row.get("ingestTime", now) or now)) / 86400
        for name, days in AGE_BUCKETS:
            if days is None or age_days <= days:
                ages[name][0] += 1
                ages[name][1] += size
                break
        leaf = (row.get("objectPath") or row.get("urlName", "")).rsplit("/", 1)[-1]
        ext = leaf.rsplit(".", 1)[-1].lower() if "." in leaf.strip(".") else "(none)"
        e = exts.setdefault(ext, [0, 0])
        e[0] += 1
        e[1] += size
        if i % 50000 == 0:
            print(f"  {i:,} objects read...", file=sys.stderr)

    deleted = None
    if not args.no_deleted:
        since = int((now - args.deleted_days * 86400) * 1000)
        deleted = [0, 0]
        for row in client.operations(transactions=["delete", "purge"], start_ms=since,
                                     page=args.page_size):
            deleted[0] += 1
            deleted[1] += int(row.get("size", 0) or 0)

    top = sorted(exts.items(), key=lambda kv: kv[1][1], reverse=True)[:args.top]
    report = {
        "generated": datetime.now().astimezone().isoformat(timespec="seconds"),
        "namespace": client.namespace, "query": query,
        "total": {"objects": total[0], "bytes": total[1]},
        "by_size": [{"bucket": k, "objects": v[0], "bytes": v[1]} for k, v in sizes.items()],
        "by_age": [{"ingested": k, "objects": v[0], "bytes": v[1]} for k, v in ages.items()],
        "by_extension": [{"extension": k, "objects": v[0], "bytes": v[1]} for k, v in top],
    }
    if deleted is not None:
        report["deleted"] = {"days": args.deleted_days, "records": deleted[0], "bytes": deleted[1]}

    if args.format == "json":
        text = json.dumps(report, indent=2) + "\n"
    else:
        lines = [f"Namespace {client.namespace or '(all)'}: {total[0]:,} objects, {human(total[1])}", ""]
        for title, key, label in (("By size", "by_size", "bucket"), ("By ingest age (not cumulative)", "by_age",
                                  "ingested"), (f"Top {args.top} extensions by bytes", "by_extension", "extension")):
            lines.append(title)
            for r in report[key]:
                noun = "object " if r["objects"] == 1 else "objects"
                lines.append(f"  {r[label]:<16} {r['objects']:>12,} {noun}  {human(r['bytes']):>12}")
            lines.append("")
        if deleted is not None:
            lines.append(f"Deleted or purged in the last {args.deleted_days} days: "
                         f"{deleted[0]:,} records, {human(deleted[1])}")
        text = "\n".join(lines) + "\n"
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"report written to {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


# --- Command line --------------------------------------------------------------------------------

def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    g = common.add_argument_group("connection")
    g.add_argument("--env-file", help=f"settings file of HCP_* lines (default {DEFAULT_ENV} if it exists)")
    g.add_argument("--domain", help="HCP domain, e.g. hcp.example.com (HCP_DOMAIN)")
    g.add_argument("--tenant", help="tenant name (HCP_TENANT)")
    g.add_argument("--namespace", help="namespace name; omit to search the whole tenant (HCP_NAMESPACE)")
    g.add_argument("--user", help="tenant user with search permission (HCP_USER)")
    g.add_argument("--hash", choices=["md5", "sha256"],
                   help="the account's password hash scheme (HCP_HASH, default md5)")
    g.add_argument("--ca-file", help="CA certificates to trust for HCP's certificate (HCP_CA_FILE)")
    g.add_argument("--insecure", action="store_true", help="don't verify HCP's certificate (testing only)")
    g.add_argument("--timeout", type=int, default=300, help="seconds per request (default 300)")
    g.add_argument("-v", "--verbose", action="store_true", help="print each request")
    o = common.add_argument_group("output")
    o.add_argument("--format", choices=["table", "json", "csv", "ndjson"], default="table")
    o.add_argument("-o", "--output", help="write to this file instead of standard output")
    o.add_argument("--max", type=int, help="stop after this many results")
    o.add_argument("--page-size", type=int, default=1000, help=f"results per request, up to {MAX_PAGE}")

    criteria = argparse.ArgumentParser(add_help=False)
    c = criteria.add_argument_group("criteria (combined with AND)")
    c.add_argument("--name", help='object name pattern with * wildcards, e.g. "*.pdf" or "report-*"')
    c.add_argument("--path", help="only objects under this folder, e.g. /reports/2026")
    c.add_argument("--size-min", type=parse_size, help="minimum size, e.g. 100MB")
    c.add_argument("--size-max", type=parse_size, help="maximum size, e.g. 1G")
    c.add_argument("--ingested-after", type=parse_time, help="date/time or age, e.g. 2026-01-01 or 7d")
    c.add_argument("--ingested-before", type=parse_time, help="date/time or age")
    c.add_argument("--custom-metadata", metavar="TEXT",
                   help="words or a phrase in the custom metadata, e.g. INV-4242 or 'Acme Test'")
    c.add_argument("--custom-metadata-element", metavar="ELEMENT=VALUE",
                   help="an element with a one-word value, e.g. department=finance")
    c.add_argument("--query", help="extra raw MQE criteria; use + for each required term, e.g. '+hold:true'")

    p = argparse.ArgumentParser(prog="hcp-mqe-search", description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("objects", parents=[common, criteria], help="find current objects")
    s.add_argument("--count", action="store_true", help="print only the number of matches")
    s.add_argument("--sort", choices=["size", "ingestTime", "objectPath"], help="sort results by")
    s.add_argument("--order", choices=["asc", "desc"], default="asc")

    s = sub.add_parser("operations", parents=[common], help="list create, delete, purge and prune records")
    s.add_argument("--type", action="append", choices=TRANSACTIONS,
                   help="record type (repeatable; default all)")
    s.add_argument("--since", type=parse_time, help="date/time or age, e.g. 2026-11-01 or 30d")
    s.add_argument("--until", type=parse_time, help="date/time or age")
    s.add_argument("--path", action="append", help="only records under this folder (repeatable)")

    s = sub.add_parser("report", parents=[common, criteria], help="summarize a namespace in one pass")
    s.add_argument("--top", type=int, default=15, help="extensions to list (default 15)")
    s.add_argument("--deleted-days", type=int, default=30, help="deleted-objects window (default 30)")
    s.add_argument("--no-deleted", action="store_true", help="skip the deleted-objects count")

    args = p.parse_args(argv)
    if not 1 <= args.page_size <= MAX_PAGE:
        p.error(f"--page-size must be 1 to {MAX_PAGE}")
    if args.command == "report":
        if args.format not in ("table", "json"):
            p.error("report supports --format table or json")
    if args.insecure:
        print("warning: not verifying HCP's certificate", file=sys.stderr)

    try:
        client = MQEClient(settings(args), insecure=args.insecure, timeout=args.timeout, verbose=args.verbose)
        return {"objects": cmd_objects, "operations": cmd_operations, "report": cmd_report}[args.command](client, args)
    except HCPError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
