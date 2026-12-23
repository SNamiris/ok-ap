"""根据交易表和本轮配方生成订单需求与背包物品索引。"""

from tools.home.tables import HomeTables, parts


def build_orders(tables: HomeTables, recipes: list[dict], forging_recipes: list[dict] | tuple[dict, ...] = ()) -> dict:
    orders = {}
    common = {row["itemId"] for row in tables.rows("home_exchange_item") if row["type"] == 3}
    # Include seeds and wild ingredients even when they cannot be sold.
    # Stronger herbs also share artwork with their ordinary counterparts.
    common.update(row["id"] for row in tables.rows("common_item") if row["subType"] in (33, 203))
    for row in tables.rows("home_exchange_order"):
        needs = parts(row["orderNeedMaterials"])
        if not needs or any(t != 3 or qty <= 0 for t, _, qty in needs):
            raise ValueError(f"家园订单 {row['orderID']} 的需求无效 {needs}")
        orders[row["orderID"]] = [row["orderLevel"], [[i, n] for _, i, n in needs]]
        common.update(i for _, i, _ in needs)

    currencies = set()
    for recipe in recipes:
        common.update(product["id"] for product in recipe["outputs"] if product["type"] == 3)
        currencies.update(product["id"] for product in recipe["outputs"] if product["type"] == 10)
        for slot in recipe["ingredients"]:
            common.update(opt["id"] for opt in slot.get("options", [slot]) if opt["type"] == 3)
            currencies.update(opt["id"] for opt in slot.get("options", [slot]) if opt["type"] == 10)

    for recipe in forging_recipes:
        for slot in recipe.get("ingredients", ()):
            common.update(opt["id"] for opt in slot.get("options", (slot,)) if opt.get("type") == 3)
            currencies.update(opt["id"] for opt in slot.get("options", (slot,)) if opt.get("type") == 10)
        common.update(item["id"] for item in recipe.get("targeting_cost", ()) if item.get("type") == 3)
        common.update(product["id"] for product in recipe.get("possible_outputs", ()) if product.get("type") == 3)

    items = {}
    for ident in sorted(common):
        row = tables.row("common_item", ident)
        if not row["bagType"]:
            continue
        items[ident] = {
            "name": tables.name("common_item", ident),
            "tab": row["subType"],
            "grade": row["itemGrade"],
            "rarity": row["rarity"],
            "icon": row["icon"],
        }
    for ident in sorted(currencies):
        row = tables.row("currency", ident)
        items[ident] = {
            "name": tables.name("currency", ident),
            "tab": 10,
            "grade": 0,
            "rarity": row.get("quality", 0),
            "icon": row["icon"],
        }
    if not orders or any(i not in items for _, needs in orders.values() for i, _ in needs):
        raise ValueError("家园订单的背包物品不完整")
    return {
        "orders": orders,
        "items": items,
    }
