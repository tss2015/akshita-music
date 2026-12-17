from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from assistants.worker import AssistantWorker
from config import Config
from core.assistant_manager import AssistantManager
from core.player_supervisor import PlayerSupervisor
from database.database import Database
from database.repository import Repository
from music.player import MediaPlayer
from music.queue import Track, TrackQueue
from music.resolver import YTDLPResolver
from services.cleanup import CacheCleaner
from services.monitoring import Monitor
from services.scheduler import Scheduler
from services.statistics import Statistics
from telegram.callbacks import register_callbacks
from telegram.commands import register_handlers
from web.app import create_web_app
from web.auth import verify_telegram_login


def test_queue():
    q = TrackQueue(2)
    q.add(Track("a", "u"))
    q.add(Track("b", "v"))
    assert len(q) == 2
    assert q.pop().title == "a"


def test_config_validation():
    c = Config(1, "h", "t", 2, ["s"])
    assert c.validate() == []


def test_auth_rejects_missing():
    assert verify_telegram_login({}, "token") is False


def test_config_empty_env_and_validation(monkeypatch):
    monkeypatch.setenv("API_ID", "")
    monkeypatch.setenv("CACHE_DIR", "   ")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("PERSIST_QUEUE", "")
    monkeypatch.setenv("YTDLP_METHOD", "  download ")
    monkeypatch.setenv("WEB_PORT", "")
    cfg = Config.from_env()
    assert cfg.cache_dir == Path("cache")
    assert cfg.database_url == "sqlite:///data/tss_music.db"
    assert cfg.persist_queue is True
    assert cfg.web_port == 8080
    assert cfg.ytdlp_method == "download"

    bad = Config(1, "h", "t", 2, ["s"], web_port=70000, ytdlp_method="bogus", ytdlp_timeout=0)
    errs = bad.validate()
    assert any("WEB_PORT" in e for e in errs)
    assert any("YTDLP_METHOD" in e for e in errs)
    assert any("YTDLP_TIMEOUT" in e for e in errs)


def test_track_from_dict_ignores_unknown_and_keeps_legacy():
    legacy = {"title": "Song", "url": "https://example.com/1", "future_field": 123}
    t = Track.from_dict(legacy)
    assert t.title == "Song"
    assert t.audio_url == ""
    assert t.file_path == ""
    assert t.http_headers == {}


def test_auth_valid_and_edge_cases():
    token = "123456:ABC-DEF"
    payload = {"id": "42", "first_name": "Alice", "auth_date": str(int(time.time()))}
    check = "\n".join(f"{k}={payload[k]}" for k in sorted(payload))
    secret = hashlib.sha256(token.encode()).digest()
    payload["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()

    assert verify_telegram_login(payload, token) is True
    assert verify_telegram_login(payload, "") is False
    assert verify_telegram_login({**payload, "auth_date": "not-a-num"}, token) is False
    assert verify_telegram_login({**payload, "auth_date": None}, token) is False
    assert verify_telegram_login({**payload, "hash": None}, token) is False


def test_database_memory_and_concurrency():
    async def run():
        db = Database("sqlite:///:memory:")
        with pytest.raises(RuntimeError):
            await db.get("ns", "k")
        await db.connect()
        await asyncio.gather(*(db.set("player", str(i), {"n": i}) for i in range(10)))
        vals = await asyncio.gather(*(db.get("player", str(i)) for i in range(10)))
        assert [v["n"] for v in vals] == list(range(10))
        await db.incr("requests", 2)
        await db.incr("requests", 3)
        assert await db.stats() == {"requests": 5}
        await db.close()
        await db.close()  # idempotent

    asyncio.run(run())


def test_resolver_split_video_formats_and_expiry():
    future_exp = int(time.time()) + 3600
    fake_info = {
        "id": "vid123",
        "title": "Demo Video",
        "webpage_url": "https://www.youtube.com/watch?v=vid123",
        "uploader": "Channel",
        "duration": 180,
        "extractor_key": "Youtube",
        "http_headers": {"User-Agent": "TestUA/1.0\r\n", "Accept": "*/*"},
        "requested_formats": [
            {
                "url": f"https://cdn.example/video.mp4?expire={future_exp + 500}",
                "vcodec": "avc1",
                "acodec": "none",
            },
            {
                "url": f"https://cdn.example/audio.m4a?expire={future_exp}",
                "vcodec": "none",
                "acodec": "mp4a",
            },
        ],
    }

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, target, download=False):
            return {"entries": [None, fake_info]}

    async def run():
        resolver = YTDLPResolver(method="stream")
        with patch("music.resolver.yt_dlp.YoutubeDL", FakeYDL):
            track = await resolver.search_or_url("demo song", 7, "Bob", "video")
        assert track.media_id == "vid123"
        assert track.stream_url.startswith("https://cdn.example/video.mp4")
        assert track.audio_url.startswith("https://cdn.example/audio.m4a")
        assert track.stream_expires_at == float(future_exp)
        assert track.http_headers["User-Agent"] == "TestUA/1.0"

        # Fresh stream is reused without calling yt-dlp again.
        with patch("music.resolver.yt_dlp.YoutubeDL", side_effect=AssertionError("should not extract")):
            prepared = await resolver.prepare(track)
        assert prepared.stream_url == track.stream_url

        # Empty query rejected.
        with pytest.raises(ValueError):
            await resolver.search_or_url("   ")

    asyncio.run(run())


