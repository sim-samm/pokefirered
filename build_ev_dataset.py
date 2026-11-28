#!/usr/bin/env python3
"""Build ev_training_dataset.json for pokefirered EV training.

Inputs (all looked up in --input-dir):
  species_info.json, wild_encounters.json, trainer_locations.json, vs_seeker.c
Optional:
  --maps-dir DIR     the repo's data/maps folder.  Every DIR/*/map.json is read
                     for "id" and "region_map_section", which becomes the
                     authoritative map -> area mapping.  Without it, wild-only
                     maps get a guessed area (see meta.maps_with_guessed_area).

Output: one JSON file, one array per table (normalized, ids kept verbatim from
the decomp so everything joins on them).  Run: python3 build_ev_dataset.py
"""
import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

STATS = [("hp", "HP"), ("atk", "Attack"), ("def", "Defense"),
         ("spa", "SpAttack"), ("spd", "SpDefense"), ("spe", "Speed")]

NAME_OVERRIDES = {
    "SPECIES_NIDORAN_F": "Nidoran\u2640", "SPECIES_NIDORAN_M": "Nidoran\u2642",
    "SPECIES_MR_MIME": "Mr. Mime", "SPECIES_FARFETCHD": "Farfetch'd",
    "SPECIES_HO_OH": "Ho-Oh", "SPECIES_PORYGON2": "Porygon2",
}

GATE_LABELS = {
    "FLAG_GOT_VS_SEEKER": "Vs. Seeker obtained",
    "FLAG_WORLD_MAP_CELADON_CITY": "Celadon City reached",
    "FLAG_WORLD_MAP_FUCHSIA_CITY": "Fuchsia City reached",
    "FLAG_SYS_GAME_CLEAR": "Game cleared",
    "FLAG_SYS_CAN_LINK_WITH_RS": "Can link with Ruby/Sapphire",
}

ELITE_FOUR = ["TRAINER_ELITE_FOUR_LORELEI", "TRAINER_ELITE_FOUR_BRUNO",
              "TRAINER_ELITE_FOUR_AGATHA", "TRAINER_ELITE_FOUR_LANCE"]
CHAMPION_RIVAL_STARTERS = ["SQUIRTLE", "BULBASAUR", "CHARMANDER"]
# The rival picks the starter that beats yours.
PLAYER_STARTER_FOR_RIVAL = {"SQUIRTLE": "CHARMANDER", "BULBASAUR": "SQUIRTLE",
                            "CHARMANDER": "BULBASAUR"}
RIVAL_FINAL_FORM = {"SQUIRTLE": "SPECIES_BLASTOISE", "BULBASAUR": "SPECIES_VENUSAUR",
                    "CHARMANDER": "SPECIES_CHARIZARD"}

# wild method -> (JSON block, field type, group name or None)
WILD_METHODS = [
    ("grass", "land_mons", "land_mons", None),
    ("surf", "water_mons", "water_mons", None),
    ("old_rod", "fishing_mons", "fishing_mons", "old_rod"),
    ("good_rod", "fishing_mons", "fishing_mons", "good_rod"),
    ("super_rod", "fishing_mons", "fishing_mons", "super_rod"),
]  # rock_smash_mons intentionally absent

SOURCE_FILES = ["species_info.json", "wild_encounters.json",
                "trainer_locations.json", "vs_seeker.c"]


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def num(x):
    """Whole floats become ints so the JSON stays tidy."""
    return int(x) if float(x).is_integer() else round(x, 4)


# ---------------------------------------------------------------- species
def species_name(sid):
    if sid in NAME_OVERRIDES:
        return NAME_OVERRIDES[sid]
    return " ".join(w.capitalize() for w in sid[len("SPECIES_"):].split("_"))


def build_species(raw):
    out, skipped = [], []
    for sid, v in raw.items():
        if not v or sid.startswith("SPECIES_OLD_UNOWN_"):
            skipped.append(sid)  # SPECIES_NONE and the unused "?" placeholders
            continue
        t1, t2 = v["types"]
        row = {"species_id": sid, "name": species_name(sid),
               "type1": t1, "type2": None if t2 == t1 else t2}
        for short, src in STATS:
            row["base_" + short] = v["base" + src]
        for short, src in STATS:
            row["ev_" + short] = v["evYield_" + src]
        out.append(row)
    return out, skipped


