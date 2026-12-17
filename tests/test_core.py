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
from music.resolver import YTDLPResolver, inspect_cookies_file, normalize_netscape_cookies
from services.admin import AdminService
from services.cleanup import CacheCleaner
from services.monitoring import Monitor
from services.scheduler import Scheduler
from services.statistics import Statistics
from telegram.callbacks import register_callbacks
from telegram.commands import register_handlers
from web.app import create_web_app
from web.auth import create_session_token, verify_session_token, verify_telegram_login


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
    assert cfg.database_url == "sqlite:///data/akshita_music.db"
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
            assert "Akshita Music Bot" in await r_idx.text()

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


def test_config_sudo_log_group_and_session_secret(monkeypatch):
    monkeypatch.setenv("API_ID", "10")
    monkeypatch.setenv("API_HASH", "hash")
    monkeypatch.setenv("BOT_TOKEN", "123:tok")
    monkeypatch.setenv("OWNER_ID", "100")
    monkeypatch.setenv("ASSISTANT_1_SESSION", "sess")
    monkeypatch.setenv("SUDO_USERS", "200, 300 200;bad,-5,0,400")
    monkeypatch.setenv("LOG_GROUP_ID", "-100999888")
    monkeypatch.setenv("BOT_USERNAME", "@AkshitaMusicBot")
    monkeypatch.setenv("WEB_BASE_URL", "https://bot.example.com/")
    monkeypatch.setenv("WEB_SESSION_SECRET", "super-secret")

    cfg = Config.from_env()
    assert cfg.sudo_users == [200, 300, 400]
    assert cfg.log_group_id == -100999888
    assert cfg.bot_username == "AkshitaMusicBot"
    assert cfg.web_base_url == "https://bot.example.com"
    assert cfg.web_session_secret == "super-secret"


def test_session_tokens_and_sudo_db_migration(tmp_path: Path):
    tok = create_session_token(555, "sec", ttl=120)
    assert verify_session_token(tok, "sec") == 555
    assert verify_session_token(tok, "wrong") is None
    assert verify_session_token(tok + "x", "sec") is None
    assert verify_session_token("bad", "sec") is None
    # Expired token rejected.
    uid, _, sig = tok.split(".")
    assert verify_session_token(f"{uid}.1.{sig}", "sec") is None

    # Legacy admins table without name/added_by/added_at migrates cleanly.
    import sqlite3

    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE admins (telegram_id INTEGER PRIMARY KEY, role TEXT NOT NULL)")
    conn.execute("INSERT INTO admins VALUES (777, 'sudo')")
    conn.commit()
    conn.close()

    async def run():
        db = Database(f"sqlite:///{db_file}")
        await db.connect()
        repo = Repository(db)
        assert await repo.is_sudo(777) is True
        sudos = await repo.list_sudo()
        assert sudos[0]["telegram_id"] == 777
        assert sudos[0]["name"] == ""
        await repo.upsert_group(-1001, title="Test Group")
        assert (await repo.get_group(-1001))["title"] == "Test Group"
        await db.close()

    asyncio.run(run())


