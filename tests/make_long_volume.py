"""造一个模拟「原 SQLite 卷」的旧库文件：含一条 1100 步长作答和一条深分叉草稿。

用法：python3 tests/make_long_volume.py /path/to/app.db
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app import mathcore as mc  # noqa: E402
from app.db import dumps_poly  # noqa: E402


def pj(text):
    return dumps_poly(mc.poly_to_json(mc.parse_poly(text)))


if __name__ == "__main__":
    target = sys.argv[1]
    if os.path.exists(target):
        raise SystemExit(f"拒绝覆盖已存在的库：{target}")
    app = create_app(target)
    db = app.config["DB"]
    pid = db.create_problem("长卷演示题", pj("(x-1)(x-2)"), pj("(x-2)(x+3)"))
    aid = db.create_attempt(pid, "长卷学生")
    nid = db.add_node(aid, None, pj("(x-1)(x-2)"), pj("(x-2)(x+3)"),
                      step_message="原题")
    _first, nid = db.add_nodes_bulk(
        aid, nid, pj("(x-1)(x-2)"), pj("1"), 1099,
        step_message="约分，解集不变")
    db.update_node(nid, leaf_status="correct", leaf_message="答案正确",
                   leaf_answer_json=json.dumps({"type": "finite", "values": ["1"]}))
    print(f"long attempt id = {aid}")
