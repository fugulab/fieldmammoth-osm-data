# fieldmammoth-osm-data

The code that builds the OpenStreetMap-based data bundled with
FieldMammoth, a map app for iOS that works offline:

- **`mapdata.mbtiles`**: vector tiles of named rivers, forest roads, bridges and peaks
  across Japan, drawn over the base map
- **`searchindex.sqlite`**: a search index of those features plus place names, lakes, dams,
  waterfalls, capes, islands, mountain huts, trailheads and viewpoints

It is published so that anyone can see how the data was derived from OpenStreetMap, as
section 4.6 of the ODbL asks.

Both files are built from OpenStreetMap data (© OpenStreetMap contributors, ODbL 1.0).
The only other inputs are the lists of famous Japanese mountains from Wikidata (CC0), which
are used to rank peak labels and to fill in a few missing elevations. This repository
contains the complete method for building the files, including a snapshot of those lists
in `data/meizan.json`, so anyone can rebuild or adapt the data.

A new build will differ from the files in the app: those were built from the Geofabrik
extracts of 2026-11-17 with an earlier version of this code, and `fetch` downloads the latest
extracts.

[日本語の説明は下にあります。](#日本語)

## Requirements

- Python 3.9 or later, standard library only (tested with 3.9.6 and 3.14)
- [osmium-tool](https://osmcode.org/osmium-tool/) (tested with 1.19.1)
- [tippecanoe](https://github.com/felt/tippecanoe), which also provides `tippecanoe-decode`
  (tested with 2.79.0)
- About 3 GB of disk for the downloads and 1 GB for intermediate files

```sh
brew install osmium-tool tippecanoe          # macOS
sudo apt install osmium-tool tippecanoe      # Debian / Ubuntu (versions may be older)
```

## Usage

Run the commands from the repository root (the tool is not packaged for pip).
Inputs, intermediate files and outputs go to `./cache`, `./work` and `./output`.

```sh
python3 -m mapdata fetch     # download the OSM extracts into ./cache (once; about 2.6 GB)
python3 -m mapdata build     # build ./output/mapdata.mbtiles and ./output/searchindex.sqlite
```

A full build of Japan takes a few minutes on a recent laptop. Useful options:

| Command | What it does |
|---|---|
| `python3 -m mapdata build hokkaido` | Build one or more regions only (`hokkaido`, `tohoku`, `kanto`, `chubu`, `kansai`, `chugoku`, `shikoku`, `kyushu`) |
| `python3 -m mapdata build --skip-tiles` | Write only the search index |
| `python3 -m mapdata build --output-dir DIR` | Write the outputs somewhere else |
| `python3 -m mapdata build --keep-work` | Keep the intermediate GeoJSON in `./work` |
| `python3 -m mapdata check` | Re-run the search index checks on `./output/searchindex.sqlite` |
| `python3 -m mapdata fetch --force` | Download fresh extracts even if cached |
| `python3 -m mapdata fetch --refresh-mountains --contact URL` | Also rewrite `data/meizan.json` from Wikidata |

Wikimedia's User-Agent policy asks for a contact, so `--refresh-mountains` needs a URL or an
email address in `--contact` or `MAPDATA_CONTACT`. If set, it is also sent to Geofabrik.

### Inputs

| Source | What | License |
|---|---|---|
| [Geofabrik](https://download.geofabrik.de/asia/japan.html) | OpenStreetMap extracts of Japan's eight regions (`*-latest.osm.pbf`), downloaded by `fetch` | ODbL 1.0 |
| [Wikidata](https://www.wikidata.org/) | The 100, 200 and 300 Famous Japanese Mountains lists, kept in `data/meizan.json` (297 mountains, as listed in Wikidata) | CC0 1.0 |

`fetch` records which dated extract each `-latest` URL resolved to in `cache/sources.json`,
and `build` prints it, so every build states the OSM snapshot it was made from.

### Self-checks

A build that drops a whole region or every small stream still produces a plausible-looking
file. After writing, `build` therefore re-opens both outputs and checks, among other things,
that every region has rivers and peaks, that landmark features are present, that overview
zooms show only long rivers and high peaks, that label anchors cover the tiles along sample
lines, and that sample search queries return the right rows. Any failure is printed with
`FAIL:` and the command exits with status 1.

## Output

### mapdata.mbtiles

Uncompressed Mapbox Vector Tiles, zoom 5 to 14. Attribute names and most values
are in Japanese, the language of the app.

| Layer | Features | Attributes |
|---|---|---|
| `rivers` | Named `waterway=river/stream/canal`, joined per name and type | Lines: `名前` (name), `種類` (waterway value). Label points: `名前`, `角度` (angle in degrees), `優先度` (priority) |
| `roads` | Named `highway=track`, and other minor roads whose name marks them as forest roads (林道, 作業道, ...) | Lines: `名前`, `太さ` (grade: 普通車 car / 作業道 forestry track / 徒歩 foot). Label points as for rivers |
| `bridges` | Bridges whose `name` or `bridge:name` ends in 橋 | `名前` |
| `mountains` | Named peaks, volcanoes, saddles and mountain passes | `名前`, `種類` (山頂 summit / 峠 pass / 鞍部 saddle), `優先度`, `標高` (elevation, m), `名山` (1/2/3 for the 100/200/300 lists) |

Rivers and roads appear from a minimum zoom set by their length, and peaks by their
elevation; bridges start at zoom 13, passes and saddles at zoom 12 (see `mapdata/labels.py`).
Names are placed on precomputed anchor points rather than along lines: one at the midpoint,
one about every 4 km from zoom 13, and one about every 1 km in zoom 14 tiles. The thousands digit of `優先度` tells the renderer which
of those fine anchors to show at camera zoom 14 and which only from zoom 15.

### searchindex.sqlite

One table, `search_items` (`id`, `name`, `search_key`, `kind`, `subkind`, `lon`, `lat`,
`region`, `length_km`, `elevation_m`, `municipality`), and a `metadata` table with
`regions`, `attribution`, `license` and `schema_version`. `kind` is one of `place`, `river`,
`road`, `bridge`, `mountain`, `water` and `coast`.

`search_key` is the name normalized with NFKC, katakana folded to hiragana and lowercased
(`search_index.search_key`). For places inside a municipality, the municipality name comes
first (静岡市井川), so address-style queries match. Normalize queries the same way and match
them as substrings.

Features mapped more than once (dual carriageway bridges, braided river channels, a lake as
both node and area) are merged into one row.

## Code layout

| Module | Responsibility |
|---|---|
| `mapdata/__main__.py` | Command-line interface |
| `mapdata/fetch.py` | Downloading the inputs |
| `mapdata/build.py` | The build pipeline |
| `mapdata/osmium.py` | Filtering and exporting with osmium |
| `mapdata/tags.py` | Which OSM tags are used and how they are interpreted |
| `mapdata/labels.py` | Minimum zooms, label anchors and priorities |
| `mapdata/meizan.py` | Matching the famous-mountain lists to OSM peaks |
| `mapdata/search_index.py` | Search rows, de-duplication and the SQLite file |
| `mapdata/tiles.py` | tippecanoe input and output |
| `mapdata/checks.py` | Self-checks |
| `mapdata/geometry.py` | Distance and polygon helpers |
| `tests/` | Unit tests; run them with `python3 -m unittest` |

## License

- **Code**: MIT License, see [LICENSE](LICENSE).
- **Data**: the downloaded inputs and the built files contain OpenStreetMap data,
  © OpenStreetMap contributors, available under the
  [Open Database License 1.0](https://opendatacommons.org/licenses/odbl/1-0/).
  See [NOTICE](NOTICE) and <https://www.openstreetmap.org/copyright>.
- **Famous-mountain lists** (`data/meizan.json`): from Wikidata,
  [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/).

---

## 日本語

地図アプリ FieldMammoth（iOS）に同梱している、OpenStreetMap 由来のデータの作成コードです。
OpenStreetMap のライセンス（ODbL 4.6）に沿って、データの作成方法を公開しています。
出力の形式などの詳細は、上の英語の説明にあります。

- **`mapdata.mbtiles`**: 日本全国の、名前のある川・林道・橋・山のベクトルタイル（地図の上に重ねて表示します）
- **`searchindex.sqlite`**: 上記の地物に、地名・湖・ダム・滝・岬・島・山小屋・登山口・展望台を加えた検索用の索引

どちらも OpenStreetMap のデータから作成しています（© OpenStreetMap contributors、ODbL 1.0）。
ほかの入力データは、山の名前の優先順位などに使用する Wikidata の日本百名山・二百名山・三百名山の一覧（CC0）のみです。
このリポジトリには、その一覧のスナップショット（`data/meizan.json`）を含む作成手順のすべてが含まれており、
誰でもデータを再作成・改変できます。アプリに同梱している版は、2026-11-17 時点の Geofabrik のデータから、
このコードの以前の版で作成したものです。`fetch` は最新のデータを取得するため、再作成した結果とは一致しません。

### 使い方

必要なもの: Python 3.9 以上（標準ライブラリのみ）、osmium-tool、tippecanoe。
コマンドはリポジトリの最上位のフォルダで実行します。

```sh
python3 -m mapdata fetch     # 入力データを ./cache にダウンロード（初回のみ・約 2.6 GB）
python3 -m mapdata build     # ./output に mapdata.mbtiles と searchindex.sqlite を作成
```

地方を限定するときは、`python3 -m mapdata build hokkaido` のように地方名を指定します。
作成後に自動チェックを実行し、問題があれば `FAIL:` の行を表示して終了コード 1 で終了します。

名山の一覧を Wikidata から更新するとき（`fetch --refresh-mountains`）は、Wikimedia の User-Agent ポリシーに沿って
User-Agent に連絡先を含めます。`--contact` または環境変数 `MAPDATA_CONTACT` に、ご自身の連絡先（URL またはメールアドレス）を指定してください。

### ライセンス

- **コード**: MIT ライセンス（[LICENSE](LICENSE)）
- **データ**: 入力データと作成したファイルは OpenStreetMap のデータ（© OpenStreetMap contributors）を含み、
  [Open Database License 1.0](https://opendatacommons.org/licenses/odbl/1-0/) のもとで利用できます（[NOTICE](NOTICE)）
- **名山の一覧**（`data/meizan.json`）: Wikidata、CC0 1.0
