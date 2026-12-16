import json
import re
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from backend.app.battle.conversation import coach_fallback
from backend.app.core.errors import ServiceError
from backend.app.rag.prompts import (
    BATTLE_EXPLANATION_PROMPT,
    BATTLE_GENERATION_PROMPT,
    GENERATION_PROMPT,
    language_instruction,
)
from backend.app.rag.retriever import retrieve
from backend.app.schemas import BattleExplanation, Generation
from backend.app.storage import digest


class RagState(TypedDict, total=False):
    pokemon_id: str | None
    question: str
    retrieval_query: str
    regulation_id: str | None
    history: list
    evidence: list
    official_evidence: list
    context_pokemon_ids: list[str]
    battle_context: dict | None
    result: dict
    response_language: str
    cache_guide: bool


def citation_retry_issues(generated, evidence):
    """Describe rejected fields using model-local IDs, never storage IDs."""
    by_id = {item["evidence_id"]: item for item in evidence}
    issues = []
    for index, claim in enumerate(generated.claims):
        invalid_ids = [eid for eid in claim.evidence_ids if eid not in by_id]
        if invalid_ids:
            issues.append({
                "claim_index": index, "field": "evidence_ids",
                "invalid_values": invalid_ids, "allowed_values": list(by_id),
                "correction": "Use only directly supporting evidence IDs from the current evidence; remove an unsupported claim instead of substituting an unrelated ID.",
            })
        available_versions = sorted({
            version
            for eid in claim.evidence_ids if eid in by_id
            for version in re.findall(r"Description \([^,\n]+, ([a-z0-9-]+)\):", by_id[eid]["text"])
        })
        invalid_versions = [v for v in claim.source_versions if v not in available_versions]
        if invalid_versions:
            issues.append({
                "claim_index": index, "field": "source_versions",
                "invalid_values": invalid_versions, "allowed_values": available_versions,
                "correction": "Use only versions whose cited Description supports this claim; return [] when no explicit version applies. Never invent a version or scope label.",
            })
        if re.search(r"\[근거|https?://", claim.text):
            issues.append({
                "claim_index": index, "field": "text",
                "correction": "Remove citation markers and URLs from text; keep supporting IDs in evidence_ids. The server renders citations.",
            })
    return issues