def test_resolver_handles_none_info_and_empty_entries():
    class EmptyYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, target, download=False):
            return None

    async def run():
        resolver = YTDLPResolver(method="stream")
        with patch("music.resolver.yt_dlp.YoutubeDL", EmptyYDL):
            with pytest.raises(RuntimeError, match="No media found"):
                await resolver.search_or_url("https://example.com/missing")
            with pytest.raises(RuntimeError, match="No media found"):
                await resolver.stream_url(Track("t", "https://example.com/missing"))

    asyncio.run(run())


def test_resolver_download_and_cache_reuse(tmp_path: Path):
    calls = {"count": 0}

    class FakeDownloadYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, target, download=False):
            calls["count"] += 1
            out = Path(self.opts["outtmpl"].replace("%(ext)s", "m4a"))
            out.write_bytes(b"fake-audio-data")
            return {
                "id": "abc",
                "title": "Cached Song",
                "requested_downloads": [{"filepath": str(out)}],
            }

    async def run():
        resolver = YTDLPResolver(method="download", cache_dir=tmp_path)
        t1 = Track("Cached Song", "https://example.com/abc", media_id="abc", source="youtube")
        with patch("music.resolver.yt_dlp.YoutubeDL", FakeDownloadYDL):
            await resolver.prepare(t1)
        assert calls["count"] == 1
        assert Path(t1.file_path).read_bytes() == b"fake-audio-data"

        # Second track with same ID reuses cached file without re-downloading.
        t2 = Track("Cached Song", "https://example.com/abc", media_id="abc", source="youtube")
        with patch("music.resolver.yt_dlp.YoutubeDL", side_effect=AssertionError("should reuse cache")):
            await resolver.prepare(t2)
        assert t2.file_path == t1.file_path

        # Live tracks skip download and fall back to stream_url.
        live = Track("Live", "https://example.com/live", is_live=True)
        resolver.stream_url = AsyncMock(side_effect=lambda tr: setattr(tr, "stream_url", "https://cdn/live.m3u8") or tr)
        await resolver.prepare(live)
        assert live.stream_url == "https://cdn/live.m3u8"
        assert live.file_path == ""

    asyncio.run(run())


