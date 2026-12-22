"""scripts/tidal_coverage.py fixture mode: matching, CSV and detail sidecar."""

from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "tidal_coverage.py"


def test_coverage_script_fixture_mode_writes_matches_and_reasons(tmp_path: Path) -> None:
    fixture = tmp_path / "fixture.json"
    fixture.write_text(
        json.dumps(
            {
                "tracks": [
                    {
                        "id": 49841214,
                        "title": "Fake Song",
                        "artist": "Fake Artist",
                        "artists": [{"name": "Fake Artist"}],
                        "album": {"title": "Album", "artist": {"name": "Fake Artist"}},
                        "duration": 200,
                        "isrc": "SPOTIFYISRC",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    csv_path = tmp_path / "coverage-sample.csv"
    csv_path.write_text(
        "n,artist,title,album,year,isrc,tidal_search_link,on_tidal (y/n),"
        "qobuz_search_link,on_qobuz (y/n)\n"
        "1,Fake Artist,Fake Song,Album,2024,SPOTIFYISRC,https://listen.tidal.com/search?q=x,,https://q,\n"
        "2,Fake Artist,Fake Song (Live),Album,2024,,https://listen.tidal.com/search?q=x,,https://q,\n"
        "3,Nobody,Nothing Here,Album,2024,,https://listen.tidal.com/search?q=x,,https://q,\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(csv_path), "--fixture", str(fixture)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr

    with csv_path.open(newline="", encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["on_tidal (y/n)"] for r in rows] == ["y", "n", "n"]

    detail = json.loads(csv_path.with_suffix(".detail.json").read_text(encoding="utf-8"))
    assert detail["1"]["decision"] == "y"
    assert detail["1"]["method"] == "isrc" and detail["1"]["score"] == 100.0
    tidal = detail["1"]["tidal"]
    assert tidal["id"] == "49841214"
    assert tidal["title"] == "Fake Song"
    assert tidal["artist"] == "Fake Artist"
    assert tidal["album"] == "Album"
    assert tidal["duration"] == 200
    assert tidal["isrc"] == "SPOTIFYISRC"
    assert detail["1"]["spotify"]["title"] == "Fake Song"
    assert detail["2"]["decision"] == "n"
    assert detail["2"]["tidal"] is None
    assert "different version" in detail["2"]["reason"]
    assert detail["3"]["status"] == "not_found"
    assert "No Tidal search results" in detail["3"]["reason"]
