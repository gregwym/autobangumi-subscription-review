import asyncio
import json
import sqlite3

import pytest
from conftest import release

from review_gate.policy import Policy


async def add_history(plugin, rule, ep=1):
    from module.database import Database

    t = release(ep)
    t.bangumi_id = rule.id
    t.downloaded = True
    async with Database() as db:
        db.add(t)
        await db.commit()
    await plugin.bridge.sync_history()
    return t


async def test_clear_cross_group_history_backup_and_restart(plugin, rule):
    from module.database import Database
    from module.models import Bangumi

    old = await add_history(plugin, rule)
    async with Database() as db:
        sibling = Bangumi(
            official_title=rule.official_title,
            title_raw=rule.title_raw,
            season=1,
            group_name="Other",
            filter="",
        )
        db.add(sibling)
        await db.commit()
    await plugin.bridge.capture(sibling, release(1, "AVC"))
    await plugin.bridge.capture(rule, release(2))
    await plugin.store.set_policy(rule.id, Policy(include=["HEVC"], mode="backlog"), 0)
    maintenance = plugin.bridge.maintenance()
    preview = await asyncio.to_thread(maintenance.preview, sibling.id, [1])
    assert preview["summary"]["episodes"][0]["host_records"] == 1
    result = await asyncio.to_thread(maintenance.clear, preview)
    assert result["host_records"] == 1
    assert result["held_rules"] == [rule.id, sibling.id]
    async with Database() as db:
        assert await db.torrent.search(old.id) is None
        assert await db.bangumi.search_id(rule.id)
    with sqlite3.connect(result["backup"] + "/ab.sqlite3") as db:
        assert db.execute("select downloaded from torrent where id=?", (old.id,)).fetchone()[0] == 1
    with sqlite3.connect(result["backup"] + "/review.sqlite3") as db:
        assert db.execute("select count(*) from delivered").fetchone()[0] == 1
    await plugin.bridge.sync_history()
    assert not maintenance.history(rule.id)["episodes"]
    assert all(r["state"] == "pending" for r in await plugin.store.rules())
    assert len(await plugin.store.candidates()) == 3
    await plugin.bridge.replay()
    plugin.test_send.assert_not_called()


async def test_history_clear_refuses_stale_and_keeps_other_episode(plugin, rule):
    await add_history(plugin, rule, 1)
    await add_history(plugin, rule, 2)
    m = plugin.bridge.maintenance()
    preview = m.preview(rule.id, [1])
    await plugin.bridge.capture(rule, release(3))
    with pytest.raises(ValueError, match="记录已变化"):
        m.clear(preview)
    result = await asyncio.to_thread(m.clear, m.preview(rule.id, [1]))
    assert result["cleared_episodes"] == [1]
    assert [r["episode"] for r in m.history(rule.id)["episodes"]] == [2]


async def test_deleted_rule_plugin_history_can_be_cleared(plugin, rule):
    from module.database import Database

    await add_history(plugin, rule)
    async with Database() as db:
        from sqlalchemy import text

        await db.session.execute(text("DELETE FROM torrent"))
        await db.session.execute(text("DELETE FROM bangumi"))
        await db.commit()
    m = plugin.bridge.maintenance()
    assert m.rules()[0]["missing"]
    assert m.history(rule.id)["episodes"][0]["episode"] == 1
    await asyncio.to_thread(m.clear, m.preview(rule.id, [1]))
    assert not m.history(rule.id)["episodes"]


async def test_exact_url_orphan_merges_source_without_new_download(plugin, rule):
    from module.database import Database
    from module.models import RSSItem

    downloaded = await add_history(plugin, rule)
    async with Database() as db:
        rss = RSSItem(name="RSS", url="https://example.test/rss")
        db.add(rss)
        await db.commit()
        orphan = release()
        orphan.rss_id = rss.id
        db.add(orphan)
        await db.commit()
    result = await plugin.bridge.repair_orphans()
    assert result["merged"] == [{"removed": orphan.id, "kept": downloaded.id}]
    assert result["backup"]
    async with Database() as db:
        rows = await db.torrent.search_all()
        assert len(rows) == 1
        assert rows[0].downloaded and rows[0].rss_id == rss.id
    plugin.test_send.assert_not_called()


