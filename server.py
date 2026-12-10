#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.2,<2", "websockets>=12"]
# ///
"""MCP server for a local KNIME Analytics Platform.

Two groups of tools:

* File tools read saved workflows from the workspace. KNIME can be closed.
* Live tools edit and execute workflows inside a running KNIME, through the
  gateway its own UI uses. KNIME must be started with
  -Dchromium.remote_debugging_port=<KNIME_DEBUG_PORT>.

The gateway is internal to KNIME and can change between releases.
"""
import asyncio
import html
import itertools
import json
import os
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import websockets
from mcp.server.fastmcp import FastMCP

WORKSPACE = Path(os.environ.get("KNIME_WORKSPACE", "~/knime-workspace")).expanduser().resolve()
DEBUG_PORT = int(os.environ.get("KNIME_DEBUG_PORT", "9222"))
XML_URI = "http://www.knime.org/2008/09/XMLConfig"
NS = f"{{{XML_URI}}}"
RPC_ACTION = "org.knime.ui.java.jsonrpc"
CURRENT = "current-state"
RPC_TIMEOUT_SECONDS = 30
STORE_SYNC_SECONDS = 0.4
APP = "document.querySelector('#app').__vue_app__.config.globalProperties"
ACTIVE = f"{APP}.$pinia.state.value.workflow.activeWorkflow"
BUSY_STATES = {"QUEUED", "EXECUTING"}

ET.register_namespace("", XML_URI)
ET.register_namespace("xsi", "http://www.w3.org/2001/XMLSchema-instance")

mcp = FastMCP("knime")


def resolve(workflow: str) -> Path:
    """Resolve a workspace-relative workflow path and refuse anything outside."""
    path = (WORKSPACE / workflow).resolve()
    if not path.is_relative_to(WORKSPACE):
        raise ValueError(f"Path outside workspace: {workflow}")
    if not (path / "workflow.knime").is_file():
        raise ValueError(f"No workflow.knime in: {workflow}")
    return path


def to_python(element: ET.Element):
    """Convert a KNIME XMLConfig element to nested dicts."""
    result = {}
    for child in element:
        key = child.get("key")
        if child.tag == f"{NS}entry":
            result[key] = None if child.get("isnull") == "true" else child.get("value")
        elif child.tag == f"{NS}config":
            result[key] = to_python(child)
    return result


def load(path: Path) -> dict:
    return to_python(ET.parse(path).getroot())


def node_summary(workflow_dir: Path, node: dict) -> dict:
    settings_file = node.get("node_settings_file") or ""
    folder = settings_file.rsplit("/", 1)[0]
    summary = {"id": node.get("id"), "folder": folder, "type": node.get("node_type")}
    settings_path = workflow_dir / settings_file
    if settings_path.is_file():
        settings = load(settings_path)
        summary["name"] = settings.get("node-name") or settings.get("name")
        summary["factory"] = settings.get("factory")
        summary["state"] = settings.get("state")
    summary["is_nested"] = (workflow_dir / folder / "workflow.knime").is_file()
    return summary


def read_nodes(workflow_dir: Path) -> tuple[dict, list[dict]]:
    data = load(workflow_dir / "workflow.knime")
    nodes = [node_summary(workflow_dir, n) for n in data.get("nodes", {}).values()]
    return data, nodes


@mcp.tool()
def list_workflows() -> list[str]:
    """List workflows in the KNIME workspace, as workspace-relative paths."""
    found = []
    for root, dirs, files in os.walk(WORKSPACE):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        if "workflow.knime" in files:
            found.append(str(Path(root).relative_to(WORKSPACE)))
            dirs.clear()
    return sorted(found)


@mcp.tool()
def get_workflow(workflow: str) -> dict:
    """Return nodes, connections and state of a saved workflow.

    Reflects the last save, not unsaved changes in the KNIME GUI. For a
    component or metanode, pass "<workflow>/<node folder>".
    """
    path = resolve(workflow)
    data, nodes = read_nodes(path)
    connections = [
        {
            "from": c.get("sourceID"),
            "from_port": c.get("sourcePort"),
            "to": c.get("destID"),
            "to_port": c.get("destPort"),
        }
        for c in data.get("connections", {}).values()
    ]
    return {"state": data.get("state"), "nodes": nodes, "connections": connections}


@mcp.tool()
def get_node_settings(workflow: str, node_id: str) -> dict:
    """Return the full saved configuration of one node, by its numeric id."""
    path = resolve(workflow)
    data = load(path / "workflow.knime")
    for node in data.get("nodes", {}).values():
        if node.get("id") == str(node_id):
            return load(path / node["node_settings_file"])
    raise ValueError(f"Node {node_id} not found in {workflow}")


