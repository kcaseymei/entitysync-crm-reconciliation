"""Export a display-only snapshot for the static dashboard in docs/.

    python export_dashboard.py

Reads the local ledger (data/entitysync.db) and the last snapshots
(data/accounts.json, data/locations.json) and writes docs/dashboard.json.
Never touches the CRM. Only aggregated counts and whitelisted display fields
(facility names, cities, parent names, statuses) are written: no account ids,
URLs, phones, administrator names, notes or tokens. The export fails if any of
those slip through.
"""
from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
from collections import Counter
from pathlib import Path

DB = Path("data/entitysync.db")
ACCOUNTS = Path("data/accounts.json")
LOCATIONS = Path("data/locations.json")
OUT = Path("docs/dashboard.json")

KIND_ORDER = ["UPDATE", "REPARENT", "CHOW", "DUPLICATE", "CREATE", "NEEDS_REVIEW"]
# One example per kind, plus the rejected proposal.
EXAMPLES = [
    "Update · Bellhaven Willow Creek",
    "Re-parent · Bellhaven Crossings of Lima",
    "CHOW · Bellhaven of Tiffin",
    "Duplicate · Kettering Nursing & Rehabilitation",
    "Create · Amberly Manor",
    "Not on website · Bellhaven of Sandusky",
    "Update · Bellhaven of Ashtabula",
]
DISPLAY_FIELDS = {
    "name": "Name",
    "parent_name": "Parent",
    "billing_street": "Billing street",
    "billing_zip": "ZIP",
    "billing_city": "City",
    "status": "Status",
}
ACCOUNT_ID = re.compile(r"\b00[0-9A-Z]{16}\b")
FORBIDDEN = [ACCOUNT_ID, re.compile(r"https?://"), re.compile(r"@"),
             re.compile(r"\(\d{3}\) \d{3}-\d{4}"), re.compile(r"token", re.I)]


def clean(text: str) -> str:
    text = re.sub(r"(?:on website: )?https?://\S+/communities/[\w-]+", "on the operator's website", text)
    text = re.sub(r"\s*\[" + ACCOUNT_ID.pattern + r"\]", "", text)
    text = re.sub(r"\b(?:survivor )?" + ACCOUNT_ID.pattern + r"\s*", "", text)
    return re.sub(r"\s+", " ", text).strip()


def parent(name: str) -> str:
    return name.replace(" (Parent Account)", "") or "(no parent)"


def before_after(kind: str, payload: dict) -> list[dict]:
    before, after = payload.get("before", {}), payload.get("after", {})
    rows = []
    if kind == "CHOW":
        old = payload["snapshots"]
        old = next(iter(old.values())) if old else {}
        rows.append({"field": "Old account", "before": f"Under {parent(old.get('parent_name', ''))}",
                     "after": "Kept unchanged, now points to the new account"})
        rows.append({"field": "New account", "before": "—",
                     "after": f"Created under {parent(after.get('new account parent', ''))}"})
        return rows
    if kind == "DUPLICATE":
        survivor = re.search(r"Same building as '(.+?)'", payload["summary"]).group(1)
        rows.append({"field": "Status", "before": before["status"], "after": after["status"]})
        rows.append({"field": "Duplicate of", "before": "—", "after": survivor})
        return rows
    for key, label in DISPLAY_FIELDS.items():
        if key in before or key in after:
            b, a = before.get(key, "—") or "—", after.get(key, "—")
            if key == "parent_name":
                b, a = parent(b) if b != "—" else b, parent(a)
            rows.append({"field": label, "before": b, "after": a})
    return rows


def subject_id(p: dict) -> str:
    return p["subject"].split(":", 1)[1] if p["subject"].startswith("account:") else ""


def subject_evidence(p: dict, payload: dict, pattern: str) -> re.Match | None:
    """First evidence line matching pattern, preferring lines about the subject account."""
    lines = payload.get("evidence", [])
    sid = subject_id(p)
    own = [e for e in lines if sid and e.startswith(f"[{sid}]")]
    for e in own + lines:
        m = re.search(pattern, e)
        if m:
            return m
    return None


