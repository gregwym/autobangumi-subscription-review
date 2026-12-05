import asyncio
import threading
from dataclasses import replace

from conftest import release


async def test_other_show_title_parsing_does_not_block_history_or_preview(
    plugin, rule, api, monkeypatch
):
    from module.database import Database
    from module.models import Bangumi
    from module.parser.analyser import selector

    other = Bangumi(official_title="其他番剧", title_raw="Other Show", season=1, group_name="Group")
    async with Database() as db:
        db.add(other)
        await db.commit()
        for r in (rule, other):
            torrent = release(2, url=f"https://example.test/{r.id}/2")
            torrent.name = torrent.name.replace("Example Show", r.title_raw)
            torrent.bangumi_id = r.id
            torrent.downloaded = True
            db.add(torrent)
        await db.commit()

    entered, resume, parsed = threading.Event(), threading.Event(), threading.Event()
    original = selector.parse_configured_release_title

    def parse(name):
        if "Other Show" in name:
            entered.set()
            resume.wait(timeout=5)
            parsed.set()
        return original(name)

    monkeypatch.setattr(selector, "parse_configured_release_title", parse)
    background = asyncio.create_task(plugin.bridge.sync_history(inspect_files=True))
    try:
        assert await asyncio.to_thread(entered.wait, 6)
        assert not parsed.is_set(), "历史入口被其他番剧的解析阻塞"
        response = await asyncio.wait_for(api.get(f"/review/rules/{rule.id}/history"), timeout=2)
        assert response.status_code == 200
        assert [row["episode"] for row in response.json()["episodes"]] == [2]
        preview = await asyncio.wait_for(
            api.post(f"/review/rules/{rule.id}/history/preview", json={"episodes": [2]}),
            timeout=2,
        )
        assert preview.status_code == 200
        assert [row["episode"] for row in preview.json()["episodes"]] == [2]
        assert preview.json()["related_rules"] == [rule.id]
        assert preview.json()["preview_token"]
        assert not parsed.is_set(), "请求必须在其他番剧的解析结束前返回"
    finally:
        resume.set()
        await background
    assert len(await plugin.store.candidates()) == 2
    assert plugin.test_send.await_count == 0


async def test_history_parsing_is_fresh_on_next_request(plugin, rule, api, monkeypatch):
    from module.database import Database
    from module.parser.analyser import selector

    torrent = release(2)
    torrent.bangumi_id = rule.id
    torrent.downloaded = True
    async with Database() as db:
        db.add(torrent)
        await db.commit()
    first = await api.get(f"/review/rules/{rule.id}/history")
    assert [row["episode"] for row in first.json()["episodes"]] == [2]

    original = selector.parse_configured_release_title

    def corrected(name):
        return replace(original(name), episode=3)

    monkeypatch.setattr(selector, "parse_configured_release_title", corrected)
    second = await api.get(f"/review/rules/{rule.id}/history")
    assert [row["episode"] for row in second.json()["episodes"]] == [3]
    async with Database() as db:
        updated = await db.bangumi.search_id(rule.id)
        updated.episode_offset = 10
        db.add(updated)
        await db.commit()
    third = await api.get(f"/review/rules/{rule.id}/history")
    assert [row["episode"] for row in third.json()["episodes"]] == [13]
    assert plugin.test_send.await_count == 0


def pause_first_parse(monkeypatch):
    from module.parser.analyser import selector

    entered, resume = threading.Event(), threading.Event()
    original = selector.parse_configured_release_title
    first = True

    def parse(name):
        nonlocal first
        if first:
            first = False
            entered.set()
            resume.wait(timeout=5)
        return original(name)

    monkeypatch.setattr(selector, "parse_configured_release_title", parse)
    return entered, resume


async def test_old_sync_keeps_policy_approved_after_offset_change(plugin, rule, api, monkeypatch):
    from module.database import Database

    torrent = release(2)
    torrent.bangumi_id = rule.id
    torrent.downloaded = True
    async with Database() as db:
        db.add(torrent)
        await db.commit()
    assert (await api.get(f"/review/rules/{rule.id}/history")).status_code == 200
    entered, resume = pause_first_parse(monkeypatch)
    background = asyncio.create_task(plugin.bridge.sync_history())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        async with Database() as db:
            current = await db.bangumi.search_id(rule.id)
            current.episode_offset = 10
            db.add(current)
            await db.commit()
        history = await api.get(f"/review/rules/{rule.id}/history")
        assert [r["episode"] for r in history.json()["episodes"]] == [12]
        preview = await api.post(
            f"/review/rules/{rule.id}/preview", json={"include": ["HEVC"], "mode": "backlog"}
        )
        assert preview.status_code == 200
        approved = await api.post(
            f"/review/rules/{rule.id}/approve",
            json={"preview_token": preview.json()["preview_token"]},
        )
        assert approved.status_code == 200
        before = (await plugin.store.rules(rule.id))[0]
        assert before["state"] == "approved"
    finally:
        resume.set()
        await background
    assert (await plugin.store.rules(rule.id))[0] == before
    assert [r["episode"] for r in plugin.bridge.maintenance().history(rule.id)["episodes"]] == [12]
    assert plugin.test_send.await_count == 0


async def test_old_history_read_keeps_confirmed_clear(plugin, rule, api, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    from module.database import Database

    api._transport.app.state.ctx = SimpleNamespace(is_running=False)
    torrent = release(2)
    torrent.bangumi_id = rule.id
    torrent.downloaded = True
    async with Database() as db:
        db.add(torrent)
        await db.commit()
    assert (await api.get(f"/review/rules/{rule.id}/history")).status_code == 200
    entered, resume = pause_first_parse(monkeypatch)
    old_read = asyncio.create_task(api.get(f"/review/rules/{rule.id}/history"))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        preview = await api.post(f"/review/rules/{rule.id}/history/preview", json={"episodes": [2]})
        assert preview.status_code == 200
        cleared = await api.post(
            f"/review/rules/{rule.id}/history/clear",
            json={"preview_token": preview.json()["preview_token"]},
        )
        assert cleared.status_code == 200
        assert cleared.json()["host_records"] == 1
        backup = Path(cleared.json()["backup"])
        assert (backup / "ab.sqlite3").is_file() and (backup / "review.sqlite3").is_file()
    finally:
        resume.set()
        response = await old_read
    assert response.status_code == 200
    assert response.json()["episodes"] == []
    assert all(c["status"] == "held" for c in await plugin.store.candidates(rule.id))
    assert (
        await plugin.store.call(
            lambda db: db.execute("SELECT COUNT(*) FROM delivered").fetchone()[0]
        )
        == 0
    )
    async with Database() as db:
        assert await db.torrent.search_all() == []
    assert plugin.test_send.await_count == 0
