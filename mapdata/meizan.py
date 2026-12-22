"""Matching the famous-mountain lists (from Wikidata) to OSM peaks.

The lists (日本百名山 and the 200/300 lists) are kept in data/meizan.json as
{wikidata id: {"格": tier, "名前": name, "経度": lon, "緯度": lat, "標高": elevation}}.
`fetch --refresh-mountains` rewrites that file.

Matching happens in three steps:
  1. the OSM peak's `wikidata` tag is in the list, and the name or position agrees
  2. the peak is the main summit of a listed massif (MAIN_PEAKS, maintained by hand)
  3. a peak with the listed name lies close to the listed coordinates
About three quarters match in step 1. Matching by id alone is not enough: OSM
has subsidiary peaks carrying the main summit's wikidata id.
"""

import collections
import json
from typing import Optional

from . import MapdataError
from .geometry import km_apart

# Without a matching id, accept a same-named peak this close to the listed position.
MATCH_RADIUS_KM = 3.0
# With a matching id but a different name (OSM "駒ヶ岳" vs list "木曽駒ヶ岳"),
# accept the peak only this close to the listed position.
ID_MATCH_RADIUS_KM = 2.0

# List entries named after a massif rather than a summit, mapped to the main
# summit as named in OSM (100-list entries: the summit Kyuya Fukada climbed;
# others: the highest point). Coordinates are those of the OSM summit. Hakusan
# and Odaigaharayama are here because their Wikidata coordinates are too coarse
# (one decimal place) for the radius match.
MAIN_PEAKS = {
    "Q656026": ("奥穂高岳", 137.648, 36.289),      # 穂高岳
    "Q905588": ("赤岳", 138.370, 35.971),          # 八ヶ岳
    "Q1109030": ("谷川岳 オキノ耳", 138.930, 36.837),
    "Q1157658": ("旭岳", 142.854, 43.664),         # 大雪山
    "Q2639098": ("白山", 136.772, 36.155),
    "Q3047571": ("大岳", 140.877, 40.659),         # 八甲田山
    "Q3139461": ("日出ケ岳", 136.109, 34.185),     # 大台ヶ原山
    "Q3276672": ("万三郎岳", 139.002, 34.863),     # 天城山
    "Q3695432": ("観音ヶ岳", 138.305, 35.702),     # 鳳凰山
    "Q3695444": ("塩見岳 東峰", 138.184, 35.573),
    "Q3695499": ("車山", 138.197, 36.103),         # 霧ヶ峰
    "Q6921721": ("久住山", 131.241, 33.082),       # 九重山
    "Q11608718": ("王ヶ頭", 138.107, 36.226),      # 美ヶ原
    "Q994071": ("相馬岳", 138.749, 36.299),        # 妙義山
    "Q17216189": ("和賀岳", 140.754, 39.570),      # 和賀山塊
    "Q1067417": ("神山", 139.021, 35.234),         # 箱根山
    "Q10871785": ("三頭山 中央峰", 139.014, 35.739),
    "Q11673198": ("大箆柄岳", 130.819, 31.486),    # 高隈山地
}


class MeizanIndex:
    def __init__(self, members: dict):
        self.members = members
        self.matched: dict = {}      # wikidata id -> (OSM name, region)
        self.by_name: dict = collections.defaultdict(list)   # OSM name -> [(id, lon, lat)]
        for qid, (name, lon, lat) in MAIN_PEAKS.items():
            if qid in members:
                self.by_name[name].append((qid, lon, lat))
        for qid, m in members.items():
            if qid in MAIN_PEAKS or "経度" not in m:
                continue
            self.by_name[self.base_name(m["名前"])].append((qid, m["経度"], m["緯度"]))

    @staticmethod
    def base_name(label: str) -> str:
        """Drop a disambiguation suffix such as "粟ヶ岳 (新潟県)"."""
        return label.split(" (")[0].split("（")[0]

    def resolve(self, name: str, wikidata_id: Optional[str], point: tuple, region: str) -> tuple:
        """(tier, listed elevation) if this peak is on a list, else (None, None).

        The listed elevation fills in peaks that have no `ele` in OSM.
        """
        qid = (wikidata_id or "").strip()
        member = self.members.get(qid)
        same_name = member is not None and self.base_name(member["名前"]) == name
        same_place = (member is not None and "経度" in member
                      and km_apart(point, (member["経度"], member["緯度"])) <= ID_MATCH_RADIUS_KM)
        if not (same_name or same_place):
            qid = None
            for candidate, lon, lat in self.by_name.get(name, []):
                if km_apart(point, (lon, lat)) <= MATCH_RADIUS_KM:
                    qid = candidate
                    break
        if qid is None:
            return None, None
        self.matched.setdefault(qid, (name, region))
        return self.members[qid]["格"], self.members[qid].get("標高")

    def unmatched(self) -> list:
        """[(tier, name), ...] for list entries no OSM peak was matched to."""
        return sorted((m["格"], m["名前"]) for qid, m in self.members.items()
                      if qid not in self.matched)


def load(path: str) -> MeizanIndex:
    how_to_restore = ("restore it with `git checkout`, or rebuild it with "
                      "`python3 -m mapdata fetch --refresh-mountains --contact URL`")
    try:
        with open(path, encoding="utf-8") as f:
            return MeizanIndex(json.load(f))
    except FileNotFoundError as error:
        raise MapdataError(f"no mountain list at {path}; {how_to_restore}") from error
    except json.JSONDecodeError as error:
        raise MapdataError(f"{path} is not valid JSON ({error}); {how_to_restore}") from error
