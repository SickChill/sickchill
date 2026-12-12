"""Show page and setStatus guards. Does not bind port 8081."""

import datetime
import threading
from types import SimpleNamespace

import pytest

from frontend.app import create_app
from sickchill import settings
from sickchill.common import DOWNLOADED, FAILED, SKIPPED, SNATCHED, UNAIRED, WANTED, Quality

HDTV_DOWNLOADED = Quality.compositeStatus(DOWNLOADED, Quality.HDTV)
HDTV_SNATCHED = Quality.compositeStatus(SNATCHED, Quality.HDTV)


def _episode(season, number, status, location="", title="Episode"):
    episode = SimpleNamespace(
        season=season,
        episode=number,
        status=status,
        location=location,
        name=title,
        airdate=datetime.date(2026, 12, 1),
        release_name="group",
        lock=threading.Lock(),
    )
    episode.get_sql = lambda: None
    return episode


def _show(episodes):
    show = SimpleNamespace(
        name="Status Show",
        indexerid=303,
        startyear=2020,
        imdb_id="tt0000303",
        paused=0,
        status="Continuing",
        network="NBC",
        episodes=episodes,
    )

    def get_episode(season=None, episode=None, **_kwargs):
        return episodes.get(int(season), {}).get(int(episode))

    show.get_episode = get_episode
    return show


@pytest.fixture
def client(monkeypatch, tmp_path):
    media = tmp_path / "episode.mkv"
    media.write_bytes(b"video")
    unaired = _episode(1, 1, UNAIRED, title="Future")
    skipped = _episode(1, 2, SKIPPED, title="Skip Me")
    on_disk = _episode(1, 3, SKIPPED, location=str(media), title="On Disk")
    snatched = _episode(1, 4, HDTV_SNATCHED, title="Snatched One")
    downloaded = _episode(1, 5, HDTV_DOWNLOADED, location=str(media), title="Have It")
    episodes = {1: {1: unaired, 2: skipped, 3: on_disk, 4: snatched, 5: downloaded}}
    monkeypatch.setattr(settings, "WEB_USERNAME", None)
    monkeypatch.setattr(settings, "WEB_PASSWORD", None)
    monkeypatch.setattr(settings, "WEB_COOKIE_SECRET", "test-secret")
    monkeypatch.setattr(settings, "WEB_ROOT", "")
    monkeypatch.setattr(settings, "THEME_NAME", "dark")
    monkeypatch.setattr(settings, "GUI_LANG", "en")
    monkeypatch.setattr(settings, "ANON_REDIRECT", "")
    monkeypatch.setattr(settings, "CF_AUTH_DOMAIN", "")
    monkeypatch.setattr(settings, "CF_POLICY_AUD", "")
    monkeypatch.setattr(settings, "USE_TRAKT", False)
    monkeypatch.setattr(settings, "searchQueueScheduler", None)
    monkeypatch.setattr(settings, "show_list", [_show(episodes)])
    app = create_app()
    app.config.update(TESTING=True)
    return app.test_client()


def _post(client, episodes, status):
    return client.post("/api/ui/shows/303/episodes/status", json={"episodes": episodes, "status": status})


def test_show_page_lists_episode_fields(client):
    page = client.get("/shows/303/")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "Status Show" in html
    assert "Skip Me" in html
    assert "2026-12-01" in html
    assert "Skipped" in html
    assert "pill-archived" in html
    missing = client.get("/shows/999/")
    assert missing.status_code == 404

    detail = client.get("/api/ui/shows/303")
    assert detail.status_code == 200
    body = detail.get_json()
    assert body["indexer_id"] == 303
    assert body["episodes"][1]["title"] == "Skip Me"
    episodes = client.get("/api/ui/shows/303/episodes")
    assert episodes.status_code == 200
    assert episodes.get_json()[0]["season"] == 1