def test_resolver_cli_and_auto_fallback(tmp_path: Path):
    payload = {
        "id": "cli1",
        "title": "CLI Track",
        "webpage_url": "https://example.com/cli1",
        "url": "https://cdn.example/cli1.opus",
        "http_headers": {"User-Agent": "CLI-UA"},
    }

    class FakeProc:
        def __init__(self, rc, stdout, stderr=b""):
            self.returncode = rc
            self._stdout = stdout
            self._stderr = stderr
            self.killed = False

        async def communicate(self):
            return self._stdout, self._stderr

        def kill(self):
            self.killed = True

    async def run():
        # Pure CLI method succeeds even with warning text on stderr when rc == 0.
        seen_cmds = []

        async def fake_exec(*cmd, **kwargs):
            seen_cmds.append(cmd)
            return FakeProc(0, json.dumps(payload).encode(), b"WARNING: harmless")

        cli_resolver = YTDLPResolver(method="cli", cache_dir=tmp_path, js_runtime="node")
        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            t = await cli_resolver.search_or_url("--not-a-flag")
        assert t.stream_url == "https://cdn.example/cli1.opus"
        assert "--" in seen_cmds[0]
        assert seen_cmds[0][-1] == "ytsearch1:--not-a-flag"
        assert "--js-runtimes" in seen_cmds[0]

        # Auto method falls back stream -> cli -> download.
        auto_resolver = YTDLPResolver(method="auto", cache_dir=tmp_path)
        auto_resolver.stream_url = AsyncMock(side_effect=RuntimeError("stream fail"))
        auto_resolver.cli_stream_url = AsyncMock(side_effect=RuntimeError("cli fail"))
        dl_file = tmp_path / "audio" / "youtube_x1.m4a"
        dl_file.parent.mkdir(parents=True, exist_ok=True)

        async def fake_dl(tr, force=False):
            dl_file.write_bytes(b"ok")
            tr.file_path = str(dl_file)
            return tr

        auto_resolver.download = AsyncMock(side_effect=fake_dl)
        tr = Track("X", "https://example.com/x1", media_id="x1")
        await auto_resolver.prepare(tr)
        assert tr.file_path == str(dl_file)

    asyncio.run(run())


def test_media_player_stream_variants(tmp_path: Path):
    player = MediaPlayer(assistant=SimpleNamespace(), resolver=SimpleNamespace())

    # Video with split audio URL and headers (only safe headers, User-Agent last).
    vid = Track(
        "V",
        "https://youtube.com/watch?v=1",
        media_type="video",
        stream_url="https://cdn/v.mp4",
        audio_url="https://cdn/a.m4a",
        http_headers={"User-Agent": "UA", "Accept": "*/*", "Referer": "https://ref"},
    )
    ms_vid = player.stream(vid)
    assert ms_vid.camera is not None and ms_vid.microphone is not None
    assert "https://cdn/a.m4a" in ms_vid.microphone.path
    assert "https://cdn/v.mp4" in ms_vid.camera.path
    assert list(ms_vid._headers.keys()) == ["Referer", "User-Agent"]

    # Local downloaded file skips headers and audio_path.
    local = tmp_path / "song.mp4"
    local.write_bytes(b"bytes")
    loc_track = Track(
        "L",
        "https://youtube.com/watch?v=2",
        media_type="video",
        stream_url="https://cdn/v.mp4",
        audio_url="https://cdn/a.m4a",
        file_path=str(local),
        http_headers={"User-Agent": "UA"},
    )
    ms_loc = player.stream(loc_track)
    assert ms_loc._media_path == str(local)
    assert ms_loc._audio_path is None
    assert ms_loc._headers is None


