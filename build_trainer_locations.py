#!/usr/bin/env python3
"""
Build a map -> object -> script -> TRAINER_* -> party dataset for pokefirered.

Chain:
  data/maps/<Map>/map.json          object_events[].script
  data/maps/*/scripts.inc           label -> trainerbattle_* <TRAINER_ID>
  src/data/trainers.h               TRAINER_ID -> class/name/items/.party = X(sParty_Y)
  src/data/trainer_parties.h        sParty_Y -> mons (lvl, species, iv, item, moves)

Rematches are noted in three ways (see "rematch_source" in the output):
  script_goto  : the trainer's script jumps to a ...Rematch label that uses trainerbattle_rematch*
  vs_seeker    : listed together in the Vs. Seeker rematch table (optional --vs-seeker)
  script       : the script itself uses trainerbattle_rematch*
  name_suffix  : TRAINER_X_2, _3 ... that exist in trainers.h but are never
                 referenced by any map script (so they can only be rematches).
                 Suffixed IDs that ARE referenced by a script (e.g. Rocket
                 Grunt 2..51) are distinct trainers and are NOT treated as rematches.

Usage (from the repo root):
  python build_trainer_locations.py
  python build_trainer_locations.py --root /path/to/pokefirered --out trainer_locations.json
"""
import argparse
import json
import re
from collections import defaultdict
from pathlib import Path

TRAINER_CMD_RE = re.compile(r"^\s*(trainerbattle\w*)\s+(.*)$")
LABEL_RE = re.compile(r"^(\w+)::?\s*(?:@.*)?$")
GOTO_RE = re.compile(r"^\s*(goto\w*|call\w*|vgoto\w*|vcall\w*|case)\s+(.*)$")
LABEL_GOTOS: dict[str, list[str]] = defaultdict(list)  # label -> labels it jumps/calls to

# macro name -> (index of the trainer argument, is_double, is_rematch)
# Argument layout comes from asm/macros/event.inc. For every trainerbattle_*
# macro except the raw `trainerbattle` (which takes `type` first) the trainer
# is argument 0.
MACRO_INFO = {
    "trainerbattle_single": (0, False, False),
    "trainerbattle_double": (0, True, False),
    "trainerbattle_rematch": (0, False, True),
    "trainerbattle_rematch_double": (0, True, True),
    "trainerbattle_no_intro": (0, False, False),
    "trainerbattle_earlyrival": (0, False, False),
    "trainerbattle": (1, None, None),  # raw form: type, trainer, ...
}


# --------------------------------------------------------------------------
# Parsers
# --------------------------------------------------------------------------
def split_args(arg_text: str) -> list[str]:
    arg_text = arg_text.split("@", 1)[0]
    return [a.strip() for a in arg_text.split(",") if a.strip()]


def parse_scripts_inc(path: Path) -> dict[str, list[dict]]:
    """label -> list of trainerbattle commands found in that label's block."""
    labels: dict[str, list[dict]] = {}
    current = None
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.rstrip()
        m = LABEL_RE.match(line)
        if m:
            current = m.group(1)
            labels.setdefault(current, [])
            continue
        if current is None:
            continue
        g = GOTO_RE.match(line)
        if g:
            targets = [a for a in split_args(g.group(2)) if re.fullmatch(r"[A-Za-z_]\w*_\w+", a) and not a.isupper()]
            LABEL_GOTOS[current].extend(targets)
        m = TRAINER_CMD_RE.match(line)
        if not m:
            continue
        cmd, rest = m.group(1), split_args(m.group(2))
        info = MACRO_INFO.get(cmd)
        if info is None:
            labels[current].append({"command": cmd, "trainer": None, "unknown_macro": True})
            continue
        idx, is_double, is_rematch = info
        if len(rest) <= idx:
            continue
        battle_type = rest[0] if cmd == "trainerbattle" else None
        if cmd == "trainerbattle":
            is_double = "DOUBLE" in battle_type
            is_rematch = "REMATCH" in battle_type
        labels[current].append({
            "command": cmd,
            "trainer": rest[idx],
            "double": bool(is_double),
            "rematch_command": bool(is_rematch),
        })
    return labels


