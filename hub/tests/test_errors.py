import pytest

from spielberg.adapters.protocol_schemas import ProtocolSchemas
from spielberg.core import errors


def test_core_codes_mirror_protocol_errors_json():
    assert set(ProtocolSchemas().error_codes()) == errors.CODES


def test_error_dict_shape():
    e = errors.HubError(errors.UNSUPPORTED, "nope", device="iphone17")
    assert e.to_dict() == {"code": "UNSUPPORTED", "message": "nope", "device": "iphone17"}
    assert errors.HubError(errors.INVALID_STATE, "x").to_dict() == {"code": "INVALID_STATE", "message": "x"}
    with pytest.raises(ValueError):
        errors.HubError("MADE_UP", "x")
