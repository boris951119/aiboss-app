"""判据 109：组配额按词均分，跨城市不透支（SPEC §71）。

纯计算 + 源码静态断言，不碰浏览器、不碰真实数据。
2026-12-11 实撞：2 词卡 × 2 城 = 每城 10、合计 20（日志「投成 20/10」），
因为 quota 只进了显示，组内跨城停组比的还是 per_round。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cdp_run import _group_quota  # noqa: E402

ok = fail = 0


def check(name, got, want):
    global ok, fail
    if got == want:
        ok += 1
        print(f"  PASS {name}: {got}")
    else:
        fail += 1
        print(f"  FAIL {name}: got {got!r}, want {want!r}")


print("== ① 五个入参的返回值 ==")
check("单词卡 20", _group_quota(20, {"card_words": 1}), 20)
check("2 词第一组 20", _group_quota(20, {"card_words": 2, "is_first_word": True}), 10)
check("2 词第二组 20", _group_quota(20, {"card_words": 2, "is_first_word": False}), 10)
check("2 词第一组 21（余数）", _group_quota(21, {"card_words": 2, "is_first_word": True}), 11)
check("无 card_words", _group_quota(20, {}), 20)

print("== ② 同方向各词之和 == per_round ==")
check("21 / 2 词合计",
      _group_quota(21, {"card_words": 2, "is_first_word": True})
      + _group_quota(21, {"card_words": 2, "is_first_word": False}), 21)
check("20 / 3 词合计",
      _group_quota(20, {"card_words": 3, "is_first_word": True})
      + _group_quota(20, {"card_words": 3, "is_first_word": False})
      + _group_quota(20, {"card_words": 3, "is_first_word": False}), 20)
check("3 词第一组拿余数 20", _group_quota(20, {"card_words": 3, "is_first_word": True}), 8)
check("3 词普通组 20", _group_quota(20, {"card_words": 3, "is_first_word": False}), 6)

print("== ③ 源码：跨城停组比 quota，不比 per_round ==")
src = (ROOT / "cdp_run.py").read_text(encoding="utf-8")
check('含 st["round_success"] >= quota', src.count('st["round_success"] >= quota'), 1)
check('不再含 st["round_success"] >= per_round',
      src.count('st["round_success"] >= per_round'), 0)
check("quota 由 _group_quota 生成", src.count("quota = _group_quota(per_round, group)"), 1)
check("1915 行前后 quota 已赋值", "quota = _group_quota" in src.split("for city in city_list:")[0][-4000:], True)

print("== ④ 单词卡与改前逐字等价 ==")
for n in (10, 20, 60):
    check(f"per_round={n} 单词卡", _group_quota(n, {"card_words": 1}), n)

print(f"\n合计 {ok + fail} 条，PASS {ok}，FAIL {fail}")
sys.exit(1 if fail else 0)