def parse_trainers(path: Path) -> dict[str, dict]:
    text = path.read_text(encoding="utf-8", errors="replace")
    out = {}
    for tid, body in re.findall(r"\[(TRAINER_\w+)\]\s*=\s*\{(.*?)\n\s*\},", text, re.S):
        def field(name):
            m = re.search(rf"\.{name}\s*=\s*(.+?),\s*$", body, re.M)
            return m.group(1).strip() if m else None
        name = re.search(r'\.trainerName\s*=\s*_\("([^"]*)"\)', body)
        party = re.search(r"\.party\s*=\s*(\w+)\((\w+)\)", body)
        items = re.search(r"\.items\s*=\s*\{([^}]*)\}", body)
        out[tid] = {
            "name": name.group(1) if name else "",
            "class": field("trainerClass"),
            "double_battle": (field("doubleBattle") == "TRUE"),
            "ai_flags": [f.strip() for f in (field("aiFlags") or "").split("|") if f.strip()],
            "items": [i.strip() for i in items.group(1).split(",") if i.strip()] if items else [],
            "party_kind": party.group(1) if party else None,
            "party_symbol": party.group(2) if party else None,
        }
    return out


def parse_parties(path: Path) -> dict[str, list[dict]]:
    text = path.read_text(encoding="utf-8", errors="replace")
    parties = {}
    # Split on each declaration so single-line parties ({DUMMY_TRAINER_MON};)
    # can't swallow the party that follows them.
    decl = re.compile(r"static const struct TrainerMon\w+\s+(sParty_\w+)\[\]\s*=\s*")
    ms = list(decl.finditer(text))
    chunks = []
    for i, m in enumerate(ms):
        end = ms[i + 1].start() if i + 1 < len(ms) else len(text)
        chunks.append((m.group(1), text[m.end():end]))
    for sym, body in chunks:
        mons = []
        # Each mon is one {...} block; moves = {...} is nested, so match lazily
        # up to a line that is just "}," at the entry's own indent.
        for mon_body in re.findall(r"\{\s*\n(.*?)\n\s*\},?", body, re.S):
            def f(name):
                m = re.search(rf"\.{name}\s*=\s*([^,\n]+)", mon_body)
                return m.group(1).strip() if m else None
            moves = re.search(r"\.moves\s*=\s*\{([^}]*)\}", mon_body)
            mon = {"species": f("species"), "level": int(f("lvl")) if f("lvl") else None, "iv": f("iv")}
            if f("heldItem"):
                mon["held_item"] = f("heldItem")
            if moves:
                mon["moves"] = [m.strip() for m in moves.group(1).split(",") if m.strip()]
            mons.append(mon)
        # Single-line DUMMY_TRAINER_MON style parties
        if not mons:
            mons = [{"species": s, "level": None} for s in re.findall(r"\.species\s*=\s*(\w+)", body)]
        parties[sym] = mons
    return parties


def parse_vs_seeker(path: Path) -> list[list[str]]:
    """Groups of TRAINER_* ids that appear together on one table line/entry.
    Generic on purpose: any statement containing 2+ TRAINER_ ids is a group."""
    groups = []
    text = path.read_text(encoding="utf-8", errors="replace")
    for stmt in re.findall(r"[{(][^{}()]*[})]|^[^\n]*$", text, re.M):
        ids = re.findall(r"\bTRAINER_\w+", stmt)
        if len(ids) >= 2 and "TRAINER_NONE" not in ids[:1]:
            groups.append(ids)
    return groups


# --------------------------------------------------------------------------
# Main build
# --------------------------------------------------------------------------
def trainer_objects(map_json: dict) -> list[dict]:
    out = []
    for obj in map_json.get("object_events", []):
        tt = obj.get("trainer_type", "")
        script = obj.get("script", "")
        if tt.startswith("TRAINER_TYPE_") and tt != "TRAINER_TYPE_NONE" and script:
            out.append(obj)
    return out