# ---------------------------------------------------------------- areas
FLOOR_LIKE = re.compile(r"^(B?\d+F|ROOM\d+|ENTRANCE)(_STAIRS)?$")


def tidy_area_name(area_id):
    words = []
    for tok in area_id[len("MAPSEC_"):].split("_"):
        m = re.fullmatch(r"ROUTE(\d+)", tok)
        if m:
            words.append("Route " + m.group(1))
        elif tok == "MT":
            words.append("Mt.")
        else:
            words.append(tok.capitalize())
    return " ".join(words)


def derive_area(map_id):
    base = map_id[len("MAP_"):]
    prev = None
    while prev != base:
        prev = base
        for pat in (r"_STAIRS$", r"_B?\d+F$", r"_ROOM\d+$", r"_[A-Z]+_CHAMBER$"):
            base = re.sub(pat, "", base)
    return "MAPSEC_" + base


def load_map_areas(maps_dir):
    """map_id -> region_map_section from every data/maps/*/map.json."""
    out = {}
    for p in sorted(Path(maps_dir).glob("*/map.json")):
        data = load_json(p)
        if data.get("id") and data.get("region_map_section"):
            out[data["id"]] = data["region_map_section"]
    if not out:
        sys.exit(f"--maps-dir {maps_dir}: no */map.json with region_map_section found")
    return out


def resolve_area(map_id, known, from_maps):
    """Return (area_id, how).  known = map_id -> MAPSEC from trainer data."""
    if map_id in from_maps:
        return from_maps[map_id], "map_json"
    if map_id in known:
        return known[map_id], "trainer_data"
    toks = map_id.split("_")
    for n in range(len(toks) - 1, 2, -1):
        prefix = "_".join(toks[:n]) + "_"
        areas = {a for m, a in known.items() if m.startswith(prefix)}
        if len(areas) > 1:
            break
        if len(areas) == 1:
            # Trust siblings only for a specific prefix (e.g. LOST_CAVE) or a
            # floor/room suffix; a short prefix like MAP_THREE_ISLAND_ is too broad.
            if n >= 4 or FLOOR_LIKE.match("_".join(toks[n:])):
                return areas.pop(), "sibling_maps"
            break
    return derive_area(map_id), "derived_from_map_id"


# ---------------------------------------------------------------- wild
def build_wild(wild_json, excluded):
    fields = {f["type"]: f for f in wild_json["fields"]}
    entries = wild_json["encounters"]
    by_key = defaultdict(list)
    for e in entries:
        version = e["base_label"].rsplit("_", 1)[-1]
        by_key[(e["map"], version)].append(e)

    methods, slots = [], []
    for (map_id, version), group in sorted(by_key.items()):
        if "SAFARI_ZONE" in map_id:
            excluded["safari_zone_maps"].add(map_id)
            continue
        # Maps with several tables (Altering Cave): keep the default one only,
        # i.e. the label without a numeric variant suffix.
        if len(group) > 1:
            default = [g for g in group
                       if not re.search(r"_\d+_(FireRed|LeafGreen)$", g["base_label"])]
            assert len(default) == 1, (map_id, version)
            for g in group:
                if g is not default[0]:
                    excluded["alternate_wild_tables"].append(g["base_label"])
            group = default
        e = group[0]
        for method, block, ftype, grp in WILD_METHODS:
            if block not in e:
                continue
            blk, fld = e[block], fields[ftype]
            idxs = (fld["groups"][grp] if grp else range(len(fld["encounter_rates"])))
            idxs = list(idxs)
            assert len(blk["mons"]) == len(fld["encounter_rates"]), (map_id, block)
            total = sum(fld["encounter_rates"][i] for i in idxs)
            methods.append({"version": version, "map_id": map_id, "method": method,
                            "encounter_rate": blk.get("encounter_rate")})
            for i in idxs:
                mon = blk["mons"][i]
                slots.append({
                    "version": version, "map_id": map_id, "method": method,
                    "slot": i, "species": mon["species"],
                    "min_level": mon["min_level"], "max_level": mon["max_level"],
                    "probability_pct": num(fld["encounter_rates"][i] * 100 / total)})
    return methods, slots