class Gateway:
    """One DevTools session on the KNIME UI page."""

    def __init__(self):
        self.ids = itertools.count(1)

    async def __aenter__(self):
        url = f"http://127.0.0.1:{DEBUG_PORT}/json/list"
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                targets = json.load(response)
        except (urllib.error.URLError, OSError) as error:
            raise RuntimeError(
                f"KNIME is not reachable on port {DEBUG_PORT}. Start it with "
                f"-Dchromium.remote_debugging_port={DEBUG_PORT}."
            ) from error
        pages = [t for t in targets if "org.knime.ui.java/editor" in t.get("url", "")]
        if not pages:
            raise RuntimeError("KNIME UI page not found. Is KNIME still starting?")
        self.socket = await websockets.connect(pages[0]["webSocketDebuggerUrl"], max_size=None)
        return self

    async def __aexit__(self, *_):
        await self.socket.close()

    async def evaluate(self, expression: str):
        message_id = next(self.ids)
        await self.socket.send(json.dumps({
            "id": message_id,
            "method": "Runtime.evaluate",
            "params": {"expression": expression, "awaitPromise": True, "returnByValue": True},
        }))
        async with asyncio.timeout(RPC_TIMEOUT_SECONDS):
            while True:
                message = json.loads(await self.socket.recv())
                if message.get("id") == message_id:
                    result = message["result"]
                    if "exceptionDetails" in result:
                        raise RuntimeError(str(result["exceptionDetails"])[:500])
                    return result["result"].get("value")

    async def call(self, method: str, **params):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        raw = await self.evaluate(
            f"window.EquoCommService.send({json.dumps(RPC_ACTION)}, {json.dumps(body)})"
        )
        response = json.loads(raw)
        if "error" in response:
            raise RuntimeError(f"{method}: {response['error'].get('message')}")
        return response.get("result")

    async def project(self, project_id: str | None) -> str:
        """Return the given project, or the only open one, and show it in the UI."""
        project = await self.resolve_project(project_id)
        await self.show(project)
        return project

    async def resolve_project(self, project_id: str | None) -> str:
        if project_id:
            return project_id
        state = await self.call("ApplicationService.getState")
        projects = state.get("openProjects", [])
        active = [p for p in projects if p.get("activeWorkflowId")]
        if len(active) == 1:
            return active[0]["projectId"]
        if len(projects) == 1:
            return projects[0]["projectId"]
        raise RuntimeError("Pass project_id. Open projects: " + json.dumps(
            [{"project_id": p["projectId"], "name": p["name"]} for p in projects]
        ))

    async def show(self, project: str):
        """Make the project the active tab, so the UI store tracks it."""
        target = json.dumps(project)
        push = (
            f"{APP}.$router.push({{name: 'WorkflowPage', "
            f"params: {{projectId: {target}, workflowId: 'root'}}}}).then(() => null)"
        )
        await self.evaluate(f"{ACTIVE}?.projectId === {target} ? null : {push}")
        for attempt in range(40):
            if await self.evaluate(f"{ACTIVE}?.projectId") == project:
                return
            if attempt == 12:
                # The route can already point at the project while the store
                # shows another one, which makes the push above a no-op.
                await self.evaluate(
                    f"{APP}.$router.push({{path: '/get-started'}}).then(() => {push})"
                )
            await asyncio.sleep(0.25)
        raise RuntimeError(f"Project {project} did not become active")

    async def workflow(self, project_id: str, workflow_id: str) -> dict:
        """Read a workflow.

        The root comes from the UI store. Repeated getWorkflow calls evict the
        snapshot that the UI follows, which makes workflow commands hang.
        """
        if workflow_id == "root":
            return json.loads(await self.evaluate(f"JSON.stringify({ACTIVE})"))
        result = await self.call(
            "WorkflowService.getWorkflow", projectId=project_id, workflowId=workflow_id,
            versionId=CURRENT, includeInteractionInfo=True,
        )
        return result["workflow"]

    async def command(self, project_id: str, workflow_id: str, **workflow_command):
        result = await self.call(
            "WorkflowService.executeWorkflowCommand", projectId=project_id,
            workflowId=workflow_id, workflowCommand=workflow_command,
        )
        await asyncio.sleep(STORE_SYNC_SECONDS)
        return result


def merge(base: dict, patch: dict) -> dict:
    """Recursively apply patch to base."""
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merge(base[key], value)
        else:
            base[key] = value
    return base


def node_states(workflow: dict) -> dict:
    states = {}
    for node_id, node in workflow.get("nodes", {}).items():
        state = node.get("state") or {}
        states[node_id] = {
            key: value
            for key, value in {
                "state": state.get("executionState"),
                "error": state.get("error"),
                "warning": state.get("warning"),
            }.items()
            if value
        }
    return states


async def load_dialog(gateway: Gateway, ids: dict, node_id: str) -> dict:
    dialog = await gateway.call("NodeService.getNodeDialog", **ids, nodeId=node_id)
    if dialog.get("deactivationRequired"):
        await gateway.call(
            "NodeService.deactivateNodeDataServices", **ids, nodeId=node_id, extensionType="dialog"
        )
    return json.loads(dialog["initialData"])["result"]


async def require_web_dialog(gateway: Gateway, project: str, workflow_id: str, node_id: str):
    node = (await gateway.workflow(project, workflow_id))["nodes"].get(node_id)
    if node is None:
        raise ValueError(f"Node {node_id} not found")
    if node.get("dialogType") != "web":
        raise ValueError(
            f"Node {node_id} has dialog type {node.get('dialogType')!r}. "
            "Use live_get_node_settings and live_set_node_settings instead."
        )


