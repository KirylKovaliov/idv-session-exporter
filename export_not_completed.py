#!/usr/bin/env python3
"""Find NOT_COMPLETED sessions on IDV 3.10, print statistics and export them to .idv packages.

Only the standard library is used. The packages are NOT encrypted and hold personal data.

Examples:
    python3 export_not_completed.py --url https://idv.example.com --apikey "$KEY" --dry-run
    python3 export_not_completed.py --url https://idv.example.com --username admin -o ./output
"""

from __future__ import annotations

import argparse
import csv
import getpass
import io
import json
import os
import ssl
import sys
import time
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

NOT_COMPLETED = 0
DOCUMENT_FILE_TYPE = "REGULA_DOC_READER"
DOCUMENT_CARD_TYPE = "DOCUMENT"

WITH_DOCUMENT = "with_document"
JUNK_EMPTY = "junk_empty"
JUNK_NO_DOCUMENT = "junk_no_document"

# The server lists at most 100 sessions per export request and silently drops the rest.
MAX_BATCH_SIZE = 100
PAGE_SIZE = 200
RETRIES = 3


class ApiError(Exception):
    pass


class Client:
    def __init__(self, url: str, apikey: str | None, username: str | None, password: str | None, insecure: bool):
        self.url = url.rstrip("/")
        self.apikey = apikey
        self.username = username
        self.password = password
        self.context = ssl._create_unverified_context() if insecure else None
        self.authorization = f"ApiKey {apikey}" if apikey else None
        if not apikey:
            self.login()

    def login(self) -> None:
        body = {"username": self.username, "password": self.password}
        data, _ = self.post("/api/login", body, auth=False)
        token = json.loads(data)
        self.authorization = f"Bearer {token.get('access_token') or token.get('accessToken')}"

    def post(self, path: str, body: dict, auth: bool = True, timeout: int = 600) -> tuple[bytes, dict]:
        payload = json.dumps(body).encode()
        attempt = 0
        relogged = False
        while True:
            headers = {"Content-Type": "application/json"}
            if auth:
                headers["Authorization"] = self.authorization
            request = Request(self.url + path, data=payload, headers=headers, method="POST")
            try:
                with urlopen(request, timeout=timeout, context=self.context) as response:
                    return response.read(), {k.lower(): v for k, v in response.headers.items()}
            except HTTPError as err:
                if err.code == 401 and auth and not self.apikey and not relogged:
                    relogged = True
                    self.login()
                    continue
                detail = err.read().decode(errors="replace")[:500]
                if err.code not in (429, 502, 503, 504) or attempt >= RETRIES:
                    raise ApiError(f"POST {path} -> HTTP {err.code}: {detail}") from None
            except (URLError, TimeoutError, ConnectionError) as err:
                if attempt >= RETRIES:
                    raise ApiError(f"POST {path} failed: {err}") from None
            attempt += 1
            time.sleep(2**attempt)


