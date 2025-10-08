# Standard Library Imports
"""
DESCRIPTION:
    This script demonstrates how to connect an Azure AI Agent to a custom MCP server using the Foundry SDK. The agent can call server-side tools via function calling and interact with the user in a chat loop.

USAGE:
    1. Set the required environment variables (see README.md).
    2. Install all dependencies from requirements.txt.
    3. Make sure the MCP server code is available in the mcp-servers directory.
    4. Run the script:
        python 05_ai-agent-mcp-intermediate.py
    5. Enter your prompts as instructed. Type 'quit' to exit the chat.
"""
# Standard Library Imports
import asyncio        # For asynchronous programming
import json           # For working with JSON data
import os             # For interacting with the operating system (e.g., environment variables)
import argparse       # For optional flags like --self-test

# Context Managers
from contextlib import AsyncExitStack # For managing asynchronous contexts

# Third-Party Library Imports
from dotenv import load_dotenv        # For loading environment variables from a .env file

# Azure AI SDK Imports
from azure.ai.agents import AgentsClient
from azure.ai.agents.models import FunctionTool, ListSortOrder, MessageRole
from azure.identity import DefaultAzureCredential # For Azure authentication

# Local/Project-Specific Imports (e.g., from your 'mcp' project)
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client



# Clear the console (can be disabled via --no-clear for debugging)
def clear_console(enable: bool):
    if enable:
        os.system('cls' if os.name=='nt' else 'clear')

# Load environment variables from .env file
if not load_dotenv('../.env', override=True):  # Try parent (workshop layout)
    load_dotenv(override=True)  # Fallback current directory

# Support both old and new variable names for backward compatibility
project_endpoint = (
    os.getenv("AZURE_AI_AGENT_ENDPOINT")
    or os.getenv("PROJECT_ENDPOINT")
)
model_deployment = (
    os.getenv("AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME")
    or os.getenv("MODEL_DEPLOYMENT_NAME")
)

def validate_env(debug: bool=False):
    # Fallback explicit load if still missing
    global project_endpoint, model_deployment
    if not project_endpoint or not model_deployment:
        load_dotenv(dotenv_path=os.path.join(os.getcwd(), '.env'), override=True)
        if not project_endpoint:
            project_endpoint = (
                os.getenv("AZURE_AI_AGENT_ENDPOINT") or os.getenv("PROJECT_ENDPOINT")
            )
        if not model_deployment:
            model_deployment = (
                os.getenv("AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME") or os.getenv("MODEL_DEPLOYMENT_NAME")
            )
    if debug:
        print(f"[DEBUG] Raw env PROJECT_ENDPOINT={repr(os.getenv('PROJECT_ENDPOINT'))}")
        print(f"[DEBUG] Raw env MODEL_DEPLOYMENT_NAME={repr(os.getenv('MODEL_DEPLOYMENT_NAME'))}")
        print(f"[DEBUG] Raw env AZURE_AI_AGENT_ENDPOINT={repr(os.getenv('AZURE_AI_AGENT_ENDPOINT'))}")
        print(f"[DEBUG] Raw env AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME={repr(os.getenv('AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME'))}")
        print(f"[DEBUG] Resolved project_endpoint={repr(project_endpoint)}")
        print(f"[DEBUG] Resolved model_deployment={repr(model_deployment)}")
    missing = []
    if not project_endpoint:
        missing.append("AZURE_AI_AGENT_ENDPOINT or PROJECT_ENDPOINT")
    if not model_deployment:
        missing.append("AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME or MODEL_DEPLOYMENT_NAME")
    if missing:
        print("[ERROR] Missing required environment variables: " + ", ".join(missing))
        print("Create/Update your .env file. Example:\n  PROJECT_ENDPOINT=.../api/projects/<proj>\n  MODEL_DEPLOYMENT_NAME=gpt-4o")
        raise SystemExit(1)

async def connect_to_server(exit_stack: AsyncExitStack, debug: bool=False):
    # Check if mcp-server.py exists in current directory structure
    if os.path.exists("./mcp-servers/mcp-server.py"):
        mcp_server_path = "./mcp-servers/mcp-server.py"
    elif os.path.exists("./s1_single_agent/mcp-servers/mcp-server.py"):
        mcp_server_path = "./s1_single_agent/mcp-servers/mcp-server.py"
    else:
        raise FileNotFoundError("Cannot find mcp-server.py in expected locations")
    
    server_params = StdioServerParameters(
        command="python",
        args=[mcp_server_path],
        env=None
    )

    if debug:
        print(f"[DEBUG] Launching MCP server: python {mcp_server_path}")
    # Start the MCP server
    stdio_transport = await exit_stack.enter_async_context(stdio_client(server_params))
    stdio, write = stdio_transport
    
    # Create an MCP client session
    session = await exit_stack.enter_async_context(ClientSession(stdio, write))
    await session.initialize()

    # List available tools
    response = await session.list_tools()
    tools = response.tools
    print("\nConnected to server with tools:", [tool.name for tool in tools])
    if debug:
        for t in tools:
            print(f"[DEBUG] Tool: {t.name} - {t.description}")

    return session