@mcp.tool()
async def live_list_projects() -> list[dict]:
    """List workflows open in the running KNIME."""
    async with Gateway() as gateway:
        state = await gateway.call("ApplicationService.getState")
    return [
        {"project_id": p["projectId"], "name": p["name"], "active": bool(p.get("activeWorkflowId"))}
        for p in state.get("openProjects", [])
    ]


@mcp.tool()
async def live_create_workflow(name: str) -> dict:
    """Create a workflow at the root of the local space and open it."""
    async with Gateway() as gateway:
        item = await gateway.call(
            "SpaceService.createWorkflow", spaceProviderId="local", spaceId="local",
            itemId="root", itemName=name,
        )
        return await open_item(gateway, item["id"])


async def open_item(gateway: Gateway, item_id: str) -> dict:
    await gateway.evaluate(
        f"Promise.resolve(window.openProject('local', {json.dumps(item_id)}, 'local'))"
        ".then(() => null)"
    )
    for _ in range(60):
        state = await gateway.call("ApplicationService.getState")
        for project in state.get("openProjects", []):
            if project.get("origin", {}).get("itemId") == item_id:
                return {"project_id": project["projectId"], "name": project["name"]}
        await asyncio.sleep(0.5)
    raise RuntimeError(f"Item {item_id} did not open")


@mcp.tool()
async def live_open_workflow(path: str) -> dict:
    """Open a workflow of the local space, by workspace-relative path."""
    async with Gateway() as gateway:
        item_id = "root"
        for part in Path(path).parts:
            group = await gateway.call(
                "SpaceService.listWorkflowGroup", spaceProviderId="local", spaceId="local",
                itemId=item_id,
            )
            match = [i for i in group["items"] if i["name"] == part]
            if not match:
                raise ValueError(f"{part!r} not found in local space")
            item_id = match[0]["id"]
        return await open_item(gateway, item_id)


@mcp.tool()
async def live_get_workflow(project_id: str | None = None, workflow_id: str = "root") -> dict:
    """Return nodes, connections and states, including unsaved changes.

    Node ids look like root:12. For a metanode or component, pass its node id
    as workflow_id.
    """
    async with Gateway() as gateway:
        project = await gateway.project(project_id)
        workflow = await gateway.workflow(project, workflow_id)
    templates = workflow.get("nodeTemplates", {})
    nodes = []
    for node_id, node in workflow.get("nodes", {}).items():
        template = templates.get(node.get("templateId"), {})
        nodes.append({
            "id": node_id,
            "name": template.get("name") or node.get("name"),
            "kind": node.get("kind"),
            "dialog": node.get("dialogType"),
            "state": (node.get("state") or {}).get("executionState"),
            "ports": [
                {"index": p["index"], "name": p.get("name"), "info": p.get("info")}
                for p in node.get("outPorts", [])
            ],
            "in_ports": [
                {"index": p["index"], "name": p.get("name")} for p in node.get("inPorts", [])
            ],
        })
    connections = [
        {
            "id": connection_id,
            "from": c["sourceNode"],
            "from_port": c["sourcePort"],
            "to": c["destNode"],
            "to_port": c["destPort"],
        }
        for connection_id, c in workflow.get("connections", {}).items()
    ]
    annotations = [annotation_summary(a) for a in workflow.get("workflowAnnotations", [])]
    return {
        "project_id": project, "nodes": nodes, "connections": connections,
        "annotations": annotations,
    }


@mcp.tool()
async def live_search_nodes(query: str, limit: int = 10) -> list[dict]:
    """Search installed nodes. Use the returned factory with live_add_node."""
    async with Gateway() as gateway:
        result = await gateway.call(
            "NodeRepositoryService.searchNodes", q=query, tags=None, allTagsMatch=True,
            offset=0, limit=limit, fullTemplateInfo=False, portTypeId=None, nodeRelation=None,
        )
    return [{"name": n["name"], "factory": n["id"], "type": n.get("type")} for n in result["nodes"]]


@mcp.tool()
async def live_add_node(
    factory: str, x: int, y: int, project_id: str | None = None, workflow_id: str = "root"
) -> dict:
    """Add a node at canvas position (x, y) and return its node id."""
    async with Gateway() as gateway:
        project = await gateway.project(project_id)
        result = await gateway.command(
            project, workflow_id, kind="add_node", position={"x": x, "y": y},
            nodeFactory={"className": factory},
        )
    return {"node_id": result["newNodeId"]}


@mcp.tool()
async def live_connect_nodes(
    source_node: str, source_port: int, target_node: str, target_port: int,
    project_id: str | None = None, workflow_id: str = "root",
) -> str:
    """Connect two nodes. Port 0 is the flow variable port, data starts at 1."""
    async with Gateway() as gateway:
        project = await gateway.project(project_id)
        await gateway.command(
            project, workflow_id, kind="connect", sourceNodeId=source_node,
            sourcePortIdx=source_port, destinationNodeId=target_node,
            destinationPortIdx=target_port,
        )
    return "connected"


