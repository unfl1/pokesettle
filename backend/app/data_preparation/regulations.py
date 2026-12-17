"""Official ranked rules and the named entries needed by the chat answer."""

import json
import re
from datetime import UTC, datetime

from backend.app.data_preparation.champions_balance import mentions


def load_regulations(data_dir):
    records = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((data_dir / "regulations").glob("*.json"))
    ]
    return {record["regulation_id"]: record for record in records}


def regulation_evidence(regulations, question, pokemon_entries, regulation_id):
    named_rule = re.search(r"(?<![a-z0-9])M[-−–]([a-z])(?![a-z0-9])", question, re.I)
    if named_rule:
        regulation_id = f"M-{named_rule[1].upper()}"
    regulation = regulations.get(regulation_id)
    if not regulation_id and mentions(question, (
        "레귤레이션", "regulation", "レギュレーション", "规则", "랭크 참가", "참가 가능",
        "랭크에서 쓸", "랭크에서 사용",
    )):
        now = datetime.now(UTC)
        regulation = next((
            rule for rule in regulations.values()
            if datetime.fromisoformat(rule["starts_at"]) <= now < datetime.fromisoformat(rule["ends_at"])
        ), None)
    if not regulation:
        return []
    roster = regulation["eligible_pokemon"]
    items = regulation["eligible_held_items"]
    rules = regulation["rules"]
    named_items = [
        f"{item['en']} ({item['ko']})" for item in items if mentions(question, item.values())
    ]
    entries = []
    for pokemon in pokemon_entries:
        entry = roster.get(pokemon.pokemon_id)
        name = f"{entry['en']} ({entry['ko']})" if entry else pokemon.name_en
        status = "listed" if entry else "not listed"
        entries.append(f"{name} ({pokemon.pokemon_id}): {status} as a direct entry.")
    text = (
        f"Official ranked Regulation Set {regulation['regulation_id']}, "
        f"{regulation['starts_at']} to {regulation['ends_at']} (end exclusive). "
        f"Formats: {', '.join(rules['formats'])}. The official roster has {len(roster)} entries: "
        f"{regulation['pokemon_source_url']}. The {len(items)} eligible held items are listed at "
        f"{regulation['held_items_source_url']}. Duplicate held items are prohibited. "
        f"Mega Evolution is limited to {rules['mega_evolutions_per_battle']} per battle with the matching Mega Stone. "
        f"New Mega Evolutions: {', '.join(row['en'] for row in regulation['new_mega_evolutions'])}. "
        "Mega Evolution forms are entered as their eligible starting form and transform during battle. "
        "Battle Bond Greninja is eligible and its ability cannot be changed in training. "
        f"Timers: battle {rules['battle_time_seconds']}s, player {rules['player_time_seconds']}s, "
        f"turn {rules['turn_time_seconds']}s, selection {rules['selection_time_seconds']}s."
    )
    if entries:
        text += "\n" + "\n".join(entries)
    if mentions(question, ("도구 목록", "도구 리스트", "held item list", "list of items", "持ち物一覧", "道具列表")):
        text += "\nEligible held items: " + ", ".join(item["en"] for item in items)
    elif named_items:
        text += "\nNamed held items on the official list: " + ", ".join(named_items)
    return [{
        "evidence_id": f"pokemon-champions:regulation:{regulation['regulation_id']}",
        "document_id": f"pokemon-champions:regulation:{regulation['regulation_id']}",
        "title": f"Pokémon Champions — Regulation Set {regulation['regulation_id']}",
        "source_type": "web",
        "source_url": regulation["source_url"],
        "collected_at": regulation["collected_at"],
        "game": "champions",
        "regulation_id": regulation["regulation_id"],
        "verification_status": "verified",
        "text": text,
    }]
