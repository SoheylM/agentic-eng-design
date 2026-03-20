# generation_node.py  (or wherever you register the vertex)

from __future__ import annotations

import os
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.types import Command

from data_models import (
    DesignNode,
    DesignState,
    PhysicsModel,
    Proposal,  # full life-cycle container
    SingleProposal,  # title + DSG
    State,
)
from graph_utils import summarize_design_state_func
from llm_models import base_model, generation_agent
from prompts import GE_PROMPT_STRUCTURED, GEN_RESEARCH_PROMPT
from utils import remove_think_tags
from validation import filter_valid_proposals  # Import our validation functions


def _truncate_text(text: str, max_chars: int = 1200) -> str:
    payload = (text or "").strip()
    if len(payload) <= max_chars:
        return payload
    return payload[:max_chars].rstrip() + "\n...[truncated]..."


def _build_fallback_proposal() -> SingleProposal:
    """Deterministic non-empty DSG used when the model returns unusable proposals."""
    intake_id = "n-intake"
    filter_id = "n-filter"
    storage_id = "n-storage"

    flow_model = PhysicsModel(
        name="gravity_flow_estimate",
        equations="Q = Cd * A * sqrt(2 * g * h)",
        coding_directives="Estimate gravity-driven flow rate from head and orifice area.",
        python_code=(
            "import math\n\n"
            "def gravity_flow(cd: float, area_m2: float, head_m: float, g: float = 9.81) -> float:\n"
            "    return cd * area_m2 * math.sqrt(2.0 * g * max(head_m, 0.0))\n"
        ),
        assumptions=["Incompressible flow", "Steady state", "Negligible entrance losses"],
        status="draft",
    )

    fallback_state = DesignState(
        nodes={
            intake_id: DesignNode(
                node_id=intake_id,
                node_kind="source",
                name="Raw Water Intake",
                description="Captures influent water before pretreatment.",
                linked_reqs=["SR-1", "SR-2"],
            ),
            filter_id: DesignNode(
                node_id=filter_id,
                node_kind="process",
                name="Gravity Filter Column",
                description="Multi-stage filtration with media and optional carbon polishing.",
                linked_reqs=["SR-2", "SR-4", "SR-5"],
                physics_models=[flow_model],
            ),
            storage_id: DesignNode(
                node_id=storage_id,
                node_kind="sink",
                name="Treated Water Storage",
                description="Covered container with spigot to reduce recontamination risk.",
                linked_reqs=["SR-6", "SR-7"],
            ),
        },
        edges=[[intake_id, filter_id], [filter_id, storage_id]],
        workflow_complete=False,
    )
    return SingleProposal(title="Fallback gravity-fed filtration DSG", content=fallback_state)


