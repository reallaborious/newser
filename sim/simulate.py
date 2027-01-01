# version: 0.1.1
"""One full offline run of newser: check, login, run (with edits, deletion, expiry), stop.

Real code: the CLI, daemon, reader, filtering, sorter, edits, factchecker, summarizer, sender,
db, the openai client and httpx. Mocked: the owner Telegram client (tests/fakes.py), and one local
HTTP server for the LLM, SearXNG and Browserless (llm_answers.py).

Usage: python sim/simulate.py [-v] [--litellm /path/to/bin/litellm]
--litellm starts that LiteLLM proxy and sends every LLM request through it to the mock server.
"""

import asyncio
import atexit
import json
import logging
import os
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SIM = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path[:0] = [str(SIM.parent), str(SIM.parent / "tests"), str(SIM)]
for name in [n for n in os.environ if n.lower().endswith("_proxy")]:
    del os.environ[name]

import yaml  # noqa: E402

import fakes  # noqa: E402
import llm_answers  # noqa: E402
from newser import __main__, daemon, reader  # noqa: E402

TECH, WORLD, GROUP, DELIVERY = (-1001111111111, -1002222222222, -1003333333333, -1009999999999)
ANA, MARKO = 501, 502


# --- network guard: nothing may leave this machine --------------------------------------------

def _guard(event, args):
    if event == "socket.connect" and args[0].family in (socket.AF_INET, socket.AF_INET6):
        if args[1][0] not in ("127.0.0.1", "::1"):
            raise RuntimeError(f"blocked connection to {args[1]}")


_getaddrinfo = socket.getaddrinfo


def _mock_dns(host, *args, **kwargs):
    """*.example resolves to a public address, so the fact checker accepts the mock pages."""
    if isinstance(host, str) and host.endswith(".example"):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
    return _getaddrinfo(host, *args, **kwargs)


# --- mock LLM, SearXNG and Browserless --------------------------------------------------------

class Services(BaseHTTPRequestHandler):
    llm_calls: list = []
    searches: list = []
    pages: list = []
    problems: list = []
    keys: set = set()  # Authorization headers of the LLM requests
    fail_next = 1  # the first LLM request gets HTTP 500, to exercise the retry

    def log_message(self, *args):
        pass

    def _send(self, status, body, kind="application/json"):
        data = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        queries = parse_qs(urlsplit(self.path).query).get("q")
        if not queries:
            return self._send(404, {"error": "unknown mock endpoint"})
        query = queries[0]
        self.searches.append(query)
        self._send(200, {"results": llm_answers.search(query)})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.startswith("/content"):
            self.pages.append(request["url"])
            text = llm_answers.PAGES[request["url"]]
            return self._send(200, f"<html><body><p>{text}</p></body></html>", "text/html")
        cls = type(self)
        self.keys.add(self.headers.get("Authorization"))
        if cls.fail_next:
            cls.fail_next -= 1
            return self._send(500, {"error": {"message": "mock outage"}})
        try:
            message = llm_answers.llm(request["model"], request["messages"])
        except Exception as error:
            self.problems.append(repr(error))
            return self._send(400, {"error": {"message": repr(error)}})
        self.llm_calls.append(request["model"])
        self._send(200, {
            "id": "mock", "object": "chat.completion", "created": 0, "model": request["model"],
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", **message}}],
        })


# --- optional LiteLLM proxy in front of the mock LLM ------------------------------------------

