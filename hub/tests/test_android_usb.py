from spielberg.adapters.android_usb import parse_devices


def test_parse_devices_keeps_only_authorised():
    out = "List of devices attached\nab570750\tdevice\nR58M\tunauthorized\nX1\tno permissions (udev)\n\n"
    assert parse_devices(out) == ["ab570750"]


def test_parse_devices_empty():
    assert parse_devices("List of devices attached\n\n") == []


def test_stuck_permissions_detected():
    from spielberg.adapters.android_usb import stuck_permissions
    assert stuck_permissions("List of devices attached\nab57\tno permissions (missing udev rules?); see x\n")
    assert not stuck_permissions("List of devices attached\nab57\tdevice\n")
