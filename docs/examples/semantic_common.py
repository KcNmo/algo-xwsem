"""三期回放共用的模拟输入与评分，只有 Python 标准库依赖。"""
import json
import math

DIMS = dict(video=512, script=512, hook=256, story=256, pain=256, benefit=256,
            proof=256, persona=256, setting=256)
ROUTES = ["video", "script", "pain", "proof"]


def vector(sim, dim):
    # 构造与查询向量夹角已知的非负样本。无法据此验证模型降维后的真实精度。
    return json.dumps([sim, math.sqrt(1 - sim * sim)] + [0.] * (dim - 2))


def score(s):
    # 仅在示例上使用恒等标定，输入均为 [0,1]。生产需逐路标定。
    if any(s.get("s_" + name) is None for name in DIMS):
        return None
    script = .7*s["s_script"] + .3*s["s_story"]
    idea = .3*s["s_pain"] + .25*s["s_benefit"] + .45*s["s_proof"]
    style = .4*s["s_hook"] + .3*s["s_persona"] + .3*s["s_setting"]
    visual = s["s_video"]
    total = .3*script + .3*idea + .15*style + .25*visual
    return dict(script=script*100, creative=idea*100, expression=style*100,
                visual=visual*100, overall=total*100)


def example_inputs():
    """10 条模拟记录中仅 4 条在查询时可见。"""
    rows = []
    a = [.2, 1, 1, 1, .95, .95, .95, .2, .2]
    b = [.95, .95, .6, .9, .95, .95, .95, .8, .8]
    c = [.84, .2, .2, .2, .4, .4, .4, .5, .5]
    for row_id, (vid, cid, values) in enumerate([
            ("A", 11, a), ("B", 22, b), ("B2", 22, b), ("C", 33, c),
            ("future", 44, a), ("foreign", 55, b), ("Q", 66, a),
            ("expired", 77, b), ("revoked", 88, a), ("same_second", 99, b)], 1):
        params = dict(row_id=row_id, video_id=vid, revision="r1", content_id=cid,
                      scope=2 if vid == "foreign" else 1, album=12, fact_key="demo",
                      visible_from={"future": 101, "same_second": 100}.get(vid, 10),
                      visible_to=100 if vid == "expired" else None, revoked=int(vid == "revoked"))
        for (name, dim), value in zip(DIMS.items(), values):
            params["v_" + name] = vector(value, dim)
        rows.append(params)
    q = dict(scope=1, album=12, cutoff_s=100, self="Q", query_content=22)
    q.update({"q_"+name: vector(1., d) for name, d in DIMS.items()})
    return rows, q


def fixture_report(rows):
    """只适用于已穷举四条记录的模拟数据，三期示例共用口径。"""
    assert score({**rows[0], "s_script": None}) is None
    results = [dict(video_id=r["video_id"], content_id=str(r["content_id"]),
                    scores=score(r)) for r in rows]
    results.sort(key=lambda r: (-r["scores"]["overall"], r["video_id"]))

    def count(field, threshold):
        hits = [r for r in results if r["scores"][field] >= threshold]
        return {"video_ids": len(hits), "distinct_files": len({r["content_id"] for r in hits})}

    semantic_hits, script_hits = count("overall", 85), count("script", 90)
    # 先按原始分数计数，避免把 84.96 分的记录计入 85 分档。
    for r in results:
        r["scores"] = {k: round(v, 1) for k, v in r["scores"].items()}
    assert [r["scores"]["overall"] for r in results] == [91.1, 91.1, 71.3, 44.7]
    return {
        "simulation": True, "scope": "edu", "query": "Q", "feature_version": "semantic-v2",
        "count_mode": "exhaustive_in_fixture", "eligible_ids": 4, "evaluated_ids": len(results),
        "top_score": results[0]["scores"]["overall"], "high_semantic_85": semantic_hits,
        "high_script_90": script_hits, "matches": results,
        "conclusion": "与 B、B2 高度相似，与 A 脚本接近但画面语义差异较大。优先检查能否测试新的论证方法。"
    }
