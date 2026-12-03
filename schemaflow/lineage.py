"""OpenLineage lineage graph integration (Marquez HTTP API + local OpenLineage JSON fallback)."""
from collections import defaultdict, deque
import json
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


def _matches_target(name, target):
    name_l = (name or "").strip().lower()
    target_l = (target or "").strip().lower()
    return bool(target_l) and (name_l == target_l or name_l.endswith("." + target_l))


def _bfs_lineage(nodes, adj_out, adj_in, target, depth, source):
    target_ids = [
        nid for nid, info in nodes.items()
        if info["type"] == "dataset" and _matches_target(info["name"], target)
    ]

    def walk(adj, reverse_edge):
        visited = set(target_ids)
        collected = []
        edge_pairs = set()
        queue = deque((tid, 0) for tid in target_ids)
        while queue:
            cur, dist = queue.popleft()
            if dist >= depth:
                continue
            for nbr in adj.get(cur, ()):
                edge_pairs.add((nbr, cur) if reverse_edge else (cur, nbr))
                if nbr not in visited:
                    visited.add(nbr)
                    if nbr in nodes:
                        collected.append(nodes[nbr])
                    queue.append((nbr, dist + 1))
        return collected, edge_pairs

    upstream_raw, up_edges = walk(adj_in, reverse_edge=True)
    downstream_raw, down_edges = walk(adj_out, reverse_edge=False)

    def dedupe_sort(items):
        seen = {}
        for item in items:
            key = (item["type"], item["name"], item.get("namespace"))
            seen[key] = item
        return sorted(seen.values(), key=lambda x: (x["type"], x["name"], x.get("namespace") or ""))

    edge_objs = sorted(
        {
            (
                nodes[u]["name"] if u in nodes else u,
                nodes[v]["name"] if v in nodes else v,
            )
            for u, v in (up_edges | down_edges)
        }
    )
    return {
        "source": source,
        "target": target,
        "upstream": dedupe_sort(upstream_raw),
        "downstream": dedupe_sort(downstream_raw),
        "edges": [{"source": s, "target": t} for s, t in edge_objs],
    }


def _parse_marquez_graph(graph, target, depth=2, source="marquez"):
    nodes = {}
    adj_out = defaultdict(set)
    adj_in = defaultdict(set)
    for node in graph or []:
        if not isinstance(node, dict):
            continue
        nid = node.get("id")
        if not nid:
            continue
        ntype = (node.get("type") or "").strip().lower()
        data = node.get("data") if isinstance(node.get("data"), dict) else {}
        name = data.get("name") or node.get("name") or nid
        namespace = data.get("namespace") or node.get("namespace")
        nodes[nid] = {
            "name": name,
            "type": "job" if ntype == "job" else "dataset",
            "namespace": namespace,
        }
        for edge in node.get("inEdges") or []:
            if isinstance(edge, dict):
                origin = edge.get("origin")
                dest = edge.get("destination") or nid
                if origin and dest:
                    adj_out[origin].add(dest)
                    adj_in[dest].add(origin)
        for edge in node.get("outEdges") or []:
            if isinstance(edge, dict):
                origin = edge.get("origin") or nid
                dest = edge.get("destination")
                if origin and dest:
                    adj_out[origin].add(dest)
                    adj_in[dest].add(origin)
    return _bfs_lineage(nodes, adj_out, adj_in, target, depth, source)


def fetch_marquez_lineage(base_url, namespace, target, depth=2, timeout=10):
    """Query Marquez /api/v1/lineage for dataset:<namespace>:<target>."""
    node_id = f"dataset:{namespace}:{target}"
    url = f"{base_url.rstrip('/')}/api/v1/lineage?nodeId={quote(node_id, safe='')}&depth={int(depth)}"
    req = Request(url, headers={"Accept": "application/json"})
    try:
        with urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (HTTPError, URLError, OSError, TimeoutError, ValueError) as exc:
        raise RuntimeError(f"Marquez lineage lookup failed for {url}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("graph"), list):
        raise RuntimeError(f"Marquez lineage response missing 'graph' list for {url}")
    return _parse_marquez_graph(data["graph"], target, depth=depth, source="marquez")


def load_openlineage_json(path, target, depth=2):
    """Load lineage from a local OpenLineage RunEvent(s) JSON file or Marquez graph export."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"OpenLineage JSON file not found: {path}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in OpenLineage file {path}: {exc}") from exc

    if isinstance(data, dict) and isinstance(data.get("graph"), list):
        return _parse_marquez_graph(data["graph"], target, depth=depth, source="openlineage_json")

    if isinstance(data, list):
        events = data
    elif isinstance(data, dict) and isinstance(data.get("events"), list):
        events = data["events"]
    elif isinstance(data, dict) and any(k in data for k in ("job", "inputs", "outputs")):
        events = [data]
    else:
        raise ValueError(f"Unrecognized OpenLineage JSON structure in {path}")

    nodes = {}
    adj_out = defaultdict(set)
    adj_in = defaultdict(set)
    for event in events:
        if not isinstance(event, dict):
            raise ValueError(f"OpenLineage event must be an object in {path}")
        job = event.get("job") if isinstance(event.get("job"), dict) else {}
        job_name = job.get("name")
        job_ns = job.get("namespace")
        if not job_name:
            continue
        job_id = f"job:{job_ns or ''}:{job_name}"
        nodes[job_id] = {"name": job_name, "type": "job", "namespace": job_ns}
        for ds in event.get("inputs") or []:
            if isinstance(ds, dict) and ds.get("name"):
                ds_ns = ds.get("namespace")
                ds_id = f"dataset:{ds_ns or ''}:{ds['name']}"
                nodes[ds_id] = {"name": ds["name"], "type": "dataset", "namespace": ds_ns}
                adj_out[ds_id].add(job_id)
                adj_in[job_id].add(ds_id)
        for ds in event.get("outputs") or []:
            if isinstance(ds, dict) and ds.get("name"):
                ds_ns = ds.get("namespace")
                ds_id = f"dataset:{ds_ns or ''}:{ds['name']}"
                nodes[ds_id] = {"name": ds["name"], "type": "dataset", "namespace": ds_ns}
                adj_out[job_id].add(ds_id)
                adj_in[ds_id].add(job_id)

    return _bfs_lineage(nodes, adj_out, adj_in, target, depth, "openlineage_json")


def resolve_lineage(target, *, openlineage_url=None, namespace="default", json_path=None, depth=2, timeout=10):
    """Resolve lineage from Marquez API with optional local OpenLineage JSON fallback."""
    if not openlineage_url and not json_path:
        return None
    if openlineage_url:
        try:
            return fetch_marquez_lineage(openlineage_url, namespace, target, depth=depth, timeout=timeout)
        except (RuntimeError, OSError) as exc:
            if json_path:
                print(f"Marquez lineage lookup failed ({exc}); falling back to {json_path}")
                return load_openlineage_json(json_path, target, depth=depth)
            raise
    return load_openlineage_json(json_path, target, depth=depth)
