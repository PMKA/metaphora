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
    # The refused row keeps its closest candidates and why each was refused.
    assert [(c["id"], c["title"], c["artist"], c["reason"]) for c in detail["2"]["rejected"]] == [
        ("49841214", "Fake Song", "Fake Artist", "different version")
    ]
    assert detail["1"]["rejected"] == []
    assert detail["3"]["status"] == "not_found"
    assert "No Tidal search results" in detail["3"]["reason"]
    assert detail["3"]["rejected"] == []


def test_coverage_script_marks_atmos_only_candidates_rejected(tmp_path: Path) -> None:
    fixture = tmp_path / "fixture.json"
    fixture.write_text(
        json.dumps(
            {
                "tracks": [
                    {
                        "id": 237983578,
                        "title": "Fake Song",
                        "artist": "Fake Artist",
                        "artists": [{"name": "Fake Artist"}],
                        "album": {"title": "Album", "artist": {"name": "Fake Artist"}},
                        "duration": 200,
                        "isrc": "SPOTIFYISRC",
                        "audioModes": ["DOLBY_ATMOS"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    csv_path = tmp_path / "coverage-sample.csv"
    csv_path.write_text(
        "n,artist,title,album,year,isrc,on_tidal (y/n)\n"
        "1,Fake Artist,Fake Song,Album,2024,SPOTIFYISRC,\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(csv_path), "--fixture", str(fixture)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    detail = json.loads(csv_path.with_suffix(".detail.json").read_text(encoding="utf-8"))
    refused = detail["1"]
    assert refused["decision"] == "n" and refused["status"] == "no_match"
    assert "Dolby Atmos" in refused["reason"]
    assert [(c["id"], c["reason"]) for c in refused["rejected"]] == [("237983578", "atmos_only")]


def test_coverage_script_records_isrc_conflict_and_rejected_candidates(tmp_path: Path) -> None:
    fixture = tmp_path / "fixture.json"
    fixture.write_text(
        json.dumps(
            {
                "tracks": [
                    {
                        "id": 900,
                        "title": "One Dollar Wednesdays",
                        "artist": "Fake Artist",
                        "artists": [{"name": "Fake Artist"}],
                        "album": {"title": "Other Album", "artist": {"name": "Fake Artist"}},
                        "duration": 200,
                        "isrc": "COLLIDEISRC",
                    },
                    {
                        "id": 901,
                        "title": "Fake Song",
                        "artist": "Fake Artist",
                        "artists": [{"name": "Fake Artist"}],
                        "album": {"title": "Album", "artist": {"name": "Fake Artist"}},
                        "duration": 200,
                        "isrc": "OTHERISRC",
                    },
                    {
                        "id": 902,
                        "title": "Fake Song",
                        "artist": "Someone Else",
                        "artists": [{"name": "Someone Else"}],
                        "album": {"title": "Album", "artist": {"name": "Someone Else"}},
                        "duration": 200,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    csv_path = tmp_path / "coverage-sample.csv"
    csv_path.write_text(
        "n,artist,title,album,year,isrc,on_tidal (y/n)\n"
        "1,Fake Artist,Fake Song (with Guest),Album,2024,COLLIDEISRC,\n"
        "2,Somebody,Fake Song,Album,2024,,\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(csv_path), "--fixture", str(fixture)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr

    detail = json.loads(csv_path.with_suffix(".detail.json").read_text(encoding="utf-8"))
    # Row 1: the colliding ISRC hit is rejected, then the title+artist search finds the real track.
    matched = detail["1"]
    assert matched["decision"] == "y" and matched["method"] == "exact"
    assert matched["tidal"]["id"] == "901"
    assert [
        (c["id"], c["title"], c["artist"], c["reason"], c["detail"]) for c in matched["rejected"]
    ] == [("900", "One Dollar Wednesdays", "Fake Artist", "isrc_conflict", "different title")]

    # Row 2: a refused row keeps the candidates and the reason each was refused.
    refused = detail["2"]
    assert refused["decision"] == "n" and refused["status"] == "no_match"
    assert "different artist" in refused["reason"]
    rejected = {c["id"]: c for c in refused["rejected"]}
    assert set(rejected) == {"901", "902"}
    assert rejected["901"]["title"] == "Fake Song"
    assert rejected["901"]["artist"] == "Fake Artist"
    assert rejected["901"]["reason"] == "different artist"
    assert rejected["902"]["artist"] == "Someone Else"
    assert rejected["902"]["reason"] == "different artist"
