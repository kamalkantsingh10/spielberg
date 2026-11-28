"""protocol/examples/iphone17pro.capabilities.json (shaped like the iOS report) passes the schema."""

import json

from spielberg.adapters.protocol_schemas import ProtocolSchemas, default_protocol_dir


def test_iphone17pro_example_report_is_valid():
    example = json.loads((default_protocol_dir() / "examples" / "iphone17pro.capabilities.json").read_text())
    ProtocolSchemas().validate(example)  # raises HubError on any violation
    assert [lens["kind"] for lens in example["lenses"]] == ["ultra_wide", "wide", "telephoto"]
    assert {0.5, 1, 2, 4, 8} <= set(example["zoom"]["stops"])
