"""Real quick-fork API, onboarding and persistence, with a stand-in CLI process.

Conversation eligibility, stage_child and build_command are not stubbed. The
stand-in accepts Claude's arguments and stdin; provider traffic is tested in
test_routing, and the actual CLI/MCP comparison is a separate probe.
"""

import asyncio
import os
import sys
import time
from urllib.parse import urlsplit

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_launcher import config, profile, routing, store, transcripts
from claude_launcher.daemon import actors, harness
from claude_launcher.daemon.api import build_app
from claude_launcher.daemon.manager import SessionManager


@pytest.mark.skipif(os.name == "nt", reason="the stand-in CLI uses a POSIX executable script")
def test_quick_fork_onboards_and_persists_its_original_family(tmp_path, monkeypatch):
    cli = tmp_path / "claude-stand-in"
    cli.write_text(f"#!{sys.executable}\nimport sys\nprint('READY', flush=True)\n"
                   "for line in sys.stdin:\n print('received', flush=True)\n")
    cli.chmod(0o700)
    monkeypatch.setattr(config, "claude_bin", lambda: str(cli))
    store.update(lambda d: d.update({"metering": False, "spawn": {"enabled": True}}))
    prof = profile.create("family")
    base = routing.local_url(routing.candidate_ports(routing.fingerprint("https://u/", {}))[0])
    store.set_profile_field("family", "env", {"ANTHROPIC_BASE_URL": base})

    async def scenario():
        mgr = SessionManager(idle_threshold=0.05, scrollback=50, restore_default=True)
        app = build_app(mgr, "synthetic", started_at=time.monotonic())
        async with TestClient(TestServer(app)) as client:
            try:
                origin = mgr.create(harness.SessionDef(
                    name="origin", profile="family", cwd=str(tmp_path)))
                transcript = transcripts.project_dir(prof.config_dir, origin.sdef.cwd)
                transcript.mkdir(parents=True, exist_ok=True)
                (transcript / f"{origin.sdef.conversation_id}.jsonl").write_text("{}")
                headers = {"Authorization": "Bearer synthetic",
                           actors.HEADER: actors.header_value(actors.CFLOW, "origin")}
                resp = await client.post("/api/sessions/origin/quick-fork", headers=headers,
                                         json={"task": "Return only the category candidate.",
                                               "self_merge_allowed": True})
                doc = await resp.json()
                assert resp.status == 201, doc
                child = mgr.get(doc["session"]["name"])
                assert child.sdef.quick_fork_of == "origin"
                assert child.sdef.fork_affinity == "origin"
                assert child.sdef.conversation_id != origin.sdef.conversation_id
                assert child.sdef.task.startswith("---\n# claunch quick-fork:")
                assert child.sdef.task.endswith("Return only the category candidate.")
                restored = harness.SessionDef.from_dict(child.sdef.to_dict())
                assert restored.fork_affinity == "origin"
                _, env, _ = harness.build_command(restored)
                route = routing.split_session_route(urlsplit(env["ANTHROPIC_BASE_URL"]).path)
                assert route[:2] == (child.sdef.name, "origin")
            finally:
                await mgr.shutdown_all()

    asyncio.run(scenario())
