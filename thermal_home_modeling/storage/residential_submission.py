"""Freeze the original residential submission before preparing effective cases."""
import json
from pathlib import Path
import shutil

from thermal_home_modeling.errors import StorageError
from thermal_home_modeling.models.residential import ResidentialInput
from thermal_home_modeling.utilities.files import atomic_destination, file_digest, write_json


def freeze_submission(directory, cases, *, selection=None, weather_root=None):
    if selection is None:
        path = directory / "submitted_cases.jsonl"
        with atomic_destination(path) as temporary, temporary.open("w", encoding="utf-8") as handle:
            for case in cases:
                handle.write(json.dumps(case.to_dict(), separators=(",", ":"), allow_nan=False) + "\n")
        source = {"kind": "cases", "count": len(cases), "files": {path.name: file_digest(path)}}
    else:
        selection = Path(selection)
        files = {}
        for name, original in (("selected_cases.csv", selection), ("pilot_spec.json", selection.parent / "pilot_spec.json")):
            destination = directory / name
            with atomic_destination(destination) as temporary:
                shutil.copyfile(original, temporary)
            files[name] = file_digest(destination)
        spec = json.loads((directory / "pilot_spec.json").read_text())
        if files["selected_cases.csv"] != spec["selected_cases_sha256"]:
            raise ValueError("Selection checksum mismatch")
        source = {"kind": "native_selection", "count": spec["count"], "files": files,
                  "weather_root": str(Path(weather_root).resolve())}
    write_json(directory / "submission.json", source, compact=True)
    return source


def iter_submission(directory, source=None, *, check=None):
    source = source or json.loads((directory / "submission.json").read_text())
    for name, digest in source["files"].items():
        if file_digest(directory / name) != digest:
            raise StorageError(f"Submitted campaign checksum differs: {name}")
    if source["kind"] == "native_selection":
        from thermal_home_modeling.experiments.residential_native_design import iter_native_cases
        yield from iter_native_cases(directory / "selected_cases.csv", source["weather_root"], check=check)
        return
    with (directory / "submitted_cases.jsonl").open(encoding="utf-8") as handle:
        count = 0
        for count, line in enumerate(handle, 1):
            if check:
                check()
            yield ResidentialInput(**json.loads(line))
    if count != source["count"]:
        raise StorageError("Submitted campaign case count differs")


class SubmittedCases:
    def __init__(self, directory, source=None):
        self.directory = directory
        self.source = source or json.loads((directory / "submission.json").read_text())

    def __len__(self):
        return self.source["count"]

    def __iter__(self):
        return iter_submission(self.directory, self.source)


def resume_inputs(directory, manifest):
    if manifest.get("cases"):
        return [ResidentialInput(**row) for row in manifest["cases"]]
    return SubmittedCases(directory)
