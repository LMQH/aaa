"""goal 澄清契约解析：五节必需、多块取最后、缺节/未闭合拒绝与卡片渲染。"""

import unittest

from aaa.cli.goal_contract import (
    acceptance_items,
    contract_card_lines,
    parse_goal_contract,
)

VALID = """<goal_contract>
<outcome>pytest 全部通过</outcome>
<deliverables>修复实现与通过输出</deliverables>
<constraints>不修改公开接口</constraints>
<boundaries>仅限 src/ 与 tests/</boundaries>
<stop_conditions>需要改数据库时停下询问</stop_conditions>
</goal_contract>"""


class GoalContractTest(unittest.TestCase):
    def test_parse_five_fields_and_card(self) -> None:
        contract = parse_goal_contract(VALID)
        self.assertIsNotNone(contract)
        self.assertEqual(contract.outcome, "pytest 全部通过")
        self.assertEqual(contract.deliverables, "修复实现与通过输出")
        self.assertEqual(contract.constraints, "不修改公开接口")
        self.assertEqual(contract.boundaries, "仅限 src/ 与 tests/")
        self.assertEqual(contract.stop_conditions, "需要改数据库时停下询问")
        lines = contract_card_lines(contract)
        self.assertEqual(lines[0], "目标契约")
        self.assertIn("目标与完成条件：pytest 全部通过", lines)
        self.assertIn("何时停下问用户：需要改数据库时停下询问", lines)

    def test_multiple_blocks_use_last_complete(self) -> None:
        earlier = VALID.replace("pytest 全部通过", "旧目标")
        later = VALID.replace("pytest 全部通过", "新目标")
        contract = parse_goal_contract(f"{earlier}\n\n{later}")
        self.assertEqual(contract.outcome, "新目标")

    def test_missing_or_empty_section_rejected(self) -> None:
        self.assertIsNone(parse_goal_contract("没有契约"))
        self.assertIsNone(parse_goal_contract(VALID.replace("<constraints>不修改公开接口</constraints>", "")))
        self.assertIsNone(parse_goal_contract(VALID.replace("仅限 src/ 与 tests/", "  ")))
        self.assertIsNone(parse_goal_contract(VALID.rsplit("</goal_contract>", 1)[0]))

    def test_acceptance_items_from_contract(self) -> None:
        text = VALID.replace(
            "<deliverables>修复实现与通过输出</deliverables>",
            "<deliverables>- 修复实现\n- pytest 输出通过</deliverables>",
        )
        contract = parse_goal_contract(text)
        items = acceptance_items(contract)
        self.assertEqual([item["text"] for item in items], ["修复实现", "pytest 输出通过"])
        self.assertTrue(all(item["status"] == "pending" for item in items))

    def test_multiline_sections(self) -> None:
        text = VALID.replace(
            "<deliverables>修复实现与通过输出</deliverables>",
            "<deliverables>修复实现\n提供 pytest 输出</deliverables>",
        )
        contract = parse_goal_contract(text)
        self.assertEqual(contract.deliverables, "修复实现\n提供 pytest 输出")


if __name__ == "__main__":
    unittest.main()
