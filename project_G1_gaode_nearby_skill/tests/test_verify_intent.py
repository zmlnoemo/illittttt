"""验证型意图（用户问"某一家店在不在"）的单测。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from gaode_skill.agent import (  # noqa: E402
    ReferenceExecutor,
    TravelMode,
    parse_request,
)
from gaode_skill.amap_client import Poi  # noqa: E402
from gaode_skill.mock_amap import MockAmapClient, MockAmapConfig  # noqa: E402

WULIN = "120.161800,30.274500"


class TestPoiTypeField:
    """真实 API 返回的 type 字段解析。"""

    def test_parses_type_path(self):
        poi = Poi.from_raw(
            {
                "id": "B1",
                "name": "星巴克(杭州大厦C座店)",
                "address": "环城北路230号",
                "typecode": "050501",
                "type": "餐饮服务;咖啡厅;星巴克咖啡",
            }
        )
        assert poi.type == "餐饮服务;咖啡厅;星巴克咖啡"
        assert poi.type_parts == ["餐饮服务", "咖啡厅", "星巴克咖啡"]
        assert poi.brand == "星巴克咖啡"

    def test_brand_empty_without_three_levels(self):
        poi = Poi.from_raw({"id": "B2", "name": "X", "type": "餐饮服务;中餐厅"})
        assert poi.brand == ""

    def test_type_missing_is_empty_string(self):
        poi = Poi.from_raw({"id": "B3", "name": "X", "typecode": "050100"})
        assert poi.type == ""
        assert poi.type_parts == []

    def test_matches_type_name(self):
        poi = Poi.from_raw({"id": "B4", "name": "X", "type": "餐饮服务;咖啡厅;星巴克咖啡"})
        assert poi.matches_type_name("咖啡厅") is True
        assert poi.matches_type_name("药店") is False

    def test_matches_brand_by_type_field(self):
        poi = Poi.from_raw(
            {"id": "B5", "name": "星巴克(杭州大厦店)", "type": "餐饮服务;咖啡厅;星巴克咖啡"}
        )
        assert poi.matches_brand("星巴克") is True

    def test_matches_brand_by_name(self):
        """type 里没有品牌，但 POI 名称里有 —— 名称也是证据。"""
        poi = Poi.from_raw({"id": "B6", "name": "瑞幸咖啡(西湖店)", "type": "餐饮服务;咖啡厅;咖啡"})
        assert poi.matches_brand("瑞幸") is True

    def test_same_category_different_brand_not_matched(self):
        """关键：同类但不同品牌不能算命中。"""
        poi = Poi.from_raw(
            {"id": "B7", "name": "瑞幸咖啡(杭州大厦店)", "type": "餐饮服务;咖啡厅;瑞幸咖啡"}
        )
        assert poi.matches_brand("星巴克") is False

    def test_matches_brand_empty_brand(self):
        poi = Poi.from_raw({"id": "B8", "name": "某店", "type": "餐饮服务;咖啡厅"})
        assert poi.matches_brand("") is False


class TestIntentDetection:
    def test_brand_name_triggers_verify(self):
        p = parse_request(f"我在杭州武林广场（{WULIN}），附近有星巴克吗？")
        assert p.verify_target == "星巴克"

    def test_proper_noun_triggers_verify(self):
        p = parse_request(f"我在杭州武林广场（{WULIN}），附近有星巴克咖啡专门店吗？")
        assert p.verify_target == "星巴克咖啡专门店"

    def test_exploratory_what_does_not_trigger(self):
        p = parse_request(f"我在杭州武林广场（{WULIN}），附近有什么咖啡馆？")
        assert p.verify_target == ""

    def test_category_word_does_not_trigger(self):
        """「附近有咖啡馆吗」问的是类别，不是某一家。"""
        p = parse_request(f"我在杭州武林广场（{WULIN}），附近有咖啡馆吗？")
        assert p.verify_target == ""
        assert p.category == "咖啡"

    def test_plain_request_does_not_trigger(self):
        p = parse_request(f"我在杭州武林广场（{WULIN}），找一家咖啡馆")
        assert p.verify_target == ""

    def test_leading_brand_pattern(self):
        p = parse_request(f"星巴克在附近吗？我在杭州武林广场（{WULIN}）")
        assert p.verify_target == "星巴克"

    def test_verify_records_fallback_category(self):
        """品牌名含品类词时，仍要记住它属于哪一类，便于给同类退路。"""
        p = parse_request(f"我在杭州武林广场（{WULIN}），附近有星巴克咖啡专门店吗？")
        assert p.verify_category == "咖啡"
        assert p.verify_typecode_prefix == "0505"

    def test_verify_target_in_to_dict(self):
        p = parse_request(f"我在杭州武林广场（{WULIN}），附近有星巴克吗？")
        assert p.to_dict()["verify_target"] == "星巴克"


class TestVerifyExecution:
    def _run(self, request: str):
        client = MockAmapClient(MockAmapConfig())
        return ReferenceExecutor(client).run(request), client

    def test_verify_hit_uses_brand_keyword(self):
        """验证型必须用品牌名检索，不能用抽象后的品类词。"""
        result, client = self._run(f"我在杭州武林广场（{WULIN}），附近有星巴克吗？")
        searches = [c for c in client.trace() if c["tool"] == "maps_around_search"]
        assert searches, "应调用周边搜索"
        assert searches[0]["params"]["keywords"] == "星巴克"

    def test_verify_hit_reports_existence(self):
        result, _ = self._run(f"我在杭州武林广场（{WULIN}），附近有星巴克吗？")
        assert result.status == "ok"
        assert "星巴克" in result.answer

    def test_verify_miss_says_not_found(self):
        """品牌未命中时必须明说没有，且不能拿同类顶替。"""
        client = MockAmapClient(MockAmapConfig())
        # 空结果 → 附近确实没有这家店
        client = MockAmapClient(MockAmapConfig(empty=True))
        result = ReferenceExecutor(client).run(
            f"我在杭州武林广场（{WULIN}），附近有星巴克咖啡专门店吗？"
        )
        assert result.status == "no_result"
        assert "没有找到" in result.answer
        assert "星巴克咖啡专门店" in result.answer

    def test_exploratory_still_lists_multiple(self):
        result, _ = self._run(f"我在杭州武林广场（{WULIN}），附近有什么咖啡馆？")
        assert result.status == "ok"
        assert len(result.candidates) > 1