def test_status_guards(client):
    refused = _post(client, ["1x1"], WANTED)
    assert refused.status_code == 200
    assert refused.get_json()["refused"] == [{"episode": "1x1", "reason": "unaired"}]
    assert refused.get_json()["updated"] == []

    no_file = _post(client, ["1x2"], HDTV_DOWNLOADED)
    assert no_file.get_json()["refused"] == [{"episode": "1x2", "reason": "downloaded_without_file"}]

    not_snatched = _post(client, ["1x2"], FAILED)
    assert not_snatched.get_json()["refused"] == [{"episode": "1x2", "reason": "failed_not_snatched_or_downloaded"}]

    wanted = _post(client, ["1x2"], WANTED)
    assert wanted.get_json()["updated"] == ["1x2"]
    assert wanted.get_json()["episodes"][1]["status"] == WANTED

    downloaded = _post(client, ["1x3"], HDTV_DOWNLOADED)
    assert downloaded.get_json()["updated"] == ["1x3"]
    assert downloaded.get_json()["episodes"][2]["status"] == HDTV_DOWNLOADED

    failed = _post(client, ["1x4"], FAILED)
    assert failed.get_json()["updated"] == ["1x4"]
    assert failed.get_json()["episodes"][3]["status"] == FAILED

    replaced = _post(client, ["1x5"], WANTED)
    assert replaced.get_json()["updated"] == ["1x5"]
    episode = settings.show_list[0].get_episode(1, 5)
    assert episode.status == WANTED
    assert episode.release_name == ""

    invalid = _post(client, ["1x2"], 999999)
    assert invalid.status_code == 400
    missing = client.post("/api/ui/shows/999/episodes/status", json={"episodes": ["1x1"], "status": WANTED})
    assert missing.status_code == 404

    listed = client.post("/api/ui/shows/303/episodes/status", json=["1x2", WANTED])
    assert listed.status_code == 400
    fractional = client.post("/api/ui/shows/303/episodes/status", json={"episodes": ["1x2"], "status": 3.9})
    assert fractional.status_code == 400
    boolean = client.post("/api/ui/shows/303/episodes/status", json={"episodes": ["1x2"], "status": True})
    assert boolean.status_code == 400


def test_string_status_is_accepted(client):
    text = client.post("/api/ui/shows/303/episodes/status", json={"episodes": ["1x2"], "status": "3"})
    assert text.status_code == 200
    assert text.get_json()["updated"] == ["1x2"]
    assert text.get_json()["episodes"][1]["status"] == WANTED


def test_unchanged_status_is_not_queued(monkeypatch):
    from sickchill.services.ui.episodes import set_episode_status

    episode = _episode(1, 2, WANTED)
    show = _show({1: {2: episode}})
    queued = []
    monkeypatch.setattr(settings, "show_list", [show])
    monkeypatch.setattr(settings, "USE_TRAKT", False)
    monkeypatch.setattr(settings, "searchQueueScheduler", SimpleNamespace(action=SimpleNamespace(add_item=queued.append)))

    detail = set_episode_status(303, ["1x2", "1x2"], WANTED)
    assert detail["updated"] == []
    assert detail["refused"] == []
    assert queued == []
    assert episode.status == WANTED

    skipped = _episode(1, 3, SKIPPED)
    show.episodes[1][3] = skipped
    detail = set_episode_status(303, ["1x3", "1x3"], WANTED)
    assert detail["updated"] == ["1x3"]
    assert detail["search_queued"] is True
    assert len(queued) == 1
    assert queued[0].segment == [skipped]
    assert skipped.status == WANTED


def test_missing_episode_is_not_created(monkeypatch):
    from sickchill.services.ui.episodes import set_episode_status

    created = []

    def get_episode(season, episode, **_kwargs):
        created.append((season, episode))
        return _episode(season, episode, SKIPPED)

    show = _show({})
    show.get_episode = get_episode
    monkeypatch.setattr(settings, "show_list", [show])
    monkeypatch.setattr(settings, "USE_TRAKT", False)
    monkeypatch.setattr(settings, "searchQueueScheduler", None)
    monkeypatch.setattr("sickchill.db.DBConnection", lambda: SimpleNamespace(select=lambda *_args, **_kwargs: []))

    detail = set_episode_status(303, ["99x999"], WANTED)
    assert detail["updated"] == []
    assert detail["refused"] == [{"episode": "99x999", "reason": "missing"}]
    assert created == []


