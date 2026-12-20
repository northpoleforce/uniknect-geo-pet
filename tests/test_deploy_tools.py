"""Run the exact Raw-Paste scripts against a disposable filesystem, without serial I/O."""
import binascii
import contextlib
import hashlib
import io
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "micropython/geo_pet")]
import deploy_geo_pet as deploy
import gp_audio
import gp_storage


@pytest.fixture
def fake_flash(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "uhashlib", hashlib)
    monkeypatch.setitem(sys.modules, "ubinascii", binascii)
    monkeypatch.setitem(sys.modules, "pyb", SimpleNamespace(sync=lambda: None))
    monkeypatch.setattr(os, "sync", lambda: None, raising=False)
    env = {}
    files = {n: b"# replacement\n" for n in deploy.FLASH_FILES}
    for name, raw in files.items():
        (tmp_path / name).write_bytes(raw)
    (tmp_path / "gp_config.json").write_bytes(b"{}")

    def execute(ser, src, timeout=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            exec(compile(src.replace("/flash", str(tmp_path)), "remote", "exec", optimize=2), env)
        return out.getvalue()

    monkeypatch.setattr(deploy, "exec_raw_paste", execute)
    return files


def test_incremental_verified_upload_with_optimized_interpreter(tmp_path, fake_flash, monkeypatch):
    names = ["gp_app.py", "main.py"]
    (tmp_path / "main.py").unlink()
    fake_flash["gp_app.py"] = bytes(range(256)) * 25
    assert deploy.sync_firmware(None, fake_flash) == names
    assert all((tmp_path / k).read_bytes() == v for k, v in fake_flash.items())
    assert (tmp_path / "gp_config.json").read_bytes() == b"{}"
    assert not list(tmp_path.glob("*.new")) and not list(tmp_path.glob("*.old"))
    monkeypatch.setattr(deploy, "upload_file", lambda *a: pytest.fail("unexpected write"))
    assert not deploy.sync_firmware(None, fake_flash)
    assert not deploy.sync_firmware(None, fake_flash, verify_only=True)
    fake_flash["gp_app.py"] = b"changed"
    with pytest.raises(ValueError, match="gp_app"):
        deploy.sync_firmware(None, fake_flash, verify_only=True)


def test_space_and_previous_interruption_prevent_updates(tmp_path, fake_flash, monkeypatch):
    fake_flash["gp_app.py"] = bytes(2048)
    monkeypatch.setattr(os, "statvfs", lambda path: (512, 512, 10, 1))
    with pytest.raises(OSError, match="staging space"):
        deploy.sync_firmware(None, fake_flash)
    assert not list(tmp_path.glob("*.new"))
    (tmp_path / "gp_app.py.old").write_bytes(b"prior")
    with pytest.raises(ValueError, match="pending recovery"):
        deploy.sync_firmware(None, fake_flash)
    assert (tmp_path / "gp_app.py.old").read_bytes() == b"prior"


@pytest.mark.parametrize("failure", ["short_write", "rename", "corruption"])
def test_previous_module_survives_install_failure(tmp_path, fake_flash, monkeypatch, failure):
    target = tmp_path / "gp_app.py"
    before = target.read_bytes()
    fake_flash[target.name] = b"# new\n"
    original = os.rename

    def rename(src, dst):
        if src.endswith(".new"):
            if failure == "rename":
                raise OSError("rename failed")
            if failure == "corruption":
                Path(src).write_bytes(b"bad")
        original(src, dst)

    if failure == "short_write":
        import builtins
        real_open = builtins.open

        def partial(path, mode, *args, **kwargs):
            if mode == "wb" and str(path).endswith(".new"):
                return SimpleNamespace(write=lambda data: len(data) - 1, close=lambda: None)
            return real_open(path, mode, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", partial)
    monkeypatch.setattr(os, "rename", rename)
    with pytest.raises((OSError, ValueError), match="short write|rename failed|digest mismatch"):
        deploy.sync_firmware(None, fake_flash)
    assert target.read_bytes() == before
    assert not list(tmp_path.glob("*.old"))


@pytest.mark.parametrize("args", [
    ["--verify-only", "--clean-old"], ["--verify-only", "--device-id", "a"],
    ["--verify-only", "--silent-test"], ["--skip-upload", "--mqtt-broker", "b"],
    ["--self-test", "--live-test"], ["--silent-test", "--live-test"],
])
def test_conflicting_modes_stop_before_opening_port(args, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["deploy_geo_pet.py"] + args)
    monkeypatch.setattr(deploy, "wait_for_port_free", lambda *a, **kw: pytest.fail("unexpected device access"))
    with pytest.raises(SystemExit) as result:
        deploy.main()
    assert result.value.code == 2


@pytest.mark.parametrize("outcome", ["complete", "stop", "corrupt"])
def test_silent_wav_checks_bytes_and_requires_end(tmp_path, monkeypatch, outcome):
    monkeypatch.setitem(sys.modules, "ubinascii", binascii)
    import silent_wav
    import gp_mqtt_audio
    monkeypatch.setattr(silent_wav, "time", SimpleNamespace(ticks_ms=lambda: 123, ticks_diff=lambda a, b: a-b))
    monkeypatch.setattr(gp_mqtt_audio.gc, "collect", lambda: None)
    media = gp_storage.GeoPetStorage(flash_dir=str(tmp_path / "f"), media_dir=str(tmp_path / "m"))
    if outcome == "corrupt":
        def corrupt(media, meta, path):
            return False, {"error": "wrong PCM"}
        monkeypatch.setattr(gp_mqtt_audio.GeoPetMqttAudioClient, "upload_voice_postcard", lambda self, *a: corrupt(*a))

    class FakeSpeaker:
        RECORD_IDLE = PLAY_END = 0
        PLAY_STOP = 1
        def init(self, cb):
            self.cb = cb
            return True

        def record_state(self):
            return self.RECORD_IDLE

        def play_local(self, path, repeat):
            assert outcome != "corrupt"
            assert not repeat and media._media.read_bytes(path) == silent_wav.HEADER + bytes(48000)
            self.cb(self.PLAY_END if outcome == "complete" else self.PLAY_STOP)
            return True

    audio = gp_audio.GeoPetAudio(audio_cls=FakeSpeaker)
    if outcome == "complete":
        silent_wav.silent_check(media, audio)
    else:
        with pytest.raises(RuntimeError, match="PLAY_END|readback"):
            silent_wav.silent_check(media, audio)
    assert not list((tmp_path / "m").iterdir())


def test_multiboard_requires_explicit_port_before_reset(monkeypatch):
    ports = ["/dev/cu.usbmodemA", "/dev/cu.usbmodemB"]
    monkeypatch.setattr(deploy.glob, "glob", lambda p: ports if p.startswith("/dev/cu.") else [])
    monkeypatch.setattr(deploy, "wait_for_port_free", lambda *a, **kw: pytest.fail("wrong board"))
    monkeypatch.setattr(sys, "argv", ["deploy_geo_pet.py", "--verify-only"])
    with pytest.raises(SystemExit) as error:
        deploy.main()
    assert error.value.code == 2

    def selected(port, timeout):
        assert port == ports[1]
        raise RuntimeError("selected B")

    monkeypatch.setattr(deploy, "wait_for_port_free", selected)
    monkeypatch.setattr(sys, "argv", ["deploy_geo_pet.py", "--port", ports[1], "--verify-only"])
    with pytest.raises(RuntimeError, match="selected B"):
        deploy.main()


def test_single_port_is_still_automatic(monkeypatch):
    monkeypatch.setattr(deploy.glob, "glob", lambda p: ["/dev/ttyACM2"] if "ttyACM" in p else [])
    assert deploy.find_default_port() == "/dev/ttyACM2"