def test_assistant_worker_lifecycle_and_counts():
    class FakeClient:
        def __init__(self, *args, **kwargs):
            self.started = False
            self.stopped = False

        async def start(self):
            self.started = True

        async def stop(self):
            self.stopped = True

    class NotInCallError(Exception):
        pass

    class FakeCallsNoStop:
        """Mimics py-tgcalls 2.x/3.x (no .stop() method)."""

        def __init__(self, client):
            self.client = client
            self.played = []
            self.left = []
            self.handlers = []

        def on_update(self):
            def deco(fn):
                self.handlers.append(fn)
                return fn

            return deco

        async def start(self):
            pass

        async def play(self, chat_id, stream):
            self.played.append((chat_id, stream))

        async def pause(self, chat_id):
            pass

        async def resume(self, chat_id):
            pass

        async def leave_call(self, chat_id):
            if chat_id == -999:
                raise NotInCallError()
            self.left.append(chat_id)

    class FailingCalls(FakeCallsNoStop):
        async def start(self):
            raise RuntimeError("boom")

    async def run():
        # Failed PyTgCalls.start leaves online=False and stops client.
        created_clients = []

        def make_client(*args, **kwargs):
            c = FakeClient(*args, **kwargs)
            created_clients.append(c)
            return c

        w_fail = AssistantWorker(1, "sess", 1, "h")
        with patch("assistants.worker.Client", side_effect=make_client), patch(
            "assistants.worker.PyTgCalls", FailingCalls
        ):
            with pytest.raises(RuntimeError, match="boom"):
                await w_fail.start()
        assert w_fail.online is False
        assert created_clients[-1].stopped is True

        # Normal lifecycle tracks multiple active chats and stops cleanly without calls.stop().
        w = AssistantWorker(1, "sess", 1, "h")
        with patch("assistants.worker.Client", side_effect=make_client), patch(
            "assistants.worker.PyTgCalls", FakeCallsNoStop
        ):
            assert await w.start() is True
            await w.play(-1001, "s1")
            await w.play(-1002, "s2")
            assert w.voice_chats == 2
            await w.leave(-999)  # benign NotInCallError ignored
            assert w.voice_chats == 2
            calls_ref = w.calls
            await w.stop()
        assert w.online is False
        assert w.voice_chats == 0
        assert set(calls_ref.left) == {-1001, -1002}
        assert created_clients[-1].stopped is True

    asyncio.run(run())


def test_supervisor_reuses_single_assistant_and_advances():
    class FakeWorker:
        def __init__(self, index):
            self.index = index
            self.online = True
            self.maintenance = False
            self.errors = 0
            self.active_chats = set()
            self.played = []
            self.left = []
            self.fail_next = False
            self.on_stream_end = None
            self.on_call_closed = None

        @property
        def voice_chats(self):
            return len(self.active_chats)

        def set_handlers(self, on_stream_end=None, on_call_closed=None):
            self.on_stream_end = on_stream_end
            self.on_call_closed = on_call_closed

        async def play(self, chat_id, stream):
            if self.fail_next:
                self.fail_next = False
                self.errors += 1
                raise RuntimeError("play failed")
            self.active_chats.add(int(chat_id))
            self.played.append(int(chat_id))

        async def pause(self, chat_id):
            pass

        async def resume(self, chat_id):
            pass

        async def leave(self, chat_id):
            self.active_chats.discard(int(chat_id))
            self.left.append(int(chat_id))

        def score(self):
            return self.voice_chats * 5 + self.errors * 2

    class FakeResolver:
        async def search_or_url(self, q, uid, uname, mt):
            return Track(q, f"https://example.com/{q}", media_type=mt, stream_url=f"https://cdn/{q}")

        async def prepare(self, track, force_refresh=False):
            if not track.stream_url:
                track.stream_url = f"https://cdn/{track.title}"
            return track

    async def run():
        cfg = Config(1, "h", "t", 2, ["s"], database_url="sqlite:///:memory:")
        db = Database(cfg.database_url)
        await db.connect()
        repo = Repository(db)

        am = AssistantManager(cfg)
        w1 = FakeWorker(1)
        am.workers[1] = w1

        sup = PlayerSupervisor(cfg, am, repo, resolver=FakeResolver())

        await sup.enqueue(-100, "song1", 1, "U")
        await sup.enqueue(-100, "song2", 1, "U")
        await sup.enqueue(-100, "song3", 1, "U")

        t1 = await sup.play_next(-100)
        assert t1.title == "song1"
        assert sup.state(-100).assistant == 1

        # Enqueue while playing preserves current/assistant in persistence.
        await sup.enqueue(-100, "song4", 1, "U")
        saved = await repo.load_player(-100)
        assert saved["current"]["title"] == "song1"
        assert saved["assistant"] == 1

        # Pause/resume return True when playing.
        assert await sup.pause(-100) is True
        assert sup.state(-100).paused is True
        assert await sup.resume(-100) is True
        assert sup.state(-100).paused is False

        # Skip seamlessly reuses single assistant 1 without leaving the call.
        t2 = await sup.skip(-100)
        assert t2.title == "song2"
        assert sup.state(-100).assistant == 1
        assert w1.left == []

        # Stream end auto-advances to song3.
        t3 = await sup.handle_stream_end(-100, 1)
        assert t3.title == "song3"

        # Stale stream end from wrong assistant is ignored.
        assert await sup.handle_stream_end(-100, 99) is None
        assert sup.state(-100).current.title == "song3"

        # Playback failure does not double-count assistant errors and clears volatile stream_url.
        w1.fail_next = True
        with pytest.raises(RuntimeError, match="play failed"):
            await sup.skip(-100)
        assert w1.errors == 1
        assert sup.state(-100).current is None
        assert sup.state(-100).queue.items[0].title == "song4"
        assert sup.state(-100).queue.items[0].stream_url == ""

        # Can replay after failure using the same single assistant.
        t4 = await sup.play_next(-100)
        assert t4.title == "song4"

        # Call closed clears state.
        await sup.handle_call_closed(-100, 1)
        assert sup.state(-100).current is None
        assert sup.state(-100).assistant is None

        # Pause when idle returns False.
        assert await sup.pause(-100) is False

        # Stop clears everything and allows subsequent playback.
        await sup.enqueue(-100, "song5", 1, "U")
        await sup.play_next(-100)
        await sup.stop(-100)
        assert sup.state(-100).assistant is None
        assert len(sup.state(-100).queue) == 0
        await sup.enqueue(-100, "song6", 1, "U")
        assert (await sup.play_next(-100)).title == "song6"

        await db.close()

    asyncio.run(run())


