import json
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

from langchain_core.messages import ToolMessage  # Ensure correct import

from data_models import DesignState
from tools import (
    add_node_tool,
    arxiv_search_tool,
    delete_node_tool,
    duckduckgo_tool,
    python_repl_tool,
    summarize_design_state_tool,
    tavily_tool,
    visualize_design_state_tool,
)


def remove_think_tags(text):
    return re.sub(r"^.*?</think>\s*", "", text, flags=re.DOTALL)


def separate_think_tags(text):
    """
    Separates content within think tags from the rest of the text.
    Returns a tuple of (think_content, rest_content) where:
    - think_content is the text within <think> tags
    - rest_content is everything else
    """
    think_pattern = r"<think>(.*?)</think>"
    think_match = re.search(think_pattern, text, flags=re.DOTALL)

    think_content = think_match.group(1) if think_match else ""
    rest_content = re.sub(think_pattern, "", text, flags=re.DOTALL).strip()

    return think_content, rest_content


def remove_think_tags_ollama(text):
    return re.sub(r"<think>.*?</think>\s*", "", text, flags=re.DOTALL)


def process_tool_calls(ai_msg) -> list[ToolMessage]:
    """
    Extracts and executes any tool calls issued by the LLM in ai_msg,
    returning new messages (ToolMessage or AIMessage) with the tool outputs.
    """
    # 1) Prefer native tool call payloads (provider-agnostic)
    tool_calls = getattr(ai_msg, "tool_calls", None)

    # 2) Fallback: OpenAI legacy function_call shape in additional_kwargs
    if not tool_calls and hasattr(ai_msg, "additional_kwargs"):
        function_call = (ai_msg.additional_kwargs or {}).get("function_call")
        if function_call and function_call.get("name"):
            arguments = function_call.get("arguments", {})
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    arguments = {}
            tool_calls = [{"name": function_call["name"], "args": arguments, "id": str(uuid.uuid4())}]

    # 3) Last-resort fallback: parse JSON from content
    if not tool_calls:
        try:
            parsed_content = json.loads(ai_msg.content)
            print(f"🔍 [DEBUG] Parsed content in process_tool_calls: {parsed_content}")
            if isinstance(parsed_content, dict) and parsed_content.get("type") == "function":
                function_data = parsed_content.get("function", {})
                name = function_data.get("name")
                if name:
                    tool_calls = [{"name": name, "args": function_data.get("parameters", {}), "id": str(uuid.uuid4())}]
            elif isinstance(parsed_content, list):
                parsed_calls = []
                for item in parsed_content:
                    if not isinstance(item, dict):
                        continue
                    if "function" in item:
                        function_data = item.get("function", {})
                        name = function_data.get("name")
                        args = function_data.get("parameters", {})
                    else:
                        name = item.get("name")
                        args = item.get("args", {})
                    if name:
                        parsed_calls.append({"name": name, "args": args, "id": str(uuid.uuid4())})
                tool_calls = parsed_calls
        except (json.JSONDecodeError, TypeError) as e:
            print(f"🔍 [DEBUG] JSON parsing error: {e}")

    # If no calls, just return an empty list
    if not tool_calls:
        print("🔍 [DEBUG] No tool calls detected.")
        return []

    max_tool_calls = int(os.getenv("MAX_TOOL_CALLS_PER_MESSAGE", "6"))
    if len(tool_calls) > max_tool_calls:
        print(f"⚠️ [DEBUG] Truncating tool calls from {len(tool_calls)} to {max_tool_calls}")
        tool_calls = tool_calls[:max_tool_calls]

    print("🔧 [DEBUG] Tool calls detected. Processing...\n")
    new_messages = []
    arxiv_rate_limited = False

    for call in tool_calls:
        try:
            # Safely get the tool name and args with defaults
            tool_name = call.get("name", "").lower()
            if not tool_name:
                print("🚨 [DEBUG] Tool call missing name field, skipping...")
                continue

            tool_args = call.get("args", {})
            if isinstance(tool_args, str):
                try:
                    tool_args = json.loads(tool_args)
                except json.JSONDecodeError:
                    tool_args = {}
            tool_id = call.get("id", str(uuid.uuid4()))

            print("🟡 [DEBUG] Processing tool call:")
            print(f"   🔹 Tool Name: {tool_name}")
            print(f"   🔹 Arguments: {tool_args}")
            print(f"   🔹 Tool Call ID: {tool_id}")

            # Wrap the invocation in try-except to catch errors.
            try:
                if tool_name == "python_repl_tool":
                    print("🟠 [DEBUG] Invoking Python REPL Tool...")
                    tool_output = python_repl_tool.invoke(tool_args)

                elif tool_name == "tavily_search_results_json":
                    print("🟠 [DEBUG] Invoking Web Search Tool (Tavily)...")
                    tool_output = tavily_tool.invoke(tool_args)
                    # Extract relevant content from search results
                    if isinstance(tool_output, list):
                        tool_output = " ".join(
                            [f"{i + 1}) {item.get('content', 'No Content')}" for i, item in enumerate(tool_output)]
                        )

                elif tool_name == "duckduckgo_results_json":
                    print("🟠 [DEBUG] Invoking Web Search Tool (DuckDuckGo)...")
                    tool_output = duckduckgo_tool.invoke(tool_args)
                    # Extract relevant content from search results
                    if isinstance(tool_output, list):
                        tool_output = " ".join(
                            [f"{i + 1}) {item.get('content', 'No Content')}" for i, item in enumerate(tool_output)]
                        )

                elif tool_name == "arxiv_search":
                    if arxiv_rate_limited:
                        tool_output = "Skipped arXiv call because a previous arXiv request was rate-limited (HTTP 429)."
                    else:
                        print("🟠 [DEBUG] Invoking Arxiv Search Tool...")
                        tool_output = arxiv_search_tool.invoke(tool_args)
                        if "HTTP 429" in str(tool_output):
                            arxiv_rate_limited = True

                elif tool_name == "add_node":
                    print("🟠 [DEBUG] Invoking Add Node Tool...")
                    tool_output = add_node_tool.invoke(tool_args)

                elif tool_name == "delete_node":
                    print("🟠 [DEBUG] Invoking Delete Node Tool...")
                    tool_output = delete_node_tool.invoke(tool_args)

                elif tool_name == "summarize_design_state":
                    print("🟠 [DEBUG] Invoking Summarize Design State Tool...")
                    tool_output = summarize_design_state_tool.invoke(tool_args)

                elif tool_name == "visualize_design_state":
                    print("🟠 [DEBUG] Invoking Visualize Design State Tool...")
                    tool_output = visualize_design_state_tool.invoke(tool_args)

                else:
                    tool_output = f"❌ Error: Unrecognized tool '{tool_name}'"
                    print(f"🚨 [DEBUG] Unknown tool call received: {tool_name}")
            except Exception as e:
                tool_output = f"❌ Error invoking tool '{tool_name}': {e!r}"
                print(f"🚨 [DEBUG] Exception during tool call: {tool_output}")

            print(f"🟢 [DEBUG] Tool Output: {tool_output}\n")

            new_messages.append(ToolMessage(content=tool_output, tool_call_id=tool_id))
        except Exception as e:
            print(f"🚨 [DEBUG] Error processing tool call: {e}")

    print("🟡 [DEBUG] Finished processing tool calls.")
    return new_messages


def save_dsg(
    dsg: DesignState,
    thread_id: str,
    step_idx: int,
    save_folder: str | None = None,
) -> Path:
    """
    Dump one Design-State Graph to
        runs/<timestamp>_<uuid>/DSG_<index>.json
    and return the file path.
    """
    if save_folder is None:
        # Create new folder with timestamp and UUID
        ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        base_dir = Path("runs") / f"{ts}_{thread_id}"
    else:
        # Use existing folder
        base_dir = Path("runs") / save_folder

    base_dir.mkdir(parents=True, exist_ok=True)

    # Simple sequential naming
    fname = f"DSG_{step_idx}.json"
    path = base_dir / fname
    path.write_text(json.dumps(json.loads(dsg.model_dump_json()), indent=2))
    return path