def generation_node(state: State) -> Command[Literal["orchestrator", "coder"]]:
    """
    • Generates *N* DSG proposals (defined in GE_PROMPT_STRUCTURED).
    • Decides if extra research is needed.
    • Updates State counters so the Supervisor / Orchestrator loops work identically
      to the previous implementation.
    """
    print("\n🔧 [GEN] Generation node")
    allow_synthetic_fallback = os.getenv("ALLOW_SYNTHETIC_FALLBACK_DSG", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    used_synthetic_fallback = False

    # ── Counters ────────────────────────────────────────────────────────────
    iter_now = state.generation_iteration
    max_iter = state.max_iterations
    worker_budget = state.current_tasks_count  # how many analyses we expected

    print(f"   • iteration {iter_now + 1}/{max_iter}")

    if iter_now >= max_iter:
        # Bail-out protection → go straight to coder
        print("   ⚠️  max-iterations reached; skipping generation.")
        return Command(
            update={
                "generation_notes": [f"Stopped after {max_iter} generation loops."],
                "generation_iteration": iter_now - 1,  # ← keep last valid index
            },
            goto="coder",
        )

    # ── Context strings for the LLM ────────────────────────────────────────
    sup_instr = state.supervisor_instructions[-1] if state.supervisor_instructions else "No supervisor instructions."
    cdc_text = state.cahier_des_charges or "No Cahier des Charges."
    graph_now = state.design_graph_history[-1] if state.design_graph_history else DesignState()
    graph_sum = summarize_design_state_func(graph_now)

    # ── Attach worker analyses (if any)──────────────────────────────────────
    analyses = [a for a in state.analyses if a.called_by_agent == "generation"][-worker_budget:]

    if analyses:
        print(f"Integrating {len(analyses)} worker analyses")
        analysis_block = "\n\n---\n\n".join(
            f"From *{a.from_task}*:\n{_truncate_text(a.content, max_chars=1200)}" for a in analyses
        )
        human_msg = f"""
Supervisor instructions: {sup_instr}

Cahier des Charges: {cdc_text}

Current DSG summary: {graph_sum}

Worker analyses:
{analysis_block}

Please (re)generate **precise DSG proposals** accordingly.
"""
    else:
        human_msg = f"""
Cahier des Charges:
{cdc_text}

Supervisor instructions:
{sup_instr}

Current DSG summary:
{graph_sum}

Generate **DSG proposals**.
"""

    # ── LLM call (structured) ──────────────────────────────────────────────
    llm_out = None
    try:
        llm_out = generation_agent.invoke(
            [
                SystemMessage(content=GE_PROMPT_STRUCTURED),
                HumanMessage(content=human_msg.strip()),
            ]
        )
    except Exception as e:
        print(f"❌ Generation structured output failed: {e}")
        llm_out = None

    if llm_out is None or not hasattr(llm_out, "proposals"):
        if not allow_synthetic_fallback:
            raise RuntimeError(
                "Generation returned empty/unparsed structured output. "
                "Set ALLOW_SYNTHETIC_FALLBACK_DSG=true to allow placeholder fallback proposals."
            )
        print("⚠️  Generation returned empty/unparsed output; using fallback DSG proposal")
        dsg_proposals = [_build_fallback_proposal()]
        used_synthetic_fallback = True
    else:
        dsg_proposals = llm_out.proposals

    print(f"LLM returned {len(dsg_proposals)} DSGs")

    # Validate and sanitize proposals
    valid_proposals = filter_valid_proposals(dsg_proposals)
    if len(valid_proposals) < len(dsg_proposals):
        print(f"⚠️  Filtered out {len(dsg_proposals) - len(valid_proposals)} invalid proposals")
        dsg_proposals = valid_proposals
        if not dsg_proposals:
            print("❌ No valid proposals remaining after filtering")
            if not allow_synthetic_fallback:
                raise RuntimeError(
                    "All generated proposals were invalid after sanitization. "
                    "Set ALLOW_SYNTHETIC_FALLBACK_DSG=true to allow placeholder fallback proposals."
                )
            dsg_proposals = [_build_fallback_proposal()]
            used_synthetic_fallback = True
            print("⚠️  Using deterministic fallback DSG proposal")

    # ── Wrap into long-term `Proposal` objects and update State ────────────
    new_entries: list[Proposal] = [
        Proposal(
            title=p.title,
            content=p.content,  # ← the DesignState object
            status="generated",
            current_step_index=state.supervisor_visit_counter,  # Add current step index
            generation_iteration_index=iter_now,
            reflection_iteration_index=state.reflection_iteration,
            ranking_iteration_index=state.ranking_iteration,
            evolution_iteration_index=state.evolution_iteration,
            meta_review_iteration_index=state.meta_review_iteration,
        )
        for i, p in enumerate(dsg_proposals)
    ]

    # ── Decide on extra research (optional orchestrator hop) ───────────────
    orch_request = _need_more_research(dsg_proposals, state)

    if orch_request:
        # Ask Orchestrator, bump counters so the loop calls us again later
        print(f"🧠 requesting research: {orch_request[:80]}…")
        return Command(
            update={
                "proposals": new_entries,
                "orchestrator_orders": [orch_request],
                "current_requesting_agent": "generation",
                "current_tasks_count": 0,  # new tasks will be counted by orchestrator
                "generation_iteration": iter_now + 1,  # next pass
                "generation_notes": [f"Research requested at gen-iter {iter_now + 1}"],
            },
            goto="orchestrator",
        )

    # Otherwise go straight to coder
    print(" ✅ generation complete → coder")
    notes = [f"Finished gen-iter {iter_now}"]
    if used_synthetic_fallback:
        notes.append("Synthetic fallback DSG was used for this iteration.")

    return Command(
        update={
            "proposals": new_entries,
            "generation_notes": notes,
            "generation_iteration": iter_now,  # keep counter
        },
        goto="coder",
    )


# --------------------------------------------------------------------------
def _need_more_research(props: list[SingleProposal], state: State) -> str | None:
    """Ask a reasoning LLM whether extra data/tools are required."""
    if os.getenv("ENABLE_RESEARCH_REQUESTS", "true").strip().lower() in {"0", "false", "no", "off"}:
        return None

    if any(a.called_by_agent == "generation" for a in state.analyses):
        print("Generation research already available for this step; skipping extra research request")
        return None

    sup_instr = state.supervisor_instructions[-1] if state.supervisor_instructions else "No instructions."
    cdc_text = state.cahier_des_charges or "No Cahier des Charges."

    question = f"""
Supervisor instructions: {sup_instr}

Cahier des Charges: {cdc_text}

Here are the DSG proposals:

{[{"title": p.title, "content": p.content} for p in props]}

Should we perform **additional web / code / calc research** before sending these to coder?
If yes, output a SINGLE clear task for the orchestrator.
If no, answer exactly:  "No additional research is needed."
"""

    try:
        resp = base_model.invoke([SystemMessage(content=GEN_RESEARCH_PROMPT), HumanMessage(content=question)]).content
    except Exception as e:
        print(f"Research decision failed ({e}); skipping extra research")
        return None
    resp_clean = remove_think_tags(resp).strip()

    if resp_clean.lower().startswith("no additional research"):
        print("No extra research required")
        return None
    print("Extra research required")
    return resp_clean
