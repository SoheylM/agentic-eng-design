import json
import re
from contextlib import suppress
from typing import Any, Literal

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.types import Command

from data_models import (
    CahierDesCharges,
    Constraint,
    Deliverable,
    StakeholderNeed,
    State,
    SystemRequirement,
    Verification,
)
from llm_models import base_model, req_structured_model
from prompts import REQ_PROMPT
from utils import remove_think_tags


def _parse_json_like(text: str) -> dict[str, Any] | None:
    payload = (text or "").strip()
    if not payload:
        return None

    # First try strict JSON
    with suppress(Exception):
        parsed = json.loads(payload)
        if isinstance(parsed, dict):
            return parsed

    # Fallback: extract likely JSON object substring
    with suppress(Exception):
        match = re.search(r"\{[\s\S]*\}", payload)
        if match:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                return parsed

    return None


def _normalize_code(prefix: str, raw: Any, idx: int) -> str:
    if isinstance(raw, str):
        txt = raw.strip()
        if txt:
            upper = txt.upper()
            if upper.startswith(f"{prefix}-"):
                return upper
            if upper.isdigit():
                return f"{prefix}-{int(upper)}"
            if upper.startswith(prefix):
                return upper.replace("_", "-")
    if isinstance(raw, int):
        return f"{prefix}-{raw}"
    return f"{prefix}-{idx}"


def _coerce_stakeholder_needs(payload: dict[str, Any]) -> list[StakeholderNeed]:
    needs_raw = payload.get("stakeholder_needs")
    if not isinstance(needs_raw, list) or not needs_raw:
        needs_raw = payload.get("objectives", [])

    out: list[StakeholderNeed] = []
    for i, item in enumerate(needs_raw, start=1):
        if isinstance(item, str):
            text = item.strip()
            if text:
                out.append(StakeholderNeed(code=f"SN-{i}", text=text))
            continue
        if isinstance(item, dict):
            text = (item.get("text") or item.get("desc") or item.get("description") or item.get("need") or "").strip()
            if text:
                code = _normalize_code("SN", item.get("code") or item.get("id"), i)
                out.append(StakeholderNeed(code=code, text=text))
    return out


def _coerce_system_requirements(payload: dict[str, Any]) -> list[SystemRequirement]:
    reqs_raw = payload.get("system_requirements")
    if not isinstance(reqs_raw, list) or not reqs_raw:
        reqs_raw = payload.get("functional_requirements", [])

    out: list[SystemRequirement] = []
    for i, item in enumerate(reqs_raw, start=1):
        if isinstance(item, str):
            text = item.strip()
            if text:
                out.append(
                    SystemRequirement(
                        code=f"SR-{i}",
                        text=text,
                        verification=Verification(method="A", description="Auto-generated from requirements intake."),
                    )
                )
            continue

        if not isinstance(item, dict):
            continue

        text = (
            item.get("text") or item.get("desc") or item.get("description") or item.get("requirement") or ""
        ).strip()
        if not text:
            continue

        code = _normalize_code("SR", item.get("code") or item.get("id"), i)
        verification = item.get("verification")
        ver_obj = None
        if isinstance(verification, dict):
            method = str(verification.get("method", "A")).upper()[:1]
            if method not in {"I", "A", "T", "D"}:
                method = "A"
            ver_obj = Verification(method=method, description=str(verification.get("description", "")))

        out.append(
            SystemRequirement(
                code=code,
                text=text,
                verification=ver_obj
                or Verification(method="A", description="Auto-generated from requirements intake."),
            )
        )
    return out


def _coerce_constraints(payload: dict[str, Any]) -> list[Constraint]:
    raw = payload.get("constraints", [])
    out: list[Constraint] = []

    if isinstance(raw, dict):
        for k, v in raw.items():
            out.append(Constraint(name=str(k), text=str(v)))
        return out

    if isinstance(raw, list):
        for i, item in enumerate(raw, start=1):
            if isinstance(item, str):
                out.append(Constraint(name=f"Constraint-{i}", text=item))
                continue
            if isinstance(item, dict):
                name = item.get("name") or item.get("category") or f"Constraint-{i}"
                text = item.get("text") or item.get("description") or item.get("desc") or ""
                out.append(Constraint(name=str(name), text=str(text)))
    return out


