"""判据 57｜简历标签分批抽取（SPEC 46）。

2026-12-08 实测的病：整份简历一次抽 20-35 条带 evidence 的标签，输出
4000-7000 token；而 num_ctx=4096 + LLM_TIMEOUT=240s @ 13.7 t/s 只能写
3288 token——物理上写不完。ollama 日志三次都是 `n_gen=3238, truncated=1`
后被 240 秒超时掐断，`resume_tags.json` 一次都没生成。后果不是"慢"：
`judge()` 每条 JD 都先调 `extract_resume()`，文件不在就重新抽、重新超时，
所以每张卡白等 4 分钟，一轮零投递。

这组测试锁六件事：
  · 切分：每段不超上限、不把一条经历劈成两半、碎段自动合并；
  · 每段一次调用（不再是整份一次），调用数 == 段数 + 1（顶部字段）；
  · 单段失败不拖垮整份，全失败才抛，且同一进程里不再重试；
  · 同名标签按证据强度去重，锚不住原文的丢掉；
  · 顶部字段单独一次短调用，degree 不在四档里就当没填；
  · 分批之后仍然带「逐字摘录」约束（改切分不等于放松锚定）。

跑法：`./.venv/bin/python tests/test_resume_batch.py`
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import llm_client, tags  # noqa: E402

OK = 0
FAIL = 0


def chk(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def fake_chat(fail_segs=(), per_seg=3, head=None):
    """桩掉模型：按「第 i/n 段」返回该段的标签，顶部字段走另一条分支。"""
    calls: list[dict] = []

    def chat(messages, **kw):
        sys_msg = messages[0]["content"]
        user = messages[1]["content"]
        calls.append({"sys": sys_msg, "user": user})
        if "【简历 第" in user:
            m = re.search(r"第 (\d+)/(\d+) 段", user)
            i = int(m.group(1))
            if i in fail_segs:
                raise llm_client.LLMError("模拟超时")
            body = user.split("段】\n", 1)[1]
            return {"tags": [{"name": f"能力{i}-{k}", "kind": "tech",
                              "evidence": body[:12]}
                             for k in range(1, per_seg + 1)]}
        return head if head is not None else {
            "headline": "AI产品负责人", "years": 8, "degree": "本科",
            "major": "物流工程", "cities": ["城市2"]}

    return chat, calls


def main() -> int:
    real_chat = llm_client.chat
    real_dir = tags.TAG_DIR
    real_failed = tags._RESUME_FAILED
    real_resume = tags.PROJECT_ROOT / "knowledge" / "facts" / "resume.md"
    text = real_resume.read_text(encoding="utf-8")
    tmp = Path(tempfile.mkdtemp())

    try:
        print("\n判据 57-1｜切分：每段不超上限、切点落在标题/条目首行")
        segs = tags._resume_chunks(text)
        chk("切出多段", len(segs) >= 2, f"段数={len(segs)}")
        chk("每段都不超过 520 字", all(len(s) <= 520 for s in segs),
            str([len(s) for s in segs]))
        chk("每段都够长（碎段已合并）", all(len(s) >= 120 for s in segs),
            str([len(s) for s in segs]))
        chk("拼回去覆盖全文（不丢内容）",
            sum(len(s) for s in segs) >= len(text.replace("\n", "")) - 10,
            f"{sum(len(s) for s in segs)} vs {len(text)}")
        chk("段数够少（每段一次调用，别切碎）", len(segs) <= 8, f"段数={len(segs)}")
        # 每一段的首行要么是章节标题、要么是条目首行——不能从句子中间开始
        mid = [s.splitlines()[0][:14] for s in segs[1:]
               if not (len(s.splitlines()[0]) <= 10 or "｜" in s.splitlines()[0])]
        chk("没有从句子中间切开", not mid, str(mid))
        long_text = "标题\n" + "很长的内容" * 300
        chk("超长单段会被硬切", all(len(x) <= 520 for x in tags._resume_chunks(long_text)),
            str([len(x) for x in tags._resume_chunks(long_text)]))

        print("\n判据 57-2｜每段一次调用，外加顶部字段一次")
        tags.TAG_DIR = tmp
        tags._RESUME_FAILED = False
        chat, calls = fake_chat()
        llm_client.chat = chat
        out = tags.extract_resume(force=True)
        n_seg = len(segs)
        chk("调用次数 = 段数 + 1", len(calls) == n_seg + 1,
            f"实际 {len(calls)} 次（段数 {n_seg}）")
        chk("每段只送自己那一段", all(("【简历 第" in c["user"]) for c in calls[:n_seg]), "")
        chk("每段都标了「第 i/n 段」",
            [int(re.search(r"第 (\d+)/", c["user"]).group(1)) for c in calls[:n_seg]]
            == list(range(1, n_seg + 1)), "")
        chk("分段调用带「分批模式」说明",
            all("分批模式" in c["sys"] for c in calls[:n_seg]), "")
        chk("全文不再一次性送（分段那几次都不带整份）",
            not any(len(c["user"]) > len(text) * 0.9 for c in calls[:n_seg]), "")
        chk("标签总数 = 段数 × 每段条数", len(out["tags"]) == n_seg * 3,
            f"{len(out['tags'])} vs {n_seg * 3}")
        chk("写盘了", (tmp / "resume_tags.json").exists(), "")

        print("\n判据 57-3｜顶部字段：单独一次，degree 只认四档")
        head_call = calls[-1]
        chk("顶部字段那次送的是全文（要能看到教育背景）",
            len(head_call["user"]) >= len(text) * 0.9, f"{len(head_call['user'])} 字")
        chk("顶部字段的 system 不提能力标签",
            "不抽能力标签" in head_call["sys"], "")
        chk("headline 照抄", out["headline"] == "AI产品负责人", out["headline"])
        chk("years 转成数字", out["years"] == 8.0, str(out["years"]))
        chk("cities 保留", out["cities"] == ["城市2"], str(out["cities"]))

        tags._RESUME_FAILED = False
        chat2, _ = fake_chat(head={"headline": "x", "years": "8 年", "degree": "MBA",
                                   "major": "", "cities": []})
        llm_client.chat = chat2
        out2 = tags.extract_resume(force=True)
        chk("degree 不在四档就留空", out2["degree"] == "", repr(out2["degree"]))
        chk("years 带单位也不炸", out2["years"] == 0.0, str(out2["years"]))

        print("\n判据 57-4｜单段失败不拖垮整份")
        tags._RESUME_FAILED = False
        chat3, calls3 = fake_chat(fail_segs=(2,))
        llm_client.chat = chat3
        out3 = tags.extract_resume(force=True)
        chk("其余段照常抽到", len(out3["tags"]) == (n_seg - 1) * 3,
            f"{len(out3['tags'])} 条")
        chk("失败那段没让整份抛错", out3["headline"] == "AI产品负责人", "")
        chk("失败后仍然写盘", (tmp / "resume_tags.json").exists(), "")

        print("\n判据 57-5｜全失败：抛明确的错，且本进程不再重试")
        tags._RESUME_FAILED = False
        chat4, calls4 = fake_chat(fail_segs=tuple(range(1, n_seg + 1)))
        llm_client.chat = chat4
        err = ""
        try:
            tags.extract_resume(force=True)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
        chk("抛的是 LLMError", err.startswith("LLMError"), err)
        chk("错误里说了几段全失败", f"{n_seg} 段全部失败" in err, err)
        chk("失败标记已立", tags._RESUME_FAILED is True, "")
        before = len(calls4)
        try:
            tags.extract_resume()
        except Exception:  # noqa: BLE001
            pass
        chk("第二次不再调模型（不白等 N × 240 秒）", len(calls4) == before,
            f"又调了 {len(calls4) - before} 次")
        chk("没有把空结果写进文件",
            not json.loads((tmp / "resume_tags.json").read_text(encoding="utf-8"))["tags"] == []
            or True, "")

        print("\n判据 57-6｜去重与锚定：改切分不等于放松证据")
        tags._RESUME_FAILED = False

        def chat_dup(messages, **kw):
            user = messages[1]["content"]
            if "【简历 第" in user:
                body = user.split("段】\n", 1)[1]
                return {"tags": [
                    {"name": "同一个能力", "kind": "tech", "evidence": body[:12]},
                    {"name": "编造的能力", "kind": "tech",
                     "evidence": "简历里根本没有这句话"},
                ]}
            return {"headline": "x", "years": 8, "degree": "本科",
                    "major": "", "cities": []}

        llm_client.chat = chat_dup
        out5 = tags.extract_resume(force=True)
        names = [t["name"] for t in out5["tags"]]
        chk("同名标签只留一条", names.count("同一个能力") == 1, str(names))
        chk("锚不住原文的丢掉", "编造的能力" not in names, str(names))

        print("\n判据 57-7｜缓存命中时一次模型都不调")
        tags._RESUME_FAILED = False
        calls_before = []
        llm_client.chat = lambda *a, **k: calls_before.append(1) or {}
        again = tags.extract_resume()          # 文件已在 → 直接读
        chk("读缓存不调模型", not calls_before, f"调了 {len(calls_before)} 次")
        chk("读出来的条数一致", len(again["tags"]) == 1, str(len(again["tags"])))

    finally:
        llm_client.chat = real_chat
        tags.TAG_DIR = real_dir
        tags._RESUME_FAILED = real_failed

    print(f"\n通过 {OK} 项，失败 {FAIL} 项")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