def start_litellm(binary, work, upstream, models):
    """Return (process, base URL, master key). Bound to loopback, with a minimal environment."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    key = "sk-" + secrets.token_hex(24)
    proxy = {"general_settings": {"master_key": key}, "model_list": [
        {"model_name": m, "litellm_params": {
            "model": f"openai/{m}", "api_base": upstream, "api_key": "mock-upstream"}}
        for m in models]}
    (work / "litellm.yaml").write_text(yaml.safe_dump(proxy), encoding="utf-8")
    env = {"PATH": os.environ["PATH"], "HOME": str(work), "PYTHONDONTWRITEBYTECODE": "1",
           "LITELLM_LOCAL_MODEL_COST_MAP": "True", "LITELLM_TELEMETRY": "False"}
    with (work / "litellm.log").open("wb") as log:
        process = subprocess.Popen(
            [binary, "--config", str(work / "litellm.yaml"), "--host", "127.0.0.1",
             "--port", str(port)], env=env, cwd=work, stdout=log, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    end = time.monotonic() + 120
    while process.poll() is None and time.monotonic() < end:
        try:
            urllib.request.urlopen(f"{base}/health/liveliness", timeout=2).close()
            return process, f"{base}/v1", key
        except OSError:
            time.sleep(0.5)
    process.kill()
    raise RuntimeError((work / "litellm.log").read_text(errors="replace")[-2000:])


# --- mock Telegram ----------------------------------------------------------------------------

def make_telegram():
    delivery = fakes.channel(9999999999, "Delivery", megagroup=True)
    owner = fakes.FakeTelegramClient(
        fakes.channel(1111111111, "Mock Tech", username="mock_tech"),
        fakes.channel(2222222222, "Mock World", username="mock_world"),
        fakes.channel(3333333333, "Mock Group", megagroup=True),
        delivery, fakes.user(ANA, "Ana"), fakes.user(MARKO, "Marko"),
    )
    owner.post(TECH, "Backlog: posted before the first start. It must be skipped.")
    owner.delivery_admin.add(DELIVERY)
    return owner


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.records = []

    def emit(self, record):
        self.records.append(record.getMessage())


# --- the scenario -----------------------------------------------------------------------------

async def until(what, condition, timeout=30):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not condition():
        if loop.time() > end:
            raise AssertionError(f"timed out waiting for: {what}")
        await asyncio.sleep(0.2)
    print(f"  reached: {what}")


async def scenario(app, work, owner):
    db = app.db
    texts = lambda: [str(s.text) for s in owner.sent]  # noqa: E731
    posted = lambda part: any(part in t for t in texts())  # noqa: E731

    await until("3 sources resolved", lambda: len(app.channels) == 3)

    print("\nPhase 1: new messages")
    t1 = owner.post(TECH, "Mocklang 4.2 was released today; the project says builds are "
                          "18% faster.")
    owner.post(WORLD, "Mocklang 4.2 is out, with builds reported 18% faster.")
    owner.post(WORLD, "SALE: MockVPN is 50% off this week. Subscribe now!")
    w_bikes = owner.post(WORLD, "Mockville has banned all bicycles from its city centre as of "
                                "today.")
    w_tram = owner.post(WORLD, "Residents say Mockville's new tram is the best in the region.")
    owner.post(WORLD, "Sponsored raffle: the Mockville public library gives away 10 season "
                      "tickets.")
    owner.post(TECH, "Photos from the MockConf 2026 keynote hall.", media=fakes.photo(7001),
               grouped_id=55)
    owner.post(TECH, "", media=fakes.photo(7002), grouped_id=55)
    owner.post(TECH, "MockCloud status page lists a 20-minute maintenance window.",
               ttl_period=20)
    first = owner.post(GROUP, "Does the Mocklang 4.2 installer fail on Linux for anyone else?",
                       sender_id=ANA)
    owner.post(GROUP, "Yes, with a checksum error. Clearing the cache fixes it.",
               sender_id=MARKO, reply_to=first.id)
    owner.post(GROUP, "", media=fakes.photo(7003), sender_id=ANA)

    await until("7 item posts", lambda: len(owner.sent) >= 7)

    print("\nPhase 2: edits, a deletion, and expiry")
    owner.edit(TECH, t1.id, text=t1.message.replace("18%", "81%"))
    owner.edit(WORLD, w_bikes.id, text=w_bikes.message.replace("centre", "center"))
    owner.delete(WORLD, w_tram.id)
    await until("edit alert", lambda: posted("✏️ Edited"))
    await until("deletion alert", lambda: posted("🗑 Deleted"))
    await until("spelling edit judged", lambda: db.one(
        "SELECT 1 FROM changes WHERE status = 'ignored'"))
    await until("expired post deleted", lambda: owner.deleted)
    owner.read_max[DELIVERY] = max(i for s in owner.sent for i in s.ids)

    print("\nPhase 3: invalid channel file, SIGHUP, SIGTERM")
    (work / "channels" / "broken.yaml").write_text("source: not a chat\n", encoding="utf-8")
    os.kill(os.getpid(), signal.SIGHUP)
    await asyncio.sleep(1.5)


def verify(work, owner, log):
    db = sqlite3.connect(work / "data" / "newser.db")
    one = lambda sql: db.execute(sql).fetchone()[0]  # noqa: E731
    posts = [str(s.text) for s in owner.sent]

    def post(part):
        found = [p for p in posts if part in p]
        assert found, f"no post contains {part!r}"
        return found[0]

    album = [s for s in owner.sent if len(s.files) == 2]
    checks = {
        "backlog message skipped": not one(
            "SELECT count(*) FROM messages WHERE text LIKE 'Backlog%'"),
        "advertisement dropped": one(
            "SELECT status FROM messages WHERE text LIKE 'SALE%'") == "dropped",
        "media-only group message dropped (no_media)": one(
            "SELECT count(*) FROM messages WHERE text = '' AND status = 'dropped'") == 1,
        "bypass rule overrides drop rule": "raffle" in post("season tickets"),
        "two channels merged into one summarized post": all(
            part in post("has been released") for part in ("Mock Tech", "Mock World", "#tech")),
        "false claim marked with a source link": "⚠️ Fake:" in post("banned all bicycles")
            and llm_answers.BIKE_PAGE in post("banned all bicycles"),
        "over-long summary shortened": "is reported to have banned" in post("Mockville is"),
        "unverified claim labelled": "Not confirmed." in post("new tram"),
        "2-photo album sent once": len(album) == 1,
        "group messages keep their authors": "Ana: " in post("checksum")
            and "Marko: " in post("checksum"),
        "edit alert rechecked as fake": "⚠️ Fake:" in post("✏️ Edited"),
        "deletion alert": "new tram" in post("🗑 Deleted"),
        "spelling-only edit ignored": sum("✏️ Edited" in p for p in posts) == 1,
        "expired post deleted from delivery chat": len(owner.deleted) == 1,
        "outbound reports leave source unread markers alone":
            not owner.called("send_read_acknowledge"),
        "one user client serves reads and reports":
            len(owner.called("connect")) == 1 and bool(owner.called("iter_messages") and owner.sent),
        "no media files left on disk": not [
            p for p in (work / "data" / "media").rglob("*") if p.is_file()],
        "LLM request retried after HTTP 500": Services.fail_next == 0,
        "pages read through Browserless": set(Services.pages) == set(llm_answers.PAGES),
        "invalid channel file reported, daemon kept running": any(
            "broken.yaml" in r for r in log),
        "no unanswered mock requests": not Services.problems,
        "no unexpected warnings or errors": not [r for r in log if "broken.yaml" not in r],
    }
    db.close()
    return checks


def main():
    verbose = "-v" in sys.argv[1:]
    args = sys.argv[1:]
    litellm = str(Path(args[args.index("--litellm") + 1]).absolute()) if "--litellm" in args else None
    logging.basicConfig(format="    log %(levelname)s %(name)s: %(message)s")
    logging.getLogger().setLevel(logging.INFO if verbose else logging.WARNING)
    capture = Capture()
    logging.getLogger().addHandler(capture)
    sys.addaudithook(_guard)
    socket.getaddrinfo = _mock_dns

    server = ThreadingHTTPServer(("127.0.0.1", 0), Services)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    with tempfile.TemporaryDirectory(prefix="newser-sim-") as tmp:
        work = Path(tmp)
        for item in ("config.yaml", "topics.toml", "channels"):
            source = SIM / item
            (shutil.copytree if source.is_dir() else shutil.copy)(source, work / item)
        config = work / "config.yaml"
        text = config.read_text(encoding="utf-8")
        proxy, llm_key = None, "mock-key"
        if litellm:
            models = yaml.safe_load(text)["llm"]["models"].values()
            upstream = f"http://127.0.0.1:{server.server_port}/v1"
            proxy, url, key = start_litellm(litellm, work, upstream, models)
            atexit.register(proxy.kill)
            text = text.replace("http://127.0.0.1:18000/v1", url).replace("mock-key", key)
            llm_key = "mock-upstream"  # what the mock server must receive from the proxy
        config.write_text(text.replace(
            "127.0.0.1:18000", f"127.0.0.1:{server.server_port}"), encoding="utf-8")
        config.chmod(0o600)

        owner = make_telegram()
        reader.TelegramClient = lambda *args, **kwargs: owner
        failures = []
        run_daemon = daemon.Daemon.run

        async def run_with_scenario(self):
            task = asyncio.create_task(run_daemon(self))
            driver = asyncio.create_task(scenario(self.app, work, owner))
            try:
                await asyncio.wait({task, driver}, return_when=asyncio.FIRST_COMPLETED)
                if driver.done():
                    driver.result()
            except Exception as error:
                failures.append(repr(error))
            finally:
                driver.cancel()
                os.kill(os.getpid(), signal.SIGTERM)
                await task

        daemon.Daemon.run = run_with_scenario

        def cli(command):
            print(f"\n$ python -m newser {command}")
            code = __main__.main(["--config", str(config), command])
            print(f"  exit code {code}")
            return code

        assert cli("check") == 0
        owner.authorized, owner.interactive = False, True
        assert cli("login") == 0 and owner.authorized
        code = cli("run")

        print("\nPosts in the delivery chat:")
        numbers = {i: n for n, sent in enumerate(owner.sent, 1) for i in sent.ids}
        for number, sent in enumerate(owner.sent, 1):
            reply = f", reply to post {numbers[sent.reply_to]}" if sent.reply_to else ""
            print(f"\n--- {number}: {sent.method}, {len(sent.files)} file(s){reply}")
            print(sent.text)

        checks = {"daemon stopped with exit code 0": code == 0,
                  "scenario completed": not failures}
        try:
            checks |= verify(work, owner, capture.records)
            checks["LLM requests took the expected route"] = Services.keys == {f"Bearer {llm_key}"}
        except Exception as error:
            failures.append(repr(error))
            checks["verification completed"] = False
        if proxy:
            proxy.terminate()
            proxy.wait(30)

    server.shutdown()
    print("\nChecks:")
    for name, passed in checks.items():
        print(f"  {'PASS' if passed else 'FAIL'}  {name}")
    for problem in failures + Services.problems + capture.records:
        print(f"  note: {problem}")
    print(f"\n{sum(checks.values())}/{len(checks)} passed; LLM requests: {len(Services.llm_calls)}"
          f", searches: {len(Services.searches)}, pages read: {len(Services.pages)}")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