def test_admin_service_sudo_groups_logs_and_tokens(tmp_path: Path):
    async def run():
        cfg = Config(
            1,
            "h",
            "tok",
            owner_id=42,
            assistant_sessions=["s"],
            database_url="sqlite:///:memory:",
            sudo_users=[77],
            log_group_id=-100500,
        )
        db = Database(cfg.database_url)
        await db.connect()
        repo = Repository(db)
        sent = []
        fake_bot = SimpleNamespace(
            me=SimpleNamespace(id=999, username="AkshitaMusicBot"),
            is_connected=True,
            get_users=AsyncMock(return_value=SimpleNamespace(first_name="Asha", last_name="R")),
            get_chat=AsyncMock(
                return_value=SimpleNamespace(
                    id=-100200,
                    title="Private Lounge",
                    username=None,
                    type="supergroup",
                    invite_link=None,
                    members_count=25,
                )
            ),
            create_chat_invite_link=AsyncMock(
                return_value=SimpleNamespace(invite_link="https://t.me/+abc123")
            ),
            leave_chat=AsyncMock(),
            send_message=AsyncMock(side_effect=lambda cid, text, **kw: sent.append((cid, text))),
        )
        admin = AdminService(cfg, repo, bot=fake_bot)

        assert admin.is_owner(42) is True
        assert await admin.is_sudo(42) is True
        assert await admin.is_sudo(77) is True
        assert await admin.is_sudo(88) is False

        with pytest.raises(ValueError):
            await admin.add_sudo(42, actor_id=42)
        with pytest.raises(ValueError):
            await admin.add_sudo(-10, actor_id=42)

        added = await admin.add_sudo(88, actor_id=42)
        assert added["name"] == "Asha R"
        assert added["already_sudo"] is False
        assert await admin.is_sudo(88) is True

        # Owner cannot be removed; env-only sudo reports clear message; db sudo removed.
        with pytest.raises(ValueError):
            await admin.remove_sudo(42, actor_id=88)
        ok_env, msg_env = await admin.remove_sudo(77, actor_id=42)
        assert ok_env is False and "SUDO_USERS" in msg_env
        ok_db, _ = await admin.remove_sudo(88, actor_id=42)
        assert ok_db is True
        assert await admin.is_sudo(88) is False

        # Private chat ignored; public group tracked with https://t.me/username.
        assert await admin.record_chat(SimpleNamespace(id=55, type="private", title="DM")) is None
        pub = await admin.record_chat(
            SimpleNamespace(id=-100100, type="supergroup", title="Public Beats", username="pubbeats")
        )
        assert pub["invite_link"] == "https://t.me/pubbeats"

        # Refresh private group generates/stores invite link via create_chat_invite_link.
        priv = await admin.refresh_group(-100200, create_invite=True)
        assert priv["invite_link"] == "https://t.me/+abc123"
        assert priv["members_count"] == 25

        # emit_log forwards to log group, except for events originating in the log group itself.
        before = len(sent)
        await admin.emit_log("Loop check", chat_id=-100500)
        assert len(sent) == before
        await admin.emit_log("Played song", category="playback", chat_id=-100100, chat_title="Public Beats")
        assert len(sent) == before + 1
        assert sent[-1][0] == -100500

        # Leave group stops supervisor, calls leave_chat, marks connected=False.
        sup = SimpleNamespace(stop=AsyncMock())
        await admin.leave_group(-100200, actor_id=42, supervisor=sup)
        sup.stop.assert_awaited_once_with(-100200)
        fake_bot.leave_chat.assert_awaited_once_with(-100200)
        assert (await repo.get_group(-100200))["connected"] is False

        # Tail log file helper.
        lf = tmp_path / "app.log"
        lf.write_text("line1\nline2\nline3\n", encoding="utf-8")
        assert admin.read_app_log_tail(2, path=lf) == ["line2", "line3"]

        # Single-use login token.
        tok = admin.create_login_token(42)
        assert admin.consume_login_token(tok) == 42
        assert admin.consume_login_token(tok) is None

        await db.close()

    asyncio.run(run())