@mcp.tool()
async def live_delete(
    node_ids: list[str] | None = None, connection_ids: list[str] | None = None,
    annotation_ids: list[str] | None = None,
    project_id: str | None = None, workflow_id: str = "root",
) -> str:
    """Delete nodes, connections or annotations. KNIME can undo this until the project closes."""
    async with Gateway() as gateway:
        project = await gateway.project(project_id)
        await gateway.command(
            project, workflow_id, kind="delete", nodeIds=node_ids or [],
            connectionIds=connection_ids or [], annotationIds=annotation_ids or [],
        )
    return "deleted"


@mcp.tool()
async def live_get_node_config(
    node_id: str, project_id: str | None = None, workflow_id: str = "root"
) -> dict:
    """Return settings and their JSON schema. Only for nodes with a web dialog."""
    async with Gateway() as gateway:
        project = await gateway.project(project_id)
        await require_web_dialog(gateway, project, workflow_id, node_id)
        ids = {"projectId": project, "workflowId": workflow_id, "versionId": CURRENT}
        dialog = await load_dialog(gateway, ids, node_id)
    return {"settings": dialog["data"], "schema": dialog["schema"]}


@mcp.tool()
async def live_set_node_config(
    node_id: str, settings: dict, project_id: str | None = None, workflow_id: str = "root"
) -> dict:
    """Merge settings into the node configuration and apply it.

    Pass only changed keys, nested as in live_get_node_config. Applying can
    reset the node and everything downstream.
    """
    async with Gateway() as gateway:
        project = await gateway.project(project_id)
        await require_web_dialog(gateway, project, workflow_id, node_id)
        ids = {"projectId": project, "workflowId": workflow_id, "versionId": CURRENT}
        dialog = await load_dialog(gateway, ids, node_id)
        request = json.dumps({
            "data": merge(dialog["data"], settings),
            "flowVariableSettings": dialog.get("flowVariableSettings", {}),
        })
        raw = await gateway.call(
            "NodeService.callNodeDataService", **ids, nodeId=node_id, extensionType="dialog",
            serviceType="apply_data", dataServiceRequest=request,
        )
    return json.loads(raw)


async def change_states(project_id, workflow_id, node_ids, action, timeout_seconds) -> dict:
    async with Gateway() as gateway:
        project = await gateway.project(project_id)
        await gateway.call(
            "NodeService.changeNodeStates", projectId=project, workflowId=workflow_id,
            nodeIds=node_ids or [], action=action,
        )
        deadline = time.monotonic() + timeout_seconds
        while True:
            await asyncio.sleep(0.5 if workflow_id == "root" else 3)
            states = node_states(await gateway.workflow(project, workflow_id))
            busy = [i for i, s in states.items() if s.get("state") in BUSY_STATES]
            if not busy:
                return {"finished": True, "nodes": states}
            if time.monotonic() > deadline:
                return {"finished": False, "still_running": busy, "nodes": states}


def xml_entry(key: str, value, entry_type: str | None = None) -> ET.Element:
    """Build a config entry, inferring its type unless one is given."""
    if entry_type is None:
        if isinstance(value, bool):
            entry_type = "xboolean"
        elif isinstance(value, int):
            entry_type = "xint" if -(2**31) <= value < 2**31 else "xlong"
        elif isinstance(value, float):
            entry_type = "xdouble"
        else:
            entry_type = "xstring"
    entry = ET.Element(f"{NS}entry", {"key": key, "type": entry_type})
    if value is None:
        entry.set("isnull", "true")
        entry.set("value", "")
    elif isinstance(value, bool):
        entry.set("value", "true" if value else "false")
    else:
        # KNIME stores control characters such as newlines as %%000NN.
        entry.set("value", "".join(
            f"%%{ord(char):05d}" if ord(char) < 32 else char for char in str(value)
        ))
    return entry


def apply_settings(config: ET.Element, changes: dict):
    """Merge changes into a config element.

    Existing entries keep their type. A dict is a nested config, a list is a
    KNIME array, and {"@type": "xdouble", "value": "-Infinity"} forces a type.
    """
    for key, value in changes.items():
        existing = next((c for c in config if c.get("key") == key), None)
        position = list(config).index(existing) if existing is not None else len(config)
        is_entry = existing is not None and existing.tag == f"{NS}entry"
        if isinstance(value, dict) and "@type" in value:
            replacement = xml_entry(key, value.get("value"), value["@type"])
        elif isinstance(value, dict):
            if existing is not None and not is_entry:
                apply_settings(existing, value)
                continue
            replacement = ET.Element(f"{NS}config", {"key": key})
            apply_settings(replacement, value)
        elif isinstance(value, list):
            old_types = [] if existing is None or is_entry else [
                c.get("type") for c in existing if c.get("key") != "array-size"
            ]
            replacement = ET.Element(f"{NS}config", {"key": key})
            replacement.append(xml_entry("array-size", len(value), "xint"))
            for index, item in enumerate(value):
                replacement.append(
                    xml_entry(str(index), item, old_types[0] if old_types else None)
                )
        else:
            replacement = xml_entry(key, value, existing.get("type") if is_entry else None)
        if existing is not None:
            config.remove(existing)
        config.insert(position, replacement)


def model_config(root: ET.Element) -> ET.Element:
    model = next((c for c in root if c.get("key") == "model"), None)
    if model is None:
        raise ValueError("This node has no model settings")
    return model


