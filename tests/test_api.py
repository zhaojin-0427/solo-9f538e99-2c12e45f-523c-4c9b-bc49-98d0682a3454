"""端到端 API 测试：出题 -> 作答 -> 改写/分类/编辑/失效/重判 -> 交卷汇总。

可用 pytest 运行，也可直接 python tests/test_api.py。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402


def make_client(path=None):
    path = path or os.path.join(tempfile.mkdtemp(), "test.db")
    app = create_app(path)
    app.config["TESTING"] = True
    return app.test_client(), path


def create_problem(c, p="(x-1)(x-2)", q="(x-2)(x+3)", title="测试题"):
    r = c.post("/api/problems", json={"title": title, "p": p, "q": q})
    assert r.status_code == 200, r.get_json()
    return r.get_json()["id"]


def create_attempt(c, pid, student="小明"):
    r = c.post("/api/attempts", json={"problem_id": pid, "student": student})
    assert r.status_code == 200, r.get_json()
    return r.get_json()["id"]


def tree(c, aid):
    r = c.get(f"/api/attempts/{aid}/tree")
    assert r.status_code == 200
    return r.get_json()


def flat(node, out=None):
    out = [] if out is None else out
    out.append(node)
    for k in node["children"]:
        flat(k, out)
    return out


def rewrite(c, aid, nid, p, q):
    return c.post(f"/api/nodes/{nid}/rewrite",
                  json={"attempt_id": aid, "p": p, "q": q}).get_json()


def answer(c, aid, nid, type_, values=""):
    return c.post(f"/api/nodes/{nid}/answer",
                  json={"attempt_id": aid, "type": type_, "values": values}).get_json()


# ------------------------------------------------------------ 题目校验

def test_problem_validation():
    c, _ = make_client()
    r = c.post("/api/problems", json={"title": "坏题", "p": "(x-1)", "q": "0"})
    assert r.status_code == 400 and "恒为零" in r.get_json()["error"]
    r = c.post("/api/problems", json={"title": "坏题", "p": "x*x*x*x*x", "q": "1"})
    assert r.status_code == 400 and "最多" in r.get_json()["error"]
    r = c.post("/api/problems", json={"title": "坏题", "p": "x+1", "q": "1"})
    assert r.status_code == 400
    assert create_problem(c) > 0


# ------------------------------------------------------------ 基本流程：改写 -> 答案 -> 交卷

def test_basic_flow():
    c, _ = make_client()
    pid = create_problem(c)
    aid = create_attempt(c, pid)
    t = tree(c, aid)
    root = t["root"]
    assert root["step_status"] == "valid" and root["is_leaf"]
    assert t["problem"]["domain_text"] == "x ≠ -3、2"

    # 增根改写：x=-1 是具体反例
    r = rewrite(c, aid, root["id"], "(x-1)(x+1)", "1")
    assert r["valid"] is False and "增根" in r["message"] and "x = -1" in r["message"]
    bad_id = flat(tree(c, aid)["root"])[1]["id"]

    # 就地编辑成正确变形（两边同乘分母）
    r = c.post(f"/api/nodes/{bad_id}/edit",
               json={"attempt_id": aid, "p": "(x-1)(x-2)", "q": "1"}).get_json()
    assert r["valid"] is True

    # 继续约分
    r = rewrite(c, aid, bad_id, "(x-1)", "1")
    assert r["valid"] is True
    leaf = flat(tree(c, aid)["root"])[-1]
    assert leaf["is_leaf"]

    # 末支答案：先错后对
    r = answer(c, aid, leaf["id"], "finite", "1, 2")
    assert r["correct"] is False and "多了 x = 2" in r["message"]
    r = answer(c, aid, leaf["id"], "finite", "1")
    assert r["correct"] is True

    # 交卷并汇总
    r = c.post(f"/api/attempts/{aid}/submit").get_json()
    assert r["ok"] and r["final_text"] == "{ 1 }" and r["consistent"] is True
    # 已交卷不可再改
    r = rewrite(c, aid, leaf["id"], "(x-1)", "1")
    assert "error" in r


def test_submit_blocked_until_all_correct():
    c, _ = make_client()
    pid = create_problem(c)
    aid = create_attempt(c, pid)
    root_id = tree(c, aid)["root"]["id"]
    r = c.post(f"/api/attempts/{aid}/submit").get_json()
    assert "error" in r and "还不能交卷" in r["error"]
    rewrite(c, aid, root_id, "(x-1)", "1")
    r = c.post(f"/api/attempts/{aid}/submit").get_json()
    assert "error" in r  # 还没填末支答案


# ------------------------------------------------------------ 分类讨论

def test_split_flow():
    c, _ = make_client()
    pid = create_problem(c)
    aid = create_attempt(c, pid)
    root_id = tree(c, aid)["root"]["id"]

    r = c.post(f"/api/nodes/{root_id}/split",
               json={"attempt_id": aid, "value": "2"}).get_json()
    assert r["ok"]
    nodes = flat(tree(c, aid)["root"])
    eq_node = next(n for n in nodes if n["cond_text"] == "x = 2")
    neq_node = next(n for n in nodes if n["cond_text"] == "x ≠ 2")
    # x=2 不在原题定义域内 -> 提示定义域为空
    assert "定义域为空" in eq_node["step_message"]

    # x=2 支：答案为空集
    r = answer(c, aid, eq_node["id"], "empty")
    assert r["correct"] is True
    # x≠2 支：正常求解
    r = rewrite(c, aid, neq_node["id"], "(x-1)", "1")
    assert r["valid"] is True
    leaf = [n for n in flat(tree(c, aid)["root"]) if n["is_leaf"] and n["id"] != eq_node["id"]][0]
    r = answer(c, aid, leaf["id"], "finite", "1")
    assert r["correct"] is True
    r = c.post(f"/api/attempts/{aid}/submit").get_json()
    assert r["ok"] and r["final_text"] == "{ 1 }"


def test_split_value_must_be_rational():
    c, _ = make_client()
    pid = create_problem(c)
    aid = create_attempt(c, pid)
    root_id = tree(c, aid)["root"]["id"]
    r = c.post(f"/api/nodes/{root_id}/split",
               json={"attempt_id": aid, "value": "abc"})
    assert r.status_code == 400 and "有理数" in r.get_json()["error"]


# ------------------------------------------------------------ 上游修改 -> 失效 -> 就地重判

def test_edit_upstream_stales_child_and_revalidate():
    c, _ = make_client()
    pid = create_problem(c)
    aid = create_attempt(c, pid)
    root_id = tree(c, aid)["root"]["id"]
    rewrite(c, aid, root_id, "(x-1)(x-2)", "1")
    n1 = flat(tree(c, aid)["root"])[1]
    rewrite(c, aid, n1["id"], "(x-1)", "1")
    n2 = flat(tree(c, aid)["root"])[2]
    r = answer(c, aid, n2["id"], "finite", "1")
    assert r["correct"] is True

    # 修改上游等式（仍正确，但下游旧判定应失效）
    r = c.post(f"/api/nodes/{n1['id']}/edit",
               json={"attempt_id": aid, "p": "(x-1)(x-2)(x+3)", "q": "1"}).get_json()
    assert r["valid"] is True
    nodes = flat(tree(c, aid)["root"])
    n2_after = next(n for n in nodes if n["id"] == n2["id"])
    assert n2_after["step_status"] == "stale"
    # 末支答案不依赖上游等式，不受影响
    assert n2_after["leaf_status"] == "correct"
    # 失效时不能交卷
    r = c.post(f"/api/attempts/{aid}/submit").get_json()
    assert "error" in r
    # 就地重判后恢复
    r = c.post(f"/api/nodes/{n2['id']}/revalidate", json={"attempt_id": aid}).get_json()
    assert r["ok"]
    r = c.post(f"/api/attempts/{aid}/submit").get_json()
    assert r["ok"] and r["final_text"] == "{ 1 }"


def test_edit_split_value_stales_subtree():
    c, _ = make_client()
    pid = create_problem(c)
    aid = create_attempt(c, pid)
    root_id = tree(c, aid)["root"]["id"]
    c.post(f"/api/nodes/{root_id}/split", json={"attempt_id": aid, "value": "1"})
    nodes = flat(tree(c, aid)["root"])
    eq_node = next(n for n in nodes if n["cond_text"] == "x = 1")
    neq_node = next(n for n in nodes if n["cond_text"] == "x ≠ 1")
    # x=1 支：改写并答 {1}
    rewrite(c, aid, eq_node["id"], "(x-1)", "1")
    eq_leaf = flat(tree(c, aid)["root"])[-2]  # eq 支的改写叶
    r = answer(c, aid, eq_leaf["id"], "finite", "1")
    assert r["correct"] is True
    # x≠1 支：改写并答 空集
    rewrite(c, aid, neq_node["id"], "(x-1)(x-2)", "1")
    neq_leaf = [n for n in flat(tree(c, aid)["root"]) if n["is_leaf"]
                and n["id"] != eq_leaf["id"]][0]
    r = answer(c, aid, neq_leaf["id"], "empty")
    assert r["correct"] is True

    # 修改分界值 1 -> 2：两分支子树全部失效
    r = c.post(f"/api/nodes/{root_id}/edit_split",
               json={"attempt_id": aid, "value": "2"}).get_json()
    assert r["ok"]
    nodes = flat(tree(c, aid)["root"])
    stale_nodes = [n for n in nodes if n["step_status"] == "stale"]
    assert len(stale_nodes) == 2  # 两个改写步骤
    stale_leaves = [n for n in nodes if n["is_leaf"] and n["leaf_status"] == "stale"]
    assert len(stale_leaves) == 2

    # 一键就地重判：变形仍都正确，但末支答案在新定义域下错了
    r = c.post(f"/api/attempts/{aid}/revalidate_all").get_json()
    assert r["revalidated"] == 2  # 两个改写叶节点（各自的重判含变形与末支答案）
    nodes = flat(tree(c, aid)["root"])
    assert all(n["step_status"] == "valid" for n in nodes)
    eq_leaf = next(n for n in nodes if n["id"] == eq_leaf["id"])
    neq_leaf = next(n for n in nodes if n["id"] == neq_leaf["id"])
    assert eq_leaf["leaf_status"] == "incorrect"   # x=2 支定义域为空，答案应为空集
    assert neq_leaf["leaf_status"] == "incorrect"  # x≠2 支解集为 {1}

    # 修正两个末支答案后交卷
    r = answer(c, aid, eq_leaf["id"], "empty")
    assert r["correct"] is True
    r = answer(c, aid, neq_leaf["id"], "finite", "1")
    assert r["correct"] is True
    r = c.post(f"/api/attempts/{aid}/submit").get_json()
    assert r["ok"] and r["final_text"] == "{ 1 }"


def test_independent_branch_unaffected():
    """修改一支不影响另一支。"""
    c, _ = make_client()
    pid = create_problem(c)
    aid = create_attempt(c, pid)
    root_id = tree(c, aid)["root"]["id"]
    c.post(f"/api/nodes/{root_id}/split", json={"attempt_id": aid, "value": "0"})
    nodes = flat(tree(c, aid)["root"])
    eq_node = next(n for n in nodes if n["cond_text"] == "x = 0")
    neq_node = next(n for n in nodes if n["cond_text"] == "x ≠ 0")
    # 两支各改写一步
    rewrite(c, aid, eq_node["id"], "(x-1)(x-2)", "1")
    rewrite(c, aid, neq_node["id"], "(x-1)(x-2)", "1")
    nodes = flat(tree(c, aid)["root"])
    eq_child = next(n for n in nodes if n["parent_id"] == eq_node["id"])
    neq_child = next(n for n in nodes if n["parent_id"] == neq_node["id"])
    # 修改 eq 支的改写 -> neq 支不受影响
    c.post(f"/api/nodes/{eq_child['id']}/edit",
           json={"attempt_id": aid, "p": "(x-1)(x-2)(x+3)", "q": "1"})
    nodes = flat(tree(c, aid)["root"])
    neq_child_after = next(n for n in nodes if n["id"] == neq_child["id"])
    assert neq_child_after["step_status"] == "valid"


# ------------------------------------------------------------ 删除与草稿恢复

def test_delete_and_draft_recovery():
    c, path = make_client()
    pid = create_problem(c)
    aid = create_attempt(c, pid)
    root_id = tree(c, aid)["root"]["id"]
    rewrite(c, aid, root_id, "(x-1)(x-2)", "1")
    n1 = flat(tree(c, aid)["root"])[1]
    rewrite(c, aid, n1["id"], "(x-1)", "1")
    # 删除最后一步
    n2 = flat(tree(c, aid)["root"])[2]
    r = c.post(f"/api/nodes/{n2['id']}/delete", json={"attempt_id": aid}).get_json()
    assert r["ok"]
    assert len(flat(tree(c, aid)["root"])) == 2
    # 撤销（删除子树）
    r = c.post(f"/api/nodes/{root_id}/delete_children",
               json={"attempt_id": aid}).get_json()
    assert r["ok"]
    assert len(flat(tree(c, aid)["root"])) == 1

    # 草稿恢复：同一数据库文件重新打开，演算仍在
    rewrite(c, aid, root_id, "(x-1)", "1")
    c2, _ = make_client(path)
    t = tree(c2, aid)
    assert len(flat(t["root"])) == 2
    assert t["attempt"]["student"] == "小明"


def test_pages_render():
    c, _ = make_client()
    pid = create_problem(c)
    aid = create_attempt(c, pid)
    for url in ["/", "/teacher", f"/attempt/{aid}", f"/attempt/{aid}?readonly=1"]:
        r = c.get(url)
        assert r.status_code == 200, url


# ------------------------------------------------------------ 长作答：分段加载 / 续答 / 交卷

SEG_SIZE_FOR_TEST = 40


def _seed_long_chain(db, steps):
    """直接写库造一条很长的纯线性作答链（模拟历史遗留的长草稿）。"""
    from app import mathcore as mc2
    from app.db import dumps_poly

    def pj(t):
        return dumps_poly(mc2.poly_to_json(mc2.parse_poly(t)))

    pid = db.create_problem("长卷", pj("(x-1)(x-2)"), pj("(x-2)(x+3)"))
    aid = db.create_attempt(pid, "长卷学生")
    parent = db.add_node(aid, None, pj("(x-1)(x-2)"), pj("(x-2)(x+3)"),
                         step_message="原题")
    _first, parent = db.add_nodes_bulk(
        aid, parent, pj("(x-1)(x-2)"), pj("1"), steps,
        step_message="约分变形")
    return pid, aid, parent


def test_long_chain_segments_and_continue():
    """1100 步纯线性长链：概览与按段取数都成功，且能在末段继续改写、交卷。"""
    c, _path = make_client()
    app = c.application
    db = app.config["DB"]
    pid, aid, last = _seed_long_chain(db, 1105)
    db.update_node(last, leaf_status="correct", leaf_message="答案正确",
                   leaf_answer_json='{"type": "finite", "values": ["1"]}')
    assert len(db.get_nodes(aid)) == 1106

    # 旧的嵌套接口对长卷不 500（超过 150 层就会截断成 truncated 标记）
    r = c.get(f"/api/attempts/{aid}/tree")
    assert r.status_code == 200

    ov = c.get(f"/api/attempts/{aid}/overview")
    assert ov.status_code == 200
    o = ov.get_json()
    assert o["progress"]["steps_total"] == 1105
    assert o["progress"]["steps_bad"] == 0
    assert o["jump"]["first_bad_step"] is None
    assert o["jump"]["first_unanswered_leaf"] is None
    # 每个线性段不超过段长上限，段数覆盖全部节点
    assert max(m["node_count"] for m in o["segments"]) <= SEG_SIZE_FOR_TEST
    covered = sum(m["node_count"] for m in o["segments"])
    assert covered == 1106
    assert o["first_segment_id"] == o["segments"][0]["id"]
    last_seg_id = o["segments"][-1]["id"]
    assert o["last_segment_id"] == last_seg_id

    # 末段能看到上一步等式和完整沿途条件
    seg = c.get(f"/api/attempts/{aid}/segments/{last_seg_id}").get_json()["segment"]
    assert seg["next_segments"] == []
    tail = seg["nodes"][-1]
    assert tail["is_leaf"] and tail["leaf_status"] == "correct"
    assert tail["prev_eq_html"] is not None

    # 从末段继续改写：新节点并入末段，再从新的末支答对并交卷
    r = rewrite(c, aid, tail["id"], "(x-1)", "1")
    assert r["valid"] is True
    grown = c.get(f"/api/attempts/{aid}/segments/{last_seg_id}").get_json()["segment"]
    assert grown["nodes"][-1]["id"] == tail["id"] + 1
    assert grown["nodes"][-1]["is_leaf"]
    r = answer(c, aid, tail["id"] + 1, "finite", "1")
    assert r["correct"] is True, r
    r = c.post(f"/api/attempts/{aid}/submit").get_json()
    assert r["ok"] and r["final_text"] == "{ 1 }", r

    # 教师只读视图（已交卷）也能分段查看
    ro = c.get(f"/api/attempts/{aid}/overview").get_json()
    assert ro["attempt"]["submitted"] == 1
    seg = c.get(f"/api/attempts/{aid}/segments/{ro['last_segment_id']}")
    assert seg.status_code == 200


def test_overview_jump_targets():
    """全卷进度里能定位到出问题的步骤，并给出所在段。"""
    c, _ = make_client()
    pid = create_problem(c)
    aid = create_attempt(c, pid)
    root_id = tree(c, aid)["root"]["id"]
    rewrite(c, aid, root_id, "(x-1)(x+1)", "1")   # 错一步：增根
    n1 = flat(tree(c, aid)["root"])[1]
    rewrite(c, aid, n1["id"], "(x-1)", "1")       # 继续写
    o = c.get(f"/api/attempts/{aid}/overview").get_json()
    bad = o["jump"]["first_bad_step"]
    assert bad and bad["node_id"] == n1["id"]
    assert bad["segment_id"] in [m["id"] for m in o["segments"]]
    # 最后一支还没填答案
    last = o["jump"]["first_unanswered_leaf"]
    assert last is not None and last["segment_id"] in [m["id"] for m in o["segments"]]


def test_split_edit_updates_unopened_segments():
    """改上游分界值后，即便某些段从未打开，其判定状态也已更新。"""
    c, _ = make_client()
    pid = create_problem(c)
    aid = create_attempt(c, pid)
    root_id = tree(c, aid)["root"]["id"]
    c.post(f"/api/nodes/{root_id}/split", json={"attempt_id": aid, "value": "2"})
    nodes = flat(tree(c, aid)["root"])
    eq_node = next(n for n in nodes if n["cond_text"] == "x = 2")
    neq_node = next(n for n in nodes if n["cond_text"] == "x ≠ 2")
    # 两支各写一步并填答案（x=2 支定义域为空 -> 空集；x≠2 支 -> {1}）
    rewrite(c, aid, eq_node["id"], "(x-1)(x-2)", "1")
    eq_leaf = [n for n in flat(tree(c, aid)["root"])
               if n["is_leaf"] and n["parent_id"] is not None][0]
    assert answer(c, aid, eq_leaf["id"], "empty")["correct"] is True
    rewrite(c, aid, neq_node["id"], "(x-1)(x-2)", "1")
    neq_leaf = [n for n in flat(tree(c, aid)["root"])
                if n["is_leaf"] and n["id"] != eq_leaf["id"]][0]
    assert answer(c, aid, neq_leaf["id"], "finite", "1")["correct"] is True

    # 修改分界值 2 -> 0；两分支（含尚未打开的深段）旧判定全部失效
    c.post(f"/api/nodes/{root_id}/edit_split",
           json={"attempt_id": aid, "value": "0"})
    # 不打开任何段，直接看概况：状态已经变
    o = c.get(f"/api/attempts/{aid}/overview").get_json()
    bad_segments = [m for m in o["segments"] if m["step_bad"] or m["leaf_bad"]]
    assert len(bad_segments) == 2
    assert o["progress"]["steps_bad"] == 2
    assert o["progress"]["leaves_bad"] == 2
    # 逐段打开也显示 stale
    stale = 0
    for m in o["segments"]:
        seg = c.get(f"/api/attempts/{aid}/segments/{m['id']}").get_json()["segment"]
        for n in seg["nodes"]:
            if n["step_status"] == "stale":
                stale += 1
            if n["is_leaf"] and n["leaf_status"] == "stale":
                stale += 1
    assert stale == 4


# ------------------------------------------------------------ 深链/长链不触发递归上限

def test_deep_rewrite_chain_no_recursion_error():
    """1100 步连续改写全程走 API（而非直接写库），验证服务端不递归爆栈。"""
    c, _ = make_client()
    pid = create_problem(c)
    aid = create_attempt(c, pid)
    nid = tree(c, aid)["root"]["id"]
    for _ in range(1100):
        r = rewrite(c, aid, nid, "(x-1)(x-2)", "1")
        assert r["valid"] is True, r
        nid += 1
    assert answer(c, aid, nid, "finite", "1")["correct"] is True
    r = c.post(f"/api/attempts/{aid}/submit").get_json()
    assert r["ok"] and r["final_text"] == "{ 1 }"


def test_deep_split_tree_no_recursion_error():
    """连续分类讨论形成很深的树：修改上游等式/分界值的级联也不递归。"""
    c, _ = make_client()
    pid = create_problem(c)
    aid = create_attempt(c, pid)
    nid = tree(c, aid)["root"]["id"]
    # 200 层分类，每层取 x≠k 支继续下钻
    for k in range(200):
        r = c.post(f"/api/nodes/{nid}/split",
                   json={"attempt_id": aid, "value": str(k)}).get_json()
        assert r["ok"], r
        ov = c.get(f"/api/attempts/{aid}/overview").get_json()
        # 新分出的 x≠k 支起点是 nid 的第一个子节点之后
        seg = c.get(f"/api/attempts/{aid}/segments/{nid}").get_json()["segment"]
        nxt = seg["next_segments"]
        assert len(nxt) == 2
        nid = nxt[1]["id"]   # x≠k 支
        assert seg["nodes"][-1]["child_count"] == 2
    ov = c.get(f"/api/attempts/{aid}/overview")
    assert ov.status_code == 200
    assert len(ov.get_json()["segments"]) > 200


# ------------------------------------------------------------ 直接运行

if __name__ == "__main__":
    import traceback
    fns = [(k, v) for k, v in sorted(globals().items())
           if k.startswith("test_") and callable(v)]
    failed = 0
    for name, fn in fns:
        try:
            fn()
            print(f"PASS {name}")
        except Exception:
            failed += 1
            print(f"FAIL {name}")
            traceback.print_exc()
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    raise SystemExit(1 if failed else 0)
