"""The crypto tables checked against the server's real tool surface.

test_tool_tables pins Python to Node; it cannot see the server. This compares the
tables with tests/fixtures/server_tool_surface.json, a byte-for-byte copy of
services/mcp/tests/fixtures/tool_surface.json in the server repo, which that repo's
test_tool_surface.py regenerates and pins against the deployed tools. So a server
change fails there first; copying the new snapshot here then fails this test until
the tables say how each new tool, argument or field is sent.

An encrypting client refuses anything outside its tables, so drift here is an
outage for encrypted orgs, not a leak. This test is what makes it a build failure
instead. Mirrors tests/test_tool_surface.test.js in the Node port.
"""

import json
import pathlib

from tasqr_mcp.crypto import ENCRYPT_LIST_TOOLS, PLAIN_ITEM_FIELDS, PLAIN_TOOLS, REFUSED_TOOLS

SERVER = json.loads(
    (pathlib.Path(__file__).parent / "fixtures" / "server_tool_surface.json").read_text()
)["tools"]


def test_every_server_tool_is_in_exactly_one_table():
    tables = [*ENCRYPT_LIST_TOOLS, *PLAIN_TOOLS, *REFUSED_TOOLS]
    assert len(set(tables)) == len(tables), "a tool is in more than one table"
    assert sorted(tables) == sorted(SERVER)


def test_readable_tools_allow_exactly_the_server_arguments():
    for tool, allowed in PLAIN_TOOLS.items():
        assert sorted(allowed) == SERVER[tool]["args"], tool


def test_encrypted_tools_take_only_their_list_argument():
    for tool, (list_key, _) in ENCRYPT_LIST_TOOLS.items():
        assert SERVER[tool]["args"] == [list_key], tool


def test_every_item_field_is_encrypted_or_readable_never_both_never_neither():
    assert sorted(PLAIN_ITEM_FIELDS) == sorted(ENCRYPT_LIST_TOOLS)
    for tool, (_, encrypted) in ENCRYPT_LIST_TOOLS.items():
        plain = PLAIN_ITEM_FIELDS[tool]
        assert not set(encrypted) & set(plain), f"{tool}: encrypted and readable"
        assert sorted([*encrypted, *plain]) == SERVER[tool]["item_fields"], tool