def render_answer(generated, evidence, regulation_id):
    by_id = {item["evidence_id"]: item for item in evidence}
    if generated.answer_status == "abstained":
        if generated.claims:
            raise ServiceError("GENERATION_INVALID", "유보 응답의 형식이 올바르지 않습니다.")
    elif not generated.claims:
        raise ServiceError("GENERATION_INVALID", "주장에 근거가 없습니다.")
    used, sentences, facts, versions = {}, [], [], []
    for claim in generated.claims:
        if re.search(r"\[근거|https?://", claim.text):
            raise ServiceError("GENERATION_INVALID", "인용 표식은 서버에서만 생성할 수 있습니다.")
        ids = list(dict.fromkeys(claim.evidence_ids))
        if not ids or any(eid not in by_id for eid in ids):
            raise ServiceError("GENERATION_INVALID", "답변에 유효하지 않은 근거가 있습니다.")
        selected = [by_id[eid] for eid in ids]
        available_versions = {
            version
            for item in selected
            for version in re.findall(r"Description \([^,\n]+, ([a-z0-9-]+)\):", item["text"])
        }
        if any(version not in available_versions for version in claim.source_versions):
            raise ServiceError(
                "GENERATION_INVALID", "인용 본문에서 게임 버전을 확인할 수 없습니다."
            )
        versions.extend(claim.source_versions)
        for item in selected:
            used[item["evidence_id"]] = item
        sentences.append(claim.text)
        facts.append(
            {
                "text": claim.text,
                "verification_status": (
                    "assumed"
                    if any(e.get("verification_status") == "assumed" for e in selected)
                    else "unknown"
                    if any(e.get("verification_status") != "verified" for e in selected)
                    else "verified"
                ),
                "origin": "source",
                "scope": selected[0].get("game", "generic"),
                "evidence_ids": ids,
            }
        )
    citations = []
    for item in sorted(used.values(), key=lambda e: e["number"]):
        citations.append(
            {
                key: item.get(key)
                for key in [
                    "evidence_id",
                    "number",
                    "document_id",
                    "title",
                    "source_type",
                    "source_url",
                    "pokemon_id",
                    "revision_id",
                    "collected_at",
                    "licence",
                    "licence_url",
                    "game",
                    "battle_format",
                    "regulation_id",
                ]
            }
        )
    if sentences:
        source_line = " ".join(f"[근거 {item['number']}]" for item in sorted(used.values(), key=lambda e: e["number"]))
        if versions:
            source_line += " (원문 버전: " + ", ".join(dict.fromkeys(versions)) + ")"
        sentences.append(source_line)
    return {
        "answer_status": "partial"
        if generated.claims and generated.unknowns
        else generated.answer_status,
        "answer": "\n\n".join(sentences)
        or (
            "답변의 인용·버전 표기를 검증하지 못했습니다. 다시 요청해 주세요."
            if "검증 가능한 인용·버전 표기를 만들지 못했습니다." in generated.unknowns
            else "수집된 문서에서 확인되지 않습니다."
        ),
        "facts": facts,
        "assumptions": [
            {
                "text": value,
                "reason": "모델이 명시한 가정이며 검증된 사실이 아님",
                "affected_fields": [],
            }
            for value in generated.assumptions
        ],
        "unknowns": [
            {"field": "answer", "reason": value, "required_for": "질의응답"}
            for value in generated.unknowns
        ],
        "calculation": {
            "status": "not_requested",
            "engine_version": None,
            "ruleset_version": None,
            "inputs": None,
            "outputs": None,
            "limitations": [],
        },
        "citations": citations,
        "citation_notice": None if citations else "이 답변에 인용된 근거가 없습니다.",
        "regulation_id": regulation_id,
    }