# ---------------------------------------------------------------- vs_seeker.c
def parse_rematch_table(text):
    start = text.index("sRematches[] = {") + len("sRematches[] = {")
    end = text.index("\n};", start)
    body = re.sub(r"/\*.*?\*/", "", re.sub(r"//[^\n]*", "", text[start:end]), flags=re.S)
    entries = []
    for m in re.finditer(r"\{\s*\{([^{}]*)\}\s*,\s*MAP\(\s*(\w+)\s*\)\s*\}", body):
        toks = [t.strip() for t in m.group(1).split(",") if t.strip()]
        entries.append((toks, m.group(2)))
    return entries


def parse_slot_gates(text):
    gates = {0: None}
    for m in re.finditer(r"case (\d):\s*if \(!FlagGet\((\w+)\)\)", text):
        gates[int(m.group(1))] = m.group(2)
    return gates


# ---------------------------------------------------------------- main build
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input-dir", default=".")
    ap.add_argument("--out", default="ev_training_dataset.json")
    ap.add_argument("--maps-dir", default=None)
    args = ap.parse_args()
    d = Path(args.input_dir)

    species_raw = load_json(d / "species_info.json")
    wild_json = load_json(d / "wild_encounters.json")["wild_encounter_groups"][0]
    trainer_json = load_json(d / "trainer_locations.json")
    seeker_text = (d / "vs_seeker.c").read_text(encoding="utf-8")
    from_maps = load_map_areas(args.maps_dir) if args.maps_dir else {}

    excluded = {"safari_zone_maps": set(), "alternate_wild_tables": [],
                "rock_smash": "excluded as a source (too slow)"}
    notes_missing, map_mismatch = [], []

    species, skipped_species = build_species(species_raw)
    species_ids = {s["species_id"] for s in species}
    yields_ev = {s["species_id"]: any(s["ev_" + k] for k, _ in STATS) for s in species}

    wild_methods, wild_slots = build_wild(wild_json, excluded)

    # ---- trainers
    rows = trainer_json["encounters"]
    by_id = defaultdict(list)
    for r in rows:
        by_id[r["trainer_id"]].append(r)

    def party_of(raw_party):
        return [(m["species"], m["level"]) for m in raw_party]

    party_by_id, conflicts = {}, set()

    def register(tid, raw_party):
        p = party_of(raw_party)
        if tid in party_by_id and party_by_id[tid] != p:
            conflicts.add(tid)
        party_by_id.setdefault(tid, p)

    for r in rows:
        register(r["trainer_id"], r["party"])
        for rm in r.get("rematches", []):
            register(rm["trainer_id"], rm["party"])
        for v in r.get("variants", []):
            register(v["trainer_id"], v["party"])

    known_area = {}
    for r in rows:
        if r.get("region_map_section"):
            prev = known_area.setdefault(r["map_id"], r["region_map_section"])
            assert prev == r["region_map_section"], r["map_id"]

    trainers, locations, parties, members = [], [], [], []
    seen_party_ids = set()

    def add_party(party_id, trainer_id, slot):
        assert party_id not in seen_party_ids, party_id
        assert party_id in party_by_id and party_by_id[party_id], party_id
        seen_party_ids.add(party_id)
        parties.append({"party_id": party_id, "trainer_id": trainer_id, "slot": slot})
        for pos, (sp, lvl) in enumerate(party_by_id[party_id]):
            members.append({"party_id": party_id, "position": pos,
                            "species": sp, "level": lvl})

    def add_trainer(tid, source, rival_starter=None, player_starter=None):
        rs = by_id[tid]
        maps = {r["map_id"] for r in rs}
        assert len(maps) == 1, (tid, maps)
        first = rs[0]
        trainers.append({
            "trainer_id": tid, "name": first["trainer_name"],
            "class": first["trainer_class"], "map_id": first["map_id"],
            "double_battle": any(r["double_battle"] for r in rs),
            "source": source, "rival_starter": rival_starter,
            "player_starter": player_starter})
        seen_xy = []
        for r in rs:
            xy = (r["x"], r["y"])
            if xy not in seen_xy:
                seen_xy.append(xy)
        for x, y in seen_xy:
            locations.append({"trainer_id": tid, "x": x, "y": y})

    # Vs. Seeker trainers: every entry in sRematches
    table = parse_rematch_table(seeker_text)
    gates = parse_slot_gates(seeker_text)
    assert table and len(gates) == 6, (len(table), gates)
    n_same, n_upgrade = 0, 0
    for toks, seeker_map in table:
        base = toks[0]
        if base not in by_id:
            notes_missing.append(base)
            continue
        add_trainer(base, "vs_seeker")
        trainer_map_check(by_id, base, seeker_map, map_mismatch)
        add_party(base, base, 0)  # slot 0 = original party, always available
        upgrades = 0
        for slot, tok in enumerate(toks[1:], start=1):
            if tok == "SKIP" or tok == base:
                continue
            if tok not in party_by_id:
                notes_missing.append(tok)
                continue
            add_party(tok, base, slot)
            upgrades += 1
        n_upgrade += bool(upgrades)
        n_same += not upgrades

    # Cross-check: trainer_locations.json flags exactly the Vs. Seeker trainers.
    table_ids = {toks[0] for toks, _ in table}
    flag_mismatch = sorted(
        {r["trainer_id"] for r in rows if r.get("has_rematch_script")} ^
        {r["trainer_id"] for r in rows if r["trainer_id"] in table_ids})

    # League: Elite Four (_2 rematch parties) then Champion (REMATCH_*, per starter)
    league_run = []
    for order, tid in enumerate(ELITE_FOUR, start=1):
        add_trainer(tid, "league")
        add_party(tid + "_2", tid, None)
        league_run.append({"order": order, "trainer_id": tid})
    for rs in CHAMPION_RIVAL_STARTERS:
        tid = "TRAINER_CHAMPION_REMATCH_" + rs
        add_trainer(tid, "league", rs, PLAYER_STARTER_FOR_RIVAL[rs])
        add_party(tid, tid, None)
        assert any(sp == RIVAL_FINAL_FORM[rs] for sp, _ in party_by_id[tid]), tid
        league_run.append({"order": 5, "trainer_id": tid})

    # ---- areas / maps, then the area-level EV filter
    area_conflicts = [f"{m}: map.json {from_maps[m]} vs trainer data {a}"
                      for m, a in sorted(known_area.items())
                      if m in from_maps and from_maps[m] != a]
    map_ids = sorted({m["map_id"] for m in wild_methods} | {t["map_id"] for t in trainers})
    map_area = {}
    for m in map_ids:
        map_area[m] = resolve_area(m, known_area, from_maps)

    area_has_yield = defaultdict(bool)
    party_trainer_map = {p["party_id"]: next(t["map_id"] for t in trainers
                                             if t["trainer_id"] == p["trainer_id"])
                         for p in parties}
    for s in wild_slots:
        if yields_ev.get(s["species"]):
            area_has_yield[map_area[s["map_id"]][0]] = True
    for mem in members:
        if yields_ev.get(mem["species"]):
            area_has_yield[map_area[party_trainer_map[mem["party_id"]]][0]] = True
    dropped_areas = sorted({a for a, _ in map_area.values() if not area_has_yield[a]})
    keep_map = lambda m: map_area[m][0] not in dropped_areas

    # integrity checks
    used_species = ({s["species"] for s in wild_slots} | {m["species"] for m in members})
    unknown = sorted(used_species - species_ids)
    assert not unknown, unknown

    maps_out = [{"map_id": m, "area_id": a, "area_source": how}
                for m, (a, how) in map_area.items() if keep_map(m)]
    area_ids = sorted({r["area_id"] for r in maps_out})
    areas_out = [{"area_id": a, "name": tidy_area_name(a)} for a in area_ids]
    wild_methods = [r for r in wild_methods if keep_map(r["map_id"])]
    wild_slots = [r for r in wild_slots if keep_map(r["map_id"])]

    slot_gate = [{"slot": s, "flag": f, "stage": GATE_LABELS.get(f, f) if f else "Always"}
                 for s, f in sorted(gates.items())]

    guessed = sorted(m["map_id"] for m in maps_out
                     if m["area_source"] in ("sibling_maps", "derived_from_map_id"))

    meta = {
        "game": "Pokemon FireRed / LeafGreen (pokefirered decomp)",
        "built_from": SOURCE_FILES,
        "counts": {
            "species": len(species), "areas": len(areas_out), "maps": len(maps_out),
            "wild_method": len(wild_methods), "wild_slot": len(wild_slots),
            "trainers": len(trainers), "vs_seeker_trainers": n_same + n_upgrade,
            "vs_seeker_same_party_only": n_same, "vs_seeker_with_upgrades": n_upgrade,
            "parties": len(parties), "party_members": len(members)},
        "notes": [
            "ids (SPECIES_*, MAP_*, MAPSEC_*, TRAINER_*, TYPE_*) are decomp constants, kept verbatim.",
            "wild_slot.probability_pct is the chance within one (version, map, method); each group sums to 100.",
            "wild_method.encounter_rate is the map's base rate from the source; rods share the fishing value as given.",
            "Wild rows carry a version (FireRed/LeafGreen); trainers/species are assumed identical in both.",
            "party slot 0 is the trainer's original party and is always fightable via the Vs. Seeker; slots 1-5 are upgrades gated by slot_gate.",
            "Effective Vs. Seeker party = highest unlocked slot that the trainer has, else slot 0 (unlocked = gate flag set).",
            "League parties (slot null) are the Elite Four _2 parties and the Champion REMATCH_* parties; pick the Champion by trainer.player_starter.",
            "trainer_location holds one row per trainer object (double battles have two); x/y are map coordinates, null for the Champion.",
            "Program-side logic, not stored: Vs. Seeker range window (|dx|<=7, |dy|<=5 tiles), 70% accept chance, 100-step recharge, steps-per-EV.",
        ],
        "excluded": {
            "rock_smash": excluded["rock_smash"],
            "safari_zone_maps": sorted(excluded["safari_zone_maps"]),
            "alternate_wild_tables": sorted(excluded["alternate_wild_tables"]),
            "placeholder_species": len(skipped_species),
            "areas_without_any_ev_yield": dropped_areas},
        "maps_with_guessed_area": guessed,
        "problems": {"ids_missing_from_trainer_locations": sorted(set(notes_missing)),
                     "conflicting_party_data": sorted(conflicts),
                     "area_conflicts_map_json_vs_trainer_data": area_conflicts,
                     "has_rematch_script_vs_table_disagreements": flag_mismatch},
        "vs_seeker_table_map_mismatches (trainer_data map is used)": map_mismatch,
    }

    data = {"meta": meta, "species": species, "area": areas_out, "map": maps_out,
            "wild_method": wild_methods, "wild_slot": wild_slots,
            "trainer": trainers, "trainer_location": locations,
            "party": parties, "party_member": members,
            "slot_gate": slot_gate, "league_run": league_run}
    write_json(Path(args.out), data)
    print(json.dumps(meta["counts"], indent=1))
    if guessed:
        print(f"{len(guessed)} maps have a guessed area (see meta.maps_with_guessed_area)")
    if notes_missing or conflicts:
        print("PROBLEMS:", sorted(set(notes_missing)), sorted(conflicts), file=sys.stderr)


def trainer_map_check(by_id, base, seeker_map, mismatches):
    """The Vs. Seeker table's MAP() should match the map the trainer sits on."""
    actual = by_id[base][0]["map_id"]
    if actual != seeker_map:
        mismatches.append(f"{base}: table says {seeker_map}, trainer data says {actual}")


def write_json(path, data):
    parts = []
    for key, val in data.items():
        if isinstance(val, list):
            body = ",\n".join("  " + json.dumps(r, ensure_ascii=False) for r in val)
            parts.append(f' "{key}": [\n{body}\n ]')
        else:
            parts.append(f' "{key}": ' + json.dumps(val, indent=1, ensure_ascii=False))
    path.write_text("{\n" + ",\n".join(parts) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    main()