def test_uncached_database_episode_still_changes(monkeypatch):
    from sickchill.services.ui.episodes import set_episode_status

    episode = _episode(4, 8, SKIPPED)
    created = []

    def get_episode(season, number, **_kwargs):
        created.append((season, number))
        return episode

    show = _show({})
    show.get_episode = get_episode
    monkeypatch.setattr(settings, "show_list", [show])
    monkeypatch.setattr(settings, "USE_TRAKT", False)
    monkeypatch.setattr(settings, "searchQueueScheduler", None)

    def select(query, args=None):
        assert "tv_episodes" in query
        assert args == [303, 4, 8]
        return [{"present": 1}]

    monkeypatch.setattr("sickchill.db.DBConnection", lambda: SimpleNamespace(select=select))
    detail = set_episode_status(303, ["4x8"], WANTED)
    assert created == [(4, 8)]
    assert detail["updated"] == ["4x8"]
    assert episode.status == WANTED


def test_paused_show_saves_wanted_without_a_search(monkeypatch):
    from sickchill.services.ui.episodes import set_episode_status

    wanted = _episode(1, 3, SKIPPED)
    failed = _episode(1, 4, HDTV_SNATCHED)
    show = _show({1: {3: wanted, 4: failed}})
    show.paused = 1
    queued = []
    monkeypatch.setattr(settings, "show_list", [show])
    monkeypatch.setattr(settings, "USE_TRAKT", False)
    monkeypatch.setattr(settings, "searchQueueScheduler", SimpleNamespace(action=SimpleNamespace(add_item=queued.append)))

    detail = set_episode_status(303, ["1x3"], WANTED)
    assert detail["updated"] == ["1x3"]
    assert detail["search_queued"] is False
    assert queued == []
    assert wanted.status == WANTED

    detail = set_episode_status(303, ["1x4"], FAILED)
    assert detail["updated"] == ["1x4"]
    assert detail["search_queued"] is True
    assert len(queued) == 1
    assert failed.status == FAILED


def test_sql_generation_failure_restores_the_episode(monkeypatch):
    from sickchill.services.ui.episodes import StatusUpdateError, set_episode_status

    episode = _episode(1, 3, SKIPPED)
    episode.dirty = True
    episode.release_name = "group"
    episode.get_sql = lambda: None
    show = _show({1: {3: episode}})
    queued = []
    monkeypatch.setattr(settings, "show_list", [show])
    monkeypatch.setattr(settings, "USE_TRAKT", False)
    monkeypatch.setattr(settings, "searchQueueScheduler", SimpleNamespace(action=SimpleNamespace(add_item=queued.append)))

    with pytest.raises(StatusUpdateError, match="Could not save episode status"):
        set_episode_status(303, ["1x3"], WANTED)
    assert episode.status == SKIPPED
    assert episode.release_name == "group"
    assert queued == []


def test_status_update_persists_the_sql_statement(monkeypatch):
    from sickchill.services.ui.episodes import set_episode_status

    episode = _episode(1, 3, SKIPPED)
    sql = "UPDATE tv_episodes SET status = ?"
    parameters = [WANTED]
    episode.get_sql = lambda: [sql, parameters]
    show = _show({1: {3: episode}})
    recorded = []
    monkeypatch.setattr(settings, "show_list", [show])
    monkeypatch.setattr(settings, "USE_TRAKT", False)
    monkeypatch.setattr(settings, "searchQueueScheduler", SimpleNamespace(action=SimpleNamespace(add_item=lambda _item: None)))

    def mass_action(statements):
        recorded.append(statements)

    monkeypatch.setattr("sickchill.db.DBConnection", lambda: SimpleNamespace(mass_action=mass_action))
    detail = set_episode_status(303, ["1x3"], WANTED)
    assert recorded == [[[sql, parameters]]]
    assert "1x3" in detail["updated"]
    assert episode.status == WANTED