def test_commands_and_callbacks_edge_cases():
    class FakeBot:
        def __init__(self):
            self.msg_handlers = {}
            self.cb_handlers = []

        def on_message(self, flt):
            def deco(fn):
                self.msg_handlers[fn.__name__] = fn
                return fn

            return deco

        def on_callback_query(self, flt):
            def deco(fn):
                self.cb_handlers.append(fn)
                return fn

            return deco

    async def run():
        bot = FakeBot()
        sup = SimpleNamespace(
            enqueue=AsyncMock(return_value=Track("T", "u")),
            state=lambda cid: SimpleNamespace(queue=TrackQueue(10), current=None),
            pause=AsyncMock(return_value=False),
            resume=AsyncMock(return_value=False),
            skip=AsyncMock(return_value=None),
            shuffle=AsyncMock(),
            clear=AsyncMock(),
            stop=AsyncMock(),
            play_next=AsyncMock(return_value=Track("T", "u", artist="A")),
        )
        stats = SimpleNamespace(inc=AsyncMock())
        register_handlers(bot, sup, stats, owner_id=1)
        await register_callbacks(bot, sup)

        # Anonymous admin (from_user is None) + caption command.
        replies = []
        msg = SimpleNamespace(
            chat=SimpleNamespace(id=-100123),
            from_user=None,
            sender_chat=SimpleNamespace(id=-100123, title="Group"),
            text=None,
            caption="/play hello world",
            command=["play", "hello", "world"],
            reply_text=AsyncMock(side_effect=lambda text, **kw: replies.append(text)),
        )
        await bot.msg_handlers["play"](bot, msg)
        sup.enqueue.assert_awaited_once_with(-100123, "hello world", -100123, "Group", False)
        assert any("Queued: T" in r for r in replies)

        # Pause when nothing is playing reports accurately.
        replies.clear()
        await bot.msg_handlers["pause"](bot, msg)
        assert "Nothing is playing" in replies[-1]

        # Callback rejects mismatched chat target.
        cb = bot.cb_handlers[0]
        answers = []
        bad_q = SimpleNamespace(
            data="start:-999999",
            message=SimpleNamespace(chat=SimpleNamespace(id=-100123), edit_text=AsyncMock()),
            answer=AsyncMock(side_effect=lambda text, **kw: answers.append(text)),
        )
        await cb(bot, bad_q)
        assert answers == ["Invalid chat target"]
        sup.play_next.assert_not_awaited()

        # Callback does NOT double-answer when edit_text fails.
        class MessageNotModified(Exception):
            pass

        answers.clear()
        ok_q = SimpleNamespace(
            data="start:-100123",
            message=SimpleNamespace(
                chat=SimpleNamespace(id=-100123),
                edit_text=AsyncMock(side_effect=MessageNotModified()),
            ),
            answer=AsyncMock(side_effect=lambda text, **kw: answers.append(text)),
        )
        await cb(bot, ok_q)
        assert answers == ["Started"]

    asyncio.run(run())


