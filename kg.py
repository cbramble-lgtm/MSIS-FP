"""Knowledge graph views. The graph links orders, dealers, models, options, parts, suppliers,
stations and past build issues. In production this is the SAP HANA Cloud knowledge graph engine
fed from SAP master data and quality records. Here the same links are read from SQLite and
laid out as a simple column diagram (SVG) so a planner can see why the AI decided something.
"""
import clock

COL_W = 250
ROW_H = 50
NODE_W = 200
NODE_H = 36


def _layout(columns, col_w=COL_W, node_w=NODE_W):
    """columns: list of lists of node dicts. Adds x, y to each node. Returns (nodes, width, height)."""
    nodes = []
    tallest = max(len(c) for c in columns) if columns else 1
    height = max(tallest * ROW_H + 30, 200)
    for ci, col in enumerate(columns):
        top = (height - len(col) * ROW_H) / 2 + (ROW_H - NODE_H) / 2
        for ri, n in enumerate(col):
            n["x"] = 20 + ci * col_w
            n["y"] = top + ri * ROW_H
            nodes.append(n)
    return nodes, 20 + len(columns) * col_w - (col_w - node_w) + 20, height


def _edges(nodes, pairs, node_w=NODE_W):
    by_id = {n["id"]: n for n in nodes}
    out = []
    for a, b, label, kind in pairs:
        if a in by_id and b in by_id:
            na, nb = by_id[a], by_id[b]
            out.append({"x1": na["x"] + node_w, "y1": na["y"] + NODE_H / 2, "x2": nb["x"], "y2": nb["y"] + NODE_H / 2,
                        "label": label, "kind": kind})
    return out


def order_graph(world, order, info=None):
    """The neighborhood of one order: what the AI read before giving it a seat."""
    model = world.models[order["model_code"]]
    dealer = world.dealers[order["dealer_id"]]
    parts = world.truck_parts(order)
    mins = world.truck_minutes(order)
    takt = world.lines[model["line_id"]]["takt_min"]
    part_status = {p["part_id"]: p["status"] for p in (info or {}).get("parts", [])}
    issues = [i for i in world.issues if i["model_code"] == order["model_code"]]

    col0 = [{"id": "dealer", "type": "dealer", "label": dealer["name"][:28], "sub": dealer["region"] + " · " + dealer["brand"]},
            {"id": "order", "type": "order", "label": "SO " + order["order_no"], "sub": "due " + clock.nice(order["due_date"])}]
    if info and info.get("day"):
        col0.append({"id": "seat", "type": "seat", "label": f"Seat {info['line_id']} {clock.nice(info['day'])}",
                     "sub": "slot " + "ABCDEF"[info["slot"] - 1] + (" · frozen" if info["frozen"] else "")})
    col1 = [{"id": "model", "type": "model", "label": model["name"], "sub": model["brand"] + (" · hard build" if model["hard"] else "")}]
    for o in world.truck_options(order):
        col1.append({"id": "opt_" + o, "type": "option", "label": world.options[o]["name"],
                     "sub": f"+{world.options[o]['extra_minutes']} min at {world.station_names[world.options[o]['station_id']]}"})
    col2 = [{"id": "part_" + p, "type": "part", "status": part_status.get(p, "ok"),
             "label": world.parts[p]["name"][:28], "sub": f"{p} · on hand {world.parts[p]['on_hand']}"} for p in sorted(parts)]
    col2 += [{"id": "st_" + s, "type": "station", "status": "over" if mins.get(s, 0) > takt else "ok",
              "label": world.station_names[s], "sub": f"{mins.get(s, 0)} min (takt {takt})"} for s in world.station_names]
    sup_ids = sorted({world.parts[p]["supplier_id"] for p in parts})
    col3 = [{"id": "sup_" + s, "type": "supplier", "label": world.suppliers[s]["name"], "sub": world.suppliers[s]["location"]}
            for s in sup_ids]
    col3 += [{"id": "iss_" + i["code"], "type": "issue", "label": i["code"], "sub": i["title"][:30]} for i in issues]

    nodes, width, height = _layout([col0, col1, col2, col3])
    pairs = [("dealer", "model", "ordered", "plain"), ("order", "model", "is a", "plain"),
             ("seat", "model", "builds", "plain")]
    for o in world.truck_options(order):
        pairs.append(("order", "opt_" + o, "with", "plain"))
    for p in parts:
        src = "model" if p in world.models[order["model_code"]]["parts"] else next(
            ("opt_" + o for o in world.truck_options(order) if p in world.options[o]["parts"]), "model")
        pairs.append((src, "part_" + p, "needs", "plain"))
        pairs.append(("part_" + p, "sup_" + world.parts[p]["supplier_id"], "supplied by", "plain"))
    for s in world.station_names:
        pairs.append(("model", "st_" + s, "", "faint"))
    for i in issues:
        pairs.append(("st_" + i["station_id"], "iss_" + i["code"], "past issue", "issue"))
    return {"nodes": nodes, "edges": _edges(nodes, pairs), "width": width, "height": height,
            "node_w": NODE_W, "node_h": NODE_H}