def test_sudo_telegram_commands_and_membership_tracking():
    class FakeBot:
        def __init__(self):
            self.me = SimpleNamespace(id=999, username="AkshitaMusicBot")
            self.is_connected = True
            self.msg_handlers = {}
            self.member_handlers = []
            self.send_message = AsyncMock()
            self.get_users = AsyncMock(return_value=SimpleNamespace(first_name="SudoKid"))
            self.get_chat = AsyncMock(
                return_value=SimpleNamespace(
                    id=-100321,
                    title="New Beats",
                    username="newbeats",
                    type="supergroup",
                    invite_link=None,
                    members_count=12,
                )
            )

        def on_message(self, flt):
            def deco(fn):
                self.msg_handlers[fn.__name__] = fn
                return fn

            return deco

        def on_chat_member_updated(self):
            def deco(fn):
                self.member_handlers.append(fn)
                return fn

            return deco

    def make_msg(text, *, uid=1, uname="Owner", chat_id=-100321, chat_type="supergroup", reply_uid=None):
        replies = []
        reply = (
            SimpleNamespace(from_user=SimpleNamespace(id=reply_uid, first_name="Replied", last_name=""))
            if reply_uid is not None
            else None
        )
        m = SimpleNamespace(
            chat=SimpleNamespace(id=chat_id, type=chat_type, title="New Beats"),
            from_user=SimpleNamespace(id=uid, first_name=uname) if uid is not None else None,
            sender_chat=None,
            text=text,
            caption=None,
            reply_to_message=reply,
            reply_text=AsyncMock(side_effect=lambda t, **kw: replies.append(t)),
        )
        return m, replies

    async def run():
        cfg = Config(
            1, "h", "tok", owner_id=1, assistant_sessions=["s"],
            database_url="sqlite:///:memory:", web_base_url="https://panel.example.com",
        )
        db = Database(cfg.database_url)
        await db.connect()
        repo = Repository(db)
        bot = FakeBot()
        admin = AdminService(cfg, repo, bot=bot)
        sup = SimpleNamespace(
            enqueue=AsyncMock(return_value=Track("T", "u")),
            state=lambda cid: SimpleNamespace(queue=TrackQueue(10), current=None),
            stop=AsyncMock(),
        )
        stats = SimpleNamespace(inc=AsyncMock())
        register_handlers(bot, sup, stats, owner_id=1, admin=admin, config=cfg)

        # Non-admin blocked from /addsudo.
        m, r = make_msg("/addsudo 55", uid=99, uname="Random")
        await bot.msg_handlers["addsudo"](bot, m)
        assert "Owner or sudo permission required" in r[-1]

        # Invalid non-numeric ID rejected.
        m, r = make_msg("/addsudo @notanumber", uid=1)
        await bot.msg_handlers["addsudo"](bot, m)
        assert "Usage: /addsudo <telegram_numeric_id>" in r[-1]

        # Owner adds sudo 55 via numeric ID.
        m, r = make_msg("/addsudo 55", uid=1)
        await bot.msg_handlers["addsudo"](bot, m)
        assert "Added sudo user" in r[-1]
        assert await admin.is_sudo(55) is True

        # Sudo 55 can manage owner-level: add sudo 66 by replying to a message.
        m, r = make_msg("/addsudo", uid=55, uname="Sudo", reply_uid=66)
        await bot.msg_handlers["addsudo"](bot, m)
        assert await admin.is_sudo(66) is True

        # Sudo 55 cannot remove owner 1.
        m, r = make_msg("/delsudo 1", uid=55)
        await bot.msg_handlers["delsudo"](bot, m)
        assert "Cannot remove the primary owner" in r[-1]

        # /panel inside a group sends the secret login link in DM, NOT to the group.
        m, r = make_msg("/panel", uid=55, chat_id=-100321, chat_type="supergroup")
        await bot.msg_handlers["panel"](bot, m)
        assert "token=" not in r[-1]
        assert "Sent your private dashboard login link in DM" in r[-1]
        dm_target, dm_text = bot.send_message.await_args.args
        assert dm_target == 55
        assert "https://panel.example.com/auth/token?token=" in dm_text

        # /setlog inside group sets log group ID.
        m, r = make_msg("/setlog", uid=55, chat_id=-100777, chat_type="supergroup")
        await bot.msg_handlers["setlog"](bot, m)
        assert await admin.get_log_group_id() == -100777

        # Membership tracking: bot added & removed.
        update_join = SimpleNamespace(
            chat=SimpleNamespace(id=-100321, title="New Beats", username="newbeats", type="supergroup"),
            old_chat_member=SimpleNamespace(user=SimpleNamespace(id=999), status="left"),
            new_chat_member=SimpleNamespace(user=SimpleNamespace(id=999), status="administrator"),
            from_user=SimpleNamespace(id=1, first_name="Owner"),
        )
        await bot.member_handlers[0](bot, update_join)
        grp = await repo.get_group(-100321)
        assert grp["connected"] is True and grp["invite_link"] == "https://t.me/newbeats"

        update_leave = SimpleNamespace(
            chat=SimpleNamespace(id=-100321, title="New Beats", username="newbeats", type="supergroup"),
            old_chat_member=SimpleNamespace(user=SimpleNamespace(id=999), status="administrator"),
            new_chat_member=SimpleNamespace(user=SimpleNamespace(id=999), status="kicked"),
            from_user=SimpleNamespace(id=1, first_name="Owner"),
        )
        await bot.member_handlers[0](bot, update_leave)
        assert (await repo.get_group(-100321))["connected"] is False

        await db.close()

    asyncio.run(run())


