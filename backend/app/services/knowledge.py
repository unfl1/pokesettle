import re
import threading
import time

from backend.app.battle.conversation import (
    STATE_PROMPT,
    BattleUpdate,
    evaluate_state,
    grounded_update,
    is_battle_reexplanation,
    merge_state,
    needs_battle_update,
    resolve_named_opponent,
)
from backend.app.core.errors import ServiceError
from backend.app.data_preparation.champions_balance import balance_evidence, maintenance_evidence, matching_updates
from backend.app.data_preparation.regulations import regulation_evidence
from backend.app.pokemon_names import normalize_pokemon_names
from backend.app.rag.graph import build_graph
from backend.app.rag.guide import metadata_guide
from backend.app.rag.prompts import PROMPT_VERSION, QUERY_PROMPT, SELECTION_PROMPT
from backend.app.rag.streaming import active_answer_preview
from backend.app.schemas import Candidate, Document, QueryPlan, Selection
from backend.app.services.answer_language import localize_answer
from backend.app.services.catalog_answers import catalog_navigation, is_model_free_navigation
from backend.app.services.chat_scope import classify_chat_scope, language_refusal, scope_refusal
from backend.app.services.topics import explicit_team_rosters, mentioned_pokemon
from backend.app.storage import digest


class KnowledgeService:
    def __init__(self, settings, catalog, store, vectors, source, model):
        self.settings, self.catalog, self.store = settings, catalog, store
        self.vectors, self.source, self.model = vectors, source, model
        self.collection_locks = {key: threading.RLock() for key in catalog.items}

    def collect(self, pokemon_id, question, regulation_id=None, stage=lambda _: None):
        pokemon = self.catalog.get(pokemon_id)
        # Serializes query cache publication and document manifests across jobs.
        with self.collection_locks.setdefault(pokemon_id, threading.RLock()):
            started = time.monotonic()
            stage("extracting_queries")
            plan_key = digest([self.source.name, pokemon_id, question, regulation_id, PROMPT_VERSION, "resource-routing-v2"])
            plan_data = self.store.get("query_plan", plan_key)
            if plan_data:
                plan = QueryPlan.model_validate(plan_data)
            else:
                planner = getattr(self.source, "plan_queries", None)
                plan = planner(pokemon, question) if planner else None
                plan = plan if plan is not None else self.model.invoke(
                    "queries",
                    QUERY_PROMPT,
                    {
                        "pokemon": pokemon.model_dump(exclude={
                            "names", "slugs", "images", "field_provenance",
                            "source_url", "collected_at",
                        }),
                        "question": question,
                        "regulation_id": regulation_id,
                    },
                    QueryPlan,
                )
                self.store.put("query_plan", plan_key, plan.model_dump())
            queries = list(dict.fromkeys([pokemon.name_en, *(q.query for q in plan.queries)]))
            queries = [" ".join(q.casefold().split()) for q in queries]
            reports = []
            subject_found = False
            pending = []
            all_candidates = {}
            collected_documents = {}
            client = self.source.client
            calls_before, hits_before = client.network_calls, client.cache_hits
            for query in dict.fromkeys(queries):
                stage("searching")
                search_key = digest([self.source.name, pokemon_id, query, regulation_id, "generic"])
                key = digest([search_key, question, PROMPT_VERSION, "resource-routing-v1"])
                cached = self.store.get("query_complete", key)
                if cached:
                    # Reapply splitter configuration to cached bodies without fetching again.
                    for document in cached["documents"]:
                        stage("indexing")
                        self.vectors.index_document(pokemon_id, Document.model_validate(document))
                    subject_found |= cached["subject_found"]
                    reports.append({**cached["report"], "cache_hit": True})
                    continue
                search_cache = self.store.get("search_candidates", search_key)
                if search_cache:
                    candidates = [Candidate.model_validate(c) for c in search_cache]
                    own = next(c for c in candidates if c.is_subject_document)
                else:
                    candidates = self.source.search(query, pokemon)
                    own = self.source.subject(pokemon)
                    if not own:
                        raise ServiceError(
                            "SUBJECT_DOCUMENT_UNAVAILABLE",
                            "선택한 포켓몬 자체 문서를 확보하지 못했습니다.",
                        )
                    candidates = list({c.candidate_id: c for c in [*candidates, own]}.values())
                    self.store.put(
                        "search_candidates", search_key, [c.model_dump() for c in candidates]
                    )
                pending.append((query, key, candidates, own))
                all_candidates.update({c.candidate_id: c for c in candidates})
            if pending:
                stage("filtering")
                selector = getattr(self.source, "select_candidates", None)
                selection = selector(pokemon, question, list(all_candidates.values())) if selector else None
                selection = selection if selection is not None else self.model.invoke(
                    "selection",
                    SELECTION_PROMPT,
                    {
                        "question": question,
                        "candidates": [c.model_dump() for c in all_candidates.values()],
                    },
                    Selection,
                )
                available = set(all_candidates)
                if not set(selection.selected_candidate_ids).issubset(available) or any(
                    d.candidate_id not in available for d in selection.decisions
                ):
                    raise ServiceError(
                        "GENERATION_INVALID", "후보 선별 결과에 없는 문서 ID가 포함되었습니다."
                    )
            for query, key, candidates, own in pending:
                chosen = set(selection.selected_candidate_ids) | {own.candidate_id}
                documents, decisions = [], []
                reasons = {d.candidate_id: d.reason for d in selection.decisions}
                for candidate in candidates:
                    accepted = candidate.candidate_id in chosen
                    decisions.append(
                        {
                            "candidate_id": candidate.candidate_id,
                            "title": candidate.title,
                            "source_url": candidate.source_url,
                            "accepted": accepted,
                            "reason": "선택 항목 자체 문서 강제 유지"
                            if candidate.is_subject_document
                            else reasons.get(candidate.candidate_id, "모델 선별 결과"),
                            "is_subject_document": candidate.is_subject_document,
                        }
                    )
                    if not accepted:
                        continue
                    stage("collecting")
                    document = collected_documents.get(candidate.candidate_id)
                    if document is None:
                        document = self.source.fetch_document(candidate)
                    if not document:
                        raise ServiceError(
                            "SUBJECT_DOCUMENT_UNAVAILABLE"
                            if candidate.is_subject_document
                            else "SOURCE_UNAVAILABLE",
                            "선별한 문서를 확보하지 못했습니다.",
                            retryable=True,
                        )
                    if candidate.candidate_id not in collected_documents:
                        stage("indexing")
                        self.vectors.index_document(pokemon_id, document)
                        collected_documents[candidate.candidate_id] = document
                    documents.append(document.model_dump(mode="json"))
                subject_found = True
                report = {"query": query, "cache_hit": False, "decisions": decisions}
                self.store.put(
                    "query_complete",
                    key,
                    {"documents": documents, "subject_found": True, "report": report},
                )
                reports.append(report)
            return {
                "queries": queries,
                "reports": reports,
                "subject_document_status": "indexed" if subject_found else "missing",
                "document_count": len(
                    {d["candidate_id"] for r in reports for d in r["decisions"] if d["accepted"]}
                ),
                "chunk_count": len(self.vectors.docs.get(where={"pokemon_id": pokemon_id})["ids"]),
                "cache": {
                    "query_hits": sum(r["cache_hit"] for r in reports),
                    "network_calls": client.network_calls - calls_before,
                    "http_hits": client.cache_hits - hits_before,
                },
                "elapsed_seconds": round(time.monotonic() - started, 3),
            }

    def chat_focus(self, request, session_id):
        if request.pokemon_id:
            return request.pokemon_id
        names = mentioned_pokemon(self.catalog, request.question, limit=2)
        if names:
            return names[0]
        if request.conversation_id:
            record = self.store.messages(session_id, request.conversation_id, limit=1)
            previous = self.store.get("battle_state", request.conversation_id) or {}
            return (
                previous.get("own_id")
                or self.store.get("chat_topic", request.conversation_id)
                or (record["pokemon_id"] if record["pokemon_id"] in self.catalog.items else None)
            )
        return None

    def chat(self, request, session_id, stage=lambda _: None, feature=None):
        focus = self.chat_focus(request, session_id)
        conversation_id = self.store.conversation(
            session_id, request.pokemon_id, request.regulation_id, request.conversation_id
        )
        history = [] if feature == "pokemon_guide" else self.store.history(conversation_id)
        response_language = "ko"
        navigation = (
            catalog_navigation(self.catalog, focus, request.question)
            if feature is None else None
        )
        # The existing parser accepts only complete, bounded lookup requests.
        # Preserve its model-free Korean path; names alone do not select language.
        korean_navigation = is_model_free_navigation(self.catalog, navigation, request.question)
        # All remaining questions share a task/language classification call.
        if feature != "pokemon_guide" and not korean_navigation:
            stage("checking_scope")
            decision = classify_chat_scope(
                self.model, request.question, history, self.catalog.get(focus) if focus else None
            )
            if decision.language == "unsupported" or not decision.in_scope:
                result = language_refusal() if decision.language == "unsupported" else scope_refusal()
                if decision.language != "unsupported":
                    result = localize_answer(self.model, result, decision.language, self.catalog)
                stage("saving")
                user_id, assistant_id = self.store.save_exchange(
                    conversation_id, request.question, result
                )
                return {
                    **result,
                    "conversation_id": conversation_id,
                    "user_message_id": user_id,
                    "assistant_message_id": assistant_id,
                }
            response_language = decision.language
        if navigation:
            navigation = localize_answer(self.model, navigation, response_language, self.catalog)
            target = navigation["catalog_navigation"]["pokemon"]
            if target:
                self.store.put("chat_topic", conversation_id, target["pokemon_id"])
            stage("saving")
            user_id, assistant_id = self.store.save_exchange(
                conversation_id, request.question, navigation
            )
            return {
                **navigation,
                "conversation_id": conversation_id,
                "user_message_id": user_id,
                "assistant_message_id": assistant_id,
            }
        notice = self.catalog.balance_notice if feature is None else None
        balance_updates = matching_updates(notice, request.question, focus)
        official = balance_evidence(notice, balance_updates)
        official.extend(maintenance_evidence(notice, request.question))
        if feature is None:
            mentioned = mentioned_pokemon(self.catalog, request.question, limit=6)
            entries = [self.catalog.get(pid) for pid in dict.fromkeys([*mentioned, focus]) if pid]
            official.extend(regulation_evidence(
                self.catalog.regulations, request.question, entries, request.regulation_id,
            ))
        if focus is None and not official:
            result = {
                "answer_status": "partial",
                "answer": "내 포켓몬과 상대 포켓몬, 또는 궁금한 포켓몬 이름을 질문에 적어주세요. 도감에서 선택할 필요는 없어요.",
                "citations": [],
                "assumptions": [],
                "unknowns": [],
            }
            result = localize_answer(self.model, result, response_language, self.catalog)
            user_id, assistant_id = self.store.save_exchange(
                conversation_id, request.question, result
            )
            return {
                **result,
                "conversation_id": conversation_id,
                "user_message_id": user_id,
                "assistant_message_id": assistant_id,
            }
        request = request.model_copy(update={"pokemon_id": focus})
        if focus is not None:
            self.store.put("chat_topic", conversation_id, focus)
        previous_answer = history[-1].get("content") if history and history[-1].get("role") == "assistant" else None
        previous_battle = self.store.get("battle_state", conversation_id) or {}
        battle_state, battle_context = previous_battle, None
        if (
            feature is None
            and isinstance(previous_answer, dict)
            and previous_answer.get("battle_context")
            and is_battle_reexplanation(request.question, previous_battle)
        ):
            battle_context = evaluate_state(
                battle_state, self.catalog, self.settings.data_dir, self.settings
            )
        elif (
            feature is None and focus is not None
            and needs_battle_update(request.question, previous_battle)
        ):
            stage("interpreting_battle")
            candidate_ids = list(
                dict.fromkeys(
                    [
                        *mentioned_pokemon(self.catalog, request.question, limit=16),
                        *[
                            previous_battle.get(key)
                            for key in ("own_id", "opponent_id")
                            if previous_battle.get(key)
                        ],
                        *previous_battle.get("bench_ids", []),
                        *previous_battle.get("own_team_ids", []),
                        *previous_battle.get("opponent_team_ids", []),
                    ]
                )
            )
            update = self.model.invoke(
                "battle_state",
                STATE_PROMPT,
                {
                    "question": request.question,
                    "question_with_normalized_pokemon_names": normalize_pokemon_names(self.catalog, request.question),
                    "previous_user_inputs": previous_battle,
                    "candidate_pokemon": [
                        {
                            "pokemon_id": pid,
                            "name_ko": self.catalog.get(pid).name_ko,
                            "name_en": self.catalog.get(pid).name_en,
                        }
                        for pid in candidate_ids
                    ],
                },
                BattleUpdate,
            )
            update = grounded_update(
                BattleUpdate.model_validate(update), request.question, previous_battle, self.catalog
            )
            battle_state = merge_state(previous_battle, update, set(candidate_ids), self.catalog)
            explicit_rosters = explicit_team_rosters(self.catalog, request.question)
            battle_state.update(explicit_rosters)
            for side in ("own", "opponent"):
                roster = explicit_rosters.get(f"{side}_team_ids")
                if not roster:
                    continue
                team_fields = {f"{side}_team_ids", f"{side}_team_members"}
                if battle_state.get(f"{side}_id") and battle_state[f"{side}_id"] not in roster:
                    # A newly declared roster cannot retain a previous active Pokémon outside it.
                    for field in tuple(battle_state):
                        if field.startswith(f"{side}_") and field not in team_fields:
                            battle_state.pop(field)
                    battle_state.pop("damage_scenarios", None)
                    if side == "own":
                        for field in ("bench_ids", "bench_members", "requested_defensive_type", "switch_blocked"):
                            battle_state.pop(field, None)
                members_key = f"{side}_team_members"
                if members_key in battle_state:
                    battle_state[members_key] = [m for m in battle_state[members_key] if m["pokemon_id"] in roster]
            battle_state["selection_requested"] = bool(
                re.search(
                    r"선출|3\s*(?:마리|명)|세\s*마리|선봉\s*(?:추천|(?:은|을)?\s*(?:누구|뭐|어떤))",
                    request.question,
                )
                or (
                    battle_state.get("own_team_ids")
                    and battle_state.get("opponent_team_ids")
                    and re.search(r"(?:포켓몬|조합|멤버)\s*(?:을|를)?\s*추천", request.question)
                    and not re.search(r"지금|대면|공격|교체", request.question)
                )
                or (
                    len(explicit_rosters.get("own_team_ids", [])) > 1
                    and len(explicit_rosters.get("opponent_team_ids", [])) > 1
                    and not re.search(
                        r"지금|대면|공격|교체|(?:기술|특성|아이템|도구).{0,15}(?:추천|설명|효과|알려)",
                        request.question,
                    )
                )
                or (
                    previous_battle.get("selection_requested")
                    and (
                        not re.search(r"냈|내보냈|지금|대면|공격|교체", request.question)
                        or (
                            (update.own_team_members or update.opponent_team_members)
                            and not re.search(r"냈|내보냈|대면|교체했", request.question)
                        )
                    )
                )
            )
            if not battle_state["selection_requested"]:
                battle_state = resolve_named_opponent(request.question, battle_state, self.catalog)
            else:
                battle_state.pop("unresolved_opponent", None)
            if (
                update.relevant
                or battle_state.get("unresolved_opponent")
                or battle_state["selection_requested"]
            ):
                battle_context = evaluate_state(
                    battle_state, self.catalog, self.settings.data_dir, self.settings
                )
        if battle_context and (
            battle_state.get("unresolved_opponent")
            or battle_context.get("recommendation") == "need_six_per_team"
        ):
            result = {
                "answer_status": "partial",
                "answer": battle_context["questions"][0]
                + (
                    " 엔트리를 확인한 뒤 선출을 비교할게요."
                    if battle_context.get("recommendation") == "need_six_per_team"
                    else " 이전 상대를 그대로 적용하지 않고 확인 후 다시 비교할게요."
                ),
                "citations": [],
                "assumptions": [],
                "unknowns": [],
                "battle_context": battle_context,
            }
            result = localize_answer(self.model, result, response_language, self.catalog)
            user_id, assistant_id = self.store.save_exchange(
                conversation_id, request.question, result, battle_state=battle_state
            )
            return {
                **result,
                "conversation_id": conversation_id,
                "user_message_id": user_id,
                "assistant_message_id": assistant_id,
            }
        # Evaluated battles already have catalog/type inputs. Search the prepared
        # RAG index without collecting both species again on every conversation turn.
        use_prepared_index = bool(
            battle_context
            and battle_context.get("sources")
            and battle_context.get("scope") in {"generic_team_selection", "generic_type_scenario"}
            and (
                battle_context.get("scope") == "generic_team_selection"
                or not re.search(
                    r"최신|검색|찾아|공략|운영법|육성|특성|도구|기술.*(?:효과|설명)",
                    request.question,
                )
            )
        )
        if use_prepared_index:
            collection = {"queries": [], "source": "prepared_local_index"}
        elif focus is None:
            collection = {"queries": [], "source": "official_champions_data"}
        else:
            collection = self.collect(
                request.pokemon_id, request.question, request.regulation_id, stage
            )
        if (
            battle_context
            and not use_prepared_index
            and battle_state.get("opponent_id") not in {None, request.pokemon_id}
        ):
            opponent_collection = self.collect(
                battle_state["opponent_id"], request.question, request.regulation_id, stage
            )
            collection["queries"] = list(
                dict.fromkeys([*collection["queries"], *opponent_collection["queries"]])
            )
        context_ids = mentioned_pokemon(self.catalog, request.question) if feature is None else []
        if battle_context:
            context_ids = list(
                dict.fromkeys(
                    [
                        *[
                            battle_state[key]
                            for key in ("own_id", "opponent_id")
                            if battle_state.get(key)
                        ],
                        *context_ids,
                    ]
                )
            )[:2]
        graph = build_graph(self.vectors, self.model, stage)
        # Non-Korean model prose can require localization after generation. Do not
        # publish a wrong-language draft before that reader-facing check completes.
        preview_token = active_answer_preview.set(None) if response_language != "ko" else None
        try:
            state = graph.invoke(
                {
                    "pokemon_id": request.pokemon_id,
                    "context_pokemon_ids": context_ids,
                    "battle_context": battle_context,
                    "question": request.question,
                    "retrieval_query": request.question + " " + " ".join(collection["queries"]),
                    "regulation_id": request.regulation_id,
                    # Guides are public reference answers, independent of private conversation.
                    "history": history,
                    "cache_guide": feature == "pokemon_guide",
                    "response_language": response_language,
                    "official_evidence": official,
                }
            )
        finally:
            if preview_token is not None:
                active_answer_preview.reset(preview_token)
        stage("saving")
        result = state["result"]
        if (
            feature == "pokemon_guide"
            and result["answer_status"] == "abstained"
            and any(
                item["reason"] == "검증 가능한 인용·버전 표기를 만들지 못했습니다."
                for item in result["unknowns"]
            )
        ):
            result = (
                metadata_guide(
                    self.catalog.get(request.pokemon_id), state["evidence"], request.regulation_id
                )
                or result
            )
        if battle_context:
            result["battle_context"] = battle_context
        result["retrieval"] = self.vectors.retrieval_settings
        if feature:
            result["feature"] = feature
            result["guide_scope"] = "generic_reference"
            result["guide_limitations"] = [
                "일반 도감과 수집 문서에서 확인한 정보입니다.",
                "Champions 전략 역할·적격성은 확인된 근거가 있을 때만 설명합니다.",
            ]
        display_question = (
            "근거 기반 운용 가이드를 작성해 줘." if feature == "pokemon_guide" else request.question
        )
        result = localize_answer(self.model, result, response_language, self.catalog)
        user_id, assistant_id = self.store.save_exchange(
            conversation_id,
            display_question,
            result,
            battle_state=battle_state if feature is None else None,
        )
        return {
            **result,
            "conversation_id": conversation_id,
            "user_message_id": user_id,
            "assistant_message_id": assistant_id,
            "collection": collection,
        }