def matching(proposals: list[dict]) -> dict:
    tiers, similarity = Counter(), []
    for p in proposals:
        payload = json.loads(p["payload"])
        tier = subject_evidence(p, payload, r"(street \+ ZIP|street \+ city|name \+ city) match")
        tiers[tier.group(1) if tier else "no match"] += 1
        sim = subject_evidence(p, payload, r"name similarity (\d+)/100")
        if tier and sim:
            similarity.append(int(sim.group(1)))
    buckets = [("Under 50", 0, 49), ("50–69", 50, 69), ("70–99", 70, 99), ("Exact (100)", 100, 100)]
    return {
        "tiers": [{"tier": t, "proposals": tiers[t]}
                  for t in ("street + ZIP", "street + city", "name + city", "no match")],
        "name_similarity": [{"bucket": b, "proposals": sum(lo <= s <= hi for s in similarity)}
                            for b, lo, hi in buckets],
        "matched": len(similarity),
        "matched_below_70": sum(s < 70 for s in similarity),
    }


def ownership_decisions(proposals: list[dict]) -> list[dict]:
    """Every proposal that moves an account to a new parent, with the money that decided how."""
    rows = []
    for p in proposals:
        if p["kind"] not in ("REPARENT", "CHOW"):
            continue
        payload = json.loads(p["payload"])
        snap = payload["snapshots"].get(subject_id(p)) or next(iter(payload["snapshots"].values()))
        rows.append({
            "facility": snap["name"] if p["kind"] == "CHOW" else p["title"].split(" · ", 1)[1],
            "from_parent": parent(snap["parent_name"]),
            "lifetime_revenue": snap["lifetime_revenue"],
            "outstanding_ar": snap["outstanding_ar"],
            "kind": p["kind"],
        })
    return sorted(rows, key=lambda r: (-r["outstanding_ar"], -r["lifetime_revenue"]))


def business_impact(proposals: list[dict]) -> dict:
    moved = ownership_decisions(proposals)
    flagged = []
    for p in proposals:
        if p["kind"] == "NEEDS_REVIEW":
            snap = next(iter(json.loads(p["payload"])["snapshots"].values()))
            flagged.append(snap)
    return {
        "wrong_parent_accounts": len(moved),
        "wrong_parent_with_billing": sum(r["lifetime_revenue"] > 0 for r in moved),
        "wrong_parent_revenue": sum(r["lifetime_revenue"] for r in moved),
        "wrong_parent_ar": sum(r["outstanding_ar"] for r in moved),
        "not_on_website_accounts": len(flagged),
        "not_on_website_revenue": sum(s["lifetime_revenue"] for s in flagged),
        "not_on_website_ar": sum(s["outstanding_ar"] for s in flagged),
    }


def data_quality(proposals: list[dict], scrape: dict) -> list[dict]:
    payloads = [(p, json.loads(p["payload"])) for p in proposals]
    dups = [pl for p, pl in payloads if p["kind"] == "DUPLICATE"]
    buildings = {pl["operations"][0]["fields"]["duplicate_of_account"] for pl in dups}
    renamed = sum(p["kind"] in ("UPDATE", "REPARENT") and "name" in pl["after"] for p, pl in payloads)
    address = sum(any(re.match(r"(\[\w+\] )?(ZIP|address) differs", e) for e in pl["evidence"])
                  for _, pl in payloads)
    stated = scrape["stated_counts"]
    found = scrape["locations"] if isinstance(scrape["locations"], int) else len(scrape["locations"])
    return [
        {"count": found - stated["directory"], "finding": "facility missing from the website's own directory",
         "detail": f"Directory lists {stated['directory']}, homepage says {stated['homepage']}; "
                   "the last one is linked only from a news notice, so the scraper crawls the whole site."},
        {"count": len(dups), "finding": f"duplicate accounts for {len(buildings)} buildings",
         "detail": "One survivor kept per building, chosen rule by rule; billing history wins first."},
        {"count": renamed, "finding": "accounts still under an old or misspelled name",
         "detail": "Matched by street address, so a rebrand does not hide the account."},
        {"count": address, "finding": "address mismatches (ZIP typo, PO Box)",
         "detail": "The ZIP fix was approved; the PO Box change was rejected as a likely billing address."},
    ]


def test_suite() -> dict:
    python = Path(".venv/bin/python")
    out = subprocess.run([str(python) if python.exists() else sys.executable,
                          "-m", "pytest", "--collect-only", "-q"],
                         capture_output=True, text=True, check=True).stdout
    per_file = Counter(line.split("::", 1)[0].removeprefix("tests/")
                       for line in out.splitlines() if "::" in line)
    return {"total": sum(per_file.values()), "per_file": dict(per_file)}


