"""Verified Pokémon Champions balance changes and maintenance notices."""

import json
import re


def load_balance_notice(data_dir):
    path = data_dir / "champions_balance.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def mentions(question, aliases):
    return any(
        re.search(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])", question, re.I)
        for alias in aliases
    )


def matching_updates(notice, question, pokemon_id):
    if not notice:
        return []
    if mentions(question, ("밸런스 패치", "밸런스 조정", "balance patch", "balance changes", "バランス調整", "平衡调整", "2026-12-02", "12월 2일 패치", "1.3.0")):
        return notice["updates"]
    species_updates = [update for update in notice["updates"] if update.get("pokemon_id") == pokemon_id] if pokemon_id else []
    matching = [
        update for update in notice["updates"]
        if mentions(question, update["aliases"])
        and (not pokemon_id or not update.get("pokemon_id") or update["pokemon_id"] == pokemon_id)
    ]
    return matching or species_updates


def balance_evidence(notice, updates):
    if not updates:
        return []
    return [{
        "evidence_id": notice["document_id"],
        "document_id": notice["document_id"],
        "title": "Pokémon Champions — 2026-12-02 Battle Balance Adjustments",
        "source_type": "web",
        "source_url": notice["source_url"],
        "collected_at": notice["collected_at"],
        "game": "champions",
        "verification_status": "verified",
        "text": (
            f"Version 1.3.0 implemented these changes on {notice['maintenance_date']} "
            f"(Korea time) in all Pokémon Champions regulations. Release confirmation: {notice['release_source_url']}. "
            "Values to the left of each arrow are pre-patch. Move acquisition methods and ranked "
            "eligibility require separate evidence.\n"
            + "\n".join(update["summary"]["en"] for update in updates)
        ),
    }]


def maintenance_evidence(notice, question):
    if not notice:
        return []
    recent = mentions(question, ("최신", "최근", "latest", "recent", "最新", "最近"))
    update = mentions(question, (
        "업데이트", "패치", "점검", "update", "updates", "patch", "patches", "maintenance", "アップデート", "更新",
    ))
    return [
        {
            "evidence_id": fix["document_id"],
            "document_id": fix["document_id"],
            "title": f"Pokémon Champions — {fix['maintenance_date']} Maintenance Completion Notice",
            "source_type": "web",
            "source_url": fix["source_url"],
            "collected_at": fix["collected_at"],
            "game": "champions",
            "verification_status": "verified",
            "text": (
                f"The {fix['maintenance_date']} Pokémon Champions maintenance fixed this issue: "
                f"{fix['issue']} The notice gives no new item values or details of other fixes."
            ),
        }
        for fix in notice.get("maintenance_fixes", [])
        if (recent and update) or mentions(question, fix["aliases"])
    ]


def patched_learnset(notice, pokemon_id, detail, move_details):
    if not notice:
        return detail
    additions = [
        move_details[update["learns"]]["name_ko"] or update["learns"]
        for update in notice["updates"]
        if update.get("pokemon_id") == pokemon_id and update.get("learns")
    ]
    if not additions:
        return detail
    detail = detail or {"version_group": "champions", "moves": []}
    existing = {
        (move_details[move["name"]]["name"], move["method"])
        for move in detail["moves"] if move["name"] in move_details
    }
    return {
        **detail,
        "moves": [
            *detail["moves"],
            *[
                {"name": name, "method": "official-patch", "level": 0}
                for name in additions if (move_details[name]["name"], "official-patch") not in existing
            ],
        ],
    }


def patched_move(move, updates):
    if not move:
        return move
    change = updates.get(move["name"])
    if not change:
        return move
    result = {**move, "accuracy": change["accuracy"]}
    if "flinch_chance" in change:
        result["effect_meta"] = {**(move.get("effect_meta") or {}), "flinch_chance": change["flinch_chance"]}
    return result


def profile_balance_notice(notice, pokemon_id, learnset, abilities):
    if not notice:
        return None
    move_slugs = {move["name_en"] for move in learnset["moves"]} if learnset else set()
    summaries = [
        update["summary"] for update in notice["updates"]
        if update.get("pokemon_id") == pokemon_id
        or update.get("ability_slug") in abilities
        or (
            learnset
            and learnset["version_group"] == "champions"
            and update.get("move_slug") in move_slugs
        )
    ]
    if summaries:
        return {
            "maintenance_date": notice["maintenance_date"],
            "source_url": notice["source_url"],
            "summaries": summaries,
        }
    return None
