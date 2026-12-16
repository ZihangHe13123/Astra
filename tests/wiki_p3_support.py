"""Write P3 test pages through the P2 scheduler with synthetic messages and a fake model."""

import asyncio
import re

from wiki_p2_support import call, msg, page


def tool(registry, name, **args):
    result = asyncio.run(registry.execute(name, args))
    return {key: value for key, value in result.items() if key != "duration_ms"}


def write_pages(h, *, key="desktop", titles=("Cobalt project",), evidence=("user",),
                workspace="/synthetic/project", project=False, summary="The cobalt project summary",
                content="Cobalt project evidence", edit_operation=None):
    stamp = h.now - 9000
    h.session(
        key=key,
        ws=workspace,
        messages=[
            msg("user", "Cobalt project owner", stamp),
            msg("assistant", "", stamp + 1, tool_calls=[call("search_web", {"query": "fixture"}, "web")]),
            msg("tool", "Unverified synthetic cobalt excerpt", stamp + 2, tool_call_id="web"),
            msg("assistant", "Cobalt project assistant", stamp + 3),
        ],
    )
    h.on()
    kinds = {"user": r"\[(u\d+) ", "assistant": r"\[(a\d+) ", "external": r"\[(t\d+\.\d+) search_web"}

    def respond(request, packet):
        text = packet["messages"][-1]["content"]
        if text.startswith("Session:"):
            refs = [re.search(kinds[name], text)[1] for name in evidence]
            return {"claims": [{"kind": "finding", "subject": "Cobalt", "text": "Cobalt verifies", "cites": refs}]}
        cid = re.search(r"(?m)^(c\d+) \|", text)[1]
        operations = [
            {**page(cid, title, text=content, project=workspace.rsplit("/", 1)[-1] if project else None),
             "summary": summary}
            for title in titles
        ]
        if edit_operation is not None:
            for operation in operations:
                edit_operation(operation)
        return {"operations": operations}

    h.handler = respond
    h.run(manual=True)
    records = {r.metadata["title"]: r for r in h.writer.storage.pages()}
    return [records[title] for title in titles]
