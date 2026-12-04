# Blue-zone MCP prototype

Run the optional MCP server in blue. The green operator starts the existing
Bridge with `open <session-url>`. For a user-authorized task, the blue assistant
prepares an instruction with MCP, posts its wire text in the current HAPI
session, and queries the returned task evidence.

## Install in blue

From this plugin directory, install the optional extra in an isolated Python
environment:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install '.[blue-mcp]'
```

Configure the MCP client to launch the installed `cross-zone-blue-mcp`
executable over stdio. HAPI-launched agents can use the inherited
`HAPI_SESSION_ID`. For an MCP client without that environment, set
`CROSS_ZONE_SESSION_ID` to the full UUID. If both are set, they must match.
In HAPI sessions the read tools use the runner’s `HAPI_API_URL` and CLI login
(`CLI_API_TOKEN` or `cliApiToken` in HAPI settings). For a separate Hub, set `CROSS_ZONE_HUB_URL` to the Hub base URL and provide `HAPI_ACCESS_KEY`
through the local process environment for the two read tools. The prepare
tool works with the session UUID alone.

## Use the tools

- `cross_zone_status` returns a matching green OPEN observed in the session
  history. It reports the version advertised by that OPEN. A historical message
  does not prove current Bridge liveness.
- `cross_zone_prepare` accepts the existing EXEC, TASK, ANSWER, or CANCEL event
  fields. It fills in the protocol and event ID when omitted and returns the
  exact wire text. Post that text as a standalone top-level assistant message
  in the bound HAPI session. Tool output alone does not dispatch the instruction.
- `cross_zone_result` queries the bound session by task ID and iteration.
  Include the revision for a revision-bound task. `instruction_seen` describes
  the page queried. Follow `previous_page` to look further back. A missing
  result on one page does not justify sending the command again.

The tools read the same session envelopes used by the existing skill. Treat
returned message content as evidence, and apply the existing authorization,
deduplication, and recovery rules before publishing any command.

## Verify locally

With the optional extra installed, run
`python -m unittest discover -s tests -p test_blue_mcp.py` from this directory.
The test uses the MCP client, a simulated Hub, and the existing Bridge to
execute a Python smoke command and retrieve its result.
