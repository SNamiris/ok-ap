"""家园建筑、矿场预览和生产组关联。"""

from collections import Counter, defaultdict

from tools.home.tables import HomeTables, ids


class BuildingCatalog:
    def __init__(self, tables: HomeTables):
        self.records = {}
        groups = {r["groupId"]: r["type"] for r in tables.rows("home_building_group")}
        tabs = {r["id"]: r["homeManageTab"] for r in tables.rows("home_building_type")}
        for row in tables.rows("home_building"):
            building = {"name": tables.name("home_building", row["id"])}
            self.records[row["id"]] = building
            # Keep every ID, but only managed buildings have cards to recognise.
            if not tabs[groups[row["groupId"]]]:
                continue
            if not row["buildingPixelIcon"]:
                raise ValueError(f"缺少管理页建筑图标 {row['id']}")
            building["icon"] = row["buildingPixelIcon"]
            if row["frameTexture"]:
                source = tables.row("frame_texture", row["frameTexture"])
                building["animation"] = {
                    "image": source["frameImage"],
                    "columns": source["column"],
                    "rows": source["row"],
                    "frames": source["frameNum"],
                }
        # Several mines reuse both the idle icon and the entire work cycle.
        # The first entry of their collection preview identifies the ore even
        # when the floating reward shows a secondary drop.
        appearances = Counter(b["icon"] for b in self.records.values() if "icon" in b)
        for row in tables.rows("home_building_homecollection"):
            building = self.records[row["id"]]
            plan_id = int(row["planID"])
            building["collection_plan"] = plan_id
            if "icon" in building and appearances[building["icon"]] > 1:
                plan = tables.row("home_building_collectionplan", plan_id)
                first = tables.row("products_collection", ids(plan["products"])[0])
                (item,) = tables.items(first["dropShow"])
                building["preview_icon"] = tables.row(tables.reward_tables[item["type"]], item["id"])["icon"]
        self.production_groups = defaultdict(list)
        for row in tables.rows("home_building_production"):
            building = self.records[row["id"]]
            building.update(
                production_group=row["groupId"],
                production_type=row["type"],
                list_type=row["productListype"],
                tabs=ids(row["tab"]),
            )
            # Zero is the placeholder group, also used by the non-production hatchery.
            if row["groupId"]:
                self.production_groups[row["groupId"]].append({"id": row["id"], "name": building["name"]})
