import os
from typing import Any

from langchain_ollama import ChatOllama
from langchain_openai import ChatOpenAI

from data_models import (
    CahierDesCharges,
    DSGListOutput,
    EvolutionOutput,
    GraphDesignerPlan,
    MetaReviewOutput,
    OrchestratorDecision,
    ProposalsOutput,
    RankingOutput,
    ReflectionOutput,
    ReflectionPairOutput,
    SupervisorDecision,
    SynthesizerOutput,
)
from tools import arxiv_search_tool


def _resolve_provider() -> str:
    """
    Select the model provider from environment configuration.

    Supported values:
    - openai: OpenAI hosted models via OPENAI_API_KEY
    - ollama: Local Ollama models
    - openai_compatible: OpenAI-compatible local/server endpoints
    """
    return os.getenv("MODEL_PROVIDER", "openai_compatible").strip().lower()


def _build_base_model(llm_type: str, temperature: float, seed: int):
    """Build the base chat model for the configured provider."""
    provider = _resolve_provider()

    if provider == "openai":
        model_name = os.getenv(
            "OPENAI_MODEL_REASONING" if llm_type == "reasoning" else "OPENAI_MODEL_NON_REASONING",
            "gpt-4o-mini",
        )
        return ChatOpenAI(
            model=model_name,
            openai_api_key=os.getenv("OPENAI_API_KEY"),
            temperature=temperature,
            max_tokens=int(os.getenv("OPENAI_MAX_TOKENS", "4000")),
            seed=seed,
            streaming=False,
        )

    if provider == "ollama":
        model_name = os.getenv(
            "OLLAMA_MODEL_REASONING" if llm_type == "reasoning" else "OLLAMA_MODEL_NON_REASONING",
            "llama3.1:8b",
        )
        ollama_reasoning = os.getenv("OLLAMA_REASONING", "false").strip().lower() in {"1", "true", "yes", "on"}
        return ChatOllama(
            model=model_name,
            temperature=temperature,
            base_url=os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
            num_predict=int(os.getenv("OLLAMA_MAX_TOKENS", "1024")),
            reasoning=ollama_reasoning,
        )

    # Default: OpenAI-compatible API (local vLLM, SGLang, etc.)
    if llm_type == "reasoning":
        model_name = os.getenv("OPENAI_COMPAT_MODEL_REASONING", "deepseek-ai/DeepSeek-R1-Distill-Llama-70B")
        api_base = os.getenv("OPENAI_COMPAT_BASE_REASONING", "http://127.0.0.1:8002/v1")
        max_tokens = int(os.getenv("OPENAI_COMPAT_MAX_TOKENS_REASONING", "35000"))
    else:
        model_name = os.getenv("OPENAI_COMPAT_MODEL_NON_REASONING", "meta-llama/Llama-3.3-70B-Instruct")
        api_base = os.getenv("OPENAI_COMPAT_BASE_NON_REASONING", "http://127.0.0.1:8003/v1")
        max_tokens = int(os.getenv("OPENAI_COMPAT_MAX_TOKENS_NON_REASONING", "64000"))

    return ChatOpenAI(
        model=model_name,
        openai_api_key=os.getenv("OPENAI_API_KEY", "None"),
        openai_api_base=api_base,
        max_tokens=max_tokens,
        temperature=temperature,
        seed=seed,
        streaming=False,
    )


def _structured_method_for_provider() -> str:
    """Return the preferred structured-output mode for the active provider."""
    provider = _resolve_provider()
    if provider == "openai":
        # OpenAI json_schema mode can reject complex nested schemas used by this repo.
        # function_calling is more robust for our Pydantic models.
        return os.getenv("OPENAI_STRUCTURED_METHOD", "function_calling")
    if provider == "ollama":
        return os.getenv("OLLAMA_STRUCTURED_METHOD", "json_schema")
    return os.getenv("OPENAI_COMPAT_STRUCTURED_METHOD", "function_calling")


def _with_structured_output(model: Any, schema: type, method: str, include_raw: bool = False):
    """
    Build a structured-output wrapper with a safe fallback for providers that do not
    support a specific method value.
    """
    try:
        return model.with_structured_output(schema, method=method, include_raw=include_raw)
    except TypeError:
        try:
            return model.with_structured_output(schema, method=method)
        except TypeError:
            return model.with_structured_output(schema)


def _bind_tools_safely(model: Any):
    """
    Bind tools with compatibility fallback for providers that ignore tool_choice.
    """
    try:
        return model.bind_tools([arxiv_search_tool], tool_choice="auto")
    except TypeError:
        return model.bind_tools([arxiv_search_tool])


def configure_models(llm_type: str, temperature: float, seed: int):
    """
    Configure all agent models based on experiment settings.

    Args:
        llm_type: Either "reasoning" or "non_reasoning"
        temperature: Temperature setting for the model (0.0 to 0.7)
        seed: Random seed for reproducibility (0-9 for the 10 runs)
    """

    global base_model

    # Configure provider-aware base model
    provider = _resolve_provider()
    base_model = _build_base_model(llm_type=llm_type, temperature=temperature, seed=seed)
    structured_method = _structured_method_for_provider()

    # Update global model variables
    global plan_llm, req_structured_model, supervisor_model, cia_model
    global bra_model, generation_agent, coder_agent, reflection_agent
    global ranking_agent, evolution_agent, meta_reviewer_agent, synthesizer_llm
    global pair_generation_agent, pair_reflection_agent

    # Configure all agent models
    plan_llm = _with_structured_output(base_model, GraphDesignerPlan, structured_method)
    req_structured_model = _with_structured_output(base_model, CahierDesCharges, structured_method)
    supervisor_model = _with_structured_output(base_model, SupervisorDecision, structured_method)
    cia_model = _with_structured_output(base_model, OrchestratorDecision, structured_method)
    bra_model = _bind_tools_safely(base_model)
    generation_agent = _with_structured_output(base_model, ProposalsOutput, structured_method)
    coder_agent = base_model
    reflection_agent = _with_structured_output(base_model, ReflectionOutput, structured_method)
    ranking_agent = _with_structured_output(base_model, RankingOutput, structured_method)
    evolution_agent = _with_structured_output(base_model, EvolutionOutput, structured_method)
    meta_reviewer_agent = _with_structured_output(base_model, MetaReviewOutput, structured_method)
    synthesizer_llm = _with_structured_output(base_model, SynthesizerOutput, structured_method)

    # 2-Agent System Models
    pair_generation_include_raw = provider in {"ollama", "openai_compatible"}
    pair_reflection_include_raw = provider in {"ollama", "openai_compatible"}
    pair_generation_schema = DSGListOutput if provider in {"ollama", "openai_compatible"} else ProposalsOutput
    pair_generation_agent = _with_structured_output(
        base_model,
        pair_generation_schema,
        structured_method,
        include_raw=pair_generation_include_raw,
    )
    pair_reflection_agent = _with_structured_output(
        base_model,
        ReflectionPairOutput,
        structured_method,
        include_raw=pair_reflection_include_raw,
    )


# Default models for backward compatibility
configure_models("reasoning", 0.3, 42)  # This sets up the default models