def test_web_admin_panel_auth_and_endpoints(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "akshita_music.log").write_text("boot ok\nready\n", encoding="utf-8")

    async def run():
        cfg = Config(
            1,
            "h",
            "tok-secret",
            owner_id=42,
            assistant_sessions=["s"],
            database_url="sqlite:///:memory:",
            bot_username="AkshitaMusicBot",
        )
        db = Database(cfg.database_url)
        await db.connect()
        repo = Repository(db)
        fake_bot = SimpleNamespace(
            me=SimpleNamespace(id=999, username="AkshitaMusicBot"),
            is_connected=True,
            get_users=AsyncMock(return_value=None),
            get_chat=AsyncMock(
                return_value=SimpleNamespace(
                    id=-10088,
                    title="VIP Music",
                    username=None,
                    type="supergroup",
                    invite_link="https://t.me/+vipinvite",
                    members_count=40,
                )
            ),
            send_message=AsyncMock(),
            leave_chat=AsyncMock(),
        )
        admin = AdminService(cfg, repo, bot=fake_bot)
        await admin.add_sudo(55, actor_id=42, name="CoOwner")
        await repo.upsert_group(-10088, title="VIP Music", connected=True)
        await admin.emit_log("Track started", category="playback", chat_id=-10088, chat_title="VIP Music")

        am = AssistantManager(cfg)
        sup = PlayerSupervisor(cfg, am, repo)
        app = create_web_app(cfg, sup, am, Monitor(), Statistics(db), admin=admin)

        async with TestClient(TestServer(app)) as client:
            # Unauthenticated admin API blocked.
            assert (await client.get("/api/admin/overview")).status == 401
            assert (await client.get("/api/admin/groups")).status == 401

            me0 = await (await client.get("/auth/me")).json()
            assert me0["authenticated"] is False
            assert me0["bot_username"] == "AkshitaMusicBot"

            # One-time /panel token GET signs in sudo user and redirects; replay fails.
            tok = admin.create_login_token(55)
            r_tok = await client.get(f"/auth/token?token={tok}", allow_redirects=False)
            assert r_tok.status == 302
            assert r_tok.headers.get("Cache-Control") == "no-store"
            assert (await client.get(f"/auth/token?token={tok}", allow_redirects=False)).status == 401

            me1 = await (await client.get("/auth/me")).json()
            assert me1["authenticated"] is True and me1["role"] == "sudo" and me1["user_id"] == 55

            # Overview & groups & refresh invite link.
            ov = await (await client.get("/api/admin/overview")).json()
            assert ov["counts"]["connected_groups"] == 1
            assert ov["counts"]["sudo_users"] == 1

            r_ref = await client.post("/api/admin/groups/-10088/refresh")
            assert r_ref.status == 200
            assert (await r_ref.json())["group"]["invite_link"] == "https://t.me/+vipinvite"

            # Set & test log group.
            r_lg = await client.post("/api/admin/log-group", json={"chat_id": -10099})
            assert r_lg.status == 200 and (await r_lg.json())["chat_id"] == -10099
            assert (await client.post("/api/admin/log-group/test")).status == 200

            # Event logs filtered by chat_id & file log tail.
            ev = await (await client.get("/api/admin/logs?chat_id=-10088")).json()
            assert any(row["message"] == "Track started" for row in ev["logs"])
            fl = await (await client.get("/api/admin/logs?source=file&limit=5")).json()
            assert fl["lines"] == ["boot ok", "ready"]

            # Cross-origin mutation rejected.
            r_csrf = await client.post(
                "/api/admin/sudo",
                json={"telegram_id": 77},
                headers={"Origin": "https://evil.example"},
            )
            assert r_csrf.status == 403

            # Add & remove sudo; owner protected.
            assert (await client.post("/api/admin/sudo", json={"telegram_id": 77, "name": "Mod"})).status == 200
            assert (await client.delete("/api/admin/sudo/42")).status == 400
            assert (await client.delete("/api/admin/sudo/77")).status == 200

            # Broadcast (excludes configured log group -10099).
            r_bc = await client.post("/api/admin/broadcast", json={"text": "Hello!"})
            assert r_bc.status == 200 and (await r_bc.json())["successful"] == 1

            # Player action & leave group.
            r_pa = await client.post("/api/admin/groups/-10088/player/pause")
            assert r_pa.status == 200 and (await r_pa.json())["changed"] is False
            r_lv = await client.post("/api/admin/groups/-10088/leave")
            assert r_lv.status == 200 and (await r_lv.json())["left_via_api"] is True

            # Revoking sudo user 55 immediately invalidates their existing session cookie.
            await admin.remove_sudo(55, actor_id=42)
            assert (await client.get("/api/admin/overview")).status == 403

            # Logout clears cookie.
            await client.post("/auth/logout")
            assert (await client.get("/api/admin/overview")).status == 401

            # Re-added sudo user can also sign in via POST /auth/telegram (JSON) and POST /auth/token.
            await admin.add_sudo(55, actor_id=42, name="CoOwner")
            tg_fields = {"id": "55", "first_name": "CoOwner", "auth_date": str(int(time.time()))}
            check = "\n".join(f"{k}={tg_fields[k]}" for k in sorted(tg_fields))
            tg_fields["hash"] = hmac.new(
                hashlib.sha256(cfg.bot_token.encode()).digest(),
                check.encode(),
                hashlib.sha256,
            ).hexdigest()
            r_tg = await client.post("/auth/telegram", json=tg_fields)
            assert r_tg.status == 200 and (await r_tg.json())["role"] == "sudo"
            assert (await client.get("/api/admin/sudo")).status == 200

            await client.post("/auth/logout")
            tok2 = admin.create_login_token(55)
            r_tp = await client.post("/auth/token", json={"token": tok2})
            assert r_tp.status == 200 and (await r_tp.json())["user_id"] == 55

        await db.close()

    asyncio.run(run())