async def find_item_path(gateway: Gateway, item_id: str, group: str = "root") -> Path | None:
    """Find the workspace-relative path of a local space item."""
    listing = await gateway.call(
        "SpaceService.listWorkflowGroup", spaceProviderId="local", spaceId="local", itemId=group
    )
    for item in listing["items"]:
        if item["id"] == item_id:
            return Path(item["name"])
        if item["type"] == "WorkflowGroup":
            found = await find_item_path(gateway, item_id, item["id"])
            if found is not None:
                return Path(item["name"]) / found
    return None


async def project_item(gateway: Gateway, project: str) -> str:
    state = await gateway.call("ApplicationService.getState")
    for candidate in state.get("openProjects", []):
        if candidate["projectId"] == project:
            return candidate["origin"]["itemId"]
    raise ValueError(f"Project {project} is not open")


def locate_node(workflow_dir: Path, node_id: str) -> tuple[Path, str]:
    """Find the saved settings file of a node and the id of its workflow.

    Walks workflow.knime files level by level. A metanode's entry points to
    <folder>/workflow.knime. A component's entry points to <folder>/settings.xml,
    its inner workflow is <folder>/workflow.knime, and ids of nodes inside it
    carry an extra :0, as in root:6:0:4, whose workflow id is root:6.
    """
    parts = node_id.split(":")
    if parts[0] != "root" or len(parts) < 2:
        raise ValueError(f"Not a node id: {node_id}")
    directory, container, index = workflow_dir, "root", 1
    while True:
        nodes = load(directory / "workflow.knime").get("nodes", {}).values()
        entry = next((n for n in nodes if n.get("id") == parts[index]), None)
        if entry is None:
            missing = ":".join(parts[: index + 1])
            raise ValueError(f"Node {missing} is not saved yet. Call live_save first.")
        path = directory / entry["node_settings_file"]
        if index == len(parts) - 1:
            return path, container
        container = ":".join(parts[: index + 1])
        directory = path.parent
        index += 1
        if entry.get("node_type") == "SubNode":
            if parts[index] != "0" or index == len(parts) - 1:
                raise ValueError(f"Nodes inside component {container} have ids like {container}:0:<n>")
            index += 1


async def workflow_folder(gateway: Gateway, project: str) -> Path:
    relative = await find_item_path(gateway, await project_item(gateway, project))
    if relative is None:
        raise ValueError("Only workflows in the local space are supported")
    return WORKSPACE / relative


async def settings_file(gateway: Gateway, project: str, node_id: str) -> Path:
    """Locate the saved settings.xml of a node, at any nesting level."""
    return locate_node(await workflow_folder(gateway, project), node_id)[0]


async def find_container(gateway: Gateway, project: str, node_id: str) -> tuple[str, dict]:
    """Return the id and content of the live workflow that holds a node.

    Nodes in a metanode root:5 look like root:5:2. Nodes in a component root:6
    look like root:6:0:4, with the component id as workflow id.
    """
    parts = node_id.split(":")
    candidates = [":".join(parts[:-1])]
    if len(parts) > 3 and parts[-2] == "0":
        candidates.insert(0, ":".join(parts[:-2]))
    for candidate in candidates:
        try:
            workflow = await gateway.workflow(project, candidate)
        except RuntimeError:
            continue
        if node_id in workflow.get("nodes", {}):
            return candidate, workflow
    raise ValueError(f"Node {node_id} not found")


def render_config(tree: ET.ElementTree, original: bytes) -> bytes:
    """Serialize a settings file in the format of its original bytes.

    Keeps the XML declaration line as it was, the line ending of the body
    (KNIME writes CRLF after an LF-terminated first line), 4-space indentation
    when the original was indented, and the trailing newline.
    """
    end = original.index(b"\n") + 1
    header, body = original[:end], original[end:]
    newline = "\r\n" if b"\r\n" in body else "\n"
    root = tree.getroot()
    if b"\n    <" in body:
        ET.indent(root, space="    ")
    text = ET.tostring(root, encoding="unicode").replace(" />", "/>")
    trailing = body[len(body.rstrip(b"\r\n")):].decode()
    return header + (text.replace("\n", newline) + trailing).encode("utf-8")


async def close_project(gateway: Gateway, project: str):
    state = await gateway.call("ApplicationService.getState")
    others = [p["projectId"] for p in state["openProjects"] if p["projectId"] != project]
    # Like the UI, continue with the last other tab, so route and store agree.
    following = json.dumps(others[-1]) if others else "undefined"
    await gateway.evaluate(
        f"Promise.resolve(window.closeProject({json.dumps(project)}, {following}))"
        ".then(() => null)"
    )
    for _ in range(40):
        state = await gateway.call("ApplicationService.getState")
        if project not in [p["projectId"] for p in state.get("openProjects", [])]:
            break
        await asyncio.sleep(0.25)
    else:
        raise RuntimeError("Project did not close")
    # The UI store follows a moment later. Wait, so later reads see the next tab.
    for _ in range(20):
        if await gateway.evaluate(f"{ACTIVE}?.projectId") != project:
            return
        await asyncio.sleep(0.25)


