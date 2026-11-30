#!/usr/bin/env python3
"""Fetch CRM/ERP records, merge clients, print JSON or serve GET /result."""

import argparse
import collections
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
from urllib.request import Request, urlopen

API_BASE = os.getenv("TASK_API_BASE", "https://test.ooobs.ru/api/v3")
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def fetch_all(source, token):
    """Fetch every page and verify that no source records were omitted."""
    items = []
    page = 1
    total_pages = None
    expected_total = None
    while total_pages is None or page <= total_pages:
        request = Request(
            f"{API_BASE}/{source}?page={page}",
            headers={"X-Auth-Token": token, "Accept": "application/json"},
        )
        with urlopen(request, timeout=30) as response:
            payload = json.load(response)
        if payload["page"] != page:
            raise ValueError(f"{source}: unexpected page {payload['page']}")
        if total_pages is None:
            total_pages = payload["total_pages"]
            expected_total = payload["total"]
        elif payload["total_pages"] != total_pages or payload["total"] != expected_total:
            raise ValueError(f"{source}: pagination metadata changed during fetch")
        items.extend(payload["items"])
        page += 1
    if len(items) != expected_total:
        raise ValueError(f"{source}: got {len(items)} records, expected {expected_total}")
    return items


def normalize_phone(value):
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 10:
        digits = "7" + digits
    elif len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    if len(digits) != 11 or not digits.startswith("7"):
        return None
    return "+" + digits


def normalize_email(value):
    email = str(value or "").strip().lower()
    return email if EMAIL_RE.fullmatch(email) else None


def prepare_records(crm_items, erp_items):
    records = []
    dropped = 0
    for item in crm_items:
        phone = normalize_phone(item.get("phone"))
        email = normalize_email(item.get("email"))
        is_spam = str(item.get("status", "")).strip().lower() == "spam"
        if is_spam or not (phone or email):
            dropped += 1
            continue
        records.append({
            "key": f"crm:{item['id']}",
            "source": "crm",
            "name": item["name"],
            "phones": {phone} if phone else set(),
            "emails": {email} if email else set(),
            "amount": item.get("amount") or 0,
            "timestamp": item["updated_at"],
        })
    for item in erp_items:
        contacts = item.get("contacts") or {}
        phones = {
            phone for value in contacts.get("phones") or []
            if (phone := normalize_phone(value)) is not None
        }
        emails = {
            email for value in contacts.get("emails") or []
            if (email := normalize_email(value)) is not None
        }
        if not (phones or emails):
            dropped += 1
            continue
        records.append({
            "key": f"erp:{item['code']}",
            "source": "erp",
            "name": item["full_name"],
            "phones": phones,
            "emails": emails,
            "amount": item.get("balance") or 0,
            "timestamp": item["changed"],
        })
    return records, dropped


def contacts_of(record):
    return (
        {("phone", value) for value in record["phones"]}
        | {("email", value) for value in record["emails"]}
    )


def connected_groups(records, ignored=frozenset()):
    """Return connected components using union-find and contact ownership."""
    parent = list(range(len(records)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left, right):
        left, right = find(left), find(right)
        if left != right:
            parent[right] = left

    owner = {}
    for index, record in enumerate(records):
        for contact in contacts_of(record) - set(ignored):
            if contact in owner:
                union(index, owner[contact])
            else:
                owner[contact] = index

    groups = collections.defaultdict(list)
    for index in range(len(records)):
        groups[find(index)].append(index)
    return list(groups.values())


def find_shared_contacts(records):
    """A contact is shared if, without it, it still links 3+ distinct components."""
    contact_users = collections.defaultdict(list)
    for index, record in enumerate(records):
        for contact in contacts_of(record):
            contact_users[contact].append(index)

    shared = set()
    for contact, indices in contact_users.items():
        if len(indices) < 3:
            continue
        subset = [records[index] for index in indices]
        if len(connected_groups(subset, ignored={contact})) >= 3:
            shared.add(contact)
    return shared


def timestamp_key(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def build_result(crm_items, erp_items):
    records, dropped = prepare_records(crm_items, erp_items)
    shared = find_shared_contacts(records)
    shared_phones = {value for kind, value in shared if kind == "phone"}
    shared_emails = {value for kind, value in shared if kind == "email"}
    groups = connected_groups(records, ignored=shared)

    clients = []
    for group in groups:
        members = [records[index] for index in group]
        newest = max(members, key=lambda r: (timestamp_key(r["timestamp"]), r["key"]))
        phones = set().union(*(r["phones"] for r in members)) - shared_phones
        emails = set().union(*(r["emails"] for r in members)) - shared_emails
        clients.append({
            "name": newest["name"],
            "phones": sorted(phones),
            "emails": sorted(emails),
            "amount": sum(r["amount"] for r in members),
            "sources": sorted({r["source"] for r in members}),
        })

    clients.sort(key=lambda c: (c["name"], c["phones"], c["emails"]))
    return {
        "clients": clients,
        "stats": {
            "crm_fetched": len(crm_items),
            "erp_fetched": len(erp_items),
            "records_dropped": dropped,
            "duplicates_merged": len(records) - len(groups),
            "unique_clients": len(clients),
        },
    }


def calculate():
    token = os.environ.get("TASK_API_TOKEN")
    if not token:
        raise RuntimeError("Set TASK_API_TOKEN in the environment; do not hardcode the token")
    crm_items = fetch_all("crm", token)
    erp_items = fetch_all("erp", token)
    return build_result(crm_items, erp_items)


class ResultHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            status, payload = 200, {"status": "ok"}
        elif path == "/result":
            try:
                status, payload = 200, calculate()
            except Exception as error:
                status, payload = 502, {"error": str(error)}
        else:
            status, payload = 404, {"error": "not found"}
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} - {fmt % args}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", help="Write result to this JSON file instead of serving HTTP")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8000")))
    args = parser.parse_args()
    if args.output:
        result = calculate()
        with open(args.output, "w", encoding="utf-8") as file:
            json.dump(result, file, ensure_ascii=False, indent=2, allow_nan=False)
            file.write("\n")
        print(json.dumps(result["stats"], ensure_ascii=False))
    else:
        ThreadingHTTPServer((args.host, args.port), ResultHandler).serve_forever()


if __name__ == "__main__":
    main()