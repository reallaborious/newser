# version: 0.1.0
"""Hand-written replies that stand in for the LLM, the search engine and the web pages.

All people, products and places are fictional. A request that no rule here covers raises
Unknown, and simulate.py reports it as a failure.
"""

import json


class Unknown(Exception):
    pass


MOCKLANG_PAGE = "https://mocklang.example/releases/4.2"
BIKE_PAGE = "https://mockville.example/notices/city-centre"
PAGES = {
    MOCKLANG_PAGE: "Mocklang 4.2 release notes. Clean builds are 18 percent faster than in 4.1.",
    BIKE_PAGE: "Mockville city notice. Bicycles remain allowed in the city centre. No ban exists.",
}

# story: text markers, topic, drop, bypass
STORIES = {
    "mocklang": (("Mocklang 4.2 was released", "Mocklang 4.2 is out"), "tech", False, False),
    "ad": (("MockVPN",), "other", True, False),
    "bikes": (("banned all bicycles",), "world", False, False),
    "tram": (("new tram",), "world", False, False),
    "raffle": (("Sponsored raffle",), "world", True, True),
    "photos": (("MockConf",), "tech", False, False),
    "outage": (("MockCloud",), "tech", False, False),
    "installer": (("installer fail", "checksum error"), "tech", False, False),
}

SUMMARIES = {
    "mocklang": "Mocklang 4.2 has been released. The project reports builds that are 18% faster.",
    "tram": "Residents describe Mockville's new tram as the best in the region.",
    "raffle": "The Mockville library is giving away 10 season tickets in a sponsored raffle.",
    # Longer than summary_max_words on purpose: the summarizer must ask for a shorter one.
    "bikes": "According to the message, the city of Mockville has introduced a complete ban on "
             "all bicycles in its city centre, and this ban is said to apply to every cyclist "
             "starting from today without any exception.",
}
SHORT_BIKES = "Mockville is reported to have banned all bicycles from its city centre from today."


def story(text):
    for name, (markers, *_) in STORIES.items():
        if any(marker in text for marker in markers):
            return name
    raise Unknown(f"no story for text: {text[:80]!r}")


def _reply(value):
    return {"content": value if isinstance(value, str) else json.dumps(value)}


def _tool(name, **arguments):
    call = {"id": f"call_{name}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}
    return {"content": None, "tool_calls": [call]}


def _factcheck(messages):
    texts = " ".join(m["text"] for m in json.loads(messages[1]["content"])["messages"])
    name = story(texts)
    done = sum(m["role"] == "tool" for m in messages)

    def verdict(value, note, *links):
        return _reply({"verdict": value, "note": note, "links": list(links)})

    if name == "mocklang":
        if done == 0:
            return _tool("web_search", query="Mocklang 4.2 release")
        if done == 1:
            return _tool("read_webpage", url=MOCKLANG_PAGE)
        if "81%" in texts:
            return verdict("fake", "The release notes state 18 percent, not 81.", MOCKLANG_PAGE)
        return verdict("confirmed", "The release notes report the same figure.", MOCKLANG_PAGE)
    if name == "bikes":
        if done == 0:
            return _tool("web_search", query="Mockville bicycle ban")
        if done == 1:
            return _tool("read_webpage", url=BIKE_PAGE)
        return verdict("fake", "The city notice says bicycles remain allowed.", BIKE_PAGE)
    if name in ("photos", "installer", "outage", "raffle") and done == 0:
        return _tool("web_search", query=f"mock {name}")
    return verdict("unverified", "No independent source found.")


def llm(model, messages):
    """Return the assistant message for one chat completion request."""
    kind = model.removeprefix("mock-")
    if kind == "factcheck":
        return _factcheck(messages)
    user = messages[-1]["content"]

    if kind == "summarize":
        if user.startswith("This summary has"):
            return _reply(SHORT_BIKES)
        return _reply(SUMMARIES[story(" ".join(m["text"] for m in json.loads(user)))])

    data = json.loads(user)
    if kind in ("filter-basic", "filter-smart"):
        _, _, drop, bypass = STORIES[story(data["text"])]
        return _reply({"drop_match": drop, "bypass_match": bypass})
    if kind == "sorter":
        name = story(data["message"])
        if "candidates" in data:
            same = [c["id"] for c in data["candidates"] if story(c["text"]) == name]
            return _reply({"item_id": same[0] if same else None})
        return _reply({"topic": STORIES[name][1]})
    if kind == "edits":
        old, new = data["old_text"], data["new_text"]
        if "18%" in old and "81%" in new:
            return _reply({"post": True, "recheck": True,
                           "description": "Speed-up figure changed from 18% to 81%."})
        if old.replace("centre", "center") == new:
            return _reply({"post": False, "recheck": False, "description": "Spelling only."})
    raise Unknown(f"no answer for {model}: {user[:80]!r}")


def search(query):
    if "Mocklang" in query:
        return [{"title": "Mocklang 4.2", "url": MOCKLANG_PAGE, "content": "Release notes"}]
    if "bicycle" in query:
        return [{"title": "City notice", "url": BIKE_PAGE, "content": "Traffic rules"}]
    return []
