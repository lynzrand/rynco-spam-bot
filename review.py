"""Periodic review of the moderation's misses (operator tool, 2026-12-20).

The bot bans advertising inside its scope; an account the classifier did not
catch and that was banned later (by a moderator, or by the bot on a later
message) is the one signal that the classifier is missing a shape. Since
2026-12-20 every classification also stores an evidence snapshot in the
`decisions` table, so a miss can be reviewed for what the classifier saw.

This script is read-only on the database and never changes moderation state:
it sweeps the membership status of recently observed identities, lists the
kicked ones without a bot ban case, lists how recent review warnings ended,
and lists bans that came after an earlier clean verdict.

    python3 review.py [--days 30] [--json] [--no-sweep]
"""

import argparse
import json
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from api import APIError, Telegram


def load_env(path):
    """Best-effort .env loading so a manual run needs no exported variables."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def member_status(telegram, chat, identity):
    kind, target = identity.split(":")
    if kind != "user":
        return None
    for attempt in range(3):
        try:
            return telegram.call("getChatMember", chat_id=chat, user_id=int(target)).get(
                "status"
            )
        except APIError as exc:
            if exc.code == 429:
                time.sleep(max(1, exc.retry_after))
                continue
            if exc.code == 400:
                return "unavailable"
            time.sleep(1 + attempt)
        except (KeyError, ValueError):
            return "unavailable"
    return "error"


def snapshot_view(raw):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def review(db, days, telegram, sweep=True, workers=8):
    now = time.time()
    cutoff = now - days * 86400
    cases = [dict(r) for r in db.execute("SELECT * FROM cases ORDER BY id")]
    subjects = {
        r["identity"]: dict(r)
        for r in db.execute(
            "SELECT identity, chat, exempt FROM subjects"
        ).fetchall()
    }
    recent = [
        dict(r)
        for r in db.execute(
            "SELECT chat, identity, count(*) AS observations, max(sent) AS last_sent "
            "FROM observations WHERE sent>? GROUP BY chat, identity",
            (cutoff,),
        )
    ]
    decisions = [
        dict(r)
        for r in db.execute(
            "SELECT * FROM decisions WHERE created>? ORDER BY created", (cutoff,)
        )
    ]
    by_identity = {}
    for d in decisions:
        by_identity.setdefault(d["identity"], []).append(d)
    banned_cases = {
        c["identity"]: c
        for c in cases
        if c["phase"] in ("banned", "ban")
    }

    # Ban time is not stored on the case; the decision that caused it carries the
    # same source message id, so its timestamp is the best anchor available.
    ban_times = {}
    for identity, case in banned_cases.items():
        source = case.get("source_message")
        if source is None:
            continue
        for d in db.execute(
            "SELECT created FROM decisions WHERE chat=? AND identity=? AND event=? "
            "ORDER BY created DESC LIMIT 1",
            (case["chat"], identity, str(source)),
        ):
            ban_times[identity] = d["created"]

    misses = []
    if sweep and recent:
        chat_for = {r["identity"]: r["chat"] for r in recent}
        identities = [r["identity"] for r in recent]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            statuses = dict(
                zip(
                    identities,
                    pool.map(
                        lambda ident: member_status(
                            telegram, chat_for[ident], ident
                        ),
                        identities,
                    ),
                )
            )
        for row in recent:
            identity = row["identity"]
            status = statuses.get(identity)
            if status != "kicked":
                continue
            if identity in banned_cases:
                continue
            if subjects.get(identity, {}).get("exempt"):
                continue
            seen = by_identity.get(identity, [])
            last = seen[-1] if seen else None
            misses.append(
                {
                    "identity": identity,
                    "chat": row["chat"],
                    "status": status,
                    "observations": row["observations"],
                    "last_sent": row["last_sent"],
                    "decisions": len(seen),
                    "last_decision": (
                        {
                            k: last[k]
                            for k in (
                                "created",
                                "verdict",
                                "downgrade",
                                "category",
                                "basis",
                                "model",
                                "reason",
                            )
                        }
                        if last
                        else None
                    ),
                    "snapshot": snapshot_view(last["snapshot"]) if last else None,
                    "earlier_decisions": [
                        {
                            "created": d["created"],
                            "verdict": d["verdict"],
                            "downgrade": d["downgrade"],
                            "category": d["category"],
                            "reason": d["reason"],
                        }
                        for d in seen[:-1]
                    ],
                }
            )
        sweep_stats = {
            "identities": len(identities),
            "kicked": sum(1 for s in statuses.values() if s == "kicked"),
            "errors": sum(
                1 for s in statuses.values() if s in ("error", "unavailable")
            ),
        }
    else:
        sweep_stats = {"identities": 0, "kicked": 0, "errors": 0}

    warnings = []
    for case in cases:
        if not case.get("review_message"):
            continue
        opened = None
        source = case.get("source_message")
        if source is not None:
            row = db.execute(
                "SELECT created FROM decisions WHERE chat=? AND identity=? AND event=? "
                "ORDER BY created DESC LIMIT 1",
                (case["chat"], case["identity"], str(source)),
            ).fetchone()
            if row:
                opened = row["created"]
            else:
                row = db.execute(
                    "SELECT sent FROM observations WHERE chat=? AND identity=? "
                    "AND message=? LIMIT 1",
                    (case["chat"], case["identity"], source),
                ).fetchone()
                if row:
                    opened = row["sent"]
        if opened is not None and opened < cutoff:
            continue
        warnings.append(
            {
                "case": case["id"],
                "identity": case["identity"],
                "display_name": case.get("display_name"),
                "phase": case["phase"],
                "manual": bool(case.get("manual")),
                "opened": opened,
                "reason": case.get("reason"),
                "banned_later": case["identity"] in banned_cases
                and banned_cases[case["identity"]]["id"] != case["id"],
            }
        )

    clean_before_ban = []
    for identity, case in banned_cases.items():
        banned_at = ban_times.get(identity)
        if case["id"] is None:
            continue
        earlier = [
            d
            for d in by_identity.get(identity, [])
            if d["verdict"] == "clean"
            and (banned_at is None or d["created"] < banned_at)
        ]
        if not earlier:
            continue
        last_clean = earlier[-1]
        if last_clean["created"] < cutoff:
            continue
        clean_before_ban.append(
            {
                "case": case["id"],
                "identity": identity,
                "display_name": case.get("display_name"),
                "banned_at": banned_at,
                "clean_decision": {
                    k: last_clean[k]
                    for k in (
                        "created",
                        "verdict",
                        "downgrade",
                        "category",
                        "basis",
                        "reason",
                    )
                },
                "snapshot": snapshot_view(last_clean["snapshot"]),
            }
        )

    return {
        "generated": now,
        "days": days,
        "decisions": len(decisions),
        "recent_identities": len(recent),
        "sweep": sweep_stats,
        "misses": misses,
        "warnings": warnings,
        "clean_before_ban": clean_before_ban,
    }


def describe(decision):
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(decision["created"]))
    verdict = decision["verdict"]
    if decision.get("downgrade"):
        verdict += f" ({decision['downgrade']})"
    return (
        f"{when} {verdict} category={decision.get('category') or '-'} "
        f"basis={decision.get('basis') or '-'} | {decision.get('reason')}"
    )


def snapshot_lines(snapshot):
    if not snapshot:
        return []
    lines = []
    profile = snapshot.get("profile") or {}
    bits = [
        profile.get(key)
        for key in ("first_name", "last_name", "username", "description")
        if profile.get(key)
    ]
    if bits:
        lines.append("    profile: " + " | ".join(str(b) for b in bits))
    message = snapshot.get("message") or {}
    text = message.get("text") or message.get("caption")
    if text:
        lines.append("    message: " + " ".join(str(text).split())[:200])
    for preview in snapshot.get("invite_previews") or []:
        lines.append(
            "    invite: "
            + " | ".join(str(preview.get(key, "")) for key in ("link", "title", "description"))
        )
    return lines


def main():
    parser = argparse.ArgumentParser(description="Review moderation misses.")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-sweep", action="store_true")
    parser.add_argument("--db", default=None)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    load_env(Path(__file__).with_name(".env"))
    path = args.db or os.getenv("DATABASE_PATH", "spam-bot.sqlite3")
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    telegram = Telegram(os.environ["TELEGRAM_BOT_TOKEN"])
    result = review(
        db, args.days, telegram, sweep=not args.no_sweep, workers=args.workers
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return
    print(
        f"spam bot review — last {args.days} days, "
        f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(result['generated']))}"
    )
    print(
        f"decisions: {result['decisions']}, recent identities: "
        f"{result['recent_identities']}, sweep: {result['sweep']}"
    )
    print(f"\nMISSES (kicked, no bot ban case): {len(result['misses'])}")
    for miss in result["misses"]:
        print(f"- {miss['identity']}  {miss['status']}  observations={miss['observations']}")
        if miss["last_decision"]:
            print("    " + describe(miss["last_decision"]))
        for line in snapshot_lines(miss["snapshot"]):
            print(line)
        for earlier in miss["earlier_decisions"]:
            print("    earlier: " + describe(earlier))
    print(f"\nWARNINGS (review notices in window): {len(result['warnings'])}")
    for warning in result["warnings"]:
        print(
            f"- case {warning['case']} {warning['identity']} "
            f"{warning['display_name']} phase={warning['phase']} "
            f"manual={warning['manual']} banned_later={warning['banned_later']}"
        )
        print(f"    {warning['reason']}")
    print(f"\nCLEAN THEN BANNED: {len(result['clean_before_ban'])}")
    for item in result["clean_before_ban"]:
        print(
            f"- case {item['case']} {item['identity']} {item['display_name']} "
            f"banned_at={item['banned_at']}"
        )
        print("    clean: " + describe(item["clean_decision"]))
        for line in snapshot_lines(item["snapshot"]):
            print(line)


if __name__ == "__main__":
    main()
