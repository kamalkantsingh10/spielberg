import pytest

from spielberg.config import load_config


def write(tmp_path, text):
    p = tmp_path / "hub.toml"
    p.write_text(text)
    return p


def test_cameras_parsed(tmp_path):
    c = load_config(write(tmp_path, """
[[camera]]
kind = "v4l2"
label = "webcam"
device = "C920"

[[camera]]
kind = "onvif"
label = "ipcam"
host = "192.168.1.40"
user = "admin"
password = "x"
"""))
    assert [(x.kind, x.label) for x in c.cameras] == [("v4l2", "webcam"), ("onvif", "ipcam")]
    assert c.cameras[1].host == "192.168.1.40" and c.cameras[0].bitrate_kbps == 12000


def test_no_cameras_by_default(tmp_path):
    assert load_config(write(tmp_path, "node_port = 8765\n")).cameras == ()


@pytest.mark.parametrize("body,msg", [
    ('[[camera]]\nkind = "usb"\nlabel = "a"\n', "kind"),
    ('[[camera]]\nkind = "v4l2"\nlabel = "Bad Label"\n', "label"),
    ('[[camera]]\nkind = "onvif"\nlabel = "ipcam"\n', "host"),
    ('[[camera]]\nkind = "v4l2"\nlabel = "a"\n[[camera]]\nkind = "v4l2"\nlabel = "a"\n', "unique"),
])
def test_bad_cameras_rejected(tmp_path, body, msg):
    with pytest.raises(ValueError, match=msg):
        load_config(write(tmp_path, body))


def test_webcam_controls(tmp_path):
    c = load_config(write(tmp_path, '[[camera]]\nkind = "v4l2"\nlabel = "webcam"\ncontrols = ["auto_exposure=1", "gain=85"]\n'))
    assert c.cameras[0].controls == ("auto_exposure=1", "gain=85")
    with pytest.raises(ValueError, match="controls"):
        load_config(write(tmp_path, '[[camera]]\nkind = "v4l2"\nlabel = "webcam"\ncontrols = ["gain; rm"]\n'))


def test_default_fps(tmp_path):
    assert load_config(write(tmp_path, "node_port = 8765\n")).default_fps == 25
    c = load_config(write(tmp_path, "default_fps = 30\n"))
    assert c.default_fps == 30 and isinstance(c.default_fps, int)
    assert load_config(write(tmp_path, "default_fps = 29.97\n")).default_fps == 29.97
    for bad in ('"25"', "0", "-5", "true", "500"):
        with pytest.raises(ValueError, match="default_fps"):
            load_config(write(tmp_path, f"default_fps = {bad}\n"))


def test_default_template_lists_default_fps(tmp_path):
    path = tmp_path / "new" / "hub.toml"
    c = load_config(path)
    assert "default_fps = 25" in path.read_text() and c.default_fps == 25 and c.screen.fps == 25


def test_screen_fps(tmp_path):
    assert load_config(write(tmp_path, "[screen]\nfps = 30\n")).screen.fps == 30
    with pytest.raises(ValueError, match="screen.fps"):
        load_config(write(tmp_path, "[screen]\nfps = 0\n"))