def build_function_tool(session, tools):
    def make_tool_func(tool_name):
        async def tool_func(**kwargs):
            result = await session.call_tool(tool_name, kwargs)
            return result
        tool_func.__name__ = tool_name
        return tool_func
    functions_dict = {tool.name: make_tool_func(tool.name) for tool in tools}
    mcp_function_tool = FunctionTool(functions=list(functions_dict.values()))
    return mcp_function_tool, functions_dict

async def perform_run(agents_client, thread, agent, functions_dict, user_input):
    agents_client.messages.create(
        thread_id=thread.id,
        role=MessageRole.USER,
        content=user_input,
    )
    run = agents_client.runs.create(thread_id=thread.id, agent_id=agent.id)
    while run.status in ["queued", "in_progress", "requires_action"]:
        await asyncio.sleep(1)
        run = agents_client.runs.get(thread_id=thread.id, run_id=run.id)
        tool_outputs = []
        if run.status == "requires_action":
            tool_calls = run.required_action.submit_tool_outputs.tool_calls
            for tool_call in tool_calls:
                kwargs = json.loads(tool_call.function.arguments)
                output = await functions_dict[tool_call.function.name](**kwargs)
                tool_outputs.append({
                    "tool_call_id": tool_call.id,
                    "output": output.content[0].text,
                })
            agents_client.runs.submit_tool_outputs(thread_id=thread.id, run_id=run.id, tool_outputs=tool_outputs)
    return run

async def chat_loop(session):
    # Broad credential chain (CLI, env, managed identity, etc.)
    credential = DefaultAzureCredential()
    agents_client = AgentsClient(endpoint=project_endpoint, credential=credential)

    response = await session.list_tools()
    tools = response.tools
    mcp_function_tool, functions_dict = build_function_tool(session, tools)
    agents_client.enable_auto_function_calls(tools=mcp_function_tool)

    agent = agents_client.create_agent(
        model=model_deployment,
        name="05_MSFT agent",
        instructions="You are an expert on Microsoft Information.",
        tools=mcp_function_tool.definitions,
    )
    thread = agents_client.threads.create()

    while True:
        user_input = input("Enter a prompt for the Microsoft agent. Use 'quit' to exit.\nUSER: ").strip()
        if user_input.lower() == "quit":
            print("Exiting chat.")
            break
        run = await perform_run(agents_client, thread, agent, functions_dict, user_input)
        if run.status == "failed":
            print(f"Run failed: {run.last_error}")
        messages = agents_client.messages.list(thread_id=thread.id, order=ListSortOrder.DESCENDING)
        # Find first assistant/agent style message
        for message in messages:
            if message.text_messages:
                role_str = str(message.role).lower()
                if "assistant" in role_str or "agent" in role_str:
                    print(f"ASSISTANT:\n{message.text_messages[-1].text.value}\n")
                    break

async def self_test(session):
    print("[SELF-TEST] Starting...")
    credential = DefaultAzureCredential()
    agents_client = AgentsClient(endpoint=project_endpoint, credential=credential)
    response = await session.list_tools()
    tools = response.tools
    mcp_function_tool, functions_dict = build_function_tool(session, tools)
    agents_client.enable_auto_function_calls(tools=mcp_function_tool)
    agent = agents_client.create_agent(
        model=model_deployment,
        name="05_MSFT agent (self-test)",
        instructions="You are an expert on Microsoft Information.",
        tools=mcp_function_tool.definitions,
    )
    thread = agents_client.threads.create()
    sample = "Give me one Microsoft product name and the MSFT stock symbol in JSON."
    run = await perform_run(agents_client, thread, agent, functions_dict, sample)
    if run.status == "failed":
        print("[SELF-TEST] Failed:", run.last_error)
        raise SystemExit(2)
    messages = agents_client.messages.list(thread_id=thread.id, order=ListSortOrder.DESCENDING)
    for message in messages:
        if message.text_messages:
            role = str(message.role).lower()
            if "assistant" in role or "agent" in role:
                print("[SELF-TEST] Response:\n" + message.text_messages[-1].text.value)
                break
    print("[SELF-TEST] SUCCESS")


async def main():
    parser = argparse.ArgumentParser(description="Azure AI Agent + MCP integration")
    parser.add_argument("--self-test", action="store_true", help="Run a non-interactive self test and exit")
    parser.add_argument("--debug", action="store_true", help="Enable verbose debug logging")
    parser.add_argument("--no-clear", action="store_true", help="Do not clear the console on start")
    args = parser.parse_args()
    clear_console(not args.no_clear)
    exit_stack = AsyncExitStack()
    try:
        try:
            validate_env(debug=args.debug)
            session = await connect_to_server(exit_stack, debug=args.debug)
        except Exception as e:
            print("[FATAL] Failed to initialize MCP connection:", repr(e))
            raise
        if args.self_test:
            await self_test(session)
        else:
            await chat_loop(session)
    finally:
        await exit_stack.aclose()

if __name__ == "__main__":
    asyncio.run(main())