def test_resolver_cookies_normalization_validation_and_js_runtime(tmp_path: Path):
    import io

    # BOM + CRLF + leading blank lines + missing Netscape header (including #HttpOnly_) normalized.
    raw = (
        "\ufeff\r\n\r\n"
        "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1899999999\tLOGIN_INFO\tval1\r\n"
        ".youtube.com\tTRUE\t/\tTRUE\t1899999999\tSAPISID\tval2\r\n"
        ".example.com\tTRUE\t/\tFALSE\t1899999999\tOTHER\tx\r\n"
    )
    cleaned = normalize_netscape_cookies(raw)
    assert cleaned.startswith("# Netscape HTTP Cookie File\n")
    assert "\r" not in cleaned and "\ufeff" not in cleaned

    cf = tmp_path / "cookies.txt"
    cf.write_text(raw, encoding="utf-8", newline="")
    status = inspect_cookies_file(cf)
    assert status["valid"] is True
    assert status["total"] == 3
    assert status["youtube"] == 2
    assert status["has_auth"] is True

    # JSON cookies flagged cleanly.
    jf = tmp_path / "cookies.json"
    jf.write_text('[{"domain": ".youtube.com", "name": "SID", "value": "x"}]', encoding="utf-8")
    jstatus = inspect_cookies_file(jf)
    assert jstatus["valid"] is False and "JSON" in jstatus["error"]

    # Missing file flagged cleanly.
    mstatus = inspect_cookies_file(tmp_path / "missing.txt")
    assert mstatus["configured"] is True and mstatus["exists"] is False and mstatus["valid"] is False

    # Unconfigured.
    ustatus = inspect_cookies_file("")
    assert ustatus["configured"] is False

    # Resolver passes in-memory StringIO (never mutates original file) and auto-detects installed JS runtime.
    with patch("music.resolver.shutil.which", side_effect=lambda name: "/usr/bin/node" if name == "node" else None):
        r = YTDLPResolver(cookies_file=str(cf))
        opts = r._build_opts("audio")
        assert isinstance(opts["cookiefile"], io.StringIO)
        assert opts["js_runtimes"] == {"node": {}}
        assert opts["no_warnings"] is False
        assert "logger" in opts
        cli_args = r._cli_common_args("audio")
        assert "--js-runtimes" in cli_args and "node" in cli_args

        # Explicit "none" disables auto-detection.
        r_off = YTDLPResolver(js_runtime="none")
        assert r_off.active_js_runtimes() == []
        assert "js_runtimes" not in r_off._build_opts("audio")

    # _temp_cookie_file writes normalized copy and cleans it up.
    r_tmp = YTDLPResolver(cookies_file=str(cf))
    with r_tmp._temp_cookie_file() as path_str:
        assert path_str is not None and path_str != str(cf)
        tp = Path(path_str)
        assert tp.is_file()
        assert tp.read_text(encoding="utf-8").startswith("# Netscape HTTP Cookie File\n")
    assert not tp.exists()
