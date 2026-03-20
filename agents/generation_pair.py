# agents/generation_pair.py
import json
import os
import re
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END
from langgraph.types import Command

from data_models import DesignState, DSGListOutput, PairState, Proposal, ProposalsOutput, SingleProposal
from graph_utils import summarize_design_state_func
from llm_models import pair_generation_agent
from prompts import GE_PAIR_PROMPT
from validation import filter_valid_proposals

COMPACT_GE_PAIR_PROMPT = """
You are the Generation Agent.
Output ONLY structured proposal data that matches the configured schema.
Do not add commentary, markdown, or explanations.
Create exactly 3 DSG proposals that satisfy the request.
Each proposal must include connected nodes and edges.
Set workflow_complete to false.
""".strip()


def generation_pair_node(state: PairState) -> Command[Literal["generation_pair", "reflection_pair", END]]:
    """
    • Generates *N* DSG proposals (defined in GE_PROMPT_STRUCTURED).
    """
    print("\n🔧 [GEN] Generation pair node")
    # ── Counters ────────────────────────────────────────────────────────────
    iter_now = state.generation_iteration
    print(f"   • iteration {iter_now + 1}")

    # just a mechanism to save the user request in the first pass
    first_pass = state.first_pass
    if first_pass:
        user_request = state.messages[-1].content
        print(f"   • user request: {user_request}")
        # Use the thread_id from the pipeline instead of creating a new folder
        new_folder = state.thread_id if hasattr(state, "thread_id") else None
        if not new_folder:
            print("   ⚠️  No thread_id found in state")
            return Command(
                update={
                    "generation_notes": ["No thread_id available for saving."],
                    "generation_iteration": iter_now,
                },
                goto="generation_pair",
            )
    else:
        user_request = state.user_request
        new_folder = state.dsg_save_folder

    # ── Context strings for the LLM ────────────────────────────────────────
    provider = os.getenv("MODEL_PROVIDER", "openai_compatible").strip().lower()
    local_provider = provider in {"ollama", "openai_compatible"}

    graph_now = state.design_graph_history[-1] if state.design_graph_history else DesignState()
    if local_provider:
        node_ids = list(graph_now.nodes.keys())
        head_nodes = ", ".join(node_ids[:8]) if node_ids else "none"
        graph_sum = (
            f"nodes={len(graph_now.nodes)}, edges={len(graph_now.edges)}, "
            f"workflow_complete={graph_now.workflow_complete}, sample_nodes=[{head_nodes}]"
        )
        note_to_improve = (state.detailed_summary_for_graph[-1] if state.detailed_summary_for_graph else "")[:600]
    else:
        graph_sum = summarize_design_state_func(graph_now)
        note_to_improve = state.detailed_summary_for_graph[-1] if state.detailed_summary_for_graph else ""

    human_msg = f"""
        User request:
        {user_request}

        If iterating on DSGs, current DSG summary:
        {graph_sum}

        If iterating on DSGs, note to improve the current DSG:
        {note_to_improve}

        Generate **DSG proposals**.
        """

    def _retry_or_stop(note: str):
        next_iter = iter_now + 1
        if next_iter >= state.max_iterations:
            print("🛑 Max generation retries reached. Stopping pair workflow.")
            return Command(
                update={
                    "generation_notes": [note],
                    "generation_iteration": next_iter,
                    "workflow_complete": True,
                },
                goto=END,
            )
        return Command(
            update={
                "generation_notes": [note],
                "generation_iteration": next_iter,
            },
            goto="generation_pair",
        )

    def _parse_json_like(value: str) -> dict | list | None:
        text = value.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except Exception:
            pass
        try:
            import yaml

            return yaml.safe_load(text)
        except Exception:
            return None

    def _recover_from_parser_error(err: Exception) -> ProposalsOutput | DSGListOutput | None:
        text = str(err)
        match = re.search(r"completion (\{.*\})\. Got:", text, flags=re.DOTALL)
        if not match:
            return None
        try:
            payload = json.loads(match.group(1))
            try:
                recovered = ProposalsOutput.model_validate(payload)
                print("   ⚠️  Recovered proposals from parser error payload (rich schema)")
                return recovered
            except Exception:
                recovered = DSGListOutput.model_validate(payload)
                print("   ⚠️  Recovered proposals from parser error payload (flat schema)")
                return recovered
        except Exception:
            return None

    def _recover_from_raw_out(raw_out: dict[str, Any]) -> ProposalsOutput | DSGListOutput | None:
        parsed = raw_out.get("parsed")
        if parsed is not None:
            try:
                if isinstance(parsed, (ProposalsOutput, DSGListOutput)):
                    return parsed
                try:
                    return ProposalsOutput.model_validate(parsed)
                except Exception:
                    return DSGListOutput.model_validate(parsed)
            except Exception:
                pass

        raw_msg = raw_out.get("raw")
        if raw_msg is None:
            return None

        tool_calls = getattr(raw_msg, "tool_calls", None) or []
        if not tool_calls:
            return None

        proposal_items: list[dict] = []
        for call in tool_calls:
            args = call.get("args", {}) if isinstance(call, dict) else {}
            if isinstance(args, str):
                parsed_args = _parse_json_like(args)
                args = parsed_args if isinstance(parsed_args, dict) else {}
            if not isinstance(args, dict):
                continue
            if "proposals" in args:
                try:
                    return ProposalsOutput.model_validate(args)
                except Exception:
                    try:
                        return DSGListOutput.model_validate(args)
                    except Exception:
                        continue
            if any(k in args for k in ("title", "content", "nodes", "edges", "design_states")):
                proposal_items.append(args)

        if proposal_items:
            try:
                return ProposalsOutput.model_validate({"proposals": proposal_items})
            except Exception:
                try:
                    extracted_states: list[dict] = []
                    for item in proposal_items:
                        if isinstance(item, dict) and isinstance(item.get("content"), dict):
                            extracted_states.append(item["content"])
                    if extracted_states:
                        return DSGListOutput.model_validate({"proposals": extracted_states})
                except Exception:
                    pass
                return None
        return None

    # ── LLM call (structured) ──────────────────────────────────────────────
    llm_out: ProposalsOutput | DSGListOutput | None = None
    # Local providers tend to over-generate narrative text with the long default prompt.
    # Use a compact system prompt to increase tool/schema adherence.
    system_prompt = GE_PAIR_PROMPT
    if provider in {"ollama", "openai_compatible"}:
        system_prompt = COMPACT_GE_PAIR_PROMPT

    try:
        raw_out = pair_generation_agent.invoke(
            [
                SystemMessage(content=system_prompt),
                HumanMessage(content=human_msg.strip()),
            ]
        )
        if raw_out is None:
            print("   ⚠️  generation model returned None output")
            return _retry_or_stop("Generation output was empty. Retrying...")
        if isinstance(raw_out, dict):
            llm_out = _recover_from_raw_out(raw_out)
            if llm_out is None:
                print("   ⚠️  generation returned unparsed raw output")
                return _retry_or_stop("Generation output could not be parsed. Retrying...")
            print("   ⚠️  Recovered proposals from raw provider output")
        else:
            llm_out = raw_out if isinstance(raw_out, ProposalsOutput) else ProposalsOutput.model_validate(raw_out)
    except Exception as err:
        llm_out = _recover_from_parser_error(err)
        if llm_out is None:
            print(f"   ⚠️  generation parsing failed: {err}")
            return _retry_or_stop("Generation output parsing failed. Retrying...")

    raw_proposals = llm_out.proposals
    if raw_proposals and isinstance(raw_proposals[0], DesignState):
        dsg_proposals = [
            SingleProposal(title=f"Proposal {i + 1}", content=proposal) for i, proposal in enumerate(raw_proposals)
        ]
    else:
        dsg_proposals = raw_proposals
    print(f"LLM returned {len(dsg_proposals)} DSGs")

    # Validate and sanitize proposals
    valid_proposals = filter_valid_proposals(dsg_proposals)
    if len(valid_proposals) < len(dsg_proposals):
        print(f"⚠️  Filtered out {len(dsg_proposals) - len(valid_proposals)} invalid proposals")
        dsg_proposals = valid_proposals
        if not dsg_proposals:
            print("❌ No valid proposals remaining after filtering")
            return _retry_or_stop("No valid proposals generated. Retrying...")

    # ── Wrap into long-term `Proposal` objects and update State ────────────
    new_entries: list[Proposal] = [
        Proposal(
            title=p.title,
            content=p.content,  # ← the DesignState object
            status="generated",
            generation_iteration_index=iter_now,
            reflection_iteration_index=state.reflection_iteration,
        )
        for i, p in enumerate(dsg_proposals)
    ]

    print(f"   • Created {len(new_entries)} new proposal entries")
    print(f"   • First proposal title: {new_entries[0].title if new_entries else 'None'}")
    print(f"   • First proposal status: {new_entries[0].status if new_entries else 'None'}")

    # Otherwise go straight to reflection
    print(" ✅ generation complete → reflection")
    return Command(
        update={
            "proposals": new_entries,
            "user_request": user_request,
            "first_pass": False,
            "generation_iteration": iter_now,  # keep counter
            "dsg_save_folder": new_folder,
        },
        goto="reflection_pair",
    )
