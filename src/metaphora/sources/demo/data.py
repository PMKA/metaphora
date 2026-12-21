"""Sample playlists for the demo source. Fictional artists; durations in seconds.

Each track is (title, artist, album, seconds, isrc, in_library) where in_library is
how the track exists in the sample library made by scripts/dev_library.py:
"same" = identical tags, "isrc" = different title but same ISRC, "variant" = title
spelt differently, None = not in the library.
"""

from __future__ import annotations

TrackSpec = tuple[str, str, str, int, str | None, str | None]

PLAYLISTS: list[dict[str, object]] = [
    {
        "id": "demo-late-drive",
        "name": "Late Drive",
        "description": "Long roads after midnight.",
        "color": (196, 120, 62),
        "tracks": [
            ("Sodium Lights", "Harbour Static", "Night Freight", 254, "NZAB12400001", "same"),
            ("Overpass", "Harbour Static", "Night Freight", 231, "NZAB12400002", "same"),
            ("Glass Motorway - 2019 Remaster", "Ines Calder", "Northbound", 268, None, "variant"),
            ("Cold Engine", "The Low Tides", "Saltwork", 199, "GBXY12300011", "isrc"),
            ("Signal Fade", "Ines Calder", "Northbound", 305, None, "same"),
            ("Paper Moon Motel", "Okaro", "Faultlines", 242, None, None),
            ("Tidewater (Live)", "The Low Tides", "Live at the Mill", 281, None, "same"),
            ("Afterhours", "Mira Venn", "Afterhours", 217, "USQR52200004", "same"),
            ("Ninety Kilometres", "Okaro", "Faultlines", 263, None, None),
            ("Lantern", "Mira Venn feat. Okaro", "Afterhours", 224, None, "same"),
            ("Rearview", "Harbour Static", "Night Freight", 289, "NZAB12400007", "same"),
            ("Diesel Hymn", "Brother Kauri", "Diesel Hymn", 333, None, None),
        ],
    },
    {
        "id": "demo-sunday-kitchen",
        "name": "Sunday Kitchen",
        "description": "Slow mornings, coffee on.",
        "color": (88, 132, 104),
        "tracks": [
            ("Orchard", "Wren & Fable", "Small Hours", 188, "AUAB11900001", "same"),
            ("Butter Knife Blues", "Lou Marchetti", "Home Cooking", 207, None, "same"),
            ("Two Cups", "Wren & Fable", "Small Hours", 176, "AUAB11900003", "same"),
            ("Windowsill", "Ada Morrow", "Windowsill", 241, None, "same"),
            ("Sourdough", "Lou Marchetti", "Home Cooking", 194, None, "variant"),
            ("Kettle Song (Acoustic)", "Ada Morrow", "Windowsill", 162, None, None),
            ("Market Day", "The Fennel Band", "Market Day", 222, None, "same"),
            ("Slow Pour", "Ada Morrow", "Windowsill", 255, None, "same"),
        ],
    },
    {
        "id": "demo-deep-work",
        "name": "Deep Work",
        "description": "No vocals, no distractions.",
        "color": (72, 98, 168),
        "tracks": [
            ("Lattice", "Fieldnote", "Grids", 402, "DEXX21000001", "same"),
            ("Contour Lines", "Fieldnote", "Grids", 377, "DEXX21000002", "same"),
            ("Undertow", "Sela Ruiz", "Undertow", 455, None, "same"),
            ("Quiet Machines", "Pale Index", "Quiet Machines", 389, None, "same"),
            ("Pressure Systems", "Pale Index", "Quiet Machines", 421, None, None),
            ("Isobar", "Fieldnote", "Grids", 366, "DEXX21000006", "same"),
            ("Low Earth Orbit", "Sela Ruiz", "Undertow", 512, None, "same"),
            ("Graphite", "Pale Index", "Quiet Machines", 348, None, "same"),
            ("Undertow (Reprise)", "Sela Ruiz", "Undertow", 140, None, None),
        ],
    },
    {
        "id": "demo-flatmates",
        "name": "Flat 4 Party",
        "description": "Shared by Tama.",
        "owner": "Tama",
        "color": (176, 72, 96),
        "tracks": [
            ("Neon Kōwhai", "Okaro", "Faultlines", 201, None, None),
            ("Shake the Rafters", "The Fennel Band", "Market Day", 188, None, "same"),
            ("Afterhours", "Mira Venn", "Afterhours", 217, "USQR52200004", "same"),
            ("Bassline Theory", "DJ Muriwai", "Bassline Theory", 244, None, None),
            ("Overpass", "Harbour Static", "Night Freight", 231, "NZAB12400002", "same"),
        ],
    },
]
