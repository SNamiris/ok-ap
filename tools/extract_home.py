"""从指定区服的 PC 热更新资源一次更新家园建筑、配方、订单和物品图标。"""

import argparse
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.data.home_buildings import HOME_DIR
from tools.game_cdn import GameResources, add_cdn_arguments, package_language
from tools.home.buildings import BuildingCatalog
from tools.home.orders import build_orders
from tools.home.output import BUILDINGS, ORDERS, RECIPES, publish
from tools.home.recipes import RecipeCatalog, write_csv
from tools.home.tables import HomeTables
from tools.home.textures import ICON_SIZE, HomeTextures


def extract_home(resources: GameResources, output: Path, csv_path: Path | None = None) -> None:
    """从同一份资源表生成全部家园数据，纹理和可选的 CSV 校验完成后再发布。"""
    print(f"{resources.source} → {output}", flush=True)
    archive = resources.archive
    tables = HomeTables(archive, package_language(resources.server, archive))
    buildings = BuildingCatalog(tables)
    recipes = RecipeCatalog(tables, buildings.production_groups).build()
    orders = build_orders(tables, recipes["recipes"], recipes["forging_recipes"])

    release = {"server": resources.server, "version": resources.version, "texture_version": resources.texture_version}
    metadata = {**release, "language": tables.lang}
    textures = HomeTextures(resources)
    output.mkdir(parents=True, exist_ok=True)
    with ExitStack() as temp:
        stage = Path(temp.enter_context(TemporaryDirectory(dir=output)))
        textures.export(stage, recipes["recipes"], buildings.records, orders["items"], recipes["forging_recipes"])
        documents = {
            RECIPES: {**metadata, "icon_size": ICON_SIZE, **recipes},
            BUILDINGS: {**metadata, "buildings": buildings.records},
            ORDERS: {**release, **orders},
        }
        csv = None
        if csv_path is not None:
            csv_path.parent.mkdir(parents=True, exist_ok=True)
            staged_csv = Path(temp.enter_context(TemporaryDirectory(dir=csv_path.parent))) / "recipes.csv"
            write_csv(recipes, staged_csv)
            csv = staged_csv, csv_path
        files = publish(output, stage, documents, csv)

    print(
        f"{tables.lang}，{len(buildings.records)} 栋建筑，{len(recipes['recipes'])} 组配方，"
        f"{sum(len(r['outputs']) for r in recipes['recipes'])} 条产出，{len(recipes['forging_recipes'])} 条锻造，"
        f"跳过无产出行 {recipes['skipped_empty_product_rows']}"
    )
    print(f"{len(orders['orders'])} 条订单，{len(orders['items'])} 种背包物品")
    print(f"{sum(p.suffix == '.webp' for p in files)} 张无损图标，{sum(p.suffix == '.bin' for p in files)} 份建筑模板")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_cdn_arguments(parser)
    parser.add_argument(
        "--output", type=Path, help="家园资产根目录，国服默认 assets/home，日服和台服默认在对应版本的缓存目录下"
    )
    parser.add_argument("--csv", type=Path, help="另存便于人工核对的配方清单")
    args = parser.parse_args(argv)
    resources = GameResources.from_args(args)
    output = args.output or (HOME_DIR if resources.server == "cn" else resources.directory / "home")
    extract_home(resources, output, args.csv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