@mcp.tool()
async def live_get_node_settings(
    node_id: str, project_id: str | None = None
) -> dict:
    """Return the saved model settings of any node, including Swing dialog nodes.

    Works at any nesting level: root:12, root:5:2 inside metanode root:5, or
    root:6:0:4 inside component root:6. Reads settings.xml, so call live_save
    first to include recent changes.
    """
    async with Gateway() as gateway:
        project = await gateway.project(project_id)
        path = await settings_file(gateway, project, node_id)
    return to_python(model_config(ET.parse(path).getroot()))


@mcp.tool()
async def live_set_node_settings(
    node_id: str, settings: dict, replace: bool = False, project_id: str | None = None
) -> dict:
    """Change the model settings of any node, including Swing dialog nodes.

    Use this for nodes that live_set_node_config refuses, and for any node
    inside a metanode (root:5:2) or component (root:6:0:4), where the web
    dialog tools do not reach. It resets the node and everything downstream,
    saves the project, closes it, edits settings.xml and reopens it, so the
    undo history is lost and project_id changes. Use the returned project_id
    afterwards. If KNIME rejects the settings, it shows a dialog that the user
    must dismiss, and the original settings are restored.

    Settings merge into the existing ones, or replace them all if replace is
    true. A dict is a nested config and a list is a KNIME array. To force a
    type, pass {"@type": "xdouble", "value": "-Infinity"}. Newlines in strings,
    such as an Expression script, can be given as \\n or as KNIME's %%00010.
    """
    async with Gateway() as gateway:
        project = await gateway.project(project_id)
        container, workflow = await find_container(gateway, project, node_id)
        states = node_states(workflow)
        busy = [i for i, s in states.items() if s.get("state") in BUSY_STATES]
        if busy:
            raise RuntimeError(f"Nodes are still running: {busy}")
        executed = states[node_id].get("state") == "EXECUTED"
    if executed:
        await change_states(project, container, [node_id], "reset", 30)
    async with Gateway() as gateway:
        await save_project(gateway, project)
        item = await project_item(gateway, project)
        path = await settings_file(gateway, project, node_id)
        original = path.read_bytes()
        tree = ET.parse(path)
        model = model_config(tree.getroot())
        if replace:
            for child in list(model):
                model.remove(child)
        apply_settings(model, settings)
        await close_project(gateway, project)
        try:
            path.write_bytes(render_config(tree, original))
            reopened = await open_item(gateway, item)
        except Exception as error:
            path.write_bytes(original)
            raise RuntimeError(
                "KNIME did not reopen the workflow, so settings.xml was restored. It probably "
                "rejected the settings and shows a Workflow Load dialog. Click OK there, close "
                "the workflow without saving, and reopen it."
            ) from error
        await gateway.show(reopened["project_id"])
        await asyncio.sleep(STORE_SYNC_SECONDS)
        states = node_states(await gateway.workflow(reopened["project_id"], container))
    return {
        "project_id": reopened["project_id"],
        "node": states.get(node_id),
        "settings": to_python(model_config(ET.parse(path).getroot())),
    }


@mcp.tool()
async def live_execute(
    node_ids: list[str] | None = None, timeout_seconds: int = 120,
    project_id: str | None = None, workflow_id: str = "root",
) -> dict:
    """Execute nodes, or all nodes if none are given, and wait for the result."""
    return await change_states(project_id, workflow_id, node_ids, "execute", timeout_seconds)


@mcp.tool()
async def live_reset(
    node_ids: list[str] | None = None, project_id: str | None = None, workflow_id: str = "root"
) -> dict:
    """Reset nodes, or all nodes if none are given."""
    return await change_states(project_id, workflow_id, node_ids, "reset", 30)


@mcp.tool()
async def live_read_table(
    node_id: str, port: int = 1, offset: int = 0, limit: int = 50,
    project_id: str | None = None, workflow_id: str = "root",
) -> dict:
    """Read rows from the table at an executed node's output port."""
    async with Gateway() as gateway:
        project = await gateway.project(project_id)
        ids = {"projectId": project, "workflowId": workflow_id, "versionId": CURRENT}
        target = {**ids, "nodeId": node_id, "portIdx": port, "viewIdx": 1}
        view = await gateway.call("PortService.getPortView", **target)
        initial = json.loads(view["initialData"])["result"]["table"]
        columns = initial["displayedColumns"]
        request = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "getTable",
            "params": [columns, offset, limit, [], True, True, False, False],
        })
        raw = await gateway.call(
            "PortService.callPortDataService", **target, serviceType="data",
            dataServiceRequest=request,
        )
        if view.get("deactivationRequired"):
            await gateway.call("PortService.deactivatePortDataServices", **target)
    table = json.loads(raw)["result"]
    # Each row starts with the row index and the row key.
    return {
        "columns": columns,
        "row_count": initial["rowCount"],
        "rows": [row[2:] for row in table["rows"]],
    }


async def save_project(gateway: Gateway, project: str):
    await gateway.evaluate(
        f"Promise.resolve(window.saveProject({json.dumps(project)}, false)).then(() => null)"
    )
    for _ in range(60):
        if not (await gateway.workflow(project, "root")).get("dirty"):
            return
        await asyncio.sleep(0.5)
    raise RuntimeError("Save did not finish within 30 seconds")