def build(root: Path, args) -> dict:
    trainers = parse_trainers(root / args.trainers)
    parties = parse_parties(root / args.parties)

    # label index: per-map first, global as fallback (shared scripts)
    per_map: dict[str, dict] = {}
    global_labels: dict[str, tuple[str, list[dict]]] = {}
    for sc in sorted((root / "data/maps").glob("*/scripts.inc")):
        labels = parse_scripts_inc(sc)
        per_map[sc.parent.name] = labels
        for lbl, cmds in labels.items():
            global_labels.setdefault(lbl, (sc.parent.name, cmds))
    extra_files = [root / e for e in args.extra_scripts]
    if args.scan_data_scripts:
        extra_files += sorted((root / "data/scripts").glob("*.inc"))
    for p in extra_files:
        if p.exists():
            for lbl, cmds in parse_scripts_inc(p).items():
                global_labels.setdefault(lbl, (p.name, cmds))

    # every trainer id referenced by some script
    referenced = {c["trainer"] for _, (m, cmds) in global_labels.items() for c in cmds if c.get("trainer")}

    # rematch groups from vs seeker table (optional)
    vs_groups = []
    vs_path = root / args.vs_seeker if args.vs_seeker else None
    if vs_path and vs_path.exists():
        vs_groups = parse_vs_seeker(vs_path)
    vs_lookup = {}
    for g in vs_groups:
        for tid in g:
            vs_lookup.setdefault(tid, g)

    suffix_re = re.compile(r"^(TRAINER_\w+?)_(\d+)$")
    suffix_children = defaultdict(list)
    for tid in trainers:
        m = suffix_re.match(tid)
        if m and tid not in referenced and m.group(1) in trainers:
            suffix_children[m.group(1)].append(tid)

    def label_cmds(label):
        e = global_labels.get(label)
        return e[1] if e else None

    def rematch_ids_from_script(label, depth=0, seen=None):
        """Trainer IDs used by trainerbattle_rematch* in labels reachable from `label`."""
        seen = seen if seen is not None else set()
        found = []
        for tgt in LABEL_GOTOS.get(label, []):
            if tgt in seen:
                continue
            seen.add(tgt)
            for c in label_cmds(tgt) or []:
                if c.get("rematch_command") and c.get("trainer"):
                    found.append(c["trainer"])
            if depth < 2:
                found += rematch_ids_from_script(tgt, depth + 1, seen)
        return list(dict.fromkeys(found))

    def battle_cmds(label, depth=0, seen=None):
        """Non-rematch trainerbattle commands in `label`; if it has none, follow
        goto/call targets (up to 3 deep) - covers rival/leader scripts that jump
        to shared labels or branch on the starter."""
        seen = seen if seen is not None else {label}
        own = [c for c in (label_cmds(label) or []) if c.get("trainer") and not c.get("rematch_command")]
        if own or depth >= 3:
            return own
        found = []
        for tgt in LABEL_GOTOS.get(label, []):
            if tgt in seen:
                continue
            seen.add(tgt)
            found += battle_cmds(tgt, depth + 1, seen)
        return found

    def party_for(tid):
        t = trainers.get(tid)
        return parties.get(t["party_symbol"]) if t else None

    def trainer_summary(tid, cmd):
        t = trainers.get(tid) or {}
        return {"trainer_id": tid, "battle_command": cmd["command"], "trainer_name": t.get("name"),
                "trainer_class": t.get("class"), "party_symbol": t.get("party_symbol"), "party": party_for(tid)}

    records, warnings = [], []
    map_info: dict[str, dict] = {}
    for mj in sorted((root / "data/maps").glob("*/map.json")):
        folder = mj.parent.name
        data = json.loads(mj.read_text(encoding="utf-8", errors="replace"))
        map_info[folder] = {"map_id": data.get("id"), "map_name": data.get("name"),
                            "region_map_section": data.get("region_map_section")}
        triggers = []
        for obj in data.get("object_events", []):
            if not obj.get("script"):
                continue
            tt = obj.get("trainer_type", "")
            sight = tt.startswith("TRAINER_TYPE_") and tt != "TRAINER_TYPE_NONE"
            triggers.append((obj, "object_sight" if sight else "object_talk"))
        for ev in data.get("coord_events", []):
            if ev.get("script"):
                triggers.append((ev, "coord_event"))

        for obj, trigger in triggers:
            script = obj["script"]
            cmds = battle_cmds(script)
            if trigger != "object_sight" and not cmds:
                continue  # signs, cut trees, NPCs, cutscene tiles: not a trainer battle
            rec = {
                "map_folder": folder, "map_id": data.get("id"), "map_name": data.get("name"),
                "region_map_section": data.get("region_map_section"),
                "trigger": trigger,
                "x": obj.get("x"), "y": obj.get("y"),
                "graphics_id": obj.get("graphics_id"),
                "trainer_type": obj.get("trainer_type"),
                "sight_range": obj.get("trainer_sight_or_berry_tree_id") if trigger == "object_sight" else None,
                "script": script, "issues": [],
            }
            entry = global_labels.get(script)
            if entry is None:
                rec["issues"].append("script label not found")
            else:
                if entry[0] != folder:
                    rec["script_file"] = entry[0]  # shared file such as trainers.inc (normal)
                if not cmds:
                    rec["issues"].append("script has no trainerbattle command")
            if cmds:
                c = cmds[0]
                if c.get("unknown_macro"):
                    rec["issues"].append(f"unrecognized macro {c['command']}")
                else:
                    tid = c["trainer"]
                    rec["battle_command"] = c["command"]
                    rec["trainer_id"] = tid
                    t = trainers.get(tid)
                    if t is None:
                        rec["issues"].append(f"{tid} not in trainers file")
                    else:
                        rec.update({
                            "trainer_name": t["name"], "trainer_class": t["class"],
                            "double_battle": t["double_battle"] or c["double"],
                            "items": t["items"], "ai_flags": t["ai_flags"],
                            "party_symbol": t["party_symbol"], "party": party_for(tid),
                        })
                        if rec["party"] is None:
                            rec["issues"].append(f"party {t['party_symbol']} not found")
                    # other trainers reachable from the same script (rival starter
                    # branches, Elite Four first/second fights, ...)
                    others, seen_ids = [], {tid}
                    for oc in cmds[1:]:
                        if oc.get("trainer") and oc["trainer"] not in seen_ids:
                            seen_ids.add(oc["trainer"])
                            others.append(trainer_summary(oc["trainer"], oc))
                    if others:
                        rec["variants"] = others

                    # rematches
                    script_rm = rematch_ids_from_script(script)
                    rec["has_rematch_script"] = bool(script_rm) or c["rematch_command"]
                    rm, src = [], None
                    explicit = [r for r in script_rm if r != tid]
                    if explicit:
                        rm, src = explicit, "script_goto"
                    elif tid in vs_lookup:
                        rm = [x for x in dict.fromkeys(vs_lookup[tid]) if x not in (tid, "TRAINER_NONE")]
                        src = "vs_seeker" if rm else None
                    if not rm and suffix_children.get(tid) and rec["has_rematch_script"]:
                        rm, src = suffix_children[tid], "name_suffix"
                    if rm:
                        rec["rematch_source"] = src
                        rec["rematches"] = [
                            {"trainer_id": r, "party_symbol": trainers[r]["party_symbol"] if r in trainers else None,
                             "party": party_for(r)} for r in rm
                        ]
            records.append(rec)
            for i in rec["issues"]:
                warnings.append(f"{folder}/{script}: {i}")

    # Battle scripts that no object / coord event reaches (scene triggers, Champion
    # fights, shared scripts...). Placed on the map whose scripts.inc defines them.
    placed = {r.get("trainer_id") for r in records}
    for r in records:
        placed.update(v["trainer_id"] for v in r.get("variants", []))
    for lbl, (src, cmds) in global_labels.items():
        for c in cmds:
            tid = c.get("trainer")
            if not tid or c.get("rematch_command") or tid in placed or tid not in trainers:
                continue
            placed.add(tid)
            t = trainers[tid]
            folder = src if src in map_info else None
            rec = {
                "map_folder": folder, **map_info.get(folder, {}),
                "trigger": "script_only", "x": None, "y": None,
                "graphics_id": None, "trainer_type": None, "sight_range": None,
                "script": lbl, "battle_command": c["command"], "trainer_id": tid,
                "trainer_name": t["name"], "trainer_class": t["class"],
                "double_battle": t["double_battle"] or c["double"],
                "items": t["items"], "ai_flags": t["ai_flags"],
                "party_symbol": t["party_symbol"], "party": party_for(tid),
                "note": ("not reached from an object or coord event; placed on the map that defines the script"
                         if folder else f"defined in shared file {src}; map unknown"),
                "issues": [],
            }
            if folder is None:
                rec["script_file"] = src
            if rec["party"] is None:
                rec["issues"].append(f"party {t['party_symbol']} not found")
            records.append(rec)
            for i in rec["issues"]:
                warnings.append(f"{folder or src}/{lbl}: {i}")

    # trainers never reached from any map object (rematch-only, gym-only etc.)
    used = {r.get("trainer_id") for r in records}
    for r in records:
        for rm in r.get("rematches", []):
            used.add(rm["trainer_id"])
        for v in r.get("variants", []):
            used.add(v["trainer_id"])
    unplaced = sorted(t for t in trainers if t not in used and trainers[t]["name"])
    detail = []
    placeholders = []
    for tid in unplaced:
        t = trainers[tid]
        party = party_for(tid)
        if party:
            detail.append({"trainer_id": tid, "trainer_name": t["name"], "trainer_class": t["class"],
                           "party_symbol": t["party_symbol"], "party": party})
        else:
            placeholders.append(tid)  # empty/dummy party: Ruby/Sapphire leftovers, player placeholders
    return {"encounters": records, "warnings": warnings, "unplaced_trainers": unplaced,
            "unused_with_real_party": detail, "unused_placeholder_party": placeholders}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".", type=Path)
    ap.add_argument("--trainers", default="src/data/trainers.h")
    ap.add_argument("--parties", default="src/data/trainer_parties.h")
    ap.add_argument("--vs-seeker", default="src/vs_seeker.c",
                    help="file containing the Vs. Seeker rematch table (skipped if missing)")
    ap.add_argument("--extra-scripts", nargs="*", default=[],
                    help="extra .inc files holding shared trainer scripts, e.g. data/scripts/trainer_battle.inc")
    ap.add_argument("--no-scan-data-scripts", dest="scan_data_scripts", action="store_false",
                    help="don't scan data/scripts/*.inc for shared trainer scripts (scanned by default)")
    ap.add_argument("--out", default="trainer_locations.json", type=Path)
    args = ap.parse_args()

    result = build(args.root, args)
    args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    enc = result["encounters"]
    ok = sum(1 for e in enc if e.get("trainer_id") and e.get("party"))
    rm = sum(1 for e in enc if e.get("rematches"))
    print(f"{len(enc)} trainer objects, {ok} fully resolved to a party, {rm} with rematches")
    print(f"{sum(1 for e in enc if e.get('trigger') == 'script_only')} script-only (no object/tile trigger found)")
    print(f"{len(result['warnings'])} warnings, {len(result['unplaced_trainers'])} trainers not on any map "
          f"({len(result['unused_with_real_party'])} with a real party, {len(result['unused_placeholder_party'])} placeholders)")
    from collections import Counter
    kinds = Counter(re.sub(r"^.*?: ", "", w) for w in result["warnings"])
    for k, n in kinds.most_common(10):
        print(f"  {n:4d}  {k}")
    by_map = Counter(w.split("/")[0] for w in result["warnings"])
    if by_map:
        print("  maps with warnings:", ", ".join(f"{m}({n})" for m, n in by_map.most_common(8)))
    print("  full list is in the 'warnings' key of", args.out)


if __name__ == "__main__":
    main()
