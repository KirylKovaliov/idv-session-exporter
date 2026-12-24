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
import re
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
# Workflows read per request, the server accepts less than 1024.
PAGE_SIZE = 256
RETRIES = 3
# One bad session (no workflow, invalid data) makes the server fail a whole export request with one of these statuses.
BAD_DATA_STATUSES = (400, 500)
LIST_LIMIT_ERROR = "Limit for export session operation"


class ApiError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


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

    def get(self, path: str) -> bytes:
        return self.request("GET", path)[0]

    def post(self, path: str, body: dict, auth: bool = True) -> tuple[bytes, dict]:
        return self.request("POST", path, body, auth)

    def request(
        self, method: str, path: str, body: dict | None = None, auth: bool = True, timeout: int = 600
    ) -> tuple[bytes, dict]:
        payload = None if body is None else json.dumps(body).encode()
        attempt = 0
        relogged = False
        while True:
            headers = {"Content-Type": "application/json"}
            if auth:
                headers["Authorization"] = self.authorization
            request = Request(self.url + path, data=payload, headers=headers, method=method)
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
                    raise ApiError(f"{method} {path} -> HTTP {err.code}: {detail}", err.code) from None
            except (URLError, TimeoutError, ConnectionError) as err:
                if attempt >= RETRIES:
                    raise ApiError(f"{method} {path} failed: {err}") from None
            attempt += 1
            time.sleep(2**attempt)