def parse_date(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def classify(session: dict) -> str:
    files = session.get("files") or []
    cards = session.get("cards") or []
    if any(f.get("type") == DOCUMENT_FILE_TYPE for f in files) or any(
        c.get("type") == DOCUMENT_CARD_TYPE for c in cards
    ):
        return WITH_DOCUMENT
    if files or cards or session.get("attachments"):
        return JUNK_NO_DOCUMENT
    return JUNK_EMPTY


def fetch_sessions(client: Client, workflow_ids: list[str], older_than_hours: float) -> tuple[list[dict], int]:
    """Return NOT_COMPLETED sessions idle for longer than the threshold, and the number of skipped fresh ones."""
    conditions = [{"field": "status", "op": "$eq", "value": NOT_COMPLETED}]
    if workflow_ids:
        conditions.append({"field": "workflow.id", "op": "$in", "value": workflow_ids})
    body = {
        "filter": {"op": "$and", "groups": [{"op": "$and", "conditions": conditions}]},
        "sort": [{"field": "createdAt", "direction": "asc"}],
    }
    threshold = datetime.now(timezone.utc) - timedelta(hours=older_than_hours)

    sessions: dict[str, dict] = {}
    fresh: set[str] = set()
    skip = 0
    while True:
        data, _ = client.post(f"/api/sessions/search?skip={skip}&limit={PAGE_SIZE}&force=true", body)
        page = json.loads(data)
        items = page.get("items") or []
        if not items:
            break
        for item in items:
            last_activity = item.get("updatedAt") or item.get("createdAt")
            if older_than_hours > 0 and last_activity and parse_date(last_activity) > threshold:
                fresh.add(item["id"])
                continue
            # Keep only what the report needs, a full session can be large.
            sessions[item["id"]] = {
                "id": item["id"],
                "shortId": item.get("shortId"),
                "createdAt": item.get("createdAt"),
                "updatedAt": item.get("updatedAt"),
                "currentStep": item.get("currentStep"),
                "workflowId": (item.get("workflow") or {}).get("id"),
                "workflowName": (item.get("workflow") or {}).get("name"),
                "category": classify(item),
                "files": len(item.get("files") or []) + len(item.get("attachments") or []),
                "package": None,
            }
        skip += len(items)
        print(f"\rRead {skip} of {page.get('count', '?')} sessions", end="", file=sys.stderr, flush=True)
    print(file=sys.stderr)
    return list(sessions.values()), len(fresh)


def print_statistics(sessions: list[dict], fresh: int, older_than_hours: float) -> None:
    totals = Counter(s["category"] for s in sessions)
    junk = totals[JUNK_EMPTY] + totals[JUNK_NO_DOCUMENT]

    def share(number: int) -> str:
        return f"{number:>8}  {number / len(sessions) * 100 if sessions else 0:5.1f}%"

    print("\nNOT_COMPLETED sessions")
    print(f"  Total                      {share(len(sessions))}")
    print(f"  With a document            {share(totals[WITH_DOCUMENT])}")
    print(f"  Junk (started, abandoned)  {share(junk)}")
    print(f"    - no data at all         {share(totals[JUNK_EMPTY])}")
    print(f"    - has data, no document  {share(totals[JUNK_NO_DOCUMENT])}")
    if fresh:
        print(f"  Not counted: {fresh} sessions active in the last {older_than_hours:g} h")

    by_workflow: dict[str, Counter] = {}
    for session in sessions:
        name = session["workflowName"] or session["workflowId"] or "unknown"
        by_workflow.setdefault(name, Counter())[session["category"]] += 1
    if by_workflow:
        print(f"\n  {'Workflow':<40} {'total':>8} {'document':>9} {'junk':>8}")
        for name, counts in sorted(by_workflow.items(), key=lambda item: -sum(item[1].values())):
            total = sum(counts.values())
            print(f"  {name[:40]:<40} {total:>8} {counts[WITH_DOCUMENT]:>9} {total - counts[WITH_DOCUMENT]:>8}")


def inspect_package(data: bytes, requested: list[str]) -> tuple[set[str], list[str]]:
    """Return the ids of sessions inside the package and of those whose files are incomplete."""
    with zipfile.ZipFile(io.BytesIO(data)) as outer:
        if any(info.flag_bits & 0x1 for info in outer.infolist()):
            raise ApiError("The server returned an encrypted package, is it really version 3.10?")
        with zipfile.ZipFile(io.BytesIO(outer.read("package.zip"))) as package:
            names = set(package.namelist())
            items = json.loads(package.read("sessions.json"))["items"]
    exported: set[str] = set()
    incomplete: list[str] = []
    for item in items:
        session_id = item.get("id") or item.get("_id")
        exported.add(session_id)
        if any(f"sessions/{session_id}/{file['id']}" not in names for file in item.get("files") or []):
            incomplete.append(session_id)
    return exported & set(requested), incomplete


def export_packages(client: Client, sessions: list[dict], run_dir: Path, batch_size: int) -> tuple[list, list]:
    missing: list[str] = []
    incomplete: list[str] = []
    batches = [sessions[i : i + batch_size] for i in range(0, len(sessions), batch_size)]
    for number, batch in enumerate(batches, start=1):
        ids = [s["id"] for s in batch]  # never empty: an empty list would export every session
        name = f"sessions-{number:04d}.idv"
        try:
            data, headers = client.post("/api/v1/export", {"items": [{"type": "sessions", "ids": ids}]})
            if "export-password" in headers:
                raise ApiError("The server encrypts exports (newer than 3.10), this script does not support that")
            exported, broken = inspect_package(data, ids)
        except (ApiError, zipfile.BadZipFile, KeyError) as err:
            print(f"  [{number}/{len(batches)}] FAILED: {err}", file=sys.stderr)
            missing.extend(ids)
            continue

        partial = run_dir / f"{name}.part"
        partial.write_bytes(data)
        partial.replace(run_dir / name)
        for session in batch:
            if session["id"] in exported:
                session["package"] = name
        missing.extend(i for i in ids if i not in exported)
        incomplete.extend(broken)
        print(f"  [{number}/{len(batches)}] {name}: {len(exported)} sessions, {len(data) / 1024 / 1024:.1f} MB")
    return missing, incomplete


def write_report(run_dir: Path, sessions: list[dict], fresh: int, missing: list, incomplete: list) -> None:
    columns = list(sessions[0].keys())
    with open(run_dir / "sessions.csv", "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()
        writer.writerows(sessions)
    report = {
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "total": len(sessions),
        "byCategory": Counter(s["category"] for s in sessions),
        "skippedActive": fresh,
        "notExported": missing,
        "exportedWithMissingFiles": incomplete,
    }
    (run_dir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Statistics and .idv export of NOT_COMPLETED IDV 3.10 sessions")
    parser.add_argument("--url", required=True, help="Backoffice URL, e.g. https://idv.example.com")
    parser.add_argument("--apikey", default=os.getenv("IDV_API_KEY"), help="API key (or env IDV_API_KEY)")
    parser.add_argument("--username", default=os.getenv("IDV_USERNAME"), help="User name (or env IDV_USERNAME)")
    parser.add_argument("--password", default=os.getenv("IDV_PASSWORD"), help="Password (env IDV_PASSWORD or prompt)")
    parser.add_argument("-o", "--output", default="output", help="Output directory (default: ./output)")
    parser.add_argument("--workflow-id", action="append", default=[], help="Only this workflow, repeatable")
    parser.add_argument(
        "--older-than-hours",
        type=float,
        default=24,
        help="Skip sessions active more recently, they may still be in progress (default: 24, 0 disables)",
    )
    parser.add_argument("--include-junk", action="store_true", help="Export junk sessions too")
    parser.add_argument("--batch-size", type=int, default=20, help=f"Sessions per package, 1-{MAX_BATCH_SIZE}")
    parser.add_argument("--dry-run", action="store_true", help="Statistics only, no export")
    parser.add_argument("--insecure", action="store_true", help="Do not verify the TLS certificate")
    args = parser.parse_args(argv)
    if not args.apikey and not args.username:
        parser.error("pass --apikey, or --username with a password")
    if not 1 <= args.batch_size <= MAX_BATCH_SIZE:
        parser.error(f"--batch-size must be between 1 and {MAX_BATCH_SIZE}")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.apikey and not args.password:
        args.password = getpass.getpass("Password: ")

    try:
        client = Client(args.url, args.apikey, args.username, args.password, args.insecure)
        sessions, fresh = fetch_sessions(client, args.workflow_id, args.older_than_hours)
    except ApiError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1

    print_statistics(sessions, fresh, args.older_than_hours)
    if args.dry_run or not sessions:
        return 0

    os.umask(0o077)  # the output holds unencrypted personal data
    run_dir = Path(args.output) / datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir.mkdir(parents=True)
    (run_dir / ".gitignore").write_text("*\n", encoding="utf-8")

    selected = [s for s in sessions if args.include_junk or s["category"] == WITH_DOCUMENT]
    print(f"\nExporting {len(selected)} sessions to {run_dir}")
    missing, incomplete = export_packages(client, selected, run_dir, args.batch_size)
    write_report(run_dir, sessions, fresh, missing, incomplete)

    print(f"\nExported {len(selected) - len(missing)} of {len(selected)}. Report: {run_dir / 'report.json'}")
    if missing:
        print(f"Not exported: {len(missing)} sessions, see report.json", file=sys.stderr)
    if incomplete:
        print(f"Exported with missing files: {len(incomplete)} sessions, see report.json", file=sys.stderr)
    return 2 if missing or incomplete else 0


if __name__ == "__main__":
    sys.exit(main())