def test_cleanup_monitoring_scheduler(tmp_path: Path):
    # Missing cache dir returns 0 safely.
    cleaner = CacheCleaner(tmp_path / "does-not-exist", max_gb=1, min_free_gb=0)
    assert cleaner.cleanup() == 0

    # Removes oldest files when over max_bytes.
    cache = tmp_path / "cache"
    cache.mkdir()
    f1 = cache / "old.bin"
    f2 = cache / "new.bin"
    f1.write_bytes(b"123456")
    f2.write_bytes(b"abcdef")
    cleaner2 = CacheCleaner(cache, max_gb=0, min_free_gb=0)
    removed = cleaner2.cleanup()
    assert removed == 12

    # Monitor handles net_io_counters() returning None.
    with patch("services.monitoring.psutil.net_io_counters", return_value=None):
        snap = Monitor().snapshot()
    assert snap["net_sent"] == 0 and snap["net_recv"] == 0

    # Scheduler rejects non-positive intervals.
    async def run_sched():
        s = Scheduler()
        with pytest.raises(ValueError):
            s.add(lambda: asyncio.sleep(0), 0)
        await s.stop()

    asyncio.run(run_sched())


def test_web_app_endpoints(tmp_path: Path, monkeypatch):
    # Change CWD to confirm index.html resolves independently of working directory.
    monkeypatch.chdir(tmp_path)

    async def run():
        cfg = Config(1, "h", "tok", 42, ["s"], database_url="sqlite:///:memory:")
        db = Database(cfg.database_url)
        await db.connect()
        stats = Statistics(db)
        am = AssistantManager(cfg)
        sup = PlayerSupervisor(cfg, am, Repository(db))
        sup.state(-100)  # idle player should NOT count as active
        app = create_web_app(cfg, sup, am, Monitor(), stats)

        async with TestClient(TestServer(app)) as client:
            r = await client.get("/health")
            assert r.status == 200
            body = await r.json()
            assert body["active_players"] == 0

            r_idx = await client.get("/")
            assert r_idx.status == 200
            assert "TSS Music" in await r_idx.text()

            r_auth = await client.post("/auth/telegram", data={"id": "abc"})
            assert r_auth.status == 401

            def sign(fields):
                data = dict(fields)
                data["auth_date"] = str(int(time.time()))
                check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
                secret = hashlib.sha256(cfg.bot_token.encode()).digest()
                data["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
                return data

            assert (await client.post("/auth/telegram", data=sign({"id": "abc"}))).status == 400
            assert (await client.post("/auth/telegram", data=sign({"id": "99"}))).status == 403
            r_ok = await client.post("/auth/telegram", data=sign({"id": "42"}))
            assert r_ok.status == 200
            assert (await r_ok.json())["user_id"] == 42

        await db.close()

    asyncio.run(run())


def test_preflight_script_runs_directly():
    import subprocess

    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, str(repo_root / "scripts" / "preflight.py")],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Python imports: OK" in proc.stdout
    assert "yt-dlp module: OK" in proc.stdout


def test_worker_update_handlers_stream_end_and_chat_closed():
    from pytgcalls.types import ChatUpdate, Device, StreamEnded

    ended = []
    closed = []

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def start(self):
            pass

        async def stop(self):
            pass

    class FakeCalls:
        def __init__(self, client):
            self.cb = None

        def on_update(self):
            def deco(fn):
                self.cb = fn
                return fn

            return deco

        async def start(self):
            pass

        async def play(self, chat_id, stream):
            pass

        async def leave_call(self, chat_id):
            pass

    async def on_end(cid, idx):
        ended.append((cid, idx))

    async def on_close(cid, idx):
        closed.append((cid, idx))

    async def run():
        w = AssistantWorker(1, "sess", 1, "h", on_stream_end=on_end, on_call_closed=on_close)
        with patch("assistants.worker.Client", FakeClient), patch(
            "assistants.worker.PyTgCalls", FakeCalls
        ):
            await w.start()
            await w.play(-10050, "stream")
            assert w.voice_chats == 1
            cb = w.calls.cb
            # VIDEO end is ignored to avoid double-skipping video+audio streams.
            await cb(w.calls, StreamEnded(-10050, StreamEnded.Type.VIDEO, Device.MICROPHONE))
            assert ended == []
            # AUDIO end triggers auto-advance.
            await cb(w.calls, StreamEnded(-10050, StreamEnded.Type.AUDIO, Device.MICROPHONE))
            assert ended == [(-10050, 1)]
            # CLOSED_VOICE_CHAT discards active chat and notifies handler.
            await cb(w.calls, ChatUpdate(-10050, ChatUpdate.Status.CLOSED_VOICE_CHAT))
            assert closed == [(-10050, 1)]
            assert w.voice_chats == 0
            await w.stop()

    asyncio.run(run())