def _coerce_deliverables(payload: dict[str, Any]) -> list[Deliverable]:
    raw = payload.get("deliverables", [])
    out: list[Deliverable] = []
    if isinstance(raw, list):
        for i, item in enumerate(raw, start=1):
            if isinstance(item, str):
                out.append(Deliverable(name=item, description=item))
                continue
            if isinstance(item, dict):
                name = item.get("name") or f"Deliverable-{i}"
                desc = item.get("description") or item.get("desc") or str(name)
                out.append(Deliverable(name=str(name), description=str(desc)))

    if out:
        return out

    return [
        Deliverable(name="Design-State Graph", description="Final system architecture graph with nodes and edges."),
        Deliverable(name="Sizing Model", description="One simple physics model and executable script for estimation."),
    ]


def _map_requirements_payload(payload: dict[str, Any]) -> CahierDesCharges | None:
    """Map legacy requirements-prompt shape to CahierDesCharges."""
    project_title = payload.get("project_title") or payload.get("project_name") or "Engineering Design Project"
    objective = payload.get("objective")
    if not objective:
        objectives = payload.get("objectives")
        if isinstance(objectives, list) and objectives:
            objective = str(objectives[0])
        else:
            objective = payload.get("description") or "Define a valid engineering system design."

    mapped = {
        "project_title": str(project_title),
        "objective": str(objective),
        "stakeholder_needs": _coerce_stakeholder_needs(payload),
        "system_requirements": _coerce_system_requirements(payload),
        "constraints": _coerce_constraints(payload),
        "deliverables": _coerce_deliverables(payload),
        "verification_notes": payload.get("verification_notes"),
        "final_note": payload.get("final_note"),
    }

    with suppress(Exception):
        return CahierDesCharges.model_validate(mapped)
    return None


def _coerce_cahier(candidate: Any) -> CahierDesCharges | None:
    if candidate is None:
        return None
    if isinstance(candidate, CahierDesCharges):
        return candidate

    if isinstance(candidate, dict):
        parsed = candidate
    elif isinstance(candidate, str):
        parsed = _parse_json_like(candidate)
    else:
        parsed = None
        with suppress(Exception):
            parsed = json.loads(candidate.model_dump_json())  # type: ignore[attr-defined]

    if not isinstance(parsed, dict):
        return None

    with suppress(Exception):
        return CahierDesCharges.model_validate(parsed)

    return _map_requirements_payload(parsed)


def requirements_node(state: State) -> Command[Literal["human", "supervisor"]]:
    """Iterates with the human until requirements are finalized, then outputs a structured Cahier des Charges."""
    print("📝 [DEBUG] REQUIREMENTS NODE ACCESSED")

    # **Step 1: Base LLM for Interactive Discussion**
    messages = [SystemMessage(content=REQ_PROMPT), *state.messages]
    req_output = base_model.invoke(messages)
    req_output.content = remove_think_tags(req_output.content).strip()

    print("\n📜 Requirements Agent Response:")
    print(req_output.content)

    # **Step 2: If FINALIZED, Generate Structured Cahier des Charges**
    req_text = req_output.content or ""
    finalized = "finalized" in req_text.lower()
    parsed_req_payload = _parse_json_like(req_text)
    if not finalized and parsed_req_payload is not None:
        # If the model already produced a structured payload, treat it as finalized.
        finalized = True

    if finalized:
        print("✅ Cahier des Charges finalized. Generating structured output...")

        structured_output = None
        with suppress(Exception):
            structured_candidate = req_structured_model.invoke(
                [
                    SystemMessage(content="Convert the finalized requirements into a structured Cahier des Charges."),
                    HumanMessage(content=req_output.content),
                ]
            )
            structured_output = _coerce_cahier(structured_candidate)

        # Fallback 1: parse and map the existing requirements payload directly.
        if structured_output is None and parsed_req_payload is not None:
            structured_output = _coerce_cahier(parsed_req_payload)

        if structured_output is None:
            warning = (
                "I could not convert the requirements into the internal Cahier format. "
                "Please restate requirements in concise JSON and include FINALIZED."
            )
            print("⚠️  Structured Cahier conversion failed; returning to human.")
            return Command(update={"messages": [AIMessage(content=warning)]}, goto="human")

        print(f"📜 Generated Cahier des Charges:\n{structured_output.model_dump_json()}")

        return Command(
            update={
                "cahier_des_charges": structured_output,  # ✅ Store the structured output
                "active_agent": "supervisor",  # ✅ Move to Supervisor
            },
            goto="supervisor",
        )

    # **Step 3: Continue Iteration with Human**
    return Command(update={"messages": [AIMessage(content=req_output.content)]}, goto="human")
