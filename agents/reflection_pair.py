import os
import re
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END
from langgraph.types import Command

from data_models import PairState, Proposal, ReflectionPairOutput
from graph_utils import summarize_design_state_func
from llm_models import pair_reflection_agent
from prompts import RE_PAIR_PROMPT
from utils import save_dsg

COMPACT_RE_PAIR_PROMPT = """
You are the Reflection agent in a two-agent design loop.
Return only structured output matching ReflectionPairOutput.
Rules:
- Always provide one reflection item per proposal index.
- Always choose a valid selected_proposal_index in range [0, N-1].
- Use short actionable feedback.
- Set workflow_complete=true only when design is acceptable.
""".strip()


def reflection_pair_node(state: PairState) -> Command[Literal["generation_pair", END]]:
    """
    Critiques DSG proposals and saves snapshots into the unified batch/run folder.
    """
    print("\n🔎 [REF] Reflection pair node")
    print(f"   • Number of proposals in state: {len(state.proposals)}")
    print(f"   • Current generation iteration: {state.generation_iteration}")

    iter_now = state.reflection_iteration
    print(f"   • iteration {iter_now}")

    # Always use the existing save folder from state
    if not state.dsg_save_folder:
        print("   ⚠️  No save folder found in state")
        return Command(
            update={"reflection_notes": ["No save folder available."]},
            goto="generation_pair",
        )
    save_folder = state.dsg_save_folder

    # Filter proposals from the most recent generation
    recent_props: list[Proposal] = [
        p for p in state.proposals if p.generation_iteration_index == state.generation_iteration
    ]

    if not recent_props:
        print("   ⚠️  no proposals available → forward to generation")
        return Command(
            update={"reflection_notes": ["No proposals to critique."], "dsg_save_folder": save_folder},
            goto="generation_pair",
        )

    provider = os.getenv("MODEL_PROVIDER", "openai_compatible").strip().lower()
    local_provider = provider in {"ollama", "openai_compatible"}

    # Build summaries (compact for local providers to reduce latency and context bloat)
    if local_provider:
        full_summaries = []
        for idx, p in enumerate(recent_props):
            node_ids = list(p.content.nodes.keys())
            head_nodes = ", ".join(node_ids[:6]) if node_ids else "none"
            full_summaries.append(
                f"### Proposal {idx}: {p.title or 'Untitled'}\n"
                f"nodes={len(p.content.nodes)}, edges={len(p.content.edges)}, "
                f"workflow_complete={p.content.workflow_complete}, "
                f"sample_nodes=[{head_nodes}]"
            )
        system_prompt = COMPACT_RE_PAIR_PROMPT
    else:
        full_summaries = [
            f"### Proposal {idx}: {p.title or 'Untitled'}\n" + summarize_design_state_func(p.content)
            for idx, p in enumerate(recent_props)
        ]
        system_prompt = RE_PAIR_PROMPT

    def _recover_from_parser_error(err: Exception) -> ReflectionPairOutput | None:
        text = str(err)
        match = re.search(r"completion (\{.*\})\. Got:", text, flags=re.DOTALL)
        if not match:
            return None
        try:
            return ReflectionPairOutput.model_validate_json(match.group(1))
        except Exception:
            return None

    def _recover_from_raw_out(raw_out: dict) -> ReflectionPairOutput | None:
        parsed = raw_out.get("parsed")
        if parsed is not None:
            try:
                return (
                    parsed if isinstance(parsed, ReflectionPairOutput) else ReflectionPairOutput.model_validate(parsed)
                )
            except Exception:
                pass

        raw_msg = raw_out.get("raw")
        tool_calls = getattr(raw_msg, "tool_calls", None) or []
        for call in tool_calls:
            args = call.get("args", {}) if isinstance(call, dict) else {}
            if not isinstance(args, dict):
                continue
            try:
                return ReflectionPairOutput.model_validate(args)
            except Exception:
                continue
        return None

    try:
        raw_out = pair_reflection_agent.invoke(
            [
                SystemMessage(content=system_prompt),
                HumanMessage(
                    content=(
                        f"User request: {state.user_request}\n\n"
                        "# Design-State Graph proposals\n\n"
                        + "\n\n".join(full_summaries)
                        + "\n\nProvide structured feedback for **each** proposal."
                    )
                ),
            ]
        )
        if isinstance(raw_out, dict):
            llm_resp = _recover_from_raw_out(raw_out)
            if llm_resp is not None:
                print("   ⚠️  Recovered reflection from raw provider output")
        else:
            llm_resp = raw_out
    except Exception as e:
        llm_resp = _recover_from_parser_error(e)
        if llm_resp is not None:
            print("   ⚠️  Recovered reflection from parser error payload")
        else:
            print(f"   ⚠️  reflection structured output failed: {e}")
            llm_resp = None

    if llm_resp is None:
        print("   ⚠️  reflection returned no structured response; selecting fallback proposal 0")
        fallback_idx = 0
        chosen_dsg = recent_props[fallback_idx].content
        try:
            out_path = save_dsg(
                chosen_dsg,
                thread_id=save_folder,
                step_idx=iter_now,
                save_folder=save_folder,
            )
            print(f"💾 [Reflection] Fallback DSG snapshot saved → {out_path}")
        except Exception as e:
            print(f"⚠️  [Reflection] fallback save failed: {e}")

        return Command(
            update={
                "selected_proposal_index": fallback_idx,
                "workflow_complete": True,
                "reflection_iteration": iter_now + 1,
                "generation_iteration": iter_now + 1,
                "design_graph_history": [chosen_dsg],
                "dsg_save_folder": save_folder,
            },
            goto=END,
        )

    # Attach feedback and status
    for item in llm_resp.reflections:
        idx = item.proposal_index
        if 0 <= idx < len(recent_props):
            prop = recent_props[idx]
            prop.feedback = item.feedback
            prop.reflection_iteration_index = iter_now
            prop.status = item.final_status
            prop.reason_for_status = item.reason
            print(f"     ↳ proposal {idx} → {item.final_status}")
        else:
            print(f"     ⚠️  bad index {idx} in LLM output - ignored")

    # Select chosen DSG
    selected_idx = llm_resp.selected_proposal_index
    chosen_dsg = None
    if 0 <= selected_idx < len(recent_props):
        chosen_dsg = recent_props[selected_idx].content
        print(f"   ✅ proposal {selected_idx} selected - storing DSG snapshot")
    else:
        selected_idx = 0
        chosen_dsg = recent_props[selected_idx].content
        print("   ⚠️  no valid proposal selected; fallback to proposal 0")

    # Save chosen DSG snapshot
    if chosen_dsg is not None:
        try:
            out_path = save_dsg(
                chosen_dsg,
                thread_id=save_folder,
                step_idx=iter_now,
                save_folder=save_folder,
            )
            print(f"💾 [Reflection] DSG snapshot saved → {out_path}")
            # visualize_design_state_func(chosen_dsg)  # Commented out to prevent popup during runs
        except Exception as e:
            print(f"⚠️  [Reflection] failed to save/visualize DSG: {e}")

    # Prepare state updates
    max_iters_reached = (iter_now + 1) >= state.max_iterations
    workflow_complete = bool(llm_resp.workflow_complete or max_iters_reached)
    if max_iters_reached and not llm_resp.workflow_complete:
        print("   🛑 max reflection iterations reached; stopping workflow")

    update: dict = {
        "selected_proposal_index": selected_idx,
        "workflow_complete": workflow_complete,
        "reflection_iteration": iter_now + 1,
        "generation_iteration": iter_now + 1,
        "dsg_save_folder": save_folder,
    }
    if chosen_dsg is not None:
        update["design_graph_history"] = [chosen_dsg]
        update["detailed_summary_for_graph"] = [llm_resp.detailed_summary_for_graph]

    goto = "generation_pair" if not workflow_complete else END
    return Command(update=update, goto=goto)
