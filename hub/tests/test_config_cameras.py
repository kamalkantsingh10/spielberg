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