@mcp.tool()
async def live_save(project_id: str | None = None) -> str:
    """Save a project to disk, overwriting the saved version."""
    async with Gateway() as gateway:
        await save_project(gateway, await gateway.project(project_id))
    return "saved"


@mcp.tool()
async def live_close_project(project_id: str, save: bool | None = None) -> str:
    """Close an open project.

    With unsaved changes, pass save=True to save first or save=False to
    discard them. Without either, a project with unsaved changes is not closed.
    """
    async with Gateway() as gateway:
        await gateway.show(project_id)
        dirty = (await gateway.workflow(project_id, "root")).get("dirty")
        if dirty and save is None:
            raise RuntimeError("The project has unsaved changes. Pass save=True or save=False.")
        if dirty and save:
            await save_project(gateway, project_id)
        if dirty and not save:
            await force_close_project(gateway, project_id)
        else:
            await close_project(gateway, project_id)
    return "closed"


async def force_close_project(gateway: Gateway, project: str):
    """Close a project without the native save prompt, discarding changes."""
    state = await gateway.call("ApplicationService.getState")
    others = [p["projectId"] for p in state["openProjects"] if p["projectId"] != project]
    await gateway.evaluate(
        f"Promise.resolve(window.forceCloseProjects({json.dumps(project)})).then(() => null)"
    )
    for _ in range(40):
        state = await gateway.call("ApplicationService.getState")
        if project not in [p["projectId"] for p in state.get("openProjects", [])]:
            break
        await asyncio.sleep(0.25)
    else:
        raise RuntimeError("Project did not close")
    if others:
        await gateway.show(others[-1])


ANNOTATION_COLORS = {
    "none": "#FFFFFF", "silver": "#C0C4C6", "gray": "#6E6E6E", "aquamarine": "#2B94B1",
    "blue": "#1A417A", "yellow": "#FFD800", "orange": "#FF9632", "red": "#FF4B4B",
    "lime": "#C8E632", "green": "#3CB44B", "avocado": "#CBD9A9", "petrol": "#469990",
    "dark_petrol": "#005559", "wood": "#D2A384", "dark_wood": "#77563C",
}


def annotation_html(text: str) -> str:
    """Use text as HTML if it starts with a tag, else make one paragraph per line."""
    if text.lstrip().startswith("<"):
        return text
    return "".join(f"<p>{html.escape(line)}</p>" for line in text.split("\n"))


def annotation_color(color: str) -> str:
    color = ANNOTATION_COLORS.get(color.lower(), color)
    if not (color.startswith("#") and len(color) == 7):
        raise ValueError(f"Use #RRGGBB or one of: {', '.join(ANNOTATION_COLORS)}")
    return color.upper()


@mcp.tool()
async def live_add_annotation(
    text: str, x: int, y: int, width: int = 300, height: int = 100,
    border_color: str = "yellow", project_id: str | None = None, workflow_id: str = "root",
) -> dict:
    """Add a workflow annotation (a note on the canvas) and return its id.

    text is HTML if it starts with a tag, such as "<p><b>Step 1</b> load data</p>",
    otherwise plain text with one paragraph per line. border_color is #RRGGBB
    or a KNIME colour name: yellow, orange, red, green, lime, avocado,
    aquamarine, blue, petrol, dark_petrol, wood, dark_wood, silver, gray, none.
    For a note inside a metanode or component, pass its node id as workflow_id.
    """
    async with Gateway() as gateway:
        project = await gateway.project(project_id)
        color = annotation_color(border_color)
        result = await gateway.command(
            project, workflow_id, kind="add_workflow_annotation",
            bounds={"x": x, "y": y, "width": width, "height": height}, borderColor=color,
        )
        annotation_id = result["newAnnotationId"]
        await gateway.command(
            project, workflow_id, kind="update_workflow_annotation", annotationId=annotation_id,
            text=annotation_html(text), borderColor=color,
        )
    return {"annotation_id": annotation_id}


@mcp.tool()
async def live_update_annotation(
    annotation_id: str, text: str | None = None, border_color: str | None = None,
    x: int | None = None, y: int | None = None, width: int | None = None,
    height: int | None = None, project_id: str | None = None, workflow_id: str = "root",
) -> dict:
    """Change the text, border colour, position or size of a workflow annotation.

    Only the given values change. Annotation ids come from live_get_workflow,
    such as root_0 or root:5_1. text and border_color work as in
    live_add_annotation.
    """
    async with Gateway() as gateway:
        project = await gateway.project(project_id)
        workflow = await gateway.workflow(project, workflow_id)
        current = next(
            (a for a in workflow.get("workflowAnnotations", []) if a["id"] == annotation_id), None
        )
        if current is None:
            raise ValueError(f"Annotation {annotation_id} not found in {workflow_id}")
        if text is not None or border_color is not None:
            await gateway.command(
                project, workflow_id, kind="update_workflow_annotation", annotationId=annotation_id,
                text=annotation_html(text) if text is not None else current["text"]["value"],
                borderColor=annotation_color(border_color) if border_color else current["borderColor"],
            )
        moves = {"x": x, "y": y, "width": width, "height": height}
        if any(value is not None for value in moves.values()):
            bounds = {k: v if v is not None else current["bounds"][k] for k, v in moves.items()}
            await gateway.command(
                project, workflow_id, kind="transform_workflow_annotation",
                annotationId=annotation_id, bounds=bounds,
            )
        workflow = await gateway.workflow(project, workflow_id)
    updated = next(a for a in workflow["workflowAnnotations"] if a["id"] == annotation_id)
    return annotation_summary(updated)