def parse_date(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def search_body(conditions: list[dict], any_of: list[dict] | None = None) -> dict:
    groups = [{"op": "$and", "conditions": [{"field": "status", "op": "$eq", "value": NOT_COMPLETED}, *conditions]}]
    if any_of:
        groups.append({"op": "$or", "conditions": any_of})
    return {
        "filter": {"op": "$and", "groups": groups},
        "sort": [{"field": "createdAt", "direction": "asc"}],
    }


def list_sessions(
    client: Client,
    conditions: list[dict],
    start: datetime,
    end: datetime,
    any_of: list[dict] | None = None,
) -> dict[str, dict]:
    """Return {session id: CSV row} of the NOT_COMPLETED sessions that match, filtered by the database.

    The CSV export returns ids and dates only, sessions are not read, so a bad one does not break it.
    It is limited in size, a period with too many sessions is split in two.
    """
    period = [
        {"field": "createdAt", "op": "$gte", "value": start.strftime("%Y-%m-%dT%H:%M:%S.%f")},
        {"field": "createdAt", "op": "$lt", "value": end.strftime("%Y-%m-%dT%H:%M:%S.%f")},
    ]
    body = {
        **search_body(conditions + period, any_of),
        "items": {"fields": ["created_at", "updated_at"], "properties": []},
    }
    try:
        data, _ = client.post("/api/sessions/export", body)
    except ApiError as err:
        middle = start + (end - start) / 2
        if LIST_LIMIT_ERROR not in str(err) or middle in (start, end):
            raise
        return {
            **list_sessions(client, conditions, start, middle, any_of),
            **list_sessions(client, conditions, middle, end, any_of),
        }
    return {row["_id"]: row for row in csv.DictReader(io.StringIO(data.decode("utf-8")))}


def list_workflows(client: Client) -> dict[str, str]:
    """Return {workflow id: name}."""
    names: dict[str, str] = {}
    skip = 0
    while True:
        query = f"skip={skip}&limit={PAGE_SIZE}&includeBroken=true&extended=false"
        items = json.loads(client.get(f"/api/workflows?{query}")).get("items") or []
        if not items:
            return names
        names.update({item["id"]: item.get("name") or item["id"] for item in items})
        skip += len(items)


def fetch_sessions(client: Client, workflow_ids: list[str], older_than_hours: float) -> tuple[list[dict], int]:
    """Return NOT_COMPLETED sessions idle for longer than the threshold and the number of skipped fresh ones."""
    conditions = [{"field": "workflow.id", "op": "$in", "value": workflow_ids}] if workflow_ids else []
    now = datetime.now(timezone.utc)
    threshold = now - timedelta(hours=older_than_hours)
    start, end = datetime(2000, 1, 1), now.replace(tzinfo=None) + timedelta(days=1)

    print("Counting sessions on the server...", file=sys.stderr)
    found = list_sessions(client, conditions, start, end)
    with_document = list_sessions(
        client,
        conditions,
        start,
        end,
        any_of=[
            {"field": "files.type", "op": "$eq", "value": DOCUMENT_FILE_TYPE},
            {"field": "cards.type", "op": "$eq", "value": DOCUMENT_CARD_TYPE},
        ],
    )
    empty = list_sessions(
        client,
        conditions + [{"field": "files.0", "op": "$nexists"}, {"field": "cards.0", "op": "$nexists"}],
        start,
        end,
    )

    names = list_workflows(client)
    workflow_of: dict[str, str] = {}
    for workflow_id in workflow_ids or list(names):
        only = [{"field": "workflow.id", "op": "$eq", "value": workflow_id}]
        workflow_of.update(dict.fromkeys(list_sessions(client, only, start, end), workflow_id))

    sessions: list[dict] = []
    fresh = 0
    for session_id, row in found.items():
        last_activity = row.get("field_updated_at") or row["field_created_at"]
        if older_than_hours > 0 and parse_date(last_activity) > threshold:
            fresh += 1
            continue
        if session_id in with_document:
            category = WITH_DOCUMENT
        else:
            category = JUNK_EMPTY if session_id in empty else JUNK_NO_DOCUMENT
        workflow_id = workflow_of.get(session_id)
        sessions.append(
            {
                "id": session_id,
                "createdAt": row["field_created_at"],
                "updatedAt": row.get("field_updated_at"),
                "workflowId": workflow_id,
                "workflowName": names.get(workflow_id) if workflow_id else None,
                "category": category,
                "package": None,
            }
        )
    return sessions, fresh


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

    # Grouped by id: different workflows may have the same name.
    by_workflow: dict[str, Counter] = {}
    names: dict[str, str] = {}
    for session in sessions:
        workflow_id = session["workflowId"] or "unknown"
        names[workflow_id] = session["workflowName"] or "unknown"
        by_workflow.setdefault(workflow_id, Counter())[session["category"]] += 1
    if by_workflow:
        width = max(len("Workflow ID"), *(len(workflow_id) for workflow_id in by_workflow))
        print(f"\n  {'Workflow ID':<{width}} {'Workflow':<40} {'total':>8} {'document':>9} {'junk':>8}")
        for workflow_id, counts in sorted(by_workflow.items(), key=lambda item: -sum(item[1].values())):
            total = sum(counts.values())
            junk = total - counts[WITH_DOCUMENT]
            name = names[workflow_id][:40]
            print(f"  {workflow_id:<{width}} {name:<40} {total:>8} {counts[WITH_DOCUMENT]:>9} {junk:>8}")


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


def workflow_folder(session: dict) -> str:
    """Folder name of a workflow: its name for people, its id to keep namesakes apart."""
    if not session["workflowId"]:
        return "unknown"
    # The name comes from the server, it must not be able to leave the output directory.
    name = re.sub(r"[^\w.-]+", "_", session["workflowName"] or "").strip("._")[:60]
    return f"{name}_{session['workflowId']}" if name else session["workflowId"]


def export_packages(client: Client, sessions: list[dict], run_dir: Path, batch_size: int) -> tuple[list, list, list]:
    """Export the sessions, return the ids not exported, the ones with missing files and the bad ones."""
    missing: list[str] = []
    incomplete: list[str] = []
    broken: list[dict] = []
    by_id = {s["id"]: s for s in sessions}
    folders: dict[str, list[str]] = {}
    for session in sessions:
        folders.setdefault(workflow_folder(session), []).append(session["id"])
    queue = [
        (folder, ids[i : i + batch_size])
        for folder, ids in folders.items()
        for i in range(0, len(ids), batch_size)
    ]
    queue.reverse()
    numbers: Counter = Counter()
    while queue:
        folder, ids = queue.pop()  # ids are never empty: an empty list would export every session
        try:
            data, headers = client.post("/api/v1/export", {"items": [{"type": "sessions", "ids": ids}]})
            if "export-password" in headers:
                raise ApiError("The server encrypts exports (newer than 3.10), this script does not support that")
            exported, without_files = inspect_package(data, ids)
        except (ApiError, zipfile.BadZipFile, KeyError) as err:
            if isinstance(err, ApiError) and err.status in BAD_DATA_STATUSES:
                if len(ids) > 1:  # split until the bad sessions are isolated
                    middle = len(ids) // 2
                    queue += [(folder, ids[middle:]), (folder, ids[:middle])]
                    continue
                broken.append({"id": ids[0], "error": str(err)})
            print(f"  FAILED {len(ids)} sessions: {err}", file=sys.stderr)
            missing.extend(ids)
            continue

        numbers[folder] += 1
        name = f"{folder}/sessions-{numbers[folder]:04d}.idv"
        (run_dir / folder).mkdir(exist_ok=True)
        partial = run_dir / f"{name}.part"
        partial.write_bytes(data)
        partial.replace(run_dir / name)
        for session_id in exported:
            by_id[session_id]["package"] = name
        missing.extend(i for i in ids if i not in exported)
        incomplete.extend(without_files)
        print(f"  {name}: {len(exported)} sessions, {len(data) / 1024 / 1024:.1f} MB")
    return missing, incomplete, broken


def write_report(
    run_dir: Path, sessions: list[dict], fresh: int, broken: list, missing: list, incomplete: list
) -> None:
    columns = list(sessions[0].keys()) if sessions else []
    with open(run_dir / "sessions.csv", "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()
        writer.writerows(sessions)
    report = {
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "total": len(sessions),
        "byCategory": Counter(s["category"] for s in sessions),
        "skippedActive": fresh,
        "failed": broken,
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
    parser.add_argument(
        "--batch-size", type=int, default=10, help=f"Sessions per package, 1-{MAX_BATCH_SIZE} (default: 10)"
    )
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
    missing, incomplete, broken = export_packages(client, selected, run_dir, args.batch_size)
    write_report(run_dir, sessions, fresh, broken, missing, incomplete)

    print(f"\nExported {len(selected) - len(missing)} of {len(selected)}. Report: {run_dir / 'report.json'}")
    if missing:
        print(f"Not exported: {len(missing)} sessions, see report.json", file=sys.stderr)
    if incomplete:
        print(f"Exported with missing files: {len(incomplete)} sessions, see report.json", file=sys.stderr)
    return 2 if missing or incomplete else 0


if __name__ == "__main__":
    sys.exit(main())