def build_graph(vector_store, model, stage=lambda _: None):
    def retrieve_node(state):
        stage("retrieving")
        query = state.get("retrieval_query") or state["question"]
        ids = list(dict.fromkeys(
            pid for pid in [state.get("pokemon_id"), *state.get("context_pokemon_ids", [])] if pid
        ))
        groups = [retrieve(vector_store, pid, query, state.get("regulation_id")) for pid in ids]
        # Preserve selected metadata and explicitly mentioned metadata within total Top-k.
        metadata = [group[0] for group in groups if group]
        documents = [item for group in groups for item in group[1:]]
        if not state.get("regulation_id"):
            for pid in ids:
                curated = vector_store.docs.get(where={"pokemon_id": pid})
                for eid, text, meta in zip(
                    curated["ids"], curated["documents"], curated["metadatas"]
                ):
                    if not meta["document_id"].startswith(
                        ("poketact:strategy:", "pokeapi:ability:", "pokeapi:move:")
                    ):
                        continue
                    manifest = vector_store.store.get("manifest", f"{pid}:{meta['document_id']}")
                    if manifest and eid in manifest["ids"]:
                        documents.append(vector_store.evidence(eid, text, meta))
        # Species strategy notes have their own retrieval lane so Pokédex prose cannot crowd them out.
        context_ids = set(state.get("context_pokemon_ids", []) or ids)

        def priority(item):
            doc_id = item.get("document_id", "")
            first_chunk = item.get("chunk_index", 0) == 0
            if doc_id.startswith("poketact:strategy:"):
                return 0 if first_chunk else 2
            if item.get("pokemon_id") in context_ids:
                if doc_id.startswith(("pokeapi:ability:", "pokeapi:move:")):
                    return 1 if first_chunk else 3
                return 4
            return 5

        documents.sort(key=priority)
        calculations = []
        context = state.get("battle_context")
        if context and context.get("sources"):
            source = context["sources"][-1]
            calculations = [
                {
                    "evidence_id": "battle-calculation:" + digest(context),
                    "document_id": "battle-type-scenario",
                    "title": "6대6 선출 비교 · 일반 타입 기준"
                    if context.get("scope") == "generic_team_selection"
                    else "일반 타입표로 계산한 현재 대면 · 조건부 판단",
                    "source_type": "calculation",
                    "source_url": source["source_url"],
                    "collected_at": source["collected_at"],
                    "licence": source.get("licence"),
                    "licence_url": source.get("licence_url"),
                    "game": "generic",
                    "battle_format": "singles",
                    "verification_status": "assumed",
                    "text": json.dumps(context, ensure_ascii=False),
                }
            ]
        combined, seen = [], set()
        official = state.get("official_evidence", [])
        # Keep the calculation available to the server's battle answer.
        prioritized = [*calculations, *official, *metadata] if official else [*metadata, *calculations]
        for item in [*prioritized, *documents]:
            if item["evidence_id"] not in seen:
                combined.append(item)
                seen.add(item["evidence_id"])
        combined = combined[: vector_store.settings.top_k]
        for number, item in enumerate(combined, 1):
            item["number"] = number
        return {"evidence": combined}

    def generate_node(state):
        stage("generating")
        context = state.get("battle_context")
        calculated = coach_fallback(context, state["evidence"]) if context else None
        selection_details = bool(context and context.get("selection", {}).get("has_details"))
        reported_moves = [
            name.casefold()
            for member in (context or {}).get("selection", {}).get("reported_settings", [])
            for name in member.get("move_names", [])
        ]
        supplemental_ids = {
            item["evidence_id"] for item in state["evidence"]
            if item.get("source_type") not in {"metadata", "calculation"}
            and (
                not item.get("document_id", "").startswith("pokeapi:move:")
                or (selection_details and any(name in item["text"].casefold() for name in reported_moves))
            )
            and not (
                item.get("document_id", "").startswith("pokeapi:ability:")
                and context
                and not (
                    any(context.get("state", {}).get(key) for key in ("own_ability", "opponent_ability"))
                    or any(m.get("ability") for m in context.get("selection", {}).get("reported_settings", []))
                )
            )
        }
        if calculated and (
            not supplemental_ids
            or (context.get("scope") == "generic_team_selection" and not selection_details)
        ):
            stage("validating_citations")
            return {"result": render_answer(calculated, state["evidence"], state.get("regulation_id"))}
        if not state["evidence"]:
            output = Generation(
                answer_status="abstained", claims=[], assumptions=[], unknowns=["검색된 근거 없음"]
            )
        else:
            aliases = {
                item["evidence_id"]: f"E{index}"
                for index, item in enumerate(state["evidence"], 1)
            }
            original_ids = {alias: eid for eid, alias in aliases.items()}
            battle_context = state.get("battle_context")
            calculation_id = "battle-calculation:" + digest(battle_context)
            if any(
                item["evidence_id"] == calculation_id
                and item.get("source_type") == "calculation"
                for item in state["evidence"]
            ):
                # The complete calculation is already present in evidence. Refer to
                # it once rather than serializing the same current inputs twice.
                battle_context = {"evidence_id": aliases[calculation_id]}
            payload = {
                "question": state["question"],
                "battle_context_from_user_inputs_and_type_tool": battle_context,
                "history_for_interpretation_only": state.get("history", []),
                "regulation_id": state.get("regulation_id"),
                # Attribution and storage metadata stay server-side for citation rendering.
                # Keep complete text and applicability fields; never truncate source claims.
                "evidence": [
                    {**{key: item[key] for key in (
                        "document_id", "text", "title", "source_type", "pokemon_id",
                        "game", "battle_format", "regulation_id", "verification_status", "collected_at",
                    ) if key in item}, "evidence_id": aliases[item["evidence_id"]]}
                    for item in state["evidence"]
                ],
                "allowed_versions_by_evidence": {
                    aliases[item["evidence_id"]]: sorted(
                        set(re.findall(r"Description \([^,\n]+, ([a-z0-9-]+)\):", item["text"]))
                    )
                    for item in state["evidence"]
                },
            }
            prompt = BATTLE_GENERATION_PROMPT if context else GENERATION_PROMPT
            schema = Generation
            if calculated:
                prompt, schema = BATTLE_EXPLANATION_PROMPT, BattleExplanation
                payload["supplemental_evidence_ids"] = sorted(aliases[eid] for eid in supplemental_ids)
            prompt += language_instruction(state.get("response_language", "ko"))
            cache_key = None
            if state.get("cache_guide") and not context and not state.get("history"):
                settings = getattr(model, "settings", vector_store.settings)
                cache_key = digest([
                    "guide-generation-v1", prompt, schema.model_json_schema(), payload,
                    state["evidence"], vector_store.retrieval_settings,
                    settings.chat_model, settings.base_url, settings.model_max_output_tokens,
                ])
                cached = vector_store.store.get("guide_answer", cache_key)
                if cached:
                    try:
                        output = Generation.model_validate(cached)
                        result = render_answer(output, state["evidence"], state.get("regulation_id"))
                    except (ValidationError, ServiceError):
                        pass  # Stale or invalid cache entries never bypass citation validation.
                    else:
                        if output.claims and output.answer_status != "abstained":
                            stage("validating_citations")
                            return {"result": result}
            for attempt in range(2):
                output = model.invoke("generate", prompt, payload, schema)
                raw_output = output
                stage("validating_citations")
                # Model-local aliases never escape into stored answers or citations.
                # Unknown IDs must fail even if they happen to equal a storage ID.
                if any(eid not in original_ids for claim in output.claims for eid in claim.evidence_ids):
                    payload["validation_feedback"] = "답변에 유효하지 않은 근거가 있습니다."
                    payload["citation_validation_issues"] = citation_retry_issues(raw_output, payload["evidence"])
                    payload["previous_invalid_output"] = raw_output.model_dump()
                    if attempt == 0:
                        stage("generating")
                    continue
                output = output.model_copy(deep=True)
                for claim in output.claims:
                    claim.evidence_ids = [original_ids[eid] for eid in claim.evidence_ids]
                if calculated:
                    extra = [
                        claim for claim in output.claims
                        if supplemental_ids.intersection(claim.evidence_ids)
                        and not re.search(
                            r"(?:\d+(?:\.\d+)?\s*(?:배|[×x])|[×x]\s*\d|(?:두|네|반)\s*배)",
                            claim.text,
                        )
                        and not any(
                            item["evidence_id"] in claim.evidence_ids
                            and item.get("source_type") not in {"metadata", "calculation"}
                            and item["evidence_id"] not in supplemental_ids
                            for item in state["evidence"]
                        )
                    ][:2]
                    claims = [*calculated.claims, *extra]
                    if selection_details and extra:
                        claims = [*calculated.claims[:-1], *extra, calculated.claims[-1]]
                    output = Generation(
                        answer_status="partial",
                        claims=claims,
                        assumptions=list(dict.fromkeys(calculated.assumptions)),
                        unknowns=list(dict.fromkeys(calculated.unknowns))[:2],
                    )
                try:
                    result = render_answer(output, state["evidence"], state.get("regulation_id"))
                except ServiceError as error:
                    payload["validation_feedback"] = error.message
                    payload["citation_validation_issues"] = citation_retry_issues(raw_output, payload["evidence"])
                    payload["previous_invalid_output"] = raw_output.model_dump()
                    if attempt == 0:
                        stage("generating")
                else:
                    if cache_key and output.claims and output.answer_status != "abstained":
                        vector_store.store.put("guide_answer", cache_key, output.model_dump())
                    return {"result": result}
            output = Generation(
                answer_status="abstained",
                claims=[],
                assumptions=[],
                unknowns=["검증 가능한 인용·버전 표기를 만들지 못했습니다."],
            )
        if output.answer_status == "abstained" and state.get("battle_context"):
            output = coach_fallback(state["battle_context"], state["evidence"]) or output
        stage("validating_citations")
        return {"result": render_answer(output, state["evidence"], state.get("regulation_id"))}

    builder = StateGraph(RagState)
    builder.add_node("retrieve", retrieve_node)
    builder.add_node("generate", generate_node)
    builder.add_edge(START, "retrieve")
    builder.add_edge("retrieve", "generate")
    builder.add_edge("generate", END)
    return builder.compile()