def test_resolver_search_cli_timeout_and_live_match_filter(tmp_path: Path):
    class FlatYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, target, download=False):
            return {
                "entries": [
                    {"_type": "url", "id": "id1", "title": "First", "url": "https://www.youtube.com/watch?v=id1"},
                    {"_type": "url", "id": "id2", "title": "Second", "url": "https://www.youtube.com/watch?v=id2"},
                ]
            }

    class LiveYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, target, download=False):
            mf = self.opts.get("match_filter")
            if mf and mf({"id": "lv", "is_live": True}):
                return None
            return {"id": "lv", "is_live": True}

    class HangingProc:
        def __init__(self):
            self.returncode = -9
            self.killed = False

        async def communicate(self):
            if not self.killed:
                await asyncio.sleep(5)
            return b"", b""

        def kill(self):
            self.killed = True

    async def run():
        r = YTDLPResolver(method="stream", cache_dir=tmp_path)
        with patch("music.resolver.yt_dlp.YoutubeDL", FlatYDL):
            items = await r.search("lofi", limit=2)
        assert [x.title for x in items] == ["First", "Second"]
        # Flat webpage URLs must not be cached as resolved direct stream URLs.
        assert all(x.stream_url == "" for x in items)

        # CLI timeout kills subprocess cleanly.
        proc = HangingProc()
        r_cli = YTDLPResolver(method="cli", timeout=1)

        async def fake_exec(*cmd, **kw):
            return proc

        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            with pytest.raises(RuntimeError, match="timed out"):
                await r_cli.cli_stream_url(Track("Slow", "https://example.com/slow"))
        assert proc.killed is True

        # Download falls back to stream_url when match_filter detects a live stream.
        r_dl = YTDLPResolver(method="download", cache_dir=tmp_path)
        r_dl.stream_url = AsyncMock(side_effect=lambda tr: setattr(tr, "stream_url", "https://cdn/live.m3u8") or tr)
        tr = Track("Unknown Live", "https://example.com/live")
        with patch("music.resolver.yt_dlp.YoutubeDL", LiveYDL):
            await r_dl.download(tr)
        assert tr.is_live is True
        assert tr.stream_url == "https://cdn/live.m3u8"

    asyncio.run(run())


def test_bot_main_cleans_up_on_startup_failure(monkeypatch):
    import bot as bot_mod

    closed = {"db": False, "assistants": False}
    cfg = Config(1, "h", "t", 2, ["s"], database_url="sqlite:///:memory:")

    class FakeDB:
        def __init__(self, url):
            pass

        async def connect(self):
            pass

        async def close(self):
            closed["db"] = True

    class FakeAM:
        def __init__(self, c):
            self.workers = {}

        async def start(self):
            pass

        def choose(self):
            return None

        async def stop(self):
            closed["assistants"] = True

    monkeypatch.setattr(bot_mod.Config, "from_env", classmethod(lambda cls: cfg))
    monkeypatch.setattr(bot_mod, "Database", FakeDB)
    monkeypatch.setattr(bot_mod, "AssistantManager", FakeAM)

    with patch.object(Config, "ensure_dirs", lambda self: None), patch.object(
        bot_mod, "setup_logging", lambda level: None
    ):
        with pytest.raises(RuntimeError, match="assistant"):
            asyncio.run(bot_mod.main())
    assert closed == {"db": True, "assistants": True}