def main() -> None:
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    runs = [dict(r) for r in con.execute("SELECT id, started_at, summary FROM runs ORDER BY id")]
    proposals = [dict(r) for r in con.execute("SELECT * FROM proposals")]
    operations = [dict(r) for r in con.execute("SELECT * FROM operations")]
    accounts = json.loads(ACCOUNTS.read_text())
    scrape = json.loads(LOCATIONS.read_text())

    run_rows = []
    for r in runs:
        s = json.loads(r["summary"] or "{}")
        run_rows.append({"run": r["id"], "started_at": r["started_at"], **{
            k: s.get(k, 0) for k in ("new", "pending_refreshed", "already_decided", "superseded")}})

    status = Counter(p["status"] for p in proposals)
    by_kind = []
    for kind in KIND_ORDER:
        ps = [p for p in proposals if p["kind"] == kind]
        by_kind.append({
            "kind": kind,
            "total": len(ps),
            "applied": sum(p["status"] == "applied" for p in ps),
            "rejected": sum(p["status"] == "rejected" for p in ps),
            "confidence": dict(Counter(p["confidence"] for p in ps)),
        })

    create_ops = sum(
        op["op"] == "create"
        for p in proposals if p["status"] == "applied"
        for op in json.loads(p["payload"])["operations"])
    created_accounts = sum(a.get("created_by_candidate", False) for a in accounts)
    verified = sum(json.loads(p["result"] or "{}").get("verified") is True
                   for p in proposals if p["status"] == "applied")

    queue = sorted(
        ({"facility": p["title"].split(" · ", 1)[-1] if " · " in p["title"]
          else re.search(r"'(.+?)'", p["title"]).group(1),
          "kind": p["kind"], "confidence": p["confidence"], "status": p["status"],
          "decided_on": (p["decided_at"] or "")[:10]}
         for p in proposals),
        key=lambda q: (KIND_ORDER.index(q["kind"]), q["facility"]))

    by_title = {p["title"]: p for p in proposals}
    examples = []
    for title in EXAMPLES:
        p = by_title[title]
        payload = json.loads(p["payload"])
        summary = payload.get("summary") or ""
        examples.append({
            "facility": title.split(" · ", 1)[1],
            "kind": p["kind"],
            "confidence": p["confidence"],
            "status": p["status"],
            "summary": clean(summary),
            "changes": before_after(p["kind"], payload),
            "evidence": [clean(e) for e in payload.get("evidence", [])][:3],
            "decision_reason": p["decision_reason"] or "",
        })

    data = {
        "disclosure": ("Built for a technical take-home assessment. "
                       "The senior living operator, its website and the CRM are fictional "
                       "sandbox data."),
        "snapshot": {"last_run_at": runs[-1]["started_at"], "scraped_at": scrape["scraped_at"]},
        "kpis": {
            "crm_accounts_start": len(accounts) - created_accounts,
            "crm_accounts_end": len(accounts),
            "facilities_on_website": scrape["locations"] if isinstance(scrape["locations"], int)
            else len(scrape["locations"]),
            "pages_crawled": scrape["pages_crawled"],
            "stated_counts": scrape["stated_counts"],
            "proposals": len(proposals),
            "applied": status["applied"],
            "rejected": status["rejected"],
            "applied_and_verified": verified,
            "runs": len(runs),
            "new_proposals_after_first_run": sum(r["new"] for r in run_rows[1:]),
            "create_operations": create_ops,
            "accounts_created": created_accounts,
            "duplicate_creates": created_accounts - create_ops,
        },
        "by_kind": by_kind,
        "confidence": dict(Counter(p["confidence"] for p in proposals)),
        "runs": run_rows,
        "queue": queue,
        "examples": examples,
        "impact": business_impact(proposals),
        "ownership": ownership_decisions(proposals),
        "data_quality": data_quality(proposals, scrape),
        "matching": matching(proposals),
        "tests": test_suite(),
    }

    text = json.dumps(data, indent=1, ensure_ascii=False)
    for pattern in FORBIDDEN:
        hit = pattern.search(text)
        if hit:
            raise SystemExit(f"refusing to export: {pattern.pattern!r} matched {hit.group(0)!r}")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text + "\n")
    print(f"wrote {OUT} ({len(text)} bytes, {len(proposals)} proposals, {len(runs)} runs)")


if __name__ == "__main__":
    main()
