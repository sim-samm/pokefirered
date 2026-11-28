import json
from pathlib import Path


def extract_name_hint(script_name: str) -> str:
    """Extracts a readable name hint from a script identifier like Route8_EventScript_Julia."""
    if "_EventScript_" in script_name:
        return script_name.split("_EventScript_", 1)[1]
    return script_name


def extract_encounters_from_map_data(data: dict, fallback_map_name: str = "UNKNOWN_MAP") -> list[dict]:
    """Extracts trainer encounter entries from a parsed map.json object."""
    map_name = data.get("name") or fallback_map_name
    region = data.get("region_map_section") or map_name
    encounters: list[dict] = []

    for obj in data.get("object_events", []):
        trainer_type = obj.get("trainer_type", "")
        script = obj.get("script", "")
        if trainer_type and trainer_type != "TRAINER_TYPE_NONE" and script:
            encounters.append({
                "map": map_name,
                "region": region,
                "name_hint": extract_name_hint(script),
                "script": script,
                "trainer_type": trainer_type,
                "graphics_id": obj.get("graphics_id"),
            })

    return encounters


def export_map_encounters(maps_root: Path, output_path: Path) -> list[dict]:
    """Scans data/maps/*/map.json and writes extracted encounters to output_path."""
    all_encounters: list[dict] = []

    for map_file in sorted(maps_root.glob("*/map.json")):
        raw_text = map_file.read_text(encoding="utf-8", errors="replace")
        data = json.loads(raw_text)
        all_encounters.extend(
            extract_encounters_from_map_data(data, fallback_map_name=map_file.parent.name)
        )

    output_path.write_text(json.dumps(all_encounters, indent=2), encoding="utf-8")
    print(f"Exported {len(all_encounters)} map encounters to {output_path}")
    return all_encounters


if __name__ == "__main__":
    export_map_encounters(
        maps_root=Path("data/maps"),
        output_path=Path("map_encounters.json"),
    )

