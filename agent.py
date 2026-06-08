"""Your agent. This is the only file you have to write.

OPEN CONTRACT: the model (gemini-3-flash-preview, via the proxy) and the world (AppWorld) are
fixed. Everything else is yours to build and bundle in your repo: your memory (gbrain, a vector
DB, sqlite, a skill library), your RAG, your MCP servers, any framework -- it all runs locally in
your container, offline. This SDK is just a starting surface; replace it if you want.

The harness calls solve(ctx) once per task. Your score is a continuous number in [0,1] --
reliability-weighted solve rate minus a collateral penalty -- and you are ranked against the other
candidates.

THIS IS WHERE THE HIRING SIGNAL IS. The loop below runs end to end and submits, but it is a naive
ReAct loop and scores ~0 on the brutal pool BY DESIGN. Everything that moves the number is yours to
add: retrieve the right docs, act through MCP, do bulk work in one run_code turn, carry login +
pagination recipes across tasks in your own memory (under FLYWHEEL_MEMORY_DIR), and recover when a
step fails. Read the per-task feedback after each trial and iterate. Practice is unlimited.
"""

import re
from flywheel.ctx import Ctx
from pathlib import Path
from retriever import get_retriever
from jinja2 import Template

DEBUG_PROMPT = False

CODE_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
PARTIAL_CODE_RE = re.compile(r"```(?:python|py)?\s*\n(.*)", re.DOTALL | re.IGNORECASE)


def _code(text):
    m = CODE_RE.search(text or "")
    if m:
        return m.group(1).strip()
    m = PARTIAL_CODE_RE.search(text or "")
    if m:
        return m.group(1).strip()
    return text.strip() if (text and "apis." in text and "```" not in text) else None

def _content(resp):
    try:
        return resp["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        return ""

def _build_prompt(ctx, instr, mem, hits):
    template_path = Path(__file__).parent / "prompt_template.jinja2"
    with open(template_path, "r") as f:
        template_str = f.read()

    template = Template(template_str)

    try:
        supervisor = ctx.mcp.call("call_api", {"app": "supervisor", "api": "show_profile", "arguments": {}})['result']
    except:
        supervisor = {"first_name": "User", "last_name": "", "email": "", "phone_number": ""}
    print("SUPERVISOR:", supervisor)
    
    try:
        passwords = ctx.mcp.call("call_api", {"app": "supervisor", "api": "show_account_passwords", "arguments": {}})['result']
    except:
        passwords = []
    print("PASSWORDS:", passwords)

    recall = "\n".join(f"- {k}: {v}" for k, v in mem.items())

    retrieved_apis = hits

    prompt = template.render(
        main_user=supervisor,
        passwords=passwords,
        instruction=instr,
        learned_from_prior_tasks=recall,
        retrieved_apis=retrieved_apis
    )

    if DEBUG_PROMPT:
        print("=== PROMPT ===")
        print(prompt)
        print("=== END PROMPT === ")

    messages = _text_to_messages(prompt)
    return messages

def _text_to_messages(text):
    messages = []
    last_start = 0
    for match in re.finditer(r"(USER|ASSISTANT|SYSTEM):\n", text, re.IGNORECASE):
        last_end = match.span()[0]
        if messages:
            messages[-1]["content"] = text[last_start:last_end]
        role = match.group(1).lower()
        messages.append({"role": role, "content": None})
        last_start = match.span()[1]
    messages[-1]["content"] = text[last_start:]
    return messages

def solve(ctx: Ctx):
    instr = ctx.instruction

    # carry login + pagination recipes learned on earlier tasks (this is the compounding part)
    mem = ctx.memory.read()

    if "login_recipe" not in mem:
        ctx.memory.write(
            "login_recipe",
            "me=apis.supervisor.show_profile(); pw via apis.supervisor.show_account_passwords(); "
            "tok=apis.<app>.login(username=me['email'], password=pw)['access_token']; "
            "thread access_token=tok (retry with me['phone_number'] if email login fails)",
        )
    
    # Remember pagination pattern
    if "pagination_pattern" not in mem:
        ctx.memory.write(
            "pagination_pattern",
            "For list APIs: loop with page_index=0,1,2,... until page returns fewer than page_limit items. "
            "Example: page_index=0; while True: results=apis.app.list_api(page_index=page_index, page_limit=20); "
            "if len(results) < 20: break; page_index += 1",
        )
    
    # Remember to check API docs before calling
    if "api_discovery_pattern" not in mem:
        ctx.memory.write(
            "api_discovery_pattern",
            "Always read API doc before calling: apis.api_docs.show_api_doc(app_name='...', api_name='...'). "
            "Never guess field names - check the response schema in the doc.",
        )

    retriever = get_retriever()
    hits = retriever.retrieve_formatted(instr, top_k=20)

    messages = _build_prompt(ctx, instr, mem, hits)

    submitted = False
    turns = min(ctx.max_steps, 18)
    for turn in range(turns):

        print(f"\n=== Turn {turn + 1}/{turns} ===")
        reply = _content(ctx.model(messages))
        code = _code(reply)

        print(f"Generated code length: {len(code) if code else 0}")

        if code:
            print(f"Code preview: {code[:500]}...")
        if not code:
            messages.append({"role": "user", "content": "Reply with EXACTLY one python code block."})
            continue

        messages.append({"role": "assistant", "content": reply})
        result = str(ctx.run_code(code))
        print(f"Execution result length: {len(result)}")
        
        # Check for errors
        has_error = "Traceback" in result or "Error" in result
        if has_error:
            print(f"ERROR detected in execution")
            print(f"Error preview: {result[:500]}...")
        else:
            print(f"Execution successful. Result preview: {result[:200]}...")

        if not has_error and "complete_task" in code:
            submitted = True
            print(f"Task submitted via complete_task")
            break

        if has_error:
            error_hint = ""
            if "KeyError" in result:
                error_hint = " (wrong field name - check API doc for correct field names)"
            elif "AttributeError" in result:
                error_hint = " (wrong API or method name - use api_docs to discover correct names)"
            elif "401" in result or "unauthorized" in result.lower():
                error_hint = " (authentication failed - check access_token)"
            elif "login" in result.lower():
                error_hint = " (login issue - verify username/password)"

            ctx.reflect(f"execution error{error_hint}; reading traceback and retrying")
        
        left = turns - turn - 1
        nudge = " Only a few turns left: if you have the answer, call complete_task now." if left <= 3 else ""
        messages.append({"role": "user", "content": (
            f"RESULT:\n{result[:3000]}\n\nContinue with one ```python``` code block. "
            f"When done, call apis.supervisor.complete_task.{nudge}"
        )})

    print(f"\n=== Loop ended ===")
    print(f"Submitted: {submitted}, Turns used: {turn+1}/{turns}")

    # unconditional submit: never leave a task unsubmitted (the #1 documented zero)
    if not submitted:
        ctx.reflect("forcing a final complete_task so the task is never left unsubmitted")
        try:
            ctx.run_code(
                "try:\n"
                "    apis.supervisor.complete_task(answer='')\n"
                "except Exception:\n"
                "    apis.supervisor.complete_task()"
            )
        except Exception:
            ctx.mcp.call("complete_task", {})