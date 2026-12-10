# knime-mcp

An [MCP](https://modelcontextprotocol.io) server that lets AI assistants such as
Claude Code read, edit and execute workflows in a local
[KNIME Analytics Platform](https://www.knime.com/knime-analytics-platform).

No KNIME Hub or Business Hub is needed. Changes appear live in the KNIME window.

> This is an unofficial project, not affiliated with or endorsed by KNIME AG.
> The live tools use KNIME's internal UI gateway, which has no stability
> guarantee and can change in any release.

Tested on KNIME Analytics Platform 5.12.0 on Linux and Windows.

## How it works

The server has two groups of tools:

- **File tools** parse saved workflows in your workspace. KNIME can be closed.
- **Live tools** connect to a running KNIME through the Chromium DevTools port
  of its embedded browser, then call the same JSON-RPC gateway as the KNIME UI.

Live tools exist because KNIME no longer offers headless batch execution for
new installations from version 5.9 on.

## Requirements

- [uv](https://docs.astral.sh/uv/), which installs the Python dependencies
- KNIME Analytics Platform, started with the debug port for live tools

## Setup

### 1. Get the server

```bash
git clone https://github.com/mathisbukowski/knime-mcp.git
```

### 2. Register it with your MCP client

For Claude Code:

```bash
claude mcp add --scope user knime -- uv run --script /path/to/knime-mcp/server.py
```

For other clients, use `uv` as the command and
`run --script /path/to/knime-mcp/server.py` as the arguments.

### 3. Start KNIME with the debug port

Read [Security](#security) first. Close KNIME, then start it like this:

```bash
JAVA_TOOL_OPTIONS=-Dchromium.remote_debugging_port=9222 /path/to/knime
```

To make this permanent, add this line after `-vmargs` in `knime.ini`:

```
-Dchromium.remote_debugging_port=9222
```

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `KNIME_WORKSPACE` | `~/knime-workspace` | Workspace read by the file tools |
| `KNIME_DEBUG_PORT` | `9222` | Debug port used by the live tools |

## Tools

### File tools

| Tool | Purpose |
|---|---|
| `list_workflows` | List workflows in the workspace |
| `get_workflow` | Show the nodes, connections and states of a saved workflow |
| `get_node_settings` | Show the saved configuration of a node |
| `import_knwf` | Unpack a `.knwf` export into the workspace, without overwriting |

### Live tools

| Tool | Purpose |
|---|---|
| `live_list_projects` | List open workflows |
| `live_create_workflow` | Create and open a workflow in the local space |
| `live_open_workflow` | Open a workflow by workspace-relative path |
| `live_close_project` | Close a workflow, saving or discarding unsaved changes |
| `live_get_workflow` | Show the current state, including unsaved changes, ports and annotations |
| `live_search_nodes` | Find installed nodes and their factory class |
| `live_add_node` | Add a node |
| `live_connect_nodes` | Connect two nodes |
| `live_delete` | Delete nodes, connections or annotations |
| `live_get_node_config` | Read node settings and their JSON schema |
| `live_set_node_config` | Change node settings |
| `live_get_node_settings` | Read saved settings of any node, at any nesting level |
| `live_set_node_settings` | Change settings of any node, including Swing dialogs and nodes in metanodes or components |
| `live_add_annotation` | Add a note to a workflow, metanode or component |
| `live_update_annotation` | Change a note's text, border colour, position or size |
| `live_add_port` | Add an input or output port to a metanode, component or dynamic-port node |
| `live_remove_port` | Remove such a port |
| `live_copy_paste` | Copy nodes, metanodes, components and notes into another open workflow |
| `live_execute` | Execute nodes and wait for the result |
| `live_reset` | Reset nodes |
| `live_read_table` | Read rows from an output table |
| `live_save` | Save the workflow to disk |

### Node ids and workflow ids

Top-level nodes look like `root:12`. To work inside a metanode or component,
pass its node id as `workflow_id`. Nodes inside metanode `root:5` look like
`root:5:2`. Nodes inside component `root:6` carry an extra `:0`, as in
`root:6:0:4`, but the component's `workflow_id` is still `root:6`. Annotation
ids look like `root_0`, `root:5_1` or `root:6:0_0`.

### Importing part of another workflow

To bring a teammate's metanode into your workflow: unpack their export with
`import_knwf`, open it with `live_open_workflow`, copy the metanode with
`live_copy_paste`, then close their copy with `live_close_project`.

## Example prompts

- "List my KNIME workflows and explain what the Iris workflow does."
- "Create a workflow with a Data Generator, set it to 500 rows and execute it."
- "Add a DBSCAN node after the distance node and try epsilon values from 0.2 to 0.8."

## Limitations

- **Swing dialog nodes:** `live_get_node_config` and `live_set_node_config` only
  work on web dialogs. For nodes with a Swing dialog, such as Numeric Binner,
  use `live_get_node_settings` and `live_set_node_settings`. These edit
  `settings.xml`, so they need the setting names used in that file. They reset
  the node and everything downstream, save and reopen the workflow, clear its
  undo history and change its `project_id`. They work at any nesting level and
  only change the edited lines of `settings.xml`, keeping its line endings.
  If KNIME rejects the settings, it shows a Workflow Load dialog that you must
  dismiss yourself. The original `settings.xml` is then restored.
- **Native dialogs:** dialogs that KNIME opens outside its web UI, such as the
  Workflow Load warning on reopen, cannot be clicked through the gateway.
- **Scripting dialogs:** `live_get_node_config` does not read nodes with a
  scripting dialog, such as Expression. Use `live_get_node_settings`.
- **Active tab:** KNIME only accepts commands for the workflow in the active
  tab, so the live tools switch tabs as they work.
- **Table values:** `live_read_table` returns values as KNIME displays them, so
  numbers can be rounded.
- **Local space only:** the live tools do not open workflows from a Hub.
- **Saved state:** the file tools see the last save, not unsaved changes.

## Security

The debug port has **no authentication**. KNIME binds it to `127.0.0.1`, but any
process on your computer can connect to it while KNIME runs. That process could
control KNIME, read your data, and run code through nodes such as Python Script.

Only enable the port on a computer you trust, and do not forward or expose it.
Do not use this setup on shared machines.

Your MCP client can also change and overwrite workflows. Keep backups of work
that matters, and review tool calls before you approve them.

## Troubleshooting

| Message | Fix |
|---|---|
| `KNIME is not reachable on port 9222` | Start KNIME with the debug port and check `KNIME_DEBUG_PORT` |
| `KNIME UI page not found` | Wait until KNIME has finished starting |
| `Pass project_id` | Several workflows are open: choose one from the list in the message |
| `Use live_get_node_settings and live_set_node_settings instead` | The node has a Swing dialog: use those tools |

## License

[MIT](LICENSE)
