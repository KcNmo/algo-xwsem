"""用模拟向量验证候选过滤和 CPU 评分。Python 标准库，无 GPU、Redis、OB 或外部连接。
SQLite 仅作为测试替身。移除 APPROXIMATE 后验证模板的精确查询逻辑，不验证 OB 的语法和性能。
"""
import json
import math
import re
import sqlite3
from pathlib import Path

from semantic_common import DIMS, ROUTES, example_inputs, fixture_report

SQL = (Path(__file__).resolve().parents[1] / "ob-vector.sql").read_text(encoding="utf-8")
STEPS = [s.strip() for s in re.sub(r"--.*", "", SQL).split(";") if s.strip()]
DDL = next(s for s in STEPS if s.startswith("CREATE TABLE"))
assert DIMS == {k: int(v) for k, v in re.findall(r"v_(\w+)\s+VECTOR\((\d+)\)", DDL)}
assert ROUTES == re.findall(r"CREATE VECTOR INDEX \w+\s+ON \w+\(v_(\w+)\)", SQL)
ANN = next(s for s in STEPS if "APPROXIMATE LIMIT" in s)
DETAIL = next(s for s in STEPS if " AS s_video" in s)


def dot(a, b):
    if a is None or b is None:
        return None
    u, v = json.loads(a), json.loads(b)
    assert len(u) == len(v)
    return math.fsum(i*j for i, j in zip(u, v))


def fixture():
    """在 SQLite 中加载共用的模拟数据，检查三期 SQL 模板。"""
    assert list(DIMS) == "video script hook story pain benefit proof persona setting".split()
    assert ROUTES == ["video", "script", "pain", "proof"] and sum(DIMS.values()) == 2816
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.create_function("inner_product", 2, dot)
    db.create_function("cosine_distance", 2, lambda a, b: 1-dot(a, b))
    # 本地只模拟普通列和主键。OB 向量类型和 HNSW 需在目标租户上验证。
    db.execute(DDL.split("    UNIQUE KEY")[0].rstrip().rstrip(",") + ")")
    insert = next(s for s in STEPS if s.startswith("INSERT INTO"))
    rows, q = example_inputs()
    db.executemany(insert, rows)
    return db, q


def replay():
    db, q = fixture()
    candidates = set()
    for name in ROUTES:
        sql = ANN.replace("v_video", "v_"+name).replace("q_video", "q_"+name)
        hits = list(db.execute(sql.replace(" APPROXIMATE", ""), q))
        candidates.update(r["row_id"] for r in hits)
        assert {r["video_id"] for r in hits} == {"A", "B", "B2", "C"}
    exact = next(s for s in STEPS if "content_id=:query_content" in s)
    aliases = list(db.execute(exact, q))
    assert {r["video_id"] for r in aliases} == {"B", "B2"}
    candidates.update(r["row_id"] for r in aliases)
    params = {f"id{i}": key for i, key in enumerate(sorted(candidates), 1)}
    sql = DETAIL.replace(":id1, :id2, :id3", ", ".join(":"+key for key in params))
    rows = [dict(r) for r in db.execute(sql, {**q, **params})]
    db.close()
    return fixture_report(rows)


if __name__ == "__main__":
    print(json.dumps(replay(), ensure_ascii=False, indent=2))