def model_graph(world, model_code, order_count=0):
    """The neighborhood of one truck model: the rules the AI follows for it."""
    model = world.models[model_code]
    takt = world.lines[model["line_id"]]["takt_min"]
    col0 = [{"id": "line", "type": "seat", "label": world.lines[model["line_id"]]["name"][:28], "sub": f"takt {takt} min"},
            {"id": "model", "type": "model", "label": model["name"], "sub": f"{order_count} open orders"}]
    col1 = [{"id": "st_" + s, "type": "station", "status": "over" if model["minutes"][s] > takt else "ok",
             "label": world.station_names[s], "sub": f"{model['minutes'][s]} min"} for s in world.station_names]
    col2 = [{"id": "part_" + p, "type": "part", "label": world.parts[p]["name"][:28], "sub": p} for p in sorted(model["parts"])]
    issues = [i for i in world.issues if i["model_code"] == model_code or i["prev_model"] == model_code]
    col3 = [{"id": "sup_" + s, "type": "supplier", "label": world.suppliers[s]["name"], "sub": world.suppliers[s]["location"]}
            for s in sorted({world.parts[p]["supplier_id"] for p in model["parts"]})]
    col3 += [{"id": "iss_" + i["code"], "type": "issue", "label": i["code"], "sub": i["title"][:30]} for i in issues]
    nodes, width, height = _layout([col0, col1, col2, col3])
    pairs = [("line", "model", "builds", "plain")]
    pairs += [("model", "st_" + s, "", "faint") for s in world.station_names]
    pairs += [("model", "part_" + p, "needs", "plain") for p in model["parts"]]
    pairs += [("part_" + p, "sup_" + world.parts[p]["supplier_id"], "", "plain") for p in model["parts"]]
    pairs += [("st_" + i["station_id"], "iss_" + i["code"], "past issue", "issue") for i in issues]
    return {"nodes": nodes, "edges": _edges(nodes, pairs), "width": width, "height": height,
            "node_w": NODE_W, "node_h": NODE_H}


def shortage_trace(world, result, part_id):
    """Multi-hop trace for a part shortage: supplier -> shipments -> part -> models -> seated orders -> dealers.
    Returns the graph plus the affected seats, so the page can list them and offer recovery options."""
    part = world.parts[part_id]
    sup = world.suppliers[part["supplier_id"]]
    ships = [s for s in world.shipments if s["part_id"] == part_id]
    owners = [m for m in world.models.values() if part_id in m["parts"]]
    owners += [o for o in world.options.values() if part_id in o["parts"]]
    hit = [i for i in result.values() if i["order"] and any(p["part_id"] == part_id and p["status"] != "ok"
                                                             for p in i["parts"])]
    hit.sort(key=lambda i: (i["status"] != "red", i["day"], i["line_id"], i["slot"]))
    red = [i for i in hit if i["status"] == "red"]
    shown = red[:7] if red else hit[:7]
    extra = len(hit) - len(shown)

    col0 = [{"id": "sup", "type": "supplier", "label": sup["name"], "sub": sup["location"]}]
    col1 = [{"id": f"asn{s['shipment_id']}", "type": "part", "status": "short" if s["arrival_date"] != s["planned_arrival"] else "ok",
             "label": f"{s['asn']} · {s['qty']} units",
             "sub": (f"{s['planned_arrival']} now {s['arrival_date']}" if s["arrival_date"] != s["planned_arrival"]
                     else f"arrives {s['arrival_date']}")} for s in ships]
    col2 = [{"id": "part", "type": "order", "label": part["name"][:26], "sub": f"{part_id} · on hand {part['on_hand']}"}]
    col3 = [{"id": "own_" + (o.get("model_code") or o.get("option_code")), "type": "model" if "model_code" in o else "option",
             "label": o["name"][:26], "sub": "model" if "model_code" in o else "option"} for o in owners]
    col4 = [{"id": f"o{i['order']['order_id']}", "type": "seat", "status": "short" if i["status"] == "red" else "risk",
             "label": f"SO {i['order']['order_no']} · {i['order']['model_code']}",
             "sub": f"{i['line_id']} {clock.nice(i['day'])}{' · frozen' if i['frozen'] else ''}"} for i in shown]
    if extra > 0:
        col4.append({"id": "more", "type": "seat", "label": f"+{extra} more seats", "sub": "at risk or short"})
    dealer_ids = []
    for i in shown:
        if i["order"]["dealer_id"] not in dealer_ids:
            dealer_ids.append(i["order"]["dealer_id"])
    col5 = [{"id": f"d{x}", "type": "dealer", "label": world.dealers[x]["name"][:26], "sub": world.dealers[x]["region"]}
            for x in dealer_ids[:7]]
    cw, nw = 222, 192
    nodes, width, height = _layout([col0, col1, col2, col3, col4, col5], cw, nw)
    pairs = [("sup", f"asn{s['shipment_id']}", "", "plain") for s in ships]
    pairs += [(f"asn{s['shipment_id']}", "part", "", "issue" if s["arrival_date"] != s["planned_arrival"] else "plain") for s in ships]
    pairs += [("part", "own_" + (o.get("model_code") or o.get("option_code")), "", "plain") for o in owners]
    for i in shown:
        owner = "own_" + i["order"]["model_code"]
        if part_id not in world.models[i["order"]["model_code"]]["parts"]:
            owner = "own_" + next((o for o in world.truck_options(i["order"]) if part_id in world.options[o]["parts"]), "")
        pairs.append((owner, f"o{i['order']['order_id']}", "", "issue" if i["status"] == "red" else "plain"))
        pairs.append((f"o{i['order']['order_id']}", f"d{i['order']['dealer_id']}", "", "plain"))
    graph = {"nodes": nodes, "edges": _edges(nodes, pairs, nw), "width": width, "height": height,
             "node_w": nw, "node_h": NODE_H}
    return graph, hit, red
