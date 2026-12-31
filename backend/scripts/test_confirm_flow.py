"""Drive the tool-confirm flow end-to-end against a running gateway.

Tools are allowed by default, so the session's config turns approval on for
`write` first (PUT /sessions/{id}/config with tool_approvals); then a prompt
that triggers write must produce a tool_confirm frame, which the script
approves and watches run. Run against a live backend (DB_TYPE=mock is fine):

    python -m uvicorn app.main:app --host 127.0.0.1 --port 12598  # in another shell
    python scripts/test_confirm_flow.py
"""
import asyncio
import json
import os
import sys

import httpx
import websockets

BASE = "http://127.0.0.1:12598/api/v1"
WS = "ws://127.0.0.1:12598/api/v1"
AGENT = "main-agent"  # any tool_use template; the gate comes from the session config


async def main(approve: bool) -> None:
    async with httpx.AsyncClient(trust_env=False, timeout=30) as c:
        # Fresh working dir so the write tool has somewhere to land.
        wd = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "tmp", "confirm_test_wd"))
        os.makedirs(wd, exist_ok=True)
        r = await c.post(
            f"{BASE}/sessions",
            json={"agent_id": AGENT, "working_dir": wd},
        )
        r.raise_for_status()
        sid = r.json()["id"]
        print(f"[created] session={sid} status={r.json()['status']}")

        # Nothing asks by default; turn approval on for write so this flow
        # has a gate to exercise.
        r = await c.put(f"{BASE}/sessions/{sid}/config",
                        json={"config": {"tool_approvals": {"write": True}}})
        r.raise_for_status()
        print(f"[config] tool_approvals.write=True -> {r.status_code}")

    uri = f"{WS}/sessions/{sid}/stream"
    async with websockets.connect(uri, max_size=None) as ws:
        # First frame is session_state.
        state = json.loads(await ws.recv())
        print(f"[ws] {state['type']} status={state['data']['status']}")

        prompt = (
            "Use the write tool to create a file named hello.txt containing the "
            "text 'hi from confirm test'. Do it now with the write tool."
        )
        await ws.send(json.dumps({"content": prompt}))
        print(f"[sent] {prompt!r}")

        saw_confirm = False
        saw_result = False
        deadline = asyncio.get_event_loop().time() + 90
        while asyncio.get_event_loop().time() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=90)
            except asyncio.TimeoutError:
                print("[timeout] no more frames")
                break
            frame = json.loads(raw)
            t = frame["type"]
            data = frame.get("data", "")
            short = data if len(str(data)) < 200 else str(data)[:200] + "…"
            print(f"[ws] {t}: {short}")

            if t == "tool_confirm":
                saw_confirm = True
                obj = json.loads(data)
                print(f"  >>> CONFIRM REQUESTED for {obj['name']} call_id={obj['call_id']}")
                decision = "approve" if approve else "deny"
                await ws.send(json.dumps({"decision": decision, "call_id": obj["call_id"]}))
                print(f"  <<< sent decision={decision}")
            elif t == "tool_result":
                saw_result = True
            elif t in ("done", "error"):
                print(f"[end] {t}")
                break

        print("\n==== RESULT ====")
        print(f"saw tool_confirm: {saw_confirm}")
        print(f"saw tool_result:  {saw_result}")
        if not saw_confirm:
            print("FAIL: no tool_confirm frame — model may not have called a gated tool")
            sys.exit(2)
        print("PASS")


if __name__ == "__main__":
    approve = "--deny" not in sys.argv
    asyncio.run(main(approve))