def test_partial_episode_cache_loads_the_rest(monkeypatch):
    from sickchill.services.ui.episodes import show_detail

    cached = _episode(1, 1, SKIPPED, title="Cached")
    stored = _episode(1, 2, WANTED, title="From DB")
    show = _show({1: {1: cached}})
    loaded = []

    def load():
        loaded.append(True)
        show.episodes = {1: {1: cached, 2: stored}}

    show.load_episodes_from_db = load
    monkeypatch.setattr(settings, "show_list", [show])
    detail = show_detail(303)
    assert [row["title"] for row in detail["episodes"]] == ["Cached", "From DB"]
    assert loaded == [True]
    show_detail(303)
    assert loaded == [True]


def test_show_detail_does_not_keep_a_load_a_flush_interrupted(monkeypatch):
    from sickchill.services.ui.episodes import show_detail

    show = _show({})
    show._episodes_generation = 0
    show._episodes_load_lock = threading.Lock()
    started = threading.Event()
    release = threading.Event()
    calls = []

    def load():
        calls.append("start")
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
        calls.append("fill")
        episodes = {1: _episode(1, 1, SKIPPED, title="Partial")}
        if len(calls) > 2:
            episodes[2] = _episode(1, 2, SKIPPED, title="Rest")
        show.episodes = {1: episodes}

    show.load_episodes_from_db = load
    monkeypatch.setattr(settings, "show_list", [show])
    worker = threading.Thread(target=lambda: show_detail(303))
    worker.start()
    assert started.wait(5)
    with show._episodes_load_lock:
        show.episodes = {}
        show._episodes_generation += 1
        show._episodes_loaded = False
    release.set()
    worker.join(5)
    assert not worker.is_alive()
    assert calls == ["start", "fill"]
    assert show._episodes_loaded is False
    show_detail(303)
    assert calls == ["start", "fill", "start", "fill"]
    assert show._episodes_loaded is True


def test_failed_status_write_restores_the_episode(monkeypatch):
    from sickchill.services.ui.episodes import set_episode_status

    episode = _episode(1, 3, SKIPPED)
    episode.release_name = "group"
    episode.get_sql = lambda: ("UPDATE tv_episodes SET status = ?", [WANTED])
    show = _show({1: {3: episode}})
    queued = []
    monkeypatch.setattr(settings, "show_list", [show])
    monkeypatch.setattr(settings, "USE_TRAKT", False)
    monkeypatch.setattr(settings, "searchQueueScheduler", SimpleNamespace(action=SimpleNamespace(add_item=queued.append)))

    def mass_action(statements):
        raise RuntimeError("disk full")

    monkeypatch.setattr("sickchill.db.DBConnection", lambda: SimpleNamespace(mass_action=mass_action))
    with pytest.raises(RuntimeError, match="disk full"):
        set_episode_status(303, ["1x3"], WANTED)
    assert episode.status == SKIPPED
    assert episode.release_name == "group"
    assert queued == []


def test_empty_episode_cache_loads_from_the_database(monkeypatch):
    from sickchill.services.ui.episodes import show_detail

    loaded = []
    episode = _episode(2, 1, SKIPPED, title="Loaded")
    show = _show({})

    def load():
        loaded.append(True)
        show.episodes = {2: {1: episode}}

    show.load_episodes_from_db = load
    monkeypatch.setattr(settings, "show_list", [show])
    detail = show_detail(303)
    assert loaded == [True]
    assert detail["episodes"][0]["title"] == "Loaded"
    show_detail(303)
    assert loaded == [True]