def annotation_summary(annotation: dict) -> dict:
    return {
        "id": annotation["id"],
        "text": (annotation.get("text") or {}).get("value"),
        "bounds": annotation.get("bounds"),
        "border_color": annotation.get("borderColor"),
    }


PORT_TYPES = {
    "table": "org.knime.core.node.BufferedDataTable",
    "flow_variable": "org.knime.core.node.port.flowvariable.FlowVariablePortObject",
}


@mcp.tool()
async def live_add_port(
    node_id: str, side: str, port_type: str = "table", port_group: str | None = None,
    project_id: str | None = None, workflow_id: str = "root",
) -> dict:
    """Add an input or output port to a metanode, component or dynamic-port node.

    side is "input" or "output". port_type is "table", "flow_variable" or a
    full KNIME port type id. port_group is only needed for native nodes with
    several port groups. Returns the new port index. On metanodes, data ports
    start at 0; on components and nodes, 0 is the flow variable port.
    """
    if side not in ("input", "output"):
        raise ValueError('side must be "input" or "output"')
    command = {
        "kind": "add_port", "nodeId": node_id, "side": side,
        "portTypeId": PORT_TYPES.get(port_type, port_type),
    }
    if port_group:
        command["portGroup"] = port_group
    async with Gateway() as gateway:
        project = await gateway.project(project_id)
        result = await gateway.command(project, workflow_id, **command)
    return {"port_index": result["newPortIdx"]}


@mcp.tool()
async def live_remove_port(
    node_id: str, side: str, port_index: int,
    project_id: str | None = None, workflow_id: str = "root",
) -> str:
    """Remove an input or output port of a metanode, component or dynamic-port node.

    Port indices are listed by live_get_workflow. Connections to the port are
    removed too.
    """
    if side not in ("input", "output"):
        raise ValueError('side must be "input" or "output"')
    async with Gateway() as gateway:
        project = await gateway.project(project_id)
        await gateway.command(
            project, workflow_id, kind="remove_port", nodeId=node_id, side=side,
            portIndex=port_index,
        )
    return "removed"


@mcp.tool()
async def live_copy_paste(
    node_ids: list[str], source_project_id: str, target_project_id: str, x: int, y: int,
    annotation_ids: list[str] | None = None, source_workflow_id: str = "root",
    target_workflow_id: str = "root",
) -> dict:
    """Copy nodes, metanodes, components and annotations into another workflow.

    Works between two open projects or within one, at any nesting level.
    Connections between copied nodes are kept. Nodes get new ids in the
    target, which are returned. (x, y) is where the copied group's top-left
    corner lands. The clipboard of the user is not touched.
    """
    async with Gateway() as gateway:
        # KNIME refuses commands on a project that is not the active tab.
        await gateway.show(source_project_id)
        copied = await gateway.call(
            "WorkflowService.executeWorkflowCommand", projectId=source_project_id,
            workflowId=source_workflow_id, workflowCommand={
                "kind": "copy", "nodeIds": node_ids, "annotationIds": annotation_ids or [],
                "connectionBendpoints": {},
            },
        )
        await gateway.show(target_project_id)
        pasted = await gateway.command(
            target_project_id, target_workflow_id, kind="paste", content=copied["content"],
            position={"x": x, "y": y},
        )
    return {"node_ids": pasted["nodeIds"], "annotation_ids": pasted["annotationIds"]}


@mcp.tool()
def import_knwf(knwf_path: str, name: str | None = None) -> str:
    """Unpack a .knwf export into the workspace root, without overwriting.

    Then open it with live_open_workflow, using the returned path, to copy
    parts of it with live_copy_paste. name defaults to the workflow's own name.
    """
    source = Path(knwf_path).expanduser()
    with zipfile.ZipFile(source) as archive:
        members = [m for m in archive.namelist() if m.strip("/")]
        top = {m.split("/", 1)[0] for m in members}
        if len(top) != 1 or f"{next(iter(top))}/workflow.knime" not in members:
            raise ValueError("Not a single-workflow .knwf export")
        original = next(iter(top))
        target = (WORKSPACE / (name or original)).resolve()
        if not target.is_relative_to(WORKSPACE) or target == WORKSPACE:
            raise ValueError(f"Invalid name: {name}")
        if target.exists():
            raise ValueError(f"{target.name} already exists in the workspace")
        for member in members:
            relative = member.split("/", 1)[1] if "/" in member else ""
            destination = (target / relative).resolve()
            if not destination.is_relative_to(target):
                raise ValueError(f"Unsafe path in archive: {member}")
            if member.endswith("/"):
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(archive.read(member))
    return str(target.relative_to(WORKSPACE))


if __name__ == "__main__":
    mcp.run()