@pytest.fixture
def host_writer():
    from module.database.combine import async_session_factory
    from sqlalchemy import event

    engine = async_session_factory.kw["bind"]

    def short_timeout(connection, _):
        cursor = connection.cursor()
        cursor.execute("PRAGMA busy_timeout=20")
        cursor.close()

    event.listen(engine.sync_engine, "connect", short_timeout)
    writer = sqlite3.connect(engine.url.database, isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    try:
        yield writer
    finally:
        writer.close()
        event.remove(engine.sync_engine, "connect", short_timeout)


async def test_scheduled_noop_never_takes_host_write_lock(plugin, rule, host_writer):
    from module.database import Database

    unrelated = release()
    unrelated.name = unrelated.name.replace("Example Show", "Unrelated Show")
    async with Database() as db:
        db.add(unrelated)
        await db.commit()

    host_writer.execute("BEGIN IMMEDIATE")
    try:
        assert await plugin.replay_task().run() == {"sent": 0, "held": 0}
        assert host_writer.execute("SELECT bangumi_id FROM torrent").fetchone() == (None,)
    finally:
        host_writer.execute("ROLLBACK")


async def test_scheduled_busy_ticks_defer_and_repair_after_release(
    plugin, rule, host_writer, caplog
):
    from module.database import Database

    orphan = release()
    async with Database() as db:
        db.add(orphan)
        await db.commit()
    run = plugin.replay_task().run
    host_writer.execute("BEGIN IMMEDIATE")
    try:
        with caplog.at_level("INFO"):
            for _ in range(5):
                assert (await run())["deferred"] is True
        assert '"state": "deferred"' in caplog.text
        assert host_writer.execute("SELECT bangumi_id FROM torrent").fetchone() == (None,)
        assert not await plugin.store.candidates(rule.id)
    finally:
        host_writer.execute("ROLLBACK")

    assert await run() == {"sent": 0, "held": 1}
    async with Database() as db:
        assert (await db.torrent.search(orphan.id)).bangumi_id == rule.id
    assert (await plugin.store.candidates(rule.id))[0]["first_seen"] == 0
    plugin.test_send.assert_not_called()


async def test_replay_surfaces_unrelated_operational_errors(plugin, monkeypatch):
    from module.database import Database
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    async def invalid_query(**_):
        async with Database() as db:
            await db.session.execute(text("SELECT * FROM missing_test_table"))

    monkeypatch.setattr(plugin.bridge, "sync_history", invalid_query)
    with pytest.raises(OperationalError, match="no such table"):
        await plugin.replay_task().run()


async def test_orphan_rechecks_current_filter_after_preflight(plugin, rule, monkeypatch):
    from module.database import Database

    orphan = release(2, "AVC")
    async with Database() as db:
        db.add(orphan)
        await db.commit()
    begin_write = Database.begin_write

    async def exclude_before_write(db):
        async with Database() as concurrent:
            stored = await concurrent.bangumi.search_id(rule.id)
            stored.filter = "AVC"
            concurrent.add(stored)
            await concurrent.commit()
        await begin_write(db)

    monkeypatch.setattr(Database, "begin_write", exclude_before_write)
    assert not (await plugin.bridge.repair_orphans())["repaired"]
    async with Database() as db:
        assert (await db.torrent.search(orphan.id)).bangumi_id is None
    assert not await plugin.store.candidates(rule.id)


async def test_unfiltered_dedup_and_v2_priority(plugin, rule):
    t1 = release(1)
    t2 = release(1, url="magnet:?v2")
    t2.name = t2.name.replace("- 01 ", "- 01v2 ")
    for t in [t1, t2, release(2, "AVC")]:
        await plugin.bridge.capture(rule, t)
    await plugin.store.set_policy(rule.id, Policy(unfiltered=True, mode="backlog"), 0)
    result = await plugin.bridge.replay()
    assert result["sent"] == 2
    calls = str(plugin.test_send.call_args_list)
    assert "magnet:?v2" in calls and "dn=AVC" in calls
    assert "dn=HEVC" not in calls
    await plugin.bridge.replay()
    assert plugin.test_send.call_count == 2


def test_unfiltered_rejects_ambiguous_conditions():
    with pytest.raises(ValueError):
        Policy(unfiltered=True, include=["HEVC"]).validate()
    with pytest.raises(ValueError):
        Policy(unfiltered=True, version_id="anything").validate()


async def test_hibike_missing_resolution_and_season_episode_ambiguity(plugin, rule):
    from review_gate.versions import variants

    rule.official_title = "吹响吧！上低音号"
    rule.season = 3
    items = []
    for ep in (1, 3, 12, 13):
        name = f"[北宇治字幕组] 吹响吧！上低音号 第三季 / Hibike! Euphonium 3 [{ep:02}][WebRip][HEVC_AAC][简繁日内封][招募时轴]"
        parsed = plugin.bridge.parsed_data(rule, name)
        assert parsed["episode"] == ep
        assert json.loads(parsed["episode_key"])[2:4] == [3, ep]
        items.append({"name": name, **parsed})
    versions = variants(items)
    assert len(versions) == 1
    assert versions[0]["count"] == 4
    assert versions[0]["codec"] == "HEVC"
    assert versions[0]["resolution"] is None


async def test_bracket_v2_is_preferred_even_when_ab_parser_omits_revision(plugin, rule):
    rule.season = 3
    name = "[北宇治字幕组] 吹响吧！上低音号 第三季 / Hibike! Euphonium 3 [03v2][WebRip][HEVC_AAC][简繁日内封][招募时轴]"
    parsed = plugin.bridge.parsed_data(rule, name)
    assert parsed["episode"] == 3
    assert parsed["revision"] == 2


async def test_exact_group_prevents_cross_season_and_repairs_old_held_row(plugin):
    from module.database import Database
    from module.models import Bangumi, Torrent
    from module.rss.engine import RSSEngine

    async with Database() as db:
        one = Bangumi(
            official_title="青之箱",
            title_raw="Ao no Hako Blue Box",
            season=1,
            group_name="喵萌奶茶屋&LoliHouse",
            filter="",
        )
        two = Bangumi(
            official_title="青之箱",
            title_raw=one.title_raw,
            season=2,
            season_offset=-1,
            group_name="LoliHouse",
            filter="",
        )
        db.add(one)
        db.add(two)
        await db.commit()
        old = Torrent(
            name="[喵萌奶茶屋&LoliHouse] 青箱 / Ao no Hako / Blue Box - 04 [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]",
            url="magnet:?old4",
            bangumi_id=two.id,
        )
        v2 = Torrent(
            name=old.name.replace("- 04 ", "- 04v2 "),
            url="magnet:?new4",
            bangumi_id=one.id,
            downloaded=True,
        )
        db.add(old)
        db.add(v2)
        await db.commit()
        assert RSSEngine(db).match_torrent(old.model_copy(), [two, one]).id == one.id
    await plugin.bridge.capture(two, old)
    await plugin.bridge.sync_history()
    assert not await plugin.store.candidates(two.id)
    assert {c["episode"] for c in await plugin.store.candidates(one.id)} == {4}
    async with Database() as db:
        assert (await db.torrent.search(old.id)).bangumi_id == one.id
        assert (await db.torrent.search(v2.id)).downloaded
    await plugin.bridge.sync_history()
    assert len(await plugin.store.candidates(one.id)) == 2
    plugin.test_send.assert_not_called()


async def test_ambiguous_season_stays_unmatched(plugin, rule):
    from module.rss.engine import RSSEngine

    newer = rule.model_copy(update={"id": 999, "season": 2})
    torrent = release()
    assert RSSEngine(None).match_torrent(torrent, [newer, rule]) is None
    assert torrent.bangumi_id is None


async def test_offset_edit_reindexes_history_and_retains_retry(plugin, rule):
    from module.database import Database

    await add_history(plugin, rule, 26)
    retry_id = await plugin.bridge.capture(rule, release(27))
    await plugin.store.reserve(await plugin.store.candidate(retry_id))
    await plugin.store.mark(retry_id, "retry")
    async with Database() as db:
        updated = await db.bangumi.search_id(rule.id)
        updated.episode_offset = -25
        updated.season_offset = 1
        db.add(updated)
        await db.commit()
    await plugin.bridge.sync_history(rule.id)
    with sqlite3.connect(plugin.store.path) as db:
        keys = [json.loads(r[0]) for r in db.execute("SELECT episode_key FROM delivered")]
        reservations = [
            json.loads(r[0]) for r in db.execute("SELECT episode_key FROM reservations")
        ]
    assert [key[:4] for key in keys] == [[rule.official_title, "episode", 2, 1]]
    assert [key[:4] for key in reservations] == [[rule.official_title, "episode", 2, 2]]
    assert (await plugin.store.candidate(retry_id))["status"] == "retry"
    assert (await plugin.store.rules())[0]["state"] == "pending"
    assert [e["episode"] for e in plugin.bridge.maintenance().history(rule.id)["episodes"]] == [1]
    await plugin.bridge.sync_history()
    with sqlite3.connect(plugin.store.path) as db:
        assert db.execute("SELECT count(*) FROM delivered").fetchone()[0] == 1


async def test_corner_bracket_group_has_selectable_subtitle_variants(plugin, rule):
    from review_gate.versions import variants

    titles = [
        f"【今晚月色真美】[女友的朋友 / 彼女の友达 / Kanojo no Tomodachi][01v3][WebRip][1080P][AVC-8bit][AAC][{sub}][无修正]"
        for sub in ("简日内嵌", "繁日内嵌")
    ]
    items = [{"name": name, **plugin.bridge.parsed_data(rule, name)} for name in titles]
    result = variants(items)
    assert len(result) == 2
    assert {v["group"] for v in result} == {"今晚月色真美"}
    assert {v["subtitle"] for v in result} == {"简日内嵌", "繁日内嵌"}
    assert all(c["episode"] == 1 and c["revision"] == 3 for c in items)


async def test_removed_rule_filter_rediscovers_existing_orphan_without_download(plugin, rule):
    from module.database import Database

    torrent = release(2, "AVC")
    async with Database() as db:
        stored = await db.bangumi.search_id(rule.id)
        stored.filter = "AVC"
        db.add(stored)
        db.add(torrent)
        await db.commit()
    assert not (await plugin.bridge.repair_orphans())["repaired"]
    async with Database() as db:
        stored = await db.bangumi.search_id(rule.id)
        stored.filter = ""
        db.add(stored)
        await db.commit()
    assert (await plugin.bridge.repair_orphans())["repaired"] == [torrent.id]
    assert (await plugin.store.rules())[0]["state"] == "pending"
    assert len(await plugin.store.candidates(rule.id)) == 1
    await plugin.bridge.replay()
    plugin.test_send.assert_not_called()


async def test_history_api_scopes_work_and_keeps_siblings_deleted_and_dedup(
    plugin, rule, api, monkeypatch
):
    from module.database import Database
    from module.models import Bangumi

    async with Database() as db:
        sibling = Bangumi(**{**rule.model_dump(), "id": None, "group_name": "Other"})
        unrelated = Bangumi(
            official_title="Unrelated", title_raw="Unrelated", season=1, group_name="Group"
        )
        db.add(sibling)
        db.add(unrelated)
        await db.commit()
        for owner, ep in [(rule, 1), (sibling, 2), (unrelated, 9)]:
            torrent = release(ep)
            torrent.bangumi_id, torrent.downloaded = owner.id, True
            db.add(torrent)
        await db.commit()
    missing = rule.model_copy(update={"id": 999})
    cid = await plugin.bridge.capture(missing, release(3))
    await plugin.store.mark(cid, "delivered")
    dedup = plugin.bridge.parse_candidate(rule, release(4).name, release(4).url)["episode_key"]
    await plugin.store.call(
        lambda db: db.execute("INSERT INTO delivered VALUES(?,?)", (dedup, release(4).url))
    )
    parse = plugin.bridge.parse_candidate

    def scoped_parse(owner, name, url):
        assert owner.official_title != unrelated.official_title, "parsed unrelated history"
        return parse(owner, name, url)

    monkeypatch.setattr(plugin.bridge, "parse_candidate", scoped_parse)
    response = await api.get(f"/review/rules/{rule.id}/history")
    assert response.status_code == 200, response.text
    assert [r["episode"] for r in response.json()["episodes"]] == [1, 2, 3, 4]
    assert response.json()["related_rules"] == [rule.id, sibling.id, missing.id]
    assert response.json()["episodes"][3]["names"] == []
    preview = await api.post(
        f"/review/rules/{rule.id}/history/preview", json={"episodes": [1, 3, 4]}
    )
    assert preview.status_code == 200, preview.text
    assert [r["episode"] for r in preview.json()["episodes"]] == [1, 3, 4]
    assert preview.json()["related_rules"] == [rule.id, sibling.id, missing.id]
    deleted = await api.get(f"/review/rules/{missing.id}/history")
    assert deleted.status_code == 200
    assert [r["episode"] for r in deleted.json()["episodes"]] == [1, 2, 3, 4]
    assert unrelated.id in plugin.bridge.mikan.catalog
    async with Database() as db:
        assert len(await db.torrent.search_all()) == 3
    plugin.test_send.assert_not_called()


async def test_history_api_keeps_review_downloads_with_native_false_flags(plugin, api):
    from module.database import Database
    from module.models import Bangumi, Torrent

    async with Database() as db:
        rule = Bangumi(
            id=51,
            official_title="更衣人偶坠入爱河",
            title_raw="Sono Bisque Doll wa Koi wo Suru",
            group_name="喵萌奶茶屋&LoliHouse",
            season=2,
            season_offset=-1,
        )
        db.add(rule)
        rows = [
            Torrent(
                bangumi_id=51,
                downloaded=ep not in (15, 16, 21),
                name=f"[喵萌奶茶屋&LoliHouse] 更衣人偶坠入爱河 / Sono Bisque Doll wa Koi wo Suru - {ep} [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕]",
                url=f"https://example.test/history/{ep}",
            )
            for ep in range(13, 23)
        ]
        for row in rows:
            db.add(row)
        await db.commit()
    for row in rows:
        cid = await plugin.bridge.capture(rule, row)
        await plugin.store.mark(cid, "delivered")
    response = await api.get("/review/rules/51/history")
    assert response.status_code == 200
    data = response.json()
    assert data["season"] == 1
    assert [row["episode"] for row in data["episodes"]] == list(range(13, 23))
    assert sum(row["host_records"] for row in data["episodes"]) == 7
    assert sum(row["review_records"] for row in data["episodes"]) == 10


@pytest.mark.parametrize("preview", [False, True])
async def test_scoped_history_preserves_other_show_records_sharing_urls(plugin, rule, api, preview):
    from module.database import Database
    from module.models import Bangumi

    await add_history(plugin, rule)
    async with Database() as db:
        other = Bangumi(official_title="Other Show", title_raw="Other Show", season=1)
        db.add(other)
        await db.commit()
    for ep in (6, 7):
        torrent = release(ep)
        await plugin.bridge.capture(rule, torrent)
        cid = await plugin.bridge.capture(other, torrent)
        candidate = await plugin.store.candidate(cid)
        if ep == 6:
            await plugin.store.reserve(candidate)
            await plugin.store.mark(cid, "retry")
            retry_id = cid
        else:
            await plugin.store.call(
                lambda db: db.execute(
                    "INSERT INTO delivered VALUES(?,?)",
                    (candidate["episode_key"], candidate["url"]),
                )
            )
    await plugin.bridge.sync_history()

    def records():
        with sqlite3.connect(plugin.store.path) as db:
            return {
                table: list(db.execute(f"SELECT * FROM {table} ORDER BY episode_key"))
                for table in ("delivered", "reservations")
            }

    before = records()
    response = (
        await api.post(f"/review/rules/{rule.id}/history/preview", json={"episodes": [1]})
        if preview
        else await api.get(f"/review/rules/{rule.id}/history")
    )
    assert response.status_code == 200, response.text
    assert records() == before
    assert (await plugin.store.candidate(retry_id))["status"] == "retry"
    assert [r["episode"] for r in plugin.bridge.maintenance().history(other.id)["episodes"]] == [7]
    plugin.test_send.assert_not_called()
